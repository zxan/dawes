import argparse
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import app as app_module
from database import (add_services, connect_db, ensure_schema, lock_pinger,
                      rebuild_url_stats)
from demo_data import seed_demo
from jobs import DEFAULT_SETTINGS, CrawlManager, PingerManager, clean_settings
from pinger import default_links_file, run_cycle
from report import cycle_history, summarize
from tor_utils import local_proxy
from url_utils import normalize_onion_url


HOST_A = "a" * 56 + ".onion"
HOST_B = "b" * 56 + ".onion"


class UrlNormalizationTests(unittest.TestCase):
    def test_normalizes_valid_v3_url(self):
        url = normalize_onion_url(f"HTTP://{HOST_A}/path/#fragment")
        self.assertEqual(url, f"http://{HOST_A}/path")

    def test_resolves_relative_url(self):
        url = normalize_onion_url("../next/", f"http://{HOST_A}/one/page")
        self.assertEqual(url, f"http://{HOST_A}/next")

    def test_rejects_v2_and_clearnet_hosts(self):
        self.assertIsNone(normalize_onion_url("http://abcdefghijklmnop.onion"))
        self.assertIsNone(normalize_onion_url("https://example.com"))


class DatabaseMigrationTests(unittest.TestCase):
    def test_legacy_partial_cycle_becomes_aborted(self):
        with tempfile.TemporaryDirectory() as directory:
            connection = sqlite3.connect(Path(directory) / "legacy.db")
            connection.executescript(
                """
                CREATE TABLE urls (
                    url TEXT PRIMARY KEY, first_seen TEXT, last_alive TEXT,
                    total_pings INTEGER DEFAULT 0, alive_pings INTEGER DEFAULT 0
                );
                CREATE TABLE pings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, url TEXT, status TEXT,
                    status_code INTEGER, timestamp TEXT
                );
                """
            )
            urls = [f"http://{HOST_A}", f"http://{HOST_B}"]
            connection.executemany(
                "INSERT INTO urls(url, first_seen) VALUES (?, '2026-01-01')",
                ((url,) for url in urls),
            )
            connection.execute(
                "INSERT INTO pings(url, status, timestamp) VALUES (?, 'alive', 't1')",
                (urls[0],),
            )
            connection.executemany(
                "INSERT INTO pings(url, status, timestamp) VALUES (?, ?, 't2')",
                [(urls[0], "alive"), (urls[1], "dead")],
            )
            connection.commit()
            connection.close()

            connection = connect_db(Path(directory) / "legacy.db")
            ensure_schema(connection)
            cycles = connection.execute(
                "SELECT status, total, alive FROM cycles ORDER BY cycle_id"
            ).fetchall()
            self.assertEqual([row["status"] for row in cycles], ["aborted", "completed"])
            self.assertEqual([row["total"] for row in cycles], [2, 2])
            stats = connection.execute(
                "SELECT total_pings, alive_pings FROM urls ORDER BY url"
            ).fetchall()
            self.assertEqual([tuple(row) for row in stats], [(1, 1), (1, 0)])
            connection.close()


class PingerCycleTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.connection = connect_db(Path(self.directory.name) / "test.db")
        ensure_schema(self.connection)
        self.urls = [f"http://{HOST_A}", f"http://{HOST_B}"]
        self.connection.executemany(
            "INSERT INTO urls(url, first_seen) VALUES (?, '2026-01-01')",
            ((url,) for url in self.urls),
        )
        self.connection.commit()

    def tearDown(self):
        self.connection.close()
        self.directory.cleanup()

    @patch("pinger.check_tor", return_value=(False, "Tor unavailable"))
    def test_failed_health_check_records_aborted_gap(self, _health):
        self.assertFalse(run_cycle(self.connection, self.urls, workers=1))
        cycle = self.connection.execute("SELECT * FROM cycles").fetchone()
        self.assertEqual(cycle["status"], "aborted")
        self.assertEqual(
            self.connection.execute("SELECT COUNT(*) FROM pings").fetchone()[0], 0
        )

    @patch("pinger.ping", side_effect=[("alive", 200), ("dead", None), ("dead", None)])
    @patch("pinger.check_tor", return_value=(True, "Tor ready"))
    def test_complete_cycle_updates_stats(self, _health, _ping):
        self.assertTrue(run_cycle(self.connection, self.urls, workers=1))
        cycle = self.connection.execute("SELECT * FROM cycles").fetchone()
        self.assertEqual((cycle["status"], cycle["total"], cycle["alive"]), ("completed", 2, 1))
        stats = self.connection.execute(
            "SELECT total_pings, alive_pings FROM urls ORDER BY url"
        ).fetchall()
        self.assertEqual([tuple(row) for row in stats], [(1, 1), (1, 0)])
        with patch("app.DB_FILE", str(Path(self.directory.name) / "test.db")):
            response = app_module.summary()
        self.assertEqual(json.loads(response.body)["current_alive"], 1)


    @patch("pinger.ping", side_effect=[("alive", 200), ("dead", None), ("alive", 200)])
    @patch("pinger.check_tor", return_value=(True, "Tor ready"))
    def test_one_failed_ping_is_retried_before_counting_as_dead(self, _health, _ping):
        self.assertTrue(run_cycle(self.connection, self.urls, workers=1))
        statuses = self.connection.execute("SELECT status FROM pings").fetchall()
        self.assertEqual([row["status"] for row in statuses], ["alive", "alive"])

    @patch("pinger.ping", return_value=("dead", None))
    @patch("pinger.check_tor", side_effect=[(True, "ready")] + [(False, "down")] * 3)
    def test_tor_dying_mid_cycle_is_a_gap_not_mass_death(self, _health, _ping):
        self.assertFalse(run_cycle(self.connection, self.urls, workers=1))
        self.assertEqual(
            self.connection.execute("SELECT status FROM cycles").fetchone()[0], "aborted"
        )
        self.assertEqual(summarize(self.connection)["states"]["unchecked"], 2)

    @patch("pinger.ping", return_value=("dead", None))
    @patch("pinger.check_tor", return_value=(True, "Tor ready"))
    def test_suspend_mid_cycle_is_a_gap(self, _health, _ping):
        with patch("pinger.time", Mock(time=Mock(side_effect=[0, 3600]))):
            self.assertFalse(run_cycle(self.connection, self.urls, workers=1))

    def test_states_and_churn(self):
        # One letter per completed cycle: a = alive, d = dead.
        patterns = {"steady": "aaa", "intermittent": "ada", "lost": "aad", "never": "ddd"}
        self.connection.execute("DELETE FROM urls")
        for index in range(3):
            self.connection.execute(
                "INSERT INTO cycles VALUES (?, ?, ?, 4, 0, 'completed')",
                (index + 1, f"2026-01-0{index + 1}", f"2026-01-0{index + 1}"),
            )
            self.connection.executemany(
                "INSERT INTO pings(url, status, timestamp, cycle_id) VALUES (?, ?, 't', ?)",
                [(name, "alive" if p[index] == "a" else "dead", index + 1)
                 for name, p in patterns.items()],
            )
        rebuild_url_stats(self.connection)
        stats = summarize(self.connection)
        self.assertEqual(
            stats["states"],
            {"steady": 1, "intermittent": 1, "lost": 1, "never": 1, "unchecked": 0},
        )
        self.assertEqual((stats["current_alive"], stats["churned"]), (2, 2))
        self.assertEqual(
            [(c["died"], c["returned"]) for c in cycle_history(self.connection)],
            [(0, 0), (1, 0), (1, 1)],
        )

    def test_crawled_pages_are_tracked_once_per_service(self):
        host = "c" * 56 + ".onion"
        added = add_services(
            self.connection,
            [f"http://{HOST_A}/page", f"http://{host}/one", f"http://{host}/two?x=1"],
        )
        self.assertEqual(added, 1)
        urls = [row["url"] for row in self.connection.execute("SELECT url FROM urls")]
        self.assertIn(f"http://{host}", urls)


class JobTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.db = str(Path(self.directory.name) / "test.db")
        connection = connect_db(self.db)
        ensure_schema(connection)
        connection.close()

    def tearDown(self):
        self.directory.cleanup()

    def crawl(self, fetch, stop_after=None, **settings):
        """Run a real CrawlManager over a fake web."""
        manager = CrawlManager()

        def fetch_links(_self, url):
            if url == stop_after:
                manager.stop_event.set()
            return fetch.get(url)

        links = Path(self.directory.name) / "links.txt"
        with patch("jobs.check_tor", return_value=(True, "Tor ready")), \
                patch("crawler.OnionCrawler.fetch_links", fetch_links):
            manager.start(self.db, {**DEFAULT_SETTINGS, "crawl_from": "seeds", **settings},
                          links, Path(self.directory.name) / "edges.json")
            manager.thread.join(timeout=10)
        connection = connect_db(self.db)
        saved = {row["url"] for row in connection.execute("SELECT url FROM urls")}
        connection.close()
        return manager.status(), saved, links.exists()

    def test_crawl_reports_progress_and_saves_services(self):
        a, b, c = (f"http://{letter * 56}.onion" for letter in "abc")
        status, saved, files = self.crawl({a: [f"{b}/page", c], c: []}, seeds=[a], depth=2)
        progress = status["progress"]
        self.assertEqual(progress["outcome"], "completed")
        self.assertEqual((progress["fetched"], progress["failed"]), (2, 1))
        self.assertEqual((saved, progress["added"], files), ({a, b, c}, 3, True))
        self.assertFalse(status["running"])

    def test_stopped_crawl_keeps_services_but_not_partial_files(self):
        a, b = (f"http://{letter * 56}.onion" for letter in "ab")
        status, saved, files = self.crawl({a: [b], b: []}, stop_after=b, seeds=[a], depth=5)
        self.assertEqual(status["progress"]["outcome"], "stopped")
        self.assertEqual((saved, files), ({a, b}, False))

    def test_crawl_with_no_answer_is_an_error_and_saves_nothing(self):
        status, saved, files = self.crawl({}, seeds=[f"http://{HOST_A}"])
        self.assertIn("answered", status["error"])
        self.assertEqual((saved, files), (set(), False))

    def test_only_one_pinger_per_database(self):
        held = lock_pinger(self.db)
        with self.assertRaises(RuntimeError):
            PingerManager(self.db).start()
        held.close()
        again = lock_pinger(self.db)
        self.assertIsNotNone(again)
        again.close()

    def test_tor_browser_is_used_when_the_tor_service_is_not_running(self):
        def connect(address, timeout):
            if address[1] != 9150:
                raise ConnectionRefusedError
            return Mock()

        with patch("tor_utils.socket.create_connection", connect):
            self.assertEqual(local_proxy(), "socks5h://127.0.0.1:9150")

    def test_demo_reset_replaces_all_data(self):
        for count in (5, 3):
            seed_demo(self.db, cycles=4, url_count=count, backup=False)
        connection = connect_db(self.db)
        counts = [connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                  for table in ("urls", "cycles", "pings")]
        connection.close()
        self.assertEqual(counts, [3, 4, 9])

    def test_settings_are_validated(self):
        for bad in ({"interval": 5}, {"interval": float("nan")}, {"workers": "x"},
                    {"seeds": "example.com"}, {"seeds": ""}, {"nope": 1}):
            with self.assertRaises(ValueError):
                clean_settings(bad)
        self.assertEqual(clean_settings({"seeds": HOST_A, "depth": "2"}),
                         {"seeds": [f"http://{HOST_A}"], "depth": 2})


