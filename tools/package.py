#!/usr/bin/env python3
"""The release package, the one recipe for it: ./ci.sh dist, the release (tools/release.py) and the host trial build
it here.

  tools/package.py DIR [VERSION] [--changelog FILE]

DIR/<program>-<VERSION>.tar.gz holds adapter.yaml and the files it lists, nothing else; DIR/SHA256SUMS its digest. A
checkout carries no version: adapter.yaml's `version` and `check.expect` and the program's `VERSION = "..."` line hold
the placeholder 0.0.0, and the package gets VERSION written into them (each must hold the placeholder exactly once, so
a version written by hand fails the build). The program's name is the first word of `check.expect`. The package's
CHANGELOG.md is FILE (tools/release.py generates it from the history), or the checkout's. A reproducible archive: fixed
order, owner, mode and time, so the same input gives the same bytes. Without VERSION it is the placeholder (CI's
build of a pull request)."""

import argparse
import ast
import gzip
import hashlib
import io
import os
import re
import subprocess
import sys
import tarfile

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
PLACEHOLDER = "0.0.0"
MTIME = 946684800   # 2000-01-01T00:00:00Z
VERSION_RE = re.compile(r'^\d+\.\d+\.\d+$')
# The lines that carry the version: adapter.yaml's two and the program's own (in one of the files it lists).
MANIFEST_LINES = (re.compile(r"^(version: )(\S+)$", re.M), re.compile(r"^(  expect: \S+ )(\S+)$", re.M))
PROGRAM_LINE = re.compile(r'^(VERSION = ")([^"]*)(")$', re.M)


def listed(manifest):
    """The files adapter.yaml lists (the same reading as sos-adapter's: `  - path: `)."""
    return re.findall(r"^  - path: (.*)$", manifest, re.M)


def unlisted(paths, manifest, read=None):
    """The files of paths that are the program's but adapter.yaml does not list, so the package would leave them out:
    those in (or below) the directory of a listed file, the Python files at the top, and (with read: read(path) ->
    (mode, bytes)) every file of the tree the listed Python files import, directly or not, wherever it is."""
    names = set(listed(manifest)) | {"adapter.yaml"}
    dirs = {os.path.dirname(rel) for rel in names} - {""}
    out = {rel for rel in paths
           if rel not in names and "__pycache__" not in rel.split("/") and not rel.endswith(".pyc")
           and (any(rel.startswith(d + "/") for d in dirs) or ("/" not in rel and rel.endswith(".py")))}
    if read is not None:
        out |= imported(set(paths), read, sorted(rel for rel in names if rel.endswith(".py"))) - names
    return sorted(out)


