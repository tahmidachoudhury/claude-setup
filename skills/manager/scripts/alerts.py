#!/usr/bin/env python3
"""Alert triage for the Teams alert channels: pure local logic, no network.

The manager fetches new messages with the claude.ai Microsoft 365 connector (a script
cannot call it) and hands them over as JSON. This script keeps a cursor per channel and
the open incidents in ~/.local/state/manager/alerts/state.json, pairs each "down" with
its recovery, and prints what the manager should do next.

    alerts.py ingest FILE... [--now ISO]
        Each FILE holds Teams messages: the read_resource result for each new message
        (it carries the card, its channelId and the time), as a JSON list or one per
        line. teams_list_channel_messages rows work too, but their cards are empty, so
        read each card first. A {"<channel id>": {"name": ..., "messages": [...]}} map
        also works.
    alerts.py tick [--now ISO]
        Only the timers: 10 minutes to self-heal, due rechecks, overdue agents.
    alerts.py verdict ID --verdict self-heal|needs-you|unknown --reason TEXT
                         [--next TEXT] [--recheck MINUTES|ISO]
        Record a triage agent's answer.
    alerts.py clear ID [--reason TEXT]
        The user dealt with it (or it needs nothing): mark it resolved.
    alerts.py doc
        Write the board doc again (also written whenever something changes).
    alerts.py channels
        Print the team and the watched channels, one "channel <id> <name>" line each,
        for the manager to fetch.
    alerts.py search-reads [--now ISO]
        The Teams searches that find new cards in the watched channels, as JSON: one
        chat_message_search input per hour since the last sweep (query "*", sender
        Workflows), reaching back SEARCH_LAG_MIN for the index's lag. A gap over
        SEARCH_MAX_WINDOWS hours comes back as "gap" for the manager.
    alerts.py search-ingest FILE... [--to ISO]
        Each FILE is {"search": input, "hits": [...], "more": next offset or null}. Keeps
        hits on the watched channels that are not ingested yet (the state's seen list)
        and not suppressed, and prints "read <channel> <id>" for each card still to read.
        Pages come back newest first, so an id below the newest known one is not proof
        of a card already read. "more <i> <offset>" asks for the next page of FILE i, and "health" asks
        for a liveness search when nothing came back. --to moves the sweep's cursor there.
    alerts.py search-health FILE
        FILE holds a liveness search (query "*", any sender, the last hour). Prints
        "unhealthy <why>" when it is empty in local working hours.

A card whose text matches suppress.json in the state folder ([{"match", "until", "note"}],
case-insensitive, "until" optional) is skipped, as your "leave it" rulings say.

Every run prints action lines:
    read <channel> <message id>   a card nobody read yet: read_resource it, ingest it
    agent <id> <prompt file>   start one triage agent (sonnet, xhigh) with that prompt
    needs-you <id> <monitor>: <why>   raise it with the user (badge, pane, one push)
    self-healed <id> <monitor>        logged, nothing to do
    board doc_id <id> file_path <path>   ArtifactData set, collection "alerts"
Each board doc is new (a snapshot of today's incidents), so it needs no version pin.
"""
import datetime
import fcntl
import hashlib
import html
import json
import os
import re
import sys
import urllib.parse

from cmuxlib import local_tz

STATE_DIR = os.path.expanduser(os.environ.get("MANAGER_ALERTS_DIR") or "~/.local/state/manager/alerts")
STATE = os.path.join(STATE_DIR, "state.json")
HEAL_MIN = 10        # a down that recovers within this is self-healed, no agent
AGENT_OVERDUE_MIN = 60
DEFAULT_RECHECK_MIN = 30
DOC_CAP = 200
DOC_BYTES = 200 * 1024  # under the store's 256 KiB per doc
AGENT_TRIES = 2      # then it goes to the user as "triage gave no answer"
KEEP_DAYS = 7        # cleared incidents older than this leave the state file
# The watched channels: none until you set them. Write a JSON file at
# $MANAGER_ALERT_CHANNELS (default <state dir>/channels.json):
#   {"team": "<team id>", "channels": {"<channel id>": "<channel name>"}}
TEAM = ""
CHANNELS = {}
try:
    with open(os.path.expanduser(os.environ.get("MANAGER_ALERT_CHANNELS") or os.path.join(STATE_DIR, "channels.json"))) as _f:
        _cfg = json.load(_f)
    TEAM, CHANNELS = _cfg.get("team") or TEAM, _cfg.get("channels") or CHANNELS
