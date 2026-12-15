#!/usr/bin/env python3
"""The pinned sos-adapter release (sos-adapter.lock), from its public GitHub release, checked before anything of it
runs: the archive's digest against the pin, SHA256SUMS's signature against sos-adapter's release key
(sos-adapter.allowed_signers, a copy of that repository's own).

  python3 tests/trial/sos_adapter.py DIR    downloads and unpacks it into DIR, prints the path of its program
                                            (CI's SOS_ADAPTER for tests/test_package.py)"""

import hashlib
import os
import shutil
import subprocess
import sys
import tarfile
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.realpath(__file__))


def sha256(path):
    with open(path, "rb") as handle:
        return "sha256:" + hashlib.sha256(handle.read()).hexdigest()


def lock():
    out = {}
    with open(os.path.join(HERE, "sos-adapter.lock")) as handle:
        for line in handle:
            if "=" in line and not line.startswith("#"):
                key, _, value = line.strip().partition("=")
                out[key] = value
    return out


def fetch(url, path):
    request = urllib.request.Request(url, headers={"User-Agent": "sos-adapter-host-trial"})
    with urllib.request.urlopen(request, timeout=60) as response, open(path, "wb") as handle:
        shutil.copyfileobj(response, handle)


def release_base(pin):
    """The download address of the pinned release: its tag X.Y.Z, or vX.Y.Z as the earlier releases are tagged."""
    for tag in (pin["version"], "v" + pin["version"]):
        base = "https://github.com/%s/releases/download/%s/" % (pin["repository"], tag)
        request = urllib.request.Request(base + "SHA256SUMS", method="HEAD",
                                         headers={"User-Agent": "sos-adapter-host-trial"})
        try:
            urllib.request.urlopen(request, timeout=60).close()
            return base
        except urllib.error.HTTPError as exc:
            if exc.code != 404:
                raise
    raise SystemExit("sos-adapter %s: no release tagged %s or v%s" % (pin["version"], pin["version"], pin["version"]))


def verify(directory, allowed, principal):
    """SHA256SUMS signed by the principal's key in `allowed`, and every file it names has its digest."""
    with open(os.path.join(directory, "SHA256SUMS"), "rb") as data:
        subprocess.run(["ssh-keygen", "-Y", "verify", "-f", allowed, "-I", principal, "-n", "file", "-s",
                        os.path.join(directory, "SHA256SUMS.sig")], stdin=data, check=True)
    subprocess.run(["sha256sum", "-c", "SHA256SUMS"], cwd=directory, check=True)


def download(work):
    """{"repository", "version", "digest", "from": the release's files, "script": its unpacked program}."""
    pin = lock()
    out = os.path.join(work, "release")
    os.makedirs(out)
    base = release_base(pin)
    archive = "sos-adapter-%s.tar.gz" % pin["version"]
    for name in (archive, "SHA256SUMS", "SHA256SUMS.sig"):
        fetch(base + name, os.path.join(out, name))
    if sha256(os.path.join(out, archive)) != pin["digest"]:
        raise SystemExit("sos-adapter %s: the archive is not the pinned one" % pin["version"])
    print("ok: the sos-adapter %s archive has the pinned digest" % pin["version"], flush=True)
    verify(out, os.path.join(HERE, "sos-adapter.allowed_signers"), "release@sos-adapter")
    with tarfile.open(os.path.join(out, archive)) as tar:   # checked above: its digest and its signature
        tar.extractall(os.path.join(work, "cli"))
    pin["from"] = out
    pin["script"] = os.path.join(work, "cli", "sos-adapter-%s" % pin["version"], "sos-adapter")
    return pin


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print(__doc__.split("\n\n")[1], file=sys.stderr)
        sys.exit(2)
    stdout = os.dup(1)
    os.dup2(2, 1)   # the checks' own output (ssh-keygen, sha256sum) to stderr: stdout is the path only
    path = download(sys.argv[1])["script"]
    os.write(stdout, (path + "\n").encode())
