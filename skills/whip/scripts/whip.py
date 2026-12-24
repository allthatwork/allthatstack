#!/usr/bin/env python3
"""whip: the deterministic half of the whip loop (see ../SKILL.md).

    whip.py candidates [--min-age MIN] [--subagent-min-age MIN] [--max-age HOURS]
        T3 threads that finished a turn and are now waiting on the user: started by the user or a
        schedule (not by another agent, which reads its own children), not archived, not settled,
        not snoozed, the latest run completed (or failed on a usage limit) between MIN minutes and
        HOURS hours ago, and no user message after it. Prints each with the user's last message, the
        agent's final message and its subagents that have stopped, as Markdown.
        Then the subagents that stopped and nobody has picked up: threads T3's delegate_task made,
        idle for at least --subagent-min-age minutes (default 15) with nothing written to them
        since, whose parent is idle too (no run going, not settled, snoozed or archived). A
        subagent whose turn has ended never wakes by itself, even when it said a background job
        would wake it, and a parent busy with the user can miss that it stopped. Prints each with
        its task, its final message and its parent's final message.
        Then, when "exposures" is set up in ~/.config/allthatstack/whip.json (see exposures.py): the
        messages in which any agent, working or not, seems to report that it printed a credential,
        and whether the list of open exposures changed since the user last saw it.
        Last, the same for every other machine named in "also" in ~/.config/allthatstack/whip.json
        (see Other machines below), each under its own heading. --local leaves those out.
        Ends with RESULT: ...
    whip.py record --thread ID --run ID --title TITLE --verdict nudge|leave|wait --class CLASS
                   --why TEXT [--retry-after ISO] [--target ID]
        Record what the loop decided for that run, so the next pass skips it (a wait comes back
        after --retry-after, for a usage limit that hasn't reset yet). For a subagent, --thread and
        --run are the subagent's and --target is the parent the nudge went to; the daily nudge cap
        counts against the target. Every verdict is logged to
        ~/.local/state/allthatstack/whip.log (one JSON line). The correction sweep reads the nudges
        from it each week and turns stops that repeat into checks.
    whip.py record-report --thread ID --upto TIME --title TITLE --verdict new|known|none --why TEXT
                          [--exposure ID]
        Record what the loop decided about a thread's reports of an exposed credential, up to the
        time the script printed, so the next pass skips those messages.
    whip.py gate
        The deterministic half that a timer runs (launchd: see install-gate). No model: when any
        thread is waiting (or there is a new report of an exposed credential) and no whip run is going, it calls the webhook of the enabled T3
        schedule titled "Whip" with a webhook trigger, which starts a whip run. It finds that
        webhook itself, locally: T3's server origin from ~/.t3/userdata/server-runtime.json, and
        the schedule's id and token from T3's database (never printed). "webhook_url" in
        ~/.config/allthatstack/whip.json overrides that. Prints one line and nothing else.
        It counts what waits on the other machines too. --count only prints that number for this
        machine and calls nothing; it's what the gate asks the others for.
    whip.py install-gate [--every SECONDS] | uninstall-gate
        Install (or remove) the macOS launchd job that runs the gate every 15 minutes, as
        ~/Library/LaunchAgents/com.allthatstack.whip-gate.plist, logging to
        ~/.local/state/allthatstack/whip-gate.log.

Other machines: one whip can cover several machines that run T3 Code, so they share one Whip thread.
On the machine that runs the gate, list the others in ~/.config/allthatstack/whip.json:

    {"also": [{"name": "laptop", "ssh": "<ssh host>", "environment": "<its T3 environment id>"}]}

They need this skill in the same place, ssh without a password, and a T3 link (t3_environment_links
shows the id). The script runs itself there over ssh, so each machine keeps its own state and log:
record a verdict about one of its threads with --on NAME. One that's asleep is left for a later run.
Don't install the gate on them.

It reads T3 Code's local state database read-only and never writes to it. Sending the nudge is
the agent's job (t3_thread_send), not this script's.
"""

import argparse
import datetime
import json
import os
import re
import shlex
import socket
import sqlite3
import subprocess
import sys
import urllib.parse
import urllib.request

import exposures

