#!/usr/bin/env python3
"""pslist: the process list with its arguments, credentials masked.

`ps aux` and `pgrep -fl` print every process's full command line, and command lines hold live
credentials: a key passed to curl, a token in an `env NAME=value` prefix. An agent that runs one
copies them into its transcript. This prints the same list with those values masked, so an agent
can still find a process by what it runs. commandcheck's prints-credentials rule points here.

    pslist.py [PATTERN] [--width N]      processes whose command line matches PATTERN (a regular
                                         expression, any case), or all of them: pid, how long it
                                         has run, CPU, memory, command
    ssh HOST python3 - PATTERN < pslist.py    the same on another machine

It masks more than it has to: every NAME=value, the value after an option that names a secret, a
password in a URL, whatever follows Bearer or Basic, and any long mixed string that isn't a path.
Needs Python 3.6 or later and ps, nothing else.
"""

import argparse
import os
import re
import subprocess
import sys

MASK = "[masked]"
SECRET = r"(?:pass(?:word|wd|phrase)?|pwd|secret|token|api[-_]?key|key|credentials?|auth|user(?:pwd)?)"
RULES = (
    # NAME=value, any upper-case name, quoted or not.
    (re.compile(r"\b([A-Z][A-Z0-9_]{2,})=(\"[^\"]*\"|'[^']*'|\S+)"), r"\1=" + MASK),
    # --password value, --api-key=value, token: value, "secret": "value".
    (re.compile(r"((?:--?|\b)[\w-]*%s[\w-]*[\"']?\s*(?:=|:|\s)\s*)(\"[^\"]+\"|'[^']+'|[^\s\"']+)" % SECRET, re.IGNORECASE), r"\1" + MASK),
    (re.compile(r"\b(Bearer|Basic)\s+\S+", re.IGNORECASE), r"\1 " + MASK),
    (re.compile(r"(://[^/\s:@]*:)[^@\s]+@"), r"\1" + MASK + "@"),
    # curl -u name:password
    (re.compile(r"(\s-u\s*[^\s:]+:)\S+"), r"\1" + MASK),
)
LONG = re.compile(r"[A-Za-z0-9_+=.-]{20,}")


def mask_long(m):
    """A long string with letters and digits is taken for a credential, unless it reads like a name:
    words of letters, or short numbers, joined by dashes, dots or underscores."""
    s = m.group(0)
    if not (re.search(r"\d", s) and re.search(r"[A-Za-z]", s)):
        return s
    if all(re.fullmatch(r"[A-Za-z]{0,24}\d{0,8}|\d{1,8}[a-z]{0,3}", part) for part in re.split(r"[-_.=+]", s)):
        return s
    return MASK


def masked(text):
    for pattern, put in RULES:
        text = pattern.sub(put, text)
    return LONG.sub(mask_long, text)


def processes():
    out = subprocess.run(["ps", "-axww", "-o", "pid=,ppid=,etime=,pcpu=,rss=,args="], stdout=subprocess.PIPE,
                         stderr=subprocess.DEVNULL).stdout.decode("utf-8", "replace")
    for line in out.splitlines():
        part = line.split(None, 5)
        if len(part) == 6:
            yield part


def main(argv=None):
    ap = argparse.ArgumentParser(description="The process list with its arguments, credentials masked.")
    ap.add_argument("pattern", nargs="?", default="", help="a regular expression for the command line")
    ap.add_argument("--width", type=int, default=200, help="cut each command to this many characters (0: don't)")
    args = ap.parse_args(argv)
    try:
        want = re.compile(args.pattern, re.IGNORECASE)
    except re.error as e:
        print("pslist: bad pattern: %s" % e, file=sys.stderr)
        return 2
    found = 0
    mine = {str(os.getpid()), str(os.getppid())}
    for pid, _, etime, cpu, rss, command in processes():
        # Its own line, and the shell that started it, hold the pattern too.
        if pid in mine or "pslist.py" in command or not want.search(command):
            continue
        found += 1
        shown = masked(command)
        if args.width and len(shown) > args.width:
            shown = shown[:args.width] + "..."
        print("%7s %12s %5s%% %6dM  %s" % (pid, etime, cpu, int(rss) // 1024, shown))
    return 0 if found else 1


if __name__ == "__main__":
    sys.exit(main())
