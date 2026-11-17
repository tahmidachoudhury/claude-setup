"""Tests for the Board poster's local half: what goes in a batch, and what happens once
a batch lands or is refused. Subprocesses and the board are mocked."""
import io
import json
import os
import subprocess
import time
import unittest
from contextlib import redirect_stdout
from unittest import mock

import fixtures
import board
import mrlist
import poster
import sweep

QUESTION = {"question": "Merge?", "options": [{"label": "Yes"}, {"label": "No"}]}
ROLLCALL = {"failed": [], "bufferMin": 60, "sessions": [
    {"ref": "workspace:2", "title": "Fix DNS", "session": "s2", "status": "waiting", "model": "claude-opus-5-5"}]}


def clean(*paths):
    for p in paths:
        if os.path.exists(p):
            os.remove(p)


def quiet(fn, *args):
    out = io.StringIO()
    with redirect_stdout(out):
        rc = fn(*args)
    return rc, out.getvalue().strip()


class Batches(fixtures.TestCase):
    def setUp(self):
        os.makedirs(board.STATE_DIR, exist_ok=True)
        self.addCleanup(clean, poster.BATCH, board.CARDED, board.CHATSYNC_CURSOR, poster.LAST_ROLLCALL, sweep.QUEUE)

    def batch(self, writes, asks, **extra):
        with open(poster.BATCH, "w") as f:
            json.dump({"writes": writes, "asks": asks, **extra}, f)

    def write(self, collection, doc_id):
        return {"op": "set", "collection": collection, "doc_id": doc_id, "file_path": "/x/" + doc_id}

    def test_posted_marks_asks_moves_the_chat_cursor_and_drops_the_file(self):
        board.save_carded({"k1": {"cards": ["d1"], "posted": False}})
        cursor = os.path.join(board.STATE_DIR, "side-cursor.json")
        with open(cursor, "w") as f:
            json.dump({"after": "2026-10-23T10:00:00Z"}, f)
        self.batch([self.write("decisions", "d1"), self.write("rollcalls", "r1")], {"d1": "k1"}, chat_cursor=cursor)
        self.assertEqual(quiet(poster.posted, poster.BATCH)[1], "OK")
        self.assertTrue(board.load_carded()["k1"]["posted"])
        with open(board.CHATSYNC_CURSOR) as f:
            self.assertEqual(json.load(f)["after"], "2026-10-23T10:00:00Z")
        self.assertTrue(os.path.exists(poster.LAST_ROLLCALL))
        self.assertFalse(os.path.exists(poster.BATCH))

    def test_an_existing_card_marks_its_ask_posted_and_retries_the_rest(self):
        board.save_carded({"k1": {"cards": ["d1a", "d1b"], "posted": False}, "k2": {"cards": ["d2"], "posted": False}})
        self.batch([self.write("decisions", d) for d in ("d1a", "d1b", "d2")], {"d1a": "k1", "d1b": "k1", "d2": "k2"})
        self.assertEqual(quiet(poster.exists, poster.BATCH, "decisions/d1a"), (0, "RETRY"))
        with open(poster.BATCH) as f:
            left = json.load(f)
        self.assertEqual(([w["doc_id"] for w in left["writes"]], left["asks"]), (["d2"], {"d2": "k2"}))
        self.assertTrue(board.load_carded()["k1"]["posted"])
        self.assertFalse(board.load_carded()["k2"]["posted"])

    def test_a_refused_doc_that_is_no_card_is_dropped(self):
        self.batch([self.write("rollcalls", "r1"), self.write("decisions", "d2")], {"d2": "k2"})
        self.assertEqual(quiet(poster.exists, poster.BATCH, "r1"), (0, "RETRY"))
        with open(poster.BATCH) as f:
            self.assertEqual([w["doc_id"] for w in json.load(f)["writes"]], ["d2"])

    def test_when_every_doc_was_there_already_the_batch_counts_as_posted(self):
        board.save_carded({"k1": {"cards": ["d1"], "posted": False}})
        self.batch([self.write("decisions", "d1")], {"d1": "k1"})
        self.assertEqual(quiet(poster.exists, poster.BATCH, "d1"), (0, "OK"))
        self.assertFalse(os.path.exists(poster.BATCH))

    def test_a_doc_not_in_the_batch_is_unknown(self):
        self.batch([self.write("decisions", "d1")], {"d1": "k1"})
        self.assertEqual(quiet(poster.exists, poster.BATCH, "zzz"), (1, "UNKNOWN zzz is not in this batch"))


