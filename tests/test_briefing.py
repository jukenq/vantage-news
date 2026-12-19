import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import briefing as b  # noqa: E402

CFG = b.load_config()
TZ = ZoneInfo(CFG["timezone"])
FIXTURE = json.loads((ROOT / "tests" / "fixture_week.json").read_text())
NOW = "2026-12-18T14:25:00+00:00"  # 8:25 AM CST, Friday
HOOK = "https://discord.com/api/webhooks/111/SECRET-TOKEN"


def args(**kw):
    d = dict(dry_run=False, force=False, input=None, now=NOW)
    d.update(kw)
    return type("A", (), d)()


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name) / "last_sent.json"
        self.env = mock.patch.dict(os.environ, {"DISCORD_WEBHOOK_URL": HOOK, "ALERT_WEBHOOK_URL": "https://discord.com/api/webhooks/222/ALERT"})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()


class TestTimezone(unittest.TestCase):
    """The workflow fires at fixed UTC times; the script decides using Chicago local time."""

    def local(self, iso):
        return datetime.fromisoformat(iso).astimezone(TZ)

    def d(self, iso):
        return b.decide(self.local(iso), CFG, {}, False)

    def test_summer_cdt(self):  # UTC-5
        self.assertEqual(self.d("2026-07-15T13:05:00+00:00"), "skip-early")  # 8:05 CDT
        self.assertEqual(self.d("2026-07-15T13:25:00+00:00"), "run")         # 8:25 CDT

    def test_winter_cst(self):  # UTC-6
        self.assertEqual(self.d("2026-12-16T13:25:00+00:00"), "skip-early")  # 7:25 CST
        self.assertEqual(self.d("2026-12-16T14:25:00+00:00"), "run")         # 8:25 CST

    def test_around_dst_changes(self):
        self.assertEqual(self.d("2026-03-09T13:25:00+00:00"), "run")         # Mon after spring-forward, 8:25 CDT
        self.assertEqual(self.d("2026-03-09T12:25:00+00:00"), "skip-early")  # 7:25 CDT
        self.assertEqual(self.d("2026-11-02T14:25:00+00:00"), "run")         # Mon after fall-back, 8:25 CST
        self.assertEqual(self.d("2026-11-02T13:25:00+00:00"), "skip-early")  # 7:25 CST

    def test_exactly_8_15(self):
        self.assertEqual(self.d("2026-12-16T14:15:00+00:00"), "run")
        self.assertEqual(self.d("2026-12-16T14:14:00+00:00"), "skip-early")

    def test_weekend_skipped(self):
        self.assertEqual(self.d("2026-12-19T15:00:00+00:00"), "skip-weekend")
        self.assertEqual(self.d("2026-12-20T15:00:00+00:00"), "skip-weekend")

    def test_utc_date_differs_from_chicago_date(self):
        # 2026-12-19 03:00 UTC is still Friday Dec 18 evening in Chicago -> not a weekend run, but after give-up
        l = self.local("2026-12-19T03:00:00+00:00")
        self.assertEqual((l.weekday(), l.day), (4, 18))

    def test_cron_window_covers_both_seasons(self):
        # cron: minutes 5,25,45 of UTC hours 13-17. First eligible run must be soon after 8:15 and before 11:00.
        for day, label in (("2026-07-15", "CDT"), ("2026-12-16", "CST")):
            runs = [datetime.fromisoformat(f"{day}T{h:02d}:{m:02d}:00+00:00").astimezone(TZ)
                    for h in range(13, 18) for m in (5, 25, 45)]
            ok = [r for r in runs if b.decide(r, CFG, {}, False) == "run"]
            self.assertTrue(ok, label)
            first = ok[0]
            self.assertLessEqual((first.hour * 60 + first.minute) - (8 * 60 + 15), 20, label)
            self.assertGreaterEqual(len([r for r in ok if not b.past_give_up(r, CFG)]), 5, label)


