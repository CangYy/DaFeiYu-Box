# 无损引擎升级与一键备份指南

DaFeiYu-Box 在架构层将 **引擎源码（`engine/`）** 与 **用户私有数据（`userdata/`）**、**运行时依赖（`runtime/`）** 彻底解耦，确保升级不丢记忆、备份不漏数据且绝不外泄密钥。

---

## 一、无损升级引擎（绝不碰 `userdata/`）

### 方式 A：便携 ZIP 离线无损升级（推荐）

1. 先退出正在运行的 DaFeiYu-Box（托盘右键退出或关闭启动窗口）。
2. 从 GitHub Releases 下载新版压缩包 `DaFeiYu-Box-vX.Y.Z-win64.zip`。
3. **直接把新版 ZIP 文件拖到根目录的 `upgrade.cmd` 上**（或在 PowerShell 执行）：
   ```powershell
   .\upgrade.ps1 -ZipPath D:\Downloads\DaFeiYu-Box-v0.2.0-win64.zip
   ```
4. 升级器会自动完成以下安全步骤：
   - 先把当前旧版 `engine/` 完整备份到 `userdata\backups\engine-bak-<时间戳>\`；
   - 仅替换 `engine/`、`docs/` 与根目录启动/安装脚本，**严格跳过 `userdata/` 与 `runtime/`**；
   - 如依赖有变化，用便携 `uv` 增量同步依赖；
   - 自动重新同步 12 个解耦插件、重编译 SSOT 配置并跑完 Doctor 体检。

> 升级前如果想先演练确认，可加 `-DryRun` 参数：`.\upgrade.ps1 -ZipPath ... -DryRun`。

### 方式 B：Git 克隆用户一键升级

如果你是通过 `git clone` 部署的，直接双击 `upgrade.cmd`（或运行 `.\upgrade.ps1`），脚本会自动执行 `git pull --ff-only` 并重新同步插件与配置。

---

## 二、配置快照与一键回滚

每次你在 `3091` 控制台修改 SSOT 参数并保存时，系统都会自动将改动前版本归档到 `userdata/config/snapshots/`。

- 如误调参数导致对话风格变化或服务异常，进入 **`05 全生态配置`** → **`配置快照与一键回滚`**，对比历史快照后点击一键恢复即可秒回上一个稳定版本。
- 如需把你的精调参数分享给朋友，点击 **`导出脱敏配置`**，系统会自动剥离所有 QQ 号、明文 API Key 与个人路径，仅导出可复用的结构化参数模板。

---

## 三、一键 Google Drive 无密钥云盘备份

在 `http://127.0.0.1:3091/` → **`07 算力与运维`**（或顶部报头栏 **「云盘备份」** 快捷按钮）：

1. 系统自动探测本机挂载的 Google Drive 目录（如 `G:\我的云端硬盘` 或 `G:\My Drive`），也支持手动指定任意异盘备份目录（如 `E:\Backups`）。
2. 点击 **「立即一键备份到 Google Drive」** 后：
   - 对全部核心 SQLite 数据库使用原生**在线一致性 `.backup()` API**，热备份不锁库、不损坏 WAL；
   - 同步打包你的角色人设（`persona.md`）、风格覆写、鱼心情绪成长状态、SSOT 配置与参考音色；
   - **安全铁律：强制排除 `userdata/secrets/` 目录（`secrets.env`、`debug-token.txt`）**，避免明文 API Key 上传到云盘。

> 建议：API Key 请单独妥善保存于本地密码管理器（如 KeePass / Bitwarden / 1Password），不要随业务数据上传云端。
