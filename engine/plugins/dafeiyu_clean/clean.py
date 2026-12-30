"""把回复里漏出来的内部标签删掉。只依赖标准库，方便单独测。

会删的：
- AstrBot 塞进用户消息的 <system_reminder>…</system_reminder>（发消息人的 QQ 号、昵称、时间）；
  没闭合的 <system_reminder> 从它删到这一行末尾。没带标签的「User ID: 数字, Nickname: …」也删。
- DeepSeek 原生工具调用标记 DSML：<｜DSML｜function_calls> 整块、零散的 <｜DSML｜invoke …>、</｜DSML｜parameter> 等。
- 老格式 <｜tool▁calls▁begin｜>…<｜tool▁calls▁end｜>、<tool_call>…</tool_call>。
- 本插件自己补给她的「[你上一条回复是念成语音发出去的……]」，她照抄出来的话也删。

表情包暗号（10-29 群里实测：她写成「& &greeting& &」，meme_manager 只认没空格的「&&greeting&&」，
没认出来就留在字里，赶上这轮发语音，四条语音里两条在念 greeting、sleep）：
- clean() 先把写歪的改回「&&分类&&」，排在 meme_manager 前面，图照样能配上；
- strip_markers() 在发出去前把还剩在字里的暗号删掉（分类不存在之类），不让语音念出来。

单独一段的「……」（10-29 Z1）：分段回复按换行和「。？！~…」切（配置包默认），她单独一行「……」、
或者一开口就是「……」，会切成单独一段，赶上这轮发语音也被念出来。AstrBot 只给多于一个字的段配语音，
fold_lone_punct() 把单独一行的标点接到上一行末尾，开头那串（前面没东西可接）缩成一个字。
"""
import re

_BAR = r"[|｜]"
_PATTERNS = [
    re.compile(r"<\s*system_reminder\s*>.*?<\s*/\s*system_reminder\s*>", re.S | re.I),
    re.compile(r"<\s*system_reminder\s*>[^\n]*", re.I),
    re.compile(r"<\s*/\s*system_reminder\s*>", re.I),
    re.compile(rf"<\s*{_BAR}+\s*DSML\s*{_BAR}+\s*function_calls\s*>.*?(?:<\s*/\s*{_BAR}+\s*DSML\s*{_BAR}+\s*function_calls\s*>|$)", re.S | re.I),
    re.compile(rf"<\s*/?\s*{_BAR}+\s*DSML\s*{_BAR}+[^>]*>", re.I),
    re.compile(r"<｜tool▁calls▁begin｜>.*?(?:<｜tool▁calls▁end｜>|$)", re.S),
    re.compile(r"<｜[^｜>\n]*▁[^｜>\n]*｜>"),
    re.compile(r"<\s*tool_call\s*>.*?(?:<\s*/\s*tool_call\s*>|$)", re.S | re.I),
    re.compile(r"User ID:\s*\d+\s*,\s*Nickname:[^\n<]*"),
    re.compile(r"\[你上一条回复是念成语音[^\]\n]*\]?"),
    re.compile(r"<\s*think\s*>.*?(?:<\s*/\s*think\s*>|$)", re.S | re.I),
    re.compile(r"\[\s*think\s*\].*?\[\s*/\s*think\s*\]\s*", re.S | re.I),
    re.compile(r"\[\s*/?\s*think\s*\]\s*", re.I),
]
_MEME_SPACED = re.compile(r"&[ \t]*&[ \t]*([^&\s]{1,100}?)[ \t]*&[ \t]*&")
# 她写「配表情包」的暗号：&&分类键&&。表情包插件会把认得的当场换成图，
# 认不得的会留在正文里被念成语音。
_MARKER = re.compile(r"&\s*&\s*[a-zA-Z][\w:\- ]{0,40}?\s*&\s*&")
_SPLIT = "。？！~…"
_GAP = re.compile(r"([。？！~…])[ \t\u3000]+(?=[。？！~…])")
_LONE = re.compile(r"[ \t\u3000]*(?:\r?\n[ \t\u3000]*)+([。？！~～…?!.，,、]+)[ \t\u3000]*(?=\r?\n|$)")
_HEAD = re.compile(r"^\s*([。？！~…]{2,})")
_ONLY = re.compile(r"^\s*([。？！~～…?!.，,、])[。？！~～…?!.，,、\s]+$")
# 模型偶尔把 markdown 的斜体/项目符号带进来，留下一个孤零零的 *；颜文字里的 * 不动
_SPACES2 = re.compile(r"[ 	]{2,}")
_STAR = re.compile(r"(^|[\s，。！？、；：…~～(（\[【])\*(?=[\s，。！？、；：…~～)）\]】]|$)")
_HINT = re.compile(r"system_reminder|DSML|tool▁|tool_call|User ID:|你上一条回复是念成语音|\[\s*/?\s*think\s*\]|<\s*/?\s*think\s*>", re.I)


