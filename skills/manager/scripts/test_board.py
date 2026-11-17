"""Tests for board.py's roll call states, open-ask detection and decision cards, and the
daily report's pure helpers. chatsync and the chat transcript mirror are tested on their
own branch, so they are left out here."""
import datetime
import hashlib
import io
import json
import os
import subprocess
import time
import unittest
from unittest import mock
from zoneinfo import ZoneInfo

import fixtures
from fixtures import agent_launch, agent_report, answered, queued_report, popup, said, turn_end, typed, write_transcript
import board
import stalls

QUESTION = {"question": "Apply the plan to prod?", "header": "Apply", "options": [
    {"label": "Hold", "description": "Wait for Alice"},
    {"label": "Apply (Recommended)", "description": "The plan only adds a record", "preview": "terraform apply"},
]}


def clean(*paths):
    for p in paths:
        if os.path.exists(p):
            os.remove(p)


class BoardUrl(fixtures.TestCase):
    def tearDown(self):
        clean(board.BOARD_URL_FILE)

    def save(self, text):
        os.makedirs(os.path.dirname(board.BOARD_URL_FILE), exist_ok=True)
        with open(board.BOARD_URL_FILE, "w") as f:
            f.write(text)

    def test_none_before_a_board_is_set_up(self):
        self.assertIsNone(board.board_url())

    def test_saved_url_is_stripped(self):
        self.save("  https://claude.ai/artifact/abc \n")
        self.assertEqual(board.board_url(), "https://claude.ai/artifact/abc")

    def test_a_non_https_value_is_ignored(self):
        self.save("<URL>\n")
        self.assertIsNone(board.board_url())


class AutoState(fixtures.TestCase):
    """The first reading of each roll call row, which the board shows and counts."""

    def row(self, **kw):
        return {"ref": "workspace:2", "model": "claude-opus-5-5", "session": "s", **kw}

    def test_background_rows(self):
        for status, want in (("blocked", "waiting"), ("idle", "done"), ("working", "working"), (None, "working")):
            self.assertEqual(board.auto_state({"ref": "background", "status": status}, None), want, status)

    def test_no_claude_is_dead_and_waiting_is_waiting(self):
        self.assertEqual(board.auto_state(self.row(status="no claude"), None), "dead")
        self.assertEqual(board.auto_state(self.row(status="waiting"), None), "waiting")

    def test_idle_with_an_unread_ring_is_waiting(self):
        self.assertEqual(board.auto_state(self.row(status="idle", waitingMin=3), None), "waiting")

    def test_idle_unclaimed_is_done_without_reading_its_transcript(self):
        with mock.patch("board.transcript_tail") as tail:
            self.assertEqual(board.auto_state(self.row(status="idle"), None), "done")
        tail.assert_not_called()

    def test_idle_claimed_quiet_past_the_limit_is_stalled(self):
        r = self.row(status="idle", claim="webapp#1")
        with mock.patch.object(stalls, "session_state", return_value=(stalls.QUIET_MIN + 1, [], None)):
            self.assertEqual(board.auto_state(r, None), "stalled")
        with mock.patch.object(stalls, "session_state", return_value=(stalls.QUIET_MIN - 1, [], None)):
            self.assertEqual(board.auto_state(r, None), "done")

    def test_busy_is_judged_by_the_stall_check_without_screens_for_your_own(self):
        with mock.patch.object(stalls, "busy_state", return_value="hung") as busy:
            self.assertEqual(board.auto_state(self.row(status="busy"), None), "hung")
            self.assertTrue(busy.call_args.kwargs["look"])
            board.auto_state(self.row(status="busy", model="default"), None)
            self.assertFalse(busy.call_args.kwargs["look"])

    @mock.patch("sys.stderr", new_callable=io.StringIO)
    def test_a_broken_check_never_stops_the_roll_call(self, _err):
        with mock.patch.object(stalls, "busy_state", side_effect=OSError("gone")):
            self.assertEqual(board.auto_state(self.row(status="busy"), None), "working")
        with mock.patch.object(stalls, "session_state", side_effect=OSError("gone")):
            self.assertEqual(board.auto_state(self.row(status="idle", claim="x#1"), None), "done")


class Rows(fixtures.TestCase):
    def tearDown(self):
        clean(board.MANAGED)

    def test_item_is_the_claim_else_a_ref_in_the_title(self):
        self.assertEqual(board.item_of({"claim": "webapp#9", "title": "team-board#1"}), "webapp#9")
        self.assertEqual(board.item_of({"title": "Deliver team-board#422 now"}), "team-board#422")
        self.assertEqual(board.item_of({"title": "Plan webapp&92"}), "webapp&92")
        self.assertEqual(board.item_of({"title": "Review !340"}), "!340")
        self.assertIsNone(board.item_of({"title": "Tidy up"}))
        self.assertIsNone(board.item_of({}))

    def test_default_note(self):
        self.assertEqual(board.default_note({"ask": "Merge it?"}, "waiting"), "Merge it?")
        self.assertEqual(board.default_note({"ask": "Claude is waiting for your input", "waitingFor": "input"},
                                            "waiting"), "input")
        self.assertEqual(board.default_note({"hooks": False}, "working"), "no hooks, read the screen")
        self.assertEqual(board.default_note({"hooks": True}, "done"), "")

    def test_a_session_launched_with_a_model_is_managed(self):
        self.assertFalse(board.own_session("workspace:2", {"model": "claude-opus-5-5"}))

    def test_a_session_without_a_model_is_yours_until_handed_over(self):
        self.assertTrue(board.own_session("workspace:2", {"model": "default"}))
        board.write_atomic(board.MANAGED, {"manage": ["workspace:2"]})
        self.assertFalse(board.own_session("workspace:2", {"model": "default"}))
        self.assertTrue(board.own_session("workspace:3", {"model": "default"}))

    def test_a_broken_managed_file_hands_nothing_over(self):
        for text in ("{", "[1]", '{"manage": "workspace:2"}'):
            with open(board.MANAGED, "w") as f:
                f.write(text)
            self.assertTrue(board.own_session("workspace:2", {"model": "default"}), text)

    def test_pick_keeps_one_row_per_workspace(self):
        rows = [
            {"ref": "workspace:2", "name": "tmp-hook", "session": "hook"},
            {"ref": "workspace:2", "name": "real", "session": "real"},
            {"ref": "workspace:3", "name": "a", "session": "a"},
            {"ref": "workspace:3", "name": "b", "session": "b", "claim": "x#1"},
            {"ref": "outside cmux", "name": "tmp-1", "title": "tmp"},
            {"ref": "outside cmux", "name": "mine", "title": "Mine"},
            {"ref": "background", "title": "Board poster"},
        ]
        picked = board.pick(rows)
        self.assertEqual(picked["workspace:2"]["session"], "real")
        self.assertEqual(picked["workspace:3"]["session"], "b")
        self.assertEqual(set(picked), {"workspace:2", "workspace:3", "outside:Mine", "background:Board poster"})


PROJECT = "grp/team/app"
REPO = "/home/test/Repos/app"


def git(branches, remote="git@gitlab.com:grp/team/app.git"):
    """A stand-in for board.run's git calls: BRANCHES maps a folder to its branch."""
    def run(*cmd, **kw):
        assert cmd[:2] == ("git", "-C"), cmd
        if cmd[3:] == ("rev-parse", "--abbrev-ref", "HEAD"):
            return branches.get(cmd[2]) and branches[cmd[2]] + "\n"
        if cmd[3:] == ("remote", "get-url", "origin"):
            return remote + "\n" if cmd[2] in branches else None
        raise AssertionError(f"unexpected command {cmd}")
    return run


def mr(title="ci: tidy the job", description=""):
    return {"title": title, "description": description}


