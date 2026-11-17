# GitLab board API cookbook

Generic recipes for reading and changing a GitLab board. Placeholders in capitals come from
`~/.claude/workflow.yaml` (see the Settings table in the whats-next skill): `HOST`, `ME`,
`EPIC_GROUP`, `ISSUE_PROJECT`. `<group%2Fproject>` means the full path URL-encoded. State labels
come from `labels.states`: `STATE_PREFIX` is their scope up to and including the last `::`
(`State::` in the example file), and `<labels.states.KEY>` is one of the label names.

The **epic board** is the **work-items GraphQL API**; the **issues board** is plain project-issues
**REST**. Always pass `--hostname HOST` to `glab api` (or prefix `GITLAB_HOST=HOST`); otherwise
`glab api` infers the host from the current directory's git remote.

For epics, the legacy epics REST and GraphQL (`groups/:id/epics`, `group.epics`) can be out of
sync with the board: reads may look fine while writes silently do not land. Use
`group.workItems(types:[EPIC])` and `workItemUpdate`. Issues are the opposite: project-issues
REST is the right API. Scoped group labels (the `labels.states` set) are shared by both boards.

## Look up the ids you need

GIDs are stable once created, so look them up once and keep them in your notes.

```bash
# Group id and the state labels' GIDs and names
glab api --hostname HOST "groups/<EPIC_GROUP encoded>"
glab api --hostname HOST "groups/<EPIC_GROUP encoded>/labels?per_page=100&search=STATE_PREFIX"
# A user's numeric id (REST) and GID (gid://gitlab/User/<id>)
glab api --hostname HOST "users?username=<username>"
# Epic boards and issue boards
glab api --hostname HOST graphql -f query='query { group(fullPath:"EPIC_GROUP") { epicBoards { nodes { id name } } } }'
glab api --hostname HOST graphql -f query='query { project(fullPath:"ISSUE_PROJECT") { boards { nodes { id name } } } }'
```

Ownership is the native **assignee**. Read the assignee as the truth; a scoped `Owner::` label,
if your team uses one, is only a display mirror (epic board cards cannot render assignees).

## Read: full open-epic inventory

```bash
glab api --hostname HOST graphql -f query='query {
  group(fullPath: "EPIC_GROUP") {
    workItems(types: [EPIC], state: opened, first: 200, sort: UPDATED_DESC) {
      nodes {
        id iid title state updatedAt webUrl
        widgets {
          ... on WorkItemWidgetLabels { labels(first:50){ nodes { id title } } }
          ... on WorkItemWidgetAssignees { assignees { nodes { id username name } } }
          ... on WorkItemWidgetLinkedItems { linkedItems { nodes { linkType workItem { iid title state } } } }
          ... on WorkItemWidgetDescription { description }
        }
      }
    }
  }
}' > "$TMPDIR/wi.json"
```

`node.id` is the `gid://gitlab/WorkItem/<n>` you pass to every mutation. `iid` is the `&NN`
board number. NOTE: `iid` comes back as a **string**, so compare with `select(.iid=="66")`, not
`==66`.

Compact one-line-per-epic view (column / assignee / updated):

```bash
jq -r --arg p 'STATE_PREFIX' '.data.group.workItems.nodes | sort_by(.iid|tonumber) | reverse | .[]
  | . as $e
  | (.widgets[]|select(.labels)|.labels.nodes|map(.title)) as $L
  | ($L|map(select(startswith($p)))|join(",")|ltrimstr($p)) as $s
  | (.widgets[]|select(has("assignees"))|.assignees.nodes|map(.username)|join(",")) as $a
  | "&\($e.iid)\t[\(if $s=="" then "BACKLOG" else $s end)]\tasg=\(if $a=="" then "-" else $a end)\tupd=\($e.updatedAt[0:10])\t\($e.title)"' "$TMPDIR/wi.json"
```

Work-item id, state labels and assignees for a target set (fill in the iids):

