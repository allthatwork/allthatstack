# allthatstack

The stack All That Work is built with: one set of agent skills for every harness.

We use skills from four other people's repos, and we want the same set in Claude Code, Codex, Pi, agy and Hermes. Each harness looks for skills in its own folder, and some of these skills start on their own when we only want them when we ask. allthatstack is the thin layer that fixes that. It clones each upstream repo, links the skills we picked into every harness, and wraps the ones that should run only when asked by name. It pulls the upstream repos and never copies their skills, so credit stays with the authors and nothing goes stale.

The method comes from Lauren Tan's talk [All Code Is Slop (Except Mine)](https://ai.engineer/talks/O_zcc6Xl12g-all-code-is-slop-except-mine): turn the mistakes agents repeat into checks, and keep only the prose that earns its place.

## Who owns each job

| Job | Skill | From |
| --- | --- | --- |
| Pull requests: filing, watching, taking over, bringing old ones up to date, comments | `file-pr`, `babysit-pr`, `takeover`, `modernize`, `leaving-pr-comments`, `sol-loop` | tstack |
| Turning corrections into checks | `correct`, with `principle-encode-lessons-in-structure` | pstack |
| The prose audit | `no-prose` | pstack |
| Verification skills for a repo | `create-verification-skill`, `maintain-verification-skill` | pstack |
| Turning a session's lessons into skill edits | `reflect` | pstack |
| Review by one model | `ponytail-review` | ponytail |
| Review by several models | `council` | tstack |
| Picking up an old thread: drop it or continue it | `catch-up` | tstack |
| A one-time audit of a whole repo | `ponytail-audit` | ponytail |
| Writing the code (on trial) | `ponytail` | ponytail |
| Writing | `avoid-ai-writing` | avoid-ai-writing |
| Finding the corrections that still need a check | `correction-sweep` | this repo |
| Sending agents that stopped for no reason back to work (T3 Code, started by a launchd job) | `whip` | this repo |
| Reading what the upstream repos changed each week | `upstream-review` | this repo |

The pstack and ponytail skills and tstack's `catch-up` are name-only: they run when you ask for them by name (`/correct`, `$ponytail-review`, "use no-prose", `/catch-up`), never on their own. `catch-up` starts on "catch me up", which can mean only "summarize", and it closes pull requests and force-pushes. The other tstack skills, avoid-ai-writing and our own `correction-sweep`, `whip` and `upstream-review` are linked as they ship. `allthatstack.py list` prints the same list from the manifest.

## What is left out, and why

- pstack's `poteto-mode` and `setup-pstack`: they carry Lauren Tan's own pull request habits and a model pick per role. tstack owns pull requests here.
- pstack's `unslop` and `reframe`: avoid-ai-writing covers writing. `ketchup`, `recall` and `swarm`: we have other tools for those jobs, and two of the names clash with tools we already use.
- The ponytail plugin and its hooks: they put its rules into every session. We want its skills only when asked. Also `ponytail-debt`, `ponytail-gain` and `ponytail-help`.

## Install

You need git and Python 3.9 or later (the `python3` that ships with macOS works). Nothing else.

```sh
git clone https://github.com/allthatwork/allthatstack.git ~/.agents/sources/allthatstack
~/.agents/sources/allthatstack/allthatstack.py sync --dry-run
~/.agents/sources/allthatstack/allthatstack.py sync
~/.agents/sources/allthatstack/allthatstack.py doctor
```

Run `sync` again whenever you like (we run it on every unlock). It pulls each clone and only changes what changed upstream. A second run with nothing new prints nothing.

## What the sync does

