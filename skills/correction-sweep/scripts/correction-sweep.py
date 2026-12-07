#!/usr/bin/env python3
"""correction-sweep: the deterministic half of the correction sweep (see ../SKILL.md).

    correction-sweep.py list [--all]     the Hindsight notes marked "Enforced by: nothing yet" (plus
                                         notes of the kinds in unmarked_kinds with no Enforced by:
                                         line at all) that no earlier sweep card reported (--all:
                                         reported ones too), as Markdown
    correction-sweep.py file --title T --body FILE [--notes ID[,ID...]] [--whip] [--dry-run]
                                         file one card (a GitHub issue, optionally on a project board)
                                         and record the notes it reports (and with --whip, the whip
                                         nudges listed), so the next sweep skips them

`list` also shows the nudges the whip loop logged since the last card that reported them (its
log is ~/.local/state/allthatstack/whip.log; "whip_logs" in the settings lists several, and an
entry "ssh:<host>:<path>" reads another machine's log), grouped by why the agent stopped: each
nudge is a stop the user would otherwise have had to answer by hand.

Settings come from ~/.config/allthatstack/correction-sweep.json (see correction-sweep.example.json
beside this folder's SKILL.md). The Hindsight API key is read from the credentials file the settings
name and is never printed. The script only reads Hindsight: it never changes a note, a rule, a hook
or a config. Grouping notes into classes and proposing a check is the agent's job (SKILL.md).
The last line printed is always RESULT: ... for the agent to act on.

Needs Python 3.9 or later; filing also needs the GitHub CLI (gh), signed in.
"""

import argparse
import datetime
import hashlib
import json
import os
import re
import subprocess
import sys
import urllib.parse
import urllib.request

CONFIG = "~/.config/allthatstack/correction-sweep.json"
STATE = "~/.local/state/allthatstack/correction-sweep.json"
WHIP_LOG = "~/.local/state/allthatstack/whip.log"
PAGE = 500
NOTHING_YET = re.compile(r"^\s*Enforced by:\s*nothing yet\b", re.IGNORECASE | re.MULTILINE)
ENFORCED = re.compile(r"^\s*Enforced by:", re.IGNORECASE | re.MULTILINE)
HEADER = re.compile(r"^\[machine: (?P<machine>[^|\]]+?) \| agent: (?P<agent>[^|\]]+?) \| project: (?P<project>[^|\]]+?) \| (?P<date>\d{4}-\d{2}-\d{2})\]")


class Failed(Exception):
    """A failure the agent must report as it is: the message, then RESULT: failed (<why>)."""

    def __init__(self, message, why):
        Exception.__init__(self, message)
        self.why = why


def path(p):
    return os.path.expanduser(p)


def load_config(config_path):
    try:
        with open(path(config_path), encoding="utf-8") as f:
            cfg = json.load(f)
    except (OSError, ValueError) as e:
        raise Failed("Can't read the settings %s: %s" % (config_path, e), "settings")
    hs, card = cfg.get("hindsight") or {}, cfg.get("card") or {}
    if not hs.get("credentials") or not hs.get("bank"):
        raise Failed("%s needs hindsight.credentials and hindsight.bank" % config_path, "settings")
    if not card.get("repo"):
        raise Failed("%s needs card.repo (owner/name)" % config_path, "settings")
    project = card.get("project")
    if project is not None:
        fields = project.get("fields", [])
        if not (project.get("owner") and project.get("number") and project.get("id") and isinstance(fields, list)
                and all(isinstance(x, dict) and x.get("field") and x.get("option") for x in fields)):
            raise Failed("%s: card.project needs owner, number, id and fields [{field, option}]" % config_path, "settings")
    return cfg


def api(cfg, endpoint):
    try:
        with open(path(cfg["hindsight"]["credentials"]), encoding="utf-8") as f:
            cred = json.load(f)
        req = urllib.request.Request(cred["apiUrl"].rstrip("/") + endpoint,
                                     headers={"Authorization": "Bearer " + cred["apiToken"]})
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.load(r)
    except Exception as e:  # missing file, network, auth, server
        raise Failed("Can't read Hindsight: %s" % e, "hindsight")


