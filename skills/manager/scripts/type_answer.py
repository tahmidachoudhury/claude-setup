#!/usr/bin/env python3
"""Type an approved answer into a Claude session: the manager's one way to answer a
session's AskUserQuestion popup, permission prompt or prompt line. Run it as
type_answer.sh, one session per call.

  type_answer.sh board <ref> <decision id> <docs dir> [--image PATH ...]
      An answer the user gave on the Manager Board. <docs dir> holds the decision's docs
      as ArtifactData `get` saved them (out_dir): <id>.json, or for a popup with several
      tabs every tab's <base>-N.json. An answer with answer_images takes one --image per
      image, the file Artifact `read` saved it to, typed after the words. Sends nothing unless every doc reads status
      "answered", names <ref> as its workspace, was saved in the last 10 minutes, reads
      as the page writes an answer, and was never typed before (answered.log).
  type_answer.sh terminal <ref> <text>
  type_answer.sh terminal <ref> --tab "<question>" <answer> [--tab ...]
      An answer the user gave in the manager's terminal, so nothing on the board to check.
      <text> goes in at the prompt line. A popup or permission prompt takes one --tab per
      tab, in order: the question as the screen shows it, then the option's number,
      several numbers for a multi-select tab ("1,3"), or the user's own words ("text:3"
      types the words "3").

What it checks, whichever way it came:
  - The screen is in the state the answer is for: a popup answer needs the popup open on
    its first tab with nothing picked, a text answer needs the prompt line with no
    popup. Before every keypress it reads the screen again and stops with ABORT when the
    question, the options or the highlighted row is not the expected one.
  - Popup options are picked with the arrow keys and Enter, never their digit: a digit
    picks at once in one layout, only moves in another (option previews) and toggles in
    a third (multi-select), while arrows and Enter act the same in all three.
  - Before "Submit answers" it reads the review screen and checks every answer on it.
  - A prompt line holding real typed text is never overwritten (the space test: a grey
    prompt suggestion vanishes on the first keystroke, typed text stays).
  - Words go in on one line: a newline would act as Enter and send half the answer.
Exits 0 with SENT (or NOTHING, for a Hold or "Replied in cmux"), 1 with ABORT once a key
may have gone in, 2 with REFUSED before any key.

The board's store is reachable only through Claude's ArtifactData tool, so this script
cannot read the doc itself: it trusts the file the manager's read saved. The checks
above stop a stale, reused, mistyped or wrong-session answer, not a doc file forged on
this Mac.
"""
import argparse
import datetime
import glob
import hashlib
import json
import os
import re
import sys
import time

import board
from cmuxlib import cmux

STATE = os.path.dirname(board.TYPED_LOG)
ANSWERED_LOG = os.path.join(STATE, "answered.log")  # "<ISO time> <ref> <doc id>" per doc typed
FRESH = 600          # seconds: a saved doc older than this is a stale read
KINDS = ("recommended", "option", "own words", board.ELSEWHERE)
NOTHING = ("Hold", "Close the workspace")  # text card answers that type nothing
SCREEN_LINES = 60
STEP = 0.5           # seconds after a key, before the screen is read again
SCRUBBED = re.compile(r" \(option \d+\)$")  # a label the poster scrubbed ends so
CHECKBOX = re.compile(r"^\[([ ✔])\]\s+")
PREVIEW = re.compile(r"\s{2,}[│┌└].*$")  # an option's preview box, right of its label
QUOTED = re.compile(r"^ ?│ ?")  # a question that wraps has a rule down its left edge
TAB = re.compile(r"([☐☒✔])\s+(.+?)(?=\s{2,}[☐☒✔→]|\s*→|\s*$)")


class Abort(Exception):
    pass


def pause(s):
    time.sleep(s)


def norm(s):
    return " ".join((s or "").split())


def screen(ref, lines=SCREEN_LINES):
    return cmux("read-screen", "--workspace", ref, "--lines", str(lines)) or ""


def key(ref, name):
    cmux("send-key", "--workspace", ref, "--force", name)
    pause(STEP)


