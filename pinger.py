import argparse
import logging
import signal
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime, timezone
from pathlib import Path

import requests

from database import connect_db, ensure_schema, lock_pinger, rebuild_url_stats
from tor_utils import DEFAULT_PROXY, check_tor, proxies
from url_utils import normalize_onion_url


DB_FILE = "onions.db"
INTERVAL = 6 * 60 * 60
TIMEOUT = 30
MAX_SUSPEND = 60  # seconds asleep mid-cycle before its results are discarded
USER_AGENT = "OnionChurnTracker/1.0"


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def default_links_file():
    return Path("links.txt")


def load_urls(path):
    urls = set()
    with Path(path).open(encoding="utf-8", errors="replace") as handle:
        for line in handle:
            url = normalize_onion_url(line)
            if url:
                urls.add(url)
    return sorted(urls)


def ping(url, proxy=DEFAULT_PROXY, timeout=TIMEOUT):
    """Any HTTP answer means alive, including a redirect or an error page."""
    try:
        # Never follow redirects: the target can be another host, whose failure
        # would mark this service dead. Never read the body: only the answer counts.
        with requests.get(
            url,
            proxies=proxies(proxy),
            timeout=timeout,
            allow_redirects=False,
            stream=True,
            headers={"User-Agent": USER_AGENT},
        ) as response:
            return "alive", response.status_code
    except requests.RequestException:
        return "dead", None


def _suspended_seconds():
    """Total time this machine has slept since boot (Linux clocks)."""
    return time.clock_gettime(time.CLOCK_BOOTTIME) - time.clock_gettime(time.CLOCK_MONOTONIC)


def _start_cycle(connection, total):
    cursor = connection.execute(
        """
        INSERT INTO cycles(started_at, total, alive, status)
        VALUES (?, ?, 0, 'aborted')
        """,
        (utc_now(), total),
    )
    connection.commit()
    return cursor.lastrowid


def _abort_cycle(connection, cycle_id, alive=0):
    connection.execute(
        "UPDATE cycles SET ended_at = ?, alive = ?, status = 'aborted' WHERE cycle_id = ?",
        (utc_now(), alive, cycle_id),
    )
    connection.commit()


