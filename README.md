# 巡展车单车多站配载 + 展箱交展复检（FastAPI + SQLite + Docker Compose）

巡展车在各站卸箱后，后续行车段的前/后轴荷可能跌出允许范围。本服务录入
**空车前后轴荷、轴距、轴荷允许范围、至多 8 个箱位距前轴的距离**，以及每箱的
**实称重量、现位、卸货站次**，枚举全部“箱→箱位”分配，按站次逐段核算轴荷，
给出可执行的配载箱位、需要挪动的箱和各段轴荷；并把**称重记录、配载表、出车单**
存入 SQLite，支撑“凭表号报实装 → 一致才开单 → 复秤改重级联失效 → 凭单号查准出”
的完整闭环。

在此基础上，场馆侧提供**展箱交展复检**闭环：凭**出车单上的实装箱号**和
**配载表上的卸货站次**认箱；每趟（一张出车单）设定**冲击限值**；各站登记并可
更正**实际卸箱秒号**；记录仪从发车第 1 秒起每秒一个冲击峰值，数小时日志可
**乱序分批补传**（同秒同值只记一条，同秒异值整批退回）；查箱时列出第 1 秒至
卸下前一秒的**缺测秒段**和**待复检超限秒**；未报卸箱、缺测或还有超限秒待检即
**暂缓交展**；场馆复检通过后按箱报上查过的超限秒号——确认**按秒覆盖**，补传或
更正卸箱时刻带出的新超限秒不在原确认范围内，需再次复检后才可交展。

- 交互文档：启动后打开 <http://127.0.0.1:8000/docs>（Swagger UI，可直接在页面上调试）
- 引导演示页：<http://127.0.0.1:8000/>（零依赖单页，一键跑完整个业务流 + 交展复检流）
- 命令行端到端演示：`python scripts/demo_flow.py`（配载 44 项断言）、
  `python scripts/demo_handover.py`（交展复检 28 项断言）
- 自动化测试：`pytest`（18 项，含求解器、配载 API 全流程与交展复检全流程）

---

## 1. 快速启动

### 方式 A：Docker Compose（题目要求）

```bash
docker compose up --build
# 后台运行：docker compose up -d --build
```

- API：<http://127.0.0.1:8000>
- `/docs`：<http://127.0.0.1:8000/docs>
- SQLite 数据库持久化在宿主机 `./data/stowage.db`（挂载到容器 `/app/data`）
- 健康检查：`curl http://127.0.0.1:8000/api/health`

停止：`docker compose down`（数据保留在 `./data`；加 `-v` 会删除匿名卷，本项目用的是绑定挂载，需手动删 `./data/*.db`）。

### 方式 B：本机 Python 运行

```bash
python3 -m pip install -r requirements.txt
python3 -m uvicorn app.main:app --host 0.0.0.0 --port 8000
```

> 开发/自测还需 `pip install -r requirements-dev.txt`（pytest、httpx）。

### 一键自检（pytest + 临时库起服务跑端到端）

```bash
bash scripts/selftest.sh
```

---

## 2. 演示场景与预期结果

`GET /api/demo/scenario` 返回内置场景（也可在 `/` 页面一键执行）：

- 空车：前轴 `1200 kg`、后轴 `1800 kg`，轴距 `4.0 m`；
- 允许范围：前轴 `1600~2700 kg`，后轴 `1300~3300 kg`；
- 8 个箱位距前轴 `0.2 / 0.7 / 1.2 / 1.7 / 2.2 / 2.7 / 3.2 / 3.7 m`（1、4 号空）；
- 6 个箱：

| 箱号 | 实重 kg | 现位 | 卸货站 |
|---|---:|---:|---:|
| B01 | 450 | 2 号 | 第 1 站 |
| B02 | 400 | 3 号 | 第 1 站 |
| B03 | 320 | 5 号 | 第 2 站 |
| B04 | 300 | 6 号 | 第 2 站 |
| B05 | 420 | 7 号 | 第 3 站 |
| B06 | 300 | 8 号 | 第 3 站 |

