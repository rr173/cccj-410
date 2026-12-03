"""HTTP front ends: the payment simulator and the settlement service.

Both are plain ``http.server`` applications so the whole thing runs on a
standard Python install with no third-party packages.

Simulator endpoints (default 127.0.0.1:8091)
-------------------------------------------
POST /pay                       {"amount", "reference", "metadata"} -> request
GET  /payments/<id>             current status
GET  /payments                  all requests
POST /sim/pause                 stop executing submissions (they queue)
POST /sim/restart               resume; queued submissions execute now
POST /sim/resolve               {"id": ..., "outcome": "received"|"not_executed"}
POST /sim/outcome               {"outcome": ...} default outcome for new payments
POST /sim/schedule              {"outcome": ...} outcome for the next payment

Service endpoints (default 127.0.0.1:8090)
------------------------------------------
POST /windows                   create a window
GET  /windows                   list windows
GET  /windows/<wid>             window status
POST /windows/<wid>/records     apply a correction
GET  /windows/<wid>/bounds      per-plot minimum and maximum
GET  /windows/<wid>/ledger      bills, payments, pauses
POST /windows/<wid>/bills       {"group": [...]} request a bill
GET  /windows/<wid>/groups/<g>  one group (g is comma-separated plot ids)
POST /reconcile                 push retryable groups
POST /poll                      fetch payment statuses from the payment end

Maintenance endpoints (same service, simulated pipe network)
-------------------------------------------------------------
POST /networks                  register a directed network, valves and the
                                complete set of possible valve configurations
GET  /networks                  list registered networks
GET  /networks/<nid>            network state, belief, plan and permit
POST /networks/<nid>/demands    replace minimum demands (accepted only when
                                every possible configuration still supplies)
POST /networks/<nid>/plans      {"target", "switch_budget", "read_budget"}
GET  /networks/<nid>/plan       the active/last plan with its full step tree
POST /networks/<nid>/plan/advance
                                execute one plan step; reads are answered by
                                the simulator, retries are idempotent
GET  /networks/<nid>/permit     the issued maintenance permit, if held
POST /networks/<nid>/permit/return
                                hand the permit back before any new switching

Dispatch shift endpoints (same service, sessions over a registered network)
--------------------------------------------------------------------------
POST /sessions                  open a shift session (period caps, reservoirs)
GET  /sessions                 list sessions (?network_id= filters)
GET  /sessions/<sid>           full state: periods, stocks, reservations,
                                held sheet, sheets and receipts
POST /sessions/<sid>/reservations
                                confirm a booking (feasibility-checked)
GET  /sessions/<sid>/reservations/<rid>
                                delivery progress and delivery log
POST /sessions/<sid>/reservations/<rid>/cancel
                                cancel the undelivered remainder (DELETE alias)
POST /sessions/<sid>/sheets/claim
                                claim the next period's fixed sheet
GET  /sessions/<sid>/sheets/held
                                the currently held sheet
GET  /sessions/<sid>/sheets/<sheet_id>
                                one sheet record
POST /sessions/<sid>/sheets/<sheet_id>/confirm
                                execute; repeats return the original receipt
POST /sessions/<sid>/sheets/<sheet_id>/withdraw
                                withdraw an unexecuted sheet (DELETE alias)
GET  /sessions/<sid>/receipts
GET  /sessions/<sid>/receipts/<sheet_id>
                                executed receipts, queryable by sheet id

Cross-site tanker waybills (same service, separate truck simulator)
-------------------------------------------------------------------
POST /waybills                  {id, amount, source{session,reservoir},
                                destination{session,reservoir}} -> admit; the
                                water is withdrawn from the source pool now
GET  /waybills                  list (?session= filters)
GET  /waybills/<wid>            both ends, amount, transport and receive state
POST /waybills/<wid>/pickup     ask the truck end to load and confirm it
POST /waybills/<wid>/deliver    truck end says it reached the destination
POST /waybills/<wid>/return     truck end says it came back to the source
POST /waybills/<wid>/receive    book an arrived batch into the destination pool
POST /waybills/<wid>/receive-return
                                book a returned batch back into the source pool
POST /waybills/sync             read the truck end's recorded state, no motion

Truck simulator endpoints (separate process, default 127.0.0.1:8092)
--------------------------------------------------------------------
POST /transfers/pickup          {"id","amount","source","destination"}
POST /transfers/<id>/deliver    confirm arrival at the destination
POST /transfers/<id>/return     confirm return to the source
GET  /transfers/<id>            recorded physical state
GET  /transfers                 all records
POST /sim/schedule              {"operation":"pickup"|"deliver"|"return"}: the
                                next matching call applies but answers "lost"
GET  /sim/state                 loss queue and all records

The prefixes /shifts, /dispatch and /dispatch-sessions are aliases for
/sessions, and POST/GET /networks/<nid>/dispatch-sessions scope a session to
that registered site.
"""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

