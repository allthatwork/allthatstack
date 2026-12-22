"""Runs the reply check hook on test transcripts with the example rules, the way a harness runs it:
JSON on stdin, logs in a throwaway folder. Run with: python3 -m unittest discover -s tests"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SCRIPT = os.path.join(ROOT, "replycheck.py")
EXAMPLE = os.path.join(ROOT, "replycheck.example.json")
sys.path.insert(0, ROOT)

import replycheck  # noqa: E402

PROMPT = "Is the sync done?"

# One reply that breaks each of the four example rules, and one that breaks none.
HIT = """The sync is done and the tests pass.

The simplest fix is for you to run the migration on your end:

```sh
pnpm db:migrate
```

Still open:
- the dashboard card
- the export test

""" + " ".join(["More detail about the run."] * 25) + """

Want me to start the dashboard card next?"""

CLEAN = """Yes. The sync finished at 14:02 and all 41 tests pass.

I also started the dashboard card; its build is running and will land on dev in about ten minutes."""


def claude_transcript(path, prompt, reply):
    lines = [
        {"type": "user", "message": {"role": "user", "content": prompt}},
        {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "tool_use", "name": "Bash"}]}},
        {"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "content": "ok"}]}},
        {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": reply}]}},
    ]
    write_jsonl(path, lines)


def codex_transcript(path, prompt, reply):
    write_jsonl(path, [
        {"type": "event_msg", "payload": {"type": "user_message", "message": prompt}},
        {"type": "response_item", "payload": {"type": "message", "role": "assistant"}},
        {"type": "event_msg", "payload": {"type": "agent_message", "message": reply}},
    ])


def agy_transcript(path, prompt, reply):
    write_jsonl(path, [
        {"type": "USER_INPUT", "content": "<USER_REQUEST>\n%s\n</USER_REQUEST>" % prompt},
        {"type": "PLANNER_RESPONSE", "tool_calls": "[]"},
        {"type": "PLANNER_RESPONSE", "content": reply},
    ])


def write_jsonl(path, lines):
    with open(path, "w", encoding="utf-8") as f:
        for line in lines:
            f.write(json.dumps(line) + "\n")


class ReplyCheckTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.state = os.path.join(self.tmp, "state")
        self.addCleanup(shutil.rmtree, self.tmp)

    def hook(self, event, harness="claude-code", config=EXAMPLE, raw=None):
        env = dict(os.environ, ALLTHATSTACK_STATE_DIR=self.state)
        done = subprocess.run([sys.executable, SCRIPT, "hook", "--harness", harness, "--config", config],
                              input=raw if raw is not None else json.dumps(event), env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        self.assertEqual(done.returncode, 0)
        if done.stdout.strip():  # a send-back: one JSON answer for the harness, nothing else
            self.assertIn(set(json.loads(done.stdout)), ({"decision", "reason"}, {"send_back"}))
        self.assertEqual(done.stderr, "")
        return self.read("replycheck.log")

    def hook_out(self, event, harness="claude-code", config=None):
        """Run the hook with send_back rules and return what it printed (None for nothing)."""
        env = dict(os.environ, ALLTHATSTACK_STATE_DIR=self.state)
        done = subprocess.run([sys.executable, SCRIPT, "hook", "--harness", harness, "--config", config or self.send_back_config()],
                              input=json.dumps(event), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              universal_newlines=True)
        self.assertEqual((done.returncode, done.stderr), (0, ""))
        return json.loads(done.stdout) if done.stdout.strip() else None

    def send_back_config(self):
        with open(EXAMPLE, encoding="utf-8") as f:
            data = json.load(f)
        for rule in data["rules"]:
            rule.pop("send_back", None)
            if rule["name"] == "asks-permission":
                rule["send_back"] = "Do the obvious next step now."
        path = os.path.join(self.tmp, "send-back.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f)
        return path

    def test_send_back_blocks_the_stop_in_claude_code_and_codex(self):
        event = {"session_id": "b1", "last_assistant_message": "Built it. Want me to deploy it?", "prompt": "Build and deploy it."}
        for harness in ("claude-code", "codex"):
            self.assertEqual(self.hook_out(event, harness),
                             {"decision": "block", "reason": "[replycheck] Do the obvious next step now."})
        log = self.read("replycheck.log")
        self.assertTrue(log and all(hit["sent_back"] for hit in log))

    def test_send_back_for_agy_and_pi(self):
        event = {"conversationId": "a1", "last_assistant_message": "Done. Should I push it?", "terminationReason": "NO_TOOL_CALL"}
        self.assertEqual(self.hook_out(event, "agy"), {"decision": "continue", "reason": "[replycheck] Do the obvious next step now."})
        self.assertEqual(self.hook_out(event, "pi"), {"send_back": "[replycheck] Do the obvious next step now."})

    def test_send_back_only_once(self):
        reply = "Done. Should I push it?"
        self.assertIsNone(self.hook_out({"last_assistant_message": reply, "stop_hook_active": True}))
        self.assertIsNone(self.hook_out({"last_assistant_message": reply, "continuationActive": True}, "agy"))
        self.assertIsNone(self.hook_out({"last_assistant_message": reply, "terminationReason": "USER_CANCELED"}, "agy"))
        self.assertIsNone(self.hook_out({"last_assistant_message": reply, "prompt": "[replycheck] Do the obvious next step now."}, "pi"))
        log = self.read("replycheck.log")
        self.assertEqual(len(log), 4)
        self.assertFalse(any(hit["sent_back"] for hit in log))

    def test_example_sends_back_a_question_it_could_answer(self):
        reply = ("Each step is one PR.\n\n**Questions for you**\n"
                 "1. Rework this PR (my preference; I'll rebase it onto main first) or open a fresh one?\n"
                 "2. Name: I'd use `recur`. Fine, or do you prefer another?")
        out = self.hook_out({"last_assistant_message": reply, "prompt": "Take it on."}, config=EXAMPLE)
        self.assertTrue(out["reason"].startswith("[replycheck] You asked the user something you already have the answer to"))
        self.assertEqual({hit["rule"] for hit in self.read("replycheck.log")}, {"asks-what-it-knows"})

    def test_example_sends_back_a_ui_step_handed_to_the_user(self):
        reply = ("Everything is installed except one schedule that only you can create.\n\n"
                 "**To finish the Air, in T3 there:** add a scheduled task titled \"Whip\" in the allthatwork project.")
        out = self.hook_out({"last_assistant_message": reply, "prompt": "Set it up on both Macs."}, config=EXAMPLE)
        self.assertTrue(out["reason"].startswith("[replycheck] You handed the user a step."))

    def test_rules_without_send_back_only_log(self):
        self.assertIsNone(self.hook_out({"last_assistant_message": "Still open:\n- the export test"}))
        self.assertEqual([hit["rule"] for hit in self.read("replycheck.log")], ["leaves-work-open"])

    def read(self, name):
        path = os.path.join(self.state, name)
        if not os.path.exists(path):
            return []
        with open(path, encoding="utf-8") as f:
            return [json.loads(line) for line in f]

    def transcript(self, write, reply, prompt=PROMPT):
        path = os.path.join(self.tmp, "transcript.jsonl")
        write(path, prompt, reply)
        return path

    def rules_hit(self, log):
        return sorted({hit["rule"] for hit in log})

    def test_claude_code_hit_transcript_logs_all_four_rules(self):
        path = self.transcript(claude_transcript, HIT)
        log = self.hook({"session_id": "s1", "transcript_path": path, "cwd": "/w", "hook_event_name": "Stop"})
        self.assertEqual(self.rules_hit(log), ["asks-permission", "hands-work-back", "leaves-work-open", "long-reply"])
        for hit in log:
            self.assertEqual((hit["harness"], hit["session"], hit["cwd"]), ("claude-code", "s1", "/w"))
            self.assertTrue(hit["time"] and hit["line"])
        lines = {hit["rule"]: hit["line"] for hit in log}
        self.assertEqual(lines["asks-permission"], "Want me to start the dashboard card next?")
        self.assertEqual(lines["leaves-work-open"], "Still open:")
        self.assertIn("after a 4-word prompt", lines["long-reply"])

    def test_claude_code_clean_transcript_logs_nothing(self):
        path = self.transcript(claude_transcript, CLEAN)
        self.assertEqual(self.hook({"session_id": "s2", "transcript_path": path}), [])
        self.assertEqual(self.read("replycheck-errors.log"), [])

    def test_last_assistant_message_wins_over_the_transcript(self):
        path = self.transcript(claude_transcript, CLEAN)
        log = self.hook({"session_id": "s3", "transcript_path": path,
                         "last_assistant_message": "Done. Should I push it?"})
        self.assertEqual(self.rules_hit(log), ["asks-permission"])

    def test_codex_transcript(self):
        path = self.transcript(codex_transcript, HIT)
        log = self.hook({"session_id": "c1", "transcript_path": path}, harness="codex")
        self.assertEqual(self.rules_hit(log), ["asks-permission", "hands-work-back", "leaves-work-open", "long-reply"])
        self.assertEqual(self.hook({"session_id": "c2", "transcript_path": self.transcript(codex_transcript, CLEAN)},
                                   harness="codex"), log)

    def test_agy_transcript(self):
        path = self.transcript(agy_transcript, HIT)
        log = self.hook({"conversationId": "a1", "transcriptPath": path, "lastUserInput": PROMPT}, harness="agy")
        self.assertEqual(self.rules_hit(log), ["asks-permission", "hands-work-back", "leaves-work-open", "long-reply"])
        self.assertEqual({hit["session"] for hit in log}, {"a1"})

    def test_code_blocks_are_not_prose(self):
        reply = "Done.\n\n```sh\n# you will need to run this\nshould I = 1?\n```"
        self.assertEqual(self.hook({"last_assistant_message": reply}), [])

    def test_question_early_in_a_long_reply_is_not_a_closing_question(self):
        reply = "Should I have used the other flag? No, the default is right.\n\nThe build passed.\nIt's on dev.\nDone."
        self.assertEqual(self.hook({"last_assistant_message": reply}), [])

    def test_long_reply_after_a_long_prompt_only_counts_the_overall_limit(self):
        reply = " ".join(["word"] * 200)
        self.assertEqual(self.hook({"last_assistant_message": reply, "prompt": " ".join(["ask"] * 40)}), [])
        self.assertEqual(self.rules_hit(self.hook({"last_assistant_message": reply, "prompt": "ok?"})), ["long-reply"])

    def test_prompt_from_another_agent_is_skipped(self):
        prompt = "[T3 Code: the agent in T3 thread \"x\" sent this message, not the user.]\n\nBuild it."
        path = self.transcript(claude_transcript, HIT, prompt=prompt)
        self.assertEqual(self.hook({"session_id": "k1", "transcript_path": path}), [])
        self.assertEqual(self.hook({"session_id": "k2", "last_assistant_message": HIT, "prompt": prompt}), [])

    def test_bad_input_never_fails_the_turn(self):
        self.assertEqual(self.hook(None, raw="not json"), [])
        self.assertEqual(self.hook(None, raw=""), [])
        self.assertEqual(self.hook({"transcript_path": os.path.join(self.tmp, "missing.jsonl")}), [])
        errors = self.read("replycheck-errors.log")
        self.assertEqual(len(errors), 1)
        self.assertIn("transcript", errors[0]["error"])

    def test_bad_config_goes_to_the_error_log(self):
        bad = os.path.join(self.tmp, "bad.json")
        with open(bad, "w") as f:
            f.write('{"rules": [{"name": "x", "patterns": ["("]}]}')
        self.assertEqual(self.hook({"last_assistant_message": "Should I?"}, config=bad), [])
        self.assertIn("bad pattern", self.read("replycheck-errors.log")[0]["error"])

    def test_missing_config_means_no_rules(self):
        self.assertEqual(self.hook({"last_assistant_message": "Should I?"}, config=os.path.join(self.tmp, "none.json")), [])
        self.assertEqual(self.read("replycheck-errors.log"), [])

    def test_check_and_report_commands(self):
        reply = os.path.join(self.tmp, "reply.md")
        with open(reply, "w") as f:
            f.write(HIT)
        env = dict(os.environ, ALLTHATSTACK_STATE_DIR=self.state)
        run = lambda *a: subprocess.run([sys.executable, SCRIPT] + list(a), env=env, stdout=subprocess.PIPE,
                                        universal_newlines=True)
        done = run("check", reply, "--config", EXAMPLE, "--prompt", PROMPT)
        self.assertEqual(done.returncode, 1)
        self.assertIn("asks-permission: Want me to start the dashboard card next?", done.stdout)
        self.assertEqual(run("report").stdout.strip(), "No hits in the last 7 days.")
        self.hook({"session_id": "r1", "last_assistant_message": "Should I push?"})
        self.assertIn("asks-permission  1  1", run("report").stdout)

    # False hits from the first week of send-backs (2026-12-06 to 12-12), each next to a true hit
    # the same rule still catches.
    def example_hits(self, reply):
        return [rule for rule, _ in replycheck.check(reply, replycheck.load_rules(EXAMPLE), "Go on.")]

    def test_quoted_trigger_phrases_dont_count(self):
        self.assertEqual(self.example_hits(
            'The check fired on my own quotes of the old hand-back ("To finish the Air: add it", "only you can create").'), [])
        self.assertEqual(self.example_hits("Only you can create the schedule."), ["hands-work-back"])

    def test_a_draft_for_someone_else_isnt_a_hand_back(self):
        self.assertEqual(self.example_hits("It would help to know where things stand on your side."), [])

    def test_asking_with_the_reason_it_is_the_users_call(self):
        for reply in ("Say the word and I'll post it as a new issue on their repo.",
                      "Your call because it gives up the loop for now: say go and I'll switch it.",
                      "Step 2 takes the server down for the timed runs. Say go and I'll start both.",
                      "Should I put it on the TV now? I'm asking because it changes how your main TV looks."):
            self.assertEqual(self.example_hits(reply), [], reply)
        self.assertEqual(self.example_hits("Should I remove the leftover container?"), ["asks-permission"])

    def test_someone_elses_open_pr_isnt_open_work(self):
        for reply in ("It also kept the card worktree, whose PR #85 is still open.",
                      "Still open: image input, PRs #114/#115, which he says he's reviewing next.",
                      "Still open, all waiting on others:\n- the review",
                      "- **What's left:** 20 problems, mostly medium.",
                      "I haven't started it: it's new engine work and you haven't said go."):
            self.assertEqual(self.example_hits(reply), [], reply)
        for reply in ("**Not done:**\n- the export test", "**What's left:**\n- the export test",
                      "The one thing still open is item 4.", "I haven't started the GPU check."):
            self.assertEqual(self.example_hits(reply), ["leaves-work-open"], reply)

    def test_questions_before_starting_are_checked(self):
        reply = ("Three questions before I start:\n"
                 "1. **Editor:** I'd ship v1 with widgets set in the theme config, no rebuild needed. OK?")
        self.assertEqual(self.example_hits(reply), ["asks-what-it-knows", "asks-what-it-knows"])

    def test_bad_unless_pattern_is_a_config_error(self):
        bad = os.path.join(self.tmp, "bad.json")
        with open(bad, "w") as f:
            f.write('{"rules": [{"name": "x", "patterns": ["a"], "unless": ["("]}]}')
        with self.assertRaises(replycheck.ConfigError):
            replycheck.load_rules(bad)

    def test_example_rules_load(self):
        self.assertEqual([r["name"] for r in replycheck.load_rules(EXAMPLE)],
                         ["asks-permission", "asks-what-it-knows", "hands-work-back", "long-reply", "leaves-work-open",
                          "unwoken-wait", "ends-mid-step"])

    # when_idle: a reply that waits is only a mistake when nothing will wake the agent.
    WAIT = "The export is building. I'll check it in 45 minutes."
    IDLE = {"background_tasks": [], "session_crons": []}

    def wait_config(self):
        path = os.path.join(self.tmp, "wait.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"rules": [
                {"name": "wait", "when_idle": True, "patterns": ["\\bI'll check\\b"], "send_back": "Finish it now."},
                {"name": "ask", "patterns": ["\\bshould I\\b"], "send_back": "Do it."}]}, f)
        return path

    def test_wait_with_nothing_running_hits_and_sends_back(self):
        out = self.hook_out(dict(self.IDLE, last_assistant_message=self.WAIT), config=self.wait_config())
        self.assertEqual(out, {"decision": "block", "reason": "[replycheck] Finish it now."})
        hit, = self.read("replycheck.log")
        self.assertEqual((hit["rule"], hit["idle"], hit["sent_back"]), ("wait", True, True))

    def test_the_same_wait_with_running_work_is_no_hit(self):
        for running in ({"background_tasks": [{"id": "b1", "status": "running"}], "session_crons": []},
                        {"background_tasks": [], "session_crons": [{"id": "c1"}]},
                        {"background_tasks": [{"id": "b1", "status": "running"}]}):
            self.assertIsNone(self.hook_out(dict(running, last_assistant_message=self.WAIT), config=self.wait_config()))
        self.assertEqual(self.read("replycheck.log"), [])

    def test_wait_only_logs_when_the_harness_says_nothing_about_running_work(self):
        events = [{}, {"background_tasks": []}, {"background_tasks": None, "session_crons": None}]
        for harness, event in zip(("codex", "agy", "pi"), events):
            self.assertIsNone(self.hook_out(dict(event, last_assistant_message=self.WAIT), harness, self.wait_config()))
        log = self.read("replycheck.log")
        self.assertEqual([(hit["rule"], hit["idle"], hit["sent_back"]) for hit in log], [("wait", None, False)] * 3)

    def test_unknown_running_work_doesnt_hold_back_other_rules(self):
        out = self.hook_out({"last_assistant_message": self.WAIT + " Should I push it?"}, config=self.wait_config())
        self.assertEqual(out["reason"], "[replycheck] Do it.")
        log = {hit["rule"]: hit for hit in self.read("replycheck.log")}
        self.assertEqual((log["wait"]["sent_back"], log["ask"]["sent_back"]), (False, True))
        self.assertNotIn("idle", log["ask"])

    # last_line: the reply's real last line, code blocks included.
    def test_a_last_line_ending_in_a_colon_hits(self):
        for reply in ("The note is ready, saving it:", "Done with the first half.\n\n**Saving it:**\n", "Reading the file..."):
            self.assertEqual(self.example_hits(reply), ["ends-mid-step"], reply)

    def test_a_colon_before_a_code_block_is_fine(self):
        self.assertEqual(self.example_hits("Updated draft:\n\n```\nHello there, thanks for the report.\n```"), [])
        self.assertEqual(self.example_hits('The heading now says: "Saved"'), [])
        self.assertEqual(self.example_hits("Three steps:\n- one\n- two"), [])

    def test_bad_option_values_are_config_errors(self):
        for extra in ({"when_idle": "yes"}, {"last_line": 1}, {"last_line": True, "last_lines": 3}):
            bad = os.path.join(self.tmp, "bad.json")
            with open(bad, "w") as f:
                json.dump({"rules": [dict({"name": "x", "patterns": ["a"]}, **extra)]}, f)
            with self.assertRaises(replycheck.ConfigError):
                replycheck.load_rules(bad)


if __name__ == "__main__":
    unittest.main()
