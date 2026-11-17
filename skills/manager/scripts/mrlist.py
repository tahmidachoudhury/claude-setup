#!/usr/bin/env python3
"""The MR approvals page's feed: your open MRs in one GitLab group, for the page's list.

Off, with no GitLab call, until the page's URL is saved in <state dir>/mr-board-url
(references/board.md, MR approvals page). The Board poster drives it from `poster.py
wait --sweep`, and nothing here decides anything the poster has to judge:

  mrlist.py run   one pass, started in the background every MR_EVERY seconds: read your
                  open MRs with glab, compare them with the docs last posted, and leave
                  the changes in mr-pending.json. A failed GitLab read writes nothing.

Then the poster reads the page's mrs docs for their versions (a READS job, job()), writes
the changes as a pinned batch that carries the page's url (read_done()), and once it lands
`poster.py posted` folds it into the snapshot (posted()).

  MANAGER_GITLAB_USER  your GitLab username (required, as for the daily report)
  MANAGER_MR_GROUP     the group whose MRs count, subgroups included (required)
"""
import datetime
import os
import re
import subprocess
import sys
import time

import board
import sweep
from board import q
from doorman import STATE

URL_FILE = os.path.join(STATE, "mr-board-url")      # beside board-url, saved once after you publish
SNAPSHOT = os.path.join(STATE, "mr-snapshot.json")  # {"url": page, "docs": {doc id: doc}} as last posted
PENDING = os.path.join(STATE, "mr-pending.json")    # {"set": {doc id: doc}, "delete": [doc id]}
RUN_AT = os.path.join(STATE, "mr-run-at")
PID = os.path.join(board.STATE_DIR, "mrlist.pid")
LOG = os.path.join(board.STATE_DIR, "mrlist.log")
READS = os.path.join(board.STATE_DIR, "poster-mr-reads.json")
BATCH = os.path.join(board.STATE_DIR, "poster-mr-batch.json")
GROUP = os.environ.get("MANAGER_MR_GROUP") or ""
MR_EVERY = 600              # one GitLab pass per 10 minutes at most
KEEP_CLOSED = 30 * 86400    # a merged or closed MR's doc goes this long after it closed
TITLE_CAP = 300
HERE = os.path.dirname(os.path.abspath(__file__))


def url():
    """The saved MR page URL, or None: then the feature is off."""
    try:
        with open(URL_FILE) as f:
            got = f.read().strip()
    except OSError:
        return None
    return got if got.startswith("https://") else None


def log(line):
    """One line, never a response body or a token: glab's errors can quote either."""
    os.makedirs(os.path.dirname(LOG), exist_ok=True)
    with open(LOG, "a") as f:
        f.write(f"{sweep.iso(sweep.now())} {line}\n")


def due():
    try:
        return time.time() - os.path.getmtime(RUN_AT) >= MR_EVERY
    except OSError:
        return True


def running():
    try:
        if time.time() - os.path.getmtime(PID) < 3600:
            with open(PID) as f:
                os.kill(int(f.read().strip()), 0)
            return True
    except (OSError, ValueError):
        pass
    return False


