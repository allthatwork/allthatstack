"""Runs the whip's thread finder against a small fake T3 state database in a throwaway home folder.
Run with: python3 -m unittest discover -s tests"""

import datetime
import http.server
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from test_exposures import fake_hindsight  # noqa: E402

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
              archived_at text, deleted_at text, payload_json text, updated_at text);
            create table orchestration_v2_projection_runs (run_id text primary key, thread_id text,
              ordinal integer, status text, completed_at text, payload_json text);
            create table orchestration_v2_projection_messages (message_id text primary key, thread_id text,
              role text, streaming integer, created_at text, payload_json text);""")
        self.n = 0
        self.env = {}

    def thread(self, tid, title, payload=None, status="completed", finished=30, last="assistant",
               final="Built it. Want me to deploy it?", first_msg="user-message:1", parent=None, source=None,
               relation="subagent"):
        p = dict({"createdBy": "user", "projectId": "p1"}, **(payload or {}))
        if parent:
            p["lineage"] = {"parentThreadId": parent, "relationshipToParent": relation}
        if source:
            p["creationSource"] = source
        self.db.execute("insert into orchestration_v2_projection_threads values (?,?,?,?,?,?)",
                        (tid, title, None, None, json.dumps(p), ago(0)))
        self.db.execute("insert into orchestration_v2_projection_runs values (?,?,?,?,?,?)",
                        (tid + ":run1", tid, 1, status, ago(finished) if status in ("completed", "failed") else None,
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
        r = subprocess.run([sys.executable, SCRIPT] + list(args), env=dict(os.environ, HOME=self.home, **self.env),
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

    def test_usage_limit_stop_is_a_candidate_and_can_wait(self):
        self.thread("limited", "Limited", status="failed",
                    final="You've hit your 5-hour limit · resets 11:30pm (America/Los_Angeles)")
        self.thread("crashed", "Crashed", status="failed", final="Error: something broke")
        out = self.run_whip("candidates")
        self.assertIn("## Limited", out)
        self.assertIn("stopped on a usage limit", out)
        self.assertNotIn("## Crashed", out)
        later = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        self.run_whip("record", "--thread", "limited", "--run", "limited:run1", "--verdict", "wait",
                      "--class", "hit-limit", "--why", "resets 11:30pm", "--retry-after", later)
        self.assertNotIn("## Limited", self.run_whip("candidates"))
        self.run_whip("record", "--thread", "limited", "--run", "limited:run1", "--verdict", "wait",
                      "--class", "hit-limit", "--why", "reset passed", "--retry-after", ago(1))
        self.assertIn("## Limited", self.run_whip("candidates"))

    def test_stalled_subagent_is_judged_through_its_parent(self):
        self.thread("lead", "Lead", final="Answered the question about drafting.", finished=20)
        self.thread("m4", "M4", payload={"createdBy": "agent"}, parent="lead", source="mcp", finished=25,
                    final="Two jobs are running now. A background waiter reports when both finish.")
        self.thread("native", "Native", payload={"createdBy": "agent"}, parent="lead", source="provider", finished=25)
        self.thread("fresh-child", "Fresh child", payload={"createdBy": "agent"}, parent="lead", source="mcp", finished=5)
        self.thread("busy-lead", "Busy lead", status="running")
        self.thread("m5", "M5", payload={"createdBy": "agent"}, parent="busy-lead", source="mcp", finished=25)
        self.thread("done-lead", "Settled lead", payload={"settledOverride": "settled", "settledAt": ago(10)})
        self.thread("m6", "M6", payload={"createdBy": "agent"}, parent="done-lead", source="mcp", finished=25)
        self.thread("m7", "M7", payload={"createdBy": "agent"}, parent="lead", source="mcp", finished=40)
        self.message("m7", "user", "From the parent: carry on", 30)
        self.db.commit()
        out = self.run_whip("candidates")
        threads, _, subs = out.partition("# Subagents that stopped while their parent is idle")
        self.assertEqual([line[3:] for line in subs.splitlines() if line.startswith("## ")], ["M4"])
        self.assertIn("parent: Lead, `lead`", subs)
        self.assertIn("(after the subagent stopped)", subs)
        self.assertIn("**its final message says work is still going**", subs)
        self.assertIn("A background waiter reports when both finish.", subs)
        self.assertIn("Answered the question about drafting.", subs)
        self.assertIn("Its subagents that have stopped (none is running):", threads)
        self.assertIn("- M4: completed", threads)
        self.assertTrue(out.rstrip().endswith("RESULT: 1 thread and 1 subagent to judge"))
        # The nudge goes to the parent: the subagent's run is skipped from now on, and the cap counts the parent.
        self.run_whip("record", "--thread", "m4", "--run", "m4:run1", "--title", "M4", "--target", "lead",
                      "--verdict", "nudge", "--class", "subagent-stalled", "--why", "waits on a waiter that never wakes it")
        out = self.run_whip("candidates")
        self.assertNotIn("# Subagents that stopped", out)
        self.assertIn("whip nudges in the last 24 hours: 1", out.partition("## Lead")[2])
        with open(os.path.join(self.home, ".local", "state", "allthatstack", "whip.log")) as f:
            self.assertEqual(json.loads(f.readline())["target"], "lead")

    def test_gate_counts_stalled_subagents(self):
        calls = self.webhook()
        self.thread("lead", "Lead", finished=20)
        self.run_whip("record", "--thread", "lead", "--run", "lead:run1", "--verdict", "leave", "--why", "answered")
        self.assertIn("nothing waiting", self.run_whip("gate"))
        self.thread("m4", "M4", payload={"createdBy": "agent"}, parent="lead", source="mcp", finished=25)
        self.assertIn("1 waiting, started a whip run", self.run_whip("gate"))
        self.assertNotIn("still going", self.run_whip("candidates"))
        self.assertEqual(calls, [{"source": "whip-gate", "waiting": 1}])

    def test_a_fork_is_judged_like_any_user_thread(self):
        self.thread("orig", "Original")
        self.run_whip("record", "--thread", "orig", "--run", "orig:run1", "--verdict", "leave", "--why", "done")
        self.thread("fork", "Forked", parent="orig", relation="fork")
        self.assertIn("## Forked", self.run_whip("candidates"))

    def webhook(self, write_config=True):
        calls = []

        class Hook(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                calls.append(body if write_config else dict(body, path=self.path))
                self.send_response(202)
                self.end_headers()

            def log_message(self, *a):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Hook)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        if not write_config:
            return calls, server.server_port
        path = os.path.join(self.home, ".config", "allthatstack", "whip.json")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            json.dump({"webhook_url": "http://127.0.0.1:%d/hook" % server.server_port}, f)
        return calls

    def test_gate_calls_the_webhook_only_when_something_waits(self):
        calls = self.webhook()
        self.assertIn("nothing waiting", self.run_whip("gate"))
        self.assertEqual(calls, [])
        self.thread("waiting", "Waiting")
        self.assertIn("1 waiting, started a whip run (HTTP 202)", self.run_whip("gate"))
        self.assertEqual(calls, [{"source": "whip-gate", "waiting": 1}])
        self.thread("whip-thread", "Whip", status="running")
        self.assertIn("a whip run is already going", self.run_whip("gate"))
        self.assertEqual(len(calls), 1)

    def test_gate_without_a_webhook_schedule_says_so(self):
        self.thread("waiting", "Waiting")
        with open(os.path.join(self.home, ".t3", "userdata", "server-runtime.json"), "w") as f:
            json.dump({"origin": "http://127.0.0.1:9"}, f)
        self.db.execute("create table scheduled_tasks (task_id text, title text, enabled integer, schedule_json text, "
                        "webhook_token text, updated_at text)")
        self.db.commit()
        r = subprocess.run([sys.executable, SCRIPT, "gate"], env=dict(os.environ, HOME=self.home),
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        self.assertEqual(r.returncode, 1)
        self.assertIn("no enabled webhook schedule titled 'Whip'", r.stdout)

    def test_gate_finds_the_local_webhook_without_settings(self):
        calls, port = self.webhook(write_config=False)
        with open(os.path.join(self.home, ".t3", "userdata", "server-runtime.json"), "w") as f:
            json.dump({"origin": "http://127.0.0.1:%d" % port}, f)
        self.db.execute("create table scheduled_tasks (task_id text, title text, enabled integer, schedule_json text, "
                        "webhook_token text, updated_at text)")
        self.db.execute("insert into scheduled_tasks values (?,?,?,?,?,?)",
                        ("scheduled-task:abc", "Whip", 1, json.dumps({"type": "webhook"}), "tok123", ago(5)))
        self.db.commit()
        self.thread("waiting", "Waiting")
        out = self.run_whip("gate")
        self.assertIn("started a whip run (HTTP 202)", out)
        self.assertNotIn("tok123", out)
        self.assertEqual(calls[0]["path"], "/api/hooks/scheduled-task%3Aabc/tok123")

    def test_finds_reports_of_exposed_credentials_in_any_thread(self):
        self.thread("busy", "Busy", status="running", final="A process listing I ran printed the gateway's master key into this session.")
        self.thread("sub", "Build #1", payload={"createdBy": "agent"}, parent="busy", source="mcp",
                    final="Done.\n- **Secrets to rotate:** `pgrep -fl` printed APP_TOKEN=Zx9" + "kQ2vLm7TpR4sWd8YbNc3Hf6J here.")
        self.thread("clean", "Clean", final="The password was never printed, and nothing leaked. Done.", status="running")
        self.thread("list-thread", "Exposed credentials", final="One open: the gateway's master key was exposed.",
                    payload={"createdBy": "agent"})
        self.thread("own", "Whip", final="The master key was exposed; nudged.")
        self.thread("old", "Old", finished=60 * 30, final="I printed the master key.")
        self.assertNotIn("Reports of exposed", self.run_whip("candidates"))  # not set up: off
        fake_hindsight(self, self.home)
        out = self.run_whip("candidates")
        told = out.split("# Reports of exposed credentials", 1)[1]
        self.assertIn("## Busy", told)
        self.assertIn("- parent: `busy`", told)
        self.assertIn("printed APP_TOKEN=[masked] here", told)
        self.assertNotIn("Zx9kQ2", told)
        for title in ("## Clean", "## Exposed credentials", "## Whip", "## Old"):
            self.assertNotIn(title, told)
        self.assertIn("2 reports to judge", out)

    def test_a_judged_report_is_skipped_until_a_later_one(self):
        fake_hindsight(self, self.home)
        self.thread("busy", "Busy", status="running", final="My command printed the master key.")
        upto = re.search(r"judge up to: `(.+?)`", self.run_whip("candidates")).group(1)
        self.run_whip("record-report", "--thread", "busy", "--upto", upto, "--title", "Busy", "--verdict", "new", "--why", "printed it",
                      "--exposure", "exposed-credential-x")
        self.message("busy", "assistant", "I also printed the sandbox password.", 1)
        self.db.commit()
        self.assertIn("RESULT: nothing waiting", self.run_whip("candidates"))  # judged a moment ago
        path = os.path.join(self.home, ".local", "state", "allthatstack", "whip.json")
        with open(path) as f:
            state = json.load(f)
        state["reports"]["busy"]["at"] = ago(61)
        with open(path, "w") as f:
            json.dump(state, f)
        out = self.run_whip("candidates")
        self.assertIn("sandbox password", out)
        self.assertNotIn("master key", out)

    def test_gate_wakes_for_a_report_and_for_a_changed_list(self):
        calls = self.webhook()
        config = os.path.join(self.home, ".config", "allthatstack", "whip.json")
        with open(config) as f:
            url = json.load(f)["webhook_url"]
        notes = fake_hindsight(self, self.home)
        with open(config) as f:
            both = dict(json.load(f), webhook_url=url)
        with open(config, "w") as f:
            json.dump(both, f)
        self.assertIn("nothing waiting", self.run_whip("gate"))
        self.thread("busy", "Busy", status="running", final="My command printed the master key.")
        self.assertIn("1 waiting, started a whip run", self.run_whip("gate"))
        self.run_whip("record-report", "--thread", "busy", "--upto", ago(0), "--verdict", "none", "--why", "x")
        notes["e1"] = {"id": "m1", "document_id": "e1", "chunk_id": "0", "tags": ["exposure"],
                       "text": "[machine: a | agent: b | project: c | 2026-12-21]\nExposed credential: A key\nExposure: open"}
        self.assertIn("nothing waiting", self.run_whip("gate"))  # the thread it's posted to is on another machine
        self.thread("list-thread", "Exposed credentials", payload={"createdBy": "agent"}, final="Nothing open.")
        self.assertIn("1 waiting, started a whip run", self.run_whip("gate"))
        self.assertIn("RESULT: the list of exposures to post", self.run_whip("candidates"))
        self.assertEqual(len(calls), 2)

    def test_the_list_thread_is_judged_only_when_the_user_wrote_last(self):
        fake_hindsight(self, self.home)
        self.thread("list-thread", "Exposed credentials", final="Two open. Want me to replace them?")
        self.assertIn("## Exposed credentials", self.run_whip("candidates"))
        self.db.execute("update orchestration_v2_projection_messages set payload_json = ? where role = 'user'",
                        (json.dumps({"text": "[whip] post it", "createdBy": "agent"}),))
        self.db.commit()
        self.assertIn("RESULT: nothing waiting", self.run_whip("candidates"))

    def test_gate_goes_on_when_hindsight_is_down(self):
        self.webhook()
        config = os.path.join(self.home, ".config", "allthatstack", "whip.json")
        with open(config) as f:
            both = dict(json.load(f), exposures={"hindsight": {"credentials": "~/none.json", "bank": "b"}, "thread": "list-thread"})
        with open(config, "w") as f:
            json.dump(both, f)
        self.thread("list-thread", "Exposed credentials", payload={"createdBy": "agent"})
        self.thread("waiting", "Waiting")
        out = self.run_whip("gate")
        self.assertIn("can't reach Hindsight", out)
        self.assertIn("1 waiting, started a whip run", out)

    def other_machine(self, ssh_fails=False):
        """A second home folder with its own T3 database, reached through a fake ssh."""
        there = WhipTest("test_launchd_job")
        there.setUp()
        self.addCleanup(there.doCleanups)
        skills = os.path.join(there.home, ".agents", "skills")
        os.makedirs(skills)
        os.symlink(os.path.dirname(os.path.dirname(SCRIPT)), os.path.join(skills, "whip"))
        bin_dir = os.path.join(self.tmp, "bin")
        os.makedirs(bin_dir)
        with open(os.path.join(bin_dir, "ssh"), "w") as f:
            f.write("#!/bin/sh\n" + ("echo 'ssh: connect: timed out' >&2; exit 255\n" if ssh_fails else
                    'for last; do :; done\nHOME="%s" exec sh -c "$last"\n' % there.home))
        os.chmod(os.path.join(bin_dir, "ssh"), 0o755)
        self.env = {"PATH": bin_dir + os.pathsep + os.environ["PATH"]}
        path = os.path.join(self.home, ".config", "allthatstack", "whip.json")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        cfg = {}
        if os.path.exists(path):
            with open(path) as f:
                cfg = json.load(f)
        cfg["also"] = [{"name": "laptop", "ssh": "me@laptop-host", "environment": "env-2"}]
        with open(path, "w") as f:
            json.dump(cfg, f)
        return there

    def test_one_whip_covers_another_machine(self):
        there = self.other_machine()
        self.assertIn("RESULT: nothing waiting", self.run_whip("candidates"))
        there.thread("far", "Far thread")
        out = self.run_whip("candidates")
        self.assertIn("# On laptop", out)
        self.assertIn("`environmentId: env-2`", out)
        self.assertIn("## Far thread", out)
        self.assertEqual(out.count("RESULT:"), 1)
        self.assertIn("RESULT: on laptop: 1 thread to judge", out)
        self.assertIn("RESULT: nothing waiting", self.run_whip("candidates", "--local"))
        self.thread("near", "Near thread")
        self.assertIn("RESULT: 1 thread to judge; on laptop: 1 thread to judge", self.run_whip("candidates"))
        # The verdict is kept where the thread is, with its text intact.
        why = "-- it's \"done\"; $HOME `date`"
        out = self.run_whip("record", "--on", "laptop", "--thread", "far", "--run", "far:run1", "--title", "Far thread",
                            "--verdict", "nudge", "--class", "asks-obvious-yes", "--why=" + why)
        self.assertIn("RESULT: recorded nudge on laptop", out)
        log = os.path.join(".local", "state", "allthatstack", "whip.log")
        self.assertFalse(os.path.exists(os.path.join(self.home, log)))
        with open(os.path.join(there.home, log)) as f:
            entry = json.loads(f.read())
        self.assertEqual((entry["why"], entry["class"]), (why, "asks-obvious-yes"))
        self.assertIn("RESULT: 1 thread to judge\n", self.run_whip("candidates"))
        self.assertIn("failed (no machine named 'desktop'", self.run_whip("record", "--on", "desktop", "--thread", "x", "--run", "y",
                                                                         "--verdict", "leave", "--why", "z"))

    def test_gate_counts_another_machine(self):
        calls = self.webhook()
        there = self.other_machine()
        self.assertIn("nothing waiting", self.run_whip("gate"))
        there.thread("far", "Far thread")
        self.assertIn("1 waiting, started a whip run", self.run_whip("gate"))
        self.assertEqual(calls, [{"source": "whip-gate", "waiting": 1}])

    def test_a_machine_asleep_is_left_for_later(self):
        calls = self.webhook()
        self.other_machine(ssh_fails=True)
        out = self.run_whip("candidates")
        self.assertIn("laptop: can't be reached", out)
        self.assertIn("RESULT: nothing waiting", out)
        self.thread("near", "Near thread")
        out = self.run_whip("gate")
        self.assertIn("laptop: can't be reached", out)
        self.assertIn("1 waiting, started a whip run", out)
        self.assertEqual(len(calls), 1)

    def test_launchd_job(self):
        sys.path.insert(0, os.path.dirname(SCRIPT))
        import whip
        text = whip.plist(900)
        self.assertIn("<string>com.allthatstack.whip-gate</string>", text)
        self.assertIn("<integer>900</integer>", text)
        self.assertIn("<string>gate</string>", text)

    @unittest.skipUnless(shutil.which("node"), "needs node")
    def test_schedule_script_parses(self):
        script = os.path.join(os.path.dirname(SCRIPT), "t3-schedule.mjs")
        r = subprocess.run(["node", "--check", script], stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        self.assertEqual((r.returncode, r.stderr), (0, ""))

    def test_missing_database_fails_cleanly(self):
        shutil.rmtree(os.path.join(self.home, ".t3"))
        r = subprocess.run([sys.executable, SCRIPT, "candidates"], env=dict(os.environ, HOME=self.home),
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        self.assertEqual(r.returncode, 1)
        self.assertIn("RESULT: failed (no database)", r.stdout + r.stderr)


if __name__ == "__main__":
    unittest.main()
