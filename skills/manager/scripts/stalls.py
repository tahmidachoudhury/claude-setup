#!/usr/bin/env python3
"""Find managed sessions that stalled, send the two nudges the manager may send alone, and
print one line per finding. watch.py runs it on every tick, so each line wakes the manager.

  stalls.py              one pass: nudge, report, and remember what was said
  stalls.py --dry-run    one pass that sends nothing and saves nothing

Only sessions the manager manages (SKILL.md, Roll call): never the Manager workspace, a
session you opened yourself (board.own_session), a background session, or a workspace
renamed "Handoff - ..." (the manager relaunches those). Per session, first match wins:

  dropped Enter  the prompt box holds text type_answer.sh sent in the last hour (its sha1
                 in typed.log) and the transcript tail does not show it arriving. Report
                 only, once per send: the manager checks and presses Enter itself, since
                 a grey suggestion or recalled text can read the same (21 Oct 2026 review).
                 "stall dropped-enter <ref> <title> | <prompt text>"
  popup          an AskUserQuestion open 40 minutes or more (idle compaction comes at
                 about 54): "stall popup <ref> <title> | waiting Nm", once per popup
  agents         background agents it launched have not reported back
                 (board.agents_out): no finding below, so no hung line and no nudge,
                 unless its last reply asks you a question (plain ask).
  hung           busy, no activity for 30 minutes, and the screen shows no known long
                 step (an apply, restore, Monitor, backup or pipeline wait) and nothing
                 running in the background (a shell, a Monitor, an agent):
                 "stall hung <ref> <title> | <last screen line>", once. board.auto_state
                 shows a busy row as hung by this same test (busy_state).
  plain ask      idle with a claim, and its last turn ended 5 minutes ago on plain text
                 that asks a question ("Shall I apply to prod now?"): it waits on you,
                 so no nudge. "stall plain-ask <ref> <title> | <question>", once per ask
  waiting        idle with a claim for 5 minutes, its last reply says it waits on someone
                 or something (an approval, a reply, a sibling MR), and the screen shows
                 nothing running in the background to wake it. One `cmux agent message`
                 telling it to recheck the blocker, carry on if it moved, else arm a
                 background watch and end with "No ask." (most
                 stalls were this): "stall fixed <ref> <title> | recheck"
  stopped        idle with a claim, not waiting as above, nothing running in the
                 background, and either its last turn ended on plain text (no popup, no
                 "No ask." line, you not at its terminal) 5 minutes ago, or nothing for
                 45 minutes. Not after you interrupted it. One carry-on `cmux agent
                 message`: "stall fixed <ref> <title> | carry-on".
  dead           no Claude left in a workspace it managed, or a claim whose pid is gone:
                 "stall dead <ref> <title> | <reason>", once

Recheck and carry-on share one clock per session: one nudge in 2 hours at most. A
session that needs another inside those 2 hours, with no progress since the last (no
popup asked, no input from you), gets "stall nudged-twice <ref> <title>" once and no
more nudges until it makes progress. A nudge is saved as sent before it goes, and a
failed save sends nothing, so a broken state file can never repeat one. The script
presses no keys (21 Oct 2026 review).

Activity is the transcript's last real entry, or a subagent transcript's mtime if newer.
The transcript's own mtime is a poor clock: Claude Code rewrites metadata on idle
sessions (21 Oct 2026: three idle since 10:28 all showed 13:00). cmux's event buffer
covers only the last hour or so, so it is not used. Screens are read only for a recent
typed.log send that never arrived, a busy session gone quiet, and an idle one about to
get a message.
State: ~/.local/state/manager/stalls.json. Fails open: a roll call source that did not
answer skips the pass, and an error on one session skips that session.
"""
import fcntl
import glob
import hashlib
import json
import os
import re
import sys
import time

import board
import rollcall
from cmuxlib import cmux

STATE = os.path.expanduser("~/.local/state/manager/stalls.json")
# doorman.TITLE. Not imported: doorman drops the cmux ids from cmuxlib.ENV, and `cmux
# agent message` signs its messages with them.
MANAGER = "Manager"
TYPED_WINDOW = 3600   # an older typed.log send is not reported: the moment has passed
POPUP_MIN, HUNG_MIN, QUIET_MIN, GRACE_MIN = 40, 30, 45, 5
NUDGE_EVERY = 7200    # one carry-on or recheck per session in this many seconds
KEEP = 2 * 86400      # how long a line said is remembered
NUDGE = ("Manager: you stopped mid-task with nothing asked. Carry on, "
         "or ask the user with a popup if you need them.")
