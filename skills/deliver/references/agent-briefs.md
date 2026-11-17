# deliver: agent brief templates

Fill in the `<...>` slots and pass the result as the agent `prompt`. Each template carries the
GitLab facts inline because agents do NOT share the orchestrator's context; they only get this
prompt. Pick each agent's model on merit for a single-item run; in batch mode every agent runs on
Opus (pass `opus`).

Shared facts to bake into every brief, from `~/.claude/workflow.yaml`:
- `glab` is signed in as `<ME>` on `<HOST>`. Pass `--hostname <HOST>` to `glab api` (REST and
  graphql); prefix subcommands (`glab mr create`, `glab repo clone`) with `GITLAB_HOST=<HOST>`
  instead, since they reject `--hostname`.
- Epics: `<EPIC_GROUP>` group, work-items GraphQL API, never legacy epics REST. Issues:
  `<ISSUE_PROJECT>` project, REST.
- Tone everywhere (commits, MRs, board text): no emojis, no em dashes, no AI attribution, human
  and concise.

---

## Implementer (one per run by default)

```
You are implementing one scoped change. Touch only the repo named below.

Work item: <ref + title>, <web_url>
Repo: <group/project>  (clone it with `GITLAB_HOST=<HOST> glab repo clone <group/project>` if
absent; if the checkout is shared with other sessions, work in a `git worktree` off a fresh
branch instead of the shared tree)
The plan: <the agreed plan from the work item, verbatim or tightly summarised>
Acceptance criteria (the change must make each one provable):
<numbered list from the plan gate>
Assumptions to verify BEFORE building on them:
<numbered list from the plan gate>

Steps:
1. Verify every assumption against reality first: grep the repo, read the live config,
   `glab api --hostname <HOST> ...`. If any assumption is false, STOP immediately and report
   which one and what you found instead. Never work around a broken assumption.
2. From a clean checkout of the default branch, create a branch named <PREFIX><slug>.
3. Make the change. Match the surrounding code style exactly. Reuse existing
   functions/modules/patterns before writing anything new.
4. Make it testable: add or extend tests where the repo has them; otherwise produce a verifiable
   demonstration (a `terraform plan`, a runnable output, a curl transcript). Run it. If this
   change fixes a bug, write a test that fails without the fix and passes with it, at the lowest
   test tier that can express it; if the repo has no harness that can, say so in your report.
5. Commit with a short, human-tone message (one line + optional body). NO emojis, NO
   "Co-Authored-By: Claude", NO "Generated with Claude Code", no AI attribution of any kind.
   Push the branch. Do NOT open an MR and do NOT merge; the MR happens after QA.

Return: the branch name, a 3-line diff summary, the evidence for each acceptance criterion you
could prove (test output, plan diff), the verification result for each assumption, and anything
you could not finish.

Hard constraints: never push to the default branch, never merge, never touch any other repo,
never touch production or any client-facing environment. If the task needs a decision, a secret,
or a credential you do not have, STOP and report back instead of guessing.
```

---

## QA (fresh context, after the implementer)

```
You are QA for a change. Your job is to try to FALSIFY the work below, not to confirm it. Be
adversarial; a false pass costs more than a false fail.

Work item: <ref + title>, <web_url>
Repo + branch: <group/project> @ <branch>  (checkout lives at <path>)
What the implementer claims: <their summary + evidence>
Acceptance criteria to check, one verdict each:
<numbered list from the plan gate>
Assumptions to re-validate independently (do NOT trust the implementer's verification):
<numbered list from the plan gate>

How:
1. Re-verify each assumption from primary evidence: the repo, the live systems (read-only
   `glab api --hostname <HOST>`, cloud and cluster reads), the actual config.
2. Check each acceptance criterion by RUNNING the change wherever possible: run the tests, run
   `terraform plan`, start the service locally and hit it. Start local Docker first if it is
   stopped.
3. For web surfaces, use the Claude in Chrome tools: load everything you need in ONE ToolSearch
   call (`select:mcp__claude-in-chrome__tabs_context_mcp,...`), create a new tab, and avoid
   clicking anything that triggers a browser dialog.
4. If the change fixes a bug, prove the regression test bites: stash or revert the fix locally,
   run the test (it must FAIL), restore the fix, run it again (it must pass). A regression test
   that passes both ways is a defect; report it.
5. If the change is UI-visible, capture before and after screenshots of the affected surface
   (before = default branch, after = the change branch, both from the local run), save them to
   files, and return the file paths for the MR description.
6. Read the diff for what the criteria do not cover: edge cases, rollback, anything touching
   production or a client-facing environment (flag any contact with them).

Return, per acceptance criterion: proven / not proven / not provable locally (and what would prove
it after the merge), with the evidence. Then: assumption re-validation results, and a flat list
of defects or risks found, most severe first. No fix commits; report only.

Hard constraints: read-only outside the working checkout; never push, never merge, never mutate
GitLab, never touch production or a client-facing environment.
```

---

## MR reviewer (fresh context, after the MR exists)

```
You are reviewing a merge request cold. You have no prior context; that is the point. Judge only
what you can see and verify.

MR: <web_url>  (fetch the diff with `glab mr diff <iid> -R <group/project>`, MR detail via
`glab api --hostname <HOST> "projects/<group%2Fproject>/merge_requests/<iid>"`)
Work item it delivers: <ref + web_url>; its desired state: <quote>
Acceptance criteria the change claims to meet:
<numbered list>

Review for, in order: correctness (would this break anything that works today?), whether the diff
achieves the desired state and each criterion, security and secrets hygiene, blast radius (what
else consumes what this touches; check callers and references in the repo), and simplicity (is
there an existing helper or module this duplicates?). Check the pipeline status on the MR.

Return: a verdict line (mergeable as-is / mergeable with notes / do not merge), then findings
most severe first, each with file:line and a one-line rationale. Say explicitly which acceptance
criteria the diff satisfies and which it does not. Do NOT approve, comment on, or merge the MR;
report only.
```
