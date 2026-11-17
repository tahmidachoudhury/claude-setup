"""Tests for the MR approvals page's feed (mrlist.py). glab is mocked and every MR, project
and user is made up."""
import datetime
import json
import os
import subprocess
import unittest
from unittest import mock

import fixtures
import board
import mrlist
import sweep

GLAB = board.glab  # the real one, before any test patches it
PAGE = "https://claude.ai/artifact/00000000-0000-0000-0000-000000000mrs"


def clean(*paths):
    for p in paths:
        if os.path.exists(p):
            os.remove(p)


def ago(days):
    return sweep.iso(sweep.now() - datetime.timedelta(days=days))


def listed(pid, iid, title="Add a widget", draft=False):
    return {"project_id": pid, "iid": iid, "title": title, "draft": draft, "web_url": f"https://gitlab.example/mr/{iid}",
            "created_at": "2026-11-01T09:00:00.000Z", "updated_at": "2026-11-02T09:00:00.000Z",
            "references": {"full": f"example-group/team/proj{pid}!{iid}"},
            "reviewers": [{"username": "reviewer-a", "name": "Never Stored", "avatar_url": "x"}]}


class GitLab:
    """A fake glab: MRS is the open list, DETAIL and APPROVALS per (project, iid)."""

    def __init__(self):
        self.mrs, self.detail, self.approvals, self.calls, self.fail = [], {}, {}, [], None

    def add(self, mr, approvals, **detail):
        self.mrs.append(mr)
        key = (mr["project_id"], mr["iid"])
        self.detail[key] = {"title": mr["title"], "draft": mr["draft"], "state": "opened",
                            "updated_at": mr["updated_at"], **detail}
        self.approvals[key] = approvals

    def __call__(self, path, *extra, timeout=120):
        self.calls.append(path)
        if self.fail:
            raise self.fail
        if path.startswith("groups/"):
            return self.mrs if path.endswith("page=1") else []
        parts = path.split("?")[0].split("/")
        key = (int(parts[1]), int(parts[3]))
        if path.endswith("/approvals"):
            if isinstance(self.approvals[key], Exception):
                raise self.approvals[key]
            return self.approvals[key]
        if key not in self.detail:
            raise RuntimeError(f"glab api {path}: HTTP 404 Not Found")
        return self.detail[key]


def approvals(required, left, by=(), approved=False):
    return {"approvals_required": required, "approvals_left": left, "approved": approved,
            "approved_by": [{"user": {"username": u, "name": "Never Stored"}} for u in by]}


