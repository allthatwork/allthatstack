"""Runs exposures.py against a small fake Hindsight in a throwaway home folder.
Run with: python3 -m unittest discover -s tests"""

import http.server
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(os.path.dirname(HERE), "skills", "whip", "scripts", "exposures.py")


class FakeHindsight(http.server.BaseHTTPRequestHandler):
    notes = {}

    def answer(self, body):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())

    def do_GET(self):
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        items = [n for n in self.notes.values() if q["tags"][0] in n["tags"]]
        self.answer({"items": items[int(q["offset"][0]):][:int(q["limit"][0])]})

    def do_POST(self):
        assert self.headers["Authorization"] == "Bearer test-key"
        for item in json.loads(self.rfile.read(int(self.headers["Content-Length"])))["items"]:
            self.notes[item["document_id"]] = {"id": "m-" + item["document_id"], "document_id": item["document_id"],
                                               "text": item["content"], "tags": item["tags"], "chunk_id": "0"}
        self.answer({"ok": True})

    def log_message(self, *_):
        pass


def fake_hindsight(test, home, thread="list-thread"):
    """A fake Hindsight, and the settings that point at it. Returns its notes."""
    handler = type("Handler", (FakeHindsight,), {"notes": {}})
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    test.addCleanup(server.server_close)
    test.addCleanup(server.shutdown)
    os.makedirs(os.path.join(home, ".config", "allthatstack"), exist_ok=True)
    with open(os.path.join(home, "hindsight.json"), "w") as f:
        json.dump({"apiUrl": "http://127.0.0.1:%d" % server.server_address[1], "apiToken": "test-key"}, f)
    with open(os.path.join(home, ".config", "allthatstack", "whip.json"), "w") as f:
        json.dump({"exposures": {"hindsight": {"credentials": "~/hindsight.json", "bank": "b"}, "thread": thread}}, f)
    return handler.notes


LINK = "[Ops](t3-thread://v2/70362b97-0302-4936-8750-63266ed3d42b/3f2b8c1e-5d6a-4b7c-8e9f-0a1b2c3d4e5f)"


