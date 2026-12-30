"""Non-intrusive service health probes, 8-check doctor engine, and token/cost ledger."""

from __future__ import annotations

import json
import socket
import sqlite3
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any

from .ssot.paths import BoxPaths
from .ssot.schema import EcosystemConfig
from .ssot.secrets_store import SecretsStore


def _tcp_open(port: int, host: str = "127.0.0.1", timeout: float = 0.25) -> bool:
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def _probe_voice_health_safe(proxy_port: int) -> dict[str, Any]:
    """Read 8137 /health WITHOUT ever touching 8138 Breeze directly (prevents accidental GPU wake)."""
    url = f"http://127.0.0.1:{proxy_port}/health"
    try:
        req = urllib.request.Request(url, method="GET")
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=0.6) as resp:
            if resp.status == 200:
                return json.loads(resp.read().decode("utf-8", errors="replace"))
    except Exception:
        pass
    return {}


def get_ports_health(cfg: EcosystemConfig, active_port: int | None = None) -> dict[str, Any]:
    hub_port = int(active_port or cfg.hub.port)
    services: list[dict[str, Any]] = [
        {"id": "hub", "name": f"{hub_port} 控制与调试中心", "port": hub_port, "required": True, "online": True, "note": "当前运行中"},
        {"id": "astrbot_http", "name": "AstrBot HTTP", "port": cfg.hub.astrbot_http_port, "required": True, "online": _tcp_open(cfg.hub.astrbot_http_port)},
        {"id": "astrbot_ws", "name": "OneBot v11 WS", "port": cfg.protocol.onebot_ws_port, "required": True, "online": _tcp_open(cfg.protocol.onebot_ws_port)},
    ]

    if cfg.protocol.mode == "managed_snowluma":
        for sid, sname, port in (
            ("snowluma_http", "SnowLuma HTTP", cfg.protocol.snowluma_http_port),
            ("snowluma_ws", "SnowLuma WS", cfg.protocol.snowluma_ws_port),
            ("snowluma_webui", "SnowLuma WebUI", cfg.protocol.snowluma_webui_port),
        ):
            services.append({"id": sid, "name": sname, "port": port, "required": True, "online": _tcp_open(port)})

    if cfg.models.slots.embedding.backend == "local_llama_swap" or cfg.models.slots.reranker.enabled:
        services.append({"id": "llama_swap", "name": "llama-swap 本地检索", "port": 11434, "required": True, "online": _tcp_open(11434)})

    if cfg.voice.mode == "local_breeze" or cfg.voice.asr_enabled:
        vp_up = _tcp_open(cfg.voice.proxy_port)
        vp_info = _probe_voice_health_safe(cfg.voice.proxy_port) if vp_up else {}
        breeze_state = str(vp_info.get("breeze_state") or vp_info.get("state") or ("idle" if vp_up else "offline"))
        services.append({"id": "voice_proxy", "name": "语音代理 + 显存租约", "port": cfg.voice.proxy_port, "required": True, "online": vp_up, "note": f"breeze={breeze_state}"})
        services.append({"id": "breeze_tts", "name": "Breeze TTS (按需卸卡)", "port": cfg.voice.breeze_port, "required": False, "online": breeze_state == "running", "note": f"state={breeze_state} (安全不误唤醒)"})
        if cfg.voice.asr_enabled:
            services.append({"id": "sensevoice_asr", "name": "SenseVoice CPU ASR", "port": cfg.voice.asr_port, "required": True, "online": _tcp_open(cfg.voice.asr_port)})

    if cfg.modules.desktop_pet.enabled:
        services.append({"id": "pet_host", "name": "双桌宠桌面宿主", "port": cfg.modules.desktop_pet.pet_host_port, "required": False, "online": _tcp_open(cfg.modules.desktop_pet.pet_host_port), "note": "托盘打开 3091"})
        services.append({"id": "pet_bridge", "name": "桌宠对话桥", "port": cfg.modules.desktop_pet.pet_bridge_port, "required": False, "online": _tcp_open(cfg.modules.desktop_pet.pet_bridge_port)})

    req_list = [s for s in services if s["required"]]
    req_up = sum(1 for s in req_list if s["online"])
    return {
        "checked_at": datetime.now().isoformat(timespec="seconds"),
        "required_online": req_up,
        "required_total": len(req_list),
        "all_required_online": req_up == len(req_list),
        "services": services,
    }


def _sqlite_quick_check(db_path: Path) -> tuple[bool, str]:
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
        try:
            row = conn.execute("PRAGMA quick_check").fetchone()
            res = str(row[0]) if row else "empty"
            return res.lower() == "ok", res
        finally:
            conn.close()
    except Exception as exc:
        return False, str(exc)


