#!/usr/bin/env python3
"""PreToolUse(Bash) guard: keep conversation residue out of project history.

"Residue" is any phrase that only makes sense to someone who was in the chat:
a rejected draft named in the negative ("retry logic (without backoff)"), a
reference to the conversation ("as discussed", "per your feedback"), a redo
marker ("fixed version", "v2"), an apology, or a draft's history baked into an
identifier ("test_parser_without_regex", "report-final.md"). The reader of a
commit, MR, issue, comment or test a year from now never saw the chat, so
none of it carries meaning for them.

Inspects the same commands as mr-style-guard.py (git commit, glab mr/issue/
release, glab api writes to merge_requests/issues/work items): the message,
title, description and body values, heredoc bodies, referenced body files, and
for git commit the staged diff's comment lines, test names and new filenames.

Blocks with the findings. Re-running the IDENTICAL command passes: that is the
confirmation that a flagged phrase is a genuine requirement ("login without
password for SSO users") rather than residue.

Fails OPEN: any error -> allow. A wording guard must never break real work.
Adapted from ChufanS008/ship-the-result (MIT), patterns tuned for GitLab/glab
and for infra MRs that legitimately describe a before/after state.
"""
import hashlib
import importlib.util
import json
import os
import re
import subprocess
import sys
import time

_spec = importlib.util.spec_from_file_location(
    "mr_style_guard", os.path.join(os.path.dirname(os.path.abspath(__file__)), "mr-style-guard.py"))
_style = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_style)
classify, leading_cd, referenced_file_texts, GIT_COMMIT = (
    _style.classify, _style.leading_cd, _style.referenced_file_texts, _style.GIT_COMMIT)

CONFIRM_DIR = os.path.join(os.environ.get("XDG_CACHE_HOME", os.path.expanduser("~/.cache")), "claude-residue-guard")
CONFIRM_TTL = 3600  # a block older than this no longer counts as "the same command again"

# (family, why, [regexes]). Conservative on purpose: a false positive costs one
# re-run, a false negative is a permanent line in git history.
FAMILIES = [
    ("negated-draft", "names something that was never a requirement, only a rejected draft", [
        r"\(\s*(no|without|sans|minus|non-)\s*[\w\- ]+\)",
        r"\b(no|without|non)[\s\-]\w+\s+(version|variant|edition|approach|impl(ementation)?)\b",
        r"\bwithout (the|using|relying on|any)\b",
        r"\brather than (the|using|a|an)\b",
        r"\b(dropped|removed|ditched|took out|got rid of) the (\w+ )?(approach|version|draft|attempt|idea|suggestion)\b",
        r"\bno longer (uses|using|relies|relying|calls|depends)\b",
    ]),
    ("chat-reference", "points at a conversation the reader was not part of", [
        r"\bas (we )?discussed\b",
        r"\bas (you )?(requested|asked|suggested|mentioned|wanted|noted|pointed out)\b",
        r"\bper (your|the|our) (feedback|request|review|discussion|conversation|comment|suggestion)\b",
        r"\b(based on|after|following|addressing|incorporating|address|addresses) (your|the|reviewer'?s?|review) (feedback|review|comments?|suggestions?)\b",
        r"\byou (asked|said|mentioned|wanted|suggested|pointed out|requested)\b",
        r"\bthis time\b",
        r"\bnow (correctly|properly|actually|really|finally)\b",
        r"\bshould (now )?(work|be fixed|be correct) now\b",
    ]),
    ("revision-marker", "labels the artifact as a redo of something the reader never saw", [
        r"\b(updated|fixed|corrected|revised|new|final|clean|proper|improved|better) (version|attempt|take|draft|pass)\b",
        r"\(\s*(fixed|updated|corrected|revised|final|v\d+|take ?\d+|attempt ?\d+)\s*\)",
        r"\b(second|third|another|new) (attempt|try|pass|go)\b",
        r"\btake ?\d\b",
        r"\bv\d+ of the\b",
        r"\bre-?(did|done|doing|written|wrote|worked) (the|this|it)\b",
    ]),
    ("apology-or-history", "narrates earlier mistakes instead of describing what ships", [
        r"\b(sorry|oops|apologies|my (mistake|bad|error))\b",
        r"\b(previously|earlier|initially|originally|at first),? (i|we)\b",
        r"\b(the )?(first|previous|earlier|original|initial|last) (draft|attempt|pass)\b",
        r"\bi (had|have) (previously|earlier|initially|mistakenly|wrongly|accidentally)\b",
        r"\b(mistakenly|wrongly|accidentally|erroneously) (added|used|included|wrote|put)\b",
        r"\b(turns out|it turned out)\b",
    ]),
    ("self-reference", "narrates the rule it is following; the reader does not care which rule wrote this", [
        r"\bresidue[\s\-](guard|rule|check)\b",
        r"\b(follow(ing|s|ed)?|per|apply(ing)?|according to|as per|under) (the|this|my|our)? ?(\w+[\-\w]* )?(rule|skill|guideline|instruction)s?\b",
        r"\b(i|we) (will|'ll|am going to|'m going to) (only|just)? ?(write|include|keep|describe|mention)\b",
        r"\b(only|just) (the )?(final(ly)?|adopted|accepted|chosen) (result|version|approach|solution|design)\b",
        r"\b(not|without) (leav|keep|includ|mention|carry)\w* (the )?(rejected|discarded|abandoned|dropped|earlier|previous) \w+",
    ]),
    ("identifier-residue", "bakes a draft's history into a name that will outlive it", [
        r"(?i)(^|[_\-\s.])(fixed|final|updated|corrected|revised)(?=[_\-\s.]|$)",
        r"(?i)(^|[_\-\s.])v\d+(?=\.\w+$|$)",  # trailing v2 is a redo; a v2 mid-name is usually an API version
        r"(?i)(^|[_\-\s.])(without|sans)[_\-]\w+",
        r"(?i)_?(instead|not)_of_\w+",
    ]),
]
KIND_FAMILIES = {
    "message": {"negated-draft", "chat-reference", "revision-marker", "apology-or-history", "self-reference"},
    "comment": {"negated-draft", "chat-reference", "revision-marker", "apology-or-history", "self-reference"},
    "name": {"identifier-residue", "negated-draft"},
}
COMPILED = [(fid, why, [re.compile(p, re.IGNORECASE) for p in pats]) for fid, why, pats in FAMILIES]

