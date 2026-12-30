"""Memory & context router: 40-round dynamic window + 20-slot short-term FIFO + Top-6 long-term rerank.

Priority hierarchy (strictly enforced by both prompt and code):
    40-round context  >  Long-term memory (LivingMemory M1..M6)  >  Short-term key rounds (S1..S20, strictly outside 40 rounds)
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

import json
import re
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

SHORT_TERM_MAX_SLOTS = 20
MAX_STAGING_SLOTS = 60
MAX_PIN_ROUNDS = 4
MAX_LONG_SELECTED = 3
MAX_SHORT_SELECTED = 3

# 短期关键轮生命周期：72 小时未被引用即过期；被选中一次续命；最长活 7 天
SHORT_TERM_TTL_HOURS = 72.0
SHORT_TERM_MAX_LIFETIME_HOURS = 168.0

SHORT_TERM_STORE_PATH = Path(
    str(_dfy_box_runtime().plugin_data_dir() / "astrbot_plugin_dafeiyu_clean/short_term_keys.json")
)

ROUTER_SYSTEM = """你是角色的【记忆与上下文路由层】，只负责为下一阶段的念头自省与主回复挑选最干净、最小充分的参考材料。只输出一个严格 JSON 对象，不写任何多余解释。

【严格优先级】
1. 40 轮上下文 > 长期记忆(M) > 短期关键轮(S)
2. 40 轮里已经直接说清的内容，优先通过 context_rounds 或 pin_rounds 覆盖，不要重复拉取 M 或 S。
3. 如果某条长期记忆 M 和某条短期关键轮 S 讲的是同一件事：
   - 纯重复、没有变化 → 只选 M，不选 S；
   - 但如果是**会变的事实**（状态、约定、作息、关系、偏好、被纠正的信息），且 S 的时间比 M 新 → **选 S、弃 M**，以新的话为准。
   长期记忆是旧的总结，短期关键轮是更新的原话；事实冲突时以新者为准。
4. 宁缺毋滥：普通闲聊、打招呼、撒娇如果没有真实需要，long_ids、short_ids、pin_rounds 都可以为空数组 []。

【字段规则（数组元素一律写纯整数，不要带 M/S/R 字母）】
- context_rounds：整数 1~40。主回复应看的最近连续轮数。刚跨时段/过夜或换新话题、前面旧氛围（如凌晨犯困）会带偏当下时，只给覆盖当前时段/话题的少轮数（如 2~8）；普通连续聊天 6~15；连续长话题可给更多。
- pin_rounds：整数数组（最多 4 个，元素来自 1~40 且必须落在最近 context_rounds **之外**）。只有当前话题明确依赖较早某轮的前提/方位/约定，且不想把中间无关旧氛围全带进来时才填；不需要填 []。
- long_ids：整数数组（最多 3 个，元素来自 1~6）。宁缺毋滥：只有当历史记忆会明显改变本轮回应、或触发真实共同经历/习惯呼应时才选；普通日常吃喝、打招呼、短句闲聊或 40 轮已涵盖时一律填 []。
- short_ids：整数数组（最多 3 个，元素来自 1~20）。宁缺毋滥：只有当某条 S 与**他本轮刚说的这句新消息**直接相关（如他本轮正提到该习惯/约定/事件）且未被 40 轮或所选 M 覆盖时才选；若只是与前面旧轮次相似，而他本轮在打招呼、撒娇、聊学习/工具或其他话题，一律填 []。若最近几轮我已经提过某条 S 的内容，除非他本轮主动追问，否则绝不重复选。
- save_round：对象或 null。如果最近刚聊完的轮次（优先看最后 1~2 轮）包含未来几天仍可能用到的关键信息（如明确约定/时间提醒、重要设定或体位/状态变更、被纠正的事实、明显情绪转折），填 {"round": 轮次整数, "note": "≤28字第一人称回忆短句"}——**必须用“我”和“他”的第一人称口吻**（例："他说想让我给他生小宝宝"、"我俩约定周末一起看电影"、"我明确拒绝了他碰后面"），**严禁出现“她”“用户”“对方”“助手”等第三人称或笔录腔**；round 必须是上方对话列表中实际说出该信息的那一轮 R 编号（且该轮必须有“他”的发言，严禁绑在只有“我”主动开口的轮次上）；绝大多数普通闲聊、附和、撒娇一律填 null。
- scene：字符串或 null（≤45字）。按最近 1~3 轮与本轮区分：① 只要最近或本轮出现任何肢体动作括号（如拥抱、梳头、躺床、亲密、洗澡）或贴身撒娇（抱抱、贴紧、亲亲、靠过来），必须以**最新一轮真实变化为准**提炼此刻物理事实，**用“我/你”按「姿势｜衣着｜地点」填具体内容**（如 "我靠在你肩上｜穿居家服｜卧室床上"）；严格分清主宾方向（对方发的动作主语是“你”、承受者是“我”，例如对方写“绕到你背后抱住你”必须写“你从背后抱着我”，严禁反写成“我从背后抱着你”）；对方只发纯图或表情包时不要凭空脑补新动作/掀衣；② 只有当最近几轮与本轮**完全没有肢体互动**、纯聊上课/吃饭/工作/买东西等日常琐事，或距上次贴身互动已隔 1.5 小时以上且本轮无肢体动作时，才填 "线上日常"。

