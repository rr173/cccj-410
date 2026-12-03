"""A simulated payment endpoint used by the irrigation settlement service.

The simulator is deliberately able to behave badly, because the service must
cope with a payment end that answers late or loses its confirmation:

* it can be *paused*; submissions then stay ``pending`` (the service cannot
  know whether the money moved);
* it can be *restarted*; queued submissions are then executed;
* a submission can be marked ``received`` or ``not_executed`` directly, which
  models a late/decisive answer;
* a submission can be scheduled as ``lost``: it is accepted, never executed,
  and keeps answering ``pending`` unless an operator later resolves it.

The only statuses a request can ever expose are ``pending``, ``received``
and ``not_executed``.  ``pending`` always means "the service does not know".
"""

import itertools
import threading

PENDING = "pending"
RECEIVED = "received"
NOT_EXECUTED = "not_executed"
LOST = "lost"          # a submission that is accepted but never acknowledged

KNOWN = (RECEIVED, NOT_EXECUTED)


class PaymentError(Exception):
    pass


class PaymentRequest:
    __slots__ = ("id", "amount", "reference", "metadata", "status",
                 "queued", "planned", "history")

    def __init__(self, rid, amount, reference, metadata, planned):
        self.id = rid
        self.amount = amount
        self.reference = reference
        self.metadata = metadata
        self.status = PENDING
        self.queued = False
        self.planned = planned
        self.history = []

    def as_dict(self):
        return {
            "id": self.id,
            "amount": self.amount,
            "reference": self.reference,
            "metadata": self.metadata,
            "status": self.status,
        }


class PaymentSimulator:
    """In-memory payment end.  All methods are thread-safe."""

    def __init__(self, default_outcome=RECEIVED):
        if default_outcome not in (RECEIVED, NOT_EXECUTED, LOST):
            raise ValueError("default_outcome must be received/not_executed/lost")
        self._lock = threading.RLock()
        self._seq = itertools.count(1)
        self._requests = {}
        self._paused = False
        self._default_outcome = default_outcome
        self._scheduled = []          # one-shot outcomes for future submissions
        self._listeners = []

    # ------------------------------------------------------------- callbacks
    def add_listener(self, fn):
        """fn(request) is called whenever a request's status changes."""
        with self._lock:
            self._listeners.append(fn)

    def _notify(self, request):
        snapshot = request.as_dict()
        for fn in list(self._listeners):
            try:
                fn(snapshot)
            except Exception:
                # A listener must never break the payment end.
                pass

    # ------------------------------------------------------------- controls
    def pause(self):
        with self._lock:
            self._paused = True

    def restart(self):
        with self._lock:
            self._paused = False
            executed = []
            for req in self._requests.values():
                if req.queued:
                    req.queued = False
                    self._execute(req)
                    executed.append(req)
        for req in executed:
            self._notify(req)
        with self._lock:
            return [r.as_dict() for r in self._requests.values()]

    def is_paused(self):
        with self._lock:
            return self._paused

    def set_default_outcome(self, outcome):
        if outcome not in (RECEIVED, NOT_EXECUTED, LOST):
            raise ValueError("bad outcome")
        with self._lock:
            self._default_outcome = outcome

    def schedule_outcome(self, outcome):
        """Apply `outcome` to the next submission only."""
        if outcome not in (RECEIVED, NOT_EXECUTED, LOST):
            raise ValueError("bad outcome")
        with self._lock:
            self._scheduled.append(outcome)

    # ------------------------------------------------------------ submissions
    def submit(self, amount, reference, metadata=None):
        if not isinstance(amount, int):
            raise PaymentError("amount must be an integer")
        with self._lock:
            rid = "pay-%04d" % next(self._seq)
            planned = self._scheduled.pop(0) if self._scheduled \
                else self._default_outcome
            req = PaymentRequest(rid, amount, reference, metadata or {}, planned)
            self._requests[rid] = req
            if self._paused:
                req.queued = True
            else:
                self._execute(req)
            snapshot = req.as_dict()
        self._notify(req)
        return snapshot

    def _execute(self, req):
        if req.planned == LOST:
            req.status = PENDING       # deliberately never acknowledged
            req.history.append("lost")
        else:
            req.status = req.planned
            req.history.append(req.planned)

    # ---------------------------------------------------------------- queries
    def get(self, rid):
        with self._lock:
            req = self._requests.get(rid)
            if req is None:
                raise PaymentError("unknown payment request %s" % rid)
            return req.as_dict()

    def status(self, rid):
        return self.get(rid)["status"]

    def is_known(self, rid):
        return self.status(rid) in KNOWN

    def all_requests(self):
        with self._lock:
            return [r.as_dict() for r in self._requests.values()]

    def pending_requests(self):
        with self._lock:
            return [r.as_dict() for r in self._requests.values()
                    if r.status == PENDING]

    # -------------------------------------------------------------- resolving
    def resolve(self, rid, outcome):
        """Force a decision for a request that was pending or lost."""
        if outcome not in KNOWN:
            raise PaymentError("resolve outcome must be received/not_executed")
        with self._lock:
            req = self._requests.get(rid)
            if req is None:
                raise PaymentError("unknown payment request %s" % rid)
            if req.status in KNOWN:
                if req.status != outcome:
                    raise PaymentError("request %s is already %s" % (rid, req.status))
                return req.as_dict()
            req.status = outcome
            req.queued = False
            req.history.append(outcome)
            snapshot = req.as_dict()
        self._notify(req)
        return snapshot