- Clones each source in the manifest, or pulls it with `git pull --ff-only`. Never edit a clone in place: a local change makes the pull fail.
- `~/.agents/skills/<name>` becomes a symlink into the clone (mode `link`), or a folder the sync builds (mode `name-only`). Pi and agy read this folder directly.
- `~/.claude/skills/<name>` (Claude Code) and `~/.codex/skills/<name>` (Codex) become symlinks to `~/.agents/skills/<name>`, when that harness is installed.
- A name-only folder holds a rewritten `SKILL.md` with `disable-model-invocation: true` in its header (Claude Code and Pi read it), an `agents/openai.yaml` with only `policy.allow_implicit_invocation: false` (Codex reads it), and symlinks into the clone for everything else. It is rebuilt only when upstream changed.
- Rewrites in the manifest adapt a name-only `SKILL.md` to this layout. The pstack skills name Cursor's folders (`.cursor/skills`, `.cursor/rules`), so those become `.agents/skills`. `no-prose` links to a playbook inside `poteto-mode`, which we don't link, so that link becomes the file's full path in the clone. When upstream changes and a rewrite no longer finds its text, the sync fails loudly and keeps the last good build.
- A source whose clone used to sit where its skill's link now goes (a one-skill repo cloned into `~/.agents/skills`, whose entry now puts the clone in `~/.agents/sources` and links a folder inside it) is moved to its new path, not cloned again. That's how avoid-ai-writing moved, so its link reaches the packaged skill folder with its scripts.
- A plain file or folder in the way is moved to `~/.agents/replaced-<date>/`, never deleted. A missing clone, or a skill upstream moved, leaves the existing link alone and is reported. One failure doesn't stop the rest; the exit code is 1 at the end.

`doctor` shows, per harness, which skills are linked and which are missing, and which clones are stale or absent. `sync --dry-run` shows what would change and changes nothing (it still fetches).

### Hermes

Hermes reads skills from `skills.external_dirs` in `~/.hermes/config.yaml`. It is opt-in: add `"hermes": true` to your local manifest. The sync then builds `~/.agents/hermes-skills`, one folder per `link` skill with a real `SKILL.md` (Hermes warns about a skill file that resolves outside the folders it was given) and links for the rest, and adds that folder to `skills.external_dirs`. It changes nothing else in the config.

Two kinds of skill stay out of it. Name-only skills: Hermes offers every skill it can see to the model and has no switch for "only when asked", so to use one in Hermes, ask it to read that skill's `SKILL.md` in `~/.agents/skills` and follow it. And skills Hermes already has in its own `~/.hermes/skills`: Hermes reads its own copy first, so a second one would only hide behind it.

## Your own skills: the local manifest

Your personal sources and skills go in `~/.config/allthatstack/stack.local.json`, outside this repo. It has the same shape as `stack.json`, and an entry there replaces a public entry with the same name. For example:

```json
{
  "hermes": true,
  "sources": {
    "hallmark": { "url": "https://github.com/Nutlope/hallmark.git", "path": "~/.agents/sources/hallmark" },
    "my-tool": { "url": "https://github.com/me/my-tool.git", "path": "~/my-tool" }
  },
  "skills": [
    { "name": "hallmark", "source": "hallmark", "folder": "skills/hallmark", "mode": "name-only" },
    { "name": "my-skill" }
  ]
}
```

- A source with no skills is still cloned and kept current (handy for a tool you run from a clone).
- A skill with no `source` is a folder you keep yourself in `~/.agents/skills/<name>`. The sync only adds the harness links.

## Make it yours

Fork this repo and edit `stack.json`:

- `sources`: a name, the git `url`, and the `path` to clone it to (starting with `~/`). `author` and `license` are shown by `list`.
- `skills`: `name`, `source` (`self` for a skill that ships in this repo under `skills/`), `folder` (the skill's folder inside the clone, or inside this repo), `mode` (`link`, the default, or `name-only`), an optional `job`, and for name-only skills optional `rewrites`: `find`, `replace` and `count` (how many times `find` must appear, 1 by default). In `replace`, `{clone}` stands for the clone's full path.

Then run the tests: `python3 -m unittest discover -s tests`. They run the sync against a throwaway home folder and local fixture repos, with no network.

## The reply check

`replycheck.py` is an end-of-turn hook that reads an agent's final reply, matches it against your rules and logs each hit. A rule can also send the agent back: give it a `send_back` message, and when the rule hits, the hook tells the harness not to stop yet and hands the agent that message ("You ended by asking whether to do the next step. If the answer is plainly yes, do it now…"). It sends back once per turn at most: never on a turn a send-back started (Claude Code's and Codex's `stop_hook_active`, agy's `continuationActive`, and a `[replycheck]` marker on the message itself). Rules without `send_back` only log. It never changes the reply, and a broken rule file only goes to its error log, letting the agent stop. Start with logging only, look at what each rule catches, and add `send_back` to the rules that are right.

