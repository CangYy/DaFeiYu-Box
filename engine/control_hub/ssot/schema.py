"""Strongly-typed Pydantic v2 SSOT schema for all 9 DaFeiYu-Box sections."""

from __future__ import annotations

from typing import Any, Literal
from pydantic import BaseModel, Field, field_validator


DEFAULT_VOICE_TAGS = ["[笑]", "[轻笑]", "[叹气]", "[哈欠]", "[耳语]", "[清嗓子]", "[咳嗽]"]


class IdentityConfig(BaseModel):
    bot_qq: str = Field("", description="机器人 QQ 号（留空时仅允许沙盒测试）")
    owner_qqs: list[str] = Field(default_factory=list, description="主人 QQ 号列表（支持多号私聊记忆合一）")
    platform_id: str = Field("dfy_qq", description="AstrBot 平台适配器 ID（迁移旧数据时保留原 ID 可无缝续接历史记忆）")
    owner_whitelist_only: bool = Field(True, description="仅响应主人 QQ 白名单私聊")
    proactive_rotate_hours: int = Field(0, ge=0, le=168, description="主动消息多号轮换小时数（0=始终续用最后发消息的号）")

    @field_validator("bot_qq", mode="before")
    @classmethod
    def _strip_bot_qq(cls, v: Any) -> str:
        return str(v or "").strip()

    @field_validator("owner_qqs", mode="before")
    @classmethod
    def _clean_owners(cls, v: Any) -> list[str]:
        if isinstance(v, str):
            v = [x.strip() for x in v.replace("，", ",").split(",") if x.strip()]
        return [str(x).strip() for x in (v or []) if str(x).strip()]


class ProtocolConfig(BaseModel):
    mode: Literal["managed_snowluma", "external_onebot"] = Field(
        "managed_snowluma", description="managed_snowluma=内置托管 SnowLuma；external_onebot=外部 NapCat/LLOneBot"
    )
    onebot_ws_host: str = Field("127.0.0.1", description="AstrBot 反向 WebSocket 监听地址")
    onebot_ws_port: int = Field(6199, ge=1024, le=65535, description="OneBot v11 反向 WebSocket 端口")
    snowluma_http_port: int = Field(3000, ge=1024, le=65535)
    snowluma_ws_port: int = Field(3001, ge=1024, le=65535)
    snowluma_webui_port: int = Field(5099, ge=1024, le=65535)
    replay_missed_on_restart: bool = Field(
        True, description="重启后扫描 SnowLuma messages.db 补发漏消息（external_onebot 自动优雅跳过）"
    )


class CharacterConfig(BaseModel):
    display_name: str = Field("", description="角色显示名（仅保存在本地 userdata，留空使用占位符）")
    persona_id: str = Field("dfy_primary", description="AstrBot data_v4.db 中的主 Persona ID（迁移旧库时保留原 ID 无缝续接）")
    persona_file: str = Field("userdata/prompts/persona.md", description="主角色设定 Markdown 文件路径")
    style_overrides_file: str = Field("userdata/prompts/style_overrides.yaml", description="可选风格与称呼覆写 YAML")
    burst_merge_window_sec: float = Field(5.0, ge=0.0, le=30.0, description="私聊连发静默合并窗口（秒）")
    burst_merge_max_sec: float = Field(15.0, ge=1.0, le=60.0, description="单批连发最大等待上限（秒）")
    respect_model_newlines: bool = Field(True, description="尊重模型自然换行拆气泡")
    max_reply_bubbles: int = Field(4, ge=1, le=10, description="单轮最多拆分气泡数（超上限合并尾段不丢字）")


class ProviderEndpoint(BaseModel):
    kind: Literal["openai_compatible"] = "openai_compatible"
    label: str = Field("OpenAI Compatible", description="服务商显示名")
    base_url: str = Field("https://dashscope.aliyuncs.com/compatible-mode/v1", description="OpenAI 兼容 API Base URL")
    api_key_env: str = Field("DFY_PRIMARY_API_KEY", description="对应 secrets.env 中的密钥环境变量名（不存明文）")
    timeout_sec: int = Field(120, ge=10, le=600)


class LLMSlotConfig(BaseModel):
    provider: str = Field("primary", description="引用 models.providers 中的键名")
    model: str = Field("deepseek-v4-pro", description="模型 ID")
    temperature: float = Field(0.9, ge=0.0, le=2.0)
    enable_thinking: bool = Field(False, description="是否开启推理/轻思考")
    thinking_budget: int = Field(0, ge=0, le=32768, description="思考 Token 预算（0=不限制或关闭）")
    max_tokens: int = Field(2048, ge=128, le=32768)
    fallbacks: list[str] = Field(default_factory=list, description="热备回退 provider/model 列表")


