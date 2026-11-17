#!/usr/bin/env python3
"""Stream the session events the manager acts on, one line each.

Wraps `cmux events` and prints one line per event:
  waiting <workspace ref> <title> | <notification text>
  ended   <workspace ref> <title>
  closed  <workspace ref> <title>
  question <workspace ref> <title> | <question text>
"question" is an open session ask still not on the board three minutes on, checked
every minute once a board URL is saved: the Board poster is down or stuck, so run
`poster.py ensure`.
"waiting" is cmux's own notification ring (a session finished its turn, asked
a question or needs a permission), with the text cmux shows for it. A
notification that was already cleared or replaced by the time it is read is
skipped, so a re-armed watch does not replay answered gates. "ended" skips
the short headless runs that hooks start. The manager's own workspace is
skipped. The cursor file lets a re-armed watch resume without a gap;
`--fresh` drops it so a new manager run starts from now. `--tick SECONDS`
(default 300, 0 turns it off) also prints "tick <HH:MMZ>" on that interval, so
one Monitor wakes the manager to refresh the board even when no event comes. If the event stream
stops, the script prints "watch died" and exits non-zero.
Each tick first runs stalls.py and passes its lines on, just before the tick line:
  stall fixed <ref> <title> | carry-on|recheck
  stall dropped-enter|plain-ask|popup|hung|dead <ref> <title> | <detail>
  stall nudged-twice <ref> <title>
stalls.py says what each means. A check that fails or hangs skips that tick's pass and
prints "stall check failed: <error>" once per new error; the watch carries on.
`--wake` swaps the quiet ticks for the Board poster's sweep: it
passes on each new line of wake.log (sweep.py's docstring lists them), runs the stall
pass every 5 minutes on its own, and runs `poster.py ensure --check-sweep` with it,
printing "poster <what it said>" once when that is not a plain RUNNING. `--tick` is
ignored with `--wake`. With `--fresh` the wake log starts at this session's "# session"
line, so lines the sweep wrote while the manager was starting are not lost and none
from an earlier session come back. While it runs it touches WAKE_WATCH, which tells the
sweep someone reads the log.
`--help` prints this text.
"""
import datetime
import json
import os
import signal
import subprocess
import sys
import threading
import time

from cmuxlib import ENV, SELF, ask_text, is_hook_run, notifications, workspaces
from rollcall import session_in
from board import WAKE_LOG, WAKE_WATCH, board_url, live_key, load_carded, open_asks, pick, scrub, withdrawn

HERE = os.path.dirname(os.path.abspath(__file__))

# MANAGER_EVENTS_CURSOR points a test run at its own cursor, so it never moves the
# manager's cursor past events the manager has not read.
CURSOR = os.path.expanduser(os.environ.get("MANAGER_EVENTS_CURSOR") or "~/.cache/cmux/manager-events.seq")
EVENTS = ["notification.created", "agent.hook.SessionEnd", "workspace.closed"]
WAKE_CURSOR = os.path.expanduser(os.environ.get("MANAGER_WAKE_CURSOR") or "~/.cache/cmux/manager-wake.pos")
STALLS = os.path.join(HERE, "stalls.py")
POSTER = os.path.join(HERE, "poster.py")
STALL_TIMEOUT = 60  # a pass takes about a second; past this it is stuck
titles = {}


def refresh_titles():
    titles.update(workspaces() or {})


def notification_text(notification_id):
    """Text of one notification, "" if cmux could not be read, None if it is gone."""
    rows = notifications()
    if rows is None or not notification_id:
        return ""
    for row in rows:
        if row["id"].lower() == notification_id.lower():
            return ask_text(row)
    return None


OUT = threading.Lock()


def say(line):
    with OUT:
        print(line, flush=True)


def stall_pass(last_err):
    """Run stalls.py once in its own process and pass its lines on. Returns the error
    this pass hit (None when clean), so the same failure is said only once."""
    try:
        res = subprocess.run([sys.executable, STALLS], capture_output=True, text=True,
                             timeout=STALL_TIMEOUT, stdin=subprocess.DEVNULL)
        for line in res.stdout.splitlines():
            if line.startswith("stall "):
                say(line)
        if res.returncode:
            raise RuntimeError(f"rc={res.returncode} " + (res.stderr.strip().splitlines() or [""])[-1][:200])
        return None
    except Exception as err:  # fail open: a broken stall check must not end the watch
        if repr(err) != last_err:
            say(f"stall check failed: {err!r}")
        return repr(err)


