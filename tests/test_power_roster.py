"""Compensation roster: outside-window seconds, swap rings, stamps and corrections."""
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time
import unittest

from service.application import Application
from service.domain import compensation
from service.domain.workflow import ACTIONS, READ_ACTIONS, REPLAY_ACTIONS, configure
from service.errors import ServiceError


W0, W1 = 1796845600, 1796855400


def furnace(name, category="stew"):
    return {"id": name, "zone": "east", "categories": [category], "peak_kw": 10,
            "from_at": W0, "until_at": W1, "readiness": 7, "wash_seconds": 60}


class RosterWorkbench(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "roster.sqlite3"
        self.app = Application(self.path, configure, ACTIONS, REPLAY_ACTIONS, READ_ACTIONS)
        self.stream = "comp-round"
        self.start_inventory([furnace("stove-main"), furnace("oven-west", "bread")])

    def call(self, action, data):
        return self.app.dispatch(action, data)[0]

    def start_inventory(self, rows):
        self.call("stage-kitchen-utility-capacity", {"feed": "comp-sheet", "rows": rows})
        self.call("publish-kitchen-prep-capacity",
                  {"feed": "comp-sheet", "expected_version": 0, "reason": "补电名册目录"})

    def measure(self, revision, measurements, at):
        return self.call("measure-kitchen-furnace-load",
                         {"stream": self.stream, "inventory_version": 1, "revision": revision,
                          "observed_at": at, "measurements": measurements})

    def stall(self, name, shift, accepts, furnace_name="stove-main", measurement=1, savings=None):
        return {"stall": name, "furnace": furnace_name, "measurement": measurement,
                "own_shift": shift, "accepts": accepts, "savings": savings or {}}


class OutsideSecondTests(RosterWorkbench):
    def test_split_minute_is_sixty_and_half_minute_is_thirty(self):
        rows = [{"bench": "stove-main", "start_at": W0 - 60, "end_at": W0, "kw": 6}]
        self.assertEqual(compensation.outside_seconds(rows, "stove-main", W0, W1)[0], 60)
        split = [{"bench": "stove-main", "start_at": W0 - 60, "end_at": W0 - 30, "kw": 6},
                 {"bench": "stove-main", "start_at": W0 - 30, "end_at": W0, "kw": 6}]
        self.assertEqual(compensation.outside_seconds(split, "stove-main", W0, W1)[0], 60)
        half = [{"bench": "stove-main", "start_at": W0 - 30, "end_at": W0, "kw": 6}]
        self.assertEqual(compensation.outside_seconds(half, "stove-main", W0, W1)[0], 30)

    def test_concurrent_pots_and_zero_power_do_not_add_seconds(self):
        rows = [{"bench": "stove-main", "start_at": W0 - 60, "end_at": W0, "kw": 6},
                {"bench": "stove-main", "start_at": W0 - 60, "end_at": W0, "kw": 4},
                {"bench": "stove-main", "start_at": W0 - 60, "end_at": W0, "kw": 0}]
        seconds, spans = compensation.outside_seconds(rows, "stove-main", W0, W1)
        self.assertEqual((seconds, spans), (60, [(W0 - 60, W0)]))

    def test_diagnosis_counts_one_incident_per_furnace_not_per_row(self):
        self.measure(1, [{"event": "a", "bench": "stove-main", "category": "stew",
                          "start_at": W0 - 60, "end_at": W0, "kw": 6}], W0 + 100)
        split = [{"event": "a", "bench": "stove-main", "category": "stew",
                  "start_at": W0 - 60, "end_at": W0 - 30, "kw": 6},
                 {"event": "b", "bench": "stove-main", "category": "stew",
                  "start_at": W0 - 30, "end_at": W0, "kw": 6}]
        report = self.measure(2, split, W0 + 200)
        self.assertEqual(report["incident_count"], 1)
        finding = next(row for row in report["violations"] if row["rule"] == "utility_window")
        self.assertEqual(finding["residual"], 60)
        self.assertEqual(finding["subject"], "stove-main")

    def test_check_action_reports_window_of_the_measurement_shift(self):
        self.measure(1, [{"event": "a", "bench": "stove-main", "category": "stew",
                          "start_at": W0 - 60, "end_at": W0, "kw": 6}], W0 + 100)
        result = self.call("check-compensation-eligibility", {
            "stream": self.stream, "threshold_seconds": 60,
            "stalls": [{"stall": "jia", "furnace": "stove-main", "measurement": 1}]})
        self.assertEqual(result["stalls"][0]["outside_seconds"], 60)
        self.assertTrue(result["stalls"][0]["eligible"])


class SwapRingTests(unittest.TestCase):
    def context(self):
        return compensation.SwapContext(
            ["jia", "yi", "bing", "ding"],
            {"jia": "A", "yi": "B", "bing": "C", "ding": "D"},
            {"jia": ["B", "C"], "yi": ["A"], "bing": ["D"], "ding": ["A"]})

    def test_side_deal_ring_is_detected_against_original_shifts(self):
        ctx = self.context()
        pool = {stall: True for stall in ctx.order}
        self.assertEqual(compensation.blocking_members(ctx, {"jia": "B", "yi": "A"}, pool), set())
        self.assertEqual(compensation.blocking_members(ctx, {"jia": "C", "bing": "D", "ding": "A"}, pool),
                         {"jia", "yi"})

    def test_blocking_member_counts_once_across_several_rings(self):
        ctx = self.context()
        moves = {"jia": "C", "bing": "D", "ding": "A"}
        pool = {stall: True for stall in ctx.order}
        self.assertEqual(len(compensation.blocking_members(ctx, moves, pool)), 2)

    def test_maximising_moves_can_add_side_deals_and_caps_limit_them(self):
        ctx = self.context()
        pool = {stall: True for stall in ctx.order}
        moves, blocking = compensation.best(ctx, pool)
        self.assertEqual((len(moves), blocking), (3, 2))
        capped, blocked = compensation.best(ctx, pool, cap=0)
        self.assertEqual((len(capped), blocked), (2, 0))

    def test_unlisted_shift_is_never_accepted(self):
        ctx = compensation.SwapContext(["a", "b"], {"a": "A", "b": "B"}, {"a": [], "b": ["A"]})
        self.assertIsNone(compensation.best(ctx, {"a": True, "b": True}))


class RosterPublicationTests(RosterWorkbench):
    def setUp(self):
        super().setUp()
        self.measure(1, [{"event": "a", "bench": "stove-main", "category": "stew",
                          "start_at": W0 - 60, "end_at": W0, "kw": 6}], W0 + 100)
        self.base = {
            "roster_id": "r1", "stream": self.stream, "threshold_seconds": 60,
            "stalls": [self.stall("jia", "A", ["B", "C"], savings={"B": 100, "C": 30}),
                       self.stall("yi", "B", ["A"], savings={"A": 5}),
                       self.stall("bing", "C", ["D"], savings={"D": 50}),
                       self.stall("ding", "D", ["A"], savings={"A": 40})],
            "blocking_caps": [0, 2, 4]}

    def test_ineligible_stall_keeps_own_shift_and_cannot_join(self):
        result = self.call("publish-compensation-roster",
                           self.base | {"stalls": self.base["stalls"] + [
                               {"stall": "wai", "furnace": "oven-west", "measurement": 1,
                                "own_shift": "E", "accepts": ["A"]}]})
        wai = next(row for row in result["stalls"] if row["stall"] == "wai")
        self.assertFalse(wai["eligible"])
        self.assertNotIn("wai", result["published"]["moves"])
        self.assertEqual(result["published"]["assignment"]["wai"], "E")

    def test_cap_tiers_report_best_moves_or_impossible(self):
        result = self.call("publish-compensation-roster", self.base)
        caps = {row["cap"]: row for row in result["caps"]}
        self.assertEqual(caps[0]["moved"], 2)
        self.assertEqual(caps[2]["moved"], 3)
        impossible = self.call("publish-compensation-roster",
                               {"roster_id": "r2", "stream": self.stream, "threshold_seconds": 60,
                                "stalls": [self.stall("a", "A", []), self.stall("b", "B", [])],
                                "blocking_caps": [0]})
        self.assertEqual(impossible["caps"][0]["status"], "impossible")
        self.assertFalse(impossible["caps"][0]["feasible"])

    def test_roster_conflict_and_idempotent_publish(self):
        first = self.call("publish-compensation-roster", self.base)
        again = self.call("publish-compensation-roster", self.base)
        self.assertEqual(first, again)
        with self.assertRaises(ServiceError) as failed:
            self.call("publish-compensation-roster",
                      self.base | {"stalls": self.base["stalls"][:2]})
        self.assertEqual(failed.exception.code, "roster_conflict")

    def test_redeeming_a_ring_returns_same_receipt_for_every_member(self):
        result = self.call("publish-compensation-roster", self.base)
        ring = result["published"]["rings"][0]
        first = self.call("redeem-compensation-shift",
                          {"roster_id": "r1", "stall": ring["members"][0], "redeemed_at": W0 + 200})
        second = self.call("redeem-compensation-shift",
                           {"roster_id": "r1", "stall": ring["members"][1], "redeemed_at": W0 + 300})
        self.assertEqual(first["receipt"], second["receipt"])
        self.assertEqual(first["redeemed_at"], second["redeemed_at"])
        receipt = self.call("inspect-compensation-receipt", {"receipt": first["receipt"]})
        self.assertEqual(receipt["stamp"], ring["stamp"])
        self.assertEqual(receipt["moves"], ring["moves"])

    def test_stall_outside_every_ring_has_nothing_to_redeem(self):
        result = self.call("publish-compensation-roster", self.base)
        self.assertNotIn("yi", result["published"]["moves"])
        with self.assertRaises(ServiceError) as failed:
            self.call("redeem-compensation-shift", {"roster_id": "r1", "stall": "yi"})
        self.assertEqual(failed.exception.code, "stall_not_swapping")

    def test_read_action_returns_the_frozen_version(self):
        published = self.call("publish-compensation-roster", self.base)
        read = self.call("read-compensation-roster", {"roster_id": "r1"})
        self.assertEqual(read["published"], published["published"])
        self.assertEqual(read["version"], published["version"])


class CorrectionTests(RosterWorkbench):
    def setUp(self):
        super().setUp()
        self.measure(1, [{"event": "a", "bench": "stove-main", "category": "stew",
                          "start_at": W0 - 60, "end_at": W0, "kw": 6}], W0 + 100)
        self.measure(2, [{"event": "a", "bench": "stove-main", "category": "stew",
                          "start_at": W0 + 100, "end_at": W0 + 200, "kw": 6}], W0 + 200)
        # Two disjoint pairs: jia/yi and bing/ding.  The correction removes yi.
        self.base = {
            "roster_id": "r1", "stream": self.stream, "threshold_seconds": 60,
            "stalls": [self.stall("jia", "A", ["B"], savings={"B": 100}),
                       self.stall("yi", "B", ["A"], savings={"A": 5}),
                       self.stall("bing", "C", ["D"], savings={"D": 50}),
                       self.stall("ding", "D", ["C"], savings={"C": 40})],
            "blocking_caps": [0, 2],
            "corrections": [{"correction": "yi-late", "readings": [{"stall": "yi", "measurement": 2}]}]}

    def test_guaranteed_moved_is_the_minimum_over_each_correction(self):
        result = self.call("publish-compensation-roster", self.base)
        self.assertGreater(result["guaranteed_moved"], 0)
        self.assertEqual(result["guaranteed_moved"],
                         min(row["moved"] for row in result["corrections"]))

    def test_immediate_ring_stays_redeemed_after_losing_eligibility(self):
        result = self.call("publish-compensation-roster", self.base)
        jia_yi = next(item for item in result["published"]["rings"]
                      if set(item["members"]) == {"jia", "yi"})
        self.assertEqual(jia_yi["stamp"], "immediate")
        self.call("redeem-compensation-shift", {"roster_id": "r1", "stall": "jia"})
        corrected = self.call("correct-power-roster", {"roster_id": "r1", "correction": "yi-late"})
        self.assertEqual(corrected["version"], 2)
        kept = next(item for item in corrected["rings"] if set(item["members"]) == {"jia", "yi"})
        self.assertEqual(kept["receipt"], jia_yi["receipt"])
        self.assertEqual(kept["stamp"], "immediate")

    def test_deferred_ring_waits_for_first_claim(self):
        # When nothing is gained by redeeming today, a ring can stay deferred so
        # a correction arriving first may still split and re-plan it.
        data = dict(self.base)
        data["stalls"] = [{key: value for key, value in row.items() if key != "savings"}
                          for row in data["stalls"]]
        result = self.call("publish-compensation-roster", data)
        deferred = [ring for ring in result["published"]["rings"] if ring["stamp"] == "deferred"]
        self.assertTrue(deferred)
        self.assertEqual(result["receipts"],
                         [ring["receipt"] for ring in result["published"]["rings"]
                          if ring["stamp"] == "immediate"])
        ring = deferred[0]
        self.assertIsNone(ring.get("receipt"))
        claimed = self.call("redeem-compensation-shift",
                            {"roster_id": "r1", "stall": ring["members"][0], "redeemed_at": W0 + 400})
        self.assertEqual(claimed["stamp"], "deferred")
        self.assertTrue(claimed["receipt"])
        self.assertEqual(self.call("redeem-compensation-shift",
                                   {"roster_id": "r1", "stall": ring["members"][0]})["receipt"],
                         claimed["receipt"])

    def test_redeemed_members_are_excluded_from_replanning(self):
        result = self.call("publish-compensation-roster", self.base)
        ring = result["published"]["rings"][0]
        self.call("redeem-compensation-shift", {"roster_id": "r1", "stall": ring["members"][0]})
        corrected = self.call("correct-power-roster", {"roster_id": "r1", "correction": "yi-late"})
        kept = next(item for item in corrected["rings"] if item.get("receipt") == ring["receipt"])
        self.assertEqual(kept["members"], ring["members"])

    def test_previous_versions_remain_readable(self):
        first = self.call("publish-compensation-roster", self.base)
        self.call("correct-power-roster", {"roster_id": "r1", "correction": "yi-late"})
        original = self.call("read-compensation-roster", {"roster_id": "r1", "version": 1})
        self.assertEqual(original["published"]["moves"], first["published"]["moves"])
        with self.assertRaises(ServiceError) as failed:
            self.call("read-compensation-roster", {"roster_id": "r1", "version": 9})
        self.assertEqual(failed.exception.code, "roster_unknown")


class ReadbackSlaTests(RosterWorkbench):
    def test_two_attendants_read_the_same_version_while_claims_commit(self):
        self.measure(1, [{"event": "a", "bench": "stove-main", "category": "stew",
                          "start_at": W0 - 60, "end_at": W0, "kw": 6}], W0 + 100)
        self.call("publish-compensation-roster", {
            "roster_id": "r1", "stream": self.stream, "threshold_seconds": 60,
            "stalls": [self.stall("jia", "A", ["B"]), self.stall("yi", "B", ["A"])],
            "blocking_caps": [0]})
        timings, failures = [], []

        def attendant():
            for _ in range(20):
                start = time.perf_counter()
                try:
                    body = self.call("read-compensation-roster", {"roster_id": "r1"})
                    self.assertEqual(body["version"], 1)
                    self.assertEqual(body["threshold_seconds"], 60)
                except ServiceError as exc:  # pragma: no cover - only on failure
                    failures.append(exc)
                timings.append((time.perf_counter() - start) * 1000)

        def claimant():
            for _ in range(5):
                try:
                    self.call("redeem-compensation-shift", {"roster_id": "r1", "stall": "jia"})
                except ServiceError:
                    pass

        threads = [threading.Thread(target=attendant), threading.Thread(target=attendant),
                   threading.Thread(target=claimant)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(failures, [])
        self.assertEqual(len(timings), 40)
        self.assertGreaterEqual(sum(duration <= 90 for duration in timings), 38)


class CompensationFixtureScenario(unittest.TestCase):
    def test_fixture_replays_through_correction(self):
        from service.scenario import load_steps, play
        from tests import FIXTURE_DIRECTORY

        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        app = Application(Path(directory.name) / "comp.sqlite3", configure, ACTIONS,
                          REPLAY_ACTIONS, READ_ACTIONS)
        result = play(app, load_steps(FIXTURE_DIRECTORY / "compensation.json"))
        self.assertEqual(result["passed"], len(result["steps"]))
        roster = app.dispatch("read-compensation-roster", {"roster_id": "comp-r1"})[0]
        self.assertEqual(roster["version"], 2)
        self.assertTrue(roster["published"]["rings"])


class CorrectionEdgeTests(RosterWorkbench):
    def setUp(self):
        super().setUp()
        self.measure(1, [{"event": "a", "bench": "stove-main", "category": "stew",
                          "start_at": W0 - 60, "end_at": W0, "kw": 6}], W0 + 100)
        self.measure(2, [{"event": "a", "bench": "stove-main", "category": "stew",
                          "start_at": W0 + 100, "end_at": W0 + 200, "kw": 6}], W0 + 200)

    def test_retrying_a_correction_is_idempotent_and_conflicts_on_new_readings(self):
        data = {"roster_id": "r1", "stream": self.stream, "threshold_seconds": 60,
                "stalls": [self.stall("a", "A", ["B"]), self.stall("b", "B", ["A"])]}
        self.call("publish-compensation-roster", data)
        first = self.call("correct-power-roster",
                          {"roster_id": "r1", "correction": "c1",
                           "readings": [{"stall": "a", "measurement": 2}]})
        retry = self.call("correct-power-roster",
                          {"roster_id": "r1", "correction": "c1",
                           "readings": [{"stall": "a", "measurement": 2}]})
        self.assertEqual(first, retry)
        self.assertEqual(retry["version"], 2)
        with self.assertRaises(ServiceError) as failed:
            self.call("correct-power-roster",
                      {"roster_id": "r1", "correction": "c1",
                       "readings": [{"stall": "a", "measurement": 1}]})
        self.assertEqual(failed.exception.code, "correction_conflict")

    def test_unclaimed_deferred_ring_can_be_split_by_a_correction(self):
        data = {"roster_id": "r1", "stream": self.stream, "threshold_seconds": 60,
                "stalls": [self.stall("a", "A", ["B"]), self.stall("b", "B", ["C"]),
                           self.stall("c", "C", ["D"]), self.stall("d", "D", ["A", "C"])],
                "blocking_caps": [4]}
        published = self.call("publish-compensation-roster", data)
        self.assertEqual([ring["stamp"] for ring in published["rings"]], ["deferred"] * len(published["rings"]))
        self.assertEqual(published["receipts"], [])
        corrected = self.call("correct-power-roster",
                              {"roster_id": "r1", "correction": "b-lost",
                               "readings": [{"stall": "b", "measurement": 2}]})
        # b drops out of the ring and the remaining stalls form a smaller ring.
        self.assertNotIn("b", corrected["published"]["moves"])
        self.assertLess(corrected["published"]["moved"], published["published"]["moved"])
        self.assertTrue(all(ring["receipt"] is None for ring in corrected["rings"]))
