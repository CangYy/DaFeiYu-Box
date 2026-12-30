"""任意宫格（4x4、5x5…）：自己按「画面变化」挑帧，再用 PIL 拼成一张。

vision 插件每张最多 9 格，16 帧会拆成 9+7 两张；想要 16 格一张就走这里。
挑帧逻辑和 grid.py 的 _scene_first 一致：时间轴切段，每段取变化最大的那一帧。
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont

_PROBE_W, _PROBE_H = 160, 90  # 变化分用的缩略尺寸（固定，只为算差值）
_SAMPLE_FPS = 2.0


def _duration(media: str) -> float:
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", media],
            capture_output=True, text=True, timeout=30,
        )
        return max(0.0, float((out.stdout or "0").strip() or 0))
    except Exception:  # noqa: BLE001
        return 0.0


def _scores(media: str) -> tuple[np.ndarray, float]:
    """每 1/_SAMPLE_FPS 秒算一个「跟上一帧差多少」，返回 (分数数组, 帧率)。"""
    cmd = [
        "ffmpeg", "-v", "error", "-i", media,
        "-vf", f"fps={_SAMPLE_FPS},scale={_PROBE_W}:{_PROBE_H}",
        "-pix_fmt", "gray", "-f", "rawvideo", "-",
    ]
    import threading as _threading
    import time as _time

    size = _PROBE_W * _PROBE_H
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

    def _kill_on_timeout() -> None:
        try:
            proc.kill()
        except Exception:  # noqa: BLE001
            pass

    watchdog = _threading.Timer(120.0, _kill_on_timeout)
    watchdog.daemon = True
    watchdog.start()
    prev = None
    out = []
    bright = []
    deadline = _time.monotonic() + 120.0
    try:
        while _time.monotonic() < deadline:
            buf = proc.stdout.read(size)
            if not buf or len(buf) < size:
                break
            cur = np.frombuffer(buf, dtype=np.uint8).astype(np.int16)
            out.append(0.0 if prev is None else float(np.abs(cur - prev).mean()))
            bright.append(float(cur.mean()))
            prev = cur
    finally:
        watchdog.cancel()
        try:
            proc.kill()
        except Exception:  # noqa: BLE001
            pass
        try:
            proc.wait(timeout=5)
        except Exception:  # noqa: BLE001
            pass
        if proc.stdout is not None:
            try:
                proc.stdout.close()
            except Exception:  # noqa: BLE001
                pass
    _scores.brightness = np.array(bright, dtype=np.float32)
    return np.array(out, dtype=np.float32), _SAMPLE_FPS


def _size(media: str) -> tuple[int, int]:
    """返回视频画面宽高；读不到就当横屏 16:9。"""
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=width,height", "-of", "csv=p=0", media],
            capture_output=True, text=True, timeout=30,
        ).stdout.strip().splitlines()[0]
        w, h = [int(x) for x in out.replace(",", " ").split()[:2]]
        if w > 0 and h > 0:
            return w, h
    except Exception:  # noqa: BLE001
        pass
    return 16, 9


def _window_peaks(arr, fps, bright, need, lo, hi, min_gap: float = 1.2) -> list[float]:
    """在 [lo, hi] 里挑 need 个「变化最大」的时间点，彼此至少隔 min_gap 秒。"""
    i_lo = max(0, int(round(float(lo) * fps)))
    i_hi = min(arr.size - 1, int(round(float(hi) * fps)))
    if i_hi <= i_lo or need <= 0:
        return []
    sub = arr[i_lo:i_hi + 1]
    peaks: list[float] = []
    for pos in np.argsort(-sub):
        idx = i_lo + int(pos)
        t = idx / float(fps)
        if bright is not None and bright.size == arr.size and float(bright[idx]) < 22.0:
            continue  # 转场/暗场不算"值得看的变化"
        if any(abs(t - p) < min_gap for p in peaks):
            continue
        peaks.append(t)
        if len(peaks) >= need:
            break
    return peaks


def _midpoint_times(arr, fps, bright, want, lo, hi) -> list[float]:
    """开头帧 + (want-1) 个变化最大的帧 + 结尾帧 → 相邻两帧取中点 → want 帧。

    为什么取中点：变化最大的那几帧常常正好是"动作刚开始/转场"的一瞬，模糊且和邻帧重复；
    取相邻锚点的中点，得到的是"变化落定之后"的画面，一格一景，重复更少。
    """
    want = max(1, int(want))
    if want == 1:
        return [(float(lo) + float(hi)) / 2.0]
    peaks = _window_peaks(arr, fps, bright, want - 1, lo, hi)
    anchors = sorted({round(float(lo), 2), round(float(hi), 2), *peaks})
    # 变化点不够（片子太短/太静）就补：每次在最长的空档里插一个锚点
    while len(anchors) < want + 1:
        gaps = [(anchors[i + 1] - anchors[i], i) for i in range(len(anchors) - 1)]
        if not gaps:
            break
        _, i = max(gaps)
        mid = round((anchors[i] + anchors[i + 1]) / 2.0, 2)
        if mid in anchors:
            break
        anchors.insert(i + 1, mid)
    return [round((a + b) / 2.0, 2) for a, b in zip(anchors, anchors[1:])][:want]


def pick_times(
    media: str,
    want: int,
    duration: float = 0.0,
    *,
    mode: str = "midpoint",
    window: tuple[float, float] | None = None,
) -> list[float]:
    """挑 want 个时间点。

    mode="midpoint"（默认）：开头帧 + (want-1) 个变化最大的帧 + 结尾帧当锚点，
        相邻两个锚点取中点 → want 帧。
    mode="scene"：把整段等分 want-1 段，每段取变化最大的一帧（旧行为）。
    mode="interval"：均匀铺满，完全不看画面。
    window=(t0, t1)：只在这一段里挑（多张拼图时，每张管自己那段时间）。
    """
    dur = float(duration or 0) or _duration(media)
    mode = str(mode or "midpoint").lower()
    if window:
        lo, hi = max(0.0, float(window[0])), min(dur, float(window[1]))
        if hi <= lo:
            lo, hi = 0.0, dur
    else:
        lo, hi = 0.0, dur

    arr, fps = _scores(media)
    if arr.size < 2:
        step = (hi - lo) / max(1, want - 1)
        return [round(lo + i * step, 2) for i in range(max(1, int(want)))]
    bright = getattr(_scores, "brightness", None)

    if mode == "interval":
        step = (hi - lo) / max(1, int(want) - 1)
        return [round(lo + i * step, 2) for i in range(max(1, int(want)))]

    if mode == "midpoint":
        return [
            min(t, max(0.0, dur - 0.1))
            for t in _midpoint_times(arr, fps, bright, want, lo, hi)
        ]

    # mode == "scene"：旧行为（分段里取变化最大）
    segments = max(1, int(want) - 1)
    picks = [round(lo, 2)]
    for i in range(segments):
        start = lo + (hi - lo) * i / segments
        end = lo + (hi - lo) * (i + 1) / segments
        best = _window_peaks(arr, fps, bright, 1, start, end, min_gap=0.0)
        picks.append(round(best[0], 2) if best else round((start + end) / 2.0, 2))
    # 去重、保序
    seen, out = set(), []
    for t in picks:
        key = round(t, 1)
        if key in seen:
            continue
        seen.add(key)
        out.append(min(t, max(0.0, dur - 0.1)))
    return out


def _grab(media: str, t: float, out: Path, width: int) -> bool:
    cmd = [
        "ffmpeg", "-v", "error", "-y", "-ss", f"{t:.3f}", "-i", media,
        "-frames:v", "1", "-vf", f"scale={width}:-2", "-q:v", "3", str(out),
    ]
    try:
        return subprocess.run(cmd, timeout=60).returncode == 0 and out.exists()
    except Exception:  # noqa: BLE001
        return False


def make_tiled(
    media: str,
    work: str | Path,
    cols: int = 4,
    rows: int = 4,
    *,
    cell_width: int = 480,
    duration: float = 0.0,
    frames: int = 0,
    max_side: int = 2000,
    sampling: str = "midpoint",
) -> list[str]:
    """按 cols×rows 拼图，返回 jpg 路径列表（帧多了会自动拆成多张）。

    frames<=0 就是一张满格；frames>一张的量就按每张 cols*rows 拆开，
    每张只管自己那段时间（window），这样"开头帧/结尾帧"是这一页的首尾，
    而不是全片的首尾。
    """
    work = Path(work)
    work.mkdir(parents=True, exist_ok=True)
    per_sheet = int(cols) * int(rows)
    want = int(frames or 0) or per_sheet
    dur = float(duration or 0) or _duration(str(media))

    counts: list[int] = []
    left = want
    while left > 0:
        counts.append(min(per_sheet, left))
        left -= per_sheet
    # 最后一张只剩一两格太浪费，干脆补齐成整张（每张都满格、页界也齐）；
    # 但尾巴还有三格以上就别丢——1 帧/秒时丢掉的就是片尾那几秒画面。
    if len(counts) > 1 and counts[-1] < per_sheet and counts[-1] < max(3, per_sheet // 3):
        want -= counts.pop()
        want = max(per_sheet, want)
        counts = [per_sheet] * (want // per_sheet)
    times: list[float] = []
    for i, cnt in enumerate(counts):
        if len(counts) == 1:
            win = None
        else:
            win = (dur * i / len(counts), dur * (i + 1) / len(counts))
        times.extend(pick_times(str(media), cnt, dur, mode=sampling, window=win))
    if not times:
        return []

    # 先按「整张不超过 max_side×max_side」算出格子尺寸，再按这个尺寸抽帧
    bar = 22
    gap = 4
    vw, vh = _size(str(media))
    ratio = float(vh) / max(1, vw)
    cw = min(
        int(cell_width),
        int((max_side - (cols + 1) * gap) / max(1, cols)),
        int(((max_side - (rows + 1) * gap) / max(1, rows) - bar) / max(0.01, ratio)),
    )
    cell_width = max(160, cw)
    cell_h = max(90, int(round(cell_width * ratio)))

    shots: list[tuple[float, Path]] = []
    tmp = work / "tiles"
    tmp.mkdir(parents=True, exist_ok=True)
    for i, t in enumerate(times):
        f = tmp / f"t_{i:02d}.jpg"
        if _grab(str(media), t, f, int(cell_width)):
            shots.append((t, f))
    if not shots:
        return []
    sheet_w = cols * cell_width + (cols + 1) * gap
    sheet_h = rows * (cell_h + bar) + (rows + 1) * gap
    try:
        font = ImageFont.truetype("C:/Windows/Fonts/consola.ttf", 15)
    except Exception:  # noqa: BLE001
        font = ImageFont.load_default()

    outs: list[str] = []
    for page in range(0, len(shots), per_sheet):
        chunk = shots[page:page + per_sheet]
        if not chunk:
            continue
        sheet = Image.new("RGB", (sheet_w, sheet_h), (18, 18, 22))
        draw = ImageDraw.Draw(sheet)
        for idx, (t, f) in enumerate(chunk):
            r, c = divmod(idx, cols)
            if r >= rows:
                break
            x = gap + c * (cell_width + gap)
            y = gap + r * (cell_h + bar + gap)
            draw.rectangle([x, y, x + cell_width, y + bar], fill=(30, 30, 36))
            draw.text((x + 6, y + 3), f"#{page + idx + 1:03d} | {t:0.1f}s", fill=(230, 230, 235), font=font)
            try:
                with Image.open(f) as im:
                    im = im.convert("RGB")
                    if im.height != cell_h:
                        im = im.resize((cell_width, cell_h), Image.LANCZOS)
                    sheet.paste(im, (x, y + bar))
            except Exception:  # noqa: BLE001
                continue
        # 最后一张可能没排满，把下面的黑边裁掉（不然黑块也占看图 token）
        used_rows = max(1, (len(chunk) + cols - 1) // cols)
        if used_rows < rows:
            cut_h = gap + used_rows * (cell_h + bar + gap)
            sheet = sheet.crop((0, 0, sheet.width, min(sheet.height, cut_h)))
        name = "tile.jpg" if len(shots) <= per_sheet else f"tile_{len(outs) + 1}.jpg"
        out = work / name
        sheet.save(out, "JPEG", quality=88, optimize=True)
        outs.append(str(out))
    return outs
