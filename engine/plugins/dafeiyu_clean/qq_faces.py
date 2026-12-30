"""QQ 黄豆表情、超级表情与商城大表情解码 + 真实高清 PNG 图缓存（供多模态模型直看）。

三层命名映射（热加载，越靠前优先级越高）：
1. plugin_data/astrbot_plugin_dafeiyu_clean/qq_face_overrides.json（人工补充/覆写）
2. plugin_data/astrbot_plugin_dafeiyu_clean/qface_index.json（QFace 全量 QQ 表情索引，含最新超级表情）
3. <BOX_ROOT>/snowluma/data/sys-face-catalog.json（SnowLuma 本地 398 个官方表情目录）

图像获取与缓存（供原生多模态 qwen4-max 亲眼看图）：
1. 本地持久缓存：plugin_data/astrbot_plugin_dafeiyu_clean/qq_face_cache/{id}.png（0ms）
2. 在线高清图：https://koishi.js.org/QFace/assets/qq_emoji/{id}/png/{id}.png（首次拉取后永久缓存）
3. 本机 QQ 安装目录兜底：D:/QQ/versions/*/resources/app/resource/default-emojis/{id}.png
4. 商城表情 mface：直接拉取消息段自带的 url 并缓存为 PNG。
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

import base64
import hashlib
import io
import json
import logging
import os
import re
import ssl
import urllib.request
from pathlib import Path
from typing import Any

from PIL import Image as PILImage

logger = logging.getLogger(__name__)

DATA_DIR = _dfy_box_runtime().plugin_data_dir() / "astrbot_plugin_dafeiyu_clean"
CACHE_DIR = DATA_DIR / "qq_face_cache"
QFACE_INDEX_PATH = DATA_DIR / "qface_index.json"
OVERRIDES_PATH = DATA_DIR / "qq_face_overrides.json"
SNOWLUMA_CATALOG_PATH = _dfy_box_runtime().snowluma_dir() / "data/sys-face-catalog.json"
QQ_VERSIONS_DIR = Path(r"D:/QQ/versions")

QFACE_PNG_URL_TMPL = "https://koishi.js.org/QFace/assets/qq_emoji/{fid}/png/{fid}.png"
_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

# 经典骰子(358)/包剪锤(359) 常见 resultId 映射
_RPS_RESULT_MAP = {"1": "布", "2": "剪刀", "3": "石头"}

# 最小兜底核心表（即使本地 JSON 均不存在也能识别最常用黄豆与超级表情）
_BUILTIN_FALLBACK: dict[str, tuple[str, bool]] = {
    "0": ("惊讶", False),
    "1": ("撇嘴", False),
    "2": ("色", False),
    "3": ("发呆", False),
    "4": ("得意", False),
    "5": ("流泪", False),
    "6": ("害羞", False),
    "7": ("闭嘴", False),
    "8": ("睡", False),
    "9": ("大哭", False),
    "10": ("尴尬", False),
    "11": ("发怒", False),
    "12": ("调皮", False),
    "13": ("呲牙", False),
    "14": ("微笑", False),
    "15": ("难过", False),
    "18": ("抓狂", False),
    "20": ("偷笑", False),
    "21": ("可爱", False),
    "22": ("白眼", False),
    "23": ("傲慢", False),
    "25": ("困", False),
    "26": ("惊恐", False),
    "27": ("流汗", False),
    "28": ("憨笑", False),
    "32": ("疑问", False),
    "33": ("嘘", False),
    "34": ("晕", False),
    "38": ("敲打", False),
    "39": ("再见", False),
    "49": ("拥抱", False),
    "63": ("玫瑰", False),
    "66": ("爱心", False),
    "76": ("赞", False),
    "79": ("握手", False),
    "99": ("鼓掌", False),
    "104": ("冷汗", False),
    "106": ("委屈", False),
    "107": ("快哭了", False),
    "109": ("左亲亲", False),
    "111": ("可怜", False),
    "175": ("卖萌", False),
    "176": ("小纠结", False),
    "177": ("喷血", False),
    "178": ("斜眼笑", False),
    "179": ("doge", False),
    "181": ("骚扰", False),
    "182": ("笑哭", False),
    "183": ("我最美", False),
    "212": ("托腮", False),
    "262": ("脑阔疼", False),
    "264": ("捂脸", False),
    "265": ("辣眼睛", False),
    "266": ("哦哟", False),
    "267": ("头秃", False),
    "268": ("问号脸", False),
    "269": ("暗中观察", False),
    "270": ("emm", False),
    "271": ("吃瓜", False),
    "272": ("呵呵哒", False),
    "277": ("汪汪", False),
    "282": ("敬礼", False),
    "285": ("摸鱼", False),
    "287": ("哦", False),
    "289": ("睁眼", False),
    "297": ("拜谢", False),
    "299": ("惹不起", False),
    "305": ("右亲亲", False),
    "307": ("喵喵", False),
    "318": ("崇拜", False),
    "319": ("比心", False),
    "320": ("庆祝", True),
    "358": ("骰子", True),
    "359": ("包剪锤", True),
    "484": ("比爱心", True),
    "489": ("知识增加", True),
}

_CATALOG_CACHE: dict[str, Any] = {"sig": None, "map": {}}
_LOCAL_QQ_EMOJI_DIR: Path | None = None
_LOCAL_QQ_SCANNED = False


def _clean_name(raw: str) -> str:
    s = " ".join(str(raw or "").split()).strip()
    s = s.lstrip("/").strip("[]【】")
    return s[:24]


def _catalog_sig() -> tuple:
    sig = []
    for p in (OVERRIDES_PATH, QFACE_INDEX_PATH, SNOWLUMA_CATALOG_PATH):
        try:
            st = p.stat()
            sig.append((st.st_mtime_ns, st.st_size))
        except OSError:
            sig.append(None)
    return tuple(sig)


def load_face_catalog() -> dict[str, tuple[str, bool]]:
    """返回 {face_id_str: (中文名, 是否超级表情)}，带 mtime 缓存。"""
    sig = _catalog_sig()
    if _CATALOG_CACHE["sig"] == sig and _CATALOG_CACHE["map"]:
        return _CATALOG_CACHE["map"]

    merged: dict[str, tuple[str, bool]] = dict(_BUILTIN_FALLBACK)

    # Layer 3: SnowLuma 本地 sys-face-catalog.json（398 个官方表情）
    if SNOWLUMA_CATALOG_PATH.is_file():
        try:
            raw = json.loads(SNOWLUMA_CATALOG_PATH.read_text(encoding="utf-8"))
            for pack in raw.get("packs") or []:
                pname = str(pack.get("packName") or "")
                is_pack_super = pname in ("超级表情", "MagicFace")
                for e in pack.get("emojis") or []:
                    sid = str(e.get("qSid") or "").strip()
                    name = _clean_name(e.get("qDes") or "")
                    if sid.isdigit() and name:
                        is_super = is_pack_super or bool(e.get("aniStickerType"))
                        merged[sid] = (name, is_super)
        except Exception as exc:  # noqa: BLE001
            logger.debug("[qq_faces] 读取 SnowLuma sys-face-catalog.json 失败：%r", exc)

    # Layer 2: QFace 全量 _index.json（覆盖最新 485~520+ 表情）
    if QFACE_INDEX_PATH.is_file():
        try:
            items = json.loads(QFACE_INDEX_PATH.read_text(encoding="utf-8"))
            if isinstance(items, list):
                for e in items:
                    if not isinstance(e, dict):
                        continue
                    sid = str(e.get("emojiId") or "").strip()
                    name = _clean_name(e.get("describe") or "")
                    if sid.isdigit() and name:
                        is_super = (
                            int(e.get("emojiType") or 0) == 1
                            or int(e.get("aniStickerId") or 0) > 0
                        )
                        merged[sid] = (name, is_super)
        except Exception as exc:  # noqa: BLE001
            logger.debug("[qq_faces] 读取 qface_index.json 失败：%r", exc)

    # Layer 1: 人工补充/覆写 qq_face_overrides.json
    if OVERRIDES_PATH.is_file():
        try:
            ov = json.loads(OVERRIDES_PATH.read_text(encoding="utf-8-sig"))
            if isinstance(ov, dict):
                for k, v in ov.items():
                    sid = str(k).strip()
                    if not sid:
                        continue
                    if isinstance(v, str) and v.strip():
                        prev_super = merged.get(sid, ("", False))[1]
                        merged[sid] = (_clean_name(v), prev_super)
                    elif isinstance(v, dict) and str(v.get("name") or "").strip():
                        merged[sid] = (_clean_name(v["name"]), bool(v.get("super", False)))
        except Exception as exc:  # noqa: BLE001
            logger.debug("[qq_faces] 读取 qq_face_overrides.json 失败：%r", exc)

    _CATALOG_CACHE["sig"] = sig
    _CATALOG_CACHE["map"] = merged
    return merged


def lookup_face(face_id: str | int, *, raw_text: str = "", has_result_id: bool = False) -> tuple[str, bool]:
    """查询 QQ 表情 (中文名, 是否超级表情)。"""
    fid = str(face_id or "").strip()
    cat = load_face_catalog()
    if fid in cat:
        name, is_super = cat[fid]
        return name, bool(is_super or has_result_id)
    cleaned = _clean_name(raw_text)
    if cleaned:
        return cleaned, bool(has_result_id)
    return "", bool(has_result_id)


def _format_face_label(
    face_id: str,
    *,
    raw_text: str = "",
    has_result_id: bool = False,
    result_id: str = "",
) -> tuple[str, dict[str, Any]]:
    """返回 (自然中文标签, 供多模态看图的 spec dict)。"""
    fid = str(face_id or "").strip()
    name, is_super = lookup_face(fid, raw_text=raw_text, has_result_id=has_result_id)
    res_s = str(result_id or "").strip()

    if fid == "358" and res_s:
        label = f"[QQ超级表情：骰子·掷出{res_s}点]"
    elif fid == "359" and res_s:
        rps = _RPS_RESULT_MAP.get(res_s, res_s)
        label = f"[QQ超级表情：猜拳·{rps}]"
    elif name:
        prefix = "QQ超级表情" if is_super else "QQ表情"
        label = f"[{prefix}：{name}]"
    else:
        prefix = "QQ超级表情" if is_super else "QQ表情"
        label = f"[{prefix}#{fid}]"

    spec = {
        "kind": "face",
        "id": fid,
        "name": name or f"#{fid}",
        "is_super": is_super,
        "label": label,
    }
    return label, spec


def decode_message_faces(
    raw_segments: list[dict[str, Any]] | None,
    components: list[Any] | None = None,
) -> tuple[str | None, list[dict[str, Any]]]:
    """解析单条消息里的 QQ 黄豆/超级表情/商城表情。

    仅当消息实际包含 face / mface / dice / rps 段时返回 (重拼后的完整文本, face_specs[])；
    普通纯文字或图片消息返回 (None, [])，零改动原消息。
    """
    specs: list[dict[str, Any]] = []
    parts: list[str] = []
    has_face = False

    if isinstance(raw_segments, list) and raw_segments:
        for seg in raw_segments:
            if not isinstance(seg, dict):
                continue
            st = str(seg.get("type") or "").strip().lower()
            data = seg.get("data") if isinstance(seg.get("data"), dict) else {}
            if st == "text":
                t = str(data.get("text") or "")
                if t:
                    parts.append(t)
            elif st == "face":
                fid = str(data.get("id") if data.get("id") is not None else "").strip()
                if not fid:
                    continue
                has_face = True
                raw_obj = data.get("raw") if isinstance(data.get("raw"), dict) else {}
                raw_text = str(raw_obj.get("faceText") or data.get("text") or "")
                try:
                    _face_type = int(raw_obj.get("faceType") or 0)
                except (TypeError, ValueError):
                    _face_type = 0
                has_res = ("resultId" in data) or ("result_id" in data) or (_face_type == 3)
                res_id = str(data.get("resultId") or data.get("result_id") or raw_obj.get("resultId") or "")
                label, spec = _format_face_label(
                    fid, raw_text=raw_text, has_result_id=has_res, result_id=res_id
                )
                parts.append(label)
                specs.append(spec)
            elif st in ("dice", "rps"):
                has_face = True
                fid = "358" if st == "dice" else "359"
                res_id = str(data.get("result") or data.get("resultId") or data.get("id") or "")
                label, spec = _format_face_label(fid, has_result_id=True, result_id=res_id)
                parts.append(label)
                specs.append(spec)
            elif st == "mface":
                has_face = True
                summary = _clean_name(data.get("summary") or data.get("text") or "")
                url = str(data.get("url") or "").strip()
                eid = str(data.get("emoji_id") or data.get("emojiId") or "").strip()
                label = f"[QQ商城表情：{summary}]" if summary else "[QQ商城表情]"
                parts.append(label)
                specs.append(
                    {
                        "kind": "mface",
                        "id": eid or hashlib.md5((url or summary).encode("utf-8")).hexdigest()[:12],
                        "name": summary or "商城表情",
                        "is_super": True,
                        "url": url,
                        "label": label,
                    }
                )
            elif st == "at":
                qq = str(data.get("qq") or "").strip()
                name = str(data.get("name") or "").strip()
                if name:
                    parts.append(f" @{name} ")
                elif qq and qq != "all":
                    parts.append(f" @{qq} ")
    elif components:
        # 回退：从 AstrBot Component 列表提取 Face + Plain
        for comp in components:
            ctype = type(comp).__name__
            if ctype == "Plain":
                t = str(getattr(comp, "text", "") or "")
                if t:
                    parts.append(t)
            elif ctype == "Face":
                fid = str(getattr(comp, "id", "") or "").strip()
                if not fid:
                    continue
                has_face = True
                label, spec = _format_face_label(fid)
                parts.append(label)
                specs.append(spec)

    if not has_face:
        return None, []
    rebuilt = "".join(parts).strip()
    return rebuilt, specs


def _find_local_qq_emoji_dir() -> Path | None:
    global _LOCAL_QQ_EMOJI_DIR, _LOCAL_QQ_SCANNED
    if _LOCAL_QQ_SCANNED:
        return _LOCAL_QQ_EMOJI_DIR
    _LOCAL_QQ_SCANNED = True
    try:
        if QQ_VERSIONS_DIR.is_dir():
            vers = sorted(QQ_VERSIONS_DIR.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True)
            for v in vers:
                cand = v / "resources" / "app" / "resource" / "default-emojis"
                if cand.is_dir():
                    _LOCAL_QQ_EMOJI_DIR = cand
                    break
    except Exception:  # noqa: BLE001
        pass
    return _LOCAL_QQ_EMOJI_DIR


def _ssl_ctx():
    try:
        import certifi

        return ssl.create_default_context(cafile=certifi.where())
    except Exception:  # noqa: BLE001
        return ssl.create_default_context()


def _download_image_bytes(url: str, timeout: float = 3.5) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": _UA})
    with urllib.request.urlopen(req, timeout=timeout, context=_ssl_ctx()) as resp:
        return resp.read(2_500_000)


def _save_normalized_png(raw_bytes: bytes, dest: Path, max_side: int = 192) -> bool:
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        with PILImage.open(io.BytesIO(raw_bytes)) as im:
            im.seek(0)
            rgba = im.convert("RGBA")
            if max(rgba.size) > max_side:
                rgba.thumbnail((max_side, max_side), PILImage.Resampling.LANCZOS)
            # 贴白色底防止透明通道在某些视觉模型里变黑糊成一团
            bg = PILImage.new("RGBA", rgba.size, (255, 255, 255, 255))
            bg.paste(rgba, mask=rgba.split()[3])
            import uuid as _uuid

            tmp = dest.with_name(f"{dest.stem}.{os.getpid()}.{_uuid.uuid4().hex[:8]}.tmp.png")
            bg.convert("RGB").save(tmp, format="PNG", optimize=True)
            os.replace(tmp, dest)
        return dest.is_file() and dest.stat().st_size > 100
    except Exception as exc:  # noqa: BLE001
        logger.debug("[qq_faces] 规范化表情 PNG 失败：%r", exc)
        return False


def resolve_face_image_path(spec: dict[str, Any], *, timeout: float = 3.5) -> str:
    """获取表情的本地高清 PNG 路径（缓存命中 0ms；未命中时短超时抓取并永久缓存）。"""
    kind = str(spec.get("kind") or "face")
    fid = str(spec.get("id") or "").strip()
    if not fid:
        return ""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)

    if kind == "mface":
        url = str(spec.get("url") or "").strip()
        if not url.startswith(("http://", "https://")):
            return ""
        safe_id = re.sub(r"[^A-Za-z0-9_-]", "", fid)[:32] or hashlib.md5(url.encode("utf-8")).hexdigest()[:16]
        dest = CACHE_DIR / f"mface_{safe_id}.png"
        if dest.is_file() and dest.stat().st_size > 100:
            return str(dest)
        try:
            raw = _download_image_bytes(url, timeout=timeout)
            if _save_normalized_png(raw, dest):
                return str(dest)
        except Exception as exc:  # noqa: BLE001
            logger.debug("[qq_faces] 拉取商城表情图失败 %s：%r", url[:80], exc)
        return ""

    # 普通黄豆 & 超级表情
    if not fid.isdigit():
        return ""
    dest = CACHE_DIR / f"{fid}.png"
    if dest.is_file() and dest.stat().st_size > 100:
        return str(dest)

    # 优先从 QFace 拉高清 PNG（120~240px，覆盖全部黄豆与最新超级表情如 489）
    try:
        url = QFACE_PNG_URL_TMPL.format(fid=fid)
        raw = _download_image_bytes(url, timeout=timeout)
        if _save_normalized_png(raw, dest):
            return str(dest)
    except Exception as exc:  # noqa: BLE001
        logger.debug("[qq_faces] 拉取 QFace PNG(%s) 失败，尝试本机 QQ 兜底：%r", fid, exc)

    # 离线兜底：本机 QQ 客户端自带 200 张 default-emojis
    local_dir = _find_local_qq_emoji_dir()
    if local_dir is not None:
        local_png = local_dir / f"{fid}.png"
        if local_png.is_file():
            try:
                if _save_normalized_png(local_png.read_bytes(), dest):
                    return str(dest)
            except Exception:  # noqa: BLE001
                return str(local_png)
    return ""


def png_to_data_uri(path_str: str) -> str:
    try:
        p = Path(path_str)
        if not p.is_file() or p.stat().st_size < 100:
            return ""
        b64 = base64.b64encode(p.read_bytes()).decode("ascii")
        return f"data:image/png;base64,{b64}"
    except Exception:  # noqa: BLE001
        return ""


def dedup_face_specs(specs: list[dict[str, Any]], limit: int = 3) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for s in specs or []:
        if not isinstance(s, dict):
            continue
        key = (str(s.get("kind") or ""), str(s.get("id") or ""))
        if not key[1] or key in seen:
            continue
        seen.add(key)
        out.append(s)
        if len(out) >= limit:
            break
    return out


def resolve_face_data_uris_sync(
    specs: list[dict[str, Any]],
    *,
    limit: int = 3,
    timeout: float = 3.5,
) -> list[tuple[dict[str, Any], str]]:
    """批量解析最多 `limit` 个不重复 QQ 表情的本地高清 PNG data URI。"""
    results: list[tuple[dict[str, Any], str]] = []
    for sp in dedup_face_specs(specs, limit=limit):
        path = resolve_face_image_path(sp, timeout=timeout)
        if not path:
            continue
        uri = png_to_data_uri(path)
        if uri:
            results.append((sp, uri))
    return results
