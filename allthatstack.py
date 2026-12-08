#!/usr/bin/env python3
"""allthatstack: one set of agent skills for every harness.

Reads stack.json (and your own stack.local.json), keeps every upstream repo as a git clone, and
makes the chosen skills visible to Claude Code, Codex, Pi, agy and Hermes. Upstream skills are
pulled, never copied.

    allthatstack.py sync [--dry-run]   clone or pull the sources, then link and build the skills
    allthatstack.py doctor             per harness: what is linked, what is missing, stale sources
    allthatstack.py list               the skills in the manifest and where each one comes from

Where things go:

    ~/.agents/skills/<name>    a symlink into the clone (mode "link"), or a folder the sync builds
                               (mode "name-only"). Pi and agy read this folder directly. A skill
                               with source "self" ships in this repo (skills/<name>) and links here.
    ~/.claude/skills/<name>    a symlink to ~/.agents/skills/<name> (Claude Code)
    ~/.codex/skills/<name>     a symlink to ~/.agents/skills/<name> (Codex)
    ~/.agents/hermes-skills    built folders for Hermes, when "hermes": true is in stack.local.json

A name-only skill runs only when you ask for it by name. Its folder holds a rewritten SKILL.md
(disable-model-invocation: true, which Claude Code and Pi read), agents/openai.yaml with only
policy.allow_implicit_invocation: false (Codex), and symlinks into the clone for everything else.

Nothing is ever deleted: a plain file or folder in the way moves to ~/.agents/replaced-<date>/.
Never edit a clone in place: a local change makes its pull fail.

Exit 0: done. Exit 1: something failed (stderr says what) and the other steps still ran.
Exit 2: the manifest can't be used. Needs Python 3.9 or later and git, nothing else.
"""

import argparse
import datetime
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

MARKER = ".allthatstack-built"
# Folders built by the script this tool grew out of carry its marker. They count as ours too.
MARKERS = (MARKER, ".agents-sync-wrapped")
FLAG = "disable-model-invocation"
# Only the policy: Codex drops the whole file on any type error, and the rest is cosmetic.
CODEX_POLICY = "policy:\n  allow_implicit_invocation: false\n"
HARNESS_DIRS = (("Claude Code", ".claude/skills"), ("Codex", ".codex/skills"))
HERMES_VIEW = "~/.agents/hermes-skills"
# The source name for skills that ship in this repo (skills/<name>), beside stack.json.
SELF = "self"


class ManifestError(Exception):
    pass


class BuildError(Exception):
    pass


def expand(path, home):
    """A manifest path, which starts with ~/ or is absolute."""
    if path == "~" or path.startswith("~/"):
        return os.path.normpath(home + path[1:])
    if os.path.isabs(path):
        return os.path.normpath(path)
    raise ManifestError("path %r must start with ~/ or /" % path)


def read_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError) as e:
        raise ManifestError("can't read %s: %s" % (path, e))
    if not isinstance(data, dict):
        raise ManifestError("%s must hold a JSON object" % path)
    return data


