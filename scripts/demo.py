"""Step-by-step demo of the brief's worked example.

    三块地上限均为 4；甲+乙 = 4；乙+丙 = 4。
    甲乙组可按 4 出账，甲丙组暂不可出账。
    新读表把甲乙更正为 3，前次 4 的付款仍可能在途：
      · 若回传成功 -> 送 -1
      · 若回传未执行 -> 送 3

Run:  python3 scripts/demo.py
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from irrigation.payment_sim import (LOST, NOT_EXECUTED, PaymentSimulator,
                                    RECEIVED)
from irrigation.service import ServiceError, SettlementService

PLOTS = [{"id": "甲", "cap": 4}, {"id": "乙", "cap": 4}, {"id": "丙", "cap": 4}]
RECORDS = [{"plots": ["甲", "乙"], "reading": 4},
           {"plots": ["乙", "丙"], "reading": 4}]


def heading(text):
    print("\n" + text)
    print("-" * len(text))


def show_group(group):
    print("  group %s: state=%s net_confirmed=%s payments=%s"
          % ("+".join(group["group"]), group["state"], group["net_confirmed"],
             [(p["amount"], p["status"]) for p in group["payments"]]))
    if group.get("paused"):
        print("  paused: %s" % group["paused"]["message"])


def make_service():
    sim = PaymentSimulator()
    svc = SettlementService(sim)
    svc.create_window("W1", PLOTS, RECORDS)
    return sim, svc


def main():
    print("窗口 W1: 甲<=4, 乙<=4, 丙<=4;  记录: 甲+乙=4, 乙+丙=4")

    heading("1. 每块地的可能范围")
    tmp = SettlementService(PaymentSimulator())
    tmp.create_window("W1", PLOTS, RECORDS)
    for p in tmp.plot_bounds("W1")["plots"]:
        print("  %s: min=%s max=%s (cap=%s)" % (p["id"], p["min"], p["max"], p["cap"]))

    heading("2. 出账：甲乙可出 4，甲丙不可")
    sim, svc = make_service()
    bill = svc.request_bill("W1", ["甲", "乙"])
    print("  甲乙账单: %s（%s）" % (bill["bill"]["amount"], bill["bill"]["status"]))
    try:
        svc.request_bill("W1", ["甲", "丙"])
    except ServiceError as exc:
        print("  甲丙被拒绝: %s  min=%s max=%s" % (
            exc.code, exc.details["min"], exc.details["max"]))
    print("  付款端收到: %s" % [(p["amount"], p["status"])
                              for p in sim.all_requests()])

    heading("3a. 更正为 3，且前次 4 的付款回传成功 -> 送 -1")
    sim, svc = make_service()
    sim.schedule_outcome(LOST)        # 第一次确认丢失，结果未知
    svc.request_bill("W1", ["甲", "乙"])
    svc.apply_correction("W1", add=[{"plots": ["甲", "乙"], "reading": 3}])
    print("  更正后、结果未知时，付款端请求数: %d（不会重发）"
          % len(sim.all_requests()))
    sim.resolve("pay-0001", RECEIVED)     # 迟到但明确的“成功”
    svc.poll("W1")
    show_group(svc.group_state("W1", ["甲", "乙"]))
    print("  付款端最终流水: %s" % [(p["amount"], p["status"])
                                  for p in sim.all_requests()])

    heading("3b. 更正为 3，且前次 4 的付款被认定未执行 -> 送 3")
    sim, svc = make_service()
    sim.schedule_outcome(LOST)
    svc.request_bill("W1", ["甲", "乙"])
    svc.apply_correction("W1", add=[{"plots": ["甲", "乙"], "reading": 3}])
    sim.resolve("pay-0001", NOT_EXECUTED)
    svc.poll("W1")
    show_group(svc.group_state("W1", ["甲", "乙"]))
    print("  付款端最终流水: %s" % [(p["amount"], p["status"])
                                  for p in sim.all_requests()])

    heading("4. 新增记录让合计多解 -> 差额暂停")
    sim, svc = make_service()
    svc.request_bill("W1", ["甲", "乙"])
    # 删掉甲+乙这条记录后窗口仍可行（乙+丙=4），但甲乙合计变成 0..8 多解
    svc.apply_correction("W1", delete=[["甲", "乙"]])
    show_group(svc.group_state("W1", ["甲", "乙"]))
    # 再补一条记录把甲乙合计钉在 3
    svc.apply_correction("W1", add=[{"plots": ["甲", "乙"], "reading": 3}])
    show_group(svc.group_state("W1", ["甲", "乙"]))


if __name__ == "__main__":
    main()
