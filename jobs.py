"""The two background jobs the app controls, the pinger and the crawler, and
the settings and activity log they share."""
import json
import logging
import threading
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

import crawler as crawler_module
from database import add_services, connect_db, ensure_schema, lock_pinger
from demo_data import simulate_cycle
from pinger import default_links_file, load_urls, run_cycle
from report import SERVICES_SQL
from tor_utils import check_tor, local_proxy
from url_utils import normalize_onion_url

DEFAULT_INTERVAL = 6 * 60 * 60
DEFAULT_SETTINGS = {
    "interval": DEFAULT_INTERVAL,
    "timeout": 30,
    "workers": 8,
    "autostart": True,
    "crawl_from": "tracked",
    "seeds": [crawler_module.DEFAULT_SEED],
    "depth": 1,
    "crawl_workers": 8,
    "delay": 0.25,
    "crawl_timeout": 30,
}
LIMITS = {
    "interval": ("Time between checks", 60, 30 * 24 * 3600),
    "timeout": ("Timeout", 5, 120),
    "workers": ("Services at once", 1, 32),
    "depth": ("Levels to follow", 1, 10),
    "crawl_workers": ("Pages at once", 1, 32),
    "delay": ("Delay between pages", 0, 60),
    "crawl_timeout": ("Timeout", 5, 120),
}


def clean_settings(changes, min_interval=LIMITS["interval"][1]):
    """Validated copy of some settings; ValueError says what to correct."""
    clean = {}
    for key, value in changes.items():
        if key in LIMITS:
            label, low, high = LIMITS[key]
            low = min_interval if key == "interval" else low
            try:
                number = float(value)
            except (TypeError, ValueError):
                number = float("nan")
            if not low <= number <= high:  # also rejects NaN and infinity
                raise ValueError(f"{label} must be between {low} and {high}.")
            clean[key] = number if key == "delay" else int(number)
        elif key == "autostart":
            clean[key] = bool(value)
        elif key == "crawl_from" and value in ("tracked", "seeds"):
            clean[key] = value
        elif key == "seeds":
            lines = value.split() if isinstance(value, str) else list(value)
            urls = [normalize_onion_url(s if "://" in s else f"http://{s}") for s in lines]
            if not urls or None in urls:
                raise ValueError(
                    "Each start address must be a v3 onion address: 56 characters, then .onion."
                )
            clean[key] = sorted(set(urls))
        else:
            raise ValueError(f"Unknown setting: {key}")
    return clean


def load_settings(path):
    settings = dict(DEFAULT_SETTINGS)
    try:
        settings.update(clean_settings(json.loads(Path(path).read_text(encoding="utf-8"))))
    except FileNotFoundError:
        pass
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        logging.warning("Ignoring %s, using default settings: %s", path, exc)
    return settings


class ActivityLog(logging.Handler):
    """Keeps recent log lines of each job, told apart by thread name."""

    def __init__(self):
        super().__init__(logging.INFO)
        self.lines = {"pinger": deque(maxlen=200), "crawler": deque(maxlen=200)}

    def emit(self, record):
        lines = self.lines.get(record.threadName.split("_")[0])
        if lines is not None:
            lines.append({
                "time": record.created,
                "problem": record.levelno >= logging.WARNING,
                "text": record.getMessage(),
            })


class Job:
    """A background thread that can be started, asked to stop, and inspected."""

    name = None

    def __init__(self):
        self.stop_event = threading.Event()
        self.thread = None
        self.running = False
        self.error = None
        self.progress = None
        self.lock = threading.Lock()

    def _start_thread(self, *args):
        self.error = None
        self.stop_event.clear()
        self.running = True
        self.thread = threading.Thread(
            target=self._run, args=args, name=self.name, daemon=True
        )
        self.thread.start()

    def stop(self):
        """Ask the job to stop; False if it is still winding down after 10 s."""
        if self.running:
            self.stop_event.set()
            self.thread.join(timeout=10)
        return not self.running

    def status(self):
        progress = self.progress
        return {
            "running": self.running,
            "stopping": self.running and self.stop_event.is_set(),
            "error": self.error,
            "progress": dict(progress) if progress else None,
        }


