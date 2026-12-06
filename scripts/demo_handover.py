#!/usr/bin/env python3
"""展箱交展复检 · 端到端演示：从暂缓到可交展。

对运行中的服务完整走一遍：

1. 建配载表 → 报实装 → 开出车单（一趟运输）；
2. 设定本趟冲击限值；登记 B01 在第 10801 秒（约 3 小时）卸下；
3. 记录仪 3 小时日志（第 1~10800 秒）分 3 批**乱序**补传，补传期间照常查箱；
4. 同秒同值重传幂等去重；同秒异值整批退回；
5. 缺测补齐后仍有超限秒待复检 → 暂缓；场馆按箱报上查过的超限秒号 → 可交展；
6. 更正卸箱秒号 + 补传新秒带出新超限 → 原确认只覆盖已复检的秒，箱重新暂缓，
   确认新秒后再度可交展。

用法：
    python scripts/demo_handover.py [BASE_URL]     # 默认 http://127.0.0.1:8000
"""

from __future__ import annotations

import os
import sys

import httpx

BASE_URL = os.environ.get("BASE_URL", sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000")
TIMEOUT = 60.0

GREEN = "\033[32m"
RED = "\033[31m"
YELLOW = "\033[33m"
CYAN = "\033[36m"
BOLD = "\033[1m"
RESET = "\033[0m"

passed = 0
failed = 0

LIMIT = 2.5
UNLOAD_SECOND = 10801  # 约 3 小时后卸箱 → 考核窗口第 1~10800 秒
SPIKES = {100: 3.4, 2500: 3.1, 5000: 2.9, 9000: 3.6}  # 超限秒


def step(title: str) -> None:
    print(f"\n{CYAN}{BOLD}━━━ {title} ━━━{RESET}")


def check(name: str, cond: bool, detail: str = "") -> None:
    global passed, failed
    if cond:
        passed += 1
        print(f"  {GREEN}✔ 通过{RESET}  {name}" + (f" — {detail}" if detail else ""))
    else:
        failed += 1
        print(f"  {RED}✘ 失败{RESET}  {name}" + (f" — {detail}" if detail else ""))


def make_records(first: int, last: int, spikes: dict[int, float] | None = None) -> list[dict]:
    spikes = spikes or {}
    out = []
    for s in range(first, last + 1):
        base = 1.0 + (s % 8) * 0.07  # 1.00~1.49g 的规律波动
        out.append({"second_no": s, "peak_g": spikes.get(s, round(base, 2))})
    return out


def main() -> int:
    client = httpx.Client(base_url=BASE_URL, timeout=TIMEOUT)
    print(f"{BOLD}展箱交展复检 · 端到端演示{RESET}  target={BASE_URL}")

    # 0. 健康检查
    step("0. 健康检查")
    r = client.get("/api/health")
    check("GET /api/health 200", r.status_code == 200, r.text[:120])

    # 1. 一趟运输：建表 → 报装 → 开单
    step("1. 准备一趟运输：建配载表 → 报实装 → 开出车单")
    scenario = client.get("/api/demo/scenario").json()
    payload = scenario["request"]
    r = client.post("/api/stowage-plans", json={**payload, "objective": "min_moves"})
    check("建配载表 201", r.status_code == 201, r.text[:200])
    plan = r.json()
    positions = [{"box_code": a["box_code"], "slot_no": a["assigned_slot_no"]} for a in plan["assignments"]]
    r = client.post(f"/api/stowage-plans/{plan['plan_no']}/loading-report",
                    json={"positions": positions, "reporter": "装车员-交展演示"})
    check("报装开单 200", r.status_code == 200, r.text[:200])
    order_no = r.json()["order"]["order_no"]
    print(f"  出车单号：{BOLD}{order_no}{RESET}（实装 6 箱，B01 第 1 站卸）")

    # 2. 认箱：单上实装箱号 + 表上卸货站次
    step("2. 认箱：箱不在出车单实装明细中 → 404")
    r = client.get(f"/api/dispatch-orders/{order_no}/boxes/ZZ9/handover")
    check("陌生箱号查箱 404", r.status_code == 404, r.text[:160])

    # 3. 未设限值 + 未报卸箱 → 暂缓
    step("3. 设限值前查箱：未设限值 + 未报卸箱 → 暂缓交展")
    r = client.get(f"/api/dispatch-orders/{order_no}/boxes/B01/handover")
    st = r.json()
    codes = {d["code"] for d in st["defer_reasons"]}
    check("暂缓且原因=未设限值+未报卸箱",
          st["handover_ready"] is False and codes == {"limit_not_set", "unload_not_reported"},
          st["message"])

    # 4. 设定本趟冲击限值
    step(f"4. PUT impact-limit 设定本趟冲击限值 {LIMIT}g")
    r = client.put(f"/api/dispatch-orders/{order_no}/impact-limit",
                   json={"impact_limit_g": LIMIT, "note": "展箱运输冲击限值", "updated_by": "调度员"})
    check("设限值 200 且 created=true", r.status_code == 200 and r.json()["created"] is True,
          r.json()["message"])
    r = client.put(f"/api/dispatch-orders/{order_no}/impact-limit",
                   json={"impact_limit_g": LIMIT})
    check("重复设定为更新（created=false）", r.status_code == 200 and r.json()["created"] is False)

    # 5. 登记卸箱秒号
    step(f"5. 登记 B01 卸箱秒号 = 第 {UNLOAD_SECOND} 秒（约 3 小时，窗口 1~{UNLOAD_SECOND - 1}）")
    r = client.put(f"/api/dispatch-orders/{order_no}/boxes/B01/unload",
                   json={"unload_second": UNLOAD_SECOND, "reporter": "第1站场馆"})
    body = r.json()
    check("登记 200 且 unload_stop=1（配载表站次）",
          r.status_code == 200 and body["unload_stop"] == 1 and body["corrected"] is False,
          body["message"])
    r = client.get(f"/api/dispatch-orders/{order_no}/boxes/B01/handover")
    st = r.json()
    check("查箱：全窗口缺测 → 暂缓",
          st["handover_ready"] is False
          and st["missing_segments"] == [{"start": 1, "end": UNLOAD_SECOND - 1, "length": UNLOAD_SECOND - 1}],
          f"缺测 {st['missing_seconds']} 秒")

    # 6. 乱序分批补传 3 小时日志，补传期间照常查箱
    step("6. 乱序分 3 批补传 3 小时日志（先尾后首），补传期间照常查箱")
    r = client.post(f"/api/dispatch-orders/{order_no}/impact-logs",
                    json={"source": "批次C(8001~10800)",
                          "records": make_records(8001, 10800, SPIKES)})
    check("批次C(8001~10800) 写入 2800 条", r.status_code == 200 and r.json()["inserted"] == 2800,
          r.json()["message"])
    r = client.get(f"/api/dispatch-orders/{order_no}/boxes/B01/handover")
    st = r.json()
    check("补传期间查箱：缺测 1~8000，第 9000 秒超限待检",
          st["missing_segments"] == [{"start": 1, "end": 8000, "length": 8000}]
          and st["pending_recheck_seconds"] == [9000],
          f"缺测 {st['missing_seconds']} 秒，待检 {st['pending_recheck_seconds']}")

    r = client.post(f"/api/dispatch-orders/{order_no}/impact-logs",
                    json={"source": "批次A(1~4000)", "records": make_records(1, 4000, SPIKES)})
    check("批次A(1~4000) 写入 4000 条", r.status_code == 200 and r.json()["inserted"] == 4000)
    r = client.get(f"/api/dispatch-orders/{order_no}/boxes/B01/handover")
    st = r.json()
    check("再查：缺测 4001~8000，待检 [100, 2500, 9000]",
          st["missing_segments"] == [{"start": 4001, "end": 8000, "length": 4000}]
          and st["pending_recheck_seconds"] == [100, 2500, 9000],
          f"待检 {st['pending_recheck_seconds']}")

    # 7. 同秒同值重传 → 幂等去重
    step("7. 同秒同值重传批次A → 幂等去重，一条不增")
    r = client.post(f"/api/dispatch-orders/{order_no}/impact-logs",
                    json={"source": "批次A重传", "records": make_records(1, 4000, SPIKES)})
    body = r.json()
    check("重传 inserted=0、duplicates=4000",
          r.status_code == 200 and body["inserted"] == 0 and body["duplicates_same_value"] == 4000,
          body["message"])

    # 8. 同秒异值 → 整批退回
    step("8. 同秒异值（第 100 秒报 9.9g）→ 整批退回，库内不变")
    r = client.post(f"/api/dispatch-orders/{order_no}/impact-logs",
                    json={"source": "异常批次",
                          "records": [{"second_no": 100, "peak_g": 9.9},
                                      {"second_no": 4001, "peak_g": 1.2}]})
    check("异值批次 409", r.status_code == 409, r.text[:200])
    detail = r.json()["detail"]
    check("退回详情含冲突秒与两值",
          detail.get("conflicts") == [{"second_no": 100, "stored_peak_g": SPIKES[100],
                                       "incoming_peak_g": 9.9}],
          str(detail.get("conflicts")))
    r = client.get(f"/api/dispatch-orders/{order_no}/boxes/B01/handover")
    check("整批退回后第 4001 秒仍未写入",
          r.json()["missing_segments"] == [{"start": 4001, "end": 8000, "length": 4000}])

    # 9. 补齐最后一段
    step("9. 批次B(4001~8000) 补齐窗口 → 缺测清零，剩 4 个超限秒待复检")
    r = client.post(f"/api/dispatch-orders/{order_no}/impact-logs",
                    json={"source": "批次B(4001~8000)", "records": make_records(4001, 8000, SPIKES)})
    check("批次B 写入 4000 条", r.status_code == 200 and r.json()["inserted"] == 4000)
    r = client.get(f"/api/dispatch-orders/{order_no}/boxes/B01/handover")
    st = r.json()
    check("缺测清零", st["missing_segments"] == [] and st["measured_seconds"] == UNLOAD_SECOND - 1)
    check("待检 = [100, 2500, 5000, 9000] → 暂缓",
          st["pending_recheck_seconds"] == [100, 2500, 5000, 9000] and st["handover_ready"] is False,
          st["message"])

    # 10. 误报非超限秒 → 整批退回
    step("10. 复检误报非超限秒（第 7 秒）→ 整批退回")
    r = client.post(f"/api/dispatch-orders/{order_no}/boxes/B01/recheck-confirmations",
                    json={"seconds": [100, 7], "confirmed_by": "场馆"})
    check("误报 409 且指出无效秒 [7]",
          r.status_code == 409 and r.json()["detail"]["invalid_seconds"] == [7],
          r.text[:200])

    # 11. 复检确认 → 可交展
    step("11. 场馆复检通过，按箱报上查过的超限秒号 → 可交展")
    r = client.post(f"/api/dispatch-orders/{order_no}/boxes/B01/recheck-confirmations",
                    json={"seconds": [100, 2500, 5000, 9000],
                          "confirmed_by": "场馆复检员", "note": "现场复检：运输冲击可接受"})
    body = r.json()
    check("确认 200 且 4 秒全部落确认",
          r.status_code == 200 and body["confirmed_now"] == [100, 2500, 5000, 9000],
          body["message"])
    check("确认后该箱可交展", body["handover"]["handover_ready"] is True,
          body["handover"]["message"])

    # 12. 更正卸箱时刻 + 补传 → 新超限秒不在原确认范围
    step("12. 更正卸箱秒号 10801→10821 并补传新秒（第 10810 秒超限）→ 重新暂缓")
    r = client.put(f"/api/dispatch-orders/{order_no}/boxes/B01/unload",
                   json={"unload_second": 10821, "reporter": "第1站场馆(更正)"})
    body = r.json()
    check("更正 200 且记录原秒号",
          r.status_code == 200 and body["corrected"] is True and body["previous_unload_second"] == 10801,
          body["message"])
    r = client.post(f"/api/dispatch-orders/{order_no}/impact-logs",
                    json={"source": "批次D(10801~10820)",
                          "records": make_records(10801, 10820, {10810: 3.8})})
    check("补传新秒 20 条", r.status_code == 200 and r.json()["inserted"] == 20)
    r = client.get(f"/api/dispatch-orders/{order_no}/boxes/B01/handover")
    st = r.json()
    check("新超限秒 10810 待检 → 暂缓；原确认仍覆盖 [100,2500,5000,9000]",
          st["pending_recheck_seconds"] == [10810]
          and st["confirmed_seconds"] == [100, 2500, 5000, 9000]
          and st["handover_ready"] is False,
          st["message"])

    # 13. 确认新秒 → 再度可交展
    step("13. 复检确认新超限秒 10810 → 再度可交展")
    r = client.post(f"/api/dispatch-orders/{order_no}/boxes/B01/recheck-confirmations",
                    json={"seconds": [10810], "confirmed_by": "场馆复检员"})
    check("确认后再次可交展",
          r.status_code == 200 and r.json()["handover"]["handover_ready"] is True,
          r.json()["message"])

    # 14. 整趟总览
    step("14. 整趟交展总览")
    r = client.get(f"/api/dispatch-orders/{order_no}/handover-boxes")
    ov = r.json()
    by_box = {b["box_code"]: b for b in ov["boxes"]}
    check("总览 200：B01 可交展，其余 5 箱未报卸箱暂缓",
          r.status_code == 200 and by_box["B01"]["handover_ready"] is True
          and ov["ready_count"] == 1 and ov["box_count"] == 6,
          ov["message"])

    print(f"\n{BOLD}演示完成：{GREEN}{passed} 项断言通过{RESET}，"
          f"{RED if failed else GREEN}{failed} 项失败{RESET}。")
    return 1 if failed else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except httpx.ConnectError as exc:
        print(f"{RED}无法连接 {BASE_URL}：{exc}\n请先启动服务（docker compose up --build 或 "
              f"python -m uvicorn app.main:app --port 8000）。{RESET}", file=sys.stderr)
        sys.exit(2)
