# Onion Churn Tracker

A local crawler, Tor-based onion-service pinger, churn reporter, and dashboard.
It stores observations in SQLite (`onions.db`) and serves the dashboard only on
`127.0.0.1`.

## Requirements

- Python 3
- Tor running locally with a SOCKS5 proxy on `127.0.0.1:9050`
- Fedora: install Tor with `sudo dnf install tor`

## Set up

From the project directory:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

Start Tor:

```bash
sudo systemctl enable --now tor
```

Verify that requests through Tor really exit through the Tor network before
crawling or pinging:

```bash
curl --socks5-hostname 127.0.0.1:9050 \
  https://check.torproject.org/api/ip
```

The response must include `"IsTor":true`. The crawler and pinger refuse to
trust a cycle when this check fails.

## Crawl

The crawler defaults to the seed configured in `crawler.py`, depth 3, 8 workers,
a 0.25-second delay, and a 30-second request timeout. The seed can rotate or go
offline; use a current v3 onion URL if it no longer works.

Run a crawl and add the services it discovers to the database, one entry per onion
host however many of its pages were found:

```bash
python app.py crawl
```

Choose a seed, depth, and request delay explicitly:

```bash
python app.py crawl \
  --seed "http://<56-character-v3-address>.onion" \
  --depth 3 \
  --workers 4 \
  --delay 1 \
  --timeout 30
```

You can pass `--seed` more than once. The command writes `links.txt` and
`edges.json` in the project directory and adds new services to `onions.db`.
It replaces the previous crawl output files, but does not delete database
records. A crawl can take a long time; keep the delay reasonable.

To run only the crawler, without importing results into the database:

```bash
python crawler.py --depth 3
```

Its options include `--seed`, `--workers`, `--delay`, `--timeout`, `--proxy`,
`--links`, and `--edges`. Use `python crawler.py --help` to see all options.

## Run the app and background pinger

Run these commands from the project folder (`cd` into the folder that contains
`app.py`):

```bash
cd /path/to/onion-churn-tracker
source .venv/bin/activate
python app.py                 # standalone desktop app (no browser)
python app.py app             # same as above, explicit form
python app.py server          # optional: local web server on 127.0.0.1:8000
python app.py crawl           # run a crawl
python app.py demo            # seed demo data and print report
python app.py report          # print churn report to the terminal
```

The default command opens a standalone window with its own icon. It does not
need a browser. On Fedora the window uses the system WebKit view; install it
once if needed:

```bash
sudo dnf install python3-gobject webkit2gtk4.1
```

Everything can be controlled from the window. On the development laptop it is also
in the application menu as **Onion Churn Tracker**
(`~/.local/share/applications/onion-churn-tracker.desktop`).

- **Overview**: headline figures, start and stop buttons for both jobs, the
  alive-over-time chart (grey bands are gaps where nothing was measured), and
  services by state.
- **Services**: searchable, sortable table with each service's last 24 results.
  Click an address to copy it; addresses are never opened from the app.
- **Pinger**: start, stop, live progress, settings, check history and activity log.
  Stopping during a check records that check as a gap.
- **Crawler**: start, stop, live progress, settings and activity log. It can start
  from the services alive at the last check or from addresses you enter. New
  services are saved page by page, so stopping keeps them. `links.txt` and
  `edges.json` are only replaced by a crawl that finishes.
- **Report**: the churn figures, with a button to copy the full text report.
- **Sidebar**: switch between live and demo data, and start Tor if it is not running
  (the desktop asks for your password).

Settings are saved in `settings.json`. The pinger starts when the app opens unless
you turn that off on the Pinger page. Both jobs run only while the app is open, and
only one pinger can run on a database at a time.

The app stays local on `127.0.0.1`. Do not deploy it to a public server: it
reads a local SQLite database and has no login.

Set a different cycle interval in seconds, or start without the pinger running:

```bash
python app.py app --interval 3600
python app.py app --no-pinger
python app.py app --demo --interval 15
```

