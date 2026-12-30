"""Turn attached images (static & animated GIF/WebP/APNG) into exhaustive visual understanding.

When the primary chat model (deepseek-v4-pro) is text-only, this bridge runs
DashScope's flagship multimodal model (qwen4-max) to produce a thorough,
zero-omission description (事无巨细) and converts animated images into a
chronological keyframe storyboard (帧1 → 帧N) before stripping raw pixels.
"""

from __future__ import annotations

import base64
import io
import json
import os
import re
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont

_CONTENT_QUESTION_RE = re.compile(
    r"(?:图里|图中|图上|画面里|截图里|图片里|动图里|这张|那张|上一张|第[一二三四五六七八九十0-9]+张)"
    r".{0,24}(?:写的?|说了?|是什么|是谁|什么字|哪里|哪个|哪部|看懂|看清|识别|干嘛|干了什么|发生了什么|过程)"
    r"|(?:这是什么|这是谁|什么动漫|出自哪|识别.{0,8}(?:文字|图片|图))",
    re.IGNORECASE,
)

_MAX_DOWNLOAD_BYTES = 15 * 1024 * 1024
_STATIC_MAX_EDGE = 1600
_TILE_MAX_EDGE = 512
_MAX_IMAGES_PER_TURN = 4
_FONT_CANDIDATES = (
    r"C:\Windows\Fonts\msyhbd.ttc",
    r"C:\Windows\Fonts\msyh.ttc",
    r"C:\Windows\Fonts\simhei.ttf",
    r"C:\Windows\Fonts\arialbd.ttf",
    r"C:\Windows\Fonts\arial.ttf",
)


def asks_about_image_content(text: str) -> bool:
    """Whether the user explicitly wants the image's visible content explained."""
    return bool(_CONTENT_QUESTION_RE.search((text or "").strip()))


def _load_font(size: int = 22) -> tuple[Any, bool]:
    """Return (font, supports_cjk)."""
    for path in _FONT_CANDIDATES:
        if os.path.isfile(path):
            try:
                is_cjk = any(k in path.lower() for k in ("msyh", "simhei", "simsun"))
                return ImageFont.truetype(path, size=size), is_cjk
            except Exception:
                continue
    return ImageFont.load_default(), False


def _load_image_bytes(ref: str, *, timeout: float = 10.0) -> bytes | None:
    s = str(ref or "").strip()
    if not s:
        return None
    if s.startswith("data:image/"):
        _, _, b64 = s.partition(",")
        if not b64:
            return None
        try:
            return base64.b64decode(b64)
        except Exception:
            return None
    if s.startswith("base64://"):
        try:
            return base64.b64decode(s[len("base64://") :])
        except Exception:
            return None
    if s.startswith("file://"):
        parsed = urllib.parse.urlparse(s)
        local = urllib.request.url2pathname(parsed.path)
        p = Path(local)
        if p.is_file() and p.stat().st_size <= _MAX_DOWNLOAD_BYTES:
            return p.read_bytes()
        return None
    if s.startswith(("http://", "https://")):
        req = urllib.request.Request(
            s,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
                )
            },
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            chunks: list[bytes] = []
            total = 0
            while True:
                buf = resp.read(65536)
                if not buf:
                    break
                total += len(buf)
                if total > _MAX_DOWNLOAD_BYTES:
                    return None
                chunks.append(buf)
            return b"".join(chunks)
    p = Path(s)
    if p.is_file() and p.stat().st_size <= _MAX_DOWNLOAD_BYTES:
        return p.read_bytes()
    return None


def _flatten_rgba_to_rgb(im: Image.Image) -> Image.Image:
    if im.mode in ("RGBA", "LA", "PA") or (
        im.mode == "P" and "transparency" in im.info
    ):
        rgba = im.convert("RGBA")
        bg = Image.new("RGB", rgba.size, (255, 255, 255))
        bg.paste(rgba, mask=rgba.split()[-1])
        return bg
    if im.mode != "RGB":
        return im.convert("RGB")
    return im.copy()


def _encode_jpeg_uri(im: Image.Image, quality: int = 90) -> str:
    out = io.BytesIO()
    im.save(out, format="JPEG", quality=quality, optimize=True)
    return "data:image/jpeg;base64," + base64.b64encode(out.getvalue()).decode("ascii")


