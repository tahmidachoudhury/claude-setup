---
name: deliver
description: >-
  Take one GitLab work item end to end: pick it from the board (with a recommendation) or create
  it when the user describes new work, firm up its plan, implement it with evidence-checking
  agents, QA the result (re-validating assumptions, running it locally or in the browser where
  possible), open an MR, have a fresh agent review it, hand it over ready to merge, validate it
  once a human has merged, and post the closing note that moves the item to the verification
  state for the approver to close. Use when the user says "deliver something", "take an item end
  to end", "ship the next item", or runs `/deliver`, optionally with a ref (`/deliver team&12`,
  `/deliver board#34`). `/deliver --batch` (or "clear the board", "batch the top issues") runs
  batch mode: agree about ten issues, then work them in parallel, one ready-to-merge handover per
  MR. Attended, the user at the gates. Settings come from ~/.claude/workflow.yaml. Mutates GitLab
  only at explicit gates; never merges and never closes an item.
---

# deliver

BLUF first, at every gate: one line saying where the pipeline is and what you need from the user
("Picked #422, plan needs one decision on the cache key", "MR api!311 QA'd and reviewed clean,
ready to merge").

You are taking exactly one work item from the board all the way to the verification state. Six
phases, three gates: **pick**, **plan**, **handover**. You never merge and never close: the user
or the MR's author merges, and the approver closes the item after reading the closing note. The
user is present, so ask at the gates and prompt for missing information instead of deferring,
and permission prompts are fine. Between gates, work; do not narrate.

Agent budget: the default run uses three fresh-context agents (implementer, QA, MR reviewer).
Scale the implementer to two or three only when the item genuinely splits; ask before anything
like five or more.

## Settings and GitLab facts

Read `~/.claude/workflow.yaml` first; if it is missing, say so and stop. This skill uses the same
names as whats-next (`HOST`, `ME`, `EPIC_GROUP`, `ISSUE_PROJECT`, `STATES`, `PRIORITIES`; see the
table in `~/.claude/skills/whats-next/SKILL.md`, Settings), plus:

| Name | Key |
|---|---|
| `REVIEWER` | `people.reviewer`: the GitLab username requested as MR reviewer |
| `APPROVER` | `people.approver`: who closes verified items and runs shared or production applies |
| `PREFIX` | `branch_prefix`: every branch starts with it |
| `VERIFY` | `labels.states.verification`, `IN_PROGRESS` = `labels.states.in_progress` |

Reuse the whats-next data layer for reads: open its "Data sources" section for the queries
rather than re-deriving them. The short version: pass `--hostname HOST` to `glab api`, and
prefix subcommands (`glab mr create`, `glab repo clone`) with `GITLAB_HOST=HOST`. Epics are
work-items GraphQL, issues are REST. If the board is ranked, read the stored order, never
re-derive it. Links always come from the item's own `webUrl`/`web_url`. Stop parsing glab stdout
at `[glab]`.

Board mutations (labels, comments, descriptions) follow `references/gitlab-board-api.md`.

## Phase 1 - Pick (GATE 1, read-only)

If the user passed a ref, fetch that item, confirm it back in one line, and go to Phase 2.

If the user describes **new work with no item yet**, create the item instead of picking one. Use
an epic for planned new work and an issue for unplanned, reactive work. Draft the description
with a TL;DR line, then the current state, the desired state, and how done will be proven. Label
it to match its siblings and assign it to `ME`. Show the user the draft and create it only on
their confirmation; that confirmation is this gate.

Otherwise pull the open epics and board issues (whats-next queries) and shortlist the best
**deliverable** candidates: well scoped, unblocked, and finishable end to end in one attended
session. Respect the stored ranking, and check the user's memory index for context the board
does not carry. Before the popup, show the board honestly: the **top 5 epics and top 5 issues by
the stored ranking**, one line each, ref linked from its own URL, with in-flight or blocked status
marked, so the user sees where the shortlist came from and what was skipped and why. Then
present the top candidates with **AskUserQuestion**, recommended pick first with one-line
reasoning per option (the tool caps at four options; name any near-misses in the prose above
it). Discrete choices go through AskUserQuestion; open-ended review stays prose.

For an **epic**, the delivery unit is one coherent slice: the next unchecked task or child item,
or a slice you propose. Confirm the slice at this same gate. For an **issue**, the unit is the
whole item.

The moment the user confirms the item (or slice), hand them the session rename to type,
verbatim on its own line: `/rename <Type> <number> - <short summary>`, for example `/rename Issue
428 - Renew TLS certs`. `/rename` is human-only; hand it over and move on.

## Phase 2 - Plan review (GATE 2)

Read the item body and its comments. For an **epic**, first check the description answers what
problem it solves, who needs it, the main risks and how done will be proven. Ask the user for
whatever is missing, with a proposed answer for each, before judging the slice. Cross-check the
memory index at item level: the board wins on state, memory wins on nuance.

Then judge the plan on three axes and say what you found:

- **Current**: does the current state in the description still match reality? Verify against the
  real thing (the repo, `glab api`, read-only cloud or cluster queries) rather than trusting the
  text.
- **Sufficient**: is the path to the desired state specified, or does it hide decisions? Surface
  each hidden decision to the user now, not mid-implementation.
- **Testable**: write the **acceptance criteria** before any work starts, "done plus how we will
  prove it", each a checkable fact (a test passes, a `terraform plan` is clean, an endpoint
  answers, a pipeline is green). These criteria drive Phase 4 (QA) and Phase 6 (post-merge
  validation), so make them mechanical.

