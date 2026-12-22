#!/usr/bin/env python3
"""commandcheck: a hook that checks an agent's command before it runs, and refuses it when a rule says so.

Claude Code and Codex run it before a tool call. It matches the call against the rules in your
config. On a hit it answers "deny" with the rule's message, which tells the agent what to do
instead, and writes one log line. Everything else runs: with no config, a broken config, input it
doesn't know or an error of its own, the call goes through and the problem goes to the error log.

    commandcheck.py hook [--harness NAME]   read the harness's pre-tool JSON on stdin, refuse or not
    commandcheck.py check "<command>"       print what would happen to a command; exit 1 when it
                                            would be refused, for trying out rules. --background,
                                            --subagent and --timeout MS say how it is called, and
                                            --tool NAME makes the text another tool's input
    commandcheck.py report [--days N]       refusals per rule from the log (default: the last 7 days)

Files:

    ~/.config/allthatstack/commandcheck.json   your rules (commandcheck.example.json shows the shape)
    ~/.local/state/allthatstack/commandcheck.log         one JSON line per refusal: time, harness,
                                                         session, cwd, rule, the text that matched
    ~/.local/state/allthatstack/commandcheck-errors.log  what went wrong, when something did

A rule in "rules" has:

    name             what the log and the report call it
    message          what the agent is told; say what to do instead
    tool             a pattern for the whole tool name (default: Bash)
    patterns         regular expressions (any case, ^ and $ match at line ends); one hit refuses
    unless           patterns that let the call through
    fields           which of the tool's inputs to read, at any depth (default: command)
    ssh_host         a pattern for a host name: the patterns then see only what the command runs on
                     such a host over ssh, never the rest of the command
    skip_background  true: a call in the background passes. The rule only applies in Claude Code,
                     because Codex doesn't say how a call runs
    skip_subagents   true: a call from a subagent passes (Claude Code marks those with agent_id)
    max_timeout_ms   a call whose own timeout is this or less passes

Before matching, the text of a heredoc is dropped unless a shell or ssh runs it: a script being
written to a file, or a commit message, isn't a command being run. A check that takes over two
seconds is dropped, and the call goes through.

ALLTHATSTACK_STATE_DIR moves the two logs, and --config or ALLTHATSTACK_COMMANDCHECK_CONFIG the
rules. Needs Python 3.9 or later, nothing else.
"""

import argparse
import json
import os
import re
import signal
import sys

from replycheck import ConfigError, log, now, report

LOG, ERRORS = "commandcheck.log", "commandcheck-errors.log"
MAX_SECONDS = 2  # a check that takes longer is dropped; real commands take milliseconds
SAYS_BACKGROUND = ("", "claude-code")  # the harnesses whose input says how a call runs
FLAGS = re.IGNORECASE | re.MULTILINE
OPTIONS = {"name": str, "message": str, "tool": str, "patterns": list, "unless": list, "fields": list, "ssh_host": str,
           "skip_background": bool, "skip_subagents": bool, "max_timeout_ms": int}

HEREDOC = re.compile(r"(?<!<)<<-?\s*(['\"]?)([A-Za-z_]\w*)\1")
SHELL = re.compile(r"(?<![\w./-])(ssh|bash|sh|zsh)(?![\w./-])")
WRITES = re.compile(r"\bcat\b[^|]*>(?!&)|\btee\b")
# ssh where a command can start, also inside quotes or $( ).
SSH = re.compile(r"(?:^|[;&|(`!'\"]|\b(?:do|then|else|if|while|until|sudo|env|exec|time|nohup)\s|\btimeout\s+\S+\s|\b\w+=\S*\s)"
                 r"\s*(?:/usr/bin/)?ssh(?=\s)", re.MULTILINE)
SSH_TAKES_VALUE = set("BbcDEeFIiJLlmOopQRSWw")


def default_config():
    return os.environ.get("ALLTHATSTACK_COMMANDCHECK_CONFIG") or os.path.join(
        os.path.expanduser("~"), ".config", "allthatstack", "commandcheck.json")


