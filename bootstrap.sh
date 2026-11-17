#!/usr/bin/env bash
# Link this repo's Claude Code config into ~/.claude. Safe to run any number of times.
# Works on macOS and Linux (and WSL). Anything real in the way of a link is renamed to
# *.pre-bootstrap first, never overwritten. Your own copies of CLAUDE.md, workflow.yaml and
# voice-profile.md are created from their examples only when absent, and never touched after that.
set -euo pipefail

repo="$(cd -P "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
dest="$HOME/.claude"

missing=0
need() {
  if ! command -v "$1" >/dev/null 2>&1; then
    echo "missing: $1. $2" >&2
    missing=1
  fi
}
need git "Install it (macOS: xcode-select --install; Debian/Ubuntu: sudo apt install git)."
need python3 "The Claude hooks are Python. Install it (macOS: xcode-select --install; Debian/Ubuntu: sudo apt install python3)."
[ "$missing" -eq 0 ] || exit 1
command -v glab >/dev/null 2>&1 || echo "note: glab not found. Optional, but the skills use it for GitLab work."
command -v perl >/dev/null 2>&1 || command -v timeout >/dev/null 2>&1 ||
  echo "note: neither timeout nor perl found; notes-sync will run git without a time limit."

link() {
  local target="$1" path="$2"
  if [ -L "$path" ]; then
    if [ "$(readlink "$path")" = "$target" ]; then
      echo "ok       $path"
      return
    fi
    rm "$path"
  elif [ -e "$path" ]; then
    local saved="$path.pre-bootstrap"
    [ -e "$saved" ] && saved="$saved.$(date +%Y%m%d%H%M%S)"
    mv "$path" "$saved"
    echo "saved    $path -> $saved"
  fi
  ln -s "$target" "$path"
  echo "linked   $path -> $target"
}

# A personal file: copied once from its example, then yours to edit. A symlink is never
# replaced, but it is not a copy of the example either, so say where it points.
seed() {
  local example="$1" path="$2"
  if [ -L "$path" ] && [ ! -e "$path" ]; then
    echo "warning: $path is a broken symlink (-> $(readlink "$path")); left as is." >&2
    echo "         Remove it and re-run to get a copy of $example." >&2
  elif [ -L "$path" ]; then
    echo "warning: $path is a symlink to $(readlink "$path"), not your own copy; left as is." >&2
    echo "         If that is not the file you want, remove the link and re-run to copy $example." >&2
  elif [ -e "$path" ]; then
    echo "kept     $path"
  else
    cp "$example" "$path"
    echo "created  $path (from $example; edit it)"
  fi
}

mkdir -p "$dest/skills"
seed "$repo/config/CLAUDE.example.md" "$dest/CLAUDE.md"
seed "$repo/config/workflow.example.yaml" "$dest/workflow.yaml"
seed "$repo/skills/stop-slop/references/voice-profile.md" "$dest/voice-profile.md"
link "$repo/settings.json" "$dest/settings.json"
link "$repo/statusline.py" "$dest/statusline.py"
link "$repo/hooks" "$dest/hooks"
link "$repo/claudish" "$dest/claudish"
for skill in "$repo"/skills/*/; do
  name="$(basename "$skill")"
  link "$repo/skills/$name" "$dest/skills/$name"
done

if git -C "$repo" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  git -C "$repo" config core.hooksPath githooks
  echo "ok       core.hooksPath = githooks"
fi

# notes-sync is optional: it runs only when the notes folder is the root of a git repo.
where="$("$repo/hooks/notes-sync.sh" where)"
case "$where" in
  "sync "*)
    notes="${where#sync }"
    echo "ok       notes-sync will sync $notes"
    if [ -z "$(git -C "$notes" config user.email || true)" ]; then
      echo "warning: git user.email is not set; notes-sync cannot commit until it is." >&2
      echo "         git config --global user.name 'Your Name'; git config --global user.email you@example.com" >&2
    fi
    ;;
  *)
    echo "note: ${where#off } is not a git repo, so notes-sync stays off (notes_dir in $dest/workflow.yaml)."
    ;;
esac