def send(ref, text, force=True):
    cmux("send", "--workspace", ref, *(["--force"] if force else []), text)


# ---------- reading an AskUserQuestion popup off the screen ----------

def parse_popup(text):
    """The AskUserQuestion popup at the foot of the screen, or None when there is none.
    A question tab: {screen: "question", tabs: [(mark, header)], submit, question,
    rows: [{n, label, checked, cursor}], action: {label, cursor} or None, preview}.
    The review tab: {screen: "review", tabs, answers: [(question, answer)], cursor}, the
    cursor the number of the highlighted row (1 is Submit answers)."""
    lines = [line.rstrip() for line in (text or "").splitlines()]
    while lines and (not lines[-1].strip() or lines[-1].lstrip().startswith("─")):
        lines.pop()  # blank lines, and the session's title rule below the popup
    if not lines:
        return None
    bar = next((i for i in range(len(lines) - 1, -1, -1)
                if re.match(r"^\s*(?:←\s+)?[☐☒]\s", lines[i])), None)
    if bar is None:
        return None
    tabs = TAB.findall(lines[bar].replace("←", " ").strip())
    pop = {"tabs": [(m, h.strip()) for m, h in tabs if m != "✔"], "submit": any(m == "✔" for m, _ in tabs)}
    body = [QUOTED.sub("", line) for line in lines[bar + 1:]]
    if any(line.strip() == "Ready to submit your answers?" for line in body):
        answers, q = [], None
        for line in body:
            s = line.strip()
            if s == "Ready to submit your answers?":
                break
            if s.startswith("●"):
                q = s[1:].strip()
            elif s.startswith("→") and q is not None:
                answers.append((q, s[1:].strip()))
                q = None
            elif q is not None and s:
                q += " " + s  # a long question wraps
            elif answers and s:
                answers[-1] = (answers[-1][0], answers[-1][1] + " " + s)  # and so does a long answer
        cursor = next((int(m.group(2)) for line in body if (m := board.OPTION.match(line)) and "❯" in m.group(1)), None)
        return {**pop, "screen": "review", "answers": answers, "cursor": cursor}
    if "Enter to select" not in lines[-1]:
        return None
    first = next((i for i, line in enumerate(body) if (m := board.OPTION.match(line)) and m.group(2) == "1"), None)
    if first is None:
        return None
    question = norm(" ".join(line for line in body[:first]))
    rows, action = [], None
    for line in body[first:]:
        if line.lstrip().startswith("─"):
            break
        m = board.OPTION.match(line)
        if m and int(m.group(2)) == len(rows) + 1:
            label = PREVIEW.sub("", m.group(3))
            box = CHECKBOX.match(label)
            rows.append({"n": len(rows) + 1, "label": norm(label[box.end():] if box else label),
                         "checked": (box.group(1) == "✔") if box else None, "cursor": "❯" in m.group(1)})
        elif line.replace("❯", "").strip() in ("Next", "Submit"):
            action = {"label": line.replace("❯", "").strip(), "cursor": "❯" in line}
    return {**pop, "screen": "question", "question": question, "rows": rows, "action": action,
            "preview": "n to add notes" in lines[-1]}


def same_question(want, got):
    """True when the screen's question is the expected one. A scrubbed [redacted] in the
    expected text stands for any text."""
    want, got = norm(want), norm(got)
    if "[redacted]" in want:
        pattern = ".*".join(re.escape(p) for p in want.split("[redacted]"))
        return re.fullmatch(pattern, got) is not None
    return want == got


def same_answer(want, got):
    """True when the review screen shows the expected answer. Both come off a screen, so
    a long one may be cut short on either side."""
    want, got = norm(want).rstrip("…"), norm(got).rstrip("…")
    return want == got or (min(len(want), len(got)) >= 20 and (want.startswith(got) or got.startswith(want)))


def flat(text):
    """TEXT on one line: a newline sent to a session is an Enter, so it would send the
    answer half typed."""
    return " ".join((text or "").split())


