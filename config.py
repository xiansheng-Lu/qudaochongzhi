# -*- coding: utf-8 -*-
"""
配置文件 — 企业微信 AI 机器人凭证及系统参数
"""

# 企微 AI 智能机器人凭证
BOT_ID = "aibCjnnCxUHOaZVzQddPK8E9qY-BxUDQ5Gw"
BOT_SECRET = "[REDACTED]"

# 腾讯云 OCR 凭证（通用文字识别：识别图片中充值需求并登记入表）
TENCENT_OCR_ENABLED = True
TENCENT_OCR_SECRET_ID = "[REDACTED]"
TENCENT_OCR_SECRET_KEY = "[REDACTED]"
TENCENT_OCR_REGION = "ap-shanghai"

# 数据存储路径
DB_PATH = "recharge_orders.db"
EVIDENCE_DIR = "evidence"

# 充值金额限制
MAX_RECHARGE_AMOUNT = 500000  # 最大 50 万
MIN_RECHARGE_AMOUNT = 1000    # 千川最低充值额（模拟值）

# 千川 API（占位，真实接入时替换）
# V1 使用模拟数据，不调用真实开放 API
MOCK_QIANCHUAN_ENABLED = True

# 超时提醒阈值
TIMEOUT_PENDING_MINUTES = 30    # 待确认超时
TIMEOUT_EXECUTING_MINUTES = 120 # 执行中超时

# 充值工单推送：识别到充值需求后生成 Excel 工单，推送到指定群，
# 充值运营根据工单前往第三方平台充值。
WORKORDER_DISPATCH_ENABLED = True
WORKORDER_DISPATCH_CHATID = "wruqikCAAAWuivfjdvmT84dTZBP1a6dA"   # 目标运营群 chatid（机器人须已加入该群）
