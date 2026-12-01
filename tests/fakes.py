"""The adapter's test doubles: a synthetic Predor database (SQLite in WAL mode, the tables and columns the adapter
reads, sample people only) and a fake School OS host (a real HTTP server on the loopback), so the adapter runs its own
code paths (sqlite3 read-only, urllib) against them."""

import json
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn

SCHEMA = """
CREATE TABLE Event_ (id_ INTEGER PRIMARY KEY AUTOINCREMENT, acuTimestamp_ TEXT, code_ INTEGER, cardNumber_ TEXT, userId_ INTEGER,
    doorId_ INTEGER, doorName_ TEXT, readerId_ INTEGER, readerName_ TEXT);
CREATE TABLE User_ (id_ INTEGER PRIMARY KEY AUTOINCREMENT, lastName_ TEXT, firstName_ TEXT, birthDay_ TEXT, isActive_ INTEGER,
    historicValidTo_ TEXT);
CREATE TABLE Card_ (id_ INTEGER PRIMARY KEY AUTOINCREMENT, number_ TEXT, historicValidTo_ TEXT);
CREATE TABLE CardUserRelation_ (id_ INTEGER PRIMARY KEY AUTOINCREMENT, Card1_ INTEGER, User2_ INTEGER, historicValidTo_ TEXT);
CREATE TABLE Department_ (id_ INTEGER PRIMARY KEY AUTOINCREMENT, name_ TEXT, historicValidTo_ TEXT);
CREATE TABLE DepartmentUserRelation_ (id_ INTEGER PRIMARY KEY AUTOINCREMENT, Department1_ INTEGER, User2_ INTEGER, historicValidTo_ TEXT);
CREATE TABLE DoorReaderRelation_ (id_ INTEGER PRIMARY KEY AUTOINCREMENT, Door1_ INTEGER, Reader2_ INTEGER, direction_ INTEGER,
    historicValidTo_ TEXT);
"""

# The synthetic site: door id -> (name, reader in, reader out). Readers 1-8 have [In]/[Out] in their names; the car
# gate's readers only the door-reader direction.
DOORS = {
    3: ("Kapu 1", 31, 32),
    4: ("Kapu 2", 41, 42),
    5: ("Autobejaro", 51, 52),
    6: ("Tornaterem", 61, None),
    7: ("Berloi ajto", 71, 72),
    8: ("Tanari", 81, None),
    9: ("Konyvtar", 91, None),
}