def same_label(want, got):
    """True when an option's label on screen is the expected one. A label the poster
    scrubbed (ends " (option N)") is checked by its number, not its text. A long label
    wraps, so the first line may be a prefix of it."""
    want, got = norm(want), norm(got)
    if SCRUBBED.search(want):
        return True
    return want == got or (len(got) >= 20 and want.startswith(got.rstrip("…")))


# ---------- answering a popup ----------

def popup_now(ref):
    return parse_popup(screen(ref))


def check_tab(ref, tab, k, total):
    """Read the screen and return the popup when it shows tab K's question as expected."""
    pop = popup_now(ref)
    if not pop or pop["screen"] != "question":
        raise Abort(f"tab {k}: expected the question \"{tab['question'][:80]}\", the popup is not showing it")
    if len(pop["tabs"]) != total:
        raise Abort(f"the popup has {len(pop['tabs'])} tabs, the answer has {total}")
    if not same_question(tab["question"], pop["question"]):
        raise Abort(f"tab {k}: the screen asks \"{pop['question'][:80]}\", expected \"{tab['question'][:80]}\"")
    opts = tab.get("options")
    if opts is not None:
        n = len(opts) + (0 if pop["preview"] else 1)  # plus Type something, which a preview layout lacks
        if len(pop["rows"]) != n or not all(same_label(o, r["label"]) for o, r in zip(opts, pop["rows"])):
            raise Abort(f"tab {k}: the options on screen ({', '.join(r['label'] for r in pop['rows'])[:120]}) "
                        f"are not the card's ({', '.join(opts)[:120]})")
    return pop


def move_to(ref, tab, k, total, target):
    """Move the highlight to row TARGET (a row number, or "action" for Next/Submit),
    one arrow key at a time, checking the question before each key."""
    order = None
    for _ in range(12):
        pop = check_tab(ref, tab, k, total)
        order = [r["n"] for r in pop["rows"]] + (["action"] if pop["action"] else [])
        at = next((r["n"] for r in pop["rows"] if r["cursor"]), "action" if pop["action"] and pop["action"]["cursor"] else None)
        if target not in order or at is None:
            raise Abort(f"tab {k}: no row {target} or no highlight on screen")
        if at == target:
            return pop
        key(ref, "down" if order.index(target) > order.index(at) else "up")
    raise Abort(f"tab {k}: the highlight never reached row {target}")


def answer_tab(ref, tab, k, total):
    """Answer one question tab. Returns the answer as the review screen shows it."""
    pop = check_tab(ref, tab, k, total)
    multi = any(r["checked"] is not None for r in pop["rows"])
    picks, text = tab.get("picks"), tab.get("text")
    if not multi and picks and len(picks) > 1 and tab.get("words"):
        picks, text = None, tab["words"]  # "A, B" in a single-select tab is the user's own words
    real = pop["rows"] if pop["preview"] else pop["rows"][:-1]  # without Type something
    opts = tab.get("options") or []
    label = lambda p: opts[p - 1] if p <= len(opts) and not SCRUBBED.search(opts[p - 1]) else real[p - 1]["label"]
    if picks and any(not 1 <= p <= len(real) for p in picks):
        raise Abort(f"tab {k}: no option {picks} among {len(real)}")
    if multi:
        if text is not None:
            raise Abort(f"tab {k}: own words in a multi-select tab are not typed by script; answer it in the session")
        if any(r["checked"] for r in pop["rows"]):
            raise Abort(f"tab {k}: boxes are already ticked on screen")
        for p in picks:
            move_to(ref, tab, k, total, p)
            key(ref, "enter")  # Enter toggles the box in a multi-select tab
            if not next(r for r in check_tab(ref, tab, k, total)["rows"] if r["n"] == p)["checked"]:
                raise Abort(f"tab {k}: option {p} did not tick")
        move_to(ref, tab, k, total, "action")
        key(ref, "enter")
        return ", ".join(label(p) for p in picks)
    if picks and len(picks) > 1:
        raise Abort(f"tab {k}: several options for a single-select tab")
    if text is not None:
        if pop["preview"]:
            raise Abort(f"tab {k}: this tab has option previews and no Type something row; answer it in the session")
        other, text = pop["rows"][-1]["n"], flat(text)
        move_to(ref, tab, k, total, other)
        send(ref, text)
        pause(1)
        got = next(r for r in check_tab(ref, tab, k, total)["rows"] if r["n"] == other)
        if not got["cursor"] or not got["label"] or not norm(text).startswith(got["label"].rstrip("…")):
            raise Abort(f"tab {k}: the Type something row reads \"{got['label'][:80]}\"")
        key(ref, "enter")
        return text
    move_to(ref, tab, k, total, picks[0])
    key(ref, "enter")
    return label(picks[0])


