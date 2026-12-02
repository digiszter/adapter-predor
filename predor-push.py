#!/usr/bin/env python3
"""Predor access control adapter: read the passes and the card holders of a Predor Enterprise Server and push them to
School OS.

Runs on the machine of the Predor server (Python 3.8+, standard library only) from a systemd timer every two minutes.
It only READS the Predor SQLite database (mode=ro, in WAL mode while the server keeps writing it) and sends to the
vendor-neutral function core.entry_system 1.0 (documented by School OS):
POST /api/integration/v1/core.entry_system/<SOS_INSTANCE> with X-Integration-Token, its own credential.

  - Passes: every event of an entrance door (granted, or an unknown card), with the door's point (entrance, both_ways,
    entry_only) and direction; of every other door (except the skipped ones) only a person's first granted card use of
    the day, as an inside mark without a door name or direction.
  - The person directory: every active card holder with a card (id, name, group, cards; no birth date), as a full
    snapshot, once every PREDOR_PEOPLE_HOURS.

The source keeps its events, so there is no spool: the cursor (the last Predor event id School OS has acknowledged,
in the state directory) moves only after the host's durable acknowledgement (accepted or duplicate), message by
message. A resend is always safe: an event's id is the Predor event id, a second delivery is a duplicate.

  predor-push.py                 one run (what the timer does)
  predor-push.py --status        the last run, the cursor and how far behind the source it is
  predor-push.py --check         the settings and the source: readable, read-only, its newest event
  predor-push.py --doors [--since YYYY-MM-DD]
                                 the source's doors: id, name, events, and how the settings classify them
  predor-push.py --dry-run [--after ID | --since YYYY-MM-DD] [--limit N] [--people]
                                 print the messages that would be sent (JSON), send nothing
  predor-push.py --set-cursor ID|YYYY-MM-DD
                                 move the cursor: back for a resend (e.g. after School OS was restored), or to start

Configuration comes from the environment (see predor-push.env.example and README.md). Nothing secret is printed.
"""

import argparse
import datetime
import fcntl
import http.client
import json
import os
import re
import socket
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

# A checkout is no release: the release package carries its version on this line (tools/package.py).
VERSION = "0.0.0"
FUNCTION = "core.entry_system"
FUNCTION_VERSION = "1.0"

# Predor event codes: a card let through, a card the server does not know.
GRANTED, UNKNOWN = 400, 100
# The envelope takes at most 100 messages; the database is read in larger steps.
MAX_BATCH = 100
MAX_PEOPLE = 5000
MAX_TEXT = 100
MAX_DOOR_NAME = 60
MAX_CARDS = 20
DOOR = re.compile(r"^[1-9][0-9]{0,9}$")
DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")
CONTROL = re.compile(r"[\x00-\x1f\x7f]")

# The waits between two attempts of one run are taken with this function (the tests replace it).
sleep = time.sleep
# A token never goes over plain HTTP: School OS is reached over https only. The tests' fake host on the loopback turns
# this on in the code itself; no setting can.
ALLOW_HTTP = False


class ConfigError(Exception):
    """A setting is missing or wrong: nothing is read or sent."""


class SourceError(Exception):
    """The Predor database cannot be read now (e.g. the server is stopped and its WAL files are gone): try again."""


def env_int(name, default, minimum=0, maximum=None):
    raw = os.environ.get(name, "").strip()
    if raw == "":
        return default
    if not re.match(r"^\d+$", raw) or int(raw) < minimum or maximum is not None and int(raw) > maximum:
        raise ConfigError("%s must be a whole number from %d%s" % (name, minimum, "" if maximum is None else " to %d" % maximum))
    return int(raw)


def doors(name):
    """A list of door ids from a setting: separated by commas, | or spaces."""
    items = [d for d in re.split(r"[,|\s]+", os.environ.get(name, "").strip()) if d]
    for item in items:
        if not DOOR.match(item):
            raise ConfigError("%s: %r is not a door id (the Predor door's number, see --doors)" % (name, item))
    return items


