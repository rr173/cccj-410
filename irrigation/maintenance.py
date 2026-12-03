"""Maintenance permit workflow over the simulated pipe network.

One service owns several registered networks ("sites").  Each site moves
through a small state machine:

    idle --create_plan--> active --finish--> permit --return_permit--> idle
              |                    ^
              +-- demand change -> invalidated (a new plan may be created;
              |                     executed switches and readings survive)
              +-- no complete plan -> stays idle, nothing is switched

Uncertainty handling
--------------------
The simulator privately chooses one registration configuration as the real
valve state.  The operator-facing logic never looks at it while planning: it
only reasons over the *belief* (configurations still consistent with every
observation) and the *overlay* (valves physically settled by successful
remote switches).  Readings are answered from the real state and shrink the
belief; switches set the real valve and extend the overlay.

Persistence
-----------
All maintenance state is written atomically to a JSON file after every
mutating call, so a restarted process resumes at the same plan step (or with
the permit still held), with the real valve positions and the observations
gathered so far intact.  The estimation/settlement side of the product keeps
its original in-memory behaviour.
"""

import itertools
import json
import os
import random
import threading

from .network import (CLOSED, OPEN, MAX_CONFIGURATIONS, MAX_NODES, MAX_PIPES,
                      MAX_READS, MAX_REMOTE_VALVES, MAX_SWITCHES,
                      MAX_VALVES, NetworkError, NetworkSpec, parse_network)
from .planner import MaintenancePlanner, PlanningError
from .service import ServiceError


class NetworkState:
    """All mutable knowledge the service keeps about one registered site."""

    def __init__(self, spec, demands, actual):
        self.spec = spec                       # validated NetworkSpec
        self.demands = dict(demands)
        self.actual = actual                   # simulator-private config id
        self.belief = set(spec.config_ids)     # worlds still possible
        self.overlay = {}                      # settled valve -> position
        self.observations = []                 # log of readings
        self.plan = None                       # active plan record or None
        self.permit = None
        self.history = []                      # finished/invalidated plans


