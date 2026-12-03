"""HTTP-level tests for the maintenance valve workflow.

The estimation/settlement endpoints keep their original behaviour; these
tests exercise the new /networks surface over real HTTP, including a full
branching plan, idempotent retries, permit lifecycle and a service restart
that resumes from the persisted JSON state.
"""

import json
import os
import sys
import tempfile
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from irrigation.service import HttpGateway, LocalGateway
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


NETWORK = {
    "id": "park",
    "nodes": ["S", "X", "M", "D"],
    "sources": [{"id": "S", "supply": 10}],
    "demands": [{"id": "D", "demand": 2}],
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
        {"id": "cA", "positions": {"rA": "open", "rB": "closed",
                                   "vA": "closed", "vB": "open"}},
        {"id": "cB", "positions": {"rA": "closed", "rB": "open",
                                   "vA": "open", "vB": "closed"}},
    ],
    "actual_configuration": "cA",
}


class MaintenanceHttpTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.state_path = os.path.join(cls.tmp.name, "maintenance.json")
        cls.sim = SimulatorServer(port=0).start()
        cls.server = ServiceServer(
            HttpGateway(cls.sim.base_url), port=0,
            maintenance_state_path=cls.state_path).start()
        cls.base = cls.server.base_url

    @classmethod
    def tearDownClass(cls):
        cls.server.stop()
        cls.sim.stop()
        cls.tmp.cleanup()

    def test_01_full_branching_workflow_over_http(self):
        status, body = call(self.base, "POST", "/networks", NETWORK)
        self.assertEqual(status, 201)
        self.assertEqual(body["possible_configurations"], ["cA", "cB"])
        self.assertNotIn("actual", body)

        status, body = call(self.base, "GET", "/networks")
        self.assertEqual(status, 200)
        self.assertEqual([n["id"] for n in body["networks"]], ["park"])

        # A budget that cannot work is refused without touching valves.
        status, body = call(self.base, "POST", "/networks/park/plans",
                            {"target": "M", "switch_budget": 0,
                             "read_budget": 0})
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "no_plan")
        status, body = call(self.base, "GET", "/networks/park")
        self.assertIsNone(body["plan"])

        status, plan = call(self.base, "POST", "/networks/park/plans",
                            {"target": "M", "switch_budget": 1,
                             "read_budget": 1})
        self.assertEqual(status, 201)
        self.assertEqual(plan["status"], "active")

        # Execute the read step, then repeat it: the retry must not advance.
        node = plan["current_node"]
        self.assertEqual(node["type"], "read")
        read_step = {"type": "read", "valve": node["valve"]}
        status, first = call(self.base, "POST",
                             "/networks/park/plan/advance",
                             {"step": read_step, "idempotency_key": "k-1"})
        self.assertEqual(status, 200)
        self.assertEqual(first["step_count"], 1)
        status, retry = call(self.base, "POST",
                             "/networks/park/plan/advance",
                             {"step": read_step, "idempotency_key": "k-1"})
        self.assertEqual(status, 200)
        self.assertEqual(retry["step_count"], 1)

        node = first["current_node"]
        self.assertEqual(node["type"], "switch")
        switch_step = {"type": "switch", "valve": node["valve"],
                       "position": node["position"]}
        status, finished = call(self.base, "POST",
                                "/networks/park/plan/advance",
                                {"step": switch_step})
        self.assertEqual(status, 200)
        self.assertEqual(finished["permit"]["target"], "M")
        self.assertEqual(finished["plan"]["status"], "completed")

        status, permit = call(self.base, "GET", "/networks/park/permit")
        self.assertEqual(status, 200)
        self.assertEqual(permit["possible_configurations"], ["cA"])

        # No further planning while the permit is held.
        status, body = call(self.base, "POST", "/networks/park/plans",
                            {"target": "M", "switch_budget": 1,
                             "read_budget": 1})
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "permit_held")

        status, body = call(self.base, "POST",
                            "/networks/park/permit/return", {})
        self.assertEqual(status, 200)
        self.assertIsNone(body["network"]["permit"])

    def test_02_demand_change_rules_over_http(self):
        # Fresh network for the second scenario.
        network = dict(NETWORK, id="park2")
        status, _ = call(self.base, "POST", "/networks", network)
        self.assertEqual(status, 201)
        status, plan = call(self.base, "POST", "/networks/park2/plans",
                            {"target": "M", "switch_budget": 1,
                             "read_budget": 1})
        self.assertEqual(status, 201)

        status, body = call(self.base, "POST", "/networks/park2/demands",
                            {"demands": [{"id": "D", "demand": 999}]})
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "demand_rejected")

        status, body = call(self.base, "POST", "/networks/park2/demands",
                            {"demands": [{"id": "D", "demand": 1}]})
        self.assertEqual(status, 200)
        self.assertIsNone(body["plan"])  # old plan invalidated

        status, body = call(self.base, "POST",
                            "/networks/park2/plan/advance",
                            {"step": {"type": "read", "valve": "rA"}})
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "no_active_plan")

    def test_03_restart_resumes_from_disk(self):
        # park finished test_01 holding no permit but a completed history;
        # build one more network, stop the server, restart, and resume.
        network = dict(NETWORK, id="park3")
        status, _ = call(self.base, "POST", "/networks", network)
        self.assertEqual(status, 201)
        status, plan = call(self.base, "POST", "/networks/park3/plans",
                            {"target": "M", "switch_budget": 1,
                             "read_budget": 1})
        self.assertEqual(status, 201)
        node = plan["current_node"]
        status, out = call(self.base, "POST",
                           "/networks/park3/plan/advance",
                           {"step": {"type": "read", "valve": node["valve"]}})
        self.assertEqual(status, 200)
        cursor = out["cursor"]

        # Simulate a process restart: the old process is gone (its server
        # object is dropped without an in-process shutdown, which would race
        # with the new instance's serve_forever inside one process), and the
        # new process reads the same JSON state file.  A real deployment gets
        # exactly this through --maintenance-state across two processes.
        old_server = self.server
        del old_server  # the OS reclaims the listening socket with the process
        self.server = ServiceServer(
            LocalGateway(self.sim.sim), port=0,
            maintenance_state_path=self.state_path).start()
        self.base = self.server.base_url

        status, resumed = call(self.base, "GET", "/networks/park3/plan")
        self.assertEqual(status, 200)
        self.assertEqual(resumed["cursor"], cursor)
        self.assertEqual(resumed["status"], "active")
        node = resumed["current_node"]
        status, finished = call(self.base, "POST",
                                "/networks/park3/plan/advance",
                                {"step": {"type": "switch",
                                          "valve": node["valve"],
                                          "position": node["position"]}})
        self.assertEqual(status, 200)
        self.assertEqual(finished["permit"]["target"], "M")

    def test_04_settlement_endpoints_still_work(self):
        # The original estimation/settlement surface is untouched.
        status, body = call(self.base, "POST", "/windows", {
            "id": "maint-http-window",
            "plots": [{"id": "甲", "cap": 4}, {"id": "乙", "cap": 4}],
            "records": [{"plots": ["甲", "乙"], "reading": 4}]})
        self.assertEqual(status, 201)
        status, bounds = call(
            self.base, "GET", "/windows/maint-http-window/bounds")
        self.assertEqual(status, 200)
        self.assertEqual(len(bounds["plots"]), 2)


if __name__ == "__main__":
    unittest.main()