def load_rules(path):
    """The rules from a config file, patterns compiled. A missing file means no rules."""
    if not os.path.exists(path):
        return []
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError) as e:
        raise ConfigError("can't read %s: %s" % (path, e))
    if not isinstance(data, dict) or not isinstance(data.get("rules", []), list):
        raise ConfigError("%s must hold a JSON object with a list of rules" % path)
    rules = []
    for rule in data.get("rules", []):
        if not isinstance(rule, dict) or not isinstance(rule.get("name"), str):
            raise ConfigError("%s: every rule needs a name" % path)
        name = rule["name"]
        for option, kind in OPTIONS.items():
            if option in rule and (not isinstance(rule[option], kind) or (kind is int and isinstance(rule[option], bool))):
                raise ConfigError("%s: rule %r: %s must be a %s" % (path, name, option, kind.__name__))
        if not rule.get("message", "").strip() or not rule.get("patterns"):
            raise ConfigError("%s: rule %r needs patterns and a message" % (path, name))
        try:
            rules.append(dict(rule, tool=re.compile(rule.get("tool", "Bash")),
                              patterns=[re.compile(p, FLAGS) for p in rule["patterns"]],
                              unless=[re.compile(p, FLAGS) for p in rule.get("unless", [])],
                              ssh_host=re.compile(rule["ssh_host"], FLAGS) if "ssh_host" in rule else None,
                              fields=set(rule.get("fields", ["command"]))))
        except (re.error, TypeError) as e:
            raise ConfigError("%s: rule %r has a bad pattern: %s" % (path, name, e))
    return rules


def without_heredocs(command):
    """The command without the text of its heredocs, except those a shell or ssh runs."""
    lines, out, i = command.split("\n"), [], 0
    while i < len(lines):
        line = lines[i]
        out.append(line)
        i += 1
        for m in HEREDOC.finditer(line):
            end = next((n for n in range(i, len(lines)) if lines[n].strip() == m.group(2)), None)
            if end is None:
                break
            # The part of the line the heredoc belongs to, with its pipes.
            start = max(line.rfind(s, 0, m.start()) for s in (";", "&&", "||")) + 1
            rest = re.split(r";|&&|\|\|", line[m.end():])[0]
            part = line[start:m.start()] + " " + rest
            if SHELL.search(part) and not WRITES.search(part.rsplit("|", 1)[-1]):
                break  # its lines stay, and are read like any others
            i = end + 1
    return "\n".join(out)


def over_ssh(command, host_pattern):
    """What a command runs over ssh on hosts whose name matches: the remote commands, unquoted, and
    the heredocs fed to them, one per line."""
    out = []
    for m in SSH.finditer(command):
        words, end = shell_words(command, m.end())
        host = None
        while words:
            word = words.pop(0)
            if not word.startswith("-"):
                host = word
                break
            if len(word) == 2 and word[1] in SSH_TAKES_VALUE and words:
                words.pop(0)
        if host is None or not host_pattern.fullmatch(host.split("@")[-1]):
            continue
        out.append(" ".join(words))
        line_end = command.find("\n", end)
        doc = HEREDOC.search(command, end, len(command) if line_end < 0 else line_end)
        if doc and line_end >= 0:
            body = command[line_end + 1:].split("\n")
            stop = next((n for n, line in enumerate(body) if line.strip() == doc.group(2)), 0)
            out.append("\n".join(body[:stop]))
    return "\n".join(out)


def shell_words(text, i):
    """(words, end): the words of one simple command from position i, quotes taken off, up to the
    character that ends it."""
    words, word, quote = [], None, None
    while i < len(text):
        c = text[i]
        if quote:
            if c == quote:
                quote = None
            elif c == "\\" and quote == '"' and text[i + 1:i + 2] in tuple('"\\$`'):
                i += 1
                word += text[i]
            else:
                word += c
        elif c == "\\":
            i += 1
            if text[i:i + 1] != "\n":
                word = (word or "") + text[i:i + 1]
        elif c in "'\"":
            quote, word = c, word or ""
        elif c in ";|&\n)<>":
            break
        elif c.isspace():
            if word is not None:
                words.append(word)
            word = None
        else:
            word = (word or "") + c
        i += 1
    if word is not None:
        words.append(word)
    return words, i


def texts(value, fields, inside=False):
    """The strings under the named keys, at any depth of a tool's input."""
    if isinstance(value, str):
        return [value] if inside else []
    if isinstance(value, dict):
        return [t for key, v in value.items() for t in texts(v, fields, key in fields)]
    if isinstance(value, list):
        return [t for v in value for t in texts(v, fields, inside)]
    return []


