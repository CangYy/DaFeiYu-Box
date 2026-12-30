"""大肥鱼回复防串台：模型偶尔会把内部标签当成回复吐出来（10-25 正式实例：「才没有 我在研究今天午饭吃什么
这算正事 <system_reminder>User ID: …, Nickname: …</｜DSML｜parameter> </｜DSML｜invoke> …」）。

三处一起清（规则见 clean.py）：
1. on_llm_request：发给模型的历史里，之前漏进去的助手回复先洗干净，免得她照着学；
2. on_agent_done：这一轮她的回复存进聊天记录前洗干净；
3. on_decorating_result：发出去之前最后洗一遍（priority 99998 < 表情包 99999，所以跑在它后面，不会把 &&分类&& 暗号先删掉）。

她知道自己会发语音（10-28 加，放这里是因为这个插件人人都装，看视频插件是选装的）：
4. on_llm_request：系统提示末尾加一段：语音开着（AstrBot 的语音开关，或者豆包整条语音）是「你会发语音」，
   没开是「你现在不发语音」。每轮按开关现读，人格文件里不写死，换成自己的角色、后台改了开关都跟着变；
5. after_message_sent：这一轮真念成语音发出去了，记下念的是什么；下一轮在用户消息后面补一行
   「[你上一条回复是念成语音发出去的……]」，跟着存进聊天记录。
   只认 AstrBot 分段回复发出去的语音（配置包默认开分段）；关了分段，语音会在发送时被单独拆走，这里看不到。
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
import functools
import json
import re
import sqlite3
import sys
import threading
import time
import uuid
from contextvars import ContextVar
from datetime import datetime
from pathlib import Path

from astrbot import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import Image, Plain, Record, Video
from astrbot.api.star import Context, Star
from astrbot.core.agent.message import ImageURLPart, TextPart
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.star.session_llm_manager import SessionServiceManager

from .clean import clean, dirty, fold_lone_punct, strip_for_voice, strip_markers
from .qq_faces import decode_message_faces, dedup_face_specs, resolve_face_data_uris_sync
from .desire_gate import (
    build_prompt as build_desire_prompt,
    decision_context,
    fallback_decision,
    parse_decision,
    voice_decision_prompt,
)
from .image_bridge import (
    asks_about_image_content,
    build_perception_prompt,
    parse_perception,
    prepare_vision_image_refs,
    semantic_block,
)
from .memory_router import (
    ShortTermKeyStore,
    build_router_prompt,
    enforce_priority_dedup,
    format_short_term_injection,
    parse_router_output,
    rebuild_livingmemory_block,
    split_livingmemory_block,
)
from .voice import (
    TEXT_TAG,
    VOICE_TAGS,
    split_voice_tag,
    strip_voice_tag,
    voice_note,
    voice_prompt,
)

VOICE_NOTE_TTL = 3600

SELF_REFLECTION_ROUNDS = 40
DEFAULT_MAIN_CONTEXT_ROUNDS = 15
MIN_MAIN_CONTEXT_ROUNDS = 1
MAX_MAIN_CONTEXT_ROUNDS = 40
MAX_PINNED_ROUNDS = 6


_VOICE_ASK = re.compile(r"(用|发|说|来)(一)?(个|条|段|句)?(语音|声音)|语音(说|回|来|多)|说给我听|念(给我|出来)|读给我听|叫我一声")

_TTS_LOCK = asyncio.Lock()  # Breeze 同一时刻只能合成一段，并发会返回 409 busy
_VOICE_TAG_CTX = ContextVar("dafeiyu_voice_tag", default="")

_PRIVATE_BURST_QUIET_SECONDS = 5.0
_PRIVATE_BURST_SHARE_QUIET_SECONDS = 5.0
_PRIVATE_BURST_SHORT_QUIET_SECONDS = 5.0
_PRIVATE_BURST_MID_QUIET_SECONDS = 5.0
_PRIVATE_BURST_MEDIA_QUIET_SECONDS = 5.0
_PRIVATE_BURST_MAX_SECONDS = 15.0
_PRIVATE_BURST_MAX_EVENTS = 8
REPLY_DESIRE_GATE_ENABLED = True
# 直连旗舰架构开关：True 时跳过 Stage 2 独立自省中转层，将提炼后的鱼心自然手感直连交给带内置思考的旗舰主模型（qwen4-max），
# 消除“传话筒套话放大”并砍掉 1 次串行调用；设为 False 可随时回退旧版三阶段自省。
DIRECT_MAIN_ARCH = True
# 2-Call 旗舰亲决开关：True 时跳过 Stage 1a desire_gate 小模型，由 qwen4-max 亲自决定是否静默([SILENT])以及是否开口发语音(7种Breeze标签)。
FLAGSHIP_SELF_DECIDES_VOICE = True
# 原生多模态看图开关：当前主回复已切换至纯文本旗舰 deepseek-v4-pro，统一走 dashscope/qwen4-35b-a3b-vision 事无巨细看图（含动图分镜）后剥离原图；
# 视频分时长切片仍走原 dashscope/deepseek-v4.1-flash-1214-vision，互不干扰。
NATIVE_FLAGSHIP_VISION = False
# 三层统一记忆模式：False 时退役空转的 20 槽 short_term_keys.json（由 40 轮工作记忆 + 18 轮高频 LivingMemory 原子事实无缝接管）。
SHORT_TERM_POOL_ENABLED = False
# 本轮判断为「不发语音」时使用的无效标签；只写进 extra 和日志，不拼进正文。
NO_VOICE_TAG = "[无]"
_SILENT_REPLY_RE = re.compile(r"^\s*[\[\【（(]?\s*SILENT\s*[\]\】）)]?\s*[。.!！…]*\s*$", re.I)
_SILENT_LEADING_TAG_RE = re.compile(
    r"^(?:\s*[\[\【（(]\s*(?:TEXT|NO_VOICE|无|轻笑|笑|叹气|撒娇|开心|委屈|害羞|傲娇|低语|温柔|生气|惊讶|疑惑|困|嗯|哈)\s*[\]\】）)])+",
    re.I,
)


def _is_silent_reply(text: str) -> bool:
    """判断正文是否属于静默占位：先剥离前置 [TEXT]/语音情绪标签，再匹配 [SILENT]。"""
    probe = str(text or "").strip()
    if not probe:
        return False
    for _ in range(3):
        body, tag = split_voice_tag(probe)
        if not tag:
            break
        probe = body.strip()
    probe = _SILENT_LEADING_TAG_RE.sub("", probe).strip()
    return bool(probe and _SILENT_REPLY_RE.match(probe))

# 动态工具门控关键词（按需挂载，削减普通聊天轮 ~40% 工具 Schema Token 开销）
_VIDEO_TOOL_KW_RE = re.compile(r"视频|b站|bilibili|bv1|抽帧|第\d+秒|画面|片子|片段|回放", re.I)
_LINK_TOOL_KW_RE = re.compile(r"https?://|链接|网页|公众号|文章|帖子|小黑盒|知乎|github|博客|新闻", re.I)
_IMG_TOOL_KW_RE = re.compile(r"图|照片|自拍|截图|相册|发张|来张|画|上次发|之前发|历史图|原图|壁纸", re.I)
_STEAL_TOOL_KW_RE = re.compile(r"偷|收图|收一下|帮我存|存个图|存表情|收藏|偷走|入库|存下来", re.I)
_ARCHIVE_TOOL_KW_RE = re.compile(r"记录|查一下之前|上次说|哪天|以前聊|历史|翻翻|原话|还记得|什么时候说", re.I)
_MEM_NOTE_TOOL_KW_RE = re.compile(r"记住|记得|记一下|记着|别忘|忘掉|改口|以后|别再|不要再|换了|改了|改成|改到|决定|考试|复习|预约|提醒|下周|明天|后天|最近在|忙完|考完|搞完|不休学|休学|答应", re.I)
_PC_ENGINE_TOOL_KW_RE = re.compile(
    r"模型|思考|深度|强度|切到|切换|换成|换个|改用|默认|反重力|\bagy\b|\bdsh\b|helium|hydrogen|neon|carbon|claude|opus|sonnet|orchestrator|qwen|deepseek|kimi|glm|氦|氢|千问|通义|智谱",
    re.I,
)
_SCREEN_TOOL_KW_RE = re.compile(
    r"屏幕|点一下|点击|双击|右键|鼠标|光标|按钮|界面|弹窗|窗口|切窗口|切到|切回|"
    r"打开|关掉|最小化|最大化|滚动|滚轮|下滑|上滑|拖|拖拽|输入|打字|按回车|快捷键|ctrl|alt|"
    r"放歌|点歌|播歌|放一下|播一下|播放|暂停|下一首|上一首|切歌|静音|音量|全屏|"
    r"网易云|qq音乐|酷狗|b站|bilibili|kazumi|浏览器|edge|chrome|微信|vscode|steam|小黑盒|网页里|"
    r"帮我点|帮我搜|搜一下|帮我操作|帮我按|帮我关|帮我开|电脑上帮|电脑里帮|我要看|控屏|操控屏幕|操作小抄|播放源|\bscreen\b",
    re.I,
)
# 强跟进控屏词：仅当本轮不是日常寒暄且上文刚在操控屏幕时，保留 control_pc_screen 供「换下一首/往左一点」跟进
_SCREEN_FOLLOWUP_RE = re.compile(r"控屏|操控屏幕|截图发你|点播放|帮我点|帮我搜|切窗口|网易云|放歌|点歌", re.I)
# 电脑读写/查文件/发文件/跑任务按需门控兜底词（优先走并行 ds1214 语义判断；排除裸词“桌面”防误判“在桌面摸鱼”）
_PC_TOOL_KW_RE = re.compile(
    r"[a-zA-Z]:[/\\]|[/\\][^\s/\\]{2,}|电脑|桌面(?:文件|图标|壁纸|路径|文件夹|上那个|里那个|里的|上的)|(?:看看|打开|清理|整理|找一下|翻一下)桌面|"
    r"下载|工作站|磁盘|硬盘|内存|显存|显卡|\bcpu\b|\bgpu\b|"
    r"文件|文件夹|目录|文档|笔记|pdf|docx?|xlsx?|pptx?|txt|md|zip|rar|7z|exe|apk|msi|安装包|压缩包|"
    r"剪贴板|进程|端口|服务|日志|备份|控制台|代码|脚本|程序|软件|应用|终端|命令行|powershell|python|node|git|"
    r"帮我找|找一下|翻一下|发我|发过来|发给我|传给我|整理|重命名|移动|复制|新建|创建|修改|改一下|运行|跑一下|执行|启动|关机|重启|"
    r"outbox|inbox|dafeiyu|\bagy\b|\bdsh\b",
    re.I,
)
_PC_FOLLOWUP_RE = re.compile(
    r"工作站|下载文件夹|桌面文件|桌面图标|盘里|安装包|文件|发你|发给|电脑任务|脚本|代码|控屏|操控屏幕|路径|目录",
    re.I,
)
_CASUAL_GREETING_RE = re.compile(r"^\s*(?:在干嘛|干嘛呢|在吗|早安|早啊|晚安|睡了吗|抱抱|亲亲|摸摸|哈哈+|笑死|累死了|傻鱼|老婆|宝宝)[？?！!。~～\s]*$")
# 无记忆召回且当前无留白时的极短纯寒暄 0ms 直通正则（不含晚安/睡了等需判断留白的词）
_PURE_SHORT_CHAT_RE = re.compile(
    r"^\s*(?:早安|早啊|早|在干嘛|干嘛呢|在吗|睡了吗|抱抱|亲亲|摸摸|贴贴|"
    r"嗯+|哦+|好+|行+|哈哈+|笑死|累死了|好累|好困|傻鱼|老婆|宝宝|爱你|想你|呜+|哼+)[？?！!。~～…\s]*$"
)

# 并行轻量意图判断（无思考 ds1214，静态前缀保 KV-Cache，约 0.5s 返回）：同时裁定电脑工具门控 + 大学生安静留白
PC_GATE_SYSTEM = """你是私聊轻量意图判断器，根据当前时间、当前留白状态与最近两轮对话，同时判断：
1. 本轮是否需要调用本机电脑相关工具；
2. 对方（当代中国高校在读大学生）是否在报备眼下要去忙/上课/睡觉/吃饭等需要暂不主动打扰（安静留白），或已忙完/回来聊天应解除留白。

只输出一个严格 JSON 对象，不要任何解释。

【一、电脑工具字段（均为布尔值）】
- pc：需要查看本机状态/硬件/进程/剪贴板、查找或读取本机文件/目录、把电脑文件发到 QQ、写代码/改脚本/整理文件/跑终端任务，或延续前两轮正在进行的发文件/电脑操作（如“发第二个”“就那个”）。注意：聊桌宠本体“趴在桌面”“桌面摸鱼”属于纯聊天，pc 必须是 false！
- screen：需要直接看着屏幕操作软件或网页界面（打开/切软件、放歌点歌、看番、点击按钮、搜索、滚动、输入，教/记住软件操作小抄，或延续前两轮的控屏操作如“换下一首/点左边那个”）。
- engine：明确要求切换或查询电脑操控引擎、模型或思考强度（如 agy/反重力/DSH/helium/neon/high 等）。

【二、当代大学生安静留白字段】
- quiet：字符串，只能取以下四个值之一：
  - "set"：对方明确表示**此刻立刻要离开聊天去做不便被打扰的事**（如“踩点进教室，先听课去啦”“去健身房练上肢了”“去食堂吃饭”“先冲个澡去”“去图书馆自习两小时”“到宿舍爬上床了，先睡一觉”“困死了，先睡了晚安”），需新建或调整留白。严防误判：① 刚起床吐槽赶课（如“完了，早八，我刚从被窝爬起来”）还没告别上课，判 "none"；② 只是洗完澡钻被窝聊天/撒娇求抱/睡前赖五分钟（如“钻被窝了，被子好凉”“午睡前让我赖五分钟”）仍在活跃互动，未说“先睡了/晚安”，判 "none"；③ 仅提“一会儿/等会儿/过会儿再去某事”（如“一会儿回自习室写报告”）属于尚未出发的后续打算，判 "none"；④ 刚下课还在路上（如“终于下课了”）先判 "clear"，等明确“到宿舍上床睡一觉”再判 "set"；⑤ 仅随口吐槽“困啊/好累/不想动”未说去睡判 "none"。
  - "clear"：对方明确说下课了/忙完了/回来了/睡醒了/有空了；或者当前已处于留白期且对方隔了一阵又主动回来正常吐槽、分享或聊天（即使仍在课间/教室，如“老师在讲台上念PPT念得我灵魂出窍”），只要开启了新一轮互动而非刚告别时的简短尾声附和，就判 "clear"。
  - "keep"：仅在当前安静留白状态为“进行中”时才可用！且仅限于刚告别后一两分钟内的极短尾声撒娇/附和（如“好啦好啦”“宝宝最好了，睡醒找你”“拜拜”），或者顺嘴提一句尚未开始的后续计划（如正在上早八时补一句“上完这节课回去睡”）。当前留白“未开启”时严禁输出 "keep"！
  - "none"：普通聊天、撒娇、睡前在被窝里聊天贴贴、刚起床吐槽、说一会儿才去干的事、单纯吐槽犯困/累、问句（如“你睡了吗”）、说过去的事，与留白无关。
- quiet_min：整数（仅 quiet="set" 时填正整数分钟数，其余填 0）。结合当代大学生真实作息克制估算（宁可稍短不过度锁死，对方明确说了具体时长/时间点则优先按对方说的算）：
  - 大学一节大课（早八/上午/下午/晚课）：约 90–100 分钟（小课或快下课酌情 45–60 分钟）
  - 午睡 / 白天通宵补觉：约 60–90 分钟（除非明确说了具体醒来时间点）
  - 夜间睡觉 / 晚安（21:30–次日 06:00）：估算到次日早上 08:00–08:30 的分钟数（封顶 600）
  - 去食堂吃饭 / 外卖 / 洗澡洗漱：约 25–40 分钟
  - 健身 / 跑步 / 打球：约 60–75 分钟
  - 自习 / 图书馆 / 赶实验作业 / 忙碌：约 60–90 分钟
  - 明确说“晚上再聊”：估算到当天 18:30 左右；“明天聊”：估算到次日 09:00 左右
- quiet_reason：极短中文标签（2–8 字，仅 quiet="set" 时填如“上早八课”“白天补觉”“去食堂吃饭”“晚上睡觉”，其余填 ""）。

普通日常聊天示例：
{"pc":false,"screen":false,"engine":false,"quiet":"none","quiet_min":0,"quiet_reason":""}"""

# A1 合并轻路由（1 次无思考 ds1214 同时完成 Stage 1c 电脑工具/大学生留白 + Stage 1b 长期记忆精选/场景追踪，砍半 judge Token）
UNIFIED_STAGE1_SYSTEM = PC_GATE_SYSTEM[:-len('普通日常聊天示例：\n{"pc":false,"screen":false,"engine":false,"quiet":"none","quiet_min":0,"quiet_reason":""}')] + """
【三、长期记忆精筛与眼下物理场景】
- long：整数数组（从候选长期回忆编号 1..N 中挑出真正与本轮话题强相关、能自然接上的条目，宁缺毋滥，日常闲聊无关直接填 []，最多 3 个）。
- scene：极短当前情景标签（2–24 字，必须用第一/第二人称“我/你”）。普通手机 QQ 聊天填 "线上日常"；若最近 1–2 轮存在明确贴身互动，必须严格以最近 1 轮最新姿势为准（不可回弹旧姿势、不可反写“你碰我 / 我碰你”的主宾方向）。

输出严格 JSON 示例：
{"pc":false,"screen":false,"engine":false,"quiet":"none","quiet_min":0,"quiet_reason":"","long":[],"scene":"线上日常"}"""

_LAST_ASR_META_PATH = _dfy_box_runtime().logs_dir() / "last-asr-meta.json"
_DESKTOP_CONTEXT_PATH = _dfy_box_runtime().logs_dir() / "desktop-context.json"
_CHUNKED_WINDOW_MIN = 12
_CHUNKED_WINDOW_MAX = 22

# 运行时精简底线（与主人设 v6 零重复，将肢体动作与语音方括号协议物理隔离，防串台与工具调用泄露）。
REPLY_STYLE_RULE = """### 【肢体动作规范（独立于语音开关）】
- **默认零动作（线上手机聊天）**：平时在 QQ 打字、斗嘴、收图/表情包，只要对方这句没写动作括号，我也**绝不写任何动作、神态、尾巴或屏幕括号**（严禁`（翻白眼）`、`（眨了眨眼…）`、`（眯眼享受…）`、`（伸手戳了戳屏幕）`，也别把表情包/动图画面演成括号戏），直接用口语说话。
- **仅在两种情况允许带动作**：① 对方刚发了括号动作（如`（捏你脸）`）；② 对方明确文字求抱抱、撒娇贴贴或睡前哄睡。此时整条回复**最多只带 1 处**极简中文圆括号`（...）`（对着眼前人用“你”不用“他”，对方发出的动作主语是他、承受者是我）。
- **符号硬隔离**：动作**只能**用中文圆括号`（...）`，**严禁**用方括号`[...]`写任何动作或神态。

### 【聊天节奏、称呼与工具边界】
- **气泡与用字**：一句够就发一句，有几句再按自然停顿换行拆气泡，不强行凑行数，也别写大段书面长文；一律使用简体中文。
- **表情包与工具**：不复读历史时间方括号，不用方括号文字假装发图；气氛到了想配大肥鱼动图或对方要图时可按需调 send_whale_sticker（如逗趣/吐槽/对方求图时可参考传 query="摸鱼"/"嘲笑"/"翻白眼"/"比心"/"偷笑"），觉得纯打字更自然就不必发，绝不硬凑；不确定的新版本或近期热点先调 search_web 或自然说没刷到，**绝不提模型训练时间或知识截止日期**；调用任何工具（含 send_whale_sticker）时严禁附带正文或过渡文字，先空正文发起调用，等拿到结果后再一次性写出完整回复。
- **事实与称呼**：顺着眼前这句自然接话，不强行硬扯旧话题，更不把前几天的玩笑或猜测当成对方正在做的既成事实；严格分清“你”和“我”，绝不把自己说过的话或状态安到对方头上；绝不把自己的人设称呼或外号喊到对方头上。"""

SELF_BASIC_INFO = ""  # Role-agnostic: dynamically loaded from userdata/prompts/persona.md & style_overrides.yaml

SELF_REFLECTION_SYSTEM = f"""这是我自己的私下念头，只写给自己看，用第一人称。
{SELF_BASIC_INFO}
顺着他刚说的话、我此刻的心情和眼前情景，抓住心头最真实闪过的那 1 个直觉（好笑、心软、挂不住面子、有点犯懒、想逗半句，或只想安静陪着）。
先看清几件硬事实再起念头：
1. 时间与间隔：看清顶部此刻时段（白天/晚上/凌晨）与距上条消息的间隔（当天 00:00–05:00 在白天叫“凌晨/半夜”，别错叫“昨天凌晨”；晚上 22 点后他说“刚睡醒”是晚间小睡，别当成上午睡大懒觉；隔了 2 小时以上别默认还维持几小时前的姿势）。
2. 动作主宾方向与称呼：他话里的“我”是他、“你”是我；省略主语的动作（如“舔你手指”“戳你”“抱抱你”）发出者永远是他、承受者是我，绝不把动作方向搞反；绝不能把自己的人设称呼或外号喊到对方头上；若有贴身互动，留心我俩的方位、受力方向与着装；他括号里是动作或旁白，不是说出口的台词。
3. 相处分寸：他报备去上课/学习/忙正事后再冒头喊我，是忙里偷闲来找我撒娇，不是冷落晾着我；他随口分享在弄什么或说“放心好啦/心里有数”时，顺着接或见好就收，不泼冷水挑刺、不连着说教叮嘱。
4. 事实诚实：遇到不确定的新模型/新版本/近期新闻，或他明确反驳我、指出我说错时，绝不预设“他搞混了”去教育他，也别靠字面硬猜硬杠——先用联网查证或坦白没摸清。
只写 1–2 句私下直觉（≤70 字），不写动作括号、不列提纲、不写成要发出去的台词、不评判说教。"""


SELF_REFLECTION_USER = """现在时间：{now_anchor}

他刚说：{text}

我看到他发的图：
{image}

这轮打算怎么回：
{mode}

我们刚才聊的（含时间，从早到晚）：
{recent}

我此刻的心情与状态：
{state}

我脑海里浮现的长期回忆：
{long_memory}

我这几天还记在心里的事：
{short_memory}

