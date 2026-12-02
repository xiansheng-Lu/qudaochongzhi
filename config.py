# -*- coding: utf-8 -*-
"""
配置文件 — 从 .env 读取凭证与系统参数

.env 位于项目根目录，已加入 .gitignore，不纳入版本控制。
仓库内只保留 .env.example（占位符），真实凭证请填入本地 .env。
"""
import os
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env", override=False)


def _env(name: str, default: str = "") -> str:
    return os.getenv(name, default)


def _env_bool(name: str, default: bool = True) -> bool:
    return _env(name, "true" if default else "false").strip().lower() in {
        "1", "true", "yes", "on",
    }


# 企微 AI 智能机器人凭证
BOT_ID = _env("BOT_ID")
BOT_SECRET = _env("BOT_SECRET")

# 腾讯云 OCR 凭证（通用文字识别：识别图片中充值需求并登记入表）
TENCENT_OCR_ENABLED = _env_bool("TENCENT_OCR_ENABLED")
TENCENT_OCR_SECRET_ID = _env("TENCENT_OCR_SECRET_ID")
TENCENT_OCR_SECRET_KEY = _env("TENCENT_OCR_SECRET_KEY")
TENCENT_OCR_REGION = _env("TENCENT_OCR_REGION", "ap-shanghai")

# 数据存储路径
DB_PATH = _env("DB_PATH", "recharge_orders.db")

# 充值工单推送：识别到充值需求后生成 Excel 工单，推送到指定群，
# 充值运营根据工单前往第三方平台充值。
WORKORDER_DISPATCH_ENABLED = _env_bool("WORKORDER_DISPATCH_ENABLED")
WORKORDER_DISPATCH_CHATID = _env("WORKORDER_DISPATCH_CHATID")


def validate_credentials() -> None:
    """启动机器人前检查必需凭证，缺失时给出明确指引。"""
    missing: list[str] = []
    if not BOT_ID:
        missing.append("BOT_ID")
    if not BOT_SECRET:
        missing.append("BOT_SECRET")
    if TENCENT_OCR_ENABLED:
        if not TENCENT_OCR_SECRET_ID:
            missing.append("TENCENT_OCR_SECRET_ID")
        if not TENCENT_OCR_SECRET_KEY:
            missing.append("TENCENT_OCR_SECRET_KEY")
    if missing:
        raise RuntimeError(
            "缺少必需配置项: " + ", ".join(missing)
            + "。请复制 .env.example 为 .env 并填入真实值。"
        )