def load_stack(home, manifest, local):
    """Merge the public manifest with the local one. A local entry replaces a public entry of
    the same name. Returns (sources, skills, hermes)."""
    sources, raw, hermes = {}, {}, False
    for path in [manifest] + ([local] if os.path.exists(local) else []):
        data = read_json(path)
        for name, src in data.get("sources", {}).items():
            if not isinstance(src, dict) or not isinstance(src.get("url"), str) or not isinstance(src.get("path"), str):
                raise ManifestError("%s: source %r needs a url and a path" % (path, name))
            if name == SELF:
                raise ManifestError('%s: "%s" is reserved for skills in this repo' % (path, SELF))
            sources[name] = dict(src, name=name, path=expand(src["path"], home))
        for skill in data.get("skills", []):
            if not isinstance(skill, dict) or not isinstance(skill.get("name"), str):
                raise ManifestError("%s: every skill needs a name" % path)
            raw[skill["name"]] = (path, skill)
        hermes = bool(data.get("hermes", hermes))

    skills = []
    for name, (path, skill) in raw.items():
        where = "%s: skill %r" % (path, name)
        if not re.match(r"^[A-Za-z0-9_][A-Za-z0-9._-]*$", name):
            raise ManifestError("%s: the name must be a plain folder name" % where)
        mode = skill.get("mode", "link")
        if mode not in ("link", "name-only"):
            raise ManifestError('%s: mode must be "link" or "name-only"' % where)
        dest = os.path.join(home, ".agents", "skills", name)
        source = skill.get("source")
        folder = skill.get("folder", "")
        if source is None:
            # No source: a folder you keep yourself in ~/.agents/skills. Only the harness links.
            src = dest
        elif source == SELF:
            # A skill that ships in this repo, beside the public manifest. Not pulled by the sync:
            # it is the repo you run the sync from.
            if not isinstance(folder, str) or not folder or os.path.isabs(folder) or ".." in folder.split("/"):
                raise ManifestError("%s: folder must be a path inside this repo" % where)
            src = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(manifest)), folder))
        elif source not in sources:
            raise ManifestError("%s: no source named %r" % (where, source))
        elif not isinstance(folder, str) or os.path.isabs(folder) or ".." in folder.split("/"):
            raise ManifestError("%s: folder must be a path inside the source" % where)
        else:
            src = os.path.normpath(os.path.join(sources[source]["path"], folder))
        rewrites = skill.get("rewrites", [])
        for rw in rewrites:
            if not (isinstance(rw, dict) and isinstance(rw.get("find"), str) and rw["find"]
                    and isinstance(rw.get("replace"), str) and isinstance(rw.get("count", 1), int)):
                raise ManifestError("%s: a rewrite needs find, replace and an optional count" % where)
        related = skill.get("related", [])
        if not isinstance(related, list) or not all(
                isinstance(r, dict) and r.get("source") in sources and isinstance(r.get("folder"), str) and r["folder"]
                for r in related):
            raise ManifestError("%s: related must list {source, folder} with a known source" % where)
        if mode == "name-only" and src == dest:
            raise ManifestError("%s: a name-only skill needs a source outside ~/.agents/skills" % where)
        if rewrites and mode != "name-only":
            raise ManifestError("%s: only a name-only skill can have rewrites" % where)
        root = os.path.dirname(os.path.abspath(manifest)) if source == SELF else sources.get(source, {}).get("path")
        skills.append({"name": name, "mode": mode, "source": source, "folder": folder, "src": src, "root": root,
                       "dest": dest, "rewrites": rewrites, "job": skill.get("job", ""), "related": related})
    return sources, skills, hermes


def set_name_only(text):
    """SKILL.md with disable-model-invocation: true as the last line of its header."""
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    if not lines or lines[0] != "---":
        raise BuildError("SKILL.md doesn't start with a --- header")
    out, closed = [lines[0]], False
    for line in lines[1:]:
        if not closed and line.startswith(FLAG + ":"):
            continue
        if not closed and line == "---":
            out.append(FLAG + ": true")
            closed = True
        out.append(line)
    if not closed:
        raise BuildError("SKILL.md's header never closes")
    return "\n".join(out) + "\n"


def read_tree(root):
    """A folder as {relative path: (kind, content)}: each file's bytes, each link's target."""
    tree = {}
    for dirpath, dirnames, filenames in os.walk(root):
        for name in dirnames + filenames:
            full = os.path.join(dirpath, name)
            rel = os.path.relpath(full, root)
            if os.path.islink(full):
                tree[rel] = ("link", os.readlink(full))
            elif os.path.isdir(full):
                tree[rel] = ("dir", None)
            else:
                with open(full, "rb") as f:
                    tree[rel] = ("file", f.read())
    return tree


def is_ours(path):
    return (os.path.isdir(path) and not os.path.islink(path)
            and any(os.path.isfile(os.path.join(path, m)) for m in MARKERS))