def all_notes(cfg):
    """Every memory in the bank, one per note: notes are saved whole, so a document is one memory."""
    bank = urllib.parse.quote(cfg["hindsight"]["bank"], safe="")
    notes, offset = {}, 0
    while True:
        page = api(cfg, "/v1/default/banks/%s/memories/list?limit=%d&offset=%d" % (bank, PAGE, offset))
        for item in page["items"]:
            # A long note could come back in more than one chunk: join them in order.
            notes.setdefault(item.get("document_id") or item["id"], []).append(item)
        if len(page["items"]) < PAGE:
            break
        offset += PAGE
    out = []
    for doc, items in notes.items():
        items.sort(key=lambda i: i.get("chunk_id") or "")
        meta = items[0].get("metadata") or {}
        out.append({"id": doc, "text": "\n".join(i["text"] for i in items), "title": meta.get("title") or doc,
                    "kind": meta.get("kind")})
    return out


def digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def state_path(cfg):
    return path(cfg.get("state") or STATE)


def load_state(cfg):
    try:
        with open(state_path(cfg), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"reported": {}}


def save_state(cfg, state):
    target = state_path(cfg)
    os.makedirs(os.path.dirname(target), exist_ok=True)
    with open(target + ".tmp", "w", encoding="utf-8") as f:
        json.dump(state, f, indent=1, sort_keys=True)
    os.replace(target + ".tmp", target)


def read_log(source):
    """A whip log's lines. source is a local path, or "ssh:<host>:<path>" for another machine's log
    (read with `ssh <host> cat <path>`; a host that can't be reached is skipped)."""
    if source.startswith("ssh:"):
        host, remote = source[4:].split(":", 1)
        try:
            r = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", host, "cat " + remote],
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, universal_newlines=True, timeout=60)
        except (OSError, subprocess.TimeoutExpired):
            return []
        return r.stdout.splitlines() if r.returncode == 0 else []
    try:
        with open(path(source), encoding="utf-8") as f:
            return f.read().splitlines()
    except OSError:
        return []


def whip_nudges(cfg, since):
    """The whip's nudges logged after since (an ISO time), oldest first, from every log in
    "whip_logs" (default: this machine's)."""
    sources = cfg.get("whip_logs") or [cfg.get("whip_log") or WHIP_LOG]
    out = []
    for source in sources:
        for line in read_log(source):
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if entry.get("verdict") == "nudge" and (entry.get("at") or "") > (since or ""):
                out.append(entry)
    return sorted(out, key=lambda e: e["at"])


