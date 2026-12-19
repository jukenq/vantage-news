# VANTAGE Daily Futures News

Posts one Discord embed every weekday morning (8:15 AM Central) with today's USD economic events
from Forex Factory. Runs free on GitHub Actions. Python standard library only.

## Setup (about 10 minutes, once)

1. **Create the webhook.** Discord: Server Settings > Integrations > Webhooks > New Webhook > pick the channel > Copy Webhook URL.
2. **(Recommended) Create a second webhook** in a private admin channel for failure alerts.
3. **Create a GitHub repo** (public = unlimited free Actions minutes; private also works inside the 2,000 free min/month) and push these files to it:
   ```
   git init && git add . && git commit -m "VANTAGE news bot"
   git branch -M main && git remote add origin https://github.com/<you>/<repo>.git && git push -u origin main
   ```
4. **Add secrets:** repo > Settings > Secrets and variables > Actions > New repository secret
   - `DISCORD_WEBHOOK_URL` = the channel webhook (required)
   - `ALERT_WEBHOOK_URL` = the private alert webhook (optional)
5. **Allow the workflow to save state:** Settings > Actions > General > Workflow permissions > "Read and write permissions" > Save.
6. **Test:** Actions tab > "VANTAGE Daily Briefing" > Run workflow.
   - First with `dry_run` on (default): the log shows the exact message and proves the Forex Factory feed loads.
   - Then with `dry_run` off and `force` on: posts a real test message to Discord. A forced run never marks the day as sent, so it will not block the real 8:15 post.

After that, nothing to touch.

## How it works

- GitHub cron has no timezone and can run late, so the workflow fires every 20 minutes from 13:05 to 17:45 UTC on weekdays. That window contains 8:15 to 11:00 AM Central in both CDT and CST.
- Each run converts "now" to America/Chicago and posts only if it is a weekday, at or after 8:15, and today has not been sent. Daylight saving is handled by the timezone database, with no UTC offsets anywhere.
- If Forex Factory or Discord hiccups, the next run (20 minutes later) retries. Within a run: 3 fetch attempts and 3 post attempts, with Discord rate limits honoured.
- Duplicate protection: after Discord confirms delivery (it must return a message id), `state/last_sent.json` is committed to the repo. Later runs see it and skip.
- Failure handling: nothing is ever posted from a failed or invalid fetch. If the source data fails validation (page/feed format changed, stale feed, no events for today), the alert webhook fires immediately. Other failures alert at 11:00 AM Central if still unsent, and that run goes red so GitHub emails you.

## Configure

Edit `config.json`: `timezone`, `send_time`, `give_up_time`, `embed_color`, `low_impact_mode` (`relevant` | `all` | `none`), `max_items`. Env vars `VANTAGE_TIMEZONE` / `VANTAGE_SEND_TIME` override them. To change the destination channel, replace the secret. To send later than 11:00, widen the cron hours and `give_up_time`.

## Behaviour notes

- Shows today's USD events only. High and Medium always appear. Low appears only if it is Fed-related or a headline release (see `RELEVANT_LOW` in `briefing.py`), so the message is not padded.
- "Today" is Central-time today. All-day/tentative items (time 00:00 in the feed) show as "All Day".
- A US holiday listed by Forex Factory adds a holiday line. Weekends are skipped. If the feed is valid but has no significant USD events, it posts "No major USD economic releases are scheduled today."
- Scheduled workflows in public repos are paused by GitHub after 60 days without repo activity. The daily state commit counts as activity, but glance at the Actions tab occasionally.

## Tests

`python3 -m unittest discover -s tests`: covers CDT/CST/DST-change-day scheduling, Central-time conversion, formatting, validation, duplicate prevention, retries, give-up alerting, and secret scrubbing.

## Data source

Forex Factory's weekly JSON feed (`nfs.faireconomy.media/ff_calendar_thisweek.json`) is the machine-readable feed behind the calendar and is widely used by tools. It is unofficial and not a documented API, and it carries forecast/previous but not "actual" values. That is why every run validates the data, and why a format change produces an alert instead of a wrong message.
