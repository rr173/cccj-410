"""Simulated irrigation shift (dispatch session) workflow.

A park opens a *dispatch session* against the topology of a site already
registered through the maintenance service (``POST /networks``).  At opening
the operator fixes, for every consecutive integer period (at most 16):

* the per-source supply upper bound (non-negative integer);
* the per-pipe available capacity (non-negative integer, zero allowed);
* which nodes hold a reservoir (at most 2), its capacity and opening stock.

All quantities -- supply withdrawals, pipe flows, deliveries and storage --
are non-negative integers.  Reservations name a receiving node, an inclusive
first/last acceptable period and a positive integer total; they may be split
into several installments inside their window.  Only reservoirs carry water
across periods; end-of-period stock stays within ``[0, capacity]`` and the
last period may leave water behind.

State machine per session
-------------------------

    open --+--> claim (held sheet for the current period)
           |        |--> confirm  -> actual deliveries/stocks booked,
           |        |               cursor advances, receipt issued
           |        |--> withdraw -> sheet id dead, may claim again
           |        +--> (while held) add reservation / cancel guarded
           +--> reservations may be added or cancelled any time

A new reservation is accepted only when the remaining periods can jointly
fulfill every active reservation.  While a sheet is held its current-period
numbers are fixed, so admission reasons about that sheet's commitments and
the stocks it will leave for the next period.  A cancellation that would make
the held sheet deliver to the cancelled remainder is rejected until the sheet
is withdrawn.

Persistence mirrors ``maintenance.py``: the whole session graph is atomically
written to one JSON file after every mutation, so a restart resumes claiming,
confirming and withdrawing and historical receipts stay queryable by sheet id.

The multi-period problem is an integral feasible flow on a *time-expanded
network*.  Opening reservoir stocks are fixed node supplies and reservation
totals are fixed collector edges; both are handled with the standard
lower-bound circulation transformation solved by the same Dinic max-flow
implementation used by the maintenance side.  Every extracted assignment is
then re-checked against the original conservation/capacity/stock rules before
a sheet is emitted.
"""

import copy
import json
import os
import threading

from .network import MAX_NODES, MAX_PIPES, Dinic
from .service import ServiceError

MAX_PERIODS = 16
MAX_RESERVOIRS = 2
MAX_RESERVATIONS = 40

SESSION_PREFIXES = ("sessions", "shifts", "dispatch-sessions", "dispatch")


# --------------------------------------------------------------------- parsing
def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _is_str(value):
    return isinstance(value, str) and bool(value)


def _bad(code, message, details=None, status=422):
    return ServiceError(status, code, message, details or {})


def normalize_periods(payload):
    """Return the ordered list of consecutive integer period labels."""
    if "periods" in payload and payload["periods"] is not None:
        raw = payload["periods"]
        # Convenience form: "periods": 4 means four periods starting at 1.
        if _is_int(raw):
            if not (1 <= raw <= MAX_PERIODS):
                raise _bad("period_limit",
                           "a session covers at most %d consecutive periods"
                           % MAX_PERIODS)
            start = payload.get("start_period", payload.get("start", 1))
            if not _is_int(start):
                raise _bad("bad_periods", "start_period must be an integer")
            return [start + i for i in range(raw)]
        if not isinstance(raw, list) or not raw:
            raise _bad("bad_periods", "periods must be a non-empty list of integers")
        labels = []
        for label in raw:
            if not _is_int(label):
                raise _bad("bad_periods", "every period label must be an integer")
            labels.append(label)
        if len(labels) > MAX_PERIODS:
            raise _bad("period_limit",
                       "a session covers at most %d consecutive periods" % MAX_PERIODS)
        for i in range(1, len(labels)):
            if labels[i] != labels[i - 1] + 1:
                raise _bad("bad_periods",
                           "period labels must be consecutive integers: %s" % labels)
        return labels

    count = payload.get("period_count", payload.get("horizon"))
    if count is None:
        raise _bad("missing_periods",
                   "provide either 'periods' (consecutive integer labels) or "
                   "'period_count'")
    if not _is_int(count) or not (1 <= count <= MAX_PERIODS):
        raise _bad("period_limit",
                   "period_count must be an integer between 1 and %d" % MAX_PERIODS)
    start = payload.get("start_period", payload.get("start", 1))
    if not _is_int(start):
        raise _bad("bad_periods", "start_period must be an integer")
    return [start + i for i in range(count)]


