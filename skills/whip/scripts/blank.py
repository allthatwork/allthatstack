#!/usr/bin/env python3
"""blank: overwrite an exposed credential in the agents' transcripts and logs, without showing it.

    blank.py --since DATE --names NAME[,NAME...] --from FILE [--from FILE...] [--dry-run]
        Take the values from FILE (the transcript that printed them), wherever it has NAME=value or
        "NAME": "value".
    blank.py --since DATE --pattern REGEX --from FILE [--dry-run]
        The same, with the values in the regular expression's first group, for output that isn't
        NAME=value.
    <command that prints the value> | blank.py --since DATE --stdin [--dry-run]
        Take one value per line from a command, such as a Keychain or vault lookup. Do this before
        the credential is replaced, while the store still has the old one.

Then it looks through every transcript and log changed since DATE (the day of the exposure; a file
that hasn't changed since can't hold a copy) and overwrites each copy with asterisks of the same
length, so the file keeps its size, its format and its modification time, and a program that still
appends to it isn't disturbed. It also finds copies escaped for JSON and in base64. It prints file
names and counts, never a value, and checks at the end that nothing is left.

It never touches a database. T3 Code keeps its own copy of every thread's output in one, and
backups may hold older versions of these files, so blanking tidies up but doesn't end an exposure:
replacing the credential does.

Files over 1 GB are named and left out unless you add --big. --root adds a folder to look in. Needs Python 3.9 or later, nothing else.
"""

import argparse
import base64
import datetime
import glob
import json
import os
import re
import sys

# Transcripts and logs only. Shell snapshots and file history look like logs, but sessions restore
# from them, so asterisks there would end up in a live environment or a real file.
ROOTS = ("~/.claude/projects", "~/.claude/history.jsonl", "~/.claude/debug", "~/.claude/paste-cache",
         "/private/tmp/claude-%d/*/*/tasks" % os.getuid(),
         "~/.codex/sessions", "~/.codex/archived_sessions", "~/.codex/history.jsonl", "~/.codex/log",
         "~/.t3/userdata/logs", "~/.pi/agent/sessions", "~/.hermes/sessions", "~/.hermes/logs",
         "~/.gemini/antigravity-cli/log", "~/.gemini/antigravity-cli/brain", "~/.local/state/allthatstack")
DATABASE = re.compile(r"\.(sqlite3?|db)(-wal|-shm|-journal)?$", re.IGNORECASE)
SHORTEST = 8
PIECE = 4 << 20
BIGGEST = 1 << 30  # a file over 1 GB is reported and left out, unless --big


def usable(value):
    """False for what can't be a credential worth blanking everywhere: too short, a placeholder, or a
    plain word that ordinary text is full of."""
    if len(value) < SHORTEST or len(set(value)) < 4:
        return False
    if value[0] in "$<[{*" or value.startswith("\\"):
        return False
    return not (len(value) < 14 and value.isalpha() and (value.islower() or value.istitle() or value.isupper()))


def named(text, names):
    # In a transcript the name often follows an escaped line break: ...\\nAPP_TOKEN=...
    rx = re.compile(r"(?:(?<![A-Za-z0-9_])|(?<=\\[nrt]))(?:%s)\\*[\"']?\s*[=:]\s*\\*[\"']?([^\s\"'\\,;&]+)" % "|".join(re.escape(n) for n in names))
    return {m.group(1) for m in rx.finditer(text)}


def forms(value):
    """The value as it can appear in a file: as it is, escaped for JSON once or twice, in base64."""
    once = json.dumps(value)[1:-1]
    out = {value, once, json.dumps(once)[1:-1], json.dumps(value, ensure_ascii=False)[1:-1],
           base64.b64encode(value.encode("utf-8")).decode("ascii"),
           base64.b64encode((value + "\n").encode("utf-8")).decode("ascii")}
    # Longest first, so an escaped copy goes whole and not in part.
    return sorted((f.encode("utf-8") for f in out), key=len, reverse=True)


def files(roots, since):
    seen = set()
    for root in (r for pattern in roots for r in sorted(glob.glob(os.path.expanduser(pattern)))):
        if os.path.isfile(root):
            found = [root]
        else:
            found = (os.path.join(d, f) for d, _, names in os.walk(root) for f in names)
        for path in found:
            real = os.path.realpath(path)
            if real in seen or DATABASE.search(path):
                continue
            seen.add(real)
            try:
                st = os.stat(real)
            except OSError:
                continue
            if os.path.isfile(real) and st.st_size and st.st_mtime >= since:
                yield real, st


def places(data, needles):
    out = []
    for needle in needles:
        at = data.find(needle)
        while at >= 0:
            if not any(a < at + len(needle) and at < b for a, b in out):
                out.append((at, at + len(needle)))
            at = data.find(needle, at + len(needle))
    return out