def check(tool, tool_input, rules, harness="", subagent=False):
    """[(rule, the text that matched)] for one tool call."""
    hits = []
    for rule in rules:
        if not rule["tool"].fullmatch(tool):
            continue
        if rule.get("skip_background") and (harness not in SAYS_BACKGROUND or tool_input.get("run_in_background")):
            continue
        if rule.get("skip_subagents") and subagent:
            continue
        timeout = tool_input.get("timeout")
        if "max_timeout_ms" in rule and isinstance(timeout, (int, float)) and 0 < timeout <= rule["max_timeout_ms"]:
            continue
        text = without_heredocs("\n".join(texts(tool_input, rule["fields"])))
        if rule["ssh_host"]:
            text = over_ssh(text, rule["ssh_host"])
        found = next((m for m in (p.search(text) for p in rule["patterns"]) if m), None)
        if found and not any(u.search(text) for u in rule["unless"]):
            hits.append((rule, " ".join(found.group(0).split())))
    return hits


def refusal(hits):
    return " ".join(rule["message"].strip() for rule, _ in hits)


def too_slow(*_):
    raise TimeoutError("the check took over %d seconds" % MAX_SECONDS)


def run_hook(raw, harness, config):
    """Everything the hook does. Returns what to print (a refusal) or None; problems go to the
    error log and the call goes through."""
    base = {"harness": harness}
    try:
        event = json.loads(raw)
        base.update(session=event.get("session_id") or "", cwd=event.get("cwd") or "")
        rules = load_rules(config)
        tool, tool_input = event["tool_name"], event["tool_input"]
        if not any(rule["tool"].fullmatch(tool) for rule in rules):
            return None
        if not isinstance(tool_input, dict) or (tool == "Bash" and not isinstance(tool_input.get("command"), str)):
            raise ValueError("%s came with input this script doesn't know" % tool)
        hits = check(tool, tool_input, rules, harness, bool(event.get("agent_id")))
        if not hits:
            return None
        answer = json.dumps({"hookSpecificOutput": {
            "hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": refusal(hits)}})
        for rule, found in hits:
            log(LOG, dict(base, time=now(), rule=rule["name"], text=found[:300]))
        return answer
    except Exception as e:  # nothing here may stop a command: log it and let the call through
        try:
            log(ERRORS, dict(base, time=now(), error="%s: %s" % (type(e).__name__, e)))
        except Exception:
            pass
        return None


def main(argv=None):
    parser = argparse.ArgumentParser(description="Checks a command before an agent runs it.")
    parser.add_argument("action", choices=("hook", "check", "report"))
    parser.add_argument("text", nargs="?", help="check: the command")
    parser.add_argument("--harness", default="", help="hook, check: the harness name")
    parser.add_argument("--tool", default="Bash", help="check: the tool that is called")
    parser.add_argument("--background", action="store_true", help="check: the call runs in the background")
    parser.add_argument("--subagent", action="store_true", help="check: the call comes from a subagent")
    parser.add_argument("--timeout", type=int, help="check: the call's own timeout, in ms")
    parser.add_argument("--days", type=int, default=7, help="report: how many days back")
    parser.add_argument("--config", default=None, help="the rules (default: ~/.config/allthatstack/commandcheck.json)")
    args = parser.parse_args(argv)
    config = args.config or default_config()

    if args.action == "hook":
        try:
            raw = sys.stdin.read()
        except Exception:
            raw = ""
        signal.signal(signal.SIGALRM, too_slow)
        signal.alarm(MAX_SECONDS)
        out = run_hook(raw, args.harness, config)
        signal.alarm(0)
        if out:
            print(out)
        return 0
    if args.action == "report":
        return report(args.days, LOG)
    if args.text is None:
        parser.error('check needs a command: commandcheck.py check "<command>"')
    try:
        rules = load_rules(config)
    except ConfigError as e:
        print("commandcheck: %s" % e, file=sys.stderr)
        return 2
    if not rules:
        print("commandcheck: no rules in %s" % config, file=sys.stderr)
        return 2
    tool_input = {field: args.text for rule in rules for field in rule["fields"]}
    tool_input.update(run_in_background=args.background, timeout=args.timeout)
    hits = check(args.tool, tool_input, rules, args.harness, args.subagent)
    for rule, found in hits:
        print("refused by %s (%s): %s" % (rule["name"], found, rule["message"]))
    if not hits:
        print("runs")
    return 1 if hits else 0


if __name__ == "__main__":
    sys.exit(main())
