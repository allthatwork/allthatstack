#!/usr/bin/env python3
"""upstream-review: the deterministic half of the weekly upstream review (see ../SKILL.md).

    upstream-review.py list [--days N]
        What changed in every upstream repo the stack pulls, since the last review (the first
        time: in the last N days, default 30). Per source: the skills we use that changed, with
        their commits and the scripts they touched; skills we don't use that are new, removed or
        changed; changes behind the upstream skills our own skills are related to; and other
        changes in the folders we watch. Markdown, ending with RESULT: ... It starts with the
        settings' "decided" list, if there is one: what was already decided, so the agent doesn't
        raise it again.
    upstream-review.py file --title T --body FILE [--dry-run]
        File one card (a GitHub issue, optionally on a project board) and record every source as
        reviewed up to the commit `list` showed.
    upstream-review.py mark
        Nothing worth a card: record every source as reviewed up to the commit `list` showed.

The sources and skills come from allthatstack's manifests: stack.json in this repo and
~/.config/allthatstack/stack.local.json. What we watch in a source is the folder each of its
skills sits in (so a new skill beside them shows up), plus the paths in the source's "watch"
list; a source with no skills, or with a skill that is the whole repo, is watched whole. A skill
of ours ("source": "self") can name the upstream skills it covers the same ground as, in
"related": [{"source": ..., "folder": ...}].

It fetches each clone and compares against the upstream branch, so it doesn't matter when the
sync last pulled. It never pulls, checks out or edits a clone. Reading the changes and deciding
what matters is the agent's job (SKILL.md).

Settings: ~/.config/allthatstack/upstream-review.json (see upstream-review.example.json beside
this folder's SKILL.md), needed only to file a card, plus an optional "decided" list of strings
that `list` prints first. What was reviewed is kept in
~/.local/state/allthatstack/upstream-review.json. Needs Python 3.9 or later and git; filing also
needs the GitHub CLI (gh), signed in.
"""

import argparse
import datetime
import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.realpath(__file__))
REPO = os.path.normpath(os.path.join(HERE, "..", "..", ".."))
CONFIG = "~/.config/allthatstack/upstream-review.json"
STATE = "~/.local/state/allthatstack/upstream-review.json"
MAX_COMMITS = 25  # per list; the rest are counted, and the agent can run git log itself
# Files that run, as opposed to prose: a change in one is worth reading before trusting it.
CODE = (".sh", ".bash", ".zsh", ".py", ".js", ".mjs", ".cjs", ".ts", ".rb", ".go", ".json", ".toml", ".yaml", ".yml")


class Failed(Exception):
    """A failure the agent must report as it is: the message, then RESULT: failed (<why>)."""

    def __init__(self, message, why):
        Exception.__init__(self, message)
        self.why = why


def git(clone, *args):
    r = subprocess.run(["git", "-C", clone] + list(args), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       universal_newlines=True)
    return r.stdout.strip() if r.returncode == 0 else None


def load_state(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"sources": {}}


def save_state(path, state):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(state, f, indent=1, sort_keys=True)
    os.replace(path + ".tmp", path)


def load_stack(args):
    sys.path.insert(0, REPO)
    import allthatstack
    home = os.path.expanduser("~")
    local = args.local or os.path.join(home, ".config", "allthatstack", "stack.local.json")
    try:
        sources, skills, _ = allthatstack.load_stack(home, args.manifest, local)
    except allthatstack.ManifestError as e:
        raise Failed("The manifest can't be used: %s" % e, "manifest")
    return sources, skills


def under(path, folder):
    """True when path is folder or inside it ("" is the whole repo)."""
    return folder in ("", ".") or path == folder or path.startswith(folder.rstrip("/") + "/")


def commits(clone, base, head, paths):
    """[(hash, date, subject)] in base..head touching any of paths, newest first."""
    out = git(clone, "log", "--format=%h%x09%cs%x09%s", "%s..%s" % (base, head), "--", *(paths or ["."]))
    return [tuple(line.split("\t", 2)) for line in (out or "").splitlines() if line.count("\t") >= 2]


def changed_files(clone, base, head, paths):
    out = git(clone, "diff", "--name-only", "%s..%s" % (base, head), "--", *(paths or ["."]))
    return (out or "").splitlines()


def skill_folders(clone, rev, scopes):
    """Every folder holding a SKILL.md under scopes at rev."""
    out = git(clone, "ls-tree", "-r", "--name-only", rev, "--", *scopes)
    return {os.path.dirname(p) for p in (out or "").splitlines() if os.path.basename(p) == "SKILL.md"}