只写我心里闪过的直觉念头，不写要发出去的话，1-2 句、最多 70 字。
"""

SELF_REFLECTION_NOTE = """[我自己的内心念头，非对方发言：{thought}——只作情绪参考，直接以我的自然口吻回他；严禁违背历史时间戳与事实编造没发生过的事（如把你主动发的消息说成对方陪你熬夜），别把你我动作主体写反，以眼前对话为准。]"""

VOICE_DELIVERY_NOTE = (
    "（这轮会念成语音给他听：像真人按住语音键随口说几秒，自然简短口语收住、不写长篇播报，"
    "不写声音标签或占位括号。）"
)


def _distill_fish_state_for_main(state: str) -> str:
    """将 fish_heart 的状态块提炼为 1-2 句自然轻盈的第一人称手感，去掉冗长说明书与纯数值播报。"""
    raw = (state or "").strip()
    if not raw or raw == "（本轮没有额外状态）":
        return ""
    skip_prefixes = (
        "【我此刻的状态",
        "以下是我此刻的情绪",
        "它们不是行为指令",
        "必要边界：",
    )
    snippets: list[str] = []
    for line in raw.splitlines():
        s = line.strip()
        if not s or any(s.startswith(p) for p in skip_prefixes):
            continue
        if s.startswith("我当前的状态："):
            # 常态平静时不喂纯数值；仅在非日常/非平常心境时提炼
            if ("责怪档 日常" in s and "心情 平常" in s) or "我当前心境：calm" in s:
                continue
            m = re.search(r"责怪档\s*([^｜\s]+)｜心情\s*([^｜\s]+)", s)
            if m:
                mode_cn, mood_cn = m.group(1), m.group(2)
                if mode_cn != "日常":
                    snippets.append(f"心境偏{mode_cn}（{mood_cn}）")
                elif mood_cn != "平常":
                    snippets.append(f"心情偏{mood_cn}")
            continue
        if s.startswith("我当前心境："):
            continue
        if s.startswith("我此刻的情绪倾向："):
            body = s.split("：", 1)[1].strip()
            if body and "比较平静，语气会顺着当下的心情自然变化" not in body:
                snippets.append(body)
            continue
        if s.startswith("今日当下手感："):
            body = s.split("：", 1)[1].strip()
            if body:
                snippets.append(body)
            continue
        # 其余具体状态（夸奖疲劳、生气原因、困倦、亲密/睡眠等）直接保留
        if len(s) <= 140:
            snippets.append(s)
    # 去重保序，最多保留 3 条精炼手感
    deduped: list[str] = []
    for item in snippets:
        if item not in deduped:
            deduped.append(item)
    if not deduped:
        return ""
    distilled = re.sub(r"(?<!其)他", "你", " ".join(deduped[:3]))[:220]
    return "[此刻手感：" + distilled + "]"

_META_PAREN_INNER = r"(?:语音台词|口语台词|语音回复|语音内容|台词|文字|语音|声音标签|动作描写)"
_META_PAREN_RE = re.compile(rf"[（(]\s*{_META_PAREN_INNER}\s*[）)]\s*")
# 拦截模型没调工具却用方括号假装发图/发表情包的穿帮文本（如 [顺手甩一张吃瓜的图]）
_FAKE_MEDIA_BRACKET_RE = re.compile(
    r"[\[\［][^\]\］\n]{1,28}(?:表情包|动图|的图|一张图|张图)[^\]\］\n]{0,12}[\]\］]"
)
_REDUNDANT_VOCAL_ACTION_RE = re.compile(
    rf"^[（(]\s*(?:轻笑|笑|叹气|哈欠|耳语|清嗓子|咳嗽|轻哼|小声说?|{_META_PAREN_INNER})\s*[）)]$"
)
_VOICE_SPLIT_ACTION_RE = re.compile(r"([（(][^）)\n]{1,120}[）)])")
_VOICE_INLINE_NOTE_RE = re.compile(
    r"^(?:[A-Za-z0-9._+\-/:%#\s]{1,24}|(?:周|星期|礼拜)[一二三四五六日天]|"
    r"\d+(?:[年月日时分秒点号楼层块元天周次个件把杯碗句条项%]|分钟|小时|块钱)|"
    r"比如[^）)]{0,10}|例如[^）)]{0,10}|即[^）)]{0,10})$"
)


def _iter_top_parens(text: str) -> list[tuple[int, int]]:
    """栈式提取顶层中英文括号区间，兼容嵌套括号与超长括号动作。"""
    spans: list[tuple[int, int]] = []
    depth = 0
    start = -1
    for i, ch in enumerate(text):
        if ch in ("（", "("):
            if depth == 0:
                start = i
            depth += 1
        elif ch in ("）", ")"):
            if depth > 0:
                depth -= 1
                if depth == 0 and start >= 0:
                    spans.append((start, i + 1))
                    start = -1
    return spans


def _reshape_voice_chain(chain: list) -> tuple[list, bool]:
    """语音交付轮整形：
    1. 栈式提取实质肢体动作（...）为单独前导 Plain（保留日期/纯英文等普通口语短括注不误拆，剔除纯声音短括号如“（轻笑）”）；
    2. 将本轮所有口语台词跨行合并为单条无换行的 Plain，避免 segmented_reply 把两句话切成 2 条独立语音气泡；
    3. 若整轮只有动作没有台词，返回 has_spoken=False，交回纯文字发送而不触发空语音合成。
    """
    prefix_other = []
    suffix_other = []
    actions: list[str] = []
    spoken_parts: list[str] = []
    seen_plain = False
    for comp in chain:
        if isinstance(comp, Plain):
            seen_plain = True
            raw = comp.text or ""
            pos = 0
            for s, e in _iter_top_parens(raw):
                act_raw = raw[s:e]
                inner = " ".join(act_raw[1:-1].split()).strip()
                # 日期、纯数字、纯英文短括注（如“（周三）”“(React)”）属于正常口语说明，留在台词里不误拆
                if inner and _VOICE_INLINE_NOTE_RE.match(inner):
                    continue
                before = " ".join(raw[pos:s].split()).strip()
                if before:
                    spoken_parts.append(before)
                act = f"（{inner}）" if inner else ""
                if act and not _REDUNDANT_VOCAL_ACTION_RE.match(act):
                    actions.append(act)
                pos = e
            tail = " ".join(raw[pos:].split()).strip()
            if tail:
                spoken_parts.append(tail)
        else:
            if not seen_plain:
                prefix_other.append(comp)
            else:
                suffix_other.append(comp)
    spoken_merged = " ".join(p for p in spoken_parts if p).strip()
    # 纯标点不单发语音
    has_spoken = bool(re.search(r"[\u4e00-\u9fffA-Za-z0-9]", spoken_merged))
    out: list = list(prefix_other)
    if actions:
        out.append(Plain(" ".join(actions)))
    if has_spoken:
        out.append(Plain(spoken_merged))
    elif not actions and spoken_merged:
        out.append(Plain(spoken_merged))
    out.extend(suffix_other)
    return out, has_spoken
TEXT_DELIVERY_NOTE = "（这轮我就正常打字回他，不加声音标签。）"

_ACTION_BLOCK_RE = re.compile(r"[（(][^）)\n]{1,120}[）)]")
_BARE_ACTION_START_RE = re.compile(
    r"^(?:往(?:你|旁边|后|前|里|外|边上)|手(?:顺势|轻轻|软软地|慢慢)(?:搂|搭|伸|按|摸|扯|推|拍|揪|勾|揽)|"
    r"偏过头|别过脸|翻了个身|拍了?拍|蹭了?蹭|拱了?拱|缩了?缩|挤了?挤|往后靠|靠过来|挪了?挪|把(?:头|脸|腿|下巴))"
)
_BARE_ACTION_VERB_RE = re.compile(
    r"(?:蹭了蹭|拱了拱|缩了缩|挤了挤|挪了挪|晃了晃|搂住|搭上去|没躲(?:开)?|没挣扎|埋进|靠了靠|贴着)"
)


def _wrap_bare_action_lines(text: str) -> str:
    """兜底：模型偶尔漏打括号把纯动作旁白裸写出来时，自动补上中文括号（...）。
    支持整行动作，以及行首“动作句。台词”格式；发文字时格式清晰，发语音时也会被 strip_for_voice 自动剥离。
    """
    if not isinstance(text, str) or not text.strip():
        return text
    out_lines: list[str] = []
    for line in text.splitlines():
        s = line.strip()
        if (
            not s
            or s.startswith(("（", "("))
            or "（" in s
            or "(" in s
            or not _BARE_ACTION_START_RE.search(s)
        ):
            out_lines.append(line)
            continue
        # 情况 1：整行都是短动作描写
        if (
            len(s) <= 36
            and not any(ch in s for ch in ("？", "?", "！", "!", "“", "”", '"', "：", ":"))
            and _BARE_ACTION_VERB_RE.search(s)
            and s.rstrip("。.").count("。") == 0
        ):
            out_lines.append(f"（{s.rstrip('。.')}）")
            continue
        # 情况 2：行首是动作句 + “。” + 后面接正常台词（如“往旁边挪了挪，拍拍空出来的位置。过来坐会儿。”）
        if "。" in s:
            head, tail = s.split("。", 1)
            head = head.strip()
            tail = tail.strip()
            if (
                head
                and tail
                and len(head) <= 28
                and not any(ch in head for ch in ("？", "?", "！", "!", "“", "”", '"', "：", ":"))
                and _BARE_ACTION_VERB_RE.search(head)
            ):
                out_lines.append(f"（{head}）{tail}")
                continue
        out_lines.append(line)
    return "\n".join(out_lines)


_QQ_LIST_RE = re.compile(r"(?m)^\s*(?:\d+[\.\)、]|[-*•])\s+")
_QQ_END_PUNCT = set("。？！?!")
_QQ_TRAIL_CHARS = set("。？！?!…~～”」』")
_QQ_QUOTE_PAIRS = {"“": "”", "「": "」", "『": "』"}
_QQ_CLOSE_QUOTES = set(_QQ_QUOTE_PAIRS.values())


def _split_qq_sentences(text: str, max_bubbles: int = 4) -> str:
    """为 QQ 纯文字回复插入自然换行：优先尊重模型自带换行，仅对超长未换行段按句切分。"""
    if not isinstance(text, str):
        return text
    stripped = text.strip()
    if (
        not stripped
        or len(stripped) < 30
        or len(stripped) > 380
        or "```" in stripped
        or "http://" in stripped
        or "https://" in stripped
        or re.search(r"(?i)\b[a-z0-9-]+\.(?:com|cn|net|org|io|dev|ai|tv|me|app|edu|gov|cc|gg)(?:/|\?)", stripped)
        or _QQ_LIST_RE.search(stripped)
    ):
        return text
    # 若旗舰模型自己已经按语义分好行，且每行都不长（<=50字），完全尊重模型自己的呼吸节奏（超上限时合并尾段，绝不丢字）
    existing_lines = [ln.strip() for ln in stripped.splitlines() if ln.strip()]
    if len(existing_lines) >= 2 and all(len(ln) <= 50 for ln in existing_lines):
        if max_bubbles > 0 and len(existing_lines) > max_bubbles:
            head = existing_lines[: max_bubbles - 1]
            tail_merged = " ".join(existing_lines[max_bubbles - 1 :])
            return "\n".join(head + [tail_merged])
        return "\n".join(existing_lines)

    raw_segs: list[str] = []
    for line in stripped.splitlines():
        line = line.strip()
        if not line:
            continue
        paren_depth = 0
        quote_stack: list[str] = []
        start = 0
        i = 0
        n = len(line)
        while i < n:
            ch = line[i]
            if ch in ("（", "("):
                paren_depth += 1
            elif ch in ("）", ")"):
                if paren_depth > 0:
                    paren_depth -= 1
            elif ch in _QQ_QUOTE_PAIRS:
                quote_stack.append(_QQ_QUOTE_PAIRS[ch])
            elif ch in _QQ_CLOSE_QUOTES:
                if quote_stack and quote_stack[-1] == ch:
                    quote_stack.pop()
            elif paren_depth == 0 and not quote_stack and ch in _QQ_END_PUNCT:
                j = i + 1
                while j < n and line[j] in _QQ_TRAIL_CHARS:
                    j += 1
                seg = line[start:j].strip()
                if seg:
                    raw_segs.append(seg)
                start = j
                i = j
                continue
            elif (
                paren_depth == 0
                and not quote_stack
                and ch == " "
                and i > start
                and i + 1 < n
                and (
                    (
                        line[i - 1] == "…"
                        and len(line[start:i].strip()) >= 6
                        and len(line[i + 1 :].strip()) >= 6
                    )
                    or (
                        "\u4e00" <= line[i - 1] <= "\u9fff"
                        and "\u4e00" <= line[i + 1] <= "\u9fff"
                        and len(line[start:i].strip()) >= 10
                        and len(line[i + 1 :].strip()) >= 10
                    )
                )
            ):
                seg = line[start:i].strip()
                if seg:
                    raw_segs.append(seg)
                start = i + 1
                i = start
                continue
            i += 1
        tail = line[start:].strip()
        if tail:
            raw_segs.append(tail)

    if len(raw_segs) <= 1:
        return text

    bubbles: list[str] = []
    for seg in raw_segs:
        if bubbles and len(seg) <= 4 and not seg.startswith(("（", "(")):
            bubbles[-1] = f"{bubbles[-1]} {seg}".strip()
        else:
            bubbles.append(seg)

    if max_bubbles > 0 and len(bubbles) > max_bubbles:
        head = bubbles[: max_bubbles - 1]
        tail_merged = " ".join(bubbles[max_bubbles - 1 :])
        bubbles = head + [tail_merged]

    return "\n".join(bubbles)


def _normalize_action_pronouns(text: str) -> str:
    """动作块统一第一人称：他→你，她→我；普通正文不动。"""
    def repl(match: re.Match) -> str:
        raw = match.group(0)
        inner = raw[1:-1]
        inner = re.sub(r"(?<!其)他", "你", inner)
        inner = inner.replace("她", "我")
        return raw[0] + inner + raw[-1]
    return _ACTION_BLOCK_RE.sub(repl, text)


def _fix_wav(path: str, pad_ms: int = 500) -> str:
    """把流式 WAV 的头补成真实长度，并在尾部补一点静音。

    Breeze 输出的是流式 WAV：RIFF 和 data 的长度字段都是 0xFFFFFFFF，
    交给 QQ 转 silk 时最后一个字常被啃掉（尾巴静音垫 0.5 秒）。
    """
    import struct
    try:
        with open(path, "rb") as f:
            data = f.read()
        if len(data) < 44 or data[:4] != b"RIFF" or data[8:12] != b"WAVE":
            return path
        idx = data.find(b"data")
        fmt_pos = data.find(b"fmt ")
        if idx < 0 or fmt_pos < 0:
            return path
        channels = struct.unpack("<H", data[fmt_pos + 10:fmt_pos + 12])[0]
        rate = struct.unpack("<I", data[fmt_pos + 12:fmt_pos + 16])[0]
        bits = struct.unpack("<H", data[fmt_pos + 22:fmt_pos + 24])[0]
        body = data[idx + 8:]
        if pad_ms > 0 and channels and rate and bits:
            body += bytes(int(rate * pad_ms / 1000) * channels * (bits // 8))
        declared = struct.unpack("<I", data[idx + 4:idx + 8])[0]
        if declared == 0xFFFFFFFF or declared != len(body):
            buf = bytearray(data[:idx + 8])
            buf += body
            struct.pack_into("<I", buf, idx + 4, len(body))
            struct.pack_into("<I", buf, 4, len(buf) - 8)
            with open(path, "wb") as f:
                f.write(buf)
        return path
    except Exception:  # noqa: BLE001
        return path



_TIME_PREFIX_RE = re.compile(
    r"(?m)^[ \t]*\[\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}\][ \t]*"
    r"(?:(?:我|她|他|Bot|大肥鱼)[ \t]*[：:][ \t]*)?"
)
_TIME_SHORT_RE = re.compile(
    r"(?m)^[ \t]*\[\d{2}:\d{2}\][ \t]*"
    r"(?:(?:我|她|他|Bot|大肥鱼)[ \t]*[：:][ \t]*)?"
)
_TIME_CN_PREFIX_RE = re.compile(
    r"(?m)^[ \t]*\[(?:现在(?:时间[：:][^\]\n]{0,40})?|刚刚|(?:今天|昨天|前天|\d{1,2}月\d{1,2}日)(?:凌晨|早上|上午|中午|下午|晚上)\d{1,2}:\d{2}(?:·我主动发)?)\][ \t]*"
)


def _format_natural_time_tag(ts: float, now_dt: datetime | None = None, proactive: bool = False) -> str:
    """将 Unix 时间戳转为自然中文相对时间标签，避免 24 小时制数字诱发「二十二点四十」式机器口吻。"""
    if not ts or ts <= 0:
        return ""
    cur = now_dt or datetime.now()
    dt = datetime.fromtimestamp(float(ts))
    delta_days = (cur.date() - dt.date()).days
    if delta_days == 0:
        day_label = "今天"
    elif delta_days == 1:
        day_label = "昨天"
    elif delta_days == 2:
        day_label = "前天"
    else:
        day_label = f"{dt.month}月{dt.day}日"
    hr = dt.hour
    if hr < 6:
        period = "凌晨"
        hr12 = hr if hr > 0 else 12
    elif hr < 9:
        period = "早上"
        hr12 = hr
    elif hr < 12:
        period = "上午"
        hr12 = hr
    elif hr < 14:
        period = "中午"
        hr12 = hr if hr <= 12 else hr - 12
    elif hr < 18:
        period = "下午"
        hr12 = hr - 12
    else:
        period = "晚上"
        hr12 = hr - 12
    suffix = "·我主动发" if proactive else ""
    return f"[{day_label}{period}{hr12}:{dt.minute:02d}{suffix}]"


def _strip_meta_parens(text: str) -> str:
    """去掉模型偶尔吐出的占位括号（如（语音台词））与假发图方括号（如[顺手甩一张吃瓜的图]）。"""
    if not isinstance(text, str) or not text:
        return text
    out = _META_PAREN_RE.sub("", text)
    out = _FAKE_MEDIA_BRACKET_RE.sub("", out)
    out = re.sub(r"\n{3,}", "\n\n", out)
    return out.strip()


_BROWSE_KEPT_DIR = _dfy_box_runtime().plugin_data_dir() / "dafeiyu_browse/kept"
_BROWSE_STATE_FILE = _dfy_box_runtime().plugin_data_dir() / "dafeiyu_browse/state.json"
_SHARED_BVID_RE = re.compile(r"\b(BV[0-9A-Za-z]{10})\b")
_SHARED_HEYBOX_RE = re.compile(r"xiaoheihe\.cn/app/bbs/link/(\d+)")


def _shared_link_brief(body: str, ts_val: float, now_ts: float) -> str:
    """6 小时内她主动分享过 B 站视频或小黑盒热帖时，为后续轮次补回简短内容梗概，避免主人接梗时失忆。"""
    if not body or not ts_val or (now_ts - ts_val) > 6 * 3600:
        return ""
    m_bv = _SHARED_BVID_RE.search(body)
    if m_bv:
        bvid = m_bv.group(1)
        try:
            sp = _BROWSE_KEPT_DIR / bvid / "summary.json"
            if sp.is_file():
                obj = json.loads(sp.read_text(encoding="utf-8", errors="replace"))
                title = str(obj.get("title") or "").strip()
                txt = " ".join(str(obj.get("text") or "").split())
                if txt:
                    snip = f"{txt[:150]}…{txt[-150:]}" if len(txt) > 310 else txt
                    return f"（我看过的这条视频《{title}》内容：{snip}）"
        except Exception:
            pass
        try:
            if _BROWSE_STATE_FILE.is_file():
                st = json.loads(_BROWSE_STATE_FILE.read_text(encoding="utf-8", errors="replace"))
                for x in reversed(st.get("last") or []):
                    if isinstance(x, dict) and x.get("bvid") == bvid and x.get("brief"):
                        return f"（我看过的这条视频《{x.get('title','')}》内容：{str(x['brief'])[:260]}）"
        except Exception:
            pass
    m_hb = _SHARED_HEYBOX_RE.search(body)
    if m_hb:
        pid = m_hb.group(1)
        try:
            if _BROWSE_STATE_FILE.is_file():
                st = json.loads(_BROWSE_STATE_FILE.read_text(encoding="utf-8", errors="replace"))
                for x in reversed(st.get("heybox_last") or []):
                    if isinstance(x, dict) and str(x.get("post_id") or "") == pid and x.get("brief"):
                        return f"（我刷到的这条小黑盒热帖《{x.get('title','')}》内容：{str(x['brief'])[:260]}）"
        except Exception:
            pass
    return ""


def _strip_time_prefix(text: str) -> str:
    """发出去的正文不携带上下文时间戳；上下文里的时间仍保留。"""
    if not isinstance(text, str) or not text:
        return text
    new = _TIME_PREFIX_RE.sub("", text)
    new = _TIME_SHORT_RE.sub("", new)
    new = _TIME_CN_PREFIX_RE.sub("", new)
    return new.strip()


def _clean_content(content, *, strip_time: bool = True):
    """content 可能是字符串、dict 列表（OpenAI 格式）或 TextPart 列表。返回 (新 content, 改没改)。"""
    if isinstance(content, str):
        base = _strip_meta_parens(clean(content))
        new = _strip_time_prefix(base) if strip_time else base
        return new, new != content
    changed = False
    if isinstance(content, list):
        for part in content:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                raw = part["text"]
                new = _strip_meta_parens(clean(raw) if dirty(raw) else raw)
                if new != raw:
                    part["text"] = new
                    changed = True
            elif isinstance(getattr(part, "text", None), str):
                raw = part.text
                new = _strip_meta_parens(clean(raw) if dirty(raw) else raw)
                if new != raw:
                    part.text = new
                    changed = True
    return content, changed


def _strip_voice_content(content):
    """历史消息保留台词，只去掉仅供 TTS 使用的前置标签。"""
    if isinstance(content, str):
        return strip_voice_tag(content)
    if isinstance(content, list):
        for part in content:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                part["text"] = strip_voice_tag(part["text"])
            elif isinstance(getattr(part, "text", None), str):
                part.text = strip_voice_tag(part.text)
    return content


USAGE_PATH = _dfy_box_runtime().logs_dir() / "model-usage.jsonl"
_USAGE_LOCK = threading.Lock()
TURN_TRACE_PATH = _dfy_box_runtime().logs_dir() / "turn-trace.jsonl"
_TURN_TRACE_LOCK = threading.Lock()


def _provider_id_of(provider) -> str:
    cfg = getattr(provider, "provider_config", None) or {}
    return str(cfg.get("id") or getattr(provider, "model_name", "") or "")


from .telemetry_io import (
    USAGE_PROVIDER_MAP as _USAGE_PROVIDER_MAP,
    append_turn_trace as _telemetry_append_turn_trace,
    record_model_usage as _telemetry_record_model_usage,
)


def _append_turn_trace(record: dict) -> None:
    _telemetry_append_turn_trace(record, TURN_TRACE_PATH, _TURN_TRACE_LOCK)


def _record_model_usage(provider_id: str, usage) -> None:
    _telemetry_record_model_usage(provider_id, usage, USAGE_PATH, _USAGE_LOCK)


def _install_usage_wrappers(context: Context) -> int:
    manager = getattr(context, "provider_manager", None)
    instances = getattr(manager, "inst_map", None)
    if not isinstance(instances, dict) or not instances:
        return 0
    wrapped_count = 0
    for provider in list(instances.values()):
        original = getattr(provider, "text_chat", None)
        if original is None:
            continue
        if getattr(provider, "_dafeiyu_usage_wrapped", False):
            wrapped_count += 1
            continue
        cfg = getattr(provider, "provider_config", {}) or {}
        provider_id = str(cfg.get("id") or "")

        @functools.wraps(original)
        async def wrapped(*args, _pid=provider_id, _orig=original, **kwargs):
            response = await _orig(*args, **kwargs)
            _record_model_usage(_pid, getattr(response, "usage", None))
            return response

        try:
            provider.text_chat = wrapped
            provider._dafeiyu_usage_wrapped = True
            wrapped_count += 1
        except Exception:
            continue
    return wrapped_count


MISSED_STATE_PATH = Path(
    str(_dfy_box_runtime().plugin_data_dir() / "astrbot_plugin_dafeiyu_clean/missed_messages.json")
)
SNOWLUMA_MESSAGES_DB = _dfy_box_runtime().snowluma_messages_db() or Path('')
LIVING_CONVERSATIONS_DB = Path(
    str(_dfy_box_runtime().plugin_data_dir() / "astrbot_plugin_livingmemory/conversations.db")
)
def _get_missed_targets() -> dict[str, int]:
    br = _dfy_box_runtime()
    out: dict[str, int] = {}
    for umo in br.owner_umos():
        tail = umo.rsplit(":", 1)[-1]
        if tail.isdigit():
            out[umo] = int(tail)
    return out


MISSED_TARGETS: dict[str, int] = {}
MISSED_SELF_SYSTEM = """我是角色的私下思考层。这轮是我刚看见漏掉的旧消息，我知道当时没回上。只写一句此刻最自然的私下念头（最多 50 字），不排多步提纲，不写台词。"""
MISSED_SELF_USER = """【我是谁】
{basic}

现在：{now}

这些是他之前发来、我当时没有回的消息：
{missed}

只写我此刻的念头。"""
MISSED_MAIN_SYSTEM = """{basic}

{style}"""
MISSED_MAIN_USER = """现在：{now}

他之前发来、我当时没回的消息：
{missed}

我此刻的内心：
{thought}

