# Changelog: predor-push, the Predor access control adapter

The adapter's versions (Semantic Versioning). The School OS side it talks to is in `README.md`, "Compatibility".
After 1.0.3 the release writes each version's entry from the Conventional Commits that changed the package
(`README.md`, "Releases"): the GitHub Release and the package's `CHANGELOG.md` carry it; this file holds only the
entries written by hand before.

## 1.0.3 — 2026-12-02

- The dry run's options (`--after`, `--limit`, `--people`) and `--since` (the dry run's and `--doors`') are refused with
  exit code 2 when given to another command, instead of being ignored: `predor-push --after 8` ran a real delivery.

## 1.0.2 — 2026-12-01

- The ids missing after the cursor are checked before the delivery, not after it: a delivery acknowledged only in part
  (then a transient answer) moved the cursor past a missing id without the alert.

## 1.0.1 — 2026-12-01

- An entrance event that cannot be sent (its reader has no direction, or a granted use has no person) now stops the
  cursor before it, with an alert every run, instead of being passed: after the fix in Predor it goes by itself.
- An event id missing between the cursor and the events read after it (deleted before it was read) is alerted once,
  with its ranges; until now only a gap before the oldest event was.

## 1.0.0 — 2026-12-01

- The first release: the passes of the entrance doors, the first inside card use of the day and the person directory,
  read only from the Predor database and pushed to `core.entry_system` 1.0 over HTTPS, as an sos-adapter package.