def description(clone, rev, folder):
    """The description in a SKILL.md's header at rev, shortened."""
    text = git(clone, "show", "%s:%s" % (rev, os.path.join(folder, "SKILL.md") if folder else "SKILL.md")) or ""
    lines = text.splitlines()[1:60]
    for i, line in enumerate(lines):
        if line.strip() == "---":
            break
        if line.startswith("description:"):
            d = line.split(":", 1)[1].strip()
            if d in (">", ">-", "|", "|-", ""):  # a folded or block value: the indented lines after it
                rest = []
                for more in lines[i + 1:]:
                    if not more.startswith((" ", "\t")):
                        break
                    rest.append(more.strip())
                d = " ".join(rest)
            d = d.strip("\"'")
            return d[:300] + ("…" if len(d) > 300 else "")
    return ""


def count(n, word):
    return "%d %s%s" % (n, word, "" if n == 1 else "s")


def print_commits(found, indent=""):
    for h, date, subject in found[:MAX_COMMITS]:
        print("%s- %s `%s` %s" % (indent, date, h, subject))
    if len(found) > MAX_COMMITS:
        print("%s- and %d older ones" % (indent, len(found) - MAX_COMMITS))


def review_source(name, src, skills, state, days):
    """Print one source's section. Returns (head commit or None, number of commits in what we watch)."""
    clone = src["path"]
    if not os.path.isdir(os.path.join(clone, ".git")):
        print("## %s\n\nNo clone at `%s` (run the sync). Skipped.\n" % (name, clone))
        return None, 0
    fetched = git(clone, "fetch", "-q") is not None
    head = git(clone, "rev-parse", "@{u}") or git(clone, "rev-parse", "HEAD")
    if not head:
        print("## %s\n\nCan't read `%s`. Skipped.\n" % (name, clone))
        return None, 0
    seen = (state["sources"].get(name) or {}).get("commit")
    first = not seen or git(clone, "cat-file", "-e", seen + "^{commit}") is None
    if first:
        since = (datetime.date.today() - datetime.timedelta(days=days)).isoformat()
        base = git(clone, "rev-list", "-1", "--before=%s" % since, head) or (git(clone, "rev-list", "--max-parents=0", head) or head).splitlines()[0]
    else:
        base = seen
    used = [s for s in skills if s["source"] == name]
    related = [(s["name"], r["folder"]) for s in skills for r in s.get("related", []) if r["source"] == name]
    whole = not used or any(not s["folder"] for s in used)
    scopes = ["."] if whole else sorted({os.path.dirname(s["folder"]) or "." for s in used} | set(src.get("watch", []))
                                        | {os.path.dirname(f) or "." for _, f in related})
    watched = commits(clone, base, head, scopes)
    if base == head or not watched:
        return head, 0
    behind = git(clone, "rev-list", "--count", "HEAD..%s" % head) or "0"
    print("## %s" % name)
    print()
    print("- repo: %s, clone `%s`" % (src["url"], clone))
    print("- %s: `%s` to `%s`, %s in what we watch (%s)" % (
        "first review, the last %d days" % days if first else "since the last review",
        base[:9], head[:9], count(len(watched), "commit"), "the whole repo" if whole else ", ".join(scopes)))
    if not fetched:
        print("- **couldn't fetch**: this is the clone as it was last pulled")
    if behind != "0":
        print("- the clone is %s commits behind upstream: those changes go live at the next sync" % behind)
    print("- read a change with `git -C %s show <hash>`, or a skill's whole diff with `git -C %s diff %s..%s -- <folder>`" % (
        clone, clone, base[:9], head[:9]))
    print()

    files = changed_files(clone, base, head, scopes)
    quiet, claimed = [], []
    now, before = skill_folders(clone, head, scopes), skill_folders(clone, base, scopes)
    if used:
        print("### Skills we use")
        print()
    else:
        # No skill of ours names this source: a plugin or tool the sync pulls and runs whole.
        code = [f for f in files if f.endswith(CODE) or "/hooks/" in "/" + f]
        print("### The whole repo (the manifest links no skill from it; the sync pulls it as it is)")
        print()
        if code:
            print("- **scripts or config changed**: %s%s" % (", ".join("`%s`" % f for f in code[:12]),
                                                             " and %d more" % (len(code) - 12) if len(code) > 12 else ""))
        print_commits(watched)
        print()
    for s in used:
        folder = s["folder"]
        claimed.append(folder)
        found = commits(clone, base, head, [folder] if folder else None)
        if not found:
            quiet.append(s["name"])
            continue
        mine = [f for f in files if under(f, folder)]
        code = [f for f in mine if f.endswith(CODE) or "/hooks/" in "/" + f]
        how = "linked as it ships"
        if s["mode"] == "name-only":
            how = "runs only when asked" + (", with %s of its text" % count(len(s["rewrites"]), "rewrite") if s["rewrites"] else "")
        print("#### %s (%s, %s): %s, %s" % (s["name"], "`%s`" % folder if folder else "the whole repo", how,
                                            count(len(found), "commit"), count(len(mine), "file")))
        print()
        if folder and folder in now and folder not in before:
            print("- new upstream in this period")
        if not os.path.exists(os.path.join(clone, folder, "SKILL.md")) and git(clone, "cat-file", "-e", "%s:%s" % (head, os.path.join(folder, "SKILL.md") if folder else "SKILL.md")) is None:
            print("- **its SKILL.md is gone upstream** (moved or removed)")
        if code:
            print("- **scripts or config changed**: %s%s" % (", ".join("`%s`" % f for f in code[:12]),
                                                             " and %d more" % (len(code) - 12) if len(code) > 12 else ""))
        print_commits(found)
        print()
    if quiet:
        print("No changes: %s." % ", ".join(quiet))
        print()

    if related:
        printed = False
        for ours, folder in related:
            found = commits(clone, base, head, [folder])
            if not found:
                continue
            if not printed:
                print("### Behind our own skills")
                print()
                printed = True
            print("#### our `%s` is related to `%s`: %s" % (ours, folder, count(len(found), "commit")))
            print()
            print_commits(found)
            print()

    ours = {s["folder"] for s in used}
    lines = []
    for folder in sorted(now - before - ours):
        added = git(clone, "log", "--diff-filter=A", "--format=%cs", "-1", head, "--", os.path.join(folder, "SKILL.md")) or "?"
        lines.append("- **new**: `%s` (added %s): %s" % (folder, added, description(clone, head, folder) or "no description"))
    for folder in sorted(before - now):
        lines.append("- **removed**: `%s`%s" % (folder, " (**we use it**)" if folder in ours else ""))
    touched = []
    for folder in sorted((now & before) - ours - {f for _, f in related}):  # related ones are listed above
        if not folder:
            continue
        found = commits(clone, base, head, [folder])
        if found:
            claimed.append(folder)
            touched.append("`%s` %d" % (os.path.basename(folder), len(found)))
    if touched:
        lines.append("- changed, with the number of commits (%d skills): %s" % (len(touched), ", ".join(touched)))
    claimed += sorted(now - before)
    if lines:
        print("### Skills we don't use")
        print()
        print("\n".join(lines))
        print()

    if not whole:
        rest = [f for f in files if not any(under(f, c) for c in claimed)]
        if rest:
            print("### Other changes in what we watch")
            print()
            print(", ".join("`%s`" % f for f in rest[:20]) + (" and %d more" % (len(rest) - 20) if len(rest) > 20 else ""))
            print()
    return head, len(watched)