def start(session=None):
    """Start a pass in its own process when one is due, so slow GitLab calls never hold up
    the poster's cards. True when one started. A saved page without its scope set would
    stay empty, so that wakes the manager instead (a sweep failed line, once an hour)."""
    if not url() or not due() or running():
        return False
    os.makedirs(STATE, exist_ok=True)
    open(RUN_AT, "w").close()
    if not board.ME_GL or not GROUP:
        sweep.failed("mr page", "set MANAGER_GITLAB_USER and MANAGER_MR_GROUP, or the MR approvals page "
                     "stays empty (references/board.md, MR approvals page)", session)
        return False
    proc = subprocess.Popen([sys.executable, os.path.join(HERE, "mrlist.py"), "run"], stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    os.makedirs(os.path.dirname(PID), exist_ok=True)
    with open(PID, "w") as f:
        f.write(str(proc.pid))
    return True


# ---------- the GitLab pass ----------

def mr_doc(mr, full, approvals):
    """The page's doc for one open MR. Approvals count from approved_by, never the
    `approved` flag: a project that needs none reports approved with nobody in it."""
    approvers = [a["user"]["username"] for a in approvals.get("approved_by") or []
                 if isinstance(a.get("user"), dict) and a["user"].get("username")]
    needed = int(approvals.get("approvals_required") or 0)
    left = approvals.get("approvals_left")
    left = max(0, needed - len(approvers)) if left is None else int(left)
    draft = bool(full.get("draft", mr.get("draft")))
    ref = (mr.get("references") or {}).get("full") or ""
    reviewers = full.get("reviewers") if full.get("reviewers") is not None else mr.get("reviewers")
    return {
        "project": ref.rsplit("!", 1)[0] if "!" in ref else str(mr["project_id"]),
        "project_id": mr["project_id"], "iid": mr["iid"],
        "title": board.scrub(full.get("title") or mr.get("title") or "", TITLE_CAP),
        "url": mr.get("web_url") or "", "created_at": mr.get("created_at"),
        "draft": draft, "state": "opened",
        "approvals_given": len(approvers), "approvals_needed": needed, "approvers": approvers,
        "reviewers": [r["username"] for r in reviewers or [] if isinstance(r, dict) and r.get("username")],
        "pipeline": (full.get("head_pipeline") or {}).get("status"),
        "conflicts": bool(full.get("has_conflicts")) or full.get("detailed_merge_status") == "conflict",
        "group": "draft" if draft else "ready" if needed == 0 or left == 0 else "waiting",
        "updated_at": full.get("updated_at") or mr.get("updated_at"),
    }


def not_found(err):
    """True for a 404 from board.glab (its message is "glab api <path>: <what glab said>")."""
    return bool(re.search(r"\b404\b", str(err).split(": ", 1)[-1]))


def closed_doc(old):
    """An MR that left the open list: read it once for how it ended. One GitLab no longer
    shows counts as closed now. None while it is still open: it left the group (moved to
    another project), so its doc goes."""
    try:
        full = board.glab(f"projects/{q(old['project_id'])}/merge_requests/{q(old['iid'])}")
    except RuntimeError as err:
        if not not_found(err):
            raise
        full = {"state": "closed"}
    if full.get("state") == "opened":
        return None
    return {**old, "state": "merged" if full.get("state") == "merged" else "closed", "group": "done",
            "closed_at": full.get("merged_at") or full.get("closed_at") or sweep.iso(sweep.now()),
            "updated_at": full.get("updated_at") or old.get("updated_at")}


def bare(doc):
    """A doc without posted_at, the one field that changes with every post."""
    return {k: v for k, v in (doc or {}).items() if k != "posted_at"}


def changes(snapshot):
    """{"set": {doc id: doc}, "delete": [doc id]} against SNAPSHOT. Raises on a failed read."""
    rows = board.glab_all(f"groups/{q(GROUP)}/merge_requests?state=opened&author_username={q(board.ME_GL)}")
    docs = {}
    for mr in rows:
        doc_id, path = f"{mr['project_id']}-{mr['iid']}", f"projects/{q(mr['project_id'])}/merge_requests/{q(mr['iid'])}"
        try:
            docs[doc_id] = mr_doc(mr, board.glab(path), board.glab(path + "/approvals"))
        except Exception as err:  # one MR's read failed: keep what the page has, read it next pass
            log(f"mrlist: one MR could not be read ({type(err).__name__}), kept as it was")
            if doc_id in snapshot:
                docs[doc_id] = bare(snapshot[doc_id])
    delete = []
    for doc_id, old in snapshot.items():
        if doc_id in docs:
            continue
        old = bare(old)
        if old.get("state") == "opened":
            ended = closed_doc(old)
            if ended:
                docs[doc_id] = ended
            else:
                delete.append(doc_id)
        elif (sweep.age(old.get("closed_at")) or 0) > KEEP_CLOSED:
            delete.append(doc_id)
        else:
            docs[doc_id] = old
    return {"set": {d: doc for d, doc in docs.items() if doc != bare(snapshot.get(d))}, "delete": sorted(delete)}


def load_snapshot(page=None):
    """{doc id: doc} as last posted to PAGE (default the saved URL). A snapshot built for
    another page counts as empty, so a new page gets every doc."""
    snap = sweep.load(SNAPSHOT, {})
    return snap.get("docs") or {} if snap.get("url") == (page or url()) else {}


def save_snapshot(docs, page=None):
    board.write_atomic(SNAPSHOT, {"url": page or url(), "docs": docs})


def run():
    """One pass. Returns the changes it left for the poster, or None."""
    if not url():
        return None
    if not board.ME_GL or not GROUP:
        log("mrlist: MANAGER_GITLAB_USER or MANAGER_MR_GROUP is not set, nothing read")
        return None
    try:
        found = changes(load_snapshot())
    except Exception as err:  # glab missing, signed out, timed out or a bad reply: write nothing
        log(f"mrlist: the GitLab read failed ({type(err).__name__}), nothing written")
        return None
    if found["set"] or found["delete"]:
        board.write_atomic(PENDING, found)
        return found
    if os.path.exists(PENDING):
        os.remove(PENDING)  # left from before a batch that has since landed
    return None


# ---------- the poster's side ----------

def job():
    """The READS job for pending changes: the page's mrs docs, for their versions (a write
    to a doc that exists must name its version). The job takes the changes with it. Its
    path, or None when nothing waits or a job is out already."""
    page = url()
    if not page or not os.path.exists(PENDING) or os.path.exists(READS) or os.path.exists(BATCH):
        return None
    taken = f"{PENDING}.{os.getpid()}.taken"  # moved first: a run writing now starts a fresh PENDING
    try:
        os.replace(PENDING, taken)
    except OSError:
        return None
    pending = sweep.load(taken, None)
    os.remove(taken)
    if not isinstance(pending, dict):
        return None
    t = sweep.now()
    out = os.path.join(sweep.READ_DIR, "mrs-" + t.strftime("%Y%m%dT%H%M%SZ"))  # pruned with the sweep's reads
    read = {"tool": "ArtifactData", "kind": "mrs",
            "input": {"action": "query", "url": page, "collection": "mrs", "out_dir": out, "query": {"limit": 1000}}}
    board.write_atomic(READS, {"at": sweep.iso(t), "round": 1, "reads": [read], "pending": pending})
    return READS


def read_done(path):
    """Turn the read into a pinned batch for the page. Returns the batch path, or None when
    the read failed (the next pass finds the same changes) or nothing is left to write.
    More than BATCH_MAX writes: the rest goes back to pending for the next job."""
    got = sweep.load(path, {})
    os.remove(path)
    tx = sweep.poster_transcript()
    calls = sweep.tool_calls(tx, got.get("at") or "") if tx else []
    paired = sweep.match(got.get("reads") or [], calls)
    if not paired or paired[0][2]:
        log("mrlist: the page read failed, nothing written")
        return None
    r, text, _ = paired[0]
    versions = {d: v for d, (_, v) in sweep.saved_docs(r, text).items()}
    pending, snapshot = got.get("pending") or {}, load_snapshot()
    writes, missing = [], []
    for doc_id in pending.get("delete") or []:
        if doc_id in versions:
            writes.append(pinned({"op": "delete", "collection": "mrs", "doc_id": doc_id}, versions[doc_id]))
        else:
            missing.append(doc_id)  # not on the page: only the snapshot holds it
    stamp = sweep.iso(sweep.now())
    for doc_id, doc in sorted((pending.get("set") or {}).items()):
        if doc_id in versions and doc == bare(snapshot.get(doc_id)):
            continue  # an earlier batch already wrote it
        writes.append(pinned({"op": "set", "collection": "mrs", "doc_id": doc_id,
                              "data": {**doc, "posted_at": stamp}}, versions.get(doc_id)))
    if missing:
        save_snapshot({d: v for d, v in snapshot.items() if d not in missing})
    later = writes[board.BATCH_MAX:]
    if later and not os.path.exists(PENDING):
        board.write_atomic(PENDING, {"set": {w["doc_id"]: bare(w["data"]) for w in later if w["op"] == "set"},
                                     "delete": [w["doc_id"] for w in later if w["op"] == "delete"]})
    if not writes:
        return None
    board.write_atomic(BATCH, {"url": url(), "writes": writes[:board.BATCH_MAX], "asks": {}})
    return BATCH


def pinned(write, version):
    if version:
        write["if_version"] = version
    return write


def posted(batch):
    """The batch landed: the snapshot now holds what the page holds."""
    snapshot = load_snapshot(batch.get("url"))
    for w in batch.get("writes") or []:
        if w.get("collection") != "mrs":
            continue
        if w["op"] == "delete":
            snapshot.pop(w["doc_id"], None)
        else:
            snapshot[w["doc_id"]] = w["data"]
    save_snapshot(snapshot, batch.get("url"))


if __name__ == "__main__":
    if sys.argv[1:] == ["run"]:
        run()
    else:
        print(__doc__, file=sys.stderr)
        sys.exit(2)