except (OSError, ValueError):
    pass
LOCAL_TZ = local_tz()  # config.json "tz"

UP = re.compile(r"\b(back online|recovered|resolved|healthy|synced|closed|is up|up again)\b|\[\W*up\s*\]|\bstatus:\s*up\b", re.I)
DOWN = re.compile(r"\b(down|offline|unreachable|critical|firing|triggered|failed|failing|degraded|"
                  r"outofsync|out of sync|unhealthy|opened|incident|alert|error)\b|\[\W*down\s*\]"
                  r"|^\s*(high|medium)\s+-\s", re.I)  # New Relic "<Priority> - <condition>" cards
NOTICE = re.compile(r"\b(expir\w*|renew\w*|certificate|will expire|days left)\b", re.I)
NOISE = re.compile(r"\b(down|up|offline|online|back|recovered|resolved|healthy|synced|closed|opened|critical|"
                   r"high|firing|triggered|failed|failing|degraded|outofsync|out of sync|unhealthy|incident|alert|"
                   r"error|status|issue|priority|again|is|the|has|been|for|ok)\b|[^\w\s.\-/:]|\d{1,2}:\d{2}(:\d{2})?|\b\d+\b", re.I)
# A New Relic card's title line is "[RESOLVED - ]<Priority> - <issue title>". A pod in the title ends
# in a GitLab Runner job suffix (runner-0oy6pb9ld-project-12345678-concurrent-0-g5vajtxx) or in
# Kubernetes' generated one, drawn from its own alphabet (airflow-worker-5d7d6fb94f-mt78w, node-exporter-x7k2p),
# after a CronJob's minute count for a Job's pod (backup-29870431-x7k2p).
NR_STATUS = re.compile(r"^(?:resolved\s*-\s*)?(?:(?:critical|high|medium|low)\s*-\s*)?", re.I)
POD_SUFFIX = re.compile(r"-(?:project-\d+-concurrent-\d+-[a-z0-9]+"
                        r"|(?:(?:[bcdfghjklmnpqrstvwxz2456789]{8,10}|\d{8,10})-)?[bcdfghjklmnpqrstvwxz2456789]{5})(?=\s*\||$)")


def now_from(args):
    if "--now" in args:
        return parse(args[args.index("--now") + 1]) or sys.exit("--now needs an ISO time")
    return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)


def parse(stamp):
    """An aware UTC-or-offset time, or None. Pads Graph's short fractions (.02Z), which
    Python before 3.11 refuses, and takes a time with no zone as UTC."""
    s = re.sub(r"\.(\d+)", lambda m: "." + (m.group(1) + "000000")[:6], str(stamp or "").strip().replace("Z", "+00:00"), count=1)
    try:
        t = datetime.datetime.fromisoformat(s)
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=datetime.timezone.utc)


def iso(t):
    return t.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load():
    try:
        with open(STATE) as f:
            st = json.load(f)
        st.setdefault("last_up", {})
        return st
    except (OSError, ValueError):
        return {"cursors": {}, "seen": [], "incidents": {}, "last_up": {}}


def save(st):
    os.makedirs(STATE_DIR, exist_ok=True)
    tmp = STATE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f, indent=1)
    os.replace(tmp, STATE)