DB = "~/.t3/userdata/statev2.sqlite"
CONFIG = "~/.config/allthatstack/whip.json"
LABEL = "com.allthatstack.whip-gate"
# The final message of a run that stopped on a usage limit, e.g. "You've hit your 5-hour limit · resets 11:30pm".
LIMIT = re.compile(r"^You'?ve hit your .{0,40}\blimit\b", re.IGNORECASE)
ACTIVE = "('queued', 'preparing', 'starting', 'running', 'waiting')"
STATE = "~/.local/state/allthatstack/whip.json"
LOG = "~/.local/state/allthatstack/whip.log"
MAX_NUDGES_PER_DAY = 3
# Why an agent stopped. A nudge names the class it fits; "other" when none does.
CLASSES = ("asks-obvious-yes", "asks-what-it-knows", "didnt-check", "hands-work-back", "stopped-partway",
           "waits-on-done", "leaves-work-open", "hit-limit", "subagent-stalled", "exposed-credential", "other")
# A subagent's final message that says work is still going ("A background waiter reports when both
# finish"). Its turn has ended, so nothing will wake it: the script flags these for a closer look.
STILL_GOING = re.compile(r"\b(in the background|background (job|task|waiter|run)s?|waiter|meanwhile|still running|"
                         r"(is|are) (now )?running|when (it|they|both|that|this|the \w+) (finish|finishes|complete|completes|lands?)|"
                         r"reports? (back )?when|wakes? (me |it )?(up )?when|waiting (on|for))\b", re.IGNORECASE)

# A line that says a credential got out: a credential's name near a word for showing it. It only picks
# what the loop reads; the loop decides. "Tokens" alone are usually a model's, so they need a kind.
CREDENTIAL = (r"(?:\b(?:secrets?|credentials?|passwords?|passphrases?|api[- ]?keys?|private keys?|master keys?|sign-?ins?|log-?ins?"
              r"|(?:oauth|access|refresh|session|bearer|auth|api|login|messaging|bot|setup)[- ]tokens?|keys? to replace)\b"
              r"|\b[A-Z][A-Z0-9]*_(?:[A-Z0-9_]*_)?(?:KEY|TOKEN|SECRET|PASSWORD)S?\b"
              r"|\b(?:gemini|google|openai|anthropic|claude|github|gateway|[a-z]+ai) (?:api )?keys?\b)")
SHOWN = (r"\b(?:expos(?:ed?|es|ure)|leak(?:ed|s)?|print(?:ed|s)|echoed|dumped|caught|captured|showed up|shows up|appeared"
         r"|ended up in|landed in|visible in|in plain ?text|to rotate|rotate (?:it|them|the)|should be (?:rotated|replaced))\b")
REPORT = re.compile(r"%s.{0,160}%s|%s.{0,160}%s" % (CREDENTIAL, SHOWN, SHOWN, CREDENTIAL), re.IGNORECASE)
# "never printed", "nothing leaked", "without printing it": the opposite.
DENIED = re.compile(r"\b(?:never|not|n't|no|nothing|none|without|neither)\b.{0,60}?\b(?:print|leak|expos|echo|shown?\b|appear)", re.IGNORECASE)
REPORT_PAUSE = 60  # minutes before a thread whose reports were judged is looked at again

# The creationSource of a thread T3's delegate_task made. Native subagents ("provider") run inside
# their parent's turn and report in it, so the parent's own final message already covers them.
DELEGATED = "mcp"
LATEST = """with latest as (
          select thread_id, max(ordinal) as ordinal from orchestration_v2_projection_runs group by thread_id)"""


def now():
    return datetime.datetime.now(datetime.timezone.utc)


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def load_state():
    try:
        with open(os.path.expanduser(STATE), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"runs": {}, "nudges": {}}


def exposure_settings():
    """The exposures settings. A broken file switches the feature off here; exposures.py says why."""
    try:
        return exposures.settings()
    except exposures.Failed:
        return None


def other_machines():
    """The machines in "also", without this one (they can all share one settings file)."""
    try:
        with open(os.path.expanduser(CONFIG), encoding="utf-8") as f:
            also = json.load(f).get("also") or []
    except (OSError, ValueError):
        return []
    here = socket.gethostname().split(".")[0].lower()
    return [m for m in also if m["ssh"].split("@")[-1].split(".")[0].lower() != here]


