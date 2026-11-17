#!/usr/bin/env python3
"""The Board poster's local half: decide what the Manager Board needs written.

The Board poster is a background Haiku session (references/poster.md) that copies
batches to the board, so cards and roll calls reach it even while the manager is busy,
compacting or down. The LLM decides nothing: this script makes every decision and
spends no tokens:

  poster.py wait [--sweep]  check every 20 s and exit once there is something to write,
                           printing "BATCH <path>". A batch left on disk (not written)
                           comes out again after a minute. The file holds {"writes": [...],
                           "asks": {doc id: ask key}}: the cards for every open session
                           ask not yet on the board, the manager's new chat (chatsync),
                           and a roll call every 5 minutes while a manager runs.
                           --sweep also runs the manager's quiet sweep (sweep.py): its
                           board docs join the batches, and it can exit with "READS
                           <path>", tool calls for the poster to make. It feeds the MR
                           approvals page too (mrlist.py): a batch for that page carries
                           its "url"
  poster.py read-done PATH the READS calls are made: act on their results (sweep.py
                           reads them from the poster's transcript; mrlist.py its own
                           job's) and print "BATCH
                           <path>", "READS <path>" (follow-up calls) or "OK"
  poster.py posted PATH    the batch landed: mark its asks posted and drop the file
  poster.py exists PATH DOC
                           the batch was refused because DOC already exists (written
                           before, never marked): mark that ask posted, take its docs out
                           of the batch and print RETRY (or OK when nothing is left)
  poster.py ensure         start the poster unless one runs. Prints STARTED, RUNNING <id>
                           or FAILED <why>. With --check-sweep, "RUNNING <id> no-sweep"
                           means no sweep pass in 10 minutes while a manager runs: an
                           old poster (plain wait), or a stuck one, which needs a restart.
                           Needs the saved board URL, as the doorman does.
"""
import datetime
import glob
import json
import os
import subprocess
import sys
import time

import board
import cmuxlib
import mrlist
import sweep
from cmuxlib import run, workspaces
from doorman import TITLE, running, start_background, state as manager_state
from rollcall import session_in

POSTER = "Board poster"
HERE = os.path.dirname(os.path.abspath(__file__))
PROMPT = os.path.join(HERE, "..", "references", "poster.md")
BATCH = os.path.join(board.STATE_DIR, "poster-batch.json")
LAST_ROLLCALL = os.path.join(board.STATE_DIR, "poster-rollcall-at")
ROLLCALL_EVERY = 300


STALE = 180   # a batch this old that never landed is rebuilt from scratch
HANDED = os.path.join(board.STATE_DIR, "poster-handed.json")
SWEEP_STALE = 600  # no sweep pass this long while a manager runs: the poster needs a restart


def env():
    """The subprocesses' environment, pointing at the manager's current workspace: the
    poster outlives managers, and its inherited CMUX_WORKSPACE_ID would make a new
    manager look like any other session (carded, listed, its status blank)."""
    e = dict(cmuxlib.ENV)
    for var in ("CMUX_WORKSPACE_ID", "CMUX_SURFACE_ID"):
        e.pop(var, None)
    ids = [uuid for uuid, (_, title) in (workspaces() or {}).items() if title == TITLE]
    if ids:
        e["CMUX_WORKSPACE_ID"] = ids[0]
    return e


def rollcall_due():
    try:
        return time.time() - os.path.getmtime(LAST_ROLLCALL) >= ROLLCALL_EVERY
    except OSError:
        return True


