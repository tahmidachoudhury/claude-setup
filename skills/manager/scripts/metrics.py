#!/usr/bin/env python3
"""The manager's metrics: a local Prometheus and Grafana (../monitoring), and an exporter.

  metrics.py up        start the stack (docker compose) and the exporter, unless they run.
                       Prints UP <dashboard url>, or FAILED <why>
  metrics.py down      stop the exporter and the stack. The data stays in its volumes
  metrics.py status    the containers and the exporter, one line each
  metrics.py serve [--port N]
                       the exporter: Prometheus text format on 127.0.0.1:9466/metrics

Sessions the manager starts push Claude Code's own metrics (tokens, cost, active time,
lines, commits, PRs) to Prometheus's OTLP receiver while config.json's monitoring is on
(cmuxlib.telemetry_env). The exporter adds what those lack, from the roll call and the
board's last roll call doc, with no cmux call of its own beyond the roll call:

  manager_session_cpu_percent, manager_session_memory_bytes {workspace, model, role}
      each session's process tree (its MCP servers and shells too), from one ps
  manager_sessions {state}         the last roll call doc's counts
  manager_oldest_wait_minutes      the longest open wait on you
  manager_context_percent, manager_ratelimit_percent {window}
                                   the manager's status line, from the same doc
  manager_rollcall_age_seconds     how old that doc is
  manager_helper_up {helper}       the Board poster and doorman

The exporter starts without the cmux workspace ids it was started with, so the manager's
own session counts like any other.
"""
import argparse
import datetime
import glob
import http.server
import json
import os
import re
import signal
import subprocess
import sys
import time
import urllib.parse

import board
import cmuxlib
import rollcall
from doorman import DOORMAN, TITLE
from poster import POSTER

HERE = os.path.dirname(os.path.abspath(__file__))
COMPOSE = os.path.join(HERE, "..", "monitoring", "docker-compose.yml")
STATE = os.path.expanduser(os.environ.get("MANAGER_STATE_DIR") or "~/.local/state/manager")
PIDFILE = os.path.join(STATE, "metrics-exporter.pid")
LOG = os.path.join(STATE, "metrics-exporter.log")
PORT = 9466
# Which sessions run changes slowly, so the roll call (claude agents, cmux, ps) is reused for
# 60 s; at Prometheus's 15 s a scrape-length cache missed every time. CPU and memory are
# read fresh on every scrape. The event replay (about 2 s) is skipped.
CACHE = 60
# The workspace title a session was launched with (cmuxlib.telemetry_env), in its environment.
LAUNCH_TITLE = re.compile(r"\bOTEL_RESOURCE_ATTRIBUTES=(?:\S*,)?manager\.workspace=([^\s,]+)")
_cache = [0.0, None]


# ---------- what a scrape reads ----------

def process_table(out):
    """{pid: (ppid, cpu %, rss bytes)} from `ps -axo pid=,ppid=,pcpu=,rss=` (rss in KiB)."""
    table = {}
    for line in (out or "").splitlines():
        parts = line.split()
        if len(parts) != 4:
            continue
        try:
            table[int(parts[0])] = (int(parts[1]), float(parts[2]), int(parts[3]) * 1024)
        except ValueError:
            continue
    return table


def tree_usage(table, pid):
    """(cpu %, rss bytes) of PID and everything under it. (0, 0) when PID is gone."""
    kids = {}
    for p, (ppid, _, _) in table.items():
        kids.setdefault(ppid, []).append(p)
    cpu = rss = 0
    todo, seen = [pid], set()
    while todo:
        p = todo.pop()
        if p in seen or p not in table:
            continue
        seen.add(p)
        cpu, rss = cpu + table[p][1], rss + table[p][2]
        todo += kids.get(p, [])
    return cpu, rss


def sessions():
    """The roll call's rows, at most CACHE seconds old. None when it failed outright."""
    if _cache[1] is not None and time.time() - _cache[0] < CACHE:
        return _cache[1]
    rollcall.NOW = datetime.datetime.now(datetime.timezone.utc)  # it ages rings against this
    try:
        rows = rollcall.collect(events=False)["sessions"]
    except Exception as err:  # a scrape must answer, whatever a source does
        print(f"roll call failed: {err!r}", file=sys.stderr, flush=True)
        rows = None
    _cache[:] = [time.time(), rows]
    return rows


