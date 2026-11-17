#!/usr/bin/env python3
"""Tests for voice-display.py: the one-sided guard, the retry, fail-open and the outcome log.

    python3 tests/test_voice_display.py      # summary + failures
    python3 tests/test_voice_display.py -v   # every case

The Sonnet call is stubbed, so this runs offline. Exits non-zero on any failure.
"""
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
from contextlib import redirect_stdout

HERE = os.path.dirname(os.path.abspath(__file__))
WORK = os.path.realpath(tempfile.mkdtemp(prefix="voice-display-test-"))
os.environ["TMPDIR"] = WORK
os.environ.pop("VOICE_DISPLAY_INNER", None)

spec = importlib.util.spec_from_file_location("voice_display", os.path.join(HERE, "..", "voice-display.py"))
vd = importlib.util.module_from_spec(spec)
spec.loader.exec_module(vd)
vd.BRIEF = type(vd.BRIEF)(os.path.join(HERE, "..", "..", "claudish", "chat-brief.txt"))

REPLIES = []  # queued stub outputs: a string, or an exception to raise
PROMPTS = []
SYSTEMS = []


def fake_claude_p(text, system_prompt, model, timeout):
    PROMPTS.append(text)
    SYSTEMS.append(system_prompt)
    r = REPLIES.pop(0)
    if isinstance(r, Exception):
        raise r
    return subprocess.CompletedProcess([], 0 if r else 1, r, "")


vd.claude_p = fake_claude_p

ORIG = ("I checked the pipeline for !1955 and it passed after 14 minutes on runner 3. The prod ingress for "
        "webapp&1 uses the old Traefik annotation syntax, which still works. See https://gitlab.example.com/group/project/-/merge_requests/1955 "
        "and run `glab mr approve 1955` once Alice is happy. Should I merge it?\n\n```sh\nkubectl get ing\n```\n")
GOOD = ("!1955 passed. The webapp&1 ingress works. See https://gitlab.example.com/group/project/-/merge_requests/1955 and run "
        "`glab mr approve 1955` once Alice is happy. Should I merge it?\n\n```sh\nkubectl get ing\n```")


def run(*replies):
    REPLIES[:] = list(replies)
    PROMPTS.clear()
    SYSTEMS.clear()
    return vd.rewrite(ORIG)


def last_log():
    with open(vd.LOG) as f:
        return f.read().splitlines()[-1]


RESULTS = []


def case(name, ok):
    RESULTS.append((name, bool(ok)))


def hook(payload):
    out = io.StringIO()
    with redirect_stdout(out):
        try:
            vd.main()
        except SystemExit:
            pass
    return json.loads(out.getvalue())["hookSpecificOutput"]["displayContent"]