RECHECK = ("Manager: you are waiting on someone with nothing armed to wake you. Recheck your "
           "blocker now and carry on if it moved. If it has not, arm a background watch on it "
           "(Monitor, or a polling Bash in the background), then end with \"No ask.\".")
# Running in the background, so something will wake the session: it is not stalled.
BACKGROUND = re.compile(r"\bshells? still running\b|\bwaiting for \d+ background\b|·\s*\d+ (shells?|monitors?)\b"
                        r"|\b\d+ background (agents?|tasks?)\b|\b\d+ local agents?\b", re.I)
# A busy session quiet for 30 minutes is fine while one of these is on screen.
LONG_STEP = re.compile(r"\bapply(ing)?\b|\brestor(e|ing)\b|\bMonitor\b|\bbackup\b|\bpipeline\b|\bAgent\(", re.I)
# A last reply that waits on someone or something outside the session.
WAITING = re.compile(
    r"\b(wait(s|ing)?|blocked|held up|parked)\b[^.\n]{0,60}?\b(on|for|until|by)\b"
    r"|\bpending (\w+'s |a |the )?(approval|review|reply|answer|merge|sign-?off)\b"
    r"|\bonce\b[^.\n]{0,80}\b(approves?|merges?|is merged|repl(y|ies)|answers?|lands|signs? off)\b", re.I)
COMMAND_NAME = re.compile(r"<command-name>(/?[\w:.-]+)</command-name>")
COMMAND_ARGS = re.compile(r"<command-args>(.*?)</command-args>", re.S)


def read_screen(ref, lines):
    return cmux("read-screen", "--workspace", ref, "--lines", str(lines), timeout=5)


def send_message(ref, text):
    return cmux("agent", "message", ref, "--", text, timeout=10) is not None


def sha1(text):
    return hashlib.sha1(text.strip().encode()).hexdigest()


def load():
    try:
        with open(STATE) as f:
            state = json.load(f)
    except (OSError, ValueError):
        state = {}
    state = state if isinstance(state, dict) else {}
    for key in ("seen", "told", "nudge"):
        if not isinstance(state.get(key), dict):
            state[key] = {}
    # A hand-edited or half-old file must not break every pass after it.
    for key, kind in (("seen", dict), ("nudge", dict), ("told", (int, float))):
        state[key] = {k: v for k, v in state[key].items() if isinstance(v, kind)}
    return state


def tell(state, key, now):
    """True the first time a finding is seen, so each is said once."""
    if key in state["told"]:
        return False
    state["told"][key] = now
    return True


# ---------- the screen ----------
def prompt_box(lines):
    """(top rule, ❯ line, bottom rule) indexes of Claude's prompt box, or None."""
    at = max((i for i, line in enumerate(lines) if line.lstrip().startswith("❯")), default=None)
    if not at or not lines[at - 1].strip().startswith("─"):
        return None
    end = next((j for j in range(at + 1, len(lines)) if lines[j].strip().startswith("─")), None)
    return None if end is None else (at - 1, at, end)


def prompt_texts(screen):
    """Every way the prompt box can read once unwrapped; empty for an empty prompt. The
    character after ❯ is a non-breaking space (SKILL.md, Talking to sessions)."""
    lines = (screen or "").split("\n")
    box = prompt_box(lines)
    if not box:
        return set()
    _, at, end = box
    parts = [lines[at].lstrip()[1:].replace("\xa0", " ").strip()] + [l.strip() for l in lines[at + 1:end]]
    if not any(parts):
        return set()
    return {t.strip() for t in ("\n".join(parts), " ".join(p for p in parts if p), "".join(parts))} - {""}


def above_box(screen):
    """The screen's lines above the prompt box, without the right-aligned hints (an
    installed update's "Restart to apply", the auto-compact count)."""
    lines = (screen or "").split("\n")
    box = prompt_box(lines)
    return [l for l in lines[:box[0] if box else len(lines)] if not l.startswith(" " * 20)]


def newest_step(screen):
    """The screen from the last ⏺ down, footer included, without the right-aligned hints."""
    lines = (screen or "").split("\n")
    start = max((i for i, l in enumerate(lines) if l.startswith("⏺")), default=0)
    return "\n".join(l for l in lines[start:] if not l.startswith(" " * 20))


def background(screen):
    """True when a shell, a Monitor or an agent runs in the background (21 Oct 2026:
    a session with one is not stalled, it will be woken)."""
    return bool(BACKGROUND.search(newest_step(screen)))


def long_step(screen):
    """True when the newest step on screen runs long by design, or something runs in the
    background."""
    return bool(LONG_STEP.search(newest_step(screen))) or background(screen)


