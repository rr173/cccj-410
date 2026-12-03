"""End-to-end tests for the irrigation settlement service.

Run with:  python3 -m unittest discover -s tests -v
"""

import itertools
import os
import sys
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from irrigation.payment_sim import (KNOWN, LOST, NOT_EXECUTED, PENDING,
                                    RECEIVED, PaymentSimulator)
from irrigation.solver import Model, UNKNOWN
from irrigation.service import ServiceError, SettlementService

SAMPLE_PLOTS = [{"id": "甲", "cap": 4}, {"id": "乙", "cap": 4},
                {"id": "丙", "cap": 4}]
SAMPLE_RECORDS = [{"plots": ["甲", "乙"], "reading": 4},
                  {"plots": ["乙", "丙"], "reading": 4}]


class BruteSolverTests(unittest.TestCase):
    """The solver must agree with exhaustive enumeration on small windows."""

    def test_matches_brute_force(self):
        import random
        rng = random.Random(2024)
        for _ in range(120):
            n = rng.randint(1, 6)
            caps = [rng.randint(0, 5) for _ in range(n)]
            records = []
            for _ in range(rng.randint(0, 4)):
                plots = tuple(sorted(rng.sample(range(n), rng.randint(1, n))))
                reading = rng.randint(-1, sum(caps[i] for i in plots) + 1)
                records.append((plots, reading))
            points = [v for v in itertools.product(*[range(c + 1) for c in caps])
                      if all(sum(v[i] for i in S) == k for S, k in records)]
            model = Model(caps, records)
            self.assertEqual(model.feasible(), bool(points),
                             (caps, records, model.reason))
            if not points:
                continue
            for i in range(n):
                for sense in ("min", "max"):
                    values = [p[i] for p in points]
                    expected = min(values) if sense == "min" else max(values)
                    coeff = [1 if j == i else 0 for j in range(n)]
                    self.assertEqual(model.optimize(coeff, sense), expected,
                                     (caps, records, i, sense))
            for group in ([0], [1, 2], list(range(n))):
                group = [i for i in group if i < n]
                totals = [sum(p[i] for i in group) for p in points]
                coeff = [1 if i in group else 0 for i in range(n)]
                low, high = model.optimize_both(coeff)
                self.assertEqual((low, high), (min(totals), max(totals)))

    def test_lp_feasible_integer_infeasible(self):
        # a+b=1, b+c=1, a+c=1 has a fractional LP point (1/2,1/2,1/2).
        model = Model([1, 1, 1], [((0, 1), 1), ((1, 2), 1), ((0, 2), 1)])
        self.assertFalse(model.feasible())
        self.assertIsNone(model.optimize([1, 0, 0], "min"))

    def test_large_caps_not_enumerable(self):
        # 12 plots capped at 50: enumeration is 51^12, far past brute force.
        caps = [50] * 12
        records = [((0, 1, 2, 3, 4, 5), 150), ((6, 7, 8, 9, 10, 11), 140),
                   ((0, 6, 11), 33), ((2, 3, 4, 8), 75)]
        model = Model(caps, records)
        self.assertTrue(model.feasible())
        self.assertEqual(model.optimize([0] * 6 + [0] * 5 + [1], "min"), 0)
        lo, hi = model.optimize_both([1] * 12)
        self.assertEqual(lo, 150 + 140)