def run_there(machine, *args):
    """Run this script on another machine. Returns (its output, None) or (None, why it failed)."""
    command = "/usr/bin/python3 ~/.agents/skills/whip/scripts/whip.py " + " ".join(shlex.quote(str(a)) for a in args)
    try:
        r = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", machine["ssh"], command],
                           stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           universal_newlines=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as e:
        return None, type(e).__name__
    if r.returncode == 255:  # ssh's own failure: asleep, off, or no way in
        return None, "can't be reached"
    if r.returncode:
        return None, "whip.py failed there: %s" % ((r.stderr or r.stdout).strip().splitlines() or ["no output"])[-1][:200]
    return r.stdout, None


def save_state(state):
    path = os.path.expanduser(STATE)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(state, f, indent=1, sort_keys=True)
    os.replace(path + ".tmp", path)


def connect():
    path = os.path.expanduser(DB)
    if not os.path.exists(path):
        print("No T3 state database at %s" % path)
        print("RESULT: failed (no database)")
        sys.exit(1)
    return sqlite3.connect("file:%s?mode=ro" % path, uri=True)


def settled_or_snoozed(p, t):
    settled = p.get("settledOverride") == "settled" and not (p.get("unsettledAt") or "") > (p.get("settledAt") or "")
    return settled or (p.get("snoozedUntil") or "") > iso(t)


def judged(state, run_id, t):
    """True when an earlier pass recorded this run (a wait counts only until its retry time)."""
    seen = state["runs"].get(run_id)
    return bool(seen) and not (seen.get("verdict") == "wait" and (seen.get("retry_after") or "") <= iso(t))


def busy_children(db, thread_id):
    return db.execute("""select count(*) from orchestration_v2_projection_threads c
        join orchestration_v2_projection_runs cr on cr.thread_id = c.thread_id
        where json_extract(c.payload_json, '$.lineage.parentThreadId') = ?
          and cr.status in %s""" % ACTIVE, (thread_id,)).fetchone()[0]


def messages(db, thread_id, limit=40):
    return [(role, at, json.loads(payload)) for role, at, payload in db.execute(
        """select role, created_at, payload_json from orchestration_v2_projection_messages
        where thread_id = ? and streaming = 0 order by created_at desc limit ?""", (thread_id, limit))]


def nudges_24h(state, thread_id, t):
    return len([x for x in state["nudges"].get(thread_id, []) if x > iso(t - datetime.timedelta(hours=24))])


def subagents_of(db, thread_id, since):
    """The thread's delegated subagents with no run going that stopped since `since`, newest first."""
    out = []
    for cid, title, status, completed_at in db.execute(LATEST + """
        select c.thread_id, c.title, r.status, r.completed_at from orchestration_v2_projection_threads c
        join latest l on l.thread_id = c.thread_id
        join orchestration_v2_projection_runs r on r.thread_id = l.thread_id and r.ordinal = l.ordinal
        where json_extract(c.payload_json, '$.lineage.parentThreadId') = ?
          and json_extract(c.payload_json, '$.creationSource') = ? and c.deleted_at is null
          and r.completed_at >= ? order by r.completed_at desc limit 8""", (thread_id, DELEGATED, since)).fetchall():
        last = next((m for m in messages(db, cid, 5) if m[0] == "assistant"), None)
        out.append({"thread": cid, "title": title, "status": status, "completed": completed_at,
                    "final": (last[2].get("text") or "") if last else ""})
    return out


def report_lines(text):
    """The sentences that seem to report an exposed credential, with anything that looks like one masked."""
    out = []
    for line in re.split(r"\n|(?<=[.!?])\s+(?=[A-Z*`-])", text):
        if REPORT.search(line) and not DENIED.search(line):
            out.append(" ".join(re.sub(r"(?<![\w/~.-])(?=[\w+/-]*\d)(?=[\w+/-]*[A-Za-z])[\w+/-]{20,}=*", "[masked]", line).split())[:600])
    return out