def _period_map(value, labels, required_ids, field):
    """Normalize per-period capacities into ``list[dict[id, int]]``.

    Accepted shapes:

    * ``{"1": {"S": 10}, "2": {"S": 8}}`` keyed by period label;
    * ``[{"S": 10}, {"S": 8}]`` -- one map per period, aligned with labels;
    * ``[{"id": "S", "caps": [10, 8]}, ...]`` via the ``*_capacities`` form.
    """
    if value is None:
        raise _bad("missing_capacity",
                   "%s is required for every registered source/pipe in every "
                   "period" % field)
    required = list(required_ids)
    required_set = set(required)
    out = [{} for _ in labels]

    if isinstance(value, dict):
        for j, label in enumerate(labels):
            entry = value.get(str(label), value.get(label))
            if not isinstance(entry, dict):
                raise _bad("missing_capacity",
                           "%s has no entry for period %r" % (field, label))
            for key, amount in entry.items():
                if key not in required_set:
                    raise _bad("unknown_capacity_id",
                               "%s references unknown id %r" % (field, key))
                if not _is_int(amount) or amount < 0:
                    raise _bad("bad_capacity",
                               "%s[%r][%r] must be a non-negative integer"
                               % (field, label, key))
                out[j][key] = amount
    elif isinstance(value, list):
        if len(value) == len(labels) and all(isinstance(item, dict) for item in value) \
                and all(("id" not in item or "caps" not in item) for item in value):
            # One per-period map per period.
            for j, entry in enumerate(value):
                for key, amount in entry.items():
                    if key not in required_set:
                        raise _bad("unknown_capacity_id",
                                   "%s period %d references unknown id %r"
                                   % (field, j + 1, key))
                    if not _is_int(amount) or amount < 0:
                        raise _bad("bad_capacity",
                                   "%s[%d][%r] must be a non-negative integer"
                                   % (field, j + 1, key))
                    out[j][key] = amount
        else:
            # Per-element series: [{"id": ..., "caps": [per period]}].
            seen = set()
            for entry in value:
                if not isinstance(entry, dict) or not _is_str(entry.get("id")) \
                        or not isinstance(entry.get("caps"), list):
                    raise _bad("bad_capacity",
                               "%s list entries must be {id, caps:[...]} or "
                               "per-period maps" % field)
                eid = entry["id"]
                if eid not in required_set:
                    raise _bad("unknown_capacity_id",
                               "%s references unknown id %r" % (field, eid))
                if eid in seen:
                    raise _bad("duplicate_capacity",
                               "duplicate %s entry for %r" % (field, eid))
                seen.add(eid)
                caps = entry["caps"]
                if len(caps) != len(labels):
                    raise _bad("bad_capacity",
                               "%s[%r].caps must have one value per period"
                               % (field, eid))
                for j, amount in enumerate(caps):
                    if not _is_int(amount) or amount < 0:
                        raise _bad("bad_capacity",
                                   "%s[%r] period %d must be a non-negative "
                                   "integer" % (field, eid, j + 1))
                    out[j][eid] = amount
    else:
        raise _bad("bad_capacity", "%s must be an object or a list" % field)

    for j, label in enumerate(labels):
        missing = [eid for eid in required if eid not in out[j]]
        if missing:
            raise _bad("missing_capacity",
                       "%s for period %r is missing ids %s"
                       % (field, label, ", ".join(missing)))
    return out


def normalize_reservoirs(payload, nodes):
    raw = payload.get("reservoirs", [])
    if raw is None:
        raw = []
    if not isinstance(raw, list):
        raise _bad("bad_reservoir", "reservoirs must be a list")
    if len(raw) > MAX_RESERVOIRS:
        raise _bad("reservoir_limit",
                   "a session has at most %d reservoirs" % MAX_RESERVOIRS)
    node_set = set(nodes)
    out = []
    seen_nodes = set()
    for entry in raw:
        if not isinstance(entry, dict):
            raise _bad("bad_reservoir", "each reservoir must be an object")
        node = entry.get("node")
        capacity = entry.get("capacity")
        initial = entry.get("initial", entry.get("opening", 0))
        if not _is_str(node) or node not in node_set:
            raise _bad("unknown_node",
                       "reservoir node %r is not a network node" % node)
        if node in seen_nodes:
            raise _bad("duplicate_reservoir",
                       "node %r already has a reservoir" % node)
        if not _is_int(capacity) or capacity < 0:
            raise _bad("bad_reservoir",
                       "reservoir %r capacity must be a non-negative integer" % node)
        if not _is_int(initial) or initial < 0:
            raise _bad("bad_reservoir",
                       "reservoir %r opening stock must be a non-negative "
                       "integer" % node)
        if initial > capacity:
            raise _bad("bad_reservoir",
                       "reservoir %r opening stock %d exceeds capacity %d"
                       % (node, initial, capacity))
        seen_nodes.add(node)
        out.append({"node": node, "capacity": capacity, "initial": initial})
    return out


def parse_reservation(payload, sess, existing_ids):
    """Validate a reservation creation payload against a session."""
    if not isinstance(payload, dict):
        raise _bad("invalid_reservation", "reservation must be a JSON object")
    rid = payload.get("id")
    if rid is not None:
        if not _is_str(rid):
            raise _bad("invalid_reservation", "reservation id must be a string")
        if rid in existing_ids:
            raise _bad("duplicate_reservation",
                       "reservation id %r already exists" % rid)
    node = payload.get("node")
    if not _is_str(node) or node not in sess["topology"]["nodes"]:
        raise _bad("unknown_node",
                   "receiving node %r is not part of the registered network" % node)
    first = payload.get("first_period",
                        payload.get("start_period",
                                    payload.get("first", payload.get("start"))))
    last = payload.get("last_period",
                       payload.get("end_period",
                                  payload.get("last", payload.get("end"))))
    if not _is_int(first) or not _is_int(last):
        raise _bad("bad_window",
                   "first_period and last_period must be integers")
    labels = sess["periods"]
    label_set = set(labels)
    if first not in label_set or last not in label_set:
        raise _bad("bad_window",
                   "receipt window %d..%d must lie within the session periods %s"
                   % (first, last, labels))
    if first > last:
        raise _bad("bad_window", "first_period must be <= last_period")
    total = payload.get("total", payload.get("amount"))
    if not _is_int(total) or total <= 0:
        raise _bad("bad_total", "reservation total must be a positive integer")
    return {
        "id": rid,
        "node": node,
        "first_period": first,
        "last_period": last,
        "first_index": labels.index(first),
        "last_index": labels.index(last),
        "total": total,
    }


