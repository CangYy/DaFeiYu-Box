#!/usr/bin/env python3
"""Read-only zero-damage migrator from a legacy AstrBot companion hub into DaFeiYu-Box userdata/.

Safety guarantees:
- Strictly READ-ONLY on --hub-root (uses SQLite URI ?mode=ro + online backup API).
- NEVER reads private/ or .credentials.yaml or prints/copies any API key / secret / cookie.
- Writes exclusively into <box-root>/userdata/ (which is .gitignored and blocked by privacy_guard).
- Automatically generates userdata/config/privacy_local_patterns.txt so local privacy_guard
  blocks personal IDs from ever entering Git commits or releases.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import sys
from pathlib import Path
from typing import Any

_BOX_ROOT = Path(__file__).resolve().parents[2]
if str(_BOX_ROOT) not in sys.path:
    sys.path.insert(0, str(_BOX_ROOT))

from engine.control_hub.ssot.manager import SSOTManager
from engine.control_hub.ssot.presets import apply_model_preset
from engine.control_hub.ssot.schema_registry import PLUGIN_CATALOG, _strip_sensitive_values


def _sqlite_ro_backup(src_db: Path, dst_db: Path, dry_run: bool = False) -> dict[str, Any]:
    if not src_db.is_file():
        return {"src": str(src_db), "status": "skipped_missing"}
    if dry_run:
        return {"src": str(src_db), "dst": str(dst_db), "status": "would_backup", "size_bytes": src_db.stat().st_size}
    dst_db.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst_db.with_name(f"{dst_db.name}.{os.getpid()}.tmp")
    src = sqlite3.connect(src_db.resolve().as_uri() + "?mode=ro", uri=True, timeout=15)
    dst = sqlite3.connect(str(tmp), timeout=15)
    try:
        src.backup(dst, pages=256, sleep=0.02)
        chk = dst.execute("PRAGMA quick_check").fetchone()
        ok = bool(chk and str(chk[0]).lower() == "ok")
    finally:
        dst.close()
        src.close()
    if not ok:
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"quick_check failed after backing up {src_db.name}")
    os.replace(str(tmp), str(dst_db))
    return {"src": str(src_db), "dst": str(dst_db), "status": "ok", "size_bytes": dst_db.stat().st_size}


def _read_json_ro(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8-sig", errors="replace"))
    except Exception:
        return {}


def _copy_tail_lines(src: Path, dst: Path, max_lines: int) -> int:
    if not src.is_file():
        return 0
    lines = src.read_text(encoding="utf-8", errors="replace").splitlines()[-max_lines:]
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    return len(lines)


def migrate_from_hub(hub_root: Path, box_root: Path, dry_run: bool = False) -> dict[str, Any]:
    hub = hub_root.resolve()
    if not hub.is_dir():
        raise FileNotFoundError(f"Source hub directory not found: {hub}")

    mgr = SSOTManager(root_override=box_root)
    if not dry_run:
        mgr.ensure_initialized()

    report: dict[str, Any] = {
        "dry_run": dry_run,
        "hub_root": str(hub),
        "box_root": str(box_root),
        "databases": [],
        "state_files": [],
        "plugin_configs_migrated": [],
        "voices_copied": 0,
        "persona_chars": 0,
        "playbooks_copied": False,
        "traces_copied": 0,
        "usage_copied": 0,
        "secrets_migrated": False,
        "note": "API keys/cookies are intentionally NOT copied from legacy files; enter them via 3091/3095 Secrets Vault.",
    }

    # 1. Online SQLite read-only backups
    db_pairs = [
        (hub / "astrbot" / "data" / "data_v4.db", mgr.paths.db_dir / "data_v4.db"),
        (hub / "astrbot" / "data" / "plugin_data" / "astrbot_plugin_livingmemory" / "livingmemory.db", mgr.paths.db_dir / "livingmemory.db"),
        (hub / "astrbot" / "data" / "plugin_data" / "astrbot_plugin_livingmemory" / "conversations.db", mgr.paths.db_dir / "conversations.db"),
        (hub / "archive" / "chat_archive.db", mgr.paths.db_dir / "chat_archive.db"),
    ]
    for src_db, dst_db in db_pairs:
        report["databases"].append(_sqlite_ro_backup(src_db, dst_db, dry_run=dry_run))

    # 2. Extract primary persona text from data_v4.db (read-only, never printed)
    src_v4 = hub / "astrbot" / "data" / "data_v4.db"
    char_display = ""
    if src_v4.is_file():
        conn = sqlite3.connect(src_v4.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)
        try:
            rows = conn.execute("SELECT persona_id, system_prompt FROM personas").fetchall()
            chosen = next((r for r in rows if r[0] and r[0] != "default"), rows[0] if rows else None)
            if chosen and chosen[1]:
                char_display = str(chosen[0] or "")
                ptext = str(chosen[1])
                report["persona_chars"] = len(ptext)
                if not dry_run:
                    mgr.update_prompt("persona", ptext, reason="migrate-from-hub")
        finally:
            conn.close()

    # 3. Copy fish_heart state JSONs + growth_history.jsonl (read-only)
    fh_src = hub / "astrbot" / "data" / "plugin_data" / "astrbot_plugin_fish_heart"
    fh_dst = mgr.paths.db_dir / "fish_heart"
    if fh_src.is_dir():
        for fname in ("state.json", "threads.json", "growth_state.json", "growth_history.jsonl", "life.json", "yearning.json"):
            sp = fh_src / fname
            if sp.is_file():
                report["state_files"].append(fname)
                if not dry_run:
                    fh_dst.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(sp, fh_dst / fname)

    # 4. Copy reference voice assets
    v_src = hub / "voices"
    voice_names: list[str] = []
    if v_src.is_dir():
        for vf in sorted(v_src.iterdir()):
            if vf.is_file() and vf.suffix.lower() in (".breeze", ".wav", ".flac", ".mp3"):
                report["voices_copied"] += 1
                voice_names.append(vf.stem)
                if not dry_run:
                    mgr.paths.voices_dir.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(vf, mgr.paths.voices_dir / vf.name)

    # 5. Copy Computer Use ui_playbooks.json & recent telemetry logs (read-only)
    pb_src = hub / "astrbot" / "data" / "plugin_data" / "astrbot_plugin_dafeiyu_dsh" / "ui_playbooks.json"
    if pb_src.is_file():
        report["playbooks_copied"] = True
        if not dry_run:
            shutil.copy2(pb_src, mgr.paths.config_dir / "ui_playbooks.json")
    if not dry_run:
        report["traces_copied"] = _copy_tail_lines(hub / "logs" / "turn-trace.jsonl", mgr.paths.logs_dir / "turn-trace.jsonl", 80)
        report["usage_copied"] = _copy_tail_lines(hub / "logs" / "model-usage.jsonl", mgr.paths.logs_dir / "model-usage.jsonl", 2000)

    # 6. Migrate all 10 plugins' non-secret detailed configs into plugin_overrides
    plugin_overrides: dict[str, dict[str, Any]] = {}
    src_cfg_dir = hub / "astrbot" / "data" / "config"
    for entry in PLUGIN_CATALOG:
        pid = entry["id"]
        cf = src_cfg_dir / entry["config_file"]
        if cf.is_file():
            raw = _read_json_ro(cf)
            if isinstance(raw, dict) and raw:
                plugin_overrides[pid] = _strip_sensitive_values(raw)
                report["plugin_configs_migrated"].append(pid)

    # 7. Extract non-secret identity, emotion, voice, and read-only media/balance view links
    fh_cfg = _read_json_ro(src_cfg_dir / "astrbot_plugin_fish_heart_config.json")
    perc = fh_cfg.get("perception") or {}
    pro = fh_cfg.get("proactive") or {}
    slp = fh_cfg.get("sleep") or {}
    raw_owners = perc.get("owner_ids") or pro.get("owner_ids") or []
    owner_ids = [str(x).strip() for x in raw_owners if str(x).strip()]

    # Detect active bot QQ from snowluma/config/onebot_<qq>.json filename only (NEVER read tokens!)
    bot_qq = ""
    sl_cfg = hub / "snowluma" / "config"
    if sl_cfg.is_dir():
        ob_files = sorted(sl_cfg.glob("onebot_*.json"))
        qqs = [f.stem.split("_", 1)[1] for f in ob_files if "_" in f.stem and f.stem.split("_", 1)[1].isdigit()]
        if len(qqs) == 1:
            bot_qq = qqs[0]
    if not bot_qq:
        sl_data = hub / "snowluma" / "data"
        if sl_data.is_dir():
            qq_dirs = [d.name for d in sl_data.iterdir() if d.is_dir() and d.name.isdigit() and len(d.name) >= 6]
            if len(qq_dirs) == 1:
                bot_qq = qq_dirs[0]

    def _parse_hour(val: Any, default: int) -> int:
        if isinstance(val, int):
            return val
        s = str(val or "").strip()
        if ":" in s and s.split(":")[0].isdigit():
            return int(s.split(":")[0]) % 24
        return int(s) % 24 if s.isdigit() else default

    kept_dir = hub / "astrbot" / "data" / "plugin_data" / "dafeiyu_browse" / "kept"
    bal_file = hub / "dsh-pet" / "aliyun-coupon.json"
    preferred_voice = "design1" if "design1" in voice_names else (voice_names[0] if voice_names else "default")

    patch: dict[str, Any] = {
        "identity": {
            "bot_qq": bot_qq,
            "owner_qqs": owner_ids,
            "owner_whitelist_only": True,
            "proactive_rotate_hours": int(pro.get("rotate_hours", 0) or 0),
        },
        "character": {
            "display_name": char_display,
            "burst_merge_window_sec": 5.0,
            "burst_merge_max_sec": 15.0,
        },
        "models": apply_model_preset("multi_slot_flagship", "dashscope", use_local_cpu_retrieval=True),
        "emotion": {
            "enabled": bool(fh_cfg.get("enabled", True)),
            "proactive_enabled": bool(pro.get("enabled", True)),
            "cooldown_hours": float(pro.get("cooldown_hours", 3.0) or 3.0),
            "min_idle_minutes": int(pro.get("min_idle_minutes", 45) or 45),
            "sleep_start_hour": _parse_hour(slp.get("bedtime", slp.get("start_hour", 0)), 0),
            "sleep_end_hour": _parse_hour(slp.get("wake", slp.get("end_hour", 8)), 8),
        },
        "voice": {
            "mode": "local_breeze",
            "breeze_idle_unload_sec": 12.0,
            "breeze_voice_name": preferred_voice,
            "asr_enabled": True,
        },
        "modules": {
            "web_search": {"enabled": True},
            "media": {"enabled": True},
            "stickers": {"enabled": True},
        },
        "hub": {
            "video_library_dir": str(kept_dir) if kept_dir.is_dir() else "",
            "balance_snapshot_file": str(bal_file) if bal_file.is_file() else "",
        },
        "plugin_overrides": plugin_overrides,
    }
    report["detected_owners_count"] = len(owner_ids)
    report["detected_bot_qq_present"] = bool(bot_qq)

    if not dry_run:
        mgr.apply_patch(patch, reason="migrate-from-hub", compile_downstream=True)
        # Auto-write local privacy redline file with personal QQ IDs only (inside .gitignored userdata/config/)
        redlines = [x for x in ([bot_qq] + owner_ids) if x and x.isdigit()]
        if redlines:
            rl_path = mgr.paths.config_dir / "privacy_local_patterns.txt"
            rl_path.write_text(
                "# Auto-generated local privacy redlines (never committed to Git)\n" + "\n".join(sorted(set(redlines))) + "\n",
                encoding="utf-8",
            )
            report["local_privacy_redlines_written"] = len(set(redlines))

    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="Read-only migrator from legacy hub to DaFeiYu-Box userdata/")
    parser.add_argument("--hub-root", required=True, help="Path to legacy companion hub directory (read-only)")
    parser.add_argument("--box-root", default="", help="Target DaFeiYu-Box root directory")
    parser.add_argument("--dry-run", action="store_true", help="Inspect without writing anything")
    args = parser.parse_args()

    box_root = Path(args.box_root).resolve() if args.box_root else Path(__file__).resolve().parents[2]
    res = migrate_from_hub(Path(args.hub_root), box_root, dry_run=args.dry_run)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
