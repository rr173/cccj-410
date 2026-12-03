"""HTTP-level tests for cross-site tanker waybills.

Real ``ThreadingHTTPServer`` instances: a service server and a separately
started tanker simulator, each with its own JSON state file.  Each test gets
a fresh pair so batches never collide.  Covers the waybill surface, a lost
pickup response, independent restarts of both processes, and the final
booking of the water into the pool.
"""

import json
import os
import sys
import tempfile
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from irrigation.payment_sim import PaymentSimulator
from irrigation.service import LocalGateway
from irrigation.transfer_sim import HttpTransferGateway
from irrigation.web import ServiceServer, TransferSimulatorServer

PARK = {
    "id": "park",
    "nodes": ["S", "X"],
    "sources": [{"id": "S", "supply": 10}],
    "demands": [],
    "pipes": [{"id": "p0", "from": "S", "to": "X", "capacity": 10}],
    "valves": [],
    "configurations": [{"id": "c1", "positions": {}}],
}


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


def opening(sid, initial, capacity, periods=(1, 2)):
    return {
        "id": sid, "network_id": "park", "periods": list(periods),
        "source_caps": {str(p): {"S": 5} for p in periods},
        "pipe_caps": {str(p): {"p0": 5} for p in periods},
        "reservoirs": [{"node": "X", "capacity": capacity, "initial": initial}]}


def waybill(wid="W1", amount=5, src="A", dst="B"):
    return {"id": wid, "amount": amount,
            "source": {"session": src, "reservoir": "X"},
            "destination": {"session": dst, "reservoir": "X"}}


class WaybillHttpBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.maint_path = os.path.join(self.tmp.name, "m.json")
        self.dispatch_path = os.path.join(self.tmp.name, "d.json")
        self.tanker_path = os.path.join(self.tmp.name, "t.json")
        self.tanker = TransferSimulatorServer(
            port=0, state_path=self.tanker_path).start()
        self.addCleanup(self._stop_tanker)
        self.server = self.make_server(self.tanker.base_url)
        self.addCleanup(self._stop_server)
        self.base = self.server.base_url
        self.tbase = self.tanker.base_url
        status, body = call(self.base, "POST", "/networks", PARK)
        self.assertEqual(status, 201, body)
        for sid, initial, capacity in (("A", 12, 20), ("B", 0, 10)):
            status, body = call(self.base, "POST", "/sessions",
                                opening(sid, initial, capacity))
            self.assertEqual(status, 201, body)

    def make_server(self, tanker_url):
        return ServiceServer(
            LocalGateway(PaymentSimulator()), port=0,
            maintenance_state_path=self.maint_path,
            dispatch_state_path=self.dispatch_path,
            transfer_gateway=HttpTransferGateway(tanker_url)).start()

    def restart_server(self, tanker_url=None):
        self._stop_server()
        self.server = self.make_server(tanker_url or self.tanker.base_url)
        self.addCleanup(self._stop_server)
        self.base = self.server.base_url

    def restart_tanker(self):
        self._stop_tanker()
        self.tanker = TransferSimulatorServer(
            port=0, state_path=self.tanker_path).start()
        self.addCleanup(self._stop_tanker)
        self.tbase = self.tanker.base_url

    def _stop_tanker(self):
        try:
            self.tanker.stop()
        except Exception:
            pass

    def _stop_server(self):
        try:
            self.server.stop()
        except Exception:
            pass

    def stocks(self, sid):
        return call(self.base, "GET", "/sessions/%s" % sid)[1]["stocks"]["X"]


