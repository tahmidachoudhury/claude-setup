"""Tests for the doorman's local half: is a manager up, the manager's launch command and
model pick, and starting background sessions. No process is ever started."""
import datetime
import io
import json
import os
import subprocess
import sys
import time
import unittest
from unittest import mock

import fixtures
from fixtures import stamp, write_transcript
import cmuxlib
import doorman

URL = "https://claude.ai/artifact/board-1"
HERE = os.path.dirname(os.path.abspath(__file__))


def clean(path):
    if os.path.exists(path):
        os.remove(path)


class Fresh(fixtures.TestCase):
    def test_under_twenty_minutes_is_fresh(self):
        now = datetime.datetime.now(datetime.timezone.utc)
        self.assertEqual(doorman.fresh(stamp(now - datetime.timedelta(minutes=19))), "fresh")
        self.assertEqual(doorman.fresh(stamp(now - datetime.timedelta(minutes=21))), "stale")
        self.assertEqual(doorman.fresh(stamp(now + datetime.timedelta(minutes=5))), "stale")
        self.assertEqual(doorman.fresh("not a time"), "stale")


class ModelPick(fixtures.TestCase):
    def tearDown(self):
        clean(doorman.MANAGER_MODEL)

    def test_default_without_a_pick(self):
        self.assertEqual(doorman.flags(), ["--model", "claude-opus-5-5"])

    def test_the_saved_pick(self):
        doorman.save_pick("claude-fable-5-1", "high")
        self.assertEqual(doorman.flags(), ["--model", "claude-fable-5-1", "--effort", "high"])

    def test_a_press_overrides_the_saved_pick(self):
        doorman.save_pick("claude-fable-5-1", "high")
        self.assertEqual(doorman.flags("claude-opus-5-5", "max"), ["--model", "claude-opus-5-5", "--effort", "max"])
        self.assertEqual(doorman.flags("claude-opus-5-5", "turbo"), ["--model", "claude-opus-5-5"])

    def test_a_model_the_board_does_not_offer_is_ignored(self):
        doorman.save_pick("gpt-9", "high")
        self.assertFalse(os.path.exists(doorman.MANAGER_MODEL))
        self.assertEqual(doorman.flags("gpt-9", "high"), ["--model", "claude-opus-5-5"])

    def test_an_unchanged_pick_is_not_rewritten(self):
        doorman.save_pick("claude-opus-5-5", "high", at="2026-10-23T10:00:00Z")
        doorman.save_pick("claude-opus-5-5", "high", at="2026-10-23T11:00:00Z")
        with open(doorman.MANAGER_MODEL) as f:
            self.assertEqual(json.load(f)["at"], "2026-10-23T10:00:00Z")

    def test_a_broken_pick_file_means_the_default(self):
        with open(doorman.MANAGER_MODEL, "w") as f:
            f.write("{")
        self.assertEqual(doorman.flags(), ["--model", "claude-opus-5-5"])


class State(fixtures.TestCase):
    WS = {"m-uuid": ("workspace:1", "Manager"), "o-uuid": ("workspace:2", "Other")}

    def state(self, ws, peers, procs=None):
        with mock.patch("doorman.workspaces", return_value=ws), mock.patch("doorman.agents", return_value=peers), \
                mock.patch("doorman.process_info", return_value=procs or {}):
            return doorman.state()

    def test_unknown_when_a_source_is_down(self):
        self.assertEqual(self.state(None, []), "unknown")
        self.assertEqual(self.state(self.WS, None), "unknown")

    def test_up_when_a_session_is_named_manager(self):
        self.assertEqual(self.state({}, [{"kind": "interactive", "pid": 1, "name": "Manager"}]), "up")

    def test_up_when_a_session_runs_in_the_manager_workspace(self):
        peers = [{"kind": "interactive", "pid": 7, "name": "x"}]
        self.assertEqual(self.state(self.WS, peers, {7: ("m-uuid", None, "default", True, "")}), "up")
        self.assertEqual(self.state(self.WS, peers, {7: ("o-uuid", None, "default", True, "")}), "down")
        self.assertEqual(self.state(self.WS, peers, {}), "unknown")  # ps failed

    def test_down_with_no_manager_workspace_or_no_sessions(self):
        self.assertEqual(self.state({"o-uuid": ("workspace:2", "Other")}, [{"kind": "interactive", "pid": 7}]), "down")
        self.assertEqual(self.state(self.WS, [{"kind": "background", "pid": 7, "name": "Manager"}]), "down")


