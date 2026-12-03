"""Service-level tests for the simulated irrigation shift workflow.

These exercise ``DispatchService`` directly (validation, the time-expanded
integer planner, the sheet/confirm/cancel/withdraw state machine, admission
rules with a held sheet, concurrency and JSON restart) without HTTP.  The
HTTP surface is covered in ``tests/test_dispatch_http.py``.
"""

import json
import os
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from irrigation.dispatch import (MAX_RESERVATIONS, MAX_RESERVOIRS, MAX_PERIODS,
                                 DispatchService)
from irrigation.maintenance import MaintenanceService
from irrigation.service import ServiceError


def network_3node(nid="park"):
    return {
        "id": nid,
        "nodes": ["S", "X", "D"],
        "sources": [{"id": "S", "supply": 100}],
        "demands": [],
        "pipes": [
            {"id": "p0", "from": "S", "to": "X", "capacity": 10},
            {"id": "p1", "from": "X", "to": "D", "capacity": 5},
        ],
        "valves": [],
        "configurations": [{"id": "c1", "positions": {}}],
    }


def opening_3node(sid="s1", periods=(1, 2, 3), caps=None, reservoirs=None,
                  network="park"):
    h = len(periods)
    if caps is None:
        caps = {
            "source_caps": {str(p): {"S": 10} for p in periods},
            "pipe_caps": {str(p): {"p0": 10, "p1": 5} for p in periods},
        }
    return {
        "id": sid,
        "network_id": network,
        "periods": list(periods),
        **caps,
        "reservoirs": [] if reservoirs is None else reservoirs,
    }


def build_services(tmp, dispatch_name="dispatch.json", maintenance_name="m.json"):
    mp = os.path.join(tmp, maintenance_name)
    dp = os.path.join(tmp, dispatch_name)
    maint = MaintenanceService(state_path=mp)
    maint.register_network(network_3node())
    dispatch = DispatchService(maintenance=maint, state_path=dp)
    return maint, dispatch, mp, dp


def assert_sheet_valid(test, sess, sheet):
    """Independently re-check every number on an emitted sheet."""
    labels = sess["periods"]
    cur = sheet["period_index"]
    label = labels[cur]
    src_caps = sess["src_caps"][cur]
    pipe_caps = sess["pipe_caps"][cur]
    topo = sess["topology"]

    for sid in topo["sources"]:
        test.assertIsInstance(sheet["intakes"][sid], int)
        test.assertGreaterEqual(sheet["intakes"][sid], 0)
        test.assertLessEqual(sheet["intakes"][sid], src_caps[sid])
    for pipe in topo["pipes"]:
        pid = pipe["id"]
        test.assertIsInstance(sheet["flows"][pid], int)
        test.assertGreaterEqual(sheet["flows"][pid], 0)
        test.assertLessEqual(sheet["flows"][pid], pipe_caps[pid])
    for rid, amount in sheet["deliveries"].items():
        test.assertIsInstance(amount, int)
        test.assertGreater(amount, 0)
        r = next(r for r in sess["reservations"] if r["id"] == rid)
        test.assertLessEqual(label, r["last_period"])
        test.assertGreaterEqual(label, r["first_period"])
    for rs in sess["reservoirs"]:
        z = sheet["end_storage"][rs["node"]]
        test.assertIsInstance(z, int)
        test.assertGreaterEqual(z, 0)
        test.assertLessEqual(z, rs["capacity"])

    # Node conservation for the current period using the actual opening stock.
    stock_before = sess["stocks"] if sheet["status"] == "held" else None
    # While held the persisted stocks are still the pre-period stocks; after
    # execution the receipt carries the new stocks.  The caller checks the
    # transition separately; here only the held-sheet balance is checked.
    if sheet["status"] == "held":
        balance = {n: 0 for n in topo["nodes"]}
        for sid in topo["sources"]:
            balance[sid] += sheet["intakes"][sid]
        for pipe in topo["pipes"]:
            balance[pipe["from"]] -= sheet["flows"][pipe["id"]]
            balance[pipe["to"]] += sheet["flows"][pipe["id"]]
        for r in sess["reservations"]:
            if r["id"] in sheet["deliveries"]:
                balance[r["node"]] -= sheet["deliveries"][r["id"]]
        for k, rs in enumerate(sess["reservoirs"]):
            node = rs["node"]
            balance[node] += stock_before[node]
            balance[node] -= sheet["end_storage"][node]
        test.assertEqual(balance, {n: 0 for n in topo["nodes"]},
                         "sheet conservation failed: %s" % balance)


class DispatchValidationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.maint, self.svc, _, _ = build_services(self.tmp.name)

    def test_open_requires_registered_network(self):
        payload = opening_3node(network="ghost")
        with self.assertRaises(ServiceError) as ctx:
            self.svc.open_session(payload)
        self.assertEqual(ctx.exception.status, 404)
        self.assertEqual(ctx.exception.code, "unknown_network")

    def test_duplicate_session_rejected(self):
        self.svc.open_session(opening_3node())
        with self.assertRaises(ServiceError) as ctx:
            self.svc.open_session(opening_3node())
        self.assertEqual(ctx.exception.code, "session_exists")

    def test_period_limits_and_consecutiveness(self):
        with self.assertRaises(ServiceError) as ctx:
            self.svc.open_session(opening_3node(sid="bad1", periods=list(range(1, 18))))
        self.assertEqual(ctx.exception.code, "period_limit")
        with self.assertRaises(ServiceError) as ctx:
            self.svc.open_session(opening_3node(sid="bad2", periods=[1, 3, 4]))
        self.assertEqual(ctx.exception.code, "bad_periods")
        # period_count form works, default start 1.
        snap = self.svc.open_session({
            "id": "cnt", "network_id": "park", "period_count": 2,
            "source_caps": {"1": {"S": 1}, "2": {"S": 1}},
            "pipe_caps": {"1": {"p0": 1, "p1": 1},
                          "2": {"p0": 1, "p1": 1}}})
        self.assertEqual(snap["periods"], [1, 2])

    def test_capacity_must_be_complete_non_negative_int(self):
        bad = opening_3node(sid="cap1")
        del bad["pipe_caps"]["2"]["p1"]
        with self.assertRaises(ServiceError) as ctx:
            self.svc.open_session(bad)
        self.assertEqual(ctx.exception.code, "missing_capacity")
        bad2 = opening_3node(sid="cap2")
        bad2["source_caps"]["1"]["S"] = -1
        with self.assertRaises(ServiceError) as ctx:
            self.svc.open_session(bad2)
        self.assertEqual(ctx.exception.code, "bad_capacity")
        bad3 = opening_3node(sid="cap3")
        bad3["pipe_caps"]["1"]["p1"] = "5"
        with self.assertRaises(ServiceError) as ctx:
            self.svc.open_session(bad3)
        self.assertEqual(ctx.exception.code, "bad_capacity")

    def test_reservoir_rules(self):
        too_many = opening_3node(
            sid="res1",
            reservoirs=[{"node": n, "capacity": 5, "initial": 0}
                         for n in ("S", "X", "D")])
        with self.assertRaises(ServiceError) as ctx:
            self.svc.open_session(too_many)
        self.assertEqual(ctx.exception.code, "reservoir_limit")

        over = opening_3node(sid="res2",
                              reservoirs=[{"node": "X", "capacity": 3, "initial": 4}])
        with self.assertRaises(ServiceError) as ctx:
            self.svc.open_session(over)
        self.assertEqual(ctx.exception.code, "bad_reservoir")

        unknown = opening_3node(sid="res3",
                               reservoirs=[{"node": "Z", "capacity": 3, "initial": 0}])
        with self.assertRaises(ServiceError) as ctx:
            self.svc.open_session(unknown)
        self.assertEqual(ctx.exception.code, "unknown_node")

        dup = opening_3node(sid="res4", reservoirs=[
            {"node": "X", "capacity": 3, "initial": 0},
            {"node": "X", "capacity": 2, "initial": 0}])
        with self.assertRaises(ServiceError) as ctx:
            self.svc.open_session(dup)
        self.assertEqual(ctx.exception.code, "duplicate_reservoir")

    def test_reservation_validation_and_limit(self):
        self.svc.open_session(opening_3node())
        with self.assertRaises(ServiceError) as ctx:
            self.svc.add_reservation("s1", {"node": "Z", "first_period": 1,
                                            "last_period": 2, "total": 3})
        self.assertEqual(ctx.exception.code, "unknown_node")
        with self.assertRaises(ServiceError) as ctx:
            self.svc.add_reservation("s1", {"node": "D", "first_period": 2,
                                            "last_period": 9, "total": 3})
        self.assertEqual(ctx.exception.code, "bad_window")
        with self.assertRaises(ServiceError) as ctx:
            self.svc.add_reservation("s1", {"node": "D", "first_period": 1,
                                            "last_period": 2, "total": 0})
        self.assertEqual(ctx.exception.code, "bad_total")
        with self.assertRaises(ServiceError) as ctx:
            self.svc.add_reservation("missing", {"node": "D", "first_period": 1,
                                                 "last_period": 2, "total": 1})
        self.assertEqual(ctx.exception.code, "session_not_found")

        # 40 reservations accepted on a generous horizon; the 41st is refused.
        big = opening_3node(sid="big", periods=tuple(range(1, MAX_PERIODS + 1)),
                             caps={
                                 "source_caps": {str(p): {"S": 1000}
                                                 for p in range(1, MAX_PERIODS + 1)},
                                 "pipe_caps": {str(p): {"p0": 1000, "p1": 1000}
                                               for p in range(1, MAX_PERIODS + 1)}})
        self.svc.open_session(big)
        for i in range(MAX_RESERVATIONS):
            self.svc.add_reservation("big", {"id": "R%02d" % i, "node": "D",
                                             "first_period": 1,
                                             "last_period": MAX_PERIODS,
                                             "total": 1})
        with self.assertRaises(ServiceError) as ctx:
            self.svc.add_reservation("big", {"id": "R40", "node": "D",
                                             "first_period": 1,
                                             "last_period": MAX_PERIODS,
                                             "total": 1})
        self.assertEqual(ctx.exception.code, "reservation_limit")


    def test_inline_topology_without_registry(self):
        svc = DispatchService()  # no maintenance registry, in memory only
        snap = svc.open_session({
            "id": "inline-1",
            "periods": [1, 2],
            "topology": {
                "nodes": ["S", "D"],
                "sources": [{"id": "S"}],
                "pipes": [{"id": "p", "from": "S", "to": "D"}]},
            "source_caps": {"1": {"S": 3}, "2": {"S": 3}},
            "pipe_caps": {"1": {"p": 3}, "2": {"p": 3}},
            "reservoirs": []})
        self.assertEqual(snap["network_id"], "inline-1")
        svc.add_reservation("inline-1", {"id": "R", "node": "D",
                                         "first_period": 1, "last_period": 2,
                                         "total": 4})
        cl = svc.claim_sheet("inline-1")
        out = svc.confirm_sheet("inline-1", cl["sheet"]["id"])
        self.assertEqual(out["receipt"]["cursor_after"], 1)
        cl2 = svc.claim_sheet("inline-1")
        svc.confirm_sheet("inline-1", cl2["sheet"]["id"])
        self.assertEqual(svc.session_snapshot("inline-1")["status"], "completed")

        bad = {"id": "inline-bad", "periods": [1],
               "topology": {"nodes": ["S", "D"], "sources": ["S"],
                            "pipes": [{"id": "p", "from": "S", "to": "Z"}]},
               "source_caps": {"1": {"S": 1}}, "pipe_caps": {"1": {"p": 1}}}
        with self.assertRaises(ServiceError) as ctx:
            svc.open_session(bad)
        self.assertEqual(ctx.exception.code, "invalid_topology")


class DispatchWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.maint, self.svc, self.mp, self.dp = build_services(self.tmp.name)
        self.svc.open_session(opening_3node(
            reservoirs=[{"node": "X", "capacity": 20, "initial": 4}]))

    def test_full_horizon_all_bookings_fulfilled_with_valid_sheets(self):
        bookings = [
            # D is fed only by p1 (cap 5/period -> 15 over the horizon);
            # A+B must fit that bottleneck.
            {"id": "A", "node": "D", "first_period": 1, "last_period": 3, "total": 10},
            {"id": "B", "node": "D", "first_period": 2, "last_period": 3, "total": 5},
            {"id": "C", "node": "X", "first_period": 2, "last_period": 2, "total": 2},
        ]
        for b in bookings:
            self.svc.add_reservation("s1", b)

        for expected_cur in range(3):
            claimed = self.svc.claim_sheet("s1")
            sheet = claimed["sheet"]
            self.assertEqual(sheet["period_index"], expected_cur)
            assert_sheet_valid(self, self.svc.sessions["s1"], sheet)
            out = self.svc.confirm_sheet("s1", sheet["id"])
            receipt = out["receipt"]
            # Receipt carries every required section.
            for key in ("intakes", "flows", "deliveries", "end_storage",
                        "delivery_records", "reservoir_stocks"):
                self.assertIn(key, receipt)
            self.assertEqual(receipt["cursor_after"], expected_cur + 1)
            # Repeating confirmation returns the original receipt and does
            # not advance again.
            again = self.svc.confirm_sheet("s1", sheet["id"])
            self.assertTrue(again["idempotent"])
            self.assertEqual(again["receipt"], receipt)
            self.assertEqual(self.svc.session_snapshot("s1")["cursor"],
                             expected_cur + 1)

        snap = self.svc.session_snapshot("s1")
        self.assertEqual(snap["status"], "completed")
        self.assertEqual(snap["cursor"], 3)
        for r in snap["reservations"]:
            self.assertEqual(r["status"], "fulfilled", r["id"])
            self.assertEqual(r["delivered"], r["total"])
            # Delivered records remain queryable.
            self.assertGreaterEqual(len(r["deliveries"]), 1)
        # Reservoir stock always inside bounds and the final stock is booked.
        self.assertTrue(0 <= snap["stocks"]["X"] <= 20)
        self.assertEqual(len(snap["receipts"]), 3)

        # Claiming after completion is refused.
        with self.assertRaises(ServiceError) as ctx:
            self.svc.claim_sheet("s1")
        self.assertEqual(ctx.exception.code, "session_completed")

    def test_infeasible_booking_leaves_no_change(self):
        before = self.svc.session_snapshot("s1")
        with self.assertRaises(ServiceError) as ctx:
            self.svc.add_reservation("s1", {"id": "HUGE", "node": "D",
                                            "first_period": 1, "last_period": 3,
                                            "total": 10 ** 6})
        self.assertEqual(ctx.exception.code, "reservation_infeasible")
        after = self.svc.session_snapshot("s1")
        self.assertEqual(len(after["reservations"]), len(before["reservations"]))
        self.assertIsNone(after["held_sheet"])

    def test_held_sheet_admission_cancel_guard_and_withdraw(self):
        self.svc.add_reservation("s1", {"id": "A", "node": "D",
                                        "first_period": 1, "last_period": 3,
                                        "total": 12})
        claimed = self.svc.claim_sheet("s1")
        sheet = claimed["sheet"]
        self.assertGreater(sheet["deliveries"].get("A", 0), 0)

        # One valid held sheet only.
        with self.assertRaises(ServiceError) as ctx:
            self.svc.claim_sheet("s1")
        self.assertEqual(ctx.exception.code, "sheet_already_held")

        # A booking whose only window is the fixed current period cannot ride
        # the fixed sheet -> rejected, nothing added.
        with self.assertRaises(ServiceError) as ctx:
            self.svc.add_reservation("s1", {"id": "NOW", "node": "D",
                                            "first_period": 1, "last_period": 1,
                                            "total": 1})
        self.assertEqual(ctx.exception.code, "reservation_infeasible")

        # A future-feasible small booking is accepted under the held plan.
        a_planned = sheet["deliveries"]["A"]
        a_remaining = 12 - a_planned
        # Periods 2..3 at D cap 5 each => at most 10 future units.
        b_total = max(0, min(3, 10 - a_remaining))
        if b_total:
            self.svc.add_reservation("s1", {"id": "B", "node": "D",
                                            "first_period": 2, "last_period": 3,
                                            "total": b_total})

        # Cancelling A while the held sheet feeds it is refused.
        with self.assertRaises(ServiceError) as ctx:
            self.svc.cancel_reservation("s1", "A")
        self.assertEqual(ctx.exception.code, "withdraw_sheet_required")
        self.assertEqual(ctx.exception.details["sheet_id"], sheet["id"])

        # Withdraw makes the id unexecutable and frees the period.
        self.svc.withdraw_sheet("s1", sheet["id"])
        with self.assertRaises(ServiceError) as ctx:
            self.svc.confirm_sheet("s1", sheet["id"])
        self.assertEqual(ctx.exception.code, "sheet_withdrawn")
        # Withdrawing again is idempotent.
        self.svc.withdraw_sheet("s1", sheet["id"])
        self.assertIsNone(self.svc.session_snapshot("s1")["held_sheet"])

        cancelled = self.svc.cancel_reservation("s1", "A")
        self.assertEqual(cancelled["status"], "canceled")
        self.assertEqual(cancelled["canceled"], 12)
        self.assertEqual(cancelled["delivered"], 0)

        # A fresh sheet can be claimed and the session run to completion;
        # only B (if created) remains as an obligation.
        for _ in range(3):
            cl = self.svc.claim_sheet("s1")
            self.svc.confirm_sheet("s1", cl["sheet"]["id"])
        snap = self.svc.session_snapshot("s1")
        self.assertEqual(snap["status"], "completed")
        a = next(r for r in snap["reservations"] if r["id"] == "A")
        self.assertEqual(a["status"], "canceled")
        if b_total:
            b = next(r for r in snap["reservations"] if r["id"] == "B")
            self.assertEqual(b["status"], "fulfilled")
            self.assertEqual(b["delivered"], b_total)

    def test_cancel_fully_delivered_rejected(self):
        self.svc.add_reservation("s1", {"id": "A", "node": "D",
                                        "first_period": 1, "last_period": 1,
                                        "total": 2})
        cl = self.svc.claim_sheet("s1")
        self.svc.confirm_sheet("s1", cl["sheet"]["id"])
        with self.assertRaises(ServiceError) as ctx:
            self.svc.cancel_reservation("s1", "A")
        self.assertEqual(ctx.exception.code, "nothing_to_cancel")

    def test_last_period_may_leave_water_in_reservoir(self):
        # One period; opening pool at X holds 7; the only booking takes 1 at X;
        # the remaining 6 may stay in the pool and is recorded as end stock.
        svc = DispatchService(
            maintenance=self.maint,
            state_path=os.path.join(self.tmp.name, "leftover.json"))
        svc.open_session({
            "id": "left", "network_id": "park", "periods": [1],
            "source_caps": {"1": {"S": 10}},
            "pipe_caps": {"1": {"p0": 10, "p1": 5}},
            "reservoirs": [{"node": "X", "capacity": 10, "initial": 7}]})
        svc.add_reservation("left", {"id": "W", "node": "X",
                                     "first_period": 1, "last_period": 1,
                                     "total": 1})
        cl = svc.claim_sheet("left")
        sheet = cl["sheet"]
        self.assertEqual(sheet["deliveries"], {"W": 1})
        self.assertEqual(sheet["end_storage"]["X"], 6)
        out = svc.confirm_sheet("left", sheet["id"])
        self.assertEqual(out["receipt"]["reservoir_stocks"]["X"], 6)
        snap = svc.session_snapshot("left")
        self.assertEqual(snap["status"], "completed")
        self.assertEqual(snap["stocks"]["X"], 6)

    def test_concurrent_confirm_serializes_to_one_execution(self):
        self.svc.add_reservation("s1", {"id": "A", "node": "D",
                                        "first_period": 1, "last_period": 1,
                                        "total": 4})
        cl = self.svc.claim_sheet("s1")
        sid, sheet_id = "s1", cl["sheet"]["id"]
        results = []
        errors = []
        barrier = threading.Barrier(10)

        def worker():
            barrier.wait()
            try:
                results.append(self.svc.confirm_sheet(sid, sheet_id))
            except ServiceError as exc:
                errors.append(exc.code)

        threads = [threading.Thread(target=worker) for _ in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [])
        executions = [r for r in results if not r["idempotent"]]
        retries = [r for r in results if r["idempotent"]]
        self.assertEqual(len(executions), 1)
        self.assertEqual(len(retries), 9)
        receipt = executions[0]["receipt"]
        for r in retries:
            self.assertEqual(r["receipt"], receipt)
        snap = self.svc.session_snapshot("s1")
        self.assertEqual(snap["cursor"], 1)
        self.assertEqual(len(snap["receipts"]), 1)
        a = snap["reservations"][0]
        self.assertEqual(a["delivered"], 4)
        self.assertEqual(len(a["deliveries"]), 1)

    def test_concurrent_bookings_all_accepted_or_consistent(self):
        wide = opening_3node(sid="wide", periods=[1, 2, 3, 4],
                             caps={
                                 "source_caps": {str(p): {"S": 1000}
                                                 for p in range(1, 5)},
                                 "pipe_caps": {str(p): {"p0": 1000, "p1": 1000}
                                               for p in range(1, 5)}})
        self.svc.open_session(wide)
        outcomes = []
        lock = threading.Lock()

        def worker(i):
            try:
                self.svc.add_reservation("wide", {"id": "B%02d" % i, "node": "D",
                                                  "first_period": 1,
                                                  "last_period": 4, "total": 1})
                with lock:
                    outcomes.append(("ok", i))
            except ServiceError as exc:
                with lock:
                    outcomes.append(("rej", exc.code, i))

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(20)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sum(1 for o in outcomes if o[0] == "ok"), 20)
        snap = self.svc.session_snapshot("wide")
        self.assertEqual(len(snap["reservations"]), 20)


