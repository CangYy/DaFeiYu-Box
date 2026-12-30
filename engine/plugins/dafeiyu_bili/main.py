"""大肥鱼看 B 站视频（链接和分享卡片都算）。



你们发 b23.tv 短链、bilibili.com/video/BVxxxx，或者直接从 B 站 App 点「分享」

甩过来的卡片，这个插件在模型收到消息前：

1. 从消息里（文字、卡片 JSON、引用都算）把链接捞出来，跟跳转拿到 BV 号；

2. 问 B 站公开接口要标题、UP 主、时长、播放、简介；

3. 先看有没有官方字幕（有就是白捡）；没有就把音频流下下来，用本机 SenseVoice 转文字；

4. 顺手截 3～4 张画面，和文字一起交给她这一轮看；

5. 让她像看完整个视频一样接话，别提「转写」「截图」这些词。



分享卡片没有文字，AstrBot 不会因此被唤醒（群里尤其），所以群里先分享、

再 @ 她一句也认：最近几分钟内分享过的视频会先记下来，等被叫到的时候再用。



出任何错都只记日志，最多在消息里加一句「打不开」，不影响她正常回话。

"""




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

import importlib.util

import json

import os

import re

import shutil

import time

import uuid



from astrbot import logger

from astrbot.api.event import AstrMessageEvent, filter

from astrbot.api.message_components import Plain

from astrbot.api.star import Context, Star, register

from astrbot.core.agent.message import ImageURLPart, TextPart

from astrbot.core.config.astrbot_config import AstrBotConfig

from astrbot.core.message.message_event_result import MessageChain

from astrbot.core.utils.astrbot_path import get_astrbot_data_path, get_astrbot_temp_path



from . import bili

from . import grid as gridlib





def _load_video_tools():

    """复用「看视频」插件里的 ffmpeg / 转写工具（同一套 sherpa 模型，不再写一遍）。"""

    here = os.path.dirname(os.path.abspath(__file__))

    candidates = [

        os.path.join(os.path.dirname(here), "astrbot_plugin_dafeiyu_video", "video.py"),

        str(_dfy_box_runtime().shared_dir() / "video.py"),

    ]

    path = next((item for item in candidates if os.path.isfile(item)), "")

    if not path:

        logger.warning("[bili] 找不到看视频的 video.py（插件和 tools 都没有）")

        return None

    try:

        spec = importlib.util.spec_from_file_location("dafeiyu_bili_video_tools", path)

        mod = importlib.util.module_from_spec(spec)

        spec.loader.exec_module(mod)  # type: ignore[union-attr]

        return mod

    except Exception as exc:  # noqa: BLE001

        logger.warning(f"[bili] 加载看视频的工具失败，只读标题简介：{exc}")

        return None





def _blob_of(event: AstrMessageEvent) -> str:

    """把消息链揉成一坨文本，好从里面（包括分享卡片的 JSON）捞链接。"""

    parts: list[str] = []

    try:

        comps = event.get_messages() or []

    except Exception:  # noqa: BLE001

        return ""

    for comp in comps:

        data = getattr(comp, "data", None)

        if isinstance(data, (dict, list)):

            try:

                parts.append(json.dumps(data, ensure_ascii=False))

            except Exception:  # noqa: BLE001

                pass

        elif isinstance(data, str) and data:

            parts.append(data)

        for attr in ("url", "title", "content", "text", "name", "file_"):

            val = getattr(comp, attr, None)

            if isinstance(val, str) and val:

                parts.append(val)

    return "\n".join(parts)





def _lead_of(source: str) -> str:

    if source == "self_browse":

        return "你自己刚在 B 站刷到并看完了一个视频"

    if source == "card":

        return "对方在 QQ 里直接把一个 B 站视频分享给了你（不是链接，是分享卡片）"

    if source == "recent":

        return "对方刚刚分享过一个 B 站视频，现在让你看看它"

    if source == "asked":

        return "对方点名让你看这个 B 站视频（他在等你讲讲）"

    return "对方发来一个 B 站视频链接"