class WaybillHttpTests(WaybillHttpBase):
    def test_full_lifecycle_over_http(self):
        status, body = call(self.base, "POST", "/waybills", waybill("W1", 5))
        self.assertEqual(status, 201, body)
        self.assertEqual(body["status"], "admitted")
        self.assertEqual(body["stocks"]["source"]["stock"], 7)
        self.assertEqual(body["stocks"]["destination"]["stock"], 0)
        status, listing = call(self.base, "GET", "/waybills?session=A")
        self.assertEqual([w["id"] for w in listing["waybills"]], ["W1"])
        status, listing = call(self.base, "GET", "/waybills?session=B")
        self.assertEqual([w["id"] for w in listing["waybills"]], ["W1"])

        status, body = call(self.base, "POST", "/waybills/W1/pickup", {})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["status"], "in_transit")

        status, body = call(self.base, "POST", "/waybills/W1/deliver", {})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["status"], "arrived_pending_receive")
        self.assertEqual(self.stocks("B"), 0)

        status, body = call(self.base, "POST", "/waybills/W1/receive", {})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["status"], "received")
        self.assertEqual(self.stocks("B"), 5)
        status, again = call(self.base, "POST", "/waybills/W1/receive", {})
        self.assertEqual(status, 200)
        self.assertTrue(again["idempotent"])
        self.assertEqual(again["result"], body["result"])
        self.assertEqual(self.stocks("B"), 5)

    def test_idempotent_create_conflict_and_bad_amount(self):
        status, one = call(self.base, "POST", "/waybills", waybill("W1", 5))
        self.assertEqual(status, 201, one)
        status, two = call(self.base, "POST", "/waybills", waybill("W1", 5))
        self.assertEqual(status, 201)
        self.assertTrue(two["idempotent"])
        self.assertEqual(self.stocks("A"), 7)
        status, err = call(self.base, "POST", "/waybills", waybill("W1", 7))
        self.assertEqual(status, 409)
        self.assertEqual(err["error"]["code"], "waybill_conflict")
        status, err = call(self.base, "POST", "/waybills", waybill("W0", 0))
        self.assertEqual(status, 422)
        self.assertEqual(err["error"]["code"], "bad_amount")

    def test_lost_pickup_response_then_sync_and_receive(self):
        status, _ = call(self.tbase, "POST", "/sim/schedule",
                         {"operation": "pickup"})
        self.assertEqual(status, 200)
        status, body = call(self.base, "POST", "/waybills", waybill("W1", 4))
        self.assertEqual(status, 201, body)
        status, err = call(self.base, "POST", "/waybills/W1/pickup", {})
        self.assertEqual(status, 502)
        self.assertEqual(err["error"]["code"], "tanker_unreachable")
        # The tanker end really did load it; the service did not guess.
        status, tanker_rec = call(self.tbase, "GET", "/transfers/W1")
        self.assertEqual(tanker_rec["state"], "loaded")
        status, snap = call(self.base, "GET", "/waybills/W1")
        self.assertEqual(snap["status"], "admitted")
        self.assertTrue(snap["tanker_unknown"])
        self.assertEqual(self.stocks("A"), 8)
        self.assertEqual(self.stocks("B"), 0)
        status, sync = call(self.base, "POST", "/waybills/sync", {"id": "W1"})
        self.assertEqual(status, 200)
        self.assertEqual(sync["waybills"][0]["status"], "in_transit")
        status, _ = call(self.base, "POST", "/waybills/W1/deliver", {})
        self.assertEqual(status, 200)
        status, _ = call(self.base, "POST", "/waybills/W1/receive", {})
        self.assertEqual(status, 200)
        self.assertEqual(self.stocks("B"), 4)

    def test_tanker_unreachable_and_water_withheld(self):
        dead = ServiceServer(
            LocalGateway(PaymentSimulator()), port=0,
            maintenance_state_path=os.path.join(self.tmp.name, "dead-m.json"),
            dispatch_state_path=os.path.join(self.tmp.name, "dead.json"),
            transfer_gateway=HttpTransferGateway("http://127.0.0.1:1")).start()
        self.addCleanup(dead.stop)
        status, body = call(dead.base_url, "POST", "/networks", PARK)
        self.assertEqual(status, 201, body)
        for sid, initial, capacity in (("A", 12, 20), ("B", 0, 10)):
            call(dead.base_url, "POST", "/sessions",
                 opening(sid, initial, capacity))
        status, _ = call(dead.base_url, "POST", "/waybills", waybill("W1", 5))
        self.assertEqual(status, 201)
        status, err = call(dead.base_url, "POST", "/waybills/W1/pickup", {})
        self.assertEqual(status, 502)
        self.assertEqual(err["error"]["code"], "tanker_unreachable")
        self.assertEqual(call(dead.base_url, "GET", "/sessions/A")[1]
                         ["stocks"]["X"], 7)
        status, err = call(dead.base_url, "POST", "/waybills/sync", {})
        self.assertEqual(status, 502)
        self.assertEqual(call(dead.base_url, "GET", "/waybills/W1")[1]
                         ["status"], "admitted")

    def test_return_path_over_http(self):
        status, _ = call(self.base, "POST", "/waybills", waybill("W1", 4))
        self.assertEqual(status, 201)
        status, _ = call(self.base, "POST", "/waybills/W1/pickup", {})
        self.assertEqual(status, 200)
        status, body = call(self.base, "POST", "/waybills/W1/return", {})
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "returning")
        status, err = call(self.base, "POST", "/waybills/W1/receive", {})
        self.assertEqual(status, 409)
        self.assertEqual(err["error"]["code"], "waybill_not_ready")
        status, body = call(self.base, "POST",
                            "/waybills/W1/receive-return", {})
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "returned")
        self.assertEqual(self.stocks("A"), 12)

    def test_receive_waits_for_capacity(self):
        call(self.base, "POST", "/sessions", opening("B-small", 9, 10))
        status, _ = call(self.base, "POST", "/waybills",
                         waybill("W1", 5, dst="B-small"))
        self.assertEqual(status, 201)
        call(self.base, "POST", "/waybills/W1/pickup", {})
        call(self.base, "POST", "/waybills/W1/deliver", {})
        status, err = call(self.base, "POST", "/waybills/W1/receive", {})
        self.assertEqual(status, 409)
        self.assertEqual(err["error"]["code"], "insufficient_capacity")
        status, snap = call(self.base, "GET", "/waybills/W1")
        self.assertEqual(snap["status"], "arrived_pending_receive")
        self.assertEqual(snap["receive_error"], "insufficient_capacity")
        self.assertEqual(call(self.base, "GET", "/sessions/B-small")[1]
                         ["stocks"]["X"], 9)


