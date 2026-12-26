#!/usr/bin/env python3
"""exposures: the list of credentials that agents printed into a transcript or a log (see ../SKILL.md).

    exposures.py list [--all]
        The open exposures, the ones that need the user first. --all: the closed ones too.
        Ends with the columns to answer the user with, then RESULT: N open, and whether the list
        changed since it was last posted.
    exposures.py save --what TEXT --thread LINK --model NAME [--on DATE] [--how TEXT] [--where TEXT]
                      [--blanked TEXT] [--replaced TEXT] [--needs-user TEXT] [--machine NAME]
                      [--project NAME] [--agent NAME] [--entity NAME:TYPE ...] [--close]
        Add an exposure. With --id ID in place of --what, change one: what isn't given stays.
        LINK is the "link" t3_thread_read gives for the thread that printed it, so the user can open
        it. NAME is the model that printed it, such as "Opus 5.6". --needs-user "" clears that
        field. --close needs --replaced to say "yes, ..." or "not needed, ...".
    exposures.py posted
        Note that the list was posted to the user's thread as it is now.

Each exposure is one note in Hindsight (https://github.com/hindsightai/hindsight), tagged
"exposure", so every project and machine that shares the bank shares one list. It says what was
exposed and where, never the value: a save whose text looks like it holds one is refused.

Settings are "exposures" in ~/.config/allthatstack/whip.json:

    {"exposures": {"hindsight": {"credentials": "~/.hindsight/coding-agent.json", "bank": "..."},
                   "thread": "<the T3 thread the open list is posted to>"}}

The list is posted from the machine whose T3 has that thread. Without "exposures" the whip doesn't
look for reports of exposed credentials. The API key is read from the credentials file and never
printed. Needs Python 3.9 or later, nothing else.
"""

import argparse
import datetime
import hashlib
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request

CONFIG = "~/.config/allthatstack/whip.json"
STATE = "~/.local/state/allthatstack/exposures.json"
TAG = "exposure"
PAGE = 500
# (the option, the note's label), in the order they are written.
FIELDS = (("what", "Exposed credential"), ("on", "Exposed on"), ("how", "How"), ("where", "Where"), ("thread", "Thread"),
          ("model", "Model"), ("blanked", "Blanked"), ("replaced", "Replaced"), ("needs_user", "Needs the user"))
LABELS = {label: key for key, label in FIELDS}
HEADER = re.compile(r"^\[machine: (?P<machine>[^|\]]+?) \| agent: (?P<agent>[^|\]]+?) \| project: (?P<project>[^|\]]+?) \|")
TYPES = ("PERSON", "ORG", "HOST", "DEVICE", "SERVICE", "SOFTWARE", "MODEL", "PROJECT", "CONCEPT")

KNOWN_SHAPE = re.compile(r"\b(sk-[\w-]{12,}|gh[pousr]_\w{20,}|github_pat_\w{20,}|AIza[\w-]{20,}|AKIA[A-Z0-9]{12,}|xox[abprs]-[\w-]{10,}"
                         r"|eyJ[\w-]{10,}\.[\w-]{6,}|glpat-[\w-]{15,})|-----BEGIN [A-Z ]*PRIVATE KEY|://[^/\s:@]*:[^@\s]+@")
HARMLESS = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}|\bthread:\S+|\S*%3A\S+|(?<!\S)[~/]\S*|https?://\S+", re.IGNORECASE)
THREAD_LINK = re.compile(r"\[.+\]\(t3-thread://\S+\)|no T3 thread, .{4,}")
ANSWER = ("Answer the user with a table, these columns: What was exposed | When | Where (the thread's link, exactly as it is above) | "
          "Model (the one that printed it) | What you have to do. Call each thing what it is: a token, a key, a password.")
MODEL = re.compile(r"[A-Z][\w.-]*[ -].*\d.*|unknown, .{4,}")
MIXED = re.compile(r"[A-Za-z0-9_+/=-]{16,}")


class Failed(Exception):
    """A failure the agent must report as it is."""


def settings(config=CONFIG):
    """The "exposures" settings, or None when this feature isn't set up."""
    try:
        with open(os.path.expanduser(config), encoding="utf-8") as f:
            found = json.load(f).get("exposures")
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        raise Failed("can't read %s: %s" % (config, type(e).__name__))
    if found is not None and not ((found.get("hindsight") or {}).get("credentials") and found["hindsight"].get("bank")):
        raise Failed("%s: exposures needs hindsight.credentials and hindsight.bank" % config)
    return found


def api(cfg, endpoint, body=None):
    try:
        with open(os.path.expanduser(cfg["hindsight"]["credentials"]), encoding="utf-8") as f:
            cred = json.load(f)
        bank = urllib.parse.quote(cfg["hindsight"]["bank"], safe="")
        req = urllib.request.Request("%s/v1/default/banks/%s%s" % (cred["apiUrl"].rstrip("/"), bank, endpoint),
                                     data=None if body is None else json.dumps(body).encode("utf-8"),
                                     headers={"Authorization": "Bearer " + cred["apiToken"], "Content-Type": "application/json"},
                                     method="GET" if body is None else "POST")
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.load(r)
    except Exception as e:  # missing file, network, auth, server
        raise Failed("can't reach Hindsight: %s" % type(e).__name__)


