"""Runnable end-to-end verification for the simulated irrigation shifts.

This script boots the real HTTP service (same ``irrigation.web.ServiceServer``
the CLI uses), registers the park network through the maintenance surface,
opens a four-period / two-reservoir dispatch session and walks the complete
operator workflow with assertions at every step:

  1. register the reused pipe topology (POST /networks);
  2. open a shift session with per-period source/pipe caps (zeros allowed),
     two reservoirs, capacities and opening stocks;
  3. confirm five reservations and reject an impossible sixth;
  4. claim the period-1 sheet and independently re-check conservation,
     capacities, windows and stock bounds;
  5. reject a second held sheet; while the sheet is held, admit a small
     later-window booking and reject an impossible one (held-sheet aware check);
  6. cancel is blocked while the held sheet feeds the reservation; withdraw
     the sheet, confirm it is dead, then cancel;
  7. restart the service from the JSON state files in a fresh process-style
     server and continue;
  8. execute every remaining period; repeating a confirmation returns the
     original receipt and never advances twice;
  9. query delivery progress, final stocks and historical receipts by id.

Run:  python3 scripts/demo_dispatch.py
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
from irrigation.web import ServiceServer

NETWORK = {
    "id": "park-demo",
    "nodes": ["S", "X", "M", "D"],
    "sources": [{"id": "S", "supply": 10}],
    "demands": [{"id": "D", "demand": 0}],
    "pipes": [
        {"id": "p0", "from": "S", "to": "X", "capacity": 10},
        {"id": "p1", "from": "X", "to": "D", "capacity": 10},
        {"id": "pA", "from": "X", "to": "M", "capacity": 5, "valve": "rA"},
        {"id": "pB", "from": "X", "to": "M", "capacity": 5, "valve": "rB"},
        {"id": "vAp", "from": "M", "to": "D", "capacity": 5, "valve": "vA"},
        {"id": "vBp", "from": "M", "to": "D", "capacity": 5, "valve": "vB"},
    ],
    "valves": [
        {"id": "rA", "pipe": "pA", "remote": True, "readable": True},
        {"id": "rB", "pipe": "pB", "remote": True, "readable": True},
        {"id": "vA", "pipe": "vAp", "remote": False, "readable": True},
        {"id": "vB", "pipe": "vBp", "remote": False, "readable": True},
    ],
    "configurations": [
        {"id": "world-A", "positions": {"rA": "open", "rB": "closed",
                                        "vA": "closed", "vB": "open"}},
        {"id": "world-B", "positions": {"rA": "closed", "rB": "open",
                                        "vA": "open", "vB": "closed"}},
    ],
    "actual_configuration": "world-A",
}

OPENING = {
    "id": "park-shift",
    "network_id": "park-demo",
    "periods": [1, 2, 3, 4],
    # Period 2 has zero source supply and p0 closed: the X pool's opening
    # stock must carry the system through that period.
    "source_caps": {
        "1": {"S": 10}, "2": {"S": 0}, "3": {"S": 10}, "4": {"S": 8}},
    "pipe_caps": {
        "1": {"p0": 10, "p1": 6, "pA": 5, "pB": 0, "vAp": 5, "vBp": 5},
        "2": {"p0": 0, "p1": 4, "pA": 5, "pB": 5, "vAp": 5, "vBp": 5},
        "3": {"p0": 10, "p1": 10, "pA": 5, "pB": 5, "vAp": 5, "vBp": 5},
        "4": {"p0": 8, "p1": 10, "pA": 5, "pB": 5, "vAp": 5, "vBp": 5}},
    "reservoirs": [
        {"node": "X", "capacity": 20, "initial": 4},
        {"node": "M", "capacity": 10, "initial": 0}],
}

BOOKINGS = [
    {"id": "R1", "node": "D", "first_period": 1, "last_period": 3, "total": 10},
    {"id": "R2", "node": "D", "first_period": 2, "last_period": 4, "total": 6},
    {"id": "R3", "node": "M", "first_period": 1, "last_period": 1, "total": 3},
    {"id": "R4", "node": "X", "first_period": 2, "last_period": 2, "total": 2},
    {"id": "R5", "node": "D", "first_period": 4, "last_period": 4, "total": 5},
]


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


def verify_sheet(sheet, opening, stocks_before, reservations_by_id):
    """Re-check one claimed sheet against the registration and守恒 rules."""
    period = sheet["period"]
    j = opening["periods"].index(period)
    src_caps = opening["source_caps"][str(period)]
    pipe_caps = opening["pipe_caps"][str(period)]
    nodes = NETWORK["nodes"]
    pipes = NETWORK["pipes"]

    for sid, amount in sheet["intakes"].items():
        check(isinstance(amount, int) and 0 <= amount <= src_caps[sid],
              "intake %s=%d within source cap %d" % (sid, amount, src_caps[sid]))
    for pipe in pipes:
        pid = pipe["id"]
        amount = sheet["flows"][pid]
        check(isinstance(amount, int) and 0 <= amount <= pipe_caps[pid],
              "pipe %s flow=%d within cap %d" % (pid, amount, pipe_caps[pid]))
    for rid, amount in sheet["deliveries"].items():
        r = reservations_by_id[rid]
        check(isinstance(amount, int) and amount > 0,
              "delivery %s -> %d is positive integer" % (rid, amount))
        check(r["first_period"] <= period <= r["last_period"],
              "delivery %s in its receipt window" % rid)

    balance = {node: 0 for node in nodes}
    for sid, amount in sheet["intakes"].items():
        balance[sid] += amount
    for pipe in pipes:
        amount = sheet["flows"][pipe["id"]]
        balance[pipe["from"]] -= amount
        balance[pipe["to"]] += amount
    for rid, amount in sheet["deliveries"].items():
        balance[reservations_by_id[rid]["node"]] -= amount
    for res in opening["reservoirs"]:
        node = res["node"]
        z = sheet["end_storage"][node]
        check(isinstance(z, int) and 0 <= z <= res["capacity"],
              "reservoir %s end stock=%d within [0,%d]"
              % (node, z, res["capacity"]))
        balance[node] += stocks_before[node]
        balance[node] -= z
    check(all(v == 0 for v in balance.values()),
          "node water conservation holds for every node: %s" % balance)


def compact_sheet(sheet):
    return {
        "sheet": sheet["id"], "period": sheet["period"],
        "intakes": sheet["intakes"], "flows": sheet["flows"],
        "deliveries": sheet["deliveries"], "end_storage": sheet["end_storage"]}


def main():
    workdir = tempfile.TemporaryDirectory(prefix="dispatch-demo-")
    state_m = os.path.join(workdir.name, "maintenance.json")
    state_d = os.path.join(workdir.name, "dispatch.json")
    print("state files: %s\n              %s" % (state_m, state_d))

    server = ServiceServer(
        LocalGateway(PaymentSimulator()), port=0,
        maintenance_state_path=state_m, dispatch_state_path=state_d).start()
    base = server.base_url
    print("service listening on %s" % base)
    try:
        heading("1. 沿用已登记站点的管网拓扑（检修侧 POST /networks）")
        status, body = call(base, "POST", "/networks", NETWORK)
        check(status == 201, "network park-demo registered (status %d)" % status)

        heading("2. 开班：4 个连续时段、逐时段水源/管路容量（含 0）、2 座蓄水池")
        status, sess = call(base, "POST", "/sessions", OPENING)
        check(status == 201, "session %s opened" % OPENING["id"])
        check(sess["current_period"] == 1 and sess["stocks"] == {"X": 4, "M": 0},
              "current period is 1 and opening stocks are X=4, M=0")

        heading("3. 提前接预约：5 笔全部确认；超出剩余能力的第 6 笔被拒绝且不留变更")
        reservations = {}
        for booking in BOOKINGS:
            status, body = call(base, "POST",
                                "/sessions/park-shift/reservations", booking)
            check(status == 201, "reservation %s confirmed (total %d)"
                  % (booking["id"], booking["total"]))
            reservations[booking["id"]] = dict(booking, delivered=0,
                                               status="active")
        status, rejected = call(base, "POST",
                                "/sessions/park-shift/reservations",
                                {"id": "R-BIG", "node": "D",
                                 "first_period": 1, "last_period": 4,
                                 "total": 10 ** 6})
        check(status == 409 and rejected["error"]["code"] == "reservation_infeasible",
              "impossible reservation rejected with reservation_infeasible")
        status, snap = call(base, "GET", "/sessions/park-shift")
        check(len(snap["reservations"]) == 5, "rejected booking left no record")

        heading("4. 领取第 1 班配水单（逐水源/逐管路/逐预约/逐池期末存水）")
        status, sheet1 = call(base, "POST",
                              "/sessions/park-shift/sheets/claim", {})
        check(status == 201, "sheet %s claimed for period %s"
              % (sheet1["id"], sheet1["period"]))
        print(json.dumps(compact_sheet(sheet1), ensure_ascii=False, indent=2))
        verify_sheet(sheet1, OPENING, {"X": 4, "M": 0}, reservations)

        heading("5. 同一班只允许一张有效班单")
        status, dup = call(base, "POST",
                           "/sessions/park-shift/sheets/claim", {})
        check(status == 409 and dup["error"]["code"] == "sheet_already_held",
              "second claim rejected with sheet_already_held")

        heading("6. 在手班单期间仍可接单：按班单安排考虑本班与下一班可用水")
        # A tiny later-window booking fits the held-sheet continuation.
        status, late = call(base, "POST",
                            "/sessions/park-shift/reservations",
                            {"id": "R6", "node": "D",
                             "first_period": 3, "last_period": 4, "total": 1})
        if status == 201:
            check(True, "later-window booking R6 accepted under held sheet")
            reservations["R6"] = {"id": "R6", "node": "D", "first_period": 3,
                                   "last_period": 4, "total": 1}
        else:
            check(False, "R6 accepted under held sheet (got %s %s)"
                  % (status, late.get("error", {}).get("code")))
        status, held_big = call(base, "POST",
                                "/sessions/park-shift/reservations",
                                {"id": "R-BIG2", "node": "D",
                                 "first_period": 2, "last_period": 4,
                                 "total": 10 ** 6})
        check(status == 409
              and held_big["error"]["code"] == "reservation_infeasible",
              "held-sheet-aware feasibility rejects the oversized booking")

        heading("7. 取消规则：班单会给已取消部分送水时必须先撤回班单")
        fed = next(iter(sheet1["deliveries"]))
        print("    sheet %s plans delivery to reservation %s"
              % (sheet1["id"], fed))
        status, blocked = call(
            base, "POST",
            "/sessions/park-shift/reservations/%s/cancel" % fed, {})
        check(status == 409
              and blocked["error"]["code"] == "withdraw_sheet_required",
              "cancel of %s blocked with withdraw_sheet_required" % fed)
        status, withdrawn = call(
            base, "POST",
            "/sessions/park-shift/sheets/%s/withdraw" % sheet1["id"], {})
        check(status == 200 and withdrawn["sheet"]["status"] == "withdrawn",
              "sheet %s withdrawn" % sheet1["id"])
        status, dead = call(
            base, "POST",
            "/sessions/park-shift/sheets/%s/confirm" % sheet1["id"], {})
        check(status == 409 and dead["error"]["code"] == "sheet_withdrawn",
              "withdrawn sheet cannot be confirmed")
        status, cancelled = call(
            base, "POST",
            "/sessions/park-shift/reservations/%s/cancel" % fed, {})
        check(status == 200 and cancelled["status"] == "canceled"
              and cancelled["delivered"] == 0,
              "reservation %s canceled after withdrawal; delivered history "
              "stays empty (nothing was executed)" % fed)
        reservations.pop(fed, None)

        heading("8. 模拟进程重启：用原状态文件启动新服务，继续领取/执行/查询")
        server.stop()
        server = ServiceServer(
            LocalGateway(PaymentSimulator()), port=0,
            maintenance_state_path=state_m, dispatch_state_path=state_d).start()
        base = server.base_url
        print("    restarted service on %s" % base)
        status, resumed = call(base, "GET", "/sessions/park-shift")
        check(status == 200 and resumed["cursor"] == 0
              and resumed["held_sheet"] is None,
              "session resumed at period 1 with no held sheet")
        status, net = call(base, "GET", "/networks/park-demo")
        check(status == 200, "registered topology survived restart")

        heading("9. 逐班领取并确认 4 个时段；重复确认返回原回执且不重复推进")
        executed_ids = []
        for period_index in range(4):
            status, sheet = call(base, "POST",
                                 "/sessions/park-shift/sheets/claim", {})
            check(status == 201, "claim period %s -> %s"
                  % (OPENING["periods"][period_index], sheet["id"]))
            stocks_before = {r["node"]: r["stock"]
                             for r in call(base, "GET",
                                           "/sessions/park-shift")[1]["reservoirs"]}
            verify_sheet(sheet, OPENING, stocks_before, reservations)
            status, receipt_resp = call(
                base, "POST",
                "/sessions/park-shift/sheets/%s/confirm" % sheet["id"], {})
            check(status == 200 and receipt_resp["idempotent"] is False,
                  "confirm %s books deliveries/stocks and advances period"
                  % sheet["id"])
            receipt = receipt_resp["receipt"]
            executed_ids.append(sheet["id"])
            print("    回执 %s 时段%s: 交付 %s 期末存水 %s"
                  % (receipt["sheet_id"], receipt["period"],
                     receipt["deliveries"], receipt["end_storage"]))
            status, repeat = call(
                base, "POST",
                "/sessions/park-shift/sheets/%s/confirm" % sheet["id"], {})
            check(status == 200 and repeat["idempotent"] is True
                  and repeat["receipt"] == receipt,
                  "repeated confirm of %s returns the original receipt"
                  % sheet["id"])
            status, progress = call(base, "GET", "/sessions/park-shift")
            check(progress["cursor"] == period_index + 1,
                  "cursor now %d" % (period_index + 1))

        heading("10. 最终查询：预约交付进度、当前时段/池存、已执行回执")
        status, final = call(base, "GET", "/sessions/park-shift")
        check(final["status"] == "completed" and final["cursor"] == 4,
              "session completed after all 4 periods")
        print("    current period: %s (all periods executed)"
              % final["current_period"])
        print("    final reservoir stocks: %s" % final["stocks"])
        for r in final["reservations"]:
            print("    reservation %-4s node=%-2s window=%d..%d "
                  "status=%-9s delivered=%d/%d logs=%d"
                  % (r["id"], r["node"], r["first_period"], r["last_period"],
                     r["status"], r["delivered"], r["total"],
                     len(r["deliveries"])))
            if r["id"] == fed:
                check(r["status"] == "canceled",
                      "canceled reservation %s stays canceled with records" % fed)
            else:
                check(r["status"] == "fulfilled"
                      and r["delivered"] == r["total"],
                      "reservation %s fully delivered" % r["id"])
        status, receipts = call(base, "GET", "/sessions/park-shift/receipts")
        check([rc["sheet_id"] for rc in receipts["receipts"]] == executed_ids,
              "receipt list holds exactly %s" % executed_ids)
        status, old_rc = call(
            base, "GET",
            "/sessions/park-shift/receipts/%s" % executed_ids[0])
        check(status == 200
              and old_rc["receipt"]["sheet_id"] == executed_ids[0],
              "historical receipt %s queryable by original sheet id after "
              "restart" % executed_ids[0])
        status, dead_rc = call(
            base, "GET", "/sessions/park-shift/receipts/sheet-0001")
        check(status == 404, "withdrawn sheet-0001 has no execution receipt")

        heading("演示通过：配水班次全流程（受理→班单→撤回/取消→执行→回执→重启）"
                "所有断言均成立")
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
        workdir.cleanup()


if __name__ == "__main__":
    sys.exit(main())
