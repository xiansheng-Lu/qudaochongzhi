# -*- coding: utf-8 -*-
"""
数据库层 — SQLite 存储充值工单

最简版本：识别到充值需求即生成工单一笔入表，不做状态流转与凭证归档。
"""
import sqlite3
import threading
from datetime import datetime
from typing import Any
from contextlib import contextmanager

import config


# SQLite 写操作加锁，避免并发写入损坏
_lock = threading.Lock()


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _today_prefix() -> str:
    return datetime.now().strftime("RC-%Y%m%d-")


def init_db() -> None:
    """初始化工单表与用户映射表结构"""
    with sqlite3.connect(config.DB_PATH) as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS recharge_order (
                order_id        TEXT PRIMARY KEY,
                customer_name   TEXT NOT NULL,
                platform        TEXT NOT NULL,
                account_id      TEXT NOT NULL,
                recharge_amount REAL NOT NULL,
                requester       TEXT,
                status          TEXT NOT NULL DEFAULT 'pending',
                source_text     TEXT,
                parse_method    TEXT,
                chatid          TEXT,
                chattype        TEXT,
                remark          TEXT,
                created_at      TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_order_status ON recharge_order(status);
            CREATE TABLE IF NOT EXISTS user_map (
                userid     TEXT PRIMARY KEY,
                name       TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
        """)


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
                return int(row[0].split("-")[-1]) + 1
            return 1
        finally:
            conn.close()


def generate_order_id() -> str:
    """生成唯一充值工单编号 RC-YYYYMMDD-NNN"""
    return f"{_today_prefix()}{_next_sequence():03d}"


def create_order(
    customer_name: str,
    platform: str,
    account_id: str,
    recharge_amount: float,
    requester: str,
    remark: str = "",
    source_text: str = "",
    parse_method: str = "workorder",
    chatid: str = "",
    chattype: str = "",
) -> dict[str, Any]:
    """创建充值工单并返回完整记录"""
    order_id = generate_order_id()
    now = _now()

    with _cursor() as cur:
        cur.execute(
            """
            INSERT INTO recharge_order
                (order_id, customer_name, platform, account_id, recharge_amount,
                 requester, status, remark, source_text, parse_method, chatid, chattype, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (order_id, customer_name, platform, account_id, recharge_amount,
             requester, "pending", remark, source_text, parse_method, chatid, chattype, now),
        )

    return get_order(order_id)


def get_order(order_id: str) -> dict[str, Any] | None:
    """按编号查询充值工单"""
    with sqlite3.connect(config.DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM recharge_order WHERE order_id = ?", (order_id,)
        ).fetchone()
        return dict(row) if row else None


# ========== userid → 姓名 映射 ==========
# 企微 AI 机器人消息帧只带 userid、不带姓名，且 SDK 不提供通讯录查询能力，
# 故本地维护映射表：未收录时原样显示 userid，录入后显示姓名。

def get_user_name(userid: str) -> str:
    """根据 userid 查询展示姓名；未收录则原样返回 userid"""
    if not userid:
        return ""
    with sqlite3.connect(config.DB_PATH) as conn:
        row = conn.execute(
            "SELECT name FROM user_map WHERE userid = ?", (userid,)
        ).fetchone()
        return row[0] if row else userid


def set_user_name(userid: str, name: str) -> None:
    """录入或更新 userid 对应的姓名"""
    with _cursor() as cur:
        cur.execute(
            """
            INSERT OR REPLACE INTO user_map (userid, name, updated_at)
            VALUES (?, ?, ?)
            """,
            (userid, name, _now()),
        )


def list_user_map() -> list[dict[str, Any]]:
    """列出所有已收录的 userid→姓名映射"""
    with sqlite3.connect(config.DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT userid, name, updated_at FROM user_map ORDER BY updated_at DESC"
        ).fetchall()
        return [dict(r) for r in rows]


def delete_user_map(userid: str) -> None:
    """删除一条 userid→姓名映射"""
    with _cursor() as cur:
        cur.execute("DELETE FROM user_map WHERE userid = ?", (userid,))
