"""Tests for the sweep's poster transcript pick, the selftest, withdrawing cards whose ask
went away, and its local-time report. Stdlib only:
`python3 -m pytest` or `python3 -m unittest` in this folder. Every state path points at a
temporary folder, so nothing touches the live manager."""
import datetime
import json
import os
import tempfile
import time
import unittest
from unittest import mock
from zoneinfo import ZoneInfo

import fixtures  # first: scratch HOME and state paths
import board
import cmuxlib
import sweep

TMP = fixtures.STATE


def transcript(lines):
    fd, path = tempfile.mkstemp(suffix=".jsonl", dir=TMP)
    with os.fdopen(fd, "w") as f:
        f.writelines(json.dumps(e) + "\n" for e in lines)
    return path


class PosterTranscript(fixtures.TestCase):
    def setUp(self):
        self.agents, self.path = sweep.agents, board.transcript_path

    def tearDown(self):
        sweep.agents, board.transcript_path = self.agents, self.path

    def test_newest_of_two_posters(self):
        old, new = transcript([]), transcript([])
        os.utime(old, (time.time() - 600,) * 2)
        paths = {"a": old, "b": new}
        sweep.agents = lambda: [{"kind": "background", "name": sweep.POSTER, "sessionId": s} for s in ("a", "b")]
        board.transcript_path = paths.get
        self.assertEqual(sweep.poster_transcript(), new)

    def test_none_without_a_poster(self):
        sweep.agents = lambda: [{"kind": "background", "name": "Board doorman", "sessionId": "a"}]
        board.transcript_path = lambda s: transcript([])
        self.assertIsNone(sweep.poster_transcript())


class Selftest(fixtures.TestCase):
    def setUp(self):
        os.makedirs(sweep.SELFTEST, exist_ok=True)

    def tearDown(self):
        for p in os.listdir(sweep.SELFTEST):
            os.remove(os.path.join(sweep.SELFTEST, p))

    def test_result_parsing(self):
        r = {"id": "1-2"}
        self.assertEqual(sweep.selftest_result(r, "3 documents", False)["ok"], True)
        self.assertIsNone(sweep.selftest_result(r, "3 documents", False)["reason"])
        self.assertIn("no such call", sweep.selftest_result(r, None, True)["reason"])
        self.assertEqual(sweep.selftest_result(r, "  not\n authorised ", True)["reason"], "not authorised")
        self.assertEqual(sweep.selftest_result(r, "", True)["reason"], "error")

    def test_line(self):
        self.assertEqual(sweep.selftest_line({"ok": True}, 41.6), "OK in 42s")
        self.assertEqual(sweep.selftest_line({"ok": False, "reason": "no result"}, 3), "FAILED no result")

    def test_ask_goes_out_once(self):
        sweep.save(sweep.selftest_path("ask", "7-1"), {"id": "7-1"})
        reads = sweep.selftest_reads()
        self.assertEqual([(r["kind"], r["id"], r["tool"]) for r in reads], [("selftest", "7-1", "ArtifactData")])
        self.assertEqual(sweep.selftest_reads(), [])

    def test_two_tests_at_once_get_their_own_reads(self):
        for test_id in ("7-1", "7-2"):
            sweep.save(sweep.selftest_path("ask", test_id), {"id": test_id})
        reads = sweep.selftest_reads()
        self.assertEqual(sorted(r["id"] for r in reads), ["7-1", "7-2"])
        self.assertEqual(len({r["input"]["out_dir"] for r in reads}), 2)

    def test_round_trip_through_read_done(self):
        """The poster's call, as its transcript holds it, lands as an OK result."""
        sweep.save(sweep.selftest_path("ask", "9-1"), {"id": "9-1"})
        job = sweep.write_reads(sweep.selftest_reads())
        read = sweep.load(job, {})["reads"][0]
        tx = transcript([
            {"timestamp": "2099-01-01T00:00:00Z", "message": {"content": [
                {"type": "tool_use", "id": "t1", "name": "ArtifactData", "input": read["input"]}]}},
            {"timestamp": "2099-01-01T00:00:01Z", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "t1", "content": "Saved 1 document"}]}},
        ])
        saved = sweep.poster_transcript
        sweep.poster_transcript = lambda: tx
        try:
            sweep.read_done(job, None)
        finally:
            sweep.poster_transcript = saved
        res = sweep.load(sweep.selftest_path("result", "9-1"), {})
        self.assertEqual((res["id"], res["ok"]), ("9-1", True))


class RelinkControl(fixtures.TestCase):
    def setUp(self):
        self.saved = sweep.start_relink, sweep.wake
        self.started, self.woke = [], []
        sweep.start_relink = lambda doc_id, session: self.started.append(doc_id)
        sweep.wake = lambda key, line, session, rewake=False: self.woke.append(line)

    def tearDown(self):
        sweep.start_relink, sweep.wake = self.saved

    def test_requested_starts_checks_and_goes_acting(self):
        doc = {"action": "relink", "status": "requested", "at": sweep.iso(sweep.now())}
        updates = sweep.handle_control({"k1": (doc, 4)}, "s")
        self.assertEqual(self.started, ["k1"])
        self.assertEqual((updates[0]["data"]["status"], updates[0]["if_version"]), ("acting", 4))

    def test_acting_with_result_writes_it(self):
        sweep.save(sweep.relink_path("k2"), {"result": "poster RUNNING x; selftest OK in 9s"})
        doc = {"action": "relink", "status": "acting", "at": sweep.iso(sweep.now())}
        updates = sweep.handle_control({"k2": (doc, 5)}, "s")
        self.assertEqual(self.woke, [])  # relink() woke the manager
        self.assertEqual(updates[0]["data"], {"result": "poster RUNNING x; selftest OK in 9s"})
        doc["result"] = "poster RUNNING x; selftest OK in 9s"
        self.assertEqual(sweep.handle_control({"k2": (doc, 6)}, "s"), [])
        self.assertEqual(self.started, [])

    def test_relink_says_a_crash(self):
        saved = sweep.ensure_line
        sweep.ensure_line = lambda script: 1 / 0
        try:
            result = sweep.relink("k3", "s")
        finally:
            sweep.ensure_line = saved
        self.assertTrue(result.startswith("FAILED ZeroDivisionError"))
        self.assertEqual(sweep.load(sweep.relink_path("k3"), {})["result"], result)
        self.assertEqual(self.woke, ["control k3 relink | " + result])


