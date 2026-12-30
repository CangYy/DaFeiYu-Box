"""大肥鱼看网页：你们甩给她一个链接，她真的会把页面打开看一遍。

DeepSeek 只有文字和图片两种输入，AstrBot 收到链接也只当普通文字，她其实什么都没看见。
这里在发给模型之前（on_llm_request）做三件事：
1. 用本机 Edge/Chrome 的无头模式把页面渲染成一张截图（手机上那种竖屏宽度，字看得清）；
2. 抓一份 HTML，去掉脚本样式标签、抽出标题和正文前一段（文字页给模型省钱，也防止图看不清）；
3. 把「截图 + 文字摘录」塞进这一轮请求，让她当自己刚点开看过，用自己的口气接话。

另外注册一个工具 open_link：她想主动点开某个链接（比如聊天记录里的旧链接）时自己调。

- 私聊都看；群里默认要 @ 她或叫醒才看，和看视频一个规矩。
- B 站视频链接交给 bili 插件（它连弹幕、字幕、视频画面都看），这里跳过，免得重复。
- 截图默认只给这一轮用（mark_as_temp），不进聊天记录：省 token，也不会之后每轮重复按图收钱。
- 任何一步失败都只写日志/给一句「打不开」，不影响她正常回话。
"""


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
import atexit
import concurrent.futures
import html as html_lib
import ipaddress
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request
import uuid

_DEFAULT_OWNER_QQS = set(_dfy_box_runtime().owner_qqs())
_MAX_PAGE_CACHE = 64
_MD_IMG_RE = re.compile(r"!\[[^\]]*\]\([^)]+\)")
_KEENABLE_SEARCH_URL = "https://api.keenable.ai/v1/search"
_KEENABLE_SEARCH_PUBLIC_URL = "https://api.keenable.ai/v1/search/public"

from astrbot import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import Plain
from astrbot.api.star import Context, Star, register
from astrbot.core.agent.message import ImageURLPart, TextPart
from astrbot.core.config.astrbot_config import AstrBotConfig
from astrbot.core.utils.astrbot_path import get_astrbot_temp_path

# 链接：到空白、中文标点、尖括号为止；末尾常见的句读再单独剥一层
URL_RE = re.compile(r"https?://[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]+")
TAIL = ".,;:!?)]}>'\"，。；：！？、）】」』…~～"

# 这些域名别的插件已经在看，这里不抢
SKIP_HOSTS = ("b23.tv", "bilibili.com", "bili2233.cn", "xhslink.com")

# 明显不是网页的文件后缀
SKIP_EXTS = (
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico",
    ".mp4", ".mov", ".mkv", ".webm", ".mp3", ".m4a", ".wav", ".flac",
    ".zip", ".rar", ".7z", ".exe", ".apk", ".dmg",
)

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36 Edg/124.0")

BROWSER_CANDIDATES = (
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
)


def find_browser(hint: str = "") -> str:
    hint = (hint or "").strip().strip('"')
    if hint and os.path.exists(hint):
        return hint
    for p in BROWSER_CANDIDATES:
        if os.path.exists(p):
            return p
    for name in ("msedge.exe", "chrome.exe"):
        p = shutil.which(name)
        if p:
            return p
    return ""


def pick_urls(text: str, limit: int = 2) -> list[str]:
    out: list[str] = []
    for m in URL_RE.finditer(text or ""):
        u = m.group(0).rstrip(TAIL)
        if not u:
            continue
        host = (urllib.parse.urlparse(u).hostname or "").lower()
        if any(host == h or host.endswith("." + h) for h in SKIP_HOSTS):
            continue
        if u.lower().split("?")[0].endswith(SKIP_EXTS):
            continue
        if u not in out:
            out.append(u)
        if len(out) >= limit:
            break
    return out


def _charset_of(ctype: str, raw: bytes) -> str:
    m = re.search(r"charset=([\w\-]+)", ctype or "", re.I)
    if m:
        return m.group(1)
    m = re.search(rb"<meta[^>]+charset=[\"']?([\w\-]+)", raw[:4096], re.I)
    if m:
        return m.group(1).decode("ascii", "ignore")
    return "utf-8"


def _ssl_context():
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:  # noqa: BLE001
        return ssl.create_default_context()


_TUN_FAKEIP_NET = ipaddress.ip_network("198.18.0.0/15")


def _is_forbidden_ip(
    ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address,
    *,
    allow_tun_fakeip: bool = False,
) -> bool:
    mapped = getattr(ip_obj, "ipv4_mapped", None)
    target = mapped if mapped is not None else ip_obj
    if allow_tun_fakeip and isinstance(target, ipaddress.IPv4Address) and target in _TUN_FAKEIP_NET:
        return False
    return (not target.is_global) or target.is_multicast


