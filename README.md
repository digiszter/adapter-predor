# predor-push

A School OS external adapter for the Predor Enterprise Server access control system. It reads the passes and the card
holders from the server's SQLite database and pushes them to School OS's `core.entry_system` function over HTTPS. It
runs every two minutes from a systemd timer on the machine of the Predor server; Python 3.8+, standard library only.
It is installed, updated and rolled back by [sos-adapter](https://github.com/digiszter/sos-adapter) from this
repository's signed releases (adapter type `predor.entry-system`).

## How it works

Each run reads the events after its cursor (the last Predor event id School OS has acknowledged) and sends:

- every event of an entrance door: a granted card use with its person, or an unknown card without one (`result:
  unknown_card`), with the door's id and name, its point (`entrance`, `both_ways`, `entry_only`) and the direction of
  the reader (`[In]`/`[Out]` at the end of the reader's name, otherwise the door-reader direction in Predor);
- of every other door, only a person's first granted card use of the day, as an `inside` mark without a direction (it
  shows that someone was in the building, e.g. after coming in behind someone else).

Doors are named by their Predor door id, which stays when a door is renamed. A message's id is the Predor event id,
its time the event's local time with the machine's offset (milliseconds kept); a person's id is the Predor user id.
Card numbers are not sent with the events.

Once every `PREDOR_PEOPLE_HOURS` (20) it sends the person directory as a full snapshot: every active card holder with
a current card, with the family and given names (trimmed), the first department as the group, and the cards. Birth
dates and other personal data are never read. A card holder without any name is left out (with an alert).

## Doors

`predor-push.py --doors [--since YYYY-MM-DD]` lists the doors that had passes (id, how the settings classify them, the
number of events, the latest one, the name). Classify them in the settings:

| Setting | Point | Meaning on School OS's screens |
|---|---|---|
| `PREDOR_ENTRANCES` | `entrance` | a pass in is an arrival, a pass out a leaving |
| `PREDOR_BOTH_WAYS` | `both_ways` | one reader both ways: someone inside passing it is leaving |
| `PREDOR_ENTRY_ONLY` | `entry_only` | an arrival only when the person is not inside yet |
| `PREDOR_SKIP` | — | never sent (e.g. a door of outside users) |
| any other door | `inside` | only the first card use of the day |

### Passes that cannot be sent

An entrance event whose reader has no direction (`[In]`/`[Out]` at the end of its name, or a current door-reader
direction), or a granted card use at an entrance without a person, cannot become a message. The cursor stops before it
and every run alerts with its id and door; no pass after it is sent, so nothing is lost (the person directory still
goes). Fix the reader in Predor and
the next run sends it and the rest. To leave the door's events out instead, move the door to `PREDOR_SKIP` (or out of the
entrance settings: then only the first card use of the day goes); to give up only this one event, set the cursor past it
(`--set-cursor <id>`).

## The source

The database is opened read-only (`mode=ro`). The Predor server keeps it in WAL mode; a reader then needs the
server's `-shm` file, and reading it is enough. The unit runs under its own dynamic user with a read-only file
system, so the database, its `-wal` and `-shm` files and their directory must be readable by every user (the server's
usual `664`/`755`). `predor-push.py --check` shows the journal mode, the event range and the newest event, and that the
process cannot write the database. While the server is stopped and its `-shm` file is gone, the open fails; the run
says so and the next one tries again.

Predor's event ids are never reused (`AUTOINCREMENT`). The adapter still checks every run:

- **The source's ids go back** (its newest event is before the cursor: the database was restored from a backup or
  replaced): nothing is sent, alert. Check the database; when it is the right one, set the cursor (`--set-cursor`) to
  the day or id to go on from. Events School OS already has come back as duplicates.
