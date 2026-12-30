"""大肥鱼自己改 QQ 个性签名。

给模型加一个工具 set_signature：主人用大白话叫她改（「把签名改成……」「换个签名」），
或者她自己心情变了（被夸了、委屈了、主人生日），她就调用它，走 NapCat 的 OneBot 接口
set_self_longnick（参数 longNick）改签名。

只认主人：主人私聊会话里、或者发消息的人是 AstrBot 管理员，才会改；别人叫她改，工具会让她拒绝。
她自己改的一天最多 daily_self_limit 次（默认 2），主人叫她改的另算。每次改都记在插件数据目录的 history.json。

「她自己改」光靠人设，模型很少主动调用（10-25 测试实例实测：夸她、骂她笨、说生日，三次都没改）。
所以主人的话里有夸奖、骂她、生日这类词时（MOODS），本插件在这一轮的系统提示里补一句，
提醒她这次顺手改签名；当天自己改的次数用完就不再提醒。关掉：插件设置 self_change_hint。
"""

import json
import os
import time

from astrbot import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, StarTools
from astrbot.core.config.astrbot_config import AstrBotConfig

try:
    from astrbot.core.agent.message import TextPart
except Exception:
    TextPart = None

NAME = "astrbot_plugin_dafeiyu_signature"
# 亲昵爱称豁免：与鱼心一致，喊「小笨蛋 / 傻瓜 / 小傻鱼」绝不当成骂她委屈
PET_NAME_EXEMPT = (
    "小笨蛋", "笨蛋鱼", "笨蛋", "小傻瓜", "傻瓜",
    "小傻鱼", "傻鱼", "小傻子", "笨鱼", "笨笨鱼", "笨笨", "大肥鱼",
)
MOODS = {
    # 旗舰主模型(qwen4-max)已具备语境共情与自主调用 set_signature 能力，不再用夸奖/吐槽关键词强行打断对话；
    # 仅保留高价值的「今天是主人生日」精确提醒。
    "说今天是他的生日": ["今天我生日", "今天是我生日", "今天是我的生日", "我今天生日", "我今天过生日", "今天我过生日"],
}


