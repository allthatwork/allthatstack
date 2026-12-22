#!/usr/bin/env python3
"""replycheck: an end-of-turn hook that checks an agent's final reply against rules.

Each harness runs it when the agent finishes a turn. It reads the final reply, matches it against
the rules in your config, and writes one log line per hit. A rule with "send_back" (a message to
the agent) also sends the agent back to work: the hook prints the harness's "don't stop yet"
answer with that message, once per turn (never on a turn that a send-back already started).
Rules without it only log. It never changes the reply: a broken config or a missing transcript
is written to the error log and the hook prints nothing and exits 0.

    replycheck.py hook [--harness NAME]   read the harness's end-of-turn JSON on stdin, log the hits
    replycheck.py check [FILE] [--prompt TEXT]
                                          check a reply in FILE (or stdin) and print the hits;
                                          exit 1 when there are any, for trying out rules
    replycheck.py report [--days N]       hits per rule from the log (default: the last 7 days)

Files:

    ~/.config/allthatstack/replycheck.json   your rules (replycheck.example.json shows the shape)
    ~/.local/state/allthatstack/replycheck.log         one JSON line per hit: time, harness,
                                                       session, cwd, rule, line, sent_back, and
                                                       idle for a when_idle rule
    ~/.local/state/allthatstack/replycheck-errors.log  what went wrong, when something did

The config holds "rules" (each with a name and either "patterns", regular expressions matched
line by line outside code blocks and quotes and optionally only in the "last_lines", with an
optional "unless": patterns that clear a line, such as one that already says why; or "max_words"
with an optional "short_prompt" limit) and optional "skip_prompts": a reply to a prompt that matches one
of them isn't checked, for prompts that come from another agent rather than a person.

Two more options for a rule with patterns:

    "last_line": true   match only the reply's real last line, code blocks and quotes included. A
                        reply that stops at "Saving it:" hits; "The draft:" with a code block after
                        it doesn't, because its last line is the end of the block.
    "when_idle": true   for replies that wait on something: skip the rule while the harness says
                        work is still running that will wake the agent. Claude Code lists it in
                        background_tasks and session_crons, both empty when nothing is pending. A
                        harness that doesn't send them can't be judged, so there the rule only logs
                        the hit, with "idle": null, and never sends back.

ALLTHATSTACK_STATE_DIR moves the two logs, and --config or ALLTHATSTACK_REPLYCHECK_CONFIG the rules.

What it reads from the hook's JSON: the reply from last_assistant_message (Claude Code, Codex,
the Pi extension), else the last assistant message in the transcript (transcript_path or
transcriptPath: Claude Code, Codex and agy transcripts); the user's last prompt from prompt or
lastUserInput, else the transcript; running work from background_tasks and session_crons. Needs Python 3.9 or later, nothing else.

How a send-back reaches each harness: Claude Code and Codex get {"decision": "block", "reason":
...} on stdout, and their stop_hook_active flag stops a second send-back in a row. agy gets
{"decision": "continue", "reason": ...}, guarded by its continuationActive flag, and only when
the turn ended normally (terminationReason NO_TOOL_CALL). Pi's extension gets {"send_back": ...}
and sends it as the next user message. Every send-back starts with MARKER, and a turn whose
prompt starts with it is never sent back again.
"""

import argparse
import datetime
import json
import os
import re
import sys

MARKER = "[replycheck]"
SEND_BACK_HARNESSES = ("claude-code", "codex", "agy", "pi")
TAIL_BYTES = 8 * 1024 * 1024  # a transcript can be large; the last turn is near the end
MAX_HITS_PER_RULE = 5
FENCE = re.compile(r"^\s*(```|~~~)")
# Quoted text and inline code: words the agent quotes (a rule's own trigger phrase, a draft's
# wording) aren't something it said to the user.
QUOTED = re.compile(r'"[^"\n]{1,300}"|\u201c[^\u201d\n]{1,300}\u201d|`[^`\n]+`')


class ConfigError(Exception):
    pass


def state_dir():
    return os.environ.get("ALLTHATSTACK_STATE_DIR") or os.path.join(os.path.expanduser("~"), ".local", "state", "allthatstack")


def default_config():
    return os.environ.get("ALLTHATSTACK_REPLYCHECK_CONFIG") or os.path.join(
        os.path.expanduser("~"), ".config", "allthatstack", "replycheck.json")


