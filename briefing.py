#!/usr/bin/env python3
"""VANTAGE daily futures news briefing.

Fetches the Forex Factory weekly calendar feed, selects today's USD events that
matter for US index futures (NQ/ES), and posts one Discord embed. Standard
library only. Designed to be run every ~20 minutes by GitHub Actions: each run
decides for itself (in America/New_York local time) whether it is time to send,
so daylight saving changes never shift the send time.

Usage:
  python briefing.py                 normal scheduled run
  python briefing.py --dry-run       build and print the message, send nothing
  python briefing.py --force         ignore time/weekend/duplicate checks (test send; state not saved)
  python briefing.py --input f.json  read the calendar from a local file
  python briefing.py --now 2026-12-18T06:20:00-05:00   pretend it is this moment (testing)
"""
import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "config.json"
STATE_PATH = ROOT / "state" / "last_sent.json"
USER_AGENT = "VANTAGE-NewsBriefing/1.0"
IMPACTS = {"high", "medium", "low", "holiday", "non-economic"}

# Low-impact USD events are only shown if they match one of these (Fed-related
# or a headline release). Medium and High USD events are always shown.
RELEVANT_LOW = re.compile(
    r"\bfed\b|\bfomc\b|\bpowell\b|federal reserve|beige book|minutes|testif|treasury"
    r"|\bcpi\b|\bppi\b|\bpce\b|\bgdp\b|payroll|\bnfp\b|jobless|unemployment|retail sales"
    r"|\bism\b|\bpmi\b|\bjolts\b|\badp\b|consumer sentiment|durable goods",
    re.IGNORECASE,
)


class SourceError(Exception):
    """Network / HTTP problem getting the calendar (usually temporary)."""


class SchemaError(Exception):
    """The calendar loaded but does not look like what we expect."""


class DeliveryError(Exception):
    """Discord did not confirm delivery."""


def log(msg: str) -> None:
    print(f"{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%SZ')}  {msg}", flush=True)


def scrub(text: str, secrets) -> str:
    for s in secrets:
        if s:
            text = text.replace(s, "***")
    return text


# ----------------------------------------------------------------- config/state
def load_config(path: Path = CONFIG_PATH) -> dict:
    cfg = json.loads(path.read_text())
    cfg["timezone"] = os.environ.get("VANTAGE_TIMEZONE", cfg["timezone"])
    cfg["send_time"] = os.environ.get("VANTAGE_SEND_TIME", cfg["send_time"])
    cfg["give_up_time"] = os.environ.get("VANTAGE_GIVE_UP_TIME", cfg["give_up_time"])
    return cfg


def parse_hhmm(s: str):
    h, m = s.split(":")
    return int(h), int(m)


def load_state(path: Path = STATE_PATH) -> dict:
    try:
        st = json.loads(path.read_text())
        if isinstance(st, dict):
            return st
    except (OSError, ValueError):
        pass
    return {"last_sent_date": None, "message_id": None, "alerted_date": None}


def save_state(state: dict, path: Path = STATE_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, indent=2) + "\n")


# ---------------------------------------------------------------------- source
@dataclass(frozen=True)
class Event:
    title: str
    country: str
    impact: str
    start: datetime
    all_day: bool
    feed_date: date
    url: str | None


def parse_event(item) -> Event:
    if not isinstance(item, dict):
        raise ValueError("not an object")
    for key in ("title", "country", "date", "impact"):
        if not isinstance(item.get(key), str) or not item[key].strip():
            raise ValueError(f"missing/invalid '{key}'")
    impact = item["impact"].strip().lower()
    if impact not in IMPACTS:
        raise ValueError(f"unknown impact '{item['impact']}'")
    start = datetime.fromisoformat(item["date"].strip())
    if start.tzinfo is None:
        raise ValueError("timestamp has no UTC offset")
    all_day = (start.hour, start.minute, start.second) == (0, 0, 0)
    url = item.get("url") if isinstance(item.get("url"), str) and item.get("url") else None
    return Event(item["title"].strip(), item["country"].strip().upper(), impact, start,
                 all_day, start.date(), url)


