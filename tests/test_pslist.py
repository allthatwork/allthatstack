"""Checks what the process lister masks. The credentials here are made up.
Run with: python3 -m unittest discover -s tests"""

import os
import subprocess
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import pslist  # noqa: E402

FAKE = "Zx9" + "kQ2vLm7TpR4sWd8YbNc3Hf6J"


class PslistTest(unittest.TestCase):
    def test_masks_every_way_a_command_line_holds_a_credential(self):
        for command in ("env APP_TOKEN=%s node server.js", "curl -H 'Authorization: Bearer %s' https://x.test",
                        "curl -H Authorization:Bearer\\ %s", "tool --password %s", "tool --api-key=%s", "psql postgres://app:%s@db/x",
                        "curl -u admin:%s https://x.test", "sh -c export LITELLM_MASTER_KEY=%s; run", "APP_PASSWORD='%s two words' x",
                        "tool {\"secret\":\"%s\"}", "tool %s"):
            shown = pslist.masked(command % FAKE)
            self.assertNotIn(FAKE, shown, command)
            self.assertIn(pslist.MASK, shown, command)

    def test_masks_a_short_password_too(self):
        for command in ("tool --password hunter2", "DB_PASSWORD=hunter2 x", "psql postgres://app:hunter2@db/x", "curl -u me:" + "hunter2 x"):
            self.assertNotIn("hunter2", pslist.masked(command), command)

    def test_keeps_what_finds_a_process(self):
        for command in ("node /Users/me/project/worktrees/fix-settings-page-names/node_modules/.bin/vitest run src/a.test.ts",
                        "sh /Users/me/tooling/db-tests.sh /Users/me/worktrees/feat-259-shared-budget out.log",
                        "/opt/homebrew/opt/postgresql@18/bin/postgres -D /tmp/pg255 -p 54321",
                        "python3 -m http.server 8080 --bind 127.0.0.1"):
            self.assertEqual(pslist.masked(command), command)

    def test_lists_a_process_with_its_value_masked(self):
        child = subprocess.Popen([sys.executable, "-c", "import time; print('up', flush=True); time.sleep(30)", "pslist-probe",
                                  "APP_TOKEN=" + FAKE], stdout=subprocess.PIPE)
        self.addCleanup(child.stdout.close)
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        child.stdout.readline()
        r = subprocess.run([sys.executable, os.path.join(ROOT, "pslist.py"), "pslist-probe", "--width", "0"], stdout=subprocess.PIPE,
                           universal_newlines=True)
        self.assertEqual(r.returncode, 0)
        self.assertIn(str(child.pid), r.stdout)
        self.assertIn("APP_TOKEN=[masked]", r.stdout)
        self.assertNotIn(FAKE, r.stdout)

    def test_says_when_nothing_matches(self):
        r = subprocess.run([sys.executable, os.path.join(ROOT, "pslist.py"), "no-such-process-anywhere"], stdout=subprocess.PIPE)
        self.assertEqual((r.returncode, r.stdout), (1, b""))


if __name__ == "__main__":
    unittest.main()
