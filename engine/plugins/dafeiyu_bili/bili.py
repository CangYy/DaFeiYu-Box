"""看 B 站视频：拿标题、UP 主、简介，再把声音转成文字、截几张画面。

不依赖 AstrBot，可以单独试：
    python bili.py <链接> [ffmpeg路径] [本机识别文件夹]

接口都是 B 站公开的（实测免登录）：
    view      → 标题、UP 主、时长、播放、简介、分P 的 cid
    playurl   → DASH 音频流、视频流地址（不带 wqn 签名也能拿到）
    player/v2 → 官方字幕（要登录 cookie 才有，没有就靠本机转写）

另外这里还负责「从一段乱七八糟的文本里捞出 B 站链接」：QQ 分享卡片是一坨
JSON，链接常常被转义成 https:\\/\\/b23.tv\\/xxx 或者带 &amp; 尾巴。
"""

import asyncio
import json
import os
import re
import urllib.parse
import urllib.request

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
HEADERS = {
    "User-Agent": UA,
    "Referer": "https://www.bilibili.com/",
    "Accept": "*/*",
}

BV_RE = re.compile(r"(?:bilibili\.com/(?:video|list|bangumi/play)/)(BV[0-9A-Za-z]{10}|av\d+)")
AV_RE = re.compile(r"(?:bilibili\.com/video/)?(av\d+)", re.IGNORECASE)
SHORT_RE = re.compile(r"https?://(?:b23\.tv|bili2233\.cn)/[0-9A-Za-z]+")
P_RE = re.compile(r"[?&]p=(\d+)")

# 一串可能出现在 JSON 里的链接。末尾标点会在下面被削掉。
URL_RE = re.compile(r"https?://[A-Za-z0-9._~:/?#\[\]@!$&'()*+,;=%-]+")
BILI_HOSTS = ("b23.tv", "bili2233.cn", "bilibili.com")
TRAILING = "。，、；：！？）》」』”’,.;:!?)]}>'\""


# ---------------------------------------------------------------- 找链接
def _unescape(text: str) -> str:
    """卡片 JSON 里的链接经常被转义，先还原成人能读的样子。"""
    if not text:
        return ""
    pairs = (
        ("\\/", "/"),
        ("\\u0026", "&"),
        ("\\u003d", "="),
        ("\\u003f", "?"),
        ("&amp;", "&"),
        ("&#44;", ","),
    )
    for old, new in pairs:
        text = text.replace(old, new)
    return text


def _host_ok(url: str) -> bool:
    try:
        host = urllib.parse.urlparse(url).netloc.lower().split(":")[0]
    except Exception:  # noqa: BLE001
        return False
    return any(host == h or host.endswith("." + h) for h in BILI_HOSTS)


def links_in(text: str) -> list[str]:
    """把一段文字（可能是整张分享卡片的 JSON）里的 B 站链接全捞出来。"""
    out: list[str] = []
    for m in URL_RE.finditer(_unescape(text)):
        url = m.group(0).rstrip(TRAILING)
        if not _host_ok(url):
            continue
        if url not in out:
            out.append(url)
    return out


def is_video(url: str) -> bool:
    """是不是一个能看内容的 B 站视频地址（短链算，因为短链一般都指向视频）。"""
    low = (url or "").lower()
    if "b23.tv/" in low or "bili2233.cn/" in low:
        return True
    return bool(BV_RE.search(low)) or bool(re.search(r"/video/av\d+", low))


def find_link(text: str) -> str:
    """从一段话里找出第一个 B 站视频链接（原样返回，短链也返回短链）。"""
    if not text:
        return ""
    links = links_in(text)
    for url in links:
        if is_video(url):
            return url
    m = BV_RE.search(text)
    if m:
        return "https://www.bilibili.com/video/" + m.group(1)
    m = AV_RE.search(text)
    if m:
        return "https://www.bilibili.com/video/" + m.group(1).lower()
    return links[0] if links else ""


# ---------------------------------------------------------------- 请求
def _headers(cookie: str = "") -> dict:
    """带登录 cookie 时，B 站才肯给 720P/1080P 的流。"""
    if not cookie:
        return dict(HEADERS)
    h = dict(HEADERS)
    h["Cookie"] = cookie
    return h