def ticker(seconds):
    stall_err = None
    while True:
        threading.Event().wait(seconds)
        # Stall lines first, so they reach the manager with the tick they belong to.
        stall_err = stall_pass(stall_err)
        # The checklist rides on every tick, so no step drops out after a compact.
        if board_url():
            todo = ("poster.py ensure, decisions answered, chat unanswered, control requested + acting,"
                    " alerts tick if set up (the Board poster writes cards, roll calls and chatsync;"
                    " never run chatsync yourself)")
        else:
            todo = "rollcall.py, screens of no-hook sessions that are busy or waiting, alerts tick if set up"
        say("tick " + datetime.datetime.now(datetime.timezone.utc).strftime("%H:%MZ") + " | " + todo)


def wake_start():
    """Where a fresh watch starts reading wake.log: at the sweep's "# session <id>" line
    for this session (lines written while it was starting), else at the end."""
    session, pos, start = session_in([SELF]), 0, None
    try:
        with open(WAKE_LOG, "rb") as f:
            for line in f:
                if session and line.split(b" ", 1)[-1].strip() == f"# session {session}".encode():
                    start = pos
                pos += len(line)
    except OSError:
        return 0
    return pos if start is None else start


def wake_lines():
    """Pass on each new line of wake.log, without its timestamp. The cursor is a byte
    offset, so a re-armed watch resumes where the last one stopped."""
    touched = 0
    while True:
        if time.time() - touched >= 60:
            open(WAKE_WATCH, "a").close()
            os.utime(WAKE_WATCH)
            touched = time.time()
        try:
            pos = int(open(WAKE_CURSOR).read().strip() or 0)
        except (OSError, ValueError):
            pos = 0
        try:
            if os.path.getsize(WAKE_LOG) < pos:
                pos = 0  # the log was cut back
            with open(WAKE_LOG, "rb") as f:
                f.seek(pos)
                chunk = f.read()
        except OSError:
            chunk = b""
        done = chunk.rfind(b"\n") + 1  # whole lines only
        for line in chunk[:done].decode("utf-8", "replace").splitlines():
            text = line.split(" ", 1)[-1]
            if line.strip() and not text.startswith("# "):
                say(text)
        if done:
            os.makedirs(os.path.dirname(WAKE_CURSOR), exist_ok=True)
            with open(WAKE_CURSOR, "w") as f:
                f.write(str(pos + done))
        threading.Event().wait(3)


def housekeeping(seconds):
    """With --wake: the stall pass and a check that the Board poster sweeps, every
    SECONDS. Each poster problem is said once, until it clears."""
    stall_err, told = None, None
    while True:
        threading.Event().wait(seconds)
        stall_err = stall_pass(stall_err)
        try:
            out = subprocess.run([sys.executable, POSTER, "ensure", "--check-sweep"], capture_output=True,
                                 text=True, timeout=120, stdin=subprocess.DEVNULL).stdout.strip()
        except Exception as err:
            out = f"FAILED ensure: {err!r}"
        fine = out.startswith("RUNNING ") and "no-sweep" not in out
        if not fine and out != told:
            say(f"poster {out}")
        told = None if fine else out


