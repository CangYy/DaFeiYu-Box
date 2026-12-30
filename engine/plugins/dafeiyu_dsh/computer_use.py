"""Windows 混合式 Computer Use 屏幕操控引擎（UIA SoM + 归一化网格 + 局部放大 + Win32 SendInput）。

设计目标：
1. 混合定位：优先读取前台窗口 Windows UIA 控件树并在截图上标注红框序号 [1..N]（Set-of-Mark），
   当目标界面缺乏 UIA 控件（游戏/Canvas/网页复杂控件）或需要精细点击时自动叠加 0..1000 归一化坐标网格，
   并支持 zoom_region 对高分屏（2800×1260）局部裁切放大二次定位。
2. 零本地显存占用：视觉规划直连百炼 dashscope/qwen4-max-chat，绝不加载本地模型，不触碰 8138/bge-m3。
3. 严密安全护栏：
   - 敏感窗口（密码管理器/网银支付/UAC/生态凭证编辑器）截屏与动作前双硬熔断，绝不上传云端；
   - 高危 UI 动作（删除/清空/卸载/付款/转账/下单/关机/给聊天软件发消息）暂停并返回带红框标注截图，交由主人二次确认；
   - 物理紧急刹车：鼠标移到左上角 (0..4, 0..4) 或动作间隙偏离预期位置 >150px 立即中止并归还控制权；
   - 自动避让 dsh-pet 透明桌宠窗口，不把透明覆盖层误当目标窗口。
4. 终态验收：任务完成后自动截取一张干净无标注的最终屏幕图（默认回传 QQ）。
"""

from __future__ import annotations


def _dfy_box_runtime():
    import importlib.util, os, sys
    from pathlib import Path as _P
    mod = sys.modules.get("_dfy_box_runtime")
    if mod is not None:
        return mod
    here = _P(__file__).resolve()
    cands = []
    env_r = os.environ.get("DAFEIYU_BOX_ROOT", "").strip()
    if env_r:
        cands.append(_P(env_r) / "engine" / "plugins" / "shared" / "box_runtime.py")
    for p in [here.parent, *here.parents]:
        cands.append(p / "shared" / "box_runtime.py")
        cands.append(p / "engine" / "plugins" / "shared" / "box_runtime.py")
    for c in cands:
        if c.is_file():
            spec = importlib.util.spec_from_file_location("_dfy_box_runtime", str(c))
            if spec and spec.loader:
                m = importlib.util.module_from_spec(spec)
                sys.modules["_dfy_box_runtime"] = m
                spec.loader.exec_module(m)
                return m
    raise RuntimeError("DaFeiYu-Box box_runtime.py not found")

import asyncio
import base64
import ctypes
from ctypes import wintypes
import io
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

import mss
import psutil
from PIL import Image, ImageChops, ImageDraw, ImageFont

try:
    import uiautomation as uia
except Exception:  # noqa: BLE001
    uia = None  # type: ignore[assignment]

try:
    from astrbot import logger
except Exception:  # noqa: BLE001
    import logging

    logger = logging.getLogger("dafeiyu_computer_use")


# -------------------- 常量与安全规则 --------------------

CMD_CONFIG_PATH = _dfy_box_runtime().astrbot_data_dir() / "cmd_config.json"
USAGE_LOG_PATH = _dfy_box_runtime().logs_dir() / "model-usage.jsonl"
PLUGIN_DATA_DIR = _dfy_box_runtime().plugin_data_dir() / "astrbot_plugin_dafeiyu_dsh"
APP_INDEX_PATH = PLUGIN_DATA_DIR / "app_index.json"
UI_PLAYBOOKS_PATH = PLUGIN_DATA_DIR / "ui_playbooks.json"
CU_STATE_PATH = PLUGIN_DATA_DIR / "cu_state.json"
CU_STOP_FLAG_PATH = PLUGIN_DATA_DIR / "cu_stop.flag"
_USAGE_LOCK = threading.Lock()
_DPI_LOCK = threading.Lock()
_STATE_LOCK = threading.Lock()
_PLAYBOOK_LOCK = threading.Lock()
_APP_INDEX_LOCK = threading.Lock()
_APP_INDEX_MEM: tuple[float, list[dict[str, str]]] | None = None
_DPI_INITIALIZED = False

DEFAULT_UI_PLAYBOOKS: dict[str, str] = {
    "kazumi": (
        "1. 优先用 focus_window('Kazumi') 直接唤醒托盘隐藏窗（彻底关闭时用 launch_app('Kazumi')）；"
        "2. 搜到番剧后点右下角「开始观看」进播放源列表；"
        "3. 稀饭线路经常超时，优先用 click_text 选「MXdm」等备选播放源；"
        "4. 播放页右下角选集图标可展开剧集列表，点击目标集数后等待 4~5 秒确认画面/字幕/弹幕已播起。"
    ),
    "bilibili": (
        "B站搜番/搜视频优先用 actions 宏直接 Ctrl+L 输入 https://search.bilibili.com/all?keyword=关键词 回车直达搜索页；"
        "进入播放页默认自动播放，直接看标签页喇叭图标或滚动弹幕确认在播，无需 zoom_region 放大隐藏控制条。"
    ),
    "cloudmusic": (
        "先 focus_window('网易云') 或 launch_app('网易云音乐')，点击顶部搜索框输入歌名回车，双击结果歌曲或点播放图标开始播放。"
    ),
}

# 绝对禁止触碰的敏感进程（密码管理器 / UAC / 系统登录凭据）
SENSITIVE_PROC_SET: frozenset[str] = frozenset({
    "keepass.exe",
    "keepassxc.exe",
    "1password.exe",
    "bitwarden.exe",
    "lastpass.exe",
    "enpass.exe",
    "dashlane.exe",
    "roboform.exe",
    "consent.exe",
    "credentialuibroker.exe",
    "logonui.exe",
    "lockapp.exe",
})

# 绝对禁止截屏上传或操控的敏感窗口标题
SENSITIVE_WINDOW_RE = re.compile(
    r"(?i)("
    r"keepass|1password|bitwarden|lastpass|enpass|dashlane|密码管理器|密码库|钥匙串|"
    r"支付宝|微信支付|云闪付|网银|网上银行|中国银行|工商银行|建设银行|农业银行|招商银行|"
    r"收银台|付款码|确认支付|安全支付|输入支付密码|alipay|paypal|stripe\s*checkout|"
    r"\.credentials\.yaml|cmd_config\.json|control-token\.txt|onebot_\d+\.json|"
    r"用户账户控制|windows\s*安全中心.*凭据"
    r")"
)

# 禁止启动的危险命令/隐私路径（与主插件 FORBIDDEN_RE 对齐）
FORBIDDEN_LAUNCH_RE = re.compile(
    r"(?i)("
    r"\.credentials\.yaml|(?:^|[\\/])private(?:[\\/]|$)|control-token\.txt|cmd_config\.json|"
    r"onebot_\d+\.json|stop-process|taskkill|diskpart|format\s+[a-z]:|regedit|"
    r"127\.0\.0\.1:8138|localhost:8138|npm\s+run\s+(?:bundle|build)"
    r")"
)

# 高危 UI 动作（需暂停并回传标注图请主人确认）
HIGH_RISK_UI_RE = re.compile(
    r"(?i)("
    r"(?:彻底|永久|确认)?删除|删掉|清空回收站|清空全部|清除全部|格式化|卸载|抹掉|销毁|"
    r"立即支付|确认支付|去支付|付款|确认付款|转账|汇款|提交订单|确认下单|立即下单|立即结算|立即购买|"
    r"关机|重启电脑|重新启动|注销|"
    r"empty\s*recycle|delete\s*permanently|uninstall|pay\s*now|confirm\s*payment|"
    r"transfer\s*money|place\s*order|shut\s*down"
    r")"
)

# 聊天类应用：向他人发消息前强制二次确认，防止误发给非主人联系人或群聊
CHAT_APP_PROCS: frozenset[str] = frozenset({
    "qq.exe",
    "wechat.exe",
    "weixin.exe",
    "tim.exe",
    "telegram.exe",
    "dingtalk.exe",
    "feishu.exe",
    "lark.exe",
    "discord.exe",
})
CHAT_SEND_UI_RE = re.compile(r"(?i)(?:^|\b)(?:发送|发消息|回复并发送|send)(?:\b|$|\s|\()")

# 浏览器与 Electron/WebView 客户端：网页/画布内元素常不暴露完整 UIA 树，自动强制叠加 0..1000 坐标网格防点偏
WEB_SHELL_PROCS: frozenset[str] = frozenset({
    "msedge.exe",
    "chrome.exe",
    "firefox.exe",
    "brave.exe",
    "opera.exe",
    "electron.exe",
    "cloudmusic.exe",
    "qqmusic.exe",
    "bilibili.exe",
    "steamwebhelper.exe",
    "wechat.exe",
    "weixin.exe",
    "qq.exe",
    "code.exe",
})

# agy 视觉规划器只读工具白名单（实时流监控拦截任何越权工具调用）
AGY_PLANNER_ALLOWED_TOOLS: frozenset[str] = frozenset({"read_file", "view_file"})
AGY_AUTH_OR_QUOTA_RE = re.compile(
    r"(?i)(authentication\s+required|waiting\s+for\s+authentication|please\s+visit|"
    r"quota|rate[_ -]?limit|429|resource_exhausted|eligibility\s+check\s+failed|"
    r"unauthorized|forbidden|sign\s*in|\beof\b|broken\s*pipe|deadline_exceeded|"
    r"print\s*timeout|connection\s*reset|timed\s*out)"
)

# 常见软件/网址友好别名（方便直接 launch_app）
APP_LAUNCH_ALIASES: dict[str, str] = {
    "edge": "msedge",
    "浏览器": "msedge",
    "微软浏览器": "msedge",
    "chrome": "chrome",
    "谷歌浏览器": "chrome",
    "记事本": "notepad",
    "notepad": "notepad",
    "计算器": "calc",
    "calc": "calc",
    "画图": "mspaint",
    "资源管理器": "explorer",
    "文件管理器": "explorer",
    "任务管理器": "taskmgr",
    "终端": "wt",
    "bilibili": "https://www.bilibili.com",
    "b站": "https://www.bilibili.com",
    "小黑盒": "https://www.xiaoheihe.cn",
    "github": "https://github.com",
    "百度": "https://www.baidu.com",
}

# 可交互 UIA 控件类型白名单
INTERACTIVE_UIA_TYPES: frozenset[str] = frozenset({
    "ButtonControl",
    "EditControl",
    "MenuItemControl",
    "TabItemControl",
    "ListItemControl",
    "HyperlinkControl",
    "CheckBoxControl",
    "RadioButtonControl",
    "ComboBoxControl",
    "SliderControl",
    "TreeItemControl",
    "DataItemControl",
    "SplitButtonControl",
    "MenuBarControl",
    "ToolBarControl",
    "DocumentControl",
})

# 完整 Windows 虚拟键码映射
VK_MAP: dict[str, int] = {
    "backspace": 0x08, "bs": 0x08,
    "tab": 0x09,
    "enter": 0x0D, "return": 0x0D,
    "shift": 0x10, "lshift": 0xA0, "rshift": 0xA1,
    "ctrl": 0x11, "control": 0x11, "lctrl": 0xA2, "rctrl": 0xA3,
    "alt": 0x12, "menu": 0x12, "lalt": 0xA4, "ralt": 0xA5,
    "pause": 0x13, "capslock": 0x14,
    "esc": 0x1B, "escape": 0x1B,
    "space": 0x20, " ": 0x20,
    "pgup": 0x21, "pageup": 0x21,
    "pgdn": 0x22, "pagedown": 0x22,
    "end": 0x23, "home": 0x24,
    "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28,
    "printscreen": 0x2C, "prtsc": 0x2C,
    "ins": 0x2D, "insert": 0x2D,
    "del": 0x2E, "delete": 0x2E,
    "win": 0x5B, "lwin": 0x5B, "super": 0x5B, "meta": 0x5B, "rwin": 0x5C,
    "apps": 0x5D,
    "f1": 0x70, "f2": 0x71, "f3": 0x72, "f4": 0x73,
    "f5": 0x74, "f6": 0x75, "f7": 0x76, "f8": 0x77,
    "f9": 0x78, "f10": 0x79, "f11": 0x7A, "f12": 0x7B,
    "volumemute": 0xAD, "mute": 0xAD,
    "volumedown": 0xAE, "volumeup": 0xAF,
    "medianext": 0xB0, "mediaprev": 0xB1, "mediastop": 0xB2, "mediaplaypause": 0xB3,
    ";": 0xBA, "semicolon": 0xBA,
    "=": 0xBB, "equal": 0xBB, "plus": 0xBB,
    ",": 0xBC, "comma": 0xBC,
    "-": 0xBD, "minus": 0xBD,
    ".": 0xBE, "period": 0xBE,
    "/": 0xBF, "slash": 0xBF,
    "`": 0xC0, "grave": 0xC0,
    "[": 0xDB, "\\": 0xDC, "]": 0xDD, "'": 0xDE,
}
for _ch in "abcdefghijklmnopqrstuvwxyz":
    VK_MAP[_ch] = ord(_ch.upper())
for _d in "0123456789":
    VK_MAP[_d] = ord(_d)


# -------------------- 数据结构 --------------------

@dataclass
class WindowInfo:
    hwnd: int
    title: str
    proc_name: str
    pid: int
    rect: tuple[int, int, int, int]  # (left, top, right, bottom)
    is_minimized: bool = False


@dataclass
class UIElement:
    elem_id: int
    control_type: str
    name: str
    rect: tuple[int, int, int, int]  # physical screen coords (left, top, right, bottom)

    @property
    def center(self) -> tuple[int, int]:
        l, t, r, b = self.rect
        return (l + r) // 2, (t + b) // 2


@dataclass
class MonitorGeometry:
    left: int
    top: int
    width: int
    height: int

    @property
    def right(self) -> int:
        return self.left + self.width

    @property
    def bottom(self) -> int:
        return self.top + self.height


@dataclass
class ComputerUseResult:
    status: str  # done | needs_confirm | blocked_sensitive | user_takeover | user_cancelled | screen_locked | ask_user | max_steps | timeout | error
    summary: str
    steps_taken: int = 0
    elapsed: float = 0.0
    final_screenshot: str = ""
    annotated_screenshot: str = ""
    confirm_reason: str = ""
    pending_action: dict[str, Any] = field(default_factory=dict)
    trace: list[str] = field(default_factory=list)
    planner_used: str = ""
    agy_failed: bool = False
    agy_error: str = ""


# -------------------- Win32 DPI / SendInput / 窗口原语 --------------------

ULONG_PTR = ctypes.c_ulonglong if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_ulong

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1
MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_VIRTUALDESK = 0x4000
MOUSEEVENTF_ABSOLUTE = 0x8000
KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
EXTENDED_VKS = frozenset({
    0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28,
    0x2C, 0x2D, 0x2E, 0x5B, 0x5C, 0x5D, 0xA3, 0xA5,
})


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class _HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [
        ("mi", _MOUSEINPUT),
        ("ki", _KEYBDINPUT),
        ("hi", _HARDWAREINPUT),
    ]


class _INPUT(ctypes.Structure):
    _fields_ = [
        ("type", wintypes.DWORD),
        ("union", _INPUT_UNION),
    ]