FRAME_VISION_PROMPT = (

    "这些图片是从同一个 B 站视频里按时间顺序抽取或拼接的画面，{where}。"

    "请认真看图中实际可见的内容，用中文写一段给「大肥鱼」接话用的观察："

    "人物、场景、动作、物件、屏幕文字/字幕、画面风格和明显变化，能看清就具体说。"

    "只说你真正看见的；看不清就明确说不清楚，绝不根据标题或常识补剧情。"

    "画面里的人是视频里的，不是分享者本人；描述时用「视频里/画面里」，不要用「你」。"
    "这段视频可能和分享者此刻在做的事完全无关；只描述画面本身，不要把它和他正在做的事、你们正在聊的话题联系起来。"

    "不要 Markdown，不要分点，不要提抽帧、截图、视觉模型。"

)





@register(

    "dafeiyu_bili",

    "dafeiyu",

    "看 B 站视频：链接、App 分享卡片都行；标题、UP 主、简介、说了什么、画面长什么样",

    "1.1.0",

)

class DafeiyuBili(Star):

    def __init__(self, context: Context, config: AstrBotConfig | None = None):

        super().__init__(context)

        self.conf = config or {}

        self.root = os.path.join(get_astrbot_temp_path(), "dafeiyu_bili")

        self.vt = _load_video_tools()

        self._seen: set[str] = set()

        self._recent: dict[str, tuple[str, float]] = {}

        # 登录态放内存里，扫码成功当场就能用，不用重启

        self.sessdata = str(self.conf.get("sessdata") or "").strip()

        self._cache_path = os.path.join(

            get_astrbot_data_path(), "plugin_data", "dafeiyu_bili", "cache.json"

        )



    # ---------- 小工具 ----------

    async def _grab_mp4(self, ident: str, cid: int, work: str) -> str:

        """免登录时走 html5 接口下一条 720P 的 mp4：比 480P 的 DASH 清楚，还自带声音。"""

        try:

            info = await bili.fetch_durl(ident, cid)

        except Exception as exc:  # noqa: BLE001

            logger.warning(f"[bili] 拿 720P 直链没成：{type(exc).__name__}: {exc}")

            return ""

        if not info.get("url") or (info.get("quality") or 0) < 64:

            return ""

        size_mb = (info.get("size") or 0) / 1048576

        cap_mb = max(int(self._opt("video_size_limit_mb", 2500)), int(self._opt("audio_size_limit_mb", 400)))

        if size_mb and size_mb > cap_mb:

            logger.info(f"[bili] 720P 单文件 {size_mb:.0f}MB 超过 {cap_mb}MB，退回 DASH")

            return ""

        path = os.path.join(work, "media.mp4")

        try:

            await bili.download(info["url"], path, limit_bytes=cap_mb * 1048576)

        except Exception as exc:  # noqa: BLE001

            logger.warning(f"[bili] 下 720P 没成：{type(exc).__name__}: {exc}")

            return ""

        if os.path.getsize(path) < 1024 * 64:

            return ""

        logger.info(f"[bili] 走 720P 单文件（{size_mb:.0f}MB，quality={info.get('quality')}）")

        return path



    def _cookie(self) -> str:

        """登录 cookie（SESSDATA 那一串）。没登录时 B 站只给到 480P。"""

        raw = str(getattr(self, "sessdata", "") or self.conf.get("sessdata") or "").strip()

        if not raw:

            return ""

        if "SESSDATA=" in raw:

            return raw

        return "SESSDATA=" + raw



    def _max_height(self) -> int:

        """画面要多清楚：auto=能拿到多高就多高，其余按 1080/720/480 封顶。"""

        val = str(self.conf.get("video_quality") or "auto").strip().lower()

        if val.endswith("p"):

            val = val[:-1]

        return int(val) if val.isdigit() else 0



    def _opt(self, key, default):

        try:

            val = self.conf.get(key, default)

            return type(default)(val) if val is not None else default

        except Exception:  # noqa: BLE001

            return default



    def _allowed(self, sender: str) -> bool:

        try:

            allow = [str(x).strip() for x in (self.conf.get("allowed_senders") or []) if str(x).strip()]

        except Exception:  # noqa: BLE001

            allow = []

        return (not allow) or sender in allow



    def _vision_provider(self, event: AstrMessageEvent):

        """优先用插件指定或 AstrBot 默认的图片转述 provider。"""

        pid = str(self._opt("vision_provider_id", "") or "").strip()

        if pid:

            try:

                prov = self.context.get_provider_by_id(pid)

                if prov:

                    return prov

            except Exception:  # noqa: BLE001

                pass

        try:

            cfg = self.context.get_config(umo=event.unified_msg_origin)

            pid = (cfg.get("provider_settings") or {}).get(

                "default_image_caption_provider_id"

            ) or ""

            if pid:

                return self.context.get_provider_by_id(str(pid))

        except Exception:  # noqa: BLE001

            pass

        return None



    async def _describe_frames(

        self,

        event: AstrMessageEvent,

        title: str,

        total: int,

        frames: list[str],

    ) -> str:

        """像看屏幕那样直接让视觉 provider 看图，返回供主模型接话的实际观察。"""

        if not frames or not self._opt("direct_frames", True):

            return ""

        prov = self._vision_provider(event)

        if not prov:

            logger.warning("[bili] 没有可用的图片转述 provider，回退为直接附帧")

            return ""

        batch_size = max(1, min(8, int(self._opt("vision_batch", 4))))

        chunks: list[str] = []

        for start in range(0, len(frames), batch_size):

            batch = frames[start : start + batch_size]

            where = f"这是第 {start + 1}–{start + len(batch)} 张，共 {total} 张"

            prompt = FRAME_VISION_PROMPT.format(where=where)

            if title:

                prompt += f"\n视频标题只作背景，不要拿来编画面：{title[:120]}"

            try:

                resp = await asyncio.wait_for(

                    prov.text_chat(

                        prompt=prompt,

                        session_id=uuid.uuid4().hex,

                        image_urls=batch,

                        persist=False,

                    ),

                    timeout=90,

                )

                text = " ".join(str(resp.completion_text or "").split())

                if text:

                    chunks.append(text[:1600])

            except Exception as exc:  # noqa: BLE001

                logger.warning(

                    "[bili] 画面直连识别失败 batch=%s-%s：%s",

                    start + 1,

                    start + len(batch),

                    repr(exc)[:180],

                )

        return "\n".join(chunks)[:6000]



    def _load_cache(self) -> dict:

        try:

            with open(self._cache_path, encoding="utf-8") as fp:

                return json.load(fp)

        except Exception:  # noqa: BLE001

            return {}



    def _video_plugin_config(self) -> dict:

        """读取看视频插件的配置，复用它的 ffmpeg / ASR 安装路径。"""

        filename = "astrbot_plugin_dafeiyu_video_config.json"

        local_data = os.path.dirname(

            os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

        )

        candidates = [

            os.path.join(local_data, "config", filename),

            os.path.join(get_astrbot_data_path(), "config", filename),

        ]

        for path in candidates:

            try:

                with open(path, encoding="utf-8-sig") as fp:

                    data = json.load(fp)

                if isinstance(data, dict):

                    return data

            except Exception:  # noqa: BLE001

                continue

        return {}



    def _ffmpeg_path(self) -> str:

        configured = str(self.conf.get("ffmpeg_path") or "").strip()

        if configured and os.path.isfile(configured):

            return configured

        shared = str(self._video_plugin_config().get("ffmpeg_path") or "").strip()

        return self.vt.find_ffmpeg(shared) if self.vt else ""



    def _asr_path(self, ffmpeg: str) -> str:

        configured = str(self.conf.get("asr_dir") or "").strip()

        shared = str(self._video_plugin_config().get("asr_dir") or "").strip()

        return self.vt.find_asr(configured or shared, ffmpeg) if self.vt else ""



    def _save_cache(self, data: dict) -> None:

        try:

            os.makedirs(os.path.dirname(self._cache_path), exist_ok=True)

            with open(self._cache_path, "w", encoding="utf-8") as fp:

                json.dump(data, fp, ensure_ascii=False)

        except Exception:  # noqa: BLE001

            pass



    def _purge_old(self, hours: int = 12) -> None:

        now = time.time()

        try:

            for name in os.listdir(self.root):

                p = os.path.join(self.root, name)

                if now - os.path.getmtime(p) > hours * 3600:

                    shutil.rmtree(p, ignore_errors=True)

        except FileNotFoundError:

            pass

        except Exception:  # noqa: BLE001

            pass



    # ---------- 分享卡片：先记下来 ----------

    @filter.event_message_type(filter.EventMessageType.ALL, priority=45)

    async def remember_share(self, event: AstrMessageEvent):

        """每条消息路过时看看有没有 B 站链接。卡片消息没文字、在群里也不会叫醒她，

        所以这里只在内存里记一笔，等她被叫到时再拿出来看。"""

        if not self._opt("enable", True):

            return

        text = (event.message_str or "").strip()

        blob = _blob_of(event)

        links = bili.links_in(blob)

        if not links:

            if any(k in blob for k in ("哔哩", "bilibili", "b23.tv", "bili2233")):

                logger.info(f"[bili] 识别到 B 站卡片但没抽到链接：{blob[:600]}")

            return

        link = next((u for u in links if bili.is_video(u)), links[0])

        sender = str(event.get_sender_id() or "")

        forced = bool(event.get_extra("bili_force"))

        if not forced and not self._allowed(sender):

            return

        try:

            self._recent[event.unified_msg_origin] = (link, time.time())

        except Exception:  # noqa: BLE001

            return

        if len(self._recent) > 200:

            for key in list(self._recent)[:100]:

                self._recent.pop(key, None)

        if not text and bili.is_video(link):

            logger.info(f"[bili] 收到一条没有文字的分享卡片：{link}")

            # 卡片本身没有文字，给她补一句话，免得模型看到一条空消息不知所措

            event.message_str = "[分享了一个 B 站视频]"



    def _take_recent(self, event: AstrMessageEvent) -> str:

        try:

            key = event.unified_msg_origin

        except Exception:  # noqa: BLE001

            return ""

        item = self._recent.pop(key, None)

        if not item:

            return ""

        link, ts = item

        if time.time() - ts > self._opt("share_ttl", 180):

            return ""

        return link



    def _pick_link(self, event: AstrMessageEvent) -> tuple[str, str]:

        """返回 (链接, 来源)。来源：text / card / recent。"""

        text = event.message_str or ""

        if text.startswith("[分享了一个 B 站视频]"):

            text = ""

        link = bili.find_link(text)

        if link:

            self._recent.pop(getattr(event, "unified_msg_origin", ""), None)

            return link, "text"

        links = bili.links_in(_blob_of(event))

        for url in links:

            if bili.is_video(url):

                self._recent.pop(getattr(event, "unified_msg_origin", ""), None)

                return url, "card"

        if links:

            return links[0], "card"

        link = self._take_recent(event)

        if link:

            logger.info(f"[bili] 用上刚才分享的那个视频：{link}")

            return link, "recent"

        return "", ""



    # ---------- 主流程 ----------

    @filter.command("看")

    async def cmd_watch(self, event: AstrMessageEvent):

        """直接点名让她看这条视频：/看 <链接 或 BV号>"""

        if not self._allowed(str(event.get_sender_id() or "")):

            return

        text = str(event.message_str or "")

        link = bili.find_link(text) if bili else None

        if not link:

            m = re.search(r"(BV[0-9A-Za-z]{10})", text)

            if m:

                link = f"https://www.bilibili.com/video/{m.group(1)}"

        if not link:

            yield event.plain_result("给我一条 B 站链接或者 BV 号，我去看。")

            return

        event.set_extra("bili_force", True)

        logger.info(f"[bili] 他点名让我看：{link}")

        yield event.request_llm(

            prompt=link + "\n（这条是我让你看的，你去看完，然后跟我说说你看到什么、觉得怎么样。）"

        )



    @filter.on_llm_request(priority=60)

    async def see_bili(self, event: AstrMessageEvent, req):

        if not self._opt("enable", True):

            return

        link, source = self._pick_link(event)

        if not link:

            return

        if event.get_extra("bili_force"):

            source = "asked"

        sender = str(event.get_sender_id() or "")

        if not self._allowed(sender):

            logger.info(f"[bili] {sender} 发的链接，不在名单里，不处理")

            return

        if not event.is_private_chat() and not self._opt("group_enable", True):

            return



        key = f"{event.unified_msg_origin}|{getattr(event.message_obj, 'message_id', '')}|{link}"

        if key in self._seen:

            return

        self._seen.add(key)

        if len(self._seen) > 500:

            self._seen.clear()



        try:

            annotation, frames = await self._analyze(event, link, source)

        except Exception as exc:  # noqa: BLE001

            logger.warning(f"[bili] 这个链接没看成：{type(exc).__name__}: {exc}")

            annotation = f"[{_lead_of(source)}，但你这边没打得开，别编内容，就说没打开。]"

            frames = []



        annotation = (
            annotation.rstrip()
            + "\n（注意：这是他随手分享的视频，不保证和你们正在聊的事有关；"
            "除非他明说这跟刚才有关，否则不要用视频内容去印证或延伸当前话题。）"
        )
        req.extra_user_content_parts.append(TextPart(text=annotation))

        # 画面已经被视觉 provider 直连看过并写成文字时，不再把原始帧塞给

        # 不支持多模态的主模型；只有直连失败才保留旧的直接附帧兜底。

        if not event.get_extra("bili_frames_captioned"):

            main_supports_image = True

            try:

                main_prov = await self.context.get_using_provider_async(

                    getattr(event, "unified_msg_origin", "") or ""

                )

                mods = (getattr(main_prov, "provider_config", {}) or {}).get("modalities")

                if isinstance(mods, list) and "image" not in [str(m).lower() for m in mods]:

                    main_supports_image = False

            except Exception:

                pass

            if main_supports_image:

                for f in frames:

                    part = ImageURLPart(image_url=ImageURLPart.ImageURL(url=f))

                    if not self._opt("keep_frames", False):

                        part = part.mark_as_temp()

                    req.extra_user_content_parts.append(part)



    async def _analyze(

        self, event: AstrMessageEvent, link: str, source: str = "text", quiet: bool = False

    ) -> tuple[str, list[str]]:

        t0 = time.time()

        lead = _lead_of(source)

        ident, p = await bili.resolve(link)

        if not ident:

            return f"[{lead}，但认不出是哪个视频（可能是直播、动态或者专栏），别编内容。]", []



        # 用户每次发同一视频都重新看；缓存只作为本次解析结果的落盘副本，

        # 不再短路读取旧解析。

        ckey = f"{ident}|q{self._max_height()}|{'in' if self._cookie() else 'out'}"

        cache = self._load_cache()



        info = await bili.fetch_view(ident)

        title = info.get("title") or "（没标题）"

        owner = (info.get("owner") or {}).get("name") or "未知 UP 主"

        duration = float(info.get("duration") or 0)

        stat = info.get("stat") or {}

        desc = (info.get("desc") or "").strip().replace("\n", " ")[:200]

        pages = info.get("pages") or []

        cid = None

        part_name = ""

        if pages:

            idx = min(max(p, 1), len(pages)) - 1

            cid = pages[idx].get("cid")

            if len(pages) > 1:

                part_name = f"，第 {idx + 1} P：{pages[idx].get('part', '')}"

        cid = cid or info.get("cid")



        head = (

            f"《{title}》{part_name}，UP 主：{owner}，时长 {bili.mmss(duration)}，"

            f"播放 {bili.views(stat.get('view'))}，点赞 {bili.views(stat.get('like'))}"

        )

        if desc:

            head += f"，简介：{desc}"



        max_seconds = int(self._opt("max_seconds", 7200))

        max_chars = int(self._opt("max_chars", 35000))



        heard, how = "", ""

        try:

            heard = await bili.fetch_subtitle(ident, cid) if cid else ""

            if heard:

                how = "官方字幕"

        except Exception:  # noqa: BLE001

            heard = ""



        if not quiet:

            if duration >= 600 and not heard:  # 十分钟以上的，先说一声，免得她看着像死机

                await self._say_quietly(event, f"这个有 {bili.mmss(duration)}，我得从头听到尾，等我一会儿…")

            else:

                await self._say_quietly(event, "稍等，我看一下这个视频…")



        work = os.path.join(self.root, uuid.uuid4().hex[:12])

        os.makedirs(work, exist_ok=True)

        frames: list[str] = []

        ffmpeg = self._ffmpeg_path()

        asr = self._asr_path(ffmpeg) if ffmpeg else ""

        if self.vt and not ffmpeg:

            logger.warning("[bili] 没找到 ffmpeg，听不了声音")



        dash_data: dict = {}

        try:

            dash_data = (await bili.fetch_dash(ident, cid, self._cookie())).get("dash") or {}

        except Exception as exc:  # noqa: BLE001

            logger.warning(f"[bili] 拿播放地址没成：{type(exc).__name__}: {exc}")



        mp4 = ""

        if ffmpeg and not self._cookie():

            mp4 = await self._grab_mp4(ident, cid, work)



        async def listen() -> tuple[str, str]:

            logger.info(

                "[bili] ASR 准备：ffmpeg=%s asr=%s vt=%s heard_len=%d audio_streams=%d",

                bool(ffmpeg),

                bool(asr),

                bool(self.vt),

                len(heard or ""),

                len(dash_data.get("audio") or []),

            )

            if heard or not (ffmpeg and asr):

                logger.info(

                    "[bili] ASR 跳过：heard=%s ffmpeg=%s asr=%s",

                    bool(heard),

                    bool(ffmpeg),

                    bool(asr),

                )

                return "", ""

            path = ""

            audio = bili._pick_smallest(dash_data.get("audio"))

            if audio:

                audio_path = os.path.join(work, "audio.m4s")

                try:

                    await bili.download(

                        audio["baseUrl"],

                        audio_path,

                        limit_bytes=int(self._opt("audio_size_limit_mb", 400)) * 1024 * 1024,

                    )

                    if os.path.getsize(audio_path):

                        path = audio_path

                        logger.info("[bili] 用 DASH 音轨做 ASR")

                except Exception as exc:  # noqa: BLE001

                    logger.warning(f"[bili] DASH 音轨下载失败，回退 mp4：{type(exc).__name__}: {exc}")

            if not path:

                path = mp4

                if path:

                    logger.info("[bili] 用 mp4 做 ASR")

            if not path or not os.path.getsize(path):

                return "", ""

            chunks = await self.vt.grab_chunks(ffmpeg, path, max_seconds, work)

            if not chunks:

                logger.warning("[bili] 没抽到 ASR 音频块")

                return "", ""

            text, which = await self.vt.transcribe_local(asr, chunks)

            if not text:

                logger.warning("[bili] ASR 返回空文本")

            return text, f"本机识别（{which}）"



        holder = {"media": ""}



        async def watch() -> list[str]:

            """抽画面。太长的视频不抽：得把整段下下来，几分钟就过去了，不值。"""

            if not (self._opt("enable_frames", True) and ffmpeg):

                return []

            if duration > self._opt("frame_max_duration", 7200):

                return []

            try:

                cap = int(self._opt("video_size_limit_mb", 2500)) * 1024 * 1024

                vpath = mp4

                if not vpath:

                    video = bili.pick_stream(dash_data.get("video"), duration, cap, self._max_height())

                    if not video:

                        return []

                    vpath = os.path.join(work, "video.m4s")

                    await bili.download(video["baseUrl"], vpath, limit_bytes=cap)

                if os.path.getsize(vpath) < 1024:

                    return []

                holder["media"] = vpath

                if self._opt("grid_frames", 0) or self._opt("grid_auto", True):

                    shots = await gridlib.make_grid(

                        vpath,

                        work,

                        frames=int(self._opt("grid_frames", 0)),

                        cell_edge=int(self._opt("grid_cell_edge", 640)),

                        vision_config=str(self._opt("vision_config", "")),

                        sampling=str(self._opt("grid_sampling", "midpoint")),

                        per_minute=int(self._opt("grid_per_minute", 9)),

                        max_sheets=int(self._opt("grid_max_sheets", 40)),

                        duration=float(duration or 0),

                        layout=str(self._opt("grid_layout", "")),

                        tiers=bool(self._opt("grid_tier_auto", True)),

                        target_area=float(self._opt("grid_target_area", 3200000)),

                    )

                    if shots:

                        return shots

                    logger.info("[bili] 网格图没成，退回逐帧截图")

                times = self.vt.pick_times(duration, min(duration, max_seconds), self._opt("max_frames", 6))

                got = await self.vt.grab_frames(

                    ffmpeg, vpath, times, os.path.join(work, "frames"),

                    int(self._opt("frame_long_edge", 1280)),

                )

                return [f for _, f in got]

            except Exception as exc:  # noqa: BLE001

                logger.warning(f"[bili] 抽画面没成：{type(exc).__name__}: {exc}")

                return []



        try:  # 听声音和抽画面一起跑，长视频能省一半等待

            (heard_ok, how_ok), frames = await asyncio.gather(listen(), watch())

            if how_ok:

                heard, how = heard_ok, how_ok

        except Exception as exc:  # noqa: BLE001

            logger.warning(f"[bili] 听声音这一步没成：{type(exc).__name__}: {exc}")



        vision_text = ""

        if frames:

            try:

                vision_text = await self._describe_frames(

                    event, title, len(frames), frames

                )

            except Exception as exc:  # noqa: BLE001

                logger.warning(f"[bili] 画面直连处理失败：{type(exc).__name__}: {exc}")

        vision_direct = bool(vision_text)

        event.set_extra("bili_frames_captioned", vision_direct)



        if bool(self._opt("library_enable", True)):

            try:

                lib = self._library()

                keep = await asyncio.to_thread(

                    lib.save,

                    str(self._opt("library_dir", "")),

                    ident,

                    {

                        "title": title, "owner": owner, "duration": duration,

                        "view": int(stat.get("view") or 0), "desc": desc,

                        "text": heard, "how": how,

                        "shared": False,

                        "where": "dm" if event.is_private_chat() else "group",

                        "sender_id": str(event.get_sender_id() or ""),

                        "sender_name": str(

                            event.get_sender_name()

                            if callable(getattr(event, "get_sender_name", None))

                            else ""

                        ),

                        "is_owner_sent": str(event.get_sender_id() or "") in {

                            str(x) for x in (self._opt("allowed_senders", []) or [])

                        },

                        "source_url": link,

                    },

                    frames,

                    media=holder["media"],

                    ffmpeg=ffmpeg or "",

                    source=str(source or "link"),

                )

                logger.info(f"[bili] 存进视频库：{keep}")

            except Exception as exc:  # noqa: BLE001

                logger.warning(f"[bili] 存库没成：{type(exc).__name__}: {exc!r}")



        for name in ("audio.m4s", "video.m4s", "media.mp4"):  # 中间文件不留，只留截好的图

            try:

                os.remove(os.path.join(work, name))

            except OSError:

                pass

        try:

            for name in os.listdir(work):

                if name.startswith("asr_") and name.endswith(".wav"):

                    os.remove(os.path.join(work, name))

        except OSError:

            pass



        cut = ""

        if heard and duration > max_seconds + 30:

            cut = f"（视频比 {bili.mmss(max_seconds)} 还长，后面那段没听到）"



        if source == "self_browse":

            ownership_note = (

                "【视频归属】这是你自己刚在 B 站刷到的第三方视频；视频里的人物、UP 主、案例、经历和动作，"

                "都不是你或他的亲身经历；聊视频内容时用“视频里/UP 主/那个人”。"

            )

        else:

            ownership_note = (

                "【视频归属】这条视频是他分享给你的第三方内容；视频里的人物、UP 主、案例、经历和动作，"

                "都不是他本人做的，也不是你做的。除非他明确说“视频里是我”，否则不要用"

                "“你去了/你做了/你吃了/你看了/你在……”把视频里的内容当成他的经历；"

                "指视频内容时用“视频里/UP 主/那个人”。"

            )

        pieces = [

            f"[{lead}：{head}。",

            ownership_note,

        ]

        if heard:

            pieces.append(f"视频里说的话（{how}，可能有错字）：「{heard[:max_chars]}」{cut}。")

        elif how:

            pieces.append("视频有声音，但这次没听清说了什么（可能只有音乐）。")

        else:

            pieces.append("这次没听到声音，只看到了画面。")

        if vision_text:

            pieces.append(

                f"你从画面里实际看到的内容（按时间顺序，可能不完整）：「{vision_text}」。"

                "回的时候就当你刚看完这个视频，别提字幕、转写、截图这些词；"

                "没看到的细节被追问就说当时没看仔细，别编。"

            )

        elif frames:

            pieces.append(

                f"下面 {len(frames)} 张图是从视频里按时间顺序截的画面。"

                "回的时候就当你刚看完这个视频，别提字幕、转写、截图这些词；"

                "这次没说到的细节，被追问就说当时没看仔细，别编。"

            )

        else:

            pieces.append("这次没看到画面，只说内容就行，别提画面细节。")

        if source == "self_browse":

            pieces.append(

                "聊视频真正讲的内容、笑点或看点；"

                "画面只用来补充一个具体细节，不要把画面描述当成全部内容。"

            )

        else:

            pieces.append(

                "先回应视频真正讲的内容、观点，或者他为什么分享给你；"

                "画面只用来补充一个具体细节，不要把画面描述当成全部内容。"

                "视频里的事不是他的亲身经历，别把视频里的人物/案例/经历说成他做的。"

            )

        pieces.append(

            "这条视频已经由 B 站插件直接处理完，不要再调用 video_overview，"

            "也不要再尝试用 yt-dlp 下载或寻找原视频。"

        )

        pieces.append("]")

        annotation = "".join(pieces)



        cache[ckey] = {

            "ts": time.time(),

            "text": annotation,

            "frames": frames,

            "vision_direct": vision_direct,

        }

        self._save_cache(cache)

        self._purge_old()

        logger.info(

            f"[bili] 看完了 {ident}：《{title[:20]}》{bili.mmss(duration)}，"

            f"{how or '没转写'} {len(heard)} 字，{len(frames)} 张画面，用时 {time.time() - t0:.0f} 秒"

        )

        return annotation, frames

    async def watch_self_browse(self, link: str, umo: str = "") -> dict:
        """供鱼心主动逛 B 站复用：走与主人分享完全一致的看视频管线（转写+宫格+Vision），
        并自动写入视频库同步展示在 3091 控制台「给她看过的视频」页。
        """
        class _SelfBrowseEvent:
            def __init__(self, target_umo: str):
                self.unified_msg_origin = target_umo
                self._extras: dict = {}

            def is_private_chat(self) -> bool:
                return True

            def get_sender_id(self) -> str:
                return "self_browse"

            def get_sender_name(self) -> str:
                return "角色自刷"

            def set_extra(self, k: str, v):
                self._extras[k] = v

            def get_extra(self, k: str, default=None):
                return self._extras.get(k, default)

        fake_ev = _SelfBrowseEvent(umo or "")
        ident, _ = await bili.resolve(link)
        annotation, frames = await self._analyze(fake_ev, link, source="self_browse", quiet=True)
        return {
            "bvid": ident,
            "url": f"https://www.bilibili.com/video/{ident}" if ident else link,
            "annotation": annotation,
            "frames": frames,
            "vision_direct": bool(fake_ev.get_extra("bili_frames_captioned")),
        }



    async def _memo_of(self, link: str) -> str:

        """这条视频以前看过（视频库里有记录）就返回一段「我已经记得」的说明，否则空串。"""

        try:

            ident, _page = await bili.resolve(link)

        except Exception:

            return ""

        if not ident:

            return ""

        try:

            lib = self._library()

            rows = lib.read_rows(str(self._opt("library_dir", "") or ""))

            rec = next((r for r in rows if str(r.get("bvid") or "") == ident), None)

            if not rec:

                return ""

            title = str(rec.get("title") or "")

            owner = str(rec.get("owner") or "")

            try:

                dur = int(float(rec.get("duration") or 0))

            except (TypeError, ValueError):

                dur = 0

            text = str(rec.get("text") or "")

            mm, ss = divmod(max(dur, 0), 60)

            head = f"《{title}》" + (f" UP：{owner}" if owner else "") + (f"，{mm}:{ss:02d}" if dur else "")

            body = (

                "【这条视频是他分享给你的第三方内容，你看过；"

                "视频里的人/事不是他的经历，别把视频内容说成他做的。"

                "内容已经记在脑子里，不用再看一遍】\n"

                f"{head}\n"

            )

            if text:

                body += f"你当时记下的内容：\n{text[:1500]}\n"

            body += "（聊的时候就像你本来就知道一样，直接说，别再说要去看了。）"

            return body

        except Exception as exc:  # noqa: BLE001

            logger.warning(f"[bili] 查视频库失败：{type(exc).__name__}: {exc}")

            return ""



    def _library(self):

        """按路径加载同目录的 library.py（插件模块没有包上下文，相对导入不可靠）。"""

        cached = getattr(self, "_lib_mod", None)

        if cached is not None:

            return cached

        import importlib.util as _u

        import sys as _s



        target = os.path.join(os.path.dirname(os.path.abspath(__file__)), "library.py")

        spec = _u.spec_from_file_location("dafeiyu_video_library", target)

        module = _u.module_from_spec(spec)

        _s.modules.setdefault("dafeiyu_video_library", module)

        spec.loader.exec_module(module)

        self._lib_mod = module

        return module



    @staticmethod

    async def _say_quietly(event: AstrMessageEvent, text: str) -> None:

        try:

            await event.send(MessageChain(chain=[Plain(text=text)]))

        except Exception:  # noqa: BLE001

            pass