class Launch(fixtures.TestCase):
    def setUp(self):
        prompt = f"Manager Board: {URL} . Run the manager skill (/manager)."
        for p in (mock.patch("doorman.BOARD", URL), mock.patch("doorman.START_PROMPT", prompt),
                  mock.patch("cmuxlib.WRAPPER", "/Apps/cmux wrapper"),
                  mock.patch("doorman.cmuxlib.cmux", side_effect=AssertionError("no cmux in tests"))):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(clean, doorman.LOCK)
        self.addCleanup(clean, doorman.MANAGER_MODEL)
        self.addCleanup(clean, doorman.LAUNCHED)

    def dry(self, *args, env=None):
        with mock.patch("sys.stdout", new_callable=io.StringIO) as out, \
                mock.patch.dict(os.environ, env or {}):
            rc = doorman.launch(True, *args)
        return rc, out.getvalue().strip()

    def test_dry_run_prints_the_launch_command(self):
        rc, cmd = self.dry()
        self.assertEqual(rc, 0)
        self.assertEqual(cmd, "env CLAUDE_AUTOCOMPACT_PCT_OVERRIDE=40 '/Apps/cmux wrapper' --permission-mode auto "
                              "--model claude-opus-5-5 "
                              f"--name Manager 'Manager Board: {URL} . Run the manager skill (/manager).'")

    def test_with_monitoring_on_the_manager_reports_as_manager(self):
        with open(cmuxlib.CONFIG, "w") as f:
            json.dump({"monitoring": {"enabled": True}}, f)
        self.addCleanup(clean, cmuxlib.CONFIG)
        _, cmd = self.dry()
        self.assertIn("OTEL_RESOURCE_ATTRIBUTES=manager.workspace=Manager '/Apps/cmux wrapper' ", cmd)

    def test_a_mode_in_manager_claude_flags_wins(self):
        _, cmd = self.dry(env={"MANAGER_CLAUDE_FLAGS": "--permission-mode manual"})
        self.assertEqual(cmd.count("--permission-mode"), 1)
        self.assertIn("wrapper' --permission-mode manual --model", cmd)

    def test_flags_carry_the_launch_mode(self):
        with mock.patch.dict(os.environ, {"MANAGER_CLAUDE_FLAGS": "--add-dir /x"}):
            self.assertEqual(doorman.mode_flags(), ["--permission-mode", "auto"])
        with mock.patch.dict(os.environ, {"MANAGER_CLAUDE_FLAGS": "--permission-mode acceptEdits"}):
            self.assertEqual(doorman.mode_flags(), [])

    def test_extra_flags_and_the_press_model(self):
        _, cmd = self.dry("claude-fable-5-1", "xhigh", env={"MANAGER_CLAUDE_FLAGS": "--permission-mode acceptEdits"})
        self.assertIn("wrapper' --permission-mode acceptEdits --model claude-fable-5-1 --effort xhigh --name Manager",
                      cmd)

    def test_no_board_no_launch(self):
        with mock.patch("doorman.BOARD", None), mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(doorman.launch(), 1)
        self.assertTrue(out.getvalue().startswith("FAILED no board"))

    def test_no_second_manager(self):
        with mock.patch("doorman.state", return_value="up"), \
                mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(doorman.launch(), 0)
        self.assertEqual(out.getvalue().strip(), "ALREADY UP")

    def test_unknown_state_does_not_launch(self):
        with mock.patch("doorman.state", return_value="unknown"), \
                mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(doorman.launch(), 1)
        self.assertTrue(out.getvalue().startswith("FAILED"))

    def test_a_launch_in_progress_blocks_a_second(self):
        os.makedirs(os.path.dirname(doorman.LOCK), exist_ok=True)
        open(doorman.LOCK, "w").close()
        with mock.patch("doorman.state", return_value="down"), \
                mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(doorman.launch(), 0)
        self.assertEqual(out.getvalue().strip(), "ALREADY STARTING")

    def test_launch_opens_a_workspace_and_records_it(self):
        states = iter(["down", "down", "up"])
        with mock.patch("doorman.state", side_effect=lambda: next(states)), \
                mock.patch("doorman.cmuxlib.cmux", return_value="OK workspace:9\n") as cmux, \
                mock.patch("doorman.time.sleep"), \
                mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(doorman.launch(), 0)
        self.assertEqual(out.getvalue().strip(), "LAUNCHED workspace:9")
        self.assertEqual(cmux.call_args.args[:3], ("new-workspace", "--name", "Manager"))
        with open(doorman.LAUNCHED) as f:
            self.assertEqual(f.read(), "workspace:9")
        self.assertFalse(os.path.exists(doorman.LOCK))