def ensure_dpi_aware() -> None:
    """开启 Per-Monitor V2 DPI 感知，确保 2800×1260 高分屏下 UIA/mss/SendInput 坐标 1:1 对齐。"""
    global _DPI_INITIALIZED
    if _DPI_INITIALIZED or os.name != "nt":
        return
    with _DPI_LOCK:
        if _DPI_INITIALIZED:
            return
        try:
            user32 = ctypes.windll.user32
            # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = (DPI_AWARENESS_CONTEXT)-4
            fn = getattr(user32, "SetProcessDpiAwarenessContext", None)
            if fn is not None:
                fn.argtypes = [ctypes.c_void_p]
                fn.restype = wintypes.BOOL
                if fn(ctypes.c_void_p(-4)):
                    _DPI_INITIALIZED = True
                    return
        except Exception:  # noqa: BLE001
            pass
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
            _DPI_INITIALIZED = True
            return
        except Exception:  # noqa: BLE001
            pass
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:  # noqa: BLE001
            pass
        _DPI_INITIALIZED = True


def get_virtual_screen_rect() -> tuple[int, int, int, int]:
    """返回 Windows 虚拟桌面坐标 (vx, vy, vw, vh)。"""
    ensure_dpi_aware()
    user32 = ctypes.windll.user32
    vx = int(user32.GetSystemMetrics(76))  # SM_XVIRTUALSCREEN
    vy = int(user32.GetSystemMetrics(77))  # SM_YVIRTUALSCREEN
    vw = max(1, int(user32.GetSystemMetrics(78)))  # SM_CXVIRTUALSCREEN
    vh = max(1, int(user32.GetSystemMetrics(79)))  # SM_CYVIRTUALSCREEN
    return vx, vy, vw, vh


def physical_to_abs_mouse(px: int, py: int, virtual_rect: tuple[int, int, int, int] | None = None) -> tuple[int, int]:
    """将物理屏幕像素 (px, py) 转换为 SendInput MOUSEEVENTF_ABSOLUTE|VIRTUALDESK 所需的 0..65535 整数坐标。"""
    vx, vy, vw, vh = virtual_rect if virtual_rect is not None else get_virtual_screen_rect()
    ax = int(round((px - vx) * 65535.0 / max(1, vw - 1)))
    ay = int(round((py - vy) * 65535.0 / max(1, vh - 1)))
    return max(0, min(65535, ax)), max(0, min(65535, ay))


def norm_to_physical(nx: float, ny: float, mon: MonitorGeometry) -> tuple[int, int]:
    """将 0..1000 归一化坐标转换为目标显示器内的物理屏幕像素坐标。"""
    cx = max(0.0, min(1000.0, float(nx)))
    cy = max(0.0, min(1000.0, float(ny)))
    px = mon.left + int(round((cx / 1000.0) * max(1, mon.width - 1)))
    py = mon.top + int(round((cy / 1000.0) * max(1, mon.height - 1)))
    return px, py


def get_cursor_pos() -> tuple[int, int]:
    ensure_dpi_aware()
    pt = wintypes.POINT()
    if ctypes.windll.user32.GetCursorPos(ctypes.byref(pt)):
        return int(pt.x), int(pt.y)
    return 0, 0


# 进程信息短缓存，避免频繁遍历命令行
_PID_INFO_CACHE: dict[int, tuple[float, str, bool]] = {}


def _pid_proc_and_is_pet(pid: int) -> tuple[str, bool]:
    """返回 (process_name_lower, is_dsh_pet_process)。"""
    now = time.time()
    cached = _PID_INFO_CACHE.get(pid)
    if cached and now - cached[0] < 15.0:
        return cached[1], cached[2]
    pname = ""
    is_pet = False
    try:
        proc = psutil.Process(pid)
        pname = (proc.name() or "").strip().lower()
        if pname == "electron.exe":
            try:
                cmd = " ".join(proc.cmdline() or []).lower()
                if "dsh-pet" in cmd or "dsh_pet" in cmd:
                    is_pet = True
            except Exception:  # noqa: BLE001
                pass
    except Exception:  # noqa: BLE001
        pass
    _PID_INFO_CACHE[pid] = (now, pname, is_pet)
    if len(_PID_INFO_CACHE) > 256:
        _PID_INFO_CACHE.clear()
    return pname, is_pet


def _is_window_cloaked(hwnd: int) -> bool:
    try:
        cloaked = wintypes.DWORD(0)
        res = ctypes.windll.dwmapi.DwmGetWindowAttribute(
            wintypes.HWND(hwnd),
            wintypes.DWORD(14),  # DWMWA_CLOAKED
            ctypes.byref(cloaked),
            ctypes.sizeof(cloaked),
        )
        return res == 0 and cloaked.value != 0
    except Exception:  # noqa: BLE001
        return False


def _is_pet_or_overlay_window(hwnd: int, title: str, proc_name: str, is_pet_proc: bool) -> bool:
    if is_pet_proc:
        return True
    low_t = (title or "").lower()
    if any(k in low_t for k in ("dsh-pet", "角色桌宠", "大肥鱼桌宠")):
        return True
    try:
        ex_style = ctypes.windll.user32.GetWindowLongW(hwnd, -20)  # GWL_EXSTYLE
        # 透明穿透浮层 (WS_EX_LAYERED | WS_EX_TRANSPARENT) 不是正常交互窗口
        if (ex_style & 0x80000) and (ex_style & 0x20):
            return True
    except Exception:  # noqa: BLE001
        pass
    return False


def get_window_info(hwnd: int) -> WindowInfo | None:
    if not hwnd:
        return None
    user32 = ctypes.windll.user32
    try:
        length = user32.GetWindowTextLengthW(hwnd)
        title = ""
        if length > 0:
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            title = buf.value.strip()
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        pname, _ = _pid_proc_and_is_pet(int(pid.value))
        rect = wintypes.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(rect))
        is_min = bool(user32.IsIconic(hwnd))
        return WindowInfo(
            hwnd=int(hwnd),
            title=title,
            proc_name=pname,
            pid=int(pid.value),
            rect=(int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)),
            is_minimized=is_min,
        )
    except Exception:  # noqa: BLE001
        return None


def get_foreground_window_info() -> WindowInfo | None:
    ensure_dpi_aware()
    hwnd = ctypes.windll.user32.GetForegroundWindow()
    if not hwnd:
        return None
    return get_window_info(int(hwnd))


def is_sensitive_window(win: WindowInfo | None) -> str | None:
    """若当前窗口属于密码管理器/网银支付/UAC/隐私凭证编辑器，返回拦截原因，否则返回 None。"""
    if win is None:
        return None
    pname = (win.proc_name or "").lower()
    title = win.title or ""
    if pname in SENSITIVE_PROC_SET:
        return f"当前前台窗口属于受保护进程（{pname}），出于安全红线禁止截屏与操控。"
    if title and SENSITIVE_WINDOW_RE.search(title):
        return f"当前前台窗口「{title[:60]}」命中敏感保护规则（支付/密码/凭证），已自动中止控屏。"
    return None


def list_visible_windows(limit: int = 24) -> list[WindowInfo]:
    """枚举当前可见的普通用户窗口（自动过滤 dsh-pet 透明桌宠层与 UWP 隐形窗）。"""
    ensure_dpi_aware()
    user32 = ctypes.windll.user32
    out: list[WindowInfo] = []
    skip_titles = {"Program Manager", "Windows Input Experience", "Settings", ""}

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def _enum_cb(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        if _is_window_cloaked(hwnd):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        title = buf.value.strip()
        if not title or title in skip_titles:
            return True
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        pname, is_pet = _pid_proc_and_is_pet(int(pid.value))
        if _is_pet_or_overlay_window(int(hwnd), title, pname, is_pet):
            return True
        rect = wintypes.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(rect))
        is_min = bool(user32.IsIconic(hwnd))
        w = int(rect.right - rect.left)
        h = int(rect.bottom - rect.top)
        if not is_min and (w < 40 or h < 30):
            return True
        out.append(
            WindowInfo(
                hwnd=int(hwnd),
                title=title,
                proc_name=pname,
                pid=int(pid.value),
                rect=(int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)),
                is_minimized=is_min,
            )
        )
        return len(out) < limit

    try:
        user32.EnumWindows(_enum_cb, 0)
    except Exception:  # noqa: BLE001
        pass
    return out


def list_hidden_app_windows(query: str, limit: int = 8) -> list[WindowInfo]:
    """扫描藏在系统托盘/后台的不可见应用主窗口（如 Kazumi/微信/网易云等单实例常驻软件）。"""
    ensure_dpi_aware()
    q = (query or "").strip().lower()
    if not q:
        return []
    user32 = ctypes.windll.user32
    skip_titles = {"", "Default IME", "MSCTFIME UI", "GDI+ Window", "Program Manager"}
    out: list[WindowInfo] = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def _cb(hwnd, _lp):
        if user32.IsWindowVisible(hwnd):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        title = buf.value.strip()
        if not title or title in skip_titles or "SMTC window" in title:
            return True
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        pname, is_pet = _pid_proc_and_is_pet(int(pid.value))
        if is_pet or (q not in title.lower() and q not in pname.lower()):
            return True
        rect = wintypes.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(rect))
        out.append(
            WindowInfo(
                hwnd=int(hwnd),
                title=title,
                proc_name=pname,
                pid=int(pid.value),
                rect=(int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)),
                is_minimized=bool(user32.IsIconic(hwnd)),
            )
        )
        return len(out) < limit

    try:
        user32.EnumWindows(_cb, 0)
    except Exception:  # noqa: BLE001
        pass
    out.sort(key=lambda w: (0 if q in w.title.lower() else 1, len(w.title)))
    return out


def get_desktop_context_line() -> str:
    """轻量获取当前前台窗口与屏幕分辨率（供 run_pc_task 增强上下文）。"""
    ensure_dpi_aware()
    try:
        vx, vy, vw, vh = get_virtual_screen_rect()
        fg = get_foreground_window_info()
        fg_str = f"「{fg.title[:60]}」({fg.proc_name})" if fg and fg.title else "无"
        return f"当前屏幕分辨率 {vw}×{vh}，前台窗口：{fg_str}"
    except Exception:  # noqa: BLE001
        return ""


# -------------------- 跨进程远程急停 / 实时状态 / 锁屏预检 / 全机应用索引 / 操作小抄 --------------------

def request_remote_stop(reason: str = "remote") -> None:
    try:
        PLUGIN_DATA_DIR.mkdir(parents=True, exist_ok=True)
        tmp = CU_STOP_FLAG_PATH.with_suffix(".flag.tmp")
        tmp.write_text(json.dumps({"ts": time.time(), "reason": reason}, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, CU_STOP_FLAG_PATH)
    except Exception:  # noqa: BLE001
        pass


def clear_remote_stop() -> None:
    try:
        if CU_STOP_FLAG_PATH.exists():
            CU_STOP_FLAG_PATH.unlink()
    except OSError:
        pass


def is_remote_stop_requested() -> bool:
    return CU_STOP_FLAG_PATH.is_file()


def write_cu_state(data: dict[str, Any]) -> None:
    try:
        PLUGIN_DATA_DIR.mkdir(parents=True, exist_ok=True)
        with _STATE_LOCK:
            tmp = CU_STATE_PATH.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, CU_STATE_PATH)
    except Exception:  # noqa: BLE001
        pass


def read_cu_state() -> dict[str, Any]:
    try:
        if CU_STATE_PATH.is_file():
            obj = json.loads(CU_STATE_PATH.read_text(encoding="utf-8"))
            if isinstance(obj, dict):
                return obj
    except Exception:  # noqa: BLE001
        pass
    return {"active": False}


def is_desktop_locked_or_black(raw_img: Image.Image | None = None) -> str | None:
    """第 0 步预检交互桌面是否锁屏/息屏/纯黑，避免白烧视觉 API。"""
    if os.name == "nt":
        try:
            user32 = ctypes.windll.user32
            hdesk = user32.OpenInputDesktop(0, False, 0x0100)  # DESKTOP_SWITCHDESKTOP
            if not hdesk:
                return "当前 Windows 桌面处于锁屏、屏保或 UAC 安全桌面状态，暂时无法操作屏幕。"
            user32.CloseDesktop(hdesk)
        except Exception:  # noqa: BLE001
            pass
        try:
            fg = get_foreground_window_info()
            if fg and (fg.proc_name or "").lower() in ("lockapp.exe", "logonui.exe"):
                return "电脑当前处于锁屏界面，解锁后我再帮你点。"
        except Exception:  # noqa: BLE001
            pass
    if raw_img is not None:
        try:
            small = raw_img.convert("L").resize((32, 32), Image.Resampling.BILINEAR)
            vals = list(small.getdata())
            if (sum(vals) / float(max(1, len(vals)))) < 1.8:
                return "当前截取到的屏幕完全黑屏（可能处于息屏或锁屏状态），暂时无法操控。"
        except Exception:  # noqa: BLE001
            pass
    return None


def load_or_build_app_index(force_refresh: bool = False) -> list[dict[str, str]]:
    """通过只读 Get-StartApps 缓存全机开始菜单与 MSIX/Store 应用索引（24h TTL）。"""
    global _APP_INDEX_MEM
    now = time.time()
    with _APP_INDEX_LOCK:
        if not force_refresh and _APP_INDEX_MEM and (now - _APP_INDEX_MEM[0]) < 3600:
            return _APP_INDEX_MEM[1]
        if not force_refresh and APP_INDEX_PATH.is_file():
            try:
                if (now - APP_INDEX_PATH.stat().st_mtime) < 86400:
                    data = json.loads(APP_INDEX_PATH.read_text(encoding="utf-8"))
                    if isinstance(data, list) and data:
                        _APP_INDEX_MEM = (now, data)
                        return data
            except Exception:  # noqa: BLE001
                pass

        items: list[dict[str, str]] = []
        if os.name == "nt":
            try:
                ps_cmd = (
                    "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; "
                    "Get-StartApps | Select-Object Name,AppID | ConvertTo-Json -Compress"
                )
                p = subprocess.run(
                    ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_cmd],
                    capture_output=True,
                    timeout=12,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                raw_s = (p.stdout or b"").decode("utf-8", errors="replace").strip()
                if raw_s:
                    parsed = json.loads(raw_s)
                    if isinstance(parsed, dict):
                        parsed = [parsed]
                    if isinstance(parsed, list):
                        for row in parsed:
                            if not isinstance(row, dict):
                                continue
                            nm = str(row.get("Name") or "").strip()
                            aid = str(row.get("AppID") or "").strip()
                            if nm and aid and not FORBIDDEN_LAUNCH_RE.search(f"{nm} {aid}"):
                                items.append({"name": nm, "app_id": aid})
            except Exception as exc:  # noqa: BLE001
                logger.debug("[computer_use] 构建全机应用索引失败：%s", repr(exc)[:100])

        if items:
            try:
                PLUGIN_DATA_DIR.mkdir(parents=True, exist_ok=True)
                tmp = APP_INDEX_PATH.with_suffix(".json.tmp")
                tmp.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
                os.replace(tmp, APP_INDEX_PATH)
            except Exception:  # noqa: BLE001
                pass
            _APP_INDEX_MEM = (now, items)
        return items


