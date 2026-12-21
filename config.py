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


def _env_int(name: str, default: int) -> int:
    raw = _env(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    raw = _env(name, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


# 自研 IM 通道（RPA / 协议服务）：对端 HTTP 接口与本地回调地址
RPA_BASE_URL = _env("RPA_BASE_URL")
RPA_TOKEN = _env("RPA_TOKEN")
RPA_BOT_ACCOUNT_ID = _env("RPA_BOT_ACCOUNT_ID")
RPA_CALLBACK_HOST = _env("RPA_CALLBACK_HOST", "127.0.0.1")
RPA_CALLBACK_PORT = _env_int("RPA_CALLBACK_PORT", 18080)
RPA_CALLBACK_PATH = _env("RPA_CALLBACK_PATH", "/rpa/events")

# 群注册表（外部充值需求群 / 内部充值发布群 / 发送者白名单）
GROUP_REGISTRY_PATH = _env("GROUP_REGISTRY_PATH", str(BASE_DIR / "group_registry.json"))
# 充值发布群 ID；留空时取群注册表中启用的 purpose=publish_order 群
RPA_PUBLISH_GROUP_ID = _env("RPA_PUBLISH_GROUP_ID")

# 自建网关（im_gateway.py）监听地址：机器人通过 RPA_BASE_URL 指向它，模拟模式也用它
GATEWAY_HOST = _env("GATEWAY_HOST", "127.0.0.1")
GATEWAY_PORT = _env_int("GATEWAY_PORT", 19000)
# 网关底层通道：sim=内置模拟（默认，不接真实客户端）；ui=本机企微客户端 UI 自动化（wxwork_ui.py）
GATEWAY_TRANSPORT = _env("GATEWAY_TRANSPORT", "sim").strip().lower() or "sim"

# UI 通道参数（GATEWAY_TRANSPORT=ui 时生效）
# 轮询间隔秒；窗口画面无变化时跳过 OCR，不额外耗 CPU
WECOM_UI_POLL_INTERVAL = _env_float("WECOM_UI_POLL_INTERVAL", 3.0)
# 是否允许模拟键鼠（切换会话、粘贴、回车）。首次联调先用 false，只读不打扰桌面
WECOM_UI_ALLOW_INPUT = _env_bool("WECOM_UI_ALLOW_INPUT", False)
# 群里 @ 机器人时显示的名字（逗号分隔，如「渠道充值-小易」）；命中后写入 mention_ids
WECOM_UI_BOT_NAMES = _env("WECOM_UI_BOT_NAMES")
# 水印关键词（逗号分隔，兜底过滤 OCR 读到的斜向水印碎片）
WECOM_UI_WATERMARK_KEYWORDS = _env("WECOM_UI_WATERMARK_KEYWORDS")

# PC Hook 通道参数（GATEWAY_TRANSPORT=hook 时生效；Wecome-Work-Hook 本机服务）
# Wecome 工具的 Express 接口地址（设置→HTTP→监听端口，默认 8888）
WECOM_HOOK_API_BASE = _env("WECOM_HOOK_API_BASE", "http://127.0.0.1:8888")
# 当前企微实例的 HTTP 端口（Wecome 界面/接口调试预览里的 port，如 1273），发送接口必带
WECOM_HOOK_INSTANCE_PORT = _env_int("WECOM_HOOK_INSTANCE_PORT", 0)
# 本通道接收 Wecome 回调的本地监听地址（Wecome 设置→HTTP→回调地址填这里）
WECOM_HOOK_CALLBACK_HOST = _env("WECOM_HOOK_CALLBACK_HOST", "127.0.0.1")
WECOM_HOOK_CALLBACK_PORT = _env_int("WECOM_HOOK_CALLBACK_PORT", 19210)
WECOM_HOOK_CALLBACK_PATH = _env("WECOM_HOOK_CALLBACK_PATH", "/hook/events")
# 试用期单账号联调开关：true 时也接收"本账号自己发出"的消息（is_self_msg=1）。
# 只用于机器人号就是本人账号的试用场景；正式用独立小号后必须保持 false。
WECOM_HOOK_ACCEPT_SELF = _env_bool("WECOM_HOOK_ACCEPT_SELF", False)
# 试用期单账号模拟 @ 的开头文字（如填「小易」，自己发「小易 账户ID：…」即视同 @ 了机器人）。
# 正式使用独立小号时留空，靠真实的 @ 列表判定。
WECOM_HOOK_SELF_MENTION_PREFIX = _env("WECOM_HOOK_SELF_MENTION_PREFIX")
# 机器人账号在企微里的显示名（逗号分隔，如「小易」）。实测外部成员（个人微信）在外部群
# @ 机器人时回调 at_list 为空、只在正文里留下「@显示名 」前缀，此时按正文开头匹配该显示名
# 视同 @ 机器人并剥离前缀；不填则不做文本兜底匹配。
WECOM_HOOK_BOT_NAMES = _env("WECOM_HOOK_BOT_NAMES")

# 腾讯云 OCR 凭证（通用文字识别：识别打款截图与回执截图）
TENCENT_OCR_ENABLED = _env_bool("TENCENT_OCR_ENABLED")
TENCENT_OCR_SECRET_ID = _env("TENCENT_OCR_SECRET_ID")
TENCENT_OCR_SECRET_KEY = _env("TENCENT_OCR_SECRET_KEY")
TENCENT_OCR_REGION = _env("TENCENT_OCR_REGION", "ap-shanghai")

# 数据存储路径：Excel 台账是唯一正本（客户映射页也在同一工作簿内）
LEDGER_XLSX_PATH = _env("LEDGER_XLSX_PATH", str(BASE_DIR / "recharge_ledger.xlsx"))

# 企微智能表格（在线台账）工作表 Webhook；留空则不启用在线同步
SMARTSHEET_WEBHOOK_URL = _env("SMARTSHEET_WEBHOOK_URL")


def validate_credentials() -> None:
    """启动机器人前检查必需配置，缺失时给出明确指引。"""
    missing: list[str] = []
    if not RPA_BASE_URL:
        missing.append("RPA_BASE_URL")
    if not RPA_TOKEN:
        missing.append("RPA_TOKEN")
    if not RPA_BOT_ACCOUNT_ID:
        missing.append("RPA_BOT_ACCOUNT_ID")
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