class TestSelectionAndFormat(unittest.TestCase):
    def build(self, raw=FIXTURE, mode="relevant"):
        events = b.parse_feed(raw, "USD")
        today = datetime.fromisoformat(NOW).astimezone(TZ).date()
        sel = b.select_today(events, today, TZ, "USD", mode)
        now_local = datetime.fromisoformat(NOW).astimezone(TZ)
        return sel, b.build_payload(sel, today, now_local, CFG)

    def test_times_converted_to_central_and_only_today(self):
        (high, medium, low, _), payload = self.build()
        desc = payload["embeds"][0]["description"]
        self.assertIn("**7:30 AM — Core PCE Price Index m/m**", desc)   # 8:30 ET -> 7:30 CT
        self.assertIn("**12:00 PM — Fed Chair Powell Speaks**", desc)   # 1:00 PM ET -> 12:00 PM CT
        self.assertNotIn("Unemployment Claims", desc)                   # yesterday
        self.assertNotIn("Retail Sales", desc)                          # Monday
        self.assertNotIn("BOJ", desc)                                   # not USD
        self.assertEqual([e.title for e in high], ["Core PCE Price Index m/m", "Fed Chair Powell Speaks"])

    def test_event_just_after_midnight_ET_is_still_today_in_central(self):
        (_, medium, _, _), _ = self.build()
        self.assertIn("Overnight-ish Event", [e.title for e in medium])  # 00:30 ET Dec 19 = 11:30 PM CT Dec 18

    def test_low_impact_filtering(self):
        (_, _, low, _), _ = self.build()
        titles = [e.title for e in low]
        self.assertIn("FOMC Member Williams Speaks", titles)
        self.assertIn("Treasury Auction 20-y Bond", titles)
        self.assertNotIn("Federal Budget Balance", titles)  # not relevant
        (_, _, low_all, _), _ = self.build(mode="all")
        self.assertIn("Federal Budget Balance", [e.title for e in low_all])
        (_, _, low_none, _), _ = self.build(mode="none")
        self.assertEqual(low_none, [])

    def test_all_day_event(self):
        (_, _, low, _), payload = self.build(mode="all")
        self.assertIn("All Day — Some Tentative Thing", payload["embeds"][0]["description"])

    def test_embed_style(self):
        _, payload = self.build()
        e = payload["embeds"][0]
        self.assertEqual(e["color"], 0xE9D6A7)
        self.assertEqual(e["title"], "📅 VANTAGE | DAILY FUTURES NEWS")
        self.assertIn("Date: Friday, December 18, 2026", e["description"])
        self.assertIn("🔴 **HIGH IMPACT**", e["description"])
        self.assertIn("**SESSION OUTLOOK**", e["description"])
        self.assertIn("https://www.forexfactory.com/calendar?day=dec18.2026", e["description"])
        self.assertIn("*Source: Forex Factory*", e["description"])
        self.assertEqual(e["footer"]["text"], "All times CST (Central)")
        self.assertEqual(payload["allowed_mentions"], {"parse": []})
        self.assertLess(len(e["description"]), 4096)

    def test_dst_label_in_summer(self):
        now_local = datetime.fromisoformat("2026-07-15T14:00:00+00:00").astimezone(TZ)
        p = b.build_payload(([], [], [], []), now_local.date(), now_local, CFG)
        self.assertEqual(p["embeds"][0]["footer"]["text"], "All times CDT (Central)")

    def test_no_significant_events(self):
        raw = [e for e in FIXTURE if not (e["country"] == "USD" and e["date"].startswith("2026-12-18"))
               and e["title"] != "Overnight-ish Event"]
        raw += [{"title": f"EUR filler {i}", "country": "EUR", "date": "2026-12-18T05:00:00-05:00", "impact": "Low"} for i in range(3)]
        _, payload = self.build(raw)
        self.assertIn("No major USD economic releases are scheduled today.", payload["embeds"][0]["description"])

    def test_holiday(self):
        raw = [e for e in FIXTURE if e["country"] != "USD" or not e["date"].startswith("2026-12-18")]
        raw.append({"title": "Bank Holiday", "country": "USD", "date": "2026-12-18T00:00:00-05:00", "impact": "Holiday"})
        _, payload = self.build(raw)
        self.assertIn("US holiday:", payload["embeds"][0]["description"])

    def test_markdown_escaped_and_overflow_capped(self):
        raw = list(FIXTURE) + [{"title": f"Event_{i}*", "country": "USD", "date": "2026-12-18T11:00:00-05:00",
                                "impact": "Medium"} for i in range(30)]
        _, payload = self.build(raw)
        d = payload["embeds"][0]["description"]
        self.assertIn("Event\\_0\\*", d)
        self.assertIn("more*", d)
        self.assertLess(len(d), 4096)