def reports(max_age_h, own_title):
    """The threads whose agent wrote, in the last max_age_h hours, that a credential got out, and no
    pass has judged those messages yet. Any thread counts, working, settled or a subagent's: the
    report often comes halfway through a run, and only its author ever says it."""
    cfg = exposure_settings()
    if cfg is None:
        return []
    db, t, state = connect(), now(), load_state()
    oldest, pause = iso(t - datetime.timedelta(hours=max_age_h)), iso(t - datetime.timedelta(minutes=REPORT_PAUSE))
    out = []
    for thread_id, title, payload in db.execute(
            """select thread_id, title, payload_json from orchestration_v2_projection_threads
            where updated_at >= ? and deleted_at is null""", (oldest,)).fetchall():
        judged_before = state.get("reports", {}).get(thread_id, {})
        if title == own_title or thread_id == cfg.get("thread") or (judged_before.get("at") or "") > pause:
            continue
        # One thread at a time, through the index on (thread_id, created_at): the database is big,
        # and T3 is using it.
        found, last = [], None
        for at, message in db.execute(
                """select created_at, payload_json from orchestration_v2_projection_messages
                where thread_id = ? and created_at > ? and role = 'assistant' and streaming = 0
                order by created_at""", (thread_id, max(oldest, judged_before.get("upto") or ""))):
            lines = report_lines(json.loads(message).get("text") or "")
            if lines:
                found.append((at, lines))
                last = at
        if found:
            out.append({"thread": thread_id, "title": title, "found": found, "upto": last,
                        "parent": (json.loads(payload).get("lineage") or {}).get("parentThreadId")})
    return out


def list_to_post():
    """True when the open exposures changed since the user last saw them and it's this machine's job
    to post them: its T3 has the thread they go to."""
    cfg = exposure_settings()
    if not cfg or not cfg.get("thread"):
        return False
    if not connect().execute("select 1 from orchestration_v2_projection_threads where thread_id = ?", (cfg["thread"],)).fetchone():
        return False
    return exposures.changed(exposures.opened(cfg))


def candidates(min_age, max_age_h, own_title, sub_min_age=15):
    """(threads waiting on the user, subagents that stopped while their parent is idle)."""
    db = connect()
    list_thread = (exposure_settings() or {}).get("thread")
    t = now()
    newest, oldest = iso(t - datetime.timedelta(minutes=min_age)), iso(t - datetime.timedelta(hours=max_age_h))
    rows = db.execute(LATEST + """
        select th.thread_id, th.title, th.payload_json, r.run_id, r.status, r.completed_at
        from latest l
        join orchestration_v2_projection_runs r on r.thread_id = l.thread_id and r.ordinal = l.ordinal
        join orchestration_v2_projection_threads th on th.thread_id = l.thread_id
        where th.archived_at is null and th.deleted_at is null
          and r.status in ('completed', 'failed') and r.completed_at between ? and ?
        order by r.completed_at desc""", (oldest, newest)).fetchall()
    state = load_state()
    out = []
    for thread_id, title, payload, run_id, status, completed_at in rows:
        p = json.loads(payload)
        if title == own_title or judged(state, run_id, t) or settled_or_snoozed(p, t):
            continue
        lineage = p.get("lineage") or {}
        relation = lineage.get("relationshipToParent")
        if (relation and relation != "fork") or lineage.get("sideChat") or lineage.get("workflowStep") \
                or isinstance(p.get("delegatedFrom"), dict):
            continue  # a subagent (judged below, through its parent), a side chat or a workflow step
        first = db.execute("select payload_json from orchestration_v2_projection_runs where thread_id = ? and ordinal = 1",
                           (thread_id,)).fetchone()
        first_msg = (json.loads(first[0]).get("userMessageId") or "") if first else ""
        started_by = "schedule" if first_msg.startswith("scheduled-task-message:") else (
            "user" if p.get("createdBy") == "user" else "agent")
        if started_by == "agent":
            continue  # launched by another agent's thread (a nightly card): that agent reads it
        if busy_children(db, thread_id):
            continue  # its own subagents are still running, and their results wake it
        msgs = messages(db, thread_id)
        if not msgs or msgs[0][0] != "assistant":
            continue  # the user (or an agent) already wrote after the agent's last message
        final = msgs[0][2].get("text") or ""
        limit = bool(LIMIT.match(final.strip()))
        if status == "failed" and not limit:
            continue  # a real failure needs a person, not a nudge
        asked = next((m[2] for m in msgs if m[0] == "user"), {})
        if thread_id == list_thread and asked.get("createdBy") != "user":
            continue  # it answered the whip with the list of exposures, and that waits on the user
        out.append({"thread": thread_id, "title": title, "run": run_id, "completed": completed_at,
                    "project": p.get("projectId"), "started_by": started_by, "nudges_24h": nudges_24h(state, thread_id, t),
                    "asked": asked.get("text") or "", "asked_by": asked.get("createdBy"), "final": final, "limit": limit,
                    "subagents": subagents_of(db, thread_id, oldest)})
    return out, stalled_subagents(db, state, t, oldest, iso(t - datetime.timedelta(minutes=sub_min_age)),
                                  iso(t - datetime.timedelta(minutes=min_age)), own_title)