# ----------------------------------------------------------------------- solver
def solve_horizon(*, nodes, source_ids, pipes, length, src_caps, pipe_caps,
                  reservoirs, demands):
    """Find one integral feasible assignment for a suffix of periods.

    Parameters
    ----------
    nodes : list[str]               all network node ids (index order)
    source_ids : list[str]          source node ids
    pipes : list[dict]              ``{"id","from","to"}``
    length : int                    number of suffix periods L (>= 1)
    src_caps : list[dict]           per local period ``{source_id: cap}``
    pipe_caps : list[dict]          per local period ``{pipe_id: cap}``
    reservoirs : list[dict]         ``{"node","capacity","stock"}`` where
                                    ``stock`` is the fixed opening stock at
                                    local period 0
    demands : list[dict]            ``{"id","node","windows":[local j...],"qty"}``

    Returns a plan dict with per-period maps, or ``None`` when no integral
    feasible assignment exists.  The problem is a lower-bound circulation on
    the time-expanded graph; all capacities/lower bounds are integers so the
    Dinic flow is integral.
    """
    n = len(nodes)
    index = {node: i for i, node in enumerate(nodes)}
    r_count = len(demands)
    ground = n * length
    r_base = ground + 1
    ss = r_base + r_count
    tt = ss + 1
    size = tt + 1
    dinic = Dinic(size)
    bal = [0] * size
    refs = []  # (tag, ref, low, high)

    def add_edge(u, v, low, high, tag=None):
        residual = high - low
        if residual < 0:
            raise ValueError("lower bound exceeds upper bound")
        dinic.add_edge(u, v, residual)
        ref = dinic.graph[u][-1]
        bal[u] -= low
        bal[v] += low
        if tag is not None:
            refs.append((tag, ref, low, high))
        return ref

    def tnode(node, j):
        return j * n + index[node]

    # Source withdrawals: ground -> (source, period), optional up to cap.
    for j in range(length):
        for sid in source_ids:
            add_edge(ground, tnode(sid, j), 0, int(src_caps[j].get(sid, 0)),
                     tag=("intake", j, sid))

    # Pipes inside each period.
    for j in range(length):
        for pipe in pipes:
            pid = pipe["id"]
            add_edge(tnode(pipe["from"], j), tnode(pipe["to"], j),
                     0, int(pipe_caps[j].get(pid, 0)),
                     tag=("flow", j, pid))

    # Reservoir inventory: opening stock is a fixed supply ground -> (node,0);
    # carry edges are the end-of-period stocks; the last layer can leave water
    # via the optional final-storage edge to ground.
    for k, res in enumerate(reservoirs):
        node = res["node"]
        cap = int(res["capacity"])
        stock = int(res["stock"])
        add_edge(ground, tnode(node, 0), stock, stock, tag=("init", k))
        for j in range(length - 1):
            add_edge(tnode(node, j), tnode(node, j + 1), 0, cap,
                     tag=("carry", k, j))
        add_edge(tnode(node, length - 1), ground, 0, cap,
                 tag=("final", k))

    # Reservations: per allowed window edge into a collector, then a fixed
    # collector -> ground edge equal to the remaining quantity.
    for ri, dem in enumerate(demands):
        rnode = r_base + ri
        qty = int(dem["qty"])
        add_edge(rnode, ground, qty, qty, tag=("demand", dem["id"]))
        for j in dem["windows"]:
            add_edge(tnode(dem["node"], j), rnode, 0, qty,
                     tag=("delivery", j, dem["id"]))

    # Lower-bound circulation transform: balance auxiliaries via SS/TT.
    required = 0
    for v in range(ground + 1 + r_count):
        if bal[v] > 0:
            dinic.add_edge(ss, v, bal[v])
            required += bal[v]
        elif bal[v] < 0:
            dinic.add_edge(v, tt, -bal[v])
    if dinic.max_flow(ss, tt) != required:
        return None

    intakes = [{} for _ in range(length)]
    flows = [{} for _ in range(length)]
    deliveries = [dict() for _ in range(length)]
    end_stocks = [dict() for _ in range(length)]
    for tag, ref, low, high in refs:
        sent_net = low + (high - low) - ref[2]
        if sent_net < 0:
            sent_net = 0
        kind = tag[0]
        if kind == "intake":
            _, j, sid = tag
            intakes[j][sid] = int(sent_net)
        elif kind == "flow":
            _, j, pid = tag
            flows[j][pid] = int(sent_net)
        elif kind == "delivery":
            _, j, rid = tag
            if sent_net:
                deliveries[j][rid] = int(sent_net)
        elif kind == "carry":
            _, k, j = tag
            end_stocks[j][k] = int(sent_net)
        elif kind == "final":
            _, k = tag
            end_stocks[length - 1][k] = int(sent_net)
        # "init" and "demand" are fixed and not needed in the report.

    plan = {"intakes": intakes, "flows": flows,
            "deliveries": deliveries, "end_stocks": end_stocks}
    if not _verify_plan(nodes, source_ids, pipes, length, src_caps, pipe_caps,
                       reservoirs, demands, plan):
        return None
    return plan


