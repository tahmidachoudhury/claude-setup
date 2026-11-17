"""Tests for the sweep's wake log and board reads: each thing wakes the manager once per
session, board answers wait out the comment grace, and the poster's doc queue drops a
doc that never lands. test_sweep.py covers the selftest, relink and the 18:00 report."""
import datetime
import json
import os
import unittest
from unittest import mock

import fixtures
import sweep

LONG_AGO = "2026-01-01T00:00:00Z"


def clean(*paths):
    for p in paths:
        if os.path.exists(p):
            os.remove(p)


class SweepCase(fixtures.TestCase):
    def setUp(self):
        clean(sweep.SEEN, sweep.WAKE_LOG, sweep.TIMES, sweep.QUEUE)
        self.addCleanup(clean, sweep.SEEN, sweep.WAKE_LOG, sweep.TIMES, sweep.QUEUE)

    def log(self):
        try:
            with open(sweep.WAKE_LOG) as f:
                return [line.split(" ", 1)[1].rstrip("\n") for line in f]
        except OSError:
            return []


class Wake(SweepCase):
    def test_each_key_wakes_once_per_session(self):
        sweep.wake("chat:c1", "chat c1 | hello", "s1")
        sweep.wake("chat:c1", "chat c1 | hello", "s1")
        self.assertEqual(self.log(), ["# session s1", "chat c1 | hello"])

    def test_a_new_manager_session_starts_its_keys_over(self):
        sweep.wake("chat:c1", "chat c1 | hello", "s1")
        sweep.wake("chat:c1", "chat c1 | hello", "s2")
        self.assertEqual(self.log(), ["# session s1", "chat c1 | hello", "# session s2", "chat c1 | hello"])

    def test_rewake_once_after_fifteen_minutes(self):
        t = 1_000_000.0
        with mock.patch("sweep.time.time", return_value=t):
            sweep.wake("decision:d1", "decision d1", "s1", rewake=True)
        with mock.patch("sweep.time.time", return_value=t + sweep.REWAKE_AFTER - 1):
            sweep.wake("decision:d1", "decision d1", "s1", rewake=True)
        for later in (sweep.REWAKE_AFTER, sweep.REWAKE_AFTER * 3):
            with mock.patch("sweep.time.time", return_value=t + later):
                sweep.wake("decision:d1", "decision d1", "s1", rewake=True)
        self.assertEqual(self.log()[1:], ["decision d1", "still open: decision d1"])

    def test_without_rewake_an_open_key_stays_quiet(self):
        sweep.wake("k", "line", "s1")
        with mock.patch("sweep.time.time", return_value=9e12):
            sweep.wake("k", "line", "s1")
        self.assertEqual(self.log()[1:], ["line"])