def is_current(path, tree):
    def strip(t):
        return {k: v for k, v in t.items() if k not in MARKERS}
    return is_ours(path) and strip(read_tree(path)) == strip(tree)


def add_external_dir(text, entry, same):
    """Hermes's config.yaml with entry added to skills.external_dirs, or None when an item that
    same() accepts is already there. Edits the text and leaves every other line as it was."""
    lines = text.splitlines(True)
    top = next((i for i, line in enumerate(lines) if re.match(r"skills:\s*(#.*)?$", line)), None)
    if top is None:
        gap = "" if not text or text.endswith("\n") else "\n"
        return text + gap + "skills:\n  external_dirs:\n    - %s\n" % entry
    end = top + 1
    while end < len(lines) and (not lines[end].strip() or lines[end][0] in " \t#"):
        end += 1
    children = [line for line in lines[top + 1:end] if line.strip() and not line.lstrip().startswith("#")]
    indent = re.match(r"\s*", children[0]).group() if children else "  "
    key = next((i for i in range(top + 1, end)
                if re.match(re.escape(indent) + r"external_dirs:", lines[i])), None)
    if key is None:
        lines[top + 1:top + 1] = [indent + "external_dirs:\n", indent + "  - %s\n" % entry]
        return "".join(lines)
    value = re.sub(r"\s+#.*$", "", lines[key].split(":", 1)[1]).strip()
    if value == "[]":
        lines[key:key + 1] = [indent + "external_dirs:\n", indent + "  - %s\n" % entry]
        return "".join(lines)
    if value:
        raise BuildError("skills.external_dirs isn't a plain list")
    last, item_indent = key, indent + "  "
    for i in range(key + 1, end):
        item = re.match(r"(\s*)-\s+(.*?)(\s+#.*)?$", lines[i].rstrip("\n"))
        if item and len(item.group(1)) >= len(indent):
            if same(item.group(2).strip("\"'")):
                return None
            last, item_indent = i, item.group(1)
        elif lines[i].strip() and not lines[i].lstrip().startswith("#"):
            break
    if not lines[last].endswith("\n"):
        lines[last] += "\n"
    lines.insert(last + 1, "%s- %s\n" % (item_indent, entry))
    return "".join(lines)