def _verify_plan(nodes, source_ids, pipes, length, src_caps, pipe_caps,
                 reservoirs, demands, plan):
    """Independent逐条复核 of a extracted assignment against the rules."""
    index = {node: i for i, node in enumerate(nodes)}
    source_set = set(source_ids)
    res_at = {res["node"]: k for k, res in enumerate(reservoirs)}
    pipe_in = {node: [] for node in nodes}
    pipe_out = {node: [] for node in nodes}
    for pipe in pipes:
        pipe_out[pipe["from"]].append(pipe)
        pipe_in[pipe["to"]].append(pipe)

    delivered_total = {d["id"]: 0 for d in demands}
    for j in range(length):
        for sid in source_ids:
            amount = plan["intakes"][j].get(sid, 0)
            if not _is_int(amount) or amount < 0 or amount > src_caps[j].get(sid, 0):
                return False
        for pipe in pipes:
            pid = pipe["id"]
            amount = plan["flows"][j].get(pid, 0)
            if not _is_int(amount) or amount < 0 \
                    or amount > pipe_caps[j].get(pid, 0):
                return False
        for dem in demands:
            amount = plan["deliveries"][j].get(dem["id"], 0)
            if amount < 0:
                return False
            if amount and j not in dem["windows"]:
                return False
            delivered_total[dem["id"]] += amount
        for k, res in enumerate(reservoirs):
            z = plan["end_stocks"][j].get(k, 0)
            if not _is_int(z) or z < 0 or z > int(res["capacity"]):
                return False

        # Node conservation with the true opening / previous end stock.
        for node in nodes:
            inflow = sum(plan["flows"][j].get(p["id"], 0)
                         for p in pipe_in[node])
            outflow = sum(plan["flows"][j].get(p["id"], 0)
                          for p in pipe_out[node])
            if node in source_set:
                inflow += plan["intakes"][j].get(node, 0)
            if node in res_at:
                k = res_at[node]
                if j == 0:
                    inflow += int(reservoirs[k]["stock"])
                else:
                    inflow += plan["end_stocks"][j - 1].get(k, 0)
                outflow += plan["end_stocks"][j].get(k, 0)
            for dem in demands:
                if dem["node"] == node:
                    outflow += plan["deliveries"][j].get(dem["id"], 0)
            if inflow != outflow:
                return False

    for dem in demands:
        if delivered_total[dem["id"]] != int(dem["qty"]):
            return False
    return True