def _get(url: str, timeout: int = 15, headers: dict | None = None, max_bytes: int = 8_000_000) -> bytes:
    req = urllib.request.Request(url, headers=headers or HEADERS)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = resp.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError(f"response exceeds limit ({max_bytes} bytes)")
        return data


async def _get_async(url: str, timeout: int = 15, headers: dict | None = None) -> bytes:
    return await asyncio.to_thread(_get, url, timeout, headers)


def _follow(url: str) -> str:
    """跟一次 302，把 b23.tv 短链换成真地址。失败就原样返回。"""
    try:
        req = urllib.request.Request(url, headers=HEADERS)
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.geturl() or url
    except Exception:  # noqa: BLE001
        return url


async def resolve(link: str) -> tuple[str, int]:
    """短链跟一次跳转，返回 (BV 号 / av 号, 第几分P)。认不出来返回 ("", 1)。"""
    url = link or ""
    if "b23.tv" in url or "bili2233.cn" in url:
        url = await asyncio.to_thread(_follow, url)
    p = P_RE.search(url)
    page = int(p.group(1)) if p else 1
    m = BV_RE.search(url)
    if m:
        return m.group(1), page
    m = AV_RE.search(url)
    if m:
        return m.group(1).lower(), page
    return "", 1


async def fetch_view(ident: str) -> dict:
    """ident 可以是 BV 号也可以是 av 号。"""
    ident = (ident or "").strip()
    if ident.lower().startswith("av"):
        query = f"aid={urllib.parse.quote(ident[2:])}"
    else:
        query = f"bvid={urllib.parse.quote(ident)}"
    url = f"https://api.bilibili.com/x/web-interface/view?{query}"
    data = await _get_async(url)
    obj = json.loads(data.decode("utf-8", "replace"))
    if obj.get("code") != 0:
        raise RuntimeError(f"B站接口返回 {obj.get('code')}: {obj.get('message')}")
    return obj["data"]


async def fetch_dash(ident: str, cid: int, cookie: str = "") -> dict:
    ident = (ident or "").strip()
    if ident.lower().startswith("av"):
        query = f"avid={urllib.parse.quote(ident[2:])}"
    else:
        query = f"bvid={urllib.parse.quote(ident)}"
    # qn=120 是 4K，没登录的时代 B 站只会降级到 480P，所以直接要最高的
    url = (
        "https://api.bilibili.com/x/player/playurl"
        f"?{query}&cid={cid}&fnval=16&fourk=1&qn=120"
    )
    data = await _get_async(url, headers=_headers(cookie))
    obj = json.loads(data.decode("utf-8", "replace"))
    if obj.get("code") != 0:
        raise RuntimeError(f"取播放地址失败 {obj.get('code')}: {obj.get('message')}")
    return obj["data"]


async def fetch_subtitle(ident: str, cid: int) -> str:
    """官方字幕。没登录一般拿不到，拿不到就返回空串。"""
    try:
        url = f"https://api.bilibili.com/x/player/v2?bvid={ident}&cid={cid}"
        obj = json.loads((await _get_async(url)).decode("utf-8", "replace"))
        subs = (((obj.get("data") or {}).get("subtitle") or {}).get("subtitles")) or []
        for sub in subs:
            u = sub.get("subtitle_url") or ""
            if not u:
                continue
            if u.startswith("//"):
                u = "https:" + u
            parsed_sub = urllib.parse.urlparse(u)
            sub_host = (parsed_sub.hostname or "").lower()
            if parsed_sub.scheme.lower() != "https" or not (
                sub_host.endswith(".hdslb.com") or sub_host.endswith(".bilibili.com") or sub_host in ("hdslb.com", "bilibili.com")
            ):
                continue
            body = json.loads((await _get_async(u)).decode("utf-8", "replace"))
            lines = [b.get("content", "").strip() for b in body.get("body", [])]
            text = "".join(lines).strip()
            if text:
                return text
    except Exception:  # noqa: BLE001
        pass
    return ""