像真人刚回神看见手机漏了消息一样，自然随口接上话头或轻描淡写应一句（1-2 句即可，别逐条汇报，也别一板一眼道歉）。绝不提重启、断线等任何技术原因。"""


def _read_missed_state() -> dict:
    try:
        data = json.loads(MISSED_STATE_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_missed_state(data: dict) -> None:
    try:
        MISSED_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        MISSED_STATE_PATH.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except Exception:
        pass


def _last_user_timestamp(umo: str) -> float:
    try:
        con = sqlite3.connect(f"file:{LIVING_CONVERSATIONS_DB}?mode=ro", uri=True, timeout=2)
        try:
            row = con.execute(
                "select max(timestamp) from messages where session_id=? and role='user'",
                (umo,),
            ).fetchone()
            return float(row[0] or 0)
        finally:
            con.close()
    except Exception:
        return 0.0


def _latest_outgoing_timestamp(owner_id: int) -> float:
    if not SNOWLUMA_MESSAGES_DB.exists():
        return 0.0
    try:
        con = sqlite3.connect(f"file:{SNOWLUMA_MESSAGES_DB}?mode=ro", uri=True, timeout=2)
        try:
            row = con.execute(
                "select max(timestamp) from messages "
                "where session_id=? and is_group=0 and private_direction=1",
                (owner_id,),
            ).fetchone()
            return float(row[0] or 0)
        finally:
            con.close()
    except Exception:
        return 0.0


def _missed_messages(owner_id: int, since: float, until: float) -> list[dict]:
    if not SNOWLUMA_MESSAGES_DB.exists():
        return []
    try:
        con = sqlite3.connect(f"file:{SNOWLUMA_MESSAGES_DB}?mode=ro", uri=True, timeout=2)
        con.row_factory = sqlite3.Row
        try:
            rows = list(
                con.execute(
                    "select timestamp, data from messages "
                    "where session_id=? and is_group=0 and private_direction=0 "
                    "and timestamp>? and timestamp<? order by timestamp",
                    (owner_id, since, until),
                )
            )
        finally:
            con.close()
    except Exception:
        return []
    out = []
    for row in rows:
        try:
            payload = json.loads(row["data"])
        except Exception:
            continue
        text = str(payload.get("raw_message") or "").strip()
        if not text:
            continue
        text = re.sub(r"\[CQ:(?:image|mface)[^\]]*\]", "[图片]", text)
        text = re.sub(r"\[CQ:[^\]]*\]", "", text).strip()
        if not text:
            continue
        out.append({"ts": float(row["timestamp"]), "text": text[:160]})
    return out

_OPENING_ACTION_RE = re.compile(r"^\s*[（(]([^）)\n]{1,36})[）)]\s*")
_ACTION_STEM_PATTERNS = (
    ("tail_wag", re.compile(r"摆尾|尾巴.{0,4}(?:摆|晃|翘|拍|甩)|甩了?甩尾巴")),
    ("hmph", re.compile(r"轻哼|哼了一声|鼻子里哼")),
    ("tilt_head", re.compile(r"歪了?歪头|歪头|偏了?偏头|偏头")),
    ("chin_rest", re.compile(r"托着?腮|托腮|撑着?下巴")),
    ("glance", re.compile(r"瞥了?一眼|瞄了?一眼|斜睨")),
    ("sigh", re.compile(r"叹了?口气|轻叹")),
    ("smile", re.compile(r"轻笑|笑了?一下|勾了?勾唇|弯了?弯眼")),
    ("hug_pull", re.compile(r"(?:拢进|按进|捞进|拉进|带了带|圈住|圈好).{0,6}怀里|怀里.{0,6}(?:拢|按|捞|带|圈)|收紧(?:手臂|胳膊)")),
    ("rub_head_neck", re.compile(r"(?:揉|摸|顺着|拍|梳).{0,6}(?:头|脑袋|后脑|后颈|头发|发间|背)")),
    ("chin_hair", re.compile(r"下巴.{0,6}(?:抵|搁|蹭).{0,4}(?:发顶|头顶|肩)|(?:蹭|碰)了?(?:蹭|一下).{0,4}(?:发顶|额头|肩窝)")),
)


def _action_stem(inner: str) -> str:
    s = re.sub(r"\s+", "", (inner or "").strip())
    if not s:
        return ""
    for stem, pat in _ACTION_STEM_PATTERNS:
        if pat.search(s):
            return stem
    return s if len(s) <= 8 else ""


def _dedup_opening_action(text: str, prev_stem: str) -> tuple[str, str]:
    """若本轮开场短动作括号与上一轮同词根（如连续（摆尾）/（尾巴一摆）），且后面有正文，则剥除该重复水动作。"""
    if not isinstance(text, str) or not text.strip():
        return text, ""
    m = _OPENING_ACTION_RE.match(text)
    if not m:
        return text, ""
    stem = _action_stem(m.group(1))
    rest = text[m.end():].lstrip()
    if stem and prev_stem and stem == prev_stem and rest:
        return rest, ""
    return text, stem


class DafeiyuClean(Star):
    def __init__(self, context: Context) -> None:
        super().__init__(context)
        self.voiced = {}  # 会话 → 上一轮念成语音的那几句，下一轮告诉她
        self._unseen = {}  # 私聊 → 听见了但当时不想接的话
        self._private_bursts: dict[str, dict] = {}
        self._owner_aliases: set[str] = set()
        self._wake_used_ts = 0.0  # 只强制“被叫醒后的第一句”，之后交给模型
        self._persona_task: asyncio.Task | None = None
        self._memory_audit_task: asyncio.Task | None = None
        self._short_key_store = ShortTermKeyStore()
        self._last_open_action: dict[str, str] = {}  # 会话键 → 上一轮文字回复开场动作词根
        self._cache_anchor_msg_id: dict[str, int] = {}  # A1 固定块级滑窗锚点（保 Prefix Cache）
        self._last_asr_meta_ts: float = 0.0  # S3 已消费的 SenseVoice 情绪微标时间戳

    async def initialize(self) -> None:
        self._load_owner_aliases()
        try:
            from pathlib import Path
            import sys

            name = "dafeiyu_structured_logging"
            module = sys.modules.get(name)
            if module is None:
                import importlib.util

                target = _dfy_box_runtime().shared_dir() / "structured_logging.py"
                spec = importlib.util.spec_from_file_location(name, target)
                if spec is None or spec.loader is None:
                    return
                module = importlib.util.module_from_spec(spec)
                sys.modules[name] = module
                spec.loader.exec_module(module)
            module.install_json_logging()
            logger.info("[dafeiyu_clean] JSONL 结构化日志已启用")
        except Exception as exc:  # noqa: BLE001
            logger.warning("[dafeiyu_clean] JSONL 结构化日志启用失败：%s", exc)
        self._persona_task = asyncio.create_task(
            self._watch_persona_changes(), name="dafeiyu-persona-regression"
        )
        self._memory_audit_task = asyncio.create_task(
            self._weekly_memory_audit(), name="dafeiyu-memory-audit"
        )
        self._missed_task = asyncio.create_task(
            self._check_missed_messages(), name="dafeiyu-missed-messages"
        )
        if _install_usage_wrappers(self.context) == 0:
            self._usage_wrap_task = asyncio.create_task(
                self._ensure_usage_wrappers_delayed(), name="dafeiyu-usage-wrap"
            )

    async def _ensure_usage_wrappers_delayed(self) -> None:
        for delay in (2, 5, 10, 20):
            await asyncio.sleep(delay)
            try:
                count = _install_usage_wrappers(self.context)
                if count > 0:
                    logger.info("[dafeiyu_clean] 延迟挂载模型用量记账成功（%d 个 provider）", count)
                    return
            except Exception:
                continue

    @filter.on_astrbot_loaded()
    async def on_astrbot_loaded_usage(self) -> None:
        count = _install_usage_wrappers(self.context)
        if count > 0:
            logger.info("[dafeiyu_clean] AstrBot 加载完成后已挂载模型用量记账（%d 个 provider）", count)

    async def _judge_missed_voice(self, umo: str, missed: list[dict]):
        """漏消息补发前也走一次第一层：只取语音/文字和标签。"""
        provider = self.context.get_provider_by_id("dashscope/qwen3.8-flash")
        if provider is None:
            provider = self.context.get_provider_by_id(
                "deepseek/deepseek-flash-judge-low"
            )
        if provider is None:
            try:
                provider = await self.context.get_using_provider_async(umo)
            except Exception:
                provider = None
        tts_provider = None
        try:
            tts_cfg = self.context.get_config(umo=umo).get("provider_tts_settings") or {}
            if tts_cfg.get("enable"):
                tts_provider = await self.context.get_using_tts_provider_async(umo)
        except Exception:
            tts_provider = None
        voice_available = tts_provider is not None
        if provider is None:
            return False, "", tts_provider
        lines = [
            f"{datetime.fromtimestamp(item['ts']).strftime('%m-%d %H:%M')}  {item['text']}"
            for item in missed[-5:]
        ]
        judge_text = "（我停机期间漏掉的消息）\n" + "\n".join(lines)
        try:
            system_prompt, prompt = build_desire_prompt(
                message=judge_text[:900],
                recent_lines=lines,
                affect=self._affect_snapshot(),
                unseen_lines=[],
            )
            response = await asyncio.wait_for(
                provider.text_chat(
                    prompt=prompt,
                    system_prompt=system_prompt,
                    session_id=uuid.uuid4().hex,
                    persist=False,
                ),
                timeout=15,
            )
            decision = parse_decision(
                response.completion_text or "",
                voice_available=voice_available,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("[dafeiyu_clean] 漏消息第一层判断失败，按文字：%s", exc)
            return False, "", tts_provider
        tag = str(decision.get("voice_tag") or "")
        if tag not in VOICE_TAGS:
            tag = ""
        voice = bool(decision.get("voice")) and voice_available
        logger.info(
            "[dafeiyu_clean] 漏消息第一层：voice=%s tag=%s tone=%s",
            voice, tag or "-", decision.get("tone") or "-",
        )
        return voice, tag, tts_provider

    async def _send_missed_segments(
        self, umo: str, text: str, voice: bool, tag: str, tts_provider
    ) -> bool:
        """按换行拆条发送；第一层说语音就用 TTS。"""
        segments = [seg.strip() for seg in re.split(r"\n+", text) if seg.strip()]
        if not segments:
            segments = [text.strip()]
        sent_any = False
        owner_id = int(umo.rsplit(":", 1)[-1])
        if voice and tts_provider is not None:
            try:
                await self._patch_tts()
            except Exception:  # noqa: BLE001
                pass
        for seg in segments:
            chain = None
            speakable = _ACTION_BLOCK_RE.sub("", seg).strip()
            if voice and tts_provider is not None and speakable:
                try:
                    path = await asyncio.wait_for(
                        tts_provider.get_audio((tag + " " if tag else "") + speakable),
                        timeout=300,
                    )
                    if path:
                        chain = MessageChain([Record(file=path)])
                except Exception as exc:  # noqa: BLE001
                    logger.warning("[dafeiyu_clean] 漏消息语音生成失败，改文字：%s", exc)
            if chain is None:
                chain = MessageChain([Plain(seg)])
            before = _latest_outgoing_timestamp(owner_id)
            try:
                ok = await self.context.send_message(umo, chain)
            except Exception as exc:  # noqa: BLE001
                logger.warning("[dafeiyu_clean] 漏消息分段发送失败：%s", exc)
                ok = False
            await asyncio.sleep(1.5)
            after = _latest_outgoing_timestamp(owner_id)
            if bool(ok) or after > before:
                sent_any = True
        return sent_any

    async def _missed_compose(self, umo: str, missed: list[dict]) -> str:
        """让自省知道“这些是我没回的旧消息”，再生成一条带时间的补发。"""
        now_dt = datetime.now()
        hour = now_dt.hour
        period = "凌晨" if hour < 6 else "上午" if hour < 12 else "下午" if hour < 18 else "晚上"
        now = now_dt.strftime("%Y-%m-%d %H:%M") + f"（{period}，24小时制）"
        stamps = sorted({datetime.fromtimestamp(item["ts"]).strftime("%m-%d %H:%M") for item in missed})
        missed_text = "\n".join(
            f"{datetime.fromtimestamp(item['ts']).strftime('%m-%d %H:%M')}  {item['text']}"
            for item in missed[-5:]
        )
        fallback = (
            f"（{'、'.join(stamps)} 那几条）\n"
            f"我看到了：{' / '.join(item['text'] for item in missed[-5:])}\n"
            "当时没回上，不是故意晾着你。我现在在。"
        )
        self_provider = self.context.get_provider_by_id(
            "dashscope/deepseek-v4.1-flash-1214-selfreflection-high"
        )
        if self_provider is None:
            self_provider = self.context.get_provider_by_id(
                "deepseek/deepseek-flash-selfreflection-high"
            )
        if self_provider is None:
            return fallback
        try:
            response = await asyncio.wait_for(
                self_provider.text_chat(
                    prompt=MISSED_SELF_USER.format(
                        basic=SELF_BASIC_INFO, now=now, missed=missed_text
                    ),
                    system_prompt=MISSED_SELF_SYSTEM,
                    session_id=uuid.uuid4().hex,
                    persist=False,
                ),
                timeout=40,
            )
            thought = str(getattr(response, "completion_text", "") or "").strip()[:300]
        except Exception as exc:  # noqa: BLE001
            logger.warning("[dafeiyu_clean] 漏消息自省失败：%s", exc)
            return fallback
        if not thought:
            return fallback
        main_provider = None
        for pid in (
            "dashscope/qwen3.8-flash-chat",
            "dashscope/deepseek-v4.1-flash-1214",
            "deepseek/deepseek-flash",
        ):
            main_provider = self.context.get_provider_by_id(pid)
            if main_provider is not None:
                break
        if main_provider is None:
            return fallback
        try:
            response = await asyncio.wait_for(
                main_provider.text_chat(
                    prompt=MISSED_MAIN_USER.format(
                        now=now, missed=missed_text, thought=thought
                    ),
                    system_prompt=MISSED_MAIN_SYSTEM.format(
                        basic=SELF_BASIC_INFO, style=REPLY_STYLE_RULE
                    ),
                    session_id=uuid.uuid4().hex,
                    persist=False,
                ),
                timeout=40,
            )
            text = str(getattr(response, "completion_text", "") or "").strip().strip('\"“”')
        except Exception as exc:  # noqa: BLE001
            logger.warning("[dafeiyu_clean] 漏消息补发生成失败：%s", exc)
            return fallback
        if not text:
            return fallback
        return text[:220]

    async def _check_missed_messages(self) -> None:
        """AstrBot 重启后，检查停机期间漏掉的私聊消息并补一条说明。"""
        await asyncio.sleep(20)
        state = _read_missed_state()
        until = time.time()
        for umo, owner_id in MISSED_TARGETS.items():
            last_user = _last_user_timestamp(umo)
            last_bot = _latest_outgoing_timestamp(owner_id)
            since = max(last_user, last_bot, until - 12 * 3600) + 10.0
            missed = _missed_messages(owner_id, since, until)
            if not missed:
                continue
            newest = max(item["ts"] for item in missed)
            if newest <= float(state.get(umo, 0) or 0):
                continue
            voice, tag, tts_provider = await self._judge_missed_voice(umo, missed)
            text = await self._missed_compose(umo, missed)
            sent = await self._send_missed_segments(
                umo, text, voice, tag, tts_provider
            )
            if sent:
                state[umo] = newest
                _write_missed_state(state)
                logger.info(
                    "[dafeiyu_clean] 已补发漏消息提醒：%s 共 %d 条", umo, len(missed)
                )
            else:
                logger.warning("[dafeiyu_clean] 漏消息提醒未送达：%s", umo)

    def _load_owner_aliases(self) -> None:
        """Load the two verified owner accounts as one private-chat identity."""
        import json
        from pathlib import Path

        ids: set[str] = set()
        try:
            cfg = json.loads(
                (_dfy_box_runtime().config_dir() / "astrbot_plugin_fish_heart_config.json").read_text(encoding="utf-8-sig")
            )
            ids.update(
                str(value).strip()
                for value in (cfg.get("perception", {}) or {}).get("owner_ids", [])
                if str(value).strip()
            )
        except Exception:
            pass
        if not ids:
            try:
                cfg = json.loads(
                    (_dfy_box_runtime().astrbot_data_dir() / "cmd_config.json").read_text(
                        encoding="utf-8-sig"
                    )
                )
                ids.update(
                    str(value).strip()
                    for value in cfg.get("admins_id", [])
                    if str(value).strip()
                )
            except Exception:
                pass
        self._owner_aliases = ids
        logger.info(
            "[dafeiyu_clean] 私聊连发合并：已识别 %d 个主人账号别名",
            len(ids),
        )

    @staticmethod
    def _burst_quiet_seconds(events: list[AstrMessageEvent]) -> float:
        """私聊连发合并静默窗口：统一固定 5.0 秒（斜杠指令与桌宠消息在外层直接跳过）。"""
        return _PRIVATE_BURST_QUIET_SECONDS

    def _private_owner_burst_key(self, event: AstrMessageEvent) -> str:
        umo = event.unified_msg_origin or ""
        sender = str(event.get_sender_id() or "").strip()
        if "FriendMessage" not in umo or not sender:
            return ""
        if not self._owner_aliases or sender not in self._owner_aliases:
            return ""
        # Two verified QQ accounts are aliases of the same conversation owner.
        return f"{event.get_platform_id()}:{event.get_self_id()}:owner"

    @filter.event_message_type(filter.EventMessageType.ALL, priority=100001)
    async def decode_qq_faces(self, event: AstrMessageEvent) -> None:
        """前置解码 QQ 黄豆表情、超级表情（含骰子/猜拳）与商城大表情(mface)。

        1. 将表情按原始顺序写回 event.message_str，解决单发表情被 AstrBot 静默丢弃的问题，
           同时让记忆/情绪/路由全链路看懂；
        2. 把表情规格挂在 extra['_dafeiyu_face_specs']，在 on_llm_request 阶段把高清 PNG
           临时喂给原生多模态主模型亲眼看图（不污染历史、不被 meme_magpie 偷图）。
        """
        raw_msg = getattr(getattr(event, "message_obj", None), "raw_message", None)
        post_type = (
            raw_msg.get("post_type")
            if isinstance(raw_msg, dict)
            else getattr(raw_msg, "post_type", None)
        )
        if post_type and str(post_type) != "message":
            return
        raw_segs = (
            raw_msg.get("message")
            if isinstance(raw_msg, dict)
            else getattr(raw_msg, "message", None)
        )
        comps = list(event.get_messages() or [])
        decoded, face_specs = decode_message_faces(
            raw_segs if isinstance(raw_segs, list) else None,
            comps,
        )
        if not face_specs or decoded is None:
            return
        event.message_str = decoded
        if getattr(event, "message_obj", None) is not None:
            event.message_obj.message_str = decoded
        event.set_extra("_dafeiyu_face_specs", face_specs)
        names = "、".join(str(s.get("name") or s.get("id") or "") for s in face_specs[:4])
        logger.info(
            "[dafeiyu_clean] 已解码 QQ 表情（%d 个：%s）：%s",
            len(face_specs),
            names,
            decoded[:60],
        )

    @filter.event_message_type(filter.EventMessageType.ALL, priority=100000)
    async def collect_private_burst(self, event: AstrMessageEvent) -> None:
        """Wait for a quiet window, then merge consecutive owner DMs into one turn."""
        raw_msg = getattr(getattr(event, "message_obj", None), "raw_message", None)
        post_type = (
            raw_msg.get("post_type")
            if isinstance(raw_msg, dict)
            else getattr(raw_msg, "post_type", None)
        )
        if post_type and str(post_type) != "message":
            return
        text = str(event.message_str or "").strip()
        if not text and not list(event.get_messages() or []):
            return
        key = self._private_owner_burst_key(event)
        if (
            not key
            or text.startswith("/")
            or event.get_extra("dafeiyu_pet")
            or event.get_extra("_dafeiyu_burst_leader")
        ):
            return

        loop = asyncio.get_running_loop()
        now = loop.time()
        burst = self._private_bursts.get(key)
        if burst is not None and not burst.get("force") and len(burst["events"]) < _PRIVATE_BURST_MAX_EVENTS:
            burst["events"].append(event)
            burst["last_at"] = now
            burst["latest"] = event
            if len(burst["events"]) >= _PRIVATE_BURST_MAX_EVENTS:
                burst["force"] = True
            event.set_extra("_dafeiyu_burst_follower", True)
            while not burst.get("done"):
                await asyncio.sleep(0.05)
            if burst.get("failed"):
                return
            # Keep follower media alive briefly so the leader can cache it first.
            await asyncio.sleep(0.5)
            event.stop_event()
            return

        burst = {
            "events": [event],
            "started_at": now,
            "last_at": now,
            "latest": event,
            "force": False,
            "done": False,
            "failed": False,
        }
        self._private_bursts[key] = burst
        event.set_extra("_dafeiyu_burst_leader", True)
        try:
            while True:
                await asyncio.sleep(0.05)
                current = loop.time()
                quiet_limit = self._burst_quiet_seconds(burst["events"])
                if (
                    burst["force"]
                    or current - burst["last_at"] >= quiet_limit
                    or current - burst["started_at"] >= _PRIVATE_BURST_MAX_SECONDS
                ):
                    break

            items: list[AstrMessageEvent] = burst["events"]
            latest: AstrMessageEvent = burst["latest"]
            components = []
            texts: list[str] = []
            raw_segments: list[dict] = []
            merged_face_specs: list[dict] = []
            for item in items:
                fragment = str(item.message_str or "").strip()
                if fragment:
                    texts.append(fragment)
                components.extend(list(item.get_messages() or []))
                r_ev = getattr(getattr(item, "message_obj", None), "raw_message", None)
                r_segs = r_ev.get("message") if isinstance(r_ev, dict) else getattr(r_ev, "message", None)
                if isinstance(r_segs, list):
                    raw_segments.extend(s for s in r_segs if isinstance(s, dict))
                f_specs = item.get_extra("_dafeiyu_face_specs")
                if isinstance(f_specs, list):
                    merged_face_specs.extend(s for s in f_specs if isinstance(s, dict))

            event.message_obj.message = components
            event.message_str = "\n".join(texts)
            if hasattr(event.message_obj, "message_str"):
                event.message_obj.message_str = event.message_str
            if latest is not event:
                event.unified_msg_origin = latest.unified_msg_origin
                if getattr(latest.message_obj, "session_id", None) is not None:
                    event.message_obj.session_id = latest.message_obj.session_id
                if getattr(latest.message_obj, "message_id", None) is not None:
                    event.message_obj.message_id = latest.message_obj.message_id
                if getattr(latest.message_obj, "sender", None) is not None:
                    event.message_obj.sender = latest.message_obj.sender
                if getattr(latest.message_obj, "raw_message", None) is not None:
                    event.message_obj.raw_message = latest.message_obj.raw_message
            event.set_extra("_dafeiyu_burst_texts", texts)
            event.set_extra("_dafeiyu_burst_count", len(items))
            if raw_segments:
                event.set_extra("_dafeiyu_burst_raw_segments", raw_segments)
            if merged_face_specs:
                event.set_extra("_dafeiyu_face_specs", dedup_face_specs(merged_face_specs, limit=3))
            if len(items) > 1:
                logger.info(
                    "[dafeiyu_clean] 已合并连续私聊：%d 条内容，%d 段文字，回最新号 %s",
                    len(items),
                    len(texts),
                    event.unified_msg_origin,
                )
        except Exception:
            burst["failed"] = True
            raise
        finally:
            burst["done"] = True
            if self._private_bursts.get(key) is burst:
                self._private_bursts.pop(key, None)

    @staticmethod
    def _persona_signature() -> str:
        import hashlib
        import json
        import sqlite3
        from pathlib import Path

        db = _dfy_box_runtime().astrbot_data_dir() / "data_v4.db"
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
        try:
            row = conn.execute(
                "select system_prompt from personas where persona_id = ?", ("大肥鱼",)
            ).fetchone()
            text = str(row[0] if row else "")
            # 大肥鱼不在时用最长的那份人设做基准，避免空库误触发。
            if not text:
                row = conn.execute(
                    "select system_prompt from personas order by length(system_prompt) desc limit 1"
                ).fetchone()
                text = str(row[0] if row else "")
            return hashlib.sha256(
                json.dumps(text, ensure_ascii=False).encode("utf-8")
            ).hexdigest()
        finally:
            conn.close()

    async def _watch_persona_changes(self) -> None:
        import json
        import sys
        from pathlib import Path

        state_path = Path(
            str(_dfy_box_runtime().plugin_data_dir() / "dafeiyu_clean/persona-regression-state.json")
        )
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
        except Exception:
            state = {}
        current = await asyncio.to_thread(self._persona_signature)
        if not state.get("signature"):
            state["signature"] = current
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        while True:
            await asyncio.sleep(30)
            try:
                current = await asyncio.to_thread(self._persona_signature)
                if not current or current == state.get("signature"):
                    continue
                # 保存人设后稍等，确保 AstrBot 已写完整、用户也改完一轮。
                await asyncio.sleep(15)
                script = _dfy_box_runtime().shared_dir() / "persona_regression.py"
                if not script.is_file():
                    continue
                python_exe = (
                    sys.executable
                    if Path(sys.executable).is_file()
                    else sys.executable
                )
                process = await asyncio.create_subprocess_exec(
                    python_exe,
                    str(script),
                    "--persona",
                    "大肥鱼",
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                code = await process.wait()
                state["signature"] = current
                state["ran_at"] = time.time()
                state["exit_code"] = code
                state_path.parent.mkdir(parents=True, exist_ok=True)
                state_path.write_text(
                    json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8"
                )
                logger.info("[dafeiyu_clean] 人设变化回归已跑完（exit=%s）", code)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning("[dafeiyu_clean] 人设回归监视线程失败：%s", exc)

    async def _weekly_memory_audit(self) -> None:
        import sys
        import time
        from pathlib import Path

        script = _dfy_box_runtime().shared_dir() / "memory_audit.py"
        report_dir = _dfy_box_runtime().logs_dir() / "memory-audit"
        while True:
            try:
                latest = max(
                    report_dir.glob("memory-audit-*.json"),
                    key=lambda p: p.stat().st_mtime,
                    default=None,
                )
                if script.is_file() and (
                    latest is None or time.time() - latest.stat().st_mtime > 7 * 86400
                ):
                    python_exe = (
                        sys.executable
                        if Path(sys.executable).is_file()
                        else sys.executable
                    )
                    process = await asyncio.create_subprocess_exec(
                        python_exe,
                        str(script),
                        stdout=asyncio.subprocess.DEVNULL,
                        stderr=asyncio.subprocess.DEVNULL,
                    )
                    code = await process.wait()
                    logger.info("[dafeiyu_clean] 每周记忆审计已跑完（exit=%s）", code)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning("[dafeiyu_clean] 每周记忆审计失败：%s", exc)
            await asyncio.sleep(6 * 3600)

    async def terminate(self) -> None:
        for attr in ("_persona_task", "_memory_audit_task", "_missed_task", "_usage_wrap_task"):
            task = getattr(self, attr, None)
            if task:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                setattr(self, attr, None)
        try:
            import sys

            module = sys.modules.get("dafeiyu_structured_logging")
            if module is not None:
                module.uninstall_json_logging()
        except Exception:
            pass

    async def _patch_tts(self) -> None:
        """接管 TTS 的 get_audio：念之前把颜文字、emoji、&#表情#& 摘掉，文字消息不动。

        实测 11-01：同一句加 ╭(╯^╰)╮ 会多念 2.16 秒，尾巴上就是那声怪响。
        """
        try:
            providers = self.context.get_all_tts_providers()
        except Exception:  # noqa: BLE001
            return
        for prov in providers:
            if getattr(prov, "_dafeiyu_tts_clean", False):
                continue
            orig = getattr(prov, "get_audio", None)
            if not callable(orig):
                continue

            async def wrapped(text, _orig=orig):
                try:
                    # Breeze 标签只控制声音，不属于可见正文；模型偶尔漏在正文里时
                    # 也先摘掉，最后只使用本轮上下文里选中的标签。
                    cleaned = strip_for_voice(strip_voice_tag(text))
                except Exception:  # noqa: BLE001
                    cleaned = strip_voice_tag(text)
                if cleaned and cleaned != text:
                    logger.info(f"[dafeiyu_clean] 语音前摘掉语气符号：「{text[-20:]}」→「{cleaned[-20:]}」")
                tag = _VOICE_TAG_CTX.get()
                if tag not in VOICE_TAGS:
                    tag = ""
                if not cleaned or not cleaned.strip():
                    return ""
                spoken = cleaned
                styled = f"{tag} {spoken}" if tag else spoken
                if tag:
                    logger.info(f"[dafeiyu_clean] Breeze 输入 {tag}：{spoken[:120]}")
                # Breeze 一次只能合成一段：别的会话也在发语音时会返回 409 busy，
                # SDK 自带的两次重试只等 0.5 秒，根本等不到，这里串行 + 长退避。
                async with _TTS_LOCK:
                    path = None
                    for attempt in range(4):
                        try:
                            path = await asyncio.wait_for(_orig(styled), timeout=180.0)
                            break
                        except Exception as exc:  # noqa: BLE001
                            msg = str(exc)
                            if ("409" in msg or "busy" in msg.lower()) and attempt < 3:
                                logger.info(f"[dafeiyu_clean] 语音忙，等 {2 + attempt * 2} 秒再试（第 {attempt + 1} 次）")
                                await asyncio.sleep(2 + attempt * 2)
                                continue
                            raise
                try:
                    return _fix_wav(path) if path else path
                except Exception:  # noqa: BLE001
                    return path

            try:
                prov.get_audio = wrapped  # type: ignore[method-assign]
                prov._dafeiyu_tts_clean = True  # type: ignore[attr-defined]
                cfg = getattr(prov, "provider_config", None) or {}
                logger.info(f"[dafeiyu_clean] 已接管语音前清洗（{cfg.get('id', '?')}）")
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"[dafeiyu_clean] 接管语音清洗失败：{exc}")

    async def _voice_available(self, event: AstrMessageEvent) -> bool:
        """这个会话是否真的能发 Breeze 语音；不再掷随机概率。"""
        if not await SessionServiceManager.should_process_tts_request(event):
            return False
        umo = event.unified_msg_origin
        tts = self.context.get_config(umo=umo).get("provider_tts_settings") or {}
        return bool(tts.get("enable") and await self.context.get_using_tts_provider_async(umo))

    @staticmethod
    def _load_affect_bridge():
        import importlib.util
        import sys

        name = "dafeiyu_affect_bridge"
        cached = sys.modules.get(name)
        if cached is not None:
            return cached
        target = _dfy_box_runtime().shared_dir() / "affect_bridge.py"
        if not target.exists():
            return None
        spec = importlib.util.spec_from_file_location(name, target)
        if spec is None or spec.loader is None:
            return None
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
        return module

    @staticmethod
    def _load_outbound_queue():
        import importlib.util
        import sys

        name = "dafeiyu_outbound_queue"
        cached = sys.modules.get(name)
        if cached is not None:
            return cached
        target = _dfy_box_runtime().shared_dir() / "outbound_queue.py"
        if not target.exists():
            return None
        spec = importlib.util.spec_from_file_location(name, target)
        if spec is None or spec.loader is None:
            return None
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
        return module

    @classmethod
    def _wake_info(cls) -> tuple[bool, float]:
        """读取鱼心的醒来状态：drowsy 与这次醒来的时间戳。"""
        try:
            module = cls._load_affect_bridge()
            if module is None:
                return False, 0.0
            snap = module.snapshot(ttl=2.0)
            return bool(snap.get("drowsy")), float(snap.get("last_woken_ts") or 0.0)
        except Exception:  # noqa: BLE001
            return False, 0.0

    def _wake_first_pending(self) -> tuple[bool, float]:
        """这次醒来还没用过“第一句强制困”，返回 (是否第一句, 醒来时间戳)。"""
        drowsy, wake_ts = self._wake_info()
        if not drowsy or wake_ts <= 0 or wake_ts <= self._wake_used_ts:
            return False, wake_ts
        return True, wake_ts

    def _mark_wake_used(self, wake_ts: float) -> None:
        if wake_ts > self._wake_used_ts:
            self._wake_used_ts = wake_ts

    @classmethod
    def _affect_snapshot(cls) -> dict:
        try:
            module = cls._load_affect_bridge()
            if module is None:
                return {}
            return dict(module.snapshot(ttl=2.0))
        except Exception:  # noqa: BLE001
            return {}

    @staticmethod
    def _part_text(value) -> str:
        if isinstance(value, str):
            return value
        if isinstance(value, dict):
            return str(value.get("text") or value.get("content") or "")
        if isinstance(value, list):
            parts = []
            for item in value:
                text = DafeiyuClean._part_text(item).strip()
                if text:
                    parts.append(text)
            return " ".join(parts)
        return str(getattr(value, "text", "") or "")

    @classmethod
    def _recent_lines(cls, req, limit: int = 6) -> list[str]:
        """给判断器/自省层最近若干条说话节奏，不喂完整历史。"""
        lines = []
        for item in list(getattr(req, "contexts", []) or [])[-limit:]:
            if isinstance(item, dict):
                role = str(item.get("role") or "")
                content = cls._part_text(item.get("content"))
            else:
                role = str(getattr(item, "role", "") or "")
                content = cls._part_text(getattr(item, "content", ""))
            if role == "system" or not content.strip():
                continue
            who = "他" if role == "user" else "我"
            lines.append(f"{who}: {' '.join(content.split())[:120]}")
        return lines

    def _owner_state_key(self, umo: str | None) -> str:
        """双主人号跨轮状态（voiced / modality / unseen）统一归到同一主键，切号不断档。"""
        raw = str(umo or "").strip()
        if raw.startswith("大肥鱼:FriendMessage:"):
            uid = raw.rsplit(":", 1)[-1]
            if uid in (self._owner_aliases or set(_dfy_box_runtime().owner_qqs())):
                return "大肥鱼:FriendMessage:owner"
        return raw

    def _take_fish_state(self, event, req) -> str:
        """把 fish_heart 的心境、亲密与欲、睡眠状态块统一收进自省层，同时将身体层准入/暂停硬边界同步留给主模型。"""
        cached = str(event.get_extra("_dafeiyu_fish_state") or "").strip()
        parts = list(getattr(req, "extra_user_content_parts", []) or [])
        kept, states = [], []
        main_boundary_notes: list[str] = []
        for part in parts:
            text = self._part_text(part)
            if "【我此刻的状态" in text:
                stripped = text.strip()
                states.append(stripped)
                if "【我此刻的状态：亲密与欲】" in stripped:
                    body_lines = [
                        ln.strip()
                        for ln in stripped.splitlines()
                        if ln.strip() and not ln.strip().startswith("【我此刻的状态")
                    ]
                    joined_b = " ".join(body_lines)
                    if "身体层是允许的" in joined_b:
                        main_boundary_notes.append(
                            "[亲密状态：我们俩此刻已进入贴身亲密互动，顺着眼前的体温、动作和节奏自然承接，不生硬退缩或打岔，动作括号直接用“你”不用“他”。]"
                        )
                    elif joined_b.startswith("边界："):
                        clean_b = re.sub(r"(?<!其)他", "你", joined_b)
                        main_boundary_notes.append(f"[亲密边界：{clean_b}]")
            else:
                kept.append(part)
        if states:
            for note in main_boundary_notes:
                if not any(note in self._part_text(p) for p in kept):
                    kept.append(TextPart(text=note).mark_as_temp())
            req.extra_user_content_parts = kept
            state = "\n\n".join(states)
            if cached and cached not in state:
                state = f"{cached}\n\n{state}"
            event.set_extra("_dafeiyu_fish_state", state)
            return state
        return cached

    def _memory_parts(self, req) -> list:
        parts = list(getattr(req, "extra_user_content_parts", []) or [])
        out = []
        for part in parts:
            text = self._part_text(part)
            if (
                "<RAG-Faiss-Memory>" in text
                or "以下是我脑海里浮现出的几段过往回忆" in text
                or "以下是从过去对话整理出的历史记忆" in text
                or "--- BEGIN HISTORICAL MEMORY REFERENCE ---" in text
            ):
                out.append(part)
        return out

    def _drop_memory_parts(self, req, memory_parts: list) -> None:
        if not memory_parts:
            return
        parts = list(getattr(req, "extra_user_content_parts", []) or [])
        req.extra_user_content_parts = [
            part for part in parts
            if not any(part is old for old in memory_parts)
        ]

    def _context_session_ids(self, event) -> list[str]:
        """主人私聊合并两个已验证 QQ 号；群聊/非主人/桌宠只看当前会话。"""
        umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
        if not umo:
            return []
        parts = umo.split(":", 2)
        if len(parts) == 3 and parts[1] == "FriendMessage":
            platform, _, peer = parts
            aliases = {
                str(x).strip()
                for x in (self._owner_aliases or set())
                if str(x).strip()
            }
            if len(aliases) >= 2 and peer in aliases:
                out = [f"{platform}:FriendMessage:{qq}" for qq in sorted(aliases)]
                if umo not in out:
                    out.append(umo)
                return out
        return [umo]

    def _is_owner_private(self, event) -> bool:
        umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
        if not umo.startswith("大肥鱼:FriendMessage:"):
            return False
        peer = umo.rsplit(":", 1)[-1]
        if not self._owner_aliases:
            return False
        return peer in self._owner_aliases

    def _load_recent_rows(
        self, event, rounds: int = SELF_REFLECTION_ROUNDS
    ) -> list[tuple[int, str, str, float, str]]:
        session_ids = self._context_session_ids(event)
        if not session_ids:
            return []
        db = str(_dfy_box_runtime().plugin_data_dir() / "astrbot_plugin_livingmemory/conversations.db")
        placeholders = ",".join("?" for _ in session_ids)
        con = None
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2)
            rows = list(
                con.execute(
                    f"select id, role, content, timestamp, metadata from messages "
                    f"where session_id in ({placeholders}) "
                    f"and role in ('user', 'assistant') "
                    f"order by timestamp desc, id desc limit ?",
                    (*session_ids, max(20, rounds * 4 + 24)),
                )
            )
        except Exception:
            return []
        finally:
            if con is not None:
                try:
                    con.close()
                except Exception:
                    pass
        rows.reverse()
        return rows

    @staticmethod
    def _group_rows_into_rounds(rows: list[tuple]) -> list[list[dict]]:
        """按时间顺序将消息归组为“轮”：正常一问一答算 1 轮，独立的主动消息也单算 1 轮。"""
        grouped: list[list[dict]] = []
        current: list[dict] = []
        current_has_assistant = False

        for row in rows:
            if len(row) >= 5 and isinstance(row[0], int):
                msg_id = int(row[0])
                role = str(row[1] or "")
                content = str(row[2] or "")
                ts = float(row[3] or 0.0)
                raw_meta = row[4]
            else:
                msg_id = 0
                role = str(row[0] or "")
                content = str(row[1] or "")
                ts = float(row[2] or 0.0)
                raw_meta = row[3] if len(row) > 3 else ""
            if role not in {"user", "assistant"}:
                continue
            proactive = False
            if raw_meta:
                try:
                    meta = json.loads(raw_meta) if isinstance(raw_meta, str) else raw_meta
                    if isinstance(meta, dict):
                        proactive = bool(meta.get("proactive"))
                except Exception:
                    proactive = False
            body = re.sub(r"\n\n（分段规则）.*\Z", "", content, flags=re.S).strip()
            if not body:
                continue
            item = {
                "id": msg_id,
                "role": role,
                "content": body,
                "ts": ts,
                "proactive": proactive,
            }
            if role == "assistant" and proactive:
                if current:
                    grouped.append(current)
                    current = []
                    current_has_assistant = False
                grouped.append([item])
                continue
            if role == "user":
                if current and current_has_assistant:
                    grouped.append(current)
                    current = []
                    current_has_assistant = False
                current.append(item)
            else:
                if not current or current_has_assistant:
                    if current:
                        grouped.append(current)
                        current = []
                    item["proactive"] = True
                    grouped.append([item])
                    current_has_assistant = False
                else:
                    current.append(item)
                    current_has_assistant = True

        if current:
            grouped.append(current)
        return grouped

    @staticmethod
    def _norm_ctx_text(text: str) -> str:
        """归一化文本，用于判断某轮是不是“当前这条还没回的入站消息”。"""
        t = re.sub(r"\n\n（分段规则）.*\Z", "", str(text or ""), flags=re.S)
        t = re.sub(r"^\[\d{4}-\d{2}-\d{2} \d{2}:\d{2}\]\s*", "", t.strip())
        return " ".join(t.split())

    def _drop_inflight_round(self, grouped: list[list[dict]], event) -> list[list[dict]]:
        """把“当前这条用户消息”从历史里摘掉：它已入库，但会作为本轮 prompt 再发一次。

        不摘的话主模型会在上下文里先看到一遍、prompt 里又看到一遍，
        短句（如“宝宝～”）会被理解成“连着喊两声”。
        """
        if not grouped:
            return grouped
        last = grouped[-1]
        if any(str(item.get("role") or "") == "assistant" for item in last):
            return grouped
        current = self._norm_ctx_text(getattr(event, "message_str", ""))
        img_ctx = event.get_extra("_dafeiyu_image_context")
        img_desc = (
            " ".join(str(img_ctx["description"]).split())[:120]
            if isinstance(img_ctx, dict) and img_ctx.get("description")
            else ""
        )
        if not current and img_desc:
            current = self._norm_ctx_text(f"[发来图片：{img_desc}]")
        if not current:
            return grouped
        joined = self._norm_ctx_text(
            " ".join(str(item.get("content") or "") for item in last)
        )
        joined_no_img = self._norm_ctx_text(
            re.sub(r"\s*\[附图片：[^\]]*\]\s*$", "", joined)
        )
        if joined == current or (img_desc and joined_no_img == current):
            logger.info("[dafeiyu_clean] 上下文已剔除本轮入站消息（避免重复出现）")
            return grouped[:-1]
        return grouped

    def _load_recent_rounds(
        self, event, rounds: int = SELF_REFLECTION_ROUNDS
    ) -> list[list[dict]]:
        rows = self._load_recent_rows(event, rounds=rounds)
        grouped = self._group_rows_into_rounds(rows)
        grouped = self._drop_inflight_round(grouped, event)
        return grouped[-rounds:] if rounds > 0 else []

    @staticmethod
    def _now_with_period() -> str:
        now_dt = datetime.now()
        hour = now_dt.hour
        period = "凌晨" if hour < 6 else "上午" if hour < 12 else "下午" if hour < 18 else "晚上"
        return now_dt.strftime("%Y-%m-%d %H:%M") + f"（{period}）"

    @staticmethod
    def _format_rounds_for_router(grouped_rounds: list[list[dict]]) -> str:
        """为路由层格式化最近 40 轮对话（紧凑单行，带 R1~RN 与时间）。"""
        blocks: list[str] = []
        for idx, turn in enumerate(grouped_rounds, 1):
            tag = f"[R{idx}]"
            pad = " " * (len(tag) + 1)
            turn_lines: list[str] = []
            for item in turn:
                body = " ".join(str(item.get("content") or "").split())[:140]
                if not body:
                    continue
                stamp = datetime.fromtimestamp(float(item.get("ts") or 0.0)).strftime(
                    "%m-%d %H:%M"
                )
                if item.get("role") == "user":
                    who = "他"
                elif item.get("proactive"):
                    who = "我(主动)"
                else:
                    who = "我"
                prefix = f"{tag} " if not turn_lines else pad
                turn_lines.append(f"{prefix}[{stamp}] {who}: {body}")
            if turn_lines:
                blocks.append("\n".join(turn_lines))
        return "\n".join(blocks) if blocks else "（没有最近对话）"

    @staticmethod
    def _format_gap_cn(seconds: float) -> str:
        mins = max(1, int(round(seconds / 60.0)))
        if mins < 60:
            return f"{mins} 分钟"
        hrs, rem = divmod(mins, 60)
        return f"{hrs} 小时 {rem} 分钟" if rem else f"{hrs} 小时"

    def _time_anchor_line(self, grouped_rounds: list[list[dict]] | None = None) -> tuple[str, str]:
        """返回 (完整时间锚点行, 纯间隔补充句)，供自省与主回复清晰锚定时段与间隔。"""
        now_dt = datetime.now().astimezone()
        weekdays = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")
        hr = now_dt.hour
        period = "凌晨" if hr < 6 else "上午" if hr < 12 else "中午" if hr < 14 else "下午" if hr < 18 else "晚上"
        night_hint = "（夜间，不是上午）" if hr >= 21 else ("（深夜凌晨）" if hr < 5 else "")
        base = (
            f"现在是 {now_dt.year} 年 {now_dt.month} 月 {now_dt.day} 日"
            f"{weekdays[now_dt.weekday()]}{period} {now_dt:%H:%M}{night_hint}"
        )
        gap_note = ""
        if grouped_rounds:
            last_user_ts = 0.0
            for turn in reversed(grouped_rounds):
                for item in reversed(turn):
                    if item.get("role") == "user":
                        ts_val = float(item.get("ts") or 0.0)
                        if ts_val > 0:
                            last_user_ts = ts_val
                            break
                if last_user_ts > 0:
                    break
            if last_user_ts > 0:
                gap_sec = max(0.0, time.time() - last_user_ts)
                if gap_sec >= 900:
                    last_dt = datetime.fromtimestamp(last_user_ts).astimezone()
                    stamp = last_dt.strftime("%H:%M") if last_dt.date() == now_dt.date() else last_dt.strftime("%m-%d %H:%M")
                    gap_note = f"距你上一次开口（{stamp}）已过去 {self._format_gap_cn(gap_sec)}"
                    if gap_sec >= 7200:
                        gap_note += "，离上次互动已隔了好几个小时"
        full = f"{base}；{gap_note}。" if gap_note else f"{base}。"
        return full, gap_note

    def _format_rounds_for_reflection(
        self,
        grouped_rounds: list[list[dict]],
        req,
        rounds: int = SELF_REFLECTION_ROUNDS,
        selected_indices: list[int] | None = None,
    ) -> str:
        """把精选给输出层的轮次格式化为带真实时间与动作的文本，供纯念头自省阅读。"""
        now = self._now_with_period()
        blocks: list[str] = []
        indices = (
            selected_indices
            if selected_indices is not None
            else list(range(1, len(grouped_rounds) + 1))
        )
        for idx in indices:
            if not (1 <= idx <= len(grouped_rounds)):
                continue
            turn = grouped_rounds[idx - 1]
            turn_lines: list[str] = []
            for item in turn:
                body = " ".join(str(item.get("content") or "").split())[:220]
                if not body:
                    continue
                stamp = datetime.fromtimestamp(float(item.get("ts") or 0.0)).strftime(
                    "%Y-%m-%d %H:%M"
                )
                if item.get("role") == "user":
                    who = "他"
                elif item.get("proactive"):
                    who = "我(主动)"
                else:
                    who = "我"
                extra_brief = (
                    _shared_link_brief(body, float(item.get("ts") or 0.0), time.time())
                    if item.get("role") == "assistant"
                    else ""
                )
                turn_lines.append(f"[{stamp}] {who}: {body}{extra_brief}")
            if turn_lines:
                blocks.append("\n".join(turn_lines))
        if blocks:
            return f"现在：{now}\n" + "\n".join(blocks)
        fallback = self._recent_lines(req, limit=rounds * 2)
        if fallback:
            return f"现在：{now}\n" + "\n".join(
                "[时间不详] " + line for line in fallback
            )
        return "（没有最近对话）"

    def _recent_with_time(
        self, event, req, rounds: int = SELF_REFLECTION_ROUNDS
    ) -> str:
        grouped = self._load_recent_rounds(event, rounds=rounds)
        return self._format_rounds_for_reflection(grouped, req, rounds=rounds)

    @staticmethod
    def _select_round_indices(
        total: int,
        rounds: int,
        pinned_indices: list[int] | None = None,
    ) -> list[int]:
        if total <= 0:
            return []
        recent_count = max(MIN_MAIN_CONTEXT_ROUNDS, min(MAX_MAIN_CONTEXT_ROUNDS, int(rounds)))
        recent_start = max(1, total - recent_count + 1)
        selected_set = set(range(recent_start, total + 1))
        for idx in pinned_indices or []:
            if 1 <= idx <= total:
                selected_set.add(idx)
        return sorted(selected_set)

    @classmethod
    def _build_main_contexts_from_rounds(
        cls,
        grouped_rounds: list[list[dict]],
        rounds: int,
        pinned_indices: list[int] | None = None,
    ) -> tuple[list[dict] | None, int]:
        """按最近 rounds 轮 + 可选前置关键轮 PIN 拼装主模型上下文（按时间序去重）。"""
        selected_indices = cls._select_round_indices(
            len(grouped_rounds), rounds, pinned_indices
        )
        if not selected_indices:
            return None, 0
        now_dt = datetime.now()
        now_ts = time.time()
        out: list[dict] = []
        for idx in selected_indices:
            for item in grouped_rounds[idx - 1]:
                role = item.get("role")
                if role not in {"user", "assistant"}:
                    continue
                body = str(item.get("content") or "")
                if role == "assistant":
                    body = _normalize_action_pronouns(_wrap_bare_action_lines(body))
                body = " ".join(body.split())[:500]
                if not body:
                    continue
                body = _strip_time_prefix(body)
                ts_val = float(item.get("ts") or 0.0)
                if role == "assistant":
                    body, _ = _clean_content(body)
                    body = _strip_voice_content(body)
                    if not body:
                        continue
                    extra_brief = _shared_link_brief(body, ts_val, now_ts)
                    tag = _format_natural_time_tag(ts_val, now_dt=now_dt, proactive=bool(item.get("proactive")))
                    full_body = f"{body} {extra_brief}".strip() if extra_brief else body
                    out.append({"role": "assistant", "content": f"{tag} {full_body}".strip() if tag else full_body})
                else:
                    tag = _format_natural_time_tag(ts_val, now_dt=now_dt, proactive=False)
                    out.append({"role": "user", "content": f"{tag} {body}".strip() if tag else body})
        return (out or None), len(selected_indices)

    def _main_contexts(
        self,
        event,
        req,
        rounds: int = DEFAULT_MAIN_CONTEXT_ROUNDS,
        pinned_indices: list[int] | None = None,
        snapshot_rounds: list[list[dict]] | None = None,
    ):
        grouped = (
            snapshot_rounds
            if snapshot_rounds is not None
            else self._load_recent_rounds(event, rounds=max(rounds, SELF_REFLECTION_ROUNDS))
        )
        out, _ = self._build_main_contexts_from_rounds(
            grouped, rounds=rounds, pinned_indices=pinned_indices
        )
        return out

    def _apply_main_contexts(
        self,
        event,
        req,
        rounds: int,
        pinned_indices: list[int] | None = None,
        snapshot_rounds: list[list[dict]] | None = None,
    ) -> tuple[int, int]:
        """按指定轮数 + PIN 关键轮重建并清洗主模型上下文；返回 (实际轮数, 实际消息条数)。"""
        grouped = (
            snapshot_rounds
            if snapshot_rounds is not None
            else self._load_recent_rounds(event, rounds=max(rounds, SELF_REFLECTION_ROUNDS))
        )
        main_ctx, actual_rounds = self._build_main_contexts_from_rounds(
            grouped, rounds=rounds, pinned_indices=pinned_indices
        )
        if not main_ctx:
            return 0, 0
        req.contexts = main_ctx
        sp = str(getattr(req, "system_prompt", "") or "")
        time_note = (
            "【历史时间】下面历史消息开头的 [今天晚上9:30]、[昨天下午3:15] 等是真实发送时间"
            "（带“·我主动发”是我之前先找你的）；旧事不要当成刚刚发生。"
        )
        if time_note not in sp:
            req.system_prompt = (sp.rstrip() + "\n\n" + time_note).strip()
        return actual_rounds, len(main_ctx)

    @staticmethod
    def _parse_reflection_directives(
        raw_thought: str,
    ) -> tuple[str, bool, int | None, list[int]]:
        """解析并剥离自省输出末尾的 MEMORY、CONTEXT 与 PIN 指令。"""
        thought = str(raw_thought or "").strip()
        use_memory = True
        context_rounds: int | None = None
        pinned_indices: list[int] = []

        mem_re = re.compile(r"(?i)\bMEMORY\s*[:：]\s*(YES|NO|用|不用)\b")
        mem_matches = list(mem_re.finditer(thought))
        if mem_matches:
            value = mem_matches[-1].group(1).lower()
            use_memory = value in {"yes", "用"}
            thought = mem_re.sub("", thought)

        ctx_re = re.compile(r"(?i)\bCONTEXT\s*[:：]\s*(\d{1,2})\s*轮?")
        ctx_matches = list(ctx_re.finditer(thought))
        if ctx_matches:
            try:
                parsed = int(ctx_matches[-1].group(1))
                context_rounds = max(
                    MIN_MAIN_CONTEXT_ROUNDS,
                    min(MAX_MAIN_CONTEXT_ROUNDS, parsed),
                )
            except (TypeError, ValueError):
                context_rounds = None
            thought = ctx_re.sub("", thought)

        pin_re = re.compile(r"(?im)^\s*PIN\s*[:：]\s*([^\n]*)$")
        pin_inline_re = re.compile(r"(?i)\bPIN\s*[:：]\s*([^\n]+)")
        pin_matches = list(pin_re.finditer(thought)) or list(pin_inline_re.finditer(thought))
        if pin_matches:
            raw_pin = str(pin_matches[-1].group(1) or "").strip()
            if raw_pin and not re.fullmatch(r"(?i)(?:NONE|NO|NULL|无|没有|不需要|0)", raw_pin):
                seen: set[int] = set()
                for token in re.findall(r"(?i)(?:R|#)?(\d{1,2})\b", raw_pin):
                    num = int(token)
                    if 1 <= num <= SELF_REFLECTION_ROUNDS and num not in seen:
                        seen.add(num)
                        pinned_indices.append(num)
                        if len(pinned_indices) >= MAX_PINNED_ROUNDS:
                            break
                pinned_indices.sort()
            thought = pin_re.sub("", thought)
            thought = pin_inline_re.sub("", thought)

        lines = [line.strip() for line in thought.splitlines() if line.strip()]
        return "\n".join(lines).strip(), use_memory, context_rounds, pinned_indices

    @staticmethod
    def _animated_sticker_hint(event: AstrMessageEvent) -> str:
        """QQ 动图表情包平台只给第一帧；返回提示，普通图返回空串（兼容连发合并后的全部子消息段）。"""
        merged_segs = event.get_extra("_dafeiyu_burst_raw_segments")
        if isinstance(merged_segs, list) and merged_segs:
            segments = merged_segs
        else:
            raw_event = getattr(getattr(event, "message_obj", None), "raw_message", None)
            if isinstance(raw_event, dict):
                segments = raw_event.get("message")
            elif raw_event is not None:
                segments = getattr(raw_event, "message", None)
            else:
                segments = None
        if not isinstance(segments, list):
            return ""
        for seg in segments:
            if not isinstance(seg, dict):
                continue
            seg_type = str(seg.get("type", "") or "").strip().lower()
            if seg_type not in ("image", "mface", "marketface"):
                continue
            data = seg.get("data") or {}
            if not isinstance(data, dict):
                continue
            summary = str(data.get("summary") or "")
            file_name = str(data.get("file") or "").lower()
            if "动画" in summary or file_name.endswith(".gif"):
                return "（QQ 动图表情包，平台只给了第一帧静态画面）"
        return ""

    @staticmethod
    def _image_for_self(event: AstrMessageEvent) -> str:
        perceived = event.get_extra("_dafeiyu_image_context")
        if not isinstance(perceived, dict):
            return "（这轮没有图）"
        desc = str(perceived.get("description") or "").strip()
        emo = str(perceived.get("emotion") or "").strip()
        seed = str(perceived.get("reaction_seed") or "").strip()
        if not desc:
            return "（这轮有图，但没看清）"
        bits = [f"描述：{desc[:220]}"]
        if emo:
            bits.append(f"图上情绪：{emo[:60]}")
        if seed:
            bits.append(f"大概想表达：{seed[:100]}")
        return "\n".join(bits)

    @staticmethod
    def _reflection_mode(decision: dict | None) -> str:
        if not decision:
            return "（本轮没有语音/文字判断，按自然反应）"
        voice = "发语音" if decision.get("voice") else "只发文字"
        tone = str(decision.get("tone") or "calm")
        hint = str(decision.get("reply_hint") or "").strip()
        return f"{voice}；语气：{tone}" + (f"；表达方向：{hint}" if hint else "")

    def _remember_unseen(
        self, umo: str, text: str, understanding: str
    ) -> None:
        key = self._owner_state_key(umo)
        rows = list(self._unseen.get(key) or [])
        rows.append(
            {
                "t": time.time(),
                "text": text.strip()[:240],
                "understanding": understanding.strip()[:180],
            }
        )
        self._unseen[key] = rows[-6:]
        while len(self._unseen) > 128:
            self._unseen.pop(next(iter(self._unseen)), None)

    def _drain_unseen(self, umo: str) -> list[dict]:
        cutoff = time.time() - 24 * 3600
        rows = [
            row
            for row in (self._unseen.pop(self._owner_state_key(umo), []) or [])
            if float(row.get("t", 0) or 0) >= cutoff
        ]
        return rows

    @staticmethod
    def _normalize_image_ref_key(value: str) -> str:
        from pathlib import Path
        from urllib.parse import unquote, urlparse

        raw = str(value or "").strip()
        if not raw:
            return ""
        if raw.lower().startswith("file://"):
            parsed = urlparse(raw)
            path_str = unquote(parsed.path or "")
            if len(path_str) >= 3 and path_str[0] == "/" and path_str[2] == ":":
                path_str = path_str[1:]
            try:
                return str(Path(path_str).resolve()).lower()
            except OSError:
                return path_str.lower()
        if not raw.lower().startswith(("http://", "https://", "data:", "base64://")):
            try:
                return str(Path(raw).resolve()).lower()
            except OSError:
                return raw.lower()
        return raw

    @classmethod
    def _request_image_refs(cls, req, event: AstrMessageEvent) -> list[str]:
        refs: list[str] = []
        seen_keys: set[str] = set()

        def _add(raw_value: object) -> None:
            value = str(raw_value or "").strip()
            if not value:
                return
            key = cls._normalize_image_ref_key(value)
            if key in seen_keys:
                return
            seen_keys.add(key)
            refs.append(value)

        for ref in list(getattr(req, "image_urls", []) or []):
            _add(ref)
        for part in list(getattr(req, "extra_user_content_parts", []) or []):
            if isinstance(part, dict):
                kind = part.get("type")
                url = (part.get("image_url") or {}).get("url")
            else:
                kind = getattr(part, "type", "")
                image_url = getattr(part, "image_url", None)
                url = getattr(image_url, "url", None)
            if kind == "image_url":
                _add(url)
        # AstrBot 的 collect_initial_request + prepare_request_images 已经把
        # event.get_messages() 里的 Image 提取并预处理进 req.image_urls（且路径
        # 往往已被改写为压缩临时文件，与 component.url/file 字符串不同）。
        # 只有 req 里完全没有图片引用时，才回退扫描 event.get_messages()，
        # 避免把同一张图重复塞成两张送进视觉模型。
        if not refs:
            for component in list(event.get_messages() or []):
                if not isinstance(component, Image):
                    continue
                value = str(
                    getattr(component, "url", "")
                    or getattr(component, "file", "")
                    or getattr(component, "path", "")
                ).strip()
                _add(value)
        return refs

    @staticmethod
    def _strip_request_images(req) -> None:
        req.image_urls = []
        parts = []
        for part in list(getattr(req, "extra_user_content_parts", []) or []):
            if isinstance(part, dict):
                kind = part.get("type")
            else:
                kind = getattr(part, "type", "")
            if kind != "image_url":
                parts.append(part)
        req.extra_user_content_parts = parts

    @staticmethod
    def _all_incoming_images_are_platform_memes(event: AstrMessageEvent) -> bool:
        """判断这轮图片是否全是平台标记的表情包。

        AstrBot 的 Image 组件本身不带 subType，QQ/NapCat 的标记在
        raw_message 的 image 段里。普通饭菜/日常照片通常是 sub_type=0，
        不能因为组件缺字段就把表情包误判成日常图。
        """
        raw_event = getattr(getattr(event, "message_obj", None), "raw_message", None)
        if isinstance(raw_event, dict):
            raw_message = raw_event.get("message")
        elif raw_event is not None:
            raw_message = getattr(raw_event, "message", None)
        else:
            raw_message = None
        segments = (
            [seg for seg in raw_message if isinstance(seg, dict)]
            if isinstance(raw_message, list)
            else []
        )
        image_segments = [
            seg
            for seg in segments
            if str(seg.get("type", "") or "").strip().lower() == "image"
        ]
        has_mface = any(
            str(seg.get("type", "") or "").strip().lower()
            in ("mface", "marketface")
            for seg in segments
        )
        if not image_segments:
            return bool(has_mface)
        for seg in image_segments:
            data = seg.get("data") or {}
            if not isinstance(data, dict):
                return False
            sub_type = data.get("sub_type", data.get("subType"))
            if sub_type is None:
                return False
            try:
                if int(sub_type) != 1:
                    return False
            except (TypeError, ValueError):
                return False
        return True

    def _cached_image_refs(
        self, event: AstrMessageEvent, limit: int = 8
    ) -> list[str]:
        """Return original cached images across both verified owner accounts."""
        if not self._is_owner_private(event):
            return []
        import sqlite3
        from pathlib import Path

        db = _dfy_box_runtime().plugin_data_dir("astrbot_plugin_image_cache") / "image_origins.db"
        cache_root = _dfy_box_runtime().astrbot_data_dir() / "temp" / "astrbot_plugin_image_cache"
        owners = sorted(
            self._owner_aliases or {str(event.get_sender_id() or "").strip()}
        )
        owners = [owner for owner in owners if owner]
        if not db.is_file() or not owners:
            return []
        placeholders = ",".join("?" for _ in owners)
        try:
            conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=4)
            try:
                rows = conn.execute(
                    "SELECT image_key FROM image_origin "
                    "WHERE sender_id IN (" + placeholders + ") "
                    "AND COALESCE(group_id, '') = '' "
                    "ORDER BY last_seen_at DESC LIMIT ?",
                    (*owners, max(1, min(20, limit))),
                ).fetchall()
            finally:
                conn.close()
        except Exception as exc:  # noqa: BLE001
            logger.warning("[dafeiyu_clean] 取历史原图失败：%r", exc)
            return []
        refs: list[str] = []
        for (image_key,) in rows:
            key = str(image_key or "").strip()
            if len(key) < 2:
                continue
            matches = sorted(
                (cache_root / key[:2]).glob(f"{key}.*"),
                key=lambda path: path.stat().st_mtime,
                reverse=True,
            )
            if matches:
                refs.append(matches[0].resolve().as_uri())
        return refs

    async def _active_main_model_id(self, umo: str = "") -> str:
        """动态解析当前会话生效的主对话 Provider ID（替代硬编码旧模型名）。"""
        fallback = "dashscope/deepseek-v4.1-flash-1214-chat"
        try:
            prov = await self.context.get_using_provider_async(umo)
            if prov is not None:
                pid = _provider_id_of(prov)
                if pid:
                    return pid
        except Exception:
            pass
        return fallback

    @filter.on_llm_request(priority=50)
    async def perceive_images(self, event: AstrMessageEvent, req) -> None:
        """Give the reply model an exhaustive private observation (static & animated GIF/WebP) without raw pixels."""
        refs = self._request_image_refs(req, event)
        text = str(getattr(event, "message_str", "") or "").strip()
        is_content_q = asks_about_image_content(text)
        if is_content_q:
            if not refs and self._is_owner_private(event):
                refs = self._cached_image_refs(event)
            event.set_extra("_dafeiyu_image_content_question", True)
            if NATIVE_FLAGSHIP_VISION:
                if refs:
                    req.image_urls = list(refs)
                logger.info(
                    "[dafeiyu_clean] 图片内容被明确提问，本轮直看原图（%d 张）",
                    len(refs),
                )
                return
            logger.info(
                "[dafeiyu_clean] 图片内容被明确提问，本轮走 qwen4-35b-a3b 事无巨细看图桥接（%d 张）",
                len(refs),
            )
        cached = event.get_extra("magpie_image_observation")
        # 这张图旁边有文字或对方在明确追问图里内容时，不复用 Magpie 简略缓存，统一走 qwen4-max 事无巨细看图。
        if not is_content_q and isinstance(cached, dict) and cached.get("description") and not text:
            perceived = {
                "description": str(cached.get("description") or ""),
                "emotion": str(cached.get("emotion") or ""),
                "reaction_seed": "",
                "confidence": float(cached.get("confidence", 0.0) or 0.0),
            }
            self._strip_request_images(req)
            req.extra_user_content_parts.append(
                TextPart(text=semantic_block(perceived)).mark_as_temp()
            )
            event.set_extra("_dafeiyu_image_context", perceived)
            logger.info(
                "[dafeiyu_clean] 复用 Magpie 视觉分拣观察：%s",
                perceived["description"][:80],
            )
            return
        if not refs:
            return
        has_video = any(
            isinstance(component, Video)
            for component in list(event.get_messages() or [])
        )
        # 原生多模态旗舰直看：仅当主模型原生支持视觉且开启开关时启用
        if NATIVE_FLAGSHIP_VISION and not has_video and self._is_owner_private(event):
            extra_img_keys: set[str] = set()
            for part in list(getattr(req, "extra_user_content_parts", []) or []):
                if isinstance(part, dict):
                    kind, url = part.get("type"), (part.get("image_url") or {}).get("url")
                else:
                    kind = getattr(part, "type", "")
                    url = getattr(getattr(part, "image_url", None), "url", None)
                if kind == "image_url" and url:
                    extra_img_keys.add(self._normalize_image_ref_key(str(url)))
            req.image_urls = [
                ref for ref in refs if self._normalize_image_ref_key(ref) not in extra_img_keys
            ]
            sticker_hint = self._animated_sticker_hint(event)
            if sticker_hint:
                self._append_temp_part(
                    req,
                    "[注：这是你发来的 QQ 动图表情包，我看到的是首帧静态图，像真人一样直接接你的意思和情绪，不要把画面元素逐条念出来。]",
                )
            elif not is_content_q:
                self._append_temp_part(
                    req,
                    "[注：我直接看到了你发来的图；如果你没问图里是什么，像真人一样直接接你的意思或吐槽，不要把画面元素逐条描述一遍。]",
                )
            perceived = {
                "description": f"你发来 {len(refs)} 张图片（主模型原生直看）",
                "emotion": "",
                "reaction_seed": "",
                "confidence": 1.0,
            }
            event.set_extra("_dafeiyu_image_context", perceived)
            event.set_extra("_dafeiyu_native_images", len(refs))
            active_model = await self._active_main_model_id(
                str(getattr(event, "unified_msg_origin", "") or "")
            )
            event.set_extra(
                "_dafeiyu_vision_trace",
                {
                    "key": "vision",
                    "title": "Vision · 旗舰原生直看",
                    "model": f"native/{active_model}",
                    "elapsed_s": 0.0,
                    "summary": f"{len(refs)} 张图 | 原生直看（免中转）" + (" · 动图首帧" if sticker_hint else ""),
                    "output": f"原图直接交由主模型原生多模态视觉读取（{len(refs)} 张）。",
                },
            )
            logger.info(
                "[dafeiyu_clean] 原生多模态直看：%d 张图直接交给主模型（免中转）",
                len(refs),
            )
            return
        if not has_video:
            self._strip_request_images(req)
            if not text:
                logger.info(
                    "[dafeiyu_clean] 单独图片（%d 张）：走 qwen4-35b-a3b 事无巨细视觉感知",
                    len(refs),
                )
            else:
                logger.info(
                    "[dafeiyu_clean] 带文字图片（%d 张）：走 qwen4-35b-a3b 事无巨细视觉感知",
                    len(refs),
                )

        animated_notes: list[str] = []
        try:
            provider = (
                self.context.get_provider_by_id("dashscope/qwen4-35b-a3b-vision")
                or self.context.get_provider_by_id("dashscope/qwen4-max-vision")
                or self.context.get_provider_by_id("dashscope/deepseek-v4.1-flash-1214-vision")
            )
            if provider is None:
                provider = await self.context.get_using_provider_async(
                    event.unified_msg_origin
                )
            if provider is None:
                raise RuntimeError("no image-capable provider")
            prepared_refs, animated_notes = await asyncio.to_thread(
                prepare_vision_image_refs, refs
            )
            sticker_hint = self._animated_sticker_hint(event)
            if animated_notes:
                # 已抽取完整时序关键帧分镜，去掉旧版「仅首帧静态图」的误导提示
                sticker_hint = "这是一张 QQ 动图/动态表情包（已按时间顺序拼成多帧分镜图）。"
            system_prompt, prompt = build_perception_prompt(
                recent_lines=self._recent_lines(req),
                user_text=text,
                sticker_hint=sticker_hint,
                animated_notes=animated_notes,
                is_content_question=is_content_q,
            )
            t_vis = time.perf_counter()
            response = await asyncio.wait_for(
                provider.text_chat(
                    prompt=prompt,
                    image_urls=prepared_refs or refs,
                    system_prompt=system_prompt,
                    session_id=uuid.uuid4().hex,
                    persist=False,
                ),
                timeout=50,
            )
            vis_elapsed = round(time.perf_counter() - t_vis, 2)
            vis_raw = str(getattr(response, "completion_text", "") or "").strip()
            perceived = parse_perception(vis_raw)
            if perceived.get("confidence", 0.0) <= 0 and not perceived.get("description"):
                raise ValueError("empty image perception")
            anim_tag = " · 动图分镜" if animated_notes else ""
            event.set_extra(
                "_dafeiyu_vision_trace",
                {
                    "key": "vision",
                    "title": f"Vision · qwen4-35b-a3b 事无巨细看图{anim_tag}",
                    "model": _provider_id_of(provider),
                    "elapsed_s": vis_elapsed,
                    "summary": (
                        f"{len(refs)} 张图{anim_tag} | {len(str(perceived.get('description') or ''))}字"
                        f" | confidence={float(perceived.get('confidence', 0.0) or 0.0):.2f}"
                        f" | emotion={perceived.get('emotion') or '-'}"
                    ),
                    "output": vis_raw or str(perceived.get("description") or ""),
                    "extra": {
                        "description": str(perceived.get("description") or ""),
                        "emotion": str(perceived.get("emotion") or ""),
                        "reaction_seed": str(perceived.get("reaction_seed") or ""),
                        "sticker_hint": sticker_hint,
                        "animated": bool(animated_notes),
                    },
                },
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "[dafeiyu_clean] qwen4-35b-a3b 看图感知失败，本轮不把原图交给纯文本主回复：%r",
                exc,
            )
            perceived = {
                "description": "你发来了一张图，但我没能看清",
                "emotion": "",
                "reaction_seed": "",
                "confidence": 0.0,
            }

        self._strip_request_images(req)
        req.extra_user_content_parts.append(
            TextPart(
                text=semantic_block(perceived, is_content_question=is_content_q)
            ).mark_as_temp()
        )
        event.set_extra("_dafeiyu_image_context", perceived)
        logger.info(
            "[dafeiyu_clean] qwen4-35b-a3b 看图完成（%s，%d字）：%s | emotion=%s",
            "动图分镜" if animated_notes else "静图",
            len(str(perceived.get("description") or "")),
            str(perceived.get("description") or "")[:120],
            perceived.get("emotion", ""),
        )

    @filter.on_llm_request(priority=45)
    async def attach_qq_face_images(self, event: AstrMessageEvent, req) -> None:
        """将本轮 QQ 黄豆/超级/商城表情的高清 PNG 作为单轮临时图直传原生多模态主模型。"""
        if not NATIVE_FLAGSHIP_VISION or not self._is_owner_private(event):
            return
        specs = event.get_extra("_dafeiyu_face_specs")
        if not isinstance(specs, list) or not specs:
            return
        try:
            resolved = await asyncio.to_thread(resolve_face_data_uris_sync, specs, limit=3, timeout=3.5)
        except Exception as exc:  # noqa: BLE001
            logger.debug("[dafeiyu_clean] 拉取 QQ 表情高清图异常：%r", exc)
            return
        if not resolved:
            return
        parts = getattr(req, "extra_user_content_parts", None)
        if not isinstance(parts, list):
            parts = []
            req.extra_user_content_parts = parts
        names: list[str] = []
        for sp, data_uri in resolved:
            parts.append(ImageURLPart(image_url=ImageURLPart.ImageURL(url=data_uri)).mark_as_temp())
            names.append(str(sp.get("name") or sp.get("id") or ""))
        hint = (
            f"[注：附带的是你本轮发来的 QQ 表情高清画面（{'、'.join(names)}），"
            "结合看到的表情神态与含义像真人一样自然接话，不逐条描述画面、不提编号或截图。]"
        )
        parts.append(TextPart(text=hint).mark_as_temp())
        logger.info(
            "[dafeiyu_clean] QQ 表情真图直看：已附 %d 张高清 PNG 给主模型（%s）",
            len(resolved),
            "、".join(names),
        )

    async def _judge_desire(
        self,
        event: AstrMessageEvent,
        req,
        text: str,
        *,
        voice_available: bool,
    ) -> dict:
        provider = self.context.get_provider_by_id(
            "dashscope/qwen3.8-flash"
        )
        if provider is None:
            provider = self.context.get_provider_by_id(
                "deepseek/deepseek-flash-judge-low"
            )
        if provider is None:
            provider = await self.context.get_using_provider_async(
                event.unified_msg_origin
            )
        if provider is None:
            return fallback_decision(text)

        unseen_rows = list(self._unseen.get(self._owner_state_key(event.unified_msg_origin)) or [])[-1:]
        unseen = [
            f"对方：{row['text']}（你当时理解：{row['understanding']}）"
            for row in unseen_rows
        ]
        mod_hist = getattr(self, "_modality_history", None) or {}
        recent_mods = " → ".join((mod_hist.get(self._owner_state_key(event.unified_msg_origin)) or [])[-4:])
        system_prompt, prompt = build_desire_prompt(
            message=text[:800],
            recent_lines=self._recent_lines(req),
            affect=self._affect_snapshot(),
            unseen_lines=unseen,
            now_text=self._now_with_period(),
            recent_modalities=recent_mods,
        )
        t_judge = time.perf_counter()
        used_provider = provider
        try:
            response = await asyncio.wait_for(
                provider.text_chat(
                    prompt=prompt,
                    system_prompt=system_prompt,
                    session_id=uuid.uuid4().hex,
                    persist=False,
                ),
                timeout=15,
            )
        except Exception as exc:
            logger.warning(
                "[dafeiyu_clean] Qwen 接话判断失败，回退 DeepSeek judge：%r",
                exc,
            )
            provider = self.context.get_provider_by_id(
                "deepseek/deepseek-flash-judge-low"
            )
            if provider is None:
                raise
            used_provider = provider
            response = await asyncio.wait_for(
                provider.text_chat(
                    prompt=prompt,
                    system_prompt=system_prompt,
                    session_id=uuid.uuid4().hex,
                    persist=False,
                ),
                timeout=15,
            )
        raw_judge = str(getattr(response, "completion_text", "") or "").strip()
        decision = parse_decision(
            raw_judge,
            voice_available=voice_available,
        )
        decision["_raw"] = raw_judge
        decision["_provider"] = _provider_id_of(used_provider)
        decision["_elapsed"] = round(time.perf_counter() - t_judge, 2)
        decision["_recent_modalities"] = recent_mods
        return decision

    async def _route_memory(
        self,
        *,
        user_text: str,
        snapshot_rounds: list[list[dict]],
        long_items: list[dict],
        short_pool: list[dict],
    ) -> dict | None:
        """Call 2（与接话判断并行）：路由 40 轮上下文 + Top 6 长期记忆 + 40 轮外 20 槽短期关键轮。"""
        provider = self.context.get_provider_by_id("dashscope/deepseek-v4.1-flash-1214-router")
        if provider is None:
            provider = self.context.get_provider_by_id("dashscope/qwen3.8-flash")
        if provider is None:
            return None

        system_prompt, user_prompt = build_router_prompt(
            short_items=short_pool,
            recent_40_text=self._format_rounds_for_router(snapshot_rounds),
            n_rounds=len(snapshot_rounds),
            long_items=long_items,
            now_text=self._now_with_period(),
            user_text=user_text,
        )
        t0 = time.perf_counter()
        try:
            response = await asyncio.wait_for(
                provider.text_chat(
                    prompt=user_prompt,
                    system_prompt=system_prompt,
                    session_id=uuid.uuid4().hex,
                    persist=False,
                ),
                timeout=15,
            )
            raw = str(getattr(response, "completion_text", "") or "")
            parsed = parse_router_output(
                raw,
                max_rounds=len(snapshot_rounds) or DEFAULT_MAIN_CONTEXT_ROUNDS,
                max_long=len(long_items),
                max_short=len(short_pool),
                default_rounds=DEFAULT_MAIN_CONTEXT_ROUNDS,
            )
            parsed["_elapsed"] = round(time.perf_counter() - t0, 2)
            parsed["_provider"] = _provider_id_of(provider) or "dashscope/deepseek-v4.1-flash-1214-router"
            parsed["_raw"] = raw.strip()
            return parsed
        except Exception as exc:  # noqa: BLE001
            logger.warning("[dafeiyu_clean] DS4.1-1214 记忆路由失败，回退 Qwen3.8-Flash：%r", exc)
            fallback_provider = self.context.get_provider_by_id(
                "dashscope/qwen3.8-flash"
            )
            if fallback_provider is None:
                return None
            try:
                response = await asyncio.wait_for(
                    fallback_provider.text_chat(
                        prompt=user_prompt,
                        system_prompt=system_prompt,
                        session_id=uuid.uuid4().hex,
                        persist=False,
                    ),
                    timeout=18,
                )
                raw = str(getattr(response, "completion_text", "") or "")
                parsed = parse_router_output(
                    raw,
                    max_rounds=len(snapshot_rounds) or DEFAULT_MAIN_CONTEXT_ROUNDS,
                    max_long=len(long_items),
                    max_short=len(short_pool),
                    default_rounds=DEFAULT_MAIN_CONTEXT_ROUNDS,
                )
                parsed["_elapsed"] = round(time.perf_counter() - t0, 2)
                parsed["_provider"] = "ds4-fallback"
                parsed["_raw"] = raw.strip()
                return parsed
            except Exception as exc2:  # noqa: BLE001
                logger.warning("[dafeiyu_clean] 记忆路由回退亦失败，按默认上下文：%r", exc2)
                return None

    def _get_fish_heart_plugin(self):
        """查找已加载的 astrbot_plugin_fish_heart 插件实例，用于同步语义留白决策。"""
        get_stars = getattr(self.context, "get_all_stars", None)
        if not callable(get_stars):
            return None
        try:
            for meta in list(get_stars() or []):
                inst = getattr(meta, "star_cls", None)
                if inst is not None and hasattr(inst, "apply_owner_quiet_decision"):
                    return inst
        except Exception:
            return None
        return None

    def _apply_quiet_to_fish_heart(
        self,
        event: AstrMessageEvent,
        pc_gate: dict | None,
        raw_text: str,
    ) -> None:
        """将并行 ds1214 的语义留白决策（或降级正则）写回 fish_heart。"""
        if not self._is_owner_private(event) or event.get_extra("dafeiyu_pet"):
            return
        q_state = event.get_extra("_fish_quiet_state")
        if isinstance(q_state, dict) and q_state.get("skip_quiet"):
            return
        clean_t = (raw_text or "").strip()
        if not clean_t or clean_t.startswith("/"):
            return
        fh = self._get_fish_heart_plugin()
        if fh is None:
            return
        try:
            if pc_gate is None:
                fh.fallback_regex_quiet(clean_t)
                return
            if str(pc_gate.get("_mode") or "") != "llm":
                return
            fh.apply_owner_quiet_decision(
                str(pc_gate.get("quiet") or "none"),
                float(pc_gate.get("quiet_min") or 0),
                str(pc_gate.get("quiet_reason") or ""),
                source="ds1214",
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("[dafeiyu_clean] 同步语义留白至 fish_heart 失败：%r", exc)

    def _compute_chunked_rounds(
        self,
        owner_key: str,
        snapshot_rounds: list[list[dict]],
        *,
        min_keep: int = _CHUNKED_WINDOW_MIN,
        max_keep: int = _CHUNKED_WINDOW_MAX,
    ) -> int:
        """A1 固定块级滑窗：在 [min_keep, max_keep] 区间内锁死历史首条消息 ID，
        确保连续 ~10 轮对话内前缀字节级 100% 稳定，大幅提升主模型 Prompt Cache 命中率。
        """
        total = len(snapshot_rounds)
        if total <= min_keep:
            if total > 0:
                first_id = min((int(it.get("id") or 0) for it in snapshot_rounds[0] if int(it.get("id") or 0) > 0), default=0)
                if first_id > 0:
                    self._cache_anchor_msg_id[owner_key] = first_id
            return total

        anchor_id = int(self._cache_anchor_msg_id.get(owner_key) or 0)
        if anchor_id > 0:
            for idx, turn in enumerate(snapshot_rounds):
                turn_ids = [int(it.get("id") or 0) for it in turn if int(it.get("id") or 0) > 0]
                if anchor_id in turn_ids:
                    span = total - idx
                    if min_keep <= span <= max_keep:
                        return span
                    break

        # 初次建锚或跨过 max_keep 块边界：一次性前移至倒数 min_keep 轮
        new_start = max(0, total - min_keep)
        new_anchor = min(
            (int(it.get("id") or 0) for it in snapshot_rounds[new_start] if int(it.get("id") or 0) > 0),
            default=0,
        )
        if new_anchor > 0:
            self._cache_anchor_msg_id[owner_key] = new_anchor
        return total - new_start

    async def _judge_unified_stage1(
        self,
        *,
        user_text: str,
        snapshot_rounds: list[list[dict]],
        long_items: list[dict],
        is_owner_dm: bool,
        quiet_state: dict | None = None,
    ) -> tuple[dict | None, dict | None]:
        """A1 合并轻路由：用单次无思考 ds1214 同时完成电脑工具/大学生留白 + 长期记忆精选/场景追踪。"""
        if not is_owner_dm or not long_items:
            return None, None
        provider = self.context.get_provider_by_id("dashscope/deepseek-v4.1-flash-1214-router")
        if provider is None:
            return None, None

        clean_t = (user_text or "").strip()
        quiet_active = bool(isinstance(quiet_state, dict) and quiet_state.get("active"))
        recent_lines: list[str] = []
        for turn in (snapshot_rounds or [])[-4:]:
            for item in turn:
                body = " ".join(str(item.get("content") or "").split())[:120]
                if not body:
                    continue
                who = "你" if item.get("role") == "user" else "我"
                recent_lines.append(f"{who}: {body}")
        recent_block = "\n".join(recent_lines[-8:]) if recent_lines else "（无）"

        mem_lines: list[str] = []
        for i, item in enumerate(long_items[:6], start=1):
            summary = " ".join(str(item.get("summary") or item.get("raw") or "").split())[:160]
            if summary:
                mem_lines.append(f"M{i}: {summary}")
        mem_block = "\n".join(mem_lines) if mem_lines else "（无）"

        now_dt = datetime.now()
        weekdays = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")
        now_str = f"{now_dt.strftime('%Y-%m-%d')} {weekdays[now_dt.weekday()]} {now_dt.strftime('%H:%M')}"
        if quiet_active and isinstance(quiet_state, dict):
            q_reason = str(quiet_state.get("reason") or "忙碌")
            q_elapsed = int(quiet_state.get("elapsed_min") or 0)
            q_rem = int(quiet_state.get("remaining_min") or 0)
            q_until = str(quiet_state.get("until_str") or "")
            quiet_line = f"进行中：{q_reason}（{q_elapsed} 分钟前设置，还剩 {q_rem} 分钟，至 {q_until}）"
        else:
            quiet_line = "未开启"

        user_prompt = (
            f"【当前时间】{now_str}\n"
            f"【当前安静留白状态】{quiet_line}\n\n"
            f"【最近几轮对话】\n{recent_block}\n\n"
            f"【候选长期回忆（按相关度排序）】\n{mem_block}\n\n"
            f"【你本轮发来的消息】\n{clean_t[:320]}\n\n"
            "请只输出严格 JSON："
        )
        t0 = time.perf_counter()
        try:
            response = await asyncio.wait_for(
                provider.text_chat(
                    prompt=user_prompt,
                    system_prompt=UNIFIED_STAGE1_SYSTEM,
                    session_id=uuid.uuid4().hex,
                    persist=False,
                ),
                timeout=4.5,
            )
            raw = str(getattr(response, "completion_text", "") or "").strip()
            s_idx, e_idx = raw.find("{"), raw.rfind("}")
            if s_idx < 0 or e_idx <= s_idx:
                raise ValueError(f"non-json unified stage1 output: {raw[:60]!r}")
            obj = json.loads(raw[s_idx : e_idx + 1])
            if not isinstance(obj, dict):
                raise ValueError("unified stage1 output is not a JSON object")

            elapsed = round(time.perf_counter() - t0, 2)
            pid = _provider_id_of(provider) or "dashscope/deepseek-v4.1-flash-1214-router"
            q_act = str(obj.get("quiet") or "none").strip().lower()
            if q_act not in ("set", "clear", "keep", "none"):
                q_act = "none"
            if not quiet_active and q_act == "keep":
                q_act = "none"
            try:
                q_min = int(round(float(obj.get("quiet_min") or 0)))
            except (TypeError, ValueError):
                q_min = 0
            q_min = max(0, min(600, q_min)) if q_act == "set" else 0
            q_reason = " ".join(str(obj.get("quiet_reason") or "").split())[:16] if q_act == "set" else ""
            if q_act == "set" and q_min <= 0:
                q_act = "none"

            raw_long = obj.get("long") or []
            long_ids: list[int] = []
            max_long_idx = min(6, len(long_items))
            if isinstance(raw_long, list):
                for v in raw_long:
                    try:
                        iv = int(str(v).lstrip("Mm"))
                        if 1 <= iv <= max_long_idx and iv not in long_ids:
                            long_ids.append(iv)
                    except (TypeError, ValueError):
                        continue
            long_ids = long_ids[:3]
            scene = " ".join(str(obj.get("scene") or "线上日常").split())[:36] or "线上日常"

            pc_gate = {
                "pc": bool(obj.get("pc", False)),
                "screen": bool(obj.get("screen", False)),
                "engine": bool(obj.get("engine", False)),
                "quiet": q_act,
                "quiet_min": q_min,
                "quiet_reason": q_reason,
                "_mode": "unified_llm",
                "_provider": pid,
                "_elapsed": elapsed,
                "_raw": raw,
            }
            route = {
                "context_rounds": _CHUNKED_WINDOW_MIN,
                "pin_rounds": [],
                "long_ids": long_ids,
                "short_ids": [],
                "save_r40": "",
                "save_round_idx": 0,
                "scene": scene,
                "_provider": f"{pid}(unified)",
                "_elapsed": elapsed,
                "_raw": raw,
                "_unified": True,
            }
            return route, pc_gate
        except Exception as exc:  # noqa: BLE001
            logger.debug("[dafeiyu_clean] A1 合并轻路由失败，回退原有并发路由：%r", exc)
            return None, None

    def _inject_desktop_context_hint(self, event: AstrMessageEvent, req, raw_text: str, is_owner_dm: bool) -> None:
        """U3-b 零开销读取常驻守护进程写入的 WinRT SMTC/前台场景快照，单轮临时注入（严格主人门控+防重+绝不破坏前缀缓存）。"""
        if not is_owner_dm or not raw_text or raw_text.startswith("/"):
            return
        if event.get_extra("_dafeiyu_desktop_ctx_injected"):
            return
        try:
            if not _DESKTOP_CONTEXT_PATH.is_file():
                return
            ctx = json.loads(_DESKTOP_CONTEXT_PATH.read_text(encoding="utf-8"))
            if not isinstance(ctx, dict) or ctx.get("privacy_redacted"):
                return
            ts = float(ctx.get("ts") or 0.0)
            age = time.time() - ts
            if ts <= 0 or age < -10.0 or age > 90.0:
                return
            media = ctx.get("media")
            if isinstance(media, dict) and media.get("playing"):
                m_title = str(media.get("title") or "").strip()[:48]
                m_artist = str(media.get("artist") or "").strip()[:32]
                if m_title:
                    who = f"（{m_artist}）" if m_artist else ""
                    self._append_temp_part(
                        req,
                        f"[桌面顺眼感知：电脑/耳机里这会儿正放着《{m_title}》{who}；"
                        "自然知道就行，没聊到音乐时别刻意点破，聊到或氛围合适时再自然顺嘴接上。]",
                    )
                    event.set_extra("_dafeiyu_desktop_ctx_injected", True)
                    return
            user_active = ctx.get("user_active") is not False and float(ctx.get("input_idle_sec") or 0.0) < 180.0
            scene = str(ctx.get("scene") or "idle").strip()
            label = str(ctx.get("label") or "").strip()
            if user_active and scene in {"coding", "gaming", "watching", "studying"} and label:
                self._append_temp_part(
                    req,
                    f"[桌面顺眼感知：你这会儿电脑前状态偏「{label}」；"
                    "自然知道就行，没聊到别刻意点破，不要提软件窗口名或监控。]",
                )
                event.set_extra("_dafeiyu_desktop_ctx_injected", True)
        except Exception:  # noqa: BLE001
            pass

    def _inject_recent_asr_emotion_hint(self, req, raw_text: str, is_owner_dm: bool) -> None:
        """S3 若主人刚发来语音条且常驻 SenseVoice 检出明显情绪/副语言事件，单轮临时注入给主模型。"""
        if not is_owner_dm or not raw_text or raw_text.startswith("/"):
            return
        try:
            if not _LAST_ASR_META_PATH.is_file():
                return
            meta = json.loads(_LAST_ASR_META_PATH.read_text(encoding="utf-8"))
            if not isinstance(meta, dict):
                return
            ts = float(meta.get("ts") or 0.0)
            hint = str(meta.get("hint") or "").strip()
            asr_text = str(meta.get("text") or "").strip()
            if not hint or ts <= self._last_asr_meta_ts or (time.time() - ts) > 45.0:
                return
            # 确认当前消息确实包含这段语音转写（防止单字打字误命中旧语音）
            norm_raw = re.sub(r"[\s，。！？、,.!?]", "", raw_text)
            norm_asr = re.sub(r"[\s，。！？、,.!?]", "", asr_text)
            if len(norm_raw) < 2 or not norm_asr or (norm_asr[:10] not in norm_raw and norm_raw[:10] not in norm_asr):
                return
            self._last_asr_meta_ts = ts
            self._append_temp_part(
                req,
                f"[你刚发来的这条语音里听起来：{hint}——顺着真实语气自然回应即可，别生硬说“系统提示你笑了/叹气了”]",
            )
            logger.info("[dafeiyu_clean] 已注入 S3 SenseVoice 语音情绪微标：%s", hint)
        except Exception:
            pass

    async def _judge_pc_tools(
        self,
        *,
        user_text: str,
        snapshot_rounds: list[list[dict]],
        is_owner_dm: bool,
        has_memory_recall: bool,
        quiet_state: dict | None = None,
    ) -> dict | None:
        """并行轻量电脑工具 + 大学生安静留白语义判断（无思考 ds1214-router，超时 4s 回退兜底）。"""
        if not is_owner_dm:
            return None
        clean_t = (user_text or "").strip()
        quiet_active = bool(isinstance(quiet_state, dict) and quiet_state.get("active"))
        if not clean_t:
            return {
                "pc": False,
                "screen": False,
                "engine": False,
                "quiet": "none",
                "quiet_min": 0,
                "quiet_reason": "",
                "_mode": "empty_bypass",
                "_elapsed": 0.0,
            }
        if not has_memory_recall and not quiet_active and len(clean_t) <= 8 and _PURE_SHORT_CHAT_RE.match(clean_t):
            return {
                "pc": False,
                "screen": False,
                "engine": False,
                "quiet": "none",
                "quiet_min": 0,
                "quiet_reason": "",
                "_mode": "short_chat_bypass",
                "_elapsed": 0.0,
            }

        provider = self.context.get_provider_by_id("dashscope/deepseek-v4.1-flash-1214-router")
        if provider is None:
            return None

        recent_lines: list[str] = []
        for turn in (snapshot_rounds or [])[-2:]:
            for item in turn:
                body = " ".join(str(item.get("content") or "").split())[:100]
                if not body:
                    continue
                who = "用户" if item.get("role") == "user" else "助手"
                recent_lines.append(f"{who}: {body}")
        recent_block = "\n".join(recent_lines[-4:]) if recent_lines else "（无）"
        now_dt = datetime.now()
        weekdays = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")
        now_str = f"{now_dt.strftime('%Y-%m-%d')} {weekdays[now_dt.weekday()]} {now_dt.strftime('%H:%M')}"
        if quiet_active and isinstance(quiet_state, dict):
            q_reason = str(quiet_state.get("reason") or "忙碌")
            q_elapsed = int(quiet_state.get("elapsed_min") or 0)
            q_rem = int(quiet_state.get("remaining_min") or 0)
            q_until = str(quiet_state.get("until_str") or "")
            quiet_line = f"进行中：{q_reason}（{q_elapsed} 分钟前设置，还剩 {q_rem} 分钟，至 {q_until}）"
        else:
            quiet_line = "未开启"
        user_prompt = (
            f"【当前时间】{now_str}\n"
            f"【当前安静留白状态】{quiet_line}\n\n"
            f"【最近两轮对话】\n{recent_block}\n\n"
            f"【用户本轮消息】\n{clean_t[:300]}\n\n"
            "请只输出严格 JSON："
        )
        t0 = time.perf_counter()
        try:
            response = await asyncio.wait_for(
                provider.text_chat(
                    prompt=user_prompt,
                    system_prompt=PC_GATE_SYSTEM,
                    session_id=uuid.uuid4().hex,
                    persist=False,
                ),
                timeout=4.0,
            )
            raw = str(getattr(response, "completion_text", "") or "").strip()
            s_idx, e_idx = raw.find("{"), raw.rfind("}")
            if s_idx < 0 or e_idx <= s_idx:
                raise ValueError(f"non-json pc gate output: {raw[:60]!r}")
            obj = json.loads(raw[s_idx : e_idx + 1])
            if not isinstance(obj, dict):
                raise ValueError("pc gate output is not a JSON object")
            q_act = str(obj.get("quiet") or "none").strip().lower()
            if q_act not in ("set", "clear", "keep", "none"):
                q_act = "none"
            if not quiet_active and q_act == "keep":
                q_act = "none"
            try:
                q_min = int(round(float(obj.get("quiet_min") or 0)))
            except (TypeError, ValueError):
                q_min = 0
            q_min = max(0, min(660, q_min)) if q_act == "set" else 0
            q_reason = " ".join(str(obj.get("quiet_reason") or "").split())[:16] if q_act == "set" else ""
            if q_act == "set" and q_min <= 0:
                q_act = "none"
            return {
                "pc": bool(obj.get("pc", False)),
                "screen": bool(obj.get("screen", False)),
                "engine": bool(obj.get("engine", False)),
                "quiet": q_act,
                "quiet_min": q_min,
                "quiet_reason": q_reason,
                "_mode": "llm",
                "_provider": _provider_id_of(provider) or "dashscope/deepseek-v4.1-flash-1214-router",
                "_elapsed": round(time.perf_counter() - t0, 2),
                "_raw": raw,
            }
        except Exception as exc:  # noqa: BLE001
            logger.debug("[dafeiyu_clean] 并行 ds1214 电脑/留白判断降级回正则：%r", exc)
            return None

    async def _run_desire_gate_task(
        self,
        event: AstrMessageEvent,
        req,
        text: str,
        judge_text: str,
    ) -> dict | None:
        """Call 1（与记忆路由并行）：判断是否回复、语音与语气。"""
        if not REPLY_DESIRE_GATE_ENABLED:
            return None
        umo = event.unified_msg_origin or ""
        if (
            not umo.startswith("大肥鱼:FriendMessage:")
            or not judge_text
            or text.startswith("/")
            or event.get_extra("dafeiyu_pet")
            or event.get_extra("force_tts")
            or _VOICE_ASK.search(text)
        ):
            return None
        try:
            voice_available = await self._voice_available(event)
            return await self._judge_desire(
                event,
                req,
                judge_text,
                voice_available=voice_available,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "[dafeiyu_clean] 接话欲望判断失败，本轮按正常回复：%r",
                exc,
            )
            return fallback_decision(text)

    @staticmethod
    def _append_temp_part(req, text: str) -> None:
        body = (text or "").strip()
        if not body:
            return
        parts = getattr(req, "extra_user_content_parts", None)
        if isinstance(parts, list):
            parts.append(TextPart(text=body).mark_as_temp())
        else:
            req.system_prompt = (req.system_prompt or "") + "\n\n" + body

    def _gate_unused_tools(self, event: AstrMessageEvent, req, raw_text: str) -> None:
        """动态工具门控：按本轮语境移除无关工具 Schema，削减 ~40% 输入 token 开销并减少误调用。"""
        ft = getattr(req, "func_tool", None)
        if ft is None or not getattr(ft, "tools", None):
            return
        tool_names = {getattr(t, "name", "") for t in (ft.tools or [])}
        removed: list[str] = []

        def _drop(*names: str) -> None:
            for nm in names:
                if nm in tool_names:
                    try:
                        ft.remove_tool(nm)
                        tool_names.discard(nm)
                        removed.append(nm)
                    except Exception:
                        pass

        # 始终禁用内置 send_message_to_user（语音/文字统一由出站链管理）
        _drop("send_message_to_user")

        # 仅私聊/常规聊天做按需裁剪（保留 100% 触发能力）
        text = (raw_text or "").strip()
        recent_tail = " ".join(self._recent_lines(req)[-4:])
        probe = f"{text}\n{recent_tail}"
        extra_txt = "\n".join(
            self._part_text(p) for p in (getattr(req, "extra_user_content_parts", None) or [])
        )
        has_video = (
            any(isinstance(c, Video) for c in list(event.get_messages() or []))
            or "[视频理解资源]" in extra_txt
            or bool(_VIDEO_TOOL_KW_RE.search(probe))
        )
        if not has_video:
            _drop("video_overview", "video_inspect", "live_observe")

        # 保持 open_link 常驻，与 search_web 形成「先搜列表 -> 点开深读」闭环（单参数轻量 Schema）

        has_img_in_msg = bool(self._request_image_refs(req, event)) or bool(
            event.get_extra("_dafeiyu_native_images")
        )
        if not _IMG_TOOL_KW_RE.search(text):
            _drop("read_local_image", "search_cached_images", "send_blue_fat_fish_image")

        # 有精标大肥鱼动图工具时隐藏 meme_magpie 重复发图工具（自动配图钩子不受影响；同时兼容新旧工具名）
        if "send_whale_sticker" in tool_names:
            _drop("magpie_search_meme", "magpie_send_meme", "search_meme", "send_meme")
        if not has_img_in_msg and not _STEAL_TOOL_KW_RE.search(text):
            _drop("magpie_steal_meme", "steal_sticker")

        if not _ARCHIVE_TOOL_KW_RE.search(text):
            _drop("search_chat_archive")

        if not self._is_owner_private(event) or not (
            _MEM_NOTE_TOOL_KW_RE.search(text) or _MEM_NOTE_TOOL_KW_RE.search(recent_tail)
        ):
            _drop("update_memory_note")

        _umo_s = str(getattr(event, "unified_msg_origin", "") or "").strip()
        _is_pet = _umo_s.endswith("!desk-pet") or bool(event.get_extra("dafeiyu_pet"))
        _has_pending_pc = "confirm_pc_task" in tool_names
        _pc_gate = event.get_extra("_dafeiyu_pc_gate")

        if self._is_owner_private(event) and isinstance(_pc_gate, dict):
            _need_engine = bool(_pc_gate.get("engine"))
            _need_screen = bool(_pc_gate.get("screen"))
            _need_pc = _has_pending_pc or bool(_pc_gate.get("pc")) or _need_screen or _need_engine
        else:
            _need_engine = bool(_PC_ENGINE_TOOL_KW_RE.search(text))
            _need_screen = bool(_SCREEN_TOOL_KW_RE.search(text)) or (
                not _CASUAL_GREETING_RE.match(text) and bool(_SCREEN_FOLLOWUP_RE.search(recent_tail))
            )
            _need_pc = (
                _has_pending_pc
                or _need_screen
                or _need_engine
                or bool(_PC_TOOL_KW_RE.search(text))
                or (not _CASUAL_GREETING_RE.match(text) and bool(_PC_FOLLOWUP_RE.search(recent_tail)))
            )

        if not self._is_owner_private(event) or not _need_engine:
            _drop("set_pc_engine")
        if not (self._is_owner_private(event) or _is_pet) or not _need_screen:
            _drop("control_pc_screen")
        if not (self._is_owner_private(event) or _is_pet) or not _need_pc:
            _drop("peek_pc", "send_pc_file", "run_pc_task")

        if not self._is_owner_private(event):
            _drop("set_signature")

        if removed:
            logger.info(
                "[dafeiyu_clean] 动态工具门控：隐藏 %d 个本轮无关工具（剩余 %d 个）：%s",
                len(removed),
                len(tool_names),
                ", ".join(removed),
            )

    @filter.on_llm_request(priority=-25)
    async def tell_voice(self, event: AstrMessageEvent, req):
        if event.get_extra("_dafeiyu_no_reply"):
            return
        raw_text = (event.message_str or "").strip()
        try:
            self._gate_unused_tools(event, req, raw_text)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[dafeiyu_clean] 动态工具门控异常：{e}")
        try:
            await self._patch_tts()
        except Exception:  # noqa: BLE001
            pass
        cid = getattr(getattr(req, "conversation", None), "cid", None)
        if not event.get_extra("_dafeiyu_turn"):
            event.set_extra("_dafeiyu_turn", (uuid.uuid4().hex, cid))
        # 当前时间放进单轮 temp 块（自然中文时段表达，不随分钟变动污染 system_prompt 前缀缓存）
        if not event.get_extra("_dafeiyu_time_injected"):
            time_line, _ = self._time_anchor_line(None)
            self._append_temp_part(req, time_line)
            event.set_extra("_dafeiyu_time_injected", True)
        try:
            available = await self._voice_available(event)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[dafeiyu_clean] 没读出语音开没开，这次不跟她提语音：{e}")
            available = None
        is_explicit_voice_ask = bool(
            raw_text
            and not raw_text.startswith("/")
            and "FriendMessage" in (event.unified_msg_origin or "")
            and _VOICE_ASK.search(raw_text)
        )
        if available is not None:
            decision = event.get_extra("_dafeiyu_desire_decision")
            if decision:
                if decision.get("voice"):
                    self._append_temp_part(req, VOICE_DELIVERY_NOTE)
            elif FLAGSHIP_SELF_DECIDES_VOICE and available and not is_explicit_voice_ask:
                v_key_mod = self._owner_state_key(event.unified_msg_origin)
                mod_list = (getattr(self, "_modality_history", None) or {}).get(v_key_mod) or []
                mod_str = f"最近几轮回复方式：{' → '.join(mod_list[-4:])}。" if mod_list else ""
                self._append_temp_part(
                    req,
                    f"### 【语音通道协议（独立于文字与动作）】\n"
                    f"{mod_str}方括号`[...]`**仅作为底层音频合成或静默触发开关**，绝不是动作或神态描写：\n"
                    "- **默认打字**（日常闲聊、吐槽、斗嘴、碎句、办事优先打字）：不写任何方括号，直接输出口语正文。\n"
                    "- **需要开口发语音时**（撒娇、哄睡、安慰、想念、亲密或情绪很浓时再开口，不必连着每轮都发语音）：只在整条回复**最开头**放置且仅放以下 7 个官方语音开关之一，后面直接接一两句短口语正文：\n"
                    "  `[笑]` `[轻笑]` `[叹气]` `[哈欠]` `[耳语]` `[清嗓子]` `[咳嗽]`\n"
                    "- **无需回复时**：若话题自然收尾确实无需再接，仅回复 `[SILENT]`。\n"
                    "- **硬限制**：严禁自创、改写或拼接其他任何方括号（如`[哼了一声]`、`[抱怀里]`、`[微笑]`、`[委屈]`均属违规）；严禁复读历史时间方括号，严禁在正文中间插入方括号，也不要在话里解释标签。",
                )
            elif not available:
                self._append_temp_part(req, voice_prompt(False))
            else:
                self._append_temp_part(req, voice_prompt(available))
        if is_explicit_voice_ask:
            event.set_extra("force_tts", True)
            self._append_temp_part(
                req,
                "【这一轮必须用语音说】你明说了想听我的声音。请在最开头放且仅放 1 个最贴合此刻语气的官方语音开关（只能从 `[轻笑]` `[耳语]` `[笑]` `[叹气]` `[哈欠]` `[清嗓子]` `[咳嗽]` 里选一，严禁自造 `[低声]` `[哼了一声]` 等其他方括号），像真人按住语音键随口说几秒那样自然口语说给你听，别列点、别写 Markdown。",
            )
            logger.info("[dafeiyu_clean] 他要求发语音，这一轮强制用语音回")
        v_key = self._owner_state_key(event.unified_msg_origin)
        is_owner_ctx = self._is_owner_private(event)
        self._inject_recent_asr_emotion_hint(req, raw_text, is_owner_dm=is_owner_ctx)
        self._inject_desktop_context_hint(event, req, raw_text, is_owner_dm=is_owner_ctx)
        last = self.voiced.pop(v_key, None)
        if (last and time.time() - last["t"] < VOICE_NOTE_TTL
                and (v_key == "大肥鱼:FriendMessage:owner" or not last["cid"] or not cid or last["cid"] == cid)):
            req.extra_user_content_parts.append(TextPart(text=voice_note(last["said"])).mark_as_temp())
            logger.info("[dafeiyu_clean] 告诉她上一条是念成语音发出去的")

    @filter.after_message_sent()
    async def remember_voice(self, event: AstrMessageEvent):
        result = event.get_result()
        if not result or not result.chain or not result.is_llm_result():
            return
        try:
            oq = self._load_outbound_queue()
            if oq is not None:
                oq.get_hub(self.context).note_external_send(
                    event.unified_msg_origin,
                    result.chain,
                    lane="tts_reply",
                )
        except Exception:  # noqa: BLE001
            pass
        has_record = any(isinstance(c, Record) for c in result.chain)
        umo_raw = str(event.unified_msg_origin or "")
        umo_key = self._owner_state_key(umo_raw)
        if umo_raw.startswith("大肥鱼:FriendMessage:"):
            if not hasattr(self, "_modality_history"):
                self._modality_history = {}
            hist_list = self._modality_history.pop(umo_key, None) or []
            hist_list.append("语音" if has_record else "文字")
            if len(hist_list) > 6:
                del hist_list[:-6]
            self._modality_history[umo_key] = hist_list
            while len(self._modality_history) > 64:
                self._modality_history.pop(next(iter(self._modality_history)), None)
        if umo_raw.startswith("大肥鱼:FriendMessage:"):
            try:
                trace = event.get_extra("_dafeiyu_turn_trace")
                if not isinstance(trace, dict):
                    sender_id = str(getattr(event, "get_sender_id", lambda: "")() or "")
                    sender_name = str(getattr(event, "get_sender_name", lambda: "")() or "")
                    trace = {
                        "id": uuid.uuid4().hex[:12],
                        "ts": datetime.now().astimezone().isoformat(timespec="seconds"),
                        "ts_unix": round(time.time(), 3),
                        "kind": "chat",
                        "umo": umo_raw,
                        "sender": f"{sender_name} ({sender_id})" if sender_name and sender_id else sender_name or sender_id or umo_raw,
                        "user_text": str(getattr(event, "message_str", "") or "").strip(),
                        "replied": True,
                        "delivery": "文字",
                        "voice_tag": "",
                        "elapsed_s": 0.0,
                        "layers": [],
                    }
                    event.set_extra("_dafeiyu_turn_trace", trace)
                all_segments: list[str] = trace.setdefault("_sent_segments", [])
                # 先把本批次前刚产生的工具调用插进时间线
                pending_tools: list[str] = trace.get("_pending_tools") or []
                if pending_tools:
                    for tc in pending_tools:
                        all_segments.append(tc)
                    trace["_pending_tools"] = []
                batch_segments: list[str] = []
                for comp in result.chain:
                    if isinstance(comp, Plain) and (comp.text or "").strip():
                        trace["_has_plain"] = True
                        batch_segments.append(f"[文字] {comp.text.strip()}")
                    elif isinstance(comp, Record):
                        trace["_has_record"] = True
                        spoken = strip_voice_tag(getattr(comp, "text", "") or "").strip()
                        batch_segments.append(f"[语音] {spoken or '(音频)'}")
                    elif isinstance(comp, Image):
                        trace["_has_img"] = True
                        batch_segments.append("[图片/表情]")
                    elif isinstance(comp, Video):
                        batch_segments.append("[视频]")
                all_segments.extend(batch_segments)
                send_batches = int(trace.get("_send_batches") or 0) + 1
                trace["_send_batches"] = send_batches
                tot_plain = bool(trace.get("_has_plain"))
                tot_record = bool(trace.get("_has_record"))
                tot_img = bool(trace.get("_has_img"))
                if tot_record and tot_plain:
                    delivery = "文字+语音"
                elif tot_record:
                    delivery = "语音"
                else:
                    delivery = "文字"
                if tot_img:
                    delivery += "+图"
                vtag = str(event.get_extra("_dafeiyu_voice_tag") or "")
                if vtag == NO_VOICE_TAG:
                    vtag = ""
                if not vtag:
                    vtag = str(trace.get("voice_tag") or "")
                main_model = await self._active_main_model_id(umo_raw)
                main_replies = trace.get("_main_replies") or []
                clean_reply = "\n\n".join(r.get("clean", "") for r in main_replies if r.get("clean")).strip()
                raw_reply = "\n\n".join(r.get("raw", "") for r in main_replies if r.get("raw")).strip()
                out_text = "\n".join(all_segments) if all_segments else clean_reply
                msg_seg_count = sum(1 for s in all_segments if not s.startswith("[调用工具]"))
                started_perf = float(trace.get("_started_perf") or 0.0)
                total_elapsed = round(time.perf_counter() - started_perf, 2) if started_perf > 0 else 0.0
                trace["delivery"] = delivery
                trace["voice_tag"] = vtag
                trace["elapsed_s"] = total_elapsed
                main_layer = {
                    "key": "main_reply",
                    "title": "Stage 3 · 主回复与出站",
                    "model": main_model,
                    "elapsed_s": total_elapsed,
                    "summary": (
                        f"交付={delivery}"
                        + (f" | 标签={vtag}" if vtag else "")
                        + f" | 共 {msg_seg_count} 段"
                        + (f"（分 {send_batches} 次发出）" if send_batches > 1 else "")
                    ),
                    "output": out_text,
                    "extra": {
                        "raw_reply": raw_reply if raw_reply and raw_reply != clean_reply else "",
                        "clean_reply": clean_reply if clean_reply and clean_reply != out_text else "",
                    },
                }
                existing_idx = next(
                    (i for i, ly in enumerate(trace["layers"]) if isinstance(ly, dict) and ly.get("key") == "main_reply"),
                    -1,
                )
                if existing_idx >= 0:
                    trace["layers"][existing_idx] = main_layer
                else:
                    trace["layers"].append(main_layer)
                await asyncio.to_thread(
                    _append_turn_trace,
                    {k: v for k, v in trace.items() if not k.startswith("_")},
                )
            except Exception as exc:  # noqa: BLE001
                logger.debug("[dafeiyu_clean] 记录 Stage 3 轮次日志失败：%s", exc)
        said = [strip_voice_tag(c.text).strip() for c in result.chain
                if isinstance(c, Record) and isinstance(getattr(c, "text", None), str) and c.text.strip()]
        if not said:
            return
        turn, cid = event.get_extra("_dafeiyu_turn") or (None, None)
        umo = umo_key
        last = self.voiced.get(umo)
        if last and turn and last["turn"] == turn:
            last["said"] += said  # 同一轮里先后发了几次（中间调了工具），接着记
        else:
            self.voiced[umo] = {"turn": turn, "cid": cid, "t": time.time(), "said": said}
        if len(self.voiced) > 500:
            for k in sorted(self.voiced, key=lambda k: self.voiced[k]["t"])[:100]:
                self.voiced.pop(k, None)

    @filter.on_llm_request(priority=-20)
    async def private_self_reflection(self, event: AstrMessageEvent, req):
        """四阶段私聊编排：Stage 1 (接话判断 ∥ 记忆路由) → 代码优先级去重 → Stage 2 (纯念头自省) → Stage 3 (输出层)。"""
        if event.get_extra("_dafeiyu_self_reflection_done"):
            return
        if event.get_extra("_dafeiyu_no_reply"):
            return
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        if ":FriendMessage:" not in umo:
            return
        raw_text = str(getattr(event, "message_str", "") or "").strip()
        image = self._image_for_self(event)
        if not raw_text and image.startswith("（这轮没有图）"):
            return
        if raw_text.startswith("/"):
            return
        event.set_extra("_dafeiyu_self_reflection_done", True)

        image_context = event.get_extra("_dafeiyu_image_context") or {}
        judge_text = raw_text
        if not judge_text and image_context:
            judge_text = (
                "（你没有打字，只发来图片或表情。我看到："
                f"{image_context.get('description') or '你发来了一张图'}；"
                f"情绪：{image_context.get('emotion') or '未明'}；"
                f"我自然的反应方向：{image_context.get('reaction_seed') or '未定'}。）"
            )
        text = raw_text or "（你发来一张图，没有文字）"

        # 初始化本轮全层追踪记录
        sender_id = str(getattr(event, "get_sender_id", lambda: "")() or "")
        sender_name = str(getattr(event, "get_sender_name", lambda: "")() or "")
        sender_label = (f"{sender_name} ({sender_id})" if sender_name and sender_id else sender_name or sender_id or umo)
        trace_user_text = raw_text or text
        if raw_text and isinstance(image_context, dict) and image_context.get("description"):
            _tdesc = " ".join(str(image_context["description"]).split())[:120]
            if _tdesc and "[附图片：" not in trace_user_text:
                trace_user_text = f"{trace_user_text}\n[附图片：{_tdesc}]"
        turn_trace = {
            "id": uuid.uuid4().hex[:12],
            "ts": datetime.now().astimezone().isoformat(timespec="seconds"),
            "ts_unix": round(time.time(), 3),
            "kind": "chat",
            "umo": umo,
            "sender": sender_label,
            "user_text": trace_user_text,
            "replied": True,
            "delivery": "文字",
            "voice_tag": "",
            "elapsed_s": 0.0,
            "layers": [],
            "_started_perf": time.perf_counter(),
        }
        vis_trace = event.get_extra("_dafeiyu_vision_trace")
        if isinstance(vis_trace, dict):
            turn_trace["layers"].append(vis_trace)
        event.set_extra("_dafeiyu_turn_trace", turn_trace)

        # 1. 本地预准备（<10ms）：摘除鱼心状态、加载 40 轮快照、同步 40 轮外 20 槽短期关键轮、拆分 Top 6 长期记忆
        state = self._take_fish_state(event, req) or "（本轮没有额外状态）"
        if "【我此刻的状态】" not in state:
            full_prompt = str(getattr(req, "system_prompt", "") or "")
            state_lines = [
                line.strip()
                for line in full_prompt.splitlines()
                if line.strip().startswith(("【我此刻的状态】", "我当前的状态：", "我此刻的情绪倾向："))
            ]
            if state_lines:
                state = "\n".join(state_lines)
            else:
                aff = self._affect_snapshot()
                drv = (aff.get("drives") if isinstance(aff, dict) else None) or {}
                if drv:
                    base_line = (
                        f"【我此刻的状态】我当前心境：{aff.get('mode') or 'calm'}｜"
                        f"依恋 {float(drv.get('attachment', 50)):.0f} "
                        f"亲密 {float(drv.get('intimacy', 50)):.0f} "
                        f"开心 {float(drv.get('joy', 50)):.0f} "
                        f"压力 {float(drv.get('stress', 10)):.0f} "
                        f"疲惫 {float(drv.get('fatigue', 20)):.0f}"
                    )
                    state = base_line if state == "（本轮没有额外状态）" else f"{base_line}\n\n{state}"

        snapshot_rounds = await asyncio.to_thread(
            self._load_recent_rounds, event, SELF_REFLECTION_ROUNDS
        )
        is_owner_dm = self._is_owner_private(event)
        min_40_msg_id = 0
        min_40_ts = 0.0
        if snapshot_rounds:
            first_ids = [int(it.get("id") or 0) for it in snapshot_rounds[0] if int(it.get("id") or 0) > 0]
            min_40_msg_id = min(first_ids) if first_ids else 0
            min_40_ts = min((float(it.get("ts") or 0.0) for it in snapshot_rounds[0]), default=0.0)
        short_pool = (
            self._short_key_store.sync_and_get_active(min_40_msg_id, min_40_ts)
            if (is_owner_dm and SHORT_TERM_POOL_ENABLED)
            else []
        )

        memory_parts = self._memory_parts(req)
        raw_memory = "\n\n".join(self._part_text(part) for part in memory_parts).strip()
        parsed_mem_block = split_livingmemory_block(raw_memory)
        long_items = parsed_mem_block.get("items") or []

        # 2. Stage 1：2-Call 架构仅跑记忆路由 ∥ 并行 ds1214 轻量电脑工具意图判断（语音/静默由旗舰主模型亲决）
        t_stage1 = time.perf_counter()
        router_bypassed = False
        pc_gate: dict | None = None
        if FLAGSHIP_SELF_DECIDES_VOICE:
            decision = None
            _fish_quiet_state = event.get_extra("_fish_quiet_state")
            if not long_items and not short_pool:
                route = None
                router_bypassed = True
                pc_gate = await self._judge_pc_tools(
                    user_text=text,
                    snapshot_rounds=snapshot_rounds,
                    is_owner_dm=is_owner_dm,
                    has_memory_recall=False,
                    quiet_state=_fish_quiet_state,
                )
                turn_trace["layers"].append(
                    {
                        "key": "memory_router",
                        "title": "Stage 1b · 记忆与上下文路由（空召回直通）",
                        "model": "bypass/empty-recall",
                        "elapsed_s": 0.0,
                        "summary": "本轮无长期记忆召回，跳过路由直连主模型（省 1 次串行往返）",
                        "output": "long_items=0, short_pool=0 -> bypass",
                    }
                )
            else:
                # A1 合并轻路由：无独立短期池时合并 Stage 1b+1c 为单次 ds1214 调用，大幅节省 judge Token 与提升缓存命中
                if is_owner_dm and not SHORT_TERM_POOL_ENABLED:
                    route, pc_gate = await self._judge_unified_stage1(
                        user_text=text,
                        snapshot_rounds=snapshot_rounds,
                        long_items=long_items,
                        is_owner_dm=is_owner_dm,
                        quiet_state=_fish_quiet_state,
                    )
                else:
                    route, pc_gate = None, None
                if route is None and pc_gate is None:
                    route, pc_gate = await asyncio.gather(
                        self._route_memory(
                            user_text=text,
                            snapshot_rounds=snapshot_rounds,
                            long_items=long_items,
                            short_pool=short_pool,
                        ),
                        self._judge_pc_tools(
                            user_text=text,
                            snapshot_rounds=snapshot_rounds,
                            is_owner_dm=is_owner_dm,
                            has_memory_recall=True,
                            quiet_state=_fish_quiet_state,
                        ),
                    )
            self._apply_quiet_to_fish_heart(event, pc_gate, raw_text)
            if isinstance(pc_gate, dict):
                event.set_extra("_dafeiyu_pc_gate", pc_gate)
                _pg_mode = str(pc_gate.get("_mode") or "llm")
                _q_act = str(pc_gate.get("quiet") or "none")
                _q_min = int(pc_gate.get("quiet_min") or 0)
                _q_rsn = str(pc_gate.get("quiet_reason") or "")
                _q_label = (
                    f"set({_q_min}m:{_q_rsn})" if _q_act == "set" else _q_act
                )
                turn_trace["layers"].append(
                    {
                        "key": "pc_tool_gate",
                        "title": "Stage 1c · 电脑工具与留白判断"
                        + ("（短寒暄直通）" if _pg_mode == "short_chat_bypass" else ""),
                        "model": (
                            f"bypass/{_pg_mode}"
                            if _pg_mode not in ("llm", "unified_llm")
                            else str(pc_gate.get("_provider") or "dashscope/deepseek-v4.1-flash-1214-router")
                        ),
                        "elapsed_s": float(pc_gate.get("_elapsed") or 0.0),
                        "summary": (
                            f"pc={bool(pc_gate.get('pc'))} | screen={bool(pc_gate.get('screen'))} "
                            f"| engine={bool(pc_gate.get('engine'))} | 留白={_q_label}"
                        ),
                        "output": str(pc_gate.get("_raw") or json.dumps({k: v for k, v in pc_gate.items() if not k.startswith("_")}, ensure_ascii=False)),
                    }
                )
            mod_hist = getattr(self, "_modality_history", None) or {}
            recent_mods = " → ".join((mod_hist.get(self._owner_state_key(umo)) or [])[-4:])
            turn_trace["modality_history"] = recent_mods
            active_main_model = await self._active_main_model_id(umo)
            turn_trace["layers"].append(
                {
                    "key": "desire_gate",
                    "title": "Stage 1a · 旗舰亲决模式（跳过小模型裁定）",
                    "model": f"direct/{active_main_model}",
                    "elapsed_s": 0.0,
                    "summary": f"语音标签与静默权已交由主模型({active_main_model})亲自判断" + (f" | 近模态={recent_mods}" if recent_mods else ""),
                    "output": "2-Call 直连模式：已跳过独立的 desire_gate 小模型调用。",
                }
            )
            unseen = self._drain_unseen(umo)
            if unseen:
                lines = [f"你：{row['text']}" for row in unseen]
                req.extra_user_content_parts.append(
                    TextPart(
                        text=(
                            "（这些是我刚才听见了但选择保持安静没接的话；如果现在自然可以顺着接，不用解释刚才为什么没回：\n"
                            + "\n".join(lines)
                            + "）"
                        )
                    ).mark_as_temp()
                )
        else:
            self._apply_quiet_to_fish_heart(event, None, raw_text)
            decision, route = await asyncio.gather(
                self._run_desire_gate_task(event, req, raw_text, judge_text),
                self._route_memory(
                    user_text=text,
                    snapshot_rounds=snapshot_rounds,
                    long_items=long_items,
                    short_pool=short_pool,
                ),
            )
        stage1_sec = time.perf_counter() - t_stage1

        if decision is not None:
            event.set_extra("_dafeiyu_desire_decision", decision)
            turn_trace["modality_history"] = str(decision.get("_recent_modalities") or "")
            turn_trace["layers"].append(
                {
                    "key": "desire_gate",
                    "title": "Stage 1a · 接话/语音判断",
                    "model": str(decision.get("_provider") or "dashscope/qwen3.8-flash"),
                    "elapsed_s": float(decision.get("_elapsed") or 0.0),
                    "summary": (
                        f"reply={bool(decision.get('reply'))} | voice={bool(decision.get('voice'))} "
                        f"| tag={decision.get('voice_tag') or '-'} | tone={decision.get('tone') or '-'} "
                        f"| desire={float(decision.get('desire', 0.0) or 0.0):.2f}"
                        + (f" | 近模态={decision.get('_recent_modalities')}" if decision.get("_recent_modalities") else "")
                    ),
                    "output": str(decision.get("_raw") or json.dumps({k: v for k, v in decision.items() if not k.startswith("_")}, ensure_ascii=False, indent=2)),
                    "extra": {
                        "reply": bool(decision.get("reply")),
                        "voice": bool(decision.get("voice")),
                        "voice_tag": str(decision.get("voice_tag") or ""),
                        "tag_reason": str(decision.get("tag_reason") or ""),
                        "tone": str(decision.get("tone") or ""),
                        "understanding": str(decision.get("understanding") or ""),
                        "reply_hint": str(decision.get("reply_hint") or ""),
                    },
                }
            )
            logger.info(
                "[dafeiyu_clean] 接话判断：reply=%s，voice=%s，tag=%s，"
                "reason=%s，tone=%s，desire=%.2f",
                bool(decision.get("reply")),
                bool(decision.get("voice")),
                decision.get("voice_tag") or "-",
                decision.get("tag_reason") or "-",
                decision.get("tone") or "-",
                float(decision.get("desire", 0.0) or 0.0),
            )
            if not decision.get("reply"):
                self._remember_unseen(
                    umo,
                    raw_text or judge_text,
                    str(decision.get("understanding") or ""),
                )
                logger.info(
                    "[dafeiyu_clean] 她这次不想接（Stage 1 并行 %.2fs）：desire=%.2f，理解=%s",
                    stage1_sec,
                    float(decision.get("desire", 0.0) or 0.0),
                    decision.get("understanding", ""),
                )
                turn_trace["replied"] = False
                turn_trace["delivery"] = "不回复"
                turn_trace["elapsed_s"] = round(time.perf_counter() - float(turn_trace.get("_started_perf") or time.perf_counter()), 2)
                if route is not None:
                    turn_trace["layers"].append(
                        {
                            "key": "memory_router",
                            "title": "Stage 1b · 记忆与上下文路由",
                            "model": str(route.get("_provider") or "qwen3.8-flash"),
                            "elapsed_s": float(route.get("_elapsed") or 0.0),
                            "summary": f"本轮决定不回复（并发路由 CONTEXT={route.get('context_rounds')}）",
                            "output": str(route.get("_raw") or ""),
                        }
                    )
                await asyncio.to_thread(
                    _append_turn_trace,
                    {k: v for k, v in turn_trace.items() if not k.startswith("_")},
                )
                event.set_extra("_dafeiyu_trace_flushed", True)
                event.set_extra("_dafeiyu_no_reply", True)
                event.stop_event()
                return
        elif _VOICE_ASK.search(raw_text) or event.get_extra("force_tts"):
            turn_trace["layers"].append(
                {
                    "key": "desire_gate",
                    "title": "Stage 1a · 接话/语音判断",
                    "model": "bypass",
                    "elapsed_s": 0.0,
                    "summary": "跳过判断（用户明确要求发语音 force_tts=True）",
                    "output": "用户明确要求语音，本轮直接强制语音回复。",
                }
            )

            unseen = self._drain_unseen(umo)
            if unseen:
                lines = [
                    f"对方：{row['text']}；你当时理解：{row['understanding']}"
                    for row in unseen
                ]
                req.extra_user_content_parts.append(
                    TextPart(
                        text=(
                            "（这些是你刚才听见了但选择没接的话。你知道发生过什么；"
                            "如果现在自然，可以接着它们说，不用解释为什么刚才没回。\n"
                            + "\n".join(lines)
                            + "）"
                        )
                    ).mark_as_temp()
                )

        # 3. 应用路由结果（严格优先级：40 轮 > 长期记忆 > 短期 20 槽）
        curated_long_text = ""
        curated_short_text = ""
        curated_scene = ""
        selected_indices: list[int] | None = None

        if route is not None:
            _ctx_n = int(route.get("context_rounds") or 6)
            _recent_ctx_txt = " ".join(
                str(it.get("content") or "")
                for turn in (snapshot_rounds[-min(len(snapshot_rounds), _ctx_n) :] if snapshot_rounds else [])
                for it in turn
                if str(it.get("content") or "").strip()
            )
            route, dropped_shorts = enforce_priority_dedup(
                route,
                long_items,
                short_pool,
                recent_context_text=_recent_ctx_txt,
                current_user_text=raw_text or "",
            )
            # A1 固定块级滑窗：锁死历史起点锚点保主模型 Prompt Cache（PIN 不插头部改放末尾临时块）
            owner_key = self._owner_state_key(umo)
            chunked_rounds = self._compute_chunked_rounds(owner_key, snapshot_rounds)
            eff_rounds = max(chunked_rounds, 1) if snapshot_rounds else int(route["context_rounds"])
            pin_rounds = list(route["pin_rounds"])
            long_ids = list(route["long_ids"])
            short_ids = list(route["short_ids"])
            save_r40 = str(route.get("save_r40") or "").strip()
            save_round_idx = int(route.get("save_round_idx") or 0)
            curated_scene = str(route.get("scene") or "").strip()
            if snapshot_rounds:
                last_round_ts = max(
                    (float(it.get("ts") or 0.0) for it in snapshot_rounds[-1]),
                    default=0.0,
                )
                user_has_action = bool(_ACTION_BLOCK_RE.search(raw_text or ""))
                if last_round_ts > 0 and (time.time() - last_round_ts) > 5400 and not user_has_action:
                    curated_scene = "线上日常"
            if curated_scene and not ("线上" in curated_scene and len(curated_scene) <= 12):
                scene_for_main = re.sub(r"(?<![其吉维利排])他(?![们人乡日处国杀]|妈的)", "你", curated_scene)
                self._append_temp_part(
                    req,
                    f"[眼下情景：{scene_for_main}——顺着当前真实姿势与状态来，不写反方位或凭空变出已褪下的衣物]",
                )

            event.set_extra("_dafeiyu_context_rounds", eff_rounds)
            event.set_extra("_dafeiyu_pinned_rounds", pin_rounds)
            # 为保护前缀缓存，req.contexts 只装载固定块级滑窗（不把早期 PIN 插在历史数组开头）
            actual_rounds, actual_msgs = self._apply_main_contexts(
                event,
                req,
                rounds=eff_rounds,
                pinned_indices=None,
                snapshot_rounds=snapshot_rounds,
            )
            if pin_rounds and snapshot_rounds:
                window_start = max(1, len(snapshot_rounds) - eff_rounds + 1)
                extra_pins = [p for p in pin_rounds if 1 <= p < window_start]
                if extra_pins:
                    pin_lines: list[str] = []
                    for p_idx in extra_pins[:2]:
                        for it in snapshot_rounds[p_idx - 1]:
                            c = " ".join(str(it.get("content") or "").split())[:120]
                            if c:
                                who = "你" if it.get("role") == "user" else "我"
                                pin_lines.append(f"{who}：{c}")
                    if pin_lines:
                        self._append_temp_part(req, "[刚想起前面聊过的一句：\n" + "\n".join(pin_lines) + "]")
            selected_indices = self._select_round_indices(
                len(snapshot_rounds), eff_rounds, pin_rounds
            )

            # 长期记忆：只保留路由选中的条目原文，未选中则全部剔除
            self._drop_memory_parts(req, memory_parts)
            if long_ids:
                curated_long_text = rebuild_livingmemory_block(parsed_mem_block, long_ids)
                if curated_long_text:
                    self._append_temp_part(req, curated_long_text)
            event.set_extra("_dafeiyu_memory_used", bool(curated_long_text))

            # 短期强化记忆（40 轮外 20 槽）：只注入选中的条目
            selected_shorts = [
                short_pool[sid - 1] for sid in short_ids if 1 <= sid <= len(short_pool)
            ]
            if selected_shorts:
                # 被选中的短期关键轮续命（TTL 刷新 + use_count），避免"用过就等死"
                try:
                    self._short_key_store.touch(selected_shorts)
                except Exception:
                    pass
            if selected_shorts:
                curated_short_text = format_short_term_injection(selected_shorts)
                if curated_short_text:
                    self._append_temp_part(req, curated_short_text)

            # 动态暂存指定关键轮（仅在启用独立短期池时生效）
            staged_flag = False
            staged_r_num = 0
            if SHORT_TERM_POOL_ENABLED and is_owner_dm and save_r40 and snapshot_rounds:
                cand_idx = (
                    save_round_idx - 1
                    if 1 <= save_round_idx <= len(snapshot_rounds)
                    else len(snapshot_rounds) - 1
                )
                target_turn = snapshot_rounds[cand_idx]
                if not any(it.get("role") == "user" and str(it.get("content") or "").strip() for it in target_turn):
                    for back_i in range(len(snapshot_rounds) - 1, -1, -1):
                        if any(it.get("role") == "user" and str(it.get("content") or "").strip() for it in snapshot_rounds[back_i]):
                            cand_idx = back_i
                            target_turn = snapshot_rounds[back_i]
                            break
                staged_flag = self._short_key_store.stage_round(target_turn, save_r40)
                if staged_flag:
                    staged_r_num = cand_idx + 1

            route_summary = (
                f"CONTEXT={eff_rounds} + PIN={[f'R{i}' for i in pin_rounds] or '无'}（实载 {actual_rounds} 轮/{actual_msgs} 条）"
                f" | 长期={[f'M{i}' for i in long_ids] or '无'}/{len(long_items)}"
                f" | 短期={[f'S{i}' for i in short_ids] or '无'}/{len(short_pool)}"
                + (f"（去重丢弃S{dropped_shorts}）" if dropped_shorts else "")
                + (f"（新者胜弃M{route.get('_superseded_longs')}）" if route.get("_superseded_longs") else "")
                + (f" | 暂存R{staged_r_num}={save_r40!r}" if staged_flag else "")
                + (f" | 场景={curated_scene}" if curated_scene else "")
            )
            route_out_parts = []
            if route.get("_raw"):
                route_out_parts.append(str(route.get("_raw")).strip())
            if curated_scene:
                route_out_parts.append("【注入物理场景】\n" + curated_scene)
            if curated_long_text:
                route_out_parts.append("【注入长期记忆】\n" + curated_long_text.strip())
            if curated_short_text:
                route_out_parts.append("【注入短期记忆】\n" + curated_short_text.strip())
            turn_trace["layers"].append(
                {
                    "key": "memory_router",
                    "title": "Stage 1b · 记忆与上下文路由",
                    "model": str(route.get("_provider") or "qwen3.8-flash"),
                    "elapsed_s": float(route.get("_elapsed") or 0.0),
                    "summary": route_summary,
                    "output": "\n\n".join(route_out_parts) or route_summary,
                }
            )
            logger.info(
                "[dafeiyu_clean] Stage 1 并行完成（%.2fs，路由=%s %.2fs）：%s",
                stage1_sec,
                route.get("_provider", "?"),
                float(route.get("_elapsed", 0.0)),
                route_summary,
            )
        elif router_bypassed:
            # 空召回主动直通：同样使用 A1 固定块级滑窗保主模型 Prefix Cache 稳定命中
            owner_key = self._owner_state_key(umo)
            chunked_rounds = self._compute_chunked_rounds(owner_key, snapshot_rounds)
            eff_bypass_rounds = max(chunked_rounds, 1) if snapshot_rounds else DEFAULT_MAIN_CONTEXT_ROUNDS
            if snapshot_rounds:
                self._apply_main_contexts(
                    event,
                    req,
                    rounds=eff_bypass_rounds,
                    pinned_indices=None,
                    snapshot_rounds=snapshot_rounds,
                )
            selected_indices = self._select_round_indices(
                len(snapshot_rounds), eff_bypass_rounds, None
            )
            event.set_extra("_dafeiyu_memory_used", False)
            logger.info(
                "[dafeiyu_clean] Stage 1 空召回直通（0.00s）：固定块级滑窗 %d 轮直连主模型",
                eff_bypass_rounds,
            )
        else:
            # 路由失败降级：默认 15 轮 + 保留前 2 条长期记忆（统一去机器味）
            selected_indices = self._select_round_indices(
                len(snapshot_rounds), DEFAULT_MAIN_CONTEXT_ROUNDS, None
            )
            keep_ids = list(range(1, min(2, len(long_items)) + 1))
            if keep_ids and parsed_mem_block is not None:
                self._drop_memory_parts(req, memory_parts)
                curated_long_text = rebuild_livingmemory_block(parsed_mem_block, keep_ids)
                if curated_long_text:
                    self._append_temp_part(req, curated_long_text)
            else:
                curated_long_text = raw_memory
            event.set_extra("_dafeiyu_memory_used", bool(curated_long_text))
            turn_trace["layers"].append(
                {
                    "key": "memory_router",
                    "title": "Stage 1b · 记忆与上下文路由（降级）",
                    "model": "fallback",
                    "elapsed_s": round(stage1_sec, 2),
                    "summary": f"路由降级：默认 {DEFAULT_MAIN_CONTEXT_ROUNDS} 轮，保留长期前 {min(2, len(long_items))} 条",
                    "output": curated_long_text or "（路由失败，使用默认上下文）",
                }
            )
            logger.info(
                "[dafeiyu_clean] 路由降级（Stage 1 %.2fs）：默认 %d 轮，保留长期前 %d 条",
                stage1_sec,
                DEFAULT_MAIN_CONTEXT_ROUNDS,
                min(2, len(long_items)),
            )

        # 全分支统一跨时段硬保护（含空召回直通与路由降级）：距上一轮超 90 分钟且本轮用户未带括号动作，阻断旧动作括号惯性粘连
        if snapshot_rounds:
            _last_round_ts = max(
                (float(it.get("ts") or 0.0) for it in snapshot_rounds[-1]),
                default=0.0,
            )
            if (
                _last_round_ts > 0
                and (time.time() - _last_round_ts) > 5400
                and not _ACTION_BLOCK_RE.search(raw_text or "")
            ):
                self._append_temp_part(
                    req,
                    "[眼下情景：已经隔了一阵子，现在回到普通手机 QQ 线上聊天，直接自然开口说话就好，不用延续几小时前的动作括号。]",
                )

        now_anchor, gap_note = self._time_anchor_line(snapshot_rounds)
        if not event.get_extra("_dafeiyu_gap_injected"):
            self._append_temp_part(req, f"[现在时间：{now_anchor}]")
            event.set_extra("_dafeiyu_gap_injected", True)
            event.set_extra("_dafeiyu_time_injected", True)

        # 4. 直连旗舰架构：跳过独立 Stage 2 中转自省，提炼鱼心自然手感直连交给带内置思考的旗舰主模型
        if DIRECT_MAIN_ARCH:
            mood_whisper = _distill_fish_state_for_main(state)
            if mood_whisper:
                self._append_temp_part(req, mood_whisper)
            mode = self._reflection_mode(event.get_extra("_dafeiyu_desire_decision"))
            active_main_model = await self._active_main_model_id(umo)
            turn_trace["layers"].append(
                {
                    "key": "self_reflection",
                    "title": "Stage 2 · 直连旗舰心境桥接（内置思考）",
                    "model": f"direct/{active_main_model}",
                    "elapsed_s": 0.0,
                    "summary": (
                        f"跳过中转自省 | long={len(curated_long_text)}字 | short={len(curated_short_text)}字"
                        + (f" | 场景={curated_scene}" if curated_scene and "线上" not in curated_scene else "")
                        + f" | {mode}"
                    ),
                    "output": mood_whisper or "（常态平静，无额外情绪注入，由旗舰主模型内置思考直接出话）",
                }
            )
            logger.info(
                "[dafeiyu_clean] 直连旗舰桥接完成（跳过 Stage 2 自省，Stage 1=%.2fs）：mood=%d字，long=%d字，short=%d字",
                stage1_sec,
                len(mood_whisper),
                len(curated_long_text),
                len(curated_short_text),
            )
            return

        # Legacy Stage 2：纯念头自省（DIRECT_MAIN_ARCH=False 时启用）
        provider = self.context.get_provider_by_id(
            "dashscope/deepseek-v4.1-flash-1214-selfreflection-high"
        )
        if provider is None:
            provider = self.context.get_provider_by_id(
                "deepseek/deepseek-flash-selfreflection-high"
            )
        if provider is None:
            try:
                provider = await self.context.get_using_provider_async(umo)
            except Exception:
                provider = None
        if provider is None:
            return

        curated_recent = self._format_rounds_for_reflection(
            snapshot_rounds,
            req,
            rounds=DEFAULT_MAIN_CONTEXT_ROUNDS,
            selected_indices=selected_indices,
        )
        mode = self._reflection_mode(event.get_extra("_dafeiyu_desire_decision"))
        long_for_self = curated_long_text[:2200] if curated_long_text else "（这会儿没想起什么旧事）"
        short_for_self = curated_short_text[:1500] if curated_short_text else "（这几天也没什么特别要翻的）"
        state_with_scene = state
        if curated_scene:
            state_with_scene = f"{state}\n（眼下我俩所处的情景：{curated_scene}）"
        prompt = SELF_REFLECTION_USER.format(
            now_anchor=now_anchor,
            text=text,
            image=image,
            mode=mode,
            recent=curated_recent,
            state=state_with_scene,
            long_memory=long_for_self,
            short_memory=short_for_self,
        )
        logger.info(
            "[dafeiyu_clean] Stage 2 纯念头自省启动：recent=%d 字，long=%d 字，short=%d 字，state=%d 字，mode=%s",
            len(curated_recent),
            len(curated_long_text),
            len(curated_short_text),
            len(state),
            mode,
        )
        try:
            t_stage2 = time.perf_counter()
            used_self_provider = provider
            try:
                response = await asyncio.wait_for(
                    provider.text_chat(
                        prompt=prompt,
                        system_prompt=SELF_REFLECTION_SYSTEM,
                        session_id=uuid.uuid4().hex,
                        persist=False,
                    ),
                    timeout=40,
                )
            except Exception as exc:
                logger.warning(
                    "[dafeiyu_clean] 百炼 DS4.1 自省失败，回退 DeepSeek High：%r",
                    exc,
                )
                provider = self.context.get_provider_by_id(
                    "deepseek/deepseek-flash-selfreflection-high"
                )
                if provider is None:
                    raise
                used_self_provider = provider
                response = await asyncio.wait_for(
                    provider.text_chat(
                        prompt=prompt,
                        system_prompt=SELF_REFLECTION_SYSTEM,
                        session_id=uuid.uuid4().hex,
                        persist=False,
                    ),
                    timeout=40,
                )
            stage2_elapsed = round(time.perf_counter() - t_stage2, 2)
            raw_thought = str(getattr(response, "completion_text", "") or "").strip()
            if not raw_thought:
                return
            # 防御性剥离可能残留的旧式标签，只留纯净内心念头；剥括号时防无标点粘连成病句
            thought, _, _, _ = self._parse_reflection_directives(raw_thought)
            def _unwrap_paren(m: re.Match) -> str:
                inner = (m.group(1) or "").strip()
                nxt = m.group(2) or ""
                if inner and nxt and inner[-1] not in "。！？，、；：…~～!?,.;:" and nxt not in "。！？，、；：…~～!?,.;:\n":
                    return f"{inner}，{nxt}"
                return f"{inner}{nxt}"
            thought = re.sub(r"[（(]([^）)\n]+)[）)](.?)", _unwrap_paren, thought or "").strip()
            if not thought:
                return
            thought = thought[:300]
            req.extra_user_content_parts.append(
                TextPart(text=SELF_REFLECTION_NOTE.format(thought=thought)).mark_as_temp()
            )
            event.set_extra("_dafeiyu_self_reflection", thought)
            turn_trace["layers"].append(
                {
                    "key": "self_reflection",
                    "title": "Stage 2 · 纯念头自省",
                    "model": _provider_id_of(used_self_provider),
                    "elapsed_s": stage2_elapsed,
                    "summary": f"recent={len(curated_recent)}字 | long={len(curated_long_text)}字 | short={len(curated_short_text)}字 | mode={mode}",
                    "output": thought,
                    "extra": {
                        "state": state,
                        "mode": mode,
                        "raw": raw_thought if raw_thought != thought else "",
                    },
                }
            )
            logger.info(
                "[dafeiyu_clean] Stage 2 纯念头自省完成（%.2fs，%d 字）",
                stage2_elapsed,
                len(thought),
            )
        except Exception as exc:  # noqa: BLE001
            turn_trace["layers"].append(
                {
                    "key": "self_reflection",
                    "title": "Stage 2 · 纯念头自省（失败）",
                    "model": _provider_id_of(provider),
                    "elapsed_s": 0.0,
                    "summary": f"自省异常：{exc}",
                    "output": repr(exc),
                }
            )
            logger.warning("[dafeiyu_clean] Stage 2 纯念头自省失败，按原流程回复：%s", exc)

    @filter.on_llm_request(priority=-30)
    async def strip_fish_state_for_main(self, event: AstrMessageEvent, req):
        """fish_heart 在 -10 注入；这里确保主模型最终看不到状态块。"""
        state = self._take_fish_state(event, req)
        if state:
            logger.info("[dafeiyu_clean] 鱼心状态已从主模型上下文中摘出（最终兜底）")

    @filter.on_llm_request(priority=100000)
    async def clean_history(self, event: AstrMessageEvent, req):
        _install_usage_wrappers(self.context)
        try:
            fish_state = self._take_fish_state(event, req)
            if fish_state:
                logger.info("[dafeiyu_clean] 鱼心状态已从主模型上下文中摘出，仅留给自省层")
            initial_rounds = int(
                event.get_extra("_dafeiyu_context_rounds") or DEFAULT_MAIN_CONTEXT_ROUNDS
            )
            initial_pins = list(event.get_extra("_dafeiyu_pinned_rounds") or [])
            actual_rounds, actual_msgs = self._apply_main_contexts(
                event, req, rounds=initial_rounds, pinned_indices=initial_pins
            )
            if actual_msgs:
                logger.info(
                    "[dafeiyu_clean] 主模型上下文预设为最近 %d 轮，带真实时间（合并 %d 个会话，实载 %d 轮 / %d 条）",
                    initial_rounds,
                    len(self._context_session_ids(event)),
                    actual_rounds,
                    actual_msgs,
                )
            sp = str(getattr(req, "system_prompt", "") or "")
            has = "[表情图片工具]" in sp
            logger.info(
                f"[dafeiyu_clean] 本轮系统提示 {len(sp)} 字，含表情包说明：{has}"
            )
        except Exception:
            pass
        # 消除 AstrBot 内置英文 TOOL_CALL_PROMPT 中与中文“调工具不先发过渡废话”冲突的子句（静态替换，不破 KV-Cache）
        sp = str(getattr(req, "system_prompt", "") or "")
        _conflict_tool_hint = (
            "briefly explain the purpose when starting a new type of task, "
            "but not before every tool call;"
        )
        if _conflict_tool_hint in sp:
            sp = sp.replace(_conflict_tool_hint, "do not output filler text before calling a tool;")
            req.system_prompt = sp
        # 说话方式按用户编辑后的版本运行时追加；对所有会话生效。
        if REPLY_STYLE_RULE not in sp:
            sp = (sp.rstrip() + "\n\n" + REPLY_STYLE_RULE).strip()
            req.system_prompt = sp
        # 慢成长层：白天 100% 静态，紧挨主人设放在前缀缓存区，不污染 KV-Cache。
        try:
            from data.plugins.astrbot_plugin_fish_heart import growth as _fish_growth

            g_block = _fish_growth.as_prompt_block()
            if g_block and _fish_growth.PROMPT_HEADER not in sp:
                req.system_prompt = (sp.rstrip() + "\n\n" + g_block).strip()
        except Exception:
            pass

        n = 0
        for msg in getattr(req, "contexts", None) or []:
            if isinstance(msg, dict) and msg.get("role") == "assistant":
                # 保留刚为主模型注入的自然中文时间标签（strip_time=False），仅洗内部脏标签与占位括号
                msg["content"], changed = _clean_content(msg.get("content"), strip_time=False)
                msg["content"] = _strip_voice_content(msg.get("content"))
                n += changed
        if n:
            logger.info(f"[dafeiyu_clean] 历史里 {n} 条回复带内部标签，发给模型前洗掉了")

    @filter.on_llm_response(priority=100000)
    async def clean_response(self, event: AstrMessageEvent, resp):
        text = getattr(resp, "completion_text", None)
        trace = event.get_extra("_dafeiyu_turn_trace")
        if isinstance(text, str):
            raw_text = text
            new = text
            try:
                new = _strip_time_prefix(_strip_meta_parens(clean(text))) if dirty(text) else _strip_time_prefix(_strip_meta_parens(text))
                new = _normalize_action_pronouns(_wrap_bare_action_lines(new))
                if new != text:
                    resp.completion_text = new
            except Exception:
                pass
            if isinstance(trace, dict) and (raw_text.strip() or new.strip()):
                replies = trace.setdefault("_main_replies", [])
                replies.append({"raw": raw_text, "clean": new})
        if isinstance(trace, dict):
            try:
                tc_names = getattr(resp, "tools_call_name", None) or []
                tc_args = getattr(resp, "tools_call_args", None) or []
                if tc_names:
                    pending = trace.setdefault("_pending_tools", [])
                    for idx, name in enumerate(tc_names):
                        arg_obj = tc_args[idx] if idx < len(tc_args) else {}
                        arg_str = json.dumps(arg_obj, ensure_ascii=False) if arg_obj else ""
                        pending.append(f"[调用工具] {name}({arg_str})")
            except Exception:
                pass

    @filter.on_agent_done(priority=100000)
    async def clean_saved(self, event: AstrMessageEvent, run_context, llm_response):
        messages = getattr(run_context, "messages", None) or []
        for idx in range(len(messages) - 1, -1, -1):
            msg = messages[idx]
            if getattr(msg, "role", None) == "assistant":
                if isinstance(msg.content, str):
                    raw_s = msg.content
                    has_non_text = False
                elif isinstance(msg.content, list):
                    _tparts = []
                    has_non_text = False
                    for _p in msg.content:
                        if isinstance(_p, dict) and isinstance(_p.get("text"), str):
                            _tparts.append(_p["text"])
                        elif isinstance(getattr(_p, "text", None), str):
                            _tparts.append(_p.text)
                        else:
                            has_non_text = True
                    raw_s = "".join(_tparts)
                else:
                    raw_s = ""
                    has_non_text = False
                if raw_s and not has_non_text and _is_silent_reply(raw_s):
                    msg.content = "" if isinstance(msg.content, str) else []
                    logger.info("[dafeiyu_clean] 清理存库中的 [SILENT] 静默占位")
                    break
                if isinstance(msg.content, list) and raw_s and has_non_text:
                    for _p in msg.content:
                        if isinstance(_p, dict) and isinstance(_p.get("text"), str) and _is_silent_reply(_p["text"]):
                            _p["text"] = ""
                            logger.info("[dafeiyu_clean] 清理存库列表中的 [SILENT] 静默占位")
                        elif isinstance(getattr(_p, "text", None), str) and _is_silent_reply(_p.text):
                            _p.text = ""
                            logger.info("[dafeiyu_clean] 清理存库列表中的 [SILENT] 静默占位")
                content, changed = _clean_content(msg.content)
                if changed:
                    msg.content = content
                    logger.info("[dafeiyu_clean] 这条回复带内部标签，存聊天记录前洗掉了")
                msg.content = _strip_voice_content(msg.content)
                break

    @filter.on_decorating_result(priority=99998)
    async def clean_outgoing(self, event: AstrMessageEvent):
        # ContextVar 随当前事件任务传给后面的 TTS 阶段；每轮先清空，避免串音。
        _VOICE_TAG_CTX.set("")
        result = event.get_result()
        if not result or not result.chain:
            return
        new_chain, changed_chain, leaked_tag, tagged = [], False, False, False
        for comp in result.chain:
            if isinstance(comp, Plain):
                text = (
                    clean(comp.text)
                    if (dirty(comp.text) or "喵" in comp.text)
                    else comp.text
                )
                if text != comp.text:
                    changed_chain = True
                    leaked_tag = True
                text2 = strip_markers(text)
                if text2 != text:
                    tagged = True
                    changed_chain = True
                    leaked_tag = True
                    import re as _re
                    gone = [m for m in _re.findall(r"&\s*&\s*[a-zA-Z][\w:\- ]{0,40}?\s*&\s*&", text)]
                    logger.info(f"[dafeiyu_clean] 发出去前删掉的表情暗号：{gone} / 整段：{text[:120]!r}")
                text2 = _strip_time_prefix(
                    _strip_meta_parens(_normalize_action_pronouns(_wrap_bare_action_lines(text2)))
                )
                comp.text = text2
                if not comp.text:
                    changed_chain = True
                    continue
            new_chain.append(comp)
        if changed_chain:
            result.chain = new_chain
        # 旗舰模型自主选择 [SILENT] 保持安静时，拦截出站并记录追踪
        if result.is_model_result():
            plain_joined = "".join(
                (c.text or "") for c in result.chain if isinstance(c, Plain)
            ).strip()
            has_non_plain = any(not isinstance(c, Plain) for c in result.chain)
            if plain_joined and not has_non_plain and _is_silent_reply(plain_joined):
                umo = str(getattr(event, "unified_msg_origin", "") or "")
                raw_u = str(getattr(event, "message_str", "") or "").strip()
                sticker_sent = bool(event.get_extra("_dafeiyu_sticker_sent"))
                text_sent = bool(event.get_extra("_dafeiyu_text_sent_this_turn"))
                already_replied = sticker_sent or text_sent
                if not already_replied:
                    self._remember_unseen(umo, raw_u, "旗舰模型判断话题自然结束，保持安静")
                result.chain = []
                event.set_extra("_dafeiyu_no_reply", True)
                trace = event.get_extra("_dafeiyu_turn_trace")
                if isinstance(trace, dict) and not event.get_extra("_dafeiyu_trace_flushed"):
                    trace["replied"] = already_replied
                    if sticker_sent and text_sent:
                        delivery_label = "正文+表情包"
                    elif sticker_sent:
                        delivery_label = "仅表情包"
                    elif text_sent:
                        delivery_label = "已发前置正文"
                    else:
                        delivery_label = "静默不回"
                    trace["delivery"] = delivery_label
                    trace["elapsed_s"] = round(
                        time.perf_counter() - float(trace.get("_started_perf") or time.perf_counter()),
                        2,
                    )
                    active_main_model = await self._active_main_model_id(umo)
                    trace.setdefault("layers", []).append(
                        {
                            "key": "main_reply",
                            "title": "Stage 2 · 旗舰主回复",
                            "model": active_main_model,
                            "elapsed_s": trace["elapsed_s"],
                            "summary": f"本轮已发{delivery_label}，后续静默收尾" if already_replied else "旗舰模型自主选择 [SILENT] 保持安静",
                            "output": "[SILENT]",
                        }
                    )
                    await asyncio.to_thread(
                        _append_turn_trace,
                        {k: v for k, v in trace.items() if not k.startswith("_")},
                    )
                    event.set_extra("_dafeiyu_trace_flushed", True)
                logger.info(
                    "[dafeiyu_clean] %s",
                    f"本轮已发出（sticker={sticker_sent}, text={text_sent}），静默拦截后续 [SILENT] 占位" if already_replied else "旗舰模型本轮选择 [SILENT] 保持安静，已静默拦截",
                )
                event.stop_event()
                return
        selected_tag = None
        invalid_tag = False
        decision = event.get_extra("_dafeiyu_desire_decision")
        cleaned_chain = []
        for comp in result.chain:
            if isinstance(comp, Plain):
                body, tag = split_voice_tag(comp.text)
                if decision:
                    body = strip_voice_tag(comp.text)
                    if decision.get("voice"):
                        tag = str(decision.get("voice_tag") or "[轻笑]")
                        if tag not in VOICE_TAGS:
                            tag = "[轻笑]"
                    else:
                        tag = NO_VOICE_TAG
                if tag in (NO_VOICE_TAG, TEXT_TAG):
                    if not selected_tag:
                        invalid_tag = True
                elif tag and not invalid_tag:
                    selected_tag = selected_tag or tag
                # Breeze 标签永远不拼回 QQ 正文；只留给下面的 TTS 包装层；剥标签后变空的 Plain 直接剔除。
                comp.text = body
                if body.strip():
                    cleaned_chain.append(comp)
            else:
                cleaned_chain.append(comp)
        result.chain = cleaned_chain
        if not selected_tag and event.get_extra("force_tts"):
            selected_tag = "[轻笑]"
        elif not selected_tag and decision is None and FLAGSHIP_SELF_DECIDES_VOICE:
            # 旗舰模型未写语音标签 = 本轮明确走文字，防止底层 TTS 开关误把文字念成语音
            invalid_tag = True
            event.set_extra("force_tts", False)
        try:
            voiced = await self._voice_available(event)
        except Exception:  # noqa: BLE001
            voiced = False
        if selected_tag and voiced:
            reshaped_chain, has_spoken = _reshape_voice_chain(list(result.chain))
            result.chain = reshaped_chain
            if has_spoken:
                _VOICE_TAG_CTX.set(selected_tag)
                event.set_extra("force_tts", True)
                event.set_extra("_dafeiyu_voice_tag", selected_tag)
                logger.info(
                    "[dafeiyu_clean] 本轮判断发语音（已分离动作并合并单条台词），标签 %s",
                    selected_tag,
                )
            else:
                event.set_extra("force_tts", False)
                event.set_extra("_dafeiyu_voice_tag", NO_VOICE_TAG)
                logger.info("[dafeiyu_clean] 本轮回复仅含动作描写无有声台词，自动改为纯文字发送")
        elif selected_tag and not voiced:
            event.set_extra("_dafeiyu_voice_tag", NO_VOICE_TAG)
        elif invalid_tag:
            # 无效标签只做内部标记：TTS 包装层不认识它，正文照常发文字。
            event.set_extra("_dafeiyu_voice_tag", NO_VOICE_TAG)
            logger.info("[dafeiyu_clean] 本轮按纯文字发出（未启用语音标签）")
        if voiced:
            for comp in result.chain:
                if isinstance(comp, Plain) and (t := fold_lone_punct(comp.text)) != comp.text:
                    comp.text = t
                    logger.info("[dafeiyu_clean] 单独一段的标点（「……」之类）接到上一句或缩成一个字，免得被念成语音")
        is_voice_turn = bool(selected_tag and voiced and event.get_extra("force_tts"))
        if result.is_model_result():
            act_key = "owner_dm" if self._is_owner_private(event) else (getattr(event, "unified_msg_origin", "") or "default")
            prev_stem = self._last_open_action.get(act_key, "")
            if is_voice_turn:
                # 语音轮若由 _reshape_voice_chain 拆出了前导动作 Plain 且后面仍有台词，也做同词根连续去重
                plain_indices = [idx for idx, c in enumerate(result.chain) if isinstance(c, Plain) and (c.text or "").strip()]
                if len(plain_indices) >= 2:
                    act_idx = plain_indices[0]
                    act_text = (result.chain[act_idx].text or "").strip()
                    m_act = _OPENING_ACTION_RE.match(act_text)
                    if m_act:
                        stem = _action_stem(m_act.group(1))
                        if stem and prev_stem and stem == prev_stem:
                            rest_act = act_text[m_act.end():].strip()
                            if rest_act:
                                result.chain[act_idx].text = rest_act
                            else:
                                result.chain.pop(act_idx)
                            self._last_open_action[act_key] = ""
                            logger.info("[dafeiyu_clean] 语音轮剥除连续重复开场动作括号（stem=%s）", prev_stem)
                        else:
                            self._last_open_action[act_key] = stem
                    else:
                        self._last_open_action[act_key] = ""
                else:
                    self._last_open_action[act_key] = ""
            else:
                checked_first = False
                for comp in result.chain:
                    if isinstance(comp, Plain) and comp.text:
                        if not checked_first:
                            checked_first = True
                            new_t, new_stem = _dedup_opening_action(comp.text, prev_stem)
                            if new_t != comp.text:
                                logger.info("[dafeiyu_clean] 剥除连续重复开场动作括号（stem=%s）", prev_stem)
                                comp.text = new_t
                            self._last_open_action[act_key] = new_stem
                        comp.text = _split_qq_sentences(comp.text)
            while len(self._last_open_action) > 256:
                self._last_open_action.pop(next(iter(self._last_open_action)), None)
        if result.is_model_result() and any(isinstance(c, Plain) and (c.text or "").strip() for c in result.chain):
            event.set_extra("_dafeiyu_text_sent_this_turn", True)
        if leaked_tag:
            logger.warning(
                "[dafeiyu_clean] 回复里漏了内部标签（system_reminder / DSML）"
                + ("或表情包暗号" if tagged else "")
                + "，发出去前删掉了"
            )