def answer_popup(ref, tabs):
    total = len(tabs)
    first = check_tab(ref, tabs[0], 1, total)
    if any(m == "☒" for m, _ in first["tabs"]):
        raise Abort("the popup already holds answers; answer the rest in the session")
    shown = []
    for k, tab in enumerate(tabs, 1):
        shown.append(answer_tab(ref, tab, k, total))
        pause(1)
    if not first["submit"]:
        pop = popup_now(ref)
        if pop:
            raise Abort("the popup is still open after its one answer")
        return
    pop = popup_now(ref)
    if not pop or pop["screen"] != "review":
        raise Abort("expected the review screen after the last tab")
    if len(pop["answers"]) != total or not all(
            same_question(t["question"], q) and same_answer(want, a)
            for t, (q, a), want in zip(tabs, pop["answers"], shown)):
        raise Abort("the review screen reads " + "; ".join(f"{q[:40]} -> {a[:40]}" for q, a in pop["answers"]))
    if pop["cursor"] != 1:
        raise Abort("the review screen's highlight is not on Submit answers")
    key(ref, "enter")
    pause(1)
    if popup_now(ref):
        raise Abort("the popup is still open after Submit answers")


# ---------- a permission prompt ----------

def prompt_key(perm):
    """What makes a permission prompt the same prompt: not its highlight, which a digit
    may only move."""
    return perm and (perm["header"], tuple(perm["what"]), perm["question"], tuple(perm["options"]))


def answer_permission(ref, tab, pick):
    """Press option PICK of the permission prompt on screen, once it reads as expected: a
    card's whole question (header, command and question, as board.ask_cards writes it),
    or from the terminal at least the question line."""
    perm = board.parse_permission(screen(ref))
    if not perm:
        raise Abort("expected a permission prompt, none is open")
    full = next(iter(board.ask_cards("", "", "", ("permission", "", perm, None)).values()))["question"]
    if not (same_question(tab["question"], full)
            or (tab.get("options") is None and norm(tab["question"]) == norm(perm["question"]))):
        raise Abort(f"the prompt reads \"{full[:120]}\", expected \"{tab['question'][:120]}\"")
    opts = tab.get("options")
    if opts is not None and (len(opts) != len(perm["options"])
                             or not all(same_label(o, p) for o, p in zip(opts, perm["options"]))):
        raise Abort(f"the prompt's options ({', '.join(perm['options'])[:120]}) are not the card's")
    if not 1 <= pick <= len(perm["options"]):
        raise Abort(f"no option {pick} among {len(perm['options'])}")
    send(ref, str(pick))  # a permission prompt takes the digit and confirms at once
    pause(1.5)
    after, before = screen(ref), prompt_key(perm)
    if prompt_key(board.parse_permission(after)) == before:
        if any((m := board.OPTION.match(line)) and "❯" in m.group(1) and m.group(2) == str(pick)
               for line in after.splitlines()):
            key(ref, "enter")
            pause(1)
        if prompt_key(board.parse_permission(screen(ref))) == before:
            raise Abort("the permission prompt is still open")
    return perm["options"][pick - 1]


# ---------- the prompt line ----------

def prompt_line(ref):
    rows = [line for line in screen(ref, 12).splitlines() if "❯" in line]
    return rows[-1].replace("❯", "", 1).strip() if rows else ""


