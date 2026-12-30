<div align="center">

# 🐟 DaFeiYu-Box（大肥鱼黑盒）

**角色完全解耦 · 零前置便携 · 本地优先的 QQ AI 陪伴生态与 `3091` 统一控制调试中心**

[![License: AGPL-3.0](https://img.shields.io/badge/License-AGPL--3.0-blue.svg)](LICENSE)
[![OS: Windows 11 x64](https://img.shields.io/badge/OS-Windows%2011%20x64-0078D6.svg)](#三步零前置上手windows-11)
[![Python 3.12+ / uv](https://img.shields.io/badge/Python-3.12%2B%20(uv%20便携隔离)-3776AB.svg)](#三步零前置上手windows-11)
[![Framework: AstrBot 4.x](https://img.shields.io/badge/AstrBot-4.x%20%2B%20OneBot%20v11-2ea44f.svg)](THIRD_PARTY_NOTICES.md)
[![Knobs: 391 可视化参数](https://img.shields.io/badge/Control%20Hub-391%20可视化参数-0047AB.svg)](#界面预览)

[快速上手](docs/QUICKSTART.md) · [**让 DSH 一键帮你装好**](docs/DSH_ONECLICK_PROMPT.md) · [界面预览](#界面预览) · [扩展包与硬件指南](docs/MODULES.md) · [无污染实验室与 API](docs/API_AND_DEBUG.md) · [无损升级与云盘备份](docs/UPGRADE_AND_BACKUP.md) · [更新日志](CHANGELOG.md)

</div>

---

## 为什么做 DaFeiYu-Box？

把一个本地 QQ 陪伴机器人打磨到「像真人一样记住你、有自己的作息和情绪、会看 B 站/动图、能发情感语音还不占爆显存」，往往要串联十几个插件、多个本地推理进程与上百个分散配置文件。

**DaFeiYu-Box** 把整套生态封装成开箱即用的**纯空壳开源黑盒**：

- **🧬 纯空壳角色解耦**：仓库内**不包含任何作者私有人设、聊天记录、QQ 号或密钥**；全部个人记忆、配置、音色与密钥严格隔离在 `.gitignore` 保护的 `userdata/` 目录，引擎升级时整包覆盖 `engine/` **零风险不碰记忆**。
- **🎛️ 3091 统一控制与调试中心（全 Python FastAPI，零 Electron 依赖）**：7 栏编号杂志风控制台集成 **12 个插件共 391 项可视化参数**、实时搜索、Diff 预览与快照回滚、九维情绪作息与慢成长档案、分页记忆库、余额与 Token 账本、Windows 零 UAC 开机静默自启，以及**无污染调教实验室**。
- **🚀 零前置 `uv` 绿色引导（内置国内镜像）**：无需提前折腾 Python/Conda，解压便携包后双击 `install.cmd`（或直接双击 `start.cmd`），自动通过便携 `uv` + 清华 PyPI / `hf-mirror` 在本地 `runtime/` 构建隔离 Python 3.12 环境与 AstrBot 底座。
- **🧩 零显卡可跑 Core + 按需模块化扩展**：没有独显也能直接跑满核心陪伴（2-Call 旗舰编排 + 长期记忆 + 情绪主动 + 零模型费 Keenable 联网 + 原文归档）；有核显/独显可按需叠加本地 CPU 零显存向量检索、Breeze TTS 2（用完 **12 秒自动卸载回 0MB 显存**）与 SenseVoice CPU ASR。
- **🛡️ 严格本机安全与隐私门禁**：3091 强制仅绑定 `127.0.0.1` 并拒绝代理转发头，采用本机 Cookie + `Bearer Token` 双鉴权；内置 `privacy_guard.py` 自动守门 Git 提交与 Release 打包。

---

## 界面预览

> 以下截图均采集自独立隔离的脱敏 Demo 实例（不含任何真实账号、余额或私密记忆）。

| 01 刊首总览（端口矩阵 · 缓存命中 · 近轮轨迹） | 03 情绪与成长（九维内驱力 · 待办牵挂 · 留白安抚） |
| :---: | :---: |
| ![01 刊首总览](docs/images/01-overview.png) | ![03 情绪与成长](docs/images/02-heart-growth.png) |
| **05 全生态配置中心（12 插件 391 项参数实时检索）** | **07 算力、余额、Token 账本与一键云盘备份** |
| ![05 全生态配置](docs/images/03-studio-391.png) | ![07 算力与运维](docs/images/04-ops-ledger.png) |

---

## 架构总览

```mermaid
flowchart LR
    QQ["QQ 客户端<br/>NapCat / LLOneBot / SnowLuma"] <-->|OneBot v11 WS| AB["AstrBot 4.x 核心<br/>2-Call 编排 + 12 解耦插件"]
    AB <--> LM["长期记忆 LivingMemory<br/>SQLite / 向量 + Rerank"]
    AB <--> FH["鱼心情绪与成长<br/>9 维内驱 · 作息 · 主动牵挂"]
    AB --> WEB["Keenable 零费联网<br/>+ 网页正文 / B站与视频宫格"]
    AB <--> VP["语音代理 :8137<br/>Breeze 12s 自动卸卡 + SenseVoice CPU"]

    HUB["3091 统一控制与调试中心<br/>FastAPI + 7 栏 Web UI + SSE + Debug API"] -->|SSOT 编译 & 快照回滚| CFG["userdata/config/ecosystem.yaml"]
    CFG -.->|自动生成下游配置| AB
    CFG -.->|热重载| VP
    HUB <-->|无污染沙盒 / 6 大探针 / Doctor| AB
```

---

## 三步零前置上手（Windows 11）

> **⚠️ 路径规范提醒**：请务必将压缩包解压到**纯英文、无空格的短路径**（例如 `D:\DaFeiYu-Box`），避免放在桌面或含中文路径下引发 Python 扩展或本地推理异常。

### 方式一：手头已有 DSH / AI 编程 Agent？直接把本仓库链接甩给它就能装（最省事！）

> **别把高权限 DSH 直接桥接当 QQ 闲聊机器人烧钱了！** 反过来让 DSH 当你的免费装机工：  
> 直接把本仓库 GitHub 链接发给你的 **DSH（DeepSeek Harness）** / Claude Code / Codex / Antigravity，说一句 **`“帮我把这个项目装到 D:\DaFeiYu-Box”`**（或复制 **[docs/DSH_ONECLICK_PROMPT.md](docs/DSH_ONECLICK_PROMPT.md)** 里的完整指令）。  
>
> **🤖 AI Agent 自动装机约定（供 DSH 读取仓库时自动执行）**：请使用纯英文无空格路径（默认 `D:\DaFeiYu-Box`），严禁触碰用户现有 VPN、QQ 进程与全局 Python，**严禁索要或打印任何明文 API Key**；解压或克隆后直接执行 `powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 -NonInteractive`（自动便携 `uv` + 清华源隔离安装），跑完 `.\runtime\python\Scripts\python.exe .\engine\scripts\dfy_box.py doctor` 后启动 `.\start-hidden.vbs`，停在 `http://127.0.0.1:3091/` 开箱向导由用户亲手填密钥即可。

### 方式二：GitHub Releases 便携绿色包（推荐无 DSH 的普通用户）

1. 前往本仓库 **Releases** 页面，下载最新的 `DaFeiYu-Box-v*-win64.zip` 并解压到 `D:\DaFeiYu-Box`。
2. **双击 `install.cmd`**（或直接双击 `start.cmd`）：
   - 自动下载便携 `uv` 到 `runtime\uv\`（**无需自己装 Python 或 Conda**）；
   - 默认启用**清华 PyPI 镜像**与 **`hf-mirror`**（海外网络可在 PowerShell 运行 `.\install.ps1 -GlobalPyPI`）；
   - 自动构建独立 Python 3.12 环境、安装核心依赖与 AstrBot 4.x、同步 12 个解耦插件并运行 8 项 Doctor 体检。
3. **双击 `start.cmd`**（日常后台静默无黑窗可双击 `start-hidden.vbs`，或在控制台 Tab 07 一键开启 Windows 开机自启）：
   - 自动在 Edge/Chrome 独立应用窗打开 **`http://127.0.0.1:3091/`**；
   - 按 **开箱向导** 填入你的大模型 API Key、选择 QQ 协议端（外部 NapCat / LLOneBot 或托管 SnowLuma）、写下你的专属角色设定即可开聊！

### 方式三：开发者源码部署

```powershell
git clone https://github.com/OWNER/DaFeiYu-Box.git D:\DaFeiYu-Box
cd D:\DaFeiYu-Box
.\install.ps1
# 强烈建议：安装本地防泄露 Git pre-commit 钩子
runtime\python\Scripts\python.exe engine\scripts\dfy_box.py install-hooks
.\start.cmd
```

详细图文步骤（含 QQ 协议对接、首次国内镜像排障、Windows SmartScreen 提示说明）见 **[docs/QUICKSTART.md](docs/QUICKSTART.md)**。

---

## 硬件配置梯度

| 档位 | 硬件要求 | 可用能力 | 推荐启用模块 |
|---|---|---|---|
| **轻量纯云端（Core）** | 任意 Windows 11 电脑（**零独显**，8GB+ RAM） | 2-Call 旗舰聊天、长期记忆（云端 Embedding）、情绪作息主动、Keenable 免费联网、原文归档、3091 调试中心 | 默认内置，开箱即用 |
| **本地零显存增强** | 任意核显 / CPU（16GB+ RAM） | 叠加本地 `llama-swap` 零显存向量检索 + Rerank 精排、B 站 720P 与分档视频宫格、语义表情包 | `local-retrieval-cpu` + `media-pack` + `sticker-pack` |
| **完整多模态沉浸** | NVIDIA 独显 ≥ 6GB VRAM（如 RTX 4060 8GB） | 叠加 **Breeze TTS 2** 7 种情感语音（空闲 12s 自动卸载回 0MB 显存）+ **SenseVoice CPU ASR** 语音识别与副语言情绪透传 | 再加 `voice-pack` |

查看与按需拉取扩展包：

```powershell
runtime\python\Scripts\python.exe engine\scripts\dfy_box.py install-pack --list
runtime\python\Scripts\python.exe engine\scripts\dfy_box.py install-pack media-pack
```

完整扩展包说明、端口矩阵与显存预算见 **[docs/MODULES.md](docs/MODULES.md)**。

---

## 目录结构与常用命令

```text
DaFeiYu-Box/
├── install.cmd / install.ps1   # 零前置 uv 一键安装器（内置国内镜像与中文路径体检）
├── start.cmd                   # 单入口启动器（首次自动引导安装 + Job Object 托管）
├── start-hidden.vbs            # Windows 静默无黑窗启动器（支持开机自启）
├── upgrade.cmd / upgrade.ps1   # 无损引擎升级器（自动备份旧 engine/，严禁碰 userdata/）
├── engine/                     # 只读引擎源码（进 Git，升级可整包替换）
│   ├── control_hub/            # 3091 FastAPI 后端 + 7 栏极简 Web UI + SSOT + Debug Lab
│   ├── launcher/               # Windows Job Object 进程守护与托盘壳
│   ├── plugins/                # 12 个解耦核心与可选插件（含 vendor/ 上游版权声明）
│   ├── voice_proxy/            # Breeze 12s 懒加载卸卡 + SenseVoice ASR 代理
│   ├── manifests/              # 模块化扩展包清单 (modules.json)
│   └── scripts/                # dfy_box CLI / setup / install_pack / privacy_guard / build_release
├── docs/                       # 保姆级分册文档与脱敏实机截图
├── runtime/                    # [.gitignore] 便携 uv、隔离 Python、AstrBot 与按需下载的权重
└── userdata/                   # [.gitignore] 唯一用户私有目录（配置 / 密钥 / 人设 / 数据库 / 快照）
```

常用运维 CLI：

```powershell
runtime\python\Scripts\python.exe engine\scripts\dfy_box.py doctor          # 8 项系统与安全体检
runtime\python\Scripts\python.exe engine\scripts\dfy_box.py status          # 非侵入式端口检查（不误唤醒 8138）
runtime\python\Scripts\python.exe engine\scripts\dfy_box.py compile         # 重新编译 ecosystem.yaml -> 下游原生配置
runtime\python\Scripts\python.exe engine\scripts\dfy_box.py install-pack --list  # 查看可选扩展包状态
runtime\python\Scripts\python.exe engine\scripts\dfy_box.py privacy         # 开源隐私与编码防泄露扫描
runtime\python\Scripts\python.exe engine\scripts\dfy_box.py build-release   # 构建经隐私校验的 Releases 便携 ZIP
```

---

## 文档索引

| 文档 | 内容说明 |
|---|---|
| [docs/QUICKSTART.md](docs/QUICKSTART.md) | 零前置安装、国内镜像切换、NapCat / LLOneBot / SnowLuma 对接与常见报错排查 |
| [docs/DSH_ONECLICK_PROMPT.md](docs/DSH_ONECLICK_PROMPT.md) | **一句话喂给 DSH / AI Agent 全自动部署 DaFeiYu-Box 的防踩坑标准指令** |
| [docs/MODULES.md](docs/MODULES.md) | Core 与 5 大可选扩展包、完整端口表、显存租约机制与高权限控屏安全说明 |
| [docs/API_AND_DEBUG.md](docs/API_AND_DEBUG.md) | 无污染调教实验室、6 大单能力探针、`/api/v1/*` Debug API 与 SSE 事件流 |
| [docs/UPGRADE_AND_BACKUP.md](docs/UPGRADE_AND_BACKUP.md) | 无损升级（ZIP 拖拽 / Git 拉取）、一键 Google Drive 无密钥云盘备份与快照回滚 |
| [CHANGELOG.md](CHANGELOG.md) | 版本演进与更新日志 |
| [CONTRIBUTING.md](CONTRIBUTING.md) | 本地开发、编码铁律、`privacy_guard` 钩子与 PR 自测清单 |
| [SECURITY.md](SECURITY.md) | 本机安全边界、漏洞披露流程与合规免责声明 |
| [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) | 上游开源项目与 vendored 插件完整致谢及协议声明 |

---

## 开源协议与免责声明

- 本项目与 AstrBot、`astrbot_plugin_livingmemory`、`astrbot_plugin_vision` 保持一致，采用 **[AGPL-3.0](LICENSE)** 开源协议，完整上游归属见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
- **免责声明**：本项目仅供个人学习、本地 AI 架构研究与技术交流使用，严禁用于任何违法违规或灰黑产场景。本项目仅对接标准 OneBot v11 协议端，不内置任何绕过平台风控的私有实现；第三方 QQ 协议端风险、高权限控屏动作确认及云端 API 费用均由使用者自行承担。