def now():
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def load_config(path):
    """(rules, skip) from a config file, patterns compiled. skip: prompts whose reply isn't checked
    at all (a prompt from another agent, say). A missing file means no rules."""
    if not os.path.exists(path):
        return [], []
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError) as e:
        raise ConfigError("can't read %s: %s" % (path, e))
    if not isinstance(data, dict):
        raise ConfigError("%s must hold a JSON object" % path)
    try:
        skip = [re.compile(p, re.IGNORECASE) for p in data.get("skip_prompts", [])]
    except (re.error, TypeError) as e:
        raise ConfigError("%s: skip_prompts has a bad pattern: %s" % (path, e))
    rules = []
    for rule in data.get("rules", []):
        if not isinstance(rule, dict) or not isinstance(rule.get("name"), str):
            raise ConfigError("%s: every rule needs a name" % path)
        name = rule["name"]
        patterns = rule.get("patterns", [])
        max_words = rule.get("max_words")
        short = rule.get("short_prompt")
        if not patterns and max_words is None:
            raise ConfigError("%s: rule %r needs patterns or max_words" % (path, name))
        try:
            compiled = [re.compile(p, re.IGNORECASE) for p in patterns]
            unless = [re.compile(p, re.IGNORECASE) for p in rule.get("unless", [])]
        except (re.error, TypeError) as e:
            raise ConfigError("%s: rule %r has a bad pattern: %s" % (path, name, e))
        last = rule.get("last_lines")
        if last is not None and (not isinstance(last, int) or last < 1):
            raise ConfigError("%s: rule %r: last_lines must be a whole number above 0" % (path, name))
        if short is not None and not (isinstance(short, dict) and isinstance(short.get("words"), int)
                                      and isinstance(short.get("max_words"), int)):
            raise ConfigError("%s: rule %r: short_prompt needs words and max_words" % (path, name))
        for option in ("last_line", "when_idle"):
            if not isinstance(rule.get(option, False), bool):
                raise ConfigError("%s: rule %r: %s must be true or false" % (path, name, option))
        if rule.get("last_line") and last is not None:
            raise ConfigError("%s: rule %r: use last_line or last_lines, not both" % (path, name))
        send_back = rule.get("send_back")
        if send_back is not None and not (isinstance(send_back, str) and send_back.strip()):
            raise ConfigError("%s: rule %r: send_back must be the message to send the agent" % (path, name))
        rules.append({"name": name, "patterns": compiled, "unless": unless, "last_lines": last, "max_words": max_words,
                      "short_prompt": short, "send_back": send_back, "last_line": rule.get("last_line", False),
                      "when_idle": rule.get("when_idle", False)})
    return rules, skip


def load_rules(path):
    return load_config(path)[0]


def prose_lines(reply):
    """The reply's non-empty lines, without fenced code blocks: a command in a code block isn't
    something the agent said."""
    out, fenced = [], False
    for line in reply.splitlines():
        if FENCE.match(line):
            fenced = not fenced
            continue
        if not fenced and line.strip():
            out.append(line.strip())
    return out


def words(text):
    return len(re.findall(r"\S+", text or ""))


def is_idle(event):
    """Whether nothing is running that will wake the agent: True, False, or None when the harness
    doesn't say."""
    lists = [event.get("background_tasks"), event.get("session_crons")]
    if any(isinstance(l, list) and l for l in lists):
        return False
    return True if all(isinstance(l, list) for l in lists) else None


def check(reply, rules, prompt=None, idle=None):
    """[(rule name, matching line)] for one reply. idle False (work is running) skips the when_idle
    rules."""
    hits = []
    lines = prose_lines(reply)
    real_last = [line.strip() for line in reply.splitlines() if line.strip()][-1:]
    for rule in rules:
        if rule["when_idle"] and idle is False:
            continue
        found = []
        if rule["patterns"]:
            if rule["last_line"]:
                scope = real_last
            else:
                scope = lines[-rule["last_lines"]:] if rule["last_lines"] else lines
            for line in scope:
                # The real last line is read as it stands: with its quoted end taken out,
                # 'It now says: "Saved"' would look cut off at the colon.
                said = line if rule["last_line"] else QUOTED.sub(" ", line)
                if any(p.search(said) for p in rule["patterns"]) and not any(u.search(said) for u in rule["unless"]):
                    found.append(line)
                    if len(found) == MAX_HITS_PER_RULE:
                        break
        if rule["max_words"] is not None or rule["short_prompt"]:
            count = words(reply)
            short = rule["short_prompt"]
            if rule["max_words"] is not None and count > rule["max_words"]:
                found.append("(%d words; the limit is %d)" % (count, rule["max_words"]))
            elif short and prompt is not None and words(prompt) <= short["words"] and count > short["max_words"]:
                found.append("(%d words after a %d-word prompt; the limit is %d)"
                             % (count, words(prompt), short["max_words"]))
        hits += [(rule["name"], line) for line in found]
    return hits


