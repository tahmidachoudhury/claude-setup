# Manager Board

TL;DR: one private claude.ai page shows every session and every gate waiting on you,
with the full context behind each one. The manager writes it with ArtifactData. You can
answer a gate on the page. The answer lands in the decision doc and reaches the
manager as a comment sent to Claude, or as a sweep line from the Board poster within 2
minutes. It counts as your yes once the doc confirms it.

- Page source: `~/.claude/skills/manager/board/manager-board.html`.
- Capabilities: `db` (one rule at the root: read and write `owner`), `comments` (full
  form), `user`, `assets` (for images). As JSON:
  `{"db": {"rules": [{"path": "", "read": "owner", "write": "owner"}]}, "comments": {}, "user": {}, "assets": {}}`.
  A board published before images came in needs one publish with this full set.
- Helper: `~/.claude/skills/manager/scripts/board.py`.
- The MR approvals page, a separate page the poster also feeds: MR approvals page below.

## Set up your own board

Each person publishes their own copy. Artifacts belong to one claude.ai account, and
the store starts empty.

1. Start Claude Code in your home folder, signed in to the claude.ai account the
   manager will use. The Artifact tool only publishes files under its working folder.
2. Ask it: "Publish ~/.claude/skills/manager/board/manager-board.html as a new
   artifact. Capabilities: db with one rule at the root, read owner and write owner.
   Comments, full form. User. Assets."
3. Save the URL it prints where the manager and its helpers read it:
   `mkdir -p ~/.local/state/manager && echo '<URL>' > ~/.local/state/manager/board-url`.
   It lives outside the skill folder, so a new bundle never wipes it.
4. Open the URL in your browser. Your first answer asks you to let the page message
   your Claude session. Allow it.
5. Close the session you used to publish, or stop its watch. It watches the board
   too, and would hear your answers (see Watching).
6. Turn on fast ack (Watching), then from now on start the manager with a plain first
   prompt that carries the link. `doorman.py prompt` prints it and `doorman.py flags`
   gives the model you picked on the board. The installer puts this shell function in
   `~/.zshrc`:

   ```bash
   manager() {
     local p; p=$(python3 ~/.claude/skills/manager/scripts/doorman.py prompt 2>/dev/null) || p="/manager"
     CLAUDE_AUTOCOMPACT_PCT_OVERRIDE=40 claude --name Manager \
       $(python3 ~/.claude/skills/manager/scripts/doorman.py flags) "$@" "$p"
   }
   ```

From then on the manager arms the board itself at every start (see Watching), and
starts the Board poster and the Board doorman (SKILL.md, Start).

Optional: the page turns item refs into links when a row has `item_url`. To link refs
without it, add patterns to `ITEM_LINKS` near the top of the page script, then
republish the page to the same URL.

## Documents

**`rollcalls/<doc id>`**, one per roll call. The page shows the newest. `board.py
rollcall` writes it, never you by hand.

| field | what |
|---|---|
| `at` | when the roll call ran (UTC). The page warns once it is 35 min old |
| `line` | "N sessions: X working, Y waiting on you, Z stuck." Working counts `agents` rows too |
| `counts` | per state |
| `failed` | sources that did not answer. The page shows "Roll call incomplete" |
| `sessions` | `{ref, title, item, state, last_event, model, effort, own, note}` per session. `state` is `working`, `agents` (Agent running: background agents it launched are still out, and `note` names them), `waiting`, `done`, `stalled`, `hung` or `dead`. `effort` is the launch `--effort`, empty for the settings default. `own` is true for a session you opened yourself. `item` is the claim, a ref in the title, or what the session's branch's open MR names (all in SKILL.md, Roll call) |
| `mr_watcher` | the session titled "MR Watcher", if you run the `mr-watch` skill: `{ref, title, state, last_event, model, note}`. It is never in `sessions` |
| `mrs` | the MRs mr-watch tracks, read from its state file (`~/.local/state/mr-watch/state.json`, or `MR_WATCH_STATE`), with no GitLab call: `{key, ref, url, title, author, author_name, stage, needs_you, status, status_source, verdict, head, draft, at, suggestion}`. `stage` is `you` (a current suggestion waits on the user, and only then is `needs_you` true), `review` (news the watcher has still to review) or `other`. `suggestion` is the watcher's `{id, verdict, reason, summary, note, head, at, current}`, where `current` means it is for today's head and not acted on yet (`mark --reviewed` drops it). `null` without a state file, and then the page hides the MR section |
| `mrs_at`, `mrs_sweep_at` | when mr-watch last wrote its state, and when it last scanned GitLab (live statuses) |
| `metrics_url` | the Grafana dashboard on this Mac (`scripts/metrics.py`) while `monitoring.enabled` is on in config.json, else `null`. The Manager panel links it under Status |
| `manager` | this session's own status line: `model`, `ctx_pct`, `five_h_pct`, `five_h_reset`, `week_pct`, `week_reset`, `account`, `org`, `read_at`. A part the terminal cut off stays empty |

Each roll call is a new doc because ArtifactData refuses a rewrite without the doc's
current `if_version`. A new doc needs none, so a roll call is one write.

**`decisions/<id>`**, one per gate. Get the id and `opened_at` from `board.py id <ref>`.

