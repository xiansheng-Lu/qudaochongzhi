# -*- coding: utf-8 -*-
"""
模板卡片构造函数 — 企微 aibot 长连接 template_card 消息体生成

依据官方 aibot-node-sdk 可用示例与文档 path/101463：
- button_interaction: button_list 位于卡片顶层（非 button_selection 嵌套）
- text_notice: 明细字段为 keyname/value
- multiple_interaction: 下拉项使用 question_key/title，select_list 顶层
"""
from typing import Any


# 状态码到中文文案的统一映射（卡片与文本回复共用）
STATUS_TEXT = {
    "pending": "待确认",
    "confirmed": "已确认",
    "executing": "执行中",
    "completed": "已完成",
    "failed": "执行失败",
    "cancelled": "已取消",
}

PLATFORM_TEXT = {
    "dy_qianchuan": "抖音千川",
    "xhs_ads": "小红书聚光",
}


# ========== 按钮交互型卡片 ==========

def button_card(
    title: str,
    desc: str,
    buttons: list[dict[str, Any]],
    task_id: str = "",
    content_lines: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    """
    按钮交互型卡片（aibot 长连接结构：button_list 位于卡片顶层，最多 4 个按钮）。

    依据官方 aibot-node-sdk 可用示例，按钮项为 {"text": ..., "key": ...}。
    注意：与自建应用 message/send 的 button_selection 嵌套结构不同，
    aibot 长连接里 button_list 必须在顶层，嵌套会报 40016 invalid button size。

    buttons 每项: {"text": "按钮文字", "key": "回调key"}
    content_lines: 可选的明细行 [{"label": "客户", "value": "XX广告"}]
    """
    card: dict[str, Any] = {
        "card_type": "button_interaction",
        "task_id": task_id,
        "main_title": {
            "title": title,
            "desc": desc,
        },
        "button_list": [
            {"text": b["text"], "key": b["key"]}
            for b in buttons
        ],
    }
    if content_lines:
        card["horizontal_content_list"] = [
            {"keyname": line["label"], "value": line["value"]}
            for line in content_lines
        ]
    return card


# ========== 文本通知型卡片 ==========

def notice_card(
    title: str,
    desc: str,
    content_lines: list[dict[str, str]] | None = None,
    task_id: str = "",
) -> dict[str, Any]:
    """
    文本通知型卡片 — 纯展示，无按钮。
    content_lines 每项: {"label": "客户", "value": "XX广告"}
    """
    card: dict[str, Any] = {
        "card_type": "text_notice",
        "task_id": task_id,
        "main_title": {
            "title": title,
            "desc": desc,
        },
    }
    if content_lines:
        card["horizontal_content_list"] = [
            {"keyname": line["label"], "value": line["value"]}
            for line in content_lines
        ]
    return card


# ========== 多项选择型卡片 ==========

def select_card(
    title: str,
    desc: str,
    selectors: list[dict[str, Any]],
    submit_text: str = "提交",
    task_id: str = "",
) -> dict[str, Any]:
    """
    多项选择型卡片（官方结构：select_list，最多 3 个下拉选择器）。

    selectors 每项:
    {
        "question_key": "platform",
        "title": "选择平台",
        "option_list": [{"id": "dy_qianchuan", "text": "抖音千川"}, ...]
    }
    """
    return {
        "card_type": "multiple_interaction",
        "task_id": task_id,
        "main_title": {
            "title": title,
            "desc": desc,
        },
        "select_list": [
            {
                "question_key": s["question_key"],
                "title": s["title"],
                "option_list": [
                    {"id": opt["id"], "text": opt["text"]}
                    for opt in s["option_list"]
                ],
            }
            for s in selectors
        ],
        "submit_button": {"text": submit_text, "key": "submit_select"},
    }


# ========== 充值单详情卡 ==========

def order_detail_card(order: dict[str, Any]) -> dict[str, Any]:
    """生成充值单详情展示卡（text_notice）"""
    status_text = STATUS_TEXT.get(order["status"], order["status"])
    platform_text = PLATFORM_TEXT.get(order["platform"], order["platform"])

    lines = [
        {"label": "编号", "value": order["order_id"]},
        {"label": "状态", "value": status_text},
        {"label": "客户", "value": order["customer_name"]},
        {"label": "平台", "value": platform_text},
        {"label": "账户ID", "value": str(order["account_id"])},
        {"label": "充值金额", "value": f"¥{order['recharge_amount']:,.2f}"},
    ]
    if order.get("balance_before") is not None:
        lines.append({"label": "充值前余额", "value": f"¥{order['balance_before']:,.2f}"})
    if order.get("evidence_path"):
        lines.append({"label": "凭证", "value": "已上传归档"})
    lines.append({"label": "发起人", "value": order.get("requester", "")})
    lines.append({"label": "创建时间", "value": order["created_at"]})

    return notice_card(
        title=f"充值单 {order['order_id']}",
        desc="查询结果",
        content_lines=lines,
        task_id=order["order_id"],
    )


def order_detail_markdown(order: dict[str, Any]) -> str:
    """
    充值单详情的 markdown 文本版。

    事件帧（按钮点击）上既不能被动 reply 卡片（846605），也不能主动推送卡片（42045），
    因此「查看详情」按钮只能推送 markdown 文本。字段与 order_detail_card 保持一致。
    """
    status_text = STATUS_TEXT.get(order["status"], order["status"])
    platform_text = PLATFORM_TEXT.get(order["platform"], order["platform"])
    lines = [
        f"> **充值单 {order['order_id']}**",
        f"> 状态：`{status_text}`",
        f"> 客户：{order['customer_name']}",
        f"> 平台：{platform_text}",
        f"> 账户ID：{order['account_id']}",
        f"> 充值金额：**¥{order['recharge_amount']:,.2f}**",
    ]
    if order.get("balance_before") is not None:
        lines.append(f"> 充值前余额：¥{order['balance_before']:,.2f}")
    if order.get("evidence_path"):
        lines.append("> 凭证：已上传归档")
    if order.get("fail_reason"):
        lines.append(f"> 失败原因：{order['fail_reason']}")
    lines.append(f"> 发起人：{order.get('requester', '')}")
    lines.append(f"> 创建时间：{order['created_at']}")
    return "\n".join(lines)


# ========== 充值信息确认卡（含按钮） ==========

def confirm_order_card(
    order_id: str,
    customer: str,
    platform: str,
    account_id: str,
    amount: float,
    balance: float | None,
    task_id: str,
) -> dict[str, Any]:
    """充值信息确认卡（button_interaction，明细 + 3 个按钮）"""
    platform_text = PLATFORM_TEXT.get(platform, platform)

    lines = [
        {"label": "客户", "value": customer},
        {"label": "平台", "value": platform_text},
        {"label": "账户ID", "value": account_id},
        {"label": "充值金额", "value": f"¥{amount:,.2f}"},
    ]
    if balance is not None:
        lines.append({"label": "当前余额", "value": f"¥{balance:,.2f}"})
        lines.append({"label": "充值后预计", "value": f"¥{balance + amount:,.2f}"})

    return button_card(
        title="请确认充值信息",
        desc=f"预分配编号 {order_id}，确认后正式创建",
        buttons=[
            {"text": "确认创建", "key": "btn_confirm", "style": 1},
            {"text": "修改信息", "key": "btn_modify", "style": 2},
            {"text": "取消", "key": "btn_cancel", "style": 2},
        ],
        task_id=task_id,
        content_lines=lines,
    )


# ========== 自然语言/OCR 预登记确认卡（方案 A：识别后先确认，再入表） ==========

def preconfirm_card(
    customer: str,
    platform: str,
    account_id: str,
    amount: float,
    task_id: str,
) -> dict[str, Any]:
    """
    自然语言/OCR 识别到充值需求后的预登记确认卡（button_interaction）。
    展示识别到的 4 个字段，用户可逐字段修正（金额/账户）或整体确认/取消。
    aibot 不支持表单输入卡片，字段修正通过"按钮追问 + 用户下一条文本"实现。
    button_list 最多 4 个按钮，故只开放最易错的两个数字字段（金额/账户）修正。
    """
    platform_text = PLATFORM_TEXT.get(platform, platform) if platform else "(待补充)"
    lines = [
        {"label": "客户", "value": customer or "(待补充)"},
        {"label": "平台", "value": platform_text},
        {"label": "账户ID", "value": account_id or "(待补充)"},
        {"label": "充值金额", "value": f"¥{amount:,.2f}" if amount else "(待补充)"},
    ]
    return button_card(
        title="识别到充值需求",
        desc="自动识别结果如下，确认无误请登记；金额或账户有误可点对应按钮修正",
        buttons=[
            {"text": "确认登记", "key": f"pc_confirm:{task_id}", "style": 1},
            {"text": "金额不对", "key": f"pc_fix_amount:{task_id}", "style": 2},
            {"text": "账户不对", "key": f"pc_fix_account:{task_id}", "style": 2},
            {"text": "取消", "key": f"pc_cancel:{task_id}", "style": 2},
        ],
        task_id=task_id,
        content_lines=lines,
    )


# ========== 确认后的回执卡（用于 update_template_card 替换原卡，防重复点击） ==========

def confirmed_receipt_card(task_id: str, order_id: str) -> dict[str, Any]:
    """按钮点击后用于替换原确认卡的纯展示卡"""
    return notice_card(
        title="充值信息已确认",
        desc=f"充值单 {order_id} 已创建，请查看下方操作指引",
        content_lines=[{"label": "编号", "value": order_id}],
        task_id=task_id,
    )


# ========== 平台操作指引卡 ==========

def guide_card(order_id: str, platform: str, account_id: str, amount: float) -> dict[str, Any]:
    """平台操作指引卡（text_notice）"""
    if platform == "dy_qianchuan":
        desc = (
            "千川充值操作指引\n\n"
            f"要充值的账户：{account_id}\n"
            f"充值金额：¥{amount:,.2f}\n\n"
            "操作步骤：\n"
            "1. 登录千川广告后台\n"
            "2. 左侧菜单 → 财务中心 → 账户充值\n"
            f"3. 确认充值账户 = {account_id}\n"
            f"4. 输入充值金额 = {amount:,.0f}\n"
            "5. 选择支付方式完成支付\n"
            "6. 支付成功后截图，在单聊里把截图发给我（群聊图片无法自动识别）"
        )
    else:
        desc = (
            "小红书聚光充值指引（占位）\n\n"
            f"账户：{account_id}\n金额：¥{amount:,.2f}\n"
            "请在聚光平台完成充值后，在单聊里把截图发给我"
        )

    return notice_card(
        title=f"充值单 {order_id} 操作指引",
        desc=desc,
        task_id=order_id,
    )


# ========== 执行阶段操作卡 ==========

def execute_action_card(order_id: str) -> dict[str, Any]:
    """指引之后的操作按钮卡"""
    return button_card(
        title=f"充值单 {order_id} 待执行",
        desc="请按上方指引在平台完成充值，然后点击按钮更新状态",
        buttons=[
            {"text": "开始执行充值", "key": f"exec_start_{order_id}", "style": 1},
            {"text": "取消充值单", "key": f"exec_cancel_{order_id}", "style": 2},
        ],
        task_id=f"exec_{order_id}",
    )


# ========== 执行中回执卡 ==========

def executing_receipt_card(task_id: str, order_id: str) -> dict[str, Any]:
    """点击开始执行后替换原操作卡"""
    return notice_card(
        title="充值单进入执行中",
        desc=f"充值单 {order_id} 状态：执行中。完成充值后请在群里发送截图",
        content_lines=[{"label": "编号", "value": order_id}],
        task_id=task_id,
    )


# ========== 客户通知模板卡 ==========

def notify_template_card(order: dict[str, Any]) -> dict[str, Any]:
    """充值完成后的客户通知模板卡（按钮卡，可复制模板/查详情）"""
    return button_card(
        title=f"充值单 {order['order_id']} 已完成",
        desc="凭证已归档。点击下方按钮获取客户通知模板",
        buttons=[
            {"text": "复制客户通知模板", "key": "btn_copy_template", "style": 1},
            {"text": "查询充值单详情", "key": "btn_query_detail", "style": 2},
        ],
        task_id=order["order_id"],
    )


# ========== 待核对卡（状态流转：pending） ==========

def pending_review_card(order: dict[str, Any], task_id: str) -> dict[str, Any]:
    """
    待核对卡（button_interaction）—— 入表后原地替换预登记确认卡。

    业务核对识别结果无误后点「核对通过」推进到 confirmed；有误点「取消订单」作废。
    与预登记确认卡同为 button_interaction，card_type 一致，故可被 update_template_card
    原地替换（若换成 text_notice 会报 42045 card_action Missing）。
    task_id 必须与被替换的原卡 task_id 一致。
    按钮 key 用 order_id 编码，后续回调通过 order_id 查单，不依赖已丢弃的 pending 记录。
    """
    platform_text = PLATFORM_TEXT.get(order["platform"], order["platform"])
    lines = [
        {"label": "编号", "value": order["order_id"]},
        {"label": "客户", "value": order["customer_name"]},
        {"label": "平台", "value": platform_text},
        {"label": "账户ID", "value": str(order["account_id"])},
        {"label": "充值金额", "value": f"¥{order['recharge_amount']:,.2f}"},
    ]
    return button_card(
        title="充值单已登记，待业务核对",
        desc="请核对以上信息，无误后点「核对通过」进入充值流程",
        buttons=[
            {"text": "核对通过", "key": f"pr_approve:{order['order_id']}", "style": 1},
            {"text": "取消订单", "key": f"pr_cancel:{order['order_id']}", "style": 2},
        ],
        task_id=task_id,
        content_lines=lines,
    )


# ========== 待充值卡（状态流转：confirmed） ==========

def confirmed_recharge_card(order: dict[str, Any], task_id: str) -> dict[str, Any]:
    """
    待充值卡（button_interaction）—— 待核对卡点「核对通过」后原地替换。

    业务已确认信息无误，下一步去第三方平台充值。点「开始充值」推进到 executing；
    点「取消订单」作废。与待核对卡同为 button_interaction，可被 update_template_card 原地替换。
    task_id 必须与被替换的原卡 task_id 一致；按钮 key 携带 order_id 供回调查单。
    """
    platform_text = PLATFORM_TEXT.get(order["platform"], order["platform"])
    lines = [
        {"label": "编号", "value": order["order_id"]},
        {"label": "客户", "value": order["customer_name"]},
        {"label": "平台", "value": platform_text},
        {"label": "账户ID", "value": str(order["account_id"])},
        {"label": "充值金额", "value": f"¥{order['recharge_amount']:,.2f}"},
    ]
    return button_card(
        title="信息已确认，请前往平台充值",
        desc=f"请在{platform_text}后台为账户 {order['account_id']} 充值 ¥{order['recharge_amount']:,.0f}，完成后点「开始充值」登记执行",
        buttons=[
            {"text": "开始充值", "key": f"cr_start:{order['order_id']}", "style": 1},
            {"text": "取消订单", "key": f"cr_cancel:{order['order_id']}", "style": 2},
        ],
        task_id=task_id,
        content_lines=lines,
    )


# ========== 已取消卡（状态流转：cancelled，纯展示） ==========

def cancelled_card(order: dict[str, Any], task_id: str) -> dict[str, Any]:
    """
    已取消卡（button_interaction）—— 任意阶段点「取消订单」后原地替换为纯展示。

    保持 button_interaction 类型以满足 update_template_card 的 card_type 一致要求；
    仅保留一个「查看详情」按钮。task_id 与原卡一致。
    """
    return button_card(
        title=f"充值单 {order['order_id']} 已取消",
        desc="该充值单已作废，不会再执行充值。",
        buttons=[
            {"text": "查看详情", "key": f"detail:{order['order_id']}", "style": 2},
        ],
        task_id=task_id,
        content_lines=[{"label": "编号", "value": order["order_id"]}],
    )


# ========== 充值中卡（状态流转：executing，等待回执截图） ==========

def executing_card(order: dict[str, Any], task_id: str) -> dict[str, Any]:
    """
    充值中卡（button_interaction）—— 待充值卡点「开始充值」后原地替换。

    业务已在第三方平台发起充值，等待回执。完成后在群里 @机器人 或单聊发充值成功截图，
    系统自动归档凭证并流转到 completed。保持 button_interaction 类型以满足 update 要求。
    """
    platform_text = PLATFORM_TEXT.get(order["platform"], order["platform"])
    lines = [
        {"label": "编号", "value": order["order_id"]},
        {"label": "平台", "value": platform_text},
        {"label": "账户ID", "value": str(order["account_id"])},
        {"label": "充值金额", "value": f"¥{order['recharge_amount']:,.2f}"},
    ]
    return button_card(
        title="充值执行中，等待回执",
        desc=f"请在{platform_text}完成充值后，在群里 @机器人 或单聊发送充值成功截图，系统将自动归档并完成登记",
        buttons=[
            {"text": "查看详情", "key": f"detail:{order['order_id']}", "style": 2},
        ],
        task_id=task_id,
        content_lines=lines,
    )
