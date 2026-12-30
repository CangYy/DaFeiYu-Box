"""大肥鱼精标动图与定制表情插件（基于 Loping151/dsh-nekowhale-stickers，Apache-2.0 / CC BY-NC 4.0）。

功能：
1. 322 张大肥鱼 / 大肥鱼和GPT娘 精标动图知识库按情绪与场景关键词检索、按需懒下载缓存、最近去重；
2. 6 套本地动态 GIF 模板渲染：大肥鱼举牌 / 想 / 葱卷 / 上联 / 下联 / 抱（贴 QQ 头像）；
3. QQ 端自动附加 sub_type=1 / subType=1 以原生动画表情形式发送（失败自动回退标准图片发送）；
4. 双入口：角色自然语言自主选用/定制（每轮硬限最多 1 张，桌宠会话自动隐藏工具）+ 手动指令
   （/鱼图 /举牌 /想 /葱卷 /上联 /下联 /抱）。
"""

from __future__ import annotations


def _dfy_box_runtime():
    import importlib.util, os, sys
    from pathlib import Path as _P
    mod = sys.modules.get("_dfy_box_runtime")
    if mod is not None:
        return mod
    here = _P(__file__).resolve()
    cands = []
    env_r = os.environ.get("DAFEIYU_BOX_ROOT", "").strip()
    if env_r:
        cands.append(_P(env_r) / "engine" / "plugins" / "shared" / "box_runtime.py")
    for p in [here.parent, *here.parents]:
        cands.append(p / "shared" / "box_runtime.py")
        cands.append(p / "engine" / "plugins" / "shared" / "box_runtime.py")
    for c in cands:
        if c.is_file():
            spec = importlib.util.spec_from_file_location("_dfy_box_runtime", str(c))
            if spec and spec.loader:
                m = importlib.util.module_from_spec(spec)
                sys.modules["_dfy_box_runtime"] = m
                spec.loader.exec_module(m)
                return m
    raise RuntimeError("DaFeiYu-Box box_runtime.py not found")

import asyncio
import json
import os
import random
import re
import time
import urllib.request
import uuid
from collections import deque
from pathlib import Path
from typing import Any

from astrbot import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import At, Image
from astrbot.api.star import Context, Star
from astrbot.core.config.astrbot_config import AstrBotConfig
from astrbot.core.message.message_event_result import MessageChain

TOOL_NAMES = ("send_whale_sticker", "make_whale_meme")

TEMPLATE_ALIASES: dict[str, tuple[str, str, int]] = {
    "举牌": ("大肥鱼举牌", "text", 40),
    "大肥鱼举牌": ("大肥鱼举牌", "text", 40),
    "sign": ("大肥鱼举牌", "text", 40),
    "想": ("大肥鱼想", "text", 20),
    "大肥鱼想": ("大肥鱼想", "text", 20),
    "think": ("大肥鱼想", "text", 20),
    "葱卷": ("大肥鱼葱卷", "text", 60),
    "大肥鱼葱卷": ("大肥鱼葱卷", "text", 60),
    "scroll": ("大肥鱼葱卷", "text", 60),
    "上联": ("大肥鱼上联", "text", 12),
    "大肥鱼上联": ("大肥鱼上联", "text", 12),
    "couplet_top": ("大肥鱼上联", "text", 12),
    "下联": ("大肥鱼下联", "text", 12),
    "大肥鱼下联": ("大肥鱼下联", "text", 12),
    "couplet_bottom": ("大肥鱼下联", "text", 12),
    "抱": ("大肥鱼抱", "image", 0),
    "大肥鱼抱": ("大肥鱼抱", "image", 0),
    "hug": ("大肥鱼抱", "image", 0),
}

DEFAULT_RANDOM_MOODS = ("开心", "兴奋", "得意", "喜欢", "卖萌", "摸鱼", "比心", "吃瓜", "害羞", "搞怪")

MOOD_FALLBACK_MAP: dict[str, str] = {
    "贴贴": "喜欢",
    "撒娇": "卖萌",
    "温柔": "安慰",
    "困": "疲惫",
    "累": "疲惫",
    "抱抱": "喜欢",
    "亲亲": "喜欢",
    "委屈": "难过",
    "笑死": "大笑",
    "哈哈": "大笑",
    "翻白眼": "无语",
    "吐槽": "嘲讽",
    "问号": "疑惑",
    "早安": "打招呼",
    "晚安": "疲惫",
}