def parse_feed(raw, currency: str) -> list[Event]:
    if not isinstance(raw, list) or len(raw) < 5:
        raise SchemaError("feed is not a list of events (or suspiciously short)")
    good, bad = [], 0
    for item in raw:
        try:
            good.append(parse_event(item))
        except (ValueError, TypeError) as exc:
            bad += 1
            log(f"skipping malformed event: {exc}")
    if bad > max(2, int(len(raw) * 0.05)):
        raise SchemaError(f"{bad} of {len(raw)} events malformed - source format may have changed")
    if not any(e.country == currency for e in good):
        raise SchemaError(f"no {currency} events anywhere in the weekly feed")
    return good


def fetch_raw(url: str, attempts: int = 3, sleep=time.sleep):
    last = None
    for i in range(1, attempts + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=20) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            last = f"HTTP {exc.code}"
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last = f"network error: {exc}"
        except ValueError as exc:
            last = f"response was not valid JSON: {exc}"
        log(f"calendar fetch attempt {i}/{attempts} failed: {last}")
        if i < attempts:
            sleep(5 * 4 ** (i - 1))  # 5s, 20s
    raise SourceError(f"could not load calendar ({last})")


# ------------------------------------------------------------------- selection
def event_day(ev: Event, tz: ZoneInfo) -> date:
    return ev.feed_date if ev.all_day else ev.start.astimezone(tz).date()


def select_today(events: list[Event], today: date, tz: ZoneInfo, currency: str, low_mode: str):
    todays = [e for e in events if event_day(e, tz) == today]
    if not todays:
        raise SchemaError("feed contains no events at all for today's date (stale feed or week rollover)")
    usd = sorted((e for e in todays if e.country == currency), key=lambda e: (not e.all_day, e.start))
    high = [e for e in usd if e.impact == "high"]
    medium = [e for e in usd if e.impact == "medium"]
    if low_mode == "all":
        low = [e for e in usd if e.impact == "low"]
    elif low_mode == "none":
        low = []
    else:
        low = [e for e in usd if e.impact == "low" and RELEVANT_LOW.search(e.title)]
    holidays = [e for e in usd if e.impact == "holiday"]
    return high, medium, low, holidays


# ------------------------------------------------------------------ formatting
TIME_LABEL = "ET"


def fmt_time(ev: Event, tz: ZoneInfo) -> str:
    if ev.all_day:
        return "All Day"
    t = ev.start.astimezone(tz)
    return f"{t.hour % 12 or 12}:{t.minute:02d} {'AM' if t.hour < 12 else 'PM'} {TIME_LABEL}"


def esc(text: str) -> str:
    return re.sub(r"([*_~`|\\])", r"\\\1", text)


def calendar_link(today: date) -> str:
    return f"https://www.forexfactory.com/calendar?day={today.strftime('%b').lower()}{today.day}.{today.year}"


def section(label: str, items: list[Event], tz, cap: int, bold: bool) -> str:
    lines = []
    for e in items[:cap]:
        line = f"{fmt_time(e, tz)} — {esc(e.title)}"
        lines.append(f"**{line}**" if bold else line)
    if len(items) > cap:
        lines.append(f"*+{len(items) - cap} more*")
    return f"{label}\n\n" + "\n".join(lines)


def outlook(high, medium, low, tz) -> str:
    def brief(evs, n=4):
        s = ", ".join(f"{esc(e.title)} ({fmt_time(e, tz)})" for e in evs[:n])
        return s + (f" and {len(evs) - n} more" if len(evs) > n else "")

    if high:
        txt = f"{len(high)} high-impact USD release{'s' if len(high) != 1 else ''}: {brief(high)}."
        if medium:
            txt += f" {len(medium)} medium-impact also scheduled."
        return txt
    if medium:
        return f"No high-impact USD releases. Medium-impact: {brief(medium)}."
    return f"No high-impact or medium-impact USD releases. Scheduled: {brief(low)}."


