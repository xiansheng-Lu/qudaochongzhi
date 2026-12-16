# -*- coding: utf-8 -*-
"""数据库层 — 渠道充值台账与发起人映射。"""
import sqlite3
import threading
from contextlib import closing, contextmanager
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

import config


_lock = threading.Lock()


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _connect() -> sqlite3.Connection:
    """统一连接入口：等锁最多 5 秒，避免与预览/命令行工具并发时直接报 database is locked。"""
    return sqlite3.connect(config.DB_PATH, timeout=5.0)


def init_db() -> None:
    """初始化新台账表与发起人映射表。"""
    with closing(_connect()) as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS user_map (
                userid     TEXT PRIMARY KEY,
                name       TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS customer_account (
                account_id      TEXT PRIMARY KEY,
                customer_name   TEXT NOT NULL,
                entity_name     TEXT NOT NULL,
                status          TEXT NOT NULL DEFAULT '启用',
                created_at      TEXT NOT NULL,
                updated_at      TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_customer_account_name ON customer_account(customer_name);
            CREATE INDEX IF NOT EXISTS idx_customer_account_entity ON customer_account(entity_name);
            CREATE TABLE IF NOT EXISTS recharge_ledger (
                entry_id        TEXT PRIMARY KEY,
                order_date      TEXT,
                platform        TEXT,
                channel_port    TEXT,
                customer_name   TEXT,
                entity_name     TEXT,
                account_id      TEXT,
                customer_policy TEXT,
                order_amount_cash       TEXT,
                recharge_amount_coin    TEXT,
                outbound_payment_amount TEXT,
                service_fee_amount      TEXT,
                ticket_no       TEXT,
                internal_policy TEXT,
                offset_amount   TEXT,
                received_amount TEXT,
                received_at     TEXT,
                payer           TEXT,
                paying_entity   TEXT,
                refund_amount   TEXT,
                channel_collection_account TEXT,
                collection_account_no     TEXT,
                bank_name       TEXT,
                remark          TEXT,
                source_text     TEXT,
                requester       TEXT,
                parse_status    TEXT NOT NULL DEFAULT '待核对',
                payment_group   TEXT,
                smartsheet_record_id TEXT,
                created_at      TEXT NOT NULL,
                updated_at      TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_ledger_created ON recharge_ledger(created_at);
        """)
        columns = {row[1] for row in conn.execute("PRAGMA table_info(recharge_ledger)")}
        if "payment_group" not in columns:
            conn.execute("ALTER TABLE recharge_ledger ADD COLUMN payment_group TEXT")
        if "smartsheet_record_id" not in columns:
            conn.execute("ALTER TABLE recharge_ledger ADD COLUMN smartsheet_record_id TEXT")
        # WAL：崩溃恢复更稳；读不阻塞写，预览/排查工具并发读不影响登记。
        conn.execute("PRAGMA journal_mode=WAL")


@contextmanager
def _cursor():
    with _lock:
        conn = _connect()
        conn.row_factory = sqlite3.Row
        try:
            yield conn.cursor()
            conn.commit()
        finally:
            conn.close()


# ========== 发起人映射 ==========

def get_user_name(userid: str) -> str:
    if not userid:
        return ""
    with closing(_connect()) as conn:
        row = conn.execute(
            "SELECT name FROM user_map WHERE userid = ?", (userid,)
        ).fetchone()
        return row[0] if row else userid


def set_user_name(userid: str, name: str) -> None:
    with _cursor() as cur:
        cur.execute(
            """
            INSERT OR REPLACE INTO user_map (userid, name, updated_at)
            VALUES (?, ?, ?)
            """,
            (userid, name, _now()),
        )


def list_user_map() -> list[dict[str, Any]]:
    with closing(_connect()) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT userid, name, updated_at FROM user_map ORDER BY updated_at DESC"
        ).fetchall()
        return [dict(row) for row in rows]


def delete_user_map(userid: str) -> None:
    with _cursor() as cur:
        cur.execute("DELETE FROM user_map WHERE userid = ?", (userid,))


# ========== 渠道充值台账 ==========

_LEDGER_COLUMNS: list[str] = [
    "entry_id", "order_date", "platform", "channel_port", "customer_name",
    "entity_name", "account_id", "customer_policy", "order_amount_cash",
    "recharge_amount_coin", "outbound_payment_amount", "service_fee_amount",
    "ticket_no", "internal_policy", "offset_amount", "received_amount",
    "received_at", "payer", "paying_entity", "refund_amount",
    "channel_collection_account", "collection_account_no", "bank_name",
    "remark", "source_text", "requester", "parse_status", "payment_group",
    "smartsheet_record_id", "created_at", "updated_at",
]


def _next_ledger_sequence() -> int:
    prefix = datetime.now().strftime("LD-%Y%m%d-")
    with _lock:
        conn = _connect()
        try:
            row = conn.execute(
                "SELECT entry_id FROM recharge_ledger WHERE entry_id LIKE ? ORDER BY entry_id DESC LIMIT 1",
                (prefix + "%",),
            ).fetchone()
            return int(row[0].split("-")[-1]) + 1 if row else 1
        finally:
            conn.close()


def generate_ledger_id() -> str:
    return f"{datetime.now().strftime('LD-%Y%m%d-')}{_next_ledger_sequence():03d}"


def create_ledger_entry(entry: dict[str, Any]) -> dict[str, Any]:
    now = _now()
    data = dict(entry)
    data["entry_id"] = generate_ledger_id()
    data["created_at"] = now
    data["updated_at"] = now
    placeholders = ", ".join("?" for _ in _LEDGER_COLUMNS)
    with _cursor() as cur:
        cur.execute(
            f"INSERT INTO recharge_ledger ({', '.join(_LEDGER_COLUMNS)}) VALUES ({placeholders})",
            tuple(data.get(column) for column in _LEDGER_COLUMNS),
        )
    return get_ledger_entry(data["entry_id"])


def get_ledger_entry(entry_id: str) -> dict[str, Any] | None:
    with closing(_connect()) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM recharge_ledger WHERE entry_id = ?", (entry_id,)
        ).fetchone()
        return dict(row) if row else None


def list_ledger_entries() -> list[dict[str, Any]]:
    with closing(_connect()) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT * FROM recharge_ledger ORDER BY entry_id"
        ).fetchall()
        return [dict(row) for row in rows]


def update_ledger_entry(entry_id: str, changes: dict[str, Any]) -> dict[str, Any] | None:
    allowed = [column for column in changes if column in _LEDGER_COLUMNS and column != "entry_id"]
    if not allowed:
        return get_ledger_entry(entry_id)
    assignments = ", ".join(f"{column} = ?" for column in allowed)
    values = [changes[column] for column in allowed] + [_now(), entry_id]
    with _cursor() as cur:
        cur.execute(
            f"UPDATE recharge_ledger SET {assignments}, updated_at = ? WHERE entry_id = ?",
            values,
        )
    return get_ledger_entry(entry_id)


# ========== 幂等查重（重发安全） ==========

_DEDUP_FIELDS = ("recharge_amount_coin", "order_amount_cash", "customer_policy", "internal_policy")


def _dedup_norm(value: Any) -> str:
    """归一化：金额/政策乘数统一成数值字符串（"29700.00" 与 "29700" 视为相同），其余原样。"""
    text = "" if value in (None, "") else str(value).strip()
    if not text:
        return ""
    try:
        return format(Decimal(text).normalize(), "f")
    except InvalidOperation:
        return text


def find_recent_ledger_duplicate(
    entry: dict[str, Any],
    window_minutes: int = 10,
) -> dict[str, Any] | None:
    """在最近窗口内按 账户ID + 应充值币 + 下单现金 + 对客政策 + 对内政策 查重。

    回复丢失后用户重发同一条需求时，命中则直接回执原条目，不重复登记。
    显式再登记一单相同需求：消息里加「确认新单」，调用方跳过本查询。
    """
    account_id = str(entry.get("account_id") or "").strip()
    if not account_id:
        return None
    cutoff = (datetime.now() - timedelta(minutes=window_minutes)).strftime("%Y-%m-%d %H:%M:%S")
    with closing(_connect()) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT * FROM recharge_ledger WHERE account_id = ? AND created_at >= ? "
            "ORDER BY created_at DESC, entry_id DESC",
            (account_id, cutoff),
        ).fetchall()
    for row in rows:
        if all(_dedup_norm(row[field]) == _dedup_norm(entry.get(field)) for field in _DEDUP_FIELDS):
            return dict(row)
    return None


# ========== 客户主数据 ==========

def upsert_customer_account(
    account_id: str,
    customer_name: str,
    entity_name: str,
    status: str = "启用",
) -> dict[str, Any]:
    """新增或更新一条客户账户映射，账户ID唯一。"""
    account_id = str(account_id).strip()
    customer_name = customer_name.strip()
    entity_name = entity_name.strip()
    if not account_id or not customer_name or not entity_name:
        raise ValueError("账户ID、客户名称、主体名称均不能为空")
    now = _now()
    with _cursor() as cur:
        cur.execute(
            """
            INSERT INTO customer_account
                (account_id, customer_name, entity_name, status, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(account_id) DO UPDATE SET
                customer_name = excluded.customer_name,
                entity_name = excluded.entity_name,
                status = excluded.status,
                updated_at = excluded.updated_at
            """,
            (account_id, customer_name, entity_name, status, now, now),
        )
    return get_customer_account(account_id)


def get_customer_account(account_id: str) -> dict[str, Any] | None:
    """按账户ID查询客户映射。"""
    with closing(_connect()) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM customer_account WHERE account_id = ?",
            (str(account_id).strip(),),
        ).fetchone()
        return dict(row) if row else None


def list_customer_accounts(status: str | None = None) -> list[dict[str, Any]]:
    """列出客户映射，可按状态过滤。"""
    with closing(_connect()) as conn:
        conn.row_factory = sqlite3.Row
        if status:
            rows = conn.execute(
                "SELECT * FROM customer_account WHERE status = ? ORDER BY customer_name, account_id",
                (status,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM customer_account ORDER BY customer_name, account_id"
            ).fetchall()
        return [dict(r) for r in rows]


def find_customer_accounts_by_name(name: str) -> list[dict[str, Any]]:
    """按客户简称或主体全称查找，用于识别一对多歧义。"""
    keyword = str(name).strip()
    if not keyword:
        return []
    with closing(_connect()) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT * FROM customer_account WHERE customer_name = ? OR entity_name = ? ORDER BY account_id",
            (keyword, keyword),
        ).fetchall()
        return [dict(r) for r in rows]
