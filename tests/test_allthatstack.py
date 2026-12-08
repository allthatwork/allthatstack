"""Runs the sync against a throwaway home folder and local fixture repos. No network, never the
real home folder. Run with: python3 -m unittest discover -s tests"""

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import allthatstack  # noqa: E402

GIT_ENV = dict(os.environ, GIT_AUTHOR_NAME="test", GIT_AUTHOR_EMAIL="test@users.noreply.github.com",
               GIT_COMMITTER_NAME="test", GIT_COMMITTER_EMAIL="test@users.noreply.github.com",
               GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
os.environ.update({k: GIT_ENV[k] for k in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM")})

SKILL = "---\nname: %s\ndescription: %s fixture.\n---\n\n# %s\n\nSee `.cursor/skills/%s/` and [the playbook](../other/playbook.md).\n"


def git(*args):
    subprocess.run(("git",) + args, env=GIT_ENV, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def make_repo(path, files):
    """A git repo at path holding files ({relative path: text})."""
    os.makedirs(path)
    git("init", "-q", "-b", "main", path)
    for rel, text in files.items():
        full = os.path.join(path, rel)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w") as f:
            f.write(text)
    git("-C", path, "add", "-A")
    git("-C", path, "commit", "-q", "-m", "fixture")


def tree(root):
    """Every path under root, each link's target and each file's text, for before and after."""
    out = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d != ".git"]
        for name in sorted(dirnames + filenames):
            full = os.path.join(dirpath, name)
            rel = os.path.relpath(full, root)
            if os.path.islink(full):
                out[rel] = "-> " + os.readlink(full)
            elif os.path.isfile(full):
                with open(full, "rb") as f:
                    out[rel] = f.read()
            else:
                out[rel] = "dir"
    return out


class SyncTest(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="allthatstack-test-"))
        self.addCleanup(shutil.rmtree, self.tmp)
        self.home = os.path.join(self.tmp, "home")
        self.upstream = os.path.join(self.tmp, "upstream")
        for folder in (".claude/skills", ".codex/skills"):
            os.makedirs(os.path.join(self.home, folder))
        make_repo(os.path.join(self.upstream, "multi"), {
            "skills/alpha/SKILL.md": SKILL % ("alpha", "Alpha", "Alpha", "alpha"),
            "skills/alpha/references/notes.md": "notes\n",
            "skills/beta/SKILL.md": "---\nname: beta\ndescription: Beta.\ndisable-model-invocation: false\n---\n\nSee `.cursor/skills/beta/`.\nAnd [this](../other/playbook.md).\n",
            "skills/beta/agents/openai.yaml": "interface:\n  display_name: Beta\ndependencies: []\n",
            "skills/beta/agents/icon.svg": "<svg/>\n",
            "skills/beta/scripts/run.sh": "echo hi\n",
            "skills/other/playbook.md": "playbook\n",
            "skills/gamma/SKILL.md": SKILL % ("gamma", "Gamma", "Gamma", "gamma"),
        })
        make_repo(os.path.join(self.upstream, "solo"), {"SKILL.md": SKILL % ("solo", "Solo", "Solo", "solo")})
        self.manifest = os.path.join(self.tmp, "stack.json")
        self.local = os.path.join(self.home, ".config", "allthatstack", "stack.local.json")
        self.write_manifest()

    def write_manifest(self, rewrites=None, skills=None):
        data = {
            "sources": {
                "multi": {"url": os.path.join(self.upstream, "multi"), "path": "~/.agents/sources/multi"},
                "solo": {"url": os.path.join(self.upstream, "solo"), "path": "~/.agents/skills/solo"},
            },
            "skills": skills if skills is not None else [
                {"name": "alpha", "source": "multi", "folder": "skills/alpha"},
                {"name": "beta", "source": "multi", "folder": "skills/beta", "mode": "name-only",
                 "rewrites": rewrites if rewrites is not None else [
                     {"find": ".cursor/skills/", "replace": ".agents/skills/"},
                     {"find": "](../other/playbook.md)", "replace": "]({clone}/skills/other/playbook.md)"},
                 ]},
                {"name": "solo", "source": "solo"},
            ],
        }
        with open(self.manifest, "w") as f:
            json.dump(data, f)

    def write_local(self, data):
        os.makedirs(os.path.dirname(self.local), exist_ok=True)
        with open(self.local, "w") as f:
            json.dump(data, f)

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = allthatstack.main(list(args) + ["--home", self.home, "--manifest", self.manifest])
        return code, out.getvalue(), err.getvalue()

    def sync(self, *extra):
        return self.run_cli("sync", *extra)

    def p(self, *parts):
        return os.path.join(self.home, *parts)

    def test_links_for_each_harness(self):
        code, out, err = self.sync()
        self.assertEqual(code, 0, err)
        clone = self.p(".agents/sources/multi")
        self.assertEqual(os.readlink(self.p(".agents/skills/alpha")), os.path.join(clone, "skills/alpha"))
        for name in ("alpha", "beta", "solo"):
            for harness in (".claude/skills", ".codex/skills"):
                self.assertEqual(os.readlink(self.p(harness, name)), self.p(".agents/skills", name))
        # A one-skill repo cloned in place: the folder itself, no link of its own.
        self.assertTrue(os.path.isdir(self.p(".agents/skills/solo/.git")))
        self.assertFalse(os.path.islink(self.p(".agents/skills/solo")))
        # Skills the manifest doesn't name stay out of every harness.
        self.assertFalse(os.path.lexists(self.p(".agents/skills/gamma")))

    def test_harness_not_installed_gets_no_folder(self):
        shutil.rmtree(self.p(".codex"))
        code, _, err = self.sync()
        self.assertEqual(code, 0, err)
        self.assertFalse(os.path.exists(self.p(".codex")))
        self.assertTrue(os.path.islink(self.p(".claude/skills/alpha")))

    def test_name_only_build(self):
        self.assertEqual(self.sync()[0], 0)
        beta = self.p(".agents/skills/beta")
        src = self.p(".agents/sources/multi/skills/beta")
        self.assertTrue(os.path.isdir(beta) and not os.path.islink(beta))
        with open(os.path.join(beta, "SKILL.md")) as f:
            text = f.read()
        header = text.split("---\n")[1]
        # The flag is set once, in the header, and upstream's own value is dropped.
        self.assertEqual(header.count("disable-model-invocation"), 1)
        self.assertIn("disable-model-invocation: true\n", header)
        with open(os.path.join(beta, "agents/openai.yaml")) as f:
            self.assertEqual(f.read(), "policy:\n  allow_implicit_invocation: false\n")
        self.assertEqual(os.readlink(os.path.join(beta, "agents/icon.svg")), os.path.join(src, "agents/icon.svg"))
        self.assertEqual(os.readlink(os.path.join(beta, "scripts")), os.path.join(src, "scripts"))
        self.assertTrue(os.path.isfile(os.path.join(beta, allthatstack.MARKER)))
        # The clone itself is untouched.
        self.assertEqual(subprocess.run(["git", "-C", self.p(".agents/sources/multi"), "status", "--porcelain"],
                                        stdout=subprocess.PIPE, universal_newlines=True).stdout, "")

    def test_each_rewrite_applied(self):
        self.assertEqual(self.sync()[0], 0)
        with open(self.p(".agents/skills/beta/SKILL.md")) as f:
            text = f.read()
        self.assertIn("See `.agents/skills/beta/`.", text)
        self.assertNotIn(".cursor", text)
        playbook = self.p(".agents/sources/multi/skills/other/playbook.md")
        self.assertIn("[this](%s)" % playbook, text)
        self.assertTrue(os.path.isfile(playbook))

    def test_missing_rewrite_target_fails_loudly(self):
        self.assertEqual(self.sync()[0], 0)
        before = tree(self.p(".agents/skills/beta"))
        self.write_manifest(rewrites=[{"find": "text upstream removed", "replace": "x"}])
        code, out, err = self.sync()
        self.assertEqual(code, 1)
        self.assertIn("text upstream removed", err)
        self.assertIn("beta", err)
        # The last good build stays, and the other skills were still synced.
        self.assertEqual(tree(self.p(".agents/skills/beta")), before)
        self.assertTrue(os.path.islink(self.p(".claude/skills/alpha")))

    def test_rewrite_count_must_match(self):
        self.write_manifest(rewrites=[{"find": ".cursor/skills/", "replace": "x", "count": 2}])
        code, _, err = self.sync()
        self.assertEqual(code, 1)
        self.assertIn("found 1", err)
        self.assertFalse(os.path.lexists(self.p(".agents/skills/beta")))

    def test_plain_folder_in_the_way_is_moved_not_deleted(self):
        os.makedirs(self.p(".claude/skills/alpha"))
        with open(self.p(".claude/skills/alpha/SKILL.md"), "w") as f:
            f.write("an old copy\n")
        os.makedirs(self.p(".agents/skills/beta"))
        with open(self.p(".agents/skills/beta/SKILL.md"), "w") as f:
            f.write("a hand-made beta\n")
        code, out, err = self.sync()
        self.assertEqual(code, 0, err)
        replaced = [d for d in os.listdir(self.p(".agents")) if d.startswith("replaced-")]
        self.assertEqual(len(replaced), 1)
        moved = self.p(".agents", replaced[0])
        with open(os.path.join(moved, ".claude-alpha/SKILL.md")) as f:
            self.assertEqual(f.read(), "an old copy\n")
        with open(os.path.join(moved, "beta/SKILL.md")) as f:
            self.assertEqual(f.read(), "a hand-made beta\n")
        self.assertTrue(os.path.islink(self.p(".claude/skills/alpha")))
        self.assertTrue(os.path.isfile(self.p(".agents/skills/beta", allthatstack.MARKER)))

    def test_clone_in_the_skills_folder_moves_to_its_new_place(self):
        # A one-skill repo used to be cloned where its skill's link goes. Its manifest entry moves
        # the clone to ~/.agents/sources and links the packaged folder inside it instead.
        solo = os.path.join(self.upstream, "solo")
        os.makedirs(os.path.join(solo, "skills/solo"))
        with open(os.path.join(solo, "skills/solo/SKILL.md"), "w") as f:
            f.write(SKILL % ("solo", "Packaged solo", "Solo", "solo"))
        git("-C", solo, "add", "-A")
        git("-C", solo, "commit", "-q", "-m", "package the skill")
        self.assertEqual(self.sync()[0], 0)
        self.assertTrue(os.path.isdir(self.p(".agents/skills/solo/.git")))
        with open(self.manifest) as f:
            data = json.load(f)
        data["sources"]["solo"]["path"] = "~/.agents/sources/solo"
        data["skills"][2]["folder"] = "skills/solo"
        with open(self.manifest, "w") as f:
            json.dump(data, f)
        before = tree(self.home)
        code, out, err = self.sync("--dry-run")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("move: the clone at %s to %s" % (self.p(".agents/skills/solo"), self.p(".agents/sources/solo")), out)
        self.assertEqual(tree(self.home), before)
        code, out, err = self.sync()
        self.assertEqual((code, err), (0, ""))
        self.assertNotIn("clone:", out)
        self.assertTrue(os.path.isdir(self.p(".agents/sources/solo/.git")))
        self.assertEqual(os.readlink(self.p(".agents/skills/solo")), self.p(".agents/sources/solo/skills/solo"))
        self.assertEqual(os.readlink(self.p(".claude/skills/solo")), self.p(".agents/skills/solo"))
        self.assertFalse([d for d in os.listdir(self.p(".agents")) if d.startswith("replaced-")])
        self.assertEqual(self.sync(), (0, "", ""))

    def test_clone_of_another_repo_is_not_moved(self):
        with open(self.manifest) as f:
            data = json.load(f)
        data["sources"]["solo"]["path"] = "~/.agents/sources/solo"
        with open(self.manifest, "w") as f:
            json.dump(data, f)
        make_repo(self.p(".agents/skills/solo"), {"SKILL.md": "someone else's\n"})
        code, out, err = self.sync()
        self.assertEqual((code, err), (0, ""))
        self.assertIn("clone: %s" % os.path.join(self.upstream, "solo"), out)
        replaced = [d for d in os.listdir(self.p(".agents")) if d.startswith("replaced-")]
        self.assertEqual(len(replaced), 1)
        self.assertTrue(os.path.isdir(self.p(".agents", replaced[0], "solo/.git")))
        self.assertEqual(os.readlink(self.p(".agents/skills/solo")), self.p(".agents/sources/solo"))

    def test_second_run_changes_nothing(self):
        self.assertEqual(self.sync()[0], 0)
        before = tree(self.home)
        code, out, err = self.sync()
        self.assertEqual((code, out, err), (0, "", ""))
        self.assertEqual(tree(self.home), before)
        self.assertEqual(self.sync("--dry-run"), (0, "", ""))

    def test_upstream_change_rebuilds_name_only(self):
        self.assertEqual(self.sync()[0], 0)
        up = os.path.join(self.upstream, "multi")
        with open(os.path.join(up, "skills/beta/SKILL.md"), "a") as f:
            f.write("A new line.\n")
        git("-C", up, "commit", "-q", "-am", "change")
        code, out, _ = self.sync()
        self.assertEqual(code, 0)
        self.assertIn("build: ", out)
        with open(self.p(".agents/skills/beta/SKILL.md")) as f:
            self.assertIn("A new line.", f.read())

    def test_dry_run_changes_nothing(self):
        before = tree(self.home)
        code, out, _ = self.sync("--dry-run")
        self.assertEqual(code, 0)
        self.assertIn("clone: ", out)
        self.assertEqual(tree(self.home), before)

    def test_folder_built_by_the_old_script_is_adopted(self):
        self.assertEqual(self.sync()[0], 0)
        beta = self.p(".agents/skills/beta")
        os.rename(os.path.join(beta, allthatstack.MARKER), os.path.join(beta, ".agents-sync-wrapped"))
        before = tree(self.home)
        self.assertEqual(self.sync(), (0, "", ""))
        self.assertEqual(tree(self.home), before)

    def test_missing_skill_leaves_link_alone(self):
        self.assertEqual(self.sync()[0], 0)
        up = os.path.join(self.upstream, "multi")
        git("-C", up, "mv", "skills/alpha", "skills/alpha2")
        git("-C", up, "commit", "-q", "-m", "move")
        code, _, err = self.sync()
        self.assertEqual(code, 1)
        self.assertIn("no skill at", err)
        self.assertTrue(os.path.islink(self.p(".agents/skills/alpha")))

    def test_local_manifest(self):
        make_repo(os.path.join(self.upstream, "mine"), {"skills/delta/SKILL.md": SKILL % ("delta", "D", "D", "d")})
        os.makedirs(self.p(".agents/skills/own"))
        with open(self.p(".agents/skills/own/SKILL.md"), "w") as f:
            f.write("---\nname: own\ndescription: Own.\n---\n")
        self.write_local({
            "sources": {"mine": {"url": os.path.join(self.upstream, "mine"), "path": "~/.agents/sources/mine"},
                        "tool": {"url": os.path.join(self.upstream, "solo"), "path": "~/tools/solo"}},
            "skills": [
                {"name": "delta", "source": "mine", "folder": "skills/delta", "mode": "name-only"},
                {"name": "own"},
                # A local entry replaces the public one of the same name.
                {"name": "alpha", "source": "multi", "folder": "skills/gamma"},
            ],
        })
        code, out, err = self.sync()
        self.assertEqual(code, 0, err)
        self.assertTrue(os.path.isfile(self.p(".agents/skills/delta", allthatstack.MARKER)))
        self.assertEqual(os.readlink(self.p(".codex/skills/delta")), self.p(".agents/skills/delta"))
        self.assertEqual(os.readlink(self.p(".claude/skills/own")), self.p(".agents/skills/own"))
        self.assertTrue(os.readlink(self.p(".agents/skills/alpha")).endswith("skills/gamma"))
        # A source with no skills is still cloned and kept current.
        self.assertTrue(os.path.isdir(self.p("tools/solo/.git")))

    def test_bad_manifest_exits_2(self):
        self.write_manifest(skills=[{"name": "x", "source": "nowhere"}])
        code, _, err = self.sync()
        self.assertEqual(code, 2)
        self.assertIn("nowhere", err)

    def test_doctor(self):
        code, out, _ = self.run_cli("doctor")
        self.assertEqual(code, 1)
        self.assertIn("missing (3)", out)
        self.assertIn("absent", out)
        self.assertEqual(self.sync()[0], 0)
        os.unlink(self.p(".codex/skills/alpha"))
        code, out, _ = self.run_cli("doctor")
        self.assertEqual(code, 1)
        claude, codex = out.split("Codex (")[0], out.split("Codex (")[1].split("Pi (")[0]
        self.assertIn("linked (3)", claude)
        self.assertIn("alpha (no link in ~/.codex/skills)", codex)
        self.assertIn("current", out)
        self.assertEqual(self.sync()[0], 0)
        code, out, _ = self.run_cli("doctor")
        self.assertEqual(code, 0, out)

    def test_hermes(self):
        os.makedirs(self.p(".hermes/skills/writing/solo"))
        with open(self.p(".hermes/skills/writing/solo/SKILL.md"), "w") as f:
            f.write("---\nname: solo\ndescription: Hermes's own.\n---\n")
        config = "model:\n  default: x\nskills:\n  external_dirs:\n    - plugins/other/skills\n  template_vars: true\nother: 1\n"
        with open(self.p(".hermes/config.yaml"), "w") as f:
            f.write(config)
        # Off until the local manifest opts in.
        self.assertEqual(self.sync()[0], 0)
        self.assertFalse(os.path.exists(self.p(".agents/hermes-skills")))
        self.write_local({"hermes": True})
        code, out, err = self.sync()
        self.assertEqual(code, 0, err)
        view = self.p(".agents/hermes-skills")
        # Link skills only: no name-only skill, and not one Hermes already has.
        self.assertEqual(sorted(os.listdir(view)), ["alpha"])
        alpha = os.path.join(view, "alpha")
        self.assertFalse(os.path.islink(os.path.join(alpha, "SKILL.md")))
        with open(os.path.join(alpha, "SKILL.md")) as f:
            self.assertNotIn("disable-model-invocation", f.read())
        self.assertEqual(os.readlink(os.path.join(alpha, "references")),
                         self.p(".agents/sources/multi/skills/alpha/references"))
        with open(self.p(".hermes/config.yaml")) as f:
            self.assertEqual(f.read(), config.replace("    - plugins/other/skills\n",
                                                      "    - plugins/other/skills\n    - ~/.agents/hermes-skills\n"))
        self.assertEqual(self.sync(), (0, "", ""))
        code, out, _ = self.run_cli("doctor")
        hermes = out.split("Hermes (")[1]
        self.assertIn("linked (1): alpha", hermes)
        self.assertIn("Hermes's own copy (1, in ~/.hermes/skills): solo", hermes)
        self.assertIn("name-only", hermes)

    def test_hermes_config_without_skills(self):
        os.makedirs(self.p(".hermes"))
        with open(self.p(".hermes/config.yaml"), "w") as f:
            f.write("model: x\n")
        self.write_local({"hermes": True})
        self.assertEqual(self.sync()[0], 0)
        with open(self.p(".hermes/config.yaml")) as f:
            self.assertEqual(f.read(), "model: x\nskills:\n  external_dirs:\n    - ~/.agents/hermes-skills\n")

    def test_public_manifest_is_valid(self):
        here = os.path.dirname(HERE)
        sources, skills, hermes = allthatstack.load_stack(self.home, os.path.join(here, "stack.json"),
                                                         os.path.join(self.tmp, "none.json"))
        self.assertFalse(hermes)
        self.assertEqual(len(skills), 21)
        self.assertEqual(sum(s["mode"] == "name-only" for s in skills), 10)
        for skill in skills:
            if skill["source"] == allthatstack.SELF:
                self.assertTrue(os.path.isfile(os.path.join(skill["src"], "SKILL.md")), skill["name"])

    def test_skill_in_this_repo(self):
        os.makedirs(os.path.join(self.tmp, "skills", "delta"))
        with open(os.path.join(self.tmp, "skills", "delta", "SKILL.md"), "w") as f:
            f.write(SKILL % ("delta", "Delta", "Delta", "delta"))
        self.write_manifest(skills=[{"name": "delta", "source": "self", "folder": "skills/delta"}])
        code, out, err = self.sync()
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(os.readlink(self.p(".agents/skills/delta")), os.path.join(self.tmp, "skills", "delta"))
        self.assertEqual(os.readlink(self.p(".claude/skills/delta")), self.p(".agents/skills/delta"))
        self.assertIn("(this repo)", self.run_cli("list")[1])
        self.assertEqual(self.sync(), (0, "", ""))

    def test_source_named_self_is_refused(self):
        self.write_local({"sources": {"self": {"url": "x", "path": "~/x"}}})
        self.assertEqual(self.sync()[0], 2)


if __name__ == "__main__":
    unittest.main()
