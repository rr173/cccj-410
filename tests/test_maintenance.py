"""Tests for the maintenance / valve-switching workflow.

Covers the flow primitives, the belief-state planner and the service state
machine: branching reads, budgets, failed planning that leaves valves alone,
demand acceptance rules, idempotent step execution, the zero-flow reachability
rule, permits and restart-from-disk recovery.

Run with:  python3 -m unittest discover -s tests -v
"""

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from irrigation.maintenance import MaintenanceService
from irrigation.network import (CLOSED, OPEN, Dinic, NetworkError,
                                parse_network)
from irrigation.planner import MaintenancePlanner
from irrigation.service import ServiceError


# ---------------------------------------------------------------- fixtures
def branch_payload(actual=None):
    """Two possible worlds; isolating M needs one read then one switch."""
    payload = {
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
            {"id": "cA", "positions": {"rA": OPEN, "rB": CLOSED,
                                       "vA": CLOSED, "vB": OPEN}},
            {"id": "cB", "positions": {"rA": CLOSED, "rB": OPEN,
                                       "vA": OPEN, "vB": CLOSED}},
        ],
    }
    if actual is not None:
        payload["actual_configuration"] = actual
    return payload


def drive(svc, nid="park"):
    """Execute the active plan following the observed branches to the end."""
    plan = svc.get_plan(nid)
    steps = 0
    last = plan
    while plan["current_node"]["type"] != "done":
        node = plan["current_node"]
        if node["type"] == "read":
            step = {"type": "read", "valve": node["valve"]}
        else:
            step = {"type": "switch", "valve": node["valve"],
                    "position": node["position"]}
        out = svc.advance(nid, step)
        last = out
        plan = out["plan"] if "plan" in out else out
        steps += 1
        if steps > 9:
            raise AssertionError("plan did not terminate")
    return plan, steps, last.get("permit")


def assert_goal_everywhere(test_case, state, target):
    for cid in state.belief:
        positions = state.spec.effective_positions(cid, state.overlay)
        test_case.assertTrue(
            state.spec.water_feasible(positions, state.demands), cid)
        test_case.assertTrue(
            state.spec.isolated(target, positions), cid)


# ------------------------------------------------------------- flow basics
class FlowPrimitiveTests(unittest.TestCase):

    def test_dinic_max_flow(self):
        dinic = Dinic(4)
        dinic.add_edge(0, 1, 3)
        dinic.add_edge(0, 2, 2)
        dinic.add_edge(1, 3, 3)
        dinic.add_edge(2, 3, 2)
        self.assertEqual(dinic.max_flow(0, 3), 5)

    def test_capacity_bottleneck(self):
        spec, demands = parse_network({
            "id": "n",
            "nodes": ["S", "D"],
            "sources": [{"id": "S", "supply": 100}],
            "demands": [{"id": "D", "demand": 10}],
            "pipes": [{"id": "p", "from": "S", "to": "D", "capacity": 4}],
            "valves": [],
            "configurations": [{"id": "c", "positions": {}}],
        })
        positions = {}
        self.assertFalse(spec.water_feasible(positions, demands))
        demands = {"D": 4}
        self.assertTrue(spec.water_feasible(positions, demands))

    def test_split_and_merge_feasibility(self):
        payload = {
            "id": "n",
            "nodes": ["S", "A", "B", "D"],
            "sources": [{"id": "S", "supply": 10}],
            "demands": [{"id": "D", "demand": 6}],
            "pipes": [
                {"id": "p1", "from": "S", "to": "A", "capacity": 4},
                {"id": "p2", "from": "S", "to": "B", "capacity": 4},
                {"id": "p3", "from": "A", "to": "D", "capacity": 4},
                {"id": "p4", "from": "B", "to": "D", "capacity": 4},
            ],
            "valves": [],
            "configurations": [{"id": "c", "positions": {}}],
        }
        spec, demands = parse_network(payload)
        self.assertTrue(spec.water_feasible({}, demands))
        # Demanding more than the combined branch capacity fails.
        self.assertFalse(spec.water_feasible({}, {"D": 9}))

    def test_zero_flow_open_path_still_connected(self):
        spec, _ = parse_network({
            "id": "n",
            "nodes": ["S", "M", "D"],
            "sources": [{"id": "S", "supply": 10}],
            "demands": [{"id": "D", "demand": 0}],
            "pipes": [
                {"id": "p1", "from": "S", "to": "M", "capacity": 5},
                {"id": "p2", "from": "S", "to": "D", "capacity": 5},
            ],
            "valves": [],
            "configurations": [{"id": "c", "positions": {}}],
        })
        # No flow is needed anywhere, yet the open S->M pipe keeps M reachable.
        self.assertTrue(spec.water_feasible({}, {"D": 0}))
        self.assertFalse(spec.isolated("M", {}))

    def test_closed_valve_removes_pipe(self):
        spec, _ = parse_network(branch_payload("cA"))
        positions = spec.effective_positions("cA", {})
        self.assertTrue(spec.isolated("M", {**positions, "rA": CLOSED,
                                            "vB": CLOSED}))

    def test_registration_validation(self):
        bad = branch_payload()
        bad["nodes"] = bad["nodes"] * 2
        with self.assertRaises(NetworkError):
            parse_network(bad)
        bad = branch_payload()
        bad["pipes"][0]["capacity"] = 0
        with self.assertRaises(NetworkError):
            parse_network(bad)
        bad = branch_payload()
        bad["configurations"][0]["positions"].pop("rA")
        with self.assertRaises(NetworkError):
            parse_network(bad)
        bad = branch_payload()
        bad["configurations"] = [
            {"id": c["id"], "positions": {**c["positions"], "x": OPEN}}
            for c in bad["configurations"]]
        with self.assertRaises(NetworkError):
            parse_network(bad)  # positions name an unregistered valve
        bad = branch_payload()
        bad["pipes"][0]["valve"] = "ghost"
        with self.assertRaises(NetworkError):
            parse_network(bad)