class EmbeddingSlotConfig(BaseModel):
    backend: Literal["local_llama_swap", "cloud_api"] = Field("cloud_api", description="向量检索后端（无独显可用 cloud_api 或 local CPU）")
    provider: str = Field("primary", description="cloud_api 模式下引用的 provider")
    model: str = Field("text-embedding-v3", description="cloud_api 向量模型 ID")
    local_url: str = Field("http://127.0.0.1:11434/v1", description="本地 llama-swap 向量地址")
    local_model: str = Field("qwen3-embedding-0.6b", description="本地 CPU 向量模型别名")


class RerankerSlotConfig(BaseModel):
    enabled: bool = Field(False, description="是否启用 Reranker 精排")
    backend: Literal["local_llama_swap", "cloud_api"] = "local_llama_swap"
    provider: str = "primary"
    model: str = "gte-rerank"
    local_url: str = "http://127.0.0.1:11434/v1/rerank"
    local_model: str = "bge-reranker-v2-m3"


class ModelSlotsConfig(BaseModel):
    chat_main: LLMSlotConfig = Field(
        default_factory=lambda: LLMSlotConfig(
            provider="primary", model="deepseek-v4-pro", temperature=0.9, enable_thinking=True, thinking_budget=320, max_tokens=2048
        )
    )
    router_fast: LLMSlotConfig = Field(
        default_factory=lambda: LLMSlotConfig(
            provider="primary", model="deepseek-v4.1-flash-1214", temperature=0.2, enable_thinking=False, max_tokens=512
        )
    )
    vision_image: LLMSlotConfig = Field(
        default_factory=lambda: LLMSlotConfig(
            provider="primary", model="qwen4-35b-a3b", temperature=0.2, enable_thinking=False, max_tokens=1600
        )
    )
    vision_video: LLMSlotConfig = Field(
        default_factory=lambda: LLMSlotConfig(
            provider="primary", model="deepseek-v4.1-flash-1214", temperature=0.2, enable_thinking=False, max_tokens=1200
        )
    )
    memory_writer: LLMSlotConfig = Field(
        default_factory=lambda: LLMSlotConfig(
            provider="primary", model="deepseek-v4-pro", temperature=0.3, enable_thinking=False, max_tokens=4096
        )
    )
    embedding: EmbeddingSlotConfig = Field(default_factory=EmbeddingSlotConfig)
    reranker: RerankerSlotConfig = Field(default_factory=RerankerSlotConfig)


class ModelsConfig(BaseModel):
    preset: Literal["single_key_minimal", "multi_slot_flagship", "budget_saver", "custom"] = Field(
        "single_key_minimal", description="一键模型预设档位"
    )
    providers: dict[str, ProviderEndpoint] = Field(
        default_factory=lambda: {
            "primary": ProviderEndpoint(
                label="Primary OpenAI-Compatible",
                base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
                api_key_env="DFY_PRIMARY_API_KEY",
            )
        }
    )
    slots: ModelSlotsConfig = Field(default_factory=ModelSlotsConfig)


class PipelineConfig(BaseModel):
    direct_main_arch: bool = Field(True, description="2-Call 旗舰直连架构")
    unified_stage1_router: bool = Field(True, description="Stage 1 合并轻路由（同时做记忆精选与工具/留白判断）")
    flagship_self_decides_voice: bool = Field(True, description="由主模型亲自决定发文字或带标签语音")
    native_flagship_vision: bool = Field(False, description="是否把原图直传主模型（False=走独立视觉观察桥接）")
    dynamic_tool_gating: bool = Field(True, description="按当前语境动态隐藏无关工具 Schema 省 Token")
    short_term_pool_enabled: bool = Field(False, description="旧 20 槽短期池开关（默认关闭）")
    context_rounds_min: int = Field(1, ge=1, le=20)
    context_rounds_default: int = Field(15, ge=2, le=40)
    context_rounds_max: int = Field(40, ge=5, le=80)
    reflection_rounds: int = Field(40, ge=10, le=100)
    max_pinned_rounds: int = Field(6, ge=0, le=20)
    gif_storyboard_frames: int = Field(6, ge=2, le=12, description="动图 GIF/WebP 按时间轴抽取分镜帧数")
    image_max_long_edge: int = Field(1600, ge=512, le=4096)
    silent_token: str = Field("[SILENT]", description="静默留白标记")