class MaintenanceService:
    def __init__(self, state_path=None, seed=None):
        self.networks = {}
        self.lock = threading.RLock()
        self.state_path = state_path
        self._rng = random.Random(seed)
        self._seq = itertools.count(1)
        if state_path and os.path.exists(state_path):
            self._load()

    # ------------------------------------------------------------ register
    def register_network(self, payload):
        try:
            spec, demands = parse_network(payload)
        except NetworkError as exc:
            raise ServiceError(422, "invalid_network", str(exc))
        actual = payload.get("actual_configuration")
        with self.lock:
            if spec.id in self.networks:
                raise ServiceError(409, "network_exists",
                                   "network %r is already registered" % spec.id)
            if actual is None:
                # The simulator privately draws the real configuration.
                actual = self._rng.choice(spec.config_ids)
            state = NetworkState(spec, demands, actual)
            self.networks[spec.id] = state
            # Every registration must be operable under every possible world.
            for cid in spec.config_ids:
                positions = spec.effective_positions(cid, state.overlay)
                if not spec.water_feasible(positions, state.demands):
                    self.networks.pop(spec.id, None)
                    raise ServiceError(
                        422, "initial_demand_infeasible",
                        "the registered demands cannot be met under possible "
                        "configuration %r" % cid,
                        {"configuration": cid})
            self._save()
            return self.network_snapshot(spec.id)

    # ------------------------------------------------------------- queries
    def list_networks(self):
        with self.lock:
            return [self.network_snapshot(nid) for nid in self.networks]

    def get_network(self, nid):
        with self.lock:
            return self.network_snapshot(nid)

    def _state(self, nid):
        state = self.networks.get(nid)
        if state is None:
            raise ServiceError(404, "unknown_network",
                               "no network named %r" % nid)
        return state

    def _effective_actual(self, state):
        return state.spec.effective_positions(state.actual, state.overlay)

    def network_snapshot(self, nid):
        state = self._state(nid)
        spec = state.spec
        return {
            "id": nid,
            "node_count": len(spec.nodes),
            "pipe_count": len(spec.pipes),
            "valves": [dict(v) for v in spec.valves],
            "limits": {"nodes": MAX_NODES, "pipes": MAX_PIPES,
                       "valves": MAX_VALVES, "remote_valves": MAX_REMOTE_VALVES,
                       "configurations": MAX_CONFIGURATIONS,
                       "switches": MAX_SWITCHES, "reads": MAX_READS},
            "demands": dict(state.demands),
            "possible_configurations": sorted(state.belief),
            "known_valve_positions": dict(state.overlay),
            "observations": [dict(e) for e in state.observations],
            "plan": None if state.plan is None else self._plan_snapshot(state),
            "permit": dict(state.permit) if state.permit else None,
        }

    # ----------------------------------------------------- demand changes
    def change_demands(self, nid, demands):
        parsed = self._parse_demands(nid, demands)
        with self.lock:
            state = self._state(nid)
            if state.permit is not None:
                raise ServiceError(
                    409, "permit_held",
                    "demands cannot change while a maintenance permit is held; "
                    "return the permit first")
            for cid in state.belief:
                positions = state.spec.effective_positions(cid, state.overlay)
                if not state.spec.water_feasible(positions, parsed):
                    raise ServiceError(
                        409, "demand_rejected",
                        "the new demands cannot be met under possible "
                        "configuration %r; the request is not accepted" % cid,
                        {"configuration": cid, "demands": parsed})
            state.demands = parsed
            if state.plan is not None and state.plan["status"] == "active":
                self._invalidate_plan(state, "demand_changed")
            self._save()
            return self.network_snapshot(nid)

    def _parse_demands(self, nid, demands):
        state = self._state(nid)
        if not isinstance(demands, list):
            raise ServiceError(422, "invalid_demands",
                               "demands must be a list of {id, demand}")
        # Full-map semantics: the payload replaces the whole demand assignment.
        clean = {}
        for entry in demands:
            if not isinstance(entry, dict):
                raise ServiceError(422, "invalid_demand",
                                   "each demand is an object")
            did = entry.get("id")
            amount = entry.get("demand")
            if not isinstance(did, str) or did not in state.spec.index:
                raise ServiceError(422, "unknown_node",
                                   "demand references an unknown node %r" % did)
            if isinstance(amount, bool) or not isinstance(amount, int) \
                    or amount < 0:
                raise ServiceError(422, "invalid_demand",
                                   "demand for %r must be a non-negative "
                                   "integer" % did)
            if did in clean:
                raise ServiceError(422, "duplicate_demand",
                                   "duplicate demand for %r" % did)
            clean[did] = amount
        return clean

    # --------------------------------------------------------------- plans
    def create_plan(self, nid, target, switch_budget, read_budget):
        with self.lock:
            state = self._state(nid)
            if target not in state.spec.index:
                raise ServiceError(422, "unknown_target",
                                   "maintenance node %r is not in the network"
                                   % target)
            if target in state.spec.sources:
                raise ServiceError(422, "source_target",
                                   "the maintenance node cannot be a source")
            if isinstance(switch_budget, bool) or not isinstance(switch_budget, int) \
                    or not (0 <= switch_budget <= MAX_SWITCHES):
                raise ServiceError(422, "bad_budget",
                                   "switch_budget must be between 0 and %d"
                                   % MAX_SWITCHES)
            if isinstance(read_budget, bool) or not isinstance(read_budget, int) \
                    or not (0 <= read_budget <= MAX_READS):
                raise ServiceError(422, "bad_budget",
                                   "read_budget must be between 0 and %d"
                                   % MAX_READS)
            if state.permit is not None:
                raise ServiceError(409, "permit_held",
                                   "return the current permit before planning "
                                   "another maintenance job")
            if state.plan is not None and state.plan["status"] == "active":
                raise ServiceError(409, "plan_active",
                                   "a plan is already in progress; one site "
                                   "runs one plan at a time")
            planner = MaintenancePlanner(
                state.spec, target, state.demands, state.belief,
                state.overlay, switch_budget, read_budget)
            try:
                tree = planner.solve()
            except PlanningError as exc:
                raise ServiceError(503, exc.code, exc.message, exc.details)
            if tree is None:
                # No complete plan: refuse the job and leave valves untouched.
                raise ServiceError(
                    409, "no_plan",
                    "no complete switching/reading plan stays within the "
                    "budgets; the job cannot be handled and valves are "
                    "unchanged",
                    {"target": target, "switch_budget": switch_budget,
                     "read_budget": read_budget})
            plan = {
                "id": "plan-%04d" % next(self._seq),
                "target": target,
                "switch_budget": switch_budget,
                "read_budget": read_budget,
                "tree": tree,
                "cursor": tree["root"],
                "step_count": 0,
                "switches_used": 0,
                "reads_used": 0,
                "status": "active",
                "steps": [],
                "last_step": None,
            }
            state.plan = plan
            # A zero-action tree means the goal already holds in every world.
            if tree["nodes"][tree["root"]]["type"] == "done":
                zero_snapshot = self._plan_snapshot(state)
                self._finalize(state)
                self._save()
                zero_snapshot["status"] = "completed"
                return {"plan": zero_snapshot,
                        "permit": dict(state.permit)}
            self._save()
            return self._plan_snapshot(state)

    def get_plan(self, nid):
        with self.lock:
            state = self._state(nid)
            if state.plan is None:
                raise ServiceError(404, "no_plan",
                                   "this network has no plan record")
            return self._plan_snapshot(state)

    def _plan_snapshot(self, state):
        plan = state.plan
        return {
            "id": plan["id"],
            "target": plan["target"],
            "status": plan["status"],
            "switch_budget": plan["switch_budget"],
            "read_budget": plan["read_budget"],
            "switches_used": plan["switches_used"],
            "reads_used": plan["reads_used"],
            "step_count": plan["step_count"],
            "cursor": plan["cursor"],
            "current_node": plan["tree"]["nodes"][plan["cursor"]],
            "tree": plan["tree"],
            "steps": [dict(s) for s in plan["steps"]],
            "last_step": dict(plan["last_step"]) if plan["last_step"] else None,
            "invalidated_reason": plan.get("invalidated_reason"),
        }

    def _invalidate_plan(self, state, reason):
        plan = state.plan
        plan["status"] = "invalidated"
        plan["invalidated_reason"] = reason
        state.history.append(plan)
        state.plan = None

    # ------------------------------------------------------------ advance
    def advance(self, nid, step, idempotency_key=None):
        parsed = self._parse_step(step)
        with self.lock:
            state = self._state(nid)
            plan = state.plan
            if plan is None or plan["status"] != "active":
                raise ServiceError(409, "no_active_plan",
                                   "there is no active plan to execute")

            # Idempotency comes first: repeating the same step (identical
            # action, or the same idempotency key) returns the recorded result
            # and must never execute or validate against the next step.  The
            # planner never emits the same action twice, so an identical
            # request is always a retry of the previous call.
            if plan["last_step"] is not None:
                last = plan["last_step"]
                same_key = idempotency_key is not None \
                    and last.get("idempotency_key") == idempotency_key
                if same_key or last["step"] == parsed:
                    return self._plan_snapshot(state)

            node = plan["tree"]["nodes"].get(plan["cursor"])
            if node is None or node["type"] == "done":
                raise ServiceError(409, "plan_finished",
                                   "the plan already reached its end")
            expected = {"type": node["type"], "valve": node["valve"]}
            if node["type"] == "switch":
                expected["position"] = node["position"]
            if parsed != expected:
                raise ServiceError(
                    422, "unexpected_step",
                    "the requested action does not match the current plan step",
                    {"expected": expected, "requested": parsed})

            actual_positions = self._effective_actual(state)
            record = {"seq": plan["step_count"] + 1, "step": dict(parsed),
                      "cursor_before": plan["cursor"]}
            if idempotency_key is not None:
                record["idempotency_key"] = idempotency_key

            if node["type"] == "read":
                valve = node["valve"]
                valve_spec = next(v for v in state.spec.valves
                                  if v["id"] == valve)
                if not valve_spec["readable"]:
                    raise ServiceError(409, "valve_not_readable",
                                       "valve %r cannot be read on site" % valve)
                observed = actual_positions[valve]
                state.observations.append(
                    {"valve": valve, "position": observed,
                     "plan": plan["id"], "seq": record["seq"]})
                state.belief = {
                    cid for cid in state.belief
                    if state.spec.effective_positions(cid, state.overlay)[valve]
                    == observed
                }
                if not state.belief:
                    raise ServiceError(500, "empty_belief",
                                       "no possible world matches the reading")
                plan["cursor"] = node["branches"][observed]
                plan["reads_used"] += 1
                record["result"] = {"observed": observed,
                                    "possible_configurations": sorted(state.belief)}
            else:
                valve = node["valve"]
                position = node["position"]
                valve_spec = next(v for v in state.spec.valves
                                  if v["id"] == valve)
                if not valve_spec["remote"]:
                    raise ServiceError(409, "valve_not_remote",
                                       "valve %r cannot be switched remotely"
                                       % valve)
                # Apply to the simulator's real valve, then re-verify that
                # water stays available in every still-possible world.
                previous = state.overlay.get(valve)
                state.overlay[valve] = position
                broken = None
                for cid in state.belief:
                    positions = state.spec.effective_positions(cid, state.overlay)
                    if not state.spec.water_feasible(positions, state.demands):
                        broken = cid
                        break
                if broken is not None:
                    # Defensive rollback: a validated plan must never hit
                    # this, but the real valve is never left in a state
                    # the service cannot reason about.
                    if previous is None:
                        state.overlay.pop(valve, None)
                    else:
                        state.overlay[valve] = previous
                    raise ServiceError(409, "switch_breaks_supply",
                                       "the switch would break water supply "
                                       "under configuration %r" % broken)
                plan["cursor"] = node["child"]
                plan["switches_used"] += 1
                record["result"] = {"set": position}

            plan["step_count"] += 1
            plan["steps"].append(record)
            plan["last_step"] = {**record, "cursor_after": plan["cursor"]}
            finished = plan["tree"]["nodes"][plan["cursor"]]["type"] == "done"
            if finished:
                finished_snapshot = self._plan_snapshot(state)
                self._finalize(state)
                self._save()
                finished_snapshot["status"] = "completed"
                return {"plan": finished_snapshot,
                        "permit": dict(state.permit)}
            self._save()
            return self._plan_snapshot(state)

    def _parse_step(self, step):
        if not isinstance(step, dict):
            raise ServiceError(422, "invalid_step",
                               "step must be an object")
        kind = step.get("type")
        valve = step.get("valve")
        if kind not in ("switch", "read") or not isinstance(valve, str):
            raise ServiceError(422, "invalid_step",
                               'step needs type "switch"/"read" and a valve id')
        out = {"type": kind, "valve": valve}
        if kind == "switch":
            position = step.get("position")
            if position not in (OPEN, CLOSED):
                raise ServiceError(422, "invalid_step",
                                   "a switch step needs position open/closed")
            out["position"] = position
        return out

    # ------------------------------------------------------------- permits
    def _finalize(self, state):
        plan = state.plan
        # Re-check the goal across every remaining possible world; a permit
        # is issued only when all of them supply water and isolate the node.
        for cid in state.belief:
            positions = state.spec.effective_positions(cid, state.overlay)
            if not state.spec.water_feasible(positions, state.demands):
                raise ServiceError(
                    409, "final_supply_failed",
                    "water supply is not feasible under configuration %r" % cid)
            if not state.spec.isolated(plan["target"], positions):
                raise ServiceError(
                    409, "final_isolation_failed",
                    "the maintenance node is still reachable under "
                    "configuration %r" % cid)
        plan["status"] = "completed"
        state.permit = {
            "id": "permit-%04d" % next(self._seq),
            "network": state.spec.id,
            "plan": plan["id"],
            "target": plan["target"],
            "possible_configurations": sorted(state.belief),
            "known_valve_positions": dict(state.overlay),
        }
        state.history.append(plan)
        state.plan = None

    def get_permit(self, nid):
        with self.lock:
            state = self._state(nid)
            if state.permit is None:
                raise ServiceError(404, "no_permit",
                                   "this network holds no maintenance permit")
            return dict(state.permit)

    def return_permit(self, nid):
        with self.lock:
            state = self._state(nid)
            if state.permit is None:
                raise ServiceError(404, "no_permit",
                                   "this network holds no maintenance permit")
            permit = state.permit
            state.permit = None
            self._save()
            return {"returned": permit,
                    "network": self.network_snapshot(nid)}

    # --------------------------------------------------------- persistence
    def _serialize(self):
        networks = {}
        for nid, state in self.networks.items():
            networks[nid] = {
                "spec": state.spec.as_dict(),
                "demands": state.demands,
                "actual": state.actual,
                "belief": sorted(state.belief),
                "overlay": state.overlay,
                "observations": state.observations,
                "plan": state.plan,
                "permit": state.permit,
                "history": state.history,
            }
        return {"version": 1, "networks": networks}

    def _save(self):
        if self.state_path is None:
            return
        tmp = "%s.tmp" % self.state_path
        directory = os.path.dirname(os.path.abspath(self.state_path))
        os.makedirs(directory, exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(self._serialize(), handle, ensure_ascii=False,
                      indent=2, sort_keys=True)
        os.replace(tmp, self.state_path)

    def _load(self):
        with open(self.state_path, "r", encoding="utf-8") as handle:
            blob = json.load(handle)
        for nid, raw in blob.get("networks", {}).items():
            spec_raw = raw["spec"]
            spec = NetworkSpec(
                spec_raw["id"], spec_raw["nodes"], spec_raw["sources"],
                spec_raw["pipes"], spec_raw["valves"],
                spec_raw["configurations"])
            state = NetworkState(spec, raw["demands"], raw["actual"])
            state.belief = set(raw["belief"])
            state.overlay = dict(raw["overlay"])
            state.observations = list(raw["observations"])
            state.plan = raw["plan"]
            state.permit = raw["permit"]
            state.history = list(raw["history"])
            self.networks[nid] = state