def config(need_host=True):
    """The settings from the environment. need_host: the School OS address and the binding must be set (not for the
    commands that only read the source)."""
    points = {}
    for name, point in (("PREDOR_ENTRANCES", "entrance"), ("PREDOR_BOTH_WAYS", "both_ways"), ("PREDOR_ENTRY_ONLY", "entry_only"),
                        ("PREDOR_SKIP", "skip")):
        for door in doors(name):
            if door in points:
                raise ConfigError("door %s is in two of PREDOR_ENTRANCES, PREDOR_BOTH_WAYS, PREDOR_ENTRY_ONLY and PREDOR_SKIP" % door)
            points[door] = point
    db = os.environ.get("PREDOR_DB", "").strip()
    if not db:
        raise ConfigError("PREDOR_DB is not set (the Predor server's SQLite database)")
    state = os.environ.get("PREDOR_STATE_DIR") or os.environ.get("STATE_DIRECTORY", "").split(":")[0]
    cfg = {
        "db": db,
        "points": points,
        "state": state,
        "start": os.environ.get("PREDOR_START", "").strip(),
        "people_hours": env_int("PREDOR_PEOPLE_HOURS", 20, 1),
        "batch": env_int("PREDOR_BATCH", MAX_BATCH, 1, MAX_BATCH),
        "scan": env_int("PREDOR_SCAN", 2000, 1),
        "attempts": env_int("PREDOR_SEND_ATTEMPTS", 3, 1),
        "max_wait": env_int("PREDOR_MAX_WAIT", 120),
        "timeout": env_int("PREDOR_HTTP_TIMEOUT", 60, 1),
        "alert_minutes": env_int("PREDOR_ALERT_MINUTES", 30, 1),
    }
    if not need_host:
        return cfg
    url = os.environ.get("SOS_URL", "").strip().rstrip("/")
    parts = urllib.parse.urlsplit(url)
    if not parts.hostname or parts.scheme != "https" and not (ALLOW_HTTP and parts.scheme == "http"):
        raise ConfigError("SOS_URL must be an https:// address (the token is never sent unencrypted)")
    instance = os.environ.get("SOS_INSTANCE", "").strip()
    if not re.match(r"^[a-z][a-z0-9_]{0,39}$", instance):
        raise ConfigError("SOS_INSTANCE: the School OS binding's instance, 1-40 of a-z 0-9 _ (a letter first)")
    if not os.environ.get("SOS_TOKEN", ""):
        raise ConfigError("SOS_TOKEN is not set")
    if not any(p != "skip" for p in points.values()):
        raise ConfigError("no entrance: set PREDOR_ENTRANCES (or PREDOR_BOTH_WAYS, PREDOR_ENTRY_ONLY)")
    if not state:
        raise ConfigError("no state directory (StateDirectory= of the unit, or PREDOR_STATE_DIR)")
    cfg.update(url=url, instance=instance, token=os.environ["SOS_TOKEN"])
    return cfg


# --- the source ----------------------------------------------------------------------------------------------------

def connect(path):
    """A read-only connection. In WAL mode the reader needs the server's -shm file (readable is enough); while the
    server is stopped and the file is gone, the open fails: SourceError, the next run tries again."""
    if not os.path.isfile(path):
        raise SourceError("the database %s does not exist" % path)
    try:
        db = sqlite3.connect("file:%s?mode=ro" % urllib.parse.quote(path), uri=True, timeout=30)
        db.execute("SELECT 1 FROM Event_ LIMIT 1").fetchall()
        return db
    except sqlite3.Error as e:
        raise SourceError("the database cannot be read now (%s)" % e)


def newest(db):
    row = db.execute("SELECT MIN(id_), MAX(id_) FROM Event_").fetchone()
    return (row[0] or 0), (row[1] or 0)


def first_id_since(db, day):
    """The cursor that starts with the first event of a day: the id before it, or None (no event since)."""
    row = db.execute("SELECT MIN(id_) FROM Event_ WHERE acuTimestamp_ >= ?", (day,)).fetchone()
    return (row[0] - 1) if row and row[0] else None


def directions(db):
    """Reader id -> 1 (in) / -1 (out), the fallback when the reader name has no [In]/[Out]."""
    rows = db.execute("SELECT Reader2_, direction_ FROM DoorReaderRelation_ WHERE historicValidTo_ IS NULL").fetchall()
    return {r[0]: r[1] for r in rows}


def direction(reader_name, reader_id, fallback):
    name = reader_name or ""
    if name.endswith("[In]"):
        return "in"
    if name.endswith("[Out]"):
        return "out"
    return {1: "in", -1: "out"}.get(fallback.get(reader_id))


def stamp(value):
    """Predor's local time without a zone ("2026-03-02T07:15:57.109") as an ISO time with the host's offset. The host's
    time zone is the server's (TZ= in the settings if not)."""
    local = datetime.datetime.fromisoformat(str(value).replace(" ", "T")[:23]).astimezone()
    return local.isoformat(timespec="milliseconds")


