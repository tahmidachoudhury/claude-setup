"""Tests for the event watch: which cmux events become a line for the manager, and that a
broken stall check or a dead event stream is said, not swallowed. cmux is mocked."""
import io
import json
import os
import subprocess
import unittest
from contextlib import redirect_stdout
from unittest import mock

import fixtures
import watch

WS_A, WS_B = "aaaa-uuid", "bbbb-uuid"
TITLES = {WS_A: ("workspace:2", "Fix DNS"), WS_B: ("workspace:3", "Docs")}
ROWS = [{"id": "N-1", "workspace": WS_A, "surface": "sf", "unread": True, "subtitle": "Permission",
         "body": "Run terraform apply?", "time": "2026-10-23T10:00:00Z"}]


class FakeEvents:
    def __init__(self, lines, rc=1):
        self.stdout = iter(lines)
        self.rc = rc
        self.terminated = False

    def terminate(self):
        self.terminated = True

    def wait(self):
        return self.rc


def event(name, ws, **payload):
    return json.dumps({"name": name, "workspace_id": ws, "id": "ev-" + name, "payload": payload}) + "\n"


class Stream(fixtures.TestCase):
    def run_watch(self, lines, argv=("watch.py", "--tick", "0")):
        self.proc = FakeEvents(lines)
        out = io.StringIO()
        with mock.patch("watch.subprocess.Popen", return_value=self.proc) as popen, \
                mock.patch("watch.workspaces", return_value=dict(TITLES)), \
                mock.patch("watch.notifications", return_value=list(ROWS)), \
                mock.patch("watch.board_url", return_value=None), \
                mock.patch("watch.signal.signal"), \
                mock.patch("watch.CURSOR", os.path.join(fixtures.ROOT, "watch-test.seq")), \
                mock.patch("watch.titles", {}), \
                mock.patch("sys.argv", list(argv)), redirect_stdout(out), \
                self.assertRaises(SystemExit) as end:
            watch.main()
        self.popen = popen
        return end.exception.code, out.getvalue().splitlines()

    def test_events_become_lines_once_each(self):
        code, lines = self.run_watch([
            event("notification.created", WS_A, notification_id="n-1"),  # cmux lists it as N-1
            event("notification.created", WS_A, notification_id="n-1"),  # the same ring replayed
            event("notification.created", WS_A, notification_id="N-gone"),  # answered before it was read
            event("notification.created", fixtures.SELF, notification_id="N-1"),  # the manager's own
            event("agent.hook.SessionEnd", WS_B, cwd="/private/var/folders/x/T", _ppid=1),  # a hook's short run
            "not json\n",
            event("agent.hook.SessionEnd", WS_B, cwd="/home/me/repo", _ppid=2),
            event("workspace.closed", WS_B),
        ])
        self.assertEqual(lines, ["waiting workspace:2 Fix DNS | Permission | Run terraform apply?",
                                 "ended workspace:3 Docs",
                                 "closed workspace:3 Docs",
                                 "watch died: cmux events exited rc=1, re-arm the watch"])
        self.assertEqual(code, 1)
        self.assertTrue(self.proc.terminated)

    def test_the_stream_asks_cmux_for_the_three_events_with_a_cursor(self):
        self.run_watch([])
        cmd = self.popen.call_args.args[0]
        self.assertEqual(cmd[:2], ["cmux", "events"])
        self.assertEqual([cmd[i + 1] for i, a in enumerate(cmd) if a == "--name"],
                         ["notification.created", "agent.hook.SessionEnd", "workspace.closed"])
        self.assertIn("--cursor-file", cmd)

    def test_fresh_drops_the_cursor(self):
        cursor = os.path.join(fixtures.ROOT, "watch-test.seq")
        with open(cursor, "w") as f:
            f.write("42")
        self.run_watch([], argv=("watch.py", "--fresh", "--tick", "0"))
        self.assertFalse(os.path.exists(cursor))

    def test_outside_cmux_the_watch_dies_at_once(self):
        out = io.StringIO()
        with mock.patch("watch.SELF", ""), mock.patch("sys.argv", ["watch.py"]), redirect_stdout(out), \
                self.assertRaises(SystemExit) as end:
            watch.main()
        self.assertEqual(end.exception.code, 2)
        self.assertIn("CMUX_WORKSPACE_ID is unset", out.getvalue())

    def test_a_bad_tick_dies_with_a_reason(self):
        code, lines = self.run_watch([], argv=("watch.py", "--tick", "soon"))
        self.assertEqual((code, lines), (2, ["watch died: --tick takes a number of seconds"]))


class NotificationText(fixtures.TestCase):
    def test_found_gone_or_unreadable(self):
        with mock.patch("watch.notifications", return_value=list(ROWS)):
            self.assertEqual(watch.notification_text("n-1"), "Permission | Run terraform apply?")
            self.assertIsNone(watch.notification_text("N-2"))
            self.assertEqual(watch.notification_text(""), "")
        with mock.patch("watch.notifications", return_value=None):
            self.assertEqual(watch.notification_text("N-1"), "")


