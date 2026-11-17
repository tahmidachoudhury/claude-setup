"""Tests for launch.py: the child's command is built from the wrapper and chosen flags, with
config.json's launch permission mode, and never copies the manager's argv."""
import base64
import io
import json
import os
import unittest
from unittest import mock

import fixtures
import cmuxlib
import launch

ARGV = "\0".join(["/home/x/.local/bin/claude", "--resume", "abc", "--model", "claude-fable-5-1",
                  "--name", "Manager", "Manager Board: https://claude.ai/artifact/x . Run the manager skill (/manager)."])


class Launch(fixtures.TestCase):
    def setUp(self):
        for p in (mock.patch("cmuxlib.WRAPPER", "/Apps/cmux wrapper"),
                  mock.patch.dict(os.environ, {"CMUX_AGENT_LAUNCH_ARGV_B64": base64.b64encode(ARGV.encode()).decode()})):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(lambda: os.path.exists(cmuxlib.CONFIG) and os.remove(cmuxlib.CONFIG))

    def mode(self, value):
        with open(cmuxlib.CONFIG, "w") as f:
            json.dump({"launch": {"permission_mode": value}}, f)

    def run_main(self, *args):
        with mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            rc = launch.main(list(args))
        return rc, out.getvalue().strip()

    def test_the_command_is_the_wrapper_and_the_chosen_flags_only(self):
        rc, cmd = self.run_main("--title", "Fix DNS", "--model", "claude-opus-5-5", "--effort", "high", "--dry-run")
        self.assertEqual(rc, 0)
        self.assertEqual(cmd, "env CLAUDE_AUTOCOMPACT_PCT_OVERRIDE=60 '/Apps/cmux wrapper' --permission-mode auto "
                              "--model claude-opus-5-5 --effort high --name 'Fix DNS'")
        for leak in ("Manager Board", "/manager", "--resume", "fable"):
            self.assertNotIn(leak, cmd)  # nothing from the manager's own argv

    def test_the_permission_mode_comes_from_config(self):
        self.mode("acceptEdits")
        self.assertIn("--permission-mode acceptEdits ", launch.command("t", "m", "high", 60))
        self.mode("plan")  # claude takes it, but a child cannot work in it
        self.assertIn("--permission-mode auto ", launch.command("t", "m", "high", 60))

    def test_with_monitoring_on_the_dry_run_carries_the_telemetry_env(self):
        with open(cmuxlib.CONFIG, "w") as f:
            json.dump({"monitoring": {"enabled": True}}, f)
        rc, cmd = self.run_main("--title", "Fix DNS", "--model", "m", "--effort", "high", "--dry-run")
        self.assertEqual(rc, 0)
        self.assertIn("CLAUDE_CODE_ENABLE_TELEMETRY=1 ", cmd)
        self.assertIn("OTEL_RESOURCE_ATTRIBUTES=manager.workspace=Fix%20DNS '/Apps/cmux wrapper' ", cmd)

    def test_titles_are_quoted_for_the_shell(self):
        cmd = launch.command("it's $HOME (x)", "m", "high", 40)
        self.assertIn("CLAUDE_AUTOCOMPACT_PCT_OVERRIDE=40", cmd)
        self.assertTrue(cmd.endswith("--name 'it'\"'\"'s $HOME (x)'"), cmd)

    def test_opens_the_workspace_and_prints_its_ref(self):
        with mock.patch("cmuxlib.cmux", return_value="OK workspace:9\n") as cm:
            rc, out = self.run_main("--title", "Docs", "--model", "m", "--effort", "high", "--dir", fixtures.ROOT)
        self.assertEqual((rc, out), (0, "OK workspace:9"))
        args = cm.call_args[0]
        self.assertEqual(args[:5], ("new-workspace", "--name", "Docs", "--cwd", fixtures.ROOT))
        self.assertEqual(args[5:7], ("--command", launch.command("Docs", "m", "high", 60)))
        self.assertEqual(args[7:], ("--focus", "false"))

    def test_a_missing_folder_opens_nothing(self):
        with mock.patch("cmuxlib.cmux") as cm:
            rc, out = self.run_main("--title", "Docs", "--model", "m", "--effort", "high", "--dir", "/no/such/repo")
        self.assertEqual((rc, out), (1, "FAILED no folder /no/such/repo"))
        cm.assert_not_called()

    def test_a_failed_open_says_so(self):
        with mock.patch("cmuxlib.cmux", return_value=None):
            rc, out = self.run_main("--title", "Docs", "--model", "m", "--effort", "high")
        self.assertEqual((rc, out), (1, "FAILED new-workspace said: nothing"))


if __name__ == "__main__":
    unittest.main()
