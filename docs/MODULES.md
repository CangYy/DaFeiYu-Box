# 模块化扩展包、端口矩阵与显存管理

DaFeiYu-Box 采用 **「零显卡 Core 底座 + 5 大按需扩展包」** 架构。你可以按自己的显卡与需求自由组合，所有资产路径与校验规则均集中定义在 [engine/manifests/modules.json](../engine/manifests/modules.json)。

---

## 一、Core 底座与 5 大扩展包

| 包 ID | 名称 | 显卡需求 | 预计体积 | 默认状态 | 说明 |
|---|---|---|---|---|---|
| `core` | **Core 核心底座** | 零显卡 | ~260 MB | ✅ 默认安装 | 便携 Python 3.12 + AstrBot 4.x + 2-Call 编排 + 长期记忆 + 鱼心情绪成长 + Keenable 免费联网 + 原文归档 + 3091 控制台 |
| `local-retrieval-cpu` | **本地 CPU 零显存记忆检索包** | 零显卡（纯 CPU） | ~1.35 GB | 可选关闭 | `llama-swap` + `llama-server` + `Qwen3-Embedding-0.6B` + `bge-reranker-v2-m3`，零显存免云端 Embedding 费用 |
| `voice-pack` | **本地语音包（Breeze + SenseVoice）** | NVIDIA ≥ 6GB VRAM | ~3.85 GB | 可选关闭 | Breeze TTS 2（7 种情感语音标签，空闲 12s 自动卸卡回 0MB）+ 常驻 CPU SenseVoice ASR（~150ms 转写与笑叹副语言透传） |
| `media-pack` | **音视频理解包（B 站 + 视频宫格）** | 零显卡 | ~140 MB | 可选关闭 | FFmpeg + B 站 720P 解析 + 按时长分档抽帧拼宫格 |
| `sticker-pack` | **表情包语义扩展** | 零显卡 | ~80 MB | 可选关闭 | 支持社区动态 GIF 模板与语义自动选用 |
| `pc-control-pack` | **电脑协同与视觉控屏** | 零显卡 | ~15 MB | 🔒 **高权限默认关闭** | 仅限主人私聊触发；UIA 红框 + WinRT OCR 橙框 + 四重急停；开启需在 3091 显式二次确认 |

---

## 二、命令行一键查看与拉取扩展包

```powershell
# 列出全部扩展包及安装进度
runtime\python\Scripts\python.exe engine\scripts\dfy_box.py install-pack --list

# 预览下载计划（不写入任何文件，默认启用 hf-mirror 与 GitHub 加速）
runtime\python\Scripts\python.exe engine\scripts\dfy_box.py install-pack media-pack --dry-run

# 实际拉取扩展包（例如 FFmpeg）
runtime\python\Scripts\python.exe engine\scripts\dfy_box.py install-pack media-pack

# 海外网络关闭国内镜像重写
runtime\python\Scripts\python.exe engine\scripts\dfy_box.py install-pack media-pack --no-mirror
```

> 对于上游采用分平台 Release 页面分发的组件（如 `llama.cpp`、`Breeze2-TTS`、`sherpa-onnx`），`install-pack` 会清晰输出上游直达地址与目标放置路径（`runtime/...`），放好后再次运行 `dfy_box.py doctor` 即可自动识别。

---

## 三、完整端口与服务矩阵（全回环 `127.0.0.1`）

| 端口 | 服务 | 所属模块 | 说明 |
|---|---|---|---|
| `3091` | **统一控制与调试中心** | Core | 7 栏 Web UI、SSOT 编译器、无污染实验室、Debug API 与 SSE |
| `6185` | AstrBot HTTP / WebUI | Core | AstrBot 管理与内部回调 |
| `6199` | OneBot v11 Reverse WS | Core | 接收来自 NapCat / LLOneBot / SnowLuma 的 QQ 事件 |
| `3000` / `3001` / `5099` | SnowLuma HTTP / WS / WebUI | 可选托管协议 | 仅在 `protocol.mode == managed_snowluma` 时启动 |
| `11434` | `llama-swap` 向量与精排路由 | `local-retrieval-cpu` | 兼容 OpenAI `/v1/embeddings` 与 `/v1/rerank`，纯 CPU 零显存 |
| `8137` | 本地语音代理 + 显存租约 | `voice-pack` | 统一接管 TTS/ASR 入口、动作括号剥离与 12s 自动卸载定时器 |
| `8138` | Breeze TTS 2 引擎（按需） | `voice-pack` | **严禁直接探测此端口**；仅在收到语音合成请求时懒加载，空闲 12s 自动归零显存 |
| `8139` | SenseVoice CPU ASR | `voice-pack` | INT8 ONNX 常驻 CPU，不占独显 |
| `3093` / `8780` | 双桌宠宿主 / 桌宠对话桥 | 可选桌宠扩展 | 仅本机回环严格鉴权；托盘入口直连 `3091` |

---

## 四、高权限模块（`pc-control-pack`）安全护栏

若你在 3091 控制台显式确认开启 `pc-control-pack`，以下安全保护默认全程生效：

1. **仅限主人白名单私聊**：非主人账号或群聊消息永不进入控屏路由。
2. **四重物理急停**：执行视觉控屏期间，只要用户手动移动鼠标超过阈值（默认 `150px`）、按 `Esc`、切窗或触发超时，立即中止操作。
3. **高危动作二次确认**：发送聊天消息、系统关键变更等高危操作需明确确认。
4. **敏感窗口保护**：检测到密码管理器、支付、密钥编辑等敏感窗口时自动阻断截图与注入。