class TestValidation(unittest.TestCase):
    def test_rejects_non_list_and_empty(self):
        for bad in ({"error": "x"}, [], "<html>blocked</html>", None):
            with self.assertRaises(b.SchemaError):
                b.parse_feed(bad, "USD")

    def test_rejects_renamed_fields(self):
        renamed = [{"name": e["title"], "currency": e["country"], "time": e["date"], "level": e["impact"]} for e in FIXTURE]
        with self.assertRaises(b.SchemaError):
            b.parse_feed(renamed, "USD")

    def test_rejects_timestamps_without_offset(self):
        naive = [dict(e, date=e["date"][:19]) for e in FIXTURE]
        with self.assertRaises(b.SchemaError):
            b.parse_feed(naive, "USD")

    def test_tolerates_one_bad_row(self):
        raw = list(FIXTURE) + [{"title": "x"}]
        self.assertEqual(len(b.parse_feed(raw, "USD")), len(FIXTURE))

    def test_stale_feed_no_events_today(self):
        events = b.parse_feed(FIXTURE, "USD")
        with self.assertRaises(b.SchemaError):
            b.select_today(events, datetime(2026, 12, 28).date(), TZ, "USD", "relevant")


class TestRunFlow(Base):
    def feed_file(self, raw=FIXTURE, name="feed.json"):
        p = Path(self.tmp.name) / name
        p.write_text(json.dumps(raw))
        return str(p)

    def go(self, **kw):
        return b.run(args(input=kw.pop("input", None) or self.feed_file(), **kw), cfg=CFG, state_path=self.state, sleep=lambda s: None)

    def test_sends_once_and_records_state(self):
        with mock.patch.object(b, "post_webhook", return_value="999") as post:
            self.assertEqual(self.go(), 0)
            self.assertEqual(self.go(), 0)  # second scheduled run the same day
            self.assertEqual(self.go(now="2026-12-18T15:05:00+00:00"), 0)
        self.assertEqual(post.call_count, 1)
        st = json.loads(self.state.read_text())
        self.assertEqual((st["last_sent_date"], st["message_id"]), ("2026-12-18", "999"))

    def test_next_day_sends_again(self):
        self.state.write_text(json.dumps({"last_sent_date": "2026-12-17", "message_id": "1", "alerted_date": None}))
        with mock.patch.object(b, "post_webhook", return_value="2") as post:
            self.go()
        self.assertEqual(post.call_count, 1)

    def test_too_early_and_weekend_send_nothing(self):
        with mock.patch.object(b, "post_webhook") as post:
            self.go(now="2026-12-18T13:25:00+00:00")  # 7:25 CST
            self.go(now="2026-12-19T15:00:00+00:00")  # Saturday
        post.assert_not_called()

    def test_discord_failure_does_not_mark_sent_and_retries_next_run(self):
        with mock.patch.object(b, "post_webhook", side_effect=b.DeliveryError("HTTP 500")) as post:
            self.assertEqual(self.go(), 0)               # still within retry window -> stays green
        self.assertFalse(self.state.exists())  # nothing recorded -> next run will try again
        with mock.patch.object(b, "post_webhook", return_value="5") as post:
            self.assertEqual(self.go(now="2026-12-18T14:45:00+00:00"), 0)
        self.assertEqual(json.loads(self.state.read_text())["last_sent_date"], "2026-12-18")

    def test_gives_up_alerts_once_and_goes_red(self):
        late = "2026-12-18T17:05:00+00:00"  # 11:05 CST, past give-up
        with mock.patch.object(b, "post_webhook", side_effect=b.DeliveryError("HTTP 500")), \
             mock.patch.object(b, "send_alert") as alert:
            self.assertEqual(self.go(now=late), 1)
            self.assertEqual(self.go(now="2026-12-18T17:25:00+00:00"), 0)  # already alerted: quiet
        self.assertEqual(alert.call_count, 1)

    def test_source_unreachable_never_sends(self):
        with mock.patch.object(b, "fetch_raw", side_effect=b.SourceError("HTTP 429")), \
             mock.patch.object(b, "post_webhook") as post:
            self.assertEqual(b.run(args(), cfg=CFG, state_path=self.state, sleep=lambda s: None), 0)
        post.assert_not_called()

    def test_changed_source_format_alerts_immediately_and_sends_nothing(self):
        renamed = [{"name": e["title"]} for e in FIXTURE]
        with mock.patch.object(b, "post_webhook") as post, mock.patch.object(b, "send_alert") as alert:
            self.go(input=self.feed_file(renamed, "bad.json"))
        post.assert_not_called()
        self.assertEqual(alert.call_count, 1)
        self.assertIn("validation", alert.call_args[0][1])

    def test_dry_run_sends_nothing_and_saves_nothing(self):
        with mock.patch.object(b, "post_webhook") as post:
            self.assertEqual(self.go(dry_run=True), 0)
        post.assert_not_called()
        self.assertFalse(self.state.exists())

    def test_force_sends_but_does_not_block_the_real_run(self):
        with mock.patch.object(b, "post_webhook", return_value="7") as post:
            self.go(force=True, now="2026-12-19T15:00:00+00:00" if False else NOW)
        self.assertEqual(post.call_count, 1)
        self.assertFalse(self.state.exists())

    def test_missing_webhook_secret_fails_loudly(self):
        with mock.patch.dict(os.environ, {"DISCORD_WEBHOOK_URL": ""}):
            self.assertEqual(self.go(), 1)


