#!/bin/sh
# The adapter's one check, the same locally and in CI (.github/workflows/ci.yml on Python 3.8 and a current Python 3):
# the tests pass (a synthetic Predor database, a fake School OS: loopback only, no real server, host or credential; the
# package manifest and its units; the release tools), the committed host fixture is what the adapter sends, and the
# release plan: what merging HEAD releases (tools/release.py plan; it fails when adapter.yaml needs a breaking change's
# version no commit declares). No version is checked here: a checkout carries none (README.md, "Releases").
#
#   ./ci.sh                    the check
#   ./ci.sh dist DIR [VERSION] the check, then the release package (tools/package.py): DIR/predor-push-<VERSION>.tar.gz
#                              (adapter.yaml and the files it lists, nothing else) and DIR/SHA256SUMS; VERSION is the
#                              checkout's placeholder 0.0.0 unless given
#
# With requirements-ci.txt installed (CI's current Python 3) the host fixture's messages are also checked against the
# published schema (tests/test_contract.py); without it that test is skipped.
#
# PREDOR_UPDATE_FIXTURES=1 ./ci.sh rewrites tests/fixtures/host-fixture.json.
set -eu
cd "$(dirname "$0")"
python3 --version
python3 -B -m unittest discover -s tests
python3 -B tools/release.py plan
if [ "${1:-}" = dist ]; then
    python3 -B tools/package.py "${2:?usage: ./ci.sh dist DIR [VERSION]}" ${3:+"$3"}
fi
