"""Dynamic Schema Registry: normalizes all 10 plugin _conf_schema.json files + voice/llama schemas (361+ knobs)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .paths import BoxPaths


PLUGIN_CATALOG: list[dict[str, str]] = [
    {"id": "dafeiyu_clean", "rel": "dafeiyu_clean", "config_file": "astrbot_plugin_dafeiyu_clean_config.json", "title": "核心编排与对话管线", "category": "core"},
    {"id": "fish_heart", "rel": "vendor/fish_heart", "config_file": "astrbot_plugin_fish_heart_config.json", "title": "鱼心情绪、作息与主动陪伴", "category": "heart"},
    {"id": "livingmemory", "rel": "vendor/livingmemory", "config_file": "astrbot_plugin_livingmemory_config.json", "title": "长期记忆与知识图谱引擎", "category": "memory"},
    {"id": "dafeiyu_web", "rel": "dafeiyu_web", "config_file": "astrbot_plugin_dafeiyu_web_config.json", "title": "网页阅读与 Keenable 联网", "category": "modules"},
    {"id": "dafeiyu_chat_archive", "rel": "dafeiyu_chat_archive", "config_file": "astrbot_plugin_chat_archive_config.json", "title": "原文永久 SQLite 归档", "category": "memory"},
    {"id": "dafeiyu_signature", "rel": "dafeiyu_signature", "config_file": "astrbot_plugin_dafeiyu_signature_config.json", "title": "自主换 QQ 个性签名", "category": "heart"},
    {"id": "dafeiyu_bili", "rel": "dafeiyu_bili", "config_file": "astrbot_plugin_dafeiyu_bili_config.json", "title": "B 站链接与 720P 宫格解析", "category": "media"},
    {"id": "vision", "rel": "vendor/vision", "config_file": "astrbot_plugin_vision_config.json", "title": "视频分档抽帧与回看引擎", "category": "media"},
    {"id": "dafeiyu_stickers", "rel": "dafeiyu_stickers", "config_file": "astrbot_plugin_dafeiyu_stickers_config.json", "title": "语义表情包与动态 GIF", "category": "modules"},
    {"id": "dafeiyu_dsh", "rel": "dafeiyu_dsh", "config_file": "astrbot_plugin_dafeiyu_dsh_config.json", "title": "电脑协同与视觉控屏（高权限）", "category": "pc"},
    {"id": "dafeiyu_pet", "rel": "dafeiyu_pet", "config_file": "astrbot_plugin_dafeiyu_pet_config.json", "title": "桌面宠物对话桥 (8780)", "category": "modules"},
    {"id": "dafeiyu_petlink", "rel": "dafeiyu_petlink", "config_file": "astrbot_plugin_dafeiyu_petlink_config.json", "title": "桌宠与 QQ 短期上下文互通", "category": "modules"},
]

SENSITIVE_KEY_TOKENS = ("api_key", "apikey", "secret", "token", "password", "sessdata", "cookie")


def _is_sensitive_key(key_path: str) -> bool:
    low = key_path.lower()
    return any(tok in low for tok in SENSITIVE_KEY_TOKENS)


def _normalize_field(key: str, meta: dict[str, Any], path_prefix: str = "") -> dict[str, Any]:
    full_path = f"{path_prefix}.{key}" if path_prefix else key
    raw_type = str(meta.get("type") or "string").lower()
    desc = str(meta.get("description") or key).strip()
    hint = str(meta.get("hint") or "").strip()
    options = meta.get("options") if isinstance(meta.get("options"), list) else None
    default = meta.get("default")

    if raw_type == "object" and isinstance(meta.get("items"), dict):
        children = []
        for ck, cv in meta["items"].items():
            if isinstance(cv, dict):
                children.append(_normalize_field(ck, cv, full_path))
        return {
            "key": key,
            "path": full_path,
            "type": "object",
            "label": desc,
            "hint": hint,
            "children": children,
        }

    # Normalize scalar/list/dict types cleanly
    norm_type = raw_type
    if norm_type in ("boolean",):
        norm_type = "bool"
    elif norm_type in ("integer",):
        norm_type = "int"
    elif norm_type in ("number",):
        norm_type = "float"
    elif norm_type in ("text",):
        norm_type = "text"
    elif norm_type not in ("bool", "int", "float", "string", "list", "dict", "template_list"):
        norm_type = "string"

    sensitive = _is_sensitive_key(full_path)
    return {
        "key": key,
        "path": full_path,
        "type": norm_type,
        "label": desc,
        "hint": hint,
        "default": "" if sensitive else default,
        "options": options,
        "sensitive": sensitive,
    }


def _count_leaves(fields: list[dict[str, Any]]) -> int:
    total = 0
    for f in fields:
        if f.get("type") == "object" and f.get("children"):
            total += _count_leaves(f["children"])
        else:
            total += 1
    return total


def _strip_sensitive_values(obj: Any, prefix: str = "") -> Any:
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            fp = f"{prefix}.{k}" if prefix else str(k)
            if _is_sensitive_key(fp) and not isinstance(v, dict):
                out[k] = ""
            else:
                out[k] = _strip_sensitive_values(v, fp)
        return out
    return obj


def _merge_defaults(fields: list[dict[str, Any]], current: dict[str, Any]) -> dict[str, Any]:
    out = dict(current) if isinstance(current, dict) else {}
    for f in fields:
        k = f["key"]
        if f.get("type") == "object" and f.get("children"):
            out[k] = _merge_defaults(f["children"], out.get(k) if isinstance(out.get(k), dict) else {})
        elif k not in out:
            out[k] = f.get("default")
    return out


def build_plugin_schema_catalog(paths: BoxPaths, plugin_overrides: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
    overrides = plugin_overrides or {}
    plugins_out: list[dict[str, Any]] = []
    total_knobs = 0

    for entry in PLUGIN_CATALOG:
        pid = entry["id"]
        schema_path = paths.engine_plugins / entry["rel"] / "_conf_schema.json"
        if not schema_path.is_file():
            continue
        try:
            raw_schema = json.loads(schema_path.read_text(encoding="utf-8-sig", errors="replace"))
        except Exception:
            continue

        fields = [
            _normalize_field(k, v)
            for k, v in raw_schema.items()
            if isinstance(v, dict)
        ]
        leaf_count = _count_leaves(fields)
        total_knobs += leaf_count

        # Load current compiled config merged with overrides (never exposing sensitive strings)
        compiled_p = paths.astrbot_config_dir / entry["config_file"]
        compiled_vals: dict[str, Any] = {}
        if compiled_p.is_file():
            try:
                loaded = json.loads(compiled_p.read_text(encoding="utf-8-sig", errors="replace"))
                if isinstance(loaded, dict):
                    compiled_vals = loaded
            except Exception:
                pass

        ov = overrides.get(pid) if isinstance(overrides.get(pid), dict) else {}
        merged_vals = _deep_merge_dict(_merge_defaults(fields, compiled_vals), ov)
        merged_vals = _strip_sensitive_values(merged_vals)

        plugins_out.append(
            {
                "id": pid,
                "title": entry["title"],
                "category": entry["category"],
                "config_file": entry["config_file"],
                "leaf_count": leaf_count,
                "fields": fields,
                "values": merged_vals,
            }
        )

    return {
        "total_plugins": len(plugins_out),
        "total_knobs": total_knobs,
        "plugins": plugins_out,
    }


def _deep_merge_dict(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for k, v in patch.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge_dict(out[k], v)
        else:
            out[k] = v
    return out