```bash
jq -r --arg p 'STATE_PREFIX' '.data.group.workItems.nodes[]
  | select(.iid as $i | ["1","2","3"] | index($i))
  | . as $e
  | (.widgets[]|select(.labels)|.labels.nodes|map(select(.title|startswith($p)))|map("\(.title)=\(.id)")|join(" | ")) as $lbl
  | (.widgets[]|select(has("assignees"))|.assignees.nodes|map("\(.username)=\(.id)")|join(",")) as $asg
  | "&\($e.iid)\t\($e.id)\tstate=\($e.state)\t[\($lbl)]\tassignee=[\($asg)]"' "$TMPDIR/wi.json" | sort
```

Closed epics and their close dates (to catch premature closes):

```bash
glab api --hostname HOST graphql -f query='query {
  group(fullPath:"EPIC_GROUP"){ workItems(types:[EPIC], state: closed, first:200){ nodes { iid title closedAt } } } }' \
  | jq -r '.data.group.workItems.nodes | sort_by(.iid|tonumber) | reverse | .[] | "&\(.iid)\tclosed=\(.closedAt[0:10])\t\(.title)"'
```

## Write: epic mutations

Every `workItemUpdate` returns `{ errors workItem { ... } }`; check `errors` is `[]`. You can batch
several in one request with GraphQL aliases (alias names cannot start with a digit, so use `m1`,
not `1`).

**Move column** (add the new state label and remove the old one: scoped labels do not swap
automatically on add):

```bash
glab api --hostname HOST graphql -f query='mutation {
  m: workItemUpdate(input:{id:"gid://gitlab/WorkItem/<n>",
      labelsWidget:{addLabelIds:["<new state label gid>"], removeLabelIds:["<old state label gid>"]}
  }) { errors workItem { iid } }
}'
```

Backlog to a column is the same with `addLabelIds` only.

**Reassign:**

```bash
... workItemUpdate(input:{id:"gid://gitlab/WorkItem/<n>", assigneesWidget:{assigneeIds:["gid://gitlab/User/<id>"]}}) { errors }
```

**Update the description** (write the body to a file first):

```bash
glab api --hostname HOST graphql -f query='mutation($id: WorkItemID!, $d: String!) {
  workItemUpdate(input:{id:$id, descriptionWidget:{description:$d}}) { errors } }' \
  -f id="gid://gitlab/WorkItem/<n>" -F d=@body.md
```

**Close / reopen:**

```bash
... workItemUpdate(input:{id:"gid://gitlab/WorkItem/<n>", stateEvent: CLOSE})  { errors workItem { state } }
... workItemUpdate(input:{id:"gid://gitlab/WorkItem/<n>", stateEvent: REOPEN}) { errors workItem { state } }
```

**Comment** (`noteableId` is the work-item gid):

```bash
glab api --hostname HOST graphql -f query='mutation {
  createNote(input:{noteableId:"gid://gitlab/WorkItem/<n>", body:"Not done yet, moved to next month."}) { errors note { id } }
}'
```

## Structural: add a board column

1. Create the scoped group label (REST):

```bash
glab api --hostname HOST --method POST "groups/<EPIC_GROUP encoded>/labels" \
  -f name="<labels.states.parked>" -f color="#8c8c8c" \
  -f description="Deliberately parked work, not currently being progressed"
```

2. Create the epic board list for it:

```bash
glab api --hostname HOST graphql -f query='mutation {
  epicBoardListCreate(input:{ boardId:"<epic board gid>", labelId:"<label gid>" })
  { errors list { id position label { title } } }
}'
```

As of GitLab 18.11 there is no reposition mutation for epic board lists (only
`epicBoardListCreate` and `epicBoardListDestroy`). A new list lands just before Closed;
repositioning is a manual drag in the board UI. If schema introspection is disabled on your
instance, probe an unknown mutation by trying it and reading the `Did you mean ...` error.

## Verify after any change

Re-run the "target set" jq above for the touched iids and confirm state, labels and assignees.
Board list order and the current columns:

```bash
glab api --hostname HOST graphql -f query='query {
  group(fullPath:"EPIC_GROUP"){ epicBoards(first:1){ nodes { name lists { nodes { position listType label { title } } } } } } }' \
  | jq -r '.data.group.epicBoards.nodes[0].lists.nodes[] | "pos \(.position // "-")\t\(.listType)\t\(.label.title // "")"'
```

## Issues board (REST)

