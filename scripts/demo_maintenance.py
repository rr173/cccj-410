"""Runnable demo of the maintenance valve workflow.

The park network below has two parallel routes from the junction X to the
maintenance node M, each route consisting of a remote isolation valve (rA/rB)
on the X->M pipe and a readable manual valve (vA/vB) on the M->D pipe.  The
registration carries two complete, mutually exclusive possible valve worlds;
the simulator privately picks one.  Because no single remote switch isolates M
in *both* worlds, the service must read one valve first and choose the switch
according to what it observes.

    S --10--> X ====p1====> D (demand 2)
              |->[rA]-> M ->[vA]-|
              |->[rB]-> M ->[vB]-|

Run:  python3 scripts/demo_maintenance.py
"""

import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from irrigation.maintenance import MaintenanceService
from irrigation.service import ServiceError

NETWORK = {
    "id": "park-demo",
    "nodes": ["S", "X", "M", "D"],
    "sources": [{"id": "S", "supply": 10}],
    "demands": [{"id": "D", "demand": 2}],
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
        {"id": "world-A",
         "positions": {"rA": "open", "rB": "closed",
                       "vA": "closed", "vB": "open"}},
        {"id": "world-B",
         "positions": {"rA": "closed", "rB": "open",
                       "vA": "open", "vB": "closed"}},
    ],
}


def heading(text):
    print("\n" + text)
    print("-" * len(text))


def drive_to_permit(svc, nid):
    plan = svc.get_plan(nid)
    print("  plan root node:", plan["current_node"])
    while plan["current_node"]["type"] != "done":
        node = plan["current_node"]
        if node["type"] == "read":
            out = svc.advance(nid, {"type": "read", "valve": node["valve"]})
            result = out["last_step"]["result"]
            print("  read %-3s -> observed %-6s; remaining worlds: %s"
                  % (node["valve"], result["observed"],
                     result["possible_configurations"]))
        else:
            out = svc.advance(nid, {"type": "switch",
                                    "valve": node["valve"],
                                    "position": node["position"]})
            print("  switch %-3s -> %s" % (node["valve"], node["position"]))
        plan = out["plan"] if "plan" in out else out
    return plan, svc.get_permit(nid)


def main():
    for actual in ("world-A", "world-B"):
        heading("真实世界 %s：登记后模拟器私下选定该阀位" % actual)
        svc = MaintenanceService()
        payload = dict(NETWORK, actual_configuration=actual)
        snap = svc.register_network(payload)
        print("  对外可见的可能阀位集合:", snap["possible_configurations"],
              "（真实状态不外露）")

        heading("1. 预算 1 次切换 / 0 次读位：无法办理，阀位保持原样")
        try:
            svc.create_plan("park-demo", "M", 1, 0)
        except ServiceError as exc:
            print("  拒绝:", exc.code, "-", exc.message)
        state = svc.networks["park-demo"]
        print("  已确定阀位:", state.overlay, "（应为空）")

        heading("2. 预算 1 次切换 / 1 次读位：生成带分支的完整方案")
        plan = svc.create_plan("park-demo", "M", 1, 1)
        print("  方案树:")
        print(json.dumps(plan["tree"], ensure_ascii=False, indent=4))

        heading("3. 按当前步骤逐步执行（重复调用同一步不会前进）")
        root = plan["current_node"]
        first = svc.advance("park-demo",
                            {"type": "read", "valve": root["valve"]},
                            idempotency_key="read-1")
        repeated = svc.advance("park-demo",
                               {"type": "read", "valve": root["valve"]},
                               idempotency_key="read-1")
        print("  首次执行后 step_count =", first["step_count"],
              "；重复调用后 =", repeated["step_count"])
        node = repeated["current_node"]
        svc.advance("park-demo",
                    {"type": "switch", "valve": node["valve"],
                     "position": node["position"]})
        permit = svc.get_permit("park-demo")
        print("  许可已签发:", permit["id"], "目标节点:", permit["target"],
              "剩余可能世界:", permit["possible_configurations"])

        heading("4. 持证期间禁止再切换；交还许可后恢复")
        try:
            svc.create_plan("park-demo", "M", 1, 1)
        except ServiceError as exc:
            print("  拒绝:", exc.code)
        svc.return_permit("park-demo")
        print("  许可已交还，站点回到空闲状态")

    heading("5. 需求受理：所有可能阀位都满足才接受，旧方案失效但观测保留")
    svc = MaintenanceService()
    svc.register_network(dict(NETWORK, actual_configuration="world-A"))
    svc.create_plan("park-demo", "M", 1, 1)
    plan = svc.get_plan("park-demo")
    svc.advance("park-demo",
                {"type": "read", "valve": plan["current_node"]["valve"]})
    try:
        svc.change_demands("park-demo", [{"id": "D", "demand": 999}])
    except ServiceError as exc:
        print("  拒绝过高需求:", exc.code)
    snap = svc.change_demands("park-demo", [{"id": "D", "demand": 1}])
    print("  新需求已接受；旧方案状态 =", snap["plan"],
          "；累计观测 =", len(snap["observations"]))
    new_plan = svc.create_plan("park-demo", "M", 1, 1)
    print("  已用保留的观测重新制订方案，状态 =", new_plan["status"])

    heading("6. 进程重启：从 JSON 状态文件在原步骤/持证状态继续")
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "maintenance-state.json")
        first = MaintenanceService(state_path=path)
        first.register_network(dict(NETWORK, actual_configuration="world-B"))
        first.create_plan("park-demo", "M", 1, 1)
        plan, permit = drive_to_permit(first, "park-demo")
        print("  重启前持有许可:", permit["id"])
        restarted = MaintenanceService(state_path=path)
        permit2 = restarted.get_permit("park-demo")
        print("  重启后仍持有许可:", permit2["id"],
              "；真实阀位与观测均已恢复")
        restarted.return_permit("park-demo")
        print("  交还许可完成")
    print("\n演示结束。")


if __name__ == "__main__":
    main()
