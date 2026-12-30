"""Fused V3 live data views: Fish Heart, Growth, Memory CRUD, Chat Archive, Videos, Playbooks, GPU, Billing, Logs, Model Probe, and One-Click Google Drive Backup."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import time
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx

from .health import read_usage_summary
from .ssot.manager import SSOTManager
from .ssot.paths import BoxPaths
from .ssot.schema import EcosystemConfig

_SUBPROC_FLAGS = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


def _read_json_file(path: Path, default: Any = None) -> Any:
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8-sig", errors="replace"))
    except Exception:
        return default


def _atomic_write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(str(tmp), str(path))


def _resolve_fish_heart_dir(paths: BoxPaths) -> Path:
    ud = paths.db_dir / "fish_heart"
    if ud.is_dir() and any(ud.glob("*.json")):
        return ud
    rt = paths.astrbot_data / "plugin_data" / "astrbot_plugin_fish_heart"
    if rt.is_dir():
        return rt
    ud.mkdir(parents=True, exist_ok=True)
    return ud


def _resolve_db_file(paths: BoxPaths, filename: str, plugin_sub: str = "") -> Path | None:
    cands = [paths.db_dir / filename]
    if plugin_sub:
        cands.append(paths.astrbot_data / "plugin_data" / plugin_sub / filename)
    else:
        cands.append(paths.astrbot_data / filename)
    for p in cands:
        if p.is_file():
            return p
    return None


# ==================== 1. FISH HEART & GROWTH ====================

def read_heart_view(paths: BoxPaths) -> dict[str, Any]:
    fdir = _resolve_fish_heart_dir(paths)
    state = _read_json_file(fdir / "state.json", {}) or {}
    threads = _read_json_file(fdir / "threads.json", [])
    if not isinstance(threads, list):
        threads = []
    life = _read_json_file(fdir / "life.json", {}) or {}
    yearning = _read_json_file(fdir / "yearning.json", {}) or {}
    drives = state.get("drives") if isinstance(state.get("drives"), dict) else {}
    quiet_until = state.get("owner_quiet_until") or state.get("quiet_until")
    quiet_reason = state.get("owner_quiet_reason") or state.get("quiet_reason") or ""
    raw_unanswered = state.get("unanswered")
    if isinstance(raw_unanswered, list):
        anti_spam = max(len(raw_unanswered), int(state.get("silent_streak") or 0))
    elif isinstance(raw_unanswered, (int, float)):
        anti_spam = int(raw_unanswered)
    else:
        anti_spam = int(state.get("silent_streak") or state.get("proactive_unanswered") or state.get("unanswered_streak") or 0)
    return {
        "source_dir": str(fdir),
        "available": bool(state),
        "mode": state.get("mode", "daily"),
        "mood": state.get("mood") or state.get("mode", "calm"),
        "drives": drives,
        "expectation": state.get("expectation", 0),
        "blame_pressure": state.get("blame_pressure", 0),
        "quiet_until": quiet_until,
        "quiet_reason": quiet_reason,
        "anti_spam_streak": anti_spam,
        "thoughts": (state.get("thoughts") or [])[-8:] if isinstance(state.get("thoughts"), list) else [],
        "threads": threads,
        "life": life.get("current") if isinstance(life, dict) else {},
        "life_history": (life.get("history") or [])[-7:] if isinstance(life, dict) else [],
        "yearning": {
            "weight": yearning.get("weight", 0),
            "last_ts": yearning.get("last_ts"),
            "recent_events": (yearning.get("events") or [])[-10:] if isinstance(yearning.get("events"), list) else [],
        },
    }


def apply_heart_action(paths: BoxPaths, action: str, payload: dict[str, Any]) -> dict[str, Any]:
    fdir = _resolve_fish_heart_dir(paths)
    state_p = fdir / "state.json"
    threads_p = fdir / "threads.json"

    if action == "calm":
        st = _read_json_file(state_p, {}) or {}
        st["mode"] = "daily"
        st["blame_pressure"] = 0.0
        drives = st.get("drives") if isinstance(st.get("drives"), dict) else {}
        if "stress" in drives:
            drives["stress"] = min(float(drives.get("stress", 20)), 25.0)
        st["drives"] = drives
        _atomic_write_json(state_p, st)
        return {"ok": True, "action": action, "heart": read_heart_view(paths)}

    if action == "reset_anti_spam":
        st = _read_json_file(state_p, {}) or {}
        st["unanswered"] = [] if isinstance(st.get("unanswered"), list) else 0
        st["silent_streak"] = 0
        st["proactive_unanswered"] = 0
        st["unanswered_streak"] = 0
        st["owner_quiet_until"] = 0
        st["owner_quiet_reason"] = ""
        st["quiet_until"] = None
        st["quiet_reason"] = ""
        _atomic_write_json(state_p, st)
        return {"ok": True, "action": action, "heart": read_heart_view(paths)}

    if action == "set_quiet":
        minutes = max(5, min(int(payload.get("minutes") or 60), 720))
        reason = str(payload.get("reason") or "手动留白").strip()[:24]
        now_ts = time.time()
        until_ts = now_ts + minutes * 60
        st = _read_json_file(state_p, {}) or {}
        st["owner_quiet_until"] = until_ts
        st["owner_quiet_reason"] = reason
        st["owner_quiet_set_ts"] = now_ts
        st["quiet_until"] = until_ts
        st["quiet_reason"] = reason
        _atomic_write_json(state_p, st)
        return {"ok": True, "action": action, "minutes": minutes, "heart": read_heart_view(paths)}

    if action == "clear_quiet":
        st = _read_json_file(state_p, {}) or {}
        st["owner_quiet_until"] = 0
        st["owner_quiet_reason"] = ""
        st["quiet_until"] = None
        st["quiet_reason"] = ""
        _atomic_write_json(state_p, st)
        return {"ok": True, "action": action, "heart": read_heart_view(paths)}

    if action == "delete_thread":
        idx = int(payload.get("index", -1))
        threads = _read_json_file(threads_p, [])
        if not isinstance(threads, list) or idx < 0 or idx >= len(threads):
            raise ValueError("Invalid thread index")
        removed = threads.pop(idx)
        _atomic_write_json(threads_p, threads)
        return {"ok": True, "action": action, "removed": removed, "heart": read_heart_view(paths)}

    if action == "add_thread":
        text = str(payload.get("text") or "").strip()
        kind = str(payload.get("kind") or "promise").strip()
        if not text:
            raise ValueError("Thread text cannot be empty")
        threads = _read_json_file(threads_p, [])
        if not isinstance(threads, list):
            threads = []
        threads.append({"kind": kind, "text": text, "created_at": datetime.now().isoformat(timespec="seconds"), "mentions": 0})
        _atomic_write_json(threads_p, threads)
        return {"ok": True, "action": action, "heart": read_heart_view(paths)}

    raise ValueError(f"Unknown heart action: {action}")


def read_growth_view(paths: BoxPaths) -> dict[str, Any]:
    fdir = _resolve_fish_heart_dir(paths)
    gs = _read_json_file(fdir / "growth_state.json", {}) or {}
    hist_p = fdir / "growth_history.jsonl"
    history: list[dict[str, Any]] = []
    if hist_p.is_file():
        lines = hist_p.read_text(encoding="utf-8", errors="replace").splitlines()[-30:]
        for idx, ln in enumerate(reversed(lines)):
            if not ln.strip():
                continue
            try:
                rec = json.loads(ln)
                history.append({"index": idx, "ts": rec.get("ts") or rec.get("updated_at") or "", "reason": rec.get("reason", "snapshot"), "preview": str(rec)[:120]})
            except Exception:
                continue
    return {
        "available": bool(gs),
        "updated_at": gs.get("updated_at", ""),
        "last_observe_day": gs.get("last_observe_day", ""),
        "last_settle_day": gs.get("last_settle_day", ""),
        "settled": gs.get("settled") or {},
        "candidates": gs.get("candidates") or [],
        "archived": gs.get("archived") or [],
        "history": history,
    }


def apply_growth_action(paths: BoxPaths, action: str, payload: dict[str, Any]) -> dict[str, Any]:
    fdir = _resolve_fish_heart_dir(paths)
    gs_p = fdir / "growth_state.json"
    hist_p = fdir / "growth_history.jsonl"
    gs = _read_json_file(gs_p, {}) or {}

    if action == "delete_item":
        bucket = str(payload.get("bucket") or "")
        idx = int(payload.get("index", -1))
        settled = gs.get("settled")
        if isinstance(settled, dict) and bucket in settled and isinstance(settled[bucket], list):
            arr = settled[bucket]
            if idx < 0 or idx >= len(arr):
                raise ValueError("Invalid item index")
            # Append pre-edit backup line to growth_history.jsonl
            hist_p.parent.mkdir(parents=True, exist_ok=True)
            with hist_p.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"ts": datetime.now().isoformat(timespec="seconds"), "reason": f"before-del-{bucket}", "state": gs}, ensure_ascii=False) + "\n")
            removed = arr.pop(idx)
            gs["updated_at"] = datetime.now().isoformat(timespec="seconds")
            _atomic_write_json(gs_p, gs)
            return {"ok": True, "removed": removed, "growth": read_growth_view(paths)}
        raise ValueError(f"Unknown growth bucket: {bucket}")

    if action == "rollback":
        rev_idx = int(payload.get("index", -1))
        if not hist_p.is_file():
            raise FileNotFoundError("growth_history.jsonl not found")
        lines = [ln for ln in hist_p.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()][-30:]
        ordered = list(reversed(lines))
        if rev_idx < 0 or rev_idx >= len(ordered):
            raise ValueError("Invalid history index")
        rec = json.loads(ordered[rev_idx])
        target_state = rec.get("state") if isinstance(rec.get("state"), dict) else rec
        if not isinstance(target_state, dict) or "settled" not in target_state:
            raise ValueError("History record does not contain a restorable growth state")
        _atomic_write_json(gs_p, target_state)
        return {"ok": True, "growth": read_growth_view(paths)}

    raise ValueError(f"Unknown growth action: {action}")


# ==================== 2. LIVINGMEMORY CRUD & CHAT ARCHIVE ====================

def _backup_sqlite_before_mutate(db_path: Path, backup_dir: Path) -> Path:
    backup_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    dst = backup_dir / f"{db_path.stem}-{ts}.db"
    src = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)
    out = sqlite3.connect(str(dst), timeout=10)
    try:
        src.backup(out, pages=256)
    finally:
        out.close()
        src.close()
    return dst


def list_memory_items(paths: BoxPaths, query: str = "", limit: int = 50, offset: int = 0) -> dict[str, Any]:
    db_p = _resolve_db_file(paths, "livingmemory.db", "astrbot_plugin_livingmemory")
    if not db_p:
        return {"available": False, "total": 0, "items": []}
    conn = sqlite3.connect(db_p.resolve().as_uri() + "?mode=ro", uri=True, timeout=8)
    try:
        cur = conn.cursor()
        cols = [r[1] for r in cur.execute("PRAGMA table_info(documents)").fetchall()]
        if not cols:
            return {"available": False, "total": 0, "items": []}
        text_col = next((c for c in ("text", "content", "summary") if c in cols), cols[1] if len(cols) > 1 else cols[0])
        id_col = "doc_id" if "doc_id" in cols else "id"
        has_meta = "metadata" in cols
        has_created = "created_at" in cols

        q = (query or "").strip()
        where = f'WHERE "{text_col}" LIKE ?' if q else ""
        params = [f"%{q}%"] if q else []

        total = cur.execute(f"SELECT COUNT(*) FROM documents {where}", params).fetchone()[0]
        sel_cols = f'"{id_col}", "{text_col}", ' + ('"metadata"' if has_meta else "''") + ", " + ('"created_at"' if has_created else "''")
        lim = max(1, min(limit, 200))
        off = max(0, offset)
        rows = cur.execute(
            f"SELECT {sel_cols} FROM documents {where} ORDER BY rowid DESC LIMIT ? OFFSET ?",
            (*params, lim, off),
        ).fetchall()

        items = []
        for rid, txt, meta_raw, ctime in rows:
            meta = {}
            if meta_raw:
                try:
                    meta = json.loads(meta_raw) if isinstance(meta_raw, str) else meta_raw
                except Exception:
                    meta = {}
            items.append({
                "id": str(rid),
                "text": str(txt or ""),
                "created_at": str(ctime or ""),
                "importance": meta.get("importance"),
                "sentiment": meta.get("sentiment", ""),
                "topics": meta.get("topics") or [],
                "key_facts": meta.get("key_facts") or [],
                "arousal": meta.get("arousal"),
            })
        return {"available": True, "db_path": str(db_p), "total": total, "limit": lim, "offset": off, "items": items}
    finally:
        conn.close()


def update_memory_item(paths: BoxPaths, doc_id: str, new_text: str, importance: float | None = None) -> dict[str, Any]:
    db_p = _resolve_db_file(paths, "livingmemory.db", "astrbot_plugin_livingmemory")
    if not db_p:
        raise FileNotFoundError("livingmemory.db not found")
    bak = _backup_sqlite_before_mutate(db_p, paths.backups_dir / "memory-edits")
    conn = sqlite3.connect(str(db_p), timeout=10)
    try:
        cur = conn.cursor()
        cols = [r[1] for r in cur.execute("PRAGMA table_info(documents)").fetchall()]
        text_col = next((c for c in ("text", "content", "summary") if c in cols), "text")
        id_col = "doc_id" if "doc_id" in cols else "id"
        row = cur.execute(f'SELECT metadata FROM documents WHERE "{id_col}"=?', (doc_id,)).fetchone() if "metadata" in cols else None
        if importance is not None and row is not None:
            meta = {}
            try:
                meta = json.loads(row[0]) if row[0] else {}
            except Exception:
                meta = {}
            meta["importance"] = max(0.0, min(1.0, float(importance)))
            if "updated_at" in cols:
                cur.execute(
                    f'UPDATE documents SET "{text_col}"=?, metadata=?, updated_at=? WHERE "{id_col}"=?',
                    (new_text, json.dumps(meta, ensure_ascii=False), datetime.now().isoformat(timespec="seconds"), doc_id),
                )
            else:
                cur.execute(
                    f'UPDATE documents SET "{text_col}"=?, metadata=? WHERE "{id_col}"=?',
                    (new_text, json.dumps(meta, ensure_ascii=False), doc_id),
                )
        else:
            cur.execute(f'UPDATE documents SET "{text_col}"=? WHERE "{id_col}"=?', (new_text, doc_id))
        if cur.rowcount == 0:
            raise KeyError(f"Memory item not found: {doc_id}")
        conn.commit()
        return {"ok": True, "id": doc_id, "backup": str(bak)}
    finally:
        conn.close()


def delete_memory_item(paths: BoxPaths, doc_id: str) -> dict[str, Any]:
    db_p = _resolve_db_file(paths, "livingmemory.db", "astrbot_plugin_livingmemory")
    if not db_p:
        raise FileNotFoundError("livingmemory.db not found")
    bak = _backup_sqlite_before_mutate(db_p, paths.backups_dir / "memory-edits")
    conn = sqlite3.connect(str(db_p), timeout=10)
    try:
        cur = conn.cursor()
        cols = [r[1] for r in cur.execute("PRAGMA table_info(documents)").fetchall()]
        id_col = "doc_id" if "doc_id" in cols else "id"
        cur.execute(f'DELETE FROM documents WHERE "{id_col}"=?', (doc_id,))
        if cur.rowcount == 0:
            raise KeyError(f"Memory item not found: {doc_id}")
        conn.commit()
        return {"ok": True, "deleted": doc_id, "backup": str(bak)}
    finally:
        conn.close()


def search_chat_archive(paths: BoxPaths, query: str = "", limit: int = 50, offset: int = 0) -> dict[str, Any]:
    db_p = _resolve_db_file(paths, "chat_archive.db")
    if not db_p:
        return {"available": False, "total": 0, "limit": limit, "offset": offset, "items": []}
    conn = sqlite3.connect(db_p.resolve().as_uri() + "?mode=ro", uri=True, timeout=8)
    try:
        cur = conn.cursor()
        cols = [r[1] for r in cur.execute("PRAGMA table_info(chat_messages)").fetchall()]
        text_col = next((c for c in ("content", "text", "message") if c in cols), "content")
        ts_col = next((c for c in ("ts", "created_at", "timestamp") if c in cols), "ts")
        role_col = next((c for c in ("role", "direction", "sender_name") if c in cols), cols[1])

        q = (query or "").strip()
        where = f'WHERE "{text_col}" LIKE ?' if q else ""
        params = [f"%{q}%"] if q else []
        lim = max(1, min(limit, 200))
        off = max(0, offset)
        total = cur.execute(f"SELECT COUNT(*) FROM chat_messages {where}", params).fetchone()[0]
        rows = cur.execute(
            f'SELECT "{ts_col}", "{role_col}", "{text_col}" FROM chat_messages {where} ORDER BY rowid DESC LIMIT ? OFFSET ?',
            (*params, lim, off),
        ).fetchall()
        items = [{"ts": str(r[0] or ""), "role": str(r[1] or ""), "text": str(r[2] or "")} for r in rows]
        return {"available": True, "total": total, "limit": lim, "offset": off, "items": items}
    finally:
        conn.close()


# ==================== 3. VIDEO GALLERY & PLAYBOOKS ====================

def _resolve_video_library_dir(paths: BoxPaths, cfg: EcosystemConfig) -> Path | None:
    if cfg.hub.video_library_dir:
        p = Path(cfg.hub.video_library_dir)
        if p.is_dir():
            return p
    cand = paths.astrbot_data / "plugin_data" / "dafeiyu_browse" / "kept"
    return cand if cand.is_dir() else None


def list_videos(paths: BoxPaths, cfg: EcosystemConfig, limit: int = 60) -> dict[str, Any]:
    vdir = _resolve_video_library_dir(paths, cfg)
    if not vdir:
        return {"available": False, "total": 0, "items": []}
    items = []
    for sub in sorted([d for d in vdir.iterdir() if d.is_dir()], key=lambda x: x.stat().st_mtime, reverse=True)[:limit]:
        summary = _read_json_file(sub / "summary.json", {}) or {}
        sheets = sorted([f.name for f in sub.glob("*.png")] + [f.name for f in sub.glob("*.jpg")])
        frames_dir = sub / "frames"
        if frames_dir.is_dir() and not sheets:
            sheets = sorted([f"frames/{f.name}" for f in frames_dir.glob("*.jpg")][:12])
        items.append({
            "id": sub.name,
            "title": str(summary.get("title") or sub.name),
            "author": str(summary.get("author") or summary.get("up_name") or ""),
            "duration": summary.get("duration") or 0,
            "source_url": str(summary.get("source_url") or summary.get("url") or ""),
            "summary": str(summary.get("summary") or summary.get("overview") or "")[:300],
            "sheets": sheets,
            "cover": sheets[0] if sheets else "",
        })
    return {"available": True, "dir": str(vdir), "total": len(items), "items": items}


def resolve_video_asset(paths: BoxPaths, cfg: EcosystemConfig, vid: str, rel_path: str) -> Path:
    vdir = _resolve_video_library_dir(paths, cfg)
    if not vdir:
        raise FileNotFoundError("Video library not configured")
    if ".." in vid or "/" in vid or "\\" in vid or ".." in rel_path:
        raise ValueError("Invalid asset path")
    target = (vdir / vid / rel_path).resolve()
    target.relative_to(vdir.resolve())  # raises ValueError if outside vdir
    if not target.is_file():
        raise FileNotFoundError("Asset not found")
    return target


def read_playbooks(paths: BoxPaths) -> dict[str, Any]:
    for cand in (
        paths.config_dir / "ui_playbooks.json",
        paths.astrbot_data / "plugin_data" / "astrbot_plugin_dafeiyu_dsh" / "ui_playbooks.json",
    ):
        if cand.is_file():
            data = _read_json_file(cand, {})
            return {"path": str(cand), "playbooks": data if isinstance(data, dict) else {}}
    return {"path": str(paths.config_dir / "ui_playbooks.json"), "playbooks": {}}


def save_playbooks(paths: BoxPaths, playbooks: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(playbooks, dict):
        raise ValueError("playbooks must be a JSON object")
    dst = paths.config_dir / "ui_playbooks.json"
    _atomic_write_json(dst, playbooks)
    rt_dst = paths.astrbot_data / "plugin_data" / "astrbot_plugin_dafeiyu_dsh" / "ui_playbooks.json"
    if rt_dst.parent.is_dir():
        _atomic_write_json(rt_dst, playbooks)
    return {"ok": True, "path": str(dst), "count": len(playbooks)}


# ==================== 4. GPU, VOICE, BILLING, LOGS, MODEL PROBE ====================

def read_gpu_and_local_models(cfg: EcosystemConfig) -> dict[str, Any]:
    gpu: dict[str, Any] = {"available": False}
    try:
        res = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,memory.used,memory.total,temperature.gpu,utilization.gpu,power.draw", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=2.5,
            creationflags=_SUBPROC_FLAGS,
        )
        if res.returncode == 0 and res.stdout.strip():
            parts = [p.strip() for p in res.stdout.strip().splitlines()[0].split(",")]
            if len(parts) >= 6:
                gpu = {
                    "available": True,
                    "name": parts[0],
                    "vram_used_mb": float(parts[1]),
                    "vram_total_mb": float(parts[2]),
                    "temp_c": float(parts[3]),
                    "util_pct": float(parts[4]),
                    "power_w": float(parts[5]) if parts[5] not in ("N/A", "[N/A]") else 0.0,
                }
    except Exception:
        pass

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    llama_running: list[Any] = []
    try:
        with opener.open("http://127.0.0.1:11434/running", timeout=0.7) as r:
            if r.status == 200:
                d = json.loads(r.read().decode("utf-8", errors="replace"))
                llama_running = d.get("running") if isinstance(d, dict) else (d if isinstance(d, list) else [])
    except Exception:
        pass

    breeze: dict[str, Any] = {"state": "disabled" if cfg.voice.mode == "disabled" else "unknown"}
    try:
        with opener.open(f"http://127.0.0.1:{cfg.voice.proxy_port}/health", timeout=0.7) as r:
            if r.status == 200:
                breeze = json.loads(r.read().decode("utf-8", errors="replace"))
    except Exception:
        pass

    return {"gpu": gpu, "llama_running": llama_running, "voice_health": breeze}


def unload_breeze_safe(cfg: EcosystemConfig) -> dict[str, Any]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(f"http://127.0.0.1:{cfg.voice.proxy_port}/breeze/unload", method="POST", data=b"{}")
    try:
        with opener.open(req, timeout=5.0) as r:
            return {"ok": True, "status": r.status, "body": r.read().decode("utf-8", errors="replace")}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def read_billing_view(paths: BoxPaths, cfg: EcosystemConfig) -> dict[str, Any]:
    usage = read_usage_summary(paths)
    balance: dict[str, Any] = {}
    cand_files = []
    if cfg.hub.balance_snapshot_file:
        cand_files.append(Path(cfg.hub.balance_snapshot_file))
    cand_files.append(paths.balance_snapshot_file)
    cand_files.append(paths.pet_data_dir / "dsh-pet" / "aliyun-coupon.json")
    for bp in cand_files:
        if bp.is_file():
            raw = _read_json_file(bp, {})
            if isinstance(raw, dict) and (raw.get("aliyun") or raw.get("ds") or raw):
                balance = {k: v for k, v in raw.items() if not any(s in k.lower() for s in ("key", "token", "cookie", "secret"))}
                break
    return {"usage": usage, "balance_snapshot": balance}


# ==================== 4B. DESKTOP PETS & 8780 BRIDGE CONTROL ====================

_DEFAULT_PET_PREFS: dict[str, dict[str, Any]] = {
    "main": {"id": "main", "name": "主桌宠", "size": 320, "sizeMode": "percent", "sizePercent": 17, "displayScaleComp": True},
    "gemini": {"id": "gemini", "name": "伴随桌宠", "size": 320, "sizeMode": "percent", "sizePercent": 16, "displayScaleComp": True},
}


def _read_pet_host_token(paths: BoxPaths) -> str:
    for cand in (
        paths.pet_data_dir / "dsh-pet" / "control-token.txt",
        paths.pet_data_dir / "dsh-pet" / "standalone-runtime.json",
        Path.home() / ".dsh" / "dsh-pet" / "control-token.txt",
        Path.home() / ".dsh" / "dsh-pet" / "standalone-runtime.json",
    ):
        if not cand.is_file():
            continue
        try:
            txt = cand.read_text(encoding="utf-8-sig", errors="replace").strip()
            if cand.suffix == ".json":
                tok = str((json.loads(txt) or {}).get("token") or "").strip()
                if tok:
                    return tok
            elif txt:
                return txt
        except Exception:
            continue
    return ""


def read_pet_status(paths: BoxPaths, cfg: EcosystemConfig) -> dict[str, Any]:
    host_port = int(cfg.modules.desktop_pet.pet_host_port)
    bridge_port = int(cfg.modules.desktop_pet.pet_bridge_port)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    prefs_path = paths.pet_data_dir / "dsh-pet" / "pet-display-prefs.json"
    prefs = _read_json_file(prefs_path, None)
    if not isinstance(prefs, dict):
        prefs = {k: dict(v) for k, v in _DEFAULT_PET_PREFS.items()}

    host_online = False
    try:
        with opener.open(f"http://127.0.0.1:{host_port}/dsh-pet-7340/pet-prefs", timeout=1.0) as r:
            if r.status == 200:
                host_online = True
                data = json.loads(r.read().decode("utf-8", errors="replace"))
                if isinstance(data.get("pets"), dict):
                    prefs = data["pets"]
    except Exception:
        pass

    bridge_online = False
    tray_voice: bool | None = None
    try:
        with opener.open(f"http://127.0.0.1:{bridge_port}/pet/tray", timeout=1.0) as r:
            if r.status == 200:
                bridge_online = True
                d = json.loads(r.read().decode("utf-8", errors="replace"))
                if isinstance(d.get("voice"), bool):
                    tray_voice = d["voice"]
    except Exception:
        pass

    return {
        "enabled": bool(cfg.modules.desktop_pet.enabled),
        "host_port": host_port,
        "bridge_port": bridge_port,
        "host_online": host_online,
        "bridge_online": bridge_online,
        "tray_voice": tray_voice,
        "pets": prefs,
    }


def apply_pet_control(paths: BoxPaths, cfg: EcosystemConfig, payload: dict[str, Any]) -> dict[str, Any]:
    action = str(payload.get("action") or "prefs").strip()
    bridge_port = int(cfg.modules.desktop_pet.pet_bridge_port)
    host_port = int(cfg.modules.desktop_pet.pet_host_port)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    if action == "set_voice":
        voice_on = bool(payload.get("voice", True))
        req = urllib.request.Request(
            f"http://127.0.0.1:{bridge_port}/pet/tray",
            data=json.dumps({"voice": voice_on}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with opener.open(req, timeout=3.0) as r:
            res = json.loads(r.read().decode("utf-8", errors="replace"))
            return {"ok": True, "action": action, "bridge": res, "status": read_pet_status(paths, cfg)}

    token = _read_pet_host_token(paths)
    headers = {"Content-Type": "application/json", "X-DSH-Pet-Confirm": "pet-control"}
    if token:
        headers["X-DSH-Pet-Token"] = token
    req = urllib.request.Request(
        f"http://127.0.0.1:{host_port}/standalone-ai/control/api/pet/control",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with opener.open(req, timeout=4.0) as r:
            upstream = json.loads(r.read().decode("utf-8", errors="replace"))
            return {"ok": True, "action": action, "upstream": upstream, "status": read_pet_status(paths, cfg)}
    except Exception as exc:
        # Fallback: persist preference locally so next pet boot picks it up
        if action == "prefs" and payload.get("target") in ("main", "gemini"):
            prefs_p = paths.pet_data_dir / "dsh-pet" / "pet-display-prefs.json"
            cur = _read_json_file(prefs_p, {k: dict(v) for k, v in _DEFAULT_PET_PREFS.items()}) or {}
            tid = str(payload["target"])
            cur[tid] = {**cur.get(tid, _DEFAULT_PET_PREFS[tid]), **{k: v for k, v in payload.items() if k in ("size", "sizeMode", "sizePercent", "displayScaleComp")}}
            _atomic_write_json(prefs_p, cur)
            return {"ok": True, "saved_offline": True, "warning": str(exc), "status": read_pet_status(paths, cfg)}
        return {"ok": False, "error": f"桌宠宿主 (:{host_port}) 未响应：{exc}", "status": read_pet_status(paths, cfg)}


def list_and_tail_logs(paths: BoxPaths, filename: str = "", lines: int = 120, query: str = "") -> dict[str, Any]:
    ldir = paths.logs_dir
    files = sorted([f.name for f in ldir.iterdir() if f.is_file() and f.suffix.lower() in (".log", ".jsonl", ".txt")]) if ldir.is_dir() else []
    content: list[str] = []
    if filename:
        if "/" in filename or "\\" in filename or ".." in filename:
            raise ValueError("Invalid log filename")
        target = ldir / filename
        if target.is_file():
            raw_bytes = target.read_bytes()
            if raw_bytes.startswith((b"\xff\xfe", b"\xfe\xff")) or b"\x00" in raw_bytes[:200]:
                text = raw_bytes.decode("utf-16", errors="replace")
            else:
                text = raw_bytes.decode("utf-8-sig", errors="replace")
            raw_lines = text.splitlines()
            q = (query or "").strip().lower()
            if q:
                raw_lines = [ln for ln in raw_lines if q in ln.lower()]
            content = raw_lines[-max(10, min(lines, 500)) :]
    return {"files": files, "selected": filename, "lines": content}


def list_voices(paths: BoxPaths) -> list[str]:
    vdir = paths.voices_dir
    if not vdir.is_dir():
        return ["default"]
    names = sorted({f.stem for f in vdir.iterdir() if f.is_file() and f.suffix.lower() in (".breeze", ".wav", ".mp3", ".flac")})
    return names or ["default"]


async def test_provider_connection(mgr: SSOTManager, provider_id: str) -> dict[str, Any]:
    cfg = mgr.load()
    prov = cfg.models.providers.get(provider_id)
    if prov is None:
        raise KeyError(f"Provider not found: {provider_id}")
    api_key = mgr.secrets.get_secret(prov.api_key_env) or mgr.secrets.get_secret("DFY_PRIMARY_API_KEY")
    if not api_key:
        return {"ok": False, "provider": provider_id, "error": f"尚未录入密钥 ({prov.api_key_env})，请先在上方密钥槽填入后重试"}
    url = prov.base_url.rstrip("/") + "/models"
    t0 = time.perf_counter()
    try:
        async with httpx.AsyncClient(timeout=12.0, trust_env=False) as client:
            r = await client.get(url, headers={"Authorization": f"Bearer {api_key}"})
            ms = round((time.perf_counter() - t0) * 1000, 1)
            if r.status_code >= 400:
                return {"ok": False, "provider": provider_id, "status_code": r.status_code, "latency_ms": ms, "error": r.text[:220]}
            data = r.json()
            models = [str(m.get("id")) for m in (data.get("data") or []) if isinstance(m, dict) and m.get("id")]
            return {"ok": True, "provider": provider_id, "latency_ms": ms, "model_count": len(models), "models": sorted(models)[:120]}
    except Exception as exc:
        return {"ok": False, "provider": provider_id, "latency_ms": round((time.perf_counter() - t0) * 1000, 1), "error": str(exc)}


# ==================== 5. ONE-CLICK GOOGLE DRIVE BACKUP ====================

def _detect_gdrive_root(cfg: EcosystemConfig) -> Path | None:
    explicit = (cfg.modules.backup.gdrive_target_dir or "").strip()
    if explicit:
        p = Path(explicit)
        return p if p.is_dir() else None
    for cand in (
        Path(r"G:\我的云端硬盘"),
        Path(r"G:\My Drive"),
        Path(r"H:\我的云端硬盘"),
        Path(r"H:\My Drive"),
    ):
        if cand.is_dir():
            return cand
    return None


def _copy_with_retry(src: Path, dst: Path, retries: int = 3) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    last_err: Exception | None = None
    for attempt in range(retries):
        try:
            tmp = dst.with_name(f"{dst.name}.{os.getpid()}.tmp")
            shutil.copy2(src, tmp)
            os.replace(str(tmp), str(dst))
            return
        except OSError as exc:
            last_err = exc
            time.sleep(0.4 * (attempt + 1))
    if last_err:
        raise last_err


def get_gdrive_backup_status(paths: BoxPaths, cfg: EcosystemConfig) -> dict[str, Any]:
    groot = _detect_gdrive_root(cfg)
    sub = (cfg.modules.backup.gdrive_subfolder or "DaFeiYu-Box-Backup").strip() or "DaFeiYu-Box-Backup"
    last = _read_json_file(paths.logs_dir / "gdrive-backup-last.json", {}) or {}
    return {
        "detected": groot is not None,
        "gdrive_root": str(groot) if groot else "",
        "subfolder": sub,
        "resolved_target": str(groot / sub) if groot else "",
        "excludes_secrets": True,
        "last_backup": last,
    }


def run_gdrive_backup(
    paths: BoxPaths,
    cfg: EcosystemConfig,
    target_dir_override: str = "",
    subfolder_override: str = "",
) -> dict[str, Any]:
    t0 = time.perf_counter()
    if target_dir_override.strip():
        groot = Path(target_dir_override.strip())
    else:
        groot = _detect_gdrive_root(cfg)
    if not groot or not groot.is_dir():
        raise FileNotFoundError(
            "未检测到 Google Drive 本地挂载目录（如 G:\\我的云端硬盘 或 G:\\My Drive），请先安装启动 Google Drive 桌面版或在配置中手动填写目标路径。"
        )
    sub = (subfolder_override.strip() or cfg.modules.backup.gdrive_subfolder or "DaFeiYu-Box-Backup").strip()
    if ".." in sub or "/" in sub or "\\" in sub:
        raise ValueError("Invalid Google Drive subfolder name")

    dest_base = groot / sub
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    snap_dir = dest_base / f"snapshot-{ts}"
    latest_dir = dest_base / "latest"
    snap_dir.mkdir(parents=True, exist_ok=True)
    latest_dir.mkdir(parents=True, exist_ok=True)

    backed_files: list[str] = []
    db_ok = 0
    total_bytes = 0

    # 1. Online SQLite consistent snapshots via local staging (immune to G: virtual-FS locks)
    staging_dir = paths.backups_dir / f"_gdrive_staging_{os.getpid()}"
    try:
        if paths.db_dir.is_dir():
            staging_dir.mkdir(parents=True, exist_ok=True)
            for dbf in sorted(paths.db_dir.glob("*.db")):
                rel = f"db/{dbf.name}"
                staged = staging_dir / dbf.name
                src_conn = sqlite3.connect(dbf.resolve().as_uri() + "?mode=ro", uri=True, timeout=15)
                dst_conn = sqlite3.connect(str(staged), timeout=15)
                try:
                    src_conn.backup(dst_conn, pages=256, sleep=0.01)
                    chk = dst_conn.execute("PRAGMA quick_check").fetchone()
                    if not (chk and str(chk[0]).lower() == "ok"):
                        raise RuntimeError(f"quick_check failed for {dbf.name}")
                finally:
                    dst_conn.close()
                    src_conn.close()
                _copy_with_retry(staged, snap_dir / rel)
                _copy_with_retry(staged, latest_dir / rel)
                db_ok += 1
                total_bytes += staged.stat().st_size
                backed_files.append(rel)
    finally:
        shutil.rmtree(staging_dir, ignore_errors=True)

    # 2. Non-secret config, prompts, fish_heart state, playbooks, and voices (EXPLICITLY skips userdata/secrets!)
    copy_items: list[tuple[Path, str]] = [
        (paths.ecosystem_yaml, "config/ecosystem.yaml"),
        (paths.config_dir / "ui_playbooks.json", "config/ui_playbooks.json"),
        (paths.persona_md, "prompts/persona.md"),
        (paths.style_overrides_yaml, "prompts/style_overrides.yaml"),
    ]
    fh_dir = paths.db_dir / "fish_heart"
    if fh_dir.is_dir():
        for f in sorted(fh_dir.iterdir()):
            if f.is_file():
                copy_items.append((f, f"db/fish_heart/{f.name}"))
    if paths.voices_dir.is_dir():
        for f in sorted(paths.voices_dir.iterdir()):
            if f.is_file():
                copy_items.append((f, f"voices/{f.name}"))

    for src, rel in copy_items:
        if not src.is_file():
            continue
        _copy_with_retry(src, snap_dir / rel)
        _copy_with_retry(src, latest_dir / rel)
        total_bytes += src.stat().st_size
        backed_files.append(rel)

    elapsed = round(time.perf_counter() - t0, 2)
    manifest = {
        "ok": True,
        "backed_at": datetime.now().isoformat(timespec="seconds"),
        "snapshot_dir": str(snap_dir),
        "latest_dir": str(latest_dir),
        "db_ok": db_ok,
        "files_count": len(backed_files),
        "total_mb": round(total_bytes / (1024 * 1024), 2),
        "elapsed_sec": elapsed,
        "secrets_excluded": True,
        "files": backed_files,
    }
    _atomic_write_json(snap_dir / "backup-manifest.json", manifest)
    _atomic_write_json(latest_dir / "backup-manifest.json", manifest)
    _atomic_write_json(paths.logs_dir / "gdrive-backup-last.json", manifest)
    return manifest


# ==================== 6. WINDOWS AUTOSTART (ZERO-UAC) ====================

def _startup_dir() -> Path:
    appdata = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    return Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"


def _detect_qq_exe() -> str:
    if os.name != "nt":
        return ""
    for cand in (
        Path(r"D:\QQ\QQ.exe"),
        Path(r"C:\Program Files\Tencent\QQNT\QQ.exe"),
        Path(r"D:\Program Files\Tencent\QQNT\QQ.exe"),
        Path(r"C:\Program Files (x86)\Tencent\QQNT\QQ.exe"),
    ):
        if cand.is_file():
            return str(cand)
    try:
        res = subprocess.run(
            ["powershell", "-NoProfile", "-Command", "(Get-Process -Name 'QQ' -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty Path)"],
            capture_output=True, text=True, timeout=3.0, creationflags=_SUBPROC_FLAGS,
        )
        p = res.stdout.strip()
        if p and Path(p).is_file():
            return p
    except Exception:
        pass
    return ""


def _read_hkcu_run_value(name: str) -> str:
    if os.name != "nt":
        return ""
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run", 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, name)
            return str(val or "").strip()
    except Exception:
        return ""


def _set_hkcu_run_value(name: str, value: str | None) -> None:
    if os.name != "nt":
        return
    import winreg

    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run", 0, winreg.KEY_SET_VALUE) as key:
        if value:
            winreg.SetValueEx(key, name, 0, winreg.REG_SZ, value)
        else:
            try:
                winreg.DeleteValue(key, name)
            except FileNotFoundError:
                pass


def _create_shortcut(lnk_path: Path, target: str, arguments: str = "", workdir: str = "", icon: str = "") -> None:
    lnk_path.parent.mkdir(parents=True, exist_ok=True)
    ps = (
        "$sh = New-Object -ComObject WScript.Shell; "
        f"$sc = $sh.CreateShortcut('{str(lnk_path).replace(chr(39), chr(39)*2)}'); "
        f"$sc.TargetPath = '{target.replace(chr(39), chr(39)*2)}'; "
        f"$sc.Arguments = '{arguments.replace(chr(39), chr(39)*2)}'; "
        f"$sc.WorkingDirectory = '{workdir.replace(chr(39), chr(39)*2)}'; "
        + (f"$sc.IconLocation = '{icon.replace(chr(39), chr(39)*2)}'; " if icon else "")
        + "$sc.Save()"
    )
    res = subprocess.run(
        ["powershell", "-NoProfile", "-Command", ps],
        capture_output=True, text=True, timeout=8.0, creationflags=_SUBPROC_FLAGS,
    )
    if res.returncode != 0:
        raise RuntimeError(res.stderr.strip() or f"CreateShortcut failed ({res.returncode})")


def get_autostart_status(paths: BoxPaths) -> dict[str, Any]:
    if os.name != "nt":
        return {"supported": False, "dafeiyu_box": {"enabled": False}, "qq": {"enabled": False}}
    sdir = _startup_dir()
    box_lnk = sdir / "DaFeiYu-Box.lnk"
    box_reg = _read_hkcu_run_value("DaFeiYuBox")
    qq_reg = _read_hkcu_run_value("QQ")
    qq_lnk = sdir / "QQ.lnk"
    qq_exe = _detect_qq_exe()
    return {
        "supported": True,
        "dafeiyu_box": {
            "enabled": box_lnk.is_file() or bool(box_reg),
            "method": "startup_shortcut" if box_lnk.is_file() else ("registry" if box_reg else "none"),
            "shortcut_path": str(box_lnk),
            "launcher_script": str(paths.root / "start-hidden.vbs"),
        },
        "qq": {
            "enabled": bool(qq_reg) or qq_lnk.is_file(),
            "method": "registry" if qq_reg else ("startup_shortcut" if qq_lnk.is_file() else "none"),
            "exe_path": qq_exe,
            "registered_cmd": qq_reg,
        },
    }


def set_autostart(paths: BoxPaths, target: str, enabled: bool, qq_exe_override: str = "") -> dict[str, Any]:
    if os.name != "nt":
        raise RuntimeError("Windows autostart is only supported on Windows")
    sdir = _startup_dir()
    if target == "dafeiyu_box":
        lnk = sdir / "DaFeiYu-Box.lnk"
        if enabled:
            vbs = paths.root / "start-hidden.vbs"
            if not vbs.is_file():
                raise FileNotFoundError(f"Missing launcher script: {vbs}")
            icon_cand = paths.pet_app_dir / "assets" / "dafeiyu-console.ico"
            _create_shortcut(
                lnk,
                target=r"C:\Windows\System32\wscript.exe",
                arguments=f'"{vbs}"',
                workdir=str(paths.root),
                icon=str(icon_cand) if icon_cand.is_file() else "",
            )
            _set_hkcu_run_value("DaFeiYuBox", None)
        else:
            if lnk.is_file():
                lnk.unlink()
            _set_hkcu_run_value("DaFeiYuBox", None)
        return {"ok": True, "target": target, "enabled": enabled, "status": get_autostart_status(paths)}

    if target == "qq":
        lnk = sdir / "QQ.lnk"
        if enabled:
            qq_exe = qq_exe_override.strip() or _detect_qq_exe()
            if not qq_exe or not Path(qq_exe).is_file():
                raise FileNotFoundError("未自动检测到本机 QQ.exe 路径，请先启动一次 QQ 或手动指定路径")
            _set_hkcu_run_value("QQ", f'"{qq_exe}"')
            if lnk.is_file():
                lnk.unlink()
        else:
            _set_hkcu_run_value("QQ", None)
            if lnk.is_file():
                lnk.unlink()
        return {"ok": True, "target": target, "enabled": enabled, "status": get_autostart_status(paths)}

    raise ValueError(f"Unknown autostart target: {target}")