# ------------------------------------------------------------- registration
class RegistrationTests(unittest.TestCase):

    def test_infeasible_initial_demand_rejected(self):
        payload = branch_payload()
        payload["demands"] = [{"id": "D", "demand": 999}]
        svc = MaintenanceService()
        with self.assertRaises(ServiceError) as ctx:
            svc.register_network(payload)
        self.assertEqual(ctx.exception.code, "initial_demand_infeasible")
        self.assertEqual(svc.list_networks(), [])

    def test_actual_configuration_is_private(self):
        svc = MaintenanceService(seed=7)
        snap = svc.register_network(branch_payload())
        self.assertNotIn("actual", snap)
        self.assertEqual(snap["possible_configurations"], ["cA", "cB"])
        # the simulator did draw one concrete world
        self.assertIn(svc.networks["park"].actual, ("cA", "cB"))

    def test_duplicate_registration_rejected(self):
        svc = MaintenanceService()
        svc.register_network(branch_payload("cA"))
        with self.assertRaises(ServiceError) as ctx:
            svc.register_network(branch_payload("cA"))
        self.assertEqual(ctx.exception.code, "network_exists")

    def test_limits_enforced(self):
        svc = MaintenanceService()
        payload = branch_payload("cA")
        svc.register_network(payload)
        with self.assertRaises(ServiceError) as ctx:
            svc.create_plan("park", "M", 7, 1)
        self.assertEqual(ctx.exception.code, "bad_budget")
        with self.assertRaises(ServiceError) as ctx:
            svc.create_plan("park", "M", 1, 4)
        self.assertEqual(ctx.exception.code, "bad_budget")
        with self.assertRaises(ServiceError) as ctx:
            svc.create_plan("park", "S", 1, 1)
        self.assertEqual(ctx.exception.code, "source_target")
        with self.assertRaises(ServiceError) as ctx:
            svc.create_plan("park", "ghost", 1, 1)
        self.assertEqual(ctx.exception.code, "unknown_target")