**题面故事的复现**：现位布局在第 1 站卸下 B01/B02 后，第 2 段
（第 1 站→第 2 站）前轴荷只有 **1548 kg < 1600 kg**，欠载 52 kg；
第 2 站再卸 B03/B04 后第 3 段前轴仅 1306.5 kg。

两种目标的求解结果（服务实测）：

| 目标 | 挪动箱数 | 方案 | 全程最小轴荷余量 |
|---|---:|---|---:|
| `min_moves`（优先少挪箱） | **1** | B05：7 号 → 1 号（最前空位） | 21.5 kg（第 3 段前轴 1621.5 kg） |
| `max_margin`（最大化最小余量） | 3 | B01 2→8、B05 7→1、B06 8→2 | **246.5 kg** |

复秤演示：`B05 420 → 460 kg` 后，旧表 `PL-...` 与旧单 `DC-...` 立即
`invalid`；按新重量重建表后，少挪箱方案仍为 1 箱（B05 7→1），最小余量升至
59.5 kg，并开出新出车单。

---

## 3. 在 /docs 走完整套流程（curl 等价命令）

> 也可以直接在 <http://127.0.0.1:8000/docs> 展开接口点 **Try it out**。
> 下面用 `$BASE` 表示服务地址，例如 `http://127.0.0.1:8000`。

### 3.1 试算（不落库）

```bash
curl -s $BASE/api/demo/scenario | python3 -m json.tool   # 取场景
curl -s -X POST $BASE/api/solve \
  -H 'Content-Type: application/json' \
  -d @scripts/demo_payload.min_moves.json | python3 -m json.tool
```

（`scripts/demo_flow.py` 内嵌同一载荷；`/api/demo/scenario` 可直接取到完整请求体。）

回包关键字段：

- `feasible` / `message`：是否有解与中文结论（无解时 `reason` + `diagnostics.violations` 给出每处越界）；
- `current_layout.legs`：**现位布局**自身在各段的轴荷与越界（讲清“第一站卸箱后前轴不够”）；
- `assignments[]`：每箱最终分配箱位、是否挪动；
- `slot_layout[]`：每个箱位放的箱号（一位一箱）；
- `moved_boxes[]`：要挪的箱（`from_slot_no → to_slot_no`）；
- `legs[]`：各行车段 `front_axle_kg / rear_axle_kg / 各向余量 / leg_min_margin_kg / within_limits`；
- `summary`：枚举分配数（8 位 6 箱为 P(8,6)=20160）与可行分配数。

### 3.2 求解并保存配载表（同时把录入重量写入称重表）

```bash
curl -s -X POST $BASE/api/stowage-plans -H 'Content-Type: application/json' \
  -d @- <<'JSON' | tee /tmp/plan.json
{ "objective": "min_moves",
  "vehicle": {"empty_front_axle_kg":1200,"empty_rear_axle_kg":1800,"wheelbase_m":4.0,
              "front_axle_min_kg":1600,"front_axle_max_kg":2700,
              "rear_axle_min_kg":1300,"rear_axle_max_kg":3300},
  "slots": [{"slot_no":1,"distance_from_front_m":0.2},{"slot_no":2,"distance_from_front_m":0.7},
            {"slot_no":3,"distance_from_front_m":1.2},{"slot_no":4,"distance_from_front_m":1.7},
            {"slot_no":5,"distance_from_front_m":2.2},{"slot_no":6,"distance_from_front_m":2.7},
            {"slot_no":7,"distance_from_front_m":3.2},{"slot_no":8,"distance_from_front_m":3.7}],
  "boxes": [
    {"box_code":"B01","weight_kg":450,"current_slot_no":2,"unload_stop":1},
    {"box_code":"B02","weight_kg":400,"current_slot_no":3,"unload_stop":1},
    {"box_code":"B03","weight_kg":320,"current_slot_no":5,"unload_stop":2},
    {"box_code":"B04","weight_kg":300,"current_slot_no":6,"unload_stop":2},
    {"box_code":"B05","weight_kg":420,"current_slot_no":7,"unload_stop":3},
    {"box_code":"B06","weight_kg":300,"current_slot_no":8,"unload_stop":3} ] }
JSON
PLAN_NO=$(python3 -c "import json;print(json.load(open('/tmp/plan.json'))['plan_no'])")
```