class MemoryConfig(BaseModel):
    enabled: bool = Field(True, description="启用长期记忆引擎 livingmemory")
    storage_backend: Literal["sqlite_vec", "faiss"] = Field("sqlite_vec")
    recall_top_k: int = Field(6, ge=1, le=20)
    min_similarity: float = Field(0.2, ge=0.0, le=1.0)
    reflection_trigger_rounds: int = Field(30, ge=5, le=100)
    emotion_weight_enabled: bool = Field(True, description="高唤醒情绪记忆加权与衰减")
    health_guard_enabled: bool = Field(True, description="记忆写入空窗哨兵告警")
    health_gap_hours: int = Field(12, ge=1, le=168)
    chat_archive_enabled: bool = Field(True, description="原文永久 SQLite 归档")
    chat_archive_groups: bool = Field(False)


class EmotionConfig(BaseModel):
    enabled: bool = Field(True, description="启用 fish_heart 情绪与生命力系统")
    proactive_enabled: bool = Field(True, description="允许主动发私聊消息")
    cooldown_hours: float = Field(3.0, ge=0.5, le=48.0)
    min_idle_minutes: int = Field(45, ge=5, le=1440)
    daily_limit: int = Field(6, ge=0, le=30)
    anti_spam: bool = Field(True, description="未回应时智能阶梯退避防打扰")
    sleep_start_hour: int = Field(0, ge=0, le=23)
    sleep_end_hour: int = Field(8, ge=0, le=23)
    stay_up_probability: float = Field(0.2, ge=0.0, le=1.0)
    growth_enabled: bool = Field(True, description="慢成长五维档案")
    growth_settle_days: int = Field(3, ge=1, le=30)
    signature_enabled: bool = Field(True, description="自主换 QQ 个性签名")
    signature_daily_self_limit: int = Field(2, ge=0, le=10)


class VoiceConfig(BaseModel):
    mode: Literal["disabled", "local_breeze", "cloud_openai_tts"] = Field(
        "disabled", description="disabled=纯文字；local_breeze=本地 Breeze Vulkan 按需卸载；cloud_openai_tts=云端兼容 TTS"
    )
    proxy_port: int = Field(8137, ge=1024, le=65535)
    breeze_port: int = Field(8138, ge=1024, le=65535)
    asr_port: int = Field(8139, ge=1024, le=65535)
    breeze_idle_unload_sec: float = Field(12.0, ge=3.0, le=600.0, description="Breeze 空闲自动卸载回 0MB 秒数")
    breeze_start_timeout_sec: float = Field(180.0, ge=30.0, le=600.0)
    breeze_voice_name: str = Field("default", description="userdata/voices/ 下的参考音色名")
    strip_action_brackets: bool = Field(True, description="语音与括号动作解耦（括号动作不念出）")
    voice_tags: list[str] = Field(default_factory=lambda: list(DEFAULT_VOICE_TAGS))
    asr_enabled: bool = Field(False, description="启用本地常驻 CPU SenseVoice 语音转文字")
    asr_emotion_passthrough: bool = Field(True, description="将 ASR 笑叹情绪副语言透传给主模型")
    cloud_tts_base_url: str = Field("", description="cloud_openai_tts 模式 API Base URL")
    cloud_tts_model: str = Field("tts-1")
    cloud_tts_voice: str = Field("alloy")


class WebSearchModuleConfig(BaseModel):
    enabled: bool = Field(True, description="启用网页正文阅读 + 纯 Keenable 零模型费联网搜索")
    engine: Literal["keenable"] = "keenable"
    max_links: int = Field(3, ge=1, le=10)
    max_text_chars: int = Field(6000, ge=1000, le=30000)
    render_timeout_sec: int = Field(15, ge=5, le=60)
    keep_screenshot: bool = Field(False)


class MediaModuleConfig(BaseModel):
    enabled: bool = Field(False, description="启用 B 站解析与视频分时长宫格理解（media-pack）")
    bili_quality: Literal["480p", "720p"] = "720p"
    bili_max_seconds: int = Field(7200, ge=60, le=28800)
    video_grid_per_minute: int = Field(16, ge=4, le=30)


class StickersModuleConfig(BaseModel):
    enabled: bool = Field(False, description="启用表情包语义选用扩展（sticker-pack）")
    dedupe_recent: int = Field(12, ge=1, le=100)
    send_as_qq_sticker: bool = Field(True)


class PCControlModuleConfig(BaseModel):
    enabled: bool = Field(False, description="高权限：电脑只读感知与混合式视觉控屏（默认关闭，需显式确认开启）")
    require_confirm_high_risk: bool = Field(True, description="高危 UI 动作与聊天发消息强制二次确认")
    default_engine: Literal["dsh", "agy"] = "dsh"
    screen_vision_slot: str = Field("router_fast", description="视觉控屏使用的模型槽位")
    mouse_abort_px: int = Field(150, ge=50, le=800, description="用户移动鼠标超过该像素立即急停")
    send_final_screenshot: bool = Field(True, description="控屏完成后自动回传最终结果截图")


