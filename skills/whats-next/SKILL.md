---
name: whats-next
description: >-
  Project-manager-style triage of your GitLab work. Reads your board's epics and issues, items
  assigned to you on other teams' boards, and the MRs you wrote or must review, then recommends
  what to work on next, with reasoning about priority, blockers, WIP and staleness. Use when you
  ask "what's next", "what should I work on", "what's on my plate", "triage the board", or want a
  stand-up-style summary. Settings come from ~/.claude/workflow.yaml. Read-only by default.
---

# whats-next

BLUF first: open with a one-line recommendation ("Pick up X next because Y"), then MRs awaiting
the user's review, then condensed one-line-per-item lists split into Epics and Issues (see
Output). **Every item reference is a markdown link to its GitLab URL** so the user can click
straight through.

You are acting as the user's project manager. Pull the live state of their board from GitLab,
plus anything assigned to them elsewhere, and tell them what to work on next: not a dump of
tickets, but a reasoned recommendation.

## Settings

Read `~/.claude/workflow.yaml` first. If it is missing, say so and stop: `bootstrap.sh` copies
`config/workflow.example.yaml` there. The names below refer to its keys:

| Name | Key | Meaning |
|---|---|---|
| `HOST` | `gitlab.host` | the GitLab instance |
| `ME` | `gitlab.user` | the user's GitLab username |
| `EPIC_GROUP` | `gitlab.epic_group` | group whose epics are on the board (blank: no epics) |
| `EPIC_BOARD` | `gitlab.epic_board` | optional epic board gid, for the stored epic order |
| `ISSUE_PROJECT` | `gitlab.issue_project` | project whose issues are on the board |
| `MR_GROUPS` | `gitlab.mr_groups` | groups searched for MRs |
| `ASSIGNED_ONLY` | `gitlab.assigned_only_groups` | other groups: only items assigned to `ME` count |
| `STATES` | `labels.states` | column labels, closest to done first |
| `PRIORITIES` | `labels.priorities` | ranking labels, highest first (may be empty) |

In REST paths, URL-encode a full path (`group/sub/project` becomes `group%2Fsub%2Fproject`).

## Data sources

Always pass **`--hostname HOST`** to `glab api`: it otherwise infers the host from the current
directory's git remote.

- **The board**: every open epic in `EPIC_GROUP` and every open issue in `ISSUE_PROJECT`,
  triaged in full. Treat an unassigned item as the user's unless its labels say otherwise.
- **Assigned-only groups**: each group in `ASSIGNED_ONLY`, only the items assigned to `ME`. That
  is work another team delegated, so treat it as committed.
- **Merge requests**: the user's own open MRs, and MRs waiting on their review, across
  `MR_GROUPS`.

Epics are work-items-backed on current GitLab, so read them through the **work-items GraphQL
API** (`workItems(types: [EPIC])`), not the legacy epics REST, which can disagree with the board.

### URLs: carry them through every query

The output links every line, so **keep the URL field on every fetch and carry it through the
parsing step.** GitLab hands it to you: `webUrl` on work items (GraphQL), `web_url` on issues
and merge requests (REST). Drop it while parsing and you will end up reconstructing it later,
which is where the wrong links come from.

**Use the URL GitLab returned. Do not build one from a template.** On work-items-backed
projects, both epics and issues come back as `/-/work_items/<iid>`, not the `/-/epics/<iid>` and
`/-/issues/<iid>` paths you would guess, and an item swept from elsewhere in a group lives under
its own project path. Do not probe a guessed URL either: GitLab answers an unauthenticated
request for a private page with a redirect to sign-in whether the page exists or not.

### The stored board order (read this first when PRIORITIES is set: it is the ranking)

The user's rank lives in GitLab, in two stored signals:

- a **`PRIORITIES`** label on each epic and issue: the coarse bucket;
- **board position** within each bucket: the fine order.

**Epic board order is array order, not a readable number.** Epic board positions live in a
separate table, so `Epic.relativePosition` reads `null`. Each board list comes back with its
epics **already in board order**, so an epic's rank inside its column is its array index. Never
sort a list's array; read its order as given. With `EPIC_BOARD` set:

```bash
glab api --hostname HOST graphql -f query='
query {
  group(fullPath: "EPIC_GROUP") {
    epicBoard(id: "EPIC_BOARD") {
      lists { nodes {
        listType label { title }
        epics(first: 100) { nodes { iid } }
      } }
    }
  }
}'
```

Epic position is stored per column, so there is no cross-column sequence. Sort epics on:

```
(priority bucket, column precedence, index within the column)

priority bucket     the label's index in PRIORITIES; no label sorts last and is flagged
column precedence   the label's index in STATES (closest to done first), then the backlog,
                    with blocked and parked columns after the backlog
```

