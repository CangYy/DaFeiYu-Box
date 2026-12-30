"""High-level transactional facade for DaFeiYu-Box SSOT config, secrets, prompts, and snapshots."""

from __future__ import annotations

import copy
import os
import shutil
from pathlib import Path
from typing import Any

import yaml

from .compiler import SSOTCompiler
from .paths import BoxPaths, get_box_paths
from .presets import PROVIDER_TEMPLATES, apply_model_preset
from .schema import EcosystemConfig, SECTION_RELOAD_SCOPE, export_json_schema
from .secrets_store import SecretsStore
from .snapshots import SnapshotManager


def _deep_merge(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for k, v in patch.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(str(tmp), str(path))


class SSOTManager:
    def __init__(self, root_override: str | Path | None = None):
        self.paths: BoxPaths = get_box_paths(root_override)
        self.secrets = SecretsStore(self.paths.secrets_env, self.paths.debug_token_file)
        self.snapshots = SnapshotManager(self.paths)
        self.compiler = SSOTCompiler(self.paths, self.secrets)

    def is_initialized(self) -> bool:
        return self.paths.ecosystem_yaml.is_file()

    def ensure_initialized(self) -> EcosystemConfig:
        self.paths.ensure_userdata_layout()
        if not self.paths.ecosystem_yaml.is_file():
            tpl = self.paths.templates / "ecosystem.example.yaml"
            if tpl.is_file():
                shutil.copy2(tpl, self.paths.ecosystem_yaml)
            else:
                cfg = EcosystemConfig()
                self._write_yaml(cfg)
        if not self.paths.persona_md.is_file():
            tpl_p = self.paths.templates / "persona.example.md"
            if tpl_p.is_file():
                shutil.copy2(tpl_p, self.paths.persona_md)
            else:
                _atomic_write_text(self.paths.persona_md, "# 角色人设\n")
        if not self.paths.style_overrides_yaml.is_file():
            tpl_s = self.paths.templates / "style_overrides.example.yaml"
            if tpl_s.is_file():
                shutil.copy2(tpl_s, self.paths.style_overrides_yaml)
        self.secrets.ensure_debug_token()
        return self.load()

    def _write_yaml(self, cfg: EcosystemConfig) -> None:
        raw = cfg.model_dump(mode="json")
        text = yaml.safe_dump(raw, allow_unicode=True, sort_keys=False)
        _atomic_write_text(self.paths.ecosystem_yaml, text)

    def load(self) -> EcosystemConfig:
        if not self.paths.ecosystem_yaml.is_file():
            return EcosystemConfig()
        raw = yaml.safe_load(self.paths.ecosystem_yaml.read_text(encoding="utf-8", errors="replace")) or {}
        return EcosystemConfig.model_validate(raw)

    def preview_patch(self, patch: dict[str, Any]) -> dict[str, Any]:
        current = self.load().model_dump(mode="json")
        merged = _deep_merge(current, patch)
        validated = EcosystemConfig.model_validate(merged)
        new_dict = validated.model_dump(mode="json")
        diff_text = self.snapshots.diff_yaml(current, new_dict)
        changed_sections = [k for k in new_dict.keys() if current.get(k) != new_dict.get(k)]
        reload_scopes = sorted({SECTION_RELOAD_SCOPE.get(s, "astrbot") for s in changed_sections})
        return {
            "valid": True,
            "changed_sections": changed_sections,
            "reload_scopes": reload_scopes,
            "diff": diff_text,
            "preview": new_dict,
        }

    def apply_patch(
        self,
        patch: dict[str, Any],
        reason: str = "patch",
        compile_downstream: bool = True,
        confirm_high_privilege: bool = False,
    ) -> dict[str, Any]:
        self.ensure_initialized()
        current_cfg = self.load()
        current = current_cfg.model_dump(mode="json")
        merged = _deep_merge(current, patch)
        validated = EcosystemConfig.model_validate(merged)

        # High-privilege safety gate: enabling pc_control requires explicit confirmation flag
        if (not current_cfg.modules.pc_control.enabled) and validated.modules.pc_control.enabled:
            if not confirm_high_privilege:
                raise PermissionError(
                    "Enabling pc_control (visual screen control) requires confirm_high_privilege=True"
                )

        snap = self.snapshots.create_snapshot(reason=reason)
        diff_text = self.snapshots.diff_yaml(current, validated.model_dump(mode="json"))
        self._write_yaml(validated)
        compile_res = self.compiler.compile_all(validated) if compile_downstream else {"changed_files": [], "affected_services": []}
        return {
            "ok": True,
            "snapshot": snap,
            "diff": diff_text,
            "compile": compile_res,
            "config": validated.model_dump(mode="json"),
        }

    def apply_preset(
        self,
        preset_id: str,
        base_provider: str = "dashscope",
        use_local_cpu_retrieval: bool = False,
    ) -> dict[str, Any]:
        models_dict = apply_model_preset(preset_id, base_provider, use_local_cpu_retrieval)
        return self.apply_patch({"models": models_dict}, reason=f"preset-{preset_id}")

    def rollback(self, snap_id: str, compile_downstream: bool = True) -> dict[str, Any]:
        res = self.snapshots.rollback(snap_id)
        cfg = self.load()
        compile_res = self.compiler.compile_all(cfg) if compile_downstream else {}
        return {"ok": True, **res, "compile": compile_res}

    def get_prompt(self, name: str) -> dict[str, Any]:
        if name == "persona":
            p = self.paths.persona_md
        elif name == "style_overrides":
            p = self.paths.style_overrides_yaml
        else:
            raise ValueError(f"Unknown prompt resource: {name}")
        content = p.read_text(encoding="utf-8", errors="replace") if p.is_file() else ""
        return {"name": name, "path": str(p), "content": content, "chars": len(content)}

    def update_prompt(self, name: str, content: str, reason: str = "prompt-edit") -> dict[str, Any]:
        self.ensure_initialized()
        if name == "persona":
            p = self.paths.persona_md
        elif name == "style_overrides":
            # validate YAML syntax
            parsed = yaml.safe_load(content)
            if parsed is not None and not isinstance(parsed, dict):
                raise ValueError("style_overrides must be a YAML mapping")
            p = self.paths.style_overrides_yaml
        else:
            raise ValueError(f"Unknown prompt resource: {name}")
        snap = self.snapshots.create_snapshot(reason=reason)
        _atomic_write_text(p, content)
        compile_res = self.compiler.compile_all(self.load())
        return {"ok": True, "name": name, "chars": len(content), "snapshot": snap, "compile": compile_res}

    def export_share_pack(self) -> dict[str, Any]:
        return self.snapshots.export_desensitized(self.load())

    def get_schema_and_templates(self) -> dict[str, Any]:
        return {
            "schema": export_json_schema(),
            "provider_templates": PROVIDER_TEMPLATES,
        }

    def get_plugin_schemas(self) -> dict[str, Any]:
        from .schema_registry import build_plugin_schema_catalog

        cfg = self.load()
        return build_plugin_schema_catalog(self.paths, cfg.plugin_overrides)

    def update_plugin_config(
        self,
        plugin_id: str,
        values: dict[str, Any],
        reason: str = "",
        confirm_high_privilege: bool = False,
    ) -> dict[str, Any]:
        from .schema_registry import PLUGIN_CATALOG, _strip_sensitive_values

        valid_ids = {p["id"] for p in PLUGIN_CATALOG}
        if plugin_id not in valid_ids:
            raise ValueError(f"Unknown plugin_id: {plugin_id}")
        clean_vals = _strip_sensitive_values(values)
        # Keep top-level high-privilege pc_control gate enforced if toggling dafeiyu_dsh enable
        patch: dict[str, Any] = {"plugin_overrides": {plugin_id: clean_vals}}
        if plugin_id == "dafeiyu_dsh" and isinstance(clean_vals.get("enable"), bool):
            patch["modules"] = {"pc_control": {"enabled": bool(clean_vals["enable"])}}
        return self.apply_patch(
            patch,
            reason=reason or f"plugin-{plugin_id}",
            compile_downstream=True,
            confirm_high_privilege=confirm_high_privilege,
        )