# --------------------------------------------------------------------- service
class DispatchService:
    """Owns all dispatch sessions; one lock gives serializable operations."""

    def __init__(self, maintenance=None, state_path=None):
        self.maintenance = maintenance
        self.state_path = state_path
        self.sessions = {}
        self.lock = threading.RLock()
        if state_path and os.path.exists(state_path):
            self._load()

    # ------------------------------------------------------------- opening
    def open_session(self, payload):
        if not isinstance(payload, dict):
            raise _bad("invalid_session", "session registration must be a JSON object")
        sid = payload.get("id")
        if not _is_str(sid):
            raise _bad("invalid_session", "session id must be a non-empty string")
        topology = self._inline_topology(payload)
        if topology is not None:
            network_id = payload.get("network_id") or topology["network_id"]
        else:
            network_id = payload.get("network_id", payload.get("network"))
            if not _is_str(network_id):
                raise _bad("missing_network",
                           "network_id must reference a registered /networks site "
                           "(or provide an inline 'topology')")
            topology = self._topology(network_id)
        labels = normalize_periods(payload)
        src_caps = _period_map(
            payload.get("source_caps", payload.get("source_limits")),
            labels, topology["sources"], "source_caps")
        pipe_caps = _period_map(
            payload.get("pipe_caps", payload.get("pipe_limits")),
            labels, [p["id"] for p in topology["pipes"]], "pipe_caps")
        reservoirs = normalize_reservoirs(payload, topology["nodes"])

        with self.lock:
            if sid in self.sessions:
                raise ServiceError(409, "session_exists",
                                   "dispatch session %r is already open" % sid)
            sess = {
                "id": sid,
                "network_id": network_id,
                "status": "running",
                "periods": labels,
                "topology": topology,
                "src_caps": src_caps,
                "pipe_caps": pipe_caps,
                "reservoirs": reservoirs,
                "stocks": {r["node"]: r["initial"] for r in reservoirs},
                "cursor": 0,
                "reservations": [],
                "sheets": [],
                "held_sheet_id": None,
                "receipts": [],
                "counters": {"sheet": 0, "resv": 0, "event": 0},
            }
            self.sessions[sid] = sess
            self._save()
            return self.session_snapshot(sid)

    def _inline_topology(self, payload):
        """Optional self-contained topology for callers without a registry.

        The supported path reuses a registered /networks site; this fallback
        lets a standalone DispatchService open a session from an explicit
        ``topology`` object of the same node/source/pipe shape.
        """
        raw = payload.get("topology")
        if raw is None:
            return None
        if not isinstance(raw, dict):
            raise _bad("invalid_topology", "topology must be an object")
        raw_nodes = raw.get("nodes")
        if not isinstance(raw_nodes, list) or not raw_nodes:
            raise _bad("invalid_topology", "topology.nodes must be a non-empty list")
        nodes = []
        for node in raw_nodes:
            if not _is_str(node) or node in nodes:
                raise _bad("invalid_topology",
                           "topology node ids must be unique non-empty strings")
            nodes.append(node)
        if len(nodes) > MAX_NODES:
            raise _bad("invalid_topology", "topology has at most %d nodes" % MAX_NODES)
        node_set = set(nodes)

        source_ids = []
        for entry in raw.get("sources", []):
            sid = entry.get("id") if isinstance(entry, dict) else entry
            if not _is_str(sid) or sid not in node_set or sid in source_ids:
                raise _bad("invalid_topology",
                           "topology source must reference a unique node")
            source_ids.append(sid)
        if not source_ids:
            raise _bad("invalid_topology", "topology needs at least one source")

        pipes = []
        pipe_ids = set()
        for entry in raw.get("pipes", []):
            if not isinstance(entry, dict):
                raise _bad("invalid_topology", "topology pipe must be an object")
            pid = entry.get("id")
            start, end = entry.get("from"), entry.get("to")
            if not _is_str(pid) or pid in pipe_ids:
                raise _bad("invalid_topology", "topology pipe id must be unique")
            if not _is_str(start) or start not in node_set \
                    or not _is_str(end) or end not in node_set or start == end:
                raise _bad("invalid_topology",
                           "topology pipe %r has invalid endpoints" % pid)
            pipe_ids.add(pid)
            pipes.append({"id": pid, "from": start, "to": end})
        if not pipes:
            raise _bad("invalid_topology", "topology needs at least one pipe")
        if len(pipes) > MAX_PIPES:
            raise _bad("invalid_topology", "topology has at most %d pipes" % MAX_PIPES)
        return {"network_id": _is_str(raw.get("id")) and raw["id"]
                or payload.get("id") or "inline",
                "nodes": nodes, "sources": source_ids, "pipes": pipes}

    def _topology(self, network_id):
        if self.maintenance is None:
            raise ServiceError(
                503, "network_registry_unavailable",
                "dispatch needs the maintenance registry of registered sites")
        state = self.maintenance.networks.get(network_id)
        if state is None:
            raise ServiceError(
                404, "unknown_network",
                "no registered site named %r; register the topology with "
                "POST /networks first" % network_id)
        spec = state.spec
        return {
            "network_id": spec.id,
            "nodes": list(spec.nodes),
            "sources": list(spec.sources.keys()),
            "pipes": [{"id": p["id"], "from": p["from"], "to": p["to"]}
                      for p in spec.pipes],
        }

    # -------------------------------------------------------------- queries
    def list_sessions(self, network_id=None):
        with self.lock:
            out = []
            for sess in self.sessions.values():
                if network_id is not None and sess["network_id"] != network_id:
                    continue
                held = self._held(sess)
                out.append({
                    "id": sess["id"],
                    "network_id": sess["network_id"],
                    "status": sess["status"],
                    "periods": list(sess["periods"]),
                    "cursor": sess["cursor"],
                    "current_period": (sess["periods"][sess["cursor"]]
                                       if sess["cursor"] < len(sess["periods"])
                                       else None),
                    "reservations": len(sess["reservations"]),
                    "active_reservations": sum(
                        1 for r in sess["reservations"] if r["status"] == "active"),
                    "held_sheet_id": held["id"] if held else None,
                    "executed_sheets": sum(1 for s in sess["sheets"]
                                           if s["status"] == "executed"),
                    "receipts": len(sess["receipts"]),
                })
            return {"sessions": out}

    def session_snapshot(self, sid):
        with self.lock:
            sess = self._get(sid)
            return self._snapshot(sess)

    def reservation_state(self, sid, rid):
        with self.lock:
            sess = self._get(sid)
            return self._reservation_snapshot(self._reservation(sess, rid))

    def get_sheet(self, sid, sheet_id):
        with self.lock:
            sess = self._get(sid)
            return self._sheet_snapshot(self._sheet(sess, sheet_id))

    def held_sheet(self, sid):
        with self.lock:
            sess = self._get(sid)
            sheet = self._held(sess)
            return {"held_sheet": self._sheet_snapshot(sheet) if sheet else None}

    def list_receipts(self, sid):
        with self.lock:
            sess = self._get(sid)
            return {"receipts": copy.deepcopy(sess["receipts"])}

    def get_receipt(self, sid, sheet_id):
        with self.lock:
            sess = self._get(sid)
            sheet = self._sheet(sess, sheet_id)
            if sheet.get("receipt") is None:
                raise ServiceError(404, "receipt_not_found",
                                   "sheet %r has not been executed" % sheet_id)
            return {"receipt": copy.deepcopy(sheet["receipt"])}

    # --------------------------------------------------------- reservations
    def add_reservation(self, sid, payload):
        with self.lock:
            sess = self._get(sid)
            if sess["status"] == "completed" or sess["cursor"] >= len(sess["periods"]):
                raise ServiceError(409, "session_completed",
                                   "all periods of session %r have been executed" % sid)
            existing_ids = {r["id"] for r in sess["reservations"] if r["id"]}
            parsed = parse_reservation(payload, sess, existing_ids)
            if len(sess["reservations"]) >= MAX_RESERVATIONS:
                raise ServiceError(409, "reservation_limit",
                                   "a session accepts at most %d reservations"
                                   % MAX_RESERVATIONS)
            rid = parsed["id"]
            if rid is None:
                while True:
                    sess["counters"]["resv"] += 1
                    candidate = "resv-%04d" % sess["counters"]["resv"]
                    if candidate not in existing_ids:
                        rid = candidate
                        break
            record = {
                "id": rid,
                "node": parsed["node"],
                "first_period": parsed["first_period"],
                "last_period": parsed["last_period"],
                "first_index": parsed["first_index"],
                "last_index": parsed["last_index"],
                "total": parsed["total"],
                "delivered": 0,
                "canceled": 0,
                "status": "active",
                "deliveries": [],
            }
            held = self._held(sess)
            if held is None:
                feasible = self._feasible_from_current(sess, extra=record)
            else:
                feasible = self._feasible_with_held(sess, held, record)
            if not feasible:
                raise ServiceError(
                    409, "reservation_infeasible",
                    "the remaining periods cannot jointly fulfill every active "
                    "reservation including %r; the reservation is not confirmed "
                    % rid,
                    {"reservation": rid,
                     "reason": "no_feasible_continuation"})
            sess["reservations"].append(record)
            self._save()
            return self._reservation_snapshot(record)

    def cancel_reservation(self, sid, rid):
        with self.lock:
            sess = self._get(sid)
            record = self._reservation(sess, rid)
            if record["status"] == "canceled":
                raise ServiceError(409, "reservation_canceled",
                                   "reservation %r is already canceled" % rid)
            if record["delivered"] >= record["total"]:
                raise ServiceError(409, "nothing_to_cancel",
                                   "reservation %r is fully delivered" % rid)
            held = self._held(sess)
            planned = held["deliveries"].get(rid, 0) if held else 0
            if planned > 0:
                raise ServiceError(
                    409, "withdraw_sheet_required",
                    "the held sheet %r still delivers %d to reservation %r; "
                    "withdraw the sheet before canceling its undelivered part"
                    % (held["id"], planned, rid),
                    {"sheet_id": held["id"], "reservation": rid,
                     "planned_delivery": planned})
            record["canceled"] = record["total"] - record["delivered"]
            record["status"] = "canceled"
            record["cancel_seq"] = self._next_event(sess)
            self._save()
            return self._reservation_snapshot(record)

    # ---------------------------------------------------------------- sheets
    def claim_sheet(self, sid):
        with self.lock:
            sess = self._get(sid)
            cur = sess["cursor"]
            if cur >= len(sess["periods"]):
                raise ServiceError(409, "session_completed",
                                   "every period has already been executed")
            held = self._held(sess)
            if held is not None:
                raise ServiceError(409, "sheet_already_held",
                                   "one valid sheet per period; confirm or "
                                   "withdraw %r first" % held["id"],
                                   {"sheet_id": held["id"]})
            demands = []
            for r in sess["reservations"]:
                if r["status"] != "active":
                    continue
                qty = r["total"] - r["delivered"]
                if qty <= 0:
                    continue
                demands.append({"id": r["id"], "node": r["node"],
                               "lo": r["first_index"], "hi": r["last_index"],
                               "qty": qty})
            stocks = [sess["stocks"][rs["node"]] for rs in sess["reservoirs"]]
            plan = self._solve_suffix(sess, cur, stocks, demands)
            if plan is None:
                raise ServiceError(
                    409, "no_feasible_sheet",
                    "no executable sheet can leave a fulfillable continuation "
                    "for all remaining reservations")
            sess["counters"]["sheet"] += 1
            sheet_id = "sheet-%04d" % sess["counters"]["sheet"]
            sheet = {
                "id": sheet_id,
                "session_id": sid,
                "period_index": cur,
                "period": sess["periods"][cur],
                "status": "held",
                "intakes": {sid_: plan["intakes"][0].get(sid_, 0)
                            for sid_ in sess["topology"]["sources"]},
                "flows": {p["id"]: plan["flows"][0].get(p["id"], 0)
                          for p in sess["topology"]["pipes"]},
                "deliveries": dict(plan["deliveries"][0]),
                "end_storage": {rs["node"]: plan["end_stocks"][0][k]
                                for k, rs in enumerate(sess["reservoirs"])},
                "claim_seq": self._next_event(sess),
                "receipt": None,
            }
            sess["sheets"].append(sheet)
            sess["held_sheet_id"] = sheet_id
            self._save()
            return {"sheet": self._sheet_snapshot(sheet),
                    "session": self._session_summary(sess)}

    def confirm_sheet(self, sid, sheet_id):
        with self.lock:
            sess = self._get(sid)
            sheet = self._sheet(sess, sheet_id)
            if sheet["status"] == "executed":
                # Repeating confirmation returns the original receipt and never
                # advances the period again.
                return {"receipt": copy.deepcopy(sheet["receipt"]),
                        "idempotent": True,
                        "sheet": self._sheet_snapshot(sheet),
                        "session": self._session_summary(sess)}
            if sheet["status"] == "withdrawn":
                raise ServiceError(409, "sheet_withdrawn",
                                   "sheet %r was withdrawn and cannot be "
                                   "executed" % sheet_id)
            if sess.get("held_sheet_id") != sheet["id"]:
                raise ServiceError(409, "sheet_not_held",
                                   "sheet %r is not the current held sheet" % sheet_id)
            cur = sheet["period_index"]
            if cur != sess["cursor"]:
                raise ServiceError(409, "sheet_stale",
                                   "sheet %r belongs to an already advanced period"
                                   % sheet_id)

            # Validate the whole sheet against the current state BEFORE any
            # mutation, so a rejected confirmation leaves no partial change.
            planned = []
            for rid, amount in sorted(sheet["deliveries"].items()):
                record = next((r for r in sess["reservations"] if r["id"] == rid), None)
                if record is None or record["status"] != "active":
                    raise ServiceError(409, "sheet_delivery_invalid",
                                       "sheet %r delivers to reservation %r which "
                                       "is no longer active" % (sheet_id, rid))
                if record["delivered"] + amount > record["total"]:
                    raise ServiceError(409, "sheet_delivery_over_total",
                                       "sheet %r over-delivers reservation %r"
                                       % (sheet_id, rid))
                planned.append((record, rid, amount))
            stock_updates = []
            for rs in sess["reservoirs"]:
                node = rs["node"]
                z = sheet["end_storage"].get(node, 0)
                if not _is_int(z) or z < 0 or z > rs["capacity"]:
                    raise ServiceError(409, "bad_end_storage",
                                       "sheet %r leaves reservoir %r at %d outside "
                                       "[0,%d]" % (sheet_id, node, z, rs["capacity"]))
                stock_updates.append((node, z))

            # Commit point: apply deliveries only now -- this is the single
            # place where actual deliveries and reservoir stocks are booked
            # and the period moves.
            delivery_records = []
            for record, rid, amount in planned:
                entry = {
                    "seq": self._next_event(sess),
                    "sheet_id": sheet["id"],
                    "period": sheet["period"],
                    "period_index": cur,
                    "reservation": rid,
                    "node": record["node"],
                    "amount": amount,
                }
                record["deliveries"].append(entry)
                record["delivered"] += amount
                delivery_records.append(entry)
                if record["delivered"] >= record["total"]:
                    record["status"] = "fulfilled"

            for node, z in stock_updates:
                sess["stocks"][node] = z

            sess["cursor"] = cur + 1
            if sess["cursor"] >= len(sess["periods"]):
                sess["status"] = "completed"
            sheet["status"] = "executed"
            receipt = {
                "id": sheet["id"],
                "sheet_id": sheet["id"],
                "session_id": sid,
                "period_index": cur,
                "period": sheet["period"],
                "seq": sess["counters"]["event"],
                "intakes": dict(sheet["intakes"]),
                "flows": dict(sheet["flows"]),
                "deliveries": dict(sheet["deliveries"]),
                "delivery_records": copy.deepcopy(delivery_records),
                "end_storage": dict(sheet["end_storage"]),
                "reservoir_stocks": dict(sess["stocks"]),
                "cursor_after": sess["cursor"],
                "session_status": sess["status"],
            }
            sheet["receipt"] = receipt
            sess["receipts"].append(copy.deepcopy(receipt))
            sess["held_sheet_id"] = None
            self._save()
            return {"receipt": copy.deepcopy(receipt), "idempotent": False,
                    "sheet": self._sheet_snapshot(sheet),
                    "session": self._session_summary(sess)}

    def withdraw_sheet(self, sid, sheet_id):
        with self.lock:
            sess = self._get(sid)
            sheet = self._sheet(sess, sheet_id)
            if sheet["status"] == "executed":
                raise ServiceError(409, "sheet_executed",
                                   "executed sheet %r cannot be withdrawn; its "
                                   "receipt is final" % sheet_id)
            if sheet["status"] == "held":
                sheet["status"] = "withdrawn"
                sheet["withdraw_seq"] = self._next_event(sess)
                if sess.get("held_sheet_id") == sheet["id"]:
                    sess["held_sheet_id"] = None
                self._save()
            return {"sheet": self._sheet_snapshot(sheet)}

    # ----------------------------------------------------------- feasibility
    def _solve_suffix(self, sess, start_idx, stocks, demands):
        if start_idx >= len(sess["periods"]):
            return None
        local_demands = []
        for dem in demands:
            windows = [g - start_idx
                       for g in range(max(dem["lo"], start_idx),
                                      min(dem["hi"], len(sess["periods"]) - 1) + 1)]
            if not windows:
                return None
            local_demands.append({"id": dem["id"], "node": dem["node"],
                                 "windows": windows, "qty": dem["qty"]})
        return solve_horizon(
            nodes=sess["topology"]["nodes"],
            source_ids=sess["topology"]["sources"],
            pipes=sess["topology"]["pipes"],
            length=len(sess["periods"]) - start_idx,
            src_caps=sess["src_caps"][start_idx:],
            pipe_caps=sess["pipe_caps"][start_idx:],
            reservoirs=[{"node": rs["node"], "capacity": rs["capacity"],
                         "stock": stocks[k]}
                        for k, rs in enumerate(sess["reservoirs"])],
            demands=local_demands)

    def _feasible_from_current(self, sess, extra=None):
        cur = sess["cursor"]
        stocks = [sess["stocks"][rs["node"]] for rs in sess["reservoirs"]]
        demands = []
        for r in sess["reservations"]:
            if r["status"] != "active":
                continue
            qty = r["total"] - r["delivered"]
            if qty > 0:
                demands.append({"id": r["id"], "node": r["node"],
                                "lo": r["first_index"], "hi": r["last_index"],
                                "qty": qty})
        if extra is not None:
            demands.append({"id": extra["id"], "node": extra["node"],
                           "lo": extra["first_index"], "hi": extra["last_index"],
                           "qty": extra["total"]})
        return self._solve_suffix(sess, cur, stocks, demands) is not None

    def _feasible_with_held(self, sess, held, extra):
        # The held sheet fixes the current period: credit its committed
        # deliveries and start the suffix at the stocks it will leave.
        cur = sess["cursor"]
        if cur + 1 >= len(sess["periods"]):
            return False
        stocks = [held["end_storage"].get(rs["node"], 0)
                  for rs in sess["reservoirs"]]
        demands = []
        for r in sess["reservations"]:
            if r["status"] != "active":
                continue
            qty = r["total"] - r["delivered"] - held["deliveries"].get(r["id"], 0)
            if qty > 0:
                demands.append({"id": r["id"], "node": r["node"],
                                "lo": r["first_index"], "hi": r["last_index"],
                                "qty": qty})
        demands.append({"id": extra["id"], "node": extra["node"],
                       "lo": extra["first_index"], "hi": extra["last_index"],
                       "qty": extra["total"]})
        return self._solve_suffix(sess, cur + 1, stocks, demands) is not None

    # ------------------------------------------------------------- helpers
    def _next_event(self, sess):
        sess["counters"]["event"] += 1
        return sess["counters"]["event"]

    def _get(self, sid):
        sess = self.sessions.get(sid)
        if sess is None:
            raise ServiceError(404, "session_not_found",
                               "no dispatch session named %r" % sid)
        return sess

    @staticmethod
    def _reservation(sess, rid):
        record = next((r for r in sess["reservations"] if r["id"] == rid), None)
        if record is None:
            raise ServiceError(404, "reservation_not_found",
                               "no reservation %r in session" % rid)
        return record

    @staticmethod
    def _sheet(sess, sheet_id):
        sheet = next((s for s in sess["sheets"] if s["id"] == sheet_id), None)
        if sheet is None:
            raise ServiceError(404, "sheet_not_found",
                               "no sheet %r in session %r" % (sheet_id, sess["id"]))
        return sheet

    @staticmethod
    def _held(sess):
        if sess.get("held_sheet_id"):
            return next((s for s in sess["sheets"]
                         if s["id"] == sess["held_sheet_id"]
                         and s["status"] == "held"), None)
        return None

    def _reservation_snapshot(self, r):
        return {
            "id": r["id"],
            "node": r["node"],
            "first_period": r["first_period"],
            "last_period": r["last_period"],
            "total": r["total"],
            "delivered": r["delivered"],
            "canceled": r["canceled"],
            "remaining": r["total"] - r["delivered"] - r["canceled"],
            "status": r["status"],
            "deliveries": copy.deepcopy(r["deliveries"]),
        }

    def _sheet_snapshot(self, sheet):
        out = {k: copy.deepcopy(v) for k, v in sheet.items()}
        return out

    def _session_summary(self, sess):
        held = self._held(sess)
        return {
            "id": sess["id"],
            "status": sess["status"],
            "periods": list(sess["periods"]),
            "cursor": sess["cursor"],
            "current_period": (sess["periods"][sess["cursor"]]
                               if sess["cursor"] < len(sess["periods"]) else None),
            "stocks": dict(sess["stocks"]),
            "held_sheet_id": held["id"] if held else None,
            "reservation_count": len(sess["reservations"]),
            "receipt_count": len(sess["receipts"]),
        }

    def _snapshot(self, sess):
        held = self._held(sess)
        return {
            "id": sess["id"],
            "network_id": sess["network_id"],
            "status": sess["status"],
            "limits": {"periods": MAX_PERIODS, "reservoirs": MAX_RESERVOIRS,
                       "reservations": MAX_RESERVATIONS,
                       "nodes": len(sess["topology"]["nodes"]),
                       "pipes": len(sess["topology"]["pipes"])},
            "periods": list(sess["periods"]),
            "cursor": sess["cursor"],
            "current_period": (sess["periods"][sess["cursor"]]
                               if sess["cursor"] < len(sess["periods"]) else None),
            "source_caps": copy.deepcopy(sess["src_caps"]),
            "pipe_caps": copy.deepcopy(sess["pipe_caps"]),
            "reservoirs": [dict(r, stock=sess["stocks"][r["node"]])
                           for r in sess["reservoirs"]],
            "stocks": dict(sess["stocks"]),
            "reservations": [self._reservation_snapshot(r)
                             for r in sess["reservations"]],
            "held_sheet": self._sheet_snapshot(held) if held else None,
            "sheets": [self._sheet_snapshot(s) for s in sess["sheets"]],
            "receipts": copy.deepcopy(sess["receipts"]),
        }

    # --------------------------------------------------------- persistence
    def _serialize(self):
        blob = {"version": 1, "sessions": self.sessions}
        section = getattr(self, "waybill_section", None)
        if section is not None:
            blob["waybills_section"] = section()
        return blob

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
        for sid, sess in blob.get("sessions", {}).items():
            sess.setdefault("status", "running")
            sess.setdefault("cursor", 0)
            sess.setdefault("reservations", [])
            sess.setdefault("sheets", [])
            sess.setdefault("held_sheet_id", None)
            sess.setdefault("receipts", [])
            sess.setdefault("counters", {"sheet": 0, "resv": 0, "event": 0})
            sess.setdefault("stocks", {r["node"]: r["initial"]
                                       for r in sess.get("reservoirs", [])})
            self.sessions[sid] = sess

    # Short aliases for callers that prefer the verb forms used in the spec.
    create_session = open_session
    create_reservation = add_reservation
    issue_sheet = claim_sheet
    execute_sheet = confirm_sheet
    revoke_sheet = withdraw_sheet
    get_session = session_snapshot
    list_sessions_for_network = list_sessions
