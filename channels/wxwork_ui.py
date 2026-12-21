# -*- coding: utf-8 -*-
"""企微 Windows 客户端轻量 UI 自动化原语：窗口定位、截图、本地 OCR、聊天解析、键鼠输入。

思路借鉴 MIT 开源项目 Wecom-UI-Automation：窗口截图 + OCR 解析聊天区 + 剪贴板输入。
实测企业微信 5.0.16.6016 的界面由 WXWorkWeb（Chromium）独立渲染，主窗口 UIA 树只有标题栏，
开源 PC Hook 适配版本停在 5.0.3.6005，因此这里走不依赖注入与客户端版本的截图 + OCR 路线。

只读能力（截图、OCR、解析）不抢占焦点：PrintWindow 在窗口最小化时也能取到画面。
输入原语（切换会话、粘贴、回车）会抢占焦点，由调用方（ui_transport）按开关决定是否执行。
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import hashlib
import re
import sys
import time
from dataclasses import dataclass
from typing import Any, Iterable, Sequence

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

PW_RENDERFULLCONTENT = 2
SW_SHOW = 5
SW_RESTORE = 9
VK_CONTROL = 0x11
VK_MENU = 0x12
VK_RETURN = 0x0D
VK_A = 0x41
VK_F = 0x46
VK_V = 0x56
KEYEVENTF_KEYUP = 0x0002
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002

# 布局默认值（窗口未最大化、1235x740 实测）：左侧导航 ~60px + 会话列表 ~250px
CHAT_LEFT_DEFAULT = 310
HEADER_HEIGHT_DEFAULT = 60
# 输入框在聊天面板底部，消息区只读到 input_top 之前
INPUT_AREA_HEIGHT_DEFAULT = 150
# 搜索框中心（相对窗口宽高比例）
SEARCH_BOX_X_RATIO = 0.13
SEARCH_BOX_Y_RATIO = 0.048
# 输入框点击位置：聊天面板水平中心、距窗口底边像素
INPUT_BOX_BOTTOM_OFFSET = 70

_TIME_RE = re.compile(
    r"^("
    r"\d{1,2}:\d{2}"
    r"|昨天.*|前天.*|今天.*"
    r"|星期[一二三四五六日天].*|周[一二三四五六日天].*"
    r"|\d{2,4}[-/年]\d{1,2}[-/月]\d{1,2}日?.*"
    r"|\d{1,2}月\d{1,2}日.*"
    r"|上午.*|下午.*|凌晨.*|晚上.*"
    r")$"
)

_NUMBER_SUFFIX_RE = re.compile(r"[\s(（]\d{1,4}[)）]$")


# ---------------------------------------------------------------------------
# 窗口定位与截图
# ---------------------------------------------------------------------------

def enable_dpi_awareness() -> None:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


@dataclass
class WecomWindow:
    hwnd: int
    left: int
    top: int
    width: int
    height: int
    iconic: bool = False

    @property
    def right(self) -> int:
        return self.left + self.width

    @property
    def bottom(self) -> int:
        return self.top + self.height


def find_main_window() -> WecomWindow | None:
    """找到企业微信主窗口（可见的 WeWorkWindow，标题含「企业微信」或 WeCom）。"""
    user32 = ctypes.windll.user32
    result: list[WecomWindow] = []
    proc_type = ctypes.WINFUNCTYPE(ctypes.c_bool, wt.HWND, wt.LPARAM)

    def _cb(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        title = buf.value or ""
        if "企业微信" not in title and "WeCom" not in title:
            return True
        cls = ctypes.create_unicode_buffer(128)
        user32.GetClassNameW(hwnd, cls, 128)
        if cls.value != "WeWorkWindow":
            return True
        rect = wt.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(rect))
        width = rect.right - rect.left
        height = rect.bottom - rect.top
        if width < 600 or height < 400:
            return True
        result.append(WecomWindow(
            hwnd=int(hwnd),
            left=int(rect.left),
            top=int(rect.top),
            width=int(width),
            height=int(height),
            iconic=bool(user32.IsIconic(hwnd)),
        ))
        return True

    user32.EnumWindows(proc_type(_cb), 0)
    if not result:
        return None
    result.sort(key=lambda w: w.width * w.height, reverse=True)
    return result[0]


def capture_window(win: WecomWindow):
    """PrintWindow 截取窗口画面（最小化时同样可用），返回 PIL.Image（RGB）。"""
    from PIL import Image

    user32 = ctypes.windll.user32
    gdi32 = ctypes.windll.gdi32
    width, height = int(win.width), int(win.height)
    if width <= 0 or height <= 0:
        raise ValueError("窗口尺寸无效")

    hwnd_dc = user32.GetWindowDC(wt.HWND(win.hwnd))
    if not hwnd_dc:
        raise RuntimeError("GetWindowDC 失败")
    mem_dc = gdi32.CreateCompatibleDC(hwnd_dc)
    bmp = gdi32.CreateCompatibleBitmap(hwnd_dc, width, height)
    gdi32.SelectObject(mem_dc, bmp)
    try:
        ok = user32.PrintWindow(wt.HWND(win.hwnd), mem_dc, PW_RENDERFULLCONTENT)
        if not ok:
            raise RuntimeError("PrintWindow 失败")

        class _BMI(ctypes.Structure):
            _fields_ = [
                ("biSize", wt.DWORD), ("biWidth", wt.LONG), ("biHeight", wt.LONG),
                ("biPlanes", wt.WORD), ("biBitCount", wt.WORD), ("biCompression", wt.DWORD),
                ("biSizeImage", wt.DWORD), ("biXPelsPerMeter", wt.LONG),
                ("biYPelsPerMeter", wt.LONG), ("biClrUsed", wt.DWORD),
                ("biClrImportant", wt.DWORD),
            ]

        header = _BMI()
        header.biSize = ctypes.sizeof(_BMI)
        header.biWidth = width
        header.biHeight = -height  # top-down
        header.biPlanes = 1
        header.biBitCount = 32
        header.biCompression = 0
        buf = ctypes.create_string_buffer(width * height * 4)
        gdi32.GetDIBits(mem_dc, bmp, 0, height, buf, ctypes.byref(header), 0)
        return Image.frombuffer("RGBA", (width, height), buf, "raw", "BGRA", 0, 1).convert("RGB")
    finally:
        gdi32.DeleteObject(bmp)
        gdi32.DeleteDC(mem_dc)
        user32.ReleaseDC(wt.HWND(win.hwnd), hwnd_dc)


# ---------------------------------------------------------------------------
# OCR（本地 RapidOCR，无云调用）
# ---------------------------------------------------------------------------

@dataclass
class OcrLine:
    text: str
    x0: float
    y0: float
    x1: float
    y1: float
    score: float

    @property
    def height(self) -> float:
        return self.y1 - self.y0

    @property
    def width(self) -> float:
        return self.x1 - self.x0

    @property
    def center_x(self) -> float:
        return (self.x0 + self.x1) / 2

    @property
    def center_y(self) -> float:
        return (self.y0 + self.y1) / 2


_ocr_engine: Any = None


def _get_ocr_engine():
    global _ocr_engine
    if _ocr_engine is None:
        try:
            from rapidocr_onnxruntime import RapidOCR
        except ImportError as exc:  # pragma: no cover - 依赖缺失时给出明确指引
            raise RuntimeError(
                "缺少本地 OCR 依赖 rapidocr_onnxruntime，请执行: pip install rapidocr_onnxruntime"
            ) from exc
        _ocr_engine = RapidOCR()
    return _ocr_engine


def ocr_image(image, offset_x: float = 0.0, offset_y: float = 0.0) -> list[OcrLine]:
    """对 PIL.Image 做本地 OCR，返回带窗口坐标的文本行列表。"""
    import numpy as np

    engine = _get_ocr_engine()
    array = np.array(image.convert("RGB"))[:, :, ::-1]  # RGB -> BGR
    raw, _elapse = engine(array)
    lines: list[OcrLine] = []
    for item in raw or []:
        box, text, score = item[0], item[1], item[2]
        try:
            xs = [float(point[0]) for point in box]
            ys = [float(point[1]) for point in box]
        except (TypeError, ValueError, IndexError):
            continue
        lines.append(OcrLine(
            text=str(text or "").strip(),
            x0=min(xs) + offset_x,
            y0=min(ys) + offset_y,
            x1=max(xs) + offset_x,
            y1=max(ys) + offset_y,
            score=float(score or 0.0),
        ))
    return [line for line in lines if line.text]


# ---------------------------------------------------------------------------
# 布局与噪声过滤
# ---------------------------------------------------------------------------

@dataclass
class UiLayout:
    width: int
    height: int
    chat_left: int = CHAT_LEFT_DEFAULT
    header_height: int = HEADER_HEIGHT_DEFAULT
    input_top: int = 0

    @classmethod
    def infer(cls, width: int, height: int) -> "UiLayout":
        chat_left = CHAT_LEFT_DEFAULT if width >= 900 else int(width * 0.25)
        chat_left = min(chat_left, int(width * 0.4))
        header = HEADER_HEIGHT_DEFAULT if height >= 500 else int(height * 0.09)
        input_top = max(header + 100, height - INPUT_AREA_HEIGHT_DEFAULT)
        return cls(width=int(width), height=int(height), chat_left=chat_left,
                   header_height=header, input_top=input_top)

    @property
    def chat_right(self) -> int:
        return self.width - 4

    @property
    def chat_width(self) -> int:
        return self.chat_right - self.chat_left

    def roi(self) -> tuple[int, int, int, int]:
        """OCR 裁切区域：聊天面板（含标题栏），不含输入区。"""
        return (self.chat_left, 0, self.chat_right, self.input_top)


def filter_noise(
    lines: Sequence[OcrLine],
    watermark_keywords: Iterable[str] = (),
    min_score: float = 0.5,
) -> list[OcrLine]:
    """过滤水印与低置信度行。

    水印是斜向大字，OCR 框高度通常是正文的 2 倍以上；正文高度取低分位数估计，
    避免水印行数多时把中位数抬高；残留碎片再用关键词兜底。
    """
    heights = sorted(line.height for line in lines if line.height > 0)
    body_h = heights[len(heights) // 5] if heights else 20.0
    tall_limit = max(30.0, body_h * 1.8)
    keywords = [k.strip().lower() for k in watermark_keywords if str(k).strip()]
    result: list[OcrLine] = []
    for line in lines:
        if line.score < min_score:
            continue
        if line.height > tall_limit:
            continue
        lowered = line.text.lower()
        if any(keyword in lowered for keyword in keywords):
            continue
        result.append(line)
    return result


def _normalize_text(text: str) -> str:
    return re.sub(r"\s+", "", text or "")


def normalize_chat_title(title: str) -> str:
    """去掉空白和尾部成员数（如「客户群 (5)」→「客户群」）。"""
    text = _NUMBER_SUFFIX_RE.sub("", (title or "").strip())
    return _normalize_text(text)


def match_chat_title(header_title: str, candidates: Iterable[tuple[str, str]]) -> tuple[str, str] | None:
    """把 OCR 得到的会话标题匹配到 (group_id, chat_title)。

    candidates: [(group_id, chat_title)]；返回命中的 (group_id, chat_title)。
    标题比较忽略空白，允许前缀包含（OCR 可能截断/拼接成员数）。
    """
    header = normalize_chat_title(header_title)
    if not header:
        return None
    for group_id, chat_title in candidates:
        target = normalize_chat_title(chat_title)
        if not target:
            continue
        if header == target or header.startswith(target) or target in header:
            return group_id, chat_title
    return None


def detect_chat_title(lines: Sequence[OcrLine], layout: UiLayout) -> str:
    """从聊天面板顶部标题栏 OCR 出当前会话标题。"""
    band = [
        line for line in lines
        if line.x0 >= layout.chat_left - 6 and line.y1 <= layout.header_height + 4
    ]
    if not band:
        return ""
    band.sort(key=lambda line: (line.y0, -line.height))
    return band[0].text.strip()


# ---------------------------------------------------------------------------
# 聊天区解析
# ---------------------------------------------------------------------------

SENDER_MAX_LEN = 14
_TERMINAL_PUNCT = set("。，、；：！？,.;:!?)）】]》”\"'")


@dataclass
class ChatMessage:
    sender: str
    text: str
    y0: float
    y1: float

    def signature(self) -> tuple[str, str]:
        return (_normalize_text(self.sender), _normalize_text(self.text))


def merge_rows(lines: Sequence[OcrLine], gap_x: float = 36.0) -> list[OcrLine]:
    """同一水平行被 OCR 切成多段时合并为一行（按纵向重叠 + 横向间距判断）。"""
    ordered = sorted(lines, key=lambda line: (line.y0, line.x0))
    rows: list[list[OcrLine]] = []
    for line in ordered:
        placed = False
        for row in rows:
            ref = row[-1]
            overlap = min(line.y1, ref.y1) - max(line.y0, ref.y0)
            min_h = max(1.0, min(line.height, ref.height))
            if overlap / min_h >= 0.5 and (line.x0 - ref.x1) <= gap_x:
                row.append(line)
                placed = True
                break
        if not placed:
            rows.append([line])

    merged: list[OcrLine] = []
    for row in rows:
        row.sort(key=lambda item: item.x0)
        text = row[0].text
        for nxt in row[1:]:
            left_ch = text[-1:] if text else ""
            right_ch = nxt.text[:1]
            separator = "" if (_is_cjk(left_ch) or _is_cjk(right_ch)) else " "
            if text.endswith(" ") or nxt.text.startswith(" "):
                separator = ""
            text = f"{text}{separator}{nxt.text}"
        merged.append(OcrLine(
            text=text.strip(),
            x0=min(item.x0 for item in row),
            y0=min(item.y0 for item in row),
            x1=max(item.x1 for item in row),
            y1=max(item.y1 for item in row),
            score=min(item.score for item in row),
        ))
    merged.sort(key=lambda item: (item.y0, item.x0))
    return merged


def _is_cjk(char: str) -> bool:
    return bool(char) and ("\u4e00" <= char <= "\u9fff")


def classify_line(line: OcrLine, layout: UiLayout) -> str:
    """把聊天区文本行分为 others / self / system。"""
    chat_left, chat_right = layout.chat_left, layout.chat_right
    chat_w = max(1, chat_right - chat_left)
    center = (chat_left + chat_right) / 2
    if _TIME_RE.match(line.text.strip()) and abs(line.center_x - center) <= chat_w * 0.3:
        return "system"
    if line.x1 >= chat_right - chat_w * 0.10 and line.x0 >= chat_left + chat_w * 0.30:
        return "self"
    if line.x0 <= chat_left + chat_w * 0.30:
        return "others"
    return "system"


def _looks_like_sender(line_text: str, next_line: OcrLine, line: OcrLine) -> bool:
    text = line_text.strip()
    if not text or len(text) > SENDER_MAX_LEN:
        return False
    if text[-1] in _TERMINAL_PUNCT:
        return False
    if line.x0 > next_line.x0 + 16:
        return False
    if line.width > next_line.width * 0.95 and next_line.width > 60:
        return False
    return True


def parse_chat_area(lines: Sequence[OcrLine], layout: UiLayout) -> list[ChatMessage]:
    """把噪声过滤后的 OCR 行解析成他人消息列表（自己发的与时间分隔行忽略）。"""
    chat_lines = [
        line for line in lines
        if line.x0 >= layout.chat_left - 6
        and line.y0 >= layout.header_height - 4
        and line.y1 <= layout.input_top + 8
    ]
    rows = merge_rows(chat_lines)
    others = [row for row in rows if classify_line(row, layout) == "others"]
    if not others:
        return []

    heights = sorted(row.height for row in others if row.height > 0)
    median_h = heights[len(heights) // 2] if heights else 20.0
    # 同一气泡内相邻行间距约 2-6px，不同消息之间至少空出一行（≥12px）
    gap_limit = max(9.0, median_h * 0.65)

    blocks: list[list[OcrLine]] = []
    for row in others:
        if blocks:
            prev = blocks[-1][-1]
            gap = row.y0 - prev.y1
            if gap <= gap_limit and row.x0 >= prev.x0 - 24:
                blocks[-1].append(row)
                continue
        blocks.append([row])

    messages: list[ChatMessage] = []
    for block in blocks:
        sender = ""
        body = block
        if len(block) >= 2:
            first, second = block[0], block[1]
            if _looks_like_sender(first.text, second, first):
                sender = first.text.strip()
                body = block[1:]
        text = "\n".join(item.text.strip() for item in body if item.text.strip())
        if not text:
            continue
        messages.append(ChatMessage(
            sender=sender,
            text=text,
            y0=block[0].y0,
            y1=block[-1].y1,
        ))
    return messages


# ---------------------------------------------------------------------------
# 尾部增量：只上报新出现的历史尾部消息，不重放基线消息
# ---------------------------------------------------------------------------

class ChatTailTracker:
    """按会话维护消息快照，通过「旧快照后缀 == 新快照前缀」找出新消息。"""

    def __init__(self) -> None:
        self._snapshots: dict[str, list[tuple[str, str]]] = {}
        self._seen: dict[str, set[tuple[str, str]]] = {}

    def update(self, group_id: str, messages: Sequence[ChatMessage]) -> list[ChatMessage]:
        signatures = [message.signature() for message in messages]
        previous = self._snapshots.get(group_id)
        self._snapshots[group_id] = signatures
        seen = self._seen.setdefault(group_id, set())
        if previous is None:
            # 首次看到该会话：只建立基线，不把历史消息当新消息上报
            seen.update(signatures)
            return []
        if not signatures or signatures == previous:
            return []

        # 旧快照尾部与新快照头部的最大重叠即上一帧已读到的部分
        overlap = 0
        for size in range(min(len(previous), len(signatures)), 0, -1):
            if previous[-size:] == signatures[:size]:
                overlap = size
                break
        new_count = len(signatures) - overlap
        if new_count <= 0:
            return []
        fresh: list[ChatMessage] = []
        for message, signature in zip(messages[-new_count:], signatures[-new_count:]):
            if signature in seen:
                # 曾经出现过的内容（向上滚动重放、OCR 抖动）不重复上报；
                # 完全相同的消息重复发送只在首次上报一次。
                continue
            fresh.append(message)
        seen.update(signatures)
        return fresh

    def reset(self, group_id: str | None = None) -> None:
        if group_id is None:
            self._snapshots.clear()
            self._seen.clear()
        else:
            self._snapshots.pop(group_id, None)
            self._seen.pop(group_id, None)


# ---------------------------------------------------------------------------
# 归一化消息（与 im_channel 统一结构一致）
# ---------------------------------------------------------------------------

def build_unified_message(
    group: dict[str, Any],
    sender: str,
    text: str,
    msg_id: str,
    bot_names: Iterable[str] = (),
    now: str | None = None,
) -> dict[str, Any]:
    """把 OCR 解析出的消息组装成 im_channel 统一结构。

    UI 通道拿不到真实 userid，sender_id 用显示名；群白名单需填显示名。
    @机器人检测：文本中出现「@机器人显示名」即把 RPA_BOT_ACCOUNT_ID 写入 mention_ids。
    """
    import config

    compact = _normalize_text(text)
    mentioned = any(f"@{name.strip()}" in compact for name in bot_names if str(name).strip())
    mention_ids = [config.RPA_BOT_ACCOUNT_ID] if mentioned and config.RPA_BOT_ACCOUNT_ID else []
    from datetime import datetime

    return {
        "channel": "wecom-ui",
        "group_id": str(group.get("group_id") or ""),
        "group_type": str(group.get("group_type") or ""),
        "sender_id": sender.strip(),
        "sender_name": sender.strip(),
        "mention_ids": mention_ids,
        "msg_id": msg_id,
        "content": text,
        "images": [],
        "timestamp": now or datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }


# ---------------------------------------------------------------------------
# 输入原语（会抢占焦点，调用方需显式启用）
# ---------------------------------------------------------------------------

def _key_event(vk: int, up: bool) -> None:
    ctypes.windll.user32.keybd_event(vk, 0, KEYEVENTF_KEYUP if up else 0, 0)


def press_key(vk: int, hold: float = 0.03) -> None:
    _key_event(vk, False)
    time.sleep(hold)
    _key_event(vk, True)


def hotkey(*vks: int) -> None:
    for vk in vks:
        _key_event(vk, False)
        time.sleep(0.02)
    for vk in reversed(vks):
        _key_event(vk, True)
        time.sleep(0.02)


def click_at(x: int, y: int) -> None:
    user32 = ctypes.windll.user32
    user32.SetCursorPos(int(x), int(y))
    time.sleep(0.05)
    user32.mouse_event(MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
    time.sleep(0.04)
    user32.mouse_event(MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)


def get_clipboard_text() -> str:
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    user32.GetClipboardData.restype = ctypes.c_void_p
    for _ in range(10):
        if user32.OpenClipboard(None):
            break
        time.sleep(0.05)
    else:
        return ""
    try:
        handle = user32.GetClipboardData(CF_UNICODETEXT)
        if not handle:
            return ""
        pointer = kernel32.GlobalLock(handle)
        if not pointer:
            return ""
        try:
            return ctypes.wstring_at(pointer)
        finally:
            kernel32.GlobalUnlock(handle)
    finally:
        user32.CloseClipboard()


def set_clipboard_text(text: str) -> None:
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    kernel32.GlobalAlloc.restype = ctypes.c_void_p
    kernel32.GlobalAlloc.argtypes = [wt.UINT, ctypes.c_size_t]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    user32.SetClipboardData.restype = ctypes.c_void_p
    user32.SetClipboardData.argtypes = [wt.UINT, ctypes.c_void_p]
    for _ in range(10):
        if user32.OpenClipboard(None):
            break
        time.sleep(0.05)
    else:
        raise RuntimeError("无法打开剪贴板")
    try:
        user32.EmptyClipboard()
        data = (text + "\0").encode("utf-16-le")
        handle = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
        pointer = kernel32.GlobalLock(handle)
        ctypes.memmove(pointer, data, len(data))
        kernel32.GlobalUnlock(handle)
        user32.SetClipboardData(CF_UNICODETEXT, handle)
    finally:
        user32.CloseClipboard()


def paste_text(text: str, restore_clipboard: bool = True) -> None:
    previous = ""
    if restore_clipboard:
        try:
            previous = get_clipboard_text()
        except Exception:
            previous = ""
    set_clipboard_text(text)
    time.sleep(0.08)
    hotkey(VK_CONTROL, VK_V)
    time.sleep(0.12)
    if restore_clipboard:
        try:
            set_clipboard_text(previous)
        except Exception:
            pass


def restore_window(win: WecomWindow) -> None:
    ctypes.windll.user32.ShowWindow(wt.HWND(win.hwnd), SW_RESTORE if win.iconic else SW_SHOW)


def activate_window(win: WecomWindow) -> bool:
    user32 = ctypes.windll.user32
    restore_window(win)
    time.sleep(0.25)
    target = wt.HWND(win.hwnd)
    if user32.GetForegroundWindow() == win.hwnd:
        return True
    # Alt 轻敲一次，绕过 Windows 前台锁限制
    _key_event(VK_MENU, False)
    _key_event(VK_MENU, True)
    user32.SetForegroundWindow(target)
    time.sleep(0.2)
    if user32.GetForegroundWindow() != win.hwnd:
        foreground = user32.GetForegroundWindow()
        thread_fg = user32.GetWindowThreadProcessId(foreground, None)
        thread_target = user32.GetWindowThreadProcessId(target, None)
        current = ctypes.windll.kernel32.GetCurrentThreadId()
        user32.AttachThreadInput(current, thread_fg, True)
        user32.AttachThreadInput(current, thread_target, True)
        try:
            user32.BringWindowToTop(target)
            user32.SetForegroundWindow(target)
        finally:
            user32.AttachThreadInput(current, thread_fg, False)
            user32.AttachThreadInput(current, thread_target, False)
        time.sleep(0.2)
    return user32.GetForegroundWindow() == win.hwnd


def open_chat(win: WecomWindow, chat_title: str) -> bool:
    """Ctrl+F 搜索会话标题并进入第一个结果，返回是否已切换。"""
    activate_window(win)
    search_x = win.left + int(win.width * SEARCH_BOX_X_RATIO)
    search_y = win.top + int(win.height * SEARCH_BOX_Y_RATIO)
    click_at(search_x, search_y)
    time.sleep(0.35)
    hotkey(VK_CONTROL, VK_A)
    paste_text(chat_title)
    time.sleep(1.3)
    press_key(VK_RETURN)
    time.sleep(1.6)
    layout = UiLayout.infer(win.width, win.height)
    image = capture_window(win).crop(layout.roi())
    lines = filter_noise(ocr_image(image, layout.chat_left, 0))
    title = detect_chat_title(lines, layout)
    return normalize_chat_title(chat_title) in normalize_chat_title(title) or normalize_chat_title(title) == normalize_chat_title(chat_title)


def send_text_now(win: WecomWindow, chat_title: str, content: str) -> bool:
    """切到目标会话 → 焦点输入框 → 粘贴 → 回车。会抢占焦点与剪贴板。"""
    if not open_chat(win, chat_title):
        return False
    layout = UiLayout.infer(win.width, win.height)
    input_x = win.left + layout.chat_left + layout.chat_width // 2
    input_y = win.top + win.height - INPUT_BOX_BOTTOM_OFFSET
    click_at(input_x, input_y)
    time.sleep(0.3)
    paste_text(content)
    time.sleep(0.25)
    press_key(VK_RETURN)
    time.sleep(0.5)
    return True


# ---------------------------------------------------------------------------
# CLI：只读探针（capture / probe）
# ---------------------------------------------------------------------------

def _cli() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    enable_dpi_awareness()
    args = sys.argv[1:]
    command = args[0] if args else "probe"
    win = find_main_window()
    if win is None:
        print("未找到企业微信主窗口（请先启动并登录 PC 客户端）")
        return 1
    print(f"窗口 hwnd={win.hwnd} rect=({win.left},{win.top},{win.width}x{win.height}) iconic={win.iconic}")
    image = capture_window(win)
    if command == "capture":
        out = args[1] if len(args) > 1 else "output/wxwork_capture.png"
        image.save(out)
        print("截图已保存:", out)
        return 0
    if command != "probe":
        print("用法: python -m channels.wxwork_ui [probe|capture [out.png]]")
        return 2

    layout = UiLayout.infer(win.width, win.height)
    print(f"布局 chat_left={layout.chat_left} header={layout.header_height} input_top={layout.input_top}")
    cropped = image.crop(layout.roi())
    raw_lines = ocr_image(cropped, layout.chat_left, 0)
    clean = filter_noise(raw_lines)
    title = detect_chat_title(clean, layout)
    messages = parse_chat_area(clean, layout)
    print(f"OCR 行数 raw={len(raw_lines)} 过滤后={len(clean)} 标题=[{title}] 他人消息数={len(messages)}")
    for index, message in enumerate(messages, 1):
        preview = message.text.replace("\n", " / ")[:120]
        print(f"  {index}. sender=[{message.sender}] y={int(message.y0)}-{int(message.y1)} | {preview}")
    return 0


if __name__ == "__main__":
    sys.exit(_cli())