def card_text(node):
    """Every text-like value in an Adaptive Card or connector card, in order."""
    out = []
    if isinstance(node, str):
        try:
            return card_text(json.loads(node))
        except ValueError:
            return [node]
    if isinstance(node, dict):
        for k in ("summary", "title", "text", "subtitle", "activityTitle", "activitySubtitle", "activityText", "value", "name"):
            if isinstance(node.get(k), str):
                out.append(node[k])
        for v in node.values():
            if isinstance(v, (dict, list)):
                out += card_text(v)
    elif isinstance(node, list):
        for v in node:
            out += card_text(v)
    return out


def strip_html(s):
    return html.unescape(re.sub(r"<[^>]+>", " ", s or ""))


def channel_of(msg):
    if msg.get("channelId"):
        return msg["channelId"]
    m = re.search(r"/channels/([^/]+)/messages/", msg.get("uri") or msg.get("webUrl") or "")
    return urllib.parse.unquote(m.group(1)) if m else None


def normalise(msg):
    """{id, at, bot, sender, text} from a Teams message as the connector returns it.
    A person's post carries a user id; a workflow or connector post (Uptime Kuma, New
    Relic, ArgoCD) does not."""
    frm = msg.get("from") or {}
    person = bool(frm.get("userId") or frm.get("user") or frm.get("email") or frm.get("id"))
    sender = frm.get("displayName") or (frm.get("application") or frm.get("user") or {}).get("displayName") or ""
    parts = [msg.get("subject") or "", msg.get("summary") or "", (msg.get("body") or {}).get("content") or "",
             msg.get("bodyPreview") or ""]
    for a in msg.get("attachments") or []:
        parts += card_text(a.get("content"))
    if msg.get("card"):
        parts += card_text(msg["card"])
    lines, seen = [], set()
    for line in strip_html("\n".join(p for p in parts if p and p.strip())).splitlines():
        line = re.sub(r"[ \t]+", " ", line).strip()
        if line and line not in seen:
            seen.add(line)
            lines.append(line)
    unread = not lines and any(not a.get("content") for a in msg.get("attachments") or [])
    t = parse(msg.get("createdDateTime") or msg.get("created_at") or msg.get("at"))
    return {"id": msg.get("id"), "at": iso(t) if t else None,
            "bot": not person and msg.get("messageType", "message") == "message", "sender": sender,
            "text": "\n".join(lines), "unread": unread}


def classify(text):
    """down, up or notice. Recovery words win, since a recovery often repeats the alert."""
    first = text[:400]
    if UP.search(first):
        return "up"
    if NOTICE.search(first):
        return "notice"
    if DOWN.search(first):
        return "down"
    return None


def monitor_of(text, channel_name):
    """A stable name for what alerted: a New Relic card's title, Uptime Kuma's [Monitor],
    an ArgoCD application, a condition, else the first line with the status words taken out.
    A New Relic title loses RESOLVED and the priority, so a recovery names the same as its
    alert, and a pod's generated suffix, so one workload's pods are one incident."""
    if "New Relic](" in text:  # its "[View on New Relic](...)" link is no [Monitor]
        lines = [l for l in text.splitlines() if "New Relic](" not in l]
        title = next((l for l in lines if NR_STATUS.match(l).group()), lines[0] if lines else "")
        return POD_SUFFIX.sub("", NR_STATUS.sub("", title)).strip(" -")[:120] or channel_name.lower()
    for m in re.finditer(r"\[([^\]]{2,80})\]", text[:300]):
        if not re.fullmatch(r"\W*(up|down|pending|maintenance)\W*", m.group(1), re.I):
            return m.group(1).strip()
    m = re.search(r"\bapplication\s+['\"]?([\w.\-/]+)", text, re.I)
    if m and m.group(1).rstrip(".-/"):
        return "argocd:" + m.group(1).rstrip(".-/")
    m = re.search(r"\b(?:condition|policy|monitor|check)\s*[:\-]\s*([^\n]{3,80})", text, re.I)
    if m:
        return m.group(1).strip()
    line = next((l for l in text.splitlines() if l.strip()), text)
    key = re.sub(r"\s+", " ", NOISE.sub(" ", line)).strip(" -:.").lower()
    return (key or channel_name.lower())[:80]


