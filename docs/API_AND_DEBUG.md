# 无污染调教实验室与本机 Debug API

DaFeiYu-Box 将全部调试与自动化能力标准化开放给本机脚本与外部 AI Agent（如 Antigravity / Codex / Claude Code），同时确保**调参不污染真实记忆、心绪与 QQ 聊天**。

---

## 一、无污染调教实验室（Tab 06）

在 `http://127.0.0.1:3091/` 进入 **`06 实验室与轨迹`**：

1. **隔离沙盒对话台**：
   - 支持 **Dry-Run 干跑**（零模型费，即时预览系统拼装 Prompt、人设、情绪注入与工具门控结果）与 **Live Sandbox 真模型试聊**（调用真实主模型但不落盘 `livingmemory`、不改 `fish_heart` 状态、不发 QQ）。
2. **单轮全链路透视镜**：
   - 逐轮回放 Stage 1 快速路由决策、召回的长期记忆条数、最终发送给主模型的上下文、模型延迟、语音标签与 Prompt 缓存命中情况。
3. **6 大单能力独立探针**：
   - **Keenable 免费联网搜索探针**
   - **看图 / 动图分镜描述探针**
   - **语音标签与括号动作剥离探针**
   - **SenseVoice ASR 状态只读探针**
   - **长期记忆只读召回探针**
   - **视觉控屏只读干跑探针**

---

## 二、本机标准化 Debug API（`/api/v1/*`）

### 鉴权方式

- **本机浏览器**：访问 `http://127.0.0.1:3091/` 自动签发 `HttpOnly + SameSite=Strict` 会话 Cookie。
- **本机脚本 / Agent**：读取 `userdata/secrets/debug-token.txt`，在请求头携带：
  ```http
  Authorization: Bearer <你的 debug-token>
  ```
- **安全边界**：3091 仅监听 `127.0.0.1`，且自动拒绝携带 `X-Forwarded-For` / `Forwarded` 等代理头的请求。完整交互式 OpenAPI 文档可直接访问 `http://127.0.0.1:3091/docs`。

### 常用只读与运维端点

| 方法与路径 | 用途 |
|---|---|
| `GET /api/v1/status` | 获取系统初始化状态、核心端口健康矩阵（安全不唤醒 `8138`） |
| `POST /api/v1/doctor` | 运行 8 项完整系统与隐私体检 |
| `GET /api/v1/config` | 读取当前 SSOT `ecosystem.yaml`（严格不含任何明文密钥） |
| `POST /api/v1/config/preview` | 预览配置修改 Diff 与影响的热重载范围（不写入磁盘） |
| `POST /api/v1/config/patch` | 原子写入配置、自动保存快照并触发 SSOT 编译 |
| `GET /api/v1/schema/all` | 获取全部 12 插件 391 项参数元数据 Schema |
| `GET /api/v1/heart` / `GET /api/v1/growth` | 读取鱼心九维情绪、牵挂线程与慢成长档案 |
| `GET /api/v1/memory/items?limit=20&offset=0&q=` | 分页检索长期记忆数据库 |
| `GET /api/v1/billing` | 读取云端账户余额快照与分阶段/分模型 Token 账本 |
| `GET /api/v1/gpu` | 读取本地 GPU 温度/显存、llama-swap 驻留模型与语音代理状态 |
| `GET /api/v1/autostart` / `POST /api/v1/autostart` | 查询或一键切换 DaFeiYu-Box 与 QQ 的 Windows 开机自启 |
| `POST /api/v1/backup/gdrive/run` | 执行一键在线 SQLite 一致性备份到 Google Drive（自动排除密钥） |
| `GET /api/v1/events` | 订阅实时 SSE 事件流（配置变更、余额刷新、备份完成等） |

### PowerShell 快速调用示例

```powershell
$token = (Get-Content D:\DaFeiYu-Box\userdata\secrets\debug-token.txt -Raw).Trim()
$headers = @{ Authorization = "Bearer $token" }

# 查询端口健康状态
Invoke-RestMethod -Uri "http://127.0.0.1:3091/api/v1/status" -Headers $headers

# 运行 8 项 Doctor 体检
Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:3091/api/v1/doctor" -Headers $headers
```