class DafeiyuSignature(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.conf = config
        self.history_path = os.path.join(str(StarTools.get_data_dir(NAME)), "history.json")

    def _load(self) -> list:
        try:
            with open(self.history_path, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return []

    def _save(self, history: list) -> None:
        os.makedirs(os.path.dirname(self.history_path), exist_ok=True)
        tmp = f"{self.history_path}.{os.getpid()}.{int(time.time() * 1000)}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(history[-200:], f, ensure_ascii=False, indent=1)
        os.replace(tmp, self.history_path)

    def _is_owner(self, event: AstrMessageEvent) -> bool:
        owner = str(self.conf.get("owner_session") or "").strip()
        if owner and event.unified_msg_origin == owner:
            return True
        try:
            return bool(event.is_admin())
        except Exception:
            return False

    def _client(self, event: AstrMessageEvent):
        bot = getattr(event, "bot", None)
        if bot is not None:
            return bot
        for p in self.context.platform_manager.platform_insts:
            if hasattr(p, "get_client"):
                return p.get_client()
        return None

    def _self_count_today(self) -> int:
        today = time.strftime("%Y-%m-%d")
        return sum(1 for h in self._load() if h.get("date") == today and not h.get("owner_asked"))

    @filter.on_llm_request()
    async def mood_hint(self, event: AstrMessageEvent, req):
        if not self.conf.get("self_change_hint", True) or not self._is_owner(event):
            return
        text = event.message_str or ""
        if "签名" in text:
            return  # 主人直接说了改签名，走 owner_asked 那条路
        probe = text
        for pet in PET_NAME_EXEMPT:
            if pet in probe:
                probe = probe.replace(pet, "")
        mood = next((m for m, words in MOODS.items() if any(w in probe for w in words)), None)
        if not mood or self._self_count_today() >= int(self.conf.get("daily_self_limit") or 2):
            return
        hint_text = (
            f"【签名念头】你这句话{mood}。如果我此刻真想留个小记号，可以顺手调一次 "
            "set_signature（owner_asked 填 false），写半句像真人 QQ 签名那样的随手碎念（简短留白、不加句号、不像写日记汇报），"
            "然后照常回话，改完可提可不提；不要提提示或规则。"
        )
        parts = getattr(req, "extra_user_content_parts", None)
        if TextPart is not None and isinstance(parts, list):
            parts.append(TextPart(text=hint_text).mark_as_temp())
        else:
            req.system_prompt = (req.system_prompt or "") + "\n\n" + hint_text
        logger.info(f"[dafeiyu_signature] 提醒她自己改签名：{mood}")

    @filter.llm_tool(name="set_signature")
    async def set_signature(self, event: AstrMessageEvent, signature: str, owner_asked: bool = False, reason: str = ""):
        '''改我自己的 QQ 个性签名。
        - 他叫我改时（「把签名改成……」「换个签名」「签名写上……」）：照他的意思写，owner_asked 填 true。
        - 不用他开口，我心里有感触时也可以顺手改一次（比如他夸我、我受了委屈或生气、他过生日、碰上值得记一笔的事），owner_asked 填 false；平常闲聊不用改，一天最多自己改两次。
        签名用我自己的口吻，像随手挂在 QQ 上的半句碎念或小情绪（4–18 字最佳，最多 30 字，留白、不写完整汇报句、句尾不加句号、不加引号）。改完可以顺嘴提一句。别人叫我改时不要调用。

        Args:
            signature(string): 新签名，一句话，不超过 30 个字
            owner_asked(boolean): 是不是他让我改的
            reason(string): 为什么想改，几个字即可，比如「他夸我」「他生日」「他让改」
        '''
        signature = (signature or "").strip().strip("「」“”\"'")
        if not signature:
            return "签名是空的，没改。"
        if not self._is_owner(event):
            logger.info(f"[dafeiyu_signature] 不是主人，没改：{event.unified_msg_origin} {event.get_sender_id()}")
            return "只有主人能让你改签名。用你的口吻轻轻拒绝，别提工具和设置。"
        max_len = int(self.conf.get("max_length") or 40)
        if len(signature) > max_len:
            return f"签名太长了（{len(signature)} 个字），缩到 {max_len} 个字以内再调用一次。"

        history = self._load()
        today = time.strftime("%Y-%m-%d")
        done_today = [h for h in history if h.get("date") == today]
        if owner_asked:
            limit, used = int(self.conf.get("daily_owner_limit") or 10), [h for h in done_today if h.get("owner_asked")]
            if len(used) >= limit:
                return f"今天已经按主人的意思改了 {len(used)} 次签名，先不改了。跟主人说明天再换。"
        else:
            limit, used = int(self.conf.get("daily_self_limit") or 2), [h for h in done_today if not h.get("owner_asked")]
            if len(used) >= limit:
                return f"你今天已经自己改过 {len(used)} 次签名了，这次先不改，也不用跟主人提这件事。"
        if history and history[-1].get("signature") == signature:
            return "签名本来就是这句，不用改。"

        client = self._client(event)
        if client is None:
            return "现在连不上 QQ，签名没改成。用你的口吻说一句等会儿再改。"
        try:
            await client.call_action("set_self_longnick", longNick=signature)
        except Exception as e:
            logger.error(f"[dafeiyu_signature] 改签名失败: {e!r}")
            return "签名没改成，QQ 那边报错了。用你的口吻说一句等会儿再试，别提技术细节。"

        history.append({"date": today, "time": time.strftime("%H:%M:%S"), "signature": signature,
                        "owner_asked": bool(owner_asked), "reason": reason, "session": event.unified_msg_origin})
        self._save(history)
        logger.info(f"[dafeiyu_signature] 签名改成「{signature}」 owner_asked={owner_asked} reason={reason}")
        if owner_asked:
            return f"签名已经改成「{signature}」。用一句话跟主人说改好了就行。"
        return f"签名已经改成「{signature}」。可以顺嘴跟主人提一句你改了签名，一句话就够，也可以不提。"
