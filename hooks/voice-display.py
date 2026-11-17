#!/usr/bin/env python3
"""MessageDisplay hook: rewrite each assistant chat message through Sonnet before it is shown.

Replace mode: streamed chunks are blanked, the whole message is buffered, and on the
final chunk Sonnet (via `claude -p`, so no API key) rewrites it with the chat brief in
~/.claude/claudish/chat-brief.txt.

The guard (check) is one-sided. A rewrite may drop background detail, but not what the user acts
on: URLs, commands, MR/issue/epic refs, questions asked of them, a closing "No ask." line, and
code fences. It may never add a fact. A rejected rewrite gets one retry that tells Sonnet what
it dropped or added. Fails open: any error, timeout, or a second rejection shows the original.
Each outcome is logged with lengths only, never message text.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

BUF_ROOT = Path(os.environ.get("TMPDIR", "/tmp")) / "voice-display"
BRIEF = Path.home() / ".claude" / "claudish" / "chat-brief.txt"
MODEL = os.environ.get("VOICE_DISPLAY_MODEL", "claude-sonnet-5-5")
MIN_CHARS = int(os.environ.get("VOICE_DISPLAY_MIN_CHARS", "240"))
TIMEOUT = int(os.environ.get("VOICE_DISPLAY_TIMEOUT", "75"))  # both Sonnet calls together
MIN_RETRY_SECS = 15
# The real binary, not a terminal's wrapper shim (cmux puts one first on PATH).
CLAUDE_BIN = os.environ.get("VOICE_CLAUDE_BIN") or shutil.which("claude", path=os.pathsep.join(
    d for d in os.environ.get("PATH", "").split(os.pathsep) if "cmux-cli-shims" not in d)) or "claude"
LOG = BUF_ROOT / "hook.log"
LIST_MARKER_RE = re.compile(r"(?m)^\s*\d+[.)]\s")
FACT_RE = re.compile(r"https?://[^\s)>`]+|[!#&]\d+|\d[\d.,:%/-]*|[A-Za-z0-9_.-]*/[A-Za-z0-9_./-]+")
URL_RE = re.compile(r"https?://[^\s)>`*\"']*[^\s)>`*\"'.,:;?!]")  # no trailing punctuation
REF_RE = re.compile(r"[!#&]\d+\b")  # !1955, #711, &1
FULL_REF_RE = re.compile(r"[\w./-]*[!#&]\d+\b")  # team&1, web#556
INLINE_RE = re.compile(r"`([^`\n]+)`")
NO_ASK_RE = re.compile(r"\W*No ask\.?\W*")


def log(msg):
    try:
        BUF_ROOT.mkdir(parents=True, exist_ok=True)
        with LOG.open("a") as f:
            f.write("%s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    except Exception:
        pass


def emit(text):
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "MessageDisplay", "displayContent": text}}))
    sys.exit(0)


DRAFT_INFOS = {"text", "draft", "teams", "email"}
FENCE_RE = re.compile(r"```([^\n`]*)\n?(.*?)```", re.S)


def split_fences(text):
    """-> (prose, code fences). A fence whose info string is text/draft/teams/email is a draft
    message for the user to paste: its body stays in the prose, so its facts are compared both ways."""
    code = []

    def sub(m):
        if m.group(1).strip().lower() in DRAFT_INFOS:
            return m.group(2)
        code.append(m.group(0))
        return ""
    return FENCE_RE.sub(sub, text), code


def facts(text, include_code=False):
    prose, code = split_fences(text)
    body = text if include_code else prose
    body = LIST_MARKER_RE.sub(" ", body)  # list numbering is layout, not a fact
    toks = {t.strip("`").rstrip(".,:;") for t in FACT_RE.findall(body)}
    return {t for t in toks if t}, code


def safe_id(v):
    return isinstance(v, str) and v and "/" not in v and ".." not in v


def sweep_old():
    cutoff = time.time() - 1800
    try:
        for sdir in BUF_ROOT.iterdir():
            if not sdir.is_dir():
                continue
            for mdir in sdir.iterdir():
                if mdir.is_dir() and mdir.stat().st_mtime < cutoff:
                    for p in mdir.glob("*"):
                        p.unlink()
                    mdir.rmdir()
            if not any(sdir.iterdir()):
                sdir.rmdir()
    except Exception:
        pass


def claude_p(text, system_prompt, model, timeout):
    """Headless Sonnet call shared by the voice hooks. No setting sources, so the inner session
    runs none of the user's hooks (notes-sync would otherwise commit and push mid-session)."""
    env = {k: v for k, v in os.environ.items() if k != "CLAUDECODE"}
    env["VOICE_DISPLAY_INNER"] = "1"
    with tempfile.TemporaryDirectory() as empty:
        return subprocess.run(
            [CLAUDE_BIN, "-p", "--model", model, "--output-format", "text",
             "--system-prompt", system_prompt, "--no-session-persistence", "--strict-mcp-config",
             "--tools", "", "--setting-sources", ""],
            input=text, capture_output=True, text=True, timeout=timeout, env=env, cwd=empty,
        )