def normalize_template(name: str) -> tuple[str, str, int] | None:
    """将用户输入或模型传入的模板别名归一化为 (官方模板名, 'text'|'image', 最大字数)。"""
    key = re.sub(r"\s+", "", (name or "").strip()).lower()
    return TEMPLATE_ALIASES.get(key)


def parse_search_output(stdout_text: str) -> list[dict[str, str]]:
    """解析 `nekowhale-stickers search` 的 JSON 或纯文本行输出。"""
    s = (stdout_text or "").strip()
    if not s:
        return []
    if s.startswith("[") or s.startswith("{"):
        try:
            data = json.loads(s)
            items = data if isinstance(data, list) else (data.get("results") or data.get("items") or [])
            out: list[dict[str, str]] = []
            for it in items:
                if not isinstance(it, dict):
                    continue
                sid = str(it.get("id") or it.get("stem") or it.get("name") or "").strip()
                if not sid:
                    continue
                out.append({
                    "id": sid,
                    "name": str(it.get("name") or sid),
                    "emotion": str(it.get("emotion") or ""),
                    "use": str(it.get("use") or ""),
                    "desc": str(it.get("desc") or ""),
                    "pack": str(it.get("pack") or ""),
                })
            return out
        except ValueError:
            pass

    out = []
    for raw in s.splitlines():
        line = raw.strip()
        if not line or "｜" not in line:
            continue
        parts = [p.strip() for p in line.split("｜")]
        stem = parts[0]
        if not stem:
            continue
        out.append({
            "id": stem,
            "name": stem.split("_", 1)[-1] if "_" in stem else stem,
            "emotion": parts[1] if len(parts) > 1 else "",
            "use": parts[2] if len(parts) > 2 else "",
            "desc": "",
            "pack": "",
        })
    return out


def download_qq_avatar(qq_id: str, out_path: str) -> str:
    """下载 QQ 公开头像（640px）用于「大肥鱼抱」动图合成。"""
    qq = re.sub(r"\D+", "", str(qq_id or ""))
    if not qq:
        raise ValueError("缺少有效的 QQ 号")
    url = f"https://q1.qlogo.cn/g?b=qq&nk={qq}&s=640"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=15) as r:
        data = r.read()
    if len(data) < 200:
        raise RuntimeError("头像数据异常")
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    Path(out_path).write_bytes(data)
    return out_path


