"""Tests for type_answer.py: a board answer goes in only with an answered decision doc for
that workspace, every popup layout is answered by arrows and Enter with the question
checked before each key, and the terminal path stays open but explicit. A fake session
stands in for cmux; its screens copy ones read from a live Claude Code popup."""
import io
import json
import os
import shutil
import tempfile
import textwrap
import time
import unittest
from unittest import mock

import fixtures
import board
import type_answer

REF = "workspace:12"
RULE = "─" * 60


class FakeSession:
    """A Claude session's screen as cmux shows it, reacting to keys as Claude Code does.
    `tabs`: [{question, options, multi, preview}], or None for the prompt line;
    `permission`: a permission prompt's options instead."""

    def __init__(self, tabs=None, permission=None, prompt="", suggestion="", command="touch x", digit_moves=False):
        self.tabs, self.permission, self.command, self.digit_moves = tabs, permission, command, digit_moves
        self.pcursor = 0
        self.prompt, self.suggestion = prompt, suggestion
        self.tab, self.cursor, self.review, self.closed = 0, 0, False, False
        self.picked = [None] * len(tabs or [])
        self.ticks = [set() for _ in tabs or []]
        self.other = [None] * len(tabs or [])
        self.sent, self.keys, self.submitted = [], [], []
        self.answered = None
        self.width = 200  # characters before a line wraps
        self.title = ""   # a named session shows its name in a rule below the popup

    # cmux
    def __call__(self, *args, **kw):
        cmd, rest = args[0], list(args[1:])
        assert rest[:2] == ["--workspace", REF], rest
        rest = rest[2:]
        if cmd == "read-screen":
            return self.render()
        force = "--force" in rest
        rest = [a for a in rest if a != "--force"]
        if cmd == "send-key":
            self.keys.append(rest[0])
            self.on_key(rest[0], force)
        elif cmd == "send":
            self.sent.append(rest[0])
            self.on_text(rest[0], force)
        return "OK"

    def open_popup(self):
        return self.tabs is not None and not self.closed

    def rows(self):
        t = self.tabs[self.tab]
        n = len(t["options"]) + (0 if t.get("preview") else 1)
        return list(range(n)) + (["action"] if t.get("multi") else [])

    def on_key(self, k, force):
        if self.permission is not None and not self.closed:
            assert force
            if k == "enter":
                self.answered, self.closed = self.pcursor + 1, True
            return
        if not self.open_popup():
            if k == "backspace":
                self.prompt = self.prompt[:-1]
            elif k == "enter":
                self.submitted.append(self.prompt)
                self.prompt = ""
            return
        assert force, "cmux refuses keys at a question without --force"
        if self.review:
            if k == "enter" and self.cursor == 0:
                self.closed = True
            return
        rows, t = self.rows(), self.tabs[self.tab]
        if k in ("down", "up"):
            self.cursor = max(0, min(len(rows) - 1, self.cursor + (1 if k == "down" else -1)))
        elif k == "enter":
            row = rows[self.cursor]
            if t.get("multi") and row != "action":
                self.ticks[self.tab] ^= {row}
            else:
                self.picked[self.tab] = row
                self.advance()

    def advance(self):
        self.cursor = 0
        if self.tab + 1 < len(self.tabs):
            self.tab += 1
        elif len(self.tabs) == 1 and not self.tabs[0].get("multi"):
            self.closed = True
        else:
            self.review = True

    def on_text(self, text, force):
        if self.permission is not None and not self.closed:
            assert force and text.isdigit()
            if self.digit_moves:  # some prompts only move the highlight on a digit
                self.pcursor = int(text) - 1
            else:
                self.answered, self.closed = int(text), True
            return
        if self.open_popup():
            assert force
            t = self.tabs[self.tab]
            if not t.get("preview") and self.rows()[self.cursor] == len(t["options"]):
                self.other[self.tab] = text
            return
        if self.suggestion and not self.prompt:
            self.suggestion = ""
        self.prompt += text

    # screens, in the layout a live popup showed
    def render(self):
        top = ["⏺ Earlier conversation", "  ☐ a task list line", "", RULE]
        if self.permission is not None and not self.closed:
            opts = ["  " + ("❯ " if i == self.pcursor else "  ") + f"{i + 1}. {o}" for i, o in enumerate(self.permission)]
            return "\n".join(top + [" Bash command", "", f"   {self.command}", "", " Do you want to proceed?"] + opts
                             + ["", " Esc to cancel · Tab to amend"])
        if not self.open_popup():
            assert "\n" not in self.prompt, "a newline sent to a session is an Enter"
            line = "❯\xa0" + (self.prompt or self.suggestion)
            return "\n".join(top[:2] + ["", "✻ Worked for 3s", RULE, line, RULE, "  [Opus] ctx 5%"])
        marks = ["☒" if (self.picked[i] is not None or self.ticks[i]) else "☐" for i in range(len(self.tabs))]
        multi_tab = len(self.tabs) > 1 or self.tabs[0].get("multi")
        bar = ("←  " if multi_tab else " ") + "  ".join(f"{m} Tab{i + 1}" for i, m in enumerate(marks)) \
            + ("  ✔ Submit  →" if multi_tab else " ")
        if self.review:
            body = ["", "Review your answers", ""]
            for i, t in enumerate(self.tabs):
                lines = textwrap.wrap(self.shown(i), self.width)  # Claude Code wraps at word ends
                body += self.question(t, " ● ", " │ ● ", " │   ") + [f"   → {lines[0]}"] + [f"     {line}" for line in lines[1:]]
            body += ["", "Ready to submit your answers?", "",
                     ("❯ " if self.cursor == 0 else "  ") + "1. Submit answers", "  2. Cancel"]
            return "\n".join(top + [bar] + body + self.foot())
        t, rows = self.tabs[self.tab], self.rows()
        body = [""] + self.question(t, "", "│ ", "│ ") + [""]
        for pos, row in enumerate(rows):
            mark = "❯ " if pos == self.cursor else "  "
            if row == "action":
                body.append(mark + "   " + ("Submit" if self.tab == len(self.tabs) - 1 else "Next"))
                continue
            label = t["options"][row] if row < len(t["options"]) else \
                (self.other[self.tab] or ("Type something" if t.get("multi") else "Type something."))
            box = ("[✔] " if row in self.ticks[self.tab] else "[ ] ") if t.get("multi") else ""
            side = "               │ preview text │" if t.get("preview") and pos == 0 else ""
            body.append(f"{mark}{row + 1}. {box}{textwrap.wrap(label, self.width)[0]}{side}")
            if not t.get("preview"):
                body.append("     description")
        body += [RULE, f"  {len(rows) + 1}. Chat about this", "",
                 "Enter to select · ↑/↓ to navigate" + (" · n to add notes" if t.get("preview") else "") + " · Esc to cancel"]
        return "\n".join(top + [bar] + body + self.foot())

    def question(self, t, plain, first, rest):
        """A tab's question as screen lines: one plain line, or wrapped with a rule down its
        left edge when it is too long for one."""
        lines = textwrap.wrap(t["question"], self.width)
        if len(lines) == 1:
            return [plain + lines[0]]
        return [first + lines[0]] + [rest + line for line in lines[1:]]

    def foot(self):
        return [RULE + f" {self.title} ─"] if self.title else []

    def shown(self, i):
        t = self.tabs[i]
        if t.get("multi"):
            return ", ".join(t["options"][r] for r in sorted(self.ticks[i]))
        row = self.picked[i]
        return t["options"][row] if row < len(t["options"]) else self.other[i]


