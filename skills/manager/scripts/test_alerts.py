"""Tests for alert triage: what counts as a down, its recovery and a notice, how a down
pairs with its recovery, the timers that start triage agents, and alerts left off."""
import datetime
import io
import json
import os
import shutil
import unittest
from contextlib import redirect_stdout
from unittest import mock
from zoneinfo import ZoneInfo

import fixtures  # noqa: F401
import alerts

CH = "19:alerts@thread.tacv2"
T0 = datetime.datetime(2026, 10, 23, 10, 0, tzinfo=datetime.timezone.utc)


def at(minutes):
    return alerts.iso(T0 + datetime.timedelta(minutes=minutes))


def card(mid, minutes, text, person=False):
    msg = {"id": mid, "channelId": CH, "createdDateTime": at(minutes), "messageType": "message",
           "body": {"content": text}, "from": {"application": {"displayName": "Uptime Kuma"}}}
    if person:
        msg["from"] = {"user": {"displayName": "Someone", "id": "u1"}}
    return msg


def nr(mid, minutes, title, issue, resolved=False):
    text = (("RESOLVED - " if resolved else "") + "High - " + title +
            f"\n[View on New Relic](https://one.newrelic.com/alerts/issues/{issue})")
    return card(mid, minutes, text)


class AlertsCase(fixtures.TestCase):
    def setUp(self):
        self.st = {"cursors": {}, "seen": [], "incidents": {}, "last_up": {}}
        self.addCleanup(shutil.rmtree, alerts.STATE_DIR, True)

    def ingest(self, *msgs, now=None):
        unread = []
        changed = alerts.ingest(self.st, {CH: list(msgs)}, unread, now)
        return changed, unread

    def only(self):
        (inc,) = self.st["incidents"].values()
        return inc


class Classify(fixtures.TestCase):
    def test_recovery_words_win(self):
        self.assertEqual(alerts.classify("[UP] api is back online after being down"), "up")
        self.assertEqual(alerts.classify("RESOLVED - High - Pod failing"), "up")

    def test_expiry_notices(self):
        self.assertEqual(alerts.classify("Certificate for api.example.com will expire in 7 days"), "notice")

    def test_downs(self):
        for text in ("[DOWN] api", "Application payments is OutOfSync", "High - CPU over 90%", "Alert firing"):
            self.assertEqual(alerts.classify(text), "down", text)

    def test_chatter_is_nothing(self):
        self.assertIsNone(alerts.classify("Deploy finished for build 123"))


class MonitorNames(fixtures.TestCase):
    def test_uptime_kuma_monitor_in_brackets(self):
        self.assertEqual(alerts.monitor_of("[DOWN] [Payments API] timeout", "Alerts"), "Payments API")

    def test_new_relic_alert_and_recovery_name_the_same_workload(self):
        down = "High - Pod failing | airflow-worker-5d7d6fb94f-mt78w\n[View on New Relic](https://x/issues/abc)"
        up = "RESOLVED - High - Pod failing | airflow-worker-6c8d7f9b45-x7k2p\n[View on New Relic](https://x/issues/abc)"
        self.assertEqual(alerts.monitor_of(down, "Alerts"), "Pod failing | airflow-worker")
        self.assertEqual(alerts.monitor_of(down, "Alerts"), alerts.monitor_of(up, "Alerts"))

    def test_argocd_application(self):
        self.assertEqual(alerts.monitor_of("Application payments-api is OutOfSync.", "Argo"), "argocd:payments-api")

    def test_fallback_drops_status_words_and_times(self):
        self.assertEqual(alerts.monitor_of("Backup job failed at 03:15", "Ops"), "backup job at")
        self.assertEqual(alerts.monitor_of("DOWN", "Ops"), "ops")

    def test_new_relic_issue_id(self):
        self.assertEqual(alerts.issue_of("[View on New Relic](https://one.newrelic.com/alerts/issues/ab-12)"), "ab-12")
        self.assertIsNone(alerts.issue_of("no link"))