class SampleScenarioTests(unittest.TestCase):
    """The worked example from the brief."""

    def setUp(self):
        self.sim = PaymentSimulator()
        self.svc = SettlementService(self.sim)
        self.svc.create_window("W1", SAMPLE_PLOTS, SAMPLE_RECORDS)

    def test_plot_bounds(self):
        bounds = self.svc.plot_bounds("W1")
        self.assertEqual({p["id"]: (p["min"], p["max"]) for p in bounds["plots"]},
                         {"甲": (0, 4), "乙": (0, 4), "丙": (0, 4)})

    def test_ab_billable_ac_not(self):
        result = self.svc.request_bill("W1", ["甲", "乙"])
        self.assertEqual(result["bill"]["amount"], 4)
        with self.assertRaises(ServiceError) as ctx:
            self.svc.request_bill("W1", ["甲", "丙"])
        self.assertEqual(ctx.exception.code, "ambiguous_total")
        self.assertEqual(ctx.exception.details, {"min": 0, "max": 8})
        # no payment was sent for the rejected group
        self.assertEqual(len(self.sim.all_requests()), 1)

    def test_duplicate_bill_rejected(self):
        self.svc.request_bill("W1", ["甲", "乙"])
        with self.assertRaises(ServiceError) as ctx:
            self.svc.request_bill("W1", ["乙", "甲"])
        self.assertEqual(ctx.exception.code, "already_billed")

    def test_correction_decrease(self):
        self.svc.request_bill("W1", ["甲", "乙"])
        self.svc.apply_correction("W1", add=[{"plots": ["甲", "乙"], "reading": 3}])
        group = self.svc.group_state("W1", ["甲", "乙"])
        self.assertEqual(group["state"], "settled")
        self.assertEqual([(p["amount"], p["status"]) for p in group["payments"]],
                         [(4, "received"), (-1, "received")])

    def test_correction_increase(self):
        self.svc.request_bill("W1", ["甲", "乙"])
        # Raise the pinned total from 4 to 5 and keep the window satisfiable:
        # 甲=3, 乙=2 with 丙=2.
        self.svc.apply_correction("W1", add=[
            {"plots": ["甲", "乙"], "reading": 5},
            {"plots": ["甲"], "reading": 3},
            {"plots": ["乙", "丙"], "reading": 5}])
        group = self.svc.group_state("W1", ["甲", "乙"])
        self.assertEqual([(p["amount"], p["status"]) for p in group["payments"]],
                         [(4, "received"), (1, "received")])