List the **assumptions** the plan rests on, the things that must be true for it to work. These
get evidence-checked twice (Phases 3 and 4).

Missing information: AskUserQuestion for discrete choices, prose for open questions. Once agreed,
update the item description (work-items GraphQL for epics, REST for issues; pass long bodies
with `-F description=@body.md`, capital `-F` reads files) so the plan on the board matches the
plan being executed. Move the item to `IN_PROGRESS` if it is not there. Then start work; the gate
is passed.

## Phase 3 - Implement (agents)

One fresh-context `general-purpose` implementer agent by default; model on merit. The brief
template is in [references/agent-briefs.md](references/agent-briefs.md). Fill it completely:
agents share none of your context.

Non-negotiables the brief carries:

- **Evidence first**: before building on any Phase 2 assumption, verify it. If one fails, STOP
  and report back; never work around a broken assumption.
- Repo rules: work in a `git worktree` if the checkout is shared with other sessions, branch
  `PREFIX<slug>`, match surrounding style, human-tone commits, no emojis, no AI attribution,
  never push the default branch. Push the branch. **No MR yet**: the MR comes after QA.
- **Testability**: shape the change so it can be proven. Add or extend tests where the repo has
  them, keep a `terraform plan` or runnable output as the demonstration otherwise, and return the
  evidence with the summary, not just "done".
- **Regression encoding**: a bug fix carries a test that failed before the fix and passes after,
  at the lowest tier that can express it, wherever the repo has a harness. If the only proof was
  manual, say so; QA weighs whether to codify it.

**In-flight decisions.** Implementation still surfaces genuine decisions (design, scope, naming,
a product rule), and the brief tells the agent to STOP on them. When that happens, list every
open decision once so the user sees the full scope, then work through them ONE per
AskUserQuestion popup, recommended lean first. Never batch several decisions into one prompt and
never apply defaults wholesale. Record each ruling on the work item as it is made, then resume
the implementer with SendMessage.

When the agent returns, read the diff and the evidence yourself before handing to QA.

## Phase 4 - QA (agents)

One fresh-context QA agent, briefed from the same reference file. Its job is to falsify the work,
not to confirm it:

- **Re-validate the assumptions independently**: same list, fresh eyes, real evidence.
- **Check every acceptance criterion** from Phase 2, running the change for real where possible:
  a local run (start local Docker first if it is stopped), `terraform plan`, a test run, curl
  against a locally run service. For web surfaces use Claude in Chrome; load all needed browser
  tools in ONE ToolSearch call and avoid elements that trigger browser dialogs.
- **Bug fixes**: confirm the regression test exists and catches the bug (run it with the fix
  reverted or stashed; it must fail, then pass with the fix restored).
- **UI-visible changes**: capture before (default branch) and after (the branch) screenshots of
  the affected surface; they go into the MR in Phase 5.
- Verdict per criterion: **proven / not proven / not provable locally** (with what would prove it
  after the merge).

Then run `/code-review` on the diff. QA failures loop back to Phase 3: continue the same
implementer with SendMessage for anything substantive, fix inline only if trivial. Do not open an
MR with a failing criterion or an unresolved review finding.

## Phase 5 - MR and review (GATE 3, the handover)

Create the MR, not a draft, since this one is meant to merge:
`GITLAB_HOST=HOST glab mr create --fill --assignee ME --reviewer REVIEWER` from the repo. The
description reads like a colleague wrote it: short prose, what and why (the `mr-style-guard` hook
enforces the rest). Link the work item so the MR closes into it. Attach the evidence: a
UI-visible change gets the QA screenshots uploaded into the description (`glab api
"projects/<id>/uploads" -F "file=@<path>"`, then the returned markdown); a backend-only change
gets the key test or plan output quoted instead.

Spawn one fresh-context **MR reviewer agent**, briefed adversarially (template in the reference
file): read the diff cold, judge it against the acceptance criteria and the item's desired state,
and hunt for what QA missed. It reports findings; it never approves or merges.

**Then do the final review yourself, always.** After the reviewer's findings are resolved, read
the MR diff end to end before presenting the gate: `glab mr diff <iid> -R <group/project>` or
`git diff origin/<default>...HEAD` in the worktree. Check what only the orchestrator can: that the
diff matches the rulings made at the gates, that comments and descriptions carry the facts learnt
in QA rather than the pre-QA story, and that nothing rode in that no agent had context to
question. Never hand over an MR whose diff you have not read, and say in the gate summary what
your own pass found (even "nothing").