def is_command(code):
    """An inline code span the user might run: several words (`git pull --rebase`) or a slash command."""
    return bool(re.search(r"\S\s+\S", code) or re.fullmatch(r"/[a-z][\w:-]*", code))


def must_keep(text):
    """What the user acts on, outside code fences: URLs, MR/issue/epic refs and commands."""
    prose, _ = split_fences(text)
    urls = set(URL_RE.findall(prose))
    cmds = {c for c in INLINE_RE.findall(prose) if is_command(c)}
    return urls, set(REF_RE.findall(prose)), cmds


def questions(text):
    prose, _ = split_fences(text)
    return URL_RE.sub(" ", INLINE_RE.sub(" ", prose)).count("?")


def ends_no_ask(text):
    lines = [l for l in text.splitlines() if l.strip()]
    return bool(lines) and bool(NO_ASK_RE.fullmatch(lines[-1]))


def check(original, rewrite):
    """-> (dropped, added, other problems). All empty means the rewrite may be shown."""
    urls, refs, cmds = must_keep(original)
    r_urls, r_refs, _ = must_keep(rewrite)
    dropped = sorted((urls - r_urls) | (refs - r_refs) | {"`%s`" % c for c in cmds if c not in rewrite})
    known, ocode = facts(original, include_code=True)
    rf, rcode = facts(rewrite)
    added = (rf - known - urls) | (set(FULL_REF_RE.findall(rewrite)) - set(FULL_REF_RE.findall(original)))
    added |= {"`%s`" % c for c in INLINE_RE.findall(split_fences(rewrite)[0]) if c not in original}
    other = []
    if sorted(ocode) != sorted(rcode):
        other.append("A code block was changed, added or removed; copy every code block from the original byte for byte")
    if questions(rewrite) < questions(original):
        other.append("The original asks the reader %d question(s); keep each one as a question" % questions(original))
    if ends_no_ask(original) and not ends_no_ask(rewrite):
        other.append('The original ends with a "No ask." line; keep it as the last line')
    return dropped, sorted(added), other


def retry_prompt(original, rejected, dropped, added, other):
    lines = []
    if dropped:
        lines.append("You dropped these, and the reader needs them: put each back exactly as written: " + ", ".join(dropped))
    if added:
        lines.append("You added these, and they are not in the original: remove them, or use the "
                     "original's exact wording: " + ", ".join(added))
    lines += [o + "." for o in other]
    return ("Your rewrite of the reply below was rejected. Write it again under the same rules, fixing only "
            "these problems:\n- " + "\n- ".join(lines) +
            "\n\n<original>\n%s\n</original>\n\n<rejected_rewrite>\n%s\n</rejected_rewrite>\n\n"
            "Output only the new rewrite of the original." % (original, rejected))


