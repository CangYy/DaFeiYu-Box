"""Breeze 标签驱动的语音规则；只依赖标准库，方便单独测试。"""

from __future__ import annotations

import re

VOICE_TAGS = ("[笑]", "[轻笑]", "[叹气]", "[哈欠]", "[耳语]", "[清嗓子]", "[咳嗽]")
TEXT_TAG = "[TEXT]"
_TEXT_TAG_RE = re.compile(r"^\[(?:text|文字|无)\]$", re.I)
_LINE_TEXT_TAG_RE = re.compile(r"(?m)^\s*\[(?:text|文字|无)\]\s*", re.I)
_TAG_AT_HEAD = re.compile(r"^\s*(\[[^\]\r\n]{1,12}\])\s*")
_TAG_AFTER_PAREN = re.compile(r"^(\s*[（(][^）)\r\n]{1,120}[）)]\s*)(\[[^\]\r\n]{1,12}\])\s*")
# 防御极少数工具回调后的思考残片泄漏到模态标签前（如「开头，然后加 [TEXT] 标签。\n[TEXT] 真正回复」）
_STRAY_PREFIX_BEFORE_TAG_RE = re.compile(
    r"^\s*(?P<prefix>[^\r\n]{1,48})\r?\n\s*(?P<tag>\[(?:TEXT|文字|无|笑|轻笑|叹气|哈欠|耳语|清嗓子|咳嗽)\])\s*",
    re.I,
)
_STRAY_META_CUE_RE = re.compile(r"开头|标签|格式|输出|回复|TEXT|语音|思考", re.I)


def split_voice_tag(text: str, *, drowsy: bool = False) -> tuple[str, str | None]:
    """取出正文最前面（或开场动作括号紧跟其后）的模态标签。

    - 命中 7 个官方 Breeze 语音标签 -> 返回 (干净正文, 语音标签)
    - 命中 [TEXT]/[文字]/[无] -> 返回 (干净正文, "[TEXT]")
    - 未命中任何标签 -> 原样返回 (正文, None)
    """
    src = text or ""
    match = _TAG_AT_HEAD.match(src)
    if match:
        raw_tag = match.group(1)
        if raw_tag in VOICE_TAGS:
            body = _LINE_TEXT_TAG_RE.sub("", src[match.end():]).strip()
            return body, raw_tag
        if _TEXT_TAG_RE.match(raw_tag):
            body = _LINE_TEXT_TAG_RE.sub("", src[match.end():]).strip()
            return body, TEXT_TAG
    m2 = _TAG_AFTER_PAREN.match(src)
    if m2:
        raw_tag = m2.group(2)
        if raw_tag in VOICE_TAGS:
            rest = _LINE_TEXT_TAG_RE.sub("", src[m2.end():]).strip()
            body = (m2.group(1).strip() + (" " + rest if rest else "")).strip()
            return body, raw_tag
        if _TEXT_TAG_RE.match(raw_tag):
            rest = _LINE_TEXT_TAG_RE.sub("", src[m2.end():]).strip()
            body = (m2.group(1).strip() + (" " + rest if rest else "")).strip()
            return body, TEXT_TAG
    m3 = _STRAY_PREFIX_BEFORE_TAG_RE.match(src)
    if m3 and _STRAY_META_CUE_RE.search(m3.group("prefix") or ""):
        raw_tag = m3.group("tag")
        rest = _LINE_TEXT_TAG_RE.sub("", src[m3.end():]).strip()
        if rest:
            if raw_tag in VOICE_TAGS:
                return rest, raw_tag
            if _TEXT_TAG_RE.match(raw_tag):
                return rest, TEXT_TAG
    cleaned = _LINE_TEXT_TAG_RE.sub("", src)
    if cleaned != src:
        return cleaned.strip(), TEXT_TAG
    return src, None


def strip_voice_tag(text: str) -> str:
    """历史与展示正文不保留任何语音或 [TEXT] 模态标签。"""
    return split_voice_tag(text)[0]


def voice_prompt(available: bool, drowsy: bool = False) -> str:
    """告诉她当前能否发语音及前置 Breeze 标签约定（独立于动作规范，保留全部 7 个固定开关契约）。"""
    if not available:
        return (
            "\n\n### 【语音通道协议】\n"
            "当前语音通道未开启，只能打字回复：严禁输出任何方括号标签（包括 `[笑]`、`[叹气]` 等），直接说正文；如对方问起照实说明现在没开语音即可。"
        )
    return (
        "\n\n### 【语音通道协议（独立于文字与动作）】\n"
        "方括号`[...]`**仅作为底层音频合成触发开关**，绝不是动作或神态描写：\n"
        "- **默认打字**：不写任何方括号，直接输出口语正文。\n"
        "- **需要开口发语音时**（亲密贴近、轻声安慰、想念撒娇、明显情绪起伏时可用；日常闲聊、短确认、办事步骤优先打字）：只在整条回复**最开头**放置且仅放以下 7 个官方语音开关之一，后面直接接正文：\n"
        "  `[笑]` `[轻笑]` `[叹气]` `[哈欠]` `[耳语]` `[清嗓子]` `[咳嗽]`\n"
        "- **硬限制**：严禁自创、改写或拼接其他任何方括号（如`[哼了一声]`、`[抱怀里]`、`[微笑]`、`[委屈]`均属违规）；严禁复读历史时间方括号，严禁在正文中间插入方括号，也不要在话里解释标签。"
    )

def voice_note(said: list[str], limit: int = 120) -> str:
    """上一条回复念成了语音：以第一人称提醒她上一句是开口说的。"""
    text = " ".join(s.strip() for s in said if s and s.strip())
    if len(text) > limit:
        text = text[:limit] + "…"
    return f"[我上一句是开口发成语音给你的，你听到我说：「{text}」]"