def find_start_app(query: str) -> tuple[str, str] | None:
    """在全机应用索引中查找匹配程序，返回 (Name, AppID)。"""
    q = (query or "").strip().lower()
    if not q or FORBIDDEN_LAUNCH_RE.search(q):
        return None
    apps = load_or_build_app_index()
    if not apps:
        return None
    q_compact = re.sub(r"[\s._-]+", "", q)
    # 1) 精确匹配 Name
    for a in apps:
        nm = a["name"].lower()
        if nm == q or re.sub(r"[\s._-]+", "", nm) == q_compact:
            return a["name"], a["app_id"]
    # 2) 前缀 / 子串匹配 Name 或 AppID
    scored: list[tuple[int, int, str, str]] = []
    for a in apps:
        nm = a["name"].lower()
        aid = a["app_id"].lower()
        if nm.startswith(q):
            scored.append((0, len(nm), a["name"], a["app_id"]))
        elif q in nm:
            scored.append((1, len(nm), a["name"], a["app_id"]))
        elif q_compact and q_compact in re.sub(r"[\s._-]+", "", aid):
            scored.append((2, len(nm), a["name"], a["app_id"]))
    if scored:
        scored.sort()
        return scored[0][2], scored[0][3]
    return None


def load_ui_playbooks() -> dict[str, str]:
    """加载常用软件操作小抄（首次自动初始化内置模板）。"""
    with _PLAYBOOK_LOCK:
        if UI_PLAYBOOKS_PATH.is_file():
            try:
                obj = json.loads(UI_PLAYBOOKS_PATH.read_text(encoding="utf-8"))
                if isinstance(obj, dict):
                    return {str(k).strip().lower(): str(v).strip() for k, v in obj.items() if str(k).strip() and str(v).strip()}
            except Exception:  # noqa: BLE001
                pass
        data = dict(DEFAULT_UI_PLAYBOOKS)
        try:
            PLUGIN_DATA_DIR.mkdir(parents=True, exist_ok=True)
            tmp = UI_PLAYBOOKS_PATH.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, UI_PLAYBOOKS_PATH)
        except Exception:  # noqa: BLE001
            pass
        return data


def save_ui_playbook(app_key: str, tip: str = "", mode: str = "append") -> dict[str, str]:
    """增删改常用软件操作小抄（支持 append / replace / delete）。"""
    key = (app_key or "").strip().lower()
    if not key:
        raise ValueError("需要指定软件名关键词")
    alias_norm = {
        "网易云": "cloudmusic",
        "网易云音乐": "cloudmusic",
        "b站": "bilibili",
        "哔哩哔哩": "bilibili",
    }
    key = alias_norm.get(key, key)
    cur = load_ui_playbooks()
    with _PLAYBOOK_LOCK:
        if mode == "delete":
            cur.pop(key, None)
        else:
            clean_tip = (tip or "").strip()[:320]
            if not clean_tip:
                raise ValueError("小抄内容不能为空")
            if mode == "replace" or key not in cur:
                cur[key] = clean_tip
            else:
                if clean_tip not in cur[key]:
                    cur[key] = (cur[key].rstrip("；;。") + "；" + clean_tip)[:500]
        PLUGIN_DATA_DIR.mkdir(parents=True, exist_ok=True)
        tmp = UI_PLAYBOOKS_PATH.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, UI_PLAYBOOKS_PATH)
    return cur


def match_ui_playbooks(task: str, app_hint: str, fg_win: WindowInfo | None) -> list[str]:
    """按当前任务与前台窗口匹配最相关的 1~2 条常用软件操作小抄。"""
    books = load_ui_playbooks()
    if not books:
        return []
    hay = f"{app_hint} {task} {(fg_win.title if fg_win else '')} {(fg_win.proc_name if fg_win else '')}".lower()
    alias_triggers: dict[str, tuple[str, ...]] = {
        "bilibili": ("bilibili", "b站", "哔哩哔哩"),
        "cloudmusic": ("cloudmusic", "网易云"),
        "kazumi": ("kazumi",),
    }
    matched: list[str] = []
    for k, tip in books.items():
        keys_to_check = alias_triggers.get(k, (k,))
        if any(tk in hay for tk in keys_to_check):
            matched.append(f"[{k}] {tip}")
        if len(matched) >= 2:
            break
    return matched


