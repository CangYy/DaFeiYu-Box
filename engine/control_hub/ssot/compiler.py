"""SSOT compiler: deterministically compiles ecosystem.yaml + secrets + prompts into downstream configs."""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from .paths import BoxPaths
from .schema import EcosystemConfig
from .secrets_store import SecretsStore


# Mapping between module switches and AstrBot plugin module directories
OPTIONAL_PLUGIN_MAP: dict[str, list[str]] = {
    "media": ["astrbot_plugin_dafeiyu_bili", "astrbot_plugin_vision"],
    "stickers": ["astrbot_plugin_dafeiyu_stickers"],
    "pc_control": ["astrbot_plugin_dafeiyu_dsh"],
    "web_search": ["astrbot_plugin_dafeiyu_web"],
    "desktop_pet": ["astrbot_plugin_dafeiyu_pet", "astrbot_plugin_dafeiyu_petlink"],
}


def _atomic_write_bytes(path: Path, data: bytes) -> bool:
    """Write atomically only when content actually changed; return True if modified."""
    if path.is_file():
        try:
            if path.read_bytes() == data:
                return False
        except OSError:
            pass
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_bytes(data)
    os.replace(str(tmp), str(path))
    return True


def _json_utf8_sig(obj: Any) -> bytes:
    return ("\ufeff" + json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _json_utf8(obj: Any) -> bytes:
    return (json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _read_json_safe(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8-sig", errors="replace"))
    except Exception:
        return {}


class SSOTCompiler:
    def __init__(self, paths: BoxPaths, secrets: SecretsStore):
        self.paths = paths
        self.secrets = secrets

    def _resolve_provider_key(self, cfg: EcosystemConfig, provider_key: str) -> tuple[str, str]:
        prov = cfg.models.providers.get(provider_key)
        if prov is None:
            # Fallback to first configured provider
            if cfg.models.providers:
                prov = next(iter(cfg.models.providers.values()))
            else:
                return "https://dashscope.aliyuncs.com/compatible-mode/v1", ""
        api_key = self.secrets.get_secret(prov.api_key_env)
        if not api_key:
            api_key = self.secrets.get_secret("DFY_PRIMARY_API_KEY")
        return prov.base_url.rstrip("/"), api_key

    def _load_persona_text(self, cfg: EcosystemConfig) -> str:
        p = self.paths.resolve_rel(cfg.character.persona_file)
        if p.is_file():
            return p.read_text(encoding="utf-8", errors="replace").strip()
        return ""

    def _load_style_overrides(self, cfg: EcosystemConfig) -> dict[str, Any]:
        p = self.paths.resolve_rel(cfg.character.style_overrides_file)
        if p.is_file():
            try:
                data = yaml.safe_load(p.read_text(encoding="utf-8", errors="replace"))
                if isinstance(data, dict):
                    return data
            except Exception:
                pass
        return {}

    def _build_astrbot_providers(self, cfg: EcosystemConfig) -> list[dict[str, Any]]:
        providers: list[dict[str, Any]] = []
        slot_specs = [
            ("dfy/chat_main", cfg.models.slots.chat_main),
            ("dfy/router_fast", cfg.models.slots.router_fast),
            ("dfy/vision_image", cfg.models.slots.vision_image),
            ("dfy/vision_video", cfg.models.slots.vision_video),
            ("dfy/memory_writer", cfg.models.slots.memory_writer),
        ]
        for pid, slot in slot_specs:
            base_url, api_key = self._resolve_provider_key(cfg, slot.provider)
            extra_body: dict[str, Any] = {}
            if slot.enable_thinking:
                extra_body["enable_thinking"] = True
                if slot.thinking_budget > 0:
                    extra_body["thinking_budget"] = slot.thinking_budget
            else:
                extra_body["enable_thinking"] = False
            providers.append(
                {
                    "id": pid,
                    "type": "openai_chat_completion",
                    "enable": True,
                    "api_base": base_url,
                    "key": [api_key] if api_key else [],
                    "model_config": {
                        "model": slot.model,
                        "temperature": slot.temperature,
                        "max_tokens": slot.max_tokens,
                        "extra_body": extra_body,
                    },
                    "timeout": 120,
                }
            )

        # Embedding provider (AstrBot v4 openai_embedding schema)
        emb = cfg.models.slots.embedding
        if emb.backend == "local_llama_swap":
            providers.append(
                {
                    "id": "dfy/embedding",
                    "type": "openai_embedding",
                    "provider": "openai",
                    "provider_type": "embedding",
                    "enable": True,
                    "embedding_api_base": emb.local_url.rstrip("/"),
                    "embedding_api_key": "local",
                    "embedding_model": emb.local_model,
                    "embedding_dimensions": 1024,
                    "embedding_dimensions_mode": "auto",
                    "timeout": 20,
                    "proxy": "",
                }
            )
        else:
            emb_url, emb_key = self._resolve_provider_key(cfg, emb.provider)
            emb_override = self.secrets.get_secret("DFY_CLOUD_EMBEDDING_API_KEY")
            providers.append(
                {
                    "id": "dfy/embedding",
                    "type": "openai_embedding",
                    "provider": "openai",
                    "provider_type": "embedding",
                    "enable": True,
                    "embedding_api_base": emb_url,
                    "embedding_api_key": (emb_override or emb_key or "local"),
                    "embedding_model": emb.model,
                    "embedding_dimensions": 1024,
                    "embedding_dimensions_mode": "auto",
                    "timeout": 20,
                    "proxy": "",
                }
            )

        # Voice TTS / ASR providers (AstrBot v4 openai_tts_api / openai_whisper_api schema)
        if cfg.voice.mode != "disabled":
            tts_base = f"http://127.0.0.1:{cfg.voice.proxy_port}/v1"
            tts_key = "local"
            tts_model = "breeze"
            tts_voice = cfg.voice.breeze_voice_name or "default"
            if cfg.voice.mode == "cloud_openai_tts" and cfg.voice.cloud_tts_base_url:
                tts_base = cfg.voice.cloud_tts_base_url.rstrip("/")
                tts_key = self.secrets.get_secret("DFY_CLOUD_TTS_API_KEY") or "cloud"
                tts_model = cfg.voice.cloud_tts_model
                tts_voice = cfg.voice.cloud_tts_voice
            providers.append(
                {
                    "id": "dfy/tts",
                    "type": "openai_tts_api",
                    "provider": "openai",
                    "provider_type": "text_to_speech",
                    "enable": True,
                    "api_base": tts_base,
                    "api_key": tts_key,
                    "model": tts_model,
                    "openai-tts-voice": tts_voice,
                    "timeout": int(cfg.voice.breeze_start_timeout_sec + 120),
                    "proxy": "",
                }
            )

        if cfg.voice.asr_enabled:
            providers.append(
                {
                    "id": "dfy/asr",
                    "type": "openai_whisper_api",
                    "provider": "openai",
                    "provider_type": "speech_to_text",
                    "enable": True,
                    "api_base": f"http://127.0.0.1:{cfg.voice.asr_port}/v1",
                    "api_key": "local",
                    "model": "sensevoice",
                    "timeout": 180,
                    "proxy": "",
                }
            )

        return providers

    def _compile_cmd_config(self, cfg: EcosystemConfig, onebot_token: str) -> bool:
        existing = _read_json_safe(self.paths.astrbot_cmd_config)
        plat_id = (cfg.identity.platform_id or "dfy_qq").strip() or "dfy_qq"
        persona_id = (cfg.character.persona_id or "dfy_primary").strip() or "dfy_primary"
        owner_umos = [f"{plat_id}:FriendMessage:{qq}" for qq in cfg.identity.owner_qqs]

        existing["provider"] = self._build_astrbot_providers(cfg)
        ps = {
            **(existing.get("provider_settings") or {}),
            "enable": True,
            "default_provider_id": "dfy/chat_main",
            "datetime_system_prompt": False,
            "max_context_length": cfg.pipeline.context_rounds_max,
            "streaming_response": False,
        }
        ps.pop("enable_id_white_list", None)
        existing["provider_settings"] = ps
        if isinstance(existing.get("agent_runner"), dict):
            ar_cfg = existing["agent_runner"].setdefault("config", {})
            if isinstance(ar_cfg, dict):
                ar_model = ar_cfg.setdefault("model", {})
                if isinstance(ar_model, dict):
                    ar_model["provider_id"] = "dfy/chat_main"
        existing["provider_tts_settings"] = {
            **(existing.get("provider_tts_settings") or {}),
            "enable": cfg.voice.mode != "disabled",
            "provider_id": "dfy/tts" if cfg.voice.mode != "disabled" else "",
            "trigger_probability": 0.0,
        }
        existing["provider_stt_settings"] = {
            **(existing.get("provider_stt_settings") or {}),
            "enable": cfg.voice.asr_enabled,
            "provider_id": "dfy/asr" if cfg.voice.asr_enabled else "",
        }
        existing["platform"] = [
            {
                "id": plat_id,
                "type": "aiocqhttp",
                "enable": True,
                "ws_reverse_host": cfg.protocol.onebot_ws_host,
                "ws_reverse_port": cfg.protocol.onebot_ws_port,
                "ws_reverse_token": onebot_token,
            }
        ]
        existing["platform_settings"] = {
            **(existing.get("platform_settings") or {}),
            "id_whitelist": owner_umos,
            "enable_id_white_list": cfg.identity.owner_whitelist_only,
        }
        if cfg.identity.owner_qqs:
            existing["admins_id"] = list(cfg.identity.owner_qqs)
        existing.pop("default_persona_id", None)
        return _atomic_write_bytes(self.paths.astrbot_cmd_config, _json_utf8_sig(existing))

    def _compile_plugin_configs(self, cfg: EcosystemConfig, style: dict[str, Any]) -> list[str]:
        changed: list[str] = []
        cdir = self.paths.astrbot_config_dir
        plat_id = (cfg.identity.platform_id or "dfy_qq").strip() or "dfy_qq"
        owner_umos = [f"{plat_id}:FriendMessage:{qq}" for qq in cfg.identity.owner_qqs]
        snowluma_db = (
            str(self.paths.snowluma_dir / "data" / cfg.identity.bot_qq / "messages.db")
            if (cfg.protocol.mode == "managed_snowluma" and cfg.identity.bot_qq)
            else ""
        )

        # 1. dafeiyu_clean (ALL previously hardcoded constants externalized here!)
        clean_cfg = {
            "box_root": str(self.paths.root),
            "userdata_dir": str(self.paths.userdata),
            "logs_dir": str(self.paths.logs_dir),
            "bot_qq": cfg.identity.bot_qq,
            "owner_qqs": cfg.identity.owner_qqs,
            "owner_umos": owner_umos,
            "protocol_mode": cfg.protocol.mode,
            "replay_missed_on_restart": cfg.protocol.replay_missed_on_restart and cfg.protocol.mode == "managed_snowluma",
            "snowluma_messages_db": snowluma_db,
            "character_name": style.get("character_name") or cfg.character.display_name or "",
            "owner_address": style.get("owner_address") or "",
            "short_bio": style.get("short_bio") or "",
            "reply_style_extra": style.get("reply_style_extra") or "",
            "voice_style_extra": style.get("voice_style_extra") or "",
            "forbidden_phrases": style.get("forbidden_phrases") or [],
            "burst_merge_window_sec": cfg.character.burst_merge_window_sec,
            "burst_merge_max_sec": cfg.character.burst_merge_max_sec,
            "respect_model_newlines": cfg.character.respect_model_newlines,
            "max_reply_bubbles": cfg.character.max_reply_bubbles,
            "direct_main_arch": cfg.pipeline.direct_main_arch,
            "unified_stage1_router": cfg.pipeline.unified_stage1_router,
            "flagship_self_decides_voice": cfg.pipeline.flagship_self_decides_voice and (cfg.voice.mode != "disabled"),
            "native_flagship_vision": cfg.pipeline.native_flagship_vision,
            "dynamic_tool_gating": cfg.pipeline.dynamic_tool_gating,
            "short_term_pool_enabled": cfg.pipeline.short_term_pool_enabled,
            "context_rounds_min": cfg.pipeline.context_rounds_min,
            "context_rounds_default": cfg.pipeline.context_rounds_default,
            "context_rounds_max": cfg.pipeline.context_rounds_max,
            "reflection_rounds": cfg.pipeline.reflection_rounds,
            "max_pinned_rounds": cfg.pipeline.max_pinned_rounds,
            "gif_storyboard_frames": cfg.pipeline.gif_storyboard_frames,
            "image_max_long_edge": cfg.pipeline.image_max_long_edge,
            "silent_token": cfg.pipeline.silent_token,
            "voice_mode": cfg.voice.mode,
            "voice_tags": cfg.voice.voice_tags,
            "strip_action_brackets": cfg.voice.strip_action_brackets,
            "asr_emotion_passthrough": cfg.voice.asr_emotion_passthrough,
            "chat_provider_id": "dfy/chat_main",
            "router_provider_id": "dfy/router_fast",
            "vision_image_provider_id": "dfy/vision_image",
            "vision_video_provider_id": "dfy/vision_video",
            "memory_writer_provider_id": "dfy/memory_writer",
            "hub_events_url": f"http://{cfg.hub.host}:{cfg.hub.port}/api/v1/events/publish",
        }

        # 2. fish_heart
        fh_cfg = _read_json_safe(cdir / "astrbot_plugin_fish_heart_config.json")
        fh_cfg.update(
            {
                "enabled": cfg.emotion.enabled,
                "group_mode": False,
                "proactive": {
                    **(fh_cfg.get("proactive") or {}),
                    "enabled": cfg.emotion.proactive_enabled,
                    "owner_ids": cfg.identity.owner_qqs,
                    "cooldown_hours": cfg.emotion.cooldown_hours,
                    "min_idle_minutes": cfg.emotion.min_idle_minutes,
                    "daily_limit": cfg.emotion.daily_limit,
                    "anti_spam": cfg.emotion.anti_spam,
                    "rotate_hours": cfg.identity.proactive_rotate_hours,
                },
                "sleep": {
                    **(fh_cfg.get("sleep") or {}),
                    "start_hour": cfg.emotion.sleep_start_hour,
                    "end_hour": cfg.emotion.sleep_end_hour,
                    "stay_up_probability": cfg.emotion.stay_up_probability,
                },
                "growth": {
                    **(fh_cfg.get("growth") or {}),
                    "enabled": cfg.emotion.growth_enabled,
                    "settle_days": cfg.emotion.growth_settle_days,
                    "provider_id": "dfy/memory_writer",
                },
            }
        )

        # 3. livingmemory
        lm_cfg = _read_json_safe(cdir / "astrbot_plugin_livingmemory_config.json")
        lm_cfg.update(
            {
                "access_control": {
                    **(lm_cfg.get("access_control") or {}),
                    "enable_whitelist": True,
                    "allowed_ids": "\n".join(owner_umos),
                    "identity_aliases": "\n".join(owner_umos),
                    "group_read_enabled": False,
                },
                "provider_settings": {
                    **(lm_cfg.get("provider_settings") or {}),
                    "llm_provider_id": "dfy/memory_writer",
                    "embedding_provider_id": "dfy/embedding",
                    "reranker_enabled": cfg.models.slots.reranker.enabled,
                    "reranker_url": cfg.models.slots.reranker.local_url,
                    "reranker_model": cfg.models.slots.reranker.local_model,
                },
                "recall_engine": {
                    **(lm_cfg.get("recall_engine") or {}),
                    "top_k": cfg.memory.recall_top_k,
                    "min_similarity": cfg.memory.min_similarity,
                },
                "reflection_engine": {
                    **(lm_cfg.get("reflection_engine") or {}),
                    "trigger_rounds": cfg.memory.reflection_trigger_rounds,
                },
                "emotion_weight": {
                    **(lm_cfg.get("emotion_weight") or {}),
                    "enabled": cfg.memory.emotion_weight_enabled,
                },
                "health_gap": {
                    **(lm_cfg.get("health_gap") or {}),
                    "enabled": cfg.memory.health_guard_enabled,
                    "gap_hours": cfg.memory.health_gap_hours,
                    "owner_umo": owner_umos[0] if owner_umos else "",
                },
            }
        )

        # 4. dafeiyu_web (pure Keenable)
        web_cfg = {
            "enable": cfg.modules.web_search.enabled,
            "group_need_at": True,
            "max_links": cfg.modules.web_search.max_links,
            "max_text_chars": cfg.modules.web_search.max_text_chars,
            "render_timeout": cfg.modules.web_search.render_timeout_sec,
            "keep_screenshot": cfg.modules.web_search.keep_screenshot,
            "provider_id": "dfy/vision_image",
            "allowed_senders": cfg.identity.owner_qqs,
            "keenable_api_key": self.secrets.get_secret("DFY_KEENABLE_API_KEY"),
        }

        # 5. chat_archive
        archive_cfg = {
            "enabled": cfg.memory.chat_archive_enabled,
            "db_path": str(self.paths.db_dir / "chat_archive.db"),
            "archive_groups": cfg.memory.chat_archive_groups,
            "tool_enabled": True,
            "owner_umos": owner_umos,
        }

        # 6. dafeiyu_signature
        sig_cfg = {
            "owner_session": owner_umos[0] if owner_umos else "",
            "daily_self_limit": cfg.emotion.signature_daily_self_limit,
            "daily_owner_limit": 5,
            "max_length": 20,
        }

        # 7. dafeiyu_bili
        bili_cfg = {
            "enable": cfg.modules.media.enabled,
            "allowed_senders": cfg.identity.owner_qqs,
            "group_enable": False,
            "video_quality": cfg.modules.media.bili_quality,
            "max_seconds": cfg.modules.media.bili_max_seconds,
            "grid_per_minute": cfg.modules.media.video_grid_per_minute,
            "vision_provider_id": "dfy/vision_video",
            "ffmpeg_bin": str(self.paths.ffmpeg_bin_dir),
        }

        # 8. vision
        vis_cfg = _read_json_safe(cdir / "astrbot_plugin_vision_config.json")
        vis_cfg.update(
            {
                "dependencies": {
                    **(vis_cfg.get("dependencies") or {}),
                    "ffmpeg_path": str(self.paths.ffmpeg_bin_dir / "ffmpeg.exe"),
                    "ffprobe_path": str(self.paths.ffmpeg_bin_dir / "ffprobe.exe"),
                },
                "model_enhancement": {
                    **(vis_cfg.get("model_enhancement") or {}),
                    "overview_model_enabled": True,
                    "overview_provider_id": "dfy/vision_video",
                },
            }
        )

        # 9. dafeiyu_stickers
        stk_cfg = {
            "enable": cfg.modules.stickers.enabled,
            "data_dir": str(self.paths.stickers_dir),
            "dedupe_recent": cfg.modules.stickers.dedupe_recent,
            "send_as_qq_sticker": cfg.modules.stickers.send_as_qq_sticker,
        }

        # 10. dafeiyu_dsh (PC control — disabled by default!)
        dsh_cfg = {
            "enable": cfg.modules.pc_control.enabled,
            "owner_session": owner_umos[0] if owner_umos else "",
            "owner_qqs": cfg.identity.owner_qqs,
            "default_engine": cfg.modules.pc_control.default_engine,
            "require_confirm_high_risk": cfg.modules.pc_control.require_confirm_high_risk,
            "mouse_abort_px": cfg.modules.pc_control.mouse_abort_px,
            "send_final_screenshot": cfg.modules.pc_control.send_final_screenshot,
            "screen_provider_id": f"dfy/{cfg.modules.pc_control.screen_vision_slot}",
            "workdir": str(self.paths.userdata),
        }

        # 11. dafeiyu_pet (8780 bridge)
        pet_cfg = _read_json_safe(cdir / "astrbot_plugin_dafeiyu_pet_config.json")
        pet_cfg.update(
            {
                "port": cfg.modules.desktop_pet.pet_bridge_port,
                "user_id": cfg.identity.owner_qqs[0] if cfg.identity.owner_qqs else "",
                "platform_id": plat_id,
                "mirror_to_qq": cfg.modules.desktop_pet.mirror_to_qq,
                "whisper_enable": cfg.modules.desktop_pet.whisper_enable,
                "host_url": f"http://127.0.0.1:{cfg.modules.desktop_pet.pet_host_port}/dsh-pet-7340",
            }
        )

        # 12. dafeiyu_petlink (pet <-> QQ short-term sync)
        petlink_cfg = _read_json_safe(cdir / "astrbot_plugin_dafeiyu_petlink_config.json")
        petlink_cfg.update(
            {
                "owner_session": owner_umos[0] if owner_umos else "",
                "pet_session_id": petlink_cfg.get("pet_session_id") or "desk-pet",
                "redirect_reminders": True,
                "pet_tts_off": True,
                "pet_one_bubble": True,
            }
        )

        outputs = {
            ("dafeiyu_clean", "astrbot_plugin_dafeiyu_clean_config.json"): clean_cfg,
            ("fish_heart", "astrbot_plugin_fish_heart_config.json"): fh_cfg,
            ("livingmemory", "astrbot_plugin_livingmemory_config.json"): lm_cfg,
            ("dafeiyu_web", "astrbot_plugin_dafeiyu_web_config.json"): web_cfg,
            ("dafeiyu_chat_archive", "astrbot_plugin_chat_archive_config.json"): archive_cfg,
            ("dafeiyu_signature", "astrbot_plugin_dafeiyu_signature_config.json"): sig_cfg,
            ("dafeiyu_bili", "astrbot_plugin_dafeiyu_bili_config.json"): bili_cfg,
            ("vision", "astrbot_plugin_vision_config.json"): vis_cfg,
            ("dafeiyu_stickers", "astrbot_plugin_dafeiyu_stickers_config.json"): stk_cfg,
            ("dafeiyu_dsh", "astrbot_plugin_dafeiyu_dsh_config.json"): dsh_cfg,
            ("dafeiyu_pet", "astrbot_plugin_dafeiyu_pet_config.json"): pet_cfg,
            ("dafeiyu_petlink", "astrbot_plugin_dafeiyu_petlink_config.json"): petlink_cfg,
        }
        from .schema_registry import _deep_merge_dict

        ov_all = cfg.plugin_overrides or {}
        for (pid, fname), obj in outputs.items():
            ov = ov_all.get(pid)
            final_obj = _deep_merge_dict(obj, ov) if isinstance(ov, dict) and ov else obj
            # Keep secret-injected fields authoritative from SecretsStore
            if pid == "dafeiyu_web":
                final_obj["keenable_api_key"] = self.secrets.get_secret("DFY_KEENABLE_API_KEY")
            target = cdir / fname
            if _atomic_write_bytes(target, _json_utf8_sig(final_obj)):
                changed.append(f"astrbot/data/config/{fname}")
        return changed

    def _compute_inactivated_plugins(self, cfg: EcosystemConfig) -> list[str]:
        disabled: list[str] = []
        if not cfg.memory.enabled:
            disabled.append("data.plugins.astrbot_plugin_livingmemory.main")
        if not cfg.memory.chat_archive_enabled:
            disabled.append("data.plugins.astrbot_plugin_chat_archive.main")
        if not cfg.emotion.enabled:
            disabled.append("data.plugins.astrbot_plugin_fish_heart.main")
        if not cfg.emotion.signature_enabled:
            disabled.append("data.plugins.astrbot_plugin_dafeiyu_signature.main")
        for mod_key, plug_names in OPTIONAL_PLUGIN_MAP.items():
            mod_obj = getattr(cfg.modules, mod_key)
            if not mod_obj.enabled:
                for pn in plug_names:
                    disabled.append(f"data.plugins.{pn}.main")
        return sorted(set(disabled))

    def _sync_astrbot_db_and_prefs(self, cfg: EcosystemConfig) -> list[str]:
        changed: list[str] = []
        disabled = self._compute_inactivated_plugins(cfg)
        persona_text = self._load_persona_text(cfg)

        # 1. Sync shared_preferences.json (legacy fallback)
        sp_path = self.paths.astrbot_data / "shared_preferences.json"
        sp = _read_json_safe(sp_path)
        sp["inactivated_plugins"] = disabled
        if _atomic_write_bytes(sp_path, _json_utf8(sp)):
            changed.append("astrbot/data/shared_preferences.json")

        # 2. Sync data_v4.db (authoritative source in AstrBot v4)
        db_path = self.paths.astrbot_db
        db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(db_path), timeout=15)
        try:
            cur = conn.cursor()
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS preferences (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    scope TEXT NOT NULL,
                    scope_id TEXT NOT NULL,
                    key TEXT NOT NULL,
                    value TEXT NOT NULL,
                    created_at TEXT,
                    updated_at TEXT
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS personas (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    persona_id TEXT UNIQUE NOT NULL,
                    system_prompt TEXT NOT NULL,
                    begin_dialogs TEXT,
                    tools TEXT,
                    created_at TEXT,
                    updated_at TEXT
                )
                """
            )
            now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            pref_val = json.dumps({"val": disabled}, ensure_ascii=False)
            row = cur.execute(
                "SELECT id, value FROM preferences WHERE scope='global' AND scope_id='global' AND key='inactivated_plugins'"
            ).fetchone()
            if row is None:
                cur.execute(
                    "INSERT INTO preferences(scope, scope_id, key, value, created_at, updated_at) VALUES('global','global','inactivated_plugins',?,?,?)",
                    (pref_val, now_iso, now_iso),
                )
                changed.append("astrbot/data/data_v4.db:preferences")
            elif row[1] != pref_val:
                cur.execute(
                    "UPDATE preferences SET value=?, updated_at=? WHERE id=?",
                    (pref_val, now_iso, row[0]),
                )
                changed.append("astrbot/data/data_v4.db:preferences")

            if persona_text:
                persona_id = (cfg.character.persona_id or "dfy_primary").strip() or "dfy_primary"
                prow = cur.execute(
                    "SELECT id, system_prompt FROM personas WHERE persona_id=?",
                    (persona_id,),
                ).fetchone()
                if prow is None:
                    cur.execute(
                        "INSERT INTO personas(persona_id, system_prompt, begin_dialogs, tools, created_at, updated_at) VALUES(?, ?, '[]', '[]', ?, ?)",
                        (persona_id, persona_text, now_iso, now_iso),
                    )
                    changed.append("astrbot/data/data_v4.db:personas")
                elif prow[1] != persona_text:
                    cur.execute(
                        "UPDATE personas SET system_prompt=?, updated_at=? WHERE id=?",
                        (persona_text, now_iso, prow[0]),
                    )
                    changed.append("astrbot/data/data_v4.db:personas")
            conn.commit()
        finally:
            conn.close()
        return changed

    def _compile_llama_swap(self, cfg: EcosystemConfig) -> bool:
        llama_bin = self.paths.llama_dir / "bin" / "llama-server.exe"
        models_dir = self.paths.llama_dir / "models"
        doc: dict[str, Any] = {
            "healthCheckTimeout": 180,
            "logLevel": "info",
            "startPort": 11450,
            "groups": {
                "cpu-retrieval": {
                    "persistent": True,
                    "swap": False,
                    "exclusive": False,
                    "members": ["qwen3-embedding-0.6b", "bge-reranker-v2-m3"],
                }
            },
            "models": {
                "qwen3-embedding-0.6b": {
                    "aliases": ["qwen3-embedding:0.6b", "bge-m3", "bge-m3:latest"],
                    "cmd": (
                        f'"{llama_bin}" --model "{models_dir / "Qwen3-Embedding-0.6B-Q8_0.gguf"}" '
                        "--embeddings --pooling last --ctx-size 8192 --ubatch-size 2048 --batch-size 2048 "
                        f"--n-gpu-layers 0 --threads {cfg.hub.llama_cpu_threads} --host 127.0.0.1 --port ${{PORT}}"
                    ),
                    "checkEndpoint": "/health",
                },
                "bge-reranker-v2-m3": {
                    "aliases": ["qwen3-reranker-0.6b", "reranker"],
                    "cmd": (
                        f'"{llama_bin}" --model "{models_dir / "bge-reranker-v2-m3-Q8_0.gguf"}" '
                        "--reranking --pooling rank --ctx-size 4096 --ubatch-size 2048 --batch-size 2048 "
                        f"--n-gpu-layers 0 --threads {cfg.hub.llama_cpu_threads} --host 127.0.0.1 --port ${{PORT}}"
                    ),
                    "checkEndpoint": "/health",
                },
            },
        }
        raw = yaml.safe_dump(doc, allow_unicode=True, sort_keys=False).encode("utf-8")
        return _atomic_write_bytes(self.paths.llama_swap_yaml, raw)

    def _compile_voice_proxy_config(self, cfg: EcosystemConfig) -> bool:
        vp = {
            "box_root": str(self.paths.root),
            "mode": cfg.voice.mode,
            "proxy_port": cfg.voice.proxy_port,
            "breeze_port": cfg.voice.breeze_port,
            "asr_port": cfg.voice.asr_port,
            "breeze_exe": str(self.paths.voice_runtime_dir / "tts" / "breeze-server.exe"),
            "breeze_model": str(self.paths.voice_runtime_dir / "models" / "breeze-tts-2-q8_0.gguf"),
            "voices_dir": str(self.paths.voices_dir),
            "default_voice": cfg.voice.breeze_voice_name or "default",
            "breeze_idle_unload_sec": cfg.voice.breeze_idle_unload_sec,
            "breeze_start_timeout_sec": cfg.voice.breeze_start_timeout_sec,
            "asr_enabled": cfg.voice.asr_enabled,
            "asr_dir": str(self.paths.voice_runtime_dir / "asr"),
            "asr_meta_path": str(self.paths.logs_dir / "last-asr-meta.json"),
            "llama_swap_base_url": "http://127.0.0.1:11434",
            "protected_models": ["bge-m3", "qwen3-embedding", "bge-reranker", "qwen3-reranker"],
            "cloud_tts_base_url": cfg.voice.cloud_tts_base_url,
            "cloud_tts_model": cfg.voice.cloud_tts_model,
            "cloud_tts_voice": cfg.voice.cloud_tts_voice,
        }
        return _atomic_write_bytes(self.paths.voice_proxy_config, _json_utf8(vp))

    def _compile_snowluma_config(self, cfg: EcosystemConfig, onebot_token: str) -> bool:
        if cfg.protocol.mode != "managed_snowluma" or not cfg.identity.bot_qq:
            return False
        dst = self.paths.snowluma_dir / "config" / f"onebot_{cfg.identity.bot_qq}.json"
        existing = _read_json_safe(dst)
        payload = {
            **existing,
            "mode": existing.get("mode") or "snapshot",
            "networks": {
                "httpServers": [
                    {
                        "name": "http-default",
                        "accessToken": onebot_token,
                        "messageFormat": "array",
                        "reportSelfMessage": False,
                        "host": "127.0.0.1",
                        "port": cfg.protocol.snowluma_http_port,
                        "path": "/",
                        "enableWebSocket": False,
                        "enableSse": False,
                    }
                ],
                "httpClients": [],
                "wsServers": [
                    {
                        "name": "ws-default",
                        "accessToken": onebot_token,
                        "messageFormat": "array",
                        "reportSelfMessage": False,
                        "host": "127.0.0.1",
                        "port": cfg.protocol.snowluma_ws_port,
                        "path": "/",
                        "role": "Universal",
                    }
                ],
                "wsClients": [
                    {
                        "name": "AstrBot",
                        "accessToken": onebot_token,
                        "messageFormat": "array",
                        "reportSelfMessage": False,
                        "url": f"ws://{cfg.protocol.onebot_ws_host}:{cfg.protocol.onebot_ws_port}/ws",
                        "role": "Universal",
                        "reconnectIntervalMs": 5000,
                    }
                ],
            },
            "statusCommand": existing.get("statusCommand") or {"enabled": True, "swallow": False, "cooldownSeconds": 5, "trigger": "#sl"},
            "historySync": existing.get("historySync") or {"enabled": False},
            "notifications": existing.get("notifications") or {"channelIds": []},
        }
        return _atomic_write_bytes(dst, _json_utf8(payload))

    def compile_all(self, cfg: EcosystemConfig) -> dict[str, Any]:
        self.paths.ensure_userdata_layout()
        onebot_token = self.secrets.ensure_onebot_token()
        style = self._load_style_overrides(cfg)

        changed_files: list[str] = []
        affected_services: set[str] = set()

        if self._compile_cmd_config(cfg, onebot_token):
            changed_files.append("astrbot/data/cmd_config.json")
            affected_services.add("astrbot")

        plug_changes = self._compile_plugin_configs(cfg, style)
        if plug_changes:
            changed_files.extend(plug_changes)
            # dafeiyu_clean / fish_heart hot-reload json, others may need astrbot reload
            if any("dafeiyu_clean" not in p and "fish_heart" not in p for p in plug_changes):
                affected_services.add("astrbot")
            else:
                affected_services.add("hot")

        db_changes = self._sync_astrbot_db_and_prefs(cfg)
        if db_changes:
            changed_files.extend(db_changes)
            affected_services.add("astrbot")

        if self._compile_llama_swap(cfg):
            changed_files.append("runtime/llama/llama-swap.yaml")
            if cfg.models.slots.embedding.backend == "local_llama_swap" or cfg.models.slots.reranker.enabled:
                affected_services.add("llama")

        if self._compile_voice_proxy_config(cfg):
            changed_files.append("runtime/voice/voice_proxy_config.json")
            if cfg.voice.mode != "disabled" or cfg.voice.asr_enabled:
                affected_services.add("voice")

        if self._compile_snowluma_config(cfg, onebot_token):
            changed_files.append(f"runtime/snowluma/config/onebot_{cfg.identity.bot_qq}.json")
            affected_services.add("snowluma")

        return {
            "compiled_at": datetime.now().isoformat(timespec="seconds"),
            "changed_files": changed_files,
            "affected_services": sorted(affected_services),
            "inactivated_plugins": self._compute_inactivated_plugins(cfg),
        }
