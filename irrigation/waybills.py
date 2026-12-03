"""Cross-site tanker waybills layered on the dispatch sessions.

Two park sites are fed by independent pipe networks.  When one is short, its
reservoir is emptied into a simulated tanker that is driven to a dispatch
session at the other site (or, if the trip fails, back to the source pool).

A waybill is created with a positive integer amount, a source session/pool and
a destination session/pool.  The source side is checked *synchronously*:

* the source session has no held sheet (its current period is not already
  committed, so the stock is not promised to a sheet);
* the source pool holds at least the amount;
* taking the amount still leaves the source session able to fulfil every
  active reservation from the current period on (the same integral suffix
  feasibility the sheet planner uses).

On admission the amount is moved out of the pool and owned by the waybill.
From then on it is neither stock nor usable for reservations or sheets at
either end until the tanker end reports it delivered to the destination or
returned to the source.  Because the pool stock is reduced at admission,
sheet planning and booking admission naturally never see the in-transit
water: "expected arrival" is never treated as inventory.

The tanker end is a separate service (``transfer_sim.py``), reached over HTTP.
A lost pickup response leaves the waybill in ``admitted`` with the load
unconfirmed; the service refuses to load another tanker or put the water back
and records the ambiguity.  ``sync`` (or a repeated ``pickup``) reconciles with
the tanker end and only believes an explicit answer.

Receiving is a second explicit step at the service.  ``receive`` requires the
destination pool to have free capacity and the destination session to have no
held sheet; otherwise the waybill stays ``arrived_pending_receive`` with the
water still in the tanker, and a retry with the same id succeeds once
conditions allow.  Booking the water into the pool is done exactly once;
repeats return the original result.  ``receive_return`` is the same on the
source side.

Persistence: waybills are saved through the same atomic JSON state file as the
dispatch sessions (their own top-level section), and the tanker end persists
to its own file.  Both may be restarted independently; repeated requests still
refer to the original batch.
"""

import copy
import urllib.error

from .dispatch import _is_int, _is_str
from .service import ServiceError
from .transfer_sim import (DELIVERED, LOADED, RETURNED, ResponseLost,
                           TransferError)

# Waybill lifecycle.
ADMITTED = "admitted"                 # water reserved; load not confirmed
IN_TRANSIT = "in_transit"             # tanker end confirms it is loaded
ARRIVED = "arrived_pending_receive"   # tanker delivered; pool not booked yet
RECEIVED = "received"                 # destination pool booked
RETURNING = "returning"               # tanker end confirms there is a return
RETURNED = "returned"                 # source pool re-booked

MAX_WAYBILLS = 200

# Failures that mean "the tanker end did not give us a usable answer": the
# waybill keeps its reservation of the water and the operator must reconcile.
_UNREACHABLE = (ResponseLost, TransferError, OSError,
                urllib.error.HTTPError, urllib.error.URLError)


def _bad(code, message, details=None, status=422):
    return ServiceError(status, code, message, details or {})


def _endpoint(raw):
    if not isinstance(raw, dict):
        return None
    session = raw.get("session", raw.get("session_id"))
    reservoir = raw.get("reservoir", raw.get("node"))
    if not _is_str(session) or not _is_str(reservoir):
        return None
    return {"session": session, "reservoir": reservoir}


