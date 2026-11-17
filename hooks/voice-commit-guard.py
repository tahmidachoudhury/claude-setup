#!/usr/bin/env python3
"""PreToolUse(Bash) guard: outward prose must have been through the Sonnet voice pass.

Uses residue-guard's command classification and file helpers.

  - git commit (incl. git -C DIR, -a): every staged .md file that needs the pass
    (inside the repo, 120+ prose words, not a changelog or archive) must have a
    voice marker whose content hash equals the staged blob. voice-md-pass.py
    records it on any Write/Edit of the file. Staged NAME.voice.md siblings, or
    an unreviewed sibling still on disk, also block. Pure renames (R100) and
    merge commits (MERGE_HEAD present) are not checked. A -C or cd directory
    that does not exist after ~ and $VAR expansion is denied, not skipped.
  - glab mr create|update|edit|note|comment, glab issue create|update|edit|note,
    glab api writes to merge_requests, issues, notes, epics or work items
    (GraphQL mutations too): every title/description/body longer than three
    sentences or 60 words must have a text marker, recorded by
    `python3 ~/.claude/hooks/voice-text-pass.py FILE --channel "..."`.

Re-running the IDENTICAL command within an hour passes (residue-guard's confirm
marker, kept in its own directory). Never blocks read-only commands. Fails open.
"""
import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _load(name, fname):
    spec = importlib.util.spec_from_file_location(name, str(HERE / fname))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


try:
    rg = _load("residue_guard", "residue-guard.py")
    vp = _load("voice_text_pass", "voice-text-pass.py")
    rg.CONFIRM_DIR = os.path.join(os.path.dirname(rg.CONFIRM_DIR), "claude-voice-guard")
except Exception:  # fail open
    sys.exit(0)

SPLIT = re.compile(r"&&|\|\||[;|\n]")
COMMIT_STMT = re.compile(r"^\s*(?:\w+=\S*\s+)*git((?:\s+-[Cc]\s+(?:\"[^\"]+\"|'[^']+'|\S+))*)\s+commit\b(.*)$")
GLAB_STMT = re.compile(r"^\s*(?:\w+=\S*\s+)*glab\s+(?:mr\s+(?:create|update|edit|note|comment)|"
                       r"issue\s+(?:create|update|edit|note)|api)\b")
TEXT_FLAGS = ("-m", "--message", "-t", "--title", "-d", "--description", "-b", "--body")
BODY_KEYS = ("title", "description", "body", "note", "message")
VAL = r"(\"((?:[^\"\\]|\\.)*)\"|'([^']*)'|(\S+))"
FIX_TEXT = ('write the text to a file, run `python3 ~/.claude/hooks/voice-text-pass.py FILE --channel '
            '"MR description"` (or "GitLab comment"), review its Dropped list, and post either the original '
            'or the printed rewrite unchanged')


def statements(cmd):
    return [s for s in SPLIT.split(cmd) if s.strip()]


def api_is_write(cmd, stmt):
    low = cmd.lower()
    if not re.search(r"^\s*(?:\w+=\S*\s+)*glab\s+api\b", stmt):
        return True
    writes = bool(re.search(r"(--method|-x)\s+(post|put|patch)", low)
                  or re.search(r"(^|\s)(-f|-F|--field|--raw-field|--input)(\s|=)", cmd))
    if not writes:
        return False
    if "graphql" in low:
        return "mutation" in low
    return any(k in low for k in ("merge_requests", "/issues", "/notes", "work_items", "/epics"))


def _value(m):
    if m.group(2) is not None:
        return re.sub(r"\\([\"\\$`])", r"\1", m.group(2))
    return m.group(3) if m.group(3) is not None else m.group(4)


def _graphql_strings(q):
    out = []
    for m in re.finditer(r"\b(?:%s)\s*:\s*\"((?:[^\"\\]|\\.)*)\"" % "|".join(BODY_KEYS), q):
        try:
            out.append(json.loads('"%s"' % m.group(1)))
        except Exception:
            out.append(m.group(1))
    return out


def _drill(obj, out):
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k in BODY_KEYS and isinstance(v, str):
                out.append(v)
            elif k == "query" and isinstance(v, str):
                out.extend(_graphql_strings(v))
            else:
                _drill(v, out)
    elif isinstance(obj, list):
        for v in obj:
            _drill(v, out)


def _json_or_text(s, out):
    try:
        obj = json.loads(s)
    except Exception:
        out.append(s)
        return
    if isinstance(obj, (dict, list)):
        _drill(obj, out)
    else:
        out.append(s)


def message_texts(cmd, start, has_commit):
    """Body/description/title texts from a glab write starting at offset `start`."""
    tail = cmd[start:]
    out = []
    for m in re.finditer(r"<<-?\s*['\"]?(\w+)['\"]?\n(.*?)\n\s*\1\b", cmd, re.DOTALL):
        if not has_commit or m.start() >= start:
            out.append(m.group(2))
    flags = "|".join(re.escape(f) for f in TEXT_FLAGS)
    for m in re.finditer(r"(?<![\w-])(?:%s)(?:\s+|=)%s" % (flags, VAL), tail):
        v = _value(m)
        if v and not v.startswith("-") and not v.startswith("$("):
            out.append(v)
    for m in re.finditer(r"(?:-f|-F|--field|--raw-field)\s+(\w+)=%s" % VAL, tail):
        key, v = m.group(1), _value(m)
        if not v or v.startswith("@") or v.startswith("$("):
            continue
        if key in BODY_KEYS:
            out.append(v)
        elif key == "query":
            out.extend(_graphql_strings(v))
        elif key in ("variables", "input"):
            _drill(_safe_json(v), out)
    for t in rg.referenced_file_texts(tail, rg.leading_cd(cmd)):
        _json_or_text(t, out)
    return [t for t in out if t and t.strip()]


