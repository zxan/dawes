# Onion Churn Tracker

Tracks how onion services come and go. It crawls the live Tor network for `.onion`
addresses, checks each one on a schedule, and measures how many disappear.

Everything runs on your own computer. Results are stored in a local SQLite file,
`onions.db`, and the app is only reachable from the same machine.

- [Install on Linux](#install-on-linux)
- [Install on Windows](#install-on-windows)
- [Using the app](#using-the-app)
- [How a service is judged alive](#how-a-service-is-judged-alive)
- [Move your data to another computer](#move-your-data-to-another-computer)
- [Command line](#command-line)
- [Troubleshooting](#troubleshooting)

| System | State |
|---|---|
| Fedora 44 | Developed and tested here |
| Other Linux | Should work with the packages below, not tested |
| Windows 10 and 11 | Supported in code, not yet tested on a real Windows machine |

Every system needs Python 3.11 or newer and Tor.

## Install on Linux

1. Install Tor and the system web view.

   Fedora:

   ```bash
   sudo dnf install git tor python3-gobject webkit2gtk4.1
   ```

   Debian or Ubuntu:

   ```bash
   sudo apt install git tor python3-venv python3-gi gir1.2-webkit2-4.1
   ```

2. Download the app and install its Python packages. Use the system Python, because
   the web view packages above belong to it.

   ```bash
   git clone https://github.com/zxan/dawes.git
   cd dawes
   python3 -m venv .venv
   .venv/bin/python -m pip install -r requirements.txt
   cp links_hosts.txt links.txt
   ```

   The last line loads the 533 services this project already tracks. Without it the
   app starts empty, and you must run the crawler from an address you enter.

3. Start Tor now and at every boot:

   ```bash
   sudo systemctl enable --now tor
   ```

4. Add the app to the application menu. Run this inside the `dawes` folder:

   ```bash
   mkdir -p ~/.local/share/applications
   cat > ~/.local/share/applications/onion-churn-tracker.desktop <<EOF
   [Desktop Entry]
   Type=Application
   Name=Onion Churn Tracker
   Comment=Track how onion services come and go
   Exec="$PWD/.venv/bin/python" "$PWD/app.py"
   Path=$PWD
   Icon=$PWD/static/icon-512.png
   Terminal=false
   Categories=Network;
   EOF
   ```

Open **Onion Churn Tracker** from the menu. The terminal is not needed again.

## Install on Windows

1. Open PowerShell and install Python, Git and Tor Browser:

   ```powershell
   winget install Python.Python.3.13
   winget install Git.Git
   winget install TorProject.TorBrowser
   ```

   Close PowerShell and open it again so that it finds the new programs.

2. Download the app and install its Python packages:

   ```powershell
   cd $HOME
   git clone https://github.com/zxan/dawes.git
   cd dawes
   py -m venv .venv
   .venv\Scripts\python -m pip install -r requirements.txt
   copy links_hosts.txt links.txt
   ```

3. Create a desktop shortcut. Run this inside the `dawes` folder:

   ```powershell
   $shortcut = (New-Object -ComObject WScript.Shell).CreateShortcut("$([Environment]::GetFolderPath('Desktop'))\Onion Churn Tracker.lnk")
   $shortcut.TargetPath = "$PWD\.venv\Scripts\pythonw.exe"
   $shortcut.Arguments = "app.py"
   $shortcut.WorkingDirectory = "$PWD"
   $shortcut.Save()
   ```

Each time you use it, open Tor Browser first, click **Connect**, and leave it open.
Then open **Onion Churn Tracker** from the desktop. The app uses Tor Browser's
connection. The **Start Tor** button only works on Linux.

If the window does not open, install the
[WebView2 Runtime](https://developer.microsoft.com/microsoft-edge/webview2/), which
Windows 11 already includes, or use the [browser version](#command-line).

## Using the app

- **Overview**: headline figures, start and stop buttons for both jobs, the
  alive-over-time chart (grey bands are gaps where nothing was measured), and
  services by state.
- **Services**: searchable, sortable table with each service's last 24 results.
  Click an address to copy it. Addresses are never opened from the app.
- **Pinger**: checks every tracked service again and again. Start, stop, progress,
  settings, check history and activity log. Stopping during a check records that
  check as a gap.
- **Crawler**: follows links to find new services. It starts from the services alive
  at the last check, or from addresses you enter. New services are saved page by
  page, so stopping keeps them.
- **Report**: the churn figures, with a button to copy the full text report.
- **Sidebar**: switch between live and demo data, and see whether Tor is running.

The pinger starts when the app opens unless you turn that off on the Pinger page.
Both jobs run only while the app is open and the computer is awake, so turn off
automatic sleep while collecting data. Only one pinger can run on a database at a
time.

**Demo data** is synthetic. It fills the app at once and simulates a check every few
seconds, for showing the app without waiting. A banner marks it on every page, and it
is kept in its own file, `onions_demo.db`.

## How a service is judged alive

- Any HTTP answer counts as alive, including redirects and error pages. Redirects
  are not followed, because the target can be a different host.
- A failed ping is tried once more after the rest of the queue. Only a second
  failure is recorded as dead.
- A check is discarded as a gap if Tor fails at the start or the end, if the
  computer slept for more than a minute during it, or if the pinger was stopped.

The retry, redirect, end-of-check and sleep rules were added on 25 December 2026.
Checks recorded before then counted a single timeout as dead, so they overstate
churn. Do not compare the two periods directly.

## Move your data to another computer

Git does not include your results. Close the app, then copy `onions.db` into the
`dawes` folder on the other computer. Copy `settings.json` too if you want the same
settings. Collect on one computer at a time: two copies of the database cannot be
merged.

## Command line

The app does not need any of these. On Windows, write `.venv\Scripts\python` instead
of `.venv/bin/python`.

| Command | What it does |
|---|---|
| `.venv/bin/python app.py` | Open the app |
| `.venv/bin/python app.py server` | Use a browser instead, at <http://127.0.0.1:8000/> |
| `.venv/bin/python app.py app --demo` | Open with demo data |
| `.venv/bin/python app.py app --no-pinger` | Open without starting the pinger |
| `.venv/bin/python app.py crawl --depth 2` | Crawl once and add new services |
| `.venv/bin/python app.py report` | Print the report |
| `.venv/bin/python pinger.py --once` | Run one check of the addresses in `links.txt` |
| `.venv/bin/python -m unittest tests.test_phase1` | Run the tests |

Add `--help` to any of them to see every option.

## Files

| File | Contents |
|---|---|
| `onions.db` | All real results. Back this up. |
| `onions_demo.db` | Synthetic demo data |
| `settings.json` | Settings saved from the app |
| `links.txt`, `edges.json` | Addresses and links from the last finished crawl |
| `links_hosts.txt` | The 533 services tracked by this project |
| `app.py` | Window, web server and commands |
| `jobs.py` | The pinger and crawler as the app runs them |
| `pinger.py`, `crawler.py` | One check, and one crawl |
| `report.py`, `database.py` | Statistics, and the database |
| `static/` | The interface |

The raw data is also available as JSON while the app runs: `/api/summary`,
`/api/cycles`, `/api/urls`, `/api/report` and `/api/graph`.

## Troubleshooting

- **Tor is "Not running"**: on Linux, click **Start Tor**. On Windows, open Tor
  Browser and click **Connect**. The app looks for the Tor service on port 9050, then
  for Tor Browser on port 9150.
- **A check became a gap**: the Pinger page says why. Gaps are never counted as
  dead services.
- **"There are no services to check yet"**: close the app, copy `links_hosts.txt` to
  `links.txt`, and open it again.
- **The crawler finds nothing**: use **Services alive at the last check**. The
  default start address no longer links to other sites.
- **"Another window or program is already running the pinger"**: close the other one.
- **The window does not open**: run `app.py` from a terminal to see the reason.
