"""大肥鱼桌宠桥：把 dsh-pet 桌宠的聊天请求转进 AstrBot 的私聊会话。

只做一件事：`POST http://127.0.0.1:8780/pet/talk {"text": "..."}` → 注入一条私聊消息
给大肥鱼 → 等她的回复 → 把纯文本返回给调用方（桌宠宿主），并且**不往 QQ 里发**。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import re
import json
import time
import uuid
from pathlib import Path

import aiohttp
from aiohttp import web

from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import Image, Plain
from astrbot.api.platform import MessageMember, MessageType
from astrbot.api.star import Context, Star
from astrbot.api import AstrBotConfig
from astrbot.core.platform.astr_message_event import AstrBotMessage
from astrbot.core.agent.message import ImageURLPart, TextPart

logger = logging.getLogger("astrbot_plugin_dafeiyu_pet")

# 图片出处检索（trace.moe / SauceNAO）与 QQ 那边共用同一份实现，放在 tools 里按路径加载：
# 桌宠插件装在两处（开发目录 + 配置包），不能靠 sys.path 碰运气。
_IMGS = None
_IMGS_ERR = ""


def _imgsearch():
    global _IMGS, _IMGS_ERR
    if _IMGS is not None or _IMGS_ERR:
        return _IMGS
    try:
        import importlib.util

        path = str(
            __import__("os").environ.get("DAFEIYU_IMGSEARCH")
            or ""
        )
        spec = importlib.util.spec_from_file_location("dafeiyu_imgsearch", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)  # type: ignore[union-attr]
        _IMGS = mod
    except Exception as exc:  # noqa: BLE001
        _IMGS_ERR = repr(exc)
        logger.warning(f"[pet] 搜图模块加载失败（不影响其余功能）：{exc!r}")
    return _IMGS


class DafeiyuPet(Star):
    def __init__(self, context: Context, config: AstrBotConfig | None = None):
        super().__init__(context)
        self.conf = config or {}
        self._app: web.Application | None = None
        self._runner: web.AppRunner | None = None
        self._waits: dict[str, asyncio.Future] = {}
        self.port = int(self.conf.get("port", 8780))
        self.user_id = str(self.conf.get("user_id", ""))
        self.platform_id = str(self.conf.get("platform_id", "dfy_qq"))
        self.brief = bool(self.conf.get("brief", True))
        self.mirror_to_qq = bool(self.conf.get("mirror_to_qq", True))
        self.whisper_enable = bool(self.conf.get("whisper_enable", True))
        self.whisper_min = float(self.conf.get("whisper_min_minutes", 15))
        self.whisper_max = float(self.conf.get("whisper_max_minutes", 40))
        self.host_url = str(self.conf.get("host_url", "http://127.0.0.1:3093/dsh-pet-7340"))
        self.sleep_hours = str(self.conf.get("sleep_hours", "23-8") or "")
        self.sleep_idle_minutes = int(self.conf.get("sleep_idle_minutes", 5) or 5)
        self.sleep_tell_qq = bool(self.conf.get("sleep_tell_qq", True))
        self._sleeping = False
        self._sleep_auto = False
        self._last_pat = 0.0
        self._sleep_task = None
        self._told_tonight = ""
        self._sleep_state_path = (
            Path("data") / "plugin_data" / "dafeiyu_pet" / "sleep_state.json"
        )
        try:
            sleep_state = json.loads(
                self._sleep_state_path.read_text(encoding="utf-8")
            )
            if isinstance(sleep_state, dict):
                self._told_tonight = str(
                    sleep_state.get("told_night") or ""
                )
        except (OSError, ValueError, TypeError):
            pass
        self._last_touch = 0.0
        self._whisper_task = None
        # [陪伴学习] 开着的时候每 30 秒截一张屏，让 flash 看一眼，再让她冒泡点评

    @web.middleware
    async def _local_guard_middleware(self, request: web.Request, handler):
        """本机 8780 护栏：严查本机 Host、拦截跨站 Origin/Sec-Fetch-Site，并对写请求强制 JSON 类型。"""
        host = str(request.headers.get("Host") or "").strip().lower()
        allowed_hosts = {f"127.0.0.1:{self.port}", f"localhost:{self.port}"}
        if host and host not in allowed_hosts:
            return web.json_response({"ok": False, "error": "forbidden host"}, status=403)
        sfs = str(request.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if sfs == "cross-site":
            return web.json_response({"ok": False, "error": "cross-site forbidden"}, status=403)
        origin = str(request.headers.get("Origin") or "").strip().lower()
        if origin and origin not in ("null", "file://") and not (
            origin.startswith("http://127.0.0.1:") or origin.startswith("http://localhost:")
            or origin in ("http://127.0.0.1", "http://localhost")
        ):
            return web.json_response({"ok": False, "error": "forbidden origin"}, status=403)
        if request.method == "POST":
            ctype = str(request.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if ctype != "application/json":
                return web.json_response({"ok": False, "error": "json content-type required"}, status=415)
        return await handler(request)

    # ---------------- 生命周期 ----------------
    async def initialize(self):
        app = web.Application(
            client_max_size=8 * 1024 * 1024,
            middlewares=[self._local_guard_middleware],
        )
        app.router.add_post("/pet/talk", self._on_talk)
        app.router.add_post("/pet/event", self._on_event)
        if self.whisper_enable:
            self._whisper_task = asyncio.create_task(self._whisper_loop())
            logger.info(f"[pet] 碎碎念已启动：{self.whisper_min:.0f}–{self.whisper_max:.0f} 分钟随机一句")
        self._sleep_task = asyncio.create_task(self._sleep_loop())
        random_window = str(
            self.conf.get("sleep_random_window", "23:00-01:00") or ""
        )
        logger.info(
            f"[pet] 夜间睡眠已启动：{self.sleep_hours or '关'}，"
            f"随机入睡 {random_window or '关'}，"
            f"被叫醒 {self.sleep_idle_minutes} 分钟没动静就接着睡"
        )
        app.router.add_get("/pet/tray", self._on_tray_get)
        app.router.add_post("/pet/tray", self._on_tray_post)
        app.router.add_get("/", self._on_status)
        app.router.add_get("/pet/status", self._on_status)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", self.port)
        await site.start()
        self._app, self._runner = app, runner
        logger.info(f"[pet] 桌宠口子开着：http://127.0.0.1:{self.port}/pet/talk")

    async def terminate(self):
        if self._whisper_task:
            self._whisper_task.cancel()
        if self._sleep_task:
            self._sleep_task.cancel()
        if self._runner:
            await self._runner.cleanup()
            logger.info("[pet] 桌宠口子关了")

    # ---------------- HTTP ----------------
    # ---------------- 托盘 ----------------
    def _voice_enabled(self) -> bool:
        try:
            cfg = self.context.get_config()
            return bool(cfg.get("provider_tts_settings", {}).get("enable", True))
        except Exception:
            return True

    def _set_voice(self, on: bool) -> bool:
        cfg = self.context.get_config()
        settings = cfg.setdefault("provider_tts_settings", {})
        settings["enable"] = bool(on)
        save = getattr(cfg, "save_config", None)
        if callable(save):
            save()
        return bool(settings["enable"])

    async def _on_tray_get(self, request: web.Request) -> web.Response:
        return web.json_response({"ok": True, "voice": self._voice_enabled(), "pet": True})

    async def _on_tray_post(self, request: web.Request) -> web.Response:
        try:
            data = await request.json()
        except Exception:
            data = {}
        voice = data.get("voice")
        if isinstance(voice, bool):
            self._set_voice(voice)
            logger.info(f"[pet] 托盘把语音切成：{'开' if voice else '关'}")
        return web.json_response({"ok": True, "voice": self._voice_enabled(), "pet": True})

    async def _on_status(self, request: web.Request) -> web.Response:
        return web.json_response({"ok": True, "waits": len(self._waits)})

    async def _on_talk(self, request: web.Request) -> web.Response:
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "bad json"}, status=400)
        text = str(data.get("text") or "").strip()
        if not text:
            return web.json_response({"ok": False, "error": "empty"}, status=400)
        try:
            raw_timeout = float(data.get("timeout") or self.conf.get("timeout", 90))
        except (TypeError, ValueError):
            raw_timeout = 90.0
        timeout = max(5.0, min(180.0, raw_timeout))
        image_b64 = str(data.get("image") or "").strip()
        if len(image_b64) > 6 * 1024 * 1024:
            return web.json_response({"ok": False, "error": "image too large"}, status=413)
        try:
            reply = await asyncio.wait_for(self._deliver(text, image_b64=image_b64), timeout=timeout)
        except asyncio.TimeoutError:
            logger.warning(f"[pet] 超时没等到回复：{text[:30]}")
            return web.json_response({"ok": False, "error": "timeout"}, status=504)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[pet] 转进会话失败：{exc!r}")
            return web.json_response({"ok": False, "error": str(exc)}, status=500)
        return web.json_response({"ok": True, "text": reply})

    async def _describe_image(self, b64: str, user_text: str = "") -> str:
        """用百炼旗舰视觉模型（qwen4-max-vision，支持动图分镜）事无巨细地描述桌宠发来的图。"""
        raw_b64 = str(b64 or "").strip()
        if not raw_b64:
            return ""
        src_ref = raw_b64 if raw_b64.startswith("data:image/") else f"base64://{raw_b64}"
        try:
            from data.plugins.astrbot_plugin_dafeiyu_clean.image_bridge import (
                build_perception_prompt,
                parse_perception,
                prepare_vision_image_refs,
            )

            prepared_refs, animated_notes = await asyncio.to_thread(
                prepare_vision_image_refs, [src_ref]
            )
            provider = (
                self.context.get_provider_by_id("dashscope/qwen4-35b-a3b-vision")
                or self.context.get_provider_by_id("dashscope/qwen4-max-vision")
                or self.context.get_provider_by_id("dashscope/deepseek-v4.1-flash-1214-vision")
            )
            if provider is not None:
                sys_prompt, user_prompt = build_perception_prompt(
                    recent_lines=[],
                    user_text=user_text,
                    animated_notes=animated_notes,
                    is_content_question=True,
                )
                resp = await asyncio.wait_for(
                    provider.text_chat(
                        prompt=user_prompt,
                        image_urls=prepared_refs or [src_ref],
                        system_prompt=sys_prompt,
                        session_id=uuid.uuid4().hex,
                        persist=False,
                    ),
                    timeout=50,
                )
                raw = str(getattr(resp, "completion_text", "") or "").strip()
                parsed = parse_perception(raw)
                desc = str(parsed.get("description") or "").strip()
                if desc:
                    return desc[:1800]
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[pet] qwen4-35b-a3b-vision 配图描述失败：{exc!r}")
        return ""

    async def _revsearch_lines(self, text: str, b64: str) -> list[str]:
        """拿这张图去查「这是谁 / 出自哪 / 第几集」，返回事实行（可能为空）。

        和 QQ 侧同一条规矩：只有消息里真问了出处才出去查（trace.moe 免费档 100 次/天）；
        查不到就什么都不加，让上面那句 vision 描述顶着。
        """
        if not b64 or not bool(self.conf.get("revsearch_enabled", True)):
            return []
        mod = _imgsearch()
        if mod is None:
            return []
        try:
            pattern = str(self.conf.get("revsearch_intent", "") or "").strip() or None
            always = bool(self.conf.get("revsearch_always", True))
            if (not always) and (not mod.is_intent(text, pattern)):
                return []
            if not self._rs_quota_ok():
                logger.info("[pet] 搜图：今天的额度用完了（%s），这张只当普通图说", self._rs_quota())
                return []
            raw = base64.b64decode(b64)
            data = mod.prepare(
                raw,
                max_side=int(self.conf.get("revsearch_max_side", 1000) or 1000),
                max_upload_kb=int(self.conf.get("revsearch_max_upload_kb", 1400) or 1400),
            )
            backends = ["tracemoe"]
            if str(self.conf.get("saucenao_api_key", "") or "").strip():
                backends.append("saucenao")
            self._rs_bump()
            logger.info(f"[pet] 搜图：去查（{len(data)} 字节，后端 {backends}，今天第 {self._rs_quota().get('count')} 次）")
            lines = await mod.search(
                data,
                proxy=str(self.conf.get("revsearch_proxy", "") or "").strip() or None,
                saucenao_key=str(self.conf.get("saucenao_api_key", "") or "").strip(),
                backends=backends,
                min_similarity=float(self.conf.get("revsearch_min_similarity", 0.75) or 0.75),
            )
            if lines:
                logger.info(f"[pet] 搜图命中 {len(lines)} 条：{lines[0]}")
            else:
                logger.info("[pet] 搜图没命中（trace.moe 那边没把握），这张就当普通图说")
            return lines
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[pet] 搜图失败：{exc!r}")
            return []

    # ---------------- 搜图额度（带图就查，但要防着把免费额度吃光） ----------------
    def _rs_count_file(self) -> Path:
        folder = Path("/astrbot/data/plugin_data/astrbot_plugin_dafeiyu_pet")
        folder.mkdir(parents=True, exist_ok=True)
        return folder / "revsearch_count.json"

    def _rs_quota(self) -> dict:
        """读今天的次数：{"day": "2026-11-13", "count": 7}"""
        day = time.strftime("%Y-%m-%d")
        try:
            data = json.loads(self._rs_count_file().read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("day") == day:
                return data
        except Exception:  # noqa: BLE001
            pass
        return {"day": day, "count": 0}

    def _rs_quota_ok(self) -> bool:
        limit = int(self.conf.get("revsearch_daily_limit", 60) or 60)
        if limit <= 0:
            return True
        return int(self._rs_quota().get("count", 0)) < limit

    def _rs_bump(self) -> None:
        data = self._rs_quota()
        data["count"] = int(data.get("count", 0)) + 1
        try:
            self._rs_count_file().write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[pet] 记搜图次数失败：{exc!r}")

    def _log_shown(self, name: str, reply: str) -> None:
        """记一笔「主人给我看了哪张图、我当时说了什么」，方便以后追溯。"""
        try:
            path = Path("data/plugin_data/dafeiyu_pet/shown.jsonl")
            path.parent.mkdir(parents=True, exist_ok=True)
            row = {
                "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                "image": name,
                "reply": reply or "",
            }
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, ensure_ascii=False) + chr(10))
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[pet] 记录配图失败：{exc!r}")

    DISPLAY_NAMES = {
        "desktop": "只显示在桌面",
        "web": "只显示在网页里",
        "both": "桌面和网页都显示",
        "none": "先藏起来不显示",
    }

    _MENU_CUES = {
        "open-site": "（我点了「打开软件」，把你那边的控制面板叫到桌面上来了）",
        "show-balance": "（我点开看了一眼你的余额）",
        "show-balance-amount": "（我点开看了一眼你的余额，上面写着 ¥{amount}；把这个数字原样说出来，保留小数，别取整、别省略）",
        "todo": "（我打开待办面板，翻了翻你记下来的事）",
        "whisper": "（我自己点了一下「碎碎念」，想听你随口说点什么）",
        "home": "（我让你回到桌面角落的初始位置）",
    }

    def _menu_cue(self, data: dict) -> str:
        """右键菜单的每一项 → 一句第一人称的动作描述；返回空串表示不打扰她。"""
        amount = str(data.get("amount") or "").strip()
        if amount and str(data.get("action") or "") == "show-balance":
            return self._MENU_CUES["show-balance-amount"].format(amount=amount)
        action = str(data.get("action") or "").strip()
        label = str(data.get("label") or "").strip()
        anim = str(data.get("anim") or "").strip()
        image = str(data.get("image") or "").strip()
        display = str(data.get("display") or "").strip()
        path = str(data.get("path") or "").strip()
        if action in ("chat", "reload", "sleep", "wake"):  # 睡觉/起来只放动画，不让她说话
            return ""
        if action in self._MENU_CUES:
            return self._MENU_CUES[action]
        if action == "set-display":
            name = self.DISPLAY_NAMES.get(display, display or "别的方式")
            return f"（我把你的显示方式改成了「{name}」）"
        if image:
            return f"（我从配图里挑了「{image}」给你看了一眼）"
        if label:
            where = f"「{path}」里的" if path else "菜单里的"
            return f"（我右键点了{where}「{label}」）"
        return ""

    async def _on_event(self, request: web.Request) -> web.Response:
        """身体事件：摸头 / 喂食 / 被扔出去；另接收「睡下 / 醒来」的同步（不生成回复）。"""
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "bad json"}, status=400)
        kind = str(data.get("kind") or "").strip()
        if kind in ("sleep", "wake"):
            # 桌面把她哄睡/叫醒 → QQ 那边也进入睡眠/醒来，只记状态，不生成回复
            self._sleeping = kind == "sleep"
            logger.info("[pet] 桌面把她" + ("哄睡了（QQ 也进入睡眠）" if self._sleeping else "叫醒了"))
            return web.json_response({"ok": True, "text": "", "sleeping": self._sleeping})
        try:
            power = int(data.get("power") or 0)
        except Exception:
            power = 0
        if kind == "pat":
            now = time.time()
            if now - self._last_pat < 5:
                logger.info("[pet] 摸头太密，5 秒内算一次，这次略过")
                return web.json_response({"ok": True, "text": "", "skipped": True})
            self._last_pat = now
            cue = "（我用手摸了摸你的头）"
        elif kind == "throw":
            cue = "（我把你拎起来扔了出去，你在桌面上一路弹了几下才停下）" if power else "（我把你扔了出去）"
        elif kind == "menu":
            image_b64 = ""
            att = data.get("attachment")
            if isinstance(att, dict) and isinstance(att.get("data"), str):
                image_b64 = att["data"]
                if len(image_b64) > 6 * 1024 * 1024:
                    return web.json_response({"ok": False, "error": "image too large"}, status=413)
            meme = str(data.get("image") or "").strip()
            if meme and image_b64:
                cue = f"（我把「{meme}」这张表情图举到你面前，就在你头顶）"
                timeout = float(self.conf.get("timeout", 90))
                try:
                    reply = await asyncio.wait_for(
                        self._deliver(
                            cue,
                            image_b64=image_b64,
                            brief_text="（对着这张图随口点评一句：15 字以内，直接说你的反应，别重复画面描述）",
                        ),
                        timeout=timeout,
                    )
                except asyncio.TimeoutError:
                    return web.json_response({"ok": False, "error": "timeout"}, status=504)
                except Exception as exc:  # noqa: BLE001
                    logger.warning(f"[pet] 配图点评失败：{exc!r}")
                    return web.json_response({"ok": False, "error": str(exc)}, status=500)
                self._log_shown(meme, reply)
                return web.json_response({"ok": True, "text": reply})
            cue = self._menu_cue(data)
            if not cue:
                return web.json_response({"ok": True, "text": "", "skipped": True})
        else:
            return web.json_response({"ok": False, "error": "unknown kind"}, status=400)
        timeout = float(self.conf.get("timeout", 90))
        try:
            reply = await asyncio.wait_for(self._deliver(cue, brief_text="（这是我手上做的动作，就跟我说一句反应，别太长）"), timeout=timeout)
        except asyncio.TimeoutError:
            return web.json_response({"ok": False, "error": "timeout"}, status=504)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[pet] 事件转发失败：{exc!r}")
            return web.json_response({"ok": False, "error": str(exc)}, status=500)
        return web.json_response({"ok": True, "text": reply})


    _ACTION_ONLY = re.compile(r"（[^（）]{0,80}）|\([^()]{0,80}\)|【[^】]{0,80}】|\[[^\]]{0,80}\]|\*[^*]{0,80}\*")


    @staticmethod
    def _host_headers() -> dict[str, str]:
        for rt_p in (
            Path.home() / ".dsh" / "dsh-pet" / "standalone-runtime.json",
            Path(r"/dsh-pet/standalone-runtime.json"),
        ):
            try:
                if rt_p.is_file():
                    rt_tok = str(json.loads(rt_p.read_text(encoding="utf-8")).get("token") or "").strip()
                    if rt_tok:
                        return {"X-DSH-Pet-Token": rt_tok}
            except (OSError, ValueError):
                pass
        try:
            tok_p = Path(r"/dsh-pet/control-token.txt")
            if tok_p.is_file():
                tok = tok_p.read_text(encoding="utf-8").strip()
                if tok:
                    return {"X-DSH-Pet-Token": tok}
        except OSError:
            pass
        logger.warning("[pet] 未能读取 3091 控制令牌（standalone-runtime.json / control-token.txt），同步请求可能被拒")
        return {}

    async def _push_say(self, text: str) -> None:
        """直接让桌宠冒一句话（不经过 QQ）。"""
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as sess:
                async with sess.post(
                    f"{self.host_url}/say",
                    headers=self._host_headers(),
                    json={"text": text},
                ) as resp:
                    if resp.status >= 400:
                        logger.warning(f"[pet] 推气泡被拒绝：HTTP {resp.status}")
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[pet] 推气泡失败：{exc!r}")

    # ---------------- 夜间睡觉 ----------------
    def _in_sleep_window(self) -> bool:
        raw = (self.sleep_hours or "").strip()
        if not raw:
            return False
        try:
            lo, hi = raw.split("-")
            lo, hi = int(lo) % 24, int(hi) % 24
        except ValueError:
            return False
        hour = time.localtime().tm_hour
        return (lo <= hour < hi) if lo <= hi else (hour >= lo or hour < hi)

    def _sleep_wake_hour(self) -> int:
        try:
            _lo, hi = str(self.sleep_hours or "23-8").split("-")
            return int(hi) % 24
        except (TypeError, ValueError):
            return 8

    def _sleep_plan_day(self, now: time.struct_time | None = None) -> str:
        now = now or time.localtime()
        timestamp = time.mktime(now)
        if now.tm_hour < self._sleep_wake_hour():
            timestamp -= 86400
        return time.strftime("%Y-%m-%d", time.localtime(timestamp))

    def _planned_bedtime_minute(self, plan_day: str) -> int:
        """Return tonight's deterministic bedtime on a 23:00 -> 25:00 scale."""
        raw = str(
            self.conf.get("sleep_random_window", "23:00-01:00")
            or "23:00-01:00"
        )
        try:
            left, right = raw.replace("—", "-").split("-", 1)
            start_h, start_m = (int(part) for part in left.split(":", 1))
            end_h, end_m = (int(part) for part in right.split(":", 1))
            start = (start_h % 24) * 60 + start_m % 60
            end = (end_h % 24) * 60 + end_m % 60
        except (TypeError, ValueError):
            start, end = 23 * 60, 25 * 60
        span = (end - start) % 1440
        if span <= 0:
            span = 1440
        seed = hashlib.sha256(
            f"dafeiyu-bedtime-v1:{plan_day}:{start}:{end}".encode("utf-8")
        ).digest()
        offset = int.from_bytes(seed[:8], "big") % (span + 1)
        minute = (start + offset) % 1440
        if minute < 12 * 60:
            minute += 1440
        return minute

    def _bedtime_reached(self, now: time.struct_time | None = None) -> bool:
        now = now or time.localtime()
        cur = now.tm_hour * 60 + now.tm_min
        if now.tm_hour < 12:
            cur += 1440
        return cur >= self._planned_bedtime_minute(self._sleep_plan_day(now))

    def _save_sleep_state(self) -> None:
        try:
            self._sleep_state_path.parent.mkdir(parents=True, exist_ok=True)
            self._sleep_state_path.write_text(
                json.dumps(
                    {"told_night": self._told_tonight},
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
        except OSError as exc:
            logger.warning(f"[pet] 睡眠状态没存下来：{exc!r}")

    async def _set_sleep(self, on: bool, auto: bool = False) -> None:
        """让桌宠躺下 / 起来（写 sleep 叶子）。auto=True 表示是定时睡，白天会自动叫醒。"""
        if self._sleeping == on:
            return
        # Keep the logical state even when the desktop host is temporarily down.
        # QQ replies, proactive silence and "go back to sleep after idle" must not
        # depend on the animation process being online.
        self._sleeping = on
        self._sleep_auto = bool(auto) if on else False
        logger.info(f"[pet] 逻辑状态：{'躺下睡了' if on else '醒了'}")
        try:
            route = "/sleep" if on else "/wake"
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as sess:
                async with sess.post(
                    f"{self.host_url}{route}",
                    headers=self._host_headers(),
                    params={"pet": "main"},
                    json={},
                ) as resp:
                    if resp.status >= 400:
                        raise RuntimeError(f"HTTP {resp.status}")
            logger.info(f"[pet] 桌面动画已同步：{'躺下睡了' if on else '醒了'}")
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[pet] 桌面动画同步失败，逻辑状态已保留：{exc!r}")

    async def _sleep_loop(self) -> None:
        """Randomly fall asleep between 23:00 and 01:00; wake at the window end."""
        while True:
            try:
                await asyncio.sleep(20)
                in_window = self._in_sleep_window()
                reached_bedtime = self._bedtime_reached()
                idle = time.time() - self._last_touch
                if (
                    in_window
                    and reached_bedtime
                    and not self._sleeping
                    and idle > 60
                ):
                    await self._set_sleep(True, auto=True)
                    night = self._sleep_plan_day()
                    if self.sleep_tell_qq and self._told_tonight != night:
                        self._told_tonight = night
                        self._save_sleep_state()
                        try:
                            await self._deliver(
                                "（今晚最后一次开口。直接对他说一句自然的晚安，先明确你要睡了，再让他也早点休息；不要用“哈啊、唔、嗯、唉”等拟声词，不要拖长省略号，不要解释设置或时间窗口）",
                                brief_text="（只写一句完整的话，不超过 30 字，不要拟声词）",
                                mirror=True,
                                force_mirror=True,
                                force_tts=True,
                                sleep_announcement=True,
                            )
                        except Exception as exc:  # noqa: BLE001
                            logger.warning(f"[pet] 睡前那句话没说成：{exc!r}")
                elif (
                    in_window
                    and reached_bedtime
                    and not self._sleeping
                    and idle > self.sleep_idle_minutes * 60
                ):
                    await self._set_sleep(True, auto=True)
                elif not in_window and self._sleeping and self._sleep_auto:
                    # 只把「定时睡」叫醒；你手动哄睡的，白天也继续睡，等你自己点起来
                    await self._set_sleep(False)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"[pet] 睡眠循环出错：{exc!r}")

    _SLEEP_WORDS = ("去睡", "睡觉", "睡吧", "该睡", "晚安", "睡一会", "睡一下", "快去睡", "早点睡", "困了就睡")
    _WAKE_WORDS = ("起来", "醒醒", "别睡", "起床", "不睡了", "醒一醒")

    def _sleep_intent(self, text: str) -> bool:
        t = (text or "").strip()
        if not t or len(t) > 40:
            return False
        if any(k in t for k in self._WAKE_WORDS):
            return False
        return any(k in t for k in self._SLEEP_WORDS)

    def _wake_intent(self, text: str) -> bool:
        t = (text or "").strip()
        if not t or len(t) > 40:
            return False
        return any(k in t for k in self._WAKE_WORDS)

    async def _wake_up_sleepy(self, event: AstrMessageEvent) -> None:
        """有人叫她（QQ 或桌面）→ 迷迷糊糊醒来，并给这一轮加困意提示。"""
        if not self._sleeping:
            return
        await self._set_sleep(False)
        event.set_extra("dafeiyu_sleepy_wake", True)
        logger.info(f"[pet] 被叫醒（迷迷糊糊）来自 {event.get_sender_id()}：{str(event.message_str or '')[:20]}")

    @filter.event_message_type(filter.EventMessageType.ALL, priority=90)
    async def _on_user_message(self, event: AstrMessageEvent):
        if event.get_extra("dafeiyu_pet"):
            return
        # 只有「主人在私聊里说话」才算叫她；群消息、别人的消息一律不打扰她睡觉
        if not event.is_private_chat():
            return
        sender = str(event.get_sender_id() or "")
        if str(self.user_id or "") and sender != str(self.user_id):
            return
        text = str(event.message_str or "")
        if not text.strip():
            # 空消息（QQ 的「输入状态」通知、撤回提示之类）不算叫她，别把她弄醒
            return
        self._last_touch = time.time()
        if self._wake_intent(text) and self._sleeping:
            await self._set_sleep(False)
            event.set_extra("dafeiyu_sleepy_wake", True)
            return
        if self._sleep_intent(text) and not self._sleeping:
            # 你在聊天里让她去睡 → 桌宠同步躺下，她回一句就睡
            await self._set_sleep(True)
            event.set_extra("dafeiyu_sleep_asked", True)
            logger.info(f"[pet] 聊天里让她睡觉：{text[:20]}")
            return
        await self._wake_up_sleepy(event)

    @filter.on_llm_request(priority=95)
    async def _sleepy_hint(self, event: AstrMessageEvent, req):
        if event.get_extra("dafeiyu_sleep_asked"):
            try:
                req.extra_user_content_parts.append(
                    TextPart(
                        text="（你让我去睡了，我也确实困得不行：回一句就乖乖躺下，别再没完没了地聊）"
                    ).mark_as_temp()
                )
            except Exception:  # noqa: BLE001
                pass
            return
        if not event.get_extra("dafeiyu_sleepy_wake"):
            return
        try:
            req.extra_user_content_parts.append(
                TextPart(
                    text="（我刚被你叫醒，眼睛还没睁开，说话带点困意、慢半拍；要是没什么正事，我就含糊应一声接着睡）"
                ).mark_as_temp()
            )
        except Exception:  # noqa: BLE001
            pass

    async def _whisper_loop(self) -> None:
        import random

        while True:
            delay = random.uniform(self.whisper_min * 60, self.whisper_max * 60)
            await asyncio.sleep(delay)
            try:
                # 睡着的时候不碎碎念
                if self._sleeping:
                    continue
                # 刚聊过就先不打扰
                if time.time() - self._last_touch < 600:
                    continue
                if self.conf.get("whisper_quiet_hours"):
                    lo, hi = str(self.conf.get("whisper_quiet_hours")).split("-")
                    hour = time.localtime().tm_hour
                    lo, hi = int(lo) % 24, int(hi) % 24
                    quiet = (lo <= hour < hi) if lo <= hi else (hour >= lo or hour < hi)
                    if quiet:
                        continue
                cue = "（你一个人在桌面上待着，没什么人理你，想说句话）"
                text = await self._deliver(
                    cue,
                    brief_text="（自言自语一句：20 字以内，像随口念叨，别说你在等我说话）",
                    mirror=False,
                )
                text = (text or "").strip()
                if text and text != "……":
                    await self._push_say(text)
                    logger.info(f"[pet] 碎碎念：{text[:40]}")
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"[pet] 碎碎念出错：{exc!r}")

    # ---------------- 注入与取回 ----------------
    def _platform(self):
        pm = getattr(self.context, "platform_manager", None)
        for inst in getattr(pm, "platform_insts", []) or []:
            meta = getattr(inst, "meta", lambda: None)()
            if meta is not None and getattr(meta, "id", "") == self.platform_id:
                return inst
        insts = getattr(getattr(self.context, "platform_manager", None), "platform_insts", []) or []
        return insts[0] if insts else None

    async def _deliver(
        self,
        text: str,
        image_b64: str = "",
        brief_text: str = "",
        mirror: bool = True,
        force_mirror: bool = False,
        force_tts: bool = False,
        sleep_announcement: bool = False,
        synthetic: bool = False,
        wait_timeout: float = 120.0,
    ) -> str:
        plat = self._platform()
        if plat is None:
            raise RuntimeError("没找到平台适配器")
        mid = f"pet-{uuid.uuid4().hex[:12]}"
        abm = AstrBotMessage()
        abm.type = MessageType.FRIEND_MESSAGE
        abm.self_id = ""
        abm.session_id = self.user_id
        abm.message_id = mid
        abm.sender = MessageMember(user_id=self.user_id, nickname="桌宠")
        if image_b64:
            logger.info(f"[pet] 收到带图请求 {len(image_b64)} 字符（走 qwen4-35b-a3b-vision 事无巨细看图），开查={bool(self.conf.get('revsearch_enabled', True))}")
            asked = text  # 「问出处」只看他自己打的字
            desc, lines = await asyncio.gather(
                self._describe_image(image_b64, user_text=asked),
                self._revsearch_lines(asked, image_b64),
            )
            if desc:
                text = text + "\n（我仔细看了你举到面前的图：\n" + desc + "）"
            else:
                text = text + "\n（我翻出一张图举到你面前，但我这边没看清画的是什么）"
            if lines:
                text = (
                    text
                    + "\n（我刚把这张图拿去查了一下，查到的是：\n"
                    + "\n".join(lines)
                    + "\n照这些回答他。别自己编，也别提「搜图」这种词；"
                    + "写着「只是有点像」的那条，说的时候留点余地，别当成定论）"
                )
        body = text if not self.brief else f"{text}\n（这是在桌面上直接跟我说话，回一两句就好）"
        if brief_text:
            body = f"{text}\n{brief_text}"

        abm.message = [Plain(body)]
        abm.message_str = body
        abm.raw_message = abm

        event = plat.create_event(abm)
        self._last_touch = time.time()
        event.set_extra("dafeiyu_pet", mid)
        event.set_extra("dafeiyu_pet_mirror", bool(mirror))
        if force_mirror:
            event.set_extra("dafeiyu_pet_force_mirror", True)
        if force_tts:
            event.set_extra("force_tts", True)
        if sleep_announcement:
            event.set_extra("dafeiyu_sleep_announcement", True)
        if synthetic or bool(brief_text) or sleep_announcement:
            event.set_extra("dafeiyu_pet_synthetic", True)
        # 陪伴学习每分钟自动截屏注入的那种：不是他在说话，别拿它当「他活跃」
        event.set_extra("_debounce_merged", True)  # 跳过消息防抖，别等 8 秒

        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._waits[mid] = fut
        try:
            plat.commit_event(event)
            return await asyncio.wait_for(fut, timeout=max(30.0, float(wait_timeout or 120.0)))
        finally:
            self._waits.pop(mid, None)

    @staticmethod
    def _prepare_native_image_uri(data_b64: str) -> str:
        """U6 将桌宠传来的 base64 图片规范化为 <=1280px 的清晰 data URI 直喂原生多模态 qwen4-max。"""
        try:
            raw_b64 = str(data_b64 or "").strip()
            if raw_b64.startswith("data:image/"):
                _, _, raw_b64 = raw_b64.partition(",")
            raw = base64.b64decode(raw_b64)
            if not raw:
                return ""
            try:
                import io
                from PIL import Image as PilImage

                with PilImage.open(io.BytesIO(raw)) as im:
                    if getattr(im, "is_animated", False):
                        im.seek(0)
                    if im.mode in ("RGBA", "LA", "PA") or (im.mode == "P" and "transparency" in im.info):
                        bg = PilImage.new("RGB", im.size, (255, 255, 255))
                        rgba = im.convert("RGBA")
                        bg.paste(rgba, mask=rgba.split()[-1])
                        im = bg
                    elif im.mode != "RGB":
                        im = im.convert("RGB")
                    if max(im.size) > 1280:
                        im.thumbnail((1280, 1280), PilImage.Resampling.LANCZOS)
                    out = io.BytesIO()
                    im.save(out, format="JPEG", quality=88, optimize=True)
                    enc = base64.b64encode(out.getvalue()).decode("ascii")
                    return f"data:image/jpeg;base64,{enc}"
            except Exception:
                if len(raw) > 1_500_000:
                    return ""
                mime = (
                    "image/png"
                    if raw[:8] == b"\x89PNG\r\n\x1a\n"
                    else ("image/webp" if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP" else "image/jpeg")
                )
                return f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}"
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[pet] 图片规范化失败：{exc!r}")
            return ""

    def _save_image(self, data_b64: str) -> str:
        try:
            raw = base64.b64decode(data_b64)
            if not raw:
                return ""
            d = Path("data") / "plugin_data" / "dafeiyu_pet"
            d.mkdir(parents=True, exist_ok=True)
            p = d / f"in-{uuid.uuid4().hex[:10]}.jpg"
            p.write_bytes(raw)
            return str(p)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[pet] 图片存不下来：{exc!r}")
            return ""

    @filter.on_decorating_result()
    async def _grab(self, event: AstrMessageEvent):
        mid = event.get_extra("dafeiyu_pet")
        if not mid:
            return
        fut = self._waits.get(mid)
        result = None
        try:
            result = event.get_result()
            chain = getattr(result, "chain", []) if result else []
            parts = []
            for comp in chain:
                if isinstance(comp, Plain):
                    parts.append(comp.text)
            text = "".join(parts).strip()
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[pet] 取回复出错：{exc!r}")
            text = ""
        if (
            result is not None
            and event.get_extra("dafeiyu_sleep_announcement", False)
            and text
        ):
            spoken = text.strip()
            filler = re.compile(
                r"^(?:哈啊|哈欠|哈哈?|啊+|唔+|嗯+|唉+|呼+|呜+|呃+)[，,、\s…\.]*"
            )
            for _ in range(3):
                cleaned = filler.sub("", spoken).strip()
                if cleaned == spoken:
                    break
                spoken = cleaned
            spoken = re.sub(r"(?:…+|\.{3,})", "，", spoken)
            pieces = [
                part.strip(" ，,、")
                for part in re.split(r"[。！？!?]+", spoken)
                if part.strip(" ，,、")
            ]
            spoken = "，".join(pieces)
            spoken = re.sub(r"[，,]{2,}", "，", spoken).strip("，,、 ")
            if not spoken:
                spoken = "宝宝，我撑不住先睡啦，你也早点休息。"
            elif not spoken.endswith(("。", "！", "？")):
                spoken += "。"
            text = spoken
            result.chain.clear()
            result.chain.append(Plain(spoken))
        force_mirror = bool(event.get_extra("dafeiyu_pet_force_mirror", False))
        should_mirror = force_mirror or (
            self.mirror_to_qq
            and event.get_extra("dafeiyu_pet_mirror", True)
        )
        if result is not None and not should_mirror:
            result.chain.clear()  # 不镜像时才拦下来
        if fut is not None and not fut.done():
            fut.set_result(text or "……")
