# predor-push

A School OS external adapter for the Predor Enterprise Server access control system. It reads the passes and the card
holders from the server's SQLite database (read-only) and pushes them to School OS's `core.entry_system` function over
HTTPS. It runs every two minutes from a systemd timer on the Predor server's machine; Python 3.8+, standard library
only. [sos-adapter](https://github.com/digiszter/sos-adapter) installs, updates and rolls it back from this repository's
signed releases (adapter type `predor.entry-system`).

## How it works

Each run sends the Predor events after its cursor (the last event id School OS has acknowledged):

- every event of an entrance door: a granted card use with its person, or an unknown card (`result: unknown_card`),
  with the door's id, name, point and the reader's direction (`[In]`/`[Out]` at the end of the reader's name,
  otherwise the door-reader direction in Predor);
- of any other door, only a person's first granted card use of the day, as an `inside` mark without a direction.

A message's id is the Predor event id, its time the event's local time with the machine's offset; a person's id is the
Predor user id. Card numbers are not sent with the events.

Every `PREDOR_PEOPLE_HOURS` it also sends the person directory as a full snapshot: every active card holder with a
current card (family and given name, first department as the group, cards). Birth dates and other personal data are
never read; a card holder without a name is left out with an alert.

## Doors

Doors are identified by their Predor door id. `predor-push.py --doors [--since YYYY-MM-DD]` lists the doors with
passes and how the settings classify them.

| Setting | Point | Meaning |
|---|---|---|
| `PREDOR_ENTRANCES` | `entrance` | a pass in is an arrival, a pass out a leaving |
| `PREDOR_BOTH_WAYS` | `both_ways` | one reader both ways: someone inside passing it is leaving |
| `PREDOR_ENTRY_ONLY` | `entry_only` | an arrival only when the person is not inside yet |
| `PREDOR_SKIP` | — | never sent |
| any other door | `inside` | only the first card use of the day |

An entrance event without a reader direction, or a granted entrance event without a person, cannot be sent: the cursor
stops before it and every run alerts with its id and door (the person directory still goes). Fix the reader in Predor,
move the door to another setting, or skip the event with `--set-cursor <id>`.

## The source

The database is opened read-only (`mode=ro`) under the unit's own dynamic user, so the database, its `-wal` and `-shm`
files and their directory must be readable by every user (`664`/`755`). `--check` shows the journal mode, the event
range, the newest event and that the database is not writable. While the server is stopped and its `-shm` file is
gone, a run fails and the next one tries again.

Every run also checks the source:

- **Ids go back** (the newest event is before the cursor: the database was restored or replaced): nothing is sent,
  alert. Once the database is confirmed, set the cursor with `--set-cursor`.
- **Events are gone** (ids missing after the cursor): alert with the missing ranges before the cursor passes them; the
  rest is sent.

## Delivery

The cursor (`/var/lib/sos-adapter-<instance>/state.json`) moves only after School OS acknowledged a message durably
(`accepted` or `duplicate`). There is no spool; a resend is always safe.

| Answer | Effect |
|---|---|
| `429`, `5xx`, timeout, no answer, `transient` | retried with a doubling wait (`PREDOR_SEND_ATTEMPTS`), honouring `Retry-After`; a wait longer than `PREDOR_MAX_WAIT` ends the run and is kept in `hold.json` |
| another message id, `400`, `401`, `403`, `404`, `413`, a redirect | the cursor stays, alert, the run ends; redirects are never followed |
| `permanent`, `uncertain` | recorded in `failed.jsonl`, alert, the cursor goes on |

Nothing acknowledged for `PREDOR_ALERT_MINUTES` while the source has new events, or the source unreadable that long,
is an alert too. Every alert is an `ALERT:` line in the journal, exit code 1 and an entry in `status.json`. `--status`
prints the last run, the cursor, the lag behind the source and the refused ids; it never prints the token.

After School OS is restored from a backup, set the cursor back to the backup's day: events School OS already has come
back as duplicates.

## Settings

`/etc/sos-adapter/instances/<instance>/env` (root, `600`), created from `predor-push.env.example`:

| Variable | Meaning (default) |
|---|---|
| `SOS_URL` | the School OS address, `https://` only |
| `SOS_INSTANCE`, `SOS_TOKEN` | the School OS binding instance and its secret |
| `PREDOR_DB` | the Predor server's SQLite database |
| `PREDOR_ENTRANCES`, `PREDOR_BOTH_WAYS`, `PREDOR_ENTRY_ONLY`, `PREDOR_SKIP` | comma-separated door ids ("Doors") |
| `PREDOR_START` | the first cursor when there is none: a day or an event id |
| `TZ` | the Predor server's time zone, if not the machine's |
| `PREDOR_PEOPLE_HOURS` | hours between two person directories (20) |
| `PREDOR_BATCH`, `PREDOR_SCAN` | messages per request (100, at most 100), events read at a time (2000) |
| `PREDOR_SEND_ATTEMPTS`, `PREDOR_MAX_WAIT`, `PREDOR_HTTP_TIMEOUT` | attempts (3), longest wait in seconds (120), request timeout in seconds (60) |
| `PREDOR_ALERT_MINUTES` | minutes without delivery before an alert (30) |

## Install

Pin the instance in the host's deployment manifest (see sos-adapter's README):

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
sos-adapter entry-system install          # with complete settings the timer is enabled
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

