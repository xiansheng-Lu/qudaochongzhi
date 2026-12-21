# -*- coding: utf-8 -*-
"""
腾讯云 OCR 封装 — 通用文字识别（GeneralBasicOCR）

用于从运营发来的截图中提取文字，再交给 recharge_detector 识别充值需求。
"""

from __future__ import annotations

import base64
import logging
from typing import Optional

from tencentcloud.common import credential
from tencentcloud.common.exception.tencent_cloud_sdk_exception import (
    TencentCloudSDKException,
)
from tencentcloud.common.profile.client_profile import ClientProfile
from tencentcloud.common.profile.http_profile import HttpProfile
from tencentcloud.ocr.v20181119 import models, ocr_client

import config

logger = logging.getLogger("recharge_bot.ocr")

# SDK 客户端是线程安全的，初始化一次即可
_client: Optional[ocr_client.OcrClient] = None

# OCR HTTP 请求超时（秒）。必须显式设置：默认值过长且此前为同步阻塞调用，
# 一旦网络异常会冻结整个异步事件循环。
_OCR_HTTP_TIMEOUT = 15


def _get_client() -> Optional[ocr_client.OcrClient]:
    """懒加载单例 OCR 客户端"""
    global _client
    if _client is not None:
        return _client
    if not config.TENCENT_OCR_ENABLED:
        logger.warning("腾讯云 OCR 未启用 (TENCENT_OCR_ENABLED=False)")
        return None
    try:
        cred = credential.Credential(
            config.TENCENT_OCR_SECRET_ID,
            config.TENCENT_OCR_SECRET_KEY,
        )
        http_profile = HttpProfile()
        http_profile.reqTimeout = _OCR_HTTP_TIMEOUT
        client_profile = ClientProfile()
        client_profile.httpProfile = http_profile
        _client = ocr_client.OcrClient(
            cred, config.TENCENT_OCR_REGION, client_profile
        )
        logger.info("腾讯云 OCR 客户端初始化成功 region=%s timeout=%ds", config.TENCENT_OCR_REGION, _OCR_HTTP_TIMEOUT)
    except Exception:
        logger.exception("腾讯云 OCR 客户端初始化失败")
    return _client


def recognize_image_bytes(image_bytes: bytes) -> Optional[str]:
    """
    把图片字节送给腾讯云通用文字识别，返回拼接后的整段文本。

    Args:
        image_bytes: 图片原始字节（PNG / JPG 等，腾讯云限制 ≤ 4MB）

    Returns:
        识别到的文本（按行用换行拼接），失败返回 None
    """
    client = _get_client()
    if client is None:
        return None

    try:
        req = models.GeneralAccurateOCRRequest()
        req.ImageBase64 = base64.b64encode(image_bytes).decode("ascii")
        resp = client.GeneralAccurateOCR(req)
    except TencentCloudSDKException as e:
        logger.error("腾讯云 OCR 调用失败: code=%s msg=%s", e.code, e.message)
        return None
    except Exception:
        logger.exception("腾讯云 OCR 调用异常")
        return None

    # 把每行 DetectedText 拼起来
    lines = [item.DetectedText for item in resp.TextDetections if item.DetectedText]
    text = "\n".join(lines).strip()
    logger.info("OCR 识别完成 %d 行 %d 字符", len(lines), len(text))
    logger.debug("OCR 原文:\n%s", text)
    return text if text else None


def recognize_image_file(file_path: str) -> Optional[str]:
    """从本地图片文件 OCR，封装便捷方法"""
    try:
        with open(file_path, "rb") as f:
            return recognize_image_bytes(f.read())
    except FileNotFoundError:
        logger.error("OCR 文件不存在: %s", file_path)
        return None
    except Exception:
        logger.exception("读取 OCR 图片文件失败")
        return None