class GoneCards(fixtures.TestCase):
    """Cards whose ask went away in the session are read one by one and withdrawn by
    script, pinned; ones read closed leave the ledger."""
    def setUp(self):
        self.closed, self.sent, self.failed = [], [], []
        for target, value in (("board.close_gone", lambda read, closed: self.closed.append((read, closed))),
                              ("board.mark_withdraw_sent", lambda docs: self.sent.append(set(docs))),
                              ("sweep.failed", lambda what, err, session, count=False: self.failed.append(err)),
                              ("board.gone_cards", lambda limit=None: {"d1": "tu-1"})):
            p = mock.patch(target, side_effect=value)
            p.start()
            self.addCleanup(p.stop)
        self.out = tempfile.mkdtemp(dir=TMP)

    def got(self, doc_id, doc, version):
        """A get read of DOC_ID and its result text, the doc saved as ArtifactData saves it."""
        r = sweep.artifact_read("gone-card", "decisions", os.path.join(self.out, doc_id), "get", doc_id=doc_id)
        if doc is None:
            return r, f'No document "{doc_id}" in collection "decisions".', False
        sweep.save(os.path.join(self.out, doc_id, "decisions", doc_id + ".json"), doc)
        v = f"  version {version}" if version else ""
        return r, f'1 document from collection "decisions" saved as JSON files under "x":\n- "{doc_id}"  80 bytes{v}  "x"\n', False

    def test_open_cards_are_withdrawn_and_closed_ones_leave(self):
        updates = sweep.handle_gone([
            self.got("d1", {"status": "open"}, 4),
            self.got("d2", {"status": "open"}, None),       # no version: no pinned write
            self.got("d3", {"status": "withdrawn"}, 2),
            self.got("d4", {"status": "done"}, 2),
            self.got("d5", {"status": "answered"}, 2),      # the manager still types it
            self.got("d6", None, None),                     # not on the board
            self.got("d7", {"status": "withdrawn"}, 2)[:2] + (True,),  # a failed read closes nothing
        ])
        self.assertEqual(len(updates), 1)
        u = updates[0]
        self.assertEqual((u["op"], u["collection"], u["doc_id"], u["if_version"]), ("update", "decisions", "d1", 4))
        self.assertEqual((u["data"]["status"], u["data"]["note"]), ("withdrawn", "no longer waiting in the session"))
        self.assertIn("done_at", u["data"])
        self.assertEqual(self.closed, [({"d1", "d2", "d3", "d4", "d5", "d6", "d7"}, {"d3", "d4", "d6"})])
        self.assertEqual(self.sent, [{"d1"}])  # an ask open again is now carded again
        self.assertEqual(self.failed, ["d2 read open with no version: has the get result changed?"])

    def test_a_card_replied_in_cmux_is_marked_done(self):
        updates = sweep.handle_gone([
            self.got("d1", {"status": "answered", "answer_kind": board.ELSEWHERE}, 3),
            self.got("d2", {"status": "answered", "answer_kind": "option"}, 3),   # the manager types it
        ])
        self.assertEqual([(u["doc_id"], u["if_version"], u["data"]["status"], u["data"]["note"]) for u in updates],
                         [("d1", 3, "done", "answered in the session")])
        self.assertEqual(self.sent, [{"d1"}])
        self.assertEqual(self.closed, [({"d1", "d2"}, set())])  # closed once a read sees it done

    def test_one_batch_at_most(self):
        results = [self.got(f"d{n}", {"status": "open"}, 1) for n in range(5)]
        self.assertEqual(len(sweep.handle_gone(results, room=3)), 3)

    def test_the_board_reads_get_each_gone_card(self):
        sweep.set_times(board=None, teams=time.time())
        self.addCleanup(sweep.set_times, board=None, teams=None)
        reads = sweep.reads_due(None)
        gone = [r for r in reads if r["kind"] == "gone-card"]
        self.assertEqual([(r["input"]["action"], r["input"]["doc_id"]) for r in gone], [("get", "d1")])
        self.assertEqual(os.path.basename(gone[0]["input"]["out_dir"]), "d1")  # one file per read
        board.gone_cards.assert_called_with(sweep.GONE_READS)
        self.assertEqual(len([r for r in reads if r["input"].get("collection") == "decisions"]), 2)

    def test_read_done_turns_the_reads_into_pinned_writes(self):
        sweep.set_times(board=None, teams=time.time())
        self.addCleanup(sweep.set_times, board=None, teams=None)
        reads = [r for r in sweep.reads_due(None) if r["input"].get("collection") == "decisions"]
        job = sweep.write_reads(reads)
        entries = []
        for n, r in enumerate(sweep.load(job, {})["reads"]):
            text = ""
            if r["kind"] == "gone-card":
                sweep.save(os.path.join(r["input"]["out_dir"], "decisions", "d1.json"), {"status": "open"})
                text = '1 document from collection "decisions" saved as JSON files under "x":\n- "d1"  80 bytes  version 7  "x"\n'
            entries += [
                {"timestamp": "2099-01-01T00:00:00Z", "message": {"content": [
                    {"type": "tool_use", "id": f"t{n}", "name": "ArtifactData", "input": r["input"]}]}},
                {"timestamp": "2099-01-01T00:00:01Z", "message": {"content": [
                    {"type": "tool_result", "tool_use_id": f"t{n}", "content": text}]}}]
        with mock.patch("sweep.poster_transcript", return_value=transcript(entries)):
            follow, controls, withdrawals = sweep.read_done(job, None)
        self.assertEqual((follow, controls), ([], []))
        self.assertEqual([(w["doc_id"], w["if_version"]) for w in withdrawals], [("d1", 7)])

    def test_a_gone_read_with_no_result_still_counts_as_read(self):
        sweep.set_times(board=None, teams=time.time())
        self.addCleanup(sweep.set_times, board=None, teams=None)
        job = sweep.write_reads([r for r in sweep.reads_due(None) if r["kind"] == "gone-card"])
        with mock.patch("sweep.poster_transcript", return_value=transcript([])):
            self.assertEqual(sweep.read_done(job, None), ([], [], []))
        self.assertEqual(self.closed, [({"d1"}, set())])


class Config(fixtures.TestCase):
    def tearDown(self):
        if os.path.exists(cmuxlib.CONFIG):
            os.remove(cmuxlib.CONFIG)

    def test_defaults_without_a_file(self):
        self.assertEqual(cmuxlib.config(), cmuxlib.DEFAULTS)
        self.assertEqual(str(cmuxlib.local_tz()), "Europe/London")

    def test_partial_file_keeps_the_rest(self):
        sweep.save(cmuxlib.CONFIG, {"tz": "Asia/Kolkata", "models": {"prod": ["claude-opus-5-5", "max"]}})
        cfg = cmuxlib.config()
        self.assertEqual(cfg["models"]["prod"], ["claude-opus-5-5", "max"])
        self.assertEqual(cfg["models"]["routine"], ["claude-opus-5-5", "medium"])
        self.assertEqual(cfg["board"], cmuxlib.DEFAULTS["board"])
        self.assertEqual(str(cmuxlib.local_tz()), "Asia/Kolkata")

    def test_board_off_hides_the_url(self):
        saved = board.BOARD_URL_FILE
        board.BOARD_URL_FILE = os.path.join(TMP, "board-url")
        try:
            with open(board.BOARD_URL_FILE, "w") as f:
                f.write("https://claude.ai/artifact/x\n")
            self.assertEqual(board.board_url(), "https://claude.ai/artifact/x")
            sweep.save(cmuxlib.CONFIG, {"board": {"enabled": False}})
            self.assertIsNone(board.board_url())
        finally:
            board.BOARD_URL_FILE = saved

    def test_bad_tz_falls_back(self):
        sweep.save(cmuxlib.CONFIG, {"tz": "Nowhere/Atall"})
        self.assertEqual(str(cmuxlib.local_tz()), "Europe/London")


