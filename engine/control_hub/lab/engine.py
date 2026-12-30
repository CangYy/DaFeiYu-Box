"""Layer 2 Debug Lab: zero-pollution sandbox chat, Turn Inspector, and 6 capability probes."""

from __future__ import annotations

import base64
import io
import json
import re
import sqlite3
import time
import uuid
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx

from ..ssot.manager import SSOTManager


ACTION_PAREN_RE = re.compile(r"（[^）]{1,80}）|\([^)]{1,80}\)")


class DebugLabEngine:
    def __init__(self, manager: SSOTManager):
        self.mgr = manager
        self._sandbox_traces: deque[dict[str, Any]] = deque(maxlen=100)

    def _resolve_slot_endpoint(self, slot_name: str) -> tuple[str, str, dict[str, Any]]:
        cfg = self.mgr.load()
        slot = getattr(cfg.models.slots, slot_name)
        prov = cfg.models.providers.get(slot.provider) or next(iter(cfg.models.providers.values()))
        key = self.mgr.secrets.get_secret(prov.api_key_env) or self.mgr.secrets.get_secret("DFY_PRIMARY_API_KEY")
        return prov.base_url.rstrip("/"), key, slot.model_dump()

    def _preview_memory_recall(self, query: str, top_k: int = 5) -> list[dict[str, Any]]:
        """Read-only memory recall preview without mutating recall decay or DB state."""
        q = (query or "").strip()
        if not q:
            return []
        cands = [
            self.mgr.paths.db_dir / "livingmemory.db",
            self.mgr.paths.astrbot_data / "plugin_data" / "astrbot_plugin_livingmemory" / "livingmemory.db",
        ]
        db_path = next((p for p in cands if p.is_file()), None)
        if not db_path:
            return []
        results: list[dict[str, Any]] = []
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
            try:
                cur = conn.cursor()
                tables = {r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                if "documents" in tables:
                    cols = [r[1] for r in cur.execute("PRAGMA table_info(documents)").fetchall()]
                    text_col = next((c for c in ("text", "content", "summary") if c in cols), cols[1])
                    time_col = "created_at" if "created_at" in cols else cols[0]
                    tokens = [w for w in re.split(r"[\s，。！？,?!]+", q) if len(w) >= 2][:4]
                    if tokens:
                        where = " OR ".join(f'"{text_col}" LIKE ?' for _ in tokens)
                        params = [f"%{tok}%" for tok in tokens]
                        rows = cur.execute(
                            f'SELECT id, "{time_col}", "{text_col}" FROM documents WHERE {where} ORDER BY rowid DESC LIMIT ?',
                            (*params, top_k),
                        ).fetchall()
                    else:
                        rows = cur.execute(
                            f'SELECT id, "{time_col}", "{text_col}" FROM documents ORDER BY rowid DESC LIMIT ?',
                            (top_k,),
                        ).fetchall()
                    for rid, ts, txt in rows:
                        results.append({"id": rid, "created_at": str(ts), "snippet": str(txt or "")[:240]})
            finally:
                conn.close()
        except Exception as exc:
            results.append({"error": str(exc)})
        return results

    async def simulate_turn(
        self,
        message: str,
        *,
        dry_run: bool = False,
        simulated_hour: int | None = None,
        simulated_mood: str = "calm",
        persona_override: str | None = None,
        history: list[dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        """Execute an isolated sandbox turn with ZERO writes to QQ, DB, livingmemory, or fish_heart."""
        t0 = time.perf_counter()
        cfg = self.mgr.load()
        trace_id = f"sbx-{uuid.uuid4().hex[:10]}"
        persona = persona_override if persona_override is not None else self.mgr.get_prompt("persona")["content"]
        now_dt = datetime.now()
        if simulated_hour is not None and 0 <= simulated_hour <= 23:
            now_dt = now_dt.replace(hour=simulated_hour)

        recalled = self._preview_memory_recall(message, top_k=cfg.memory.recall_top_k)
        # Simulated Stage 1 lightweight gate & dynamic tool gating preview
        lower_m = message.lower()
        gated_tools = []
        if cfg.modules.web_search.enabled and any(k in lower_m for k in ("查一下", "搜一下", "最新", "新闻", "http", "是什么")):
            gated_tools.append("search_web")
        if cfg.modules.stickers.enabled and any(k in lower_m for k in ("表情", "发图", "哈哈", "可爱")):
            gated_tools.append("send_whale_sticker")
        if cfg.modules.pc_control.enabled and any(k in lower_m for k in ("屏幕", "电脑", "文件", "打开")):
            gated_tools.append("control_pc_screen")

        stage1_result = {
            "pc": "control_pc_screen" in gated_tools,
            "screen": "control_pc_screen" in gated_tools,
            "quiet": "set" if any(k in message for k in ("先睡", "晚安", "去上课", "上早八", "去吃饭", "吃晚饭", "吃午饭", "吃早饭", "去自习", "去健身", "去洗澡")) else "none",
            "recalled_count": len(recalled),
            "gated_tools": gated_tools,
        }

        messages: list[dict[str, str]] = [{"role": "system", "content": persona or "(Blank persona placeholder)"}]
        for h in (history or [])[-cfg.pipeline.context_rounds_default :]:
            if h.get("role") in ("user", "assistant") and h.get("content"):
                messages.append({"role": h["role"], "content": str(h["content"])})

        temp_context_lines = [f"[沙盒时间锚点: {now_dt.strftime('%Y-%m-%d %H:%M')} | 模拟心境: {simulated_mood}]"]
        if recalled:
            mem_txt = "\n".join(f"- {r.get('snippet', '')}" for r in recalled[:3])
            temp_context_lines.append(f"[召回参考记忆(只读):\n{mem_txt}\n]")
        if cfg.voice.mode != "disabled" and cfg.pipeline.flagship_self_decides_voice:
            temp_context_lines.append(f"[可用语音标签: {' '.join(cfg.voice.voice_tags)} | 不发语音时正常打字]")
        messages.append({"role": "user", "content": "\n".join(temp_context_lines) + "\n\n" + message})

        base_url, api_key, slot = self._resolve_slot_endpoint("chat_main")
        reply_text = ""
        usage: dict[str, Any] = {}
        mode_used = "dry_run"
        error_msg = ""

        if not dry_run and api_key:
            mode_used = "live_sandbox"
            body: dict[str, Any] = {
                "model": slot["model"],
                "messages": messages,
                "temperature": slot["temperature"],
                "max_tokens": min(int(slot["max_tokens"]), 1024),
            }
            try:
                async with httpx.AsyncClient(timeout=45.0, trust_env=False) as client:
                    resp = await client.post(
                        f"{base_url}/chat/completions",
                        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                        json=body,
                    )
                    resp.raise_for_status()
                    data = resp.json()
                    reply_text = str(((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "")
                    usage = data.get("usage") or {}
            except Exception as exc:
                error_msg = str(exc)
        else:
            reason = "用户选择干跑模式" if dry_run else "未录入 API Key，自动以零消耗干跑模式返回组装透视"
            reply_text = f"[DRY-RUN 沙盒预览] {reason}。模型槽位={slot['provider']}/{slot['model']}，召回记忆={len(recalled)}条，挂载工具={gated_tools}。"

        # Extract voice tag & bubbles preview
        detected_tag = ""
        clean_reply = reply_text.strip()
        for tg in cfg.voice.voice_tags:
            if clean_reply.startswith(tg):
                detected_tag = tg
                clean_reply = clean_reply[len(tg) :].strip()
                break
        bubbles = [ln.strip() for ln in clean_reply.splitlines() if ln.strip()][: cfg.character.max_reply_bubbles]

        elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
        trace = {
            "id": trace_id,
            "source": "sandbox",
            "polluted_live_state": False,
            "ts": datetime.now().isoformat(timespec="seconds"),
            "mode": mode_used,
            "input": message,
            "simulated_mood": simulated_mood,
            "stage1": stage1_result,
            "recalled_memories": recalled,
            "assembled_messages": messages,
            "model_slot": f"{slot['provider']}/{slot['model']}",
            "reply_raw": reply_text,
            "voice_tag": detected_tag,
            "bubbles": bubbles,
            "usage": usage,
            "latency_ms": elapsed_ms,
            "error": error_msg,
        }
        self._sandbox_traces.appendleft(trace)
        return trace

    def list_traces(self, limit: int = 40) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for s in list(self._sandbox_traces)[:limit]:
            out.append({
                "id": s["id"],
                "source": "sandbox",
                "ts": s["ts"],
                "input": s["input"][:100],
                "model_slot": s["model_slot"],
                "voice_tag": s["voice_tag"],
                "latency_ms": s["latency_ms"],
                "recalled_count": len(s.get("recalled_memories") or []),
            })

        trace_file = self.mgr.paths.logs_dir / "turn-trace.jsonl"
        if trace_file.is_file():
            lines = trace_file.read_text(encoding="utf-8", errors="replace").splitlines()[-limit:]
            for idx, ln in enumerate(reversed(lines)):
                if not ln.strip():
                    continue
                try:
                    rec = json.loads(ln)
                    tid = str(rec.get("trace_id") or rec.get("id") or f"live-{idx}")
                    out.append({
                        "id": tid,
                        "source": "live",
                        "ts": str(rec.get("ts") or rec.get("time") or ""),
                        "input": str(rec.get("user_text") or rec.get("input") or "")[:100],
                        "model_slot": str(rec.get("model") or ""),
                        "voice_tag": str(rec.get("voice_tag") or ""),
                        "latency_ms": rec.get("elapsed_ms") or rec.get("latency_ms") or 0,
                        "recalled_count": len(rec.get("recalled_memories") or []),
                    })
                except Exception:
                    continue
        return out[:limit]

    def get_trace(self, trace_id: str) -> dict[str, Any] | None:
        for s in self._sandbox_traces:
            if s["id"] == trace_id:
                return s
        trace_file = self.mgr.paths.logs_dir / "turn-trace.jsonl"
        if trace_file.is_file():
            lines = trace_file.read_text(encoding="utf-8", errors="replace").splitlines()[-200:]
            for idx, ln in enumerate(reversed(lines)):
                try:
                    rec = json.loads(ln)
                    tid = str(rec.get("trace_id") or rec.get("id") or f"live-{idx}")
                    if tid == trace_id:
                        return rec
                except Exception:
                    continue
        return None

    async def run_probe(self, capability: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Run one of the 6 isolated single-capability diagnostic probes."""
        t0 = time.perf_counter()
        cfg = self.mgr.load()

        if capability == "web":
            query = str(payload.get("query") or "AstrBot OneBot v11").strip()
            k_key = self.mgr.secrets.get_secret("DFY_KEENABLE_API_KEY")
            url = "https://api.keenable.ai/v1/search" if k_key else "https://api.keenable.ai/v1/search/public"
            headers = {
                "Content-Type": "application/json",
                "User-Agent": "DaFeiYu-Box/0.1 (+https://github.com/dafeiyu-box)",
                "X-Keenable-Title": "dafeiyu-box",
            }
            if k_key:
                headers["Authorization"] = f"Bearer {k_key}"
            try:
                async with httpx.AsyncClient(timeout=15.0) as client:
                    r = await client.post(url, headers=headers, json={"query": query, "max_results": 4})
                    r.raise_for_status()
                    data = r.json()
                    results = data.get("results") or data.get("data") or []
                    return {
                        "ok": True,
                        "capability": "web",
                        "engine": "keenable-auth" if k_key else "keenable-public",
                        "query": query,
                        "count": len(results),
                        "results": results[:4],
                        "latency_ms": round((time.perf_counter() - t0) * 1000, 1),
                    }
            except Exception as exc:
                return {"ok": False, "capability": "web", "error": str(exc), "latency_ms": round((time.perf_counter() - t0) * 1000, 1)}

        if capability == "vision":
            from PIL import Image

            b64 = str(payload.get("image_base64") or "").strip()
            if not b64:
                # Generate a clean synthetic test frame if caller did not upload an image
                img = Image.new("RGB", (640, 360), color=(32, 64, 112))
                buf = io.BytesIO()
                img.save(buf, format="PNG")
                raw = buf.getvalue()
            else:
                raw = base64.b64decode(b64.split(",")[-1])
            im = Image.open(io.BytesIO(raw))
            n_frames = getattr(im, "n_frames", 1)
            return {
                "ok": True,
                "capability": "vision",
                "format": im.format,
                "size": list(im.size),
                "is_animated": bool(getattr(im, "is_animated", False)),
                "n_frames": n_frames,
                "storyboard_target_frames": min(n_frames, cfg.pipeline.gif_storyboard_frames) if n_frames > 1 else 1,
                "max_long_edge": cfg.pipeline.image_max_long_edge,
                "slot": f"{cfg.models.slots.vision_image.provider}/{cfg.models.slots.vision_image.model}",
                "latency_ms": round((time.perf_counter() - t0) * 1000, 1),
            }

        if capability == "tts":
            sample_text = str(payload.get("text") or "[轻笑]（递过来一杯温水）早点休息，别熬太晚啦。").strip()
            tag = ""
            body = sample_text
            for tg in cfg.voice.voice_tags:
                if body.startswith(tg):
                    tag = tg
                    body = body[len(tg) :].strip()
                    break
            spoken = ACTION_PAREN_RE.sub("", body).strip() if cfg.voice.strip_action_brackets else body
            return {
                "ok": True,
                "capability": "tts",
                "voice_mode": cfg.voice.mode,
                "detected_tag": tag or "(无标签-纯文字)",
                "raw_body": body,
                "spoken_text_after_strip": spoken,
                "breeze_idle_unload_sec": cfg.voice.breeze_idle_unload_sec,
                "gpu_woken": False,
                "latency_ms": round((time.perf_counter() - t0) * 1000, 1),
            }

        if capability == "asr":
            meta_p = self.mgr.paths.logs_dir / "last-asr-meta.json"
            last_meta = {}
            if meta_p.is_file():
                try:
                    last_meta = json.loads(meta_p.read_text(encoding="utf-8", errors="replace"))
                except Exception:
                    pass
            return {
                "ok": True,
                "capability": "asr",
                "asr_enabled": cfg.voice.asr_enabled,
                "asr_port": cfg.voice.asr_port,
                "emotion_passthrough": cfg.voice.asr_emotion_passthrough,
                "last_asr_meta": last_meta,
                "latency_ms": round((time.perf_counter() - t0) * 1000, 1),
            }

        if capability == "memory":
            query = str(payload.get("query") or "").strip()
            hits = self._preview_memory_recall(query or "测试", top_k=cfg.memory.recall_top_k)
            return {
                "ok": True,
                "capability": "memory",
                "storage_backend": cfg.memory.storage_backend,
                "embedding_backend": cfg.models.slots.embedding.backend,
                "reranker_enabled": cfg.models.slots.reranker.enabled,
                "query": query,
                "hits": hits,
                "latency_ms": round((time.perf_counter() - t0) * 1000, 1),
            }

        if capability == "screen_dryrun":
            if not cfg.modules.pc_control.enabled:
                return {
                    "ok": False,
                    "capability": "screen_dryrun",
                    "blocked_by_safety_gate": True,
                    "detail": "pc-control-pack 当前处于默认关闭状态。请先在「模块化扩展」中显式确认开启后再试跑。",
                }
            # Read-only desktop metadata probe (ZERO mouse movement, ZERO clicks, ZERO screenshot upload)
            info: dict[str, Any] = {"foreground_window": "", "screen_size": [0, 0]}
            try:
                import ctypes

                user32 = ctypes.windll.user32
                info["screen_size"] = [int(user32.GetSystemMetrics(0)), int(user32.GetSystemMetrics(1))]
                hwnd = user32.GetForegroundWindow()
                buf = ctypes.create_unicode_buffer(256)
                user32.GetWindowTextW(hwnd, buf, 256)
                info["foreground_window"] = buf.value
            except Exception as exc:
                info["note"] = str(exc)
            return {
                "ok": True,
                "capability": "screen_dryrun",
                "dry_run_only": True,
                "require_confirm_high_risk": cfg.modules.pc_control.require_confirm_high_risk,
                "mouse_abort_px": cfg.modules.pc_control.mouse_abort_px,
                "desktop_probe": info,
                "latency_ms": round((time.perf_counter() - t0) * 1000, 1),
            }

        raise ValueError(f"Unsupported probe capability: {capability}")
