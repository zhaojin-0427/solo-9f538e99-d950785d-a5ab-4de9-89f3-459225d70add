"""展箱交展复检：冲击限值、卸箱秒号、记录仪日志补传、超限复检确认。

业务规则
--------
* **认箱**：凭出车单上的实装箱号（``dispatch_orders.actual_loading_json``）
  与配载表上的卸货站次（``stowage_plans.request_json.boxes[].unload_stop``）
  确定“某趟的某箱”；箱不在出车单实装明细中即 404。
* **每趟限值**：一张出车单对应一趟运输，冲击限值挂在出车单上，可设定/更新。
* **记录仪日志**：趟级秒级峰值，从发车第 1 秒起每秒一条；数小时日志可乱序
  分批补传——同秒同值幂等去重只记一条，同秒异值（批内或与库内已有值冲突）
  整批退回，一条不写。
* **考核窗口**：每箱为“第 1 秒 ~ 卸箱前一秒”；窗口内缺测的秒压成缺测秒段，
  峰值超过限值的秒为超限秒。
* **暂缓交展**：未设限值 / 未报卸箱 / 有缺测秒段 / 还有超限秒待复检，任一
  成立即暂缓；全部消除才可交展。
* **复检确认按秒覆盖**：场馆复检通过后按箱报上查过的超限秒号，逐秒落确认；
  之后补传日志或更正卸箱时刻带出的新超限秒不在旧确认范围内，该箱重新转为
  暂缓，直到新秒也被复检确认（旧确认对其覆盖的秒继续有效）。
* 日志补传与查箱互不影响：补传是短事务写入（WAL），查箱随时可读当前进度。
"""

from __future__ import annotations

import json
from typing import Any

from . import storage
from .db import _write_lock, connect
from .storage import ApiError

VALUE_TOL = 1e-9  # 峰值浮点比较容差（g）：差值在容差内视为“同值”

# 暂缓交展原因码 → 中文说明
DEFER_REASON_TEXT = {
    "limit_not_set": "本趟尚未设定冲击限值",
    "unload_not_reported": "该箱尚未登记卸箱秒号",
    "missing_segments": "考核窗口内存在缺测秒段",
    "pending_recheck": "存在待复检的超限秒",
}


# ---------------------------------------------------------------- 认箱

def _box_context(order_no: str, box_code: str) -> dict[str, Any]:
    """凭出车单实装箱号 + 配载表卸货站次认箱；认不出则 404/409。"""
    order = storage.get_order(order_no)  # 单不存在 → 404
    loading = order.get("actual_loading_json") or []
    loaded = {p["box_code"]: p for p in loading}
    if box_code not in loaded:
        raise ApiError(
            404,
            f"箱 {box_code} 不在出车单 {order_no} 的实装明细中，无法认箱",
            {"order_no": order_no, "box_code": box_code, "loaded_box_codes": sorted(loaded)},
        )
    plan = storage.get_plan(order["plan_no"])
    request = plan["request_json"]
    if not isinstance(request, dict):
        request = json.loads(request)
    plan_boxes = {b["box_code"]: b for b in request.get("boxes", [])}
    if box_code not in plan_boxes:
        raise ApiError(
            409,
            f"数据不一致：箱 {box_code} 在出车单实装明细中，但配载表 {order['plan_no']} 的录入箱中找不到",
            {"order_no": order_no, "plan_no": order["plan_no"], "box_code": box_code},
        )
    return {
        "order": order,
        "plan_no": order["plan_no"],
        "box_code": box_code,
        "slot_no": loaded[box_code].get("slot_no"),
        "unload_stop": int(plan_boxes[box_code]["unload_stop"]),
    }


# ---------------------------------------------------------------- 状态计算

