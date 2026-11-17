"""Tests for the roll call: joining claude agents, ps, cmux and claim files into one row
per session, without reading any screen. Every source is mocked."""
import datetime
import io
import json
import os
import shutil
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

import fixtures
import rollcall

NOW = datetime.datetime(2026, 10, 23, 12, 0, tzinfo=datetime.timezone.utc)

WS_A, WS_B, WS_EMPTY = "aaaa-uuid", "bbbb-uuid", "eeee-uuid"
NAMES = {fixtures.SELF: ("workspace:1", "Manager"), WS_A: ("workspace:2", "Fix DNS webapp#12"),
         WS_B: ("workspace:3", "Write docs"), WS_EMPTY: ("workspace:4", "Scratch")}
AGENTS = [
    {"kind": "interactive", "pid": 101, "sessionId": "s-self", "name": "Manager", "status": "busy"},
    {"kind": "interactive", "pid": 102, "sessionId": "s-a", "name": "dns", "status": "waiting",
     "waitingFor": "permission"},
    {"kind": "interactive", "pid": 103, "sessionId": "s-b", "name": "docs", "status": "idle"},
    {"kind": "background", "pid": 104, "sessionId": "s-bg", "name": "Board poster", "state": "working"},
]
PS = "\n".join([
    f"101 claude --model claude-opus-5-5 CMUX_WORKSPACE_ID={fixtures.SELF} CMUX_SURFACE_ID=sf-self "
    "--settings /home/x/.cmuxterm/claude-settings/a.json",
    f"102 claude --model=claude-opus-5-5 --effort xhigh CMUX_WORKSPACE_ID={WS_A} CMUX_SURFACE_ID=sf-a "
    "--settings /home/x/.cmuxterm/claude-settings/a.json",
    f"103 claude CMUX_WORKSPACE_ID={WS_B} CMUX_SURFACE_ID=sf-b",
])
RINGS = [
    {"id": "n1", "workspace": WS_A, "surface": "sf-a", "unread": True, "subtitle": "Permission",
     "body": "Run terraform apply?", "time": "2026-10-23T11:53:00Z"},
    {"id": "n0", "workspace": WS_A, "surface": "sf-a", "unread": True, "subtitle": "Old",
     "body": "older ring", "time": "2026-10-23T11:00:00Z"},
    {"id": "n2", "workspace": WS_B, "surface": "sf-b", "unread": False, "subtitle": "Done",
     "body": "read already", "time": "2026-10-23T11:59:00Z"},
]


def fake_run(agents=AGENTS, ps=PS):
    def run(*cmd, **kw):
        if cmd[1:] == ("agents", "--json"):
            return None if agents is None else json.dumps(agents)
        if cmd[0] == "ps":
            return ps
        raise AssertionError(f"unexpected command {cmd}")
    return run


class Sources(fixtures.TestCase):
    def setUp(self):
        patches = [mock.patch("rollcall.NOW", NOW), mock.patch("rollcall.run", side_effect=fake_run()),
                   mock.patch("rollcall.workspaces", return_value=dict(NAMES)),
                   mock.patch("rollcall.notifications", return_value=list(RINGS))]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        os.makedirs(rollcall.CLAIMS_DIR, exist_ok=True)
        self.addCleanup(shutil.rmtree, rollcall.CLAIMS_DIR, True)

    def rows(self, **kw):
        return {r["ref"] if r["ref"] != "background" else "bg:" + r["title"]: r
                for r in rollcall.collect(events=False, **kw)["sessions"]}

    def test_one_row_per_session_tied_to_its_workspace(self):
        rows = self.rows()
        a = rows["workspace:2"]
        self.assertEqual((a["title"], a["status"], a["waitingFor"], a["session"]),
                         ("Fix DNS webapp#12", "waiting", "permission", "s-a"))
        self.assertEqual((a["model"], a["effort"], a["hooks"]), ("claude-opus-5-5", "xhigh", True))
        self.assertEqual(a["workspace_id"], WS_A)  # the roll call renames by uuid

    def test_the_managers_own_workspace_is_left_out(self):
        self.assertNotIn("workspace:1", self.rows())

    def test_a_workspace_without_claude_is_listed_as_no_claude(self):
        self.assertEqual(self.rows()["workspace:4"]["status"], "no claude")

    def test_background_sessions_are_listed(self):
        self.assertEqual(self.rows()["bg:Board poster"]["status"], "working")

    def test_newest_unread_ring_gives_wait_time_and_ask(self):
        a = self.rows()["workspace:2"]
        self.assertEqual((a["waitingMin"], a["ask"]), (7, "Permission | Run terraform apply?"))
        self.assertIsNone(self.rows()["workspace:3"]["waitingMin"])  # its ring was read

    def test_launch_without_model_or_wrapper(self):
        b = self.rows()["workspace:3"]
        self.assertEqual((b["model"], b["effort"], b["hooks"]), ("default", "", False))

    def test_claims_attach_by_session_id(self):
        for i, ref in enumerate(("webapp#12", "webapp&5")):
            with open(os.path.join(rollcall.CLAIMS_DIR, f"c{i}.json"), "w") as f:
                json.dump({"session_id": "s-a", "ref": ref, "pid": 102}, f)
        with open(os.path.join(rollcall.CLAIMS_DIR, "broken.json"), "w") as f:
            f.write("{")
        rows = self.rows()
        self.assertEqual(rows["workspace:2"]["claim"], "webapp#12, webapp&5")
        self.assertIsNone(rows["workspace:3"]["claim"])

    def test_no_claims_folder_is_fine(self):
        shutil.rmtree(rollcall.CLAIMS_DIR)
        self.assertIsNone(self.rows()["workspace:2"]["claim"])

    def test_claude_agents_down_is_named_and_marks_nothing_dead(self):
        with mock.patch("rollcall.run", side_effect=fake_run(agents=None)):
            data = rollcall.collect(events=False)
        self.assertIn("claude agents --json", data["failed"])
        self.assertFalse([r for r in data["sessions"] if r["status"] == "no claude"])

    def test_ps_down_marks_nothing_dead(self):
        with mock.patch("rollcall.run", side_effect=fake_run(ps=None)):
            data = rollcall.collect(events=False)
        self.assertIn("ps", data["failed"])
        self.assertFalse([r for r in data["sessions"] if r["status"] == "no claude"])

    def test_cmux_down_marks_nothing_dead(self):
        with mock.patch("rollcall.workspaces", return_value=None):
            data = rollcall.collect(events=False)
        self.assertIn("cmux workspace list", data["failed"])
        self.assertEqual({r["status"] for r in data["sessions"]} & {"no claude"}, set())
        self.assertIn("outside cmux", {r["ref"] for r in data["sessions"]})

    def test_failures_do_not_leak_into_the_next_collect(self):
        with mock.patch("rollcall.run", side_effect=fake_run(agents=None)):
            rollcall.collect(events=False)
        self.assertEqual(rollcall.collect(events=False)["failed"], [])

    def test_session_in_finds_the_session_in_a_workspace(self):
        self.assertEqual(rollcall.session_in([WS_B]), "s-b")
        self.assertIsNone(rollcall.session_in(["nowhere"]))

    def test_text_output_flags_sessions_without_hooks(self):
        out = io.StringIO()
        with redirect_stdout(out), mock.patch("rollcall.sys.argv", ["rollcall.py"]), \
                mock.patch("rollcall.last_activity", return_value=({"sf-a": 3}, 60)):
            rollcall.main()
        text = out.getvalue()
        self.assertIn("event buffer covers the last 60 min", text)
        self.assertIn("workspace:2 | Fix DNS webapp#12 | waiting (permission) | waiting 7m: Permission | "
                      "Run terraform apply? | last event 3m ago | model claude-opus-5-5 xhigh | no claim", text)
        self.assertIn("no hooks (started without the cmux wrapper), read the screen", text)
        self.assertIn("workspace:4 | Scratch | no claude | no claim", text)