def gh(*args):
    try:
        r = subprocess.run(["gh"] + list(args), stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
    except OSError as e:
        raise Failed("Can't run gh: %s" % e, "gh")
    if r.returncode != 0:
        raise Failed("gh %s failed: %s" % (" ".join(args[:3]), r.stderr.strip()), "gh")
    return r.stdout


def cmd_list(cfg, show_all):
    notes = all_notes(cfg)
    reported = load_state(cfg)["reported"]
    kinds = set(cfg.get("unmarked_kinds") or [])
    marked = [n for n in notes if NOTHING_YET.search(n["text"]) or (n["kind"] in kinds and not ENFORCED.search(n["text"]))]
    new = [n for n in marked if reported.get(n["id"], {}).get("digest") != digest(n["text"])]
    unmarked = [n for n in marked if not NOTHING_YET.search(n["text"])]
    print("# Correction sweep, %s" % datetime.date.today().isoformat())
    print()
    print("- Notes in the bank: %d" % len(notes))
    print("- Not enforced: %d (%d not in an earlier sweep card, or changed since)" % (len(marked), len(new)))
    if kinds:
        print("  - of those, notes of kind %s with no `Enforced by:` line: %d" % (", ".join(sorted(kinds)), len(unmarked)))
    print()
    for n in (marked if show_all else new):
        h = HEADER.match(n["text"])
        seen = reported.get(n["id"])
        print("## %s" % n["title"])
        print()
        print("- id: `%s`" % n["id"])
        print("- from: %s" % ("%s, %s, %s" % (h.group("project"), h.group("machine"), h.group("date")) if h else "no header"))
        if seen:
            print("- earlier card: %s (the note changed since)" % seen["card"])
        print()
        print(n["text"].strip())
        print()
    nudges = whip_nudges(cfg, load_state(cfg).get("whip_until"))
    if nudges:
        groups = {}
        for e in nudges:
            groups.setdefault(e.get("class") or "other", []).append(e)
        print("# Stops the whip nudged")
        print()
        print("Each line is a turn the agent ended for no good reason, which the whip loop answered. File with `--whip` to mark them reported.")
        print()
        for cls in sorted(groups, key=lambda c: -len(groups[c])):
            print("## %s (%d)" % (cls, len(groups[cls])))
            print()
            for e in groups[cls]:
                print("- %s, %s: %s" % (e["at"][:10], e.get("title") or e.get("thread"), e.get("why") or ""))
            print()
    if new or nudges:
        print("RESULT: %d notes and %d whip nudges to group" % (len(new), len(nudges)))
    else:
        print("RESULT: nothing to file (no new notes without a check, no new whip nudges)")


def cmd_file(cfg, title, body_path, ids, dry, whip=False):
    try:
        with open(body_path, encoding="utf-8") as f:
            body = f.read().rstrip("\n")
    except OSError as e:
        raise Failed("Can't read the card body: %s" % e, "body")
    if not ids and not whip:
        raise Failed("No note ids given and no --whip", "no notes")
    nudges = whip_nudges(cfg, load_state(cfg).get("whip_until")) if whip else []
    notes = {n["id"]: n for n in all_notes(cfg)}
    missing = [i for i in ids if i not in notes]
    if missing:
        raise Failed("No such notes: %s" % ", ".join(missing), "unknown note ids")
    card = cfg["card"]
    if card.get("footer"):
        body += "\n\n" + card["footer"]
    project = card.get("project")
    if dry:
        where = card["repo"] + (", project %s/%s" % (project["owner"], project["number"]) if project else "")
        print("Would file %r in %s with %d notes and %d whip nudges:\n\n%s\n" % (title, where, len(ids), len(nudges), body))
        print("RESULT: dry run")
        return
    url = gh("issue", "create", "--repo", card["repo"], "--title", title, "--body", body).strip()
    if project:
        item = json.loads(gh("project", "item-add", str(project["number"]), "--owner", project["owner"],
                             "--url", url, "--format", "json"))
        for f in project.get("fields", []):
            gh("project", "item-edit", "--project-id", project["id"], "--id", item["id"],
               "--field-id", f["field"], "--single-select-option-id", f["option"])
    state = load_state(cfg)
    for i in ids:
        state["reported"][i] = {"card": url, "digest": digest(notes[i]["text"]), "date": datetime.date.today().isoformat()}
    if nudges:
        state["whip_until"] = nudges[-1]["at"]
    save_state(cfg, state)
    print("RESULT: filed %s" % url)


def main(argv=None):
    ap = argparse.ArgumentParser(description="The correction sweep's reads and its one write.")
    ap.add_argument("--config", default=CONFIG, help="the settings (default: %s)" % CONFIG)
    sub = ap.add_subparsers(dest="command", required=True)
    ls = sub.add_parser("list")
    ls.add_argument("--all", action="store_true", help="also show notes an earlier card reported")
    fl = sub.add_parser("file")
    fl.add_argument("--title", required=True)
    fl.add_argument("--body", required=True, help="a Markdown file with the card body")
    fl.add_argument("--notes", default="", help="comma-separated note ids the card reports")
    fl.add_argument("--whip", action="store_true", help="the card also reports the whip nudges list showed")
    fl.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)
    try:
        cfg = load_config(args.config)
        if args.command == "list":
            cmd_list(cfg, args.all)
        else:
            cmd_file(cfg, args.title, args.body, [i.strip() for i in args.notes.split(",") if i.strip()], args.dry_run, args.whip)
    except Failed as e:
        print(str(e))
        print("RESULT: failed (%s)" % e.why)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