class Win32InputDriver:
    """Win32 原生输入驱动（SendInput + 安全剪贴板中文输入 + 窗口置顶）。可被测试替身注入。"""

    def _send_inputs(self, inputs: list[_INPUT]) -> None:
        if not inputs:
            return
        arr = (_INPUT * len(inputs))(*inputs)
        ctypes.windll.user32.SendInput(len(inputs), ctypes.byref(arr), ctypes.sizeof(_INPUT))

    def get_cursor_pos(self) -> tuple[int, int]:
        return get_cursor_pos()

    def move_mouse(self, px: int, py: int) -> None:
        ensure_dpi_aware()
        ax, ay = physical_to_abs_mouse(px, py)
        inp = _INPUT(type=INPUT_MOUSE)
        inp.union.mi = _MOUSEINPUT(
            dx=ax,
            dy=ay,
            mouseData=0,
            dwFlags=MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK,
            time=0,
            dwExtraInfo=0,
        )
        self._send_inputs([inp])
        time.sleep(0.03)

    def click(self, px: int, py: int, button: str = "left", clicks: int = 1) -> None:
        self.move_mouse(px, py)
        btn = (button or "left").strip().lower()
        if btn == "right":
            down_f, up_f = MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP
        elif btn == "middle":
            down_f, up_f = MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP
        else:
            down_f, up_f = MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP
        n = max(1, min(3, int(clicks or 1)))
        for idx in range(n):
            d_in = _INPUT(type=INPUT_MOUSE)
            d_in.union.mi = _MOUSEINPUT(dwFlags=down_f)
            u_in = _INPUT(type=INPUT_MOUSE)
            u_in.union.mi = _MOUSEINPUT(dwFlags=up_f)
            self._send_inputs([d_in])
            time.sleep(0.025)
            self._send_inputs([u_in])
            if idx + 1 < n:
                time.sleep(0.075)

    def drag(self, x1: int, y1: int, x2: int, y2: int, steps: int = 12) -> None:
        self.move_mouse(x1, y1)
        d_in = _INPUT(type=INPUT_MOUSE)
        d_in.union.mi = _MOUSEINPUT(dwFlags=MOUSEEVENTF_LEFTDOWN)
        self._send_inputs([d_in])
        time.sleep(0.05)
        n = max(4, min(30, int(steps)))
        for i in range(1, n + 1):
            t = i / float(n)
            cx = int(round(x1 + (x2 - x1) * t))
            cy = int(round(y1 + (y2 - y1) * t))
            self.move_mouse(cx, cy)
            time.sleep(0.015)
        u_in = _INPUT(type=INPUT_MOUSE)
        u_in.union.mi = _MOUSEINPUT(dwFlags=MOUSEEVENTF_LEFTUP)
        self._send_inputs([u_in])

    def scroll(self, px: int, py: int, delta_notches: int) -> None:
        self.move_mouse(px, py)
        notches = max(-20, min(20, int(delta_notches or 0)))
        if notches == 0:
            return
        wheel_val = int(notches * 120) & 0xFFFFFFFF
        inp = _INPUT(type=INPUT_MOUSE)
        inp.union.mi = _MOUSEINPUT(mouseData=wheel_val, dwFlags=MOUSEEVENTF_WHEEL)
        self._send_inputs([inp])

    def hotkey(self, combo: str) -> None:
        ensure_dpi_aware()
        parts = [p.strip().lower() for p in re.split(r"[+\s]+", combo or "") if p.strip()]
        vks: list[int] = []
        for p in parts:
            vk = VK_MAP.get(p)
            if vk is None and len(p) == 1:
                vk = VK_MAP.get(p.lower())
            if vk is not None:
                vks.append(vk)
        if not vks:
            raise ValueError(f"无法识别快捷键：{combo}")
        down_seq: list[_INPUT] = []
        up_seq: list[_INPUT] = []
        for vk in vks:
            flags = KEYEVENTF_EXTENDEDKEY if vk in EXTENDED_VKS else 0
            inp = _INPUT(type=INPUT_KEYBOARD)
            inp.union.ki = _KEYBDINPUT(wVk=vk, dwFlags=flags)
            down_seq.append(inp)
        for vk in reversed(vks):
            flags = KEYEVENTF_KEYUP | (KEYEVENTF_EXTENDEDKEY if vk in EXTENDED_VKS else 0)
            inp = _INPUT(type=INPUT_KEYBOARD)
            inp.union.ki = _KEYBDINPUT(wVk=vk, dwFlags=flags)
            up_seq.append(inp)
        self._send_inputs(down_seq)
        time.sleep(0.02)
        self._send_inputs(up_seq)

    @staticmethod
    def _clipboard_get_text() -> str | None:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        CF_UNICODETEXT = 13
        kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
        kernel32.GlobalLock.restype = ctypes.c_void_p
        kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
        user32.GetClipboardData.restype = wintypes.HGLOBAL
        for _ in range(6):
            if user32.OpenClipboard(None):
                break
            time.sleep(0.02)
        else:
            return None
        try:
            if not user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
                return None
            handle = user32.GetClipboardData(CF_UNICODETEXT)
            if not handle:
                return None
            ptr = kernel32.GlobalLock(handle)
            if not ptr:
                return None
            try:
                return ctypes.wstring_at(ptr)
            finally:
                kernel32.GlobalUnlock(handle)
        finally:
            user32.CloseClipboard()

    @staticmethod
    def _clipboard_set_text(text: str) -> bool:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        CF_UNICODETEXT = 13
        GMEM_MOVEABLE = 0x0002
        kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
        kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
        kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
        kernel32.GlobalLock.restype = ctypes.c_void_p
        kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
        user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
        user32.SetClipboardData.restype = wintypes.HANDLE

        data = (text + "\0").encode("utf-16-le")
        for _ in range(8):
            if user32.OpenClipboard(None):
                break
            time.sleep(0.025)
        else:
            return False
        try:
            user32.EmptyClipboard()
            hmem = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
            if not hmem:
                return False
            ptr = kernel32.GlobalLock(hmem)
            if not ptr:
                return False
            try:
                ctypes.memmove(ptr, data, len(data))
            finally:
                kernel32.GlobalUnlock(hmem)
            if not user32.SetClipboardData(CF_UNICODETEXT, hmem):
                return False
            return True
        finally:
            user32.CloseClipboard()

    def type_text(self, text: str, clear_first: bool = False, press_enter: bool = False) -> None:
        """通过剪贴板安全写入中文/Unicode 文本后 Ctrl+V，并在 120ms 后还原原剪贴板内容。"""
        if clear_first:
            self.hotkey("ctrl+a")
            time.sleep(0.05)
            self.hotkey("backspace")
            time.sleep(0.05)
        if text:
            prev = self._clipboard_get_text()
            ok = self._clipboard_set_text(text)
            if not ok:
                raise RuntimeError("剪贴板正被占用，暂时无法输入文本。")
            time.sleep(0.04)
            self.hotkey("ctrl+v")
            time.sleep(0.14)
            if prev is not None:
                self._clipboard_set_text(prev)
        if press_enter:
            time.sleep(0.08)
            self.hotkey("enter")

    def focus_window(self, query: str) -> tuple[bool, str]:
        q = (query or "").strip().lower()
        if not q:
            return False, "未指定要切换的窗口名。"
        wins = list_visible_windows(limit=40)
        best: WindowInfo | None = None
        was_hidden = False
        for w in wins:
            if q in w.title.lower() or q in w.proc_name.lower():
                best = w
                break
        if best is None:
            hidden = list_hidden_app_windows(q, limit=6)
            if hidden:
                best = hidden[0]
                was_hidden = True
        if best is None:
            return False, f"没找到标题或进程包含「{query}」的可见或托盘窗口。"
        sens = is_sensitive_window(best)
        if sens:
            return False, sens
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        SW_SHOW = 5
        SW_RESTORE = 9
        if was_hidden:
            user32.ShowWindow(best.hwnd, SW_SHOW)
            time.sleep(0.08)
        if best.is_minimized or was_hidden:
            user32.ShowWindow(best.hwnd, SW_RESTORE)
            time.sleep(0.12)
        # 用 AttachThreadInput 稳定切换前台，避免模拟裸 Alt 误触目标软件菜单栏
        cur_tid = kernel32.GetCurrentThreadId()
        fg_hwnd = user32.GetForegroundWindow()
        fg_tid = user32.GetWindowThreadProcessId(fg_hwnd, None) if fg_hwnd else 0
        attached = False
        try:
            if fg_tid and fg_tid != cur_tid:
                attached = bool(user32.AttachThreadInput(fg_tid, cur_tid, True))
            user32.BringWindowToTop(best.hwnd)
            user32.SetForegroundWindow(best.hwnd)
        finally:
            if attached:
                try:
                    user32.AttachThreadInput(fg_tid, cur_tid, False)
                except Exception:  # noqa: BLE001
                    pass
        time.sleep(0.25)
        tag = "托盘隐藏窗口" if was_hidden else "窗口"
        return True, f"已唤醒并切换到{tag}「{best.title[:50]}」({best.proc_name})"

    def launch_app(self, target: str) -> tuple[bool, str]:
        raw = (target or "").strip().strip("\"'")
        if not raw:
            return False, "未指定要打开的程序或网址。"
        if FORBIDDEN_LAUNCH_RE.search(raw):
            return False, "该启动目标命中生态安全红线，禁止执行。"
        mapped = APP_LAUNCH_ALIASES.get(raw.lower(), raw)
        if FORBIDDEN_LAUNCH_RE.search(mapped):
            return False, "该启动目标命中生态安全红线，禁止执行。"
        try:
            if re.match(r"^https?://", mapped, re.I):
                os.startfile(mapped)  # noqa: S606
                time.sleep(1.0)
                return True, f"已请求打开网址：{mapped}"
            if os.path.exists(mapped):
                os.startfile(mapped)  # noqa: S606
                time.sleep(1.0)
                return True, f"已请求启动：{mapped}"
            # 优先查全机开始菜单 & MSIX/Store 应用索引（完美支持 Kazumi 等 WindowsApps 应用）
            found = find_start_app(raw) or (find_start_app(mapped) if mapped != raw else None)
            if found is not None:
                app_name, app_id = found
                subprocess.Popen(
                    ["explorer.exe", f"shell:AppsFolder\\{app_id}"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                time.sleep(1.2)
                return True, f"已通过系统应用索引启动：{app_name}"
            subprocess.Popen(
                ["cmd", "/c", "start", "", mapped],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            time.sleep(1.0)
            return True, f"已请求启动：{mapped}"
        except Exception as exc:  # noqa: BLE001
            return False, f"启动「{mapped}」失败：{repr(exc)[:120]}"


# -------------------- 截屏、UIA 控件树提取与 Set-of-Mark 绘图 --------------------

def capture_monitor_image(monitor_index: int = 1) -> tuple[Image.Image, MonitorGeometry]:
    """用 mss 极速截取目标显示器（默认主屏 index=1），返回 (PIL RGB 图像, 物理几何)。"""
    ensure_dpi_aware()
    with mss.mss() as sct:
        mons = sct.monitors
        idx = monitor_index if 0 <= monitor_index < len(mons) else (1 if len(mons) > 1 else 0)
        m = mons[idx]
        raw = sct.grab(m)
        img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
        geom = MonitorGeometry(
            left=int(m["left"]),
            top=int(m["top"]),
            width=int(m["width"]),
            height=int(m["height"]),
        )
        return img, geom


def extract_uia_elements(
    mon: MonitorGeometry,
    hwnd: int | None = None,
    max_elements: int = 72,
    timeout_s: float = 0.9,
) -> list[UIElement]:
    """在当前前台窗口安全枚举可交互 Windows UIA 控件（工作线程独立初始化 COM，带硬时间上限）。"""
    if uia is None:
        return []
    ensure_dpi_aware()
    target_hwnd = hwnd or int(ctypes.windll.user32.GetForegroundWindow() or 0)
    if not target_hwnd:
        return []

    win_info = get_window_info(target_hwnd)
    if win_info is None:
        return []
    _, is_pet = _pid_proc_and_is_pet(win_info.pid)
    if _is_pet_or_overlay_window(target_hwnd, win_info.title, win_info.proc_name, is_pet):
        return []

    t0 = time.perf_counter()
    mon_area = max(1, mon.width * mon.height)
    raw_items: list[tuple[str, str, tuple[int, int, int, int]]] = []
    seen_boxes: list[tuple[int, int, int, int]] = []

    try:
        with uia.UIAutomationInitializerInThread():
            root = uia.ControlFromHandle(target_hwnd)
            if root is None:
                return []
            queue: list[tuple[Any, int]] = [(root, 0)]
            visited = 0
            while queue and len(raw_items) < max_elements * 2:
                if time.perf_counter() - t0 > timeout_s or visited > 650:
                    break
                ctrl, depth = queue.pop(0)
                visited += 1
                if depth > 10:
                    continue

                try:
                    ctype = str(getattr(ctrl, "ControlTypeName", "") or "")
                    rect = ctrl.BoundingRectangle
                    if rect is not None:
                        l = max(mon.left, int(rect.left))
                        t = max(mon.top, int(rect.top))
                        r = min(mon.right, int(rect.right))
                        b = min(mon.bottom, int(rect.bottom))
                        w, h = r - l, b - t
                        area = w * h
                        if w >= 8 and h >= 8 and area < mon_area * 0.85:
                            name = (getattr(ctrl, "Name", "") or "").strip().replace("\r", " ").replace("\n", " ")
                            is_inter = ctype in INTERACTIVE_UIA_TYPES
                            if is_inter and (name or ctype in ("EditControl", "ButtonControl", "SliderControl", "CheckBoxControl", "ComboBoxControl")):
                                # 去重高度重叠元素
                                dup = False
                                for sl, st, sr, sb in seen_boxes:
                                    if abs(l - sl) <= 6 and abs(t - st) <= 6 and abs(r - sr) <= 6 and abs(b - sb) <= 6:
                                        dup = True
                                        break
                                if not dup:
                                    seen_boxes.append((l, t, r, b))
                                    short_type = ctype.removesuffix("Control")
                                    raw_items.append((short_type, name[:50], (l, t, r, b)))
                except Exception:  # noqa: BLE001
                    pass

                try:
                    children = ctrl.GetChildren()
                    for ch in children[:60]:
                        queue.append((ch, depth + 1))
                except Exception:  # noqa: BLE001
                    continue
    except Exception as exc:  # noqa: BLE001
        logger.debug("[computer_use] UIA 枚举异常（降级网格模式）：%s", repr(exc)[:120])
        return []

    # 额外轻量扫描底部 Windows 任务栏 (Shell_TrayWnd) 按钮（最多 0.35s / 18 个，独立预留名额不被前台窗挤掉）
    tray_items: list[tuple[str, str, tuple[int, int, int, int]]] = []
    try:
        tray_hwnd = int(ctypes.windll.user32.FindWindowW("Shell_TrayWnd", None) or 0)
        if tray_hwnd and tray_hwnd != target_hwnd:
            t_tray = time.perf_counter()
            with uia.UIAutomationInitializerInThread():
                tray_root = uia.ControlFromHandle(tray_hwnd)
                if tray_root is not None:
                    tq: list[tuple[Any, int]] = [(tray_root, 0)]
                    t_vis = 0
                    while tq and len(tray_items) < 18:
                        if time.perf_counter() - t_tray > 0.25 or t_vis > 220:
                            break
                        ctrl, depth = tq.pop(0)
                        t_vis += 1
                        if depth > 7:
                            continue
                        try:
                            ctype = str(getattr(ctrl, "ControlTypeName", "") or "")
                            rect = ctrl.BoundingRectangle
                            if rect is not None and ctype in ("ButtonControl", "MenuItemControl"):
                                l = max(mon.left, int(rect.left))
                                t = max(mon.top, int(rect.top))
                                r = min(mon.right, int(rect.right))
                                b = min(mon.bottom, int(rect.bottom))
                                name = (getattr(ctrl, "Name", "") or "").strip().replace("\r", " ").replace("\n", " ")
                                if (r - l) >= 10 and (b - t) >= 10 and name:
                                    dup = any(
                                        abs(l - sl) <= 6 and abs(t - st) <= 6 and abs(r - sr) <= 6 and abs(b - sb) <= 6
                                        for sl, st, sr, sb in seen_boxes
                                    )
                                    if not dup:
                                        seen_boxes.append((l, t, r, b))
                                        tray_items.append(("TaskbarBtn", name[:45], (l, t, r, b)))
                        except Exception:  # noqa: BLE001
                            pass
                        try:
                            for ch in ctrl.GetChildren()[:45]:
                                tq.append((ch, depth + 1))
                        except Exception:  # noqa: BLE001
                            continue
    except Exception:  # noqa: BLE001
        pass

    # 按自上而下（16px 行带）、自左而右排序，为任务栏按钮保留独立名额
    raw_items.sort(key=lambda item: (item[2][1] // 16, item[2][0]))
    tray_items.sort(key=lambda item: item[2][0])
    fg_cap = max(8, max_elements - len(tray_items))
    merged = raw_items[:fg_cap] + tray_items
    elements: list[UIElement] = []
    for idx, (short_type, name, box) in enumerate(merged[:max_elements], start=1):
        elements.append(UIElement(elem_id=idx, control_type=short_type, name=name, rect=box))
    return elements


def _load_font(size: int = 13) -> ImageFont.ImageFont | ImageFont.FreeTypeFont:
    for path in (
        r"C:\Windows\Fonts\consolab.ttf",
        r"C:\Windows\Fonts\arialbd.ttf",
        r"C:\Windows\Fonts\msyhbd.ttc",
        r"C:\Windows\Fonts\segoeui.ttf",
    ):
        if os.path.isfile(path):
            try:
                return ImageFont.truetype(path, size=size)
            except Exception:  # noqa: BLE001
                continue
    return ImageFont.load_default()


# -------------------- 常驻 RapidOCR (ONNX CPU, 0 显存) 主引擎 + WinRT OCR 兜底 --------------------

_RAPID_OCR_LOCK = threading.Lock()
_RAPID_OCR_ENGINE: Any = None
_RAPID_OCR_FAILED = False


def _get_rapid_ocr():
    global _RAPID_OCR_ENGINE, _RAPID_OCR_FAILED
    if _RAPID_OCR_ENGINE is not None:
        return _RAPID_OCR_ENGINE
    if _RAPID_OCR_FAILED:
        return None
    with _RAPID_OCR_LOCK:
        if _RAPID_OCR_ENGINE is not None:
            return _RAPID_OCR_ENGINE
        if _RAPID_OCR_FAILED:
            return None
        try:
            from rapidocr_onnxruntime import RapidOCR  # type: ignore

            _RAPID_OCR_ENGINE = RapidOCR()
            return _RAPID_OCR_ENGINE
        except Exception as exc:  # noqa: BLE001
            _RAPID_OCR_FAILED = True
            logger.debug("[computer_use] RapidOCR 初始化失败，回落 WinRT OCR：%s", repr(exc)[:100])
            return None


def _rapid_ocr_extract_sync(
    raw_img: Image.Image, mon: MonitorGeometry, max_items: int = 90
) -> list[tuple[str, tuple[int, int, int, int]]] | None:
    """使用常驻 CPU RapidOCR (PP-OCR ONNX) 提取中文 UI 暗色/小字精确框（加锁防并发竞态，失败返回 None 触发 WinRT 回退）。"""
    engine = _get_rapid_ocr()
    if engine is None:
        return None
    try:
        import numpy as np  # type: ignore

        scale = 1.0
        src = raw_img
        if src.width > 1600:
            scale = 1600.0 / float(src.width)
            src = src.resize((1600, max(1, int(round(src.height * scale)))), Image.Resampling.BILINEAR)
        arr = np.asarray(src.convert("RGB"))
        with _RAPID_OCR_LOCK:
            res, _ = engine(arr)
        if not res:
            return []
        inv = 1.0 / scale
        max_x = mon.left + mon.width
        max_y = mon.top + mon.height
        clusters: list[tuple[str, tuple[int, int, int, int]]] = []
        for item in res:
            if not item or len(item) < 3:
                continue
            pts, txt, conf = item[0], str(item[1] or "").strip(), float(item[2] or 0.0)
            if not txt or conf < 0.45:
                continue
            xs = [float(p[0]) for p in pts]
            ys = [float(p[1]) for p in pts]
            pl = max(mon.left, min(max_x, mon.left + int(round(min(xs) * inv))))
            pt = max(mon.top, min(max_y, mon.top + int(round(min(ys) * inv))))
            pr = max(mon.left, min(max_x, mon.left + int(round(max(xs) * inv))))
            pb = max(mon.top, min(max_y, mon.top + int(round(max(ys) * inv))))
            if pr - pl >= 6 and pb - pt >= 6:
                clusters.append((txt[:48], (pl, pt, pr, pb)))
                if len(clusters) >= max_items:
                    break
        return clusters
    except Exception as exc:  # noqa: BLE001
        logger.debug("[computer_use] RapidOCR 执行失败，回落 WinRT OCR：%s", repr(exc)[:100])
        return None


def _ocr_extract_sync(raw_img: Image.Image, mon: MonitorGeometry, lang_tag: str = "zh-Hans-CN", max_items: int = 90) -> list[tuple[str, tuple[int, int, int, int]]]:
    """优先使用常驻 CPU RapidOCR (ONNX)，不可用或异常时自动回落 Windows 11 原生 WinRT OCR。"""
    rapid_res = _rapid_ocr_extract_sync(raw_img, mon, max_items=max_items)
    if rapid_res is not None:
        return rapid_res
    try:
        from winrt.windows.globalization import Language
        from winrt.windows.graphics.imaging import BitmapPixelFormat, SoftwareBitmap
        from winrt.windows.media.ocr import OcrEngine
        from winrt.windows.storage.streams import DataWriter
    except Exception:  # noqa: BLE001
        return []

    async def _run() -> list[tuple[str, tuple[int, int, int, int]]]:
        # 超过 1920 宽适度缩放到 1600 做 OCR（提速 40% 且汉字精度极高），再映射回物理像素
        scale = 1.0
        src = raw_img
        if src.width > 1600:
            scale = 1600.0 / float(src.width)
            src = src.resize((1600, max(1, int(round(src.height * scale)))), Image.Resampling.BILINEAR)
        rgba = src.convert("RGBA")
        w, h = rgba.size
        writer = DataWriter()
        writer.write_bytes(rgba.tobytes())
        buf = writer.detach_buffer()
        sbmp = SoftwareBitmap.create_copy_from_buffer(buf, BitmapPixelFormat.RGBA8, w, h)

        engine = None
        try:
            lang = Language(lang_tag)
            if OcrEngine.is_language_supported(lang):
                engine = OcrEngine.try_create_from_language(lang)
        except Exception:  # noqa: BLE001
            engine = None
        if engine is None:
            engine = OcrEngine.try_create_from_user_profile_languages()
        if engine is None:
            return []

        res = await engine.recognize_async(sbmp)
        inv = 1.0 / scale
        clusters: list[tuple[str, tuple[int, int, int, int]]] = []
        for line in res.lines:
            words = list(line.words)
            if not words:
                continue
            groups: list[list[Any]] = [[words[0]]]
            for wd in words[1:]:
                prev = groups[-1][-1]
                prev_r = prev.bounding_rect.x + prev.bounding_rect.width
                gap = wd.bounding_rect.x - prev_r
                ref_h = max(prev.bounding_rect.height, wd.bounding_rect.height, 12.0)
                if gap > ref_h * 1.35:
                    groups.append([wd])
                else:
                    groups[-1].append(wd)
            for grp in groups:
                l = min(x.bounding_rect.x for x in grp)
                t = min(x.bounding_rect.y for x in grp)
                r = max(x.bounding_rect.x + x.bounding_rect.width for x in grp)
                b = max(x.bounding_rect.y + x.bounding_rect.height for x in grp)
                texts = [str(x.text or "").strip() for x in grp if str(x.text or "").strip()]
                if not texts:
                    continue
                joined = "".join(texts) if any("\u4e00" <= ch <= "\u9fff" for ch in "".join(texts)) else " ".join(texts)
                pl = mon.left + int(round(l * inv))
                pt = mon.top + int(round(t * inv))
                pr = mon.left + int(round(r * inv))
                pb = mon.top + int(round(b * inv))
                if pr - pl >= 6 and pb - pt >= 6:
                    clusters.append((joined[:48], (pl, pt, pr, pb)))
                    if len(clusters) >= max_items:
                        return clusters
        return clusters

    try:
        loop = asyncio.new_event_loop()
        try:
            return loop.run_until_complete(_run())
        finally:
            loop.close()
    except Exception as exc:  # noqa: BLE001
        logger.debug("[computer_use] WinRT OCR 跳过：%s", repr(exc)[:100])
        return []


def find_ocr_text_box(
    clusters: list[tuple[str, tuple[int, int, int, int]]],
    query: str,
    occurrence: int = 1,
) -> tuple[str, tuple[int, int, int, int]] | None:
    """在 OCR 文字簇中按 3 级精度匹配目标按钮文本，支持 occurrence（第 N 次出现）。"""
    q = (query or "").strip().lower()
    if not q or not clusters:
        return None
    q_ns = re.sub(r"\s+", "", q)
    exact: list[tuple[str, tuple[int, int, int, int]]] = []
    sub: list[tuple[str, tuple[int, int, int, int]]] = []
    for txt, rect in clusters:
        tl = txt.lower()
        t_ns = re.sub(r"\s+", "", tl)
        if tl == q or t_ns == q_ns:
            exact.append((txt, rect))
        elif q in tl or (q_ns and q_ns in t_ns):
            sub.append((txt, rect))
    pool = exact if exact else sub
    if not pool:
        return None
    idx = max(0, min(len(pool) - 1, int(occurrence or 1) - 1))
    return pool[idx]


def merge_ocr_into_elements(
    uia_elements: list[UIElement],
    ocr_clusters: list[tuple[str, tuple[int, int, int, int]]],
    max_elements: int = 72,
    max_ocr_add: int = 26,
) -> list[UIElement]:
    """当界面缺乏原生 UIA 控件时，将简短 OCR 文字按钮补进编号体系供 click_elem 直接点击。"""
    if not ocr_clusters:
        return uia_elements
    out = list(uia_elements)
    existing = [el.rect for el in out]
    next_id = (max(el.elem_id for el in out) + 1) if out else 1
    added = 0
    for txt, rect in ocr_clusters:
        if len(out) >= max_elements or added >= max_ocr_add:
            break
        clean = txt.strip()
        if len(clean) < 1 or len(clean) > 16:
            continue
        # 跳过纯标点或过小的误识别噪点
        if not re.search(r"[\u4e00-\u9fffA-Za-z0-9]", clean):
            continue
        l, t, r, b = rect
        dup = any(abs(l - sl) <= 10 and abs(t - st) <= 10 and abs(r - sr) <= 10 and abs(b - sb) <= 10 for sl, st, sr, sb in existing)
        if dup:
            continue
        existing.append(rect)
        out.append(UIElement(elem_id=next_id, control_type="OcrText", name=clean, rect=rect))
        next_id += 1
        added += 1
    return out


def render_som_image(
    raw_img: Image.Image,
    mon: MonitorGeometry,
    elements: list[UIElement],
    draw_grid: bool = False,
    max_width: int = 1280,
    highlight_box: tuple[int, int, int, int] | None = None,
    highlight_label: str = "",
    last_click_pos: tuple[int, int] | None = None,
) -> Image.Image:
    """绘制 Set-of-Mark 红框编号图；浏览器/Electron 或元素稀少或 draw_grid=True 时自动叠加 0..1000 归一化坐标网格。"""
    img = raw_img.copy()
    scale = 1.0
    if img.width > max_width:
        scale = max_width / float(img.width)
        img = img.resize((max_width, max(1, int(round(img.height * scale)))), Image.Resampling.LANCZOS)

    draw = ImageDraw.Draw(img, "RGBA")
    font = _load_font(13)
    grid_font = _load_font(12)

    if draw_grid:
        w, h = img.size
        for k in range(100, 1000, 100):
            gx = int(round(w * k / 1000.0))
            gy = int(round(h * k / 1000.0))
            draw.line([(gx, 0), (gx, h)], fill=(0, 210, 255, 78), width=1)
            draw.line([(0, gy), (w, gy)], fill=(0, 210, 255, 78), width=1)
            # 顶部/左侧坐标刻度标签
            draw.rectangle([gx + 2, 2, gx + 32, 18], fill=(0, 0, 0, 180))
            draw.text((gx + 4, 3), str(k), fill=(0, 240, 255, 255), font=grid_font)
            draw.rectangle([2, gy + 2, 32, gy + 18], fill=(0, 0, 0, 180))
            draw.text((4, gy + 3), str(k), fill=(0, 240, 255, 255), font=grid_font)

    for el in elements:
        l = int(round((el.rect[0] - mon.left) * scale))
        t = int(round((el.rect[1] - mon.top) * scale))
        r = int(round((el.rect[2] - mon.left) * scale))
        b = int(round((el.rect[3] - mon.top) * scale))
        l, t = max(0, l), max(0, t)
        r, b = min(img.width - 1, r), min(img.height - 1, b)
        if r <= l or b <= t:
            continue
        is_ocr = el.control_type == "OcrText"
        outline_col = (255, 160, 0, 225) if is_ocr else (255, 42, 42, 235)
        draw.rectangle([l, t, r, b], outline=outline_col, width=2)
        tag = str(el.elem_id)
        tw = max(16, 8 * len(tag) + 6)
        th = 16
        tx = max(0, min(img.width - tw - 1, l))
        ty = max(0, t - th) if t >= th else t
        draw.rectangle([tx, ty, tx + tw, ty + th], fill=(15, 15, 15, 225), outline=outline_col, width=1)
        draw.text((tx + 3, ty + 1), tag, fill=(255, 255, 255, 255), font=font)

    # 上一步落点绿色十字准星（仅绘在规划图上供视觉纠偏，不出现在发回 QQ 的终态图）
    if last_click_pos is not None:
        cx = max(0, min(img.width - 1, int(round((last_click_pos[0] - mon.left) * scale))))
        cy = max(0, min(img.height - 1, int(round((last_click_pos[1] - mon.top) * scale))))
        r_c = 11
        draw.ellipse([cx - r_c, cy - r_c, cx + r_c, cy + r_c], outline=(0, 255, 102, 255), width=2)
        draw.line([(cx - 16, cy), (cx + 16, cy)], fill=(0, 255, 102, 255), width=2)
        draw.line([(cx, cy - 16), (cx, cy + 16)], fill=(0, 255, 102, 255), width=2)
        lx = min(img.width - 38, cx + 13)
        ly = max(2, cy - 14)
        draw.rectangle([lx, ly, lx + 34, ly + 15], fill=(0, 40, 15, 215), outline=(0, 255, 102, 255), width=1)
        draw.text((lx + 3, ly + 1), "LAST", fill=(0, 255, 120, 255), font=grid_font)

    if highlight_box is not None:
        hl = max(0, int(round((highlight_box[0] - mon.left) * scale)))
        ht = max(0, int(round((highlight_box[1] - mon.top) * scale)))
        hr = min(img.width - 1, int(round((highlight_box[2] - mon.left) * scale)))
        hb = min(img.height - 1, int(round((highlight_box[3] - mon.top) * scale)))
        draw.rectangle([hl, ht, hr, hb], outline=(255, 20, 20, 255), fill=(255, 20, 20, 48), width=4)
        if highlight_label:
            lbl = highlight_label[:36]
            lw = min(img.width - 8, max(80, len(lbl) * 12 + 12))
            ly = max(0, ht - 22)
            draw.rectangle([hl, ly, min(img.width - 1, hl + lw), ly + 20], fill=(200, 15, 15, 240))
            draw.text((hl + 4, ly + 2), lbl, fill=(255, 255, 255, 255), font=font)

    return img.convert("RGB")


def render_zoom_region_image(
    raw_img: Image.Image,
    nx1: float,
    ny1: float,
    nx2: float,
    ny2: float,
    target_width: int = 1200,
) -> Image.Image:
    """从原始高分截图中裁切局部归一化区域 [nx1, ny1, nx2, ny2] 放大，并叠加全局 0..1000 坐标刻度。"""
    x1 = max(0.0, min(980.0, float(nx1)))
    y1 = max(0.0, min(980.0, float(ny1)))
    x2 = max(x1 + 20.0, min(1000.0, float(nx2)))
    y2 = max(y1 + 20.0, min(1000.0, float(ny2)))

    px1 = int(round(raw_img.width * x1 / 1000.0))
    py1 = int(round(raw_img.height * y1 / 1000.0))
    px2 = max(px1 + 10, int(round(raw_img.width * x2 / 1000.0)))
    py2 = max(py1 + 10, int(round(raw_img.height * y2 / 1000.0)))

    crop = raw_img.crop((px1, py1, px2, py2))
    scale = min(2.5, target_width / float(max(1, crop.width)))
    if scale > 1.05 or crop.width > target_width:
        nw = max(1, int(round(crop.width * scale)))
        nh = max(1, int(round(crop.height * scale)))
        crop = crop.resize((nw, nh), Image.Resampling.LANCZOS)

    draw = ImageDraw.Draw(crop, "RGBA")
    font = _load_font(12)
    w, h = crop.size
    steps = 5
    for i in range(1, steps):
        frac = i / float(steps)
        gx = int(round(w * frac))
        gy = int(round(h * frac))
        glob_x = int(round(x1 + (x2 - x1) * frac))
        glob_y = int(round(y1 + (y2 - y1) * frac))
        draw.line([(gx, 0), (gx, h)], fill=(255, 220, 0, 140), width=1)
        draw.line([(0, gy), (w, gy)], fill=(255, 220, 0, 140), width=1)
        draw.rectangle([gx + 2, 2, gx + 34, 18], fill=(0, 0, 0, 200))
        draw.text((gx + 4, 3), str(glob_x), fill=(255, 235, 60, 255), font=font)
        draw.rectangle([2, gy + 2, 34, gy + 18], fill=(0, 0, 0, 200))
        draw.text((4, gy + 3), str(glob_y), fill=(255, 235, 60, 255), font=font)
    return crop.convert("RGB")


def _image_diff_score(img_a: Image.Image, img_b: Image.Image) -> float:
    """计算两张截图 32×32 灰度缩略图平均像素差（用于检测画面是否静止停滞）。"""
    try:
        a = img_a.convert("L").resize((32, 32), Image.Resampling.BILINEAR)
        b = img_b.convert("L").resize((32, 32), Image.Resampling.BILINEAR)
        diff = ImageChops.difference(a, b)
        vals = list(diff.getdata())
        return sum(vals) / float(max(1, len(vals)))
    except Exception:  # noqa: BLE001
        return 10.0


def _cleanup_old_cu_pngs(outbox_dir: str, ttl_seconds: float = 86400.0) -> None:
    now = time.time()
    try:
        for ent in os.scandir(outbox_dir):
            if ent.is_file() and ent.name.startswith("screen-cu-") and ent.name.endswith(".png"):
                if now - ent.stat().st_mtime > ttl_seconds:
                    os.remove(ent.path)
    except OSError:
        pass


def save_clean_screenshot(raw_img: Image.Image, outbox_dir: str, prefix: str = "screen-cu-final", max_width: int = 1600) -> str:
    os.makedirs(outbox_dir, exist_ok=True)
    _cleanup_old_cu_pngs(outbox_dir)
    img = raw_img.copy()
    if img.width > max_width:
        ratio = max_width / float(img.width)
        img = img.resize((max_width, max(1, int(round(img.height * ratio)))), Image.Resampling.LANCZOS)
    name = f"{prefix}-{datetime.now().strftime('%Y%m%d-%H%M%S')}.png"
    out_path = os.path.join(outbox_dir, name)
    img.save(out_path, format="PNG", optimize=True)
    return out_path


# -------------------- 高危 UI 动作守卫 --------------------

def check_high_risk_action(
    act: dict[str, Any],
    elem_map: dict[int, UIElement],
    fg_win: WindowInfo | None,
    confirmed_high_risk: bool = False,
) -> tuple[str | None, tuple[int, int, int, int] | None]:
    """检查本次即将执行的 UI 动作是否高危或属于聊天软件发送消息。命中返回 (原因, 物理高亮框)。"""
    if confirmed_high_risk:
        return None, None

    kind = str(act.get("action") or "").strip().lower()
    reason_text = str(act.get("reason") or "")
    typed_text = str(act.get("text") or "")
    keys_text = str(act.get("keys") or "").strip().lower()

    el: UIElement | None = None
    elem_name = ""
    box: tuple[int, int, int, int] | None = None
    if "id" in act:
        try:
            el = elem_map.get(int(act["id"]))
        except Exception:  # noqa: BLE001
            el = None
        if el is not None:
            elem_name = el.name
            box = el.rect

    combined = f"{elem_name} {reason_text} {typed_text}"
    if kind in ("click_elem", "click_text", "type_elem", "type_text", "click_norm", "hotkey", "drag_norm"):
        m = HIGH_RISK_UI_RE.search(combined)
        if m:
            return f"该桌面操作涉及高危/不可逆动作（「{m.group(0)}」：{elem_name or typed_text or reason_text[:40]}）", box

    # 聊天软件发消息二次确认保护（防误发给非主人联系人或群聊）
    fg_proc = (fg_win.proc_name or "").lower() if fg_win else ""
    if fg_proc in CHAT_APP_PROCS:
        if kind == "click_elem" and elem_name and CHAT_SEND_UI_RE.search(elem_name):
            return f"即将在聊天软件（{fg_proc}）中点击「{elem_name}」发出消息", box
        if kind == "click_text" and typed_text and CHAT_SEND_UI_RE.search(typed_text):
            return f"即将在聊天软件（{fg_proc}）中点击文字「{typed_text}」发出消息", box
        if kind == "click_norm" and CHAT_SEND_UI_RE.search(reason_text):
            return f"即将在聊天软件（{fg_proc}）中发送消息（{reason_text[:40]}）", box
        if kind in ("type_elem", "type_text") and bool(act.get("press_enter")):
            return f"即将在聊天软件（{fg_proc}）中输入并回车发送消息", box
        if kind == "hotkey" and keys_text in ("enter", "return", "ctrl+enter", "alt+s"):
            return f"即将在聊天软件（{fg_proc}）中按 {keys_text} 发送消息", box

    return None, None


# -------------------- 视觉规划层（agy stream-json 主用 + 百炼 ds1214 high 备援） --------------------

def _load_dashscope_endpoint(model_override: str = "") -> tuple[str, str, str]:
    """安全读取 DashScope api_base / key / 视觉规划模型名（绝不打印或外泄 key）。"""
    api_base = "https://dashscope.aliyuncs.com/compatible-mode/v1"
    api_key = os.environ.get("DASHSCOPE_API_KEY", "").strip()
    model_name = (model_override or "").strip() or "qwen3-vl-plus"
    try:
        if CMD_CONFIG_PATH.is_file():
            cfg = json.loads(CMD_CONFIG_PATH.read_text(encoding="utf-8-sig"))
            for src in cfg.get("provider_sources") or []:
                if isinstance(src, dict) and src.get("id") == "dashscope":
                    b = str(src.get("api_base") or "").strip().rstrip("/")
                    if b:
                        api_base = b
                    if not api_key:
                        ks = src.get("key") or []
                        k = ks[0] if isinstance(ks, list) and ks else ks
                        if isinstance(k, str) and k.strip():
                            api_key = k.strip()
                    break
    except Exception as exc:  # noqa: BLE001
        logger.warning("[computer_use] 读取 DashScope 配置异常：%s", repr(exc)[:100])
    return api_base, api_key, model_name


def _record_cu_usage(
    usage_dict: dict[str, Any] | None,
    provider_id: str = "dashscope/deepseek-v4.1-flash-1214-vision",
) -> None:
    if not isinstance(usage_dict, dict):
        return
    try:
        prompt_tok = int(usage_dict.get("prompt_tokens") or 0)
        details = usage_dict.get("prompt_tokens_details") or {}
        cached_tok = int(details.get("cached_tokens") or 0) if isinstance(details, dict) else 0
        other_in = max(0, prompt_tok - cached_tok)
        out_tok = int(usage_dict.get("completion_tokens") or 0)
        if other_in + cached_tok + out_tok <= 0:
            return
        row = {
            "ts": time.time(),
            "provider": provider_id,
            "model": "vision",
            "input_other": other_in,
            "input_cached": cached_tok,
            "output": out_tok,
        }
        USAGE_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with _USAGE_LOCK:
            with USAGE_LOG_PATH.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        pass


CU_SYSTEM_PROMPT = """你是一个运行在 Windows 11 桌面上的精准 GUI 操控规划器。每一步你会看到：
1. 当前屏幕截图（带红色编号框 [1..N]；浏览器/客户端与局部放大图会叠加 0..1000 蓝色/黄色归一化坐标网格）；
2. 前台窗口信息、可见窗口列表、可交互控件列表（[id] Type "Name"）以及此前已执行的步骤记录。

你的目标是用最少、最稳的步骤精准完成任务。每一步**只能输出一个严格合法的 JSON 对象**（不要输出任何额外解释、file:// 链接或代码块围栏），支持单步动作或**连续宏动作序列**（当接下来 2~4 个微动作确定不需要看中间新页面时，强烈推荐合并在一次返回里以大幅提速）：
- 单步动作格式：{"action":"click_elem","id":12,"button":"left","clicks":1,"reason":"点击播放按钮"}
- 连续宏动作格式（最多 4 个动作，如“点搜索框+输入+等加载”或“Ctrl+L+输网址回车+等加载”）：
  {"actions":[{"action":"hotkey","keys":"ctrl+l","reason":"聚焦地址栏"},{"action":"type_text","text":"https://search.bilibili.com/all?keyword=Fate/Zero","press_enter":true,"reason":"直达B站搜索"},{"action":"wait","seconds":2.0,"reason":"等页面加载"}]}

支持的动作类型：
- 点击编号控件（含红框 UIA/任务栏与橙框 OCR 文字）：{"action":"click_elem","id":12,"button":"left","clicks":1,"reason":"点击播放按钮"}
- 按屏幕文字精确点击（原生 OCR 定位，特别适合 Flutter/网页里的文字按钮）：{"action":"click_text","text":"MXdm","occurrence":1,"button":"left","clicks":1,"reason":"点击MXdm播放源"}
- 在编号输入框输入文字：{"action":"type_elem","id":5,"text":"稻香","clear_first":true,"press_enter":true,"reason":"搜索歌曲"}
- 直接在当前焦点输入文字：{"action":"type_text","text":"内容","clear_first":false,"press_enter":false,"reason":"输入文本"}
- 按归一化坐标点击(0..1000)：{"action":"click_norm","x":520,"y":310,"button":"left","clicks":1,"reason":"点击图标"}
- 拖拽(0..1000)：{"action":"drag_norm","x1":200,"y1":500,"x2":600,"y2":500,"reason":"拖动进度条"}
- 滚轮滚动(delta正向上负向下)：{"action":"scroll","x":500,"y":500,"delta":-5,"reason":"向下滚动列表"}
- 快捷键：{"action":"hotkey","keys":"ctrl+l","reason":"聚焦地址栏"}
- 切换已有窗口：{"action":"focus_window","query":"网易云音乐","reason":"切到网易云"}
- 启动程序或打开网址：{"action":"launch_app","target":"https://www.bilibili.com","reason":"打开B站"}
- 局部放大高分屏区域(0..1000)以看清小按钮：{"action":"zoom_region","x1":700,"y1":850,"x2":1000,"y2":1000,"reason":"放大右下角托盘"}
- 等待页面加载：{"action":"wait","seconds":2.0,"reason":"等待网页加载"}
- 确认任务已视觉验证完成：{"action":"done","summary":"已在网易云搜索并开始播放《稻香》"}
- 需要主人介入(如验证码/登录/权限弹窗)：{"action":"ask_user","summary":"需要主人手动完成扫码登录"}

关键原则：
1. 优先用 click_elem / type_elem / click_text（红框为 UIA 与任务栏按钮，橙框为原生 OCR 文字按钮，像素级精准）；若目标无编号框再对照蓝色 0..1000 网格刻度用 click_norm。画面上绿色十字「LAST」标出了你上一轮点击的实际落点，若上次点偏可直接参考绿十字精准纠偏。
2. 善用 actions 宏序列合并确定步骤（如：点搜索框+type_text+enter+wait 2.0s；Ctrl+L+输搜索网址+enter+wait 2.0s），大幅减少来回截屏次数；但凡需要看清跳转后新画面才能决定下一步坐标时，不要盲猜后续点击，**严禁在点击任务栏图标后紧跟 hotkey "esc"**（会直接把刚唤起的窗口关掉）。
3. 切窗优先用 focus_window（支持直接唤醒藏在系统托盘里的 Kazumi/微信/网易云等隐藏窗口），不要反复死点同一个「已固定」任务栏图标；若某动作执行后画面没变，下一轮必须立刻换策略。
4. 浏览器搜索提速：优先用 actions 一次性 hotkey "ctrl+l" + type_text(press_enter=true) 跳转搜索结果页（如 https://search.bilibili.com/all?keyword=关键词、https://www.baidu.com/s?wd=关键词、https://github.com/search?q=关键词）。
5. 视频网站播放状态识别：B站/YouTube 等进入播放页后默认会自动播放且底部控制条会自动隐藏——只需看浏览器顶部标签页是否有小喇叭声音图标或画面是否有滚动弹幕即可判断正在播放，切勿浪费步数 zoom_region 放大隐藏控制条；仅当任务明确要求“暂停/不要播放”时才点击播放器中心或按 space 暂停。
6. 连续两步画面没变化时，必须更换策略（改用快捷键、click_norm、focus_window 或 zoom_region），切勿原地重复死点。
7. 绝不处理验证码、密码输入、支付付款，遇到立即返回 ask_user。
8. 一旦从当前截图中确认目标已达成，立刻返回 done 并用简短中文说明结果。"""


def _parse_dsml_invoke(raw_text: str) -> dict[str, Any] | None:
    """兼容 DeepSeek v4.1 偶发吐出的 <｜DSML｜ invoke name="..."> XML 工具调用格式。"""
    if "DSML" not in (raw_text or "") and "invoke" not in (raw_text or ""):
        return None
    m_inv = re.search(r'invoke\s+name\s*=\s*"([^"]+)"[^>]*>(.*?)</[^>]*invoke>', raw_text, re.S | re.I)
    if not m_inv:
        m_inv = re.search(r'invoke\s+name\s*=\s*"([^"]+)"[^>]*>(.*)', raw_text, re.S | re.I)
    if not m_inv:
        return None
    action_name = m_inv.group(1).strip()
    body = m_inv.group(2)
    out: dict[str, Any] = {"action": action_name}
    for pm in re.finditer(
        r'parameter\s+name\s*=\s*"([^"]+)"(?:\s+string\s*=\s*"(true|false)")?[^>]*>(.*?)</[^>]*parameter>',
        body,
        re.S | re.I,
    ):
        key = pm.group(1).strip()
        is_str = (pm.group(2) or "true").lower() == "true"
        val_raw = pm.group(3).strip()
        if not is_str:
            try:
                out[key] = json.loads(val_raw)
                continue
            except Exception:  # noqa: BLE001
                pass
        out[key] = val_raw
    return out if out.get("action") else None


def _parse_json_action(raw_text: str) -> dict[str, Any]:
    s = (raw_text or "").strip()
    if s.startswith("```"):
        s = re.sub(r"^```(?:json)?\s*", "", s, flags=re.I)
        s = re.sub(r"\s*```$", "", s)
    try:
        obj = json.loads(s)
        if isinstance(obj, dict) and (obj.get("action") or isinstance(obj.get("actions"), list)):
            return obj
    except Exception:  # noqa: BLE001
        pass
    # 扫描所有平衡 JSON 对象，优先取包含 "action" 或 "actions" 字段的最后一个对象
    dec = json.JSONDecoder()
    candidates: list[dict[str, Any]] = []
    idx = 0
    while idx < len(s):
        pos = s.find("{", idx)
        if pos < 0:
            break
        try:
            obj, end = dec.raw_decode(s, pos)
            if isinstance(obj, dict):
                candidates.append(obj)
            idx = max(pos + 1, end)
        except Exception:  # noqa: BLE001
            idx = pos + 1
    for cand in reversed(candidates):
        if cand.get("action") or isinstance(cand.get("actions"), list):
            return cand
    if candidates:
        return candidates[-1]
    dsml = _parse_dsml_invoke(s)
    if dsml is not None:
        return dsml
    raise ValueError(f"模型未返回有效 JSON 动作：{s[:160]}")


def _kill_proc_tree_sync(proc: subprocess.Popen | None) -> None:
    if proc is None or proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=8,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        else:
            proc.kill()
    except Exception:  # noqa: BLE001
        try:
            proc.kill()
        except Exception:  # noqa: BLE001
            pass


class AgyStreamPlanner:
    """常驻反重力 CLI（stream-json）纯只读视觉规划器，内置工具防火墙（仅放行 read_file/view_file）。"""

    def __init__(
        self,
        agy_exe: str = str(Path.home() / r"AppData\Local\agy\bin\agy.exe"),
        model: str = "gemini-helium-high",
        agy_project: str = "",
        workdir: str = r"E:\角色的工作站",
        turn_timeout_s: float = 26.0,
    ) -> None:
        self.agy_exe = agy_exe
        self.model = (model or "gemini-helium-high").strip()
        # 控屏视觉规划器保持无云端项目绑定，启动更快且避免拉取项目元数据卡顿
        self.agy_project = ""
        self.workdir = workdir if os.path.isdir(workdir) else os.getcwd()
        self.turn_timeout_s = max(15.0, float(turn_timeout_s))
        self._tmp_dir: str = ""
        self._proc: subprocess.Popen | None = None
        self._stderr_lines: list[str] = []
        self._turn_idx: int = 0
        self._closed: bool = False

    def _start(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            return
        if not self.agy_exe or not os.path.isfile(self.agy_exe):
            raise RuntimeError(f"找不到反重力 CLI：{self.agy_exe}")
        self._tmp_dir = tempfile.mkdtemp(prefix="dfy_cu_frames_")
        cmd = [
            self.agy_exe,
            "--model", self.model,
            "--dangerously-skip-permissions",
            "--disable-slash-commands",
            "--input-format", "stream-json",
            "--output-format", "stream-json",
            "--add-dir", self._tmp_dir,
            "--print-timeout", f"{int(self.turn_timeout_s)}s",
        ]
        if self.agy_project:
            cmd.extend(["--project", self.agy_project])

        env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("ANTIGRAVITY_CONVERSATION_ID", "ANTIGRAVITY_LS_ADDRESS", "ANTIGRAVITY_CSRF_TOKEN")
        }
        self._proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=self.workdir,
            env=env,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        assert self._proc.stderr is not None

        def _drain_stderr() -> None:
            assert self._proc is not None and self._proc.stderr is not None
            for raw in self._proc.stderr:
                line = raw.decode("utf-8", errors="replace").strip()
                if line:
                    self._stderr_lines.append(line)
                    if len(self._stderr_lines) > 30:
                        self._stderr_lines.pop(0)
                    if AGY_AUTH_OR_QUOTA_RE.search(line):
                        _kill_proc_tree_sync(self._proc)
                        break

        threading.Thread(target=_drain_stderr, daemon=True).start()

    def plan(self, img: Image.Image, user_prompt: str) -> dict[str, Any]:
        if self._closed:
            raise RuntimeError("AgyStreamPlanner 已关闭")
        self._start()
        assert self._proc is not None and self._proc.stdin is not None and self._proc.stdout is not None
        self._turn_idx += 1

        frame_path = os.path.join(self._tmp_dir, f"step_{self._turn_idx:02d}.jpg")
        img.save(frame_path, format="JPEG", quality=86, optimize=True)

        if self._turn_idx == 1:
            content = (
                f"{CU_SYSTEM_PROMPT}\n\n"
                "【严格只读防火墙约束】你现在只负责看图输出下一步 JSON 动作：只能调用 read_file 查看下面给出的截图文件，"
                "严禁调用 run_command / write_to_file / browser_* 等任何其他工具！看完截图后只输出一个严格 JSON 对象，不要任何解释文字或 file:// 链接。\n\n"
                f"当前步骤截图路径：{frame_path}\n\n"
                f"{user_prompt}"
            )
        else:
            content = (
                f"请仅调用 read_file 查看最新截图：{frame_path}（严禁调用其他任何工具），看完后只输出一个严格 JSON 动作对象：\n\n"
                f"{user_prompt}"
            )

        payload = {"event": "user", "message": {"content": content}}
        try:
            self._proc.stdin.write((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
            self._proc.stdin.flush()
        except Exception as exc:  # noqa: BLE001
            self.close()
            raise RuntimeError(f"写入 agy stream 失败：{repr(exc)[:120]}") from exc

        timed_out = threading.Event()

        def _on_timeout() -> None:
            timed_out.set()
            _kill_proc_tree_sync(self._proc)

        watchdog = threading.Timer(self.turn_timeout_s + 6.0, _on_timeout)
        watchdog.start()
        try:
            for raw in self._proc.stdout:
                line = raw.decode("utf-8", errors="replace").strip()
                if not line or not line.startswith("{"):
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                ename = ev.get("event")
                if ename == "step_update":
                    su = ev.get("step_update") or {}
                    if su.get("step_type") == "tool":
                        tname = str(su.get("tool_name") or "").strip()
                        if tname and tname not in AGY_PLANNER_ALLOWED_TOOLS:
                            _kill_proc_tree_sync(self._proc)
                            raise RuntimeError(f"安全防火墙拦截：agy 视觉规划器试图调用非只读工具 {tname}")
                elif ename == "result":
                    res = ev.get("result") or {}
                    status = str(res.get("status") or "").upper()
                    resp_txt = str(res.get("response") or "").strip()
                    err_txt = str(res.get("error") or "").strip()
                    if status != "SUCCESS" or not resp_txt:
                        tail_err = err_txt or (" | ".join(self._stderr_lines[-3:]) if self._stderr_lines else f"status={status}")
                        raise RuntimeError(f"agy 规划失败：{tail_err[:200]}")
                    return _parse_json_action(resp_txt)
        finally:
            watchdog.cancel()

        if timed_out.is_set():
            raise RuntimeError(f"agy 视觉规划单步超时（>{int(self.turn_timeout_s)}s）")
        tail_err = " | ".join(self._stderr_lines[-3:]) if self._stderr_lines else "agy 进程提前退出"
        raise RuntimeError(f"agy stream 中断：{tail_err[:200]}")

    def close(self) -> None:
        self._closed = True
        proc = self._proc
        self._proc = None
        if proc is not None:
            try:
                if proc.stdin and not proc.stdin.closed:
                    proc.stdin.close()
            except Exception:  # noqa: BLE001
                pass
            try:
                proc.wait(timeout=2.0)
            except Exception:  # noqa: BLE001
                _kill_proc_tree_sync(proc)
        if self._tmp_dir and os.path.isdir(self._tmp_dir):
            shutil.rmtree(self._tmp_dir, ignore_errors=True)
            self._tmp_dir = ""


def call_dashscope_vision_planner(
    img: Image.Image,
    user_prompt: str,
    timeout_s: float = 35.0,
    model_override: str = "qwen3-vl-plus",
    effort: str = "high",
) -> dict[str, Any]:
    """直连百炼视觉规划模型（默认 qwen3-vl-plus 原生 GUI Grounding，支持 gui-plus / deepseek-v4.1-flash-1214）并记账到 model-usage.jsonl。"""
    api_base, api_key, model_name = _load_dashscope_endpoint(model_override)
    if not api_key:
        raise RuntimeError("未找到 DashScope API Key，无法调用百炼备援视觉规划。")

    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=84, optimize=True)
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")

    eff = (effort or "high").strip().lower()
    payload: dict[str, Any] = {
        "model": model_name,
        "temperature": 0.1,
        "max_tokens": 2048,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": CU_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": (
                            user_prompt
                            + "\n\n【格式强约束】严禁输出任何 XML/DSML 标签，只输出一个纯 JSON 对象（以 { 开头、} 结尾）。"
                        ),
                    },
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                ],
            },
        ],
    }
    if "deepseek" in model_name.lower():
        if eff == "off":
            payload["enable_thinking"] = False
        else:
            payload["enable_thinking"] = True
            payload["reasoning_effort"] = eff if eff in ("low", "medium", "high") else "high"
    elif "gui-plus" in model_name.lower():
        # gui-plus 专训 GUI 定位模型无需额外 thinking 字段
        pass
    else:
        if eff == "off":
            payload["enable_thinking"] = False
        else:
            payload["enable_thinking"] = True
            payload["thinking_budget"] = {"low": 64, "medium": 96, "high": 160}.get(eff, 96)

    url = f"{api_base}/chat/completions"

    def _post(body_obj: dict[str, Any]) -> dict[str, Any]:
        req = urllib.request.Request(
            url,
            data=json.dumps(body_obj, ensure_ascii=False).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))

    try:
        body = _post(payload)
    except urllib.error.HTTPError as he:
        err_txt = he.read().decode("utf-8", errors="replace")[:240]
        stripped = False
        if he.code == 400:
            low_e = err_txt.lower()
            if "response_format" in payload and ("response_format" in low_e or "json" in low_e or not any(k in low_e for k in ("thinking", "reasoning"))):
                payload.pop("response_format", None)
                stripped = True
            for tk in ("enable_thinking", "thinking_budget", "reasoning_effort"):
                if tk in payload and ("thinking" in low_e or "reasoning" in low_e or "parameter" in low_e or not stripped):
                    payload.pop(tk, None)
                    stripped = True
        if stripped:
            try:
                body = _post(payload)
            except urllib.error.HTTPError as he2:
                err_txt2 = he2.read().decode("utf-8", errors="replace")[:200]
                raise RuntimeError(f"百炼视觉规划 HTTP {he2.code}：{err_txt2}") from he2
            except Exception as exc2:  # noqa: BLE001
                raise RuntimeError(f"百炼视觉规划请求失败：{repr(exc2)[:140]}") from exc2
        else:
            raise RuntimeError(f"百炼视觉规划 HTTP {he.code}：{err_txt}") from he
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"百炼视觉规划请求失败：{repr(exc)[:140]}") from exc

    prov_id = (
        "dashscope/deepseek-v4.1-flash-1214-vision"
        if "deepseek" in model_name.lower()
        else f"dashscope/{model_name}"
    )
    _record_cu_usage(body.get("usage"), provider_id=prov_id)
    choices = body.get("choices") or []
    if not choices:
        raise RuntimeError("百炼视觉规划未返回 choices。")
    msg = choices[0].get("message") or {}
    content = msg.get("content") or ""
    if isinstance(content, list):
        content = "".join(str(p.get("text") or "") for p in content if isinstance(p, dict))
    return _parse_json_action(str(content))