def _pick_smallest(items: list) -> dict:
    items = [i for i in items or [] if i.get("baseUrl")]
    if not items:
        return {}
    return min(items, key=lambda i: i.get("bandwidth") or 0)


LADDER = (1080, 720, 480, 360)


def _codec_ok(item: dict) -> bool:
    """ffmpeg 都能解，但 avc1 最稳、也最不容易踩到看不动的编码。"""
    return "avc1" in str(item.get("codecs") or "")


PLAYURL = "https://api.bilibili.com/x/player/playurl"


async def fetch_durl(ident: str, cid: int, cookie: str = "") -> dict:
    """免登录能拿到的最高画质：html5 平台 + high_quality=1，会直接给一条 720P 的 mp4（带声音）。

    返回 {"url": ..., "quality": 64, "size": 字节数}；拿不到就返回 {}。
    """
    pid = f"aid={ident[2:]}" if ident.startswith("av") else f"bvid={ident}"
    url = (f"{PLAYURL}?{pid}&cid={cid}&qn=80&platform=html5&high_quality=1&fnval=0")
    try:
        raw = await _get_async(url, headers=_headers(cookie))
        obj = json.loads(raw.decode("utf-8", "replace"))
    except Exception:  # noqa: BLE001
        return {}
    data = obj.get("data") or {}
    durl = (data.get("durl") or [{}])[0]
    if not durl.get("url"):
        return {}
    return {"url": durl["url"], "quality": data.get("quality") or 0, "size": durl.get("size") or 0}


def pick_stream(items: list, duration: float = 0, limit_bytes: int = 0,
                max_height: int = 0, ladder: tuple = LADDER) -> dict:
    """挑画质：先要 1080，装不下就退 720，再不行 480、360。

    max_height 不为 0 时，从它那一档开始往下退（比如填 720 就永远不拿 1080）。
    每档里再按码率从高到低挑，avc1 编码优先；体积按 bandwidth*duration/8 估。
    """
    items = [i for i in items or [] if i.get("baseUrl")]
    if not items:
        return {}
    rungs = [h for h in ladder if not max_height or h <= max_height] or [max_height or 0]
    for rung in rungs:
        pool = [i for i in items if (i.get("height") or 0) <= rung]
        if not pool:
            continue
        pool.sort(key=lambda i: ((i.get("height") or 0), (i.get("bandwidth") or 0)))
        if limit_bytes and duration:
            fits = [i for i in pool if (i.get("bandwidth") or 0) * duration / 8 <= limit_bytes]
            if not fits:
                continue
            pool = fits
        avc = [i for i in pool if _codec_ok(i)]
        return (avc or pool)[-1]
    # 所有档都装不下：退最小的那条，别整个不看了
    items.sort(key=lambda i: ((i.get("height") or 0), (i.get("bandwidth") or 0)))
    return items[0]


async def download(url: str, dest: str, limit_bytes: int = 0) -> str:
    """把流下到本地。limit_bytes 不为 0 时超了就停（防止 4K 视频下爆硬盘）。"""

    def _work() -> str:
        req = urllib.request.Request(url, headers=HEADERS)
        total = 0
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with urllib.request.urlopen(req, timeout=30) as resp, open(dest, "wb") as fp:
            while True:
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if limit_bytes and total > limit_bytes:
                    break
                fp.write(chunk)
        return dest

    return await asyncio.to_thread(_work)


def mmss(seconds: float) -> str:
    seconds = int(seconds or 0)
    return f"{seconds // 60}:{seconds % 60:02d}"


def views(n: int) -> str:
    n = int(n or 0)
    if n >= 100_000_000:
        return f"{n / 100_000_000:.1f} 亿"
    if n >= 10_000:
        return f"{n / 10_000:.1f} 万"
    return str(n)


if __name__ == "__main__":  # 手动试：python bili.py https://b23.tv/xxxx
    import sys

    raw = " ".join(sys.argv[1:]) or ""
    print("找到的链接:", links_in(raw))
    print("选中的:", find_link(raw))
    print("解析:", asyncio.run(resolve(find_link(raw) or raw)))
