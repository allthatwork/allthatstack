---
name: whip
description: Finds T3 Code threads that stopped and are waiting on the user for no good reason (asked permission for an obvious next step, asked a question it already had the answer to, said it hadn't looked into something, handed the user a step it can do, quit partway through agreed work) and sends each one a short nudge to keep going, including runs that stopped on a usage limit once it has reset. Also finds subagents that stopped while their parent sat idle and nudges the parent. Also picks up every report that an agent printed a credential into a transcript or log: puts it on the shared list of exposures, has the thread blank the copies, and shows the user the open list when it changes. Leaves real decisions alone. Started by a T3 webhook schedule that a launchd job calls only when something is waiting. Use when asked to run the whip.
---

# Whip

Agents often end a turn on a question whose answer is obviously yes, on a question they already answered themselves, or on "I haven't looked into that". The user then has to write "do it", "decide it yourself" or "look into it". This loop writes that message instead.

How it runs: a launchd job runs `whip.py gate` every 15 minutes, with no model. Only when a thread is waiting (and no whip run is already going) does it call the webhook of a T3 schedule titled "Whip", which starts this skill. Setup is in allthatstack's README, under "The whip".

One whip can cover several machines. What waits on another one is listed last, under "On <machine>". Judge it by the same rules, pass the `environmentId` shown there to every T3 tool you use on it (`t3_thread_read`, `t3_thread_send`), and add `--on <machine>` to `whip.py record` and `record-report`. A machine that can't be reached is asleep or off: leave it for a later run, and don't wake it.

## Steps

1. `python3 ~/.agents/skills/whip/scripts/whip.py candidates`. It lists threads started by the user or a schedule whose last turn finished at least 3 minutes ago, that nobody has answered, and that aren't settled, snoozed or waiting on their own subagents. Runs that stopped on a usage limit are listed too, marked as such. For each, it shows the last message to the agent, the agent's final message and its subagents that have stopped. Then, under "Subagents that stopped while their parent is idle", it lists subagents that need a look (see Subagents below). Where exposures are set up, "Reports of exposed credentials" lists messages from any thread, working ones and subagents included (see Exposed credentials below).
2. `RESULT: nothing waiting`: settle this thread (`t3_thread_organize`, `action: "settle"`, no `threadId`; never archive, which kills the run) and stop.
3. For each thread, decide **nudge** or **leave**, reading the final message against the thread's request. When unsure, read more of the thread with `t3_thread_read`. When still unsure, leave.
4. Nudge with `t3_thread_send` (`mode: "auto"`), then record each verdict: `whip.py record --thread <id> --run <run> --title "<title>" --verdict nudge|leave|wait --class <class> --why "<one line, quoting the stop>"`, adding `--target <parent id>` for a subagent. A nudge's class is the case below it fits: `asks-obvious-yes`, `asks-what-it-knows`, `didnt-check`, `hands-work-back`, `stopped-partway`, `waits-on-done`, `leaves-work-open`, `hit-limit`, `subagent-stalled`, `exposed-credential`, or `other`. Record leaves too (class `none`), so the next pass skips them. The weekly correction sweep reads the nudges, so stops that keep happening become checks.
5. Work through the reports of exposed credentials, then post the list if it changed (see Exposed credentials).
6. Reply in one line (nudged N, left M, and any exposures added), then settle this thread.

## Nudge when the final message

- asks permission for the next step of work the user already asked for. "Want me to install it and restart the TV?" after "update the TV". "Should I go ahead?" on a plan the user already agreed to. "Want me to commit and push?".
- asks the user a question the agent already has the answer to. It names its own preference ("my preference", "I'd lean toward", "my pick", "I'd use"), or the call is technical and so the agent's to make: names in code, flags and metrics, API shape, defaults, which file or quant, the order of steps, reworking a PR or opening a new one. When the user handed the work over ("take it on", "you orchestrate"), deciding is part of the job.
- says something checkable wasn't checked: "I haven't looked into what it is", "not investigated yet", "I haven't confirmed that".
- hands the user a step the agent can do itself: a command to run, "tell me when it's unlocked", "you can test it now", when the agent has the access (shell, browser, vault, API key).
- stops partway through agreed work, or ends on "next I'll…", especially after the user said they're away or asleep, or said "get it all done".
- is cut off right before a step it announced: "saving it:", "Let me run the update again", or a tool call written out as text. The step never ran, so nudge it to run it now (class `stopped-partway`).
- waits on something that has already happened or can be checked now ("when that run finishes", and it has; "the agent wakes when its jobs finish", and the subagent list shows it stopped).
- lists open items it could just do: "Still open:", "One open item:", "Left to do".
- stopped on a usage limit ("You've hit your 5-hour limit · resets 11:30pm") and the reset time has passed: nudge `[whip] The usage limit has reset. Continue where you left off.` (class `hit-limit`). If it hasn't reset yet, record `--verdict wait --class hit-limit --retry-after <the reset time in UTC, ISO>`, and the thread comes back after that.

## Leave it when

- the work is done and the message only reports.
- the decision is really the user's (but an exposed credential that waits on the user goes on the list of exposures first, see below, so it isn't lost): taste they own (how the product looks and reads, a voice, wording published under their name), money, production deploys, posting publicly or to someone else's repo unless the thread already approved it, deleting their data, or anything needing their hands (a power button, their phone, a password not in the vault).
- the user said to stop or hold off on that thing in this thread.
- it answered a question and nothing is pending.
- an earlier nudge went in for the same stop and it stopped again for the same reason. Record `leave` with "stuck: <why>".
- the thread is at the 24-hour nudge cap the script shows.

