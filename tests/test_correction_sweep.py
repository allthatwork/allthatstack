"""Runs the correction sweep's script against a fake Hindsight server and a fake gh, with a throwaway
home folder. No network beyond localhost. Run with: python3 -m unittest discover -s tests"""

import http.server
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SCRIPT = os.path.join(ROOT, "skills", "correction-sweep", "scripts", "correction-sweep.py")
EXAMPLE = os.path.join(ROOT, "skills", "correction-sweep", "correction-sweep.example.json")
TOKEN = "test-token-not-a-secret"

NOTES = [
    {"id": "m1", "document_id": "asks-twice", "metadata": {"title": "Asks twice", "kind": "rule"},
     "text": "[machine: mini | agent: claude-code | project: demo | 2026-12-01]\nDon't ask twice.\nEnforced by: nothing yet"},
    {"id": "m2", "document_id": "old-rule", "metadata": {"title": "Old rule", "kind": "rule"},
     "text": "[machine: air | agent: codex | project: demo | 2026-11-01]\nAn old rule with no line."},
    {"id": "m3", "document_id": "checked", "metadata": {"title": "Checked", "kind": "rule"},
     "text": "A rule with a check.\nEnforced by: replycheck asks-permission"},
    {"id": "m4", "document_id": "fact", "metadata": {"title": "A fact", "kind": "fact"},
     "text": "The server has 128 GB."},
]

# gh stand-in: logs its arguments (one JSON list per call), answers issue create with a URL and
# project item-add with an item id.
FAKE_GH = """#!%s
import json, os, sys
with open(os.environ["GH_LOG"], "a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\\n")
if sys.argv[1:3] == ["issue", "create"]:
    print("https://github.com/me/planning/issues/7")
elif sys.argv[1:3] == ["project", "item-add"]:
    print(json.dumps({"id": "ITEM_1"}))
""" % sys.executable


