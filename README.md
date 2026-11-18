# claude-setup

**TL;DR:** run `./bootstrap.sh`, then fill in `~/.claude/CLAUDE.md` and `~/.claude/workflow.yaml`.
Claude Code then picks up the settings, hooks and four skills in this repo.

Nothing in the repo names an organisation. Anything specific to you or your team goes in those two files and in `~/.claude/voice-profile.md`. Bootstrap creates all three once, and git never sees them. If you're moving off a setup with an org-managed layer, read the last section, since that layer set rules this repo only partly covers.

## What is in it

```
bootstrap.sh             links the repo into ~/.claude and seeds your personal files
settings.json            permissions, hook wiring, status line, auto-mode hints
statusline.py            model, context and rate-limit bars
config/
  CLAUDE.example.md      personal CLAUDE.md template ({{...}} placeholders)
  workflow.example.yaml  GitLab host, groups, labels, people, branch prefix, notes folder
docs/logseq.md           Logseq notes graph: install, sync options, how Claude uses it
claudish/chat-brief.txt  brief for the chat-reply rewrite hook
githooks/pre-commit      blocks commits that add something shaped like a secret
hooks/                   the eight hooks settings.json wires up, voice-text-pass.py (a CLI
                         and library the voice hooks share) and tests/
skills/
  deliver/               one work item from the board to verification, with gates
  whats-next/            a ranked "what next" from the board and your MRs
  manager/               cmux session manager, its board pages and local monitoring
  stop-slop/             prose clean-up and the voice pass (MIT, Hardik Pandya)
```

The three guards, `mr-style-guard`, `residue-guard` and `voice-commit-guard`, check `git commit` and `glab` MR, issue and comment writes. They look for emojis, AI attribution, chat residue and prose that skipped the voice pass. `deslop-check` warns about AI tells in Markdown. `qa-gate` nudges a QA pass after a turn that edited files.

`voice-md-pass` and `voice-display` rewrite outward Markdown and long chat replies through Sonnet with `claude -p`, so they spend tokens. `VOICE_PASS_SKIP=1` turns the file pass off. To drop the chat rewrite, remove the `MessageDisplay` entry from settings.json. `notes-sync` pulls your notes repo at session start and pushes it at session end.

Each file in `hooks/tests/` runs on its own with `python3`. Run the manager's tests with `python3 -m unittest` from `skills/manager/scripts`.

## Install

```bash
git clone <this repo> ~/repos/claude-setup
~/repos/claude-setup/bootstrap.sh
```

Bootstrap needs git and python3. glab is optional, but the GitLab skills use it. Bootstrap symlinks settings.json, statusline.py, hooks/, claudish/ and each skill into `~/.claude`. It renames anything real in the way to `*.pre-bootstrap`. It copies the two files in `config/` and the stop-slop voice profile template to `~/.claude/CLAUDE.md`, `~/.claude/workflow.yaml` and `~/.claude/voice-profile.md` only when those don't exist, so a re-run never touches your edits. If one of them is a symlink, bootstrap leaves it alone and warns you where it points. It also sets this repo's `core.hooksPath` to `githooks/`. Re-run it after you add a skill.

Then:

1. Set up your notes folder as a Logseq graph with [docs/logseq.md](docs/logseq.md). Claude keeps its memories there as linked pages.
2. Replace every `{{...}}` in `~/.claude/CLAUDE.md`: your name, notes folder, work tracker, branch prefix and approver.
3. Fill in `~/.claude/workflow.yaml`.
4. Rewrite `~/.claude/voice-profile.md` to describe how you write. The voice pass imitates it.
5. Review the allow list in settings.json. Everyone who uses the repo shares that file. Put organisation-specific auto-mode hints (trusted hosts, cloud, protected environments) in your own fork.

## workflow.yaml

The deliver and whats-next skills read everything team-specific from `~/.claude/workflow.yaml`. That includes the GitLab host and your username, epic group and optional epic board, and issue project. It also holds the MR groups and other teams' groups, where only your assigned items count. The rest is the state and priority labels, reviewer and approver, branch prefix and docs site.