class PinnedBatches(fixtures.TestCase):
    """Control updates and card withdrawals go in batches of their own: a stale pin in one
    never refuses the other."""
    def setUp(self):
        os.makedirs(board.STATE_DIR, exist_ok=True)
        self.addCleanup(clean, poster.BATCH, poster.HANDED, sweep.CONTROL_BATCH, sweep.CARD_BATCH, sweep.READS)
        sweep.save(sweep.READS, {"reads": []})

    def test_read_done_writes_each_kind_to_its_own_batch(self):
        control = {"op": "update", "collection": "control", "doc_id": "k1", "data": {}, "if_version": 2}
        card = {"op": "update", "collection": "decisions", "doc_id": "d1", "data": {}, "if_version": 3}
        with mock.patch("sweep.read_done", return_value=([], [control], [card])), \
                mock.patch("poster.manager_session", return_value=(True, "s")):
            self.assertEqual(quiet(poster.read_done, sweep.READS)[1], "BATCH " + sweep.CONTROL_BATCH)
        self.assertEqual(sweep.load(sweep.CONTROL_BATCH, {})["writes"], [control])
        self.assertEqual(sweep.load(sweep.CARD_BATCH, {})["writes"], [card])
        self.assertTrue(poster.leftover(sweep.CARD_BATCH))  # not handed out yet: it goes next

    def test_a_pending_batch_is_merged_into_not_dropped(self):
        w = lambda doc, v: {"op": "update", "collection": "decisions", "doc_id": doc, "data": {}, "if_version": v}
        poster.add_pinned(sweep.CARD_BATCH, [w("a", 1), w("b", 1)])
        poster.add_pinned(sweep.CARD_BATCH, [w("a", 2), w("c", 1)])  # not handed out yet: merged
        got = sweep.load(sweep.CARD_BATCH, {})["writes"]
        self.assertEqual([(x["doc_id"], x["if_version"]) for x in got], [("b", 1), ("a", 2), ("c", 1)])
        quiet(poster.hand_out, "BATCH", sweep.CARD_BATCH)
        poster.add_pinned(sweep.CARD_BATCH, [w("d", 1)])  # handed out and still here: refused, starts over
        self.assertEqual([x["doc_id"] for x in sweep.load(sweep.CARD_BATCH, {})["writes"]], ["d"])
        poster.add_pinned(sweep.CARD_BATCH, [w(f"e{n}", 1) for n in range(board.BATCH_MAX)])
        got = sweep.load(sweep.CARD_BATCH, {})["writes"]
        self.assertEqual((len(got), got[0]["doc_id"]), (board.BATCH_MAX, "e0"))

    def test_a_handed_card_batch_left_on_disk_is_dropped(self):
        sweep.save(sweep.CARD_BATCH, {"writes": [{"doc_id": "d1"}], "asks": {}})
        quiet(poster.hand_out, "BATCH", sweep.CARD_BATCH)
        with mock.patch("poster.manager_session", return_value=(False, None)), \
                mock.patch("poster.build", return_value={"writes": [{"doc_id": "x"}], "asks": {}}):
            quiet(poster.wait, True)
        self.assertFalse(os.path.exists(sweep.CARD_BATCH))


