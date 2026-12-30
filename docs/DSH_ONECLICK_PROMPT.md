# 一句话让 DSH（DeepSeek Harness）全自动帮你部署 DaFeiYu-Box

> **为什么要反过来让 DSH 当“装机工程师”，而不是把 DSH 直接桥接当“大肥鱼”？**
> - **安全**：直接把桌面执行级 Agent（DSH）挂在 QQ 聊天框里，等于让日常消息、陌生链接与带字表情包直通本机 Shell/控屏权限，存在间接 Prompt 注入与误操作风险；而 **DaFeiYu-Box** 将日常聊天与高权限控屏物理分层，`pc-control-pack` 默认关闭且内置四重物理急停。
> - **省钱**：DSH 每轮闲聊都会携带庞大工具 Schema 与多步 ReAct 循环，高频闲聊一天可能烧掉十几到几十元；**DaFeiYu-Box** 采用 2-Call 轻量分层路由 + 实测 32%+ Prompt 缓存命中 + 本地 CPU 零显存检索 / Keenable 免费联网 / 本地 12 秒自动卸卡语音，日常陪伴成本可降 **80%~90%+**。
> - **真陪伴体验**：自带鱼心九维情绪、五维慢成长、连发合并多气泡断句，以及 3091 极简可视化控制台（12 插件 391 项参数 + 无污染沙盒实验室）。

---

## 一、直接复制这段指令喂给你的 DSH（或其他 AI 编程 Agent）

把下面整段代码块原样发给你的 **DeepSeek Harness (DSH)**、Claude Code、Codex 或 Antigravity（如已有真实仓库链接，把其中的 `<REPO_URL>` 替换为实际 GitHub 地址即可）：

```text
请作为我的本地装机工程师，在当前 Windows 11 电脑上帮我一键部署开源项目 DaFeiYu-Box（大肥鱼黑盒）。请严格遵守以下每一步与安全红线：

【安全红线】
1. 绝对不要触碰我现有的 VPN、代理软件、已登录的 QQ 客户端进程，或电脑上其他已有的项目目录。
2. 绝对不要向我索要、打印、记录或外传任何明文 API Key / Token；安装完成后请停在 3091 网页的【开箱向导】界面，由我亲手在浏览器里录入密钥。
3. 严禁修改我的系统全局 Python / Anaconda / PATH 环境变量，必须使用项目自带的 install.ps1 便携 uv 隔离安装。

【执行步骤】
1. 选择纯英文、无空格的短路径作为安装目录：默认 D:\DaFeiYu-Box（如果 D 盘不存在则改用 C:\DaFeiYu-Box，且若目标目录已存在非空文件请先向我确认不要直接覆盖）。
2. 获取 DaFeiYu-Box（优先从 GitHub Releases 下载最新 DaFeiYu-Box-v*-win64.zip 解压到安装目录；或者执行 git clone <REPO_URL> D:\DaFeiYu-Box；如国内直连 GitHub 慢，可尝试常见 GitHub 加速通道或提示我手动放好压缩包路径）。
3. 进入安装目录，执行内置零前置安装器（国内网络直接用默认清华 PyPI 镜像；如我已开全局海外代理可加 -GlobalPyPI）：
   powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 -NonInteractive
4. 安装完成后，运行 8 项 Doctor 系统与安全体检并核对输出：
   .\runtime\python\Scripts\python.exe .\engine\scripts\dfy_box.py doctor
5. 以独立后台进程启动 3091 控制与调试中心（不要挂在你的临时子 shell 上导致会话结束就关掉）：
   运行 .\start.cmd（或使用 WScript 启动 .\start-hidden.vbs），等待 http://127.0.0.1:3091/ 返回 HTTP 200。
6. 全部完成后向我汇报：安装路径、Doctor 体检结果、以及 3091 控制台地址（http://127.0.0.1:3091/），并提醒我接下来直接在浏览器【开箱向导】填入 API Key、配置外部 NapCat/LLOneBot（ws://127.0.0.1:6199/ws）与角色设定即可使用。
```

---

## 二、DSH 装完之后你只需要做 3 步（约 2 分钟）

1. 在自动弹出的 **`http://127.0.0.1:3091/`** 页面中完成 **开箱向导**：填入你自己的大模型 API Key、机器人小号 QQ 与主人 QQ、写下专属角色设定。
2. 在 **`06 实验室与轨迹`** 的无污染沙盒里先试聊两句，确认风格与回复延迟满意（不污染任何记忆和 QQ）。
3. 在 **`05 全生态配置`** 选择协议模式（推荐 `external_onebot` 对接 NapCatQQ / LLOneBot 的 `ws://127.0.0.1:6199/ws`），并到 **`07 算力与运维`** 按需打开 **Windows 开机静默自启** 与 **一键 Google Drive 无密钥备份**。

---

## 三、进阶：想按需叠加本地零显存检索或 12 秒自动卸卡语音？

同样可以继续一句话交给 DSH，或自己终端执行：

```powershell
# 查看全部可选扩展包及本机就绪状态
D:\DaFeiYu-Box\runtime\python\Scripts\python.exe D:\DaFeiYu-Box\engine\scripts\dfy_box.py install-pack --list

# 预览或拉取音视频理解包（FFmpeg + B站 720P + 视频分档宫格）
D:\DaFeiYu-Box\runtime\python\Scripts\python.exe D:\DaFeiYu-Box\engine\scripts\dfy_box.py install-pack media-pack
```

> 详细硬件梯度与各扩展包显存预算见 [MODULES.md](MODULES.md)；无损升级与一键备份见 [UPGRADE_AND_BACKUP.md](UPGRADE_AND_BACKUP.md)。
