"""HTTP-level tests for the simulated irrigation shift workflow.

Drives the new /sessions surface over real HTTP (ThreadingHTTPServer),
including the claim/confirm/withdraw lifecycle, the held-sheet cancellation
guard, idempotent receipts, alias routes, concurrent confirmation, and a
process-style restart that reloads both the maintenance and dispatch JSON
state files.  The original settlement and maintenance endpoints stay live.
"""

import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from irrigation.service import HttpGateway, LocalGateway
from irrigation.web import ServiceServer, SimulatorServer


def call(base, method, path, payload=None, timeout=10):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    request = urllib.request.Request(
        base + path, data=data, method=method,
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


PARK_NETWORK = {
    "id": "park-demo",
    "nodes": ["S", "X", "M", "D"],
    "sources": [{"id": "S", "supply": 10}],
    "demands": [{"id": "D", "demand": 0}],
    "pipes": [
        {"id": "p0", "from": "S", "to": "X", "capacity": 10},
        {"id": "p1", "from": "X", "to": "D", "capacity": 10},
        {"id": "pA", "from": "X", "to": "M", "capacity": 5, "valve": "rA"},
        {"id": "pB", "from": "X", "to": "M", "capacity": 5, "valve": "rB"},
        {"id": "vAp", "from": "M", "to": "D", "capacity": 5, "valve": "vA"},
        {"id": "vBp", "from": "M", "to": "D", "capacity": 5, "valve": "vB"},
    ],
    "valves": [
        {"id": "rA", "pipe": "pA", "remote": True, "readable": True},
        {"id": "rB", "pipe": "pB", "remote": True, "readable": True},
        {"id": "vA", "pipe": "vAp", "remote": False, "readable": True},
        {"id": "vB", "pipe": "vBp", "remote": False, "readable": True},
    ],
    "configurations": [
        {"id": "world-A", "positions": {"rA": "open", "rB": "closed",
                                        "vA": "closed", "vB": "open"}},
        {"id": "world-B", "positions": {"rA": "closed", "rB": "open",
                                        "vA": "open", "vB": "closed"}},
    ],
    "actual_configuration": "world-A",
}

SHIFT_OPENING = {
    "id": "http-shift",
    "network_id": "park-demo",
    "periods": [1, 2, 3, 4],
    "source_caps": {
        "1": {"S": 10}, "2": {"S": 0}, "3": {"S": 8}, "4": {"S": 6}},
    "pipe_caps": {
        "1": {"p0": 10, "p1": 6, "pA": 5, "pB": 0, "vAp": 5, "vBp": 5},
        "2": {"p0": 0, "p1": 4, "pA": 5, "pB": 5, "vAp": 5, "vBp": 5},
        "3": {"p0": 8, "p1": 10, "pA": 5, "pB": 5, "vAp": 5, "vBp": 5},
        "4": {"p0": 6, "p1": 10, "pA": 5, "pB": 5, "vAp": 5, "vBp": 5}},
    "reservoirs": [
        {"node": "X", "capacity": 20, "initial": 4},
        {"node": "M", "capacity": 10, "initial": 0}],
}

BOOKINGS = [
    {"id": "R1", "node": "D", "first_period": 1, "last_period": 3, "total": 10},
    {"id": "R2", "node": "D", "first_period": 2, "last_period": 4, "total": 6},
    {"id": "R3", "node": "M", "first_period": 1, "last_period": 1, "total": 3},
    {"id": "R4", "node": "X", "first_period": 2, "last_period": 2, "total": 2},
    {"id": "R5", "node": "D", "first_period": 4, "last_period": 4, "total": 5},
]


class DispatchHttpTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.state_path = os.path.join(cls.tmp.name, "maintenance.json")
        cls.dispatch_path = os.path.join(cls.tmp.name, "dispatch.json")
        cls.sim = SimulatorServer(port=0).start()
        cls.server = ServiceServer(
            HttpGateway(cls.sim.base_url), port=0,
            maintenance_state_path=cls.state_path,
            dispatch_state_path=cls.dispatch_path).start()
        cls.base = cls.server.base_url
        status, body = call(cls.base, "POST", "/networks", PARK_NETWORK)
        assert status == 201, body

    @classmethod
    def tearDownClass(cls):
        cls.server.stop()
        cls.sim.stop()
        cls.tmp.cleanup()

    def test_01_full_lifecycle_over_http(self):
        status, sess = call(self.base, "POST", "/sessions", SHIFT_OPENING)
        self.assertEqual(status, 201, sess)
        self.assertEqual(sess["status"], "running")
        self.assertEqual(sess["current_period"], 1)
        self.assertEqual(sess["stocks"], {"X": 4, "M": 0})
        self.assertIsNone(sess["held_sheet"])

        for booking in BOOKINGS:
            status, body = call(self.base, "POST",
                                "/sessions/http-shift/reservations", booking)
            self.assertEqual(status, 201, body)
            self.assertEqual(body["status"], "active")

        status, huge = call(self.base, "POST",
                            "/sessions/http-shift/reservations",
                            {"id": "NOPE", "node": "D", "first_period": 1,
                             "last_period": 4, "total": 10 ** 9})
        self.assertEqual(status, 409)
        self.assertEqual(huge["error"]["code"], "reservation_infeasible")

        # Claim the first sheet.  The response is flattened (top-level sheet
        # fields) and also carries the nested "sheet" envelope.
        status, sheet = call(self.base, "POST",
                             "/sessions/http-shift/sheets/claim", {})
        self.assertEqual(status, 201, sheet)
        self.assertEqual(sheet["id"], "sheet-0001")
        self.assertEqual(sheet["sheet"]["id"], "sheet-0001")
        self.assertEqual(sheet["period"], 1)
        for key in ("intakes", "flows", "deliveries", "end_storage"):
            self.assertIn(key, sheet)
        self.assertEqual(set(sheet["intakes"]), {"S"})
        self.assertEqual(set(sheet["flows"]),
                         {"p0", "p1", "pA", "pB", "vAp", "vBp"})
        self.assertEqual(set(sheet["end_storage"]), {"X", "M"})

        # One valid sheet per period.
        status, dup = call(self.base, "POST",
                           "/sessions/http-shift/sheets/claim", {})
        self.assertEqual(status, 409)
        self.assertEqual(dup["error"]["code"], "sheet_already_held")

        # The held sheet feeds at least one reservation; cancelling it must
        # ask for withdrawal first.
        fed = next(iter(sheet["deliveries"]))
        status, blocked = call(
            self.base, "POST",
            "/sessions/http-shift/reservations/%s/cancel" % fed, {})
        self.assertEqual(status, 409)
        self.assertEqual(blocked["error"]["code"], "withdraw_sheet_required")
        self.assertEqual(blocked["error"]["details"]["sheet_id"], "sheet-0001")

        # Withdraw, then the withdrawn id cannot execute; cancellation works.
        status, wd = call(self.base, "POST",
                         "/sessions/http-shift/sheets/sheet-0001/withdraw", {})
        self.assertEqual(status, 200)
        self.assertEqual(wd["sheet"]["status"], "withdrawn")
        status, bad = call(self.base, "POST",
                          "/sessions/http-shift/sheets/sheet-0001/confirm", {})
        self.assertEqual(status, 409)
        self.assertEqual(bad["error"]["code"], "sheet_withdrawn")
        status, cancelled = call(
            self.base, "POST",
            "/sessions/http-shift/reservations/%s/cancel" % fed, {})
        self.assertEqual(status, 200)
        self.assertEqual(cancelled["status"], "canceled")
        self.assertEqual(cancelled["delivered"], 0)

        # Run the remaining four periods: a fresh period-1 sheet plus the
        # original periods 2..4.  Confirm the first executed sheet twice to
        # prove the original receipt is returned and the period does not move.
        receipt_ids = []
        first_executed = None
        for _ in range(4):
            status, claimed = call(
                self.base, "POST",
                "/sessions/http-shift/sheets/claim", {})
            self.assertEqual(status, 201, claimed)
            sid = claimed["id"]
            status, confirmed = call(
                self.base, "POST",
                "/sessions/http-shift/sheets/%s/confirm" % sid, {})
            self.assertEqual(status, 200, confirmed)
            self.assertFalse(confirmed["idempotent"])
            receipt_ids.append(sid)
            if first_executed is None:
                first_executed = sid
                original_receipt = confirmed["receipt"]
                status, repeat = call(
                    self.base, "POST",
                    "/sessions/http-shift/sheets/%s/confirm" % sid, {})
                self.assertEqual(status, 200)
                self.assertTrue(repeat["idempotent"])
                self.assertEqual(repeat["receipt"], original_receipt)
                # Historical receipt query by the original sheet number.
                status, got = call(
                    self.base, "GET",
                    "/sessions/http-shift/receipts/%s" % sid)
                self.assertEqual(status, 200)
                self.assertEqual(got["receipt"], original_receipt)

        self.assertEqual(receipt_ids, ["sheet-0002", "sheet-0003",
                                       "sheet-0004", "sheet-0005"])

        status, final = call(self.base, "GET", "/sessions/http-shift")
        self.assertEqual(status, 200)
        self.assertEqual(final["status"], "completed")
        self.assertEqual(final["cursor"], 4)
        self.assertIsNone(final["held_sheet"])
        by_id = {r["id"]: r for r in final["reservations"]}
        self.assertEqual(by_id[fed]["status"], "canceled")
        for rid, r in by_id.items():
            if rid == fed:
                continue
            self.assertEqual(r["status"], "fulfilled", rid)
            self.assertEqual(r["delivered"], r["total"])
            self.assertTrue(r["deliveries"])
        # All booked quantities balance against the receipts.
        total_delivered = sum(r["delivered"] for r in final["reservations"])
        _, receipts_body = call(self.base, "GET",
                                "/sessions/http-shift/receipts")
        receipt_total = sum(
            sum(rc["deliveries"].values()) for rc in receipts_body["receipts"])
        self.assertEqual(total_delivered, receipt_total)

        # Withdrawn sheet has no receipt but its sheet record is queryable.
        status, no_rc = call(self.base, "GET",
                             "/sessions/http-shift/receipts/sheet-0001")
        self.assertEqual(status, 404)
        self.assertEqual(no_rc["error"]["code"], "receipt_not_found")
        status, sheet_rec = call(self.base, "GET",
                                 "/sessions/http-shift/sheets/sheet-0001")
        self.assertEqual(status, 200)
        self.assertEqual(sheet_rec["status"], "withdrawn")

        # Alias prefixes and the network-scoped listing both expose the session.
        status, shifts = call(self.base, "GET", "/shifts")
        self.assertEqual(status, 200)
        self.assertIn("http-shift", [s["id"] for s in shifts["sessions"]])
        status, scoped = call(
            self.base, "GET", "/networks/park-demo/dispatch-sessions")
        self.assertEqual(status, 200)
        self.assertIn("http-shift", [s["id"] for s in scoped["sessions"]])

        # Unknown session / reservation / sheet are proper 404s.
        self.assertEqual(call(self.base, "GET", "/sessions/nope")[0], 404)
        self.assertEqual(call(self.base, "GET",
                             "/sessions/http-shift/reservations/NOPE")[0], 404)
        self.assertEqual(call(self.base, "GET",
                             "/sessions/http-shift/sheets/zzz")[0], 404)

        # The original estimation and maintenance entries still work.
        status, window = call(self.base, "POST", "/windows", {
            "id": "dispatch-coexist-window",
            "plots": [{"id": "甲", "cap": 4}, {"id": "乙", "cap": 4}],
            "records": [{"plots": ["甲", "乙"], "reading": 4}]})
        self.assertEqual(status, 201, window)
        status, net = call(self.base, "GET", "/networks/park-demo")
        self.assertEqual(status, 200)
        self.assertEqual(net["id"], "park-demo")

    def test_02_concurrent_confirm_over_http(self):
        opening = dict(SHIFT_OPENING, id="conc-shift",
                       periods=[1],
                       source_caps={"1": {"S": 10}},
                       pipe_caps={"1": {"p0": 10, "p1": 10, "pA": 5,
                                        "pB": 5, "vAp": 5, "vBp": 5}},
                       reservoirs=[])
        status, _ = call(self.base, "POST", "/sessions", opening)
        self.assertEqual(status, 201)
        status, _ = call(self.base, "POST",
                         "/sessions/conc-shift/reservations",
                         {"id": "C1", "node": "D", "first_period": 1,
                          "last_period": 1, "total": 3})
        self.assertEqual(status, 201)
        status, claimed = call(self.base, "POST",
                              "/sessions/conc-shift/sheets/claim", {})
        self.assertEqual(status, 201)
        sheet_id = claimed["id"]

        responses = []
        barrier = threading.Barrier(8)

        def confirm():
            barrier.wait()
            responses.append(call(
                self.base, "POST",
                "/sessions/conc-shift/sheets/%s/confirm" % sheet_id, {}))

        threads = [threading.Thread(target=confirm) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertTrue(all(status == 200 for status, _ in responses))
        receipts = [body["receipt"] for _, body in responses]
        self.assertTrue(all(r == receipts[0] for r in receipts))
        self.assertEqual(sum(1 for _, b in responses if not b["idempotent"]), 1)
        status, snap = call(self.base, "GET", "/sessions/conc-shift")
        self.assertEqual(snap["cursor"], 1)
        self.assertEqual(snap["status"], "completed")
        self.assertEqual(len(snap["receipts"]), 1)
        self.assertEqual(snap["reservations"][0]["delivered"], 3)

    def test_03_delete_aliases_and_network_filter(self):
        caps = {p: {"p0": 5, "p1": 5, "pA": 5, "pB": 5,
                    "vAp": 5, "vBp": 5} for p in ("1", "2")}
        opening = dict(SHIFT_OPENING, id="delete-shift", periods=[1, 2],
                       source_caps={"1": {"S": 5}, "2": {"S": 5}},
                       pipe_caps=caps, reservoirs=[])
        status, _ = call(self.base, "POST", "/sessions", opening)
        self.assertEqual(status, 201)
        status, _ = call(self.base, "POST",
                         "/sessions/delete-shift/reservations",
                         {"id": "D1", "node": "D", "first_period": 1,
                          "last_period": 2, "total": 2})
        self.assertEqual(status, 201)
        status, claimed = call(self.base, "POST",
                               "/sessions/delete-shift/sheets/claim", {})
        self.assertEqual(status, 201)
        sheet_id = claimed["id"]

        # DELETE on the reservation is subject to the same held-sheet guard.
        status, blocked = call(
            self.base, "DELETE",
            "/sessions/delete-shift/reservations/D1")
        self.assertEqual(status, 409)
        self.assertEqual(blocked["error"]["code"], "withdraw_sheet_required")

        # DELETE on the sheet withdraws it; DELETE on the reservation then
        # cancels the remainder.
        status, wd = call(
            self.base, "DELETE",
            "/sessions/delete-shift/sheets/%s" % sheet_id)
        self.assertEqual(status, 200)
        self.assertEqual(wd["sheet"]["status"], "withdrawn")
        status, cancelled = call(
            self.base, "DELETE",
            "/sessions/delete-shift/reservations/D1")
        self.assertEqual(status, 200)
        self.assertEqual(cancelled["status"], "canceled")

        # The network_id query filter works on the list endpoint.
        status, mine = call(self.base, "GET",
                            "/sessions?network_id=park-demo")
        self.assertEqual(status, 200)
        self.assertIn("delete-shift", [s["id"] for s in mine["sessions"]])
        status, none = call(self.base, "GET",
                            "/sessions?network_id=does-not-exist")
        self.assertEqual(status, 200)
        self.assertEqual(none["sessions"], [])


class DispatchRestartHttpTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.state_path = os.path.join(cls.tmp.name, "maintenance.json")
        cls.dispatch_path = os.path.join(cls.tmp.name, "dispatch.json")
        cls.sim = SimulatorServer(port=0).start()
        cls.server = ServiceServer(
            HttpGateway(cls.sim.base_url), port=0,
            maintenance_state_path=cls.state_path,
            dispatch_state_path=cls.dispatch_path).start()
        cls.base = cls.server.base_url

    @classmethod
    def tearDownClass(cls):
        cls.server.stop()
        cls.sim.stop()
        cls.tmp.cleanup()

    def test_restart_resumes_held_sheet_and_receipts(self):
        network = dict(PARK_NETWORK, id="restart-park")
        status, body = call(self.base, "POST", "/networks", network)
        self.assertEqual(status, 201, body)
        opening = {
            "id": "restart-shift", "network_id": "restart-park",
            "periods": [1, 2],
            "source_caps": {"1": {"S": 10}, "2": {"S": 10}},
            "pipe_caps": {"1": {"p0": 10, "p1": 10, "pA": 5, "pB": 5,
                                "vAp": 5, "vBp": 5},
                          "2": {"p0": 10, "p1": 10, "pA": 5, "pB": 5,
                                "vAp": 5, "vBp": 5}},
            "reservoirs": [{"node": "X", "capacity": 10, "initial": 2}]}
        status, _ = call(self.base, "POST", "/sessions", opening)
        self.assertEqual(status, 201)
        status, _ = call(self.base, "POST",
                         "/sessions/restart-shift/reservations",
                         {"id": "A", "node": "D", "first_period": 1,
                          "last_period": 2, "total": 4})
        self.assertEqual(status, 201)

        status, first = call(self.base, "POST",
                             "/sessions/restart-shift/sheets/claim", {})
        self.assertEqual(status, 201)
        first_id = first["id"]
        status, _ = call(self.base, "POST",
                         "/sessions/restart-shift/sheets/%s/confirm" % first_id,
                         {})
        self.assertEqual(status, 200)

        status, held = call(self.base, "POST",
                            "/sessions/restart-shift/sheets/claim", {})
        self.assertEqual(status, 201)
        held_id = held["id"]
        self.assertEqual(held["status"], "held")

        # Restart the process-facing server: new ServiceServer instances read
        # the same atomic JSON state files.
        self.server.stop()
        new_server = ServiceServer(
            LocalGateway(self.sim.sim), port=0,
            maintenance_state_path=self.state_path,
            dispatch_state_path=self.dispatch_path).start()
        self.addCleanup(new_server.stop)
        self.server = new_server
        self.base = self.server.base_url

        status, snap = call(self.base, "GET", "/sessions/restart-shift")
        self.assertEqual(status, 200)
        self.assertEqual(snap["cursor"], 1)
        self.assertEqual(snap["held_sheet"]["id"], held_id)
        self.assertEqual(len(snap["receipts"]), 1)

        # The registered site topology survived in the maintenance file too.
        status, net = call(self.base, "GET", "/networks/restart-park")
        self.assertEqual(status, 200)
        self.assertEqual(net["id"], "restart-park")

        # Continue: execute the sheet that was held across the restart.
        status, out = call(
            self.base, "POST",
            "/sessions/restart-shift/sheets/%s/confirm" % held_id, {})
        self.assertEqual(status, 200, out)
        self.assertFalse(out["idempotent"])
        self.assertEqual(out["receipt"]["cursor_after"], 2)
        self.assertEqual(out["receipt"]["session_status"], "completed")

        # Historical receipt of the pre-restart sheet is reachable by its id.
        status, rc = call(self.base, "GET",
                          "/sessions/restart-shift/receipts/%s" % first_id)
        self.assertEqual(status, 200)
        self.assertEqual(rc["receipt"]["sheet_id"], first_id)
        self.assertEqual(rc["receipt"]["period"], 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