def text_of(content):
    """Text from a message's content: a string, or a list of blocks with text in them."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and block.get("type") in ("text", "input_text", "output_text"):
                parts.append(block.get("text") or "")
        return "\n".join(p for p in parts if p)
    return ""


def turn(entry):
    """(role, text) for one transcript line, or None. Knows Claude Code's, Codex's and agy's."""
    if not isinstance(entry, dict):
        return None
    kind = entry.get("type")
    # Claude Code: {"type": "user" | "assistant", "message": {"content": ...}}
    if kind in ("user", "assistant") and isinstance(entry.get("message"), dict):
        if entry.get("isMeta") or entry.get("isSidechain"):
            return None
        content = entry["message"].get("content")
        if kind == "user" and isinstance(content, list) and any(
                isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
            return None
        text = text_of(content)
        return (kind, text) if text.strip() else None
    # Codex: {"type": "event_msg", "payload": {"type": "user_message" | "agent_message", "message": ...}}
    payload = entry.get("payload")
    if kind == "event_msg" and isinstance(payload, dict):
        role = {"user_message": "user", "agent_message": "assistant"}.get(payload.get("type"))
        text = payload.get("message")
        return (role, text) if role and isinstance(text, str) and text.strip() else None
    # agy: {"type": "USER_INPUT" | "PLANNER_RESPONSE", "content": ...}
    if kind in ("USER_INPUT", "PLANNER_RESPONSE") and isinstance(entry.get("content"), str):
        text = entry["content"]
        if kind == "USER_INPUT":
            text = re.sub(r"</?USER_REQUEST>", "", text).strip()
        return ("user" if kind == "USER_INPUT" else "assistant", text) if text.strip() else None
    return None


def from_transcript(path):
    """(last assistant reply, last user prompt) from a transcript; either can be None."""
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        size = f.tell()
        f.seek(max(0, size - TAIL_BYTES))
        data = f.read().decode("utf-8", "replace")
    reply = prompt = None
    for line in reversed(data.splitlines()):
        try:
            found = turn(json.loads(line))
        except ValueError:
            continue
        if not found:
            continue
        role, text = found
        if role == "assistant" and reply is None and prompt is None:
            reply = text
        elif role == "user" and prompt is None:
            prompt = text
            break
    return reply, prompt


def log(name, record):
    folder = state_dir()
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, name), "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def send_back_message(hits, rules):
    """The message for the agent from the hit rules that have send_back, or None."""
    by_name = {r["name"]: r for r in rules}
    seen, parts = set(), []
    for name, _ in hits:
        message = by_name[name]["send_back"]
        if message and name not in seen:
            seen.add(name)
            parts.append(message.strip())
    return ("%s %s" % (MARKER, " ".join(parts))) if parts else None


def answer(harness, message):
    """What the hook prints so the harness keeps the agent going with message."""
    if harness == "pi":
        return json.dumps({"send_back": message})
    if harness == "agy":
        return json.dumps({"decision": "continue", "reason": message})
    return json.dumps({"decision": "block", "reason": message})


