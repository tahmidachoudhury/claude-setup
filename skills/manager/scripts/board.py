#!/usr/bin/env python3
"""Build the Manager Board's documents, so each write is one ArtifactData call.

  board.py rollcall [--state REF=STATE]... [--note REF=TEXT]...
      Runs rollcall.py --json, classifies each session (working, agents,
      waiting, done, stalled, hung, dead) and writes one roll-call document to a
      JSON file. Prints its doc id, the file and the count line. Write it
      with ArtifactData set, collection "rollcalls", that doc id and
      file_path. Every roll call is a new document, so no version pin.
      --state and --note record your own reading of a session. They carry
      to later roll calls until the session's raw state changes. An empty
      value (--note REF=) clears one. A workspace whose item came from its
      branch's open MR gets the ref in front of its title (name_workspace),
      printed as a `renamed` line.

  board.py id REF
      Prints a new decision id and opened_at for workspace REF.

  board.py chatsync [--transcript PATH] [--since ISO] [--existing-dir DIR]
                   [--cursor-out PATH] [--limit N] [--dry-run]
      Mirrors the user's terminal messages, the manager's replies, and the manager's
      reports at the end of turns started by events (watch events, idle notices,
      comments), into board chat docs. Reads this session's transcript, writes one JSON file per new doc and
      prints the ArtifactData batch writes, 50 a batch. A cursor keeps each run to
      what is new. A reply waits until its turn has ended. --existing-dir skips doc ids
      already on the board (the folder an ArtifactData list of chat saved to).
      The Board poster runs it (scripts/poster.py): --cursor-out writes the new cursor
      to a side file it moves into place once the batch lands, and --limit caps one run.

  board.py daily snapshot [--reconstruct] [--force]
      Writes the start-of-day baseline of your open work (the epics and issues set in
      MANAGER_EPIC_GROUP and MANAGER_ISSUE_PROJECT, in their state labels) to
      ~/.local/state/manager/daily/<local date>-start.json, once a day.
      --reconstruct rebuilds it as of 00:00 local time from GitLab history (label events,
      closed and created times), for a day that had no morning snapshot.

  board.py daily report [--date D] [--board-dir DIR] [--final]
      Compares now with that baseline. Prints the markdown summary (TL;DR first) and
      writes the reports/<date> doc to ~/.local/state/manager/daily/<date>-report.json
      for ArtifactData. DIR holds an ArtifactData list of decisions and rollcalls saved
      with out_dir, for the decisions answered and the time sessions waited on you.
      --final (the 18:00 and wrap-up run) also writes the markdown to
      $MANAGER_DAILY_VAULT/<date>.md, when that is set. It rebuilds from the baseline, GitLab, mr-watch's
      state and the board db alone; for a past --date, counts stop at that day's end.

  board.py status [REF]
      Prints the manager's own status line, parsed (model, ctx, 5h and weekly
      windows, account), as JSON. REF defaults to this session's workspace.
      The roll call doc carries the same thing as its `manager` field.

The schema and the rhythm are in ../references/board.md.
"""
import contextlib
import datetime
import difflib
import fcntl
import glob
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from cmuxlib import DASHBOARD, SELF, cmux, config, local_tz, run, workspaces  # noqa: E402
STATE_DIR = os.path.join(os.environ.get("TMPDIR", "/tmp"), "manager-board")
OVERRIDES = os.path.join(STATE_DIR, "overrides.json")
# Every session question the roll call has turned into a card: {ask key: {cards, posted}}.
CARDED = os.path.expanduser("~/.local/state/manager/carded.json")
# Sessions you opened yourself and asked the manager to manage: {"manage": [ref, ...]}.
MANAGED = os.path.expanduser("~/.local/state/manager/managed.json")
# The board URL, saved once after you publish your copy (references/board.md, Set up
# your own board). The doorman and the Board poster read it from here.
BOARD_URL_FILE = os.path.expanduser("~/.local/state/manager/board-url")
# Lines for the manager from the Board poster's sweep (sweep.py), passed on by watch.py --wake.
WAKE_LOG = os.path.expanduser(os.environ.get("MANAGER_WAKE_LOG") or "~/.local/state/manager/wake.log")
# Touched by a running `watch.py --wake`: the sweep runs only while someone reads the log.
WAKE_WATCH = WAKE_LOG + ".watching"
STATES = ("working", "agents", "waiting", "done", "stalled", "hung", "dead")
MR_WATCHER = "MR Watcher"   # the watcher's workspace title; it gets its own panel, not a row
MR_STATE = os.path.expanduser(os.environ.get("MR_WATCH_STATE") or "~/.local/state/mr-watch/state.json")
NEEDS_YOU = ("NEW", "PUSHED", "READY", "REPLIED", "TODO")
GENERIC_ASKS = ("Claude is waiting for your input", "Claude needs your permission")
# The page's "Replied in cmux" button: the user answered in the session itself, so
# nothing is typed and the sweep closes the card once the session shows the ask gone.
ELSEWHERE, ELSEWHERE_ANSWER = "elsewhere", "Replied in cmux"
NOW = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
GONE_AFTER = 180  # a card's ask seen answered on passes this far apart: withdraw it
GIVE_UP = 86400   # a gone card read this long without closing (answered, failing reads) is dropped
# Roll call sources whose failure can hide a session (rollcall.collect): then nothing is gone.
HIDES_SESSIONS = {"claude agents --json", "cmux workspace list", "ps"}
BATCH_MAX = 50    # writes in one ArtifactData batch
CHAT_BATCH_BYTES = 512 * 1024  # chatsync's docs in one batch, under its 1 MiB body beside the cards
# A closed gone card's ledger entry stays this long, stripped to its key: doc ids come from
# the ask key, so an ask carded again under a forgotten key would name docs the board
# already holds, be refused as written, and never show.
PRUNE_AFTER = 30 * 86400


def iso(t):
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def board_url():
    """The saved board URL, or None before you set one up or while config.json turns the
    board off. Every script gets the URL here, so Off stops the poster and doorman too."""
    if not config()["board"]["enabled"]:
        return None
    try:
        with open(BOARD_URL_FILE) as f:
            url = f.read().strip()
    except OSError:
        return None
    return url if url.startswith("https://") else None


def auto_state(r, span):
    """First reading from the roll call, per the table in SKILL.md. Busy and claimed idle
    rows are timed by their transcripts and judged by stalls.py, so the rule has one home.
    Hook events are not used: the buffer covers only the last hour, and a replay can come
    back empty (21 Oct 2026: every busy row read hung, healthy background watches too).
    A busy or claimed idle session waiting on background agents it launched, with no
    popup open, is "agents" (stalls.session_state), and its row gets `agents` (their
    descriptions) for the note. An unread ring is "waiting" first, whatever the agents do.
    `span` is kept for callers."""
    status, ring = r.get("status"), r.get("waitingMin")
    if r["ref"] == "background":
        return {"blocked": "waiting", "waiting": "waiting", "idle": "done", "done": "done"}.get(status, "working")
    if status == "no claude":
        return "dead"
    if status == "waiting":
        return "waiting"
    if ring is not None and status != "busy":
        return "waiting"
    try:
        import stalls  # here, not at the top: stalls imports this module
        if status == "busy":
            return stalls.busy_state(r, look=not own_session(r["ref"], r))
        if not r.get("claim"):
            return "done"
        quiet, agents, ask = stalls.session_state(r)
    except Exception as err:  # one unreadable session, or a broken stalls.py, must not stop the roll call
        print(f"state check {r['ref']} failed: {err!r}", file=sys.stderr)
        return "working" if status == "busy" else "done"
    if waits_on_agents(ask, agents):
        r["agents"] = agents
        return "agents"
    return "stalled" if quiet is not None and quiet > stalls.QUIET_MIN else "done"


TITLE_REF = re.compile(r"(?:\b\w[\w./-]*)?[#&!]\d+\b")


def item_of(r):
    """The claim, else the first GitLab-style ref in the title (`project#12`, `&7`, `!340`),
    else the issue or epic its branch's open MR names (branch_item)."""
    if r.get("claim"):
        return r["claim"]
    m = TITLE_REF.search(r.get("title") or "")
    return m.group(0) if m else branch_item(r)


def default_note(r, state):
    ask = (r.get("ask") or "").strip()
    if state == "waiting" and ask and not ask.startswith(GENERIC_ASKS):
        return ask[:160]
    if state == "waiting" and r.get("waitingFor"):
        return r["waitingFor"]
    if state == "agents" and r.get("agents"):
        return agents_note(r["agents"])
    if r.get("hooks") is False:
        return "no hooks, read the screen"
    return ""


def own_session(ref, r):
    """True for a session you opened yourself and have not handed to the manager. The
    manager launches every session with --model, so a launch without one is yours."""
    if r.get("model") != "default":
        return False
    try:
        with open(MANAGED) as f:
            manage = json.load(f).get("manage")
    except (OSError, ValueError, AttributeError):
        return True
    return not (isinstance(manage, list) and ref in manage)


def pick(rows):
    """One row per workspace: a second session in one workspace (a short
    `claude -p` that a hook starts, say) must not hide the real one."""
    out = {}
    for r in rows:
        ref = r["ref"]
        temp = str(r.get("name") or "").startswith("tmp")
        if ref == "outside cmux" and temp:
            continue
        if ref in ("background", "outside cmux"):
            ref = f"{'background' if ref == 'background' else 'outside'}:{r.get('title') or r.get('name')}"
        rank = (bool(r.get("claim")), not temp)
        if ref not in out or rank > out[ref][0]:
            out[ref] = (rank, r)
    return {ref: r for ref, (_, r) in out.items()}


# The status line under the prompt box, e.g.
#   [Opus 5.5]  ctx ▓▓▓░░░  29%  5h ▓▓▓▓▓░  54% →13:50  as a@example.com (Org)  wk ▓▓▓░  61% →Fri 10:00
# The terminal can cut it off at any point, marked with "…". Each part must parse whole
# or it stays empty: a cut value is never guessed.
RESET = r"(?:\s*→\s*((?:[A-Z][a-z]{2}\s+)?\d{1,2}:\d{2}))?(?=\s|$)"
STATUS_PARTS = {
    "model": re.compile(r"^\s*\[([^\]…]+)\]"),
    "ctx": re.compile(r"\bctx\b\D{0,40}?(\d{1,3})%(?=\s|$)"),
    "five_h": re.compile(r"\b5h\b\D{0,40}?(\d{1,3})%" + RESET),
    "week": re.compile(r"\bwk\b\D{0,40}?(\d{1,3})%" + RESET),
    "account": re.compile(r"\bas\s+([\w.+-]+@[\w-]+(?:\.[\w-]+)+)(?=\s|$)"),
    "org": re.compile(r"\bas\s+\S+@\S+\s+\(([^()…]+)\)"),
}


def parse_status(line):
    out = {k: None for k in ("model", "ctx_pct", "five_h_pct", "five_h_reset",
                             "week_pct", "week_reset", "account", "org")}
    if (m := STATUS_PARTS["model"].search(line)):
        out["model"] = m.group(1).strip()
    if (m := STATUS_PARTS["ctx"].search(line)):
        out["ctx_pct"] = int(m.group(1))
    for key in ("five_h", "week"):
        if (m := STATUS_PARTS[key].search(line)):
            out[f"{key}_pct"], out[f"{key}_reset"] = int(m.group(1)), m.group(2)
    for key in ("account", "org"):
        if (m := STATUS_PARTS[key].search(line)):
            out[key] = m.group(1).strip()
    return out


def own_ref():
    return (workspaces() or {}).get(SELF, (None, None))[0]


def manager_status(ref=None):
    """The status line of workspace REF (default: this session's), parsed. Only the
    lines below the last box rule count, so a status line quoted in the
    conversation above is never read."""
    ref = ref or own_ref()
    out = parse_status("")
    out["read_at"] = iso(NOW)
    screen = cmux("read-screen", "--workspace", ref, "--lines", "12") if ref else None
    if not screen:
        return out
    lines = screen.splitlines()
    rules = [i for i, l in enumerate(lines) if l.strip().startswith("─")]
    tail = lines[rules[-1] + 1:] if rules else lines
    found = [l for l in tail if l.lstrip().startswith("[") and "ctx" in l]
    if found:
        out.update(parse_status(found[-1]))
    return out


def when(stamp):
    try:
        return datetime.datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except ValueError:
        return None


def mr_list():
    """The MRs mr-watch tracks, read from its state file, so a roll call makes no
    GitLab call. Live statuses come from the watcher's last scan ("sweep"), which
    also lists MRs it has not taken up yet (NEW). An MR the scan did not see falls
    back to its review heads: TODO (not reviewed at the head it last saw), approved,
    waiting on them (feedback given) or skipped. SEEN is mapped the same way.
    OTHER (someone else reviews it) is left out unless the watcher tracks it.
    Each row carries the watcher's suggestion for its head, if it wrote one.
    None when there is no state file."""
    try:
        with open(MR_STATE) as f:
            st = json.load(f)
        at = iso(datetime.datetime.fromtimestamp(os.path.getmtime(MR_STATE), datetime.timezone.utc))
    except (OSError, ValueError):
        return None, None, None
    people = st.get("people") or {}
    tracked = {k: v for k, v in (st.get("mrs") or {}).items() if isinstance(v, dict)}
    sweep = st.get("sweep") if isinstance(st.get("sweep"), dict) else {}
    rows = sweep.get("rows") if isinstance(sweep.get("rows"), dict) else {}
    # A scan older than ten minutes (four watch intervals) means no watcher runs:
    # its statuses no longer hold, and MRs only it listed are dropped.
    sweep_at = when(sweep.get("at"))
    if sweep_at is None or (NOW - sweep_at).total_seconds() > 600:
        rows = {}
    out = []
    for key in sorted(set(tracked) | set(rows)):
        m, live = tracked.get(key, {}), rows.get(key) or {}
        # A mark after the scan started is newer than the scan's status for that MR.
        if key in tracked and sweep_at and (when(m.get("at")) or sweep_at) > sweep_at:
            live = {}
        status = live.get("status")
        if status == "OTHER" and key not in tracked:
            continue
        reviewed = bool(m.get("reviewed_sha")) and m.get("reviewed_sha") == m.get("sha_seen")
        source = "sweep" if status else "state"
        if status in (None, "SEEN"):
            if reviewed:
                status = {"approved": "approved", "feedback": "waiting on them",
                          "skipped": "skipped"}.get(m.get("verdict"), "reviewed")
            elif status is None:
                status = "DRAFT" if m.get("draft") else "TODO"
            else:
                status = "DRAFT" if live.get("draft") else "reviewed"
        head = live.get("head") or m.get("sha_seen") or ""
        sug = m.get("suggestion") if isinstance(m.get("suggestion"), dict) else None
        if sug:
            sug = {k: sug.get(k) for k in ("id", "verdict", "reason", "summary", "note", "head", "at")}
            # Current: for today's head and the MR is still open. `mark --reviewed` drops a
            # suggestion once it is acted on, so one still here waits on the user, even a
            # reply drafted at an already reviewed head.
            sug["current"] = bool(head) and sug.get("head") == head and status != "GONE"
        author = live.get("author") or m.get("author") or ""
        stage = "you" if sug and sug["current"] else "review" if status in NEEDS_YOU else "other"
        out.append({
            "key": key, "ref": live.get("ref") or m.get("ref") or key,
            "url": live.get("url") or m.get("url"), "title": live.get("title") or m.get("title"),
            "author": author, "author_name": (people.get(author) or {}).get("name"),
            # you: a current suggestion waits for the user's answer. review: news the watcher
            # has still to review (no current suggestion yet). other: everything else.
            "stage": stage, "needs_you": stage == "you",
            "status": status, "status_source": source,
            "verdict": m.get("verdict"), "head": head[:8], "suggestion": sug,
            "draft": bool(live.get("draft", m.get("draft"))), "at": m.get("at"),
        })
    out.sort(key=lambda x: ({"you": 0, "review": 1}.get(x["stage"], 2), x["at"] or ""))
    return out, at, sweep.get("at")


# ---------- chatsync: the terminal conversation, mirrored into board chat ----------
CHATSYNC_CURSOR = os.path.join(STATE_DIR, "chatsync.json")
# Text that reaches the transcript as a user turn but is not the user typing.
NOT_USER = ("<system-reminder>", "<task-notification>", "<local-command-", "<command-",
              "[cmux agent message]", "[Cross-session", "[Artifact comment sent to Claude]",
              "Stop hook feedback", "This session is being continued", "[Request interrupted",
              "Here is a note offered by a side agent", "Another Claude session sent a message",
              "Base directory for this skill")
SELF_CMD = re.compile(r"Board: compact \S+ finished\. Close it from the log\.")
MID_TURN = re.compile(r"The user sent a new message while you were working:\s*(.*?)\s*"
                      r"This is how Claude Code surfaces messages", re.S)
