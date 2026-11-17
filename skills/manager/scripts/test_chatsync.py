"""Tests for the steps chatsync carries into board chat: the tool and agent calls the
manager made before each reply, report and self-written reply."""
import contextlib
import io
import json
import os
import re
import time
import unittest
import uuid
from unittest import mock

import fixtures
from fixtures import said, stamp, typed, write_transcript
import board

CID = "c20261027100000-ab12"


def call(tool_id, name, inp, at):
    return {"type": "assistant", "uuid": str(uuid.uuid4()), "timestamp": stamp(at),
            "message": {"id": str(uuid.uuid4()), "role": "assistant", "content": [
                {"type": "tool_use", "id": tool_id, "name": name, "input": inp}]}}


def result(tool_id, at, error=False):
    return {"type": "user", "uuid": str(uuid.uuid4()), "timestamp": stamp(at),
            "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": tool_id, "content": "ok", "is_error": error}]}}


def bash(tool_id, description, at, error=False):
    return [call(tool_id, "Bash", {"command": "true", "description": description}, at), result(tool_id, at + 1, error)]


class Chatsync(fixtures.TestCase):
    def setUp(self):
        self.t0 = time.time() - 3600
        self.cursor = os.path.join(fixtures.ROOT, "chatsync-cursor.json")
        self.addCleanup(lambda: os.path.exists(self.cursor) and os.remove(self.cursor))

    def sync(self, entries, since=True):
        """{doc id: doc} from one chatsync run over ENTRIES."""
        path = write_transcript("manager-" + str(uuid.uuid4()), entries)
        args = ["board.py", "chatsync", "--transcript", path, "--cursor-out", self.cursor]
        if since:
            args += ["--since", stamp(self.t0 - 60)]
        out = io.StringIO()
        with mock.patch("sys.argv", args), mock.patch.object(board, "CHATSYNC_CURSOR", self.cursor), \
                contextlib.redirect_stdout(out):
            board.chatsync()
        docs = {}
        for line in out.getvalue().splitlines():
            if line.startswith("["):
                for w in json.loads(line):
                    with open(w["file_path"]) as f:
                        docs[w["doc_id"]] = json.load(f)
        return docs

    def names(self, doc):
        return [(s["name"], s.get("summary") or s.get("description"), s["status"]) for s in doc.get("steps", [])]

    def test_a_terminal_reply_carries_the_calls_made_after_the_message(self):
        t = self.t0
        docs = self.sync([*bash("b0", "before the message", t), typed("check the board", t + 10),
                          *bash("b1", "read the roll call", t + 20), *bash("b2", "list chat", t + 30, error=True),
                          said("All quiet.", t + 40)])
        reply = next(d for k, d in docs.items() if k.endswith("-r"))
        self.assertEqual(self.names(reply), [("Bash", "read the roll call", "done"), ("Bash", "list chat", "failed")])
        self.assertNotIn("steps_truncated", reply)
        user = next(d for k, d in docs.items() if k.startswith("t") and not k.endswith("-r"))
        self.assertNotIn("steps", user)

    def test_a_reply_with_no_calls_has_no_steps_field(self):
        docs = self.sync([typed("hi", self.t0), said("Hello.", self.t0 + 5)])
        self.assertNotIn("steps", next(d for k, d in docs.items() if k.endswith("-r")))

    def test_a_report_carries_its_turns_calls(self):
        t = self.t0
        docs = self.sync([typed("watch", t), said("Watching.", t + 5),
                          {"type": "user", "timestamp": stamp(t + 100), "message": {"role": "user",
                           "content": "<task-notification>watch event</task-notification>"}},
                          *bash("b1", "roll call", t + 110), said("R" * 200, t + 120)])
        report = next(d for k, d in docs.items() if k.startswith("m"))
        self.assertEqual(self.names(report), [("Bash", "roll call", "done")])

    def test_only_the_last_calls_go_and_the_cut_is_marked(self):
        t = self.t0
        calls = [e for n in range(board.STEPS_MAX + 5) for e in bash(f"b{n}", f"step {n}", t + 10 + 2 * n)]
        docs = self.sync([typed("go", t), *calls, said("Done.", t + 500)])
        reply = next(d for k, d in docs.items() if k.endswith("-r"))
        self.assertEqual(len(reply["steps"]), board.STEPS_MAX)
        self.assertEqual(reply["steps"][-1]["summary"], f"step {board.STEPS_MAX + 4}")
        self.assertTrue(reply["steps_truncated"])

    def test_a_secret_in_a_command_is_scrubbed(self):
        t = self.t0
        docs = self.sync([typed("go", t), call("b1", "Bash", {"command": "export API_TOKEN=abcd1234efgh5678"}, t + 5),
                          result("b1", t + 6), said("Done.", t + 10)])
        summary = next(d for k, d in docs.items() if k.endswith("-r"))["steps"][0]["summary"]
        self.assertNotIn("abcd1234efgh5678", summary)

    def test_a_reply_written_by_the_manager_gets_its_steps_beside_it_once(self):
        t = self.t0
        entries = [*bash("b0", "earlier work", t),
                   typed(f"[Artifact comment sent to Claude]\nComment thread: {uuid.uuid4()}\n> chat {CID}: status?", t + 10),
                   call("g1", "ArtifactData", {"action": "get", "collection": "chat", "doc_id": CID}, t + 20),
                   result("g1", t + 21), *bash("b1", "roll call", t + 30),
                   call("s1", "ArtifactData", {"action": "set", "collection": "chat", "doc_id": CID + "-r",
                                               "data": {"from": "manager", "text": "All quiet."}}, t + 40),
                   result("s1", t + 41), said("Answered.", t + 50)]
        docs = self.sync(entries, since=False)
        steps = docs[CID + "-s"]
        self.assertEqual((steps["from"], steps["via"], steps["steps_for"]), ("manager", "steps", CID))
        self.assertEqual(self.names(steps), [("ArtifactData", "get", "done"), ("Bash", "roll call", "done")])
        self.assertEqual(steps["at"], steps["steps"][0]["at"])
        self.assertNotIn(CID + "-r", docs)
        self.assertNotIn(CID + "-s", self.sync(entries, since=False))

    def comment(self, at):
        return typed(f"[Artifact comment sent to Claude]\nComment thread: {uuid.uuid4()}\n> chat {CID}: status?", at)

    def test_reading_the_reply_doc_is_no_write(self):
        t = self.t0
        docs = self.sync([self.comment(t), call("g1", "ArtifactData", {"action": "get", "collection": "chat",
                                                                       "doc_id": CID + "-r"}, t + 5),
                          result("g1", t + 6), *bash("b1", "roll call", t + 10), said("Done.", t + 20)], since=False)
        self.assertNotIn(CID + "-s", docs)

    def test_a_batched_write_counts_and_its_steps_wait_for_the_turn_to_end(self):
        t = self.t0
        entries = [self.comment(t), *bash("b1", "roll call", t + 10),
                   call("s1", "ArtifactData", {"action": "batch", "writes": [
                       {"op": "set", "collection": "chat", "doc_id": CID + "-r", "data": {"text": "ok"}}]}, t + 20),
                   result("s1", t + 21)]
        self.assertNotIn(CID + "-s", self.sync(entries, since=False))
        docs = self.sync(entries + [said("Answered.", t + 30)], since=False)
        self.assertEqual(self.names(docs[CID + "-s"]), [("Bash", "roll call", "done")])
        with open(self.cursor) as f:
            self.assertEqual(json.load(f)["stepped"], [CID])

    def test_the_first_report_of_a_session_gets_its_steps(self):
        t = self.t0
        docs = self.sync([{"type": "user", "timestamp": stamp(t), "message": {"role": "user",
                           "content": "<task-notification>watch event</task-notification>"}},
                          *bash("b1", "roll call", t + 10), said("R" * 200, t + 20)])
        report = next(d for k, d in docs.items() if k.startswith("m"))
        self.assertEqual(self.names(report), [("Bash", "roll call", "done")])

    def reply_text(self, text):
        docs = self.sync([typed("go", self.t0), said(text, self.t0 + 5)])
        return next(d for k, d in docs.items() if k.endswith("-r"))["text"]

    def test_a_long_reply_goes_whole_for_read_more(self):
        text = " ".join(["All twelve sessions are quiet."] * 400)
        self.assertEqual(self.reply_text(text), text)

    def test_a_reply_past_the_latest_size_is_cut_like_a_cards(self):
        text = self.reply_text("y" * (board.CHAT_LATEST + 100))
        self.assertTrue(text.endswith("…"))
        self.assertTrue(board.CHAT_LATEST * 0.99 < len(json.dumps(text)) <= board.CHAT_LATEST)

    def test_a_secret_in_a_reply_is_scrubbed(self):
        self.assertNotIn("abcd1234efgh5678", self.reply_text("Set API_TOKEN=abcd1234efgh5678 and rerun."))

    def test_long_messages_split_across_batches_by_size(self):
        t = time.time() - 120
        entries = [e for n in range(5) for e in (typed(f"q{n}", t + 10 * n), said(str(n) * board.CHAT_LATEST, t + 10 * n + 5))]
        first = self.sync(entries, since=False)
        self.assertLessEqual(sum(len(json.dumps(d, indent=1)) for d in first.values()),
                             board.CHAT_BATCH_BYTES)
        rest = self.sync(entries, since=False)
        self.assertTrue(rest and not set(first) & set(rest))
        self.assertEqual(len([k for k in {**first, **rest} if k.endswith("-r")]), 5)

    def test_the_page_cuts_earlier_chat_by_the_cards_numbers(self):
        with open(os.path.join(os.path.dirname(board.__file__), "..", "board", "manager-board.html")) as f:
            m = re.search(r"const CHAT_TEXT = (\d+), CHAT_BYTES = (\d+);", f.read())
        self.assertEqual((int(m.group(1)), int(m.group(2))), (board.CHAT_TEXT, board.CHAT_BYTES))

    def test_steps_kept_from_another_session_drop_out_of_the_cursor(self):
        with open(self.cursor, "w") as f:
            json.dump({"stepped": ["c20261020100000-zz99"]}, f)
        self.sync([typed("hi", self.t0), said("Hello.", self.t0 + 5)], since=False)
        with open(self.cursor) as f:
            self.assertEqual(json.load(f)["stepped"], [])


if __name__ == "__main__":
    unittest.main()
