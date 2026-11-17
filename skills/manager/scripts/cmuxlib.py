"""Shared helpers for the manager's scripts: running cmux, and the install's config.

One home for running cmux and parsing its text output, so a change in cmux's
row format gets fixed once.
"""
import datetime
import json
import os
import re
import shlex
import subprocess
import urllib.parse

ENV = {**os.environ, "CMUX_QUIET": "1"}
SELF = os.environ.get("CMUX_WORKSPACE_ID", "")
# cmux's claude wrapper: it adds cmux's hook settings, which feed the watch and carry
# `cmux agent message`, plus any MCP config cmux supplies.
WRAPPER = os.environ.get("CMUX_CLAUDE_WRAPPER") or "/Applications/cmux.app/Contents/Resources/bin/cmux-claude-wrapper"
# The permission modes a launched session may start in, with the installer's label. The
# other modes claude takes do not suit an idle child that type_answer.sh drives: plan never
# does the work, dontAsk refuses what is not allowlisted, bypassPermissions opens on a
# confirmation. "default" is the older name for "manual", which claude still takes.
LAUNCH_MODES = {"auto": "auto: Claude Code's auto mode, the fewest prompts",
                "acceptEdits": "acceptEdits: file edits go through, commands still ask",
                "manual": "manual: every action asks",
                "default": "default: the older name for manual"}
# Short `claude -p` runs that hooks start report a macOS temp folder as their
# cwd but carry the parent's workspace id.
HOOK_RUN_CWDS = ("/private/var/folders/", "/var/folders/")
# list-notifications rows: idx:id|workspace|surface|read|app|subtitle|body|time|pct:title.
# Body and title can both contain "|", so anchor on the timestamp before "|pct:".
_TAIL = re.compile(r"\|(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z)\|pct:")


def run(*cmd, any_rc=False, timeout=20):
    """Run a command. Return its stdout, or None when it fails or hangs."""
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, env=ENV,
                             stdin=subprocess.DEVNULL, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return res.stdout if res.returncode == 0 or any_rc else None


def cmux(*args, **kw):
    return run("cmux", *args, **kw)


def is_hook_run(payload):
    return str(payload.get("cwd", "")).startswith(HOOK_RUN_CWDS)


def workspaces():
    """{workspace uuid: (ref, title)}, or None when cmux could not be read."""
    out = cmux("workspace", "list", "--id-format", "both")
    if out is None:
        return None
    rows = {}
    for line in out.splitlines():
        parts = line.lstrip("* ").split(None, 2)
        if len(parts) == 3:
            rows[parts[1]] = (parts[0], parts[2].replace("[selected]", "").strip())
    return rows


def notifications():
    """Parsed list-notifications rows, newest first, or None when cmux failed."""
    out = cmux("list-notifications")
    if out is None:
        return None
    rows = []
    for line in out.splitlines():
        head = line.split("|", 6)
        tail = list(_TAIL.finditer(line))
        if len(head) < 7 or not tail:
            continue
        body = line[len("|".join(head[:6])) + 1:tail[-1].start()]
        rows.append({
            "id": head[0].split(":", 1)[-1], "workspace": head[1], "surface": head[2],
            "unread": head[3] == "unread", "subtitle": head[5], "body": body,
            "time": tail[-1].group(1),
        })
    return rows


def ask_text(row, limit=200):
    return " | ".join(f for f in (row["subtitle"], row["body"][:limit]) if f)


# The installer's choices. A missing or broken file, or a missing key, means the default.
CONFIG = os.path.join(os.path.expanduser(os.environ.get("MANAGER_STATE_DIR") or "~/.local/state/manager"),
                      "config.json")
DEFAULT_TZ = "Europe/London"
DEFAULTS = {
    "tz": DEFAULT_TZ,
    "models": {"routine": ["claude-opus-5-5", "medium"], "implementation": ["claude-opus-5-5", "high"],
               "prod": ["claude-opus-5-5", "xhigh"], "reading": ["claude-sonnet-5-5", "high"],
               "watcher": ["claude-opus-5-5", "high"]},
    "board": {"enabled": True, "theme": "classic"},
    # The permission mode of every session the manager launches (launch.py).
    "launch": {"permission_mode": "auto"},
    # Sessions the manager starts push Claude Code's metrics to the local Prometheus
    # (scripts/metrics.py, monitoring/).
    "monitoring": {"enabled": False},
}
# Where telemetry_env points Claude Code: Prometheus's OTLP receiver (monitoring/).
# 127.0.0.1, not localhost: the port is published on IPv4 only, and localhost can resolve to ::1.
OTLP_METRICS = "http://127.0.0.1:9090/api/v1/otlp/v1/metrics"
# The provisioned Grafana dashboard (monitoring/grafana/dashboards/manager.json).
DASHBOARD = "http://localhost:3000/d/manager"


