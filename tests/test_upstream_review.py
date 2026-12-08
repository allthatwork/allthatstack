"""Runs the upstream review's script against throwaway git repos and a fake gh, with a throwaway
home folder. No network. Run with: python3 -m unittest discover -s tests"""

import datetime
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SCRIPT = os.path.join(ROOT, "skills", "upstream-review", "scripts", "upstream-review.py")
EXAMPLE = os.path.join(ROOT, "skills", "upstream-review", "upstream-review.example.json")

FAKE_GH = """#!%s
import json, os, sys
with open(os.environ["GH_LOG"], "a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\\n")
if sys.argv[1:3] == ["issue", "create"]:
    print("https://github.com/me/planning/issues/9")
elif sys.argv[1:3] == ["project", "item-add"]:
    print(json.dumps({"id": "ITEM_1"}))
""" % sys.executable


class UpstreamReviewTest(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="upstream-review-test-"))
        self.addCleanup(shutil.rmtree, self.tmp)
        self.home = os.path.join(self.tmp, "home")
        os.makedirs(os.path.join(self.home, ".config", "allthatstack"))
        bin_dir = os.path.join(self.tmp, "bin")
        os.makedirs(bin_dir)
        with open(os.path.join(bin_dir, "gh"), "w") as f:
            f.write(FAKE_GH)
        os.chmod(os.path.join(bin_dir, "gh"), 0o755)
        self.gh_log = os.path.join(self.tmp, "gh.log")
        self.env = dict(os.environ, HOME=self.home, PATH=bin_dir + os.pathsep + os.environ["PATH"], GH_LOG=self.gh_log,
                        GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull)
        # "up" is the author's repo; "clone" is what the sync keeps on this machine.
        self.up = os.path.join(self.tmp, "up")
        os.makedirs(self.up)
        self.git(self.up, "init", "-q", "-b", "main")
        self.commit("skills/used/SKILL.md", "---\nname: used\ndescription: A skill we use.\n---\nv1\n", "add used", days=60)
        self.commit("skills/other/SKILL.md", "---\nname: other\ndescription: Not ours.\n---\nv1\n", "add other", days=60)
        self.commit("skills/idea/SKILL.md", "---\nname: idea\ndescription: The idea ours grew from.\n---\nv1\n", "add idea", days=60)
        self.commit("docs/notes.md", "notes\n", "docs outside what we watch", days=60)
        self.clone = os.path.join(self.tmp, "clone")
        self.git(self.tmp, "clone", "-q", self.up, self.clone)
        self.manifest = os.path.join(self.tmp, "stack.json")
        with open(self.manifest, "w") as f:
            json.dump({"sources": {"theirs": {"url": "https://example.com/theirs.git", "path": self.clone}},
                       "skills": [{"name": "used", "source": "theirs", "folder": "skills/used"},
                                  {"name": "mine", "source": "self", "folder": "skills/upstream-review",
                                   "related": [{"source": "theirs", "folder": "skills/idea"}]}]}, f)
        shutil.copy(EXAMPLE, os.path.join(self.home, ".config", "allthatstack", "upstream-review.json"))

    def git(self, cwd, *args, **env):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com"] + list(args), cwd=cwd, check=True,
                       env=dict(self.env, **env), stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def commit(self, path, text, subject, days=0):
        full = os.path.join(self.up, path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w") as f:
            f.write(text)
        when = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S+00:00")
        self.git(self.up, "add", "-A")
        self.git(self.up, "commit", "-q", "-m", subject, GIT_AUTHOR_DATE=when, GIT_COMMITTER_DATE=when)

    def run_review(self, *args, code=0):
        r = subprocess.run([sys.executable, SCRIPT, "--manifest", self.manifest, "--local", os.path.join(self.tmp, "none.json")]
                           + list(args), env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        self.assertEqual((r.returncode, r.stderr), (code, ""), r.stdout)
        return r.stdout

    def test_lists_what_changed_since_the_last_review(self):
        # Nothing in the last 30 days: the first review has nothing to show.
        self.assertTrue(self.run_review("list").rstrip().endswith("RESULT: nothing new in 1 sources"))
        self.run_review("mark")
        self.commit("skills/used/SKILL.md", "---\nname: used\ndescription: A skill we use.\n---\nv2\n", "used: ask before deleting")
        self.commit("skills/used/scripts/run.sh", "echo hi\n", "used: add a script")
        self.commit("skills/fresh/SKILL.md", "---\nname: fresh\ndescription: >-\n  A brand new skill,\n  folded.\n---\n", "add fresh")
        self.commit("skills/other/SKILL.md", "---\nname: other\ndescription: Not ours.\n---\nv2\n", "other: reword")
        self.commit("skills/idea/SKILL.md", "---\nname: idea\ndescription: The idea ours grew from.\n---\nv2\n", "idea: a better step")
        self.commit("docs/notes.md", "more notes\n", "docs: unrelated")
        out = self.run_review("list")
        self.assertIn("since the last review", out)
        self.assertIn("the clone is 6 commits behind upstream", out)  # it fetched, and didn't pull
        self.assertIn("#### used (`skills/used`, linked as it ships): 2 commits, 2 files", out)
        self.assertIn("**scripts or config changed**: `skills/used/scripts/run.sh`", out)
        self.assertIn("used: ask before deleting", out)
        self.assertIn("- **new**: `skills/fresh`", out)
        self.assertIn("A brand new skill, folded.", out)
        self.assertIn("changed, with the number of commits (1 skills): `other` 1", out)
        self.assertIn("#### our `mine` is related to `skills/idea`: 1 commit", out)
        self.assertIn("idea: a better step", out)
        self.assertNotIn("docs: unrelated", out)
        self.assertTrue(out.rstrip().endswith("RESULT: 5 commits to review in 1 of 1 sources (theirs)"))
        # Until it's filed or marked, the next list shows the same changes.
        self.assertIn("RESULT: 5 commits", self.run_review("list"))
        self.assertIn("RESULT: marked 1 sources reviewed", self.run_review("mark"))
        self.assertIn("RESULT: nothing new", self.run_review("list"))
        head = subprocess.run(["git", "-C", self.clone, "rev-parse", "HEAD"], stdout=subprocess.PIPE, universal_newlines=True)
        self.assertNotIn(head.stdout.strip(), self.read_state()["sources"]["theirs"]["commit"])  # the clone was never pulled

    def read_state(self):
        with open(os.path.join(self.home, ".local", "state", "allthatstack", "upstream-review.json")) as f:
            return json.load(f)

    def test_first_review_looks_back_some_days(self):
        self.commit("skills/used/SKILL.md", "v2\n", "used: recent change", days=3)
        out = self.run_review("list", "--days", "10")
        self.assertIn("first review, the last 10 days", out)
        self.assertIn("used: recent change", out)
        self.assertNotIn("add used", out)

    def test_file_makes_one_card_and_records_the_review(self):
        self.commit("skills/used/SKILL.md", "v2\n", "used: change")
        body = os.path.join(self.tmp, "body.md")
        with open(body, "w") as f:
            f.write("## Summary\n\nOne change.\n")
        self.assertIn("RESULT: failed (no list)", self.run_review("file", "--title", "T", "--body", body, code=1))
        self.run_review("list")
        self.assertIn("RESULT: dry run", self.run_review("file", "--title", "T", "--body", body, "--dry-run"))
        self.assertFalse(os.path.exists(self.gh_log))
        self.assertIn("RESULT: filed https://github.com/me/planning/issues/9", self.run_review("file", "--title", "T", "--body", body))
        with open(self.gh_log) as f:
            calls = [json.loads(line) for line in f]
        self.assertEqual(calls[0][:6], ["issue", "create", "--repo", "me/planning", "--title", "T"])
        self.assertTrue(calls[0][7].endswith("Filed by the weekly upstream review (allthatstack's upstream-review skill)."))
        self.assertEqual([c[:2] for c in calls[1:]], [["project", "item-add"], ["project", "item-edit"]])
        self.assertEqual(self.read_state()["sources"]["theirs"]["card"], "https://github.com/me/planning/issues/9")
        self.assertIn("RESULT: nothing new", self.run_review("list"))

    def test_a_source_with_no_skills_is_watched_whole(self):
        with open(self.manifest, "w") as f:
            json.dump({"sources": {"tool": {"url": "https://example.com/tool.git", "path": self.clone}}, "skills": []}, f)
        self.commit("hooks/run.py", "print(1)\n", "hook: run on every prompt")
        out = self.run_review("list")
        self.assertIn("### The whole repo", out)
        self.assertIn("**scripts or config changed**: `hooks/run.py`", out)
        self.assertIn("hook: run on every prompt", out)

    def test_decided_answers_are_listed_first(self):
        settings = os.path.join(self.home, ".config", "allthatstack", "upstream-review.json")
        with open(settings) as f:
            data = json.load(f)
        data["decided"] = ["2026-12-07: `other` stays out.", "2026-12-07: leave `fresh` alone."]
        with open(settings, "w") as f:
            json.dump(data, f)
        self.commit("skills/used/SKILL.md", "v2\n", "used: change")
        out = self.run_review("list")
        heading = "## Already decided (don't raise these again unless something new changes the reason)"
        self.assertIn(heading + "\n\n- 2026-12-07: `other` stays out.\n- 2026-12-07: leave `fresh` alone.\n", out)
        self.assertLess(out.index(heading), out.index("## theirs"))
        # No settings file: nothing decided, and the list still runs.
        os.remove(settings)
        self.assertNotIn("Already decided", self.run_review("list"))
        # A broken list fails, so no answer is quietly dropped.
        with open(settings, "w") as f:
            json.dump({"decided": "not a list"}, f)
        self.assertIn("RESULT: failed (settings)", self.run_review("list", code=1))

    def test_a_missing_clone_is_skipped(self):
        shutil.rmtree(self.clone)
        out = self.run_review("list")
        self.assertIn("No clone at", out)
        self.assertTrue(out.rstrip().endswith("RESULT: nothing new in 1 sources"))


if __name__ == "__main__":
    unittest.main()
