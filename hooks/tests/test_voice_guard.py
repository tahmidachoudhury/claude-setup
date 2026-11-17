#!/usr/bin/env python3
"""Tests for voice-md-pass.py, voice-commit-guard.py and voice-text-pass.py.

    python3 tests/test_voice_guard.py      # summary + failures
    python3 tests/test_voice_guard.py -v   # every case

The Sonnet call is stubbed, so this runs offline in a few seconds. Markers, confirm
markers and the git repos live in a throwaway temp dir. Exits non-zero on any failure.
"""
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
from contextlib import redirect_stderr, redirect_stdout

HERE = os.path.dirname(os.path.abspath(__file__))
WORK = os.path.realpath(tempfile.mkdtemp(prefix="voice-guard-test-"))
os.environ["TMPDIR"] = WORK
os.environ["XDG_CACHE_HOME"] = os.path.join(WORK, "cache")
os.environ.pop("VOICE_PASS_SKIP", None)
os.environ.pop("CLAUDE_NOTES_DIR", None)


def load(name, fname):
    spec = importlib.util.spec_from_file_location(name, os.path.join(HERE, "..", fname))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


md = load("voice_md_pass", "voice-md-pass.py")
guard = load("voice_commit_guard", "voice-commit-guard.py")
CALLS = []


def fake_sonnet(text, channel):
    CALLS.append(channel)
    return text.replace("Moreover, ", "").replace("really ", ""), "none"


md.vp.run_sonnet = fake_sonnet
PROSE = ("Moreover, the nightly backup job copies the GitLab export to the immutable blob container and "
         "keeps it for thirty days. The restore runbook explains how to pull the newest export and rebuild "
         "a test instance from it. Run it really slowly on a quiet day. ") * 6  # ~250 words
SHORT = "A short note that needs no pass at all.\n"


def sh(args, cwd):
    return subprocess.run(args, cwd=cwd, capture_output=True, text=True, check=True)


def new_repo(name):
    d = os.path.join(WORK, name)
    os.makedirs(d)
    sh(["git", "init", "-q"], d)
    sh(["git", "config", "user.email", "t@example.com"], d)
    sh(["git", "config", "user.name", "t"], d)
    return d


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as fh:
        fh.write(text)


def run_md(path, tool="Write"):
    """-> (exit code, stderr) of the PostToolUse hook."""
    payload = {"tool_name": tool, "tool_input": {"file_path": path}}
    err = io.StringIO()
    sys.stdin = io.TextIOWrapper(io.BytesIO(json.dumps(payload).encode()))
    with redirect_stderr(err):
        rc = md.main()
    return rc, err.getvalue()


def run_guard(cmd, cwd):
    """-> True if the PreToolUse guard denied the command."""
    out = io.StringIO()
    sys.stdin = io.StringIO(json.dumps({"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": cwd}))
    with redirect_stdout(out):
        guard.main()
    return "deny" in out.getvalue()


RESULTS = []


def case(name, ok):
    RESULTS.append((name, bool(ok)))