def _missing_segments(last_second: int, measured: set[int]) -> list[dict[str, int]]:
    """把 [1, last_second] 中未测到的秒压缩成连续秒段。"""
    segments: list[dict[str, int]] = []
    start: int | None = None
    for s in range(1, last_second + 1):
        if s not in measured:
            if start is None:
                start = s
        elif start is not None:
            segments.append({"start": start, "end": s - 1, "length": s - start})
            start = None
    if start is not None:
        segments.append({"start": start, "end": last_second, "length": last_second - start + 1})
    return segments


def _handover_status(conn, order_no: str, box_code: str, unload_stop: int) -> dict[str, Any]:
    """汇总某趟某箱的缺测秒段、超限秒与交展状态（全部实时计算，不落派生状态）。"""
    limit_row = conn.execute(
        "SELECT impact_limit_g, note, updated_by, updated_at FROM trip_impact_limits WHERE order_no=?",
        (order_no,),
    ).fetchone()
    limit = float(limit_row["impact_limit_g"]) if limit_row else None

    unload = conn.execute(
        "SELECT unload_second, reporter, updated_at FROM unload_events "
        "WHERE order_no=? AND box_code=?",
        (order_no, box_code),
    ).fetchone()
    unload_second = int(unload["unload_second"]) if unload else None

    window = None
    samples: dict[int, float] = {}
    missing_segments: list[dict[str, int]] = []
    missing_seconds = 0
    if unload_second is not None:
        last = unload_second - 1
        window = {"first_second": 1, "last_second": last, "expected_seconds": max(last, 0)}
        if last >= 1:
            rows = conn.execute(
                "SELECT second_no, peak_g FROM impact_samples "
                "WHERE order_no=? AND second_no BETWEEN 1 AND ?",
                (order_no, last),
            ).fetchall()
            samples = {int(r["second_no"]): float(r["peak_g"]) for r in rows}
        missing_segments = _missing_segments(last, set(samples)) if last >= 1 else []
        missing_seconds = sum(seg["length"] for seg in missing_segments)

    over_limit_seconds: list[int] = []
    if limit is not None:
        over_limit_seconds = sorted(s for s, v in samples.items() if v > limit + VALUE_TOL)

    confirmed = {
        int(r["second_no"])
        for r in conn.execute(
            "SELECT second_no FROM recheck_confirmations WHERE order_no=? AND box_code=?",
            (order_no, box_code),
        ).fetchall()
    }
    pending = [s for s in over_limit_seconds if s not in confirmed]
    confirmed_in_window = [s for s in over_limit_seconds if s in confirmed]

    defer_codes: list[str] = []
    if limit is None:
        defer_codes.append("limit_not_set")
    if unload_second is None:
        defer_codes.append("unload_not_reported")
    elif missing_segments:
        defer_codes.append("missing_segments")
    if pending:
        defer_codes.append("pending_recheck")

    ready = not defer_codes
    return {
        "order_no": order_no,
        "box_code": box_code,
        "unload_stop": unload_stop,
        "impact_limit_g": limit,
        "unload_reported": unload_second is not None,
        "unload_second": unload_second,
        "window": window,
        "measured_seconds": len(samples),
        "missing_seconds": missing_seconds,
        "missing_segments": missing_segments,
        "over_limit_seconds": [
            {
                "second_no": s,
                "peak_g": samples[s],
                "recheck_status": "confirmed" if s in confirmed else "pending",
            }
            for s in over_limit_seconds
        ],
        "pending_recheck_seconds": pending,
        "confirmed_seconds": confirmed_in_window,
        "handover_ready": ready,
        "defer_reasons": [{"code": c, "message": DEFER_REASON_TEXT[c]} for c in defer_codes],
        "message": (
            "可交展：窗口内测量齐全，超限秒均已复检确认。"
            if ready
            else "暂缓交展：" + "；".join(DEFER_REASON_TEXT[c] for c in defer_codes) + "。"
        ),
    }


