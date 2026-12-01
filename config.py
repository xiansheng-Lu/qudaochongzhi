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

# 充值工单推送：识别到充值需求后生成 Excel 工单，推送到指定群，
# 充值运营根据工单前往第三方平台充值。
WORKORDER_DISPATCH_ENABLED = True
WORKORDER_DISPATCH_CHATID = "wruqikCAAAWuivfjdvmT84dTZBP1a6dA"   # 目标运营群 chatid（机器人须已加入该群）