# Flags whose values are outward-facing prose (git, glab mr/issue/release, glab api -f key=value).
TEXT_FLAGS = ("-m", "--message", "-t", "--title", "-d", "--description", "-b", "--body", "-n", "--notes")
API_KEYS = ("title", "description", "body", "note", "notes", "message", "query", "variables", "input")
COMMENT_LINE = re.compile(r"^\+\s*(#|//|/\*|\*|<!--|--|;|\"\"\"|''')")
TEST_DEF = re.compile(r"^\+\s*(def test_\w+|(it|test|describe)\s*\(\s*['\"`]|func Test\w+|fn test_\w+|@Test|\[Fact\]|\[Test\])")


def scan_text(text, kind="message"):
    """-> [(line_no, line, match, family, why)], at most one hit per family per line."""
    allowed = KIND_FAMILIES[kind]
    out = []
    for i, line in enumerate(text.splitlines(), 1):
        s = line.strip()
        if not s:
            continue
        for fid, why, regs in COMPILED:
            if fid not in allowed:
                continue
            for rg in regs:
                m = rg.search(s)
                if m:
                    out.append((i, s, m.group(0).strip(" _-."), fid, why))
                    break
    return out


def format_findings(findings, source):
    lines = ["residue in %s:" % source]
    for n, line, match, fid, why in findings:
        lines.append('  L%d: %s' % (n, line))
        lines.append('      -> "%s" [%s] %s' % (match, fid, why))
    return "\n".join(lines)


def extract_text_args(cmd):
    """Message/title/body values from the command: quoted flag values, glab api
    -f key=value pairs, heredoc bodies from the first trigger onward, referenced files."""
    texts = []
    trig = re.search(GIT_COMMIT + r"|\bglab\s+(mr|issue|release|api)\b", cmd)
    tail = cmd[trig.start():] if trig else cmd
    # heredocs anywhere: a description is often written to a file earlier in the same command
    for m in re.finditer(r"<<-?\s*['\"]?(\w+)['\"]?\n(.*?)\n\s*\1\b", cmd, re.DOTALL):
        texts.append(m.group(2))
    flag_alt = "|".join(re.escape(f) for f in TEXT_FLAGS)
    val_re = r"(\"((?:[^\"\\]|\\.)*)\"|'([^']*)'|(\S+))"
    for m in re.finditer(r"(?<![\w-])(?:%s)(?:\s+|=)%s" % (flag_alt, val_re), tail):
        val = m.group(2) if m.group(2) is not None else (m.group(3) if m.group(3) is not None else m.group(4))
        if val and not val.startswith("-") and not val.startswith("$("):
            texts.append(val)
    key_alt = "|".join(API_KEYS)
    for m in re.finditer(r"(?:-f|-F|--field|--raw-field)\s+(?:%s)=%s" % (key_alt, val_re), tail):
        val = m.group(2) if m.group(2) is not None else (m.group(3) if m.group(3) is not None else m.group(4))
        if val and not val.startswith("@") and not val.startswith("$("):
            texts.append(val)
    texts.extend(referenced_file_texts(cmd))
    return texts


