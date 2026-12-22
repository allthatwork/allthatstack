"""Runs blank.py on made-up transcripts in a throwaway home folder. The credentials are made up.
Run with: python3 -m unittest discover -s tests"""

import base64
import datetime
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(os.path.dirname(HERE), "skills", "whip", "scripts", "blank.py")
TOKEN = "Zx9" + "kQ2vLm7TpR4sWd8YbNc3Hf6J"
QUOTED = 'pa"ss\\word-42'
TODAY = datetime.date.today().isoformat()


class BlankTest(unittest.TestCase):
    def setUp(self):
        self.home = os.path.realpath(tempfile.mkdtemp(prefix="blank-test-"))
        self.addCleanup(shutil.rmtree, self.home)
        output = "PATH=/usr/bin\nAPP_TOKEN=%s\nAPP_NAME=demo\n" % TOKEN
        self.transcript = self.put(".claude/projects/p/s.jsonl", json.dumps({"out": output}) + "\n")

    def put(self, path, text):
        full = os.path.join(self.home, path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w", encoding="utf-8") as f:
            f.write(text)
        return full

    def read(self, path):
        with open(path, encoding="utf-8") as f:
            return f.read()

    def run_blank(self, *args, stdin=""):
        r = subprocess.run([sys.executable, SCRIPT, "--since", TODAY] + list(args), input=stdin, env=dict(os.environ, HOME=self.home),
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
        self.assertNotIn(TOKEN, r.stdout)
        self.assertNotIn(QUOTED, r.stdout)
        return r

    def test_blanks_every_copy_in_place(self):
        parent = self.put(".t3/userdata/logs/provider/events.log", json.dumps({"raw": json.dumps({"o": "APP_TOKEN=" + TOKEN})}))
        encoded = self.put(".codex/sessions/2026/r.jsonl", "data: " + base64.b64encode(TOKEN.encode()).decode())
        before = {p: os.stat(p) for p in (self.transcript, parent, encoded)}
        r = self.run_blank("--names", "APP_TOKEN", "--from", self.transcript)
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("RESULT: blanked 3 copies in 3 files", r.stdout)
        for path, st in before.items():
            self.assertNotIn(TOKEN, self.read(path))
            self.assertEqual((os.stat(path).st_size, os.stat(path).st_mtime_ns), (st.st_size, st.st_mtime_ns))
        out = json.loads(self.read(self.transcript))["out"]
        self.assertEqual(out, "PATH=/usr/bin\nAPP_TOKEN=%s\nAPP_NAME=demo\n" % ("*" * len(TOKEN)))

    def test_dry_run_changes_nothing(self):
        r = self.run_blank("--names", "APP_TOKEN", "--from", self.transcript, "--dry-run")
        self.assertIn("RESULT: 1 copies in 1 files, 0 files not checked, nothing changed", r.stdout)
        self.assertIn(TOKEN, self.read(self.transcript))

    def test_takes_a_value_from_a_store(self):
        path = self.put(".codex/sessions/q.jsonl", json.dumps({"a": QUOTED, "b": json.dumps({"c": QUOTED})}))
        r = self.run_blank("--stdin", stdin=QUOTED + "\n")
        self.assertEqual(r.returncode, 0, r.stdout)
        data = json.loads(self.read(path))
        self.assertNotIn("ss", data["a"])
        self.assertNotIn("ss", json.loads(data["b"])["c"])

    def test_takes_a_value_by_pattern(self):
        path = self.put(".claude/projects/p/t.jsonl", "field value was <<%s>>" % TOKEN)
        self.assertEqual(self.run_blank("--pattern", "<<(.+?)>>", "--from", path).returncode, 0)
        self.assertNotIn(TOKEN, self.read(path))

    def test_finds_copies_wherever_a_big_file_is_cut(self):
        sys.path.insert(0, os.path.dirname(SCRIPT))
        import blank
        size, blank.PIECE = blank.PIECE, 64
        self.addCleanup(setattr, blank, "PIECE", size)
        for shift in range(70):
            text = "x" * shift + (TOKEN + "-") * 9
            path = self.put("cut.log", text)
            needles = blank.forms(TOKEN)
            self.assertEqual(blank.blank(path, os.stat(path), needles, True), 9, shift)
            self.assertEqual(blank.blank(path, os.stat(path), needles, False), 9, shift)
            self.assertEqual(self.read(path), "x" * shift + ("*" * len(TOKEN) + "-") * 9)

    def test_leaves_databases_config_and_older_files_alone(self):
        db = self.put(".t3/userdata/logs/x.sqlite", TOKEN)
        config = self.put(".codex/auth.json", TOKEN)
        snapshot = self.put(".claude/shell-snapshots/s.sh", TOKEN)
        old = self.put(".claude/projects/p/old.jsonl", TOKEN)
        os.utime(old, (0, 0))
        self.run_blank("--names", "APP_TOKEN", "--from", self.transcript)
        for path in (db, config, snapshot, old):
            self.assertEqual(self.read(path), TOKEN, path)

    def test_refuses_words_that_ordinary_text_is_full_of(self):
        path = self.put(".claude/projects/p/w.jsonl", "DB_PASSWORD=postgres DB_KEY=$OTHER_VARIABLE postgres postgres")
        r = self.run_blank("--names", "DB_PASSWORD,DB_KEY", "--from", path)
        self.assertEqual(r.returncode, 1)
        self.assertIn("no value to blank", r.stdout)
        self.assertIn("postgres postgres", self.read(path))

    def test_a_program_that_keeps_appending_is_not_disturbed(self):
        with open(self.transcript, "a", encoding="utf-8") as writer:
            self.run_blank("--names", "APP_TOKEN", "--from", self.transcript)
            writer.write(json.dumps({"out": "next"}) + "\n")
        lines = [json.loads(line) for line in self.read(self.transcript).splitlines()]
        self.assertEqual(lines[1], {"out": "next"})


if __name__ == "__main__":
    unittest.main()
