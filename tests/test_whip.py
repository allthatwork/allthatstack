"""Runs the whip's thread finder against a small fake T3 state database in a throwaway home folder.
Run with: python3 -m unittest discover -s tests"""

import datetime
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(os.path.dirname(HERE), "skills", "whip", "scripts", "whip.py")


def ago(minutes):
    t = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=minutes)
    return t.strftime("%Y-%m-%dT%H:%M:%S.000Z")


class WhipTest(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="whip-test-"))
        self.addCleanup(shutil.rmtree, self.tmp)
        self.home = os.path.join(self.tmp, "home")
        os.makedirs(os.path.join(self.home, ".t3", "userdata"))
        self.db = sqlite3.connect(os.path.join(self.home, ".t3", "userdata", "statev2.sqlite"))
        self.db.executescript("""
            create table orchestration_v2_projection_threads (thread_id text primary key, title text,
              archived_at text, deleted_at text, payload_json text);
            create table orchestration_v2_projection_runs (run_id text primary key, thread_id text,
              ordinal integer, status text, completed_at text, payload_json text);
            create table orchestration_v2_projection_messages (message_id text primary key, thread_id text,
              role text, streaming integer, created_at text, payload_json text);""")
        self.n = 0

    def thread(self, tid, title, payload=None, status="completed", finished=30, last="assistant",
               final="Built it. Want me to deploy it?", first_msg="user-message:1", parent=None):
        p = dict({"createdBy": "user", "projectId": "p1"}, **(payload or {}))
        if parent:
            p["lineage"] = {"parentThreadId": parent, "relationshipToParent": "subagent"}
        self.db.execute("insert into orchestration_v2_projection_threads values (?,?,?,?,?)",
                        (tid, title, None, None, json.dumps(p)))
        self.db.execute("insert into orchestration_v2_projection_runs values (?,?,?,?,?,?)",
                        (tid + ":run1", tid, 1, status, ago(finished) if status == "completed" else None,
                         json.dumps({"userMessageId": first_msg})))
        for role, text, at in (("user", "Build and deploy it.", finished + 5), ("assistant", final, finished)):
            self.message(tid, role, text, at)
        if last == "user":
            self.message(tid, "user", "thanks", finished - 1)
        self.db.commit()

    def message(self, tid, role, text, minutes):
        self.n += 1
        self.db.execute("insert into orchestration_v2_projection_messages values (?,?,?,?,?,?)",
                        ("m%d" % self.n, tid, role, 0, ago(minutes),
                         json.dumps({"text": text, "createdBy": "user" if role == "user" else "agent"})))

    def run_whip(self, *args):
        r = subprocess.run([sys.executable, SCRIPT] + list(args), env=dict(os.environ, HOME=self.home),
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        self.assertEqual(r.stderr, "")
        return r.stdout

    def test_finds_only_threads_waiting_on_the_user(self):
        self.thread("waiting", "Waiting")
        self.thread("scheduled", "Nightly", payload={"createdBy": "agent"}, first_msg="scheduled-task-message:x:1")
        self.thread("answered", "Answered", last="user")
        self.thread("running", "Running", status="running")
        self.thread("settled", "Settled", payload={"settledOverride": "settled", "settledAt": ago(10)})
        self.thread("snoozed", "Snoozed", payload={"snoozedUntil": "2999-01-01T00:00:00.000Z"})
        self.thread("launched", "Build #1", payload={"createdBy": "agent"})
        self.thread("fresh", "Fresh", finished=1)
        self.thread("old", "Old", finished=60 * 30)
        self.thread("child", "Child", parent="waiting")
        self.thread("Whip", "Whip")
        self.thread("busy", "Busy parent")
        self.thread("busy-child", "Busy child", status="running", parent="busy")
        out = self.run_whip("candidates")
        titles = [line[3:] for line in out.splitlines() if line.startswith("## ")]
        self.assertEqual(sorted(titles), ["Nightly", "Waiting"])
        self.assertIn("Want me to deploy it?", out)
        self.assertTrue(out.rstrip().endswith("RESULT: 2 threads to judge"))

    def test_recorded_runs_are_skipped_and_nudges_counted(self):
        self.thread("waiting", "Waiting")
        out = self.run_whip("record", "--thread", "waiting", "--run", "waiting:run1", "--title", "Waiting",
                            "--verdict", "nudge", "--class", "asks-obvious-yes", "--why", "asked to deploy")
        self.assertTrue(out.strip().endswith("RESULT: recorded nudge"))
        self.assertTrue(self.run_whip("candidates").rstrip().endswith("RESULT: nothing waiting"))
        with open(os.path.join(self.home, ".local", "state", "allthatstack", "whip.log")) as f:
            entry = json.loads(f.readline())
        self.assertEqual((entry["class"], entry["title"], entry["verdict"]), ("asks-obvious-yes", "Waiting", "nudge"))
        # A new turn in the same thread is judged again, and shows the nudge already sent today.
        self.db.execute("insert into orchestration_v2_projection_runs values (?,?,?,?,?,?)",
                        ("waiting:run2", "waiting", 2, "completed", ago(10), "{}"))
        self.message("waiting", "assistant", "Deployed. Should I also tag a release?", 10)
        self.db.commit()
        out = self.run_whip("candidates")
        self.assertIn("whip nudges in the last 24 hours: 1", out)

    def test_missing_database_fails_cleanly(self):
        shutil.rmtree(os.path.join(self.home, ".t3"))
        r = subprocess.run([sys.executable, SCRIPT, "candidates"], env=dict(os.environ, HOME=self.home),
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        self.assertEqual(r.returncode, 1)
        self.assertIn("RESULT: failed (no database)", r.stdout + r.stderr)


if __name__ == "__main__":
    unittest.main()