def type_text(ref, text):
    """Type TEXT at the session's prompt line and press Enter. The old type_answer.sh, so
    the same checks: an empty prompt first (the space test), the typed line read back."""
    text = flat(text)
    shot = screen(ref)
    if parse_popup(shot) or board.parse_permission(shot):
        raise Abort("a popup or permission prompt is open; answer it by option, not at the prompt")
    if prompt_line(ref):
        # A grey prompt suggestion vanishes on the first keystroke and comes back on an
        # empty prompt; real typed text stays. Type a space, look, then remove it.
        send(ref, " ", force=False)
        pause(1)
        cur = prompt_line(ref)
        cmux("send-key", "--workspace", ref, "backspace")
        if cur:
            raise Abort(f"prompt holds real text: {cur}")
    send(ref, text, force=False)
    pause(2)
    got = prompt_line(ref)
    if not got:
        raise Abort("prompt unreadable after typing")
    if not (text.startswith(got) or got.startswith(text[:40])):
        raise Abort(f"typed line reads: {got}")
    cmux("send-key", "--workspace", ref, "enter")
    # One line per send (time, ref, sha1 of the text), so board.py can tell this prompt
    # from the user typing in the session themselves.
    log(board.TYPED_LOG, ref, hashlib.sha1(text.strip().encode()).hexdigest())


def log(path, ref, what):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with open(path, "a") as f:
        f.write(f"{stamp} {ref} {what}\n")


# ---------- the board's decision docs ----------

def saved_docs(folder):
    """{doc id: path} for the docs ArtifactData saved under FOLDER, at any depth."""
    return {os.path.basename(p)[:-5]: p for p in glob.glob(os.path.join(folder, "**", "*.json"), recursive=True)}


def typed_before():
    try:
        with open(ANSWERED_LOG) as f:
            return {parts[2] for parts in (line.split() for line in f) if len(parts) == 3}
    except OSError:
        return set()


def board_docs(ref, decision, folder):
    """[(doc id, doc)] for DECISION, every tab of it when it is one tab of a popup, in tab
    order. Raises Abort (as REFUSED) unless each passes the checks in the docstring."""
    files = saved_docs(folder)
    m = re.match(r"^(.*)-(\d+)$", decision)
    if m and f"{m.group(1)}-1" in files:
        ids, n = [], 1
        while f"{m.group(1)}-{n}" in files:
            ids.append(f"{m.group(1)}-{n}")
            n += 1
    else:
        ids = [decision]
    if decision not in ids:
        raise Abort(f"{decision}.json is not in {folder}")
    done, now, out, bad = typed_before(), time.time(), [], []
    for doc_id in ids:
        path = files.get(doc_id)
        if not path:
            bad.append(f"{doc_id}: no saved doc")
            continue
        try:
            with open(path) as f:
                doc = json.load(f)
        except (OSError, ValueError) as err:
            bad.append(f"{doc_id}: unreadable ({err})")
            continue
        if not isinstance(doc, dict):
            bad.append(f"{doc_id}: not a doc")
            continue
        opts = [o for o in doc.get("options") or [] if isinstance(o, str)]
        answer, kind = doc.get("answer"), doc.get("answer_kind")
        for broken, why in (
                (now - os.path.getmtime(path) > FRESH, "saved over 10 minutes ago; get it again"),
                (doc.get("status") != "answered", f"status is {doc.get('status')!r}, not 'answered'"),
                (doc.get("workspace") != ref, f"workspace is {doc.get('workspace')!r}, not {ref}"),
                (not isinstance(answer, str) or not answer.strip(), "no answer"),
                (kind not in KINDS, f"answer_kind {kind!r}"),
                (kind == "recommended" and answer != doc.get("will_type"), "a recommended answer that is not will_type"),
                (kind == "option" and answer not in opts, "an option answer that is not one of options"),
                (kind == board.ELSEWHERE and answer != board.ELSEWHERE_ANSWER, f"an {kind} answer that is not {board.ELSEWHERE_ANSWER!r}"),
                (kind == "own words" and doc.get("menu_only")
                 and not (doc["menu_only"] == "multi" and all(p.strip() in opts for p in answer.split(","))),
                 "own words for a menu-only tab, which takes only its options; answer it in the session"),
                (doc_id in done, "typed before (answered.log)")):
            if broken:
                bad.append(f"{doc_id}: {why}")
                break
        else:
            out.append((doc_id, doc))
    if bad:
        raise Abort("; ".join(bad))
    return out


