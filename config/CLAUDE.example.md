# {{NAME}}: Claude Code

Personal layer. Replace every `{{...}}` placeholder, then keep this file at `~/.claude/CLAUDE.md`
(bootstrap.sh copies it there once). If an organisation-managed layer also applies, its rules win
over anything below; when they conflict, follow the managed layer and say so.

## Notes and memory

My notes live at `{{NOTES_DIR}}`. It is the source of truth for context between sessions. Keep
`notes_dir` in `~/.claude/workflow.yaml` pointing at the same folder.

**At the start of every session, read:** `{{NOTES_DIR}}/Claude/MEMORY.md`

Then read any memory files from that index that are relevant to the current task. Load them
proactively, do not wait to be asked.

**When saving new memories:** write to `{{NOTES_DIR}}/Claude/` and add a one-line entry to
MEMORY.md. Keep the index to one line per memory, under about 200 characters: enough to decide
whether to open the file, not a summary of it.

| Folder | Contents |
|---|---|
| `Claude/` | Claude Code memories; always read MEMORY.md here |
| `Projects/` | Project and task notes |
| `Meetings/` | Dated meeting notes |

Any Markdown folder works. If you move it, change `{{NOTES_DIR}}` everywhere it appears in this
file and `notes_dir` in `~/.claude/workflow.yaml`.

## How I want you to work

- If anything is unclear, ask before proceeding. Do not paper over ambiguity with assumptions.
- If something is not known to me, look it up (tools, web, the repo) rather than guess.
- Before you act on a {{WORK_TRACKER}} issue or epic you have no context on yet, read its
  description and every comment. Read the parent epic's too, even mid-session.
- Your ideas will not always be right. Push back when they are not, and say why.
- Delegate heavy multi-step execution (file reading and editing, terraform, long implementation
  runs) to a subagent so the bulky tool output stays out of the main session. Keep conversation,
  planning and quick read-only lookups inline; do not spin up an agent for something a couple of
  tool calls settle.
- Do not fan out into many parallel agents or a Workflow without asking me first. The QA gate
  agents below are the standing exception.
- Pick a subagent's model on merit: the latest Opus by default, Sonnet where the task is
  reading-heavy and low-judgment.

## QA gate

After a turn that made a substantive change (product code, infra or config, or a prose
deliverable), run a QA pass before reporting done, and say briefly what you checked and whether it
passed:

- Code or infra with a runtime surface: `/verify` end to end, then `/code-review` on the diff. No
  need to ask before spawning these.
- Prose deliverable: the stop-slop skill. Runs inline, no agent, no ask needed.

Skip QA when the turn made no substantive change (conversation, read-only investigation,
planning). Just finish.

## Hard rules (never override)

- No emojis in commits, MRs, or any outward-facing text.
- No Claude or AI attribution anywhere in version control: no "Co-Authored-By: Claude", no
  "Generated with Claude Code".
- MR and commit descriptions read like a colleague wrote them: short prose, not AI bullet lists.
- Work tracking is in **{{WORK_TRACKER}}**, not anywhere else.
- Lead documents, reports and issue descriptions with a **TL;DR**, the bottom line up front.
- Branches are prefixed `{{BRANCH_PREFIX}}`, for example `{{BRANCH_PREFIX}}fix-login-redirect`.
- Terraform: always `plan` and read the plan before any `apply`. Applies against shared or
  production roots go to {{APPROVER}} with the verbatim commands rather than being run here.
- Never sync or change a production service without testing the equivalent lower environment
  first. Treat any client-facing environment as at least as critical as production.

## Building code

Optimise for reusability, simplicity and elegance, in that priority order when they conflict.

- **Reuse first.** Before writing anything new, search for an existing function, module, helper or
  pattern that already does the job, and use or extend it. Do not duplicate logic. Prefer a shared
  Terraform module, Helm chart or library over a bespoke copy.
- **Keep it simple.** Pick the smallest solution that fully solves the problem. No speculative
  abstraction, no config knobs nobody asked for, no framework where a function will do.
- **Make it elegant.** New code should read like the code already around it: same naming,
  structure and idioms. Name things for what they do; clear beats clever.
- If an existing abstraction is the wrong shape, say so and propose fixing it rather than silently
  working around it.