- **Events are gone** (the oldest event is after the cursor + 1, or an id is missing between the cursor and the events
  read after it: deleted before they were read): alert before the cursor moves past them (also when a delivery is
  acknowledged only in part), the rest goes on. They cannot be sent any more; the alert names the ranges. The server may delete some of its events by itself (an old database's history can have many gaps);
  a gap after the cursor is reported, whatever it was.

## Delivery and alerts

The cursor lives in the state directory (`/var/lib/sos-adapter-<instance>/state.json`, atomic write) and moves only
after School OS acknowledged a message durably (`accepted` or `duplicate`), message by message. There is no spool: the
source keeps its events, and a resend is always safe (a second delivery is a `duplicate`, without a second side
effect).

- `503`, `429`, `5xx`, a timeout, no answer or a `transient` outcome: the cursor stays before it; retried with a
  doubling wait (`PREDOR_SEND_ATTEMPTS`, 3), honouring `Retry-After`. A longer wait than `PREDOR_MAX_WAIT` (120 s) ends
  the run and is kept (`hold.json`) until the time passed: e.g. while School OS is being restored.
- An acknowledgement for another message id, `400`, `401`, `403`, `404`, `413` or a redirect: the cursor stays, alert,
  the run ends. A redirect is never followed.
- `permanent` or `uncertain`: the message is recorded in `failed.jsonl` (id, outcome, reason), alert, and the cursor
  goes on: it is never sent again unchanged. After fixing the cause, set the cursor back before it.
- Nothing acknowledged for `PREDOR_ALERT_MINUTES` (30) while the source has new events, or the source unreadable that
  long: alert.

Every alert is an `ALERT:` line in the journal, exit code 1 (the unit becomes `failed`) and an entry in
`status.json`. `--status` prints the last run (cursor, the source's newest event and how far behind it is, when it
last caught up, the counts, the last person directory) and the refused ids; it never prints the token.

**After School OS is restored from a backup**, set the cursor back to the backup's day: the events School OS has come
back as duplicates, the missing ones are stored, each once.

## Settings

`/etc/sos-adapter/instances/<instance>/env` (root, 600), created by sos-adapter from `predor-push.env.example`:

| Variable | Meaning |
|---|---|
| `SOS_URL` | the School OS address; `https://` only |
| `SOS_INSTANCE`, `SOS_TOKEN` | the School OS binding instance and its own secret |
| `PREDOR_DB` | the Predor server's SQLite database |
| `PREDOR_ENTRANCES`, `PREDOR_BOTH_WAYS`, `PREDOR_ENTRY_ONLY`, `PREDOR_SKIP` | door ids, separated by commas ("Doors") |
| `PREDOR_START` | the first cursor, when there is none: a day or an event id ("Taking over") |
| `TZ` | the Predor server's time zone, if it is not the machine's own |
| `PREDOR_PEOPLE_HOURS` | hours between two person directories (20) |
| `PREDOR_BATCH`, `PREDOR_SCAN` | messages per request (100, at most 100), events read at a time (2000) |
| `PREDOR_SEND_ATTEMPTS`, `PREDOR_MAX_WAIT`, `PREDOR_HTTP_TIMEOUT` | attempts (3), longest wait between them (120 s), the request's timeout (60 s) |
| `PREDOR_ALERT_MINUTES` | the freshness alert (30) |

## Install

The host's deployment manifest pins the instance (see sos-adapter's README for the bootstrap and trust anchors):

```yaml
instances:
  entry-system:
    adapter: predor.entry-system
    binding: core.entry_system/<binding instance>
    repository: digiszter/adapter-predor
    version: X.Y.Z
    digest: sha256:<sha256 of predor-push-X.Y.Z.tar.gz>
```

```sh
sos-adapter entry-system install
sudoedit /etc/sos-adapter/instances/entry-system/env
sos-adapter entry-system install          # settings complete: the timer is enabled
sos-adapter entry-system validate
systemctl start sos-entry-system_predor-push.service && sos-adapter entry-system logs -n 20
```

Updates and rollbacks: `sos-adapter <instance> update plan | update apply | rollback`; the cursor and the settings
stay.

Manual commands (`--status`, `--check`, `--doors`, `--dry-run`, `--set-cursor`) run as the unit's user:

```sh
i=entry-system
systemd-run --wait --pipe -p EnvironmentFile=/etc/sos-adapter/instances/$i/env -p DynamicUser=yes -p User=sos-$i \
  -p StateDirectory=sos-adapter-$i -p ProtectSystem=strict python3 /opt/sos-adapter/adapters/$i/current/predor-push.py --status
```

`--dry-run [--after ID | --since YYYY-MM-DD] [--limit N] [--people]` prints the messages that would be sent and sends
nothing.

## Taking over

From another sender of the same Predor server (a School OS installation that received these events before): stop and
disable that sender first, so that never two send at once. Take its last acknowledged event id as the first cursor
(`PREDOR_START=<id>`, or `--set-cursor <id>` before the timer is enabled), then install. If the earlier sender used the
same event and person ids, School OS can continue its numbering (see its documentation of `core.entry_system`), and a
resend of an older event is a duplicate.

## School OS side

Bind the adapter in the School OS settings with its own secret, check the settings, then set `SOS_INSTANCE` and
`SOS_TOKEN` in the adapter's env:

```yaml
adapters:
  core:
    entry_system:
      <binding instance>:
        enabled: true
        transport: https
        provider: predor.predor_push
        credentials: [{secret: <secret name>}]
```

## Compatibility

predor-push 1.x needs sos-adapter ≥ 0.1.4 and < 1.0.0, and speaks `core.entry_system` 1.0 (later 1.x versions accept
it). The adapter follows Semantic Versioning. It reads the tables `Event_`, `User_`, `Card_`, `CardUserRelation_`,
`Department_`, `DepartmentUserRelation_` and `DoorReaderRelation_` of the Predor Enterprise Server database.

