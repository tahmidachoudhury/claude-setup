"""Shared test setup. Import it before any script module, and base every test class on
fixtures.TestCase (test_isolation.py checks both).

Points HOME, TMPDIR and every state path the scripts read at import time at one scratch
folder, removed at exit, and refuses to load when a script module was imported first with
real paths. Puts stand-in `cmux`, `claude` and `glab` commands first on PATH that log each
call and fail; fixtures.TestCase fails any test that reached one, so a forgotten mock can
never reach the live manager or a real session. Not a test module itself: discover only
loads test*.py.
"""
import atexit
import datetime
import json
import os
import shutil
import sys
import tempfile
import unittest
import uuid

ROOT = tempfile.mkdtemp(prefix="manager-tests-")
atexit.register(shutil.rmtree, ROOT, True)
CALLS = os.path.join(ROOT, "stand-in-calls.log")
HOME = os.path.join(ROOT, "home")
STATE = os.path.join(HOME, ".local", "state", "manager")
BIN = os.path.join(ROOT, "bin")
for d in (HOME, STATE, BIN, os.path.join(ROOT, "tmp")):
    os.makedirs(d, exist_ok=True)
for name in ("cmux", "claude", "glab"):
    path = os.path.join(BIN, name)
    with open(path, "w") as f:
        f.write(f'#!/bin/sh\necho "{name} $*" >> "{CALLS}"\nexit 1\n')
    os.chmod(path, 0o755)

SELF = "00000000-0000-0000-0000-00000000self"
os.environ.update({
    "HOME": HOME,
    "TMPDIR": os.path.join(ROOT, "tmp"),
    "PATH": BIN + os.pathsep + os.environ.get("PATH", os.defpath),
    "MANAGER_CLAUDE_BIN": os.path.join(BIN, "claude"),
    "MANAGER_STATE_DIR": STATE,
    "MANAGER_WAKE_LOG": os.path.join(STATE, "wake.log"),
    "MANAGER_ALERTS_DIR": os.path.join(STATE, "alerts"),
    "MANAGER_ALERT_CHANNELS": os.path.join(ROOT, "no-channels.json"),
    "MANAGER_CLAIMS_DIR": os.path.join(ROOT, "claims"),
    "MANAGER_EVENTS_CURSOR": os.path.join(ROOT, "events.seq"),
    "MANAGER_WAKE_CURSOR": os.path.join(ROOT, "wake.pos"),
    "MR_WATCH_STATE": os.path.join(ROOT, "mr-watch.json"),
    "CMUX_WORKSPACE_ID": SELF,
})
for var in ("MANAGER_GITLAB_USER", "MANAGER_EPIC_GROUP", "MANAGER_MR_GROUP", "MANAGER_ISSUE_PROJECT", "MANAGER_DAILY_VAULT",
            "MANAGER_CLAUDE_FLAGS", "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE", "CMUX_CLAUDE_WRAPPER",
            "CMUX_SURFACE_ID", "CLAUDE_CODE_SESSION_ID"):
    os.environ.pop(var, None)


def stamp(t):
    """ISO time with a Z, from an epoch or an aware datetime."""
    if not isinstance(t, datetime.datetime):
        t = datetime.datetime.fromtimestamp(t, datetime.timezone.utc)
    return t.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def write_transcript(session_id, entries, project="-Users-test-repo"):
    """Write ENTRIES as the session's transcript where board.transcript_path looks."""
    folder = os.path.join(HOME, ".claude", "projects", project)
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, session_id + ".jsonl")
    with open(path, "w") as f:
        f.writelines(json.dumps(e) + "\n" for e in entries)
    return path


# Transcript entries, as Claude Code writes them.
def typed(text, at, uid=None):
    return {"type": "user", "uuid": uid or str(uuid.uuid4()), "timestamp": stamp(at),
            "message": {"role": "user", "content": text}}


def said(text, at, end=True):
    return {"type": "assistant", "uuid": str(uuid.uuid4()), "timestamp": stamp(at),
            "message": {"id": str(uuid.uuid4()), "role": "assistant", "stop_reason": "end_turn" if end else None,
                        "content": [{"type": "text", "text": text}]}}


def popup(tool_id, questions, at):
    return {"type": "assistant", "uuid": str(uuid.uuid4()), "timestamp": stamp(at),
            "message": {"role": "assistant", "content": [
                {"type": "tool_use", "id": tool_id, "name": "AskUserQuestion", "input": {"questions": questions}}]}}


