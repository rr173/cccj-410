"""Directed irrigation network: integral flow feasibility and reachability.

A network has at most 24 nodes and 48 directed pipes, each pipe with a
positive integer capacity.  Source nodes have a supply upper limit; demand
nodes have a minimum withdrawal.  A pipe may carry an on/off valve: while the
valve is closed the pipe exists neither in the flow graph nor in the
reachability graph.

Two questions are answered here, both for a *fixed* valve position map:

``water_feasible``
    Can one integral flow assignment simultaneously respect conservation,
    source caps, pipe capacities and every minimum demand?  This is a classic
    max-flow feasibility problem: a super source feeds each real source with
    its supply cap, every demand node drains to a super sink through an edge
    capped exactly at its demand, and a flow of value ``sum(demands)`` exists
    iff the demands are jointly satisfiable.  Integral capacities make every
    Dinic flow integral, so conservation/splitting/merging all follow.

``isolated``
    Can any source that still has supply capability reach the maintenance
    node along *open* directed pipes?  The check is pure graph reachability;
    an open pipe carrying no flow still counts as connected.
"""

OPEN = "open"
CLOSED = "closed"
POSITIONS = (OPEN, CLOSED)

MAX_NODES = 24
MAX_PIPES = 48
MAX_VALVES = 12
MAX_REMOTE_VALVES = 8
MAX_CONFIGURATIONS = 16
MAX_SWITCHES = 6
MAX_READS = 3


class NetworkError(ValueError):
    """Raised while validating a network registration payload."""


class Dinic:
    """Max flow on a small graph with integral capacities (stdlib only)."""

    def __init__(self, n):
        self.n = n
        self.graph = [[] for _ in range(n)]

    def add_edge(self, u, v, cap):
        forward = [v, len(self.graph[v]), int(cap)]
        backward = [u, len(self.graph[u]), 0]
        self.graph[u].append(forward)
        self.graph[v].append(backward)

    def _levels(self, s, t):
        level = [-1] * self.n
        level[s] = 0
        queue = [s]
        head = 0
        while head < len(queue):
            u = queue[head]
            head += 1
            for v, rev, cap in self.graph[u]:
                if cap > 0 and level[v] < 0:
                    level[v] = level[u] + 1
                    queue.append(v)
        return level

    def _push(self, u, t, pushed, level, it):
        if u == t:
            return pushed
        while it[u] < len(self.graph[u]):
            edge = self.graph[u][it[u]]
            v, rev, cap = edge
            if cap > 0 and level[v] == level[u] + 1:
                sent = self._push(v, t, min(pushed, cap), level, it)
                if sent:
                    edge[2] -= sent
                    self.graph[v][rev][2] += sent
                    return sent
            it[u] += 1
        return 0

    def max_flow(self, s, t):
        total = 0
        while True:
            level = self._levels(s, t)
            if level[t] < 0:
                return total
            it = [0] * self.n
            while True:
                pushed = self._push(s, t, float("inf"), level, it)
                if not pushed:
                    break
                total += pushed


