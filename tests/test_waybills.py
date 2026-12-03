"""Service-level tests for cross-site tanker waybills.

They use ``DispatchService`` plus the in-process tanker simulator through
``LocalTransferGateway``.  HTTP, independent restarts and lost responses over
the wire are covered in ``tests/test_waybills_http.py``.
"""

import json
import os
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from irrigation.dispatch import DispatchService
from irrigation.maintenance import MaintenanceService
from irrigation.service import ServiceError
from irrigation.transfer_sim import (TransferSimulator, LocalTransferGateway,
                                     ResponseLost)
from irrigation.waybills import TransferWaybillService


def network(nid="park"):
    return {
        "id": nid,
        "nodes": ["S", "X"],
        "sources": [{"id": "S", "supply": 10}],
        "demands": [],
        "pipes": [
            {"id": "p0", "from": "S", "to": "X", "capacity": 10},
        ],
        "valves": [],
        "configurations": [{"id": "c1", "positions": {}}],
    }


def opening(sid, initial, capacity=20, periods=(1, 2)):
    return {
        "id": sid,
        "network_id": "park",
        "periods": list(periods),
        "source_caps": {str(p): {"S": 5} for p in periods},
        "pipe_caps": {str(p): {"p0": 5} for p in periods},
        "reservoirs": [{"node": "X", "capacity": capacity, "initial": initial}],
    }


def waybill(wid, amount, src="A", dst="B"):
    return {"id": wid, "amount": amount,
            "source": {"session": src, "reservoir": "X"},
            "destination": {"session": dst, "reservoir": "X"}}


class WaybillServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.maint_path = os.path.join(self.tmp.name, "m.json")
        self.dispatch_path = os.path.join(self.tmp.name, "d.json")
        self.maint = MaintenanceService(state_path=self.maint_path)
        self.maint.register_network(network())
        self.dispatch = DispatchService(maintenance=self.maint,
                                        state_path=self.dispatch_path)
        self.dispatch.open_session(opening("A", 12, 20))
        self.dispatch.open_session(opening("B", 0, 10))
        self.sim = TransferSimulator()
        self.svc = TransferWaybillService(self.dispatch,
                                          LocalTransferGateway(self.sim))

    # ------------------------------------------------------------ admission
    def test_admission_withdraws_water_from_source_pool(self):
        out = self.svc.create(waybill("W1", 5))
        self.assertEqual(out["status"], "admitted")
        # The water left A's pool at admission and is not at B yet.
        self.assertEqual(self.dispatch.sessions["A"]["stocks"]["X"], 7)
        self.assertEqual(self.dispatch.sessions["B"]["stocks"]["X"], 0)
        self.assertEqual(out["stocks"]["source"]["stock"], 7)
        self.assertEqual(out["stocks"]["destination"]["stock"], 0)
        # Admission does not dispatch the truck yet.
        with self.assertRaises(Exception):
            self.sim.get("W1")

    def test_source_must_hold_enough(self):
        with self.assertRaises(ServiceError) as ctx:
            self.svc.create(waybill("W-big", 13))
        self.assertEqual(ctx.exception.code, "insufficient_stock")
        self.assertEqual(self.dispatch.sessions["A"]["stocks"]["X"], 12)

    def test_source_with_held_sheet_refused(self):
        self.dispatch.add_reservation("A", {"id": "R", "node": "X",
                                            "first_period": 1,
                                            "last_period": 2, "total": 2})
        self.dispatch.claim_sheet("A")
        with self.assertRaises(ServiceError) as ctx:
            self.svc.create(waybill("W1", 5))
        self.assertEqual(ctx.exception.code, "source_sheet_held")
        self.assertEqual(self.dispatch.sessions["A"]["stocks"]["X"], 12)

    def test_source_must_still_serve_its_reservations(self):
        # A booking of 20 needs all 12 pool units plus both 5-unit periods of
        # source supply.  Loading 3 would leave only 9 and make the last 3
        # unservable, so it is refused.
        self.dispatch.add_reservation("A", {"id": "R", "node": "X",
                                            "first_period": 1,
                                            "last_period": 2, "total": 20})
        with self.assertRaises(ServiceError) as ctx:
            self.svc.create(waybill("W1", 3))
        self.assertEqual(ctx.exception.code, "source_reservations_unservable")
        # A smaller batch that still leaves enough water is accepted.
        self.svc.create(waybill("W2", 2))
        self.assertEqual(self.dispatch.sessions["A"]["stocks"]["X"], 10)

    def test_idempotent_create_and_conflict(self):
        first = self.svc.create(waybill("W1", 5))
        again = self.svc.create(waybill("W1", 5))
        self.assertEqual(again["id"], first["id"])
        self.assertTrue(again.get("idempotent"))
        self.assertEqual(self.dispatch.sessions["A"]["stocks"]["X"], 7)
        with self.assertRaises(ServiceError) as ctx:
            self.svc.create(waybill("W1", 6))
        self.assertEqual(ctx.exception.code, "waybill_conflict")
        self.assertEqual(self.dispatch.sessions["A"]["stocks"]["X"], 7)
        with self.assertRaises(ServiceError) as ctx:
            self.svc.create(waybill("W1", 5, src="B", dst="A"))
        self.assertEqual(ctx.exception.code, "waybill_conflict")

    def test_bad_payloads(self):
        for payload, code in (
                ({"id": "x", "amount": 0,
                  "source": {"session": "A", "reservoir": "X"},
                  "destination": {"session": "B", "reservoir": "X"}},
                 "bad_amount"),
                ({"id": "x", "amount": 2,
                  "source": {"session": "A", "reservoir": "X"},
                  "destination": {"session": "A", "reservoir": "X"}},
                 "bad_waybill"),
                ({"id": "x", "amount": 2,
                  "source": {"session": "A", "reservoir": "Q"},
                  "destination": {"session": "B", "reservoir": "X"}},
                 "unknown_reservoir"),
                ({"id": "x", "amount": 2,
                  "source": {"session": "nope", "reservoir": "X"},
                  "destination": {"session": "B", "reservoir": "X"}},
                 "session_not_found"),
        ):
            with self.assertRaises(ServiceError) as ctx:
                self.svc.create(payload)
            self.assertEqual(ctx.exception.code, code, payload)

    # -------------------------------------------------------------- loading
    def test_pickup_then_deliver_then_receive(self):
        self.svc.create(waybill("W1", 5))
        out = self.svc.pickup("W1")
        self.assertEqual(out["status"], "in_transit")
        self.assertEqual(out["phase"], "arrival")
        out = self.svc.deliver("W1")
        self.assertEqual(out["status"], "arrived_pending_receive")
        # Arrived but not booked: still no water in the destination pool.
        self.assertEqual(self.dispatch.sessions["B"]["stocks"]["X"], 0)
        out = self.svc.receive("W1")
        self.assertEqual(out["status"], "received")
        self.assertEqual(self.dispatch.sessions["B"]["stocks"]["X"], 5)
        self.assertEqual(out["result"]["stocks"]["destination"]["stock"], 5)
        # Repeating the books returns the original result.
        again = self.svc.receive("W1")
        self.assertEqual(again["status"], "received")
        self.assertTrue(again.get("idempotent"))
        self.assertEqual(self.dispatch.sessions["B"]["stocks"]["X"], 5)
        self.assertEqual(out["result"], again["result"])

    def test_batch_is_usable_only_after_receive(self):
        self.svc.create(waybill("W1", 5))
        self.svc.pickup("W1")
        self.svc.deliver("W1")
        # While the pool is still empty, B can serve at most 5 per period
        # from S; a period-1 booking of 5 plus another 1 does not fit.
        self.dispatch.add_reservation("B", {"id": "RB1", "node": "X",
                                            "first_period": 1,
                                            "last_period": 1, "total": 5})
        with self.assertRaises(ServiceError) as ctx:
            self.dispatch.add_reservation("B", {"id": "RB2", "node": "X",
                                                "first_period": 1,
                                                "last_period": 1,
                                                "total": 1})
        self.assertEqual(ctx.exception.code, "reservation_infeasible")
        # Receiving the cargo makes the same booking feasible.
        self.svc.receive("W1")
        self.assertEqual(self.dispatch.sessions["B"]["stocks"]["X"], 5)
        self.dispatch.add_reservation("B", {"id": "RB2", "node": "X",
                                            "first_period": 1,
                                            "last_period": 1, "total": 1})
        sheet = self.dispatch.claim_sheet("B")["sheet"]
        self.assertEqual(sheet["deliveries"], {"RB1": 5, "RB2": 1})

    def test_receive_waits_for_capacity_and_held_sheet(self):
        # Destination pool capacity 10, already holding 8: only 2 free.
        self.svc.create(waybill("W1", 5))
        self.svc.pickup("W1")
        self.svc.deliver("W1")
        self.dispatch.sessions["B"]["stocks"]["X"] = 8
        with self.assertRaises(ServiceError) as ctx:
            self.svc.receive("W1")
        self.assertEqual(ctx.exception.code, "insufficient_capacity")
        self.assertEqual(self.svc.get("W1")["status"], "arrived_pending_receive")
        self.assertEqual(self.dispatch.sessions["B"]["stocks"]["X"], 8)

        # A held sheet at the destination also blocks booking.
        self.dispatch.sessions["B"]["stocks"]["X"] = 0
        self.dispatch.add_reservation("B", {"id": "RB", "node": "X",
                                            "first_period": 1,
                                            "last_period": 2, "total": 2})
        self.dispatch.claim_sheet("B")
        with self.assertRaises(ServiceError) as ctx:
            self.svc.receive("W1")
        self.assertEqual(ctx.exception.code, "receive_sheet_held")
        self.assertEqual(self.svc.get("W1")["status"], "arrived_pending_receive")

        # Once the sheet is confirmed, the same waybill id receives.
        self.dispatch.confirm_sheet("B", self.dispatch._held(
            self.dispatch.sessions["B"])["id"])
        out = self.svc.receive("W1")
        self.assertEqual(out["status"], "received")
        self.assertEqual(self.dispatch.sessions["B"]["stocks"]["X"], 5)

    def test_return_path_books_only_the_source_pool(self):
        self.svc.create(waybill("W1", 4))
        self.svc.pickup("W1")
        out = self.svc.return_to_source("W1")
        self.assertEqual(out["status"], "returning")
        self.assertEqual(self.dispatch.sessions["A"]["stocks"]["X"], 8)
        self.assertEqual(self.dispatch.sessions["B"]["stocks"]["X"], 0)
        # A returned waybill cannot be received at the destination.
        with self.assertRaises(ServiceError) as ctx:
            self.svc.receive("W1")
        self.assertEqual(ctx.exception.code, "waybill_not_ready")
        out = self.svc.receive_return("W1")
        self.assertEqual(out["status"], "returned")
        self.assertEqual(self.dispatch.sessions["A"]["stocks"]["X"], 12)
        self.assertEqual(self.dispatch.sessions["B"]["stocks"]["X"], 0)
        self.assertTrue(out["result"]["stocks"]["source"]["stock"] == 12)

    def test_moves_require_load_first_and_are_terminal(self):
        self.svc.create(waybill("W1", 4))
        with self.assertRaises(ServiceError) as ctx:
            self.svc.deliver("W1")
        self.assertEqual(ctx.exception.code, "waybill_not_in_transit")
        self.svc.pickup("W1")
        self.svc.deliver("W1")
        with self.assertRaises(ServiceError) as ctx:
            self.svc.return_to_source("W1")
        self.assertEqual(ctx.exception.code, "waybill_not_in_transit")
        with self.assertRaises(ServiceError) as ctx:
            self.svc.pickup("W1")
        self.assertEqual(ctx.exception.code, "waybill_not_loadable")

    # ------------------------------------------------------ lost responses
    def test_lost_pickup_response_withholds_water_until_sync(self):
        self.sim.schedule_loss("pickup")
        out = self.svc.create(waybill("W1", 5))
        # Creating does not dispatch the tanker, so nothing was called yet.
        self.assertEqual(out["status"], "admitted")
        with self.assertRaises(ServiceError) as ctx:
            self.svc.pickup("W1")
        self.assertEqual(ctx.exception.status, 502)
        self.assertEqual(ctx.exception.code, "tanker_unreachable")
        # The tanker end did load it, but the service must not guess.
        self.assertEqual(self.sim.get("W1")["state"], "loaded")
        snap = self.svc.get("W1")
        self.assertEqual(snap["status"], "admitted")
        self.assertTrue(snap["tanker_unknown"])
        # The water stays out of both pools; another batch cannot replace it.
        self.assertEqual(self.dispatch.sessions["A"]["stocks"]["X"], 7)
        self.assertEqual(self.dispatch.sessions["B"]["stocks"]["X"], 0)
        self.svc.sync("W1")
        self.assertEqual(self.svc.get("W1")["status"], "in_transit")
        self.assertFalse(self.svc.get("W1")["tanker_unknown"])

    def test_lost_deliver_response(self):
        self.svc.create(waybill("W1", 5))
        self.svc.pickup("W1")
        self.sim.schedule_loss("deliver")
        with self.assertRaises(ServiceError) as ctx:
            self.svc.deliver("W1")
        self.assertEqual(ctx.exception.code, "tanker_unreachable")
        self.assertEqual(self.svc.get("W1")["status"], "in_transit")
        self.assertEqual(self.dispatch.sessions["B"]["stocks"]["X"], 0)
        out = self.svc.sync("W1")["waybills"][0]
        self.assertEqual(out["status"], "arrived_pending_receive")
        self.assertEqual(self.svc.receive("W1")["status"], "received")

    def test_unreachable_tanker_changes_nothing(self):
        class Down:
            def __getattr__(self, name):
                def boom(*args, **kwargs):
                    raise OSError("connection refused")
                return boom

        svc = TransferWaybillService(self.dispatch, Down())
        svc.create(waybill("W1", 5))
        with self.assertRaises(ServiceError) as ctx:
            svc.pickup("W1")
        self.assertEqual(ctx.exception.code, "tanker_unreachable")
        self.assertEqual(self.dispatch.sessions["A"]["stocks"]["X"], 7)
        with self.assertRaises(ServiceError) as ctx:
            svc.sync()
        self.assertEqual(ctx.exception.code, "tanker_unreachable")
        self.assertEqual(svc.get("W1")["status"], "admitted")
        self.assertEqual(self.dispatch.sessions["A"]["stocks"]["X"], 7)

    # ----------------------------------------------------------- concurrency
    def test_concurrent_create_serializes_to_one_batch(self):
        results = []
        errors = []
        barrier = threading.Barrier(8)

        def worker():
            barrier.wait()
            try:
                results.append(self.svc.create(waybill("W1", 5)))
            except ServiceError as exc:
                errors.append(exc.code)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 8)
        self.assertEqual(self.dispatch.sessions["A"]["stocks"]["X"], 7)
        self.assertEqual(len(results), 8)
        self.assertEqual(self.svc.get("W1")["amount"], 5)

    def test_waybill_water_blocks_a_source_reservation(self):
        # A booking that needs the pool and is confirmed before the load
        # blocks the waybill; once the trip is under way its water cannot
        # serve the booking, and the booking is still enforced.
        self.dispatch.add_reservation("A", {"id": "R", "node": "X",
                                            "first_period": 1,
                                            "last_period": 2, "total": 20})
        with self.assertRaises(ServiceError) as ctx:
            self.svc.create(waybill("W1", 3))
        self.assertEqual(ctx.exception.code, "source_reservations_unservable")
        self.svc.create(waybill("W2", 2))
        self.assertEqual(self.dispatch.sessions["A"]["stocks"]["X"], 10)
        # The remaining 10 still let the booking finish (S adds 5+5).
        self.svc.pickup("W2")
        sheet = self.dispatch.claim_sheet("A")["sheet"]
        receipt = self.dispatch.confirm_sheet("A", sheet["id"])["receipt"]
        self.assertEqual(sum(receipt["deliveries"].values()), 15)
        self.assertEqual(receipt["end_storage"]["X"], 0)
        # W2's 2 units stay on the truck until it is received.
        self.assertEqual(self.svc.get("W2")["status"], "in_transit")

    def test_waybill_shares_lock_with_claiming(self):
        # A booking cancellation while a waybill is loading cannot see the
        # in-transit water; the waybill's admission is in the serial order.
        self.svc.create(waybill("W1", 5))
        self.dispatch.add_reservation("A", {"id": "R", "node": "X",
                                            "first_period": 1,
                                            "last_period": 2, "total": 4})
        # The pool has 7 and S adds up to 5/period, so this sheet is fine.
        sheet = self.dispatch.claim_sheet("A")["sheet"]
        self.assertEqual(self.dispatch.sessions["A"]["stocks"]["X"], 7)
        self.dispatch.confirm_sheet("A", sheet["id"])
        self.assertEqual(self.dispatch.sessions["A"]["stocks"]["X"],
                         sheet["end_storage"]["X"])

    def test_concurrent_admission_is_serializable(self):
        # Bookings and waybill loads compete for the same pool.  Whatever the
        # interleaving, the final stock plus in-transit loads must account for
        # every accepted operation exactly once.
        outcomes = []
        lock = threading.Lock()
        barrier = threading.Barrier(10)

        def loader(i):
            barrier.wait()
            try:
                self.svc.create(waybill("W%02d" % i, 1, dst="B"))
                with lock:
                    outcomes.append(("load", i))
            except ServiceError as exc:
                with lock:
                    outcomes.append(("load-rej", exc.code, i))

        def booker(i):
            barrier.wait()
            try:
                self.dispatch.add_reservation(
                    "A", {"id": "R%02d" % i, "node": "X",
                          "first_period": 1, "last_period": 2, "total": 1})
                with lock:
                    outcomes.append(("book", i))
            except ServiceError as exc:
                with lock:
                    outcomes.append(("book-rej", exc.code, i))

        threads = [threading.Thread(target=loader, args=(i,)) for i in range(5)] \
            + [threading.Thread(target=booker, args=(i,)) for i in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        loads = [o for o in outcomes if o[0] == "load"]
        books = [o for o in outcomes if o[0] == "book"]
        stock = self.dispatch.sessions["A"]["stocks"]["X"]
        # Stock is either untouched at 12 (nothing happened) or exactly the
        # number of admitted loads below it; bookings may consume pool water
        # only through a sheet, which is not claimed here.
        self.assertEqual(stock, 12 - len(loads))
        self.assertEqual(len(books), 5)
        for wid in [self.svc.waybills[w]["id"] for w in self.svc.waybills]:
            self.assertEqual(self.svc.get(wid)["status"], "admitted")

    def test_concurrent_receive_books_once(self):
        self.svc.create(waybill("W1", 5))
        self.svc.pickup("W1")
        self.svc.deliver("W1")
        results = []
        errors = []
        barrier = threading.Barrier(8)

        def worker():
            barrier.wait()
            try:
                results.append(self.svc.receive("W1"))
            except ServiceError as exc:
                errors.append(exc.code)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(self.dispatch.sessions["B"]["stocks"]["X"], 5)
        self.assertEqual(len([r for r in results if not r.get("idempotent")]),
                         1)

    # ---------------------------------------------------------- persistence
    def test_restart_keeps_the_same_batch(self):
        self.svc.create(waybill("W1", 5))
        self.svc.pickup("W1")
        # Fresh dispatch service (and waybill view) from the same JSON file.
        maint2 = MaintenanceService(state_path=self.maint_path)
        dispatch2 = DispatchService(maintenance=maint2,
                                    state_path=self.dispatch_path)
        svc2 = TransferWaybillService(dispatch2, LocalTransferGateway(self.sim))
        snap = svc2.get("W1")
        self.assertEqual(snap["status"], "in_transit")
        again = svc2.create(waybill("W1", 5))
        self.assertTrue(again["idempotent"])
        self.assertEqual(dispatch2.sessions["A"]["stocks"]["X"], 7)
        self.assertEqual(svc2.deliver("W1")["status"],
                         "arrived_pending_receive")
        self.assertEqual(svc2.receive("W1")["status"], "received")
        self.assertEqual(dispatch2.sessions["B"]["stocks"]["X"], 5)
        with open(self.dispatch_path, encoding="utf-8") as handle:
            blob = json.load(handle)
        self.assertIn("W1", blob["waybills_section"]["waybills"])

    def test_old_sheets_and_receipts_still_queryable(self):
        self.dispatch.add_reservation("B", {"id": "RB", "node": "X",
                                            "first_period": 1,
                                            "last_period": 1, "total": 1})
        sheet = self.dispatch.claim_sheet("B")["sheet"]
        self.dispatch.confirm_sheet("B", sheet["id"])
        self.svc.create(waybill("W1", 5))
        self.dispatch.sessions["B"]["stocks"]["X"] = 8
        receipt = self.dispatch.get_receipt("B", sheet["id"])
        self.assertEqual(receipt["receipt"]["sheet_id"], sheet["id"])
        self.assertEqual(self.dispatch.get_sheet("B", sheet["id"])["status"],
                         "executed")


if __name__ == "__main__":
    unittest.main(verbosity=2)