def run_doctor(paths: BoxPaths, cfg: EcosystemConfig, secrets: SecretsStore) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []

    # 1. SSOT schema & YAML
    checks.append({
        "id": "ssot_config",
        "name": "SSOT 配置校验 (ecosystem.yaml)",
        "status": "PASS" if paths.ecosystem_yaml.is_file() else "WARN",
        "detail": str(paths.ecosystem_yaml) if paths.ecosystem_yaml.is_file() else "尚未初始化，请完成开箱向导",
    })

    # 2. Secrets readiness
    sec = secrets.status_summary()
    has_any_llm_key = any(
        sec.get(k, {}).get("configured")
        for k in ("DFY_PRIMARY_API_KEY", "DFY_DASHSCOPE_API_KEY", "DFY_DEEPSEEK_API_KEY", "DFY_OPENROUTER_API_KEY", "DFY_SILICONFLOW_API_KEY", "DFY_CUSTOM_API_KEY")
    )
    checks.append({
        "id": "secrets_ready",
        "name": "密钥隔离仓就绪度",
        "status": "PASS" if has_any_llm_key else "WARN",
        "detail": "已录入主模型 API Key（只写不回显）" if has_any_llm_key else "尚未录入模型 API Key（沙盒仍可干跑）",
    })

    # 3. Persona readiness
    persona_p = paths.resolve_rel(cfg.character.persona_file)
    p_len = len(persona_p.read_text(encoding="utf-8", errors="replace").strip()) if persona_p.is_file() else 0
    checks.append({
        "id": "persona_file",
        "name": "私有角色人设文件",
        "status": "PASS" if p_len > 20 else "WARN",
        "detail": f"{persona_p.name} ({p_len} 字符)",
    })

    # 4. Compiled downstream configs
    cmd_ok = paths.astrbot_cmd_config.is_file() and paths.astrbot_cmd_config.read_bytes().startswith(b"\xef\xbb\xbf")
    checks.append({
        "id": "compiled_configs",
        "name": "下游原生配置同步与编码 (utf-8-sig)",
        "status": "PASS" if cmd_ok else "WARN",
        "detail": "cmd_config.json 已编译且编码合法" if cmd_ok else "尚未执行 SSOT 编译同步",
    })

    # 5. SQLite databases integrity
    db_files: list[Path] = []
    for base in (paths.db_dir, paths.astrbot_data):
        if base.is_dir():
            db_files.extend(sorted(base.rglob("*.db")))
    bad_dbs = []
    for dbf in db_files:
        ok, msg = _sqlite_quick_check(dbf)
        if not ok:
            bad_dbs.append(f"{dbf.name}: {msg}")
    checks.append({
        "id": "sqlite_integrity",
        "name": "SQLite 数据库一致性体检",
        "status": "PASS" if not bad_dbs else "FAIL",
        "detail": f"{len(db_files)}/{len(db_files)} 库 quick_check OK" if not bad_dbs else "; ".join(bad_dbs[:5]),
    })

    # 6. Active plugins & vendored licenses
    plug_count = sum(1 for p in paths.engine_plugins.rglob("metadata.yaml")) if paths.engine_plugins.is_dir() else 0
    checks.append({
        "id": "engine_plugins",
        "name": "引擎插件目录完整性",
        "status": "PASS" if plug_count >= 10 else "WARN",
        "detail": f"检测到 {plug_count} 个已解耦插件包",
    })

    # 7. Ports health (non-intrusive)
    ph = get_ports_health(cfg)
    checks.append({
        "id": "ports_health",
        "name": "活跃端口状态（防误唤醒 8138）",
        "status": "PASS" if ph["all_required_online"] else "WARN",
        "detail": f"必需端口 {ph['required_online']}/{ph['required_total']} 在线",
    })

    # 8. Privacy guard check on engine/
    try:
        from engine.scripts.privacy_guard import scan as privacy_scan

        vs = privacy_scan(paths.root, mode="repo")
        checks.append({
            "id": "privacy_guard",
            "name": "开源防泄露与编码门禁",
            "status": "PASS" if not vs else "FAIL",
            "detail": "0 违规（仓库可安全提交/发版）" if not vs else f"发现 {len(vs)} 处违规: {vs[0]}",
        })
    except Exception as exc:
        checks.append({
            "id": "privacy_guard",
            "name": "开源防泄露与编码门禁",
            "status": "WARN",
            "detail": f"跳过: {exc}",
        })

    passed = sum(1 for c in checks if c["status"] == "PASS")
    failed = sum(1 for c in checks if c["status"] == "FAIL")
    warned = sum(1 for c in checks if c["status"] == "WARN")
    return {
        "checked_at": datetime.now().isoformat(timespec="seconds"),
        "summary": {"total": len(checks), "pass": passed, "warn": warned, "fail": failed},
        "checks": checks,
    }


def read_usage_summary(paths: BoxPaths, limit_lines: int = 5000) -> dict[str, Any]:
    usage_file = paths.logs_dir / "model-usage.jsonl"
    by_model: dict[str, dict[str, Any]] = {}
    total_calls = 0
    total_in = 0
    total_cached = 0
    total_out = 0

    if usage_file.is_file():
        lines = usage_file.read_text(encoding="utf-8", errors="replace").splitlines()[-limit_lines:]
        for ln in lines:
            if not ln.strip():
                continue
            try:
                rec = json.loads(ln)
            except Exception:
                continue
            model = str(rec.get("model") or rec.get("provider_id") or rec.get("provider") or "unknown")
            cached = int(rec.get("cached_tokens") or rec.get("cache_read_tokens") or rec.get("input_cached") or 0)
            if "input_tokens" in rec or "prompt_tokens" in rec:
                inp = int(rec.get("input_tokens") or rec.get("prompt_tokens") or 0)
            else:
                inp = int(rec.get("input_other") or 0) + cached
            out = int(rec.get("output_tokens") or rec.get("completion_tokens") or rec.get("output") or 0)
            slot = by_model.setdefault(model, {"calls": 0, "input_tokens": 0, "cached_tokens": 0, "output_tokens": 0})
            slot["calls"] += 1
            slot["input_tokens"] += inp
            slot["cached_tokens"] += cached
            slot["output_tokens"] += out
            total_calls += 1
            total_in += inp
            total_cached += cached
            total_out += out

    cache_rate = round((total_cached / total_in) * 100, 1) if total_in > 0 else 0.0
    return {
        "total_calls": total_calls,
        "input_tokens": total_in,
        "cached_tokens": total_cached,
        "output_tokens": total_out,
        "cache_hit_pct": cache_rate,
        "by_model": by_model,
    }