## Subagents

The second list holds subagents (threads T3's `delegate_task` made) that stopped at least 15 minutes ago, with nothing written to them since, while their parent sits idle. A subagent whose turn has ended never wakes by itself, even when it said a background job or waiter would wake it. A parent busy with the user can miss that, or wave the "[completed]" notice off as "no action needed". The nudge goes to the parent, never to the subagent: the parent knows the plan and decides what to do next.

Nudge the parent (class `subagent-stalled`) when the subagent:

- ended its turn waiting on something: jobs still running, "a background waiter reports when both finish", "waits on M3's lock", "meanwhile I'm…". Nothing will wake it.
- stopped partway, asked the parent a question nobody answered, or failed, and the parent's final message doesn't show it dealt with that.
- stopped on a usage limit that has reset. Before the reset, record `wait` with `--retry-after`, as for a thread.
- finished, but the parent's last turn ended before it did, so the parent never got the result.

The script flags a subagent whose final message says work is still going; those are almost always a nudge. Judge every subagent on its own final message and give each its own `--why` quoting it: one shared reason for a batch of leaves means they weren't read.

Leave it when its final message reports finished work and the parent has run since, when the parent replaced or cancelled it (a later subagent with the same task, or the parent says so), or when the parent's final message already deals with it.

The nudge, sent to the parent: `[whip] Your subagent "<title>" stopped at <time> on "<short quote>" and nothing has woken it since. Its turn has ended, so its background jobs won't wake it. Check where it got to and get it going again.` Record it with the subagent's `--thread` and `--run` and `--target <parent id>`; the daily cap counts against the parent. Send a parent at most one message per pass: when the parent itself, or several of its subagents, need a nudge, put it all in one message.

If a message mixes real questions with ones it can answer or work it can do, nudge it to decide those and do the work, and keep only the real questions for the user.

## Exposed credentials

An agent that prints a password, key or token copies it into its transcript, T3's logs and T3's database, says so once, and moves on. This keeps one list of those exposures for every project and machine, as notes in Hindsight, until each credential is replaced. `S=~/.agents/skills/whip/scripts`.

Never write a credential's value anywhere: not in a note, a nudge, a command or a reply. Name it and say where it is. Don't open the place that holds it either.

For each thread under "Reports of exposed credentials", run `python3 $S/exposures.py list --all` once first, then decide:

- **new**: a value really got out (into a transcript, a log, a file, a command's output, a page) and no exposure on the list covers it. Read around the message with `t3_thread_read` if it doesn't say which credential, how and where. Then:
  1. `python3 $S/exposures.py save --what "<the credential, by name, called what it is: a token, a key, a password>" --on <date> --how "<the command or step>" --where "<which transcripts, logs or files>" --thread "<the thread's link from t3_thread_read, as it is>" --model "<the model that printed it, such as Opus 5.6>" --machine <the machine the thread is on> --project <project folder> --entity "<name>:<TYPE>"` (canonical entity names). The link is the thread that ran the command, so the subagent's own when it was one: the user opens it to see what the agent was doing. The model is the one that was running then, not the one the thread uses now: in `t3_thread_read` (`runLimit: 50`), the `executedModel` (or `model`) of the run in `recentRuns` that covers the time it was printed. One exposure per credential, or per set that is replaced together. Add `--needs-user "<what, and why>"` when replacing it restarts a live service or needs the user's sign-in.
  2. Nudge the thread that exposed it, or its parent when it's a subagent, with the message below (class `exposed-credential`). Send it even when the thread is working, settled or at the nudge cap.
- **known**: it's about an exposure on the list. Update that one with `save --id <id>` if the message says something new (blanked, replaced, another copy). No second nudge, unless the thread stopped without doing its part.
- **none**: nobody exposed anything (a design discussion, a scan that found nothing, a credential stored in plain text where it belongs), or the credential is already worthless, such as a throwaway account that is deleted.

Record each: `whip.py record-report --thread <id> --upto <the time shown> --title "<title>" --verdict new|known|none --why "<one line>" --exposure <id>`. If `exposures.py` fails, don't record the report, so the next pass sees it again, and say so in your reply.

The nudge:

`[whip] You printed <what> (<how>), so it's in your transcript. It's on the list of exposures as <id>. Do this now, without printing the value again: 1. Blank the copies with python3 ~/.agents/skills/whip/scripts/blank.py (its header explains it): take the value from the transcript with --names or --pattern and --from, or from where it's stored with --stdin. grep -l finds the transcript without printing it. 2. If it's only a test, sandbox or dev credential, replace it as soon as nothing running depends on it, and check the old one is refused. If replacing it restarts a live service or needs the user's sign-in, leave it. 3. Record both with python3 ~/.agents/skills/whip/scripts/exposures.py save --id <id> --blanked "..." --replaced "..." (and --close once it's replaced, or --needs-user "..." with what's left and why). T3's database keeps a copy, so blanking alone doesn't close it.`

Post the list when the script says "The list of open exposures changed: post it". Send it to the thread the settings name (`exposures.thread` in `~/.config/allthatstack/whip.json`) with `t3_thread_send`, `mode: "queue"`: `[whip] The open list changed.` and then one line per open exposure from `exposures.py list`: what, since when, the link to the thread where it happened (as it is in the list), the model that printed it, what's left, and what the user has to do, with those that need the user first. That thread answers with a table whose columns `exposures.py list` prints, the link in its Where column and the model in its own. When nothing is open, say that. Then run `python3 $S/exposures.py posted`. Only the machine that has that thread is told to post.

## The nudge

Short, plain, specific, no questions. Start with `[whip]`. Name what to do and how to report:

- `[whip] Yes, go ahead: install build 5 and restart the TV. You don't need to ask before steps like this.`
- `[whip] Decide these yourself, with your own recommendations: rework #93, name it recur, T engine-wide first, refuse unknown keys. Then carry on.`
- `[whip] Look into the Hermes process now: what started it, whether it's still needed, and stop it if it's stale.`
- `[whip] You have the vault and the admin page, so do the Vaultwarden setup yourself.`
- `[whip] Keep going with the rest of the plan until it's done. Reply when it's finished or something truly needs the user.`

Never do the thread's work yourself, never message anyone else (the thread for the list of exposures is the one exception), and never change a thread's settings.