def _safe_json(s):
    try:
        return json.loads(s)
    except Exception:
        return None


def git(args, cwd):
    return subprocess.run(["git"] + args, cwd=cwd, capture_output=True, timeout=10)


def changed_names(diff_args, top):
    """Added, copied, modified and renamed paths, minus pure renames (R100: content unchanged)."""
    out = git(diff_args + ["-M", "--name-status", "-z", "--diff-filter=ACMR"], top).stdout.decode().split("\0")
    names, i = [], 0
    while i < len(out) and out[i]:
        status = out[i]
        if status[0] in "RC":
            if status != "R100":
                names.append(out[i + 2])
            i += 3
        else:
            names.append(out[i + 1])
            i += 2
    return names


def commit_findings(stmt_args, cmd, cwd):
    cdir = None
    m = re.search(r"-C\s+(\"[^\"]+\"|'[^']+'|\S+)", stmt_args[0])
    if m:
        cdir = m.group(1).strip("\"'")
    raw = cdir or rg.leading_cd(cmd) or cwd or os.getcwd()
    repo = os.path.expandvars(os.path.expanduser(raw))
    if not os.path.isabs(repo) and cwd:
        repo = os.path.join(cwd, repo)
    if not os.path.isdir(repo):
        return ["could not resolve the commit directory %r (%s does not exist here), so the staged files "
                "cannot be checked. Use an absolute path or a variable that is set in this shell" % (raw, repo)]
    top = git(["rev-parse", "--show-toplevel"], repo)
    if top.returncode != 0:
        return []
    top = top.stdout.decode().strip()
    merge_head = git(["rev-parse", "--git-path", "MERGE_HEAD"], top).stdout.decode().strip()
    if merge_head and os.path.exists(os.path.join(top, merge_head)):
        return []  # concluding a merge: the content was reviewed on its own branch
    names = changed_names(["diff", "--cached"], top)
    worktree = []
    if re.search(r"(^|\s)(-[a-zA-Z]*a[a-zA-Z]*|--all)(\s|$)", stmt_args[1]):
        worktree = changed_names(["diff"], top)
    found = []
    for name in sorted(set(n for n in names + worktree if n)):
        path = os.path.realpath(os.path.join(top, name))
        if vp.is_sibling(name):
            found.append("%s is a voice-pass sibling: unstage and delete it, it must never be committed" % name)
            continue
        if not name.endswith(".md"):
            continue
        if name in worktree:
            try:
                blob = Path(path).read_bytes()
            except OSError:
                continue
        elif git(["diff", "--quiet", "--", name], top).returncode == 0:
            # Working copy matches the index. Check the disk bytes, which is what voice-md-pass
            # hashed: under text=auto the staged blob is LF while a CRLF file stays CRLF on disk.
            try:
                blob = Path(path).read_bytes()
            except OSError:
                continue
        else:
            r = git(["show", ":" + name], top)
            if r.returncode != 0:
                continue
            blob = r.stdout
        if not vp.needs_file_pass(path, blob.decode("utf-8", errors="replace")):
            continue
        if os.path.exists(vp.sibling_paths(path)[0]):
            found.append("%s: the voice pass review is still open (%s exists). Adopt or borrow from it, "
                         "then delete both sibling files" % (name, os.path.basename(vp.sibling_paths(path)[0])))
        elif not vp.file_marker_accepts(path, vp.sha(blob)):
            found.append("%s: no voice pass for this content. Any Write or Edit of the file runs it "
                         "(voice-md-pass hook); review its result, then stage the file again" % name)
    return found


def deny(reason):
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": reason}}))


def main():
    data = json.load(sys.stdin)
    if data.get("tool_name") != "Bash" or os.environ.get("VOICE_PASS_SKIP") == "1":
        return
    cmd = ((data.get("tool_input") or {}).get("command")) or ""
    if not cmd:
        return
    findings, has_commit, glab_start = [], False, None
    pos = 0
    for stmt in statements(cmd):
        start = cmd.find(stmt, pos)
        pos = max(pos, start + len(stmt)) if start >= 0 else pos
        cm = COMMIT_STMT.match(stmt)
        if cm and "--dry-run" not in cm.group(2):
            has_commit = True
            findings.extend(commit_findings((cm.group(1) or "", cm.group(2) or ""), cmd, data.get("cwd")))
        if glab_start is None and GLAB_STMT.match(stmt) and api_is_write(cmd, stmt):
            glab_start = max(start, 0)
    if glab_start is not None:
        for t in message_texts(cmd, glab_start, has_commit):
            if vp.needs_text_pass(t) and not vp.text_marked(t):
                first = vp.norm(t)[:70]
                findings.append('message text "%s..." (%d words) has not been through the voice pass: %s'
                                % (first, len(t.split()), FIX_TEXT))
    if not findings or rg.confirmed(cmd):
        return
    deny("Voice guard blocked this: outward prose has to go through the Sonnet voice pass first.\n  - "
         + "\n  - ".join(findings)
         + "\n\nIf this is a genuine exception, re-run the identical command once to force it.")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        try:
            vp.log("voice-commit-guard error: %r" % e)
        except Exception:
            pass
    sys.exit(0)