def strip_markers(text: str) -> str:
    """删掉没换成图、剩在正文里的表情包暗号。只该在发出去之前（配图那步之后）调。"""
    if not text or "&" not in text:
        return text
    t = _MARKER.sub("", text)
    t2 = _FACE_MARK.sub("", t)
    if t2 != t:
        t = t2
    if t == text:
        return text
    t = re.sub(r"[ \t]+\n", "\n", t)
    t = re.sub(r"\n{2,}", "\n", t)
    return t.strip()


def fold_lone_punct(text: str) -> str:
    """「好吧\n……\n行」→「好吧……\n行」，「……你又来了」→「…你又来了」，整条只有「……」→「…」。"""
    if not text or not any(c in text for c in _SPLIT + "?!."):
        return text
    t = _GAP.sub(r"\1", text)
    t = _LONE.sub(r"\1", t)
    m = _ONLY.match(t)
    if m:
        return _one(t.strip())
    m = _HEAD.match(t)
    if m:
        t = _one(m.group(1)) + t[m.end():]
    return t


def _one(run: str) -> str:
    return "…" if any(c in run for c in "….") else run[0]


def _fix_meme(text: str) -> str:
    return _MEME_SPACED.sub(lambda m: f"&&{m.group(1)}&&", text)


def dirty(text: str) -> bool:
    return bool(text) and (
        bool(_HINT.search(text)) or bool(_STAR.search(text)) or _fix_meme(text) != text
    )


# ---------------- 戒「喵」（2026-11-10 主人说以后不许带喵）----------------
# 人格里已经改成禁止，这里兜底：就算模型漏出来，发出去的文字和语音里也不留。
_MEOW = re.compile(r"[ 　]*喵+[ 　]*[，、]?")


def strip_meow(text: str) -> str:
    if not text or "喵" not in text:
        return text
    t = _MEOW.sub("", text)
    t = re.sub(r"([，。！？、；：~～])\1+", r"\1", t)  # 去掉后留下的重复标点
    t = re.sub(r"[ 　]+([，。！？、…；：~～])", r"\1", t)
    t = re.sub(r"([，。！？、…；：~～])[ 　]+", r"\1", t)
    t = re.sub(r"([，。！？、；：…])[ 　]*[~～]+", r"\1", t)  # 「喵～」留下的孤零零的波浪号
    t = re.sub(r"[，、；：~～]+(?=[。！？…])", "", t)  # 「，。」这种半截
    t = re.sub(r"^[，、；：~～\s]+", "", t)
    t = re.sub(r"\n{3,}", "\n\n", t)
    return t.strip()


def clean(text: str) -> str:
    if not text:
        return text
    # 2026-11-14 主人要求：不限制她说的话，允许带喵但不要求。
    # 原件保留（strip_meow 仍在下面），要恢复就把下面这行取消注释。
    # text = strip_meow(text)
    if not dirty(text):
        text = merge_tail_particles(text)
        text = _FACE_MARK.sub("", text)
        return text.strip()
    text = _fix_meme(text)
    text = _STAR.sub(lambda m: m.group(1), text)
    text = _SPACES2.sub(" ", text)
    for p in _PATTERNS:
        text = p.sub("", text)
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    text = merge_tail_particles(text)
    text = _FACE_MARK.sub("", text)
    return text.strip()


