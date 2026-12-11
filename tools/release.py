#!/usr/bin/env python3
"""The release: whether one is due, its version, its changelog, and its publication (README.md, "Releases").

  tools/release.py plan       what merging this checkout's HEAD releases (./ci.sh prints it; offline, the release
                              tags of the checkout stand for the releases); fails when adapter.yaml needs a higher
                              version than the commits say
  tools/release.py changelog VERSION
                              the CHANGELOG.md of VERSION released from HEAD (the package's)
  tools/release.py release --sha SHA [--ci CONCLUSION]
                              .github/workflows/release.yml: releases SHA (a commit of main) when it is due

No version is written by hand. The release inputs are what the package installs: adapter.yaml and the files it lists
(the version lines read as the placeholder), and the packaging (tools/package.py); README.md and CHANGELOG.md ship
in the package but are its documentation, so a change to them alone releases nothing. A release is due when an input
differs from the last published release's commit; nothing else (tests, docs, CI, mocks, tools) makes one. Its version
is the last one raised by the Conventional Commits (https://www.conventionalcommits.org) of the commits that changed an
input: a breaking change (`type!:` or a `BREAKING CHANGE:` footer) the major, `feat` the minor, anything else the
patch; below 1.0.0 a breaking change raises the minor and everything else the patch. adapter.yaml sets a floor: a new
required setting, a state format one side cannot read, or a function's contract dropped or of another major is a
breaking change. The first release is 0.1.0. A version is released once: one whose tag exists is never made again.
A release is tagged X.Y.Z; the earlier releases keep their tags vX.Y.Z, which count the same (the last release, the
changelog, a version taken).

The release itself (only in the workflow, with the run's token): the last published release from GitHub's API, the
inputs compared, CI's conclusion on SHA, the package (tools/package.py) with the generated CHANGELOG.md, SHA256SUMS
signed with RELEASE_SIGNING_KEY, a draft release with the three files, the files downloaded and compared, then
published (GitHub makes the tag X.Y.Z on SHA only then), downloaded and compared again, the tag checked. A run that
stops half way leaves a draft at most, which the next run deletes; a published release is never changed."""

import argparse
import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, HERE)
import package  # noqa: E402

FIRST = "0.1.0"
DOCS = ("README.md", "CHANGELOG.md")
PACKAGING = ("tools/package.py",)
TAG = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")
SUBJECT = re.compile(r"^(?P<type>[A-Za-z]+)(?:\([^)]*\))?(?P<bang>!)?: (?P<text>.+)$")
BREAKING = re.compile(r"^BREAKING[ -]CHANGE: ", re.M)
LEVELS = ("patch", "minor", "major")
GROUPS = (("major", "Breaking changes"), ("minor", "Features"), ("fix", "Fixes"), ("other", "Other changes"))
CI_WORKFLOW = "ci.yml"


class Failure(SystemExit):
    pass


ENV = dict(os.environ, TZ="UTC", LC_ALL="C")


def git(root, *args, **kwargs):
    done = subprocess.run(["git"] + list(args), cwd=root, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          env=ENV, check=False)
    if done.returncode != 0 and not kwargs.get("may_fail"):
        raise Failure("git %s: %s" % (" ".join(args), done.stderr.decode("utf-8", "replace").strip()))
    return done.stdout if kwargs.get("raw") else done.stdout.decode("utf-8").strip()


def ok(root, *args):
    return subprocess.run(["git"] + list(args), cwd=root, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                          check=False).returncode == 0


def parse(version):
    return tuple(int(part) for part in version.split("."))


def show(version):
    return "%d.%d.%d" % version


def tags_of(version):
    """The tags of a version: X.Y.Z, and vX.Y.Z as the earlier releases are tagged."""
    return (version, "v" + version)


def raised(version, level):
    major, minor, patch = version
    if major == 0:
        return (0, minor + 1, 0) if level == "major" else (0, minor, patch + 1)
    if level == "major":
        return (major + 1, 0, 0)
    return (major, minor + 1, 0) if level == "minor" else (major, minor, patch + 1)


