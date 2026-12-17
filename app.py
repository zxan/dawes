import argparse
import json
import logging
import subprocess
import threading
from datetime import datetime, timezone
from html import escape
from pathlib import Path
from typing import Optional

from fastapi import Body, FastAPI, Query
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response

import crawler as crawler_module
import pinger as pinger_module
import report as report_module
from database import connect_db, ensure_schema, init_db
from demo_data import (DEFAULT_URL_COUNT, DEMO_DB_FILE, ensure_demo_data,
                       seed_demo, simulate_cycle)
from pinger import default_links_file, load_urls, run_cycle
from tor_utils import check_tor
from url_utils import normalize_onion_url


APP_TITLE = "Onion Churn Tracker"
STATIC_DIR = Path(__file__).resolve().parent / "static"
DB_FILE = "onions.db"
LINKS_FILE = "links.txt"
EDGES_FILE = "edges.json"
DEFAULT_INTERVAL = 6 * 60 * 60
DEMO_INTERVAL = 15
DEMO_MODE = False
LIVE_DB_FILE = DB_FILE
_live_interval = DEFAULT_INTERVAL

app = FastAPI(title=APP_TITLE)


_READABLE_API = {
    "/api/summary": "Summary",
    "/api/cycles": "Cycles",
    "/api/urls": "Services",
    "/api/graph": "Link graph",
}

_API_PAGE = """<!DOCTYPE html>
<html lang="en">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__ · Onion Churn Tracker</title>
<style>
  body { margin: 0; background: #101113; color: #edebe5;
    font: 13px/1.5 system-ui, -apple-system, "Segoe UI", Roboto, sans-serif; }
  header { display: flex; align-items: center; gap: 16px; padding: 16px 24px;
    border-bottom: 1px solid #272a2e; background: #17191c; }
  header h1 { margin: 0; font-family: Georgia, "Times New Roman", serif;
    font-size: 19px; font-weight: 600; }
  header .sub { font-family: ui-monospace, Menlo, Consolas, monospace;
    font-size: 10px; letter-spacing: .1em; text-transform: uppercase; color: #96978f; }
  header .spacer { margin-left: auto; }
  a { color: #edebe5; text-decoration: none;
    border-bottom: 1px solid #3d4146; }
  a:hover { color: #d9503a; border-color: #d9503a; }
  .back { font-family: ui-monospace, Menlo, Consolas, monospace; font-size: 11px;
    letter-spacing: .04em; }
  main { padding: 20px 24px 32px; }
  pre { margin: 0; padding: 16px; background: #17191c; border: 1px solid #272a2e;
    font: 12px/1.55 ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
    color: #d6d4cd; overflow-x: auto; white-space: pre; }
  .hint { margin-top: 10px; font-size: 11px; color: #96978f; }
</style>
<body>
<header>
  <h1>__TITLE__</h1>
  <span class="sub">Onion Churn Tracker · API data</span>
  <span class="spacer"></span>
  <a class="back" href="/">← Back to dashboard</a>
</header>
<main>
<pre>__BODY__</pre>
<p class="hint">Raw JSON: <a href="__PATH__?raw=1">__PATH__?raw=1</a></p>
</main>
</body>
</html>
"""


def _api_page_html(title, path, payload):
    try:
        pretty = json.dumps(json.loads(payload), indent=2, ensure_ascii=False)
    except ValueError:
        pretty = payload
    return (
        _API_PAGE.replace("__TITLE__", escape(title))
        .replace("__PATH__", escape(path))
        .replace("__BODY__", escape(pretty))
    )


@app.middleware("http")
async def readable_api_pages(request, call_next):
    """Show API JSON as a page with a back link when a browser opens it."""
    response = await call_next(request)
    path = request.url.path
    if (
        request.method == "GET"
        and path in _READABLE_API
        and "raw=1" not in (request.url.query or "")
        and "text/html" in request.headers.get("accept", "")
    ):
        chunks = []
        async for chunk in response.body_iterator:
            chunks.append(chunk)
        payload = b"".join(chunks).decode("utf-8", "replace")
        title = _READABLE_API[path]
        return HTMLResponse(
            _api_page_html(title, path, payload),
            status_code=response.status_code,
        )
    return response


class PingerManager:
    def __init__(
        self,
        db_path=DB_FILE,
        links_path=None,
        interval=DEFAULT_INTERVAL,
        timeout=30,
        workers=8,
        simulate=False,
    ):
        self.db_path = Path(db_path)
        self.links_path = Path(links_path) if links_path else default_links_file()
        self.interval = float(interval)
        if self.interval <= 0:
            raise ValueError("interval must be positive")
        self.timeout = timeout
        self.workers = workers
        self.simulate = simulate
        self.stop_event = threading.Event()
        self.thread = None
        self.running = False
        self.lock = threading.Lock()
        self.last_cycle = None
        self.urls_count = 0
        self.log = logging.getLogger("pinger-manager")

    def _now(self):
        return datetime.now(timezone.utc)

    def status(self):
        with self.lock:
            return {
                "running": self.running,
                "urls": self.urls_count,
                "interval": self.interval,
                "mode": "demo" if self.simulate else "live",
                "locked": DEMO_MODE and not self.simulate,
                "last_cycle": self.last_cycle,
            }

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

    def _load_urls_into_db(self, connection, urls):
        now = self._now().isoformat()
        connection.executemany(
            "INSERT OR IGNORE INTO urls(url, first_seen) VALUES (?, ?)",
            ((url, now) for url in urls),
        )
        connection.commit()

    def _run_loop(self):
        self.log.info("Background pinger started")
        connection = None
        try:
            connection = connect_db(self.db_path)
            ensure_schema(connection)
            while not self.stop_event.is_set():
                urls = load_urls(self.links_path)
                self._load_urls_into_db(connection, urls)
                urls = [
                    row["url"]
                    for row in connection.execute("SELECT url FROM urls ORDER BY url")
                ]
                with self.lock:
                    self.urls_count = len(urls)

                try:
                    if self.simulate:
                        success = simulate_cycle(connection, urls)
                    else:
                        success = run_cycle(
                            connection, urls, timeout=self.timeout,
                            workers=self.workers, stop_event=self.stop_event
                        )
                except Exception:  # pinger already aborts the cycle; keep daemon alive
                    self.log.exception("Pinger cycle error")
                    success = False

                self._refresh_last_cycle(connection)
                if success:
                    self._mark_sleep_gap(connection)
                    self._refresh_last_cycle(connection)

                if self.stop_event.wait(self.interval):
                    break
        finally:
            if connection is not None:
                connection.close()
            with self.lock:
                self.running = False
            self.log.info("Background pinger stopped")

    def _refresh_last_cycle(self, connection):
        row = connection.execute(
            """
            SELECT cycle_id, started_at, ended_at, total, alive, status
            FROM cycles ORDER BY datetime(started_at) DESC, cycle_id DESC LIMIT 1
            """
        ).fetchone()
        with self.lock:
            self.last_cycle = dict(row) if row else None

    def start(self):
        with self.lock:
            if self.running:
                return False
            self.running = True
            self.stop_event.clear()
        self.thread = threading.Thread(target=self._run_loop, daemon=True)
        self.thread.start()
        return True

    def stop(self):
        with self.lock:
            if not self.running:
                return False
            self.stop_event.set()
        if self.thread:
            # A cycle checks stop_event every 0.25s, so this returns quickly.
            self.thread.join(timeout=10)
            if self.thread.is_alive():
                return False
        with self.lock:
            self.running = False
        return True


pinger_manager = PingerManager()


def percentage(part, whole):
    return (part / whole * 100) if whole else 0.0


def conflicting_pinger(db_path):
    """Command line of a pinger.py already writing db_path, if there is one.

    Two pingers on one SQLite file interleave cycles and corrupt the run, so a
    second one must never be started implicitly. Parsing failures fall back to
    pinger.py's own default database, which errs toward reporting a conflict.
    """
    try:
        out = subprocess.run(
            ["pgrep", "-af", "pinger.py"], capture_output=True, text=True, check=False
        ).stdout
    except (OSError, ValueError):
        return None
    try:
        target = Path(db_path).resolve()
    except OSError:
        return None
    for line in out.splitlines():
        if "pinger.py" not in line or "pgrep" in line:
            continue
        tokens = line.split()
        other = pinger_module.DB_FILE
        for index, token in enumerate(tokens):
            if token == "--db" and index + 1 < len(tokens):
                other = tokens[index + 1]
            elif token.startswith("--db="):
                other = token.split("=", 1)[1]
        try:
            if Path(other).resolve() == target:
                return line.strip()
        except OSError:
            continue
    return None