class Stack:
    def __init__(self, home, manifest, local, dry=False):
        self.home = home
        self.dry = dry
        self.failed = False
        self.sources, self.skills, self.hermes = load_stack(home, manifest, local)
        self.agents = os.path.join(home, ".agents")
        self.hermes_config = os.path.join(home, ".hermes", "config.yaml")
        self.hermes_view = expand(HERMES_VIEW, home)

    def say(self, text):
        print(text)

    def fail(self, text):
        print("allthatstack: " + text, file=sys.stderr)
        self.failed = True

    def short(self, path):
        return "~" + path[len(self.home):] if path.startswith(self.home + os.sep) else path

    def git(self, *args):
        env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
        return subprocess.run(("git",) + args, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              universal_newlines=True)

    def behind(self, path):
        """How many commits the clone is behind its upstream after a fetch. None: can't tell."""
        if self.git("-C", path, "fetch", "-q").returncode:
            return None
        count = self.git("-C", path, "rev-list", "--count", "HEAD..@{u}")
        return int(count.stdout.strip() or 0) if count.returncode == 0 else None

    def old_clone(self, src):
        """A clone of src that sits where one of its skills now links from: a one-skill repo that
        used to be cloned into ~/.agents/skills, whose manifest entry now puts the clone elsewhere
        and links a folder inside it. None when there is no such clone."""
        def plain(url):
            url = url.rstrip("/")
            return url[:-4] if url.endswith(".git") else url
        for skill in self.skills:
            old = skill["dest"]
            if (skill["source"] == src["name"] and old != src["path"] and not os.path.islink(old)
                    and os.path.isdir(os.path.join(old, ".git"))):
                was = self.git("-C", old, "config", "--get", "remote.origin.url")
                if was.returncode == 0 and plain(was.stdout.strip()) == plain(src["url"]):
                    return old
        return None

    # 1: clone or pull every source.
    def sync_sources(self):
        for src in self.sources.values():
            path, url = src["path"], src["url"]
            old = None if os.path.lexists(path) else self.old_clone(src)
            if old:
                # Moved, not cloned again: the link step then finds the skill's place free.
                self.say("move: the clone at %s to %s" % (old, path))
                if self.dry:
                    continue
                os.makedirs(os.path.dirname(path), exist_ok=True)
                shutil.move(old, path)
            if not os.path.lexists(path):
                self.say("clone: %s into %s" % (url, path))
                if not self.dry:
                    os.makedirs(os.path.dirname(path), exist_ok=True)
                    done = self.git("clone", "-q", url, path)
                    if done.returncode:
                        self.fail("can't clone %s: %s" % (url, done.stderr.strip()))
            elif not os.path.isdir(os.path.join(path, ".git")):
                self.fail("%s isn't a git clone, so it isn't kept current. Move it aside and run the sync again." % path)
            elif self.dry:
                behind = self.behind(path)
                if behind is None:
                    self.fail("can't fetch %s" % path)
                elif behind:
                    self.say("pull: %s (%d new commits)" % (path, behind))
            else:
                done = self.git("-C", path, "pull", "-q", "--ff-only")
                if done.returncode:
                    self.fail("git pull failed in %s (a local change there?): %s" % (path, done.stderr.strip()))

    def set_aside(self, path, label):
        """Move whatever is at path to ~/.agents/replaced-<date>/<label>. Returns where it went."""
        now = datetime.datetime.now()
        moved = os.path.join(self.agents, "replaced-" + now.strftime("%Y-%m-%d"), label)
        if os.path.lexists(moved):
            moved += "-" + now.strftime("%H%M%S")
        if not self.dry:
            os.makedirs(os.path.dirname(moved), exist_ok=True)
            shutil.move(path, moved)
        return moved

    def link(self, path, target, label):
        """Make path a symlink to target."""
        if os.path.islink(path):
            was = os.readlink(path)
            if was == target:
                return
            self.say("relink: %s -> %s (was %s)" % (path, target, was))
            if not self.dry:
                os.unlink(path)
                os.symlink(target, path)
        elif os.path.lexists(path):
            moved = self.set_aside(path, label)
            self.say("replace: %s (moved to %s) -> %s" % (path, moved, target))
            if not self.dry:
                os.symlink(target, path)
        else:
            self.say("link: %s -> %s" % (path, target))
            if not self.dry:
                os.symlink(target, path)

    def harness_links(self, skill):
        for _, folder in HARNESS_DIRS:
            parent = os.path.join(self.home, folder)
            if os.path.isdir(parent):
                label = "%s-%s" % (folder.split("/")[0], skill["name"])
                self.link(os.path.join(parent, skill["name"]), skill["dest"], label)

    def wanted_tree(self, skill, name_only):
        """The folder the sync builds for a skill: SKILL.md as a file, the rest links into src."""
        src = skill["src"]
        with open(os.path.join(src, "SKILL.md"), "rb") as f:
            text = f.read().decode("utf-8", "surrogateescape")
        for rw in skill["rewrites"]:
            want, found = rw.get("count", 1), text.count(rw["find"])
            if found != want:
                raise BuildError("a rewrite expects %r %d time(s) in %s and found %d. Did upstream change it?"
                                 % (rw["find"], want, os.path.join(src, "SKILL.md"), found))
            text = text.replace(rw["find"], rw["replace"].replace("{clone}", skill["root"]))
        note = "Built by allthatstack from %s. Don't edit: the next sync rebuilds it.\n" % src
        tree = {MARKER: ("file", note.encode())}
        if name_only:
            text = set_name_only(text)
            tree["agents"] = ("dir", None)
            tree["agents/openai.yaml"] = ("file", CODEX_POLICY.encode())
            agents = os.path.join(src, "agents")
            for entry in os.listdir(agents) if os.path.isdir(agents) else []:
                if entry != "openai.yaml":
                    tree["agents/" + entry] = ("link", os.path.join(agents, entry))
        tree["SKILL.md"] = ("file", text.encode("utf-8", "surrogateescape"))
        for entry in os.listdir(src):
            if entry in ("SKILL.md", ".git") + MARKERS or (name_only and entry == "agents"):
                continue
            tree[entry] = ("link", os.path.join(src, entry))
        return tree

    def install(self, dest, tree, label, what):
        """Put the built folder at dest, unless the one there is already the same."""
        if is_current(dest, tree):
            return
        self.say("build: %s (%s)" % (dest, what))
        if self.dry:
            return
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        # Built beside the skills folders, so no harness reads a half-built skill.
        tmp = tempfile.mkdtemp(prefix=".build-%s." % os.path.basename(dest), dir=self.agents)
        try:
            os.chmod(tmp, 0o755)
            for rel in sorted(tree):
                kind, content = tree[rel]
                full = os.path.join(tmp, rel)
                if kind == "dir":
                    os.mkdir(full)
                elif kind == "link":
                    os.symlink(content, full)
                else:
                    with open(full, "wb") as f:
                        f.write(content)
            if os.path.islink(dest):
                os.unlink(dest)
            elif is_ours(dest):
                # Ours: only generated files and links, and rmtree never follows a link.
                shutil.rmtree(dest)
            elif os.path.lexists(dest):
                self.say("replace: %s (moved to %s)" % (dest, self.set_aside(dest, label)))
            os.rename(tmp, dest)
        except OSError:
            shutil.rmtree(tmp, ignore_errors=True)
            raise

    # 2: the shared folder and the harness links.
    def sync_skill(self, skill):
        name, src, dest = skill["name"], skill["src"], skill["dest"]
        if src == dest:
            # Already in ~/.agents/skills (a one-skill repo cloned there, or your own folder).
            if os.path.isdir(dest):
                self.harness_links(skill)
            return
        if not os.path.isfile(os.path.join(src, "SKILL.md")):
            # The clone is missing (a failed clone, or a dry run) or upstream moved the skill:
            # leave whatever is there now alone.
            if skill["source"] == SELF or not (self.dry and not os.path.lexists(self.sources[skill["source"]]["path"])):
                self.fail("no skill at %s, so %s was left as it is" % (src, name))
            return
        if skill["mode"] == "link":
            self.link(dest, src, name)
        else:
            self.install(dest, self.wanted_tree(skill, True), name, "name-only, from " + src)
        self.harness_links(skill)

    # 3: Hermes, only when stack.local.json says "hermes": true and Hermes is installed.
    def hermes_own(self):
        """Names of the skills in Hermes's own store (~/.hermes/skills). Hermes reads those before
        skills.external_dirs, so its own copy wins and the view leaves that name out."""
        root, names = os.path.join(self.home, ".hermes", "skills"), set()
        for dirpath, dirnames, filenames in os.walk(root, followlinks=True):
            if "SKILL.md" in filenames:
                names.add(os.path.basename(dirpath))
                dirnames[:] = []
            elif os.path.relpath(dirpath, root).count(os.sep) >= 3:
                dirnames[:] = []
        return names

    def hermes_skills(self):
        """The skills Hermes gets: every mode "link" skill that is on disk and that Hermes doesn't
        already have. Hermes offers every skill it can see to the model and has no "only when
        asked" switch, so name-only skills stay out."""
        own = self.hermes_own()
        return [s for s in self.skills if s["mode"] == "link" and s["name"] not in own
                and os.path.isfile(os.path.join(s["src"], "SKILL.md"))]

    def hermes_entry_is_ours(self, value):
        return expand(value, self.home) == self.hermes_view if value.startswith(("~", "/")) else False

    def sync_hermes(self):
        if not self.hermes or not os.path.isfile(self.hermes_config):
            return
        wanted = self.hermes_skills()
        for skill in wanted:
            try:
                # A real SKILL.md inside the folder: Hermes resolves symlinks and warns about a
                # skill file that lives outside the folders it was told about.
                self.install(os.path.join(self.hermes_view, skill["name"]), self.wanted_tree(skill, False),
                             "hermes-" + skill["name"], "for Hermes, from " + skill["src"])
            except (OSError, BuildError) as e:
                self.fail("can't build %s for Hermes: %s" % (skill["name"], e))
        names = {s["name"] for s in wanted}
        for entry in sorted(os.listdir(self.hermes_view)) if os.path.isdir(self.hermes_view) else []:
            path = os.path.join(self.hermes_view, entry)
            if entry not in names and is_ours(path):
                self.say("remove: %s (no longer a skill Hermes gets)" % path)
                if not self.dry:
                    shutil.rmtree(path)
        try:
            with open(self.hermes_config, encoding="utf-8") as f:
                text = f.read()
            new = add_external_dir(text, HERMES_VIEW, self.hermes_entry_is_ours)
            if new is not None:
                self.say("hermes: add %s to skills.external_dirs in %s" % (HERMES_VIEW, self.hermes_config))
                if not self.dry:
                    tmp = self.hermes_config + ".allthatstack"
                    with open(tmp, "w", encoding="utf-8") as f:
                        f.write(new)
                    shutil.copymode(self.hermes_config, tmp)
                    os.replace(tmp, self.hermes_config)
        except (OSError, ValueError, BuildError) as e:
            self.fail("can't add %s to skills.external_dirs in %s (%s). Add it there yourself."
                      % (HERMES_VIEW, self.hermes_config, e))

    def sync(self):
        self.sync_sources()
        if not self.dry:
            os.makedirs(os.path.join(self.agents, "skills"), exist_ok=True)
        for skill in self.skills:
            try:
                self.sync_skill(skill)
            except BuildError as e:
                self.fail("can't build the name-only %s, so it was left as it is: %s" % (skill["name"], e))
            except OSError as e:
                self.fail("%s: %s" % (skill["name"], e))
        self.sync_hermes()
        return 1 if self.failed else 0

    def problem(self, skill):
        """Why a skill isn't right in ~/.agents/skills, or None when it is."""
        src, dest = skill["src"], skill["dest"]
        if not os.path.isfile(os.path.join(src, "SKILL.md")):
            return "no skill at " + self.short(src)
        if src == dest:
            return None
        if skill["mode"] == "link":
            if not os.path.islink(dest):
                return "not linked"
            return None if os.readlink(dest) == src else "links to " + self.short(os.readlink(dest))
        try:
            return None if is_current(dest, self.wanted_tree(skill, True)) else "not built, or out of date"
        except (OSError, BuildError) as e:
            return "can't be built: %s" % e

    def doctor(self):
        bad = False

        def report(title, where, missing, linked, extra=()):
            nonlocal bad
            bad = bad or bool(missing)
            print("%s (%s)" % (title, where))
            print("  linked (%d): %s" % (len(linked), ", ".join(linked) or "none"))
            print("  missing (%d): %s" % (len(missing), "; ".join("%s (%s)" % m for m in missing) or "none"))
            for line in extra:
                print("  " + line)

        shared = {s["name"]: self.problem(s) for s in self.skills}
        for title, folder in HARNESS_DIRS:
            parent = os.path.join(self.home, folder)
            if not os.path.isdir(parent):
                print("%s (~/%s)\n  not installed: no such folder" % (title, folder))
                continue
            linked, missing = [], []
            for skill in self.skills:
                name, path = skill["name"], os.path.join(parent, skill["name"])
                if shared[name]:
                    missing.append((name, shared[name]))
                elif os.path.islink(path) and os.readlink(path) == skill["dest"]:
                    linked.append(name)
                else:
                    missing.append((name, "no link in ~/" + folder))
            report(title, "~/" + folder, missing, linked)
        for title in ("Pi", "agy"):
            report(title, "reads ~/.agents/skills", [(n, p) for n, p in shared.items() if p],
                   [n for n, p in shared.items() if not p])

        if not os.path.isfile(self.hermes_config):
            print("Hermes (~/.hermes)\n  not installed: no config.yaml")
        elif not self.hermes:
            print('Hermes (~/.hermes)\n  not set up: add "hermes": true to stack.local.json')
        else:
            linked, missing, own = [], [], self.hermes_own()
            for skill in self.skills:
                name = skill["name"]
                if skill["mode"] != "link" or name in own:
                    continue
                if shared[name]:
                    missing.append((name, shared[name]))
                    continue
                try:
                    current = is_current(os.path.join(self.hermes_view, name), self.wanted_tree(skill, False))
                except (OSError, BuildError):
                    current = False
                (linked if current else missing).append(name if current else (name, "not built, or out of date"))
            extra = []
            mine = sorted(s["name"] for s in self.skills if s["mode"] == "link" and s["name"] in own)
            if mine:
                extra.append("Hermes's own copy (%d, in ~/.hermes/skills): %s" % (len(mine), ", ".join(mine)))
            left_out = [s["name"] for s in self.skills if s["mode"] == "name-only"]
            if left_out:
                extra.append("left out (%d, name-only: Hermes has no only-when-asked switch): %s"
                             % (len(left_out), ", ".join(left_out)))
            try:
                with open(self.hermes_config, encoding="utf-8") as f:
                    listed = add_external_dir(f.read(), HERMES_VIEW, self.hermes_entry_is_ours) is None
            except (OSError, ValueError, BuildError):
                listed = False
            if not listed:
                bad = True
                extra.append("config: %s is not in skills.external_dirs" % HERMES_VIEW)
            report("Hermes", HERMES_VIEW, missing, linked, extra)

        print("Sources")
        for src in self.sources.values():
            path = src["path"]
            if not os.path.lexists(path):
                state, bad = "absent", True
            elif not os.path.isdir(os.path.join(path, ".git")):
                state, bad = "not a git clone", True
            else:
                behind = self.behind(path)
                state = ("can't fetch" if behind is None
                         else "stale (%d commits behind)" % behind if behind else "current")
            print("  %s  %s  %s" % (src["name"], self.short(path), state))
        return 1 if bad else 0

    def list(self):
        rows = [("SKILL", "MODE", "SOURCE", "JOB")]
        rows += [(s["name"], s["mode"], {None: "(your own folder)", SELF: "(this repo)"}.get(s["source"], s["source"]), s["job"]) for s in self.skills]
        widths = [max(len(r[i]) for r in rows) for i in range(3)]
        for row in rows:
            print("  ".join(cell.ljust(w) for cell, w in zip(row, widths)) + ("  " + row[3] if row[3] else ""))
        print()
        for src in self.sources.values():
            credit = ", ".join(x for x in (src.get("author"), src.get("license")) if x)
            print("%s: %s%s, cloned to %s" % (src["name"], src["url"], " (%s)" % credit if credit else "",
                                             self.short(src["path"])))
        return 0


def main(argv=None):
    here = os.path.dirname(os.path.abspath(__file__))
    parser = argparse.ArgumentParser(description="One set of agent skills for every harness.")
    parser.add_argument("command", choices=("sync", "doctor", "list"))
    parser.add_argument("--dry-run", action="store_true", help="sync: show what it would do and change nothing (it still fetches)")
    parser.add_argument("--manifest", default=os.path.join(here, "stack.json"), help="the manifest (default: stack.json beside this file)")
    parser.add_argument("--local", help="your own manifest (default: ~/.config/allthatstack/stack.local.json)")
    parser.add_argument("--home", default=os.path.expanduser("~"), help="use this folder as the home folder (for tests)")
    args = parser.parse_args(argv)
    home = os.path.abspath(args.home)
    local = args.local or os.path.join(home, ".config", "allthatstack", "stack.local.json")
    try:
        stack = Stack(home, args.manifest, local, dry=args.dry_run)
    except ManifestError as e:
        print("allthatstack: " + str(e), file=sys.stderr)
        return 2
    return getattr(stack, args.command)()


if __name__ == "__main__":
    sys.exit(main())