def answered(tool_id, at, text="User chose: yes"):
    return {"type": "user", "uuid": str(uuid.uuid4()), "timestamp": stamp(at),
            "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": tool_id, "content": text}]}}


def turn_end(at):
    return {"type": "system", "subtype": "turn_duration", "timestamp": stamp(at), "durationMs": 1000}


def agent_call(tool_id, description, at):
    return {"type": "assistant", "uuid": str(uuid.uuid4()), "timestamp": stamp(at),
            "message": {"role": "assistant", "content": [
                {"type": "tool_use", "id": tool_id, "name": "Agent",
                 "input": {"description": description, "prompt": "...", "run_in_background": True}}]}}


def agent_launched(tool_id, agent_id, at):
    return {"type": "user", "uuid": str(uuid.uuid4()), "timestamp": stamp(at),
            "toolUseResult": {"isAsync": True, "status": "async_launched", "agentId": agent_id},
            "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": tool_id, "content": [
                    {"type": "text", "text": f"Async agent launched successfully.\nagentId: {agent_id}"}]}]}}


def agent_report(agent_id, tool_id, at, status="completed"):
    """The <task-notification> a background agent's end sends its session."""
    return {"type": "user", "uuid": str(uuid.uuid4()), "timestamp": stamp(at),
            "origin": {"kind": "task-notification"},
            "message": {"role": "user", "content": (
                f"<task-notification>\n<task-id>{agent_id}</task-id>\n<tool-use-id>{tool_id}</tool-use-id>\n"
                f"<status>{status}</status>\n<summary>Agent finished</summary>\n</task-notification>")}}


def queued_report(agent_id, tool_id, at, status="completed"):
    """The same report queued while the session was busy."""
    report = agent_report(agent_id, tool_id, at, status)
    return {"type": "attachment", "timestamp": report["timestamp"],
            "attachment": {"type": "queued_command", "prompt": report["message"]["content"]}}


def agent_launch(tool_id, agent_id, description, at):
    """A background Agent call and the result saying it started."""
    return [agent_call(tool_id, description, at), agent_launched(tool_id, agent_id, at)]


# Module-level paths the scripts compute at import. Each must sit inside ROOT.
STATE_PATHS = {
    "cmuxlib": ("CONFIG",),
    "board": ("BOARD_URL_FILE", "CARDED", "MANAGED", "TYPED_LOG", "WAKE_LOG", "STATE_DIR", "DAILY_DIR", "MR_STATE",
              "BRANCH_ITEMS", "RENAMED"),
    "stalls": ("STATE",),
    "doorman": ("STATE",),
    "sweep": ("STATE", "READS"),
    "alerts": ("STATE_DIR",),
    "rollcall": ("CLAIMS_DIR", "CLAUDE"),
    "watch": ("CURSOR", "WAKE_CURSOR"),
    "poster": ("BATCH",),
    "mrlist": ("URL_FILE", "SNAPSHOT", "PENDING", "RUN_AT", "PID", "LOG", "READS", "BATCH"),
    "metrics": ("STATE", "PIDFILE", "LOG"),
}


def check_isolated():
    """Raise when a loaded script module holds a path outside ROOT: it was imported
    before this module, so it would read and write the live manager's files."""
    outside = [f"{mod}.{name} = {getattr(sys.modules[mod], name)}"
               for mod, names in STATE_PATHS.items() if mod in sys.modules
               for name in names if hasattr(sys.modules[mod], name)
               and not str(getattr(sys.modules[mod], name)).startswith(ROOT + os.sep)]
    if outside:
        raise RuntimeError("script modules were imported before fixtures, with live paths: "
                           + "; ".join(outside) + ". Import fixtures first.")


check_isolated()


def stand_in_calls():
    try:
        with open(CALLS) as f:
            return f.read().splitlines()
    except OSError:
        return []


class TestCase(unittest.TestCase):
    """Base for every script test: checks the paths are still isolated, and fails a test
    that reached a stand-in cmux, claude or glab (a missing mock)."""

    def run(self, result=None):
        before = len(stand_in_calls())
        check_isolated()

        def no_stand_in_calls():
            calls = stand_in_calls()[before:]
            if calls:
                raise AssertionError("called a stand-in command, mock it instead: " + "; ".join(calls))
        self.addCleanup(no_stand_in_calls)
        return super().run(result)
