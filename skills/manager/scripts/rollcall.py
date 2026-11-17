#!/usr/bin/env python3
"""Print one line per Claude session on this Mac, for the manager's roll call.

Joins local sources without reading any screen:
  claude agents --json      status (busy, idle, waiting) and what it waits for
  ps -E on the pids         CMUX_WORKSPACE_ID and CMUX_SURFACE_ID, which tie a
                            session to its workspace, plus its launch --model and
                            --effort and whether cmux's hook settings are loaded (a session
                            started without the cmux wrapper sends no hook events)
  cmux workspace list       workspace ref and title
  cmux list-notifications   the newest unread ring: how long a session has
                            waited, and on what
  cmux events (replay)      minutes since the session's last hook event,
                            leaving out the short runs that hooks start
  claim files               the work item each session holds, if a skill of
                            yours writes claim files (to
                            ~/.claude/deliver-claims, or set
                            MANAGER_CLAIMS_DIR). Read directly, so the roll
                            call never sweeps or changes a claim. No folder
                            means no claims, and that is fine.
Workspaces with no Claude session show as "no claude", background sessions
as "background". The manager's own workspace is left out. A source that
fails is named on a "SOURCE FAILED" line, and while `claude agents`, `ps` or
`cmux workspace list` is down no row is marked "no claude". `--json` prints
the rows as JSON instead.
"""
import datetime
import glob
import json
import os
import re
import shutil
import sys

from cmuxlib import SELF, ask_text, cmux, is_hook_run, notifications, run, workspaces

CLAIMS_DIR = os.path.expanduser(os.environ.get("MANAGER_CLAIMS_DIR") or "~/.claude/deliver-claims")


def find_claude():
    """The real claude binary: MANAGER_CLAUDE_BIN, else the first one on PATH that is
    not a cmux shim (the shim works, but adds cmux's settings to every call)."""
    if os.environ.get("MANAGER_CLAUDE_BIN"):
        return os.environ["MANAGER_CLAUDE_BIN"]
    for d in os.environ.get("PATH", os.defpath).split(os.pathsep):
        if d and "/.cmuxterm/" not in d:
            path = shutil.which("claude", path=d)
            if path:
                return path
    return shutil.which("claude") or "claude"


CLAUDE = find_claude()
NOW = datetime.datetime.now(datetime.timezone.utc)
failed = []