class BranchItem(fixtures.TestCase):
    """A session with no claim and no ref in its title gets the item its branch's open MR names."""

    def setUp(self):
        clean(board.BRANCH_ITEMS, board.RENAMED)
        self.addCleanup(clean, board.BRANCH_ITEMS, board.RENAMED)
        self.addCleanup(board.gitlab_failed.clear)

    def session(self, *folders, sid="s-branch"):
        write_transcript(sid, [{"type": "user", "cwd": f, "message": {"content": "x"}} for f in folders])
        return {"session": sid, "title": "fix-python-tests-changes-list", "workspace_id": "ws-uuid",
                "ref": "workspace:19"}

    def look(self, r, branches, mrs, **kw):
        with mock.patch("board.run", side_effect=git(branches, **kw)), \
                mock.patch("board.glab", return_value=mrs) as gl:
            return board.item_of(r), gl

    def test_refs_in_ranks_closing_then_qualified_then_bare(self):
        text = ("See #12 and &3. Relates to webapp&92, https://gitlab.com/grp/team/board/-/issues/9 and "
                "https://gitlab.com/groups/grp/team/-/epics/5. Closes grp/team/board#711.")
        self.assertEqual(board.refs_in(text, PROJECT),
                         ["board#711", "webapp&92", "board#9", "team&5", "app#12", "team&3"])

    def test_refs_in_reads_work_item_links_and_ignores_mrs(self):
        text = "https://gitlab.com/groups/grp/team/-/work_items/7 https://gitlab.com/grp/board/-/work_items/8 !40"
        self.assertEqual(board.refs_in(text, PROJECT), ["team&7", "board#8"])

    def test_html_entities_are_not_refs(self):
        self.assertEqual(board.refs_in("it&#39;s done &amp; tested", PROJECT), [])

    def test_after_one_gitlab_failure_the_run_skips_gitlab(self):
        a, b = self.session(REPO, sid="s-a"), self.session("/home/test/Repos/b", sid="s-b")
        branches = {REPO: "me/x", "/home/test/Repos/b": "me/y"}
        with mock.patch("board.run", side_effect=git(branches)), \
                mock.patch("board.glab", side_effect=subprocess.TimeoutExpired("glab", 10)) as gl, \
                mock.patch("sys.stderr", new_callable=io.StringIO):
            self.assertIsNone(board.item_of(a))
            self.assertIsNone(board.item_of(b))
            self.assertEqual(gl.call_count, 1)
            with mock.patch("board.NOW", board.NOW + board.datetime.timedelta(seconds=board.MISSING_TTL + 1)):
                board.item_of(a)  # the poster's next pass tries again
            self.assertEqual(gl.call_count, 2)

    def test_an_unreadable_transcript_reads_none(self):
        r = self.session(REPO)
        with mock.patch("board.transcript_tail", side_effect=FileNotFoundError("gone")), \
                mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            self.assertIsNone(board.item_of(r))
        self.assertIn("gone", err.getvalue())

    def test_the_newest_feature_branch_gives_the_item(self):
        r = self.session("/home/test", REPO, "/home/test/Repos/notes")
        item, gl = self.look(r, {REPO: "me/fix-tests", "/home/test/Repos/notes": "main"},
                             [mr(description="Part of grp/team/team-board#711.")])
        self.assertEqual(item, "team-board#711")
        self.assertIn("projects/grp%2Fteam%2Fapp/merge_requests?state=opened&source_branch=me%2Ffix-tests",
                      gl.call_args[0][0])

    def test_a_title_ref_or_claim_wins_without_a_lookup(self):
        r = self.session(REPO)
        with mock.patch("board.run") as run:
            self.assertEqual(board.item_of({**r, "title": "webapp#4 dns"}), "webapp#4")
            self.assertEqual(board.item_of({**r, "claim": "webapp&2"}), "webapp&2")
        run.assert_not_called()

    def test_default_branches_and_other_hosts_are_skipped(self):
        r = self.session(REPO)
        for branches, remote in (({REPO: "main"}, "git@gitlab.com:grp/team/app.git"),
                                 ({REPO: "HEAD"}, "git@gitlab.com:grp/team/app.git"),
                                 ({REPO: "me/x"}, "https://github.com/grp/app.git")):
            item, gl = self.look(r, branches, [mr(description="Closes #5")], remote=remote)
            self.assertIsNone(item)
            gl.assert_not_called()

    def test_https_and_ssh_remotes_resolve_the_project(self):
        for url in ("https://gitlab.com/grp/team/app.git", "https://oauth2:secret@gitlab.com/grp/team/app",
                    "ssh://git@gitlab.com:22/grp/team/app.git", "git@gitlab.com:grp/team/app.git"):
            with mock.patch("board.run", side_effect=git({REPO: "me/x"}, remote=url)):
                self.assertEqual(board.branch_of(REPO), (PROJECT, "me/x"), url)

    def test_results_are_cached_and_a_miss_is_retried_later(self):
        r = self.session(REPO)
        self.assertIsNone(self.look(r, {REPO: "me/x"}, [mr()])[0])  # an MR that names nothing
        _, gl = self.look(r, {REPO: "me/x"}, [mr(description="Closes #5")])
        gl.assert_not_called()  # the miss is cached
        later = board.NOW + board.datetime.timedelta(seconds=board.MISSING_TTL + 1)
        with mock.patch("board.NOW", later):
            self.assertEqual(self.look(r, {REPO: "me/x"}, [mr(description="Closes #5")])[0], "app#5")
            item, gl = self.look(r, {REPO: "me/x"}, [])
        self.assertEqual(item, "app#5")
        gl.assert_not_called()  # a found item is kept

    def test_a_gitlab_failure_reads_none_and_is_cached(self):
        r = self.session(REPO)
        with mock.patch("board.run", side_effect=git({REPO: "me/x"})), \
                mock.patch("board.glab", side_effect=RuntimeError("glab api: 401")) as gl, \
                mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            self.assertIsNone(board.item_of(r))
            self.assertIsNone(board.item_of(r))
        self.assertEqual(gl.call_count, 1)
        self.assertIn("401", err.getvalue())

    def test_no_transcript_means_no_item(self):
        with mock.patch("board.run") as run:
            self.assertIsNone(board.item_of({"session": "missing", "title": "x"}))
        run.assert_not_called()


class NameWorkspace(fixtures.TestCase):
    """The roll call adds the branch's item to a title with no ref, once."""

    def setUp(self):
        clean(board.BRANCH_ITEMS, board.RENAMED)
        self.addCleanup(clean, board.BRANCH_ITEMS, board.RENAMED)
        self.addCleanup(board.gitlab_failed.clear)

    def row(self, **kw):
        return {"ref": "workspace:19", "workspace_id": "ws-uuid", "title": "fix-python-tests-changes-list", **kw}

    def test_renames_by_uuid_and_only_once(self):
        with mock.patch("board.cmux", return_value="") as cm:
            self.assertEqual(board.name_workspace(self.row(), "team-board#711"),
                             "team-board#711 fix-python-tests-changes-list")
            self.assertIsNone(board.name_workspace(self.row(), "team-board#711"))  # changed back by you
        cm.assert_called_once_with("rename-workspace", "--workspace", "ws-uuid", "--",
                                   "team-board#711 fix-python-tests-changes-list")

    def test_a_new_item_renames_again(self):
        with mock.patch("board.cmux", return_value="") as cm:
            board.name_workspace(self.row(), "team-board#711")
            board.name_workspace(self.row(), "team-board#712")
        self.assertEqual(cm.call_count, 2)

    def test_titles_that_must_stay_are_left_alone(self):
        rows = [self.row(title="webapp#12 dns"), self.row(title="Review !340"), self.row(claim="webapp&2"),
                self.row(title="Manager"), self.row(title=board.MR_WATCHER), self.row(title="Handoff - dns"),
                self.row(workspace_id=None)]
        with mock.patch("board.cmux") as cm:
            for r in rows:
                self.assertIsNone(board.name_workspace(r, "team-board#711"), r)
            self.assertIsNone(board.name_workspace(self.row(), None))
        cm.assert_not_called()

    def test_a_failed_rename_is_tried_again_next_time(self):
        with mock.patch("board.cmux", return_value=None), mock.patch("sys.stderr", new_callable=io.StringIO):
            self.assertIsNone(board.name_workspace(self.row(), "team-board#711"))
        with mock.patch("board.cmux", return_value="") as cm:
            self.assertIsNotNone(board.name_workspace(self.row(), "team-board#711"))
        cm.assert_called_once()