class FinalReportLocalTime(fixtures.TestCase):
    """The 18:00 report follows config.json's time zone, not London's."""

    def setUp(self):
        self.saved = (sweep.now, sweep.run, sweep.wake, board.LOCAL_TZ, board.ME_GL, board.EPIC_GROUP,
                      board.VAULT_DAILY)
        self.woke = []
        sweep.run = lambda *a, **kw: ""
        sweep.wake = lambda key, line, session, rewake=False: self.woke.append(line)
        board.LOCAL_TZ, board.ME_GL, board.EPIC_GROUP, board.VAULT_DAILY = (
            ZoneInfo("America/New_York"), "me", "group", None)
        sweep.set_times(final=None)

    def tearDown(self):
        (sweep.now, sweep.run, sweep.wake, board.LOCAL_TZ, board.ME_GL, board.EPIC_GROUP,
         board.VAULT_DAILY) = self.saved

    def at(self, stamp):
        sweep.now = lambda: datetime.datetime.fromisoformat(stamp)
        sweep.script_pass("s", None)

    def test_not_due_at_18_london(self):
        self.at("2026-10-23T17:00:00+00:00")  # 18:00 in London, 13:00 in New York
        self.assertEqual(self.woke, [])

    def test_due_at_18_local(self):
        self.at("2026-10-23T22:00:00+00:00")  # 18:00 in New York
        self.assertEqual(self.woke, ["daily final-due 2026-10-23"])


def stamp(n):
    return f"2026-10-23T10:{n // 60:02d}:{n % 60:02d}Z"


def said(n, text):
    return {"type": "user", "timestamp": stamp(n), "message": {"role": "user", "content": text}}


def reply(n, *blocks, mid=None, model="claude-opus-5-5"):
    return {"type": "assistant", "timestamp": stamp(n),
            "message": {"id": mid or f"m{n}", "model": model, "content": list(blocks)}}


def result(n, tool_id, error=False):
    return {"type": "user", "timestamp": stamp(n), "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": tool_id, "content": "x", "is_error": error}]}}


def lines(entries):
    return [json.dumps(e) for e in entries]


def written(x):
    """Bytes as the poster writes them: JSON, non-ASCII escaped."""
    return len(json.dumps(x))