class PredorDb:
    """A Predor Enterprise Server database the way the adapter sees it. The writer keeps its connection open, as the
    server does (the -wal and -shm files stay)."""

    def __init__(self, path):
        self.path = path
        self.db = sqlite3.connect(path, isolation_level=None)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=OFF")  # a test database: no fsync per insert
        self.db.executescript(SCHEMA)
        for door, (_, reader_in, reader_out) in DOORS.items():
            self.db.execute("INSERT INTO DoorReaderRelation_ (Door1_, Reader2_, direction_) VALUES (?, ?, 1)", (door, reader_in))
            if reader_out:
                self.db.execute("INSERT INTO DoorReaderRelation_ (Door1_, Reader2_, direction_) VALUES (?, ?, -1)", (door, reader_out))
        # a relation of an old reader layout: not the current one
        self.db.execute("INSERT INTO DoorReaderRelation_ (Door1_, Reader2_, direction_, historicValidTo_) VALUES (5, 52, 1, '2025-01-01')")

    def person(self, last, first, cards=(), group=None, birthday="2010-05-06", active=1, gone=False):
        cur = self.db.execute("INSERT INTO User_ (lastName_, firstName_, birthDay_, isActive_, historicValidTo_) VALUES (?, ?, ?, ?, ?)",
                              (last, first, birthday, active, "2025-06-01" if gone else None))
        uid = cur.lastrowid
        for card in cards:
            old = card.startswith("old:")
            cid = self.db.execute("INSERT INTO Card_ (number_, historicValidTo_) VALUES (?, ?)",
                                  (card[4:] if old else card, "2025-06-01" if old else None)).lastrowid
            self.db.execute("INSERT INTO CardUserRelation_ (Card1_, User2_) VALUES (?, ?)", (cid, uid))
        if group:
            row = self.db.execute("SELECT id_ FROM Department_ WHERE name_ = ?", (group,)).fetchone()
            dep = row[0] if row else self.db.execute("INSERT INTO Department_ (name_) VALUES (?)", (group,)).lastrowid
            self.db.execute("INSERT INTO DepartmentUserRelation_ (Department1_, User2_) VALUES (?, ?)", (dep, uid))
        return uid

    def event(self, at, door, user=0, way="in", code=400, card="", name=None, reader_name=True, ident=None):
        """One pass: `at` local time ("2026-11-30T07:15:02.120"), `way` in/out (the reader), `reader_name` False: the
        reader's name has no [In]/[Out]."""
        door_name, reader_in, reader_out = DOORS[door]
        reader = reader_in if way == "in" else reader_out
        suffix = "[In]" if way == "in" else "[Out]"
        reader_text = "%s-%s" % (door_name, suffix) if reader_name else "%s olvaso %s" % (door_name, reader)
        cur = self.db.execute(
            "INSERT INTO Event_ (id_, acuTimestamp_, code_, cardNumber_, userId_, doorId_, doorName_, readerId_, readerName_) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (ident, at, code, card, user, door, name if name is not None else door_name, reader, reader_text))
        return cur.lastrowid

    def other(self, at, code=1800):
        """A system event without a door (e.g. a controller message): never sent."""
        return self.db.execute("INSERT INTO Event_ (acuTimestamp_, code_, userId_, doorId_, doorName_, readerId_, readerName_) VALUES (?, ?, 0, 0, '', 0, '')",
                               (at, code)).lastrowid

    def close(self):
        self.db.close()


def sample(path):
    """The sample site with its people and a day of passes."""
    p = PredorDb(path)
    anna = p.person("  Minta", "Anna ", ["1000001", "1000002"], group="9.A")
    bela = p.person("Minta", "Béla", ["1000003", "old:1000009"], group="Tanárok")
    p.person("Példa", "Cecília", ["1000004"])
    p.person("Régi", "Dénes", ["1000006"], active=0)
    p.person("Nincs", "Kártya", [])
    first = p.event("2026-11-30T07:15:02.120", 3, anna, card="1000001")
    p.event("2026-11-30T07:16:40.004", 4, bela, card="1000003")
    p.event("2026-11-30T07:20:00.000", 3, 0, code=100, card="9999999")
    p.event("2026-11-30T08:00:11.500", 9, anna, card="1000001")
    p.event("2026-11-30T09:00:00.000", 9, anna, card="1000001")
    p.other("2026-11-30T09:30:00.000")
    p.event("2026-11-30T10:05:00.000", 7, bela, card="1000003")
    p.event("2026-11-30T12:10:00.000", 5, bela, way="out", card="1000003", reader_name=False)
    p.event("2026-11-30T13:00:00.000", 6, anna, card="1000001")
    p.event("2026-11-30T14:30:30.330", 3, anna, way="out", card="1000001")
    return p, first


class _Server(ThreadingMixIn, HTTPServer):
    daemon_threads = True


class FakeHost:
    """School OS: the core.entry_system HTTPS endpoint (the integration envelope; a message id seen before is a
    duplicate; any other path is 404). `script`: answers to give, in order, before the normal one:
    ("http", status, body, retry_after) | ("outcomes", [outcome per message...]) = these outcomes, in order, for the
    messages of the request (the rest as normal; a transient one is not taken) | ("drop",) = take the messages, then
    close without an answer | ("ack", id) = take them, and acknowledge another id | ("redirect", url) = 307 to url."""

    def __init__(self, token="minta-sos-token", instance="predor"):
        self.token = token
        self.instance = instance
        self.script = []
        self.seen = []            # every message id taken, in order
        self.stored = {}          # id -> message
        self.requests = []        # (path, headers, body)
        fake = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def _json(self, status, body, retry_after=None):
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                if retry_after is not None:
                    self.send_header("Retry-After", str(retry_after))
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                fake.requests.append((self.path, dict(self.headers), raw))
                body = json.loads(raw.decode())
                if self.path != "/api/integration/v1/core.entry_system/" + fake.instance:
                    return self._json(404, {"error": "Nincs ilyen integrációs végpont."})
                if self.headers.get("X-Integration-Token") != fake.token:
                    return self._json(403, {"error": "Érvénytelen azonosító."})
                step = fake.script.pop(0) if fake.script else None
                if step and step[0] == "http":
                    return self._json(step[1], step[2], step[3])
                if step and step[0] == "redirect":
                    self.send_response(307)
                    self.send_header("Location", step[1] + self.path)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                given = list(step[1]) if step and step[0] == "outcomes" else []
                results = []
                for msg in body["messages"]:
                    outcome = given.pop(0) if given else None
                    if outcome is not None:
                        result = {"id": msg["id"], "outcome": outcome, "reason": "minta ok"}
                        if outcome == "transient":
                            result["retry_after"] = 1
                        results.append(result)
                        continue
                    outcome = "duplicate" if msg["id"] in fake.stored else "accepted"
                    fake.stored[msg["id"]] = msg
                    fake.seen.append(msg["id"])
                    results.append({"id": step[1] if step and step[0] == "ack" else msg["id"], "outcome": outcome})
                if step and step[0] == "drop":
                    self.close_connection = True
                    self.connection.shutdown(2)
                    return
                return self._json(200, {"version": "1.0", "results": results})

        self.server = _Server(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        self.url = "http://127.0.0.1:%d" % self.server.server_address[1]

    def stop(self):
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
            self.server = None
