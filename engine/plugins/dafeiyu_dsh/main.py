"""大肥鱼电脑操控（DSH v1.1）：秒级本机感知 + 看屏回传 + 分级权限 DSH 执行 + 自然过渡/后台汇报。

核心设计：
1. 鉴权铁律：仅限主人双 QQ 私聊与 desk-pet 桌宠会话，群聊/他人/碎碎念会话连工具 schema 都不可见；
2. 零卡顿只读感知（peek_pc）：磁盘/内存/CPU/前台窗口/剪贴板/常用目录 0.1s 直出，看屏幕截屏并支持看图描述+回传 QQ；
3. outbox 与本地文件回传（send_pc_file）：自动扫描 E:\\角色的工作站\\outbox\\ 本轮新增图片/文件并回传 QQ；
4. C 盘硬保护与分级权限：主工作区 E:\\角色的工作站，C 盘除桌面与下载外任何写/改/删操作一律硬拦截；
   工作站/桌面/下载的纯文件改动优先走 workspace-write 沙盒，跨盘/命令行操作明确标注后经确认走 danger-full-access；
5. 自然长任务体验：>6s 触发一次角色口吻轻量等待过渡，>35s（或显式后台）自动转后台运行（最长 300s），跑完以角色口吻主动私聊汇报。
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
import ctypes
import json
import os
import re
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import psutil
from PIL import Image as PILImage
from PIL import ImageGrab

from astrbot import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import File, Image, Plain
from astrbot.api.star import Context, Star
from astrbot.core.agent.message import TextPart
from astrbot.core.config.astrbot_config import AstrBotConfig
from astrbot.core.message.message_event_result import MessageChain

from .computer_use import (
    AGY_AUTH_OR_QUOTA_RE,
    ComputerUseResult,
    clear_remote_stop,
    get_desktop_context_line,
    load_ui_playbooks,
    read_cu_state,
    request_remote_stop,
    run_computer_use,
    save_ui_playbook,
)

PET_SAY_URL = "http://127.0.0.1:3091/dsh-pet-7340/say"
PET_RUNTIME_JSON = _dfy_box_runtime().userdata_dir() / "legacy-pet" / "standalone-runtime.json"
PET_TOKEN_TXT = _dfy_box_runtime().userdata_dir() / "legacy-pet" / "control-token.txt"
CU_STOP_VOICE_RE = re.compile(
    r"^(?:停|停下|停手|别点了|别动|别操作了|别弄了|算了|取消|停止控屏|急停|stop|cancel)[!！。~～\s]*$",
    re.I,
)

ALL_TOOL_NAMES = (
    "peek_pc",
    "send_pc_file",
    "run_pc_task",
    "control_pc_screen",
    "confirm_pc_task",
    "set_pc_engine",
)

# 反重力（agy）与 DSH 模型/思考强度自然语言别名解析与桌面端会话同步
AGY_MODEL_FAMILIES: dict[str, tuple[str, tuple[str, ...]]] = {
    "hydrogen": ("Gemini 4 Hydrogen", ("Low", "Medium", "High", "XHigh")),
    "helium": ("Gemini Helium", ("Low", "Medium", "High", "XHigh")),
    "neon": ("Gemini 4 Neon", ("Low", "Medium", "High", "XHigh")),
    "carbon": ("Gemini 4 Carbon", ("Low", "Medium", "High")),
    "opus": ("Claude Opus 5.5", ("Low", "Medium", "High")),
    "sonnet": ("Claude Sonnet 5.5", ("Low", "Medium", "High")),
}
AGY_ORCHESTRATORS: dict[str, str] = {
    "neon": "Orchestrator (Neon)",
    "carbon": "Orchestrator (Carbon)",
    "argon": "Orchestrator (Argon)",
}
DSH_ALLOWED_MODELS: tuple[str, ...] = (
    "deepseek-v4.1-flash-1214",
    "qwen4-max",
    "qwen3.8-max",
    "qwen3.8-flash",
    "kimi-k2.5",
    "glm-5.4",
)
DSH_WORKSPACE_JSON = (Path.home() / r".dsh\storages\workspace.json")
PLUGIN_CONFIG_JSON = _dfy_box_runtime().config_dir() / "astrbot_plugin_dafeiyu_dsh_config.json"


def normalize_effort(raw: str) -> str:
    """将中英文思考强度归一化为 off / low / medium / high / xhigh，无法识别返回空串。"""
    s = (raw or "").strip().lower()
    if not s:
        return ""
    if any(k in s for k in ("xhigh", "extra", "max", "超高", "极高", "最高", "拉满")):
        return "xhigh"
    if any(k in s for k in ("off", "none", "disable", "关闭", "关思考", "不思考", "无思考", "关")):
        return "off"
    if any(k in s for k in ("low", "min", "minimal", "低", "轻", "极速", "快速")):
        return "low"
    if any(k in s for k in ("medium", "mid", "med", "中", "普通", "均衡")):
        return "medium"
    if any(k in s for k in ("high", "deep", "高", "深", "强")):
        return "high"
    return ""


def _extract_agy_tier(text: str) -> str:
    low = (text or "").lower()
    if re.search(r"xhigh|超高|极高|拉满|最高", low):
        return "XHigh"
    if re.search(r"\blow\b|\(low\)|-low\b|低|轻", low):
        return "Low"
    if re.search(r"\bmedium\b|\bmid\b|\(medium\)|-medium\b|中|均衡", low):
        return "Medium"
    if re.search(r"\bhigh\b|\(high\)|-high\b|高|深", low):
        return "High"
    return ""


def resolve_agy_model(
    model_hint: str = "",
    effort_hint: str = "",
    current_model: str = "Gemini 4 Hydrogen (High)",
) -> str:
    """将口语/ID 解析为 agy.exe 精确模型显示名；支持只改思考强度或只改模型族。"""
    mh = (model_hint or "").strip()
    eh = normalize_effort(effort_hint)
    tier_map = {"off": "Low", "low": "Low", "medium": "Medium", "high": "High", "xhigh": "XHigh"}
    want_tier = tier_map.get(eh, "") or _extract_agy_tier(mh)
    low_m = mh.lower()

    if low_m and ("orchestrator" in low_m or "编排" in low_m):
        for k, full in AGY_ORCHESTRATORS.items():
            if k in low_m:
                return full
        return "Orchestrator (Neon)"

    fam_key = ""
    if low_m:
        if any(k in low_m for k in ("hydrogen", "氢")):
            fam_key = "hydrogen"
        elif any(k in low_m for k in ("helium", "氦")):
            fam_key = "helium"
        elif any(k in low_m for k in ("neon", "氖")):
            fam_key = "neon"
        elif any(k in low_m for k in ("carbon", "碳")):
            fam_key = "carbon"
        elif "opus" in low_m:
            fam_key = "opus"
        elif "sonnet" in low_m:
            fam_key = "sonnet"
        elif "claude" in low_m:
            fam_key = "opus"
        elif re.match(r"^(?:gemini|claude|orchestrator)", low_m):
            return mh

    if not fam_key:
        cur_low = (current_model or "").lower()
        for k in ("helium", "hydrogen", "neon", "carbon", "opus", "sonnet"):
            if k in cur_low:
                fam_key = k
                break
        if not fam_key:
            fam_key = "hydrogen"

    base_name, tiers = AGY_MODEL_FAMILIES[fam_key]
    if not want_tier:
        want_tier = _extract_agy_tier(current_model) or "High"
    if want_tier not in tiers:
        want_tier = "High" if "High" in tiers else tiers[-1]
    return f"{base_name} ({want_tier})"


def resolve_dsh_model(
    model_hint: str = "",
    effort_hint: str = "",
    current_model: str = "deepseek-v4.1-flash-1214",
    current_effort: str = "medium",
) -> tuple[str, str]:
    """将口语/别名解析为 DSH 百炼模型 ID 与思考强度(off/low/medium/high)。"""
    mh = (model_hint or "").strip()
    low_m = mh.lower()
    model = current_model or "deepseek-v4.1-flash-1214"
    if low_m:
        if any(k in low_m for k in ("1214", "deepseek", "ds", "深度求索")):
            model = "deepseek-v4.1-flash-1214"
        elif any(k in low_m for k in ("qwen4", "4max", "4-max", "千问4", "通义4")):
            model = "qwen4-max"
        elif "3.8" in low_m and "max" in low_m:
            model = "qwen3.8-max"
        elif any(k in low_m for k in ("3.8", "qwen3.8", "flash")):
            model = "qwen3.8-flash"
        elif any(k in low_m for k in ("kimi", "k2.5", "月之暗面")):
            model = "kimi-k2.5"
        elif any(k in low_m for k in ("glm", "5.4", "智谱")):
            model = "glm-5.4"
        elif "max" in low_m:
            model = "qwen4-max"
        elif re.match(r"^[a-z0-9._/-]+$", low_m):
            model = mh

    eh = normalize_effort(effort_hint) or normalize_effort(mh)
    if eh == "xhigh":
        eh = "high"
    effort = eh or normalize_effort(current_effort) or "medium"
    if effort == "xhigh":
        effort = "high"
    return model, effort


def infer_engine_from_model_hint(model_hint: str) -> str:
    """根据用户口头提到的模型名自动判断属于 agy 还是 dsh；判断不出返回空串。"""
    low = (model_hint or "").lower()
    if not low:
        return ""
    if any(k in low for k in ("helium", "hydrogen", "neon", "carbon", "argon", "orchestrator", "claude", "opus", "sonnet", "gemini", "氦", "氢", "氖", "碳")):
        return "agy"
    if any(k in low for k in ("deepseek", "1214", "qwen", "kimi", "glm", "千问", "通义", "智谱")):
        return "dsh"
    return ""


def _task_headline(task: str, limit: int = 52) -> str:
    one = " ".join((task or "").split()).strip()
    one = re.sub(r"^[（(【\[]?\s*角色\s*[）)】\]]?\s*", "", one)
    return (one[:limit] + "…") if len(one) > limit else one


def register_dsh_desktop_session(workdir: str, session_id: str) -> None:
    """将 DSH 无头会话同步登记进 DSH 桌面端 workspace.json，确保在桌面端侧栏可见。"""
    sid = (session_id or "").strip()
    if not sid or not sid.startswith("session-"):
        return
    try:
        if not DSH_WORKSPACE_JSON.is_file():
            return
        data = json.loads(DSH_WORKSPACE_JSON.read_text(encoding="utf-8"))
        workspaces = data.setdefault("tables", {}).setdefault("workspaces", {})
        ws_ids = data.setdefault("global", {}).setdefault("workspaceIds", [])
        norm_target = _norm_path(workdir)
        wid = None
        for k, v in workspaces.items():
            if isinstance(v, dict) and _norm_path(str(v.get("path") or "")) == norm_target:
                wid = k
                break
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        if not wid:
            wid = "huisheng-workspace-0001"
            workspaces[wid] = {
                "path": os.path.abspath(workdir),
                "title": os.path.basename(os.path.normpath(workdir)) or "角色的工作站",
                "sessionIds": [],
                "createdAt": now_iso,
                "updatedAt": now_iso,
            }
        if wid not in ws_ids:
            ws_ids.append(wid)
        sids = list(workspaces[wid].get("sessionIds") or [])
        if sid not in sids:
            sids.append(sid)
            workspaces[wid]["sessionIds"] = sids
        workspaces[wid]["updatedAt"] = now_iso
        tmp = DSH_WORKSPACE_JSON.with_name(f"workspace.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, DSH_WORKSPACE_JSON)
    except Exception as e:  # noqa: BLE001
        logger.debug("[dafeiyu_dsh] 同步 DSH 桌面端会话列表失败：%s", repr(e)[:120])

# 本地硬拦截：无论怎么确认，绝不允许触碰生态红线、凭证或破坏性系统指令
FORBIDDEN_RE = re.compile(
    r"(?i)("
    r"\.credentials\.yaml|"
    r"dafeiyu(?:-hub)?[\\/]private|"
    r"control-token\.txt|"
    r"onebot_\d+\.json|"
    r"migration-backup[^\\/\s]*[\\/]|"
    r"stop-process\s+-name\s+python|"
    r"taskkill\s+.*python\.exe|"
    r"npm\s+run\s+(?:bundle|build)|"
    r"format-volume|diskpart|\bformat\s+[a-z]:|"
    r"cmd_config\.json.*(?:key|token|secret|密码|密钥)|"
    r"(?:读取|查看|打印|发给我|导出).{0,12}(?:api[_ -]?key|密钥|凭证|token|密码)|"
    r"127\.0\.0\.1:8138|localhost:8138"
    r")"
)

# 敏感文件路径拦截（精准拦截真实凭证、私钥、令牌与配置文件，不误伤普通笔记/代码）
SENSITIVE_PATH_RE = re.compile(
    r"(?i)(\.credentials\.yaml|"
    r"(?:^|[\\/])private(?:[\\/]|$)|"
    r"[\\/]cmd_config\.json(?:\b|$)|"
    r"[\\/]control-token\.txt(?:\b|$)|"
    r"[\\/]onebot_\d+\.json(?:\b|$)|"
    r"[\\/]astrbot[\\/]data[\\/]config[\\/][^\\/]+\.json(?:\b|$)|"
    r"[\\/]migration-backup[^\\/]*[\\/]|"
    r"(?:^|[\\/])\.env(?:\.[^\\/]*)?$|"
    r"(?:^|[\\/])id_(?:rsa|ed25519)$|"
    r"\.(?:pem|key|p12|pfx|jks|keystore)$)"
)

# 高危/不可逆操作才要求二次确认；常规日常操作（打开软件、建改/整理/复制/移动/重命名/下载/跑脚本/调音量等）免确认直行
HIGH_RISK_CONFIRM_RE = re.compile(
    r"(?i)("
    r"(?:彻底|永久|强制)?(?:删除|删掉|移除|清空|卸载|抹掉)|"
    r"\b(?:rm\s+-rf|del\s+/[fsq]|remove-item\b|rmdir\s+/s|reg\s+(?:add|delete|import)\b|"
    r"set-itemproperty\b|shutdown(?:\.exe)?\b|restart-computer\b|stop-computer\b|"
    r"schtasks(?:\.exe)?\s+/(?:create|delete|change)\b|icacls(?:\.exe)?\b)\b|"
    r"关机|重启电脑|重启系统|休眠|注销|锁屏|注册表|regedit|"
    r"git\s+(?:push\s+(?:--force|-f)|reset\s+--hard|clean\s+-f)"
    r")"
)

# C 盘系统核心禁区（仅保护系统目录与自身运行配置目录；个人目录如桌面/下载/文档/图片/视频及 D/E 盘全部放开）
C_FORBIDDEN_SYS_DIRS = (
    r"C:\Windows",
    r"C:\Program Files",
    r"C:\Program Files (x86)",
    r"C:\ProgramData",
    r"C:\Recovery",
    r"C:\System Volume Information",
    str(Path.home() / r"AppData"),
    str(Path.home() / r".gemini"),
    str(Path.home() / r".dsh"),
)

# 写/执行/系统变更意图审计
WRITE_INTENT_RE = re.compile(
    r"(?i)("
    r"删|删除|移除|清空|清理|卸载|安装|下载|新建|创建|写入|保存|覆盖|追加|"
    r"修改|改动|更改|改名|重命名|移动|挪到|整理|归类|复制|拷贝|剪切|替换|编辑|"
    r"打开|启动|运行|执行|关闭|关掉|结束进程|杀掉|重启|关机|休眠|锁屏|"
    r"压缩|解压|打包|提交|推送|git\s+(?:commit|push|reset|checkout|clean)|"
    r"调(?:大|小|整)?音量|静音|设置|切换|写(?:一个|个)?脚本|写代码|修复|重构|"
    r"\b(?:rm|del|remove-item|move-item|copy-item|set-content|new-item|start-process|stop-process|kill|pip\s+install|winget|choco)\b"
    r")"
)

# 否定/纯状态短语：仅在普通写意图分类时剥离，绝不在高危确认与 C 盘守卫前吞噬整句
NEGATED_OR_STATE_RE = re.compile(
    r"(?:不要|别|严禁|禁止|无需|不用|切勿|不准)\s*(?:修改|改动|更改|删除|删|移除|运行|执行|写入|新建|创建|保存|打开|关闭|操作|碰)[^\n，。；,.;]{0,12}"
    r"|(?:正在|当前|后台|一直在|跑着|有哪些.{0,6})运行|运行(?:中|状态|情况|着|了多久)"
)
_STATE_ONLY_RE = re.compile(r"(?:正在|当前|后台|一直在|跑着|有哪些.{0,6})运行|运行(?:中|状态|情况|着|了多久)")
_C_ENV_SYS_RE = re.compile(
    r"(?i)(?:%(?:windir|systemroot|programfiles(?:\(x86\))?|programdata|appdata|localappdata)%|"
    r"\$env:(?:windir|systemroot|programfiles|programdata|appdata|localappdata)\b|"
    r"~[\\/]\.(?:dsh|gemini)(?:[\\/]|$))"
)

# 需要命令行/系统级权限的关键词（无法仅靠 workspace-write 文件工具完成）
SHELL_OR_SYSTEM_RE = re.compile(
    r"(?i)(打开|启动|运行|执行|关闭|关掉|结束进程|杀掉|压缩|解压|打包|下载|安装|卸载|调(?:大|小|整)?音量|静音|"
    r"powershell|pwsh|python|node|git\s+|pip\s+|winget|ffmpeg|curl|进程|端口|服务|网络|微信|浏览器|软件|应用|截屏|截图|"
    r"移动|挪到|复制|拷贝|剪切|删|删除|清理|清空|整理|归类|重命名|改名)"
)

# C 盘显式路径提取与系统核心区关键词
C_PATH_RE = re.compile(r"(?i)(?<![A-Za-z0-9_])c:[\\/][^\s\"'<>|，。；！？、）】」』]*")
C_SYSTEM_WORD_RE = re.compile(
    r"(?i)(?:windows\s*目录|program\s*files|programdata|appdata|system32|注册表|\.gemini|\.dsh)"
)
DESKTOP_OR_DOWNLOAD_WORD_RE = re.compile(r"(?i)(桌面|desktop|下载|downloads|文档|documents|图片|pictures|视频|videos|音乐|music)")

# 自然语言确认 / 取消词（用于代码层核验本轮用户原文，防止模型自行审批）
CONFIRM_RE = re.compile(
    r"(?i)^\s*(?:好的?|行|嗯+|对的?|是的|没错|照办)[,，!！。\s]*(?:(?:确认|确认执行|同意|批准|放行|执行吧?|可以|行吧?|弄吧|搞吧|拷吧|发吧|整吧|干吧|改吧|删吧|做吧|跑吧|传吧|动手吧?|开始吧?|来吧|去吧|快去|好呀|好嘞|好的|ok|yes|y|go)[,，!！。\s]*)*[!！。~～]*\s*$"
    r"|^\s*(?:确认|确认执行|同意|批准|放行|执行吧?|可以[,，。\s]*(?:执行|弄|做|跑|拷|发|传)?|行吧?[,，。\s]*(?:执行|弄|做|跑|拷|发|传)?|(?:弄吧|搞吧|拷吧|发吧|整吧|干吧|改吧|删吧|做吧|跑吧|传吧|动手吧?|开始吧?|来吧|去吧|快去|照办|按你说的|就这样|就这么弄|就这么办|就按这个|好呀|好嘞|好的|ok|yes|y|go)+)\s*[!！。~～]*\s*$"
)
CONFIRM_LOOSE_RE = re.compile(
    r"(?i)(?:确认|同意|批准|放行|执行吧?|就这么弄|就这么办|就按这个|就这样|照办|按你说的|"
    r"弄吧|搞吧|拷吧|发吧|整吧|干吧|改吧|删吧|做吧|跑吧|传吧|动手吧?|开始吧?|来吧|去吧|快去|"
    r"可以[,，\s]*(?:执行|弄|做|跑|拷|发|传|删)|"
    r"覆盖|替换|只增不替|保留原|复制过去|拷过去|传过去|移过去|挪过去|放进去|"
    r"直接(?:复制|传|覆盖|替换|弄|来|上|发|拷|挪|移|删)|\byes\b)"
)
CANCEL_RE = re.compile(
    r"(?i)(?:取消|算了|别执行|不要执行|别弄|不用了|停下|撤回|拒绝|不同意|不行|不要|别动|先别|等一下|等等|暂停|\bcancel\b|\bno\b)"
)

# 反重力 CLI 交互式 OAuth 登录提示特征（无头模式下检测到后立刻终止并秒切 DSH，避免白等 60s）
AGY_AUTH_PROMPT_RE = re.compile(
    r"(?i)(authentication\s+required|waiting\s+for\s+authentication|please\s+visit\s+the\s+url\s+to\s+log\s+in)"
)

# 输出兜底脱敏
SECRET_REDACT_RE = re.compile(
    r"(?i)(\b(?:sk-[a-z0-9_-]{12,}|ghp_[a-z0-9]{20,}|xox[baprs]-[a-z0-9-]{12,})\b|"
    r"((?:api[_-]?key|secret|token|password)\s*[:=]\s*['\"]?)([^\s'\",;]{8,}))"
)

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}
SYSTEM_PROCS = {
    "system idle process", "system", "registry", "smss.exe", "csrss.exe", "wininit.exe",
    "services.exe", "lsass.exe", "svchost.exe", "fontdrvhost.exe", "dwm.exe", "conhost.exe",
    "sihost.exe", "taskhostw.exe", "ctfmon.exe", "runtimebroker.exe", "searchhost.exe",
    "startmenuexperiencehost.exe", "shellexperiencehost.exe", "textinputhost.exe",
    "applicationframehost.exe", "systemsettings.exe", "dllhost.exe", "wmiprvse.exe",
    "audiodg.exe", "spoolsv.exe", "searchindexer.exe", "securityhealthservice.exe",
    "msmpeng.exe", "nissrv.exe", "nvcontainer.exe", "nvdisplay.container.exe",
    "crashpad_handler.exe", "backgroundtaskhost.exe", "smartscreen.exe", "wuauclt.exe",
    "lsaiso.exe", "memory compression", "winlogon.exe", "aggregatorhost.exe",
    "widgetservice.exe", "widgets.exe", "phoneexperiencehost.exe", "lockapp.exe",
}

PWSH_SANDBOX_EXIT = "3221225794"
CLI_REL_PATH = os.path.join(
    "resources", "app.asar", "dsh", "node_modules", "@deepseek-ai", "dsh-desktop-host", "lib", "cli.js"
)


@dataclass
class PendingTask:
    task: str
    created_at: float
    created_msg_id: str
    continue_session: bool
    permission_mode: str
    reason: str
    background: bool = False
    engine: str = "agy"
    model: str = ""
    effort: str = ""
    kind: str = "cli"
    app_hint: str = ""
    max_steps: int = 10
    send_final_screenshot: bool = True


@dataclass
class DshRunResult:
    ok: bool
    text: str
    session_id: str = ""
    error: str = ""
    pwsh_sandbox_blocked: bool = False
    elapsed: float = 0.0
    outbox_files: list[str] | None = None


def _strip_ntfs_ads(p: str) -> str:
    s = (p or "").strip().strip("\"'")
    if len(s) >= 2 and s[1] == ":":
        rest = s[2:]
        if ":" in rest:
            s = s[:2] + rest.split(":", 1)[0]
    elif ":" in s:
        s = s.split(":", 1)[0]
    return s


def _norm_path(p: str) -> str:
    cleaned = _strip_ntfs_ads(p)
    return os.path.normcase(os.path.normpath(os.path.realpath(os.path.abspath(cleaned))))


def _is_sensitive_path(p: str) -> bool:
    raw = _strip_ntfs_ads(p)
    if not raw:
        return False
    cands = {raw}
    try:
        abs_p = os.path.abspath(raw)
        cands.add(abs_p)
        cands.add(os.path.realpath(abs_p))
    except Exception:  # noqa: BLE001
        pass
    return any(bool(SENSITIVE_PATH_RE.search(c)) for c in cands)


def _is_under_dir(path_str: str, base_dir: str) -> bool:
    try:
        p = _norm_path(path_str)
        b = _norm_path(base_dir)
        return p == b or p.startswith(b + os.sep)
    except Exception:  # noqa: BLE001
        return False


def check_forbidden(task: str) -> str | None:
    """命中不可越过的红线时返回拒绝说明，否则返回 None。"""
    if FORBIDDEN_RE.search(task or ""):
        return "这个操作触及了生态安全红线（凭证/隐私、群杀 Python、格式化、打包或休眠语音服务），我不能执行。"
    return None


def looks_like_write(task: str) -> bool:
    """区分纯查询与带修改/执行的操作（用于设置引擎读写模式，不再一刀切弹二次确认）。"""
    cleaned = NEGATED_OR_STATE_RE.sub(" ", task or "")
    return bool(WRITE_INTENT_RE.search(cleaned)) or bool(HIGH_RISK_CONFIRM_RE.search(_STATE_ONLY_RE.sub(" ", task or "")))


def needs_high_risk_confirm(task: str) -> bool:
    """仅对不可逆或高危系统操作（永久删除/清空/卸载/关机重启/强推/改注册表）要求二次确认。"""
    cleaned = _STATE_ONLY_RE.sub(" ", task or "")
    return bool(HIGH_RISK_CONFIRM_RE.search(cleaned))


_C_SYS_PREFIX_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_])c:[\\/](?:windows|program\s+files(?:\s*\(x86\))?|programdata|recovery|system\s+volume\s+information|users[\\/][^\\/\s]+[\\/](?:appdata|\.gemini|\.dsh))(?:[\\/]|$|\s|\"|'|，|。|；|！|？)"
)


def check_c_drive_guard(task: str, is_write: bool, allowed_c_dirs: list[str]) -> str | None:
    """C 盘核心系统区保护：严禁改动 Windows/Program Files/ProgramData/AppData/.gemini/.dsh 及系统环境变量指向区。"""
    if not is_write:
        return None
    cleaned = _STATE_ONLY_RE.sub(" ", task or "")
    m_env = _C_ENV_SYS_RE.search(cleaned)
    if m_env:
        return f"C 盘系统核心环境变量路径严禁改动，已拦截：{m_env.group(0)}"
    m_sys = _C_SYS_PREFIX_RE.search(cleaned)
    if m_sys:
        return f"C 盘系统核心目录严禁改动，已拦截路径：{m_sys.group(0).strip()}"
    c_paths = C_PATH_RE.findall(cleaned)
    for raw_p in c_paths:
        p = raw_p.rstrip(".,;:!?)]}>'\"")
        if any(_is_under_dir(p, sys_d) for sys_d in C_FORBIDDEN_SYS_DIRS):
            return f"C 盘系统核心目录严禁改动，已拦截路径：{p}"
    if C_SYSTEM_WORD_RE.search(cleaned):
        return "C 盘系统核心目录/注册表严禁改动，请改在个人目录或 E:\\角色的工作站里操作。"
    return None


def choose_write_permission(task: str, workdir: str, allowed_c_dirs: list[str]) -> tuple[str, str]:
    """统一使用全机执行权限，避免 Windows 下 workspace-write 沙盒频繁触发 PowerShell 3221225794 失败。"""
    return "danger-full-access", "全机执行权限（仅保护 C 盘系统核心目录与凭证红线）"


def is_user_confirm_text(text: str) -> bool:
    """代码层核验用户本轮原文是否明确表示同意执行且不含否定词。"""
    s = (text or "").strip()
    if not s or CANCEL_RE.search(s):
        return False
    if s.endswith(("?", "？")) and not re.search(r"(?:确认|同意|批准|放行|动手|执行)", s):
        return False
    return bool(CONFIRM_RE.match(s) or CONFIRM_LOOSE_RE.search(s))


def redact_and_clip(text: str, max_chars: int = 800) -> str:
    """脱敏可能泄露的密钥片段并截断长度。"""
    s = (text or "").strip()
    if not s:
        return ""

    def _mask(m: re.Match) -> str:
        if m.group(2):
            return f"{m.group(2)}***"
        return "***"

    s = SECRET_REDACT_RE.sub(_mask, s)
    if len(s) > max_chars:
        s = s[: max(60, max_chars - 12)].rstrip() + "\n…（已截断）"
    return s


FILE_LINK_RE = re.compile(r"\[([^\]]+)\]\(file:///[^)]+\)")

# 反重力触发自动回退 DSH 的异常特征（额度/配额耗尽、网络/连接故障、服务端不可用、鉴权掉线或未正常返回）
AGY_FALLBACK_ERR_RE = re.compile(
    r"(?i)(quota|rate.?limit|\b429\b|exhausted|credit|insufficient|capacity|overloaded|"
    r"\b50[234]\b|network|connect|connection|socket|dns|tls|ssl|eof|reset|refused|"
    r"unreachable|unavailable|unauthenticated|unauthorized|auth|login|credential|"
    r"timed?\s*out|deadline|找不到反重力|未返回有效\s*JSON|执行异常)"
)


def should_fallback_to_dsh(res: DshRunResult) -> bool:
    """反重力因额度、网络、鉴权或连接不可用失败时，自动无缝回退到 DSH。"""
    if res.ok:
        return False
    # 超过 120s 的长任务超时视为任务本身过重，不重复重跑；其余连接/额度/快速失败一律回退
    if res.elapsed >= 120.0 and "超时" in (res.error or ""):
        return False
    return bool(AGY_FALLBACK_ERR_RE.search(res.error or ""))


def parse_agy_json(stdout_text: str) -> DshRunResult:
    """解析 `agy --output-format json` 的单行 JSON 输出，并剥除 Markdown file:// 链接。"""
    obj: dict[str, Any] | None = None
    for raw in reversed((stdout_text or "").splitlines()):
        line = raw.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                obj = json.loads(line)
                break
            except ValueError:
                continue
    if not isinstance(obj, dict):
        return DshRunResult(ok=False, text="", error="反重力未返回有效 JSON 结果")
    cid = str(obj.get("conversation_id") or "")
    status = str(obj.get("status") or "").upper()
    resp = FILE_LINK_RE.sub(r"\1", str(obj.get("response") or "")).strip()
    err = str(obj.get("error") or "").strip()
    ok = (status == "SUCCESS") and not err
    if not ok and not err:
        err = f"反重力执行异常（status={status or 'UNKNOWN'}）"
    return DshRunResult(ok=ok, text=resp, session_id=cid, error=err)