class StallPass(fixtures.TestCase):
    def stall(self, result, last=None):
        out = io.StringIO()
        with mock.patch("watch.subprocess.run", **result), redirect_stdout(out):
            err = watch.stall_pass(last)
        return err, out.getvalue().splitlines()

    def test_only_stall_lines_are_passed_on(self):
        res = subprocess.CompletedProcess([], 0, "stall fixed workspace:2 Fix | carry-on\nnoise\n", "")
        self.assertEqual(self.stall({"return_value": res}), (None, ["stall fixed workspace:2 Fix | carry-on"]))

    def test_a_failure_is_said_once_until_it_changes(self):
        res = subprocess.CompletedProcess([], 1, "", "Traceback\nKeyError: 'x'\n")
        err, lines = self.stall({"return_value": res})
        self.assertEqual(len(lines), 1)
        self.assertIn("stall check failed", lines[0])
        self.assertIn("KeyError", lines[0])
        self.assertEqual(self.stall({"return_value": res}, err), (err, []))

    def test_a_hang_does_not_end_the_watch(self):
        err, lines = self.stall({"side_effect": subprocess.TimeoutExpired("stalls.py", 60)})
        self.assertIn("TimeoutExpired", err)
        self.assertEqual(len(lines), 1)


class WakeStart(fixtures.TestCase):
    def setUp(self):
        self.log = os.path.join(fixtures.ROOT, "wake-test.log")
        with open(self.log, "w") as f:
            f.write("2026-10-23T09:00:00Z # session old\n"
                    "2026-10-23T09:01:00Z chat c1 | old line\n"
                    "2026-10-23T10:00:00Z # session s-me\n"
                    "2026-10-23T10:00:05Z chat c2 | new line\n")
        self.addCleanup(os.remove, self.log)

    def start(self, session):
        with mock.patch("watch.WAKE_LOG", self.log), mock.patch("watch.session_in", return_value=session):
            return watch.wake_start()

    def test_a_fresh_watch_starts_at_its_own_session_line(self):
        with open(self.log, "rb") as f:
            data = f.read()
        self.assertEqual(self.start("s-me"), data.index(b"2026-10-23T10:00:00Z # session s-me"))

    def test_without_its_session_line_it_starts_at_the_end(self):
        self.assertEqual(self.start("s-other"), os.path.getsize(self.log))
        self.assertEqual(self.start(None), os.path.getsize(self.log))

    def test_no_log_yet(self):
        with mock.patch("watch.WAKE_LOG", self.log + ".missing"), mock.patch("watch.session_in", return_value="s"):
            self.assertEqual(watch.wake_start(), 0)


class QuestionsBackstop(fixtures.TestCase):
    """The backstop says an open ask the poster has not posted, looked up by its live key."""
    def run_twice(self, carded, ask=("question", "tu-2", {"questions": [{"question": "Apply?"}]}, None, None)):
        waits = iter([None, None, SystemExit])

        class Event:
            def wait(self, seconds):
                nxt = next(waits)
                if nxt:
                    raise nxt
        with mock.patch("watch.threading.Event", Event), \
                mock.patch("watch.subprocess.run", return_value=subprocess.CompletedProcess([], 0, '{"sessions": []}', "")), \
                mock.patch("watch.open_asks", return_value=[("workspace:2", {"title": "Fix DNS"}, ask)]), \
                mock.patch("watch.load_carded", return_value=carded), \
                mock.patch("watch.time.time", side_effect=[0, 200]), mock.patch("watch.say") as say:
            with self.assertRaises(SystemExit):
                watch.questions(1)
        return [c.args[0] for c in say.call_args_list]

    def test_a_posted_re_card_is_on_the_board(self):
        self.assertEqual(self.run_twice({"tu-2": {"posted": True, "closed_at": "x"}, "tu-2#1": {"posted": True}}), [])

    def test_a_withdrawn_card_is_not_on_the_board(self):
        said = self.run_twice({"tu-2": {"posted": True, "cards": ["2-q1"], "withdraw_sent": "x"}})
        self.assertEqual(said, ["question workspace:2 Fix DNS | Apply?"])

    def test_an_unposted_re_card_is_said(self):
        said = self.run_twice({"tu-2": {"posted": True, "closed_at": "x"}, "tu-2#1": {"posted": False}})
        self.assertEqual(said, ["question workspace:2 Fix DNS | Apply?"])

    def test_a_permission_prompt_off_the_board_names_its_command(self):
        prompt = {"header": "Bash command", "what": ["List files", "ls"], "question": "Do you want to proceed?",
                  "options": ["Yes", "No"], "excerpt": ""}
        said = self.run_twice({}, ("permission", "perm-1", prompt, None, None))
        self.assertEqual(said, ["question workspace:2 Fix DNS | permission: Bash command / List files / ls"])
        prompt["what"] = ["curl -H 'Authorization: Bearer glpat-" + "d" * 20 + "' https://x"]
        said = self.run_twice({}, ("permission", "perm-2", prompt, None, None))
        self.assertNotIn("glpat-", said[0])


if __name__ == "__main__":
    unittest.main()