class Parsing(fixtures.TestCase):
    def test_parse_pads_short_fractions_and_assumes_utc(self):
        self.assertEqual(alerts.iso(alerts.parse("2026-10-23T10:00:00.02Z")), "2026-10-23T10:00:00Z")
        self.assertEqual(alerts.parse("2026-10-23T10:00:00").tzinfo, datetime.timezone.utc)
        self.assertIsNone(alerts.parse("soon"))
        self.assertIsNone(alerts.parse(None))

    def test_normalise_reads_cards_and_tells_bots_from_people(self):
        msg = {"id": "1", "createdDateTime": "2026-10-23T10:00:00Z", "messageType": "message",
               "from": {"application": {"displayName": "New Relic"}},
               "attachments": [{"content": json.dumps({"body": [{"type": "TextBlock", "text": "High - CPU"},
                                                                {"type": "TextBlock", "text": "High - CPU"}]})}]}
        row = alerts.normalise(msg)
        self.assertEqual((row["bot"], row["sender"], row["text"], row["unread"]), (True, "New Relic", "High - CPU", False))
        self.assertFalse(alerts.normalise({**msg, "from": {"user": {"id": "u"}}})["bot"])

    def test_a_list_row_with_an_empty_card_is_unread(self):
        msg = {"id": "1", "createdDateTime": "2026-10-23T10:00:00Z", "attachments": [{"content": None}]}
        self.assertTrue(alerts.normalise(msg)["unread"])

    def test_channel_from_the_uri(self):
        self.assertEqual(alerts.channel_of({"uri": "teams:///teams/T/channels/19%3Aabc%40thread/messages/1"}),
                         "19:abc@thread")


class Pairing(AlertsCase):
    def test_a_recovery_within_ten_minutes_is_self_healed(self):
        self.ingest(card("1", 0, "[DOWN] [API] timeout"), card("2", 9, "[UP] [API] back online"))
        self.assertEqual(self.only()["status"], "self-healed")

    def test_a_later_recovery_is_resolved(self):
        self.ingest(card("1", 0, "[DOWN] [API] timeout"))
        self.ingest(card("2", 25, "[UP] [API] back online"))
        self.assertEqual(self.only()["status"], "resolved")

    def test_repeats_add_to_the_open_incident(self):
        self.ingest(card("1", 0, "[DOWN] [API] timeout"), card("2", 5, "[DOWN] [API] timeout"))
        self.assertEqual(self.only()["repeats"], 1)

    def test_each_message_is_handled_once(self):
        self.ingest(card("1", 0, "[DOWN] [API] timeout"))
        self.ingest(card("1", 0, "[DOWN] [API] timeout"))
        self.assertEqual(self.only()["repeats"], 0)

    def test_peoples_posts_are_ignored(self):
        self.ingest(card("1", 0, "the API is down for me too", person=True))
        self.assertEqual(self.st["incidents"], {})

    def test_a_recovery_read_first_clears_its_down(self):
        self.ingest(card("2", 5, "[UP] [API] back online"))
        self.ingest(card("1", 0, "[DOWN] [API] timeout"))
        self.assertEqual(self.only()["status"], "self-healed")

    def test_an_unread_card_holds_back_the_cards_after_it(self):
        unread_row = {"id": "1", "channelId": CH, "createdDateTime": at(0), "attachments": [{"content": None}]}
        changed, unread = self.ingest(unread_row, card("2", 1, "[DOWN] [API] timeout"))
        self.assertEqual((changed, unread), ([], [(CH, "1")]))
        self.assertNotIn("2", self.st["seen"])

    def test_new_relic_recovery_clears_only_its_own_issue(self):
        self.ingest(nr("1", 0, "Pod failing | web-5d7d6fb94f-mt78w", "aaa"),
                    nr("2", 1, "Pod failing | web-5d7d6fb94f-x7k2p", "bbb"))
        self.ingest(nr("3", 30, "Pod failing | web-5d7d6fb94f-mt78w", "aaa", resolved=True))
        self.assertEqual(self.only()["status"], "open")
        self.ingest(nr("4", 31, "Pod failing | web-5d7d6fb94f-x7k2p", "bbb", resolved=True))
        self.assertEqual(self.only()["status"], "resolved")

    def test_suppressed_cards_are_skipped_until_the_rule_ends(self):
        os.makedirs(alerts.STATE_DIR, exist_ok=True)
        with open(alerts.SUPPRESS, "w") as f:
            json.dump([{"match": "staging", "until": at(60)}], f)
        self.ingest(card("1", 0, "[DOWN] [Staging API] timeout"), now=T0)
        self.assertEqual(self.st["incidents"], {})
        self.ingest(card("2", 61, "[DOWN] [Staging API] timeout"), now=T0 + datetime.timedelta(minutes=61))
        self.assertEqual(len(self.st["incidents"]), 1)