Issues are plain REST under `projects/<ISSUE_PROJECT encoded>/issues`. Labels are a flat `labels`
array of **names** (not GIDs), assignees are native (`assignees`), and there is no `linkedItems`
blocker graph: the "is this really done" signal is a merged **closing MR** (`/closed_by`). Mutate
by issue **iid**, not GID.

### Read: full open-issue inventory

```bash
glab api --hostname HOST "projects/<ISSUE_PROJECT encoded>/issues?state=opened&per_page=100" > "$TMPDIR/iss.json"
```

Compact one-line-per-issue view (column / assignee / updated):

```bash
jq -r --arg p 'STATE_PREFIX' 'sort_by(.iid) | reverse | .[]
  | (.labels|map(select(startswith($p)))|join(",")|ltrimstr($p)) as $s
  | "#\(.iid)\t[\(if $s=="" then "BACKLOG" else $s end)]\tasg=\(.assignees|map(.username)|join(",")|if .=="" then "-" else . end)\tupd=\(.updated_at[0:10])\t\(.title)"' "$TMPDIR/iss.json"
```

Closed issues (catch premature closes):

```bash
glab api --hostname HOST "projects/<ISSUE_PROJECT encoded>/issues?state=closed&per_page=100" \
  | jq -r 'sort_by(.iid) | reverse | .[] | "#\(.iid)\tclosed=\(.closed_at[0:10])\t\(.title)"'
```

Closing and related MRs for one issue (the "is it actually done" signal):

```bash
glab api --hostname HOST "projects/<ISSUE_PROJECT encoded>/issues/<iid>/closed_by"
glab api --hostname HOST "projects/<ISSUE_PROJECT encoded>/issues/<iid>/related_merge_requests"
```

Issues assigned to you in another group (`references.full` gives the `project#iid` to mutate
against). That board belongs to another team, so confirm with them before changing anything:

```bash
glab api --hostname HOST "groups/<group encoded>/issues?state=opened&assignee_username=ME&per_page=100" \
  | jq -r '.[] | "\(.references.full)\tlabels=[\(.labels|join(","))]\tupd=\(.updated_at[0:10])\t\(.title)"'
```

### Write: issue mutations (REST `PUT`)

Labels take **names**, not GIDs. `add_labels` and `remove_labels` do not swap scoped labels, so
remove the old state label explicitly.

**Move column:**

```bash
glab api --hostname HOST --method PUT "projects/<ISSUE_PROJECT encoded>/issues/<iid>" \
  -f add_labels="<labels.states.in_progress>" -f remove_labels="<labels.states.blocked>"
```

**Assign** (numeric user id):

```bash
glab api --hostname HOST --method PUT "projects/<ISSUE_PROJECT encoded>/issues/<iid>" -f assignee_ids=<user id>
```

**Update the description:**

```bash
glab api --hostname HOST --method PUT "projects/<ISSUE_PROJECT encoded>/issues/<iid>" -F description=@body.md
```

**Close / reopen:**

```bash
glab api --hostname HOST --method PUT "projects/<ISSUE_PROJECT encoded>/issues/<iid>" -f state_event=close
glab api --hostname HOST --method PUT "projects/<ISSUE_PROJECT encoded>/issues/<iid>" -f state_event=reopen
```

**Comment:**

```bash
glab api --hostname HOST --method POST "projects/<ISSUE_PROJECT encoded>/issues/<iid>/notes" \
  -f body="Rotation config landed in infra!123, closing."
```

### Structural: issues board list

A new issue-board column uses the **issue** board API, not `epicBoardListCreate`: create the
scoped group label (REST, as above) then
`boardListCreate(input:{ boardId:"<issue board gid>", labelId:"<label gid>" })`. The same
reposition caveat applies: the new list appends before Closed, so drag it in the UI.

### Verify

Re-run the open-issue inventory jq for the touched iids and confirm labels, state and assignee.
Board columns and order:

```bash
glab api --hostname HOST graphql -f query='query {
  project(fullPath:"ISSUE_PROJECT"){ boards(first:1){ nodes { lists { nodes { position listType label { title } } } } } } }' \
  | jq -r '.data.project.boards.nodes[0].lists.nodes[] | "pos \(.position // "-")\t\(.listType)\t\(.label.title // "")"'
```