# The inputs of a commit -----------------------------------------------------------------------------------------------

def tree(root, commit):
    """read(path) -> (mode, bytes) of a commit's files."""
    modes = {}
    for line in git(root, "ls-tree", "-r", commit).splitlines():
        meta, _, path = line.partition("\t")
        mode, kind, blob = meta.split()
        if kind == "blob":
            modes[path] = (0o755 if mode == "100755" else 0o644, blob)

    cache = {}

    def fetch(paths):
        """Reads the paths' blobs at once (one git process)."""
        want = sorted({modes[rel][1] for rel in paths if rel in modes} - set(cache))
        if not want:
            return
        out = subprocess.run(["git", "cat-file", "--batch"], cwd=root, input=("\n".join(want) + "\n").encode(),
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True).stdout
        at = 0
        for blob in want:
            end = out.index(b"\n", at)
            size = int(out[at:end].split()[2])
            cache[blob] = out[end + 1:end + 1 + size]
            at = end + 2 + size

    def read(rel):
        if rel not in modes:
            raise KeyError(rel)
        fetch([rel])
        return modes[rel][0], cache[modes[rel][1]]
    read.paths, read.fetch = modes, fetch
    return read


_INPUTS = {}
_UNLISTED = {}


def inputs(root, commit):
    """{path: (mode, sha256)} of the release inputs at a commit, the version lines read as the placeholder."""
    commit = git(root, "rev-parse", commit)
    if (root, commit) in _INPUTS:
        return _INPUTS[root, commit]
    read = tree(root, commit)
    out = {}
    if "adapter.yaml" in read.paths:
        read.fetch(package.listed(read("adapter.yaml")[1].decode("utf-8")) + list(PACKAGING))
        missing = [rel for rel in package.listed(read("adapter.yaml")[1].decode("utf-8")) if rel not in read.paths]
        if missing:
            raise Failure("%s: adapter.yaml lists files the commit does not hold: %s" % (commit, ", ".join(missing)))
        for rel, mode, data in package.contents(read, package.PLACEHOLDER, strict=False):
            if rel not in DOCS:
                out[rel] = (mode, hashlib.sha256(data).hexdigest())
        # A file of the program adapter.yaml does not list is an input too: its change is seen, and plan() fails on it.
        for rel in package.unlisted(read.paths, read("adapter.yaml")[1].decode("utf-8"), read):
            mode, data = read(rel)
            out[rel] = (mode, hashlib.sha256(data).hexdigest())
            _UNLISTED.setdefault(commit, []).append(rel)
    for rel in PACKAGING:
        if rel in read.paths:
            mode, data = read(rel)
            out[rel] = (mode, hashlib.sha256(data).hexdigest())
    _INPUTS[root, commit] = out
    return out


def changed(root, old, new):
    before = inputs(root, old) if old else {}
    after = inputs(root, new)
    return sorted(rel for rel in set(before) | set(after) if before.get(rel) != after.get(rel))


# The commits and their levels -----------------------------------------------------------------------------------------

def commits(root, old, new, paths):
    """[(sha, subject, body)] of the commits after old up to new that changed one of paths, oldest first. A merge is
    one of them when it changed a path itself (git's path-limited history shows a merge only when it is unlike every
    parent there: a change of its own, or of both sides) and its subject is a Conventional Commit: its class counts,
    like any commit's. One without ("Merge pull request #N ...") would be a patch, the least a due release is: it is
    left out, so the changelog does not list the merges of pull requests that touched the same file."""
    if not paths:
        return []
    span = "%s..%s" % (old, new) if old else new
    out = git(root, "log", "--reverse", "--format=%H%x00%P%x00%s%x00%b%x1e", span, "--", *paths)
    found = []
    for record in out.split("\x1e"):
        record = record.strip("\n")
        if record:
            sha, parents, subject, body = record.split("\x00", 3)
            if len(parents.split()) > 1 and not SUBJECT.match(subject):
                continue
            found.append((sha, subject, body))
    return found


