# -*- coding: utf-8 -*-
"""
数据库层 — SQLite 存储充值单 & 状态流转
"""
import sqlite3
import threading
from datetime import datetime, timedelta
from typing import Any
from contextlib import contextmanager

import config


# SQLite 不是线程安全的，用锁保护写操作
_lock = threading.Lock()


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _today_prefix() -> str:
    return datetime.now().strftime("RC-%Y%m%d-")


def init_db() -> None:
    """初始化数据库表结构（含增量迁移：新字段不存在时补上）"""
    with sqlite3.connect(config.DB_PATH) as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS recharge_order (
                order_id          TEXT PRIMARY KEY,
                customer_name     TEXT NOT NULL,
                platform          TEXT NOT NULL,
                account_id        TEXT NOT NULL,
                recharge_amount   REAL NOT NULL,
                balance_before    REAL,
                requester         TEXT,
                status            TEXT NOT NULL DEFAULT 'pending',
                evidence_path     TEXT,
                remark            TEXT,
                created_at        TEXT NOT NULL,
                confirmed_at      TEXT,
                executing_at      TEXT,
                completed_at      TEXT,
                cancelled_at      TEXT,
                fail_reason       TEXT
            );

            CREATE TABLE IF NOT EXISTS state_log (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                order_id   TEXT NOT NULL,
                from_state TEXT,
                to_state   TEXT NOT NULL,
                operator   TEXT,
                remark     TEXT,
                created_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_order_status ON recharge_order(status);
            CREATE INDEX IF NOT EXISTS idx_order_customer ON recharge_order(customer_name);
            CREATE INDEX IF NOT EXISTS idx_state_log_order ON state_log(order_id);
        """)

        # ========== 增量迁移：补充自然语言登记所需的新字段 ==========
        cols = {row[1] for row in conn.execute("PRAGMA table_info(recharge_order)").fetchall()}
        _ensure_column(conn, "recharge_order", "source_text", "TEXT")
        _ensure_column(conn, "recharge_order", "parse_method", "TEXT DEFAULT 'command'")
        _ensure_column(conn, "recharge_order", "chatid", "TEXT")
        _ensure_column(conn, "recharge_order", "chattype", "TEXT")


def _ensure_column(conn: sqlite3.Connection, table: str, col: str, dtype: str) -> None:
    """若字段不存在则 ALTER TABLE 补上，已存在则跳过"""
    cols = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if col not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {dtype}")


@contextmanager
def _cursor():
    """带锁的写操作游标"""
    with _lock:
        conn = sqlite3.connect(config.DB_PATH)
        conn.row_factory = sqlite3.Row
        try:
            yield conn.cursor()
            conn.commit()
        finally:
            conn.close()


# ========== 编号生成 ==========

def _next_sequence() -> int:
    """生成当天的下一个序号"""
    prefix = _today_prefix()
    with _lock:
        conn = sqlite3.connect(config.DB_PATH)
        try:
            row = conn.execute(
                "SELECT order_id FROM recharge_order WHERE order_id LIKE ? ORDER BY order_id DESC LIMIT 1",
                (prefix + "%",),
            ).fetchone()
            if row:
                last_seq = int(row[0].split("-")[-1])
                return last_seq + 1
            return 1
        finally:
            conn.close()


def generate_order_id() -> str:
    """生成唯一充值单编号"""
    return f"{_today_prefix()}{_next_sequence():03d}"


# ========== CRUD ==========

def create_order(
    customer_name: str,
    platform: str,
    account_id: str,
    recharge_amount: float,
    balance_before: float | None,
    requester: str,
    remark: str = "",
    initial_status: str = "pending",
    source_text: str = "",
    parse_method: str = "command",
    chatid: str = "",
    chattype: str = "",
) -> dict[str, Any]:
    """创建充值单，可指定初始状态与来源信息"""
    order_id = generate_order_id()
    now = _now()

    with _cursor() as cur:
        cur.execute(
            """
            INSERT INTO recharge_order
                (order_id, customer_name, platform, account_id, recharge_amount,
                 balance_before, requester, status, remark, created_at,
                 source_text, parse_method, chatid, chattype)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (order_id, customer_name, platform, account_id,
             recharge_amount, balance_before, requester, initial_status, remark, now,
             source_text, parse_method, chatid, chattype),
        )
        cur.execute(
            "INSERT INTO state_log (order_id, from_state, to_state, operator, created_at) VALUES (?, NULL, ?, ?, ?)",
            (order_id, initial_status, requester, now),
        )

    return get_order(order_id)


