"""官方演示场景：巡展车六箱八站位、三站卸货。

故事线（与题目描述对应）
----------------------
* 空车：前轴 1200kg / 后轴 1800kg，轴距 4.0m；
* 轴荷允许范围：前轴 1600~2700kg、后轴 1300~3300kg；
* 8 个箱位（距前轴 0.2~3.7m），车上 6 箱，1、4 号位暂空；
* 现位把第 1 站要卸的 B01/B02 放在靠前的 2、3 号位——第一站卸下后，
  驶往第 2 站的行车段前轴荷只有 1548kg，低于前轴下限 1600kg（欠载 52kg）；
  第 2 站再卸 B03/B04 后，第 3 段前轴仅 1306.5kg；
* 少挪箱目标：只需把全程在车的重箱 B05（第 3 站卸）从 7 号后位移到空的
  1 号前位，三段即全部合格（最紧余量 21.5kg）；
* 最大余量目标：多挪 2 箱（共 3 箱），全程最小余量可提高到约 246.5kg。

复秤演示：B05 由 420kg 复秤为 460kg，旧配载表与出车单立即失效。
"""

from __future__ import annotations

import copy

DEMO_REQUEST: dict = {
    "objective": "min_moves",
    "vehicle": {
        "empty_front_axle_kg": 1200.0,
        "empty_rear_axle_kg": 1800.0,
        "wheelbase_m": 4.0,
        "front_axle_min_kg": 1600.0,
        "front_axle_max_kg": 2700.0,
        "rear_axle_min_kg": 1300.0,
        "rear_axle_max_kg": 3300.0,
    },
    "slots": [
        {"slot_no": 1, "distance_from_front_m": 0.2},
        {"slot_no": 2, "distance_from_front_m": 0.7},
        {"slot_no": 3, "distance_from_front_m": 1.2},
        {"slot_no": 4, "distance_from_front_m": 1.7},
        {"slot_no": 5, "distance_from_front_m": 2.2},
        {"slot_no": 6, "distance_from_front_m": 2.7},
        {"slot_no": 7, "distance_from_front_m": 3.2},
        {"slot_no": 8, "distance_from_front_m": 3.7},
    ],
    "boxes": [
        {"box_code": "B01", "weight_kg": 450.0, "current_slot_no": 2, "unload_stop": 1},
        {"box_code": "B02", "weight_kg": 400.0, "current_slot_no": 3, "unload_stop": 1},
        {"box_code": "B03", "weight_kg": 320.0, "current_slot_no": 5, "unload_stop": 2},
        {"box_code": "B04", "weight_kg": 300.0, "current_slot_no": 6, "unload_stop": 2},
        {"box_code": "B05", "weight_kg": 420.0, "current_slot_no": 7, "unload_stop": 3},
        {"box_code": "B06", "weight_kg": 300.0, "current_slot_no": 8, "unload_stop": 3},
    ],
}

# 复秤改重演示：关键箱 B05 420 -> 460 kg
REWEIGH_DEMO: dict = {
    "box_code": "B05",
    "weight_kg": 460.0,
    "note": "复秤：B05 实重 460kg（原录入 420kg）",
}
REWEIGH_BOX_CODE = "B05"
REWEIGH_NEW_WEIGHT = 460.0


def revised_demo_request(new_weight_b05: float = REWEIGH_NEW_WEIGHT, objective: str = "min_moves") -> dict:
    """复秤改重后重新配载的请求（深拷贝，避免污染常量）。"""
    payload = copy.deepcopy(DEMO_REQUEST)
    payload["objective"] = objective
    for box in payload["boxes"]:
        if box["box_code"] == REWEIGH_BOX_CODE:
            box["weight_kg"] = new_weight_b05
    return payload


# ---------------------------------------------------------------- 交展复检演示

def _demo_peak(second_no: int) -> float:
    """演示用基准峰值：1.0~1.5g 的规律波动（g）。"""
    return round(1.0 + (second_no % 6) * 0.1, 2)


def _demo_records(first: int, last: int, spikes: dict[int, float]) -> list[dict]:
    return [
        {"second_no": s, "peak_g": spikes.get(s, _demo_peak(s))}
        for s in range(first, last + 1)
    ]


# 小窗口演示（/docs 手工点）：B01 第 1 站卸，卸箱秒号 13，考核窗口第 1~12 秒；
# 限值 2.5g；第 3、10 秒超限；两批乱序补传，先补 1~6 再补 7~12。
HANDOVER_DEMO: dict = {
    "box_code": "B01",
    "impact_limit": {"impact_limit_g": 2.5, "note": "展箱运输冲击限值 2.5g", "updated_by": "调度员"},
    "unload": {"unload_second": 13, "reporter": "第1站场馆"},
    "batch1": {"source": "记录仪-批次1(秒1~6)", "records": _demo_records(1, 6, {3: 3.4})},
    "batch2": {"source": "记录仪-批次2(秒7~12)", "records": _demo_records(7, 12, {10: 3.1})},
    "conflict_batch": {
        "source": "记录仪-异常批次",
        "records": [{"second_no": 3, "peak_g": 9.9}],
    },
    "confirm_seconds": [3, 10],
    "correction": {
        "unload": {"unload_second": 15, "reporter": "第1站场馆(更正)"},
        "batch3": {"source": "记录仪-批次3(秒13~14)", "records": _demo_records(13, 14, {14: 3.3})},
        "confirm_seconds": [14],
    },
    "description": (
        "交展复检演示：限值 2.5g，B01 卸于第 13 秒（窗口 1~12）。"
        "批次1(1~6) 后查箱：缺测 7~12 + 第 3 秒超限待检 → 暂缓；"
        "批次2(7~12) 后：第 3、10 秒待检 → 暂缓；确认 [3,10] → 可交展；"
        "更正卸箱为第 15 秒并补传 13~14（第 14 秒超限）→ 新超限秒不在原确认范围，"
        "再次暂缓；确认 [14] → 可交展。"
    ),
}