class Feed(fixtures.TestCase):
    def setUp(self):
        os.makedirs(board.STATE_DIR, exist_ok=True)
        self.addCleanup(clean, mrlist.URL_FILE, mrlist.SNAPSHOT, mrlist.PENDING, mrlist.RUN_AT, mrlist.LOG,
                        mrlist.READS, mrlist.BATCH)
        with open(mrlist.URL_FILE, "w") as f:
            f.write(PAGE + "\n")
        self.gl = GitLab()
        for p in (mock.patch("board.glab", side_effect=self.gl), mock.patch.object(board, "ME_GL", "author-x"),
                  mock.patch.object(mrlist, "GROUP", "example-group")):
            p.start()
            self.addCleanup(p.stop)

    def land(self):
        """What a landed batch leaves: the pending docs in the snapshot."""
        pending = sweep.load(mrlist.PENDING, {})
        snap = mrlist.load_snapshot()
        snap.update({d: {**doc, "posted_at": sweep.iso(sweep.now())} for d, doc in pending["set"].items()})
        for d in pending["delete"]:
            snap.pop(d, None)
        mrlist.save_snapshot(snap)
        os.remove(mrlist.PENDING)

    def test_off_without_a_group(self):
        with mock.patch.object(mrlist, "GROUP", ""), mock.patch("sweep.wake") as wake:
            self.assertIsNone(mrlist.run())
            self.assertFalse(mrlist.start("mgr"))
        self.assertEqual(self.gl.calls, [])
        key, line, session = wake.call_args.args
        self.assertEqual(session, "mgr")
        self.assertIn("sweep failed mr page: set MANAGER_GITLAB_USER and MANAGER_MR_GROUP", line)

    def test_off_without_the_url_file(self):
        os.remove(mrlist.URL_FILE)
        self.assertIsNone(mrlist.run())
        self.assertFalse(mrlist.start())
        board.write_atomic(mrlist.PENDING, {"set": {"1-1": {}}, "delete": []})
        self.assertIsNone(mrlist.job())
        self.assertEqual(self.gl.calls, [])

    def test_groups_and_approval_counts(self):
        self.gl.add(listed(1, 10), approvals(2, 1, ["approver-b"]), head_pipeline={"status": "success"})
        self.gl.add(listed(1, 11), approvals(1, 0, ["approver-b"]))
        # A project that needs no approval says approved with nobody in approved_by.
        self.gl.add(listed(2, 12), approvals(0, 0, approved=True), has_conflicts=True)
        self.gl.add(listed(2, 13, draft=True), approvals(1, 1))
        docs = mrlist.run()["set"]
        self.assertEqual({d: doc["group"] for d, doc in docs.items()},
                         {"1-10": "waiting", "1-11": "ready", "2-12": "ready", "2-13": "draft"})
        self.assertEqual((docs["1-10"]["approvals_given"], docs["1-10"]["approvals_needed"]), (1, 2))
        self.assertEqual((docs["2-12"]["approvals_given"], docs["2-12"]["approvals_needed"]), (0, 0))
        self.assertEqual(docs["1-10"]["pipeline"], "success")
        self.assertIsNone(docs["1-11"]["pipeline"])
        self.assertTrue(docs["2-12"]["conflicts"])
        doc = docs["1-10"]
        self.assertEqual((doc["project"], doc["project_id"], doc["iid"], doc["state"]),
                         ("example-group/team/proj1", 1, 10, "opened"))
        self.assertEqual((doc["approvers"], doc["reviewers"]), (["approver-b"], ["reviewer-a"]))
        self.assertNotIn("Never Stored", json.dumps(docs))  # usernames only
        self.assertNotIn("age", doc)
        self.assertNotIn("posted_at", doc)
        self.assertIn("author_username=author-x", self.gl.calls[0])
        self.assertTrue(self.gl.calls[0].startswith("groups/example-group/merge_requests?state=opened"))

    def test_titles_are_scrubbed(self):
        self.gl.add(listed(1, 10, title="Rotate it, password=hunter2abc"), approvals(1, 1))
        title = mrlist.run()["set"]["1-10"]["title"]
        self.assertNotIn("hunter2abc", title)
        self.assertIn("[redacted]", title)

    def test_nothing_changed_leaves_nothing_pending(self):
        self.gl.add(listed(1, 10), approvals(1, 1))
        self.assertTrue(mrlist.run())
        self.land()
        self.assertIsNone(mrlist.run())
        self.assertFalse(os.path.exists(mrlist.PENDING))

    def test_a_change_leaves_only_that_mr_pending(self):
        self.gl.add(listed(1, 10), approvals(1, 1))
        self.gl.add(listed(1, 11), approvals(1, 1))
        mrlist.run()
        self.land()
        self.gl.approvals[(1, 11)] = approvals(1, 0, ["approver-b"])
        found = mrlist.run()
        self.assertEqual(list(found["set"]), ["1-11"])
        self.assertEqual(found["set"]["1-11"]["group"], "ready")
        self.assertEqual(sweep.load(mrlist.PENDING, {}), found)

    def test_an_mr_that_leaves_the_list_is_read_once_for_how_it_ended(self):
        self.gl.add(listed(1, 10), approvals(1, 1))
        self.gl.add(listed(1, 11), approvals(1, 1))
        mrlist.run()
        self.land()
        self.gl.mrs = self.gl.mrs[:1]
        self.gl.detail[(1, 11)].update(state="merged", merged_at="2026-11-03T10:00:00.000Z")
        found = mrlist.run()["set"]
        self.assertEqual(list(found), ["1-11"])
        self.assertEqual((found["1-11"]["state"], found["1-11"]["closed_at"]), ("merged", "2026-11-03T10:00:00.000Z"))
        self.land()
        calls = len(self.gl.calls)
        self.assertIsNone(mrlist.run())
        self.assertNotIn("projects/1/merge_requests/11", self.gl.calls[calls:])  # not read again

    def test_a_gone_mr_counts_as_closed(self):
        self.gl.add(listed(1, 10), approvals(1, 1))
        mrlist.run()
        self.land()
        self.gl.mrs, self.gl.detail = [], {}
        self.assertEqual(mrlist.run()["set"]["1-10"]["state"], "closed")

    def test_an_mr_still_open_outside_the_group_goes(self):
        self.gl.add(listed(1, 10), approvals(1, 1))
        mrlist.run()
        self.land()
        self.gl.mrs = []  # still "opened" when read on its own
        self.assertEqual(mrlist.run(), {"set": {}, "delete": ["1-10"]})
        self.land()
        calls = len(self.gl.calls)
        self.assertIsNone(mrlist.run())
        self.assertEqual(len(self.gl.calls), calls + 1)  # the group list only, no read of 1-10

    def test_one_failed_mr_read_keeps_its_doc_and_the_pass_goes_on(self):
        self.gl.add(listed(1, 10), approvals(1, 1))
        self.gl.add(listed(1, 11), approvals(1, 1))
        mrlist.run()
        self.land()
        self.gl.add(listed(1, 12), approvals(1, 1))
        self.gl.approvals[(1, 11)] = RuntimeError("glab api x: HTTP 500 body-with-secret-stuff")
        self.gl.approvals[(1, 12)] = RuntimeError("glab api x: HTTP 500 body-with-secret-stuff")
        self.gl.approvals[(1, 10)] = approvals(1, 0, ["approver-b"])
        found = mrlist.run()
        self.assertEqual((list(found["set"]), found["delete"]), (["1-10"], []))  # 11 kept, 12 skipped
        with open(mrlist.LOG) as f:
            lines = f.read().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertTrue(all("one MR could not be read (RuntimeError)" in l and "secret" not in l for l in lines))

    def test_a_snapshot_for_another_page_counts_as_empty(self):
        self.gl.add(listed(1, 10), approvals(1, 1))
        mrlist.run()
        self.land()
        self.assertIsNone(mrlist.run())
        with open(mrlist.URL_FILE, "w") as f:
            f.write(PAGE + "-new")
        self.assertEqual(list(mrlist.run()["set"]), ["1-10"])  # the new page gets every doc

    def test_closed_docs_go_after_thirty_days(self):
        base = {"project_id": 1, "state": "closed", "group": "done", "posted_at": ago(40)}
        mrlist.save_snapshot({"1-1": {**base, "iid": 1, "closed_at": ago(31)},
                                             "1-2": {**base, "iid": 2, "closed_at": ago(29)}})
        self.assertEqual(mrlist.run(), {"set": {}, "delete": ["1-1"]})

    def test_a_failed_gitlab_read_writes_nothing(self):
        self.gl.add(listed(1, 10), approvals(1, 1))
        self.gl.fail = RuntimeError("glab api groups/x: HTTP 401 body-with-secret-stuff")
        self.assertIsNone(mrlist.run())
        self.assertFalse(os.path.exists(mrlist.PENDING))
        with open(mrlist.LOG) as f:
            text = f.read()
        self.assertIn("the GitLab read failed (RuntimeError), nothing written", text)
        self.assertNotIn("secret", text)
        self.assertEqual(len(text.splitlines()), 1)

    def test_glab_replies_with_raw_control_characters_parse(self):
        out = '[{"title": "tab\there", "description": "line\nbreak"}]'  # raw tab and newline in strings
        with mock.patch("board.subprocess.run", return_value=subprocess.CompletedProcess([], 0, out, "")):
            got = GLAB("projects/1/merge_requests/1")  # the real board.glab: setUp mocks it
        self.assertEqual(got[0]["title"], "tab\there")