Your rules live in `~/.config/allthatstack/replycheck.json`, outside this repo. [`replycheck.example.json`](replycheck.example.json) is a starting point with seven rules: a reply that ends by asking whether to do an obvious next step, one that asks a question it already has the answer to, one that hands the user a command or a step to do, one that runs long, one that lists work as still open or queued, one that ends on a wait nothing will wake, and one that stops right before a step it announced. The long-reply rule and the last two only log. A rule has a `name`, an optional `send_back` message, and either `patterns` (regular expressions, case-insensitive, matched line by line outside code blocks, quoted text and inline code, optionally only in the `last_lines`, and with optional `unless` patterns that clear a line, such as one that already says why it's the user's call) or `max_words`, with an optional `short_prompt` limit for replies to short questions. `skip_prompts` leaves out replies to prompts that match, for prompts written by another agent rather than a person.

Two more options for a rule with patterns:

- `"last_line": true` matches only the reply's real last line, code blocks included. "Saving it:" as the last line hits; "Updated draft:" with the draft in a code block after it doesn't.
- `"when_idle": true` is for replies that wait on something ("I'll check it in 45 minutes"). The rule is skipped while the harness lists running work that will wake the agent, which Claude Code does in `background_tasks` and `session_crons`. Codex, agy and Pi don't say, so there the hit is logged with `"idle": null` and the agent is never sent back.

