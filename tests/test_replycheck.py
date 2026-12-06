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
        self.assertEqual(done.stdout, "", "the hook must say nothing to the agent")
        self.assertEqual(done.stderr, "")
        return self.read("replycheck.log")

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

    def test_example_rules_load(self):
        self.assertEqual([r["name"] for r in replycheck.load_rules(EXAMPLE)],
                         ["asks-permission", "hands-work-back", "long-reply", "leaves-work-open"])


if __name__ == "__main__":
    unittest.main()