def run_hook(raw, harness, config):
    """Everything the hook does. Returns what to print (a send-back) or None; problems go to the
    error log."""
    try:
        event = json.loads(raw) if raw.strip() else {}
    except ValueError:
        event = {}
    if not isinstance(event, dict):
        event = {}
    session = event.get("session_id") or event.get("conversationId") or ""
    base = {"harness": harness or "", "session": session, "cwd": event.get("cwd") or ""}
    try:
        rules, skip = load_config(config)
        if not rules:
            return None
        reply = event.get("last_assistant_message")
        prompt = event.get("prompt") or event.get("lastUserInput")
        transcript = event.get("transcript_path") or event.get("transcriptPath")
        needs_prompt = bool(skip) or any(r["short_prompt"] for r in rules)
        if transcript and (not isinstance(reply, str) or (prompt is None and needs_prompt)):
            try:
                found_reply, found_prompt = from_transcript(transcript)
            except OSError as e:
                found_reply = found_prompt = None
                log("replycheck-errors.log", dict(base, time=now(), error="can't read the transcript: %s" % e))
            reply = reply if isinstance(reply, str) else found_reply
            prompt = prompt if prompt is not None else found_prompt
        if not isinstance(reply, str) or not reply.strip():
            return None
        if isinstance(prompt, str) and any(p.search(prompt) for p in skip):
            return None
        idle = is_idle(event)
        hits = check(reply, rules, prompt if isinstance(prompt, str) else None, idle)
        # A when_idle rule sends back only when the harness said nothing is running.
        acting = [r["name"] for r in rules if r["send_back"] and (idle or not r["when_idle"])]
        message = send_back_message([hit for hit in hits if hit[0] in acting], rules)
        again = (bool(event.get("stop_hook_active")) or bool(event.get("continuationActive"))
                 or event.get("terminationReason") not in (None, "NO_TOOL_CALL")
                 or (isinstance(prompt, str) and prompt.lstrip().startswith(MARKER)))
        sending = bool(message) and harness in SEND_BACK_HARNESSES and not again
        waits = [r["name"] for r in rules if r["when_idle"]]
        for rule, line in hits:
            record = dict(base, time=now(), rule=rule, line=line[:500], sent_back=sending and rule in acting)
            log("replycheck.log", dict(record, idle=idle) if rule in waits else record)
        return answer(harness, message) if sending else None
    except Exception as e:  # nothing may break the turn: log it and let the agent stop
        try:
            log("replycheck-errors.log", dict(base, time=now(), error="%s: %s" % (type(e).__name__, e)))
        except Exception:
            pass
        return None


def report(days, name="replycheck.log"):
    path = os.path.join(state_dir(), name)
    since = datetime.datetime.now().astimezone() - datetime.timedelta(days=days)
    counts, sessions = {}, {}
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            for line in f:
                try:
                    hit = json.loads(line)
                    when = datetime.datetime.fromisoformat(hit["time"])
                except (ValueError, KeyError, TypeError):
                    continue
                if when >= since:
                    counts[hit["rule"]] = counts.get(hit["rule"], 0) + 1
                    sessions.setdefault(hit["rule"], set()).add(hit.get("session"))
    if not counts:
        print("No hits in the last %d days." % days)
        return 0
    print("Hits in the last %d days (rule, hits, sessions):" % days)
    for rule in sorted(counts, key=lambda r: -counts[r]):
        print("  %s  %d  %d" % (rule, counts[rule], len(sessions[rule])))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="End-of-turn reply check.")
    parser.add_argument("command", choices=("hook", "check", "report"))
    parser.add_argument("file", nargs="?", help="check: the reply to check (default: stdin)")
    parser.add_argument("--harness", default="", help="hook: the harness name to log")
    parser.add_argument("--prompt", help="check: the user's prompt, for the short_prompt limit")
    parser.add_argument("--days", type=int, default=7, help="report: how many days back")
    parser.add_argument("--config", default=None, help="the rules (default: ~/.config/allthatstack/replycheck.json)")
    args = parser.parse_args(argv)
    config = args.config or default_config()

    if args.command == "hook":
        try:
            raw = sys.stdin.read()
        except Exception:
            raw = ""
        out = run_hook(raw, args.harness, config)
        if out:
            print(out)
        return 0
    if args.command == "report":
        return report(args.days)
    try:
        rules = load_rules(config)
    except ConfigError as e:
        print("replycheck: %s" % e, file=sys.stderr)
        return 2
    if not rules:
        print("replycheck: no rules in %s" % config, file=sys.stderr)
        return 2
    if args.file:
        with open(args.file, encoding="utf-8") as f:
            reply = f.read()
    else:
        reply = sys.stdin.read()
    hits = check(reply, rules, args.prompt)
    for rule, line in hits:
        print("%s: %s" % (rule, line))
    return 1 if hits else 0


if __name__ == "__main__":
    sys.exit(main())
