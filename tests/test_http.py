"""HTTP-level tests for the simulator and the service."""

import json
import os
import sys
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from irrigation.service import HttpGateway
from irrigation.web import ServiceServer, SimulatorServer


def call(base, method, path, payload=None):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    request = urllib.request.Request(
        base + path, data=data, method=method,
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


class HttpTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.sim = SimulatorServer(port=0).start()
        cls.svc_server = ServiceServer(HttpGateway(cls.sim.base_url), port=0).start()
        cls.svc = cls.svc_server.svc

    @classmethod
    def tearDownClass(cls):
        cls.svc_server.stop()
        cls.sim.stop()

    def setUp(self):
        # each test gets a private window
        self.wid = self.id().rsplit(".", 1)[-1]

    def test_full_flow_over_http(self):
        status, body = call(self.svc_server.base_url, "POST", "/windows", {
            "id": self.wid,
            "plots": [{"id": "甲", "cap": 4}, {"id": "乙", "cap": 4},
                      {"id": "丙", "cap": 4}],
            "records": [{"plots": ["甲", "乙"], "reading": 4},
                        {"plots": ["乙", "丙"], "reading": 4}]})
        self.assertEqual(status, 201)
        status, bounds = call(self.svc_server.base_url, "GET",
                              "/windows/%s/bounds" % self.wid)
        self.assertEqual(status, 200)
        self.assertEqual([(p["min"], p["max"]) for p in bounds["plots"]],
                         [(0, 4), (0, 4), (0, 4)])

        status, error = call(self.svc_server.base_url, "POST",
                             "/windows/%s/bills" % self.wid,
                             {"group": ["甲", "丙"]})
        self.assertEqual(status, 409)
        self.assertEqual(error["error"]["code"], "ambiguous_total")

        status, bill = call(self.svc_server.base_url, "POST",
                            "/windows/%s/bills" % self.wid,
                            {"group": ["甲", "乙"]})
        self.assertEqual(status, 201)
        self.assertEqual(bill["bill"]["amount"], 4)
        self.assertEqual(bill["bill"]["status"], "received")

        status, correction = call(self.svc_server.base_url, "POST",
                                  "/windows/%s/records" % self.wid,
                                  {"add": [{"plots": ["甲", "乙"],
                                            "reading": 3}]})
        self.assertEqual(status, 200)
        group = correction["groups"][0]
        self.assertEqual([p["amount"] for p in group["payments"]], [4, -1])

        status, payments = call(self.sim.base_url, "GET", "/payments")
        self.assertEqual(status, 200)
        amounts = [p["amount"] for p in payments["requests"]
                   if p["reference"].startswith(self.wid + "/")]
        self.assertEqual(amounts, [4, -1])

    def test_pause_restart_and_poll_over_http(self):
        wid = self.wid + "-pause"
        call(self.svc_server.base_url, "POST", "/windows", {
            "id": wid,
            "plots": [{"id": "甲", "cap": 4}, {"id": "乙", "cap": 4},
                      {"id": "丙", "cap": 4}],
            "records": [{"plots": ["甲", "乙"], "reading": 4},
                        {"plots": ["乙", "丙"], "reading": 4}]})
        call(self.sim.base_url, "POST", "/sim/pause", {})
        status, bill = call(self.svc_server.base_url, "POST",
                            "/windows/%s/bills" % wid, {"group": ["甲", "乙"]})
        self.assertEqual(bill["bill"]["status"], "pending")
        call(self.svc_server.base_url, "POST", "/windows/%s/records" % wid,
             {"add": [{"plots": ["甲", "乙"], "reading": 3}]})
        status, ledger = call(self.svc_server.base_url, "GET",
                              "/windows/%s/ledger" % wid)
        self.assertEqual(len(ledger["groups"][0]["payments"]), 1)

        call(self.sim.base_url, "POST", "/sim/restart", {})
        status, polled = call(self.svc_server.base_url, "POST", "/poll",
                              {"window": wid})
        group = polled["groups"][0]
        self.assertEqual(group["state"], "settled")
        self.assertEqual([p["amount"] for p in group["payments"]], [4, -1])

    def test_lost_confirmation_over_http(self):
        wid = self.wid + "-lost"
        call(self.svc_server.base_url, "POST", "/windows", {
            "id": wid,
            "plots": [{"id": "甲", "cap": 4}, {"id": "乙", "cap": 4},
                      {"id": "丙", "cap": 4}],
            "records": [{"plots": ["甲", "乙"], "reading": 4},
                        {"plots": ["乙", "丙"], "reading": 4}]})
        call(self.sim.base_url, "POST", "/sim/schedule", {"outcome": "lost"})
        status, bill = call(self.svc_server.base_url, "POST",
                            "/windows/%s/bills" % wid, {"group": ["甲", "乙"]})
        pid = bill["bill"]["payment_id"]
        self.assertEqual(bill["bill"]["status"], "pending")
        call(self.svc_server.base_url, "POST", "/windows/%s/records" % wid,
             {"add": [{"plots": ["甲", "乙"], "reading": 3}]})
        call(self.svc_server.base_url, "POST", "/poll", {"window": wid})
        # still unknown: exactly one request exists for this group
        status, payments = call(self.sim.base_url, "GET", "/payments")
        mine = [p for p in payments["requests"]
                if p["reference"] == wid + "/乙+甲"]
        self.assertEqual(len(mine), 1)
        # the payment end now says it executed the first request
        call(self.sim.base_url, "POST", "/sim/resolve",
             {"id": pid, "outcome": "received"})
        call(self.svc_server.base_url, "POST", "/poll", {"window": wid})
        status, ledger = call(self.svc_server.base_url, "GET",
                              "/windows/%s/ledger" % wid)
        group = ledger["groups"][0]
        self.assertEqual(group["state"], "settled")
        self.assertEqual([p["amount"] for p in group["payments"]], [4, -1])

    def test_unknown_path_and_unknown_window(self):
        status, body = call(self.svc_server.base_url, "GET",
                            "/windows/nope")
        self.assertEqual(status, 404)
        status, body = call(self.svc_server.base_url, "GET", "/nonsense")
        self.assertEqual(status, 400)


if __name__ == "__main__":
    unittest.main(verbosity=2)
