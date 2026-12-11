"""Catalog admission and version activation tests."""
from service.domain import inventory
from service.errors import ServiceError
from tests.test_domain_workflow import Workbench


class InventoryTests(Workbench):
    def test_import_replay_keeps_quarantine_and_digest(self):
        staged = self.run_step(0)
        self.assertEqual(self.run_step(0), staged)
        self.assertEqual(staged["accepted"], len(self.inventory["rows"]) - 1)
        self.assertEqual(staged["quarantined"][0]["line"], len(self.inventory["rows"]))

    def test_all_bad_records_produce_no_import(self):
        with self.assertRaises(ServiceError) as failed:
            self.run_step(0, rows=[self.inventory["rows"][-1]])
        self.assertEqual(failed.exception.code, "empty_feed")
        with self.app.storage.connection() as db:
            self.assertEqual(inventory.rows(db, self.inventory["feed"]), [])

    def test_duplicate_ids_conflict_before_publication(self):
        candidate = self.inventory["rows"][0]
        with self.assertRaises(ServiceError) as failed:
            self.run_step(0, rows=[candidate, candidate])
        self.assertEqual(failed.exception.code, "duplicate_id")

    def test_compare_and_swap_and_restore_keep_two_publications(self):
        self.start()
        self.run_step(0, feed="evening")
        with self.assertRaises(ServiceError) as failed:
            self.run_step(1, feed="evening")
        self.assertEqual(failed.exception.code, "publication_moved")
        self.run_step(1, feed="evening", expected_version=1)
        self.run_step(1, expected_version=2)
        with self.app.storage.connection() as db:
            names = inventory.history(db, {"limit": 2})["releases"]
        self.assertEqual([entry["feed"] for entry in names], [self.inventory["feed"], "evening"])

    def test_false_is_not_a_measured_count(self):
        with self.assertRaises(ValueError):
            inventory.number(False, "count", 0, 10)
        with self.assertRaises(ValueError):
            inventory.interval({"start_at": 4, "end_at": 4})
