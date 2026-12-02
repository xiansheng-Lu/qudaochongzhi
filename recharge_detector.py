# -*- coding: utf-8 -*-
"""
充值需求识别器 —— 从群聊自然语言中识别充值意图并抽取字段

设计思路:
  1. 先用关键词做轻量快速过滤，避免对所有群消息跑重正则
  2. 命中关键词后，对平台、金额、账户、客户分别做正则/词典抽取
  3. 评分：字段齐全(>=3/4)且有金额 → 高置信度，直接登记；
           有充值关键词但缺核心字段 → 中置信度，忽略或追问；
           完全没充值关键词 → 不匹配

不依赖 #充值 指令，监听所有群消息，命中充值意图即触发登记。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional


# ========== 词典 ==========

# 充值相关关键词（命中即进入深度识别）
CHARGE_KEYWORDS: list[str] = [
    "充值", "加款", "加钱", "充钱", "补款", "打款",
    "续充", "续期", "续费", "加预算", "加额度", "加",
    "补", "充",
]

# "充" 的宽松匹配: 后面可跟空格+数字/k/w 或 ¥￥
_CHARGE_SUFFIX = re.compile(r"充\s*(?:[0-9¥￥kKwW仟千万]|$)")

# 明确表示非充值的排除词（命中即返回不匹配）
EXCLUDE_KEYWORDS: list[str] = [
    "充值成功", "已充值", "已加款", "查询充值", "充值单",
    "导出充值", "充值记录", "充值明细", "充值失败",
    "退款", "退款成功",
]

# 平台别名 → 内部编码（与 main.py PLATFORM_ALIASES 保持一致，这里独立一份避免循环依赖）
PLATFORM_ALIASES: dict[str, str] = {
    "千川": "dy_qianchuan", "抖音": "dy_qianchuan", "dy": "dy_qianchuan",
    "qianchuan": "dy_qianchuan", "抖加": "dy_qianchuan",
    "小红书": "xhs_ads", "聚光": "xhs_ads", "xhs": "xhs_ads",
}

# ========== 正则 ==========

# 金额: 支持 "5000"、"¥5,000"、"47,500.00"、"5k"/"5K"/"5w"/"5W"、"5仟"/"5万"
# 以及口语缩写 "2千5"(=2500)、"2万5"(=25000)
# 提取后统一转为 float 元
_PATTERN_CURRENCY = re.compile(r"[¥￥$]\s*(\d{1,3}(?:[,，]\d{3})+(?:\.\d+)?)")
_PATTERN_THOUSANDS = re.compile(
    r"(?<![\d,，.])(\d{1,3}(?:[,，]\d{3})+(?:\.\d+)?)"
)
# 口语缩写：数字 + 千/万 + 一个尾数，如 "2千5" "3万5"
_PATTERN_UNIT_TAIL = re.compile(
    r"(\d+(?:\.\d+)?)\s*([kKwW仟千万])\s*(\d)(?![\dA-Za-z])",
    re.IGNORECASE,
)
# 阿拉伯数字 + k/w/K/W/仟/千/万（千/万缩写）
# 用 (?![\dA-Za-z]) 而非 \b：避免"3千元""3千块"中"千"后跟中文时 \b 不成立
_PATTERN_UNIT = re.compile(
    r"(\d+(?:\.\d+)?)\s*([kKwW仟千万])(?![\dA-Za-z])",
    re.IGNORECASE,
)
# 纯数字金额：至少 3 位整数（>=100），排除 "01"/"02" 这类序号
_PATTERN_PLAIN = re.compile(
    r"(?<![\d,，.])(\d{3,}(?:\.\d+)?)(?![\d,，.kKwW仟千万])"
)
_AMOUNT_PATTERNS: list[re.Pattern] = [
    _PATTERN_CURRENCY,
    _PATTERN_THOUSANDS,
    _PATTERN_UNIT_TAIL,
    _PATTERN_UNIT,
    _PATTERN_PLAIN,
]

# 金额前面常跟的量词（帮助排除非金额数字，比如时间/ID/版本号）
_AMOUNT_PREFIX_HINTS: set[str] = {
    "充", "加", "补", "预算", "额度", "金额", "钱", "款", "预算", "打",
    "充值", "加款", "加钱", "补款", "充钱", "打款", "续充", "加预算",
}

# 金额后面常跟的单位词（进一步缩小匹配范围）
_AMOUNT_SUFFIX_HINTS: set[str] = {
    "元", "块", "圆", "rmb", "",
}

# 账户号: 明确标注 + 5-20 位数字（覆盖 "账户ID:" / "账户号:" / "账户:" 等写法）
_ACCOUNT_LABEL_PATTERN = re.compile(
    r"(?:账户(?:ID|id|号)?|账号(?:ID|id|号)?|account|广告账户|客户ID|客户id)\s*[：:\s#]*\s*(\d{5,20})",
    re.IGNORECASE,
)
# 独立 6-12 位纯数字串（不带标签），作为兜底候选
# 注意：不能用 \b，Python3 默认 Unicode 模式下中文属于 \w，
# 中文与数字之间不构成 \b，会导致"客户8888001充"里的账户号匹配不到。
_BARE_DIGITS_PATTERN = re.compile(r"(?<![\dA-Za-z])(\d{6,12})(?![\dA-Za-z])")


# ========== 结果对象 ==========

@dataclass
class RechargeIntent:
    """充值需求识别结果"""
    matched: bool = False
    confidence: float = 0.0  # 0-1

    platform: Optional[str] = None        # 内部编码 dy_qianchuan / xhs_ads
    platform_raw: Optional[str] = None    # 原始表述，如"千川"
    account_id: Optional[str] = None
    amount: Optional[float] = None
    customer_name: Optional[str] = None

    missing: list[str] = field(default_factory=list)  # 缺失的必填字段


# ========== 主识别函数 ==========

def has_charge_hint(text: str) -> bool:
    """只做关键词快筛：判断一条消息是否看起来像充值需求。

    供姓名自助登记等场景复用，避免把「充2千」这类消息当成姓名录入。
    """
    if not text or not text.strip():
        return False
    for excl in EXCLUDE_KEYWORDS:
        if excl in text:
            return False
    for kw in CHARGE_KEYWORDS:
        if kw == "充":
            if _CHARGE_SUFFIX.search(text):
                return True
        elif kw in text:
            return True
    return False


def detect(text: str) -> RechargeIntent:
    """
    从一条群聊消息中识别充值需求。

    设计原则:
      - 关键词快速过滤，90% 非充值消息在第一步就返回 matched=False，开销极小
      - 字段抽取各自独立，顺序不影响结果
      - 不完美匹配时宁可 matched=False 也不误识别（群聊不能乱登记）
    """
    if not text or not text.strip():
        return RechargeIntent(matched=False)

    # Step 0 + 1: 排除词优先 + 关键词快速过滤
    if not has_charge_hint(text):
        return RechargeIntent(matched=False)

    # Step 2: 抽取平台
    platform, platform_raw = _extract_platform(text)

    # Step 3: 抽取账户号（先于金额，因为金额抽取需要排除账户号位置）
    account_id = _extract_account(text)

    # Step 4: 抽取金额（传入已识别的账户号，排除其占据的数字位置）
    amount = _extract_amount(text, account_id)

    # Step 5: 抽取客户名（剩余片段）
    customer = _extract_customer(text, platform, account_id, amount)

    # Step 6: 置信度评分
    return _score(platform, platform_raw, account_id, amount, customer)


# ========== 各字段抽取 ==========

def _extract_platform(text: str) -> tuple[Optional[str], Optional[str]]:
    """从文本中识别平台"""
    for raw_name, code in PLATFORM_ALIASES.items():
        if raw_name in text:
            return code, raw_name
    return None, None


def _extract_amount(text: str, account_id: Optional[str] = None) -> Optional[float]:
    """
    抽取金额。
    有多笔金额时，取最可能为充值金额的那一个（前面紧挨着充值关键词的优先）。
    account_id: 已识别的账户号，用于排除其占据的数字位置，避免把账户号当成金额。
    """
    candidates: list[tuple[float, int]] = []  # (金额, 在原文本中的位置)

    # 账户号在文本中的起止位置集合（用于排除）
    account_spans: list[tuple[int, int]] = []
    if account_id:
        idx = text.find(account_id)
        while idx != -1:
            account_spans.append((idx, idx + len(account_id)))
            idx = text.find(account_id, idx + 1)

    def _overlaps_account(pos: int, length: int) -> bool:
        for s, e in account_spans:
            if pos < e and pos + length > s:
                return True
        return False

    # 有明确前缀量词的匹配
    label_positions: list[int] = []
    for hint in _AMOUNT_PREFIX_HINTS:
        idx = text.find(hint)
        while idx != -1:
            label_positions.append(idx + len(hint))
            idx = text.find(hint, idx + 1)

    for pat in _AMOUNT_PATTERNS:
        for m in pat.finditer(text):
            val, pos = _normalise_amount(m), m.start()
            if val is None:
                continue
            # 排除与账户号位置重叠的数字（账户号不是金额）
            if _overlaps_account(pos, m.end() - m.start()):
                continue
            # 纯数字候选额外防护：不在账户标签附近的 1000-100万 区间才纳入
            # （k/w 缩写、千分位、带 ¥ 的都直接纳入）
            if pat is _PATTERN_PLAIN and 1000 <= val < 1_000_000 and not _is_near_account_label(text, pos):
                candidates.append((val, pos))
            elif val > 0:
                candidates.append((val, pos))

    if not candidates:
        return None

    # 优先选紧跟充值量词的
    for val, pos in candidates:
        for label_pos in label_positions:
            if abs(pos - label_pos) <= 8:  # 8 个字符窗口
                return val

    # 否则选最大的金额（充值通常是群里数字中较大的那个）
    return max(candidates, key=lambda x: x[0])[0]


def _normalise_amount(match: re.Match) -> Optional[float]:
    """把正则匹配结果归一化为 float"""
    groups = match.groups()
    # 带千分位或 ¥ 的: groups[0] 是数字字符串
    if len(groups) == 1 and "," in (groups[0] or ""):
        try:
            return float(re.sub(r"[¥￥$,，\s]", "", groups[0]))
        except ValueError:
            return None
    # 口语缩写: groups[0] 数字 + groups[1] 单位 + groups[2] 尾数
    # "2千5" -> 2000 + 5*100 = 2500；"2万5" -> 20000 + 5*1000 = 25000
    if len(groups) == 3 and groups[1] is not None and groups[2] is not None:
        try:
            num = float(groups[0])
            unit = groups[1].lower()
            tail = float(groups[2])
            if unit in ("k", "仟", "千"):
                base = 1_000
            elif unit in ("w", "万"):
                base = 10_000
            else:
                return None
            return num * base + tail * base / 10
        except (ValueError, TypeError):
            return None
    # k/w 缩写: groups[0] 数字 + groups[1] 单位
    if len(groups) == 2 and groups[1] is not None:
        try:
            num = float(groups[0])
            unit = groups[1].lower()
            if unit in ("k", "仟", "千"):
                return num * 1_000
            if unit in ("w", "万"):
                return num * 10_000
        except (ValueError, TypeError):
            return None
    # 纯数字
    try:
        val = float(groups[0])
        return val if val > 0 else None
    except (ValueError, TypeError):
        return None


def _is_near_account_label(text: str, pos: int) -> bool:
    """判断 pos 位置附近是否有账户标签，避免金额正则把账户号当成金额"""
    window_start = max(0, pos - 15)
    window = text[window_start:pos]
    return bool(_ACCOUNT_LABEL_PATTERN.search(window))


def _extract_account(text: str) -> Optional[str]:
    """抽取账户号。带标签优先（账户ID:/账户号:），没标签时取最长裸数字兜底。"""
    # 优先匹配带标签的: 账户:1234567 / 账户ID:1234567 / 账户号:1234567
    m = _ACCOUNT_LABEL_PATTERN.search(text)
    if m:
        return m.group(1)

    # 候选裸数字（6-12 位，兜底）
    candidates: list[tuple[str, int]] = []
    for m in _BARE_DIGITS_PATTERN.finditer(text):
        candidates.append((m.group(1), m.start()))

    if not candidates:
        return None

    # 最长的候选数字大概率是账户号（账户号通常 8-12 位，金额一般小于 1000 或有千分位）
    candidates.sort(key=lambda x: len(x[0]), reverse=True)
    return candidates[0][0]


def _extract_customer(
    text: str,
    platform: Optional[str],
    account_id: Optional[str],
    amount: Optional[float],
) -> Optional[str]:
    """
    抽取客户名。
    策略: 把已识别元素从原文中剔除，剩下的非数字非关键词片段拼起来。
    客户名在群聊里常跟 "给"、"给XX"、"给客户XX"、"XX广告" 这种前缀。
    """
    remain = text

    # 去掉已识别的关键词
    for kw in CHARGE_KEYWORDS:
        remain = remain.replace(kw, " ")

    # 去掉平台名
    for raw_name in PLATFORM_ALIASES:
        remain = remain.replace(raw_name, " ")

    # 去掉账户号
    if account_id:
        remain = remain.replace(account_id, " ")

    # 去掉金额文本（简单处理）
    if amount is not None:
        # 尝试去掉不同格式的金额
        for fmt in (f"{amount:.0f}", f"{amount:.2f}", f"{amount:,.0f}", f"{amount:,.2f}"):
            remain = remain.replace(fmt, " ")
        # 去掉金额+单位
        if amount >= 1000:
            k_val = amount / 1000
            remain = remain.replace(f"{k_val:g}k", " ").replace(f"{k_val:g}K", " ")
        if amount >= 10_000:
            w_val = amount / 10_000
            remain = remain.replace(f"{w_val:g}w", " ").replace(f"{w_val:g}W", " ")
        # 去掉口语金额写法（"2千5" / "3千" / "5万"），避免被当成客户名
        remain = re.sub(r"\d+(?:\.\d+)?\s*[kKwW仟千万](?:\s*\d)?", " ", remain)

    # 去掉标签词。注意「客户」只在作为前缀标签时剥离：
    # 「给客户张三」→「张三」，但「给测试客户」中的「客户」属于名称的一部分，要保留。
    for label in ("账户", "账号", "account", "给", "补", "预算", "额度"):
        remain = remain.replace(label, " ")
    remain = re.sub(r"(?<![\u4e00-\u9fa5A-Za-z0-9])客户", " ", remain)

    # 去掉标点
    remain = re.sub(r"[^\u4e00-\u9fa5A-Za-z0-9\s]", " ", remain)

    # 合并空格后取最长的中文/英文片段
    tokens = [t.strip() for t in re.split(r"\s+", remain) if t.strip() and len(t.strip()) >= 2]
    if not tokens:
        return None

    # 排序：纯中文优先、更长优先
    def _score_token(tok: str) -> int:
        cn = sum(1 for c in tok if "\u4e00" <= c <= "\u9fa5")
        return cn * 10 + len(tok)

    tokens.sort(key=_score_token, reverse=True)
    return tokens[0] if tokens else None


def _score(
    platform: Optional[str],
    platform_raw: Optional[str],
    account_id: Optional[str],
    amount: Optional[float],
    customer: Optional[str],
) -> RechargeIntent:
    """
    根据抽取结果计算置信度。

    规则（宁可漏登不要误登）:
      - 必须有金额 + 至少一个（平台 或 账户号）才算高置信度
      - 仅有关键词命中但没金额 → 中置信度，不自动登记（避免群里说"明天要给XX充"这种计划也被登记）
    """
    missing: list[str] = []
    if not platform:
        missing.append("平台")
    if not account_id:
        missing.append("账户")
    if not amount:
        missing.append("金额")
    if not customer:
        missing.append("客户")

    filled = 4 - len(missing)

    if amount and (platform or account_id):
        # 高置信度: 有金额 + 有平台或账户 → 认为确实是充值
        confidence = 0.8 + 0.05 * filled
        return RechargeIntent(
            matched=True,
            confidence=min(confidence, 0.98),
            platform=platform,
            platform_raw=platform_raw,
            account_id=account_id,
            amount=amount,
            customer_name=customer,
            missing=missing,
        )

    if amount and not platform and not account_id:
        # 只有金额，没有任何平台/账户标识 → 中等置信度，不自动登记
        return RechargeIntent(
            matched=False,
            confidence=0.45,
            amount=amount,
            missing=["平台", "账户"],
        )

    # 完全不像充值需求
    return RechargeIntent(matched=False, confidence=0.0)
