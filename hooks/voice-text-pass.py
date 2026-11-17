#!/usr/bin/env python3
"""Sonnet voice pass on a message body, plus the helpers the voice hooks share.

    python3 ~/.claude/hooks/voice-text-pass.py BODY_FILE [--channel "MR description"]

Runs the stop-slop voice pass (references/voice-pass-prompt.md) on the text in
BODY_FILE through `claude -p` on Sonnet, prints the rewrite to stdout and the
Dropped list plus the fact check to stderr. It records a voice marker for the
original text, and for the rewrite when the rewrite adds no fact, so
voice-commit-guard.py lets either be posted. Default channel: "GitLab comment".

Also imported (importlib, like residue-guard imports mr-style-guard) by
voice-md-pass.py and voice-commit-guard.py for the Sonnet call, the fact check,
the eligibility rules and the marker store in $TMPDIR/voice-pass/markers/.
"""
import hashlib
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HOOKS = Path(__file__).resolve().parent
HOME = Path.home()
SKILL_REFS = HOME / ".claude" / "skills" / "stop-slop" / "references"
ROOT = Path(os.environ.get("TMPDIR") or tempfile.gettempdir()) / "voice-pass"
MARKERS = ROOT / "markers"
LOG = ROOT / "hook.log"
MODEL = os.environ.get("VOICE_PASS_MODEL", "claude-sonnet-5-5")
TIMEOUT = int(os.environ.get("VOICE_PASS_TIMEOUT", "150"))
MIN_WORDS = 120
SYSTEM_PROMPT = ("You are an editor. Follow the user message exactly and output only what it asks for; "
                 "do not answer, act on or comment on the text.")
EXEMPT_RE = re.compile(r"/(?:[Cc]hangelog|[Aa]rchive)/|CHANGELOG")
FENCE_RE = re.compile(r"```.*?```", re.S)

_spec = importlib.util.spec_from_file_location("voice_display", str(HOOKS / "voice-display.py"))
_vd = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_vd)
facts = _vd.facts  # (fact tokens outside code fences, list of code fences); draft fences count as prose


