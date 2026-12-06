"""展箱交展复检 API 测试：限值/卸箱登记/日志补传/查箱/复检确认全链路。"""

from __future__ import annotations

LIMIT = 2.5


def _make_trip(client, demo_payload):
    """建表 + 正确报装开单，返回 (plan_no, order_no)。"""
    r = client.post("/api/stowage-plans", json={**demo_payload, "objective": "min_moves"})
    assert r.status_code == 201, r.text
    plan = r.json()
    positions = [
        {"box_code": a["box_code"], "slot_no": a["assigned_slot_no"]}
        for a in plan["assignments"]
    ]
    r = client.post(
        f"/api/stowage-plans/{plan['plan_no']}/loading-report",
        json={"positions": positions, "reporter": "测试"},
    )
    assert r.status_code == 200, r.text
    return plan["plan_no"], r.json()["order"]["order_no"]


def _recs(seconds, spikes=None):
    spikes = spikes or {}
    return [{"second_no": s, "peak_g": spikes.get(s, 1.2)} for s in seconds]


def _set_limit(client, order_no, limit=LIMIT):
    r = client.put(f"/api/dispatch-orders/{order_no}/impact-limit",
                   json={"impact_limit_g": limit, "updated_by": "测试"})
    assert r.status_code == 200, r.text
    return r.json()


def _unload(client, order_no, box, second):
    r = client.put(f"/api/dispatch-orders/{order_no}/boxes/{box}/unload",
                   json={"unload_second": second, "reporter": "站点"})
    assert r.status_code == 200, r.text
    return r.json()


def _upload(client, order_no, records, source="测试批"):
    return client.post(f"/api/dispatch-orders/{order_no}/impact-logs",
                       json={"records": records, "source": source})


def _query(client, order_no, box):
    r = client.get(f"/api/dispatch-orders/{order_no}/boxes/{box}/handover")
    assert r.status_code == 200, r.text
    return r.json()


def _defer_codes(status):
    return {d["code"] for d in status["defer_reasons"]}


