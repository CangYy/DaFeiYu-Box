# 更新日志 (Changelog)

本项目遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/) 规范与语义化版本号。

## [0.1.0] - 2026-12-30

### ✨ 核心发布
- **纯空壳角色解耦黑盒架构**：引擎代码（`engine/`）与用户私有数据（`userdata/`）、便携运行时（`runtime/`）完全物理隔离，支持一键无损覆盖引擎升级。
- **3091 统一控制与调试中心（全 Python FastAPI）**：
  - 7 栏编号杂志风极简界面：**01 刊首总览 / 02 模型与密钥 / 03 情绪与成长 / 04 记忆与资料 / 05 全生态配置（391 项参数）/ 06 实验室与轨迹 / 07 算力与运维**。
  - **开箱向导**：零配置文件手写，首次打开即可录入 API Key、选择内置 SnowLuma 或外部 OneBot v11（NapCat / LLOneBot）并编写专属角色设定。
  - **无污染调教实验室**：独立沙盒对话台 + 单轮全链路透视镜 + 6 大单能力探针，调试不污染真实记忆与心绪状态。
  - **算力与运维一体化**：GPU / Breeze 显存管理、阿里云百炼与 DeepSeek 余额自动刷新、分阶段/分模型 Token 账本、Windows 零 UAC 开机静默自启开关（含本机 QQ 自启联动）、双桌宠控制、一键 Google Drive 无密钥云盘备份与 8 项 Doctor 体检。
- **12 个解耦核心与可选插件**：完整集成 2-Call 直连编排、长期记忆（`livingmemory`）、情绪作息与主动陪伴（`fish_heart`）、Keenable 零模型费联网搜索、原文归档、B 站与分档视频宫格、表情包语义检索、可选高权限混合视觉控屏（默认关闭）。
- **零前置 Windows 便携封装**：
  - 新增 `install.cmd` / `install.ps1`（基于 `uv` 自动拉取隔离 Python 3.12 + 依赖 + AstrBot，内置国内清华 PyPI 与 `hf-mirror` 加速，用户无需预装 Python）。
  - 新增 `start-hidden.vbs`（开机/日常静默无黑窗启动器）与 `upgrade.cmd` / `upgrade.ps1`（自动备份旧引擎的无损升级器）。
  - 新增 `engine/scripts/install_pack.py` 与 `dfy_box.py install-pack`（按需拉取可选扩展包）。
- **隐私与开源安全门禁**：内置 `privacy_guard.py`（支持 `repo` / `staged` / `release` 三模式），自动阻断 API Key、数据库、私有目录与个人路径进入仓库或发行包。