def stalled_subagents(db, state, t, oldest, newest, parent_idle_since, own_title):
    """Delegated subagents whose turn ended between oldest and newest, with nothing written to them
    since and no run of their own going, whose parent is idle (its last turn ended before
    parent_idle_since) and not settled, snoozed or archived. Their runs aren't judged yet."""
    rows = db.execute(LATEST + """
        select c.thread_id, c.title, c.payload_json, r.run_id, r.status, r.completed_at
        from latest l
        join orchestration_v2_projection_runs r on r.thread_id = l.thread_id and r.ordinal = l.ordinal
        join orchestration_v2_projection_threads c on c.thread_id = l.thread_id
        where c.archived_at is null and c.deleted_at is null
          and json_extract(c.payload_json, '$.creationSource') = ?
          and json_extract(c.payload_json, '$.lineage.parentThreadId') is not null
          and r.status in ('completed', 'failed') and r.completed_at between ? and ?
        order by r.completed_at desc""", (DELEGATED, oldest, newest)).fetchall()
    out = []
    for thread_id, title, payload, run_id, status, completed_at in rows:
        if judged(state, run_id, t) or busy_children(db, thread_id):
            continue
        parent_id = json.loads(payload)["lineage"]["parentThreadId"]
        parent = db.execute("""select th.title, th.payload_json, r.status, r.completed_at
            from orchestration_v2_projection_threads th
            join orchestration_v2_projection_runs r on r.thread_id = th.thread_id
            where th.thread_id = ? and th.archived_at is null and th.deleted_at is null
            order by r.ordinal desc limit 1""", (parent_id,)).fetchone()
        if not parent:
            continue  # archived, deleted, or never ran
        parent_title, parent_payload, parent_status, parent_done = parent
        if parent_title == own_title or settled_or_snoozed(json.loads(parent_payload), t):
            continue
        if parent_status not in ("completed", "failed") or (parent_done or "") > parent_idle_since:
            continue  # the parent is working (or just stopped): it may be dealing with this right now
        msgs = messages(db, thread_id)
        if not msgs or msgs[0][0] != "assistant":
            continue  # the parent (or someone) already wrote to it after it stopped
        parent_msgs = messages(db, parent_id)
        if not parent_msgs or parent_msgs[0][0] != "assistant":
            continue  # someone wrote to the parent and it hasn't answered yet
        final = msgs[0][2].get("text") or ""
        asked = next((m[2] for m in msgs if m[0] == "user"), {})
        out.append({"thread": thread_id, "title": title, "run": run_id, "completed": completed_at, "status": status,
                    "limit": bool(LIMIT.match(final.strip())), "still_going": bool(STILL_GOING.search(final)),
                    "asked": asked.get("text") or "", "final": final,
                    "parent": parent_id, "parent_title": parent_title, "parent_done": parent_done,
                    "parent_final": parent_msgs[0][2].get("text") or "",
                    "nudges_24h": nudges_24h(state, parent_id, t)})
    return out


def plural(n, word):
    return "%d %s%s" % (n, word, "" if n == 1 else "s")


def cap_note(n):
    return "%d%s" % (n, " (at the cap: leave it)" if n >= MAX_NUDGES_PER_DAY else "")


