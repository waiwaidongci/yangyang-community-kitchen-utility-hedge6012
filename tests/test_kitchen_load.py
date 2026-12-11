"""Verify same-furnace load, category-change cleanup and preparation diversity."""
from service.domain import kitchen_load
from tests.test_domain_workflow import Workbench


class KitchenTests(Workbench):
    def setUp(self):
        super().setUp()
        self.catalog = {row["id"]: kitchen_load.asset(row) for row in self.inventory["rows"][:-1]}
        self.rows = [kitchen_load.measurement(row) for row in self.initial["measurements"]]
        data = self.steps[3]["data"]
        self.query = kitchen_load.query({key: data[key] for key in kitchen_load.REQUIRED})

    def test_power_curve_sums_concurrent_readings_and_clears_on_end(self):
        a = {"start_at": 3, "end_at": 8, "kw": 5}
        b = {"start_at": 6, "end_at": 9, "kw": 4}
        curve = list(kitchen_load.load_curve([a, b], 4, 10))
        self.assertEqual(curve, [(4, 6, 5), (6, 8, 9), (8, 9, 4), (9, 10, 0)])

    def test_load_invariant_reports_kw_seconds(self):
        before, after = self.rows
        updated = after | {"start_at": before["end_at"] - 35}
        finding = kitchen_load.analyze(self.catalog, [before, updated])[0]
        self.assertEqual((finding["rule"], finding["residual"]), ("furnace_overload_kw_seconds", 70))

    def test_changeover_buffer_independently_changes_earliest_slot(self):
        previous = {"start_at": self.at + 100, "end_at": self.at + 500, "category": "bread", "kw": 3}
        batch = {"category": "stew", "kw": 4, "seconds": 60}
        inquiry = self.query | {"begin": self.at + 501}
        fitted = kitchen_load.fit(self.catalog["stove-main"], [previous], batch, inquiry, self.at)
        self.assertEqual(fitted[0], self.at + 620)

    def test_recommends_covered_categories_in_separate_zones(self):
        choice = kitchen_load.rank(self.catalog, self.rows, self.query, self.at)[0]
        self.assertEqual(choice["category_count"], 2)
        self.assertEqual(choice["separate_zones"], 2)
        self.assertEqual(choice["finish_at"], self.at + 1700)

    def test_cannot_trade_away_required_category_coverage(self):
        reduced = self.query | {"batches": {"only": self.query["batches"]["stew-run"]}}
        self.assertFalse(kitchen_load.rank(self.catalog, self.rows, reduced, self.at))

    def test_all_batches_must_complete_by_the_finish_deadline(self):
        limited = self.query | {"finish": self.at + 1650}
        self.assertFalse(kitchen_load.rank(self.catalog, self.rows, limited, self.at))