def level(subject, body):
    """(level, group, text) of a commit message."""
    match = SUBJECT.match(subject)
    if not match:
        return "patch", "other", subject
    breaking = bool(match.group("bang")) or bool(BREAKING.search(body))
    kind = match.group("type").lower()
    if breaking:
        return "major", "major", match.group("text")
    if kind == "feat":
        return "minor", "minor", match.group("text")
    return "patch", "fix" if kind == "fix" else "other", match.group("text")


def manifest_fields(text):
    """The parts of adapter.yaml that decide compatibility: required settings, the state format, the functions."""
    def items(key):
        match = re.search(r"^  %s: \[(.*)\]$" % key, text, re.M)
        return [item.strip() for item in match.group(1).split(",") if item.strip()] if match else []
    state = re.search(r"^state:\n((?:  .*\n)*)", text + "\n", re.M)
    state = state.group(1) if state else ""
    version = re.search(r"^  version: (\S+)$", state, re.M)
    reads = re.search(r"^  reads: \[(.*)\]$", state, re.M)
    api = dict(re.findall(r"^    - function: (\S+)\n      version: \"?([0-9.]+)\"?$", text, re.M))
    return {"required": items("required"), "state": version.group(1) if version else None,
            "reads": [r.strip() for r in reads.group(1).split(",")] if reads else [], "api": api}


def floor(root, old, new):
    """The level adapter.yaml's change needs at least, and why."""
    if not old:
        return "patch", []
    try:
        before = manifest_fields(git(root, "show", "%s:adapter.yaml" % old))
    except Failure:
        return "patch", []
    after = manifest_fields(git(root, "show", "%s:adapter.yaml" % new))
    why = []
    added = [name for name in after["required"] if name not in before["required"]]
    if added:
        why.append("a new required setting: %s" % ", ".join(added))
    if before["state"] and before["state"] not in after["reads"]:
        why.append("the state format %s of the installed release is not read any more" % before["state"])
    if after["state"] and after["state"] not in before["reads"]:
        why.append("a release before it cannot read the state format %s (a rollback)" % after["state"])
    for function, version in sorted(before["api"].items()):
        if function not in after["api"]:
            why.append("the function %s %s is not spoken any more" % (function, version))
        elif after["api"][function].split(".")[0] != version.split(".")[0]:
            why.append("the function %s goes from %s to %s" % (function, version, after["api"][function]))
    return ("major" if why else "patch"), why


def plan(root, head, last):
    """What releasing head after the release last = (version, commit) or None makes."""
    old = last[1] if last else None
    paths = changed(root, old, head)
    missing = _UNLISTED.get(git(root, "rev-parse", head))
    if missing:
        raise Failure("adapter.yaml does not list %s: the package would leave them out; add each to its `files`"
                      % ", ".join(missing))
    if not paths:
        return {"due": False, "changed": [], "commits": []}
    found = [(sha, subject) + level(subject, body) for sha, subject, body in commits(root, old, head, paths)]
    by_commits = max([LEVELS.index(item[2]) for item in found] + [0])
    least, why = floor(root, old, head)
    chosen = LEVELS[max(by_commits, LEVELS.index(least))]
    version = raised(parse(last[0]), chosen) if last else parse(FIRST)
    return {"due": True, "changed": paths, "commits": found, "level": chosen, "version": show(version),
            "commits_level": LEVELS[by_commits], "floor": why}


# The changelog --------------------------------------------------------------------------------------------------------

def release_tags(root, head, released=None):
    """[(version, commit, tag)] of the tags X.Y.Z and vX.Y.Z in head's history, oldest first: only those of
    `released` (versions) when given, one per version (X.Y.Z before vX.Y.Z), and each on a descendant of the one before
    (a tag on an older commit is no release of it)."""
    tags = {}
    for name in sorted(git(root, "tag", "--list", "--merged", head).split(), key=lambda name: name.startswith("v")):
        match = TAG.match(name)
        number = tuple(int(n) for n in match.groups()) if match else None
        if match and number not in tags and (released is None or show(number) in released):
            tags[number] = (git(root, "rev-list", "-n", "1", name), name)
    out = []
    for number, (commit, name) in sorted(tags.items()):
        if not out or ok(root, "merge-base", "--is-ancestor", out[-1][1], commit):
            out.append((number, commit, name))
    return out