That reads as: most important first, and inside one bucket, whatever is closest to done comes
before what is ready, which comes before what is stuck. Use the same precedence every run. An
order that shifts between runs tells the user nothing.

**Issues need none of that.** They carry a real project-wide `relative_position`, so sort them
on `(priority bucket, relative_position)` and let the API do the second half:

```bash
glab api --hostname HOST "projects/ISSUE_PROJECT/issues?state=opened&order_by=relative_position&sort=asc&per_page=100"
```

**Parsing gotcha on every glab call:** glab can append `[glab] Update available: ...` to
**stdout**, so a plain `json.load` on its output raises "Extra data". Stop parsing at `[glab]`.
List endpoints also emit several concatenated JSON arrays when they paginate, so decode in a
`raw_decode` loop rather than assuming one document.

If an item has **no priority label**, rank it by the heuristics below, put it where it belongs,
and **say in the output that it is unranked** so the user can place it.

To change the stored order (only when the user asks): epics via `epicMoveList` with
`fromListId == toListId` and **`moveBeforeId` = the epic that should sit above it** (the naming
is inverted: `moveAfterId` puts the referenced epic *after* the one you move, so chaining with it
writes the list backwards); issues via `PUT projects/:id/issues/:iid/reorder -f
move_before_id=<id of the issue above>`, which takes the issue's global `id`, not its `iid`.

Without `PRIORITIES`, there is no stored ranking: rank by the heuristics below and say so.

### Open epics (labels, assignee, due date, blockers)

```bash
glab api --hostname HOST graphql -f query='
query {
  group(fullPath: "EPIC_GROUP") {
    workItems(types: [EPIC], state: opened, first: 100, sort: UPDATED_DESC) {
      nodes {
        iid title state updatedAt webUrl
        widgets {
          ... on WorkItemWidgetLabels { labels { nodes { title } } }
          ... on WorkItemWidgetAssignees { assignees { nodes { username } } }
          ... on WorkItemWidgetStartAndDueDate { dueDate }
          ... on WorkItemWidgetLinkedItems {
            linkedItems { nodes { linkType workItem { iid title state } } }
          }
        }
      }
    }
  }
}'
```

`webUrl` is in the selection set because it becomes the link on every Epics line. Keep it.

### Open issues

The ordered query above returns every open board issue with its labels, so it doubles as the
issue source. Useful fields: `iid`, `title`, `labels`, `assignees`, `milestone.title`,
`due_date`, `updated_at`, and `web_url`. If exactly 100 come back, page with `&page=2` rather
than truncating.

Issues carrying board labels can also exist **outside** `ISSUE_PROJECT`, elsewhere in the same
group. Catch them with a group-wide sweep and keep any that carry a `STATES` or `PRIORITIES`
label or are assigned to `ME`. They hold no board position, so rank them by priority label alone
and say so. Collapse the unlabelled remainder (untriaged repo backlog) into one line without a
link.

```bash
glab api --hostname HOST "groups/<group of ISSUE_PROJECT>/issues?state=opened&per_page=100"
```

### Assigned-only groups

For each group in `ASSIGNED_ONLY`:

```bash
glab api --hostname HOST "groups/<group>/issues?state=opened&assignee_username=ME&per_page=100"
```

Those boards may use a different label scheme and no state columns, so do not read them through
`STATES`. Epics there are rarer: run the open-epics query with that group's path and keep only
nodes whose assignees include `ME` (the GraphQL filter has no assignee argument there).

### Merge requests

Much of the real next-step state lives in MRs: drafts waiting on approval, and other people's
MRs waiting on the user. For each group in `MR_GROUPS`:

```bash
# MRs the user wrote (chase approvals, finish drafts)
glab api --hostname HOST "groups/<group>/merge_requests?state=opened&author_username=ME&per_page=100"
# MRs where the user is the requested reviewer (someone is waiting on them)
glab api --hostname HOST "groups/<group>/merge_requests?state=opened&reviewer_username=ME&per_page=100"
```

Useful fields: `iid`, `title`, `draft`, `source_branch`, `updated_at`, `web_url`, `reviewers`,
and `references.full` (which repo it is in). Fold the user's own MRs into the status line of the
epic or issue they serve ("waiting on approval of [!107](url)"); an MR with no board item is its
own line. MRs awaiting the user's review always get their own block near the top.

## Label vocabulary

- **`STATES`** scoped labels are the board columns. **No state label means the backlog.**
- **`PRIORITIES`** is the ranking bucket. It is independent of state: a high-priority item can
  sit in a parked column, which reads as "matters, and stalled".
- Blocker links: in `linkedItems`, `linkType: "blocked_by"` means the item waits on the linked
  item; `"blocks"` means others wait on it. `relates_to` is informational.

A useful model: **epics are planned, new work; issues are unplanned, reactive or broken things.**

