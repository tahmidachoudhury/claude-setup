"""Tests for cmuxlib: running cmux, parsing its rows, and the install's config."""
import json
import os
import subprocess
import sys
import unittest
from unittest import mock

import fixtures  # first: scratch HOME and state paths
import cmuxlib


class Run(fixtures.TestCase):
    def test_returns_stdout_on_success(self):
        self.assertEqual(cmuxlib.run(sys.executable, "-c", "print('hi')"), "hi\n")

    def test_failure_is_none_unless_any_rc(self):
        cmd = (sys.executable, "-c", "print('partial'); raise SystemExit(3)")
        self.assertIsNone(cmuxlib.run(*cmd))
        self.assertEqual(cmuxlib.run(*cmd, any_rc=True), "partial\n")

    def test_missing_binary_is_none(self):
        self.assertIsNone(cmuxlib.run("/nonexistent/cmux-binary"))

    def test_hang_is_none(self):
        with mock.patch("cmuxlib.subprocess.run", side_effect=subprocess.TimeoutExpired("cmux", 20)):
            self.assertIsNone(cmuxlib.cmux("workspace", "list"))


class Workspaces(fixtures.TestCase):
    def test_parses_rows_with_selected_marker_and_spaces_in_titles(self):
        out = ("  workspace:1 11111111-aaaa  Manager\n"
               "* workspace:2 22222222-bbbb  Fix the DNS cut-over [selected]\n"
               "garbage\n")
        with mock.patch("cmuxlib.cmux", return_value=out):
            rows = cmuxlib.workspaces()
        self.assertEqual(rows, {"11111111-aaaa": ("workspace:1", "Manager"),
                                "22222222-bbbb": ("workspace:2", "Fix the DNS cut-over")})

    def test_none_when_cmux_cannot_be_read(self):
        with mock.patch("cmuxlib.cmux", return_value=None):
            self.assertIsNone(cmuxlib.workspaces())


class Notifications(fixtures.TestCase):
    def test_body_and_title_may_hold_pipes(self):
        line = ("0:N-1|WS-1|SF-1|unread|Claude|Needs input|Pick a | b, or c|"
                "2026-10-23T10:00:00.5Z|pct:Title | with pipe")
        with mock.patch("cmuxlib.cmux", return_value=line + "\n"):
            rows = cmuxlib.notifications()
        self.assertEqual(rows, [{"id": "N-1", "workspace": "WS-1", "surface": "SF-1", "unread": True,
                                 "subtitle": "Needs input", "body": "Pick a | b, or c",
                                 "time": "2026-10-23T10:00:00.5Z"}])

    def test_read_rows_and_malformed_lines(self):
        out = ("1:N-2|WS|SF|read|Claude||done|2026-10-23T10:00:00Z|pct:t\n"
               "not a row\n"
               "2:N-3|WS|SF|unread|Claude|x|no timestamp|pct:t\n")
        with mock.patch("cmuxlib.cmux", return_value=out):
            rows = cmuxlib.notifications()
        self.assertEqual([(r["id"], r["unread"]) for r in rows], [("N-2", False)])

    def test_none_when_cmux_failed(self):
        with mock.patch("cmuxlib.cmux", return_value=None):
            self.assertIsNone(cmuxlib.notifications())

    def test_ask_text_joins_subtitle_and_cut_body(self):
        self.assertEqual(cmuxlib.ask_text({"subtitle": "Permission", "body": "x" * 300}, 5), "Permission | xxxxx")
        self.assertEqual(cmuxlib.ask_text({"subtitle": "", "body": "only body"}), "only body")


class HookRuns(fixtures.TestCase):
    def test_hook_runs_are_the_macos_temp_cwds(self):
        self.assertTrue(cmuxlib.is_hook_run({"cwd": "/private/var/folders/x/T/abc"}))
        self.assertTrue(cmuxlib.is_hook_run({"cwd": "/var/folders/x"}))
        self.assertFalse(cmuxlib.is_hook_run({"cwd": "/home/me/repo"}))
        self.assertFalse(cmuxlib.is_hook_run({}))