class BoardReads(SweepCase):
    def test_an_answered_decision_wakes_after_the_grace(self):
        recent = sweep.iso(sweep.now() - datetime.timedelta(seconds=30))
        sweep.handle_decisions({
            "d1": ({"status": "answered", "answered_at": LONG_AGO, "workspace": "workspace:2",
                    "answer_kind": "option", "answer": "Apply\n  now", "answer_images": ["a", "b"]}, 3),
            "d2": ({"status": "answered", "answered_at": recent, "workspace": "workspace:3"}, 1),
            "d3": ({"status": "open"}, 1),
        }, "s1")
        self.assertEqual(self.log()[1:], ["decision d1 workspace:2 | option: Apply now [2 images]"])

    def test_replied_in_cmux_on_a_poster_card_waits_for_the_sweep_to_close_it(self):
        recent = sweep.iso(sweep.now() - datetime.timedelta(seconds=sweep.COMMENT_GRACE + 10))
        doc = {"status": "answered", "answer_kind": "elsewhere", "answer": "Replied in cmux", "workspace": "workspace:3"}
        with mock.patch("board.carded_docs", return_value={"d1", "d2", "d4"}):
            sweep.handle_decisions({
                "d1": (dict(doc, answered_at=recent), 1),     # the gone reads close it: no wake
                "d2": (dict(doc, answered_at=LONG_AGO), 1),   # still answered after the wait
                "d3": (dict(doc, answered_at=sweep.iso(sweep.now())), 1),  # a hand-made card: no comment to wait for
                "d4": (doc, 1),                               # no answered_at: still the gone reads'
            }, "s1")
        self.assertEqual(self.log(), ["# session s1", "decision d2 workspace:3 | elsewhere: Replied in cmux",
                                      "decision d3 workspace:3 | elsewhere: Replied in cmux"])

    def test_chat_from_the_board_wakes_but_terminal_and_answered_chat_do_not(self):
        docs = {
            "c1": ({"from": "user", "via": "board", "text": "Status?", "at": LONG_AGO}, 1),
            "c2": ({"from": "user", "via": "board", "text": "answered", "at": LONG_AGO}, 1),
            "c2-r": ({"from": "manager", "reply_to": "c2", "text": "done"}, 1),
            "t1": ({"from": "user", "via": "terminal", "text": "typed", "at": LONG_AGO}, 1),
            "c3": ({"from": "user", "via": "board", "text": "Look at this", "mr": "grp/p!12", "at": LONG_AGO}, 1),
        }
        sweep.handle_chat(docs, "s1")
        self.assertEqual(sorted(self.log()[1:]), ["chat c1 | Status?", "mr grp/p!12 c3 | Look at this"])

    def test_controls_expire_and_start_needs_no_second_manager(self):
        updates = sweep.handle_control({
            "k1": ({"action": "start", "status": "requested", "at": sweep.iso(sweep.now())}, 2),
            "k2": ({"action": "compact", "status": "requested", "at": LONG_AGO}, 5),
            "k3": ({"action": "end", "status": "requested", "at": LONG_AGO}, None),  # no version: no pinned write
        }, "s1")
        got = {u["doc_id"]: (u["data"]["status"], u["data"]["note"], u["if_version"]) for u in updates}
        self.assertEqual(got, {"k1": ("done", "a manager is already running", 2), "k2": ("failed", "expired", 5)})

    def test_a_requested_control_wakes_the_manager_after_the_grace(self):
        stamp = sweep.iso(sweep.now() - datetime.timedelta(seconds=sweep.COMMENT_GRACE + 5))
        sweep.handle_control({"k1": ({"action": "compact", "status": "requested", "at": stamp}, 1)}, "s1")
        self.assertEqual(self.log()[1:], ["control k1 compact"])

    def test_match_pairs_each_read_with_its_latest_call(self):
        reads = [{"tool": "ArtifactData", "input": {"collection": "chat"}},
                 {"tool": "ArtifactData", "input": {"collection": "control"}}]
        calls = [("ArtifactData", {"collection": "chat", "url": "u"}, "old", False),
                 ("ArtifactData", {"collection": "chat", "url": "u"}, "new", False)]
        paired = sweep.match(reads, calls)
        self.assertEqual([(text, err) for _, text, err in paired], [("new", False), (None, True)])


class DocQueue(SweepCase):
    def doc(self, doc_id, collection="alerts"):
        path = os.path.join(fixtures.ROOT, doc_id + ".json")
        with open(path, "w") as f:
            json.dump({}, f)
        return {"op": "set", "collection": collection, "doc_id": doc_id, "file_path": path}

    def test_a_newer_doc_replaces_one_waiting_in_its_collection(self):
        sweep.queue_docs([self.doc("a1")])
        sweep.queue_docs([self.doc("a2")])
        self.assertEqual([w["doc_id"] for w in sweep.queued(50)], ["a2"])

    def test_landed_docs_leave_the_queue(self):
        sweep.queue_docs([self.doc("a1")])
        sweep.queued(50)
        sweep.docs_landed(["a1"])
        self.assertEqual(sweep.queued(50), [])

    def test_a_doc_that_never_lands_is_dropped_and_said(self):
        sweep.queue_docs([self.doc("a1")])
        for _ in range(sweep.QUEUE_TRIES):
            self.assertEqual(len(sweep.queued(50, "s1")), 1)
        self.assertEqual(sweep.queued(50, "s1"), [])
        self.assertIn("sweep failed doc alerts: a1 never reached the board, dropped", self.log())

    def test_printed_doc(self):
        self.assertEqual(sweep.printed_doc("noise\ndoc_id 2026\nfile_path /x/y.json\n", "rollcalls"),
                         {"op": "set", "collection": "rollcalls", "doc_id": "2026", "file_path": "/x/y.json"})
        self.assertIsNone(sweep.printed_doc("SOURCE FAILED: ps\n", "rollcalls"))


if __name__ == "__main__":
    unittest.main()
