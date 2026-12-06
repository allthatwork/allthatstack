#!/usr/bin/env python3
"""whip: the deterministic half of the whip loop (see ../SKILL.md).

    whip.py candidates [--min-age MIN] [--max-age HOURS]
        T3 threads that finished a turn and are now waiting on the user: started by the user or a
        schedule (not by another agent, which reads its own children), not archived, not settled,
        not snoozed, the latest run completed (or failed on a usage limit) between MIN minutes and
        HOURS hours ago, and no user message after it. Prints each with the user's last message and
        the agent's final message, as Markdown, and ends with RESULT: ...
    whip.py record --thread ID --run ID --title TITLE --verdict nudge|leave|wait --class CLASS
                   --why TEXT [--retry-after ISO]
        Record what the loop decided for that run, so the next pass skips it (a wait comes back
        after --retry-after, for a usage limit that hasn't reset yet). Every verdict is logged to
        ~/.local/state/allthatstack/whip.log (one JSON line). The correction sweep reads the nudges
        from it each week and turns stops that repeat into checks.
    whip.py gate
        The deterministic half that a timer runs (launchd: see install-gate). No model: when any
        thread is waiting and no whip run is going, it calls the webhook of the enabled T3
        schedule titled "Whip" with a webhook trigger, which starts a whip run. It finds that
        webhook itself, locally: T3's server origin from ~/.t3/userdata/server-runtime.json, and
        the schedule's id and token from T3's database (never printed). "webhook_url" in
        ~/.config/allthatstack/whip.json overrides that. Prints one line and nothing else.
    whip.py install-gate [--every SECONDS] | uninstall-gate
        Install (or remove) the macOS launchd job that runs the gate every 15 minutes, as
        ~/Library/LaunchAgents/com.allthatstack.whip-gate.plist, logging to
        ~/.local/state/allthatstack/whip-gate.log.

It reads T3 Code's local state database read-only and never writes to it. Sending the nudge is
the agent's job (t3_thread_send), not this script's.
"""

import argparse
import datetime
import json
import os
import re
import sqlite3
import subprocess
import sys
import urllib.parse
import urllib.request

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
           "waits-on-done", "leaves-work-open", "hit-limit", "other")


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


def candidates(min_age, max_age_h, own_title):
    db = connect()
    t = now()
    newest, oldest = iso(t - datetime.timedelta(minutes=min_age)), iso(t - datetime.timedelta(hours=max_age_h))
    rows = db.execute("""
        with latest as (
          select thread_id, max(ordinal) as ordinal from orchestration_v2_projection_runs group by thread_id)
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
        seen = state["runs"].get(run_id)
        if title == own_title or (seen and not (seen.get("verdict") == "wait" and (seen.get("retry_after") or "") <= iso(t))):
            continue
        settled = p.get("settledOverride") == "settled" and not (p.get("unsettledAt") or "") > (p.get("settledAt") or "")
        snoozed = (p.get("snoozedUntil") or "") > iso(t)
        lineage = p.get("lineage") or {}
        child = lineage.get("relationshipToParent") or lineage.get("sideChat") or lineage.get("workflowStep") or isinstance(p.get("delegatedFrom"), dict)
        if settled or snoozed or child:
            continue
        first = db.execute("select payload_json from orchestration_v2_projection_runs where thread_id = ? and ordinal = 1",
                           (thread_id,)).fetchone()
        first_msg = (json.loads(first[0]).get("userMessageId") or "") if first else ""
        started_by = "schedule" if first_msg.startswith("scheduled-task-message:") else (
            "user" if p.get("createdBy") == "user" else "agent")
        if started_by == "agent":
            continue  # launched by another agent's thread (a nightly card, a delegate): that agent reads it
        busy = db.execute("""select count(*) from orchestration_v2_projection_threads c
            join orchestration_v2_projection_runs cr on cr.thread_id = c.thread_id
            where json_extract(c.payload_json, '$.lineage.parentThreadId') = ?
              and cr.status in %s""" % ACTIVE, (thread_id,)).fetchone()[0]
        if busy:
            continue  # its own subagents are still running, and their results wake it
        msgs = db.execute("""select role, created_at, payload_json from orchestration_v2_projection_messages
            where thread_id = ? and streaming = 0 order by created_at desc limit 40""", (thread_id,)).fetchall()
        if not msgs or msgs[0][0] != "assistant":
            continue  # the user (or an agent) already wrote after the agent's last message
        final = json.loads(msgs[0][2]).get("text") or ""
        limit = bool(LIMIT.match(final.strip()))
        if status == "failed" and not limit:
            continue  # a real failure needs a person, not a nudge
        asked = next((json.loads(m[2]) for m in msgs if m[0] == "user"), {})
        today = [x for x in state["nudges"].get(thread_id, []) if x > iso(t - datetime.timedelta(hours=24))]
        out.append({"thread": thread_id, "title": title, "run": run_id, "completed": completed_at,
                    "project": p.get("projectId"), "started_by": started_by, "nudges_24h": len(today), "asked": asked.get("text") or "",
                    "asked_by": asked.get("createdBy"), "final": final, "limit": limit})
    return out


def cmd_candidates(args):
    found = candidates(args.min_age, args.max_age, args.own_title)
    for c in found:
        print("## %s" % c["title"])
        print()
        print("- thread: `%s`" % c["thread"])
        print("- run: `%s`, finished %s, thread started by %s" % (c["run"], c["completed"], c["started_by"]))
        if c["limit"]:
            print("- **stopped on a usage limit** (see the final message for when it resets)")
        print("- whip nudges in the last 24 hours: %d%s" % (c["nudges_24h"], " (at the cap: leave it)" if c["nudges_24h"] >= MAX_NUDGES_PER_DAY else ""))
        print()
        print("Last message to the agent (%s):" % (c["asked_by"] or "unknown"))
        print()
        print("```text\n%s\n```" % c["asked"][-1500:].strip())
        print()
        print("The agent's final message:")
        print()
        print("```text\n%s\n```" % c["final"][-3000:].strip())
        print()
    print("RESULT: %d threads to judge" % len(found) if found else "RESULT: nothing waiting")


def cmd_record(args):
    state = load_state()
    stamp = iso(now())
    state["runs"][args.run] = {"verdict": args.verdict, "at": stamp}
    if args.retry_after:
        state["runs"][args.run]["retry_after"] = args.retry_after
    if args.verdict == "nudge":
        state["nudges"].setdefault(args.thread, []).append(stamp)
    # Keep the state small: forget runs and nudges older than a week.
    week = iso(now() - datetime.timedelta(days=7))
    state["runs"] = {k: v for k, v in state["runs"].items() if v["at"] > week}
    state["nudges"] = {k: [x for x in v if x > week] for k, v in state["nudges"].items() if any(x > week for x in v)}
    save_state(state)
    path = os.path.expanduser(LOG)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps({"at": stamp, "thread": args.thread, "title": args.title, "run": args.run,
                            "verdict": args.verdict, "class": args.cls, "why": args.why}) + "\n")
    print("RESULT: recorded %s" % args.verdict)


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
    found = candidates(args.min_age, args.max_age, args.own_title)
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
        c.add_argument("--max-age", type=int, default=24, help="hours to look back (default 24)")
        c.add_argument("--own-title", default="Whip", help="the loop's own thread title, never judged")
        if name == "gate":
            c.add_argument("--config", default=CONFIG, help="holds webhook_url (default %s)" % CONFIG)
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
    args = ap.parse_args(argv)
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