class _Resp(io.BytesIO):
    def __enter__(self): return self
    def __exit__(self, *a): return False


class TestDiscordDelivery(unittest.TestCase):
    def test_success_requires_message_id(self):
        with mock.patch("urllib.request.urlopen", return_value=_Resp(b'{"id": "123"}')) as u:
            self.assertEqual(b.post_webhook(HOOK, {"content": "x"}, sleep=lambda s: None), "123")
        self.assertIn("wait=true", u.call_args[0][0].full_url)
        with mock.patch("urllib.request.urlopen", return_value=_Resp(b"{}")):
            with self.assertRaises(b.DeliveryError):
                b.post_webhook(HOOK, {}, attempts=2, sleep=lambda s: None)

    def test_retries_on_500_then_succeeds(self):
        err = urllib.error.HTTPError(HOOK, 500, "boom", {}, io.BytesIO(b""))
        with mock.patch("urllib.request.urlopen", side_effect=[err, _Resp(b'{"id": "9"}')]) as u:
            self.assertEqual(b.post_webhook(HOOK, {}, sleep=lambda s: None), "9")
        self.assertEqual(u.call_count, 2)

    def test_rate_limit_honours_retry_after(self):
        err = urllib.error.HTTPError(HOOK, 429, "rl", {}, io.BytesIO(b'{"retry_after": 2}'))
        sleeps = []
        with mock.patch("urllib.request.urlopen", side_effect=[err, _Resp(b'{"id": "9"}')]):
            b.post_webhook(HOOK, {}, sleep=sleeps.append)
        self.assertEqual(sleeps, [3.0])

    def test_bad_webhook_fails_fast_without_leaking_url(self):
        err = urllib.error.HTTPError(HOOK, 404, "nf", {}, io.BytesIO(b""))
        with mock.patch("urllib.request.urlopen", side_effect=err) as u:
            with self.assertRaises(b.DeliveryError) as cm:
                b.post_webhook(HOOK, {}, sleep=lambda s: None)
        self.assertEqual(u.call_count, 1)
        self.assertNotIn("SECRET-TOKEN", str(cm.exception))

    def test_fetch_retries_then_raises(self):
        err = urllib.error.HTTPError("u", 429, "slow down", {}, io.BytesIO(b""))
        with mock.patch("urllib.request.urlopen", side_effect=err) as u:
            with self.assertRaises(b.SourceError):
                b.fetch_raw("https://example.invalid/feed.json", attempts=3, sleep=lambda s: None)
        self.assertEqual(u.call_count, 3)

    def test_secret_never_printed(self):
        buf = io.StringIO()
        with mock.patch.dict(os.environ, {"DISCORD_WEBHOOK_URL": HOOK}), mock.patch("sys.stdout", buf), \
             tempfile.TemporaryDirectory() as t, \
             mock.patch.object(b, "post_webhook", side_effect=b.DeliveryError(f"oops {HOOK}")):
            p = Path(t) / "f.json"; p.write_text(json.dumps(FIXTURE))
            b.run(args(input=str(p)), cfg=CFG, state_path=Path(t) / "s.json", sleep=lambda s: None)
        self.assertNotIn("SECRET-TOKEN", buf.getvalue())


if __name__ == "__main__":
    unittest.main(verbosity=2)
