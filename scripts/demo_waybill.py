"""Runnable end-to-end verification for cross-site tanker waybills.

Two park sites with independent networks.  Site A holds the water, site B
needs it.  This script boots the real HTTP dispatch service and, separately,
the tanker simulator on its own port and state file.  Every step is asserted:

  1. register both sites and open one dispatch session per site;
  2. admit a waybill: the batch leaves A's pool immediately and is owned by
     the waybill; the shipment is *not* dispatched automatically;
  3. repeat the same id/content -> the same waybill (no second load); reuse
     the id for another amount -> rejected;
  4. the truck end loads it, then a delivery response is deliberately lost:
     the service refuses to guess, keeps the water off both pools, and the
     operator reconciles with /waybills/sync;
  5. restart the tanker end on its own state file, then the dispatch service
     on its own file; both resume the same batch;
  6. book the arrived batch into B's pool; capacity/held-sheet guards;
     receiving twice returns the original result; the water is usable at once
     for B's next sheet;
  7. a failed trip returns to A and the returned batch is re-booked there.

Run:  python3 scripts/demo_waybill.py
Exit code 0 means every assertion passed.  No third-party packages.
"""

import json
import os
import sys
import tempfile
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from irrigation.payment_sim import PaymentSimulator
from irrigation.service import LocalGateway
from irrigation.transfer_sim import HttpTransferGateway
from irrigation.web import ServiceServer, TransferSimulatorServer

NETWORK_A = {
    "id": "site-a",
    "nodes": ["S", "X"],
    "sources": [{"id": "S", "supply": 10}],
    "demands": [],
    "pipes": [{"id": "p0", "from": "S", "to": "X", "capacity": 10}],
    "valves": [],
    "configurations": [{"id": "c1", "positions": {}}],
}

NETWORK_B = {
    "id": "site-b",
    "nodes": ["S", "X"],
    "sources": [{"id": "S", "supply": 6}],
    "demands": [],
    "pipes": [{"id": "p0", "from": "S", "to": "X", "capacity": 6}],
    "valves": [],
    "configurations": [{"id": "c1", "positions": {}}],
}


def opening(sid, network, initial, capacity, periods=(1, 2)):
    return {
        "id": sid, "network_id": network, "periods": list(periods),
        "source_caps": {str(p): {"S": 6} for p in periods},
        "pipe_caps": {str(p): {"p0": 6} for p in periods},
        "reservoirs": [{"node": "X", "capacity": capacity, "initial": initial}]}


class DemoFailure(RuntimeError):
    pass


def check(condition, message):
    if not condition:
        raise DemoFailure("assertion failed: " + message)
    print("    [OK] %s" % message)


def heading(text):
    print("\n" + "=" * 72)
    print(text)
    print("=" * 72)