只输出严格 JSON：
{"context_rounds":6,"pin_rounds":[],"long_ids":[],"short_ids":[],"save_round":null,"scene":null}"""


ROUTER_SYSTEM_LEAN = """你是角色的【记忆与上下文路由层】，为旗舰主脑挑选最干净、最小充分的参考材料。只输出一个严格 JSON 对象，不写任何多余解释。

【核心原则】
1. 40 轮上下文 > 长期记忆(M)。40 轮里已直接说清的内容，优先靠 context_rounds 或 pin_rounds 覆盖，不重复拉取 M。
2. 宁缺毋滥：普通闲聊、打招呼、撒娇、聊当下琐事时，long_ids 和 pin_rounds 可以为空数组 []。

【字段规则（数组元素一律写纯整数，不带 M/R 字母）】
- context_rounds：整数 1~40。主回复应看的最近连续轮数。刚跨时段/过夜或换新话题、旧氛围会带偏当下时只给覆盖当前话题的少轮数（2~8）；普通连续聊天 6~15；长话题可给更多。
- pin_rounds：整数数组（最多 4 个，元素来自 1~40 且在最近 context_rounds 之外）。仅当本轮明确依赖较早某轮前提/约定时填，否则 []。
- long_ids：整数数组（最多 2 个，元素来自候选长期记忆 M1~M6）。宁缺毋滥：仅当某条历史记忆会明显帮到本轮回应、或触发真实共同经历呼应时才选；无关旧回忆一律不选（填 []）。
- scene：字符串或 null（≤45字）。① 只要最近 1~3 轮或本轮有肢体动作括号或贴身亲密互动，必须严格以**最近 1 轮最新发生的动作/姿势变化**覆盖早期旧姿势（严禁回弹到前几轮的旧姿势，如前文已从背后环抱改为转身面对面或侧躺盖被，绝不可再写回“从背后环抱着我”），全程用“我/你”（「我」=角色，「你」=发消息的人，绝不用“他”）按「姿势｜衣着｜地点」填具体内容（如 "我靠在你肩上｜穿居家服｜卧室床上"）；**主宾转换铁律**：消息里「你刚说」的省略主语动作（如“绕到你背后环抱住你”“双手在上衣里游走”），动作发出者是“你”、被碰的“你”其实是角色（“我”），提炼时必须写成“你从背后环抱着我，手伸进我上衣里”；同样严格区分「我照顾你 / 你照顾我」（如上轮“我手掌覆在你胃上轻揉”，本轮你说“有点反酸”，仍是“你躺着，我手覆在你胃上轻揉”，绝不可反写成“我躺着你揉我胃”）；对方只发纯图时不要凭空脑补姿势或衣着变化；② 其余日常聊或距上次贴身互动超 1.5 小时且本轮无动作，一律填 "线上日常"。