COLOUR = {"question": "Which colour should the test use?", "options": ["Red", "Green", "Blue"]}
EXTRAS = {"question": "Which extras should the test include?", "options": ["Logs", "Metrics", "Traces"], "multi": True}
POST = {"question": "Which of these may I post, exactly as drafted above? (Order if all: create the issue and link "
                    "it to #734, then the comment with its number filled in, then the description PUT.)",
        "options": ["1. Create the follow-up issue", "2. Post the rulings comment on #734",
                    "3. Update #734's criteria 1, 5 and 7"]}
SIZE = {"question": "How big should the test be?", "options": ["Small", "Large"]}


def card(tab, answer, kind, **extra):
    """An answered popup card, as the poster writes it and the page answers it."""
    doc = {"workspace": REF, "question": tab["question"], "options": tab["options"],
           "recommendation": tab["options"][0], "will_type": tab["options"][0], "will_type_index": 1,
           "status": "answered", "answer": answer, "answer_kind": kind, "answered_at": "2026-10-27T11:00:00Z"}
    doc.update(extra)
    return doc



def text_card(answer, kind):
    """An answered plain-text card, as the poster writes it."""
    return {"workspace": REF, "kind": "text", "question": "finished its turn",
            "options": ["Carry on", "Hold", "Close the workspace"], "recommendation": "Hold", "will_type": "",
            "status": "answered", "answer": answer, "answer_kind": kind}

class Base(fixtures.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(dir=fixtures.ROOT)
        self.addCleanup(shutil.rmtree, self.dir, True)
        for path in (type_answer.ANSWERED_LOG, board.TYPED_LOG):
            self.addCleanup(lambda p=path: os.path.exists(p) and os.remove(p))
        p = mock.patch("type_answer.pause")
        p.start()
        self.addCleanup(p.stop)

    def save(self, doc_id, doc, age=0):
        folder = os.path.join(self.dir, "decisions")  # ArtifactData may nest under the out_dir
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, doc_id + ".json")
        with open(path, "w") as f:
            json.dump(doc, f)
        if age:
            os.utime(path, (time.time() - age, time.time() - age))

    def run_main(self, fake, *args):
        with mock.patch("type_answer.cmux", fake), mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            rc = type_answer.main(list(args))
        return rc, out.getvalue().strip()

    def board(self, fake, decision):
        return self.run_main(fake, "board", REF, decision, self.dir)

    def ledger(self):
        try:
            with open(type_answer.ANSWERED_LOG) as f:
                return [line.split()[2] for line in f]
        except OSError:
            return []


