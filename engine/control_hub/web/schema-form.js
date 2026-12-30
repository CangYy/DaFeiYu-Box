/* ==========================================================================
   DaFeiYu-Box Schema-Driven Visual Form Renderer (361+ knobs, 0 raw JSON)
   ========================================================================== */
window.DFYSchemaForm = (() => {
  function esc(s) {
    return String(s == null ? "" : s)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function getByPath(obj, path) {
    return path.split(".").reduce((acc, k) => (acc && typeof acc === "object" ? acc[k] : undefined), obj);
  }

  function setByPath(obj, path, val) {
    const parts = path.split(".");
    let cur = obj;
    for (let i = 0; i < parts.length - 1; i++) {
      const k = parts[i];
      if (!cur[k] || typeof cur[k] !== "object" || Array.isArray(cur[k])) cur[k] = {};
      cur = cur[k];
    }
    cur[parts[parts.length - 1]] = val;
  }

  function clone(o) {
    return JSON.parse(JSON.stringify(o || {}));
  }

  function fieldMatches(f, q) {
    if (!q) return true;
    const hay = `${f.path} ${f.label} ${f.hint || ""}`.toLowerCase();
    return hay.includes(q);
  }

  function renderScalarControl(f, val) {
    const id = `sf_${f.path.replace(/[^a-zA-Z0-9_]/g, "_")}`;
    if (f.sensitive) {
      return `<div class="badge warn">敏感密钥已隔离 · 请前往「02 模型与密钥」保险箱安全写入</div>`;
    }
    if (f.type === "bool") {
      const checked = val ? "checked" : "";
      return `
        <label class="toggle-wrap">
          <input type="checkbox" class="toggle-switch" data-sf-path="${esc(f.path)}" data-sf-type="bool" ${checked} />
          <span class="mono" data-sf-bool-lbl>${val ? "ON · 启用" : "OFF · 关闭"}</span>
        </label>
      `;
    }
    if (Array.isArray(f.options) && f.options.length > 0) {
      const opts = f.options
        .map((op) => `<option value="${esc(op)}" ${String(val ?? "") === String(op) ? "selected" : ""}>${esc(op)}</option>`)
        .join("");
      return `<select class="input" id="${id}" data-sf-path="${esc(f.path)}" data-sf-type="string">${opts}</select>`;
    }
    if (f.type === "int" || f.type === "float") {
      const step = f.type === "int" ? "1" : "0.05";
      const numVal = val === undefined || val === null ? "" : val;
      return `<input type="number" step="${step}" class="input mono" id="${id}" data-sf-path="${esc(f.path)}" data-sf-type="${f.type}" value="${esc(numVal)}" />`;
    }
    if (f.type === "list") {
      const arr = Array.isArray(val) ? val : (val ? [val] : []);
      return `<textarea rows="2" class="textarea" id="${id}" data-sf-path="${esc(f.path)}" data-sf-type="list" placeholder="每行一项">${esc(arr.join("\n"))}</textarea>`;
    }
    if (f.type === "dict" || f.type === "template_list") {
      const txt = typeof val === "string" ? val : JSON.stringify(val ?? (f.type === "template_list" ? [] : {}), null, 2);
      return `<textarea rows="3" class="textarea" id="${id}" data-sf-path="${esc(f.path)}" data-sf-type="json">${esc(txt)}</textarea>`;
    }
    if (f.type === "text" || String(val || "").length > 60 || String(val || "").includes("\n")) {
      return `<textarea rows="3" class="textarea" id="${id}" data-sf-path="${esc(f.path)}" data-sf-type="string">${esc(val ?? "")}</textarea>`;
    }
    return `<input type="text" class="input" id="${id}" data-sf-path="${esc(f.path)}" data-sf-type="string" value="${esc(val ?? "")}" />`;
  }

  function renderFieldBlock(f, values, filterQ) {
    const val = getByPath(values, f.path);
    const isFull = f.type === "list" || f.type === "dict" || f.type === "template_list" || f.type === "text" || String(val || "").length > 60;
    const matchCls = filterQ && fieldMatches(f, filterQ) ? "match" : "";
    return `
      <div class="sf-field ${isFull ? "full" : ""} ${matchCls}">
        <div class="sf-label-row">
          <span class="sf-label">${esc(f.label)}</span>
          <span class="sf-key">${esc(f.path)}</span>
        </div>
        ${renderScalarControl(f, val)}
        ${f.hint ? `<div class="sf-hint">${esc(f.hint)}</div>` : ""}
      </div>
    `;
  }

  function mount(container, pluginSchema, opts = {}) {
    const filterQ = String(opts.filter || "").trim().toLowerCase();
    const draft = clone(pluginSchema.values || {});
    let jsonMode = false;
    let dirtyCount = 0;

    function render() {
      const topScalars = [];
      const topObjects = [];
      for (const f of pluginSchema.fields || []) {
        if (f.type === "object" && Array.isArray(f.children)) topObjects.push(f);
        else topScalars.push(f);
      }

      let bodyHtml = "";
      if (jsonMode) {
        bodyHtml = `<textarea id="sf-raw-json" class="textarea" rows="20" spellcheck="false">${esc(JSON.stringify(draft, null, 2))}</textarea>`;
      } else {
        const groups = [];
        if (topScalars.length) {
          const visible = filterQ ? topScalars.filter((f) => fieldMatches(f, filterQ)) : topScalars;
          if (visible.length) {
            groups.push({
              title: "基础与核心参数",
              key: "general",
              children: visible,
            });
          }
        }
        for (const obj of topObjects) {
          // Flatten deeper nested objects inside each top-level section cleanly
          const flat = [];
          const walk = (arr) => {
            for (const c of arr) {
              if (c.type === "object" && Array.isArray(c.children)) walk(c.children);
              else flat.push(c);
            }
          };
          walk(obj.children);
          const visible = filterQ ? flat.filter((f) => fieldMatches(f, filterQ)) : flat;
          if (visible.length) {
            groups.push({ title: obj.label || obj.key, key: obj.key, children: visible });
          }
        }

        if (!groups.length) {
          bodyHtml = `<div class="loading-sheet">当前插件中没有匹配「${esc(filterQ)}」的参数</div>`;
        } else {
          bodyHtml = groups
            .map(
              (g) => `
              <div class="sf-group">
                <div class="sf-group-head" data-sf-toggle-group>
                  <div><strong>${esc(g.title)}</strong> <span class="sf-key">${esc(g.key)}</span></div>
                  <span class="badge">${g.children.length} 项</span>
                </div>
                <div class="sf-group-body">
                  ${g.children.map((f) => renderFieldBlock(f, draft, filterQ)).join("")}
                </div>
              </div>
            `
            )
            .join("");
        }
      }

      container.innerHTML = `
        <div class="row-gap" style="justify-content:space-between;margin-bottom:10px;flex-wrap:wrap">
          <div>
            <strong>${esc(pluginSchema.title)}</strong>
            <span class="badge accent">${esc(pluginSchema.id)}</span>
            <span class="badge">${pluginSchema.leaf_count} 项可调参数</span>
          </div>
          <div class="row-gap">
            <button class="btn sm" type="button" data-sf-mode>${jsonMode ? "切换可视化表单" : "高级 JSON 视图"}</button>
            <button class="btn primary sm" type="button" data-sf-save>保存并热同步${dirtyCount ? ` (${dirtyCount})` : ""}</button>
          </div>
        </div>
        ${bodyHtml}
      `;

      container.querySelectorAll("[data-sf-toggle-group]").forEach((head) => {
        head.addEventListener("click", () => {
          const body = head.nextElementSibling;
          if (body) body.classList.toggle("hidden");
        });
      });

      container.querySelector("[data-sf-mode]")?.addEventListener("click", () => {
        if (jsonMode) {
          try {
            const parsed = JSON.parse(container.querySelector("#sf-raw-json").value);
            Object.keys(draft).forEach((k) => delete draft[k]);
            Object.assign(draft, parsed);
          } catch (err) {
            if (opts.onError) opts.onError(`JSON 语法错误：${err.message}`);
            return;
          }
        }
        jsonMode = !jsonMode;
        render();
      });

      container.querySelectorAll("[data-sf-path]").forEach((el) => {
        const handler = () => {
          const p = el.dataset.sfPath;
          const t = el.dataset.sfType;
          let val;
          if (t === "bool") {
            val = el.checked;
            const lbl = el.parentElement.querySelector("[data-sf-bool-lbl]");
            if (lbl) lbl.textContent = val ? "ON · 启用" : "OFF · 关闭";
          } else if (t === "int") {
            val = el.value === "" ? 0 : parseInt(el.value, 10);
          } else if (t === "float") {
            val = el.value === "" ? 0.0 : parseFloat(el.value);
          } else if (t === "list") {
            val = el.value.split("\n").map((s) => s.trim()).filter(Boolean);
          } else if (t === "json") {
            try { val = JSON.parse(el.value); } catch { return; }
          } else {
            val = el.value;
          }
          setByPath(draft, p, val);
          dirtyCount++;
          const sb = container.querySelector("[data-sf-save]");
          if (sb) sb.textContent = `保存并热同步 (${dirtyCount})`;
        };
        el.addEventListener("change", handler);
        if (el.tagName === "TEXTAREA" || el.type === "text" || el.type === "number") {
          el.addEventListener("blur", handler);
        }
      });

      container.querySelector("[data-sf-save]")?.addEventListener("click", async () => {
        let payload = draft;
        if (jsonMode) {
          try {
            payload = JSON.parse(container.querySelector("#sf-raw-json").value);
          } catch (err) {
            if (opts.onError) opts.onError(`JSON 语法错误：${err.message}`);
            return;
          }
        }
        if (opts.onSave) {
          await opts.onSave(pluginSchema.id, payload);
          dirtyCount = 0;
        }
      });
    }

    render();
  }

  return { mount, esc };
})();