# ----------------------------------------------------------------- planning
class PlannerTests(unittest.TestCase):

    def setUp(self):
        self.svc = MaintenanceService()
        self.svc.register_network(branch_payload("cA"))

    def test_no_plan_without_read_budget(self):
        with self.assertRaises(ServiceError) as ctx:
            self.svc.create_plan("park", "M", 1, 0)
        self.assertEqual(ctx.exception.code, "no_plan")
        state = self.svc.networks["park"]
        self.assertEqual(state.overlay, {})
        self.assertIsNone(state.plan)

    def test_failed_plan_changes_nothing(self):
        state = self.svc.networks["park"]
        before = (dict(state.overlay), set(state.belief))
        with self.assertRaises(ServiceError):
            self.svc.create_plan("park", "M", 0, 0)
        after = (dict(state.overlay), set(state.belief))
        self.assertEqual(before, after)

    def test_read_branches_cover_every_world_within_budget(self):
        plan = self.svc.create_plan("park", "M", 1, 1)
        root = plan["tree"]["nodes"][plan["tree"]["root"]]
        self.assertEqual(root["type"], "read")
        self.assertEqual(set(root["branches"]), {OPEN, CLOSED})
        for branch_node in root["branches"].values():
            node = plan["tree"]["nodes"][branch_node]
            self.assertEqual(node["type"], "switch")
            self.assertEqual(node["switches_left"], 0)
            self.assertEqual(node["reads_left"], 0)

    def test_only_remote_valves_are_switched(self):
        plan = self.svc.create_plan("park", "M", 1, 1)
        for node in plan["tree"]["nodes"].values():
            if node["type"] == "switch":
                valve = next(v for v in self.svc.networks["park"].spec.valves
                             if v["id"] == node["valve"])
                self.assertTrue(valve["remote"])
            if node["type"] == "read":
                valve = next(v for v in self.svc.networks["park"].spec.valves
                             if v["id"] == node["valve"])
                self.assertTrue(valve["readable"])

    def test_already_isolated_zero_action_plan(self):
        # Both worlds have every M-facing valve closed: goal holds initially.
        payload = branch_payload("cA")
        for config in payload["configurations"]:
            for valve in ("rA", "rB"):
                config["positions"][valve] = CLOSED
        svc = MaintenanceService()
        out = svc.register_network(payload)
        result = svc.create_plan("park", "M", 0, 0)
        self.assertEqual(result["permit"]["target"], "M")
        self.assertEqual(svc.get_permit("park")["target"], "M")
        self.assertIsNone(svc.networks["park"].plan)

    def test_planner_respects_switch_supply_invariant(self):
        # Closing rA must never appear in a cB-inconsistent branch where it
        # would starve D; the planner validates water after every switch.
        plan = self.svc.create_plan("park", "M", 1, 1)
        state = self.svc.networks["park"]
        for node in plan["tree"]["nodes"].values():
            if node["type"] != "switch":
                continue
            for cid in ("cA", "cB"):
                positions = state.spec.effective_positions(cid, {
                    node["valve"]: node["position"]})
                self.assertTrue(
                    state.spec.water_feasible(positions, state.demands))


# ------------------------------------------------------------- execution
class ExecutionTests(unittest.TestCase):

    def _service(self, actual):
        svc = MaintenanceService()
        svc.register_network(branch_payload(actual))
        svc.create_plan("park", "M", 1, 1)
        return svc

    def test_branching_execution_both_worlds(self):
        for actual, expected_branch_valve in (("cA", "rA"), ("cB", "rB")):
            svc = self._service(actual)
            plan, steps, permit = drive(svc)
            self.assertEqual(steps, 2)
            self.assertEqual(plan["switches_used"], 1)
            self.assertEqual(plan["reads_used"], 1)
            self.assertIsNotNone(permit)
            state = svc.networks["park"]
            self.assertEqual(state.belief, {actual})
            assert_goal_everywhere(self, state, "M")
            # The closed remote valve is the one feeding the live branch.
            self.assertEqual(state.overlay[expected_branch_valve], CLOSED)

    def test_reading_uses_simulator_truth(self):
        svc = self._service("cB")
        node = svc.get_plan("park")["current_node"]
        out = svc.advance("park", {"type": "read", "valve": node["valve"]})
        observed = out["last_step"]["result"]["observed"]
        truth = svc.networks["park"].spec.effective_positions(
            "cB", {})[node["valve"]]
        self.assertEqual(observed, truth)
        self.assertEqual(
            out["last_step"]["result"]["possible_configurations"], ["cB"])

    def test_step_repeat_is_idempotent(self):
        svc = self._service("cA")
        node = svc.get_plan("park")["current_node"]
        step = {"type": "read", "valve": node["valve"]}
        first = svc.advance("park", step, idempotency_key="abc")
        second = svc.advance("park", step, idempotency_key="abc")
        third = svc.advance("park", step)
        self.assertEqual(first["step_count"], 1)
        self.assertEqual(second["step_count"], 1)
        self.assertEqual(third["step_count"], 1)
        self.assertEqual(len(svc.get_plan("park")["steps"]), 1)

    def test_wrong_step_rejected(self):
        svc = self._service("cA")
        node = svc.get_plan("park")["current_node"]
        if node["type"] == "read":
            bad = {"type": "switch", "valve": node["valve"],
                   "position": CLOSED}
        else:
            bad = {"type": "read", "valve": node["valve"]}
        with self.assertRaises(ServiceError) as ctx:
            svc.advance("park", bad)
        self.assertEqual(ctx.exception.code, "unexpected_step")
        self.assertEqual(svc.get_plan("park")["step_count"], 0)

    def test_non_remote_valve_cannot_be_switched(self):
        # Hand-built planner request targeting a readable-only valve.
        svc = MaintenanceService()
        svc.register_network(branch_payload("cA"))
        state = svc.networks["park"]
        planner = MaintenancePlanner(state.spec, "M", state.demands,
                                     state.belief, state.overlay, 3, 1)
        tree = planner.solve()
        for node in tree["nodes"].values():
            if node["type"] == "switch":
                self.assertNotEqual(node["valve"], "vA")
                self.assertNotEqual(node["valve"], "vB")

    def test_one_site_one_plan_or_permit(self):
        svc = self._service("cA")
        with self.assertRaises(ServiceError) as ctx:
            svc.create_plan("park", "M", 1, 1)
        self.assertEqual(ctx.exception.code, "plan_active")
        drive(svc)
        with self.assertRaises(ServiceError) as ctx:
            svc.create_plan("park", "M", 1, 1)
        self.assertEqual(ctx.exception.code, "permit_held")
        svc.return_permit("park")
        svc.create_plan("park", "M", 1, 1)  # schedulable again

    def test_no_switching_after_permit_until_returned(self):
        svc = self._service("cA")
        drive(svc)
        permit = svc.get_permit("park")
        with self.assertRaises(ServiceError):
            svc.advance("park", {"type": "switch", "valve": "rA",
                                 "position": OPEN})
        svc.return_permit("park")
        self.assertNotEqual(svc.get_network("park")["permit"], permit)