## Releases

No version is written by hand: a checkout carries none (`version` and `check.expect` in `adapter.yaml` and `VERSION`
in `predor-push.py` hold the placeholder 0.0.0), the published releases and their tags `vX.Y.Z` hold them. Once CI has
passed on a push to `main`, `.github/workflows/release.yml` (`tools/release.py`) releases the commit when a **release
input** changed since the last published release:

| | |
|---|---|
| a release input (releases) | `adapter.yaml` and the files it lists (the program, its units, the settings' example, the licence), the packaging (`tools/package.py`); the version lines are read as the placeholder |
| not one (releases nothing) | `README.md` and `CHANGELOG.md` (they ship, as the package's documentation: the next release carries them), tests and their fixtures, `tools/release.py`, `ci.sh`, `.github/`, `renovate.json` (CI's actions only: the adapter has no dependency of its own; one it shipped would be a listed file, so an input) |

The version is the last one raised by the [Conventional Commits](https://www.conventionalcommits.org) of the commits
that changed an input, so the commit's type is the change's Semantic Versioning class and reviewed with it: a breaking
change (`feat!:`, `fix!:`, or a `BREAKING CHANGE:` footer) raises the major, `feat` the minor, anything else the patch.
Below 1.0.0 a breaking change raises the minor and anything else the patch. A merge commit that changed an input
itself (a conflict resolved, a change made while merging) counts by its own subject when that is a Conventional Commit;
a "Merge pull request" subject adds no entry. A breaking change is what needs the
installation to act: a renamed or a new required setting, another function or contract major, a state format an old
release cannot read. `adapter.yaml` sets a floor: a new required setting, a state format one side cannot read, a
function dropped or of another major is a breaking change whatever the commits say, and `./ci.sh` fails on the pull
request until a commit declares it. A file of the program `adapter.yaml` does not list (in the directory of a listed
file, a Python file at the top, or any file of the repository the program imports, directly or not) would be left out
of the package: `./ci.sh`, the build and the release run fail on it until it is listed. A file the program reads
otherwise (a data file, a module imported by a computed name) is not seen: list it with the change that uses it.
`./ci.sh` prints what merging the checkout's HEAD releases (`tools/release.py plan`). Several changes released together
are one pull request (or merges in a row: a run releases everything merged before it).

The release, in one run at a time: the package (`tools/package.py`: a reproducible archive of `adapter.yaml` and the
files it lists, the version written into its three places, `CHANGELOG.md` with the new entry generated from the
commits), `SHA256SUMS` signed with the repository's release key (an SSH key, principal `release@adapter-predor`; its
only copy is the `RELEASE_SIGNING_KEY` secret, its public half is `allowed_signers`), a draft GitHub Release with the
three files, the files downloaded and compared, then the release published (GitHub makes the tag `vX.Y.Z` on the
commit only then), downloaded and compared once more, the tag checked. A run that stopped half way leaves at most a
draft, which the next run (a rerun, the next push, the daily run) deletes before it makes the release. Every run first
downloads the last published release and checks it (the signature, the digest, and the archive's files against its
commit's, read with that commit's own `tools/package.py`; for 1.0.3 and before, built before the automatic releases,
the signature and the digest), so a run stopped after publishing leaves nothing unchecked; a release that does not
verify fails every run until an owner decides. A version is released once: one whose tag exists is never made again, a
published release is never changed (and, with the repository's immutable releases on, cannot be). A commit that needs
a release but whose CI failed fails the release run. `sos-adapter` checks the signature against the host's copy of
`allowed_signers` and the archive against the pinned digest. Check a release by hand:

```sh
gh release download vX.Y.Z -R digiszter/adapter-predor -D predor-push-X.Y.Z && cd predor-push-X.Y.Z
ssh-keygen -Y verify -f allowed_signers -I release@adapter-predor -n file -s SHA256SUMS.sig < SHA256SUMS
sha256sum --check --strict SHA256SUMS
```

## Development

`./ci.sh` runs the tests against a synthetic Predor database and a fake School OS (doors and points, directions, the
inside marks, the person directory, the cursor, outages, refusals, an id reset and gaps, read-only access, no secrets
in output, package manifest and units, the release tools) and prints the release plan ("Releases"); `./ci.sh dist DIR
[VERSION]` also builds the package. With `SOS_ADAPTER=<path to sos-adapter>` it also validates the manifest and
rendered units with sos-adapter. `tests/fixtures/host-fixture.json` holds the messages for the synthetic site (its
`version` is a checkout's placeholder: a release's is its tag); regenerate it with `PREDOR_UPDATE_FIXTURES=1 ./ci.sh`.

## Licence

Copyright 2026 Frank Tamás. Licensed under the Apache License, Version 2.0 (`LICENSE`).