| field | what |
|---|---|
| `workspace` | workspace ref, e.g. `workspace:12` |
| `item` | the item ref, e.g. `web#412` |
| `item_url` | optional link for the item |
| `kind` | `text` for a plain-text ask (see Rhythm, Roll call), `permission` for a tool permission prompt, else left out |
| `question` | the question in one line |
| `recommendation`, `reason` | your answer, and why in one line |
| `will_type` | exactly what you will type. "As recommended" sends this |
| `will_type_index` | the poster's popup and permission cards: `will_type`'s number in its tab (1-based, the order of `options`) |
| `options` | the session's own options as labels, in its order |
| `context` | the read-screen excerpt the question came from, as it stands |
| `transcript` | the poster's cards only: the session's conversation from the user's last message up to the ask, at most 40 entries, oldest first. That message is the input the text ask is keyed on: a typed prompt, a slash command such as `/deliver webapp&92` (a housekeeping one such as `/clear` does not count), a popup answer or another session's message. One exception: when that input is an interrupt marker (`[Request interrupted by user]`) or a side agent's note, the conversation starts at the input before it. `{role: "user", text, at}` for what the user typed, `{role: "note", label, text, at}` when the first entry is input they did not type (`label` is "Popup answer" or "Message from another session", the wrapper stripped), `{role: "assistant", model, text, at}` (thinking never shows: it often restates what the session read), `{role: "tool", name, status, summary, at}` (one per call, `summary` a one-line view of a built-in tool's input from a fixed set of keys; WebFetch shows only the domain, and WebSearch and every MCP tool, `mcp__…`, show nothing, because their inputs can hold personal or client data) and `{role: "agent", name, description, model, status, at}` for an Agent, Task or Workflow launch. `status` is `done`, `failed`, `running` (the call is still out) or `launched` (a background agent). Texts are scrubbed of secrets first. The latest message (the session's last reply, usually the ask) stays whole up to 150 KB, with every entry after it; the entries before it are cut to 6000 bytes each and together stay under 20 KB. Sizes count JSON as written, non-ASCII escaped. A card still over 200 KB gets its longest message cut to fit. Scrubbing is strict and best-effort: when it is unclear, it hides, and losing some prose is accepted ("Token: the PAT expires Friday" loses the rest of its line). It removes known token shapes (`glpat-`, `ghp_`, `sk-`, `npm_`, `AIza`, JWTs, private keys and the like), credentials in URLs (`redis://:pw@host`, the password running to the last `@`), a token used as the user of a git host's URL (`https://<token>@github.com`), CLI passwords (`curl -u user:pass`, `mysql -pPASS`, `sshpass -p`, `docker login -p`, `redis-cli`/`valkey-cli -a`), and the value after any secret's name, whatever it looks like. A secret's name is any identifier holding password, passphrase, secret, token, credential, cookie, authorization, requirepass, masterauth, an API, access, account, private, session, signing, encryption or master key, or a part pass, sig, auth or bearer (`DB_PASS`, `sig=`), or key, pwd or signature together with another part (`LICENSE_KEY`, `Ocp-Apim-Subscription-Key`, `X-Amz-Signature`). The same goes for a value field after a name or key field that holds a secret's name, on the same line or the next (`{"name": "DB_PASSWORD", "value": …}`, a k8s `env` entry, `<add key="ApiKey" value="…"/>`). The value follows a separator (`:`, `=`, `==`, `->`, a table cell, a tag, markdown around the name; after `is` or `was` only a word shaped like a secret goes, so "The GitLab token is expiring Friday" stays) and runs to the closing quote of a quoted value (escaped and unterminated quotes included), else to the end of the line, so a passphrase with spaces goes whole. An empty quoted value (`password="" hunter2`) takes the rest of the line too. A YAML block scalar (`password: |`, `token: >-`) takes the lines below it indented deeper than the name. A secret flag's argument runs to the next whitespace, and so does the value after `requirepass` or `masterauth` with no separator. An Authorization header keeps its first word only when it is a known scheme (Bearer, Basic, Token, Digest, Negotiate, NTLM, SharedAccessSignature, AWS4-HMAC-SHA256); the rest of its line goes. `pwd` and `key` count only before `=` or a quoted value, so `pwd: /path` stays, and a secret flag's argument stays only when it is `auto`, `none`, `true`, `false`, `stdin`, `-`, `$VAR` or `<…>`. With no separator, the word after a secret's name or a bare "bearer" goes only when it looks like a secret (6 or more characters with a digit or mixed case, or 20 or more), so "Use bearer authentication" stays. The poster scrubs every text field of its cards the same way, labels included, before any cut (a text card's `context` keeps its last 3000 characters). An option label that scrubbing changed ends in ` (option N)`, its number in the popup, and `will_type`, `recommendation` and the drafts' labels carry the same text. A popup with several tabs carries it on the first tab's doc only. The page's Full context shows it as a chat, a long message folded with "Read more" that unfolds it in place, and falls back to `context` without it |
| `transcript_from` | a popup's later tabs: the doc id of the first tab, whose `transcript` the page shows for this card too |
| `transcript_truncated` | true when older entries were left out (the user's message stays first when it fits; the latest message and the entries after it always stay) |
| `drafts` | `[{label, recipient, text}]`, the text word for word |
| `links` | `[{label, url}]` for the MRs, issues and tickets involved |
| `status` | `open`, `answered`, `done`, `withdrawn` |
| `opened_at` | when the gate opened. The page counts the wait from it |
| `answer`, `answer_kind`, `answered_at` | the page writes these: `recommended`, `option` or `own words`, or `elsewhere` with the answer "Replied in cmux" (Rhythm, Replied in cmux) |
| `menu_only` | the poster's popup cards: `multi` for a multi-select tab, `preview` for one with option previews. Neither has a "Type something" row the script can use. The page marks an open one in the accent colour with a note and takes only its options (several as `A, B` in a `multi` tab), and `type_answer.sh` refuses other words before any key |
| `answered_via` | `terminal` when the user answered in the terminal instead |
| `done_at` | when you typed it in |

An AskUserQuestion popup with several tabs gets one decision per tab (`<id>-1`,
`<id>-2`), each answered on its own, and the popup goes in only once every tab reads
`answered`. For a popup, `will_type` is the option's label, never its number, because
the order differs from tab to tab. Nothing on the board may hold a secret, so a label
can read `[redacted]` where the screen shows a secret. Such a label ends in ` (option
N)`, so no two read the same, and `will_type_index` gives `will_type`'s number.
`type_answer.sh board` maps each answer to a row from these fields and checks the
labels on screen, a scrubbed one by its number only.

The page writes one answer per card, so a multi-select tab gets one tick from a quick
answer. For several, the user types the labels in their own words, joined with `, `
(`Logs, Traces`, the way Claude Code shows them). The script ticks each one when every
part is one of the card's `options`. Otherwise it reads the words as a "Type something"
answer, which it refuses in a multi-select tab.

A tool permission prompt ("Bash command ... Do you want to proceed?") gets one decision.
Its `question` holds the prompt's header, what it wants to run and its question. Its
`options` are the prompt's own, and its `context` is the prompt as the screen shows it.
The card recommends option 1 (Yes, this call only). Read the command when the card
opens. If the answer should be No, or needs the user's thought, `update` the
recommendation. `type_answer.sh board` answers it by the option's number, never by its
label, and for an `own words` answer picks No, then types the text at the prompt.

**`chat/<id>`**, a message from the user: `{from: "user", text, at, images}`. Your
reply goes in `chat/<id>-r`: `{from: "manager", text, at, reply_to: "<id>", images}`.
`images` is an optional list of asset ids.

Decisions also take two optional fields. `panel: "mr"` puts a card in the MR panel even
when its workspace ref changed. `answer_images` lists the asset ids the user attached to
their answer. Your own screenshots for a card go in `images`.

**`reports/<date>`**, the day's report (local date), written from `board.py daily
report`: `{date, at, since, until, reconstructed, summary_md, verified, moved, closed,
opened, ticked, merged, new_mrs, reviews, decisions, waited, gaps}`. `verified` lists
the items that moved to `State::Verification` that day, and `moved` the other moves.
The page's Today dropdown shows the newest, labelled "Yesterday's report, 27 Oct" (or
"Report from <day>") until today's is written. Write it with `set` (a new doc), or `get`
then `update` for a later run that day.

**`alerts/<doc id>`**, one per change, from `alerts.py`. Each doc is a snapshot of today's
incidents (local date) plus any still open: `{at, date, counts, incidents}`. Each
incident is `{id, channel, channel_name, at, source, monitor, text, status, verdict,
reason, next_step, recheck_at, cleared_at, repeats}`. `status` is `open` (inside its 10
minutes), `triaging`, `will-self-heal`, `needs-you`, `self-healed` or `resolved`. The
page's Alerts dropdown shows the newest doc. Its badge counts `needs-you`, and a new one
opens the dropdown once. One doc per incident would need a `get` and a version pin on
every status change. A new snapshot is one `set`, the same as a roll call. Prune them
with the roll calls at wrap up.

**`control/<id>`**, a request from the page's Manager panel (the dropdown in its topbar): `{action, at, status}`.
`action` is `compact`, `restart`, `end`, `start`, `report`, `eod` or `relink`. Only the
Board doorman acts on `start`: it opens a Manager workspace when none runs
(`scripts/doorman.py`). `status` goes `requested`, `acting`, then `done`, or `failed`
with a `note`. Before an `end` or a `restart`, the manager adds `acted_at`, its last
write. A `relink` (the Switched account button, after a /login to another account)
carries `by`, the viewer's id, and gets `result` from the sweep: the poster and doorman
checks and the selftest, shown under the buttons.

**`settings/manager`**, your model for the next manager start, from the Manager panel:
`{model, effort, at}`. `model` is `claude-opus-5-5` or `claude-fable-5-1`, and `effort`
is `medium`, `high`, `xhigh` or `max`. The sweep mirrors it to
`~/.local/state/manager/manager-model.json` while a manager runs (SKILL.md, Model). A
`start` or `restart` control carries the same two fields, the panel's pick at the press,
and the page saves them here first, so no Save press is needed. Only the page writes it.

**`settings/board`**, the time zone the page shows days and times in: `{tz, at}`. `tz` is
an IANA name, `config.json`'s `tz`. Without it the page uses Europe/London. Only the
manager writes it, at start (SKILL.md, Start).

**`meta/threads`**, the standing comment thread: `{id, spares, at}`. The page sends every
message to Claude as a reply in thread `id`. The comment store holds at most 1000 threads
and 100 comments a thread, and each message takes two (the message and the auto-reply),
so a thread lasts about 50 messages. When a reply fails (`not_found`, or
`upstream_error`, which is how a full thread reads), the page tries the next ids in
`spares`, up to three threads in all, and writes the one that took as the new `id` with
the rest as `spares`. A thread that failed with `upstream_error` goes to the back of
`spares`, since it may only have flapped. Only with no thread left to try does it open a
new one, which fails once the store is at its cap. Resolved threads take sends too (each
send reopens its thread), so spares can be old resolved threads with few comments. When
the board nears the cap, top them up with an `update` of `spares` alone (never a `set`
without `id`), from an `ArtifactComments` read: threads with room, fewest comments
first, never the current `id`.

Write every `at` you set in UTC (`date -u +%FT%TZ`), since the page sorts on it.

## Rhythm

Thread replies below are for a thread of its own. In the standing thread (`meta/threads`)
post nothing and never resolve it: the docs carry the answer, and a resolved standing
thread may stop waking you.

The Board poster's sweep (`scripts/sweep.py`) reads the board every 2 minutes and sends
you a line for each answered decision, unanswered chat message and control request that
its comment has not brought in within 3 minutes (SKILL.md, Watch). A line and a comment
for the same doc are one item: act once.

- **Roll call:** the Board poster writes one every 5 minutes while a manager runs. You
  run `board.py rollcall` at start, and whenever your screen read changes the call: add
  `--state <ref>=<state>` (a long deploy is `working`, not `hung`), and `--note
  <ref>=<text>` for a one-line note. Both carry until the session's raw state changes.
  Then ArtifactData `set`, collection `rollcalls`, with the printed `doc_id` and
  `file_path`.
  Cards and the 5-minute roll call are the Board poster's job, not yours. The poster is
  a background Haiku session (`scripts/poster.py`, `references/poster.md`) that copies
  batches the script prepares, with no judgment of its own. Each pass the script reads
  every session's transcript and cards every open ask that has no card yet: an
  unanswered AskUserQuestion (one card per tab), a tool permission prompt (it never
  reaches the transcript, so the script reads the screen when `claude agents` says
  the session waits on one), or the reply a session ended its turn
  on (a plain-text ask, `kind: "text"`, options Carry on, Hold and Close the workspace,
  recommended Hold), unless that turn has a `No ask.` line, you typed into that
  session in the last 10 minutes, or background agents it launched are still out and
  the reply asks nothing. The script leaves out the MR Watcher's own turn ends.
  Doc ids come from the ask, so a repeat names the same docs and the board refuses it.
  The ledger `~/.local/state/manager/carded.json` marks an ask posted only after the
  write lands. Your roll calls still run (for `--state` and `--note`), and print `ASKS
  NOT ON THE BOARD YET` while any wait. The watch prints `question <ref>` for an ask
  still off the board after three minutes: the poster is down, so run `poster.py
  ensure`. Answer a text card with `type_answer.sh board` (Hold types nothing).
  Why by script: the watch misses follow-up questions while a ring is unread, a session
  that asks in plain text raises no popup, and a busy or compacting manager writes
  nothing.
- **Chat replies:** the Board poster runs `board.py chatsync` on your transcript every
  pass, so your terminal chat, replies and reports reach the panel without you. Never
  run chatsync yourself (one cursor, one writer). When you answer a board chat message
  in its comment thread and write no `chat/<id>-r`, the poster mirrors your thread
  reply there, so the page never sits at "Waiting for the manager". When the user sends
  two terminal messages before you answer, the first gets a pointer to the reply under
  the second. Don't write `-r` docs by hand.
- **Gate opens:** the Board poster cards every session ask. On a `waiting` or
  `question` event, run the roll call at once rather than writing the card by hand, or
  the ask gets two cards. Hand-make a card only for something no session asked (an alert,
  a launch): `set` the decision with `status: "open"`, after you read the screen.
  Every gate in a session you launched gets a card, the MR Watcher's included. Sessions
  the user opened themselves get none unless they asked you to manage them (SKILL.md,
  Roll call). Skip any session they told you to leave alone. Give every MR Watcher card
  `panel: "mr"`, so it stays in the MR panel when the watcher's ref changes.
- **Plain-text cards** (`kind: "text"`): triage each one the moment it opens. The script
  can't judge the reply, so it offers only Carry on, Hold and Close. Read it. If it asks
  nothing (a status update, a wait on a watcher, a merge or a person), `update` it to
  `withdrawn` with a one-line note. If it asks something, `update` its `question`,
  `options`, `recommendation`, `reason`, `will_type` and `context` into a real card.
  Sessions that end a no-ask turn with a `No ask.` line are skipped by the script, so
  ask for that line in your launch briefs to keep these rare.
- **Gate answered in the terminal:** answer it with `type_answer.sh terminal` (SKILL.md,
  Talking to sessions). Then `get` the doc and
  `update` it (pinned to that version): `status: "done"`, `answer`,
  `answered_via: "terminal"`, `done_at`.
- **Gate answered in the session** (the user answered the popup or permission prompt
  or typed a reply there, or closed the workspace, or its Claude exited or was
  replaced, as by `/clear`): do nothing. An answer you typed, your nudge, or another session's message
  is no answer. Once a poster pass 3 minutes after the first sees that evidence again,
  the sweep updates the card (pinned) to `withdrawn` with the note "no longer waiting
  in the session". A session with no ask open but no answer either (a notice or CI
  turn running) keeps its card, and a roll call whose session listing failed counts as
  no pass. A card that never reads closed (left answered) is left alone a day after the
  sweep first read it. Withdrawals happen only while a manager runs (the sweep runs
  only then). If the ask opens again after a withdrawal, the card goes out again under
  new doc ids. The sweep touches only cards the poster wrote; withdraw a hand-made card
  yourself.
- **Replied in cmux:** the page's button for a gate the user answered in the session
  itself. One press writes `answer: "Replied in cmux"`, `answer_kind: "elsewhere"` to
  the card, and to every tab of a popup not yet done or withdrawn, and sends no
  comment. Nothing is typed. On a poster card the sweep closes it by script: the same
  pass that would withdraw an
  open card (above) updates an `elsewhere` one (pinned) to `done` with the note
  "answered in the session". The answered-decision read holds its wake line for 10
  minutes; a card still `answered` by then, or a hand-made one at once, comes once as
  `decision <id> <ref> | elsewhere: Replied in cmux`. Run `type_answer.sh
  board` as for any answer. It types nothing: `NOTHING` means the ask is gone, so
  `update` the docs to `done` with the note "answered in the session". `REFUSED ...
  still shows this ask` means the popup or permission prompt is still open: type
  nothing, leave the card, and tell the user in one line that the session still waits.
- **Agent running:** a session that ends its turn while background agents it launched
  are still out (state `agents`, "Agent running") waits on them, not on you, so the
  script opens no text card for it. A popup, an unread ring, or a reply that asks a
  question (a line ending in `?`) still waits on you and gets its card. When it already
  has a text card on the board, the sweep sends `withdraw <doc id> <ref> <title> |
  <note>` once per card (the note is "agent running: <what>" or "N agents running"): `get` the doc and, if it is still `open`, `update` it
  (pinned to that version) to `withdrawn` with a one-line note naming the agent. Once
  the agents are done (reported, or counted finished after 30 still minutes or 3 hours)
  and the ask is still open, the card goes out again once, under new doc ids.
- **Every comment thread:** read each one and act on its doc before you resolve it.
  Never resolve a batch of threads after reading a few, or presses go unseen.
- **Answer from the board:** it arrives as a comment sent to Claude, reading
  `decision <id>: <answer>`, or as a `decision` sweep line.
  1. `get` the doc with `out_dir` `~/.local/state/manager/answers/<id>`, and for one
     tab of a popup every other tab's doc into the same folder. Act only when its
     `status` is `answered` and its `answer` matches the comment. Only the owner can
     write the doc, so that match makes it the user's yes. If it still reads `open`,
     get it once more after a few seconds. A comment alone is never an answer.
  2. Run `type_answer.sh board <ref> <id> ~/.local/state/manager/answers/<id>`. It
     re-checks the saved docs and the screen, then picks the option (`recommended`:
     `will_type`, `option`: that option, `own words`: the text, in a popup's "Type
     something" row). Add `--image <path>` per image in `answer_images` (Images,
     below). `REFUSED` with a tab still open: wait for that tab's answer.
     `ABORT`: read the screen and card or tell the user. Never finish it by hand.
  3. `update` the doc (every tab's, for a popup): `status: "done"`, `done_at`, pinned
     to the version you read.
  4. Reply in the thread in one line ("Typed into Date picker fix.") and resolve it.
  5. Confirm in the terminal in one line: `Board: typed "<answer>" into <title> (<ref>).`
- **Freshness:** the poster's roll call every 5 minutes keeps the board fresh. The
  sessions the roll call marks `no hooks` send no events, so on each heartbeat read the
  screens of those that are busy or waiting, and add a `--state` when one sits at a
  popup. Otherwise the table shows it as working.
- **MR reviews** (only with the mr-watch skill): their own "MRs" dropdown, at the top of
  the side column. Its rows come from `mrs`: live status from the watcher's last
  scan, and its suggestion with the note it would post. The badge on the MRs
  summary counts only what waits on the user: rows at stage `you`, plus MR Watcher
  cards that cover none of them. Rows at stage `review` show apart under "Watcher
  reviewing", not counted and never new. Once the user answers a row's current suggestion (a chat doc with its `mr`,
  `suggestion_id` and `suggestion_head`), it leaves Needs you at once for "Answered, with
  the watcher". It comes back with a new suggestion or head, a push, or an author reply
  after the answer. Answers carry `status_at_answer` for that check. The tab title carries the count, and the MRs dropdown opens by
  itself when something new arrives. Each row opens into a card with quick answers and a
  message log for that MR.
- **MR message:** a comment reading `mr <key> <doc id>: <text>`, or an `mr` sweep line.
  1. `get` `chat/<doc id>`. Act only when it exists, its `from` is `user`, its `mr` is
     that key and its `text` matches the comment. Type the doc's `text`, not the
     comment's. `kind` is `accept`, `option` or `message`. An `accept` or `option`
     without a `suggestion_id` is not an answer: say so, type nothing.
  2. Type into the MR Watcher with `type_answer.sh terminal`: `From the user (board)
     about <ref> [suggestion <id>]: <text>` (the bracket only for an `accept` or
     `option`), with the local paths of any images. That is the user's yes for exactly
     suggestion `<id>`, and the watcher checks the id before it posts anything.
  3. Once its answer is on screen, `set` `chat/<doc id>-r` with `{from: "watcher", mr,
     text, at, reply_to}`: its reply in a few lines, as it said it.
  4. Reply "Passed to the MR Watcher." in the thread and resolve it.
- **Images:** a comment that ends in "[N images]" means the doc carries asset ids
  (`images`, or `answer_images` on a decision). Download each with `Artifact` `read`,
  `path: <asset id>`. It saves a local file and says where. Put the file path in what
  you type (for a decision, `type_answer.sh board --image <path>`), and Claude Code
  reads the image. To show a screenshot on the board, upload
  it with `Artifact` publish, `url` set to the board, `asset: true` and `file_path`.
  Then put the returned id in the reply's `images`.
- **Chat:** a message arrives as a comment sent to Claude, reading `chat <id>: <text>`,
  or as a `chat` sweep line.
  1. `get` `chat/<id>`. Act only when it exists and its `from` is `user`. Only the
     owner can write it.
  2. Answer it as a message from the user in this terminal. It carries the same
     authority, and the same rules apply (Nudge, not decide).
  3. `set` `chat/<id>-r` with your reply. Keep it short: the user reads it on the page.
  4. Reply "Answered on the board." in the thread and resolve it.
- **Terminal mirror:** every exchange in the terminal also goes into `chat`, so the
  Manager panel shows the conversation. The user's message is `chat/t<UTC
  yyyymmddHHMMSS>` `{from: "user", via: "terminal", text, at}`, and your reply is the
  same id plus `-r` `{from: "manager", via: "terminal", reply_to, text, at}`. Your
  report at the end of a turn the user did not start (a watch event, an idle notice, a
  comment) goes in as `chat/m<UTC>` `{from: "manager", via: "terminal", text, at}`,
  skipping quiet ticks under 120 characters. Your text in them is scrubbed like a card's
  and stays whole up to 150 KB. The panel shows the newest manager message whole and cuts
  the messages before it as a card's Full context does: 6000 bytes each and 20 KB of text
  together, the oldest dropped first with its steps under "Earlier messages not shown".
  Each of these docs, and each comment reply the poster mirrors, carries `steps` when you
  made any calls before it. They are your
  tool and agent calls, as `tool` and `agent` rows in the card `transcript` shape. A doc
  keeps the last 40 and sets `steps_truncated` when it drops some. For a `chat/<id>-r`
  you wrote yourself, the steps go in `chat/<id>-s` `{from: "manager", via: "steps",
  steps_for: "<id>", steps, at}`: the calls from the message's arrival to that write.
  The Manager panel shows them as a timeline before the reply, like a card's Full
  context. Don't write these by hand: `board.py
  chatsync` reads this session's transcript and emits only what is new, and the Board
  poster runs it every pass and posts the result (see Chat replies). Never run it
  yourself: the poster owns its cursor.
- **Control:** a request arrives as `control <id>: <action>`, or as a `control` sweep line.
  1. `get` `control/<id>`. Act only when it exists, reads `requested` and its action
     matches. A `start` reaching you means a manager already runs (the page shows Start
     whenever roll calls lag): `update` it to `done`, note "a manager is already
     running", and resolve the thread. Nothing else. Once you have acted on an `end`,
     leave a `start` at `requested` and only resolve its thread: the doorman's sweep
     takes it after you exit.
  2. `update` it to `status: "acting"`, pinned to that version.
  3. Reply "Done once I am idle." in the thread and resolve it.
  An `eod` is the user's End of day, the same as saying "end of day": set the control
  `acting`, then run SKILL.md's Wrap up end to end (every managed session downs tools,
  replies and is closed; the final report; then you end), and set it `done` just before
  your own exit.
  A `report` needs no script: run the Daily report (SKILL.md), write `reports/<date>`,
  set the control `done`, and post the TL;DR line to chat.
  A `relink` reaches you as the sweep line `control <id> relink | <result>`, once the
  sweep has run the checks (poster.py and doorman.py ensure, which stop duplicates and
  stale pid-less or blocked sessions of the same name, then
  `sweep.py selftest`, a board read through the poster). A comment for it comes first and
  holds no result: wait for the line. The sweep already set it `acting`. An account
  switch can quietly break the board watch, the poster's reads and every session's
  claude.ai connectors, so on the line:
  - Re-arm the board watch: `ArtifactComments` watch on the board URL
    (`~/.local/state/manager/board-url`).
  - Read the result. A `FAILED` part goes in the card's context and the chat line.
  - Run `doorman.py connectors`. It lists the sessions that used a claude.ai connector
    in the last 24 hours, and the MR Watcher, you included. `set` one decision for this
    workspace (`board.py id <your ref>`): question "Account switched: run /mcp in these
    sessions", one line per session in `context` (`<ref> <title>`; a `background` one
    reads "`claude attach "<title>"`, then /mcp"), recommendation "Not yet", options
    `["Done"]`. None listed: no card.
  - One chat line: "Relinked: <result>. Card up for /mcp in N sessions."
  - `update` the control `done`, with `result` and `done_at`.
  The card's answer needs nothing typed: mark it done. "Not yet" leaves it open.
  The press reaches the sweep only through a board read, and a switch can break those
  too. So when the comment came but no line followed within 6 minutes, or the user says
  "switched account" in your terminal, run `sweep.py relink <id or -> -` yourself (it
  takes about 3 minutes, so in the background) and take the steps above from the line it
  prints (the same line also comes through the watch: act once). With `-` there is no
  control doc to update.
  4. For `compact`, `restart` or `end`, start the script detached, then end the turn with
     no further tool calls. Before an `end`, run the Show done sweep (below). Before a
     `restart` or an `end`, write the handoff file (Start
     after a restart) and stop the watch Monitor, so no watch line can wake you while the
     script waits. Your last board write before an `end` or a `restart` is `update` of
     its control doc with `acted_at: <UTC now>`: the page shows Start once that is newer
     than the last roll call (for a restart, once it is also 5 minutes old, so a restart
     that went well never shows it). A `restart` is an `/exit`, then a fresh Manager
     workspace through `doorman.py launch` (the Start path: compact level 40, the model
     and effort, the board link in the first prompt). The old workspace is closed only
     when the doorman opened it. Pass the doc's `model` and `effort` as `--model <model>
     --effort <effort>` when it has them. The script waits for your prompt, so it cannot
     start until you stop:
     `mkdir -p "$TMPDIR/manager-board"; nohup ~/.claude/skills/manager/scripts/self_cmd.sh <action> --id <id> [--model <model> --effort <effort>] >> "$TMPDIR/manager-board/self_cmd.log" 2>&1 &`
  5. After a compact, the script types one line into this terminal: `Board: compact
     <id> finished. Close it from the log.` It comes from the script, not from the
     user, and only means: do this step. The sweep closes a finished compact, restart or
     end itself, so `get` the doc first: if it reads `done` or `failed`, there is nothing
     to do. After a restart or an end, the sweep or the next `/manager` start does it.
     Find the last log line for that id: `grep " <id> " "$TMPDIR/manager-board/self_cmd.log" | tail -1`.
     A line with `restart done` (restart), `COMPACTED` or `NUDGED` (compact), or `EXITED`
     (end), means `done`. One with `gave up` means `failed`, with that line as `note`.
     Any other line means it is still running. A restart that fails, or an end whose
     `/exit` does not take, also posts a cmux notification, so the user can start the
     manager themselves.
- **Heartbeat sweep:** the Board poster's job (sweep.py). Run it yourself only while
  `poster.py ensure --check-sweep` shows `no-sweep`: `query` decisions where `status ==
  "answered"`, and `list` chat for the user's messages with no `-r` reply. Handle any
  you find with the same steps. Then `list` control, leaving every `relink` alone (the
  sweep's, it reaches you as a line):
  - `requested` and under 20 minutes old: handle it as above.
  - `requested` and older: `failed`, note "expired". The user can press the button again.
  - `acting`: close it from the log (step 5). Not a `start`: those are the doorman's.
- **Start after a restart:** a restart starts a fresh session, so the board carries
  the queue across it. At `/manager` start, before the opening report, `query`
  decisions where `status == "open"`. They are the attention queue. Read each one's
  screen again before you recommend. Then read the newest
  `~/.local/state/manager/handoff-*.md` (after an end it is usually yesterday's) and
  today's if that differs: it carries what the board does not (paused gates, replies
  still owed to the user). Before a restart or an end, write today's,
  `handoff-<local date>.md`. Then close any `compact`, `restart` or `end` doc that
  reads `acting` (step 5 above), and set any `compact`, `restart` or `end` that still
  reads `requested` to `failed`, note "no manager was running". It came in before this
  session started, and an old End would otherwise quit the new one. A `start` that
  reads `requested` or `acting` is met by this session: set it `done`.
- **Show done sweep:** the page's Show done list is every decision not `open`. You
  clear it whenever you end: in Wrap up (SKILL.md) and before an `end` (step 4 above).
  1. Settle first: `query` decisions where `status == "answered"`. Type each in and
     mark it `done`, the usual way. When its gate went away or its session has closed,
     set it `withdrawn` instead and carry its answer in the handoff file as a reply
     still owed.
  2. Then delete the decisions that read `done` or `withdrawn`. In Wrap up that is all
     of them, once the final report exists. Before an `end`, only those whose
     `done_at`, else `answered_at`, else `opened_at` falls before local midnight: the
     day's report still counts today's. Keep one that an open decision's
     `transcript_from` names: that card shows its conversation.
- **Wrap up:** delete every roll call and alerts doc but the newest, then run the Show
  done sweep. Roll calls land every 5 minutes and with events, so
  also prune them when a `list` shows more than 200. A `list` gives each doc's version.
  A `batch` deletes up to 50 docs a call.

## MR approvals page

Optional, a second private page beside the board: every open MR you authored in one
GitLab group (subgroups included) that still needs approval, with a note per MR that
stays until you clear it. A page cannot call GitLab, so the Board poster feeds it, and it
needs the poster running.

- Page source: `~/.claude/skills/manager/board/mr-approvals.html`.
- Capabilities: `{"db": {"rules": [{"path": "", "read": "owner", "write": "owner"}]}}`.
- Publish it as you did the board ("Publish ~/.claude/skills/manager/board/mr-approvals.html
  as a new artifact. Capabilities: db with one rule at the root, read owner and write
  owner."), then save its URL: `echo '<URL>' > ~/.local/state/manager/mr-board-url`.
  Without that file `scripts/mrlist.py` does nothing and calls nothing.
- `./install` builds the page in your theme and, with `mr-board-url` saved, prints the line
  that republishes it to that URL.
- Scope: `MANAGER_GITLAB_USER` (as for the daily report) and `MANAGER_MR_GROUP`
  (required, no default), read through `glab`, signed in to your account. With the URL
  saved but either one unset, the sweep wakes the manager once an hour with
  `sweep failed mr page`, and the page stays empty.

Every 10 minutes the poster's sweep runs `mrlist.py run` in the background: your open
MRs, each MR and its approvals. It compares them with the docs last posted
(`mr-snapshot.json`, which names the page it was built for, so a new URL fills a new
page from scratch) and, only when something changed, reads the page's `mrs` docs for
their versions and writes a pinned batch with the page's `url` in it. A failed group
list writes nothing; one MR that fails to read keeps its doc as it was. Either leaves
one line in `$TMPDIR/manager-board/mrlist.log`. `posted_at` moves only on a change, so
the page shows when the last change was posted, not whether the poster runs.

**`mrs/<project id>-<iid>`**, written by the poster only: `project`, `project_id`, `iid`,
`title` (scrubbed), `url`, `created_at`, `draft`, `state` (`opened`, `merged`, `closed`),
`approvals_given` (counted from `approved_by`), `approvals_needed` (`approvals_required`),
`approvers` and `reviewers` (usernames only), `pipeline` (the head pipeline's status or
null), `conflicts`, `group` (`waiting`, `ready` when approvals are met or none are
required, `draft`, `done` once it ended), `updated_at`, `posted_at`, and `closed_at`
once merged or closed. An MR that leaves the open list is read once for how it ended;
its doc goes 30 days after it closed, or at once if it is still open (it left the group).

**`notes/<project id>-<iid>`**, written by the page only: `text`, `ref`
(`group/project!iid`), `title`, `url`, `updated_at`. An empty note is deleted. A note
whose MR merged, closed or left the list shows under Done until you clear it.

## Daily report

Set these in your shell profile, so the manager's shell has them:

```bash
export MANAGER_GITLAB_USER=<your GitLab username>
export MANAGER_EPIC_GROUP=<group/path whose epics count>        # optional
export MANAGER_ISSUE_PROJECT=<group/project whose issues count> # optional
export MANAGER_DAILY_VAULT=~/Notes/Daily                         # optional: markdown history
```

In scope: open epics labelled `State::InProgress` and assigned to you, and your open
issues in In Progress, Prioritized or Verification (`MANAGER_EPIC_STATES` and
`MANAGER_ISSUE_STATES` change the labels). Gaps are in-scope items in the epic states
that saw nothing that day (`MANAGER_GAP_STATES` changes them). It reads GitLab through `glab`, signed in to
your account. If your org prefers the claude.ai GitLab connector, note that a script
cannot call it. `daily snapshot --reconstruct` rebuilds a missed morning baseline from
GitLab history (label events, created and closed times), but not the tasks ticked.
Without `MANAGER_GITLAB_USER` and one of the two scopes, the sweep skips the snapshot and the 18:00 report.

## Watching

Answers reach the manager only while its watch on the board has comment auto-replies
armed. A plain `ArtifactComments` `watch` connects but does not arm them. Two things
do: the link in a plain message of the user's own in this session, or a publish from
this session. A link inside a skill's text or arguments does not count:
`/manager <board URL>` leaves a fresh session unarmed, while a plain first prompt that
carries the link arms it (fresh-start tests, 22 Oct 2026). So the doorman (Start and
Restart) and the shell function in the README open the manager with `doorman.py
prompt`: the link, then "Run the manager skill (/manager)".

A comment wakes the manager through Claude Code's auto-reply. By default that writes a
model reply first (20 to 45 seconds). Turn on fast ack, which posts a fixed reply
instead, in the `env` block of `~/.claude/settings.json`:
`"CLAUDE_CODE_ARTIFACT_COMMENT_FAST_ACK": "1"` and
`"CLAUDE_CODE_ARTIFACT_COMMENT_FAST_ACK_FIXED": "1"`. The event still waits for the
manager's turn to end, and in plan mode only the first comment gets through, so never
run the manager in plan mode.

The page sends into the standing thread (`meta/threads`, with its spares), so the
store's 1000-thread limit does not stop the wakes, and the sweep's lines reach the
manager within 2 minutes even when a comment does not. At `/manager` start and after
every resume:

1. Read the board URL from `~/.local/state/manager/board-url`.
2. `ArtifactComments` `watch` with that URL, then `watch` with no URL to list the
   watches. The board's row must say "auto-replies armed".
3. If it does not (something else started the manager): `Artifact` `read` the URL
   (the tool refuses a publish to a URL this session has not read), then `Artifact`
   publish `~/.claude/skills/manager/board/manager-board.html` with `url` set to the
   board URL. Leave `capabilities` out, so the page keeps the ones it has (passing `{}`
   clears them). Start the manager in your home folder, since the tool only publishes
   files under its working folder. Then check the row again.
4. Still not armed: say so in the opening report and ask the user to paste the board
   link into a message of their own, for example "my board is <URL>". Then run
   `ArtifactComments` `watch` with that URL. Until it is armed, the sweep is the only
   way answers get in.

When arming finally happens, a backlog of comments gets canned auto-replies that can
promise the wrong thing. Read those threads and correct them. On a notice, read only
that thread (`thread_id`), not the whole list, to keep context small.

Only the manager watches the board while it runs, and the doorman only while none
does, so no other session acts on an answer. A session that publishes or reads the
board also starts a watch, so stop it (`watch` with `on: false`) or close that session.

## When it fails

- A write fails with "no such artifact": the store flaps. Carry on in the terminal and
  retry at the next heartbeat. Never republish to fix it, since that forks the board.
  Also check that the session uses the account that owns the board.
- The page itself changes only when you republish its source to the same URL.
- The page alerts the manager only when claude.ai reports a watching session
  (`canSendToClaude`). Otherwise it saves the answer and says the manager picks it up
  at its next check, and the sweep finds it within 2 minutes.