# -------------------------------------------------------- demand changes
class DemandChangeTests(unittest.TestCase):

    def setUp(self):
        self.svc = MaintenanceService()
        self.svc.register_network(branch_payload("cA"))
        self.svc.create_plan("park", "M", 1, 1)

    def test_accepted_change_invalidates_old_plan_but_keeps_observations(self):
        node = self.svc.get_plan("park")["current_node"]
        self.svc.advance("park", {"type": "read", "valve": node["valve"]})
        observations_before = len(self.svc.networks["park"].observations)
        belief_before = set(self.svc.networks["park"].belief)
        snap = self.svc.change_demands("park", [{"id": "D", "demand": 1}])
        self.assertIsNone(snap["plan"])
        state = self.svc.networks["park"]
        self.assertEqual(len(state.observations), observations_before)
        self.assertEqual(state.belief, belief_before)
        # a new plan can still be made
        plan = self.svc.create_plan("park", "M", 1, 1)
        self.assertEqual(plan["status"], "active")

    def test_rejected_change_leaves_everything_intact(self):
        state = self.svc.networks["park"]
        plan_id = state.plan["id"]
        with self.assertRaises(ServiceError) as ctx:
            self.svc.change_demands("park", [{"id": "D", "demand": 999}])
        self.assertEqual(ctx.exception.code, "demand_rejected")
        self.assertEqual(state.plan["id"], plan_id)
        self.assertEqual(state.demands, {"D": 2})

    def test_change_blocked_while_permit_held(self):
        drive(self.svc)
        with self.assertRaises(ServiceError) as ctx:
            self.svc.change_demands("park", [{"id": "D", "demand": 1}])
        self.assertEqual(ctx.exception.code, "permit_held")

    def test_invalidated_plan_cannot_execute(self):
        self.svc.change_demands("park", [{"id": "D", "demand": 1}])
        with self.assertRaises(ServiceError) as ctx:
            self.svc.advance("park", {"type": "read", "valve": "rA"})
        self.assertEqual(ctx.exception.code, "no_active_plan")