### 3.3 凭表号报实装箱位（不一致会退回）

```bash
# 正确报装：positions 必须与回包 assignments 的 assigned_slot_no 逐箱一致
curl -s -X POST $BASE/api/stowage-plans/$PLAN_NO/loading-report \
  -H 'Content-Type: application/json' \
  -d '{"reporter":"装车员","positions":[
    {"box_code":"B01","slot_no":2},{"box_code":"B02","slot_no":3},
    {"box_code":"B03","slot_no":5},{"box_code":"B04","slot_no":6},
    {"box_code":"B05","slot_no":1},{"box_code":"B06","slot_no":8}]}'
```

- 一致且表有效 → `200`，返回 `order.order_no`（`DC-...`）与 `departable:true`；
- 错位/缺箱/多箱/非法箱位 → `409`，`detail.message` 说明原因，`detail.mismatches`
  给出 `{box_code, expected_slot_no, actual_slot_no}`，**不开单**；
- 表已失效或原求解无解 → `409` 并说明；
- 同一表重复正确上报 → 幂等返回原单（`already_issued:true`）。

### 3.4 凭出车单号查是否仍准出车

```bash
ORDER_NO=...   # 上一步返回的 DC 单号
curl -s $BASE/api/dispatch-orders/$ORDER_NO
# "departable": true 表示单与表都有效；false 时 invalid_reason_detail 说明原因
```

### 3.5 复秤改重 → 旧表、旧单失效

```bash
curl -s -X POST $BASE/api/weighings \
  -H 'Content-Type: application/json' \
  -d '{"box_code":"B05","weight_kg":460,"note":"复秤：B05 实重 460kg"}'
# 返回 changed:true 与 invalidated_plan_nos / invalidated_order_nos
curl -s $BASE/api/dispatch-orders/$ORDER_NO   # departable 变为 false
curl -s -X POST $BASE/api/stowage-plans/$PLAN_NO/loading-report -H 'Content-Type: application/json' -d '{...}'
# 409：配载表已失效，不能开单
```

之后用新重量重新 `POST /api/stowage-plans` 建表、报装，即得到新的出车单。

其它查询：`GET /api/stowage-plans`、`GET /api/stowage-plans/{plan_no}`、
`GET /api/dispatch-orders`、`GET /api/weighings?box_code=B05`。

### 3.6 展箱交展复检：从暂缓到可交展（/docs 演示脚本）

> 以下命令可直接照抄到终端，或在 /docs 展开 **交展复检** 分组逐个 **Try it out**。
> 演示数据可由 `GET /api/demo/scenario` 的 `handover` 字段整体取到（小窗口：卸于第 13 秒，
> 考核窗口第 1~12 秒，限值 2.5g，第 3、10 秒超限）。
> 先按 3.2~3.3 建表报装开出车单，记下 `ORDER_NO`。