class ParseStatus(fixtures.TestCase):
    LINE = "[Opus 5.5]  ctx ▓▓▓░░░  29%  5h ▓▓▓▓▓░  54% →13:50  as a@example.com (Org)  wk ▓▓▓░  61% →Fri 10:00"

    def test_full_status_line(self):
        self.assertEqual(board.parse_status(self.LINE), {
            "model": "Opus 5.5", "ctx_pct": 29, "five_h_pct": 54, "five_h_reset": "13:50",
            "week_pct": 61, "week_reset": "Fri 10:00", "account": "a@example.com", "org": "Org"})

    def test_a_cut_value_is_never_guessed(self):
        out = board.parse_status("[Opus 5.5]  ctx ▓▓▓░░░  29%  5h ▓▓▓▓▓░  5…")
        self.assertEqual((out["ctx_pct"], out["five_h_pct"], out["week_pct"], out["account"]), (29, None, None, None))
        self.assertIsNone(board.parse_status("[Opus 5…")["model"])

    def test_manager_status_reads_only_below_the_last_rule(self):
        screen = "\n".join(["⏺ quoted: [Old] ctx 99%", "─" * 20, "❯ ", "─" * 20, self.LINE])
        with mock.patch("board.cmux", return_value=screen):
            self.assertEqual(board.manager_status("workspace:1")["ctx_pct"], 29)
        with mock.patch("board.cmux", return_value=None):
            self.assertIsNone(board.manager_status("workspace:1")["ctx_pct"])


class OpenAsk(fixtures.TestCase):
    """What a session waits on the user for, read from its transcript."""

    def setUp(self):
        self.t0 = time.time() - 3600  # well before the ten minutes that mean you are at its terminal

    def at(self, minutes):
        return self.t0 + minutes * 60

    def test_unanswered_popup(self):
        write_transcript("s-pop", [typed("go", self.at(0)), popup("tu1", [QUESTION], self.at(1))])
        kind, key, body, opened, start = board.open_ask("s-pop")
        self.assertEqual((kind, key, body["questions"][0]["question"]), ("question", "tu1", "Apply the plan to prod?"))
        self.assertEqual((opened, start), (fixtures.stamp(self.at(1)), 0))  # start: the line of the last input

    def test_answered_popup_is_not_open(self):
        write_transcript("s-ans", [typed("go", self.at(0)), popup("tu1", [QUESTION], self.at(1)),
                                   answered("tu1", self.at(2))])
        self.assertIsNone(board.open_ask("s-ans"))

    def test_no_transcript_no_ask(self):
        self.assertIsNone(board.open_ask("s-none"))
        self.assertIsNone(board.open_ask(None))

    def test_plain_text_ask_once_the_turn_ended(self):
        uid = "input-uuid"
        write_transcript("s-text", [typed("deploy it", self.at(0), uid), said("Plan is clean.", self.at(1)),
                                    said("Shall I apply?", self.at(2)), turn_end(self.at(2))])
        self.assertIsNone(board.open_ask("s-text"))  # only when ended_ok
        kind, key, text, _, start = board.open_ask("s-text", ended_ok=True)
        self.assertEqual((kind, key, text, start), ("text", uid, "Plan is clean.\n\nShall I apply?", 0))

    def test_a_turn_still_running_is_no_text_ask(self):
        write_transcript("s-run", [typed("deploy it", self.at(0)), said("Working on it", self.at(1), end=False)])
        self.assertIsNone(board.open_ask("s-run", ended_ok=True))

    def test_no_ask_line_means_nothing_to_card(self):
        write_transcript("s-noask", [typed("check CI", self.at(0)), said("CI is green.\n\n**No ask.**", self.at(1)),
                                     turn_end(self.at(1))])
        self.assertIsNone(board.open_ask("s-noask", ended_ok=True))

    def test_a_notice_turn_after_the_input_shares_its_key(self):
        uid = "input-uuid-2"
        notice = typed("<task-notification>CI finished</task-notification>", self.at(3))
        write_transcript("s-notice", [typed("watch CI", self.at(0), uid), said("Watching.", self.at(1)),
                                      turn_end(self.at(1)), notice, said("CI failed. Retry?", self.at(4)),
                                      turn_end(self.at(4))])
        kind, key, text, _, _ = board.open_ask("s-notice", ended_ok=True)
        self.assertEqual(key, uid)
        self.assertEqual(text, "Watching.\n\nCI failed. Retry?")

    def test_a_builtin_command_after_the_turn_leaves_the_ask_open(self):
        write_transcript("s-model", [typed("go", self.at(0)), said("Merge now?", self.at(1)), turn_end(self.at(1)),
                                     typed("<command-name>/model</command-name>", self.at(2)),
                                     typed("<local-command-stdout>Set model</local-command-stdout>", self.at(2))])
        self.assertEqual(board.open_ask("s-model", ended_ok=True)[0], "text")

    def test_you_typing_at_its_terminal_holds_the_text_card(self):
        now = time.time()
        write_transcript("s-here", [typed("try again", now - 60), said("Done. Merge?", now - 30), turn_end(now - 30)])
        self.assertIsNone(board.open_ask("s-here", ended_ok=True))

    def test_a_prompt_the_manager_typed_does_not_count_as_you(self):
        now = time.time()
        write_transcript("s-typed", [typed("Carry on", now - 60), said("Done. Merge?", now - 30), turn_end(now - 30)])
        with open(board.TYPED_LOG, "w") as f:
            f.write(f"{fixtures.stamp(now - 61)} workspace:2 {hashlib.sha1(b'Carry on').hexdigest()}\n")
        try:
            self.assertEqual(board.open_ask("s-typed", ended_ok=True)[0], "text")
        finally:
            clean(board.TYPED_LOG)


# A Bash permission prompt as `cmux read-screen` showed it (Claude Code 2.1.311), the
# conversation above it trimmed and the dashed rules shortened.
PROMPT_SCREEN = """
❯ Use the Bash tool to run exactly: touch perm-sample-2.txt && date. Nothing else.

⏺ Creating empty sample file and printing date
  ⎿  $ touch perm-sample-2.txt && date

──────────────────────────────────────────────────────────────
 Bash command
 Tip: auto mode handles these prompts for you — choose "switch to auto mode" below
 Create empty sample file and print date
╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌
 touch perm-sample-2.txt && date
╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌
 Do you want to proceed?
 ❯ 1. Yes
   2. Yes, and always allow access to
      /tmp/permsample from
      this project
   3. Yes, and switch to auto mode · auto mode handles these prompts for you
   4. No

 Esc to cancel · Tab to amend
"""
# An idle session whose last reply holds a numbered list: no prompt.
IDLE_SCREEN = """
⏺ Two ways to do it. Which do you want?
  1. Patch it
  2. Rewrite it

──────────────────────────────────────────────────────────────
❯
──────────────────────────────────────────────────────────────
  [Opus 5.5]  ctx ░░░░░░  5%
  ⏵⏵ auto mode on (shift+tab to cycle)
"""


def bash_call(tool_id, at):
    return {"type": "assistant", "timestamp": fixtures.stamp(at), "message": {"role": "assistant", "content": [
        {"type": "tool_use", "id": tool_id, "name": "Bash", "input": {"command": "touch perm-sample-2.txt && date"}}]}}