class DafeiyuStickers(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.conf = config
        self._recent_maxlen = max(4, int(self._opt("dedupe_recent", 12) or 12))
        self._recent_by_session: dict[str, deque[str]] = {}
        self._last_cleanup_ts: float = 0.0
        self._render_lock = asyncio.Lock()

    def _recent_for(self, event: AstrMessageEvent) -> deque[str]:
        umo = str(getattr(event, "unified_msg_origin", "") or "default")
        dq = self._recent_by_session.get(umo)
        if dq is None:
            dq = deque(maxlen=self._recent_maxlen)
            self._recent_by_session[umo] = dq
            while len(self._recent_by_session) > 64:
                self._recent_by_session.pop(next(iter(self._recent_by_session)), None)
        return dq

    def _opt(self, key: str, default: Any) -> Any:
        try:
            v = self.conf.get(key)
            return default if v is None else v
        except Exception:  # noqa: BLE001
            return default

    def _is_desk_pet_session(self, event: AstrMessageEvent) -> bool:
        umo = str(getattr(event, "unified_msg_origin", "") or "").lower()
        return "webchat:" in umo or "desk-pet" in umo

    def _cli_paths(self) -> tuple[str, str, str, str]:
        node = str(self._opt("node_exe", "node") or "node").strip()
        cli = str(
            self._opt(
                "cli_js",
                str(_dfy_box_runtime().userdata_dir() / "stickers" / "pack" / "lib" / "cli.js"),
            )
            or ""
        ).strip()
        data_dir = str(
            self._opt(
                "data_dir",
                str(_dfy_box_runtime().plugin_data_dir() / "astrbot_plugin_dafeiyu_stickers" / "kit-data"),
            )
            or ""
        ).strip()
        packs = str(self._opt("packs", "大肥鱼,大肥鱼和GPT娘") or "大肥鱼,大肥鱼和GPT娘").strip()
        os.makedirs(data_dir, exist_ok=True)
        return node, cli, data_dir, packs

    def _cleanup_old_renders(self, render_dir: str) -> None:
        now = time.time()
        try:
            for ent in os.scandir(render_dir):
                if ent.is_file() and now - ent.stat().st_mtime > 43200:
                    os.remove(ent.path)
        except OSError:
            pass

    async def _run_cli(self, args: list[str], packs_override: str = "") -> tuple[int, str, str]:
        node, cli, data_dir, default_packs = self._cli_paths()
        if not os.path.isfile(cli):
            return 1, "", f"找不到表情包引擎：{cli}"
        packs = (packs_override or default_packs).strip()
        cmd = [node, cli, *args, "--data", data_dir]
        if packs:
            cmd.extend(["--packs", packs])
        timeout = max(10, int(self._opt("timeout_seconds", 35) or 35))
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            try:
                proc.kill()
                await proc.wait()
            except Exception:  # noqa: BLE001
                pass
            return 124, "", f"表情包处理超时（>{timeout}秒）"
        return (
            proc.returncode or 0,
            (out_b or b"").decode("utf-8", errors="replace").strip(),
            (err_b or b"").decode("utf-8", errors="replace").strip(),
        )

    async def _send_gif_sticker(self, event: AstrMessageEvent, gif_path: str, summary: str = "[大肥鱼]") -> bool:
        """优先以 QQ 动画表情（sub_type=1）发出，失败回退标准图片发送。"""
        if not gif_path or not os.path.isfile(gif_path):
            return False
        as_sticker = bool(self._opt("send_as_qq_sticker", True))
        if as_sticker:
            try:
                from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
                    AiocqhttpMessageEvent,
                )

                if isinstance(event, AiocqhttpMessageEvent):
                    chain = MessageChain(chain=[Image(file=gif_path)])
                    ob = await event._parse_onebot_json(chain)
                    data = ob[0]["data"]
                    data["summary"] = summary
                    data["sub_type"] = 1
                    data["subType"] = 1
                    await event.bot.send(event.message_obj.raw_message, ob)
                    return True
            except Exception as e:  # noqa: BLE001
                logger.warning("[dafeiyu_stickers] QQ 表情段投递回退为普通图片：%s", repr(e)[:120])

        try:
            await event.send(MessageChain([Image.fromFileSystem(gif_path)]))
            return True
        except Exception as e:  # noqa: BLE001
            logger.warning("[dafeiyu_stickers] 发送 GIF 失败：%s", repr(e)[:140])
            return False

    # ---------- 桌宠会话隐藏发图工具 ----------
    @filter.on_llm_request(priority=-15)
    async def gate_sticker_tools(self, event: AstrMessageEvent, req):
        if bool(self._opt("enable", True)) and not self._is_desk_pet_session(event):
            return
        ft = getattr(req, "func_tool", None)
        if ft is not None and getattr(ft, "tools", None):
            for name in TOOL_NAMES:
                ft.remove_tool(name)

    # ---------- 核心能力：搜索发图 & 本地渲染 ----------
    async def _pick_and_send(self, event: AstrMessageEvent, query: str, pack: str = "all") -> str:
        q = (query or "").strip()
        if not q or q in ("随机", "random", "随便"):
            q = random.choice(DEFAULT_RANDOM_MOODS)
        packs_override = ""
        p_norm = (pack or "all").strip()
        if p_norm in ("大肥鱼", "大肥鱼和GPT娘"):
            packs_override = p_norm

        rc, out, err = await self._run_cli(["search", q, "-n", "8", "--json"], packs_override=packs_override)
        items = parse_search_output(out)
        if not items and rc == 0:
            # 没直接命中时尝试口语同义情绪词或前两字兜底
            alt = next((v for k, v in MOOD_FALLBACK_MAP.items() if k in q), "")
            if alt:
                _, out2, _ = await self._run_cli(["search", alt, "-n", "8", "--json"], packs_override=packs_override)
                items = parse_search_output(out2)
            if not items and len(q) > 2:
                _, out3, _ = await self._run_cli(["search", q[:2], "-n", "6", "--json"], packs_override=packs_override)
                items = parse_search_output(out3)
        if not items:
            return f"图库里暂时没搜到跟「{q}」贴合的大肥鱼动图，可以换个情绪词试试。"

        # 去重：优先挑当前会话最近没发过的，前 3 个里微随机防呆板
        recent_dq = self._recent_for(event)
        fresh = [it for it in items if it["id"] not in recent_dq]
        pool = fresh[:3] if fresh else items[:3]
        chosen = random.choice(pool)

        rc2, out2, err2 = await self._run_cli(["get", chosen["id"], "--json"], packs_override=packs_override)
        if rc2 != 0 or not out2:
            return f"拉取大肥鱼动图失败：{err2 or '网络异常'}"
        try:
            meta = json.loads(out2)
        except ValueError:
            return f"解析动图信息失败：{out2[:100]}"

        gif_path = str(meta.get("path") or "")
        name = str(meta.get("name") or chosen["name"])
        use_hint = str(meta.get("use") or chosen.get("use") or "").strip()
        ok = await self._send_gif_sticker(event, gif_path, summary=f"[大肥鱼·{name}]")
        if not ok:
            return f"动图「{name}」发送失败。"

        recent_dq.append(chosen["id"])
        try:
            event.set_extra("_dafeiyu_sticker_sent", True)
        except Exception:  # noqa: BLE001
            pass
        logger.info("[dafeiyu_stickers] 已发送动图：%s（query=%s）", chosen["id"], q)
        text_already_sent = False
        try:
            text_already_sent = bool(event.get_extra("_dafeiyu_text_sent_this_turn"))
        except Exception:  # noqa: BLE001
            pass
        if text_already_sent:
            tail = "。你刚才调用工具前写的文字已经发给对方了，切勿重复说一遍；若已说完请直接回复 [SILENT]，否则只补一小句新内容。"
        else:
            tail = "。请现在直接写出你本轮要发给对方的完整回复（不要回 [SILENT]），也无需解说发了图。"
        return (
            f"已发出一张大肥鱼动图「{name}」"
            + (f"（{use_hint}）" if use_hint else "")
            + tail
        )

    async def _render_and_send(
        self,
        event: AstrMessageEvent,
        template: str,
        text: str = "",
        target_qq: str = "",
    ) -> str:
        norm = normalize_template(template)
        if not norm:
            return "不支持这个模板，可选：举牌、想、葱卷、上联、下联、抱。"
        tpl_name, kind, max_len = norm
        _, _, data_dir, _ = self._cli_paths()
        render_dir = os.path.join(data_dir, "renders")
        os.makedirs(render_dir, exist_ok=True)
        now_ts = time.time()
        if now_ts - self._last_cleanup_ts >= 600.0:
            self._last_cleanup_ts = now_ts
            await asyncio.to_thread(self._cleanup_old_renders, render_dir)
        out_gif = os.path.join(render_dir, f"{uuid.uuid4().hex[:12]}.gif")
        tmp_avatar = ""

        try:
            if kind == "image":
                qq = ""
                # 优先从消息 @ 组件取真实 QQ 号，避免把昵称里的数字误抽成 QQ 号
                for comp in getattr(getattr(event, "message_obj", None), "message", []) or []:
                    if isinstance(comp, At) and getattr(comp, "qq", None):
                        qq = re.sub(r"\D+", "", str(comp.qq))
                        if qq:
                            break
                if not qq and target_qq:
                    m_qq = re.search(r"(?<!\d)(\d{5,12})(?!\d)", str(target_qq))
                    if m_qq:
                        qq = m_qq.group(1)
                if not qq:
                    qq = re.sub(r"\D+", "", str(event.get_sender_id() or ""))
                if not qq:
                    return "需要一个 QQ 号才能拉头像做「大肥鱼抱」。"
                tmp_avatar = os.path.join(render_dir, f"avatar-{qq}-{uuid.uuid4().hex[:6]}.png")
                await asyncio.to_thread(download_qq_avatar, qq, tmp_avatar)
                args = ["render", tpl_name, "--image", tmp_avatar, "-o", out_gif]
                label = f"{tpl_name}（头像 {qq}）"
            else:
                txt = (text or "").strip()
                if not txt:
                    return f"做「{tpl_name}」需要填一句要写上去的话。"
                if max_len > 0 and len(txt) > max_len:
                    txt = txt[:max_len]
                args = ["render", tpl_name, txt, "-o", out_gif]
                label = f"{tpl_name}「{txt}」"

            async with self._render_lock:
                rc, _, err = await self._run_cli(args)
            if rc != 0 or not os.path.isfile(out_gif):
                return f"制作动图失败：{err or '渲染异常'}"

            ok = await self._send_gif_sticker(event, out_gif, summary=f"[{tpl_name}]")
            if not ok:
                return f"动图 {label} 做好了但发送失败。"

            try:
                event.set_extra("_dafeiyu_sticker_sent", True)
            except Exception:  # noqa: BLE001
                pass
            logger.info("[dafeiyu_stickers] 已渲染并发送模板动图：%s", label)
            text_already_sent = False
            try:
                text_already_sent = bool(event.get_extra("_dafeiyu_text_sent_this_turn"))
            except Exception:  # noqa: BLE001
                pass
            if text_already_sent:
                return f"已现场做好并发出动态表情包 {label}。你刚才调用工具前写的文字已经发给对方了，切勿重复说一遍；若已说完请直接回复 [SILENT]，否则只补一小句新内容。"
            return f"已现场做好并发出动态表情包 {label}。请现在直接写出你本轮要发给对方的完整回复（不要回 [SILENT]），也无需解释怎么生成的。"
        except Exception as e:  # noqa: BLE001
            logger.warning("[dafeiyu_stickers] 渲染异常：%s", repr(e)[:160])
            return f"做这张动图时出了点小状况：{repr(e)[:100]}"
        finally:
            if tmp_avatar and os.path.isfile(tmp_avatar):
                try:
                    os.remove(tmp_avatar)
                except OSError:
                    pass

    # ---------- LLM 自主调用入口（单轮硬限最多 1 张） ----------
    def _already_sent_this_turn(self, event: AstrMessageEvent) -> bool:
        try:
            return bool(event.get_extra("_dafeiyu_sticker_sent"))
        except Exception:  # noqa: BLE001
            return False

    @filter.llm_tool(name="send_whale_sticker")
    async def send_whale_sticker(
        self,
        event: AstrMessageEvent,
        query: str = "",
        pack: str = "all",
    ) -> str:
        """从大肥鱼与GPT娘 322 张精标动图库里按情绪或场景挑 1 张最贴合的动图发到当前聊天。

        平时聊天气氛正好到了、想配张动图活跃气氛（卖萌/吐槽/撒娇/摸鱼/贴贴/比心/吃瓜/翻白眼），或对方明确要大肥鱼表情包时可按需调用。
        参考用法（非强制，纯打字更自然时不必发）：如对方调侃「又在摸鱼」「发个表情包嘲笑我」「夸我」「笑死」且你正好想配图时，可传 query="摸鱼"/"嘲笑"/"翻白眼"/"比心"/"偷笑"。
        注意：语音回复轮或正处于认真亲密/哄睡氛围时不要乱发梗图；每轮最多发 1 张，别连刷，平时也别每轮都发。
        重要：调用本工具时不要同时输出任何文字回复或动作描写，直接发起调用，等工具返回结果后再一次性写出本轮完整回复（不要回 [SILENT]）。

        Args:
            query(string): 想要表达的情绪或场景中文关键词（如 "摸鱼"、"比心"、"吃瓜"、"委屈"、"猫猫搓手"、"熬夜"）
            pack(string): 可选 "all"（两套都搜，默认）、"大肥鱼"（单人）或 "大肥鱼和GPT娘"（双人互动）
        """
        if not bool(self._opt("enable", True)) or self._is_desk_pet_session(event):
            return "当前场景不发表情包。"
        if self._already_sent_this_turn(event):
            return "这一轮已经发过一张大肥鱼表情包了，别连刷。"
        return await self._pick_and_send(event, query=query, pack=pack)

    @filter.llm_tool(name="make_whale_meme")
    async def make_whale_meme(
        self,
        event: AstrMessageEvent,
        template: str = "举牌",
        text: str = "",
        target_qq: str = "",
    ) -> str:
        """现场把一句专属文字或对方头像做进大肥鱼动态表情包并发到当前聊天。

        当你想举牌吐槽/提醒他（如「早点睡觉」「代码一遍过」）、做「大肥鱼想 XXX」、写上下联/葱卷，或者做「大肥鱼抱」抱对方头像时调用。
        每轮最多发 1 张，语音回复或亲密氛围时别乱用。
        重要：调用本工具时不要同时输出任何文字回复或动作描写，直接发起调用，等工具返回结果后再一次性写出本轮完整回复（不要回 [SILENT]）。

        Args:
            template(string): 模板名："举牌"、"想"、"葱卷"、"上联"、"下联"、"抱"
            text(string): 写进表情包的简短中文（举牌<=40字、想<=20字、葱卷<=60字、上下联<=12字；模板为"抱"时留空）
            target_qq(string): 模板为"抱"时要抱的 QQ 号，留空默认抱当前说话人的头像
        """
        if not bool(self._opt("enable", True)) or self._is_desk_pet_session(event):
            return "当前场景不制作表情包。"
        if self._already_sent_this_turn(event):
            return "这一轮已经发过一张大肥鱼表情包了，别连刷。"
        return await self._render_and_send(event, template=template, text=text, target_qq=target_qq)

    # ---------- 手动指令（零 LLM 消耗） ----------
    def _cmd_arg(self, event: AstrMessageEvent, cmd: str) -> str:
        msg = str(getattr(event, "message_str", "") or "").strip()
        return re.sub(rf"^/?{re.escape(cmd)}\s*", "", msg, count=1).strip()

    @filter.command("鱼图")
    async def cmd_sticker(self, event: AstrMessageEvent):
        """搜索并发一张大肥鱼精标动图：/鱼图 <情绪或场景词|随机|出处>"""
        if not bool(self._opt("enable", True)):
            return
        q = self._cmd_arg(event, "鱼图")
        if q in ("出处", "关于", "credit"):
            yield event.plain_result(
                "大肥鱼精标动图与定制模板来自 Loping151/dsh-nekowhale-stickers（Apache-2.0），"
                "原画与模板由 B站「可以叫我云大人/雾雪」(kiriyuki.com) 创作（CC BY-NC 4.0，仅个人非商用）。"
            )
            return
        res = await self._pick_and_send(event, query=q or "随机")
        if "已发出" not in res:
            yield event.plain_result(res)

    @filter.command("举牌")
    async def cmd_sign(self, event: AstrMessageEvent):
        """生成「大肥鱼举牌」动态表情：/举牌 <文字>"""
        txt = self._cmd_arg(event, "举牌")
        if not txt:
            yield event.plain_result("用法：/举牌 今天也要早点睡")
            return
        res = await self._render_and_send(event, template="举牌", text=txt)
        if "已现场做好" not in res:
            yield event.plain_result(res)

    @filter.command("想")
    async def cmd_think(self, event: AstrMessageEvent):
        """生成「大肥鱼想」动态表情：/想 <文字>"""
        txt = self._cmd_arg(event, "想")
        if not txt:
            yield event.plain_result("用法：/想 下班吃饭")
            return
        res = await self._render_and_send(event, template="想", text=txt)
        if "已现场做好" not in res:
            yield event.plain_result(res)

    @filter.command("葱卷")
    async def cmd_scroll(self, event: AstrMessageEvent):
        """生成「大肥鱼葱卷」动态表情：/葱卷 <文字>"""
        txt = self._cmd_arg(event, "葱卷")
        if not txt:
            yield event.plain_result("用法：/葱卷 一段吐槽或祝福")
            return
        res = await self._render_and_send(event, template="葱卷", text=txt)
        if "已现场做好" not in res:
            yield event.plain_result(res)

    @filter.command("上联")
    async def cmd_couplet_top(self, event: AstrMessageEvent):
        """生成「大肥鱼上联」动态表情：/上联 <不超过12字>"""
        txt = self._cmd_arg(event, "上联")
        if not txt:
            yield event.plain_result("用法：/上联 代码一遍过")
            return
        res = await self._render_and_send(event, template="上联", text=txt)
        if "已现场做好" not in res:
            yield event.plain_result(res)

    @filter.command("下联")
    async def cmd_couplet_bottom(self, event: AstrMessageEvent):
        """生成「大肥鱼下联」动态表情：/下联 <不超过12字>"""
        txt = self._cmd_arg(event, "下联")
        if not txt:
            yield event.plain_result("用法：/下联 报错全退散")
            return
        res = await self._render_and_send(event, template="下联", text=txt)
        if "已现场做好" not in res:
            yield event.plain_result(res)

    @filter.command("抱")
    async def cmd_hug(self, event: AstrMessageEvent):
        """生成「大肥鱼抱」头像动态表情：/抱 [QQ号或@某人]"""
        arg = self._cmd_arg(event, "抱")
        res = await self._render_and_send(event, template="抱", target_qq=arg)
        if "已现场做好" not in res:
            yield event.plain_result(res)
