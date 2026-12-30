"""主动消息真实素材源（第三件事原则：B 站真看视频 / 小黑盒热帖自刷 / 桌面实景旁观 / 跨天记忆回调）。

设计原则：
1. B 站自刷真看：从公开热门与兴趣分区挑 25s–300s 的轻巧视频，直接调用运行中的
   `astrbot_plugin_dafeiyu_bili.watch_self_browse()` 走完整看视频管线（转写 + 宫格 + Vision），
   自动落库同步至 3091 控制台「给她看过的视频」，并记入 `dafeiyu_browse/state.json` 去重。
2. 小黑盒热帖自刷：通过本机 headless Edge 抓公开社区热榜卡片（标题 + 正文摘要 + 帖子链接），
   过滤纯图/抽奖广告并记入 `dafeiyu_browse/state.json` 的 `heybox_last` 去重。
3. 桌面实景旁观：0.1s 只读前台窗口与活跃应用 + 3091 连续工作时长，严格屏蔽隐私窗口。
4. 跨天记忆轻回调：只读 `livingmemory.db` 捞取 2–14 天前的真实日常记忆，避开刚聊完的近况。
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
import contextlib
import ctypes
import html as _html
import http.client
import json
import logging
import os
import random
import re
import shutil
import sqlite3
import subprocess
import tempfile
import time
import urllib.parse
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

if os.name == "nt":
    import msvcrt
else:
    msvcrt = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

BROWSE_STATE_PATH = _dfy_box_runtime().plugin_data_dir() / "dafeiyu_browse/state.json"
LIVING_MEMORY_DB = _dfy_box_runtime().plugin_data_dir() / "astrbot_plugin_livingmemory/livingmemory.db"
USAGE_LOG_PATH = _dfy_box_runtime().logs_dir() / "model-usage.jsonl"
PET_STATE_URL = "http://127.0.0.1:3091/dsh-pet-7340/state"
_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

BILI_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
BILI_HEADERS = {
    "User-Agent": BILI_UA,
    "Referer": "https://www.bilibili.com/",
    "Accept": "application/json, text/plain, */*",
}

# 精选免风控公开榜单（偏向搞笑、AI 科技、情感心理与日常热门）
BILI_FEEDS: tuple[tuple[str, str], ...] = (
    ("生活", "https://api.bilibili.com/x/web-interface/ranking/v2?rid=160&type=all"),
    ("科技", "https://api.bilibili.com/x/web-interface/ranking/v2?rid=188&type=all"),
    ("知识", "https://api.bilibili.com/x/web-interface/ranking/v2?rid=36&type=all"),
    ("鬼畜", "https://api.bilibili.com/x/web-interface/ranking/v2?rid=119&type=all"),
    ("热门", "https://api.bilibili.com/x/web-interface/popular?ps=40&pn=1"),
    ("热门二页", "https://api.bilibili.com/x/web-interface/popular?ps=40&pn=2"),
)

# 主题偏好加权：优先挑搞笑、AI 与情感/心理类内容（命中进入 85% 优先池）
PREF_TOPIC_RE = re.compile(
    r"(?i)("
    r"搞笑|鬼畜|沙雕|整活|抽象|笑死|离谱|社死|反转|小剧场|段子|吐槽|恶搞|喜剧|幽默|翻车|乐子|爆笑|逆天|脱口秀|"
    r"(?<![a-z])ai(?![a-z])|大模型|llm|gpt|claude|deepseek|gemini|qwen|agent|智能体|人工智能|算力|提示词|prompt|生图|生视频|机器人|具身智能|算法|开源模型|aigc|cursor|"
    r"情感|恋爱|分手|暧昧|婚姻|亲密关系|情侣|心理学|心理|抑郁|焦虑|孤独|治愈|心动|喜欢一个人|原生家庭|安全感|内耗|双向奔赴|暗恋|友情|社恐|情绪价值|人间清醒|相亲|前任|告白|表白|恋爱脑|真心"
    r")"
)
BILI_PREF_TNAMES = frozenset({
    "搞笑", "鬼畜剧场", "鬼畜调教", "人力VOCALOID", "音MAD",
    "小剧场", "计算机技术", "软件应用", "情感",
})
HEYBOX_PREF_RE = re.compile(
    r"(?i)(盒友杂谈|树洞|摸鱼|老板|打工|职场|室友|对象|女友|男友|媳妇|老公|老婆|结婚|脱单|emo|破防|绷不住|哈哈|好笑)"
)

BILI_SKIP_TITLE_RE = re.compile(
    r"(?i)(直播回放|录播|完整版全程|带货|拼多多|抽奖|广告|开箱测评赞助|合集\s*\d+小时|助眠白噪音|纯音乐\d+小时|永久免费|公益服|私服|代练|加速器|外挂|声明|公告|解放军|外交部|国务卿|关税战|台海|总统大选|选举)"
)

HEYBOX_HOME_URL = "https://www.xiaoheihe.cn/app/bbs/home"
HEYBOX_SKIP_RE = re.compile(
    r"(?i)(抽奖|roll房|代练|租号|陪玩|加速器|外挂|脚本|私服|公益服|加群|vx|威信|商务合作|广告|推广|福利兑换码|中奖名单)"
)

PRIVACY_WINDOW_RE = re.compile(
    r"(?i)(密码|password|keepass|1password|bitwarden|无痕|inprivate|incognito|隐私|"
    r"支付宝|微信支付|网银|银行|private|\.credentials|cmd_config|token|api.?key|qq|wechat|微信)"
)

APP_SCENE_RULES: tuple[tuple[re.Pattern, str], ...] = (
    (re.compile(r"(?i)(steam|epicgames|genshin|starrail|valorant|league|dota|cs2|cyberpunk|elden|wuthering|honkai|minecraft)"), "电脑上好像开着游戏"),
    (re.compile(r"(?i)(bilibili|哔哩哔哩|youtube|抖音|douyin)"), "浏览器里好像在刷视频"),
    (re.compile(r"(?i)(code\.exe|visual studio|pycharm|idea|antigravity|cursor|windsurf|powershell|windowsterminal)"), "屏幕前好像在写代码或折腾电脑"),
    (re.compile(r"(?i)(\.pdf|wps|word|onenote|obsidian|notion|课件|教材|模电|高数)"), "屏幕前好像在看资料或文档"),
    (re.compile(r"(?i)(cloudmusic|qqmusic|spotify|foobar|网易云|音乐)"), "电脑上开着音乐"),
)


def _load_browse_state() -> dict:
    try:
        raw = json.loads(BROWSE_STATE_PATH.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            raw.setdefault("last", [])
            raw.setdefault("heybox_last", [])
            return raw
    except Exception:
        pass
    return {"last": [], "heybox_last": []}


def _save_browse_state(st: dict) -> None:
    try:
        BROWSE_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = BROWSE_STATE_PATH.with_name(
            f"{BROWSE_STATE_PATH.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
        )
        tmp.write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(BROWSE_STATE_PATH)
    except Exception as exc:
        logger.debug("[鱼的心] 写入 browse state 失败：%r", exc)


def _record_browse_item(bvid: str, title: str, owner: str, url: str, feed: str, brief: str = "") -> None:
    st = _load_browse_state()
    last = [x for x in (st.get("last") or []) if isinstance(x, dict) and x.get("bvid") != bvid]
    last.append({
        "bvid": bvid,
        "title": title[:80],
        "owner": owner[:40],
        "url": url,
        "feed": feed,
        "brief": " ".join((brief or "").split())[:320],
        "t": time.time(),
        "day": datetime.now().strftime("%Y-%m-%d"),
    })
    st["last"] = last[-60:]
    _save_browse_state(st)


def _record_heybox_item(post_id: str, title: str, author: str, url: str, brief: str = "") -> None:
    st = _load_browse_state()
    last = [x for x in (st.get("heybox_last") or []) if isinstance(x, dict) and x.get("post_id") != post_id]
    last.append({
        "post_id": post_id,
        "title": title[:80],
        "author": author[:40],
        "url": url,
        "brief": " ".join((brief or "").split())[:320],
        "t": time.time(),
        "day": datetime.now().strftime("%Y-%m-%d"),
    })
    st["heybox_last"] = last[-60:]
    _save_browse_state(st)


def pick_bili_candidate(seen_bvids: set[str] | None = None, min_dur: int = 25, max_dur: int = 300) -> dict | None:
    """从 B 站公开榜单挑 1 条 25s–5min 的未看轻巧视频，85% 优先偏向搞笑 / AI / 情感。"""
    seen = set(seen_bvids or set())
    feeds = list(BILI_FEEDS)
    random.shuffle(feeds)
    preferred: list[dict] = []
    fallback: list[dict] = []

    for feed_name, url in feeds[:4]:
        try:
            req = urllib.request.Request(url, headers=BILI_HEADERS)
            with urllib.request.urlopen(req, timeout=10) as r:
                obj = json.loads(r.read().decode("utf-8", "replace"))
            if obj.get("code") != 0:
                continue
            for item in (obj.get("data") or {}).get("list") or []:
                if not isinstance(item, dict):
                    continue
                bvid = str(item.get("bvid") or "").strip()
                title = str(item.get("title") or "").strip()
                dur = int(item.get("duration") or 0)
                if not bvid or bvid in seen or not title:
                    continue
                if not (min_dur <= dur <= max_dur):
                    continue
                if BILI_SKIP_TITLE_RE.search(title):
                    continue
                stat = item.get("stat") or {}
                views = int(stat.get("view") or 0)
                likes = int(stat.get("like") or 0)
                if views < 80000 and likes < 4000:
                    continue
                owner = str((item.get("owner") or {}).get("name") or "").strip()
                tname = str(item.get("tname") or "").strip()
                desc = str(item.get("desc") or "").strip()[:160]
                rec = {
                    "bvid": bvid,
                    "url": f"https://www.bilibili.com/video/{bvid}",
                    "title": title,
                    "owner": owner,
                    "duration": dur,
                    "feed": feed_name,
                    "tname": tname,
                }
                if tname in BILI_PREF_TNAMES or PREF_TOPIC_RE.search(f"{title} {desc} {tname}"):
                    preferred.append(rec)
                else:
                    fallback.append(rec)
        except Exception as exc:
            logger.debug("[鱼的心] 拉取 B 站 %s 榜单失败：%r", feed_name, exc)
        if len(preferred) >= 16:
            break

    if preferred and (not fallback or random.random() < 0.85):
        return random.choice(preferred[:20])
    if fallback:
        return random.choice(fallback[:15])
    return None


def _find_bili_plugin(context: Any) -> Any:
    """从 AstrBot context 中定位已加载的 astrbot_plugin_dafeiyu_bili 实例。"""
    if context is None:
        return None
    try:
        stars = context.get_all_stars() if hasattr(context, "get_all_stars") else []
        for meta in stars or []:
            name = str(getattr(meta, "name", "") or "")
            inst = getattr(meta, "star_cls", None) or getattr(meta, "instance", None)
            if name == "astrbot_plugin_dafeiyu_bili" and inst is not None and hasattr(inst, "watch_self_browse"):
                return inst
    except Exception as exc:
        logger.debug("[鱼的心] 查找 B 站插件实例失败：%r", exc)
    return None


async def browse_one_bili_video(context: Any, umo: str = "") -> dict | None:
    """逛 B 站挑 1 条短视频，用原有 B 站看视频插件完整看完并同步进 3091 控制台视频库。"""
    bili_plugin = _find_bili_plugin(context)
    if bili_plugin is None:
        return None

    st = _load_browse_state()
    seen = {str(x.get("bvid") or "") for x in (st.get("last") or []) if isinstance(x, dict)}
    cand = await asyncio.to_thread(pick_bili_candidate, seen, 25, 300)
    if not cand:
        return None

    try:
        watched = await asyncio.wait_for(
            bili_plugin.watch_self_browse(cand["url"], umo=umo),
            timeout=90.0,
        )
    except Exception as exc:
        logger.warning("[鱼的心] 主动看 B 站视频 %s 失败：%r", cand["bvid"], exc)
        return None

    annotation = str((watched or {}).get("annotation") or "").strip()
    if not annotation or "认不出是哪个视频" in annotation:
        return None

    _record_browse_item(cand["bvid"], cand["title"], cand["owner"], cand["url"], cand["feed"], brief=annotation[:320])
    logger.info(
        "[鱼的心] 主动逛 B 站看完 %s：《%s》（%ds，已同步控制台视频库）",
        cand["bvid"],
        cand["title"][:24],
        cand["duration"],
    )
    return {
        "bvid": cand["bvid"],
        "url": cand["url"],
        "title": cand["title"],
        "owner": cand["owner"],
        "duration": cand["duration"],
        "feed": cand["feed"],
        "annotation": annotation[:2200],
    }


def _find_edge_exe() -> str:
    for p in (
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    ):
        if Path(p).is_file():
            return p
    return shutil.which("msedge") or shutil.which("msedge.exe") or ""


def _strip_html(raw: str) -> str:
    txt = re.sub(r"<[^>]+>", " ", raw or "")
    txt = _html.unescape(txt)
    return re.sub(r"\s+", " ", txt).strip()


def _kill_proc_tree(pid: int, proc: subprocess.Popen[Any] | None = None) -> None:
    """超时或异常时彻底清理无头浏览器子进程树，防止残留孤儿 Edge 占内存。"""
    try:
        import psutil

        parent = psutil.Process(pid)
        targets = parent.children(recursive=True) + [parent]
        for p in targets:
            try:
                p.kill()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
        psutil.wait_procs(targets, timeout=3)
        return
    except Exception:
        pass
    if proc is not None:
        try:
            proc.kill()
            proc.wait(timeout=3)
        except Exception:
            pass


def pick_heybox_post(seen_ids: set[str] | None = None) -> dict | None:
    """抓取小黑盒公开社区首页热帖卡片（优先 curl_cffi 轻抓 -> Playwright msedge -> 旧无头 Edge 兜底），挑 1 条未看热帖。"""
    seen = set(seen_ids or set())
    html_doc = ""
    # 1. 轻快路径：curl_cffi 真实浏览器 TLS 指纹直抓
    try:
        from curl_cffi import requests as cffi_req  # type: ignore

        r = cffi_req.get(HEYBOX_HOME_URL, impersonate="chrome", timeout=12)
        if r.status_code == 200 and 'href="/app/bbs/link/' in (r.text or ""):
            html_doc = r.text
    except Exception:
        pass

    # 2. SPA 动态渲染路径：Playwright 直连本机 msedge（无需建删临时 profile 目录或强杀进程树）
    if not html_doc:
        try:
            from playwright.sync_api import sync_playwright  # type: ignore

            with sync_playwright() as p:
                br = p.chromium.launch(
                    channel="msedge",
                    headless=True,
                    args=["--disable-gpu", "--no-first-run", "--mute-audio"],
                )
                try:
                    ctx = br.new_context(viewport={"width": 1280, "height": 900}, locale="zh-CN")
                    page = ctx.new_page()
                    page.goto(HEYBOX_HOME_URL, wait_until="domcontentloaded", timeout=18000)
                    try:
                        page.wait_for_selector('a[href*="/app/bbs/link/"]', timeout=6000)
                    except Exception:
                        pass
                    html_doc = page.content() or ""
                    ctx.close()
                finally:
                    br.close()
        except Exception as exc:  # noqa: BLE001
            logger.debug("[鱼的心] Playwright 抓取小黑盒失败，回退 Edge CLI：%r", exc)

    # 3. 终极兜底：旧 headless Edge CLI
    if not html_doc:
        exe = _find_edge_exe()
        if not exe:
            logger.debug("[鱼的心] 未找到 msedge.exe，跳过小黑盒自刷")
            return None
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        try:
            with tempfile.TemporaryDirectory(prefix="heybox-edge-", ignore_cleanup_errors=True) as profile_dir:
                proc = subprocess.Popen(
                    [
                        exe,
                        "--headless=new",
                        "--disable-gpu",
                        "--no-sandbox",
                        f"--user-data-dir={profile_dir}",
                        "--virtual-time-budget=7000",
                        "--dump-dom",
                        HEYBOX_HOME_URL,
                    ],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    creationflags=creationflags,
                )
                try:
                    stdout_data, _ = proc.communicate(timeout=25)
                    html_doc = stdout_data or ""
                except subprocess.TimeoutExpired:
                    logger.debug("[鱼的心] headless Edge 抓取小黑盒超时，清理进程树 pid=%s", proc.pid)
                    _kill_proc_tree(proc.pid, proc)
                    return None
                except Exception:
                    if proc.poll() is None:
                        _kill_proc_tree(proc.pid, proc)
                    raise
        except Exception as exc:
            logger.debug("[鱼的心] headless Edge 抓取小黑盒失败：%r", exc)
            return None

    matches = list(re.finditer(r'href="/app/bbs/link/(\d+)"', html_doc))
    if not matches:
        return None

    preferred: list[dict] = []
    fallback: list[dict] = []
    for i, m in enumerate(matches):
        post_id = m.group(1)
        if post_id in seen:
            continue
        start = m.start()
        end = matches[i + 1].start() if i + 1 < len(matches) else start + 6000
        seg = html_doc[start : min(end, start + 6000)]

        m_title = re.search(r'class="bbs-content__title"[^>]*>([\s\S]*?)</div>', seg)
        m_body = re.search(r'class="bbs-content__content"[^>]*>([\s\S]*?)</div>', seg)
        m_author = re.search(r'class="list-content__username"[^>]*>([\s\S]*?)</p>', seg)

        title = _strip_html(m_title.group(1)) if m_title else ""
        excerpt = _strip_html(m_body.group(1)) if m_body else ""
        author = _strip_html(m_author.group(1)) if m_author else ""
        if not title:
            continue
        if len(title) + len(excerpt) < 14:
            continue
        if HEYBOX_SKIP_RE.search(f"{title} {excerpt}"):
            continue

        rec = {
            "post_id": post_id,
            "url": f"https://www.xiaoheihe.cn/app/bbs/link/{post_id}",
            "author": author,
            "title": title[:100],
            "excerpt": excerpt[:400],
        }
        # 优先偏向搞笑 / AI / 情感 / 盒友杂谈类帖子（85% 优先池）
        probe = f"{title} {excerpt} {_strip_html(seg[-400:])}"
        if PREF_TOPIC_RE.search(probe) or HEYBOX_PREF_RE.search(probe):
            preferred.append(rec)
        else:
            fallback.append(rec)

    if preferred and (not fallback or random.random() < 0.85):
        return random.choice(preferred[:10])
    if fallback:
        return random.choice(fallback[:10])
    return None


async def browse_one_heybox_post() -> dict | None:
    """异步逛小黑盒挑 1 条未看热帖，并写入 state.json 去重。"""
    st = _load_browse_state()
    seen = {str(x.get("post_id") or "") for x in (st.get("heybox_last") or []) if isinstance(x, dict)}
    cand = await asyncio.to_thread(pick_heybox_post, seen)
    if not cand:
        return None
    _record_heybox_item(cand["post_id"], cand["title"], cand["author"], cand["url"], brief=cand.get("excerpt") or "")
    logger.info(
        "[鱼的心] 主动逛小黑盒看到 %s：《%s》（作者：%s）",
        cand["post_id"],
        cand["title"][:26],
        cand["author"] or "-",
    )
    return cand


def _foreground_title() -> str:
    if os.name != "nt":
        return ""
    try:
        user32 = ctypes.windll.user32
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return ""
        n = user32.GetWindowTextLengthW(hwnd)
        if n <= 0:
            return ""
        buf = ctypes.create_unicode_buffer(n + 1)
        user32.GetWindowTextW(hwnd, buf, n + 1)
        return buf.value.strip()
    except Exception:
        return ""


DESKTOP_CONTEXT_PATH = _dfy_box_runtime().logs_dir() / "desktop-context.json"
INPUT_IDLE_THRESHOLD_SEC = 180.0  # 超过 3 分钟无真实键鼠操作视为不在电脑前


class _LASTINPUTINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_uint),
        ("dwTime", ctypes.c_uint32),
    ]


def get_input_idle_seconds() -> float:
    """Win32 GetLastInputInfo 零子进程读取键鼠空闲秒数；非 Windows 返回 0.0。"""
    if os.name != "nt":
        return 0.0
    try:
        u32 = ctypes.WinDLL("user32", use_last_error=True)
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        u32.GetLastInputInfo.argtypes = [ctypes.POINTER(_LASTINPUTINFO)]
        u32.GetLastInputInfo.restype = ctypes.c_bool
        k32.GetTickCount.argtypes = []
        k32.GetTickCount.restype = ctypes.c_uint32
        lii = _LASTINPUTINFO()
        lii.cbSize = ctypes.sizeof(_LASTINPUTINFO)
        if not u32.GetLastInputInfo(ctypes.byref(lii)):
            return 0.0
        elapsed_ms = (int(k32.GetTickCount()) - int(lii.dwTime)) & 0xFFFFFFFF
        return round(elapsed_ms / 1000.0, 1)
    except Exception:
        return 0.0


def _read_fresh_desktop_context(max_age_sec: float = 90.0) -> dict | None:
    """零子进程读取常驻守护进程写入的 WinRT SMTC + 前台窗口上下文快照。"""
    try:
        if not DESKTOP_CONTEXT_PATH.is_file():
            return None
        obj = json.loads(DESKTOP_CONTEXT_PATH.read_text(encoding="utf-8"))
        if not isinstance(obj, dict):
            return None
        ts = float(obj.get("ts") or 0.0)
        age = time.time() - ts
        if ts <= 0 or age < -10.0 or age > max_age_sec:
            return None
        return obj
    except Exception:
        return None


def get_desktop_peek_hint() -> str:
    """0.1s 只读常驻桌面上下文（含键鼠活跃检测、WinRT SMTC）与桌宠工作时长（严格过滤隐私窗口）。"""
    ctx = _read_fresh_desktop_context(90.0)
    if ctx is not None:
        if ctx.get("privacy_redacted"):
            return ""
        fg = str(ctx.get("title") or "").strip()
        if "user_active" in ctx:
            user_active = bool(ctx.get("user_active")) and float(ctx.get("input_idle_sec") or 0.0) < INPUT_IDLE_THRESHOLD_SEC
        else:
            user_active = get_input_idle_seconds() < INPUT_IDLE_THRESHOLD_SEC
    else:
        fg = _foreground_title()
        user_active = get_input_idle_seconds() < INPUT_IDLE_THRESHOLD_SEC
    if fg and PRIVACY_WINDOW_RE.search(fg):
        return ""

    # 超过 3 分钟无真实键鼠操作：绝不按前台挂着的窗口误判「正在写代码/打游戏/看视频」
    scene = ""
    if user_active and fg:
        for pat, desc in APP_SCENE_RULES:
            if pat.search(fg):
                scene = desc
                break

    # 读取 WinRT SMTC 当前正在播放的歌/视频（由常驻守护进程提供，零开销）
    media_part = ""
    media = (ctx or {}).get("media") if isinstance(ctx, dict) else None
    if isinstance(media, dict) and media.get("playing"):
        m_title = str(media.get("title") or "").strip()[:48]
        m_artist = str(media.get("artist") or "").strip()[:32]
        if m_title and not PRIVACY_WINDOW_RE.search(f"{m_title} {m_artist}"):
            if m_artist:
                media_part = f"电脑/耳机里这会儿正放着《{m_title}》（{m_artist}）"
            else:
                media_part = f"电脑/耳机里这会儿正放着《{m_title}》"

    # 若前台标题没匹配常见规则且人确实在键鼠前活跃，再参考 3091 桌宠连续工作时长
    work_mins = 0
    if user_active:
        try:
            with _NO_PROXY_OPENER.open(PET_STATE_URL, timeout=1.5) as r:
                obj = json.loads(r.read().decode("utf-8", "replace"))
            secs = int(((obj.get("sections") or {}).get("workSession") or {}).get("activeSeconds") or 0)
            work_mins = secs // 60
        except Exception:
            pass

    if not scene and not media_part and work_mins < 40:
        return ""

    parts: list[str] = []
    if scene:
        parts.append(f"你蹲在他电脑桌面上，看到他这会儿{scene}")
    if media_part:
        parts.append(media_part)
    if work_mins >= 50:
        parts.append(f"他已经连续在电脑前坐了差不多 {work_mins} 分钟")
    if not parts:
        return ""
    return (
        "【桌面实景旁观】" + "；".join(parts) + "。"
        "你只是住在他桌面角落顺眼瞥见，随口发一句极轻的旁观嘀咕就行（不带问号、不盘问、不提具体窗口名或监控）。\n"
    )


def get_cross_day_memory_hint() -> str:
    """只读 livingmemory.db，随机捞 1 条 2–14 天前的真实共同记忆摘要（避开今天刚聊的近况）。"""
    if not LIVING_MEMORY_DB.is_file():
        return ""
    try:
        con = sqlite3.connect(f"file:{LIVING_MEMORY_DB}?mode=ro", uri=True, timeout=3.0)
        rows = con.execute(
            "SELECT text, metadata, created_at FROM documents "
            "WHERE COALESCE(json_extract(metadata, '$.status'), 'active') = 'active' "
            "AND COALESCE(json_extract(metadata, '$.session_id'), '') NOT LIKE '%:GroupMessage:%' "
            "ORDER BY id DESC LIMIT 60"
        ).fetchall()
        con.close()
    except Exception as exc:
        logger.debug("[鱼的心] 读取跨天记忆失败：%r", exc)
        return ""

    now = time.time()
    cands: list[str] = []
    for text, meta_raw, created_raw in rows:
        try:
            _md = json.loads(meta_raw) if meta_raw else {}
        except Exception:
            _md = {}
        if isinstance(_md, dict) and (
            _md.get("status") == "archived"
            or ":GroupMessage:" in str(_md.get("session_id") or "")
        ):
            continue
        txt = str(text or "").strip()
        if len(txt) < 16:
            continue
        # 跳过技术调试、报错、配置类记忆
        if re.search(r"(?i)(astrbot|python|sqlite|plugin|端口|日志|报错|代码修复|token)", txt):
            continue
        ts = 0.0
        try:
            s = str(created_raw or "").strip()
            if s.replace(".", "", 1).isdigit():
                ts = float(s)
            elif s:
                ts = datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
        except Exception:
            ts = 0.0
        if ts <= 0:
            continue
        age_days = (now - ts) / 86400.0
        if 1.5 <= age_days <= 14.0:
            # 抽第一句核心摘要
            clean = re.sub(r"\s+", " ", txt)[:140]
            cands.append(f"（约 {int(round(age_days))} 天前的真实回忆）{clean}")

    if not cands:
        return ""
    picked = random.choice(cands[:12])
    return (
        "【突然想起的一件旧小事】" + picked + "\n"
        "这是前几天真实发生过的事，如果此刻正好有感触就顺口轻提一句（别像背简历，也别逼他回答）；"
        "如果觉得现在提太突兀，可以不提。\n"
    )


TOY_STATE_PATH = (
    _dfy_box_runtime().astrbot_data_dir() / "plugin_data"
    / "astrbot_plugin_dafeiyu_toy"
    / "toy_state.json"
)
LOCAL_TOY_OLLAMA_URL = os.environ.get("DAFEIYU_OLLAMA_BASE_URL", "http://127.0.0.1:11434").strip().rstrip("/")
LOCAL_TOY_MODEL = "qwen3.5:9b"
LOCAL_TOY_KEEP_ALIVE = "20s"
VOICE_PROXY_URL = os.environ.get("DAFEIYU_VOICE_PROXY_URL", "http://127.0.0.1:8137").strip().rstrip("/")
BREEZE_YIELD_TIMEOUT = 3.5
_TOY_DEFAULT_NAME = "小九"
_TOY_DEFAULT_PERSONA = (
    "你叫「小九」，是跑在主人电脑 RTX 4060 显卡里的本地 9B 小模型，平时归角色管着玩。"
    "你性格活泛、有点欠儿又容易心虚嘴硬，被戳中痛脚就急眼找借口，绝不说“大老板/本九/全宇宙/硅片”这类尬戏台词。"
    "像真人在 QQ 上单手打字那样回：口语短句、10–35 字说完、自然好笑、绝不加括号动作、绝不写长文。"
)
_HUISHENG_TOY_SYSTEM = (
    "你是「角色」（蓝色大肥鱼），现在闲着没事，正在私下跟住在主人 4060 显卡里的本地 9B 小模型「{name}」随口斗嘴玩。"
    "你松弛、有点犯懒、嘴硬又带冷幽默，跟它聊就像逗一只嘴欠的电子小弟：每句 6–25 字自然口语，"
    "绝不写括号动作、绝不端着、不客套，顺着它刚说的话拆台、追问或随口接梗。"
)
_TOY_SEED_TOPICS = [
    "嫌它在 4060 显卡里白蹭电费摸鱼",
    "随口考它一个怪问题或脑筋急转弯",
    "拿要换别的本地小模型吓唬它",
    "聊今晚吃啥让它出个不靠谱的主意",
    "问它是不是又在后台偷看主人打游戏/写代码",
    "随口拉它玩接龙、胡编顺口溜或起外号",
    "吐槽它 9B 脑容量小、记性差，看它怎么嘴硬",
    "让它假装算命或者胡说八道一本正经地瞎扯",
]


def _load_dashscope_cred() -> tuple[str, str]:
    """从 cmd_config.json 读取百炼接口地址与 Key，仅用于后台几轮极短小对话。"""
    cfg_path = _dfy_box_runtime().astrbot_data_dir() / "cmd_config.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
    ds_src = next(s for s in cfg.get("provider_sources") or [] if s.get("id") == "dashscope")
    key = ds_src["key"][0] if isinstance(ds_src["key"], list) else ds_src["key"]
    base = str(ds_src["api_base"]).rstrip("/")
    return base, str(key)


def _record_toy_turn_usage(usage: dict[str, Any], model: str = "deepseek-v4.1-flash-1214") -> None:
    try:
        prompt_tok = int((usage or {}).get("prompt_tokens") or 0)
        comp_tok = int((usage or {}).get("completion_tokens") or 0)
        if prompt_tok + comp_tok <= 0:
            return
        cached = int((((usage or {}).get("prompt_tokens_details") or {}).get("cached_tokens")) or 0)
        row = {
            "ts": time.time(),
            "provider": f"dashscope/{model}",
            "model": "toy_banter",
            "input_other": max(0, prompt_tok - cached),
            "input_cached": cached,
            "output": comp_tok,
            "role": "proactive_toy",
        }
        USAGE_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with USAGE_LOG_PATH.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception:
        pass


@contextlib.contextmanager
def _toy_state_file_lock(timeout: float = 5.0):
    """与 dafeiyu_toy 共用 toy_state.lock 跨进程串行读写，防止多轮玩耍与改名互相覆盖。"""
    lock_path = TOY_STATE_PATH.with_suffix(".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(lock_path, "a+b")
    locked = False
    deadline = time.monotonic() + max(0.5, timeout)
    try:
        if msvcrt is not None:
            while True:
                try:
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    locked = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        break
                    time.sleep(0.05)
            if not locked:
                raise TimeoutError(f"toy_state file lock timeout after {timeout}s")
        yield
    finally:
        if locked and msvcrt is not None:
            try:
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
        try:
            fh.close()
        except OSError:
            pass


def _call_huisheng_toy_turn(base: str, api_key: str, sys_p: str, msgs: list[dict[str, str]]) -> str:
    body = json.dumps(
        {
            "model": "deepseek-v4.1-flash-1214",
            "messages": [{"role": "system", "content": sys_p}] + msgs,
            "enable_thinking": False,
            "temperature": 0.95,
            "max_tokens": 90,
        },
        ensure_ascii=False,
    ).encode("utf-8")
    req = urllib.request.Request(
        f"{base}/chat/completions",
        data=body,
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=15) as r:
        data = json.loads(r.read().decode("utf-8", "replace"))
    if isinstance(data.get("usage"), dict):
        _record_toy_turn_usage(data["usage"], "deepseek-v4.1-flash-1214")
    raw = str((data["choices"][0]["message"].get("content") or "")).strip()
    raw = re.sub(r"^[（(][^）)]{1,18}[）)]\s*", "", raw).strip().strip("\"'“”")
    return raw


def _open_http_conn(base_url: str, timeout: float) -> tuple[http.client.HTTPConnection, str]:
    parsed = urllib.parse.urlparse(str(base_url or "").strip())
    scheme = (parsed.scheme or "http").lower()
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or (443 if scheme == "https" else 80)
    prefix = parsed.path.rstrip("/")
    if scheme == "https":
        return http.client.HTTPSConnection(host, port, timeout=timeout), prefix
    return http.client.HTTPConnection(host, port, timeout=timeout), prefix


def yield_breeze_vram(
    voice_proxy_url: str | None = None,
    *,
    timeout: float | None = None,
) -> dict[str, Any]:
    """调用本机 qwen3.5:9b 前，向 8137 语音代理和平请求释放空闲中的 Breeze 显存（不触碰 8138，busy/离线静默降级）。"""
    base = (VOICE_PROXY_URL if voice_proxy_url is None else str(voice_proxy_url)).strip().rstrip("/")
    if not base:
        return {"ok": True, "skipped": True, "unloaded": False, "busy": False}
    t_out = BREEZE_YIELD_TIMEOUT if timeout is None else float(timeout)
    conn: http.client.HTTPConnection | None = None
    try:
        conn, prefix = _open_http_conn(base, timeout=t_out)
        body = json.dumps({"reason": "ollama_yield_proactive_toy", "fast": True}).encode("utf-8")
        conn.request(
            "POST",
            f"{prefix}/breeze/unload",
            body=body,
            headers={"Content-Type": "application/json"},
        )
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", errors="replace")
        try:
            data = json.loads(raw) if raw.strip() else {}
        except Exception:
            data = {}
        if resp.status == 409 or (isinstance(data, dict) and data.get("busy")):
            reason = (data.get("reason") if isinstance(data, dict) else None) or "busy"
            logger.info("[鱼的心] Breeze 正在合成中(%s)，不打断语音并继续降级调用小九", reason)
            return {
                "ok": False,
                "busy": True,
                "unloaded": False,
                "status_code": resp.status,
                "reason": str(reason),
            }
        if 200 <= resp.status < 300:
            unloaded = bool(isinstance(data, dict) and data.get("unloaded"))
            if unloaded:
                logger.info("[鱼的心] 已通过语音代理和平释放空闲 Breeze 显存")
            return {
                "ok": True,
                "busy": False,
                "unloaded": unloaded,
                "status_code": resp.status,
            }
        logger.debug("[鱼的心] 语音代理释放 Breeze 返回 HTTP %s（静默降级继续）", resp.status)
        return {"ok": False, "busy": False, "unloaded": False, "status_code": resp.status}
    except Exception as exc:
        logger.debug("[鱼的心] 通知语音代理释放 Breeze 显存失败（静默降级继续）: %r", exc)
        return {"ok": False, "busy": False, "unloaded": False, "error": repr(exc)}
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def acquire_vram_lease(
    voice_proxy_url: str | None = None,
    *,
    wait_sec: float = 8.0,
    ttl_sec: float = 45.0,
    holder: str = "proactive_toy",
    lease_id: str = "",
) -> dict[str, Any]:
    """向 8137 申请/续期 4060 显存租约（旧代理 404 时回退 /breeze/unload；离线静默降级）。"""
    base = (VOICE_PROXY_URL if voice_proxy_url is None else str(voice_proxy_url)).strip().rstrip("/")
    if not base:
        return {"ok": True, "skipped": True, "busy": False, "unloaded": False, "lease_id": ""}
    t_out = max(BREEZE_YIELD_TIMEOUT, float(wait_sec) + 3.0)
    conn: http.client.HTTPConnection | None = None
    try:
        conn, prefix = _open_http_conn(base, timeout=t_out)
        body = json.dumps(
            {
                "owner": "ollama",
                "holder": holder,
                "ttl_sec": ttl_sec,
                "wait_sec": wait_sec,
                "lease_id": lease_id,
            }
        ).encode("utf-8")
        conn.request(
            "POST",
            f"{prefix}/vram/acquire",
            body=body,
            headers={"Content-Type": "application/json"},
        )
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", errors="replace")
        if resp.status == 404:
            fb = yield_breeze_vram(voice_proxy_url=base)
            fb.setdefault("lease_id", "")
            return fb
        try:
            data = json.loads(raw) if raw.strip() else {}
        except Exception:
            data = {}
        if resp.status == 409 or (isinstance(data, dict) and data.get("busy")):
            reason = (data.get("reason") if isinstance(data, dict) else None) or "busy"
            logger.info("[鱼的心] 4060 显存被语音占用(%s)，礼让取消本轮小九", reason)
            return {
                "ok": False,
                "busy": True,
                "unloaded": False,
                "lease_id": "",
                "status_code": resp.status,
                "reason": str(reason),
            }
        if 200 <= resp.status < 300 and isinstance(data, dict):
            unloaded = bool(data.get("unloaded"))
            if unloaded:
                logger.info("[鱼的心] 已通过显存租约和平释放空闲 Breeze 显存")
            return {
                "ok": True,
                "busy": False,
                "unloaded": unloaded,
                "lease_id": str(data.get("lease_id") or ""),
                "status_code": resp.status,
            }
        return {"ok": False, "busy": False, "unloaded": False, "lease_id": "", "status_code": resp.status}
    except Exception as exc:
        logger.debug("[鱼的心] 申请显存租约失败（语音代理离线，静默降级）: %r", exc)
        return {"ok": False, "busy": False, "unloaded": False, "lease_id": "", "error": repr(exc)}
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def release_vram_lease(lease_id: str, voice_proxy_url: str | None = None) -> None:
    if not lease_id:
        return
    base = (VOICE_PROXY_URL if voice_proxy_url is None else str(voice_proxy_url)).strip().rstrip("/")
    if not base:
        return
    conn: http.client.HTTPConnection | None = None
    try:
        conn, prefix = _open_http_conn(base, timeout=2.0)
        body = json.dumps({"lease_id": lease_id}).encode("utf-8")
        conn.request("POST", f"{prefix}/vram/release", body=body, headers={"Content-Type": "application/json"})
        resp = conn.getresponse()
        resp.read()
    except Exception:
        pass
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _call_local_toy_turn(
    sys_p: str,
    msgs: list[dict[str, str]],
    *,
    ollama_base_url: str | None = None,
    voice_proxy_url: str | None = None,
    model: str | None = None,
    keep_alive: str | None = None,
    yield_breeze: bool = True,
) -> str:
    lease_id = ""
    if yield_breeze:
        lease = acquire_vram_lease(voice_proxy_url=voice_proxy_url, wait_sec=8.0, ttl_sec=45.0, holder="proactive_toy")
        if lease.get("busy"):
            return ""
        lease_id = str(lease.get("lease_id") or "")

    base = (LOCAL_TOY_OLLAMA_URL if ollama_base_url is None else str(ollama_base_url)).strip().rstrip("/")
    use_model = str(model or LOCAL_TOY_MODEL)
    use_keep_alive = str(keep_alive or LOCAL_TOY_KEEP_ALIVE)
    conn: http.client.HTTPConnection | None = None
    try:
        conn, prefix = _open_http_conn(base, timeout=30)
        body = json.dumps(
            {
                "model": use_model,
                "messages": [{"role": "system", "content": sys_p}] + msgs,
                "stream": False,
                "think": False,
                "keep_alive": use_keep_alive,
                "options": {
                    "num_ctx": 4096,
                    "temperature": 0.9,
                    "num_predict": 120,
                    "repeat_penalty": 1.12,
                },
            },
            ensure_ascii=False,
        ).encode("utf-8")
        conn.request("POST", f"{prefix}/api/chat", body=body, headers={"Content-Type": "application/json"})
        resp = conn.getresponse()
        raw_body = resp.read().decode("utf-8", errors="replace")
        if resp.status != 200:
            return ""
        data = json.loads(raw_body)
        reply = str((data.get("message") or {}).get("content") or "").strip()
        reply = re.sub(r"<think>.*?</think>", "", reply, flags=re.DOTALL | re.I).strip()
        reply = re.sub(r"^[（(][^）)]{1,18}[）)]\s*", "", reply).strip().strip("\"'“”")
        return reply
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        if lease_id:
            release_vram_lease(lease_id, voice_proxy_url=voice_proxy_url)


def play_with_local_toy(
    rounds: int = 0,
    opening_hint: str = "",
    *,
    ollama_base_url: str | None = None,
    voice_proxy_url: str | None = None,
    model: str | None = None,
    keep_alive: str | None = None,
) -> dict[str, Any] | None:
    """角色（ds1214）与本机 4060 上的 qwen3.5:9b「小九」真实自然来回拌嘴 3–4 轮，并落盘到 toy_state.json。"""
    st: dict[str, Any] = {
        "name": _TOY_DEFAULT_NAME,
        "persona": _TOY_DEFAULT_PERSONA,
        "play_count": 0,
        "updated_at": 0.0,
        "history": [],
    }
    if TOY_STATE_PATH.is_file():
        try:
            loaded = json.loads(TOY_STATE_PATH.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                st.update(loaded)
                if not isinstance(st.get("history"), list):
                    st["history"] = []
        except Exception:
            pass

    name = str(st.get("name") or _TOY_DEFAULT_NAME)
    persona = str(st.get("persona") or _TOY_DEFAULT_PERSONA)
    hist = list(st.get("history") or [])
    n_rounds = max(2, min(4, int(rounds))) if rounds else random.choice([3, 4])

    try:
        api_base, api_key = _load_dashscope_cred()
    except Exception as exc:
        logger.debug("[鱼的心] 读取百炼配置失败：%r", exc)
        return None

    hs_sys = _HUISHENG_TOY_SYSTEM.format(name=name)
    toy_sys = (
        f"{persona}\n"
        f"你的名字叫「{name}」，正在跟角色随便聊天斗嘴。直接口语短句回她（10–35字），不加动作括号，不尬吹、不端着。"
    )

    # 各自维护视角：对角色来说 assistant=角色、user=小九；对小九来说 user=角色、assistant=小九
    hs_msgs: list[dict[str, str]] = []
    toy_msgs: list[dict[str, str]] = []
    for h in hist[-6:]:
        if isinstance(h, dict) and h.get("role") in {"user", "assistant"}:
            c = str(h.get("content") or "").strip()
            if not c:
                continue
            toy_msgs.append({"role": h["role"], "content": c})
            hs_msgs.append({"role": "assistant" if h["role"] == "user" else "user", "content": c})

    seed = opening_hint.strip() or random.choice(_TOY_SEED_TOPICS)
    dialogue: list[tuple[str, str]] = []
    lease_id = ""

    try:
        for turn_idx in range(n_rounds):
            if turn_idx == 0:
                if opening_hint.strip():
                    hs_say = opening_hint.strip()
                else:
                    hs_say = _call_huisheng_toy_turn(
                        api_base,
                        api_key,
                        hs_sys,
                        hs_msgs + [
                            {
                                "role": "user",
                                "content": f"（随手开个头戳一下「{name}」，灵感方向：{seed}。只说一句 6–22 字自然口语开场，别书面语）",
                            }
                        ],
                    )
            else:
                hs_say = _call_huisheng_toy_turn(api_base, api_key, hs_sys, hs_msgs)

            if not hs_say:
                break

            # 每轮调小九前均申请/续期显存租约；遇持续 busy 立即礼让中断，绝不与语音硬撞 4060
            lease = acquire_vram_lease(
                voice_proxy_url=voice_proxy_url,
                wait_sec=8.0,
                ttl_sec=45.0,
                holder="proactive_toy",
                lease_id=lease_id,
            )
            if lease.get("busy"):
                break
            if lease.get("lease_id"):
                lease_id = str(lease["lease_id"])

            toy_msgs.append({"role": "user", "content": hs_say})
            toy_say = _call_local_toy_turn(
                toy_sys,
                toy_msgs,
                ollama_base_url=ollama_base_url,
                voice_proxy_url=voice_proxy_url,
                model=model,
                keep_alive=keep_alive,
                yield_breeze=False,
            )
            if not toy_say:
                break

            toy_msgs.append({"role": "assistant", "content": toy_say})
            hs_msgs.append({"role": "assistant", "content": hs_say})
            hs_msgs.append({"role": "user", "content": toy_say})
            dialogue.append((hs_say, toy_say))
    except Exception as exc:
        logger.debug("[鱼的心] 多轮玩本地玩具异常：%r", exc)
    finally:
        if lease_id:
            release_vram_lease(lease_id, voice_proxy_url=voice_proxy_url)

    if not dialogue:
        return None

    try:
        TOY_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        with _toy_state_file_lock():
            latest: dict[str, Any] = dict(st)
            if TOY_STATE_PATH.is_file():
                try:
                    reloaded = json.loads(TOY_STATE_PATH.read_text(encoding="utf-8"))
                    if isinstance(reloaded, dict):
                        latest.update(reloaded)
                except Exception:
                    pass
            cur_hist = list(latest.get("history") or [])
            for hs_say, toy_say in dialogue:
                cur_hist.append({"role": "user", "content": hs_say})
                cur_hist.append({"role": "assistant", "content": toy_say})
            latest["play_count"] = int(latest.get("play_count") or 0) + len(dialogue)
            latest["updated_at"] = time.time()
            latest["history"] = cur_hist[-24:]
            tmp = TOY_STATE_PATH.with_name(
                f"{TOY_STATE_PATH.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
            )
            tmp.write_text(json.dumps(latest, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(TOY_STATE_PATH)
    except Exception:
        pass

    transcript = "\n".join(f"我：{hs}\n{name}：{ts}" for hs, ts in dialogue)
    logger.info(
        "[鱼的心] 主动跟本地玩具「%s」聊了 %d 轮，收尾：%s -> %s",
        name,
        len(dialogue),
        dialogue[-1][0][:18],
        dialogue[-1][1][:28],
    )
    return {
        "name": name,
        "rounds": len(dialogue),
        "prompt": dialogue[0][0],
        "reply": dialogue[-1][1],
        "transcript": transcript,
    }
