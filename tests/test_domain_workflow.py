"""Exercise frame revision, incident closure, stale recommendation and signed release together."""
from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from service.application import Application
from service.domain.workflow import ACTIONS, REPLAY_ACTIONS, configure
from service.errors import ServiceError

RULE = 'furnace_overload_kw_seconds'


class Workbench(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "measurements.sqlite3"
        self.app = Application(self.path, configure, ACTIONS, REPLAY_ACTIONS)
        self.steps = json.loads((Path(__file__).resolve().parents[1] / "fixtures/demo.json").read_text())
        self.inventory = deepcopy(self.steps[0]["data"])
        self.initial = deepcopy(self.steps[2]["data"])
        self.dirty = deepcopy(self.steps[4]["data"])
        self.stream = self.initial["stream"]
        self.at = self.initial["observed_at"]

    def run_step(self, index, **changes):
        step = self.steps[index]
        return self.app.dispatch(step["action"], step["data"] | changes)[0]

    def start(self):
        self.run_step(0)
        self.run_step(1)
        return self.run_step(2)


class WorkflowTests(Workbench):
    def test_actual_measurements_open_detected_invariant_violation(self):
        self.start()
        dirty = self.run_step(4)
        self.assertIn(RULE, dirty["counts_by_rule"])
        self.assertGreater(dirty["opened"], 0)
        self.assertGreater(dirty["residuals_by_rule"][RULE], 0)
        self.assertTrue(all("cause" not in row for row in dirty["violations"]))

    def test_diagnosis_blocks_new_requests_and_stales_original(self):
        self.start()
        self.run_step(3)
        self.run_step(4)
        self.assertEqual(self.run_step(7)["status"], "invariant_hold")
        with self.assertRaises(ServiceError) as violation:
            self.run_step(6)
        self.assertEqual(violation.exception.code, "measurements_moved")

    def test_closure_and_receipt_survive_restart(self):
        self.start()
        self.run_step(4)
        closed = self.run_step(8)
        self.run_step(10)
        signed = self.run_step(11)
        restarted = Application(self.path, configure, ACTIONS, REPLAY_ACTIONS)
        receipt = restarted.dispatch("inspect-release", {"receipt": signed["receipt"]})[0]
        history = restarted.dispatch("incident-history", {"stream": self.stream, "rule": RULE})[0]
        self.assertGreater(closed["closed"], 0)
        self.assertEqual(receipt["revision"], 3)
        self.assertEqual([line["event"] for line in history["events"]], ["close", "open"])

    def test_publication_change_stales_releases_until_new_measurements(self):
        self.start()
        self.run_step(3)
        self.run_step(0, feed="second-source")
        self.run_step(1, feed="second-source", expected_version=1)
        with self.assertRaises(ServiceError) as before:
            self.run_step(6)
        self.assertEqual(before.exception.code, "inventory_moved")
        with self.assertRaises(ServiceError) as after:
            self.run_step(4)
        self.assertEqual(after.exception.code, "inventory_moved")

    def test_invalid_observation_and_decision_do_not_mutate_audit(self):
        self.start()
        prior = self.app.recent_actions()
        with self.assertRaises(ServiceError):
            self.run_step(4, measurements=[{}])
        self.assertEqual(self.app.recent_actions(), prior)