def issue_of(text):
    """The New Relic issue id in a card's link (its RESOLVED card carries the same), else None."""
    m = re.search(r"New Relic\]\(\S*?/issues/([\w-]+)", text)
    return m and m.group(1)


def new_id(channel, monitor, at):
    h = hashlib.sha1(f"{channel}|{monitor}|{at}".encode()).hexdigest()[:5]
    return "a" + parse(at).strftime("%Y%m%d%H%M%S") + "-" + h


def open_for(st, channel, monitor):
    return next((i for i in st["incidents"].values() if i["channel"] == channel and i["monitor"] == monitor
                 and i["status"] in ("open", "triaging", "will-self-heal", "needs-you")), None)


def read_input(paths):
    """{channel id: [messages]} from files of read_resource results, list rows (a JSON
    list or one per line) or a channel map."""
    by = {}
    for path in paths:
        raw = open(path).read()
        try:
            data = json.loads(raw)
            msgs = data if isinstance(data, list) else None
        except ValueError:
            data, msgs = None, [json.loads(l) for l in raw.splitlines() if l.strip()]
        if msgs is None and isinstance(data, dict) and "id" not in data:
            for ch, entry in data.items():
                by.setdefault(ch, []).extend(entry.get("messages", []) if isinstance(entry, dict) else entry)
            continue
        for m in msgs if msgs is not None else [data]:
            if isinstance(m, dict) and m.get("id") and channel_of(m):
                by.setdefault(channel_of(m), []).append(m)
    for ch, msgs in by.items():  # a read_resource result supersedes its list row
        best = {}
        for m in msgs:
            if m["id"] not in best or m.get("attachments") and any(a.get("content") for a in m["attachments"]):
                best[m["id"]] = m
        by[ch] = list(best.values())
    return by


def clear(inc, at):
    """A recovery for this incident: self-healed when it came within HEAL_MIN of the down
    (an agent may have started already), else resolved."""
    inc["prev_status"] = inc["status"]
    healed = (parse(at) - parse(inc["opened_at"])).total_seconds() <= HEAL_MIN * 60
    inc["status"] = "self-healed" if healed and inc["status"] in ("open", "triaging") else "resolved"
    inc["cleared_at"] = at


def ingest(st, data, unread_out, now=None):
    """Handle new messages. A card nobody has read yet (a list row, whose card text is
    empty) is left unhandled and reported, and the channel's cursor stays before it, so
    the manager reads it and passes it in on the next run."""
    changed = []
    for channel, msgs in data.items():
        name = CHANNELS.get(channel, channel)
        rows = sorted((normalise(m) for m in msgs or []), key=lambda r: r["at"] or "")
        first_unread = None
        for r in rows:
            if not r["at"] or r["id"] in st["seen"]:
                continue
            if r["unread"]:
                unread_out.append((channel, r["id"]))
                first_unread = first_unread or r["at"]
                continue
            if first_unread:
                continue  # in time order only: this one waits until the unread card before it is read
            st["seen"] = (st["seen"] + [r["id"]])[-2000:]
            st["cursors"][channel] = max(st["cursors"].get(channel) or "", r["at"])
            if not r["bot"]:
                continue  # people's posts are ignored
            if now and suppressed(r["text"], now):
                continue  # you said leave it (suppress.json)
            kind = classify(r["text"])
            if not kind:
                continue
            mon, issue = monitor_of(r["text"], name or channel), issue_of(r["text"])
            inc, key = open_for(st, channel, mon), f"{channel}|{mon}"
            up_key = f"{key}|{issue}" if issue else key  # a New Relic recovery pairs with its own issue only
            up_at = st["last_up"].get(up_key) or ""
            if kind == "up":
                st["last_up"][up_key] = max(up_at, r["at"])
                held = (inc or {}).get("issues") or []  # New Relic issues still open on it
                if issue in held:
                    held.remove(issue)
                elif held:
                    continue  # another issue's recovery, e.g. a different pod of the same workload
                if inc and not held:
                    clear(inc, r["at"])
                    changed.append(inc)
                continue
            if inc:
                inc["last_at"], inc["repeats"] = r["at"], inc.get("repeats", 0) + 1
                if issue and issue not in inc.get("issues", []) and up_at < r["at"]:  # not if it closed already
                    inc["issues"] = inc.get("issues", []) + [issue]
                continue
            iid = new_id(channel, mon, r["at"])
            st["incidents"][iid] = inc = {
                "id": iid, "channel": channel, "channel_name": name, "source": r["sender"], "monitor": mon,
                "kind": kind, "opened_at": r["at"], "at": r["at"], "last_at": r["at"], "repeats": 0,
                "text": r["text"][:600], "status": "open", "verdict": None, "reason": None, "next_step": None,
                "recheck_at": None, "cleared_at": None, "agent_at": None, "tries": 0,
                "issues": [issue] if issue else []}
            if kind == "down" and up_at >= r["at"]:
                clear(inc, up_at)  # its recovery was read first (a card read late)
            changed.append(inc)
    return changed