REPORT_MIN = 120   # a shorter final text is a quiet tick, not a report


def typed_text(text):
    text = (text or "").strip()
    if not text or text.startswith(NOT_USER) or text.startswith("/") or SELF_CMD.fullmatch(text):
        return None
    return text


def block_text(content, sep="\n"):
    """The text of a message's content: a string as it is, else its text blocks joined."""
    if isinstance(content, str):
        return content
    return sep.join(b.get("text") or "" for b in content or [] if isinstance(b, dict) and b.get("type") == "text")


def user_turn(e):
    """(content, has tool results) for a user entry the user may have typed, else None.
    A compaction summary is a user entry too, but the user never wrote it."""
    if e.get("type") != "user" or e.get("isMeta") or e.get("isCompactSummary"):
        return None
    content = (e.get("message") or {}).get("content")
    return content, isinstance(content, list) and any(
        isinstance(b, dict) and b.get("type") == "tool_result" for b in content)


def typed_in(e):
    """[(time, text)] the user typed, carried by one transcript entry: a plain user turn, a
    prompt they queued while the session was busy, or the mid-turn wrapper in a tool result."""
    ts, kind, out = e.get("timestamp"), e.get("type"), []
    turn = user_turn(e)
    if turn:
        content, results = turn
        if results:
            for b in content:
                if isinstance(b, dict) and b.get("type") == "tool_result":
                    for m in MID_TURN.finditer(block_text(b.get("content"))):
                        if (t := typed_text(m.group(1))):
                            out.append((ts, t))
        elif (t := typed_text(block_text(content))):
            out.append((ts, t))
    elif kind == "attachment":
        a = e.get("attachment") or {}
        if a.get("type") == "queued_command" and a.get("commandMode") == "prompt" and "human" in str(a.get("origin")):
            if (t := typed_text(block_text(a.get("prompt")))):
                out.append((a.get("timestamp") or ts, t))
    return out


def read_transcript(path):
    """The user's real messages and the assistant's text, in transcript order.
    Messages come from plain user turns, from prompts they queued while the session was
    busy, and from the mid-turn wrapper in tool results. Turn ends are assistant
    entries that stopped with end_turn. `path` can also be lines already read (a tail)."""
    msgs, texts, ends = [], [], {}
    with open(path) if isinstance(path, str) else contextlib.nullcontext(path) as f:
        for line in f:
            try:
                e = json.loads(line)
            except ValueError:
                continue
            ts, kind = e.get("timestamp"), e.get("type")
            if not ts:
                continue
            if kind in ("user", "attachment"):
                msgs.extend(typed_in(e))
            elif kind == "assistant":
                m = e.get("message") or {}
                t = block_text(m.get("content")).strip()
                if t:
                    texts.append((ts, t))
                # One reply can span several entries (thinking, then text): the turn
                # ends at the last entry of the message that stopped with end_turn.
                if m.get("stop_reason") == "end_turn":
                    key = m.get("id") or ts
                    ends[key] = max(ends.get(key, ts), ts)
    # A queued prompt can come back as a plain user turn, or be sent again with a small
    # edit: within two minutes, near-identical text counts once, as its last version.
    out = []
    for ts, t in sorted(msgs):
        if out and same_message(out[-1], (ts, t)):
            out[-1] = (ts, t)
            continue
        out.append((ts, t))
    return out, sorted(texts), sorted(ends.values())


def same_message(a, b):
    """True when two typed messages (time, text) are one: a queued prompt comes back as a
    plain user turn, or is sent again with a small edit, within two minutes."""
    ta, tb = when(a[0]), when(b[0])
    return bool(ta and tb) and abs((tb - ta).total_seconds()) < 120 \
        and difflib.SequenceMatcher(None, a[1], b[1], autojunk=False).ratio() > 0.9


def chat_id(ts, used):
    base = "t" + when(ts).strftime("%Y%m%d%H%M%S")
    doc, n = base, 2
    while doc in used:
        doc, n = f"{base}-{n}", n + 1
    used.add(doc)
    return doc


WROTE_R = re.compile(r'"doc_id":\s*"(c\d{14}-[a-z0-9]{4})-r"')
# A board chat message reaches the manager two ways: sent to Claude ("Comment thread: <id>"
# then the quoted "> chat <cid>: ...") or as an auto-replied thread it reads back
# ("Thread <id>" then "| chat <cid>: ..."). Both count. One standing thread carries every
# kind of board message (21 Oct 2026), so a reply belongs to the newest message seen in its
# thread, and counts only when that message is a chat one.
BOARD_MSG = r"(chat|decision|control|mr \S+) (\S+?):"
COMMENT_SENT = re.compile(r"Comment thread: ([0-9a-f-]{36})((?:(?!Comment thread: ).)*)", re.S)
QUOTED_MSG = re.compile(r"> " + BOARD_MSG)
THREAD_BLOCK = re.compile(r"\nThread ([0-9a-f-]{36})\n((?:(?!\nThread ).)*)", re.S)
LISTED_MSG = re.compile(r"\| " + BOARD_MSG)
CHAT_ID = re.compile(r"c\d{14}-[a-z0-9]{4}$")