def build_payload(selection, today: date, now_local: datetime, cfg: dict) -> dict:
    global TIME_LABEL
    TIME_LABEL = cfg.get("time_label", "ET")
    tz = ZoneInfo(cfg["timezone"])
    high, medium, low, holidays = selection
    cap = cfg["max_items"]
    bar = "━" * 20
    date_line = f"Date: {today.strftime('%A, %B')} {today.day}, {today.year}"
    holiday_line = ""
    if holidays:
        holiday_line = "\n🏛️ **US holiday:** " + ", ".join(esc(h.title) for h in holidays) + " — expect altered liquidity/hours."
    link = calendar_link(today)
    significant = high or medium or low

    if not significant:
        body = (f"{date_line}{holiday_line}\n{bar}\n\nNo major USD economic releases are scheduled today.\n\n"
                f"[View calendar]({link})\n*Source: Forex Factory*")
    else:
        parts = []
        if high:
            parts.append(section("🔴 **HIGH IMPACT**", high, tz, cap["high"], True))
        if medium:
            parts.append(section("🟠 **MEDIUM IMPACT**", medium, tz, cap["medium"], False))
        if low:
            parts.append(section("🟡 **LOW IMPACT**", low, tz, cap["low"], False))
        body = (f"{date_line}{holiday_line}\n{bar}\n\n" + "\n\n".join(parts) +
                f"\n\n{bar}\n**SESSION OUTLOOK**\n\n{outlook(high, medium, low, tz)}\n\n"
                f"[View calendar]({link})\n*Source: Forex Factory*")
    return {
        "username": "Vantage",
        "embeds": [{
            "title": "📅 Vantage | DAILY FUTURES NEWS",
            "url": link,
            "description": body[:4000],
            "color": int(cfg["embed_color"].lstrip("#"), 16),
            "footer": {"text": f"All times in Eastern ({TIME_LABEL})"},
        }],
        "allowed_mentions": {"parse": []},
    }