class WaybillRestartHttpTests(WaybillHttpBase):
    """Both ends restart independently; the same batch is resumed."""

    def test_restart_tanker_and_service_and_finish_the_same_batch(self):
        status, _ = call(self.base, "POST", "/waybills", waybill("W1", 5))
        self.assertEqual(status, 201)
        status, _ = call(self.base, "POST", "/waybills/W1/pickup", {})
        self.assertEqual(status, 200)

        self.restart_tanker()
        status, rec = call(self.tbase, "GET", "/transfers/W1")
        self.assertEqual(status, 200)
        self.assertEqual(rec["state"], "loaded")

        self.restart_server()
        status, snap = call(self.base, "GET", "/waybills/W1")
        self.assertEqual(status, 200)
        self.assertEqual(snap["status"], "in_transit")
        self.assertEqual(self.stocks("A"), 7)

        # Repeating the creation yields the original batch, not a new one.
        status, again = call(self.base, "POST", "/waybills", waybill("W1", 5))
        self.assertEqual(status, 201)
        self.assertTrue(again["idempotent"])
        self.assertEqual(self.stocks("A"), 7)
        status, err = call(self.base, "POST", "/waybills", waybill("W1", 9))
        self.assertEqual(status, 409)

        status, _ = call(self.base, "POST", "/waybills/W1/deliver", {})
        self.assertEqual(status, 200)
        status, _ = call(self.base, "POST", "/waybills/W1/receive", {})
        self.assertEqual(status, 200)
        self.assertEqual(self.stocks("B"), 5)

        # The old session surface is intact and queryable after restarts.
        status, sess = call(self.base, "GET", "/sessions/B")
        self.assertEqual(status, 200)
        self.assertEqual(sess["status"], "running")
        self.assertIn("X", sess["stocks"])

    def test_lost_pickup_survives_restart_and_is_synced(self):
        call(self.tbase, "POST", "/sim/schedule", {"operation": "pickup"})
        call(self.base, "POST", "/waybills", waybill("W1", 5))
        status, err = call(self.base, "POST", "/waybills/W1/pickup", {})
        self.assertEqual(status, 502)
        self.restart_server()
        status, snap = call(self.base, "GET", "/waybills/W1")
        self.assertEqual(snap["status"], "admitted")
        self.assertTrue(snap["tanker_unknown"])
        self.assertEqual(self.stocks("A"), 7)
        status, sync = call(self.base, "POST", "/waybills/sync", {})
        self.assertEqual(status, 200)
        self.assertEqual(sync["waybills"][0]["status"], "in_transit")
        self.assertEqual(self.stocks("A"), 7)


if __name__ == "__main__":
    unittest.main(verbosity=2)
