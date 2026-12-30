"""One-call private-chat desire, voice and tone decision."""

from __future__ import annotations

import json
import re
from typing import Any

try:
    from .voice import VOICE_TAGS
except ImportError:  # standalone test import
    from voice import VOICE_TAGS


_TAG_BY_TONE = {
    "playful": "[笑]",
    "cheerful": "[笑]",
    "happy": "[笑]",
    "amused": "[轻笑]",
    "teasing": "[轻笑]",
    "calm": "[轻笑]",
    "gentle": "[耳语]",
    "warm": "[耳语]",
    "tender": "[耳语]",
    "soft": "[耳语]",
    "intimate": "[耳语]",
    "concerned": "[耳语]",
    "comfort": "[耳语]",
    "caring": "[耳语]",
    "tired": "[哈欠]",
    "sleepy": "[哈欠]",
    "drowsy": "[哈欠]",
    "reluctant": "[叹气]",
    "annoyed": "[叹气]",
    "helpless": "[叹气]",
    "sad": "[叹气]",
    "serious": "[清嗓子]",
    "reminder": "[清嗓子]",
    "sick": "[咳嗽]",
    "cough": "[咳嗽]",
}


def _json_object(text: str) -> dict[str, Any]:
    raw = (text or "").strip()
    fenced = re.fullmatch(
        r"\s*```(?:json)?\s*(.*?)\s*```\s*", raw, re.DOTALL | re.IGNORECASE
    )
    if fenced:
        raw = fenced.group(1).strip()
    start = raw.find("{")
    end = raw.rfind("}")
    if start >= 0 and end > start:
        raw = raw[start : end + 1]
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError("decision must be a JSON object")
    return value


def build_prompt(
    *,
    message: str,
    recent_lines: list[str],
    affect: dict[str, Any],
    unseen_lines: list[str],
    now_text: str = "",
    recent_modalities: str = "",
) -> tuple[str, str]:
    system = (
        "我是角色自己的接话直觉：判断这轮回不回、发不发语音、选什么语气和标签，只输出一个 JSON 对象。\n"
        "1. reply：明确不想接、回避或话题自然结束时才 false；没有这些理由时倾向 true；他直接问、求助、叫我或情绪需要回应时为 true。不要为了体现独立性故意不接。reply=false 时必须 voice=false、voice_tag=null。\n"
        "2. voice：按表达是否适合声音与节奏决定（发语音时括号动作会自动走文字、台词念成语音，不耽误写动作神态）。"
        "亲密耳语、轻声哄睡、晚安、想念、撒娇（如他连喊宝宝/喵喵）、安慰、认真表达或明显情绪波动适合用语音；"
        "办事、代码、事实说明、普通闲聊、短确认，以及几乎没有台词、纯靠密集动作推进的互动用文字。"
        "结合下方“最近我的回复方式”保持文字与语音自然交替："
        "如果最近连续 2 轮已经发过语音，除非他明确说想听声音，本轮选 false 回到文字；"
        "如果最近连续 3 轮以上都是文字，只要这轮适合开口（尤其他向我撒娇、软声顺毛或聊亲近话题时）就优先选 true 切回语音。\n"
        "3. tone 与 voice_tag：tone 从 calm / playful / amused / gentle / intimate / sleepy / reluctant / serious 里选最贴合此刻情绪的一个："
        "他连喊宝宝/喵喵撒娇或忙里偷闲找我时，优先 gentle / intimate / amused，不要一味填 playful；"
        "voice=true 时必须从以下 7 个固定标签里选最贴合此刻情绪的一个（严禁只用 [耳语]）："
        "[笑]明显开心/哄笑；[轻笑]温和打趣/受用轻笑；[叹气]无奈/心疼/有点累；[哈欠]凌晨/困/睡前迷糊；[耳语]亲密/轻声安慰/说喜欢；[清嗓子]认真提醒/正经嘱咐；[咳嗽]真咳少用。tag_reason 不超过 6 字。\n"
        "4. reply_hint：可选，留空即可；仅当对方明显在问新模型/近期事实或反驳我时填“先查清再聊”，不要编造戏精剧本或替主回复规定具体肢体动作。\n"
        "5. 人称主宾方向：新消息是他发给我的，里面的「我」=他、「你」=我；省略主语的动作（如「舔你手指」「抱抱你」「摸摸头」）发出者永远是他、承受者是我，understanding 和 reply_hint 绝不要把动作方向读反；understanding 和 reply_hint 一律用第一人称「我」与「他」，严禁出现「角色」「她」「用户」等第三人称。"
    )
    drives = affect.get("drives") or {}
    state = {
        "mode": affect.get("mode", ""),
        "joy": drives.get("joy"),
        "stress": drives.get("stress"),
        "fatigue": drives.get("fatigue"),
        "intimacy": drives.get("intimacy"),
        "attachment": drives.get("attachment"),
        "social": drives.get("social"),
        "desire": affect.get("desire"),
        "blame": affect.get("blame"),
        "drowsy": affect.get("drowsy", False),
    }
    prompt = (
        (f"现在时间：{now_text}\n" if now_text else "")
        + (f"最近我的回复方式：{recent_modalities}\n" if recent_modalities else "")
        + "最近3轮：\n"
        + ("\n".join(recent_lines[-6:]) if recent_lines else "（没有）")
        + "\n此刻状态："
        + json.dumps(state, ensure_ascii=False)
        + "\n最近没接："
        + ("\n".join(unseen_lines[-1:]) if unseen_lines else "（没有）")
        + "\n新消息："
        + message
        + "\n输出JSON："
        '{"understanding":"一句话理解",'
        '"reply":true,'
        '"desire":0.0,'
        '"confidence":0.0,'
        '"voice":false,'
        '"voice_tag":null,'
        '"tag_reason":"",'
        '"tone":"gentle",'
        '"reply_hint":"12字内单点直觉"}'
    )
    return system, prompt