def day(root, commit):
    return git(root, "show", "-s", "--format=%cd", "--date=format-local:%Y-%m-%d", commit)


def entry(version, date, paths, found):
    lines = ["## %s — %s" % (version, date), ""]
    if not paths:
        lines += ["- No change to the package's content.", ""]
    elif not found:
        lines += ["- The package's content changed without a commit of its own (a merge): %s." % ", ".join(paths), ""]
    for group, title in GROUPS:
        texts = [item[4] for item in found if item[3] == group]
        if texts:
            lines += ["### %s" % title, ""] + ["- %s" % text for text in texts] + [""]
    return "\n".join(lines)


def changelog(root, head, version, released=None):
    """CHANGELOG.md of `version` released from head: the checkout's heading and the entries it already holds, above
    them every newer release (of `released`, when given), generated from the history."""
    text = git(root, "show", "%s:CHANGELOG.md" % head)
    at = text.find("\n## ")
    heading, kept = (text, "") if at < 0 else (text[:at + 1], text[at + 1:])
    newest = re.match(r"## (\d+\.\d+\.\d+) ", kept)
    newest = parse(newest.group(1)) if newest else None
    releases = [item[:2] for item in release_tags(root, head, released) if item[0] < parse(version)]
    releases.append((parse(version), git(root, "rev-parse", head)))
    entries = []
    previous = None
    for number, commit in releases:
        if newest is None or number > newest:
            paths = changed(root, previous, commit)
            found = [(sha, subject) + level(subject, body)
                     for sha, subject, body in commits(root, previous, commit, paths)]
            entries.append(entry(show(number), day(root, commit), paths, found))
        previous = commit
    text = heading.rstrip("\n") + "\n\n" + "\n".join(reversed(entries)) + ("\n" + kept if kept else "")
    return text.rstrip("\n") + "\n"


def notes(text, version):
    """The entry of `version` in a changelog, without its heading."""
    at = text.index("\n## %s " % version)
    body = text[at + 1:].split("\n", 1)[1]
    end = body.find("\n## ")
    return (body if end < 0 else body[:end]).strip("\n") + "\n"


# GitHub ---------------------------------------------------------------------------------------------------------------

class GitHub:
    def __init__(self, api, repository, token):
        self.api, self.repository, self.token = api.rstrip("/"), repository, token

    def call(self, method, path, body=None, raw=None, accept="application/vnd.github+json", url=None, kind=None):
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        request = urllib.request.Request(url or "%s/repos/%s%s" % (self.api, self.repository, path), data=data,
                                         method=method, headers={"Accept": accept, "User-Agent": "release.py",
                                                                 "X-GitHub-Api-Version": "2022-11-28"})
        if data is not None:
            request.add_header("Content-Type", kind or "application/json")
        # Unredirected: an asset's download is redirected to GitHub's storage, which gets no token.
        request.add_unredirected_header("Authorization", "Bearer " + self.token)
        for attempt in range(4):
            try:
                with urllib.request.urlopen(request, timeout=120) as response:
                    out = response.read()
                    return out if accept == "application/octet-stream" else (json.loads(out) if out else None)
            except urllib.error.HTTPError as exc:
                text = exc.read().decode("utf-8", "replace")[:300]
                exc.close()
                if exc.code == 404:
                    return None
                if exc.code >= 500 and attempt < 3:
                    time.sleep(2 ** attempt)
                    continue
                raise Failure("GitHub: %s %s: HTTP %d %s" % (method, url or path, exc.code, text))
            except urllib.error.URLError as exc:
                if attempt < 3:
                    time.sleep(2 ** attempt)
                    continue
                raise Failure("GitHub: %s %s: %s" % (method, url or path, exc.reason))

    def releases(self):
        out, page = [], 1
        while True:
            batch = self.call("GET", "/releases?per_page=100&page=%d" % page) or []
            out += batch
            if len(batch) < 100:
                return out
            page += 1

    def tag(self, name):
        """The commit a tag points to, or None."""
        ref = self.call("GET", "/git/ref/tags/%s" % name)
        if not ref:
            return None
        sha = ref["object"]["sha"]
        if ref["object"]["type"] == "tag":
            sha = self.call("GET", "/git/tags/%s" % sha)["object"]["sha"]
        return sha

    def download(self, asset):
        return self.call("GET", "/releases/assets/%d" % asset["id"], accept="application/octet-stream")

    def ci(self, sha):
        """CI's conclusion on a push of sha: success, failure, ..., pending, or None (no run)."""
        found = self.call("GET", "/actions/workflows/%s/runs?event=push&head_sha=%s&per_page=20" % (CI_WORKFLOW, sha))
        runs = sorted((found or {}).get("workflow_runs", []), key=lambda run: run.get("run_number", 0))
        if not runs:
            return None
        return runs[-1]["conclusion"] if runs[-1]["status"] == "completed" else "pending"


