---
name: correction-sweep
description: Weekly sweep of the user's corrections saved in Hindsight. Reads the notes marked "Enforced by: nothing yet" across every project, groups them into classes of the same mistake, and files one card with each class that happened twice and the check proposed for it. Files a card and changes nothing else. Usually run by a weekly schedule. Use when asked to run the correction sweep or to find which corrections still need a check.
---

# Correction sweep

Corrections land in Hindsight as notes, and every correction note ends with `Enforced by: <check, hook or script>` or `Enforced by: nothing yet`. Prose holds nothing: a mistake that has happened twice should become a check. This sweep finds those and files them as one card. It also reads the whip loop's nudges (allthatstack's `whip` skill, where it runs): each one is a turn an agent ended for no good reason.

Settings: `~/.config/allthatstack/correction-sweep.json` (start from `correction-sweep.example.json` in this folder): the Hindsight bank and credentials file, the repo the card goes to, an optional project board with the fields to set, and a footer line.

## Hard rules

- Read and report only. File at most one card per run. Never edit a Hindsight note, a rule file, a hook, `replycheck.json` or any config, and never build a check yourself: the card is where that work gets decided. The one exception is a rule on trial, after the user's yes (step 2).
- Only the notes and whip nudges the script lists count. Don't add notes from recall, memory files or your own knowledge.
- If the script fails, don't work around it (no hand-filed card). Report the error.
- Never print the Hindsight API key; the script reads it itself.

## Steps

1. `python3 ~/.agents/skills/correction-sweep/scripts/correction-sweep.py list`. It prints every note marked `nothing yet` (plus notes of the kinds in `unmarked_kinds` that have no `Enforced by:` line at all) that no earlier sweep card reported, or that changed since, with its id, project and date. Then it lists the whip nudges no earlier card reported, grouped by why the agent stopped. It ends with `RESULT: ...`.
2. Rules on trial, on every run, also when there is nothing to file: look in `~/.config/allthatstack/replycheck.json` for rules whose `trial_until` date is today or in the 6 days before. Such a rule has only logged so far, and its week is up. If there are any, run `python3 ~/.agents/sources/allthatstack/replycheck.py report --days 7`, read 20 hits of each of those rules in `~/.local/state/allthatstack/replycheck.log` (all of them when there are fewer; skip hits from test sessions), and count how many were real mistakes. Then ask the user once, at the end of your reply and with the counts per rule: which of them should start sending the agent back, with your recommendation for each ("I'm asking because sending agents back needs your OK"). Leave the thread visible. Change the rules only after a yes in that thread: move `send_back_later` to `send_back` and drop `trial_until`; on a no, only drop `trial_until`.
3. `RESULT: nothing to file`, and nothing to ask from step 2: reply in one line with that and the counts the script printed. In T3 Code, then settle this thread as your last step: `t3_thread_organize` with `action: "settle"` and no `threadId` (load it with ToolSearch first). Never archive your own thread: that stops the run mid-turn and T3 records the schedule run as failed; settling applies when the turn ends. Done.
4. Otherwise group the listed notes into classes. A class is one kind of mistake, whatever the project or wording (for example "asks permission for an obvious next step"). Count occurrences as separate dated incidents: each note is one, and a note that quotes the user on two dates counts twice. Keep only classes with two or more occurrences. Notes left in a class of one stay unreported (the next sweep sees them again). Each whip nudge is one occurrence too: a whip group with two or more nudges is a class, and so is a whip group that matches a class of notes (add them up).
5. For each class, propose one check at the highest level that works, and say where it lives:
   - something in the agent's final reply: a rule in `~/.config/allthatstack/replycheck.json` (allthatstack's `replycheck.py`), with the patterns, and a `send_back` message when the agent should be sent straight back to work (most whip classes); or new patterns for a rule that exists but missed these replies;
   - a command or tool call the agent shouldn't run: a PreToolUse hook that refuses it, with the reason in its message;
   - code or files in a repo: a lint, test or script in that repo's checks, whose error names the fix;
   - a rule that needs judgment: say so, and keep it as prose.
6. Write the card body to a file in your scratchpad, in plain short English (no em dashes, never hard-wrapped):
   - `## Problem`: one or two lines.
   - `## Classes`: per class, a heading with the name and the occurrence count, the dated quotes behind it, the note titles and ids (and the whip nudges' dates, threads and quoted stops), and `Proposed check:` with where it lives and what it matches.
   - `## Done looks like`: per class, the check exists, fails (or logs) on the past mistake, and its notes are re-saved with `Enforced by:` naming it.
   - `## Don't touch`: Hindsight's server, bank and plugin settings; other people's hooks; turning a report-only check into a blocking one.
   - The script adds the footer from the settings; don't write one.
7. File it: `python3 ~/.agents/skills/correction-sweep/scripts/correction-sweep.py file --title "Corrections to turn into checks, <YYYY-MM-DD>" --body <file> --notes <id,id,...>` with the ids of every note in the classes you kept, and `--whip` when the card reports whip nudges (it marks every listed nudge reported). Add `--dry-run` first if unsure. It files the issue, puts it on the board with the fields the settings name, and records the notes in `~/.local/state/allthatstack/correction-sweep.json` so the next sweep skips them.
8. Reply in two or three lines: the card link, and each class with its count. Leave the thread visible.