class AppEntryPointTests(unittest.TestCase):
    def test_start_tor_reports_refusal_and_success(self):
        refused = Mock(returncode=1, stderr="Access denied\n")
        with patch("app.subprocess.run", return_value=refused):
            response = app_module.tor_start()
        self.assertEqual(response.status_code, 409)
        self.assertIn(b"Access denied", response.body)
        with patch("app.subprocess.run", return_value=Mock(returncode=0)) as run, \
                patch("app.tor_listening", return_value=True), \
                patch("app.status", return_value={"tor": True}):
            self.assertEqual(app_module.tor_start(), {"tor": True})
        self.assertEqual(run.call_args.args[0], ["systemctl", "start", "tor"])

    def test_crawler_refuses_demo_data(self):
        with patch("app.DEMO_MODE", True), patch("app.crawl_manager.start") as start:
            self.assertEqual(app_module.crawler_start().status_code, 409)
        start.assert_not_called()

    def test_default_links_file_is_project_output(self):
        self.assertEqual(default_links_file(), Path("links.txt"))

    def test_dashboard_response_is_available(self):
        response = app_module.index()
        # Anchor on structure, not heading prose, so a restyle does not fail here.
        self.assertIn(b'id="chart"', response.body)
        self.assertIn(b'id="url-body"', response.body)

    def test_default_command_starts_desktop_app(self):
        with patch("app.parse_args", return_value=argparse.Namespace(command=None)):
            with patch("app.start_desktop") as start_desktop:
                app_module.main()
        start_desktop.assert_called_once_with(
            port=8000,
            no_pinger=False,
            interval=None,  # the saved setting
            demo=False,
            db=None,  # no --db: the served database stays the default
        )

    def test_server_command_starts_browser_server(self):
        with patch("app.parse_args", return_value=argparse.Namespace(command="server")):
            with patch("app.start_server") as start_server:
                app_module.main()
        start_server.assert_called_once()

    @patch("app.crawler_module.OnionCrawler")
    @patch("app.check_tor", return_value=(False, "Tor unavailable"))
    def test_crawl_refuses_to_run_without_tor(self, _health, crawler):
        with self.assertRaises(SystemExit):
            app_module.run_crawl_cli(seed=[f"http://{HOST_A}"])
        crawler.assert_not_called()

    def test_sleep_gap_handles_legacy_naive_utc_timestamps(self):
        with tempfile.TemporaryDirectory() as directory:
            connection = connect_db(Path(directory) / "gaps.db")
            ensure_schema(connection)
            connection.executemany(
                """
                INSERT INTO cycles(started_at, ended_at, total, alive, status)
                VALUES (?, ?, 1, 1, 'completed')
                """,
                [
                    ("2026-10-28T10:00:00", "2026-10-28T10:05:00"),
                    (
                        "2026-10-29T12:00:00+00:00",
                        "2026-10-29T12:05:00+00:00",
                    ),
                ],
            )
            connection.commit()
            manager = app_module.PingerManager(interval=3600)
            manager._mark_sleep_gap(connection)
            gap = connection.execute(
                "SELECT started_at, ended_at, status FROM cycles WHERE status='aborted'"
            ).fetchone()
            self.assertEqual(
                tuple(gap),
                (
                    "2026-10-28T10:05:00",
                    "2026-10-29T12:00:00+00:00",
                    "aborted",
                ),
            )
            connection.close()


if __name__ == "__main__":
    unittest.main()