The pinger begins a cycle as soon as it starts. An interval of `3600` means one
hour of waiting after each cycle finishes. Aborted cycles are recorded as gaps
rather than as observations that every service was dead.

## How a service is judged alive

- Any HTTP answer counts as alive, including redirects and error pages. Redirects
  are not followed, because the target can be a different host.
- A failed ping is tried once more after the rest of the queue. Only a second
  failure is recorded as dead.
- A cycle is discarded as a gap if Tor fails its check at the start or the end, if
  the laptop slept for more than a minute during it, or if monitoring was paused.

The retry, redirect, end-of-cycle and sleep rules were added on 25 December 2026.
Cycles recorded before then counted a single timeout as dead, so they overstate
churn. Do not compare the two periods directly.

## Browser version

To open the same dashboard in a browser instead of the desktop window (for
example on a machine without a display):

```bash
python app.py server --no-pinger
# then open http://127.0.0.1:8000/
```

## Demo mode (no waiting for real cycles)

A real cycle probes thousands of onion services and can take hours. To show a
fully populated, changing dashboard immediately:

```bash
python app.py demo                 # seed 12 cycles + 1 gap (backs up the old DB)
python app.py app --demo --interval 15
```

`--demo` (or the **Demo** button in the app) appends a fast simulated cycle,
so the tiles, chart, and churn numbers move while you watch. The UI shows a
permanent demo-data banner. The previous database is preserved as
`onions.db.bak-<timestamp>`. Use **Live** mode (or normal `python app.py`) for
real Tor pings.

## Run the pinger separately

Run one cycle and exit:

```bash
python pinger.py --once
```

Run repeated cycles, using a custom interval in seconds:

```bash
python pinger.py --interval 3600
```

The standalone pinger reads `links.txt` by default. To use a different file or
database, pass `--links` and/or `--db`. To populate `links.txt` from URLs already
stored in the database (useful when the file contains only a seed):

```bash
python - <<'PY'
import sqlite3

with sqlite3.connect("onions.db") as db:
    urls = db.execute("SELECT url FROM urls ORDER BY url").fetchall()

with open("links.txt", "w", encoding="utf-8") as links:
    links.writelines(f"{url}\n" for (url,) in urls)

print(f"Wrote {len(urls)} URLs to links.txt")
PY
```

Do not run the standalone pinger and the dashboard pinger against the same
database at the same time. Stop one before starting the other.

## Print a report

```bash
python app.py report
```

Alternatively, run the report script directly. It accepts a database path:

```bash
python report.py --db onions.db
```

The report summarizes discovered URLs, completed and aborted cycles, alive
history, churn, observed lifespan, and per-cycle results.

## Data and useful endpoints

- `onions.db` — SQLite database containing URLs, pings, and cycles. Keep this
  file to preserve your history.
- `links.txt` — latest crawler output and standalone-pinger input.
- `edges.json` — latest crawl link graph.
- `GET /api/summary` — dashboard summary as JSON.
- `GET /api/cycles` — cycle history, including aborted gaps.
- `GET /api/urls` — paginated services; supports `page`, `page_size`, `search`,
  `state` (`steady`, `intermittent`, `lost`, `never`, `unchecked`), `sort`, and
  `direction`.
- `GET /api/graph` — latest graph data.

Generated crawl outputs are ignored by Git. Back up `onions.db` separately if
you need to retain observations across machines or before changing the database.

## Troubleshooting

- If the health check does not return `"IsTor":true`, verify that the Tor
  service is running and listening on `127.0.0.1:9050`.
- If a cycle is aborted, check the pinger logs and Tor health before interpreting
  any service status. Aborted cycles do not count as dead responses.
- If no URLs are pinged, confirm that `links.txt` exists and contains valid v3
  onion URLs, or export the URLs from the database using the command above.
- If the default seed cannot be reached, provide a current v3 onion URL with
  `--seed`.
- Run `python app.py --help`, `python app.py crawl --help`, or
  `python pinger.py --help` to inspect command options.