def strings(obj):
    """Every string inside a decoded JSON value."""
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for v in obj.values():
            yield from strings(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from strings(v)


def comment_replies(path):
    """{chat id: (time, text)}: the user's board chat messages that reached this session
    as comments sent to Claude, each with the last reply posted in its thread after it.
    The page shows "Waiting for the manager" until chat/<id>-r exists, and a thread reply
    alone never wrote it."""
    latest, replies, written = {}, {}, set()
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            if "Comment thread: " in line or "Thread " in line:
                # Search the decoded strings: the raw line keeps the newlines escaped.
                try:
                    flat = "\n".join(strings(json.loads(line)))
                except ValueError:
                    flat = line
                for pattern, msg in ((COMMENT_SENT, QUOTED_MSG), (THREAD_BLOCK, LISTED_MSG)):
                    for thread, body in pattern.findall(flat):
                        msgs = msg.findall(body)
                        if msgs:
                            kind, mid = msgs[-1]
                            latest[thread] = mid if kind == "chat" and CHAT_ID.match(mid) else None
            for cid in WROTE_R.findall(line):
                written.add(cid)
            if '"ArtifactComments"' not in line:
                continue
            try:
                e = json.loads(line)
            except ValueError:
                continue
            content = (e.get("message") or {}).get("content")
            for b in content if isinstance(content, list) else []:
                if isinstance(b, dict) and b.get("type") == "tool_use" and b.get("name") == "ArtifactComments" \
                        and e.get("type") == "assistant":
                    inp = b.get("input") or {}
                    if inp.get("action") == "reply" and latest.get(inp.get("thread_id")) and inp.get("text"):
                        replies[latest[inp["thread_id"]]] = (e.get("timestamp"), inp["text"])
    # A reply the manager already wrote as chat/<id>-r itself must not go out again: the
    # board refuses the set, and the whole chatsync batch with it.
    return {cid: r for cid, r in replies.items() if cid not in written}


CHAT_MENTION = re.compile(r"\bc\d{14}-[a-z0-9]{4}\b")
REPLY_DOC = re.compile(r"(c\d{14}-[a-z0-9]{4})-r")
STEPS_MAX = 40  # steps one reply carries, the latest ones


def reply_sets(inp):
    """The board chat ids whose chat/<id>-r one ArtifactData call sets, alone or in a
    batch. A get or delete of the doc does not count."""
    found, todo = [], [inp]
    while todo:
        d = todo.pop()
        if isinstance(d, list):
            todo += d
        elif isinstance(d, dict):
            m = REPLY_DOC.fullmatch(str(d.get("doc_id") or ""))
            if m and (d.get("op") == "set" or d is inp and d.get("action") == "set"):
                found.append(m.group(1))
            todo += [v for v in d.values() if isinstance(v, (dict, list))]
    return found


def transcript_steps(path):
    """(steps, seen, wrote) from one pass over the transcript: every tool call as its
    timeline row (step_row), oldest first; {board chat id: the time it first appears},
    when that message reached the session; and {board chat id: the time the session
    wrote its chat/<id>-r itself}. The rows are left unsummarised (finish_step): scrubbing
    every call of a long session costs seconds, and only the few in a window go out."""
    steps, calls, seen, wrote = [], {}, {}, {}
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if not isinstance(e, dict) or e.get("isCompactSummary") or not e.get("timestamp"):
                continue
            ts, kind = e["timestamp"], e.get("type")
            for cid in CHAT_MENTION.findall(line):
                seen.setdefault(cid, ts)
            content = (e.get("message") or {}).get("content")
            blocks = [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []
            if kind == "assistant":
                for b in blocks:
                    if b.get("type") == "tool_use" and b.get("name") == "ArtifactData":
                        for cid in reply_sets(b.get("input")):
                            wrote.setdefault(cid, ts)
                steps += [step_row(b, ts, calls, summarise=False) for b in blocks if b.get("type") == "tool_use"]
            elif kind == "user":
                settle(calls, e, [b for b in blocks if b.get("type") == "tool_result"])
    return steps, seen, wrote


def step_fields(steps, lo, hi):
    """{"steps": [...]} for the calls made after `lo` and before `hi`, the last STEPS_MAX
    of them (steps_truncated when some were left out), or {} for none. `lo` "" is the
    transcript's start; None, an unknown start, gives none."""
    rows = [r for r in steps if r["at"] > lo and r["at"] < hi] if lo is not None and hi else []
    if not rows:
        return {}
    return {"steps": [finish_step(r) for r in rows[-STEPS_MAX:]],
            **({"steps_truncated": True} if len(rows) > STEPS_MAX else {})}


def chatsync():
    args = sys.argv[2:]
    opt = lambda name: args[args.index(name) + 1] if name in args and args.index(name) + 1 < len(args) else None
    path = opt("--transcript")
    if not path:
        sid = os.environ.get("CLAUDE_CODE_SESSION_ID")
        found = glob.glob(os.path.expanduser(f"~/.claude/projects/*/{sid}.jsonl")) if sid else []
        if not found:
            sys.exit("no transcript: set CLAUDE_CODE_SESSION_ID or pass --transcript PATH")
        path = found[0]
    dry = "--dry-run" in args
    try:
        with open(CHATSYNC_CURSOR) as f:
            cur = json.load(f)
    except (OSError, ValueError):
        cur = {}
    since = opt("--since")
    start = when(since) if since else when(cur.get("after")) or NOW.replace(hour=0, minute=0, second=0)
    pending = set() if since else set(cur.get("pending", []))
    done = set() if since else set(cur.get("done", []))
    existing = set()
    if opt("--existing-dir"):
        existing = {os.path.splitext(n)[0] for n in os.listdir(os.path.join(opt("--existing-dir"), "chat"))
                    if n.endswith(".json")} if os.path.isdir(os.path.join(opt("--existing-dir"), "chat")) else set()
    msgs, texts, ends = read_transcript(path)
    steps, seen, wrote = transcript_steps(path)
    used, docs, after, contiguous = set(), [], cur.get("after") if not since else None, True
    for i, (ts, text) in enumerate(msgs):
        doc = chat_id(ts, used)
        if (when(ts) <= start and not (since and when(ts) == start)) or doc in done:
            continue
        nxt = msgs[i + 1][0] if i + 1 < len(msgs) else None
        # The reply is the last text of the turn that answers them: up to the first turn
        # end after their message, and never past their next message.
        end = next((e for e in ends if e > ts and (nxt is None or e < nxt)), None)
        limit = end or nxt
        window = [(t, x) for t, x in texts if t > ts and (limit is None or t <= limit)]
        final = bool(end or nxt)
        if doc not in pending and doc not in existing:
            docs.append((doc, {"from": "user", "via": "terminal", "text": text, "at": ts}))
        if final and not window and nxt and end is None and doc + "-r" not in existing:
            # They sent another message before this turn said anything: the turn's reply
            # answers both, under the later one, so the first does not sit at "Waiting".
            window = [(nxt, "Answered with your next message, below.")]
        if final:
            if window and doc + "-r" not in existing:
                rt, rx = window[-1]
                rx = fit(scrub(rx), CHAT_LATEST)
                docs.append((doc + "-r", {"from": "manager", "via": "terminal", "reply_to": doc, "text": rx, "at": rt,
                                          **step_fields(steps, ts, rt)}))
            pending.discard(doc)
            if contiguous:
                after = ts
            else:
                done.add(doc)  # finished past a message still waiting for its reply
        else:
            pending.add(doc)
            contiguous = False
    # Reports: the final text of every turn the user did not start, as chat/m<time>.
    m_after = None if since else when(cur.get("m_after"))
    m_start = when(since) if since else m_after or start
    prev, last_end = None, cur.get("m_after") if not since else None
    for end in ends:
        lo, prev = prev, end
        if when(end) <= m_start:
            continue
        last_end = end
        if any((lo is None or ts > lo) and ts <= end for ts, _ in msgs):
            continue  # a turn the user started: its last text is the reply to them
        final = [(t, x) for t, x in texts if (lo is None or t > lo) and t <= end]
        if not final or len(final[-1][1]) < REPORT_MIN:
            continue
        rt, rx = final[-1]
        doc = "m" + when(rt).strftime("%Y%m%d%H%M%S")
        if doc in used or doc in existing:
            continue
        used.add(doc)
        rx = fit(scrub(rx), CHAT_LATEST)
        docs.append((doc, {"from": "manager", "via": "terminal", "text": rx, "at": rt,
                           **step_fields(steps, lo or "", rt)}))
    # Replies to board chat messages that came in as comments: posted in the thread, and
    # mirrored here so the chat panel shows them too. The cursor records which went out.
    mirrored = set(cur.get("mirrored", []))
    for cid, (rt, rx) in sorted(comment_replies(path).items()):
        if cid in mirrored or cid + "-r" in existing:
            continue
        mirrored.add(cid)
        rx = fit(scrub(rx), CHAT_LATEST)
        docs.append((cid + "-r", {"from": "manager", "via": "comment", "reply_to": cid, "text": rx,
                                  "at": rt or iso(NOW), **step_fields(steps, seen.get(cid), rt)}))
    # A reply the session wrote as chat/<id>-r itself carries no steps, and the board
    # refuses a rewrite: the steps it took go beside it as chat/<id>-s.
    stepped = set(cur.get("stepped", []))
    for cid, wt in sorted(wrote.items()):
        if cid in stepped or cid + "-s" in existing:
            continue
        if not any(e > wt for e in ends):
            continue  # a call made beside the write may still be out: wait for the turn to end
        stepped.add(cid)
        fields = step_fields(steps, seen.get(cid), wt)
        if fields:
            docs.append((cid + "-s", {"from": "manager", "via": "steps", "steps_for": cid,
                                      "at": fields["steps"][0]["at"], **fields}))
    stepped &= set(wrote)  # a reply from an earlier session's transcript never comes back
    limit = int(opt("--limit")) if opt("--limit") else len(docs)
    sent = set() if since else set(cur.get("sent", []))
    docs = [(d, b) for d, b in docs if d not in sent]
    # Messages go whole, so a batch counts bytes as well as docs: always at least one doc.
    size, room = 0, 0
    for _, body in docs[:limit]:
        size += len(json.dumps(body, indent=1))
        if room and size > CHAT_BATCH_BYTES:
            break
        room += 1
    if len(docs) > room:
        # Too many for one batch: keep the cursor where it was and remember what went out,
        # so the next pass sends the rest rather than the same first docs again.
        docs = docs[:room]
        sent |= {d for d, _ in docs}
        after, pending, done, last_end = cur.get("after"), set(cur.get("pending", [])), \
            set(cur.get("done", [])), cur.get("m_after")
        mirrored = set(cur.get("mirrored", [])) | {d[:-2] for d, _ in docs if d.startswith("c") and d.endswith("-r")}
        stepped = set(cur.get("stepped", [])) | {d[:-2] for d, _ in docs if d.endswith("-s")}
    else:
        sent = set()  # the cursor moves past everything, so the record can go
    if not docs:
        print("chatsync: 0 docs")
        if not dry:
            write_atomic(opt("--cursor-out") or CHATSYNC_CURSOR,
                         {"after": after, "pending": sorted(pending), "done": sorted(done),
                          "m_after": last_end, "mirrored": sorted(mirrored), "stepped": sorted(stepped),
                          "sent": sorted(sent)})
        return
    out = os.path.join(STATE_DIR, "chatsync", NOW.strftime("%Y%m%dT%H%M%SZ"))
    os.makedirs(out, exist_ok=True)
    for old in glob.glob(os.path.join(STATE_DIR, "chatsync", "*")):
        if NOW.timestamp() - os.path.getmtime(old) > 86400:
            shutil.rmtree(old, ignore_errors=True)
    writes = []
    for doc, body in docs:
        fp = os.path.join(out, doc + ".json")
        with open(fp, "w") as f:
            json.dump(body, f, indent=1)
        writes.append({"op": "set", "collection": "chat", "doc_id": doc, "file_path": fp})
    n_msg = sum(1 for d, _ in docs if d.startswith("t") and not d.endswith("-r"))
    n_rep = sum(1 for d, _ in docs if d.endswith("-r"))
    n_stp = sum(1 for d, _ in docs if d.endswith("-s"))
    print(f"chatsync: {len(docs)} docs ({n_msg} messages, {n_rep} replies, {n_stp} step lists, "
          f"{len(docs) - n_msg - n_rep - n_stp} reports) in {out}"
          + (", dry run, cursor not moved" if dry else ""))
    for k in range(0, len(writes), 50):
        print(f"batch {k // 50 + 1}:")
        print(json.dumps(writes[k:k + 50]))
    if not dry:
        # The Board poster passes --cursor-out and moves the cursor into place only once
        # its batch has landed, so a failed write is regenerated, not lost.
        write_atomic(opt("--cursor-out") or CHATSYNC_CURSOR,
                     {"after": after, "pending": sorted(pending), "done": sorted(done),
                      "m_after": last_end, "mirrored": sorted(mirrored), "stepped": sorted(stepped),
                      "sent": sorted(sent)})


# ---------- daily: the start-of-day baseline and the "what we did today" report ----------
# Durable, not $TMPDIR: the baselines and reports must outlive a reboot and any session.
DAILY_DIR = os.path.expanduser("~/.local/state/manager/daily")
# Each day's final report also goes to the vault as markdown, so the history needs no session.
VAULT_DAILY = os.environ.get("MANAGER_DAILY_VAULT") or ""  # a notes folder, e.g. ~/Notes/Daily
# The daily report's scope, from the environment (see references/board.md, Daily report):
#   MANAGER_GITLAB_USER   your GitLab username (required)
#   MANAGER_EPIC_GROUP    the group whose epics count, e.g. my-org/my-team (optional)
#   MANAGER_ISSUE_PROJECT the project whose issues count, e.g. my-org/my-team/board (optional)
#   MANAGER_GITLAB_HOST   default gitlab.com
#   MANAGER_EPIC_STATES / MANAGER_ISSUE_STATES  comma lists of the state labels in scope
GL = os.environ.get("MANAGER_GITLAB_HOST") or "gitlab.com"
ME_GL = os.environ.get("MANAGER_GITLAB_USER") or ""
EPIC_GROUP = os.environ.get("MANAGER_EPIC_GROUP") or ""
ISSUE_PROJECT = os.environ.get("MANAGER_ISSUE_PROJECT") or ""
EPIC_STATES = tuple((os.environ.get("MANAGER_EPIC_STATES") or "State::InProgress").split(","))
ISSUE_STATES = tuple((os.environ.get("MANAGER_ISSUE_STATES")
                      or "State::InProgress,State::In Progress,State::Prioritized,State::Verification").split(","))
# Gaps: in-scope items in these states that saw nothing today. Default: the epic states.
IN_PROGRESS = tuple((os.environ.get("MANAGER_GAP_STATES") or ",".join(EPIC_STATES)).split(","))
# Items that reach this label get their own list at the top of the report.
VERIFY_STATE = "State::Verification"
EPIC_PREFIX = (EPIC_GROUP.rsplit("/", 1)[-1] + "&") if EPIC_GROUP else "&"
ISSUE_PREFIX = (ISSUE_PROJECT.rsplit("/", 1)[-1] + "#") if ISSUE_PROJECT else "#"
TASK = re.compile(r"^\s*[-*] \[([ xX])\]\s+(.*)$", re.M)
DOC_LIMIT = 200 * 1024  # under the store's 256 KiB per doc
LOCAL_TZ = local_tz()  # config.json "tz"

EPICS_Q = """query($after: String) { group(fullPath: "%s") {
  workItems(types: [EPIC], first: 20, after: $after, sort: UPDATED_DESC) {
    pageInfo { hasNextPage endCursor }
    nodes { iid title state webUrl createdAt closedAt updatedAt
      widgets { ... on WorkItemWidgetLabels { labels { nodes { title } } }
                ... on WorkItemWidgetAssignees { assignees { nodes { username } } }
                ... on WorkItemWidgetDescription { description } } } } } }"""
# gitlab.com caps query complexity at 250: first: 40 fits, first: 100 does not.
EPIC_NOTES_Q = """query($after: String) { group(fullPath: "%s") { workItems(iids: ["%s"], types: [EPIC]) { nodes {
  widgets { ... on WorkItemWidgetNotes { discussions(first: 40, after: $after, filter: ONLY_ACTIVITY) {
    pageInfo { hasNextPage endCursor } nodes { notes(first: 1) { nodes { body createdAt } } } } } } } } } }"""


def local_today():
    return NOW.astimezone(LOCAL_TZ).date().isoformat()


def local_midnight(date):
    """The UTC time of 00:00 local time on DATE (23:00Z the day before in a London summer)."""
    d = datetime.date.fromisoformat(date)
    return datetime.datetime.combine(d, datetime.time(), LOCAL_TZ).astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def q(v):
    """V quoted as one URL path segment (a project path's slashes too)."""
    return urllib.parse.quote(str(v), safe="")


def glab(path, *extra, timeout=120):
    """One read-only `glab api` call. (If your org prefers the claude.ai GitLab connector,
    note that a script cannot call it.)"""
    out = subprocess.run(["glab", "api", "--hostname", GL, path, *extra], capture_output=True,
                         text=True, timeout=timeout, stdin=subprocess.DEVNULL)
    if out.returncode != 0:
        raise RuntimeError(f"glab api {path}: {(out.stderr or out.stdout).strip()[:200]}")
    return json.loads(out.stdout, strict=False)  # MR and issue texts can carry raw control characters


def glab_all(path):
    sep = "&" if "?" in path else "?"
    rows, page = [], 1
    while True:
        batch = glab(f"{path}{sep}per_page=100&page={page}")
        rows += batch
        if len(batch) < 100:
            return rows
        page += 1


def gql(query, after=None):
    d = glab("graphql", "-f", f"query={query}", *(["-F", f"after={after}"] if after else []))
    if d.get("errors"):
        raise RuntimeError(f"graphql: {d['errors'][0].get('message')}")
    return d["data"]


def tasks_of(text):
    found = TASK.findall(text or "")
    return {"done": sum(1 for x, _ in found if x != " "), "total": len(found),
            "done_texts": [t.strip() for x, t in found if x != " "],
            "todo_texts": [t.strip() for x, t in found if x == " "]}


def close_match(text, pool):
    return any(difflib.SequenceMatcher(None, text, p, autojunk=False).ratio() > 0.85 for p in pool)


def ticked_since(base, now):
    """Tasks done now that were open at the baseline, or new and done. A done task whose
    text was edited (close to a baseline done text) is not a tick."""
    base_todo, base_done = base.get("todo_texts") or [], base.get("done_texts") or []
    out = []
    for t in now["done_texts"]:
        if t in base_done:
            continue
        if t in base_todo or close_match(t, base_todo) or not close_match(t, base_done):
            out.append(t)
    return out


def state_label(labels):
    return next((l for l in sorted(labels) if l.startswith("State::")), None)


def label_names():
    if not EPIC_GROUP:
        return {}
    rows = glab_all(f"groups/{EPIC_GROUP.replace('/', '%2F')}/labels?include_ancestor_groups=true")
    return {str(l["id"]): l["name"] for l in rows}


def epic_rows(since=None):
    """Every epic in the group, newest change first, kept when open or changed in two days.
    There is no early stop, so an open epic last touched long ago is still read."""
    if not EPIC_GROUP:
        return []
    # A past day's report reaches back to that day, so an epic closed since still counts.
    rows, after, cutoff = [], None, min((NOW - datetime.timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ"), since or "~")
    while True:
        wi = gql(EPICS_Q % EPIC_GROUP, after)["group"]["workItems"]
        for n in wi["nodes"]:
            w = {k: v for x in n["widgets"] for k, v in x.items()}
            state = {"open": "opened"}.get(n["state"].lower(), n["state"].lower())  # GraphQL says OPEN
            rows.append({"iid": n["iid"], "title": n["title"], "state": state, "url": n["webUrl"],
                         "created_at": n["createdAt"], "closed_at": n["closedAt"], "updated_at": n["updatedAt"],
                         "labels": [l["title"] for l in (w.get("labels") or {}).get("nodes", [])],
                         "assignees": [a["username"] for a in (w.get("assignees") or {}).get("nodes", [])],
                         "description": w.get("description") or ""})
        if not wi["pageInfo"]["hasNextPage"]:
            break
        after = wi["pageInfo"]["endCursor"]
    return [r for r in rows if r["state"] == "opened" or r["updated_at"] >= cutoff]


def epic_label_changes(iid, names, since):
    """Label changes on one epic since `since`, oldest first: [(at, added, removed)], from its
    activity notes ("added ~<id> label and removed ~<id> label")."""
    out, after = [], None
    while True:
        nodes = gql(EPIC_NOTES_Q % (EPIC_GROUP, iid), after)["group"]["workItems"]["nodes"]
        disc = next((x["discussions"] for x in (nodes[0]["widgets"] if nodes else []) if "discussions" in x), None)
        if not disc:
            return sorted(out)
        for dn in disc["nodes"]:
            for note in dn["notes"]["nodes"]:
                if note["createdAt"] < since:
                    continue
                add = re.search(r"added ((?:~\d+\s*)+)label", note["body"])
                rem = re.search(r"removed ((?:~\d+\s*)+)label", note["body"])
                ids = lambda m: [names.get(i, "~" + i) for i in re.findall(r"~(\d+)", m.group(1))] if m else []
                if add or rem:
                    out.append((note["createdAt"], ids(add), ids(rem)))
        if not disc["pageInfo"]["hasNextPage"]:
            return sorted(out)
        after = disc["pageInfo"]["endCursor"]


def issue_row(i):
    return {"iid": str(i["iid"]), "title": i["title"], "state": i["state"], "url": i["web_url"],
            "created_at": i["created_at"], "closed_at": i.get("closed_at"), "updated_at": i.get("updated_at") or "",
            "labels": i["labels"], "assignees": [a["username"] for a in i.get("assignees") or []],
            "description": i.get("description") or ""}


def issue_rows(since):
    if not ISSUE_PROJECT:
        return []
    path = ISSUE_PROJECT.replace("/", "%2F")
    rows = {i["iid"]: i for i in glab_all(f"projects/{path}/issues?assignee_username={ME_GL}&state=opened")}
    for i in glab_all(f"projects/{path}/issues?assignee_username={ME_GL}&state=all&updated_after={since}"):
        rows[i["iid"]] = i
    return [issue_row(i) for i in rows.values()]


def issue_label_changes(iid, since):
    path = ISSUE_PROJECT.replace("/", "%2F")
    out = []
    for e in glab_all(f"projects/{path}/issues/{iid}/resource_label_events"):
        if e["created_at"] >= since and e.get("label"):
            add = e["action"] == "add"
            out.append((e["created_at"], [e["label"]["name"]] if add else [], [] if add else [e["label"]["name"]]))
    return sorted(out)


def my_mrs(since, state="all"):
    rows = glab_all(f"merge_requests?scope=all&author_username={ME_GL}&state={state}&updated_after={since}")
    return [{"ref": m["references"]["full"], "title": m["title"], "url": m["web_url"], "state": m["state"],
             "created_at": m["created_at"], "merged_at": m.get("merged_at"), "branch": m["source_branch"],
             "text": f"{m['title']}\n{m.get('description') or ''}"} for m in rows]


def items_of_mr(mr, epics, issues):
    """Every in-scope item an MR names: a number that starts the branch's last part
    (feature/123-thing) first, then each <group>&NN, <project>#NNN and bare #NNN it mentions."""
    t, out = mr["text"] + "\n" + mr["branch"], []
    m = re.match(r"(?:.*/)?(\d+)-", mr["branch"])
    if m:
        n = m.group(1)
        out.append(f"{EPIC_PREFIX}{n}" if n in epics else f"{ISSUE_PREFIX}{n}" if n in issues else None)
    out += [f"{EPIC_PREFIX}{n}" for n in re.findall(re.escape(EPIC_PREFIX) + r"(\d+)", t) if n in epics]
    out += [f"{ISSUE_PREFIX}{n}" for n in re.findall(re.escape(ISSUE_PREFIX) + r"(\d+)", t) if n in issues]
    out += [f"{ISSUE_PREFIX}{n}" for n in re.findall(r"(?<![\w&!])#(\d{3,})\b", t) if n in issues]
    return list(dict.fromkeys(x for x in out if x))



def item_of_mr(mr, epics, issues):
    found = items_of_mr(mr, epics, issues)
    return found[0] if found else None


# ---------- the item of a session with no claim and no ref in its title ----------
# Its transcript records the folder each step ran in (the process's own cwd is only where
# it started, often ~). The newest folder on a feature branch with an open MR gives the
# item the MR names. Cached per branch, so most roll calls make no GitLab call.
BRANCH_ITEMS = os.path.join(STATE_DIR, "branch-items.json")
# Workspaces the roll call renamed: {workspace uuid: item}. Only the roll call writes it,
# under its lock, so the poster's card pass cannot drop an entry.
RENAMED = os.path.join(STATE_DIR, "renamed.json")
FOUND_TTL, MISSING_TTL = 6 * 3600, 30 * 60  # seconds before a branch is looked up again
DEFAULT_BRANCHES = ("main", "master", "develop", "staging", "production", "HEAD")
# The NOW of a pass whose lookup failed: the rest of that pass skips GitLab. Keyed by NOW
# because the poster runs many passes in one process and resets NOW for each.
gitlab_failed = set()
CWD = re.compile(r'"cwd":\s*("(?:[^"\\]|\\.)*")')
# A ref in an MR's text: a link to an issue or epic, or [path]#N / [path]&N, each maybe
# after a closing word.
ITEM_REF = re.compile(
    r"(?i:\b(close[sd]?|closing|fix(?:e[sd]|ing)?|resolve[sd]?|resolving|implement(?:s|ed|ing)?)\b:?\s+)?"
    r"(?:https?://" + re.escape(GL) + r"/(groups/)?([\w.-]+(?:/[\w.-]+)*)/-/(issues|epics|work_items)/(\d+)"
    r"|(?<![\w/.&#-])([\w.-]+(?:/[\w.-]+)*)?([#&])(\d+)\b)")
# Workspaces whose titles other rules read: never renamed.
KEEP_TITLES = ("Manager", MR_WATCHER)


def refs_in(text, project):
    """The issue and epic refs in an MR's text, best first: after a closing word (Closes,
    Fixes, Resolves), then qualified refs and links, then bare #N and &N, which mean the
    MR's own project and group. Each as <project>#N or <group>&N, the last path part only."""
    found = []
    for m in ITEM_REF.finditer(text or ""):
        closing, group, path, kind, num, qual, sign, n = m.groups()
        if num:
            sign, n = "&" if kind == "epics" or (kind == "work_items" and group) else "#", num
        else:
            path = qual or (project if sign == "#" else project.rsplit("/", 1)[0])
        found.append((not closing, not (num or qual), m.start(), f"{path.rsplit('/', 1)[-1]}{sign}{n}"))
    return list(dict.fromkeys(ref for *_, ref in sorted(found)))


def work_dirs(session, limit=5):
    """Up to `limit` folders the session's steps ran in, newest first."""
    path = transcript_path(session)
    out = []
    for line in reversed(transcript_tail(path, 1_000_000) if path else []):
        m = CWD.search(line)  # a regex, not json.loads: the tail can be a megabyte
        folder = json.loads(m.group(1)) if m else None
        if folder and folder not in out:
            out.append(folder)
            if len(out) == limit:
                break
    return out


def branch_of(folder):
    """(project path, branch) when FOLDER is on a feature branch of a repo on GL, else None."""
    branch = (run("git", "-C", folder, "rev-parse", "--abbrev-ref", "HEAD") or "").strip()
    if not branch or branch in DEFAULT_BRANCHES:
        return None
    url = (run("git", "-C", folder, "remote", "get-url", "origin") or "").strip()
    m = re.match(r"(?:\w+://)?(?:[^@/]+@)?([^/:]+)[:/](?:\d+/)?(.+?)(?:\.git)?/?$", url)
    return (m.group(2), branch) if m and m.group(1).lower() == GL.lower() else None


def mr_item(project, branch):
    """The first issue or epic the branch's open MRs name, or None."""
    for mr in glab(f"projects/{q(project)}/merge_requests?state=opened&source_branch={q(branch)}", timeout=10):
        refs = refs_in(f"{mr.get('title') or ''}\n{mr.get('description') or ''}", project)
        if refs:
            return refs[0]
    return None


def load_dict(path):
    try:
        with open(path) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def branch_item(r):
    """The item of the newest feature branch the session worked on whose open MR names one.
    None on any error: one unreadable session must not stop the roll call."""
    if not r.get("session"):
        return None
    try:
        return lookup_branch_item(r["session"])
    except Exception as err:
        print(f"branch item {r.get('ref')} failed: {err!r}", file=sys.stderr)
        return None


def lookup_branch_item(session):
    cache, now, changed, item, seen = load_dict(BRANCH_ITEMS), NOW.timestamp(), False, None, set()
    for folder in work_dirs(session):
        where = branch_of(folder)
        if not where or where in seen:
            continue
        seen.add(where)
        key, hit = "@".join(where), cache.get("@".join(where)) or {}
        if now - hit.get("at", 0) > (FOUND_TTL if hit.get("item") else MISSING_TTL) and NOW not in gitlab_failed:
            try:
                hit = {"item": mr_item(*where), "at": now}
            except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as err:
                print(f"branch item {key}: {err}", file=sys.stderr)  # retried after MISSING_TTL
                gitlab_failed.add(NOW)
                hit = {"item": None, "at": now}
            cache[key], changed = hit, True
        if hit.get("item"):
            item = hit["item"]
            break
    if changed:
        write_atomic(BRANCH_ITEMS, cache)
    return item


def name_workspace(r, item):
    """Put ITEM in front of a workspace title that has no ref and no claim (so ITEM came
    from the branch). Once per workspace and item: a title you change back stays yours.
    Returns the new title, or None."""
    title, ws = (r.get("title") or "").strip(), r.get("workspace_id")
    if (not item or not ws or r.get("claim") or TITLE_REF.search(title)
            or title in KEEP_TITLES or title.startswith("Handoff")):
        return None
    renamed = load_dict(RENAMED)
    if renamed.get(ws) == item:
        return None
    new = f"{item} {title}".strip()
    if cmux("rename-workspace", "--workspace", ws, "--", new) is None:
        print(f"rename {r.get('ref')} to {new!r} failed", file=sys.stderr)
        return None
    renamed[ws] = item
    write_atomic(RENAMED, renamed)
    return new


def claimed_workspaces():
    """ref -> "workspace title (ref)", from the roll call's claims (local, no GitLab call)."""
    try:
        out = subprocess.run([sys.executable, os.path.join(HERE, "rollcall.py"), "--json"],
                             capture_output=True, text=True, timeout=120).stdout
        rows = json.loads(out)["sessions"]
    except (OSError, ValueError, KeyError, subprocess.TimeoutExpired):
        return {}
    held = {}
    for r in rows:
        for ref in (r.get("claim") or "").split(", "):
            if ref:
                held[ref] = f"{r.get('title')} ({r.get('ref')})"
    return held


def in_scope(kind, labels, assignees, state):
    """The user's open work: their epics and issues in the configured state labels."""
    if state != "opened" or ME_GL not in assignees:
        return False
    return any(l in (EPIC_STATES if kind == "epic" else ISSUE_STATES) for l in labels)


def current_items(since):
    epics, issues = epic_rows(since), issue_rows(since)
    open_mrs = my_mrs((NOW - datetime.timedelta(days=60)).strftime("%Y-%m-%dT%H:%M:%SZ"), state="opened")
    e_ids, i_ids = {e["iid"] for e in epics}, {i["iid"] for i in issues}
    held, items = claimed_workspaces(), {}
    for kind, rows in (("epic", epics), ("issue", issues)):
        for r in rows:
            ref = f"{EPIC_PREFIX}{r['iid']}" if kind == "epic" else f"{ISSUE_PREFIX}{r['iid']}"
            items[ref] = {"ref": ref, "kind": kind, "iid": r["iid"], "title": r["title"], "url": r["url"],
                          "state": r["state"], "label": state_label(r["labels"]), "labels": r["labels"],
                          "assignees": r["assignees"], "created_at": r["created_at"], "closed_at": r["closed_at"],
                          "updated_at": r.get("updated_at") or "", "tasks": tasks_of(r["description"]),
                          "workspace": held.get(ref), "mrs": [],
                          "in_scope": in_scope(kind, r["labels"], r["assignees"], r["state"])}
    for mr in open_mrs:
        for ref in items_of_mr(mr, e_ids, i_ids):
            items[ref]["mrs"].append({"ref": mr["ref"], "state": mr["state"], "url": mr["url"]})
    return items, e_ids, i_ids


def roll_back(items, at):
    """Turn current items into their state at `at`: undo later label changes, reopen what
    closed after it, drop what did not exist yet. Task ticks cannot be rolled back."""
    names = label_names()
    for it in items.values():
        if it["updated_at"] and it["updated_at"] < at:
            continue  # untouched since then: nothing to undo
        changes = (epic_label_changes(it["iid"], names, at) if it["kind"] == "epic"
                   else issue_label_changes(it["iid"], at))
        labels = set(it["labels"])
        for _, added, removed in reversed(changes):  # undo, newest first
            labels = (labels - set(added)) | set(removed)
        it["labels"], it["label"] = sorted(labels), state_label(labels)
        if it["closed_at"] and it["closed_at"] >= at:
            it["state"] = "opened"
        it["in_scope"] = it["created_at"] < at and in_scope(it["kind"], it["labels"], it["assignees"], it["state"])
    return items


def daily_path(date, kind):
    return os.path.join(DAILY_DIR, f"{date}-{kind}.json")


def need_scope():
    if not ME_GL or not (EPIC_GROUP or ISSUE_PROJECT):
        sys.exit("daily needs MANAGER_GITLAB_USER, and MANAGER_EPIC_GROUP or MANAGER_ISSUE_PROJECT "
                 "(see references/board.md, Daily report)")


def daily_snapshot(args):
    need_scope()
    date = local_today()
    path = daily_path(date, "start")
    if os.path.exists(path) and "--force" not in args:
        print(f"snapshot for {date} already taken: {path}")
        return
    reconstruct = "--reconstruct" in args
    midnight = local_midnight(date)
    items, _, _ = current_items(midnight)
    if reconstruct:
        roll_back(items, midnight)
        for it in items.values():
            it["tasks"] = {"done": None, "total": it["tasks"]["total"], "done_texts": None, "todo_texts": None}
    snap = {"date": date, "taken_at": iso(NOW), "as_of": midnight if reconstruct else iso(NOW),
            "reconstructed": reconstruct, "items": {k: v for k, v in items.items() if v["in_scope"]}}
    os.makedirs(DAILY_DIR, exist_ok=True)
    with open(path, "w") as f:
        json.dump(snap, f, indent=1)
    print(f"snapshot {date}: {len(snap['items'])} items"
          + (" (rebuilt as of 00:00 local time from GitLab history)" if reconstruct else "") + f" -> {path}")


def board_docs(board_dir, collection):
    files = glob.glob(os.path.join(board_dir or "", collection, "*.json"))
    if len(files) in (50, 100):
        print(f"warning: {collection} holds exactly {len(files)} docs, so the dump may be one page."
              " List with query.limit 1000 or page with the cursor.", file=sys.stderr)
    out = []
    for fp in files:
        try:
            with open(fp) as f:
                out.append(json.load(f))
        except (OSError, ValueError):
            pass
    return out


def mr_watch_reviews(start, until):
    """Reviews you gave in the window, from mr-watch's state: reviewed_at when the
    watcher records it, else the mark time."""
    try:
        with open(MR_STATE) as f:
            mw = json.load(f)
    except (OSError, ValueError):
        return []
    out = []
    for key, rec in (mw.get("mrs") or {}).items():
        at = rec.get("reviewed_at") or rec.get("at") or ""
        if rec.get("reviewed_sha") and rec.get("verdict") and start <= at < until:
            out.append({"ref": rec.get("ref") or key, "title": rec.get("title"), "verdict": rec["verdict"],
                        "url": rec.get("url"), "notes": len(rec.get("note_ids") or [])})
    return out


def waited_on_user(calls, until):
    """Session-minutes spent waiting, from consecutive roll calls (each gap capped at 30
    minutes, and a last stretch from the final roll call to `until`). Grouped by
    workspace ref, shown under its latest title."""
    per, title = {}, {}
    stamps = [rc["at"] for rc in calls] + [until]
    for rc, nxt in zip(calls, stamps[1:]):
        gap = max(0.0, min((when(nxt) - when(rc["at"])).total_seconds(), 1800) / 60)
        for row in rc.get("sessions") or []:
            if row.get("state") == "waiting":
                ref = row.get("ref") or row.get("title")
                per[ref] = per.get(ref, 0) + gap
                title[ref] = row.get("title") or ref
    top = sorted(per.items(), key=lambda x: -x[1])[:5]
    names = [title[k] for k, _ in top]
    label = lambda k: title[k] if names.count(title[k]) == 1 else f"{title[k]} ({k})"  # two workspaces, one title
    return {"total_min": round(sum(per.values())), "rollcalls": len(calls),
            "by_session": {label(k): round(v) for k, v in top}}


def missing_items(start, items):
    """Baseline refs no longer in the queries: closed, or moved out of scope (reassigned)."""
    closed, out_of_scope = [], []
    for ref, was in start.items():
        if ref in items:
            continue
        row = None
        if was["kind"] == "issue":
            try:
                row = issue_row(glab(f"projects/{ISSUE_PROJECT.replace('/', '%2F')}/issues/{was['iid']}"))
            except RuntimeError:
                row = None
        entry = {"ref": ref, "title": was["title"], "url": was["url"], "from": was["label"]}
        if row and row["state"] == "opened":
            entry["to"] = "reassigned" if ME_GL not in row["assignees"] else state_label(row["labels"])
            out_of_scope.append(entry)
        else:
            closed.append(entry)
    return closed, out_of_scope


def daily_report(args):
    need_scope()
    opt = lambda name: args[args.index(name) + 1] if name in args and args.index(name) + 1 < len(args) else None
    date = opt("--date") or local_today()
    try:
        with open(daily_path(date, "start")) as f:
            snap = json.load(f)
    except (OSError, ValueError):
        sys.exit(f"no snapshot for {date}: run `board.py daily snapshot` (with --reconstruct once the day has started)")
    start_items = snap["items"]
    # MRs, reviews and decisions count from local midnight, even when the baseline came
    # later: the baseline only sets where labels and tasks stood.
    day_start = local_midnight(date)
    day_end = local_midnight((datetime.date.fromisoformat(date) + datetime.timedelta(days=1)).isoformat())
    until = min(day_end, iso(NOW))
    inside = lambda stamp: bool(stamp) and day_start <= stamp < until
    items, e_ids, i_ids = current_items(day_start)
    past = until < iso(NOW)
    if past:
        roll_back(items, until)  # a past day is judged by its own end, not by today
    moved, opened, ticked = [], [], []
    closed, out_of_scope = missing_items(start_items, items)
    for ref, it in items.items():
        was = start_items.get(ref)
        if was:
            if it["state"] != "opened" and was["state"] == "opened":
                closed.append({"ref": ref, "title": it["title"], "url": it["url"], "from": was["label"]})
            elif it["label"] != was["label"]:
                moved.append({"ref": ref, "title": it["title"], "url": it["url"], "from": was["label"], "to": it["label"]})
            if was["tasks"].get("done_texts") is not None and not past:
                new = ticked_since(was["tasks"], it["tasks"])
                if new:
                    ticked.append({"ref": ref, "title": it["title"], "tasks": new})
        elif it["in_scope"] and it["created_at"] < until:
            opened.append({"ref": ref, "title": it["title"], "url": it["url"], "label": it["label"]})
    # Verification is usually the day's real "done" (a person closes the item later), so
    # it gets its own list.
    verified = [m for m in moved if m["to"] == VERIFY_STATE]
    moved = [m for m in moved if m["to"] != VERIFY_STATE]
    mrs = my_mrs(day_start)
    merged = [m for m in mrs if inside(m["merged_at"])]
    new_mrs = [m for m in mrs if inside(m["created_at"])]
    for m in merged + new_mrs:
        m["items"] = items_of_mr(m, e_ids, i_ids)
        m["item"] = m["items"][0] if m["items"] else None
    reviews = mr_watch_reviews(day_start, until)
    board_dir, decided, waited = opt("--board-dir"), None, None
    if board_dir:
        decided = [{"workspace": d.get("workspace"), "item": d.get("item"),
                    "answer": (d.get("answer") or "")[:300], "answered_at": d.get("answered_at") or d.get("done_at")}
                   for d in board_docs(board_dir, "decisions")
                   if d.get("status") in ("answered", "done") and inside(d.get("answered_at") or d.get("done_at"))]
        calls = sorted((rc for rc in board_docs(board_dir, "rollcalls") if inside(rc.get("at"))),
                       key=lambda rc: rc["at"])
        waited = waited_on_user(calls, until)
    touched = ({x for m in merged + new_mrs for x in m["items"]}
               | {x["ref"] for x in verified + moved + closed + ticked + out_of_scope})
    gaps = [{"ref": ref, "title": it["title"], "url": it["url"], "label": it["label"], "workspace": it["workspace"]}
            for ref, it in items.items() if it["in_scope"] and it["label"] in IN_PROGRESS and ref not in touched]
    report = {"date": date, "at": iso(NOW), "since": day_start, "until": until, "baseline_at": snap["as_of"],
              "reconstructed": snap.get("reconstructed", False), "past": past,
              "ticks_known": not past and not snap.get("reconstructed", False),
              "verified": verified, "moved": moved + out_of_scope, "closed": closed, "opened": opened, "ticked": ticked,
              "merged": [{k: m[k] for k in ("ref", "title", "url", "item", "items", "merged_at")} for m in merged],
              "new_mrs": [{k: m[k] for k in ("ref", "title", "url", "item", "items", "state", "created_at")} for m in new_mrs],
              "reviews": reviews, "decisions": decided, "waited": waited, "gaps": gaps}
    report["summary_md"] = report_md(report)
    while len(json.dumps(report)) > DOC_LIMIT and report["decisions"]:
        report["decisions"] = report["decisions"][:-10]  # keep the doc under the store's cap
    os.makedirs(DAILY_DIR, exist_ok=True)
    fp = daily_path(date, "report")
    with open(fp, "w") as f:
        json.dump(report, f, indent=1)
    print(report["summary_md"])
    print(f"\ndoc_id {date}\nfile_path {fp}")
    if "--final" in args and not VAULT_DAILY:
        print("no MANAGER_DAILY_VAULT set: skipped the markdown note")
    elif "--final" in args:
        os.makedirs(os.path.expanduser(VAULT_DAILY), exist_ok=True)
        md = os.path.join(os.path.expanduser(VAULT_DAILY), f"{date}.md")
        with open(md, "w") as f:
            f.write(report["summary_md"] + f"\n\n_Written {when(report['at']).astimezone(LOCAL_TZ).strftime('%H:%M')} "
                    f"local time from GitLab, mr-watch state and the Manager Board. Baseline: "
                    f"{'rebuilt as of 00:00 local time' if report['reconstructed'] else 'the morning snapshot'}._\n")
        print(f"vault {md}")


def plural(n, word, many=None):
    return f"{n} {word if n == 1 else many or word + 's'}"


def report_md(r):
    ticks, known = sum(len(t["tasks"]) for t in r["ticked"]), r.get("ticks_known", not r["reconstructed"])
    verified = r.get("verified") or []  # older reports have no list
    lines = [f"**TL;DR:** {plural(len(verified), 'item')} moved to Verification. "
             f"{plural(len(r['merged']), 'MR')} merged and {len(r['new_mrs'])} opened. "
             f"{plural(len(r['moved']), 'other item')} moved and {len(r['closed'])} closed"
             + (f", with {plural(ticks, 'task')} ticked" if known else "")
             + f". {plural(len(r['gaps']), 'in-progress item')} had no "
             + ("MR, task tick or label change" if known else "MR or label change")
             + (" that day." if r.get("past") else " today.")]
    if r.get("past"):
        lines.append("_A past day: label changes since are rolled back, but tasks ticked and assignee "
                     "changes that day are not known._")
    elif r["reconstructed"]:
        lines.append("_No morning snapshot today. The baseline was rebuilt as of 00:00 local time from GitLab "
                     "history, so tasks ticked today are not known._")

    def sec(title, rows, fmt, cap=None):
        lines.append(f"\n**{title}** ({len(rows)})")
        shown = rows[:cap] if cap else rows
        lines.extend([f"- {fmt(x)}" for x in shown] or ["- none"])
        if cap and len(rows) > cap:
            lines.append(f"- and {len(rows) - cap} more")

    def mr(m):
        extra = [x for x in m.get("items") or ([m["item"]] if m.get("item") else []) if x not in m["title"]]
        return f"{m['ref']}: {m['title']}" + (f" ({', '.join(extra)})" if extra else "")

    sec("Moved to Verification", verified,
        lambda x: f"{x['ref']} {x['title']} (from {x['from'] or 'no state'})")
    sec("Merged", r["merged"], mr)
    sec("MRs opened", r["new_mrs"], mr)
    sec("Other moves", r["moved"], lambda x: f"{x['ref']} {x['title']}: {x['from'] or 'no state'} to {x['to'] or 'no state'}")
    sec("Closed", r["closed"], lambda x: f"{x['ref']} {x['title']}")
    if r["opened"]:
        sec("New in scope", r["opened"], lambda x: f"{x['ref']} {x['title']} ({x['label']})")
    if not r["reconstructed"]:
        sec("Tasks ticked", r["ticked"], lambda x: f"{x['ref']}: " + "; ".join(x["tasks"]))
    sec("Reviews given", r["reviews"], lambda x: f"{x['ref']}: {x['verdict']}")
    if r["decisions"] is not None:
        sec("Board decisions answered", r["decisions"],
            lambda x: f"{x['item'] or x['workspace']}: " + ((x["answer"] or "done")[:100]), cap=10)
    if r["waited"] is not None:
        top = ", ".join(f"{k} {v} min" for k, v in r["waited"]["by_session"].items())
        lines.append(f"\n**Waiting on you:** about {r['waited']['total_min']} session-minutes across "
                     f"{r['waited']['rollcalls']} roll calls" + (f" ({top})" if top else ""))
    sec("Gaps", r["gaps"], lambda x: f"{x['ref']} {x['title']}" + (f", held by {x['workspace']}" if x.get("workspace") else ", no session holds it"))
    return "\n".join(lines)


def flag_pairs(name):
    pairs, args = {}, sys.argv[2:]
    for i, a in enumerate(args):
        val = a[len(name) + 1:] if a.startswith(name + "=") else args[i + 1] if a == name and i + 1 < len(args) else None
        if val is not None:
            ref, _, text = val.partition("=")
            pairs[ref] = text
    return pairs


def load_overrides():
    try:
        with open(OVERRIDES) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


# User entries that are not input. Notices (Monitor events, finished shells, hook
# feedback) wake the session but are not the user's; built-in commands such as /model or
# /login and their output leave the session where it was.
NOTICE = ("<task-notification>", "Stop hook feedback", "<system-reminder>")
LOCAL = ("<local-command-",)
BUILTIN = {"model", "login", "logout", "reload-plugins", "compact", "config", "status", "cost",
           "context", "effort", "fast", "mcp", "permissions", "resume", "doctor", "help", "memory",
           "hooks", "usage", "statusline", "theme", "vim", "add-dir", "export", "ide", "rename",
           "release-notes", "bug", "feedback", "tasks", "privacy-settings", "upgrade",
           "output-style", "agents", "plugin", "plugins", "skills"}
COMMAND = re.compile(r"<command-name>/?([\w:.-]+)</command-name>")
# A slash command the user typed is input that starts a conversation (/deliver webapp&92,
# /manager), unless it only keeps the session house.
HOUSEKEEPING = BUILTIN | {"clear", "exit", "quit"}
PLAIN_COMMAND = re.compile(r"/([\w:.-]+)(?:\s|$)")


def entry_kind(e, text):
    """"notice", "local" (a built-in command or its output) or "input"."""
    t = text.lstrip()
    if (e.get("origin") or {}).get("kind") == "task-notification" or t.startswith(NOTICE):
        return "notice"
    m = COMMAND.search(t[:300]) or PLAIN_COMMAND.match(t)
    return "local" if t.startswith(LOCAL) or (m and m.group(1) in HOUSEKEEPING) else "input"


def is_input(e, asks):
    """True for a user entry that is new input to the session: a prompt or a slash command
    (not a housekeeping one), another session's message, or the answer to a popup in
    `asks` (AskUserQuestion ids). open_ask keys a text ask on the last one, and a card's
    conversation starts there."""
    turn = user_turn(e)
    if not turn:
        return False
    content, results = turn
    if results:
        return any(b.get("tool_use_id") in asks for b in content
                   if isinstance(b, dict) and b.get("type") == "tool_result")
    text = block_text(content, " ")
    return bool(text.strip()) and entry_kind(e, text) == "input"


def transcript_tail(path, size=4_000_000):
    """The last `size` bytes (4 MB) of a transcript, as lines (the cut first line dropped)."""
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        start = max(0, f.tell() - size)
        f.seek(start)
        # split("\n"), not splitlines(): JSON can carry U+2028 and friends unescaped.
        return f.read().decode("utf-8", "replace").split("\n")[1 if start else 0:]


def transcript_path(session_id):
    """The session's transcript, ~/.claude/projects/<cwd slug>/<id>.jsonl, or None."""
    hits = glob.glob(os.path.expanduser(f"~/.claude/projects/*/{session_id}.jsonl")) if session_id else []
    return max(hits, key=os.path.getmtime) if hits else None


def open_ask(session_id, ended_ok=False, lines=None):
    """read_session's ask alone."""
    return read_session(session_id, ended_ok, lines)[0]


def read_session(session_id, ended_ok=False, lines=None, path=None, now=None, seen=None):
    """(ask, agents) from one pass over the session's transcript tail. `agents` holds the
    descriptions of the background agents still out (agents_out has the rules).

    The ask is what the session waits on the user for, or None:
    ("question", key, AskUserQuestion input, timestamp, at) for an unanswered
    AskUserQuestion, or, when `ended_ok`, ("text", key, its replies, timestamp, at) once its
    turn has ended (a turn_duration entry and nothing working since). A text ask's key is the last
    input the session got (a typed prompt or a popup answer), so the turns a Monitor or
    CI notice starts after it share one card, and its text is every reply since that
    input. No text ask while the user types in the session (user_typed). A
    background shell can keep a finished session "busy" in `claude agents`, so the
    transcript decides. `at` is the index in `lines` of the last input (is_input), or None.
    Only the tail is read; pass `lines` (and `path`) when you have read it already.
    A `seen` set gets the ask keys the tail shows answered, positive evidence only: a
    popup with its tool_result, a text ask's input with a later one the user typed or
    picked (another session's message, one the manager typed, or a notice is none). A
    running turn, or a key cut from the tail, answers nothing."""
    if lines is None:
        path = path or transcript_path(session_id)
        if not path:
            return None, []
        lines = transcript_tail(path)
    ask, asks, answered, ended = None, set(), set(), False
    calls, launches, reported = {}, {}, set()  # agent calls, those that launched, ids reported done
    # turn_from marks where the current turn's replies start; final is the last finished
    # turn's, the one a "No ask." line must be in (a notice can start a new turn after it).
    last_input, replies, turn_from, final = None, [], 0, []
    unanswered = set()  # inputs since the user's last own one: `seen` once they answer
    sent = manager_typed() if seen is not None else []
    for n, line in enumerate(lines):
        try:
            e = json.loads(line)
            content = (e.get("message") or {}).get("content")
        except (ValueError, AttributeError):
            continue
        kind = e.get("type")
        if kind in ("user", "attachment"):
            reported |= task_done(e) or set()
        if kind == "system" and e.get("subtype") == "turn_duration":
            ended = True
            final, turn_from = replies[turn_from:], len(replies)
            continue
        if kind not in ("user", "assistant") or e.get("isCompactSummary"):
            continue
        text = block_text(content, " ") if kind == "user" else ""
        what = entry_kind(e, text) if kind == "user" else "reply"
        if what == "local":
            continue
        ended = False  # it is working again; a notice wakes it too, but is no new input
        blocks = [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []
        if is_input(e, asks):  # a popup answer is input too
            if seen is not None and not NOTE_WRAPPER.match(text) \
                    and not any(by_manager(ts, t, sent) for ts, t in typed_in(e)):
                seen |= unanswered
                unanswered = set()
            unanswered.add(e.get("uuid"))
            last_input, replies, turn_from, final = (e.get("uuid"), e.get("timestamp"), n), [], 0, []
        for b in blocks:
            if b.get("type") == "tool_use" and b.get("name") == "AskUserQuestion":
                ask = (b.get("id"), b.get("input") or {}, e.get("timestamp"))
                asks.add(b.get("id"))
            elif b.get("type") == "tool_use" and b.get("name") in AGENT_TOOLS and kind == "assistant":
                calls[b.get("id")] = agent_summary(b)
            elif b.get("type") == "tool_result":
                answered.add(b.get("tool_use_id"))
                if b.get("tool_use_id") in calls and not b.get("is_error") and launched(e, b):
                    tur = e.get("toolUseResult") if isinstance(e.get("toolUseResult"), dict) else {}
                    launches[b["tool_use_id"]] = (calls[b["tool_use_id"]], tur.get("agentId"), e.get("timestamp"))
            elif b.get("type") == "text" and kind == "assistant" and (b.get("text") or "").strip():
                replies.append((e.get("timestamp"), b["text"].strip()))
    if seen is not None:
        seen |= answered & asks
        seen.discard(None)
    out = {k: v for k, v in launches.items() if not {k, v[1]} & reported}
    agents = agents_out(out.values(), path or transcript_path(session_id), now) if out else []
    at = last_input[2] if last_input else None
    if ask and ask[0] not in answered:
        return ("question",) + ask + (at,), agents
    if ended_ok and ended and replies and last_input and last_input[0] \
            and not said_no_ask(final) and not user_typed(lines):
        return ("text", last_input[0], "\n\n".join(t for _, t in replies), replies[-1][0], at), agents
    return None, agents


# Sessions end a turn that needs nothing from the user with this line (most plain-text
# cards were status updates). Only the last finished turn counts; a
# Stop hook's reply (the QA gate) lands inside that turn, before its turn_duration.
NO_ASK = re.compile(r"^[*_`\s]*no ask\.?[*_`\s]*$", re.I | re.M)


def said_no_ask(replies):
    return any(NO_ASK.search(text) for _, text in replies)


# type_answer.sh logs every prompt the manager types, one "<ISO time> <ref> <sha1>" a line.
TYPED_LOG = os.path.expanduser("~/.local/state/manager/typed.log")
AT_TERMINAL = 600  # seconds since the user last typed in a session that hold its text card


def user_typed(lines):
    """True when the user typed a prompt into the session in the last ten minutes, so they
    are at its terminal and a text card would only repeat what they read there. Prompts
    are read as chatsync reads theirs; one whose text type_answer.sh sent
    within two minutes of it is the manager's. The clock is read here, not NOW: watch.py
    imports this module once and keeps it."""
    now = datetime.datetime.now(datetime.timezone.utc)
    recent = [(ts, t) for ts, t in read_transcript(lines)[0]
              if when(ts) and (now - when(ts)).total_seconds() < AT_TERMINAL]
    if not recent:
        return False
    sent = manager_typed()
    return any(not by_manager(ts, t, sent) for ts, t in recent)


def manager_typed():
    """[(time, text hash)] for every answer type_answer.sh typed (TYPED_LOG)."""
    try:
        with open(TYPED_LOG) as f:
            sent = [line.split() for line in f]
    except OSError:
        sent = []
    return [(when(s[0]), s[2]) for s in sent if len(s) == 3 and when(s[0])]


def by_manager(ts, text, sent):
    """True when `text`, typed at `ts`, is one the manager typed within two minutes of it
    (`sent`, manager_typed)."""
    at, digest = when(ts), hashlib.sha1(text.encode()).hexdigest()
    return bool(at) and any(h == digest and abs((t - at).total_seconds()) <= 120 for t, h in sent)


def ask_cards(ref, item, title, ask):
    """The decision docs for one open ask, as {doc id: doc}. A question gets one card per
    tab, recommending the option labelled Recommended (or Rec), else the first. A
    plain-text ask gets one card that holds by default. A permission prompt gets one card
    with the prompt's options, recommending the first (this call once, in Claude Code's
    order), and its screen excerpt as context. Doc ids come from the ask's key,
    so writing the same ask twice names the same docs: a repeat is refused, never doubled."""
    kind, key, body, opened = ask[:4]
    base = "{}-{}{}".format(re.sub(r"[^\w.-]+", "-", ref.split(":", 1)[-1]), kind[0],
                            hashlib.sha1(key.encode()).hexdigest()[:8])
    opened = (opened or iso(NOW))[:19] + "Z"
    if kind == "text":
        return {base: {
            "workspace": ref, "item": item or "", "kind": "text",
            "question": f"{title or ref} finished its turn and waits on you. It asked in plain text, so answer in your own words, or pick one.",
            "recommendation": "Hold", "reason": "Nothing is typed until you answer.",
            "will_type": "", "options": ["Carry on", "Hold", "Close the workspace"],
            "context": body, "drafts": [], "links": [], "status": "open", "opened_at": opened,
        }}
    if kind == "permission":
        what = " / ".join(body["what"])[:300]
        head = body["header"] or "Permission"
        first = body["options"][0]  # parse_permission finds no prompt without option 1
        return {base: {
            "workspace": ref, "item": item or "", "kind": "permission",
            "question": f"{head}: {what}. {body['question']}" if what else f"{head}. {body['question']}",
            "recommendation": first, "reason": "Allows this one call only. Check the command first.",
            "will_type": first, "will_type_index": 1, "options": body["options"],
            "context": body["excerpt"], "drafts": [], "links": [], "status": "open", "opened_at": opened,
        }}
    qs = [q for q in body.get("questions") or [] if isinstance(q, dict)]
    cards = {}
    for i, q in enumerate(qs, 1):
        opts = [o for o in q.get("options") or [] if isinstance(o, dict)]
        rec = next((o for o in opts if re.search(r"\(Rec(ommended)?\)", o.get("label") or "")),
                   opts[0] if opts else {})
        doc_id = base + (f"-{i}" if len(qs) > 1 else "")
        cards[doc_id] = {
            "workspace": ref, "item": item or "", "question": q.get("question") or "",
            "recommendation": rec.get("label") or "", "reason": rec.get("description") or "",
            "will_type": rec.get("label") or "", "options": [o.get("label") or "" for o in opts],
            # The popup's number for will_type: a label scrubbed to [redacted] is pressed by it.
            "will_type_index": next((n for n, o in enumerate(opts, 1) if o is rec), None),
            "context": "\n".join(f"- {o.get('label') or ''}: {o.get('description') or ''}" for o in opts),
            "drafts": [{"label": o.get("label") or "", "recipient": "", "text": o["preview"]}
                       for o in opts if o.get("preview")],
            "links": [], "status": "open", "opened_at": opened,
        }
        # A multi-select tab or one with option previews has no "Type something" row that
        # type_answer can use, so own words from the page cannot go in. A multi-select tab
        # still takes several of its options as "A, B".
        if q.get("multiSelect"):
            cards[doc_id]["menu_only"] = "multi"
        elif any(o.get("preview") for o in opts):
            cards[doc_id]["menu_only"] = "preview"
    return cards


# ---------- the conversation behind a card, for the page's Full context ----------
CHAT_ROWS = 40          # entries a card carries, the user's message first when it fits
# Sizes count bytes as the poster writes them: JSON with non-ASCII escaped (an emoji
# takes 12), the way DOC_LIMIT counts.
CHAT_TEXT = 6000        # bytes per message, the latest one aside
CHAT_SUMMARY = 160      # characters
CHAT_BYTES = 20_000     # the entries before the latest message, together
CHAT_LATEST = 150_000   # the latest message stays whole up to this
# The page's Manager chat cuts its earlier messages by CHAT_TEXT and CHAT_BYTES (capChat),
# and chatsync stores each manager message as the latest.
AGENT_TOOLS = ("Agent", "Task", "Workflow")
SUMMARY_KEYS = ("description", "file_path", "path", "notebook_path", "url", "query", "pattern",
                "command", "skill", "action", "prompt")
# Nothing on the board may hold a secret, and when it is unclear, it is hidden: losing
# some prose is fine, a leak is not. Best effort, all linear in the text's length.
# A name holding one of these (any case, _ - . ignored) is a secret's name.
SECRET_WORDS = ("password", "passwd", "passphrase", "secret", "token", "credential", "cookie",
                "authorization", "apikey", "accesskey", "accountkey", "privatekey", "sessionkey",
                "signingkey", "encryptionkey", "masterkey", "sastoken", "requirepass", "masterauth")
SECRET_PARTS = {"pass", "sig", "auth", "bearer"}  # a whole part of the name (DB_PASS, sig=)
# Alone, these count only before = or a quoted value (pwd: /path, key: app, a function's
# signature: stay). With another part they are a secret's name (LICENSE_KEY,
# Ocp-Apim-Subscription-Key, X-Amz-Signature).
SOFT_PARTS = {"pwd", "key", "signature"}
# Config directives whose value follows a space (requirepass x, CONFIG SET masterauth "x").
SPACED = ("requirepass", "masterauth")
NAME = re.compile(r"[\w.-]+")
NAME_PARTS = re.compile(r"[_.-]+|(?<=[a-z])(?=[A-Z])")
# What follows a secret's name: closing markup (**, a quote, \"), a separator (: = == ->
# | > "is", a table cell, a tag), markup again, then the value: quoted (with a prefix such
# as f"", escaped quotes inside, running to the end of the line when unterminated) or
# the rest of the line ("password: correct horse battery staple").
QUOTED = (r"(?:\\\"(?:(?!\\\")[^\n])*(?:\\\")?"
          r"|\"(?:\\.|[^\"\\\n]|\"(?=[^\s,;:)}\]>|]))*\"?"
          r"|'(?:\\.|[^'\\\n]|'(?=[^\s,;:)}\]>|]))*'?"
          r"|`(?:[^`\n])*`?)")
AFTER_NAME = re.compile(r"(?P<lead>[*_`\"'\\\]]*\s*(?P<sep>:=|==?|:|：|->|=>|\||>|(?<=[ \t])-(?=[ \t])"
                        r"|(?<=\s)(?:is|was)\b)[*_]*\s*)"
                        r"(?P<value>(?P<quoted>(?:[rbfuRBFU]{1,2})?" + QUOTED + r")|\S[^\n]*)")
AFTER_FLAG = re.compile(r"(?P<lead>[ \t]+|=)(?P<value>(?P<quoted>" + QUOTED + r")|\S+)")
BARE_VALUE = re.compile(r"[ \t]+(?P<value>\S+)")  # "password hunter2": redacted when it looks like one
LINE_REST = re.compile(r"[^\n]*")
EMPTY_QUOTES = re.compile(r"""(?:[rbfuRBFU]{1,2})?(?:""|''|``|\\"\\")$""")
# An Authorization value keeps its first word only when it is one of these schemes.
AUTH_SCHEME = re.compile(r"(?i)(?:Bearer|Basic|Token|Digest|Negotiate|NTLM|SharedAccessSignature"
                         r"|AWS4-HMAC-SHA256)[ \t]+(?=\S)")
BLOCK_SCALAR = re.compile(r"[|>][+-]?$")  # YAML: password: |, token: >-
# A secret's name given as the value of a name or key field, then its value field:
# {"name": "DB_PASSWORD", "value": "x"}, - name: X / value: x, <add key="X" value="x"/>.
PAIR_NAME = re.compile(r"(?i)\b(?:name|key)[\"']?\s*[:=]\s*[\"']?([\w.-]+)")
PAIR_VALUE = re.compile(r"(?i)\bvalue[\"']?\s*[:=]\s*")
PAIR_WINDOW = 120
# Flag values that are never the secret itself (--token auto, --password $PW).
FLAG_WORDS = {"auto", "none", "true", "false", "stdin", "-"}
MIXED_CASE = re.compile(r"[a-z][A-Z]")


def secret_name(name):
    """"hard", "soft" (a bare pwd, key or signature: only before = or a quoted value) or
    None."""
    norm = re.sub(r"[_.-]", "", name).lower()
    if any(w in norm for w in SECRET_WORDS):
        return "hard"
    parts = [p.lower() for p in NAME_PARTS.split(name) if p]
    if set(parts) & SECRET_PARTS:
        return "hard"
    if set(parts) & SOFT_PARTS:
        return "soft" if len(parts) == 1 else "hard"
    return None


def redact_names(text):
    """The value after every secret's name, whatever it looks like (see AFTER_NAME: a
    quoted value, else the rest of the line), and the argument of a secret flag
    (--password x, --token=x, up to the next whitespace)."""
    out, pos = [], 0
    for m in NAME.finditer(text):
        if m.start() < pos:
            continue
        name = m.group().lstrip(".")
        kind = secret_name(name)
        if not kind:
            continue
        flag = name.startswith("-")
        v = (AFTER_FLAG if flag else AFTER_NAME).match(text, m.end())
        if not v and kind == "hard" and not flag:
            spaced = name.lower() in SPACED
            v = (AFTER_FLAG if spaced else BARE_VALUE).match(text, m.end())
            if v and (spaced or secret_like(v.group("value"))):
                out += [text[pos:v.start("value")], "[redacted]"]
                pos = v.end("value")
            continue
        if not v:
            continue
        value = v.group("value")
        if kind == "soft" and not v.group("quoted") and "=" not in v.group("lead"):
            continue
        if flag and not v.group("quoted") and (value.lower() in FLAG_WORDS or value[:1] in "$<"):
            continue
        start, end = v.start("value"), v.end("value")
        if not flag and v.group("sep") in ("is", "was") and not v.group("quoted"):
            # "The token is expiring Friday" is prose: only a word shaped like a secret goes.
            word = value.split()[0]
            if not secret_like(word):
                continue
            end = start + len(word)
        elif "authorization" in name.lower() and not v.group("quoted"):
            scheme = AUTH_SCHEME.match(text, start)  # Bearer, Basic: the value after it
            start = scheme.end() if scheme else start
        elif not flag and v.group("quoted") and EMPTY_QUOTES.match(value):
            end = LINE_REST.match(text, end).end()  # password="" hunter2: the rest goes too
        elif not flag and BLOCK_SCALAR.match(value.strip()):
            end = block_end(text, m.start(), end)
        out += [text[pos:start], "[redacted]"]
        pos = end
    return "".join(out) + text[pos:]


def block_end(text, name_at, end):
    """Where a YAML block scalar that starts after a name at `name_at` ends: the lines after
    `end` indented deeper than the name's line (blank lines inside it included)."""
    line = text[text.rfind("\n", 0, name_at) + 1:name_at]
    indent = len(line) - len(line.lstrip(" \t"))
    while end < len(text):
        nxt = text.find("\n", end + 1)
        nxt = len(text) if nxt < 0 else nxt
        row = text[end + 1:nxt]
        if row.strip() and len(row) - len(row.lstrip(" \t")) <= indent:
            break
        end = nxt
    return end


PAIR_VALUE_TEXT = re.compile(r"(?:[rbfuRBFU]{1,2})?" + QUOTED + r"|[^\s/>][^\n]*")


def redact_pairs(text):
    """The value field after a name or key field that holds a secret's name, on the same
    line or the next, within PAIR_WINDOW characters."""
    out, pos = [], 0
    for m in PAIR_NAME.finditer(text):
        if m.start() < pos or not secret_name(m.group(1)):
            continue
        f = PAIR_VALUE.search(text, m.end(), m.end() + PAIR_WINDOW)
        if not f or text.count("\n", m.end(), f.start()) > 1:
            continue
        v = PAIR_VALUE_TEXT.match(text, f.end())
        if v:
            out += [text[pos:v.start()], "[redacted]"]
            pos = v.end()
    return "".join(out) + text[pos:]


def secret_like(value):
    """True when a word after a secret's name with no separator ("password hunter2", a
    bare "bearer") looks like a secret, not prose ("Use bearer authentication"): 6 or more
    characters with a digit or mixed case, or 20 or more."""
    return len(value) >= 6 and (any(c.isdigit() for c in value) or bool(MIXED_CASE.search(value))
                                or len(value) >= 20)


GIT_HOSTS = ("github.com", "gitlab.com", "bitbucket.org", "dev.azure.com", "visualstudio.com")


def redact_url_user(m):
    host = m.group(3)[1:].lower()
    if secret_like(m.group(2)) and any(host == h or host.endswith("." + h) for h in GIT_HOSTS):
        return m.group(1) + "[redacted]" + m.group(3)
    return m.group(0)


def redact_bearer(m):
    return m.group(1) + "[redacted]" if secret_like(m.group(2)) else m.group(0)


SECRETS = (
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)"), "[redacted]"),
    (re.compile(r"\b(?:glpat|gldt|glrt|glptt)[-_][\w-]{10,}"), "[redacted]"),
    (re.compile(r"\bgh[opsur]_[A-Za-z0-9]{20,}"), "[redacted]"),
    (re.compile(r"\bgithub_pat_\w{20,}"), "[redacted]"),
    (re.compile(r"\bsk-[\w-]{16,}"), "[redacted]"),
    (re.compile(r"\bxox[abposr]-[\w-]{10,}"), "[redacted]"),
    (re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), "[redacted]"),
    (re.compile(r"\beyJ[\w-]{10,}\.[\w-]{10,}\.[\w-]*"), "[redacted]"),
    (re.compile(r"\bnpm_[A-Za-z0-9]{30,}"), "[redacted]"),
    (re.compile(r"\bAIza[\w-]{30,}"), "[redacted]"),
    # user:password@ in a URL, the user possibly empty (redis://:pw@host), the password
    # running to the last @ before the host.
    (re.compile(r"(?i)(?<![\w+.-])([a-z][\w+.-]*://[^\s:/@]*:)[^\s/]*@"), r"\1[redacted]@"),
    # A token as the user, no colon: https://<token>@github.com/x.git.
    (re.compile(r"(?i)(?<![\w+.-])([a-z][\w+.-]*://)([^\s:/@]+)(@[^\s/:]+)"), redact_url_user),
    # CLI forms that name no secret: curl -u user:pass, mysql -pPASS or -p PASS,
    # sshpass -p, docker login -p.
    (re.compile(r"((?<!\S)(?:-u|--user)[ \t]+[^\s:]*:)\S+"), r"\1[redacted]"),
    (re.compile(r"(\b(?:redis|valkey)-cli\b(?:[ \t]+[^\s|;&]+){0,12}?[ \t]+-a(?:[ \t]+|=)?)(?=[^\s-])\S+"),
     r"\1[redacted]"),
    (re.compile(r"(\b(?:mysql\w*|mariadb\w*|sshpass|login)\b(?:[ \t]+[^\s|;&]+){0,12}?[ \t]+-p(?:[ \t]+|=)?)"
                r"(?=[^\s-])\S+"), r"\1[redacted]"),
    (None, redact_pairs),  # whole-text passes, in this order
    (None, redact_names),
    (re.compile(r"(?i)(\bbearer\s+)([\w.~+/=-]{8,})"), redact_bearer),
)


def scrub(text, cap=None):
    """Secrets out, then cut to `cap` characters (cutting first could hide a token's shape)."""
    text = text or ""
    for pattern, repl in SECRETS:
        text = repl(text) if pattern is None else pattern.sub(repl, text)
    return text if cap is None or len(text) <= cap else text[:cap - 1] + "…"


CONTEXT_CHARS = 3000  # a card's context keeps its last characters


def scrub_card(doc):
    """Every text a decision doc carries, scrubbed in place, the context then cut to its
    last CONTEXT_CHARS (scrubbing first: a cut could hide a token's shape). An option
    label that scrubbing changed gets " (option N)", its number in the popup, so scrubbed
    labels stay apart; will_type, recommendation and the drafts' labels follow it."""
    for k in ("question", "context", "reason"):
        if isinstance(doc.get(k), str):
            doc[k] = scrub(doc[k])
    if isinstance(doc.get("context"), str):
        doc["context"] = doc["context"][-CONTEXT_CHARS:]
    labels = {}
    for n, o in enumerate(doc.get("options") or [], 1):
        if isinstance(o, str):
            clean = scrub(o)
            labels[o] = clean if clean == o else f"{clean} (option {n})"
    doc["options"] = [labels.get(o, o) if isinstance(o, str) else o for o in doc.get("options") or []]
    for k in ("recommendation", "will_type"):
        if isinstance(doc.get(k), str):
            doc[k] = labels.get(doc[k]) or scrub(doc[k])
    for d in doc.get("drafts") or []:
        if isinstance(d, dict) and isinstance(d.get("label"), str):
            d["label"] = labels.get(d["label"]) or scrub(d["label"])
        if isinstance(d, dict) and isinstance(d.get("text"), str):
            d["text"] = scrub(d["text"])
    return doc


COMMAND_ARGS = re.compile(r"<command-args>(.*?)</command-args>", re.S)


def typed_command(e):
    """"/name args" for a user entry that is a slash command the user typed, or None."""
    turn = user_turn(e)
    if not turn or turn[1]:
        return None
    text = block_text(turn[0]).strip()
    name = COMMAND.search(text[:500])
    if name:
        args = COMMAND_ARGS.search(text)
        name, args = name.group(1), (args.group(1).strip() if args else "")
    elif text.startswith("/") and not text.startswith("//"):
        name, _, args = text[1:].partition(" ")
        args = args.strip()
    else:
        return None
    if not name or name in HOUSEKEEPING:
        return None
    return f"/{name} {args}".strip()


def tool_summary(name, inp):
    """One line saying what a tool call did: Bash its description (or command), a file tool
    its path, WebFetch its domain, any other built-in tool the first of its SUMMARY_KEYS it
    has. An MCP tool (mcp__…) and WebSearch show nothing. Never raises."""
    if not isinstance(inp, dict) or name.startswith("mcp__"):
        return ""  # another service's tool: its inputs can hold personal or client data
    get = lambda k: inp[k] if isinstance(inp.get(k), str) else ""  # noqa: E731
    if name == "WebFetch":
        try:
            text = urllib.parse.urlsplit(get("url")).hostname or ""
        except ValueError:
            text = ""
    elif name == "WebSearch":
        text = ""
    elif name == "Bash":
        text = get("description") or scrub(" ".join(get("command").split()))[:120]
    elif name in ("Read", "Edit", "Write", "NotebookEdit", "MultiEdit"):
        text = get("file_path") or get("notebook_path")
    else:
        found = [get(k) for k in SUMMARY_KEYS if get(k).strip()]
        text = found[0] if found else ""
    return scrub(" ".join(text.split()), CHAT_SUMMARY)


# Input that keys a text ask but is no place to start the conversation: the card shows
# the real input before it instead.
NOT_A_START = ("[Request interrupted", "Here is a note offered by a side agent")
NOTE_WRAPPER = re.compile(r"^\s*(?:\[cmux agent message\]|Another Claude session sent a message:?)\s*"
                          r"(?:<agent-message[^>]*>\s*)?")


def inputs_in(lines):
    """The index in `lines` of every input (is_input), oldest first, in one pass."""
    out, asks = [], set()
    for n, e in transcript_entries(lines):
        if is_input(e, asks):
            out.append(n)
        for b in (e.get("message") or {}).get("content") or []:
            if isinstance(b, dict) and b.get("type") == "tool_use" and b.get("name") == "AskUserQuestion":
                asks.add(b.get("id"))
    return out


def conversation_start(lines, at):
    """Where a card's conversation starts: the input open_ask keyed it on (`at`), or the
    last input before it when that is an interrupt marker or a side agent's note."""
    def a_start(n):
        e = next((e for _, e in transcript_entries(lines[n:n + 1])), {})
        return not block_text((e.get("message") or {}).get("content"), " ").lstrip().startswith(NOT_A_START)
    if at is None or a_start(at):
        return at
    return next((n for n in reversed(inputs_in(lines[:at])) if a_start(n)), None)


def asked(lines, before, ids):
    """Which of the tool_use `ids` called before `before` were AskUserQuestion popups. Reads
    back only until it has seen them all."""
    found, seen = set(), set()
    for line in reversed(lines[:before]):
        try:
            e = json.loads(line)
        except ValueError:
            continue
        content = (e.get("message") or {}).get("content") if isinstance(e, dict) else None
        for b in content if isinstance(content, list) else []:
            if isinstance(b, dict) and b.get("type") == "tool_use" and b.get("id") in ids:
                seen.add(b["id"])
                if b.get("name") == "AskUserQuestion":
                    found.add(b["id"])
        if seen >= ids:
            break
    return found


def note_row(e, answers, ts):
    """The first row when the input that starts the conversation is not something the user
    typed: a popup answer (`answers`, only the popups' results: never another tool's
    output), or another session's message (its wrapper stripped)."""
    if answers:
        return {"role": "note", "label": "Popup answer", "at": ts,
                "text": "\n".join(block_text(b.get("content")) for b in answers).strip()}
    text = block_text((e.get("message") or {}).get("content"), " ")
    label = "Message from another session" if NOTE_WRAPPER.match(text) else "Input"
    text = NOTE_WRAPPER.sub("", text).replace("</agent-message>", "").strip()
    return {"role": "note", "label": label, "text": text, "at": ts}


def ask_transcript(lines, stop_id=None, start_at=None):
    """(entries, truncated): the session's conversation from the user's last message up to
    the ask, as the page's Full context shows it. `start_at` is that input's index in
    `lines`, as open_ask gives it (inputs_in finds it when it is not given);
    conversation_start may move it back. Only the entries from there on are read.
    `stop_id` is an AskUserQuestion's tool_use id: the conversation ends before it (the card
    is that question). Thinking never shows: it often restates what it read. A call still
    without a result is `running`; a background agent that started is `launched`. Texts
    stay raw here: cap_transcript scrubs and cuts the rows it keeps."""
    if start_at is None:
        start_at = (inputs_in(lines) or [None])[-1]
    start = conversation_start(lines, start_at)
    rows, calls, first, queued = [], {}, None, []
    for n, e in transcript_entries(lines[start or 0:]):
        n += start or 0
        kind, ts, m = e.get("type"), e.get("timestamp"), e.get("message") or {}
        content = m.get("content") if isinstance(m.get("content"), list) else []
        results = [b for b in content if isinstance(b, dict) and b.get("type") == "tool_result"]
        if kind in ("user", "attachment"):
            command = typed_command(e)
            for at, text in typed_in(e) + ([(ts, command)] if command else []):
                row = {"role": "user", "text": text, "at": at}
                if kind == "attachment":
                    queued.append(row)
                else:
                    # A queued prompt delivered again (as a turn or mid-turn): keep the last.
                    q = next((q for q in queued if same_message((q["at"], q["text"]), (at, text))), None)
                    if q:
                        queued = [r for r in queued if r is not q]
                        rows = [r for r in rows if r is not q]
                rows.append(row)
                first = row if n == start and first is None else first
            if n == start and first is None:
                popups = asked(lines, n, {b.get("tool_use_id") for b in results} - {None})
                first = note_row(e, [b for b in results if b.get("tool_use_id") in popups], ts)
                rows.append(first)
            settle(calls, e, results)
            continue
        if kind != "assistant":
            continue
        for b in content:
            t = b.get("type") if isinstance(b, dict) else None
            if t == "text" and (b.get("text") or "").strip():
                rows.append({"role": "assistant", "model": m.get("model") or "", "at": ts,
                             "text": b["text"].strip()})
            if t == "tool_use":
                if stop_id and b.get("id") == stop_id:
                    return cap_transcript(rows, first)
                rows.append(step_row(b, ts, calls))
    return cap_transcript(rows, first)


def step_row(b, ts, calls, summarise=True):
    """The timeline row for one tool_use block, `running` until settle() reads its result.
    `calls` remembers it by the call's id. Without `summarise`, the row keeps the call's
    input for finish_step instead."""
    name = b.get("name") or "tool"
    inp = b.get("input") if isinstance(b.get("input"), dict) else {}
    summary = call_summary(name, inp) if summarise else ""
    if name in AGENT_TOOLS:
        row = {"role": "agent", "name": name, "description": summary,
               "model": inp.get("model") or "", "status": "running", "at": ts}
        # Agent runs in the background unless told otherwise: without the flag,
        # its result says whether it started or finished.
        bg = inp.get("run_in_background")
        ok = "launched" if bg else "done" if bg is False else None
    else:
        row = {"role": "tool", "name": name, "status": "running", "summary": summary, "at": ts}
        ok = "done"
    if not summarise:
        row["_input"] = inp
    calls[b.get("id")] = (row, ok)
    return row


def call_summary(name, inp):
    try:
        return tool_summary(name, inp)
    except Exception:  # one odd call must not cost the card its conversation
        return ""


def finish_step(row):
    """A copy of an unsummarised step_row, summarised as step_row would have done."""
    row = dict(row)
    inp = row.pop("_input", None)
    if inp is not None:
        row["description" if row["role"] == "agent" else "summary"] = call_summary(row["name"], inp)
    return row


def settle(calls, e, results):
    """Set the status of each call in `calls` that one of `results` (entry `e`'s
    tool_result blocks) answers."""
    for b in results:
        if b.get("tool_use_id") in calls:
            row, ok = calls.pop(b["tool_use_id"])
            row["status"] = "failed" if b.get("is_error") else ok or (
                "launched" if launched(e, b) else "done")


LAUNCHED = re.compile(r"(?i)\b(?:async agent launched|running in the background)\b")


def launched(e, result):
    """True when an agent call's result says it started in the background, not finished:
    its toolUseResult status when it has one (async_launched or completed), else its text."""
    tur = e.get("toolUseResult")
    if isinstance(tur, dict) and tur.get("status"):
        return tur["status"] == "async_launched"
    return bool(LAUNCHED.search(block_text(result.get("content"))[:500]))


def transcript_entries(lines):
    """(index in `lines`, entry) for every entry that parses."""
    for n, line in enumerate(lines):
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if isinstance(e, dict) and not e.get("isCompactSummary"):
            yield n, e


# A background agent reports back in a user entry (or, while the session is busy, a
# queued_command attachment) that starts with <task-notification>, naming its agent id in
# <task-id>, its call in <tool-use-id>, and <status> completed, failed or killed. Shells
# and Monitors send these too; their ids match no agent call.
TASK_DONE = re.compile(r"<task-id>([^<]*)</task-id>.*?<status>(?:completed|failed|killed)</status>", re.S)
TASK_CALL = re.compile(r"<tool-use-id>([^<]*)</tool-use-id>")
AGENT_QUIET = 30 * 60      # an agent whose own transcript is this still counts as finished
AGENT_MAX = 3 * 3600       # and any agent this long after its launch: a lost report must not hide a session


def task_done(e):
    """{agent id, call id} an entry reports finished, or None."""
    a = e.get("attachment") if isinstance(e.get("attachment"), dict) else {}
    if e.get("type") == "user":
        text = block_text((e.get("message") or {}).get("content"))
    elif a.get("type") == "queued_command":
        text = block_text(a.get("prompt"))
    else:
        return None
    text = text.lstrip()
    m = TASK_DONE.search(text) if text.startswith("<task-notification>") else None
    if not m:
        return None
    call = TASK_CALL.search(text)
    return {m.group(1), call.group(1) if call else None} - {None}


def subagents_dir(path):
    """Where a session's subagents write their own transcripts, agent-<id>.jsonl."""
    return os.path.join(path[:-len(".jsonl")], "subagents")


def agent_summary(b):
    """An Agent, Task or Workflow call's one-line view, as a card's conversation shows it."""
    inp = b.get("input") if isinstance(b.get("input"), dict) else {}
    try:
        return tool_summary(b.get("name") or "", inp) or b.get("name") or "agent"
    except Exception:  # one odd call must not cost the card its conversation
        return b.get("name") or "agent"


def agents_out(launches, path, now=None):
    """The descriptions of the background agents in `launches` ((description, agent id,
    launch timestamp) for each one whose result said it started and that sent no report
    since, read_session) that still count as running. One counts as finished anyway once
    its own transcript under `path` has been still for AGENT_QUIET, or AGENT_MAX after
    its launch. Without an agent id, the newest subagent transcript of the session
    stands in for its own; with none at all, its launch time does."""
    now = datetime.datetime.now(datetime.timezone.utc).timestamp() if now is None else now
    folder = subagents_dir(path) if path else None
    every = glob.glob(os.path.join(folder, "*.jsonl")) if folder else []
    running = []
    for desc, agent, ts in launches:
        at = when(ts).timestamp() if when(ts) else now
        own = [os.path.join(folder, f"agent-{agent}.jsonl")] if agent and folder else []
        times = [at]
        for f in own if agent else every:
            try:
                times.append(os.path.getmtime(f))
            except OSError:
                pass
        if now - at < AGENT_MAX and now - max(times) < AGENT_QUIET:
            running.append(desc)
    return running


# A reply line that asks a question, markdown and closing quotes allowed after the "?".
QUESTION = re.compile(r"\?[\s*_`'\")\]]*$")


def question_in(reply):
    """The line of a reply's last three that asks a question, or None."""
    lines = [line.strip() for line in reply.splitlines() if line.strip()][-3:]
    return next((line[:160] for line in reversed(lines) if QUESTION.search(line)), None)


def waits_on_agents(ask, agents):
    """True when background agents are out and nothing open asks the user: no popup, and
    no turn-ending reply with a question in it (question_in). When unsure, it is an ask."""
    return bool(agents) and (ask is None or ask[0] == "text" and not question_in(ask[2]))


def agents_note(agents):
    return f"agent running: {agents[0]}"[:160] if len(agents) == 1 else f"{len(agents)} agents running"


def fit(text, limit):
    """`text` cut to the longest start that takes at most `limit` bytes as JSON, ending
    in "…" when cut. Cut after scrubbing, like scrub's own cap: a cut could hide a
    token's shape."""
    if len(json.dumps(text)) <= limit:
        return text
    lo, hi = 0, min(len(text), limit)  # a character takes at least a byte
    while lo < hi:
        mid = (lo + hi + 1) // 2
        lo, hi = (mid, hi) if len(json.dumps(text[:mid] + "…")) <= limit else (lo, mid - 1)
    return text[:lo] + "…"


def fit_doc(doc):
    """A decision doc over DOC_LIMIT as written gets its conversation's longest text cut
    to fit: the conversation's own budgets leave out the question, context and drafts."""
    over = len(json.dumps(doc, indent=1)) - DOC_LIMIT
    texts = [r for r in doc.get("transcript") or [] if "text" in r]
    if over > 0 and texts:
        r = max(texts, key=lambda r: len(json.dumps(r["text"])))
        r["text"] = fit(r["text"], max(len(json.dumps(r["text"])) - over, 0))
    return doc


def cap_transcript(rows, first):
    """At most CHAT_ROWS rows, scrubbed and cut. The latest message (the session's last
    reply, usually the ask; with none, the last text) stays whole up to CHAT_LATEST, and
    every row after it stays; the rows before it are cut to CHAT_TEXT and share
    CHAT_BYTES. The user's message
    (`first`) stays first when it fits; the oldest rows after it go first, then that
    message. With no message of theirs in sight, the conversation's start is not shown,
    so it counts as truncated."""
    start = next((i for i, r in enumerate(rows) if r is first), None)
    head = rows[start:start + 1] if start is not None else []
    tail = rows[start + 1:] if start is not None else rows
    truncated = start is None and bool(rows) or len(head) + len(tail) > CHAT_ROWS
    tail = tail[len(tail) - (CHAT_ROWS - len(head)):] if len(head) + len(tail) > CHAT_ROWS else tail
    # Only the rows kept are scrubbed: a long tail holds thousands.
    rows = head + tail
    texts = [i for i, r in enumerate(rows) if "text" in r]
    latest = next((i for i in reversed(texts) if rows[i]["role"] == "assistant"), texts[-1] if texts else None)
    for i in texts:
        rows[i]["text"] = fit(scrub(rows[i]["text"]), CHAT_LATEST if i == latest else CHAT_TEXT)
    keep = len(rows) - 1 if latest is None else latest  # from here on, every row stays
    sizes = [len(json.dumps(r)) + 2 for r in rows]  # with its ", "
    total, gone = sum(sizes[:keep]), set()
    for i in [*range(len(head), keep), *range(min(len(head), keep))]:
        if total <= CHAT_BYTES:
            break
        total, truncated = total - sizes[i], True
        gone.add(i)
    return [r for i, r in enumerate(rows) if i not in gone], truncated


def load_carded():
    """The ledger {ask key: {"cards": [doc ids], "posted": bool}}. Older entries were a
    bare list of doc ids, written by hand, so they count as posted."""
    try:
        with open(CARDED) as f:
            carded = json.load(f)
    except (OSError, ValueError):
        return {}
    if not isinstance(carded, dict):
        return {}
    return {k: v if isinstance(v, dict) else {"cards": v, "posted": True} for k, v in carded.items()}


# A tool permission prompt never reaches the transcript. `claude agents` says the session
# waits on one, and the foot of its screen holds it:
#   ──────────────────────────────
#    Bash command
#    Tip: auto mode handles these prompts for you — choose "switch to auto mode" below
#    Create empty sample file and print date
#   ╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌
#    touch perm-sample-2.txt && date
#   ╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌
#    Do you want to proceed?
#    ❯ 1. Yes
#      2. Yes, and always allow access to
#         /tmp/sample from this project
#      3. Yes, and switch to auto mode · auto mode handles these prompts for you
#      4. No
#
#    Esc to cancel · Tab to amend
PERMISSION = "perm-"  # a permission ask's key starts so
PROMPT_LINES = 60     # screen lines read for one: an edit's diff can be long
OPTION = re.compile(r"^(\s*(?:❯\s*)?)(\d+)\.\s+(.*\S)")
PROMPT_FOOT = 3       # lines below the options a prompt may show (its key hints)


def at_permission(r):
    """True when the roll call row's session waits on a tool permission prompt."""
    return r.get("status") == "waiting" and "permission" in (r.get("waitingFor") or "")


def parse_permission(screen):
    """{header, what, question, options, excerpt} for the permission prompt at the foot of
    `screen`, or None when there is none: the last numbered list on screen with a line
    ending in "?" just above it. `what` holds the lines between the prompt's top rule and
    its question (a Bash call's description and command), without tips or dashed rules."""
    lines = [line.rstrip() for line in (screen or "").splitlines()]
    first = next((i for i in range(len(lines) - 1, -1, -1)
                  if (m := OPTION.match(lines[i])) and m.group(2) == "1"), None)
    if first is None:
        return None
    column = len(OPTION.match(lines[first]).group(1))  # where the numbers sit
    options, end = [], first
    for end in range(first, len(lines)):
        m, line = OPTION.match(lines[end]), lines[end]
        if m and int(m.group(2)) == len(options) + 1:
            options.append(m.group(3))
        elif line.strip() and len(line) - len(line.lstrip()) > column:
            options[-1] += " " + line.strip()  # a long label wraps onto the next line
        else:
            break
    else:
        end = len(lines)
    if len([line for line in lines[end:] if line.strip()]) > PROMPT_FOOT:
        return None
    q = next((i for i in range(first - 1, -1, -1) if lines[i].strip()), None)
    if q is None or not lines[q].strip().endswith("?"):
        return None
    top = next((i for i in range(q - 1, -1, -1) if lines[i].lstrip().startswith("─")), None)
    # Without the top rule in view (a long edit's diff), the lines above are not the header.
    body = [line.strip() for line in lines[top + 1:q]
            if line.strip() and not line.strip().startswith("Tip:") and line.strip().strip("╌")] \
        if top is not None else []
    top = -1 if top is None else top
    return {"header": body[0] if body else "", "what": body[1:], "question": lines[q].strip(),
            "options": options, "excerpt": "\n".join(lines[top + 1:end]).strip("\n")}


def pending_calls(lines):
    """The ids of the tool calls in a transcript tail still without a result, in order."""
    out = {}
    for _, e in transcript_entries(lines or []):
        for b in (e.get("message") or {}).get("content") or []:
            if isinstance(b, dict) and b.get("type") == "tool_use":
                out[b.get("id")] = True
            elif isinstance(b, dict) and b.get("type") == "tool_result":
                out.pop(b.get("tool_use_id"), None)
    return list(out)


def permission_ask(ref, r, lines=None):
    """("permission", key, prompt, opened, None) for the permission prompt on the screen of
    `ref`, a session at_permission, or None when the screen shows none. The key comes
    from the session, the calls its transcript tail (`lines`) shows waiting on a result,
    and the prompt's words, spaces left out (a resize rewraps them). So the same prompt
    keeps one card, and the next prompt gets its own, even one that repeats a command."""
    screen = cmux("read-screen", "--workspace", ref, "--lines", str(PROMPT_LINES), timeout=5) \
        if ref.startswith("workspace:") else None
    prompt = parse_permission(screen)
    if not prompt:
        print(f"PERMISSION PROMPT UNREAD {ref}: read its screen and card it by hand", file=sys.stderr)
        return None
    words = re.sub(r"\s+", "", "\n".join([prompt["header"], *prompt["what"], prompt["question"], *prompt["options"]]))
    calls = " ".join(map(str, pending_calls(lines)))
    key = PERMISSION + hashlib.sha1(f"{r.get('session')}\n{calls}\n{words}".encode()).hexdigest()[:16]
    waited = r.get("waitingMin")
    opened = iso(NOW - datetime.timedelta(minutes=waited)) if isinstance(waited, int) else None
    return ("permission", key, prompt, opened, None)


def open_asks(rows, tails=None, held=None, answered=None):
    """[(ref, row, ask)] for every session waiting on the user: an open AskUserQuestion, a
    tool permission prompt (permission_ask, read from the screen), or
    a turn that ended on a plain reply (a session that asks for an approval in plain text
    raises no popup, so it needs a card too). A plain reply that asks nothing
    (question_in) while background agents run (agents_out) waits on them, not on the
    user: a `held` list gets (ref, row, ask, agents) for it instead. When unsure, it is
    an ask. A `tails` dict gets {ref: transcript tail} for each ask, so the caller need
    not read it again. An `answered` dict {ref: None} names sessions to check: each one
    whose transcript was read gets the ask keys it shows answered (read_session)."""
    out = []
    for ref, r in rows.items():
        if not r.get("session") or r.get("status") == "no claude" or own_session(ref, r):
            continue
        # The MR Watcher ends a turn every scan; its asks reach the user as popups or MR rows.
        ended_ok = (r.get("title") or "").strip() != MR_WATCHER
        lines = None
        try:
            path = transcript_path(r.get("session"))
            lines = transcript_tail(path) if path else None
            seen = set() if answered is not None and ref in answered and lines is not None else None
            ask, agents = read_session(r.get("session"), ended_ok, lines, path, seen=seen) \
                if lines is not None else (None, [])
            if seen is not None:
                answered[ref] = seen
        except Exception as err:  # one bad transcript must not stop the others
            print(f"CARD CHECK FAILED {ref}: {err!r}, read its screen and card it by hand",
                  file=sys.stderr)  # stderr: in the watch, stdout lines wake the manager
            ask, agents = None, []
            if not at_permission(r):
                continue
        if not ask and at_permission(r):  # never in the transcript: read off the screen
            ask = permission_ask(ref, r, lines)
        if ask and waits_on_agents(ask, agents):
            if held is not None:
                held.append((ref, r, ask, agents))
        elif ask:
            out.append((ref, r, ask))
            if tails is not None:
                tails[ref] = lines or []
    return out


def card_questions(rows, withdraw=None, failed=()):
    """Card every open ask that has no card on the board yet. Returns (writes, {doc id:
    ask key}). A `withdraw` list gets (ref, title, doc ids, agents, ledger key) for each
    posted text card whose session now waits on background agents instead (open_asks),
    for the manager to withdraw; the caller marks it told (mark_withdrawn) once it has
    said so. When that ask is open again with no agents out, its card goes out once more
    under new doc ids, keyed `<ask key>#<n>` in the ledger (live_key). The script
    decides everything; the Board poster writes the batch and then marks it posted, so
    until then the same docs, with the same ids, come back each pass.
    A posted card whose ask was answered in the session (read_session), or whose
    workspace or Claude is gone, gets `gone_at` and `gone_seen` in the ledger, the first
    and latest pass that saw it so. Once they are GONE_AFTER apart the sweep withdraws
    it (gone_cards), and once a read confirms that (close_gone) an ask open again is
    carded again, as above. With a roll call source `failed` that can hide a session,
    no pass sees anything gone.
    The watch misses follow-up questions while a ring is unread (an unread ring raises no
    new one), so every pass reads the transcripts."""
    carded, writes, docmap, tails, held = load_carded(), [], {}, {}, []
    answered = {v["ref"]: None for v in carded.values() if v.get("posted") and v.get("ref") and not withdrawn(v)}
    found = open_asks(rows, tails, held, answered)
    still = {ask[1] for _, _, ask in found}
    # An unposted card for an ask that has since closed must not go out (it would land
    # open for something already answered).
    carded = {k: v for k, v in carded.items() if v.get("posted") or k.partition("#")[0] in still}
    # A posted one is marked gone on positive evidence only: its ask answered in the
    # transcript, its permission prompt gone (the session waits on none, or on another
    # one its screen shows), or its workspace or Claude gone from the roll call. No transcript, a
    # read error or a turn still running is no evidence; a hand-written entry (no ref)
    # is withdrawn by hand. A new session in the workspace (/clear, a new claude) is
    # evidence too. gone_seen moves only on a pass that sees the evidence again, so one
    # odd reading never withdraws a live card; an ask seen open clears it all. Once a
    # withdrawal went out the entry is withdrawn instead, and an ask open again is
    # carded again.
    waiting = still | {ask[1] for _, _, ask, _ in held}
    prompts = {ref: ask[1] for ref, _, ask in found if ask[0] == "permission"}
    blind = bool(HIDES_SESSIONS & set(failed or ()))
    for key, entry in carded.items():
        if not entry.get("posted") or withdrawn(entry):
            continue
        ask, ref = key.partition("#")[0], entry.get("ref")
        if ask in waiting:
            for field in ("gone_at", "gone_seen", "read_at", "first_read_at"):
                entry.pop(field, None)
        elif ref and not blind and (ref not in rows
                                    or rows[ref].get("status") == "no claude"
                                    or new_session(entry, rows[ref])
                                    or ask in (answered.get(ref) or ())
                                    or (ask.startswith(PERMISSION)
                                        and (ref in prompts or not at_permission(rows[ref])))):
            entry.setdefault("gone_at", iso(NOW))
            entry["gone_seen"] = iso(NOW)
    for ref, r, ask, agents in held:
        key = live_key(carded, ask[1])
        entry = carded.get(key)
        if withdraw is not None and entry and entry.get("posted") and not withdrawn(entry):
            withdraw.append((ref, r.get("title") or "", list(entry.get("cards") or []), agents, key))
    for ref, r, ask in found:
        key = live_key(carded, ask[1])
        entry = carded.get(key)
        if entry and entry.get("posted"):
            if not withdrawn(entry):
                continue
            # Withdrawn (while agents ran, or as gone) and open now: card it again. A
            # withdraw that never landed leaves a duplicate; a lost live ask is worse.
            key, entry = f"{ask[1]}#{int(key.rpartition('#')[2]) + 1 if '#' in key else 1}", None
        cards = ask_cards(ref, item_of(r), r.get("title"), (ask[0], key) + tuple(ask[2:]))
        try:
            chat, cut = ask_transcript(tails[ref], ask[1] if ask[0] == "question" else None, ask[4])
        except Exception as err:  # the card matters more than its transcript
            print(f"TRANSCRIPT FAILED {ref}: {err!r}", file=sys.stderr)
            chat, cut = [], False
        os.makedirs(os.path.join(STATE_DIR, "cards"), exist_ok=True)
        for n, (doc_id, doc) in enumerate(cards.items()):
            scrub_card(doc)
            if (r.get("title") or "").strip() == MR_WATCHER:
                doc["panel"] = "mr"
            # A popup's tabs share one conversation: the first tab's doc holds it, the
            # others point there.
            if chat and n:
                doc["transcript_from"] = next(iter(cards))
            elif chat:
                doc["transcript"] = chat
                if cut:
                    doc["transcript_truncated"] = True
            fit_doc(doc)
            path = os.path.join(STATE_DIR, "cards", doc_id + ".json")
            with open(path, "w") as f:
                json.dump(doc, f, indent=1)
            writes.append({"op": "set", "collection": "decisions", "doc_id": doc_id, "file_path": path})
            docmap[doc_id] = key
        if not entry:
            carded[key] = {"cards": list(cards), "posted": False, "at": iso(NOW), "ref": ref,
                           "session": r.get("session")}
    save_carded(carded)
    return writes, docmap


def live_key(carded, key):
    """The ledger key of an ask's newest card: `key`, or its latest re-post `key#n`. The
    highest n, not the first gap: an older re-post may have been pruned (close_gone)."""
    ns = [int(k[len(key) + 1:]) for k in carded if k.startswith(key + "#") and k[len(key) + 1:].isdigit()]
    return f"{key}#{max(ns)}" if ns else key


def write_atomic(path, data):
    """Whole or not at all: another process may read the file at any moment."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=1)
    os.replace(tmp, path)


def save_carded(carded):
    write_atomic(CARDED, carded)


def mark_withdrawn(keys):
    """The manager has been told to withdraw these keys' cards (card_questions)."""
    carded = load_carded()
    for key in keys:
        if key in carded:
            carded[key]["withdraw_told"] = True
    save_carded(carded)


def gone_long(entry):
    """True once a pass GONE_AFTER after the first that saw the ask answered or its
    session gone saw that evidence again (card_questions): one odd reading, or a pass
    that no longer sees it, is not enough."""
    first, last = when(entry.get("gone_at")), when(entry.get("gone_seen"))
    return bool(first and last and (last - first).total_seconds() >= GONE_AFTER)


def new_session(entry, row):
    """True when the card's workspace now runs another session (/clear, a new claude)."""
    return bool(entry.get("session") and row.get("session") and row["session"] != entry["session"])


def withdrawn(entry):
    """True once a ledger entry's card is, or may be, off the board: the manager was told
    to take it off (its ask held on agents), the sweep sent its withdrawal
    (mark_withdraw_sent), or a read confirmed it closed (close_gone). Gone long alone is
    not enough: with no manager the sweep withdraws nothing."""
    return bool(entry.get("withdraw_told") or entry.get("withdraw_sent") or entry.get("closed_at"))


def gone_cards(limit=None):
    """{doc id: ask key} for the cards the sweep reads and withdraws: posted, gone long
    and not yet read closed (close_gone). Least recently read first (`read_at`), so a
    card that stays answered or fails to read rotates instead of holding a slot; whole
    entries, up to `limit` docs."""
    out = {}
    entries = sorted(load_carded().items(), key=lambda kv: kv[1].get("read_at") or "")
    for key, entry in entries:
        # A withdrawal sent is read again until a read confirms it: it may not have landed.
        if gone_long(entry) and not entry.get("withdraw_told") and not entry.get("closed_at"):
            if limit is not None and out and len(out) + len(entry.get("cards") or []) > limit:
                break
            out.update((doc, key) for doc in entry.get("cards") or [])
    return out


def carded_docs():
    """The doc ids of every card the poster wrote that the ledger still lists. A
    hand-made card is not among them."""
    return {doc for entry in load_carded().values() for doc in entry.get("cards") or []}


def close_gone(read, closed):
    """The sweep read these gone cards (`read`), and found `closed` withdrawn, done or
    not on the board. Every entry read gets `read_at`; one whose cards all read closed
    is stripped to its key (PRUNE_AFTER says why it stays) and leaves gone_cards. One
    read for GIVE_UP since its first read without closing (left answered, or its reads
    keep failing) is given up the same way, its card left as it is. From the first
    read, not gone_at: a card the read cap has not reached yet is not given up unread."""
    carded, read, closed = load_carded(), set(read), set(closed)
    for key, entry in carded.items():
        if entry.get("closed_at") or not gone_long(entry):
            continue
        cards = set(entry.get("cards") or [])
        if cards & read:
            entry["read_at"] = iso(NOW)
            entry.setdefault("first_read_at", iso(NOW))
        first = when(entry.get("first_read_at"))
        if (cards & read and closed.issuperset(cards)) or first and (NOW - first).total_seconds() >= GIVE_UP:
            carded[key] = {"posted": True, "closed_at": iso(NOW)}
    for key, entry in list(carded.items()):
        at = when(entry.get("closed_at"))
        if at and (NOW - at).total_seconds() >= PRUNE_AFTER:
            del carded[key]
    save_carded(carded)


def mark_withdraw_sent(doc_ids):
    """The sweep sent these cards' withdrawals (pinned; they may not land): from now on
    an ask open again is carded again rather than its latch just cleared."""
    carded, sent = load_carded(), set(doc_ids)
    for entry in carded.values():
        if sent & set(entry.get("cards") or []):
            entry.setdefault("withdraw_sent", iso(NOW))
    save_carded(carded)


def mark_posted(keys):
    carded = load_carded()
    for key in keys:
        if key in carded:
            carded[key]["posted"] = True
    save_carded(carded)


def unposted():
    """Asks the ledger holds that are not on the board yet: (key, entry)."""
    return [(k, v) for k, v in load_carded().items() if not v.get("posted")]


def rollcall():
    out = subprocess.run([sys.executable, os.path.join(HERE, "rollcall.py"), "--json"],
                         capture_output=True, text=True, timeout=120).stdout
    data = json.loads(out)
    span = data.get("bufferMin")
    os.makedirs(STATE_DIR, exist_ok=True)
    # The manager and the Board poster both run roll calls: one at a time on the overrides.
    lock = open(OVERRIDES + ".lock", "w")
    fcntl.flock(lock, fcntl.LOCK_EX)
    saved, states, notes = load_overrides(), flag_pairs("--state"), flag_pairs("--note")
    bad = [s for s in states.values() if s and s not in STATES]
    if bad:
        sys.exit(f"unknown state {bad[0]}: use one of {', '.join(STATES)}")
    kept, sessions, watcher, renamed_lines = {}, [], None, []
    picked = pick(data["sessions"])
    for ref, r in picked.items():
        auto = auto_state(r, span)
        o = saved.get(ref, {})
        if o.get("auto") != auto:
            o = {}
        if ref in states:
            o["state"] = states[ref]
        if ref in notes:
            o["note"] = notes[ref]
        o = {k: v for k, v in o.items() if v and k != "auto"}
        if o:
            kept[ref] = {**o, "auto": auto}
        state = o.get("state", auto)
        last = r.get("lastEventMin")
        item = item_of(r)
        renamed = name_workspace(r, item)
        if renamed:
            renamed_lines.append(f'renamed {ref} to "{renamed}" (its branch\'s MR names {item})')
            r["title"] = renamed
        row = {
            "ref": ref, "title": r.get("title") or r.get("name") or "", "item": item,
            "state": state,
            "last_event": iso(NOW - datetime.timedelta(minutes=last)) if last is not None else None,
            "model": r.get("model") or "", "effort": r.get("effort") or "", "own": own_session(ref, r),
            "note": o.get("note", "opened by you, not managed" if own_session(ref, r)
                          else default_note(r, state)),
        }
        # The MR Watcher has its own panel on the page, so it is not a session row.
        if (r.get("title") or "").strip() == MR_WATCHER:
            watcher = watcher or row
        else:
            sessions.append(row)
    for ref in set(states) | set(notes):
        if not any(s["ref"] == ref for s in sessions) and not (watcher and watcher["ref"] == ref):
            print(f"warning: {ref} is not in this roll call, its --state/--note was dropped")
    # The user's own sessions show as rows but are not the manager's to count.
    managed = [x for x in sessions if not x["own"]]
    counts = {s: sum(1 for x in managed if x["state"] == s) for s in STATES}
    stuck = counts["stalled"] + counts["hung"] + counts["dead"]
    line = (f"{len(managed)} sessions: {counts['working'] + counts['agents']} working, "
            f"{counts['waiting']} waiting on you, {stuck} stuck.")
    mrs, mrs_at, mrs_sweep_at = mr_list()
    doc = {"at": iso(NOW), "line": line, "counts": counts, "failed": data.get("failed", []),
           "buffer_min": span, "sessions": sessions, "manager": manager_status(),
           "mr_watcher": watcher, "mrs": mrs, "mrs_at": mrs_at, "mrs_sweep_at": mrs_sweep_at,
           # The page links the dashboard (scripts/metrics.py) only while monitoring is on.
           "metrics_url": DASHBOARD if config()["monitoring"].get("enabled") else None}
    write_atomic(OVERRIDES, kept)
    fcntl.flock(lock, fcntl.LOCK_UN)
    lock.close()
    # One file per roll call, so a later run never rewrites a file still being posted.
    doc_id = NOW.strftime("%Y%m%dT%H%M%SZ")
    path = os.path.join(STATE_DIR, f"rollcall-{doc_id}.json")
    write_atomic(path, doc)
    for old in glob.glob(os.path.join(STATE_DIR, "rollcall-*.json")):
        if NOW.timestamp() - os.path.getmtime(old) > 3600:
            os.remove(old)
    if doc["failed"]:
        print("SOURCE FAILED: " + ", ".join(doc["failed"]) + " (the page shows the roll call as incomplete)")
    print(f"doc_id {doc_id}")
    print(f"file_path {path}")
    print(line)
    for renamed in renamed_lines:
        print(renamed)
    # Cards are the Board poster's job (scripts/poster.py), so nothing here writes them.
    late = unposted()
    if late:
        print(f"ASKS NOT ON THE BOARD YET: {len(late)} ({', '.join(v.get('ref', '?') for _, v in late)}). "
              "The Board poster writes them within a minute; if this persists, run poster.py ensure.")
    ctx = doc["manager"].get("ctx_pct")
    if ctx is not None and ctx >= context_warn():
        print(f"MANAGER CONTEXT {ctx}%: self-compact now (self_cmd.sh compact)")


def context_warn():
    """The context % at which the roll call tells the manager to compact at a quiet moment.
    A manager on the small context (autocompact under 60%) hears it 3 points before
    autocompact. One on the old 60% hears it at 70%, where the setting must be missing
    (a manager near a full context misses board presses)."""
    try:
        level = int(os.environ.get("CLAUDE_AUTOCOMPACT_PCT_OVERRIDE") or 60)
    except ValueError:
        level = 60
    return level - 3 if level < 60 else 70


def new_id(ref):
    num = ref.split(":", 1)[-1]
    print(json.dumps({"id": f"{num}-{NOW.strftime('%m%d-%H%M%S')}", "opened_at": iso(NOW)}))


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "rollcall":
        rollcall()
    elif cmd == "id" and len(sys.argv) == 3:
        new_id(sys.argv[2])
    elif cmd == "chatsync":
        chatsync()
    elif cmd == "daily" and len(sys.argv) > 2 and sys.argv[2] in ("snapshot", "report"):
        (daily_snapshot if sys.argv[2] == "snapshot" else daily_report)(sys.argv[3:])
    elif cmd == "status" and len(sys.argv) <= 3:
        print(json.dumps(manager_status(sys.argv[2] if len(sys.argv) == 3 else None), indent=1))
    else:
        sys.exit(__doc__)