class BoardPopups(Base):
    def test_single_question_recommended_is_picked_by_arrows_and_enter(self):
        fake = FakeSession([dict(COLOUR)])
        self.save("12-qabc", card(COLOUR, "Red", "recommended"))
        rc, out = self.board(fake, "12-qabc")
        self.assertEqual(rc, 0, out)
        self.assertTrue(out.startswith("SENT workspace:12"))
        self.assertEqual(fake.picked, [0])
        self.assertTrue(fake.closed)
        self.assertEqual(fake.sent, [], "no digit is ever sent to a popup")
        self.assertEqual(self.ledger(), ["12-qabc"])

    def test_option_answer_moves_the_highlight_to_it(self):
        fake = FakeSession([dict(COLOUR)])
        self.save("12-qabc", card(COLOUR, "Blue", "option"))
        rc, out = self.board(fake, "12-qabc")
        self.assertEqual(rc, 0, out)
        self.assertEqual(fake.keys, ["down", "down", "enter"])
        self.assertEqual(fake.picked, [2])

    def test_three_tabs_with_a_multi_select_then_the_review_screen(self):
        fake = FakeSession([dict(COLOUR), dict(EXTRAS), dict(SIZE)])
        self.save("12-qabc-1", card(COLOUR, "Green", "option"))
        self.save("12-qabc-2", card(EXTRAS, "Logs, Traces", "own words"))
        self.save("12-qabc-3", card(SIZE, "Large", "option"))
        rc, out = self.board(fake, "12-qabc-2")  # any tab's id names the whole popup
        self.assertEqual(rc, 0, out)
        self.assertEqual(fake.picked, [1, "action", 1])
        self.assertEqual(fake.ticks[1], {0, 2})
        self.assertTrue(fake.closed)
        self.assertEqual(sorted(self.ledger()), ["12-qabc-1", "12-qabc-2", "12-qabc-3"])

    def test_one_multi_select_question_gets_its_review_too(self):
        fake = FakeSession([dict(EXTRAS)])
        self.save("12-qabc", card(EXTRAS, "Metrics", "option"))
        rc, out = self.board(fake, "12-qabc")
        self.assertEqual(rc, 0, out)
        self.assertEqual(fake.ticks[0], {1})
        self.assertTrue(fake.closed)

    def test_own_words_go_in_the_type_something_row(self):
        fake = FakeSession([dict(COLOUR)])
        self.save("12-qabc", card(COLOUR, "Purple, please", "own words"))
        rc, out = self.board(fake, "12-qabc")
        self.assertEqual(rc, 0, out)
        self.assertEqual(fake.other, ["Purple, please"])
        self.assertEqual(fake.picked, [3])

    def test_previews_pick_by_arrows_but_refuse_own_words(self):
        tab = {**COLOUR, "preview": True}
        fake = FakeSession([dict(tab)])
        self.save("12-qabc", card(COLOUR, "Green", "option"))
        rc, out = self.board(fake, "12-qabc")
        self.assertEqual(rc, 0, out)
        self.assertEqual(fake.picked, [1])
        fake = FakeSession([dict(tab)])
        self.save("12-qdef", card(COLOUR, "my words", "own words"))
        rc, out = self.board(fake, "12-qdef")
        self.assertEqual(rc, 1)
        self.assertIn("no Type something row", out)
        self.assertEqual(fake.keys, [])

    def test_a_different_question_on_screen_aborts_before_any_key(self):
        fake = FakeSession([{**COLOUR, "question": "Which colour should prod use?"}])
        self.save("12-qabc", card(COLOUR, "Red", "recommended"))
        rc, out = self.board(fake, "12-qabc")
        self.assertEqual(rc, 1)
        self.assertIn("the screen asks", out)
        self.assertEqual((fake.keys, fake.sent), ([], []))
        self.assertEqual(self.ledger(), [])

    def test_different_options_on_screen_abort(self):
        fake = FakeSession([{**COLOUR, "options": ["Red", "Amber", "Blue"]}])
        self.save("12-qabc", card(COLOUR, "Blue", "option"))
        rc, out = self.board(fake, "12-qabc")
        self.assertEqual(rc, 1)
        self.assertIn("are not the card's", out)
        self.assertEqual(fake.keys, [])

    def test_a_popup_partly_answered_in_the_session_is_left_alone(self):
        fake = FakeSession([dict(COLOUR), dict(SIZE)])
        fake.picked[1] = 0  # the user answered tab 2 there, then went back
        self.save("12-qabc-1", card(COLOUR, "Red", "option"))
        self.save("12-qabc-2", card(SIZE, "Small", "option"))
        rc, out = self.board(fake, "12-qabc-1")
        self.assertEqual(rc, 1)
        self.assertIn("already holds answers", out)
        self.assertEqual(fake.keys, [])

    def test_a_scrubbed_label_is_matched_by_its_number(self):
        tab = {"question": "Which token goes in [redacted]?", "options": ["Use [redacted] (option 1)", "Skip"]}
        fake = FakeSession([{"question": "Which token goes in vault-x?", "options": ["Use abc123", "Skip"]}])
        self.save("12-qabc", card(tab, "Use [redacted] (option 1)", "recommended"))
        rc, out = self.board(fake, "12-qabc")
        self.assertEqual(rc, 0, out)
        self.assertEqual(fake.picked, [0])

    def test_a_tick_that_does_not_land_aborts(self):
        fake = FakeSession([dict(EXTRAS)])
        fake.on_key = lambda k, force: None  # the session ignores keys
        self.save("12-qabc", card(EXTRAS, "Logs", "option"))
        rc, out = self.board(fake, "12-qabc")
        self.assertEqual(rc, 1)
        self.assertIn("did not tick", out)
        self.assertEqual(self.ledger(), [])