```bash
ORDER_NO=DC-...   # 3.3 开出的出车单号；BOX=B01（单上实装、表上第 1 站卸）

# ① 查箱：未设限值 + 未报卸箱 → 暂缓交展
curl -s $BASE/api/dispatch-orders/$ORDER_NO/boxes/B01/handover | python3 -m json.tool
#   "handover_ready": false, "defer_reasons": [limit_not_set, unload_not_reported]

# ② 每趟设定冲击限值（可重复调用即更新）
curl -s -X PUT $BASE/api/dispatch-orders/$ORDER_NO/impact-limit \
  -H 'Content-Type: application/json' \
  -d '{"impact_limit_g": 2.5, "note": "展箱运输冲击限值", "updated_by": "调度员"}'

# ③ 第 1 站登记实际卸箱秒号：第 13 秒卸下（考核窗口 = 第 1~12 秒）
curl -s -X PUT $BASE/api/dispatch-orders/$ORDER_NO/boxes/B01/unload \
  -H 'Content-Type: application/json' \
  -d '{"unload_second": 13, "reporter": "第1站场馆"}'
# 再查箱 → 暂缓：缺测秒段 1~12

# ④ 记录仪日志乱序分批补传：先传第 1~6 秒（第 3 秒 3.4g 超限）
curl -s -X POST $BASE/api/dispatch-orders/$ORDER_NO/impact-logs \
  -H 'Content-Type: application/json' \
  -d '{"source": "记录仪-批次1", "records": [
        {"second_no":1,"peak_g":1.1},{"second_no":2,"peak_g":1.2},{"second_no":3,"peak_g":3.4},
        {"second_no":4,"peak_g":1.4},{"second_no":5,"peak_g":1.5},{"second_no":6,"peak_g":1.0}]}'
# 补传期间照常查箱 → 暂缓：缺测 7~12 + 第 3 秒超限待复检

# ⑤ 再传第 7~12 秒（第 10 秒 3.1g 超限）→ 缺测清零，剩超限秒待复检
curl -s -X POST $BASE/api/dispatch-orders/$ORDER_NO/impact-logs \
  -H 'Content-Type: application/json' \
  -d '{"source": "记录仪-批次2", "records": [
        {"second_no":7,"peak_g":1.1},{"second_no":8,"peak_g":1.2},{"second_no":9,"peak_g":1.3},
        {"second_no":10,"peak_g":3.1},{"second_no":11,"peak_g":1.5},{"second_no":12,"peak_g":1.0}]}'

# ⑥ 同秒同值重传批次① → 幂等去重（inserted=0）；把第 3 秒改成 9.9 → 409 整批退回
curl -s -X POST $BASE/api/dispatch-orders/$ORDER_NO/impact-logs \
  -H 'Content-Type: application/json' -d '{"records":[{"second_no":3,"peak_g":9.9}]}'
#   409：detail.conflicts 给出 {second_no:3, stored_peak_g:3.4, incoming_peak_g:9.9}，一条不写

# ⑦ 场馆复检通过，按箱报上查过的超限秒号 → 可交展
curl -s -X POST $BASE/api/dispatch-orders/$ORDER_NO/boxes/B01/recheck-confirmations \
  -H 'Content-Type: application/json' \
  -d '{"seconds": [3, 10], "confirmed_by": "场馆复检员", "note": "现场复检通过"}'
#   "handover_ready": true —— 可交展

# ⑧ 更正卸箱时刻（13→15）并补传第 13~14 秒（第 14 秒 3.3g 超限）
curl -s -X PUT $BASE/api/dispatch-orders/$ORDER_NO/boxes/B01/unload \
  -H 'Content-Type: application/json' -d '{"unload_second": 15, "reporter": "第1站场馆(更正)"}'
curl -s -X POST $BASE/api/dispatch-orders/$ORDER_NO/impact-logs \
  -H 'Content-Type: application/json' \
  -d '{"records": [{"second_no":13,"peak_g":1.2},{"second_no":14,"peak_g":3.3}]}'
# 再查箱 → 重新暂缓：新超限秒 14 不在原确认范围（原确认仍覆盖 3、10）

# ⑨ 复检确认新超限秒 → 再度可交展
curl -s -X POST $BASE/api/dispatch-orders/$ORDER_NO/boxes/B01/recheck-confirmations \
  -H 'Content-Type: application/json' -d '{"seconds": [14], "confirmed_by": "场馆复检员"}'

# 整趟总览：单上每箱的交展状态
curl -s $BASE/api/dispatch-orders/$ORDER_NO/handover-boxes | python3 -m json.tool
```

规则要点：

- **认箱**：箱号必须出现在出车单 `actual_loading_json` 的实装明细中，卸货站次取自
  配载表录入；认不出 → `404`；
- **暂缓交展**四判据（`defer_reasons`）：`limit_not_set` 未设限值、
  `unload_not_reported` 未报卸箱、`missing_segments` 有缺测秒段、
  `pending_recheck` 有超限秒待复检；全部消除才 `handover_ready=true`；
- **补传**：同秒同值幂等去重；同秒异值（批内或与库内冲突）→ `409` 整批退回、一条不写；
- **复检确认**：只接受该箱当前窗口内的超限秒，误报非超限秒 → `409` 整批退回；
  确认按（单，箱，秒）落库，**只覆盖已复检的秒**——补传或更正卸箱时刻带出的新超限秒
  需再次确认；卸箱秒号改小后，出窗的秒及其确认不再参与判定。