class Config(fixtures.TestCase):
    """The defaults are how the skill behaved before it had a config, so a bad file must
    never stop it. test_sweep covers the missing file and the partial merge."""

    def tearDown(self):
        if os.path.exists(cmuxlib.CONFIG):
            os.remove(cmuxlib.CONFIG)

    def write(self, text):
        os.makedirs(os.path.dirname(cmuxlib.CONFIG), exist_ok=True)
        with open(cmuxlib.CONFIG, "w") as f:
            f.write(text)

    def test_config_lives_in_the_state_dir_override(self):
        self.assertEqual(cmuxlib.CONFIG, os.path.join(fixtures.STATE, "config.json"))

    def test_broken_json_means_defaults(self):
        self.write("{not json")
        self.assertEqual(cmuxlib.config(), cmuxlib.DEFAULTS)

    def test_a_non_object_file_means_defaults(self):
        self.write("[1, 2]")
        self.assertEqual(cmuxlib.config(), cmuxlib.DEFAULTS)

    def test_a_section_of_the_wrong_type_falls_back(self):
        self.write(json.dumps({"board": "off", "models": None}))
        cfg = cmuxlib.config()
        self.assertEqual(cfg["board"], cmuxlib.DEFAULTS["board"])
        self.assertEqual(cfg["models"], cmuxlib.DEFAULTS["models"])

    def test_board_off_keeps_the_default_theme(self):
        self.write(json.dumps({"board": {"enabled": False}}))
        self.assertEqual(cmuxlib.config()["board"], {"enabled": False, "theme": "classic"})

    def test_unknown_keys_are_dropped(self):
        self.write(json.dumps({"tz": "UTC", "colour": "red"}))
        self.assertEqual(set(cmuxlib.config()), set(cmuxlib.DEFAULTS))

    def test_explicit_path_for_the_installer(self):
        other = os.path.join(fixtures.ROOT, "other-config.json")
        with open(other, "w") as f:
            json.dump({"tz": "Asia/Tokyo"}, f)
        self.assertEqual(cmuxlib.config(other)["tz"], "Asia/Tokyo")
        self.assertEqual(cmuxlib.config()["tz"], cmuxlib.DEFAULT_TZ)

    def test_changing_a_result_never_changes_the_defaults(self):
        cmuxlib.config()["board"]["enabled"] = False
        self.assertTrue(cmuxlib.config()["board"]["enabled"])
        self.assertTrue(cmuxlib.DEFAULTS["board"]["enabled"])

    def test_local_tz_follows_config(self):
        self.write(json.dumps({"tz": "America/New_York"}))
        self.assertEqual(str(cmuxlib.local_tz()), "America/New_York")

    def test_local_tz_survives_malformed_names(self):
        for bad in (5, "", "../etc/passwd"):
            self.write(json.dumps({"tz": bad}))
            self.assertEqual(str(cmuxlib.local_tz()), "Europe/London", bad)


class Telemetry(fixtures.TestCase):
    """Sessions the manager starts push metrics only while config.json's monitoring is on."""

    def tearDown(self):
        if os.path.exists(cmuxlib.CONFIG):
            os.remove(cmuxlib.CONFIG)

    def monitoring(self, on):
        with open(cmuxlib.CONFIG, "w") as f:
            json.dump({"monitoring": {"enabled": on}}, f)

    def test_off_by_default_and_the_command_is_unchanged(self):
        self.assertEqual(cmuxlib.telemetry_env("Fix DNS"), {})
        with mock.patch("cmuxlib.WRAPPER", "/w"):
            self.assertEqual(cmuxlib.claude_command(["--name", "x"], 60, title="x"),
                             "env CLAUDE_AUTOCOMPACT_PCT_OVERRIDE=60 /w --name x")

    def test_on_pushes_cumulative_otlp_metrics_and_no_logs(self):
        self.monitoring(True)
        env = cmuxlib.telemetry_env("Fix DNS")
        self.assertEqual(env["CLAUDE_CODE_ENABLE_TELEMETRY"], "1")
        self.assertEqual(env["OTEL_METRICS_EXPORTER"], "otlp")
        self.assertEqual(env["OTEL_EXPORTER_OTLP_METRICS_ENDPOINT"], "http://127.0.0.1:9090/api/v1/otlp/v1/metrics")
        self.assertEqual(env["OTEL_EXPORTER_OTLP_METRICS_TEMPORALITY_PREFERENCE"], "cumulative")
        self.assertEqual(env["OTEL_METRICS_INCLUDE_ACCOUNT_UUID"], "false")
        self.assertNotIn("OTEL_LOGS_EXPORTER", env)

    def test_the_title_is_percent_encoded(self):
        self.monitoring(True)
        self.assertEqual(cmuxlib.telemetry_env("webapp#12 fix, DNS=1")["OTEL_RESOURCE_ATTRIBUTES"],
                         "manager.workspace=webapp%2312%20fix%2C%20DNS%3D1")

    def test_the_command_carries_it_before_the_wrapper(self):
        self.monitoring(True)
        with mock.patch("cmuxlib.WRAPPER", "/w"):
            cmd = cmuxlib.claude_command(["--name", "a b"], 60, title="a b")
        self.assertTrue(cmd.startswith("env CLAUDE_AUTOCOMPACT_PCT_OVERRIDE=60 CLAUDE_CODE_ENABLE_TELEMETRY=1 "), cmd)
        self.assertIn(" OTEL_RESOURCE_ATTRIBUTES=manager.workspace=a%20b /w --name 'a b'", cmd)
        self.assertNotIn("TELEMETRY", cmuxlib.claude_command(["--name", "a"], 60))  # no title, no env

    def test_a_broken_monitoring_section_means_off(self):
        with open(cmuxlib.CONFIG, "w") as f:
            json.dump({"monitoring": "yes"}, f)
        self.assertEqual(cmuxlib.telemetry_env("x"), {})


if __name__ == "__main__":
    unittest.main()
