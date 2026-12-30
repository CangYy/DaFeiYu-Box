# 快速上手指南（Windows 11 零前置部署）

本指南带你从零把 **DaFeiYu-Box** 跑起来，并在 5 分钟内进入 `3091` 统一控制与调试中心、完成 QQ 协议对接。

---

## 一、安装前必看（2 条避坑铁律）

1. **纯英文、无空格短路径**：强烈建议解压到根目录，例如 `D:\DaFeiYu-Box`。不要放在 `桌面`、`C:\Users\中文名\...` 或含空格的文件夹中，否则部分 Python C 扩展与本地推理二进制会路径报错。
2. **无需自己装 Python / Conda**：内置 `install.cmd` 会通过 Astral 的便携 **`uv`** 工具，在当前目录 `runtime\python\` 下自动拉取干净隔离的 Python 3.12，完全不污染你系统里原有的 Python 或 Anaconda 环境。

---

## 二、一键安装与首次启动

### 1. 运行安装器

解压 `DaFeiYu-Box-v*-win64.zip` 后，双击根目录的 **`install.cmd`**（或直接双击 `start.cmd`，首次运行会自动引导调用安装器）。

常用参数（如需在 PowerShell 自定义）：

```powershell
# 默认国内加速（清华 PyPI + hf-mirror）
.\install.ps1

# 海外网络 / 直连官方 PyPI 与 GitHub
.\install.ps1 -GlobalPyPI

# 仅安装 3091 控制与调试中心（暂不安装 AstrBot）
.\install.ps1 -SkipAstrBot

# 安装完成后自动启动 3091 控制台
.\install.ps1 -Launch
```

### 2. 打开 3091 统一控制与调试中心

安装完成后：
- **日常带控制台窗口启动**：双击 `start.cmd`
- **静默无黑窗后台启动**：双击 `start-hidden.vbs`（不会弹黑色命令行窗口）
- **开启开机自动静默启动**：进入控制台 `07 算力与运维` → **「Windows 开机自启管理」** 一键开启（零 UAC，纯用户级启动项，也支持顺带开关本机 QQ 自启）。

首次启动会自动以独立应用窗打开 `http://127.0.0.1:3091/`，并弹出 **开箱向导**：
1. 填入你的大模型服务商 **API Key**（支持阿里云百炼、DeepSeek、OpenAI 兼容接口等，密钥仅写入本机 `userdata/secrets/secrets.env`，永不回显）；
2. 填写机器人 QQ 号与主人 QQ 号（支持双 QQ 私聊上下文与记忆合一）；
3. 写下属于你自己的角色设定（保存于 `userdata/prompts/persona.md`）；
4. 点击完成初始化并执行 8 项 Doctor 体检。

> **先体验再连 QQ**：即使你暂时还没配置 QQ 协议端，也可以直接去 **`06 实验室与轨迹`**，在「无污染沙盒对话台」里完整测试你的角色设定、2-Call 路由、Prompt 拼接与联网能力。

---

## 三、对接 QQ 协议端（OneBot v11）

DaFeiYu-Box 支持两种协议模式（均可在控制台 `05 全生态配置` → `身份、QQ 协议与语音` 一键切换）：

### 路线 A：外部 OneBot v11 协议端（推荐：NapCatQQ / LLOneBot）

适合绝大多数已有 QQ 机器人基础的新用户，最稳定、社区教程最丰富：

1. 在 3091 控制台将 `protocol.mode` 设为 **`external_onebot`**，确认反向 WebSocket 端口为 **`6199`**（默认地址 `ws://127.0.0.1:6199/ws`）。
2. 在你的 **NapCatQQ** 或 **LLOneBot** WebUI 中新增一个 **反向 WebSocket 客户端（Reverse WS）**：
   - URL：`ws://127.0.0.1:6199/ws`
   - Token：填写 3091 控制台 `02 模型与密钥` 中配置的 `DFY_ONEBOT_TOKEN`（留空则两端均留空）
   - 心跳间隔：`30000 ms`
3. 重启服务后，在 Tab 01「端口与服务矩阵」确认 `OneBot v11 WS :6199` 显示 `ONLINE` 即可开始私聊。

### 路线 B：托管内置 SnowLuma 模式

适合希望由黑盒统一拉起和守护协议端的进阶用户：

1. 将自行获取的 SnowLuma 运行时放入 `runtime\snowluma\`；
2. 在 3091 控制台将 `protocol.mode` 设为 **`managed_snowluma`**，黑盒启动器会自动在同一 Windows Job Object 下托管 `3000 / 3001 / 5099` 端口，并在重启时自动补发漏收消息。

---

## 四、常见问题排查 (FAQ)

| 现象 | 原因与解决方法 |
|---|---|
| 双击 `install.cmd` 时 Windows 弹出 SmartScreen 蓝屏提示 | 未购买商业代码签名证书的开源脚本/程序常见提示，点击 **「更多信息」→「仍要运行」** 即可（也可直接右键检查纯文本源码 `install.ps1`）。 |
| 下载 `uv` 或依赖超时 | 确认未开启错误代理；国内直连请使用默认 `.\install.ps1`（自动走清华源），已开全局代理请运行 `.\install.ps1 -GlobalPyPI`。 |
| 3091 页面刷新后仍是旧样式 | 按 `Ctrl + F5` 强刷一次即可（v0.1.0 起已内置静态资源版本戳）。 |
| 控制台打不开或报 `403/401` | 3091 仅允许通过本机 `http://127.0.0.1:3091/` 访问，请勿通过局域网 IP 或反向代理直接访问；外部脚本请携带 `userdata/secrets/debug-token.txt` 中的 `Bearer Token`。 |
| 如何一键定位故障？ | 在控制台 `07 算力与运维` 点 **「重新体检」**，或终端执行 `runtime\python\Scripts\python.exe engine\scripts\dfy_box.py doctor`。 |
