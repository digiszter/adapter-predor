"""The messages the adapter sends (tests/fixtures/host-fixture.json, which tests/test_predor_push.py keeps equal to what
the adapter really sends) are valid by the published schema of the function version they name. tests/schemas/ holds the
schema byte for byte as the integration contract publishes it (README.md, "Development"). It needs the jsonschema
package (requirements-ci.txt; CI's current-Python job installs it)."""

import copy
import hashlib
import json
import os
import unittest

try:
    import jsonschema
except ImportError:  # the Python 3.8 job and a plain checkout
    jsonschema = None

HERE = os.path.dirname(os.path.abspath(__file__))
# The SHA-256 of the published files: integration-contract 1.1.5, entry-events/schema-1.0.json.
PUBLISHED = {"core.entry_system-1.0.json": "945cc43af69fea7d2f6132440f2cd5822d40a920b2e4497ec9325e23d75544e6"}


def fixture():
    with open(os.path.join(HERE, "fixtures", "host-fixture.json"), encoding="utf-8") as handle:
        return json.load(handle)


def schema(function, version):
    name = "%s-%s.json" % (function, version)
    with open(os.path.join(HERE, "schemas", name), "rb") as handle:
        data = handle.read()
    if hashlib.sha256(data).hexdigest() != PUBLISHED.get(name):
        raise AssertionError("tests/schemas/%s is not the published schema" % name)
    return json.loads(data.decode("utf-8"))


@unittest.skipIf(jsonschema is None, "the jsonschema package is not installed (requirements-ci.txt)")
class ContractTest(unittest.TestCase):
    def errors(self, function, version, data):
        document = schema(function, version)
        cls = jsonschema.validators.validator_for(document)
        cls.check_schema(document)
        return [error.message for error in cls(document).iter_errors(data)]

    def test_every_message_of_the_fixture_is_valid(self):
        sent = fixture()
        kinds = set()
        for envelope in sent["envelopes"]:
            for message in envelope["messages"]:
                with self.subTest(id=message["id"]):
                    self.assertEqual([], self.errors(sent["function"], envelope["version"], message["data"]))
                kinds.add(message["data"].get("type"))
        self.assertEqual({"event", "people"}, kinds)

    def test_a_broken_message_is_refused(self):
        sent = fixture()
        messages = [(envelope["version"], m["data"]) for envelope in sent["envelopes"] for m in envelope["messages"]]
        event = [m for m in messages if m[1].get("point") == "entrance" and "person" in m[1]][0]
        people = [m for m in messages if m[1].get("type") == "people"][0]
        for (version, good), change in (
                (event, lambda d: d.pop("door")), (event, lambda d: d.update(direction="none")),
                (event, lambda d: d.pop("person")), (event, lambda d: d.update(result="unknown_card")),
                (people, lambda d: d.update(snapshot="all")),
                (people, lambda d: d["people"][0].update(cards=["A1"]))):
            bad = copy.deepcopy(good)
            change(bad)
            self.assertNotEqual([], self.errors(sent["function"], version, bad), bad)


if __name__ == "__main__":
    unittest.main()
