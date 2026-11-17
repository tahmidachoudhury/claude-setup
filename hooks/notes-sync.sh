#!/usr/bin/env bash
# Keep the notes repo in step with its remote. Wired into Claude Code hooks:
#   SessionStart -> notes-sync.sh pull   (quiet unless something needs attention)
#   SessionEnd   -> notes-sync.sh push   (detaches, so session exit is not held up)
# notes-sync.sh push-now runs the push in the foreground, for testing.
# notes-sync.sh where prints "sync <repo>" or "off <folder>".
# Works on macOS and Linux. Never exits non-zero: a sync problem must not break a session.
# The notes folder is $CLAUDE_NOTES_DIR, else notes_dir in ~/.claude/workflow.yaml, else ~/notes
# (a leading ~ or $HOME is expanded). This script is its one reader: the voice hooks and
# bootstrap.sh ask `where`. It does nothing unless that folder is a git repo.
set -u

mode="${1:-}"
state_dir="$HOME/.claude"
log="$state_dir/notes-sync.log"
marker="$state_dir/notes-sync.pending"
lock="$state_dir/notes-sync.lock"

# This script's physical path (~/.claude/hooks is a symlink), for the detached push.
self_dir="$(cd -P "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
self="$self_dir/$(basename "${BASH_SOURCE[0]}")"

notes="${CLAUDE_NOTES_DIR:-}"
if [ -z "$notes" ] && [ -f "$state_dir/workflow.yaml" ]; then
  notes="$(tr -d '\r' <"$state_dir/workflow.yaml" |
    sed -n "s/^notes_dir:[[:space:]]*['\"]\{0,1\}\([^'\"#]*\).*/\1/p" | head -n 1)"
  notes="${notes%"${notes##*[![:space:]]}"}"
fi
notes="${notes:-$HOME/notes}"
case "$notes" in
  "~" | "~/"*) notes="$HOME${notes#\~}" ;;
  '$HOME' | '$HOME/'*) notes="$HOME${notes#\$HOME}" ;;
esac
# Only a repo rooted at the notes folder: never a parent repo (dotfiles at $HOME) that holds it.
repo=""
if top="$(git -C "$notes" rev-parse --show-toplevel 2>/dev/null)" &&
  [ "$top" = "$(cd -P "$notes" 2>/dev/null && pwd -P)" ]; then
  repo="$top"
fi
host="$(uname -n | cut -d. -f1)"

export GIT_TERMINAL_PROMPT=0
if [ -z "${GIT_SSH_COMMAND:-}" ] && [ -z "$(git -C "${repo:-.}" config core.sshCommand 2>/dev/null)" ]; then
  export GIT_SSH_COMMAND="ssh -o BatchMode=yes -o ConnectTimeout=10"
fi

mkdir -p "$state_dir"

log() { printf '%s [%s] %s %s\n' "$(date -u +%FT%TZ)" "$host" "$mode" "$*" >>"$log"; }

# Leave a one-line warning for the next session start to print; git's detail goes to the log.
warn() {
  log "WARN $1 $(printf '%s' "${2:-}" | tr '\n' ' ')"
  printf 'notes-sync (%s, %s): %s Details in %s\n' "$host" "$(date -u +%FT%TZ)" "$1" "$log" >"$marker"
}

# GNU timeout where present, else perl's alarm (macOS has no timeout), else run unbounded.
with_timeout() {
  local secs="$1"; shift
  if command -v timeout >/dev/null 2>&1; then
    timeout "$secs" "$@"
  elif command -v perl >/dev/null 2>&1; then
    perl -e 'alarm shift; exec @ARGV or exit 127' "$secs" "$@"
  else
    "$@"
  fi
}

# mkdir is atomic on every filesystem we care about; flock is not on macOS.
take_lock() {
  local waited=0 max="$1" pid
  while ! mkdir "$lock" 2>/dev/null; do
    pid="$(cat "$lock/pid" 2>/dev/null || true)"
    if [ -n "$pid" ] && ! kill -0 "$pid" 2>/dev/null; then
      rm -rf "$lock"
      continue
    fi
    [ "$waited" -ge "$max" ] && return 1
    sleep 1
    waited=$((waited + 1))
  done
  echo $$ >"$lock/pid"
  trap 'rm -rf "$lock"' EXIT
}

rebase_in_progress() {
  local gd
  gd="$(git rev-parse --git-dir)"
  [ -d "$gd/rebase-merge" ] || [ -d "$gd/rebase-apply" ]
}

do_pull() {
  [ -f "$marker" ] && cat "$marker"
  if ! take_lock 5; then
    log "skipped: another sync holds the lock"
    return
  fi
  if rebase_in_progress; then
    echo "notes-sync: a rebase is in progress in $repo; finish or abort it."
    log "skipped: rebase in progress"
    return
  fi
  if out="$(with_timeout 20 git pull --rebase --autostash -q 2>&1)"; then
    log "ok"
  else
    rebase_in_progress && git rebase --abort >/dev/null 2>&1
    log "FAIL $(printf '%s' "$out" | tr '\n' ' ')"
    echo "notes-sync: pull failed, working from the local copy. Details in $log"
  fi
}

do_push() {
  if ! take_lock 60; then
    log "skipped: another sync holds the lock"
    return
  fi
  if rebase_in_progress; then
    warn "a rebase is in progress in $repo; nothing pushed. Finish or abort it."
    return
  fi

  if [ -n "$(git status --porcelain)" ]; then
    git add -A
    if ! out="$(git commit -q -m "chore(notes): sync from $host" 2>&1)"; then
      git reset -q
      warn "commit failed, changes left unstaged." "$out"
      return
    fi
    log "committed $(git rev-parse --short HEAD)"
  fi

  if ! out="$(with_timeout 60 git pull --rebase -q 2>&1)"; then
    rebase_in_progress && git rebase --abort >/dev/null 2>&1
    warn "pull before push failed (conflict or network); local commits kept, not pushed. Resolve in $repo with git pull --rebase." "$out"
    return
  fi

  if [ "$(git rev-list --count '@{u}..HEAD' 2>/dev/null || echo 1)" -gt 0 ]; then
    if ! out="$(with_timeout 60 git push -q 2>&1)"; then
      warn "push failed; local commits kept." "$out"
      return
    fi
    log "pushed $(git rev-parse --short HEAD)"
  else
    log "nothing to push"
  fi
  rm -f "$marker"
}

if [ "$mode" = where ]; then
  if [ -n "$repo" ]; then echo "sync $repo"; else echo "off $notes"; fi
  exit 0
fi
if [ -z "$repo" ]; then
  log "no git repo at $notes; nothing to sync"
  exit 0
fi
cd "$repo" || exit 0

case "$mode" in
  pull)
    do_pull
    ;;
  push)
    # Detach into a new session so Claude Code exiting does not kill the sync.
    if command -v setsid >/dev/null 2>&1; then
      nohup setsid "$self" push-now </dev/null >>"$log" 2>&1 &
    else
      nohup perl -MPOSIX -e 'POSIX::setsid(); exec @ARGV' "$self" push-now </dev/null >>"$log" 2>&1 &
    fi
    ;;
  push-now)
    do_push
    ;;
  *)
    echo "usage: $(basename "$0") pull|push|push-now|where" >&2
    ;;
esac
exit 0
