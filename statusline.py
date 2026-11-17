#!/usr/bin/env python3
"""Claude Code status line in the shape the manager board parses:

    [Opus 5.5]  ctx ▓▓░░░░  29%  5h ▓▓▓░░░  54% →13:50  wk ▓▓░░  61% →Fri 10:00

Each part prints only when Claude Code supplies it, so a missing value is
left out rather than guessed. The last input is kept for debugging.
"""
import datetime
import json
import os
import sys

raw = sys.stdin.read()
try:
    with open(os.path.join(os.environ.get("TMPDIR", "/tmp"), "statusline-last.json"), "w") as f:
        f.write(raw)
except OSError:
    pass
try:
    data = json.loads(raw)
except ValueError:
    data = {}


def pct(v):
    try:
        return int(round(float(v)))
    except (TypeError, ValueError):
        return None


def bar(p, width):
    full = min(width, max(0, round(p * width / 100)))
    return "▓" * full + "░" * (width - full)


def reset(v, with_day):
    if v in (None, ""):
        return ""
    try:
        t = (datetime.datetime.fromtimestamp(v) if isinstance(v, (int, float))
             else datetime.datetime.fromisoformat(str(v).replace("Z", "+00:00")).astimezone())
    except (ValueError, OSError):
        return ""
    return " →" + t.strftime("%a %H:%M" if with_day else "%H:%M")


parts = []
model = (data.get("model") or {}).get("display_name")
if model:
    parts.append(f"[{model}]")
ctx = data.get("context_window") or {}
if (p := pct(ctx.get("used_percentage"))) is not None:
    parts.append(f"ctx {bar(p, 6)}  {p}%")
limits = data.get("rate_limits") or {}
for key, label, width, with_day in (("five_hour", "5h", 6, False), ("seven_day", "wk", 4, True)):
    lim = limits.get(key) or {}
    if (p := pct(lim.get("used_percentage"))) is not None:
        parts.append(f"{label} {bar(p, width)}  {p}%{reset(lim.get('resets_at'), with_day)}")
print("  ".join(parts))