class TransferWaybillService:
    """Cross-site waybills; shares the dispatch service's lock and state file."""

    def __init__(self, dispatch, gateway):
        self.dispatch = dispatch
        self.gateway = gateway
        self.waybills = {}
        self.order = []
        self.seq = 0
        self.transfers = {}          # last observed tanker-end state
        self.lock = dispatch.lock
        dispatch.waybill_section = self._persist_section
        if dispatch.state_path:
            self._load(dispatch.state_path)

    # ------------------------------------------------------------- creation
    def create(self, payload):
        if not isinstance(payload, dict):
            raise _bad("invalid_waybill", "waybill must be a JSON object")
        wid = payload.get("id", payload.get("waybill_id"))
        if not _is_str(wid):
            raise _bad("invalid_waybill", "waybill id must be a non-empty string")
        amount = payload.get("amount", payload.get("quantity"))
        if not _is_int(amount) or amount <= 0:
            raise _bad("bad_amount", "waybill amount must be a positive integer")
        source = _endpoint(payload.get("source"))
        destination = _endpoint(payload.get("destination"))
        if source is None:
            raise _bad("bad_source", "source needs {session, reservoir}")
        if destination is None:
            raise _bad("bad_destination",
                       "destination needs {session, reservoir}")
        if source == destination:
            raise _bad("bad_waybill",
                       "source and destination must be different pools")

        with self.lock:
            existing = self.waybills.get(wid)
            if existing is not None:
                if self._same_request(existing, amount, source, destination):
                    # Same id and same batch: the same waybill, no second load.
                    if existing["status"] == ADMITTED:
                        # An earlier create may have failed before the service
                        # heard back from the tanker end; reconcile instead of
                        # issuing a second load request.
                        self._reconcile_quiet(existing)
                    return self._snapshot(existing, idempotent=True)
                raise ServiceError(
                    409, "waybill_conflict",
                    "waybill %r already refers to a different batch" % wid,
                    {"waybill_id": wid})
            if len(self.waybills) >= MAX_WAYBILLS:
                raise ServiceError(409, "waybill_limit",
                                   "at most %d waybills may be created"
                                   % MAX_WAYBILLS)
            src_sess = self.dispatch._get(source["session"])
            dst_sess = self.dispatch._get(destination["session"])
            self._check_pool(src_sess, source["reservoir"], "source")
            self._check_pool(dst_sess, destination["reservoir"], "destination")
            self._check_source(src_sess, source["reservoir"], amount)

            # Admission: the water leaves the source pool now and belongs to
            # the waybill until the tanker end reports a definite outcome.
            before = src_sess["stocks"][source["reservoir"]]
            src_sess["stocks"][source["reservoir"]] = before - amount
            record = {
                "id": wid,
                "amount": amount,
                "source": dict(source),
                "destination": dict(destination),
                "status": ADMITTED,
                "phase": "pickup",
                "tanker": None,
                "tanker_unknown": False,
                "tanker_error": None,
                "pickup_attempts": 0,
                "delivery_attempts": 0,
                "return_attempts": 0,
                "receive_attempts": 0,
                "receive_error": None,
                "history": [],
                "result": None,
            }
            self._event(record, "admitted", stock_before=before,
                        stock_after=before - amount)
            self.waybills[wid] = record
            self.order.append(wid)
            self.dispatch._save()
            # The truck is not dispatched automatically: the operator later
            # calls /waybills/<id>/pickup to have the tanker end load it.
            return self._snapshot(record)

    def _reconcile_quiet(self, record):
        """Best-effort read of the tanker record for one waybill.

        Used only on the idempotent path, so an unreachable tanker end must
        not turn a repeat submission into an error; the waybill simply keeps
        its unknown flag until the operator calls ``sync``.
        """
        try:
            remote = self.gateway.get(record["id"])
        except Exception:
            return
        try:
            self._apply_tanker(record, remote, "repeat", save=False)
            self.dispatch._save()
        except ServiceError:
            pass

    # ------------------------------------------------------- tanker actions
    def pickup(self, wid):
        """Ask the tanker end to load the batch and confirm it.

        Repeating it for a waybill already loaded is idempotent.  For a
        waybill whose earlier answer was lost it re-reads the truck record
        instead of sending a second load request: the tanker simulator keys
        every operation by waybill id, so a retry can never create a second
        loaded batch either way.
        """
        with self.lock:
            record = self._get(wid)
            if record["status"] == IN_TRANSIT:
                return self._snapshot(record, idempotent=True)
            if record["status"] != ADMITTED:
                raise ServiceError(409, "waybill_not_loadable",
                                   "waybill %r is %s and cannot be loaded"
                                   % (wid, record["status"]),
                                   {"waybill_id": wid,
                                    "status": record["status"]})
            record["pickup_attempts"] += 1
            try:
                tanker = self.gateway.pickup(wid, record["amount"],
                                             record["source"],
                                             record["destination"])
            except _UNREACHABLE as exc:
                record["tanker_unknown"] = True
                record["tanker_error"] = str(exc)
                self._event(record, "pickup_unknown", error=str(exc))
                self.dispatch._save()
                raise ServiceError(
                    502, "tanker_unreachable",
                    "the tanker end could not confirm the load; the water stays "
                    "with the waybill and cannot be reloaded into another "
                    "tanker or returned to the pool",
                    {"waybill_id": wid, "detail": str(exc),
                     "status": record["status"]})
            return self._apply_tanker(record, tanker, "pickup")

    def deliver(self, wid):
        return self._confirm_move(wid, "deliver")

    def return_to_source(self, wid):
        return self._confirm_move(wid, "return")

    def _confirm_move(self, wid, kind):
        destination_status = ARRIVED if kind == "deliver" else RETURNING
        with self.lock:
            record = self._get(wid)
            if record["status"] == destination_status:
                return self._snapshot(record, idempotent=True)
            if record["status"] in (RECEIVED, RETURNED):
                raise ServiceError(409, "waybill_finished",
                                   "waybill %r already ended as %s"
                                   % (wid, record["status"]),
                                   {"waybill_id": wid,
                                    "status": record["status"]})
            if record["status"] != IN_TRANSIT:
                raise ServiceError(
                    409, "waybill_not_in_transit",
                    "waybill %r is %s; confirm the load first"
                    % (wid, record["status"]),
                    {"waybill_id": wid, "status": record["status"],
                     "phase": record["phase"]})
            if kind == "deliver":
                record["delivery_attempts"] += 1
            else:
                record["return_attempts"] += 1
            try:
                if kind == "deliver":
                    tanker = self.gateway.deliver(wid)
                else:
                    tanker = self.gateway.return_to_source(wid)
            except _UNREACHABLE as exc:
                record["tanker_unknown"] = True
                record["tanker_error"] = str(exc)
                self._event(record, "%s_unknown" % kind, error=str(exc))
                self.dispatch._save()
                raise ServiceError(
                    502, "tanker_unreachable",
                    "the tanker end could not confirm the move; the water stays "
                    "with the waybill and cannot be reused",
                    {"waybill_id": wid, "detail": str(exc),
                     "status": record["status"]})
            return self._apply_tanker(record, tanker, kind)

    # ------------------------------------------------------------- receiving
    def receive(self, wid):
        return self._book(wid, ARRIVED, RECEIVED, "destination", "received")

    def receive_return(self, wid):
        return self._book(wid, RETURNING, RETURNED, "source", "returned_to_pool")

    def _book(self, wid, expected, final, side, event):
        with self.lock:
            record = self._get(wid)
            if record["status"] == final:
                return self._snapshot(record, idempotent=True)
            if record["status"] != expected:
                raise ServiceError(
                    409, "waybill_not_ready",
                    "waybill %r is %s; only a %s waybill can be booked into the "
                    "%s pool" % (wid, record["status"], expected, side),
                    {"waybill_id": wid, "status": record["status"],
                     "phase": record["phase"], "required": expected})
            endpoint = record[side]
            sess = self.dispatch._get(endpoint["session"])
            reservoir = endpoint["reservoir"]
            rs = next((r for r in sess["reservoirs"]
                       if r["node"] == reservoir), None)
            held = self.dispatch._held(sess)
            if held is not None:
                record["receive_error"] = "sheet_held"
                self.dispatch._save()
                raise ServiceError(
                    409, "receive_sheet_held",
                    "%s session %r still holds sheet %r; confirm or withdraw it "
                    "before receiving the waybill"
                    % (side, sess["id"], held["id"]),
                    {"waybill_id": wid, "session": sess["id"],
                     "sheet_id": held["id"], "reservoir": reservoir,
                     "status": record["status"], "phase": record["phase"]})
            stock = sess["stocks"][reservoir]
            free = rs["capacity"] - stock
            if free < record["amount"]:
                record["receive_error"] = "insufficient_capacity"
                self.dispatch._save()
                raise ServiceError(
                    409, "insufficient_capacity",
                    "%s reservoir %r has %d free, not enough for %d"
                    % (side, reservoir, free, record["amount"]),
                    {"waybill_id": wid, "session": sess["id"],
                     "reservoir": reservoir, "free": free,
                     "amount": record["amount"], "status": record["status"],
                     "phase": record["phase"]})
            sess["stocks"][reservoir] = stock + record["amount"]
            record["status"] = final
            record["phase"] = "done"
            record["receive_error"] = None
            record["receive_attempts"] += 1
            self._event(record, event, stock_before=stock,
                        stock_after=stock + record["amount"])
            record["result"] = self._result(record)
            self.dispatch._save()
            return self._snapshot(record)

    # ---------------------------------------------------------------- queries
    def get(self, wid):
        with self.lock:
            return self._snapshot(self._get(wid))

    def list(self, session=None):
        with self.lock:
            out = []
            for wid in self.order:
                rec = self.waybills[wid]
                if session is not None and session not in (
                        rec["source"]["session"], rec["destination"]["session"]):
                    continue
                out.append(self._summary(rec))
            return {"waybills": out}

    def sync(self, wid=None):
        """Read the tanker end's recorded state; never triggers a move.

        This is the operator's explicit reconciliation: it only *observes*
        what the simulator already recorded, so a lost response can be
        repaired without loading another tanker or returning water early.
        """
        with self.lock:
            try:
                state = self.gateway.state()
            except _UNREACHABLE as exc:
                raise ServiceError(502, "tanker_unreachable",
                                   "the tanker end is unreachable; nothing "
                                   "changed", {"detail": str(exc)})
            self.transfers = {rec["waybill_id"]: rec
                              for rec in state.get("transfers", [])}
            targets = [self._get(wid)] if wid is not None else \
                [self.waybills[w] for w in self.order]
            updates = []
            for record in targets:
                if record["status"] in (RECEIVED, RETURNED):
                    continue
                remote = self.transfers.get(record["id"])
                if remote is None:
                    if record["status"] == ADMITTED \
                            and record["pickup_attempts"] > 0:
                        record["tanker_unknown"] = True
                        record["tanker_error"] = (
                            "the tanker end has no record of this waybill; the "
                            "pickup request may never have arrived")
                    updates.append(self._snapshot(record))
                    continue
                updates.append(self._apply_tanker(record, remote, "sync",
                                                  save=False))
            self.dispatch._save()
            return {"waybills": updates}

    # ------------------------------------------------------------- internals
    def _apply_tanker(self, record, tanker, trigger, save=True):
        """Fold definite tanker news into the waybill.

        Only an explicit ``loaded``/``delivered``/``returned`` answer moves a
        waybill.  Anything else leaves the status untouched (and therefore the
        water unavailable), which is the whole point of the unknown state.
        """
        if not isinstance(tanker, dict):
            raise ServiceError(502, "bad_tanker_state",
                               "the tanker end returned no usable record",
                               {"waybill_id": record["id"]})
        remote_state = tanker.get("state")
        if remote_state not in (LOADED, DELIVERED, RETURNED):
            raise ServiceError(502, "bad_tanker_state",
                               "the tanker end returned an unknown state",
                               {"waybill_id": record["id"]})
        if tanker.get("waybill_id") != record["id"]:
            raise ServiceError(502, "bad_tanker_state",
                               "the tanker end answered about another waybill",
                               {"waybill_id": record["id"]})
        if tanker.get("amount") != record["amount"]:
            raise ServiceError(409, "waybill_conflict",
                               "the tanker end holds a different amount for %r"
                               % record["id"], {"waybill_id": record["id"]})
        if tanker.get("source") != record["source"] \
                or tanker.get("destination") != record["destination"]:
            raise ServiceError(409, "waybill_conflict",
                               "the tanker end holds different endpoints for %r"
                               % record["id"], {"waybill_id": record["id"]})
        if record["status"] in (ADMITTED, IN_TRANSIT):
            record["tanker"] = remote_state
            record["tanker_unknown"] = False
            record["tanker_error"] = None

        if remote_state == LOADED:
            if record["status"] == ADMITTED:
                record["status"] = IN_TRANSIT
                record["phase"] = "arrival"
                self._event(record, "loaded", trigger=trigger)
            elif record["status"] not in (IN_TRANSIT,):
                self._conflict(record, remote_state)
        elif remote_state == DELIVERED:
            if record["status"] in (ADMITTED, IN_TRANSIT):
                record["status"] = ARRIVED
                record["phase"] = "receive"
                self._event(record, "delivered", trigger=trigger)
            elif record["status"] != ARRIVED:
                self._conflict(record, remote_state)
        else:  # RETURNED
            if record["status"] in (ADMITTED, IN_TRANSIT):
                record["status"] = RETURNING
                record["phase"] = "receive_return"
                self._event(record, "returned", trigger=trigger)
            elif record["status"] != RETURNING:
                self._conflict(record, remote_state)
        record["result"] = self._result(record)
        if save:
            self.dispatch._save()
        return self._snapshot(record)

    @staticmethod
    def _conflict(record, remote_state):
        raise ServiceError(409, "waybill_conflict",
                           "waybill %r is %s but the tanker end reports %s"
                           % (record["id"], record["status"], remote_state),
                           {"waybill_id": record["id"],
                            "status": record["status"],
                            "tanker": remote_state})

    def _check_pool(self, sess, reservoir, side):
        if not any(rs["node"] == reservoir for rs in sess["reservoirs"]):
            raise _bad("unknown_reservoir",
                       "%s session %r has no reservoir at node %r"
                       % (side, sess["id"], reservoir),
                       {"session": sess["id"], "reservoir": reservoir})
        if not _is_int(sess["stocks"].get(reservoir, 0)) \
                or sess["stocks"][reservoir] < 0:
            raise _bad("bad_state", "%s reservoir stock is invalid" % side)

    def _check_source(self, sess, reservoir, amount):
        held = self.dispatch._held(sess)
        if held is not None:
            raise ServiceError(
                409, "source_sheet_held",
                "source session %r still holds sheet %r; confirm or withdraw "
                "it before loading a tanker" % (sess["id"], held["id"]),
                {"session": sess["id"], "sheet_id": held["id"],
                 "reservoir": reservoir})
        stock = sess["stocks"][reservoir]
        if stock < amount:
            raise ServiceError(
                409, "insufficient_stock",
                "source reservoir %r holds %d, less than the requested %d"
                % (reservoir, stock, amount),
                {"reservoir": reservoir, "stock": stock, "amount": amount})
        remaining = stock - amount
        if not self._source_can_still_serve(sess, reservoir, remaining):
            raise ServiceError(
                409, "source_reservations_unservable",
                "loading %d from %r would leave the session unable to fulfil "
                "its active reservations" % (amount, reservoir),
                {"reservoir": reservoir, "stock": stock, "amount": amount,
                 "remaining": remaining})

    def _source_can_still_serve(self, sess, reservoir, remaining):
        cur = sess["cursor"]
        if cur >= len(sess["periods"]):
            return True
        demands = [{"id": r["id"], "node": r["node"],
                    "lo": r["first_index"], "hi": r["last_index"],
                    "qty": r["total"] - r["delivered"]}
                   for r in sess["reservations"] if r["status"] == "active"
                   and r["total"] - r["delivered"] > 0]
        if not demands:
            return True
        stocks = [remaining if rs["node"] == reservoir
                  else sess["stocks"][rs["node"]]
                  for rs in sess["reservoirs"]]
        return self.dispatch._solve_suffix(sess, cur, stocks, demands) is not None

    def _result(self, record):
        if record["status"] in (RECEIVED, RETURNED):
            return {"status": record["status"],
                    "seq": record["history"][-1]["seq"],
                    "stocks": self._endpoint_stocks(record),
                    "tanker": record["tanker"]}
        return None

    def _endpoint_stocks(self, record):
        out = {}
        for side in ("source", "destination"):
            endpoint = record[side]
            sess = self.dispatch.sessions.get(endpoint["session"])
            out[side] = {
                "session": endpoint["session"],
                "reservoir": endpoint["reservoir"],
                "stock": None if sess is None
                else sess["stocks"].get(endpoint["reservoir"]),
            }
        return out

    def _summary(self, record):
        return {
            "id": record["id"],
            "amount": record["amount"],
            "source": dict(record["source"]),
            "destination": dict(record["destination"]),
            "status": record["status"],
            "phase": record["phase"],
            "tanker": record["tanker"],
            "tanker_unknown": record["tanker_unknown"],
            "receive_error": record["receive_error"],
        }

    def _snapshot(self, record, idempotent=False):
        snap = {
            "id": record["id"],
            "waybill_id": record["id"],
            "amount": record["amount"],
            "source": dict(record["source"]),
            "destination": dict(record["destination"]),
            "status": record["status"],
            "phase": record["phase"],
            "tanker": record["tanker"],
            "tanker_unknown": record["tanker_unknown"],
            "tanker_error": record["tanker_error"],
            "pickup_attempts": record["pickup_attempts"],
            "delivery_attempts": record["delivery_attempts"],
            "return_attempts": record["return_attempts"],
            "receive_attempts": record["receive_attempts"],
            "receive_error": record["receive_error"],
            "delivered_to_destination": record["status"] in (ARRIVED, RECEIVED),
            "received": record["status"] == RECEIVED,
            "returned_to_source": record["status"] == RETURNED,
            "history": copy.deepcopy(record["history"]),
            "stocks": self._endpoint_stocks(record),
            "result": copy.deepcopy(record["result"]),
        }
        if idempotent:
            snap["idempotent"] = True
        return snap

    def _get(self, wid):
        record = self.waybills.get(wid)
        if record is None:
            raise ServiceError(404, "waybill_not_found",
                               "no waybill named %r" % wid)
        return record

    @staticmethod
    def _same_request(record, amount, source, destination):
        return (record["amount"] == amount and record["source"] == source
                and record["destination"] == destination)

    def _event(self, record, kind, **extra):
        self.seq += 1
        entry = {"seq": self.seq, "event": kind}
        entry.update(extra)
        record["history"].append(entry)

    # --------------------------------------------------------- persistence
    def _persist_section(self):
        return {"seq": self.seq,
                "waybills": copy.deepcopy(self.waybills),
                "order": list(self.order)}

    def _load(self, state_path):
        import json
        import os
        if not os.path.exists(state_path):
            return
        try:
            with open(state_path, "r", encoding="utf-8") as handle:
                blob = json.load(handle)
        except (OSError, ValueError):        # pragma: no cover - corrupt file
            return
        section = blob.get("waybills_section") or {}
        self.seq = section.get("seq", 0)
        self.order = list(section.get("order", []))
        for wid, record in (section.get("waybills") or {}).items():
            record.setdefault("history", [])
            record.setdefault("result", None)
            record.setdefault("tanker", None)
            self.waybills[wid] = record