To try a rule before it acts, leave `send_back` out and give it `"trial_until": "<date>"` and `"send_back_later": "<the message>"`. The hook ignores both and only logs. The weekly [correction sweep](#corrections-become-checks-enforced-by-and-the-sweep) picks the rule up once that date has come, reads its hits and asks you whether it should start sending back.

```sh
mkdir -p ~/.config/allthatstack
cp ~/.agents/sources/allthatstack/replycheck.example.json ~/.config/allthatstack/replycheck.json
~/.agents/sources/allthatstack/replycheck.py check reply.md --prompt "Is it done?"   # try the rules on a reply
~/.agents/sources/allthatstack/replycheck.py report                                # hits per rule, last 7 days
```

Hits go to `~/.local/state/allthatstack/replycheck.log`, one JSON line each: time, harness, session, folder, rule, the matching line and whether the agent was sent back (plus `idle` for a `when_idle` rule).

Wiring it into each harness (the `|| true` keeps a missing clone from ever stopping a turn):

- **Claude Code**: a `Stop` hook in `~/.claude/settings.json`: `/usr/bin/python3 "$HOME/.agents/sources/allthatstack/replycheck.py" hook --harness claude-code || true`. It reads `last_assistant_message` from the hook's input.
- **Codex**: the same command with `--harness codex`, as a `[[hooks.Stop]]` entry in `~/.codex/config.toml` (or `hooks.json`). Codex skips a hook until it is trusted, so trust it once in Codex.
- **agy** (Antigravity CLI): a group in `~/.gemini/config/hooks.json`: `{"replycheck": {"Stop": [{"command": "<the same command> --harness agy", "timeout": 10}]}}`. agy passes no reply, so the hook reads the last answer from `transcriptPath` and the prompt from `lastUserInput`.
- **Pi**: no command hooks, but extensions. Link [`harness/pi-replycheck.ts`](harness/pi-replycheck.ts) into `~/.pi/agent/extensions/`. On `agent_settled` it sends the last reply and prompt to the same hook, and sends the agent back with the hook's message when there is one.

Each harness gets the send-back in its own form: `{"decision": "block", "reason": …}` for Claude Code and Codex (the reason becomes the agent's next prompt), `{"decision": "continue", "reason": …}` for agy (only when the turn ended normally), and a follow-up user message for Pi.

## The command check

Some mistakes happen in a command, before any reply is written. `commandcheck.py` is a hook that runs before a tool call. It matches the call against your rules and refuses it on a hit, with a message that tells the agent what to do instead: run that wait in the background, change the stack file instead of the container. A rule can be right from the first day, so there is no logging phase, but every message has to name a way out. Everything else runs. A broken rule file, input the script doesn't know, or a check that takes over two seconds only goes to its error log.

Your rules live in `~/.config/allthatstack/commandcheck.json`, outside this repo. [`commandcheck.example.json`](commandcheck.example.json) is a starting point with six rules: a wait in the foreground, a container changed over ssh that a stack manager owns, a `pgrep -f` wait over ssh that finds itself, an AppleScript over ssh that opens a dialog on the other Mac, asking the user for a password the vault has, and a process listing or environment dump that prints credentials. Its host names, paths and vault wording are placeholders.

```sh
cp ~/.agents/sources/allthatstack/commandcheck.example.json ~/.config/allthatstack/commandcheck.json
python3 ~/.agents/sources/allthatstack/commandcheck.py check "sleep 240; tail build.log"   # what would happen
python3 ~/.agents/sources/allthatstack/commandcheck.py report                              # refusals per rule, last 7 days
```

That last rule needs a way out, because agents look for processes by their arguments all day: [`pslist.py`](pslist.py) prints the same list as `ps aux | grep <pattern>` with every credential masked. For another machine, `ssh <host> python3 - '<pattern>' < pslist.py`.

To add a rule, add an entry to `rules` with a `name`, a `message` and `patterns` (regular expressions, case-insensitive). Optional:

- `unless`: patterns that let the call through.
- `tool`: a pattern for the whole tool name, `Bash` when left out, and `fields`: which of the tool's inputs to read, `command` when left out.
- `ssh_host`: a pattern for a host name. The rule then sees only what the command runs on that host over ssh, with the quotes taken off, never the local part.
- `skip_background`, `skip_subagents` and `max_timeout_ms`: let through a call in the background, a call from a subagent, or one whose own timeout is that short.

The text of a heredoc is left out unless a shell or ssh runs it, so writing a script or a commit message isn't mistaken for running it. Before a rule goes live, try it with `check` on the command it should refuse and on ordinary ones that look like it.

Refusals go to `~/.local/state/allthatstack/commandcheck.log`, one JSON line each: time, harness, session, folder, rule and the text that matched.

Wiring it in (the `|| true` keeps a missing clone from ever stopping a command):

- **Claude Code**: a `PreToolUse` hook in `~/.claude/settings.json` with the matcher `Bash|mcp__t3-code__request_secret` (the tools your rules name): `/usr/bin/python3 "$HOME/.agents/sources/allthatstack/commandcheck.py" hook --harness claude-code || true`.
- **Codex**: the same command with `--harness codex`, as a `PreToolUse` hook in `~/.codex/hooks.json`. Trust it once in Codex. Codex doesn't say whether a call runs in the background, so rules with `skip_background` don't apply there.

## The whip (T3 Code)

A send-back catches the replies a pattern can recognize, the moment the turn ends. Some stops need judgment: the agent quit partway through a plan, or is waiting on a job that has already finished, or ended on a question whose answer is in the thread. And a run that died on a usage limit ends without any reply to check. In [T3 Code](https://github.com/pingdotgg/t3code), the [`whip`](skills/whip/SKILL.md) skill covers those. It lists the threads that finished a turn nobody has answered, judges each one, sends a short `[whip]` nudge where the stop had no good reason (or "continue" once a usage limit has reset), and leaves real decisions alone. It also watches subagents (threads made with T3's `delegate_task`): one whose turn ended while its parent sat idle never wakes by itself, even when it said a background job would wake it, so the whip tells the parent. Each thread gets at most 3 nudges a day, and every verdict goes to `~/.local/state/allthatstack/whip.log`, where the correction sweep picks up the nudges. Without T3 there is nothing to sweep: the reply check's send-back is the whole loop.

T3's scheduled tasks always start an agent, so a plain 15-minute schedule would wake a model 96 times a day, mostly to find nothing. Instead the timer is a launchd job that runs the script, with no model: `whip.py gate` reads T3's local database (read-only) and calls a T3 webhook only when a thread is waiting and no whip run is already going. Quiet hours cost nothing. Set it up on one Mac that is always on:

1. `node ~/.agents/skills/whip/scripts/t3-schedule.mjs --project <your T3 project>` creates the T3 scheduled task the gate calls: titled `Whip`, webhook trigger, runs sharing one thread with a fresh session each, in the project folder rather than a new worktree, on `--model` (default `claude-opus-5-6`) at `--effort` (default `high`). Running it again updates the task in place; `--dry-run` shows what it would send. It uses T3's own local RPC (`scheduledTasks.upsert`, the call the Settings screen makes) with a short-lived session from T3's CLI, because the `schedule_task` MCP tool can't set the workspace or the model. You can also create the task by hand in T3's settings with those values.
2. `python3 ~/.agents/skills/whip/scripts/whip.py install-gate` installs the launchd job (`com.allthatstack.whip-gate`, every 15 minutes). Its log is `~/.local/state/allthatstack/whip-gate.log`, one line per pass. `uninstall-gate` removes it.

There's nothing to copy: T3 serves every webhook schedule locally at `<its origin>/api/hooks/<task id>/<token>`, and the gate finds the origin in `~/.t3/userdata/server-runtime.json` and the schedule's id and token in T3's database, without printing the token. To use another URL (say, T3 Connect's), put `{"webhook_url": "..."}` in `~/.config/allthatstack/whip.json`.

Each T3 keeps its own database, so to cover your other machines too, list them in the same file:

```json
{"also": [{"name": "laptop", "ssh": "<ssh host>", "environment": "<its T3 environment id>"}]}
```

The gate and the whip then look there over ssh as well, and nudges go through T3's link to that machine, so there is one Whip thread for all of them. Each needs this skill in the same place, ssh without a password, and a T3 link from the first Mac (`t3_environment_links` shows the id). Don't install the gate there. A machine that's asleep is left for a later run. If you'd rather have a separate whip per Mac, do the two steps above on each and leave `also` out.

The whip's state and log stay on the machine the threads are on. To have one machine's correction sweep read every Mac's whip log, list them in its settings as `"whip_logs": ["~/.local/state/allthatstack/whip.log", "ssh:<other-mac>:~/.local/state/allthatstack/whip.log"]`.

### Exposed credentials

An agent that prints a password or a key tells you once, often halfway through a run or in a subagent, and then it's forgotten. With [Hindsight](https://github.com/hindsightai/hindsight) as a shared memory, the whip keeps track. The gate also looks at new agent messages in every thread for a report like that, and a whip run then:

- adds it to one list for all projects and machines ([`exposures.py`](skills/whip/scripts/exposures.py)): which credential, a link to the thread and the name of the model that printed it, how it got out, where the copies are, and whether they are blanked and the credential replaced. Never the value; a note that seems to hold one is refused.
- tells the thread to overwrite the copies in transcripts and logs with [`blank.py`](skills/whip/scripts/blank.py), which prints file names and counts only, and to replace a test credential right away.
- sends the open list to one T3 thread whenever it changes, with what needs you first. Answer there to have them replaced.

An exposure closes when the credential is replaced, not when it's blanked: T3's database and your backups keep copies that `blank.py` doesn't touch.

It's off until `~/.config/allthatstack/whip.json` has the settings. `thread` is a thread you create for the list; the machine whose T3 has it does the posting, so every machine can share the same file.

```json
{"exposures": {"hindsight": {"credentials": "~/.hindsight/coding-agent.json", "bank": "<your bank>"}, "thread": "<thread id>"}}
```

## Corrections become checks: `Enforced by:` and the sweep

When you correct an agent and it saves the correction as a note in [Hindsight](https://github.com/hindsightai/hindsight), the note ends with one line saying what enforces it: `Enforced by: <check, hook or script>`, or `Enforced by: nothing yet`. Put that rule in each harness's global instructions. The reply check above is one such check.

The [`correction-sweep`](skills/correction-sweep/SKILL.md) skill closes the loop. Run on a schedule (we run it weekly), it lists the notes marked `nothing yet` that no earlier sweep reported, plus the whip's new nudges, groups them into classes of the same mistake, and files one card with every class that happened at least twice and the check proposed for it. It files a card and changes nothing else.

Its settings live in `~/.config/allthatstack/correction-sweep.json`, outside this repo: the Hindsight bank and the credentials file that holds `apiUrl` and `apiToken` (the Hindsight coding-agent plugin's `~/.hindsight/coding-agent.json` works as it is), the GitHub repo the card goes to, an optional project board with the single-select fields to set, and a footer line. `unmarked_kinds` also counts notes of those kinds with no `Enforced by:` line at all, for notes saved before you started the convention. Start from [`correction-sweep.example.json`](skills/correction-sweep/correction-sweep.example.json). Filing needs the GitHub CLI, signed in. What each run reported is kept in `~/.local/state/allthatstack/correction-sweep.json`.

```sh
cp ~/.agents/skills/correction-sweep/correction-sweep.example.json ~/.config/allthatstack/correction-sweep.json
python3 ~/.agents/skills/correction-sweep/scripts/correction-sweep.py list
```

## Reading what upstream changed: the weekly review

The sync pulls every upstream repo, so a change to a skill is live the same day and nobody has read it. That's fine for a fixed typo. It isn't for a skill that now does something else, a new script that runs on your machine, or a new skill you'd want and never hear about. And a skill of your own that grew from an upstream idea gets none of that upstream's later improvements: someone has to read the change and port it.

The [`upstream-review`](skills/upstream-review/SKILL.md) skill reads them once a week. Its script fetches each clone (it never pulls or edits one) and lists what changed since the last review, only in the folders the manifest uses: the skills you link, with their commits and any scripts or config they touched; skills beside them that are new, removed or changed; and other changes in those folders. A source with no skills in the manifest, such as a plugin the sync pulls whole, is listed whole. The agent then reads the changes that matter and files one card: what changed in the skills you use, anything that looks unsafe, new skills worth taking, and the decisions to make, each with a recommendation. It files a card and changes nothing else.

A skill of your own can name the upstream skills it covers the same ground as, and the review lists their changes too:

```json
{ "name": "correction-sweep", "source": "self", "folder": "skills/correction-sweep",
  "related": [{ "source": "pstack", "folder": "pstack/skills/correct" }] }
```

A source can also list extra paths to watch beyond its skills' folders: `"watch": ["hooks"]`.

Its settings live in `~/.config/allthatstack/upstream-review.json`: the GitHub repo the card goes to, an optional project board with the fields to set, a footer line, and an optional `decided` list. Write each answer you've given there as one line, with its date and reason ("2026-01-05: the example skill stays out, because another skill already does its job"). `list` prints them first, and the agent doesn't raise them again unless an upstream change removes the reason. Start from [`upstream-review.example.json`](skills/upstream-review/upstream-review.example.json). What each review covered is kept in `~/.local/state/allthatstack/upstream-review.json`; a source's first review looks back 30 days.

```sh
cp ~/.agents/skills/upstream-review/upstream-review.example.json ~/.config/allthatstack/upstream-review.json
python3 ~/.agents/skills/upstream-review/scripts/upstream-review.py list
```

In T3 Code, the same script that creates the whip's schedule creates a timed one, in the project folder and on the model you name. Its runs share one thread, each in a fresh session:

```sh
node ~/.agents/skills/whip/scripts/t3-schedule.mjs --project <your T3 project> --title "Upstream review, Mondays 07:15" --at 07:15 --weekdays 1 \
  --prompt "Run the weekly upstream review: read ~/.agents/skills/upstream-review/SKILL.md and follow it exactly."
```

## Credits

The skills are their authors' work, under their own MIT licenses. This repo only links them.

- [pstack](https://github.com/cursor/plugins/tree/main/pstack) by Lauren Tan
- [ponytail](https://github.com/DietrichGebert/ponytail) by Dietrich Gebert
- [tstack](https://github.com/t3dotgg/tstack) by Theo Browne
- [avoid-ai-writing](https://github.com/conorbronsdon/avoid-ai-writing) by Conor Bronsdon

## License

MIT. See [LICENSE](LICENSE).