def holds_secret(text):
    """True when the text seems to hold a credential itself, not only talk about one."""
    if KNOWN_SHAPE.search(text):
        return True
    for word in MIXED.findall(HARMLESS.sub(" ", text)):
        kinds = sum(bool(re.search(k, word)) for k in (r"[a-z]", r"[A-Z]", r"\d"))
        parts = [p for p in re.split(r"[-_/=+]", word) if p]
        if max(map(len, parts), default=0) >= 16 and kinds >= 2 and re.search(r"\d", word):
            return True
    return False


def parse(doc_id, text):
    out = {"id": doc_id, "open": True}
    head = HEADER.match(text)
    out.update(head.groupdict() if head else {"machine": "", "agent": "", "project": ""})
    for line in text.splitlines():
        label, _, value = line.partition(": ")
        if label.rstrip(":") in LABELS:
            out[LABELS[label.rstrip(":")]] = value.strip()
        elif label == "Exposure":
            out["open"] = value.strip().lower() != "closed"
    return out


def write(x):
    today = datetime.date.today().isoformat()
    lines = ["[machine: %s | agent: %s | project: %s | %s]" % (x["machine"], x["agent"], x["project"], today)]
    lines += ["%s: %s" % (label, " ".join(x[key].split())) for key, label in FIELDS if x.get(key)]
    return "\n".join(lines + ["Exposure: %s" % ("open" if x["open"] else "closed")])


def everything(cfg):
    """Every exposure in the bank, oldest first."""
    notes, offset = {}, 0
    while True:
        page = api(cfg, "/memories/list?tags=%s&tags_match=any&limit=%d&offset=%d" % (TAG, PAGE, offset))
        for item in page["items"]:
            if TAG in (item.get("tags") or []):
                notes.setdefault(item.get("document_id") or item["id"], []).append(item)
        if len(page["items"]) < PAGE:
            break
        offset += PAGE
    out = []
    for doc, items in notes.items():
        items.sort(key=lambda i: i.get("chunk_id") or "")
        out.append(parse(doc, "\n".join(i["text"] for i in items)))
    return sorted((x for x in out if x.get("what")), key=lambda x: (x.get("on") or "", x["id"]))


def opened(cfg):
    """The open exposures, the ones that need the user first."""
    return sorted((x for x in everything(cfg) if x["open"]), key=lambda x: not x.get("needs_user"))


def digest(items):
    kept = [{k: x.get(k) for k in ("id", "blanked", "replaced", "needs_user")} for x in items]
    return hashlib.sha256(json.dumps(kept, sort_keys=True).encode("utf-8")).hexdigest()[:16]


def last_posted():
    try:
        with open(os.path.expanduser(STATE), encoding="utf-8") as f:
            return json.load(f).get("posted")
    except (OSError, ValueError):
        return None


def changed(items):
    """True when the open list isn't the one last posted. An empty list that was never posted isn't news."""
    before = last_posted()
    return digest(items) != before and bool(items or before)


def slug(what, on):
    text = "exposed credential %s %s" % (what, on)
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:120].strip("-")


def show(x):
    print("## %s" % x["what"])
    print()
    print("- id: `%s`%s" % (x["id"], "" if x["open"] else " (closed)"))
    if x.get("needs_user"):
        print("- **needs the user:** %s" % x["needs_user"])
    for key, label in FIELDS[1:-1]:
        print("- %s: %s" % ({"where": "copies in"}.get(key, label.lower()), x.get(key) or "not recorded"))
    print("- project: %s, on %s" % (x["project"], x["machine"]))
    print()


def cmd_list(cfg, args):
    items = opened(cfg)
    for x in items:
        show(x)
    if args.all:
        for x in everything(cfg):
            if not x["open"]:
                show(x)
    if items:
        print(ANSWER)
    print("RESULT: %d open, %d need the user, %s" % (len(items), len([x for x in items if x.get("needs_user")]),
                                                    "changed since it was last posted" if changed(items) else "no change since it was last posted"))
    return 0