class ReviewFixes(Base):
    def test_long_labels_wrap_on_the_tabs_and_the_review_screen(self):
        long = "Roll back the release on staging and keep production as it is today"
        tab = {"question": "What should happen next?", "options": [long, "Wait"]}
        fake = FakeSession([dict(tab), dict(SIZE)])
        fake.width = 30
        self.save("12-qabc-1", card(tab, long, "recommended"))
        self.save("12-qabc-2", card(SIZE, "Large", "option"))
        rc, out = self.board(fake, "12-qabc-1")
        self.assertEqual(rc, 0, out)
        self.assertTrue(fake.closed)

    def test_a_wrapped_question_in_a_named_session(self):
        # 27 Oct 2026: a long question wraps with a rule down its left edge, and a named
        # session shows a title rule below the popup. Both made the popup unreadable.
        tab = {"question": POST["question"], "options": POST["options"], "multi": True}
        fake = FakeSession([tab])
        fake.width, fake.title = 140, "team-board#734 cluster-a off ingress-nginx"
        self.save("12-qabc", card(tab, tab["options"][0], "recommended"))
        rc, out = self.board(fake, "12-qabc")
        self.assertEqual(rc, 0, out)
        self.assertEqual(fake.ticks, [{0}])
        self.assertTrue(fake.closed)

    def test_comma_words_on_a_single_select_tab_are_own_words(self):
        tab = {"question": "Which one?", "options": ["Logs", "Traces"]}
        fake = FakeSession([dict(tab)])
        self.save("12-qabc", card(tab, "Logs, Traces", "own words"))
        rc, out = self.board(fake, "12-qabc")
        self.assertEqual(rc, 0, out)
        self.assertEqual(fake.other, ["Logs, Traces"])

    def test_newlines_in_an_answer_go_in_on_one_line(self):
        fake = FakeSession()
        self.save("12-tabc", text_card("First do this.\n\nThen that.", "own words"))
        rc, out = self.board(fake, "12-tabc")
        self.assertEqual(rc, 0, out)
        self.assertEqual(fake.submitted, ["First do this. Then that."])

    def test_images_go_in_as_paths_after_the_words(self):
        img = os.path.join(self.dir, "shot.png")
        open(img, "w").close()
        doc = text_card("See the error", "own words")
        self.save("12-tabc", {**doc, "answer_images": ["a" * 32]})
        rc, out = self.board(FakeSession(), "12-tabc")
        self.assertEqual(rc, 2, "an answer with an image needs its --image path")
        fake = FakeSession()
        rc, out = self.run_main(fake, "board", REF, "12-tabc", self.dir, "--image", img)
        self.assertEqual(rc, 0, out)
        self.assertEqual(fake.submitted, ["See the error " + img])

    def test_a_permission_card_for_another_command_aborts(self):
        opts = ["Yes", "No"]
        fake = FakeSession(permission=opts, command="rm -rf build")
        self.save("12-pabc", {"workspace": REF, "kind": "permission", "question": "Bash command: touch x. Do you want to proceed?",
                              "options": opts, "will_type": "Yes", "will_type_index": 1, "status": "answered",
                              "answer": "Yes", "answer_kind": "recommended"})
        rc, out = self.board(fake, "12-pabc")
        self.assertEqual(rc, 1)
        self.assertIsNone(fake.answered)
        self.assertEqual(fake.sent, [])

    def test_a_digit_that_only_moves_the_highlight_gets_an_enter(self):
        fake = FakeSession(permission=["Yes", "No"], digit_moves=True)
        rc, out = self.run_main(fake, "terminal", REF, "--tab", "Do you want to proceed?", "2")
        self.assertEqual(rc, 0, out)
        self.assertEqual(fake.answered, 2)

    def test_terminal_words_that_are_a_number(self):
        fake = FakeSession([dict(COLOUR)])
        rc, out = self.run_main(fake, "terminal", REF, "--tab", COLOUR["question"], "text:3")
        self.assertEqual(rc, 0, out)
        self.assertEqual(fake.other, ["3"])


