"""Independent 3091 Unified Control & Debug Hub (FastAPI, pure 127.0.0.1 loopback)."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Callable

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from engine import __version__
from .balance_refresher import refresh_balances_now
from .events import EventBus
from .health import get_ports_health, read_usage_summary, run_doctor
from .lab import DebugLabEngine
from .live_views import (
    apply_growth_action,
    apply_heart_action,
    apply_pet_control,
    delete_memory_item,
    get_autostart_status,
    get_gdrive_backup_status,
    list_and_tail_logs,
    list_memory_items,
    list_videos,
    list_voices,
    read_billing_view,
    read_gpu_and_local_models,
    read_growth_view,
    read_heart_view,
    read_pet_status,
    read_playbooks,
    resolve_video_asset,
    run_gdrive_backup,
    save_playbooks,
    search_chat_archive,
    set_autostart,
    test_provider_connection,
    unload_breeze_safe,
    update_memory_item,
)
from .security import HubSecurity
from .ssot.manager import SSOTManager


class PatchRequest(BaseModel):
    patch: dict[str, Any]
    reason: str = "ui-edit"
    compile_downstream: bool = True
    confirm_high_privilege: bool = False


class PresetRequest(BaseModel):
    preset_id: str
    base_provider: str = "dashscope"
    use_local_cpu_retrieval: bool = False


class SecretsRequest(BaseModel):
    updates: dict[str, str | None]


class PromptUpdateRequest(BaseModel):
    content: str
    reason: str = "prompt-edit"


class ModuleToggleRequest(BaseModel):
    enabled: bool
    confirm_high_privilege: bool = False


class WizardCompleteRequest(BaseModel):
    bot_qq: str = ""
    owner_qqs: list[str] = Field(default_factory=list)
    protocol_mode: str = "managed_snowluma"
    preset_id: str = "single_key_minimal"
    base_provider: str = "dashscope"
    primary_api_key: str = ""
    persona_text: str = ""
    display_name: str = ""
    enable_local_retrieval: bool = False
    enable_voice: bool = False
    enable_media: bool = False
    enable_stickers: bool = False


class SimulateRequest(BaseModel):
    message: str
    dry_run: bool = False
    simulated_hour: int | None = None
    simulated_mood: str = "calm"
    persona_override: str | None = None
    history: list[dict[str, str]] = Field(default_factory=list)


class ProbeRequest(BaseModel):
    payload: dict[str, Any] = Field(default_factory=dict)


class PublishEventRequest(BaseModel):
    type: str = "status"
    data: dict[str, Any] = Field(default_factory=dict)


class PluginConfigUpdateRequest(BaseModel):
    values: dict[str, Any]
    reason: str = ""
    confirm_high_privilege: bool = False


class ActionRequest(BaseModel):
    action: str
    payload: dict[str, Any] = Field(default_factory=dict)


class MemoryUpdateRequest(BaseModel):
    text: str
    importance: float | None = None


class PlaybooksUpdateRequest(BaseModel):
    playbooks: dict[str, Any]


class ProviderTestRequest(BaseModel):
    provider_id: str


class GDriveBackupRequest(BaseModel):
    target_dir: str = ""
    subfolder: str = ""


def create_app(
    root_override: str | Path | None = None,
    service_restart_hook: Callable[[str], dict[str, Any]] | None = None,
    active_port: int | None = None,
) -> FastAPI:
    mgr = SSOTManager(root_override=root_override)
    mgr.paths.ensure_userdata_layout()
    mgr.secrets.ensure_debug_token()

    cfg0 = mgr.load()
    security = HubSecurity(get_debug_token=mgr.secrets.ensure_debug_token)
    bus = EventBus(max_clients=cfg0.hub.sse_max_clients)
    lab = DebugLabEngine(mgr)

    app = FastAPI(
        title="DaFeiYu-Box 3091 Control & Debug Hub",
        version=__version__,
        description="Loopback-only Unified Configuration (SSOT), Unpolluted Debug Lab, and Standardized Agent Debug API.",
    )

    web_dir = Path(__file__).resolve().parent / "web"
    if web_dir.is_dir():
        app.mount("/static", StaticFiles(directory=str(web_dir)), name="static")

    def auth_read(request: Request) -> str:
        return security.verify_api_request(request, require_csrf_on_cookie=False)

    def auth_write(request: Request) -> str:
        return security.verify_api_request(request, require_csrf_on_cookie=True)

    _FAVICON_SVG = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
        '<rect width="64" height="64" rx="8" fill="#0047AB"/>'
        '<text x="32" y="42" text-anchor="middle" font-family="monospace" font-weight="800" font-size="24" fill="#FFFFFF">DFY</text>'
        '</svg>'
    )

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon():
        return Response(content=_FAVICON_SVG, media_type="image/svg+xml", headers={"Cache-Control": "public, max-age=86400"})

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request, response: Response):
        security.issue_browser_cookie(request, response)
        idx = web_dir / "index.html"
        if idx.is_file():
            return HTMLResponse(idx.read_text(encoding="utf-8"), headers=dict(response.headers))
        return HTMLResponse("<h1>DaFeiYu-Box 3091 Hub</h1>", headers=dict(response.headers))

    @app.get("/api/v1/status")
    def api_status(request: Request, _auth: str = Depends(auth_read)):
        cfg = mgr.load()
        eff_port = int(active_port or request.url.port or cfg.hub.port)
        return {
            "version": __version__,
            "initialized": mgr.is_initialized(),
            "active_port": eff_port,
            "box_root": str(mgr.paths.root),
            "debug_token_path": str(mgr.paths.debug_token_file),
            "ports": get_ports_health(cfg, active_port=eff_port),
            "secrets": mgr.secrets.status_summary(),
            "sse_clients": bus.client_count,
        }

    @app.get("/api/v1/health")
    def api_health(request: Request, _auth: str = Depends(auth_read)):
        cfg = mgr.load()
        eff_port = int(active_port or request.url.port or cfg.hub.port)
        return get_ports_health(cfg, active_port=eff_port)

    @app.post("/api/v1/doctor")
    def api_doctor(_auth: str = Depends(auth_write)):
        res = run_doctor(mgr.paths, mgr.load(), mgr.secrets)
        bus.publish("doctor", res["summary"])
        return res

    @app.get("/api/v1/schema")
    def api_schema(_auth: str = Depends(auth_read)):
        return mgr.get_schema_and_templates()

    @app.get("/api/v1/config")
    def api_get_config(_auth: str = Depends(auth_read)):
        return {
            "initialized": mgr.is_initialized(),
            "config": mgr.load().model_dump(mode="json"),
            "secrets": mgr.secrets.status_summary(),
        }

    @app.post("/api/v1/config/preview")
    def api_preview_config(body: PatchRequest, _auth: str = Depends(auth_read)):
        try:
            return mgr.preview_patch(body.patch)
        except Exception as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.post("/api/v1/config/patch")
    def api_patch_config(body: PatchRequest, _auth: str = Depends(auth_write)):
        try:
            res = mgr.apply_patch(
                body.patch,
                reason=body.reason,
                compile_downstream=body.compile_downstream,
                confirm_high_privilege=body.confirm_high_privilege,
            )
            bus.publish("config_updated", {"reason": body.reason, "affected": res["compile"].get("affected_services", [])})
            return res
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.post("/api/v1/config/preset")
    def api_apply_preset(body: PresetRequest, _auth: str = Depends(auth_write)):
        try:
            res = mgr.apply_preset(body.preset_id, body.base_provider, body.use_local_cpu_retrieval)
            bus.publish("preset_applied", {"preset": body.preset_id})
            return res
        except Exception as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.get("/api/v1/config/snapshots")
    def api_list_snapshots(_auth: str = Depends(auth_read)):
        return {"snapshots": mgr.snapshots.list_snapshots()}

    @app.post("/api/v1/config/snapshots/{snap_id}/rollback")
    def api_rollback(snap_id: str, _auth: str = Depends(auth_write)):
        try:
            res = mgr.rollback(snap_id)
            bus.publish("config_rolled_back", {"snapshot": snap_id})
            return res
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/v1/config/export")
    def api_export_share_pack(_auth: str = Depends(auth_read)):
        return mgr.export_share_pack()

    @app.get("/api/v1/secrets")
    def api_get_secrets(_auth: str = Depends(auth_read)):
        return {"secrets": mgr.secrets.status_summary()}

    @app.post("/api/v1/secrets")
    def api_update_secrets(body: SecretsRequest, _auth: str = Depends(auth_write)):
        try:
            summary = mgr.secrets.update_secrets(body.updates)
            compile_res = mgr.compiler.compile_all(mgr.load()) if mgr.is_initialized() else {}
            bus.publish("secrets_updated", {"keys": list(body.updates.keys())})
            return {"ok": True, "secrets": summary, "compile": compile_res}
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.get("/api/v1/prompts/{name}")
    def api_get_prompt(name: str, _auth: str = Depends(auth_read)):
        try:
            return mgr.get_prompt(name)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.put("/api/v1/prompts/{name}")
    def api_put_prompt(name: str, body: PromptUpdateRequest, _auth: str = Depends(auth_write)):
        try:
            res = mgr.update_prompt(name, body.content, reason=body.reason)
            bus.publish("prompt_updated", {"name": name, "chars": res["chars"]})
            return res
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.post("/api/v1/wizard/complete")
    def api_wizard_complete(body: WizardCompleteRequest, _auth: str = Depends(auth_write)):
        mgr.ensure_initialized()
        if body.primary_api_key.strip():
            key_env = "DFY_DASHSCOPE_API_KEY" if body.preset_id == "multi_slot_flagship" else "DFY_PRIMARY_API_KEY"
            mgr.secrets.update_secrets({key_env: body.primary_api_key.strip(), "DFY_PRIMARY_API_KEY": body.primary_api_key.strip()})
        if body.persona_text.strip():
            mgr.update_prompt("persona", body.persona_text, reason="wizard-init")
        mgr.apply_preset(body.preset_id, body.base_provider, body.enable_local_retrieval)
        res = mgr.apply_patch(
            {
                "identity": {"bot_qq": body.bot_qq, "owner_qqs": body.owner_qqs},
                "protocol": {"mode": body.protocol_mode},
                "character": {"display_name": body.display_name},
                "voice": {"mode": "local_breeze" if body.enable_voice else "disabled", "asr_enabled": body.enable_voice},
                "modules": {
                    "media": {"enabled": body.enable_media},
                    "stickers": {"enabled": body.enable_stickers},
                },
            },
            reason="wizard-complete",
        )
        doc = run_doctor(mgr.paths, mgr.load(), mgr.secrets)
        bus.publish("wizard_completed", {"doctor": doc["summary"]})
        return {"ok": True, "apply": res, "doctor": doc}

    @app.get("/api/v1/modules")
    def api_list_modules(_auth: str = Depends(auth_read)):
        mp = mgr.paths.manifests / "modules.json"
        manifest = json.loads(mp.read_text(encoding="utf-8")) if mp.is_file() else {"modules": []}
        cfg = mgr.load()
        enabled_map = {
            "local-retrieval-cpu": cfg.models.slots.embedding.backend == "local_llama_swap",
            "voice-pack": cfg.voice.mode != "disabled" or cfg.voice.asr_enabled,
            "media-pack": cfg.modules.media.enabled,
            "sticker-pack": cfg.modules.stickers.enabled,
            "pc-control-pack": cfg.modules.pc_control.enabled,
        }
        enriched = []
        for m in manifest.get("modules", []):
            mid = m["id"]
            assets = m.get("assets", [])
            present = sum(1 for a in assets if (mgr.paths.root / a["install_path"]).exists())
            enriched.append({
                **m,
                "enabled": enabled_map.get(mid, False),
                "assets_installed": present,
                "assets_total": len(assets),
            })
        return {"core": manifest.get("core", {}), "modules": enriched}

    @app.post("/api/v1/modules/{mod_id}/toggle")
    def api_toggle_module(mod_id: str, body: ModuleToggleRequest, _auth: str = Depends(auth_write)):
        patch: dict[str, Any] = {}
        if mod_id == "local-retrieval-cpu":
            patch = {
                "models": {
                    "slots": {
                        "embedding": {"backend": "local_llama_swap" if body.enabled else "cloud_api"},
                        "reranker": {"enabled": body.enabled},
                    }
                }
            }
        elif mod_id == "voice-pack":
            patch = {"voice": {"mode": "local_breeze" if body.enabled else "disabled", "asr_enabled": body.enabled}}
        elif mod_id == "media-pack":
            patch = {"modules": {"media": {"enabled": body.enabled}}}
        elif mod_id == "sticker-pack":
            patch = {"modules": {"stickers": {"enabled": body.enabled}}}
        elif mod_id == "pc-control-pack":
            patch = {"modules": {"pc_control": {"enabled": body.enabled}}}
        else:
            raise HTTPException(status_code=404, detail=f"Unknown module: {mod_id}")

        try:
            res = mgr.apply_patch(
                patch,
                reason=f"module-{mod_id}-{'on' if body.enabled else 'off'}",
                confirm_high_privilege=body.confirm_high_privilege,
            )
            bus.publish("module_toggled", {"module": mod_id, "enabled": body.enabled})
            return res
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc

    @app.get("/api/v1/usage")
    def api_usage(_auth: str = Depends(auth_read)):
        return read_usage_summary(mgr.paths)

    @app.get("/api/v1/plugins/schemas")
    def api_plugin_schemas(_auth: str = Depends(auth_read)):
        return mgr.get_plugin_schemas()

    @app.post("/api/v1/plugins/{plugin_id}/config")
    def api_update_plugin_config(plugin_id: str, body: PluginConfigUpdateRequest, _auth: str = Depends(auth_write)):
        try:
            res = mgr.update_plugin_config(
                plugin_id,
                body.values,
                reason=body.reason or f"plugin-{plugin_id}",
                confirm_high_privilege=body.confirm_high_privilege,
            )
            bus.publish("plugin_config_updated", {"plugin": plugin_id})
            return res
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.get("/api/v1/heart")
    def api_heart(_auth: str = Depends(auth_read)):
        return read_heart_view(mgr.paths)

    @app.post("/api/v1/heart/action")
    def api_heart_action(body: ActionRequest, _auth: str = Depends(auth_write)):
        try:
            res = apply_heart_action(mgr.paths, body.action, body.payload)
            bus.publish("heart_action", {"action": body.action})
            return res
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/v1/growth")
    def api_growth(_auth: str = Depends(auth_read)):
        return read_growth_view(mgr.paths)

    @app.post("/api/v1/growth/action")
    def api_growth_action(body: ActionRequest, _auth: str = Depends(auth_write)):
        try:
            res = apply_growth_action(mgr.paths, body.action, body.payload)
            bus.publish("growth_action", {"action": body.action})
            return res
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/v1/memory/items")
    def api_memory_items(q: str = "", limit: int = 50, offset: int = 0, _auth: str = Depends(auth_read)):
        return list_memory_items(mgr.paths, query=q, limit=limit, offset=offset)

    @app.put("/api/v1/memory/items/{doc_id}")
    def api_memory_update(doc_id: str, body: MemoryUpdateRequest, _auth: str = Depends(auth_write)):
        try:
            res = update_memory_item(mgr.paths, doc_id, body.text, body.importance)
            bus.publish("memory_updated", {"id": doc_id})
            return res
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.delete("/api/v1/memory/items/{doc_id}")
    def api_memory_delete(doc_id: str, _auth: str = Depends(auth_write)):
        try:
            res = delete_memory_item(mgr.paths, doc_id)
            bus.publish("memory_deleted", {"id": doc_id})
            return res
        except (FileNotFoundError, KeyError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/v1/archive/messages")
    def api_archive_messages(q: str = "", limit: int = 50, offset: int = 0, _auth: str = Depends(auth_read)):
        return search_chat_archive(mgr.paths, query=q, limit=limit, offset=offset)

    @app.get("/api/v1/videos")
    def api_videos(limit: int = 60, _auth: str = Depends(auth_read)):
        return list_videos(mgr.paths, mgr.load(), limit=limit)

    @app.get("/api/v1/videos/{vid}/asset/{rel_path:path}")
    def api_video_asset(vid: str, rel_path: str, _auth: str = Depends(auth_read)):
        try:
            target = resolve_video_asset(mgr.paths, mgr.load(), vid, rel_path)
            return FileResponse(str(target))
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/v1/playbooks")
    def api_get_playbooks(_auth: str = Depends(auth_read)):
        return read_playbooks(mgr.paths)

    @app.put("/api/v1/playbooks")
    def api_put_playbooks(body: PlaybooksUpdateRequest, _auth: str = Depends(auth_write)):
        try:
            res = save_playbooks(mgr.paths, body.playbooks)
            bus.publish("playbooks_updated", {"count": res["count"]})
            return res
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.get("/api/v1/gpu")
    def api_gpu(_auth: str = Depends(auth_read)):
        return read_gpu_and_local_models(mgr.load())

    @app.post("/api/v1/voice/unload")
    def api_voice_unload(_auth: str = Depends(auth_write)):
        res = unload_breeze_safe(mgr.load())
        bus.publish("voice_unloaded", res)
        return res

    @app.get("/api/v1/voices")
    def api_voices(_auth: str = Depends(auth_read)):
        return {"voices": list_voices(mgr.paths)}

    @app.get("/api/v1/billing")
    def api_billing(_auth: str = Depends(auth_read)):
        return read_billing_view(mgr.paths, mgr.load())

    @app.post("/api/v1/billing/refresh")
    def api_billing_refresh(_auth: str = Depends(auth_write)):
        res = refresh_balances_now(mgr.paths, mgr.secrets)
        bus.publish("billing_refreshed", {"ok": res["ok"], "at": res["at"]})
        return res

    @app.get("/api/v1/pet/status")
    def api_pet_status(_auth: str = Depends(auth_read)):
        return read_pet_status(mgr.paths, mgr.load())

    @app.post("/api/v1/pet/control")
    def api_pet_control(body: dict[str, Any], _auth: str = Depends(auth_write)):
        res = apply_pet_control(mgr.paths, mgr.load(), body or {})
        bus.publish("pet_control", {"action": (body or {}).get("action", "prefs"), "ok": res.get("ok")})
        return res

    @app.get("/api/v1/autostart")
    def api_autostart_status(_auth: str = Depends(auth_read)):
        return get_autostart_status(mgr.paths)

    @app.post("/api/v1/autostart")
    def api_autostart_set(body: dict[str, Any], _auth: str = Depends(auth_write)):
        try:
            target = str((body or {}).get("target") or "dafeiyu_box").strip()
            enabled = bool((body or {}).get("enabled", True))
            qq_exe = str((body or {}).get("qq_exe") or "").strip()
            res = set_autostart(mgr.paths, target=target, enabled=enabled, qq_exe_override=qq_exe)
            bus.publish("autostart_changed", {"target": target, "enabled": enabled})
            return res
        except (FileNotFoundError, ValueError, RuntimeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/v1/logs")
    def api_logs(file: str = "", lines: int = 120, q: str = "", _auth: str = Depends(auth_read)):
        try:
            return list_and_tail_logs(mgr.paths, filename=file, lines=lines, query=q)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/v1/models/test-provider")
    async def api_test_provider(body: ProviderTestRequest, _auth: str = Depends(auth_write)):
        try:
            return await test_provider_connection(mgr, body.provider_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/v1/backup/gdrive/status")
    def api_gdrive_status(_auth: str = Depends(auth_read)):
        return get_gdrive_backup_status(mgr.paths, mgr.load())

    @app.post("/api/v1/backup/gdrive/run")
    def api_gdrive_run(body: GDriveBackupRequest, _auth: str = Depends(auth_write)):
        try:
            res = run_gdrive_backup(mgr.paths, mgr.load(), body.target_dir, body.subfolder)
            bus.publish("gdrive_backup_done", {"files": res["files_count"], "mb": res["total_mb"]})
            return res
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/v1/lab/traces")
    def api_list_traces(limit: int = 40, _auth: str = Depends(auth_read)):
        return {"traces": lab.list_traces(limit=max(1, min(limit, 100)))}

    @app.get("/api/v1/lab/traces/{trace_id}")
    def api_get_trace(trace_id: str, _auth: str = Depends(auth_read)):
        tr = lab.get_trace(trace_id)
        if tr is None:
            raise HTTPException(status_code=404, detail="Trace not found")
        return tr

    @app.post("/api/v1/lab/simulate")
    async def api_simulate(body: SimulateRequest, _auth: str = Depends(auth_write)):
        trace = await lab.simulate_turn(
            body.message,
            dry_run=body.dry_run,
            simulated_hour=body.simulated_hour,
            simulated_mood=body.simulated_mood,
            persona_override=body.persona_override,
            history=body.history,
        )
        bus.publish("sandbox_turn", {"id": trace["id"], "latency_ms": trace["latency_ms"]})
        return trace

    @app.post("/api/v1/lab/probe/{capability}")
    async def api_probe(capability: str, body: ProbeRequest, _auth: str = Depends(auth_write)):
        try:
            res = await lab.run_probe(capability, body.payload)
            return res
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/v1/services/{service_name}/restart")
    def api_restart_service(service_name: str, _auth: str = Depends(auth_write)):
        allowed = {"astrbot", "voice", "llama", "snowluma", "pet", "all"}
        if service_name not in allowed:
            raise HTTPException(status_code=400, detail=f"Service must be one of {sorted(allowed)}")
        if service_restart_hook is not None:
            res = service_restart_hook(service_name)
            bus.publish("service_restarted", {"service": service_name, "result": res})
            return res
        return {
            "ok": True,
            "service": service_name,
            "mode": "standalone_hub",
            "detail": "Hub is running standalone without Launcher supervisor; start via DaFeiYuBox launcher for Job Object restart.",
        }

    @app.get("/api/v1/events/stream")
    async def api_events_stream(request: Request, _auth: str = Depends(auth_read)):
        return StreamingResponse(bus.subscribe(), media_type="text/event-stream")

    @app.post("/api/v1/events/publish")
    def api_events_publish(body: PublishEventRequest, _auth: str = Depends(auth_write)):
        return bus.publish(body.type, body.data)

    return app


def main() -> None:
    import uvicorn

    mgr = SSOTManager()
    cfg = mgr.load()
    port = int(os.environ.get("DAFEIYU_HUB_PORT", cfg.hub.port))
    app = create_app()
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="info")


if __name__ == "__main__":
    main()