class Timers(AlertsCase):
    def tick(self, minutes):
        return alerts.timers(self.st, T0 + datetime.timedelta(minutes=minutes))

    def test_a_down_gets_ten_minutes_to_heal_before_an_agent(self):
        self.ingest(card("1", 0, "[DOWN] [API] timeout"))
        self.assertEqual(self.tick(9), [])
        self.assertEqual([k for k, _ in self.tick(11)], ["agent"])
        self.assertEqual(self.only()["status"], "triaging")

    def test_a_notice_goes_to_an_agent_at_once(self):
        self.ingest(card("1", 0, "Certificate for [api.example.com] will expire in 7 days"))
        self.assertEqual([k for k, _ in self.tick(0)], ["agent"])

    def test_a_silent_agent_is_retried_once_then_it_needs_you(self):
        self.ingest(card("1", 0, "[DOWN] [API] timeout"))
        self.tick(11)
        self.assertEqual([k for k, _ in self.tick(72)], ["agent"])
        self.assertEqual([k for k, _ in self.tick(133)], ["needs-you"])
        self.assertIn("no answer after 2 tries", self.only()["reason"])

    def test_will_self_heal_still_open_at_the_recheck_needs_you(self):
        self.ingest(card("1", 0, "[DOWN] [API] timeout"))
        self.tick(11)
        alerts.cmd_verdict(self.st, [self.only()["id"], "--verdict", "self-heal", "--reason", "restarts",
                                     "--recheck", "30"], T0 + datetime.timedelta(minutes=15))
        self.assertEqual(self.only()["status"], "will-self-heal")
        self.assertEqual(self.tick(44), [])
        self.assertEqual([k for k, _ in self.tick(45)], ["needs-you"])


class Verdicts(AlertsCase):
    def setUp(self):
        super().setUp()
        self.ingest(card("1", 0, "[DOWN] [API] timeout"))
        self.id = self.only()["id"]

    def verdict(self, *args):
        return alerts.cmd_verdict(self.st, [self.id, *args], T0 + datetime.timedelta(minutes=20))

    def test_needs_you_is_raised(self):
        _, acts = self.verdict("--verdict", "needs-you", "--reason", "disk full", "--next", "grow it")
        self.assertEqual(([k for k, _ in acts], self.only()["next_step"]), (["needs-you"], "grow it"))

    def test_a_cleared_incident_keeps_its_status(self):
        self.ingest(card("2", 5, "[UP] [API] back online"))
        self.verdict("--verdict", "needs-you", "--reason", "x")
        self.assertEqual(self.only()["status"], "self-healed")

    def test_recheck_takes_minutes_or_a_time(self):
        self.verdict("--verdict", "self-heal", "--reason", "r", "--recheck", at(90))
        self.assertEqual(self.only()["recheck_at"], at(90))

    def test_a_bad_verdict_exits(self):
        with self.assertRaises(SystemExit):
            self.verdict("--verdict", "maybe")