RETRY_NOTE = ("\n\nThis time the user message is not a reply to rewrite. It holds the reply in <original>, your "
              "rejected rewrite of it, and the problems to fix. Follow it: output only the corrected rewrite of the "
              "original, with no tags.")


def ask_sonnet(text, deadline, retry=False):
    """-> (rewrite or None, failure outcome or None)."""
    try:
        out = claude_p(text, BRIEF.read_text() + (RETRY_NOTE if retry else ""), MODEL,
                       max(1, deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
        return None, "timeout"
    text = out.stdout.strip()
    if out.returncode != 0 or not text or (retry and "<original>" in text):
        log("claude -p rc=%s: %s" % (out.returncode, out.stderr.strip()[:300]))
        return None, "error"
    return text, None


def rewrite(full):
    """-> the text to show. Logs one line: outcome (ok, retry-ok, guard-fail, timeout, error),
    the original and rewrite lengths in chars, seconds taken, and per-attempt guard counts."""
    start = time.monotonic()
    deadline = start + TIMEOUT
    attempts = []

    def done(outcome, text=None):
        log("outcome=%s chars=%d->%s secs=%.1f%s" % (
            outcome, len(full), len(text) if text else "-", time.monotonic() - start,
            "".join(" try%d=dropped:%d,added:%d,other:%d" % (i + 1, *a) for i, a in enumerate(attempts))))
        return text if outcome in ("ok", "retry-ok") else full

    text, fail = ask_sonnet(full, deadline)
    if fail:
        return done(fail)
    problems = check(full, text)
    if not any(problems):
        return done("ok", text)
    attempts.append(tuple(map(len, problems)))
    if deadline - time.monotonic() < max(MIN_RETRY_SECS, time.monotonic() - start):  # a retry takes as long again
        return done("guard-fail", text)
    text, fail = ask_sonnet(retry_prompt(full, text, *problems), deadline, retry=True)
    if fail:
        return done(fail)
    problems = check(full, text)
    if any(problems):
        attempts.append(tuple(map(len, problems)))
        return done("guard-fail", text)
    return done("retry-ok", text)


def main():
    if os.environ.get("VOICE_DISPLAY_INNER") == "1" or not BRIEF.exists():
        sys.exit(0)
    payload = json.loads(sys.stdin.buffer.read().decode("utf-8", errors="replace"))
    mid = payload.get("message_id")
    sid = payload.get("session_id") or "nosession"
    if not safe_id(mid) or not safe_id(sid):
        sys.exit(0)
    try:
        idx = int(payload.get("index") or 0)
    except (TypeError, ValueError):
        idx = 0
    final = payload.get("final") is True
    delta = payload.get("delta")
    if not isinstance(delta, str):
        delta = ""
    if final:
        sweep_old()
    mdir = BUF_ROOT / sid / mid
    if final and (mdir / "done").exists():
        emit(delta)
    mdir.mkdir(parents=True, exist_ok=True)
    (mdir / f"{idx:08d}.part").write_text(delta, errors="surrogatepass")
    if not final:
        if (mdir / "done").exists():
            emit(delta)
        emit("")
    global _full
    full = "".join(p.read_text(errors="surrogatepass") for p in sorted(mdir.glob("*.part")))
    _full = full
    try:
        for p in mdir.glob("*.part"):
            p.unlink()
        (mdir / "done").touch()
    except Exception:
        pass
    prose, _ = split_fences(full)
    if len(re.sub(r"\s", "", prose)) < MIN_CHARS:
        emit(full)
    try:
        text = rewrite(full)
    except Exception as e:
        log(f"outcome=error chars={len(full)}->- {type(e).__name__}: {str(e)[:200]}")
        text = None
    emit(text if text else full)


_full = None

if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as e:
        log(f"fatal: {e}")
        if _full is not None:
            emit(_full)
        sys.exit(0)