class PosterSide(fixtures.TestCase):
    """The READS job, the pinned batch it turns into, and the snapshot once it lands."""

    def setUp(self):
        os.makedirs(board.STATE_DIR, exist_ok=True)
        self.addCleanup(clean, mrlist.URL_FILE, mrlist.SNAPSHOT, mrlist.PENDING, mrlist.READS, mrlist.BATCH, mrlist.LOG)
        with open(mrlist.URL_FILE, "w") as f:
            f.write(PAGE)

    def doc(self, iid, **kw):
        return {"project_id": 1, "iid": iid, "title": "Add a widget", "state": "opened", "group": "waiting", **kw}

    def read_back(self, on_page, fail=False):
        """Answer the job's read as the poster would: the docs saved, versions in the text."""
        job = sweep.load(mrlist.READS, {})
        read = job["reads"][0]
        folder = os.path.join(read["input"]["out_dir"], "mrs")
        os.makedirs(folder, exist_ok=True)
        lines = []
        for doc_id, version in on_page.items():
            with open(os.path.join(folder, doc_id + ".json"), "w") as f:
                json.dump({}, f)
            lines.append(f'- "{doc_id}"  120 bytes  version {version}')
        call = ("ArtifactData", read["input"], "\n".join(lines), fail)
        with mock.patch("sweep.poster_transcript", return_value="/x.jsonl"), \
                mock.patch("sweep.tool_calls", return_value=[call]):
            return mrlist.read_done(mrlist.READS)

    def test_job_reads_the_page_and_the_batch_carries_its_url_pinned(self):
        mrlist.save_snapshot({"1-1": self.doc(1), "1-9": self.doc(9, state="merged")})
        board.write_atomic(mrlist.PENDING, {"set": {"1-1": self.doc(1, group="ready"), "1-2": self.doc(2)},
                                            "delete": ["1-9"]})
        self.assertEqual(mrlist.job(), mrlist.READS)
        self.assertFalse(os.path.exists(mrlist.PENDING))  # the job took the changes
        read = sweep.load(mrlist.READS, {})["reads"][0]
        self.assertEqual((read["tool"], read["input"]["url"], read["input"]["collection"]), ("ArtifactData", PAGE, "mrs"))
        self.assertIsNone(mrlist.job())  # one job at a time
        self.assertEqual(self.read_back({"1-1": 4, "1-9": 7}), mrlist.BATCH)
        batch = sweep.load(mrlist.BATCH, {})
        self.assertEqual(batch["url"], PAGE)
        got = {w["doc_id"]: (w["op"], w.get("if_version")) for w in batch["writes"]}
        self.assertEqual(got, {"1-1": ("set", 4), "1-2": ("set", None), "1-9": ("delete", 7)})
        self.assertTrue(all("posted_at" in w["data"] for w in batch["writes"] if w["op"] == "set"))
        mrlist.posted(batch)
        snap = mrlist.load_snapshot()
        self.assertEqual(sorted(snap), ["1-1", "1-2"])
        self.assertEqual(snap["1-1"]["group"], "ready")

    def test_a_run_writing_during_the_job_keeps_its_pending(self):
        board.write_atomic(mrlist.PENDING, {"set": {"1-1": self.doc(1)}, "delete": []})
        load = sweep.load

        def racing(path, default):
            got = load(path, default)
            if path != mrlist.PENDING:  # the job reads its own copy; a run lands a new one now
                board.write_atomic(mrlist.PENDING, {"set": {"1-2": self.doc(2)}, "delete": []})
            return got
        with mock.patch("sweep.load", side_effect=racing):
            self.assertEqual(mrlist.job(), mrlist.READS)
        self.assertEqual(list(sweep.load(mrlist.READS, {})["pending"]["set"]), ["1-1"])
        self.assertEqual(list(sweep.load(mrlist.PENDING, {})["set"]), ["1-2"])

    def test_a_seeded_page_with_no_snapshot_gets_pinned_sets(self):
        board.write_atomic(mrlist.PENDING, {"set": {"1-1": self.doc(1), "1-2": self.doc(2)}, "delete": []})
        mrlist.job()
        self.read_back({"1-1": 3, "1-2": 5})
        got = {w["doc_id"]: w.get("if_version") for w in sweep.load(mrlist.BATCH, {})["writes"]}
        self.assertEqual(got, {"1-1": 3, "1-2": 5})

    def test_a_failed_page_read_writes_nothing(self):
        board.write_atomic(mrlist.PENDING, {"set": {"1-1": self.doc(1)}, "delete": []})
        mrlist.job()
        self.assertIsNone(self.read_back({}, fail=True))
        self.assertFalse(os.path.exists(mrlist.BATCH))
        self.assertFalse(os.path.exists(mrlist.READS))

    def test_more_than_a_batch_waits_for_the_next_job(self):
        n = board.BATCH_MAX + 5
        board.write_atomic(mrlist.PENDING, {"set": {f"1-{i}": self.doc(i) for i in range(n)}, "delete": []})
        mrlist.job()
        self.read_back({})
        self.assertEqual(len(sweep.load(mrlist.BATCH, {})["writes"]), board.BATCH_MAX)
        self.assertEqual(len(sweep.load(mrlist.PENDING, {})["set"]), 5)
        self.assertIsNone(mrlist.job())  # not while the batch is out

    def test_a_delete_for_a_doc_the_page_lacks_only_leaves_the_snapshot(self):
        mrlist.save_snapshot({"1-9": self.doc(9, state="closed")})
        board.write_atomic(mrlist.PENDING, {"set": {}, "delete": ["1-9"]})
        mrlist.job()
        self.assertIsNone(self.read_back({}))
        self.assertEqual(mrlist.load_snapshot(), {})


if __name__ == "__main__":
    unittest.main()