def doc_answer(doc):
    """What an answered doc asks for: ("pick", [N]), ("text", words) or ("nothing", why)."""
    opts = [o for o in doc.get("options") or [] if isinstance(o, str)]
    answer, kind = doc["answer"], doc["answer_kind"]
    if doc.get("kind") == "text":
        if kind != "own words" and answer in NOTHING:
            return ("nothing", f"{answer} types nothing")
        return ("text", answer)
    if kind == "recommended":
        n = doc.get("will_type_index") or (opts.index(answer) + 1 if answer in opts else None)
        return ("pick", [n]) if n else ("text", answer)
    if kind == "option":
        return ("pick", [opts.index(answer) + 1])
    parts = [p.strip() for p in answer.split(",")]
    if len(parts) > 1 and all(p in opts for p in parts):
        return ("pick", [opts.index(p) + 1 for p in parts])  # several ticks, as "A, B"
    return ("text", answer)


def answer_board(ref, decision, folder, images=()):
    try:
        docs = board_docs(ref, decision, folder)
    except Abort as err:
        return refuse(ref, str(err))
    first = docs[0][1]
    replied = [d.get("answer_kind") == board.ELSEWHERE for _, d in docs]
    if any(replied):
        if not all(replied):
            return refuse(ref, f"some tabs read {board.ELSEWHERE_ANSWER!r} and some not; answer it in the session")
        return replied_in_cmux(ref, docs)
    wants = [doc_answer(d) for _, d in docs]
    # Images the user attached go in as file paths after the words (references/board.md).
    attached = [i for _, d in docs for i in d.get("answer_images") or []]
    if len(images) != len(attached):
        return refuse(ref, f"the answer has {len(attached)} images and {len(images)} --image paths were given")
    if [p for p in images if not os.path.isfile(p)]:
        return refuse(ref, "no such image file: " + ", ".join(p for p in images if not os.path.isfile(p)))
    if images:
        if len(docs) > 1 or wants[0][0] != "text":
            return refuse(ref, "images go in only with words at the prompt or a Type something row")
        wants[0] = ("text", wants[0][1] + " " + " ".join(images))
    if first.get("kind") == "text" or first.get("kind") == "permission" or "will_type_index" not in first:
        if len(docs) > 1:
            return refuse(ref, "several tabs on a card that is not a popup")
        how, what = wants[0]
        if how == "nothing":
            mark(ref, docs)
            print(f"NOTHING {ref}: {what}")
            return 0
        if first.get("kind") == "permission":
            tab = {"question": first.get("question") or "",
                   "options": [o for o in first.get("options") or [] if isinstance(o, str)]}
            return run(ref, docs, lambda: permission_then_text(ref, tab, how, what))
        if parse_popup(screen(ref)):
            return refuse(ref, "a popup is open, and this card is not a popup's")
        return run(ref, docs, lambda: type_text(ref, what if images else first["answer"]))
    tabs = []
    for (_, d), (how, what) in zip(docs, wants):
        tabs.append({"question": d.get("question") or "",
                     "options": [o for o in d.get("options") or [] if isinstance(o, str)],
                     "picks": what if how == "pick" else None, "text": what if how == "text" else None,
                     "words": d["answer"] if d["answer_kind"] == "own words" else None})
    return run(ref, docs, lambda: answer_popup(ref, tabs))


