#!/usr/bin/env python3
"""PostToolUse de-slop check for prose files.

Warns (does not block) when a Write/Edit to a Markdown file introduces a known
AI-writing tell or an em dash. Deterministic: pure regex, no model call, so it
costs nothing unless it actually finds something. It catches the mechanical
tells only; the full stop-slop judgement pass is still done by hand on real
prose deliverables.
"""
import json
import re
import sys

# (label, regex) pairs. Case-insensitive. Kept tight to avoid false positives;
# this warns rather than blocks, so the odd miss is fine.
PATTERNS = [
    ("em dash (house style: none)", r"—"),
    ("filler: 'first pass'", r"\bfirst pass\b"),
    ("filler: 'first cut'", r"\bfirst cut\b"),
    ("filler: 'at a glance'", r"\bat a glance\b"),
    ("filler: 'starting point'", r"\bstarting point\b"),
    ("editorialising: 'worth little'", r"\bworth little\b"),
    ("editorialising: 'worst kind'", r"\bworst kind\b"),
    ("superlative: 'single most'", r"\bsingle most\b"),
    ("throat-clearing: 'it(’|')?s worth noting'", r"\bit(?:'|’)?s worth noting\b"),
    ("throat-clearing: 'it is worth noting'", r"\bit is worth noting\b"),
    ("filler: 'needless to say'", r"\bneedless to say\b"),
    ("AI tell: 'delve'", r"\bdelve\b"),
    ("AI tell: 'seamless(ly)?'", r"\bseamless(?:ly)?\b"),
    ("wordy: 'in order to'", r"\bin order to\b"),
]


def main():
    try:
        payload = json.load(sys.stdin)
    except Exception:
        sys.exit(0)

    tool_input = payload.get("tool_input", {}) or {}
    path = tool_input.get("file_path", "") or ""
    if not path.lower().endswith((".md", ".markdown")):
        sys.exit(0)
    # Skip internal notes: memory, plans and config under ~/.claude/ have their
    # own conventions (the memory index uses em dashes as separators). The rules
    # here are for outward-facing prose.
    if "/.claude/" in path:
        sys.exit(0)

    # Write uses 'content'; Edit uses 'new_string'.
    text = tool_input.get("content") or tool_input.get("new_string") or ""
    if not text:
        sys.exit(0)

    hits = []
    for label, pat in PATTERNS:
        for m in re.finditer(pat, text, re.IGNORECASE):
            line_no = text.count("\n", 0, m.start()) + 1
            hits.append((line_no, label))
    if not hits:
        sys.exit(0)

    hits.sort()
    lines = [f"de-slop check flagged {len(hits)} item(s) in {path}:"]
    for line_no, label in hits:
        lines.append(f"  ~line {line_no}: {label}")
    lines.append("Fix these before finalising; run the full stop-slop skill on substantial prose.")
    # Exit 2 surfaces stderr to the model without undoing the edit.
    print("\n".join(lines), file=sys.stderr)
    sys.exit(2)


if __name__ == "__main__":
    main()