def minutes_since(stamp):
    try:
        t = datetime.datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return None
    return max(0, int((NOW - t).total_seconds() // 60))


def agents():
    out = run(CLAUDE, "agents", "--json")
    try:
        return json.loads(out)
    except (TypeError, ValueError):
        failed.append("claude agents --json")
        return None


def process_info(pids):
    """{pid: (workspace id, surface id, launch model, hooks loaded, launch effort)} from one
    ps call. The effort is "" when the launch passed none (the settings default)."""
    out = run("ps", "-E", "-ww", "-o", "pid=,command=", "-p", ",".join(map(str, pids)))
    if out is None:
        failed.append("ps")
        return {}
    info = {}
    for line in out.splitlines():
        pid, _, cmd = line.strip().partition(" ")
        ws = re.search(r"\bCMUX_WORKSPACE_ID=(\S+)", cmd)
        surface = re.search(r"\bCMUX_SURFACE_ID=(\S+)", cmd)
        model = re.search(r"--model[ =](\S+)", cmd)
        effort = re.search(r"--effort[ =](\S+)", cmd)
        hooks = "/.cmuxterm/claude-settings/" in cmd
        info[int(pid)] = (ws and ws.group(1), surface and surface.group(1),
                          model.group(1) if model else "default", hooks,
                          effort.group(1) if effort else "")
    return info


def session_in(workspace_ids):
    """The session id of the interactive Claude running in one of WORKSPACE_IDS, or None."""
    peers = [a for a in agents() or [] if a.get("kind") == "interactive" and a.get("pid")]
    procs = process_info([a["pid"] for a in peers]) if peers and workspace_ids else {}
    for a in peers:
        if (procs.get(a["pid"]) or (None,))[0] in workspace_ids:
            return a.get("sessionId")
    return None


def unread_rings():
    """Newest unread ring per surface and per workspace: (minutes, text)."""
    rows = notifications()
    if rows is None:
        failed.append("cmux list-notifications")
        return {}
    rings = {}
    for row in rows:
        mins = minutes_since(row["time"])
        if not row["unread"] or mins is None:
            continue
        for key in (row["surface"], row["workspace"]):
            if key not in rings or mins < rings[key][0]:
                rings[key] = (mins, ask_text(row, 160))
    return rings


def last_activity():
    """Minutes since the last hook event per surface and workspace, and the buffer span."""
    snap = cmux("events", "--snapshot")
    try:
        oldest = json.loads(snap.splitlines()[0])["resume"]["oldest_seq"]
    except (AttributeError, IndexError, KeyError, ValueError):
        failed.append("cmux events")
        return {}, None
    # The replay ends on --timeout once the buffer is drained, which exits non-zero.
    out = cmux("events", "--after", str(oldest), "--no-ack", "--no-heartbeat",
               "--timeout", "2", "--limit", "5000", "--category", "agent", any_rc=True)
    seen, first = {}, None
    for line in (out or "").splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        first = first or ev.get("occurred_at")
        payload = ev.get("payload") or {}
        if is_hook_run(payload):
            continue
        for key in (ev.get("surface_id"), ev.get("workspace_id")):
            if key:
                seen[key] = ev.get("occurred_at")
    return {k: minutes_since(t) for k, t in seen.items()}, minutes_since(first)


def claim_files():
    """Every readable claim file, as a dict."""
    out = []
    for path in sorted(glob.glob(os.path.join(CLAIMS_DIR, "*.json"))):
        try:
            with open(path) as f:
                c = json.load(f)
        except (OSError, ValueError):
            continue
        if isinstance(c, dict):
            out.append(c)
    return out


def pid_is_claude(pid):
    """True while PID runs Claude (or cannot be checked), so a claim is not called dead."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    comm = run("ps", "-o", "comm=", "-p", str(pid))
    return comm is None or "claude" in comm


def claims():
    held = {}
    for c in claim_files():
        held.setdefault(c.get("session_id"), []).append(c.get("ref"))
    return {sid: ", ".join(refs) for sid, refs in held.items()}


def collect(events=True):
    """The roll call as `--json` prints it: {"failed", "bufferMin", "sessions"}.
    `events=False` skips the event buffer replay (about 2 s), so no row has a
    lastEventMin; stalls.py times sessions by their transcripts instead."""
    del failed[:]
    peers = agents()
    names = workspaces()
    if names is None:
        failed.append("cmux workspace list")
    names = names or {}
    rings = unread_rings()
    activity, span = last_activity() if events else ({}, None)
    held = claims()
    live = [a for a in peers or [] if a.get("kind") == "interactive" and a.get("pid")]
    procs = process_info([a["pid"] for a in live]) if live else {}
    rows, covered = [], set()
    for a in live:
        ws, surface, model, hooks, effort = procs.get(a["pid"], (None, None, "?", True, ""))
        if ws == SELF:
            continue
        covered.add(ws)
        ref, title = names.get(ws, ("outside cmux", a.get("name", "")))
        ring = rings.get(surface) or rings.get(ws)
        rows.append({
            "ref": ref, "title": title, "name": a.get("name"),
            "status": a.get("status"), "waitingFor": a.get("waitingFor"),
            "waitingMin": ring[0] if ring else None, "ask": ring[1] if ring else "",
            "lastEventMin": activity.get(surface, activity.get(ws)),
            "claim": held.get(a.get("sessionId")), "model": model, "effort": effort, "pid": a["pid"],
            "hooks": hooks, "session": a.get("sessionId"), "workspace_id": ws if ws in names else None,
        })
    for a in peers or []:
        if a.get("kind") == "background":
            rows.append({"ref": "background", "title": a.get("name"),
                         "status": a.get("state") or a.get("status"),
                         "claim": held.get(a.get("sessionId")), "pid": a.get("pid")})
    if peers is not None and not {"cmux workspace list", "ps"} & set(failed):
        for ws, (ref, title) in names.items():
            if ws not in covered and ws != SELF:
                rows.append({"ref": ref, "title": title, "status": "no claude"})
    return {"failed": list(failed), "bufferMin": span, "sessions": rows}


def main():
    data = collect()
    if "--json" in sys.argv:
        print(json.dumps(data, indent=1))
        return
    span = data["bufferMin"]
    if data["failed"]:
        print("SOURCE FAILED: " + ", ".join(data["failed"]) + " (rows may be incomplete)")
    print(f"event buffer covers the last {span} min" if span is not None else
          "event buffer unreadable")
    for r in data["sessions"]:
        bits = [r["ref"], r["title"] or "", r["status"] or "?"]
        if r.get("waitingFor"):
            bits[-1] += f" ({r['waitingFor']})"
        if r.get("waitingMin") is not None and r.get("status") != "busy":
            bits.append(f"waiting {r['waitingMin']}m: {r['ask']}")
        if r["ref"] != "background" and r.get("status") != "no claude":
            last = r.get("lastEventMin")
            if not r.get("hooks"):
                bits.append("no hooks (started without the cmux wrapper), read the screen")
            elif last is not None:
                bits.append(f"last event {last}m ago")
            else:
                bits.append(f"no event in {span}m" if span is not None else "no event data")
            bits.append(f"model {r.get('model')}" + (f" {r['effort']}" if r.get("effort") else ""))
        bits.append(f"claim {r['claim']}" if r.get("claim") else "no claim")
        print(" | ".join(bits))


if __name__ == "__main__":
    main()
