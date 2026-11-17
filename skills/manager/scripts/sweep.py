#!/usr/bin/env python3
"""The Board poster's sweep: the manager's quiet-tick work, done by script and Haiku.

Quiet ticks used to wake the manager every 5 minutes to run scripts and board reads that
rarely found anything, and they were most of its cost. Now `poster.py wait --sweep` calls
this module each pass, and the manager wakes only on a line in wake.log, which
`watch.py --wake` passes on. The poster's Haiku only makes the tool calls a READS file
lists. read_done() takes their results from its transcript, so
it copies nothing by hand.

The sweep runs only while a manager runs and a `watch.py --wake` reads the log (it
touches board.WAKE_WATCH). A manager on the old tick watch runs its own sweep, so the
two never both act on an alert or a control.

  Every 5 min (script, in its own process: `sweep.py script`):  alerts.py tick, the
      manager's context, and with the Daily report set up (MANAGER_GITLAB_USER and a scope) the
      snapshot after 06:00 and the 18:00 final report, local time (config.json "tz").
  Every 2 min (reads):  settings/manager, answered decisions, the last 30 minutes of
      chat, requested or acting controls, and each card whose ask was answered in its
      session (board.gone_cards), to withdraw it by script (or mark it done, when the
      user pressed "Replied in cmux" on it).
  Every 10 min (reads):  with Alerts set up, the Teams alert searches and the cards they
      find.

Wake lines, one per thing the manager acts on (the manager's SKILL.md, Watch, says how):
  decision <id> <workspace> | <kind>: <answer>    chat <id> | <text>
  mr <key> <id> | <text>                          control <id> <action> [<path>]
  alert agent|needs-you|resolved ...              alerts gap|unhealthy|sweep-due ...
  daily final-due <date>                          context <pct>%
  sweep failed <what>: <error>
  control <id> relink | <result>
  withdraw <doc id> <ref> <title> | agent running: <what>|N agents running   (poster.py build)
Each wakes once per manager session. A board one waits COMMENT_GRACE first, since the
page's comment usually wakes the manager already, and wakes once more after 15 minutes
if still open. Docs for the board (alerts) go into the poster's next
batch, control updates into a batch of their own, and card withdrawals into another,
so a stale pin in one never holds up the other.

A `relink` control (the page's Switched account button, after a /login to another
account) runs its checks in a process of its own (`sweep.py relink <id> <session>`):
poster.py ensure and doorman.py ensure, which stop duplicates, then the selftest. The
result goes on the control doc and in the manager's wake line.

  sweep.py relink ID|- SESSION|-
                        the same checks by hand, when no board read brought the press in
                        (ID "-": no control doc). Wakes the manager with the result
  sweep.py selftest     one board read through the poster, end to end: writes an ask,
                        the poster's next pass hands it out as a READS job, read_done
                        records the result. Prints "OK in <n>s" or "FAILED <why>"
                        within 3 minutes, exit 1 on FAILED
"""
import contextlib
import datetime
import fcntl
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.parse

import alerts
import board
from doorman import BOARD, MANAGER_COMPACT_PCT, STATE, save_pick
from rollcall import agents

HERE = os.path.dirname(os.path.abspath(__file__))
WAKE_LOG = board.WAKE_LOG
SEEN = os.path.join(STATE, "wake-seen.json")
TIMES = os.path.join(STATE, "sweep-times.json")
LOCK = os.path.join(STATE, "sweep.lock")
SCRIPT_PID = os.path.join(STATE, "sweep-script.pid")
SWEEP_AT = os.path.join(STATE, "sweep-at")          # touched every pass: poster.py ensure reads it
QUEUE = os.path.join(STATE, "sweep-docs.json")      # board docs waiting for a batch
CONFIG = os.path.join(STATE, "sweep.json")          # {"teams": "manager"} hands the Teams sweep back
READS = os.path.join(board.STATE_DIR, "poster-reads.json")
CONTROL_BATCH = os.path.join(board.STATE_DIR, "poster-control-batch.json")
CARD_BATCH = os.path.join(board.STATE_DIR, "poster-card-batch.json")  # gone cards' withdrawals
READ_DIR = os.path.join(board.STATE_DIR, "sweep-reads")
SELF_CMD_LOG = os.path.join(board.STATE_DIR, "self_cmd.log")
SELFTEST = os.path.join(STATE, "selftest")      # an ask-<id>.json and a result-<id>.json per test
SELFTEST_WAIT = 180
RELINK_KEEP = 86400     # relink result files are deleted after this
POSTER = "Board poster"
SEARCH_TOOL = "mcp__claude_ai_Microsoft_365__chat_message_search"
READ_TOOL = "mcp__claude_ai_Microsoft_365__read_resource"