class PendingPaymentTests(unittest.TestCase):
    """A late or lost confirmation must never cause a second payment."""

    def setUp(self):
        self.sim = PaymentSimulator()
        self.svc = SettlementService(self.sim)
        self.svc.create_window("W1", SAMPLE_PLOTS, SAMPLE_RECORDS)

    def _correction(self, reading):
        return self.svc.apply_correction("W1", add=[
            {"plots": ["甲", "乙"], "reading": reading}])

    def test_paused_submission_then_correction_sends_nothing(self):
        self.sim.pause()
        self.svc.request_bill("W1", ["甲", "乙"])
        self._correction(3)
        self.assertEqual(len(self.sim.all_requests()), 1)
        group = self.svc.group_state("W1", ["甲", "乙"])
        self.assertEqual(group["state"], "pending")
        self.assertEqual(group["paused"]["reason"], "payment_pending")
        # the correction is remembered; nothing was lost
        self.assertEqual(group["net_confirmed"], 0)

    def test_restart_with_known_receipt_sends_difference(self):
        self.sim.pause()
        self.svc.request_bill("W1", ["甲", "乙"])
        self._correction(3)
        self.sim.restart()
        self.svc.poll("W1")
        group = self.svc.group_state("W1", ["甲", "乙"])
        self.assertEqual(group["state"], "settled")
        self.assertEqual([(p["amount"], p["status"]) for p in group["payments"]],
                         [(4, "received"), (-1, "received")])

    def test_lost_then_not_executed_sends_full_correct_amount(self):
        self.sim.schedule_outcome(LOST)
        self.svc.request_bill("W1", ["甲", "乙"])
        self._correction(3)
        self.svc.poll("W1")
        self.assertEqual(len(self.sim.all_requests()), 1)
        self.sim.resolve("pay-0001", NOT_EXECUTED)
        self.svc.poll("W1")
        group = self.svc.group_state("W1", ["甲", "乙"])
        self.assertEqual(group["net_confirmed"], 3)
        self.assertEqual([p["amount"] for p in group["payments"]], [4, 3])
        self.assertEqual([p["status"] for p in group["payments"]],
                         ["not_executed", "received"])
        self.assertEqual(group["state"], "settled")

    def test_lost_then_received_sends_only_the_difference(self):
        self.sim.schedule_outcome(LOST)
        self.svc.request_bill("W1", ["甲", "乙"])
        self._correction(3)
        self.svc.poll("W1")
        self.sim.resolve("pay-0001", RECEIVED)
        self.svc.poll("W1")
        group = self.svc.group_state("W1", ["甲", "乙"])
        self.assertEqual(group["net_confirmed"], 3)
        self.assertEqual([p["amount"] for p in group["payments"]], [4, -1])
        self.assertEqual(group["state"], "settled")

    def test_other_groups_continue_while_one_is_pending(self):
        self.svc.create_window("W2", SAMPLE_PLOTS,
                               [{"plots": ["甲"], "reading": 1},
                                {"plots": ["乙"], "reading": 2},
                                {"plots": ["丙"], "reading": 3}])
        self.sim.pause()
        self.svc.request_bill("W1", ["甲", "乙"])
        self.svc.request_bill("W2", ["丙"])
        # W2 is also pending because the whole simulator is paused
        self.assertEqual(self.svc.group_state("W2", ["丙"])["state"], "pending")
        self.sim.restart()
        self.svc.poll()
        self.assertEqual(self.svc.group_state("W1", ["甲", "乙"])["state"], "settled")
        self.assertEqual(self.svc.group_state("W2", ["丙"])["state"], "settled")

    def test_bill_not_executed_is_not_counted(self):
        self.sim.set_default_outcome(NOT_EXECUTED)
        self.svc.request_bill("W1", ["甲", "乙"])
        group = self.svc.group_state("W1", ["甲", "乙"])
        self.assertEqual(group["net_confirmed"], 0)
        self.assertEqual(group["paused"]["reason"], "payment_not_executed")
        # an explicit reconcile resends the correct amount
        self.svc.reconcile("W1")
        group = self.svc.group_state("W1", ["甲", "乙"])
        self.assertEqual(group["net_confirmed"], 0)
        self.assertEqual([p["amount"] for p in group["payments"]], [4, 4])

    def test_payment_event_worker(self):
        self.sim.pause()
        self.svc.request_bill("W1", ["甲", "乙"])
        self.svc.apply_correction("W1", add=[{"plots": ["甲", "乙"], "reading": 3}])
        self.svc.start_worker()
        try:
            self.sim.restart()          # callback arrives asynchronously
            deadline = time.time() + 5
            while time.time() < deadline:
                if self.svc.group_state("W1", ["甲", "乙"])["state"] == "settled":
                    break
                time.sleep(0.02)
        finally:
            self.svc.stop_worker()
        group = self.svc.group_state("W1", ["甲", "乙"])
        self.assertEqual(group["state"], "settled")
        self.assertEqual([p["amount"] for p in group["payments"]], [4, -1])

    def test_one_group_lost_does_not_block_another(self):
        # Two overlapping groups; only the first confirmation is lost.
        self.svc.create_window("W4", SAMPLE_PLOTS,
                               [{"plots": ["甲"], "reading": 1},
                                {"plots": ["乙"], "reading": 2},
                                {"plots": ["丙"], "reading": 3}])
        self.sim.schedule_outcome(LOST)
        self.svc.request_bill("W4", ["甲", "乙"])       # 3, confirmation lost
        self.svc.request_bill("W4", ["乙", "丙"])       # 5, received
        self.svc.apply_correction("W4", add=[{"plots": ["乙"], "reading": 1}])
        first = self.svc.group_state("W4", ["甲", "乙"])
        second = self.svc.group_state("W4", ["乙", "丙"])
        # first group stays pending and sends nothing; second adjusts freely
        self.assertEqual(first["state"], "pending")
        self.assertEqual([p["amount"] for p in first["payments"]], [3])
        self.assertEqual([p["amount"] for p in second["payments"]], [5, -1])
        # once the lost payment is confirmed, the first group settles to 2
        self.sim.resolve("pay-0001", RECEIVED)
        self.svc.poll("W4")
        first = self.svc.group_state("W4", ["甲", "乙"])
        self.assertEqual(first["state"], "settled")
        self.assertEqual([p["amount"] for p in first["payments"]], [3, -1])