def run_cycle(connection, urls, proxy=DEFAULT_PROXY, timeout=TIMEOUT, workers=8,
              stop_event=None, progress=None):
    """Ping every URL once; True if the cycle can be trusted and was recorded.

    A failed ping is tried again after the rest of the queue before the service
    is recorded dead: a single Tor circuit timeout is not a death.
    A progress dict, if given, is kept up to date for display.
    """
    slept_before = _suspended_seconds()
    cycle_id = _start_cycle(connection, len(urls))
    progress = {} if progress is None else progress
    progress.update(cycle_id=cycle_id, total=len(urls), tried=0, retries=0, retried=0,
                    alive=0, dead=0, aborted=None)
    healthy, message = check_tor(proxy, min(timeout, 20))
    logging.info(message)
    if not healthy:
        _abort_cycle(connection, cycle_id)
        progress["aborted"] = "Tor was not working"
        logging.error("Cycle %d aborted before pinging", cycle_id)
        return False

    observed_at = utc_now()
    alive = 0
    completed = 0
    executor = ThreadPoolExecutor(max_workers=workers)
    futures = {}
    retried = set()
    try:
        futures = {executor.submit(ping, url, proxy, timeout): url for url in urls}
        pending = set(futures)
        aborted = None
        while pending:
            if stop_event is not None and stop_event.is_set():
                aborted = "stop requested"
                break
            if _suspended_seconds() - slept_before > MAX_SUSPEND:
                aborted = "the machine slept during the cycle"
                break
            done, pending = wait(pending, timeout=0.25, return_when=FIRST_COMPLETED)
            for future in done:
                url = futures[future]
                status, status_code = future.result()
                progress["retried" if url in retried else "tried"] += 1
                if status == "dead" and url not in retried:
                    retried.add(url)
                    progress["retries"] += 1
                    retry = executor.submit(ping, url, proxy, timeout)
                    futures[retry] = url
                    pending.add(retry)
                    continue
                alive += status == "alive"
                completed += 1
                progress[status] += 1
                connection.execute(
                    """
                    INSERT INTO pings(url, status, status_code, timestamp, cycle_id)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (url, status, status_code, observed_at, cycle_id),
                )
                if completed % 100 == 0:
                    logging.info("Cycle %d: %d/%d complete", cycle_id, completed, len(urls))
            # Commit every pass: shows progress and never holds the write lock.
            connection.commit()
        # Tor can die mid-cycle, which looks exactly like mass service death.
        # Three tries, so one slow exit node does not discard a good cycle.
        if not aborted and not any(
            check_tor(proxy, min(timeout, 20))[0] for _ in range(3)
        ):
            aborted = "Tor stopped working during the cycle"
        if aborted:
            # Drop queued pings and record a gap.
            progress["aborted"] = aborted
            for future in futures:
                future.cancel()
            executor.shutdown(wait=False, cancel_futures=True)
            _abort_cycle(connection, cycle_id, alive)
            logging.warning("Cycle %d aborted after %d/%d pings: %s",
                            cycle_id, completed, len(urls), aborted)
            return False
        executor.shutdown(wait=True)
        connection.execute(
            """
            UPDATE cycles
            SET ended_at = ?, alive = ?, status = 'completed'
            WHERE cycle_id = ?
            """,
            (utc_now(), alive, cycle_id),
        )
        rebuild_url_stats(connection)
        connection.commit()
        logging.info("Cycle %d completed: %d alive / %d dead", cycle_id, alive, len(urls) - alive)
        return True
    except BaseException:
        for future in futures:
            future.cancel()
        executor.shutdown(wait=False, cancel_futures=True)
        _abort_cycle(connection, cycle_id, alive)
        logging.exception("Cycle %d aborted after %d/%d pings", cycle_id, completed, len(urls))
        raise


def parse_args():
    parser = argparse.ArgumentParser(description="Repeatedly ping onion URLs through Tor")
    parser.add_argument("--links", type=Path, default=None)
    parser.add_argument("--db", type=Path, default=Path(DB_FILE))
    parser.add_argument("--interval", type=float, default=INTERVAL, help="seconds")
    parser.add_argument("--timeout", type=float, default=TIMEOUT)
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--proxy", default=DEFAULT_PROXY)
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--verbose", action="store_true")
    return parser.parse_args()


def main():
    args = parse_args()
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    if args.interval <= 0 or args.timeout <= 0 or args.workers < 1:
        raise SystemExit("interval, timeout, and workers must be positive")

    links_path = args.links or default_links_file()
    if not links_path.exists():
        raise SystemExit(f"Links file not found: {links_path}")
    urls = load_urls(links_path)
    if not urls:
        raise SystemExit(f"No valid v3 onion URLs found in {links_path}")

    lock = lock_pinger(args.db)
    if lock is None:
        raise SystemExit(f"Another pinger is already running on {args.db}")
    connection = connect_db(args.db)
    ensure_schema(connection)
    first_seen = utc_now()
    connection.executemany(
        "INSERT OR IGNORE INTO urls(url, first_seen) VALUES (?, ?)",
        ((url, first_seen) for url in urls),
    )
    connection.commit()
    logging.info("Loaded %d unique v3 onion URLs", len(urls))

    stop_event = threading.Event()

    def stop(_signum, _frame):
        logging.info("Shutdown requested; finishing the current request cleanup")
        stop_event.set()

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)

    try:
        while not stop_event.is_set():
            run_cycle(connection, urls, args.proxy, args.timeout, args.workers, stop_event)
            if args.once:
                break
            logging.info("Next cycle in %.0f seconds", args.interval)
            stop_event.wait(args.interval)
    finally:
        connection.close()
        lock.close()


if __name__ == "__main__":
    main()