def normalize_decision(
    value: dict[str, Any], *, voice_available: bool
) -> dict[str, Any]:
    understanding = " ".join(str(value.get("understanding") or "").split()).replace("角色", "我")[:180]
    raw_reply = value.get("reply")
    if isinstance(raw_reply, bool):
        reply = raw_reply
    elif isinstance(raw_reply, str) and raw_reply.strip().lower() in {
        "true", "1", "yes", "是",
    }:
        reply = True
    elif isinstance(raw_reply, str) and raw_reply.strip().lower() in {
        "false", "0", "no", "否",
    }:
        reply = False
    else:
        reply = float(value.get("desire") or 0.5) >= 0.5

    def number(name: str) -> float:
        try:
            return max(0.0, min(1.0, float(value.get(name, 0.5))))
        except (TypeError, ValueError):
            return 0.5

    tone = re.sub(r"[^a-zA-Z_-]", "", str(value.get("tone") or "calm"))[:32]
    raw_voice = value.get("voice")
    if isinstance(raw_voice, bool):
        wants_voice = raw_voice
    elif isinstance(raw_voice, str):
        wants_voice = raw_voice.strip().lower() in {
            "true", "1", "yes", "是", "语音",
        }
    else:
        wants_voice = bool(raw_voice)
    voice = wants_voice and voice_available and reply
    tag_reason = " ".join(str(value.get("tag_reason") or "").split())[:20]
    tag = str(value.get("voice_tag") or "").strip()
    if tag not in VOICE_TAGS:
        tag = _TAG_BY_TONE.get(tone, "")
    if not voice:
        tag = ""
        tag_reason = ""
    return {
        "understanding": understanding,
        "reply": reply,
        "desire": number("desire"),
        "confidence": number("confidence"),
        "voice": voice,
        "voice_tag": tag,
        "tag_reason": tag_reason,
        "tone": tone,
        "reply_hint": " ".join(
            str(value.get("reply_hint") or "").split()
        ).replace("角色", "我")[:36],
    }


def parse_decision(
    text: str, *, voice_available: bool
) -> dict[str, Any]:
    return normalize_decision(
        _json_object(text),
        voice_available=voice_available,
    )


def fallback_decision(message: str) -> dict[str, Any]:
    return {
        "understanding": str(message or "")[:120],
        "reply": True,
        "desire": 0.5,
        "confidence": 0.0,
        "voice": False,
        "voice_tag": "",
        "tone": "calm",
        "reply_hint": "",
    }


def decision_context(decision: dict[str, Any]) -> str:
    hint = str(decision.get("reply_hint") or "").strip()
    tone = str(decision.get("tone") or "calm").strip()
    return (
        "（这是你此刻自己的选择：你确实想接这句话。"
        f"自然语气偏 {tone}。"
        + (f"当下直觉：{hint}（只作轻参考，不必全演完）。" if hint else "")
        + "不要解释这个判断。）"
    )


def voice_decision_prompt(
    decision: dict[str, Any], *, voice_available: bool
) -> str:
    if not decision.get("reply"):
        return "\n\n【本轮不回复】"
    tone = str(decision.get("tone") or "calm").strip()
    if decision.get("voice") and voice_available:
        tag = str(decision.get("voice_tag") or "[轻笑]")
        return "\n\n" + "【本轮表达】你已经决定开口，而且这一轮会念成语音给他听。语气偏 {tone}。正文第一个字符必须是 {tag}，整轮只用一个标签。写成口语：自然停顿，少用书面词；长度按内容需要，不刻意压短；不要列表、分点、Markdown、代码块或表情符号；不要解释标签，也不要说“我在发语音”。像面对面开口那样说。".replace("{tone}", tone).replace("{tag}", tag)
    return "\n\n" + "【本轮表达】你已经决定开口，但这一轮只发文字。语气偏 {tone}。正文任何位置都不要写 Breeze 语音标签。".replace("{tone}", tone)