def assets_of(name, version):
    return ["%s-%s.tar.gz" % (name, version), "SHA256SUMS", "SHA256SUMS.sig"]


def principal(text):
    keys = [line.split()[0] for line in text.splitlines() if line.strip() and not line.startswith("#")]
    if len(keys) != 1:
        raise Failure("allowed_signers must hold exactly one key, not %d: README.md, \"Releases\""
                      % len(keys))
    return keys[0]


def verify_signature(directory, allowed):
    path = os.path.join(directory, "allowed_signers")
    with open(path, "w") as handle:
        handle.write(allowed)
    with open(os.path.join(directory, "SHA256SUMS"), "rb") as data:
        done = subprocess.run(["ssh-keygen", "-Y", "verify", "-f", path, "-I", principal(allowed), "-n", "file", "-s",
                               os.path.join(directory, "SHA256SUMS.sig")], stdin=data, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, check=False)
    if done.returncode != 0:
        raise Failure("SHA256SUMS's signature does not verify against allowed_signers: %s"
                      % done.stdout.decode("utf-8", "replace").strip())


def sign(directory, key):
    with tempfile.TemporaryDirectory() as secret:
        path = os.path.join(secret, "release.key")
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w") as handle:
            handle.write(key.strip() + "\n")
        try:
            done = subprocess.run(["ssh-keygen", "-q", "-Y", "sign", "-f", path, "-n", "file",
                                   os.path.join(directory, "SHA256SUMS")], stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT, check=False)
        finally:
            os.remove(path)
    if done.returncode != 0:
        raise Failure("signing SHA256SUMS failed (is RELEASE_SIGNING_KEY the key of allowed_signers?)")