class InfeasibilityTests(unittest.TestCase):

    def setUp(self):
        self.sim = PaymentSimulator()
        self.svc = SettlementService(self.sim)
        self.svc.create_window("W1", SAMPLE_PLOTS, SAMPLE_RECORDS)

    def test_window_with_unsatisfiable_record_settles_nothing(self):
        # 甲+乙=9 cannot hold with caps of 4
        self.svc.create_window("W2", SAMPLE_PLOTS,
                               [{"plots": ["甲", "乙"], "reading": 9}])
        window = self.svc.get_window("W2")
        self.assertEqual(window["status"], "infeasible")
        with self.assertRaises(ServiceError) as ctx:
            self.svc.request_bill("W2", ["丙"])
        self.assertEqual(ctx.exception.code, "window_infeasible")
        self.assertEqual(self.svc.plot_bounds("W2")["plots"], [])

    def test_broken_window_stops_all_further_payments(self):
        self.svc.request_bill("W1", ["甲", "乙"])
        self.svc.apply_correction("W1", records=[
            {"plots": ["甲", "乙"], "reading": 4},
            {"plots": ["乙", "丙"], "reading": 4},
            {"plots": ["甲", "乙", "丙"], "reading": 12}])
        window = self.svc.get_window("W1")
        self.assertEqual(window["status"], "infeasible")
        group = self.svc.group_state("W1", ["甲", "乙"])
        self.assertEqual(group["state"], "paused")
        self.assertEqual(group["paused"]["reason"], "window_infeasible")
        self.assertEqual(len(self.sim.all_requests()), 1)

    def test_correcting_the_broken_record_resumes(self):
        self.svc.request_bill("W1", ["甲", "乙"])
        self.svc.apply_correction("W1", add=[
            {"plots": ["甲", "乙", "丙"], "reading": 12}])
        self.assertEqual(self.svc.get_window("W1")["status"], "infeasible")
        self.svc.apply_correction("W1", records=[
            {"plots": ["甲", "乙"], "reading": 3},
            {"plots": ["乙", "丙"], "reading": 4}])
        group = self.svc.group_state("W1", ["甲", "乙"])
        self.assertEqual(group["state"], "settled")
        self.assertEqual([p["amount"] for p in group["payments"]], [4, -1])

    def test_record_must_reference_window_plots(self):
        with self.assertRaises(ServiceError) as ctx:
            self.svc.create_window("W2", SAMPLE_PLOTS,
                                   [{"plots": ["甲", "戊"], "reading": 1}])
        self.assertEqual(ctx.exception.code, "unknown_plot")

    def test_duplicate_conflicting_records_infeasible(self):
        self.svc.create_window("W2", SAMPLE_PLOTS,
                               [{"plots": ["甲", "乙"], "reading": 4},
                                {"plots": ["乙", "甲"], "reading": 5}])
        self.assertEqual(self.svc.get_window("W2")["status"], "infeasible")