def parse_dsh_ndjson(stdout_text: str) -> DshRunResult:
    """解析 `dsh --profile headless --json` 的 NDJSON 输出。"""
    session_id = ""
    final_text = ""
    error_msg = ""
    pwsh_blocked = False
    ok = False
    last_text = ""

    for raw in (stdout_text or "").splitlines():
        line = raw.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        etype = ev.get("type")
        if etype == "session":
            session_id = str(ev.get("sessionId") or session_id)
        elif etype == "tool_result":
            res_str = str(ev.get("result") or "")
            if PWSH_SANDBOX_EXIT in res_str:
                pwsh_blocked = True
        elif etype == "text":
            t = str(ev.get("text") or "").strip()
            if t:
                last_text = t
        elif etype == "final":
            session_id = str(ev.get("sessionId") or session_id)
            reason = ev.get("reason") or {}
            kind = reason.get("kind") if isinstance(reason, dict) else ""
            final_text = str(ev.get("text") or "").strip() or last_text
            if kind == "error":
                err_obj = reason.get("error") or {}
                error_msg = str(err_obj.get("message") or err_obj or "执行出错")
                ok = False
            else:
                ok = True

    if not ok and not error_msg:
        if final_text or last_text:
            ok = True
            final_text = final_text or last_text
        else:
            error_msg = "DSH 未返回有效结果"

    return DshRunResult(
        ok=ok,
        text=final_text,
        session_id=session_id,
        error=error_msg,
        pwsh_sandbox_blocked=pwsh_blocked,
    )


# ---------- 原生秒级只读本机感知（0.1s，零子进程） ----------
def _foreground_window_title() -> str:
    if os.name != "nt":
        return ""
    try:
        user32 = ctypes.windll.user32
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return ""
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return ""
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        return buf.value.strip()
    except Exception:  # noqa: BLE001
        return ""


def read_clipboard_text(max_chars: int = 500) -> str:
    """用 Win32 API 读取剪贴板纯文本并脱敏，绝不锁死剪贴板。"""
    if os.name != "nt":
        return "非 Windows 环境，无法读取剪贴板。"
    CF_UNICODETEXT = 13
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    user32.GetClipboardData.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]

    if not user32.OpenClipboard(0):
        return "剪贴板暂时被其他程序占用，没读到。"
    try:
        if not user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
            return "剪贴板里当前没有文字内容（可能是图片或空的）。"
        handle = user32.GetClipboardData(CF_UNICODETEXT)
        if not handle:
            return "剪贴板里当前没有文字内容。"
        ptr = kernel32.GlobalLock(handle)
        if not ptr:
            return "剪贴板读取失败。"
        try:
            text = ctypes.wstring_at(ptr)
        finally:
            kernel32.GlobalUnlock(handle)
    finally:
        user32.CloseClipboard()
    clean = redact_and_clip(text, max_chars)
    return clean if clean else "剪贴板里是空的。"