def _validate_public_url(url: str) -> None:
    """SSRF 守卫：禁止访问本机回环、内网、非常规端口、含凭据 URL 及非公网 IP，防止误触 3091/6185/8138/8780。"""
    parsed = urllib.parse.urlparse((url or "").strip())
    if parsed.scheme.lower() not in ("http", "https"):
        raise ValueError("仅允许访问 http/https 链接")
    if parsed.username or parsed.password:
        raise ValueError("禁止访问含凭据的链接")
    if parsed.port not in (None, 80, 443):
        raise ValueError("仅允许访问标准 80/443 端口")
    host = (parsed.hostname or "").strip().lower()
    if not host or host in ("localhost", "127.0.0.1", "::1", "0.0.0.0") or host.endswith((".local", ".internal")):
        raise ValueError("禁止访问本机或内网地址")
    try:
        ip = ipaddress.ip_address(host)
        if _is_forbidden_ip(ip, allow_tun_fakeip=False):
            raise ValueError("禁止访问私网或保留 IP")
        return
    except ValueError as e:
        if "禁止访问" in str(e):
            raise
    if "." not in host:
        raise ValueError("禁止访问单标签内网主机名")
    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme.lower() == "https" else 80), type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError(f"域名解析失败：{exc}") from exc
    if not infos:
        raise ValueError("域名无可用解析结果")
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if _is_forbidden_ip(ip, allow_tun_fakeip=True):
            raise ValueError("目标域名解析到私网或本机地址，已拦截")


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _validate_public_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _run_browser_kill_tree(cmd: list[str], timeout: float) -> bytes:
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        creationflags=creationflags,
    )
    try:
        out, _err = proc.communicate(timeout=timeout)
        return out or b""
    except subprocess.TimeoutExpired:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=creationflags,
                timeout=8,
            )
        else:
            proc.kill()
        try:
            proc.communicate(timeout=3)
        except Exception:  # noqa: BLE001
            pass
        raise


_PW_EXEC = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="dfyweb_pw")
_PW_TIMER_LOCK = threading.Lock()
_PW_STATE: dict[str, Any] = {"pw": None, "browser": None, "last_used": 0.0, "timer": None}
_PW_IDLE_CLOSE_SEC = 90.0
_ROUTE_HOST_CACHE: dict[tuple[str, str, int | None], tuple[float, bool]] = {}
_ROUTE_HOST_CACHE_LOCK = threading.Lock()


def _close_pw_on_worker() -> None:
    """必须在 _PW_EXEC 专属单线程中执行，避免 Playwright sync_api 跨线程 greenlet 报错。"""
    with _PW_TIMER_LOCK:
        tmr = _PW_STATE.get("timer")
        if tmr is not None:
            try:
                tmr.cancel()
            except Exception:
                pass
            _PW_STATE["timer"] = None
    br = _PW_STATE.get("browser")
    pw = _PW_STATE.get("pw")
    _PW_STATE["browser"] = None
    _PW_STATE["pw"] = None
    if br is not None:
        try:
            br.close()
        except Exception:
            pass
    if pw is not None:
        try:
            pw.stop()
        except Exception:
            pass


def _close_pooled_playwright() -> None:
    try:
        fut = _PW_EXEC.submit(_close_pw_on_worker)
        fut.result(timeout=8.0)
    except Exception:
        pass
    try:
        _PW_EXEC.shutdown(wait=False)
    except Exception:
        pass


atexit.register(_close_pooled_playwright)


def _schedule_pw_idle_close() -> None:
    def _on_idle() -> None:
        try:
            _PW_EXEC.submit(_close_pw_on_worker)
        except Exception:
            pass

    with _PW_TIMER_LOCK:
        tmr = _PW_STATE.get("timer")
        if tmr is not None:
            try:
                tmr.cancel()
            except Exception:
                pass
        t = threading.Timer(_PW_IDLE_CLOSE_SEC, _on_idle)
        t.daemon = True
        t.start()
        _PW_STATE["timer"] = t


def _get_pooled_playwright_browser_on_worker():
    """在专属单线程内复用 Playwright msedge 浏览器（闲置 90s 自动关闭，彻底避免跨线程异常与冷启进程树）。"""
    from playwright.sync_api import sync_playwright  # type: ignore

    br = _PW_STATE.get("browser")
    if br is not None:
        try:
            if br.is_connected():
                _PW_STATE["last_used"] = time.time()
                _schedule_pw_idle_close()
                return br
        except Exception:
            pass
        _close_pw_on_worker()

    pw = sync_playwright().start()
    br = pw.chromium.launch(
        channel="msedge",
        headless=True,
        args=[
            "--disable-gpu",
            "--no-first-run",
            "--disable-extensions",
            "--mute-audio",
            "--host-resolver-rules=MAP localhost ~NOTFOUND, MAP *.local ~NOTFOUND, MAP *.internal ~NOTFOUND",
        ],
    )
    _PW_STATE["pw"] = pw
    _PW_STATE["browser"] = br
    _PW_STATE["last_used"] = time.time()
    _schedule_pw_idle_close()
    return br