def text(value, limit=MAX_TEXT):
    """A name or group as the contract takes it: no control characters, no surrounding spaces, at most `limit`."""
    return CONTROL.sub("", str(value or "")).strip()[:limit].strip()


class Unsendable(Exception):
    """An entrance event that cannot become a message (no direction, a granted use without a person): the cursor stops
    before it until the cause is fixed."""


class Reader:
    """The messages of the events after a cursor. Entrance doors (`points`) go as they are; of every other door that
    is not skipped, only a person's first granted card use of a day goes, as an inside mark (also when the earlier one
    of that day was before this run: the database decides)."""

    def __init__(self, db, points):
        self.db = db
        self.points = points
        self.entrances = sorted(d for d, p in points.items() if p != "skip")
        self.not_inside = sorted(points)
        self.fallback = directions(db)
        self.seen = set()

    def first_inside(self, user, ts):
        key = (user, ts[:10])
        if key in self.seen:
            return False
        self.seen.add(key)
        earlier = self.db.execute(
            "SELECT 1 FROM Event_ WHERE acuTimestamp_ >= ? AND acuTimestamp_ < ? AND userId_ = ? AND code_ = ? AND doorId_ > 0"
            " AND CAST(doorId_ AS TEXT) NOT IN (" + ",".join("?" * len(self.not_inside)) + ") LIMIT 1",
            [ts[:10], ts, user, GRANTED] + self.not_inside).fetchone()
        return earlier is None

    def message(self, row):
        """One event row as a message, or None (not sent)."""
        ident, ts, code, user, door, door_name, reader_name, reader = row
        door = str(door)
        point = self.points.get(door)
        if point == "skip":
            return None
        if point is not None:
            way = direction(reader_name, reader, self.fallback)
            if way is None:
                raise Unsendable("event %s of entrance door %s: its reader (%s) has no direction ([In]/[Out] in its name,"
                                 " or the door-reader direction)" % (ident, door, reader))
            data = {"type": "event"}
            if code == UNKNOWN:
                data.update(door=door)
            elif user:
                data.update(person=str(user), door=door)
            else:
                raise Unsendable("event %s of entrance door %s: a granted card use without a person" % (ident, door))
            name = text(door_name, MAX_DOOR_NAME)
            if name:
                data["door_name"] = name
            data.update(point=point, direction=way, result="unknown_card" if code == UNKNOWN else "granted")
        elif self.first_inside(user, str(ts)):
            data = {"type": "event", "person": str(user), "door": door, "point": "inside", "direction": "none", "result": "granted"}
        else:
            return None
        return {"id": str(ident), "occurred_at": stamp(ts), "data": data}

    def after(self, cursor, limit):
        """(messages with their row id, the last scanned id, rows scanned, the reason the scan stopped at an event that
        cannot be sent or None) after a cursor. The last scanned id stops before such an event, so the cursor never
        passes it."""
        marks = ",".join("?" * len(self.entrances)) or "NULL"
        others = ",".join("?" * len(self.not_inside)) or "NULL"
        rows = self.db.execute(
            "SELECT id_, acuTimestamp_, code_, userId_, doorId_, doorName_, readerName_, readerId_ FROM Event_ WHERE id_ > ? AND ("
            "(code_ IN (?, ?) AND CAST(doorId_ AS TEXT) IN (" + marks + "))"
            " OR (code_ = ? AND userId_ > 0 AND doorId_ > 0 AND CAST(doorId_ AS TEXT) NOT IN (" + others + ")))"
            " ORDER BY id_ LIMIT ?",
            [cursor, GRANTED, UNKNOWN] + self.entrances + [GRANTED] + self.not_inside + [limit]).fetchall()
        out = []
        for row in rows:
            try:
                msg = self.message(row)
            except Unsendable as e:
                return out, row[0] - 1, len(rows), str(e)
            if msg is not None:
                out.append((row[0], msg))
        return out, (rows[-1][0] if rows else cursor), len(rows), None

    def missing(self, after, upto, shown=5):
        """The ids missing from the source in (after, upto]: (how many, their first ranges as text). The server only adds
        events with growing ids (AUTOINCREMENT), so a missing one was deleted before it was read."""
        if upto <= after:
            return 0, ""
        count = self.db.execute("SELECT COUNT(*) FROM Event_ WHERE id_ > ? AND id_ <= ?", (after, upto)).fetchone()[0]
        gone = (upto - after) - count
        if gone <= 0:
            return 0, ""
        ranges, expected = [], after + 1
        for (ident,) in self.db.execute("SELECT id_ FROM Event_ WHERE id_ > ? AND id_ <= ? ORDER BY id_", (after, upto)):
            if ident > expected:
                ranges.append("%d" % expected if ident - 1 == expected else "%d-%d" % (expected, ident - 1))
            expected = ident + 1
        if expected <= upto:
            ranges.append("%d" % expected if expected == upto else "%d-%d" % (expected, upto))
        return gone, ", ".join(ranges[:shown]) + (" and %d more range(s)" % (len(ranges) - shown) if len(ranges) > shown else "")


