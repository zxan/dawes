import argparse
import json
import logging
import subprocess
import threading
import time
from html import escape
from pathlib import Path
from typing import Optional

from fastapi import Body, FastAPI, Query
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware

import crawler as crawler_module
import report as report_module
from database import add_services, connect_db, ensure_schema, init_db
from demo_data import DEFAULT_URL_COUNT, DEMO_DB_FILE, ensure_demo_data, seed_demo
from jobs import (DEFAULT_SETTINGS, ActivityLog, CrawlManager,
                  PingerManager, clean_settings, load_settings)
from report import SERVICES_SQL, STATES, cycle_history, lifespans, report_text, summarize
from tor_utils import check_tor, local_proxy, tor_listening
from url_utils import normalize_onion_url


APP_TITLE = "Onion Churn Tracker"
STATIC_DIR = Path(__file__).resolve().parent / "static"
DB_FILE = "onions.db"
LINKS_FILE = "links.txt"
EDGES_FILE = "edges.json"
SETTINGS_FILE = "settings.json"
DEMO_INTERVAL = 15
HISTORY_CHECKS = 24
DEMO_MODE = False
LIVE_DB_FILE = DB_FILE

settings = dict(DEFAULT_SETTINGS)
pinger_manager = PingerManager()
crawl_manager = CrawlManager()
activity = ActivityLog()

# No docs pages: FastAPI's load their scripts from a public CDN.
app = FastAPI(title=APP_TITLE, docs_url=None, redoc_url=None)
# The app has no login, so other websites must not reach it through the browser:
# this blocks DNS rebinding, the middleware below blocks cross-site POSTs.
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


_READABLE_API = {
    "/api/summary": "Summary",
    "/api/cycles": "Cycles",
    "/api/urls": "Services",
    "/api/graph": "Link graph",
    "/api/report": "Report",
}