---

## 4. 算法与物理模型

- 轴距 `L`，箱位 `j` 距前轴 `d_j ∈ [0,L]`，箱重 `w`。力矩平衡得附加轴荷：
  前轴 `w·(L-d_j)/L`，后轴 `w·d_j/L`。
- **行车段**由卸货站次自动生成：不同站次排序 `s₁<…<s_K`，第 k 段为“驶往第 s_k 站”
  的路段，段内仍载 `unload_stop ≥ s_k` 的箱（在该站卸下的箱到达前仍占轴荷）。
- **枚举**：m 个箱分配到 n 个不同箱位的全部排列 `P(n,m) ≤ 8! = 40320`
  （演示场景 P(8,6)=20160），纯 Python 秒级完成。
- 每段核算 `F、R` 及对上下限的双向余量；`min_margin = min(各段、两轴到限值的最小距离)`，
  为负即越界（带 1e-6 kg 容差）。
- 选优：
  - `min_moves`：排序键 `(挪箱数, -全程最小余量)`——先最少挪箱，同数取余量最大；
  - `max_margin`：排序键 `(-全程最小余量, 挪箱数)`——先最大余量，同值取少挪。
- 挪箱判定：分配箱位 ≠ 录入 `current_slot_no`（`null` 现位按挪箱计）；
  满位时一次交换对应 2 个挪箱。
- 无解时在全部枚举中取“最接近可行”（最小余量最大）的分配，输出每处越界的
  段号/轴/方向/偏差，以及中文处置建议。
- 输入校验（Pydantic 422）：箱位号 1~8 且唯一、距离不超轴距、箱号唯一、
  箱数 ≤ 箱位数、现位必须存在且不重复占用、轴荷 min<max、重量为正。

## 5. 数据库与状态机（SQLite）

```
weighings        称重流水：box_code, weight_kg, source(plan_input/reweigh/manual), plan_no, note, created_at
stowage_plans    配载表：plan_no(P L...), objective, feasible, status(valid/invalid),
                 invalid_reason, request_json, result_json, box_codes_json, weights_json,
                 moved_count, worst_margin_kg, message
dispatch_orders  出车单：order_no(DC...), plan_no(FK, UNIQUE), status(issued/invalid),
                 invalid_reason, actual_loading_json, reporter, snapshot_json
trip_impact_limits   每趟冲击限值：order_no(PK→出车单), impact_limit_g, note, updated_by, 时间戳
unload_events        卸箱登记：order_no+box_code(PK), unload_stop(表上站次快照),
                     unload_second(实际卸箱秒号), reporter, 时间戳（更正即更新本行）
impact_samples       记录仪日志：order_no+second_no(PK), peak_g, source, created_at
                     —— 同秒同值幂等去重；同秒异值整批退回，不落库
recheck_confirmations 复检确认：order_no+box_code+second_no(PK), confirmed_by, note, created_at
                     —— 按秒覆盖；新出现的超限秒不在旧确认范围
```

- 建配载表时，每个箱的录入重量同时写一条 `weighings(source=plan_input)`；
- `POST /api/weighings` 对同箱最近一次称重比较：**重量变化**才把所有含该箱的
  `valid` 配载表置 `invalid`，并把其 `issued` 出车单级联置 `invalid`（同一事务）；
  重量不变只追加流水、不失效；
- 出车单查询实时联表判断 `departable = 单状态 issued 且表状态 valid`；
- 交展复检不存派生状态：查箱时由 `trip_impact_limits / unload_events /
  impact_samples / recheck_confirmations` 实时算出缺测秒段、超限秒与暂缓原因，
  因此补传、更正卸箱、改限值都即时反映到查询结果；
- 数据库路径由 `DB_PATH` 环境变量控制；默认 `./data/stowage.db`，
  容器内为 `/app/data/stowage.db`（Compose 绑定挂载 `./data`，沿用原 SQLite 卷，
  新表随 `init_db()` 幂等创建，旧库文件直接升级无需迁移）。