class PermissionPrompts(fixtures.TestCase):
    """A tool permission prompt, read from the screen, becomes a card like a popup's."""
    REF = "workspace:2"

    def row(self, **kw):
        return {"ref": self.REF, "session": "s2", "model": "claude-opus-5-5", "title": "Fix DNS",
                "status": "waiting", "waitingFor": "permission prompt", **kw}

    def setUp(self):
        self.screen = PROMPT_SCREEN
        write_transcript("s2", [typed("go", time.time() - 3600)])
        for p in (mock.patch("board.read_session", return_value=(None, [])),
                  mock.patch("board.cmux", side_effect=lambda *a, **kw: self.screen)):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(clean, board.CARDED)

    def test_the_prompt_is_read_off_the_screen(self):
        p = board.parse_permission(PROMPT_SCREEN)
        self.assertEqual((p["header"], p["question"]), ("Bash command", "Do you want to proceed?"))
        self.assertEqual(p["what"], ["Create empty sample file and print date", "touch perm-sample-2.txt && date"])
        self.assertEqual(p["options"], ["Yes", "Yes, and always allow access to /tmp/permsample from this project",
                                        "Yes, and switch to auto mode · auto mode handles these prompts for you",
                                        "No"])
        self.assertTrue(p["excerpt"].startswith(" Bash command\n"))
        self.assertTrue(p["excerpt"].endswith("   4. No"))

    def test_without_its_top_rule_in_view_the_prompt_has_no_header(self):
        p = board.parse_permission(PROMPT_SCREEN[PROMPT_SCREEN.index(" Bash command"):])  # a long diff pushed it off
        self.assertEqual((p["header"], p["what"], p["question"]), ("", [], "Do you want to proceed?"))
        card, = board.ask_cards(self.REF, None, "t", ("permission", "perm-1", p, None, None)).values()
        self.assertEqual(card["question"], "Permission. Do you want to proceed?")

    def test_a_numbered_list_in_the_conversation_is_no_prompt(self):
        for screen in (IDLE_SCREEN, "", None, "Do you want to proceed?\n"):
            self.assertIsNone(board.parse_permission(screen), screen)

    def test_its_card_offers_the_prompts_options_and_recommends_this_call_once(self):
        ask = board.permission_ask(self.REF, self.row(waitingMin=2))
        (doc_id, card), = board.ask_cards(self.REF, "webapp#1", "Fix DNS", ask).items()
        self.assertTrue(doc_id.startswith("2-p"))
        self.assertEqual(card["question"], "Bash command: Create empty sample file and print date / "
                                           "touch perm-sample-2.txt && date. Do you want to proceed?")
        self.assertEqual((card["recommendation"], card["will_type"], card["will_type_index"]), ("Yes", "Yes", 1))
        self.assertEqual((len(card["options"]), card["kind"]), (4, "permission"))
        self.assertIn("touch perm-sample-2.txt && date", card["context"])
        self.assertEqual(card["opened_at"], board.iso(board.NOW - datetime.timedelta(minutes=2)))

    def test_a_rewrapped_prompt_keeps_its_key_and_another_session_gets_its_own(self):
        key = board.permission_ask(self.REF, self.row())[1]
        self.assertTrue(key.startswith(board.PERMISSION))
        self.screen = PROMPT_SCREEN.replace("/tmp/permsample from\n      this project", "/tmp/permsample from this project")
        self.assertEqual(board.permission_ask(self.REF, self.row())[1], key)
        self.assertNotEqual(board.permission_ask(self.REF, self.row(session="s3"))[1], key)

    def test_only_a_session_at_a_permission_prompt_has_its_screen_read(self):
        for r in (self.row(status="busy"), self.row(waitingFor=None), self.row(status="idle", waitingMin=1)):
            self.assertEqual(board.open_asks({self.REF: r}), [])
        board.cmux.assert_not_called()

    def test_a_repeated_command_gets_a_card_of_its_own(self):
        t = time.time()
        write_transcript("s2", [typed("go", t - 60), bash_call("tu-1", t - 50)])
        docmap = self.post()
        # Answered, then the session runs the same command again: the same prompt on screen.
        write_transcript("s2", [typed("go", t - 60), bash_call("tu-1", t - 50), answered("tu-1", t - 40),
                                bash_call("tu-2", t - 30)])
        writes, fresh = self.pass_at(10, self.row())
        self.assertEqual(len(writes), 1)
        self.assertFalse(set(fresh) & set(docmap))
        self.pass_at(board.GONE_AFTER + 10, self.row())
        self.assertEqual(board.gone_cards(), docmap)

    @mock.patch("sys.stderr", new_callable=io.StringIO)
    def test_a_transcript_that_fails_to_read_still_cards_the_prompt(self, err):
        with mock.patch("board.read_session", side_effect=ValueError("bad line")):
            (_, _, ask), = board.open_asks({self.REF: self.row()})
        self.assertEqual(ask[0], "permission")
        self.assertIn(f"CARD CHECK FAILED {self.REF}", err.getvalue())

    @mock.patch("sys.stderr", new_callable=io.StringIO)
    def test_an_unreadable_prompt_is_said_and_not_carded(self, err):
        self.screen = None
        self.assertEqual(board.card_questions({self.REF: self.row()}), ([], {}))
        self.assertIn(f"PERMISSION PROMPT UNREAD {self.REF}", err.getvalue())

    def post(self):
        """The prompt carded and posted at t0. Returns its {doc id: key}."""
        self.t0 = board.NOW
        writes, docmap = board.card_questions({self.REF: self.row()})
        self.assertEqual(len(writes), 1)
        with open(writes[0]["file_path"]) as f:
            self.assertEqual(json.load(f)["options"][0], "Yes")
        board.mark_posted(set(docmap.values()))
        self.assertEqual(board.card_questions({self.REF: self.row()}), ([], {}))  # the same prompt: one card
        return docmap

    def pass_at(self, secs, r):
        with mock.patch("board.NOW", self.t0 + datetime.timedelta(seconds=secs)):
            return board.card_questions({self.REF: r})

    def test_an_answered_prompt_is_withdrawn(self):
        docmap = self.post()
        self.pass_at(0, self.row(status="busy", waitingFor=None))
        self.assertEqual(board.gone_cards(), {})
        self.pass_at(board.GONE_AFTER, self.row(status="idle", waitingFor=None))
        self.assertEqual(board.gone_cards(), docmap)

    def test_the_next_prompt_gets_its_own_card_and_the_first_goes(self):
        docmap = self.post()
        self.screen = PROMPT_SCREEN.replace("touch perm-sample-2.txt", "rm perm-sample-2.txt")
        writes, fresh = self.pass_at(0, self.row())
        self.assertEqual(len(writes), 1)
        self.assertFalse(set(fresh) & set(docmap))
        self.pass_at(board.GONE_AFTER, self.row())
        self.assertEqual(board.gone_cards(), docmap)

    @mock.patch("sys.stderr", new_callable=io.StringIO)
    def test_an_unreadable_screen_at_a_prompt_is_no_evidence(self, err):
        self.post()
        self.screen = None
        self.pass_at(0, self.row())
        self.pass_at(board.GONE_AFTER, self.row())
        self.assertEqual(board.gone_cards(), {})