def cmd_candidates(args):
    found, subs = candidates(args.min_age, args.max_age, args.own_title, args.subagent_min_age)
    for c in found:
        print("## %s" % c["title"])
        print()
        print("- thread: `%s`" % c["thread"])
        print("- run: `%s`, finished %s, thread started by %s" % (c["run"], c["completed"], c["started_by"]))
        if c["limit"]:
            print("- **stopped on a usage limit** (see the final message for when it resets)")
        print("- whip nudges in the last 24 hours: %s" % cap_note(c["nudges_24h"]))
        print()
        print("Last message to the agent (%s):" % (c["asked_by"] or "unknown"))
        print()
        print("````text\n%s\n````" % c["asked"][-1500:].strip())
        print()
        print("The agent's final message:")
        print()
        print("````text\n%s\n````" % c["final"][-3000:].strip())
        print()
        if c["subagents"]:
            print("Its subagents that have stopped (none is running):")
            print()
            for sub in c["subagents"]:
                print("- %s: %s %s, `%s`: %s" % (sub["title"], sub["status"], sub["completed"], sub["thread"],
                                                 " ".join(sub["final"].split())[:300]))
            print()
    if subs:
        print("# Subagents that stopped while their parent is idle")
        print()
        for c in subs:
            print("## %s" % c["title"])
            print()
            print("- subagent thread: `%s`" % c["thread"])
            print("- run: `%s`, %s %s%s" % (c["run"], c["status"], c["completed"],
                                             ", **stopped on a usage limit**" if c["limit"] else ""))
            print("- parent: %s, `%s`, last turn ended %s (%s the subagent stopped)" % (
                c["parent_title"], c["parent"], c["parent_done"],
                "after" if (c["parent_done"] or "") > c["completed"] else "before"))
            if c["still_going"]:
                print("- **its final message says work is still going**, but its turn has ended and nothing will wake it")
            print("- whip nudges to the parent in the last 24 hours: %s" % cap_note(c["nudges_24h"]))
            print()
            print("Last message to the subagent:")
            print()
            print("````text\n%s\n````" % c["asked"][-1500:].strip())
            print()
            print("The subagent's final message:")
            print()
            print("````text\n%s\n````" % c["final"][-2000:].strip())
            print()
            print("The parent's final message:")
            print()
            print("````text\n%s\n````" % c["parent_final"][-1500:].strip())
            print()
    told = reports(args.max_age, args.own_title)
    if told:
        print("# Reports of exposed credentials")
        print()
        for c in told:
            print("## %s" % c["title"])
            print()
            print("- thread: `%s`" % c["thread"])
            if c["parent"]:
                print("- parent: `%s`" % c["parent"])
            print("- judge up to: `%s`" % c["upto"])
            for at, lines in c["found"][-8:]:
                for line in lines[:4]:
                    print("- %s: %s" % (at[:16], line))
            print()
    try:
        post = list_to_post()
    except exposures.Failed as e:
        post = False
        print("The list of exposures can't be read: %s" % e)
        print()
    if post:
        print("# The list of open exposures changed: post it")
        print()
    parts = [plural(len(x), word) for x, word in ((found, "thread"), (subs, "subagent"), (told, "report")) if x]
    results = []
    if parts:
        results.append("%s to judge%s" % (" and ".join(parts), ", and the list of exposures to post" if post else ""))
    elif post:
        results.append("the list of exposures to post")
    for m in [] if args.local else other_machines():
        out, failed = run_there(m, "candidates", "--local", "--min-age", args.min_age, "--max-age", args.max_age,
                                "--subagent-min-age", args.subagent_min_age, "--own-title", args.own_title)
        body, _, result = (out or "").rpartition("RESULT: ")
        if not failed and not result:
            failed = "whip.py printed no result there"
        if failed:
            print("%s: %s. Its threads wait for a later run." % (m["name"], failed))
            print()
        elif result.strip() != "nothing waiting":
            print("# On %s" % m["name"])
            print()
            print("Everything below is on %s: pass `environmentId: %s` to the T3 tools, and `--on %s` when you record." % (
                m["name"], m["environment"], shlex.quote(m["name"])))
            print()
            print(body.strip())
            print()
            results.append("on %s: %s" % (m["name"], result.strip()))
    print("RESULT: %s" % ("; ".join(results) or "nothing waiting"))


def cmd_record(args):
    state = load_state()
    stamp = iso(now())
    state["runs"][args.run] = {"verdict": args.verdict, "at": stamp}
    if args.retry_after:
        state["runs"][args.run]["retry_after"] = args.retry_after
    if args.verdict == "nudge":
        state["nudges"].setdefault(args.target or args.thread, []).append(stamp)
    # Keep the state small: forget runs and nudges older than a week.
    week = iso(now() - datetime.timedelta(days=7))
    state["runs"] = {k: v for k, v in state["runs"].items() if v["at"] > week}
    state["nudges"] = {k: [x for x in v if x > week] for k, v in state["nudges"].items() if any(x > week for x in v)}
    save_state(state)
    path = os.path.expanduser(LOG)
    with open(path, "a", encoding="utf-8") as f:
        entry = {"at": stamp, "thread": args.thread, "title": args.title, "run": args.run,
                 "verdict": args.verdict, "class": args.cls, "why": args.why}
        if args.target and args.target != args.thread:
            entry["target"] = args.target
        f.write(json.dumps(entry) + "\n")
    print("RESULT: recorded %s" % args.verdict)