def _pw_route_guard(route) -> None:
    """P0-2 严格子资源/重定向 SSRF 守卫：复用 _validate_public_url + 30s 主机缓存，彻底封堵变形 IP/非标端口/file://。"""
    req_url = str(route.request.url or "").strip()
    if req_url.startswith(("data:", "blob:", "about:")):
        route.continue_()
        return
    try:
        parsed = urllib.parse.urlparse(req_url)
        key = (parsed.scheme.lower(), (parsed.hostname or "").lower(), parsed.port)
        now = time.time()
        with _ROUTE_HOST_CACHE_LOCK:
            hit = _ROUTE_HOST_CACHE.get(key)
            if hit and now - hit[0] < 30.0:
                if hit[1]:
                    route.continue_()
                else:
                    route.abort()
                return
        _validate_public_url(req_url)
        with _ROUTE_HOST_CACHE_LOCK:
            if len(_ROUTE_HOST_CACHE) > 256:
                _ROUTE_HOST_CACHE.clear()
            _ROUTE_HOST_CACHE[key] = (now, True)
        route.continue_()
    except Exception:
        try:
            parsed = urllib.parse.urlparse(req_url)
            key = (parsed.scheme.lower(), (parsed.hostname or "").lower(), parsed.port)
            with _ROUTE_HOST_CACHE_LOCK:
                _ROUTE_HOST_CACHE[key] = (time.time(), False)
        except Exception:
            pass
        route.abort()


def _extract_with_scrapling(html_text: str) -> tuple[str, str]:
    """使用 Scrapling Selector 干净提取网页标题与主正文（比纯正则抗噪能力更强）。"""
    try:
        from scrapling.parser import Selector  # type: ignore

        sel = Selector(html_text)
        title = " ".join(str(sel.css("title::text").get() or "").split())
        root = sel.css("article") or sel.css("main") or [sel]
        node = root[0] if root else sel
        raw_txt = node.get_all_text(separator="\n", strip=True, ignore_tags=("script", "style", "noscript", "svg", "template", "iframe", "nav", "footer"))
        lines = [ln.strip() for ln in str(raw_txt or "").splitlines() if ln.strip()]
        long_lines = [ln for ln in lines if len(ln) >= 15]
        body = "\n".join(long_lines) if sum(len(ln) for ln in long_lines) > 250 else "\n".join(lines)
        if len(body) >= 120:
            return title, body.strip()
    except Exception:
        pass
    return _parse_html(html_text)


def fetch_page(url: str, timeout: float = 15.0) -> tuple[str, str]:
    """返回 (标题, 正文摘录)。优先 curl_cffi TLS 隐身抓取（逐跳 SSRF 校验）+ Scrapling 正文提取，失败回退 urllib。"""
    _validate_public_url(url)
    try:
        from curl_cffi import requests as cffi_req  # type: ignore

        cur_url = url
        resp = None
        for _hop in range(6):
            _validate_public_url(cur_url)
            resp = cffi_req.get(
                cur_url,
                impersonate="chrome",
                timeout=timeout,
                allow_redirects=False,
                headers={"Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"},
            )
            if resp.status_code in (301, 302, 303, 307, 308):
                loc = str(resp.headers.get("Location") or "").strip()
                if not loc:
                    break
                cur_url = urllib.parse.urljoin(cur_url, loc)
                continue
            break
        if resp is not None:
            _validate_public_url(str(resp.url or cur_url))
            ctype = str(resp.headers.get("Content-Type") or "")
            if any(t in ctype.lower() for t in ("image/", "video/", "audio/", "application/pdf", "application/zip")):
                raise RuntimeError("不是网页（%s）" % ctype.split(";")[0])
            if 200 <= resp.status_code < 400 and resp.content:
                raw = resp.content[:3_000_000]
                text = raw.decode(_charset_of(ctype, raw), "ignore")
                title, body = _extract_with_scrapling(text)
                if len(body) >= 100 or title:
                    return title, body
    except (RuntimeError, ValueError):
        raise
    except Exception as exc:  # noqa: BLE001
        logger.debug("[dafeiyu_web] curl_cffi 轻抓取回退 urllib：%s", repr(exc)[:120])

    req = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    })
    opener = urllib.request.build_opener(
        _SafeRedirectHandler(),
        urllib.request.HTTPSHandler(context=_ssl_context()),
    )
    with opener.open(req, timeout=timeout) as resp:
        _validate_public_url(resp.geturl())
        raw = resp.read(3_000_000)
        ctype = resp.headers.get("Content-Type", "")
    if any(t in ctype.lower() for t in ("image/", "video/", "audio/", "application/pdf", "application/zip")):
        raise RuntimeError("不是网页（%s）" % ctype.split(";")[0])
    text = raw.decode(_charset_of(ctype, raw), "ignore")
    return _extract_with_scrapling(text)


def _parse_html(text: str) -> tuple[str, str]:
    title = ""
    m = re.search(r"<title[^>]*>(.*?)</title>", text, re.S | re.I)
    if m:
        title = " ".join(html_lib.unescape(m.group(1)).split())

    body = text
    # 有 article/main 就先只看那块，论坛/新闻页正文更干净
    for tag in ("article", "main"):
        m = re.search(rf"<{tag}[^>]*>(.*?)</{tag}>", body, re.S | re.I)
        if m and len(m.group(1)) > 500:
            body = m.group(1)
            break
    body = re.sub(r"<!--.*?-->", " ", body, flags=re.S)
    body = re.sub(r"<(script|style|noscript|svg|template|iframe)[^>]*>.*?</\1>", " ", body, flags=re.S | re.I)
    body = re.sub(r"<br\s*/?>|</p>|</div>|</li>|</h[1-6]>", "\n", body, flags=re.I)
    body = re.sub(r"<[^>]+>", " ", body)
    body = html_lib.unescape(body)
    body = re.sub(r"[ \t\u00a0]+", " ", body)
    body = re.sub(r"\n\s*\n+", "\n", body)
    # 导航栏、菜单、按钮都是一小截一小截的短行；只留长行，正文才占大头
    lines = [ln.strip() for ln in body.split("\n") if ln.strip()]
    long_lines = [ln for ln in lines if len(ln) >= 15]
    if sum(len(ln) for ln in long_lines) > 250:
        body = "\n".join(long_lines)
    return title, body.strip()