class BoardRefusals(Base):
    def refused(self, docs, decision="12-qabc"):
        fake = FakeSession([dict(COLOUR)])
        for doc_id, doc, *age in docs:
            self.save(doc_id, doc, *age)
        rc, out = self.board(fake, decision)
        self.assertEqual(rc, 2, out)
        self.assertTrue(out.startswith("REFUSED workspace:12"), out)
        self.assertEqual((fake.keys, fake.sent), ([], []))
        return out

    def test_an_open_card_is_no_answer(self):
        self.assertIn("status is 'open'", self.refused([("12-qabc", card(COLOUR, "Red", "recommended", status="open"))]))

    def test_a_done_card_is_no_answer(self):
        self.assertIn("status is 'done'", self.refused([("12-qabc", card(COLOUR, "Red", "recommended", status="done"))]))

    def test_another_workspace_is_refused(self):
        out = self.refused([("12-qabc", card(COLOUR, "Red", "recommended", workspace="workspace:13"))])
        self.assertIn("not workspace:12", out)

    def test_a_stale_read_is_refused(self):
        self.assertIn("over 10 minutes", self.refused([("12-qabc", card(COLOUR, "Red", "recommended"), 700)]))

    def test_a_missing_doc_is_refused(self):
        self.assertIn("12-qabc: no saved doc", self.refused([("12-qother", card(COLOUR, "Red", "recommended"))]))

    def test_every_tab_must_be_answered(self):
        out = self.refused([("12-qabc-1", card(COLOUR, "Red", "option")),
                            ("12-qabc-2", card(SIZE, "Small", "option", status="open"))], "12-qabc-1")
        self.assertIn("12-qabc-2: status is 'open'", out)

    def test_an_answer_the_page_would_not_write_is_refused(self):
        self.assertIn("not will_type", self.refused([("12-qabc", card(COLOUR, "Blue", "recommended"))]))
        self.assertIn("not one of options", self.refused([("12-qdef", card(COLOUR, "Mauve", "option"))], "12-qdef"))

    def test_a_decision_is_typed_once(self):
        fake = FakeSession([dict(COLOUR)])
        self.save("12-qabc", card(COLOUR, "Red", "recommended"))
        self.assertEqual(self.board(fake, "12-qabc")[0], 0)
        self.assertIn("typed before", self.refused([("12-qabc", card(COLOUR, "Red", "recommended"))]))

    def test_not_a_workspace_ref(self):
        rc, out = self.run_main(FakeSession(), "board", "workspace:12 && rm -rf x", "12-qabc", self.dir)
        self.assertEqual(rc, 2)

    def test_a_mode_is_required(self):
        with mock.patch("sys.stderr", new_callable=io.StringIO), self.assertRaises(SystemExit):
            type_answer.main([REF, "hello"])


class BoardOtherCards(Base):
    def test_permission_card_presses_the_option_number(self):
        opts = ["Yes", "Yes, and always allow access to /tmp from this project", "No"]
        fake = FakeSession(permission=opts)
        self.save("12-pabc", {"workspace": REF, "kind": "permission", "question": "Bash command: touch x. Do you want to proceed?",
                              "options": opts, "will_type": "Yes", "will_type_index": 1, "status": "answered",
                              "answer": "Yes", "answer_kind": "recommended"})
        rc, out = self.board(fake, "12-pabc")
        self.assertEqual(rc, 0, out)
        self.assertEqual(fake.answered, 1)

    def test_permission_card_with_other_options_aborts(self):
        fake = FakeSession(permission=["Yes", "No"])
        self.save("12-pabc", {"workspace": REF, "kind": "permission", "question": "Bash command: touch x. Do you want to proceed?",
                              "options": ["Yes", "Yes, always", "No"], "will_type": "Yes", "will_type_index": 1,
                              "status": "answered", "answer": "No", "answer_kind": "option"})
        rc, out = self.board(fake, "12-pabc")
        self.assertEqual(rc, 1)
        self.assertIsNone(fake.answered)

    def test_hold_types_nothing(self):
        fake = FakeSession()
        self.save("12-tabc", text_card("Hold", "option"))
        rc, out = self.board(fake, "12-tabc")
        self.assertEqual((rc, out), (0, "NOTHING workspace:12: Hold types nothing"))
        self.assertEqual((fake.keys, fake.sent), ([], []))
        self.assertEqual(self.ledger(), ["12-tabc"])

    def test_text_card_own_words_are_typed_at_the_prompt_and_logged(self):
        fake = FakeSession()
        self.save("12-tabc", text_card("Rebase on main, then carry on", "own words"))
        rc, out = self.board(fake, "12-tabc")
        self.assertEqual(rc, 0, out)
        self.assertEqual(fake.submitted, ["Rebase on main, then carry on"])
        with open(board.TYPED_LOG) as f:
            self.assertIn(REF, f.read())

    def test_text_card_is_not_typed_into_an_open_popup(self):
        fake = FakeSession([dict(COLOUR)])
        self.save("12-tabc", text_card("Carry on", "option"))
        rc, out = self.board(fake, "12-tabc")
        self.assertEqual(rc, 2)
        self.assertEqual((fake.keys, fake.sent), ([], []))

    def test_a_popup_card_whose_popup_is_gone_aborts(self):
        fake = FakeSession()
        self.save("12-qabc", card(COLOUR, "Red", "recommended"))
        rc, out = self.board(fake, "12-qabc")
        self.assertEqual(rc, 1)
        self.assertEqual((fake.keys, fake.sent), ([], []))