def packager(root, commit, work):
    """The tools/package.py of a commit, loaded: the build that made its release."""
    path = os.path.join(work, "package_%s.py" % commit)
    with open(path, "wb") as handle:
        handle.write(git(root, "show", "%s:%s" % (commit, PACKAGING[0]), raw=True))
    spec = importlib.util.spec_from_file_location("package_%s" % commit, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def unpack(data, top):
    """{path: (mode, bytes)} of a package's archive, its top directory `top`."""
    out = {}
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        for member in tar.getmembers():
            if not member.isfile() or not member.name.startswith(top + "/"):
                raise ValueError("%s: not a file below %s" % (member.name, top))
            out[member.name[len(top) + 1:]] = (member.mode & 0o777, tar.extractfile(member).read())
    return out


def same(published, built, names):
    for name in names:
        if published.get(name) != built[name]:
            raise Failure("the release's %s is not the file this run built" % name)


class Release:
    """One run of the release workflow on a commit of main."""

    def __init__(self, root, github, sha, ci, key, say, main="origin/main"):
        self.root, self.github, self.sha, self.ci, self.key, self.say = root, github, sha, ci, key, say
        self.main = main

    def published(self):
        """[(version, release)] of the published releases, newest first."""
        out = []
        for item in self.github.releases():
            match = TAG.match(item.get("tag_name", ""))
            if match and not item.get("draft") and not item.get("prerelease"):
                out.append((tuple(int(n) for n in match.groups()), item))
        return sorted(out, key=lambda pair: pair[0], reverse=True)

    def run(self):
        root, sha = self.root, self.sha
        if not ok(root, "merge-base", "--is-ancestor", sha, self.main):
            raise Failure("%s is not a commit of main: only main is released" % sha)
        name = package.program(git(root, "show", "%s:adapter.yaml" % sha))
        published = self.published()
        self.released = {show(number) for number, _ in published}
        last = None
        if published:
            number, item = published[0]
            version, tag = show(number), item["tag_name"]
            names = [asset["name"] for asset in item.get("assets", [])]
            at = self.github.tag(tag)
            if not at or not ok(root, "cat-file", "-e", at + "^{commit}"):
                raise Failure("the release %s has no tag on a commit of this repository's history" % tag)
            missing = [n for n in assets_of(package.program(git(root, "show", "%s:adapter.yaml" % at)), version)
                       if n not in names]
            if missing:
                raise Failure("the release %s lacks %s: a published release is never changed; an owner decides "
                              "(README.md, \"Releases\")" % (tag, ", ".join(missing)))
            self.verify_published(version, item, at)
            last = (version, at)
            if last[1] == sha:
                self.say("%s is released as %s: nothing to do" % (sha, tag))
                return {"released": False, "version": version}
            if ok(root, "merge-base", "--is-ancestor", sha, last[1]):
                self.say("%s is contained in the release %s (%s): nothing to do" % (sha, tag, last[1]))
                return {"released": False, "version": version}
            if not ok(root, "merge-base", "--is-ancestor", last[1], sha):
                raise Failure("the release %s (%s) is not in %s's history" % (tag, last[1], sha))
        result = plan(root, sha, last)
        since = "%s (%s)" % (tag, last[1]) if last else "the start (no release yet)"
        if not result["due"]:
            self.say("no release input changed since %s: nothing to release" % since)
            return {"released": False, "version": last[0] if last else None}
        self.say("release inputs changed since %s: %s" % (since, ", ".join(result["changed"])))
        if self.ci != "success":
            if self.ci == "cancelled" and git(root, "rev-parse", self.main) != sha:
                self.say("CI on %s was cancelled by a later push to main: that push's run releases this change" % sha)
                return {"released": False, "version": last[0] if last else None, "waiting": True}
            if self.ci == "pending":
                self.say("CI has not finished on %s: its completion starts the release" % sha)
                return {"released": False, "version": last[0] if last else None, "waiting": True}
            raise Failure("CI's conclusion on %s is %s, not success: %s is not released until CI passes on it (rerun "
                          "CI, or fix main)" % (sha, self.ci or "missing (no run)", result["version"]))
        version = self.free(result["version"], sha, published)
        return self.publish(name, version, result)

    def verify_published(self, version, item, at):
        """Downloads the last published release and checks it, so a run stopped after publishing leaves nothing
        unchecked: SHA256SUMS signed by the key of allowed_signers at its commit, the archive's digest in it, and the
        archive's files those of its commit, read again with that commit's own tools/package.py (a later change of the
        packaging or of the changelog's wording does not make an older release fail; CHANGELOG.md is checked for the
        version's entry only)."""
        root, tag = self.root, item["tag_name"]
        manifest = git(root, "show", "%s:adapter.yaml" % at)
        names = assets_of(package.program(manifest), version)
        files = {asset["name"]: self.github.download(asset) for asset in item["assets"] if asset["name"] in names}
        if any(files.get(name) is None for name in names):
            raise Failure("the release %s's files could not be downloaded" % tag)
        archive = names[0]
        sums = files["SHA256SUMS"].decode("utf-8", "replace").splitlines()
        if "%s  %s" % (hashlib.sha256(files[archive]).hexdigest(), archive) not in sums:
            raise Failure("the release %s's %s is not the one its SHA256SUMS names: a published release is never "
                          "changed; an owner decides (README.md, \"Releases\")" % (tag, archive))
        work = tempfile.mkdtemp(prefix="release-check-")
        try:
            for name in names:
                with open(os.path.join(work, name), "wb") as handle:
                    handle.write(files[name])
            verify_signature(work, git(root, "show", "%s:allowed_signers" % at))
            if package.MANIFEST_LINES[0].search(manifest).group(2) != package.PLACEHOLDER:
                self.say("the release %s (its version written in its commit): its signature and digest verified"
                         % tag)
                return
            again = packager(root, at, work).contents(tree(root, at), version)
            built = {rel: (mode, data) for rel, mode, data in again}
            try:
                found = unpack(files[archive], archive[:-len(".tar.gz")])
            except (tarfile.TarError, OSError, EOFError, ValueError) as exc:
                found = {"": (0, str(exc).encode())}
            log = found.pop("CHANGELOG.md", (0, b""))
            built.pop("CHANGELOG.md", None)
            if found != built or ("\n## %s " % version).encode() not in log[1]:
                raise Failure("the release %s's %s is not the package of its commit %s: a published release is "
                              "never changed; an owner decides (README.md, \"Releases\")" % (tag, archive, at))
        finally:
            shutil.rmtree(work, ignore_errors=True)
        self.say("the release %s verified: its signature, its digest, the package of %s" % (tag, at))

    def free(self, version, sha, published):
        """The version, or the next patch while it is taken (a release has it, its tag X.Y.Z exists elsewhere, or its
        tag vX.Y.Z of an earlier release exists at all)."""
        taken = {show(number) for number, _ in published}
        while True:
            at, legacy = (self.github.tag(name) for name in tags_of(version))
            if version not in taken and (at is None or at == sha) and legacy is None:
                return version
            why = "a release" if version in taken else "its tag is on %s" % at if at not in (None, sha) \
                else "the tag v%s is on %s" % (version, legacy)
            self.say("%s is taken (%s): never made again; the next patch" % (version, why))
            version = show(raised(parse(version), "patch"))

    def publish(self, name, version, result):
        root, sha, tag = self.root, self.sha, version
        if not self.key:
            raise Failure("the secret RELEASE_SIGNING_KEY is not set: README.md, \"Releases\"")
        allowed = git(root, "show", "%s:allowed_signers" % sha)
        principal(allowed)
        work = tempfile.mkdtemp(prefix="release-")
        try:
            text = changelog(root, sha, version, self.released)
            dist = os.path.join(work, "dist")
            # The package of the commit itself, whatever the working tree holds.
            package.build(dist, version, text.encode("utf-8"), read=tree(root, sha))
            sign(dist, self.key)
            verify_signature(dist, allowed)
            names = assets_of(name, version)
            built = {}
            for asset in names:
                with open(os.path.join(dist, asset), "rb") as handle:
                    built[asset] = handle.read()
            body = notes(text, version) + "\nVerify before installing: README.md, \"Releases\".\n"
            for item in self.github.releases():
                if item.get("draft") and item.get("tag_name") in tags_of(version):
                    self.say("deleting the draft %s left by an earlier run" % item["tag_name"])
                    self.github.call("DELETE", "/releases/%d" % item["id"])
            draft = self.github.call("POST", "/releases", {"tag_name": tag, "target_commitish": sha,
                                                          "name": "%s %s" % (name, version), "body": body,
                                                          "draft": True, "prerelease": False})
            upload = draft["upload_url"].split("{")[0]
            for asset in names:
                self.github.call("POST", None, raw=built[asset], url="%s?name=%s" % (upload, urllib.parse.quote(asset)),
                                 kind="application/octet-stream")
            draft = self.github.call("GET", "/releases/%d" % draft["id"])
            same({a["name"]: self.github.download(a) for a in draft["assets"]}, built, names)
            self.say("the draft %s holds the three files as built; publishing" % tag)
            self.github.call("PATCH", "/releases/%d" % draft["id"], {"draft": False, "make_latest": "true"})
            for attempt in range(6):    # GitHub's reads may lag behind its write for a moment
                out, at = self.github.call("GET", "/releases/tags/%s" % tag), self.github.tag(tag)
                if out and not out.get("draft") and at:
                    break
                time.sleep(2)
            if not out or out.get("draft") or out["id"] != draft["id"]:
                raise Failure("%s is not published as this run's release" % tag)
            same({a["name"]: self.github.download(a) for a in out["assets"]}, built, names)
            if at != sha:
                raise Failure("the tag %s is on %s, not on %s" % (tag, at, sha))
            self.say("published %s on %s: the three files verified after publishing, the tag on the commit%s"
                     % (tag, sha, "" if out.get("immutable") else
                        "; the release is NOT immutable (the repository's immutable releases are off)"))
            return {"released": True, "version": version, "immutable": bool(out.get("immutable")),
                    "url": out.get("html_url"), "level": result["level"], "changed": result["changed"]}
        finally:
            shutil.rmtree(work, ignore_errors=True)


# Commands -------------------------------------------------------------------------------------------------------------

def offline_plan(root, out):
    if not ok(root, "rev-parse", "--verify", "-q", "HEAD"):
        out("release plan: no commit yet")
        return 0
    if git(root, "rev-parse", "--is-shallow-repository") == "true":
        out("release plan: a shallow checkout holds no release history (fetch-depth: 0 for it)")
        return 0
    tags = release_tags(root, "HEAD")
    last = (show(tags[-1][0]), tags[-1][1]) if tags else None
    result = plan(root, "HEAD", last)
    since = tags[-1][2] if tags else "the start (no release tag yet)"
    if not result["due"]:
        out("release plan: no release input changed since %s: merging this releases nothing" % since)
        return 0
    kind = "%s change" % result["level"] if last else "the first release"
    if last and parse(last[0])[0] == 0 and result["level"] != "patch":
        kind += ", a %s below 1.0.0" % ("minor" if result["level"] == "major" else "patch")
    out("release plan: merging this releases %s (%s); the inputs changed since %s: %s"
        % (result["version"], kind, since, ", ".join(result["changed"])))
    for sha, subject, lvl, _, _ in result["commits"]:
        out("  %s %-5s %s" % (sha[:10], lvl, subject))
    if result["floor"] and result["commits_level"] != "major":
        out("adapter.yaml needs a breaking change's version, but no commit says so: %s. Say it in a commit "
            "(`type!: ...`, or a `BREAKING CHANGE:` footer), so the review and the changelog see it."
            % "; ".join(result["floor"]))
        return 1
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("plan")
    log = sub.add_parser("changelog")
    log.add_argument("version")
    run = sub.add_parser("release")
    run.add_argument("--sha", required=True)
    run.add_argument("--ci", help="CI's conclusion on the commit (the workflow_run's), else asked from GitHub")
    run.add_argument("--repository", default=os.environ.get("GITHUB_REPOSITORY"))
    run.add_argument("--api", default=os.environ.get("GITHUB_API_URL", "https://api.github.com"))
    args = parser.parse_args(argv)

    def say(line):
        print(line, flush=True)
        summary = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary:
            with open(summary, "a") as handle:
                handle.write(line + "\n\n")
    try:
        if args.command == "plan":
            return offline_plan(REPO, say)
        if args.command == "changelog":
            sys.stdout.write(changelog(REPO, "HEAD", args.version))
            return 0
        if args.command == "release":
            token = os.environ.get("GH_TOKEN")
            if not token or not args.repository:
                raise Failure("GH_TOKEN and the repository are needed")
            github = GitHub(args.api, args.repository, token)
            ci = args.ci or github.ci(args.sha)
            result = Release(REPO, github, args.sha, ci, os.environ.get("RELEASE_SIGNING_KEY", ""), say).run()
            output = os.environ.get("GITHUB_OUTPUT")
            if output:
                with open(output, "a") as handle:
                    handle.write("released=%s\nversion=%s\n" % ("yes" if result["released"] else "no",
                                                                result.get("version") or ""))
            return 0
        parser.print_help()
        return 2
    except SystemExit as exc:
        if isinstance(exc.code, int):
            raise
        say("FAILED: %s" % exc.code)
        return 1


if __name__ == "__main__":
    sys.exit(main())