def render_dom(browser: str, url: str, timeout: float = 60.0, budget_ms: int = 9000) -> tuple[str, str]:
    """优先使用专属单线程常驻 Playwright msedge 池渲染 JS DOM（~1-3s），不可用时回退旧无头 Edge。"""
    _validate_public_url(url)
    try:
        def _job() -> str:
            br = _get_pooled_playwright_browser_on_worker()
            ctx = br.new_context(viewport={"width": 1000, "height": 1400}, locale="zh-CN")
            try:
                ctx.route("**/*", _pw_route_guard)
                page = ctx.new_page()
                page.goto(url, wait_until="domcontentloaded", timeout=min(int(timeout * 1000), 25000))
                try:
                    page.wait_for_load_state("networkidle", timeout=min(int(budget_ms), 6000))
                except Exception:
                    pass
                _validate_public_url(page.url)
                return page.content()
            except ValueError:
                raise
            except Exception:
                _close_pw_on_worker()
                raise
            finally:
                try:
                    ctx.close()
                except Exception:
                    pass
                _schedule_pw_idle_close()

        html_doc = _PW_EXEC.submit(_job).result(timeout=min(timeout, 35.0))
        title, body = _extract_with_scrapling(html_doc)
        if body or title:
            return title, body
    except ValueError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.debug("[dafeiyu_web] Playwright 渲染 DOM 回退 Edge CLI：%s", repr(exc)[:140])

    profile = tempfile.mkdtemp(prefix="dfyweb_")
    cmd = [
        browser, "--headless=new", "--disable-gpu", "--no-first-run",
        "--no-default-browser-check", "--disable-extensions", "--mute-audio",
        "--block-new-web-contents",
        "--host-resolver-rules=MAP localhost ~NOTFOUND, MAP *.local ~NOTFOUND, MAP *.internal ~NOTFOUND",
        f"--user-data-dir={profile}",
        f"--window-size=1000,1400",
        f"--virtual-time-budget={budget_ms}",
        "--dump-dom", url,
    ]
    try:
        out = _run_browser_kill_tree(cmd, timeout=timeout)
    except Exception as e:  # noqa: BLE001
        logger.warning("[dafeiyu_web] 取渲染后 DOM 失败：%s", repr(e)[:150])
        return "", ""
    finally:
        shutil.rmtree(profile, ignore_errors=True)
    return _extract_with_scrapling(out.decode("utf-8", "ignore"))


def render_page(browser: str, url: str, out_png: str, width: int, height: int,
                timeout: float = 60.0, budget_ms: int = 9000) -> bool:
    _validate_public_url(url)
    try:
        def _job() -> None:
            br = _get_pooled_playwright_browser_on_worker()
            ctx = br.new_context(viewport={"width": int(width), "height": int(height)}, locale="zh-CN")
            try:
                ctx.route("**/*", _pw_route_guard)
                page = ctx.new_page()
                page.goto(url, wait_until="domcontentloaded", timeout=min(int(timeout * 1000), 25000))
                try:
                    page.wait_for_load_state("networkidle", timeout=min(int(budget_ms), 6000))
                except Exception:
                    pass
                _validate_public_url(page.url)
                page.screenshot(path=out_png, full_page=False)
            except ValueError:
                raise
            except Exception:
                _close_pw_on_worker()
                raise
            finally:
                try:
                    ctx.close()
                except Exception:
                    pass
                _schedule_pw_idle_close()

        _PW_EXEC.submit(_job).result(timeout=min(timeout, 35.0))
        if os.path.exists(out_png) and os.path.getsize(out_png) > 3000:
            return True
    except ValueError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.debug("[dafeiyu_web] Playwright 截图回退 Edge CLI：%s", repr(exc)[:140])

    profile = tempfile.mkdtemp(prefix="dfyweb_")
    cmd = [
        browser, "--headless=new", "--disable-gpu", "--hide-scrollbars",
        "--no-first-run", "--no-default-browser-check", "--disable-extensions",
        "--disable-background-networking", "--mute-audio",
        "--block-new-web-contents",
        "--host-resolver-rules=MAP localhost ~NOTFOUND, MAP *.local ~NOTFOUND, MAP *.internal ~NOTFOUND",
        "--force-device-scale-factor=1",
        f"--user-data-dir={profile}",
        f"--window-size={width},{height}",
        f"--virtual-time-budget={budget_ms}",
        f"--screenshot={out_png}",
        url,
    ]
    try:
        _run_browser_kill_tree(cmd, timeout=timeout)
    except subprocess.TimeoutExpired:
        logger.warning("[dafeiyu_web] 渲染超时：%s", url[:80])
        return False
    except Exception as e:  # noqa: BLE001
        logger.warning("[dafeiyu_web] 渲染失败：%s", repr(e)[:150])
        return False
    finally:
        shutil.rmtree(profile, ignore_errors=True)
    return os.path.exists(out_png) and os.path.getsize(out_png) > 3000