The notes-sync and voice hooks read `notes_dir` from it. `CLAUDE_NOTES_DIR` overrides it, and the default is `~/notes`. Keep it in step with the notes path in your CLAUDE.md. The manager skill takes its GitLab scope from its own `MANAGER_*` environment variables. `skills/manager/references/board.md` describes them.

## Skills: generalised and left out

deliver and whats-next now read workflow.yaml. The original board names, people, label meanings and dates are gone. The steps that called other skills (epic planning, item templates, quick-win triage) are now short inline steps.

The manager's code is unchanged apart from its MR page, which now needs `MANAGER_MR_GROUP` set. Its tests use made-up data. stop-slop is third-party (MIT, Hardik Pandya, licence kept) with local additions. Its voice profile is now a neutral template, and the writing samples are gone.

This repo leaves out six skills because they encode one employer's board and systems:

- `plan` grooms epics against that team's epic template and planning questions.
- `pm-quickwins` triages and delegates that board's quick wins under its label rules.
- `grind-epic` works one epic unattended against that team's board and ledger conventions.
- `work-item-templates` fetches issue and epic templates from that team's internal docs site.
- `morning` sweeps that team's pipelines, alerting, credential expiries and calendar.
- `meeting-prep` builds meeting briefs from that team's notes, calendar and meeting formats.

## What an org-managed layer provided that this repo does not

The managed layer this setup came from enforced **no hooks**. It held a managed CLAUDE.md, a channels switch and account-level limits, but no permission rules or managed settings file. Each row below was a rule that Claude read first and ranked above any other CLAUDE.md. Without that layer, each rule is yours to add, and some already have partial cover here.

| Protection it gave | Partly covered here by | What to add yourself |
|---|---|---|
| No client data, personal data or credentials in prompts, code, logs or output | `githooks/pre-commit` blocks commits that add token, private key or cloud key shapes, in this repo only. The manager scrubs secrets from what it posts. `voice-display` logs lengths, never text | A global pre-commit (global `core.hooksPath`, or a scanner such as gitleaks). A PreToolUse hook on Write, Edit and Bash that denies the same patterns. The rule in CLAUDE.md |
| Work on a feature branch with an MR, never commit to main, conventional commit messages | The CLAUDE.md branch-prefix rule, deliver never pushing the default branch, and the auto-mode hint that main is protected. The three guards check wording, not the branch | A PreToolUse Bash hook that denies `git commit` and `git push` on main or master, a `commit-msg` hook for conventional commits, and protected branches on the server |
| Generated code never calls AI or LLM APIs at runtime | Nothing. The voice hooks call `claude -p` on your machine, which is tooling, not product code | A CLAUDE.md rule, and a pre-commit check that flags new LLM SDK imports or API hosts in staged diffs |
| Approval before changes to shared systems or infrastructure | CLAUDE.md (plan before apply, shared and production applies go to the approver) and sessions starting in plan mode. The auto-mode soft-deny list for prod deletes and applies, and deliver and manager never merging | `ask` or `deny` permission rules for `terraform apply`, `kubectl apply` and `delete`, `helm upgrade`, `argocd app sync` and the like. Also review the allow list, which pre-approves `glab api`, `ssh` and `expect` |
| Repo-host access through an approved connector, never a personal access token for Claude | `pre-commit` blocks GitLab tokens in commits. The manager scrubs tokens from its pages. The skills use glab with whatever sign-in it holds | A CLAUDE.md rule on how Claude may authenticate, and a PreToolUse hook that denies `glab auth login --token` and commands that print token variables |
| Where knowledge goes (repo CLAUDE.md, team docs site, personal memory), one home per rule | CLAUDE.md covers personal memory only | Placement rules in CLAUDE.md that point at your docs site (`docs_site` in workflow.yaml) |
| Its rules win over any CLAUDE.md, and conflicts are named | The CLAUDE.md template defers to a managed layer when one exists | Nothing without a managed layer |

The managed layer also turned on channels (`channelsEnabled`), which let connected chat channels push messages into a session. Set it yourself if you want it. Account-level policy limits, such as which connector features are allowed, come from the organisation's Claude account, and no local file can recreate them. The nearest local substitute is a permissions deny list for the connector tools you don't want Claude to use.
