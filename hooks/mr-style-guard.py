#!/usr/bin/env python3
"""PreToolUse(Bash) guard: enforce the house outward-facing writing rules.

Blocks a Bash command that creates/updates an MR, commit, issue or epic when the
text contains:
  - emoji, em dashes, or Claude/AI attribution  (any outward-facing text)
  - bold lead-in labels  (MRs only - allowed in epics/issues)
  - the literal "TL;DR"/"BLUF" on SHORT MRs only  (fine on a lengthy MR, and always in epics/issues; never required)

Fails OPEN: any error -> allow (a style guard must never break real work).
Reads the command string itself (covers inline -m / --description / heredocs) plus
any description/body files it references (--input FILE, -F key=@FILE, --file FILE).
"""
import sys, json, re, os

GIT_COMMIT = r'\bgit(\s+-C\s+\S+)?\s+commit\b'


def leading_cd(cmd):
    """Directory from a leading `cd <dir>` or `git -C <dir>`, else None."""
    m = re.search(r'\b(?:cd|git\s+-C)\s+("([^"]+)"|\'([^\']+)\'|([^\s&;|]+))', cmd)
    return (m.group(2) or m.group(3) or m.group(4)) if m else None


def referenced_file_texts(cmd, base=None):
    """Contents of description/body files the command references
    (--input FILE, -F key=@FILE, --description-file FILE, --file FILE, -F FILE)."""
    base = base or leading_cd(cmd)
    files = set()
    for mm in re.finditer(r'--input(?:=|\s+)("([^"]+)"|\'([^\']+)\'|(\S+))', cmd):
        files.add(mm.group(2) or mm.group(3) or mm.group(4))
    for f in re.findall(r'(?:-F|--field|--raw-field|-f)\s+[^=\s]+=@(\S+)', cmd):
        files.add(f)
    for f in re.findall(r'--(?:description|notes)-file(?:=|\s+)(\S+)', cmd):
        files.add(f)
    for f in re.findall(r'(?:--file|(?<!\w)-F)\s+(\S+)', cmd):
        if f not in ('-',) and not f.startswith('@'):
            files.add(f)
    for f in re.findall(r'\$\(\s*(?:cat\s+|<\s*)("[^"]+"|\'[^\']+\'|\S+?)\s*\)', cmd):  # "$(cat FILE)" / "$(< FILE)"
        files.add(f)
    texts = []
    for raw in files:
        f = raw.strip('"\'').lstrip('@')
        if not f or f == '-':
            continue
        tries = [f] if os.path.isabs(f) else ([os.path.join(base, f)] if base else []) + [f]
        for path in tries:
            try:
                if os.path.isfile(path):
                    with open(path, 'r', errors='replace') as fh:
                        texts.append(fh.read())
                    break
            except Exception:
                pass
    return texts


def gather_text(cmd):
    return "\n".join([cmd] + referenced_file_texts(cmd))


def classify(cmd):
    """Which outward-facing surfaces a Bash command writes to.
    Returns a dict with commit / mr / issue / release booleans (all False = not our business)."""
    low = cmd.lower()
    is_mr_cli = bool(re.search(r'\bglab\s+mr\s+(create|update|edit)\b', cmd))
    # glab api defaults to POST once a field is supplied, so -f/-F/--input count as writes too
    writes = bool(re.search(r'(--method\s+(post|put)|-x\s+(post|put))', low)
                  or re.search(r'(^|\s)(-f|-F|--field|--raw-field|--input)(\s|=)', cmd))
    is_mr_api = ('merge_requests' in low) and writes
    is_issue = (bool(re.search(r'\bglab\s+issue\s+(create|update|edit|note)\b', cmd))
                or (writes and ('/issues' in low or 'work_items' in low))
                or 'workitemcreate' in low or 'workitemupdate' in low)
    return {
        "commit": bool(re.search(GIT_COMMIT, cmd)),
        "mr": is_mr_cli or is_mr_api,
        "issue": is_issue,
        "release": bool(re.search(r'\bglab\s+release\s+(create|update|edit)\b', cmd)),
    }


def main():
    try:
        data = json.load(sys.stdin)
    except Exception:
        sys.exit(0)
    if data.get("tool_name") != "Bash":
        sys.exit(0)
    cmd = ((data.get("tool_input") or {}).get("command")) or ""
    if not cmd:
        sys.exit(0)
    kind = classify(cmd)
    is_commit, is_mr, is_issue = kind["commit"], kind["mr"], kind["issue"]
    if not (is_commit or is_mr or is_issue):
        sys.exit(0)

    blob = gather_text(cmd)
    v = []

    # Universal - any outward-facing text
    if '—' in blob:
        v.append("em dash (—): rewrite into the punctuation the sentence actually needs")
    emoji = re.compile("[\U0001F300-\U0001FAFF\U00002600-\U000027BF\U0001F000-\U0001F0FF"
                       "\U00002B00-\U00002BFF\U0001F1E6-\U0001F1FF\U0000FE00-\U0000FE0F]")
    if emoji.search(blob):
        v.append("emoji: none in MRs, commits, issues or any outward-facing text")
    if (re.search(r'co-authored-by:\s*claude', blob, re.I)
            or re.search(r'generated with .{0,15}claude', blob, re.I)
            or '\U0001F916' in blob):
        v.append("Claude/AI attribution: drop the Co-Authored-By / Generated-with-Claude line")

    # MR-only
    if is_mr:
        # TL;DR is noise on a short MR but fine on a lengthy one (never required).
        # Only nudge it out of short MRs; ~1000 chars of gathered text = "lengthy".
        lengthy_mr = len(blob) >= 1000
        if not lengthy_mr and re.search(r'\bBLUF\b|\bTL;?DR\b', blob, re.I):
            v.append('the literal "TL;DR"/"BLUF" on a short MR: just lead with the bottom line. '
                     '(TL;DR is fine once an MR is lengthy.)')
        if (re.search(r'(?m)^\s*[-*+]?\s*\*\*[^*\n]{1,40}:\*\*', blob)
                or re.search(r'(?m)^\s*[-*+]?\s*\*\*[^*\n]{1,40}\*\*\s*:', blob)):
            v.append("bold lead-in labels (**Label:** ...): write short prose, not labelled bullets")

    if v:
        reason = ("Outward-facing writing guard blocked this. The text contains:\n  - "
                  + "\n  - ".join(v)
                  + "\n\nRewrite as short human prose - a couple of plain sentences (what changed, why, "
                    "any gotcha a reviewer needs). See the writing rules in your CLAUDE.md.")
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason}}))
        sys.exit(0)
    sys.exit(0)


if __name__ == "__main__":
    main()
