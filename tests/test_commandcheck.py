"""Runs the command check the way a harness does: the call as JSON on stdin, logs in a throwaway
folder, the example rules. Run with: python3 -m unittest discover -s tests"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SCRIPT = os.path.join(ROOT, "commandcheck.py")
EXAMPLE = os.path.join(ROOT, "commandcheck.example.json")
sys.path.insert(0, ROOT)

import commandcheck  # noqa: E402

RULES = commandcheck.load_rules(EXAMPLE)
SECRET = "mcp__t3-code__request_secret"


class CommandCheckTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.state = os.path.join(self.tmp, "state")

    # Through the hook, as a harness runs it.
    def hook(self, event, harness="claude-code", config=EXAMPLE, raw=None):
        done = subprocess.run([sys.executable, SCRIPT, "hook", "--harness", harness, "--config", config],
                              input=json.dumps(event) if raw is None else raw, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              env=dict(os.environ, ALLTHATSTACK_STATE_DIR=self.state), universal_newlines=True)
        self.assertEqual((done.returncode, done.stderr), (0, ""))
        return json.loads(done.stdout)["hookSpecificOutput"] if done.stdout.strip() else None

    def bash(self, command, **extra):
        return {"session_id": "s1", "cwd": "/w", "hook_event_name": "PreToolUse", "tool_name": "Bash",
                "tool_input": dict({"command": command}, **extra)}

    def read(self, name):
        path = os.path.join(self.state, name)
        if not os.path.exists(path):
            return []
        with open(path, encoding="utf-8") as f:
            return [json.loads(line) for line in f]

    def config(self, text):
        path = os.path.join(self.tmp, "rules.json")
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        return path

    # Straight at the rules.
    def hits(self, command, harness="claude-code", subagent=False, **extra):
        return [rule["name"] for rule, _ in commandcheck.check("Bash", dict({"command": command}, **extra), RULES, harness, subagent)]

    def refuses(self, rule, *commands):
        for command in commands:
            self.assertEqual(self.hits(command, run_in_background=rule != "foreground-wait"), [rule], command)

    def passes(self, *commands):
        for command in commands:
            self.assertEqual(self.hits(command), [], command)

    def test_a_refusal_says_what_to_do_and_is_logged(self):
        out = self.hook(self.bash("sleep 240; tail -15 build.log"))
        self.assertEqual((out["hookEventName"], out["permissionDecision"]), ("PreToolUse", "deny"))
        self.assertIn("run_in_background: true", out["permissionDecisionReason"])
        hit, = self.read("commandcheck.log")
        self.assertEqual((hit["harness"], hit["session"], hit["cwd"], hit["rule"], hit["text"]),
                         ("claude-code", "s1", "/w", "foreground-wait", "sleep 240"))

    def test_an_ordinary_command_runs_and_leaves_no_trace(self):
        self.assertIsNone(self.hook(self.bash("git status --short && ls")))
        self.assertFalse(os.path.exists(self.state))

    def test_codex_gets_the_same_refusal(self):
        out = self.hook(self.bash("ssh server 'docker restart web'"), harness="codex")
        self.assertEqual(out["permissionDecision"], "deny")

    def test_foreground_wait(self):
        self.refuses("foreground-wait", "sleep 60", "sleep 2m && ls", "cd /w; sleep 90 | cat", "ssh server 'sleep 300; tail log'",
                     "until grep -q done log; do sleep 5; done; tail log", "while true; do\n  date\n  sleep 10\ndone",
                     "timeout 600 bash -c 'until [ -f x ]; do sleep 3; done'", "(nohup ./run.sh > log 2>&1 &); sleep 75; cat log")
        self.passes("sleep 5", "sleep 59", "sleep 0.5", "while read -r l; do echo $l; done < f", "echo sleeping 90", "grep -n 'no sleep 90' f",
                    "pslist.py x | grep 'sleep 600'", "git commit -m 'fix: `sleep 90` in the docs'", "agent -p \"Run 'sleep 90' and report\"",
                    "./server & sleep 3; curl localhost")

    def test_foreground_wait_ways_out(self):
        wait = "sleep 240; tail -15 build.log"
        self.assertEqual(self.hits(wait, run_in_background=True), [])
        self.assertEqual(self.hits(wait, timeout=60000), [])
        self.assertEqual(self.hits(wait, timeout=60001), ["foreground-wait"])
        self.assertEqual(self.hits(wait, subagent=True), [])
        self.assertIsNone(self.hook(dict(self.bash(wait), agent_id="a1")))

    def test_a_wait_the_shell_puts_in_the_background_passes(self):
        self.passes("sleep 90 &", "(sleep 120; kill $P) & ./run.sh", "nohup sh -c 'while true; do sleep 60; done' > log 2>&1 &",
                    "while true; do sleep 5; done > /dev/null &")

    def test_codex_doesnt_say_how_a_call_runs_so_waits_pass_there(self):
        self.assertIsNone(self.hook(self.bash("sleep 240"), harness="codex"))

    def test_stack_over_ssh(self):
        self.refuses("stack-over-ssh", "ssh server 'docker restart web'", "ssh -o ConnectTimeout=5 me@server.lan \"cd /srv && docker compose -f a.yml up -d\"",
                     "ssh server docker-compose down", "ssh -t server 'sudo docker compose --env-file .env restart web'",
                     "for i in 1; do ssh server 'docker container restart web'; done", "ssh server bash -s <<'EOF'\ncd /srv\ndocker compose stop web\nEOF\nls")
        self.passes("ssh server 'docker compose config --quiet'", "ssh server 'docker compose build web'", "ssh server 'docker rm -f test-web'",
                    "ssh server 'cd /opt/proxy && sudo docker compose up --detach'", "ssh other 'docker restart web'", "docker restart web",
                    "ssh server uptime; docker compose up -d", "ssh server 'docker ps' | grep 'docker restart'")

    def test_self_matching_wait(self):
        self.refuses("self-matching-wait", "ssh server 'while pgrep -f \"app/build.sh\"; do sleep 20; done'",
                     "ssh server \"until ! pgrep -af build.sh >/dev/null; do sleep 5; done\"",
                     "ssh server 'for i in 1 2 3; do pgrep -f build.sh >/dev/null || break; sleep 9; done'")
        self.assertEqual(self.hits("ssh server 'while pgrep -f \"[a]pp/build.sh\"; do sleep 20; done'", run_in_background=True), [])
        self.assertEqual(self.hits("ssh server bash -s <<'EOF'\nwhile pgrep -f build.sh; do sleep 5; done\nEOF", run_in_background=True), [])
        self.passes("ssh server 'pgrep -f build.sh'", "ssh server 'for p in $(pgrep -f build.sh); do ps -p $p; done'")

    def test_two_rules_give_both_messages(self):
        out = self.hook(self.bash("ssh server 'while pgrep -f build.sh; do sleep 20; done'"))
        self.assertIn("never ends", out["permissionDecisionReason"])
        self.assertIn("run_in_background", out["permissionDecisionReason"])
        self.assertEqual([hit["rule"] for hit in self.read("commandcheck.log")], ["self-matching-wait", "foreground-wait"])

    def test_mac_dialog_over_ssh(self):
        self.refuses("mac-dialog-over-ssh", "ssh laptop osascript -e 'tell application \"System Events\"'",
                     "ssh laptop \"osascript -e 'display dialog 1'\"", "ssh laptop <<EOF\nosascript x.scpt\nEOF")
        self.passes("osascript -e 'tell application \"System Events\" to keystroke return'",
                    "osascript -e 'beep'; ssh laptop uptime", "ssh laptop uptime; osascript -e 'beep'",
                    "K=$(security find-generic-password -s api -w); ssh laptop 'cat > k' <<< \"$K\"")

    def test_password_from_vault(self):
        def ask(label, reason="For the update."):
            return self.hook({"tool_name": SECRET, "tool_input": {"label": label, "reason": reason, "value": "sudo"}})
        self.assertIn("vault", ask("sudo password")["permissionDecisionReason"])
        self.assertEqual(ask("Password", "The login password of the laptop.")["permissionDecision"], "deny")
        self.assertIsNone(ask("Weather API key"))
        self.assertIsNone(ask("sudo password for the laptop", "The one in the vault failed there."))
        self.assertIsNone(ask("sudo password", "This host has a different password."))
        fields = {"fields": [{"name": "p", "label": "sudo password"}], "label": "Two values", "reason": "x"}
        self.assertEqual(self.hook({"tool_name": SECRET, "tool_input": fields})["permissionDecision"], "deny")

    def test_a_script_being_written_isnt_a_command_being_run(self):
        script = "import time\nwhile True:\n    pass\n# do\nsleep 90\n# done"
        self.passes("cat > wait.py <<'EOF'\n%s\nEOF" % script, "tee wait.sh <<EOF\nsleep 90\nEOF", "cat <<EOF > wait.sh\nsleep 90\nEOF\nls",
                    "ssh server 'cat > wait.sh' <<'EOF'\nsleep 90\nEOF", "git commit -m \"$(cat <<'EOF'\nfix: no more\nsleep 90\nEOF\n)\"")
        self.refuses("foreground-wait", "bash <<'EOF'\nsleep 90\nEOF", "ssh server bash -s <<'EOF'\nsleep 90\nEOF", "cat <<EOF | ssh server sh\nsleep 90\nEOF",
                     "cat > a <<'EOF'\nx\nEOF\nsleep 90")

    # Whatever goes wrong, the call runs.
    def test_a_broken_config_lets_the_call_through(self):
        wait = self.bash("sleep 240")
        for text in ("not json", "[]", '{"rules": 1}', '{"rules": [{"name": "x"}]}', '{"rules": [{"patterns": ["a"]}]}',
                     '{"rules": [{"name": "x", "message": "m", "patterns": ["("]}]}', '{"rules": [{"name": "x", "message": " ", "patterns": ["a"]}]}',
                     '{"rules": [{"name": "x", "message": "m", "patterns": ["a"], "max_timeout_ms": "60"}]}',
                     '{"rules": [{"name": "x", "message": "m", "patterns": [1]}]}'):
            self.assertIsNone(self.hook(wait, config=self.config(text)), text)
        self.assertEqual(len(self.read("commandcheck-errors.log")), 9)
        self.assertEqual(self.read("commandcheck.log"), [])

    def test_no_config_means_no_rules(self):
        self.assertIsNone(self.hook(self.bash("sleep 240"), config=os.path.join(self.tmp, "none.json")))
        self.assertFalse(os.path.exists(self.state))

    def test_unknown_input_lets_the_call_through(self):
        for raw in ("", "not json", "[]", "null", "{}", '{"tool_name": "Bash"}', '{"tool_name": "Bash", "tool_input": "sleep 240"}',
                    '{"tool_name": "Bash", "tool_input": {"command": ["sleep", "240"]}}', '{"tool_name": 5, "tool_input": {}}'):
            self.assertIsNone(self.hook(None, raw=raw), raw)
        self.assertEqual(len(self.read("commandcheck-errors.log")), 9)
        self.assertIsNone(self.hook({"tool_name": "Read", "tool_input": {"file_path": "sleep 240"}}))

    def test_refuses_listings_that_print_credentials(self):
        self.refuses("prints-credentials", "ps aux", "ps aux | grep serve", "ps -ef | grep x", "ps -eo pid,etime,args | grep x",
                     "ps -axo pid,command | grep y", "ps ax -o pid,command", "ps e", "ps auxww", "cd /x && ps aux",
                     "for h in a b; do ps aux; done", "X=$(ps -ef | grep y)", "pgrep -fl 'vitest|vp test' | cut -c1-120",
                     "pgrep -af gpu.sh", "pgrep -a -x sh | grep build", "env", "env | grep APP", "env | sort", "printenv",
                     "printenv | grep KEY", "printenv GEMINI_API_KEY", "export -p", "set | grep APP", "ssh other 'ps aux | grep curl'",
                     "ssh other ps -ef", "ssh other \"pgrep -af serve\"", "docker exec app env | grep DASH",
                     "ssh other 'docker exec app env'", "kubectl -n demo exec deploy/x -- env")

    def test_passes_listings_that_print_none(self):
        self.passes("ps", "ps -p 123", "ps -fp $PID", "ps -o pid,etime,comm -p 12", "ps -o etime=,command= -p $p", "ps -axo pid,comm",
                    "pgrep -f db-tests.sh", "pgrep -x serve", "pgrep -l node", "env | cut -d= -f1", "env | cut -d= -f1 | sort",
                    "env | sort | cut -d= -f1", "env | sed 's/=.*//' | grep APP", "env | grep -c APP", "env FOO=1 node x.js",
                    "env -i PATH=$PATH sh x", "/usr/bin/env node x", "printenv PATH", "docker ps -a", "docker compose ps",
                    "ssh other docker ps", "grep -E 'ps|pgrep|printenv|env|set' f", "git commit -m 'env'", "rg 'pgrep -fl' src",
                    "set -euo pipefail", "ls env/", "npm run env", "python3 pslist.py serve")

    def test_a_log_that_cant_be_written_lets_the_call_through(self):
        with open(self.state, "w") as f:
            f.write("a file where the folder should be")
        self.assertIsNone(self.hook(self.bash("sleep 240")))

    def test_a_check_that_takes_too_long_lets_the_call_through(self):
        slow = self.config('{"rules": [{"name": "x", "message": "m", "patterns": ["(a+)+$"]}]}')
        self.assertIsNone(self.hook(self.bash("a" * 60 + "b"), config=slow))
        self.assertIn("over 2 seconds", self.read("commandcheck-errors.log")[0]["error"])

    def test_unbalanced_quotes_and_open_heredocs_dont_break_the_check(self):
        self.passes("ssh server 'docker ps", "ssh", "ssh -o", "ssh server", "cat <<EOF", "echo \"", "ssh server <<EOF\nls", "echo \\")

    def test_check_and_report_commands(self):
        env = dict(os.environ, ALLTHATSTACK_STATE_DIR=self.state)
        run = lambda *a: subprocess.run([sys.executable, SCRIPT] + list(a), env=env, stdout=subprocess.PIPE, universal_newlines=True)
        done = run("check", "sleep 90", "--config", EXAMPLE)
        self.assertEqual(done.returncode, 1)
        self.assertIn("refused by foreground-wait (sleep 90): This blocks", done.stdout)
        for way_out in (["--background"], ["--subagent"], ["--timeout", "60000"]):
            done = run("check", "sleep 90", "--config", EXAMPLE, *way_out)
            self.assertEqual((done.returncode, done.stdout), (0, "runs\n"))
        self.assertEqual(run("check", "sudo password", "--tool", SECRET, "--config", EXAMPLE).returncode, 1)
        self.assertEqual(run("report").stdout.strip(), "No hits in the last 7 days.")
        self.hook(self.bash("sleep 240"))
        self.assertIn("foreground-wait  1  1", run("report").stdout)

    def test_every_example_rule_has_a_message_and_a_reason(self):
        self.assertEqual([r["name"] for r in RULES],
                         ["self-matching-wait", "foreground-wait", "stack-over-ssh", "mac-dialog-over-ssh", "password-from-vault",
                          "prints-credentials"])
        self.assertTrue(all(r["message"] and r["why"] for r in RULES))


if __name__ == "__main__":
    unittest.main()
