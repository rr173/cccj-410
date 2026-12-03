"""A simulated water-tanker end for cross-site waybills.

Two park sites have independent pipe networks.  When one is short of water
the operator moves a batch with a simulated tanker.  This module is the *tanker
end*: it is a separate process/state file from the dispatch service and only
talks to it over HTTP in the realistic split.

The physical job is deliberately tiny:

    (nothing) --pickup--> loaded --deliver--> delivered
                              \\----return---> returned

Every operation is keyed by the waybill id, so repeating a request returns the
same state instead of loading a second tanker.  Reusing an id for a different
batch is refused.  A response can be scheduled to be *lost* after the state
change has already happened, which reproduces "the tanker was loaded but the
service never heard about it".  The service must then reconcile, never guess.

State is written atomically to a JSON file after every mutation so the
simulator can be restarted independently of the dispatch service.
"""

import itertools
import json
import os
import threading

LOADED = "loaded"
DELIVERED = "delivered"
RETURNED = "returned"

KINDS = (LOADED, DELIVERED, RETURNED)


class TransferError(Exception):
    def __init__(self, code, message, status=409, details=None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details or {}


class ResponseLost(Exception):
    """The simulator applied the action but the caller will not hear back."""


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _endpoint(raw, field):
    if not isinstance(raw, dict):
        raise TransferError("invalid_waybill", "%s must be an object" % field, 422)
    session = raw.get("session", raw.get("session_id"))
    reservoir = raw.get("reservoir", raw.get("node"))
    if not isinstance(session, str) or not session:
        raise TransferError("invalid_waybill", "%s.session must be a string" % field, 422)
    if not isinstance(reservoir, str) or not reservoir:
        raise TransferError("invalid_waybill",
                            "%s.reservoir must be a string" % field, 422)
    return {"session": session, "reservoir": reservoir}


def _canonical(waybill_id, amount, source, destination):
    return (waybill_id, amount, source["session"], source["reservoir"],
            destination["session"], destination["reservoir"])


class TransferSimulator:
    """In-memory (optionally persisted) tanker end; all methods are locked."""

    def __init__(self, state_path=None):
        self.state_path = state_path
        self._lock = threading.RLock()
        self._seq = itertools.count(1)
        self.transfers = {}
        self._loss_queue = []       # operations whose next response is lost
        if state_path and os.path.exists(state_path):
            self._load()

    # ----------------------------------------------------------- persistence
    def _save(self):
        if self.state_path is None:
            return
        tmp = "%s.tmp" % self.state_path
        directory = os.path.dirname(os.path.abspath(self.state_path))
        os.makedirs(directory, exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump({"version": 1, "transfers": self.transfers}, handle,
                      ensure_ascii=False, indent=2, sort_keys=True)
        os.replace(tmp, self.state_path)

    def _load(self):
        with open(self.state_path, "r", encoding="utf-8") as handle:
            blob = json.load(handle)
        for wid, rec in blob.get("transfers", {}).items():
            rec.setdefault("history", [])
            self.transfers[wid] = rec
        highest = 0
        for rec in self.transfers.values():
            for entry in rec.get("history", []):
                highest = max(highest, entry.get("seq", 0))
        self._seq = itertools.count(highest + 1)

    # -------------------------------------------------------------- controls
    def schedule_loss(self, operation):
        """Make the next ``operation`` apply but answer with a lost response."""
        if operation not in ("pickup", "deliver", "return"):
            raise TransferError("bad_operation", "operation must be "
                                "pickup/deliver/return", 422)
        with self._lock:
            self._loss_queue.append(operation)

    def _take_loss(self, operation):
        if self._loss_queue and self._loss_queue[0] == operation:
            self._loss_queue.pop(0)
            return True
        return False

    # ------------------------------------------------------------ operations
    def pickup(self, payload):
        if not isinstance(payload, dict):
            raise TransferError("invalid_waybill", "pickup must be a JSON object", 422)
        wid = payload.get("id", payload.get("waybill_id"))
        if not isinstance(wid, str) or not wid:
            raise TransferError("invalid_waybill",
                                "waybill id must be a non-empty string", 422)
        amount = payload.get("amount")
        if not _is_int(amount) or amount <= 0:
            raise TransferError("bad_amount",
                                "waybill amount must be a positive integer", 422)
        source = _endpoint(payload.get("source"), "source")
        destination = _endpoint(payload.get("destination"), "destination")
        key = _canonical(wid, amount, source, destination)

        with self._lock:
            existing = self.transfers.get(wid)
            if existing is not None:
                if _canonical(wid, existing["amount"],
                              existing["source"], existing["destination"]) != key:
                    raise TransferError(
                        "waybill_conflict",
                        "waybill %r already refers to a different batch" % wid,
                        409, {"waybill_id": wid})
                # Idempotent: same batch, return the current physical state.
                snapshot = self._snapshot(existing)
                lost = self._take_loss("pickup")
            else:
                record = {
                    "id": wid,
                    "amount": amount,
                    "source": source,
                    "destination": destination,
                    "state": LOADED,
                    "history": [],
                }
                self._entry(record, "pickup", LOADED)
                self.transfers[wid] = record
                self._save()
                snapshot = self._snapshot(record)
                lost = self._take_loss("pickup")
        if lost:
            raise ResponseLost("pickup applied but the response was lost")
        return snapshot

    def deliver(self, wid):
        return self._move(wid, DELIVERED)

    def return_to_source(self, wid):
        return self._move(wid, RETURNED)

    def _move(self, wid, target):
        with self._lock:
            record = self.transfers.get(wid)
            if record is None:
                raise TransferError("waybill_not_found",
                                    "tanker has no waybill %r" % wid, 404)
            if target == DELIVERED and record["state"] == RETURNED:
                raise TransferError("waybill_already_returned",
                                    "waybill %r was already returned to source"
                                    % wid, 409, {"waybill_id": wid})
            if target == RETURNED and record["state"] == DELIVERED:
                raise TransferError("waybill_already_delivered",
                                    "waybill %r was already delivered to "
                                    "destination" % wid, 409, {"waybill_id": wid})
            if record["state"] == target:
                snapshot = self._snapshot(record)
                lost = self._take_loss(
                    "deliver" if target == DELIVERED else "return")
            elif record["state"] == LOADED:
                record["state"] = target
                self._entry(record,
                            "deliver" if target == DELIVERED else "return", target)
                self._save()
                snapshot = self._snapshot(record)
                lost = self._take_loss(
                    "deliver" if target == DELIVERED else "return")
            else:  # pragma: no cover - the state machine has no other state
                raise TransferError("bad_state", "unknown tanker state", 500)
        if lost:
            raise ResponseLost("%s applied but the response was lost" % target)
        return snapshot

    # --------------------------------------------------------------- queries
    def get(self, wid):
        with self._lock:
            record = self.transfers.get(wid)
            if record is None:
                raise TransferError("waybill_not_found",
                                    "tanker has no waybill %r" % wid, 404)
            return self._snapshot(record)

    def all_transfers(self):
        with self._lock:
            return [self._snapshot(r) for r in self.transfers.values()]

    def state(self):
        with self._lock:
            return {"loss_queue": list(self._loss_queue),
                    "transfers": [self._snapshot(r)
                                  for r in self.transfers.values()]}
    def _entry(self, record, kind, state):
        record["history"].append({"seq": next(self._seq), "event": kind,
                                  "state": state})

    @staticmethod
    def _snapshot(record):
        return {
            "id": record["id"],
            "waybill_id": record["id"],
            "amount": record["amount"],
            "source": dict(record["source"]),
            "destination": dict(record["destination"]),
            "state": record["state"],
            "history": [dict(h) for h in record.get("history", [])],
        }


# ----------------------------------------------------------------- gateways
class LocalTransferGateway:
    """Calls the in-process simulator; used when both run in one process."""

    def __init__(self, simulator):
        self.simulator = simulator

    def pickup(self, waybill_id, amount, source, destination):
        return self.simulator.pickup({"id": waybill_id, "amount": amount,
                                      "source": source,
                                      "destination": destination})

    def deliver(self, waybill_id):
        return self.simulator.deliver(waybill_id)

    def return_to_source(self, waybill_id):
        return self.simulator.return_to_source(waybill_id)

    def get(self, waybill_id):
        return self.simulator.get(waybill_id)

    def state(self):
        return self.simulator.state()


class HttpTransferGateway:
    """Talks to the separately started tanker simulator over HTTP."""

    def __init__(self, base_url, timeout=10.0):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def _call(self, method, path, payload=None):
        import json as _json
        import urllib.request
        data = None
        headers = {}
        if payload is not None:
            data = _json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(self.base_url + path, data=data,
                                         headers=headers, method=method)
        with urllib.request.urlopen(request, timeout=self.timeout) as response:
            return _json.loads(response.read().decode("utf-8"))

    def pickup(self, waybill_id, amount, source, destination):
        return self._call("POST", "/transfers/pickup",
                          {"id": waybill_id, "amount": amount,
                           "source": source, "destination": destination})

    def deliver(self, waybill_id):
        return self._call("POST", "/transfers/%s/deliver" % waybill_id, {})

    def return_to_source(self, waybill_id):
        return self._call("POST", "/transfers/%s/return" % waybill_id, {})

    def get(self, waybill_id):
        return self._call("GET", "/transfers/%s" % waybill_id)

    def state(self):
        return self._call("GET", "/sim/state")
