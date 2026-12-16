# -*- coding: utf-8 -*-
"""发起人映射 —— userid 到姓名的本地 JSON 存储（user_map.json，与台账同目录）。

企微消息帧只带 userid 不带姓名；首次使用由用户回复姓名登记，后续用于日志与识别。
"""
from __future__ import annotations

import json
import os
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

import config

_LOCK = threading.RLock()


def _path() -> Path:
    ledger = Path(config.LEDGER_XLSX_PATH)
    return ledger.with_name("user_map.json")


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _read() -> dict[str, dict[str, str]]:
    path = _path()
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    return {
        str(userid): {
            "userid": str(userid),
            "name": str(item.get("name", "")),
            "updated_at": str(item.get("updated_at", "")),
        }
        for userid, item in data.items()
        if isinstance(item, dict)
    }


def _write(mapping: dict[str, dict[str, str]]) -> None:
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(mapping, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def get_user_name(userid: str) -> str:
    if not userid:
        return ""
    with _LOCK:
        row = _read().get(str(userid))
    return row["name"] if row else userid


def set_user_name(userid: str, name: str) -> None:
    userid = str(userid or "").strip()
    name = str(name or "").strip()
    if not userid or not name:
        return
    with _LOCK:
        mapping = _read()
        mapping[userid] = {"userid": userid, "name": name, "updated_at": _now()}
        _write(mapping)


def list_user_map() -> list[dict[str, Any]]:
    with _LOCK:
        rows = list(_read().values())
    return sorted(rows, key=lambda row: row.get("updated_at", ""), reverse=True)


def delete_user_map(userid: str) -> None:
    with _LOCK:
        mapping = _read()
        if mapping.pop(str(userid or "").strip(), None) is not None:
            _write(mapping)