def people(db):
    """The active card holders with a card: [{id, family_name, given_name, group, cards}], and how many were left
    out (no name)."""
    rows = db.execute(
        "SELECT u.id_, u.lastName_, u.firstName_, c.number_,"
        " (SELECT d.name_ FROM DepartmentUserRelation_ r JOIN Department_ d ON d.id_ = r.Department1_ AND d.historicValidTo_ IS NULL"
        "   WHERE r.User2_ = u.id_ AND r.historicValidTo_ IS NULL LIMIT 1)"
        " FROM User_ u"
        " JOIN CardUserRelation_ cu ON cu.User2_ = u.id_ AND cu.historicValidTo_ IS NULL"
        " JOIN Card_ c ON c.id_ = cu.Card1_ AND c.historicValidTo_ IS NULL"
        " WHERE u.historicValidTo_ IS NULL AND u.isActive_ = 1 ORDER BY u.id_, c.number_"
    ).fetchall()
    result = {}
    for uid, last, first, card, group in rows:
        person = result.get(uid)
        if person is None:
            person = result[uid] = {"id": str(uid), "family_name": text(last), "given_name": text(first), "group": text(group), "cards": []}
        card = str(card or "").strip()
        if re.match(r"^\d{1,20}$", card) and card not in person["cards"] and len(person["cards"]) < MAX_CARDS:
            person["cards"].append(card)
    out, nameless = [], 0
    for person in result.values():
        if not person["family_name"] and not person["given_name"]:
            nameless += 1
            continue
        for key in ("group", "cards"):
            if not person[key]:
                del person[key]
        out.append(person)
    return out, nameless


def now():
    return datetime.datetime.now().astimezone().replace(microsecond=0)


def people_message(holders, at):
    return {"id": "people-" + at.strftime("%Y%m%dT%H%M%S%z"), "occurred_at": at.isoformat(timespec="seconds"),
            "data": {"type": "people", "snapshot": "full", "people": holders}}


# --- the state ------------------------------------------------------------------------------------------------------