def imported(paths, read, start):
    """The files of paths the Python files start import, directly or through each other (a static reading: import and
    from-import statements anywhere in a file, relative ones too). A module is looked for at the top of the tree and
    next to each file of start (a script's directory is on its path)."""
    roots = sorted({""} | {os.path.dirname(rel) for rel in start})
    found, todo = set(), [rel for rel in start if rel in paths]

    def module(base, dotted):
        """The files that importing `dotted` below the directory base reads: its packages' __init__.py, and itself."""
        parts = [part for part in dotted.split(".") if part]
        out = []
        for count in range(1, len(parts) + 1):
            path = "/".join(([base] if base else []) + parts[:count])
            for candidate in (path + "/__init__.py",) + ((path + ".py",) if count == len(parts) else ()):
                if candidate in paths:
                    out.append(candidate)
        return out

    while todo:
        rel = todo.pop()
        if rel in found:
            continue
        found.add(rel)
        if not rel.endswith(".py"):
            continue
        try:
            tree = ast.parse(read(rel)[1].decode("utf-8", "replace"), rel)
        except (SyntaxError, ValueError):
            continue
        for node in ast.walk(tree):
            wanted = []
            if isinstance(node, ast.Import):
                wanted = [(root, alias.name) for root in roots for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                if node.level:
                    base = os.path.dirname(rel)
                    for _ in range(node.level - 1):
                        base = os.path.dirname(base)
                    bases = [base]
                else:
                    bases = roots
                name = node.module or ""
                wanted = [(base, name) for base in bases if name]
                wanted += [(base, (name + "." if name else "") + alias.name) for base in bases for alias in node.names
                           if alias.name != "*"]
            for base, dotted in wanted:
                todo.extend(module(base, dotted))
    return found


def check_listed(paths, manifest, read=None):
    missing = unlisted(paths, manifest, read)
    if missing:
        raise SystemExit("adapter.yaml does not list %s: the package would leave them out; add each to its `files`"
                         % ", ".join(missing))


def program(manifest):
    match = re.search(r"^  expect: (\S+) \S+$", manifest, re.M)
    if not match:
        raise SystemExit("adapter.yaml: no `check.expect: <program> <version>`")
    return match.group(1)


def stamp(rel, data, version, strict=True):
    """The file with `version` in its version lines. strict: each of them holds the placeholder (a checkout's file);
    otherwise any version is replaced (an older commit's file, read as a release input)."""
    lines = MANIFEST_LINES if rel == "adapter.yaml" else (PROGRAM_LINE,)
    text = data.decode("utf-8")
    for line in lines:
        found = line.findall(text)
        if rel == "adapter.yaml" and len(found) != 1:
            raise SystemExit("adapter.yaml: %d lines match %r, not one" % (len(found), line.pattern))
        if strict and any(match[1] != PLACEHOLDER for match in found):
            raise SystemExit("%s: a version line holds %s, not the placeholder %s: the build writes the version"
                             % (rel, ", ".join(match[1] for match in found), PLACEHOLDER))
        text = line.sub(lambda m: m.group(1) + version + (m.group(3) if m.re is PROGRAM_LINE else ""), text)
    return text.encode("utf-8")


def contents(read, version, changelog=None, strict=True):
    """[(path, mode, bytes)] of the package, sorted: read(path) -> (mode, bytes) reads the tree (a checkout or a
    commit; read.paths: the tree's files). The program's version line must be in exactly one listed file, and every
    file of the program must be listed (strict)."""
    manifest = read("adapter.yaml")[1].decode("utf-8")
    if strict and getattr(read, "paths", None) is not None:
        check_listed(read.paths, manifest, read)
    out = []
    versioned = []
    for rel in sorted(set(["adapter.yaml"] + listed(manifest))):
        mode, data = read(rel)
        if rel == "CHANGELOG.md" and changelog is not None:
            data = changelog
        elif rel == "adapter.yaml":
            data = stamp(rel, data, version, strict)
        elif rel.endswith(".py") and PROGRAM_LINE.search(data.decode("utf-8", "replace")):
            versioned.append(rel)
            data = stamp(rel, data, version, strict)
        out.append((rel, mode, data))
    if strict and len(versioned) != 1:
        raise SystemExit("the program's `VERSION = \"%s\"` line is in %d listed files, not one: %s"
                         % (PLACEHOLDER, len(versioned), ", ".join(versioned) or "none"))
    return out


def checkout(root):
    def read(rel):
        path = os.path.join(root, rel)
        with open(path, "rb") as handle:
            data = handle.read()
        return (0o755 if os.access(path, os.X_OK) else 0o644), data
    read.paths = tracked(root)
    return read


def tracked(root):
    """The checkout's files: git's, else every file but .git's."""
    try:
        out = subprocess.run(["git", "ls-files", "-z"], cwd=root, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             check=True).stdout.decode("utf-8")
        names = [name for name in out.split("\0") if name]
    except (OSError, subprocess.CalledProcessError):
        names = []
    if not names:
        for base, dirs, files in os.walk(root):
            dirs[:] = [d for d in dirs if d != ".git"]
            names += [os.path.relpath(os.path.join(base, f), root) for f in files]
    return [name for name in names if os.path.isfile(os.path.join(root, name))]


def sha256_file(path):
    with open(path, "rb") as handle:
        return hashlib.sha256(handle.read()).hexdigest()


def build(out, version=PLACEHOLDER, changelog=None, read=None):
    """Writes out/<program>-<version>.tar.gz and out/SHA256SUMS of the tree read reads (the checkout by default);
    returns the archive's path."""
    if not VERSION_RE.match(version):
        raise SystemExit("not a version X.Y.Z: %s" % version)
    read = read or checkout(REPO)
    name = program(read("adapter.yaml")[1].decode("utf-8"))
    files = contents(read, version, changelog)
    os.makedirs(out, exist_ok=True)
    archive = os.path.join(out, "%s-%s.tar.gz" % (name, version))
    with open(archive, "wb") as raw:
        with gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as zipped:
            with tarfile.open(fileobj=zipped, mode="w", format=tarfile.PAX_FORMAT) as tar:
                for rel, mode, data in files:
                    info = tarfile.TarInfo("%s-%s/%s" % (name, version, rel))
                    info.size, info.mode, info.mtime = len(data), mode, MTIME
                    tar.addfile(info, io.BytesIO(data))
    with open(os.path.join(out, "SHA256SUMS"), "w") as handle:
        handle.write("%s  %s\n" % (sha256_file(archive), os.path.basename(archive)))
    return archive


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("dir")
    parser.add_argument("version", nargs="?", default=PLACEHOLDER)
    parser.add_argument("--changelog", help="the package's CHANGELOG.md")
    args = parser.parse_args(argv)
    changelog = None
    if args.changelog:
        with open(args.changelog, "rb") as handle:
            changelog = handle.read()
    build(args.dir, args.version, changelog)
    with open(os.path.join(args.dir, "SHA256SUMS")) as handle:
        sys.stdout.write(handle.read())
    return 0


if __name__ == "__main__":
    sys.exit(main())