class BackupModuleConfig(BaseModel):
    enabled: bool = Field(False, description="启用每日在线 SQLite 一致性备份")
    target_dir: str = Field("", description="外部备份目录（推荐异盘路径，留空仅存 userdata/backups）")
    gdrive_target_dir: str = Field("", description="Google Drive 本地挂载根目录（留空自动探测 G:\\我的云端硬盘 或 G:\\My Drive）")
    gdrive_subfolder: str = Field("DaFeiYu-Box-Backup", description="Google Drive 备份子目录名")
    kopia_enabled: bool = Field(False, description="叠加 Kopia 去重加密多版本快照")
    schedule_hour: int = Field(4, ge=0, le=23)
    schedule_minute: int = Field(30, ge=0, le=59)
    retain_log_days: int = Field(30, ge=7, le=365)


class DesktopPetModuleConfig(BaseModel):
    enabled: bool = Field(False, description="启用桌面双桌宠与 8780 桌宠桥（可选桌面伴随扩展）")
    pet_host_port: int = Field(3093, ge=1024, le=65535, description="内部桌宠宿主回环端口（托盘打开控制台直连 3091）")
    pet_bridge_port: int = Field(8780, ge=1024, le=65535, description="AstrBot 桌宠对话桥端口")
    whisper_enable: bool = Field(True, description="启用桌宠定时气泡碎碎念")
    mirror_to_qq: bool = Field(True, description="桌宠回复同步镜像到 QQ")


class ModulesConfig(BaseModel):
    web_search: WebSearchModuleConfig = Field(default_factory=WebSearchModuleConfig)
    media: MediaModuleConfig = Field(default_factory=MediaModuleConfig)
    stickers: StickersModuleConfig = Field(default_factory=StickersModuleConfig)
    pc_control: PCControlModuleConfig = Field(default_factory=PCControlModuleConfig)
    desktop_pet: DesktopPetModuleConfig = Field(default_factory=DesktopPetModuleConfig)
    backup: BackupModuleConfig = Field(default_factory=BackupModuleConfig)


class HubConfig(BaseModel):
    host: Literal["127.0.0.1"] = Field("127.0.0.1", description="严格本机回环绑定，禁止对外网裸暴露")
    port: int = Field(3091, ge=1024, le=65535)
    astrbot_http_port: int = Field(6185, ge=1024, le=65535)
    auto_open_browser: bool = Field(True)
    prefer_app_window: bool = Field(True, description="优先使用 Edge/Chrome --app 独立无边框窗口")
    sse_max_clients: int = Field(16, ge=2, le=64)
    video_library_dir: str = Field("", description="可选只读视频宫格库目录（留空默认读 runtime 内 kept 目录）")
    balance_snapshot_file: str = Field("", description="可选只读余额快照 JSON 路径（如本地采集的 aliyun-coupon.json）")
    llama_cpu_threads: int = Field(6, ge=1, le=32, description="本地 CPU 检索模型 llama-server 线程数")


class EcosystemConfig(BaseModel):
    schema_version: int = Field(1, ge=1)
    identity: IdentityConfig = Field(default_factory=IdentityConfig)
    protocol: ProtocolConfig = Field(default_factory=ProtocolConfig)
    character: CharacterConfig = Field(default_factory=CharacterConfig)
    models: ModelsConfig = Field(default_factory=ModelsConfig)
    pipeline: PipelineConfig = Field(default_factory=PipelineConfig)
    memory: MemoryConfig = Field(default_factory=MemoryConfig)
    emotion: EmotionConfig = Field(default_factory=EmotionConfig)
    voice: VoiceConfig = Field(default_factory=VoiceConfig)
    modules: ModulesConfig = Field(default_factory=ModulesConfig)
    hub: HubConfig = Field(default_factory=HubConfig)
    plugin_overrides: dict[str, dict[str, Any]] = Field(
        default_factory=dict,
        description="全部 10 个插件的精细参数覆写层（覆盖 361+ _conf_schema.json 叶子参数）",
    )


SECTION_RELOAD_SCOPE: dict[str, str] = {
    "identity": "astrbot",
    "protocol": "protocol",
    "character": "hot",
    "models": "astrbot",
    "pipeline": "hot",
    "memory": "astrbot",
    "emotion": "hot",
    "voice": "voice",
    "modules": "astrbot",
    "hub": "hub",
    "plugin_overrides": "astrbot",
}


def export_json_schema() -> dict[str, Any]:
    schema = EcosystemConfig.model_json_schema()
    schema["x-section-reload-scope"] = SECTION_RELOAD_SCOPE
    return schema