def _build_animated_storyboard(im: Image.Image, img_idx: int) -> tuple[str, str]:
    """Sample chronological keyframes of an animated GIF/WebP/APNG into a labeled storyboard.

    Uses duration-weighted time sampling (so long-held single frames from GIF deduplication
    are never skipped) and places frame labels in a dedicated header bar above each tile
    so corner text in the image is never occluded.
    """
    n_frames = max(1, int(getattr(im, "n_frames", 1) or 1))
    k = n_frames if n_frames <= 5 else 6
    if k <= 1:
        rgb = _flatten_rgba_to_rgb(im)
        if max(rgb.size) > _STATIC_MAX_EDGE:
            rgb.thumbnail((_STATIC_MAX_EDGE, _STATIC_MAX_EDGE), Image.Resampling.LANCZOS)
        return _encode_jpeg_uri(rgb, quality=90), ""

    # First pass: read frame durations & composite sequentially so delta frames decode accurately
    all_frames: list[tuple[int, int, Image.Image]] = []  # (start_ms, end_ms, rgb_image)
    t_cursor = 0
    for idx in range(n_frames):
        try:
            im.seek(idx)
        except EOFError:
            break
        dur = im.info.get("duration", 100)
        try:
            dur_val = int(dur)
            dur_ms = dur_val if dur_val > 0 else 100
        except (TypeError, ValueError):
            dur_ms = 100
        all_frames.append((t_cursor, t_cursor + dur_ms, _flatten_rgba_to_rgb(im)))
        t_cursor += dur_ms

    if len(all_frames) <= 1:
        rgb = all_frames[0][2] if all_frames else _flatten_rgba_to_rgb(im)
        if max(rgb.size) > _STATIC_MAX_EDGE:
            rgb.thumbnail((_STATIC_MAX_EDGE, _STATIC_MAX_EDGE), Image.Resampling.LANCZOS)
        return _encode_jpeg_uri(rgb, quality=90), ""

    total_ms = max(1, t_cursor)
    if len(all_frames) <= k:
        picked = [(i, all_frames[i][2]) for i in range(len(all_frames))]
    else:
        picked_indices: list[int] = []
        # Always include first & last frame, and sample interior frames evenly by wall-clock time
        picked_indices.append(0)
        for s in range(1, k - 1):
            target_t = (s / float(k - 1)) * total_ms
            best_i = 0
            for i, (st, en, _) in enumerate(all_frames):
                if st <= target_t < en:
                    best_i = i
                    break
                if en <= target_t:
                    best_i = i
            if best_i not in picked_indices:
                picked_indices.append(best_i)
        if (len(all_frames) - 1) not in picked_indices:
            picked_indices.append(len(all_frames) - 1)
        # If long frames caused duplicate timestamps, fill remaining slots evenly by index
        if len(picked_indices) < k:
            for s in range(k):
                cand = round(s * (len(all_frames) - 1) / (k - 1))
                if cand not in picked_indices:
                    picked_indices.append(cand)
                if len(picked_indices) >= k:
                    break
        picked_indices = sorted(picked_indices)[:k]
        picked = [(i, all_frames[i][2]) for i in picked_indices]

    frames = [img for _, img in picked]
    count = len(frames)
    cols = count if count <= 3 else (2 if count == 4 else 3)
    rows = (count + cols - 1) // cols

    src_w, src_h = frames[0].size
    scale = min(1.0, _TILE_MAX_EDGE / float(max(src_w, src_h, 1)))
    tile_w = max(120, int(round(src_w * scale)))
    tile_h = max(120, int(round(src_h * scale)))
    header_h = 30
    gap = 8

    canvas_w = cols * tile_w + (cols + 1) * gap
    canvas_h = rows * (tile_h + header_h) + (rows + 1) * gap
    canvas = Image.new("RGB", (canvas_w, canvas_h), (20, 22, 26))
    draw = ImageDraw.Draw(canvas)
    font, has_cjk = _load_font(size=18)

    for pos, frame in enumerate(frames):
        resized = frame.resize((tile_w, tile_h), Image.Resampling.LANCZOS)
        r_idx, c_idx = divmod(pos, cols)
        x0 = gap + c_idx * (tile_w + gap)
        y0 = gap + r_idx * (tile_h + header_h + gap)
        # Dedicated header strip above the frame (zero occlusion of image corners!)
        draw.rectangle([x0, y0, x0 + tile_w, y0 + header_h], fill=(32, 36, 46))
        label = f"帧{pos + 1}/{count}" if has_cjk else f"F{pos + 1}/{count}"
        draw.text((x0 + 8, y0 + 4), label, fill=(255, 224, 110), font=font)
        canvas.paste(resized, (x0, y0 + header_h))

    dur_s = max(0.2, total_ms / 1000.0)
    note = (
        f"第{img_idx}张是动图（共{n_frames}帧，总时长约{dur_s:.1f}秒），"
        f"已按时间轴均匀抽取 {count} 个关键帧拼成从左到右、从上到下的分镜图（每格上方标题栏标有 帧1/{count} → 帧{count}/{count}）。"
        f"请严格按 帧1 → 帧{count} 的时间顺序，事无巨细地描述整个动态变化、动作衔接、神态转换、文字变化与笑点。"
    )
    return _encode_jpeg_uri(canvas, quality=90), note


