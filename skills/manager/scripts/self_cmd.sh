#!/bin/zsh
# self_cmd.sh compact|restart|end|check [--id CONTROL_ID] [--model ID --effort LEVEL] [workspace ref]
#
# Types /compact or /exit into the manager's own workspace once the manager is idle at
# its prompt. A restart is an /exit, then a fresh Manager workspace through the doorman's
# launch path (doorman.py launch), so it gets the same env, model, effort and board link
# as a Start. --model and --effort come from the control doc (the board's Manager panel)
# and are saved as the pick; without them the saved pick or the default applies. Once the
# new manager is up, the old workspace is closed, but only when the doorman opened it
# (doorman.py records the ref): one you opened yourself may hold more than the manager.
# The manager starts it detached, then ends its turn:
#   mkdir -p "$TMPDIR/manager-board"
#   nohup ~/.claude/skills/manager/scripts/self_cmd.sh restart --id <control id> \
#     --model <model> --effort <effort> >> "$TMPDIR/manager-board/self_cmd.log" 2>&1 &
# Idle means the prompt box at the bottom of the screen, no working line above it and
# no popup, on two reads in a row. It waits up to 10 minutes, then logs why it gave up.
# Each line goes in through type_answer.sh, which checks the prompt before and after
# typing and stops on real typed text. Every log line names the control id, and the
# last one for an id reads COMPACTED or NUDGED (compact), "restart done" (restart), or
# EXITED (end), when it worked. After a compact the script waits for the prompt again and types one
# line into the manager, "Board: compact <id> finished. Close it from the log.", so it
# closes the control doc.
# A restart that fails after /exit, or an end whose /exit does not take, posts a cmux
# notification, since no manager is left to read the log.
# `check` prints one idle verdict and sends nothing.
# The ref defaults to the workspace this runs in (CMUX_WORKSPACE_ID).
export CMUX_QUIET=1
HERE=${0:A:h}
ACTION=$1; shift
ID=-; R=""; PICK=()
while (( $# )); do
  case $1 in
    --id) ID=${2:-}; shift; (( $# )) && shift ;;
    --model|--effort) [[ -n ${2:-} ]] && PICK+=($1 $2); shift; (( $# )) && shift ;;
    *) R=$1; shift ;;
  esac
done
[[ -n $R ]] || R=$(python3 -c "import sys; sys.path.insert(0, '$HERE'); from cmuxlib import SELF, workspaces; print((workspaces() or {}).get(SELF, ('',))[0] or '')")
log() { print -r -- "$(date -u +%FT%TZ) $ACTION $ID ${R:-?}: $*"; }
pause() { python3 -c "import time; time.sleep($1)"; }

state() {
  cmux read-screen --workspace $R --lines 40 </dev/null | python3 -c '
import re, sys
lines = [l.rstrip() for l in sys.stdin.read().splitlines()]
while lines and not lines[-1].strip():
    lines.pop()
# Read only the bottom of the screen: the prompt box, the status lines under it, a popup,
# and the working line ("✻ Compacting conversation… (34s"). Conversation text further up
# may quote any of these markers. Above the box, walk up past blank lines, indented
# lines (task lists, hints) and notices (✦), and test only the first line that starts
# at column 0. While Claude works, that line is its working line.
popups = ("Enter to select", "Esc to cancel", "to navigate", "Do you want to proceed", "Submit answers")
working = re.compile(r"\S\s+[A-Za-z][\w'"'"' -]*…\s*\(\d")
rule = lambda l: l.strip().startswith("─")
prompt = next((i for i in range(len(lines) - 1, 0, -1)
               if lines[i].lstrip().startswith("❯") and rule(lines[i - 1])), None)
if not lines:
    print("unknown: screen unreadable")
elif any(p in l for l in lines[-4:] for p in popups):
    print("popup: a dialog or question is open")
elif prompt is None:
    print("unknown: no prompt box")
elif prompt < len(lines) - 20:
    print("unknown: the prompt box is not at the bottom")
elif (first := next((l for l in reversed(lines[max(0, prompt - 31):prompt - 1])
                     if l.strip() and not l[0].isspace() and not l.startswith(("✦", "❯"))), "")) \
        and working.match(first):
    print("busy: the working line is showing")
else:
    print("idle")
'
}

# Wait for two idle reads in a row, five seconds apart.
wait_idle() {
  local limit=$1 start=$SECONDS s last=""
  while (( SECONDS - start < limit )); do
    s=$(state)
    if [[ $s == idle && $last == idle ]]; then return 0; fi
    last=$s
    pause 5
  done
  log "gave up after ${limit}s, last read: $s"
  return 1
}

# After /exit: Claude has quit once the screen shows no prompt box on two reads in a row
# (only the shell is left). A busy or popup read means Claude is still there, so keep
# looking for a minute.
wait_exit() {
  local start=$SECONDS last=""
  s=""
  while (( SECONDS - start < 60 )); do
    pause 5; s=$(state)
    if [[ $s == "unknown: no prompt box" && $last == $s ]]; then return 0; fi
    last=$s
  done
  return 1
}

send() {
  local out; out=$("$HERE/type_answer.sh" terminal $R "$1"); log "$out"
  # Text this script typed that did not check out stays in the prompt: delete it, so the
  # next try starts clean. Real typed text ("prompt holds real text") is never touched.
  if [[ $out == *"typed line reads"* ]]; then
    for i in {1..$(( ${#1} + 4 ))}; do cmux send-key --workspace $R backspace </dev/null >/dev/null; done
  fi
  [[ $out == SENT* ]]
}

if [[ -z $R ]]; then log "gave up: no workspace ref (not in cmux, and none given)"; exit 2; fi
case $ACTION in
  check)
    print -r -- "$(state)"
    ;;
  compact)
    log "waiting for the prompt"
    wait_idle 600 || exit 1
    send "/compact" || exit 1
    # Tell the manager once the compact is over, so it closes the control doc.
    pause 5
    wait_idle 600 || exit 1
    log "COMPACTED"
    if send "Board: compact $ID finished. Close it from the log."; then log "NUDGED"; else exit 1; fi
    ;;
  restart)
    # The manager stopped its watch before starting this, so every failure must say so,
    # and what to do changes once Claude has quit.
    left="The manager is still there but not watching. Type /manager in the Manager workspace."
    restart_failed() {
      log "gave up: $1"
      cmux notify --title "Manager restart failed" --body "$1. $left" \
        --workspace $R </dev/null >/dev/null
      exit 1
    }
    log "waiting for the prompt"
    wait_idle 600 || restart_failed "the prompt never came up"
    send "/exit" || restart_failed "/exit did not go in"
    wait_exit || restart_failed "Claude was still there a minute after /exit (last read: $s)"
    log "EXITED"
    left="No manager is running. Press Start manager on the board, or start one from a shell (README, First run)."
    # `claude agents` can list the old session for a moment after it quits, and the
    # launch refuses while a manager is up.
    up=""; start=$SECONDS
    while (( SECONDS - start < 60 )); do
      up=$(python3 "$HERE/doorman.py" state)
      [[ $up == down ]] && break
      pause 5
    done
    [[ $up == down ]] || restart_failed "the old manager still showed as $up a minute after /exit"
    opened=$(cat "${MANAGER_STATE_DIR:-$HOME/.local/state/manager}/manager-workspace" 2>/dev/null)
    out=$(python3 "$HERE/doorman.py" launch $PICK); log "$out"
    case $out in
      LAUNCHED*|"ALREADY UP"|"ALREADY STARTING") ;;
      *) restart_failed "the new manager did not start ($out)" ;;
    esac
    # A workspace the doorman opened holds only a shell now. Closing it leaves one Manager
    # workspace. Read the record before this launch's new one replaced it.
    if [[ $opened == "$R" ]]; then
      closed=$(cmux close-workspace --workspace $R </dev/null 2>&1)
      [[ $closed == OK* ]] && closed="closed the old workspace" || closed="the old workspace did not close: $closed"
    else
      closed="left the old workspace open (not one the doorman opened)"
    fi
    log "restart done, $closed"
    exit 0
    ;;
  end)
    # The manager stopped its watch before starting this, so every failure must say so.
    end_failed() {
      log "gave up: $1"
      cmux notify --title "Manager end failed" \
        --body "$1. The manager is not watching. Type /exit or /manager in the Manager workspace." \
        --workspace $R </dev/null >/dev/null
      exit 1
    }
    log "waiting for the prompt"
    wait_idle 600 || end_failed "the prompt never came up"
    send "/exit" || end_failed "/exit did not go in"
    wait_exit && { log "EXITED"; exit 0; }
    end_failed "Claude was still there a minute after /exit (last read: $s)"
    ;;
  *)
    print -u2 "usage: self_cmd.sh compact|restart|end|check [--id CONTROL_ID] [--model ID --effort LEVEL] [workspace ref]"; exit 2
    ;;
esac
