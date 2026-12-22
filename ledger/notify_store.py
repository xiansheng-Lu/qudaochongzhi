# -*- coding: utf-8 -*-
"""外部群充值完成通知的待发队列（台账同目录 JSON，与试用/正式台账隔离）。"""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any

import config

_LOCK = threading.RLock()


def _path() -> Path:
    return Path(config.LEDGER_XLSX_PATH).with_name("pending_customer_notifications.json")


def _read_tasks() -> list[dict[str, Any]]:
    path = _path()
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return []
    return [item for item in data if isinstance(item, dict)] if isinstance(data, list) else []


def _write_tasks(tasks: list[dict[str, Any]]) -> None:
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    if not tasks:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        return
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(tasks, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def list_tasks() -> list[dict[str, Any]]:
    with _LOCK:
        return _read_tasks()


def has_pending() -> bool:
    with _LOCK:
        return bool(_read_tasks())


def make_task(
    group_id: str,
    text: str,
    image_paths: list[str] | None = None,
    entry_ids: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "task_id": f"NT-{time.strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:8]}",
        "group_id": group_id,
        "text": text,
        "image_paths": [str(path) for path in (image_paths or []) if path],
        "entry_ids": [str(entry_id) for entry_id in (entry_ids or []) if entry_id],
        "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "attempts": 0,
    }


def enqueue(task: dict[str, Any]) -> None:
    with _LOCK:
        tasks = _read_tasks()
        tasks.append(dict(task))
        _write_tasks(tasks)


def remove(task_id: str) -> None:
    task_id = str(task_id or "").strip()
    if not task_id:
        return
    with _LOCK:
        tasks = [task for task in _read_tasks() if task.get("task_id") != task_id]
        _write_tasks(tasks)


def bump_attempt(task_id: str) -> None:
    with _LOCK:
        tasks = _read_tasks()
        for task in tasks:
            if task.get("task_id") == task_id:
                task["attempts"] = int(task.get("attempts") or 0) + 1
        _write_tasks(tasks)