# ---------------- 语音前：把念不出来的东西摘掉 ----------------
# 实测（11-01）：同一句话末尾加 ╭(╯^╰)╮ 会多念 2.16 秒、加 (´∀`) 多 1.2 秒、加 &#呲牙#& 多 0.48 秒，
# 多出来的都是有能量的声音（被当成拟声词念了），这就是语音结尾怪声的来源。文字消息不受影响，只洗语音。

_FACE_MARK = re.compile(r"&#[^#\s]{1,8}#&")
_EMOJI = re.compile(
    "[\U0001F000-\U0001FAFF\U00002600-\U000027BF\U0001F1E6-\U0001F1FF"
    "\U00002190-\U000021FF\U00002B00-\U00002BFF\U0000FE00-\U0000FE0F\U0000200D\U000020E3]"
)
_KAO_BRACKET = re.compile(r"[（(\[【][^）)\]】\n]{0,14}[）)\]】]")
_KAO_STRONG = set("ω∀￣▽╯╰´`•﹏ﾟ｀′゜ヽﾉノ・≧≦°Ддಠ益ಥつ⊂⊃◕ㅂㅅㅇゞ〃εзσδ∇≖╥╭╮╬｡▽＾＿‿")
_HAS_WORD = re.compile(r"[一-鿿A-Za-z0-9]")
_KAO_WORDS = re.compile(
    r"(?<![A-Za-z])(qwq|qvq|qaq|tat|t_t|t\^t|orz|otz|ovo|owo|uwu|awa|qvq|qwq)(?![A-Za-z])",
    re.IGNORECASE,
)
_SPACES = re.compile(r"[ \t]{2,}")

# ---------------- 句尾的「喵」并回上一句（大肥鱼 2026-11-08）----------------
# 她会写成「好好吃饭哦。喵。」——语音里「喵」单独成句，听起来像另一个人接话。
_TAIL_PARTICLE_NL = re.compile(
    r"[ \t]*\n[ \t]*((?:[喵呀呢哦喔啦嘛欸诶唔呐哟]{1,4})([。！？!?…～~]?))(?=[ \t]*(?:\n|$))"
)


_TAIL_PARTICLE = re.compile(
    r"([。！？!?…])[ \t　]*((?:[喵呀呢哦喔啦嘛欸诶唔呐哟]{1,4})([。！？!?…～~])?)(?=[ \t　]*(?:\n|$))"
)

def merge_tail_particles(text: str) -> str:
    if not text:
        return text

    def _rep(m):
        body = m.group(2).rstrip("。！？!?…～~")
        end = m.group(3) or m.group(1)
        return body + end

    # 换行后面只有「喵～」这种语气词，并回上一行
    def _rep_nl(mm):
        body = mm.group(1).rstrip("。！？!?…～~")
        return body + (mm.group(2) or "")

    text = _TAIL_PARTICLE_NL.sub(_rep_nl, text)
    for _ in range(6):
        new = _TAIL_PARTICLE.sub(_rep, text)
        if new == text:
            break
        text = new
    return text


def strip_for_voice(text: str) -> str:
    """把语音念不出来的东西摘掉：&#xxx#& 表情暗号、emoji、颜文字。"""
    if not text:
        return text
    # 与 clean() 策略统一（2026-11-14 不限制带喵，避免文字保留、语音吞掉）
    out = text
    out = _FACE_MARK.sub("", out)

    def _kao(m):
        body_ = m.group(0)
        inner = body_[1:-1]
        if any(c in _KAO_STRONG for c in inner) or not _HAS_WORD.search(inner):
            return ""
        return body_

    out = _KAO_BRACKET.sub(_kao, out)

    def _token(m):
        tok = m.group(0)
        if any(c in _KAO_STRONG for c in tok) and not _HAS_WORD.search(tok):
            return " "
        return tok

    out = re.sub(r"[^\s，。！？、…；：“”‘’]{1,10}", _token, out)
    out = _KAO_WORDS.sub("", out)
    out = _EMOJI.sub("", out)
    out = _SPACES.sub(" ", out)
    out = re.sub(r"\s+([，。！？、…；：])", r"\1", out).strip()
    out = merge_tail_particles(out)
    return out.strip()