def build(sweeping=False, session=None):
    """The batch for this pass, or None when nothing needs writing."""
    writes, asks, sub = [], {}, env()
    # Roll calls only while a manager runs: the page offers Start manager once the newest
    # roll call is 12 minutes old, which is how you start one from the board.
    if rollcall_due() and manager_state() == "up":
        out = subprocess.run([sys.executable, os.path.join(HERE, "board.py"), "rollcall"],
                             capture_output=True, text=True, timeout=180,
                             stdin=subprocess.DEVNULL, env=sub).stdout
        doc = sweep.printed_doc(out, "rollcalls")
        if doc:
            writes.append(doc)
    out = subprocess.run([sys.executable, os.path.join(HERE, "rollcall.py"), "--json"],
                         capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL,
                         env=sub).stdout
    board.NOW = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
    # A text card whose session now waits on its background agents: the sweep's wake log
    # tells the manager to withdraw it (references/board.md, Rhythm), once per card, and
    # only while a manager reads that log.
    withdraw = [] if sweeping and session and sweep.watched() else None
    call = json.loads(out)
    # A roll call with a failed source may miss sessions: none of their asks counts as gone.
    cards, docmap = board.card_questions(board.pick(call["sessions"]), withdraw, call.get("failed"))
    for ref, title, docs, agents, key in withdraw or []:
        for doc in docs:
            sweep.wake(f"withdraw:{doc}", f"withdraw {doc} {ref} {title} | {board.agents_note(agents)}", session)
        board.mark_withdrawn([key])  # only once the line is out: a crash before it resends
    writes += cards
    asks.update(docmap)
    if sweeping:  # the sweep's docs (alerts) before the chat fills the batch
        writes += sweep.queued(board.BATCH_MAX - len(writes), session)
    batch = {"writes": writes, "asks": asks}
    room = board.BATCH_MAX - len(writes)
    chat, cursor = chat_writes(room) if room > 0 else ([], None)
    if chat:
        batch["writes"] += chat
        batch["chat_cursor"] = cursor
    elif cursor and os.path.exists(cursor):
        os.remove(cursor)
    return batch if batch["writes"] else None


def manager_transcript():
    """The running manager's transcript, found by its cmux workspace."""
    ids = [uuid for uuid, (_, title) in (workspaces() or {}).items() if title == TITLE]
    return board.transcript_path(session_in(ids))


def chat_writes(limit):
    """The manager's terminal chat, replies and reports for the board, from chatsync. The
    new cursor goes to a side file that `posted` moves into place."""
    path = manager_transcript()
    if not path:
        return [], None
    cursor = os.path.join(board.STATE_DIR, f"poster-chat-cursor-{os.getpid()}-{int(time.time())}.json")
    out = subprocess.run([sys.executable, os.path.join(HERE, "board.py"), "chatsync",
                          "--transcript", path, "--cursor-out", cursor, "--limit", str(limit)],
                         capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL).stdout
    writes = [w for line in out.splitlines() if line.startswith("[") for w in json.loads(line)]
    return writes, cursor


def hand_out(label, path):
    """Print the job and remember it went out, so a second wait can tell a job that failed
    from one read-done just left for it."""
    handed = sweep.load(HANDED, {})
    handed[path] = os.path.getmtime(path)
    sweep.save(HANDED, handed)
    print(f"{label} {path}", flush=True)


def leftover(path):
    """A job still on disk. One handed out before was not finished (the service flapped,
    or the poster restarted): give it a minute, then hand it out again unchanged, or
    drop it once it is stale (a batch's doc ids do not change). True when it goes out."""
    if not os.path.exists(path):
        return False
    if sweep.load(HANDED, {}).get(path) != os.path.getmtime(path):
        return True
    if time.time() - os.path.getmtime(path) > STALE:
        os.remove(path)
        return False
    time.sleep(60)
    return os.path.exists(path)


def watched(sweeping):
    """The scripts whose edit makes the wait loop restart itself."""
    return ("board.py", "poster.py", "rollcall.py") + (("sweep.py", "alerts.py", "doorman.py", "mrlist.py")
                                                       if sweeping else ())


