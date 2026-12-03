"""Estimation and settlement service for a small park irrigation trial.

Only simulated meters exist: an administrator supplies, per window, the plot
caps, the integer readings and the plot list behind every reading.

Terminology used in the code
---------------------------
window      : one reading campaign; at most 12 plots, each cap at most 50.
record      : (set of plots, integer reading); the plots in the set used
              exactly that much water between them.
group       : an arbitrary non-empty set of plots chosen by the billing party.
bill        : the first payment for a (window, group) pair.  Its amount is
              frozen the moment it is handed to the payment end.
adjustment  : any later payment for a group that already has a bill.  Its
              amount is the new pinned group total minus the net of payments
              the payment end has confirmed as actually executed.

Settlement rules implemented here
---------------------------------
* A group may be billed only while its total is the same in every legal
  assignment of the window.
* If any record in the window has no solution, no group in that window is
  settled or adjusted.
* A bill is never altered after emission.  Later reading corrections produce
  increase/decrease items computed against confirmed net receipts.
* While a payment for a group is outstanding (the payment end answers late or
  the confirmation is lost) nothing further is sent for that group, because
  its true previous payment is unknown.  Other groups are unaffected.
* When the outstanding payment is finally known to have been executed, the
  confirmed amount is booked and any difference is sent.  When it is known
  *not* to have been executed the net is left alone and the correct amount is
  sent.
"""

import itertools
import threading
import time

from .payment_sim import KNOWN, NOT_EXECUTED, PENDING, RECEIVED
from .solver import UNKNOWN, Model

MAX_PLOTS = 12
MAX_CAP = 50

# Per-search budget.  Twelve plots with caps of fifty do not allow enumeration
# (up to 51^12 points); the LP relaxation plus branch-and-bound settles the
# instances in this service in well under a second.  These limits are only a
# safety net, and when they trip the service reports "undecided" rather than
# guessing.
SOLVE_TIME_LIMIT = 10.0
FEASIBILITY_TIME_LIMIT = 20.0