def main():
    verbose = "-v" in sys.argv
    check = vd.check

    case("background numbers may be dropped", not any(check(ORIG, GOOD)))
    case("dropping a URL is caught", check(ORIG, GOOD.replace("See https://gitlab.example.com/group/project/-/merge_requests/1955 and r", "R"))[0])
    case("dropping an MR ref is caught", "!1955" in check(ORIG, GOOD.replace("!1955 passed", "It passed"))[0])
    case("dropping an epic ref is caught", "&1" in check("Plan for webapp&1 is ready.", "The plan is ready.")[0])
    case("dropping a command is caught", "`glab mr approve 1955`" in check(ORIG, GOOD.replace(" and run `glab mr approve 1955`", ""))[0])
    case("dropping one-word inline code is allowed", not any(check("Set `ingressClassName` on it.", "Set the class on it.")))
    case("an added number is caught", "7" in check(ORIG, GOOD.replace("passed.", "passed in 7 minutes."))[1])
    case("a changed ref prefix is caught", "infra&1" in check("Plan for webapp&1 is ready.", "Plan for infra&1 is ready.")[1])
    case("added inline code is caught", "`rm -rf x`" in check(ORIG, GOOD + "Then `rm -rf x`.")[1])
    case("a changed code fence is caught", check(ORIG, GOOD.replace("get ing", "get ingress"))[2])
    case("a dropped question is caught", check(ORIG, GOOD.replace(" Should I merge it?", ""))[2])
    case("a dropped No ask line is caught", check("Done.\n\nNo ask.\n", "Done.\n")[2])
    case("a kept No ask line passes", not any(check("All done, nothing else.\n\nNo ask.\n", "Done.\n\nNo ask.\n")))
    case("a question mark in a URL is not a question",
         not any(check("See https://x.io/a?b=1 for it.", "See https://x.io/a?b=1.")))
    case("a question ending in a URL is still a question",
         check("Can you check https://x.io/a? It is fine.", "Check https://x.io/a.")[2])
    case("unbolding a URL is not a change", not any(check("See **https://x.io/a** now.", "See https://x.io/a.")))
    case("No ask must stay the last line", check("Done.\n\nNo ask.\n", "No ask.\n\nDone, run it.")[2])
    case("a slash command in inline code must stay", "`/mcp`" in check("Run `/mcp` to log in.", "Log in.")[0])
    draft = "Draft for Teams:\n```teams\nCan you approve !12 today? It is small.\n```\n"
    case("a draft fence may be rewritten", not any(check(draft, "```teams\nCan you approve !12 today?\n```\n")))
    case("a ref dropped from a draft fence is caught", check(draft, "```teams\nCan you approve it today?\n```\n")[0])

    case("ok on first pass", run(GOOD) == GOOD and "outcome=ok " in last_log() and len(PROMPTS) == 1)
    case("log has both lengths", "chars=%d->%d " % (len(ORIG), len(GOOD)) in last_log())
    bad = GOOD.replace("!1955 passed", "It passed")
    case("retry fixes a dropped ref", run(bad, GOOD) == GOOD and "outcome=retry-ok" in last_log())
    case("retry prompt names the dropped ref", "!1955" in PROMPTS[1] and "<original>" in PROMPTS[1])
    case("retry log counts the first try", "try1=dropped:1,added:0,other:0" in last_log())
    case("two rejections show the original", run(bad, bad) == ORIG and "outcome=guard-fail" in last_log())
    case("a timeout shows the original", run(subprocess.TimeoutExpired("claude", 1)) == ORIG
         and "outcome=timeout" in last_log())
    case("a retry timeout shows the original", run(bad, subprocess.TimeoutExpired("claude", 1)) == ORIG
         and "outcome=timeout" in last_log())
    case("a retry that echoes the scaffold is refused", run(bad, "<original>\n" + GOOD) == ORIG
         and "outcome=error" in last_log())
    case("the retry gets its own system prompt", vd.RETRY_NOTE not in SYSTEMS[0] and vd.RETRY_NOTE in SYSTEMS[1])
    case("a failed call shows the original", run("") == ORIG and "outcome=error" in last_log())
    vd.TIMEOUT = 5
    case("no retry without time left", run(bad) == ORIG and len(PROMPTS) == 1 and "outcome=guard-fail" in last_log())
    vd.TIMEOUT = 75
    with open(vd.LOG) as f:
        case("the log holds no message text", "Alice" not in f.read())

    sid, mid = "s1", "m1"
    sys.stdin = io.TextIOWrapper(io.BytesIO(json.dumps(
        {"session_id": sid, "message_id": mid, "index": 0, "delta": ORIG, "final": False}).encode()))
    case("a streamed chunk is blanked", hook(None) == "")
    REPLIES[:] = [RuntimeError("boom")]
    sys.stdin = io.TextIOWrapper(io.BytesIO(json.dumps(
        {"session_id": sid, "message_id": mid, "index": 1, "delta": "", "final": True}).encode()))
    case("an exception shows the original", hook(None) == ORIG and "outcome=error" in last_log())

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