def timers(st, now):
    """The 10-minute wait, due rechecks and overdue agents. Returns the actions."""
    acts = []
    for inc in st["incidents"].values():
        age = (now - parse(inc["opened_at"])).total_seconds() / 60
        if inc["status"] == "open" and (inc["kind"] == "notice" or age > HEAL_MIN):
            inc["status"], inc["agent_at"], inc["tries"] = "triaging", iso(now), 1
            acts.append(("agent", inc))
        elif inc["status"] == "triaging" and inc["agent_at"] and \
                (now - parse(inc["agent_at"])).total_seconds() / 60 > AGENT_OVERDUE_MIN:
            if inc.get("tries", 1) >= AGENT_TRIES:
                inc["status"] = "needs-you"
                inc["reason"] = f"Triage gave no answer after {inc.get('tries', 1)} tries."
                acts.append(("needs-you", inc))
            else:  # no verdict came back: start it once more
                inc["agent_at"], inc["tries"] = iso(now), inc.get("tries", 1) + 1
                acts.append(("agent", inc))
        elif inc["status"] == "will-self-heal" and inc["recheck_at"] and now >= parse(inc["recheck_at"]):
            inc["status"] = "needs-you"
            inc["reason"] = f"Still open at the recheck ({inc['recheck_at']}). " + (inc["reason"] or "")
            acts.append(("needs-you", inc))
    return acts


def prompt(inc):
    return f"""Triage one monitoring alert for the user: will it fix itself, or do they need to act?

Alert: {inc['monitor']}
Channel: {inc['channel_name']} (Teams, from {inc['source'] or 'a bot'})
First seen: {inc['opened_at']} (still open, {inc.get('repeats', 0)} repeats since)
Text: {inc['text']}

Read monitoring data only: this monitor's earlier alerts in the channel (the manager can
fetch them), the monitoring tool behind the alert and its status pages, GitLab
(recent MRs and pipelines near the alert time) and the team's runbooks. Do not sign in
to any server, run commands on hosts, restart anything or probe prod beyond what the
monitors already do. The user's hard rule: nothing that touches a shared system without a
card they answered, read-only service-account sign-ins and live prod checks included.

Answer with exactly one of these, as JSON on the last line:
{{"verdict": "self-heal", "reason": "<why, one or two sentences>", "recheck_minutes": <n>}}
{{"verdict": "needs-you", "reason": "<why>", "next_step": "<what the user should do first>"}}
{{"verdict": "unknown", "reason": "<what you could not tell>", "next_step": "<what to look at>"}}
Unknown counts as needs-you. Plain words, no guesses dressed as facts."""


