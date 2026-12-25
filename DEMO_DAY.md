# Demo runbook

Everything here is done in the app. See the [README](README.md) to install it.

## Before the demo: collect data

The database holds 650 services and five completed checks. Those five were recorded
before the retry rule and overstate churn (see "How a service is judged alive" in the
README), so new checks matter more than new services.

1. Plug the laptop in and turn off automatic sleep.
2. Open **Onion Churn Tracker**. The sidebar must say that Tor is running.
3. On the **Pinger** page, set **Check every** to 1 hour and save.
4. Click **Start pinger** if it is not already running.
5. Leave the window open. Closing it stops the checks.

The hour is counted from the end of one check to the start of the next. Earlier checks
took 20 to 32 minutes, and the retry rule makes them longer. Aim for at least four
completed checks spread over a day or more.

Crawling is optional. If you want more services, run the crawler early, so that they
are included in every later check.

## During the demo

1. **Overview**: the headline figures and the chart. Grey bands are gaps where nothing
   was measured, not services dying.
2. Click **Down, was alive** to list the services that disappeared.
3. **Pinger**: live progress and the history of every check.
4. **Crawler**: click **Start crawler** to show new services being found.
5. **Report**: the final figures.

No network at the venue? Switch **Data** to **Demo** in the sidebar. The banner says
the data is synthetic, and so should you.

## If something goes wrong

- **Tor is not running**: click **Start Tor** in the sidebar.
- **The laptop restarted**: open the app again. The pinger starts by itself.
- **A check became a gap**: the Pinger page says why. The next one runs on schedule.

Afterwards, close the app and make a copy of `onions.db`.
