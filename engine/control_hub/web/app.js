(() => {
  const esc = window.DFYSchemaForm.esc;
  const $ = (id) => document.getElementById(id);

  const VIEWS = {
    overview: { no: "01", title: "刊首总览", sub: "端口健康矩阵、RTX 4060 显存与 Breeze 状态、快捷运维与近轮轨迹快览" },
    models: { no: "02", title: "模型与密钥", sub: "主流服务商 API Key 保险箱（只写不回显 + 测连通拉模型）与 7 大能力槽位可视化路由" },
    heart: { no: "03", title: "情绪与成长", sub: "鱼心九维实时驱动、留白与待办管理、五维慢成长回滚及鱼心全部 69 项精细配置" },
    memory: { no: "04", title: "记忆与资料", sub: "长期记忆检索/在线编辑/安全删除、永久聊天归档、视频宫格画廊及记忆引擎全部 124 项配置" },
    studio: { no: "05", title: "全生态配置中心", sub: "12 插件 391+ 参数可视化表单引擎、全局实时搜索、角色人设、语音与小抄、Diff 预览与一键回滚" },
    lab: { no: "06", title: "实验室与轨迹", sub: "无污染沙盒对话、单轮全链路透视抽屉、6 大单能力探针、实时日志与本机标准化 Debug API" },
    ops: { no: "07", title: "算力、账单与运维", sub: "一键备份到 Google Drive、余额与 Token 账本、GPU/llama-swap、扩展模块与 8 项 Doctor 体检" },
  };

  const VIEW_ORDER = ["overview", "models", "heart", "memory", "studio", "lab", "ops"];

  const state = {
    view: "overview",
    subtab: { heart: "live", memory: "items", studio: "persona", lab: "sandbox" },
    memPager: { q: "", page: 1, pageSize: 20 },
    archPager: { q: "", page: 1, pageSize: 50 },
    studioFilter: "",
    status: null,
    config: null,
    secrets: {},
    pluginCatalog: null,
    providerTemplates: {},
    discoveredModels: {},
    events: [],
    lastDoctor: null,
  };

  function toast(msg, isErr = false) {
    const el = $("toast");
    el.textContent = msg;
    el.className = `toast${isErr ? " err" : ""}`;
    clearTimeout(el._t);
    el._t = setTimeout(() => el.classList.add("hidden"), 3500);
  }

  async function api(path, opts = {}) {
    const headers = { "Content-Type": "application/json", ...(opts.headers || {}) };
    const res = await fetch(path, { credentials: "same-origin", ...opts, headers });
    const txt = await res.text();
    let data = {};
    try { data = txt ? JSON.parse(txt) : {}; } catch { data = { raw: txt }; }
    if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
    return data;
  }

  // ---------- Drawer & Command Palette ----------
  function openDrawer(kicker, title, html) {
    $("drawer-kicker").textContent = kicker;
    $("drawer-title").textContent = title;
    $("drawer-body").innerHTML = html;
    $("drawer-backdrop").classList.remove("hidden");
    $("inspector-drawer").classList.remove("hidden");
  }
  function closeDrawer() {
    $("drawer-backdrop").classList.add("hidden");
    $("inspector-drawer").classList.add("hidden");
  }
  $("drawer-close").addEventListener("click", closeDrawer);
  $("drawer-backdrop").addEventListener("click", closeDrawer);

  function formatTraceMeta(t, includeRecall = false) {
    const parts = [t.ts, t.model_slot || (t.source === "live" ? "live" : "sandbox"), `${t.latency_ms ?? 0}ms`];
    if (includeRecall && t.recalled_count != null) parts.push(`记忆 ${t.recalled_count} 条`);
    return parts.filter(Boolean).join(" · ");
  }

  function formatBalancePill(billRes) {
    const bal = billRes?.balance_snapshot || {};
    const aliyunBal = bal.aliyun?.balance ?? bal.aliyun_balance ?? bal.balance;
    const dsBal = bal.ds?.total ?? bal.ds_balance;
    if (aliyunBal != null) {
      const aNum = Number(aliyunBal);
      const aStr = Number.isFinite(aNum) ? `¥${aNum.toFixed(2)}` : `¥${aliyunBal}`;
      return dsBal != null ? `${aStr} · DS ¥${dsBal}` : aStr;
    }
    if (dsBal != null) return `DS ¥${dsBal}`;
    return `${billRes?.usage?.total_calls || 0} calls`;
  }

  const COMMANDS = [
    { label: "01 刊首总览", key: "1", keywords: "首页 总览 端口 overview status", run: () => switchView("overview") },
    { label: "02 模型与 API Key 保险箱", key: "2", keywords: "模型 密钥 key api 服务商 槽位 models", run: () => switchView("models") },
    { label: "03 情绪与成长（含鱼心 69 项配置）", key: "3", keywords: "情绪 鱼心 成长 留白 待办 heart growth", run: () => switchView("heart") },
    { label: "04 记忆与资料（含记忆引擎 124 项配置）", key: "4", keywords: "记忆 聊天归档 视频宫格 memory archive video", run: () => switchView("memory") },
    { label: "05 全生态 391+ 参数配置中心", key: "5", keywords: "参数 插件 人设 语音 小抄 快照 回滚 studio config", run: () => switchView("studio") },
    { label: "06 无污染调教实验室与轨迹", key: "6", keywords: "实验室 沙盒 轨迹 探针 日志 debug lab", run: () => switchView("lab") },
    { label: "07 算力、账单、云盘 (Google Drive) 备份与运维", key: "7", keywords: "算力 显存 账单 余额 云盘 备份 体检 gdrive ops", run: () => switchView("ops") },
    { label: "立即一键备份到云盘 (Google Drive)", key: "GDRIVE", keywords: "云盘 备份 同步 google drive backup", run: () => triggerGDriveBackup() },
    { label: "立即刷新阿里云百炼与 DeepSeek 余额", key: "BALANCE", keywords: "余额 账单 刷新 阿里 百炼 deepseek balance", run: () => triggerRefreshBalance() },
    { label: "一键召回桌面双桌宠到主屏中心", key: "PET", keywords: "桌宠 召回 女仆 猫娘 8780 pet summon", run: () => triggerPetSummonAll() },
    { label: "运行 8 项 Doctor 系统体检", key: "DOCTOR", keywords: "体检 健康检查 doctor health", run: async () => { await runDoctorAndShow(); } },
    { label: "安全释放 Breeze 8138 显存", key: "VRAM", keywords: "显存 卸载 语音 gpu breeze unload", run: () => triggerUnloadVoice() },
    { label: "导出脱敏配置分享包（无密钥/QQ/人设）", key: "EXPORT", keywords: "导出 分享 脱敏 export share", run: () => exportSharePack() },
    { label: "切换棉纸浅色 / 墨夜深色主题", key: "THEME", keywords: "主题 深色 浅色 夜间 paper night theme", run: () => toggleTheme() },
    { label: "重新打开开箱引导向导", key: "WIZARD", keywords: "向导 初始化 wizard setup", run: () => $("wizard-modal").classList.remove("hidden") },
  ];

  function openCmdPalette() {
    $("cmd-mask").classList.remove("hidden");
    $("cmd-input").value = "";
    renderCmdList("");
    $("cmd-input").focus();
  }
  function closeCmdPalette() { $("cmd-mask").classList.add("hidden"); }
  function renderCmdList(q) {
    const low = (q || "").trim().toLowerCase();
    const hits = COMMANDS.filter((c) => !low || `${c.label} ${c.key} ${c.keywords || ""}`.toLowerCase().includes(low));
    $("cmd-list").innerHTML = hits.map((c, i) => `
      <button class="cmd-item" data-cmd-idx="${i}" type="button">
        <span>${esc(c.label)}</span><kbd class="badge">${esc(c.key)}</kbd>
      </button>
    `).join("");
    $("cmd-list").querySelectorAll("[data-cmd-idx]").forEach((btn, idx) => {
      btn.addEventListener("click", () => { closeCmdPalette(); hits[idx].run(); });
    });
  }
  $("btn-cmd-open").addEventListener("click", openCmdPalette);
  $("cmd-input").addEventListener("input", (e) => renderCmdList(e.target.value));
  $("cmd-mask").addEventListener("click", (e) => { if (e.target === $("cmd-mask")) closeCmdPalette(); });

  // ---------- Theme Toggle ----------
  function applyTheme(t) {
    document.documentElement.setAttribute("data-theme", t);
    localStorage.setItem("dfy_theme", t);
    $("btn-theme-toggle").textContent = t === "night" ? "NIGHT" : "PAPER";
  }
  function toggleTheme() {
    const cur = document.documentElement.getAttribute("data-theme") || "paper";
    applyTheme(cur === "night" ? "paper" : "night");
  }
  applyTheme(localStorage.getItem("dfy_theme") || "paper");
  $("btn-theme-toggle").addEventListener("click", toggleTheme);

  // ---------- Shared Core Actions ----------
  async function loadBaseData() {
    const [st, cfgRes, schRes, catRes, gpuRes, billRes] = await Promise.all([
      api("/api/v1/status"),
      api("/api/v1/config"),
      api("/api/v1/schema"),
      api("/api/v1/plugins/schemas").catch(() => ({ total_knobs: 0, plugins: [] })),
      api("/api/v1/gpu").catch(() => ({ gpu: { available: false } })),
      api("/api/v1/billing").catch(() => ({ usage: {}, balance_snapshot: {} })),
    ]);
    state.status = st;
    state.config = cfgRes.config;
    state.secrets = cfgRes.secrets || {};
    state.providerTemplates = schRes.provider_templates || {};
    state.pluginCatalog = catRes || { total_knobs: 0, plugins: [] };
    state.gpu = gpuRes;
    state.billing = billRes;

    const charName = (state.config?.character?.display_name || "").trim();
    $("brand-title").textContent = charName ? `${charName} · DaFeiYu-Box` : "DaFeiYu-Box";
    $("brand-sub").textContent = `v${st.version} · ${state.pluginCatalog.total_knobs || 0} KNOBS · ISSUE 04`;
    const mainSlot = state.config?.models?.slots?.chat_main;
    $("strip-model").textContent = mainSlot ? `MAIN · ${mainSlot.model}` : "MODEL · —";
    $("strip-ports").textContent = `PORTS · ${st.ports.required_online}/${st.ports.required_total}`;

    if (gpuRes.gpu?.available) {
      const g = gpuRes.gpu;
      $("pill-gpu-txt").textContent = `${Math.round(g.vram_used_mb)}/${Math.round(g.vram_total_mb)}MB · ${Math.round(g.temp_c)}°C`;
    } else {
      $("pill-gpu-txt").textContent = "CPU / N/A";
    }
    $("pill-balance-txt").textContent = formatBalancePill(billRes);

    if (!st.initialized && !sessionStorage.getItem("dfy_wiz_dismissed")) {
      $("wizard-modal").classList.remove("hidden");
    }
  }

  async function triggerUnloadVoice() {
    try {
      const res = await api("/api/v1/voice/unload", { method: "POST" });
      toast(res.ok ? "已向 8137 发送卸载指令释放 Breeze 显存" : `卸载返回：${res.error || "代理未启动"}`, !res.ok);
      await loadBaseData();
    } catch (e) { toast(e.message, true); }
  }

  async function triggerGDriveBackup(targetDir = "", subfolder = "") {
    toast("正在执行在线 SQLite 一致性快照并同步到 Google Drive…");
    try {
      const res = await api("/api/v1/backup/gdrive/run", {
        method: "POST",
        body: JSON.stringify({ target_dir: targetDir, subfolder }),
      });
      toast(`Google Drive 备份完成：${res.files_count} 文件 / ${res.total_mb}MB（${res.elapsed_sec}s，已排除密钥）`);
      if (state.view === "ops") renderCurrentView();
    } catch (e) { toast(e.message, true); }
  }

  async function triggerRefreshBalance() {
    toast("正在实时拉取阿里云百炼代金券与 DeepSeek 余额…");
    try {
      const res = await api("/api/v1/billing/refresh", { method: "POST" });
      await loadBaseData();
      const ali = res.snapshot?.aliyun?.balance;
      const ds = res.snapshot?.ds?.total;
      const summary = [ali != null ? `百炼 ¥${Number(ali).toFixed(2)}` : null, ds != null ? `DS ¥${ds}` : null].filter(Boolean).join(" · ");
      toast(res.ok ? `余额已刷新：${summary || "OK"}` : `部分刷新失败：${res.aliyun_status?.error || res.deepseek_status?.error || "检查密钥"}`, !res.ok);
      if (state.view === "ops" || state.view === "overview") renderCurrentView();
    } catch (e) { toast(e.message, true); }
  }

  async function triggerPetSummonAll() {
    try {
      const res = await api("/api/v1/pet/control", {
        method: "POST",
        body: JSON.stringify({ target: "all", action: "summon", summonCenter: true }),
      });
      toast(res.ok ? "已将双桌宠召回主屏中心" : (res.error || "桌宠未在线"), !res.ok);
    } catch (e) { toast(e.message, true); }
  }

  async function runDoctorAndShow() {
    try {
      const res = await api("/api/v1/doctor", { method: "POST" });
      state.lastDoctor = res;
      const s = res.summary;
      toast(`8 项体检完成：${s.pass}/${s.total} PASS · ${s.warn} WARN · ${s.fail} FAIL`, s.fail > 0);
      if (state.view === "overview" || state.view === "ops") renderCurrentView();
      return res;
    } catch (e) { toast(e.message, true); }
  }

  async function exportSharePack() {
    try {
      const pack = await api("/api/v1/config/export");
      const blob = new Blob([JSON.stringify(pack, null, 2)], { type: "application/json" });
      const a = document.createElement("a");
      a.href = URL.createObjectURL(blob);
      a.download = "dafeiyu-box-share-config.json";
      a.click();
      toast("已导出脱敏分享配置（已剥离密钥、QQ、人设与私人路径）");
    } catch (e) { toast(e.message, true); }
  }

  async function savePluginSchemaConfig(pluginId, values) {
    let confirmHP = false;
    if (pluginId === "dafeiyu_dsh" && values?.enable === true && !state.config?.modules?.pc_control?.enabled) {
      confirmHP = window.confirm("高权限确认：启用电脑协同与混合式视觉控屏允许主人私聊触发桌面只读感知与视觉操作，确认开启？");
      if (!confirmHP) return;
    }
    try {
      const res = await api(`/api/v1/plugins/${encodeURIComponent(pluginId)}/config`, {
        method: "POST",
        body: JSON.stringify({ values, reason: `ui-plugin-${pluginId}`, confirm_high_privilege: confirmHP }),
      });
      toast(`插件 ${pluginId} 配置已保存留快照并同步（影响：${(res.compile?.affected_services || []).join(",") || "hot"}）`);
      await loadBaseData();
    } catch (e) { toast(e.message, true); }
  }

  // ==================== 01 刊首总览 ====================
  async function renderOverview(root) {
    const [tracesRes, memRes, gdRes] = await Promise.all([
      api("/api/v1/lab/traces?limit=6"),
      api("/api/v1/memory/items?limit=1"),
      api("/api/v1/backup/gdrive/status"),
    ]);
    const st = state.status;
    const g = state.gpu?.gpu || {};
    const u = state.billing?.usage || {};
    const doc = state.lastDoctor;

    root.innerHTML = `
      <div class="stack">
        <div class="grid-4">
          <div class="kpi accent">
            <div class="kpi-label">CORE PORTS</div>
            <div class="kpi-val">${st.ports.required_online} / ${st.ports.required_total}</div>
            <div class="kpi-sub">${st.ports.all_required_online ? "必需服务全部在线" : "隔离/独立中心模式"}</div>
          </div>
          <div class="kpi ok">
            <div class="kpi-label">GPU / VRAM</div>
            <div class="kpi-val">${g.available ? `${Math.round(g.vram_used_mb)} MB` : "CPU 模式"}</div>
            <div class="kpi-sub">${g.available ? `${esc(g.name)} · ${Math.round(g.temp_c)}°C · 利用率 ${Math.round(g.util_pct)}%` : "零显卡亦可畅跑 Core"}</div>
          </div>
          <div class="kpi">
            <div class="kpi-label">LONG-TERM MEMORY</div>
            <div class="kpi-val">${memRes.total || 0} 条</div>
            <div class="kpi-sub">已集成 ${state.pluginCatalog.total_knobs} 项全生态可调参数</div>
          </div>
          <div class="kpi warn">
            <div class="kpi-label">PROMPT CACHE HIT</div>
            <div class="kpi-val">${u.cache_hit_pct || 0}%</div>
            <div class="kpi-sub">累计记录 ${u.total_calls || 0} 次模型调用</div>
          </div>
        </div>

        <div class="card tint">
          <div class="row-gap wrap" style="justify-content:space-between">
            <div class="row-gap wrap">
              <button class="btn primary" id="ov-doctor" type="button">一键 8 项体检</button>
              <button class="btn ok" id="ov-gdrive" type="button">一键备份到 Google Drive</button>
              <button class="btn" id="ov-models" type="button">配置 API Key 与模型</button>
              <button class="btn" id="ov-studio" type="button">搜索 ${state.pluginCatalog?.total_knobs || 391} 项全生态参数</button>
              <button class="btn" id="ov-unload" type="button">释放 Breeze 显存</button>
              <button class="btn" id="ov-export" type="button">导出脱敏配置</button>
            </div>
            <span class="badge ${gdRes.detected ? "ok" : "warn"}">${gdRes.detected ? `Google Drive 就绪: ${esc(gdRes.subfolder)}` : "未检测到 G 盘挂载"}</span>
          </div>
        </div>

        <div class="grid-2">
          <div class="card">
            <div class="card-head">
              <h2>端口与服务矩阵（安全不误唤醒 8138）</h2>
              <span class="badge">${st.ports.services.length} 项监听</span>
            </div>
            <div class="list">
              ${st.ports.services.map((s) => `
                <div class="list-row">
                  <div><strong>${esc(s.name)}</strong> <span class="mono muted">:${s.port}</span> <span class="muted">${esc(s.note || "")}</span></div>
                  <span class="badge ${s.online ? "ok" : (s.required ? "fail" : "warn")}">${s.online ? "ONLINE" : (s.required ? "OFFLINE" : "IDLE")}</span>
                </div>
              `).join("")}
            </div>
          </div>

          <div class="card">
            <div class="card-head">
              <h2>最近 6 轮对话轨迹快览</h2>
              <button class="btn sm" id="ov-go-lab" type="button">进入实验室 →</button>
            </div>
            <div class="list" id="ov-traces">
              ${(tracesRes.traces || []).length ? tracesRes.traces.map((t) => `
                <div class="list-row clickable" data-open-trace="${esc(t.id)}">
                  <div class="flex1">
                    <strong>[${esc(t.source)}] ${esc(t.input || "(空)")}</strong>
                    <div class="muted mono">${esc(formatTraceMeta(t, false))}</div>
                  </div>
                  <span class="badge accent">${esc(t.voice_tag || "TEXT")}</span>
                </div>
              `).join("") : `<div class="muted">暂无轨迹，去「06 实验室与轨迹」发一条沙盒消息即可看到完整透视</div>`}
            </div>
          </div>
        </div>

        ${doc ? `
        <div class="card">
          <div class="card-head">
            <h2>最新 8 项 Doctor 体检明细</h2>
            <span class="badge ${doc.summary.fail ? "fail" : (doc.summary.warn ? "warn" : "ok")}">${doc.summary.pass}/${doc.summary.total} PASS</span>
          </div>
          <div class="grid-2">
            ${doc.checks.map((c) => `
              <div class="list-row">
                <div><strong>${esc(c.name)}</strong><div class="muted">${esc(c.detail)}</div></div>
                <span class="badge ${c.status === "PASS" ? "ok" : (c.status === "FAIL" ? "fail" : "warn")}">${c.status}</span>
              </div>
            `).join("")}
          </div>
        </div>` : ""}
      </div>
    `;

    $("ov-doctor").addEventListener("click", runDoctorAndShow);
    $("ov-gdrive").addEventListener("click", () => triggerGDriveBackup());
    $("ov-models").addEventListener("click", () => switchView("models"));
    $("ov-studio").addEventListener("click", () => switchView("studio"));
    $("ov-unload").addEventListener("click", triggerUnloadVoice);
    $("ov-export").addEventListener("click", exportSharePack);
    $("ov-go-lab").addEventListener("click", () => switchView("lab"));
    root.querySelectorAll("[data-open-trace]").forEach((el) => {
      el.addEventListener("click", () => openTraceDrawer(el.dataset.openTrace));
    });
  }

  // ==================== 02 模型与密钥（头等舱工作台） ====================
  async function renderModels(root) {
    if (!state.config?.models) {
      root.innerHTML = `<div class="card"><div class="muted">配置尚未加载，请点击右上角「刷新」重试</div></div>`;
      return;
    }
    const models = state.config.models;
    const providers = models.providers || {};
    const slots = models.slots || {};
    const provKeys = Object.keys(providers);

    // Aggregate model suggestions from templates + live probed models
    const modelSuggestions = new Set([
      "deepseek-v4-pro", "deepseek-v4.1-flash-1214", "qwen4-35b-a3b", "qwen4-max", "qwen3.8-flash",
      "deepseek-chat", "deepseek-reasoner", "text-embedding-v3", "BAAI/bge-m3",
    ]);
    Object.values(state.providerTemplates).forEach((t) => {
      Object.values(t.recommended_models || {}).forEach((m) => modelSuggestions.add(m));
    });
    Object.values(state.discoveredModels).forEach((arr) => arr.forEach((m) => modelSuggestions.add(m)));

    const datalistHtml = `<datalist id="dfy-model-suggestions">${Array.from(modelSuggestions).sort().map((m) => `<option value="${esc(m)}"></option>`).join("")}</datalist>`;

    const SLOT_META = [
      { id: "chat_main", title: "主回复大脑 (chat_main)", desc: "核心陪伴对话、语音标签裁定与工具调用" },
      { id: "router_fast", title: "Stage 1 轻路由 (router_fast)", desc: "低延迟无思考：同时裁定记忆精选、电脑工具与安静留白" },
      { id: "vision_image", title: "图片与动图看图 (vision_image)", desc: "静图与 6 帧 GIF/WebP 分镜事无巨细视觉转述" },
      { id: "vision_video", title: "视频宫格理解 (vision_video)", desc: "B 站与 QQ 视频分时长抽帧宫格分析" },
      { id: "memory_writer", title: "长期记忆写入 (memory_writer)", desc: "低温稳定整理第一人称长期记忆与慢成长沉淀" },
    ];

    const secretKeys = Object.keys(state.secrets);

    root.innerHTML = `
      ${datalistHtml}
      <div class="stack">
        <div class="card tint">
          <div class="card-head">
            <h2>一键模型档位预设</h2>
            <span class="badge accent">当前档位：${esc(models.preset)}</span>
          </div>
          <div class="row-gap wrap">
            <select id="m-preset-prov" class="input compact">
              ${Object.entries(state.providerTemplates).map(([k, v]) => `<option value="${esc(k)}">${esc(v.label)}</option>`).join("")}
            </select>
            <label class="check-inline"><input type="checkbox" id="m-preset-local" ${slots.embedding?.backend === "local_llama_swap" ? "checked" : ""} /> 使用本地 CPU 零显存检索 (llama-swap)</label>
            <button class="btn" data-apply-preset="single_key_minimal" type="button">单 Key 极简档</button>
            <button class="btn primary" data-apply-preset="multi_slot_flagship" type="button">多模型旗舰路由档</button>
            <button class="btn" data-apply-preset="budget_saver" type="button">省钱轻量档</button>
          </div>
        </div>

        <div class="models-grid">
          <!-- 左侧：API Key 保险箱与服务商管理 -->
          <div class="stack">
            <div class="card">
              <div class="card-head">
                <h2>API Key 保险箱（只写不回显 · 永不进 Git）</h2>
                <span class="badge ok">userdata/secrets/secrets.env</span>
              </div>
              <div class="list">
                ${secretKeys.map((sk) => {
                  const info = state.secrets[sk];
                  return `
                    <div class="secret-row">
                      <div class="secret-row-head">
                        <span class="mono"><strong>${esc(sk)}</strong></span>
                        <span class="badge ${info.configured ? "ok" : ""}">${info.configured ? `${esc(info.masked)} (${info.length} 字符)` : "尚未配置"}</span>
                      </div>
                      <div class="secret-row-ctrl">
                        <input type="password" class="input compact flex1" data-secret-input="${esc(sk)}" placeholder="粘贴新密钥（留空点写入可清空）" />
                        <button class="btn sm primary" data-secret-save="${esc(sk)}" type="button">写入</button>
                      </div>
                    </div>
                  `;
                }).join("")}
              </div>
            </div>

            <div class="card">
              <div class="card-head">
                <h2>OpenAI 兼容服务商端点 &amp; 一键测连通</h2>
                <button class="btn sm" id="btn-add-provider" type="button">+ 新增自定义服务商</button>
              </div>
              <div class="stack">
                ${provKeys.map((pk) => {
                  const pv = providers[pk];
                  const sec = state.secrets[pv.api_key_env] || {};
                  return `
                    <div class="list-row" style="flex-direction:column;align-items:stretch;gap:8px" data-prov-card="${esc(pk)}">
                      <div class="row-gap wrap" style="justify-content:space-between">
                        <div class="row-gap wrap"><strong>${esc(pv.label)}</strong> <span class="badge accent">${esc(pk)}</span></div>
                        <div class="row-gap wrap">
                          <span class="badge ${sec.configured ? "ok" : "warn"}">${sec.configured ? esc(sec.masked) : `缺 ${esc(pv.api_key_env)}`}</span>
                          <button class="btn sm primary" data-test-prov="${esc(pk)}" type="button">测连通 / 拉模型</button>
                        </div>
                      </div>
                      <div class="grid-2">
                        <label class="field-lbl">Base URL<input class="input mono" data-prov-url="${esc(pk)}" value="${esc(pv.base_url)}" /></label>
                        <label class="field-lbl">关联密钥槽<input class="input mono" data-prov-env="${esc(pk)}" value="${esc(pv.api_key_env)}" /></label>
                      </div>
                      <div class="muted mono" id="prov-probe-${esc(pk)}"></div>
                    </div>
                  `;
                }).join("")}
              </div>
              <div style="margin-top:10px;text-align:right">
                <button class="btn primary sm" id="btn-save-providers" type="button">保存服务商端点</button>
              </div>
            </div>
          </div>

          <!-- 右侧：7 大能力槽位可视化选择器 -->
          <div class="card">
            <div class="card-head">
              <h2>7 大能力槽位模型选择器</h2>
              <button class="btn primary sm" id="btn-save-slots" type="button">保存全部模型槽位</button>
            </div>
            <div class="stack">
              ${SLOT_META.map((sm) => {
                const sl = slots[sm.id] || {};
                return `
                  <div class="list-row" style="flex-direction:column;align-items:stretch;gap:8px" data-slot-card="${sm.id}">
                    <div class="row-gap" style="justify-content:space-between">
                      <div><strong>${esc(sm.title)}</strong><div class="muted">${esc(sm.desc)}</div></div>
                      <label class="toggle-wrap">
                        <input type="checkbox" class="toggle-switch" data-slot-think="${sm.id}" ${sl.enable_thinking ? "checked" : ""} />
                        <span class="mono">思考</span>
                      </label>
                    </div>
                    <div class="grid-2">
                      <label class="field-lbl">服务商
                        <select class="input" data-slot-prov="${sm.id}">
                          ${provKeys.map((pk) => `<option value="${esc(pk)}" ${sl.provider === pk ? "selected" : ""}>${esc(pk)} (${esc(providers[pk].label)})</option>`).join("")}
                        </select>
                      </label>
                      <label class="field-lbl">模型 ID（下拉选择或手填）
                        <input class="input mono" list="dfy-model-suggestions" data-slot-model="${sm.id}" value="${esc(sl.model || "")}" />
                      </label>
                    </div>
                    <div class="grid-3">
                      <label class="field-lbl"><span class="nowrap">Temperature (<span data-temp-val="${sm.id}">${sl.temperature ?? 0.7}</span>)</span>
                        <input type="range" min="0" max="1.6" step="0.05" data-slot-temp="${sm.id}" value="${sl.temperature ?? 0.7}" />
                      </label>
                      <label class="field-lbl">Thinking Budget<input type="number" class="input mono" min="0" max="32768" data-slot-budget="${sm.id}" value="${sl.thinking_budget ?? 0}" /></label>
                      <label class="field-lbl">Max Tokens<input type="number" class="input mono" min="128" max="32768" data-slot-maxtok="${sm.id}" value="${sl.max_tokens ?? 2048}" /></label>
                    </div>
                    <label class="field-lbl">热备回退链（逗号分隔，如 dashscope/qwen4-max,deepseek/deepseek-chat）
                      <input class="input mono" data-slot-fb="${sm.id}" value="${esc((sl.fallbacks || []).join(", "))}" />
                    </label>
                  </div>
                `;
              }).join("")}

              <!-- Embedding & Reranker 槽位 -->
              <div class="list-row" style="flex-direction:column;align-items:stretch;gap:8px">
                <strong>向量检索 (embedding) &amp; 精排 (reranker)</strong>
                <div class="grid-2">
                  <label class="field-lbl">向量后端
                    <select class="input" id="emb-backend">
                      <option value="local_llama_swap" ${slots.embedding?.backend === "local_llama_swap" ? "selected" : ""}>本地 CPU 零显存 (llama-swap :11434)</option>
                      <option value="cloud_api" ${slots.embedding?.backend === "cloud_api" ? "selected" : ""}>云端 Embedding API（免下本地权重）</option>
                    </select>
                  </label>
                  <label class="field-lbl">模型名（本地或云端）
                    <input class="input mono" id="emb-model" value="${esc(slots.embedding?.backend === "local_llama_swap" ? slots.embedding?.local_model : slots.embedding?.model)}" />
                  </label>
                </div>
                <div class="row-gap wrap">
                  <label class="toggle-wrap">
                    <input type="checkbox" class="toggle-switch" id="rerank-enabled" ${slots.reranker?.enabled ? "checked" : ""} />
                    <span>启用本地 CPU Reranker 精排 (${esc(slots.reranker?.local_model || "bge-reranker-v2-m3")})</span>
                  </label>
                </div>
              </div>
            </div>
          </div>
        </div>
      </div>
    `;

    // Bindings
    root.querySelectorAll("[data-apply-preset]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        try {
          await api("/api/v1/config/preset", {
            method: "POST",
            body: JSON.stringify({
              preset_id: btn.dataset.applyPreset,
              base_provider: $("m-preset-prov").value,
              use_local_cpu_retrieval: $("m-preset-local").checked,
            }),
          });
          toast(`已切换档位：${btn.dataset.applyPreset}`);
          await loadBaseData();
          renderModels(root);
        } catch (e) { toast(e.message, true); }
      });
    });

    root.querySelectorAll("[data-secret-save]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const k = btn.dataset.secretSave;
        const inp = root.querySelector(`[data-secret-input="${k}"]`);
        try {
          await api("/api/v1/secrets", { method: "POST", body: JSON.stringify({ updates: { [k]: inp.value } }) });
          inp.value = "";
          toast(`密钥槽 ${k} 已安全写入`);
          await loadBaseData();
          renderModels(root);
        } catch (e) { toast(e.message, true); }
      });
    });

    root.querySelectorAll("[data-test-prov]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const pid = btn.dataset.testProv;
        const out = $(`prov-probe-${pid}`);
        out.textContent = "正在探测连通性与拉取远端模型列表…";
        try {
          const r = await api("/api/v1/models/test-provider", { method: "POST", body: JSON.stringify({ provider_id: pid }) });
          if (r.ok) {
            state.discoveredModels[pid] = r.models || [];
            out.textContent = `✓ 连通成功 (${r.latency_ms}ms) · 发现 ${r.model_count} 个模型（已注入右侧下拉补全）`;
            toast(`${pid} 连通成功，拉取 ${r.model_count} 个模型`);
            renderModels(root);
          } else {
            out.textContent = `✗ 失败：${r.error || r.status_code}`;
          }
        } catch (e) { out.textContent = `✗ ${e.message}`; }
      });
    });

    $("btn-add-provider").addEventListener("click", async () => {
      const pid = window.prompt("输入新服务商英文标识（例如 openrouter / myproxy）：");
      if (!pid || !/^[a-zA-Z0-9_-]+$/.test(pid)) return;
      const url = window.prompt("输入 OpenAI 兼容 Base URL：", "https://openrouter.ai/api/v1");
      if (!url) return;
      try {
        await api("/api/v1/config/patch", {
          method: "POST",
          body: JSON.stringify({
            patch: { models: { providers: { [pid]: { kind: "openai_compatible", label: pid, base_url: url.trim(), api_key_env: "DFY_CUSTOM_API_KEY", timeout_sec: 120 } } } },
            reason: `add-provider-${pid}`,
          }),
        });
        toast(`已新增服务商 ${pid}`);
        await loadBaseData();
        renderModels(root);
      } catch (e) { toast(e.message, true); }
    });

    $("btn-save-providers").addEventListener("click", async () => {
      const nextProvs = {};
      provKeys.forEach((pk) => {
        nextProvs[pk] = {
          ...providers[pk],
          base_url: root.querySelector(`[data-prov-url="${pk}"]`).value.trim(),
          api_key_env: root.querySelector(`[data-prov-env="${pk}"]`).value.trim(),
        };
      });
      try {
        await api("/api/v1/config/patch", { method: "POST", body: JSON.stringify({ patch: { models: { providers: nextProvs } }, reason: "edit-providers" }) });
        toast("服务商端点已保存并编译");
        await loadBaseData();
      } catch (e) { toast(e.message, true); }
    });

    root.querySelectorAll("[data-slot-temp]").forEach((rng) => {
      rng.addEventListener("input", () => {
        const lbl = root.querySelector(`[data-temp-val="${rng.dataset.slotTemp}"]`);
        if (lbl) lbl.textContent = rng.value;
      });
    });

    $("btn-save-slots").addEventListener("click", async () => {
      const nextSlots = {};
      SLOT_META.forEach((sm) => {
        const fbRaw = root.querySelector(`[data-slot-fb="${sm.id}"]`).value;
        nextSlots[sm.id] = {
          provider: root.querySelector(`[data-slot-prov="${sm.id}"]`).value,
          model: root.querySelector(`[data-slot-model="${sm.id}"]`).value.trim(),
          temperature: parseFloat(root.querySelector(`[data-slot-temp="${sm.id}"]`).value),
          enable_thinking: root.querySelector(`[data-slot-think="${sm.id}"]`).checked,
          thinking_budget: parseInt(root.querySelector(`[data-slot-budget="${sm.id}"]`).value || "0", 10),
          max_tokens: parseInt(root.querySelector(`[data-slot-maxtok="${sm.id}"]`).value || "2048", 10),
          fallbacks: fbRaw.split(/[,，]/).map((s) => s.trim()).filter(Boolean),
        };
      });
      const embBackend = $("emb-backend").value;
      const embModel = $("emb-model").value.trim();
      nextSlots.embedding = {
        ...slots.embedding,
        backend: embBackend,
        ...(embBackend === "local_llama_swap" ? { local_model: embModel } : { model: embModel }),
      };
      nextSlots.reranker = { ...slots.reranker, enabled: $("rerank-enabled").checked };

      try {
        await api("/api/v1/config/patch", {
          method: "POST",
          body: JSON.stringify({ patch: { models: { preset: "custom", slots: nextSlots } }, reason: "edit-model-slots" }),
        });
        toast("全部 7 个模型槽位已保存并同步");
        await loadBaseData();
      } catch (e) { toast(e.message, true); }
    });
  }

  // ==================== 03 情绪与成长（含鱼心 69 项完整配置） ====================
  async function renderHeart(root) {
    const sub = state.subtab.heart || "live";
    root.innerHTML = `
      <div class="subtabs">
        <button class="subtab ${sub === "live" ? "active" : ""}" data-hsub="live" type="button">实时心绪、留白与待办</button>
        <button class="subtab ${sub === "growth" ? "active" : ""}" data-hsub="growth" type="button">慢成长五维档案与回滚</button>
        <button class="subtab ${sub === "config" ? "active" : ""}" data-hsub="config" type="button">鱼心全部 69 项精细配置</button>
        <button class="subtab ${sub === "sig" ? "active" : ""}" data-hsub="sig" type="button">个性签名配置 (5项)</button>
      </div>
      <div id="heart-body"></div>
    `;
    root.querySelectorAll("[data-hsub]").forEach((b) => {
      b.addEventListener("click", () => { state.subtab.heart = b.dataset.hsub; renderHeart(root); });
    });
    const body = $("heart-body");

    if (sub === "live") {
      const h = await api("/api/v1/heart");
      const DRIVE_LABELS = {
        attachment: "依恋", curiosity: "好奇", reflection: "反刍", duty: "责任",
        social: "社交", fatigue: "疲惫", intimacy: "亲密", stress: "压力", joy: "喜悦",
      };
      const drives = h.drives || {};
      const quietActive = h.quiet_until && h.quiet_until > Date.now() / 1000;

      body.innerHTML = `
        <div class="stack">
          <div class="card">
            <div class="card-head">
              <div>
                <h2>鱼心九维实时状态</h2>
                <span class="muted">档位：<strong>${esc(h.mode)}</strong> · 心境：<strong>${esc(h.mood)}</strong> · 责怪压：${Number(h.blame_pressure || 0).toFixed(1)} · 未回计数：${h.anti_spam_streak || 0}</span>
              </div>
              <div class="row-gap wrap">
                <button class="btn ok sm" data-hact="calm" type="button">一键安抚 (calm)</button>
                <button class="btn sm" data-hact="reset_anti_spam" type="button">解锁防打扰</button>
                ${quietActive
                  ? `<button class="btn warn sm" data-hact="clear_quiet" type="button">解除留白 (${esc(h.quiet_reason)})</button>`
                  : `<button class="btn sm" id="btn-set-quiet" type="button">手动开启留白</button>`}
              </div>
            </div>
            <div class="drive-grid">
              ${Object.entries(DRIVE_LABELS).map(([k, cn]) => {
                const v = Math.max(0, Math.min(100, Number(drives[k] ?? 50)));
                const cls = (k === "stress" || k === "fatigue") ? (v >= 70 ? "danger" : v >= 45 ? "warn" : "ok") : "";
                return `
                  <div class="drive-item">
                    <div class="drive-top"><span>${cn} <span class="mono muted">${k}</span></span><strong class="mono">${v.toFixed(1)}</strong></div>
                    <div class="bar-track"><div class="bar-fill ${cls}" style="width:${v}%"></div></div>
                  </div>
                `;
              }).join("")}
            </div>
          </div>

          <div class="grid-2">
            <div class="card">
              <div class="card-head">
                <h2>脑内待办 / 牵挂线程 (${(h.threads || []).length})</h2>
                <button class="btn sm primary" id="btn-add-thread" type="button">+ 新增牵挂</button>
              </div>
              <div class="list">
                ${(h.threads || []).length ? h.threads.map((t, i) => `
                  <div class="list-row">
                    <div><span class="badge accent">${esc(t.kind || t.type || "thread")}</span> ${esc(t.text || t.summary || JSON.stringify(t))}</div>
                    <button class="btn sm danger" data-del-thread="${i}" type="button">删除</button>
                  </div>
                `).join("") : `<div class="muted">当前无挂起待办线程</div>`}
              </div>
            </div>

            <div class="card">
              <div class="card-head">
                <h2>今日生活决策 &amp; 牵挂账本</h2>
                <span class="badge">牵挂权重 ${Number(h.yearning?.weight || 0).toFixed(2)}</span>
              </div>
              <pre class="code-box">${esc(JSON.stringify({ life_today: h.life, recent_thoughts: h.thoughts, recent_yearning: h.yearning?.recent_events }, null, 2))}</pre>
            </div>
          </div>
        </div>
      `;

      body.querySelectorAll("[data-hact]").forEach((btn) => {
        btn.addEventListener("click", async () => {
          try {
            await api("/api/v1/heart/action", { method: "POST", body: JSON.stringify({ action: btn.dataset.hact }) });
            toast(`已执行鱼心操作：${btn.dataset.hact}`);
            renderHeart(root);
          } catch (e) { toast(e.message, true); }
        });
      });
      body.querySelector("#btn-set-quiet")?.addEventListener("click", async () => {
        const mins = parseInt(window.prompt("留白分钟数（5-720）：", "90") || "0", 10);
        if (!mins) return;
        const reason = window.prompt("留白原因标签：", "专注学习") || "手动留白";
        await api("/api/v1/heart/action", { method: "POST", body: JSON.stringify({ action: "set_quiet", payload: { minutes: mins, reason } }) });
        toast(`已开启 ${mins} 分钟留白`);
        renderHeart(root);
      });
      body.querySelector("#btn-add-thread")?.addEventListener("click", async () => {
        const text = window.prompt("输入牵挂/约定内容：");
        if (!text) return;
        await api("/api/v1/heart/action", { method: "POST", body: JSON.stringify({ action: "add_thread", payload: { kind: "promise", text } }) });
        toast("已添加脑内待办");
        renderHeart(root);
      });
      body.querySelectorAll("[data-del-thread]").forEach((btn) => {
        btn.addEventListener("click", async () => {
          await api("/api/v1/heart/action", { method: "POST", body: JSON.stringify({ action: "delete_thread", payload: { index: parseInt(btn.dataset.delThread, 10) } }) });
          toast("已移除待办");
          renderHeart(root);
        });
      });
      return;
    }

    if (sub === "growth") {
      const g = await api("/api/v1/growth");
      const BUCKETS = {
        our_bond: "我和他的关系 (our_bond)",
        shared_lore: "我俩的默契 (shared_lore)",
        about_him: "我摸清的他 (about_him)",
        my_traits: "我自己长出来的变化 (my_traits)",
        milestones: "留在心里的节点 (milestones)",
      };
      const settled = g.settled || {};
      body.innerHTML = `
        <div class="grid-2">
          <div class="stack">
            ${Object.entries(BUCKETS).map(([bk, title]) => {
              const items = Array.isArray(settled[bk]) ? settled[bk] : [];
              return `
                <div class="card">
                  <div class="card-head"><h3>${title}</h3><span class="badge">${items.length} 条</span></div>
                  <div class="list">
                    ${items.length ? items.map((it, idx) => `
                      <div class="list-row">
                        <span class="flex1">${esc(typeof it === "string" ? it : (it.text || JSON.stringify(it)))}</span>
                        <button class="btn sm danger" data-gdel="${bk}:${idx}" type="button">删除</button>
                      </div>
                    `).join("") : `<div class="muted">暂无沉淀</div>`}
                  </div>
                </div>
              `;
            }).join("")}
          </div>
          <div class="card">
            <div class="card-head"><h2>成长历史快照与一键回滚</h2><span class="badge">${(g.history || []).length} 版</span></div>
            <div class="list">
              ${(g.history || []).length ? g.history.map((h) => `
                <div class="list-row">
                  <div><strong>${esc(h.reason)}</strong><div class="muted mono">${esc(h.ts)}</div></div>
                  <button class="btn sm" data-grb="${h.index}" type="button">回滚</button>
                </div>
              `).join("") : `<div class="muted">暂无历史快照</div>`}
            </div>
          </div>
        </div>
      `;
      body.querySelectorAll("[data-gdel]").forEach((btn) => {
        btn.addEventListener("click", async () => {
          const [bucket, idx] = btn.dataset.gdel.split(":");
          if (!window.confirm("确认删除该条慢成长？（删除前自动写入 history 快照）")) return;
          await api("/api/v1/growth/action", { method: "POST", body: JSON.stringify({ action: "delete_item", payload: { bucket, index: parseInt(idx, 10) } }) });
          toast("已删除慢成长条目");
          renderHeart(root);
        });
      });
      body.querySelectorAll("[data-grb]").forEach((btn) => {
        btn.addEventListener("click", async () => {
          if (!window.confirm("确认回滚慢成长到该历史版本？")) return;
          await api("/api/v1/growth/action", { method: "POST", body: JSON.stringify({ action: "rollback", payload: { index: parseInt(btn.dataset.grb, 10) } }) });
          toast("已回滚慢成长档案");
          renderHeart(root);
        });
      });
      return;
    }

    const targetPid = sub === "sig" ? "dafeiyu_signature" : "fish_heart";
    const schema = (state.pluginCatalog.plugins || []).find((p) => p.id === targetPid);
    if (schema) {
      window.DFYSchemaForm.mount(body, schema, { onSave: savePluginSchemaConfig, onError: (m) => toast(m, true) });
    }
  }

  function buildPageNumbers(current, totalPages) {
    if (totalPages <= 7) return Array.from({ length: totalPages }, (_, i) => i + 1);
    const pages = [1];
    const start = Math.max(2, current - 1);
    const end = Math.min(totalPages - 1, current + 1);
    if (start > 2) pages.push("…");
    for (let p = start; p <= end; p++) pages.push(p);
    if (end < totalPages - 1) pages.push("…");
    pages.push(totalPages);
    return pages;
  }

  function renderPagerHtml({ total, page, pageSize, itemCount, extraNote = "", sizeOptions = [20, 40, 60, 100], idPrefix = "pg" }) {
    const totalPages = Math.max(1, Math.ceil(total / pageSize));
    const safePage = Math.min(Math.max(1, page), totalPages);
    const from = total === 0 ? 0 : (safePage - 1) * pageSize + 1;
    const to = total === 0 ? 0 : Math.min(total, from + itemCount - 1);
    const nums = buildPageNumbers(safePage, totalPages);
    return `
      <div class="pager-bar" data-pager="${esc(idPrefix)}">
        <div class="pager-info">
          <span class="mono">第 ${from}–${to} 条 / 共 ${total} 条</span>
          <span class="muted"> · 第 <strong class="mono">${safePage}</strong> / ${totalPages} 页${extraNote ? ` · ${esc(extraNote)}` : ""}</span>
        </div>
        <div class="pager-controls">
          <select class="input compact pager-size" data-pg-size="${esc(idPrefix)}" aria-label="每页条数">
            ${sizeOptions.map((n) => `<option value="${n}" ${n === pageSize ? "selected" : ""}>${n} 条/页</option>`).join("")}
          </select>
          <button class="pager-btn" data-pg-go="1" ${safePage <= 1 ? "disabled" : ""} type="button">首页</button>
          <button class="pager-btn" data-pg-go="${safePage - 1}" ${safePage <= 1 ? "disabled" : ""} type="button">上一页</button>
          ${nums.map((n) => n === "…"
            ? `<span class="pager-ellipsis">…</span>`
            : `<button class="pager-btn ${n === safePage ? "active" : ""}" data-pg-go="${n}" type="button">${n}</button>`
          ).join("")}
          <button class="pager-btn" data-pg-go="${safePage + 1}" ${safePage >= totalPages ? "disabled" : ""} type="button">下一页</button>
          <button class="pager-btn" data-pg-go="${totalPages}" ${safePage >= totalPages ? "disabled" : ""} type="button">末页</button>
          <span class="pager-jump">
            <span>跳至</span>
            <input class="pager-jump-input" type="number" min="1" max="${totalPages}" value="${safePage}" data-pg-jump-in="${esc(idPrefix)}" aria-label="跳转页码" />
            <button class="pager-btn" data-pg-jump-btn="${esc(idPrefix)}" type="button">GO</button>
          </span>
        </div>
      </div>
    `;
  }

  function bindPagerEvents(container, { totalPages, onPage, onPageSize }) {
    container.querySelectorAll("[data-pg-go]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const target = parseInt(btn.dataset.pgGo, 10);
        if (Number.isFinite(target) && target >= 1 && target <= totalPages) onPage(target);
      });
    });
    container.querySelectorAll("[data-pg-size]").forEach((sel) => {
      sel.addEventListener("change", () => {
        const sz = parseInt(sel.value, 10);
        if (Number.isFinite(sz) && sz > 0) onPageSize(sz);
      });
    });
    container.querySelectorAll("[data-pg-jump-btn]").forEach((btn) => {
      const bar = btn.closest(".pager-bar");
      const inp = bar?.querySelector("[data-pg-jump-in]");
      const doJump = () => {
        const target = parseInt(inp?.value || "1", 10);
        if (Number.isFinite(target)) onPage(Math.min(Math.max(1, target), totalPages));
      };
      btn.addEventListener("click", doJump);
      inp?.addEventListener("keydown", (e) => { if (e.key === "Enter") doJump(); });
    });
  }

  // ==================== 04 记忆与资料（含记忆引擎 124 项完整配置） ====================
  async function renderMemory(root) {
    const sub = state.subtab.memory || "items";
    root.innerHTML = `
      <div class="subtabs">
        <button class="subtab ${sub === "items" ? "active" : ""}" data-msub="items" type="button">长期记忆库（搜索/编辑/删除）</button>
        <button class="subtab ${sub === "archive" ? "active" : ""}" data-msub="archive" type="button">永久聊天原文归档</button>
        <button class="subtab ${sub === "videos" ? "active" : ""}" data-msub="videos" type="button">视频宫格画廊</button>
        <button class="subtab ${sub === "config" ? "active" : ""}" data-msub="config" type="button">记忆引擎全部 124 项配置</button>
      </div>
      <div id="mem-body"></div>
    `;
    root.querySelectorAll("[data-msub]").forEach((b) => {
      b.addEventListener("click", () => { state.subtab.memory = b.dataset.msub; renderMemory(root); });
    });
    const body = $("mem-body");

    if (sub === "items") {
      const pg = state.memPager;
      body.innerHTML = `
        <div class="card" id="mem-card-wrap">
          <div class="card-head">
            <h2>长期记忆库 (livingmemory.db)</h2>
            <div class="row-gap">
              <input id="mem-q" class="input compact" style="width:260px" value="${esc(pg.q)}" placeholder="搜索记忆正文关键词…" />
              <button class="btn primary sm" id="mem-search-btn" type="button">搜索</button>
            </div>
          </div>
          <div id="mem-list" class="stack"></div>
        </div>
      `;
      async function loadMem(q = pg.q, page = pg.page, pageSize = pg.pageSize, scrollTop = false) {
        pg.q = q;
        pg.pageSize = pageSize;
        pg.page = Math.max(1, page);
        const offset = (pg.page - 1) * pg.pageSize;
        const res = await api(`/api/v1/memory/items?q=${encodeURIComponent(pg.q)}&limit=${pg.pageSize}&offset=${offset}`);
        const box = $("mem-list");
        if (!res.available) { box.innerHTML = `<div class="muted">尚未加载 livingmemory.db</div>`; return; }

        const totalPages = Math.max(1, Math.ceil((res.total || 0) / pg.pageSize));
        if (pg.page > totalPages && res.total > 0) {
          return loadMem(pg.q, totalPages, pg.pageSize, scrollTop);
        }

        const pagerTop = renderPagerHtml({
          total: res.total || 0,
          page: pg.page,
          pageSize: pg.pageSize,
          itemCount: (res.items || []).length,
          extraNote: "编辑/删除前自动留 SQLite 备份",
          sizeOptions: [20, 40, 60, 100],
          idPrefix: "mem-top",
        });
        const pagerBottom = (res.total || 0) > 0 ? renderPagerHtml({
          total: res.total || 0,
          page: pg.page,
          pageSize: pg.pageSize,
          itemCount: (res.items || []).length,
          sizeOptions: [20, 40, 60, 100],
          idPrefix: "mem-bot",
        }) : "";

        const cardsHtml = (res.items || []).length
          ? res.items.map((it) => `
            <div class="mem-card">
              <div class="row-gap" style="justify-content:space-between;flex-wrap:wrap">
                <div class="row-gap wrap">
                  <span class="badge accent mono">#${esc(it.id.slice(0, 12))}</span>
                  <span class="muted mono">${esc(it.created_at)}</span>
                  ${it.importance != null ? `<span class="badge ok">重要度 ${Number(it.importance).toFixed(2)}</span>` : ""}
                  ${it.sentiment ? `<span class="badge">${esc(it.sentiment)}</span>` : ""}
                  ${(it.topics || []).map((t) => `<span class="tag-chip">${esc(t)}</span>`).join("")}
                </div>
                <div class="row-gap">
                  <button class="btn sm" data-mem-edit="${esc(it.id)}" type="button">编辑</button>
                  <button class="btn sm danger" data-mem-del="${esc(it.id)}" type="button">删除</button>
                </div>
              </div>
              <div class="mem-text">${esc(it.text)}</div>
              ${(it.key_facts || []).length ? `<div class="muted">关键事实：${it.key_facts.map((k) => esc(k)).join(" ｜ ")}</div>` : ""}
            </div>
          `).join("")
          : `<div class="loading-sheet">未找到匹配的长期记忆</div>`;

        box.innerHTML = pagerTop + cardsHtml + pagerBottom;

        bindPagerEvents(box, {
          totalPages,
          onPage: (p) => loadMem(pg.q, p, pg.pageSize, true),
          onPageSize: (sz) => loadMem(pg.q, 1, sz, true),
        });

        box.querySelectorAll("[data-mem-edit]").forEach((btn) => {
          btn.addEventListener("click", () => {
            const item = res.items.find((x) => x.id === btn.dataset.memEdit);
            if (!item) return;
            openDrawer("MEMORY EDITOR", `编辑记忆 #${item.id.slice(0, 12)}`, `
              <label class="field-lbl">重要度 (0.0 – 1.0)<input id="ed-mem-imp" type="number" step="0.05" min="0" max="1" class="input mono" value="${item.importance ?? 0.6}" /></label>
              <label class="field-lbl">记忆正文<textarea id="ed-mem-txt" class="textarea" rows="12">${esc(item.text)}</textarea></label>
              <div class="row-gap" style="justify-content:flex-end">
                <button class="btn primary" id="ed-mem-save" type="button">保存修改（自动先备份库）</button>
              </div>
            `);
            $("ed-mem-save").addEventListener("click", async () => {
              await api(`/api/v1/memory/items/${encodeURIComponent(item.id)}`, {
                method: "PUT",
                body: JSON.stringify({ text: $("ed-mem-txt").value, importance: parseFloat($("ed-mem-imp").value) }),
              });
              closeDrawer();
              toast("记忆已更新并留存备份");
              loadMem($("mem-q").value, pg.page, pg.pageSize, false);
            });
          });
        });
        box.querySelectorAll("[data-mem-del]").forEach((btn) => {
          btn.addEventListener("click", async () => {
            if (!window.confirm("确认删除该条长期记忆？（删除前会自动创建 SQLite 备份）")) return;
            await api(`/api/v1/memory/items/${encodeURIComponent(btn.dataset.memDel)}`, { method: "DELETE" });
            toast("已删除该记忆");
            loadMem($("mem-q").value, pg.page, pg.pageSize, false);
          });
        });
        if (scrollTop) $("mem-card-wrap")?.scrollIntoView({ behavior: "smooth", block: "start" });
      }
      $("mem-search-btn").addEventListener("click", () => loadMem($("mem-q").value, 1, pg.pageSize, false));
      $("mem-q").addEventListener("keydown", (e) => { if (e.key === "Enter") loadMem($("mem-q").value, 1, pg.pageSize, false); });
      await loadMem(pg.q, pg.page, pg.pageSize, false);
      return;
    }

    if (sub === "archive") {
      const apg = state.archPager;
      body.innerHTML = `
        <div class="card" id="arch-card-wrap">
          <div class="card-head">
            <h2>永久聊天原文归档 (chat_archive.db)</h2>
            <div class="row-gap">
              <input id="arch-q" class="input compact" style="width:260px" value="${esc(apg.q)}" placeholder="检索历史聊天原话…" />
              <button class="btn primary sm" id="arch-btn" type="button">检索</button>
            </div>
          </div>
          <div id="arch-list" class="stack"></div>
        </div>
      `;
      async function loadArch(q = apg.q, page = apg.page, pageSize = apg.pageSize, scrollTop = false) {
        apg.q = q;
        apg.pageSize = pageSize;
        apg.page = Math.max(1, page);
        const offset = (apg.page - 1) * apg.pageSize;
        const res = await api(`/api/v1/archive/messages?q=${encodeURIComponent(apg.q)}&limit=${apg.pageSize}&offset=${offset}`);
        const box = $("arch-list");
        if (!res.available) { box.innerHTML = `<div class="muted">暂无 chat_archive.db 归档库</div>`; return; }
        const totalPages = Math.max(1, Math.ceil((res.total || 0) / apg.pageSize));
        if (apg.page > totalPages && res.total > 0) {
          return loadArch(apg.q, totalPages, apg.pageSize, scrollTop);
        }
        const pagerTop = renderPagerHtml({
          total: res.total || 0,
          page: apg.page,
          pageSize: apg.pageSize,
          itemCount: (res.items || []).length,
          sizeOptions: [30, 50, 100, 200],
          idPrefix: "arch-top",
        });
        const pagerBottom = (res.total || 0) > 0 ? renderPagerHtml({
          total: res.total || 0,
          page: apg.page,
          pageSize: apg.pageSize,
          itemCount: (res.items || []).length,
          sizeOptions: [30, 50, 100, 200],
          idPrefix: "arch-bot",
        }) : "";
        const rowsHtml = (res.items || []).length
          ? `<div class="list">${res.items.map((m) => `
              <div class="list-row">
                <div class="flex1"><span class="badge">${esc(m.role)}</span> <span class="mono muted">${esc(m.ts)}</span><div style="margin-top:3px">${esc(m.text)}</div></div>
              </div>`).join("")}</div>`
          : `<div class="loading-sheet">未找到匹配的历史原文</div>`;
        box.innerHTML = pagerTop + rowsHtml + pagerBottom;
        bindPagerEvents(box, {
          totalPages,
          onPage: (p) => loadArch(apg.q, p, apg.pageSize, true),
          onPageSize: (sz) => loadArch(apg.q, 1, sz, true),
        });
        if (scrollTop) $("arch-card-wrap")?.scrollIntoView({ behavior: "smooth", block: "start" });
      }
      $("arch-btn").addEventListener("click", () => loadArch($("arch-q").value, 1, apg.pageSize, false));
      $("arch-q").addEventListener("keydown", (e) => { if (e.key === "Enter") loadArch($("arch-q").value, 1, apg.pageSize, false); });
      await loadArch(apg.q, apg.page, apg.pageSize, false);
      return;
    }

    if (sub === "videos") {
      const vres = await api("/api/v1/videos");
      if (!vres.available || !vres.items.length) {
        body.innerHTML = `<div class="card"><div class="muted">未发现已归档视频作品（可在「05 全生态配置 → hub」配置只读视频库路径）</div></div>`;
        return;
      }
      body.innerHTML = `
        <div class="card">
          <div class="card-head"><h2>视频宫格作品库</h2><span class="badge">${vres.total} 条作品</span></div>
          <div class="video-grid">
            ${vres.items.map((v, i) => `
              <div class="video-card" data-vid-idx="${i}">
                ${v.cover ? `<img class="video-cover" loading="lazy" src="/api/v1/videos/${encodeURIComponent(v.id)}/asset/${v.cover}" alt="${esc(v.title)}" />` : `<div class="video-cover"></div>`}
                <div class="video-meta">
                  <strong>${esc(v.title)}</strong>
                  <div class="muted mono">${esc([v.author, `${v.sheets.length} 张宫格`].filter(Boolean).join(" · "))}</div>
                </div>
              </div>
            `).join("")}
          </div>
        </div>
      `;
      body.querySelectorAll("[data-vid-idx]").forEach((el) => {
        el.addEventListener("click", () => {
          const v = vres.items[parseInt(el.dataset.vidIdx, 10)];
          openDrawer("VIDEO MOSAICS", v.title, `
            <div class="muted">${esc(v.summary || "无摘要")}</div>
            ${v.sheets.map((s) => `<img style="width:100%;border:1px solid var(--rule);border-radius:3px" src="/api/v1/videos/${encodeURIComponent(v.id)}/asset/${s}" />`).join("")}
          `);
        });
      });
      return;
    }

    const lmSchema = (state.pluginCatalog.plugins || []).find((p) => p.id === "livingmemory");
    if (lmSchema) {
      window.DFYSchemaForm.mount(body, lmSchema, { onSave: savePluginSchemaConfig, onError: (m) => toast(m, true) });
    }
  }

  // ==================== 05 全生态配置中心（361+ 参数秒搜 + 人设 + 语音 + 小抄 + 快照） ====================
  async function renderStudio(root) {
    const cur = state.subtab.studio || "persona";
    const plugins = state.pluginCatalog?.plugins || [];
    const navItems = [
      { id: "persona", label: "角色人设与风格覆写", count: "2 份" },
      { id: "identity_proto", label: "身份、QQ 协议与语音", count: "核心" },
      { id: "playbooks", label: "视觉控屏软件小抄", count: "JSON" },
      { id: "snapshots", label: "配置快照与一键回滚", count: "回滚" },
      ...plugins.map((p) => ({ id: `plugin:${p.id}`, label: p.title, count: `${p.leaf_count} 项` })),
    ];

    root.innerHTML = `
      <div class="stack">
        <div class="card tint">
          <div class="row-gap wrap">
            <input id="studio-global-search" class="input flex1" value="${esc(state.studioFilter)}" placeholder="全局秒搜 ${state.pluginCatalog?.total_knobs || 391} 项全生态参数（例如：冷却、连发、宫格、卸载、控屏、思考、防打扰、recall、sleep）…" />
            <button class="btn sm" id="studio-clear-search" type="button">清空搜索</button>
            <button class="btn sm" id="studio-export" type="button">导出脱敏配置</button>
          </div>
        </div>

        <div class="studio-layout">
          <div class="studio-nav">
            ${navItems.map((it) => `
              <button class="studio-nav-btn ${cur === it.id ? "active" : ""}" data-snav="${esc(it.id)}" type="button">
                <span>${esc(it.label)}</span>
                <span class="badge">${esc(it.count)}</span>
              </button>
            `).join("")}
          </div>
          <div id="studio-pane" class="card"></div>
        </div>
      </div>
    `;

    $("studio-export").addEventListener("click", exportSharePack);
    $("studio-clear-search").addEventListener("click", () => { state.studioFilter = ""; renderStudio(root); });
    $("studio-global-search").addEventListener("input", (e) => {
      state.studioFilter = e.target.value;
      if (state.studioFilter.trim()) {
        renderGlobalSearchResults($("studio-pane"), state.studioFilter.trim().toLowerCase());
      } else {
        renderStudioPane($("studio-pane"), state.subtab.studio);
      }
    });
    root.querySelectorAll("[data-snav]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.subtab.studio = btn.dataset.snav;
        state.studioFilter = "";
        renderStudio(root);
      });
    });

    if (state.studioFilter.trim()) {
      renderGlobalSearchResults($("studio-pane"), state.studioFilter.trim().toLowerCase());
    } else {
      await renderStudioPane($("studio-pane"), cur);
    }
  }

  function renderGlobalSearchResults(pane, q) {
    const plugins = state.pluginCatalog?.plugins || [];
    const matched = [];
    for (const pl of plugins) {
      const hits = [];
      const walk = (arr) => {
        for (const f of arr) {
          if (f.type === "object" && f.children) walk(f.children);
          else if (`${f.path} ${f.label} ${f.hint || ""}`.toLowerCase().includes(q)) hits.push(f);
        }
      };
      walk(pl.fields || []);
      if (hits.length) matched.push({ plugin: pl, hits });
    }
    if (!matched.length) {
      pane.innerHTML = `<div class="loading-sheet">全生态参数中未找到包含「${esc(q)}」的配置项</div>`;
      return;
    }
    pane.innerHTML = `
      <div class="card-head">
        <h2>跨模块搜索结果：「${esc(q)}」</h2>
        <span class="badge accent">命中 ${matched.reduce((a, b) => a + b.hits.length, 0)} 项（${matched.length} 个模块）</span>
      </div>
      <div class="stack">
        ${matched.map((m) => `
          <div class="list-row clickable" data-jump-plugin="${esc(m.plugin.id)}">
            <div class="flex1">
              <strong>${esc(m.plugin.title)}</strong> <span class="badge">${esc(m.plugin.id)}</span>
              <div class="muted">${m.hits.slice(0, 6).map((h) => `${esc(h.label)} (${esc(h.path)})`).join(" · ")}${m.hits.length > 6 ? ` 等 ${m.hits.length} 项` : ""}</div>
            </div>
            <button class="btn sm primary" type="button">定位并编辑 →</button>
          </div>
        `).join("")}
      </div>
    `;
    pane.querySelectorAll("[data-jump-plugin]").forEach((row) => {
      row.addEventListener("click", () => {
        state.subtab.studio = `plugin:${row.dataset.jumpPlugin}`;
        renderStudioPane(pane, state.subtab.studio, q);
      });
    });
  }

  async function renderStudioPane(pane, cur, filterQ = "") {
    if (cur === "persona") {
      const [p, s] = await Promise.all([api("/api/v1/prompts/persona"), api("/api/v1/prompts/style_overrides")]);
      pane.innerHTML = `
        <div class="stack">
          <div class="card-head">
            <h2>主角色人设（userdata/prompts/persona.md · 仅本机私有）</h2>
            <div class="row-gap">
              <span class="badge" id="st-p-cnt">${(p.content || "").length} 字</span>
              <button class="btn primary sm" id="st-save-persona" type="button">保存并同步</button>
            </div>
          </div>
          <textarea id="st-persona" class="textarea" rows="15">${esc(p.content || "")}</textarea>
          <div class="card-head" style="margin-top:8px">
            <h2>风格与称呼覆写（style_overrides.yaml）</h2>
            <button class="btn primary sm" id="st-save-style" type="button">保存并同步</button>
          </div>
          <textarea id="st-style" class="textarea" rows="7">${esc(s.content || "")}</textarea>
        </div>
      `;
      $("st-persona").addEventListener("input", () => { $("st-p-cnt").textContent = `${$("st-persona").value.length} 字`; });
      $("st-save-persona").addEventListener("click", async () => {
        await api("/api/v1/prompts/persona", { method: "PUT", body: JSON.stringify({ content: $("st-persona").value, reason: "studio-persona" }) });
        toast("角色人设已保存留快照并同步到 data_v4.db");
      });
      $("st-save-style").addEventListener("click", async () => {
        try {
          await api("/api/v1/prompts/style_overrides", { method: "PUT", body: JSON.stringify({ content: $("st-style").value, reason: "studio-style" }) });
          toast("风格覆写已保存并同步");
        } catch (e) { toast(e.message, true); }
      });
      return;
    }

    if (cur === "identity_proto") {
      const cfg = state.config;
      const voices = (await api("/api/v1/voices")).voices || ["default"];
      pane.innerHTML = `
        <div class="form-stack">
          <div class="card-head">
            <h2>核心身份、QQ 协议、语音与路径配置</h2>
            <div class="row-gap">
              <button class="btn sm" id="ip-preview-diff" type="button">预览 YAML Diff</button>
              <button class="btn primary sm" id="ip-save" type="button">保存并热同步</button>
            </div>
          </div>
          <div class="grid-3">
            <label class="field-lbl">机器人 QQ<input id="ip-bot-qq" class="input mono" value="${esc(cfg.identity.bot_qq)}" /></label>
            <label class="field-lbl">主人 QQ（逗号分隔）<input id="ip-owners" class="input mono" value="${esc((cfg.identity.owner_qqs || []).join(", "))}" /></label>
            <label class="field-lbl">角色显示名<input id="ip-char-name" class="input" value="${esc(cfg.character.display_name)}" /></label>
          </div>
          <div class="grid-3">
            <label class="field-lbl">QQ 协议模式
              <select id="ip-proto-mode" class="input">
                <option value="managed_snowluma" ${cfg.protocol.mode === "managed_snowluma" ? "selected" : ""}>内置 SnowLuma 托管</option>
                <option value="external_onebot" ${cfg.protocol.mode === "external_onebot" ? "selected" : ""}>外部 OneBot v11 (NapCat/LLOneBot)</option>
              </select>
            </label>
            <label class="field-lbl">连发合并窗口（秒）<input id="ip-burst-win" type="number" step="0.5" class="input mono" value="${cfg.character.burst_merge_window_sec}" /></label>
            <label class="field-lbl">最大拆分气泡数<input id="ip-max-bub" type="number" class="input mono" value="${cfg.character.max_reply_bubbles}" /></label>
          </div>
          <div class="grid-3">
            <label class="field-lbl">语音引擎模式
              <select id="ip-voice-mode" class="input">
                <option value="disabled" ${cfg.voice.mode === "disabled" ? "selected" : ""}>关闭语音（纯文字）</option>
                <option value="local_breeze" ${cfg.voice.mode === "local_breeze" ? "selected" : ""}>本地 Breeze TTS 2（按需卸卡）</option>
                <option value="cloud_openai_tts" ${cfg.voice.mode === "cloud_openai_tts" ? "selected" : ""}>云端 OpenAI 兼容 TTS</option>
              </select>
            </label>
            <label class="field-lbl">Breeze 参考音色（扫描 userdata/voices）
              <select id="ip-voice-name" class="input">
                ${voices.map((v) => `<option value="${esc(v)}" ${cfg.voice.breeze_voice_name === v ? "selected" : ""}>${esc(v)}</option>`).join("")}
              </select>
            </label>
            <label class="field-lbl">Breeze 空闲卸载回 0MB 秒数<input id="ip-idle-sec" type="number" step="1" class="input mono" value="${cfg.voice.breeze_idle_unload_sec}" /></label>
          </div>
          <div class="grid-2">
            <label class="field-lbl">允许的语音标签（空格或逗号分隔）<input id="ip-voice-tags" class="input mono" value="${esc((cfg.voice.voice_tags || []).join(" "))}" /></label>
            <label class="field-lbl">本地 CPU 检索 llama-server 线程数<input id="ip-llama-threads" type="number" min="1" max="32" class="input mono" value="${cfg.hub.llama_cpu_threads || 6}" /></label>
          </div>
          <div class="row-gap wrap">
            <label class="check-inline"><input type="checkbox" id="ip-asr" ${cfg.voice.asr_enabled ? "checked" : ""} /> 启用常驻 CPU SenseVoice ASR</label>
            <label class="check-inline"><input type="checkbox" id="ip-strip-br" ${cfg.voice.strip_action_brackets ? "checked" : ""} /> 语音剥离括号动作</label>
            <label class="check-inline"><input type="checkbox" id="ip-replay" ${cfg.protocol.replay_missed_on_restart ? "checked" : ""} /> 重启自动补发漏消息</label>
          </div>
        </div>
      `;
      const buildPatch = () => ({
        identity: { bot_qq: $("ip-bot-qq").value.trim(), owner_qqs: $("ip-owners").value.split(/[,，\s]+/).filter(Boolean) },
        character: { display_name: $("ip-char-name").value.trim(), burst_merge_window_sec: parseFloat($("ip-burst-win").value), max_reply_bubbles: parseInt($("ip-max-bub").value, 10) },
        protocol: { mode: $("ip-proto-mode").value, replay_missed_on_restart: $("ip-replay").checked },
        voice: {
          mode: $("ip-voice-mode").value,
          breeze_voice_name: $("ip-voice-name").value,
          breeze_idle_unload_sec: parseFloat($("ip-idle-sec").value),
          voice_tags: $("ip-voice-tags").value.split(/[\s,，]+/).filter(Boolean),
          asr_enabled: $("ip-asr").checked,
          strip_action_brackets: $("ip-strip-br").checked,
        },
        hub: { llama_cpu_threads: parseInt($("ip-llama-threads").value || "6", 10) },
      });
      $("ip-preview-diff").addEventListener("click", async () => {
        const res = await api("/api/v1/config/preview", { method: "POST", body: JSON.stringify({ patch: buildPatch() }) });
        openDrawer("YAML DIFF PREVIEW", "即将变更的配置差异", `<pre class="code-box">${esc(res.diff || "(无变动)")}</pre>`);
      });
      $("ip-save").addEventListener("click", async () => {
        await api("/api/v1/config/patch", { method: "POST", body: JSON.stringify({ patch: buildPatch(), reason: "edit-core-settings" }) });
        toast("核心配置已保存并同步");
        await loadBaseData();
      });
      return;
    }

    if (cur === "playbooks") {
      const pb = await api("/api/v1/playbooks");
      pane.innerHTML = `
        <div class="stack">
          <div class="card-head">
            <h2>视觉控屏常用软件操作小抄 (ui_playbooks.json)</h2>
            <button class="btn primary sm" id="pb-save" type="button">保存小抄</button>
          </div>
          <textarea id="pb-json" class="textarea" rows="18" spellcheck="false">${esc(JSON.stringify(pb.playbooks || {}, null, 2))}</textarea>
        </div>
      `;
      $("pb-save").addEventListener("click", async () => {
        try {
          const parsed = JSON.parse($("pb-json").value);
          await api("/api/v1/playbooks", { method: "PUT", body: JSON.stringify({ playbooks: parsed }) });
          toast("软件操作小抄已保存");
        } catch (e) { toast(e.message, true); }
      });
      return;
    }

    if (cur === "snapshots") {
      const snaps = (await api("/api/v1/config/snapshots")).snapshots || [];
      pane.innerHTML = `
        <div class="stack">
          <div class="card-head"><h2>配置与提示词自动快照 (${snaps.length})</h2><span class="muted">每次保存自动留档，回滚前会先存安全点</span></div>
          <div class="list">
            ${snaps.length ? snaps.map((sn) => `
              <div class="list-row">
                <div><strong>${esc(sn.reason)}</strong><div class="muted mono">${esc(sn.id)} · ${(sn.files || []).join(", ")}</div></div>
                <button class="btn sm" data-rb-snap="${esc(sn.id)}" type="button">回滚至此版本</button>
              </div>
            `).join("") : `<div class="muted">尚无配置快照</div>`}
          </div>
        </div>
      `;
      pane.querySelectorAll("[data-rb-snap]").forEach((btn) => {
        btn.addEventListener("click", async () => {
          if (!window.confirm(`确认回滚到快照 ${btn.dataset.rbSnap}？`)) return;
          await api(`/api/v1/config/snapshots/${encodeURIComponent(btn.dataset.rbSnap)}/rollback`, { method: "POST" });
          toast("配置已回滚并重新编译");
          await loadBaseData();
          renderStudioPane(pane, "snapshots");
        });
      });
      return;
    }

    if (cur.startsWith("plugin:")) {
      const pid = cur.slice(7);
      const schema = (state.pluginCatalog.plugins || []).find((p) => p.id === pid);
      if (schema) {
        window.DFYSchemaForm.mount(pane, schema, {
          filter: filterQ,
          onSave: savePluginSchemaConfig,
          onError: (m) => toast(m, true),
        });
      }
    }
  }

  // ==================== 06 实验室与轨迹 ====================
  async function openTraceDrawer(traceId) {
    try {
      const tr = await api(`/api/v1/lab/traces/${encodeURIComponent(traceId)}`);
      openDrawer("TURN INSPECTOR", `轮次透视 · ${traceId}`, `<pre class="code-box" style="max-height:none">${esc(JSON.stringify(tr, null, 2))}</pre>`);
    } catch (e) { toast(e.message, true); }
  }

  async function renderLab(root) {
    const sub = state.subtab.lab || "sandbox";
    root.innerHTML = `
      <div class="subtabs">
        <button class="subtab ${sub === "sandbox" ? "active" : ""}" data-lsub="sandbox" type="button">无污染沙盒对话</button>
        <button class="subtab ${sub === "traces" ? "active" : ""}" data-lsub="traces" type="button">对话轨迹瀑布流</button>
        <button class="subtab ${sub === "probes" ? "active" : ""}" data-lsub="probes" type="button">6 大单能力探针</button>
        <button class="subtab ${sub === "logs" ? "active" : ""}" data-lsub="logs" type="button">实时日志与 Debug API</button>
      </div>
      <div id="lab-body"></div>
    `;
    root.querySelectorAll("[data-lsub]").forEach((b) => {
      b.addEventListener("click", () => { state.subtab.lab = b.dataset.lsub; renderLab(root); });
    });
    const body = $("lab-body");

    if (sub === "sandbox") {
      body.innerHTML = `
        <div class="card">
          <div class="card-head">
            <h2>无污染沙盒对话台（不发 QQ · 不写历史库 · 不污染鱼心与记忆）</h2>
            <span class="badge ok">ZERO POLLUTION</span>
          </div>
          <div class="row-gap wrap" style="margin-bottom:10px">
            <label class="check-inline"><input type="checkbox" id="sbx-dry" checked /> 零消耗干跑模式（取消勾选且已填 Key 时调用真模型）</label>
            <select id="sbx-mood" class="input compact">
              <option value="calm">平静 calm</option><option value="happy">开心 happy</option>
              <option value="tired">困倦 tired</option><option value="wronged">委屈 wronged</option><option value="angry">生气 angry</option>
            </select>
            <input id="sbx-hr" type="number" min="0" max="23" class="input compact" style="width:120px" placeholder="模拟小时(0-23)" />
          </div>
          <div class="row-gap" style="margin-bottom:10px">
            <input id="sbx-msg" class="input flex1" placeholder="输入测试消息（如：我先去吃晚饭了 / 帮我查一下今天天气）" />
            <button class="btn primary" id="sbx-send" type="button">发送沙盒测试</button>
          </div>
          <pre id="sbx-out" class="code-box">等待发送沙盒测试…</pre>
        </div>
      `;
      $("sbx-send").addEventListener("click", async () => {
        const message = $("sbx-msg").value.trim();
        if (!message) return;
        $("sbx-out").textContent = "运行沙盒管线中…";
        try {
          const hr = $("sbx-hr").value === "" ? null : parseInt($("sbx-hr").value, 10);
          const tr = await api("/api/v1/lab/simulate", {
            method: "POST",
            body: JSON.stringify({ message, dry_run: $("sbx-dry").checked, simulated_mood: $("sbx-mood").value, simulated_hour: hr }),
          });
          $("sbx-out").textContent = JSON.stringify(tr, null, 2);
          toast(`沙盒完成 (${tr.latency_ms}ms · polluted=${tr.polluted_live_state})`);
        } catch (e) { $("sbx-out").textContent = `错误：${e.message}`; }
      });
      return;
    }

    if (sub === "traces") {
      const data = await api("/api/v1/lab/traces?limit=50");
      body.innerHTML = `
        <div class="card">
          <div class="card-head"><h2>对话轨迹瀑布流（点击滑出右侧全链路透视抽屉）</h2><span class="badge">${(data.traces || []).length} 轮</span></div>
          <div class="list">
            ${(data.traces || []).length ? data.traces.map((t) => `
              <div class="list-row clickable" data-open-trace="${esc(t.id)}">
                <div class="flex1"><strong>[${esc(t.source)}] ${esc(t.input || "(空)")}</strong><div class="muted mono">${esc(formatTraceMeta(t, true))}</div></div>
                <span class="badge accent">${esc(t.voice_tag || "TEXT")}</span>
              </div>
            `).join("") : `<div class="muted">暂无轨迹</div>`}
          </div>
        </div>
      `;
      body.querySelectorAll("[data-open-trace]").forEach((el) => {
        el.addEventListener("click", () => openTraceDrawer(el.dataset.openTrace));
      });
      return;
    }

    if (sub === "probes") {
      body.innerHTML = `
        <div class="card">
          <div class="card-head"><h2>6 大单能力独立探针</h2><span class="muted">零副作用验证各模块</span></div>
          <div class="row-gap" style="margin-bottom:10px">
            <input id="prb-q" class="input flex1" placeholder="查询词或语音测试文（如：[轻笑]（递水）早点休息）" />
          </div>
          <div class="grid-3" style="margin-bottom:12px">
            <button class="btn" data-run-probe="web" type="button">Keenable 免费联网</button>
            <button class="btn" data-run-probe="vision" type="button">看图 / 动图分镜</button>
            <button class="btn" data-run-probe="tts" type="button">语音标签 &amp; 剥括号</button>
            <button class="btn" data-run-probe="asr" type="button">SenseVoice 状态</button>
            <button class="btn" data-run-probe="memory" type="button">只读记忆召回</button>
            <button class="btn" data-run-probe="screen_dryrun" type="button">视觉控屏只读干跑</button>
          </div>
          <pre id="prb-out" class="code-box">点击任意探针按钮查看结果…</pre>
        </div>
      `;
      body.querySelectorAll("[data-run-probe]").forEach((btn) => {
        btn.addEventListener("click", async () => {
          const cap = btn.dataset.runProbe;
          $("prb-out").textContent = `执行探针 ${cap} 中…`;
          const q = $("prb-q").value.trim();
          const payload = cap === "tts" ? { text: q || undefined } : { query: q || undefined };
          const res = await api(`/api/v1/lab/probe/${cap}`, { method: "POST", body: JSON.stringify({ payload }) });
          $("prb-out").textContent = JSON.stringify(res, null, 2);
        });
      });
      return;
    }

    const logData = await api("/api/v1/logs");
    const activePort = window.location.port || state.status?.active_port || state.config.hub.port;
    body.innerHTML = `
      <div class="grid-2">
        <div class="card">
          <div class="card-head">
            <h2>实时日志台</h2>
            <div class="row-gap">
              <select id="log-file-sel" class="input compact">
                ${(logData.files || []).map((f) => `<option value="${esc(f)}">${esc(f)}</option>`).join("")}
              </select>
              <input id="log-filter" class="input compact" style="width:120px" placeholder="过滤关键字" />
              <button class="btn sm primary" id="log-load-btn" type="button">读取</button>
            </div>
          </div>
          <pre id="log-box" class="code-box">选择日志文件后点击读取…</pre>
        </div>

        <div class="card">
          <div class="card-head">
            <h2>标准化本机 Debug API</h2>
            <a class="btn sm primary" href="/docs" target="_blank">打开 OpenAPI /docs ↗</a>
          </div>
          <div class="muted" style="margin-bottom:8px">Token 位置：<code class="mono">${esc(state.status.debug_token_path)}</code></div>
          <pre class="code-box"># 查全部 12 插件 391+ Schema 与当前值
curl -H "Authorization: Bearer &lt;token&gt;" http://127.0.0.1:${esc(String(activePort))}/api/v1/plugins/schemas

# 无污染沙盒对话测试
curl -X POST -H "Authorization: Bearer &lt;token&gt;" -H "Content-Type: application/json" \\
  -d '{"message":"晚安先睡了","dry_run":true}' \\
  http://127.0.0.1:${esc(String(activePort))}/api/v1/lab/simulate

# 一键备份到 Google Drive
curl -X POST -H "Authorization: Bearer &lt;token&gt;" -H "Content-Type: application/json" \\
  -d '{}' http://127.0.0.1:${esc(String(activePort))}/api/v1/backup/gdrive/run</pre>
        </div>
      </div>
    `;
    async function loadSelectedLog() {
      const f = $("log-file-sel")?.value;
      if (!f) return;
      try {
        const d = await api(`/api/v1/logs?file=${encodeURIComponent(f)}&q=${encodeURIComponent($("log-filter").value)}&lines=160`);
        $("log-box").textContent = (d.lines || []).join("\n") || "(空日志)";
      } catch (e) {
        $("log-box").textContent = `日志读取失败：${e.message}`;
      }
    }
    $("log-load-btn")?.addEventListener("click", loadSelectedLog);
    if ((logData.files || []).length) loadSelectedLog();
  }

  // ==================== 07 算力、账单、双桌宠、Google Drive 备份与运维 ====================
  async function renderOps(root) {
    const [gd, mods, petSt, autoSt] = await Promise.all([
      api("/api/v1/backup/gdrive/status"),
      api("/api/v1/modules"),
      api("/api/v1/pet/status").catch(() => ({ enabled: false, host_online: false, bridge_online: false, pets: {} })),
      api("/api/v1/autostart").catch(() => ({ supported: false, dafeiyu_box: { enabled: false }, qq: { enabled: false } })),
    ]);
    const doc = state.lastDoctor;
    const g = state.gpu?.gpu || {};
    const bill = state.billing || {};
    const cfgBackup = state.config.modules.backup || {};
    const petList = Object.values(petSt.pets || {});

    root.innerHTML = `
      <div class="stack">
        <!-- 一键备份到 Google Drive 专卡 -->
        <div class="card" style="border-left:4px solid var(--accent)">
          <div class="card-head">
            <div>
              <h2>一键备份到 Google Drive（云端安全镜像）</h2>
              <span class="muted">在线 SQLite 一致性快照（全部数据库 + 人设 + 鱼心状态 + 音色 + 配置），<strong>严格自动排除密钥目录</strong></span>
            </div>
            <span class="badge ${gd.detected ? "ok" : "warn"}">${gd.detected ? `已检测到挂载：${esc(gd.gdrive_root)}` : "未自动检测到 G 盘挂载"}</span>
          </div>
          <div class="grid-3" style="margin-bottom:10px">
            <label class="field-lbl">Google Drive 根目录（留空自动探测）<input id="gd-root" class="input mono" value="${esc(cfgBackup.gdrive_target_dir || gd.gdrive_root || "")}" placeholder="如 G:\\我的云端硬盘" /></label>
            <label class="field-lbl">备份子目录名<input id="gd-sub" class="input mono" value="${esc(cfgBackup.gdrive_subfolder || "DaFeiYu-Box-Backup")}" /></label>
            <div style="display:flex;align-items:flex-end;gap:8px">
              <button class="btn primary flex1" id="btn-gd-run" type="button">立即一键备份到 Google Drive</button>
              <button class="btn" id="btn-gd-save" type="button">保存路径</button>
            </div>
          </div>
          <div class="muted mono">${gd.last_backup?.backed_at ? `上次云盘备份：${esc(gd.last_backup.backed_at)} · ${gd.last_backup.files_count} 文件 / ${gd.last_backup.total_mb}MB · 目标 ${esc(gd.last_backup.snapshot_dir)}` : "尚未执行过 Google Drive 备份"}</div>
        </div>

        <div class="grid-2" style="align-items:start">
          <!-- 算力与显存 -->
          <div class="card">
            <div class="card-head">
              <h2>GPU 算力、llama-swap &amp; Breeze 显存管理</h2>
              <button class="btn sm" id="ops-unload" type="button">一键释放 Breeze 显存</button>
            </div>
            <div class="list">
              <div class="list-row">
                <span class="nowrap">本地 GPU</span>
                <strong class="mono" style="text-align:right">${g.available ? `${esc(g.name)} · ${Math.round(g.vram_used_mb)}/${Math.round(g.vram_total_mb)}MB · ${Math.round(g.temp_c)}°C` : "未检测到 NVIDIA GPU"}</strong>
              </div>
              <div class="list-row">
                <span class="nowrap">llama-swap (11434)</span>
                <div class="row-gap wrap" style="justify-content:flex-end">
                  ${(() => {
                    const lr = state.gpu?.llama_running || [];
                    if (!lr.length) return `<span class="badge">当前无驻留模型</span>`;
                    return lr.map((item) => {
                      const name = typeof item === "string" ? item : (item.model || item.name || "model");
                      const stTxt = typeof item === "object" && item.state ? ` · ${item.state}` : "";
                      const cls = typeof item === "object" && item.state === "ready" ? "ok" : "accent";
                      return `<span class="badge ${cls}">${esc(name)}${esc(stTxt)}</span>`;
                    }).join("");
                  })()}
                </div>
              </div>
              <div class="list-row">
                <span class="nowrap">语音代理 (8137) / Breeze</span>
                <div class="row-gap wrap" style="justify-content:flex-end">
                  ${(() => {
                    const vh = state.gpu?.voice_health || {};
                    const bst = vh.breeze_state || vh.state || "idle";
                    const cls = bst === "running" ? "accent" : (bst === "idle" || vh.ok ? "ok" : "warn");
                    const chips = [`<span class="badge ${cls}">breeze: ${esc(String(bst))}</span>`];
                    if (vh.vram_mb != null) chips.push(`<span class="badge">VRAM ${vh.vram_mb}MB</span>`);
                    if (vh.asr_ok != null) chips.push(`<span class="badge ${vh.asr_ok ? "ok" : "warn"}">ASR ${vh.asr_ok ? "OK" : "OFF"}</span>`);
                    return chips.join("");
                  })()}
                </div>
              </div>
            </div>
          </div>

          <!-- 余额快照 -->
          <div class="card">
            <div class="card-head">
              <h2>云端账户余额快照</h2>
              <div class="row-gap">
                <span class="badge accent">缓存命中 ${bill.usage?.cache_hit_pct || 0}%</span>
                <button class="btn sm primary" id="ops-refresh-bal" type="button">立即刷新余额</button>
              </div>
            </div>
            <div class="list">
              ${(() => {
                const bs = bill.balance_snapshot || {};
                const rows = [];
                if (bs.aliyun?.balance != null) {
                  const b = Number(bs.aliyun.balance).toFixed(2);
                  const face = bs.aliyun.face != null ? `<span class="badge">面额 ¥${bs.aliyun.face}</span>` : "";
                  const exp = bs.aliyun.nearestExpiry ? `<span class="badge">到期 ${esc(bs.aliyun.nearestExpiry.slice(0, 10))}</span>` : "";
                  rows.push(`<div class="list-row"><span class="nowrap">阿里云百炼代金券</span><div class="row-gap wrap" style="justify-content:flex-end"><strong class="mono nowrap">¥${b}</strong>${face}${exp}</div></div>`);
                }
                if (bs.ds?.total != null) {
                  rows.push(`<div class="list-row"><span class="nowrap">DeepSeek 账户余额</span><strong class="mono nowrap">¥${esc(String(bs.ds.total))} ${esc(bs.ds.currency || "")}</strong></div>`);
                }
                if (!rows.length && Object.keys(bs).length) {
                  rows.push(`<div class="list-row"><span class="nowrap">余额快照</span><span class="mono">${esc(JSON.stringify(bs))}</span></div>`);
                }
                if (bs.at) {
                  rows.push(`<div class="list-row"><span class="nowrap">快照时间</span><span class="muted mono nowrap">${esc(bs.at.replace("T", " ").slice(0, 19))}</span></div>`);
                }
                return rows.join("") || `<div class="muted">暂无余额快照，点击右上角立即刷新</div>`;
              })()}
            </div>
          </div>
        </div>

        <!-- 分阶段 / 分模型 Token 账本（全宽多列卡片，完整展示不截断） -->
        <div class="card">
          <div class="card-head">
            <div>
              <h2>分阶段 / 分模型 Token 账本</h2>
              <span class="muted">最近 ${(bill.usage?.total_calls || 0).toLocaleString()} 次模型调用汇总 · Prompt 缓存命中 ${bill.usage?.cache_hit_pct || 0}%</span>
            </div>
            <div class="row-gap wrap">
              <span class="badge">in ${(bill.usage?.input_tokens || 0).toLocaleString()}</span>
              <span class="badge accent">cache ${(bill.usage?.cached_tokens || 0).toLocaleString()}</span>
              <span class="badge">out ${(bill.usage?.output_tokens || 0).toLocaleString()}</span>
            </div>
          </div>
          <div class="ledger-grid">
            ${Object.entries(bill.usage?.by_model || {}).map(([m, u]) => `
              <div class="ledger-item">
                <div class="ledger-top">
                  <strong class="mono">${esc(m)}</strong>
                  <span class="badge">${u.calls.toLocaleString()} 次</span>
                </div>
                <div class="ledger-stats mono muted">
                  <span>in ${u.input_tokens.toLocaleString()}</span>
                  <span>cache ${u.cached_tokens.toLocaleString()}</span>
                  <span>out ${u.output_tokens.toLocaleString()}</span>
                </div>
              </div>
            `).join("") || `<div class="muted">暂无模型账本记录</div>`}
          </div>
        </div>

        <!-- 开机自启管理（零 UAC · 无需计划任务） -->
        <div class="card">
          <div class="card-head">
            <div>
              <h2>Windows 开机自启管理（零 UAC · 无需定时任务守护）</h2>
              <span class="muted">纯用户级启动项，随开机静默无黑窗拉起黑盒与 QQ，随时可在此一键开关</span>
            </div>
            <span class="badge ${autoSt.dafeiyu_box?.enabled ? "ok" : "warn"}">黑盒自启：${autoSt.dafeiyu_box?.enabled ? "已开启" : "未开启"}</span>
          </div>
          <div class="grid-2">
            <div class="list-row">
              <div class="flex1">
                <strong>DaFeiYu-Box 黑盒开机静默自启</strong>
                <div class="muted mono">${esc(autoSt.dafeiyu_box?.launcher_script || "start-hidden.vbs")}（无黑窗自动拉起 3091 与双桌宠）</div>
              </div>
              <label class="toggle-wrap">
                <input type="checkbox" class="toggle-switch" id="auto-toggle-box" ${autoSt.dafeiyu_box?.enabled ? "checked" : ""} ${autoSt.supported ? "" : "disabled"} />
                <span class="mono">${autoSt.dafeiyu_box?.enabled ? "ON" : "OFF"}</span>
              </label>
            </div>
            <div class="list-row">
              <div class="flex1">
                <strong>本机 QQ 客户端开机自启</strong>
                <div class="muted mono">${esc(autoSt.qq?.exe_path || autoSt.qq?.registered_cmd || "未检测到 QQ.exe")}</div>
              </div>
              <label class="toggle-wrap">
                <input type="checkbox" class="toggle-switch" id="auto-toggle-qq" ${autoSt.qq?.enabled ? "checked" : ""} ${autoSt.supported ? "" : "disabled"} />
                <span class="mono">${autoSt.qq?.enabled ? "ON" : "OFF"}</span>
              </label>
            </div>
          </div>
        </div>

        <!-- 桌面双桌宠与 8780 桥控制 -->
        <div class="card">
          <div class="card-head">
            <div>
              <h2>桌面双桌宠与托盘控制（右下角小女仆托盘直连 3091）</h2>
              <div class="row-gap wrap" style="margin-top:4px">
                <span class="badge ${petSt.host_online ? "ok" : "warn"}">桌宠宿主 :${petSt.host_port || 3093} ${petSt.host_online ? "ONLINE" : "OFFLINE"}</span>
                <span class="badge ${petSt.bridge_online ? "ok" : "warn"}">8780 对话桥 ${petSt.bridge_online ? "ONLINE" : "OFFLINE"}</span>
                ${petSt.tray_voice != null ? `<span class="badge ${petSt.tray_voice ? "ok" : "warn"}">全局语音：${petSt.tray_voice ? "开" : "关"}</span>` : ""}
              </div>
            </div>
            <div class="row-gap wrap">
              <button class="btn sm primary" id="pet-summon-all" type="button">全部召回主屏中心</button>
              <button class="btn sm" id="pet-sleep-all" type="button">全部睡觉</button>
              <button class="btn sm" id="pet-wake-all" type="button">全部叫醒</button>
              ${petSt.tray_voice != null ? `<button class="btn sm" id="pet-toggle-voice" data-next-voice="${!petSt.tray_voice}" type="button">${petSt.tray_voice ? "关闭语音回复" : "开启语音回复"}</button>` : ""}
              <button class="btn sm" id="pet-restart-svc" type="button">重启桌宠宿主</button>
            </div>
          </div>
          <div class="grid-2">
            ${petList.map((p) => {
              const pid = esc(p.id || "main");
              const isPct = (p.sizeMode || "percent") === "percent";
              return `
                <div class="list-row" style="flex-direction:column;align-items:stretch;gap:8px" data-pet-card="${pid}">
                  <div class="row-gap wrap" style="justify-content:space-between">
                    <div><strong>${esc(p.name || p.id)}</strong> <span class="badge accent mono">${pid}</span></div>
                    <div class="row-gap">
                      <button class="btn sm" data-pet-act="summon" data-pet-id="${pid}" type="button">召回</button>
                      <button class="btn sm" data-pet-act="sleep" data-pet-id="${pid}" type="button">睡觉</button>
                      <button class="btn sm" data-pet-act="wake" data-pet-id="${pid}" type="button">叫醒</button>
                    </div>
                  </div>
                  <div class="grid-2">
                    <label class="field-lbl">尺寸模式
                      <select class="input compact" data-pet-mode="${pid}">
                        <option value="percent" ${isPct ? "selected" : ""}>屏幕比例自适应 (%)</option>
                        <option value="fixed" ${!isPct ? "selected" : ""}>固定像素 (px)</option>
                      </select>
                    </label>
                    <label class="field-lbl"><span class="nowrap">${isPct ? "高度占比" : "窗口像素"} (<span data-pet-val="${pid}">${isPct ? `${p.sizePercent ?? 17}%` : `${p.size ?? 320}px`}</span>)</span>
                      <input type="range" min="${isPct ? 8 : 160}" max="${isPct ? 40 : 640}" step="${isPct ? 1 : 10}" value="${isPct ? (p.sizePercent ?? 17) : (p.size ?? 320)}" data-pet-range="${pid}" />
                    </label>
                  </div>
                  <label class="check-inline">
                    <input type="checkbox" data-pet-dpi="${pid}" ${p.displayScaleComp !== false ? "checked" : ""} /> 高 DPI 多屏缩放补偿（移动跨屏不变形）
                  </label>
                </div>
              `;
            }).join("")}
          </div>
        </div>

        <!-- 模块化扩展包 -->
        <div class="card">
          <div class="card-head"><h2>模块化扩展包（Feature Packs）</h2><span class="muted">按需启停；高权限视觉控屏默认关闭需显式确认</span></div>
          <div class="grid-2">
            ${(mods.modules || []).map((m) => `
              <div class="list-row" style="flex-direction:column;align-items:stretch;gap:6px">
                <div class="row-gap" style="justify-content:space-between">
                  <strong>${esc(m.name)}</strong>
                  <span class="badge ${m.enabled ? "ok" : "warn"}">${m.enabled ? "已启用" : "未启用"}</span>
                </div>
                <div class="muted">${esc(m.description)}</div>
                <div class="row-gap" style="justify-content:space-between">
                  <span class="muted mono">${m.requires_gpu ? "需独显" : "零显卡"} · 约 ${m.estimated_size_mb}MB ${m.high_privilege ? "· ⚠️高权限" : ""}</span>
                  <button class="btn sm ${m.enabled ? "" : "primary"}" data-mod-toggle="${esc(m.id)}" data-next="${!m.enabled}" data-hp="${!!m.high_privilege}" type="button">${m.enabled ? "停用" : "启用"}</button>
                </div>
              </div>
            `).join("")}
          </div>
        </div>

        <!-- 8 项 Doctor 体检 -->
        <div class="card">
          <div class="card-head">
            <h2>8 项 Doctor 体检与安全重启</h2>
            <div class="row-gap">
              <button class="btn sm primary" id="ops-doc-run" type="button">重新体检</button>
              <button class="btn sm" id="ops-open-wiz" type="button">开箱向导</button>
            </div>
          </div>
          <div class="grid-2" id="ops-doc-grid">
            ${doc ? (doc.checks || []).map((c) => `
              <div class="list-row">
                <div><strong>${esc(c.name)}</strong><div class="muted">${esc(c.detail)}</div></div>
                <span class="badge ${c.status === "PASS" ? "ok" : (c.status === "FAIL" ? "fail" : "warn")}">${c.status}</span>
              </div>
            `).join("") : `<div class="muted">正在后台执行 8 项体检…</div>`}
          </div>
        </div>
      </div>
    `;

    $("btn-gd-run").addEventListener("click", () => triggerGDriveBackup($("gd-root").value.trim(), $("gd-sub").value.trim()));
    $("btn-gd-save").addEventListener("click", async () => {
      await api("/api/v1/config/patch", {
        method: "POST",
        body: JSON.stringify({ patch: { modules: { backup: { gdrive_target_dir: $("gd-root").value.trim(), gdrive_subfolder: $("gd-sub").value.trim() } } }, reason: "save-gdrive-path" }),
      });
      toast("Google Drive 备份路径已保存");
      await loadBaseData();
    });
    $("ops-unload").addEventListener("click", triggerUnloadVoice);
    $("ops-refresh-bal")?.addEventListener("click", triggerRefreshBalance);
    $("auto-toggle-box")?.addEventListener("change", async (e) => {
      const enabled = e.target.checked;
      try {
        await api("/api/v1/autostart", { method: "POST", body: JSON.stringify({ target: "dafeiyu_box", enabled }) });
        toast(`DaFeiYu-Box 开机静默自启已${enabled ? "开启" : "关闭"}`);
        renderOps(root);
      } catch (err) {
        toast(err.message, true);
        e.target.checked = !enabled;
      }
    });
    $("auto-toggle-qq")?.addEventListener("change", async (e) => {
      const enabled = e.target.checked;
      try {
        await api("/api/v1/autostart", { method: "POST", body: JSON.stringify({ target: "qq", enabled }) });
        toast(`本机 QQ 开机自启已${enabled ? "恢复开启" : "关闭"}`);
        renderOps(root);
      } catch (err) {
        toast(err.message, true);
        e.target.checked = !enabled;
      }
    });
    $("pet-summon-all")?.addEventListener("click", triggerPetSummonAll);
    $("pet-sleep-all")?.addEventListener("click", async () => {
      const r = await api("/api/v1/pet/control", { method: "POST", body: JSON.stringify({ target: "all", action: "sleep" }) });
      toast(r.ok ? "已令双桌宠去睡觉" : (r.error || "操作失败"), !r.ok);
    });
    $("pet-wake-all")?.addEventListener("click", async () => {
      const r = await api("/api/v1/pet/control", { method: "POST", body: JSON.stringify({ target: "all", action: "wake" }) });
      toast(r.ok ? "已叫醒双桌宠" : (r.error || "操作失败"), !r.ok);
    });
    $("pet-toggle-voice")?.addEventListener("click", async (e) => {
      const next = e.currentTarget.dataset.nextVoice === "true";
      const r = await api("/api/v1/pet/control", { method: "POST", body: JSON.stringify({ action: "set_voice", voice: next }) });
      toast(r.ok ? `语音回复已切为：${next ? "开" : "关"}` : (r.error || "切换失败"), !r.ok);
      renderOps(root);
    });
    $("pet-restart-svc")?.addEventListener("click", async () => {
      const r = await api("/api/v1/services/pet/restart", { method: "POST" });
      toast(r.ok ? "已发送桌宠宿主重启指令" : (r.detail || "重启失败"), !r.ok);
    });
    root.querySelectorAll("[data-pet-act]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const target = btn.dataset.petId;
        const action = btn.dataset.petAct;
        const body = action === "summon" ? { target, action, summonCenter: true } : { target, action };
        const r = await api("/api/v1/pet/control", { method: "POST", body: JSON.stringify(body) });
        toast(r.ok ? `桌宠 ${target} 执行 ${action} 成功` : (r.error || "执行失败"), !r.ok);
      });
    });
    const sendPetPref = async (pid) => {
      const mode = root.querySelector(`[data-pet-mode="${pid}"]`)?.value || "percent";
      const rng = root.querySelector(`[data-pet-range="${pid}"]`);
      const dpi = root.querySelector(`[data-pet-dpi="${pid}"]`)?.checked ?? true;
      const val = Number(rng?.value || (mode === "percent" ? 17 : 320));
      const patch = mode === "percent"
        ? { target: pid, action: "prefs", sizeMode: "percent", sizePercent: val, displayScaleComp: dpi }
        : { target: pid, action: "prefs", sizeMode: "fixed", size: val, displayScaleComp: dpi };
      const r = await api("/api/v1/pet/control", { method: "POST", body: JSON.stringify(patch) });
      if (!r.ok) toast(r.error || "保存桌宠参数失败", true);
    };
    root.querySelectorAll("[data-pet-mode]").forEach((sel) => {
      sel.addEventListener("change", async () => {
        await sendPetPref(sel.dataset.petMode);
        renderOps(root);
      });
    });
    root.querySelectorAll("[data-pet-range]").forEach((rng) => {
      rng.addEventListener("input", () => {
        const pid = rng.dataset.petRange;
        const mode = root.querySelector(`[data-pet-mode="${pid}"]`)?.value || "percent";
        const lbl = root.querySelector(`[data-pet-val="${pid}"]`);
        if (lbl) lbl.textContent = mode === "percent" ? `${rng.value}%` : `${rng.value}px`;
      });
      rng.addEventListener("change", () => sendPetPref(rng.dataset.petRange));
    });
    root.querySelectorAll("[data-pet-dpi]").forEach((chk) => {
      chk.addEventListener("change", () => sendPetPref(chk.dataset.petDpi));
    });
    $("ops-doc-run").addEventListener("click", runDoctorAndShow);
    if (!doc) {
      api("/api/v1/doctor", { method: "POST" }).then((d) => {
        state.lastDoctor = d;
        const grid = $("ops-doc-grid");
        if (grid && state.view === "ops") {
          grid.innerHTML = (d.checks || []).map((c) => `
            <div class="list-row">
              <div><strong>${esc(c.name)}</strong><div class="muted">${esc(c.detail)}</div></div>
              <span class="badge ${c.status === "PASS" ? "ok" : (c.status === "FAIL" ? "fail" : "warn")}">${c.status}</span>
            </div>
          `).join("");
        }
      }).catch(() => {});
    }
    $("ops-open-wiz").addEventListener("click", () => $("wizard-modal").classList.remove("hidden"));
    root.querySelectorAll("[data-mod-toggle]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const mid = btn.dataset.modToggle;
        const next = btn.dataset.next === "true";
        let hp = false;
        if (next && btn.dataset.hp === "true") {
          hp = window.confirm("高权限确认：开启电脑协同与视觉控屏将允许主人私聊触发桌面只读感知与视觉操作，确认继续？");
          if (!hp) return;
        }
        await api(`/api/v1/modules/${encodeURIComponent(mid)}/toggle`, { method: "POST", body: JSON.stringify({ enabled: next, confirm_high_privilege: hp }) });
        toast(`模块 ${mid} 已${next ? "启用" : "停用"}`);
        await loadBaseData();
        renderOps(root);
      });
    });
  }

  // ---------- View Router ----------
  async function renderCurrentView() {
    const root = $("view-root");
    const meta = VIEWS[state.view];
    $("folio-no").textContent = meta.no;
    $("page-title").textContent = meta.title;
    $("page-sub").textContent = meta.sub;
    document.querySelectorAll(".index-tab").forEach((b) => b.classList.toggle("active", b.dataset.view === state.view));
    root.innerHTML = `<div class="loading-sheet">正在加载 ${esc(meta.title)}…</div>`;

    try {
      if (state.view === "overview") await renderOverview(root);
      else if (state.view === "models") await renderModels(root);
      else if (state.view === "heart") await renderHeart(root);
      else if (state.view === "memory") await renderMemory(root);
      else if (state.view === "studio") await renderStudio(root);
      else if (state.view === "lab") await renderLab(root);
      else if (state.view === "ops") await renderOps(root);
    } catch (e) {
      root.innerHTML = `<div class="card"><strong style="color:var(--danger)">视图加载失败：</strong>${esc(e.message)}</div>`;
    }
  }

  async function switchView(v) {
    if (!VIEWS[v]) return;
    state.view = v;
    await renderCurrentView();
  }

  // ---------- Topbar, Wizard, Keyboard, SSE ----------
  document.querySelectorAll(".index-tab").forEach((btn) => btn.addEventListener("click", () => switchView(btn.dataset.view)));
  $("brand-home").addEventListener("click", () => switchView("overview"));
  $("pill-balance").addEventListener("click", () => switchView("ops"));
  $("pill-gpu").addEventListener("click", () => switchView("ops"));
  $("strip-unload-vram").addEventListener("click", triggerUnloadVoice);
  $("strip-gdrive-backup").addEventListener("click", () => triggerGDriveBackup());
  $("btn-global-refresh").addEventListener("click", async () => { await loadBaseData(); await renderCurrentView(); toast("已刷新最新数据"); });

  $("close-wizard-btn").addEventListener("click", () => {
    sessionStorage.setItem("dfy_wiz_dismissed", "1");
    $("wizard-modal").classList.add("hidden");
  });
  $("btn-finish-wizard").addEventListener("click", async () => {
    try {
      const owners = $("wiz-owner-qqs").value.split(/[,，\s]+/).filter(Boolean);
      const res = await api("/api/v1/wizard/complete", {
        method: "POST",
        body: JSON.stringify({
          bot_qq: $("wiz-bot-qq").value.trim(),
          owner_qqs: owners,
          protocol_mode: $("wiz-proto").value,
          preset_id: $("wiz-preset").value,
          base_provider: $("wiz-provider").value,
          primary_api_key: $("wiz-api-key").value.trim(),
          display_name: $("wiz-char-name").value.trim(),
          persona_text: $("wiz-persona").value,
          enable_local_retrieval: $("wiz-local-ret").checked,
          enable_voice: $("wiz-voice").checked,
          enable_media: $("wiz-media").checked,
          enable_stickers: $("wiz-stickers").checked,
        }),
      });
      $("wizard-modal").classList.add("hidden");
      state.lastDoctor = res.doctor;
      toast(`开箱完成：体检 ${res.doctor.summary.pass}/${res.doctor.summary.total} PASS`);
      await loadBaseData();
      await renderCurrentView();
    } catch (e) { toast(e.message, true); }
  });

  document.addEventListener("keydown", (e) => {
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") { e.preventDefault(); openCmdPalette(); return; }
    if (e.key === "Escape") { closeDrawer(); closeCmdPalette(); $("wizard-modal").classList.add("hidden"); return; }
    const tag = (e.target.tagName || "").toLowerCase();
    if (tag === "input" || tag === "textarea" || tag === "select") return;
    if (e.key >= "1" && e.key <= "7") { switchView(VIEW_ORDER[parseInt(e.key, 10) - 1]); return; }
    if (e.key.toLowerCase() === "r") { loadBaseData().then(() => renderCurrentView()); }
  });

  function connectSSE() {
    const es = new EventSource("/api/v1/events/stream");
    es.addEventListener("connected", () => {
      $("sse-dot").className = "sq-dot ok";
      $("sse-txt").textContent = "LIVE · SSE";
    });
    es.onerror = () => {
      $("sse-dot").className = "sq-dot err";
      $("sse-txt").textContent = "RECONNECT";
    };
  }

  (async () => {
    try {
      await loadBaseData();
      await renderCurrentView();
      connectSSE();
    } catch (e) {
      $("view-root").innerHTML = `<div class="card"><strong style="color:var(--danger)">初始化失败：</strong>${esc(e.message)}</div>`;
    }
  })();
})();