class LastActivity(fixtures.TestCase):
    def test_minutes_since_the_last_event_skipping_hook_runs(self):
        snap = json.dumps({"resume": {"oldest_seq": 5}}) + "\n"
        events = "\n".join(json.dumps(e) for e in [
            {"occurred_at": "2026-10-23T11:00:00Z", "surface_id": "sf-a", "workspace_id": WS_A, "payload": {}},
            {"occurred_at": "2026-10-23T11:50:00Z", "surface_id": "sf-a", "workspace_id": WS_A,
             "payload": {"cwd": "/private/var/folders/x/T"}},
            {"occurred_at": "2026-10-23T11:30:00Z", "surface_id": "sf-b", "workspace_id": WS_B, "payload": {}},
        ])
        with mock.patch("rollcall.NOW", NOW), mock.patch("rollcall.cmux", side_effect=[snap, events]):
            seen, span = rollcall.last_activity()
        self.assertEqual((seen["sf-a"], seen[WS_A], seen["sf-b"], span), (60, 60, 30, 60))

    def test_unreadable_snapshot_is_a_failed_source(self):
        del rollcall.failed[:]
        with mock.patch("rollcall.cmux", return_value=None):
            self.assertEqual(rollcall.last_activity(), ({}, None))
        self.assertEqual(rollcall.failed, ["cmux events"])


class Helpers(fixtures.TestCase):
    def test_minutes_since(self):
        with mock.patch("rollcall.NOW", NOW):
            self.assertEqual(rollcall.minutes_since("2026-10-23T11:45:30Z"), 14)
            self.assertEqual(rollcall.minutes_since("2026-10-23T13:00:00Z"), 0)  # a clock ahead
            self.assertIsNone(rollcall.minutes_since("yesterday"))
            self.assertIsNone(rollcall.minutes_since(None))

    def test_find_claude_prefers_the_override_then_skips_the_cmux_shim(self):
        tmp = tempfile.mkdtemp(dir=fixtures.ROOT)
        shim, real = os.path.join(tmp, ".cmuxterm", "bin"), os.path.join(tmp, "real")
        for d in (shim, real):
            os.makedirs(d)
            path = os.path.join(d, "claude")
            with open(path, "w") as f:
                f.write("#!/bin/sh\n")
            os.chmod(path, 0o755)
        with mock.patch.dict(os.environ, {"PATH": shim + os.pathsep + real}):
            del os.environ["MANAGER_CLAUDE_BIN"]  # patch.dict puts it back
            self.assertEqual(rollcall.find_claude(), os.path.join(real, "claude"))
        with mock.patch.dict(os.environ, {"MANAGER_CLAUDE_BIN": "/opt/claude"}):
            self.assertEqual(rollcall.find_claude(), "/opt/claude")

    def test_a_gone_pid_is_not_claude(self):
        with mock.patch("rollcall.os.kill", side_effect=ProcessLookupError), \
                mock.patch("rollcall.run", side_effect=AssertionError("no ps for a gone pid")):
            self.assertFalse(rollcall.pid_is_claude(4242))

    def test_a_live_pid_that_is_not_claude(self):
        with mock.patch("rollcall.run", return_value="python3\n"):
            self.assertFalse(rollcall.pid_is_claude(os.getpid()))
        with mock.patch("rollcall.run", return_value=None):  # ps failed: never call a claim dead
            self.assertTrue(rollcall.pid_is_claude(os.getpid()))


if __name__ == "__main__":
    unittest.main()