class AskCards(fixtures.TestCase):
    def test_one_card_per_question_recommending_the_marked_option(self):
        cards = board.ask_cards("workspace:2", "webapp#1", "Fix DNS", ("question", "tu1", {"questions": [QUESTION]},
                                                                      "2026-10-23T10:00:00.123Z"))
        (doc_id, card), = cards.items()
        self.assertTrue(doc_id.startswith("2-q"))
        self.assertEqual((card["recommendation"], card["will_type"], card["reason"]),
                         ("Apply (Recommended)", "Apply (Recommended)", "The plan only adds a record"))
        self.assertEqual(card["options"], ["Hold", "Apply (Recommended)"])
        self.assertEqual(card["drafts"], [{"label": "Apply (Recommended)", "recipient": "", "text": "terraform apply"}])
        self.assertEqual(card["will_type_index"], 2)  # the popup's number for the recommended option
        self.assertEqual((card["status"], card["opened_at"], card["item"]), ("open", "2026-10-23T10:00:00Z", "webapp#1"))

    def test_without_a_marked_option_the_first_is_recommended(self):
        q = {"question": "Which?", "options": [{"label": "A"}, {"label": "B"}]}
        card, = board.ask_cards("workspace:2", None, "t", ("question", "k", {"questions": [q]}, None)).values()
        self.assertEqual(card["recommendation"], "A")
        self.assertEqual(card["item"], "")

    def test_a_tab_with_previews_or_several_ticks_is_menu_only(self):
        plain = {"question": "Which?", "options": [{"label": "A"}, {"label": "B"}]}
        multi = dict(plain, multiSelect=True)
        cards = board.ask_cards("workspace:2", None, "t", ("question", "k", {"questions": [QUESTION, multi, plain]}, None))
        self.assertEqual([d.get("menu_only") for d in cards.values()], ["preview", "multi", None])

    def test_several_questions_get_numbered_cards(self):
        cards = board.ask_cards("workspace:2", None, "t", ("question", "k", {"questions": [QUESTION, QUESTION]}, None))
        self.assertEqual([d[-2:] for d in cards], ["-1", "-2"])

    def test_doc_ids_follow_the_ask_so_a_repeat_names_the_same_docs(self):
        ask = ("question", "tu1", {"questions": [QUESTION]}, None)
        self.assertEqual(list(board.ask_cards("workspace:2", None, "t", ask)),
                         list(board.ask_cards("workspace:2", None, "t", ask)))
        other = ("question", "tu2", {"questions": [QUESTION]}, None)
        self.assertNotEqual(list(board.ask_cards("workspace:2", None, "t", ask)),
                            list(board.ask_cards("workspace:2", None, "t", other)))

    def test_a_text_ask_holds_by_default(self):
        # The context is cut later, by scrub_card (test_sweep covers it), so a cut never hides a secret.
        card, = board.ask_cards("workspace:2", None, "Fix DNS", ("text", "u1", "Shall I?", None, 0)).values()
        self.assertEqual((card["kind"], card["recommendation"], card["will_type"]), ("text", "Hold", ""))
        self.assertEqual(card["context"], "Shall I?")