def write_doc(st, now):
    """Today (local time) and anything still open, newest first."""
    today = now.astimezone(LOCAL_TZ).strftime("%Y-%m-%d")
    rows = [i for i in st["incidents"].values()
            if parse(i["opened_at"]).astimezone(LOCAL_TZ).strftime("%Y-%m-%d") == today
            or i["status"] in ("open", "triaging", "will-self-heal", "needs-you")]
    rows.sort(key=lambda i: i["opened_at"], reverse=True)
    keep = ("id", "channel", "channel_name", "at", "source", "monitor", "text", "status", "verdict", "reason",
            "next_step", "recheck_at", "cleared_at", "repeats")
    doc = {"at": iso(now), "date": today,
           "counts": {s: sum(1 for i in rows if i["status"] == s)
                      for s in ("needs-you", "triaging", "will-self-heal", "open", "self-healed", "resolved")},
           "incidents": [{k: i.get(k) for k in keep} for i in rows[:DOC_CAP]]}
    size = lambda: len(json.dumps(doc))
    if size() > DOC_BYTES:  # a day of flapping monitors: cleared rows lose their text, then go, oldest first
        for i in doc["incidents"]:
            if i["status"] in ("self-healed", "resolved"):
                i["text"] = None
    while size() > DOC_BYTES and len(doc["incidents"]) > 1:
        cleared = [n for n, i in enumerate(doc["incidents"]) if i["status"] in ("self-healed", "resolved")]
        doc["incidents"].pop(cleared[-1] if cleared else -1)
    doc_id = now.strftime("%Y%m%dT%H%M%SZ")
    fp = os.path.join(STATE_DIR, "doc.json")
    os.makedirs(STATE_DIR, exist_ok=True)
    with open(fp, "w") as f:
        json.dump(doc, f, indent=1)
    return doc_id, fp


def report(st, now, changed, acts, unread=()):
    for channel, mid in unread:
        print(f"read {channel} {mid}")  # read_resource this card, then ingest it
    os.makedirs(os.path.join(STATE_DIR, "prompts"), exist_ok=True)
    for kind, inc in acts:
        if kind == "agent":
            pf = os.path.join(STATE_DIR, "prompts", inc["id"] + ".txt")
            with open(pf, "w") as f:
                f.write(prompt(inc))
            print(f"agent {inc['id']} {pf}")
        else:
            print(f"needs-you {inc['id']} {inc['monitor']}: {inc['reason']}")
    for inc in {i["id"]: i for i in changed}.values():  # one line per incident
        if inc["status"] == "self-healed":
            print(f"self-healed {inc['id']} {inc['monitor']}")
        elif inc["status"] == "resolved" and inc.get("prev_status") == "needs-you":  # the user heard about it, so say it cleared
            print(f"resolved {inc['id']} {inc['monitor']} (was {inc['prev_status']})")
    if changed or acts:
        doc_id, fp = write_doc(st, now)
        print(f"board doc_id {doc_id} file_path {fp}")
    elif not unread:
        print("nothing new")


def cmd_verdict(st, args, now):
    iid = args[0]
    inc = st["incidents"].get(iid)
    if not inc:
        sys.exit(f"no incident {iid}")
    opt = lambda n: args[args.index(n) + 1] if n in args and args.index(n) + 1 < len(args) else None
    v = opt("--verdict")
    if v not in ("self-heal", "needs-you", "unknown"):
        sys.exit("--verdict is self-heal, needs-you or unknown")
    r = opt("--recheck") or str(DEFAULT_RECHECK_MIN)
    recheck = now + datetime.timedelta(minutes=float(r)) if re.fullmatch(r"\d+(\.\d+)?", r) else parse(r)
    if not recheck:
        sys.exit("--recheck is minutes or an ISO time")
    inc["verdict"], inc["reason"], inc["next_step"] = v, opt("--reason"), opt("--next")
    acts = []
    if inc["status"] in ("self-healed", "resolved"):
        pass  # it cleared while the agent worked: keep that
    elif v == "self-heal" and inc["kind"] == "notice":
        inc["prev_status"], inc["status"], inc["cleared_at"] = inc["status"], "resolved", iso(now)  # no recovery message comes
    elif v == "self-heal":
        inc["recheck_at"] = iso(recheck)
        inc["status"] = "will-self-heal"
    else:
        inc["status"] = "needs-you"
        acts.append(("needs-you", inc))
    return [inc], acts