@app.get("/", response_class=HTMLResponse)
def index():
    banner = _SYNTHETIC_BANNER.replace(
        '<div class="synthetic-banner"', '<div id="banner" class="synthetic-banner"', 1
    )
    if not DEMO_MODE:
        banner = banner.replace(' class="synthetic-banner"', ' class="synthetic-banner" hidden', 1)
    html = _DASHBOARD_HTML.replace("<!--BANNER-->", banner).replace(
        "<!--DBNAME-->", escape(Path(DB_FILE).name)
    )
    return HTMLResponse(html)


@app.get("/manifest.webmanifest")
def manifest():
    return JSONResponse(
        {
            "name": APP_TITLE,
            "short_name": "Onion Churn",
            "description": "Local Tor onion-service churn tracker.",
            "start_url": "/",
            "scope": "/",
            "display": "standalone",
            "background_color": "#ffffff",
            "theme_color": "#141414",
            "icons": [
                {"src": "/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
                {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
            ],
        },
        media_type="application/manifest+json",
    )


@app.get("/icon-192.png")
def icon_192():
    return FileResponse(STATIC_DIR / "icon-192.png", media_type="image/png")


@app.get("/icon-512.png")
def icon_512():
    return FileResponse(STATIC_DIR / "icon-512.png", media_type="image/png")


@app.get("/sw.js")
def service_worker():
    # No cache on purpose: the dashboard must always show fresh database state.
    script = (
        "self.addEventListener('install', () => self.skipWaiting());\n"
        "self.addEventListener('activate', (e) => e.waitUntil(self.clients.claim()));\n"
        "self.addEventListener('fetch', () => {});\n"
    )
    return Response(script, media_type="application/javascript",
                    headers={"Service-Worker-Allowed": "/"})


@app.get("/health")
def health():
    return {"status": "ok", "demo": DEMO_MODE}


@app.get("/api/summary")
def summary():
    connection = connect_db(DB_FILE)
    try:
        total = connection.execute("SELECT COUNT(*) FROM urls").fetchone()[0]
        completed = connection.execute(
            "SELECT COUNT(*) FROM cycles WHERE status='completed'"
        ).fetchone()[0]
        aborted = connection.execute(
            "SELECT COUNT(*) FROM cycles WHERE status='aborted'"
        ).fetchone()[0]
        ever_alive = connection.execute(
            "SELECT COUNT(*) FROM urls WHERE alive_pings > 0"
        ).fetchone()[0]
        current_alive = connection.execute(
            """
            SELECT COUNT(*)
            FROM pings
            WHERE status = 'alive'
              AND cycle_id = (
                  SELECT cycle_id FROM cycles
                  WHERE status = 'completed'
                  ORDER BY datetime(started_at) DESC, cycle_id DESC
                  LIMIT 1
              )
            """
        ).fetchone()[0]
        never_alive = connection.execute(
            "SELECT COUNT(*) FROM urls WHERE alive_pings = 0"
        ).fetchone()[0]
        always_alive = connection.execute(
            "SELECT COUNT(*) FROM urls WHERE total_pings > 0 AND alive_pings = total_pings"
        ).fetchone()[0]
        churned = connection.execute(
            """
            SELECT COUNT(DISTINCT alive.url)
            FROM pings alive
            JOIN cycles ac ON ac.cycle_id = alive.cycle_id AND ac.status='completed'
            WHERE alive.status='alive'
              AND EXISTS (
                  SELECT 1 FROM pings dead
                  JOIN cycles dc ON dc.cycle_id = dead.cycle_id AND dc.status='completed'
                  WHERE dead.url=alive.url AND dead.status='dead'
                    AND dc.started_at > ac.started_at
              )
            """
        ).fetchone()[0]
        churned_now = connection.execute(
            """
            SELECT COUNT(*)
            FROM urls u
            JOIN pings p ON p.url = u.url
            WHERE u.alive_pings > 0
              AND p.status = 'dead'
              AND p.cycle_id = (
                  SELECT cycle_id FROM cycles
                  WHERE status = 'completed'
                  ORDER BY datetime(started_at) DESC, cycle_id DESC
                  LIMIT 1
              )
            """
        ).fetchone()[0]
        last_cycle = connection.execute(
            """
            SELECT started_at, total, alive, status
            FROM cycles ORDER BY datetime(started_at) DESC, cycle_id DESC LIMIT 1
            """
        ).fetchone()
        status = pinger_manager.status()
    finally:
        connection.close()

    return JSONResponse(
        {
            "total": total,
            "completed_cycles": completed,
            "aborted_cycles": aborted,
            "current_alive": current_alive,
            "ever_alive": ever_alive,
            "ever_alive_pct": percentage(ever_alive, total),
            "never_alive": never_alive,
            "never_alive_pct": percentage(never_alive, total),
            "always_alive": always_alive,
            "always_alive_pct": percentage(always_alive, total),
            "churned": churned,
            "churned_pct": percentage(churned, total),
            "churned_now": churned_now,
            "churned_now_pct": percentage(churned_now, total),
            "last_cycle": dict(last_cycle) if last_cycle else None,
            "pinger_running": status["running"],
            "demo": DEMO_MODE,
            "db": Path(DB_FILE).name,
        }
    )


@app.get("/api/cycles")
def cycles():
    connection = connect_db(DB_FILE)
    try:
        rows = connection.execute(
            """
            SELECT cycle_id, started_at, ended_at, total, alive, status
            FROM cycles ORDER BY datetime(started_at), cycle_id
            """
        ).fetchall()
    finally:
        connection.close()
    return JSONResponse([dict(row) for row in rows])


@app.get("/api/urls")
def url_table(
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    search: Optional[str] = Query(None),
    sort: str = Query("url"),
    direction: str = Query("asc"),
):
    allowed_sorts = {"url", "first_seen", "last_alive", "total_pings", "alive_pings", "uptime"}
    if sort not in allowed_sorts:
        sort = "url"
    if direction not in {"asc", "desc"}:
        direction = "asc"

    connection = connect_db(DB_FILE)
    try:
        where = ""
        params = []
        if search:
            where = "WHERE url LIKE ?"
            params.append(f"%{search}%")

        order_column = (
            "alive_pings * 1.0 / NULLIF(total_pings, 0)" if sort == "uptime" else sort
        )
        order_sql = f"ORDER BY {order_column} {direction.upper()}, url ASC"

        total = connection.execute(f"SELECT COUNT(*) FROM urls {where}", params).fetchone()[0]

        rows = connection.execute(
            f"""
            SELECT url, first_seen, last_alive, total_pings, alive_pings
            FROM urls {where}
            {order_sql}
            LIMIT ? OFFSET ?
            """,
            params + [page_size, (page - 1) * page_size],
        ).fetchall()

        # Only this page's URLs need a current status, and only their newest
        # completed-cycle ping. The ordering key matches the old Python-side
        # "first row wins" pass, so ids out of step with cycle time still
        # resolve the same way.
        last_status = {}
        page_urls = [row["url"] for row in rows]
        if page_urls:
            placeholders = ",".join("?" * len(page_urls))
            last_status = {
                row["url"]: row["status"]
                for row in connection.execute(
                    f"""
                    SELECT url, status FROM (
                        SELECT p.url, p.status,
                               ROW_NUMBER() OVER (
                                   PARTITION BY p.url
                                   ORDER BY datetime(c.started_at) DESC, p.id DESC
                               ) AS rn
                        FROM pings p
                        JOIN cycles c ON c.cycle_id = p.cycle_id
                        WHERE c.status='completed' AND p.url IN ({placeholders})
                    )
                    WHERE rn = 1
                    """,
                    page_urls,
                ).fetchall()
            }
    finally:
        connection.close()

    items = []
    for row in rows:
        total_pings = row["total_pings"]
        alive_pings = row["alive_pings"]
        uptime = (alive_pings / total_pings * 100) if total_pings else 0.0
        items.append(
            {
                "url": row["url"],
                "first_seen": row["first_seen"],
                "last_alive": row["last_alive"],
                "total_pings": total_pings,
                "alive_pings": alive_pings,
                "uptime_pct": uptime,
                "current_status": last_status.get(row["url"], "unknown"),
            }
        )

    return JSONResponse(
        {
            "page": page,
            "page_size": page_size,
            "total": total,
            "total_pages": max(1, (total + page_size - 1) // page_size),
            "items": items,
        }
    )


@app.get("/api/pinger/status")
def pinger_status():
    return JSONResponse(pinger_manager.status())


@app.post("/api/pinger/start")
def pinger_start():
    if DEMO_MODE and not pinger_manager.simulate:
        return JSONResponse(
            {
                "started": False,
                "error": "serving synthetic demo data read-only; a live pinger "
                         "would write real results into the demo database",
                **pinger_manager.status(),
            },
            status_code=409,
        )
    blocker = conflicting_pinger(pinger_manager.db_path)
    if blocker:
        return JSONResponse(
            {
                "started": False,
                "error": f"another pinger is already writing "
                         f"{pinger_manager.db_path}: {blocker}",
                **pinger_manager.status(),
            },
            status_code=409,
        )
    ok = pinger_manager.start()
    return JSONResponse({"started": ok, **pinger_manager.status()})


@app.post("/api/pinger/stop")
def pinger_stop():
    ok = pinger_manager.stop()
    return JSONResponse({"stopped": ok, **pinger_manager.status()})


@app.post("/api/mode")
def set_mode(payload: dict = Body(...)):
    """Switch the running app between live and synthetic demo data."""
    global DB_FILE, DEMO_MODE, _live_interval
    mode = (payload or {}).get("mode")
    if mode not in ("demo", "live"):
        return JSONResponse({"error": "mode must be 'demo' or 'live'"}, status_code=400)
    current = "demo" if DEMO_MODE else "live"
    if mode == current:
        return JSONResponse({"changed": False, "mode": current,
                             "demo": DEMO_MODE, **pinger_manager.status()})
    if pinger_manager.running and not pinger_manager.stop():
        return JSONResponse(
            {"error": "pinger is still finishing a cycle; try again in a moment"},
            status_code=409,
        )
    if mode == "demo":
        _live_interval = pinger_manager.interval
        ensure_demo_data(DEMO_DB_FILE)
        DB_FILE = DEMO_DB_FILE
        DEMO_MODE = True
        pinger_manager.db_path = Path(DB_FILE)
        pinger_manager.simulate = True
        pinger_manager.interval = DEMO_INTERVAL
    else:
        DB_FILE = LIVE_DB_FILE
        DEMO_MODE = False
        init_db(DB_FILE)
        pinger_manager.db_path = Path(DB_FILE)
        pinger_manager.simulate = False
        pinger_manager.interval = _live_interval
    with pinger_manager.lock:
        pinger_manager.last_cycle = None
        pinger_manager.urls_count = 0
    if mode == "demo":
        pinger_manager.start()
    return JSONResponse({"changed": True, "mode": mode, "demo": DEMO_MODE,
                         "db": DB_FILE, **pinger_manager.status()})


@app.post("/api/pinger/interval")
def set_pinger_interval(payload: dict = Body(...)):
    global _live_interval
    try:
        value = float((payload or {}).get("interval"))
    except (TypeError, ValueError):
        return JSONResponse({"error": "interval must be a number of seconds"}, status_code=400)
    if value <= 0:
        return JSONResponse({"error": "interval must be positive"}, status_code=400)
    pinger_manager.interval = value
    if not DEMO_MODE:
        _live_interval = value
    return JSONResponse({"interval": pinger_manager.interval, **pinger_manager.status()})


@app.get("/api/graph")
def graph():
    edges_path = Path(EDGES_FILE)
    if not edges_path.exists():
        return JSONResponse({"nodes": [], "edges": []})
    data = json.loads(edges_path.read_text(encoding="utf-8"))
    nodes = set(data.keys())
    targets = {t for targets_list in data.values() for t in targets_list}
    nodes |= targets
    edges = [
        {"source": s, "target": t}
        for s, targets_list in data.items()
        for t in targets_list
    ]
    return JSONResponse({"nodes": sorted(nodes), "edges": edges[:5000]})


def run_crawl_cli(seed=None, depth=3, workers=8, delay=0.25, timeout=30,
                  links=LINKS_FILE, edges=EDGES_FILE):
    if depth < 1 or workers < 1 or delay < 0 or timeout <= 0:
        raise SystemExit("depth/workers/timeout must be positive and delay cannot be negative")
    seeds = seed or [crawler_module.DEFAULT_SEED]
    seeds = [normalize_onion_url(s) for s in seeds]
    if any(s is None for s in seeds):
        raise SystemExit("Invalid seed URL")
    healthy, message = check_tor(crawler_module.DEFAULT_PROXY, min(timeout, 20))
    logging.info(message)
    if not healthy:
        raise SystemExit("Refusing to crawl without a verified Tor connection")
    crawler = crawler_module.OnionCrawler(crawler_module.DEFAULT_PROXY, timeout, workers, delay)
    urls, page_edges = crawler.crawl(sorted(set(seeds)), depth)
    crawler_module.write_outputs(urls, page_edges, links, edges)
    connection = connect_db(DB_FILE)
    ensure_schema(connection)
    now = datetime.now(timezone.utc).isoformat()
    connection.executemany(
        "INSERT OR IGNORE INTO urls(url, first_seen) VALUES (?, ?)",
        ((url, now) for url in urls),
    )
    connection.commit()
    connection.close()
    logging.info("Crawl imported: %d URLs into %s", len(urls), DB_FILE)


def run_report_cli():
    report_module.report(DB_FILE)


def run_demo_cli(cycles=12, urls=DEFAULT_URL_COUNT):
    global DB_FILE
    DB_FILE = DEMO_DB_FILE
    result = seed_demo(DB_FILE, cycles=cycles, url_count=urls)
    logging.info(
        "Demo database ready: %(urls)d URLs, %(completed_cycles)d completed cycles, "
        "%(aborted_cycles)d gap",
        result,
    )
    report_module.report(DB_FILE)


def _configure_runtime(interval, demo, db, no_pinger):
    global DEMO_MODE, DB_FILE, LIVE_DB_FILE, _live_interval
    if db:
        DB_FILE = db
        LIVE_DB_FILE = db
    if demo:
        # Demo cycles are fabricated; keep them off the real collection DB.
        DB_FILE = DEMO_DB_FILE
    # Anything served out of the demo database is synthetic, however we got here.
    DEMO_MODE = demo or Path(DB_FILE).name == DEMO_DB_FILE
    if not DEMO_MODE:
        LIVE_DB_FILE = DB_FILE
        _live_interval = interval
    elif not demo:
        # Served demo DB directly: keep its interval for a later live switch.
        _live_interval = DEFAULT_INTERVAL
    # The pinger must follow the served database, never the default, or it would
    # write to onions.db while the dashboard reads something else.
    pinger_manager.db_path = Path(DB_FILE)
    pinger_manager.interval = interval
    pinger_manager.simulate = demo
    init_db(DB_FILE)
    if demo:
        seeded = ensure_demo_data(DB_FILE)
        if seeded:
            logging.info("Seeded demo history: %s", seeded)
    if not no_pinger:
        blocker = conflicting_pinger(DB_FILE)
        if blocker:
            raise SystemExit(
                f"Refusing to start a background pinger: another pinger is already "
                f"writing {DB_FILE}, and two writers corrupt the run.\n  {blocker}\n"
                f"Serve read-only with:  python app.py server --no-pinger"
                + (f" --db {db}" if db else "")
            )
        pinger_manager.start()


def start_server(port=8000, no_pinger=False, interval=DEFAULT_INTERVAL, demo=False,
                 db=None):
    import uvicorn

    _configure_runtime(interval=interval, demo=demo, db=db, no_pinger=no_pinger)
    try:
        uvicorn.run(app, host="127.0.0.1", port=port, log_level="info")
    finally:
        pinger_manager.stop()


def _import_webview():
    """Import pywebview, borrowing system PyGObject when the venv lacks it."""
    import glob
    import os
    import sys

    try:
        import gi  # noqa: F401
    except ImportError:
        # pywebview's GTK backend needs PyGObject from the system packages.
        system_paths = (
            glob.glob("/usr/lib64/python3.*/site-packages")
            + glob.glob("/usr/lib/python3/dist-packages")
            + glob.glob("/usr/lib64/python3.*/dist-packages")
        )
        for path in system_paths:
            if os.path.isdir(os.path.join(path, "gi")) and path not in sys.path:
                sys.path.append(path)
                try:
                    import gi  # noqa: F401
                    break
                except ImportError:
                    sys.path.remove(path)
                    continue
    try:
        import webview
        return webview
    except ImportError:
        pass
    raise SystemExit(
        "The standalone desktop window needs pywebview and a system web view.\n"
        "Install them, then run the app again:\n"
        "  python -m pip install -r requirements.txt\n"
        "  sudo dnf install python3-gobject webkit2gtk4.1   # Fedora\n"
        "Use 'python app.py server' to serve in a browser instead."
    )


def _pick_port(preferred):
    import socket

    for port in (preferred, 0):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.bind(("127.0.0.1", port))
            return sock.getsockname()[1]
        except OSError:
            continue
        finally:
            sock.close()
    raise SystemExit(f"Cannot find a free local port starting at {preferred}")


def start_desktop(port=8000, no_pinger=False, interval=DEFAULT_INTERVAL, demo=False,
                  db=None):
    """Open the dashboard in a standalone desktop window (no browser)."""
    import time

    import uvicorn

    webview = _import_webview()
    _configure_runtime(interval=interval, demo=demo, db=db, no_pinger=no_pinger)
    actual_port = _pick_port(port)
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=actual_port, log_level="warning")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(200):
        if server.started:
            break
        if not thread.is_alive():
            pinger_manager.stop()
            raise SystemExit("The local dashboard server failed to start")
        time.sleep(0.05)
    else:
        server.should_exit = True
        pinger_manager.stop()
        raise SystemExit("The local dashboard server did not start in time")

    webview.create_window(
        APP_TITLE,
        f"http://127.0.0.1:{actual_port}/",
        width=1320,
        height=880,
        min_size=(900, 560),
        text_select=True,
    )
    try:
        webview.start()
    finally:
        pinger_manager.stop()
        server.should_exit = True
        thread.join(timeout=5)


def parse_args():
    parser = argparse.ArgumentParser(description=APP_TITLE)
    sub = parser.add_subparsers(dest="command")

    crawl_parser = sub.add_parser("crawl", help="Run a crawl and import URLs into the database")
    crawl_parser.add_argument("--seed", action="append", default=None)
    crawl_parser.add_argument("--depth", type=int, default=3)
    crawl_parser.add_argument("--workers", type=int, default=8)
    crawl_parser.add_argument("--delay", type=float, default=0.25)
    crawl_parser.add_argument("--timeout", type=float, default=30)
    crawl_parser.add_argument("--links", default=LINKS_FILE)
    crawl_parser.add_argument("--edges", default=EDGES_FILE)

    sub.add_parser("report", help="Print the churn report to the terminal")

    demo_parser = sub.add_parser("demo", help="Seed realistic demo churn data")
    demo_parser.add_argument("--cycles", type=int, default=12)
    demo_parser.add_argument("--urls", type=int, default=DEFAULT_URL_COUNT)

    for name, help_text in (
        ("app", "Open the standalone desktop app (default, no browser)"),
        ("server", "Start the local web server for a browser"),
    ):
        parser_options = sub.add_parser(
            name, aliases=["desktop"] if name == "app" else [], help=help_text
        )
        parser_options.add_argument("--port", type=int, default=8000)
        parser_options.add_argument("--interval", type=float, default=DEFAULT_INTERVAL)
        parser_options.add_argument(
            "--db", default=None,
            help=f"database to serve (default: {DB_FILE})",
        )
        parser_options.add_argument("--no-pinger", action="store_true")
        parser_options.add_argument(
            "--demo",
            action="store_true",
            help="Start in demo mode with fast simulated cycles",
        )
    return parser.parse_args()


def main():
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )
    args = parse_args()

    if args.command == "crawl":
        run_crawl_cli(
            seed=args.seed,
            depth=args.depth,
            workers=args.workers,
            delay=args.delay,
            timeout=args.timeout,
            links=args.links,
            edges=args.edges,
        )
        return

    if args.command == "report":
        run_report_cli()
        return

    if args.command == "demo":
        if args.cycles < 3:
            raise SystemExit("--cycles must be at least 3")
        run_demo_cli(cycles=args.cycles, urls=args.urls)
        return

    # default: standalone desktop app (server is still available explicitly)
    interval = getattr(args, "interval", DEFAULT_INTERVAL)
    if interval <= 0:
        raise SystemExit("--interval must be positive")
    launcher = start_server if args.command == "server" else start_desktop
    launcher(
        port=getattr(args, "port", 8000),
        no_pinger=getattr(args, "no_pinger", False),
        interval=interval,
        demo=getattr(args, "demo", False),
        db=getattr(args, "db", None),
    )


# Not dismissible by design: no control, and re-rendered on every request.
_SYNTHETIC_BANNER = (
    '<div class="synthetic-banner" role="alert">DEMO DATA — SYNTHETIC</div>'
)

_DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="en">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="theme-color" content="#141414">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black">
<link rel="manifest" href="/manifest.webmanifest">
<link rel="icon" type="image/png" href="/icon-192.png">
<link rel="apple-touch-icon" href="/icon-192.png">
<title>Onion Churn Tracker</title>
<style>
:root {
  --bg: #101113;
  --panel: #17191c;
  --panel-2: #1d2024;
  --ink: #edebe5;
  --muted: #96978f;
  --faint: #6c6e69;
  --rule: #272a2e;
  --rule-strong: #3d4146;
  --accent: #d9503a;
  --accent-soft: #2c1916;
  --mono: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  --sans: system-ui, -apple-system, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
  --serif: Georgia, "Iowan Old Style", "Times New Roman", serif;
}
* { box-sizing: border-box; }
[hidden] { display: none !important; }
body {
  font-family: var(--sans);
  margin: 0; background: var(--bg); color: var(--ink);
  font-size: 13px; line-height: 1.45;
  -webkit-font-smoothing: antialiased;
}
a { color: inherit; }
.figure { font-variant-numeric: tabular-nums; }
.synthetic-banner {
  position: sticky; top: 0; z-index: 20;
  background: var(--accent); color: #fff;
  font-size: 11px; font-weight: 700; letter-spacing: .18em; text-transform: uppercase;
  text-align: center; padding: 7px 24px;
  border-bottom: 1px solid var(--accent);
}
header {
  display: flex; align-items: flex-end; justify-content: space-between;
  gap: 24px; padding: 24px 28px 20px; border-bottom: 1px solid var(--rule);
  flex-wrap: wrap;
}
.brand { display: flex; align-items: center; gap: 14px; }
.brand .mark {
  width: 34px; height: 34px; border: 1px solid var(--accent);
  display: grid; place-items: center; color: var(--accent);
  font-family: var(--mono); font-size: 15px; font-weight: 700; flex: none;
}
.brand .kicker {
  font-family: var(--mono); font-size: 10px; letter-spacing: .16em;
  text-transform: uppercase; color: var(--muted); margin-bottom: 5px;
}
.brand h1 {
  margin: 0; font-family: var(--serif); font-size: 27px; font-weight: 600;
  letter-spacing: -.01em; line-height: 1.05;
}
.brand .tagline { margin-top: 5px; font-size: 12px; color: var(--muted); }
.meta { display: flex; gap: 26px; flex-wrap: wrap; }
.meta-item { display: flex; flex-direction: column; gap: 4px; min-width: 0; }
.meta-item .k {
  font-family: var(--mono); font-size: 9px; letter-spacing: .12em;
  text-transform: uppercase; color: var(--faint);
}
.meta-item b, .meta-item span {
  font-size: 11px; font-variant-numeric: tabular-nums; white-space: nowrap;
}
.meta-item b { font-weight: 600; }
#pinger-running { font-family: var(--mono); }
#pinger-running.running { color: var(--accent); }
#pinger-running.running::before {
  content: ""; display: inline-block; width: 6px; height: 6px;
  background: var(--accent); margin-right: 6px; vertical-align: 1px;
}