from .payment_sim import KNOWN, PaymentError, PaymentSimulator
from .maintenance import MaintenanceService
from .dispatch import SESSION_PREFIXES, DispatchService
from .network import MAX_READS, MAX_SWITCHES
from .service import ServiceError, SettlementService
from .transfer_sim import ResponseLost


def _read_json(handler):
    length = handler.headers.get("Content-Length")
    if not length:
        return {}
    try:
        body = handler.rfile.read(int(length))
        return json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise ValueError("request body must be JSON")


class _Handler(BaseHTTPRequestHandler):
    router = None

    def log_message(self, fmt, *args):
        if getattr(self.server, "quiet", True):
            return
        super().log_message(fmt, *args)

    def _send(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def do_DELETE(self):
        self._dispatch("DELETE")

    def _dispatch(self, method):
        try:
            payload = _read_json(self) if method == "POST" else {}
        except ValueError as exc:
            self._send(400, {"error": {"code": "bad_json", "message": str(exc)}})
            return
        try:
            status, out = self.router(method, self.path, payload)
        except ServiceError as exc:
            self._send(exc.status, exc.as_dict())
            return
        except PaymentError as exc:
            self._send(400, {"error": {"code": "payment_error", "message": str(exc)}})
            return
        except KeyError as exc:
            self._send(400, {"error": {"code": "missing_field",
                                       "message": "missing field %s" % exc}})
            return
        except Exception as exc:                       # pragma: no cover
            self._send(500, {"error": {"code": "internal",
                                       "message": "%s: %s" % (type(exc).__name__, exc)}})
            return
        self._send(status, out)


def _make_server(router, host, port):
    handler = type("BoundHandler", (_Handler,), {"router": staticmethod(router)})
    server = ThreadingHTTPServer((host, port), handler)
    server.daemon_threads = True
    return server


# --------------------------------------------------------------------- sim
def make_simulator_router(sim):
    def router(method, raw_path, payload):
        path = unquote(urlparse(raw_path).path)
        parts = [p for p in path.split("/") if p]

        if method == "GET" and parts == ["payments"]:
            return 200, {"requests": sim.all_requests()}
        if method == "GET" and len(parts) >= 2 and parts[0] == "payments":
            return 200, sim.get(parts[1])
        if method == "POST" and parts == ["pay"]:
            return 201, sim.submit(int(payload["amount"]), payload["reference"],
                                   payload.get("metadata"))
        if method == "POST" and parts == ["sim", "pause"]:
            sim.pause()
            return 200, {"paused": True}
        if method == "POST" and parts == ["sim", "restart"]:
            requests = sim.restart()
            return 200, {"paused": False, "requests": requests}
        if method == "POST" and parts == ["sim", "resolve"]:
            return 200, sim.resolve(payload["id"], payload["outcome"])
        if method == "POST" and parts == ["sim", "outcome"]:
            sim.set_default_outcome(payload["outcome"])
            return 200, {"default_outcome": payload["outcome"]}
        if method == "POST" and parts == ["sim", "schedule"]:
            sim.schedule_outcome(payload["outcome"])
            return 200, {"scheduled": payload["outcome"]}
        if method == "GET" and parts == ["sim", "state"]:
            return 200, {
                "paused": sim.is_paused(),
                "pending": sim.pending_requests(),
                "requests": sim.all_requests(),
            }
        raise KeyError("path")
    return router


# ---------------------------------------------------------- truck simulator
def make_transfer_simulator_router(sim):
    from .transfer_sim import TransferError

    def router(method, raw_path, payload):
        path = unquote(urlparse(raw_path).path)
        parts = [p for p in path.split("/") if p]
        try:
            if method == "POST" and parts == ["transfers", "pickup"]:
                return 201, sim.pickup(payload)
            if method == "GET" and parts == ["transfers"]:
                return 200, {"transfers": sim.all_transfers()}
            if method == "POST" and parts == ["sim", "schedule"]:
                sim.schedule_loss(payload.get("operation"))
                return 200, {"scheduled_loss": payload.get("operation")}
            if method == "GET" and parts == ["sim", "state"]:
                return 200, sim.state()
            if len(parts) == 2 and parts[0] == "transfers" and method == "GET":
                return 200, sim.get(parts[1])
            if len(parts) == 3 and parts[0] == "transfers" and method == "POST":
                if parts[2] == "deliver":
                    return 200, sim.deliver(parts[1])
                if parts[2] in ("return", "return-to-source"):
                    return 200, sim.return_to_source(parts[1])
            raise KeyError("path")
        except TransferError as exc:
            raise ServiceError(exc.status, exc.code, exc.message, exc.details)
        except ResponseLost as exc:
            # Applied on the truck end, but the caller must not hear back.
            raise ServiceError(504, "response_lost", str(exc))
    return router


# ----------------------------------------------------------------- service
def _waybill_route(waybills, method, parts, payload, query=None):
    if waybills is None:
        raise KeyError("path")
    query = query or {}

    if parts == ["waybills"]:
        if method == "POST":
            return 201, waybills.create(payload)
        if method == "GET":
            session = query.get("session", [None])[0]
            return 200, waybills.list(session=session)
        raise KeyError("path")

    if parts == ["waybills", "sync"] and method == "POST":
        return 200, waybills.sync(payload.get("id"))

    if len(parts) >= 2 and parts[0] == "waybills":
        wid = parts[1]
        rest = parts[2:]
        if method == "GET" and not rest:
            return 200, waybills.get(wid)
        if method == "POST" and rest == ["pickup"]:
            return 200, waybills.pickup(wid)
        if method == "POST" and rest == ["deliver"]:
            return 200, waybills.deliver(wid)
        if method == "POST" and rest in (["return"], ["return-to-source"]):
            return 200, waybills.return_to_source(wid)
        if method == "POST" and rest == ["receive"]:
            return 200, waybills.receive(wid)
        if method == "POST" and rest == ["receive-return"]:
            return 200, waybills.receive_return(wid)
    raise KeyError("path")


def _dispatch_route(dispatch, method, parts, payload, query=None):
    """Route the /sessions (and alias prefixes) dispatch surface."""
    query = query or {}
    # parts[0] is already canonicalised to "sessions".
    if len(parts) == 1:
        if method == "POST":
            return 201, dispatch.open_session(payload)
        if method == "GET":
            network_id = query.get("network_id", [None])[0]
            return 200, dispatch.list_sessions(network_id=network_id)
        raise KeyError("path")

    sid = parts[1]
    rest = parts[2:]

    if not rest:
        if method == "GET":
            return 200, dispatch.session_snapshot(sid)
        raise KeyError("path")

    # /sessions/<sid>/reservations[...]
    if rest[0] in ("reservations", "reservation", "bookings"):
        rest = ["reservations"] + rest[1:]
        if len(rest) == 1 and method == "POST":
            out = dispatch.add_reservation(sid, payload)
            return 201, out
        if len(rest) == 2 and method == "GET":
            return 200, dispatch.reservation_state(sid, rest[1])
        if len(rest) == 2 and method == "DELETE":
            return 200, dispatch.cancel_reservation(sid, rest[1])
        if len(rest) == 3 and rest[2] == "cancel" and method == "POST":
            return 200, dispatch.cancel_reservation(sid, rest[1])
        raise KeyError("path")

    # /sessions/<sid>/sheets/...  (also accepts the singular "sheet")
    if rest[0] in ("sheets", "sheet", "shift-sheets", "shift-sheet"):
        rest = ["sheets"] + rest[1:]
        if len(rest) == 1 and method == "POST":
            claimed = dispatch.claim_sheet(sid)
            sheet = claimed["sheet"]
            return 201, {**sheet, "sheet": sheet, "session": claimed["session"]}
        if len(rest) == 2 and rest[1] in ("claim",) and method == "POST":
            claimed = dispatch.claim_sheet(sid)
            sheet = claimed["sheet"]
            return 201, {**sheet, "sheet": sheet, "session": claimed["session"]}
        if len(rest) == 2 and rest[1] == "held" and method == "GET":
            return 200, dispatch.held_sheet(sid)
        if len(rest) == 2 and method == "GET":
            return 200, dispatch.get_sheet(sid, rest[1])
        if len(rest) == 2 and method == "DELETE":
            return 200, dispatch.withdraw_sheet(sid, rest[1])
        if len(rest) == 3 and rest[2] == "confirm" and method == "POST":
            out = dispatch.confirm_sheet(sid, rest[1])
            receipt = out["receipt"]
            return 200, {**receipt, "receipt": receipt,
                         "idempotent": out["idempotent"],
                         "sheet": out["sheet"], "session": out["session"]}
        if len(rest) == 3 and rest[2] == "withdraw" and method == "POST":
            return 200, dispatch.withdraw_sheet(sid, rest[1])
        raise KeyError("path")

    # /sessions/<sid>/receipts[...]
    if rest[0] in ("receipts", "receipt"):
        if len(rest) == 1 and method == "GET":
            return 200, dispatch.list_receipts(sid)
        if len(rest) == 2 and method == "GET":
            return 200, dispatch.get_receipt(sid, rest[1])
        raise KeyError("path")

    raise KeyError("path")


def make_service_router(svc, maintenance=None, dispatch=None, waybills=None):
    def router(method, raw_path, payload):
        path = unquote(urlparse(raw_path).path)
        parts = [p for p in path.split("/") if p]
        query = parse_qs(urlparse(raw_path).query)

        if method == "POST" and parts == ["windows"]:
            return 201, svc.create_window(payload["id"], payload["plots"],
                                          payload.get("records", []))
        if method == "GET" and parts == ["windows"]:
            return 200, {"windows": svc.list_windows()}
        if method == "POST" and parts == ["reconcile"]:
            return 200, svc.reconcile(payload.get("window"))
        if method == "POST" and parts == ["poll"]:
            return 200, svc.poll(payload.get("window"))

        # --------------------------------------- maintenance / valve workflow
        if maintenance is not None:
            if method == "POST" and parts == ["networks"]:
                return 201, maintenance.register_network(payload)
            if method == "GET" and parts == ["networks"]:
                return 200, {"networks": maintenance.list_networks()}
            if len(parts) >= 2 and parts[0] == "networks":
                nid = parts[1]
                rest = parts[2:]
                if method == "GET" and not rest:
                    return 200, maintenance.get_network(nid)
                if method == "POST" and rest == ["demands"]:
                    return 200, maintenance.change_demands(
                        nid, payload.get("demands", []))
                if method == "POST" and rest == ["plans"]:
                    return 201, maintenance.create_plan(
                        nid, payload["target"],
                        payload.get("switch_budget", MAX_SWITCHES),
                        payload.get("read_budget", MAX_READS))
                if method == "GET" and rest == ["plan"]:
                    return 200, maintenance.get_plan(nid)
                if method == "POST" and rest == ["plan", "advance"]:
                    return 200, maintenance.advance(
                        nid, payload["step"],
                        payload.get("idempotency_key"))
                if method == "GET" and rest == ["permit"]:
                    return 200, maintenance.get_permit(nid)
                if method == "POST" and rest == ["permit", "return"]:
                    return 200, maintenance.return_permit(nid)
                # Dispatch sessions opened against this registered site.
                if dispatch is not None and rest in (["dispatch-sessions"],
                                                     ["shifts"]):
                    if method == "POST":
                        body = dict(payload)
                        body["network_id"] = nid
                        return 201, dispatch.open_session(body)
                    if method == "GET":
                        return 200, dispatch.list_sessions(network_id=nid)

        # --------------------------------------------- dispatch shift sheets
        if dispatch is not None and parts and parts[0] in SESSION_PREFIXES:
            # Canonicalise the documented prefixes (/shifts, /dispatch, ...).
            parts = ["sessions"] + parts[1:]
            return _dispatch_route(dispatch, method, parts, payload, query)

        # --------------------------------------------- cross-site waybills
        if waybills is not None and parts and parts[0] == "waybills":
            return _waybill_route(waybills, method, parts, payload, query)

        if len(parts) >= 2 and parts[0] == "windows":
            wid = parts[1]
            rest = parts[2:]
            if method == "GET" and not rest:
                return 200, svc.get_window(wid)
            if method == "GET" and rest == ["bounds"]:
                return 200, svc.plot_bounds(wid)
            if method == "GET" and rest == ["ledger"]:
                return 200, svc.ledger(wid)
            if method == "POST" and rest == ["records"]:
                return 200, svc.apply_correction(
                    wid, records=payload.get("records"),
                    add=payload.get("add"), delete=payload.get("delete"))
            if method == "POST" and rest == ["bills"]:
                return 201, svc.request_bill(wid, payload["group"])
            if method == "GET" and len(rest) == 2 and rest[0] == "groups":
                group = rest[1].split(",") if rest[1] else []
                return 200, svc.group_state(wid, group)
        raise KeyError("path")
    return router


class SimulatorServer:
    def __init__(self, host="127.0.0.1", port=8091):
        self.sim = PaymentSimulator()
        self._server = _make_server(make_simulator_router(self.sim), host, port)
        self._thread = None
        self.host, self.port = self._server.server_address[:2]

    def start(self):
        self._thread = threading.Thread(target=self._server.serve_forever,
                                        name="simulator", daemon=True)
        self._thread.start()
        return self

    def stop(self):
        self._server.shutdown()
        self._server.server_close()

    @property
    def base_url(self):
        return "http://%s:%d" % (self.host, self.port)


class TransferSimulatorServer:
    """The separate tanker simulator (own port, own state file)."""

    def __init__(self, host="127.0.0.1", port=8092, state_path=None):
        from .transfer_sim import TransferSimulator
        self.sim = TransferSimulator(state_path=state_path)
        self._server = _make_server(
            make_transfer_simulator_router(self.sim), host, port)
        self._thread = None
        self.host, self.port = self._server.server_address[:2]

    def start(self):
        self._thread = threading.Thread(target=self._server.serve_forever,
                                        name="tanker-simulator", daemon=True)
        self._thread.start()
        return self

    def stop(self):
        self._server.shutdown()
        self._server.server_close()

    @property
    def base_url(self):
        return "http://%s:%d" % (self.host, self.port)


class ServiceServer:
    def __init__(self, gateway, host="127.0.0.1", port=8090,
                 maintenance_state_path=None, maintenance_seed=None,
                 dispatch_state_path=None, transfer_gateway=None):
        from .waybills import TransferWaybillService
        self.svc = SettlementService(gateway)
        self.maintenance = MaintenanceService(
            state_path=maintenance_state_path, seed=maintenance_seed)
        self.dispatch = DispatchService(
            maintenance=self.maintenance, state_path=dispatch_state_path)
        self.waybills = TransferWaybillService(self.dispatch,
                                                transfer_gateway)
        self._server = _make_server(
            make_service_router(self.svc, self.maintenance, self.dispatch,
                                self.waybills),
            host, port)
        self._thread = None
        self.host, self.port = self._server.server_address[:2]

    def start(self):
        self._thread = threading.Thread(target=self._server.serve_forever,
                                        name="service", daemon=True)
        self._thread.start()
        return self

    def stop(self):
        self._server.shutdown()
        self._server.server_close()

    @property
    def base_url(self):
        return "http://%s:%d" % (self.host, self.port)