SCRIPT_EVERY, BOARD_EVERY, TEAMS_EVERY = 300, 120, 600
WATCH_FRESH = 600       # a wake watch that touched board.WAKE_WATCH this recently is reading
REWAKE_AFTER = 900
COMMENT_GRACE = 180     # the page's comment gets this long to wake the manager first
ELSEWHERE_WAIT = 600    # a poster card "Replied in cmux" the gone reads have not closed by then wakes the manager
CHAT_WINDOW = 1800      # chat read back at least this far, enough for the 15-minute second wake
SETTINGS_IDLE_EVERY = 600  # settings/manager while no manager runs, for `manager` in the shell
CONTROL_EXPIRY = 1200   # a request older than this is failed "expired" (references/board.md)
KEEP_READS = 3600       # read results are deleted after this
QUEUE_TRIES = 3         # a doc that went out alone this many times and never landed is dropped
QUEUE_BYTES = 800 * 1024  # under ArtifactData's 1 MiB batch body
GONE_READS = 20         # gone cards read per round, one get each
CONTEXT_WAKE = MANAGER_COMPACT_PCT - 3
FINAL_REPORT_HOUR = 18  # local time
# The log line that ends each self_cmd.sh run well. A restart's earlier lines read SENT and EXITED too.
FINAL = {"compact": ("COMPACTED", "NUDGED"), "restart": ("restart done",), "end": ("EXITED",)}


def now():
    return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)


def iso(t):
    return t.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def age(stamp):
    """Seconds since an ISO time, or None."""
    t = alerts.parse(stamp)
    return (now() - t).total_seconds() if t else None


