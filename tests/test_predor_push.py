"""The Predor adapter's own tests: stdlib unittest, a synthetic Predor database and a fake School OS (tests/fakes.py), no
network beyond the loopback, no real server or credential. Run: ./ci.sh (or python3 -m unittest discover -s tests).

PREDOR_UPDATE_FIXTURES=1 rewrites tests/fixtures/host-fixture.json: what the adapter sends for the synthetic site.
School OS keeps a pinned copy of that file for its host test."""

import contextlib
import datetime
import importlib.util
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
from fakes import FakeHost, PredorDb, sample  # noqa: E402

os.environ["TZ"] = "Europe/Budapest"
time.tzset()

_spec = importlib.util.spec_from_file_location("predor_push", os.path.join(ROOT, "predor-push.py"))
pp = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pp)

FIXTURE = os.path.join(HERE, "fixtures", "host-fixture.json")
TOKEN = "minta-sos-token"
AT = datetime.datetime(2026, 11, 30, 15, 0, 0).astimezone()


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="predor-push-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.state = os.path.join(self.dir, "state")
        self.host = FakeHost(TOKEN)
        self.addCleanup(self.host.stop)
        self.predor, self.first = sample(os.path.join(self.dir, "predor.db3"))
        self.addCleanup(self.predor.close)
        self.env = {"PREDOR_DB": self.predor.path, "PREDOR_STATE_DIR": self.state, "SOS_URL": self.host.url, "SOS_INSTANCE": "predor",
                    "SOS_TOKEN": TOKEN, "PREDOR_ENTRANCES": "3,4", "PREDOR_BOTH_WAYS": "5", "PREDOR_ENTRY_ONLY": "6", "PREDOR_SKIP": "7",
                    "PREDOR_START": "2026-11-30"}
        self.clock = AT
        for patch in (mock.patch.object(pp, "ALLOW_HTTP", True), mock.patch.object(pp, "sleep", self.waited.append),
                      mock.patch.object(pp, "now", lambda: self.clock)):
            patch.start()
            self.addCleanup(patch.stop)

    waited = []

    def run_cli(self, *args, **env):
        """(exit code, stdout, stderr) of one command with the settings (env: changes, None removes)."""
        self.waited.clear()
        environ = dict(self.env)
        for key, value in env.items():
            if value is None:
                environ.pop(key, None)
            else:
                environ[key] = value
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, environ, clear=True), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = pp.main(list(args))
        return code, out.getvalue(), err.getvalue()

    def run_process(self, *args):
        """(exit code, stdout, stderr) of one command in a process of its own, as the unit runs it: SQLite shares a
        database's -shm mapping between the connections of one process, so only another process sees the files the
        way the adapter's user does. The loopback host is plain HTTP: allowed there as in run_cli."""
        boot = ("import importlib.util, sys; spec = importlib.util.spec_from_file_location('predor_push', sys.argv[1]);"
                " m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m); m.ALLOW_HTTP = True;"
                " sys.exit(m.main(sys.argv[2:]))")
        done = subprocess.run([sys.executable, "-c", boot, os.path.join(ROOT, "predor-push.py")] + list(args),
                              env=dict(self.env, TZ=os.environ["TZ"], PATH=os.environ.get("PATH", "")), capture_output=True,
                              text=True, timeout=60)
        return done.returncode, done.stdout, done.stderr

    def saved(self, name="state.json"):
        with open(os.path.join(self.state, name), encoding="utf-8") as handle:
            return json.load(handle)

    def sent(self):
        """Every message of every request to the host, in order: [(id, type)]."""
        return [(m["id"], m["data"]["type"]) for _, _, raw in self.host.requests for m in json.loads(raw)["messages"]]

    def later(self, minutes):
        self.clock = self.clock + datetime.timedelta(minutes=minutes)