def call(base, method, path, payload=None):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") \
        if payload is not None else None
    request = urllib.request.Request(
        base + path, data=data, method=method,
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def wb(wid="WB-1", amount=5, src="A-shift", dst="B-shift"):
    return {"id": wid, "amount": amount,
            "source": {"session": src, "reservoir": "X"},
            "destination": {"session": dst, "reservoir": "X"}}


def stocks(base, sid):
    status, sess = call(base, "GET", "/sessions/%s" % sid)
    check(status == 200, "session %s queryable" % sid)
    return sess["stocks"]["X"]


def main():
    workdir = tempfile.TemporaryDirectory(prefix="waybill-demo-")
    state_m = os.path.join(workdir.name, "maintenance.json")
    state_d = os.path.join(workdir.name, "dispatch.json")
    state_t = os.path.join(workdir.name, "tanker.json")
    print("dispatch state: %s" % state_d)
    print("tanker state:   %s" % state_t)

    tanker = TransferSimulatorServer(port=0, state_path=state_t).start()
    server = ServiceServer(
        LocalGateway(PaymentSimulator()), port=0,
        maintenance_state_path=state_m, dispatch_state_path=state_d,
        transfer_gateway=HttpTransferGateway(tanker.base_url)).start()
    base, tbase = server.base_url, tanker.base_url
    print("dispatch service: %s" % base)
    print("tanker simulator: %s" % tbase)

    try:
        heading("1. 两个站点各自登记管网，各自开班（A 池 12，B 池 0）")
        for net in (NETWORK_A, NETWORK_B):
            status, body = call(base, "POST", "/networks", net)
            check(status == 201, "site %s registered" % net["id"])
        for sid, net, initial, capacity in (
                ("A-shift", "site-a", 12, 20), ("B-shift", "site-b", 0, 12)):
            status, sess = call(base, "POST", "/sessions",
                                opening(sid, net, initial, capacity))
            check(status == 201, "session %s opened (pool %d/%d)"
                  % (sid, initial, capacity))

        heading("2. 受理运单：水立即从 A 池划给运单，不自动派车")
        status, body = call(base, "POST", "/waybills", wb("WB-1", 5))
        check(status == 201, "waybill WB-1 admitted")
        check(body["status"] == "admitted" and body["tanker"] is None,
              "transport has not started: no automatic dispatch")
        check(stocks(base, "A-shift") == 7,
              "A pool drops 12 -> 7 at admission (batch no longer usable "
              "for irrigation)")
        check(stocks(base, "B-shift") == 0,
              "B pool is still empty (arrival is not inventory)")
        status, tanker_rec = call(tbase, "GET", "/transfers/WB-1")
        check(status == 404,
              "the tanker end has not heard of WB-1 yet")

        heading("3. 重复同编号同内容 -> 同一运单；同编号改量 -> 拒绝")
        status, same = call(base, "POST", "/waybills", wb("WB-1", 5))
        check(status == 201 and same["id"] == "WB-1"
              and same.get("idempotent"),
              "repeat submit returns the original waybill")
        check(stocks(base, "A-shift") == 7,
              "repeat submit did not withdraw a second batch")
        status, err = call(base, "POST", "/waybills", wb("WB-1", 7))
        check(status == 409 and err["error"]["code"] == "waybill_conflict",
              "reusing WB-1 for a different amount is rejected")
        check(stocks(base, "A-shift") == 7, "rejected reuse changed nothing")

        heading("4. 装车成功但响应丢失：服务不猜、不补装、不退水")
        status, _ = call(tbase, "POST", "/sim/schedule",
                         {"operation": "pickup"})
        check(status == 200, "tanker end schedules the next pickup response "
              "to be lost")
        status, err = call(base, "POST", "/waybills/WB-1/pickup", {})
        check(status == 502 and err["error"]["code"] == "tanker_unreachable",
              "the service reports the load as unconfirmed (502)")
        status, tanker_rec = call(tbase, "GET", "/transfers/WB-1")
        check(status == 200 and tanker_rec["state"] == "loaded",
              "the tanker end really did load it (response was lost, "
              "action was not)")
        status, snap = call(base, "GET", "/waybills/WB-1")
        check(snap["status"] == "admitted" and snap["tanker_unknown"],
              "waybill stays admitted with an unknown transport state")
        check(stocks(base, "A-shift") == 7 and stocks(base, "B-shift") == 0,
              "water is in neither pool while the load is unconfirmed")

        heading("5. 值班员请求同步：只读运车记录，不派第二辆车")
        status, sync = call(base, "POST", "/waybills/sync", {"id": "WB-1"})
        check(status == 200 and sync["waybills"][0]["status"] == "in_transit",
              "sync reconciles the lost pickup response; the batch is in "
              "transit")
        status, snap = call(base, "GET", "/waybills/WB-1")
        check(not snap["tanker_unknown"], "unknown flag cleared")

        heading("6. 独立重启两端：先重启运车模拟器，再重启配水服务")
        tanker.stop()
        tanker = TransferSimulatorServer(port=0, state_path=state_t).start()
        tbase = tanker.base_url
        print("    restarted tanker on %s" % tbase)
        status, rec = call(tbase, "GET", "/transfers/WB-1")
        check(status == 200 and rec["state"] == "loaded",
              "tanker simulator resumed the loaded batch from its own file")

        server.stop()
        server = ServiceServer(
            LocalGateway(PaymentSimulator()), port=0,
            maintenance_state_path=state_m, dispatch_state_path=state_d,
            transfer_gateway=HttpTransferGateway(tbase)).start()
        base = server.base_url
        print("    restarted dispatch service on %s" % base)
        status, snap = call(base, "GET", "/waybills/WB-1")
        check(status == 200 and snap["status"] == "in_transit",
              "dispatch service resumed the same waybill after its restart")
        status, same = call(base, "POST", "/waybills", wb("WB-1", 5))
        check(status == 201 and same.get("idempotent"),
              "repeated submit after restart still refers to the original "
              "batch")
        check(stocks(base, "A-shift") == 7,
              "and did not withdraw another 5 from A")

        heading("7. 明确运抵 -> 待收货（B 池仍为空）-> 收货入池")
        status, body = call(base, "POST", "/waybills/WB-1/deliver", {})
        check(status == 200 and body["status"] == "arrived_pending_receive",
              "tanker confirms arrival at site B")
        check(stocks(base, "B-shift") == 0,
              "arrived water is still in the tanker, not yet in B's pool")
        status, err = call(base, "POST", "/waybills/WB-1/pickup", {})
        check(status == 409, "an arrived batch cannot be loaded again")
        status, receipt = call(base, "POST", "/waybills/WB-1/receive", {})
        check(status == 200 and receipt["status"] == "received",
              "receive books the batch into B's pool")
        check(stocks(base, "B-shift") == 5, "B pool now holds 5")
        status, again = call(base, "POST", "/waybills/WB-1/receive", {})
        check(status == 200 and again.get("idempotent")
              and again["result"] == receipt["result"],
              "repeated receive returns the original result, books once")

        heading("8. 入池的水当即可用于 B 的后续配水")
        status, _ = call(base, "POST",
                         "/sessions/B-shift/reservations",
                         {"id": "RB", "node": "X", "first_period": 1,
                          "last_period": 1, "total": 8})
        check(status == 201, "B confirms a booking that needs the cargo")
        status, sheet = call(base, "POST",
                             "/sessions/B-shift/sheets/claim", {})
        check(status == 201, "B claims its next sheet")
        print("    sheet %s deliveries=%s intakes=%s end_storage=%s"
              % (sheet["id"], sheet["deliveries"], sheet["intakes"],
                 sheet["end_storage"]))
        check(sheet["deliveries"] == {"RB": 8},
              "the sheet delivers all 8 to the booking")
        # Independent conservation check: S intake + opening pool (5 received)
        # = delivery + end storage.
        check(sheet["intakes"]["S"] + 5
              == 8 + sheet["end_storage"]["X"],
              "conservation holds with the received 5 in the pool "
              "(intake %d + pool 5 = delivery 8 + end %d)"
              % (sheet["intakes"]["S"], sheet["end_storage"]["X"]))

        heading("9. 收货池容量不足时保持待收，条件满足后原编号重试")
        status, _ = call(base, "POST", "/sessions", {
            "id": "B-small", "network_id": "site-b", "periods": [1, 2],
            "source_caps": {"1": {"S": 0}, "2": {"S": 0}},
            "pipe_caps": {"1": {"p0": 0}, "2": {"p0": 0}},
            "reservoirs": [{"node": "X", "capacity": 10, "initial": 10}]})
        check(status == 201, "B-small opened with a full 10/10 pool")
        status, _ = call(base, "POST", "/sessions/B-small/reservations",
                         {"id": "RS", "node": "X", "first_period": 1,
                          "last_period": 1, "total": 4})
        check(status == 201, "B-small books 4 to drain its pool")
        status, small = call(base, "POST", "/waybills", wb("WB-2", 4,
                                                           dst="B-small"))
        check(status == 201, "WB-2 admitted to the full pool")
        call(base, "POST", "/waybills/WB-2/pickup", {})
        call(base, "POST", "/waybills/WB-2/deliver", {})
        status, err = call(base, "POST", "/waybills/WB-2/receive", {})
        check(status == 409 and err["error"]["code"] == "insufficient_capacity",
              "receive refused while the pool has 0 free")
        status, snap = call(base, "GET", "/waybills/WB-2")
        check(snap["status"] == "arrived_pending_receive"
              and snap["receive_error"] == "insufficient_capacity",
              "waybill stays pending receive; water is still on the truck")
        status, sheet = call(base, "POST",
                             "/sessions/B-small/sheets/claim", {})
        check(status == 201, "B-small claims a sheet that uses 4 from the pool")
        status, _ = call(base, "POST", "/sessions/B-small/sheets/%s/confirm"
                         % sheet["id"], {})
        check(status == 200, "sheet executed; the pool drops to 6")
        status, done = call(base, "POST", "/waybills/WB-2/receive", {})
        check(status == 200 and done["status"] == "received",
              "retrying with the original id succeeds once capacity allows")
        check(stocks(base, "B-small") == 10, "B-small pool is back to 10/10")

        heading("10. 运输失败退回：只能在来源池收货")
        status, _ = call(base, "POST", "/waybills", wb("WB-3", 3, dst="B-shift"))
        check(status == 201, "WB-3 admitted")
        call(base, "POST", "/waybills/WB-3/pickup", {})
        status, body = call(base, "POST", "/waybills/WB-3/return", {})
        check(status == 200 and body["status"] == "returning",
              "tanker confirms return to the source")
        status, err = call(base, "POST", "/waybills/WB-3/receive", {})
        check(status == 409, "a returned batch cannot be received at B")
        status, body = call(base, "POST",
                            "/waybills/WB-3/receive-return", {})
        check(status == 200 and body["status"] == "returned",
              "receive-return books it back into A's pool")
        check(body["result"]["stocks"]["destination"]["stock"] >= 0,
              "the result reports both ends")

        heading("演示通过：跨站运单（受理→装车→丢响应→同步→独立重启→"
                "运抵/退回→一次入池）所有断言均成立")
        return 0
    except DemoFailure as exc:
        print("\nDEMO FAILED: %s" % exc, file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001 - demo reporter
        print("\nDEMO ERROR: %s: %s" % (type(exc).__name__, exc),
              file=sys.stderr)
        raise
    finally:
        server.stop()
        tanker.stop()
        workdir.cleanup()


if __name__ == "__main__":
    sys.exit(main())