def launch_titles(pids):
    """{pid: the title its telemetry carries} for the sessions launched with it, from one
    `ps -E`. The roll call may rename a workspace after launch (board.name_workspace), and
    CPU and memory must keep the name its token series carry."""
    if not pids:
        return {}
    out = cmuxlib.run("ps", "-E", "-ww", "-o", "pid=,command=", "-p", ",".join(map(str, pids)))
    titles = {}
    for line in (out or "").splitlines():
        pid, _, cmd = line.strip().partition(" ")
        m = LAUNCH_TITLE.search(cmd)
        if m and pid.isdigit():
            titles[int(pid)] = urllib.parse.unquote(m.group(1))
    return titles


def role(r):
    if r.get("ref") == "background":
        return "helper"
    title = (r.get("title") or "").strip()
    return "manager" if title == TITLE else "watcher" if title == board.MR_WATCHER else "session"


def last_doc(folder=None):
    """(the newest roll call doc board.py wrote, its age in seconds), or (None, None)."""
    found = []
    for path in glob.glob(os.path.join(folder or board.STATE_DIR, "rollcall-*.json")):
        try:
            found.append((os.path.getmtime(path), path))
        except OSError:  # board.py drops docs over an hour old while we look
            continue
    for mtime, path in sorted(found, reverse=True):
        try:
            with open(path) as f:
                return json.load(f), max(0.0, time.time() - mtime)
        except (OSError, ValueError):
            continue
    return None, None


def samples(rows, ps_out, doc, age, titles=None):
    """[(name, labels, value)] for one scrape. TITLES: {pid: launch title} (launch_titles)."""
    out, titles = [], titles or {}
    if rows is not None:
        table = process_table(ps_out)
        usage = {}
        for r in rows:
            if not r.get("pid"):
                continue
            name = titles.get(r["pid"]) or r.get("title") or r.get("name") or "?"
            key = (("workspace", name), ("model", r.get("model") or ""),
                   ("role", role(r)))
            cpu, rss = tree_usage(table, r["pid"])
            was = usage.get(key, (0, 0))
            usage[key] = (was[0] + cpu, was[1] + rss)  # two sessions with one title make one series
        for key, (cpu, rss) in sorted(usage.items()):
            out += [("manager_session_cpu_percent", dict(key), round(cpu, 1)),
                    ("manager_session_memory_bytes", dict(key), rss)]
        waits = [r["waitingMin"] for r in rows if r.get("waitingMin") is not None and r.get("status") != "busy"]
        out.append(("manager_oldest_wait_minutes", {}, max(waits, default=0)))
        for name in (POSTER, DOORMAN):
            up = any(r.get("ref") == "background" and r.get("title") == name and r.get("pid")
                     and r.get("status") != "blocked" for r in rows)
            out.append(("manager_helper_up", {"helper": name.split()[-1].lower()}, int(up)))
    if doc:
        out.append(("manager_rollcall_age_seconds", {}, round(age)))
        for state, n in sorted((doc.get("counts") or {}).items()):
            out.append(("manager_sessions", {"state": state}, n))
        m = doc.get("manager") or {}
        if m.get("ctx_pct") is not None:
            out.append(("manager_context_percent", {}, m["ctx_pct"]))
        for window, key in (("5h", "five_h_pct"), ("week", "week_pct")):
            if m.get(key) is not None:
                out.append(("manager_ratelimit_percent", {"window": window}, m[key]))
    return out


HELP = {
    "manager_session_cpu_percent": "CPU % of a session's process tree (ps pcpu, summed)",
    "manager_session_memory_bytes": "Resident memory of a session's process tree",
    "manager_oldest_wait_minutes": "Minutes the longest open wait on you has lasted",
    "manager_helper_up": "1 while the background helper runs",
    "manager_rollcall_age_seconds": "Age of the last roll call doc",
    "manager_sessions": "Managed sessions per state, from the last roll call",
    "manager_context_percent": "The manager's context use",
    "manager_ratelimit_percent": "The account's rate-limit window use",
}


