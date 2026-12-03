"""Belief-state planning for valve switching under uncertainty.

The service never knows the true valve positions.  It only knows

* the set of *possible* registration configurations (the belief), and
* the positions of valves that have been physically settled since
  registration: a successful remote switch writes the new position for every
  possible world at once; an on-site reading keeps the possible worlds whose
  registered position matches the reading.

A plan is an AND-OR tree over belief states:

* a **switch** node has one child (the same action happens in every possible
  world, because a remote command sets the valve physically);
* a **read** node has one child per observed position (each branch is
  followed only by the worlds matching the reading);
* a **done** node is reached only when water remains deliverable and the
  maintenance node is isolated in *every* remaining possible world.

Every branch must stay inside the operator's switch/read budgets.  The
search is depth-first with memoisation on the full belief state; the network
is small (at most 16 worlds, 12 valves, depth at most 9) so exhaustive
search is cheap, and every max-flow result is cached by (world, overlay).
"""

from .network import CLOSED, OPEN, MAX_READS, MAX_SWITCHES


class PlanningError(Exception):
    def __init__(self, code, message, details=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}


class MaintenancePlanner:
    """Searches for a complete, branch-aware isolation plan."""

    # Safety net only; with 16 worlds and 9 levels real searches are tiny.
    SEARCH_NODE_LIMIT = 200_000

    def __init__(self, spec, target, demands, belief, overlay,
                 switch_budget=MAX_SWITCHES, read_budget=MAX_READS):
        self.spec = spec
        self.target = target
        self.demands = dict(demands)
        self.belief = frozenset(belief)
        self.overlay = dict(overlay)
        self.switch_budget = switch_budget
        self.read_budget = read_budget
        self._water_cache = {}
        self._isolated_cache = {}
        self._memo = {}
        self._nodes_visited = 0

    # ------------------------------------------------------------- worlds
    @staticmethod
    def _state_dict(state):
        return dict(state)

    def _positions(self, state, cid):
        return self.spec.effective_positions(cid, self._state_dict(state))

    def _water_feasible(self, cid, state):
        key = (cid, state)
        cached = self._water_cache.get(key)
        if cached is None:
            cached = self.spec.water_feasible(self._positions(state, cid),
                                              self.demands)
            self._water_cache[key] = cached
        return cached

    def _isolated(self, cid, state):
        key = (cid, state)
        cached = self._isolated_cache.get(key)
        if cached is None:
            cached = self.spec.isolated(self.target,
                                        self._positions(state, cid))
            self._isolated_cache[key] = cached
        return cached

    def _goal(self, belief, state):
        """Water feasible and isolated under every remaining possible world."""
        for cid in belief:
            if not self._water_feasible(cid, state):
                return False
            if not self._isolated(cid, state):
                return False
        return True

    # ------------------------------------------------------------- search
    def solve(self):
        if self.target not in self.spec.index:
            raise PlanningError("unknown_target",
                                "maintenance node %r is not in the network"
                                % self.target)
        if self.target in self.spec.sources:
            raise PlanningError("source_target",
                                "the maintenance node cannot be a source")
        if not (0 <= self.switch_budget <= MAX_SWITCHES):
            raise PlanningError("bad_budget",
                                "switch budget must be between 0 and %d"
                                % MAX_SWITCHES)
        if not (0 <= self.read_budget <= MAX_READS):
            raise PlanningError("bad_budget",
                                "read budget must be between 0 and %d"
                                % MAX_READS)
        root = self._search(self.belief, frozenset(self.overlay.items()),
                            self.switch_budget, self.read_budget)
        if root is None:
            return None
        return self._materialize(root)

    def _key(self, belief, state, switches_left, reads_left):
        return (belief, state, switches_left, reads_left)

    def _search(self, belief, state, switches_left, reads_left):
        self._nodes_visited += 1
        if self._nodes_visited > self.SEARCH_NODE_LIMIT:
            raise PlanningError("search_budget_exhausted",
                                "the planner safety budget ran out; the "
                                "request was not decided")
        if self._goal(belief, state):
            return {"type": "done", "goal": True}
        key = self._key(belief, state, switches_left, reads_left)
        if key in self._memo:
            return self._memo[key]

        # Remote switches: one action fixes the valve in every possible world.
        for valve in self.spec.valve_ids:
            valve_spec = next(v for v in self.spec.valves
                              if v["id"] == valve)
            if not valve_spec["remote"]:
                continue
            current = {cid: self._positions(state, cid)[valve]
                       for cid in belief}
            if len(set(current.values())) == 1:
                same = next(iter(current.values()))
            else:
                same = None
            for position in (OPEN, CLOSED):
                if position == same:
                    continue  # nothing would change
                if switches_left <= 0:
                    continue
                next_state = frozenset((self._state_dict(state)
                                        | {valve: position}).items())
                # Water must keep flowing in every possible world immediately
                # after the switch, not only at the end of the plan.
                if not all(self._water_feasible(cid, next_state)
                           for cid in belief):
                    continue
                child = self._search(belief, next_state,
                                     switches_left - 1, reads_left)
                if child is not None:
                    node = {"type": "switch", "valve": valve,
                            "position": position,
                            "switches_left": switches_left - 1,
                            "reads_left": reads_left,
                            "child": child}
                    self._memo[key] = node
                    return node

        # On-site reads: branch on the actually observed position.  A read is
        # only useful when the remaining worlds disagree about the valve.
        if reads_left > 0:
            for valve in self.spec.valve_ids:
                valve_spec = next(v for v in self.spec.valves
                                  if v["id"] == valve)
                if not valve_spec["readable"]:
                    continue
                groups = {OPEN: [], CLOSED: []}
                for cid in belief:
                    observed = self._positions(state, cid)[valve]
                    groups[observed].append(cid)
                if not groups[OPEN] or not groups[CLOSED]:
                    continue  # every world agrees: reading teaches nothing
                branches = {}
                ok = True
                for position, members in groups.items():
                    child = self._search(frozenset(members), state,
                                         switches_left, reads_left - 1)
                    if child is None:
                        ok = False
                        break
                    branches[position] = child
                if ok:
                    node = {"type": "read", "valve": valve,
                            "switches_left": switches_left,
                            "reads_left": reads_left - 1,
                            "branches": branches}
                    self._memo[key] = node
                    return node

        self._memo[key] = None
        return None

    def _materialize(self, root):
        """Assign stable ids and expose the tree as plain JSON dicts."""
        nodes = {}
        counter = [0]

        def walk(node):
            nid = "n%d" % counter[0]
            counter[0] += 1
            out = {"id": nid, "type": node["type"]}
            if node["type"] == "done":
                out["goal"] = True
                nodes[nid] = out
                return nid
            out["valve"] = node["valve"]
            out["switches_left"] = node["switches_left"]
            out["reads_left"] = node["reads_left"]
            if node["type"] == "switch":
                out["position"] = node["position"]
                out["child"] = walk(node["child"])
            else:
                out["branches"] = {
                    position: walk(child)
                    for position, child in sorted(node["branches"].items())
                }
            nodes[nid] = out
            return nid

        root_id = walk(root)
        return {"root": root_id, "nodes": nodes}
