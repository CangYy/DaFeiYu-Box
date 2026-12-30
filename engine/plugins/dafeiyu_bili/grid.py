# -*- coding: utf-8 -*-

"""把一段视频拼成一张九宫格图（共用件）。



底层用 astrbot_plugin_vision 的抽帧/拼图能力，但把它的「均匀铺满时间轴」换成

「每个时间段里挑画面变化最大的那一帧」，这样格子少的时候也不会全是一个镜头。



所有「给她看视频」的插件（bili 看链接、video 看群里的视频、browse 逛B站）都走这里，

保证她看到的东西是一样的规格。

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
import math

import subprocess



import logging

from pathlib import Path



logger = logging.getLogger("dafeiyu.grid")



_PATCHED = False

_DEFAULT_CONFIG = str(_dfy_box_runtime().config_dir() / "astrbot_plugin_vision_config.json")

_FFPROBE = str(_dfy_box_runtime().ffmpeg_bin_dir() / "ffprobe.exe")

_SECONDS_PER_FRAME = 20  # 自动档：每 20 秒给一格

_AUTO_CAP = 45  # 自动档最多几格（5 张图）





def _duration(path: str) -> float:

    """片长（秒），拿不到就 0。"""

    import subprocess



    probe = _FFPROBE if Path(_FFPROBE).exists() else "ffprobe"

    try:

        out = subprocess.run(

            [probe, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path],

            capture_output=True, text=True, timeout=30,

        )

        return max(0.0, float((out.stdout or "0").strip() or 0))

    except Exception:  # noqa: BLE001

        return 0.0







# ---------------------------------------------------------------- 分档拼图

_TARGET_AREA = 3200000.0  # 一张拼图的目标总像素（≈1k tokens）

_TIER_SHORT = 180.0       # ≤3 分钟：1 帧/秒

_TIER_LONG = 1800.0       # >30 分钟：9 帧/分钟





def _dims(path: str) -> tuple[int, int]:

    """读视频宽高（读不到就当横屏 16:9）。"""

    probe = _FFPROBE if Path(_FFPROBE).exists() else "ffprobe"

    try:

        out = subprocess.run(

            [probe, "-v", "error", "-select_streams", "v:0",

             "-show_entries", "stream=width,height", "-of", "csv=p=0:s=x", path],

            capture_output=True, text=True, timeout=30,

        )

        w, h = (int(x) for x in (out.stdout or "").strip().split("x")[:2])

        if w > 0 and h > 0:

            return w, h

    except Exception:  # noqa: BLE001

        pass

    return 1920, 1080





def plan_tier(duration: float, dims: tuple[int, int] = (1920, 1080), target_area: float = 0.0) -> dict:

    """按时长+画幅给一档：返回 {mode, rate, cols, rows, cell_width, max_side, total, per_sheet, label}。



    ≤3 分钟 1 帧/2 秒；3–30 分钟 16 帧/分钟；>30 分钟 9 帧/分钟。

    横屏 3x4/4x4/4x4（列x行），竖屏 4x3/5x5/5x5；格子宽度按「整张约 target_area 像素」反算，

    这样横竖两种拼图大小接近、看图的 token 也接近。

    """

    dur = max(0.0, float(duration or 0))

    vw, vh = (int(dims[0]) or 1920, int(dims[1]) or 1080)

    portrait = vh > vw

    aspect = float(vw) / max(1.0, float(vh))     # 宽/高

    ratio = max(1.0, float(vh)) / max(1.0, float(vw))  # 高/宽（格子高度 = 格宽 × ratio）



    if dur <= _TIER_SHORT:

        mode, rate = "fps", 0.5

        cols, rows = (4, 3) if portrait else (3, 4)

        label = "≤3 分钟：1 帧/2秒"

    elif dur <= _TIER_LONG:

        mode, rate = "per_min", 16.0

        cols, rows = (5, 5) if portrait else (4, 4)

        label = "3–30 分钟：16 帧/分钟"

    else:

        mode, rate = "per_min", 9.0

        cols, rows = (5, 5) if portrait else (4, 4)

        label = ">30 分钟：9 帧/分钟"



    area = float(target_area or 0) or _TARGET_AREA

    bar, gap = 22, 4

    # 解 cols*cw × (rows*(cw*ratio+bar)+gap) ≈ area，先给初值再迭代两轮

    cw = (area / max(1e-6, cols * rows * ratio)) ** 0.5

    for _ in range(3):

        sheet_w = cols * cw + (cols + 1) * gap

        sheet_h = rows * (cw * ratio + bar) + (rows + 1) * gap

        cw = cw * ((area / max(1.0, sheet_w * sheet_h)) ** 0.5)

    cw = int(max(160, min(1400, round(cw))))

    if cw % 2:  # 偶数宽，ffmpeg 更稳

        cw += 1



    per_sheet = cols * rows

    if mode == "fps":

        total = int(round(dur * rate))

    else:

        total = int(-(-(dur / 60.0) * rate // 1))

    total = max(1, total)



    sheet_w = cols * cw + (cols + 1) * gap

    sheet_h = rows * (int(round(cw * ratio)) + bar) + (rows + 1) * gap

    return {

        "mode": mode, "rate": rate, "cols": cols, "rows": rows,

        "cell_width": cw, "max_side": int(max(sheet_w, sheet_h) + 40),

        "per_sheet": per_sheet, "total": total,

        "label": label, "portrait": portrait, "aspect": aspect,

    }





def plan_frames(

    frames: int,

    duration: float,

    cap: int = _AUTO_CAP,

    per_minute: int = 0,

) -> int:

    """定格数。



    per_minute>0：每分钟这么多格（比如 9 → 每分钟九张），到 cap 封顶。

    frames>0：就用这个数。

    否则按片长自动（每 20 秒一格，9 格起）。

    """

    if per_minute and int(per_minute) > 0:

        if duration <= 0:

            return 9

        want = int(-(-(float(duration) / 60.0) * int(per_minute) // 1))  # ceil(minutes*rate)

        return max(9, min(int(cap), want))

    if frames and int(frames) > 0:

        return int(frames)

    if duration <= 0:

        return 9

    want = int(-(-duration // _SECONDS_PER_FRAME))  # ceil

    return max(9, min(int(cap), want))





def _scene_first(duration, last_timestamp, interval, budget, scenes, *, trace=None):

    """每个时间段里挑画面变化最大的那一帧，而不是均匀铺满。"""

    from astrbot_plugin_vision.sampling import Candidate



    last = max(0.0, min(float(duration), float(last_timestamp)))

    budget = max(2, int(budget))

    segments = budget - 1

    picks = [0.0]

    reasons = ["boundary"]

    for index in range(segments):

        start = last * index / segments

        end = last * (index + 1) / segments

        pool = [c for c in scenes if start <= c.timestamp <= end]

        if pool:

            best = max(pool, key=lambda c: c.score)

            picks.append(float(best.timestamp))

            reasons.append("scene_change")

            if trace is not None:

                trace.append({

                    "timestamp": round(float(best.timestamp), 3),

                    "score": best.score,

                    "action": "added",

                    "explanation": f"第 {index + 1}/{segments} 段里画面变化最大",

                })

        else:

            picks.append((start + end) / 2)

            reasons.append("interval")

            if trace is not None:

                trace.append({

                    "timestamp": round((start + end) / 2, 3),

                    "action": "added",

                    "explanation": "这一段没检测到明显变化，取中点",

                })

    merged: dict[float, str] = {}

    for stamp, reason in zip(picks, reasons):

        key = round(stamp, 3)

        if key not in merged or reason == "scene_change":

            merged[key] = reason

    ordered = sorted(merged)

    return [Candidate(stamp, merged[stamp]) for stamp in ordered], max(last / segments, 0.001)





def _patch() -> None:

    global _PATCHED

    if _PATCHED:

        return

    import astrbot_plugin_vision.pipeline as pipeline



    pipeline.overview_candidates = _scene_first

    _PATCHED = True





async def make_grid(

    media: str,

    work: str | Path,

    *,

    frames: int = 9,

    cell_edge: int = 640,

    vision_config: str = "",

    sampling: str = "scene",

    max_sheets: int = 8,

    per_minute: int = 0,

    duration: float = 0.0,

    layout: str = "",

    tiers: bool = False,

    target_area: float = 0.0,

) -> list[str]:

    """按需拼网格图，返回 jpg 路径列表；失败返回空列表（调用方自己决定要不要退回逐帧）。



    frames<=0 时按片长自动定格数（每 20 秒一格，9 格起、45 格封顶）；

    格数超过一张图能放的数量时 vision 会拆成多张，这里全部转成 jpg 交出去。

    """

    # ---- 分档模式：按时长自动选布局、帧率、格子大小 ----

    if tiers:

        try:

            vw, vh = await asyncio.to_thread(_dims, str(media))

            dur0 = float(duration or 0) or await asyncio.to_thread(_duration, str(media))

            plan = plan_tier(dur0, dims=(vw, vh), target_area=float(target_area or 0))

            cap = int(max_sheets) * int(plan["per_sheet"])

            plan["total"] = min(plan["total"], cap)

            try:

                from . import tile as tilelib  # noqa: WPS433

            except Exception:  # noqa: BLE001

                import importlib.util as _u

                _spec = _u.spec_from_file_location("dafeiyu_tile", Path(__file__).with_name("tile.py"))

                tilelib = _u.module_from_spec(_spec)  # type: ignore[assignment]

                _spec.loader.exec_module(tilelib)  # type: ignore[union-attr]

            out = await asyncio.to_thread(tilelib.make_tiled,

                str(media), work, cols=plan["cols"], rows=plan["rows"],

                cell_width=plan["cell_width"], duration=dur0, frames=plan["total"],

                max_side=plan["max_side"],

                # 所有档位都在各自时间段里挑画面变化最大的帧。

                sampling="scene",

            )

            logger.info(

                f"[grid] 分档 {plan['label']}｜{'竖屏' if plan['portrait'] else '横屏'} "

                f"{plan['cols']}x{plan['rows']} 格宽 {plan['cell_width']}px"

                f"｜{plan['total']} 帧 → {len(out)} 张"

            )

            return out

        except Exception as exc:  # noqa: BLE001

            logger.warning(f"[grid] 分档拼图没成，回退固定布局：{type(exc).__name__}: {exc}")



    # 指定了 4x4 / 5x5 这种布局就自己拼（vision 一张最多 9 格）

    want_layout = str(layout or "").strip().lower()

    if want_layout and "x" in want_layout:

        try:

            cols, rows = (int(x) for x in want_layout.split("x", 1))

        except Exception:  # noqa: BLE001

            cols = rows = 0

        if cols > 0 and rows > 0:

            try:

                from . import tile as tilelib  # noqa: WPS433

            except Exception:  # noqa: BLE001

                import importlib.util as _u

                _spec = _u.spec_from_file_location("dafeiyu_tile", Path(__file__).with_name("tile.py"))

                tilelib = _u.module_from_spec(_spec)  # type: ignore[assignment]

                _spec.loader.exec_module(tilelib)  # type: ignore[union-attr]

            per_sheet = cols * rows

            dur = float(duration or 0) or await asyncio.to_thread(_duration, str(media))

            total = int(frames or 0)

            if total <= 0:

                rate = int(per_minute or 0) or per_sheet  # 每分钟多少帧（16 = 每分钟满一个 4x4）

                minutes = max(float(dur), 1.0) / 60.0

                total = max(per_sheet, int(math.ceil(minutes * rate)))

            total = min(int(total), int(max_sheets) * per_sheet)

            cell = min(max(240, int(cell_edge)), max(240, 2000 // max(1, cols)))

            out = await asyncio.to_thread(tilelib.make_tiled,

                str(media), work, cols=cols, rows=rows,

                cell_width=cell, duration=dur, frames=total,

                sampling=str(sampling or "midpoint"),

            )

            logger.info(f"[grid] {cols}x{rows} 拼图：{len(out)} 张（选帧 {sampling}）")

            return out



    plugins = Path(__file__).resolve().parent.parent

    if not (plugins / "astrbot_plugin_vision" / "service.py").exists():

        logger.warning("[grid] 没装 astrbot_plugin_vision，拼不了九宫格")

        return []

    try:

        import json as _json

        import sys as _sys



        if str(plugins) not in _sys.path:

            _sys.path.insert(0, str(plugins))



        from astrbot_plugin_vision.config import Settings

        from astrbot_plugin_vision.config import migrate_config

        from astrbot_plugin_vision.media import FFmpegMedia

        from astrbot_plugin_vision.service import VideoService



        if str(sampling).lower() != "interval":

            _patch()



        dur = float(duration or 0) or await asyncio.to_thread(_duration, str(media))

        want = plan_frames(

            int(frames or 0),

            dur,

            cap=max(9, int(max_sheets) * 9) if int(per_minute or 0) > 0 else _AUTO_CAP,

            per_minute=int(per_minute or 0),

        )



        conf_path = Path(vision_config or _DEFAULT_CONFIG)

        raw = _json.loads(conf_path.read_text(encoding="utf-8-sig")) if conf_path.exists() else {}

        normalized = migrate_config(raw)

        block = normalized.setdefault("video_analysis", {})

        overview = block.get("overview") or {}

        overview["overview_output_mode"] = "grid"

        overview["overview_max_frames"] = int(want)

        overview["overview_max_edge"] = int(cell_edge)

        block["overview"] = overview

        settings = Settings.from_mapping(normalized)



        cache = Path(work) / "vframes"

        cache.mkdir(parents=True, exist_ok=True)

        roots = [Path(str(media)).resolve().parent, cache]

        media_obj = FFmpegMedia(settings, cache, roots)

        result = await VideoService(media_obj).overview(str(media))

        images = list(getattr(result, "images", []) or [])

        if not images:

            return []

        from PIL import Image



        outs: list[str] = []

        for idx, shot in enumerate(images[: int(max_sheets)], start=1):

            out = Path(work) / ("grid.jpg" if len(images) == 1 else f"grid_{idx}.jpg")

            Image.open(shot.path).convert("RGB").save(out, "JPEG", quality=88, optimize=True)

            outs.append(str(out))

        stamps = [round(f.timestamp_sec, 1) for f in result.frames]

        size = sum(Path(p).stat().st_size for p in outs) // 1024

        logger.info(

            f"[grid] 网格图好了：{len(outs)} 张，共 {len(stamps)} 格 "

            f"(按{('变化' if str(sampling).lower() != 'interval' else '时间')}选帧)，{size}KB，"

            f"{stamps[:12]}{'…' if len(stamps) > 12 else ''}"

        )

        return outs

    except Exception as exc:  # noqa: BLE001

        logger.warning(f"[grid] 九宫格没成：{type(exc).__name__}: {exc}")

        return []