def cmd_record_report(args):
    state, stamp = load_state(), iso(now())
    state.setdefault("reports", {})[args.thread] = {"upto": args.upto, "at": stamp}
    week = iso(now() - datetime.timedelta(days=7))
    state["reports"] = {k: v for k, v in state["reports"].items() if v["at"] > week}
    save_state(state)
    with open(os.path.expanduser(LOG), "a", encoding="utf-8") as f:
        f.write(json.dumps({"at": stamp, "thread": args.thread, "title": args.title, "report": args.verdict,
                            "exposure": args.exposure, "why": args.why}) + "\n")
    print("RESULT: recorded %s" % args.verdict)


def record_there(args):
    """Record a verdict on the machine that has the thread, where its state and log are."""
    machine = next((m for m in other_machines() if m["name"].lower() == args.on.lower()), None)
    if machine is None:
        print('RESULT: failed (no machine named %r under "also" in %s)' % (args.on, CONFIG))
        return 1
    words = [args.command]
    for key, value in vars(args).items():
        if key not in ("command", "on") and value is not None:
            words.append("--%s=%s" % ({"cls": "class"}.get(key, key.replace("_", "-")), value))
    out, failed = run_there(machine, *words)
    print("RESULT: failed (%s: %s)" % (machine["name"], failed) if failed else out.strip() + " on " + machine["name"])
    return 1 if failed else 0


def whip_running(own_title):
    db = connect()
    return db.execute("""select count(*) from orchestration_v2_projection_threads th
        join orchestration_v2_projection_runs r on r.thread_id = th.thread_id
        where th.title = ? and r.status in %s""" % ACTIVE, (own_title,)).fetchone()[0] > 0


def local_webhook(own_title):
    """The local URL of the enabled webhook schedule titled own_title, or None."""
    with open(os.path.expanduser("~/.t3/userdata/server-runtime.json"), encoding="utf-8") as f:
        origin = json.load(f)["origin"].rstrip("/")
    db = connect()
    for task_id, schedule, token in db.execute(
            "select task_id, schedule_json, webhook_token from scheduled_tasks where title = ? and enabled = 1 "
            "and webhook_token is not null order by updated_at desc", (own_title,)):
        if json.loads(schedule).get("type") == "webhook":
            return "%s/api/hooks/%s/%s" % (origin, urllib.parse.quote(task_id, safe=""), token)
    return None


def cmd_gate(args):
    stamp = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
    found, subs = candidates(args.min_age, args.max_age, args.own_title, args.subagent_min_age)
    found = found + subs + reports(args.max_age, args.own_title)
    try:
        found += ["the list"] if list_to_post() else []
    except exposures.Failed as e:
        if not args.count:
            print("%s the list of exposures: %s" % (stamp, e))
    if args.count:
        print(len(found))
        return 0
    for m in other_machines():
        out, failed = run_there(m, "gate", "--count", "--min-age", args.min_age, "--max-age", args.max_age,
                                "--subagent-min-age", args.subagent_min_age, "--own-title", args.own_title)
        if failed or not out.strip().isdigit():
            print("%s %s: %s" % (stamp, m["name"], failed or "whip.py printed no count there"))
        else:
            found += [m["name"]] * int(out)
    if not found:
        print("%s nothing waiting" % stamp)
        return 0
    if whip_running(args.own_title):
        print("%s %d waiting, a whip run is already going" % (stamp, len(found)))
        return 0
    try:
        url = None
        if os.path.exists(os.path.expanduser(args.config)):
            with open(os.path.expanduser(args.config), encoding="utf-8") as f:
                url = json.load(f).get("webhook_url")
        url = url or local_webhook(args.own_title)
        if not url:
            print("%s %d waiting, but there is no enabled webhook schedule titled %r" % (stamp, len(found), args.own_title))
            return 1
        body = json.dumps({"source": "whip-gate", "waiting": len(found)}).encode()
        req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=30) as r:
            code = r.status
    except Exception as e:  # missing config, network: say so and try again next time
        print("%s %d waiting, can't call the webhook: %s" % (stamp, len(found), type(e).__name__))
        return 1
    print("%s %d waiting, started a whip run (HTTP %d)" % (stamp, len(found), code))
    return 0