class PingerManager(Job):
    name = "pinger"

    def __init__(self, db_path="onions.db", links_path=None, interval=DEFAULT_INTERVAL,
                 timeout=30, workers=8, simulate=False):
        super().__init__()
        self.db_path = Path(db_path)
        self.links_path = Path(links_path) if links_path else default_links_file()
        self.interval = interval
        self.timeout = timeout
        self.workers = workers
        self.simulate = simulate
        self.waiting_since = None

    def status(self):
        waiting_since = self.waiting_since
        return {
            **super().status(),
            "interval": self.interval,
            "next_run": waiting_since + self.interval if waiting_since else None,
        }

    def start(self):
        with self.lock:
            if self.running:
                return
            handle = lock_pinger(self.db_path)
            if handle is None:
                raise RuntimeError(
                    f"Another window or program is already running the pinger on {self.db_path.name}."
                )
            self._start_thread(handle)

    def _mark_sleep_gap(self, connection):
        """If the laptop slept, record the missed window as one aborted gap."""
        rows = connection.execute(
            """
            SELECT cycle_id, started_at, ended_at, status, total
            FROM cycles
            ORDER BY datetime(ended_at) DESC, cycle_id DESC
            LIMIT 2
            """
        ).fetchall()
        if len(rows) < 2:
            return
        previous, current = rows[1], rows[0]
        if previous["status"] != "completed":
            return
        current_started = datetime.fromisoformat(current["started_at"])
        previous_ended = datetime.fromisoformat(previous["ended_at"])
        if current_started.tzinfo is None:
            current_started = current_started.replace(tzinfo=timezone.utc)
        if previous_ended.tzinfo is None:
            previous_ended = previous_ended.replace(tzinfo=timezone.utc)
        gap_seconds = (current_started - previous_ended).total_seconds()
        if gap_seconds > self.interval * 1.5:
            connection.execute(
                """
                INSERT INTO cycles(started_at, ended_at, total, alive, status)
                VALUES (?, ?, ?, 0, 'aborted')
                """,
                (previous["ended_at"], current["started_at"], current["total"]),
            )
            connection.commit()

    def _wait_for_next_cycle(self):
        """Sleep until the next cycle is due; False when asked to stop.

        Wall-clock and re-read every second, so a changed interval applies at
        once and a cycle that came due while the laptop slept starts on wake.
        """
        self.waiting_since = time.time()
        try:
            while time.time() < self.waiting_since + self.interval:
                if self.stop_event.wait(1):
                    return False
            return not self.stop_event.is_set()
        finally:
            self.waiting_since = None

    def _run_one_cycle(self, connection):
        # Real addresses never go into the synthetic database.
        if not self.simulate and self.links_path.exists():
            add_services(connection, load_urls(self.links_path))
        urls = [row["url"] for row in connection.execute("SELECT url FROM urls ORDER BY url")]
        if not urls:
            raise RuntimeError("There are no services to check yet. Run the crawler first.")
        if self.simulate:
            simulate_cycle(connection, urls)
            logging.info("Simulated a check of %d services", len(urls))
            self._mark_sleep_gap(connection)
            return
        self.progress = progress = {"started": time.time()}
        try:
            if run_cycle(connection, urls, proxy=local_proxy(), timeout=self.timeout, workers=self.workers,
                         stop_event=self.stop_event, progress=progress):
                self._mark_sleep_gap(connection)
            elif not self.stop_event.is_set():
                raise RuntimeError(
                    f"The last check was recorded as a gap: {progress['aborted']}."
                )
        finally:
            self.progress = None

    def _run(self, lock_handle):
        logging.info("Pinger started")
        connection = None
        try:
            connection = connect_db(self.db_path)
            ensure_schema(connection)
            while True:
                try:
                    self._run_one_cycle(connection)
                    self.error = None
                except Exception as exc:  # run_cycle already recorded the gap
                    logging.exception("%s", exc)
                    self.error = str(exc)
                if not self._wait_for_next_cycle():
                    break
        finally:
            if connection is not None:
                connection.close()
            lock_handle.close()
            logging.info("Pinger stopped")
            self.running = False


class CrawlManager(Job):
    name = "crawler"

    def start(self, db_path, settings, links_path, edges_path):
        with self.lock:
            if not self.running:
                self.progress = {"started": time.time(), "ended": None, "outcome": None,
                                 "added": 0}
                self._start_thread(db_path, dict(settings), links_path, edges_path)

    def _run(self, db_path, settings, links_path, edges_path):
        progress = self.progress
        connection = None
        outcome = "failed"
        try:
            connection = connect_db(db_path)
            ensure_schema(connection)
            if settings["crawl_from"] == "tracked":
                seeds = [row["url"] for row in connection.execute(
                    f"SELECT url FROM ({SERVICES_SQL}) WHERE state IN ('steady', 'intermittent')"
                )]
                if not seeds:
                    raise RuntimeError(
                        "No tracked service was alive at the last check. "
                        "Enter your own start addresses instead."
                    )
            else:
                seeds = settings["seeds"]
            logging.info("Crawl started. Start addresses: %d", len(seeds))
            proxy = local_proxy()
            healthy, message = check_tor(proxy)
            logging.info(message)
            if not healthy:
                raise RuntimeError("Tor is not working, so the crawl did not start.")

            def save(urls):
                # Saved page by page, so stopping or a crash loses nothing.
                progress["added"] += add_services(connection, urls)

            crawl = crawler_module.OnionCrawler(
                proxy, settings["crawl_timeout"], settings["crawl_workers"],
                settings["delay"],
            )
            urls, edges = crawl.crawl(sorted(seeds), settings["depth"],
                                      self.stop_event, progress, save)
            if self.stop_event.is_set():
                outcome = "stopped"  # keep the previous complete crawl's files
            elif not progress["fetched"]:
                raise RuntimeError("None of the start addresses answered.")
            else:
                crawler_module.write_outputs(urls, edges, links_path, edges_path)
                outcome = "completed"
            logging.info("Crawl %s: %d new services", outcome, progress["added"])
        except Exception as exc:
            logging.exception("%s", exc)
            self.error = str(exc)
        finally:
            if connection is not None:
                connection.close()
            progress.update(ended=time.time(), outcome=outcome)
            self.running = False