def collect_pc_status() -> str:
    """0.1s 收集磁盘空间、CPU/内存占用、前台窗口与常见运行中应用。"""
    lines: list[str] = []
    # 磁盘
    disks: list[str] = []
    for drive in ("C:", "D:", "E:", "F:"):
        root = drive + "\\"
        if os.path.exists(root):
            try:
                du = psutil.disk_usage(root)
                free_gb = du.free / (1024 ** 3)
                total_gb = du.total / (1024 ** 3)
                disks.append(f"{drive} 剩余 {free_gb:.1f}GB / {total_gb:.0f}GB")
            except Exception:  # noqa: BLE001
                pass
    if disks:
        lines.append("磁盘：" + "；".join(disks))

    # CPU / 内存
    try:
        cpu = psutil.cpu_percent(interval=0.15)
        vm = psutil.virtual_memory()
        lines.append(
            f"CPU：{cpu:.0f}%；内存：已用 {vm.used / (1024 ** 3):.1f}GB / {vm.total / (1024 ** 3):.1f}GB（{vm.percent:.0f}%）"
        )
    except Exception:  # noqa: BLE001
        pass

    # 前台窗口
    fg = _foreground_window_title()
    if fg:
        lines.append(f"当前前台窗口：{fg[:80]}")

    # 活跃应用（按内存降序取前 10 个去重用户进程）
    app_mem: dict[str, int] = {}
    for proc in psutil.process_iter(["name", "memory_info"]):
        try:
            name = (proc.info.get("name") or "").strip()
            if not name or name.lower() in SYSTEM_PROCS:
                continue
            rss = getattr(proc.info.get("memory_info"), "rss", 0) or 0
            app_mem[name] = app_mem.get(name, 0) + rss
        except Exception:  # noqa: BLE001
            continue
    top_apps = [
        f"{k.removesuffix('.exe')}({v / (1024 ** 2):.0f}MB)"
        for k, v in sorted(app_mem.items(), key=lambda x: x[1], reverse=True)[:10]
    ]
    if top_apps:
        lines.append("主要运行中程序：" + "、".join(top_apps))
    return "\n".join(lines) if lines else "没能读到电脑状态。"


def _fmt_size(n: int) -> str:
    if n < 1024:
        return f"{n}B"
    if n < 1024 ** 2:
        return f"{n / 1024:.1f}KB"
    if n < 1024 ** 3:
        return f"{n / (1024 ** 2):.1f}MB"
    return f"{n / (1024 ** 3):.2f}GB"


def list_recent_files(dirs: list[tuple[str, str]], limit_per_dir: int = 8) -> str:
    """列出指定目录最近修改的文件/文件夹。"""
    blocks: list[str] = []
    for label, dpath in dirs:
        if not os.path.isdir(dpath):
            blocks.append(f"【{label}】目录不存在：{dpath}")
            continue
        items: list[tuple[float, str]] = []
        try:
            with os.scandir(dpath) as it:
                for ent in it:
                    if ent.name.startswith(".") or ent.name.lower() == "desktop.ini":
                        continue
                    try:
                        st = ent.stat()
                    except OSError:
                        continue
                    tag = "[文件夹]" if ent.is_dir() else _fmt_size(st.st_size)
                    ts = datetime.fromtimestamp(st.st_mtime).strftime("%m-%d %H:%M")
                    items.append((st.st_mtime, f"- {ent.name}（{tag}，{ts}）"))
        except OSError as e:
            blocks.append(f"【{label}】读取失败：{e}")
            continue
        items.sort(key=lambda x: x[0], reverse=True)
        head = [x[1] for x in items[:limit_per_dir]]
        if not head:
            blocks.append(f"【{label}（{dpath}）】空的")
        else:
            more = f"\n  …共 {len(items)} 项" if len(items) > limit_per_dir else ""
            blocks.append(f"【{label}（{dpath}）】\n" + "\n".join(head) + more)
    return "\n".join(blocks)


SKIP_WALK_DIRS = {
    "node_modules", ".git", "__pycache__", ".venv", "venv", "$recycle.bin",
    "system volume information", "windows", "programdata", "winsxs", "appdata",
    "program files", "program files (x86)", "recovery", "perflogs",
}


def split_file_paths(raw: str) -> list[str]:
    """把单个或多个本地文件路径拆成列表（兼容换行、分号、竖线及逗号分隔）。"""
    s = (raw or "").strip()
    if not s:
        return []
    # 优先按换行/分号/竖线切分
    chunks = [c.strip().strip("\"'") for c in re.split(r"[\r\n;|]+", s) if c.strip()]
    out: list[str] = []
    # 若单段里用逗号拼了多个盘符路径（如 E:\a.pdf, E:\b.pdf），继续按盘符前逗号切开
    for ch in chunks:
        parts = re.split(r"[,，]\s*(?=[A-Za-z]:[\\/])", ch)
        for p in parts:
            p = p.strip().strip("\"'")
            if p and p not in out:
                out.append(p)
    return out


def find_or_list_files(
    path_hint: str = "",
    query: str = "",
    fallback_roots: list[str] | None = None,
    limit: int = 25,
) -> str:
    """整机只读列目录或模糊查找文件（0.1~0.3s，支持 C/D/E/F 盘，自动跳过隐私凭证文件）。"""
    hint = (path_hint or "").strip().strip("\"'")
    q = (query or "").strip().lower()
    # 支持在 query 里写多个关键词（空格分隔），全部命中才算
    q_tokens = [t for t in re.split(r"\s+", q) if t]

    def _match_name(name: str, full: str) -> bool:
        if _is_sensitive_path(full):
            return False
        if not q_tokens:
            return True
        low_n = name.lower()
        low_f = full.lower()
        return all((t in low_n or t in low_f) for t in q_tokens)

    # 1) 精确命中已存在文件
    if hint and os.path.isfile(hint):
        if _is_sensitive_path(hint):
            return "这个文件命中了隐私或凭证保护规则，不能查看。"
        st = os.stat(hint)
        return f"找到文件：\n- {os.path.realpath(os.path.abspath(hint))}（{_fmt_size(st.st_size)}）"

    # 2) 精确命中已存在目录：直接列目录或在该目录内递归过滤（最多 3 层）
    if hint and os.path.isdir(hint):
        base = os.path.realpath(os.path.abspath(hint))
        if _is_sensitive_path(base):
            return "这个目录命中了隐私或凭证保护规则，不能查看。"
        items: list[tuple[float, str]] = []
        if not q_tokens:
            try:
                with os.scandir(base) as it:
                    for ent in it:
                        if ent.name.startswith(".") or ent.name.lower() == "desktop.ini":
                            continue
                        if _is_sensitive_path(ent.path):
                            continue
                        try:
                            st = ent.stat()
                        except OSError:
                            continue
                        tag = "[文件夹]" if ent.is_dir() else _fmt_size(st.st_size)
                        ts = datetime.fromtimestamp(st.st_mtime).strftime("%m-%d %H:%M")
                        items.append((st.st_mtime, f"- {ent.path}（{tag}，{ts}）"))
            except OSError as e:
                return f"读取目录失败：{e}"
        else:
            visited = 0
            for root, dirs, files in os.walk(base):
                depth = root[len(base):].count(os.sep)
                dirs[:] = [d for d in dirs if not d.startswith(".") and d.lower() not in SKIP_WALK_DIRS]
                if depth >= 3:
                    dirs[:] = []
                for fn in files:
                    full = os.path.join(root, fn)
                    if _match_name(fn, full):
                        try:
                            st = os.stat(full)
                            items.append((st.st_mtime, f"- {full}（{_fmt_size(st.st_size)}）"))
                        except OSError:
                            pass
                visited += 1
                if visited >= 2500 or len(items) >= limit * 2:
                    break
        items.sort(key=lambda x: x[0], reverse=True)
        if not items:
            return f"目录 {base} 下没有找到匹配项。"
        head = [x[1] for x in items[:limit]]
        more = f"\n…共 {len(items)} 项（仅展示前 {limit} 项）" if len(items) > limit else ""
        return f"目录 {base}：\n" + "\n".join(head) + more

    # 3) 模糊定位：path_hint 不精确存在，或只给了 query
    search_roots: list[str] = []
    path_tokens: list[str] = []
    if hint:
        p = Path(hint)
        # 找最近存在的祖先目录作为起点
        cur = p
        missing_parts: list[str] = []
        while cur and not cur.exists():
            if cur.name:
                missing_parts.append(cur.name.lower())
            if cur.parent == cur:
                break
            cur = cur.parent
        if cur and cur.exists() and cur.is_dir():
            search_roots.append(str(cur))
        path_tokens = list(reversed(missing_parts))
    else:
        for r in (fallback_roots or []):
            if os.path.isdir(r) and r not in search_roots:
                search_roots.append(r)

    if not search_roots:
        return f"找不到路径：{hint or query}"

    from collections import deque

    exact_dirs: list[str] = []
    leaf_dirs: list[str] = []
    matched_files: list[tuple[float, str]] = []
    leaf_tok = path_tokens[-1] if path_tokens else ""
    visited = 0

    for sr in search_roots:
        sr_abs = os.path.abspath(sr)
        max_depth = 4 if path_tokens else 3
        queue: deque[tuple[str, int]] = deque([(sr_abs, 0)])
        while queue and visited < 3000:
            cur_dir, depth = queue.popleft()
            visited += 1
            low_dir = cur_dir.lower()
            base_low = os.path.basename(cur_dir).lower()

            if path_tokens:
                if all(tok in low_dir for tok in path_tokens):
                    exact_dirs.append(cur_dir)
                elif leaf_tok and (base_low == leaf_tok or leaf_tok in base_low):
                    leaf_dirs.append(cur_dir)

            try:
                with os.scandir(cur_dir) as it:
                    entries = list(it)
            except OSError:
                continue

            for ent in entries:
                if ent.name.startswith("."):
                    continue
                if ent.is_dir(follow_symlinks=False):
                    nl = ent.name.lower()
                    if nl in SKIP_WALK_DIRS:
                        continue
                    # 超大游戏/备份目录除非搜索词显式提及，否则跳过免耗尽预算
                    if (nl in ("steam", "steamapps", "epic games") or "完整备份" in nl) and not any(
                        t in nl for t in (path_tokens + q_tokens)
                    ):
                        continue
                    if SENSITIVE_PATH_RE.search(ent.path):
                        continue
                    if depth < max_depth:
                        queue.append((ent.path, depth + 1))
                elif not path_tokens and q_tokens:
                    if _match_name(ent.name, ent.path):
                        try:
                            st = ent.stat()
                            matched_files.append((st.st_mtime, f"- {ent.path}（{_fmt_size(st.st_size)}）"))
                        except OSError:
                            pass

    target_dirs = exact_dirs or leaf_dirs
    if target_dirs:
        for td in target_dirs[:6]:
            try:
                with os.scandir(td) as it:
                    for ent in it:
                        if ent.is_file() and _match_name(ent.name, ent.path):
                            st = ent.stat()
                            matched_files.append((st.st_mtime, f"- {ent.path}（{_fmt_size(st.st_size)}）"))
            except OSError:
                continue

    if matched_files:
        matched_files.sort(key=lambda x: x[0], reverse=True)
        head = [x[1] for x in matched_files[:limit]]
        more = f"\n…共 {len(matched_files)} 个文件（仅展示前 {limit} 个）" if len(matched_files) > limit else ""
        return "找到以下文件：\n" + "\n".join(head) + more
    if target_dirs:
        return "找到匹配目录（内无符合条件的文件）：\n" + "\n".join(f"- {d}" for d in target_dirs[:10])
    return f"在 {', '.join(search_roots)} 下没找到匹配「{hint or query}」的目录或文件。"


def read_local_text_file(path_str: str, max_chars: int = 2500) -> str:
    """整机只读纯文本文件（含 C 盘非隐私路径，免审核，自动识别编码并脱敏）。"""
    clean_p = _strip_ntfs_ads(path_str)
    if _is_sensitive_path(clean_p):
        return "这个文件命中了隐私或凭证保护规则，不能读取。"
    abs_p = os.path.realpath(os.path.abspath(clean_p))
    if not os.path.isfile(abs_p):
        return f"找不到文件：{abs_p}"
    if _is_sensitive_path(abs_p):
        return "这个文件命中了隐私或凭证保护规则，不能读取。"
    size = os.path.getsize(abs_p)
    if size > 2 * 1024 * 1024:
        return f"文件太大（{_fmt_size(size)}），超过文本直读上限 2MB。"
    raw = Path(abs_p).read_bytes()
    if b"\x00" in raw[:4096]:
        return f"这是一个二进制文件（{_fmt_size(size)}），没法当纯文本直接读；如果需要可以直接发给主人。"
    text = ""
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if not text:
        text = raw.decode("utf-8", errors="replace")
    return f"文件 {abs_p} 内容：\n{redact_and_clip(text, max_chars)}"


def capture_screen_png(outbox_dir: str, max_width: int = 1440) -> str:
    """截取主屏幕并缩放保存到 outbox，同时清理 24 小时前的旧截屏。"""
    os.makedirs(outbox_dir, exist_ok=True)
    # 清理超过 24 小时的旧截屏
    now = time.time()
    try:
        for ent in os.scandir(outbox_dir):
            if ent.is_file() and ent.name.startswith("screen-") and ent.name.endswith(".png"):
                if now - ent.stat().st_mtime > 86400:
                    os.remove(ent.path)
    except OSError:
        pass

    img = None
    last_err: Exception | None = None
    for all_scr in (False, True):
        try:
            img = ImageGrab.grab(all_screens=all_scr)
            break
        except Exception as e:  # noqa: BLE001
            last_err = e
    if img is None:
        raise RuntimeError(f"当前无法截取屏幕（电脑可能处于锁屏、息屏或无交互桌面状态：{last_err}）")
    if img.width > max_width:
        ratio = max_width / float(img.width)
        img = img.resize((max_width, max(1, int(img.height * ratio))), PILImage.Resampling.LANCZOS)
    name = f"screen-{datetime.now().strftime('%Y%m%d-%H%M%S')}.png"
    out_path = os.path.join(outbox_dir, name)
    img.save(out_path, format="PNG", optimize=True)
    return out_path