class MessagesTest(Base):
    def test_a_run_sends_the_passes_and_the_person_directory(self):
        code, out, err = self.run_cli()
        self.assertEqual((0, ""), (code, err), out)
        envelopes = [json.loads(raw) for _, _, raw in self.host.requests]
        self.assertEqual({"1.0"}, {e["version"] for e in envelopes})
        events = [m for e in envelopes for m in e["messages"] if m["data"]["type"] == "event"]
        self.assertEqual([
            ("1", "2026-11-30T07:15:02.120+01:00", {"type": "event", "person": "1", "door": "3", "door_name": "Kapu 1", "point": "entrance", "direction": "in", "result": "granted"}),
            ("2", "2026-11-30T07:16:40.004+01:00", {"type": "event", "person": "2", "door": "4", "door_name": "Kapu 2", "point": "entrance", "direction": "in", "result": "granted"}),
            ("3", "2026-11-30T07:20:00.000+01:00", {"type": "event", "door": "3", "door_name": "Kapu 1", "point": "entrance", "direction": "in", "result": "unknown_card"}),
            ("4", "2026-11-30T08:00:11.500+01:00", {"type": "event", "person": "1", "door": "9", "point": "inside", "direction": "none", "result": "granted"}),
            ("8", "2026-11-30T12:10:00.000+01:00", {"type": "event", "person": "2", "door": "5", "door_name": "Autobejaro", "point": "both_ways", "direction": "out", "result": "granted"}),
            ("9", "2026-11-30T13:00:00.000+01:00", {"type": "event", "person": "1", "door": "6", "door_name": "Tornaterem", "point": "entry_only", "direction": "in", "result": "granted"}),
            ("10", "2026-11-30T14:30:30.330+01:00", {"type": "event", "person": "1", "door": "3", "door_name": "Kapu 1", "point": "entrance", "direction": "out", "result": "granted"}),
        ], [(m["id"], m["occurred_at"], m["data"]) for m in events],
            "the second inside use of the day (5), the system event (6) and the skipped door (7) are not sent; the car gate's"
            " direction comes from its current door-reader relation; no card number goes")
        people = [m for e in envelopes for m in e["messages"] if m["data"]["type"] == "people"]
        self.assertEqual(1, len(people))
        self.assertEqual({"type": "people", "snapshot": "full", "people": [
            {"id": "1", "family_name": "Minta", "given_name": "Anna", "group": "9.A", "cards": ["1000001", "1000002"]},
            {"id": "2", "family_name": "Minta", "given_name": "Béla", "group": "Tanárok", "cards": ["1000003"]},
            {"id": "3", "family_name": "Példa", "given_name": "Cecília", "cards": ["1000004"]},
        ]}, people[0]["data"], "active card holders, names trimmed, current cards only, no birth date")
        self.assertNotIn("birth", json.dumps(envelopes))
        self.assertEqual(10, self.saved()["cursor"], "the last scanned event, the ones not sent included")
        status = self.saved("status.json")
        self.assertEqual((10, 10, 0, True, 3), (status["cursor"], status["source_newest"], status["behind"], status["caught_up"], status["people"]))
        self.assertNotIn(TOKEN, json.dumps(status))

    def test_the_next_run_sends_only_what_is_new(self):
        self.run_cli()
        self.host.requests.clear()
        self.later(2)
        self.assertEqual(0, self.run_cli()[0])
        self.assertEqual([], self.host.requests, "nothing new, and the person directory is not due")
        self.predor.event("2026-11-30T15:01:00.000", 9, 2, card="1000003")
        self.predor.event("2026-11-30T15:02:00.000", 9, 1, card="1000001")
        self.predor.event("2026-11-30T15:03:00.000", 4, 2, way="out", card="1000003")
        self.later(2)
        self.run_cli()
        self.assertEqual([("11", "event"), ("13", "event")], self.sent(),
                         "the inside use of a person seen inside earlier that day (in an earlier run) is not sent again")
        self.later(20 * 60)
        self.host.requests.clear()
        self.run_cli()
        self.assertEqual([("people-20261201T110400+0100", "people")], self.sent(), "the person directory, every PREDOR_PEOPLE_HOURS")

    def test_more_than_one_request_and_one_scan(self):
        self.run_cli()
        self.host.requests.clear()
        for i in range(250):
            self.predor.event("2026-11-30T16:%02d:%02d.000" % (i // 60, i % 60), 3, 1, way="in" if i % 2 else "out", card="1000001")
        self.later(2)
        code, out, err = self.run_cli(PREDOR_SCAN="70")
        self.assertEqual(0, code, err)
        self.assertEqual([str(i) for i in range(11, 261)], [m for m, _ in self.sent()], "every event, in order")
        self.assertLessEqual(max(len(json.loads(raw)["messages"]) for _, _, raw in self.host.requests), 100)
        self.assertEqual(260, self.saved()["cursor"])

    def test_the_first_cursor(self):
        code, _, err = self.run_cli(PREDOR_START=None)
        self.assertEqual(2, code)
        self.assertIn("PREDOR_START", err, "no cursor and no start: nothing is guessed")
        self.assertEqual(0, self.run_cli(PREDOR_START="7")[0])
        self.assertEqual(["8", "9", "10"], [m for m, t in self.sent() if t == "event"], "an id: the events after it")
        shutil.rmtree(self.state)
        self.host.requests.clear()
        self.assertEqual(0, self.run_cli(PREDOR_START="2026-12-01")[0])
        self.assertEqual(10, self.saved()["cursor"], "a day with no event yet: from the newest one")
        self.assertEqual([], [m for m, t in self.sent() if t == "event"])

    def test_a_pass_without_a_direction_holds_the_cursor_until_it_is_fixed(self):
        self.predor.db.execute("DELETE FROM DoorReaderRelation_ WHERE Reader2_ = 52")
        code, _, err = self.run_cli()
        self.assertEqual(1, code)
        self.assertIn("event 8 of entrance door 5: its reader (52) has no direction", err)
        self.assertEqual(["1", "2", "3", "4"], [m for m, t in self.sent() if t == "event"], "nothing after it goes")
        self.assertEqual(7, self.saved()["cursor"], "the cursor stops before it: no acknowledgement, no passing")
        self.assertIn(("people-20261130T150000+0100", "people"), self.sent(), "the person directory still goes")
        self.later(2)
        self.host.requests.clear()
        code, _, err = self.run_cli()
        self.assertEqual((1, []), (code, self.sent()), "every run alerts again and sends nothing past it")
        self.assertIn("event 8 of entrance door 5", err)

        self.predor.db.execute("INSERT INTO DoorReaderRelation_ (Door1_, Reader2_, direction_) VALUES (5, 52, -1)")
        self.later(2)
        code, _, err = self.run_cli()
        self.assertEqual((0, ""), (code, err))
        self.assertEqual(["8", "9", "10"], [m for m, t in self.sent() if t == "event"], "fixed in Predor: it goes by itself")
        self.assertEqual(10, self.saved()["cursor"])

    def test_a_granted_pass_without_a_person_holds_the_cursor_until_set_past_it(self):
        self.assertEqual(0, self.run_cli()[0])
        held = self.predor.event("2026-11-30T15:00:00.000", 3, 0, card="1000005")
        self.predor.event("2026-11-30T15:01:00.000", 4, 2, card="1000003")
        self.later(2)
        self.host.requests.clear()
        code, _, err = self.run_cli()
        self.assertEqual((1, []), (code, self.sent()))
        self.assertIn("event %d of entrance door 3: a granted card use without a person" % held, err)
        self.assertEqual(10, self.saved()["cursor"])
        self.assertEqual(0, self.run_cli("--set-cursor", str(held))[0], "the operator gives it up explicitly")
        self.later(2)
        code, _, err = self.run_cli()
        self.assertEqual((0, ""), (code, err))
        self.assertEqual([(str(held + 1), "event")], self.sent())


class DeliveryTest(Base):
    def test_a_transient_message_keeps_the_cursor_before_it(self):
        self.host.script = [("outcomes", ["accepted", "transient"])]
        code, out, err = self.run_cli(PREDOR_SEND_ATTEMPTS="1")
        self.assertEqual(0, code, err)
        self.assertEqual(1, self.saved()["cursor"], "the cursor moves past the acknowledged one only")
        self.assertIn("not sent now", out)
        self.later(2)
        self.host.requests.clear()
        self.run_cli()
        self.assertEqual("2", self.sent()[0][0], "the next run starts with the one the host did not take")
        self.assertEqual(10, self.saved()["cursor"])

    def test_retry_after_is_honoured_within_a_run_and_kept_beyond(self):
        self.host.script = [("http", 503, {"error": "Karbantartás."}, 30)]
        self.assertEqual(0, self.run_cli()[0])
        self.assertEqual([30], self.waited, "a short Retry-After: waited, then sent")
        self.assertEqual(10, self.saved()["cursor"])

        self.predor.event("2026-11-30T15:01:00.000", 3, 1, card="1000001")
        self.host.script = [("http", 503, {"error": "Visszaállítás folyamatban."}, 300)]
        self.later(2)
        self.run_cli()
        self.assertEqual(10, self.saved()["cursor"], "a long one: the run ends, the cursor stays")
        self.assertIn("until", self.saved("hold.json"))
        self.host.requests.clear()
        self.later(2)
        self.run_cli()
        self.assertEqual([], self.host.requests, "the next runs wait for it")
        self.later(4)
        self.run_cli()
        self.assertEqual([("11", "event")], self.sent())
        self.assertFalse(os.path.exists(os.path.join(self.state, "hold.json")))

    def test_a_lost_acknowledgement_is_a_resend(self):
        self.host.script = [("drop",)]
        self.assertEqual(0, self.run_cli(PREDOR_SEND_ATTEMPTS="1")[0])
        self.assertEqual(0, self.saved()["cursor"], "no acknowledgement: the cursor stays")
        taken = list(self.host.seen)
        self.later(2)
        self.run_cli()
        self.assertEqual(10, self.saved()["cursor"])
        self.assertEqual(taken, self.host.seen[:len(taken)], "the same ids went again")
        status = self.saved("status.json")
        self.assertEqual(len(taken), status["sent"]["duplicate"], "the host had them: duplicates, no second side effect")

    def test_a_refused_message_is_recorded_and_the_rest_goes_on(self):
        self.host.script = [("outcomes", [None, "permanent"])]
        code, _, err = self.run_cli()
        self.assertEqual(1, code)
        self.assertIn("ALERT: 2: permanent", err)
        self.assertEqual(10, self.saved()["cursor"], "never sent again unchanged: the cursor goes on")
        code, out, _ = self.run_cli("--status")
        self.assertEqual(1, code)
        self.assertIn('"id": "2"', out)

    def test_answers_that_keep_the_cursor(self):
        for name, step in (("a wrong token", ("http", 403, {"error": "Érvénytelen azonosító."}, None)),
                           ("an unknown binding", ("http", 404, {"error": "Nincs ilyen integrációs végpont."}, None)),
                           ("an acknowledgement of another id", ("ack", "99")),
                           ("a redirect", ("redirect", "http://192.0.2.10"))):
            with self.subTest(name):
                shutil.rmtree(self.state, True)
                self.host.requests.clear()
                self.host.script = [step]
                code, _, err = self.run_cli()
                self.assertEqual(1, code)
                self.assertIn("ALERT:", err)
                self.assertEqual(0, self.saved()["cursor"], "nothing acknowledged: the cursor stays")
                self.assertEqual(1, len(self.host.requests), "no retry, and a redirect is not followed")

    def test_the_cursor_set_back_resends_as_duplicates(self):
        self.run_cli()
        taken = len(self.host.seen)
        code, out, _ = self.run_cli("--set-cursor", "2026-11-30")
        self.assertEqual(0, code)
        self.assertIn("-> 0", out)
        self.later(2)
        self.run_cli()
        status = self.saved("status.json")
        self.assertEqual((0, taken - 1), (status["sent"]["accepted"], status["sent"]["duplicate"]),
                         "after a restore of School OS: the same events again, the host's duplicates")


class SourceTest(Base):
    def test_the_source_going_back_or_losing_events(self):
        self.run_cli()
        self.predor.db.execute("DELETE FROM Event_ WHERE id_ > 3")
        self.predor.db.execute("UPDATE sqlite_sequence SET seq = 3 WHERE name = 'Event_'")
        self.later(2)
        code, _, err = self.run_cli()
        self.assertEqual(1, code)
        self.assertIn("before the cursor (10)", err, "an older database: nothing is sent, an alert")
        self.assertEqual(10, self.saved()["cursor"])

        self.predor.event("2026-11-30T15:00:00.000", 3, 1, ident=20)
        self.predor.db.execute("DELETE FROM Event_ WHERE id_ <= 3")
        self.host.requests.clear()
        code, _, err = self.run_cli()
        self.assertEqual(1, code)
        self.assertIn("events 11-19 are no longer in the source", err)
        self.assertNotIn("event id(s) after the cursor", err, "the head's gap is alerted once")
        self.assertEqual([("20", "event")], self.sent())

    def test_an_event_deleted_after_the_cursor_is_alerted(self):
        self.predor.db.execute("DELETE FROM Event_ WHERE id_ IN (2, 5, 6)")
        code, _, err = self.run_cli(PREDOR_START="1")
        self.assertEqual(1, code)
        self.assertIn("3 event id(s) after the cursor are not in the source (deleted before they were sent): 2, 5-6", err)
        self.assertEqual(["3", "4", "8", "9", "10"], [m for m, t in self.sent() if t == "event"], "the rest goes on")
        self.assertEqual(10, self.saved()["cursor"])
        self.later(2)
        self.predor.event("2026-11-30T15:00:00.000", 3, 1, card="1000001")
        self.assertEqual((0, ""), self.run_cli()[:3:2], "alerted once: the cursor is past it")

    def test_a_gap_is_alerted_also_when_the_delivery_stops_after_it(self):
        self.predor.db.execute("DELETE FROM Event_ WHERE id_ = 2")
        self.host.script = [("outcomes", ["accepted", "transient"])]
        code, out, err = self.run_cli(PREDOR_START="1", PREDOR_SEND_ATTEMPTS="1")
        self.assertEqual(1, code, out)
        self.assertEqual(3, self.saved()["cursor"], "the host took 3, then answered transient: the cursor is past 2")
        self.assertIn("1 event id(s) after the cursor are not in the source (deleted before they were sent): 2", err,
                      "the gap is reported before the cursor passes it")
        self.later(2)
        self.host.requests.clear()
        code, _, err = self.run_cli()
        self.assertEqual((0, ""), (code, err), "the next run goes on from 3: nothing more to report")
        self.assertEqual(10, self.saved()["cursor"])

    def test_an_unreadable_source_is_tried_again_and_alerted_when_stale(self):
        self.run_cli()
        missing = os.path.join(self.dir, "nincs.db3")
        self.later(10)
        code, out, err = self.run_cli(PREDOR_DB=missing)
        self.assertEqual((0, ""), (code, err))
        self.assertIn("does not exist", out)
        self.later(25)
        code, _, err = self.run_cli(PREDOR_DB=missing)
        self.assertEqual(1, code)
        self.assertIn("nothing sent to School OS since 2026-11-30T15:00:00+01:00", err)
        status = self.saved("status.json")
        self.assertFalse(status["caught_up"])

    def test_read_only_access(self):
        """The adapter runs under its own user that may only read the database: the files read-only, the directory too
        (no new -shm can be made). While the server holds the database open, it reads; it never writes."""
        before = {name: os.stat(os.path.join(self.dir, name)).st_mtime_ns for name in os.listdir(self.dir) if name.startswith("predor")}
        self.assertIn("predor.db3-shm", before)
        for name in before:
            os.chmod(os.path.join(self.dir, name), 0o444)
        os.chmod(self.dir, 0o555)
        self.addCleanup(os.chmod, self.dir, 0o755)
        self.env["PREDOR_STATE_DIR"] = tempfile.mkdtemp(prefix="predor-state-")
        self.addCleanup(shutil.rmtree, self.env["PREDOR_STATE_DIR"], True)
        code, out, err = self.run_process()
        self.assertEqual((0, ""), (code, err), out)
        self.state = self.env["PREDOR_STATE_DIR"]
        self.assertEqual(10, self.saved()["cursor"])
        self.assertEqual(before, {name: os.stat(os.path.join(self.dir, name)).st_mtime_ns for name in before})
        code, out, _ = self.run_process("--check")
        self.assertEqual(0, code, out)
        self.assertIn("journal wal, events 1-10", out)

    def test_the_server_stopped_its_wal_files_gone(self):
        self.predor.close()
        self.assertFalse(os.path.exists(self.predor.path + "-shm"), "a clean close removes them")
        os.chmod(self.predor.path, 0o444)
        os.chmod(self.dir, 0o555)
        self.addCleanup(os.chmod, self.dir, 0o755)
        self.env["PREDOR_STATE_DIR"] = tempfile.mkdtemp(prefix="predor-state-")
        self.addCleanup(shutil.rmtree, self.env["PREDOR_STATE_DIR"], True)
        code, out, err = self.run_cli()
        self.assertEqual((0, ""), (code, err))
        self.assertIn("cannot be read now", out, "not a failure: the next run tries again")


class OperatorTest(Base):
    def test_the_settings(self):
        for name, env, says in (
                ("http", {"SOS_URL": "http://sos.example.org"}, "https://"),
                ("no instance", {"SOS_INSTANCE": None}, "SOS_INSTANCE"),
                ("a bad instance", {"SOS_INSTANCE": "Predor-1"}, "SOS_INSTANCE"),
                ("no token", {"SOS_TOKEN": None}, "SOS_TOKEN"),
                ("a door twice", {"PREDOR_SKIP": "7,3"}, "door 3 is in two"),
                ("not a door id", {"PREDOR_ENTRANCES": "Kapu 1"}, "not a door id"),
                ("no entrance", {"PREDOR_ENTRANCES": None, "PREDOR_BOTH_WAYS": None, "PREDOR_ENTRY_ONLY": None}, "no entrance"),
                ("a batch over the envelope", {"PREDOR_BATCH": "101"}, "PREDOR_BATCH"),
                ("no database", {"PREDOR_DB": None}, "PREDOR_DB")):
            with self.subTest(name):
                with mock.patch.object(pp, "ALLOW_HTTP", False):
                    env = dict(env)
                    if name != "http":
                        env.setdefault("SOS_URL", "https://sos.example.org")
                    code, out, err = self.run_cli(**env)
                self.assertEqual(2, code, out)
                self.assertIn(says, err)
                self.assertNotIn(TOKEN, out + err)
        self.assertEqual([], self.host.requests)

    def test_the_doors_and_the_dry_run(self):
        code, out, _ = self.run_cli("--doors", "--since", "2026-11-01", SOS_URL=None, SOS_TOKEN=None)
        self.assertEqual(0, code)
        self.assertRegex(out, r"\n3\s+entrance\s+3 .*Kapu 1\n")
        self.assertRegex(out, r"\n9\s+inside\s+2 .*Konyvtar\n")
        self.predor.db.execute("UPDATE Event_ SET doorName_ = 'Kapu 1 (uj)' WHERE id_ = 10")
        code, out, _ = self.run_cli("--doors", "--since", "2026-11-01", SOS_URL=None, SOS_TOKEN=None)
        self.assertRegex(out, r"\n3\s+entrance\s+1 .*Kapu 1 \(uj\)\n", "a renamed door: the same id")
        code, out, _ = self.run_cli("--dry-run", "--after", "8", SOS_TOKEN=None)
        self.assertEqual(0, code)
        self.assertEqual(["9", "10"], [m["id"] for m in json.loads(out)["messages"]])
        code, out, _ = self.run_cli("--dry-run", "--people", SOS_TOKEN=None)
        self.assertEqual(3, len(json.loads(out)["messages"][0]["data"]["people"]))
        self.assertEqual([], self.host.requests, "the reading commands send nothing")
        self.assertFalse(os.path.exists(self.state))

    def test_the_dry_runs_options_alone(self):
        for args, says in ((("--after", "8"), "--after: only with --dry-run"),
                           (("--limit", "5"), "--limit: only with --dry-run"),
                           (("--people",), "--people: only with --dry-run"),
                           (("--status", "--after", "8"), "--after: only with --dry-run"),
                           (("--since", "2026-11-01"), "--since: only with --dry-run or --doors")):
            with self.subTest(args):
                code, out, err = self.run_cli(*args)
                self.assertEqual((2, ""), (code, out))
                self.assertIn(says, err)
        self.assertEqual([], self.host.requests, "a refused command sends nothing")
        self.assertFalse(os.path.exists(self.state))

    def test_a_nameless_card_holder(self):
        self.predor.person(" ", "", ["1000007"])
        code, _, err = self.run_cli()
        self.assertEqual(1, code)
        self.assertIn("1 card holder(s) without a name", err)
        people = [m for _, _, raw in self.host.requests for m in json.loads(raw)["messages"] if m["data"]["type"] == "people"]
        self.assertEqual(3, len(people[0]["data"]["people"]))

    def test_one_run_at_a_time(self):
        state = pp.State(self.state)
        self.assertTrue(state.acquire())
        self.addCleanup(state.release)
        code, out, _ = self.run_cli()
        self.assertEqual(0, code)
        self.assertIn("another run holds the lock", out)
        self.assertEqual([], self.host.requests)


class FixtureTest(Base):
    def test_the_host_fixture(self):
        """What the adapter sends for the synthetic site: the envelopes of one run, then one more event of a rename. School
        OS pins a copy for its host test."""
        self.run_cli()
        self.predor.event("2026-11-30T15:01:00.000", 3, 2, card="1000003", name="Kapu 1 (uj)")
        self.later(2)
        self.run_cli()
        envelopes = [json.loads(raw) for _, _, raw in self.host.requests]
        fixture = {"adapter": "predor-push", "version": pp.VERSION, "function": "core.entry_system", "function_version": "1.0",
                   "time_zone": "Europe/Budapest", "envelopes": envelopes}
        if os.environ.get("PREDOR_UPDATE_FIXTURES") == "1":
            os.makedirs(os.path.dirname(FIXTURE), exist_ok=True)
            with open(FIXTURE, "w", encoding="utf-8") as handle:
                json.dump(fixture, handle, ensure_ascii=False, indent=1)
                handle.write("\n")
        with open(FIXTURE, encoding="utf-8") as handle:
            self.assertEqual(fixture, json.load(handle), "the adapter sends something else: PREDOR_UPDATE_FIXTURES=1 ./ci.sh, and pin it in School OS")


if __name__ == "__main__":
    unittest.main()