class AmbiguityTests(unittest.TestCase):

    def setUp(self):
        self.sim = PaymentSimulator()
        self.svc = SettlementService(self.sim)
        self.svc.create_window("W3",
                               [{"id": "甲", "cap": 4}, {"id": "乙", "cap": 4},
                                {"id": "丙", "cap": 4}],
                               [{"plots": ["甲"], "reading": 2},
                                {"plots": ["乙"], "reading": 2},
                                {"plots": ["丙", "甲"], "reading": 4}])

    def test_ambiguity_pauses_the_difference(self):
        result = self.svc.request_bill("W3", ["甲", "乙"])
        self.assertEqual(result["bill"]["amount"], 4)
        self.svc.apply_correction("W3", delete=[["甲"], ["乙"]])
        group = self.svc.group_state("W3", ["甲", "乙"])
        self.assertEqual(group["state"], "paused")
        self.assertEqual(group["paused"]["reason"], "ambiguous_total")
        self.assertEqual(group["paused"]["min_total"], 0)
        self.assertEqual(group["paused"]["max_total"], 8)
        self.assertEqual(len(self.sim.all_requests()), 1)

    def test_pinning_the_total_releases_the_difference(self):
        self.svc.request_bill("W3", ["甲", "乙"])
        self.svc.apply_correction("W3", delete=[["甲"], ["乙"]])
        self.assertEqual(self.svc.group_state("W3", ["甲", "乙"])["state"], "paused")
        self.svc.apply_correction("W3", add=[{"plots": ["甲", "乙"], "reading": 3}])
        group = self.svc.group_state("W3", ["甲", "乙"])
        self.assertEqual(group["state"], "settled")
        self.assertEqual([p["amount"] for p in group["payments"]], [4, -1])

    def test_overlapping_groups_bill_independently(self):
        self.svc.request_bill("W3", ["甲", "乙"])
        self.svc.request_bill("W3", ["乙", "丙"])
        self.assertEqual(len(self.sim.all_requests()), 2)
        self.assertEqual([p["amount"] for p in self.sim.all_requests()], [4, 4])
        self.svc.apply_correction("W3", add=[{"plots": ["甲"], "reading": 3}])
        first = self.svc.group_state("W3", ["甲", "乙"])
        second = self.svc.group_state("W3", ["乙", "丙"])
        self.assertEqual([p["amount"] for p in first["payments"]], [4, 1])
        self.assertEqual([p["amount"] for p in second["payments"]], [4, -1])


class ValidationTests(unittest.TestCase):

    def setUp(self):
        self.sim = PaymentSimulator()
        self.svc = SettlementService(self.sim)

    def test_limits(self):
        plots = [{"id": "p%d" % i, "cap": 50} for i in range(13)]
        with self.assertRaises(ServiceError) as ctx:
            self.svc.create_window("W", plots, [])
        self.assertEqual(ctx.exception.code, "too_many_plots")
        with self.assertRaises(ServiceError) as ctx:
            self.svc.create_window("W", [{"id": "p", "cap": 51}], [])
        self.assertEqual(ctx.exception.code, "invalid_cap")
        with self.assertRaises(ServiceError) as ctx:
            self.svc.create_window("W", [{"id": "p", "cap": -1}], [])
        self.assertEqual(ctx.exception.code, "invalid_cap")

    def test_empty_group_rejected(self):
        self.svc.create_window("W", SAMPLE_PLOTS, SAMPLE_RECORDS)
        with self.assertRaises(ServiceError) as ctx:
            self.svc.request_bill("W", [])
        self.assertEqual(ctx.exception.code, "invalid_group")

    def test_window_isolation(self):
        self.svc.create_window("A", SAMPLE_PLOTS, SAMPLE_RECORDS)
        self.svc.create_window("B", SAMPLE_PLOTS,
                               [{"plots": ["甲"], "reading": 1},
                                {"plots": ["乙"], "reading": 1}])
        self.svc.request_bill("A", ["甲", "乙"])
        self.svc.request_bill("B", ["甲", "乙"])
        self.svc.apply_correction("A", add=[{"plots": ["甲", "乙"], "reading": 3}])
        a = self.svc.group_state("A", ["甲", "乙"])
        b = self.svc.group_state("B", ["甲", "乙"])
        self.assertEqual([p["amount"] for p in a["payments"]], [4, -1])
        self.assertEqual([p["amount"] for p in b["payments"]], [2])


if __name__ == "__main__":
    unittest.main(verbosity=2)