def get_box_handover(order_no: str, box_code: str) -> dict[str, Any]:
    """查箱：缺测秒段 + 待复检超限秒 + 是否可交展。"""
    ctx = _box_context(order_no, box_code)
    conn = connect()
    try:
        status = _handover_status(conn, order_no, box_code, ctx["unload_stop"])
    finally:
        conn.close()
    status["slot_no"] = ctx["slot_no"]
    status["plan_no"] = ctx["plan_no"]
    return status


def get_order_handover_overview(order_no: str) -> dict[str, Any]:
    """整趟交展总览：出车单上每个实装箱的状态。"""
    order = storage.get_order(order_no)  # 404
    loading = order.get("actual_loading_json") or []
    boxes: list[dict[str, Any]] = []
    conn = connect()
    try:
        limit_row = conn.execute(
            "SELECT impact_limit_g FROM trip_impact_limits WHERE order_no=?", (order_no,)
        ).fetchone()
        limit = float(limit_row["impact_limit_g"]) if limit_row else None
        for pos in loading:
            ctx = _box_context(order_no, pos["box_code"])
            st = _handover_status(conn, order_no, pos["box_code"], ctx["unload_stop"])
            boxes.append(
                {
                    "box_code": st["box_code"],
                    "slot_no": ctx["slot_no"],
                    "unload_stop": st["unload_stop"],
                    "unload_second": st["unload_second"],
                    "handover_ready": st["handover_ready"],
                    "defer_reasons": [d["code"] for d in st["defer_reasons"]],
                    "missing_seconds": st["missing_seconds"],
                    "pending_recheck_seconds": st["pending_recheck_seconds"],
                    "confirmed_seconds": st["confirmed_seconds"],
                }
            )
    finally:
        conn.close()
    ready_count = sum(1 for b in boxes if b["handover_ready"])
    return {
        "order_no": order_no,
        "plan_no": order["plan_no"],
        "impact_limit_g": limit,
        "box_count": len(boxes),
        "ready_count": ready_count,
        "all_ready": bool(boxes) and ready_count == len(boxes),
        "boxes": boxes,
        "message": f"本趟 {len(boxes)} 箱，{ready_count} 箱可交展，{len(boxes) - ready_count} 箱暂缓。",
    }


# ---------------------------------------------------------------- 限值设定

def set_impact_limit(
    order_no: str, impact_limit_g: float, note: str | None, updated_by: str | None
) -> dict[str, Any]:
    """设定/更新一趟的冲击限值（幂等 upsert）。"""
    storage.get_order(order_no)  # 单不存在 → 404
    with _write_lock:
        conn = connect()
        try:
            with conn:
                prev = conn.execute(
                    "SELECT impact_limit_g FROM trip_impact_limits WHERE order_no=?", (order_no,)
                ).fetchone()
                if prev is None:
                    conn.execute(
                        "INSERT INTO trip_impact_limits (order_no, impact_limit_g, note, updated_by) "
                        "VALUES (?, ?, ?, ?)",
                        (order_no, float(impact_limit_g), note, updated_by),
                    )
                    created = True
                else:
                    conn.execute(
                        "UPDATE trip_impact_limits SET impact_limit_g=?, note=?, updated_by=?, "
                        "updated_at=datetime('now','localtime') WHERE order_no=?",
                        (float(impact_limit_g), note, updated_by, order_no),
                    )
                    created = False
        finally:
            conn.close()
    return {
        "order_no": order_no,
        "impact_limit_g": float(impact_limit_g),
        "created": created,
        "previous_limit_g": (float(prev["impact_limit_g"]) if prev else None),
        "message": (
            f"本趟冲击限值已设定为 {float(impact_limit_g):g} g。"
            if created
            else f"本趟冲击限值已更新为 {float(impact_limit_g):g} g（原 {float(prev['impact_limit_g']):g} g）。"
        ),
    }


# ---------------------------------------------------------------- 卸箱登记/更正