def plist(every):
    script = os.path.realpath(__file__) if not os.path.exists(os.path.expanduser("~/.agents/skills/whip/scripts/whip.py")) \
        else os.path.expanduser("~/.agents/skills/whip/scripts/whip.py")
    log = os.path.expanduser("~/.local/state/allthatstack/whip-gate.log")
    return """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>%s</string>
  <key>ProgramArguments</key>
  <array><string>/usr/bin/python3</string><string>%s</string><string>gate</string></array>
  <key>StartInterval</key><integer>%d</integer>
  <key>RunAtLoad</key><true/>
  <key>StandardOutPath</key><string>%s</string>
  <key>StandardErrorPath</key><string>%s</string>
</dict>
</plist>
""" % (LABEL, script, every, log, log)


def cmd_install(args):
    target = os.path.expanduser("~/Library/LaunchAgents/%s.plist" % LABEL)
    os.makedirs(os.path.dirname(target), exist_ok=True)
    os.makedirs(os.path.expanduser("~/.local/state/allthatstack"), exist_ok=True)
    domain = "gui/%d" % os.getuid()
    subprocess.run(["launchctl", "bootout", "%s/%s" % (domain, LABEL)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if args.command == "uninstall-gate":
        if os.path.exists(target):
            os.remove(target)
        print("RESULT: removed %s" % LABEL)
        return 0
    with open(target, "w", encoding="utf-8") as f:
        f.write(plist(args.every))
    done = subprocess.run(["launchctl", "bootstrap", domain, target], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          universal_newlines=True)
    if done.returncode:
        print("launchctl bootstrap failed: %s" % done.stdout.strip())
        print("RESULT: failed (launchctl)")
        return 1
    print("RESULT: installed %s, every %d seconds" % (LABEL, args.every))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="Find T3 threads that stopped and wait on the user.")
    sub = ap.add_subparsers(dest="command", required=True)
    for name in ("candidates", "gate"):
        c = sub.add_parser(name)
        c.add_argument("--min-age", type=int, default=3, help="minutes since the turn ended (default 3)")
        c.add_argument("--subagent-min-age", type=int, default=15,
                       help="minutes a delegated subagent has been idle before it's judged (default 15)")
        c.add_argument("--max-age", type=int, default=24, help="hours to look back (default 24)")
        c.add_argument("--own-title", default="Whip", help="the loop's own thread title, never judged")
        if name == "gate":
            c.add_argument("--config", default=CONFIG, help="holds webhook_url (default %s)" % CONFIG)
            c.add_argument("--count", action="store_true", help="only print how many wait on this machine")
        else:
            c.add_argument("--local", action="store_true", help="leave out the other machines")
    i = sub.add_parser("install-gate")
    i.add_argument("--every", type=int, default=900, help="seconds between runs (default 900)")
    sub.add_parser("uninstall-gate")
    r = sub.add_parser("record")
    r.add_argument("--thread", required=True)
    r.add_argument("--run", required=True)
    r.add_argument("--title", default="")
    r.add_argument("--verdict", choices=("nudge", "leave", "wait"), required=True)
    r.add_argument("--class", dest="cls", choices=CLASSES + ("none",), default="none",
                   help="why the agent stopped (for a nudge); none for a leave")
    r.add_argument("--why", required=True)
    r.add_argument("--retry-after", help="for wait: an ISO time (UTC) after which the run is judged again")
    r.add_argument("--target", help="the thread the nudge went to, when it isn't --thread (a subagent's parent)")
    p = sub.add_parser("record-report")
    p.add_argument("--thread", required=True)
    p.add_argument("--upto", required=True, help='the "judge up to" time the script printed')
    p.add_argument("--title", default="")
    p.add_argument("--verdict", choices=("new", "known", "none"), required=True)
    p.add_argument("--exposure", help="the id of the exposure it's about")
    p.add_argument("--why", required=True)
    for c in (r, p):
        c.add_argument("--on", metavar="NAME", help='the machine in "also" that has the thread')
    args = ap.parse_args(argv)
    if getattr(args, "on", None):
        return record_there(args)
    if args.command == "record-report":
        return cmd_record_report(args)
    if args.command == "candidates":
        return cmd_candidates(args)
    if args.command == "gate":
        return cmd_gate(args)
    if args.command in ("install-gate", "uninstall-gate"):
        args.every = getattr(args, "every", 900)
        return cmd_install(args)
    return cmd_record(args)


if __name__ == "__main__":
    sys.exit(main())