def staged_residue(cmd, cwd):
    """Findings from the diff about to be committed: comment lines, test names, new filenames."""
    reports = []
    repo = leading_cd(cmd) or cwd
    if repo and not os.path.isabs(repo) and cwd:
        repo = os.path.join(cwd, repo)
    base = ["git", "diff", "--cached"]
    m = re.search(GIT_COMMIT, cmd)
    statement = re.split(r"&&|\|\||[;|\n]", cmd[m.end():], 1)[0] if m else ""
    if re.search(r"(^|\s)(-[a-zA-Z]*a[a-zA-Z]*|--all)(\s|$)", statement):
        base = ["git", "diff", "HEAD"]
    try:
        r = subprocess.run(base + ["-U0", "--no-color"], cwd=repo, capture_output=True, text=True, timeout=8)
        if r.returncode != 0 and base[-1] == "HEAD":  # -a in a repo with no commits yet
            base = ["git", "diff", "--cached"]
            r = subprocess.run(base + ["-U0", "--no-color"], cwd=repo, capture_output=True, text=True, timeout=8)
        diff = r.stdout
        added = subprocess.run(base + ["--name-only", "--diff-filter=A"], cwd=repo, capture_output=True, text=True, timeout=8).stdout
    except Exception:
        return reports
    if len(diff) > 2_000_000:
        return reports
    comments, names = [], []
    for line in diff.splitlines():
        if COMMENT_LINE.match(line):
            comments.append(line[1:].strip())
        elif TEST_DEF.match(line):
            names.append(line[1:].strip())
    for label, kind, lines in (("staged comments", "comment", comments), ("staged test names", "name", names),
                               ("new filenames", "name", [os.path.basename(p) for p in added.splitlines()])):
        if lines:
            f = scan_text("\n".join(lines), kind)
            if f:
                reports.append(format_findings(f, label))
    return reports


def confirmed(cmd):
    """True if this exact command was blocked within CONFIRM_TTL (the re-run confirms it). Consumes the marker."""
    os.makedirs(CONFIRM_DIR, exist_ok=True)
    now = time.time()
    for name in os.listdir(CONFIRM_DIR):
        p = os.path.join(CONFIRM_DIR, name)
        try:
            if now - os.path.getmtime(p) > CONFIRM_TTL:
                os.unlink(p)
        except OSError:
            pass
    marker = os.path.join(CONFIRM_DIR, hashlib.sha256(cmd.encode()).hexdigest()[:16])
    if os.path.exists(marker):
        os.unlink(marker)
        return True
    open(marker, "w").close()
    return False


def deny(reason):
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "deny",
        "permissionDecisionReason": reason}}))


def main():
    try:
        data = json.load(sys.stdin)
    except Exception:
        return
    if data.get("tool_name") != "Bash":
        return
    cmd = ((data.get("tool_input") or {}).get("command")) or ""
    kind = classify(cmd)
    if not cmd or not any(kind.values()):
        return

    reports = []
    for text in extract_text_args(cmd):
        f = scan_text(text, "message")
        if f:
            reports.append(format_findings(f, "commit/MR/issue text"))
    if kind["commit"]:
        reports.extend(staged_residue(cmd, data.get("cwd")))
    if not reports:
        return
    if confirmed(cmd):
        return

    deny("Residue guard blocked this: the text only makes sense to someone who was in this chat.\n\n"
         + "\n\n".join(reports)
         + "\n\nRewrite from the final result and the original requirement only. Describe what the "
           "artifact is, not how the conversation got here (no rejected drafts named in the negative, "
           "no 'as discussed' / 'per your feedback', no 'fixed version' / v2, no apologies). "
           "If a flagged phrase is a genuine requirement (e.g. the feature really is 'login without "
           "password for SSO users'), keep it and re-run the identical command once to confirm.")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass
    sys.exit(0)