def report_unload(
    order_no: str, box_code: str, unload_second: int, reporter: str | None
) -> dict[str, Any]:
    """登记或更正实际卸箱秒号；更正后新进入窗口的超限秒自动转为待复检。"""
    ctx = _box_context(order_no, box_code)  # 认箱：单上实装 + 表上站次
    with _write_lock:
        conn = connect()
        try:
            with conn:
                prev = conn.execute(
                    "SELECT unload_second FROM unload_events WHERE order_no=? AND box_code=?",
                    (order_no, box_code),
                ).fetchone()
                if prev is None:
                    conn.execute(
                        "INSERT INTO unload_events "
                        "(order_no, box_code, unload_stop, unload_second, reporter) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (order_no, box_code, ctx["unload_stop"], int(unload_second), reporter),
                    )
                    corrected = False
                    previous = None
                else:
                    previous = int(prev["unload_second"])
                    conn.execute(
                        "UPDATE unload_events SET unload_second=?, reporter=?, "
                        "updated_at=datetime('now','localtime') "
                        "WHERE order_no=? AND box_code=?",
                        (int(unload_second), reporter, order_no, box_code),
                    )
                    corrected = True
        finally:
            conn.close()
    if not corrected:
        message = (
            f"箱 {box_code}（第 {ctx['unload_stop']} 站卸）卸箱秒号已登记为第 {unload_second} 秒，"
            f"考核窗口为第 1 秒至第 {unload_second - 1} 秒。"
        )
    else:
        message = (
            f"箱 {box_code} 卸箱秒号已更正：第 {previous} 秒 → 第 {unload_second} 秒；"
            "考核窗口随之调整，新进入窗口的超限秒需重新复检。"
        )
    return {
        "order_no": order_no,
        "box_code": box_code,
        "unload_stop": ctx["unload_stop"],
        "unload_second": int(unload_second),
        "corrected": corrected,
        "previous_unload_second": previous,
        "message": message,
    }


# ---------------------------------------------------------------- 日志补传

def upload_impact_logs(
    order_no: str, records: list[dict[str, Any]], source: str | None
) -> dict[str, Any]:
    """乱序分批补传记录仪日志。

    同秒同值只记一条（幂等去重）；同秒异值——无论批内自相矛盾还是与库内
    已有值冲突——整批退回（409），一条不写。
    """
    storage.get_order(order_no)  # 单不存在 → 404

    # 批内整理：同秒同值去重；同秒异值 → 整批退回
    by_second: dict[int, float] = {}
    intra_conflicts: list[dict[str, Any]] = []
    for rec in records:
        s = int(rec["second_no"])
        v = float(rec["peak_g"])
        if s in by_second:
            if abs(by_second[s] - v) > VALUE_TOL and all(
                c["second_no"] != s for c in intra_conflicts
            ):
                intra_conflicts.append(
                    {"second_no": s, "values": sorted({by_second[s], v})}
                )
        else:
            by_second[s] = v
    if intra_conflicts:
        raise ApiError(
            409,
            "批次内部同秒异值，整批退回：请核对记录仪原始数据后重新上传",
            {"order_no": order_no, "intra_batch_conflicts": intra_conflicts},
        )

    with _write_lock:
        conn = connect()
        try:
            seconds = sorted(by_second)
            existing: dict[int, float] = {}
            # 分批 IN 查询，避免变量数超限
            for i in range(0, len(seconds), 500):
                chunk = seconds[i : i + 500]
                marks = ",".join("?" * len(chunk))
                for r in conn.execute(
                    f"SELECT second_no, peak_g FROM impact_samples "
                    f"WHERE order_no=? AND second_no IN ({marks})",
                    (order_no, *chunk),
                ).fetchall():
                    existing[int(r["second_no"])] = float(r["peak_g"])

            conflicts = [
                {
                    "second_no": s,
                    "stored_peak_g": existing[s],
                    "incoming_peak_g": by_second[s],
                }
                for s in seconds
                if s in existing and abs(existing[s] - by_second[s]) > VALUE_TOL
            ]
            if conflicts:
                raise ApiError(
                    409,
                    "同秒异值冲突，整批退回：库内已存在同一秒号的不同峰值，一条未写；"
                    "请核对记录仪数据后重新上传",
                    {"order_no": order_no, "conflicts": conflicts},
                )

            to_insert = [s for s in seconds if s not in existing]
            with conn:
                conn.executemany(
                    "INSERT INTO impact_samples (order_no, second_no, peak_g, source) "
                    "VALUES (?, ?, ?, ?)",
                    [(order_no, s, by_second[s], source) for s in to_insert],
                )
        finally:
            conn.close()

    inserted = len(to_insert)
    duplicates = len(seconds) - inserted
    return {
        "order_no": order_no,
        "received_records": len(records),
        "distinct_seconds": len(seconds),
        "inserted": inserted,
        "duplicates_same_value": duplicates,
        "batch_second_range": (
            {"min": seconds[0], "max": seconds[-1]} if seconds else None
        ),
        "message": (
            f"本批去重后 {len(seconds)} 个秒号：新写入 {inserted} 条，"
            f"同秒同值跳过 {duplicates} 条。"
        ),
    }


