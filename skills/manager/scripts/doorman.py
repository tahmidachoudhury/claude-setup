#!/usr/bin/env python3
"""The board doorman's local half: is a manager running, and start one.

The doorman is a background Haiku session (references/doorman.md) that watches the
Manager Board only while no manager runs, so the board's Start button has a session to
wake. This script does the local work and spends no tokens:

  doorman.py state         "up" when a Claude session runs in a workspace titled Manager
                           (or is named Manager), "down" when none does, "unknown" when
                           cmux, `claude agents` or ps did not answer
  doorman.py wait-change STATE
                           check every 15 s and exit, printing the new state, once it
                           differs from STATE, the state the doorman last acted on (it
                           runs this in the background, so it wakes only on a change)
  doorman.py fresh ISO     "fresh" when ISO is under 20 minutes old, else "stale"
  doorman.py launch [--model ID --effort LEVEL] [--dry-run]
                           open a Manager workspace running the manager (its first prompt
                           is `doorman.py prompt`), unless one is up. Prints LAUNCHED <ref>,
                           ALREADY UP, ALREADY STARTING or FAILED <why>. --model and
                           --effort come from a Start or Restart press (the page puts the
                           Manager panel's pick in it) and are saved as the pick.
                           self_cmd.sh restart runs this once the old manager has exited.
                           The new workspace's ref goes in manager-workspace.
                           --dry-run prints the command only and saves nothing.
  doorman.py flags         the manager's flags: `--permission-mode <mode>` from config.json's
                           launch.permission_mode (left out when MANAGER_CLAUDE_FLAGS sets a
                           mode), then the model and effort from the board's Manager panel
                           (mirrored to manager-model.json by the sweep): `--model <id>
                           [--effort <level>]`. Without a saved choice, `--model
                           claude-opus-5-5` and your settings' effort.
  doorman.py env           the manager's telemetry env as shell words (NAME=value, empty
                           while config.json's monitoring is off), for the shell function,
                           which exports them for its claude
  doorman.py prompt        the manager's first prompt (the board link, then /manager), for
                           a shell function or alias that starts the manager
  doorman.py ensure        start the doorman unless one runs. Prints STARTED, RUNNING <id>
                           or FAILED <why>.
  doorman.py connectors    the sessions that need /mcp after a /login account switch, one
                           line each: `<workspace ref> | <title> | <session id>`, ref
                           "background" for a background session. "none" when there are none

Launch, prompt and ensure need the board URL saved in ~/.local/state/manager/board-url
(references/board.md, Set up your own board). MANAGER_CLAUDE_FLAGS, set in the shell the
manager runs in, adds flags to the manager's launch (for example --add-dir). A
--permission-mode there wins over launch.permission_mode, but then the manager and its
sessions can differ in mode. Never start it in plan mode: there only the first board
comment wakes it.
"""
import datetime
import json
import os
import subprocess
import sys
import time

import cmuxlib
from board import board_url
from cmuxlib import run, workspaces
from rollcall import CLAUDE, agents, process_info

CONNECTOR = "mcp__claude_ai_"   # the claude.ai connectors: Gitlab.com, Microsoft 365 and the rest

TITLE = "Manager"
DOORMAN = "Board doorman"
BOARD = board_url()
NO_URL = ("FAILED no board: no URL saved in ~/.local/state/manager/board-url (references/board.md, Set up your "
          "own board), or the board is off in config.json")
