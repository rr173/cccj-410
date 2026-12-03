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
"""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlparse

from .payment_sim import KNOWN, PaymentError, PaymentSimulator
from .maintenance import MaintenanceService
from .network import MAX_READS, MAX_SWITCHES
from .service import ServiceError, SettlementService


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


# ----------------------------------------------------------------- service
def make_service_router(svc, maintenance=None):
    def router(method, raw_path, payload):
        path = unquote(urlparse(raw_path).path)
        parts = [p for p in path.split("/") if p]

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


class ServiceServer:
    def __init__(self, gateway, host="127.0.0.1", port=8090,
                 maintenance_state_path=None, maintenance_seed=None):
        self.svc = SettlementService(gateway)
        self.maintenance = MaintenanceService(
            state_path=maintenance_state_path, seed=maintenance_seed)
        self._server = _make_server(
            make_service_router(self.svc, self.maintenance), host, port)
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