# ---------------------------------------------------------------- 复检确认

def confirm_recheck(
    order_no: str,
    box_code: str,
    seconds: list[int],
    confirmed_by: str | None,
    note: str | None,
) -> dict[str, Any]:
    """场馆复检通过后按箱报上查过的超限秒号，逐秒落确认。

    只接受该箱当前窗口内的超限秒（待检或已确认）；报上非超限秒整批退回。
    确认按秒覆盖：之后补传/更正带出的新超限秒仍需再次确认。
    """
    ctx = _box_context(order_no, box_code)
    conn = connect()
    try:
        status = _handover_status(conn, order_no, box_code, ctx["unload_stop"])
        over_set = {item["second_no"] for item in status["over_limit_seconds"]}
        invalid = sorted({int(s) for s in seconds} - over_set)
        if invalid:
            raise ApiError(
                409,
                "报上的秒号不全是该箱当前窗口内的超限秒，整批退回；"
                "请先查箱核对当前待复检超限秒",
                {
                    "order_no": order_no,
                    "box_code": box_code,
                    "invalid_seconds": invalid,
                    "current_over_limit_seconds": sorted(over_set),
                    "hint": (
                        "可能原因：该秒未超限/未测到/不在考核窗口内，"
                        "或本趟限值、卸箱秒号刚被调整"
                    ),
                },
            )
        with _write_lock:
            with conn:
                already = {
                    int(r["second_no"])
                    for r in conn.execute(
                        "SELECT second_no FROM recheck_confirmations "
                        "WHERE order_no=? AND box_code=?",
                        (order_no, box_code),
                    ).fetchall()
                }
                new_seconds = [s for s in sorted(set(seconds)) if s not in already]
                conn.executemany(
                    "INSERT INTO recheck_confirmations "
                    "(order_no, box_code, second_no, confirmed_by, note) VALUES (?, ?, ?, ?, ?)",
                    [(order_no, box_code, s, confirmed_by, note) for s in new_seconds],
                )
        updated = _handover_status(conn, order_no, box_code, ctx["unload_stop"])
    finally:
        conn.close()

    return {
        "order_no": order_no,
        "box_code": box_code,
        "confirmed_now": new_seconds,
        "already_confirmed": sorted(set(seconds) & already),
        "coverage_note": (
            "本次确认仅覆盖上述秒号；后续补传日志或更正卸箱时刻带出的新超限秒"
            "不在本确认范围内，需再次复检确认。"
        ),
        "handover": updated,
        "message": (
            f"箱 {box_code} 复检确认 {len(new_seconds)} 个超限秒"
            + ("，该箱现已可交展。" if updated["handover_ready"] else "，仍有事项未了，暂缓交展。")
        ),
    }