class MenuOnly(Base):
    def test_own_words_for_a_menu_only_tab_are_refused_before_any_key(self):
        fake = FakeSession([dict(COLOUR), dict(SIZE)])
        self.save("12-qabc-1", card(COLOUR, "Red", "option"))
        self.save("12-qabc-2", card(SIZE, "Small, Large", "own words", menu_only="preview"))
        rc, out = self.board(fake, "12-qabc-1")
        self.assertEqual(rc, 2, out)
        self.assertIn("menu-only", out)
        self.assertEqual((fake.keys, fake.sent), ([], []))

    def test_options_joined_are_ticks_in_a_multi_select_tab(self):
        self.save("12-qabc", card(EXTRAS, "Logs, Traces", "own words", menu_only="multi"))
        self.assertEqual(type_answer.board_docs(REF, "12-qabc", self.dir)[0][0], "12-qabc")


class RepliedInCmux(Base):
    """The page's "Replied in cmux": the user answered in the session, so nothing is typed."""
    def replied(self, doc):
        return dict(doc, answer=board.ELSEWHERE_ANSWER, answer_kind=board.ELSEWHERE)

    def test_a_popup_answered_in_the_session_types_nothing(self):
        fake = FakeSession()
        self.save("12-qabc-1", self.replied(card(COLOUR, "", "")))
        self.save("12-qabc-2", self.replied(card(SIZE, "", "")))
        rc, out = self.board(fake, "12-qabc-1")
        self.assertEqual((rc, out), (0, "NOTHING workspace:12: Replied in cmux, answered in the session"))
        self.assertEqual((fake.keys, fake.sent), ([], []))
        self.assertEqual(self.ledger(), ["12-qabc-1", "12-qabc-2"])

    def test_a_popup_still_showing_its_question_is_refused(self):
        fake = FakeSession([dict(COLOUR)])
        self.save("12-qabc", self.replied(card(COLOUR, "", "")))
        rc, out = self.board(fake, "12-qabc")
        self.assertEqual(rc, 2, out)
        self.assertIn("still shows this ask", out)
        self.assertEqual((fake.keys, fake.sent, self.ledger()), ([], [], []))

    def test_another_popup_on_screen_is_not_this_ask(self):
        fake = FakeSession([dict(SIZE)])
        self.save("12-qabc", self.replied(card(COLOUR, "", "")))
        rc, out = self.board(fake, "12-qabc")
        self.assertEqual(rc, 0, out)
        self.assertTrue(out.startswith("NOTHING"))
        self.assertEqual((fake.keys, fake.sent), ([], []))

    def test_a_permission_prompt_still_open_is_refused(self):
        opts = ["Yes", "No"]
        fake = FakeSession(permission=opts)
        perm = board.parse_permission(fake.render())
        question = next(iter(board.ask_cards("", "", "", ("permission", "", perm, None)).values()))["question"]
        self.save("12-pabc", {"workspace": REF, "kind": "permission", "question": question, "options": opts,
                              "will_type": "Yes", "will_type_index": 1, "status": "answered",
                              "answer": board.ELSEWHERE_ANSWER, "answer_kind": board.ELSEWHERE})
        rc, out = self.board(fake, "12-pabc")
        self.assertEqual(rc, 2, out)
        self.assertIsNone(fake.answered)

    def test_a_text_card_types_nothing(self):
        fake = FakeSession()
        self.save("12-tabc", text_card(board.ELSEWHERE_ANSWER, board.ELSEWHERE))
        self.assertEqual(self.board(fake, "12-tabc")[0], 0)
        self.assertEqual((fake.keys, fake.sent), ([], []))

    def test_some_tabs_replied_and_some_not_is_refused(self):
        fake = FakeSession([dict(COLOUR), dict(SIZE)])
        self.save("12-qabc-1", self.replied(card(COLOUR, "", "")))
        self.save("12-qabc-2", card(SIZE, "Small", "option"))
        rc, out = self.board(fake, "12-qabc-1")
        self.assertEqual(rc, 2, out)
        self.assertEqual((fake.keys, fake.sent), ([], []))

    def test_a_popup_on_its_review_screen_still_shows_the_ask(self):
        fake = FakeSession([dict(COLOUR)])
        fake.review, fake.picked = True, [0]
        self.save("12-qabc", self.replied(card(COLOUR, "", "")))
        rc, out = self.board(fake, "12-qabc")
        self.assertEqual(rc, 2, out)
        self.assertIn("still shows this ask", out)

    def test_other_words_under_the_kind_are_refused(self):
        fake = FakeSession()
        self.save("12-tabc", text_card("Carry on", board.ELSEWHERE))
        rc, out = self.board(fake, "12-tabc")
        self.assertEqual(rc, 2, out)
        self.assertIn("not 'Replied in cmux'", out)


