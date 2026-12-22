# -*- coding: utf-8 -*-
"""Excel 台账存储 —— `recharge_ledger.xlsx` 是唯一台账正本。

工作簿内容：
- 「充值台账」：两行表头 + 23 个业务列（A~W）；X~Z 为隐藏辅助列，依次是
  条目编号、登记时间、在线记录号；
- 「客户映射」：账户ID / 客户简称 / 主体名称 / 来源 / 更新时间。运营可直接
  在表里改，系统在登记与回执核验时自动累计（只补空、不覆盖已有非空值）。

写入安全：先写临时文件再原子替换；每次落盘前自动备份到 output/backup；
目标文件被人用 Excel/WPS 打开时会抛 LedgerWriteError，由调用方排队重试。
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import threading
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any

from openpyxl import load_workbook
from openpyxl.utils import get_column_letter

import config
from ledger import excel_exporter
from ledger.recharge_ledger import LEDGER_FIELDS

logger = logging.getLogger("recharge_bot.excel_store")

_LOCK = threading.RLock()

_BIZ_KEYS = [key for _label, key in LEDGER_FIELDS]
_AMOUNT_KEYS = {
    "order_amount_cash", "recharge_amount_coin", "outbound_payment_amount",
    "service_fee_amount", "offset_amount", "received_amount", "refund_amount",
}
_POLICY_KEYS = {"customer_policy", "internal_policy"}
_BIZ_COLUMN = {key: idx + 1 for idx, key in enumerate(_BIZ_KEYS)}
_META_COLUMNS = [
    ("entry_id", "条目编号"),
    ("created_at", "登记时间"),
    ("smartsheet_record_id", "在线记录号"),
    ("workflow_status", "处理状态"),
    ("source_group_id", "来源群ID"),
    ("requester", "发起人"),
    ("payment_images", "打款截图"),
    ("notified_at", "通知客户时间"),
]
_ENTRY_ID_COL = 24
_CREATED_AT_COL = 25
_RECORD_ID_COL = 26
_STATUS_COL = 27
_META_COLUMN = {
    key: _ENTRY_ID_COL + offset for offset, (key, _label) in enumerate(_META_COLUMNS)
}
_META_LAST_COL = _ENTRY_ID_COL + len(_META_COLUMNS) - 1
_MONEY_QUANT = Decimal("0.01")
_BACKUP_KEEP = 50


class LedgerWriteError(RuntimeError):
    """Excel 台账无法写入（通常是被 Excel/WPS 打开占用）。"""


def _path() -> Path:
    return Path(config.LEDGER_XLSX_PATH)


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# ========== 值归一化 ==========

def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return str(int(value)) if value.is_integer() else str(value)
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(value, date):
        return value.strftime("%Y-%m-%d")
    return str(value)


def _id_text(value: Any) -> str:
    return _text(value).strip()


def _date_text(value: Any) -> str:
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d")
    if isinstance(value, date):
        return value.strftime("%Y-%m-%d")
    return _text(value).strip()


def _datetime_text(value: Any) -> str:
    if isinstance(value, datetime):
        if value.hour == 0 and value.minute == 0 and value.second == 0:
            return value.strftime("%Y-%m-%d")
        return value.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(value, date):
        return value.strftime("%Y-%m-%d")
    return _text(value).strip()


def _money_text(value: Any) -> str:
    if value in (None, ""):
        return ""
    cleaned = str(value).strip()
    if not cleaned:
        return ""
    try:
        return f"{Decimal(cleaned).quantize(_MONEY_QUANT, rounding=ROUND_HALF_UP):.2f}"
    except InvalidOperation:
        return cleaned


def _excel_value(key: str, value: Any) -> Any:
    if value in (None, ""):
        return None
    if key in _AMOUNT_KEYS or key in _POLICY_KEYS:
        try:
            return float(Decimal(str(value)))
        except InvalidOperation:
            return value
    return value


# ========== 工作簿读写 ==========

def _backup_current(path: Path) -> None:
    try:
        backup_dir = path.resolve().parent / "output" / "backup"
        backup_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        shutil.copy2(path, backup_dir / f"ledger_auto_{stamp}.xlsx")
        auto_files = sorted(backup_dir.glob("ledger_auto_*.xlsx"))
        for old in auto_files[:-_BACKUP_KEEP]:
            try:
                old.unlink()
            except OSError:
                pass
    except Exception:
        logger.warning("Excel 台账自动备份失败", exc_info=True)


def _save_wb(wb, backup: bool = True):
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    try:
        wb.save(tmp)
        if backup and path.exists():
            _backup_current(path)
        os.replace(tmp, path)
    except OSError as exc:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise LedgerWriteError(f"Excel 台账无法写入（可能被 Excel/WPS 打开占用）: {path}") from exc


def _load_wb():
    return load_workbook(_path())


def _ensure_meta_headers(ws) -> bool:
    changed = False
    for offset, (_key, label) in enumerate(_META_COLUMNS):
        col = _ENTRY_ID_COL + offset
        cell = ws.cell(row=2, column=col)
        if cell.value != label:
            cell.value = label
            changed = True
        letter = get_column_letter(col)
        if not ws.column_dimensions[letter].hidden:
            ws.column_dimensions[letter].hidden = True
    return changed


def ensure_workbook() -> None:
    """确保台账工作簿存在且包含台账页、隐藏辅助列、客户映射页。"""
    with _LOCK:
        path = _path()
        if not path.exists():
            wb = excel_exporter.new_ledger_workbook()
            excel_exporter.add_mapping_sheet(wb)
            _ensure_meta_headers(wb[excel_exporter.LEDGER_SHEET_TITLE])
            _save_wb(wb, backup=False)
            return
        wb = _load_wb()
        changed = False
        if excel_exporter.LEDGER_SHEET_TITLE not in wb.sheetnames:
            raise RuntimeError(f"台账工作簿缺少工作表「{excel_exporter.LEDGER_SHEET_TITLE}」: {path}")
        if excel_exporter.MAPPING_SHEET_TITLE not in wb.sheetnames:
            excel_exporter.add_mapping_sheet(wb)
            changed = True
        ws = wb[excel_exporter.LEDGER_SHEET_TITLE]
        if _ensure_meta_headers(ws):
            changed = True
        if changed:
            _save_wb(wb)


# ========== 台账行 ==========

def _read_entries_from_ws(ws) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for row_idx in range(3, ws.max_row + 1):
        raw = [ws.cell(row=row_idx, column=col).value for col in range(1, _META_LAST_COL + 1)]
        biz_raw = raw[:len(_BIZ_KEYS)]
        meta_raw = raw[len(_BIZ_KEYS):]
        if all(value in (None, "") for value in raw):
            continue
        if all(value in (None, "") for value in biz_raw):
            continue
        entry: dict[str, Any] = {}
        for (_label, key), value in zip(LEDGER_FIELDS, biz_raw):
            if key in _AMOUNT_KEYS:
                entry[key] = _money_text(value)
            elif key == "account_id":
                entry[key] = _id_text(value)
            elif key == "order_date":
                entry[key] = _date_text(value)
            elif key == "received_at":
                entry[key] = _datetime_text(value)
            else:
                entry[key] = _text(value).strip()
        entry["entry_id"] = _text(meta_raw[0]).strip()
        entry["created_at"] = _datetime_text(meta_raw[1])
        entry["smartsheet_record_id"] = _text(meta_raw[2]).strip()
        entry["workflow_status"] = _text(meta_raw[3]).strip()
        entry["source_group_id"] = _text(meta_raw[4]).strip()
        entry["requester"] = _text(meta_raw[5]).strip()
        entry["payment_images"] = _text(meta_raw[6]).strip()
        entry["notified_at"] = _datetime_text(meta_raw[7])
        entry["_row"] = row_idx
        entries.append(entry)
    return entries


def _public(entry: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in entry.items() if not k.startswith("_")}


def list_entries() -> list[dict[str, Any]]:
    with _LOCK:
        wb = _load_wb()
        ws = wb[excel_exporter.LEDGER_SHEET_TITLE]
        return [_public(entry) for entry in _read_entries_from_ws(ws)]


def _today_prefix() -> str:
    return datetime.now().strftime("LD-%Y%m%d-")


def _used_entry_ids(entries: list[dict[str, Any]], pending_batches: list[dict[str, Any]]) -> list[str]:
    ids = [entry.get("entry_id", "") for entry in entries]
    for batch in pending_batches:
        for entry in batch.get("entries", []):
            if isinstance(entry, dict):
                ids.append(str(entry.get("entry_id", "")))
    return [value for value in ids if value]


def _assign_ids_in_place(
    entries: list[dict[str, Any]],
    existing: list[dict[str, Any]],
    pending_batches: list[dict[str, Any]],
) -> None:
    prefix = _today_prefix()
    max_seq = 0
    for entry_id in _used_entry_ids(existing, pending_batches):
        if entry_id.startswith(prefix):
            tail = entry_id[len(prefix):]
            if tail.isdigit():
                max_seq = max(max_seq, int(tail))
    now = _now()
    for entry in entries:
        if not entry.get("entry_id"):
            max_seq += 1
            entry["entry_id"] = f"{prefix}{max_seq:03d}"
        if not entry.get("created_at"):
            entry["created_at"] = now


def assign_entry_ids(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """为待写入记录分配条目编号与登记时间（同时避开排队中的编号）。"""
    with _LOCK:
        wb = _load_wb()
        ws = wb[excel_exporter.LEDGER_SHEET_TITLE]
        existing = _read_entries_from_ws(ws)
        _assign_ids_in_place(entries, existing, _read_pending_batches())
        return entries


def _write_meta_cells(ws, row_idx: int, entry: dict[str, Any]) -> None:
    for key, _label in _META_COLUMNS:
        cell = ws.cell(row=row_idx, column=_META_COLUMN[key], value=entry.get(key, "") or None)
        cell.number_format = "@"


def _append_entries_to_ws(
    wb,
    ws,
    entries: list[dict[str, Any]],
    merge_payment: bool,
    source: str,
) -> None:
    existing = _read_entries_from_ws(ws)
    _assign_ids_in_place(entries, existing, _read_pending_batches())
    last_row = max((entry["_row"] for entry in existing), default=2)
    start_row = last_row + 1
    for offset, entry in enumerate(entries):
        row_idx = start_row + offset
        excel_exporter.write_entry_row(ws, row_idx, entry)
        _write_meta_cells(ws, row_idx, entry)
    if merge_payment and len(entries) > 1:
        excel_exporter.merge_payment_rows(ws, start_row, start_row + len(entries) - 1)
    for entry in entries:
        _learn_mapping_in_wb(
            wb,
            entry.get("account_id", ""),
            entry.get("customer_name", ""),
            entry.get("entity_name", ""),
            source,
        )


def append_entries(
    entries: list[dict[str, Any]],
    merge_payment: bool = False,
    source: str = "登记",
) -> list[dict[str, Any]]:
    """在台账末尾追加一批行（一次保存），并自动累计客户映射。"""
    if not entries:
        return []
    with _LOCK:
        wb = _load_wb()
        ws = wb[excel_exporter.LEDGER_SHEET_TITLE]
        payload = [dict(entry) for entry in entries]
        _append_entries_to_ws(wb, ws, payload, merge_payment, source)
        _save_wb(wb)
        return payload


def update_entry(entry_id: str, changes: dict[str, Any]) -> dict[str, Any] | None:
    """按条目编号更新指定单元格（条目编号存于隐藏列）。"""
    entry_id = str(entry_id or "").strip()
    if not entry_id or not changes:
        return None
    with _LOCK:
        wb = _load_wb()
        ws = wb[excel_exporter.LEDGER_SHEET_TITLE]
        target_row = None
        for row_idx in range(3, ws.max_row + 1):
            if _text(ws.cell(row=row_idx, column=_ENTRY_ID_COL).value).strip() == entry_id:
                target_row = row_idx
                break
        if target_row is None:
            return None
        business_changed = False
        for key, value in changes.items():
            if key in _BIZ_COLUMN:
                ws.cell(row=target_row, column=_BIZ_COLUMN[key], value=_excel_value(key, value))
                business_changed = True
            elif key in _META_COLUMN:
                cell = ws.cell(row=target_row, column=_META_COLUMN[key], value=str(value or "") or None)
                cell.number_format = "@"
                if key == "created_at":
                    business_changed = True
        _save_wb(wb, backup=business_changed)
        for entry in _read_entries_from_ws(ws):
            if entry["entry_id"] == entry_id:
                return _public(entry)
        return None


def mark_status(entry_ids: list[str], status: str) -> list[str]:
    """批量更新台账处理状态，返回已更新的条目编号。一次保存，写前自动备份。"""
    targets = [str(value or "").strip() for value in entry_ids if str(value or "").strip()]
    if not targets or not status:
        return []
    updated: list[str] = []
    with _LOCK:
        wb = _load_wb()
        ws = wb[excel_exporter.LEDGER_SHEET_TITLE]
        wanted = set(targets)
        for row_idx in range(3, ws.max_row + 1):
            current = _text(ws.cell(row=row_idx, column=_ENTRY_ID_COL).value).strip()
            if current in wanted:
                cell = ws.cell(row=row_idx, column=_STATUS_COL, value=status)
                cell.number_format = "@"
                updated.append(current)
        if updated:
            _save_wb(wb)
    return updated


def mark_notified(entry_ids: list[str], notified_at: str | None = None) -> list[str]:
    """记录外部群通知成功时间，返回已更新的条目编号。"""
    targets = [str(value or "").strip() for value in entry_ids if str(value or "").strip()]
    if not targets:
        return []
    stamp = notified_at or _now()
    updated: list[str] = []
    with _LOCK:
        wb = _load_wb()
        ws = wb[excel_exporter.LEDGER_SHEET_TITLE]
        wanted = set(targets)
        for row_idx in range(3, ws.max_row + 1):
            current = _text(ws.cell(row=row_idx, column=_ENTRY_ID_COL).value).strip()
            if current in wanted:
                cell = ws.cell(row=row_idx, column=_META_COLUMN["notified_at"], value=stamp)
                cell.number_format = "@"
                updated.append(current)
        if updated:
            _save_wb(wb)
    return updated


# ========== 幂等查重 ==========

_DEDUP_FIELDS = ("recharge_amount_coin", "order_amount_cash", "customer_policy", "internal_policy")


def _dedup_norm(value: Any) -> str:
    text = "" if value in (None, "") else str(value).strip()
    if not text:
        return ""
    try:
        return format(Decimal(text).normalize(), "f")
    except InvalidOperation:
        return text


def _parse_created_at(value: Any) -> datetime | None:
    text = _datetime_text(value)
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def find_recent_duplicate(
    entry: dict[str, Any],
    window_minutes: int = 10,
    entries: list[dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """10 分钟窗口内按 账户ID+应充值币+下单现金+对客政策+对内政策 查重（读 Excel 台账）。"""
    account_id = str(entry.get("account_id") or "").strip()
    if not account_id:
        return None
    cutoff = datetime.now() - timedelta(minutes=window_minutes)
    source = entries if entries is not None else list_entries()
    for row in reversed(source):
        if str(row.get("account_id") or "").strip() != account_id:
            continue
        created = _parse_created_at(row.get("created_at"))
        if created is None or created < cutoff:
            continue
        if all(_dedup_norm(row.get(field)) == _dedup_norm(entry.get(field)) for field in _DEDUP_FIELDS):
            return row
    return None


# ========== 客户映射 ==========

def _read_mapping_from_wb(wb) -> dict[str, dict[str, Any]]:
    if excel_exporter.MAPPING_SHEET_TITLE not in wb.sheetnames:
        return {}
    ws = wb[excel_exporter.MAPPING_SHEET_TITLE]
    mapping: dict[str, dict[str, Any]] = {}
    for row_idx in range(2, ws.max_row + 1):
        values = [ws.cell(row=row_idx, column=col).value for col in range(1, 6)]
        if all(value in (None, "") for value in values):
            continue
        account_id = _id_text(values[0])
        if not account_id:
            continue
        mapping[account_id] = {
            "account_id": account_id,
            "customer_name": _text(values[1]).strip(),
            "entity_name": _text(values[2]).strip(),
            "source": _text(values[3]).strip(),
            "updated_at": _datetime_text(values[4]),
            "_row": row_idx,
        }
    return mapping


def _learn_mapping_in_wb(
    wb,
    account_id: Any,
    customer_name: Any,
    entity_name: Any,
    source: str,
) -> bool:
    """自动累计一条映射：不存在则新增；存在且有空白则补全；不覆盖已有非空值。"""
    account_id = _id_text(account_id)
    customer_name = _text(customer_name).strip()
    entity_name = _text(entity_name).strip()
    if not account_id or (not customer_name and not entity_name):
        return False
    if excel_exporter.MAPPING_SHEET_TITLE not in wb.sheetnames:
        excel_exporter.add_mapping_sheet(wb)
    ws = wb[excel_exporter.MAPPING_SHEET_TITLE]
    mapping = _read_mapping_from_wb(wb)
    row = mapping.get(account_id)
    now = _now()
    if row is None:
        new_row = ws.max_row + 1
        excel_exporter.write_mapping_row(ws, new_row, [account_id, customer_name, entity_name, source, now])
        return True
    new_customer = row["customer_name"] or customer_name
    new_entity = row["entity_name"] or entity_name
    if new_customer == row["customer_name"] and new_entity == row["entity_name"]:
        return False
    excel_exporter.write_mapping_row(
        ws, row["_row"], [account_id, new_customer, new_entity, source or row["source"], now]
    )
    return True


def _mapping_row_public(row: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in row.items() if not k.startswith("_")}


def get_customer_account(account_id: str) -> dict[str, Any] | None:
    account_id = _id_text(account_id)
    if not account_id:
        return None
    with _LOCK:
        wb = _load_wb()
        row = _read_mapping_from_wb(wb).get(account_id)
        return _mapping_row_public(row) if row else None


def list_customer_accounts() -> list[dict[str, Any]]:
    with _LOCK:
        wb = _load_wb()
        mapping = _read_mapping_from_wb(wb)
        return [_mapping_row_public(row) for row in mapping.values()]


def find_customer_accounts_by_name(name: str) -> list[dict[str, Any]]:
    keyword = str(name or "").strip()
    if not keyword:
        return []
    return [
        row for row in list_customer_accounts()
        if row["customer_name"] == keyword or row["entity_name"] == keyword
    ]


def upsert_customer_account(
    account_id: str,
    customer_name: str,
    entity_name: str,
    source: str = "人工",
) -> dict[str, Any]:
    """人工新增或修改一条客户映射（覆盖写入）。"""
    account_id = _id_text(account_id)
    customer_name = _text(customer_name).strip()
    entity_name = _text(entity_name).strip()
    if not account_id or not customer_name or not entity_name:
        raise ValueError("账户ID、客户简称、主体名称均不能为空")
    with _LOCK:
        wb = _load_wb()
        if excel_exporter.MAPPING_SHEET_TITLE not in wb.sheetnames:
            excel_exporter.add_mapping_sheet(wb)
        ws = wb[excel_exporter.MAPPING_SHEET_TITLE]
        mapping = _read_mapping_from_wb(wb)
        now = _now()
        row = mapping.get(account_id)
        if row is None:
            target_row = ws.max_row + 1
        else:
            target_row = row["_row"]
        excel_exporter.write_mapping_row(ws, target_row, [account_id, customer_name, entity_name, source, now])
        _save_wb(wb)
        return {
            "account_id": account_id,
            "customer_name": customer_name,
            "entity_name": entity_name,
            "source": source,
            "updated_at": now,
        }


def _valid_policy(value: Any) -> str:
    """有效政策乘数（>0 的数值）；「待确认」/空/非法值返回空串。"""
    text = _text(value).strip()
    if not text:
        return ""
    try:
        number = Decimal(text)
    except InvalidOperation:
        return ""
    if number <= 0:
        return ""
    return format(number.normalize(), "f")


def find_account_policies(account_ids: list[str]) -> dict[str, dict[str, str]]:
    """按账户ID从台账历史（从新到旧）找最近有效的对客政策与对内政策乘数。

    返回 {account_id: {"customer_policy": "1.085", "internal_policy": "1.035"}}；
    无历史或历史均为「待确认」时对应值为空串。
    """
    wanted = [aid for aid in (_id_text(value) for value in account_ids) if aid]
    result = {aid: {"customer_policy": "", "internal_policy": ""} for aid in wanted}
    if not wanted:
        return result
    with _LOCK:
        wb = _load_wb()
        entries = _read_entries_from_ws(wb[excel_exporter.LEDGER_SHEET_TITLE])
    for entry in reversed(entries):
        item = result.get(entry.get("account_id", ""))
        if item is None:
            continue
        if not item["customer_policy"]:
            item["customer_policy"] = _valid_policy(entry.get("customer_policy"))
        if not item["internal_policy"]:
            item["internal_policy"] = _valid_policy(entry.get("internal_policy"))
    return result


def resolve_account(account_id: str) -> dict[str, Any] | None:
    """解析账户对应的客户简称与主体：先查客户映射，空白项用台账历史补齐。"""
    account_id = _id_text(account_id)
    if not account_id:
        return None
    with _LOCK:
        wb = _load_wb()
        row = _read_mapping_from_wb(wb).get(account_id)
        customer_name = row["customer_name"] if row else ""
        entity_name = row["entity_name"] if row else ""
        source = row["source"] if row else ""
        if not customer_name or not entity_name:
            ws = wb[excel_exporter.LEDGER_SHEET_TITLE]
            for entry in reversed(_read_entries_from_ws(ws)):
                if entry["account_id"] != account_id:
                    continue
                if not customer_name and entry["customer_name"]:
                    customer_name = entry["customer_name"]
                if not entity_name and entry["entity_name"]:
                    entity_name = entry["entity_name"]
                if customer_name and entity_name:
                    break
        if row is None and not (customer_name or entity_name):
            return None
        return {
            "account_id": account_id,
            "customer_name": customer_name,
            "entity_name": entity_name,
            "source": source or "台账历史",
        }


def learn_from_receipt(items: list[dict[str, Any]]) -> int:
    """回执核验通过后：按回执上的公司名与账户ID累计映射，并回填台账中缺失的主体名称。

    items 每项：{"entry_id", "account_id", "customer_name", "entity_name"}。
    返回学习/回填的条目数；写入失败抛 LedgerWriteError。
    """
    valid = [
        item for item in items
        if _id_text(item.get("account_id")) and _text(item.get("entity_name")).strip()
    ]
    if not valid:
        return 0
    with _LOCK:
        wb = _load_wb()
        changed = False
        ledger_rows = _read_entries_from_ws(wb[excel_exporter.LEDGER_SHEET_TITLE])
        row_by_id = {row["entry_id"]: row["_row"] for row in ledger_rows if row["entry_id"]}
        ws_ledger = wb[excel_exporter.LEDGER_SHEET_TITLE]
        for item in valid:
            account_id = _id_text(item.get("account_id"))
            entity_name = _text(item.get("entity_name")).strip()
            if _learn_mapping_in_wb(wb, account_id, item.get("customer_name", ""), entity_name, "回执"):
                changed = True
            row_idx = row_by_id.get(str(item.get("entry_id") or "").strip())
            if row_idx is None:
                continue
            entity_cell = ws_ledger.cell(row=row_idx, column=_BIZ_COLUMN["entity_name"])
            if not str(entity_cell.value or "").strip():
                entity_cell.value = entity_name
                changed = True
        if changed:
            _save_wb(wb)
        return len(valid)


# ========== 写入失败排队（Excel 被占用时兜底） ==========

def _pending_path() -> Path:
    path = _path()
    return path.with_name("pending_ledger_entries.json")


def _read_pending_batches() -> list[dict[str, Any]]:
    path = _pending_path()
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        logger.warning("待写队列文件无法解析，已忽略: %s", path, exc_info=True)
        return []
    return [item for item in data if isinstance(item, dict)] if isinstance(data, list) else []


def _write_pending_batches(batches: list[dict[str, Any]]) -> None:
    path = _pending_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    if not batches:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        return
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(batches, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def queue_pending(entries: list[dict[str, Any]], merge_payment: bool = False) -> None:
    """Excel 无法写入时把待写批次存入队列，等文件释放后自动补写。"""
    with _LOCK:
        batches = _read_pending_batches()
        batches.append({
            "entries": [dict(entry) for entry in entries],
            "merge_payment": bool(merge_payment),
        })
        _write_pending_batches(batches)


def has_pending() -> bool:
    return bool(_read_pending_batches())


def flush_pending() -> list[dict[str, Any]]:
    """补写排队中的台账行；文件仍被占用时抛 LedgerWriteError（队列保持不变）。"""
    flushed: list[dict[str, Any]] = []
    with _LOCK:
        batches = _read_pending_batches()
        if not batches:
            return []
        wb = _load_wb()
        ws = wb[excel_exporter.LEDGER_SHEET_TITLE]
        for batch in batches:
            entries = [dict(entry) for entry in batch.get("entries", []) if isinstance(entry, dict)]
            if not entries:
                continue
            _append_entries_to_ws(wb, ws, entries, bool(batch.get("merge_payment")), "登记")
            flushed.extend(entries)
        _save_wb(wb)
        _write_pending_batches([])
        return flushed
