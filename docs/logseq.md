# Logseq notes graph

**TL;DR:** install Logseq OG, create a graph in your notes folder, and choose where that folder lives. The CLAUDE.md template already tells Claude to keep its memories there as linked Logseq pages.

## Install Logseq OG

In April 2026 Logseq split into two apps. Logseq OG is the note app as you know it: it keeps a graph as a folder of Markdown files, like an Obsidian vault. Plain Logseq 2.0 keeps notes in a database, and at the time of writing it doesn't read back edits made to its Markdown copy. Claude works with plain files, so install Logseq OG.

On macOS:

```bash
brew install --cask logseq-og
```

Check the name: the `logseq` cask installs the database app. For Linux, Windows or Android, download Logseq OG from its [releases page](https://github.com/logseq/og/releases). Its first release, 1.0.0, is marked beta testing there. Logseq OG gets security and Electron fixes, but no new features.

## Create the graph

1. Create the notes folder:

   ```bash
   mkdir -p ~/notes/pages
   ```

2. Open Logseq OG, add a new graph and choose `~/notes`. Logseq adds `journals/` and `logseq/` next to `pages/`.
3. Set `notes_dir: ~/notes` in `~/.claude/workflow.yaml`. Use the same path for `{{NOTES_DIR}}` in `~/.claude/CLAUDE.md`.
4. Create the memory index page, so Claude has something to read in its first session:

   ```bash
   echo '- Index of memory pages, one line each.' > ~/notes/pages/claude-memory.md
   ```

## Choose where the graph lives

The graph is a folder of Markdown files, so any of these three works. Pick one.

### Local only

Keep the folder on this machine and leave it out of git. Nothing syncs, so back it up yourself, for example with Time Machine. notes-sync stays off, since it only acts on a git repo.

### GitHub

Make the folder a git repo with a private GitHub remote:

```bash
cd ~/notes
git init -b main
printf 'logseq/bak/\nlogseq/.recycle/\n.DS_Store\n' > .gitignore
git add -A
git commit -m "chore: start notes graph"
gh repo create notes --private --source . --push
```

The notes-sync hook in this repo then keeps it in step. It pulls at the start of each Claude session, then commits and pushes at the end. On a second machine, clone the notes repo to the same path and open it in Logseq OG as a graph.

Logseq OG can also commit on a timer, from the Version control tab in its settings. This adds local history between Claude sessions, but it never pushes. If you turn it on, keep the interval at 60 seconds or more, so its commits don't collide with notes-sync.

### Cloud drive

Put the folder inside iCloud Drive, Dropbox, Google Drive or OneDrive. Point `notes_dir` and `{{NOTES_DIR}}` at it, and quote the path in workflow.yaml if it has spaces. Do not make a cloud-drive folder a git repo as well, since the drive and git both rewrite `.git`, which can corrupt the repo. Edit on one device at a time, because the drives make conflict copies when two devices change the same page.

## How Claude uses the graph

The "Notes and memory" section of `config/CLAUDE.example.md` holds the rules. Claude reads `pages/claude-memory.md` at the start of each session. It writes each memory as its own page with `type::`, `description::` and `tags:: claude-memory` properties, and links pages with `[[...]]`. After a session that changed something, it adds a short entry to that day's journal.

In Logseq you browse the same notes as a graph. A page shows every page that links to it, and the `claude-memory` page lists every page tagged with it. Graph view shows how the pages connect.

If a page that Claude wrote doesn't appear, re-index the graph from the graph menu.