def questions(seconds):
    """Backstop for the Board poster: print "question <ref> <title> | <text>" once for an
    open session ask that has not reached the board three minutes after it was first
    seen. The poster normally writes it within a minute, so this line means the poster
    is down or stuck: run `poster.py ensure`, then the roll call."""
    told, seen, last_err = set(), {}, None
    while True:
        threading.Event().wait(seconds)
        try:
            out = subprocess.run([sys.executable, os.path.join(HERE, "rollcall.py"), "--json"],
                                 capture_output=True, text=True, timeout=120,
                                 stdin=subprocess.DEVNULL).stdout
            carded = load_carded()
            now = time.time()
            for ref, r, ask in open_asks(pick(json.loads(out)["sessions"])):
                entry = carded.get(live_key(carded, ask[1])) or {}
                # A withdrawn card is not on the board: the poster cards the ask again.
                if entry.get("posted") and not withdrawn(entry) or ask[1] in told:
                    continue
                if now - seen.setdefault(ask[1], now) < 180:
                    continue
                told.add(ask[1])
                if ask[0] == "text":
                    text = "asked in plain text: " + ask[2][-200:]
                elif ask[0] == "permission":
                    text = scrub("permission: " + " / ".join([ask[2]["header"], *ask[2]["what"]]), 200)
                else:
                    qs = ask[2].get("questions") or [{}]
                    text = ((qs[0].get("question") if isinstance(qs[0], dict) else "") or "")[:200]
                say(f"question {ref} {r.get('title') or ''} | {text}")
            last_err = None
        except Exception as err:  # a failed pass must not end the watch
            # Say each new failure once: every printed line wakes the manager.
            if repr(err) != last_err:
                say(f"question check failed: {err!r}")
            last_err = repr(err)


def main():
    if "-h" in sys.argv or "--help" in sys.argv:
        print(__doc__)
        return
    if not SELF:
        print("watch died: CMUX_WORKSPACE_ID is unset, run the manager inside cmux",
              flush=True)
        sys.exit(2)
    os.makedirs(os.path.dirname(CURSOR), exist_ok=True)
    wake = "--wake" in sys.argv
    if "--fresh" in sys.argv and os.path.exists(CURSOR):
        os.remove(CURSOR)
    if wake and "--fresh" in sys.argv:
        os.makedirs(os.path.dirname(WAKE_CURSOR), exist_ok=True)
        with open(WAKE_CURSOR, "w") as f:
            f.write(str(wake_start()))
    refresh_titles()
    tick = 300
    if "--tick" in sys.argv:
        try:
            tick = int(sys.argv[sys.argv.index("--tick") + 1])
        except (IndexError, ValueError):
            print("watch died: --tick takes a number of seconds", flush=True)
            sys.exit(2)
    if wake:
        threading.Thread(target=wake_lines, daemon=True).start()
        threading.Thread(target=housekeeping, args=(300,), daemon=True).start()
    elif tick > 0:
        threading.Thread(target=ticker, args=(tick,), daemon=True).start()
    if board_url():  # with no board there is no poster to back up
        threading.Thread(target=questions, args=(60,), daemon=True).start()
    cmd = ["cmux", "events", "--reconnect", "--cursor-file", CURSOR,
           "--no-heartbeat", "--no-ack"]
    for name in EVENTS:
        cmd += ["--name", name]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, text=True,
                            env=ENV, stdin=subprocess.DEVNULL)

    # Monitor kills this script at its timeout; take the child down with it so
    # an orphan never moves the shared cursor past events nobody read.
    def stop(signum, _frame):
        proc.terminate()
        sys.exit(128 + signum)

    for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(sig, stop)

    seen = set()
    try:
        for line in proc.stdout:
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            payload = ev.get("payload") or {}
            ws = ev.get("workspace_id") or payload.get("workspace_id")
            if not ws or ws == SELF:
                continue
            name = ev.get("name")
            if name == "agent.hook.SessionEnd":
                if is_hook_run(payload):
                    continue
                kind, key = "ended", ("ended", ws, payload.get("_ppid"))
            elif name == "workspace.closed":
                kind, key = "closed", ("closed", ws)
            else:
                kind, key = "waiting", ("waiting", payload.get("notification_id") or ev.get("id"))
            if key in seen:
                continue
            seen.add(key)
            text = ""
            if kind == "waiting":
                text = notification_text(payload.get("notification_id", ""))
                if text is None:
                    continue
            if kind != "closed":
                refresh_titles()
            ref, title = titles.get(ws, ("workspace:?", ws))
            say(f"{kind} {ref} {title}" + (f" | {text}" if text else ""))
    finally:
        proc.terminate()
    rc = proc.wait()
    print(f"watch died: cmux events exited rc={rc}, re-arm the watch", flush=True)
    sys.exit(1)


if __name__ == "__main__":
    main()