To replace another sender of the same Predor server: stop and disable it first, so that two never send at once. Set
its last acknowledged event id as the first cursor (`PREDOR_START=<id>`, or `--set-cursor <id>` before the timer is
enabled), then install. With the same event and person ids, a resent event is a duplicate in School OS.

## School OS side

Bind the adapter in the School OS settings with its own secret, then set `SOS_INSTANCE` and `SOS_TOKEN` in the env:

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

The supported sos-adapter versions and the `core.entry_system` contract version are in `adapter.yaml`
(`compatibility`). The adapter follows Semantic Versioning. It reads the tables `Event_`, `User_`, `Card_`,
`CardUserRelation_`, `Department_`, `DepartmentUserRelation_` and `DoorReaderRelation_`.

## Releases

No version is written by hand: a checkout holds the placeholder 0.0.0, a release's tag `X.Y.Z` holds the version
(the releases up to 1.0.4 are tagged `vX.Y.Z`; they count the same, and their version is never made again).
After CI passes on `main`, `.github/workflows/release.yml` (`tools/release.py`) releases the commit when a release
input changed: `adapter.yaml`, the files it lists, or `tools/package.py`. The version follows the
[Conventional Commits](https://www.conventionalcommits.org) of those changes (a breaking change raises the major,
`feat` the minor, anything else the patch; below 1.0.0 a breaking change raises the minor, anything else the
patch). `adapter.yaml` sets a floor: a new required setting, an unreadable state format or another function major is
a breaking change, and `./ci.sh` fails until a commit declares it. Every file of the program must be listed in `adapter.yaml`.

`SHA256SUMS` is signed with the release key (an SSH key, principal `release@adapter-predor`); `allowed_signers` holds
its public half and exactly one key. A published release is never changed; one that does not verify fails every
release run until an owner acts. Check a release by hand:

```sh
gh release download X.Y.Z -R digiszter/adapter-predor -D predor-push-X.Y.Z && cd predor-push-X.Y.Z
ssh-keygen -Y verify -f allowed_signers -I release@adapter-predor -n file -s SHA256SUMS.sig < SHA256SUMS
sha256sum --check --strict SHA256SUMS
```

The release tool is the one of [adapter-template](https://github.com/digiszter/adapter-template), with two differences:

- a merge commit that changed a release input itself (a conflict's resolution) counts by its own Conventional Commit
  subject, where the template leaves merge commits out (`commits()`);
- its messages about the release key point to this section, not to the template's guide.

## Development

```sh
./ci.sh                          # tests (synthetic Predor database, fake School OS) and the release plan
./ci.sh dist DIR [VERSION]       # also builds the release package into DIR
PREDOR_UPDATE_FIXTURES=1 ./ci.sh # regenerates tests/fixtures/host-fixture.json
```

CI also checks every message of the host fixture against the published schema of `core.entry_system`
(`tests/test_contract.py`). `tests/schemas/` holds it byte for byte as
[integration-contract](https://github.com/digiszter/integration-contract) 1.1.5 publishes it
(`entry-events/schema-1.0.json`); a published schema never changes, a new contract version is a new file. Locally the
check needs `pip install -r requirements-ci.txt`, otherwise it is skipped.

With `SOS_ADAPTER=<path to sos-adapter>` the tests also validate the manifest and the rendered units with sos-adapter.
CI does this with the release pinned in `tests/trial/sos-adapter.lock`: `python3 tests/trial/sos_adapter.py DIR`
downloads it into DIR, checks its digest and its signature (`tests/trial/sos-adapter.allowed_signers`) and prints the
path to set `SOS_ADAPTER` to.

## Licence

Licensed under the Apache License, Version 2.0 (`LICENSE`).