class Terminal(Base):
    def test_text_at_the_prompt(self):
        fake = FakeSession()
        rc, out = self.run_main(fake, "terminal", REF, "/deliver webapp&92")
        self.assertEqual(rc, 0, out)
        self.assertEqual(fake.submitted, ["/deliver webapp&92"])
        self.assertEqual(self.ledger(), [])

    def test_a_prompt_suggestion_is_replaced(self):
        fake = FakeSession(suggestion="merge 425")
        rc, out = self.run_main(fake, "terminal", REF, "carry on")
        self.assertEqual(rc, 0, out)
        self.assertEqual(fake.submitted, ["carry on"])

    def test_real_typed_text_is_never_overwritten(self):
        fake = FakeSession(prompt="half a thought")
        rc, out = self.run_main(fake, "terminal", REF, "carry on")
        self.assertEqual(rc, 1)
        self.assertIn("prompt holds real text", out)
        self.assertEqual(fake.submitted, [])

    def test_text_is_not_typed_into_a_popup(self):
        fake = FakeSession([dict(COLOUR)])
        rc, out = self.run_main(fake, "terminal", REF, "1")
        self.assertEqual(rc, 1)
        self.assertEqual((fake.keys, fake.sent), ([], []))

    def test_popup_tabs_by_number(self):
        fake = FakeSession([dict(COLOUR), dict(EXTRAS)])
        rc, out = self.run_main(fake, "terminal", REF, "--tab", COLOUR["question"], "3",
                                "--tab", EXTRAS["question"], "1,2")
        self.assertEqual(rc, 0, out)
        self.assertEqual(fake.picked, [2, "action"])
        self.assertEqual(fake.ticks[1], {0, 1})

    def test_popup_tab_with_the_wrong_question_aborts(self):
        fake = FakeSession([dict(COLOUR)])
        rc, out = self.run_main(fake, "terminal", REF, "--tab", "Which size?", "1")
        self.assertEqual(rc, 1)
        self.assertEqual(fake.keys, [])

    def test_permission_prompt_by_number(self):
        fake = FakeSession(permission=["Yes", "No"])
        rc, out = self.run_main(fake, "terminal", REF, "--tab", "Do you want to proceed?", "2")
        self.assertEqual(rc, 0, out)
        self.assertEqual(fake.answered, 2)