class CardQuestions(fixtures.TestCase):
    ROWS = {"workspace:2": {"ref": "workspace:2", "session": "s2", "model": "claude-opus-5-5", "title": "Fix DNS"},
            "workspace:5": {"ref": "workspace:5", "session": "s5", "model": "claude-opus-5-5",
                            "title": board.MR_WATCHER},
            "workspace:6": {"ref": "workspace:6", "session": "s6", "model": "default", "title": "Mine"}}

    def setUp(self):
        self.asks = {"s2": ("question", "tu-2", {"questions": [QUESTION]}, None, None),
                     "s5": ("text", "u-5", "Review !12?", None, None),
                     "s6": ("question", "tu-6", {"questions": [QUESTION]}, None, None)}
        for sid in self.asks:  # asks are read from transcript tails, so each session needs one
            write_transcript(sid, [typed("go", time.time() - 3600)])
        self.answered = {}  # {session: ask keys its transcript shows answered}

        def read(sid, *a, seen=None, **kw):
            if seen is not None:
                seen |= self.answered.get(sid, set())
            return self.asks.get(sid), []
        p = mock.patch("board.read_session", side_effect=read)
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(clean, board.CARDED)

    def test_new_asks_are_carded_until_posted(self):
        writes, docmap = board.card_questions(self.ROWS)
        self.assertEqual(sorted(set(docmap.values())), ["tu-2", "u-5"])  # your own session is not carded
        self.assertTrue(all(w["collection"] == "decisions" and w["op"] == "set" for w in writes))
        again, _ = board.card_questions(self.ROWS)
        self.assertEqual([w["doc_id"] for w in again], [w["doc_id"] for w in writes])
        board.mark_posted(["tu-2", "u-5"])
        self.assertEqual(board.card_questions(self.ROWS), ([], {}))
        self.assertEqual(board.unposted(), [])

    def test_the_mr_watchers_cards_go_to_its_panel(self):
        writes, docmap = board.card_questions(self.ROWS)
        panels = {}
        for w in writes:
            with open(w["file_path"]) as f:
                panels[docmap[w["doc_id"]]] = json.load(f).get("panel")
        self.assertEqual(panels, {"tu-2": None, "u-5": "mr"})

    def test_an_unposted_card_for_a_closed_ask_never_goes_out(self):
        board.card_questions(self.ROWS)
        del self.asks["s2"]
        board.card_questions(self.ROWS)
        self.assertNotIn("tu-2", board.load_carded())

    def test_a_posted_ask_stays_in_the_ledger_after_it_closes(self):
        board.card_questions(self.ROWS)
        board.mark_posted(["tu-2"])
        del self.asks["s2"]
        board.card_questions(self.ROWS)
        self.assertTrue(board.load_carded()["tu-2"]["posted"])

    @mock.patch("sys.stderr", new_callable=io.StringIO)
    def test_one_broken_transcript_does_not_stop_the_others(self, err):
        def boom(sid, *a, **kw):
            if sid == "s2":
                raise ValueError("bad line")
            return self.asks.get(sid), []
        with mock.patch("board.read_session", side_effect=boom):
            _, docmap = board.card_questions(self.ROWS)
        self.assertEqual(set(docmap.values()), {"u-5"})
        self.assertIn("CARD CHECK FAILED workspace:2", err.getvalue())

    def gone_at(self):
        return board.load_carded()["tu-2"].get("gone_at")

    def later(self, secs):
        return mock.patch("board.NOW", self.t0 + datetime.timedelta(seconds=secs))

    def pass_at(self, secs, rows=None, **kw):
        with self.later(secs):
            return board.card_questions(rows or self.ROWS, **kw)

    def reopen(self):
        self.asks["s2"] = ("question", "tu-2", {"questions": [QUESTION]}, None, None)

    def answer(self):
        """You answered tu-2's popup in the session."""
        del self.asks["s2"]
        self.answered["s2"] = {"tu-2"}

    def post(self):
        """tu-2 and u-5 carded and posted. Returns tu-2's {doc id: key}."""
        self.t0 = board.NOW
        _, docmap = board.card_questions(self.ROWS)
        board.mark_posted(["tu-2", "u-5"])
        return {d: k for d, k in docmap.items() if k == "tu-2"}

    def go_away(self):
        """tu-2 posted, then seen answered at t0."""
        docs = self.post()
        self.answer()
        self.pass_at(0)
        return docs

    def confirmed(self):
        """tu-2 gone long, and a read found its card withdrawn."""
        docs = self.go_away()
        self.pass_at(board.GONE_AFTER)
        with self.later(board.GONE_AFTER):
            board.close_gone(docs, docs)
        return docs

    def test_an_answered_ask_is_marked_gone_until_it_opens_again(self):
        self.go_away()
        self.assertEqual(self.gone_at(), board.iso(self.t0))
        self.assertNotIn("gone_at", board.load_carded()["u-5"])
        self.reopen()
        self.assertEqual(self.pass_at(10), ([], {}))  # no second card
        self.assertNotIn("gone_at", board.load_carded()["tu-2"])
        self.assertNotIn("gone_seen", board.load_carded()["tu-2"])

    def test_no_ask_is_no_evidence(self):
        self.post()
        del self.asks["s2"]  # a notice turn running, say: no ask, nothing answered
        self.pass_at(0)
        self.assertIsNone(self.gone_at())

    def test_no_transcript_or_session_is_no_evidence(self):
        self.post()
        del self.asks["s2"]
        os.remove(board.transcript_path("s2"))
        self.pass_at(0)
        rows = {**self.ROWS, "workspace:2": {**self.ROWS["workspace:2"], "session": None}}
        self.pass_at(1, rows)
        self.assertIsNone(self.gone_at())

    @mock.patch("sys.stderr", new_callable=io.StringIO)
    def test_an_unread_transcript_is_never_gone(self, err):
        self.post()
        self.answer()
        with mock.patch("board.read_session", side_effect=ValueError("bad line")):
            self.pass_at(0)
        self.assertIsNone(self.gone_at())

    def test_a_closed_workspace_is_gone_unless_a_source_failed(self):
        self.post()
        rows = {k: v for k, v in self.ROWS.items() if k != "workspace:2"}
        for source in sorted(board.HIDES_SESSIONS):
            self.pass_at(0, rows, failed=[source])
            self.assertIsNone(self.gone_at(), source)
        self.pass_at(0, rows)
        self.assertEqual(self.gone_at(), board.iso(self.t0))

    def test_an_exited_claude_is_gone(self):
        self.post()
        rows = {**self.ROWS, "workspace:2": {"ref": "workspace:2", "title": "Fix DNS", "status": "no claude"}}
        self.pass_at(0, rows)
        self.pass_at(board.GONE_AFTER, rows)
        self.assertIn(board.load_carded()["tu-2"]["cards"][0], board.gone_cards())

    def test_a_new_session_in_the_workspace_is_gone(self):
        self.post()
        rows = {**self.ROWS, "workspace:2": {**self.ROWS["workspace:2"], "session": "s9"}}  # /clear
        self.pass_at(0, rows)
        self.assertEqual(self.gone_at(), board.iso(self.t0))

    def test_a_reopened_ask_after_a_withdrawal_went_out_is_carded_again(self):
        docs = self.go_away()
        self.pass_at(board.GONE_AFTER)
        board.mark_withdraw_sent(docs)
        self.reopen()
        _, docmap = self.pass_at(board.GONE_AFTER + 20)
        self.assertEqual(set(docmap.values()), {"tu-2#1"})
        self.assertEqual(board.gone_cards(), docs)  # read until a read confirms the withdrawal

    def test_a_failed_roll_call_source_marks_nothing_gone(self):
        self.post()
        self.answer()
        self.pass_at(0, failed=["claude agents --json"])
        self.assertIsNone(self.gone_at())

    def test_a_failed_ring_or_event_source_still_sees_answers(self):
        self.post()
        self.answer()
        self.pass_at(0, failed=["cmux list-notifications", "cmux events"])
        self.assertEqual(self.gone_at(), board.iso(self.t0))

    def test_only_evidence_seen_again_confirms(self):
        docs = self.go_away()
        answer = self.answered.pop("s2")  # one odd reading, then no evidence
        self.pass_at(board.GONE_AFTER)
        self.assertEqual(board.gone_cards(), {})
        self.answered["s2"] = answer  # seen again: confirmed
        self.pass_at(board.GONE_AFTER + 10)
        self.assertEqual(board.gone_cards(), docs)
        board.close_gone(docs, set())  # read once, still open
        self.reopen()  # seen open, gone long or not: cleared, never withdrawn
        self.pass_at(board.GONE_AFTER + 20)
        entry = board.load_carded()["tu-2"]
        self.assertFalse({"gone_at", "gone_seen", "read_at", "first_read_at"} & set(entry))
        self.assertEqual(board.gone_cards(), {})

    def test_a_hand_written_entry_is_never_gone(self):
        board.write_atomic(board.CARDED, {"tu-9": ["9-qdeadbeef"]})
        board.card_questions({k: v for k, v in self.ROWS.items() if k != "workspace:2"})
        self.assertNotIn("gone_at", board.load_carded()["tu-9"])

    def test_gone_needs_a_pass_gone_after_later(self):
        docs = self.go_away()
        with self.later(board.GONE_AFTER * 10):  # one pass saw it gone, then no passes
            self.assertEqual(board.gone_cards(), {})
        self.pass_at(board.GONE_AFTER - 1)
        self.assertEqual(board.gone_cards(), {})
        self.pass_at(board.GONE_AFTER)
        self.assertEqual(board.gone_cards(), docs)
        board.mark_withdrawn(["tu-2"])  # agent-held cards are the manager's
        self.assertEqual(board.gone_cards(), {})

    def test_a_blip_reopened_keeps_its_card(self):
        self.go_away()
        self.pass_at(board.GONE_AFTER - 1)
        self.reopen()
        self.assertEqual(self.pass_at(board.GONE_AFTER + 60), ([], {}))
        self.assertIsNone(self.gone_at())

    def test_gone_long_but_never_withdrawn_is_not_carded_again(self):
        self.go_away()
        self.pass_at(board.GONE_AFTER)  # no manager: the sweep never read or withdrew it
        self.reopen()
        self.assertEqual(self.pass_at(board.GONE_AFTER + 20), ([], {}))

    def test_a_withdrawn_card_whose_ask_reopens_goes_out_again(self):
        docs = self.confirmed()
        self.reopen()
        _, docmap = self.pass_at(board.GONE_AFTER + 20)
        self.assertEqual(set(docmap.values()), {"tu-2#1"})
        self.assertFalse(set(docmap) & set(docs))
        # Not posted yet: the next pass sends the same re-card, it is not dropped.
        again, _ = self.pass_at(board.GONE_AFTER + 40)
        self.assertEqual(set(w["doc_id"] for w in again), set(docmap))
        board.mark_posted(["tu-2#1"])
        self.assertEqual(self.pass_at(board.GONE_AFTER + 60), ([], {}))
        self.assertNotIn("gone_at", board.load_carded()["tu-2#1"])

    def test_a_closed_entry_is_stripped_then_pruned(self):
        self.confirmed()
        self.assertEqual(board.load_carded()["tu-2"], {"posted": True, "closed_at": board.iso(self.t0 + datetime.timedelta(seconds=board.GONE_AFTER))})
        self.assertEqual(board.gone_cards(), {})
        with self.later(board.GONE_AFTER + board.PRUNE_AFTER - 1):
            board.close_gone(set(), set())
            self.assertIn("tu-2", board.load_carded())
        with self.later(board.GONE_AFTER + board.PRUNE_AFTER):
            board.close_gone(set(), set())
            self.assertNotIn("tu-2", board.load_carded())
            self.assertIn("u-5", board.load_carded())

    def test_a_card_that_never_closes_is_given_up_a_day_after_its_first_read(self):
        docs = self.go_away()
        self.pass_at(board.GONE_AFTER)
        with self.later(board.GIVE_UP * 2):  # never read yet (the read cap): kept
            board.close_gone(set(), set())
            self.assertEqual(board.gone_cards(), docs)
            board.close_gone(docs, set())  # its first read: answered, say
        with self.later(board.GIVE_UP * 3 - 1):
            board.close_gone(docs, set())
            self.assertEqual(board.gone_cards(), docs)
        with self.later(board.GIVE_UP * 3):
            board.close_gone(set(), set())
            self.assertEqual(board.load_carded()["tu-2"], {"posted": True, "closed_at": board.iso(board.NOW)})
            self.assertEqual(board.gone_cards(), {})

    def test_a_card_read_open_or_failed_stays_and_rotates(self):
        ago = lambda m: board.iso(board.NOW - datetime.timedelta(minutes=m))
        old = {"gone_at": ago(10), "gone_seen": ago(5), "posted": True}
        board.write_atomic(board.CARDED, {"a": {**old, "cards": ["a1"]}, "b": {**old, "cards": ["b1"]}})
        self.assertEqual(list(board.gone_cards(1)), ["a1"])
        board.close_gone({"a1"}, set())  # read, not closed (open, answered or an error)
        self.assertEqual(list(board.gone_cards(1)), ["b1"])
        self.assertIn("read_at", board.load_carded()["a"])
        self.assertNotIn("closed_at", board.load_carded()["a"])

    def test_gone_cards_takes_whole_entries(self):
        old = {"gone_at": "2026-10-22T10:00:00Z", "gone_seen": "2026-10-22T10:05:00Z", "posted": True}
        board.write_atomic(board.CARDED, {"a": {**old, "cards": ["a1", "a2"]}, "b": {**old, "cards": ["b1"]}})
        self.assertEqual(board.gone_cards(1), {"a1": "a", "a2": "a"})  # never half an entry
        self.assertEqual(len(board.gone_cards()), 3)

    def test_live_key_survives_a_pruned_link(self):
        self.assertEqual(board.live_key({"k": {}, "k#2": {}}, "k"), "k#2")
        self.assertEqual(board.live_key({"k#1": {}}, "k"), "k#1")
        self.assertEqual(board.live_key({"k": {}, "kx#3": {}}, "k"), "k")

    def test_a_hand_written_ledger_counts_as_posted(self):
        board.write_atomic(board.CARDED, {"tu-2": ["2-qdeadbeef"]})
        self.assertEqual(board.load_carded(), {"tu-2": {"cards": ["2-qdeadbeef"], "posted": True}})
        with open(board.CARDED, "w") as f:
            f.write("[]")
        self.assertEqual(board.load_carded(), {})