# -------------------- 主闭环执行器 --------------------

def run_computer_use(
    task: str,
    outbox_dir: str,
    app_hint: str = "",
    max_steps: int = 15,
    timeout_seconds: float = 150.0,
    confirmed_high_risk: bool = False,
    capture_final: bool = True,
    planner_engine: str = "dashscope",
    agy_exe: str = str(Path.home() / r"AppData\Local\agy\bin\agy.exe"),
    agy_model: str = "gemini-helium-high",
    agy_project: str = "",
    agy_workdir: str = r"E:\角色的工作站",
    fallback_model: str = "deepseek-v4.1-flash-1214",
    fallback_effort: str = "medium",
    cancel_event: threading.Event | None = None,
    enable_ocr: bool = True,
    ocr_fn: Callable[[Image.Image, MonitorGeometry], list[tuple[str, tuple[int, int, int, int]]]] | None = None,
    input_driver: Win32InputDriver | None = None,
    planner_fn: Callable[[Image.Image, str], dict[str, Any]] | None = None,
    agy_planner_factory: Callable[[], Any] | None = None,
    fallback_planner_fn: Callable[[Image.Image, str], dict[str, Any]] | None = None,
    capture_fn: Callable[[], tuple[Image.Image, MonitorGeometry]] | None = None,
    uia_fn: Callable[[MonitorGeometry, int | None], list[UIElement]] | None = None,
    fg_fn: Callable[[], WindowInfo | None] | None = None,
    wins_fn: Callable[[], list[WindowInfo]] | None = None,
) -> ComputerUseResult:
    """执行混合式视觉-动作 Computer Use 闭环（UIA SoM + WinRT OCR + 绿十字纠偏 + 小抄注入 + 远程急停）。"""
    ensure_dpi_aware()
    t_start = time.perf_counter()
    started_wall = time.time()
    driver = input_driver or Win32InputDriver()
    do_capture = capture_fn or (lambda: capture_monitor_image(1))
    do_uia = uia_fn or (lambda mon, hwnd: extract_uia_elements(mon, hwnd=hwnd))
    do_fg = fg_fn or get_foreground_window_info
    do_wins = wins_fn or (lambda: list_visible_windows(limit=18))
    do_ocr = ocr_fn or _ocr_extract_sync

    # 仅清理超过 15 秒的陈旧急停标记，保留刚刚启动瞬间主人抢先发出的急停信号
    try:
        if CU_STOP_FLAG_PATH.is_file() and (started_wall - CU_STOP_FLAG_PATH.stat().st_mtime) > 15.0:
            clear_remote_stop()
    except OSError:
        pass

    steps_limit = max(1, min(20, int(max_steps or 15)))
    deadline = t_start + max(20.0, float(timeout_seconds or 150.0))

    trace: list[str] = []
    last_expected_pos: tuple[int, int] | None = None
    last_click_pos: tuple[int, int] | None = None
    prev_raw_img: Image.Image | None = None
    stagnant_streak = 0
    pending_zoom_img: Image.Image | None = None
    pending_zoom_note: str = ""
    force_grid_next = False
    steps_taken = 0
    last_action_sig: str = ""
    repeat_action_count: int = 0
    loop_warning: str = ""
    last_status: str = "error"

    eng = (planner_engine or "dashscope").strip().lower()
    use_agy = (planner_fn is None) and eng in ("agy", "antigravity", "helium")
    agy_session: Any = None
    agy_failed = False
    agy_error = ""
    fb_label = f"dashscope/{fallback_model}({fallback_effort})"
    planner_used = "custom" if planner_fn is not None else (f"agy/{agy_model}" if use_agy else fb_label)

    def _run_fallback_plan(img: Image.Image, prompt: str, effort_override: str = "") -> dict[str, Any]:
        if fallback_planner_fn is not None:
            return fallback_planner_fn(img, prompt)
        eff_now = effort_override or fallback_effort
        return call_dashscope_vision_planner(
            img,
            prompt,
            model_override=fallback_model,
            effort=eff_now,
        )

    def _plan_step(img: Image.Image, prompt: str, escalate_high: bool = False) -> dict[str, Any]:
        nonlocal agy_session, agy_failed, agy_error, planner_used
        if planner_fn is not None:
            return planner_fn(img, prompt)
        if use_agy and not agy_failed:
            try:
                if agy_session is None:
                    if agy_planner_factory is not None:
                        agy_session = agy_planner_factory()
                    else:
                        agy_session = AgyStreamPlanner(
                            agy_exe=agy_exe,
                            model=agy_model,
                            agy_project="",
                            workdir=agy_workdir,
                            turn_timeout_s=min(26.0, max(16.0, deadline - time.perf_counter())),
                        )
                return agy_session.plan(img, prompt)
            except Exception as exc:  # noqa: BLE001
                agy_failed = True
                agy_error = repr(exc)[:200]
                logger.warning("[computer_use] agy(%s) 异常，无缝回退 %s：%s", agy_model, fb_label, agy_error)
                if agy_session is not None:
                    try:
                        agy_session.close()
                    except Exception:  # noqa: BLE001
                        pass
                    agy_session = None
                planner_used = f"agy->{fallback_model}({fallback_effort})"
                trace.append(f"视觉规划回退 {fallback_model}({fallback_effort})")
        eff_now = "high" if escalate_high and fallback_effort.lower() != "high" else fallback_effort
        return _run_fallback_plan(img, prompt, effort_override=eff_now)

    def _check_user_brake() -> tuple[str, str] | None:
        if (cancel_event is not None and cancel_event.is_set()) or is_remote_stop_requested():
            return "user_cancelled", "收到主人的远程停止指令，已立刻停手并归还电脑控制权。"
        cx, cy = driver.get_cursor_pos()
        if cx <= 4 and cy <= 4:
            return "user_takeover", "检测到鼠标移至屏幕左上角紧急停止区，已立刻中止控屏并归还控制权。"
        if last_expected_pos is not None:
            dist = math.hypot(cx - last_expected_pos[0], cy - last_expected_pos[1])
            if dist > 150.0:
                return "user_takeover", f"检测到主人主动移动了鼠标（偏移 {int(dist)}px），已立刻停止控屏并归还控制权。"
        return None

    def _is_black_image(img: Image.Image) -> bool:
        try:
            small = img.convert("L").resize((32, 32), Image.Resampling.BILINEAR)
            vals = list(small.getdata())
            return (sum(vals) / float(max(1, len(vals)))) < 1.8
        except Exception:  # noqa: BLE001
            return False

    def _finish(
        status: str,
        summary: str,
        annotated: str = "",
        confirm_reason: str = "",
        pending_action: dict[str, Any] | None = None,
        allow_final_shot: bool = True,
    ) -> ComputerUseResult:
        nonlocal last_status
        last_status = status
        final_png = ""
        if capture_final and allow_final_shot and status not in ("blocked_sensitive", "screen_locked"):
            try:
                fg_now = do_fg()
                if is_sensitive_window(fg_now) is None:
                    fin_img, _ = do_capture()
                    final_png = save_clean_screenshot(fin_img, outbox_dir, prefix="screen-cu-final")
            except Exception as exc:  # noqa: BLE001
                logger.warning("[computer_use] 终态截屏失败：%s", repr(exc)[:100])
        return ComputerUseResult(
            status=status,
            summary=summary,
            steps_taken=steps_taken,
            elapsed=round(time.perf_counter() - t_start, 2),
            final_screenshot=final_png,
            annotated_screenshot=annotated,
            confirm_reason=confirm_reason,
            pending_action=pending_action or {},
            trace=trace,
            planner_used=planner_used,
            agy_failed=agy_failed,
            agy_error=agy_error,
        )

    write_cu_state({
        "active": True,
        "task": task[:120],
        "app_hint": (app_hint or "")[:60],
        "step": 0,
        "max_steps": steps_limit,
        "started_at": started_wall,
        "planner": planner_used,
        "last_action": "启动中",
    })

    try:
        # 第 0 步：远程急停与锁屏/安全桌面预检（0 视觉 API 消耗）
        brake = _check_user_brake()
        if brake:
            return _finish(brake[0], brake[1], allow_final_shot=False)
        if capture_fn is None:
            locked = is_desktop_locked_or_black()
            if locked:
                return _finish("screen_locked", locked, allow_final_shot=False)

        # 若指定了 app_hint，先尝试前置检查并切换窗口
        if (app_hint or "").strip():
            brake = _check_user_brake()
            if brake:
                return _finish(brake[0], brake[1], allow_final_shot=False)
            ok_f, msg_f = driver.focus_window(app_hint.strip())
            if ok_f:
                trace.append(f"预置切窗：{msg_f}")

        for step in range(1, steps_limit + 1):
            if time.perf_counter() > deadline:
                return _finish(
                    "timeout",
                    f"屏幕操控超过 {int(timeout_seconds)} 秒时间上限，已安全暂停。",
                    allow_final_shot=False,
                )

            brake = _check_user_brake()
            if brake:
                return _finish(brake[0], brake[1], allow_final_shot=False)

            fg_win = do_fg()
            sens = is_sensitive_window(fg_win)
            if sens:
                return _finish("blocked_sensitive", sens, allow_final_shot=False)

            try:
                raw_img, mon = do_capture()
            except Exception as exc:  # noqa: BLE001
                return _finish("error", f"截屏失败（可能处于锁屏或息屏状态）：{repr(exc)[:120]}", allow_final_shot=False)

            # 首步全黑帧/锁屏检测（真实抓屏走完整检测，离线单测仅判纯黑帧）
            if step == 1:
                if capture_fn is None:
                    locked_frame = is_desktop_locked_or_black(raw_img)
                    if locked_frame:
                        return _finish("screen_locked", locked_frame, allow_final_shot=False)
                elif _is_black_image(raw_img):
                    return _finish("screen_locked", "当前截取到的屏幕完全黑屏（可能处于息屏或锁屏状态），暂时无法操控。", allow_final_shot=False)

            # 检测画面停滞
            if prev_raw_img is not None and pending_zoom_img is None:
                diff_score = _image_diff_score(prev_raw_img, raw_img)
                if diff_score < 1.2:
                    stagnant_streak += 1
                else:
                    stagnant_streak = 0
            prev_raw_img = raw_img

            elements = do_uia(mon, fg_win.hwnd if fg_win else None)
            non_taskbar_cnt = sum(1 for el in elements if el.control_type != "TaskbarBtn")
            ocr_clusters: list[tuple[str, tuple[int, int, int, int]]] | None = None
            # 当界面缺少原生 UIA 控件（如 Flutter/Kazumi/WebView/游戏界面），自动开启 WinRT OCR 橙框补全
            if enable_ocr and pending_zoom_img is None and non_taskbar_cnt < 8:
                try:
                    ocr_clusters = do_ocr(raw_img, mon)
                    if ocr_clusters:
                        elements = merge_ocr_into_elements(elements, ocr_clusters)
                except Exception as exc:  # noqa: BLE001
                    logger.debug("[computer_use] OCR 合并跳过：%s", repr(exc)[:100])
            elem_map = {el.elem_id: el for el in elements}
            wins = do_wins()

            fg_proc = (fg_win.proc_name or "").lower() if fg_win else ""
            is_web_shell = fg_proc in WEB_SHELL_PROCS

            if pending_zoom_img is not None:
                plan_img = pending_zoom_img
                zoom_info = pending_zoom_note
                pending_zoom_img = None
                pending_zoom_note = ""
            else:
                # S4 原生 GUI Grounding 优化：默认不画满屏噪声网格，仅当画面停滞/重试/元素稀少时叠加 0..1000 网格
                need_grid = bool(force_grid_next or stagnant_streak >= 1 or (len(elements) < 6 and is_web_shell))
                plan_img = render_som_image(
                    raw_img,
                    mon,
                    elements,
                    draw_grid=need_grid,
                    max_width=1280,
                    last_click_pos=last_click_pos,
                )
                zoom_info = ""
                force_grid_next = False

            # 同步实时状态供手机控制台/进度提醒查询
            fg_desc = f"「{fg_win.title[:60]}」({fg_win.proc_name})" if fg_win else "未知"
            write_cu_state({
                "active": True,
                "task": task[:120],
                "app_hint": (app_hint or "")[:60],
                "step": step,
                "max_steps": steps_limit,
                "started_at": started_wall,
                "planner": planner_used,
                "fg_window": fg_desc[:80],
                "last_action": trace[-1][:100] if trace else "观察屏幕中",
            })

            # 构建简洁结构化上下文
            win_lines = [f"- {w.title[:45]} ({w.proc_name}){'[最小化]' if w.is_minimized else ''}" for w in wins[:12]]
            elem_lines = [
                f"[{el.elem_id}] {el.control_type} \"{el.name}\"" if el.name else f"[{el.elem_id}] {el.control_type}"
                for el in elements[:65]
            ]
            prompt_parts = [
                f"任务目标：{task}",
                f"进度：第 {step}/{steps_limit} 步｜显示器分辨率：{mon.width}×{mon.height}｜当前前台窗口：{fg_desc}",
            ]
            if zoom_info:
                prompt_parts.append(f"【当前图片为局部放大图】{zoom_info}（黄色刻度为全局 0..1000 坐标，请直接用 click_norm）")
            elif is_web_shell:
                prompt_parts.append("【浏览器/客户端网格与文字识别已开启】红框为外框/任务栏控件，橙框(OcrText)为识别出的文字按钮，均可用 click_elem；也可直接用 click_text 精准点文字或看蓝色 0..1000 刻度用 click_norm。")
            else:
                prompt_parts.append("【全域坐标网格与文字识别已开启】红框为原生控件/任务栏，橙框(OcrText)为文字按钮；目标带清晰文字时优先 click_elem 或 click_text，其余对照蓝色 0..1000 刻度用 click_norm。")
            if last_click_pos is not None and not zoom_info:
                prompt_parts.append("【视觉纠偏参考】画面上的绿色十字准星「LAST」标记了你上一步点击的实际落点；如果点偏了请以它为参照修正。")
            tips = match_ui_playbooks(task, app_hint, fg_win)
            if tips:
                prompt_parts.append("【常用软件操作小抄（请优先参考）】\n" + "\n".join(tips))
            if stagnant_streak >= 2:
                prompt_parts.append("【注意】连续 2 步屏幕几乎无变化，请立刻换用其他方法（如 click_text、focus_window、launch_app、快捷键、zoom_region 或 click_norm），不要重复点击同一位置。")
            if loop_warning:
                prompt_parts.append(loop_warning)
                loop_warning = ""
            if trace:
                prompt_parts.append("已执行步骤：\n" + "\n".join(f"{i+1}. {t}" for i, t in enumerate(trace[-6:])))
            if win_lines:
                prompt_parts.append("当前可见窗口：\n" + "\n".join(win_lines))
            if elem_lines and not zoom_info:
                prompt_parts.append("当前前台可交互控件（红框原生/橙框文字编号）：\n" + "\n".join(elem_lines))
            else:
                prompt_parts.append("当前视图使用 0..1000 归一化坐标网格定位，请优先使用 click_text / click_norm / hotkey / focus_window / launch_app。")

            full_prompt = "\n\n".join(prompt_parts)
            need_deep = bool(zoom_info) or stagnant_streak >= 1
            try:
                act_root = _plan_step(plan_img, full_prompt, escalate_high=need_deep)
            except ValueError as ve:
                # 偶发格式漂移原地升档纠错重试 1 次，避免整轮任务直接夭折
                try:
                    act_root = _plan_step(
                        plan_img,
                        full_prompt + f"\n\n【上一次输出格式无效（{str(ve)[:80]}），请务必只返回一个合法 JSON 对象，例如 {{\"action\":\"click_norm\",\"x\":500,\"y\":980,\"reason\":\"点击任务栏图标\"}}】",
                        escalate_high=True,
                    )
                except Exception as exc2:  # noqa: BLE001
                    return _finish(
                        "error",
                        f"第 {step} 步视觉规划失败：{repr(exc2)[:140]}",
                        allow_final_shot=(steps_taken > 0),
                    )
            except Exception as exc:  # noqa: BLE001
                return _finish(
                    "error",
                    f"第 {step} 步视觉规划失败：{repr(exc)[:140]}",
                    allow_final_shot=(steps_taken > 0),
                )

            # 规划返回后立刻复查一次远程急停，避免模型思考期间主人喊停还继续点下去
            brake = _check_user_brake()
            if brake:
                return _finish(brake[0], brake[1], allow_final_shot=False)

            # 支持单动作 {"action":...} 与安全宏序列 {"actions":[...]}（单轮最多 4 个微动作，每条独立过安全检查）
            raw_batch = act_root.get("actions")
            if isinstance(raw_batch, list) and raw_batch:
                action_batch = [a for a in raw_batch[:4] if isinstance(a, dict)]
            else:
                action_batch = [act_root]

            if not action_batch:
                trace.append("规划返回空动作序列，跳过本轮")
                continue

            # 死循环熔断：提取本轮动作签名，防止模型对着无响应按钮连点 15 次
            sig_parts = []
            for a in action_batch:
                ak = str(a.get("action") or "").lower()
                if ak in ("done", "ask_user", "wait"):
                    continue
                sig_parts.append((ak, a.get("id"), a.get("x"), a.get("y"), a.get("keys"), a.get("query"), a.get("target"), a.get("text")))
            cur_sig = json.dumps(sig_parts, ensure_ascii=False, sort_keys=False) if sig_parts else ""
            if cur_sig and cur_sig == last_action_sig and stagnant_streak >= 1:
                repeat_action_count += 1
                if repeat_action_count >= 2:
                    return _finish(
                        "ask_user",
                        "检测到连续重复相同操作但桌面画面无响应，已自动停止防死循环；请帮我手动点一下目标窗口或告诉我怎么继续。",
                    )
                loop_warning = (
                    f"【死循环拦截】你刚再次尝试了与上一轮完全相同的无效动作（{cur_sig[:100]}），已跳过本次重复执行！"
                    "请立刻换用 click_text / focus_window / launch_app / 其他区域坐标；若软件打不开直接返回 ask_user。"
                )
                trace.append("熔断拦截重复无效动作，强制换策略")
                continue
            elif cur_sig:
                last_action_sig = cur_sig
                repeat_action_count = 0

            counted_turn = False
            for b_idx, act in enumerate(action_batch):
                kind = str(act.get("action") or "").strip().lower()
                reason = str(act.get("reason") or act.get("summary") or "").strip()
                has_more = (b_idx + 1) < len(action_batch)
                settle = 0.14 if has_more else 0.28

                if kind == "done":
                    return _finish("done", reason or "已完成屏幕操作。")
                if kind == "ask_user":
                    return _finish("ask_user", reason or "当前界面需要主人手动介入。")

                # 每条微动作执行前均检查紧急刹车与敏感窗口
                brake = _check_user_brake()
                if brake:
                    return _finish(brake[0], brake[1], allow_final_shot=False)
                fg_now = do_fg()
                sens2 = is_sensitive_window(fg_now)
                if sens2:
                    return _finish("blocked_sensitive", sens2, allow_final_shot=False)

                # 高危 UI / 聊天发送动作拦截
                risk_reason, risk_box = check_high_risk_action(act, elem_map, fg_now, confirmed_high_risk=confirmed_high_risk)
                if risk_reason:
                    if risk_box is None and kind in ("click_norm", "drag_norm"):
                        nx = float(act.get("x", act.get("x1", 500)))
                        ny = float(act.get("y", act.get("y1", 500)))
                        px, py = norm_to_physical(nx, ny, mon)
                        risk_box = (px - 28, py - 20, px + 28, py + 20)
                    elif risk_box is None and kind == "click_text" and enable_ocr:
                        if ocr_clusters is None:
                            ocr_clusters = do_ocr(raw_img, mon)
                        hit_r = find_ocr_text_box(ocr_clusters or [], str(act.get("text") or ""), int(act.get("occurrence") or 1))
                        if hit_r:
                            risk_box = hit_r[1]
                    ann_img = render_som_image(
                        raw_img,
                        mon,
                        elements,
                        highlight_box=risk_box,
                        highlight_label="待主人确认",
                    )
                    ann_path = save_clean_screenshot(ann_img, outbox_dir, prefix="screen-cu-confirm", max_width=1440)
                    return _finish(
                        "needs_confirm",
                        risk_reason,
                        annotated=ann_path,
                        confirm_reason=risk_reason,
                        pending_action=act,
                        allow_final_shot=False,
                    )

                if not counted_turn:
                    steps_taken += 1
                    counted_turn = True
                try:
                    if kind == "zoom_region":
                        x1, y1 = float(act.get("x1", 0)), float(act.get("y1", 0))
                        x2, y2 = float(act.get("x2", 1000)), float(act.get("y2", 1000))
                        pending_zoom_img = render_zoom_region_image(raw_img, x1, y1, x2, y2)
                        pending_zoom_note = f"区域 x=[{int(x1)},{int(x2)}], y=[{int(y1)},{int(y2)}]"
                        trace.append(f"局部放大 {pending_zoom_note}（{reason}）")
                        break

                    if kind == "wait":
                        sec = max(0.3, min(6.0, float(act.get("seconds", 1.5))))
                        # 分片等待，确保等待期间也能 0.25s 内响应远程急停
                        wait_end = time.perf_counter() + sec
                        while time.perf_counter() < wait_end:
                            if _check_user_brake():
                                break
                            time.sleep(min(0.25, max(0.0, wait_end - time.perf_counter())))
                        trace.append(f"等待 {sec:.1f}s（{reason}）")
                        continue

                    if kind == "focus_window":
                        q = str(act.get("query") or "")
                        ok_f, msg_f = driver.focus_window(q)
                        last_click_pos = None
                        trace.append(f"{msg_f}（{reason}）")
                        if not ok_f:
                            force_grid_next = True
                            break
                        continue

                    if kind == "launch_app":
                        tgt = str(act.get("target") or "")
                        ok_l, msg_l = driver.launch_app(tgt)
                        last_click_pos = None
                        trace.append(f"{msg_l}（{reason}）")
                        continue

                    if kind == "click_text":
                        txt_q = str(act.get("text") or "").strip()
                        occ = int(act.get("occurrence") or 1)
                        if not txt_q:
                            trace.append("click_text 缺少 text 参数，跳过")
                            break
                        if ocr_clusters is None:
                            ocr_clusters = do_ocr(raw_img, mon) if enable_ocr else []
                        hit = find_ocr_text_box(ocr_clusters or [], txt_q, occurrence=occ)
                        if hit is None:
                            trace.append(f"OCR 未找到文字「{txt_q[:24]}」，改用坐标或滚动重试")
                            break
                        matched_txt, (l, t, r, b) = hit
                        px, py = (l + r) // 2, (t + b) // 2
                        btn = str(act.get("button") or "left")
                        clicks = int(act.get("clicks") or 1)
                        driver.click(px, py, button=btn, clicks=clicks)
                        last_expected_pos = (px, py)
                        last_click_pos = (px, py)
                        trace.append(f"OCR文字点击「{matched_txt}」-> ({px},{py}) ({btn}×{clicks})")
                        time.sleep(settle)
                        continue

                    if kind == "click_elem":
                        el = elem_map.get(int(act.get("id", -1)))
                        if el is None:
                            trace.append(f"控件编号 [{act.get('id')}] 不存在，切网格模式重试")
                            force_grid_next = True
                            break
                        px, py = el.center
                        btn = str(act.get("button") or "left")
                        clicks = int(act.get("clicks") or 1)
                        driver.click(px, py, button=btn, clicks=clicks)
                        last_expected_pos = (px, py)
                        last_click_pos = (px, py)
                        trace.append(f"点击控件[{el.elem_id}] {el.control_type} \"{el.name}\" ({btn}×{clicks})")
                        time.sleep(settle)
                        continue

                    if kind == "type_elem":
                        el = elem_map.get(int(act.get("id", -1)))
                        if el is None:
                            trace.append(f"输入框编号 [{act.get('id')}] 不存在，切网格模式重试")
                            force_grid_next = True
                            break
                        px, py = el.center
                        driver.click(px, py, button="left", clicks=1)
                        last_expected_pos = (px, py)
                        last_click_pos = (px, py)
                        time.sleep(0.10)
                        txt = str(act.get("text") or "")
                        driver.type_text(txt, clear_first=bool(act.get("clear_first")), press_enter=bool(act.get("press_enter")))
                        trace.append(f"在控件[{el.elem_id}] 输入「{txt[:30]}」")
                        time.sleep(settle)
                        continue

                    if kind == "type_text":
                        txt = str(act.get("text") or "")
                        driver.type_text(txt, clear_first=bool(act.get("clear_first")), press_enter=bool(act.get("press_enter")))
                        trace.append(f"输入文本「{txt[:30]}」")
                        time.sleep(settle)
                        continue

                    if kind == "click_norm":
                        nx, ny = float(act.get("x", 500)), float(act.get("y", 500))
                        px, py = norm_to_physical(nx, ny, mon)
                        btn = str(act.get("button") or "left")
                        clicks = int(act.get("clicks") or 1)
                        driver.click(px, py, button=btn, clicks=clicks)
                        last_expected_pos = (px, py)
                        last_click_pos = (px, py)
                        trace.append(f"坐标点击({int(nx)},{int(ny)}) -> ({px},{py}) ({reason})")
                        time.sleep(settle)
                        continue

                    if kind == "drag_norm":
                        px1, py1 = norm_to_physical(float(act.get("x1", 500)), float(act.get("y1", 500)), mon)
                        px2, py2 = norm_to_physical(float(act.get("x2", 500)), float(act.get("y2", 500)), mon)
                        driver.drag(px1, py1, px2, py2)
                        last_expected_pos = (px2, py2)
                        last_click_pos = (px2, py2)
                        trace.append(f"拖拽 ({px1},{py1})->({px2},{py2})（{reason}）")
                        time.sleep(settle)
                        continue

                    if kind == "scroll":
                        px, py = norm_to_physical(float(act.get("x", 500)), float(act.get("y", 500)), mon)
                        delta = int(act.get("delta", -4))
                        driver.scroll(px, py, delta)
                        last_expected_pos = (px, py)
                        trace.append(f"滚动 {delta} 格（{reason}）")
                        time.sleep(settle)
                        continue

                    if kind == "hotkey":
                        keys = str(act.get("keys") or "")
                        driver.hotkey(keys)
                        trace.append(f"快捷键 {keys}（{reason}）")
                        time.sleep(settle)
                        continue

                    trace.append(f"忽略未知动作类型：{kind}")
                except Exception as exc:  # noqa: BLE001
                    trace.append(f"步骤 {step} 执行异常：{repr(exc)[:100]}")
                    time.sleep(0.25)
                    break

        return _finish("max_steps", f"已执行 {steps_limit} 步但尚未明确确认任务结束，已截取当前画面供你查看。")
    finally:
        clear_remote_stop()
        write_cu_state({
            "active": False,
            "finished_at": time.time(),
            "last_task": task[:120],
            "last_status": last_status,
            "steps_taken": steps_taken,
            "elapsed": round(time.perf_counter() - t_start, 2),
            "planner": planner_used,
        })
        if agy_session is not None:
            try:
                agy_session.close()
            except Exception:  # noqa: BLE001
                pass