.pipeline {
  display: flex; align-items: center; gap: 14px; flex-wrap: wrap;
  padding: 10px 28px; border-bottom: 1px solid var(--rule);
  font-family: var(--mono); font-size: 10px; letter-spacing: .04em;
  color: var(--muted); background: #0c0d0f;
}
.pipeline .step b {
  color: var(--ink); font-weight: 700; letter-spacing: .12em;
  text-transform: uppercase; margin-right: 6px;
}
.pipeline .step i { font-style: normal; color: var(--accent); margin-right: 6px; }
.pipeline .arrow { color: var(--faint); }

/* Tiles: hairline grid of flat panels, label above figure. */
.tiles {
  display: grid; grid-template-columns: repeat(6, minmax(0, 1fr));
  gap: 1px; background: var(--rule); border: 1px solid var(--rule);
  margin: 20px 28px 0;
}
.tile { padding: 16px 20px 18px; background: var(--panel); min-width: 0; }
.tile .l {
  font-family: var(--mono); font-size: 9px; letter-spacing: .12em;
  text-transform: uppercase; color: var(--muted); margin-bottom: 8px;
  white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
}
.tile .v {
  font-family: var(--mono); font-size: 30px; font-weight: 600;
  letter-spacing: -.03em; line-height: 1.05; font-variant-numeric: tabular-nums;
}
.tile .s {
  margin-top: 6px; font-size: 11px; color: var(--muted);
  font-variant-numeric: tabular-nums;
}
.tile.accent { box-shadow: inset 0 2px 0 var(--accent); }
.tile.accent .v { color: var(--accent); }

