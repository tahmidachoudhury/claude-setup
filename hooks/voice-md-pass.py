#!/usr/bin/env python3
"""PostToolUse(Write|Edit) hook: run the Sonnet voice pass on outward-facing Markdown.

Fires on a .md file inside a git repo (a repo rooted at $HOME does not count; not this config repo, the
notes folder, ~/.claude, a scratchpad, a changelog or an archive) with at least 120 prose words. Writes the rewrite to
NAME.voice.md and Sonnet's Dropped list to NAME.voice.dropped.txt, runs the fact
check, records a marker in $TMPDIR/voice-pass/markers/ and exits 2 so Claude
reviews the result. voice-commit-guard.py later refuses to commit the file unless
the staged content matches the marker.

No second rewrite while the review is open or after adoption:
  - while NAME.voice.md exists, edits to NAME.md only refresh the marker;
  - content equal to the sibling (or to the sibling hash in the marker) is an adoption;
  - unchanged content within 10 minutes, or an edit touching under 10% of the words
    since the last pass, only refreshes the marker.
A later substantive edit, once the siblings are gone, runs the pass again.
VOICE_PASS_SKIP=1 skips the hook. Fails open: errors go to the log, exit 0.
"""
import difflib
import importlib.util
import json
import os
import sys
import time
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "voice_text_pass", str(Path(__file__).resolve().parent / "voice-text-pass.py"))
vp = importlib.util.module_from_spec(_spec)
try:
    _spec.loader.exec_module(vp)
except Exception:  # fail open
    sys.exit(0)

DEBOUNCE = 600
MINOR_RATIO = 0.10


def minor_edit(base, text):
    """True when under 10% of the base's words changed: max(inserted, deleted) words / base words."""
    if not base:
        return False
    a, b = base.split(), text.split()
    if not a:
        return False
    ins = dele = 0
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if op != "equal":
            dele += i2 - i1
            ins += j2 - j1
    return max(ins, dele) / len(a) < MINOR_RATIO


def main():
    if os.environ.get("VOICE_PASS_SKIP") == "1" or os.environ.get("VOICE_DISPLAY_INNER") == "1":
        return 0
    payload = json.loads(sys.stdin.buffer.read().decode("utf-8", errors="replace"))
    path = ((payload.get("tool_input") or {}).get("file_path")) or ""
    if not path.endswith(".md") or vp.is_sibling(path) or not os.path.isfile(path):
        return 0
    path = os.path.realpath(path)
    root = vp.git_root(path)
    if not root:
        return 0
    raw = Path(path).read_bytes()
    text = raw.decode("utf-8", errors="replace")
    if not vp.needs_file_pass(path, text):
        return 0
    h = vp.sha(raw)
    m = vp.read_file_marker(path)
    sib, dropped_path = vp.sibling_paths(path)

    if os.path.exists(sib):
        if Path(sib).read_bytes() == raw:
            vp.write_file_marker(path, content_hash=h, sibling_hash=h, state="adopted", base=text)
        else:
            vp.write_file_marker(path, content_hash=h, state="pending")
        return 0
    if m and h == m.get("sibling_hash"):
        vp.write_file_marker(path, content_hash=h, state="adopted", base=text)
        return 0
    if m and h == m.get("passed_hash") and time.time() - m.get("passed_at", 0) < DEBOUNCE:
        vp.write_file_marker(path, content_hash=h)
        return 0
    if m and minor_edit(m.get("base"), text):
        vp.write_file_marker(path, content_hash=h)
        return 0

    channel = "README or repo doc"
    res = vp.run_sonnet(text, channel)
    if not res:
        return 0
    rewrite, dropped = res
    Path(sib).write_text(rewrite)
    Path(dropped_path).write_text(dropped + "\n")
    fails = vp.check_markdown(text, rewrite)
    check = "pass" if not fails else "fail: " + "; ".join(fails)
    vp.write_file_marker(path, content_hash=h, passed_hash=h, passed_at=time.time(),
                         sibling_hash=vp.sha(rewrite), check=check, state="pending", base=text)
    adopt = ("The fact check passed, so adopt the sibling: make any restorations in the sibling, then Write "
             "its content over the original (Write, not cp, so the marker records it)."
             if not fails else
             "The fact check FAILED (%s), so keep the original and borrow from the sibling sentence by sentence "
             "only where every fact, name, number, path and qualifier is unchanged." % "; ".join(fails))
    print("Voice pass ran on %s (%s): rewrite in %s, Dropped list in %s. Fact check: %s.\n"
          "Review the Dropped list and restore anything the reader needs. %s Then delete both sibling "
          "files. Do not re-run anything: edits made while the sibling exists, and adopting it, only refresh "
          "the marker that voice-commit-guard checks at commit time."
          % (os.path.basename(path), channel, os.path.basename(sib), os.path.basename(dropped_path),
             check, adopt), file=sys.stderr)
    return 2


if __name__ == "__main__":
    try:
        rc = main()
    except Exception as e:
        vp.log("voice-md-pass error: %r" % e)
        rc = 0
    sys.exit(rc)