def get_order(order_id: str) -> dict[str, Any] | None:
    """按编号查询充值单"""
    with sqlite3.connect(config.DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM recharge_order WHERE order_id = ?", (order_id,)
        ).fetchone()
        return dict(row) if row else None


def find_orders_by_customer(customer_name: str, limit: int = 5) -> list[dict[str, Any]]:
    """按客户名称查最近 N 笔"""
    with sqlite3.connect(config.DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT * FROM recharge_order WHERE customer_name LIKE ? ORDER BY created_at DESC LIMIT ?",
            (f"%{customer_name}%", limit),
        ).fetchall()
        return [dict(r) for r in rows]


def find_my_orders(requester: str, days: int = 7) -> list[dict[str, Any]]:
    """查某发起人近 N 天的充值单"""
    since = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    with sqlite3.connect(config.DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT * FROM recharge_order WHERE requester = ? AND created_at >= ? ORDER BY created_at DESC",
            (requester, since),
        ).fetchall()
        return [dict(r) for r in rows]


def has_executing_order(account_id: str) -> bool:
    """检查某账户是否已有执行中状态的充值单（并发冲突检测）"""
    with sqlite3.connect(config.DB_PATH) as conn:
        row = conn.execute(
            "SELECT 1 FROM recharge_order WHERE account_id = ? AND status IN ('pending', 'confirmed', 'executing') LIMIT 1",
            (account_id,),
        ).fetchone()
        return row is not None


# ========== 状态流转 ==========

# 合法的状态流转表
VALID_TRANSITIONS: dict[str, set[str]] = {
    "pending":    {"confirmed", "cancelled"},
    "confirmed":  {"executing", "cancelled"},
    "executing":  {"completed", "failed", "cancelled"},
    "failed":     {"executing", "cancelled"},
    "completed":  set(),
    "cancelled":  set(),
}


def transition_status(
    order_id: str,
    new_status: str,
    operator: str,
    remark: str = "",
    **extra: Any,
) -> bool:
    """
    状态流转。返回 True 表示成功，False 表示非法流转或充值单不存在。
    """
    order = get_order(order_id)
    if not order:
        return False

    current = order["status"]
    if new_status not in VALID_TRANSITIONS.get(current, set()):
        return False

    now = _now()
    with _cursor() as cur:
        cur.execute(
            "UPDATE recharge_order SET status = ? WHERE order_id = ?",
            (new_status, order_id),
        )
        # 更新对应时间戳字段
        if new_status == "confirmed":
            cur.execute("UPDATE recharge_order SET confirmed_at = ? WHERE order_id = ?", (now, order_id))
        elif new_status == "executing":
            cur.execute("UPDATE recharge_order SET executing_at = ? WHERE order_id = ?", (now, order_id))
        elif new_status == "completed":
            cur.execute("UPDATE recharge_order SET completed_at = ? WHERE order_id = ?", (now, order_id))
        elif new_status == "cancelled":
            cur.execute("UPDATE recharge_order SET cancelled_at = ?, fail_reason = ? WHERE order_id = ?",
                        (now, remark, order_id))
        elif new_status == "failed":
            cur.execute("UPDATE recharge_order SET fail_reason = ? WHERE order_id = ?", (remark, order_id))

        cur.execute(
            "INSERT INTO state_log (order_id, from_state, to_state, operator, remark, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (order_id, current, new_status, operator, remark, now),
        )

    return True


def update_evidence(order_id: str, evidence_path: str) -> bool:
    """更新充值单的凭证路径"""
    with _cursor() as cur:
        cur.execute(
            "UPDATE recharge_order SET evidence_path = ? WHERE order_id = ?",
            (evidence_path, order_id),
        )
        return cur.rowcount > 0


def find_active_order_by_requester(requester: str) -> dict[str, Any] | None:
    """查找某发起人当前正在执行中的充值单（用于图片自动关联）"""
    with sqlite3.connect(config.DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM recharge_order WHERE requester = ? AND status IN ('executing') ORDER BY created_at DESC LIMIT 1",
            (requester,),
        ).fetchone()
        return dict(row) if row else None