def test_handover_full_flow_defer_to_ready(client, demo_payload):
    _, order_no = _make_trip(client, demo_payload)

    # 未设限值、未报卸箱 → 暂缓（两个原因）
    st = _query(client, order_no, "B01")
    assert st["handover_ready"] is False
    assert _defer_codes(st) == {"limit_not_set", "unload_not_reported"}
    assert st["unload_stop"] == 1 and st["window"] is None

    # 设定本趟限值（幂等 upsert：再次调用为更新）
    r = _set_limit(client, order_no)
    assert r["created"] is True and r["impact_limit_g"] == LIMIT
    r2 = _set_limit(client, order_no)
    assert r2["created"] is False and r2["previous_limit_g"] == LIMIT

    # 未报卸箱 → 仍暂缓
    st = _query(client, order_no, "B01")
    assert _defer_codes(st) == {"unload_not_reported"}

    # 登记卸箱秒号 6 → 考核窗口第 1~5 秒，全缺测
    r = _unload(client, order_no, "B01", 6)
    assert r["corrected"] is False and r["unload_stop"] == 1
    st = _query(client, order_no, "B01")
    assert st["window"] == {"first_second": 1, "last_second": 5, "expected_seconds": 5}
    assert st["missing_segments"] == [{"start": 1, "end": 5, "length": 5}]
    assert _defer_codes(st) == {"missing_segments"}

    # 补传第 1~3 秒（第 2 秒超限）→ 仍缺 4~5，且第 2 秒待复检
    r = _upload(client, order_no, _recs([1, 2, 3], {2: 3.4}))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["inserted"] == 3 and body["duplicates_same_value"] == 0
    st = _query(client, order_no, "B01")
    assert st["missing_segments"] == [{"start": 4, "end": 5, "length": 2}]
    assert st["pending_recheck_seconds"] == [2]
    assert _defer_codes(st) == {"missing_segments", "pending_recheck"}

    # 同秒同值重传 → 幂等去重，只记一条
    r = _upload(client, order_no, _recs([1, 2, 3], {2: 3.4}))
    assert r.status_code == 200
    assert r.json()["inserted"] == 0 and r.json()["duplicates_same_value"] == 3

    # 同秒异值 → 整批退回，库内不变
    r = _upload(client, order_no, [{"second_no": 3, "peak_g": 9.9},
                                   {"second_no": 4, "peak_g": 1.0}])
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert "整批退回" in detail["message"]
    assert detail["conflicts"] == [{"second_no": 3, "stored_peak_g": 1.2, "incoming_peak_g": 9.9}]
    st = _query(client, order_no, "B01")
    assert st["measured_seconds"] == 3  # 第 4 秒并未写入

    # 批内同秒异值 → 同样整批退回
    r = _upload(client, order_no, [{"second_no": 4, "peak_g": 1.0},
                                   {"second_no": 4, "peak_g": 2.0}])
    assert r.status_code == 409
    assert "intra_batch_conflicts" in r.json()["detail"]

    # 批内同秒同值 → 去重为一条
    r = _upload(client, order_no, [{"second_no": 4, "peak_g": 1.3},
                                   {"second_no": 4, "peak_g": 1.3},
                                   {"second_no": 5, "peak_g": 1.1}])
    assert r.status_code == 200
    assert r.json()["inserted"] == 2

    # 缺测补齐，仅剩第 2 秒待复检
    st = _query(client, order_no, "B01")
    assert st["missing_segments"] == [] and st["missing_seconds"] == 0
    assert st["pending_recheck_seconds"] == [2]
    assert _defer_codes(st) == {"pending_recheck"}

    # 报上非超限秒 → 整批退回
    r = client.post(f"/api/dispatch-orders/{order_no}/boxes/B01/recheck-confirmations",
                    json={"seconds": [2, 4], "confirmed_by": "场馆"})
    assert r.status_code == 409
    assert r.json()["detail"]["invalid_seconds"] == [4]

    # 复检确认第 2 秒 → 可交展
    r = client.post(f"/api/dispatch-orders/{order_no}/boxes/B01/recheck-confirmations",
                    json={"seconds": [2], "confirmed_by": "场馆复检员", "note": "现场复检通过"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["confirmed_now"] == [2]
    assert body["handover"]["handover_ready"] is True
    assert body["handover"]["confirmed_seconds"] == [2]

    # 重复确认幂等
    r = client.post(f"/api/dispatch-orders/{order_no}/boxes/B01/recheck-confirmations",
                    json={"seconds": [2]})
    assert r.status_code == 200
    assert r.json()["confirmed_now"] == [] and r.json()["already_confirmed"] == [2]

    # 整趟总览：B01 可交展，其余箱未报卸箱而暂缓
    r = client.get(f"/api/dispatch-orders/{order_no}/handover-boxes")
    assert r.status_code == 200
    ov = r.json()
    assert ov["impact_limit_g"] == LIMIT and ov["box_count"] == 6
    by_box = {b["box_code"]: b for b in ov["boxes"]}
    assert by_box["B01"]["handover_ready"] is True
    assert by_box["B02"]["defer_reasons"] == ["unload_not_reported"]
    assert ov["ready_count"] == 1


def test_unload_correction_and_backfill_bring_new_over_limit(client, demo_payload):
    """更正卸箱时刻/补传带来新超限秒：原确认只覆盖已复检的秒。"""
    _, order_no = _make_trip(client, demo_payload)
    _set_limit(client, order_no)
    _unload(client, order_no, "B03", 6)  # 第 2 站卸，窗口 1~5
    _upload(client, order_no, _recs([1, 2, 3, 4, 5], {2: 3.0}))
    client.post(f"/api/dispatch-orders/{order_no}/boxes/B03/recheck-confirmations",
                json={"seconds": [2]})
    st = _query(client, order_no, "B03")
    assert st["handover_ready"] is True

    # 更正卸箱秒号 6 → 8：窗口扩到 1~7，新段缺测 → 重新暂缓
    r = _unload(client, order_no, "B03", 8)
    assert r["corrected"] is True and r["previous_unload_second"] == 6
    st = _query(client, order_no, "B03")
    assert st["handover_ready"] is False
    assert st["missing_segments"] == [{"start": 6, "end": 7, "length": 2}]
    assert st["confirmed_seconds"] == [2]  # 原确认仍覆盖第 2 秒

    # 补传 6~7（第 7 秒超限）→ 新超限秒不在原确认范围 → 待复检
    r = _upload(client, order_no, _recs([6, 7], {7: 3.2}))
    assert r.status_code == 200 and r.json()["inserted"] == 2
    st = _query(client, order_no, "B03")
    assert st["pending_recheck_seconds"] == [7]
    assert st["confirmed_seconds"] == [2]
    assert _defer_codes(st) == {"pending_recheck"}

    # 只需确认新秒 → 可交展
    r = client.post(f"/api/dispatch-orders/{order_no}/boxes/B03/recheck-confirmations",
                    json={"seconds": [7], "confirmed_by": "场馆"})
    assert r.status_code == 200
    assert r.json()["handover"]["handover_ready"] is True

    # 更正回第 6 秒：窗口缩回 1~5，第 7 秒出窗 → 仍保持可交展
    _unload(client, order_no, "B03", 6)
    st = _query(client, order_no, "B03")
    assert st["handover_ready"] is True
    assert st["window"]["last_second"] == 5


def test_out_of_order_backfill_and_query_during_backfill(client, demo_payload):
    """乱序分批补传数小时日志，补传期间照常查箱。"""
    _, order_no = _make_trip(client, demo_payload)
    _set_limit(client, order_no)
    _unload(client, order_no, "B05", 11)  # 窗口 1~10

    # 乱序：先传 8~10，再传 1~4，最后传 5~7
    assert _upload(client, order_no, _recs([8, 9, 10])).json()["inserted"] == 3
    st = _query(client, order_no, "B05")  # 补传期间照常查箱
    assert st["missing_segments"] == [{"start": 1, "end": 7, "length": 7}]

    assert _upload(client, order_no, _recs([1, 2, 3, 4], {3: 4.0})).json()["inserted"] == 4
    st = _query(client, order_no, "B05")
    assert st["missing_segments"] == [{"start": 5, "end": 7, "length": 3}]
    assert st["pending_recheck_seconds"] == [3]

    # 跨批重叠（3 已存在，同值 4.0）→ 重叠条去重，只写新秒
    r = _upload(client, order_no, _recs([3, 5, 6, 7], {3: 4.0}))
    assert r.status_code == 200
    assert r.json()["inserted"] == 3 and r.json()["duplicates_same_value"] == 1
    st = _query(client, order_no, "B05")
    assert st["missing_segments"] == [] and st["measured_seconds"] == 10
    assert _defer_codes(st) == {"pending_recheck"}


def test_box_identity_and_not_found(client, demo_payload):
    _, order_no = _make_trip(client, demo_payload)

    # 箱不在出车单实装明细中 → 404 认箱失败
    r = client.get(f"/api/dispatch-orders/{order_no}/boxes/ZZ9/handover")
    assert r.status_code == 404
    assert "实装明细" in r.json()["detail"]["message"]
    r = client.put(f"/api/dispatch-orders/{order_no}/boxes/ZZ9/unload",
                   json={"unload_second": 5})
    assert r.status_code == 404
    r = client.post(f"/api/dispatch-orders/{order_no}/boxes/ZZ9/recheck-confirmations",
                    json={"seconds": [1]})
    assert r.status_code == 404

    # 出车单不存在 → 404
    for method, path, payload in [
        ("GET", "/api/dispatch-orders/DC-NOPE/boxes/B01/handover", None),
        ("PUT", "/api/dispatch-orders/DC-NOPE/impact-limit", {"impact_limit_g": 2.5}),
        ("POST", "/api/dispatch-orders/DC-NOPE/impact-logs",
         {"records": [{"second_no": 1, "peak_g": 1.0}]}),
        ("PUT", "/api/dispatch-orders/DC-NOPE/boxes/B01/unload", {"unload_second": 5}),
        ("GET", "/api/dispatch-orders/DC-NOPE/handover-boxes", None),
    ]:
        r = client.request(method, path, json=payload)
        assert r.status_code == 404, f"{method} {path} → {r.status_code}"


def test_handover_input_validation(client, demo_payload):
    _, order_no = _make_trip(client, demo_payload)
    # 秒号必须 >= 1
    assert _upload(client, order_no, [{"second_no": 0, "peak_g": 1.0}]).status_code == 422
    assert client.put(f"/api/dispatch-orders/{order_no}/boxes/B01/unload",
                      json={"unload_second": 0}).status_code == 422
    # 限值必须为正
    assert client.put(f"/api/dispatch-orders/{order_no}/impact-limit",
                      json={"impact_limit_g": 0}).status_code == 422
    # 空批次 / 空确认列表
    assert _upload(client, order_no, []).status_code == 422
    assert client.post(f"/api/dispatch-orders/{order_no}/boxes/B01/recheck-confirmations",
                       json={"seconds": []}).status_code == 422
    # 确认秒号重复
    assert client.post(f"/api/dispatch-orders/{order_no}/boxes/B01/recheck-confirmations",
                       json={"seconds": [2, 2]}).status_code == 422