class DispatchPersistenceTests(unittest.TestCase):
    def test_restart_resumes_held_sheet_and_receipts(self):
        with tempfile.TemporaryDirectory() as tmp:
            maint = MaintenanceService(state_path=os.path.join(tmp, "m.json"))
            maint.register_network(network_3node())
            dp = os.path.join(tmp, "d.json")
            svc = DispatchService(maintenance=maint, state_path=dp)
            svc.open_session(opening_3node(
                reservoirs=[{"node": "X", "capacity": 10, "initial": 2}]))
            svc.add_reservation("s1", {"id": "A", "node": "D",
                                       "first_period": 1, "last_period": 2,
                                       "total": 6})
            first = svc.claim_sheet("s1")
            svc.confirm_sheet("s1", first["sheet"]["id"])
            held = svc.claim_sheet("s1")  # leave this one held across restart

            # Simulate process restart: fresh services read both JSON files.
            maint2 = MaintenanceService(state_path=os.path.join(tmp, "m.json"))
            svc2 = DispatchService(maintenance=maint2, state_path=dp)
            snap = svc2.session_snapshot("s1")
            self.assertEqual(snap["cursor"], 1)
            self.assertIsNotNone(snap["held_sheet"])
            self.assertEqual(snap["held_sheet"]["id"], held["sheet"]["id"])
            self.assertEqual(len(snap["receipts"]), 1)

            # The held sheet can still be confirmed after restart.
            out = svc2.confirm_sheet("s1", held["sheet"]["id"])
            self.assertEqual(out["receipt"]["sheet_id"], held["sheet"]["id"])
            # Historical receipt of the first sheet is queryable by its id.
            old = svc2.get_receipt("s1", first["sheet"]["id"])
            self.assertEqual(old["receipt"]["sheet_id"], first["sheet"]["id"])
            self.assertEqual(old["receipt"]["period"], 1)

            # And a withdrawn sheet from a later cycle stays dead.
            cl = svc2.claim_sheet("s1")
            svc2.withdraw_sheet("s1", cl["sheet"]["id"])
            svc3 = DispatchService(maintenance=maint2, state_path=dp)
            with self.assertRaises(ServiceError) as ctx:
                svc3.confirm_sheet("s1", cl["sheet"]["id"])
            self.assertEqual(ctx.exception.code, "sheet_withdrawn")

            # The state file is valid JSON with the expected version.
            with open(dp, encoding="utf-8") as handle:
                blob = json.load(handle)
            self.assertEqual(blob["version"], 1)
            self.assertIn("s1", blob["sessions"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