def last_line(screen):
    return next((l.strip()[:160] for l in reversed(above_box(screen)) if l.strip()), "")


# ---------- the transcript ----------
def entries(lines):
    for line in lines:
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if isinstance(e, dict):
            yield e


def activity(path, lines):
    """(epoch of the session's last real step, whether you interrupted it). Real steps
    are user, assistant and system entries, but not the away summary Claude Code writes
    a few minutes into an idle spell; untimed metadata lines never count."""
    last, interrupted = None, False
    for line in reversed(lines):
        if '"timestamp"' not in line:
            continue
        e = next(entries([line]), {})
        kind = e.get("type")
        if kind not in ("user", "assistant") and not (kind == "system" and e.get("subtype") != "away_summary"):
            continue
        t = board.when(e.get("timestamp"))
        if not t:
            continue
        last = last or t.timestamp()
        if kind in ("user", "assistant"):
            text = board.block_text((e.get("message") or {}).get("content"), " ") if kind == "user" else ""
            interrupted = text.lstrip().startswith("[Request interrupted")
            break
    if last is None:
        last = os.path.getmtime(path)
    # A subagent works in its own transcript while the main one sits still.
    subs = glob.glob(os.path.join(board.subagents_dir(path), "*.jsonl"))
    return max([last] + [os.path.getmtime(p) for p in subs]), interrupted