# -------------------- 安全只读 CLI 入口（供 3092 手机控制台一眼看屏） --------------------

def _cli_peek_jpeg(out_path: str, max_width: int = 1280) -> int:
    ensure_dpi_aware()
    locked = is_desktop_locked_or_black()
    if locked:
        print(json.dumps({"ok": False, "blocked": True, "error": locked}, ensure_ascii=False))
        return 2
    fg = get_foreground_window_info()
    sens = is_sensitive_window(fg)
    if sens:
        print(json.dumps({"ok": False, "blocked": True, "error": sens}, ensure_ascii=False))
        return 2
    try:
        img, _mon = capture_monitor_image(1)
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"ok": False, "blocked": False, "error": f"截屏失败：{repr(exc)[:120]}"}, ensure_ascii=False))
        return 1
    locked2 = is_desktop_locked_or_black(img)
    if locked2:
        print(json.dumps({"ok": False, "blocked": True, "error": locked2}, ensure_ascii=False))
        return 2
    if img.width > max_width:
        ratio = max_width / float(img.width)
        img = img.resize((max_width, max(1, int(round(img.height * ratio)))), Image.Resampling.LANCZOS)
    p = Path(out_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    img.convert("RGB").save(str(p), format="JPEG", quality=82, optimize=True)
    fg_label = f"{fg.title[:50]} ({fg.proc_name})" if fg and fg.title else (fg.proc_name if fg else "")
    print(json.dumps({
        "ok": True,
        "path": str(p),
        "width": img.width,
        "height": img.height,
        "fg": fg_label,
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "--peek-jpeg":
        sys.exit(_cli_peek_jpeg(sys.argv[2]))
    sys.exit(0)