def prepare_vision_image_refs(refs: list[str]) -> tuple[list[str], list[str]]:
    """Normalize static images (up to 1600px) and render animated GIF/WebP/APNG as storyboards.

    Returns (prepared_refs, animated_notes). Any individual decode failure falls back
    gracefully to the original ref so nothing is dropped silently.
    """
    prepared: list[str] = []
    animated_notes: list[str] = []
    for idx, raw_ref in enumerate(list(refs or [])[:_MAX_IMAGES_PER_TURN], start=1):
        ref = str(raw_ref or "").strip()
        if not ref:
            continue
        try:
            raw_bytes = _load_image_bytes(ref)
            if not raw_bytes:
                prepared.append(ref)
                continue
            with Image.open(io.BytesIO(raw_bytes)) as im:
                is_anim = bool(getattr(im, "is_animated", False)) and int(
                    getattr(im, "n_frames", 1) or 1
                ) > 1
                if is_anim:
                    uri, note = _build_animated_storyboard(im, idx)
                    prepared.append(uri)
                    if note:
                        animated_notes.append(note)
                else:
                    rgb = _flatten_rgba_to_rgb(im)
                    if max(rgb.size) > _STATIC_MAX_EDGE:
                        rgb.thumbnail(
                            (_STATIC_MAX_EDGE, _STATIC_MAX_EDGE),
                            Image.Resampling.LANCZOS,
                        )
                    prepared.append(_encode_jpeg_uri(rgb, quality=90))
        except Exception:
            prepared.append(ref)
    return prepared, animated_notes


def build_perception_prompt(
    *,
    recent_lines: list[str],
    user_text: str,
    sticker_hint: str = "",
    animated_notes: list[str] | None = None,
    is_content_question: bool = False,
) -> tuple[str, str]:
    system = (
        "你是大肥鱼（角色）的旗舰视觉观察层，不是最终回复者。"
        "你的职责是把图片（包括截图、照片、插画、表情包、动图分镜）事无巨细、毫无遗漏地完整看懂并准确转述，"
        "让下游纯文本主模型拥有媲美亲眼直看的完整画面情报。\n"
        "【事无巨细观察清单（全部可见信息都必须写清，绝不敷衍略写）】：\n"
        "1. 图片类型与整体构图：说明是手机/电脑截图、聊天记录、实拍照片、二次元插画、表情包/梗图还是动图分镜，以及画幅/界面主体结构。\n"
        "2. 主体与细节：所有人物/角色/物体的数量、外观特征（发型发色、衣着配饰、颜色材质）、姿势动作、面部表情与眼神、手持物、空间位置与彼此互动关系。\n"
        "3. 全部可见文字逐字抄录：图中所有能看清的文字必须逐字完整抄出（聊天记录的发言人/时间/每条气泡内容、软件窗口标题/菜单/报错堆栈/代码行、数字/价格/电量/时间、梗图配文、水印与角标），保留原样错别字与标点，按区域或从上到下组织清晰。\n"
        "4. 背景、氛围与边角线索：环境背景、光线色调、桌面/屏幕角落的小物件、高亮圈选或异常之处。\n"
        "5. 表情包/梗图情绪与潜台词：若是表情包/梗图，清晰点明它表达的情绪、语气、吐槽点或网络梗含义。\n"
        "6. 动图分镜时序：若图片是 帧1→帧N 分镜图，必须严格按时间顺序完整串联整个动作演进、表情切换、文字变化与最终落点。\n"
        "7. 诚实原则：确实模糊、截断或被遮挡看不清的细节直接注明“看不清”，严禁猜测或脑补未出现的角色名、动漫/游戏作品出处（禁止写“疑似《某某》角色”）或未发生的剧情。\n"
        "只输出一个严格 JSON 对象，不要输出 Markdown 代码块以外的废话。"
    )
    prompt = (
        "最近对话（从旧到新，仅作上下文参考）：\n"
        + ("\n".join(recent_lines[-8:]) if recent_lines else "（没有）")
        + "\n\n他这次随图附带的文字：\n"
        + ((user_text or "").strip() or "（没有文字，只发了图）")
        + "\n\n输出结构（严格 JSON）：\n"
        '{"description":"事无巨细、分层次的完整客观画面描述（含全部逐字抄录的文字与动图逐帧过程，信息越多越完整越好，上限 1500 字）",'
        '"emotion":"图中主要情绪、氛围与语气强度",'
        '"reaction_seed":"20字内单点直觉反应方向，不写正式台词",'
        '"confidence":0.95}'
    )
    if is_content_question:
        prompt += (
            "\n\n重点提示：对方正在明确询问这张图里的具体内容/文字/细节，"
            "请务必把图中每一处相关细节和文字都完整、精确地写进 description，切勿省略！"
        )
    if animated_notes:
        prompt += "\n\n动图分镜说明：\n" + "\n".join(animated_notes)
    if sticker_hint:
        prompt += (
            "\n\n补充说明："
            + sticker_hint
            + "请结合表情包/梗图语境说清它表达的情绪和潜台词；"
            "若已是动图分镜图，请完整描述动态演变；若只有静态单帧则不要编造未出现的动作。"
        )
    return system, prompt