SEARCH = os.path.join(STATE_DIR, "crit-search.json")
SUPPRESS = os.path.join(STATE_DIR, "suppress.json")
SEARCH_LAG_MIN = 45     # the index runs behind the channels, so each sweep reaches back (19 Oct 2026)
SEARCH_WINDOW_MIN = 60  # one search per hour: a wide window dropped cards (20 Oct 2026)
SEARCH_MAX_WINDOWS = 6  # a longer gap (the Mac slept) goes to the manager


def suppressed(text, now):
    try:
        with open(SUPPRESS) as f:
            rules = json.load(f)
    except (OSError, ValueError):
        return None
    low = (text or "").lower()
    for r in rules if isinstance(rules, list) else []:
        if r.get("match") and r["match"].lower() in low and (not r.get("until") or parse(r["until"]) > now):
            return r
    return None


def search_state():
    try:
        with open(SEARCH) as f:
            ss = json.load(f)
    except (OSError, ValueError):
        ss = {}
    ss.setdefault("known", {})
    ss.setdefault("pending", [])
    return ss


def save_search(ss):
    tmp = SEARCH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(ss, f, indent=1)
    os.replace(tmp, SEARCH)


def cmd_search_reads(now):
    if not CHANNELS:  # alerts off
        print(json.dumps({"to": iso(now), "searches": [], "gap": None}))
        return
    ss = search_state()
    last = parse(ss.get("checked_to")) or now - datetime.timedelta(hours=1)
    start, step = last - datetime.timedelta(minutes=SEARCH_LAG_MIN), datetime.timedelta(minutes=SEARCH_WINDOW_MIN)
    gap = None
    if now - start > step * SEARCH_MAX_WINDOWS:
        gap = [iso(start), iso(now - step * SEARCH_MAX_WINDOWS)]
        start = now - step * SEARCH_MAX_WINDOWS
    searches, t = [], start
    while t < now:
        s = {"query": "*", "sender": "Workflows", "afterDateTime": iso(t), "limit": 25}
        if t + step < now:
            s["beforeDateTime"] = iso(t + step)
        searches.append(s)
        t += step
    print(json.dumps({"to": iso(now), "searches": searches, "gap": gap}))


def cmd_search_ingest(args, now):
    files = [a for i, a in enumerate(args) if not a.startswith("--") and (i == 0 or args[i - 1] not in ("--to", "--now"))]
    to = args[args.index("--to") + 1] if "--to" in args[:-1] else None
    ss, total, seen = search_state(), 0, set(load()["seen"])
    pending = {(c, m) for c, m in ss["pending"]}
    newest = dict(ss["known"])
    for i, path in enumerate(files):
        with open(path) as f:
            got = json.load(f)
        for hit in got.get("hits") or []:
            total += 1
            cid, mid = hit.get("chatId"), str(hit.get("id") or "")
            if cid not in CHANNELS or not mid.isdigit() or mid in seen:
                continue
            newest[cid] = str(max(int(mid), int(newest.get(cid) or 0)))
            # A summary can come back with no title yet (index lag): read it before trusting it.
            if not suppressed(hit.get("summary"), now):
                pending.add((cid, mid))
        if got.get("more") is not None and int(got["more"]) <= 100:
            print(f"more {i} {got['more']}")
    ss["known"], ss["pending"] = newest, sorted(map(list, pending), key=lambda p: int(p[1]))
    if to:
        ss["checked_to"] = to
    save_search(ss)
    for cid, mid in ss["pending"]:
        print(f"read {cid} {mid}")
    if not total:
        print("health")