只输出严格 JSON：
{"context_rounds":6,"pin_rounds":[],"long_ids":[],"scene":"线上日常"}"""


def build_router_prompt(
    *,
    short_items: list[dict[str, Any]],
    recent_40_text: str,
    n_rounds: int,
    long_items: list[dict[str, Any]],
    now_text: str,
    user_text: str,
) -> tuple[str, str]:
    """Static-first prompt ordering to maximize DashScope prefix cache hits."""
    if long_items:
        long_lines = [
            f"[M{item['id']}] {item['summary']}" for item in long_items
        ]
        long_block = "\n".join(long_lines)
    else:
        long_block = "（本轮没有候选长期记忆）"

    # 三层统一模式（无独立短期池时）：走极简路由提示，省 40% 输入且更快更准
    if not short_items:
        user_prompt = (
            f"【最近 {n_rounds} 轮对话（R1~R{n_rounds}，从早到晚，主动消息单算 1 轮）】\n"
            f"{recent_40_text}\n\n"
            f"【候选长期记忆（M1~M{len(long_items)}，无关一律不选）】\n"
            f"{long_block}\n\n"
            f"现在时间：{now_text}\n"
            f"你（发消息的人）刚说：{user_text[:600]}\n\n"
            "请只输出严格 JSON："
        )
        return ROUTER_SYSTEM_LEAN, user_prompt

    short_lines = [
        f"[S{idx}] ({item.get('date_str') or ''}) {item.get('summary') or ''}"
        for idx, item in enumerate(short_items, 1)
    ]
    short_block = "\n".join(short_lines)
    user_prompt = (
        f"【40 轮以外的短期关键轮池（S1~S{len(short_items)}，优先级最低，与所选 M 重叠则弃 S）】\n"
        f"{short_block}\n\n"
        f"【最近 {n_rounds} 轮对话（R1~R{n_rounds}，从早到晚，主动消息单算 1 轮）】\n"
        f"{recent_40_text}\n\n"
        f"【候选长期记忆（M1~M{len(long_items)}，优先级高于 S）】\n"
        f"{long_block}\n\n"
        f"现在时间：{now_text}\n"
        f"他刚说：{user_text[:600]}\n\n"
        "请只输出严格 JSON："
    )
    return ROUTER_SYSTEM, user_prompt


# ---------------------------------------------------------------------------
# LivingMemory block splitter / rebuilder
# ---------------------------------------------------------------------------

_ENTRY_START_RE = re.compile(r"(?m)^记忆\s*#(\d+)\s*/\s*Memory\s*#\d+[^\n]*")
_FOOTER_RE = re.compile(
    r"\n+(?:---\s*BEGIN REMINDER\s*---.*?---\s*END REMINDER\s*---\s*)?"
    r"(?:---\s*END HISTORICAL MEMORY REFERENCE\s*---|={3,}\s*历史记忆结束\s*={3,}|</historical_memory>|</RAG-Faiss-Memory>)\s*\Z",
    re.IGNORECASE | re.DOTALL,
)


def _compact_long_summary(entry_text: str) -> str:
    """Compress a full LivingMemory entry into a ≤180-char index line for routing."""
    lines = [line.strip() for line in entry_text.splitlines() if line.strip()]
    if not lines:
        return ""
    header_line = lines[0]
    time_m = re.search(r"Memory write time:\s*([0-9\-: ]+)", header_line)
    time_str = time_m.group(1).strip() if time_m else ""
    topics = ""
    facts = ""
    body_lines: list[str] = []
    for line in lines[1:]:
        if line.startswith(("Topics:", "Participants:", "Key facts:", "Source time:")):
            tm = re.search(r"Topics:\s*([^|]+)", line)
            if tm:
                topics = tm.group(1).strip()[:50]
            fm = re.search(r"Key facts:\s*([^|]+)", line)
            if fm:
                facts = fm.group(1).strip()[:90]
            continue
        if line.startswith("（这件事当时") or line.startswith("(这件事当时"):
            continue
        body_lines.append(line)
    body = " ".join(body_lines)
    bits: list[str] = []
    if time_str:
        bits.append(f"({time_str})")
    if topics:
        bits.append(f"[{topics}]")
    if facts:
        bits.append(facts)
    if body:
        budget = 190 - sum(len(b) + 1 for b in bits)
        if budget > 30:
            bits.append(body[:budget] + ("…" if len(body) > budget else ""))
    return " ".join(bits).strip()[:220]


def split_livingmemory_block(raw_text: str) -> dict[str, Any]:
    """Parse a formatted LivingMemory injection block into header, items[], and footer."""
    text = str(raw_text or "").strip()
    if not text:
        return {"header": "", "items": [], "footer": ""}

    footer = ""
    fm = _FOOTER_RE.search(text)
    if fm:
        footer = fm.group(0)
        body_all = text[: fm.start()]
    else:
        body_all = text

    matches = list(_ENTRY_START_RE.finditer(body_all))
    if not matches:
        # Fallback: treat whole block as single memory item #1
        return {
            "header": "",
            "items": [
                {
                    "id": 1,
                    "raw": text,
                    "summary": " ".join(text.split())[:200],
                    "date_str": "",
                }
            ],
            "footer": "",
        }

    header = body_all[: matches[0].start()]
    items: list[dict[str, Any]] = []
    for idx, match in enumerate(matches):
        start = match.start()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(body_all)
        entry_raw = body_all[start:end].strip()
        time_m = re.search(r"Memory write time:\s*(\d{4}-\d{2}-\d{2})", entry_raw)
        items.append(
            {
                "id": idx + 1,
                "raw": entry_raw,
                "summary": _compact_long_summary(entry_raw),
                "date_str": time_m.group(1) if time_m else "",
            }
        )
    return {"header": header, "items": items, "footer": footer}


def _to_direct_you(text: str) -> str:
    """将旧记忆正文里的第三人称「他」在渲染层转为面对面的「你」（不改数据库原记录，保护常见非指代词）。"""
    return re.sub(r"(?<![其吉维利排])他(?![们人乡日处国杀]|妈的)", "你", text)


def _humanize_long_entry(entry_raw: str) -> str:
    """将单条 LivingMemory 原始机器格式提炼为自然回忆正文（去 XML/英文元数据，保留真实时间窗与远期模糊感）。"""
    lines = [line.strip() for line in str(entry_raw or "").splitlines() if line.strip()]
    if not lines:
        return ""
    body_lines: list[str] = []
    time_fallback = ""
    date_only = ""
    importance = 0.6
    for idx, line in enumerate(lines):
        if idx == 0 and _ENTRY_START_RE.match(line):
            m = re.search(r"Memory write time:\s*([0-9\-: ]+)", line)
            if m:
                time_fallback = m.group(1).strip()[:16]
                date_only = time_fallback[:10]
            im = re.search(r"(?:Importance|重要性)\s*[:：=]\s*([0-9.]+)", line, re.I)
            if im:
                try:
                    importance = float(im.group(1))
                except ValueError:
                    pass
            continue
        if line.startswith(("Topics:", "Participants:", "Key facts:", "Source time:", "<RAG-", "</RAG-", "</historical", "--- BEGIN REMINDER", "--- END REMINDER")):
            continue
        if line.startswith(("（这件事当时", "(这件事当时", "--- END HISTORICAL", "All content above is historical")):
            continue
        body_lines.append(line)
    body = _to_direct_you(" ".join(body_lines).strip())
    if not body:
        return ""
    # Giftia 拟人远期模糊感：超过 30 天且非高重要度里程碑(<0.80)的普通旧事带自然时间距离感，避免“监控录像味”
    vague_prefix = ""
    if date_only and importance < 0.80:
        try:
            age_days = (datetime.now().date() - datetime.strptime(date_only, "%Y-%m-%d").date()).days
            if age_days >= 30:
                vague_prefix = "（较早以前的零碎印象）"
        except Exception:
            pass
    if not body.startswith("【") and time_fallback:
        return f"· {vague_prefix}[{time_fallback}] {body}"
    return f"· {vague_prefix}{body}"


def rebuild_livingmemory_block(
    parsed_block: dict[str, Any], selected_ids: list[int]
) -> str:
    """将路由选中的长期记忆以去机器味的自然回忆口吻注入下游（不改动上游 split 解析契约）。"""
    if not selected_ids:
        return ""
    id_set = set(selected_ids)
    kept: list[str] = []
    for item in parsed_block.get("items") or []:
        if item.get("id") in id_set and item.get("raw"):
            humanized = _humanize_long_entry(item["raw"])
            if humanized:
                kept.append(humanized)
    if not kept:
        return ""
    return (
        "（我脑海里浮现出几段以前和你的回忆，只作背景，眼下还是以我们刚说的为准：\n"
        + "\n".join(kept)
        + "\n）"
    )


# ---------------------------------------------------------------------------
# Fault-tolerant JSON parsing & priority dedup
# ---------------------------------------------------------------------------

def _repair_bare_id_tokens(json_str: str) -> str:
    """Convert accidental bare tokens like [M2, S4] into valid JSON integers [2, 4]."""
    def _repl(match: re.Match) -> str:
        inner = match.group(1)
        cleaned = re.sub(r"(?i)\b[MSR#](\d+)\b", r"\1", inner)
        return f"[{cleaned}]"
    return re.sub(r"\[([^\[\]]*)\]", _repl, json_str)


def _extract_int_list(value: Any, *, lo: int, hi: int, cap: int) -> list[int]:
    if isinstance(value, int) and not isinstance(value, bool):
        raw_items = [value]
    elif isinstance(value, str):
        raw_items = [int(x) for x in re.findall(r"\d+", value)]
    elif isinstance(value, list):
        raw_items = []
        for elem in value:
            if isinstance(elem, int) and not isinstance(elem, bool):
                raw_items.append(elem)
            elif isinstance(elem, str):
                m = re.search(r"\d+", elem)
                if m:
                    raw_items.append(int(m.group(0)))
    else:
        return []
    out: list[int] = []
    seen: set[int] = set()
    for n in raw_items:
        if lo <= n <= hi and n not in seen:
            seen.add(n)
            out.append(n)
            if len(out) >= cap:
                break
    return out


def parse_router_output(
    raw_text: str,
    *,
    max_rounds: int,
    max_long: int,
    max_short: int,
    default_rounds: int = 15,
) -> dict[str, Any]:
    raw = (raw_text or "").strip()
    fenced = re.fullmatch(
        r"\s*```(?:json)?\s*(.*?)\s*```\s*", raw, re.DOTALL | re.IGNORECASE
    )
    if fenced:
        raw = fenced.group(1).strip()
    start, end = raw.find("{"), raw.rfind("}")
    if start >= 0 and end > start:
        raw = raw[start : end + 1]
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        data = json.loads(_repair_bare_id_tokens(raw))
    if not isinstance(data, dict):
        raise ValueError("router output must be a JSON object")

    try:
        ctx_rounds = int(data.get("context_rounds", default_rounds))
    except (TypeError, ValueError):
        ctx_rounds = default_rounds
    effective_max = max(1, max_rounds)
    ctx_rounds = max(1, min(effective_max, ctx_rounds))

    recent_start = max(1, effective_max - ctx_rounds + 1)
    pins_raw = _extract_int_list(
        data.get("pin_rounds"), lo=1, hi=effective_max, cap=MAX_PIN_ROUNDS * 2
    )
    pin_rounds = sorted(p for p in pins_raw if p < recent_start)[:MAX_PIN_ROUNDS]

    long_ids = (
        _extract_int_list(
            data.get("long_ids"), lo=1, hi=max_long, cap=MAX_LONG_SELECTED
        )
        if max_long > 0
        else []
    )
    short_ids = (
        _extract_int_list(
            data.get("short_ids"), lo=1, hi=max_short, cap=MAX_SHORT_SELECTED
        )
        if max_short > 0
        else []
    )

    save_round_idx = 0
    save_r40 = ""
    raw_sr = data.get("save_round")
    if isinstance(raw_sr, dict):
        r_val = raw_sr.get("round") if "round" in raw_sr else raw_sr.get("id")
        r_list = _extract_int_list(r_val, lo=1, hi=effective_max, cap=1)
        note_val = str(raw_sr.get("note") or raw_sr.get("summary") or "").strip().strip('"\'“”')
        if r_list and note_val and not re.fullmatch(r"(?i)(?:NONE|NO|NULL|无|没有|不需要|不需要存)", note_val):
            save_round_idx = r_list[0]
            save_r40 = " ".join(note_val.split())[:40]
    elif isinstance(raw_sr, str) and raw_sr.strip():
        note_val = raw_sr.strip().strip('"\'“”')
        if not re.fullmatch(r"(?i)(?:NONE|NO|NULL|无|没有|不需要|不需要存)", note_val):
            save_round_idx = effective_max
            save_r40 = " ".join(note_val.split())[:40]

    if not save_r40:
        legacy = str(data.get("save_r40") or "").strip().strip('"\'“”')
        if legacy and not re.fullmatch(r"(?i)(?:NONE|NO|NULL|无|没有|不需要|不需要存)", legacy):
            save_round_idx = effective_max
            save_r40 = " ".join(legacy.split())[:40]

    scene_raw = str(data.get("scene") or "").strip().strip('"\'“”')
    if not scene_raw or re.fullmatch(
        r"(?i)(?:NONE|NO|NULL|无|没有|无场景|无持续场景)", scene_raw
    ):
        scene_state = ""
    elif re.search(r"姿势与方位|着装状态|我俩此刻姿势|场所", scene_raw):
        # 拦下路由模型偶发照抄模板占位符
        scene_state = "线上日常"
    else:
        scene_state = " ".join(scene_raw.split())[:64]

    return {
        "context_rounds": ctx_rounds,
        "pin_rounds": pin_rounds,
        "long_ids": long_ids,
        "short_ids": short_ids,
        "save_r40": save_r40,
        "save_round_idx": save_round_idx if save_r40 else 0,
        "scene": scene_state,
    }


def _bigrams(text: str) -> set[str]:
    clean = re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]", "", (text or "").lower())
    if len(clean) < 2:
        return set()
    return {clean[i : i + 2] for i in range(len(clean) - 1)}


_DATE_RE = re.compile(r"(\d{4})-(\d{2})-(\d{2})(?:[ T](\d{2}):(\d{2}))?")


def _date_ts(text: Any) -> float:
    """从“2026-11-24 18:33”这类字符串里取时间戳，取不到返回 0。"""
    m = _DATE_RE.search(str(text or ""))
    if not m:
        return 0.0
    try:
        return datetime(
            int(m.group(1)), int(m.group(2)), int(m.group(3)),
            int(m.group(4) or 0), int(m.group(5) or 0),
        ).timestamp()
    except Exception:
        return 0.0


def enforce_priority_dedup(
    decision: dict[str, Any],
    long_items: list[dict[str, Any]],
    short_items: list[dict[str, Any]],
    *,
    recent_context_text: str = "",
    current_user_text: str = "",
) -> tuple[dict[str, Any], list[int]]:
    """Deterministic safety net.

    同一条事实同时被长期记忆和短期关键轮命中时：
    - 短期更新（时间更晚且重叠度够高）→ 保留短期、丢掉旧长期（新者胜）；
    - 否则维持原规则：丢短期、保留长期。
    同时防止 1 小时内刚注入过、且最近主上下文已刚提过的短期梗被连续重复注入。
    """
    if not decision.get("short_ids"):
        return decision, []

    chosen_ids = list(decision.get("long_ids") or [])
    chosen_longs = [item for item in long_items if item.get("id") in set(chosen_ids)]

    long_meta = [
        (
            _bigrams(item.get("raw") or item.get("summary") or ""),
            _date_ts(item.get("date_str") or item.get("raw") or ""),
            item.get("id"),
        )
        for item in chosen_longs
    ]
    recent_grams = _bigrams(recent_context_text) if recent_context_text else set()
    user_grams = _bigrams(current_user_text) if current_user_text else set()
    now_ts = time.time()

    kept_shorts: list[int] = []
    dropped_shorts: list[int] = []
    superseded_long_ids: list[int] = []

    for sid in decision.get("short_ids") or []:
        if not (1 <= sid <= len(short_items)):
            continue
        s_item = short_items[sid - 1]
        used_cnt = int(s_item.get("use_count") or 0)
        last_used = float(s_item.get("last_used_ts") or 0.0)
        recently_used = used_cnt >= 1 and last_used > 0 and (now_ts - last_used) < 21600
        if recently_used and user_grams:
            s_core = _bigrams(f"{s_item.get('summary') or ''} {s_item.get('user_text') or ''}")
            if len(s_core & user_grams) == 0:
                dropped_shorts.append(sid)
                continue
        if recent_grams:
            sum_text = f"{s_item.get('summary') or ''} {str(s_item.get('assistant_text') or '')[:80]}"
            sum_grams = _bigrams(sum_text)
            if (
                sum_grams
                and len(sum_grams & recent_grams) >= 2
                and recently_used
                and len(sum_grams & user_grams) < 2
            ):
                dropped_shorts.append(sid)
                continue

        s_text = (
            f"{s_item.get('summary') or ''} "
            f"{s_item.get('user_text') or ''} "
            f"{s_item.get('assistant_text') or ''}"
        )
        s_grams = _bigrams(s_text)
        s_date = str(s_item.get("date_str") or "")[:10]
        s_ts = float(s_item.get("ts") or 0.0) or _date_ts(s_item.get("date_str") or "")

        hit_lid = None
        hit_containment = 0.0
        hit_lts = 0.0
        if s_grams and long_meta:
            for l_grams, l_ts, lid in long_meta:
                if not l_grams:
                    continue
                inter = len(s_grams & l_grams)
                if inter < 5:
                    continue
                containment = inter / max(1, min(len(s_grams), len(l_grams)))
                l_date = ""
                if l_ts:
                    l_date = datetime.fromtimestamp(l_ts).strftime("%Y-%m-%d")
                same_day = bool(s_date and l_date and s_date == l_date)
                threshold = 0.34 if same_day else 0.48
                if containment >= threshold:
                    hit_lid = lid
                    hit_containment = containment
                    hit_lts = l_ts
                    break

        if hit_lid is None:
            kept_shorts.append(sid)
            continue

        # 重叠了：短期明显更新（>1 小时）且重叠够高，则新者胜，弃掉旧长期
        is_newer = bool(s_ts and hit_lts and s_ts > hit_lts + 3600)
        if is_newer and hit_containment >= 0.34:
            superseded_long_ids.append(int(hit_lid))
            kept_shorts.append(sid)
        else:
            dropped_shorts.append(sid)

    updated = dict(decision)
    updated["short_ids"] = kept_shorts
    if superseded_long_ids:
        drop_set = set(superseded_long_ids)
        updated["long_ids"] = [i for i in chosen_ids if i not in drop_set]
        updated["_superseded_longs"] = superseded_long_ids
    return updated, dropped_shorts


def format_short_term_injection(selected_shorts: list[dict[str, Any]]) -> str:
    """将选中的 40 轮外近期关键轮以角色第一人称回忆口吻呈现给自省与主回复。"""
    if not selected_shorts:
        return ""
    blocks = ["（我这几天还记在心里的几件事："]
    for item in selected_shorts:
        dt = str(item.get("date_str") or "").strip()
        summary = str(item.get("summary") or "").strip()
        u_txt = str(item.get("user_text") or "").strip()
        a_txt = str(item.get("assistant_text") or "").strip()
        lines = [f"· [{dt}] {summary}"]
        if u_txt:
            lines.append(f"  他当时说：{u_txt[:220]}")
        if a_txt:
            lines.append(f"  我当时回：{a_txt[:220]}")
        blocks.append("\n".join(lines))
    blocks.append("）")
    return "\n".join(blocks)


# ---------------------------------------------------------------------------
# 20-slot short-term key-round store (staging -> graduate to 20-slot FIFO)
# ---------------------------------------------------------------------------

class ShortTermKeyStore:
    """Persists key rounds: stages rounds inside the 40-round window and graduates them
    into a strict 20-slot FIFO pool once they scroll outside the 40-round window.
    """

    def __init__(self, path: Path = SHORT_TERM_STORE_PATH) -> None:
        self.path = path
        self._lock = threading.Lock()

    def _read_unlocked(self) -> dict[str, list[dict[str, Any]]]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                staging = data.get("staging")
                pool = data.get("pool")
                return {
                    "staging": list(staging) if isinstance(staging, list) else [],
                    "pool": list(pool) if isinstance(pool, list) else [],
                }
        except Exception:
            pass
        return {"staging": [], "pool": []}

    def _write_unlocked(self, data: dict[str, list[dict[str, Any]]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        tmp.replace(self.path)

    @staticmethod
    def _is_outside_window(
        entry: dict[str, Any], min_40_msg_id: int, min_40_ts: float
    ) -> bool:
        max_id = int(entry.get("max_msg_id") or 0)
        ts = float(entry.get("ts") or 0.0)
        if min_40_msg_id > 0 and max_id > 0:
            return max_id < min_40_msg_id
        if min_40_ts > 0 and ts > 0:
            return ts < min_40_ts
        return False

    @staticmethod
    def _entry_key(entry: dict[str, Any]) -> tuple[int, int]:
        return (
            int(entry.get("max_msg_id") or 0),
            int(float(entry.get("ts") or 0.0)),
        )

    @staticmethod
    def _entry_alive(entry: dict[str, Any], now: float) -> bool:
        created = float(entry.get("saved_at") or entry.get("ts") or 0.0)
        last_used = float(entry.get("last_used_ts") or created or 0.0)
        if created and now - created > SHORT_TERM_MAX_LIFETIME_HOURS * 3600:
            return False
        if last_used and now - last_used > SHORT_TERM_TTL_HOURS * 3600:
            return False
        return True

    def touch(self, entries: list[dict[str, Any]]) -> None:
        """被选中的短期关键轮续命：刷新 last_used_ts 并累加使用次数。"""
        if not entries:
            return
        keys = {self._entry_key(e) for e in entries}
        now = time.time()
        with self._lock:
            data = self._read_unlocked()
            changed = False
            for entry in data["pool"]:
                if self._entry_key(entry) in keys:
                    entry["last_used_ts"] = now
                    entry["use_count"] = int(entry.get("use_count") or 0) + 1
                    changed = True
            if changed:
                self._write_unlocked(data)

    def sync_and_get_active(
        self, min_40_msg_id: int, min_40_ts: float
    ) -> list[dict[str, Any]]:
        """Graduate any staged rounds that have scrolled out of the 40-round window
        into the 20-slot FIFO pool, and return ONLY active items strictly outside 40 rounds.
        """
        with self._lock:
            data = self._read_unlocked()
            staging = data["staging"]
            pool = data["pool"]
            changed = False

            still_staging: list[dict[str, Any]] = []
            graduated: list[dict[str, Any]] = []
            for entry in staging:
                if self._is_outside_window(entry, min_40_msg_id, min_40_ts):
                    graduated.append(entry)
                    changed = True
                else:
                    still_staging.append(entry)

            if graduated:
                # Sort graduated oldest->newest so pushing to front preserves recency order.
                graduated.sort(key=lambda x: (float(x.get("ts") or 0.0), int(x.get("max_msg_id") or 0)))
                existing_keys = {self._entry_key(x) for x in pool}
                for entry in graduated:
                    key = self._entry_key(entry)
                    if key in existing_keys:
                        continue
                    pool.insert(0, entry)
                    existing_keys.add(key)
                if len(pool) > SHORT_TERM_MAX_SLOTS:
                    pool = pool[:SHORT_TERM_MAX_SLOTS]

            if changed:
                data["staging"] = still_staging[-MAX_STAGING_SLOTS:]
                data["pool"] = pool
                self._write_unlocked(data)

            now = time.time()
            alive = [entry for entry in pool if self._entry_alive(entry, now)]
            if len(alive) != len(pool):
                pool = alive
                data["pool"] = pool
                self._write_unlocked(data)

            active = [
                dict(entry)
                for entry in pool
                if self._is_outside_window(entry, min_40_msg_id, min_40_ts)
            ][:SHORT_TERM_MAX_SLOTS]
            return active

    def stage_round(self, turn_items: list[dict[str, Any]], summary: str) -> bool:
        """Stage a completed round (e.g. R40) for future graduation into the 20-slot FIFO."""
        clean_summary = " ".join(str(summary or "").split()).replace("她", "我")[:40]
        if not turn_items or not clean_summary:
            return False

        msg_ids = [int(it.get("id") or 0) for it in turn_items if int(it.get("id") or 0) > 0]
        max_msg_id = max(msg_ids) if msg_ids else 0
        ts = max((float(it.get("ts") or 0.0) for it in turn_items), default=time.time())
        user_parts = [
            " ".join(str(it.get("content") or "").split())
            for it in turn_items
            if it.get("role") == "user"
        ]
        user_joined = " / ".join(p for p in user_parts if p)[:260]
        if not user_joined:
            # 严禁将摘要绑定在没有用户发言的纯主动消息轮上，避免张冠李戴
            return False
        asst_parts = [
            " ".join(str(it.get("content") or "").split())
            for it in turn_items
            if it.get("role") == "assistant"
        ]
        entry = {
            "max_msg_id": max_msg_id,
            "ts": ts,
            "last_used_ts": ts,
            "use_count": 0,
            "date_str": datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M"),
            "summary": clean_summary,
            "user_text": user_joined,
            "assistant_text": " / ".join(p for p in asst_parts if p)[:260],
            "saved_at": time.time(),
        }
        key = self._entry_key(entry)

        with self._lock:
            data = self._read_unlocked()
            # Dedup across staging and pool
            for bucket in (data["staging"], data["pool"]):
                for idx, existing in enumerate(bucket):
                    if self._entry_key(existing) == key:
                        # Update summary if same round was re-tagged
                        bucket[idx]["summary"] = clean_summary
                        self._write_unlocked(data)
                        return False
            data["staging"].append(entry)
            if len(data["staging"]) > MAX_STAGING_SLOTS:
                data["staging"] = data["staging"][-MAX_STAGING_SLOTS:]
            self._write_unlocked(data)
            return True
