"""Timestamped configuration snapshot, diff, rollback, and desensitized export."""

from __future__ import annotations

import copy
import difflib
import json
import os
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml

from .paths import BoxPaths
from .schema import EcosystemConfig


MAX_SNAPSHOTS = 60


class SnapshotManager:
    def __init__(self, paths: BoxPaths):
        self.paths = paths

    def _safe_label(self, reason: str) -> str:
        cleaned = "".join(ch if (ch.isalnum() or ch in "-_") else "-" for ch in (reason or "manual"))
        cleaned = cleaned.strip("-")[:32] or "manual"
        return cleaned

    def create_snapshot(self, reason: str = "auto") -> dict[str, Any]:
        self.paths.ensure_userdata_layout()
        ts = datetime.now().strftime("%Y%m%d-%H%M%S-%f")[:19]
        snap_id = f"{ts}_{self._safe_label(reason)}"
        snap_dir = self.paths.snapshots_dir / snap_id
        snap_dir.mkdir(parents=True, exist_ok=True)

        files_saved: list[str] = []
        for src, rel_name in (
            (self.paths.ecosystem_yaml, "ecosystem.yaml"),
            (self.paths.persona_md, "persona.md"),
            (self.paths.style_overrides_yaml, "style_overrides.yaml"),
        ):
            if src.is_file():
                shutil.copy2(src, snap_dir / rel_name)
                files_saved.append(rel_name)

        meta = {
            "id": snap_id,
            "created_at": datetime.now().isoformat(timespec="seconds"),
            "reason": reason,
            "files": files_saved,
        }
        (snap_dir / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        self._prune_old()
        return meta

    def _prune_old(self) -> None:
        if not self.paths.snapshots_dir.is_dir():
            return
        dirs = sorted([d for d in self.paths.snapshots_dir.iterdir() if d.is_dir()], key=lambda p: p.name)
        while len(dirs) > MAX_SNAPSHOTS:
            victim = dirs.pop(0)
            shutil.rmtree(victim, ignore_errors=True)

    def list_snapshots(self) -> list[dict[str, Any]]:
        if not self.paths.snapshots_dir.is_dir():
            return []
        items: list[dict[str, Any]] = []
        for d in sorted(self.paths.snapshots_dir.iterdir(), key=lambda p: p.name, reverse=True):
            if not d.is_dir():
                continue
            mp = d / "meta.json"
            if mp.is_file():
                try:
                    items.append(json.loads(mp.read_text(encoding="utf-8")))
                    continue
                except Exception:
                    pass
            items.append({"id": d.name, "created_at": "", "reason": "unknown", "files": []})
        return items

    def diff_yaml(self, old_data: dict[str, Any], new_data: dict[str, Any]) -> str:
        old_s = yaml.safe_dump(old_data, allow_unicode=True, sort_keys=False).splitlines(keepends=True)
        new_s = yaml.safe_dump(new_data, allow_unicode=True, sort_keys=False).splitlines(keepends=True)
        return "".join(difflib.unified_diff(old_s, new_s, fromfile="before/ecosystem.yaml", tofile="after/ecosystem.yaml"))

    def rollback(self, snap_id: str) -> dict[str, Any]:
        if "/" in snap_id or "\\" in snap_id or ".." in snap_id:
            raise ValueError("Invalid snapshot id")
        snap_dir = self.paths.snapshots_dir / snap_id
        if not snap_dir.is_dir():
            raise FileNotFoundError(f"Snapshot not found: {snap_id}")

        # Always capture a safety snapshot before restoring
        safety = self.create_snapshot(reason=f"pre-rollback-{snap_id[:15]}")
        restored: list[str] = []
        for rel_name, dst in (
            ("ecosystem.yaml", self.paths.ecosystem_yaml),
            ("persona.md", self.paths.persona_md),
            ("style_overrides.yaml", self.paths.style_overrides_yaml),
        ):
            src = snap_dir / rel_name
            if src.is_file():
                dst.parent.mkdir(parents=True, exist_ok=True)
                tmp = dst.with_name(f"{dst.name}.{os.getpid()}.tmp")
                tmp.write_bytes(src.read_bytes())
                os.replace(str(tmp), str(dst))
                restored.append(rel_name)
        return {
            "restored_from": snap_id,
            "safety_snapshot": safety["id"],
            "files": restored,
        }

    def export_desensitized(self, cfg: EcosystemConfig) -> dict[str, Any]:
        """Produce a 100% share-safe config dict stripped of QQ numbers, personal paths, and secrets."""
        raw = copy.deepcopy(cfg.model_dump(mode="json"))
        raw["identity"]["bot_qq"] = ""
        raw["identity"]["owner_qqs"] = []
        raw["character"]["display_name"] = ""
        raw["character"]["persona_file"] = "userdata/prompts/persona.md"
        raw["character"]["style_overrides_file"] = "userdata/prompts/style_overrides.yaml"
        raw["voice"]["breeze_voice_name"] = "default"
        raw["modules"]["backup"]["target_dir"] = ""
        raw["modules"]["backup"]["gdrive_target_dir"] = ""
        raw["hub"]["video_library_dir"] = ""
        raw["hub"]["balance_snapshot_file"] = ""
        # Strip sensitive keys & personal paths inside plugin_overrides
        from .schema_registry import _strip_sensitive_values

        ov = _strip_sensitive_values(raw.get("plugin_overrides") or {})
        # Clear owner/session/local path strings inside overrides
        def _scrub_personal(o: Any) -> Any:
            if isinstance(o, dict):
                cleaned = {}
                for k, v in o.items():
                    kl = str(k).lower()
                    if any(tok in kl for tok in ("owner", "allowed_sender", "allowed_id", "identity_alias", "target_umo", "dm_umo", "allowed_c_dir", "workdir", "history_db", "db_path", "exe", "path", "dir")):
                        cleaned[k] = [] if isinstance(v, list) else ""
                    else:
                        cleaned[k] = _scrub_personal(v)
                return cleaned
            return o

        raw["plugin_overrides"] = _scrub_personal(ov)
        return {
            "exported_at": datetime.now().isoformat(timespec="seconds"),
            "note": "Desensitized DaFeiYu-Box configuration (no secrets, no QQ numbers, no personal persona).",
            "ecosystem": raw,
        }