class MrPage(fixtures.TestCase):
    """The MR approvals page rides the same poster: its jobs, its batch with a url, and
    the snapshot once that batch lands."""
    def setUp(self):
        os.makedirs(board.STATE_DIR, exist_ok=True)
        self.addCleanup(clean, poster.BATCH, poster.HANDED, mrlist.BATCH, mrlist.READS, mrlist.PENDING,
                        mrlist.SNAPSHOT, mrlist.URL_FILE)
        with open(mrlist.URL_FILE, "w") as f:
            f.write("https://claude.ai/artifact/mr-page")

    def mr_batch(self):
        data = {"project_id": 1, "iid": 2, "state": "opened", "posted_at": "2026-11-11T10:00:00Z"}
        board.write_atomic(mrlist.BATCH, {"url": "https://claude.ai/artifact/mr-page", "asks": {},
                                          "writes": [{"op": "set", "collection": "mrs", "doc_id": "1-2", "data": data}]})

    def test_the_wait_hands_out_the_mr_job_after_the_sweep(self):
        board.write_atomic(mrlist.PENDING, {"set": {"1-2": {"iid": 2}}, "delete": []})
        with mock.patch("poster.manager_session", return_value=(False, None)), \
                mock.patch("poster.build", return_value=None), mock.patch("poster.sweep_pass", return_value=None), \
                mock.patch("mrlist.start") as start:
            self.assertEqual(quiet(poster.wait, True)[1], "READS " + mrlist.READS)
        start.assert_called_once()

    def test_the_mr_read_done_hands_out_its_batch(self):
        self.mr_batch()
        with mock.patch("mrlist.read_done", return_value=mrlist.BATCH) as done:
            self.assertEqual(quiet(poster.read_done, mrlist.READS)[1], "BATCH " + mrlist.BATCH)
        done.assert_called_once_with(mrlist.READS)
        with mock.patch("mrlist.read_done", return_value=None):
            self.assertEqual(quiet(poster.read_done, mrlist.READS)[1], "OK")

    def test_a_landed_mr_batch_fills_the_snapshot(self):
        self.mr_batch()
        self.assertEqual(quiet(poster.posted, mrlist.BATCH)[1], "OK")
        self.assertEqual(mrlist.load_snapshot()["1-2"]["iid"], 2)
        self.assertFalse(os.path.exists(mrlist.BATCH))

    def test_a_refused_mr_doc_is_dropped_and_not_counted_as_posted(self):
        self.mr_batch()
        self.assertEqual(quiet(poster.exists, mrlist.BATCH, "mrs/1-2"), (0, "OK"))
        self.assertEqual(mrlist.load_snapshot(), {})  # the next pass finds it again

    def test_a_handed_mr_batch_left_on_disk_is_dropped(self):
        self.mr_batch()
        quiet(poster.hand_out, "BATCH", mrlist.BATCH)
        with mock.patch("poster.manager_session", return_value=(False, None)), \
                mock.patch("poster.build", return_value={"writes": [{"doc_id": "x"}], "asks": {}}):
            quiet(poster.wait, True)
        self.assertFalse(os.path.exists(mrlist.BATCH))

    def test_an_edited_mrlist_restarts_the_sweeping_loop(self):
        self.assertIn("mrlist.py", poster.watched(True))
        self.assertNotIn("mrlist.py", poster.watched(False))