def wait(sweeping=False):
    pinned = (sweep.CONTROL_BATCH, sweep.CARD_BATCH, mrlist.BATCH)
    for label, path in (("BATCH", BATCH), ("BATCH", sweep.CONTROL_BATCH), ("BATCH", sweep.CARD_BATCH),
                        ("READS", sweep.READS), ("BATCH", mrlist.BATCH), ("READS", mrlist.READS)):
        if not sweeping and path != BATCH:
            continue
        if path in pinned and os.path.exists(path) \
                and sweep.load(HANDED, {}).get(path) == os.path.getmtime(path):
            os.remove(path)  # pinned to versions that moved on: the next read makes new ones
            continue
        if leftover(path):
            hand_out(label, path)
            return
    code = {f: os.path.getmtime(os.path.join(HERE, f)) for f in watched(sweeping)}
    while True:
        # Pick up edited scripts in place, so a fix needs no poster restart.
        if any(os.path.getmtime(os.path.join(HERE, f)) != t for f, t in code.items()):
            os.execv(sys.executable, [sys.executable, os.path.abspath(__file__)] + sys.argv[1:])
        up, session = manager_session() if sweeping else (False, None)
        try:
            batch = build(sweeping, session)
        except Exception as err:  # a failed pass must not end the loop; the next one retries
            print(f"pass failed: {err!r}", file=sys.stderr)
            batch = None
        if batch:
            try:  # "x": a second poster loop never overwrites a batch already handed out
                with open(BATCH, "x") as f:
                    json.dump(batch, f, indent=1)
            except FileExistsError:
                pass
            hand_out("BATCH", BATCH)
            return
        if sweeping:
            try:
                reads = sweep_pass(up, session)
            except Exception as err:
                print(f"sweep failed: {err!r}", file=sys.stderr)
                reads = None
            if reads:
                hand_out("READS", reads)
                return
            try:  # the MR approvals page: a GitLab pass every 10 minutes, its changes as a job
                mrlist.start(session)
                reads = mrlist.job()
            except Exception as err:
                print(f"mrlist failed: {err!r}", file=sys.stderr)
                reads = None
            if reads:
                hand_out("READS", reads)
                return
        time.sleep(20)


def manager_session():
    """(manager is up, its session id or None)."""
    path = manager_transcript()
    return path is not None, os.path.basename(path)[:-len(".jsonl")] if path else None


def sweep_pass(up, session):
    """One pass of the manager's quiet sweep. Returns a READS path when calls are due.
    It sweeps only for a manager whose `watch.py --wake` reads the wake log: one on the
    old tick watch runs its own sweep, and two sweeps would both act on its alerts."""
    sweep.heartbeat()
    test = sweep.selftest_reads()  # any time, manager or not: a relink or you asked
    if test:
        return sweep.write_reads(test)
    if not (up and sweep.watched()):
        return sweep.write_reads(sweep.settings_due())
    calls = sorted(glob.glob(os.path.join(board.STATE_DIR, "rollcall-*.json")))
    sweep.start_script(session, calls[-1] if calls else None)
    return sweep.write_reads(sweep.reads_due(session))


def read_done(path):
    if path == mrlist.READS:
        batch = mrlist.read_done(path)
        if batch:
            hand_out("BATCH", batch)
        else:
            print("OK")
        return
    job = load(path)
    follow, controls, withdrawals = sweep.read_done(path, manager_session()[1])
    os.remove(path)
    # Pinned updates, each kind in a batch of its own: a stale pin refuses its whole
    # batch, so it blocks no new card, and a stale card never repeats a control.
    batches = []
    for batch, writes in ((sweep.CONTROL_BATCH, controls), (sweep.CARD_BATCH, withdrawals)):
        if writes:
            add_pinned(batch, writes)
            batches.append(batch)
    nxt = sweep.write_reads(follow, job.get("round", 1) + 1) if follow else None
    if nxt:
        hand_out("READS", nxt)  # the batches go out at the next waits
    elif batches:
        hand_out("BATCH", batches[0])  # any other at the next wait
    else:
        print("OK")