class NetworkSpec:
    """Validated, JSON-friendly network description.

    Stored contents (all plain dicts/lists so the whole spec persists as
    JSON without custom encoders):

    nodes            list of node ids in registration order
    sources          {node_id: supply_cap}
    pipes            [{"id", "from", "to", "capacity", "valve": valve_id|None}]
    valves           [{"id", "pipe", "remote", "readable"}]
    configurations   [{"id", "positions": {valve_id: open|closed}}]
    """

    def __init__(self, nid, nodes, sources, pipes, valves, configurations):
        self.id = nid
        self.nodes = list(nodes)
        self.index = {node: i for i, node in enumerate(self.nodes)}
        self.sources = dict(sources)
        self.pipes = [dict(p) for p in pipes]
        self.valves = [dict(v) for v in valves]
        self.configurations = [dict(c) for c in configurations]
        self.valve_ids = [v["id"] for v in self.valves]
        self.config_ids = [c["id"] for c in self.configurations]
        self.pipe_valve = {p["id"]: p["valve"] for p in self.pipes}
        self.valve_pipe = {v["id"]: v["pipe"] for v in self.valves}
        self.config_map = {c["id"]: c for c in self.configurations}
        self.remote_valves = [v["id"] for v in self.valves if v["remote"]]
        self.readable_valves = [v["id"] for v in self.valves if v["readable"]]

    # ------------------------------------------------------------- positions
    def effective_positions(self, config_id, overlay):
        """Positions of one possible world, with executed switches overlaid.

        ``overlay`` maps a valve whose position has been physically settled
        (a successful remote switch) to its current position; it overrides
        the stale registration marking in every possible world.
        """
        registered = self.config_map[config_id]["positions"]
        return {v: overlay.get(v, registered[v]) for v in self.valve_ids}

    @staticmethod
    def positions_tuple(positions, valve_ids):
        return tuple(positions[v] for v in valve_ids)

    def _open_pipes(self, positions):
        out = []
        for pipe in self.pipes:
            valve = pipe["valve"]
            if valve is None or positions[valve] == OPEN:
                out.append(pipe)
        return out

    # ---------------------------------------------------------- feasibility
    def water_feasible(self, positions, demands):
        """True iff one integral flow meets every demand under these valves."""
        total_demand = sum(demands.values())
        if total_demand == 0:
            return True
        n = len(self.nodes)
        super_source, super_sink = n, n + 1
        dinic = Dinic(n + 2)
        for source, supply in self.sources.items():
            if supply > 0:
                dinic.add_edge(super_source, self.index[source], supply)
        for pipe in self._open_pipes(positions):
            dinic.add_edge(self.index[pipe["from"]],
                           self.index[pipe["to"]], pipe["capacity"])
        for node, amount in demands.items():
            if amount > 0:
                dinic.add_edge(self.index[node], super_sink, amount)
        return dinic.max_flow(super_source, super_sink) == total_demand

    def isolated(self, target, positions):
        """True iff no capable source reaches ``target`` via open pipes."""
        adjacency = {node: [] for node in self.nodes}
        for pipe in self._open_pipes(positions):
            adjacency[pipe["from"]].append(pipe["to"])
        seen = set()
        stack = [s for s, supply in self.sources.items() if supply > 0]
        while stack:
            node = stack.pop()
            if node in seen:
                continue
            seen.add(node)
            if node == target:
                return False
            stack.extend(adjacency[node])
        return target not in seen

    def as_dict(self):
        return {
            "id": self.id,
            "nodes": list(self.nodes),
            "sources": dict(self.sources),
            "pipes": [dict(p) for p in self.pipes],
            "valves": [dict(v) for v in self.valves],
            "configurations": [{"id": c["id"],
                                "positions": dict(c["positions"])}
                               for c in self.configurations],
        }


def _require(condition, message):
    if not condition:
        raise NetworkError(message)


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _is_str(value):
    return isinstance(value, str) and bool(value)


