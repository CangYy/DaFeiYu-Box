"""视频库：B 站看过的视频统一存到一处（bili 插件、browse 插件共用）。

目录结构（每条一个文件夹，名字是 BV 号）：
    <keep_dir>/<BV>/video.mp4
    <keep_dir>/<BV>/summary.json
    <keep_dir>/<BV>/frames/frame_1.jpg …
    <keep_dir>/index.json     —— 给程序读的总表
    <keep_dir>/INDEX.md       —— 给人看的总表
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

import datetime as dt
import json
import os
import shutil
import subprocess
from pathlib import Path

KEEP_DEFAULT = str(_dfy_box_runtime().plugin_data_dir() / "dafeiyu_browse/kept")


def root_of(keep_dir: str = "") -> Path:
    return Path(str(keep_dir or KEEP_DEFAULT))


def read_rows(keep_dir: str = "") -> list[dict]:
    root = root_of(keep_dir)
    rows = []
    for one in root.glob("*/summary.json"):
        try:
            rows.append(json.loads(one.read_text(encoding="utf-8")))
        except Exception:  # noqa: BLE001
            continue
    rows.sort(key=lambda r: str(r.get("saved_at") or ""), reverse=True)
    return rows


def rebuild_index(keep_dir: str = "") -> int:
    """重写总表，返回条数。"""
    root = root_of(keep_dir)
    rows = read_rows(keep_dir)
    try:
        root.mkdir(parents=True, exist_ok=True)
        (root / "index.json").write_text(
            json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        lines = ["# 视频库", "", f"共 {len(rows)} 条（新的在上面）", ""]
        for r in rows:
            mark = "已发" if r.get("shared") else ("看过" if not r.get("shared") else "")
            lines.append(
                f"- **{r.get('title') or '?'}** · {r.get('bvid')} · "
                f"看完 {r.get('int')}/10 · {mark} · {str(r.get('saved_at') or '')[:16]}"
            )
            hook = (r.get("hook") or "").strip()
            if hook:
                lines.append(f"  - {hook}")
        (root / "INDEX.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass
    return len(rows)


def _to_mp4(src: str, dst: Path, ffmpeg: str = "") -> bool:
    """把下下来的东西弄成 video.mp4（m4s 就原地转封装，不重编码）。"""
    if not src or not Path(src).exists():
        return False
    if dst.exists():
        return True
    try:
        if str(src).lower().endswith(".mp4"):
            shutil.copy2(src, dst)
            return True
        exe = ffmpeg or "ffmpeg"
        tmp = str(dst) + ".part.mp4"
        run = subprocess.run(
            [exe, "-y", "-loglevel", "error", "-i", str(src), "-c", "copy", tmp],
            capture_output=True, timeout=600,
        )
        if run.returncode == 0 and Path(tmp).exists() and Path(tmp).stat().st_size > 1024:
            os.replace(tmp, dst)
            return True
        for p in (tmp,):
            try:
                os.remove(p)
            except OSError:
                pass
    except Exception:  # noqa: BLE001
        pass
    return False


def save(
    keep_dir: str,
    ident: str,
    info: dict,
    frames: list[str] | None = None,
    mosaics: list[str] | None = None,
    *,
    media: str = "",
    ffmpeg: str = "",
    source: str = "asked",
) -> str:
    """把一条视频存进库，返回它的目录。失败抛异常，调用方自己兜。"""
    import re as _re

    safe_ident = str(ident or "").strip()
    if not _re.fullmatch(r"[A-Za-z0-9_-]{2,48}", safe_ident):
        raise ValueError(f"非法视频标识：{ident!r}")
    root = root_of(keep_dir)
    one = root / safe_ident
    # 这是覆盖写入：本次重新分析成功后，旧视频和旧帧不能残留到新记录里。
    frames_dir = one / "frames"
    if frames_dir.exists():
        shutil.rmtree(frames_dir, ignore_errors=True)
    mosaics_dir = one / "mosaics"
    if mosaics_dir.exists():
        shutil.rmtree(mosaics_dir, ignore_errors=True)
    old_video = one / "video.mp4"
    if old_video.exists():
        old_video.unlink()
    (one / "frames").mkdir(parents=True, exist_ok=True)

    if media:
        _to_mp4(media, one / "video.mp4", ffmpeg)

    saved = []
    for i, f in enumerate(frames or [], start=1):
        try:
            if f and Path(str(f)).exists():
                dst = one / "frames" / f"frame_{i}.jpg"
                shutil.copy2(str(f), str(dst))
                saved.append(dst.name)
        except OSError:
            continue

    saved_mosaics = []
    if mosaics:
        mosaics_dir.mkdir(parents=True, exist_ok=True)
        for i, f in enumerate(mosaics, start=1):
            try:
                if f and Path(str(f)).exists():
                    dst = mosaics_dir / f"grid_{i}.jpg"
                    shutil.copy2(str(f), str(dst))
                    saved_mosaics.append(dst.name)
            except OSError:
                continue

    row = {
        "bvid": ident,
        "title": info.get("title") or "",
        "owner": info.get("owner") or "",
        "duration": info.get("duration") or 0,
        "view": info.get("view") or 0,
        "desc": (info.get("desc") or "")[:400],
        "int": info.get("int"),
        "hook": info.get("hook") or "",
        "comment": info.get("comment") or "",
        "text": info.get("text") or "",
        "how": info.get("how") or "",
        "cover": info.get("cover") or "",
        "cover_score": info.get("cover_score"),
        "shared": bool(info.get("shared", False)),
        "shared_at": info.get("shared_at") or "",
        "saved_at": dt.datetime.now().isoformat(timespec="seconds"),
        "source": source,
        "source_url": str(info.get("source_url") or ""),
        "sender_id": str(info.get("sender_id") or ""),
        "sender_name": str(info.get("sender_name") or ""),
        "is_owner_sent": (
            bool(info["is_owner_sent"])
            if info.get("is_owner_sent") is not None
            else None
        ),
        "frames": saved,
        "mosaics": saved_mosaics,
        "is_mosaic": bool(saved_mosaics),
        "mosaic_count": len(saved_mosaics),
        "mosaic_layout": str(info.get("mosaic_layout") or ""),
        "mosaic_columns": int(info.get("mosaic_columns") or 0),
        "mosaic_rows": int(info.get("mosaic_rows") or 0),
        "sampled_frame_count": int(info.get("sampled_frame_count") or 0),
        "has_video": (one / "video.mp4").exists(),
    }
    (one / "summary.json").write_text(
        json.dumps(row, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    rebuild_index(keep_dir)
    try:
        sweep_videos(keep_dir, days=30)
    except Exception:  # noqa: BLE001
        pass
    return str(one)


def sweep_videos(keep_dir: str = "", days: int = 30) -> int:
    """超过 days 天的 mp4 删掉（summary 和帧一直留着，照样能聊）。返回删了几个。"""
    root = root_of(keep_dir)
    if not root.exists():
        return 0
    cutoff = dt.datetime.now() - dt.timedelta(days=max(0, int(days)))
    gone = 0
    for one in root.glob("*/summary.json"):
        try:
            row = json.loads(one.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        if str(row.get("saved_at") or "") >= cutoff.isoformat(timespec="seconds"):
            continue
        mp4 = one.parent / "video.mp4"
        if not mp4.exists():
            continue
        try:
            mp4.unlink()
            gone += 1
        except OSError:
            continue
        row["has_video"] = False
        row["video_removed_at"] = dt.datetime.now().isoformat(timespec="seconds")
        try:
            one.write_text(json.dumps(row, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass
    if gone:
        rebuild_index(keep_dir)
    return gone
