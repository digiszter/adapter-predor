"""The release (tools/release.py, tools/package.py) on a synthetic adapter repository against a fake GitHub on the
loopback: a change of the package releases its next version with its changelog entry and no version written by hand,
a change of tests or docs releases nothing, two merges before a run lose nothing, a run stopped half way is made good
by the next one, and a published version, its tag and its files are never made again or changed."""

import contextlib
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(REPO, "tools"))
import package  # noqa: E402
import release  # noqa: E402

MANIFEST = """schema: sos-adapter/adapter/v1
adapter: demo.printers
version: 0.0.0
compatibility:
  api:
    - function: core.printers
      version: "1.0"
files:
  - path: demo.py
    mode: "0755"
  - path: demo/__init__.py
  - path: README.md
  - path: CHANGELOG.md
check:
  argv: ["{release}/demo.py", --version]
  expect: demo 0.0.0
config:
  required: [SOS_URL, SOS_TOKEN]
state:
  version: 1
  reads: [1]
"""


class FakeGitHub:
    """The part of GitHub's API the release uses: releases (drafts, assets, publishing makes the tag), tags, CI runs.
    A published release is immutable. fail_upload=N: the N-th asset upload answers 500 (a run stopped half way);
    fail_download: every asset download answers 500."""

    def __init__(self, root):
        self.root, self.releases, self.assets, self.ci, self.fail_upload, self.uploads = root, [], {}, {}, 0, 0
        self.fail_download = False
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, code, body=None, raw=None):
                data = raw if raw is not None else json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def body(self):
                return self.rfile.read(int(self.headers.get("Content-Length", 0)))

            def do_GET(self):
                path, _, query = self.path.partition("?")
                args = dict(urllib.parse.parse_qsl(query))
                if path == "/repos/o/r/releases":
                    return self.reply(200, fake.releases if args.get("page", "1") == "1" else [])
                match = re.match(r"^/repos/o/r/releases/(tags/)?([^/]+)$", path)
                if match:
                    for item in fake.releases:
                        if (item["tag_name"] == match.group(2) and not item["draft"]) if match.group(1) else \
                                str(item["id"]) == match.group(2):
                            return self.reply(200, item)
                    return self.reply(404, {})
                match = re.match(r"^/repos/o/r/releases/assets/(\d+)$", path)
                if match:
                    return self.reply(500, {}) if fake.fail_download else \
                        self.reply(200, raw=fake.assets[int(match.group(1))])
                match = re.match(r"^/repos/o/r/git/ref/tags/(.+)$", path)
                if match:
                    sha = fake.tag(match.group(1))
                    return self.reply(200, {"object": {"type": "commit", "sha": sha}}) if sha else self.reply(404, {})
                if path == "/repos/o/r/actions/workflows/ci.yml/runs":
                    conclusion = fake.ci.get(args["head_sha"], "success")
                    runs = [] if conclusion is None else [{"run_number": 1, "status": "completed" if conclusion !=
                                                           "pending" else "in_progress", "conclusion": conclusion}]
                    return self.reply(200, {"workflow_runs": runs})
                return self.reply(404, {})

            def do_POST(self):
                path, _, query = self.path.partition("?")
                if path == "/repos/o/r/releases":
                    data = json.loads(self.body())
                    item = dict(data, id=len(fake.releases) + 100, assets=[], immutable=False,
                                upload_url=fake.url + "/uploads/%d/assets{?name,label}" % (len(fake.releases) + 100))
                    fake.releases.append(item)
                    return self.reply(201, item)
                match = re.match(r"^/uploads/(\d+)/assets$", path)
                if match:
                    item = fake.find(int(match.group(1)))
                    data = self.body()
                    fake.uploads += 1
                    if 0 < fake.fail_upload <= fake.uploads or not item["draft"]:
                        return self.reply(500 if item["draft"] else 422, {})
                    asset_id = len(fake.assets) + 1
                    fake.assets[asset_id] = data
                    item["assets"].append({"id": asset_id, "name": dict(urllib.parse.parse_qsl(query))["name"]})
                    return self.reply(201, item["assets"][-1])
                return self.reply(404, {})

            def do_PATCH(self):
                item = fake.find(int(self.path.rsplit("/", 1)[1]))
                if not item["draft"]:
                    return self.reply(422, {"message": "Cannot modify an immutable release"})
                data = json.loads(self.body())
                if data.get("draft") is False:
                    if not fake.tag(item["tag_name"]):
                        git(fake.root, "tag", item["tag_name"], item["target_commitish"])
                    item.update(draft=False, immutable=True, html_url="https://github.com/o/r/releases/" +
                                item["tag_name"])
                return self.reply(200, item)

            def do_DELETE(self):
                item = fake.find(int(self.path.rsplit("/", 1)[1]))
                if not item["draft"]:
                    return self.reply(422, {})
                fake.releases.remove(item)
                return self.reply(204, raw=b"")

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads, self.httpd.block_on_close = True, False
        self.url = "http://127.0.0.1:%d" % self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()

    def find(self, number):
        return [item for item in self.releases if item["id"] == number][0]

    def tag(self, name):
        return release.git(self.root, "rev-list", "-n", "1", name, may_fail=True) or None

    def published(self):
        return [item["tag_name"] for item in self.releases if not item["draft"]]

    def files(self, tag):
        item = [item for item in self.releases if item["tag_name"] == tag and not item["draft"]][0]
        return {asset["name"]: self.assets[asset["id"]] for asset in item["assets"]}

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def git(root, *args):
    env = dict(os.environ, GIT_AUTHOR_NAME="Dev", GIT_AUTHOR_EMAIL="dev@example.org", GIT_COMMITTER_NAME="Dev",
               GIT_COMMITTER_EMAIL="dev@example.org", GIT_AUTHOR_DATE="2026-01-02T10:00:00Z",
               GIT_COMMITTER_DATE="2026-01-02T10:00:00Z")
    return subprocess.run(["git", "-c", "init.defaultBranch=main", "-c", "commit.gpgsign=false",
                           "-c", "tag.gpgsign=false"] + list(args), cwd=root, env=env, check=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout.decode().strip()


class ReleaseTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        keys = tempfile.mkdtemp(prefix="release-key-")
        try:
            key = os.path.join(keys, "key")
            subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "release@demo", "-f", key], check=True)
            with open(key) as handle:
                cls.key = handle.read()
            with open(key + ".pub") as handle:
                cls.allowed = 'release@demo namespaces="file" %s\n' % " ".join(handle.read().split()[:2])
        finally:
            shutil.rmtree(keys, True)

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="release-test-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.root = os.path.join(self.tmp, "repo")
        os.makedirs(os.path.join(self.root, "tools"))
        shutil.copy(os.path.join(REPO, "tools", "package.py"), os.path.join(self.root, "tools", "package.py"))
        git(self.root, "init", "-q")
        self.write({"adapter.yaml": MANIFEST, "demo.py": "#!/usr/bin/env python3\nprint('demo')\n",
                    "demo/__init__.py": 'NAME = "demo"\nVERSION = "0.0.0"\n', "README.md": "# demo\n",
                    "CHANGELOG.md": "# Changelog: demo\n\nGenerated at each release.\n",
                    "allowed_signers": self.allowed,
                    "tests/test_demo.py": "# a test\n"})
        os.chmod(os.path.join(self.root, "demo.py"), 0o755)
        self.github = FakeGitHub(self.root)
        self.addCleanup(self.github.close)
        self.lines = []
        self.merge("feat: the demo adapter")

    def write(self, files):
        for rel, text in files.items():
            path = os.path.join(self.root, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as handle:
                handle.write(text)

    def merge(self, message, files=None):
        """A commit on main (a merged pull request): its sha."""
        self.write(files or {})
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "--allow-empty", "-m", message)
        sha = git(self.root, "rev-parse", "HEAD")
        git(self.root, "update-ref", "refs/remotes/origin/main", sha)
        return sha

    def run_release(self, sha=None, ci=None):
        sha = sha or git(self.root, "rev-parse", "HEAD")
        github = release.GitHub(self.github.url, "o/r", "synthetic-token")
        with mock.patch.object(release.time, "sleep", lambda seconds: None):
            ci = ci or github.ci(sha)
            return release.Release(self.root, github, sha, ci, self.key, self.lines.append).run()

    def package_of(self, tag):
        """The published package of tag, its signature and digest checked: {path: text}."""
        files = self.github.files(tag)
        out = os.path.join(self.tmp, "check-" + tag)
        os.makedirs(out)
        for name, data in files.items():
            with open(os.path.join(out, name), "wb") as handle:
                handle.write(data)
        release.verify_signature(out, self.allowed)
        archive = [name for name in files if name.endswith(".tar.gz")][0]
        self.assertEqual(files["SHA256SUMS"].decode(), "%s  %s\n" % (hashlib.sha256(files[archive]).hexdigest(),
                                                                     archive))
        with tarfile.open(fileobj=io.BytesIO(files[archive])) as tar:
            return {member.name.split("/", 1)[1]: tar.extractfile(member).read().decode() for member in tar}

    def test_a_package_change_releases_and_nothing_else_does(self):
        first = git(self.root, "rev-parse", "HEAD")
        self.assertEqual({"released": True, "version": "0.1.0"}, {k: v for k, v in self.run_release().items()
                                                                if k in ("released", "version")})
        self.assertEqual(first, self.github.tag("0.1.0"))
        files = self.package_of("0.1.0")
        self.assertIn("\nversion: 0.1.0\n", files["adapter.yaml"])
        self.assertIn("\n  expect: demo 0.1.0\n", files["adapter.yaml"])
        self.assertIn('\nVERSION = "0.1.0"\n', files["demo/__init__.py"])
        self.assertIn("## 0.1.0 — 2026-01-02\n\n### Features\n\n- the demo adapter\n", files["CHANGELOG.md"])
        self.assertEqual(sorted(["adapter.yaml", "demo.py", "demo/__init__.py", "README.md", "CHANGELOG.md"]),
                         sorted(files))

        # Tests, docs (README.md too: it ships, but as documentation), CI and the signers release nothing.
        self.merge("test: one more case", {"tests/test_demo.py": "# two tests\n"})
        self.merge("docs: say more", {"README.md": "# demo\n\nMore.\n", "docs/guide.md": "a guide\n"})
        self.merge("ci: a workflow", {".github/workflows/ci.yml": "name: ci\n"})
        # Nor do CI's own dependencies (a Renovate update), the check script or the release tool.
        self.merge("chore(deps): update the actions", {".github/workflows/ci.yml": "name: ci\n# pinned\n",
                                                       "renovate.json": "{}\n"})
        self.merge("chore: the check", {"ci.sh": "#!/bin/sh\n", "tools/release.py": "# the release\n"})
        self.assertFalse(self.run_release()["released"])
        self.assertIn("no release input changed since 0.1.0", self.lines[-1])
        self.assertEqual(["0.1.0"], self.github.published())

        # The program changes: the next patch, its entry from the commit.
        fix = self.merge("fix(demo): print the right thing", {"demo.py": "#!/usr/bin/env python3\nprint('ok')\n"})
        self.assertEqual("0.1.1", self.run_release()["version"])
        self.assertEqual(fix, self.github.tag("0.1.1"))
        files = self.package_of("0.1.1")
        self.assertEqual("#!/usr/bin/env python3\nprint('ok')\n", files["demo.py"])
        self.assertIn("# demo\n\nMore.\n", files["README.md"])
        self.assertIn("## 0.1.1 — 2026-01-02\n\n### Fixes\n\n- print the right thing\n\n## 0.1.0 — ",
                      files["CHANGELOG.md"])
        body = [item["body"] for item in self.github.releases if item["tag_name"] == "0.1.1"][0]
        self.assertTrue(body.startswith("### Fixes\n\n- print the right thing\n"), body)

        # Released already: a rerun of the same commit changes nothing.
        self.assertFalse(self.run_release()["released"])
        self.assertIn("is released as 0.1.1", self.lines[-1])
        self.assertEqual(["0.1.0", "0.1.1"], self.github.published())

    def test_the_version_follows_the_commits_and_the_manifest(self):
        self.run_release()
        self.merge("feat: a new option", {"demo.py": "print(1)\n"})
        self.assertEqual("0.1.1", self.run_release()["version"], "below 1.0.0 a feature raises the patch")
        self.merge("feat!: a new reading", {"demo.py": "print(2)\n"})
        self.assertEqual("0.2.0", self.run_release()["version"], "below 1.0.0 a breaking change raises the minor")
        # adapter.yaml: a new required setting is a breaking change, whatever the commit says.
        self.merge("fix: needs a key", {"adapter.yaml": MANIFEST.replace("[SOS_URL, SOS_TOKEN]",
                                                                        "[SOS_URL, SOS_TOKEN, DEMO_KEY]")})
        with mock.patch.object(release, "REPO", self.root):
            out = []
            self.assertEqual(1, release.offline_plan(self.root, out.append))
            self.assertIn("a new required setting: DEMO_KEY", out[-1])
        self.assertEqual("0.3.0", self.run_release()["version"])
        for old, level, new in (((1, 2, 3), "patch", (1, 2, 4)), ((1, 2, 3), "minor", (1, 3, 0)),
                                ((1, 2, 3), "major", (2, 0, 0)), ((0, 2, 3), "minor", (0, 2, 4))):
            self.assertEqual(new, release.raised(old, level))
        self.assertEqual("major", release.level("refactor: x", "\n\nBREAKING CHANGE: the settings")[0])
        self.assertEqual(("patch", "other", "Update the thing"), release.level("Update the thing", ""))

    def test_a_merge_commit_counts_by_its_own_change(self):
        self.write({"demo.py": "one = 1\ntwo = 2\nthree = 3\n"})
        self.run_release()
        self.merge("fix: the base", {"demo.py": "one = 1\ntwo = 2\nthree = 3\n"})
        self.assertEqual("0.1.1", self.run_release()["version"])

        def merge_branch(branch, message, files=None):
            git(self.root, "merge", "-q", "--no-ff", "--no-commit", branch)
            self.write(files or {})
            git(self.root, "add", "-A")
            git(self.root, "commit", "-q", "-m", message)
            sha = git(self.root, "rev-parse", "HEAD")
            git(self.root, "update-ref", "refs/remotes/origin/main", sha)
            return sha

        # Pull requests merged as GitHub does ("Merge pull request ..."), one of them on a file main changed too: the
        # merges are no entries, their commits are.
        git(self.root, "checkout", "-q", "-b", "topic")
        self.merge("fix: the first line", {"demo.py": "one = 10\ntwo = 2\nthree = 3\n"})
        git(self.root, "checkout", "-q", "main")
        self.merge("fix: the last line", {"demo.py": "one = 1\ntwo = 2\nthree = 30\n"})
        merge_branch("topic", "Merge pull request #2 from o/topic")
        with open(os.path.join(self.root, "demo.py")) as handle:
            self.assertEqual("one = 10\ntwo = 2\nthree = 30\n", handle.read())
        self.assertEqual("0.1.2", self.run_release()["version"])
        text = self.package_of("0.1.2")["CHANGELOG.md"]
        self.assertIn("## 0.1.2 — 2026-01-02\n\n### Fixes\n\n- the first line\n- the last line\n", text)
        self.assertNotIn("Merge pull request", text)

        # A change made in the merge itself, said in its message: its class counts (below 1.0.0 the minor).
        git(self.root, "checkout", "-q", "-b", "side")
        self.merge("test: a case", {"tests/test_demo.py": "# a case\n"})
        git(self.root, "checkout", "-q", "main")
        merge_branch("side", "feat!: change the program contract", {"demo.py": "one = 10\nthree = 30\n"})
        with mock.patch.object(release, "REPO", self.root):
            out = []
            self.assertEqual(0, release.offline_plan(self.root, out.append))
            self.assertIn("merging this releases 0.2.0 (major change, a minor below 1.0.0)", out[0])
        self.assertEqual("0.2.0", self.run_release()["version"])
        self.assertIn("## 0.2.0 — 2026-01-02\n\n### Breaking changes\n\n- change the program contract\n",
                      self.package_of("0.2.0")["CHANGELOG.md"])
        # From 1.0.3 the same merge is the major.
        self.assertEqual((2, 0, 0), release.raised((1, 0, 3), release.level("feat!: change the program contract", "")[0]))

    def test_two_merges_before_a_run_lose_nothing(self):
        self.run_release()
        first = self.merge("fix: one", {"demo.py": "print(1)\n"})
        second = self.merge("feat: two", {"demo/__init__.py": 'NAME = "demo"\nVERSION = "0.0.0"\nTWO = 2\n'})
        # The run of the later push comes first (the earlier one waited and was replaced): it releases both.
        self.assertEqual("0.1.1", self.run_release(second)["version"])
        self.assertIn("### Features\n\n- two\n\n### Fixes\n\n- one\n", self.package_of("0.1.1")["CHANGELOG.md"])
        # The earlier push's run, late: its change is in 0.1.1.
        self.assertFalse(self.run_release(first)["released"])
        self.assertIn("is contained in the release 0.1.1", self.lines[-1])
        # One after the other: each its own release.
        third = self.merge("fix: three", {"demo.py": "print(3)\n"})
        fourth = self.merge("fix: four", {"demo.py": "print(4)\n"})
        self.assertEqual("0.1.2", self.run_release(third)["version"])
        self.assertEqual("0.1.3", self.run_release(fourth)["version"])
        self.assertEqual(["0.1.0", "0.1.1", "0.1.2", "0.1.3"], self.github.published())
        self.assertEqual((third, fourth), (self.github.tag("0.1.2"), self.github.tag("0.1.3")))
        self.assertIn("## 0.1.3 — 2026-01-02\n\n### Fixes\n\n- four\n\n"
                      "## 0.1.2 — 2026-01-02\n\n### Fixes\n\n- three\n",
                      self.package_of("0.1.3")["CHANGELOG.md"])

    def test_a_run_stopped_half_way_is_made_good(self):
        self.run_release()
        self.merge("fix: one", {"demo.py": "print(1)\n"})
        self.github.uploads, self.github.fail_upload = 0, 2
        with self.assertRaises(release.Failure):
            self.run_release()
        # A draft with one of the three files: no tag, nothing published.
        drafts = [item for item in self.github.releases if item["draft"]]
        self.assertEqual((1, 1), (len(drafts), len(drafts[0]["assets"])))
        self.assertIsNone(self.github.tag("0.1.1"))
        self.assertEqual(["0.1.0"], self.github.published())
        self.github.fail_upload = 0
        self.assertEqual("0.1.1", self.run_release()["version"])
        self.assertIn("deleting the draft 0.1.1 left by an earlier run", self.lines)
        self.assertEqual([], [item for item in self.github.releases if item["draft"]])
        self.assertEqual(3, len(self.github.files("0.1.1")))
        self.package_of("0.1.1")

    def test_every_run_checks_the_last_published_release(self):
        sha = git(self.root, "rev-parse", "HEAD")
        self.run_release()
        item = [item for item in self.github.releases if item["tag_name"] == "0.1.0"][0]
        ids = {asset["name"]: asset["id"] for asset in item["assets"]}
        good = dict(self.github.assets)
        # A run stopped after publishing, before its check: the next run (a rerun) downloads and checks the files.
        self.lines[:] = []
        self.assertFalse(self.run_release()["released"])
        self.assertEqual(["the release 0.1.0 verified: its signature, its digest, the package of %s" % sha,
                          "%s is released as 0.1.0: nothing to do" % sha], self.lines)
        self.github.fail_download = True
        with self.assertRaises(release.Failure) as caught:
            self.run_release()
        self.assertIn("HTTP 500", str(caught.exception.code))
        self.github.fail_download = False
        # Another archive: its digest is not the one SHA256SUMS names.
        self.github.assets[ids["demo-0.1.0.tar.gz"]] = b"another archive"
        with self.assertRaises(release.Failure) as caught:
            self.run_release()
        self.assertIn("is not the one its SHA256SUMS names", str(caught.exception.code))
        # Another archive with its own SHA256SUMS: the signature does not verify.
        sums = "%s  demo-0.1.0.tar.gz\n" % hashlib.sha256(b"another archive").hexdigest()
        self.github.assets[ids["SHA256SUMS"]] = sums.encode()
        with self.assertRaises(release.Failure) as caught:
            self.run_release()
        self.assertIn("signature does not verify", str(caught.exception.code))
        # Another archive, its SHA256SUMS signed with the release key: it is not the package of the commit.
        work = os.path.join(self.tmp, "forged")
        os.makedirs(work)
        with open(os.path.join(work, "SHA256SUMS"), "w") as handle:
            handle.write(sums)
        release.sign(work, self.key)
        with open(os.path.join(work, "SHA256SUMS.sig"), "rb") as handle:
            self.github.assets[ids["SHA256SUMS.sig"]] = handle.read()
        with self.assertRaises(release.Failure) as caught:
            self.run_release()
        self.assertIn("is not the package of its commit", str(caught.exception.code))
        self.github.assets.update(good)
        self.assertFalse(self.run_release()["released"])
        # A later change of the packaging: 0.1.0 is still checked with the packaging it was built with.
        with open(os.path.join(self.root, "tools", "package.py")) as handle:
            source = handle.read()
        old = 'elif rel == "adapter.yaml":\n            data = stamp(rel, data, version, strict)\n'
        self.assertIn(old, source)
        self.merge("fix: a line more in the packaged manifest", {"tools/package.py": source.replace(
            old, old.replace("strict)\n", 'strict) + b"# packaged\\n"\n'))})
        self.assertEqual("0.1.1", self.run_release()["version"])
        self.assertIn("the release 0.1.0 verified: its signature, its digest, the package of %s" % sha, self.lines)

    def test_a_file_of_the_program_must_be_listed(self):
        self.run_release()
        sha = self.merge("feat: a module", {"demo/extra.py": "EXTRA = 1\n"})
        with self.assertRaises(release.Failure) as caught:
            self.run_release()
        self.assertIn("adapter.yaml does not list demo/extra.py: the package would leave them out",
                      str(caught.exception.code))
        with self.assertRaises(SystemExit) as caught:
            package.build(os.path.join(self.tmp, "dist"), "0.1.1", read=release.tree(self.root, sha))
        self.assertIn("adapter.yaml does not list demo/extra.py", str(caught.exception.code))
        self.assertEqual(["0.1.0"], self.github.published())
        self.merge("chore: list the module", {"adapter.yaml": MANIFEST.replace(
            "  - path: demo/__init__.py\n", "  - path: demo/__init__.py\n  - path: demo/extra.py\n")})
        self.assertEqual("0.1.1", self.run_release()["version"])
        self.assertEqual("EXTRA = 1\n", self.package_of("0.1.1")["demo/extra.py"])
        # A package of its own at the top, imported (here inside a function) by a listed file: it is the program's too.
        sha = self.merge("feat: a helper", {"helper/__init__.py": "", "helper/sub.py": "VALUE = 1\n",
                                            "demo/extra.py": "def load():\n    from helper.sub import VALUE\n"
                                                             "    return VALUE\n"})
        with self.assertRaises(release.Failure) as caught:
            self.run_release()
        self.assertIn("adapter.yaml does not list helper/__init__.py, helper/sub.py", str(caught.exception.code))
        with self.assertRaises(SystemExit) as caught:
            package.build(os.path.join(self.tmp, "dist"), "0.1.2", read=release.tree(self.root, sha))
        self.assertIn("adapter.yaml does not list helper/__init__.py, helper/sub.py", str(caught.exception.code))
        self.merge("chore: list the helper", {"adapter.yaml": MANIFEST.replace(
            "  - path: demo/__init__.py\n", "  - path: demo/__init__.py\n  - path: demo/extra.py\n"
            "  - path: helper/__init__.py\n  - path: helper/sub.py\n")})
        self.assertEqual("0.1.2", self.run_release()["version"])
        self.assertEqual("VALUE = 1\n", self.package_of("0.1.2")["helper/sub.py"])

    def test_a_tag_without_its_release_on_the_commit_is_completed(self):
        self.run_release()
        sha = self.merge("fix: one", {"demo.py": "print(1)\n"})
        git(self.root, "tag", "0.1.1", sha)     # an older release run that tagged first, then stopped
        self.assertEqual("0.1.1", self.run_release()["version"])
        self.assertEqual(sha, self.github.tag("0.1.1"))

    def test_a_published_version_is_never_made_again_or_changed(self):
        self.run_release()
        before = dict(self.github.files("0.1.0"))
        other = self.merge("chore: something", {"tests/test_demo.py": "# x\n"})
        git(self.root, "tag", "0.1.1", other)   # a tag made by hand on another commit
        sha = self.merge("fix: one", {"demo.py": "print(1)\n"})
        self.assertEqual("0.1.2", self.run_release()["version"])
        self.assertIn("0.1.1 is taken (its tag is on %s): never made again; the next patch" % other, self.lines)
        self.assertEqual((other, sha), (self.github.tag("0.1.1"), self.github.tag("0.1.2")))
        self.assertEqual(before, self.github.files("0.1.0"))
        # The changelog lists the releases only: not the tag made by hand, nor a tag on an older commit.
        text = self.package_of("0.1.2")["CHANGELOG.md"]
        self.assertIn("## 0.1.2 — 2026-01-02\n\n### Fixes\n\n- one\n", text)
        self.assertNotIn("## 0.1.1 ", text)
        git(self.root, "tag", "0.1.3", other)
        self.assertNotIn("## 0.1.3 ", release.changelog(self.root, sha, "0.1.4"))
        # A published release's files and fields cannot be changed (immutable), and the run never tries.
        github = release.GitHub(self.github.url, "o/r", "synthetic-token")
        item = [item for item in self.github.releases if item["tag_name"] == "0.1.0"][0]
        with self.assertRaises(release.Failure):
            github.call("PATCH", "/releases/%d" % item["id"], {"body": "changed"})
        # A published release without its three files: the run stops, loudly, and changes nothing.
        last = [item for item in self.github.releases if item["tag_name"] == "0.1.2"][0]
        last["assets"] = last["assets"][:1]
        self.merge("fix: two", {"demo.py": "print(2)\n"})
        with self.assertRaises(release.Failure) as caught:
            self.run_release()
        self.assertIn("the release 0.1.2 lacks", str(caught.exception.code))
        self.assertEqual(["0.1.0", "0.1.2"], self.github.published())

    def tag_with_v(self, version):
        """Turns the published release `version` into one of the earlier releases, tagged vX.Y.Z."""
        item = [item for item in self.github.releases if item["tag_name"] == version][0]
        git(self.root, "tag", "v" + version, version)
        git(self.root, "tag", "-d", version)
        item["tag_name"] = "v" + version

    def test_an_earlier_release_tagged_with_v_is_the_last_one(self):
        first = git(self.root, "rev-parse", "HEAD")
        self.run_release()
        self.tag_with_v("0.1.0")
        self.merge("docs: only", {"README.md": "# demo, docs\n"})
        with mock.patch.object(release, "REPO", self.root):
            out = []
            self.assertEqual(0, release.offline_plan(self.root, out.append))
            self.assertEqual(["release plan: no release input changed since v0.1.0: merging this releases nothing"],
                             out)
        self.assertFalse(self.run_release()["released"])
        self.assertIn("no release input changed since v0.1.0 (%s)" % first, self.lines[-1])

        # The next release: the patch after v0.1.0 (not a first release), tagged without the v.
        fix = self.merge("fix: one", {"demo.py": "print(1)\n"})
        with mock.patch.object(release, "REPO", self.root):
            out = []
            self.assertEqual(0, release.offline_plan(self.root, out.append))
            self.assertIn("release plan: merging this releases 0.1.1 (patch change); the inputs changed since v0.1.0",
                          out[0])
        self.assertEqual("0.1.1", self.run_release()["version"])
        self.assertIn("the release v0.1.0 verified: its signature, its digest, the package of %s" % first, self.lines)
        self.assertEqual((fix, None, first), (self.github.tag("0.1.1"), self.github.tag("v0.1.1"),
                                              self.github.tag("v0.1.0")))
        self.assertEqual(["v0.1.0", "0.1.1"], self.github.published())
        self.assertEqual(["demo 0.1.1"], [item["name"] for item in self.github.releases if item["tag_name"] == "0.1.1"])
        self.assertIn("## 0.1.1 — 2026-01-02\n\n### Fixes\n\n- one\n\n## 0.1.0 — 2026-01-02\n\n### Features\n\n"
                      "- the demo adapter\n", self.package_of("0.1.1")["CHANGELOG.md"])
        self.assertFalse(self.run_release()["released"])
        self.assertIn("is released as 0.1.1", self.lines[-1])

        # Both tags of one version (made by hand): one release in the changelog.
        git(self.root, "tag", "0.1.0", first)
        self.assertEqual([(0, 1, 0), (0, 1, 1)], [item[0] for item in release.release_tags(self.root, "HEAD")])

    def test_a_version_tagged_with_v_is_never_made_again(self):
        self.run_release()
        other = self.merge("chore: something", {"tests/test_demo.py": "# x\n"})
        git(self.root, "tag", "v0.1.1", other)   # an earlier tag vX.Y.Z of the version, on another commit
        sha = self.merge("fix: one", {"demo.py": "print(1)\n"})
        git(self.root, "tag", "v0.1.2", sha)     # and one on this commit: the version is taken all the same
        self.assertEqual("0.1.3", self.run_release()["version"])
        self.assertIn("0.1.1 is taken (the tag v0.1.1 is on %s): never made again; the next patch" % other, self.lines)
        self.assertIn("0.1.2 is taken (the tag v0.1.2 is on %s): never made again; the next patch" % sha, self.lines)
        self.assertEqual((sha, None, None), (self.github.tag("0.1.3"), self.github.tag("0.1.1"),
                                             self.github.tag("0.1.2")))

    def test_ci_must_have_passed_on_a_commit_to_release(self):
        self.run_release()
        self.merge("docs: only", {"README.md": "# demo, docs\n"})
        self.assertFalse(self.run_release(ci="failure")["released"], "nothing to release: CI is not asked")
        first = self.merge("fix: one", {"demo.py": "print(1)\n"})
        with self.assertRaises(release.Failure) as caught:
            self.run_release(ci="failure")
        self.assertIn("CI's conclusion on %s is failure" % first, str(caught.exception.code))
        self.github.ci[first] = None
        with self.assertRaises(release.Failure):
            self.run_release()
        self.github.ci[first] = "pending"
        self.assertTrue(self.run_release()["waiting"])
        self.merge("fix: two", {"demo.py": "print(2)\n"})
        self.assertTrue(self.run_release(first, ci="cancelled")["waiting"], "a later push's run releases it")
        self.assertEqual(["0.1.0"], self.github.published())
        self.assertEqual("0.1.1", self.run_release()["version"])

    def test_only_main_is_released(self):
        git(self.root, "checkout", "-q", "-b", "topic")
        sha = self.merge("fix: elsewhere", {"demo.py": "print(1)\n"})
        git(self.root, "update-ref", "refs/remotes/origin/main", "main")
        with self.assertRaises(release.Failure):
            self.run_release(sha)
        self.assertEqual([], self.github.published())

    def test_the_package_needs_the_placeholder(self):
        out = os.path.join(self.tmp, "dist")
        read = package.checkout(self.root)
        self.write({"demo/__init__.py": 'VERSION = "1.2.3"\n'})
        with self.assertRaises(SystemExit) as caught:
            package.build(out, "0.2.0", read=read)
        self.assertIn("not the placeholder", str(caught.exception.code))
        self.write({"demo/__init__.py": 'VERSION = "0.0.0"\n'})
        digests = [package.sha256_file(package.build(out, "0.2.0", read=read)) for _ in range(2)]
        self.assertEqual(digests[0], digests[1], "reproducible")


if __name__ == "__main__":
    unittest.main()