class AnsweredEvidence(fixtures.TestCase):
    """read_session's `seen`: the asks a transcript shows answered, positive evidence only."""
    def seen(self, *entries):
        out = set()
        board.read_session("ev", True, [json.dumps(e) for e in entries], seen=out)
        return out

    def test_a_popup_is_answered_by_its_result(self):
        t = time.time()
        q = [typed("go", t - 900, "in-1"), popup("tu-1", [QUESTION], t - 800)]
        self.assertEqual(self.seen(*q), set())
        self.assertEqual(self.seen(*q, answered("tu-1", t - 700)), {"tu-1", "in-1"})  # a popup answer is input too

    def test_a_text_ask_is_answered_by_input_not_a_notice_or_a_running_turn(self):
        t = time.time()
        text = [typed("go", t - 900, "in-1"), said("Merge it?", t - 800), turn_end(t - 800)]
        notice = typed("<task-notification>CI finished</task-notification>", t - 700, "n-1")
        self.assertEqual(self.seen(*text, notice, said("Checking CI", t - 600, end=False)), set())
        self.assertEqual(self.seen(*text, typed("yes", t - 500, "in-2")), {"in-1"})

    def test_an_input_the_manager_typed_is_not_an_answer(self):
        t = time.time()
        text = [typed("go", t - 900, "in-1"), said("Merge it?", t - 800), turn_end(t - 800)]
        sent = typed("yes, merge", t - 500, "in-2")
        with open(board.TYPED_LOG, "w") as f:
            f.write(f"{board.iso(board.when(sent['timestamp']))} workspace:2 {hashlib.sha1(b'yes, merge').hexdigest()}\n")
        self.addCleanup(clean, board.TYPED_LOG)
        self.assertEqual(self.seen(*text, sent), set())
        self.assertEqual(self.seen(*text, sent, typed("go on", t - 400, "in-3")), {"in-1", "in-2"})

    def test_another_sessions_message_is_not_an_answer(self):
        t = time.time()
        text = [typed("go", t - 900, "in-1"), said("Merge it?", t - 800), turn_end(t - 800)]
        nudge = typed("Another Claude session sent a message: still there?", t - 700, "n-1")
        self.assertEqual(self.seen(*text, nudge), set())
        self.assertEqual(self.seen(*text, nudge, typed("yes", t - 500, "in-2")), {"in-1", "n-1"})


class BackgroundAgents(fixtures.TestCase):
    """A session that ended its turn while a background agent it launched is still out
    waits on the agent, not on you, unless it asks you something."""
    REF = "workspace:7"
    DESC = "Review the fixture changes"

    def setUp(self):
        self.now = time.time()
        self.addCleanup(clean, board.CARDED)

    def ago(self, minutes):
        return self.now - minutes * 60

    def row(self, sid, **kw):
        return {"ref": self.REF, "session": sid, "model": "claude-opus-5-5", "title": "Fixtures", **kw}

    def write(self, sid, *parts):
        entries = []
        for p in parts:
            entries += p if isinstance(p, list) else [p]
        return write_transcript(sid, entries)

    def out(self, sid):
        return board.read_session(sid, now=self.now)[1]

    def launched_and_ended(self, sid, *after, reply="Started a review. I'll report back."):
        return self.write(sid, typed("review it", self.ago(25), "in-" + sid),
                          agent_launch("tu-a", "a1", self.DESC, self.ago(10)),
                          said(reply, self.ago(9)), turn_end(self.ago(9)), *after)

    def subagent(self, path, name, minutes):
        sub = os.path.join(board.subagents_dir(path), name)
        os.makedirs(os.path.dirname(sub), exist_ok=True)
        open(sub, "w").close()
        os.utime(sub, (self.ago(minutes), self.ago(minutes)))

    def test_an_agent_launched_and_still_out(self):
        self.launched_and_ended("s-out")
        self.assertEqual(self.out("s-out"), [self.DESC])
        held = []
        self.assertEqual(board.open_asks({self.REF: self.row("s-out")}, held=held), [])
        self.assertEqual([(ref, agents) for ref, _, _, agents in held], [(self.REF, [self.DESC])])

    def test_an_agent_that_reported_back_is_done_and_its_turn_end_asks(self):
        self.launched_and_ended("s-done", agent_report("a1", "tu-a", self.ago(5)),
                                said("Review is clean. Merge?", self.ago(4)), turn_end(self.ago(4)))
        self.assertEqual(self.out("s-done"), [])
        (_, _, ask), = board.open_asks({self.REF: self.row("s-done")})
        self.assertEqual(ask[:2], ("text", "in-s-done"))  # the key stays the input's

    def test_a_failed_or_killed_agent_is_done(self):
        for status in ("failed", "killed"):
            self.launched_and_ended("s-" + status, agent_report("a1", "tu-a", self.ago(5), status))
            self.assertEqual(self.out("s-" + status), [], status)

    def test_a_shells_report_leaves_the_agent_out(self):
        self.launched_and_ended("s-shell", agent_report("bshell1", "tu-bash", self.ago(5)))
        self.assertEqual(self.out("s-shell"), [self.DESC])

    def test_a_report_queued_while_busy_counts(self):
        self.launched_and_ended("s-queued", queued_report("a1", "tu-a", self.ago(5)))
        self.assertEqual(self.out("s-queued"), [])

    def test_two_agents_with_one_still_out(self):
        self.write("s-two", typed("go", self.ago(25)), agent_launch("tu-a", "a1", "First", self.ago(12)),
                   agent_launch("tu-b", "a2", "Second", self.ago(11)), agent_report("a1", "tu-a", self.ago(6)),
                   said("One back.", self.ago(5)), turn_end(self.ago(5)))
        self.assertEqual(self.out("s-two"), ["Second"])
        self.write("s-both", typed("go", self.ago(25)), agent_launch("tu-a", "a1", "First", self.ago(12)),
                   agent_launch("tu-b", "a2", "Second", self.ago(11)), turn_end(self.ago(11)))
        self.assertEqual(board.agents_note(self.out("s-both")), "2 agents running")

    def test_an_agent_whose_transcript_sat_still_thirty_minutes_counts_as_finished(self):
        path = self.write("s-cap", typed("go", self.ago(60)), agent_launch("tu-a", "a1", self.DESC, self.ago(40)),
                          turn_end(self.ago(40)))
        self.assertEqual(self.out("s-cap"), [])  # no transcript of its own: timed from its launch
        self.subagent(path, "agent-a1.jsonl", 1)
        self.assertEqual(self.out("s-cap"), [self.DESC])
        self.subagent(path, "agent-a1.jsonl", 31)
        self.assertEqual(self.out("s-cap"), [])

    def test_without_an_agent_id_the_newest_subagent_transcript_times_it(self):
        launch = agent_launch("tu-a", "a1", self.DESC, self.ago(40))
        del launch[1]["toolUseResult"]["agentId"]
        path = self.write("s-noid", typed("go", self.ago(60)), launch, turn_end(self.ago(40)))
        self.assertEqual(self.out("s-noid"), [])
        self.subagent(path, "agent-other.jsonl", 2)
        self.assertEqual(self.out("s-noid"), [self.DESC])

    def test_an_agent_out_past_the_hard_limit_counts_as_finished(self):
        path = self.write("s-max", typed("go", self.ago(200)), agent_launch("tu-a", "a1", self.DESC, self.ago(190)),
                          turn_end(self.ago(190)))
        self.subagent(path, "agent-a1.jsonl", 0)
        self.assertEqual(self.out("s-max"), [])

    def test_the_row_shows_agent_running_with_its_name(self):
        self.launched_and_ended("s-row")
        for r in (self.row("s-row", status="busy"), self.row("s-row", status="idle", claim="webapp#1")):
            state = board.auto_state(r, None)
            self.assertEqual(state, "agents", r["status"])
            self.assertEqual(board.default_note(r, state), f"agent running: {self.DESC}")

    def test_an_unread_ring_is_waiting_whatever_the_agents_do(self):
        self.launched_and_ended("s-ring")
        self.assertEqual(board.auto_state(self.row("s-ring", status="idle", claim="webapp#1", waitingMin=2), None),
                         "waiting")

    def test_a_reply_that_asks_you_something_is_carded_with_an_agent_out(self):
        self.launched_and_ended("s-asks", reply="The review runs in the background.\n\nShould I push the fix now?")
        self.assertEqual(self.out("s-asks"), [self.DESC])
        state = board.auto_state(self.row("s-asks", status="idle", claim="webapp#1"), None)
        self.assertNotEqual(state, "agents")
        held = []
        (_, _, ask), = board.open_asks({self.REF: self.row("s-asks")}, held=held)
        self.assertEqual((ask[0], held), ("text", []))

    def test_a_popup_while_an_agent_is_out_still_gets_a_card(self):
        self.write("s-pop", typed("go", self.ago(25)), agent_launch("tu-a", "a1", self.DESC, self.ago(10)),
                   popup("tu-q", [QUESTION], self.ago(9)))
        self.assertEqual(board.auto_state(self.row("s-pop", status="waiting"), None), "waiting")
        self.assertEqual(board.auto_state(self.row("s-pop", status="busy"), None), "working")
        _, docmap = board.card_questions({self.REF: self.row("s-pop")})
        self.assertEqual(set(docmap.values()), {"tu-q"})

    def withdrawn(self, sid, launch=10):
        """A text card posted, then withdrawn once an agent (launched `launch` minutes ago,
        its own transcript written just now) went out. Returns (rows, first card's doc ids,
        the transcript so far)."""
        start = [typed("tidy the fixtures", self.ago(launch + 15), "in-k"),
                 said("Done. Merge when you like.", self.ago(launch + 14)), turn_end(self.ago(launch + 14))]
        self.write(sid, *start)
        rows = {self.REF: self.row(sid)}
        writes, docmap = board.card_questions(rows, [])
        board.mark_posted(set(docmap.values()))
        # A CI notice wakes it, and it launches a review.
        later = start + [typed("<task-notification>CI finished</task-notification>", self.ago(launch + 2))] \
            + agent_launch("tu-a", "a1", self.DESC, self.ago(launch)) + [said("Reviewing first.", self.ago(launch)),
                                                                         turn_end(self.ago(launch))]
        self.subagent(self.write(sid, *later), "agent-a1.jsonl", 0)
        withdraw = []
        self.assertEqual(board.card_questions(rows, withdraw), ([], {}))
        docs = [w["doc_id"] for w in writes]
        self.assertEqual(withdraw, [(self.REF, "Fixtures", docs, [self.DESC], "in-k")])
        board.mark_withdrawn(["in-k"])
        again = []
        board.card_questions(rows, again)
        self.assertEqual(again, [])  # once per card
        return rows, docs, later

    def reposted_once(self, rows, docs):
        fresh, docmap = board.card_questions(rows, [])
        self.assertEqual(len(fresh), 1)
        self.assertNotEqual(fresh[0]["doc_id"], docs[0])
        self.assertEqual(list(docmap.values()), ["in-k#1"])
        board.mark_posted(["in-k#1"])
        self.assertEqual(board.card_questions(rows, []), ([], {}))  # once per withdrawal

    def test_a_withdrawn_card_comes_back_once_its_agent_reports(self):
        rows, docs, later = self.withdrawn("s-wd")
        self.write("s-wd", *later, agent_report("a1", "tu-a", self.ago(5)), said("Review clean.", self.ago(4)),
                   turn_end(self.ago(4)))
        self.reposted_once(rows, docs)

    def test_a_withdrawn_card_comes_back_after_a_queued_report(self):
        rows, docs, later = self.withdrawn("s-wdq")
        self.write("s-wdq", *later, queued_report("a1", "tu-a", self.ago(5)))
        self.reposted_once(rows, docs)

    def test_a_withdrawn_card_comes_back_when_its_agent_goes_quiet(self):
        rows, docs, _ = self.withdrawn("s-wdc", launch=40)
        self.subagent(board.transcript_path("s-wdc"), "agent-a1.jsonl", 31)
        self.reposted_once(rows, docs)

    def test_a_withdrawn_card_comes_back_past_the_hard_limit(self):
        rows, docs, _ = self.withdrawn("s-wdm", launch=170)
        with mock.patch.object(board, "AGENT_MAX", 160 * 60):  # its transcript is still fresh
            self.reposted_once(rows, docs)