def log(msg):
    try:
        ROOT.mkdir(parents=True, exist_ok=True)
        with LOG.open("a") as f:
            f.write("%s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    except Exception:
        pass


def sha(data):
    return hashlib.sha256(data if isinstance(data, bytes) else data.encode("utf-8", "surrogatepass")).hexdigest()


def norm(text):
    return re.sub(r"\s+", " ", text).strip()


# ---------- eligibility ----------

def git_root(path):
    """Nearest enclosing git work tree, or None. A repo rooted at $HOME (dotfiles) does not count."""
    d = Path(path).resolve().parent
    for p in [d] + list(d.parents):
        if (p / ".git").exists():
            return None if p == Path.home().resolve() else p
    return None


def _within(path, base):
    """True when path is under base. samefile, because macOS paths are case-insensitive (Repos vs repos)."""
    try:
        return any(os.path.samefile(str(d), base) for d in Path(path).parents)
    except OSError:
        return False


def notes_dir():
    """The notes folder as notes-sync.sh resolves it (its `where` mode prints "sync <repo>" or
    "off <folder>"), or None when it cannot say."""
    try:
        out = subprocess.run([str(HOOKS / "notes-sync.sh"), "where"], capture_output=True, text=True,
                             timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    return out.split(" ", 1)[1] if " " in out else None


def excluded_location(path):
    """Paths whose .md files never need the pass: this config repo, the notes folder, ~/.claude,
    scratchpads, changelogs, archives."""
    p = os.path.realpath(path)
    for base in (HOOKS.parent, notes_dir(), HOME / ".claude"):  # HOOKS.parent is the repo these hooks live in
        if not base:
            continue
        b = os.path.realpath(str(base))
        if os.path.normcase(p) == os.path.normcase(b) or _within(p, b):
            return True
    if (os.environ.get("VOICE_PASS_TEST") != "1"
            and re.search(r"^(/private)?/tmp/claude-[^/]+/.*/scratchpad(/|$)", p)):
        return True
    root = git_root(p)  # inside the repo only: a checkout under ~/Archive is not an archive
    return bool(EXEMPT_RE.search("/" + (os.path.relpath(p, root) if root else os.path.basename(p))))


def is_sibling(path):
    return path.endswith(".voice.md") or path.endswith(".voice.dropped.txt")


def sibling_paths(path):
    stem = path[:-3] if path.endswith(".md") else path
    return stem + ".voice.md", stem + ".voice.dropped.txt"


def prose_words(text):
    t = re.sub(r"\A---\n.*?\n---\n", "", text, flags=re.S)
    t = FENCE_RE.sub(" ", t)
    t = re.sub(r"<!--.*?-->", " ", t, flags=re.S)
    t = re.sub(r"`[^`\n]*`|https?://\S+|\]\([^)]*\)", " ", t)
    return len(re.findall(r"[A-Za-z][A-Za-z'’-]*", t))


def needs_file_pass(path, text):
    return (path.endswith(".md") and not is_sibling(path) and not excluded_location(path)
            and prose_words(text) >= MIN_WORDS)


def needs_text_pass(text):
    """Longer than three sentences or 60 words."""
    body = FENCE_RE.sub(" ", text)
    words = len(body.split())
    sentences = len(re.findall(r"[.!?]+(?=\s|$)", body))
    if body.strip() and not re.search(r"[.!?]\s*$", body.strip()):
        sentences += 1
    return words > 60 or sentences > 3


# ---------- markers ----------

def _marker(key):
    return MARKERS / key


def file_key(path):
    return sha(os.path.realpath(path))


def read_file_marker(path):
    try:
        return json.loads(_marker(file_key(path)).read_text())
    except Exception:
        return None


def write_file_marker(path, **fields):
    MARKERS.mkdir(parents=True, exist_ok=True)
    m = read_file_marker(path) or {}
    m.update(fields, path=os.path.realpath(path), updated=time.time())
    _marker(file_key(path)).write_text(json.dumps(m))
    return m


def file_marker_accepts(path, content_hash):
    m = read_file_marker(path)
    return bool(m) and content_hash in (m.get("content_hash"), m.get("sibling_hash"))


def record_text(text, check):
    MARKERS.mkdir(parents=True, exist_ok=True)
    _marker("text-" + sha(norm(text))).write_text(json.dumps({"check": check, "updated": time.time()}))


def text_marked(text):
    return _marker("text-" + sha(norm(text))).exists()


# ---------- the Sonnet pass ----------

def voice_profile():
    """The user's profile (~/.claude/voice-profile.md, seeded by bootstrap.sh), else the template,
    with <!-- --> comments stripped: they hold editing notes, not voice."""
    mine = HOME / ".claude" / "voice-profile.md"
    text = (mine if mine.is_file() else SKILL_REFS / "voice-profile.md").read_text()
    return re.sub(r"<!--.*?-->\n?", "", text, flags=re.S)


def build_prompt(text, channel):
    tpl = (SKILL_REFS / "voice-pass-prompt.md").read_text().split("\n---\n", 1)[1]
    for k, v in (("{{VOICE_PROFILE}}", voice_profile()),
                 ("{{CHANNEL}}", channel), ("{{OUTPUT_PATH}}", "")):
        tpl = tpl.replace(k, v)
    return tpl.replace("{{TEXT}}", text)


def parse_output(out):
    """-> (rewrite, dropped). Rewrite is the <rewrite> block if present, else everything before `Dropped:`."""
    m = re.search(r"(?m)^\s*\**Dropped:?\**:?", out)
    head, dropped = (out[:m.start()], out[m.end():]) if m else (out, "")
    r = re.search(r"<rewrite>\s*\n?(.*?)\n?\s*</rewrite>", head, re.S)
    rewrite = r.group(1) if r else head
    return rewrite.strip() + "\n", dropped.strip() or "none"


def run_sonnet(text, channel):
    """-> (rewrite, dropped) or None on any failure."""
    out = _vd.claude_p(build_prompt(text, channel), SYSTEM_PROMPT, MODEL, TIMEOUT)
    if out.returncode != 0 or not out.stdout.strip():
        log("claude -p rc=%s: %s" % (out.returncode, out.stderr[:300]))
        return None
    return parse_output(out.stdout)


# ---------- fact checks ----------

def _inline_code(text):
    return set(re.findall(r"`[^`\n]+`", FENCE_RE.sub(" ", text)))


def _headings(text):
    return [l.rstrip() for l in FENCE_RE.sub("", text).splitlines() if re.match(r"#{1,6}\s", l)]


def _links(text):
    body = FENCE_RE.sub("", text)
    return set(re.findall(r"\]\(\s*([^)\s]+)", body)) | set(re.findall(r"(?m)^\s*\[[^\]]+\]:\s*(\S+)", body))


def _front_matter(text):
    m = re.match(r"---\n.*?\n---\n", text, re.S)
    return m.group(0) if m else ""


def check_markdown(original, rewrite):
    """File pass: nothing new (facts, inline code, code fences), headings, link targets and front matter identical.
    -> list of failure reasons (empty = pass)."""
    fails = []
    known, ocode = facts(original, include_code=True)
    rf, rcode = facts(rewrite)
    new = sorted(rf - known)
    if new:
        fails.append("new facts: %s" % ", ".join(new[:8]))
    newcode = sorted(_inline_code(rewrite) - _inline_code(original) - {"`%s`" % k for k in known})
    if newcode:
        fails.append("new inline code: %s" % ", ".join(newcode[:8]))
    if any(block not in ocode for block in rcode):
        fails.append("a code fence was added or edited")
    if _headings(original) != _headings(rewrite):
        fails.append("headings differ")
    if _links(original) != _links(rewrite):
        fails.append("link targets differ")
    if _front_matter(original) != _front_matter(rewrite):
        fails.append("front matter differs")
    return fails


def check_text(original, rewrite):
    """Message pass, both ways: stricter than voice-display.py's check, which lets background facts drop.
    -> (new, dropped, code_ok)."""
    known, ocode = facts(original, include_code=True)
    of, _ = facts(original)
    rf, rcode = facts(rewrite)
    return sorted(rf - known), sorted(of - rf), sorted(ocode) == sorted(rcode)


def main(argv):
    args = argv[1:]
    channel = "GitLab comment"
    if "--channel" in args:
        i = args.index("--channel")
        channel = args[i + 1]
        del args[i:i + 2]
    if len(args) != 1:
        print(__doc__.strip().splitlines()[2], file=sys.stderr)
        return 64
    original = Path(args[0]).read_text()
    res = run_sonnet(original, channel)
    if not res:
        print("voice pass failed (see %s); the original was not marked." % LOG, file=sys.stderr)
        return 1
    rewrite, dropped = res
    new, gone, code_ok = check_text(original, rewrite)
    ok = not new and not gone and code_ok
    record_text(original, "original")
    if not new and code_ok:
        record_text(rewrite, "pass" if ok else "dropped-facts")
    sys.stdout.write(rewrite)
    print("\nDropped: %s" % dropped, file=sys.stderr)
    if ok:
        print("Fact check: pass. Either the original or this rewrite may be posted.", file=sys.stderr)
    else:
        bits = (["new: %s" % ", ".join(new[:8])] if new else []) + (
            ["dropped: %s" % ", ".join(gone[:8])] if gone else []) + ([] if code_ok else ["code fences differ"])
        print("Fact check: FAIL (%s). The original is marked%s. Restore anything the reader needs; text you "
              "edit afterwards needs its own pass." % ("; ".join(bits), "" if new or not code_ok
                                                       else " and so is the rewrite"), file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