def load_decided(config):
    """The settings' "decided" list: earlier answers the review shouldn't ask again. No settings
    file is fine (the list is optional); a broken one fails, so no answer is quietly dropped."""
    path = os.path.expanduser(config)
    if not os.path.exists(path):
        return []
    try:
        with open(path, encoding="utf-8") as f:
            decided = json.load(f).get("decided", [])
    except (OSError, ValueError, AttributeError) as e:
        raise Failed("Can't read the settings %s: %s" % (config, e), "settings")
    if not isinstance(decided, list) or not all(isinstance(d, str) and d.strip() for d in decided):
        raise Failed("%s: decided must be a list of strings" % config, "settings")
    return decided


def cmd_list(args, state_path):
    decided = load_decided(args.config)
    sources, skills = load_stack(args)
    state = load_state(state_path)
    print("# Upstream review, %s" % datetime.date.today().isoformat())
    print()
    if decided:
        print("## Already decided (don't raise these again unless something new changes the reason)")
        print()
        for d in decided:
            print("- " + d.strip())
        print()
    pending, changed, total = {}, [], 0
    for name in sorted(sources):
        head, n = review_source(name, sources[name], skills, state, args.days)
        if head:
            pending[name] = head
        if n:
            changed.append(name)
            total += n
    state["pending"] = pending
    save_state(state_path, state)
    if changed:
        print("RESULT: %s to review in %d of %d sources (%s)" % (count(total, "commit"), len(changed), len(sources), ", ".join(changed)))
    else:
        print("RESULT: nothing new in %d sources" % len(sources))