class AskTranscript(fixtures.TestCase):
    """The conversation a card carries for the page's Full context."""

    def session(self):
        return [
            said(0, "an older message"),
            reply(1, {"type": "text", "text": "old reply"}),
            said(2, "Ship the fix"),
            reply(3, {"type": "thinking", "thinking": "Check the branch first.", "signature": "s"}, mid="a"),
            reply(4, {"type": "text", "text": "Looking."}, mid="a"),
            reply(5, {"type": "tool_use", "id": "t1", "name": "Bash",
                      "input": {"command": "git status", "description": "Show working tree status"}}),
            result(6, "t1"),
            reply(7, {"type": "tool_use", "id": "t2", "name": "Read", "input": {"file_path": "/repo/a.py"}}),
            result(8, "t2", error=True),
            reply(9, {"type": "tool_use", "id": "t3", "name": "Workflow",
                      "input": {"description": "Review the diff", "model": "sonnet", "run_in_background": True}}),
            result(10, "t3"),
            {"type": "user", "timestamp": stamp(11), "isMeta": True,
             "message": {"role": "user", "content": "<system-reminder>not typed</system-reminder>"}},
            reply(12, {"type": "text", "text": "Merge it?"}),
        ]

    def test_from_the_last_typed_message_to_the_ask(self):
        rows, cut = board.ask_transcript(lines(self.session()))
        self.assertFalse(cut)
        self.assertEqual([r["role"] for r in rows], ["user", "assistant", "tool", "tool", "agent", "assistant"])
        self.assertEqual(rows[0], {"role": "user", "text": "Ship the fix", "at": stamp(2)})
        self.assertEqual(rows[1]["model"], "claude-opus-5-5")
        self.assertNotIn("thinking", json.dumps(rows))
        self.assertEqual((rows[2]["name"], rows[2]["status"], rows[2]["summary"]),
                         ("Bash", "done", "Show working tree status"))
        self.assertEqual((rows[3]["status"], rows[3]["summary"]), ("failed", "/repo/a.py"))
        self.assertEqual({k: rows[4][k] for k in ("name", "description", "model", "status")},
                         {"name": "Workflow", "description": "Review the diff", "model": "sonnet",
                          "status": "launched"})

    def test_a_question_ends_before_its_popup(self):
        entries = self.session()[:9] + [
            reply(9, {"type": "tool_use", "id": "q1", "name": "AskUserQuestion", "input": {"questions": []}}),
            reply(10, {"type": "text", "text": "after the popup"})]
        rows, _ = board.ask_transcript(lines(entries), stop_id="q1")
        self.assertEqual(rows[-1]["role"], "tool")
        self.assertNotIn("AskUserQuestion", [r.get("name") for r in rows])

    def test_cap_keeps_the_users_message(self):
        entries = [said(0, "Go")] + [reply(i, {"type": "text", "text": f"step {i}"}) for i in range(1, 61)]
        rows, cut = board.ask_transcript(lines(entries))
        self.assertTrue(cut)
        self.assertEqual(len(rows), board.CHAT_ROWS)
        self.assertEqual(rows[0]["text"], "Go")
        self.assertEqual((rows[1]["text"], rows[-1]["text"]), ("step 22", "step 60"))

    def test_size_cap(self):
        entries = [said(0, "Go")] + [reply(i, {"type": "text", "text": "y" * 5000}) for i in range(1, 40)]
        rows, cut = board.ask_transcript(lines(entries))
        self.assertTrue(cut)
        self.assertLessEqual(written(rows[:-1]), board.CHAT_BYTES)
        self.assertEqual(rows[0]["text"], "Go")
        self.assertTrue(all(written(r["text"]) <= board.CHAT_TEXT for r in rows))

    def test_the_latest_message_stays_whole_and_older_ones_are_cut(self):
        text = "\n".join(f"Line {i} of a long reply." for i in range(2000))
        entries = [said(0, "Go"), reply(1, {"type": "text", "text": text}),
                   reply(2, {"type": "text", "text": text}),
                   reply(3, {"type": "tool_use", "id": "t", "name": "Bash", "input": {"command": "ls"}})]
        rows, _ = board.ask_transcript(lines(entries))
        self.assertTrue(board.CHAT_TEXT * 0.99 < written(rows[1]["text"]) <= board.CHAT_TEXT)
        self.assertTrue(rows[1]["text"].endswith("…"))
        self.assertEqual(rows[2]["text"], text)
        self.assertEqual(rows[-1]["role"], "tool")  # rows after the latest message stay

    def test_a_long_message_of_the_users_is_cut_to_fit_before_the_ask(self):
        # Escaped, a control character takes 6 bytes and an emoji 12: the user's message
        # is cut to CHAT_TEXT bytes, so it still fits ahead of the whole ask.
        for char in ("\x1b", "😀"):
            ask = char * board.CHAT_TEXT
            entries = [said(0, char * board.CHAT_TEXT), reply(1, {"type": "text", "text": "y"}),
                       reply(2, {"type": "text", "text": ask})]
            rows, cut = board.ask_transcript(lines(entries))
            self.assertFalse(cut, repr(char))
            self.assertEqual(rows[0]["role"], "user")
            self.assertLessEqual(written(rows[0]["text"]), board.CHAT_TEXT)
            self.assertEqual([r["text"] for r in rows[1:]], ["y", ask])

    def test_the_latest_message_has_a_ceiling(self):
        for text in ("y" * board.CHAT_LATEST, "\x1b" * board.CHAT_LATEST, "😀" * board.CHAT_LATEST,
                     "a" * 140_000 + "\x1b" * 500_000):  # an escape-heavy end must not cost the prose
            rows, _ = board.ask_transcript(lines([said(0, "Go"), reply(1, {"type": "text", "text": text})]))
            self.assertTrue(board.CHAT_LATEST * 0.99 < written(rows[-1]["text"]) <= board.CHAT_LATEST, repr(text[-1]))
            self.assertTrue(rows[-1]["text"].endswith("…"))

    def test_the_latest_message_is_the_sessions_last_reply(self):
        ask = "z" * 20000
        rows, _ = board.cap_transcript([{"role": "user", "text": "Go", "at": stamp(0)},
                                        {"role": "assistant", "model": "m", "text": ask, "at": stamp(1)},
                                        {"role": "user", "text": "queued", "at": stamp(2)}], None)
        self.assertEqual([r["text"] for r in rows], ["Go", ask, "queued"])

    def test_rows_after_the_latest_message_take_none_of_the_budget(self):
        older = [{"role": "assistant", "model": "m", "text": "o" * 5000, "at": stamp(i)} for i in range(1, 4)]
        after = [{"role": "tool", "name": "Bash", "status": "done", "summary": "s" * 160, "at": stamp(9)}] * 30
        first = {"role": "user", "text": "Go", "at": stamp(0)}
        rows, cut = board.cap_transcript([first, *older, {"role": "assistant", "model": "m", "text": "Ask?", "at": stamp(5)}, *after], first)
        self.assertFalse(cut)
        self.assertEqual(len(rows), 35)

    def test_a_card_over_the_doc_limit_cuts_its_longest_message(self):
        ask = {"role": "assistant", "model": "m", "text": "z" * 140_000, "at": stamp(1)}
        doc = {"question": "Go?", "drafts": [{"label": "d", "text": "q" * 90_000}],
               "transcript": [{"role": "user", "text": "Go", "at": stamp(0)}, ask]}
        board.fit_doc(doc)
        self.assertLessEqual(len(json.dumps(doc, indent=1)), board.DOC_LIMIT)
        self.assertTrue(ask["text"].endswith("…"))
        self.assertEqual(doc["drafts"][0]["text"], "q" * 90_000)

    def test_a_whole_latest_message_is_scrubbed(self):
        fake = "glpat-" + "c" * 24
        rows, _ = board.ask_transcript(lines([said(0, "Go"), reply(1, {"type": "text", "text": "x" * 20000 + " " + fake})]))
        self.assertNotIn("cccc", rows[-1]["text"])
        self.assertTrue(rows[-1]["text"].startswith("x" * 20000))

    def test_secrets_are_scrubbed(self):
        fake = "x" * 24
        text = (f"token glpat-{fake} and ghp_{fake} sk-ant-{fake} xoxb-{fake} AKIA{'A' * 16} "
                f"password=hunter2 token: abc123 Authorization: Bearer {fake}\n"
                f"-----BEGIN RSA " f"PRIVATE KEY-----\n{fake}\n-----END RSA PRIVATE KEY-----")
        entries = [said(0, text), reply(1, {"type": "tool_use", "id": "t", "name": "Bash",
                                             "input": {"command": f"curl -H 'PRIVATE-TOKEN: glpat-{fake}' x"}})]
        rows, _ = board.ask_transcript(lines(entries))
        flat = json.dumps(rows)
        self.assertNotIn(fake, flat)
        self.assertNotIn("hunter2", flat)
        self.assertNotIn("abc123", flat)
        self.assertIn("password=[redacted]", rows[0]["text"])
        self.assertEqual(rows[1]["status"], "running")

    def test_a_typed_slash_command_starts_the_conversation(self):
        skill = said(1, "<command-message>deliver</command-message>\n<command-name>/deliver</command-name>\n"
                        "<command-args>webapp&92</command-args>")
        clear = said(3, "<command-name>/clear</command-name>\n<command-message>clear</command-message>\n"
                        "<command-args></command-args>")
        entries = [said(0, "older"), skill, reply(2, {"type": "text", "text": "On it."}), clear,
                   reply(4, {"type": "text", "text": "Ask?"})]
        rows, cut = board.ask_transcript(lines(entries))
        self.assertFalse(cut)
        self.assertEqual([r["text"] for r in rows], ["/deliver webapp&92", "On it.", "Ask?"])
        bare = [said(0, "<command-message>manager</command-message>\n<command-name>/manager</command-name>"),
                reply(1, {"type": "text", "text": "Roll call."})]
        self.assertEqual(board.ask_transcript(lines(bare))[0][0]["text"], "/manager")
        self.assertEqual(board.read_transcript(lines(entries))[0], [(stamp(0), "older")])

    def test_tool_summary_scrubs_before_the_cut(self):
        token = "glpat-" + "a" * 20
        command = "x" * 112 + " " + token + " tail"
        summary = board.tool_summary("Bash", {"command": command})
        self.assertNotIn("glpat-aaaa", summary)
        self.assertNotIn("aaaa", summary)

    def test_a_queued_prompt_delivered_again_counts_once(self):
        queued = {"type": "attachment", "timestamp": stamp(1), "attachment": {
            "type": "queued_command", "commandMode": "prompt", "origin": {"kind": "human"},
            "prompt": "Also fix the README", "timestamp": stamp(1)}}
        entries = [said(0, "Go"), reply(1, {"type": "text", "text": "Working."}), queued,
                   said(30, "Also fix the README."), reply(31, {"type": "text", "text": "Done."})]
        rows, _ = board.ask_transcript(lines(entries))
        users = [r for r in rows if r["role"] == "user"]
        self.assertEqual([(r["text"], r["at"]) for r in users], [("Also fix the README.", stamp(30))])
        self.assertEqual(rows[0]["text"], "Also fix the README.")

    def test_agent_status_from_its_result_without_the_flag(self):
        started = {"type": "user", "timestamp": stamp(2), "toolUseResult": {"status": "async_launched"},
                   "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "a1",
                               "content": [{"type": "text", "text": "Async agent launched successfully. agentId: x1"}]}]}}
        entries = [said(0, "Go"),
                   reply(1, {"type": "tool_use", "id": "a1", "name": "Agent", "input": {"description": "Scan"}}),
                   started,
                   reply(3, {"type": "tool_use", "id": "a2", "name": "Agent", "input": {"description": "Read"}}),
                   result(4, "a2"),
                   reply(5, {"type": "text", "text": "Ask?"})]
        rows, _ = board.ask_transcript(lines(entries))
        self.assertEqual([r["status"] for r in rows if r["role"] == "agent"], ["launched", "done"])

    def test_thinking_never_shows(self):
        entries = [said(0, "Go"),
                   {"type": "assistant", "timestamp": stamp(1), "uuid": "u1", "message": {"model": "m", "content": [
                       {"type": "thinking", "thinking": "Plan it."}]}},
                   {"type": "assistant", "timestamp": stamp(2), "uuid": "u2", "message": {"model": "m", "content": [
                       {"type": "thinking", "thinking": "The password is hunter2."},
                       {"type": "tool_use", "id": "t", "name": "Bash", "input": {"command": "ls"}}]}},
                   {"type": "assistant", "timestamp": stamp(3), "uuid": "u3", "message": {"model": "m", "content": [
                       {"type": "thinking", "thinking": "Say it."}, {"type": "text", "text": "Done."}]}}]
        rows, _ = board.ask_transcript(lines(entries))
        self.assertEqual([(r["role"], r.get("text")) for r in rows],
                         [("user", "Go"), ("tool", None), ("assistant", "Done.")])
        self.assertNotIn("hunter2", json.dumps(rows))
        self.assertNotIn("thinking", json.dumps(rows))

    def test_a_popup_answer_note_holds_only_the_answer(self):
        entries = [said(0, "Go"),
                   reply(1, {"type": "tool_use", "id": "q1", "name": "AskUserQuestion", "input": {"questions": []}},
                         {"type": "tool_use", "id": "b1", "name": "Bash", "input": {"command": "cat ~/.netrc"}}),
                   {"type": "user", "timestamp": stamp(2), "message": {"role": "user", "content": [
                       {"type": "tool_result", "tool_use_id": "b1", "content": "machine x login jane.doe@example.com"},
                       {"type": "tool_result", "tool_use_id": "q1", "content": 'User has answered: "Q"="Yes"'}]}},
                   reply(3, {"type": "text", "text": "Ok."})]
        rows, _ = board.ask_transcript(lines(entries))
        self.assertEqual((rows[0]["role"], rows[0]["text"]), ("note", 'User has answered: "Q"="Yes"'))
        self.assertNotIn("jane.doe", json.dumps(rows))

    def test_tool_summaries_hold_no_personal_data(self):
        for name, inp in (("mcp__claude_ai_Microsoft_365__outlook_email_search", {"query": "from:jane.doe@example.com"}),
                          ("mcp__claude_ai_Microsoft_365__search_people", {"query": "Jane Doe"}),
                          ("mcp__claude_ai_Microsoft_365__sharepoint_search", {"path": "/sites/Client/x"}),
                          ("mcp__claude_ai_Gitlab_com__save_note", {"description": "personal info"}),
                          ("mcp__claude-in-chrome__navigate", {"url": "https://bank.example/account?id=123"}),
                          ("WebSearch", {"query": "Jane Doe salary"})):
            self.assertEqual(board.tool_summary(name, inp), "", name)
        self.assertEqual(board.tool_summary("WebFetch", {"url": "https://user:pw@docs.example.com/a?q=1"}),
                         "docs.example.com")

    def queued(self, n, text):
        return {"type": "attachment", "timestamp": stamp(n), "attachment": {
            "type": "queued_command", "commandMode": "prompt", "origin": {"kind": "human"},
            "prompt": text, "timestamp": stamp(n)}}

    def mid_turn(self, n, tool_id, text):
        wrapped = (f"ok\nThe user sent a new message while you were working:\n{text}\n\n"
                   "This is how Claude Code surfaces messages")
        return {"type": "user", "timestamp": stamp(n), "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": tool_id, "content": wrapped}]}}

    def test_a_queued_prompt_delivered_mid_turn_keeps_the_start(self):
        entries = [said(0, "start work"),
                   reply(1, {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ls"}}),
                   self.queued(2, "also check the logs"),
                   self.mid_turn(3, "t1", "also check the logs"),
                   reply(4, {"type": "text", "text": "Checking."})]
        rows, cut = board.ask_transcript(lines(entries))
        self.assertFalse(cut)
        self.assertEqual(rows[0]["text"], "start work")
        self.assertEqual([r["text"] for r in rows if r["role"] == "user"], ["start work", "also check the logs"])

    def test_every_queued_prompt_counts_once(self):
        entries = [said(0, "Go"),
                   reply(1, {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ls"}}),
                   self.queued(2, "first queued prompt"), self.queued(3, "second queued prompt"),
                   self.mid_turn(4, "t1", "first queued prompt"),
                   said(5, "second queued prompt"), reply(6, {"type": "text", "text": "Both."})]
        rows, _ = board.ask_transcript(lines(entries))
        users = [r["text"] for r in rows if r["role"] == "user"]
        self.assertEqual(users, ["second queued prompt"])
        rows, _ = board.ask_transcript(lines(entries), start_at=0)
        users = [r["text"] for r in rows if r["role"] == "user"]
        self.assertEqual(users, ["Go", "first queued prompt", "second queued prompt"])

    def test_a_finished_agent_is_not_launched(self):
        report = [{"type": "text", "text": "Done, two files changed.\nagentId: a1b2 (for resuming)"}]
        sync = {"type": "user", "timestamp": stamp(2), "toolUseResult": {"status": "completed"},
                "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "a1", "content": report}]}}
        bare = {"type": "user", "timestamp": stamp(4),
                "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "a2", "content": report}]}}
        entries = [said(0, "Go"),
                   reply(1, {"type": "tool_use", "id": "a1", "name": "Agent", "input": {"description": "Fix"}}), sync,
                   reply(3, {"type": "tool_use", "id": "a2", "name": "Agent", "input": {"description": "Fix"}}), bare]
        rows, _ = board.ask_transcript(lines(entries))
        self.assertEqual([r["status"] for r in rows if r["role"] == "agent"], ["done", "done"])

    def test_a_null_text_block_is_skipped(self):
        entries = [said(0, "Go"), reply(1, {"type": "text", "text": None}, {"type": "text", "text": "Ask?"}),
                   {"type": "user", "timestamp": stamp(2), "message": {"role": "user", "content": [
                       {"type": "text", "text": None}, {"type": "text", "text": "More"}]}}]
        rows, _ = board.ask_transcript(lines(entries))
        self.assertEqual([r["text"] for r in rows], ["More"])
        self.assertEqual(board.block_text([{"type": "text", "text": None}]), "")

    def test_starts_where_the_text_ask_is_keyed(self):
        agent = said(2, "[cmux agent message] from Board poster: card posted")
        agent["uuid"] = "u-agent"
        entries = [said(0, "Ship it"), reply(1, {"type": "text", "text": "Shipped."}), agent,
                   reply(3, {"type": "text", "text": "Noted the card."}),
                   {"type": "system", "subtype": "turn_duration", "timestamp": stamp(4)}]
        saved = board.user_typed
        board.user_typed = lambda lines: False
        try:
            ask = board.open_ask("s", ended_ok=True, lines=lines(entries))
        finally:
            board.user_typed = saved
        self.assertEqual((ask[0], ask[1], ask[4]), ("text", "u-agent", 2))
        for start in (ask[4], None):
            rows, cut = board.ask_transcript(lines(entries), start_at=start)
            self.assertFalse(cut)
            self.assertEqual([(r["role"], r.get("label"), r["text"]) for r in rows],
                             [("note", "Message from another session", "from Board poster: card posted"),
                              ("assistant", None, "Noted the card.")])

    def test_a_bare_housekeeping_command_is_no_input(self):
        entries = [said(0, "Go"), said(1, "/compact"), reply(2, {"type": "text", "text": "Ask?"})]
        rows, _ = board.ask_transcript(lines(entries))
        self.assertEqual(rows[0]["text"], "Go")

    def test_an_interrupt_is_no_start(self):
        interrupt = said(2, "[Request interrupted by user]")
        interrupt["uuid"] = "u-int"
        entries = [said(0, "Ship it"), reply(1, {"type": "text", "text": "Shipping."}), interrupt,
                   reply(3, {"type": "text", "text": "Stopped."}),
                   {"type": "system", "subtype": "turn_duration", "timestamp": stamp(4)}]
        saved = board.user_typed
        board.user_typed = lambda lines: False
        try:
            ask = board.open_ask("s", ended_ok=True, lines=lines(entries))
        finally:
            board.user_typed = saved
        self.assertEqual((ask[1], ask[4]), ("u-int", 2))  # the card is keyed as before
        rows, cut = board.ask_transcript(lines(entries), start_at=ask[4])
        self.assertFalse(cut)
        self.assertEqual(rows[0], {"role": "user", "text": "Ship it", "at": stamp(0)})

    def test_another_sessions_message_and_a_popup_answer_are_notes(self):
        handback = said(0, 'Another Claude session sent a message:\n<agent-message from="a1">\nReview done.\n</agent-message>')
        rows, _ = board.ask_transcript(lines([handback, reply(1, {"type": "text", "text": "Read it."})]))
        self.assertEqual((rows[0]["role"], rows[0]["label"], rows[0]["text"]),
                         ("note", "Message from another session", "Review done."))
        answer = {"type": "user", "timestamp": stamp(2), "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "q1", "content": 'User has answered: "Merge?"="Yes"'}]}}
        entries = [said(0, "Go"), reply(1, {"type": "tool_use", "id": "q1", "name": "AskUserQuestion",
                                             "input": {"questions": []}}), answer,
                   reply(3, {"type": "text", "text": "Merging."})]
        rows, _ = board.ask_transcript(lines(entries))
        self.assertEqual((rows[0]["role"], rows[0]["label"], rows[0]["text"]),
                         ("note", "Popup answer", 'User has answered: "Merge?"="Yes"'))

    def test_an_odd_tool_call_keeps_the_conversation(self):
        for name, inp in (("WebFetch", {"url": "http://[::1"}), ("Bash", {"description": ["x"]}),
                          ("Read", {"file_path": 5}), ("Grep", {"pattern": None}), ("Bash", {"command": 7})):
            self.assertEqual(board.tool_summary(name, inp), "", name)
        entries = [said(0, "Go"), reply(1, {"type": "tool_use", "id": "t", "name": "WebFetch", "input": {"url": "http://[::1"}}),
                   reply(2, {"type": "text", "text": "Ask?"})]
        rows, _ = board.ask_transcript(lines(entries))
        self.assertEqual([r["role"] for r in rows], ["user", "tool", "assistant"])

    def test_the_start_walks_back_past_every_marker(self):
        entries = [said(0, "Ship it"), said(1, "[Request interrupted by user]"),
                   said(2, "[Request interrupted by user for tool use]"), reply(3, {"type": "text", "text": "Stopped."})]
        rows, _ = board.ask_transcript(lines(entries), start_at=2)
        self.assertEqual(rows[0]["text"], "Ship it")

    def test_an_unknown_tool_shows_only_its_name(self):
        inp = {"to": ["jane.doe@example.org"], "subject": "Contract", "body": "Dear Jane, the figures"}
        self.assertEqual(board.tool_summary("mcp__claude_ai_Microsoft_365__outlook_send_mail", inp), "")
        entries = [said(0, "Go"), reply(1, {"type": "tool_use", "id": "t", "name": "outlook_send_mail", "input": inp})]
        rows, _ = board.ask_transcript(lines(entries))
        self.assertNotIn("jane", json.dumps(rows))
        self.assertEqual((rows[1]["name"], rows[1]["summary"]), ("outlook_send_mail", ""))

    def test_no_typed_message_in_sight_counts_as_cut(self):
        rows, cut = board.ask_transcript(lines([reply(1, {"type": "text", "text": "hi"})]))
        self.assertEqual((len(rows), cut), (1, True))


class Scrub(fixtures.TestCase):
    def test_secret_keys(self):
        v = "s3cr3tVal"
        for text in (f"AZURE_CLIENT_SECRET={v}", f"GITLAB_TOKEN={v}", f"DB_PASSWORD={v}", f"ARM_ACCESS_KEY={v}",
                     f"client_secret: {v}", f"DefaultEndpointsProtocol=https;Account" f"Key={v}==;EndpointSuffix=x",
                     f'{{"password": "{v} with space"}}', f"az login --password {v}", f"glab auth --token {v}",
                     f"export api-key='{v}'", f"https://user:{v}@example.com/repo.git"):
            self.assertNotIn(v, board.scrub(text), text)

    def test_prose_stays(self):
        # Strict: the word after "name:" or "name is" goes whatever it is, so only prose
        # without such a separator is kept.
        for text in ("Rotate the client secret next week", "max tokens per call", "password reset flow works",
                     "Use bearer authentication", "Use bearer tokens", "Pass --token auto",
                     "pwd: /home/x/proj2", "echo $PWD", "--token $GITLAB_TOKEN", "--password-stdin",
                     "git push -u origin main", "mkdir -p /tmp/x",
                     "The GitLab token is expiring Friday. Should I rotate it now?",
                     "Which secret is the one I should rotate first?", "the function signature: foo(a, b)",
                     "key: app", "ssh://git@github.com/x.git", "Authorization is required for this call"):
            self.assertEqual(board.scrub(text), text)
        self.assertEqual(board.scrub("Token: the PAT expires Friday\nNext line"), "Token: [redacted]\nNext line")

    def test_every_value_after_a_secret_name_goes(self):
        for text, v in (("token: Zx9fQ2", "Zx9fQ2"), ("Bearer " + "q" * 24, "q" * 24),
                        ("--token abcDEFghij", "abcDEFghij"), ("secret: " + "k" * 30, "k" * 30)):
            self.assertNotIn(v, board.scrub(text), text)

    def test_plain_word_passwords_are_redacted(self):
        for text, v in (("DB_PASSWORD=correcthorse", "correcthorse"), ("PGPASSWORD=postgres psql -h db", "postgres"),
                        ('{"password": "correct horse battery staple"}', "correct horse"),
                        ("--password hunter", "hunter"), ("client_secret=abcdefghijklmnopqrs", "abcdefghijklmnopqrs"),
                        ('password="a b"', "a b"), ("pwd=hunter", "hunter"), ("token:auto", "auto"),
                        ("Authorization: Bearer correcthorse", "correcthorse"),
                        ("Authorization: Basic dXNlcjpwYXNz", "dXNlcjpwYXNz"), ("authorization: hunter", "hunter"),
                        ('curl -H "Authorization: Bearer correcthorse" https://x', "correcthorse"),
                        ("curl -H 'Authorization: token hunter' x", "hunter"),
                        ('{"pwd": "hunter"}', "hunter"), ("pwd = hunter", "hunter")):
            self.assertNotIn(v, board.scrub(text), text)

    def test_review_leaks(self):
        cases = (
            # finding 3 (Authorization), 4 (escaped JSON), 5 (names), 6 (markdown), 7 (URL, CLI), 8 (values), 10
            ('"Authorization": "Basic dXNlcjpwYXNz"', "dXNlcjpwYXNz"),
            ("headers={'Authorization': 'Bearer abcdefghij'}", "abcdefghij"),
            ('Authorization = "Bearer   xyz123"', "xyz123"), ("authorization:Basic dXNlcjpwYXNz", "dXNlcjpwYXNz"),
            ("Authorization: Bearer abc.def", "abc.def"), ("Proxy-Authorization: Basic dXNlcjpwYXNz", "dXNlcjpwYXNz"),
            ('-H "Authorization: Basic dXNlcjpwYXNz"', "dXNlcjpwYXNz"), ("Authorization: token abc123def", "abc123def"),
            ('curl -d "{\\"password\\": \\"hunter2\\"}" https://x', "hunter2"),
            ("SECRET_KEY=abc123", "abc123"), ("DJANGO_SECRET_KEY=abc123", "abc123"),
            ("JWT_SECRET_KEY: Abc12345", "Abc12345"), ("SECRET_KEY_BASE=abc", "=abc"), ("DB_PASS=s3cretvalue", "s3cret"),
            ("passphrase: Abcdefg1", "Abcdefg1"), ("credential=hunter2abc", "hunter2abc"),
            ("credentials: hunter2abc", "hunter2abc"), ("session_key=ABCdef123", "ABCdef"),
            ("signing_key=ABCdef123", "ABCdef"), ("encryption_key: ABCdef123", "ABCdef"),
            ("master_key: ABCdef123", "ABCdef"), ("PRIVATE_KEY=abc123", "abc123"), ("pass: hunter2abc", "hunter2abc"),
            ("**Password:** hunter2", "hunter2"), ("**DB_PASSWORD**: hunter2", "hunter2"),
            ("| DB_PASSWORD | hunter2 |", "hunter2"), ("<password>hunter2</password>", "hunter2"),
            ("The password is `hunter2`", "hunter2"), ("password is hunter2abc", "hunter2abc"),
            ("password -> hunter2abc", "hunter2abc"), ("password - hunter2abc", "hunter2abc"),
            ("PASSWORD = hunter2", "hunter2"), ("password:\nAbc12345", "Abc12345"), ('"password":\n"hunter2"', "hunter2"),
            ("password: changeme", "changeme"), ("password: letmein", "letmein"),
            ("password: correcthorse", "correcthorse"), ("token: abcdefghijklmnop", "abcdefghijklmnop"),
            ('PWD: "hunter2"', "hunter2"), ('{"pwd": "hunter2"}', "hunter2"),
            ("redis://:hunter2@host:6379", "hunter2"), ("https://user:p@ss@host/path", "p@ss"),
            ("https://acct.blob.core.windows.net/c?sv=2021-08-06&sig=abcDEF123%2Bxyz%3D", "abcDEF"),
            ("https://x/cb?token=abcdef&key=zyxw", "abcdef"), ("https://x/cb?key=zyxwvu", "zyxwvu"),
            ("curl -u admin:hunter2 https://x", "hunter2"), ("curl --user admin:hunter2 https://x", "hunter2"),
            ("mysql -u root -phunter2 db", "hunter2"), ("mysql -u root -p hunter2", "hunter2"),
            ("sshpass -p hunter2 ssh host", "hunter2"), ("docker login -p hunter2abc", "hunter2abc"),
            ("docker login --password hunter2abc", "hunter2abc"), ("--password=hunter2", "hunter2"),
            ('password=f"hunter2"', "hunter2"), ("PASSWORD=Pa;ss&w0rd", "w0rd"),
            ('{"password": "hun\\"ter2"}', "ter2"), ('password: "unterminated hunter2', "hunter2"),
            ("password: 'it's hunter2'", "hunter2"), ("Server=x;User Id=sa;Password=hunter2;", "hunter2"),
            ("Cookie: session=abcdef1234", "abcdef1234"), ("x-api-key: abcdef123456", "abcdef123456"),
            ("Log in with password hunter2abc", "hunter2abc"),
            ("eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abc", "eyJzdWIi"),
            ("glpat_abcdefghijklmnopqrst", "abcdefghij"),
            # an unquoted value runs to the end of the line, an empty quoted one takes it too
            ("password: correct horse battery staple", "horse battery staple"), ("password = hunter 2", "2"),
            ('password="" hunter2', "hunter2"), ("| DB_PASSWORD | hunter 2 |", "2"),
            # fifth review
            ("Authorization: abc123def456ghi (expires Friday)", "abc123def456ghi"),
            ("| Authorization | abc123def456ghi | header |", "abc123def456ghi"),
            ("HTTP_AUTHORIZATION=abc123def456 rest", "abc123def456"),
            ('{"name": "DB_PASSWORD", "value": "hunter2xyz"}', "hunter2xyz"),
            ("- name: DB_PASSWORD\n  value: hunter2xyz", "hunter2xyz"),
            ('[{"name": "API_KEY", "slotSetting": false, "value": "abc123xyz"}]', "abc123xyz"),
            ('<add key="ApiKey" value="abc123secret" />', "abc123secret"),
            ('{"key": "password", "value": "hunter2xyz"}', "hunter2xyz"),
            ("license_key: abcdef1234567890", "abcdef1234567890"), ("LICENSE_KEY: abcdef1234567890", "abcdef12"),
            ("NEW_RELIC_LICENSE_KEY: abcdef1234567890", "abcdef12"), ("x-functions-key: abcdef123456", "abcdef12"),
            ("Ocp-Apim-Subscription-Key: abcdef123456", "abcdef12"), ("subscription_key: abcdef", "abcdef"),
            ("password: |\n  hunter2xyz\n  second line", "hunter2xyz"), ("token: >-\n  abcdef123456", "abcdef12"),
            ("  creds:\n    password: |+\n      hunter2xyz\n\n      more", "more"),
            ("valkey-cli -a hunter2xyz --no-auth-warning ping", "hunter2xyz"),
            ("redis-cli -a hunter2xyz ping", "hunter2xyz"), ("redis-cli --pass hunter2xyz", "hunter2xyz"),
            ("requirepass hunter2xyz", "hunter2xyz"), ("masterauth changeme", "changeme"),
            ('CONFIG SET requirepass "hunter2xyz"', "hunter2xyz"),
            ("...?X-Amz-Algorithm=AWS4&X-Amz-Signature=abcdef0123456789abcdef", "abcdef0123"),
            ("https://x/o?signature=abcdef0123456789", "abcdef0123"), ("X-Goog-Signature: abcdef", "abcdef"),
            ("Signature=abcdef", "abcdef"), ("npm_abcdefghijklmnopqrstuvwxyz0123456789", "abcdefghij"),
            ("AIzaSyAbcdefghijklmnopqrstuvwxyz0123456", "Abcdefghij"),
            ("https://abcdefghij123456@github.com/x.git", "abcdefghij123456"),
            ("The password is `changeme`", "changeme"))
        for text, v in cases:
            self.assertNotIn(v, board.scrub(text), text)

    def test_the_lines_after_a_block_scalar_stay_outside_it(self):
        self.assertEqual(board.scrub("password: |\n  hunter2xyz\nnext: ok"), "password: [redacted]\nnext: ok")

    def test_a_text_card_is_scrubbed_before_its_cut(self):
        key = ("-----BEGIN RSA " "PRIVATE KEY-----\n" + "MIIEpAIBAAKCAQEA1234abcdEFGH" * 120
               + "\n-----END RSA PRIVATE KEY-----")
        for body, v in (("Here is the key:\n" + key, "MIIEpAIBAAKCAQEA"), ("The token is glpat-" + "a" * 3000, "aaaa")):
            doc = next(iter(board.ask_cards("ws:1", "", "T", ("text", "k", body, None, None)).values()))
            self.assertNotIn(v, board.scrub_card(doc)["context"])

    def test_long_runs_scrub_in_linear_time(self):
        for run in ("a-" * 30000, "a." * 30000, "token-" * 10000, "x.secret" * 7500, "https://" + "a-" * 30000,
                    "token: " * 8000, 'password="' * 20000, "login " * 10000, "mysql -u " * 8000, "password " * 8000,
                    "name: a " * 8000, 'key="password" ' * 4000, "token: |\n" * 10000, "requirepass " * 6000,
                    "https://a@" * 6000, "name: password " * 4000):
            began = time.monotonic()
            board.scrub(run)
            self.assertLess(time.monotonic() - began, 0.5, run[:20])

    def test_a_token_across_the_cap_does_not_leak(self):
        token = "glpat-" + "c" * 20
        cut = board.scrub("x" * (board.CHAT_TEXT - 10) + token, board.CHAT_TEXT)
        self.assertNotIn("cccc", cut)


class CardScrub(fixtures.TestCase):
    def setUp(self):
        self.saved = board.CARDED, board.open_asks
        board.CARDED = os.path.join(TMP, "carded.json")

    def tearDown(self):
        board.CARDED, board.open_asks = self.saved

    def test_a_text_ask_context_is_scrubbed(self):
        token = "glpat-" + "b" * 20
        body = "Pushed with " + token + " and done.\n\n" + "x" * 2000

        def asks(rows, tails=None, held=None, answered=None):
            tails["workspace:5"] = lines([said(0, "Go"), reply(1, {"type": "text", "text": body})])
            return [("workspace:5", {"title": "Web", "session": "s"}, ("text", "k1", body, stamp(1), 0))]
        board.open_asks = asks
        writes, _ = board.card_questions({})
        with open(writes[0]["file_path"]) as f:
            doc = json.load(f)
        self.assertNotIn(token, json.dumps(doc))
        self.assertIn("[redacted]", doc["context"])
        self.assertEqual(len(doc["context"]), len(board.scrub(body[-3000:])))
        self.assertEqual(doc["transcript"][0]["text"], "Go")

    def test_labels_match_and_tabs_share_one_transcript(self):
        token = "glpat-" + "d" * 20
        q1 = {"question": "How?", "options": [
            {"label": "Pass --token auto (Recommended)", "description": "d", "preview": "x"},
            {"label": f"Use {token}", "description": "d", "preview": "y"}]}
        q2 = {"question": "Then?", "options": [{"label": "Merge"}]}

        def asks(rows, tails=None, held=None, answered=None):
            tails["workspace:6"] = lines([said(0, "Go"), reply(1, {"type": "tool_use", "id": "q", "name": "AskUserQuestion",
                                                                   "input": {"questions": [q1, q2]}})])
            return [("workspace:6", {"title": "Web", "session": "s"},
                     ("question", "q", {"questions": [q1, q2]}, stamp(1), 0))]
        board.open_asks = asks
        writes, _ = board.card_questions({})
        docs = []
        for w in writes:
            with open(w["file_path"]) as f:
                docs.append(json.load(f))
        first, second = docs
        self.assertEqual(first["will_type"], "Pass --token auto (Recommended)")
        self.assertEqual(first["will_type"], first["options"][0])
        self.assertEqual([d["label"] for d in first["drafts"]], first["options"])
        self.assertNotIn(token, json.dumps(docs))
        self.assertEqual(first["transcript"][0]["text"], "Go")
        self.assertNotIn("transcript", second)
        self.assertEqual(second["transcript_from"], writes[0]["doc_id"])
        self.assertEqual(first["will_type_index"], 1)

    def test_a_redacted_label_keeps_its_number(self):
        q = {"question": "Which?", "options": [{"label": "Keep it"},
                                               {"label": "Use token=abc123XYZ (Recommended)"}]}

        def asks(rows, tails=None, held=None, answered=None):
            tails["workspace:7"] = lines([said(0, "Go")])
            return [("workspace:7", {"title": "Web", "session": "s"}, ("question", "q", {"questions": [q]}, stamp(1), 0))]
        board.open_asks = asks
        writes, _ = board.card_questions({})
        with open(writes[0]["file_path"]) as f:
            doc = json.load(f)
        self.assertNotIn("abc123XYZ", json.dumps(doc))
        self.assertEqual(doc["will_type"], "Use token=[redacted] (option 2)")
        self.assertEqual(doc["will_type_index"], 2)
        self.assertEqual(doc["options"][doc["will_type_index"] - 1], doc["will_type"])

    def test_scrubbed_labels_stay_apart(self):
        q = {"question": "Rotate?", "options": [{"label": "Token: rotate now (Recommended)", "preview": "a"},
                                                {"label": "Token: rotate after release", "preview": "b"},
                                                {"label": "Leave it"}]}

        def asks(rows, tails=None, held=None, answered=None):
            tails["workspace:8"] = lines([said(0, "Go")])
            return [("workspace:8", {"title": "Web", "session": "s"}, ("question", "q", {"questions": [q]}, stamp(1), 0))]
        board.open_asks = asks
        writes, _ = board.card_questions({})
        with open(writes[0]["file_path"]) as f:
            doc = json.load(f)
        self.assertEqual(doc["options"], ["Token: [redacted] (option 1)", "Token: [redacted] (option 2)", "Leave it"])
        self.assertEqual((doc["will_type"], doc["recommendation"]), (doc["options"][0], doc["options"][0]))
        self.assertEqual([d["label"] for d in doc["drafts"]], doc["options"][:2])

    def test_show_done_sweep_keeps_a_first_tab_a_later_tab_points_at(self):
        with open(os.path.join(os.path.dirname(board.__file__), "..", "references", "board.md")) as f:
            sweep = next(p for p in f.read().split("\n- **") if p.startswith("Show done sweep:**"))
        self.assertIn("`transcript_from`", sweep)

if __name__ == "__main__":
    unittest.main()