def add_pinned(path, writes):
    """Add pinned updates to the batch at PATH. One not handed out yet is kept and
    merged into (the newest write per doc wins); one handed out and still here was
    refused or dropped, so it starts over. At most BATCH_MAX, the newest."""
    old = []
    if os.path.exists(path) and sweep.load(HANDED, {}).get(path) != os.path.getmtime(path):
        old = sweep.load(path, {}).get("writes") or []
    new = {w["doc_id"] for w in writes}
    merged = [w for w in old if w["doc_id"] not in new] + writes
    with open(path, "w") as f:
        json.dump({"writes": merged[-board.BATCH_MAX:], "asks": {}}, f, indent=1)


def load(path):
    with open(path) as f:
        return json.load(f)


def posted(path):
    batch = load(path)
    board.mark_posted(set(batch["asks"].values()))
    if batch.get("chat_cursor") and os.path.exists(batch["chat_cursor"]):
        os.replace(batch["chat_cursor"], board.CHATSYNC_CURSOR)
    if any(w["collection"] == "rollcalls" for w in batch["writes"]):
        open(LAST_ROLLCALL, "w").close()
    sweep.docs_landed([w["doc_id"] for w in batch["writes"]])
    if path == mrlist.BATCH:
        mrlist.posted(batch)
    os.remove(path)
    print("OK")


def exists(path, doc):
    batch = load(path)
    doc = doc.rsplit("/", 1)[-1]  # an error may name it as decisions/<id>
    if not any(w["doc_id"] == doc for w in batch["writes"]):
        print(f"UNKNOWN {doc} is not in this batch")
        return 1
    key = batch["asks"].get(doc)
    if key is None:  # a roll call doc of the same second, or a sweep doc already written: drop it
        batch["writes"] = [w for w in batch["writes"] if w["doc_id"] != doc]
        sweep.docs_landed([doc])
    else:
        board.mark_posted([key])
        gone = {d for d, k in batch["asks"].items() if k == key}
        batch["writes"] = [w for w in batch["writes"] if w["doc_id"] not in gone]
        batch["asks"] = {d: k for d, k in batch["asks"].items() if k != key}
    if batch["writes"]:
        with open(path, "w") as f:
            json.dump(batch, f, indent=1)
        print("RETRY")
    else:
        # Every doc was already on the board: that is posted, cursor and all.
        with open(path, "w") as f:
            json.dump(batch, f, indent=1)
        posted(path)
    return 0


def no_sweep(a):
    """" no-sweep" when this poster has run 10 minutes with no sweep pass while a manager
    runs, else ""."""
    age = sweep.sweep_age()
    if age is not None and age < SWEEP_STALE or manager_state() != "up":
        return ""
    if seconds_up(a["pid"]) < SWEEP_STALE:
        return ""  # just started; a sweep-at left by an older poster says nothing about it
    return " no-sweep"


def seconds_up(pid):
    """How long a process has run, from ps's [[dd-]hh:]mm:ss (0 when ps did not answer)."""
    out = (run("ps", "-o", "etime=", "-p", str(pid)) or "").strip()
    days, _, clock = out.rpartition("-")
    secs = 0
    for part in clock.split(":") if clock else []:
        secs = secs * 60 + int(part or 0)
    return secs + int(days or 0) * 86400


def ensure(check_sweep=False):
    a = running(POSTER)
    if a is False:
        print("FAILED claude agents did not answer")
        return 1
    if a:
        print(f"RUNNING {a.get('id')}{no_sweep(a) if check_sweep else ''}")
        return 0
    return start_background(POSTER, PROMPT)


if __name__ == "__main__":
    cmd, args = (sys.argv[1], sys.argv[2:]) if len(sys.argv) > 1 else ("", [])
    if cmd == "wait":
        wait("--sweep" in args)
    elif cmd == "read-done" and len(args) == 1:
        read_done(args[0])
    elif cmd == "posted" and len(args) == 1:
        posted(args[0])
    elif cmd == "exists" and len(args) == 2:
        sys.exit(exists(*args))
    elif cmd == "ensure":
        sys.exit(ensure("--check-sweep" in args))
    else:
        print(__doc__, file=sys.stderr)
        sys.exit(2)