# ---------------------------------------------------------------------- discord
def post_webhook(url: str, payload: dict, attempts: int = 3, sleep=time.sleep) -> str:
    """POST and require Discord to confirm with a message id (?wait=true)."""
    target = url + ("&" if "?" in url else "?") + "wait=true"
    data = json.dumps(payload).encode("utf-8")
    last = None
    for i in range(1, attempts + 1):
        delay = 5 * 3 ** (i - 1)
        try:
            req = urllib.request.Request(target, data=data, method="POST", headers={
                "Content-Type": "application/json", "User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=20) as resp:
                body = json.loads(resp.read().decode("utf-8") or "{}")
            if isinstance(body, dict) and body.get("id"):
                return str(body["id"])
            last = "Discord returned no message id"
        except urllib.error.HTTPError as exc:
            last = f"HTTP {exc.code}"
            if exc.code == 429:
                try:
                    delay = min(float(json.loads(exc.read().decode()).get("retry_after", delay)), 60) + 1
                except Exception:
                    pass
            elif 400 <= exc.code < 500:
                raise DeliveryError(f"Discord rejected the message ({last}); check the webhook URL/secret")
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            last = f"network error: {exc.__class__.__name__}"
        log(f"discord post attempt {i}/{attempts} failed: {last}")
        if i < attempts:
            sleep(delay)
    raise DeliveryError(f"Discord delivery not confirmed ({last})")


def send_alert(alert_url: str | None, text: str, secrets=()) -> None:
    if not alert_url:
        log("no ALERT_WEBHOOK_URL set; failure is visible only in the Actions log")
        return
    try:
        post_webhook(alert_url, {"username": "VANTAGE Alerts", "content": f"⚠️ {text}"[:1900],
                                 "allowed_mentions": {"parse": []}}, attempts=2)
    except Exception as exc:  # never let alerting crash the run
        log(scrub(f"could not send alert: {exc}", secrets))


# -------------------------------------------------------------------- decisions
def decide(now_local: datetime, cfg: dict, state: dict, force: bool) -> str:
    """'run', 'skip-weekend', 'skip-sent', 'skip-early', or 'skip-gave-up'."""
    if force:
        return "run"
    if now_local.weekday() >= 5:
        return "skip-weekend"
    today = now_local.date().isoformat()
    if state.get("last_sent_date") == today:
        return "skip-sent"
    sh, sm = parse_hhmm(cfg["send_time"])
    if (now_local.hour, now_local.minute) < (sh, sm):
        return "skip-early"
    gh, gm = parse_hhmm(cfg["give_up_time"])
    if (now_local.hour, now_local.minute) >= (gh, gm) and state.get("alerted_date") == today:
        return "skip-gave-up"
    return "run"


def past_give_up(now_local: datetime, cfg: dict) -> bool:
    gh, gm = parse_hhmm(cfg["give_up_time"])
    return (now_local.hour, now_local.minute) >= (gh, gm)


def run(args, cfg=None, state_path: Path = STATE_PATH, sleep=time.sleep) -> int:
    cfg = cfg or load_config()
    tz = ZoneInfo(cfg["timezone"])
    webhook = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    alert_url = os.environ.get("ALERT_WEBHOOK_URL", "").strip() or None
    secrets = (webhook, alert_url)

    now_utc = datetime.fromisoformat(args.now) if args.now else datetime.now(timezone.utc)
    now_local = now_utc.astimezone(tz)
    today = now_local.date()
    state = load_state(state_path)

    verdict = decide(now_local, cfg, state, args.force)
    log(f"local time {now_local:%Y-%m-%d %H:%M %Z} ({now_local:%A}) -> {verdict}")
    if verdict != "run":
        return 0
    if not webhook and not args.dry_run:
        log("DISCORD_WEBHOOK_URL is not set")
        return 1

    def fail(reason: str, immediate_alert: bool) -> int:
        log(scrub(f"FAILED: {reason}", secrets))
        gave_up = past_give_up(now_local, cfg) and not args.force
        if (gave_up or immediate_alert) and state.get("alerted_date") != today.isoformat() and not args.dry_run:
            send_alert(alert_url, f"VANTAGE briefing for {today:%a %b} {today.day} not sent: {reason}", secrets)
            state["alerted_date"] = today.isoformat()
            save_state(state, state_path)
        # Stay green while retries remain; go red once we give up so GitHub emails you.
        return 1 if gave_up or args.force or args.dry_run else 0

    try:
        raw = json.loads(Path(args.input).read_text()) if args.input else fetch_raw(
            cfg["calendar_feed_url"], cfg["fetch_attempts"], sleep)
        events = parse_feed(raw, cfg["currency"])
        selection = select_today(events, today, tz, cfg["currency"], cfg["low_impact_mode"])
    except SourceError as exc:
        return fail(str(exc), immediate_alert=False)
    except SchemaError as exc:
        return fail(f"source data failed validation: {exc}", immediate_alert=True)

    payload = build_payload(selection, today, now_local, cfg)
    if args.dry_run:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        print("\n--- embed description as Discord will render it ---\n" + payload["embeds"][0]["description"])
        return 0

    try:
        message_id = post_webhook(webhook, payload, cfg["post_attempts"], sleep)
    except DeliveryError as exc:
        return fail(str(exc), immediate_alert=False)

    log(f"delivered to Discord (message id {message_id})")
    if not args.force:
        state.update(last_sent_date=today.isoformat(), message_id=message_id)
        save_state(state, state_path)
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--force", action="store_true")
    p.add_argument("--input")
    p.add_argument("--now")
    return run(p.parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