def record(state_path, card):
    state = load_state(state_path)
    pending = state.pop("pending", None)
    if not pending:
        raise Failed("Nothing to record: run `list` first.", "no list")
    today = datetime.date.today().isoformat()
    for name, head in pending.items():
        state["sources"][name] = {"commit": head, "date": today, "card": card}
    save_state(state_path, state)
    return len(pending)


def gh(*args):
    try:
        r = subprocess.run(["gh"] + list(args), stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
    except OSError as e:
        raise Failed("Can't run gh: %s" % e, "gh")
    if r.returncode != 0:
        raise Failed("gh %s failed: %s" % (" ".join(args[:3]), r.stderr.strip()), "gh")
    return r.stdout


def cmd_file(args, state_path):
    try:
        with open(os.path.expanduser(args.config), encoding="utf-8") as f:
            card = json.load(f).get("card") or {}
    except (OSError, ValueError) as e:
        raise Failed("Can't read the settings %s: %s" % (args.config, e), "settings")
    if not card.get("repo"):
        raise Failed("%s needs card.repo (owner/name)" % args.config, "settings")
    project = card.get("project")
    if project is not None and not (project.get("owner") and project.get("number") and project.get("id")
                                    and all(isinstance(x, dict) and x.get("field") and x.get("option")
                                            for x in project.get("fields", []))):
        raise Failed("%s: card.project needs owner, number, id and fields [{field, option}]" % args.config, "settings")
    try:
        with open(args.body, encoding="utf-8") as f:
            body = f.read().rstrip("\n")
    except OSError as e:
        raise Failed("Can't read the card body: %s" % e, "body")
    if not load_state(state_path).get("pending"):
        raise Failed("Nothing to record: run `list` first.", "no list")
    if card.get("footer"):
        body += "\n\n" + card["footer"]
    if args.dry_run:
        where = card["repo"] + (", project %s/%s" % (project["owner"], project["number"]) if project else "")
        print("Would file %r in %s:\n\n%s\n" % (args.title, where, body))
        print("RESULT: dry run")
        return
    url = gh("issue", "create", "--repo", card["repo"], "--title", args.title, "--body", body).strip()
    if project:
        item = json.loads(gh("project", "item-add", str(project["number"]), "--owner", project["owner"],
                             "--url", url, "--format", "json"))
        for f in project.get("fields", []):
            gh("project", "item-edit", "--project-id", project["id"], "--id", item["id"],
               "--field-id", f["field"], "--single-select-option-id", f["option"])
    record(state_path, url)
    print("RESULT: filed %s" % url)


def main(argv=None):
    ap = argparse.ArgumentParser(description="What changed upstream since the last review, and the one card about it.")
    ap.add_argument("--manifest", default=os.path.join(REPO, "stack.json"), help="the manifest (default: this repo's stack.json)")
    ap.add_argument("--local", help="your own manifest (default: ~/.config/allthatstack/stack.local.json)")
    ap.add_argument("--config", default=CONFIG, help="the settings, for filing (default: %s)" % CONFIG)
    ap.add_argument("--state", default=STATE, help="what was reviewed (default: %s)" % STATE)
    sub = ap.add_subparsers(dest="command", required=True)
    ls = sub.add_parser("list")
    ls.add_argument("--days", type=int, default=30, help="how far back a source's first review looks (default 30)")
    fl = sub.add_parser("file")
    fl.add_argument("--title", required=True)
    fl.add_argument("--body", required=True, help="a Markdown file with the card body")
    fl.add_argument("--dry-run", action="store_true")
    sub.add_parser("mark")
    args = ap.parse_args(argv)
    state_path = os.path.expanduser(args.state)
    try:
        if args.command == "list":
            cmd_list(args, state_path)
        elif args.command == "file":
            cmd_file(args, state_path)
        else:
            print("RESULT: marked %d sources reviewed" % record(state_path, None))
    except Failed as e:
        print(str(e))
        print("RESULT: failed (%s)" % e.why)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