class Build(fixtures.TestCase):
    def setUp(self):
        os.makedirs(board.STATE_DIR, exist_ok=True)
        self.asks = {"s2": ("question", "tu-2", {"questions": [QUESTION]}, None, None)}
        fixtures.write_transcript("s2", [fixtures.typed("go", time.time() - 3600)])  # asks come from its tail
        self.calls = []

        def run(cmd, **kw):
            self.calls.append(cmd[1:])
            if cmd[1].endswith("board.py"):
                return subprocess.CompletedProcess(cmd, 0, "doc_id 20261023T100000Z\nfile_path /tmp/rc.json\n", "")
            return subprocess.CompletedProcess(cmd, 0, json.dumps(ROLLCALL), "")
        for p in (mock.patch("poster.subprocess.run", side_effect=run),
                  mock.patch("poster.workspaces", return_value={}),
                  mock.patch("poster.chat_writes", return_value=([], None)),
                  mock.patch("board.read_session", side_effect=lambda sid, *a, **kw: (self.asks.get(sid), []))):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(clean, board.CARDED, poster.LAST_ROLLCALL)

    def test_open_asks_go_out_as_cards(self):
        with mock.patch("poster.manager_state", return_value="down"):
            batch = poster.build()
        self.assertEqual([w["collection"] for w in batch["writes"]], ["decisions"])
        self.assertEqual(list(batch["asks"].values()), ["tu-2"])

    def test_nothing_to_write_is_none(self):
        self.asks.clear()
        with mock.patch("poster.manager_state", return_value="down"):
            self.assertIsNone(poster.build())

    def test_roll_calls_only_while_a_manager_runs(self):
        self.asks.clear()
        with mock.patch("poster.manager_state", return_value="down"):
            poster.build()
        self.assertFalse(any(c[0].endswith("board.py") for c in self.calls))
        with mock.patch("poster.manager_state", return_value="up"):
            batch = poster.build()
        self.assertEqual(batch["writes"], [{"op": "set", "collection": "rollcalls", "doc_id": "20261023T100000Z",
                                            "file_path": "/tmp/rc.json"}])

    def test_a_roll_call_with_a_failed_source_marks_no_card_gone(self):
        self.asks.clear()  # a closed workspace's card: gone, unless the roll call may have missed it
        board.write_atomic(board.CARDED, {"k": {"cards": ["99-tabc"], "posted": True, "ref": "workspace:99"}})
        with mock.patch("poster.manager_state", return_value="down"), \
                mock.patch.dict(ROLLCALL, {"failed": ["claude agents --json"]}):
            poster.build()
        self.assertNotIn("gone_at", board.load_carded()["k"])
        with mock.patch("poster.manager_state", return_value="down"):
            poster.build()
        self.assertIn("gone_at", board.load_carded()["k"])

    def test_a_held_text_card_wakes_the_manager_to_withdraw_it(self):
        self.asks.clear()
        board.write_atomic(board.CARDED, {"k": {"cards": ["2-tabc"], "posted": True, "ref": "workspace:2"}})

        def cards(rows, withdraw=None, failed=()):
            if withdraw is not None and not board.load_carded()["k"].get("withdraw_told"):
                withdraw.append(("workspace:2", "Fix DNS", ["2-tabc"], ["Review the diff"], "k"))
            return [], {}
        line = "withdraw 2-tabc workspace:2 Fix DNS | agent running: Review the diff"
        with mock.patch("poster.manager_state", return_value="down"), \
                mock.patch("board.card_questions", side_effect=cards), \
                mock.patch("sweep.queued", return_value=[]), mock.patch("sweep.wake") as wake:
            with mock.patch("sweep.watched", return_value=False):
                poster.build(True, "mgr")
            wake.assert_not_called()  # no manager reads the wake log: nothing handed out
            self.assertFalse(board.load_carded()["k"].get("withdraw_told"))
            with mock.patch("sweep.watched", return_value=True):
                wake.side_effect = OSError("disk full")
                with self.assertRaises(OSError):
                    poster.build(True, "mgr")
                self.assertFalse(board.load_carded()["k"].get("withdraw_told"))  # not told, so it goes again
                wake.side_effect = None
                poster.build(True, "mgr")
                self.assertTrue(board.load_carded()["k"]["withdraw_told"])
                poster.build(True, "mgr")
        self.assertEqual(wake.call_args_list[-1], mock.call("withdraw:2-tabc", line, "mgr"))
        self.assertEqual(wake.call_count, 2)  # the failed try, then once

    def test_no_roll_call_inside_five_minutes_of_the_last(self):
        self.asks.clear()
        open(poster.LAST_ROLLCALL, "w").close()
        with mock.patch("poster.manager_state", return_value="up"):
            self.assertIsNone(poster.build())