def load(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save(path, data):
    board.write_atomic(path, data)


@contextlib.contextmanager
def locked():
    """The poster's loop and its script process share the state files. Never nest."""
    os.makedirs(STATE, exist_ok=True)
    with open(LOCK, "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def times():
    return load(TIMES, {})


def set_times(**changes):
    """Merge CHANGES into the sweep's clock file (None removes a key)."""
    with locked():
        t = load(TIMES, {})
        for k, v in changes.items():
            if v is None:
                t.pop(k, None)
            else:
                t[k] = v
        save(TIMES, t)


def due(key, every):
    return time.time() - times().get(key, 0) >= every


def watched():
    """True while a `watch.py --wake` reads the log, so a manager will act on its lines."""
    try:
        return time.time() - os.path.getmtime(board.WAKE_WATCH) < WATCH_FRESH
    except OSError:
        return False


# ---------- wake log ----------

def wake(key, line, session, rewake=False):
    """Append LINE to wake.log unless KEY already woke this manager session. With rewake,
    a key still open after REWAKE_AFTER wakes once more, marked "still open"."""
    with locked():
        seen, mark = load(SEEN, {}), None
        if session and seen.get("session") != session:
            # A new manager: its keys start over, and watch.py --fresh starts reading here.
            seen, mark = {"session": session, "keys": {}}, f"{iso(now())} # session {session}\n"
        seen.setdefault("keys", {})
        hit, t = seen["keys"].get(key), time.time()
        if hit and not (rewake and hit["n"] == 1 and t - hit["at"] >= REWAKE_AFTER):
            return
        seen["keys"][key] = {"at": hit["at"] if hit else t, "n": hit["n"] + 1 if hit else 1}
        if len(seen["keys"]) > 2000:  # keep the newest
            seen["keys"] = dict(sorted(seen["keys"].items(), key=lambda kv: kv[1]["at"])[-1000:])
        save(SEEN, seen)
        with open(WAKE_LOG, "a") as f:
            f.write((mark or "") + f"{iso(now())} {line if not hit else 'still open: ' + line}\n")


def failed(what, err, session, count=False):
    """Say a failing step at most once an hour. With count, only on its third failure in a
    row, since the artifact store flaps and comes back on its own."""
    if count:
        with locked():
            t = load(TIMES, {})
            fails = t.setdefault("fails", {})
            fails[what] = fails.get(what, 0) + 1
            save(TIMES, t)
        if fails[what] < 3:
            return
    wake(f"failed:{what}:{now().strftime('%Y%m%d%H')}", f"sweep failed {what}: {err}"[:300], session)


def succeeded(what):
    if what in (times().get("fails") or {}):
        with locked():
            t = load(TIMES, {})
            (t.get("fails") or {}).pop(what, None)
            save(TIMES, t)


# ---------- board docs for the poster's batches ----------

def queue_docs(writes):
    """Queue docs for the poster's next batch. The page shows only the newest alerts doc,
    so a newer one replaces any still waiting in its collection."""
    with locked():
        new = {w["collection"] for w in writes}
        q = [e for e in load(QUEUE, []) if e["write"]["collection"] not in new]
        q += [{"write": w, "tries": 0} for w in writes]
        save(QUEUE, q)


def queued(room, session=None):
    """Queued docs for the next batch: only those whose file is still there, within the
    batch's size limit. Once a batch with them was rebuilt (it never landed), the doc
    that has gone out most goes out alone, so a bad doc fails by itself and is dropped
    after QUEUE_TRIES, and the healthy ones wait a round."""
    out, size, dropped = [], 0, []
    with locked():
        q, keep = load(QUEUE, []), []
        for e in q:
            try:
                e["size"] = os.path.getsize(e["write"]["file_path"])
            except OSError:
                dropped.append(e["write"])
                continue
            if e["tries"] >= QUEUE_TRIES:
                dropped.append(e["write"])
                continue
            keep.append(e)
        retried = [e for e in keep if e["tries"]]
        for e in [max(retried, key=lambda x: x["tries"])] if retried else keep:
            if len(out) < max(room, 0) and size + e["size"] <= QUEUE_BYTES:
                out.append(e["write"])
                size += e["size"]
                e["tries"] += 1
        if len(keep) != len(q) or out:
            save(QUEUE, keep)
    for w in dropped:
        failed(f"doc {w['collection']}", f"{w['doc_id']} never reached the board, dropped", session)
    return out


def docs_landed(doc_ids):
    """The batch landed, or the board already had these docs: take them off the queue."""
    gone = set(doc_ids)
    with locked():
        q = load(QUEUE, [])
        left = [e for e in q if e["write"]["doc_id"] not in gone]
        if len(left) != len(q):
            save(QUEUE, left)


def printed_doc(out, collection):
    """The set write for a doc a board.py command printed as doc_id and file_path lines."""
    lines = dict(l.split(" ", 1) for l in out.splitlines() if l.startswith(("doc_id ", "file_path ")))
    if "doc_id" in lines and "file_path" in lines:
        return {"op": "set", "collection": collection, "doc_id": lines["doc_id"].strip(),
                "file_path": lines["file_path"].strip()}
    return None


def run(script, *args, timeout=180):
    res = subprocess.run([sys.executable, os.path.join(HERE, script), *args], capture_output=True,
                         text=True, timeout=timeout, stdin=subprocess.DEVNULL)
    if res.returncode:
        raise RuntimeError((res.stderr.strip().splitlines() or [f"rc={res.returncode}"])[-1][:200])
    return res.stdout


def alert_lines(out, session):
    """Act on alerts.py's action lines. Returns the cards still to read."""
    reads = []
    for line in out.splitlines():
        if line.startswith("board doc_id "):
            m = re.match(r"board doc_id (\S+) file_path (\S+)", line)
            if m:
                queue_docs([{"op": "set", "collection": "alerts", "doc_id": m.group(1), "file_path": m.group(2)}])
        elif line.startswith(("agent ", "needs-you ", "resolved ")):
            # alerts.py prints an agent line again for its retry an hour on: a new key then.
            wake(f"alert:{line}:{now().strftime('%Y%m%d%H')}", "alert " + line, session)
        elif line.startswith("read "):
            _, channel, mid = line.split()[:3]
            reads.append((channel, mid))
    return reads


# ---------- script steps, in their own process ----------

def start_script(session, rollcall_path):
    """Start the 5-minute steps in the background unless they run already, so a slow
    GitLab call never holds up the poster's cards."""
    if not due("script", SCRIPT_EVERY):
        return
    try:
        # A pass takes 14 minutes at most (its timeouts). An older pid file is from a
        # child that was killed hard, or names a pid now used by something else.
        if time.time() - os.path.getmtime(SCRIPT_PID) < 900:
            os.kill(int(open(SCRIPT_PID).read().strip()), 0)
            return  # still running
    except (OSError, ValueError):
        pass
    set_times(script=time.time())
    proc = subprocess.Popen([sys.executable, os.path.abspath(__file__), "script", session or "-",
                             rollcall_path or "-"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, start_new_session=True)
    with open(SCRIPT_PID, "w") as f:
        f.write(str(proc.pid))


def script_pass(session, rollcall_doc):
    local = now().astimezone(board.LOCAL_TZ)
    daily = bool(board.ME_GL and (board.EPIC_GROUP or board.ISSUE_PROJECT))  # the Daily report is set up (need_scope)
    if daily and local.hour >= 6:
        try:
            run("board.py", "daily", "snapshot", timeout=300)
        except Exception as err:
            failed("daily snapshot", err, session)
    try:
        alert_lines(run("alerts.py", "tick"), session)
    except Exception as err:
        failed("alerts tick", err, session)
    # Once a day, not once a session: a restart after 18:00 must not ask again.
    date = local.date().isoformat()
    vault = os.path.expanduser(board.VAULT_DAILY) if board.VAULT_DAILY else None
    if daily and local.hour >= FINAL_REPORT_HOUR and times().get("final") != date \
            and not (vault and os.path.exists(os.path.join(vault, f"{date}.md"))):
        set_times(final=date)
        wake(f"final:{date}", f"daily final-due {date}", session)
    ctx = ((rollcall_doc or {}).get("manager") or {}).get("ctx_pct")
    if ctx is not None and ctx >= CONTEXT_WAKE:
        since = times().get("context_since") or iso(now())
        set_times(context_since=since)
        wake(f"context:{since}", f"context {ctx}%", session, rewake=True)
    elif ctx is not None:
        set_times(context_since=None)


# ---------- reads for the Haiku ----------

def artifact_read(kind, collection, out, action="query", **extra):
    inp = {"action": action, "url": BOARD, "collection": collection, "out_dir": out}
    inp.update(extra)
    return {"tool": "ArtifactData", "input": inp, "kind": kind}


def reads_due(session):
    """The tool calls due this pass, or []. Marks them as asked for. Called only while a
    manager runs with a wake watch."""
    t, reads, marks = now(), [], {}
    out = os.path.join(READ_DIR, t.strftime("%Y%m%dT%H%M%SZ"))
    if due("board", BOARD_EVERY):
        marks["board"] = time.time()
        reads += [
            artifact_read("settings", "settings", os.path.join(out, "settings"), "get", doc_id="manager"),
            artifact_read("decisions", "decisions", os.path.join(out, "decisions"),
                          query={"where": [["status", "==", "answered"]], "limit": 100}),
            artifact_read("chat", "chat", os.path.join(out, "chat"),
                          query={"where": [["at", ">=", chat_since(t)]], "limit": 500}),
            artifact_read("control", "control", os.path.join(out, "control"),
                          query={"where": [["status", "in", ["requested", "acting"]]], "limit": 100}),
        ]
        reads += [artifact_read("gone-card", "decisions", os.path.join(out, "gone", d), "get", doc_id=d)
                  for d in board.gone_cards(GONE_READS)]
    if due("teams", TEAMS_EVERY):
        marks["teams"] = time.time()
        if load(CONFIG, {}).get("teams") == "manager":
            wake(f"sweep-due:{t.strftime('%H%M')}", "alerts sweep-due (sweep.json hands the Teams search to you)", session)
        else:
            try:
                plan = json.loads(run("alerts.py", "search-reads"))
            except Exception as err:
                failed("alerts search-reads", err, session)
                plan = {"searches": []}
            if plan.get("gap"):
                wake("gap:" + plan["gap"][0], f"alerts gap {plan['gap'][0]} to {plan['gap'][1]}: no sweep covered it", session)
            for i, s in enumerate(plan["searches"]):
                reads.append({"tool": SEARCH_TOOL, "input": s, "kind": "alert-search", "to": plan["to"], "index": i})
    if marks:
        set_times(**marks)
    return reads


def chat_since(t):
    """Back to the last chat read that worked (less 5 minutes), at least CHAT_WINDOW and at
    most a day, so chat sent while the sweep was stopped is still seen."""
    ok = times().get("chat_ok")
    back = max(CHAT_WINDOW, min(86400, time.time() - ok + 300)) if ok else CHAT_WINDOW
    return iso(t - datetime.timedelta(seconds=back))


def settings_due():
    """While no manager runs: only the settings read, every SETTINGS_IDLE_EVERY."""
    if not due("settings_idle", SETTINGS_IDLE_EVERY):
        return []
    set_times(settings_idle=time.time())
    out = os.path.join(READ_DIR, now().strftime("%Y%m%dT%H%M%SZ"))
    return [artifact_read("settings", "settings", os.path.join(out, "settings"), "get", doc_id="manager")]


def old_enough(stamp):
    """True once STAMP is COMMENT_GRACE old, or when it is missing or unreadable."""
    waited = age(stamp)
    return waited is None or waited >= COMMENT_GRACE


def prune_reads():
    """Delete read results older than KEEP_READS."""
    for path in glob.glob(os.path.join(READ_DIR, "*")):
        try:
            if time.time() - os.path.getmtime(path) > KEEP_READS:
                shutil.rmtree(path) if os.path.isdir(path) else os.remove(path)
        except OSError:
            pass


def write_reads(reads, round_no=1):
    if not reads:
        return None
    prune_reads()
    os.makedirs(os.path.dirname(READS), exist_ok=True)
    with open(READS, "w") as f:
        json.dump({"at": iso(now()), "round": round_no, "reads": reads}, f, indent=1)
    return READS


# ---------- results, from the poster's own transcript ----------

def poster_transcript():
    """The live poster's transcript: with two posters of one name (22 Oct 2026, after a
    /login switch), the one written to most recently."""
    paths = [board.transcript_path(a.get("sessionId")) for a in agents() or []
             if a.get("kind") == "background" and a.get("name") == POSTER]
    paths = [p for p in paths if p]
    return max(paths, key=os.path.getmtime) if paths else None


def tool_calls(path, since):
    """[(name, input, result text, is_error)] for the tool calls made at or after SINCE."""
    size = os.path.getsize(path)
    with open(path, encoding="utf-8", errors="replace") as f:
        f.seek(max(0, size - 8 * 1024 * 1024))
        if f.tell():
            f.readline()  # a partial line
        uses, results = {}, {}
        for line in f:
            if '"tool_use"' not in line and '"tool_result"' not in line:
                continue
            try:
                e = json.loads(line)
            except ValueError:
                continue
            content = (e.get("message") or {}).get("content")
            for b in content if isinstance(content, list) else []:
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "tool_use" and (e.get("timestamp") or "") >= since:
                    uses[b["id"]] = (b.get("name"), b.get("input") or {})
                elif b.get("type") == "tool_result" and b.get("tool_use_id") in uses:
                    c = b.get("content")
                    text = c if isinstance(c, str) else "".join(
                        x.get("text", "") for x in c or [] if isinstance(x, dict))
                    results[b["tool_use_id"]] = (text, bool(b.get("is_error")))
    return [(uses[i][0], uses[i][1], *results[i]) for i in uses if i in results]


def match(reads, calls):
    """Pair each read with the latest call of its tool whose input holds the read's input."""
    used, out = set(), []
    for r in reads:
        found = None
        for n, (name, inp, text, err) in enumerate(calls):
            if n not in used and name == r["tool"] and all(inp.get(k) == v for k, v in r["input"].items()):
                found = n
        if found is not None:
            used.add(found)
            out.append((r, calls[found][2], calls[found][3]))
        else:
            out.append((r, None, True))
    return out


def json_objects(text):
    """The objects in a result made of JSON values one after another (Teams search)."""
    dec, i, out = json.JSONDecoder(), 0, []
    while i < len(text):
        while i < len(text) and text[i] in " \r\n\t,":
            i += 1
        if i >= len(text):
            break
        try:
            obj, i = dec.raw_decode(text, i)
        except ValueError:
            break
        out.extend(obj if isinstance(obj, list) else [obj])
    return out


def saved_docs(r, text):
    """{doc id: (doc, version)} for an ArtifactData read saved under its out_dir."""
    versions = dict(re.findall(r'- "([^"]+)"\s+\d+ bytes\s+version (\d+)', text or ""))
    docs = {}
    for path in glob.glob(os.path.join(r["input"]["out_dir"], "**", "*.json"), recursive=True):
        doc_id = os.path.basename(path)[:-5]
        docs[doc_id] = (load(path, {}), int(versions[doc_id]) if doc_id in versions else None)
    return docs


def handle_settings(docs):
    doc = next(iter(docs.values()), (None,))[0]
    if isinstance(doc, dict):
        save_pick(doc.get("model"), doc.get("effort"), doc.get("at"))


def handle_decisions(docs, session):
    """Wake the manager for each answer from the page. A poster card answered "Replied in
    cmux" is the gone reads' to close (handle_gone), so it wakes once, and only when they
    have not after ELSEWHERE_WAIT: its session may still show the ask. A hand-made one
    sends no comment, so it wakes at once."""
    poster = None
    for doc_id, (d, _) in docs.items():
        elsewhere = d.get("answer_kind") == board.ELSEWHERE
        if d.get("status") == "answered" and elsewhere:
            if poster is None:
                poster = board.carded_docs()
            waited = age(d.get("answered_at"))
            if doc_id in poster and (waited is None or waited < ELSEWHERE_WAIT):
                continue
        if d.get("status") == "answered" and (elsewhere or old_enough(d.get("answered_at"))):
            answer = " ".join(str(d.get("answer") or "").split())[:120]
            imgs = f" [{len(d['answer_images'])} images]" if d.get("answer_images") else ""
            wake(f"decision:{doc_id}:{d.get('answered_at')}",
                 f"decision {doc_id} {d.get('workspace') or '?'} | {d.get('answer_kind') or '?'}: {answer}{imgs}",
                 session, rewake=not elsewhere)


def handle_chat(docs, session):
    replied = {i[:-2] for i in docs if i.endswith("-r")} | {d.get("reply_to") for d, _ in docs.values()}
    for doc_id, (d, _) in docs.items():
        if doc_id.endswith("-r") or d.get("from") != "user" or d.get("via") == "terminal" \
                or doc_id in replied or not old_enough(d.get("at")):
            continue
        text = " ".join(str(d.get("text") or "").split())[:160]
        imgs = f" [{len(d['images'])} images]" if d.get("images") else ""
        line = f"mr {d['mr']} {doc_id} | {text}{imgs}" if d.get("mr") else f"chat {doc_id} | {text}{imgs}"
        wake(f"chat:{doc_id}", line, session, rewake=True)


def log_verdict(control_id, action):
    """The last self_cmd.sh line for this control: (status, line) once it finished, else None."""
    try:
        with open(SELF_CMD_LOG) as f:
            lines = [l.strip() for l in f if f" {control_id} " in l]
    except OSError:
        return None
    if not lines:
        return None
    last = lines[-1]
    if any(m in last for m in FINAL[action]):
        return "done", last
    if "gave up" in last:
        return "failed", last
    return None


def handle_control(docs, session):
    """Wake the manager for requests the comment did not bring in; expire old ones and
    close finished self_cmd.sh runs by script. Returns pinned updates for a batch."""
    updates, t = [], now()
    for doc_id, (d, version) in docs.items():
        action, status, waited = d.get("action"), d.get("status"), age(d.get("at"))
        data = None
        if status == "requested" and action == "start":
            # The page offers Start whenever roll calls lag; a manager is already running.
            data = {"status": "done", "note": "a manager is already running", "done_at": iso(t)}
        elif status == "requested" and waited is not None and waited >= CONTROL_EXPIRY:
            data = {"status": "failed", "note": "expired", "done_at": iso(t)}
        elif status == "requested" and action == "relink":
            # No comment grace: after a switch the manager's board watch is usually down.
            start_relink(doc_id, session)
            data = {"status": "acting", "note": "checking the poster and doorman"}
        elif status == "acting" and action == "relink":
            done = load(relink_path(doc_id), None)
            if done and d.get("result") != done["result"]:
                data = {"result": done["result"]}  # relink() woke the manager already
            elif not done and waited is not None and waited >= CONTROL_EXPIRY:
                data = {"status": "failed", "note": "the checks never finished", "done_at": iso(t)}
        elif status == "requested" and old_enough(d.get("at")):
            path = f" {d['path']}" if d.get("path") else ""
            wake(f"control:{doc_id}", f"control {doc_id} {action}{path}", session, rewake=True)
        elif status == "acting" and action in FINAL:
            verdict = log_verdict(doc_id, action)
            if verdict:
                data = {"status": verdict[0], "note": verdict[1][-300:], "done_at": iso(t)}
        if data and version:
            updates.append({"op": "update", "collection": "control", "doc_id": doc_id,
                            "data": data, "if_version": version})
    return updates


def handle_gone(results, session=None, room=board.BATCH_MAX):
    """Withdraw the gone cards (board.gone_cards) still open, pinned so an answer from
    the page at the same moment wins: at most ROOM updates, one batch. Every card read
    is marked read, whatever came back, so the next round reads others first; one read
    closed (withdrawn, done, or not on the board) leaves them (board.close_gone). An
    answered one stays until the manager has typed it, unless the user pressed "Replied
    in cmux": that one goes to done the same way. A failed read closes none.
    An open card read with no version means the result's format moved: said, not
    guessed."""
    updates, read, closed = [], set(), set()
    for r, text, err in results:
        doc_id = r["input"]["doc_id"]
        read.add(doc_id)
        if err:
            continue
        # ArtifactData's own words for a get of a missing doc, not flagged as an error
        # (checked against the live board, 23 Oct 2026).
        if (text or "").startswith("No document"):
            closed.add(doc_id)
            continue
        d, version = saved_docs(r, text).get(doc_id, (None, None))
        status = d.get("status") if isinstance(d, dict) else None
        elsewhere = status == "answered" and d.get("answer_kind") == board.ELSEWHERE
        if (status == "open" or elsewhere) and not version:
            failed("gone card version", f"{doc_id} read {status} with no version: has the get result changed?", session)
        elif status == "open" and len(updates) < room:
            updates.append({"op": "update", "collection": "decisions", "doc_id": doc_id,
                            "data": {"status": "withdrawn", "note": "no longer waiting in the session",
                                     "done_at": iso(now())},
                            "if_version": version})
        elif elsewhere and len(updates) < room:
            updates.append({"op": "update", "collection": "decisions", "doc_id": doc_id,
                            "data": {"status": "done", "note": "answered in the session", "done_at": iso(now())},
                            "if_version": version})
        elif status in ("withdrawn", "done"):
            closed.add(doc_id)
    if read:
        board.close_gone(read, closed)
    if updates:
        board.mark_withdraw_sent(u["doc_id"] for u in updates)
    return updates


# ---------- relink: the checks after an account switch ----------

def relink_path(doc_id):
    return os.path.join(STATE, f"relink-{doc_id}.json")


def start_relink(doc_id, session):
    """Run the relink checks once per control, detached: the selftest needs the poster,
    and the poster is the process that called this."""
    for old in glob.glob(relink_path("*") + "*"):  # results and their .started markers
        if time.time() - os.path.getmtime(old) > RELINK_KEEP:
            os.remove(old)
    marker = relink_path(doc_id) + ".started"
    if os.path.exists(marker):
        return
    open(marker, "w").close()
    subprocess.Popen([sys.executable, os.path.abspath(__file__), "relink", doc_id, session or "-"],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True)


def ensure_line(script):
    """`<script> ensure`, as one short line: its verdict, and any duplicate it stopped."""
    name = script[:-3]
    swept = sweep_age()
    if script == "poster.py" and swept is not None and swept < 120 \
            and not any(a.get("name") == POSTER for a in agents() or []):
        # Right after a switch `claude agents` can hide the poster that just ran this
        # sweep: ensure would start a second one.
        return f"{name} live (swept {swept:.0f}s ago) but hidden from claude agents, not started"
    try:
        res = subprocess.run([sys.executable, os.path.join(HERE, script), "ensure"], capture_output=True,
                             text=True, timeout=120, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as err:
        return f"{name} FAILED ensure: {err}"[:160]
    verdict = (res.stdout.strip().splitlines() or [f"FAILED rc={res.returncode}"])[0]
    stopped = sum(l.startswith("STOPPED duplicate") for l in res.stderr.splitlines())
    return f"{name} {verdict}" + (f" (stopped {stopped} duplicate)" if stopped else "")


def relink(doc_id, session):
    """The script half of a relink control: one poster, one doorman, a read that makes
    the round trip. Saves the result for handle_control to put on the doc, and wakes the
    manager with it. DOC_ID "-" runs them with no control doc."""
    try:
        result = "; ".join([ensure_line("poster.py"), ensure_line("doorman.py"), "selftest " + selftest()])
    except Exception as err:  # a detached run has no other way to say it broke
        result = f"FAILED {err!r}"[:300]
    if doc_id != "-":
        save(relink_path(doc_id), {"result": result, "at": iso(now())})
    wake(f"relink:{doc_id}:{iso(now())}" if doc_id == "-" else f"relink:{doc_id}",
         f"control {doc_id} relink | {result}", session)
    return result


def selftest(wait=SELFTEST_WAIT):
    """One board read through the poster: "OK in <n>s" or "FAILED <why>"."""
    test_id, start = f"{int(time.time())}-{os.getpid()}", time.time()
    ask, result = selftest_path("ask", test_id), selftest_path("result", test_id)
    os.makedirs(SELFTEST, exist_ok=True)
    save(ask, {"id": test_id, "at": iso(now())})
    while time.time() - start < wait:
        res = load(result, None)
        if res:
            os.remove(result)
            return selftest_line(res, time.time() - start)
        time.sleep(5)
    with locked():
        taken = not os.path.exists(ask)
        if not taken:
            os.remove(ask)
    return (f"FAILED the poster took the read but sent no result in {wait // 60} min" if taken
            else f"FAILED no poster pass took the read in {wait // 60} min")


def selftest_line(res, secs):
    return f"OK in {secs:.0f}s" if res.get("ok") else f"FAILED {res.get('reason') or 'error'}"


def selftest_path(kind, test_id):
    return os.path.join(SELFTEST, f"{kind}-{test_id}.json")


def selftest_reads():
    """One read per selftest asked for, each once: the smallest control query."""
    with locked():
        asks = sorted(glob.glob(selftest_path("ask", "*")))
        for path in asks:
            os.remove(path)
    stamp = now().strftime("%Y%m%dT%H%M%SZ")
    reads = []
    for path in asks:
        test_id = os.path.basename(path)[len("ask-"):-len(".json")]
        out = os.path.join(READ_DIR, f"{stamp}-selftest-{test_id}", "selftest")
        reads.append({**artifact_read("selftest", "control", out, query={"limit": 1}), "id": test_id})
    return reads


def selftest_result(r, text, err):
    """What read_done saves for the selftest read R."""
    if text is None:
        reason = "no result: the poster's transcript has no such call"
    elif err:
        reason = " ".join(text.split())[:160] or "error"
    else:
        reason = None
    return {"id": r.get("id"), "ok": not err, "reason": reason, "at": iso(now())}


def read_done(path, session):
    """Take the results of a READS file from the poster's transcript and act on them.
    Returns (follow-up reads, pinned control updates, pinned card withdrawals)."""
    job = load(path, {})
    tx = poster_transcript()
    calls = tool_calls(tx, job.get("at") or "") if tx else []
    paired = match(job.get("reads") or [], calls)
    follow, writes, withdrawals = [], [], []
    searches, cards, gone = [], [], []
    for r, text, err in paired:
        kind = r["kind"]
        if kind == "selftest":
            save(selftest_path("result", r["id"]), selftest_result(r, text, err))
            continue
        if kind == "gone-card":  # a failed read too: it still counts as read (handle_gone)
            gone.append((r, text, err))
            continue
        if err:
            # A card not read stays pending and comes back next round. No settings doc
            # until you save one is normal.
            if kind not in ("alert-card", "settings"):
                failed(f"read {kind}", "no result" if text is None else (text or "error")[:120], session, count=True)
            continue
        succeeded(f"read {kind}")
        if kind == "settings":
            handle_settings(saved_docs(r, text))
        elif kind == "decisions":
            handle_decisions(saved_docs(r, text), session)
        elif kind == "chat":
            handle_chat(saved_docs(r, text), session)
            set_times(chat_ok=time.time())
        elif kind == "control":
            writes += handle_control(saved_docs(r, text), session)
        elif kind == "alert-search":
            searches.append((r, text))
        elif kind == "alert-health":
            hp = os.path.join(READ_DIR, f"health-{int(time.time())}.json")
            save(hp, {"hits": [h for h in json_objects(text) if h.get("id")]})
            try:
                for line in run("alerts.py", "search-health", hp).splitlines():
                    if line.startswith("unhealthy "):
                        wake(f"unhealthy:{now().strftime('%Y%m%d%H')[:-1]}", "alerts " + line, session)
            except Exception as err:
                failed("alerts search-health", err, session)
        elif kind == "alert-card":
            os.makedirs(READ_DIR, exist_ok=True)
            cp = os.path.join(READ_DIR, f"card-{r['id']}.json")
            with open(cp, "w") as f:
                f.write(text)
            cards.append(cp)
    if gone:
        withdrawals = handle_gone(gone, session)
    if searches:
        files, complete = [], len(searches) == sum(1 for r, *_ in paired if r["kind"] == "alert-search")
        for n, (r, text) in enumerate(searches):
            objs = json_objects(text)
            more = next((o.get("nextOffset") for o in objs if o.get("moreResults")), None)
            fp = os.path.join(READ_DIR, f"search-{int(time.time())}-{n}.json")
            save(fp, {"search": r["input"], "hits": [o for o in objs if o.get("id")], "more": more})
            files.append((fp, r))
        try:
            args = [fp for fp, _ in files] + (["--to", searches[0][0]["to"]] if complete else [])
            out = run("alerts.py", "search-ingest", *args)
        except Exception as err:
            failed("alerts search-ingest", err, session)
            out = ""
        for line in out.splitlines():
            bits = line.split()
            if bits[:1] == ["read"] and len(bits) >= 3:
                follow.append(card_read(bits[1], bits[2]))
            elif bits[:1] == ["more"] and len(bits) == 3:
                r = files[int(bits[1])][1]
                follow.append({**r, "input": {**r["input"], "offset": int(bits[2])}})
            elif line == "health":
                follow.append({"tool": SEARCH_TOOL, "kind": "alert-health", "input": {
                    "query": "*", "afterDateTime": iso(now() - datetime.timedelta(hours=1)), "limit": 1}})
    if cards:
        try:
            follow += [card_read(c, m) for c, m in alert_lines(run("alerts.py", "ingest", *cards), session)]
        except Exception as err:
            failed("alerts ingest", err, session)
    # The board reads' folder is done with; search and card files go with prune_reads.
    for r, *_ in paired:
        out_dir = r["input"].get("out_dir")
        if out_dir:
            shutil.rmtree(os.path.dirname(out_dir), ignore_errors=True)
    return follow, writes, withdrawals


def card_read(channel, mid):
    uri = (f"teams:///teams/{alerts.TEAM}/channels/{urllib.parse.quote(channel, safe='')}"
           f"/messages/{mid}")
    return {"tool": READ_TOOL, "input": {"uri": uri}, "kind": "alert-card", "id": mid}


def heartbeat():
    os.makedirs(STATE, exist_ok=True)
    open(SWEEP_AT, "w").close()


def sweep_age():
    """Seconds since the last sweep pass, or None when none ever ran."""
    try:
        return time.time() - os.path.getmtime(SWEEP_AT)
    except OSError:
        return None


if __name__ == "__main__":
    if sys.argv[1:2] == ["script"] and len(sys.argv) == 4:
        session = None if sys.argv[2] == "-" else sys.argv[2]
        try:
            script_pass(session, load(sys.argv[3], None) if sys.argv[3] != "-" else None)
        finally:
            try:
                os.remove(SCRIPT_PID)
            except OSError:
                pass
    elif sys.argv[1:2] == ["relink"] and len(sys.argv) == 4:
        print(relink(sys.argv[2], None if sys.argv[3] == "-" else sys.argv[3]))
    elif sys.argv[1:] == ["selftest"]:
        line = selftest()
        print(line)
        sys.exit(0 if line.startswith("OK") else 1)
    else:
        print(__doc__)
