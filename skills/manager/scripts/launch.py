#!/usr/bin/env python3
"""Open a cmux workspace for one item, with Claude launched idle (SKILL.md, Launching).

  launch.py --title T --model ID --effort LEVEL [--dir DIR] [--compact PCT] [--dry-run]

The command is cmux's claude wrapper plus the flags chosen here, never a copy of the
manager's own argv: a manager the doorman started carries its first prompt there as a
positional argument, and every child launched with it would start a second manager (23 Oct
2026); a resumed manager's --resume would reopen its conversation in each child. Every
child gets config.json's launch.permission_mode (auto unless the installer set another).
--compact is the autocompact %, 60 by default (40 for the MR Watcher). With config.json's
monitoring on, the command carries the telemetry env (cmuxlib.telemetry_env). Prints cmux's
`OK workspace:N`, or FAILED <why>. --dry-run prints the command and opens nothing.
"""
import argparse
import os
import sys

import cmuxlib


def command(title, model, effort, compact):
    args = ["--permission-mode", cmuxlib.permission_mode(), "--model", model, "--effort", effort, "--name", title]
    return cmuxlib.claude_command(args, compact, title=title)


def main(argv=None):
    p = argparse.ArgumentParser(description="Open a cmux workspace running Claude for one item.")
    p.add_argument("--title", required=True)
    p.add_argument("--model", required=True)
    p.add_argument("--effort", required=True)
    p.add_argument("--dir", default="~", help="the folder the session starts in")
    p.add_argument("--compact", type=int, default=60)
    p.add_argument("--dry-run", action="store_true")
    a = p.parse_args(argv)
    cmd = command(a.title, a.model, a.effort, a.compact)
    if a.dry_run:
        print(cmd)
        return 0
    folder = os.path.expanduser(a.dir)
    if not os.path.isdir(folder):
        print(f"FAILED no folder {folder}")
        return 1
    ref = cmuxlib.new_workspace(a.title, folder, cmd)
    if not ref:
        return 1
    print(f"OK {ref}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