## How to prioritise

**The stored order is the ranking. Read it, do not re-derive it.** Sort with the keys above. The
board's column layout tracks flow, so column enters the key only as a tie-break inside a
priority bucket, and never outranks priority. Overriding the stored order with your own reading
of urgency is the specific failure this avoids.

Heuristics are for **flagging** and for **items with no stored rank**, never to resequence
ranked items:

1. **Others waiting on the user**: MRs where they are the requested reviewer, or open questions
   only they can answer. These sit above both lists, outside the stored order.
2. **Unranked** (no priority label): place by these heuristics and mark it unranked.
3. **Due or overdue**: compare `dueDate` (epics) and `due_date` (issues) with today. A date
   inside the next fortnight earns a flag on the line, not a promotion.
4. **WIP overload**: count items in the in-progress state. Say the number when it is high, and
   name the cheapest items to close out.
5. **Stale**: in progress and untouched for over 10 days, or prioritized and untouched for over
   21 days. Surface as "chase or re-scope" on the line.
6. **Stale blocked labels**: an item in the blocked state whose every `blocked_by` link points at
   a **closed** item is not blocked any more, and one with no `blocked_by` link never was. Flag
   it as "label stale, ready now".
7. **Blockers holding a bucket hostage**: if a parked item `blocks` several others, say so
   plainly. That is a decision the user needs to make, and it can earn the BLUF.

**Plan quality informs the recommendation, not the sort.** When choosing and justifying the
BLUF, read the leading candidates' descriptions. Prefer an item that states the problem, the
desired outcome and how done will be proven over one that does not. Flag an item missing those
as "under-planned, firm up before starting" on its line.

**Contradictory labels still get called out**, without changing the sort. A state label that
contradicts reality is worth a line: an epic actively worked but sitting in the backlog, or a
blocked label with no blocker.

**Assigned-only items** have no position in the user's order, so place them by `due_date`,
milestone and `updated_at`, put an item another team is actively waiting on near the top of the
Issues list, and tag them with their group's short name in brackets so the borrowed ranking is
visible.

## Output

Condensed by default. Lead with the single recommendation (BLUF, one line). Then a short block of
MRs awaiting the user's review, then **Epics** and **Issues**, covering every open board item, one
line each. **Every reference is a markdown link**, so the terminal renders it clickable:

```
Waiting on you, not on a board item:
- [api!129](https://gitlab.example.com/example-group/api/-/merge_requests/129) Rate limiter config: Bob's, your review since Monday

**Epics**
- [&86](https://gitlab.example.com/groups/example-group/team/-/work_items/86) Provisioning framework: done, nightly checks green, ready to close
- [&88](https://gitlab.example.com/groups/example-group/team/-/work_items/88) Repo layout: tree live, [infra!136](https://gitlab.example.com/example-group/infra/-/merge_requests/136) ready with no reviewer
- [&39](https://gitlab.example.com/groups/example-group/team/-/work_items/39) Network foundation: parked, yet blocks &43/&42/&41; unpark or drop the links

**Issues**
- [#369](https://gitlab.example.com/example-group/team/board/-/work_items/369) Renew wildcard certificate: blocked on the vendor, expiry date does not move
- [ops] [#4](https://gitlab.example.com/example-group/ops/requests/-/work_items/4) API docs: merged, waiting on the release
```

Rules for the lists:

- Rank within each section by the **stored order**. Epics and Issues are the only two headers
  (plus the review block); inside them, order carries the ranking.
- **Link the reference (`&39`, `#369`), never the title.** The status after the colon stays
  plain text.
- Two links on a line at most: the item itself, plus **one MR** where the status names the MR
  that is the next concrete step. Leave board cross-references bare ("blocks &43/&42").
- Take the URL from the item's own `webUrl`/`web_url`. If an item reaches the output without one,
  say so on the line instead of guessing. A link to the wrong ticket is worse than no link.
- The status line says where the item actually is, not its column label: name the blocker, the
  open MR, the missing step, or the person it waits on. "In progress" alone is banned.
- If the user keeps a memory index (see their CLAUDE.md), check it for each item before writing
  its status line; memory often records the concrete next step the board does not. Board data
  wins on open/closed state and column; memory wins on nuance.
- If a batch of the user's own MRs sits unreviewed or unassigned, say so in the review block: a
  green MR nobody has been asked to review is not in flight.
- One line per item, hard limit. No per-item paragraphs, no tables, no nested bullets.
- If the user asks about one item afterwards, expand just that one.

Keep it tight and human, a teammate's stand-up glance rather than a report. No emojis, no em
dashes, no AI attribution.

Default scope is the **whole board**: every open epic and issue, whoever it is assigned to.
Attribute items that belong to someone else instead of dropping them. Keep assigned-only groups
scoped to the user's items.