class State:
    """The adapter's own durable state in the state directory: state.json (the cursor, the last person directory, the
    last time it caught up with the source), hold.json (a Retry-After kept for the next runs), failed.jsonl (the ids the
    host refused for good), status.json (the last run). Every write is atomic (a temporary file, fsync, rename)."""

    def __init__(self, directory):
        self.dir = directory
        os.makedirs(directory, mode=0o700, exist_ok=True)
        self.lock = None

    def path(self, name):
        return os.path.join(self.dir, name)

    def acquire(self):
        """The one run at a time: False if another one (the timer, a manual command) holds the lock."""
        self.lock = open(self.path("lock"), "a")
        try:
            fcntl.flock(self.lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            self.lock.close()
            self.lock = None
            return False

    def release(self):
        if self.lock is not None:
            self.lock.close()
            self.lock = None

    def read(self, name, default=None):
        try:
            with open(self.path(name), encoding="utf-8") as handle:
                return json.load(handle)
        except FileNotFoundError:
            return default
        except (OSError, ValueError):
            if name == "state.json":
                raise ConfigError("%s is unreadable: fix or remove it (then set the cursor with --set-cursor)" % self.path(name))
            return default

    def write(self, name, data):
        tmp = self.path(name + ".tmp")
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=1, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, self.path(name))
        fd = os.open(self.dir, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def state(self):
        return self.read("state.json", {}) or {}

    def save(self, **changes):
        data = self.state()
        data.update(changes)
        self.write("state.json", data)

    def hold(self):
        hold = self.read("hold.json")
        try:
            return float(hold["until"]), str(hold.get("reason", ""))[:200]
        except (TypeError, KeyError, ValueError):
            return None

    def hold_until(self, until, reason=""):
        if until is None:
            if os.path.exists(self.path("hold.json")):
                os.unlink(self.path("hold.json"))
            return
        self.write("hold.json", {"until": int(until), "reason": reason[:200]})

    def refused(self, msg_id, outcome, reason):
        with open(self.path("failed.jsonl"), "a", encoding="utf-8") as handle:
            handle.write(json.dumps({"id": msg_id, "outcome": outcome, "reason": reason[:200], "at": now().isoformat()}) + "\n")
            handle.flush()
            os.fsync(handle.fileno())

    def failed(self):
        try:
            with open(self.path("failed.jsonl"), encoding="utf-8") as handle:
                return [line for line in handle if line.strip()]
        except FileNotFoundError:
            return []


# --- sending ----------------------------------------------------------------------------------------------------------

class Transient(Exception):
    """The host did not take it now: keep the cursor, try again later (retry_after: seconds the host asked for)."""

    def __init__(self, reason, retry_after=None):
        Exception.__init__(self, reason)
        self.retry_after = retry_after


class Refused(Exception):
    """The host refuses every message the same way (credential, binding, size, envelope): keep the cursor, alert."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect is never followed: it would take the token to another address. It is answered as its own status
    (3xx), which the sending refuses."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def post_json(url, headers, payload, timeout):
    """POST a JSON body; (status, parsed body or None, Retry-After header). A network error is Transient."""
    req = urllib.request.Request(url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"), method="POST",
                                 headers=dict({"Content-Type": "application/json", "User-Agent": "predor-push/" + VERSION}, **headers))
    try:
        with _opener.open(req, timeout=timeout) as response:
            return response.status, _json(response.read()), response.headers.get("Retry-After")
    except urllib.error.HTTPError as e:
        return e.code, _json(e.read()), e.headers.get("Retry-After") if e.headers else None
    except (urllib.error.URLError, http.client.HTTPException, socket.timeout, ConnectionError, OSError) as e:
        reason = getattr(e, "reason", None) or e.__class__.__name__
        raise Transient("no answer from the host (%s): the same ids go again" % reason)


def _json(raw):
    try:
        return json.loads(raw.decode("utf-8") or "null")
    except ValueError:
        return None


def _seconds(value):
    try:
        return max(1, int(str(value).strip()))
    except (TypeError, ValueError):
        return None


def send(cfg, messages):
    """One request: [(outcome, reason, retry_after)] in the messages' order. Raises Transient or Refused."""
    url = "%s/api/integration/v1/%s/%s" % (cfg["url"], FUNCTION, cfg["instance"])
    status, body, retry = post_json(url, {"X-Integration-Token": cfg["token"]},
                                    {"version": FUNCTION_VERSION, "messages": messages}, cfg["timeout"])
    error = body.get("error") if isinstance(body, dict) and isinstance(body.get("error"), str) else ""
    if status == 200:
        results = body.get("results") if isinstance(body, dict) else None
        if not isinstance(results, list) or len(results) != len(messages):
            raise Transient("the host's answer is not the contract's")
        out = []
        for msg, result in zip(messages, results):
            result = result if isinstance(result, dict) else {}
            if result.get("id") != msg["id"]:
                # an acknowledgement of another message says nothing of this one: the cursor stays
                raise Refused("the host answered for another message id than %s (not the contract's answer)" % msg["id"])
            outcome = result.get("outcome")
            if outcome not in ("accepted", "duplicate", "transient", "permanent", "uncertain"):
                raise Transient("the host's answer has no known outcome")
            out.append((outcome, str(result.get("reason") or "")[:200], _seconds(result.get("retry_after"))))
        return out
    if status in (429, 503) or status >= 500:
        raise Transient("the host: HTTP %d %s" % (status, error[:200]), _seconds(retry))
    raise Refused("the host: HTTP %d %s" % (status, error[:200]))


class Run:
    """One run's account, written to status.json."""

    def __init__(self):
        self.alerts = []
        self.sent = {"accepted": 0, "duplicate": 0, "refused": 0}
        self.people = None
        self.caught_up = False
        self.notes = []

    def alert(self, text):
        self.alerts.append(text)
        print("ALERT: %s" % text, file=sys.stderr)


def deliver(cfg, state, run, pending, cursor_at):
    """Send messages [(row id or None, message)] in requests of at most PREDOR_BATCH, in order. After each answer the
    acknowledged and the refused ones are done, and `cursor_at(row id)` moves the cursor past them; at the first
    transient one the rest waits: a bounded number of attempts with a doubling wait (the host's Retry-After honoured; a
    longer one ends the run and is kept for the next ones). Returns True if all went."""
    wait = 10
    attempt = 1
    while pending:
        chunk = pending[:cfg["batch"]]
        try:
            results = send(cfg, [m for _, m in chunk])
            retry = None
            done = 0
            for (row, msg), (outcome, reason, after) in zip(chunk, results):
                if outcome == "transient":
                    retry = Transient("the host: transient for %s (%s)" % (msg["id"], reason), after)
                    break
                if outcome in ("accepted", "duplicate"):
                    run.sent[outcome] += 1
                else:
                    # never sent again unchanged: kept for the operator, and the cursor goes on
                    state.refused(msg["id"], outcome, reason)
                    run.sent["refused"] += 1
                    run.alert("%s: %s by the host (%s), recorded in failed.jsonl" % (msg["id"], outcome, reason))
                done += 1
            if done:
                cursor_at(chunk[done - 1][0])
                del pending[:done]
                state.hold_until(None)
                attempt, wait = 1, 10
            if retry is not None:
                raise retry
        except Transient as e:
            if attempt >= cfg["attempts"] or (e.retry_after or wait) > cfg["max_wait"]:
                if e.retry_after:
                    state.hold_until(now().timestamp() + e.retry_after, str(e))
                run.notes.append(str(e))
                print("not sent now: %s" % e)
                return False
            sleep(e.retry_after or wait)
            wait = min(wait * 2, max(cfg["max_wait"], 1))
            attempt += 1
    return True


def run_once(cfg):
    run = Run()
    state = State(cfg["state"])
    if not state.acquire():
        print("another run holds the lock: nothing to do")
        return 0
    data = state.state()
    started = now()
    try:
        hold = state.hold()
        if hold is not None and started.timestamp() < hold[0]:
            run.notes.append("held until %s" % datetime.datetime.fromtimestamp(hold[0]).astimezone().isoformat(timespec="seconds"))
            print("the host asked to wait until %s (%s): nothing sent" % (run.notes[-1][11:], hold[1]))
            return finish(cfg, state, run, None, started)
        db = connect(cfg["db"])
        try:
            first, last = newest(db)
            cursor = data.get("cursor")
            if cursor is None:
                cursor = start(db, cfg["start"])
                state.save(cursor=cursor)
                print("starting after event %d" % cursor)
            if last < cursor:
                run.alert("the source's newest event (%d) is before the cursor (%d): the database was restored or replaced. "
                          "Nothing is sent; README.md, \"The source's ids go back\"" % (last, cursor))
                return finish(cfg, state, run, last, started)
            if first > cursor + 1:
                run.alert("events %d-%d are no longer in the source (deleted before they were sent)" % (cursor + 1, first - 1))
            reader = Reader(db, cfg["points"])
            position = {"cursor": cursor}

            def cursor_at(row):
                if row is not None and row > position["cursor"]:
                    position["cursor"] = row
                    state.save(cursor=row)

            complete, held = True, False
            while True:
                scanned_from = position["cursor"]
                batch, scanned_to, scanned, stopped = reader.after(scanned_from, cfg["scan"])
                # before any acknowledgement moves the cursor into the range: a partial delivery must not pass a gap
                # unreported (a delivery stopped before the gap reports it again on the next run)
                gone, ranges = reader.missing(max(scanned_from, first - 1), scanned_to)  # the head: alerted above
                if gone:
                    run.alert("%d event id(s) after the cursor are not in the source (deleted before they were sent): %s"
                              % (gone, ranges))
                if not deliver(cfg, state, run, batch, cursor_at):
                    complete = False
                    break
                cursor_at(scanned_to)
                if stopped is not None:
                    run.alert("%s. Nothing after it is sent until that is fixed in Predor (or the door is set otherwise,"
                              " or the cursor is set past it: README.md, \"Passes that cannot be sent\")" % stopped)
                    complete, held = False, True
                    break
                if scanned < cfg["scan"]:
                    break
            if complete:
                run.caught_up = True
                state.save(fresh=started.isoformat())
            if complete or held:
                # a held pass does not stop the person directory: School OS answers
                due = data.get("people_at")
                if due is None or started.timestamp() - datetime.datetime.fromisoformat(due).timestamp() >= cfg["people_hours"] * 3600:
                    send_people(cfg, state, run, db, started)
            return finish(cfg, state, run, last, started)
        finally:
            db.close()
    except Refused as e:
        run.alert("%s; the cursor stays" % e)
        return finish(cfg, state, run, None, started)
    except SourceError as e:
        run.notes.append(str(e))
        print("the source: %s" % e)
        return finish(cfg, state, run, None, started)
    finally:
        state.release()


def send_people(cfg, state, run, db, at):
    holders, nameless = people(db)
    if nameless:
        run.alert("%d card holder(s) without a name left out of the person directory" % nameless)
    if len(holders) > MAX_PEOPLE:
        run.alert("%d card holders: more than the %d one directory takes; not sent" % (len(holders), MAX_PEOPLE))
        return
    sent = deliver(cfg, state, run, [(None, people_message(holders, at))], lambda row: None)
    if sent:
        state.save(people_at=at.isoformat())
        run.people = len(holders)


def start(db, setting):
    """The first cursor from PREDOR_START: a day (its first event goes first) or an event id (the events after it)."""
    if DAY.match(setting):
        cursor = first_id_since(db, setting)
        if cursor is None:
            return newest(db)[1]
        return cursor
    if re.match(r"^\d+$", setting):
        return int(setting)
    raise ConfigError("no cursor yet: set PREDOR_START to a day (YYYY-MM-DD) or an event id, or use --set-cursor")


def finish(cfg, state, run, last, started):
    data = state.state()
    fresh = data.get("fresh")
    if not run.caught_up:
        since = datetime.datetime.fromisoformat(fresh) if fresh else None
        if since is None:
            state.save(fresh=started.isoformat())
        elif (started - since).total_seconds() > cfg["alert_minutes"] * 60:
            run.alert("nothing sent to School OS since %s (more than PREDOR_ALERT_MINUTES=%d): %s"
                      % (since.isoformat(), cfg["alert_minutes"], "; ".join(run.notes) or "see the log above"))
    cursor = state.state().get("cursor")
    status = {"version": VERSION, "at": started.isoformat(), "cursor": cursor, "source_newest": last,
              "behind": (last - cursor) if last is not None and cursor is not None else None,
              "caught_up": run.caught_up, "fresh": state.state().get("fresh"), "sent": run.sent, "people": run.people,
              "people_at": state.state().get("people_at"), "hold_until": (state.hold() or (None,))[0],
              "failed": len(state.failed()), "notes": run.notes, "alerts": run.alerts}
    try:
        state.write("status.json", status)
    except OSError as e:
        run.alert("the status cannot be written (%s)" % e.__class__.__name__)
    if run.sent["accepted"] or run.sent["duplicate"] or run.sent["refused"] or run.people is not None:
        print("sent: %d accepted, %d duplicate, %d refused; people: %s; cursor: %s"
              % (run.sent["accepted"], run.sent["duplicate"], run.sent["refused"],
                 "-" if run.people is None else run.people, cursor))
    return 1 if run.alerts else 0


# --- the operator's commands ----------------------------------------------------------------------------------------

def show_status(cfg):
    state = State(cfg["state"])
    status = state.read("status.json")
    print(json.dumps(status, ensure_ascii=False, indent=1) if status else "no run yet")
    data = state.state()
    print("cursor: %s, person directory: %s, caught up: %s" % (data.get("cursor"), data.get("people_at"), data.get("fresh")))
    failed = state.failed()
    for line in failed[-20:]:
        print("failed %s" % line.rstrip())
    return 1 if failed else 0


def check(cfg):
    """The settings and the source: the database opens read-only and has events; the process cannot write it (it runs
    under its own user); every configured door exists."""
    problems = []
    db = connect(cfg["db"])
    try:
        mode = db.execute("PRAGMA journal_mode").fetchone()[0]
        first, last = newest(db)
        row = db.execute("SELECT acuTimestamp_ FROM Event_ WHERE id_ = ?", (last,)).fetchone()
        known = {str(r[0]) for r in db.execute("SELECT DISTINCT doorId_ FROM Event_ WHERE doorId_ > 0")}
    finally:
        db.close()
    print("source: %s, journal %s, events %d-%d, newest %s" % (cfg["db"], mode, first, last, row[0] if row else "-"))
    if os.access(cfg["db"], os.W_OK):
        problems.append("this process could write the database: run the adapter under its own user (the unit does)")
    for door in sorted(cfg["points"], key=int):
        if door not in known:
            problems.append("door %s (%s) has no event in the source" % (door, cfg["points"][door]))
    for text_ in problems:
        print("PROBLEM: %s" % text_)
    return 1 if problems else 0


def list_doors(cfg, since):
    db = connect(cfg["db"])
    try:
        rows = db.execute(
            "SELECT doorId_, doorName_, COUNT(*), MAX(acuTimestamp_) FROM Event_ WHERE acuTimestamp_ >= ? AND doorId_ > 0 AND code_ IN (?, ?)"
            " GROUP BY doorId_, doorName_ ORDER BY doorId_, MAX(acuTimestamp_)", (since, GRANTED, UNKNOWN)).fetchall()
    finally:
        db.close()
    print("door  class       events  last                     name")
    for door, name, count, last in rows:
        print("%-5s %-11s %7d  %-24s %s" % (door, cfg["points"].get(str(door), "inside"), count, last, name))
    return 0


def dry_run(cfg, args):
    db = connect(cfg["db"])
    try:
        if args.people:
            holders, nameless = people(db)
            json.dump({"version": FUNCTION_VERSION, "messages": [people_message(holders, now())]}, sys.stdout, ensure_ascii=False)
            print()
            return 0
        if args.after is not None:
            after = args.after
        else:
            after = first_id_since(db, args.since)
            if after is None:
                raise ConfigError("no events since %s" % args.since)
        batch = Reader(db, cfg["points"]).after(after, args.limit)[0]
        json.dump({"version": FUNCTION_VERSION, "messages": [m for _, m in batch]}, sys.stdout, ensure_ascii=False)
        print()
        return 0
    finally:
        db.close()


def set_cursor(cfg, value):
    state = State(cfg["state"])
    if not state.acquire():
        raise ConfigError("a run holds the lock: try again in a minute")
    db = connect(cfg["db"])
    try:
        cursor = start(db, value)
    finally:
        db.close()
    old = state.state().get("cursor")
    state.save(cursor=cursor)
    state.release()
    print("cursor: %s -> %d (the next run sends the events after it; the ones School OS has already are duplicates)" % (old, cursor))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="Push the Predor access control passes and card holders to School OS.")
    parser.add_argument("--version", action="version", version="predor-push " + VERSION)
    parser.add_argument("--status", action="store_true", help="the last run, the cursor, the refused ids")
    parser.add_argument("--check", action="store_true", help="check the settings and the source (read-only)")
    parser.add_argument("--doors", action="store_true", help="the source's doors and how the settings classify them")
    parser.add_argument("--dry-run", action="store_true", help="print the messages that would be sent, send nothing")
    parser.add_argument("--after", type=int, help="dry run: the events after this Predor event id")
    parser.add_argument("--since", default=None, help="dry run, --doors: from this day (YYYY-MM-DD)")
    parser.add_argument("--limit", type=int, help="dry run: rows read at most (default %d)" % MAX_BATCH)
    parser.add_argument("--people", action="store_true", help="dry run: the person directory instead")
    parser.add_argument("--set-cursor", metavar="ID|YYYY-MM-DD", help="move the cursor (the next run sends the events after it)")
    args = parser.parse_args(argv)
    try:
        if args.since is not None and not DAY.match(args.since):
            raise ConfigError("--since: a day, YYYY-MM-DD")
        # the dry run's options mean nothing to another command: refused, not ignored
        for name, value in (("--after", args.after), ("--limit", args.limit), ("--people", args.people or None)):
            if value is not None and not args.dry_run:
                raise ConfigError("%s: only with --dry-run" % name)
        if args.since is not None and not (args.dry_run or args.doors):
            raise ConfigError("--since: only with --dry-run or --doors")
        args.limit = MAX_BATCH if args.limit is None else args.limit
        if args.check or args.doors or args.dry_run:
            cfg = config(need_host=False)
            if args.check:
                return check(cfg)
            if args.doors:
                return list_doors(cfg, args.since or (now() - datetime.timedelta(days=30)).strftime("%Y-%m-%d"))
            args.since = args.since or now().strftime("%Y-%m-%d")
            return dry_run(cfg, args)
        cfg = config()
        if args.status:
            return show_status(cfg)
        if args.set_cursor is not None:
            return set_cursor(cfg, args.set_cursor.strip())
        return run_once(cfg)
    except ConfigError as e:
        print("predor-push: %s" % e, file=sys.stderr)
        return 2
    except SourceError as e:
        print("predor-push: the source: %s" % e, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