def cmd_search_health(args, now):
    with open(args[0]) as f:
        got = json.load(f)
    local = now.astimezone(LOCAL_TZ)
    if not got.get("hits") and local.weekday() < 5 and 7 <= local.hour < 19:
        print("unhealthy Teams search found no message at all in the last hour")


def prune(st, now):
    cut = now - datetime.timedelta(days=KEEP_DAYS)
    st["incidents"] = {k: i for k, i in st["incidents"].items()
                       if i["status"] not in ("self-healed", "resolved") or parse(i["opened_at"]) > cut}
    st["last_up"] = {k: at for k, at in st["last_up"].items() if parse(at) > cut}
    per_issue = sorted((at, k) for k, at in st["last_up"].items() if re.search(r"\|[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$", k))
    for at, k in per_issue[:-2000]:  # one per New Relic issue: a flood adds hundreds, so keep the newest
        del st["last_up"][k]


def main(argv):
    """One run at a time: the manager, the sweep's script process and the poster's reads
    all load, change and save the same state files."""
    os.makedirs(STATE_DIR, exist_ok=True)
    with open(os.path.join(STATE_DIR, "alerts.lock"), "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        run_command(argv)


def run_command(argv):
    if not argv or argv[0] not in ("ingest", "tick", "verdict", "clear", "doc", "channels",
                                   "search-reads", "search-ingest", "search-health"):
        sys.exit(__doc__)
    cmd, args = argv[0], argv[1:]
    if cmd.startswith("search-"):
        now = now_from(args)
        if cmd == "search-reads":
            cmd_search_reads(now)
        elif cmd == "search-ingest":
            cmd_search_ingest(args, now)
        else:
            cmd_search_health(args, now)
        return
    if cmd == "channels":
        if not CHANNELS:
            print("alerts off: no channels. To turn it on, write {\"team\": ID, \"channels\": {ID: NAME}} to "
                  + (os.environ.get("MANAGER_ALERT_CHANNELS") or os.path.join(STATE_DIR, "channels.json")))
            return
        print(f"team {TEAM}")
        for cid, name in CHANNELS.items():
            print(f"channel {cid} {name}")
        return
    now, st = now_from(args), load()
    changed, acts, unread = [], [], []
    if cmd == "ingest":
        files = [a for i, a in enumerate(args) if not a.startswith("--") and (i == 0 or args[i - 1] != "--now")]
        data = read_input(files)
        changed = ingest(st, data, unread, now)
        # A card read and ingested no longer waits on the sweep.
        if os.path.exists(SEARCH):
            ss, done = search_state(), {m["id"] for msgs in data.values() for m in msgs}
            ss["pending"] = [p for p in ss["pending"] if p[1] not in done]
            save_search(ss)
    elif cmd == "verdict":
        changed, acts = cmd_verdict(st, args, now)
    elif cmd == "clear":
        inc = st["incidents"].get(args[0] if args else "")
        if not inc:
            sys.exit(f"no incident {args[0] if args else ''}")
        why = args[args.index("--reason") + 1] if "--reason" in args[:-1] else "Cleared by hand."
        inc["prev_status"], inc["status"], inc["cleared_at"], inc["reason"] = inc["status"], "resolved", iso(now), why
        changed = [inc]
    elif cmd == "doc":
        doc_id, fp = write_doc(st, now)
        print(f"board doc_id {doc_id} file_path {fp}")
        return
    if not unread:  # the cards come next; a timer now would start agents for downs they clear
        acts += timers(st, now)
    prune(st, now)
    save(st)
    report(st, now, changed, acts, unread)


if __name__ == "__main__":
    main(sys.argv[1:])