def esc(value):
    return str(value).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def render(rows):
    """Prometheus text format, every metric a gauge, each one's samples together."""
    order = {}
    for name, _, _ in rows:
        order.setdefault(name, len(order))
    lines, seen = [], set()
    for name, labels, value in sorted(rows, key=lambda s: order[s[0]]):
        if name not in seen:
            seen.add(name)
            lines += [f"# HELP {name} {HELP[name]}", f"# TYPE {name} gauge"]
        tags = ",".join(f'{k}="{esc(v)}"' for k, v in labels.items())
        lines.append(f"{name}{{{tags}}} {value}" if tags else f"{name} {value}")
    return "\n".join(lines) + "\n"


def scrape():
    doc, age = last_doc()
    rows = sessions()
    titles = launch_titles([r["pid"] for r in rows or [] if r.get("pid")])
    return render(samples(rows, cmuxlib.run("ps", "-axo", "pid=,ppid=,pcpu=,rss="), doc, age, titles))


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.split("?")[0] != "/metrics":
            self.send_error(404)
            return
        try:
            body = scrape().encode()
        except Exception as err:  # answer, so Prometheus shows why rather than a dropped connection
            print(f"scrape failed: {err!r}", file=sys.stderr, flush=True)
            self.send_error(500, str(err)[:200])
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass  # a scrape every 15 s would fill the log


def serve(port=PORT):
    http.server.HTTPServer(("127.0.0.1", port), Handler).serve_forever()


# ---------- up, down, status ----------

def exporter_pid():
    """The running exporter's pid from the pidfile, or None."""
    try:
        with open(PIDFILE) as f:
            pid = int(f.read().strip())
    except (OSError, ValueError):
        return None
    cmd = cmuxlib.run("ps", "-o", "command=", "-p", str(pid))
    return pid if cmd and "metrics.py" in cmd and "serve" in cmd else None


def compose(*args, timeout=300):
    return cmuxlib.run("docker", "compose", "-f", os.path.abspath(COMPOSE), *args, timeout=timeout)


def start_exporter():
    """Start `serve` in the background, without this terminal's cmux ids. Its pid, or None
    when it exited at once."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("CMUX_") or k == "CMUX_QUIET"}
    os.makedirs(STATE, exist_ok=True)
    with open(LOG, "a") as log:
        p = subprocess.Popen([sys.executable, os.path.abspath(__file__), "serve"], env=env,
                             stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
    time.sleep(2)
    if p.poll() is not None:  # port 9466 taken, most likely
        return None
    with open(PIDFILE, "w") as f:
        f.write(str(p.pid))
    return p.pid


def up():
    # The first run pulls both images.
    if compose("up", "-d", timeout=900) is None:
        print("FAILED docker compose up did not succeed (is docker running? `colima start`)")
        return 1
    if not exporter_pid() and not start_exporter():
        print(f"FAILED the exporter exited at start (is port {PORT} taken? `lsof -i :{PORT}`), see {LOG}")
        return 1
    print(f"UP {cmuxlib.DASHBOARD}")
    return 0


def down():
    pid = exporter_pid()
    if pid:
        os.kill(pid, signal.SIGTERM)
    try:
        os.remove(PIDFILE)
    except OSError:
        pass
    ok = compose("down") is not None
    print("DOWN" if ok else "FAILED docker compose down did not succeed")
    return 0 if ok else 1


def status():
    out = compose("ps", "--format", "{{.Service}} {{.State}} {{.Status}}", timeout=30)
    print((out or "").strip() or "stack not running")
    pid = exporter_pid()
    print(f"exporter running, pid {pid}" if pid else "exporter not running")
    return 0


def main(argv=None):
    p = argparse.ArgumentParser(description="The manager's metrics stack and exporter.")
    p.add_argument("cmd", choices=("up", "down", "status", "serve"))
    p.add_argument("--port", type=int, default=PORT)
    a = p.parse_args(argv)
    if a.cmd == "serve":
        serve(a.port)
        return 0
    return {"up": up, "down": down, "status": status}[a.cmd]()


if __name__ == "__main__":
    sys.exit(main())