class ServiceError(Exception):
    def __init__(self, status, code, message, details=None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details or {}

    def as_dict(self):
        out = {"error": {"code": self.code, "message": self.message}}
        if self.details:
            out["error"]["details"] = self.details
        return out


class GroupState:
    __slots__ = ("key", "plot_ids", "bill", "payments", "net_confirmed",
                 "paused")

    def __init__(self, key, plot_ids):
        self.key = key
        self.plot_ids = plot_ids
        self.bill = None
        self.payments = []
        self.net_confirmed = 0
        self.paused = None

    def has_outstanding(self):
        return any(e["status"] in ("submitting", PENDING) for e in self.payments)


class WindowState:
    __slots__ = ("wid", "plots", "plot_order", "admin_records", "revision",
                 "model", "status", "reason", "groups", "plot_cache",
                 "total_cache", "created_at", "build_fingerprint")

    def __init__(self, wid, plots, plot_order):
        self.wid = wid
        self.plots = plots                 # pid -> cap
        self.plot_order = plot_order       # list of pids
        self.admin_records = []
        self.revision = 0
        self.model = None
        self.status = "new"
        self.reason = None
        self.groups = {}
        self.plot_cache = {}
        self.total_cache = {}
        self.created_at = time.time()
        self.build_fingerprint = None


class SettlementService:
    def __init__(self, simulator):
        self.sim = simulator
        self.gateway = LocalGateway(simulator) if hasattr(simulator, "submit") \
            else simulator
        self.windows = {}
        self.lock = threading.RLock()
        self._seq = itertools.count(1)
        self._payment_map = {}             # payment id -> (wid, key, entry)
        self._events = []                  # pending (payment_id, status)
        self._cv = threading.Condition()
        self._worker = None
        self._stop = False
        if hasattr(simulator, "add_listener"):
            simulator.add_listener(self.on_payment_event)

    # ------------------------------------------------------------- creation
    def create_window(self, wid, plots, records):
        if isinstance(wid, bool) or not isinstance(wid, str) or not wid:
            raise ServiceError(422, "invalid_window_id",
                               "window id must be a non-empty string")
        if not isinstance(plots, list) or not plots:
            raise ServiceError(422, "invalid_plots", "plots must be a non-empty list")
        if len(plots) > MAX_PLOTS:
            raise ServiceError(422, "too_many_plots",
                               "a window has at most %d plots" % MAX_PLOTS,
                               {"plots": len(plots), "max": MAX_PLOTS})
        caps = {}
        order = []
        for item in plots:
            if not isinstance(item, dict):
                raise ServiceError(422, "invalid_plot", "each plot needs an id and a cap")
            pid = item.get("id")
            cap = item.get("cap")
            if not isinstance(pid, str) or not pid:
                raise ServiceError(422, "invalid_plot_id",
                                   "plot id must be a non-empty string")
            if pid in caps:
                raise ServiceError(422, "duplicate_plot", "plot %r appears twice" % pid)
            if isinstance(cap, bool) or not isinstance(cap, int):
                raise ServiceError(422, "invalid_cap",
                                   "cap for %r must be an integer" % pid)
            if cap < 0 or cap > MAX_CAP:
                raise ServiceError(422, "invalid_cap",
                                   "cap for %r must be between 0 and %d" % (pid, MAX_CAP))
            caps[pid] = cap
            order.append(pid)
        parsed = self._parse_records(records, caps)
        with self.lock:
            if wid in self.windows:
                raise ServiceError(409, "window_exists", "window %r already exists" % wid)
            w = WindowState(wid, caps, order)
            w.admin_records = parsed
            self._rebuild(w)
            self.windows[wid] = w
            snapshot = self.window_snapshot(w)
        return snapshot

    # ------------------------------------------------------------- records
    def _parse_records(self, records, caps):
        if records is None:
            records = []
        if not isinstance(records, list):
            raise ServiceError(422, "invalid_records", "records must be a list")
        out = []
        for rec in records:
            if not isinstance(rec, dict):
                raise ServiceError(422, "invalid_record", "each record is an object")
            plist = rec.get("plots")
            reading = rec.get("reading")
            if not isinstance(plist, list) or not plist:
                raise ServiceError(422, "invalid_record_plots",
                                   "each record needs a non-empty plot list")
            if isinstance(reading, bool) or not isinstance(reading, int):
                raise ServiceError(422, "invalid_reading",
                                   "reading must be an integer")
            ids = []
            for pid in plist:
                if not isinstance(pid, str) or pid not in caps:
                    raise ServiceError(422, "unknown_plot",
                                       "record references a plot not in this window")
                if pid in ids:
                    raise ServiceError(422, "duplicate_plot_in_record",
                                       "a record lists the same plot twice")
                ids.append(pid)
            out.append({"plots": sorted(ids), "reading": int(reading)})
        return out

    def _rebuild(self, w):
        w.revision += 1
        w.plot_cache = {}
        w.total_cache = {}
        caps = [w.plots[pid] for pid in w.plot_order]
        index = {pid: i for i, pid in enumerate(w.plot_order)}
        model_records = [([index[pid] for pid in rec["plots"]], rec["reading"])
                         for rec in w.admin_records]
        w.model = Model(caps, model_records)
        fingerprint = (tuple(caps), tuple(sorted(
            (tuple(rec["plots"]), rec["reading"]) for rec in w.admin_records)))
        w.build_fingerprint = fingerprint
        if w.model.infeasible:
            w.status = "infeasible"
            w.reason = w.model.reason
        else:
            feasible = w.model.feasible(time_limit=FEASIBILITY_TIME_LIMIT)
            if feasible is True:
                w.status = "ok"
                w.reason = None
            elif feasible is False:
                w.status = "infeasible"
                w.reason = "the readings have no legal assignment"
            else:
                w.status = "undecided"
                w.reason = "the solver budget ran out before feasibility was decided"

    def apply_correction(self, wid, records=None, add=None, delete=None):
        with self.lock:
            w = self._window(wid)
            current = {tuple(r["plots"]): r["reading"] for r in w.admin_records}
            if records is not None:
                parsed = self._parse_records(records, w.plots)
                current = {tuple(r["plots"]): r["reading"] for r in parsed}
            if add is not None:
                for rec in self._parse_records(add, w.plots):
                    current[tuple(rec["plots"])] = rec["reading"]
            if delete is not None:
                if not isinstance(delete, list):
                    raise ServiceError(422, "invalid_records", "'delete' must be a list")
                for rec in delete:
                    plist = rec.get("plots") if isinstance(rec, dict) else rec
                    if not isinstance(plist, list):
                        raise ServiceError(422, "invalid_record_plots",
                                           "delete entries need a plot list")
                    ids = []
                    for pid in plist:
                        if not isinstance(pid, str) or pid not in w.plots:
                            raise ServiceError(422, "unknown_plot",
                                               "delete references a plot not in this window")
                        if pid in ids:
                            raise ServiceError(422, "duplicate_plot_in_record",
                                               "a delete entry lists the same plot twice")
                        ids.append(pid)
                    current.pop(tuple(sorted(ids)), None)
            w.admin_records = [{"plots": list(k), "reading": v}
                               for k, v in current.items()]
            self._rebuild(w)
            affected = []
            for _, g in sorted(w.groups.items()):
                if g.bill is None:
                    continue
                before = len(g.payments)
                self._reconcile_group(w, g, trigger="correction")
                affected.append(self._group_snapshot(w, g, new_from=before))
            self._drain_events()
            result = {"window": self.window_snapshot(w), "groups": affected}
        return result

    # ------------------------------------------------------------- queries
    def window_snapshot(self, w):
        return {
            "id": w.wid,
            "revision": w.revision,
            "status": w.status,
            "reason": w.reason,
            "plot_count": len(w.plot_order),
            "record_count": len(w.admin_records),
        }

    def get_window(self, wid):
        with self.lock:
            return self.window_snapshot(self._window(wid))

    def list_windows(self):
        with self.lock:
            return [self.window_snapshot(w) for w in self.windows.values()]

    def plot_bounds(self, wid):
        with self.lock:
            w = self._window(wid)
            return self._plot_bounds(w)

    def _plot_bounds(self, w):
        if w.status == "infeasible":
            return {"window": self.window_snapshot(w), "plots": [],
                    "note": "no legal assignment exists for this window"}
        cached = w.plot_cache.get(w.revision)
        if cached is not None:
            return {"window": self.window_snapshot(w), "plots": cached}
        out = []
        undecided = False
        n = len(w.plot_order)
        for i, pid in enumerate(w.plot_order):
            coeff = [0] * n
            coeff[i] = 1
            low = w.model.optimize(coeff, "min", time_limit=SOLVE_TIME_LIMIT)
            high = w.model.optimize(coeff, "max", time_limit=SOLVE_TIME_LIMIT)
            if low is UNKNOWN or high is UNKNOWN or low is None or high is None:
                undecided = True
                low = None if low is UNKNOWN or low is None else low
                high = None if high is UNKNOWN or high is None else high
            out.append({"id": pid, "cap": w.plots[pid], "min": low, "max": high})
        w.plot_cache[w.revision] = out
        result = {"window": self.window_snapshot(w), "plots": out}
        if undecided:
            result["note"] = ("some bounds could not be decided within the "
                              "solver budget; they are reported as null")
        return result

    def ledger(self, wid):
        with self.lock:
            w = self._window(wid)
            return {
                "window": self.window_snapshot(w),
                "groups": [self._group_snapshot(w, g) for _, g in sorted(w.groups.items())],
            }

    def group_state(self, wid, group):
        with self.lock:
            w = self._window(wid)
            key = self._group_key(w, group)
            g = w.groups.get(key)
            if g is None:
                raise ServiceError(404, "group_not_found",
                                   "this group has never been billed")
            return self._group_snapshot(w, g)

    # --------------------------------------------------------------- bills
    def request_bill(self, wid, group):
        with self.lock:
            w = self._window(wid)
            key = self._group_key(w, group)
            existing = w.groups.get(key)
            if existing is not None and existing.bill is not None:
                raise ServiceError(409, "already_billed",
                                   "this group already has a bill",
                                   {"group": self._group_snapshot(w, existing)})
            self._require_settleable(w)
            coeff = self._group_coeff(w, key)
            low, high = self._group_totals(w, key, coeff)
            if low is None:
                raise ServiceError(409, "window_infeasible",
                                   "the group total is not defined")
            if low is UNKNOWN or high is UNKNOWN:
                raise ServiceError(409, "undecided",
                                   "the group total could not be decided within "
                                   "the solver budget")
            if low != high:
                raise ServiceError(409, "ambiguous_total",
                                   "the group total is not unique across legal "
                                   "assignments",
                                   {"min": low, "max": high})
            g = GroupState(key, list(key))
            w.groups[key] = g
            entry = self._emit(w, g, low, "bill", target=low)
            g.bill = entry
            self._reconcile_group(w, g, trigger="bill")
            self._drain_events()
            result = {
                "window": self.window_snapshot(w),
                "bill": self._payment_snapshot(entry),
                "group": self._group_snapshot(w, g),
            }
        return result

    def reconcile(self, wid=None):
        """Push every retryable group forward; never resends an unknown payment."""
        with self.lock:
            if wid is not None:
                targets = [self._window(wid)]
            else:
                targets = list(self.windows.values())
            for w in targets:
                for _, g in sorted(w.groups.items()):
                    if g.bill is None:
                        continue
                    self._reconcile_group(w, g, trigger="reconcile")
                self._drain_events()
            groups = []
            for w in targets:
                for _, g in sorted(w.groups.items()):
                    if g.bill is not None:
                        groups.append(self._group_snapshot(w, g))
            return {"groups": groups}

    def poll(self, wid=None):
        """Ask the payment end for the current status of every open payment."""
        with self.lock:
            targets = [self._window(wid)] if wid is not None else list(self.windows.values())
            ids = []
            for w in targets:
                for _, g in sorted(w.groups.items()):
                    for e in g.payments:
                        if e["payment_id"] and e["status"] not in KNOWN:
                            ids.append(e["payment_id"])
        for pid in ids:
            try:
                snapshot = self.gateway.get(pid)
            except Exception:
                continue
            self.on_payment_event(snapshot)
        with self.lock:
            for w in targets:
                self._drain_events()
            groups = []
            for w in targets:
                for _, g in sorted(w.groups.items()):
                    if g.bill is not None:
                        groups.append(self._group_snapshot(w, g))
            return {"groups": groups}

    # ------------------------------------------------------ payment callbacks
    def on_payment_event(self, request):
        """Called by the payment end whenever a status becomes known.

        Only queues the news and wakes the worker; it never takes the service
        lock, so a synchronous callback during submission cannot deadlock.
        """
        pid = request.get("id")
        status = request.get("status")
        if pid is None or status not in KNOWN:
            return
        with self._cv:
            self._events.append((pid, status))
            self._cv.notify_all()

    def _drain_events(self):
        """Apply queued payment news and let affected groups settle.

        Must be called with the service lock held.
        """
        while True:
            with self._cv:
                batch = self._events
                self._events = []
            if not batch:
                return
            touched = []
            for pid, status in batch:
                ref = self._payment_map.get(pid)
                if ref is None:
                    continue
                wid, key, entry = ref
                w = self.windows.get(wid)
                if w is None:
                    continue
                g = w.groups.get(key)
                if g is None:
                    continue
                if self._apply_status(g, entry, status):
                    touched.append((w, g))
            for w, g in touched:
                self._reconcile_group(w, g, trigger="payment_event")

    def start_worker(self):
        """Start a background thread that applies payment news as it arrives."""
        with self._cv:
            if self._worker is not None and self._worker.is_alive():
                return
            self._stop = False
            self._worker = threading.Thread(target=self._worker_loop,
                                            name="settlement-events", daemon=True)
            self._worker.start()

    def stop_worker(self):
        with self._cv:
            self._stop = True
            self._cv.notify_all()
            worker = self._worker
            self._worker = None
        if worker is not None:
            worker.join(timeout=5)

    def _worker_loop(self):
        while True:
            with self._cv:
                while not self._events and not self._stop:
                    self._cv.wait(timeout=0.5)
                if self._stop:
                    return
                has_events = bool(self._events)
            if has_events:
                with self.lock:
                    self._drain_events()

    def _apply_status(self, g, entry, status):
        if entry["status"] in KNOWN:
            return False
        if status not in KNOWN:
            return False
        entry["status"] = status
        if status == RECEIVED and not entry.get("counted"):
            g.net_confirmed += entry["amount"]
            entry["counted"] = True
        return True

    # ------------------------------------------------------- reconciliation
    def _require_settleable(self, w):
        if w.status == "infeasible":
            raise ServiceError(
                409, "window_infeasible",
                "no group in this window settles while a record has no solution",
                {"reason": w.reason})
        if w.status == "undecided":
            raise ServiceError(
                409, "window_undecided",
                "the window cannot be settled until feasibility is decided")
        if w.status != "ok":
            raise ServiceError(409, "window_not_settleable",
                               "the window is not in a settleable state")

    def _settle_pause(self, w, g, trigger):
        """Recompute the group's paused/settled state and emit at most once."""
        if g.has_outstanding():
            g.paused = {
                "reason": "payment_pending",
                "message": "a payment outcome is unknown; nothing more is sent "
                           "for this group until it is resolved",
                "net_confirmed": g.net_confirmed,
            }
            return
        failed = [e for e in g.payments if e["status"] == "failed"]
        if failed:
            g.paused = {
                "reason": "payment_unknown",
                "message": "a previous payment request could not be confirmed as "
                           "delivered; nothing more is sent for this group",
                "net_confirmed": g.net_confirmed,
            }
            return
        if w.status == "infeasible":
            g.paused = {
                "reason": "window_infeasible",
                "message": "a record has no solution, so this window settles "
                           "no further payment",
                "net_confirmed": g.net_confirmed,
                "detail": w.reason,
            }
            return
        if w.status == "undecided":
            g.paused = {
                "reason": "window_undecided",
                "message": "feasibility is not yet decided",
                "net_confirmed": g.net_confirmed,
            }
            return
        coeff = self._group_coeff(w, g.key)
        low, high = self._group_totals(w, g.key, coeff)
        if low is None:
            g.paused = {"reason": "window_infeasible",
                        "message": "the group total is not defined",
                        "net_confirmed": g.net_confirmed}
            return
        if low is UNKNOWN or high is UNKNOWN:
            g.paused = {
                "reason": "undecided",
                "message": "the new total could not be decided within the "
                           "solver budget",
                "net_confirmed": g.net_confirmed,
            }
            return
        if low != high:
            g.paused = {
                "reason": "ambiguous_total",
                "message": "the total is ambiguous in the current readings; "
                           "the difference is paused",
                "min_total": low,
                "max_total": high,
                "net_confirmed": g.net_confirmed,
                "min_difference": low - g.net_confirmed,
                "max_difference": high - g.net_confirmed,
            }
            return
        target = low
        difference = target - g.net_confirmed
        if difference == 0:
            g.paused = None
            return None
        latest = g.payments[-1] if g.payments else None
        if latest is not None and latest["status"] == NOT_EXECUTED \
                and latest["target"] == target:
            # This exact amount was already rejected by the payment end.  Send
            # it again only when explicitly asked to reconcile, never from an
            # automatic event, so a broken payment end cannot cause a loop.
            if trigger == "reconcile":
                pass
            else:
                g.paused = {
                    "reason": "payment_not_executed",
                    "message": "the payment end reports the last payment was "
                               "not executed; an explicit reconcile will retry",
                    "net_confirmed": g.net_confirmed,
                    "target": target,
                    "difference": difference,
                }
                return None
        entry = self._emit(w, g, difference, "adjustment", target=target)
        if entry["status"] == PENDING:
            g.paused = {
                "reason": "payment_pending",
                "message": "an adjustment is outstanding; the outcome is unknown",
                "payment_id": entry.get("payment_id"),
                "net_confirmed": g.net_confirmed,
            }
        elif entry["status"] == NOT_EXECUTED:
            g.paused = {
                "reason": "payment_not_executed",
                "message": "the payment end reports the adjustment was not executed",
                "net_confirmed": g.net_confirmed,
                "target": target,
                "difference": target - g.net_confirmed,
            }
        else:
            g.paused = None
        return entry

    def _reconcile_group(self, w, g, trigger):
        """Recompute the group target and emit at most one payment."""
        self._settle_pause(w, g, trigger=trigger)

    # ------------------------------------------------------------- emission
    def _emit(self, w, g, amount, kind, target):
        entry = {
            "seq": next(self._seq),
            "amount": int(amount),
            "kind": kind,
            "status": "submitting",
            "payment_id": None,
            "revision": w.revision,
            "emitted_at": time.time(),
            "target": int(target),
            "counted": False,
            "had_outstanding": g.has_outstanding(),
        }
        g.payments.append(entry)
        reference = "%s/%s" % (w.wid, "+".join(g.key))
        metadata = {
            "window": w.wid,
            "group": list(g.key),
            "kind": kind,
            "entry": entry["seq"],
            "revision": w.revision,
        }
        # The payment end may answer synchronously; its listener only appends to
        # the event queue (it never takes this service lock), so calling it here
        # cannot deadlock.  A slow or unreachable payment end surfaces as a
        # gateway error rather than silently losing the payment.
        try:
            snapshot = self.gateway.pay(amount, reference, metadata)
        except Exception as exc:
            entry["status"] = "failed"
            entry["error"] = str(exc)
            # Mark the payment as outstanding so no follow-up can be sent on
            # top of a request whose fate is actually unknown (for example an
            # HTTP timeout after the payment end accepted the request).
            if not g.has_outstanding() and not entry["had_outstanding"]:
                g.paused = {
                    "reason": "payment_unknown",
                    "message": "the payment request could not be confirmed as "
                               "delivered; treat its outcome as unknown",
                    "net_confirmed": g.net_confirmed,
                    "detail": str(exc),
                }
            raise ServiceError(502, "payment_gateway_error",
                               "the payment request could not be delivered",
                               {"detail": str(exc)})
        entry["payment_id"] = snapshot["id"]
        self._payment_map[snapshot["id"]] = (w.wid, g.key, entry)
        status = snapshot["status"]
        if status in KNOWN:
            self._apply_status(g, entry, status)
        elif status == PENDING:
            entry["status"] = PENDING
        return entry

    # --------------------------------------------------------------- helpers
    def _window(self, wid):
        w = self.windows.get(wid)
        if w is None:
            raise ServiceError(404, "unknown_window", "no window named %r" % wid)
        return w

    def _group_key(self, w, group):
        if not isinstance(group, list) or not group:
            raise ServiceError(422, "invalid_group",
                               "a billing group must be a non-empty plot list")
        ids = []
        for pid in group:
            if not isinstance(pid, str) or pid not in w.plots:
                raise ServiceError(422, "unknown_plot",
                                   "the group references a plot not in this window")
            if pid in ids:
                raise ServiceError(422, "duplicate_plot_in_group",
                                   "the group lists the same plot twice")
            ids.append(pid)
        return tuple(sorted(ids))

    def _coeff_for(self, w, ids):
        position = {pid: i for i, pid in enumerate(w.plot_order)}
        coeff = [0] * len(w.plot_order)
        for pid in ids:
            coeff[position[pid]] = 1
        return coeff

    def _group_coeff(self, w, key):
        return self._coeff_for(w, list(key))

    def _group_totals(self, w, key, coeff):
        cached = w.total_cache.get((w.revision, key))
        if cached is not None:
            return cached
        low, high = w.model.optimize_both(coeff, time_limit=SOLVE_TIME_LIMIT)
        w.total_cache[(w.revision, key)] = (low, high)
        return low, high

    def _payment_snapshot(self, entry):
        if entry is None:
            return None
        return {
            "payment_id": entry.get("payment_id"),
            "amount": entry["amount"],
            "kind": entry["kind"],
            "status": entry["status"],
            "revision": entry["revision"],
            "emitted_at": entry.get("emitted_at"),
        }

    def _group_snapshot(self, w, g, new_from=0):
        if g.bill is None:
            state = "unbilled"
        elif g.has_outstanding():
            state = "pending"
        elif g.paused is not None:
            state = "paused"
        else:
            target = self._target_if_unique(w, g)
            state = "settled" if target is not None and g.net_confirmed == target \
                else "open"
        snap = {
            "group": list(g.key),
            "state": state,
            "bill": self._payment_snapshot(g.bill),
            "net_confirmed": g.net_confirmed,
            "payments": [self._payment_snapshot(e) for e in g.payments],
            "paused": g.paused,
        }
        new = [self._payment_snapshot(e) for e in g.payments[new_from:]]
        if new:
            snap["emitted_this_time"] = new
        return snap

    def _target_if_unique(self, w, g):
        if w.status == "infeasible":
            return None
        coeff = self._group_coeff(w, g.key)
        low, high = self._group_totals(w, g.key, coeff)
        if low is None or low is UNKNOWN or high is UNKNOWN or low != high:
            return None
        return low


class LocalGateway:
    """Hands payment requests straight to the in-process simulator."""

    def __init__(self, simulator):
        self.simulator = simulator

    def pay(self, amount, reference, metadata):
        return self.simulator.submit(amount, reference, metadata)

    def get(self, payment_id):
        return self.simulator.get(payment_id)


class HttpGateway:
    """Sends payment requests to a remote simulator over HTTP."""

    def __init__(self, base_url, timeout=10.0):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def _call(self, method, path, payload=None):
        import json
        import urllib.request
        data = None
        headers = {}
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base_url + path, data=data,
                                     headers=headers, method=method)
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def pay(self, amount, reference, metadata):
        return self._call("POST", "/pay",
                          {"amount": amount, "reference": reference,
                           "metadata": metadata})

    def get(self, payment_id):
        return self._call("GET", "/payments/%s" % payment_id)