def parse_network(payload):
    """Validate a registration payload and build a :class:`NetworkSpec`."""
    if not isinstance(payload, dict):
        raise NetworkError("network registration must be a JSON object")
    nid = payload.get("id")
    _require(_is_str(nid), "network id must be a non-empty string")

    raw_nodes = payload.get("nodes")
    _require(isinstance(raw_nodes, list) and raw_nodes,
             "nodes must be a non-empty list")
    nodes = []
    for node in raw_nodes:
        _require(_is_str(node), "every node id must be a non-empty string")
        _require(node not in nodes, "duplicate node id %r" % node)
        nodes.append(node)
    _require(len(nodes) <= MAX_NODES,
             "a network has at most %d nodes" % MAX_NODES)
    node_set = set(nodes)

    def parse_ref_list(field, limit):
        entries = payload.get(field)
        _require(isinstance(entries, list) and entries,
                 "%s must be a non-empty list" % field)
        _require(len(entries) <= limit,
                 "at most %d entries in %s" % (limit, field))
        return entries

    sources = {}
    for entry in parse_ref_list("sources", MAX_NODES):
        _require(isinstance(entry, dict), "each source is an object")
        sid = entry.get("id")
        supply = entry.get("supply")
        _require(_is_str(sid) and sid in node_set,
                 "source id must reference a registered node")
        _require(sid not in sources, "duplicate source %r" % sid)
        _require(_is_int(supply) and supply >= 0,
                 "supply for %r must be a non-negative integer" % sid)
        sources[sid] = supply

    raw_demands = payload.get("demands", [])
    _require(isinstance(raw_demands, list), "demands must be a list")
    demands = {}
    for entry in raw_demands:
        _require(isinstance(entry, dict), "each demand is an object")
        did = entry.get("id")
        amount = entry.get("demand")
        _require(_is_str(did) and did in node_set,
                 "demand id must reference a registered node")
        _require(did not in demands, "duplicate demand for %r" % did)
        _require(_is_int(amount) and amount >= 0,
                 "demand for %r must be a non-negative integer" % did)
        demands[did] = amount

    raw_pipes = parse_ref_list("pipes", MAX_PIPES)
    pipes = []
    pipe_ids = set()
    for entry in raw_pipes:
        _require(isinstance(entry, dict), "each pipe is an object")
        pid = entry.get("id")
        start = entry.get("from")
        end = entry.get("to")
        capacity = entry.get("capacity")
        _require(_is_str(pid), "pipe id must be a non-empty string")
        _require(pid not in pipe_ids, "duplicate pipe id %r" % pid)
        pipe_ids.add(pid)
        _require(_is_str(start) and start in node_set,
                 "pipe %r starts at an unknown node" % pid)
        _require(_is_str(end) and end in node_set,
                 "pipe %r ends at an unknown node" % pid)
        _require(start != end, "self-loops are not allowed (pipe %r)" % pid)
        _require(_is_int(capacity) and capacity > 0,
                 "pipe %r capacity must be a positive integer" % pid)
        valve = entry.get("valve")
        _require(valve is None or _is_str(valve),
                 "pipe %r valve must be a valve id or null" % pid)
        pipes.append({"id": pid, "from": start, "to": end,
                      "capacity": capacity, "valve": valve})

    raw_valves = payload.get("valves", [])
    _require(isinstance(raw_valves, list), "valves must be a list")
    _require(len(raw_valves) <= MAX_VALVES,
             "at most %d valves" % MAX_VALVES)
    valves = []
    valve_ids = set()
    claimed_pipes = set()
    remote_count = 0
    for entry in raw_valves:
        _require(isinstance(entry, dict), "each valve is an object")
        vid = entry.get("id")
        pipe_id = entry.get("pipe")
        remote = entry.get("remote", False)
        readable = entry.get("readable", False)
        _require(_is_str(vid), "valve id must be a non-empty string")
        _require(vid not in valve_ids, "duplicate valve id %r" % vid)
        valve_ids.add(vid)
        _require(_is_str(pipe_id) and pipe_id in pipe_ids,
                 "valve %r must reference a registered pipe" % vid)
        _require(pipe_id not in claimed_pipes,
                 "pipe %r already carries a valve" % pipe_id)
        claimed_pipes.add(pipe_id)
        _require(isinstance(remote, bool) and isinstance(readable, bool),
                 "remote/readable flags for %r must be booleans" % vid)
        if remote:
            remote_count += 1
        valves.append({"id": vid, "pipe": pipe_id,
                       "remote": remote, "readable": readable})
    _require(remote_count <= MAX_REMOTE_VALVES,
             "at most %d remotely controllable valves" % MAX_REMOTE_VALVES)
    for pipe in pipes:
        if pipe["valve"] is not None:
            _require(pipe["valve"] in valve_ids,
                     "pipe %r references an unknown valve" % pipe["id"])
            _require(pipe["id"] == next(
                v["pipe"] for v in valves if v["id"] == pipe["valve"]),
                "valve/pipe linkage is inconsistent for %r" % pipe["id"])

    raw_configs = parse_ref_list("configurations", MAX_CONFIGURATIONS)
    configurations = []
    config_ids = set()
    for entry in raw_configs:
        _require(isinstance(entry, dict), "each configuration is an object")
        cid = entry.get("id")
        positions = entry.get("positions")
        _require(_is_str(cid), "configuration id must be a non-empty string")
        _require(cid not in config_ids, "duplicate configuration id %r" % cid)
        config_ids.add(cid)
        _require(isinstance(positions, dict),
                 "configuration %r needs a positions object" % cid)
        _require(set(positions.keys()) == valve_ids,
                 "configuration %r must give one position for every valve" % cid)
        clean = {}
        for vid in [v["id"] for v in valves]:
            value = positions[vid]
            _require(value in POSITIONS,
                     "valve %r position must be open or closed" % vid)
            clean[vid] = value
        configurations.append({"id": cid, "positions": clean})

    actual = payload.get("actual_configuration")
    if actual is not None:
        _require(_is_str(actual) and actual in config_ids,
                 "actual_configuration must reference a registered configuration")

    return NetworkSpec(nid, nodes, sources, pipes, valves, configurations), demands