# The manager's first prompt. Board comments only wake a session whose watch is armed, and
# a watch arms only when the link came in a plain user message. A fresh-start test on
# 22 Oct 2026 showed `/manager <link>` does not arm (the link ends up inside the skill's
# text), while a plain first prompt that carries the link does.
START_PROMPT = f"Manager Board: {BOARD} . Run the manager skill (/manager)."
# The manager compacts at 40% of its 1M context (about 400k): it runs all day, and most of
# its cost was re-reading a 420k context on every request (21 Oct 2026). 15% compacted too
# often.
MANAGER_COMPACT_PCT = 40
# The doorman and the Board poster too: Haiku's window holds as much (21 Oct 2026: the
# poster averaged 442k a request on the 60% it inherited from the manager).
BACKGROUND_COMPACT_PCT = 15
DEFAULT_MODEL = "claude-opus-5-5"
MANAGER_MODELS = ("claude-opus-5-5", "claude-fable-5-1")   # the board's Manager panel offers these
EFFORTS = ("low", "medium", "high", "xhigh", "max")
STATE = os.path.expanduser(os.environ.get("MANAGER_STATE_DIR") or "~/.local/state/manager")
# Your pick for the manager on the board (settings/manager), applied at the next start.
MANAGER_MODEL = os.path.join(STATE, "manager-model.json")
HERE = os.path.dirname(os.path.abspath(__file__))
PROMPT = os.path.join(HERE, "..", "references", "doorman.md")
LOCK = os.path.join(STATE, "doorman-launch.lock")
# The workspace the last launch opened. A restart closes the old workspace only when it is
# this one, so a manager started in one of your own workspaces never takes it down.
LAUNCHED = os.path.join(STATE, "manager-workspace")
# The doorman is started from the manager's terminal, so it would inherit that workspace's
# ids, and cmux would tie its new workspaces to a workspace that may be gone by then.
for var in ("CMUX_WORKSPACE_ID", "CMUX_SURFACE_ID", "CMUX_PANEL_ID", "CMUX_TAB_ID",
            "CMUX_CLAUDE_PID", "CMUX_TERMINAL_LIFECYCLE_ID"):
    cmuxlib.ENV.pop(var, None)


def state():
    ws, peers = workspaces(), agents()
    if ws is None or peers is None:
        return "unknown"
    live = [a for a in peers if a.get("kind") == "interactive" and a.get("pid")]
    if any(a.get("name") == TITLE for a in live):
        return "up"
    managers = {uuid for uuid, (_, title) in ws.items() if title == TITLE}
    if not live or not managers:
        return "down"
    procs = process_info([a["pid"] for a in live])
    if not procs:
        return "unknown"  # ps failed
    return "up" if any(info[0] in managers for info in procs.values()) else "down"


def wait_change(acted_on):
    while True:
        time.sleep(15)
        now = state()
        if now != acted_on and now != "unknown":
            print(now, flush=True)
            return


def fresh(iso):
    try:
        t = datetime.datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return "stale"
    age = datetime.datetime.now(datetime.timezone.utc) - t
    return "fresh" if datetime.timedelta(0) <= age < datetime.timedelta(minutes=20) else "stale"


def manager_model():
    """(model id, effort or None): the board's pick, or the default."""
    try:
        with open(MANAGER_MODEL) as f:
            pick = json.load(f)
    except (OSError, ValueError):
        return DEFAULT_MODEL, None
    return pick.get("model") or DEFAULT_MODEL, pick.get("effort")


def flags(model=None, effort=None):
    """The press's model and effort when the board offers them, else the saved pick."""
    model, effort = ((model, effort if effort in EFFORTS else None) if model in MANAGER_MODELS
                     else manager_model())
    return ["--model", model] + (["--effort", effort] if effort else [])


def mode_flags():
    """`--permission-mode` from config.json's launch.permission_mode, so the manager runs in
    the same mode as the sessions it launches: Claude Code holds cross-session messages
    (SendMessage, idle notices) between sessions in different modes for approval. None
    when MANAGER_CLAUDE_FLAGS sets a mode, which wins."""
    if "--permission-mode" in os.environ.get("MANAGER_CLAUDE_FLAGS", ""):
        return []
    return ["--permission-mode", cmuxlib.permission_mode()]