class Housekeeping(AlertsCase):
    def test_prune_drops_old_cleared_incidents_but_keeps_open_ones(self):
        self.ingest(card("1", 0, "[DOWN] [Old] x"), card("2", 1, "[UP] [Old] back online"), card("3", 2, "[DOWN] [Open] x"))
        alerts.prune(self.st, T0 + datetime.timedelta(days=8))
        self.assertEqual([i["monitor"] for i in self.st["incidents"].values()], ["Open"])
        self.assertEqual(self.st["last_up"], {})

    def test_board_doc_holds_today_and_anything_open(self):
        self.ingest(card("1", 0, "[DOWN] [Open] x"), card("2", 1, "[DOWN] [Healed] x"), card("3", 2, "[UP] [Healed] ok"))
        old = card("4", -60 * 24 * 2, "[DOWN] [Yesterday] x")
        self.ingest(old, card("5", -60 * 24 * 2 + 1, "[UP] [Yesterday] back online"))
        with mock.patch("alerts.LOCAL_TZ", ZoneInfo("Europe/London")):
            _, fp = alerts.write_doc(self.st, T0)
        with open(fp) as f:
            doc = json.load(f)
        self.assertEqual([i["monitor"] for i in doc["incidents"]], ["Healed", "Open"])
        self.assertEqual((doc["counts"]["open"], doc["counts"]["self-healed"]), (1, 1))

    def test_report_writes_the_agent_prompt(self):
        self.ingest(card("1", 0, "[DOWN] [API] timeout"))
        acts = alerts.timers(self.st, T0 + datetime.timedelta(minutes=11))
        out = io.StringIO()
        with redirect_stdout(out):
            alerts.report(self.st, T0 + datetime.timedelta(minutes=11), [], acts)
        lines = out.getvalue().splitlines()
        self.assertTrue(lines[0].startswith(f"agent {self.only()['id']} "))
        with open(lines[0].split()[2]) as f:
            self.assertIn("Alert: API", f.read())
        self.assertTrue(lines[1].startswith("board doc_id "))


class AlertsOff(AlertsCase):
    """No channels file: alerts are off, and every command says so or does nothing."""

    def run_cmd(self, *argv):
        out = io.StringIO()
        with redirect_stdout(out):
            alerts.run_command(list(argv))
        return out.getvalue()

    def test_no_channels_file_means_alerts_off(self):
        self.assertEqual(alerts.CHANNELS, {})
        self.assertIn("alerts off: no channels", self.run_cmd("channels"))

    def test_search_reads_asks_for_nothing(self):
        out = json.loads(self.run_cmd("search-reads", "--now", at(0)))
        self.assertEqual((out["searches"], out["gap"]), ([], None))

    def test_tick_with_nothing_open(self):
        self.assertEqual(self.run_cmd("tick", "--now", at(0)), "nothing new\n")


class Search(AlertsCase):
    def setUp(self):
        super().setUp()
        os.makedirs(alerts.STATE_DIR, exist_ok=True)
        p = mock.patch("alerts.CHANNELS", {CH: "Alerts"})
        p.start()
        self.addCleanup(p.stop)

    def reads(self, now):
        out = io.StringIO()
        with redirect_stdout(out):
            alerts.cmd_search_reads(now)
        return json.loads(out.getvalue())

    def test_hourly_windows_reaching_back_for_index_lag(self):
        alerts.save_search({"checked_to": at(0), "known": {}, "pending": []})
        plan = self.reads(T0 + datetime.timedelta(minutes=60))
        self.assertEqual([s["afterDateTime"] for s in plan["searches"]], [at(-45), at(15)])
        self.assertEqual(plan["searches"][0]["beforeDateTime"], at(15))
        self.assertNotIn("beforeDateTime", plan["searches"][-1])
        self.assertIsNone(plan["gap"])

    def test_a_long_gap_is_handed_to_the_manager(self):
        alerts.save_search({"checked_to": at(-60 * 10), "known": {}, "pending": []})
        plan = self.reads(T0)
        self.assertEqual(len(plan["searches"]), alerts.SEARCH_MAX_WINDOWS)
        self.assertEqual(plan["gap"], [at(-60 * 10 - 45), at(-60 * 6)])

    def test_health_only_complains_in_working_hours(self):
        path = os.path.join(alerts.STATE_DIR, "health.json")
        with open(path, "w") as f:
            json.dump({"hits": []}, f)
        with mock.patch("alerts.LOCAL_TZ", ZoneInfo("Europe/London")):
            for when, want in ((T0, True), (T0.replace(hour=22), False),
                               (T0 + datetime.timedelta(days=1), False)):  # a Saturday
                out = io.StringIO()
                with redirect_stdout(out):
                    alerts.cmd_search_health([path], when)
                self.assertEqual(out.getvalue().startswith("unhealthy"), want, when)


if __name__ == "__main__":
    unittest.main()