def main():
    verbose = "-v" in sys.argv
    repo = new_repo("repo")
    doc = os.path.join(repo, "docs", "restore.md")
    write(doc, PROSE)
    sh(["git", "add", "-A"], repo)
    commit = "git commit -m 'Add restore page'"

    case("commit blocked without marker", run_guard(commit, repo))
    case("identical re-run of a blocked commit passes", not run_guard(commit, repo))
    case("git -C form is classified too", run_guard("git -C %s commit -m 'Add restore page.'" % repo, "/"))
    case("read-only: git log --grep commit", not run_guard("git log --grep 'commit'", repo))
    case("read-only: grep for git commit", not run_guard("grep -r 'git commit' .", repo))
    case("read-only: dry-run commit", not run_guard("git commit --dry-run -m x", repo))

    n = len(CALLS)
    rc, err = run_md(doc)
    sib, dropped = doc[:-3] + ".voice.md", doc[:-3] + ".voice.dropped.txt"
    case("md pass exits 2 and writes sibling + dropped list",
         rc == 2 and os.path.exists(sib) and os.path.exists(dropped) and len(CALLS) == n + 1)
    case("md pass picks the README channel", CALLS[-1] == "README or repo doc")
    case("md pass reports the fact check", "Fact check: pass" in err)
    case("commit blocked while the sibling is on disk", run_guard(commit + " -q", repo))

    n = len(CALLS)
    rc, _ = run_md(sib)
    case(".voice.md write is skipped", rc == 0 and len(CALLS) == n)
    write(doc, PROSE.replace("thirty days", "thirty-one days"))
    rc, _ = run_md(doc, "Edit")
    case("edit while review is open only refreshes the marker", rc == 0 and len(CALLS) == n)
    shutil.copy(sib, doc)
    rc, _ = run_md(doc)
    case("adopting the sibling does not trigger a second rewrite", rc == 0 and len(CALLS) == n)
    os.unlink(sib)
    os.unlink(dropped)
    sh(["git", "add", "-A"], repo)
    case("commit allowed with marker", not run_guard(commit + " -v", repo))

    rc, _ = run_md(doc)
    case("debounce: unchanged content is skipped", rc == 0 and len(CALLS) == n)
    with open(doc, "a") as fh:
        fh.write("\nOne more short sentence.\n")
    rc, _ = run_md(doc, "Edit")
    case("minor edit only refreshes the marker", rc == 0 and len(CALLS) == n)
    sh(["git", "add", "-A"], repo)
    case("commit after a minor edit passes", not run_guard(commit + " -s", repo))
    write(doc, PROSE.replace("backup", "snapshot").replace("restore", "recovery").replace("export", "dump")
          + "A whole new paragraph about something else entirely. " * 10)
    rc, _ = run_md(doc, "Edit")
    case("substantive edit runs the pass again", rc == 2 and len(CALLS) == n + 1)
    shutil.copy(doc[:-3] + ".voice.md", doc)  # adoption by cp: no hook fires
    os.unlink(doc[:-3] + ".voice.md")
    os.unlink(doc[:-3] + ".voice.dropped.txt")
    sh(["git", "add", "-A"], repo)
    case("adoption by cp is accepted via the sibling hash", not run_guard(commit + " --no-verify", repo))
    sh(["git", "commit", "-qm", "x"], repo)

    for rel in ("docs/changelog/2026-10.md", "docs/archive/old.md", "CHANGELOG.md", "short.md"):
        write(os.path.join(repo, rel), SHORT if rel == "short.md" else PROSE)
    sh(["git", "add", "-A"], repo)
    case("exempt paths and short files commit without a marker", not run_guard(commit, repo))
    sh(["git", "commit", "-qm", "y"], repo)

    write(os.path.join(repo, "notes.voice.md"), PROSE)
    sh(["git", "add", "-A"], repo)
    case("a staged .voice.md sibling blocks the commit", run_guard(commit + " -n", repo))
    sh(["git", "reset", "-q"], repo)
    os.unlink(os.path.join(repo, "notes.voice.md"))

    outside = os.path.join(WORK, "plain")
    write(os.path.join(outside, "x.md"), PROSE)
    n = len(CALLS)
    case("md outside a git repo is skipped", run_md(os.path.join(outside, "x.md"))[0] == 0 and len(CALLS) == n)
    os.environ["VOICE_PASS_SKIP"] = "1"
    write(os.path.join(repo, "skip.md"), PROSE)
    case("VOICE_PASS_SKIP=1 skips the pass", run_md(os.path.join(repo, "skip.md"))[0] == 0 and len(CALLS) == n)
    del os.environ["VOICE_PASS_SKIP"]
    notes = new_repo("notes")
    write(os.path.join(notes, "n.md"), PROSE)
    os.environ["CLAUDE_NOTES_DIR"] = notes
    case("md in the notes folder is skipped", run_md(os.path.join(notes, "n.md"))[0] == 0 and len(CALLS) == n)
    del os.environ["CLAUDE_NOTES_DIR"]

    archived = new_repo(os.path.join("Archive", "proj"))
    write(os.path.join(archived, "a.md"), PROSE)
    case("a repo checked out under an Archive folder still gets the pass",
         run_md(os.path.join(archived, "a.md"))[0] == 2 and len(CALLS) == n + 1)

    vp = guard.vp
    saved_home, saved_vp_home = os.environ["HOME"], vp.HOME
    os.environ["HOME"], vp.HOME = WORK, type(saved_vp_home)(WORK)
    yaml = os.path.join(WORK, ".claude", "workflow.yaml")
    write(yaml, 'gitlab:\r\n  host: x\r\nnotes_dir: "~/my notes"   # notes\r\n')
    case("notes_dir comes from a CRLF workflow.yaml", vp.notes_dir() == os.path.join(WORK, "my notes"))
    write(yaml, "notes_dir: $HOME/other notes\r\n")
    case("notes_dir expands $HOME", vp.notes_dir() == os.path.join(WORK, "other notes"))
    os.unlink(yaml)
    case("notes_dir defaults to ~/notes", vp.notes_dir() == os.path.join(WORK, "notes"))
    mine = os.path.join(WORK, ".claude", "voice-profile.md")
    write(mine, "# Mine\n<!-- editing notes\nover two lines -->\nShort and plain.\n")
    case("the user's voice profile wins, comments stripped", vp.voice_profile() == "# Mine\nShort and plain.\n")
    os.unlink(mine)
    case("the template is the fallback, comments stripped",
         "Voice profile" in vp.voice_profile() and "<!--" not in vp.voice_profile())
    os.environ["HOME"], vp.HOME = saved_home, saved_vp_home
    short_note = "Merged, thanks. Prod sync is tomorrow."
    long_note = ("I checked the restore on staging and it worked end to end. The export took three minutes. "
                 "The import took twelve. Two projects failed because of the batch size. I lowered it to 12 "
                 "and both went through on the retry.")
    case("glab note under the threshold passes", not run_guard('glab mr note 12 -m "%s"' % short_note, repo))
    case("glab note over the threshold is blocked", run_guard('glab mr note 13 -m "%s"' % long_note, repo))
    case("identical re-run of a blocked note passes", not run_guard('glab mr note 13 -m "%s"' % long_note, repo))
    body = os.path.join(WORK, "body.md")
    write(body, long_note + "\n")
    cmd = 'glab api projects/1/issues/5/notes -f body="$(cat %s)"' % body
    case("-f body=\"$(cat file)\" over the threshold is blocked", run_guard(cmd, repo))
    vp.record_text(long_note, "original")
    rewrite = ("Restore worked on staging. Export three minutes, import twelve. Two projects failed on batch "
               "size. At 12 they went through on the retry.")
    vp.record_text(rewrite, "pass")
    case("marked original passes (whitespace-normalised)",
         not run_guard('glab mr note 14 -m "%s"' % long_note.replace(". ", ".\n"), repo))
    case("marked rewrite passes", vp.needs_text_pass(rewrite)
         and not run_guard("glab issue note 9 -m '%s'" % rewrite, repo))
    mut = "glab api graphql -f query='mutation { createNote(input: {noteableId: \"gid://gitlab/Issue/1\", body: \"%s\"}) { errors } }'" % (
        long_note.replace("12", "13"))
    case("GraphQL mutation body over the threshold is blocked", run_guard(mut, repo))
    case("read-only glab api GET passes", not run_guard("glab api projects/1/merge_requests?state=opened", repo))
    case("read-only GraphQL query passes",
         not run_guard("glab api graphql -f query='query { project(fullPath: \"a/b\") { name } }'", repo))
    heredoc = "glab mr create -t 'Restore page' -d \"$(cat <<'EOF'\n%s\nEOF\n)\"" % long_note.replace("three", "four")
    case("heredoc MR description is blocked", run_guard(heredoc, repo))

    # 1: a git repo rooted at $HOME does not count
    home = new_repo("home")
    write(os.path.join(home, "notes", "n.md"), PROSE)
    real_home = os.environ.get("HOME")
    os.environ["HOME"] = home
    n = len(CALLS)
    case("md under a $HOME-rooted repo is skipped",
         run_md(os.path.join(home, "notes", "n.md"))[0] == 0 and len(CALLS) == n)
    nested = new_repo(os.path.join("home", "repos", "r"))
    write(os.path.join(nested, "r.md"), PROSE)
    rc, _ = run_md(os.path.join(nested, "r.md"))
    case("md in a real repo under $HOME still runs", rc == 2 and len(CALLS) == n + 1)

    # 2: ~ and $VAR directories resolve; unresolvable ones deny instead of failing open
    os.environ["HOME"] = WORK
    two = new_repo("two")
    write(os.path.join(two, "d.md"), PROSE)
    sh(["git", "add", "-A"], two)
    case("git -C ~/repo commit is checked", run_guard("git -C ~/two commit -m 'a'", "/"))
    case("cd ~/repo && git commit is checked", run_guard("cd ~/two && git commit -m 'b'", "/"))
    os.environ["WT"] = two
    case('git -C "$WT" commit is checked', run_guard('git -C "$WT" commit -m \'c\'', "/"))
    del os.environ["WT"]
    out = io.StringIO()
    sys.stdin = io.StringIO(json.dumps({"tool_name": "Bash", "tool_input": {
        "command": 'git -C "$NOPE_UNSET" commit -m d'}, "cwd": "/"}))
    with redirect_stdout(out):
        guard.main()
    case("unresolvable commit directory is denied with a reason",
         "deny" in out.getvalue() and "could not resolve the commit directory" in out.getvalue())
    os.environ["HOME"] = real_home
    sh(["git", "reset", "-q"], two)

    # 3: CRLF under text=auto: marker of the disk bytes is accepted while the working copy matches the index
    crlf = new_repo("crlf")
    write(os.path.join(crlf, ".gitattributes"), "* text=auto\n")
    cdoc = os.path.join(crlf, "c.md")
    with open(cdoc, "wb") as fh:
        fh.write(PROSE.replace(". ", ".\r\n").encode())
    run_md(cdoc)
    os.unlink(cdoc[:-3] + ".voice.md")
    os.unlink(cdoc[:-3] + ".voice.dropped.txt")
    sh(["git", "add", "-A"], crlf)
    case("CRLF file with a pass commits under text=auto", not run_guard("git commit -m 'crlf'", crlf))
    with open(cdoc, "ab") as fh:
        fh.write(b"Unstaged tail.\r\n")
    run_md(cdoc, "Edit")
    case("staged blob is checked when the working copy differs", run_guard("git commit -m 'crlf2'", crlf))

    # 4: pure renames and merge commits are not checked
    ren = new_repo("ren")
    write(os.path.join(ren, "a.md"), PROSE)
    sh(["git", "add", "-A"], ren)
    sh(["git", "commit", "-qm", "init"], ren)
    sh(["git", "mv", "a.md", "b.md"], ren)
    case("a pure rename commits without a marker", not run_guard("git commit -m 'rename'", ren))
    sh(["git", "commit", "-qm", "rename"], ren)
    sh(["git", "mv", "b.md", "c.md"], ren)
    with open(os.path.join(ren, "c.md"), "a") as fh:
        fh.write("One edited line.\n")
    sh(["git", "add", "-A"], ren)
    case("a rename with edits is still checked", run_guard("git commit -m 'rename2'", ren))
    head = sh(["git", "rev-parse", "HEAD"], ren).stdout
    write(os.path.join(ren, ".git", "MERGE_HEAD"), head)
    case("a merge commit (MERGE_HEAD present) is not checked", not run_guard("git commit -m 'merge'", ren))
    os.unlink(os.path.join(ren, ".git", "MERGE_HEAD"))

    # 5: changed words are max(inserted, deleted) / base words
    words = ("alpha bravo charlie delta echo foxtrot golf hotel india juliet " * 60).strip()  # 600 words
    tail = " " + " ".join("extra%d" % i for i in range(90))
    case("appending 90 words to 600 is not minor", not md.minor_edit(words, words + tail))
    case("appending 30 words to 600 is minor", md.minor_edit(words, words + tail[:len(" extra0") * 30]))
    case("replacing 70 of 600 words is not minor",
         not md.minor_edit(words, " ".join(["zz"] * 70 + words.split()[70:])))

    # 6: the debounce return refreshes content_hash
    deb = os.path.join(repo, "deb.md")
    write(deb, PROSE)
    run_md(deb)
    os.unlink(deb[:-3] + ".voice.md")
    os.unlink(deb[:-3] + ".voice.dropped.txt")
    write(deb, PROSE + "Small tail.\n")
    run_md(deb, "Edit")
    write(deb, PROSE)
    run_md(deb, "Edit")
    case("debounce leaves content_hash at the current content",
         vp.read_file_marker(deb)["content_hash"] == vp.sha(PROSE.encode()))
    sh(["git", "add", "deb.md"], repo)
    case("reverted file commits after the debounce return", not run_guard("git commit -m 'deb'", repo))
    sh(["git", "reset", "-q"], repo)

    orig = "## Restore\n\nSee [the runbook](https://x/runbook) and run `restore.sh` on 3 hosts.\n"
    case("fact check passes a pure cut", vp.check_markdown(orig, orig.replace(" on 3 hosts", "")) == [])
    case("fact check flags a new number", any("new facts" in f for f in vp.check_markdown(orig, orig.replace("3", "4"))))
    case("fact check flags a heading change", "headings differ" in vp.check_markdown(orig, orig.replace("## Restore", "## Recovery")))
    case("fact check flags a changed link", "link targets differ" in vp.check_markdown(orig, orig.replace("runbook)", "rb)")))
    case("parse_output splits rewrite and Dropped",
         vp.parse_output("<rewrite>\nHello.\n</rewrite>\n\nDropped:\n- a fact\n") == ("Hello.\n", "- a fact"))
    case("parse_output without tags", vp.parse_output("Hello.\n\nDropped: none\n") == ("Hello.\n", "none"))

    fails = [n for n, ok in RESULTS if not ok]
    if verbose:
        for n, ok in RESULTS:
            print("%s %s" % ("ok " if ok else "XX ", n))
    print("%d cases, %d failed" % (len(RESULTS), len(fails)))
    for n in fails:
        print("  FAILED: %s" % n)
    shutil.rmtree(WORK, ignore_errors=True)
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