Present to the user, BLUF first: one line (what shipped, QA verdict, reviewer verdict, MR link),
then the criteria verdicts in prose, then any findings, ending "ready to merge: <link>". **Never
merge**, not even on "merge" or a menu pick; never offer merging as an option. Wait. The user
saying "merged", or the MR showing as merged, moves you on.

## Phase 6 - Post-merge validation and closing note

Prove the merge landed, against the same acceptance criteria:

- Watch the default-branch pipeline to green (`glab ci list -R <group/project>`).
- Verify the runtime effect the change should have: the deployment synced and healthy, the
  endpoint answering, the scheduled job present. For Terraform, always run `terraform plan` and
  read it first. Run the apply yourself only on a lower-environment root; for a shared or
  production root, hand `APPROVER` the plan and apply commands verbatim and wait. Validation then
  reads the applied state.

**On pass**: post a closing note on the work item and add the `VERIFY` label. The note leads with
a TL;DR, then says what changed (MR links), how each acceptance criterion was proven, and
anything left. Leave the item open; the approver closes it after reading the note. For an epic
slice, tick the checkbox and comment progress on the epic instead, and say what is left; the
closing note comes when the last slice lands.

Then close out the run: raise an issue or epic for any follow-up work the run spawned (Phase 1
conventions), never a TODO in prose; update any canonical doc a ruling touched; remove the task
worktree if one was created (never a dirty one without asking); save new gotchas and project
state to memory.

**On fail**: report what broke, leave the column alone, propose the fix (usually a Phase 3 loop on
a follow-up branch).

## Batch mode (`/deliver --batch`)

The single-item flow is the default. Batch mode clears the issues board: the user agrees a set
of about ten issues, and the run works them all, in parallel, to the same standard. Everything in
the six phases still applies per item; this section says only what changes.

**Model.** Every agent in batch mode runs on Opus: pass `opus` to the Agent tool.

**Pick (GATE 1).** Pull the ranked open issues (whats-next queries). Show the board honestly in
prose, then run the agreement as a tabbed AskUserQuestion, one tab per cluster of related issues
(same repo or system), multiSelect, recommended items first, each option one line of scope. Ten is
the target, not a cap; the user decides. Leave out anything that needs a person to consult or a
decision only the user can make. Fetch every agreed issue's body and comments to
`<scratchpad>/batch/<iid>.md` and label them `IN_PROGRESS`. An issue whose comments already say
"done, proposing to close" gets a live re-check and, if it holds, a closing note and `VERIFY`,
never a fresh implementer.

**Plan (GATE 2).** One tabbed AskUserQuestion for every hidden decision across the batch, before
any agent starts, so no implementer stops on a ruling that could have been made here. Acceptance
criteria come from each issue body when it has them; write them into the brief otherwise.

**Implement.** Cluster the issues by repo into implementer agents, three to five in parallel,
each briefed from `references/agent-briefs.md` with every agreed issue file path and the rulings.
One worktree per repo per agent, `PREFIX<slug>` branches, one commit per issue, push, no MRs.
Shared checkouts are never touched directly. Library-then-consumer changes go on two branches and
the brief says which merges first.

**Review.** When an implementer reports, read every diff yourself, open the MRs, and spawn one
adversarial reviewer per group of MRs. Findings go back to the same implementer by SendMessage,
never fixed by the orchestrator except one-line prose. Every MR gets a second review round after
fix-ups, which checks the findings are resolved and reviews any new code. Findings outside the
MR become issues at once (Phase 1 conventions), not TODOs.

**Handover (GATE 3).** Present MRs as they clear review, several per gate is fine, each with its
own one-line verdict, your own read, pipeline status, and "ready to merge: <link>". State any
required merge order. Never merge; move each item on as the user reports it merged.

**Post-merge.** Run every validation the criteria name, in the safe order: lower environments
first, client-facing environments last, one deployment at a time. Before syncing an app that has
been out of sync for weeks, check the Secrets and ConfigMaps it needs exist: a long-unsynced app
applies everything on its next sync. Post each issue's closing note and move it to `VERIFY` as
its evidence lands; anything whose proof is a future event stays in its column, with the event
named.

**Close out.** One memory file for the run (what reached verification, what merged, what is
pending on the user, follow-ups raised), gotchas as their own memories, worktrees removed, and a
final BLUF listing what is the user's to do plus a linked list of the items now waiting on the
approver.

## Always

Never merge and never close; a failed validation never reaches `VERIFY`. No emojis, no em dashes,
no AI attribution anywhere outward: commits, MRs, board text, comments. TL;DR first in every
report and every board comment. Treat client-facing environments as at least as critical as
production, and flag anything touching them at the plan gate, not at QA. Agents get every fact in
the brief; they share none of your context. Acceptance criteria are written once, at the plan
gate, and reused unchanged at QA and after the merge.
