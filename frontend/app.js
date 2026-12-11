/* 流水线协同 v4.3 · Bento × Neobrutalism × Neumorphism × Progressive Disclosure × FLIP 全链路交互逻辑 */

(() => {
  "use strict";

  // 6 个直白动作能力标签（与后端能力键位完全对齐）
  const CAPABILITIES = [
    { key: "text", label: "写文字" },
    { key: "reasoning", label: "想方案" },
    { key: "coding", label: "写代码" },
    { key: "vision", label: "看图片" },
    { key: "desktop", label: "控电脑" },
    { key: "reporting", label: "发汇报" },
  ];

  const CAP_LABEL_MAP = Object.assign(
    Object.fromEntries(CAPABILITIES.map((c) => [c.key, c.label])),
    { routing: "发汇报" }
  );

  const state = {
    token: "",
    viewMode: "pipeline",
    categories: [],
    presets: [],
    activeCategory: "global",
    activePresetId: null,
    fetchedModels: [],
    selectedModels: new Set(),
    discovered: {
      dedicated_tools: [],
      official_clis: [],
      local_models: [],
      downloaded_models: [],
      sources: [],
      summary: { dedicated_count: 0, cli_count: 0, local_model_count: 0, downloaded_count: 0 },
    },
    customModelDirs: [],
    discoverInFlight: false,
    agents: [],
    allAgents: [],
    filterCap: "all",
    slots: [],
    expandedSlotIds: new Set(), // 渐进式披露：默认全部折叠（Layer 1），点击卡片按需展开（Layer 2）
    skills: [],
    activeTaskId: null,
    activeTaskStatus: "idle",
    activeTaskData: null,
    latestDeliverable: "",
    taskPollTimer: null,
    ntfyPairing: null,
    ntfyPollTimer: null,
    pendingDeleteId: null,
    dragPayload: null,
    drawerSkillPath: "",
    historyTasks: [],
    historyQuery: "",
  };

  const $ = (id) => document.getElementById(id);
  const FLIP = window.flipAnimator || { capture: () => {}, play: () => {}, pulse: () => {}, run: (_s, fn) => fn() };
  const CM = window.COPY_MAPPING || {
    resolveNodeRole: (slot) => ({ title: (slot && slot.role_name) || "执行步骤", subtitle: "现场施工员（自动执行）", badge: "施工" }),
    mapStatus: (s) => String(s || "等待拆解"),
    humanizeError: (t) => String(t || ""),
  };

  function escHtml(str) {
    return String(str ?? "")
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;")
      .replaceAll("'", "&#39;");
  }

  function showToast(message, type = "info", duration = 3400) {
    const container = $("toastContainer");
    const el = document.createElement("div");
    el.className = `toast ${type}`;
    el.textContent = message;
    container.appendChild(el);
    setTimeout(() => {
      el.style.opacity = "0";
      el.style.transition = "opacity 0.2s ease";
      setTimeout(() => el.remove(), 220);
    }, duration);
  }

  function readInjectedToken() {
    const meta = document.querySelector('meta[name="dsh-token"]');
    return meta ? (meta.getAttribute("content") || "").trim() : "";
  }

  async function apiFetch(path, options = {}) {
    const headers = Object.assign(
      { "Content-Type": "application/json", "X-DSH-Token": state.token },
      options.headers || {}
    );
    const resp = await fetch(path, Object.assign({}, options, { headers }));
    let data = null;
    try {
      data = await resp.json();
    } catch {
      data = null;
    }
    if (!resp.ok) {
      const msg = (data && (data.detail || data.message)) || `请求失败（状态码 ${resp.status}）`;
      const err = new Error(msg);
      err.status = resp.status;
      err.data = data;
      throw err;
    }
    return data;
  }

  function renderCapCheckboxes(containerId, selectedList) {
    const selected = new Set(selectedList || ["text"]);
    const el = $(containerId);
    if (!el) return;
    el.innerHTML = CAPABILITIES.map(
      (c) => `
      <label class="cap-check-item">
        <input type="checkbox" value="${c.key}" ${selected.has(c.key) ? "checked" : ""} />
        <span>${c.label}</span>
      </label>`
    ).join("");
  }

  function getSelectedCaps(containerId) {
    const el = $(containerId);
    if (!el) return ["text"];
    const checked = Array.from(el.querySelectorAll('input[type="checkbox"]:checked')).map((i) => i.value);
    return checked.length ? checked : ["text"];
  }

  function checkAgentCompatibility(agentId, requiredCaps) {
    if (!agentId || agentId === "__auto__") {
      return { ok: true, missing: [], agent: null };
    }
    const agent = state.allAgents.find((a) => a.agent_id === agentId);
    if (!agent) {
      return { ok: false, missing: [], reason: "找不到该工具，可能已被删除", agent: null };
    }
    const agentCaps = new Set(agent.capabilities || []);
    const req = requiredCaps && requiredCaps.length ? requiredCaps : ["text"];
    const missing = req.filter((c) => !agentCaps.has(c));
    if (missing.length > 0) {
      const missingLabels = missing.map((c) => CAP_LABEL_MAP[c] || c).join("、");
      return {
        ok: false,
        missing,
        reason: `「${agent.display_name}」缺少本步所需能力（${missingLabels}），已拦截指派`,
        agent,
      };
    }
    return { ok: true, missing: [], agent };
  }

  // -------- 统一远程安全 PIN 同步（严格零硬编码：未设定时保持为空并展示安全锁定提示） --------
  function syncPinInputs(pinConfigured) {
    ["gatewayPinInput", "ntfyPinInput"].forEach((id) => {
      const inp = $(id);
      if (inp && document.activeElement !== inp) {
        inp.value = "";
        inp.placeholder = pinConfigured
          ? "已设定个人 PIN（留空不变，输入新码可覆盖）"
          : "请设定 4~32 位个人 PIN";
      }
    });
  }

  function renderPinSecurityStatus(info) {
    if (!info) return;
    const secState = info.security_state || (info.pin_configured ? "unlocked" : "unconfigured");
    const secLabel = info.security_label || (info.pin_configured ? "PIN 已就绪 · 远程保护中" : "未设 PIN · 远程已安全锁定");
    const cls = secState === "unlocked" ? "is-unlocked" : secState === "bruteforce_locked" ? "is-danger" : "is-locked";

    const badge = $("gatewayPinStatusBadge");
    if (badge) {
      badge.textContent = secLabel;
      badge.className = `pin-security-badge ${cls}`;
    }
    const banner = $("ntfyPinSecurityBanner");
    if (banner) {
      banner.className = `pin-security-banner ${cls}`;
      if (secState === "unlocked") {
        banner.textContent = "远程安全保护已开启：手机消息任意位置包含您设定的 PIN 即可遥控（改 PIN 后旧 PIN 立刻作废）。";
      } else if (secState === "bruteforce_locked") {
        banner.textContent = `防爆破锁定中（剩余 ${info.pin_lock_remaining_sec || 0} 秒）：检测到连续多次无效 PIN，可等待解锁或在下方重设新 PIN 立即解除。`;
      } else {
        banner.textContent = "尚未设定个人 PIN 码：远程遥控当前处于安全锁定态，请在下方自定义 4~32 位个人 PIN（禁止 1234/0000 等弱口令）后保存即可启用。";
      }
    }
  }

  async function saveRemotePinFrom(inputId) {
    const raw = ($(inputId)?.value || "").trim();
    if (raw.length < 4) {
      showToast("为了防止误触发，远程安全 PIN 至少需要设置 4 位字符或数字！", "error", 3800);
      return;
    }
    try {
      const info = await apiFetch("/api/ntfy/pin", {
        method: "PUT",
        body: JSON.stringify({ pin: raw }),
      });
      if ($(inputId)) $(inputId).value = "";
      renderNtfyPairing(info);
      showToast("远程安全 PIN 已保存生效！（为防泄露界面不回显明文，手机消息任意位置包含您刚设定的 PIN 即可遥控）", "success", 4500);
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  function bindPinBar(inputId, toggleId, saveId) {
    const inp = $(inputId);
    const tog = $(toggleId);
    const sav = $(saveId);
    if (!inp || !tog || !sav) return;
    tog.addEventListener("click", () => {
      const isPwd = inp.type === "password";
      inp.type = isPwd ? "text" : "password";
      tog.textContent = isPwd ? "隐藏" : "显示";
    });
    sav.addEventListener("click", () => saveRemotePinFrom(inputId));
  }

  // -------- 顶部能力筛选与刷新 --------
  function initFilterPills() {
    $("filterPills").addEventListener("click", (e) => {
      const btn = e.target.closest(".pill");
      if (!btn) return;
      state.filterCap = btn.dataset.cap || "all";
      document.querySelectorAll("#filterPills .pill").forEach((p) => {
        p.classList.toggle("active", p === btn);
      });
      loadAgents(true);
    });

    $("refreshAgentsBtn").addEventListener("click", async () => {
      await refreshAgentsAndSlots();
      showToast("执行工具矩阵已刷新", "info", 1800);
    });
  }

  // -------- 接入新工具弹窗（保留全模型一键发现与批量接入中心） --------
  function switchAddToolTab(target) {
    document.querySelectorAll("#addToolModal .tab-btn").forEach((b) => {
      const active = b.dataset.tab === target;
      b.classList.toggle("active", active);
      b.setAttribute("aria-selected", String(active));
    });
    document.querySelectorAll("#addToolModal .tab-pane").forEach((p) => {
      p.classList.toggle("active", p.id === `pane-${target}`);
    });
    if (target === "local") {
      runDiscoverLocal();
    }
  }

  function initAddToolModal() {
    const open = (defaultTab = "local") => {
      $("addToolModal").classList.remove("hidden");
      switchAddToolTab(defaultTab);
    };
    const close = () => $("addToolModal").classList.add("hidden");

    $("openAddToolBtn").addEventListener("click", () => open("local"));
    $("emptyAddToolBtn").addEventListener("click", () => open("local"));
    $("closeAddToolBtn").addEventListener("click", close);
    $("addToolModal").addEventListener("click", (e) => {
      if (e.target === $("addToolModal")) close();
    });
    document.querySelectorAll("#addToolModal .tab-btn").forEach((btn) => {
      btn.addEventListener("click", () => switchAddToolTab(btn.dataset.tab));
    });
  }

  async function loadPresets() {
    const data = await apiFetch("/api/system/presets");
    state.presets = data.presets || [];
    state.categories = data.categories || [
      { id: "global", label: "海外主流" },
      { id: "china", label: "国内主流" },
      { id: "aggregator", label: "聚合网关" },
      { id: "local", label: "本机引擎" },
    ];
    renderCategoryBar();
    renderVendorWall();
    if (state.presets.length > 0) {
      const first = state.presets.find((p) => p.category === state.activeCategory) || state.presets[0];
      applyPreset(first.id);
    }
  }

  function renderCategoryBar() {
    const bar = $("presetCategoryBar");
    bar.innerHTML = state.categories
      .map(
        (cat) =>
          `<button type="button" class="cat-pill ${cat.id === state.activeCategory ? "active" : ""}" data-cat="${escHtml(cat.id)}">${escHtml(cat.label)}</button>`
      )
      .join("");
    bar.querySelectorAll(".cat-pill").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.activeCategory = btn.dataset.cat;
        renderCategoryBar();
        renderVendorWall();
        const first = state.presets.find((p) => p.category === state.activeCategory);
        if (first) applyPreset(first.id);
      });
    });
  }

  function renderVendorWall() {
    const grid = $("vendorCardGrid");
    const list = state.presets.filter((p) => (p.category || "global") === state.activeCategory);
    grid.innerHTML = list
      .map(
        (p) => `
        <button type="button" class="vendor-card ${p.id === state.activePresetId ? "active" : ""}" data-preset-id="${escHtml(p.id)}">
          <span class="vendor-badge">${escHtml(p.badge || p.name.slice(0, 2))}</span>
          <span class="vendor-card-name">${escHtml(p.name)}</span>
        </button>`
      )
      .join("");
    grid.querySelectorAll(".vendor-card").forEach((card) => {
      card.addEventListener("click", () => applyPreset(card.dataset.presetId));
    });
  }

  function applyPreset(presetId) {
    const preset = state.presets.find((p) => p.id === presetId);
    if (!preset) return;
    state.activePresetId = preset.id;
    renderVendorWall();
    $("vendorGuideBanner").innerHTML = `<strong>申请密钥指路：</strong>${escHtml(preset.key_guide)}`;
    $("offBaseUrl").value = preset.base_url || "";
    $("offModel").value = preset.model_name || "";
    $("offName").value = preset.display_name_default || preset.name || "";
    const needKey = preset.requires_api_key !== false;
    $("offApiKey").required = needKey;
    $("apiKeyReqTag").textContent = needKey ? "必填" : "可留空";
    $("apiKeyReqTag").className = `field-tag ${needKey ? "tag-req" : "tag-opt"}`;
    renderCapCheckboxes("offCaps", preset.default_capabilities || ["text"]);
    state.fetchedModels = [];
    state.selectedModels.clear();
    $("fetchedModelsPanel").classList.add("hidden");
  }

  function renderFetchedModelsList() {
    const kw = ($("modelSearchInput").value || "").trim().toLowerCase();
    const filtered = kw ? state.fetchedModels.filter((m) => m.toLowerCase().includes(kw)) : state.fetchedModels;
    $("selectedModelsCount").textContent = `已选 ${state.selectedModels.size} / 共 ${state.fetchedModels.length} 个`;
    const listEl = $("fetchedModelsList");
    if (!filtered.length) {
      listEl.innerHTML = `<div class="scan-empty" style="grid-column:1/-1">没有匹配「${escHtml(kw)}」的模型</div>`;
      return;
    }
    listEl.innerHTML = filtered
      .map(
        (mid) => `
        <label class="model-check-item" title="${escHtml(mid)}">
          <input type="checkbox" value="${escHtml(mid)}" ${state.selectedModels.has(mid) ? "checked" : ""} />
          <span>${escHtml(mid)}</span>
        </label>`
      )
      .join("");
    listEl.querySelectorAll('input[type="checkbox"]').forEach((chk) => {
      chk.addEventListener("change", () => {
        if (chk.checked) state.selectedModels.add(chk.value);
        else state.selectedModels.delete(chk.value);
        $("selectedModelsCount").textContent = `已选 ${state.selectedModels.size} / 共 ${state.fetchedModels.length} 个`;
      });
    });
  }

  function initOfficialForm() {
    $("toggleApiKeyBtn").addEventListener("click", () => {
      const inp = $("offApiKey");
      const isPwd = inp.type === "password";
      inp.type = isPwd ? "text" : "password";
      $("toggleApiKeyBtn").textContent = isPwd ? "隐藏" : "显示";
    });

    $("fetchModelsBtn").addEventListener("click", async () => {
      const baseUrl = $("offBaseUrl").value.trim();
      const apiKey = $("offApiKey").value.trim();
      if (!baseUrl) {
        showToast("请先选择品牌卡片或填写接口地址", "error");
        return;
      }
      const btn = $("fetchModelsBtn");
      btn.disabled = true;
      btn.textContent = "拉取中...";
      try {
        const res = await apiFetch("/api/agents/fetch-models", {
          method: "POST",
          body: JSON.stringify({ base_url: baseUrl, api_key: apiKey || null, timeout_sec: 15 }),
        });
        if (!res.ok) {
          showToast(res.message || "拉取失败", "error", 5000);
          return;
        }
        state.fetchedModels = res.models || [];
        state.selectedModels.clear();
        const def = $("offModel").value.trim();
        if (def && state.fetchedModels.includes(def)) state.selectedModels.add(def);
        $("modelSearchInput").value = "";
        $("fetchedModelsPanel").classList.remove("hidden");
        renderFetchedModelsList();
        showToast(res.message || `已拉取 ${state.fetchedModels.length} 个模型`, "success");
      } catch (err) {
        showToast(err.message, "error", 5000);
      } finally {
        btn.disabled = false;
        btn.textContent = "自动获取模型列表";
      }
    });

    $("modelSearchInput").addEventListener("input", renderFetchedModelsList);
    $("selectAllModelsBtn").addEventListener("click", () => {
      const kw = ($("modelSearchInput").value || "").trim().toLowerCase();
      (kw ? state.fetchedModels.filter((m) => m.toLowerCase().includes(kw)) : state.fetchedModels).forEach((m) =>
        state.selectedModels.add(m)
      );
      renderFetchedModelsList();
    });
    $("clearModelsBtn").addEventListener("click", () => {
      state.selectedModels.clear();
      renderFetchedModelsList();
    });

    $("batchImportBtn").addEventListener("click", async () => {
      const chosen = Array.from(state.selectedModels);
      if (!chosen.length) {
        showToast("请至少勾选 1 个模型", "error");
        return;
      }
      const baseUrl = $("offBaseUrl").value.trim();
      const apiKey = $("offApiKey").value.trim();
      const timeoutSec = Number($("offTimeout").value) || 60;
      const caps = getSelectedCaps("offCaps");
      const preset = state.presets.find((p) => p.id === state.activePresetId);
      const brandPrefix = preset ? preset.name.split("（")[0].split(" ")[0] : "云端模型";
      const btn = $("batchImportBtn");
      btn.disabled = true;
      let okCount = 0;
      let passTestCount = 0;
      try {
        for (let i = 0; i < chosen.length; i++) {
          const modelId = chosen[i];
          btn.textContent = `接入并测通 (${i + 1}/${chosen.length})...`;
          try {
            const created = await apiFetch("/api/agents", {
              method: "POST",
              body: JSON.stringify({
                display_name: `${brandPrefix} · ${modelId}`,
                adapter_type: "official_api",
                endpoint_config: { base_url: baseUrl, model_name: modelId, timeout_sec: timeoutSec, vendor_preset: state.activePresetId || null },
                api_key: apiKey || null,
                capabilities: caps,
              }),
            });
            okCount += 1;
            const tRes = await apiFetch(`/api/agents/${encodeURIComponent(created.agent_id)}/test`, { method: "POST" });
            if (tRes && tRes.ok) passTestCount += 1;
          } catch {}
        }
        $("offApiKey").value = "";
        state.selectedModels.clear();
        $("fetchedModelsPanel").classList.add("hidden");
        $("addToolModal").classList.add("hidden");
        showToast(`批量接入完成：共添加 ${okCount} 个，已测通 ${passTestCount} 个`, "success", 4200);
        await refreshAgentsAndSlots();
      } finally {
        btn.disabled = false;
        btn.textContent = "一键批量接入";
      }
    });

    $("officialForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      const btn = $("offSubmitBtn");
      btn.disabled = true;
      btn.textContent = "保存中...";
      try {
        const created = await apiFetch("/api/agents", {
          method: "POST",
          body: JSON.stringify({
            display_name: $("offName").value.trim(),
            adapter_type: "official_api",
            endpoint_config: {
              base_url: $("offBaseUrl").value.trim(),
              model_name: $("offModel").value.trim(),
              timeout_sec: Number($("offTimeout").value) || 60,
              vendor_preset: state.activePresetId || null,
            },
            api_key: $("offApiKey").value.trim() || null,
            capabilities: getSelectedCaps("offCaps"),
          }),
        });
        $("offApiKey").value = "";
        $("addToolModal").classList.add("hidden");
        showToast(`已添加「${created.display_name}」`, "success");
        await refreshAgentsAndSlots();
      } catch (err) {
        showToast(err.message, "error");
      } finally {
        btn.disabled = false;
        btn.textContent = "保存当前单个模型";
      }
    });
  }

  const MAX_CUSTOM_MODEL_DIRS = 8;

  function showDiscoverError(message) {
    const banner = $("discoverErrorBanner");
    if (!banner) return;
    banner.textContent = String(message || "");
    banner.classList.remove("hidden");
  }

  function clearDiscoverError() {
    const banner = $("discoverErrorBanner");
    if (!banner) return;
    banner.textContent = "";
    banner.classList.add("hidden");
  }

  function createEmptyNotice(text) {
    const div = document.createElement("div");
    div.className = "scan-empty";
    div.textContent = text;
    return div;
  }

  function renderCustomModelDirs() {
    const list = $("customModelDirsList");
    const quota = $("customModelDirCount");
    if (quota) {
      quota.textContent = `${state.customModelDirs.length} / ${MAX_CUSTOM_MODEL_DIRS}`;
    }
    if (!list) return;
    list.replaceChildren();
    state.customModelDirs.forEach((dirPath, idx) => {
      const chip = document.createElement("span");
      chip.className = "discover-dir-chip";

      const pathSpan = document.createElement("span");
      pathSpan.className = "discover-dir-chip-path";
      pathSpan.title = dirPath;
      pathSpan.textContent = dirPath;

      const rmBtn = document.createElement("button");
      rmBtn.type = "button";
      rmBtn.className = "discover-dir-chip-remove";
      rmBtn.setAttribute("aria-label", "移除此目录");
      rmBtn.textContent = "×";
      rmBtn.addEventListener("click", () => {
        if (state.discoverInFlight) return;
        state.customModelDirs.splice(idx, 1);
        renderCustomModelDirs();
        runDiscoverLocal();
      });

      chip.appendChild(pathSpan);
      chip.appendChild(rmBtn);
      list.appendChild(chip);
    });
  }

  function addCustomModelDir(rawPath) {
    const cleaned = String(rawPath || "").trim().replace(/^["']+|["']+$/g, "");
    if (!cleaned) {
      showDiscoverError("请输入或选择一个本机模型目录路径。");
      return;
    }
    if (state.customModelDirs.includes(cleaned)) {
      showDiscoverError("该目录已在本次补充扫描列表中。");
      return;
    }
    if (state.customModelDirs.length >= MAX_CUSTOM_MODEL_DIRS) {
      showDiscoverError(`补充扫描目录最多支持 ${MAX_CUSTOM_MODEL_DIRS} 项，请先移除旧目录。`);
      return;
    }
    clearDiscoverError();
    state.customModelDirs.push(cleaned);
    const input = $("customModelDirInput");
    if (input) input.value = "";
    renderCustomModelDirs();
    runDiscoverLocal();
  }

  async function pickCustomModelDir(triggerBtn) {
    if (state.discoverInFlight) return;
    if (state.customModelDirs.length >= MAX_CUSTOM_MODEL_DIRS) {
      showDiscoverError(`补充扫描目录最多支持 ${MAX_CUSTOM_MODEL_DIRS} 项，请先移除旧目录。`);
      return;
    }
    if (triggerBtn) triggerBtn.disabled = true;
    try {
      const res = await apiFetch("/api/system/pick-folder", { method: "POST" });
      if (res && res.selected && res.folder_path) {
        addCustomModelDir(res.folder_path);
      }
    } catch (err) {
      if (err.status === 401 || err.status === 403) {
        showDiscoverError("鉴权令牌已失效，请关闭本窗口并重新从桌面打开软件。");
      } else {
        showToast(err.message || "打开目录选择器失败", "error");
      }
    } finally {
      if (triggerBtn) triggerBtn.disabled = false;
    }
  }

  function formatSourceStatusLabel(src) {
    const status = String((src && src.status) || "unknown");
    const count = typeof src?.count === "number" ? src.count : null;
    switch (status) {
      case "ok":
        return count !== null ? `正常（${count} 项）` : "正常";
      case "unreachable":
        return "引擎未连接";
      case "http_error":
        return src && src.http_status ? `接口异常（HTTP ${src.http_status}）` : "接口异常";
      case "invalid_response":
        return "响应格式错误";
      case "missing":
        return "目录不存在";
      case "partial":
        return count !== null ? `部分可读（${count} 项）` : "部分可读";
      default:
        return status;
    }
  }

  function renderDiscoverSources(sources) {
    const list = $("discoverSourcesList");
    const meta = $("discoverSourcesMeta");
    const panel = $("discoverSourcesPanel");
    if (!list || !meta) return;

    const items = Array.isArray(sources) ? sources : [];
    list.replaceChildren();
    if (!items.length) {
      meta.textContent = "暂无来源记录";
      list.appendChild(createEmptyNotice("尚未返回来源探测记录。"));
      return;
    }

    let okCount = 0;
    let warnCount = 0;
    items.forEach((src) => {
      const st = String(src.status || "");
      if (st === "ok") okCount += 1;
      if (st === "http_error" || st === "invalid_response" || st === "partial") warnCount += 1;

      const row = document.createElement("div");
      row.className = "source-row";

      const main = document.createElement("div");
      main.className = "source-row-main";

      const eng = document.createElement("span");
      eng.className = "source-engine-tag";
      eng.textContent = String(src.engine || "来源");

      const loc = document.createElement("span");
      loc.className = "source-location";
      const locText = String(src.location || "");
      loc.title = locText;
      loc.textContent = locText;

      main.appendChild(eng);
      main.appendChild(loc);

      const pill = document.createElement("span");
      const safeStatusClass = /^[a-z0-9_]+$/i.test(st) ? st : "unknown";
      pill.className = `source-status-pill status-${safeStatusClass}`;
      pill.textContent = formatSourceStatusLabel(src);

      row.appendChild(main);
      row.appendChild(pill);
      list.appendChild(row);
    });

    meta.textContent = warnCount > 0
      ? `共 ${items.length} 个来源 · ${okCount} 正常 · ${warnCount} 项异常`
      : `共 ${items.length} 个来源 · ${okCount} 个正常响应`;
    if (panel && warnCount > 0) {
      panel.open = true;
    }
  }

  function renderDiscoverGroup(containerId, countId, items, emptyText) {
    const countEl = $(countId);
    if (countEl) countEl.textContent = `${items.length} 项`;
    const box = $(containerId);
    if (!box) return;
    box.replaceChildren();

    if (!items.length) {
      box.appendChild(createEmptyNotice(emptyText));
      return;
    }

    items.forEach((item) => {
      const cfg = item.endpoint_config || {};
      const addr = String(cfg.command_path || cfg.base_url || "");

      const card = document.createElement("div");
      card.className = "discover-item";

      const left = document.createElement("div");
      left.className = "discover-item-left";

      const badge = document.createElement("span");
      badge.className = "discover-badge";
      badge.textContent = String(item.badge || "AI");

      const info = document.createElement("div");
      info.className = "discover-info";

      const nameEl = document.createElement("div");
      nameEl.className = "discover-name";
      nameEl.textContent = String(item.display_name || "");

      const descEl = document.createElement("div");
      descEl.className = "discover-desc";
      descEl.textContent = String(item.description || "");

      const pathEl = document.createElement("div");
      pathEl.className = "discover-path";
      pathEl.title = addr;
      pathEl.textContent = addr;

      const capsWrap = document.createElement("div");
      capsWrap.className = "agent-mini-caps";
      capsWrap.style.marginTop = "4px";
      (item.capabilities || []).forEach((capKey) => {
        const tag = document.createElement("span");
        tag.className = "cap-tag";
        tag.textContent = String(CAP_LABEL_MAP[capKey] || capKey);
        capsWrap.appendChild(tag);
      });

      info.appendChild(nameEl);
      info.appendChild(descEl);
      info.appendChild(pathEl);
      info.appendChild(capsWrap);

      left.appendChild(badge);
      left.appendChild(info);

      const actions = document.createElement("div");
      actions.className = "discover-item-actions";

      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = `btn-neo ${item.already_registered ? "btn-neo-soft" : "btn-neo-mint"} btn-xs`;
      btn.disabled = Boolean(item.already_registered);
      btn.textContent = item.already_registered ? "已接入" : "接入";

      const testPill = document.createElement("span");
      testPill.className = "discover-test-pill hidden";

      btn.addEventListener("click", async () => {
        if (btn.disabled) return;
        btn.disabled = true;
        btn.textContent = "接入中...";
        testPill.className = "discover-test-pill hidden";
        testPill.textContent = "";
        try {
          const created = await apiFetch("/api/agents", {
            method: "POST",
            body: JSON.stringify({
              display_name: item.display_name,
              adapter_type: item.adapter_type,
              endpoint_config: item.endpoint_config,
              capabilities: item.capabilities || ["text"],
            }),
          });
          btn.textContent = "测通中...";
          let testRes = null;
          try {
            testRes = await apiFetch(`/api/agents/${encodeURIComponent(created.agent_id)}/test`, { method: "POST" });
          } catch (testErr) {
            testRes = { ok: false, message: testErr.message || "连通测试请求失败" };
          }
          item.already_registered = true;
          btn.className = "btn-neo btn-neo-soft btn-xs";
          btn.textContent = "已接入";

          const testOk = Boolean(testRes && testRes.ok);
          testPill.className = `discover-test-pill ${testOk ? "is-ok" : "is-fail"}`;
          testPill.textContent = testOk
            ? `已测通${testRes.latency_ms ? `（${testRes.latency_ms}ms）` : ""}`
            : `已接入但未测通：${String((testRes && testRes.message) || "请检查本地引擎状态")}`;

          showToast(
            testOk
              ? `已接入并测通「${created.display_name}」`
              : `已接入「${created.display_name}」，但连通检测未通过`,
            testOk ? "success" : "info"
          );
          await refreshAgentsAndSlots();
        } catch (err) {
          btn.disabled = false;
          btn.textContent = "接入";
          if (err.status === 401 || err.status === 403) {
            showDiscoverError("鉴权令牌已失效，请关闭本窗口并重新从桌面打开软件。");
          }
          showToast(err.message || "接入失败", "error");
        }
      });

      actions.appendChild(btn);
      actions.appendChild(testPill);

      card.appendChild(left);
      card.appendChild(actions);
      box.appendChild(card);
    });
  }

  function renderDownloadedModels(items) {
    const countEl = $("countDownloaded");
    if (countEl) countEl.textContent = `${items.length} 项`;
    const box = $("discoverDownloadedList");
    if (!box) return;
    box.replaceChildren();

    if (!items.length) {
      box.appendChild(createEmptyNotice("未在标准仓库或自定义目录中发现磁盘模型候选。"));
      return;
    }

    items.forEach((item) => {
      const card = document.createElement("div");
      card.className = "discover-item is-downloaded";

      const left = document.createElement("div");
      left.className = "discover-item-left";

      const badge = document.createElement("span");
      badge.className = "discover-badge";
      badge.textContent = String(item.engine || "GGUF").slice(0, 4).toUpperCase();

      const info = document.createElement("div");
      info.className = "discover-info";

      const nameEl = document.createElement("div");
      nameEl.className = "discover-name";
      nameEl.textContent = String(item.display_name || item.model_name || "");

      const pathText = String(item.path || "");
      const pathEl = document.createElement("div");
      pathEl.className = "discover-path";
      pathEl.title = pathText;
      pathEl.textContent = pathText;

      const stepEl = document.createElement("div");
      stepEl.className = "discover-next-step";
      stepEl.textContent = String(item.next_step || "请先在本机引擎中加载该模型，启动服务后重新扫描。");

      info.appendChild(nameEl);
      info.appendChild(pathEl);
      info.appendChild(stepEl);

      left.appendChild(badge);
      left.appendChild(info);

      const actions = document.createElement("div");
      actions.className = "discover-item-actions";

      const rescanBtn = document.createElement("button");
      rescanBtn.type = "button";
      rescanBtn.className = "btn-neo btn-neo-soft btn-xs";
      rescanBtn.textContent = "重新扫描";
      rescanBtn.addEventListener("click", () => runDiscoverLocal());

      actions.appendChild(rescanBtn);

      card.appendChild(left);
      card.appendChild(actions);
      box.appendChild(card);
    });
  }

  function updateDiscoverSummaryUi(summary, allEmpty) {
    const s = summary || {};
    const setNum = (id, val) => {
      const el = $(id);
      if (el) el.textContent = String(Number.isFinite(val) ? val : 0);
    };
    setNum("sumLocalModelCount", s.local_model_count);
    setNum("sumDownloadedCount", s.downloaded_count);
    setNum("sumCliCount", s.cli_count);
    setNum("sumDedicatedCount", s.dedicated_count);

    const emptyBox = $("discoverAllEmptyBox");
    if (emptyBox) {
      emptyBox.classList.toggle("hidden", !allEmpty);
    }
  }

  function setDiscoverLoading(loading) {
    const rescanBtn = $("rescanLocalBtn");
    const addBtn = $("addModelDirBtn");
    const pickBtn = $("pickModelDirBtn");
    const emptyRescanBtn = $("emptyRescanBtn");
    if (rescanBtn) {
      rescanBtn.disabled = loading;
      rescanBtn.textContent = loading ? "扫描中..." : "重新扫描";
    }
    if (addBtn) addBtn.disabled = loading;
    if (pickBtn) pickBtn.disabled = loading;
    if (emptyRescanBtn) emptyRescanBtn.disabled = loading;
  }

  async function runDiscoverLocal() {
    if (state.discoverInFlight) return;
    state.discoverInFlight = true;
    clearDiscoverError();
    setDiscoverLoading(true);
    try {
      const params = new URLSearchParams();
      state.customModelDirs.forEach((dirPath) => {
        params.append("model_dir", dirPath);
      });
      const qs = params.toString();
      const url = qs ? `/api/agents/discover-local?${qs}` : "/api/agents/discover-local";
      const data = await apiFetch(url);

      const localModels = Array.isArray(data.local_models) ? data.local_models : [];
      const downloadedModels = Array.isArray(data.downloaded_models) ? data.downloaded_models : [];
      const officialClis = Array.isArray(data.official_clis) ? data.official_clis : [];
      const dedicatedTools = Array.isArray(data.dedicated_tools) ? data.dedicated_tools : [];
      const sources = Array.isArray(data.sources) ? data.sources : [];
      const summary = data.summary || {
        local_model_count: localModels.length,
        downloaded_count: downloadedModels.length,
        cli_count: officialClis.length,
        dedicated_count: dedicatedTools.length,
      };

      state.discovered = {
        dedicated_tools: dedicatedTools,
        official_clis: officialClis,
        local_models: localModels,
        downloaded_models: downloadedModels,
        sources,
        summary,
      };

      const totalCount =
        (summary.local_model_count || 0) +
        (summary.downloaded_count || 0) +
        (summary.cli_count || 0) +
        (summary.dedicated_count || 0);
      updateDiscoverSummaryUi(summary, totalCount === 0);
      renderDiscoverSources(sources);
      renderDiscoverGroup(
        "discoverModelList",
        "countLocalModel",
        localModels,
        "未检测到运行中的 Ollama (11434) 或 LM Studio (1234) 在线模型"
      );
      renderDownloadedModels(downloadedModels);
      renderDiscoverGroup(
        "discoverCliList",
        "countCli",
        officialClis,
        "未检测到 agy / gemini / claude / codex 官方 CLI"
      );
      renderDiscoverGroup(
        "discoverDedicatedList",
        "countDedicated",
        dedicatedTools,
        "未扫描到 dsh / WorkBuddy 文件或 8787 / 8790 监听端口"
      );
    } catch (err) {
      if (err.status === 401 || err.status === 403) {
        showDiscoverError("鉴权令牌已失效（401/403），请关闭本页并重新从桌面启动软件后再扫描。");
      } else if (err.status === 400) {
        showDiscoverError(`目录校验未通过：${err.message}`);
      } else {
        showDiscoverError(`扫描失败：${err.message || "未知错误"}`);
      }
      showToast(`扫描失败：${err.message || "请查看上方提示"}`, "error");
    } finally {
      state.discoverInFlight = false;
      setDiscoverLoading(false);
    }
  }

  function initLocalDiscoverAndManual() {
    $("rescanLocalBtn").addEventListener("click", () => runDiscoverLocal());
    const addDirBtn = $("addModelDirBtn");
    const dirInput = $("customModelDirInput");
    const pickDirBtn = $("pickModelDirBtn");
    const emptyPickBtn = $("emptyPickDirBtn");
    const emptyRescanBtn = $("emptyRescanBtn");

    if (addDirBtn && dirInput) {
      addDirBtn.addEventListener("click", () => addCustomModelDir(dirInput.value));
      dirInput.addEventListener("keydown", (e) => {
        if (e.key === "Enter") {
          e.preventDefault();
          addCustomModelDir(dirInput.value);
        }
      });
    }
    if (pickDirBtn) {
      pickDirBtn.addEventListener("click", () => pickCustomModelDir(pickDirBtn));
    }
    if (emptyPickBtn) {
      emptyPickBtn.addEventListener("click", () => pickCustomModelDir(emptyPickBtn));
    }
    if (emptyRescanBtn) {
      emptyRescanBtn.addEventListener("click", () => runDiscoverLocal());
    }
    renderCustomModelDirs();
    renderCapCheckboxes("cliCaps", ["text", "coding", "desktop"]);
    renderCapCheckboxes("locCaps", ["text", "reporting"]);

    $("pickFileBtn").addEventListener("click", async () => {
      const btn = $("pickFileBtn");
      btn.disabled = true;
      try {
        const res = await apiFetch("/api/system/pick-file", { method: "POST" });
        if (res.selected && res.file_path) {
          $("cliPath").value = res.file_path;
          if (!$("cliName").value.trim() && res.file_name) {
            $("cliName").value = res.file_name.replace(/\.[^.]+$/, "");
          }
        }
      } catch (err) {
        showToast(err.message, "error");
      } finally {
        btn.disabled = false;
      }
    });

    $("cliForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        const created = await apiFetch("/api/agents", {
          method: "POST",
          body: JSON.stringify({
            display_name: $("cliName").value.trim(),
            adapter_type: "cli_mcp",
            endpoint_config: { command_path: $("cliPath").value.trim(), args: $("cliArgs").value.trim(), timeout_sec: Number($("cliTimeout").value) || 120 },
            capabilities: getSelectedCaps("cliCaps"),
          }),
        });
        $("cliPath").value = "";
        $("cliName").value = "";
        $("cliArgs").value = "";
        showToast(`已添加本地程序「${created.display_name}」`, "success");
        await refreshAgentsAndSlots();
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    $("localForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        const created = await apiFetch("/api/agents", {
          method: "POST",
          body: JSON.stringify({
            display_name: $("locName").value.trim(),
            adapter_type: "local_http",
            endpoint_config: { base_url: $("locBaseUrl").value.trim(), timeout_sec: Number($("locTimeout").value) || 60 },
            capabilities: getSelectedCaps("locCaps"),
          }),
        });
        $("locBaseUrl").value = "";
        $("locName").value = "";
        showToast(`已添加本机服务「${created.display_name}」`, "success");
        await refreshAgentsAndSlots();
      } catch (err) {
        showToast(err.message, "error");
      }
    });
  }

  function toolDisplayName(agent) {
    const prefixes = { web_playwright: "网页端", cli_mcp: "本地 CLI", local_http: "本机服务", official_api: "云端 API" };
    const name = agent.display_name
      .replace(/^(网页端(?: AI)?|本地 CLI|本机服务|云端 API) *[-–—] */i, "")
      .replace(/[（(]免\s*API\s*Key[）)]\s*$/i, "")
      .replace(/^OpenAI Codex CLI$/i, "OpenAI Codex")
      .replace(/^Google Gemini CLI$/i, "Google Gemini")
      .trim();
    return prefixes[agent.adapter_type] ? `${prefixes[agent.adapter_type]} - ${name}` : name;
  }

  function toolQuotaSource(agent) {
    const config = agent.endpoint_config || {};
    if (agent.adapter_type === "web_playwright") {
      return "该平台网页端登录账号的额度，由账号方案决定";
    }
    if (agent.adapter_type === "official_api") {
      let host = "";
      try { host = new URL(config.base_url).host; } catch {}
      return host ? `API 接入方 ${host} · 按该服务的账号或密钥计量` : "按所配置 API 服务的账号或密钥计量";
    }
    if (agent.adapter_type === "local_http") {
      return "由本机服务处理。若服务转接云端，由下游服务计量";
    }
    if (agent.adapter_type === "cli_mcp") {
      const command = String(config.command_path || "").split(/[\\/]/).pop().replace(/\.(exe|cmd|bat|ps1)$/i, "").toLowerCase();
      const known = { codex: "OpenAI Codex", gemini: "Google Gemini", claude: "Claude Code", agy: "Antigravity", antigravity: "Antigravity" };
      if (command === "ollama") return "Ollama 本机引擎。若选用云端模型，由 Ollama 账号计量";
      if (Object.hasOwn(known, command)) return `${known[command]} 的 CLI 认证配置，可能使用登录账号或 API 凭据`;
      return "由本机工具的登录账号或凭据决定，具体来源请在该工具中查看";
    }
    return "来源待核实";
  }

  $("headerStats").addEventListener("click", () => {
    const list = $("quotaList");
    list.replaceChildren();
    for (const agent of state.allAgents) {
      const row = document.createElement("div");
      const name = document.createElement("dt");
      const source = document.createElement("dd");
      name.textContent = toolDisplayName(agent);
      source.textContent = toolQuotaSource(agent);
      row.append(name, source);
      list.append(row);
    }
    const dialog = $("quotaDialog");
    dialog.showModal();
  });

  // -------- 执行工具矩阵舱渲染（支持跨区拖拽 + FLIP） --------
  function renderAgents(withFlip = false) {
    const listEl = $("agentList");
    const emptyEl = $("agentEmptyState");

    const total = state.allAgents.length;
    const okCount = state.allAgents.filter((a) => a.status === "idle" && a.last_test_ok === true).length;
    $("headerStats").textContent = `已接入 ${total} 个 · 可用 ${okCount} 个`;

    const doRender = () => {
      if (!state.agents.length) {
        listEl.innerHTML = "";
        emptyEl.classList.remove("hidden");
        return;
      }
      emptyEl.classList.add("hidden");

      listEl.innerHTML = state.agents
        .map((a) => {
          const statusCls = a.status === "disabled" ? "disabled" : a.status === "cooldown" ? "cooldown" : "idle";
          const healthText = a.last_test_ok === true ? "就绪" : a.last_test_ok === false ? "待检查" : "未测";
          const healthCls = a.last_test_ok === true ? "ok" : "";
          const name = toolDisplayName(a);
          const labels = new Set((a.capabilities || []).map(c => CAP_LABEL_MAP[c] || c));
          const capsHtml = [...labels]
            .map(label => `<span class="cap-tag">${escHtml(label)}</span>`)
            .join("");

          return `
          <div class="tool-chip-card ${a.status === "disabled" ? "is-disabled" : ""}" draggable="true" data-drag-agent="${escHtml(a.agent_id)}" data-flip-id="tool-${escHtml(a.agent_id)}">
            <div class="tool-chip-top">
              <span class="status-dot ${statusCls}"></span>
              <div class="tool-chip-name" title="${escHtml(name)}">${escHtml(name)}</div>
            </div>
            <div class="agent-mini-caps">${capsHtml}</div>
            <div class="tool-chip-actions">
              <span class="health-chip ${healthCls}">${escHtml(healthText)}</span>
              <div class="mini-btn-group">
                <button type="button" class="btn-neo btn-neo-soft btn-xs" data-act="test" data-id="${escHtml(a.agent_id)}">测通</button>
                <button type="button" class="btn-neo btn-neo-soft btn-xs" data-act="toggle" data-id="${escHtml(a.agent_id)}">${a.status === "disabled" ? "启" : "停"}</button>
                <button type="button" class="btn-neo btn-neo-danger btn-xs" data-act="delete" data-id="${escHtml(a.agent_id)}">删</button>
              </div>
            </div>
          </div>`;
        })
        .join("");

      listEl.querySelectorAll(".tool-chip-card").forEach((card) => {
        card.addEventListener("dragstart", (e) => {
          state.dragPayload = { type: "agent", agentId: card.dataset.dragAgent };
          e.dataTransfer.effectAllowed = "copy";
          e.dataTransfer.setData("text/plain", `agent:${card.dataset.dragAgent}`);
        });
        card.addEventListener("dragend", () => {
          state.dragPayload = null;
          clearSlotDropHighlights();
        });
      });

      listEl.querySelectorAll("[data-act]").forEach((btn) => {
        btn.addEventListener("click", (e) => {
          e.stopPropagation();
          const agent = state.allAgents.find((x) => x.agent_id === btn.dataset.id);
          if (!agent) return;
          if (btn.dataset.act === "test") handleTestAgent(agent, btn);
          if (btn.dataset.act === "toggle") handleToggleAgent(agent);
          if (btn.dataset.act === "delete") openDeleteConfirm(agent);
        });
      });
    };

    if (withFlip) {
      FLIP.run("#agentList .tool-chip-card", doRender, { duration: 300 });
    } else {
      doRender();
    }
  }

  function initAutoMatchDrag() {
    const autoCard = document.querySelector(".tool-chip-auto");
    if (!autoCard) return;
    autoCard.addEventListener("dragstart", (e) => {
      state.dragPayload = { type: "agent", agentId: "__auto__" };
      e.dataTransfer.effectAllowed = "copy";
      e.dataTransfer.setData("text/plain", "agent:__auto__");
    });
    autoCard.addEventListener("dragend", () => {
      state.dragPayload = null;
      clearSlotDropHighlights();
    });
  }

  async function loadAgents(withFlip = false) {
    const qs = state.filterCap !== "all" ? `?capability=${encodeURIComponent(state.filterCap)}` : "";
    const [filteredData, allData] = await Promise.all([
      apiFetch(`/api/agents${qs}`),
      state.filterCap === "all" ? Promise.resolve(null) : apiFetch("/api/agents"),
    ]);
    state.agents = filteredData.agents || [];
    state.allAgents = allData ? allData.agents || [] : state.agents;
    renderAgents(withFlip);
  }

  async function refreshAgentsAndSlots() {
    await loadAgents();
    renderSlots(false);
    renderPipelineView();
  }

  async function handleTestAgent(agent, btn) {
    btn.disabled = true;
    btn.textContent = "...";
    try {
      const res = await apiFetch(`/api/agents/${encodeURIComponent(agent.agent_id)}/test`, { method: "POST" });
      showToast(res.ok ? `「${agent.display_name}」${res.message}` : `「${agent.display_name}」${res.message}`, res.ok ? "success" : "error", 4800);
      await loadAgents();
    } catch (err) {
      showToast(err.message, "error");
    } finally {
      btn.disabled = false;
      btn.textContent = "测通";
    }
  }

  async function handleToggleAgent(agent) {
    const nextStatus = agent.status === "disabled" ? "idle" : "disabled";
    try {
      await apiFetch(`/api/agents/${encodeURIComponent(agent.agent_id)}/status`, {
        method: "PATCH",
        body: JSON.stringify({ status: nextStatus }),
      });
      await refreshAgentsAndSlots();
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  function openDeleteConfirm(agent) {
    state.pendingDeleteId = agent.agent_id;
    $("confirmTitle").textContent = `删除「${agent.display_name}」？`;
    $("confirmMessage").textContent = "删除后已指派给该工具的步骤将自动回退为「自动分配（按能力匹配）」。";
    $("confirmModal").classList.remove("hidden");
  }

  function initConfirmModal() {
    const close = () => {
      state.pendingDeleteId = null;
      $("confirmModal").classList.add("hidden");
    };
    $("confirmCancelBtn").addEventListener("click", close);
    $("confirmModal").addEventListener("click", (e) => {
      if (e.target === $("confirmModal")) close();
    });
    $("confirmOkBtn").addEventListener("click", async () => {
      if (!state.pendingDeleteId) return;
      try {
        await apiFetch(`/api/agents/${encodeURIComponent(state.pendingDeleteId)}`, { method: "DELETE" });
        close();
        showToast("已删除该工具", "success");
        await refreshAgentsAndSlots();
      } catch (err) {
        showToast(err.message, "error");
      }
    });
  }

  // -------- 第三层渐进式披露：侧滑深度抽屉（编辑岗位提示词 / SQLite 历史与日志） --------
  function switchDrawerTab(tab) {
    document.querySelectorAll("[data-drawer-tab]").forEach((b) => {
      b.classList.toggle("active", b.dataset.drawerTab === tab);
    });
    $("drawerPanePrompt").classList.toggle("active", tab === "prompt");
    $("drawerPaneLogs").classList.toggle("active", tab === "logs");
  }

  async function openDetailDrawer(slot, initialTab = "prompt") {
    $("detailDrawerBackdrop").classList.remove("hidden");
    $("drawerTitle").textContent = `${slot.role_name || "步骤"} · 深度配置`;
    $("drawerSubtitle").textContent = `步骤序号：0${slot.step_order} · 按需披露，不占用主界面网格`;
    switchDrawerTab(initialTab);

    // 加载岗位提示词
    const sp = slot.skill_path || "skills_builtin/01_requirement_analyst.md";
    state.drawerSkillPath = sp;
    $("drawerSkillPath").textContent = sp;
    $("drawerPromptEditor").value = "正在读取岗位提示词...";
    apiFetch(`/api/workflows/skill-content?skill_path=${encodeURIComponent(sp)}`)
      .then((res) => {
        $("drawerPromptEditor").value = res.content || "";
      })
      .catch((err) => {
        $("drawerPromptEditor").value = `读取失败：${err.message}`;
      });

    // 加载步骤日志与 SQLite 历史任务
    const stepLogs = (state.activeTaskData?.logs || []).filter((l) => !slot.slot_id || l.slot_id === slot.slot_id);
    $("drawerStepLogs").textContent = JSON.stringify(stepLogs, null, 2);
    apiFetch("/api/tasks?limit=15")
      .then((res) => {
        $("drawerHistoryList").textContent = JSON.stringify(res.tasks || [], null, 2);
      })
      .catch(() => {
        $("drawerHistoryList").textContent = "[]";
      });
  }

  function initDetailDrawer() {
    const close = () => $("detailDrawerBackdrop").classList.add("hidden");
    $("closeDrawerBtn").addEventListener("click", close);
    $("detailDrawerBackdrop").addEventListener("click", (e) => {
      if (e.target === $("detailDrawerBackdrop")) close();
    });
    document.querySelectorAll("[data-drawer-tab]").forEach((btn) => {
      btn.addEventListener("click", () => switchDrawerTab(btn.dataset.drawerTab));
    });
    $("saveDrawerPromptBtn").addEventListener("click", async () => {
      const content = $("drawerPromptEditor").value.trim();
      if (!state.drawerSkillPath || !content) return;
      const btn = $("saveDrawerPromptBtn");
      btn.disabled = true;
      btn.textContent = "保存中...";
      try {
        const res = await apiFetch("/api/workflows/skill-content", {
          method: "PUT",
          body: JSON.stringify({ skill_path: state.drawerSkillPath, content }),
        });
        showToast(res.message || "岗位提示词已保存生效", "success");
      } catch (err) {
        showToast(err.message, "error");
      } finally {
        btn.disabled = false;
        btn.textContent = "保存岗位提示词";
      }
    });
  }

  // -------- 流水线步骤流区：三层渐进式披露 + 全链路拖拽 + FLIP 丝滑重排 --------
  function clearSlotDropHighlights() {
    document.querySelectorAll(".slot-card").forEach((c) => {
      c.classList.remove("drop-valid", "drop-invalid", "drop-reorder", "is-drop-placeholder");
    });
  }

  async function saveSlotsSilently(showNotice = false) {
    const normalized = state.slots.map((s, i) => ({
      slot_id: s.slot_id || null,
      step_order: i + 1,
      role_name: (s.role_name || `步骤 ${i + 1}`).trim(),
      bots: s.bots || [],
      bound_agent_id: s.bound_agent_id || null,
      required_capabilities: s.required_capabilities?.length ? s.required_capabilities : ["text"],
      skill_path: s.skill_path || null,
      require_approval: Boolean(s.ask_popup ?? s.require_approval),
      ask_popup: Boolean(s.ask_popup ?? s.require_approval),
      timeout_skip_sec: Math.max(0, Math.min(3600, Number.isFinite(Number(s.timeout_skip_sec)) ? Number(s.timeout_skip_sec) : 180)),
      enabled: s.enabled !== false,
    }));
    const res = await apiFetch("/api/workflows/slots", {
      method: "PUT",
      body: JSON.stringify({ flow_id: "default", slots: normalized }),
    });
    state.slots = res.slots || [];
    if (showNotice) showToast("步骤排班、弹窗询问与超时自动跳过已保存至 SQLite", "success", 2600);
  }

  async function loadWorkbenchData() {
    const [wf, sk, ag] = await Promise.all([
      apiFetch("/api/workflows/default"),
      apiFetch("/api/workflows/skills"),
      apiFetch("/api/agents"),
    ]);
    state.slots = wf.slots || [];
    state.skills = sk.skills || [];
    state.allAgents = ag.agents || [];
    state.agents =
      state.filterCap === "all"
        ? state.allAgents
        : state.allAgents.filter((a) => (a.capabilities || []).includes(state.filterCap));
    renderAgents(false);
    renderSlots(false);
    renderPipelineView();
  }

  function renderSlots(withFlip = true) {
    const box = $("slotsContainer");
    if (!box) return;

    const flipTargets = "#devBentoGrid > .neo-card, #slotsContainer .slot-card";
    if (withFlip) FLIP.capture(flipTargets);

    if (!state.slots.length) {
      box.innerHTML = `<div class="scan-empty">还没有步骤，点击右上角「+ 添加步骤」开始。</div>`;
      if (withFlip) FLIP.play(flipTargets, { duration: 340 });
      return;
    }

    const botRow = bot => `<div data-bot><input maxlength="500" placeholder="分工职责" value="${escHtml(bot.duty || "")}"><select><option value="">沿用岗位工具</option>${state.allAgents.map(a => `<option value="${escHtml(a.agent_id)}" ${a.agent_id === bot.agent_id ? "selected" : ""}>${escHtml(toolDisplayName(a))}</option>`).join("")}</select><button type="button" data-delete-bot>移除</button></div>`;
    const agentOptions = (selectedId) => {
      const base = `<option value="">自动分配（按能力匹配）</option>`;
      return (
        base +
        state.allAgents
          .map(
            (a) =>
              `<option value="${escHtml(a.agent_id)}" ${a.agent_id === selectedId ? "selected" : ""}>${escHtml(toolDisplayName(a))}</option>`
          )
          .join("")
      );
    };

    const skillOptions = (selectedPath) => {
      const base = `<option value="">不使用岗位说明书</option>`;
      const hasCustom = selectedPath && !state.skills.some((s) => s.skill_path === selectedPath);
      const customOpt = hasCustom ? `<option value="${escHtml(selectedPath)}" selected>${escHtml(selectedPath)}</option>` : "";
      return (
        base +
        customOpt +
        state.skills
          .map(
            (s) =>
              `<option value="${escHtml(s.skill_path)}" ${s.skill_path === selectedPath ? "selected" : ""}>${escHtml(s.name)}</option>`
          )
          .join("")
      );
    };

    box.innerHTML = state.slots
      .map((slot, idx) => {
        const flipKey = slot.slot_id || `temp_slot_${idx}`;
        const isExpanded = state.expandedSlotIds.has(flipKey);
        const boundAgent = slot.bound_agent_id ? state.allAgents.find((a) => a.agent_id === slot.bound_agent_id) : null;
        const toolBadgeText = boundAgent ? boundAgent.display_name : "自动分配（按能力匹配）";
        const reqSet = new Set(slot.required_capabilities?.length ? slot.required_capabilities : ["text"]);
        const capChips = CAPABILITIES.map(
          (c) => `
          <label class="slot-cap-chip ${reqSet.has(c.key) ? "active" : ""}" data-cap-key="${c.key}">
            <input type="checkbox" value="${c.key}" ${reqSet.has(c.key) ? "checked" : ""} />
            <span>${c.label}</span>
          </label>`
        ).join("");

        const isActiveStep = state.activeTaskData && state.activeTaskData.current_slot_id === slot.slot_id && state.activeTaskStatus === "running";
        const dotCls = isActiveStep ? "cooldown" : "idle";
        const numStr = String(idx + 1).padStart(2, "0");

        return `
        <article class="slot-card ${isExpanded ? "is-expanded" : ""}" draggable="true" data-slot-idx="${idx}" data-flip-id="slot-${escHtml(flipKey)}">
          <div class="slot-drag-handle" title="按住拖动调整步骤先后顺序">⋮⋮</div>
          <div class="slot-main">
            <!-- 第一层（默认极简 3 要素：序号+岗位名、执行工具徽章、状态灯+展开开关） -->
            <div class="slot-layer1-head" data-toggle-expand="${escHtml(flipKey)}">
              <div class="slot-layer1-left">
                <span class="slot-num-badge">${numStr}</span>
                <span class="slot-role-title">${escHtml(slot.role_name)}</span>
                <span class="status-dot ${dotCls}" title="当前节点状态"></span>
              </div>
              <button type="button" class="slot-expand-btn" data-toggle-expand="${escHtml(flipKey)}">
                ${isExpanded ? "收起 ▴" : "展开配置 ▾"}
              </button>
            </div>

            <div class="slot-layer1-meta">
              <span class="slot-tool-pill" data-flip-id="tool-pill-${escHtml(flipKey)}">${escHtml(toolBadgeText)}</span>
              ${slot.require_approval ? `<span class="slot-approval-chip">手机确认放行</span>` : ""}
            </div>

            <!-- 第二层（点击展开：核心配置表单） -->
            <div class="slot-layer2-body ${isExpanded ? "" : "hidden"}">
              <div class="form-row">
                <label>岗位名称</label>
                <input class="neu-input neu-input-sm" data-field="role_name" value="${escHtml(slot.role_name)}" placeholder="岗位名称" />
              </div>

              <div class="slot-dropzone">
                <div class="slot-dropzone-label">执行工具</div>
                <select class="neu-input neu-input-sm" data-field="bound_agent_id" aria-label="执行工具">${agentOptions(slot.bound_agent_id)}</select>
              </div>

              <details class="form-row">
                <summary>并行分工（${(slot.bots || []).length}）</summary>
                <p>每行一项职责，最多八项，同时执行三项。留空沿用岗位工具，负责人汇总结果。</p>
                <div data-bot-rows>${(slot.bots || []).map(bot => botRow(bot)).join("")}</div>
                <button type="button" data-add-bot>添加分工</button>
                <button type="button" data-save-bots>保存分工</button>
              </details>
              <div class="form-row">
                <label>步骤指南（岗位说明书）</label>
                <select class="neu-input neu-input-sm" data-field="skill_path">${skillOptions(slot.skill_path)}</select>
              </div>

              <div class="form-row">
                <label>所需能力（多选物理按键）</label>
                <div class="slot-caps-row">${capChips}</div>
              </div>

              <div class="slot-approval-row">
                <label class="approval-toggle" title="关闭后流水线运行将自动跳过此步骤直接向后接力">
                  <input type="checkbox" data-field="enabled" ${slot.enabled !== false ? "checked" : ""} />
                  <span>${slot.enabled !== false ? "启用本步" : "已停用（自动跳过）"}</span>
                </label>
                <label class="approval-toggle">
                  <input type="checkbox" data-field="require_approval" ${(slot.ask_popup ?? slot.require_approval) ? "checked" : ""} />
                  <span>完成后需手机确认放行（推送 3 按钮弹窗）</span>
                </label>
                <div class="slot-timeout-box" title="开启弹窗询问时，超过该秒数未点按钮将自动跳过继续推进；填 0 表示不自动跳过">
                  <span class="timeout-label">超时跳过</span>
                  <input type="number" min="0" max="3600" step="10" class="neu-input neu-input-xs" data-field="timeout_skip_sec" value="${Number.isFinite(Number(slot.timeout_skip_sec)) ? Number(slot.timeout_skip_sec) : 180}" />
                  <span class="timeout-unit">秒</span>
                </div>
                <div class="mini-btn-group">
                  <button type="button" class="btn-neo btn-neo-soft btn-xs" data-move="up" ${idx === 0 ? "disabled" : ""}>前移</button>
                  <button type="button" class="btn-neo btn-neo-soft btn-xs" data-move="down" ${idx === state.slots.length - 1 ? "disabled" : ""}>后移</button>
                  <button type="button" class="btn-neo btn-neo-danger btn-xs" data-remove="1" ${state.slots.length <= 1 ? "disabled" : ""}>删除</button>
                </div>
              </div>

              <!-- 第三层触发按钮（侧滑抽屉：编辑岗位提示词 / SQLite 详细日志） -->
              <div class="slot-layer3-bar">
                <button type="button" class="btn-neo btn-neo-soft btn-xs" data-drawer="prompt">编辑岗位提示词 →</button>
                <button type="button" class="btn-neo btn-neo-soft btn-xs" data-drawer="logs">查看该步详细日志 / SQLite 历史</button>
              </div>
            </div>
          </div>
        </article>`;
      })
      .join("");

    // 绑定三层渐进式披露、全链路拖拽、FLIP 与自动同步
    box.querySelectorAll(".slot-card").forEach((card) => {
      const idx = Number(card.dataset.slotIdx);
      const slot = state.slots[idx];
      const flipKey = slot.slot_id || `temp_slot_${idx}`;

      // 渐进式展开/收起（触发 FLIP 平滑网格让位）
      card.querySelectorAll("[data-toggle-expand]").forEach((el) => {
        el.addEventListener("click", (e) => {
          e.stopPropagation();
          if (state.expandedSlotIds.has(flipKey)) state.expandedSlotIds.delete(flipKey);
          else state.expandedSlotIds.add(flipKey);
          renderSlots(true);
        });
      });

      // 拖拽排序（支持拖拽左侧手柄或整张折叠卡片）
      card.addEventListener("dragstart", (e) => {
        if (e.target.closest("input, select, button, label")) {
          e.preventDefault();
          return;
        }
        const slotsBox = $("workflowSlots");
        const curIdx = Array.from(slotsBox.querySelectorAll(".slot-card")).indexOf(card);
        state.dragPayload = {
          type: "slot",
          index: curIdx >= 0 ? curIdx : idx,
          startIndex: curIdx >= 0 ? curIdx : idx,
          slotKey: card.getAttribute("data-flip-id") || "",
          moved: false,
        };
        card.classList.add("dragging", "is-dragging-morph");
        slotsBox.classList.add("is-dragging-slots");
        e.dataTransfer.effectAllowed = "move";
        e.dataTransfer.setData("text/plain", `slot:${state.dragPayload.index}`);
      });

      card.addEventListener("dragend", async () => {
        const slotsBox = $("workflowSlots");
        const payload = state.dragPayload;
        const settledKey = payload && payload.type === "slot" ? payload.slotKey : "";
        const didMove = Boolean(payload && payload.type === "slot" && payload.moved);
        card.classList.remove("dragging", "is-dragging-morph", "is-drop-placeholder");
        slotsBox.classList.remove("is-dragging-slots");
        state.dragPayload = null;
        clearSlotDropHighlights();

        if (didMove) {
          renderSlots(false);
          renderPipelineView();
          const settledEl = settledKey ? slotsBox.querySelector(`[data-flip-id="${CSS.escape(settledKey)}"]`) : null;
          if (settledEl) {
            settledEl.classList.add("is-spring-settling");
            setTimeout(() => settledEl.classList.remove("is-spring-settling"), 260);
          }
          await saveSlotsSilently(false).catch(() => {});
          showToast("已调整步骤顺序并同步至后端队列", "info", 2200);
        } else {
          card.classList.add("is-spring-settling");
          setTimeout(() => card.classList.remove("is-spring-settling"), 260);
        }
      });

      card.addEventListener("dragover", (e) => {
        e.preventDefault();
        if (!state.dragPayload) return;
        if (state.dragPayload.type === "slot") {
          const slotsBox = $("workflowSlots");
          const draggingCard = slotsBox.querySelector(".slot-card.is-dragging-morph");
          if (!draggingCard || draggingCard === card) return;

          const rect = card.getBoundingClientRect();
          const allCards = Array.from(slotsBox.querySelectorAll(".slot-card"));
          const fromIdx = allCards.indexOf(draggingCard);
          const toIdx = allCards.indexOf(card);
          if (fromIdx < 0 || toIdx < 0 || fromIdx === toIdx) return;

          // 跨越相邻方格中线时，用 FLIP 硬件加速让位重排
          const midY = rect.top + rect.height / 2;
          const midX = rect.left + rect.width / 2;
          const isVertical = Math.abs(draggingCard.getBoundingClientRect().top - rect.top) > 10;
          const crossed = isVertical
            ? (fromIdx < toIdx ? e.clientY >= midY : e.clientY <= midY)
            : (fromIdx < toIdx ? e.clientX >= midX : e.clientX <= midX);

          card.classList.add("drop-reorder", "is-drop-placeholder");
          if (!crossed) return;

          FLIP.capture("#workflowSlots [data-flip-id]");
          if (fromIdx < toIdx) {
            slotsBox.insertBefore(draggingCard, card.nextSibling);
          } else {
            slotsBox.insertBefore(draggingCard, card);
          }
          const [movedSlot] = state.slots.splice(fromIdx, 1);
          state.slots.splice(toIdx, 0, movedSlot);
          state.dragPayload.index = toIdx;
          state.dragPayload.moved = true;

          // 实时刷新可见序号标签
          slotsBox.querySelectorAll(".slot-card").forEach((el, i) => {
            const badge = el.querySelector(".slot-num-badge");
            if (badge) badge.textContent = String(i + 1).padStart(2, "0");
          });

          FLIP.play("#workflowSlots [data-flip-id]", {
            duration: 220,
            easing: "cubic-bezier(0.22, 1, 0.36, 1)",
          });
          return;
        }
        if (state.dragPayload.type === "agent") {
          const check = checkAgentCompatibility(state.dragPayload.agentId, state.slots[idx].required_capabilities);
          card.classList.toggle("drop-valid", check.ok);
          card.classList.toggle("drop-invalid", !check.ok);
        }
      });

      card.addEventListener("dragleave", () => {
        card.classList.remove("drop-valid", "drop-invalid", "drop-reorder", "is-drop-placeholder");
      });

      card.addEventListener("drop", async (e) => {
        e.preventDefault();
        clearSlotDropHighlights();
        const payload = state.dragPayload;
        if (!payload) return;

        if (payload.type === "slot") {
          // 顺序已在 dragover 跨越中线时通过 FLIP 实时交换；若未跨越但直接松手在目标卡片上，补齐交换
          const slotsBox = $("workflowSlots");
          const draggingCard = slotsBox.querySelector(".slot-card.is-dragging-morph");
          const allCards = Array.from(slotsBox.querySelectorAll(".slot-card"));
          const fromIdx = draggingCard ? allCards.indexOf(draggingCard) : payload.index;
          const toIdx = allCards.indexOf(card);
          if (fromIdx >= 0 && toIdx >= 0 && fromIdx !== toIdx) {
            const [moved] = state.slots.splice(fromIdx, 1);
            state.slots.splice(toIdx, 0, moved);
            payload.moved = true;
          }
          return;
        }

        if (payload.type === "agent") {
          if (payload.agentId === "__auto__") {
            state.slots[idx].bound_agent_id = null;
            renderSlots(true);
            renderPipelineView();
            await saveSlotsSilently(false).catch(() => {});
            showToast(`步骤 0${idx + 1} 已切换为「自动分配（按能力匹配）」`, "info", 2400);
            return;
          }
          const check = checkAgentCompatibility(payload.agentId, state.slots[idx].required_capabilities);
          if (!check.ok) {
            showToast(check.reason, "error", 4200);
            return;
          }
          state.slots[idx].bound_agent_id = payload.agentId;
          renderSlots(true);
          renderPipelineView();
          await saveSlotsSilently(false).catch(() => {});
          showToast(`已将「${check.agent.display_name}」吸附指派到步骤 0${idx + 1}`, "success", 2600);
        }
      });

      // Layer 2 表单联动
      card.querySelector('[data-field="role_name"]').addEventListener("input", (e) => {
        state.slots[idx].role_name = e.target.value;
        card.querySelector(".slot-role-title").textContent = e.target.value || `步骤 ${idx + 1}`;
      });

      const rows = card.querySelector("[data-bot-rows]");
      card.querySelector("[data-add-bot]").onclick = () => {
        if (rows.children.length < 8) rows.insertAdjacentHTML("beforeend", botRow({}));
      };
      rows.onclick = e => {
        if (e.target.closest("[data-delete-bot]")) e.target.closest("[data-bot]").remove();
      };
      card.querySelector("[data-save-bots]").onclick = async () => {
        const bots = Array.from(rows.children, row => ({
          duty: row.querySelector("input").value.trim(),
          agent_id: row.querySelector("select").value || null,
        }));
        if (bots.some(b => !b.duty)) return showToast("请填写每项分工职责", "error");
        const previous = state.slots[idx].bots;
        state.slots[idx].bots = bots;
        try {
          await saveSlotsSilently();
          renderSlots(true);
          showToast("并行分工已保存", "success");
        } catch (err) {
          state.slots[idx].bots = previous;
          showToast(err.message, "error");
        }
      };
      card.querySelector('[data-field="bound_agent_id"]').addEventListener("change", async (e) => {
        const chosen = e.target.value || null;
        if (chosen) {
          const check = checkAgentCompatibility(chosen, state.slots[idx].required_capabilities);
          if (!check.ok) {
            showToast(check.reason, "error", 4200);
            e.target.value = state.slots[idx].bound_agent_id || "";
            return;
          }
        }
        state.slots[idx].bound_agent_id = chosen;
        renderSlots(true);
        renderPipelineView();
        await saveSlotsSilently(false).catch(() => {});
      });

      card.querySelector('[data-field="skill_path"]').addEventListener("change", async (e) => {
        state.slots[idx].skill_path = e.target.value || null;
        await saveSlotsSilently(false).catch(() => {});
      });

      const enabledInp = card.querySelector('[data-field="enabled"]');
      if (enabledInp) {
        enabledInp.addEventListener("change", async (e) => {
          state.slots[idx].enabled = e.target.checked;
          renderSlots(false);
          renderPipelineView();
          await saveSlotsSilently(false).catch(() => {});
        });
      }

      card.querySelector('[data-field="require_approval"]').addEventListener("change", async (e) => {
        state.slots[idx].require_approval = e.target.checked;
        state.slots[idx].ask_popup = e.target.checked;
        renderSlots(false);
        await saveSlotsSilently(false).catch(() => {});
      });

      const timeoutInp = card.querySelector('[data-field="timeout_skip_sec"]');
      if (timeoutInp) {
        timeoutInp.addEventListener("change", async (e) => {
          const val = Math.max(0, Math.min(3600, parseInt(e.target.value, 10) || 0));
          e.target.value = String(val);
          state.slots[idx].timeout_skip_sec = val;
          await saveSlotsSilently(false).catch(() => {});
        });
      }

      card.querySelectorAll(".slot-cap-chip input").forEach((chk) => {
        chk.addEventListener("change", async () => {
          const selected = Array.from(card.querySelectorAll(".slot-cap-chip input:checked")).map((i) => i.value);
          const nextCaps = selected.length ? selected : ["text"];
          state.slots[idx].required_capabilities = nextCaps;
          if (state.slots[idx].bound_agent_id) {
            const check = checkAgentCompatibility(state.slots[idx].bound_agent_id, nextCaps);
            if (!check.ok) {
              state.slots[idx].bound_agent_id = null;
              showToast("所需能力变更后原工具不匹配，已自动切回「自动分配」", "info", 3200);
            }
          }
          renderSlots(false);
          await saveSlotsSilently(false).catch(() => {});
        });
      });

      card.querySelector('[data-move="up"]').addEventListener("click", async () => {
        if (idx <= 0) return;
        [state.slots[idx - 1], state.slots[idx]] = [state.slots[idx], state.slots[idx - 1]];
        renderSlots(true);
        renderPipelineView();
        await saveSlotsSilently(false).catch(() => {});
      });

      card.querySelector('[data-move="down"]').addEventListener("click", async () => {
        if (idx >= state.slots.length - 1) return;
        [state.slots[idx + 1], state.slots[idx]] = [state.slots[idx], state.slots[idx + 1]];
        renderSlots(true);
        renderPipelineView();
        await saveSlotsSilently(false).catch(() => {});
      });

      card.querySelector('[data-remove="1"]').addEventListener("click", async () => {
        if (state.slots.length <= 1) return;
        state.slots.splice(idx, 1);
        renderSlots(true);
        renderPipelineView();
        await saveSlotsSilently(false).catch(() => {});
      });

      // Layer 3 抽屉入口
      card.querySelectorAll("[data-drawer]").forEach((btn) => {
        btn.addEventListener("click", () => openDetailDrawer(state.slots[idx], btn.dataset.drawer));
      });
    });

    if (withFlip) FLIP.play(flipTargets, { duration: 360 });
  }

  function setCanvasLocked(locked) {
    $("canvasLockOverlay").classList.toggle("hidden", !locked);
    $("addSlotBtn").disabled = locked;
    $("saveSlotsBtn").disabled = locked;
  }

  function updateHeroStatus(status) {
    state.activeTaskStatus = status;
    const pill = $("heroStatusPill");
    pill.className = "neo-status-pill";
    const map = {
      idle: { text: "待命", cls: "" },
      queued: { text: "准备中", cls: "is-running" },
      running: { text: "执行中", cls: "is-running" },
      waiting_approval: { text: "等待手机放行", cls: "is-waiting" },
      completed: { text: "已完成", cls: "is-done" },
      stopped: { text: "已停止", cls: "is-stopped" },
      failed: { text: "执行异常", cls: "is-error" },
    };
    const item = map[status] || { text: status, cls: "" };
    pill.textContent = item.text;
    if (item.cls) pill.classList.add(item.cls);

    const active = ["queued", "running", "waiting_approval"].includes(status);
    setCanvasLocked(active);
    $("forceStopTaskBtn").classList.toggle("hidden", !active);
    $("approveTaskBtn").classList.toggle("hidden", status !== "waiting_approval");
    syncTaskControlButtons();
  }

  function initWorkbench() {
    $("toggleAllStepsBtn").addEventListener("click", () => {
      const allExpanded = state.slots.length > 0 && state.slots.every((s, i) => state.expandedSlotIds.has(s.slot_id || `temp_slot_${i}`));
      if (allExpanded) {
        state.expandedSlotIds.clear();
      } else {
        state.slots.forEach((s, i) => state.expandedSlotIds.add(s.slot_id || `temp_slot_${i}`));
      }
      renderSlots(true);
    });

    $("addSlotBtn").addEventListener("click", () => {
      const newKey = `slot_custom_${Date.now()}`;
      state.slots.push({
        slot_id: newKey,
        step_order: state.slots.length + 1,
        role_name: `自定义岗位 ${state.slots.length + 1}`,
        bound_agent_id: null,
        required_capabilities: ["text"],
        skill_path: "skills_builtin/02_worker.md",
        require_approval: false,
      });
      state.expandedSlotIds.add(newKey);
      renderSlots(true);
      renderPipelineView();
    });

    $("saveSlotsBtn").addEventListener("click", async () => {
      const btn = $("saveSlotsBtn");
      btn.disabled = true;
      btn.textContent = "保存中...";
      try {
        await saveSlotsSilently(true);
        renderSlots(false);
        renderPipelineView();
      } catch (err) {
        showToast(err.message, "error");
      } finally {
        btn.disabled = false;
        btn.textContent = "保存排班";
      }
    });

    $("plDispatchBtn").addEventListener("click", async () => {
      const prompt = $("plPromptInput").value.trim();
      if (!prompt) {
        showToast("请先输入任务需求", "error");
        $("plPromptInput").focus();
        return;
      }
      try {
        const res = await apiFetch("/api/tasks/run", {
          method: "POST",
          body: JSON.stringify({
            prompt,
            flow_id: "default",
            extra_input: $("plExtraInput").value.trim(),
          }),
        });
        state.activeTaskId = res.task_id;
        updateHeroStatus("running");
        showToast(state.viewMode === "pipeline" ? "任务总管已一键派活，正在接力施工" : `任务 ${res.task_id} 已开始执行 (v${res.version})`, "success", 2800);
        startTaskPolling(res.task_id);
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    $("approveTaskBtn").addEventListener("click", async () => {
      if (!state.activeTaskId) return;
      try {
        const res = await apiFetch(`/api/tasks/${encodeURIComponent(state.activeTaskId)}/approve`, { method: "POST" });
        showToast(res.message || "已拍板放行，继续执行下一棒", "success");
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    $("forceStopTaskBtn").addEventListener("click", async () => {
      if (!state.activeTaskId) return;
      try {
        const res = await apiFetch(`/api/tasks/${encodeURIComponent(state.activeTaskId)}/force-stop`, { method: "POST" });
        showToast(res.message || "任务已紧急停止", "info", 3400);
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    $("plCopyDeliverableBtn").addEventListener("click", async () => {
      const text = state.latestDeliverable || state.activeTaskData?.summary || "";
      if (!text.trim()) {
        showToast("暂无可复制的内容", "info");
        return;
      }
      try {
        await navigator.clipboard.writeText(text);
        showToast("成果已复制到剪贴板", "success", 2400);
      } catch {
        const ta = document.createElement("textarea");
        ta.value = text;
        document.body.appendChild(ta);
        ta.select();
        document.execCommand("copy");
        ta.remove();
        showToast("成果已复制", "success", 2400);
      }
    });
  }

  function renderTimeline(logs) {
    const box = $("liveTaskLogs");
    if (!logs || !logs.length) {
      box.innerHTML = `<div class="timeline-empty">任务已启动，正在执行第一步...</div>`;
      return;
    }
    box.innerHTML = logs
      .map((l) => {
        const st = String(l.status || "").toLowerCase();
        const summary = String(l.summary || "");
        let cls = "";
        if (summary.includes("顶班") || summary.includes("切换") || st.includes("fallback")) cls = "status-fallback";
        else if (st.includes("wait") || st.includes("approval")) cls = "status-waiting";
        else if (st.includes("fail") || st.includes("error") || st.includes("stop")) cls = "status-error";
        else if (st.includes("done") || st.includes("ok") || st.includes("complete")) cls = "status-done";
        const latency = l.duration_ms ? `<span class="timeline-latency">${l.duration_ms}ms</span>` : "";
        return `
        <div class="timeline-item ${cls}">
          <div class="timeline-top">
            <span class="timeline-status">[${escHtml(l.status || "INFO")}]</span>
            ${latency}
          </div>
          <div class="timeline-summary">${escHtml(summary)}</div>
        </div>`;
      })
      .join("");
    box.scrollTop = box.scrollHeight;
  }

  function applyTaskDetailToViews(data) {
    if (!data) return;
    state.activeTaskId = data.task_id;
    state.activeTaskData = data;
    if ($("liveTaskBadge")) {
      $("liveTaskBadge").textContent = `${data.task_id} · status=${data.status} · v${data.version} · lock=${data.lock_state}${data.author_agent ? ` · author=${data.author_agent}` : ""}`;
    }
    updateHeroStatus(data.status);
    renderTimeline(data.logs || []);
    state.latestDeliverable = data.deliverable || "";
    $("devRawLogs").textContent = JSON.stringify(data.logs || [], null, 2);
    if ($("devRawEnvelope")) {
      $("devRawEnvelope").textContent = JSON.stringify(
        { task_id: data.task_id, status: data.status, version: data.version, lock_state: data.lock_state, author_agent: data.author_agent, current_slot_id: data.current_slot_id, envelope: data.envelope || {} },
        null,
        2
      );
    }
    renderPipelineView();
    renderHistoryPanels();
  }

  function startTaskPolling(taskId) {
    clearInterval(state.taskPollTimer);
    loadHistoryTasks().catch(() => {});
    const poll = async () => {
      try {
        const data = await apiFetch(`/api/tasks/${encodeURIComponent(taskId)}`);
        applyTaskDetailToViews(data);

        if (["completed", "stopped", "failed"].includes(data.status)) {
          clearInterval(state.taskPollTimer);
          state.taskPollTimer = null;
          loadAgents().catch(() => {});
          loadHistoryTasks().catch(() => {});
        }
      } catch {}
    };
    poll();
    state.taskPollTimer = setInterval(poll, 1100);
  }

  // -------- 保留历史问题与成果档案区（双视图同步 + 搜索 + 回看 + 再次提问 + 导出 .md + 删除） --------
  function formatHistoryTime(isoStr) {
    if (!isoStr) return "";
    try {
      const d = new Date(isoStr);
      if (Number.isNaN(d.getTime())) return String(isoStr).slice(0, 16);
      const pad = (n) => String(n).padStart(2, "0");
      return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
    } catch {
      return String(isoStr).slice(0, 16);
    }
  }

  async function loadHistoryTasks() {
    try {
      const res = await apiFetch("/api/tasks?limit=80");
      state.historyTasks = res.tasks || [];
      renderHistoryPanels();
    } catch {}
  }

  async function openHistoryTask(taskId) {
    try {
      const data = await apiFetch(`/api/tasks/${encodeURIComponent(taskId)}`);
      applyTaskDetailToViews(data);
      if (["running", "queued", "waiting_approval"].includes(data.status)) {
        startTaskPolling(taskId);
      }
      const targetEl = $("plDeliverableMarkdown");
      if (targetEl && typeof targetEl.scrollIntoView === "function") {
        targetEl.scrollIntoView({ behavior: "smooth", block: "nearest" });
      }
      showToast(`已载入历史问题 ${taskId} 的完整成果与日志`, "info", 2400);
    } catch (err) {
      showToast(`加载历史问题失败：${err.message}`, "error", 3600);
    }
  }

  async function exportHistoryMarkdown(taskId) {
    try {
      const resp = await fetch(`/api/tasks/${encodeURIComponent(taskId)}/export`, {
        headers: { "X-DSH-Token": state.token },
      });
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      const md = await resp.text();
      const blob = new Blob([md], { type: "text/markdown;charset=utf-8" });
      const blobUrl = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = blobUrl;
      a.download = `${taskId}_成果档案.md`;
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(blobUrl), 1500);
      showToast(`已导出 ${taskId}_成果档案.md`, "success", 2600);
    } catch (err) {
      showToast(`导出失败：${err.message}`, "error", 3600);
    }
  }

  function renderHistoryPanels() {
    const q = (state.historyQuery || "").trim().toLowerCase();
    const list = (state.historyTasks || []).filter((item) => {
      if (!q) return true;
      const hay = `${item.original_prompt || ""} ${item.summary || ""} ${item.deliverable_preview || ""} ${item.task_id || ""}`.toLowerCase();
      return hay.includes(q);
    });

    $("plHistoryCountBadge").textContent = `${list.length} 条`;

    const statusBadgeClass = (st) => {
      if (st === "completed") return "badge-mint";
      if (st === "waiting_approval") return "badge-sun";
      if (st === "running" || st === "queued") return "badge-sky";
      if (st === "failed" || st === "stopped") return "badge-coral";
      return "badge-soft";
    };

    const html = !list.length
      ? `<div class="scan-empty">${q ? "没有匹配该关键词的历史问题。" : "暂无历史问题记录，发起第一个任务后将自动永久保留在这里。"}</div>`
      : list
          .map((item) => {
            const isActive = state.activeTaskId === item.task_id;
            const statusText = CM.mapStatus(item.status);
            const promptText = item.original_prompt || "（无题任务）";
            const summaryText = item.summary || item.deliverable_preview || "点击「查看成果」展开详细内容";
            const isBusy = ["running", "queued", "waiting_approval"].includes(item.status);
            const durSec = Number(item.total_duration_ms || 0) > 0 ? ` · ${(Number(item.total_duration_ms) / 1000).toFixed(1)}s` : "";
            return `
            <article class="history-item-card ${isActive ? "active" : ""}" data-history-id="${escHtml(item.task_id)}">
              <div class="history-item-top">
                <span class="neo-badge ${statusBadgeClass(item.status)}">${escHtml(statusText)}</span>
                <span class="history-time">${escHtml(formatHistoryTime(item.updated_at))}${escHtml(durSec)}</span>
              </div>
              <div class="history-item-prompt" title="${escHtml(promptText)}">${escHtml(promptText)}</div>
              <div class="history-item-summary" title="${escHtml(summaryText)}">${escHtml(summaryText)}</div>
              <div class="history-item-actions">
                <button type="button" class="btn-neo btn-neo-sky btn-xs" data-hist-act="view" data-id="${escHtml(item.task_id)}">查看成果</button>
                <button type="button" class="btn-neo btn-neo-soft btn-xs" data-hist-act="reuse" data-id="${escHtml(item.task_id)}">再次提问</button>
                <button type="button" class="btn-neo btn-neo-mint btn-xs" data-hist-act="export" data-id="${escHtml(item.task_id)}">导出 .md</button>
                <button type="button" class="btn-neo btn-neo-danger btn-xs" data-hist-act="delete" data-id="${escHtml(item.task_id)}" ${isBusy ? "disabled" : ""}>删除</button>
              </div>
            </article>`;
          })
          .join("");

    const box = $("plHistoryList");
    box.innerHTML = html;
    box.querySelectorAll("[data-hist-act]").forEach((btn) => {
      btn.addEventListener("click", async (e) => {
        e.stopPropagation();
        const act = btn.dataset.histAct;
        const tid = btn.dataset.id;
        const item = (state.historyTasks || []).find((x) => x.task_id === tid);
        if (!tid || !item) return;

        if (act === "view") {
          await openHistoryTask(tid);
        } else if (act === "reuse") {
          $("plPromptInput").value = item.original_prompt || "";
          $("plExtraInput").value = item.extra_input || "";
          window.scrollTo({ top: 0, behavior: "smooth" });
          showToast("已将历史问题回填至顶部需求框，可直接修改并再次派发", "success", 2800);
        } else if (act === "export") {
          await exportHistoryMarkdown(tid);
        } else if (act === "delete") {
          try {
            await apiFetch(`/api/tasks/${encodeURIComponent(tid)}`, { method: "DELETE" });
            state.historyTasks = state.historyTasks.filter((x) => x.task_id !== tid);
            renderHistoryPanels();
            showToast("该条历史记录已删除", "info", 2200);
          } catch (err) {
            showToast(`删除失败：${err.message}`, "error", 3600);
          }
        }
      });
    });
  }

  function initHistoryPanels() {
    $("plHistorySearch").addEventListener("input", event => {
      state.historyQuery = event.target.value;
      renderHistoryPanels();
    });
    $("plRefreshHistoryBtn").addEventListener("click", () => {
      loadHistoryTasks().catch(err => showToast(err.message, "error"));
    });
  }

  // -------- 离线轻量 Markdown 渲染 --------
  function renderSimpleMarkdown(rawText) {
    const src = String(rawText || "").trim();
    if (!src) return "";
    const lines = src.split(/\r?\n/);
    const out = [];
    let inList = false;
    let inCode = false;
    let codeBuf = [];
    const inlineFmt = (line) =>
      escHtml(line)
        .replace(/`([^`]+)`/g, "<code>$1</code>")
        .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
    for (const rawLine of lines) {
      const line = rawLine.trimEnd();
      if (line.startsWith("```")) {
        if (inList) { out.push("</ul>"); inList = false; }
        if (inCode) { out.push(`<pre><code>${escHtml(codeBuf.join("\n"))}</code></pre>`); codeBuf = []; inCode = false; }
        else inCode = true;
        continue;
      }
      if (inCode) { codeBuf.push(rawLine); continue; }
      if (!line.trim()) { if (inList) { out.push("</ul>"); inList = false; } continue; }
      if (/^#{1,3}\s+/.test(line)) {
        if (inList) { out.push("</ul>"); inList = false; }
        const lv = line.match(/^(#{1,3})/)[1].length;
        out.push(`<h${lv}>${inlineFmt(line.replace(/^#{1,3}\s+/, ""))}</h${lv}>`);
        continue;
      }
      if (/^[-*•]\s+/.test(line)) {
        if (!inList) { out.push("<ul>"); inList = true; }
        out.push(`<li>${inlineFmt(line.replace(/^[-*•]\s+/, ""))}</li>`);
        continue;
      }
      if (inList) { out.push("</ul>"); inList = false; }
      out.push(`<p>${inlineFmt(line)}</p>`);
    }
    if (inList) out.push("</ul>");
    if (inCode) out.push(`<pre><code>${escHtml(codeBuf.join("\n"))}</code></pre>`);
    return out.join("");
  }

  // -------- 双视图切换 + 流水线视图渲染 --------
  function applyViewMode(mode) {
    const resolved = mode === "developer" ? "developer" : "pipeline";
    state.viewMode = resolved;
    const isDev = resolved === "developer";
    $("pipelineView").classList.toggle("hidden", isDev);
    $("developerView").classList.toggle("hidden", !isDev);
    $("filterPills").classList.toggle("hidden", !isDev);

    $("quickViewToggleBtn").classList.toggle("is-developer", isDev);
    $("quickViewToggleText").textContent = isDev ? "开发者看板" : "流水线视图";
    document.querySelectorAll('input[name="view_mode"]').forEach((r) => {
      r.checked = r.value === resolved;
    });
    $("radioCardPipeline").classList.toggle("active", !isDev);
    $("radioCardDeveloper").classList.toggle("active", isDev);
    if (!isDev) renderPipelineView();
    window.scrollTo(0, 0);
  }

  async function persistViewMode(mode) {
    const resolved = mode === "developer" ? "developer" : "pipeline";
    applyViewMode(resolved);
    try {
      await apiFetch("/api/settings", { method: "POST", body: JSON.stringify({ view_mode: resolved }) });
      showToast(resolved === "developer" ? "已切换至「开发者看板（完整调试）」" : "已切换至「流水线视图（推荐）」", "info", 2200);
    } catch (err) {
      showToast(`保存视图模式失败：${err.message}`, "error");
    }
  }

  function applyUiTheme(theme) {
    const resolved = theme === "minimal" ? "minimal" : "comic";
    state.uiTheme = resolved;
    document.documentElement.dataset.theme = resolved;
    document.querySelectorAll('input[name="ui_theme"]').forEach((r) => {
      r.checked = r.value === resolved;
    });
    if ($("radioCardThemeComic")) $("radioCardThemeComic").classList.toggle("active", resolved === "comic");
    if ($("radioCardThemeMinimal")) $("radioCardThemeMinimal").classList.toggle("active", resolved === "minimal");
  }

  async function persistUiTheme(theme) {
    const resolved = theme === "minimal" ? "minimal" : "comic";
    applyUiTheme(resolved);
    try {
      await apiFetch("/api/settings", { method: "POST", body: JSON.stringify({ ui_theme: resolved }) });
      showToast(resolved === "minimal" ? "已切换至「极简工业风」视觉风格" : "已切换至「漫画手绘风」视觉风格", "info", 2200);
    } catch (err) {
      showToast(`保存视觉风格失败：${err.message}`, "error");
    }
  }

  async function loadSystemInfo() {
    try {
      const info = await apiFetch("/api/system/info");
      const ver = String(info?.version || "").trim();
      if (ver) {
        state.appVersion = ver;
        if ($("appVersionBadge")) $("appVersionBadge").textContent = `v${ver} 正式版`;
        if ($("updateCheckHint")) {
          $("updateCheckHint").textContent = `当前正式版：v${ver}（默认离线，仅点击时联网查询）`;
        }
      }
    } catch {
      if ($("updateCheckHint")) $("updateCheckHint").textContent = "当前处于本地离线模式（点击右侧可手动检查更新）";
    }
  }

  async function loadSettings() {
    try {
      const cfg = await apiFetch("/api/settings");
      applyViewMode(cfg.view_mode || "pipeline");
      applyUiTheme(cfg.ui_theme || (cfg.settings && cfg.settings.ui_theme) || "comic");
    } catch {
      applyViewMode("pipeline");
      applyUiTheme("comic");
    }
  }

  let abortConfirmTimer = null;
  let abortConfirmRemaining = 0;

  function resetAbortConfirmState() {
    if (abortConfirmTimer) {
      clearInterval(abortConfirmTimer);
      abortConfirmTimer = null;
    }
    abortConfirmRemaining = 0;
    const btn = $("plAbortBtn");
    if (btn) {
      btn.classList.remove("is-confirming");
      btn.textContent = "任务中断";
    }
  }

  function syncTaskControlButtons() {
    const rollbackBtn = $("plRollbackBtn");
    const abortBtn = $("plAbortBtn");
    const task = state.activeTaskData;
    const hasTask = Boolean(state.activeTaskId && task);
    const st = String(task?.status || state.activeTaskStatus || "").toLowerCase();
    const slots = state.slots || [];
    const curIdx = hasTask && task.current_slot_id ? slots.findIndex((s) => s.slot_id === task.current_slot_id) : -1;
    const stepOrder = curIdx >= 0 ? curIdx + 1 : Math.max(0, (task?.step_results || []).length);

    const canRollback = hasTask && ["running", "waiting_approval", "paused"].includes(st) && stepOrder > 1;
    const canAbort = hasTask && ["running", "queued", "waiting_approval"].includes(st);

    if (rollbackBtn) rollbackBtn.disabled = !canRollback;
    if (abortBtn) {
      abortBtn.disabled = !canAbort;
      if (!canAbort) resetAbortConfirmState();
    }
  }

  function renderPipelineView() {
    const slots = state.slots || [];
    const total = slots.length || 1;
    const task = state.activeTaskData;
    const rawStatus = task ? String(task.status || "IDLE") : "IDLE";
    const upperStatus = rawStatus.toUpperCase();
    const stepResults = task && Array.isArray(task.step_results) ? task.step_results : [];
    const logs = task && Array.isArray(task.logs) ? task.logs : [];

    const resultBySlot = new Map();
    for (const sr of stepResults) {
      if (sr && sr.slot_id) resultBySlot.set(sr.slot_id, sr);
    }
    let currentIdx = task && task.current_slot_id ? slots.findIndex((s) => s.slot_id === task.current_slot_id) : -1;
    const completedCount =
      upperStatus === "COMPLETED"
        ? total
        : slots.filter((s, idx) => (resultBySlot.has(s.slot_id) && idx !== currentIdx) || (currentIdx > 0 && idx < currentIdx)).length;
    const currentStepNum = upperStatus === "COMPLETED" ? total : currentIdx >= 0 ? currentIdx + 1 : Math.min(total, completedCount);
    const mappedStatusText = CM.mapStatus(rawStatus);

    if (!task) $("plProgressHeadline").textContent = `当前进度 0/${total}：${CM.mapStatus("IDLE")}`;
    else if (upperStatus === "COMPLETED") $("plProgressHeadline").textContent = `当前进度 ${total}/${total}：${CM.mapStatus("COMPLETED")}`;
    else $("plProgressHeadline").textContent = `当前进度 ${currentStepNum}/${total}：${mappedStatusText}`;

    const pct = upperStatus === "COMPLETED" ? 100 : task ? Math.min(95, Math.max(8, Math.round(((completedCount + 0.4) / total) * 100))) : 0;
    $("plProgressFill").style.width = `${pct}%`;

    const statusPill = $("plStatusPill");
    statusPill.textContent = mappedStatusText;
    statusPill.className = "neo-status-pill";
    if (["RUNNING", "QUEUED"].includes(upperStatus)) statusPill.classList.add("is-running");
    else if (upperStatus === "WAITING_APPROVAL") statusPill.classList.add("is-waiting");
    else if (upperStatus === "COMPLETED") statusPill.classList.add("is-done");
    else if (["FAILED", "STOPPED"].includes(upperStatus)) statusPill.classList.add("is-error");

    const noticeBox = $("plNoticeBanner");
    const lastAlertLog = [...logs].reverse().find((l) => /fail|error|revise|cooldown|fallback|stop|reject|schema|author|version|429|顶班|拦截|打回/i.test(`${l.status} ${l.summary}`));
    if (lastAlertLog && upperStatus !== "COMPLETED") {
      noticeBox.textContent = `流程提示：${CM.humanizeError(lastAlertLog.summary || lastAlertLog.status)}`;
      noticeBox.classList.remove("hidden");
    } else {
      noticeBox.classList.add("hidden");
    }

    const isRunning = ["QUEUED", "RUNNING", "WAITING_APPROVAL"].includes(upperStatus);
    $("plDispatchBtn").disabled = isRunning;
    $("plStopBtn").classList.toggle("hidden", !isRunning);
    $("plApproveBtn").classList.toggle("hidden", upperStatus !== "WAITING_APPROVAL");
    $("plRejectBtn").classList.toggle("hidden", upperStatus !== "WAITING_APPROVAL");
    $("plRetryBtn").classList.toggle("hidden", !["FAILED", "STOPPED"].includes(upperStatus));
    $("plArchiveBtn").classList.toggle("hidden", upperStatus !== "COMPLETED");
    syncTaskControlButtons();

    $("plStepSummaryHint").textContent = `共 ${slots.length} 步`;
    const lane = $("plRelayLane");
    if (!slots.length) {
      lane.innerHTML = `<div class="scan-empty" style="width:100%">暂无流水线步骤</div>`;
    } else {
      const parts = [];
      slots.forEach((slot, idx) => {
        const boundAgent = slot.bound_agent_id ? state.allAgents.find((a) => a.agent_id === slot.bound_agent_id) : null;
        const toolLabel = boundAgent ? toolDisplayName(boundAgent) : "自动分配";
        const sr = resultBySlot.get(slot.slot_id);

        let cardCls = "is-pending";
        let stateLabel = task ? "等待上一棒交卷" : "未开始";
        if (slot.enabled === false) {
          cardCls = "is-pending";
          stateLabel = "已停用（跳过）";
        } else if (upperStatus === "COMPLETED" || (sr && idx !== currentIdx && (currentIdx < 0 || idx < currentIdx))) {
          cardCls = "is-done";
          stateLabel = "已交卷";
        } else if (task && idx === currentIdx) {
          if (upperStatus === "WAITING_APPROVAL") { cardCls = "is-waiting"; stateLabel = CM.mapStatus("WAIT_HUMAN"); }
          else if (upperStatus === "FAILED") { cardCls = "is-rejected"; stateLabel = CM.mapStatus("REJECTED_BY_DSH"); }
          else if (upperStatus === "RUNNING" || upperStatus === "QUEUED") { cardCls = "is-active"; stateLabel = CM.mapStatus("RUNNING"); }
          else if (upperStatus === "STOPPED") { cardCls = "is-rejected"; stateLabel = CM.mapStatus("STOPPED"); }
        }

        const summaryMd = sr && (sr.summary || sr.deliverable)
          ? renderSimpleMarkdown(sr.summary || String(sr.deliverable || "").slice(0, 260))
          : cardCls === "is-waiting"
            ? renderSimpleMarkdown(task?.summary || "等待审批")
            : "";

        parts.push(`
          <article class="pl-node-card ${cardCls}" data-pl-slot-idx="${idx}">
            <div class="pl-node-top">
              <span class="pl-node-step">${String(idx + 1).padStart(2, "0")} ${escHtml(slot.role_name)}</span>
              <span class="pl-node-state">${escHtml(stateLabel)}</span>
            </div>
            <div class="pl-node-subtitle">${escHtml(toolLabel)}${slot.require_approval ? " · 需审批" : ""}</div>
            ${summaryMd ? `<div class="pl-node-summary">${summaryMd}</div>` : ""}
          </article>
        `);
      });
      lane.innerHTML = parts.join("");
    }

    const delivEl = $("plDeliverableMarkdown");
    delivEl.innerHTML = task && (task.deliverable || task.summary) ? renderSimpleMarkdown(task.deliverable || task.summary) : `<p>派发任务后，最终成果会以清晰排版展示在这里。</p>`;

  }

  function initViewModeAndSettings() {
    $("quickViewToggleBtn").addEventListener("click", () => persistViewMode(state.viewMode === "pipeline" ? "developer" : "pipeline"));
    document.addEventListener("keydown", (e) => {
      if (e.ctrlKey && e.shiftKey && e.key.toLowerCase() === "d") {
        e.preventDefault();
        persistViewMode(state.viewMode === "pipeline" ? "developer" : "pipeline");
      }
    });

    const openSettings = () => $("settingsModal").classList.remove("hidden");
    const closeSettings = () => $("settingsModal").classList.add("hidden");
    $("openSettingsBtn").addEventListener("click", openSettings);
    $("closeSettingsBtn").addEventListener("click", closeSettings);
    $("settingsModal").addEventListener("click", (e) => { if (e.target === $("settingsModal")) closeSettings(); });
    document.querySelectorAll('input[name="view_mode"]').forEach((radio) => {
      radio.addEventListener("change", () => { if (radio.checked) persistViewMode(radio.value); });
    });
    document.querySelectorAll('input[name="ui_theme"]').forEach((radio) => {
      radio.addEventListener("change", () => { if (radio.checked) persistUiTheme(radio.value); });
    });

    if ($("plRollbackBtn")) {
      $("plRollbackBtn").addEventListener("click", async () => {
        const tid = state.activeTaskId;
        if (!tid) return;
        const btn = $("plRollbackBtn");
        btn.disabled = true;
        try {
          const res = await apiFetch(`/api/tasks/${encodeURIComponent(tid)}/rollback`, {
            method: "POST",
            body: JSON.stringify({ target: `#${tid}` }),
          });
          showToast(res.message || `已定向触发任务 #${tid} 返回上一环节`, res.ok ? "success" : "info", 3400);
          await openHistoryTask(tid).catch(() => {});
          renderPipelineView();
        } catch (err) {
          showToast(`返回上一环节失败：${err.message}`, "error", 3600);
        } finally {
          syncTaskControlButtons();
        }
      });
    }

    if ($("plAbortBtn")) {
      $("plAbortBtn").addEventListener("click", async () => {
        const tid = state.activeTaskId;
        const btn = $("plAbortBtn");
        if (!tid || btn.disabled) return;

        // 首次点击进入 3 秒二次确认防误触状态
        if (abortConfirmRemaining <= 0) {
          abortConfirmRemaining = 3;
          btn.classList.add("is-confirming");
          btn.textContent = `确认中断？(${abortConfirmRemaining}s)`;
          abortConfirmTimer = setInterval(() => {
            abortConfirmRemaining -= 1;
            if (abortConfirmRemaining <= 0) {
              resetAbortConfirmState();
            } else {
              btn.textContent = `确认中断？(${abortConfirmRemaining}s)`;
            }
          }, 1000);
          return;
        }

        // 3 秒内再次点击：立即定向中断当前查看的活跃任务
        resetAbortConfirmState();
        btn.disabled = true;
        try {
          const res = await apiFetch(`/api/tasks/${encodeURIComponent(tid)}/force-stop`, {
            method: "POST",
            body: JSON.stringify({ target: `#${tid}` }),
          });
          showToast(res.message || `已定向中断任务 #${tid}`, "info", 3400);
          await openHistoryTask(tid).catch(() => {});
          renderPipelineView();
        } catch (err) {
          showToast(`任务中断失败：${err.message}`, "error", 3600);
        } finally {
          syncTaskControlButtons();
        }
      });
    }

    $("plManageStepsBtn").addEventListener("click", () => persistViewMode("developer"));
    $("devOpenTaskBtn").addEventListener("click", () => persistViewMode("pipeline"));
    if ($("gatewayOpenQrBtn")) $("gatewayOpenQrBtn").addEventListener("click", () => {
      $("mobilePairingSection").open = true;
      $("openMobileRemoteBtn").click();
    });

    $("plApproveBtn").addEventListener("click", () => $("approveTaskBtn").click());
    $("plStopBtn").addEventListener("click", () => $("forceStopTaskBtn").click());
    $("plRejectBtn").addEventListener("click", () => {
      if (!state.activeTaskId) return;
      $("forceStopTaskBtn").click();
      showToast("已打回返工，可调整需求后点击「重跑这一步」", "info", 3200);
    });
    $("plRetryBtn").addEventListener("click", () => {
      const prompt = $("plPromptInput").value.trim() || state.activeTaskData?.original_prompt || "";
      if (!prompt) { showToast("请先输入任务内容", "error"); return; }
      $("plPromptInput").value = prompt;
      $("plDispatchBtn").click();
    });
    $("plArchiveBtn").addEventListener("click", () => {
      if (state.activeTaskId) {
        exportHistoryMarkdown(state.activeTaskId);
      } else {
        showToast("暂无可导出的任务成果", "info", 2400);
      }
    });
    if ($("checkUpdateBtn")) {
      $("checkUpdateBtn").addEventListener("click", async () => {
        const btn = $("checkUpdateBtn");
        const hint = $("updateCheckHint");
        btn.disabled = true;
        btn.textContent = "检查中...";
        try {
          const res = await apiFetch("/api/system/check-update");
          if (hint) hint.textContent = res.message || "检查完成";
          showToast(res.message || "检查完成", res.has_update ? "info" : res.ok ? "success" : "info", 4200);
        } catch (err) {
          if (hint) hint.textContent = `检查失败：${err.message}`;
          showToast(`更新检查失败：${err.message}`, "error", 3200);
        } finally {
          btn.disabled = false;
          btn.textContent = "检查新版本";
        }
      });
    }
    if ($("quitAppBtn")) {
      $("quitAppBtn").addEventListener("click", async () => {
        try {
          await apiFetch("/api/system/quit", { method: "POST" });
          showToast("正在彻底退出后台引擎与系统托盘...", "info", 3000);
        } catch (err) {
          showToast(`退出请求失败：${err.message}`, "error", 3200);
        }
      });
    }
  }

  // -------- 手机扫码遥控（含三模式二维码 + PIN 同步 + 远程任务自动接管） --------
  let lastSeenRemoteCmdId = null;

  function updateGatewayStatus(info) {
    $("gatewayNtfyLed").classList.toggle("online", Boolean(info.listener_connected));
    $("gatewayInterceptText").textContent = `已安全拦截未授权消息：${info.intercepted_count || 0} 次`;
  }

  function renderNtfyPairing(info) {
    updateGatewayStatus(info);
    state.ntfyPairing = info;
    $("qrImgHttps").src = info.https_qr || "";
    $("qrImgDeeplink").src = info.deep_link_qr || "";
    if ($("qrImgCmd")) $("qrImgCmd").src = info.in_qr || "";
    $("httpsUrlPreview").textContent = info.https_url || "";
    $("deepLinkPreview").textContent = info.deep_link || "";
    if ($("cmdUrlPreview")) $("cmdUrlPreview").textContent = info.in_https_url || "";
    $("openNtfyAppLink").href = info.deep_link || "#";
    $("ntfyMaskedTopic").textContent = info.out_topic_masked || info.out_topic || "";
    syncPinInputs(Boolean(info.pin_configured));
    renderPinSecurityStatus(info);
    if ($("ntfyServerInput") && document.activeElement !== $("ntfyServerInput") && $("ntfyServerInput").value.trim() !== (info.server_url || "")) {
      $("ntfyServerInput").value = info.server_url || "https://ntfy.sh";
    }
    if ($("ntfyOutTopicInput") && document.activeElement !== $("ntfyOutTopicInput")) {
      $("ntfyOutTopicInput").value = info.out_topic || "";
    }
    if ($("ntfyInTopicInput") && document.activeElement !== $("ntfyInTopicInput")) {
      $("ntfyInTopicInput").value = info.in_topic || "";
    }
    $("ntfyListenerStatus").textContent = info.listener_connected ? "连接状态：已连接" : info.listener_running ? "连接状态：重连中..." : "连接状态：就绪";

    const fb = info.last_command_feedback;
    const fbBox = $("ntfyFeedbackBanner");
    if (fb && fb.action_label) {
      fbBox.classList.remove("hidden");
      const detailMsg = fb.result?.message ? `（${fb.result.message}）` : "";
      fbBox.textContent = `已收到手机操作：【${fb.action_label}】${detailMsg}`;
      if (fb.action === "dispatch" && fb.task_id && fb.cmd_id !== lastSeenRemoteCmdId) {
        lastSeenRemoteCmdId = fb.cmd_id;
        if (state.activeTaskId !== fb.task_id) {
          state.activeTaskId = fb.task_id;
          showToast(`收到手机远程派活，已自动启动任务 ${fb.task_id}`, "success", 3800);
          startTaskPolling(fb.task_id);
        }
      }
    } else {
      fbBox.classList.add("hidden");
    }
  }

  async function refreshNtfyPairing() {
    try {
      const info = await apiFetch("/api/ntfy/pairing");
      renderNtfyPairing(info);
    } catch {}
  }

  function initMobileRemoteModal() {
    const probePanel = $("directProbePanel");
    if (probePanel) {
      let busy = false;
      const updateProbe = async (method) => {
        if (busy) return;
        busy = true;
        $("probeStart").disabled = $("probeStop").disabled = true;
        try {
          const options = { method, cache: "no-store" };
          if (method === "POST") options.body = JSON.stringify({
            bind: $("probeBind").value.trim(), port: Number($("probePort").value),
            cert: $("probeCert").value.trim() || null, key: $("probeKey").value.trim() || null,
          });
          const data = await apiFetch("/api/direct-probe", options);
          $("probeStart").disabled = data.running;
          $("probeStop").disabled = !data.running;
          $("probeStatus").textContent = data.running
            ? `正在监听 ${data.bind}，端口 ${data.port}。临时口令：${data.token}`
            : "直连验证已停止";
        } catch (err) {
          $("probeStatus").textContent = err.message;
          $("probeStart").disabled = $("probeStop").disabled = false;
        } finally { busy = false; }
      };
      probePanel.addEventListener("toggle", () => {
        if (probePanel.open) updateProbe("GET");
        else $("probeStatus").textContent = "";
      });
      $("probeStart").addEventListener("click", () => updateProbe("POST"));
      $("probeStop").addEventListener("click", () => updateProbe("DELETE"));
    }
    const close = () => {
      $("mobileRemoteModal").classList.add("hidden");
      clearInterval(state.ntfyPollTimer);
      state.ntfyPollTimer = null;
    };
    $("openMobileRemoteBtn").addEventListener("click", async () => {
      $("mobileRemoteModal").classList.remove("hidden");
      await refreshNtfyPairing();
      clearInterval(state.ntfyPollTimer);
      state.ntfyPollTimer = setInterval(refreshNtfyPairing, 3000);
    });
    $("closeMobileModalBtn").addEventListener("click", close);
    $("mobileRemoteModal").addEventListener("click", (e) => { if (e.target === $("mobileRemoteModal")) close(); });

    document.querySelectorAll(".qr-tab").forEach((tab) => {
      tab.addEventListener("click", () => {
        const mode = tab.dataset.qrMode;
        document.querySelectorAll(".qr-tab").forEach((t) => {
          const active = t === tab;
          t.classList.toggle("active", active);
          t.setAttribute("aria-selected", String(active));
        });
        $("qrPaneHttps").classList.toggle("hidden", mode !== "https");
        $("qrPaneDeeplink").classList.toggle("hidden", mode !== "deeplink");
        if ($("qrPaneCmd")) $("qrPaneCmd").classList.toggle("hidden", mode !== "cmd");
      });
    });

    $("copyTopicBtn").addEventListener("click", async () => {
      const topic = state.ntfyPairing?.out_topic || "";
      if (topic) { await navigator.clipboard.writeText(topic).catch(() => {}); showToast("已复制汇报频道号", "success"); }
    });
    if ($("copyCmdTopicBtn")) {
      $("copyCmdTopicBtn").addEventListener("click", async () => {
        const topic = state.ntfyPairing?.in_topic || "";
        if (topic) { await navigator.clipboard.writeText(topic).catch(() => {}); showToast("已复制手机发令频道号", "success"); }
      });
    }
    $("resetTopicBtn").addEventListener("click", async () => {
      const info = await apiFetch("/api/ntfy/reset", { method: "POST" });
      renderNtfyPairing(info);
      showToast("已更换为新频道，旧链接已失效", "success");
    });
    $("saveNtfyServerBtn").addEventListener("click", async () => {
      const serverUrl = $("ntfyServerInput").value.trim();
      const outTopic = ($("ntfyOutTopicInput")?.value || "").trim();
      const inTopic = ($("ntfyInTopicInput")?.value || "").trim();
      if (!serverUrl) return;
      try {
        const payload = { server_url: serverUrl };
        if (outTopic) payload.out_topic = outTopic;
        if (inTopic) payload.in_topic = inTopic;
        const info = await apiFetch("/api/ntfy/config", { method: "PUT", body: JSON.stringify(payload) });
        renderNtfyPairing(info);
        showToast("ntfy 服务器与收发频道配置已保存生效", "success");
      } catch (err) {
        showToast(`保存失败：${err.message}`, "error", 4200);
      }
    });
    const runTestPush = async (btn, defaultText) => {
      if (!btn) return;
      btn.disabled = true;
      btn.textContent = "发送中...";
      try {
        const res = await apiFetch("/api/ntfy/test", { method: "POST" });
        showToast(res.ok ? "测试通知已推送至手机（含场景 3 按钮，未设 PIN 时自动锁定按钮）" : res.message || "发送失败", res.ok ? "success" : "error", 4800);
        if (res.pairing) renderNtfyPairing(res.pairing);
      } catch (err) {
        showToast(`测试推送失败：${err.message}`, "error", 4200);
      } finally {
        btn.disabled = false;
        btn.textContent = defaultText;
      }
    };
    $("sendNtfyTestBtn").addEventListener("click", () => runTestPush($("sendNtfyTestBtn"), "发送测试通知"));
    if ($("gatewayTestPushBtn")) {
      $("gatewayTestPushBtn").addEventListener("click", () => runTestPush($("gatewayTestPushBtn"), "测试推送"));
    }

    // 加载并渲染四类远程指令速查表（支持点击任意指令一键复制）
    const loadRemoteCheatsheet = async () => {
      const box = $("remoteCmdCheatsheet");
      if (!box) return;
      try {
        const res = await apiFetch("/api/ntfy/commands");
        const groups = res.groups || [];
        box.innerHTML = groups
          .map(
            (g) => `
            <div class="cheatsheet-group">
              <div class="cheatsheet-group-head"><span class="neo-badge badge-${escHtml(g.badge || "sky")}">${escHtml(g.category)}</span></div>
              <div class="cheatsheet-list">
                ${(g.commands || [])
                  .map(
                    (c) => `
                  <button type="button" class="cheatsheet-item" data-copy-cmd="${escHtml(c.cmd)}" title="点击复制指令示例">
                    <code class="cheatsheet-cmd">${escHtml(c.cmd)}</code>
                    <span class="cheatsheet-desc">${escHtml(c.desc)}</span>
                  </button>`
                  )
                  .join("")}
              </div>
            </div>`
          )
          .join("");
        box.querySelectorAll("[data-copy-cmd]").forEach((btn) => {
          btn.addEventListener("click", async () => {
            const cmd = btn.dataset.copyCmd || "";
            const text = `你的PIN ${cmd}`;
            try {
              await navigator.clipboard.writeText(text);
              showToast(`已复制指令：${text}`, "success", 2600);
            } catch {
              showToast(`请手动复制：${text}`, "info", 3200);
            }
          });
        });
      } catch {}
    };
    loadRemoteCheatsheet();

    // 绑定远程安全 PIN 控制栏
    bindPinBar("gatewayPinInput", "gatewayTogglePinBtn", "gatewaySavePinBtn");
    bindPinBar("ntfyPinInput", "togglePinBtn", "savePinBtn");
  }

  async function bootstrap() {
    state.token = readInjectedToken();
    if (!state.token) {
      showToast("缺少本地安全令牌，请通过软件主程序打开", "error", 6000);
      return;
    }

    initFilterPills();
    initAddToolModal();
    initOfficialForm();
    initLocalDiscoverAndManual();
    initAutoMatchDrag();
    initConfirmModal();
    initDetailDrawer();
    initWorkbench();
    initHistoryPanels();
    initMobileRemoteModal();
    initViewModeAndSettings();

    try {
      await Promise.all([loadSystemInfo(), loadSettings(), loadPresets(), loadWorkbenchData(), loadHistoryTasks(), refreshNtfyPairing()]);
      setInterval(() => {
        apiFetch("/api/ntfy/pairing")
          .then((info) => {
            updateGatewayStatus(info);
            const fb = info && info.last_command_feedback;
            if (fb && fb.action === "dispatch" && fb.task_id && fb.cmd_id !== lastSeenRemoteCmdId) {
              renderNtfyPairing(info);
            }
          })
          .catch(() => {});
      }, 4500);
    } catch (err) {
      showToast(`加载数据失败：${err.message}`, "error", 5000);
    }
  }

  document.addEventListener("DOMContentLoaded", bootstrap);
})();