def save_pick(model, effort, at=None):
    """Keep the board's model and effort for the manager as the pick, when the board offers
    them: from settings/manager (the sweep) or a Start press."""
    if model not in MANAGER_MODELS:
        return
    pick = {"model": model, "effort": effort if effort in EFFORTS else None,
            "at": at or datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    try:
        with open(MANAGER_MODEL) as f:
            if {k: v for k, v in json.load(f).items() if k != "at"} == {k: pick[k] for k in ("model", "effort")}:
                return
    except (OSError, ValueError):
        pass
    os.makedirs(STATE, exist_ok=True)
    tmp = MANAGER_MODEL + ".tmp"
    with open(tmp, "w") as f:
        json.dump(pick, f)
    os.replace(tmp, MANAGER_MODEL)


def launch(dry_run=False, model=None, effort=None):
    if not BOARD:
        print(NO_URL)
        return 1
    # Through cmux's wrapper so the session gets cmux's hooks, in the launch permission mode
    # and with the model and effort you picked on the board.
    command = cmuxlib.claude_command(mode_flags() + flags(model, effort) + ["--name", TITLE, START_PROMPT],
                                     MANAGER_COMPACT_PCT, os.environ.get("MANAGER_CLAUDE_FLAGS", "").strip(), TITLE)
    if dry_run:
        print(command)
        return 0
    now = state()
    if now != "down":
        print("ALREADY UP" if now == "up" else "FAILED cmux, claude agents or ps did not answer")
        return 0 if now == "up" else 1
    # One launch at a time, even if two Start presses or two doormen race.
    try:
        if time.time() - os.path.getmtime(LOCK) < 120:
            print("ALREADY STARTING")
            return 0
    except OSError:
        pass
    os.makedirs(os.path.dirname(LOCK), exist_ok=True)
    open(LOCK, "w").close()
    try:
        ref = cmuxlib.new_workspace(TITLE, os.path.expanduser("~"), command)
        if not ref:
            return 1
        for _ in range(12):
            time.sleep(5)
            if state() == "up":
                with open(LAUNCHED, "w") as f:
                    f.write(ref)
                print(f"LAUNCHED {ref}")
                return 0
        print(f"FAILED {ref} opened but no Claude session came up in 60 s")
        return 1
    finally:
        # The lock only guards the launch itself; its age is the backstop after a crash.
        try:
            os.remove(LOCK)
        except OSError:
            pass


def running(name):
    """The live background session called NAME, None when there is none, or False when
    `claude agents` did not answer. Stops the others of that name on the way."""
    peers = agents()
    if peers is None:
        return False
    mine = [a for a in peers if a.get("kind") == "background" and a.get("name") == name]
    live = [a for a in mine if a.get("pid") and a.get("state") != "blocked"]
    if len(live) > 1:
        # Two of one name (22 Oct 2026: a /login account switch hid the running poster
        # from `claude agents`, ensure started another, and the sweep then read the old
        # one's transcript for every result). Keep the one with the newest transcript,
        # stop the rest.
        import board
        def age(a):
            path = board.transcript_path(a.get("sessionId"))
            # No transcript yet means it just started: newest of all.
            return os.path.getmtime(path) if path else float("inf")
        live.sort(key=age, reverse=True)
    # Stale ones pile up over days (17 Nov 2026: 13 of them): stop every pid-less one, and
    # the blocked ones once a working one is kept. The loop keeps its session working (the
    # wait call is a running tool), so blocked means the loop ended; but with none working,
    # leave them for the next ensure, after the replacement has come up.
    keep = live[0] if live else None
    for a in mine:
        if a is keep or a.get("pid") and a.get("state") == "blocked" and not keep:
            continue
        why = "duplicate" if a in live else "stale"
        sid = str(a.get("id") or a.get("sessionId"))
        # On stderr: watch.py reads stdout and expects it to start with RUNNING.
        try:
            r = subprocess.run([CLAUDE, "stop", sid], capture_output=True, text=True, timeout=60)
        except (subprocess.TimeoutExpired, OSError) as err:
            print(f"FAILED stop {why} {name} {sid}: {err}", file=sys.stderr)
            continue
        if r.returncode == 0:
            print(f"STOPPED {why} {name} {sid}", file=sys.stderr)
        else:
            print(f"FAILED stop {why} {name} {sid}: {(r.stderr or r.stdout).strip()[:120]}", file=sys.stderr)
    return keep


def connector_sessions(hours=24):
    """The live sessions whose connectors sign out on an account switch: each one whose
    transcript called a claude.ai connector tool in the last HOURS, and the MR Watcher
    always. [{ref, title, session}], ref "background" for a background session."""
    import board
    peers, names = agents() or [], workspaces() or {}
    live = [a for a in peers if a.get("pid") and a.get("kind") in ("interactive", "background")]
    procs = process_info([a["pid"] for a in live if a["kind"] == "interactive"]) if live else {}
    since = (datetime.datetime.now(datetime.timezone.utc)
             - datetime.timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%S")
    out = []
    for a in live:
        if a["kind"] == "background":
            ref, title = "background", a.get("name") or ""
        else:
            ref, title = names.get((procs.get(a["pid"]) or (None,))[0], ("outside cmux", a.get("name") or ""))
        path = board.transcript_path(a.get("sessionId"))
        if title == board.MR_WATCHER or path and used_connector(path, since):
            out.append({"ref": ref, "title": title, "session": a.get("sessionId")})
    return sorted(out, key=lambda r: (r["ref"] == "background", r["ref"]))


def used_connector(path, since, tail=16 * 1024 * 1024):
    """True when the transcript's tail holds a connector tool call made at or after SINCE.
    Only real tool_use blocks count: a session's tool list names every connector too."""
    if os.path.getmtime(path) < datetime.datetime.fromisoformat(since + "+00:00").timestamp():
        return False
    with open(path, encoding="utf-8", errors="replace") as f:
        f.seek(max(0, os.path.getsize(path) - tail))
        if f.tell():
            f.readline()  # a partial line
        for line in f:
            if '"tool_use"' not in line or CONNECTOR not in line:
                continue
            try:
                e = json.loads(line)
            except ValueError:
                continue
            content = (e.get("message") or {}).get("content")
            if (e.get("timestamp") or "") >= since and any(
                    isinstance(b, dict) and b.get("type") == "tool_use"
                    and str(b.get("name", "")).startswith(CONNECTOR)
                    for b in content if isinstance(content, list)):
                return True
    return False


def start_background(name, prompt_path):
    """Start a background Haiku session from ~ with its own compact level, so it never
    takes the level of the session that started it. Prints STARTED or FAILED <why>."""
    if not BOARD:
        print(NO_URL)
        return 1
    with open(prompt_path) as f:
        prompt = f.read().replace("<board url>", BOARD)
    os.chdir(os.path.expanduser("~"))
    cmuxlib.ENV["CLAUDE_AUTOCOMPACT_PCT_OVERRIDE"] = str(BACKGROUND_COMPACT_PCT)
    # With monitoring on, its Haiku spend shows on the dashboard under its own name. The
    # manager's own telemetry env is dropped first: it would tag the helper "Manager", and
    # with monitoring off nothing reports.
    for var in [v for v in cmuxlib.ENV if v.startswith("OTEL_") or v == "CLAUDE_CODE_ENABLE_TELEMETRY"]:
        cmuxlib.ENV.pop(var)
    cmuxlib.ENV.update(cmuxlib.telemetry_env(name))
    # It runs unattended, so it cannot answer permission prompts. Its prompt limits it to
    # one job.
    out = run(CLAUDE, "--bg", "--model", "claude-haiku-5-5", "--dangerously-skip-permissions",
              "--name", name, prompt)
    print("STARTED" if out is not None else "FAILED claude --bg did not start")
    return 0 if out is not None else 1


def ensure():
    a = running(DOORMAN)
    if a is False:
        print("FAILED claude agents did not answer")
        return 1
    if a:
        print(f"RUNNING {a.get('id')}")
        return 0
    return start_background(DOORMAN, PROMPT)


if __name__ == "__main__":
    cmd, args = (sys.argv[1], sys.argv[2:]) if len(sys.argv) > 1 else ("", [])
    if cmd == "state":
        print(state())
    elif cmd == "wait-change" and args:
        wait_change(args[0])
    elif cmd == "fresh" and args:
        print(fresh(args[0]))
    elif cmd == "launch":
        opt = lambda name: args[args.index(name) + 1] if name in args[:-1] else None
        if opt("--model") and not ("--dry-run" in args):
            save_pick(opt("--model"), opt("--effort"))
        sys.exit(launch("--dry-run" in args, opt("--model"), opt("--effort")))
    elif cmd == "flags":
        print(" ".join(mode_flags() + flags()))
    elif cmd == "env":
        print(" ".join(f"{k}={v}" for k, v in cmuxlib.telemetry_env(TITLE).items()))
    elif cmd == "prompt":
        print(START_PROMPT if BOARD else NO_URL, file=sys.stdout if BOARD else sys.stderr)
        sys.exit(0 if BOARD else 1)
    elif cmd == "ensure":
        sys.exit(ensure())
    elif cmd == "connectors":
        rows = connector_sessions()
        print("\n".join(f"{r['ref']} | {r['title']} | {r['session']}" for r in rows) or "none")
    else:
        print(__doc__, file=sys.stderr)
        sys.exit(2)