## 6. 目录结构

```
/workspace
├── app/
│   ├── main.py            # FastAPI 路由、异常处理、生命周期、根演示页
│   ├── schemas.py         # Pydantic 请求模型与跨字段校验（含交展复检入参）
│   ├── solver.py          # 轴荷物理模型 + 全枚举 + 双目标选优 + 无解诊断
│   ├── db.py              # SQLite 连接与建表（配载 3 表 + 交展复检 4 表）
│   ├── storage.py         # 仓储/业务编排：落库、复秤级联、报装校验开单
│   ├── handover.py        # 交展复检：认箱、限值、卸箱登记、日志补传、复检确认
│   ├── demo_scenario.py   # 内置演示场景（配载 + 复秤 + 交展复检演示数据）
│   └── static/index.html  # 零依赖引导演示页（/，含交展复检演示区）
├── tests/                 # pytest：求解器 9 项 + 配载 API 4 项 + 交展复检 5 项
├── scripts/
│   ├── demo_flow.py       # 配载端到端演示（44 断言）
│   ├── demo_handover.py   # 交展复检端到端演示：暂缓 → 可交展（28 断言）
│   └── selftest.sh        # pytest + 临时库起服务 + 两个演示脚本一键自检
├── docs/self-test-report.md
├── Dockerfile
├── docker-compose.yml
├── requirements.txt / requirements-dev.txt
├── pytest.ini
└── README.md
```

## 7. 验证情况

详见 [`docs/self-test-report.md`](docs/self-test-report.md)。摘要：

- `python3 -m pytest tests/`：**18 passed**（求解器 9 + 配载 API 4 + 交展复检 5）；
- `bash scripts/selftest.sh`：pytest 通过 + 临时服务端到端 **44 + 28 项断言全部通过**；
- 对常驻 uvicorn 跑 `scripts/demo_flow.py`：覆盖 /docs、求解（两目标）、无解、
  建表落库、错报 409 差异、正确开单、查单、复秤级联失效、旧单不可出、旧表退回、
  重建重开、SQLite 三表核对；
- 对常驻 uvicorn 跑 `scripts/demo_handover.py`：覆盖认箱 404、未设限值/未报卸箱暂缓、
  设限值、登记卸箱、3 小时日志乱序 3 批补传（补传期间照常查箱）、同秒同值幂等去重、
  同秒异值 409 整批退回且库内不变、缺测清零后超限待检、误报非超限秒 409、
  复检确认后可交展、更正卸箱+补传带出新超限秒重新暂缓（原确认仍覆盖旧秒）、
  确认新秒再度可交展、整趟总览；
- 演示页内联 JS 通过 `node --check`；`docker-compose.yml` 通过 YAML 解析校验。

## 8. 已知限制 / 待补

- 本构建沙箱**没有 docker 二进制与守护进程**，因此未实际执行 `docker compose build/up`；
  Dockerfile 与 Compose 已按标准编写并通过 YAML 校验，应用已用与镜像同版本的
  Python 3.11 + 相同 uvicorn 启动命令实测。在有 Docker 的机器上执行
  `docker compose up --build` 即可复验。
- `/docs` 的 Swagger UI 默认从 CDN 加载静态资源；离线环境下可改用根路径的
  自包含演示页 `/`（无外部依赖），或后续把 swagger-ui 资源本地化。
- 行车段仅由箱的卸货站次推导；未建模“最后一站卸完后的空车回程段”
  （空车轴荷在回包 `vehicle` 与基线中展示，不作为约束段）。
- 暂未提供鉴权/多用户与装车员权限；出车单为“一表一单”（`plan_no` 唯一），
  重复上报幂等返回原单。
- 交展复检：记录仪日志按“趟”（出车单）存储，未建模多台记录仪/多车并发；
  卸箱更正只留当前值（返回里带原秒号），未留更正历史流水；复检确认不支持撤销；
  超限判定为 `peak_g > impact_limit_g`（含 1e-9 容差），未分级（警告/严重）。
- 未做前端构建工程（演示页为原生 HTML/JS），也未加 CI 配置。