class ExposuresTest(unittest.TestCase):
    def setUp(self):
        self.home = os.path.realpath(tempfile.mkdtemp(prefix="exposures-test-"))
        self.addCleanup(shutil.rmtree, self.home)
        self.notes = fake_hindsight(self, self.home)

    def run_it(self, *args, code=0):
        r = subprocess.run([sys.executable, SCRIPT] + list(args), env=dict(os.environ, HOME=self.home), stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, universal_newlines=True)
        self.assertEqual(r.returncode, code, r.stdout)
        return r.stdout

    def save(self, *args, code=0):
        if "--thread" not in args:
            args += ("--thread", LINK)
        if "--model" not in args:
            args += ("--model", "Opus 5.6")
        return self.run_it("save", "--machine", "mini", "--project", "demo", "--agent", "claude-code", *args, code=code)

    def test_adds_changes_and_closes_one_note(self):
        self.save("--what", "Gateway master key", "--on", "2026-12-21", "--how", "a process listing", "--where", "the session transcript",
                  "--thread", LINK, "--needs-user", "OK the restart", "--entity", "LiteLLM:SERVICE")
        (doc, note), = self.notes.items()
        self.assertEqual(doc, "exposed-credential-gateway-master-key-2026-12-21")
        self.assertRegex(note["text"], r"^\[machine: mini \| agent: claude-code \| project: demo \| \d{4}-\d\d-\d\d\]\n")
        self.assertTrue(note["text"].endswith("\nExposure: open"))
        out = self.run_it("list")
        self.assertIn("**needs the user:** OK the restart", out)
        self.assertIn("RESULT: 1 open, 1 need the user, changed since it was last posted", out)

        self.run_it("save", "--id", doc, "--blanked", "yes, 3 files")
        self.assertIn("How: a process listing", self.notes[doc]["text"])
        self.assertIn("Blanked: yes, 3 files", self.notes[doc]["text"])

        self.run_it("save", "--id", doc, "--replaced", "yes, 2026-12-22, the old key gets a 401", "--close")
        self.assertEqual(len(self.notes), 1)
        self.assertTrue(self.notes[doc]["text"].endswith("\nExposure: closed"))
        self.assertNotIn("Needs the user", self.notes[doc]["text"])
        self.assertIn("RESULT: 0 open", self.run_it("list"))
        self.assertIn("(closed)", self.run_it("list", "--all"))

    def test_only_a_replaced_credential_closes(self):
        self.save("--what", "Sandbox password", "--on", "2026-12-18")
        doc = next(iter(self.notes))
        for replaced in ([], ["--replaced", "no"], ["--replaced", "yes"], ["--blanked", "yes, everywhere"]):
            self.assertIn("closes only when it's replaced", self.run_it("save", "--id", doc, "--close", *replaced, code=1))
        self.assertTrue(self.notes[doc]["text"].endswith("open"))
        self.run_it("save", "--id", doc, "--replaced", "not needed, the account is deleted", "--close")

    def test_refuses_text_that_holds_a_value(self):
        token = "Zx9" + "kQ2vLm7TpR4sWd8YbNc3Hf6J"
        for text in ("the key " + token, "sk-" + "ant-abcdefghijklmnop", "postgres://app:" + "hunter2@db/x", "APP_KEY=" + token):
            out = self.save("--what", "A key", "--where", text, code=1)
            self.assertIn("looks like it holds a credential", out)
            self.assertNotIn(text, out)
        self.assertEqual(self.notes, {})

    def test_accepts_paths_thread_ids_and_names(self):
        self.save("--what", "CLAUDE_CODE_OAUTH_TOKEN and ATW_SANDBOX_ENCRYPTION_SECRET", "--where",
                  "~/.claude/projects/-Users-me-app/0051648f-3ffe-4595-9ef0-2b12c04bfef2.jsonl and T3 Code's database",
                  "--thread", "[Build #226: a fix](t3-thread://v2/70362b97-0302-4936-8750-63266ed3d42b/thread:delegated-task:command%3Amcp%3A7b4dd55b-edff%3Adelegate-task%3Ab226-1)")
        self.assertEqual(len(self.notes), 1)

    def test_a_new_one_needs_the_link_to_its_thread(self):
        for thread in ("", "Ops (3f2b8c1e-5d6a-4b7c-8e9f-0a1b2c3d4e5f)", "no T3 thread"):
            self.assertIn("--thread is the link", self.save("--what", "A key", "--thread", thread, code=1))
        self.assertEqual(self.notes, {})
        self.save("--what", "A key")
        doc = next(iter(self.notes))
        self.assertIn("--thread is the link", self.run_it("save", "--id", doc, "--thread", "Ops", code=1))
        out = self.run_it("list")
        self.assertIn("- thread: " + LINK, out)
        self.assertIn("What was exposed | When | Where", out)
        self.save("--what", "Another key", "--thread", "no T3 thread, a claude session in Terminal")

    def test_a_new_one_needs_the_model_that_printed_it(self):
        for model in ("", "unknown", "claude", "Opus"):
            self.assertIn("--model is the model", self.save("--what", "A key", "--model", model, code=1))
        self.assertEqual(self.notes, {})
        for n, model in enumerate(("Opus 5.6", "GPT-6.3 Astra", "Qwen4-35B-A3B", "Fable 5.2, then Opus 5.6", "unknown, the run is gone")):
            self.save("--what", "Key %d" % n, "--model", model)
        out = self.run_it("list")
        self.assertIn("- model: GPT-6.3 Astra", out)
        self.assertIn("| Model (the one that printed it) |", out)
        self.assertIn("--model is the model", self.run_it("save", "--id", next(iter(self.notes)), "--model", "Opus", code=1))

    def test_an_older_note_without_a_link_can_still_change(self):
        self.save("--what", "A key")
        doc = next(iter(self.notes))
        self.notes[doc]["text"] = self.notes[doc]["text"].replace("Thread: " + LINK, "Thread: Ops")
        self.run_it("save", "--id", doc, "--blanked", "yes, 1 file")
        self.assertIn("Thread: Ops", self.notes[doc]["text"])

    def test_the_same_exposure_is_not_added_twice(self):
        self.save("--what", "Gateway master key", "--on", "2026-12-21")
        self.assertIn("on the list already", self.save("--what", "Gateway master key", "--on", "2026-12-21", code=1))

    def test_posted_until_the_list_changes(self):
        self.assertIn("0 open, 0 need the user, no change", self.run_it("list"))
        self.save("--what", "Gateway master key", "--on", "2026-12-21")
        self.assertIn("changed since", self.run_it("list"))
        self.run_it("posted")
        self.assertIn("no change", self.run_it("list"))
        self.run_it("save", "--id", next(iter(self.notes)), "--replaced", "yes, checked today", "--close")
        self.assertIn("0 open, 0 need the user, changed since", self.run_it("list"))

    def test_says_when_it_cannot_read_the_list(self):
        with open(os.path.join(self.home, "hindsight.json"), "w") as f:
            json.dump({"apiUrl": "http://127.0.0.1:9", "apiToken": "test-key"}, f)
        out = self.run_it("list", code=1)
        self.assertRegex(out, re.compile(r"RESULT: failed \(can't reach Hindsight"))
        self.assertNotIn("test-key", out)


if __name__ == "__main__":
    unittest.main()