def replied_in_cmux(ref, docs):
    """The user answered in the session (the page's "Replied in cmux"): type nothing. A
    popup or permission card whose question the screen still shows is not answered, so
    it is refused for the manager to tell the user, and not logged."""
    shot, first = screen(ref), docs[0][1]
    pop = parse_popup(shot)
    perm = None if pop else board.parse_permission(shot)
    if first.get("kind") == "permission":
        full = perm and next(iter(board.ask_cards("", "", "", ("permission", "", perm, None)).values()))["question"]
        showing = bool(full) and same_question(first.get("question") or "", full)
    elif first.get("kind") != "text" and pop:
        asked = [q for q, _ in pop["answers"]] if pop["screen"] == "review" else [pop["question"]]
        # A question on the review screen may be cut short, as an answer may (same_answer).
        showing = any(same_answer(d.get("question") or "", q) for _, d in docs for q in asked)
    else:
        showing = False
    if showing:
        return refuse(ref, f"answered {board.ELSEWHERE_ANSWER!r}, but the session still shows this ask; type nothing and tell the user")
    mark(ref, docs)
    print(f"NOTHING {ref}: {board.ELSEWHERE_ANSWER}, answered in the session")
    return 0


def permission_then_text(ref, tab, how, what):
    """A permission card: press the option, or for own words pick No, then type them."""
    if how == "pick":
        answer_permission(ref, tab, what[0])
        return
    no = next((i for i, o in enumerate(tab["options"], 1) if o.lower().startswith("no")), None)
    if no is None:
        raise Abort("own words for a permission prompt with no No option")
    answer_permission(ref, tab, no)
    pause(2)
    type_text(ref, what)


def mark(ref, docs):
    for doc_id, _ in docs:
        log(ANSWERED_LOG, ref, doc_id)


def refuse(ref, why):
    print(f"REFUSED {ref}: {why}")
    return 2


def run(ref, docs, act):
    try:
        act()
    except Abort as err:
        print(f"ABORT {ref}: {err}")
        return 1
    mark(ref, docs)
    pause(5)
    tail = [line.strip() for line in screen(ref, 12).splitlines()
            if line.strip() and any(c in line for c in "●⏺✻❯")][-2:]
    print(f"SENT {ref}: {' '.join(tail)[:160]}")
    return 0


# ---------- the terminal path ----------

def answer_terminal(ref, text, tabs):
    if text is not None and tabs:
        return refuse(ref, "give the text or --tab answers, not both")
    if text is not None:
        return run(ref, [], lambda: type_text(ref, text))
    if not tabs:
        return refuse(ref, "nothing to type")
    plan = []
    for question, answer in tabs:
        nums = answer.replace(" ", "").split(",")
        picks = None if answer.startswith("text:") else \
            [int(n) for n in nums] if all(n.isdigit() for n in nums) else None
        plan.append({"question": question, "options": None, "picks": picks,
                     "text": None if picks else answer.removeprefix("text:")})
    shot = screen(ref)
    if not parse_popup(shot) and board.parse_permission(shot):
        if len(plan) != 1 or not plan[0]["picks"] or len(plan[0]["picks"]) != 1:
            return refuse(ref, "a permission prompt takes one --tab with one option number")
        return run(ref, [], lambda: answer_permission(ref, plan[0], plan[0]["picks"][0]))
    return run(ref, [], lambda: answer_popup(ref, plan))


def main(argv=None):
    ap = argparse.ArgumentParser(prog="type_answer.sh", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="mode", required=True)
    b = sub.add_parser("board", help="an answer from the Manager Board, checked against its decision doc")
    b.add_argument("ref")
    b.add_argument("decision")
    b.add_argument("docs_dir")
    b.add_argument("--image", action="append", default=[], metavar="PATH",
                   help="a file the answer's answer_images was saved to, one per image, in order")
    t = sub.add_parser("terminal", help="an answer the user gave in the manager's terminal")
    t.add_argument("ref")
    t.add_argument("text", nargs="?")
    t.add_argument("--tab", nargs=2, action="append", metavar=("QUESTION", "ANSWER"), default=[])
    a = ap.parse_args(argv)
    if not re.fullmatch(r"workspace:\d+", a.ref):
        return refuse(a.ref, "not a workspace ref (workspace:N)")
    if a.mode == "board":
        return answer_board(a.ref, a.decision, os.path.expanduser(a.docs_dir), a.image)
    return answer_terminal(a.ref, a.text, a.tab)


if __name__ == "__main__":
    sys.exit(main())