class FakeHindsight(http.server.BaseHTTPRequestHandler):

    def do_GET(self):
        if self.headers.get("Authorization") != "Bearer " + TOKEN or not self.path.startswith("/v1/default/banks/my-bank/memories/list"):
            self.send_response(401)
            self.end_headers()
            return
        body = json.dumps({"items": NOTES}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class SweepTest(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="correction-sweep-test-"))
        self.addCleanup(shutil.rmtree, self.tmp)
        self.server = http.server.HTTPServer(("127.0.0.1", 0), FakeHindsight)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.home = os.path.join(self.tmp, "home")
        os.makedirs(os.path.join(self.home, ".hindsight"))
        with open(os.path.join(self.home, ".hindsight", "coding-agent.json"), "w") as f:
            json.dump({"apiUrl": "http://127.0.0.1:%d" % self.server.server_port, "apiToken": TOKEN}, f)
        bin_dir = os.path.join(self.tmp, "bin")
        os.makedirs(bin_dir)
        with open(os.path.join(bin_dir, "gh"), "w") as f:
            f.write(FAKE_GH)
        os.chmod(os.path.join(bin_dir, "gh"), 0o755)
        self.gh_log = os.path.join(self.tmp, "gh.log")
        self.env = dict(os.environ, HOME=self.home, GH_LOG=self.gh_log, PATH=bin_dir + os.pathsep + os.environ["PATH"])
        with open(EXAMPLE) as f:
            self.cfg = json.load(f)
        self.cfg["unmarked_kinds"] = ["rule"]
        self.write_cfg()
        self.body = os.path.join(self.tmp, "card.md")
        with open(self.body, "w") as f:
            f.write("## Problem\n\nTwo notes.\n")

    def write_cfg(self):
        path = os.path.join(self.home, ".config", "allthatstack", "correction-sweep.json")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            json.dump(self.cfg, f)

    def run_script(self, *args):
        r = subprocess.run([sys.executable, SCRIPT] + list(args), env=self.env, stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, universal_newlines=True)
        return r.returncode, r.stdout, r.stderr

    def gh_calls(self):
        if not os.path.exists(self.gh_log):
            return []
        with open(self.gh_log) as f:
            return [" ".join(json.loads(line)) for line in f]

    def test_list_shows_nothing_yet_and_unmarked_kinds(self):
        code, out, err = self.run_script("list")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("`asks-twice`", out)
        self.assertIn("`old-rule`", out)
        self.assertNotIn("`checked`", out)
        self.assertNotIn("`fact`", out)
        self.assertIn("- from: demo, mini, 2026-12-01", out)
        self.assertIn("with no `Enforced by:` line: 1", out)
        self.assertTrue(out.rstrip().endswith("RESULT: 2 notes and 0 whip nudges to group"))
        self.assertNotIn(TOKEN, out)

    def test_without_unmarked_kinds_only_nothing_yet_counts(self):
        self.cfg["unmarked_kinds"] = []
        self.write_cfg()
        out = self.run_script("list")[1]
        self.assertIn("`asks-twice`", out)
        self.assertNotIn("`old-rule`", out)

    def test_file_then_list_has_nothing_new(self):
        code, out, _ = self.run_script("file", "--title", "Corrections", "--body", self.body, "--notes", "asks-twice,old-rule")
        self.assertEqual(code, 0)
        self.assertTrue(out.rstrip().endswith("RESULT: filed https://github.com/me/planning/issues/7"))
        calls = self.gh_calls()
        self.assertTrue(calls[0].startswith("issue create --repo me/planning --title Corrections --body ## Problem"))
        self.assertIn("Filed by the weekly correction sweep", calls[0])
        self.assertTrue(calls[1].startswith("project item-add 1 --owner me --url https://github.com/me/planning/issues/7"))
        self.assertIn("--field-id PVTSSF_xxxxxxxxxxxxxxxxxxxxxxxx --single-select-option-id 0000000a", calls[2])
        with open(os.path.join(self.home, ".local", "state", "allthatstack", "correction-sweep.json")) as f:
            self.assertEqual(sorted(json.load(f)["reported"]), ["asks-twice", "old-rule"])
        out = self.run_script("list")[1]
        self.assertTrue(out.rstrip().endswith("RESULT: nothing to file (no new notes without a check, no new whip nudges)"))
        self.assertIn("`asks-twice`", self.run_script("list", "--all")[1])

    def test_changed_note_comes_back(self):
        self.run_script("file", "--title", "T", "--body", self.body, "--notes", "asks-twice")
        NOTES[0]["text"] += "\nAgain on 2026-12-03."
        self.addCleanup(lambda: NOTES[0].update(text=NOTES[0]["text"].replace("\nAgain on 2026-12-03.", "")))
        out = self.run_script("list")[1]
        self.assertIn("earlier card: https://github.com/me/planning/issues/7 (the note changed since)", out)

    def test_plain_issue_without_a_project(self):
        del self.cfg["card"]["project"]
        self.write_cfg()
        self.assertEqual(self.run_script("file", "--title", "T", "--body", self.body, "--notes", "old-rule")[0], 0)
        self.assertEqual(len(self.gh_calls()), 1)

    def test_dry_run_files_nothing(self):
        code, out, _ = self.run_script("file", "--title", "T", "--body", self.body, "--notes", "old-rule", "--dry-run")
        self.assertEqual(code, 0)
        self.assertTrue(out.rstrip().endswith("RESULT: dry run"))
        self.assertEqual(self.gh_calls(), [])
        self.assertFalse(os.path.exists(os.path.join(self.home, ".local", "state", "allthatstack")))

    def test_unknown_note_is_refused(self):
        code, out, _ = self.run_script("file", "--title", "T", "--body", self.body, "--notes", "nope")
        self.assertEqual(code, 1)
        self.assertTrue(out.rstrip().endswith("RESULT: failed (unknown note ids)"))
        self.assertEqual(self.gh_calls(), [])

    def test_missing_settings_fail_cleanly(self):
        os.remove(os.path.join(self.home, ".config", "allthatstack", "correction-sweep.json"))
        code, out, _ = self.run_script("list")
        self.assertEqual(code, 1)
        self.assertTrue(out.rstrip().endswith("RESULT: failed (settings)"))

    def write_whip_log(self, entries):
        path = os.path.join(self.home, ".local", "state", "allthatstack", "whip.log")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a") as f:
            for e in entries:
                f.write(json.dumps(e) + "\n")

    def test_whip_nudges_are_listed_and_marked_reported(self):
        self.write_whip_log([
            {"at": "2026-12-06T20:00:00.000Z", "thread": "t1", "title": "Pipeline", "verdict": "nudge",
             "class": "asks-what-it-knows", "why": "asked rework or new PR, its own pick was rework"},
            {"at": "2026-12-06T21:00:00.000Z", "thread": "t2", "title": "TV", "verdict": "nudge",
             "class": "asks-what-it-knows", "why": "asked which build, named its pick"},
            {"at": "2026-12-06T21:30:00.000Z", "thread": "t3", "title": "Done", "verdict": "leave", "class": "none", "why": "report"},
        ])
        out = self.run_script("list")[1]
        self.assertIn("## asks-what-it-knows (2)", out)
        self.assertIn("- 2026-12-06, TV: asked which build, named its pick", out)
        self.assertNotIn("Done", out.split("# Stops the whip nudged")[1])
        self.assertTrue(out.rstrip().endswith("RESULT: 2 notes and 2 whip nudges to group"))
        code, out, _ = self.run_script("file", "--title", "T", "--body", self.body, "--whip")
        self.assertEqual(code, 0)
        self.assertNotIn("# Stops the whip nudged", self.run_script("list")[1])
        self.write_whip_log([{"at": "2026-12-07T01:00:00.000Z", "thread": "t4", "title": "New", "verdict": "nudge",
                              "class": "didnt-check", "why": "said it hadn't looked into it"}])
        self.assertIn("## didnt-check (1)", self.run_script("list")[1])

    def test_whip_logs_from_several_places(self):
        other = os.path.join(self.tmp, "other-whip.log")
        with open(other, "w") as f:
            f.write(json.dumps({"at": "2026-12-06T22:00:00.000Z", "thread": "a1", "title": "On the other Mac",
                                "verdict": "nudge", "class": "didnt-check", "why": "never checked"}) + "\n")
        self.write_whip_log([{"at": "2026-12-06T21:00:00.000Z", "thread": "t1", "title": "Here", "verdict": "nudge",
                              "class": "didnt-check", "why": "said it hadn't looked"}])
        self.cfg["whip_logs"] = ["~/.local/state/allthatstack/whip.log", other, "ssh:no-such-host.invalid:~/whip.log"]
        self.write_cfg()
        out = self.run_script("list")[1]
        self.assertIn("## didnt-check (2)", out)
        self.assertIn("On the other Mac", out)

    def test_file_needs_notes_or_whip(self):
        code, out, _ = self.run_script("file", "--title", "T", "--body", self.body)
        self.assertEqual(code, 1)
        self.assertTrue(out.rstrip().endswith("RESULT: failed (no notes)"))

    def test_bad_token_fails_without_printing_it(self):
        with open(os.path.join(self.home, ".hindsight", "coding-agent.json"), "w") as f:
            json.dump({"apiUrl": "http://127.0.0.1:%d" % self.server.server_port, "apiToken": "wrong-token"}, f)
        code, out, _ = self.run_script("list")
        self.assertEqual(code, 1)
        self.assertTrue(out.rstrip().endswith("RESULT: failed (hindsight)"))
        self.assertNotIn("wrong-token", out)


if __name__ == "__main__":
    unittest.main()
