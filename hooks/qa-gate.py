#!/usr/bin/env python3
"""Stop hook: automatic QA gate.

When the main agent finishes a turn in which it actually changed a file, nudge
it (once) to run a QA pass before reporting done. Deterministic and cheap: no
model call, just a scan of the conversation transcript. The QA judgement (what
to run, when it's warranted) lives in your CLAUDE.md under 'QA gate'; this
hook only decides whether to fire and guards against looping.

Fires only on turns that produced a file edit (Write/Edit/NotebookEdit). Plain
questions, read-only investigation and planning turns pass straight through, so
the gate stays quiet unless a real piece of work just landed. Bash is not
treated as work: it's mostly read-only here and can't be classified cheaply, so
pure-Bash changes (a manual deploy, a glab write) won't trip the gate.
"""
import json
import sys

# Tools that mean a file actually changed this turn.
MUTATING = {"Write", "Edit", "MultiEdit", "NotebookEdit"}

NUDGE = (
    "QA gate: before you finish, if this turn made a substantive change "
    "(product code, infra/config, or a prose deliverable), run a QA pass now "
    "and report the outcome briefly:\n"
    "  - code/infra with runtime surface: /verify, then /code-review on the "
    "diff - no need to ask before spawning these agents; pick their model "
    "on merit\n"
    "  - prose deliverable: the stop-slop skill (inline, no agent, no ask "
    "needed)\n"
    "If the turn made no substantive change (conversation, read-only work, "
    "planning), skip QA and just stop."
)


def is_human_message(rec):
    """A genuine user turn, not a tool result carried back on the user role.

    Stop-hook nudges are also recorded as user-role string messages, but the
    scan below only runs when stop_hook_active is false, i.e. on the first stop
    of a chain, before this chain's nudge is injected. Any earlier nudge is
    older than the latest human message, so it never wins the boundary search.
    """
    if rec.get("type") != "user":
        return False
    content = (rec.get("message") or {}).get("content")
    if isinstance(content, str):
        return True
    if isinstance(content, list):
        return not any(
            isinstance(b, dict) and b.get("type") == "tool_result" for b in content
        )
    return False


def is_work(block):
    """A tool call that changed something: a file edit."""
    if not isinstance(block, dict) or block.get("type") != "tool_use":
        return False
    return block.get("name") in MUTATING


def did_work(rec):
    if rec.get("type") != "assistant":
        return False
    content = (rec.get("message") or {}).get("content")
    if not isinstance(content, list):
        return False
    return any(is_work(b) for b in content)


def main():
    try:
        payload = json.load(sys.stdin)
    except Exception:
        sys.exit(0)

    # Already inside a QA continuation this hook triggered: let it stop, else loop.
    if payload.get("stop_hook_active"):
        sys.exit(0)

    path = payload.get("transcript_path")
    if not path:
        sys.exit(0)  # best-effort: no transcript, no nudge
    try:
        with open(path) as fh:
            raw = fh.read().splitlines()
    except Exception:
        sys.exit(0)

    records = []
    for line in raw:
        line = line.strip()
        if not line:
            continue
        try:
            records.append(json.loads(line))
        except Exception:
            continue

    # Window = everything since the last genuine human message (this turn's work).
    boundary = -1
    for i in range(len(records) - 1, -1, -1):
        if is_human_message(records[i]):
            boundary = i
            break
    if boundary < 0:
        sys.exit(0)

    if any(did_work(r) for r in records[boundary + 1:]):
        print(json.dumps({"decision": "block", "reason": NUDGE}))
    sys.exit(0)


if __name__ == "__main__":
    main()
