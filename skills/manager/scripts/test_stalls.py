"""Tests for the stall check: which managed sessions count as stalled, which nudge each
gets, and that a nudge or report goes out once. Transcripts are real files in the
scratch HOME; screens and `cmux agent message` are mocked."""
import io
import json
import os
import shutil
import time
import unittest
from unittest import mock

import fixtures
from fixtures import agent_launch, agent_report, popup, said, stamp, turn_end, typed, write_transcript
import board
import stalls

REF, TITLE = "workspace:2", "Fix DNS"
QUIET_SCREEN = "⏺ Done with the refactor.\n\n─────\n❯ \n─────\n  ? for shortcuts"


class StallCase(fixtures.TestCase):
    def setUp(self):
        self.now = time.time()
        self.state_file = os.path.join(fixtures.ROOT, "stalls-test.json")
        self.screen = QUIET_SCREEN
        self.sent = []
        self.send_ok = True
        patches = [
            mock.patch("stalls.STATE", self.state_file),
            mock.patch("stalls.read_screen", side_effect=lambda ref, lines: self.screen),
            mock.patch("stalls.send_message", side_effect=self.send),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(lambda: os.path.exists(self.state_file) and os.remove(self.state_file))
        self.state = stalls.load()

    def send(self, ref, text):
        self.sent.append((ref, text))
        return self.send_ok

    def ago(self, minutes):
        return self.now - minutes * 60

    def row(self, sid, **kw):
        return {"ref": REF, "title": TITLE, "session": sid, "status": "idle", "claim": "webapp#1",
                "hooks": True, "model": "claude-opus-5-5", **kw}

    def check(self, r, typed_sends=(), at=None):
        return stalls.check_session(REF, TITLE, r, list(typed_sends), self.state, at or self.now, True)


class IdleSessions(StallCase):
    def finished(self, sid, reply, minutes=15):
        write_transcript(sid, [typed("refactor the module", self.ago(minutes + 5)), said(reply, self.ago(minutes)),
                               turn_end(self.ago(minutes))])
        return self.row(sid)

    def test_stopped_on_plain_text_gets_one_carry_on(self):
        r = self.finished("s-stop", "I finished the refactor.")
        self.assertEqual(self.check(r), [f"stall fixed {REF} {TITLE} | carry-on"])
        self.assertEqual(self.sent, [(REF, stalls.NUDGE)])

    def test_a_question_in_plain_text_waits_on_you_and_is_reported_once(self):
        r = self.finished("s-ask", "The plan is clean.\n\n**Shall I apply it to prod?**")
        self.assertEqual(self.check(r), [f"stall plain-ask {REF} {TITLE} | **Shall I apply it to prod?**"])
        self.assertEqual(self.check(r), [])
        self.assertEqual(self.sent, [])

    def test_waiting_on_someone_gets_a_recheck_even_after_no_ask(self):
        r = self.finished("s-wait", "Waiting on Alice's approval of the MR.\n\nNo ask.")
        self.assertEqual(self.check(r), [f"stall fixed {REF} {TITLE} | recheck"])
        self.assertEqual(self.sent, [(REF, stalls.RECHECK)])

    def test_no_ask_and_not_waiting_is_left_alone_until_long_quiet(self):
        r = self.finished("s-fine", "CI is green.\n\nNo ask.")
        self.assertEqual(self.check(r), [])
        r = self.finished("s-long", "CI is green.\n\nNo ask.", minutes=stalls.QUIET_MIN + 1)
        self.assertEqual(self.check(r), [f"stall fixed {REF} {TITLE} | carry-on"])

    def test_inside_the_grace_period_nothing_happens(self):
        r = self.finished("s-grace", "I finished the refactor.", minutes=2)
        self.assertEqual(self.check(r), [])

    def test_unclaimed_or_unhooked_sessions_get_no_nudge(self):
        r = self.finished("s-noclaim", "I finished the refactor.")
        self.assertEqual(self.check({**r, "claim": None}), [])
        self.assertEqual(self.check({**r, "hooks": False}), [])
        self.assertEqual(self.sent, [])

    def test_after_you_interrupted_it_nothing_happens(self):
        write_transcript("s-int", [typed("go", self.ago(20)), said("Starting.", self.ago(19)),
                                   typed("[Request interrupted by user]", self.ago(18))])
        self.assertEqual(self.check(self.row("s-int")), [])

    def test_something_running_in_the_background_is_not_a_stall(self):
        self.screen = "⏺ Bash(sleep 600)\n  ⎿ Running in the background\n\n  esc to interrupt · 2 shells"
        r = self.finished("s-bg", "I finished the refactor.")
        self.assertEqual(self.check(r), [])
        self.assertEqual(self.sent, [])

    def test_an_unreadable_screen_sends_nothing(self):
        self.screen = None
        self.assertEqual(self.check(self.finished("s-noscreen", "I finished the refactor.")), [])

    def test_a_second_nudge_inside_two_hours_is_reported_not_sent(self):
        r = self.finished("s-twice", "I finished the refactor.")
        self.check(r)
        later = self.now + 600
        self.assertEqual(self.check(r, at=later), [f"stall nudged-twice {REF} {TITLE}"])
        self.assertEqual(self.check(r, at=later + 600), [])
        self.assertEqual(len(self.sent), 1)

    def test_progress_after_a_nudge_clears_the_hold(self):
        r = self.finished("s-prog", "I finished the refactor.")
        self.check(r)
        write_transcript("s-prog", [typed("refactor", self.ago(20)), said("I finished the refactor.", self.ago(15)),
                                    turn_end(self.ago(15)), typed("now the tests", self.now + 60),
                                    said("Tests done.", self.now + 120), turn_end(self.now + 120)])
        self.assertEqual(self.check(r, at=self.now + 900), [])
        self.assertIsNone(self.state["nudge"][REF]["held"])

    def test_a_new_session_in_the_workspace_gets_its_own_clock(self):
        self.check(self.finished("s-old", "I finished the refactor."))
        r = self.finished("s-new", "I finished the refactor.")
        self.assertEqual(self.check(r, at=self.now + 600), [f"stall fixed {REF} {TITLE} | carry-on"])

    def test_a_failed_send_is_retried_next_tick(self):
        self.send_ok = False
        r = self.finished("s-fail", "I finished the refactor.")
        with mock.patch("sys.stderr", new_callable=io.StringIO):
            self.assertEqual(self.check(r), [])
        self.assertNotIn(REF, self.state["nudge"])
        self.send_ok = True
        self.assertEqual(self.check(r), [f"stall fixed {REF} {TITLE} | carry-on"])

    def test_the_nudge_is_on_record_before_it_is_sent(self):
        r = self.finished("s-record", "I finished the refactor.")

        def send(ref, text):
            with open(self.state_file) as f:
                self.assertEqual(json.load(f)["nudge"][REF]["session"], "s-record")
            return True
        with mock.patch("stalls.send_message", side_effect=send) as sent:
            self.assertEqual(self.check(r), [f"stall fixed {REF} {TITLE} | carry-on"])
        self.assertEqual(sent.call_count, 1)


class PopupsAndBusy(StallCase):
    def test_a_popup_open_forty_minutes_is_reported_once(self):
        write_transcript("s-pop", [typed("go", self.ago(50)), popup("tu1", [{"question": "Merge?"}], self.ago(41))])
        self.assertEqual(self.check(self.row("s-pop")), [f"stall popup {REF} {TITLE} | waiting 41m"])
        self.assertEqual(self.check(self.row("s-pop")), [])

    def test_a_younger_popup_is_left_alone(self):
        write_transcript("s-pop2", [typed("go", self.ago(50)), popup("tu2", [{"question": "Merge?"}], self.ago(30))])
        self.assertEqual(self.check(self.row("s-pop2")), [])

    def test_busy_and_quiet_with_nothing_long_on_screen_is_hung_once(self):
        write_transcript("s-hung", [typed("go", self.ago(40)), said("Running curl", self.ago(35), end=False)])
        self.screen = "⏺ Bash(curl https://example)\n  ⎿ waiting\n"
        r = self.row("s-hung", status="busy")
        self.assertEqual(self.check(r), [f"stall hung {REF} {TITLE} | ⎿ waiting"])
        self.assertEqual(self.check(r), [])

    def test_busy_and_quiet_on_a_long_step_is_fine(self):
        write_transcript("s-apply", [typed("go", self.ago(40)), said("Applying", self.ago(35), end=False)])
        self.screen = "⏺ Bash(terraform apply)\n  ⎿ applying\n"
        self.assertEqual(self.check(self.row("s-apply", status="busy")), [])

    def test_busy_and_recent_is_fine(self):
        write_transcript("s-busy", [typed("go", self.ago(12)), said("Working", self.ago(10), end=False)])
        self.screen = "⏺ Bash(curl x)\n"
        self.assertEqual(self.check(self.row("s-busy", status="busy")), [])

    def test_busy_state_for_the_board(self):
        r = {"ref": REF, "session": "s"}
        popup_open = ("question", "k", {}, None)
        with mock.patch("stalls.session_state", return_value=(5, [], None)):
            self.assertEqual(stalls.busy_state(r), "working")
        with mock.patch("stalls.session_state", return_value=(None, [], None)):
            self.assertEqual(stalls.busy_state(r), "working")
        with mock.patch("stalls.session_state", return_value=(31, [], popup_open)):
            self.assertEqual(stalls.busy_state(r), "waiting")
        with mock.patch("stalls.session_state", return_value=(31, ["Review"], popup_open)):
            self.assertEqual(stalls.busy_state(r), "waiting")  # a popup beats the agent
        with mock.patch("stalls.session_state", return_value=(5, ["Review"], None)):
            self.assertEqual(stalls.busy_state(r), "agents")
            self.assertEqual(r["agents"], ["Review"])
        with mock.patch("stalls.session_state", return_value=(31, [], None)):
            self.screen = "⏺ Bash(curl x)\n"
            self.assertEqual(stalls.busy_state(r), "hung")
            self.assertEqual(stalls.busy_state(r, look=False), "working")


class BackgroundAgents(StallCase):
    """A session waiting on a background agent it launched is never stopped, waiting or
    hung: the agent's report wakes it."""

    def ended(self, sid, minutes, *after):
        return write_transcript(sid, [typed("review it", self.ago(minutes + 5))]
                                + agent_launch("tu-a", "a1", "Review the diff", self.ago(minutes))
                                + [said("I finished the refactor and started a review.", self.ago(minutes)),
                                   turn_end(self.ago(minutes))] + list(after))

    def test_no_nudge_while_an_agent_is_out(self):
        self.ended("s-agent", 15)
        self.assertEqual(self.check(self.row("s-agent")), [])
        self.assertEqual(self.sent, [])

    def test_once_it_reports_the_usual_checks_apply(self):
        self.ended("s-back", 20, agent_report("a1", "tu-a", self.ago(15)),
                   said("Review is clean, I finished.", self.ago(15)), turn_end(self.ago(15)))
        self.assertEqual(self.check(self.row("s-back")), [f"stall fixed {REF} {TITLE} | carry-on"])

    def test_a_question_is_still_a_plain_ask_while_an_agent_is_out(self):
        write_transcript("s-q", [typed("review it", self.ago(20))] + agent_launch("tu-a", "a1", "Review", self.ago(15))
                         + [said("Review running.\n\nShould I push the fix now?", self.ago(15)), turn_end(self.ago(15))])
        self.assertEqual(self.check(self.row("s-q")), [f"stall plain-ask {REF} {TITLE} | Should I push the fix now?"])

    def test_not_hung_while_its_agent_works(self):
        path = self.ended("s-sub", 40)
        sub = os.path.join(board.subagents_dir(path), "agent-a1.jsonl")
        os.makedirs(os.path.dirname(sub), exist_ok=True)
        open(sub, "w").close()
        os.utime(sub, (self.ago(2), self.ago(2)))
        self.screen = "⏺ Bash(curl x)\n"
        r = self.row("s-sub", status="busy")
        self.assertEqual(self.check(r), [])
        os.utime(sub, (self.ago(35), self.ago(35)))  # the agent went still: no longer counted
        self.assertEqual(self.check(r), [f"stall hung {REF} {TITLE} | ⏺ Bash(curl x)"])


class DroppedEnter(StallCase):
    TEXT = "Carry on with the plan"

    def setUp(self):
        super().setUp()
        self.screen = f"⏺ Done.\n\n{'─' * 30}\n❯\xa0{self.TEXT}\n{'─' * 30}\n"
        self.sends = [(self.ago(3), stalls.sha1(self.TEXT), f"{stamp(self.ago(3))} {REF} {stalls.sha1(self.TEXT)}")]

    def test_text_typed_but_never_sent_is_reported_once(self):
        write_transcript("s-drop", [typed("go", self.ago(20)), said("Done.", self.ago(19)), turn_end(self.ago(19))])
        r = self.row("s-drop", claim=None)
        self.assertEqual(self.check(r, self.sends), [f"stall dropped-enter {REF} {TITLE} | {self.TEXT}"])
        self.assertEqual(self.check(r, self.sends), [])
        self.assertEqual(self.sent, [])  # reported only: the script presses no keys

    def test_text_that_arrived_is_not_reported(self):
        write_transcript("s-arrived", [typed("go", self.ago(20)), said("Done.", self.ago(19)), turn_end(self.ago(19)),
                                       typed(self.TEXT, self.ago(2))])
        self.assertEqual(self.check(self.row("s-arrived", claim=None), self.sends), [])


class CheckPass(StallCase):
    def rows(self, status="idle"):
        return [
            {"ref": "workspace:1", "title": "Manager", "session": "m", "status": "idle", "model": "x"},
            {"ref": "workspace:7", "title": "Handoff - DNS", "session": "h", "status": "no claude"},
            {"ref": "workspace:8", "title": "Mine", "session": "o", "status": "idle", "model": "default"},
            {"ref": REF, "title": TITLE, "session": "s-check", "status": status, "model": "claude-opus-5-5"},
        ]

    def test_only_managed_sessions_are_checked(self):
        with mock.patch("stalls.check_session", return_value=[]) as checked:
            stalls.check(self.rows(), act=False, now=self.now)
        self.assertEqual([c.args[0] for c in checked.call_args_list], [REF])

    def test_a_managed_workspace_that_lost_its_claude_is_dead_once(self):
        stalls.check(self.rows(), now=self.now)
        dead = [f"stall dead {REF} {TITLE} | no claude in the workspace"]
        self.assertEqual(stalls.check(self.rows("no claude"), now=self.now + 60), dead)
        self.assertEqual(stalls.check(self.rows("no claude"), now=self.now + 120), [])

    def test_a_workspace_never_seen_or_handed_over_is_not_dead(self):
        self.assertEqual(stalls.check(self.rows("no claude"), now=self.now), [])

    def test_dry_run_saves_nothing(self):
        stalls.check(self.rows(), act=False, now=self.now)
        self.assertFalse(os.path.exists(self.state_file))

    def test_one_failing_session_does_not_stop_the_pass(self):
        with mock.patch("stalls.check_session", side_effect=RuntimeError("bad")), \
                mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            self.assertEqual(stalls.check(self.rows(), act=False, now=self.now), [])
        self.assertIn(f"stall check {REF} failed", err.getvalue())


class Pieces(fixtures.TestCase):
    def test_a_hand_edited_state_file_is_cleaned_on_load(self):
        path = os.path.join(fixtures.ROOT, "stalls-bad.json")
        with open(path, "w") as f:
            json.dump({"seen": [], "told": {"a": "x", "b": 5}, "nudge": {"r": 3, "q": {}}}, f)
        with mock.patch("stalls.STATE", path):
            self.assertEqual(stalls.load(), {"seen": {}, "told": {"b": 5}, "nudge": {"q": {}}})
        with open(path, "w") as f:
            f.write("[]")
        with mock.patch("stalls.STATE", path):
            self.assertEqual(stalls.load(), {"seen": {}, "told": {}, "nudge": {}})

    def test_tell_says_each_finding_once(self):
        state = {"told": {}}
        self.assertTrue(stalls.tell(state, "k", 1))
        self.assertFalse(stalls.tell(state, "k", 2))

    def test_prompt_texts_unwraps_the_box(self):
        screen = "out\n" + "─" * 10 + "\n❯\xa0Carry on with\n  the plan\n" + "─" * 10 + "\n  hints"
        self.assertIn("Carry on with the plan", stalls.prompt_texts(screen))
        self.assertIn("Carry on with\nthe plan", stalls.prompt_texts(screen))
        self.assertEqual(stalls.prompt_texts("─" * 10 + "\n❯\xa0\n" + "─" * 10), set())
        self.assertEqual(stalls.prompt_texts("no box here"), set())
        self.assertEqual(stalls.prompt_texts(None), set())

    def test_background_and_long_steps(self):
        for text in ("· 2 shells", "3 background agents", "waiting for 1 background task", "1 local agent",
                     "shell still running"):
            self.assertTrue(stalls.background("⏺ x\n  " + text), text)
        self.assertFalse(stalls.background("⏺ x\n  2 shells were run earlier"))
        self.assertTrue(stalls.long_step("⏺ Monitor(pipeline)\n"))
        self.assertFalse(stalls.long_step("⏺ Bash(curl)\n"))
        # Only the newest step counts: an old Monitor higher up does not.
        self.assertFalse(stalls.long_step("⏺ Monitor(x)\n⏺ Bash(curl)\n"))

    def test_question_in_the_last_three_lines(self):
        self.assertEqual(stalls.question_in("Done.\n\nShall I merge it?"), "Shall I merge it?")
        self.assertEqual(stalls.question_in('Ready.\n_Go ahead?_ '), "_Go ahead?_")
        self.assertIsNone(stalls.question_in("Why?\na\nb\nc"))
        self.assertIsNone(stalls.question_in(""))

    def test_waiting_phrases(self):
        for text in ("Waiting on the sibling MR to merge", "blocked by the DNS change",
                     "pending Alice's approval", "I'll carry on once Alice approves"):
            self.assertTrue(stalls.WAITING.search(text), text)
        for text in ("Done. All green.", "I waited a moment and it passed."):
            self.assertFalse(stalls.WAITING.search(text), text)

    def test_activity_skips_away_summaries_and_counts_subagents(self):
        now = time.time()
        path = write_transcript("s-act", [typed("go", now - 3600), said("ok", now - 3000),
                                          {"type": "system", "subtype": "away_summary", "timestamp": stamp(now - 60)},
                                          {"type": "summary", "leafUuid": "x"}])
        lines = board.transcript_tail(path)
        last, interrupted = stalls.activity(path, lines)
        self.assertAlmostEqual(last, now - 3000, delta=1)
        self.assertFalse(interrupted)
        subs = os.path.join(path[:-len(".jsonl")], "subagents")
        os.makedirs(subs, exist_ok=True)
        self.addCleanup(shutil.rmtree, os.path.dirname(subs), True)
        open(os.path.join(subs, "agent-1.jsonl"), "w").close()
        self.assertGreater(stalls.activity(path, lines)[0], now - 5)

    def test_last_reply_is_empty_once_new_input_came(self):
        now = time.time()
        self.assertEqual(stalls.last_reply([json.dumps(e) for e in [typed("go", now), said("one", now),
                                                                      said("two", now)]]), "two")
        self.assertEqual(stalls.last_reply([json.dumps(e) for e in [said("one", now), typed("next", now)]]), "")

    def test_recent_typed_keeps_the_last_hour(self):
        now = time.time()
        with open(board.TYPED_LOG, "w") as f:
            f.write(f"{stamp(now - 60)} workspace:2 abc\n{stamp(now - 7200)} workspace:2 old\nmalformed\n")
        try:
            got = stalls.recent_typed(now)
        finally:
            os.remove(board.TYPED_LOG)
        self.assertEqual([h for _, h, _ in got["workspace:2"]], ["abc"])


if __name__ == "__main__":
    unittest.main()