class LiveScreens(fixtures.TestCase):
    """The parser on screens read from a live Claude Code popup."""

    def test_tab_bar_question_and_ticks(self):
        shot = "\n".join([
            "⏺ Earlier", RULE,
            "←  ☒ Colour  ☒ Extras  ☐ Size  ✔ Submit  →", "",
            "Which extras should the test include?", "",
            "❯ 1. [✔] Logs", "         Write logs", "  2. [ ] Metrics", "         Emit metrics",
            "  3. [✔] Traces", "         Emit traces", "  4. [ ] Type something", "     Next", RULE,
            "  5. Chat about this", "", "Enter to select · Tab/Arrow keys to navigate · Esc to cancel"])
        pop = type_answer.parse_popup(shot)
        self.assertEqual(pop["tabs"], [("☒", "Colour"), ("☒", "Extras"), ("☐", "Size")])
        self.assertEqual(pop["question"], "Which extras should the test include?")
        self.assertEqual([(r["label"], r["checked"]) for r in pop["rows"]],
                         [("Logs", True), ("Metrics", False), ("Traces", True), ("Type something", False)])
        self.assertEqual(pop["action"], {"label": "Next", "cursor": False})

    def test_preview_layout(self):
        shot = "\n".join([
            "←  ☐ Draft  ☐ Notify  ✔ Submit  →", "", "Which draft should I post on the merge request?", "",
            "❯ 1. Short                        ┌──────────────┐",
            "  2. Long                         │ Thanks.      │",
            "                                  └──────────────┘", "",
            "                                  Notes: press n to add notes", "", RULE, "  Chat about this", "",
            "Enter to select · ↑/↓ to navigate · n to add notes · Tab to switch questions · Esc to cancel"])
        pop = type_answer.parse_popup(shot)
        self.assertTrue(pop["preview"])
        self.assertEqual([r["label"] for r in pop["rows"]], ["Short", "Long"])

    def test_review_screen(self):
        shot = "\n".join([
            "←  ☒ Colour  ☒ Extras  ✔ Submit  →", "", "Review your answers", "",
            " ● Which colour should the test use?", "   → Blue",
            " ● Which extras should the test include?", "   → Logs, Traces", "",
            "Ready to submit your answers?", "", "❯ 1. Submit answers", "  2. Cancel"])
        pop = type_answer.parse_popup(shot)
        self.assertEqual(pop["screen"], "review")
        self.assertEqual(pop["answers"], [("Which colour should the test use?", "Blue"),
                                          ("Which extras should the test include?", "Logs, Traces")])
        self.assertEqual(pop["cursor"], 1)

    def test_a_wrapped_question_above_a_session_title(self):
        shot = "\n".join([
            "  followup-issue.md, rulings-comment.md and desc-after2.md.",
            "─" * 142,
            "←  ☐ Post drafts  ✔ Submit  →",
            "",
            "│ Which of these may I post, exactly as drafted above? (Order if all: create the issue and link it to #734, "
            "then the comment with its number ",
            "│ filled in, then the description PUT.)",
            "",
            "❯ 1. [ ] 1. Create the follow-up issue",
            "         New team-board issue for the leftover ArgoCD on cluster-a; Priority::Low, Area::Cluster & "
            "Runtime, assigned to you, related to ",
            "         #734.",
            "  2. [ ] 2. Post the rulings comment on #734",
            "         Records the data-dev and old-ArgoCD rulings and corrects the case comment; #NNN filled with the "
            "new issue number.",
            "  3. [ ] 3. Update #734's criteria 1, 5 and 7",
            "         One REST PUT of the description with the struck-through changes above.",
            "  4. [ ] Type something",
            "     Submit",
            "─" * 142,
            "  5. Chat about this",
            "",
            "Enter to select · ↑/↓ to navigate · Esc to cancel",
            "─" * 97 + " team-board#734 cluster-a off ingress-nginx ─"])
        pop = type_answer.parse_popup(shot)
        self.assertEqual(pop["screen"], "question")
        self.assertEqual(pop["tabs"], [("☐", "Post drafts")])
        self.assertTrue(type_answer.same_question(POST["question"], pop["question"]))
        self.assertEqual([(r["label"], r["checked"]) for r in pop["rows"]],
                         [(o, False) for o in POST["options"]] + [("Type something", False)])
        self.assertEqual(pop["action"], {"label": "Submit", "cursor": False})

    def test_wrapped_questions_on_the_review_screen(self):
        shot = "\n".join([
            "←  ☒ Cap  ☒ Latest  ✔ Submit  →", "",
            "Review your answers",
            "",
            " │ ● The 10-20 KB cap on older messages: should it be a shared budget for all of them, or a cap on each one?",
            "   → 20 KB shared (Recommended)",
            " │ ● The latest message: the last text message in the conversation (the session's ask), kept whole. "
            "A decision doc holds 256 KiB, so it still",
            " │   needs a hard ceiling. Which one?",
            "   → Whole, 150 KB ceiling (Recommended)",
            "  ",
            "Ready to submit your answers?",
            "  ",
            "❯ 1. Submit answers",
            "  2. Cancel",
            "─" * 116 + " manager-board-read-more ─"])
        pop = type_answer.parse_popup(shot)
        self.assertEqual(pop["answers"], [
            ("The 10-20 KB cap on older messages: should it be a shared budget for all of them, or a cap on each one?",
             "20 KB shared (Recommended)"),
            ("The latest message: the last text message in the conversation (the session's ask), kept whole. "
             "A decision doc holds 256 KiB, so it still needs a hard ceiling. Which one?",
             "Whole, 150 KB ceiling (Recommended)")])
        self.assertEqual(pop["cursor"], 1)

    def test_a_task_list_at_the_prompt_is_no_popup(self):
        shot = "\n".join(["  ☐ Write the tests", "  ☒ Read the brief", RULE, "❯\xa0", RULE, "  [Opus] ctx 5%"])
        self.assertIsNone(type_answer.parse_popup(shot))


if __name__ == "__main__":
    unittest.main()