_API_PAGE = """<!DOCTYPE html>
<html lang="en">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__ - Onion Churn Tracker</title>
<link rel="stylesheet" href="/static/app.css">
<body class="api-page">
<a href="/">Back to dashboard</a>
<h1>__TITLE__</h1>
<p>The data behind the dashboard. <a href="__PATH__?raw=1">Open as plain JSON</a></p>
<pre>__BODY__</pre>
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
async def local_requests(request, call_next):
    """Refuse cross-site writes; show API JSON as a page when a browser opens it."""
    if request.method == "POST" and request.headers.get(
        "sec-fetch-site", "same-origin"
    ) not in ("same-origin", "none"):
        return JSONResponse({"error": "cross-site request refused"}, status_code=403)
    response = await call_next(request)
    # Everything is local, so revalidating is free and an update is never stale.
    response.headers["Cache-Control"] = "no-cache"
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


@app.get("/", response_class=HTMLResponse)
def index():
    # The mode is set here, not only in script, so synthetic data is labelled
    # from the first paint.
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    return HTMLResponse(html.replace("__MODE__", "demo" if DEMO_MODE else "live"))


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
            "theme_color": "#ffffff",
            "icons": [
                {"src": "/static/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
                {"src": "/static/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
            ],
        },
        media_type="application/manifest+json",
    )


@app.get("/health")
def health():
    return {"status": "ok", "demo": DEMO_MODE}


def _finished_cycles(connection):
    """Cycle history without the one being recorded right now."""
    active = (pinger_manager.progress or {}).get("cycle_id")
    return [row for row in cycle_history(connection) if row["cycle_id"] != active]


def problem(message, status_code=409):
    return JSONResponse({"error": message}, status_code=status_code)


@app.get("/api/status")
def status():
    connection = connect_db(DB_FILE)
    try:
        # Changes whenever there is something new to draw.
        revision = "{}:{}:{}:{}".format(DB_FILE, *connection.execute(
            "SELECT COUNT(ended_at), MAX(cycle_id), (SELECT COUNT(*) FROM urls) FROM cycles"
        ).fetchone())
    finally:
        connection.close()
    return {
        "mode": "demo" if DEMO_MODE else "live",
        "db": Path(DB_FILE).name,
        "revision": revision,
        "tor": tor_listening(),
        "pinger": pinger_manager.status(),
        "crawler": crawl_manager.status(),
        "settings": settings,
    }


@app.get("/api/activity")
def job_activity(job: str = Query(...)):
    return list(activity.lines.get(job, ()))[::-1]


@app.get("/api/report")
def report_page():
    connection = connect_db(DB_FILE)
    try:
        return {**summarize(connection), "spans": lifespans(connection),
                "text": report_text(connection)}
    finally:
        connection.close()


@app.get("/api/summary")
def summary():
    connection = connect_db(DB_FILE)
    try:
        return JSONResponse(summarize(connection))
    finally:
        connection.close()


@app.get("/api/cycles")
def cycles():
    connection = connect_db(DB_FILE)
    try:
        return JSONResponse(_finished_cycles(connection))
    finally:
        connection.close()


@app.get("/api/urls")
def url_table(
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    search: Optional[str] = Query(None),
    state: Optional[str] = Query(None),
    sort: str = Query("url"),
    direction: str = Query("asc"),
):
    order_columns = {
        "url": "url", "first_seen": "first_seen", "last_alive": "last_alive",
        "uptime": "alive_pings * 1.0 / NULLIF(total_pings, 0)",
    }
    order = order_columns.get(sort, "url")
    direction = "DESC" if direction == "desc" else "ASC"
    clauses, params = [], []
    if search:
        clauses.append("instr(url, ?) > 0")
        params.append(search.strip().lower())
    if state in STATES:
        clauses.append("state = ?")
        params.append(state)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""

    connection = connect_db(DB_FILE)
    try:
        total = connection.execute(
            f"SELECT COUNT(*) FROM ({SERVICES_SQL}) {where}", params
        ).fetchone()[0]
        items = [
            dict(row)
            for row in connection.execute(
                f"""
                SELECT * FROM ({SERVICES_SQL}) {where}
                ORDER BY {order} {direction} NULLS LAST, url
                LIMIT ? OFFSET ?
                """,
                params + [page_size, (page - 1) * page_size],
            )
        ]
        # Recent results for this page's services only, oldest first.
        recent = [
            row["cycle_id"]
            for row in connection.execute(
                """
                SELECT cycle_id FROM cycles WHERE status = 'completed'
                ORDER BY datetime(started_at) DESC, cycle_id DESC LIMIT ?
                """,
                (HISTORY_CHECKS,),
            )
        ][::-1]
        page_urls = [item["url"] for item in items]
        results = {
            (row["url"], row["cycle_id"]): row["status"]
            for row in connection.execute(
                f"""
                SELECT url, cycle_id, status FROM pings
                WHERE url IN ({','.join('?' * len(page_urls))})
                  AND cycle_id IN ({','.join('?' * len(recent))})
                """,
                page_urls + recent,
            )
        }
    finally:
        connection.close()

    for item in items:
        item["history"] = [results.get((item["url"], cycle_id)) for cycle_id in recent]
    return JSONResponse(
        {
            "page": page,
            "page_size": page_size,
            "total": total,
            "total_pages": max(1, (total + page_size - 1) // page_size),
            "items": items,
        }
    )


@app.post("/api/settings")
def save_settings(payload: dict = Body(...)):
    """Apply and remember settings; a demo interval is applied but not remembered."""
    try:
        changes = clean_settings(payload, **({"min_interval": 1} if DEMO_MODE else {}))
    except ValueError as exc:
        return problem(str(exc), 400)
    pinger_manager.interval = changes.get("interval", pinger_manager.interval)
    if DEMO_MODE:
        changes.pop("interval", None)
    settings.update(changes)
    pinger_manager.timeout = settings["timeout"]
    pinger_manager.workers = settings["workers"]
    Path(SETTINGS_FILE).write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
    return status()


@app.post("/api/pinger/start")
def pinger_start():
    try:
        pinger_manager.start()
    except RuntimeError as exc:
        return problem(str(exc))
    return status()


@app.post("/api/pinger/stop")
def pinger_stop():
    pinger_manager.stop()
    return status()


@app.post("/api/crawler/start")
def crawler_start():
    if DEMO_MODE:
        return problem("Switch to live data to run the crawler.")
    crawl_manager.start(LIVE_DB_FILE, settings, LINKS_FILE, EDGES_FILE)
    return status()


@app.post("/api/crawler/stop")
def crawler_stop():
    crawl_manager.stop()
    return status()


@app.post("/api/tor/start")
def tor_start():
    """Start the Tor service; the desktop asks for the password if it needs one."""
    try:
        result = subprocess.run(["systemctl", "start", "tor"], capture_output=True,
                                text=True, timeout=120, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return problem("Tor cannot be started from here. Open Tor Browser, click Connect, "
                       "and leave it open.")
    if result.returncode:
        reason = (result.stderr.strip().splitlines() or ["no reason given"])[0]
        return problem(f"Tor did not start: {reason}")
    for _ in range(20):
        if tor_listening():
            break
        time.sleep(0.5)
    return status()


def _serve(db_file, demo):
    """Point the dashboard and the pinger at a database. Never one without the
    other, or the pinger would write somewhere the dashboard does not read."""
    global DB_FILE, DEMO_MODE
    DB_FILE, DEMO_MODE = db_file, demo
    if demo:
        ensure_demo_data(db_file)
    else:
        init_db(db_file)
    pinger_manager.db_path = Path(db_file)
    pinger_manager.simulate = demo
    pinger_manager.interval = DEMO_INTERVAL if demo else settings["interval"]
    pinger_manager.timeout = settings["timeout"]
    pinger_manager.workers = settings["workers"]
    pinger_manager.error = None


@app.post("/api/mode")
def set_mode(payload: dict = Body(...)):
    """Switch the running app between live and synthetic demo data."""
    mode = payload.get("mode")
    if mode not in ("demo", "live"):
        return problem("mode must be 'demo' or 'live'", 400)
    demo = mode == "demo"
    if demo != DEMO_MODE:
        if not pinger_manager.stop():
            return problem("The pinger is still stopping. Try again in a moment.")
        _serve(DEMO_DB_FILE if demo else LIVE_DB_FILE, demo)
        if demo:
            return pinger_start()
    return status()


@app.post("/api/demo/reset")
def reset_demo():
    """Replace the synthetic history with a fresh one."""
    if not DEMO_MODE:
        return problem("Only demo data can be reset.")
    if not pinger_manager.stop():
        return problem("The pinger is still stopping. Try again in a moment.")
    seed_demo(DB_FILE, backup=False)
    return pinger_start()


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
    proxy = local_proxy()
    healthy, message = check_tor(proxy, min(timeout, 20))
    logging.info(message)
    if not healthy:
        raise SystemExit("Refusing to crawl without a verified Tor connection")
    crawler = crawler_module.OnionCrawler(proxy, timeout, workers, delay)
    urls, page_edges = crawler.crawl(sorted(set(seeds)), depth)
    crawler_module.write_outputs(urls, page_edges, links, edges)
    connection = connect_db(DB_FILE)
    ensure_schema(connection)
    added = add_services(connection, urls)
    connection.close()
    logging.info("Crawl found %d URLs; %d new services added to %s", len(urls), added, DB_FILE)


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
    global LIVE_DB_FILE
    logging.getLogger().addHandler(activity)
    settings.update(load_settings(SETTINGS_FILE))
    if interval and not demo:
        settings["interval"] = interval
    LIVE_DB_FILE = db or LIVE_DB_FILE
    # Anything served out of the demo database is synthetic, however we got here.
    demo = demo or Path(LIVE_DB_FILE).name == DEMO_DB_FILE
    if demo and db and Path(db).name == DEMO_DB_FILE:
        LIVE_DB_FILE = "onions.db"
    _serve(DEMO_DB_FILE if demo else LIVE_DB_FILE, demo)
    if demo and interval:
        pinger_manager.interval = interval
    if not no_pinger and (demo or settings["autostart"]):
        try:
            pinger_manager.start()
        except RuntimeError as exc:  # shown on the Pinger page
            logging.warning("%s", exc)
            pinger_manager.error = str(exc)


def _stop_jobs():
    crawl_manager.stop()
    pinger_manager.stop()


def start_server(port=8000, no_pinger=False, interval=None, demo=False,
                 db=None):
    import uvicorn

    _configure_runtime(interval=interval, demo=demo, db=db, no_pinger=no_pinger)
    try:
        uvicorn.run(app, host="127.0.0.1", port=port, log_level="info")
    finally:
        _stop_jobs()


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
        "The desktop window needs pywebview and a system web view.\n"
        "See 'Install' in README.md for the packages on each system.\n"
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


def start_desktop(port=8000, no_pinger=False, interval=None, demo=False,
                  db=None):
    """Open the dashboard in a standalone desktop window (no browser)."""
    import uvicorn

    webview = _import_webview()
    _configure_runtime(interval=interval, demo=demo, db=db, no_pinger=no_pinger)
    actual_port = _pick_port(port)
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=actual_port, log_level="warning",
                       log_config=None)  # its default needs a terminal
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(200):
        if server.started:
            break
        if not thread.is_alive():
            _stop_jobs()
            raise SystemExit("The local dashboard server failed to start")
        time.sleep(0.05)
    else:
        server.should_exit = True
        _stop_jobs()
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
        _stop_jobs()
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
        parser_options.add_argument(
            "--interval", type=float, default=None,
            help=f"seconds between cycles (default: the saved setting, demo {DEMO_INTERVAL})",
        )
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
    interval = getattr(args, "interval", None)
    if interval is not None and interval <= 0:
        raise SystemExit("--interval must be positive")
    launcher = start_server if args.command == "server" else start_desktop
    launcher(
        port=getattr(args, "port", 8000),
        no_pinger=getattr(args, "no_pinger", False),
        interval=interval,
        demo=getattr(args, "demo", False),
        db=getattr(args, "db", None),
    )


if __name__ == "__main__":
    main()