def last_reply(lines):
    """The session's last reply text in its current turn, or "" when the turn has none."""
    for line in reversed(lines):
        e = next(entries([line]), {})
        content = (e.get("message") or {}).get("content")
        blocks = [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []
        if e.get("type") == "assistant":
            said = [b.get("text", "") for b in blocks if b.get("type") == "text" and b.get("text", "").strip()]
            if said:
                return said[-1]
        elif e.get("type") == "user" and not e.get("isMeta") and board.block_text(content, " ").strip() \
                and not any(b.get("type") == "tool_result" for b in blocks):
            return ""  # the input that started the turn: it has said nothing since
    return ""


def sent_texts(e):
    """How a prompt typed at the session shows in one entry: its text, a slash command
    rebuilt from its tags, a prompt queued while busy, or one passed on mid-turn."""
    if e.get("type") == "attachment":
        a = e.get("attachment") if isinstance(e.get("attachment"), dict) else {}
        return [board.block_text(a.get("prompt"))] if a.get("type") == "queued_command" else []
    if e.get("type") != "user":
        return []
    content = (e.get("message") or {}).get("content")
    out = [board.block_text(content, " ")]
    if isinstance(content, list):
        out += [m.group(1) for b in content if isinstance(b, dict) and b.get("type") == "tool_result"
                for m in board.MID_TURN.finditer(board.block_text(b.get("content")))]
    name = COMMAND_NAME.search(out[0])
    if name:
        args = COMMAND_ARGS.search(out[0])
        out.append(("/" + name.group(1).lstrip("/") + " " + (args.group(1) if args else "")).strip())
    return out


def arrivals(lines):
    """[(epoch, sha1)] of every prompt the transcript shows the session got."""
    out = []
    for e in entries(lines):
        a = e.get("attachment") if isinstance(e.get("attachment"), dict) else {}
        t = board.when(e.get("timestamp") or a.get("timestamp"))
        if t:
            out += [(t.timestamp(), sha1(s)) for s in sent_texts(e) if s and s.strip()]
    return out


def progressed(lines, since):
    """True when, after `since`, the session asked you a popup or got input from you
    (typed, or relayed by the manager): the carry-on got it moving."""
    if any(board.when(ts) and board.when(ts).timestamp() > since for ts, _ in board.read_transcript(lines)[0]):
        return True
    for e in entries(l for l in lines if '"AskUserQuestion"' in l):
        t = board.when(e.get("timestamp"))
        content = (e.get("message") or {}).get("content")
        if t and t.timestamp() > since and e.get("type") == "assistant" and isinstance(content, list) \
                and any(isinstance(b, dict) and b.get("name") == "AskUserQuestion" for b in content):
            return True
    return False


def recent_typed(now):
    """{ref: [(sent at, sha1, log line)]} for type_answer.sh's sends in the last hour."""
    try:
        with open(board.TYPED_LOG) as f:
            rows = [line.split() for line in f]
    except OSError:
        return {}
    out = {}
    for row in rows:
        at = board.when(row[0]) if len(row) == 3 else None
        if at and now - at.timestamp() <= TYPED_WINDOW:
            out.setdefault(row[1], []).append((at.timestamp(), row[2], " ".join(row)))
    return out


# ---------- the checks ----------
def nudge(ref, title, r, lines, state, now, act, kind):
    """One carry-on or recheck message, on the session's one nudge clock."""
    prev = state["nudge"].get(ref)
    c = prev if prev and prev.get("session") == r.get("session") else {}
    last, held = (c.get(k) if isinstance(c.get(k), (int, float)) else None for k in ("last", "held"))
    if held and not progressed(lines, held):
        return []
    if last and now - last < NUDGE_EVERY:
        if progressed(lines, last):
            state["nudge"][ref] = {"session": r.get("session"), "last": last, "held": None}
            return []
        state["nudge"][ref] = {"session": r.get("session"), "last": last, "held": now}
        return [f"stall nudged-twice {ref} {title}"]
    state["nudge"][ref] = {"session": r.get("session"), "last": now, "held": None}
    if act:
        try:  # fail closed: on record before it goes, so a failed save never repeats a send
            board.write_atomic(STATE, state)
            sent = send_message(ref, NUDGE if kind == "carry-on" else RECHECK)
        except OSError as err:
            sent = False
            print(f"state not saved: {err!r}", file=sys.stderr)
        if not sent:
            print(f"{kind} to {ref} not sent, retrying next tick", file=sys.stderr)
            if prev is None:
                state["nudge"].pop(ref, None)
            else:
                state["nudge"][ref] = prev
            return []
    return [f"stall fixed {ref} {title} | {kind}"]


question_in = board.question_in  # the plain-ask test, shared with the board's cards


def hung_screen(ref, quiet):
    """The screen of a busy session that counts as hung: quiet HUNG_MIN minutes and nothing
    long or in the background on it. None when it does not, or cannot be read."""
    if quiet < HUNG_MIN or not str(ref).startswith("workspace:"):
        return None
    screen = read_screen(ref, 30)
    return None if screen is None or long_step(screen) else screen


def session_state(r, now=None):
    """(minutes since the row's session last did something, the background agents still
    out, its open ask: a popup, or a turn-ending reply) from one read of its transcript;
    (None, [], None) without one."""
    path = board.transcript_path(r.get("session"))
    if not path:
        return None, [], None
    now = time.time() if now is None else now
    lines = board.transcript_tail(path)
    ask, agents = board.read_session(r.get("session"), True, lines, path, now)
    return (now - activity(path, lines)[0]) / 60, agents, ask


def busy_state(r, now=None, look=True):
    """"agents" (background agents still out, no popup: their descriptions go in
    r["agents"]), "hung", "working" or "waiting" (a popup is open) for a busy roll call
    row, judged as the stall check judges it, so board.auto_state keeps no rule of its
    own. Without `look` no screen is read (your own sessions), so it never says "hung"."""
    quiet, agents, ask = session_state(r, now)
    if board.waits_on_agents(ask, agents):
        r["agents"] = agents
        return "agents"
    if quiet is None or quiet < HUNG_MIN:
        return "working"
    if ask and ask[0] == "question":
        return "waiting"
    return "hung" if look and hung_screen(r.get("ref"), quiet) else "working"


def check_session(ref, title, r, typed, state, now, act):
    status, sid = r.get("status"), r.get("session")
    path = board.transcript_path(sid)
    lines = board.transcript_tail(path) if path else []
    # Dropped Enter: reported, never pressed. This script sends no keys at all.
    got = arrivals(lines) if typed else []
    pending = [t for t in typed if f"enter {t[2]}" not in state["told"]
               and not any(h == t[1] and at >= t[0] - 120 for at, h in got)]
    if pending and status != "waiting":
        texts = prompt_texts(read_screen(ref, 12))
        shown = {sha1(t): t for t in texts}
        hit = next((t for t in sorted(pending, reverse=True) if t[1] in shown), None)
        if hit and tell(state, f"enter {hit[2]}", now):
            return [f"stall dropped-enter {ref} {title} | {' '.join(shown[hit[1]].split())[:160]}"]
    if not path:
        return []  # no transcript yet: nothing to time
    last, interrupted = activity(path, lines)
    quiet = (now - last) / 60
    if status == "busy" and quiet < HUNG_MIN:
        return []
    ask, agents = board.read_session(sid, bool(r.get("claim")), lines, path, now)
    if ask and ask[0] == "question":
        opened = board.when(ask[3])
        waited = int((now - opened.timestamp()) // 60) if opened else 0
        if waited >= POPUP_MIN and tell(state, f"popup {ask[1]}", now):
            return [f"stall popup {ref} {title} | waiting {waited}m"]
        return []
    # Background agents it launched will wake it when they report: not hung, stopped or
    # waiting (board.agents_out drops one whose own transcript went still). A reply that
    # asks you something still waits on you.
    if board.waits_on_agents(ask, agents):
        return []
    if status == "busy":
        screen = hung_screen(ref, quiet)
        if screen is None or not tell(state, f"hung {ref} {int(last)}", now):
            return []
        return [f"stall hung {ref} {title} | {last_line(screen)}"]
    if status != "idle" or not r.get("claim") or interrupted or quiet < GRACE_MIN:
        return []
    reply = last_reply(lines)
    # A plain-text question waits on you: card it, never tell it to carry on.
    question = question_in(reply) if ask else None
    if question:
        return [f"stall plain-ask {ref} {title} | {question}"] if tell(state, f"plain-ask {ask[1]}", now) else []
    # A session started without the cmux wrapper never gets `cmux agent message`.
    if not r.get("hooks"):
        return []
    waiting = bool(WAITING.search(reply))
    if not waiting and not ask and quiet < QUIET_MIN:
        return []
    screen = read_screen(ref, 30)
    if screen is None or background(screen):
        return []
    return nudge(ref, title, r, lines, state, now, act, "recheck" if waiting else "carry-on")


def dead(gone, live, state, now):
    """Workspaces it managed that lost their Claude, and claims whose pid is gone. A claim
    is tied to its workspace by the session last seen there, or by the item the title
    names; one in a workspace since closed is left alone (the watch says "closed")."""
    why = {}
    for ref, title in gone.items():
        seen = state["seen"].get(ref)
        if seen or not board.own_session(ref, {"model": "default"}):  # seen, or in managed.json
            why[ref] = [title, (seen or {}).get("session"), ["no claude in the workspace"]]
    for c in rollcall.claim_files():
        sid, pid = c.get("session_id"), str(c.get("pid") or "")
        if not sid or not pid.isdigit() or sid in live or rollcall.pid_is_claude(int(pid)):
            continue
        ref = next((ref for ref, s in state["seen"].items() if s.get("session") == sid and ref in gone), None) \
            or next((ref for ref, t in gone.items() if board.item_of({"title": t}) == c.get("ref")), None)
        if ref:
            why.setdefault(ref, [gone[ref], sid, []])[2].append(f"claim {c.get('ref')}: pid {pid} gone")
    return [f"stall dead {ref} {title} | {'; '.join(reasons)}"
            for ref, (title, sid, reasons) in why.items() if tell(state, f"dead {ref} {sid or ''}", now)]


def check(rows, act=True, now=None):
    """The stall lines for one pass over roll call rows. With `act`, fixes are sent and
    the state saved; without, nothing leaves this process."""
    now = time.time() if now is None else now
    state, typed = load(), recent_typed(now)
    picked = board.pick(rows)
    live = {r.get("session") for r in rows if r.get("session")}
    out, gone = [], {}
    for ref, r in picked.items():
        title = (r.get("title") or "").strip()
        if not ref.startswith("workspace:") or title == MANAGER or title.startswith("Handoff"):
            continue
        if r.get("status") == "no claude":
            gone[ref] = title
            continue
        if board.own_session(ref, r):
            continue
        state["seen"][ref] = {"session": r.get("session"), "title": title}
        try:
            found = check_session(ref, title, r, typed.get(ref, []), state, now, act)
        except Exception as err:  # one bad session must not stop the others
            print(f"stall check {ref} failed: {err!r}", file=sys.stderr)
            continue
        out += found
    try:
        out += dead(gone, live, state, now)
    except Exception as err:
        print(f"stall dead check failed: {err!r}", file=sys.stderr)
    for key in ("seen", "nudge"):
        state[key] = {ref: v for ref, v in state[key].items() if ref in picked}
    state["told"] = {k: t for k, t in state["told"].items() if now - t < KEEP}
    if act:
        try:  # nudges are on record already; a lost save only repeats a report line
            board.write_atomic(STATE, state)
        except OSError as err:
            print(f"state not saved: {err!r}", file=sys.stderr)
    return out


def main(argv):
    if "-h" in argv or "--help" in argv:
        print(__doc__)
        return 0
    act = "--dry-run" not in argv
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    with open(STATE + ".lock", "w") as lock:
        if act:
            try:  # two watches overlap for a moment on a re-arm: one pass at a time
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return 0
        data = rollcall.collect(events=False)
        down = {"claude agents --json", "ps", "cmux workspace list"} & set(data["failed"])
        if down:  # rows are incomplete, so a session could look dead or unmanaged
            print("stall check skipped: no answer from " + ", ".join(sorted(down)), file=sys.stderr)
            return 0
        for line in check(data["sessions"], act=act):
            print(line, flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
