"""Verify invariant residual reporting, incident transitions and archived diagnosis."""
from service.domain import diagnostics
from service.errors import ServiceError
from tests.test_domain_workflow import RULE, Workbench


class DiagnosticTests(Workbench):
    def test_repeated_open_frame_does_not_duplicate_event(self):
        self.start()
        original = self.run_step(4)
        self.assertEqual(self.run_step(4), original)
        with self.app.storage.connection() as db:
            events = diagnostics.events(db, {"stream": self.stream, "rule": RULE})["events"]
        self.assertEqual([row["event"] for row in events], ["open"])

    def test_unchanged_violation_stays_open_without_new_event(self):
        self.start()
        self.run_step(4)
        carried = self.run_step(4, revision=3, observed_at=self.at + 30)
        self.assertIn(RULE, carried["counts_by_rule"])
        self.assertEqual((carried["opened"], carried["closed"], carried["updated"]), (0, 0, 0))

    def test_closure_does_not_erase_old_values(self):
        self.start()
        before = self.run_step(4)
        self.run_step(8)
        with self.app.storage.connection() as db:
            snapshot = diagnostics.get(db, self.stream, 2)
            effect = diagnostics.drift(db, {"stream": self.stream, "before": 2, "after": 3})
        self.assertEqual(snapshot, before)
        self.assertEqual(effect["residual_delta"][RULE], -before["residuals_by_rule"][RULE])

    def test_missing_report_cannot_appear_as_clean(self):
        self.start()
        with self.app.storage.connection() as db, self.assertRaises(ServiceError) as failed:
            diagnostics.get(db, self.stream, 11)
        self.assertEqual(failed.exception.code, "diagnosis_unknown")

    def test_open_stream_rollup_excludes_closed_incidents(self):
        self.start()
        self.run_step(4)
        first = self.app.dispatch("list-inventory-incidents", {})[0]
        self.run_step(8)
        second = self.app.dispatch("list-inventory-incidents", {})[0]
        self.assertGreater(first["total_open_incidents"], 0)
        self.assertEqual(second["total_open_incidents"], 0)