class Small(fixtures.TestCase):
    def test_write_atomic_leaves_no_temp_file(self):
        path = os.path.join(fixtures.ROOT, "atomic", "x.json")
        board.write_atomic(path, {"a": 1})
        self.assertEqual(os.listdir(os.path.dirname(path)), ["x.json"])
        with open(path) as f:
            self.assertEqual(json.load(f), {"a": 1})

    def test_context_warning_tracks_the_compact_level(self):
        for value, want in (("40", 37), (None, 70), ("60", 70), ("junk", 70)):
            env = {"CLAUDE_AUTOCOMPACT_PCT_OVERRIDE": value} if value else {}
            with mock.patch.dict(os.environ, env):
                if not value:
                    os.environ.pop("CLAUDE_AUTOCOMPACT_PCT_OVERRIDE", None)
                self.assertEqual(board.context_warn(), want, value)


class DailyHelpers(fixtures.TestCase):
    def test_local_midnight_in_a_london_summer(self):
        with mock.patch("board.LOCAL_TZ", ZoneInfo("Europe/London")):
            self.assertEqual(board.local_midnight("2026-07-01"), "2026-06-30T23:00:00Z")
        with mock.patch("board.LOCAL_TZ", ZoneInfo("America/New_York")):
            self.assertEqual(board.local_midnight("2026-12-01"), "2026-12-01T05:00:00Z")

    def test_tasks_and_ticks(self):
        base = board.tasks_of("- [x] write the plan\n- [ ] apply to dev\n- [ ] apply to prod\n")
        self.assertEqual((base["done"], base["total"]), (1, 3))
        now = board.tasks_of("- [x] Write the plan\n- [x] apply to dev\n- [ ] apply to prod\n- [x] new and done\n")
        # An edited done task is not a tick; an open one ticked, and a new done one, are.
        self.assertEqual(board.ticked_since(base, now), ["apply to dev", "new and done"])

    def test_items_an_mr_names(self):
        mr = {"text": "Fix it\nCloses #1234 and &7", "branch": "me/55-thing"}
        with mock.patch("board.EPIC_PREFIX", "webapp&"), mock.patch("board.ISSUE_PREFIX", "board#"):
            self.assertEqual(board.items_of_mr(mr, {"7"}, {"55", "1234"}), ["board#55", "board#1234"])
            self.assertEqual(board.items_of_mr({"text": "webapp&7", "branch": "x"}, {"7"}, set()), ["webapp&7"])

    def test_waiting_minutes_cap_each_gap(self):
        calls = [{"at": "2026-10-23T09:00:00Z", "sessions": [{"ref": "workspace:2", "title": "DNS", "state": "waiting"}]},
                 {"at": "2026-10-23T11:00:00Z", "sessions": [{"ref": "workspace:2", "title": "DNS", "state": "waiting"},
                                                             {"ref": "workspace:3", "title": "Docs", "state": "working"}]}]
        out = board.waited_on_user(calls, "2026-10-23T11:10:00Z")
        self.assertEqual(out, {"total_min": 40, "rollcalls": 2, "by_session": {"DNS": 40}})

    def test_report_leads_with_a_tldr(self):
        r = {"verified": [{"ref": "#1", "title": "t", "from": None}], "merged": [], "new_mrs": [], "moved": [],
             "closed": [], "opened": [], "ticked": [], "reviews": [], "decisions": None, "waited": None,
             "gaps": [], "reconstructed": False}
        md = board.report_md(r)
        self.assertTrue(md.startswith("**TL;DR:** 1 item moved to Verification. 0 MRs merged and 0 opened."))
        self.assertIn("- #1 t (from no state)", md)


if __name__ == "__main__":
    unittest.main()