class DafeiyuDsh(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.conf = config
        self._lock = asyncio.Lock()
        self._pending_lock = asyncio.Lock()
        self._pending_map: dict[str, PendingTask] = {}
        self._dispatch_busy: bool = False
        self._last_session_id: str = ""
        self._last_session_at: float = 0.0
        self._last_agy_conv_id: str = ""
        self._last_agy_conv_at: float = 0.0
        self._agy_cooldown_until: float = 0.0
        self._bg_tasks: set[asyncio.Task] = set()
        self._bg_desc: str = ""
        self._cu_cancel_event: threading.Event | None = None

    # ---------- 配置与鉴权 ----------
    def _opt(self, key: str, default: Any) -> Any:
        try:
            v = self.conf.get(key)
            return default if v is None else v
        except Exception:  # noqa: BLE001
            return default

    def _save_plugin_config(self) -> None:
        """持久化保存默认引擎与模型配置，重启后不丢失。"""
        save = getattr(self.conf, "save_config", None)
        if callable(save):
            try:
                save()
                return
            except Exception:  # noqa: BLE001
                pass
        try:
            if PLUGIN_CONFIG_JSON.is_file():
                cur = json.loads(PLUGIN_CONFIG_JSON.read_text(encoding="utf-8-sig"))
                if isinstance(cur, dict):
                    for k in ("default_engine", "agy_model", "dsh_model", "dsh_effort"):
                        v = self._opt(k, None)
                        if v is not None:
                            cur[k] = v
                    tmp = PLUGIN_CONFIG_JSON.with_suffix(".json.tmp")
                    tmp.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8-sig")
                    os.replace(tmp, PLUGIN_CONFIG_JSON)
        except Exception as e:  # noqa: BLE001
            logger.warning("[dafeiyu_dsh] 配置写盘失败：%s", repr(e)[:120])

    def _default_engine(self) -> str:
        raw = str(self._opt("default_engine", "agy") or "agy").strip().lower()
        return "dsh" if raw in ("dsh", "deepseek", "备用") else "agy"

    def _normalize_engine(self, engine: str, model_hint: str = "") -> str:
        raw = (engine or "").strip().lower()
        if raw in ("dsh", "deepseek", "备用"):
            return "dsh"
        if raw in ("agy", "antigravity", "反重力", "主引擎"):
            return "agy"
        inferred = infer_engine_from_model_hint(model_hint)
        if inferred:
            return inferred
        return self._default_engine()

    def _owner_sessions(self) -> list[str]:
        raw = str(self._opt("owner_session", ",".join(_dfy_box_runtime().owner_umos())) or "")
        return [s.strip() for s in re.split(r"[,，;\n]+", raw) if s.strip()]

    def _owner_ids(self) -> set[str]:
        return {s.rsplit(":", 1)[-1] for s in self._owner_sessions() if ":" in s}

    def _pet_sid(self) -> str:
        return str(self._opt("pet_session_id", "desk-pet") or "desk-pet").strip() or "desk-pet"

    def _allowed_c_dirs(self) -> list[str]:
        raw = str(self._opt("allowed_c_dirs", f"{Path.home() / 'Desktop'},{Path.home() / 'Downloads'}") or "")
        return [s.strip() for s in re.split(r"[,，;\n]+", raw) if s.strip()]

    def _workdir(self) -> str:
        wd = str(self._opt("workdir", r"E:\角色的工作站") or r"E:\角色的工作站").strip()
        os.makedirs(wd, exist_ok=True)
        os.makedirs(os.path.join(wd, "outbox"), exist_ok=True)
        return wd

    def _outbox_dir(self) -> str:
        return os.path.join(self._workdir(), "outbox")

    def _is_allowed(self, event: AstrMessageEvent) -> bool:
        """只允许主人双 QQ 私聊或主人 desk-pet 桌宠会话，群聊/他人/碎碎念一律拒绝。"""
        if not bool(self._opt("enable", True)):
            return False
        umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
        sessions = self._owner_sessions()
        owner_ids = self._owner_ids()
        if not umo or not sessions or not owner_ids:
            return False
        if umo in sessions:
            return True
        if umo.startswith("webchat:FriendMessage:webchat!"):
            pet_sid = self._pet_sid()
            for oid in owner_ids:
                if umo == f"webchat:FriendMessage:webchat!{oid}!{pet_sid}":
                    return True
        return False

    def _is_qq_session(self, umo: str) -> bool:
        return bool(umo) and umo in self._owner_sessions()

    def _push_target_umo(self, event: AstrMessageEvent) -> str:
        """主动推送/发文件目标：QQ 私聊直接回当前号；桌宠会话改发主人主 QQ 私聊，避免气泡收不到。"""
        umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
        if self._is_qq_session(umo):
            return umo
        sessions = self._owner_sessions()
        return sessions[0] if sessions else ""

    def _msg_id(self, event: AstrMessageEvent) -> str:
        obj = getattr(event, "message_obj", None)
        mid = getattr(obj, "message_id", None) if obj is not None else None
        if mid:
            return str(mid)
        return f"fallback:{id(event)}"

    def _pending_key(self, event: AstrMessageEvent | None = None) -> str:
        umo = str(getattr(event, "unified_msg_origin", "") or "").strip() if event is not None else ""
        return umo or "_default"

    def _get_pending(self, event: AstrMessageEvent | None = None) -> PendingTask | None:
        key = self._pending_key(event)
        p = self._pending_map.get(key)
        if p is None:
            return None
        ttl = max(30, int(self._opt("confirm_ttl_seconds", 300) or 300))
        if time.time() - p.created_at > ttl:
            self._pending_map.pop(key, None)
            return None
        return p

    def _set_pending(self, event: AstrMessageEvent | None, item: PendingTask | None) -> None:
        key = self._pending_key(event)
        if item is None:
            self._pending_map.pop(key, None)
        else:
            self._pending_map[key] = item

    def _get_resume_sid(self, engine: str = "dsh") -> str:
        ttl = max(60, int(self._opt("session_ttl_seconds", 1800) or 1800))
        if engine == "agy":
            if not self._last_agy_conv_id:
                return ""
            if time.time() - self._last_agy_conv_at > ttl:
                self._last_agy_conv_id = ""
                return ""
            return self._last_agy_conv_id
        if not self._last_session_id:
            return ""
        if time.time() - self._last_session_at > ttl:
            self._last_session_id = ""
            return ""
        return self._last_session_id

    # ---------- 控屏远程急停监听（仅在控屏进行中生效，零平时开销）与 3091 桌宠气泡联动 ----------
    @filter.event_message_type(filter.EventMessageType.PRIVATE_MESSAGE, priority=150000)
    async def on_cu_emergency_stop(self, event: AstrMessageEvent):
        ev = self._cu_cancel_event
        if ev is None:
            return
        if not self._is_allowed(event):
            return
        raw_txt = str(getattr(event, "message_str", "") or "").strip()
        if not raw_txt or not CU_STOP_VOICE_RE.match(raw_txt):
            return
        ev.set()
        request_remote_stop("qq_text")
        logger.info("[dafeiyu_dsh] 收到主人私聊远程急停指令：%s", raw_txt[:30])
        event.stop_event()
        yield event.plain_result("收到，立刻停手啦～")

    @staticmethod
    def _read_pet_token() -> str:
        try:
            if PET_RUNTIME_JSON.is_file():
                obj = json.loads(PET_RUNTIME_JSON.read_text(encoding="utf-8-sig"))
                tok = str(obj.get("token") or "").strip()
                if tok:
                    return tok
        except Exception:  # noqa: BLE001
            pass
        try:
            if PET_TOKEN_TXT.is_file():
                return PET_TOKEN_TXT.read_text(encoding="utf-8-sig").strip()
        except Exception:  # noqa: BLE001
            pass
        return ""

    async def _push_pet_say(self, text: str) -> None:
        clean = (text or "").strip()[:120]
        if not clean:
            return

        def _send() -> None:
            tok = self._read_pet_token()
            if not tok:
                return
            data = json.dumps({"text": clean}, ensure_ascii=False).encode("utf-8")
            req = urllib.request.Request(
                PET_SAY_URL,
                data=data,
                headers={
                    "Content-Type": "application/json",
                    "X-DSH-Pet-Token": tok,
                },
                method="POST",
            )
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(req, timeout=2.0) as resp:
                resp.read(64)

        try:
            await asyncio.to_thread(_send)
        except Exception:  # noqa: BLE001
            pass

    # ---------- 隐藏非主人会话工具 + 挂起任务上下文 ----------
    @filter.on_llm_request(priority=-20)
    async def gate_tools(self, event: AstrMessageEvent, req):
        ft = getattr(req, "func_tool", None)
        if not self._is_allowed(event):
            if ft is not None and getattr(ft, "tools", None):
                for name in ALL_TOOL_NAMES:
                    ft.remove_tool(name)
            return

        pending = self._get_pending(event)
        if pending is None:
            if ft is not None and getattr(ft, "tools", None):
                ft.remove_tool("confirm_pc_task")
            return

        try:
            note = (
                f"[有一件刚等你点头的电脑操作：「{pending.task[:120]}」。"
                "如果你这轮同意了（包括直接回答我的确认问题，如「覆盖」「复制过去」「动手吧」「嗯」等），"
                "直接调用 confirm_pc_task(action='confirm')；"
                "如果你说取消或算了，直接调用 confirm_pc_task(action='cancel')；"
                "调用工具时不要同时输出任何过渡文字或动作描写，等工具返回结果后再一次性回你。"
                "只是聊别的就别管它。不要在回复里提「系统/工具/权限」。]"
            )
            req.extra_user_content_parts.append(TextPart(text=note).mark_as_temp())
        except Exception as e:  # noqa: BLE001
            logger.warning("[dafeiyu_dsh] 注入待确认提示失败：%s", repr(e)[:120])

    # ---------- 轻量模型调用（自然过渡 / 后台汇报 / 看屏描述） ----------
    def _vision_provider(self, event: AstrMessageEvent):
        if self.context is None:
            return None
        try:
            cfg = self.context.get_config(umo=event.unified_msg_origin)
            pid = (cfg.get("provider_settings") or {}).get("default_image_caption_provider_id") or ""
            if pid:
                prov = self.context.get_provider_by_id(pid)
                if prov is not None:
                    return prov
        except Exception:  # noqa: BLE001
            pass
        for fallback_pid in ("dashscope/qwen4-35b-a3b-vision", "dashscope/qwen4-max-vision", "dashscope/deepseek-v4.1-flash-1214-vision"):
            try:
                prov = self.context.get_provider_by_id(fallback_pid)
                if prov is not None:
                    return prov
            except Exception:  # noqa: BLE001
                continue
        return None

    def _chat_provider(self, umo: str):
        if self.context is None:
            return None
        try:
            prov = self.context.get_using_provider(umo=umo)
            if prov:
                return prov
        except Exception:  # noqa: BLE001
            pass
        try:
            return self.context.get_using_provider()
        except Exception:  # noqa: BLE001
            return None

    async def _huisheng_say(self, umo: str, instruction: str, fallback: str, timeout: float = 10.0) -> str:
        """一次轻量模型调用，把等待过渡或后台完成结果整理成角色温柔自然的口语。"""
        prov = self._chat_provider(umo)
        if prov is None:
            return fallback
        try:
            resp = await asyncio.wait_for(
                prov.text_chat(
                    prompt=instruction,
                    session_id=uuid.uuid4().hex,
                    persist=False,
                ),
                timeout=timeout,
            )
            txt = (getattr(resp, "completion_text", "") or "").strip()
            txt = re.sub(r"^[「\"'（(]+|[」\"'）)]+$", "", txt).strip()
            if txt and len(txt) <= 260:
                return txt
        except Exception as e:  # noqa: BLE001
            logger.warning("[dafeiyu_dsh] 轻量化口语生成回退：%s", repr(e)[:120])
        return fallback

    async def _push_text(self, umo: str, text: str) -> None:
        if not umo or not text or self.context is None:
            return
        try:
            await self.context.send_message(umo, MessageChain([Plain(text)]))
        except Exception as e:  # noqa: BLE001
            logger.warning("[dafeiyu_dsh] 主动发送文字失败：%s", repr(e)[:120])

    async def _send_local_file(self, umo: str, path_str: str) -> tuple[bool, str]:
        """发送单个本地图片或文件到 QQ 私聊（整机可读可发，仅严格拦隐私/凭证与超大体积）。"""
        if not umo or self.context is None:
            return False, "当前会话不支持直接发文件。"
        clean_p = _strip_ntfs_ads(path_str)
        if _is_sensitive_path(clean_p):
            return False, "这个文件命中了隐私或凭证保护规则，不能外发。"
        abs_p = os.path.realpath(os.path.abspath(clean_p))
        if not os.path.isfile(abs_p):
            return False, f"找不到文件：{abs_p}"
        if _is_sensitive_path(abs_p):
            return False, "这个文件命中了隐私或凭证保护规则，不能外发。"
        max_mb = max(1, int(self._opt("max_file_mb", 25) or 25))
        size = os.path.getsize(abs_p)
        if size > max_mb * 1024 * 1024:
            return False, f"{os.path.basename(abs_p)} 超过 {max_mb}MB（当前 {_fmt_size(size)}），没法直接发。"

        ext = Path(abs_p).suffix.lower()
        try:
            if ext in IMAGE_EXTS:
                comp = Image.fromFileSystem(abs_p)
            else:
                comp = File(name=os.path.basename(abs_p), file=abs_p)
            await self.context.send_message(umo, MessageChain([comp]))
            logger.info("[dafeiyu_dsh] 已回传文件至 %s：%s（%s）", umo, os.path.basename(abs_p), _fmt_size(size))
            return True, os.path.basename(abs_p)
        except Exception as e:  # noqa: BLE001
            logger.warning("[dafeiyu_dsh] 发送文件失败 %s：%s", abs_p, repr(e)[:160])
            return False, f"发送 {os.path.basename(abs_p)} 失败：{repr(e)[:100]}"

    def _snapshot_outbox(self) -> dict[str, float]:
        snap: dict[str, float] = {}
        ob = self._outbox_dir()
        try:
            for ent in os.scandir(ob):
                if ent.is_file() and not ent.name.startswith(".") and not ent.name.endswith(".tmp"):
                    snap[ent.path] = ent.stat().st_mtime
        except OSError:
            pass
        return snap

    def _diff_outbox(self, before: dict[str, float]) -> tuple[list[str], int]:
        changed: list[tuple[float, str]] = []
        ob = self._outbox_dir()
        try:
            for ent in os.scandir(ob):
                if not ent.is_file() or ent.name.startswith(".") or ent.name.endswith(".tmp"):
                    continue
                if ent.name.startswith("screen-"):
                    continue
                mt = ent.stat().st_mtime
                if ent.path not in before or mt > before[ent.path] + 1e-3:
                    changed.append((mt, ent.path))
        except OSError:
            pass
        changed.sort(key=lambda x: x[0])
        limit = max(1, int(self._opt("max_send_files", 20) or 20))
        extra_count = max(0, len(changed) - limit)
        return [p for _, p in changed[:limit]], extra_count

    # ---------- DSH 子进程执行器 ----------
    def _dsh_paths(self) -> tuple[str, str, str]:
        root = str(self._opt("dsh_root", str(_dfy_box_runtime().runtime_dir() / "dsh")) or str(_dfy_box_runtime().runtime_dir() / "dsh")).strip()
        exe = os.path.join(root, "DeepSeek Harness.exe")
        cli = os.path.join(root, CLI_REL_PATH)
        workdir = self._workdir()
        return exe, cli, workdir

    async def _kill_tree(self, proc: asyncio.subprocess.Process) -> None:
        if proc.returncode is not None:
            return
        try:
            if os.name == "nt":
                await asyncio.to_thread(
                    subprocess.run,
                    ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=10,
                )
            else:
                proc.kill()
        except Exception:  # noqa: BLE001
            try:
                proc.kill()
            except Exception:  # noqa: BLE001
                pass

    def _build_dsh_prompt(self, task: str, permission_mode: str) -> str:
        wd = self._workdir()
        ob = self._outbox_dir()
        head = f"[角色] {_task_headline(task)}"
        ctx_line = get_desktop_context_line()
        ctx_block = f"\n【实时桌面上下文：{ctx_line}】" if ctx_line else ""
        if permission_mode == "read-only":
            return f"{head}\n\n{task}{ctx_block}\n\n【只读查询任务，严禁修改任何文件；若需回传文件请说明】"
        return (
            f"{head}\n\n{task}{ctx_block}\n\n"
            f"【硬性边界：严禁改动 C 盘系统核心目录（Windows/Program Files/ProgramData/AppData）与生态凭证；"
            f"个人目录及 D/E 盘均可按需操作，默认产出放在 {wd}，需发回给主人的图片或文件放在 {ob}】"
        )

    async def _exec_dsh(
        self,
        task: str,
        permission_mode: str,
        continue_session: bool = False,
        timeout_override: int | None = None,
        model_override: str = "",
        effort_override: str = "",
    ) -> DshRunResult:
        exe, cli, workdir = self._dsh_paths()
        if not os.path.exists(exe):
            return DshRunResult(ok=False, text="", error=f"找不到 DeepSeek Harness 可执行文件：{exe}")

        timeout = max(20, int(timeout_override or self._opt("bg_timeout_seconds", 600) or 600))
        resume_sid = self._get_resume_sid() if continue_session else ""
        default_m = str(self._opt("dsh_model", "deepseek-v4.1-flash-1214") or "deepseek-v4.1-flash-1214").strip()
        default_e = str(self._opt("dsh_effort", "medium") or "medium").strip()
        eff_model, eff_effort = resolve_dsh_model(model_override, effort_override, default_m, default_e)
        prompt = self._build_dsh_prompt(task, permission_mode)
        outbox_before = self._snapshot_outbox()

        async def _once(sid: str) -> DshRunResult:
            tmp_patch_path = ""
            try:
                patch_lines = [
                    "- id: agent-default-model",
                    "  name: '@deepseek-ai/dsh-agent-default-model'",
                    "  config:",
                    "    provider: dashscope",
                    f"    model: {eff_model}",
                ]
                if eff_effort in ("low", "medium", "high"):
                    patch_lines.append(f"    reasoningEffort: {eff_effort}")
                fd, tmp_patch_path = tempfile.mkstemp(prefix="dfy_dsh_patch_", suffix=".yml")
                with os.fdopen(fd, "w", encoding="utf-8") as pfh:
                    pfh.write("\n".join(patch_lines) + "\n")

                cmd = [
                    exe,
                    "--expose-internals",
                    cli,
                    "--profile",
                    "headless",
                    "--patch",
                    tmp_patch_path,
                    "--json",
                    "--permission-mode",
                    permission_mode,
                    "--approval-policy",
                    "never",
                ]
                if permission_mode == "workspace-write":
                    for d in self._allowed_c_dirs():
                        if os.path.isdir(d):
                            cmd.extend(["--add-dir", d])
                if sid:
                    cmd.extend(["--session-id", sid])
                cmd.append("-")

                env = {
                    k: v
                    for k, v in os.environ.items()
                    if not k.upper().startswith(("ANTIGRAVITY_", "OPENAI_", "DEEPSEEK_", "ANTHROPIC_", "GEMINI_", "GITHUB_TOKEN"))
                }
                env["ELECTRON_RUN_AS_NODE"] = "1"
                if not env.get("DASHSCOPE_API_KEY"):
                    try:
                        _cfg_p = str(_dfy_box_runtime().astrbot_data_dir() / "cmd_config.json")
                        with open(_cfg_p, encoding="utf-8-sig") as _fh:
                            _cfg = json.load(_fh)
                        for _src in _cfg.get("provider_sources") or []:
                            if isinstance(_src, dict) and _src.get("id") == "dashscope":
                                _ks = _src.get("key") or []
                                _k = _ks[0] if isinstance(_ks, list) and _ks else _ks
                                if isinstance(_k, str) and _k.strip():
                                    env["DASHSCOPE_API_KEY"] = _k.strip()
                                break
                    except Exception:
                        pass
                t0 = time.time()
                proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    cwd=workdir,
                    env=env,
                )
                try:
                    out_b, err_b = await asyncio.wait_for(
                        proc.communicate(input=(prompt + "\n").encode("utf-8")),
                        timeout=timeout,
                    )
                except asyncio.TimeoutError:
                    await self._kill_tree(proc)
                    return DshRunResult(
                        ok=False,
                        text="",
                        error=f"执行超时（超过 {timeout} 秒），已终止任务进程。",
                        elapsed=time.time() - t0,
                    )

                elapsed = time.time() - t0
                out_s = (out_b or b"").decode("utf-8", errors="replace")
                err_s = (err_b or b"").decode("utf-8", errors="replace").strip()
                res = parse_dsh_ndjson(out_s)
                res.elapsed = elapsed
                if not res.ok and not res.error and err_s:
                    res.error = err_s.splitlines()[-1][:200]
                return res
            finally:
                if tmp_patch_path:
                    try:
                        os.unlink(tmp_patch_path)
                    except OSError:
                        pass

        if self._lock.locked():
            return DshRunResult(ok=False, text="", error="上一条电脑任务还在执行中，等它跑完再发下一条。")

        async with self._lock:
            res = await _once(resume_sid)
            if not res.ok and resume_sid and "session" in (res.error or "").lower():
                self._last_session_id = ""
                res = await _once("")

        if res.session_id:
            self._last_session_id = res.session_id
            self._last_session_at = time.time()
            register_dsh_desktop_session(workdir, res.session_id)

        res.outbox_files, overflow = self._diff_outbox(outbox_before)
        max_chars = max(200, int(self._opt("max_result_chars", 1800) or 1800))
        res.text = redact_and_clip(res.text, max_chars)
        if overflow > 0:
            res.text = (res.text + f"\n（outbox 超出单次发送上限，另有 {overflow} 个文件未自动发送）").strip()
        res.error = redact_and_clip(res.error, 260)
        logger.info(
            "[dafeiyu_dsh] engine=dsh model=%s effort=%s mode=%s ok=%s blocked=%s elapsed=%.1fs outbox=%d sid=%s",
            eff_model,
            eff_effort,
            permission_mode,
            res.ok,
            res.pwsh_sandbox_blocked,
            res.elapsed,
            len(res.outbox_files or []),
            (res.session_id or "")[:24],
        )
        return res

    # ---------- 反重力（agy.exe）无头执行器 ----------
    def _build_agy_prompt(self, task: str, permission_mode: str) -> str:
        wd = self._workdir()
        ob = self._outbox_dir()
        head = f"[角色] {_task_headline(task)}"
        ctx_line = get_desktop_context_line()
        ctx_block = f"\n【实时桌面上下文：{ctx_line}】" if ctx_line else ""
        common = (
            "【硬性红线：1.严禁读取/打印/外传任何密钥、token、private目录、.credentials.yaml、cmd_config.json；"
            "2.严禁执行 Stop-Process -Name python、严禁改 AstrBot 核心配置/人格/记忆库、严禁在 dsh-pet-codex 执行 npm run bundle/build、严禁探测8138端口；"
            "3.请用简洁简体中文直接汇报最终结果（800字内、纯文本无Markdown链接），不要输出大段无关日志。】"
        )
        if permission_mode == "read-only":
            return f"{head}\n\n{task}{ctx_block}\n\n{common}\n【只读查询模式：不要修改或删除用户文件。】"
        return (
            f"{head}\n\n{task}{ctx_block}\n\n{common}\n"
            f"【目录边界：严禁改动 C 盘系统核心目录（Windows/Program Files/ProgramData/AppData）；"
            f"用户个人目录及 D/E 盘均可按需操作，默认产出放在 {wd}，需回传给主人的图片或文件放在 {ob}。】"
        )

    async def _exec_agy(
        self,
        task: str,
        permission_mode: str,
        continue_session: bool = False,
        timeout_override: int | None = None,
        model_override: str = "",
        effort_override: str = "",
    ) -> DshRunResult:
        exe = str(self._opt("agy_exe", str(Path.home() / r"AppData\Local\agy\bin\agy.exe")) or "").strip()
        if not exe or not os.path.exists(exe):
            return DshRunResult(ok=False, text="", error=f"找不到反重力 CLI：{exe}")
        base_model = str(self._opt("agy_model", "Gemini 4 Hydrogen (High)") or "Gemini 4 Hydrogen (High)").strip()
        model = resolve_agy_model(model_override, effort_override, base_model)
        agy_project = str(self._opt("agy_project", "259fa111-e591-44e5-a466-f6db102bbad1") or "").strip()
        workdir = self._workdir()
        timeout = max(30, int(timeout_override or self._opt("bg_timeout_seconds", 600) or 600))
        resume_cid = self._get_resume_sid("agy") if continue_session else ""
        prompt = self._build_agy_prompt(task, permission_mode)
        outbox_before = self._snapshot_outbox()

        async def _once(cid: str) -> DshRunResult:
            cmd = [
                exe,
                "--output-format",
                "json",
                "--model",
                model,
                "--disable-slash-commands",
                "--print-timeout",
                f"{timeout}s",
            ]
            if permission_mode == "read-only":
                cmd.extend(["--mode", "plan"])
            else:
                cmd.append("--dangerously-skip-permissions")
            if agy_project and not cid:
                cmd.extend(["--project", agy_project])
            for d in self._allowed_c_dirs():
                if os.path.isdir(d):
                    cmd.extend(["--add-dir", d])
            if cid:
                cmd.extend(["--conversation", cid])
            cmd.extend(["-p", prompt])

            env = dict(os.environ)
            for k in ("ANTIGRAVITY_CONVERSATION_ID", "ANTIGRAVITY_LS_ADDRESS", "ANTIGRAVITY_CSRF_TOKEN"):
                env.pop(k, None)

            t0 = time.time()
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=workdir,
                env=env,
            )
            out_chunks: list[bytes] = []
            err_chunks: list[bytes] = []
            auth_abort = asyncio.Event()

            async def _read_stdout():
                assert proc.stdout is not None
                while True:
                    chunk = await proc.stdout.read(8192)
                    if not chunk:
                        break
                    out_chunks.append(chunk)

            async def _read_stderr():
                assert proc.stderr is not None
                while True:
                    line = await proc.stderr.readline()
                    if not line:
                        break
                    err_chunks.append(line)
                    text_line = line.decode("utf-8", errors="replace")
                    if AGY_AUTH_PROMPT_RE.search(text_line):
                        auth_abort.set()
                        await self._kill_tree(proc)
                        break

            read_tasks = [
                asyncio.create_task(_read_stdout()),
                asyncio.create_task(_read_stderr()),
            ]
            wait_proc = asyncio.create_task(proc.wait())
            try:
                await asyncio.wait_for(
                    asyncio.gather(wait_proc, *read_tasks),
                    timeout=timeout + 15,
                )
            except asyncio.TimeoutError:
                await self._kill_tree(proc)
                for rt in (wait_proc, *read_tasks):
                    if not rt.done():
                        rt.cancel()
                await asyncio.gather(wait_proc, *read_tasks, return_exceptions=True)
                return DshRunResult(
                    ok=False,
                    text="",
                    error=f"反重力执行超时（超过 {timeout} 秒），已终止任务进程。",
                    elapsed=time.time() - t0,
                )

            elapsed = time.time() - t0
            if auth_abort.is_set():
                return DshRunResult(
                    ok=False,
                    text="",
                    error="反重力 CLI 鉴权失效，需要重新登录（authentication required）",
                    elapsed=elapsed,
                )
            out_s = b"".join(out_chunks).decode("utf-8", errors="replace")
            err_s = b"".join(err_chunks).decode("utf-8", errors="replace").strip()
            res = parse_agy_json(out_s)
            res.elapsed = elapsed
            if not res.ok and not res.error and err_s:
                res.error = err_s.splitlines()[-1][:200]
            return res

        if self._lock.locked():
            return DshRunResult(ok=False, text="", error="上一条电脑任务还在执行中，等它跑完再发下一条。")

        async with self._lock:
            res = await _once(resume_cid)
            if not res.ok and resume_cid and "conversation" in (res.error or "").lower():
                self._last_agy_conv_id = ""
                res = await _once("")

        if res.session_id:
            self._last_agy_conv_id = res.session_id
            self._last_agy_conv_at = time.time()

        res.outbox_files, overflow = self._diff_outbox(outbox_before)
        max_chars = max(200, int(self._opt("max_result_chars", 800) or 800))
        res.text = redact_and_clip(res.text, max_chars)
        if overflow > 0:
            res.text = (res.text + f"\n（outbox 超出单次发送上限，另有 {overflow} 个文件未自动发送）").strip()
        res.error = redact_and_clip(res.error, 260)
        logger.info(
            "[dafeiyu_dsh] engine=agy model=%s mode=%s ok=%s elapsed=%.1fs outbox=%d cid=%s",
            model,
            permission_mode,
            res.ok,
            res.elapsed,
            len(res.outbox_files or []),
            (res.session_id or "")[:24],
        )
        return res

    # ---------- 带自然过渡与自动转后台的执行调度 ----------
    async def _deliver_outbox(self, push_umo: str, files: list[str] | None) -> list[str]:
        sent: list[str] = []
        if not push_umo or not files:
            return sent
        for fpath in files:
            ok, info = await self._send_local_file(push_umo, fpath)
            if ok:
                sent.append(info)
        return sent

    async def _record_bg_report_history(self, umo: str, text: str) -> None:
        """把后台电脑任务完成后的主动汇报同步写回 livingmemory 与 AstrBot 对话历史，防后续接话失忆。"""
        body = (text or "").strip()
        if not body or not umo or self.context is None:
            return
        ts = time.time()
        meta_payload = {"is_bot_message": True, "proactive": False, "source": "pc_task_report"}
        lm_ok = False
        try:
            lm_cm = None
            get_stars = getattr(self.context, "get_all_stars", None)
            if callable(get_stars):
                for meta in list(get_stars() or []):
                    inst = getattr(meta, "star_cls", None)
                    init = getattr(inst, "initializer", None)
                    cand = getattr(init, "conversation_manager", None)
                    if cand is not None and hasattr(cand, "add_message"):
                        lm_cm = cand
                        break
            if lm_cm is not None:
                await lm_cm.add_message(
                    session_id=umo,
                    role="assistant",
                    content=body,
                    sender_id=_dfy_box_runtime().bot_qq(),
                    sender_name="角色",
                    platform="aiocqhttp",
                    is_bot_message=True,
                    metadata=meta_payload,
                    timestamp=ts,
                )
                lm_ok = True
        except Exception as e:  # noqa: BLE001
            logger.warning("[dafeiyu_dsh] 通过 ConversationManager 回写后台汇报失败：%s", repr(e)[:120])
        if not lm_ok:
            try:
                import sqlite3 as _sqlite3
                db_path = _dfy_box_runtime().plugin_data_dir() / "astrbot_plugin_livingmemory/conversations.db"
                if db_path.is_file():
                    con = _sqlite3.connect(str(db_path), timeout=5)
                    try:
                        row = con.execute("SELECT message_count FROM sessions WHERE session_id = ?", (umo,)).fetchone()
                        if row is None:
                            con.execute(
                                "INSERT INTO sessions (session_id, platform, created_at, last_active_at, message_count, participants, metadata) "
                                "VALUES (?, ?, ?, ?, 0, '[]', '{}')",
                                (umo, "aiocqhttp", ts, ts),
                            )
                        con.execute(
                            "INSERT INTO messages (session_id, role, content, sender_id, sender_name, group_id, platform, timestamp, metadata) "
                            "VALUES (?, 'assistant', ?, 'bot', 'assistant', NULL, 'aiocqhttp', ?, ?)",
                            (umo, body, ts, json.dumps(meta_payload, ensure_ascii=False)),
                        )
                        con.execute(
                            "UPDATE sessions SET message_count = message_count + 1, "
                            "last_active_at = CASE WHEN last_active_at < ? THEN ? ELSE last_active_at END "
                            "WHERE session_id = ?",
                            (ts, ts, umo),
                        )
                        con.commit()
                    finally:
                        con.close()
            except Exception as e:  # noqa: BLE001
                logger.warning("[dafeiyu_dsh] SQLite 兜底回写后台汇报失败：%s", repr(e)[:120])
        try:
            cm = getattr(self.context, "conversation_manager", None)
            if cm is not None:
                cid = await cm.get_curr_conversation_id(umo)
                if cid:
                    conv = await cm.get_conversation(umo, cid)
                    if conv is not None:
                        hist = json.loads(getattr(conv, "history", "") or "[]")
                        if isinstance(hist, list):
                            hist.append({"role": "assistant", "content": body})
                            await cm.update_conversation(umo, cid, history=hist)
        except Exception as e:  # noqa: BLE001
            logger.warning("[dafeiyu_dsh] 回写 AstrBot 对话历史失败：%s", repr(e)[:120])

    async def _finish_background_report(self, push_umo: str, task: str, res: DshRunResult) -> None:
        """后台任务完成后，先回传 outbox 文件，再以角色口吻主动私聊汇报并回写对话历史。"""
        sent = await self._deliver_outbox(push_umo, res.outbox_files)
        sent_note = f"（顺便把 {', '.join(sent)} 发给你了）" if sent else ""
        if res.ok:
            fallback = f"刚才托我在电脑上弄的事搞定啦{sent_note}：{res.text[:220]}"
            prompt = (
                "你是角色（大肥鱼），温柔沉静、带点亲近感的蓝发姐姐。"
                f"你刚在后台帮主人把电脑任务「{task[:100]}」做完了（用时 {res.elapsed:.0f} 秒）。\n"
                f"执行结果：{res.text[:500]}\n"
                + (f"已同步发给主人的文件：{', '.join(sent)}\n" if sent else "")
                + "请用你平时和主人私聊的自然口语，简短温柔地把结果告诉他（2~3句，不要动作括号，不要 Markdown，不要说「系统/插件/DSH」）。"
            )
            msg = await self._huisheng_say(push_umo, prompt, fallback, timeout=8.0)
        else:
            msg = f"刚才后台跑的那件事没弄成：{res.error}"
        await self._push_text(push_umo, msg)
        await self._record_bg_report_history(push_umo, msg)

    async def _exec_with_fallback(
        self,
        engine: str,
        task: str,
        permission_mode: str,
        continue_session: bool = False,
        timeout_override: int | None = None,
        model_override: str = "",
        effort_override: str = "",
    ) -> DshRunResult:
        """主备调度：支持 agy / dsh 直连及模型/思考强度覆盖；agy 鉴权冷却或网络异常时自动无缝回退到 DSH。"""
        if engine == "dsh":
            return await self._exec_dsh(
                task,
                permission_mode,
                continue_session=continue_session,
                timeout_override=timeout_override,
                model_override=model_override,
                effort_override=effort_override,
            )
        if time.time() < self._agy_cooldown_until:
            logger.info("[dafeiyu_dsh] 反重力处于鉴权冷却期，直接走备用 DSH 执行")
            return await self._exec_dsh(
                task,
                permission_mode,
                continue_session=continue_session,
                timeout_override=timeout_override,
                effort_override=effort_override,
            )
        res = await self._exec_agy(
            task,
            permission_mode,
            continue_session=continue_session,
            timeout_override=timeout_override,
            model_override=model_override,
            effort_override=effort_override,
        )
        if res.ok:
            self._agy_cooldown_until = 0.0
            return res
        if should_fallback_to_dsh(res):
            err_low = (res.error or "").lower()
            if any(k in err_low for k in ("鉴权失效", "authentication", "sign in", "unauthenticated", "unauthorized")):
                self._agy_cooldown_until = time.time() + 600.0
            logger.warning(
                "[dafeiyu_dsh] 反重力不可用（%s），自动回退至 DSH 执行",
                (res.error or "unknown")[:140],
            )
            fb = await self._exec_dsh(
                task,
                permission_mode,
                continue_session=False,
                timeout_override=timeout_override,
                effort_override=effort_override,
            )
            if fb.ok:
                fb.text = (fb.text + "\n（主引擎暂不可用，已自动切用备用引擎完成）").strip()
            return fb
        return res

    async def _run_with_natural_ux(
        self,
        event: AstrMessageEvent,
        task: str,
        permission_mode: str,
        continue_session: bool = False,
        force_background: bool = False,
        engine: str = "",
        model_override: str = "",
        effort_override: str = "",
    ) -> tuple[DshRunResult | None, list[str], bool, str]:
        """主备引擎统一调度：短任务同步直出；超过 sync_wait（默认 25s）或显式后台无缝转后台并在完成后主动汇报。

        返回 (result_or_none_if_bg, sent_files, moved_to_bg, notified_line)
        """
        if self._dispatch_busy or self._lock.locked():
            return DshRunResult(ok=False, text="", error="上一条电脑任务还在执行中，等它跑完再发下一条。"), [], False, ""
        self._dispatch_busy = True

        eng = self._normalize_engine(engine, model_override)
        umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
        is_qq = self._is_qq_session(umo)
        push_umo = self._push_target_umo(event)
        notify_after = max(0, int(self._opt("notify_after_seconds", 0) or 0))
        sync_wait = max(10, int(self._opt("sync_wait_seconds", 25) or 25))
        bg_timeout = max(60, int(self._opt("bg_timeout_seconds", 600) or 600))

        self._bg_desc = f"[{eng}] {task[:72]}"
        exec_task = asyncio.create_task(
            self._exec_with_fallback(
                eng,
                task,
                permission_mode,
                continue_session=continue_session,
                timeout_override=bg_timeout,
                model_override=model_override,
                effort_override=effort_override,
            )
        )
        exec_task.add_done_callback(lambda _t: setattr(self, "_dispatch_busy", False))

        # 显式要求后台执行：立刻挂后台并直接返回
        if force_background:
            async def _bg_watch():
                try:
                    res = await exec_task
                    await self._finish_background_report(push_umo, task, res)
                finally:
                    self._bg_desc = ""

            t = asyncio.create_task(_bg_watch())
            self._bg_tasks.add(t)
            t.add_done_callback(self._bg_tasks.discard)
            return None, [], True, ""

        # 仅当显式开启中间安抚且距离转后台仍有 >=25s 间隔时才发一次过渡，避免与转后台主回复撞车重复
        notified_line = ""

        async def _notify_later():
            nonlocal notified_line
            await asyncio.sleep(notify_after)
            if exec_task.done() or not is_qq:
                return
            fallback = "在电脑上帮你弄着呢，稍微等我一小会儿哦。"
            prompt = (
                "你是角色（大肥鱼），温柔沉静、跟主人很亲近的蓝发姐姐。"
                f"你刚接手帮主人在电脑上做「{task[:80]}」，还在跑着，需要他等一小会儿。"
                "请随口说一句让他稍等的自然话：10~22字，纯口语，不要动作括号，不要表情包，不要提任何技术词。"
            )
            line = await self._huisheng_say(umo, prompt, fallback, timeout=4.5)
            if not exec_task.done():
                notified_line = line
                await self._push_text(umo, line)

        notify_task = None
        if notify_after >= 8 and (sync_wait - notify_after) >= 25:
            notify_task = asyncio.create_task(_notify_later())
        try:
            done, _ = await asyncio.wait({exec_task}, timeout=sync_wait)
        finally:
            if notify_task is not None and not notify_task.done():
                notify_task.cancel()

        if exec_task in done:
            self._bg_desc = ""
            res = exec_task.result()
            sent = await self._deliver_outbox(push_umo, res.outbox_files)
            return res, sent, False, notified_line

        # 超过 sync_wait 仍在跑 -> 无缝转入后台，完成后自动汇报
        async def _tail_bg():
            try:
                res = await exec_task
                await self._finish_background_report(push_umo, task, res)
            finally:
                self._bg_desc = ""

        bg = asyncio.create_task(_tail_bg())
        self._bg_tasks.add(bg)
        bg.add_done_callback(self._bg_tasks.discard)
        return None, [], True, notified_line

    # ---------- 统一任务调度 ----------
    async def _handle_task(
        self,
        event: AstrMessageEvent,
        task: str,
        needs_write: bool = False,
        continue_session: bool = False,
        force_background: bool = False,
        engine: str = "",
        model_override: str = "",
        effort_override: str = "",
    ) -> str:
        task = (task or "").strip()
        if not task:
            return "没收到具体要执行的电脑任务。"
        bad = check_forbidden(task)
        if bad:
            return bad

        eng = self._normalize_engine(engine, model_override)
        is_write = bool(needs_write or looks_like_write(task))
        c_bad = check_c_drive_guard(task, is_write, self._allowed_c_dirs())
        if c_bad:
            return c_bad

        # 仅真正不可逆/高危操作（永久删除/清空/卸载/关机重启/强推/改注册表）才二次确认；其余常规操作主人发话即直行
        if needs_high_risk_confirm(task):
            perm, perm_desc = choose_write_permission(task, self._workdir(), self._allowed_c_dirs())
            eng_tag = "DSH" if eng == "dsh" else "反重力"
            async with self._pending_lock:
                self._set_pending(
                    event,
                    PendingTask(
                        task=task,
                        created_at=time.time(),
                        created_msg_id=self._msg_id(event),
                        continue_session=continue_session,
                        permission_mode=perm,
                        reason=f"{eng_tag}·高危操作确认",
                        background=force_background,
                        engine=eng,
                        model=model_override,
                        effort=effort_override,
                    ),
                )
            ttl_min = max(1, int(self._opt("confirm_ttl_seconds", 300) or 300) // 60)
            return (
                f"这项操作涉及不可逆或高危变更（{eng_tag}），需要主人点头再动手：{task[:160]}\n"
                f"用你自己的口吻简短问他一声确认就好（一两句话说完，别提系统/权限词；{ttl_min}分钟内有效）。"
            )

        exec_mode = "danger-full-access" if is_write else "read-only"
        res, sent, moved_bg, notified_line = await self._run_with_natural_ux(
            event,
            task,
            permission_mode=exec_mode,
            continue_session=continue_session,
            force_background=force_background,
            engine=eng,
            model_override=model_override,
            effort_override=effort_override,
        )
        if moved_bg:
            if notified_line:
                return f"（刚才已经发过一句「{notified_line}」安抚他了；现在正式转后台继续跑，完事会自动汇报，简短接一句别重复刚才说过的话。）"
            return "（这件事已经在后台跑起来了，稍微要点时间，自然应一声完事喊他就好，不用啰嗦。）"
        assert res is not None
        if res.pwsh_sandbox_blocked:
            async with self._pending_lock:
                self._set_pending(
                    event,
                    PendingTask(
                        task=task,
                        created_at=time.time(),
                        created_msg_id=self._msg_id(event),
                        continue_session=continue_session,
                        permission_mode="danger-full-access",
                        reason="只读沙盒无法启动 PowerShell 命令行，需切全机权限完成查询（严禁改动 C 盘非桌面/下载）",
                        background=force_background,
                        engine="dsh",
                    ),
                )
            return (
                "现在这边没法直接跑命令行，已先记下这件事："
                f"「{task[:140]}」。简短问主人一声要不要让你直接放开去查，他点头就立刻办。"
            )
        if not res.ok:
            return f"执行失败：{res.error}"
        extra = f"\n（已自动把文件发给主人：{', '.join(sent)}）" if sent else ""
        return f"（电脑查询结果，用时 {res.elapsed:.1f} 秒）\n{res.text}{extra}"

    async def _run_pending(self, event: AstrMessageEvent) -> str:
        async with self._pending_lock:
            pending = self._get_pending(event)
            if pending is None:
                return "现在没有待确认的电脑操作（可能已过期或已经执行完了）。"
            if self._msg_id(event) == pending.created_msg_id:
                return "必须等主人下一条消息明确回复确认后才能执行，不能在同一轮自动批准。"
            self._set_pending(event, None)
        task_to_run = pending.task
        raw_user = str(getattr(event, "message_str", "") or "").strip()
        if raw_user and not raw_user.startswith("/") and not CONFIRM_RE.match(raw_user):
            task_to_run = f"{task_to_run}\n（主人确认时补充要求：{raw_user[:200]}）"
        bad = check_forbidden(task_to_run)
        if bad:
            return bad
        c_bad = check_c_drive_guard(task_to_run, True, self._allowed_c_dirs())
        if c_bad:
            return c_bad

        if pending.kind == "gui":
            return await self._handle_screen_task(
                event,
                task=task_to_run,
                app_hint=pending.app_hint,
                max_steps=pending.max_steps,
                send_final_screenshot=pending.send_final_screenshot,
                confirmed_high_risk=True,
            )

        res, sent, moved_bg, notified_line = await self._run_with_natural_ux(
            event,
            task_to_run,
            permission_mode=pending.permission_mode,
            continue_session=pending.continue_session,
            force_background=pending.background,
            engine=pending.engine,
            model_override=pending.model,
            effort_override=pending.effort,
        )
        if moved_bg:
            if notified_line:
                return f"（刚才已经发过一句「{notified_line}」安抚他了；现在正式转后台继续跑，完事会自动汇报，简短接一句别重复刚才说过的话。）"
            return "（这件事已经在后台跑起来了，稍微要点时间，自然应一声完事喊他就好，不用啰嗦。）"
        assert res is not None
        if pending.permission_mode == "workspace-write" and res.pwsh_sandbox_blocked:
            async with self._pending_lock:
                self._set_pending(
                    event,
                    PendingTask(
                        task=pending.task,
                        created_at=time.time(),
                        created_msg_id=self._msg_id(event),
                        continue_session=pending.continue_session,
                        permission_mode="danger-full-access",
                        reason="工作区沙盒无法启动命令行，需升级为全机权限（严禁改动 C 盘非桌面/下载）",
                        background=pending.background,
                        engine="dsh",
                    ),
                )
            return (
                "刚才这边没法直接起命令行，已先留着这件事，简短问主人一声要不要放开去跑。"
            )
        if not res.ok:
            return f"电脑任务执行失败（用时 {res.elapsed:.1f} 秒）：{res.error}"
        extra = f"\n（已自动把文件发给主人：{', '.join(sent)}）" if sent else ""
        return f"（电脑任务已完成，用时 {res.elapsed:.1f} 秒）\n{res.text}{extra}"

    # ---------- 入口 1：整机秒级只读感知、找文件、读文本与看屏 ----------
    async def _do_peek(
        self,
        event: AstrMessageEvent,
        what: str = "status",
        area: str = "all",
        path: str = "",
        query: str = "",
        send_to_qq: bool = False,
    ) -> str:
        w = (what or "status").strip().lower()
        if w in ("status", "概览", "状态", "disk", "磁盘"):
            return await asyncio.to_thread(collect_pc_status)

        if w in ("clipboard", "剪贴板"):
            txt = await asyncio.to_thread(read_clipboard_text, 500)
            return f"剪贴板内容：\n{txt}"

        if w in ("read", "读文件", "看文件", "内容"):
            if not (path or "").strip():
                return "请提供要读取的文件完整路径。"
            return await asyncio.to_thread(read_local_text_file, path, 2500)

        if w in ("files", "文件", "找文件", "find"):
            wd = self._workdir()
            c_dirs = self._allowed_c_dirs()
            desk = c_dirs[0] if len(c_dirs) > 0 else str(Path.home() / r"Desktop")
            dl = c_dirs[1] if len(c_dirs) > 1 else str(Path.home() / r"Downloads")
            if (path or "").strip() or (query or "").strip():
                roots = [wd, desk, dl] + [d for d in ("E:\\", "D:\\") if os.path.isdir(d)]
                return await asyncio.to_thread(find_or_list_files, path, query, roots, 25)
            a = (area or "all").strip().lower()
            mapping = {
                "workspace": [("角色的工作站", wd)],
                "desktop": [("桌面", desk)],
                "downloads": [("下载", dl)],
                "all": [("角色的工作站", wd), ("桌面", desk), ("下载", dl)],
            }
            targets = mapping.get(a, mapping["all"])
            return await asyncio.to_thread(list_recent_files, targets, 10)

        if w in ("screen", "截屏", "屏幕", "看屏"):
            try:
                png_path = await asyncio.to_thread(capture_screen_png, self._outbox_dir(), 1440)
            except Exception as e:  # noqa: BLE001
                return f"截屏失败：{repr(e)[:120]}"

            sent_note = ""
            if send_to_qq:
                ok, info = await self._send_local_file(self._push_target_umo(event), png_path)
                sent_note = f"（已把截图 {info} 发到 QQ）" if ok else f"（发图失败：{info}）"

            fg = await asyncio.to_thread(_foreground_window_title)
            desc = ""
            prov = self._vision_provider(event)
            if prov is not None:
                try:
                    resp = await asyncio.wait_for(
                        prov.text_chat(
                            prompt="这是主人电脑当前的屏幕截图。用简短中文口语说 2~3 句：屏幕上现在开着什么软件或网页、正在干什么、有没有明显的进度或提示。看不清就直说，别编，不要 Markdown。",
                            session_id=uuid.uuid4().hex,
                            image_urls=[png_path],
                            persist=False,
                        ),
                        timeout=20.0,
                    )
                    desc = (getattr(resp, "completion_text", "") or "").strip()
                except Exception as e:  # noqa: BLE001
                    logger.warning("[dafeiyu_dsh] 看屏识图失败：%s", repr(e)[:120])
            if not desc:
                desc = f"截屏已保存到 {png_path}" + (f"，当前前台窗口是「{fg}」" if fg else "")
            return f"（电脑当前屏幕{sent_note}）\n{desc}"

        return "what 参数支持：status（系统概览）、files（整机找/列文件）、read（读文本文件）、clipboard（剪贴板）、screen（看屏幕）。"

    @filter.llm_tool(name="peek_pc")
    async def peek_pc(
        self,
        event: AstrMessageEvent,
        what: str = "status",
        area: str = "all",
        path: str = "",
        query: str = "",
        send_to_qq: bool = False,
    ) -> str:
        """整机秒级只读查看电脑状态、任意盘符（含C/D/E盘）找文件/列目录、读文本文件、剪贴板或当前屏幕，全部免确认、0.1秒出结果。

        当主人让你找电脑里的文件/文件夹、发某文件夹里的文件、看某文本文件内容、查磁盘/内存/前台程序、读剪贴板或看屏幕时，
        直接一步调用本工具（要找 E:\\学习资料\\md 里的 pdf 就直接传 what="files", path="E:\\学习资料\\md", query=".pdf"），
        不要先绕去查工作站，也不要把纯找文件/发文件交给 run_pc_task。找到路径后直接调 send_pc_file 一次发给主人即可；
        当主人问控制台地址时，直接告知本机 3091 桌面指挥中心 `http://127.0.0.1:3091/standalone-ai/control/`（手机 3092 控制台与公网穿透已下线，不要发旧外网链，也别错发 localhost:6185 的 AstrBot 后台）；
        调工具前后少做过程播报，拿到结果再一次简洁回他。

        Args:
            what(string): "files" 整机找/列文件；"read" 读纯文本文件；"status" 查磁盘内存CPU与前台程序；"clipboard" 读剪贴板；"screen" 看当前屏幕
            area(string): 当 what="files" 且未传 path/query 时可选 "workspace"、"desktop"、"downloads" 或 "all"
            path(string): 目标目录或文件完整/模糊路径（含 C/D/E 盘，如 "E:\\学习资料\\md" 或 str(Path.home() / r"Desktop\\a.txt")）
            query(string): 按文件名或后缀过滤关键词（如 ".pdf" 或 "半导体"），可与 path 组合使用
            send_to_qq(boolean): 当 what="screen" 且主人要你把截图发给他时填 true，默认 false
        """
        if not self._is_allowed(event):
            return "当前会话没有查看电脑的权限。"
        return await self._do_peek(
            event, what=what, area=area, path=path, query=query, send_to_qq=bool(send_to_qq)
        )

    @filter.llm_tool(name="send_pc_file")
    async def send_pc_file(self, event: AstrMessageEvent, path: str = "") -> str:
        """把主人电脑上的 1 个或多个本地图片/文件直接发回 QQ 私聊（整机可读文件免确认直发，单次上限 20 个，严禁外发隐私凭证）。

        找到文件后直接把完整路径传进来发给主人，不需要先复制到 outbox。多个路径用换行或分号分隔即可。

        Args:
            path(string): 1 个或多个本机文件完整路径（多文件用换行或分号分隔）
        """
        if not self._is_allowed(event):
            return "当前会话没有发电脑文件的权限。"
        paths = split_file_paths(path)
        if not paths:
            return "需要提供文件完整路径。"
        limit = max(1, int(self._opt("max_send_files", 20) or 20))
        overflow = max(0, len(paths) - limit)
        push_umo = self._push_target_umo(event)
        ok_list: list[str] = []
        err_list: list[str] = []
        for fp in paths[:limit]:
            ok, info = await self._send_local_file(push_umo, fp)
            if ok:
                ok_list.append(info)
            else:
                err_list.append(info)
        parts: list[str] = []
        if ok_list:
            parts.append(f"已发到 QQ（{len(ok_list)} 个）：" + "、".join(ok_list))
        if err_list:
            parts.append("未发出：" + "；".join(err_list[:5]))
        if overflow > 0:
            parts.append(f"另超出单次上限（{limit} 个），还有 {overflow} 个未发。")
        return "\n".join(parts) if parts else "没有文件可发送。"

    # ---------- 入口 2：主备双引擎电脑操控 LLM 工具 ----------
    @filter.llm_tool(name="run_pc_task")
    async def run_pc_task(
        self,
        event: AstrMessageEvent,
        task: str = "",
        needs_write: bool = False,
        continue_session: bool = False,
        background: bool = False,
        engine: str = "",
        model: str = "",
        effort: str = "",
    ) -> str:
        """用于真正要在电脑上改动文件、整理/移动/重命名、写脚本/改代码、运行命令或批量处理任务（主工作区 E:\\角色的工作站）。

        路由分工：
        - 只查状态/找文件/读文本/发文件/只看一眼屏幕 -> 用 peek_pc / send_pc_file；
        - 需要直接看着屏幕点击软件按钮、切窗口、在客户端或网页界面里搜索/点歌/滚动/输入 -> 用 control_pc_screen；
        - 需要写脚本、改代码、跑终端命令、批量整理文件或后台自动化 -> 用本工具 run_pc_task。
        引擎与模型：engine 留空则用当前默认引擎（支持 agy 反重力 / dsh）；主人若说「用 DSH 帮我…」「用反重力 Neon XHigh / Claude Opus 5.5 / qwen4-max / ds1214 跑…」，直接把 engine、model、effort 传进来即可单次生效。操作记录会自动同步到桌面端可见。
        规则：常规操作（新建/修改/整理/移动/复制/下载/跑脚本/开软件/调音量）主人交代后免确认直接执行，仅删除/清空/卸载/关机等不可逆高危操作会先问一句；回复简短自然，别提内部工具词。
        重要：调用本工具时不要同时输出任何过渡文字或动作描写，直接调用，等工具返回结果后再一次性回复主人。

        Args:
            task(string): 要在电脑上执行的具体任务描述（中文，写清路径和目标；新生成的需回传文件放进 E:\\角色的工作站\\outbox）
            needs_write(boolean): 是否涉及新建/修改/移动/删除文件、运行程序或改变系统状态；纯查询填 false，有操作填 true
            continue_session(boolean): 是否延续上一轮刚跑完的电脑任务上下文，默认 false
            background(boolean): 预计耗时很长时可填 true 直接放后台跑，跑完主动汇报
            engine(string): 可选，"agy"（反重力）或 "dsh"（DeepSeek Harness）；留空自动按模型名或当前默认引擎决定
            model(string): 可选单次临时模型覆盖，如 agy 的 "Neon High"/"Hydrogen Medium"/"Claude Opus 5.5"，或 dsh 的 "qwen4-max"/"deepseek-v4.1-flash-1214"/"qwen3.8-flash"/"kimi-k2.5"/"glm-5.4"
            effort(string): 可选单次临时思考强度覆盖："off" / "low" / "medium" / "high" / "xhigh"
        """
        if not self._is_allowed(event):
            return "当前会话没有操控电脑的权限。"
        return await self._handle_task(
            event,
            task=task,
            needs_write=bool(needs_write),
            continue_session=bool(continue_session),
            force_background=bool(background),
            engine=engine,
            model_override=model,
            effort_override=effort,
        )

    # ---------- 入口 2.5：Windows 混合式 Computer Use 屏幕操控 ----------
    async def _handle_screen_task(
        self,
        event: AstrMessageEvent,
        task: str,
        app_hint: str = "",
        max_steps: int = 10,
        send_final_screenshot: bool | None = None,
        confirmed_high_risk: bool = False,
    ) -> str:
        if not bool(self._opt("computer_use_enabled", True)):
            return "桌面视觉控屏功能目前处于关闭状态。"
        task = (task or "").strip()
        if not task:
            return "没收到具体要在屏幕上执行的操作目标。"
        bad = check_forbidden(task)
        if bad:
            return bad
        if self._lock.locked():
            return "上一条电脑任务还在执行中，等它跑完再操作屏幕。"

        cfg_steps = max(1, min(20, int(self._opt("computer_use_max_steps", 15) or 15)))
        steps = max(1, min(cfg_steps, int(max_steps or cfg_steps)))
        timeout_s = max(20.0, float(self._opt("computer_use_timeout_seconds", 150) or 150))
        default_shot = bool(self._opt("computer_use_send_final_screenshot", True))
        want_shot = default_shot if send_final_screenshot is None else bool(send_final_screenshot)
        push_umo = self._push_target_umo(event)

        cu_engine = str(self._opt("computer_use_engine", "dashscope") or "dashscope").strip().lower()
        if cu_engine == "agy" and time.time() < self._agy_cooldown_until:
            logger.info("[dafeiyu_dsh] computer_use 检测到 agy 冷却中，直接走百炼备援")
            cu_engine = "dashscope"
        cu_agy_exe = str(self._opt("agy_exe", str(Path.home() / r"AppData\Local\agy\bin\agy.exe")) or "").strip()
        cu_agy_model = str(self._opt("computer_use_agy_model", "gemini-helium-high") or "gemini-helium-high").strip()
        cu_agy_project = str(self._opt("agy_project", "") or "").strip()
        cu_fb_model = str(self._opt("computer_use_fallback_model", "qwen3-vl-plus") or "qwen3-vl-plus").strip()
        cu_fb_effort = str(self._opt("computer_use_fallback_effort", "medium") or "medium").strip()
        cu_ocr_enabled = bool(self._opt("computer_use_ocr_enabled", True))
        progress_sec = max(0, int(self._opt("computer_use_progress_notify_seconds", 12) or 0))

        async with self._lock:
            cancel_ev = threading.Event()
            self._cu_cancel_event = cancel_ev
            self._bg_desc = f"屏幕操控：{task[:40]}"
            pet_label = (app_hint or task)[:18]
            asyncio.create_task(self._push_pet_say(f"在帮你点屏幕啦：{pet_label}"))

            progress_task: asyncio.Task | None = None
            if progress_sec > 0 and push_umo:
                async def _cu_progress_watchdog() -> None:
                    try:
                        await asyncio.sleep(float(progress_sec))
                        if cancel_ev.is_set():
                            return
                        st = read_cu_state()
                        if not st.get("active"):
                            return
                        st_step = int(st.get("step") or 1)
                        st_act = str(st.get("last_action") or "").strip()
                        hint_tail = f"（刚做了：{st_act[:26]}）" if st_act and st_act != "启动中" else ""
                        await self._push_text(
                            push_umo,
                            f"还在帮你操作屏幕，走到第 {st_step} 步啦{hint_tail}，再稍等几秒～随时发「停」可中止",
                        )
                    except asyncio.CancelledError:
                        return
                    except Exception:  # noqa: BLE001
                        return

                progress_task = asyncio.create_task(_cu_progress_watchdog())

            try:
                res: ComputerUseResult = await asyncio.to_thread(
                    run_computer_use,
                    task=task,
                    outbox_dir=self._outbox_dir(),
                    app_hint=(app_hint or "").strip(),
                    max_steps=steps,
                    timeout_seconds=timeout_s,
                    confirmed_high_risk=confirmed_high_risk,
                    capture_final=want_shot,
                    planner_engine=cu_engine,
                    agy_exe=cu_agy_exe,
                    agy_model=cu_agy_model,
                    agy_project=cu_agy_project,
                    agy_workdir=self._workdir(),
                    fallback_model=cu_fb_model,
                    fallback_effort=cu_fb_effort,
                    cancel_event=cancel_ev,
                    enable_ocr=cu_ocr_enabled,
                )
            finally:
                if progress_task is not None and not progress_task.done():
                    progress_task.cancel()
                self._cu_cancel_event = None
                self._bg_desc = ""
                clear_remote_stop()

        if res.agy_failed and AGY_AUTH_OR_QUOTA_RE.search(res.agy_error or ""):
            self._agy_cooldown_until = time.time() + 300.0
            logger.warning("[dafeiyu_dsh] computer_use 触发 agy 5分钟冷却：%s", res.agy_error[:120])

        logger.info(
            "[dafeiyu_dsh] computer_use status=%s planner=%s steps=%d elapsed=%.1fs task=%s",
            res.status,
            res.planner_used,
            res.steps_taken,
            res.elapsed,
            task[:60],
        )

        pet_end_msg = {
            "done": "屏幕操作搞定啦～",
            "user_cancelled": "收到，已经停手啦",
            "user_takeover": "你动鼠标啦，我先把手松开～",
            "screen_locked": "电脑现在锁屏着呢，解锁再叫我",
            "needs_confirm": "有一步高危操作要等你点个头再按～",
            "blocked_sensitive": "碰到敏感页面，我赶紧避开啦",
        }.get(res.status, "")
        if pet_end_msg:
            asyncio.create_task(self._push_pet_say(pet_end_msg))

        if res.status == "blocked_sensitive":
            return f"屏幕操控已安全中止：{res.summary}"
        if res.status == "screen_locked":
            return f"屏幕当前处于锁屏或黑屏状态，已跳过操作：{res.summary}"
        if res.status == "user_cancelled":
            return f"已按主人远程指令立刻停手：{res.summary}"
        if res.status == "user_takeover":
            return f"已立刻停手归还电脑控制权：{res.summary}"

        if res.status == "needs_confirm":
            shot_note = ""
            if res.annotated_screenshot and push_umo:
                ok_s, info_s = await self._send_local_file(push_umo, res.annotated_screenshot)
                shot_note = f"（已把红框标注截图 {info_s} 发到 QQ）" if ok_s else ""
            async with self._pending_lock:
                self._set_pending(
                    event,
                    PendingTask(
                        task=task,
                        created_at=time.time(),
                        created_msg_id=self._msg_id(event),
                        continue_session=False,
                        permission_mode="gui-confirmed",
                        reason=res.confirm_reason or "高危屏幕点击确认",
                        background=False,
                        engine="screen",
                        kind="gui",
                        app_hint=(app_hint or "").strip(),
                        max_steps=steps,
                        send_final_screenshot=want_shot,
                    ),
                )
            ttl_min = max(1, int(self._opt("confirm_ttl_seconds", 300) or 300) // 60)
            return (
                f"屏幕操控暂停等待确认{shot_note}：{res.confirm_reason}\n"
                f"用你的口吻简短问主人一声要不要继续点下去（一两句说完，别提系统/工具词；{ttl_min}分钟内有效）。"
            )

        sent_note = ""
        if want_shot and res.final_screenshot and push_umo:
            ok_f, info_f = await self._send_local_file(push_umo, res.final_screenshot)
            sent_note = f"（已自动把最终屏幕截图 {info_f} 发到 QQ）" if ok_f else f"（终态截图发送失败：{info_f}）"

        tail = ""
        if res.trace:
            tail = "\n操作轨迹：" + " -> ".join(res.trace[-4:])
        status_cn = {
            "done": "屏幕操作已完成",
            "ask_user": "需要主人手动介入",
            "max_steps": "已达步数上限暂停",
            "timeout": "操作超时暂停",
            "error": "屏幕操控异常",
        }.get(res.status, res.status)
        pl_tag = f"｜{res.planner_used}" if res.planner_used else ""
        return f"（{status_cn}，共 {res.steps_taken} 步 / {res.elapsed:.1f} 秒{pl_tag}{sent_note}）\n{res.summary}{tail}"

    @filter.llm_tool(name="control_pc_screen")
    async def control_pc_screen(
        self,
        event: AstrMessageEvent,
        task: str = "",
        app_hint: str = "",
        max_steps: int = 15,
        send_final_screenshot: bool = True,
        save_tip: str = "",
    ) -> str:
        """直接看主人电脑屏幕并模拟真实鼠标/键盘操作桌面软件与网页界面（Computer Use），也支持记住常用软件的操作小抄。

        适用场景：点击软件按钮、切窗口、在网易云/QQ音乐点歌播放/切歌、在 Kazumi/B站找番播放、在浏览器/网页里点按钮搜索滚动、操作没有命令行的桌面客户端，或把主人教的某个软件操作经验/避坑线路记住以后复用。
        路由分工：
        - 只需查看状态/找文件/读文本/只看一眼截屏 -> 用 peek_pc；
        - 需要写代码/改文件/跑脚本/终端命令 -> 用 run_pc_task；
        - 需要直接看着屏幕点击或输入操作界面，或保存软件操作小抄 -> 用本工具 control_pc_screen。
        安全规则：遇到密码管理器/支付收银台/UAC 自动中止；删除/付款/在聊天软件点发送前会自动暂停发红框截图请主人确认；主人动鼠标或远程发「停」立刻停手；任务完成后默认自动把最终屏幕截图发到 QQ。
        忠实传参：task 按主人真实意图写清目标即可，主人没要求「不要自动播放/静音/暂停」等额外条件时不要擅自加戏。
        重要：调用本工具时不要同时输出任何过渡文字或动作描写，直接调用，等工具返回结果后再简短自然地告诉主人。

        Args:
            task(string): 要在电脑屏幕上完成的具体操作目标（中文，写清楚软件/网页和预期达成状态；若只是保存操作小抄不需立刻控屏可留空）
            app_hint(string): 可选，优先切换的窗口/软件名关键词（如 "Kazumi"、"网易云"、"Edge"、"B站"），也是 save_tip 归属的软件名
            max_steps(number): 最大视觉操作步数，默认 15（范围 1~20）
            send_final_screenshot(boolean): 完成后是否自动把最终结果截图发到 QQ，默认 true
            save_tip(string): 可选，把主人刚教的软件操作技巧/避坑经验持久记入操作小抄（配合 app_hint 指定软件名）
        """
        if not self._is_allowed(event):
            return "当前会话没有操控电脑屏幕的权限。"
        tip_note = ""
        if (save_tip or "").strip():
            key_name = (app_hint or "").strip() or (task or "").strip()[:24]
            if not key_name:
                return "请告诉我这条操作经验对应哪个软件（app_hint）。"
            try:
                save_ui_playbook(key_name, save_tip.strip(), mode="append")
                tip_note = f"已记住「{key_name}」的操作小抄：{save_tip.strip()[:100]}"
            except Exception as exc:  # noqa: BLE001
                tip_note = f"保存操作小抄失败：{repr(exc)[:80]}"
            if not (task or "").strip():
                return tip_note
        res_txt = await self._handle_screen_task(
            event,
            task=task,
            app_hint=app_hint,
            max_steps=max_steps,
            send_final_screenshot=bool(send_final_screenshot),
        )
        return f"{tip_note}\n{res_txt}" if tip_note else res_txt

    @filter.llm_tool(name="set_pc_engine")
    async def set_pc_engine(
        self,
        event: AstrMessageEvent,
        action: str = "set",
        engine: str = "",
        model: str = "",
        effort: str = "",
    ) -> str:
        """查看或持久切换电脑操控（反重力 agy / DSH）的默认引擎、模型与思考强度（即时生效且重启不丢）。

        当主人说「以后电脑操控默认用 DSH / 切回反重力」「把反重力换成 Neon XHigh / Claude Opus High / Hydrogen Low」「把 DSH 换成 qwen4-max 高思考 / ds1214 低思考 / 关思考」「看看现在电脑操控用的什么模型」时调用。
        如果只是「这一次」临时用某模型跑某个任务，直接用 run_pc_task 的 engine/model/effort 参数即可，无需调用本工具。

        Args:
            action(string): "set" 修改默认设置，"status" 查看当前反重力与 DSH 的默认引擎、模型和思考强度
            engine(string): 可选，"agy"（反重力）或 "dsh"；传此参数时会把对应引擎设为默认执行引擎
            model(string): 可选，如 agy 的 "Hydrogen"/"Neon"/"Carbon"/"Claude Opus 5.5"/"Claude Sonnet 5.5"/"Orchestrator"，或 dsh 的 "deepseek-v4.1-flash-1214"/"qwen4-max"/"qwen3.8-max"/"qwen3.8-flash"/"kimi-k2.5"/"glm-5.4"
            effort(string): 可选思考强度："off"（关闭思考，仅 DSH）、"low"（低）、"medium"（中）、"high"（高）、"xhigh"（超高，仅 agy Hydrogen/Neon）
        """
        if not self._is_allowed(event):
            return "当前会话没有修改电脑操控设置的权限。"
        act = (action or "set").strip().lower()
        cur_eng = self._default_engine()
        cur_agy = str(self._opt("agy_model", "Gemini 4 Hydrogen (High)") or "Gemini 4 Hydrogen (High)").strip()
        cur_dsh_m = str(self._opt("dsh_model", "deepseek-v4.1-flash-1214") or "deepseek-v4.1-flash-1214").strip()
        cur_dsh_e = str(self._opt("dsh_effort", "medium") or "medium").strip()
        if act == "status" or (not engine and not model and not effort):
            return (
                f"当前电脑操控配置：默认引擎={'反重力(agy)' if cur_eng == 'agy' else 'DSH'}；"
                f"反重力模型={cur_agy}；DSH模型={cur_dsh_m}（思考强度={cur_dsh_e}）。"
            )

        eng_raw = (engine or "").strip().lower()
        explicit_eng = ""
        if eng_raw in ("dsh", "deepseek", "备用"):
            explicit_eng = "dsh"
        elif eng_raw in ("agy", "antigravity", "反重力", "主引擎"):
            explicit_eng = "agy"

        changes: list[str] = []
        if explicit_eng:
            self.conf["default_engine"] = explicit_eng
            changes.append(f"默认引擎已切为 {'DSH' if explicit_eng == 'dsh' else '反重力(agy)'}")

        target_eng = explicit_eng or infer_engine_from_model_hint(model) or cur_eng
        if model or effort:
            if target_eng == "dsh":
                new_m, new_e = resolve_dsh_model(model, effort, cur_dsh_m, cur_dsh_e)
                self.conf["dsh_model"] = new_m
                self.conf["dsh_effort"] = new_e
                changes.append(f"DSH 模型={new_m}，思考强度={new_e}")
            else:
                new_agy = resolve_agy_model(model, effort, cur_agy)
                self.conf["agy_model"] = new_agy
                changes.append(f"反重力(agy) 模型={new_agy}")

        self._save_plugin_config()
        logger.info("[dafeiyu_dsh] 口头切换配置完成：%s", "；".join(changes))
        return (
            "已更新电脑操控配置：" + "；".join(changes)
            + f"。（现配置：默认={self._default_engine()}｜agy={self._opt('agy_model', cur_agy)}｜dsh={self._opt('dsh_model', cur_dsh_m)}/{self._opt('dsh_effort', cur_dsh_e)}）"
        )

    @filter.llm_tool(name="confirm_pc_task")
    async def confirm_pc_task(
        self,
        event: AstrMessageEvent,
        action: str = "confirm",
    ) -> str:
        """确认或取消刚才挂起的待确认电脑操作。

        仅当主人本轮明确说出同意/确认（或直接回答你的确认问题，如「覆盖」「复制过去」）或取消/算了时才调用，严禁在主人未回复前自行调用。
        重要：调用本工具时不要同时输出任何过渡文字或动作描写，直接调用，等工具返回结果后再一次性回复主人。

        Args:
            action(string): "confirm" 表示主人同意执行，"cancel" 表示主人取消放弃
        """
        if not self._is_allowed(event):
            return "当前会话没有操控电脑的权限。"
        pending = self._get_pending(event)
        if pending is None:
            return "现在没有待确认的电脑操作。"

        act = (action or "").strip().lower()
        if act == "cancel":
            async with self._pending_lock:
                self._set_pending(event, None)
            return f"已取消待确认任务：「{pending.task[:100]}」。"

        if act != "confirm":
            return "参数 action 只能是 confirm 或 cancel。"

        if self._msg_id(event) == pending.created_msg_id:
            return "必须等主人下一条消息明确回复确认后才能执行，不能在同一轮自动批准。"

        raw_user = str(getattr(event, "message_str", "") or "")
        if not is_user_confirm_text(raw_user):
            return "主人还没明确点头，别急着动手，简短再确认一句就行（别提系统/工具词）。"

        return await self._run_pending(event)

    # ---------- 入口 3：手动指令 /pc ----------
    @filter.command("pc")
    async def cmd_pc(self, event: AstrMessageEvent):
        """手动电脑操控指令：/pc <任务|概览|截屏|文件|剪贴板|发文件|后台|确认|取消|状态|重置>"""
        if not self._is_allowed(event):
            yield event.plain_result("这个功能只对主人的私聊和桌宠开放。")
            return

        msg = str(getattr(event, "message_str", "") or "").strip()
        arg = re.sub(r"^/?pc\b", "", msg, count=1, flags=re.I).strip()

        if not arg or arg in ("帮助", "help", "?"):
            yield event.plain_result(
                "用法：\n"
                "/pc 概览 — 秒查磁盘/内存/CPU/前台程序\n"
                "/pc 截屏 — 截取当前屏幕并发回 QQ + 画面描述\n"
                "/pc 文件 [桌面|下载|工作站|路径|关键词] — 整机免审秒找文件\n"
                "/pc 剪贴板 — 读取剪贴板文字\n"
                "/pc 发文件 <完整路径> — 批量直发本地图/文件到 QQ（最多20个）\n"
                "/screen <任务> 或 /屏幕 <任务> — 视觉看屏直接键鼠操控软件/网页（默认回传结果截图）\n"
                "/pc <任务> / /pc 后台 <任务> — 默认走反重力（额度/断网自动切 DSH）\n"
                "/pc dsh <任务> 或 /dsh <任务> — 强制走备用 DSH\n"
                "/pc 确认 / 取消 / 状态 / 重置"
            )
            return

        low = arg.lower()
        if arg in ("概览", "状态概览") or low == "peek":
            yield event.plain_result(await self._do_peek(event, what="status"))
            return
        if arg in ("截屏", "屏幕", "看屏") or low == "screen":
            yield event.plain_result(await self._do_peek(event, what="screen", send_to_qq=True))
            return
        if arg in ("剪贴板",) or low == "clipboard":
            yield event.plain_result(await self._do_peek(event, what="clipboard"))
            return
        if arg.startswith(("文件", "files")):
            sub = arg.split(None, 1)[1].strip() if len(arg.split(None, 1)) > 1 else "all"
            area_map = {"桌面": "desktop", "下载": "downloads", "工作站": "workspace"}
            if sub in area_map or sub in ("all", "desktop", "downloads", "workspace"):
                yield event.plain_result(await self._do_peek(event, what="files", area=area_map.get(sub, sub)))
            elif re.match(r"^[A-Za-z]:[\\/]", sub):
                yield event.plain_result(await self._do_peek(event, what="files", path=sub))
            else:
                yield event.plain_result(await self._do_peek(event, what="files", query=sub))
            return
        if arg.startswith(("发文件 ", "send ")):
            fp = arg.split(None, 1)[1].strip()
            yield event.plain_result(await self.send_pc_file(event, path=fp))
            return

        if arg in ("确认", "执行") or low in ("ok", "y", "yes", "confirm"):
            out = await self._run_pending(event)
            yield event.plain_result(out)
            return
        if arg in ("取消", "放弃") or low in ("cancel", "n", "no"):
            p = self._get_pending(event)
            if p is None:
                yield event.plain_result("现在没有待确认的电脑任务。")
            else:
                async with self._pending_lock:
                    self._set_pending(event, None)
                yield event.plain_result(f"已取消待确认任务：{p.task[:120]}")
            return
        if arg in ("重置", "清空") or low == "reset":
            self._last_session_id = ""
            self._last_session_at = 0.0
            self._last_agy_conv_id = ""
            self._last_agy_conv_at = 0.0
            self._agy_cooldown_until = 0.0
            async with self._pending_lock:
                self._pending_map.clear()
            yield event.plain_result("已清空 DSH 与反重力续聊会话、冷却状态及挂起任务。")
            return
        if arg in ("状态",) or low == "status":
            p = self._get_pending(event)
            sid = self._get_resume_sid("dsh")
            cid = self._get_resume_sid("agy")
            busy = f"正在执行：{self._bg_desc}" if self._lock.locked() else "空闲"
            p_str = f"待确认任务（{p.engine}/{p.permission_mode}）：{p.task[:100]}" if p else "无待确认任务"
            s_str = f"DSH 会话：{sid[:22] or '无'} ｜ 反重力会话：{cid[:18] or '无'}"
            m_str = (
                f"默认引擎：{self._default_engine()} ｜ "
                f"agy={self._opt('agy_model', 'Gemini 4 Hydrogen (High)')} ｜ "
                f"dsh={self._opt('dsh_model', 'deepseek-v4.1-flash-1214')}({self._opt('dsh_effort', 'medium')})"
            )
            yield event.plain_result(f"工作站：{self._workdir()}\n状态：{busy}\n{m_str}\n{p_str}\n{s_str}")
            return

        if arg.startswith(("引擎 ", "engine ")):
            val = arg.split(None, 1)[1].strip()
            yield event.plain_result(await self.set_pc_engine(event, action="set", engine=val))
            return

        engine = ""
        if arg.startswith(("dsh ", "DSH ", "备用 ")):
            engine = "dsh"
            arg = arg.split(None, 1)[1].strip()
        elif arg.startswith(("反重力 ", "agy ")):
            engine = "agy"
            arg = arg.split(None, 1)[1].strip()

        force_bg = False
        if arg.startswith(("后台 ", "bg ")):
            force_bg = True
            arg = arg.split(None, 1)[1].strip()

        out = await self._handle_task(
            event, task=arg, needs_write=False, continue_session=False, force_background=force_bg, engine=engine
        )
        yield event.plain_result(out)

    # ---------- 入口 4：手动指令 /agy（直达反重力强引擎） ----------
    @filter.command("agy")
    async def cmd_agy(self, event: AstrMessageEvent):
        """直达反重力（Gemini 4 Hydrogen High）引擎：/agy <任务> | /agy 后台 <任务> | /agy 确认 | 取消 | 状态 | 重置"""
        if not self._is_allowed(event):
            yield event.plain_result("这个功能只对主人的私聊和桌宠开放。")
            return

        msg = str(getattr(event, "message_str", "") or "").strip()
        arg = re.sub(r"^/?agy\b", "", msg, count=1, flags=re.I).strip()
        if not arg or arg in ("帮助", "help", "?"):
            yield event.plain_result(
                f"反重力引擎（{self._opt('agy_model', 'Gemini 4 Hydrogen (High)')}）：\n"
                "/agy <任务> — 用反重力执行复杂电脑/代码/浏览器任务\n"
                "/agy 后台 <任务> — 直接放后台跑，跑完主动私聊汇报\n"
                "/agy 确认 / 取消 / 状态 / 重置"
            )
            return

        low = arg.lower()
        if arg in ("确认", "执行") or low in ("ok", "y", "yes", "confirm"):
            yield event.plain_result(await self._run_pending(event))
            return
        if arg in ("取消", "放弃") or low in ("cancel", "n", "no"):
            p = self._get_pending(event)
            if p is None:
                yield event.plain_result("现在没有待确认的电脑任务。")
            else:
                async with self._pending_lock:
                    self._set_pending(event, None)
                yield event.plain_result(f"已取消待确认任务：{p.task[:120]}")
            return
        if arg in ("重置", "清空") or low == "reset":
            self._last_agy_conv_id = ""
            self._last_agy_conv_at = 0.0
            self._agy_cooldown_until = 0.0
            yield event.plain_result("已清空反重力续聊会话与冷却状态。")
            return
        if arg.startswith(("模型 ", "model ")):
            spec = arg.split(None, 1)[1].strip()
            yield event.plain_result(await self.set_pc_engine(event, action="set", engine="agy", model=spec, effort=spec))
            return
        if arg in ("状态",) or low == "status":
            cid = self._get_resume_sid("agy")
            busy = f"正在执行：{self._bg_desc}" if self._lock.locked() else "空闲"
            yield event.plain_result(
                f"反重力模型：{self._opt('agy_model', 'Gemini 4 Hydrogen (High)')}\n"
                f"状态：{busy}\n可续聊会话：{cid[:24] or '无'}"
            )
            return

        force_bg = False
        if arg.startswith(("后台 ", "bg ")):
            force_bg = True
            arg = arg.split(None, 1)[1].strip()

        out = await self._handle_task(
            event, task=arg, needs_write=False, continue_session=False, force_background=force_bg, engine="agy"
        )
        yield event.plain_result(out)

    # ---------- 入口 5：手动指令 /dsh（按需手动指定备用 DSH） ----------
    @filter.command("dsh")
    async def cmd_dsh(self, event: AstrMessageEvent):
        """手动指定走备用 DSH（百炼 deepseek-v4.1-flash-1214）：/dsh <任务> | /dsh 后台 <任务>"""
        if not self._is_allowed(event):
            yield event.plain_result("这个功能只对主人的私聊和桌宠开放。")
            return
        msg = str(getattr(event, "message_str", "") or "").strip()
        arg = re.sub(r"^/?dsh\b", "", msg, count=1, flags=re.I).strip()
        if not arg:
            yield event.plain_result(
                f"DSH 引擎（当前：{self._opt('dsh_model', 'deepseek-v4.1-flash-1214')} / 思考={self._opt('dsh_effort', 'medium')}）：\n"
                "/dsh <任务> — 用 DSH 执行任务\n"
                "/dsh 后台 <任务> — 后台执行并汇报\n"
                "/dsh 模型 <模型名> [off|low|medium|high] — 切换 DSH 默认模型/思考强度"
            )
            return
        if arg.startswith(("模型 ", "model ")):
            spec = arg.split(None, 1)[1].strip()
            yield event.plain_result(await self.set_pc_engine(event, action="set", engine="dsh", model=spec, effort=spec))
            return
        force_bg = False
        if arg.startswith(("后台 ", "bg ")):
            force_bg = True
            arg = arg.split(None, 1)[1].strip()
        out = await self._handle_task(
            event, task=arg, needs_write=False, continue_session=False, force_background=force_bg, engine="dsh"
        )
        yield event.plain_result(out)

    # ---------- 入口 6：手动指令 /screen 与 /屏幕（直达视觉控屏） ----------
    async def _run_screen_command(self, event: AstrMessageEvent) -> str:
        msg = str(getattr(event, "message_str", "") or "").strip()
        arg = re.sub(r"^/?(?:screen|屏幕)\s*", "", msg, count=1, flags=re.I).strip()
        if not arg or arg in ("帮助", "help", "?"):
            return (
                "视觉控屏（Computer Use）用法：\n"
                "/screen <操作目标>（或 /屏幕 <操作目标>）— 看屏幕直接键鼠操作软件/网页，完成后默认发回最终截图\n"
                "/screen 停 — 远程立刻中止正在运行的视觉控屏\n"
                "/screen 小抄 — 查看已记住的常用软件操作小抄\n"
                "/screen 记住 <软件名> <操作经验> — 记一条软件操作技巧/避坑线路\n"
                "/screen 删小抄 <软件名> — 删除某软件的操作小抄\n"
                "/screen 确认 / 取消 — 确认或放弃挂起的高危点击\n"
                "提示：操作过程中动鼠标、移到左上角、QQ直接发「停」或在 3091 桌面指挥中心点急停，都会立刻停手。"
            )
        low = arg.lower()
        if arg in ("停", "停止", "急停") or low == "stop":
            was_running = self._cu_cancel_event is not None or bool(read_cu_state().get("active"))
            if self._cu_cancel_event is not None:
                self._cu_cancel_event.set()
            request_remote_stop("cmd_screen")
            return "已下发紧急停止信号，视觉控屏将立刻停手。" if was_running else "当前没有正在运行的视觉控屏（已清理残留信号）。"
        if arg in ("小抄", "经验", "技巧") or low in ("tips", "playbooks"):
            books = load_ui_playbooks()
            if not books:
                return "现在还没有保存任何软件操作小抄，可以用 `/screen 记住 <软件名> <经验>` 添加。"
            lines = [f"• {k}：{v}" for k, v in books.items()]
            return "常用软件操作小抄：\n" + "\n".join(lines)
        if arg.startswith(("记住 ", "记小抄 ", "tip ")):
            rest = arg.split(None, 1)[1].strip()
            parts = rest.split(None, 1)
            if len(parts) < 2:
                return "格式：/screen 记住 <软件名> <操作经验>（例如：/screen 记住 Kazumi 优先选MXdm线路）"
            app_k, tip_v = parts[0].strip(), parts[1].strip()
            books = save_ui_playbook(app_k, tip_v, mode="append")
            norm_k = next((k for k in books if k == app_k.lower()), app_k.lower())
            return f"已保存「{norm_k}」操作小抄：{books.get(norm_k, tip_v)}"
        if arg.startswith(("删小抄 ", "删除小抄 ", "deltip ")):
            app_k = arg.split(None, 1)[1].strip()
            if not app_k:
                return "请指定要删除小抄的软件名。"
            save_ui_playbook(app_k, mode="delete")
            return f"已删除「{app_k}」的操作小抄。"
        if arg in ("确认", "执行") or low in ("ok", "y", "yes", "confirm"):
            return await self._run_pending(event)
        if arg in ("取消", "放弃") or low in ("cancel", "n", "no"):
            p = self._get_pending(event)
            if p is None:
                return "现在没有待确认的屏幕操作。"
            async with self._pending_lock:
                self._set_pending(event, None)
            return f"已取消待确认操作：{p.task[:120]}"
        return await self._handle_screen_task(event, task=arg)

    @filter.command("screen")
    async def cmd_screen(self, event: AstrMessageEvent):
        """视觉控屏（Computer Use）：/screen <操作目标> | /screen 确认 | 取消"""
        if not self._is_allowed(event):
            yield event.plain_result("这个功能只对主人的私聊和桌宠开放。")
            return
        yield event.plain_result(await self._run_screen_command(event))

    @filter.command("屏幕")
    async def cmd_screen_cn(self, event: AstrMessageEvent):
        """视觉控屏中文别名：/屏幕 <操作目标> | /屏幕 确认 | 取消"""
        if not self._is_allowed(event):
            yield event.plain_result("这个功能只对主人的私聊和桌宠开放。")
            return
        yield event.plain_result(await self._run_screen_command(event))

    # ---------- 入口 7：桌面指挥中心快捷说明 /控制台 与 /console（手机 3092 与穿透已下线） ----------
    async def _run_console_command(self, event: AstrMessageEvent) -> str:
        return (
            "手机控制台（3092）与 Cloudflare 公网穿透已按主人决定下线，全功能已整合至本机桌面指挥中心：\n"
            "http://127.0.0.1:3091/standalone-ai/control/\n"
            "（不再自动拉起 3092 或推送公网临时地址）"
        )

    @filter.command("console")
    async def cmd_console(self, event: AstrMessageEvent):
        """查看当前桌面指挥中心地址（手机 3092 已下线）"""
        if not self._is_allowed(event):
            yield event.plain_result("这个功能只对主人的私聊和桌宠开放。")
            return
        yield event.plain_result(await self._run_console_command(event))

    @filter.command("控制台")
    async def cmd_console_cn(self, event: AstrMessageEvent):
        """查看当前桌面指挥中心地址（手机 3092 已下线）"""
        if not self._is_allowed(event):
            yield event.plain_result("这个功能只对主人的私聊和桌宠开放。")
            return
        yield event.plain_result(await self._run_console_command(event))