class PlannerExhaustiveTests(unittest.TestCase):
    """The memoised planner must agree with brute-force AND-OR semantics."""

    @staticmethod
    def _brute(spec, demands, target, belief, overlay, sw_b, rd_b):
        state = frozenset(overlay.items())

        def goal():
            for cid in belief:
                pos = spec.effective_positions(cid, dict(state))
                if not spec.water_feasible(pos, demands):
                    return False
                if not spec.isolated(target, pos):
                    return False
            return True

        if goal():
            return True
        if sw_b > 0:
            for valve in spec.remote_valves:
                current = {cid: spec.effective_positions(
                    cid, dict(state))[valve] for cid in belief}
                same = next(iter(current.values())) \
                    if len(set(current.values())) == 1 else None
                for position in (OPEN, CLOSED):
                    if position == same:
                        continue
                    nxt = dict(state)
                    nxt[valve] = position
                    if all(spec.water_feasible(
                            spec.effective_positions(c, nxt), demands)
                            for c in belief):
                        if PlannerExhaustiveTests._brute(
                                spec, demands, target, belief, nxt,
                                sw_b - 1, rd_b):
                            return True
        if rd_b > 0:
            for valve in spec.readable_valves:
                groups = {OPEN: [], CLOSED: []}
                for cid in belief:
                    groups[spec.effective_positions(
                        cid, dict(state))[valve]].append(cid)
                if not groups[OPEN] or not groups[CLOSED]:
                    continue
                if all(PlannerExhaustiveTests._brute(
                        spec, demands, target, frozenset(members),
                        dict(state), sw_b, rd_b - 1)
                        for members in groups.values() if members):
                    return True
        return False

    def test_matches_brute_force(self):
        import random
        rng = random.Random(42)
        checked = 0
        for _ in range(150):
            n = rng.randint(3, 5)
            nodes = ["n%d" % i for i in range(n)]
            target, source = nodes[-1], nodes[0]
            pipes, valves, vids = [], [], []
            used = set()
            for i in range(rng.randint(1, min(4, n))):
                u, v = rng.sample(nodes, 2)
                if (u, v) in used:
                    continue
                used.add((u, v))
                vid = "v%d" % i
                pipes.append({"id": "p%d" % i, "from": u, "to": v,
                              "capacity": rng.randint(1, 6), "valve": vid})
                valves.append({"id": vid, "pipe": "p%d" % i,
                               "remote": True, "readable": True})
                vids.append(vid)
            for _ in range(rng.randint(0, 3)):
                u, v = rng.sample(nodes, 2)
                if (u, v) in used:
                    continue
                used.add((u, v))
                pipes.append({"id": "e%d" % len(pipes), "from": u, "to": v,
                              "capacity": rng.randint(1, 6), "valve": None})
            configs = []
            for k in range(rng.randint(1, 4)):
                configs.append({"id": "c%d" % k, "positions": {
                    v: rng.choice((OPEN, CLOSED)) for v in vids}})
            uniq = {}
            for c in configs:
                uniq[tuple(sorted(c["positions"].items()))] = c
            configs = list(uniq.values())
            for i, c in enumerate(configs):
                c["id"] = "c%d" % i
            demands = [{"id": nodes[rng.randint(1, n - 1)],
                        "demand": rng.randint(0, 4)}]
            payload = {"id": "t", "nodes": nodes,
                       "sources": [{"id": source,
                                    "supply": rng.randint(3, 10)}],
                       "demands": demands, "pipes": pipes,
                       "valves": valves, "configurations": configs}
            try:
                spec, dem = parse_network(payload)
            except NetworkError:
                continue
            if not all(spec.water_feasible(
                    spec.effective_positions(c["id"], {}), dem)
                    for c in configs):
                continue
            checked += 1
            for sw_b in range(3):
                for rd_b in range(2):
                    planner = MaintenancePlanner(
                        spec, target, dem, set(spec.config_ids),
                        {}, sw_b, rd_b)
                    self.assertEqual(
                        planner.solve() is not None,
                        self._brute(spec, dem, target,
                                    set(spec.config_ids), {}, sw_b, rd_b),
                        (sw_b, rd_b, configs, pipes))
        self.assertGreater(checked, 30)


# ------------------------------------------------------------- persistence
class PersistenceTests(unittest.TestCase):

    def test_resume_mid_plan_with_valves_and_observations(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "state.json")
            first = MaintenanceService(state_path=path)
            first.register_network(branch_payload("cA"))
            first.create_plan("park", "M", 1, 1)
            node = first.get_plan("park")["current_node"]
            first.advance("park", {"type": "read", "valve": node["valve"]})
            cursor = first.get_plan("park")["cursor"]
            overlay = dict(first.networks["park"].overlay)

            second = MaintenanceService(state_path=path)
            plan = second.get_plan("park")
            self.assertEqual(plan["cursor"], cursor)
            self.assertEqual(plan["status"], "active")
            self.assertEqual(second.networks["park"].overlay, overlay)
            plan, _, permit = drive(second)
            self.assertEqual(permit["target"], "M")

    def test_resume_while_holding_permit(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "state.json")
            first = MaintenanceService(state_path=path)
            first.register_network(branch_payload("cB"))
            first.create_plan("park", "M", 1, 1)
            drive(first)
            permit_id = first.get_permit("park")["id"]

            second = MaintenanceService(state_path=path)
            self.assertEqual(second.get_permit("park")["id"], permit_id)
            self.assertEqual(second.networks["park"].actual, "cB")
            second.return_permit("park")

    def test_state_file_is_atomic_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "state.json")
            svc = MaintenanceService(state_path=path)
            svc.register_network(branch_payload("cA"))
            self.assertTrue(os.path.exists(path))
            import json
            with open(path, encoding="utf-8") as handle:
                blob = json.load(handle)
            self.assertIn("park", blob["networks"])


if __name__ == "__main__":
    unittest.main()