def cmd_save(cfg, args):
    given = {key: getattr(args, key) for key, _ in FIELDS if getattr(args, key) is not None}
    if (not args.id or "thread" in given) and not THREAD_LINK.fullmatch(given.get("thread") or ""):
        raise Failed("--thread is the link t3_thread_read gives for the thread that printed it, as it is: [title](t3-thread://...), "
                     "or \"no T3 thread, <where it ran>\"")
    if (not args.id or "model" in given) and not MODEL.fullmatch(given.get("model") or ""):
        raise Failed("--model is the model that printed it, by its plain name and version, such as \"Opus 5.6\" or \"GPT-6.3 Astra\", "
                     "or \"unknown, <why>\"")
    if args.id:
        x = next((n for n in everything(cfg) if n["id"] == args.id), None)
        if x is None:
            raise Failed("no exposure has the id %s" % args.id)
        x.update(given, open=True)
    else:
        if not given.get("what"):
            raise Failed("say --what was exposed, or --id to change one")
        x = dict({"on": datetime.date.today().isoformat(), "blanked": "no", "replaced": "no"}, **given)
        x.update(open=True, id=slug(x["what"], x["on"]))
        if any(n["id"] == x["id"] for n in everything(cfg)):
            raise Failed("%s is on the list already: change it with --id" % x["id"])
    for key in ("machine", "agent", "project"):
        x[key] = getattr(args, key) or x.get(key) or "unknown"
    if args.close:
        if not re.match(r"(yes|not needed)\b.{4,}", x.get("replaced") or "", re.IGNORECASE):
            raise Failed("an exposure closes only when it's replaced: --replaced \"yes, <when and how it was checked>\", "
                         "or \"not needed, <why the old value is worthless>\"")
        x.update(open=False, needs_user="")
    text = write(x)
    if holds_secret(text):
        raise Failed("the text looks like it holds a credential. Name it and say where it is, never the value")
    entities = []
    for e in args.entity:
        name, _, kind = e.rpartition(":")
        if not name or kind not in TYPES:
            raise Failed("--entity is NAME:TYPE, with TYPE one of %s" % ", ".join(TYPES))
        entities.append({"text": name, "type": kind})
    if x["project"] != "unknown" and not any(e["type"] == "PROJECT" for e in entities):
        entities.append({"text": x["project"], "type": "PROJECT"})
    item = {"content": text, "context": "exposed credential", "document_id": x["id"], "strategy": "document",
            "tags": [TAG, "machine:" + x["machine"], "project:" + x["project"], "source:upload", "harness:" + x["agent"]],
            "observation_scopes": "shared", "metadata": {"machine": x["machine"], "project": x["project"], "harness": x["agent"]}}
    if entities:
        item.update(entities=entities, resolve_entities=False)
    api(cfg, "/memories", {"items": [item], "async": True})
    want = parse(x["id"], text)
    for _ in range(args.wait):
        if next((n for n in everything(cfg) if n["id"] == x["id"]), None) == want:
            print("RESULT: saved %s (%s)" % (x["id"], "open" if x["open"] else "closed"))
            return 0
        time.sleep(1)
    print("RESULT: sent %s, but it isn't in the list yet: run `exposures.py list` before you rely on it" % x["id"])
    return 1


def cmd_posted(cfg, _):
    target = os.path.expanduser(STATE)
    os.makedirs(os.path.dirname(target), exist_ok=True)
    items = opened(cfg)
    with open(target + ".tmp", "w", encoding="utf-8") as f:
        json.dump({"posted": digest(items), "at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")}, f)
    os.replace(target + ".tmp", target)
    print("RESULT: noted, %d open" % len(items))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="The list of credentials that agents exposed.")
    ap.add_argument("--config", default=CONFIG)
    sub = ap.add_subparsers(dest="command", required=True)
    sub.add_parser("list").add_argument("--all", action="store_true", help="the closed ones too")
    s = sub.add_parser("save")
    s.add_argument("--id", help="the exposure to change")
    s.add_argument("--what", help="which credential, by name")
    s.add_argument("--on", help="the day it was exposed, YYYY-MM-DD (default: today)")
    s.add_argument("--how", help="the command or step that printed it")
    s.add_argument("--where", help="every place that holds a copy")
    s.add_argument("--thread", help="the thread that exposed it (the subagent's own, if it was one): its link from t3_thread_read")
    s.add_argument("--model", help='the model that ran the command that printed it, such as "Opus 5.6"')
    s.add_argument("--blanked", help='"no", or "yes, ..." with what was blanked and what still has a copy')
    s.add_argument("--replaced", help='"no", or "yes, ..." with when and how it was checked')
    s.add_argument("--needs-user", help="what only the user can do, and why")
    s.add_argument("--machine")
    s.add_argument("--project")
    s.add_argument("--agent")
    s.add_argument("--entity", action="append", default=[], help="NAME:TYPE, for Hindsight; repeat for more")
    s.add_argument("--close", action="store_true", help="it's replaced: take it off the open list")
    s.add_argument("--wait", type=int, default=45, help="seconds to wait until the list shows the change")
    sub.add_parser("posted")
    args = ap.parse_args(argv)
    try:
        cfg = settings(args.config)
        if cfg is None:
            raise Failed('there is no "exposures" in %s' % args.config)
        return {"list": cmd_list, "save": cmd_save, "posted": cmd_posted}[args.command](cfg, args)
    except Failed as e:
        print("RESULT: failed (%s)" % e)
        return 1


if __name__ == "__main__":
    sys.exit(main())
