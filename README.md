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

A pull request releases by bumping the version: `VERSION`, `predor-push.py`, `adapter.yaml` and the top `CHANGELOG.md`
entry. When it is merged, the release workflow on `main` builds a reproducible package (`./ci.sh dist`), signs
`SHA256SUMS` with an SSH key, tags the commit `vX.Y.Z` and publishes `predor-push-X.Y.Z.tar.gz`, `SHA256SUMS` and
`SHA256SUMS.sig`. A push to `main` whose version is released already does nothing. Pushing the tag `vX.Y.Z` of a commit
on `main` by hand releases the same way. Each version is released once and never replaced.

```sh
gh release download vX.Y.Z -R digiszter/adapter-predor -D predor-push-X.Y.Z && cd predor-push-X.Y.Z
ssh-keygen -Y verify -f allowed_signers -I release@adapter-predor -n file -s SHA256SUMS.sig < SHA256SUMS
sha256sum --check --strict SHA256SUMS
```

## Development

`./ci.sh` checks version consistency and runs the tests against a synthetic Predor database and a fake School OS
(doors and points, directions, the inside marks, the person directory, the cursor, outages, refusals, an id reset and
gaps, read-only access, no secrets in output, package manifest and units). With `SOS_ADAPTER=<path to sos-adapter>` it
also validates the manifest and rendered units with sos-adapter. `tests/fixtures/host-fixture.json` holds the messages
for the synthetic site; regenerate it with `PREDOR_UPDATE_FIXTURES=1 ./ci.sh`.

## Licence

Copyright 2026 Frank Tamás. Licensed under the Apache License, Version 2.0 (`LICENSE`).