@register("astrbot_plugin_dafeiyu_web", "dafeiyu", "看网页", "v1.0.0")
class DafeiyuWeb(Star):
    def __init__(self, context: Context, config: AstrBotConfig = None):
        super().__init__(context)
        self.conf = config or {}
        self.root = os.path.join(get_astrbot_temp_path(), "dafeiyu_web")
        self.cache: dict[str, tuple[float, str, str, bool]] = {}  # url -> (时间, 图, 文字, blocked)
        self.search_cache: dict[tuple[str, bool, int], tuple[float, str, str]] = {}  # (q, deep, count) -> (ts, eng, text)

    # ---------- 小工具 ----------
    def _opt(self, key, default):
        try:
            v = self.conf.get(key, default)
        except Exception:  # noqa: BLE001
            return default
        return default if v is None or v == "" else v

    def _allowed(self, event: AstrMessageEvent) -> bool:
        ids = {str(x).strip() for x in (self._opt("allowed_senders", []) or []) if str(x).strip()} or set(_DEFAULT_OWNER_QQS)
        try:
            umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
            if umo.startswith("webchat:FriendMessage:webchat!"):
                return any(umo == f"webchat:FriendMessage:webchat!{oid}!desk-pet" for oid in ids)
            if not bool(event.is_private_chat()):
                return False
            return str(event.get_sender_id() or "").strip() in ids
        except Exception:  # noqa: BLE001
            return False

    def _purge_old(self):
        if not os.path.isdir(self.root):
            return
        for name in os.listdir(self.root):
            d = os.path.join(self.root, name)
            try:
                if os.path.isdir(d) and time.time() - os.path.getmtime(d) > 3600:
                    shutil.rmtree(d, ignore_errors=True)
            except OSError:
                pass

    def _workdir(self) -> str:
        d = os.path.join(self.root, uuid.uuid4().hex[:12])
        os.makedirs(d, exist_ok=True)
        return d

    # ---------- 核心：打开一个网页 ----------
    def _open(self, url: str, *, need_screenshot: bool = False) -> dict:
        """同步打开一个网页，返回 {title, text, png, blocked, cached}。纯文字已抓清时跳过无头截图以提速。"""
        ttl = int(self._opt("cache_seconds", 600) or 600)
        hit = self.cache.get(url)
        if hit and time.time() - hit[0] < ttl and (not hit[1] or os.path.exists(hit[1])):
            if not need_screenshot or hit[1]:
                return {"title": hit[2].split("\n", 1)[0], "text": hit[2], "png": hit[1],
                        "blocked": bool(hit[3]) if len(hit) > 3 else False, "cached": True}

        title, text, png = "", "", ""
        bad = False
        try:
            title, text = fetch_page(url, float(self._opt("fetch_timeout", 15) or 15))
        except urllib.error.HTTPError as e:
            text = "[这个网页返回了 HTTP %s，打不开]" % e.code
            bad = True
        except Exception as e:  # noqa: BLE001
            text = "[这个网页打不开（%s）]" % repr(e)[:80]
            bad = True

        # 有些站（知乎、小红书）200 返回一段 JSON 错误，不是网页，也算没抓到
        if text.lstrip().startswith("{") and '"error"' in text[:300]:
            text = "[这个网页不让看：它返回的是错误信息，大概要登录或者被限制了]"
            bad = True

        browser = find_browser(str(self._opt("browser_path", "") or ""))
        if browser:
            budget = int(self._opt("render_budget_ms", 9000) or 9000)
            timeout = float(self._opt("render_timeout", 60) or 60)
            # 抓不到、被挡住、或者页面是 JS 渲染的（文字太少），才启动无头浏览器取 DOM
            if bad or len(text) < 400:
                dtitle, dtext = render_dom(browser, url, timeout, budget)
                if dtext and dtext.lstrip().startswith("{") and '"error"' in dtext[:300]:
                    dtext = ""
                if dtext and len(dtext) > len(text):
                    title = dtitle or title
                    text = dtext
                    bad = False
            # 纯文字已抓清(>=400字)时默认跳过截图，从 8~15s 提速至 ~1s 并省视觉 token；
            # 仅在显式需要截图、或正文仍不足 250 字（图片/视觉页）时才截屏
            if not bad and (need_screenshot or len(text.strip()) < 250):
                self._purge_old()
                work = self._workdir()
                png = os.path.join(work, "page.png")
                w = int(self._opt("window_width", 1000) or 1000)
                h = int(self._opt("window_height", 1400) or 1400)
                if not render_page(browser, url, png, w, h, timeout, budget):
                    png = ""

        # 仅当正文很短(<250字)且含登录/验证词时才判登录墙，防止误杀顶部带“登录/Sign in”导航栏的正常网页
        blocked = (not bad) and (len(text.strip()) < 250) and any(
            k in text[:600] for k in ("登录", "验证", "扫码", "Log in", "Sign in", "verify", "human")
        )

        body = text
        if title and not body.startswith(title):
            body = title + "\n" + body
        info = {"title": title, "text": body, "png": png, "blocked": blocked, "cached": False}
        if len(self.cache) >= _MAX_PAGE_CACHE:
            oldest = min(self.cache.items(), key=lambda kv: kv[1][0])[0]
            self.cache.pop(oldest, None)
        self.cache[url] = (time.time(), png, body, blocked)
        return info

    def _describe(self, url: str, info: dict, limit: int) -> str:
        host = urllib.parse.urlparse(url).hostname or url
        parts = [f"[对方发来一个网页链接：{url}（来自 {host}）"]
        if info.get("title"):
            parts.append(f"页面标题：{info['title']}。")
        txt = (info.get("text") or "").strip()
        failed = txt.startswith("[")
        if failed:
            parts.append(f"{txt[:200]}这个链接没打开成，跟对方直说你这边打不开，别假装看过。]")
            return "".join(parts)
        if info.get("blocked"):
            parts.append("这个站要登录或者过验证，你打开只看到登录/验证的画面，正文看不到。"
                         "后面那张图就是当时看到的界面；就照着画面说，能看清什么说什么，不知道的内容别编。")
        elif txt and not txt.startswith("["):
            one = " ".join(txt.split())
            parts.append(f"从页面上抓到的文字（可能不全）：{one[:limit]}")
        elif txt:
            parts.append(txt[:200])
        if info.get("png") and not info.get("blocked"):
            parts.append("后面那张图就是你把页面打开后的截图，当自己刚看过这一页。")
        parts.append("回话时就当自己点开看过了，别提截图、渲染、抓取这些词；看不清或没抓到的细节就说不清楚，别编。]")
        return "".join(parts)

    # ---------- 钩子 1：消息里有链接就替她打开 ----------
    @filter.on_llm_request(priority=55)
    async def open_links(self, event: AstrMessageEvent, req):
        if not bool(self._opt("enable", True)):
            return
        if not self._allowed(event):
            return
        if not event.is_private_chat() and bool(self._opt("group_need_at", True)) and not event.is_at_or_wake_command:
            return

        cols: list[str] = []
        try:
            cols.append(event.message_str or "")
            for comp in getattr(event.message_obj, "message", []) or []:
                if isinstance(comp, Plain) and comp.text:
                    cols.append(comp.text)
        except Exception:  # noqa: BLE001
            pass
        urls = pick_urls("\n".join(cols), int(self._opt("max_links", 2) or 2))
        if not urls:
            return

        limit = int(self._opt("max_text_chars", 1200) or 1200)
        keep = bool(self._opt("keep_screenshot", False))
        for url in urls:
            t0 = time.time()
            try:
                info = await asyncio.to_thread(self._open, url)
            except Exception as e:  # noqa: BLE001
                logger.warning("[dafeiyu_web] 打开 %s 失败：%s", url[:80], repr(e)[:150])
                continue
            try:
                req.extra_user_content_parts.append(TextPart(text=self._describe(url, info, limit)))
                if info.get("png"):
                    main_supports_image = True
                    try:
                        main_prov = await self.context.get_using_provider_async(
                            getattr(event, "unified_msg_origin", "") or ""
                        )
                        mods = (getattr(main_prov, "provider_config", {}) or {}).get("modalities")
                        if isinstance(mods, list) and "image" not in [str(m).lower() for m in mods]:
                            main_supports_image = False
                    except Exception:
                        pass
                    if main_supports_image:
                        part = ImageURLPart(image_url=ImageURLPart.ImageURL(url=info["png"]))
                        req.extra_user_content_parts.append(part if keep else part.mark_as_temp())
                    else:
                        vis_prov = (
                            self.context.get_provider_by_id("dashscope/qwen4-35b-a3b-vision")
                            or self.context.get_provider_by_id("dashscope/qwen4-max-vision")
                            or self.context.get_provider_by_id("dashscope/deepseek-v4.1-flash-1214-vision")
                        )
                        if vis_prov is not None:
                            try:
                                import uuid as _uuid
                                resp = await asyncio.wait_for(
                                    vis_prov.text_chat(
                                        prompt="请事无巨细描述这张网页截图里的界面布局、配图细节以及正文中未提取到的图表/数字/价格/关键文字（中文，350字以内）。",
                                        image_urls=[info["png"]],
                                        session_id=_uuid.uuid4().hex,
                                        persist=False,
                                    ),
                                    timeout=35,
                                )
                                vis_txt = str(getattr(resp, "completion_text", "") or "").strip()
                                if vis_txt:
                                    req.extra_user_content_parts.append(
                                        TextPart(text=f"[网页截图补充视觉信息：{vis_txt[:600]}]").mark_as_temp()
                                    )
                            except Exception as ve:  # noqa: BLE001
                                logger.debug("[dafeiyu_web] 网页截图视觉桥接失败，仅保留提取正文：%r", ve)
            except Exception as e:  # noqa: BLE001
                logger.warning("[dafeiyu_web] 把网页塞进请求失败：%s", repr(e)[:150])
                continue
            logger.info("[dafeiyu_web] 看了 %s：%s，图 %s，%.1f 秒",
                        url[:60], info.get("title", "")[:40] or "无标题",
                        "有" if info.get("png") else "无", time.time() - t0)

    # ---------- 钩子 2：她主动要求看 ----------
    @filter.llm_tool(name="open_link")
    async def open_link(self, event: AstrMessageEvent, url: str = "") -> str:
        """打开一个网页链接看看里面写了什么，比如他发来的网址、文章、商品页或公告。

        当他让我「看看这个链接」「这网页写了什么」「打开这个」，或者我自己想点开看看时调用。

        Args:
            url(string): 要打开的网址，必须以 http:// 或 https:// 开头
        """
        if not self._allowed(event):
            return "当前会话无权打开网页链接。"
        url = (url or "").strip()
        try:
            _validate_public_url(url)
        except ValueError as e:
            return f"该链接被安全策略拦截：{e}。"
        if not bool(self._opt("enable", True)):
            return "看网页的功能关着。"
        info = await asyncio.to_thread(self._open, url)
        txt = " ".join((info.get("text") or "").split())
        if info.get("png") and len(txt) < 160:
            # 纯图片/动态页：让能看图的模型说一句
            prov = self._provider(event)
            if prov:
                try:
                    resp = await prov.text_chat(
                        prompt="这是网页截图。用中文口语说两三句：这是什么页面、主要内容是什么、有什么值得注意的细节。看不清就说不清楚，别编。不要 Markdown。",
                        session_id=uuid.uuid4().hex, image_urls=[info["png"]], persist=False,
                    )
                    txt = (resp.completion_text or "").strip() or txt
                except Exception as e:  # noqa: BLE001
                    logger.warning("[dafeiyu_web] 看图转述失败：%s", repr(e)[:120])
        if not txt:
            return "页面打开了，但上面没什么字，也没看清。"
        return "（这个网页：%s）" % txt[:2400]

    # ---------- 钩子 3：联网查证（纯 Keenable 独立搜索引擎，零模型费） ----------
    def _keenable_api_key(self) -> str:
        """读取可选的 Keenable API Key（配置优先，其次环境变量 KEENABLE_API_KEY；绝不打印密钥）。"""
        key = str(self._opt("keenable_api_key", "") or "").strip()
        if not key:
            key = str(os.environ.get("KEENABLE_API_KEY") or "").strip()
        return key

    def _search_keenable_sync(self, query: str, count: int = 5, deep: bool = False) -> tuple[str, str, int]:
        """调用 Keenable 独立搜索 API（有 Key 走 10万/月 /v1/search，无 Key 走免费公共池 /v1/search/public）。"""
        key = self._keenable_api_key()
        url = _KEENABLE_SEARCH_URL if key else _KEENABLE_SEARCH_PUBLIC_URL
        eng = "keenable" if key else "keenable-public"
        q = (query or "").strip()[:160]
        cnt = max(1, min(8, int(count)))
        snippet_lim = 560 if deep else 260
        payload = json.dumps(
            {
                "query": q,
                "max_results": cnt,
                "snippet_max_length": snippet_lim,
            },
            ensure_ascii=False,
        ).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "User-Agent": UA,
        }
        if key:
            headers["X-API-Key"] = key
        else:
            headers["X-Keenable-Title"] = "dafeiyu-box"

        req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=20 if deep else 15, context=_ssl_context()) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
        except urllib.error.HTTPError as e:
            err_body = ""
            try:
                err_body = e.read().decode("utf-8", errors="replace")[:200]
            except Exception:
                pass
            retry_after = e.headers.get("Retry-After") if e.headers else None
            raise RuntimeError(f"Keenable HTTP {e.code} (retry_after={retry_after}): {err_body}") from e

        items = data.get("results") or []
        if not items:
            return eng, "", 0
        lines: list[str] = []
        body_lim = 540 if deep else 250
        for idx, it in enumerate(items[:cnt], 1):
            if not isinstance(it, dict):
                continue
            title = " ".join(str(it.get("title") or "").split())[:96]
            item_url = str(it.get("url") or "").strip()[:180]
            site = ""
            if item_url:
                try:
                    site = (urllib.parse.urlparse(item_url).hostname or "").removeprefix("www.")[:30]
                except Exception:
                    site = ""
            date_raw = " ".join(str(it.get("published_at") or "").split())
            date_s = date_raw[:10] if re.match(r"^\d{4}-\d{2}-\d{2}", date_raw) else ""
            raw_body = str(it.get("snippet") or it.get("content") or it.get("text") or "")
            raw_body = _MD_IMG_RE.sub("", raw_body)
            snippet = " ".join(raw_body.split())[:body_lim]
            if title or snippet:
                meta = " · ".join(x for x in (site, date_s) if x)
                meta_tag = f"[{meta}] " if meta else ""
                url_tag = f" ({item_url})" if item_url else ""
                lines.append(f"{idx}. {meta_tag}{title}：{snippet}{url_tag}")
        out_lim = 2600 if deep else 1800
        return eng, "\n".join(lines)[:out_lim], len(lines)

    async def _do_search_web(self, query: str, *, count: int = 5, deep: bool = False) -> tuple[str, str]:
        """纯 Keenable 联网搜索（5 分钟缓存，零模型费，不回退收费搜索/大模型联网）。"""
        q = (query or "").strip()
        if not q:
            return "", ""
        cnt = max(1, min(8, int(count)))
        ck = (q.lower(), bool(deep), cnt)
        now = time.time()
        hit = self.search_cache.get(ck)
        if hit and now - hit[0] < 300.0:
            return hit[1], hit[2]

        eng, final_text = "", ""
        try:
            eng, final_text, _ = await asyncio.to_thread(self._search_keenable_sync, q, cnt, bool(deep))
        except Exception as e:  # noqa: BLE001
            logger.warning("[dafeiyu_web] Keenable 搜索失败：%s", repr(e)[:180])

        if final_text:
            if len(self.search_cache) >= 64:
                oldest = min(self.search_cache.items(), key=lambda kv: kv[1][0])[0]
                self.search_cache.pop(oldest, None)
            self.search_cache[ck] = (now, eng, final_text)
        return eng, final_text

    @filter.llm_tool(name="search_web")
    async def search_web(self, event: AstrMessageEvent, query: str = "", deep: bool = False) -> str:
        """联网查证事实、新模型/新版本定位、近期新闻、技术文档、游戏/科技攻略或概念细节。

        当主人问到拿不准的新事物、近期事件，或主人明确指出你说得不对/提出反驳时，先调用本工具查清再回答，绝不脑补硬杠。
        查国外模型/开源项目优先中英关键词组合并带年份或版本号；需要看长文档/详细参数时传 deep=true；若某条结果附带 URL 且需深读全文，可紧接着调 open_link 打开。
        重要：调用本工具时不要同时输出过渡文字或动作描写，拿到结果后用自然口语消化回答（不要念序号、不要贴裸链接、不要背百科）。

        Args:
            query(string): 简洁精准的搜索关键词或问题（中英文均可，尽量带关键名词与年份/版本号，不超过 120 字）
            deep(boolean): 需要深入阅读正文细节/技术参数/完整攻略时传 true，常规快速查证留 false
        """
        if not self._allowed(event):
            return "当前会话无权执行联网查证。"
        if not bool(self._opt("enable", True)):
            return "联网查询功能当前关着，直接坦白自己没查到就行，不要瞎编。"
        q = (query or "").strip()
        if not q:
            return "需要提供要查的关键词。"
        t0 = time.time()
        eng, text = await self._do_search_web(q, count=6 if deep else 5, deep=bool(deep))
        if not text:
            return "这次没查到可靠结果，直接坦白说自己没摸清、顺着听主人讲就行，千万别硬编。"
        logger.info("[dafeiyu_web] search_web(%s, deep=%s) 命中 %d 字，%.1f 秒，q=%s", eng, bool(deep), len(text), time.time() - t0, q[:40])
        return f"（联网查到的客观资料，消化后用自然口语回他，别念序号和链接；如需深读某页可用 open_link 打开其 URL）：\n{text}"

    # ---------- 手动：/联网查 <问题> ----------
    @filter.command("联网查")
    async def cmd_search(self, event: AstrMessageEvent):
        """手动测试联网查证（纯 Keenable 独立搜索，零模型费）。"""
        if not self._allowed(event):
            return
        raw = (event.message_str or "").strip()
        q = re.sub(r"^/?联网查\s*", "", raw, count=1).strip()
        if not q:
            yield event.plain_result("用法：/联网查 Gemini 4 Hydrogen Neon Carbon 定位")
            return
        t0 = time.time()
        eng, text = await self._do_search_web(q)
        if not text:
            yield event.plain_result("没查到结果。")
            return
        yield event.plain_result(f"【{eng} · {time.time() - t0:.1f}s】\n{text[:600]}")

    # ---------- 手动：/看网页 <链接> ----------
    @filter.command("看网页")
    async def cmd_open(self, event: AstrMessageEvent):
        """手动让她打开一个网页，回一段页面摘要（方便自己验功能）。"""
        if not self._allowed(event):
            return
        urls = pick_urls(event.message_str or "", 1)
        if not urls:
            yield event.plain_result("把链接一起发过来：/看网页 https://…")
            return
        url = urls[0]
        try:
            _validate_public_url(url)
        except ValueError as e:
            yield event.plain_result(f"链接被安全策略拦截：{e}")
            return
        t0 = time.time()
        info = await asyncio.to_thread(self._open, url)
        title = (info.get("title") or "无标题")[:60]
        txt = " ".join((info.get("text") or "").split())
        head = txt[:400] if txt and not txt.startswith("[") else (txt[:200] or "（没抓到文字）")
        pic = "带截图" if info.get("png") else "没截到图"
        yield event.plain_result(
            f"【{title}】{url}\n{head}\n（{pic}，用时 {time.time() - t0:.1f} 秒）")

    def _provider(self, event: AstrMessageEvent):
        pid = str(self._opt("provider_id", "")).strip()
        if pid:
            prov = self.context.get_provider_by_id(pid)
            if prov:
                return prov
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