def _json_object(text: str) -> dict[str, Any]:
    raw = (text or "").strip()
    fenced = re.fullmatch(
        r"\s*```(?:json)?\s*(.*?)\s*```\s*", raw, re.DOTALL | re.IGNORECASE
    )
    if fenced:
        raw = fenced.group(1).strip()
    start = raw.find("{")
    end = raw.rfind("}")
    if start >= 0 and end > start:
        raw = raw[start : end + 1]
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError("image perception must be a JSON object")
    return value


def parse_perception(text: str) -> dict[str, Any]:
    raw_text = (text or "").strip()
    try:
        value = _json_object(raw_text)
    except Exception:
        # 兜底：若模型直接输出了详尽纯文本描述（或极长 JSON 被截断），完整挽救而非丢弃
        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_text, flags=re.I).strip()
        if cleaned:
            return {
                "description": cleaned[:2200],
                "emotion": "",
                "reaction_seed": "",
                "confidence": 0.85,
            }
        raise

    def clean_field(name: str, limit: int, *, keep_newlines: bool = False) -> str:
        raw_val = str(value.get(name) or "")
        if keep_newlines:
            lines = [ln.strip() for ln in raw_val.splitlines() if ln.strip()]
            joined = "\n".join(lines).strip()
            return joined[:limit]
        joined = " ".join(raw_val.split())
        return joined.strip("，。；： ")[:limit]

    try:
        confidence = max(0.0, min(1.0, float(value.get("confidence", 0.0))))
    except (TypeError, ValueError):
        confidence = 0.0
    desc = clean_field("description", 2200, keep_newlines=True)
    if desc and confidence <= 0.0:
        confidence = 0.85
    return {
        "description": desc,
        "emotion": clean_field("emotion", 120),
        "reaction_seed": clean_field("reaction_seed", 60),
        "confidence": confidence,
    }


def semantic_block(value: dict[str, Any], *, is_content_question: bool = False) -> str:
    """以角色第一人称所见注入事无巨细的图片理解，不露技术术语。"""
    desc = str(value.get("description") or "").strip()
    if not desc:
        desc = "你发了一张图，但我没太看清里面是什么"
    lines = [
        f"（我仔细看了你发来的图：\n{desc}",
    ]
    if value.get("emotion"):
        lines.append(f"透出来的感觉：{value['emotion']}")
    if value.get("reaction_seed"):
        lines.append(f"我心里的第一反应：{value['reaction_seed']}")
    if is_content_question:
        lines.append(
            "你正在问我图里的具体内容，直接基于上面看到的全部细节准确回答你，不要含糊敷衍，也别提“描述/观察层”这类词。）"
        )
    else:
        lines.append(
            "我心里已经把图里的细节、文字和动态都看清楚了；顺着图的意思和情绪像真人一样自然接话，按需要带出关键细节，不要干巴巴把整段描述照念一遍。）"
        )
    return "\n".join(lines)