def blank(path, st, needles, dry):
    """How many copies the file holds. Unless dry, they are overwritten in place. It reads a piece at
    a time, so a big file costs time but not memory."""
    keep = max(map(len, needles)) - 1  # carried over, for a copy that lies across two pieces
    count, start, rest = 0, 0, b""
    with open(path, "rb" if dry else "r+b", buffering=0) as f:
        while True:
            f.seek(start + len(rest))
            piece = f.read(PIECE)
            if not piece:
                break
            data = rest + piece
            found = places(data, needles)
            count += len(found)
            if found and not dry:
                for a, b in found:
                    f.seek(start + a)
                    f.write(b"*" * (b - a))
            # What was just found must not be found again in the part that is carried over.
            carry = max(len(data) - keep, max((b for _, b in found), default=0))
            start, rest = start + carry, data[carry:]
        if count and not dry:
            os.fsync(f.fileno())
    if count and not dry:
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
    return count


def day(text):
    try:
        return datetime.datetime.strptime(text, "%Y-%m-%d").timestamp()
    except ValueError:
        raise argparse.ArgumentTypeError("use YYYY-MM-DD")


def main(argv=None):
    ap = argparse.ArgumentParser(description="Overwrite an exposed credential in transcripts and logs, without showing it.")
    ap.add_argument("--since", type=day, required=True, help="the day of the exposure, YYYY-MM-DD")
    ap.add_argument("--names", help="variable names whose values to take from --from, separated by commas")
    ap.add_argument("--pattern", help="a regular expression whose first group is the value, for --from")
    ap.add_argument("--from", dest="sources", action="append", default=[], help="the transcript that printed the values")
    ap.add_argument("--stdin", action="store_true", help="take the values from standard input, one per line")
    ap.add_argument("--root", action="append", default=[], help="another folder to look in")
    ap.add_argument("--only-root", action="store_true", help="look only in the --root folders")
    ap.add_argument("--big", action="store_true", help="look in files over 1 GB too")
    ap.add_argument("--dry-run", action="store_true", help="count the copies and change nothing")
    args = ap.parse_args(argv)
    if bool(args.names or args.pattern) != bool(args.sources) or not (args.sources or args.stdin):
        ap.error("say where the values are: --names or --pattern with --from, or --stdin")
    os.nice(10)

    values = set()
    if args.stdin:
        values |= {line.strip() for line in sys.stdin.read().splitlines() if line.strip()}
    for source in args.sources:
        try:
            with open(os.path.expanduser(source), encoding="utf-8", errors="replace") as f:
                text = f.read()
        except OSError as e:
            print("RESULT: failed (can't read %s: %s)" % (source, e.strerror))
            return 1
        if args.names:
            values |= named(text, [n.strip() for n in args.names.split(",") if n.strip()])
        if args.pattern:
            try:
                values |= {m.group(1) for m in re.finditer(args.pattern, text)}
            except (re.error, IndexError) as e:
                print("RESULT: failed (the pattern: %s)" % e)
                return 1
    good = {v for v in values if usable(v)}
    print("Values: %d%s" % (len(good), ", %d skipped (too short, a placeholder or a plain word)" % (len(values) - len(good))
                            if len(values) > len(good) else ""))
    if not good:
        print("RESULT: failed (no value to blank)")
        return 1
    needles = sorted({f for v in good for f in forms(v)}, key=len, reverse=True)

    roots = args.root if args.only_root else list(ROOTS) + args.root
    copies, hit, failed = 0, [], 0
    for path, st in files(roots, args.since):
        if st.st_size > BIGGEST and not args.big:
            failed += 1
            print("- not checked, %.1f GB (--big does): %s" % (st.st_size / 1e9, path))
            continue
        try:
            n = blank(path, st, needles, args.dry_run)
        except (OSError, ValueError) as e:
            failed += 1
            print("- can't open %s: %s" % (path, type(e).__name__))
            continue
        if n:
            copies += n
            hit.append(path)
            print("- %s: %d" % (path, n))
    if args.dry_run:
        print("RESULT: %d copies in %d files, %d files not checked, nothing changed (dry run)" % (copies, len(hit), failed))
        return 0
    left = 0
    for path in hit:
        n = blank(path, os.stat(path), needles, True)
        if n:
            left += n
            print("- still in %s: %d" % (path, n))
    if left or failed:
        print("RESULT: blanked %d copies in %d files; %d left, %d files not checked" % (copies - left, len(hit), left, failed))
        return 1
    print("RESULT: blanked %d copies in %d files, none left there. T3 Code's database and backups aren't covered." % (
        copies, len(hit)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
