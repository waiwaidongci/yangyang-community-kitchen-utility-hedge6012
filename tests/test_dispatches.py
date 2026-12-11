"""Test immutable proposals and release guard under later facts and replays."""
from service.domain import dispatches
from service.errors import ServiceError
from tests.test_domain_workflow import Workbench


class DispatchTests(Workbench):
    def test_recommendation_requires_measured_evidence(self):
        self.run_step(0)
        self.run_step(1)
        with self.assertRaises(ServiceError) as failed:
            self.run_step(3)
        self.assertEqual(failed.exception.code, "measurement_missing")

    def test_inspection_distinguishes_frozen_output_from_live_validity(self):
        self.start()
        issued = self.run_step(3)
        self.run_step(4)
        with self.app.storage.connection() as db:
            checked = dispatches.inspect(db, {"request_id": issued["request_id"]})
        self.assertEqual(checked["status"], "ready")
        self.assertEqual(checked["validity"], "measurements_moved")

    def test_release_cannot_precede_measured_frame(self):
        self.start()
        self.run_step(3)
        with self.assertRaises(ServiceError) as failed:
            self.run_step(6, released_at=self.at - 1)
        self.assertEqual(failed.exception.status, 422)

    def test_receipt_is_immutable_and_replayable(self):
        self.start()
        self.run_step(3)
        receipt = self.run_step(6)
        self.assertEqual(self.run_step(6), receipt)
        with self.assertRaises(ServiceError) as failed:
            self.run_step(6, operator="changed")
        self.assertEqual(failed.exception.code, "receipt_conflict")
        history = self.app.dispatch("list-releases", {"stream": self.stream})[0]
        self.assertEqual(history["receipts"], [receipt])

    def test_unknown_candidate_cannot_be_released(self):
        self.start()
        self.run_step(3)
        with self.assertRaises(ServiceError) as failed:
            self.run_step(6, option_id="missing")
        self.assertEqual(failed.exception.code, "option_unknown")