class Health(fixtures.TestCase):
    def setUp(self):
        os.makedirs(board.STATE_DIR, exist_ok=True)

    def test_env_points_subprocesses_at_the_manager_workspace(self):
        with mock.patch("poster.workspaces", return_value={"m-uuid": ("workspace:1", "Manager")}), \
                mock.patch.dict(poster.cmuxlib.ENV, {"CMUX_WORKSPACE_ID": "old", "CMUX_SURFACE_ID": "old"}):
            env = poster.env()
        self.assertEqual(env["CMUX_WORKSPACE_ID"], "m-uuid")
        self.assertNotIn("CMUX_SURFACE_ID", env)
        with mock.patch("poster.workspaces", return_value=None):
            self.assertNotIn("CMUX_WORKSPACE_ID", poster.env())

    def test_seconds_up_from_ps_etime(self):
        for etime, secs in (("  05:07\n", 307), ("02:03:04", 7384), ("1-00:00:10", 86410), ("", 0)):
            with mock.patch("poster.run", return_value=etime):
                self.assertEqual(poster.seconds_up(1), secs, etime)
        with mock.patch("poster.run", return_value=None):
            self.assertEqual(poster.seconds_up(1), 0)

    def test_no_sweep_flags_a_poster_that_stopped_sweeping(self):
        a = {"pid": 1}
        with mock.patch("poster.manager_state", return_value="up"), \
                mock.patch("poster.seconds_up", return_value=3600):
            with mock.patch("sweep.sweep_age", return_value=60):
                self.assertEqual(poster.no_sweep(a), "")
            with mock.patch("sweep.sweep_age", return_value=poster.SWEEP_STALE + 1):
                self.assertEqual(poster.no_sweep(a), " no-sweep")
            with mock.patch("sweep.sweep_age", return_value=None):
                self.assertEqual(poster.no_sweep(a), " no-sweep")
        with mock.patch("poster.manager_state", return_value="down"), mock.patch("sweep.sweep_age", return_value=None):
            self.assertEqual(poster.no_sweep(a), "")
        with mock.patch("poster.manager_state", return_value="up"), mock.patch("sweep.sweep_age", return_value=None), \
                mock.patch("poster.seconds_up", return_value=30):
            self.assertEqual(poster.no_sweep(a), "")  # just started

    def test_ensure_reports_or_starts(self):
        with mock.patch("poster.running", return_value=False):
            self.assertEqual(quiet(poster.ensure), (1, "FAILED claude agents did not answer"))
        with mock.patch("poster.running", return_value={"id": "p1", "pid": 1}), \
                mock.patch("poster.no_sweep", return_value=" no-sweep"):
            self.assertEqual(quiet(poster.ensure, True), (0, "RUNNING p1 no-sweep"))
            self.assertEqual(quiet(poster.ensure), (0, "RUNNING p1"))
        with mock.patch("poster.running", return_value=None), \
                mock.patch("poster.start_background", return_value=0) as start:
            poster.ensure()
        self.assertEqual(start.call_args.args, (poster.POSTER, poster.PROMPT))

    def test_rollcall_due_every_five_minutes(self):
        clean(poster.LAST_ROLLCALL)
        self.assertTrue(poster.rollcall_due())
        open(poster.LAST_ROLLCALL, "w").close()
        self.assertFalse(poster.rollcall_due())
        old = time.time() - poster.ROLLCALL_EVERY - 1
        os.utime(poster.LAST_ROLLCALL, (old, old))
        self.assertTrue(poster.rollcall_due())
        clean(poster.LAST_ROLLCALL)


if __name__ == "__main__":
    unittest.main()