.controls {
  display: flex; align-items: center; gap: 8px; padding: 12px 28px;
  border-bottom: 1px solid var(--rule); background: var(--panel);
  flex-wrap: wrap;
}
.controls .spacer { margin-left: auto; }
button {
  font: inherit; font-size: 11px; font-weight: 600; letter-spacing: .02em;
  color: var(--ink); background: var(--panel-2);
  border: 1px solid var(--rule-strong); padding: 6px 13px; cursor: pointer;
  border-radius: 0;
}
button:hover:not(:disabled) { border-color: var(--ink); color: #fff; }
button:focus-visible, input:focus-visible, a:focus-visible {
  outline: 2px solid var(--accent); outline-offset: 1px;
}
button:disabled { color: var(--faint); border-color: var(--rule); background: transparent; cursor: not-allowed; }
button.active, button.active:hover:not(:disabled) {
  background: var(--accent); color: #fff; border-color: var(--accent);
}
button.primary:not(:disabled):not(.active) { border-color: var(--accent); color: var(--accent); }
button.primary:not(:disabled):not(.active):hover { background: var(--accent); color: #fff; }
.tabs { display: flex; align-items: center; gap: 2px; }
.tab {
  border: 0; border-bottom: 2px solid transparent; background: transparent;
  padding: 7px 14px 6px; font-family: var(--mono); font-size: 10px; font-weight: 700;
  letter-spacing: .12em; text-transform: uppercase; color: var(--muted);
}
.tab:hover:not(:disabled) { color: var(--ink); border-bottom-color: var(--rule-strong); }
.tab.active, .tab.active:hover:not(:disabled) {
  background: transparent; color: var(--ink); border-color: transparent;
  border-bottom-color: var(--accent);
}
.tab .count { color: var(--faint); font-weight: 500; margin-left: 5px; }
.control-label {
  font-family: var(--mono); font-size: 9px; letter-spacing: .12em;
  text-transform: uppercase; color: var(--faint); margin-left: 10px;
}
.control-sep { width: 1px; height: 22px; background: var(--rule); margin: 0 4px; }
.action-note {
  padding: 8px 28px; font-family: var(--mono); font-size: 11px;
  border-bottom: 1px solid var(--rule); background: var(--accent-soft);
  color: #f0c9c1;
}
.action-note.error { background: #3a1512; color: #ffb4a8; }
section {
  padding: 20px 28px 24px; margin: 16px 28px 24px;
  background: var(--panel); border: 1px solid var(--rule);
}
.sec-head { display: flex; align-items: center; gap: 12px; margin-bottom: 14px; }
.sec-head .spacer { margin-left: auto; }
h2 {
  font-family: var(--serif); font-size: 17px; font-weight: 600;
  letter-spacing: 0; color: var(--ink); margin: 0;
}
.sec-head .sub { font-size: 11px; color: var(--muted); }
.chart-wrap { position: relative; }
canvas { width: 100%; height: 300px; display: block; }
#chart-tip {
  position: absolute; display: none; pointer-events: none; z-index: 5;
  background: var(--ink); color: #141517; border: 1px solid var(--ink);
  font-family: var(--mono); font-size: 10px; line-height: 1.5;
  padding: 6px 8px; white-space: nowrap;
}
#chart-tip .t { color: #5a5c58; }

.tbar { display: flex; align-items: center; gap: 12px; margin-bottom: 12px; flex-wrap: wrap; }
input[type=text], input[type=number] {
  font: inherit; font-size: 11px; font-family: var(--mono);
  border: 1px solid var(--rule-strong); padding: 7px 10px; width: 320px;
  max-width: 100%; color: var(--ink); background: #0e0f11; border-radius: 0;
}
input[type=number] { width: 84px; padding: 5px 7px; }
input[type=text]::placeholder { color: var(--faint); }
.mode-switch { display: flex; align-items: center; gap: 0; }
.mode-switch button { border-right-width: 0; }
.mode-switch button:last-child { border-right-width: 1px; }
.interval-box { display: flex; align-items: center; gap: 6px; }
.note { font-size: 11px; color: var(--muted); font-variant-numeric: tabular-nums; }
.note a { color: var(--muted); text-decoration: none; border-bottom: 1px solid var(--rule-strong); }
.note a:hover { color: var(--ink); border-color: var(--ink); }
.note.spacer { margin-left: auto; }

table { width: 100%; border-collapse: collapse; font-size: 12px; table-layout: fixed; }
.table-wrap { overflow-x: auto; }
@media (max-width: 760px) { table { min-width: 720px; } }
th {
  text-align: left; font-family: var(--mono); font-size: 10px; font-weight: 600;
  letter-spacing: .08em; text-transform: uppercase; color: var(--muted);
  padding: 0 10px 9px 0; border-bottom: 1px solid var(--rule-strong);
  cursor: pointer; white-space: nowrap; user-select: none;
}
th:hover { color: var(--ink); }
th.sorted { color: var(--ink); }
th .arrow { display: inline-block; width: 8px; color: var(--accent); }
td {
  padding: 7px 10px 7px 0; border-bottom: 1px solid var(--rule);
  overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
tbody tr:hover td { background: var(--panel-2); }
td.u { font-family: var(--mono); font-size: 11px; }
td.u a { color: var(--ink); text-decoration: none; }
td.u a:hover { text-decoration: underline; color: var(--accent); }
th.n, td.n { text-align: right; font-variant-numeric: tabular-nums; }
.dot { display: inline-block; width: 6px; height: 6px; margin-right: 6px; vertical-align: 1px; }
.dot.alive { background: var(--accent); }
.dot.dead { background: var(--faint); }
.dot.unknown { background: transparent; border: 1px solid var(--faint); }
.status {
  display: inline-block; font-family: var(--mono); font-size: 10px;
  letter-spacing: .08em; text-transform: uppercase;
  padding: 1px 6px; border: 1px solid var(--rule-strong); color: var(--muted);
}
.status.alive { color: var(--accent); border-color: var(--accent); background: var(--accent-soft); }
.status.unknown { border-style: dashed; color: var(--faint); }
.pager { display: flex; align-items: center; gap: 8px; margin-top: 14px; }
.pager .range {
  color: var(--muted); font-size: 11px; font-variant-numeric: tabular-nums; margin-left: 4px;
}
footer {
  display: flex; align-items: center; gap: 16px; flex-wrap: wrap;
  padding: 14px 28px 20px; border-top: 1px solid var(--rule);
  font-size: 11px; color: var(--muted); background: var(--panel);
}
footer .spacer { margin-left: auto; }
footer .links { font-family: var(--mono); font-size: 10px; letter-spacing: .06em; }
footer a { color: var(--muted); text-decoration: none; border-bottom: 1px solid var(--rule-strong); }
footer a:hover { color: var(--ink); border-color: var(--ink); }
@media (max-width: 1000px) {
  .tiles { grid-template-columns: repeat(3, minmax(0, 1fr)); }
}
@media (max-width: 640px) {
  header, .controls, section, footer, .pipeline, .action-note {
    padding-left: 16px; padding-right: 16px;
  }
  .tiles { margin-left: 16px; margin-right: 16px; grid-template-columns: repeat(2, minmax(0, 1fr)); }
  section { margin-left: 16px; margin-right: 16px; }
}
</style>
<body>
<!--BANNER-->
<header>
  <div class="brand">
    <div class="mark" aria-hidden="true">O</div>
    <div>
      <div class="kicker">Tor network measurement · local instance</div>
      <h1>Onion Churn Tracker</h1>
      <div class="tagline">Crawl .onion services, ping them over Tor, measure how fast they die.</div>
    </div>
  </div>
  <div class="meta">
    <div class="meta-item"><span class="k">Database</span><b id="db-name"><!--DBNAME--></b></div>
    <div class="meta-item"><span class="k">Pinger</span><b id="pinger-running">stopped</b></div>
    <div class="meta-item"><span class="k">Last cycle</span><span id="last-cycle">—</span></div>
    <div class="meta-item"><span class="k">Refreshed</span><span id="updated">—</span></div>
  </div>
</header>

<div class="pipeline" aria-label="How it works">
  <span class="step"><i>01</i><b>Crawl</b> harvest v3 .onion links from a seed</span>
  <span class="arrow">→</span>
  <span class="step"><i>02</i><b>Ping</b> test every service through Tor SOCKS5</span>
  <span class="arrow">→</span>
  <span class="step"><i>03</i><b>Churn</b> track alive, dead and gaps per cycle</span>
</div>

<div class="controls">
  <nav class="tabs" role="tablist">
    <button id="tab-overview" class="tab active" role="tab" aria-selected="true" onclick="showView('overview')">Overview</button>
    <button id="tab-services" class="tab" role="tab" aria-selected="false" onclick="showView('services')">Services<span class="count" id="tab-count"></span></button>
  </nav>
  <span class="spacer"></span>
  <span class="control-label">Data</span>
  <div class="mode-switch" role="group" aria-label="Data mode">
    <button id="btn-mode-live" onclick="switchMode('live')">Live</button>
    <button id="btn-mode-demo" onclick="switchMode('demo')">Demo</button>
  </div>
  <span class="control-sep"></span>
  <label class="note interval-box">every
    <input type="number" id="interval" min="1" step="1" aria-label="Cycle interval in seconds"> s
  </label>
  <button id="btn-interval" onclick="saveInterval()">Set</button>
  <span class="control-sep"></span>
  <span class="control-label">Pinger</span>
  <button id="btn-start" class="primary" onclick="startPinger()">Start</button>
  <button id="btn-stop" onclick="stopPinger()" disabled>Stop</button>
</div>
<div class="action-note" id="action-note" role="status" hidden></div>

<div id="view-overview">
  <div class="tiles figure" id="tiles"></div>

  <section>
    <div class="sec-head">
      <h2>Services alive per cycle</h2>
      <span class="sub">one point per completed ping cycle</span>
      <span class="spacer note" id="chart-note"></span>
      <button id="btn-window" onclick="toggleWindow()">all history</button>
    </div>
    <div class="chart-wrap">
      <canvas id="chart"></canvas>
      <div id="chart-tip"></div>
    </div>
  </section>
</div>

<div id="view-services" hidden>
  <section>
    <div class="sec-head">
      <h2>Tracked services</h2>
      <span class="spacer note" id="table-count"></span>
    </div>
    <div class="tbar">
      <input type="text" id="search" placeholder="filter by address" spellcheck="false">
      <span class="note">page <span id="page-info">1</span> / <span id="page-total">1</span></span>
    </div>
    <div class="table-wrap">
    <table>
      <colgroup>
        <col><col style="width:150px"><col style="width:150px">
        <col style="width:84px"><col style="width:84px"><col style="width:110px">
      </colgroup>
      <thead><tr>
        <th data-col="url" onclick="sort('url')">Address <span class="arrow"></span></th>
        <th data-col="first_seen" onclick="sort('first_seen')">First seen <span class="arrow"></span></th>
        <th data-col="last_alive" onclick="sort('last_alive')">Last alive <span class="arrow"></span></th>
        <th class="n" data-col="uptime" onclick="sort('uptime')">Uptime <span class="arrow"></span></th>
        <th class="n" data-col="total_pings" onclick="sort('total_pings')">Pings <span class="arrow"></span></th>
        <th>Status</th>
      </tr></thead>
      <tbody id="url-body"></tbody>
    </table>
    </div>
    <div class="pager">
      <button id="btn-prev" onclick="changePage(-1)">Prev</button>
      <button id="btn-next" onclick="changePage(1)">Next</button>
      <span class="range" id="page-range"></span>
    </div>
  </section>
</div>

<footer>
  <span>Onion Churn Tracker · local instance</span>
  <span class="links">API views: <a href="/api/summary">summary</a> · <a href="/api/cycles">cycles</a> · <a href="/api/urls">services</a></span>
  <span class="spacer">SQLite data · Tor SOCKS5 127.0.0.1:9050</span>
</footer>

<script>
const INK = '#edebe5', MUTED = '#96978f', RULE = '#272a2e', ACCENT = '#d9503a', BREAK = '#5a5d60';
const MONO = '10px ui-monospace, SFMono-Regular, Menlo, Consolas, monospace';
const MONTHS = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
let state = {
  page:1, pageSize:50, search:'', sort:'url', dir:'asc', totalPages:1,
  chartAll:false, cycles:null, chartPoints:[], hoverIndex:null, view:'overview'
};

function showView(name){
  state.view = name;
  document.getElementById('view-overview').hidden = name !== 'overview';
  document.getElementById('view-services').hidden = name !== 'services';
  for(const v of ['overview', 'services']){
    const tab = document.getElementById('tab-' + v);
    const on = v === name;
    tab.classList.toggle('active', on);
    tab.setAttribute('aria-selected', on ? 'true' : 'false');
  }
  if(name === 'overview') requestAnimationFrame(drawChart);
  try { history.replaceState(null, '', name === 'overview' ? location.pathname : '#' + name); } catch(e) {}
}
const runningSpan = document.getElementById('pinger-running');
const btnStart = document.getElementById('btn-start');
const btnStop = document.getElementById('btn-stop');
const tip = document.getElementById('chart-tip');
const canvas = document.getElementById('chart');

async function load(){
  await Promise.all([loadSummary(), loadCycles(), loadUrls(), loadPinger()]);
}

function pad2(n){ return String(n).padStart(2, '0'); }
function stamp(iso){
  const d = new Date(iso);
  if(isNaN(d)) return iso || '—';
  return `${MONTHS[d.getMonth()]} ${pad2(d.getDate())} ${pad2(d.getHours())}:${pad2(d.getMinutes())}`;
}

function pct(v){ return (typeof v === 'number' ? v.toFixed(1) : '0.0') + '%'; }
async function loadSummary(){
  const r = await fetch('/api/summary'); const d = await r.json();
  document.getElementById('tiles').innerHTML = `
    <div class="tile"><div class="l">Services tracked</div><div class="v">${d.total}</div><div class="s">first seen in crawl or ping</div></div>
    <div class="tile accent"><div class="l">Alive in last cycle</div><div class="v">${d.current_alive}</div><div class="s">${pct(d.total ? d.current_alive / d.total * 100 : 0)} of tracked</div></div>
    <div class="tile"><div class="l">Ever alive</div><div class="v">${d.ever_alive}</div><div class="s">${pct(d.ever_alive_pct)} of tracked</div></div>
    <div class="tile"><div class="l">Never responded</div><div class="v">${d.never_alive}</div><div class="s">${pct(d.never_alive_pct)} of tracked</div></div>
    <div class="tile"><div class="l">Churned</div><div class="v">${d.churned_now}</div><div class="s">${pct(d.churned_now_pct)} dead after being alive</div></div>
    <div class="tile"><div class="l">Completed cycles</div><div class="v">${d.completed_cycles}</div><div class="s">${d.aborted_cycles} aborted gap${d.aborted_cycles === 1 ? '' : 's'}</div></div>
  `;
  const lc = document.getElementById('last-cycle');
  lc.textContent = d.last_cycle
    ? `${stamp(d.last_cycle.started_at)} · ${d.last_cycle.status}`
    : 'no cycles yet';
  document.getElementById('updated').textContent = stamp(new Date().toISOString());
  if(d.db) document.getElementById('db-name').textContent = d.db;
  document.getElementById('banner').hidden = !d.demo;
  const live = document.getElementById('btn-mode-live');
  const demo = document.getElementById('btn-mode-demo');
  live.classList.toggle('active', !d.demo);
  demo.classList.toggle('active', d.demo);
  live.setAttribute('aria-pressed', String(!d.demo));
  demo.setAttribute('aria-pressed', String(d.demo));
}

async function loadCycles(){
  const r = await fetch('/api/cycles');
  state.cycles = await r.json();
  drawChart();
}

function hideTip(){ tip.style.display = 'none'; }

function drawChart(){
  const cycles = state.cycles || [];
  const ctx = canvas.getContext('2d');
  const dpr = window.devicePixelRatio || 1;
  const rect = canvas.getBoundingClientRect();
  if(rect.width < 10 || rect.height < 10) return;
  canvas.width = rect.width * dpr; canvas.height = rect.height * dpr;
  ctx.scale(dpr, dpr);
  const w = rect.width, h = rect.height;
  const padL = 54, padR = 14, padT = 16, padB = 34;
  ctx.clearRect(0, 0, w, h);
  state.chartPoints = [];
  const message = (text) => {
    ctx.fillStyle = MUTED; ctx.font = MONO; ctx.fillText(text, padL, h/2);
    document.getElementById('chart-note').textContent = '';
    hideTip();
  };
  if(!cycles.length){ message('no cycles yet'); return; }

  const startedAt = (c) => Date.parse(c.started_at);
  const completedAll = cycles.filter(c => c.status === 'completed');
  // Default window: completed cycles only. A long run of aborted cycles then
  // collapses into one break instead of eating most of the x-axis.
  const series = state.chartAll ? cycles : completedAll;
  if(!series.length){ message('no completed cycles yet'); return; }
  const hidden = cycles.length - completedAll.length;
  document.getElementById('chart-note').textContent = state.chartAll
    ? `${completedAll.length} completed · ${hidden} aborted`
    : (hidden ? `${hidden} aborted cycle${hidden === 1 ? '' : 's'} hidden` : 'completed cycles only');

  // Median gap over completed cycles, used to spot unobserved stretches.
  const deltas = [];
  for(let k = 1; k < completedAll.length; k++) deltas.push(startedAt(completedAll[k]) - startedAt(completedAll[k-1]));
  const ranked = deltas.filter(d => d > 0).sort((a,b) => a - b);
  const median = ranked.length
    ? (ranked.length % 2 ? ranked[(ranked.length-1)/2] : (ranked[ranked.length/2-1] + ranked[ranked.length/2]) / 2)
    : 0;
  const fmtGap = (ms) => ms >= 86400000 ? `${Math.round(ms/86400000)}d gap` : `${Math.round(ms/3600000)}h gap`;
  // A break before series[k]: either an aborted cycle fell in between, or the
  // wait was far longer than usual. Either way it is unobserved time.
  const breaks = new Map();
  for(let k = 1; k < series.length; k++){
    if(series[k].status !== 'completed' || series[k-1].status !== 'completed') continue;
    const gap = startedAt(series[k]) - startedAt(series[k-1]);
    const abortedBetween = cycles.some(c => c.status !== 'completed'
      && startedAt(c) > startedAt(series[k-1]) && startedAt(c) < startedAt(series[k]));
    if(abortedBetween || (median > 0 && gap > 3*median)) breaks.set(k, fmtGap(gap));
  }

  // Y scale rounded up to a readable tick step.
  const peak = Math.max(...completedAll.map(c => c.alive), 1);
  const pow = Math.pow(10, Math.floor(Math.log10(peak)));
  const unit = peak/pow <= 1 ? 1 : peak/pow <= 2 ? 2 : peak/pow <= 5 ? 5 : 10;
  const yMax = unit * pow;
  const ticks = unit === 1 ? 4 : unit === 2 ? 4 : 5;
  const xScale = (i) => padL + (i / Math.max(series.length - 1, 1)) * (w - padL - padR);
  const yScale = (v) => h - padB - (v / yMax) * (h - padT - padB);

  // Gridlines and y labels.
  ctx.font = MONO; ctx.textBaseline = 'middle';
  for(let t = 0; t <= ticks; t++){
    const v = yMax * t / ticks, y = Math.round(yScale(v)) + 0.5;
    ctx.strokeStyle = RULE; ctx.lineWidth = 1;
    ctx.beginPath(); ctx.moveTo(padL, y); ctx.lineTo(w - padR, y); ctx.stroke();
    ctx.fillStyle = MUTED; ctx.textAlign = 'right';
    ctx.fillText(String(Math.round(v)), padL - 8, y);
  }
  ctx.save();
  ctx.translate(12, (padT + h - padB) / 2); ctx.rotate(-Math.PI/2);
  ctx.textAlign = 'center'; ctx.fillStyle = MUTED; ctx.fillText('services alive', 0, 0);
  ctx.restore();
  ctx.textBaseline = 'alphabetic';

  const breakMarks = [];
  const drawBreak = (x) => {
    ctx.save();
    ctx.strokeStyle = BREAK; ctx.setLineDash([3,3]); ctx.lineWidth = 1;
    ctx.beginPath(); ctx.moveTo(Math.round(x) + 0.5, padT); ctx.lineTo(Math.round(x) + 0.5, h - padB); ctx.stroke();
    ctx.restore();
    ctx.beginPath();
  };

  // Data line: 1px, single accent, broken at every unobserved stretch.
  ctx.strokeStyle = ACCENT; ctx.lineWidth = 1; ctx.beginPath();
  let inSegment = false;
  series.forEach((c, i) => {
    const x = xScale(i);
    if(c.status === 'completed'){
      if(inSegment && breaks.has(i)){
        ctx.stroke(); inSegment = false;
        const mid = (x + xScale(i-1)) / 2;
        drawBreak(mid);
        breakMarks.push({ x: mid, label: breaks.get(i) });
      }
      const y = yScale(c.alive);
      if(!inSegment){ ctx.moveTo(x, y); inSegment = true; } else ctx.lineTo(x, y);
    } else {
      if(inSegment){ ctx.stroke(); inSegment = false; }
      drawBreak(x);
    }
  });
  if(inSegment) ctx.stroke();

  series.forEach((c, i) => {
    if(c.status !== 'completed') return;
    const px = xScale(i), py = yScale(c.alive);
    state.chartPoints.push({ x: px, y: py, i });
    ctx.fillStyle = ACCENT;
    ctx.beginPath(); ctx.arc(px, py, 1.75, 0, Math.PI*2); ctx.fill();
  });
  if(state.hoverIndex != null){
    const hp = state.chartPoints.find(p => p.i === state.hoverIndex);
    if(hp){
      ctx.strokeStyle = ACCENT; ctx.lineWidth = 1;
      ctx.beginPath(); ctx.arc(hp.x, hp.y, 4.5, 0, Math.PI*2); ctx.stroke();
      ctx.beginPath(); ctx.arc(hp.x, hp.y, 1.75, 0, Math.PI*2);
      ctx.fillStyle = ACCENT; ctx.fill();
    }
  }

  ctx.font = MONO; ctx.fillStyle = MUTED; ctx.textAlign = 'left';
  breakMarks.forEach(m => ctx.fillText(m.label, m.x + 4, padT + 10));

  // X axis with date ticks spaced so labels cannot collide.
  const axisY = Math.round(h - padB) + 0.5;
  ctx.strokeStyle = RULE; ctx.lineWidth = 1;
  ctx.beginPath(); ctx.moveTo(padL, axisY); ctx.lineTo(w - padR, axisY); ctx.stroke();
  const maxTicks = Math.max(2, Math.floor((w - padL - padR) / 92));
  const step = Math.max(1, Math.ceil(series.length / maxTicks));
  ctx.fillStyle = MUTED; ctx.textAlign = 'center';
  let lastLabel = '';
  for(let i = 0; i < series.length; i += step){
    const label = stamp(series[i].started_at);
    if(label === lastLabel) continue;
    lastLabel = label;
    const x = Math.min(Math.max(xScale(i), padL + 26), w - padR - 26);
    ctx.fillText(label, x, h - padB + 15);
  }
}

canvas.addEventListener('mousemove', (e) => {
  const rect = canvas.getBoundingClientRect();
  const x = e.clientX - rect.left, y = e.clientY - rect.top;
  let best = null, bestDist = 22 * 22;
  for(const p of state.chartPoints){
    const d = (p.x - x) ** 2 + (p.y - y) ** 2;
    if(d < bestDist){ bestDist = d; best = p; }
  }
  if(!best){
    if(state.hoverIndex != null){ state.hoverIndex = null; drawChart(); }
    hideTip();
    return;
  }
  if(state.hoverIndex !== best.i){ state.hoverIndex = best.i; drawChart(); }
  const c = state.chartPoints.find(p => p.i === best.i);
  const live = state.chartAll ? state.cycles : state.cycles.filter(item => item.status === 'completed');
  const row = live[best.i];
  if(!row){ hideTip(); return; }
  tip.innerHTML = `<div class="t">${stamp(row.started_at)}</div>`
    + `<div>${row.alive} / ${row.total} alive (${pct(row.total ? row.alive / row.total * 100 : 0)})</div>`;
  tip.style.display = 'block';
  const wrapW = canvas.parentElement.clientWidth;
  let left = c.x + 12;
  if(left + tip.offsetWidth > wrapW - 4) left = c.x - tip.offsetWidth - 12;
  tip.style.left = Math.max(4, left) + 'px';
  tip.style.top = Math.max(0, c.y - tip.offsetHeight - 10) + 'px';
});
canvas.addEventListener('mouseleave', () => {
  if(state.hoverIndex != null){ state.hoverIndex = null; drawChart(); }
  hideTip();
});

async function loadUrls(){
  const r = await fetch(`/api/urls?page=${state.page}&page_size=${state.pageSize}&search=${encodeURIComponent(state.search)}&sort=${state.sort}&direction=${state.dir}`);
  const d = await r.json();
  const body = document.getElementById('url-body'); body.replaceChildren();
  for(const it of d.items){
    const row = document.createElement('tr');

    const urlCell = document.createElement('td');
    urlCell.className = 'u';
    urlCell.title = it.url;
    const separator = it.url.indexOf('://');
    const scheme = it.url.slice(0, separator).toLowerCase();
    const remainder = separator < 0 ? '' : it.url.slice(separator + 3);
    const authority = remainder.split('/', 1)[0].split('?', 1)[0].split('#', 1)[0];
    const hostname = authority.split(':', 1)[0].toLowerCase();
    const validOnion = (scheme === 'http' || scheme === 'https') && /^[a-z2-7]{56}[.]onion$/i.test(hostname);
    if(validOnion){
      const link = document.createElement('a');
      link.href = it.url; link.target = '_blank'; link.rel = 'noopener';
      link.textContent = it.url;
      urlCell.append(link);
    } else {
      urlCell.textContent = it.url;
    }

    const firstSeen = document.createElement('td');
    firstSeen.textContent = stamp(it.first_seen);
    firstSeen.title = it.first_seen || '';
    const lastAlive = document.createElement('td');
    lastAlive.textContent = it.last_alive ? stamp(it.last_alive) : '—';
    lastAlive.title = it.last_alive || '';
    const uptime = document.createElement('td');
    uptime.className = 'n';
    uptime.textContent = it.total_pings ? it.uptime_pct.toFixed(1) + '%' : '—';
    const pings = document.createElement('td');
    pings.className = 'n';
    pings.textContent = `${it.alive_pings}/${it.total_pings}`;

    const current = document.createElement('td');
    const badge = document.createElement('span');
    badge.className = 'status ' + (it.current_status === 'alive' ? 'alive'
      : it.current_status === 'dead' ? 'dead' : 'unknown');
    badge.textContent = it.current_status;
    current.append(badge);

    row.append(urlCell, firstSeen, lastAlive, uptime, pings, current);
    body.append(row);
  }
  state.totalPages = d.total_pages;
  document.getElementById('page-info').textContent = state.page;
  document.getElementById('page-total').textContent = state.totalPages;
  document.getElementById('btn-prev').disabled = state.page <= 1;
  document.getElementById('btn-next').disabled = state.page >= state.totalPages;
  const start = d.total ? (state.page - 1) * state.pageSize + 1 : 0;
  const end = Math.min(state.page * state.pageSize, d.total);
  document.getElementById('page-range').textContent = `${start}–${end} of ${d.total}`;
  document.getElementById('table-count').textContent = `${d.total} service${d.total === 1 ? '' : 's'}`;
  document.getElementById('tab-count').textContent = d.total;
  document.querySelectorAll('th[data-col]').forEach(th => {
    const active = th.dataset.col === state.sort;
    th.classList.toggle('sorted', active);
    th.querySelector('.arrow').textContent = active ? (state.dir === 'asc' ? '↑' : '↓') : '';
  });
}

function showNote(text, isError){
  const el = document.getElementById('action-note');
  if(!text){ el.hidden = true; el.textContent = ''; return; }
  el.textContent = text;
  el.classList.toggle('error', !!isError);
  el.hidden = false;
}
let noteTimer = null;
function flashNote(text, isError){
  showNote(text, isError);
  clearTimeout(noteTimer);
  if(!isError) noteTimer = setTimeout(() => showNote(''), 8000);
}
const pingerState = { pending: false, running: false };
function setControlsPending(msg){
  pingerState.pending = true;
  btnStart.disabled = true;
  btnStop.disabled = true;
  document.getElementById('btn-mode-live').disabled = true;
  document.getElementById('btn-mode-demo').disabled = true;
  flashNote(msg);
}
function releaseControls(){
  pingerState.pending = false;
  document.getElementById('btn-mode-live').disabled = false;
  document.getElementById('btn-mode-demo').disabled = false;
}

async function loadPinger(){
  const r = await fetch('/api/pinger/status'); const d = await r.json();
  pingerState.running = !!d.running;
  runningSpan.textContent = d.locked ? 'read-only' : (d.running ? 'running' : 'stopped');
  runningSpan.classList.toggle('running', !!d.running);
  if(!pingerState.pending){
    btnStart.disabled = d.locked || d.running;
    btnStop.disabled = d.locked || !d.running;
  }
  if(d.locked){ btnStart.title = btnStop.title = 'disabled while serving synthetic demo data'; }
  else { btnStart.title = btnStop.title = ''; }
  const input = document.getElementById('interval');
  if(document.activeElement !== input && d.interval != null){
    input.value = Math.round(d.interval);
  }
}

async function startPinger(){
  setControlsPending('Starting pinger…');
  try {
    const r = await fetch('/api/pinger/start', { method:'POST' });
    const d = await r.json();
    if(d.error){ flashNote(d.error, true); }
    else if(d.started){ flashNote('Pinger started. It pings every tracked service through Tor once per interval.'); }
    else { flashNote('Pinger is already running.'); }
  } catch(e) {
    flashNote('Could not reach the local app server.', true);
  } finally {
    releaseControls();
    await loadPinger();
  }
}

async function stopPinger(){
  setControlsPending('Stopping pinger…');
  try {
    const r = await fetch('/api/pinger/stop', { method:'POST' });
    const d = await r.json();
    if(d.error){ flashNote(d.error, true); }
    else if(d.stopped){ flashNote('Pinger stopped. An in-progress cycle is marked aborted in the cycle history.'); }
    else { flashNote('Pinger was already stopped.'); }
  } catch(e) {
    flashNote('Could not reach the local app server.', true);
  } finally {
    releaseControls();
    await loadPinger();
  }
}

async function switchMode(mode){
  setControlsPending(`Switching to ${mode} data…`);
  try {
    const r = await fetch('/api/mode', {
      method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({ mode })
    });
    const d = await r.json();
    if(d.error){ flashNote(d.error, true); return; }
    await load();
    if(d.changed){
      flashNote(d.demo
        ? 'Switched to demo data (onions_demo.db). Cycles are simulated for a quick walkthrough.'
        : `Switched to live data (${d.db}). Pinger stays stopped until you start it.`);
    } else {
      flashNote(`Already using ${mode} data.`);
    }
  } catch(e) {
    flashNote('Could not reach the local app server.', true);
  } finally {
    releaseControls();
    await loadPinger();
  }
}

async function saveInterval(){
  const input = document.getElementById('interval');
  const value = Number(input.value);
  if(!(value > 0)){ flashNote('Interval must be a positive number of seconds.', true); return; }
  try {
    const r = await fetch('/api/pinger/interval', {
      method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({ interval: value })
    });
    const d = await r.json();
    if(d.error){ flashNote(d.error, true); return; }
    input.blur();
    flashNote(`Cycle interval set to ${Math.round(d.interval)} seconds.`);
    await loadPinger();
  } catch(e) {
    flashNote('Could not reach the local app server.', true);
  }
}
function toggleWindow(){
  state.chartAll = !state.chartAll;
  state.hoverIndex = null;
  hideTip();
  const b = document.getElementById('btn-window');
  b.textContent = state.chartAll ? 'completed only' : 'all history';
  b.classList.toggle('active', state.chartAll);
  drawChart();
}
function changePage(delta){ state.page = Math.min(Math.max(1, state.page + delta), state.totalPages); loadUrls(); }
function sort(col){ if(state.sort === col) state.dir = state.dir === 'asc' ? 'desc' : 'asc'; else { state.sort = col; state.dir = 'asc'; } state.page = 1; loadUrls(); }
document.getElementById('search').addEventListener('input', (e) => { state.search = e.target.value; state.page = 1; loadUrls(); });
window.addEventListener('resize', () => { if(state.view === 'overview') drawChart(); });
setInterval(() => { loadSummary(); loadCycles(); loadUrls(); loadPinger(); }, 8000);
if(location.hash === '#services') showView('services');
if('serviceWorker' in navigator){
  navigator.serviceWorker.register('/sw.js').catch(() => {});
}
load();
</script>
</body>
</html>
"""


if __name__ == "__main__":
    main()