class Background(fixtures.TestCase):
    def test_start_background_fills_the_board_url_and_runs_haiku_unattended(self):
        prompt = os.path.join(fixtures.ROOT, "prompt.md")
        with open(prompt, "w") as f:
            f.write("Watch <board url> for presses.")
        saved = dict(cmuxlib.ENV)
        try:
            with mock.patch("doorman.BOARD", URL), mock.patch("doorman.os.chdir"), \
                    mock.patch("doorman.run", return_value="") as run, \
                    mock.patch("sys.stdout", new_callable=io.StringIO) as out:
                self.assertEqual(doorman.start_background("Board doorman", prompt), 0)
            self.assertEqual(cmuxlib.ENV["CLAUDE_AUTOCOMPACT_PCT_OVERRIDE"], "15")
        finally:
            cmuxlib.ENV.clear()
            cmuxlib.ENV.update(saved)
        cmd = run.call_args.args
        self.assertEqual(cmd[1:7], ("--bg", "--model", "claude-haiku-5-5", "--dangerously-skip-permissions",
                                    "--name", "Board doorman"))
        self.assertEqual(cmd[-1], f"Watch {URL} for presses.")
        self.assertEqual(out.getvalue().strip(), "STARTED")

    def test_with_monitoring_on_a_helper_reports_under_its_name(self):
        prompt = os.path.join(fixtures.ROOT, "prompt.md")
        with open(prompt, "w") as f:
            f.write("x")
        with open(cmuxlib.CONFIG, "w") as f:
            json.dump({"monitoring": {"enabled": True}}, f)
        self.addCleanup(clean, cmuxlib.CONFIG)
        saved = dict(cmuxlib.ENV)
        try:
            with mock.patch("doorman.BOARD", URL), mock.patch("doorman.os.chdir"), \
                    mock.patch("doorman.run", return_value=""), mock.patch("sys.stdout", new_callable=io.StringIO):
                doorman.start_background("Board poster", prompt)
            self.assertEqual(cmuxlib.ENV["OTEL_RESOURCE_ATTRIBUTES"], "manager.workspace=Board%20poster")
        finally:
            cmuxlib.ENV.clear()
            cmuxlib.ENV.update(saved)

    def test_with_monitoring_off_a_helper_drops_the_managers_telemetry(self):
        prompt = os.path.join(fixtures.ROOT, "prompt.md")
        with open(prompt, "w") as f:
            f.write("x")
        saved = dict(cmuxlib.ENV)
        cmuxlib.ENV.update({"CLAUDE_CODE_ENABLE_TELEMETRY": "1", "OTEL_RESOURCE_ATTRIBUTES": "manager.workspace=Manager"})
        try:
            with mock.patch("doorman.BOARD", URL), mock.patch("doorman.os.chdir"), \
                    mock.patch("doorman.run", return_value=""), mock.patch("sys.stdout", new_callable=io.StringIO):
                doorman.start_background("Board poster", prompt)
            self.assertFalse([v for v in cmuxlib.ENV if v.startswith("OTEL_") or "TELEMETRY" in v])
        finally:
            cmuxlib.ENV.clear()
            cmuxlib.ENV.update(saved)

    def test_the_doorman_never_inherits_the_managers_workspace(self):
        self.assertNotIn("CMUX_WORKSPACE_ID", cmuxlib.ENV)

    def test_running_keeps_the_newest_of_two_and_stops_the_other(self):
        now = time.time()
        old = write_transcript("bg-old", [])
        os.utime(old, (now - 600, now - 600))
        write_transcript("bg-new", [])
        peers = [{"kind": "background", "name": "Board poster", "pid": 1, "id": "id-old", "sessionId": "bg-old"},
                 {"kind": "background", "name": "Board poster", "pid": 2, "id": "id-new", "sessionId": "bg-new"},
                 {"kind": "background", "name": "Board doorman", "pid": 3, "id": "id-d", "sessionId": "d"}]
        done = subprocess.CompletedProcess([], 0, "", "")
        with mock.patch("doorman.agents", return_value=peers), \
                mock.patch("doorman.subprocess.run", return_value=done) as stop, \
                mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            self.assertEqual(doorman.running("Board poster")["id"], "id-new")
        self.assertEqual(stop.call_args.args[0][1:], ["stop", "id-old"])
        self.assertIn("STOPPED duplicate Board poster id-old", err.getvalue())

    def test_running_says_when_claude_agents_is_down(self):
        with mock.patch("doorman.agents", return_value=None):
            self.assertIs(doorman.running("Board doorman"), False)
        with mock.patch("doorman.agents", return_value=[{"kind": "background", "name": "Board doorman", "pid": 1,
                                                          "state": "blocked"}]):
            self.assertIsNone(doorman.running("Board doorman"))

    def test_running_stops_the_stale_ones_and_never_the_kept_one(self):
        peers = [{"kind": "background", "name": "Board poster", "pid": 1, "id": "id-live", "state": "working"},
                 {"kind": "background", "name": "Board poster", "id": "id-dead", "state": "idle"},
                 {"kind": "background", "name": "Board poster", "pid": 2, "id": "id-hung", "state": "blocked"},
                 {"kind": "background", "name": "Board doorman", "id": "id-d"},
                 {"kind": "interactive", "name": "Board poster", "id": "id-i"}]
        done = subprocess.CompletedProcess([], 0, "", "")
        with mock.patch("doorman.agents", return_value=peers), \
                mock.patch("doorman.subprocess.run", return_value=done) as stop, \
                mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            self.assertEqual(doorman.running("Board poster")["id"], "id-live")
        self.assertEqual([c.args[0][1:] for c in stop.call_args_list], [["stop", "id-dead"], ["stop", "id-hung"]])
        self.assertIn("STOPPED stale Board poster id-dead", err.getvalue())
        self.assertIn("STOPPED stale Board poster id-hung", err.getvalue())

    def test_running_leaves_a_blocked_one_when_none_is_working(self):
        peers = [{"kind": "background", "name": "Board doorman", "id": "id-dead"},
                 {"kind": "background", "name": "Board doorman", "pid": 2, "id": "id-hung", "state": "blocked"}]
        failed = subprocess.CompletedProcess([], 1, "", "no such session")
        with mock.patch("doorman.agents", return_value=peers), \
                mock.patch("doorman.subprocess.run", return_value=failed) as stop, \
                mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            self.assertIsNone(doorman.running("Board doorman"))
        self.assertEqual([c.args[0][1:] for c in stop.call_args_list], [["stop", "id-dead"]])
        self.assertIn("FAILED stop stale Board doorman id-dead: no such session", err.getvalue())

    def test_running_calls_nothing_when_there_is_nothing_to_stop(self):
        peers = [{"kind": "background", "name": "Board poster", "pid": 1, "id": "id-live", "state": "working"}]
        with mock.patch("doorman.agents", return_value=peers), mock.patch("doorman.subprocess.run") as stop:
            self.assertEqual(doorman.running("Board poster")["id"], "id-live")
        stop.assert_not_called()

    def test_used_connector_counts_real_tool_calls_only(self):
        now = datetime.datetime.now(datetime.timezone.utc)
        since = (now - datetime.timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S")
        call = {"type": "assistant", "timestamp": stamp(now), "message": {"content": [
            {"type": "tool_use", "id": "t", "name": "mcp__claude_ai_Gitlab_com__get_user", "input": {}}]}}
        mention = {"type": "user", "timestamp": stamp(now), "message": {"content": [
            {"type": "text", "text": "tools: mcp__claude_ai_Gitlab_com__get_user"}], "note": "tool_use"}}
        self.assertTrue(doorman.used_connector(write_transcript("c-yes", [mention, call]), since))
        self.assertFalse(doorman.used_connector(write_transcript("c-no", [mention]), since))


class PromptCommand(fixtures.TestCase):
    """`doorman.py prompt` is what the shell function starts the manager with."""

    def prompt(self, url):
        url_file = os.path.join(fixtures.STATE, "board-url")
        try:
            if url:
                with open(url_file, "w") as f:
                    f.write(url + "\n")
            return subprocess.run([sys.executable, os.path.join(HERE, "doorman.py"), "prompt"], capture_output=True,
                                  text=True, timeout=30, stdin=subprocess.DEVNULL)
        finally:
            clean(url_file)

    def test_first_prompt_carries_the_board_link_in_plain_text(self):
        r = self.prompt(URL)
        self.assertEqual((r.returncode, r.stdout.strip()),
                         (0, f"Manager Board: {URL} . Run the manager skill (/manager)."))

    def test_without_a_board_the_prompt_fails(self):
        r = self.prompt(None)
        self.assertEqual(r.returncode, 1)
        self.assertEqual(r.stdout, "")
        self.assertIn("FAILED no board", r.stderr)


class EnvCommand(fixtures.TestCase):
    """`doorman.py env` is what the shell function puts in front of claude."""

    def env(self):
        return subprocess.run([sys.executable, os.path.join(HERE, "doorman.py"), "env"], capture_output=True,
                              text=True, timeout=30, stdin=subprocess.DEVNULL).stdout.strip()

    def test_empty_while_monitoring_is_off(self):
        self.assertEqual(self.env(), "")

    def test_shell_words_while_it_is_on(self):
        with open(cmuxlib.CONFIG, "w") as f:
            json.dump({"monitoring": {"enabled": True}}, f)
        self.addCleanup(clean, cmuxlib.CONFIG)
        words = self.env().split(" ")
        self.assertIn("CLAUDE_CODE_ENABLE_TELEMETRY=1", words)
        self.assertIn("OTEL_RESOURCE_ATTRIBUTES=manager.workspace=Manager", words)
        self.assertTrue(all("=" in w for w in words), words)


if __name__ == "__main__":
    unittest.main()
