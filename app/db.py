"""SQLite 持久化：称重记录、配载表、出车单、展箱交展复检。

数据库路径由环境变量 ``DB_PATH`` 覆盖（Docker Compose 中指向挂载卷
``/app/data/stowage.db``）；默认放在仓库根目录 ``data/stowage.db``。
每个操作使用独立连接（FastAPI 同步路由在线程池中执行），写事务用
``with conn:`` 提交，配合进程内写锁避免并发写冲突。
"""

from __future__ import annotations

import os
import sqlite3
import threading
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = BASE_DIR / "data" / "stowage.db"

_write_lock = threading.RLock()


def db_path() -> Path:
    return Path(os.environ.get("DB_PATH", str(DEFAULT_DB_PATH)))


def connect() -> sqlite3.Connection:
    path = db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS weighings (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    box_code    TEXT NOT NULL,
    weight_kg   REAL NOT NULL,
    source      TEXT NOT NULL DEFAULT 'manual',  -- plan_input | reweigh | manual
    plan_no     TEXT,
    note        TEXT,
    created_at  TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);
CREATE INDEX IF NOT EXISTS idx_weighings_box ON weighings(box_code, id);

CREATE TABLE IF NOT EXISTS stowage_plans (
    plan_no          TEXT PRIMARY KEY,          -- 配载表号 PL-YYYYMMDD-HHMMSS-xxxx
    created_at       TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    objective        TEXT NOT NULL,
    feasible         INTEGER NOT NULL,          -- 求解是否有可行方案
    status           TEXT NOT NULL DEFAULT 'valid', -- valid | invalid（复秤改重失效）
    invalid_reason   TEXT,
    request_json     TEXT NOT NULL,             -- 录入的完整请求
    result_json      TEXT NOT NULL,             -- 求解回包（箱位/挪箱/各段轴荷）
    box_codes_json   TEXT NOT NULL,              -- 本表涉及箱号
    weights_json     TEXT NOT NULL,             -- 建表时各箱重量快照
    moved_count      INTEGER NOT NULL DEFAULT 0,
    worst_margin_kg  REAL,
    message          TEXT
);
CREATE INDEX IF NOT EXISTS idx_plans_status ON stowage_plans(status, created_at);

CREATE TABLE IF NOT EXISTS dispatch_orders (
    order_no            TEXT PRIMARY KEY,       -- 出车单号 DC-YYYYMMDD-HHMMSS-xxxx
    plan_no             TEXT NOT NULL REFERENCES stowage_plans(plan_no),
    created_at          TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    status              TEXT NOT NULL DEFAULT 'issued', -- issued | invalid
    invalid_reason      TEXT,
    actual_loading_json TEXT NOT NULL,          -- 上报的实装箱位
    reporter            TEXT,
    snapshot_json       TEXT,                   -- 开单时关键轴荷/余量快照
    UNIQUE(plan_no)
);
CREATE INDEX IF NOT EXISTS idx_orders_plan ON dispatch_orders(plan_no);
CREATE INDEX IF NOT EXISTS idx_orders_status ON dispatch_orders(status);

-- 展箱交展复检：每趟（出车单）冲击限值
CREATE TABLE IF NOT EXISTS trip_impact_limits (
    order_no       TEXT PRIMARY KEY REFERENCES dispatch_orders(order_no),
    impact_limit_g REAL NOT NULL,           -- 冲击限值（g），超过即超限
    note           TEXT,
    updated_by     TEXT,
    created_at     TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    updated_at     TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

-- 各站登记/更正的实际卸箱秒号（一单一箱一行，更正即更新）
CREATE TABLE IF NOT EXISTS unload_events (
    order_no       TEXT NOT NULL REFERENCES dispatch_orders(order_no),
    box_code       TEXT NOT NULL,
    unload_stop    INTEGER NOT NULL,        -- 配载表上的卸货站次（认箱快照）
    unload_second  INTEGER NOT NULL,        -- 发车起第几秒卸下（>=1）
    reporter       TEXT,
    created_at     TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    updated_at     TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    PRIMARY KEY (order_no, box_code)
);

-- 记录仪冲击日志：趟级，每秒一个峰值；同秒同值幂等去重，异值整批退回
CREATE TABLE IF NOT EXISTS impact_samples (
    order_no   TEXT NOT NULL REFERENCES dispatch_orders(order_no),
    second_no  INTEGER NOT NULL,            -- 发车起第几秒（>=1）
    peak_g     REAL NOT NULL,               -- 该秒冲击峰值（g）
    source     TEXT,                        -- 记录仪/批次来源
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    PRIMARY KEY (order_no, second_no)
);
CREATE INDEX IF NOT EXISTS idx_impact_samples_order ON impact_samples(order_no, second_no);

-- 场馆复检确认：按箱按秒覆盖；新出现的超限秒不在旧确认范围内
CREATE TABLE IF NOT EXISTS recheck_confirmations (
    order_no     TEXT NOT NULL,
    box_code     TEXT NOT NULL,
    second_no    INTEGER NOT NULL,          -- 已复检通过的超限秒
    confirmed_by TEXT,
    note         TEXT,
    created_at   TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    PRIMARY KEY (order_no, box_code, second_no)
);
"""


def init_db() -> None:
    """建表（幂等）。"""
    with _write_lock:
        conn = connect()
        try:
            conn.executescript(SCHEMA_SQL)
            conn.commit()
        finally:
            conn.close()