def config(path=CONFIG):
    """config.json over the defaults, one level deep, so a partial file keeps the rest.
    PATH is for the installer, which may install into another home folder."""
    try:
        with open(path) as f:
            mine = json.load(f)
    except (OSError, ValueError):
        mine = {}
    if not isinstance(mine, dict):
        mine = {}
    out = {}
    for key, default in DEFAULTS.items():
        value = mine.get(key, default)
        if isinstance(default, dict):
            value = {**default, **value} if isinstance(value, dict) else dict(default)
        out[key] = value
    return out


def permission_mode(cfg=None):
    """The permission mode for launched sessions: config.json's launch.permission_mode, or
    the default when it is not one of LAUNCH_MODES."""
    mode = (cfg or config())["launch"].get("permission_mode")
    return mode if mode in LAUNCH_MODES else DEFAULTS["launch"]["permission_mode"]


def telemetry_env(title, cfg=None):
    """The env that makes a session the manager starts push its metrics, tagged with its
    workspace TITLE, or {} while config.json's monitoring is off. Metrics only: with no
    logs exporter no prompt or tool content leaves the session. Prometheus's OTLP receiver
    takes cumulative counters only, and Claude Code's default is delta. One process per
    session, so a pull exporter (:9464) would clash; they push instead (28 Oct 2026)."""
    if not (cfg or config())["monitoring"].get("enabled"):
        return {}
    return {"CLAUDE_CODE_ENABLE_TELEMETRY": "1", "OTEL_METRICS_EXPORTER": "otlp",
            "OTEL_EXPORTER_OTLP_METRICS_PROTOCOL": "http/protobuf",
            "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT": OTLP_METRICS,
            "OTEL_EXPORTER_OTLP_METRICS_TEMPORALITY_PREFERENCE": "cumulative",
            "OTEL_METRIC_EXPORT_INTERVAL": "30000", "OTEL_METRICS_INCLUDE_ACCOUNT_UUID": "false",
            # Values are percent-encoded: titles hold spaces and commas.
            "OTEL_RESOURCE_ATTRIBUTES": "manager.workspace=" + urllib.parse.quote(title, safe="")}


def claude_command(args, compact, raw="", title=None):
    """The --command for `cmux new-workspace`: cmux's claude wrapper with ARGS (quoted
    here) at COMPACT % autocompact. RAW, shell words as you wrote them (MANAGER_CLAUDE_FLAGS),
    goes in first, unquoted. With TITLE, the session's telemetry env goes in too."""
    env = [f"{k}={shlex.quote(v)}" for k, v in telemetry_env(title).items()] if title else []
    return " ".join(["env", f"CLAUDE_AUTOCOMPACT_PCT_OVERRIDE={compact}"] + env + [shlex.quote(WRAPPER)]
                    + ([raw] if raw else []) + [shlex.quote(a) for a in args])


def new_workspace(title, cwd, command):
    """Open a cmux workspace running COMMAND, unfocused. Returns its ref (workspace:N), or
    None with cmux's reply on stdout as FAILED <why>."""
    out = cmux("new-workspace", "--name", title, "--cwd", cwd, "--command", command, "--focus", "false")
    ref = (out or "").strip().removeprefix("OK ").strip()
    if ref.startswith("workspace:"):
        return ref
    print(f"FAILED new-workspace said: {(out or 'nothing').strip()}")
    return None


def local_tz():
    """The user's time zone, for day boundaries and report times. UTC when zoneinfo is
    missing, as before."""
    try:
        from zoneinfo import ZoneInfo
    except ImportError:
        return datetime.timezone.utc
    try:
        return ZoneInfo(config()["tz"])
    except (ValueError, KeyError, TypeError):  # an unknown or malformed name
        return ZoneInfo(DEFAULT_TZ)
