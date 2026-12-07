/* 流水线协同 · Bento 工作台与全模型一键发现批量接入前端逻辑（100% 离线原生 ES6） */

(() => {
  "use strict";

  const CAPABILITIES = [
    { key: "text", label: "写作" },
    { key: "reasoning", label: "推理" },
    { key: "coding", label: "代码" },
    { key: "vision", label: "看图" },
    { key: "desktop", label: "桌面" },
    { key: "routing", label: "路由" },
    { key: "reporting", label: "汇报" },
  ];

  const CAP_LABEL_MAP = Object.fromEntries(CAPABILITIES.map((c) => [c.key, c.label]));
  const ADAPTER_LABEL_MAP = {
    official_api: "云端 API",
    local_http: "本机服务",
    cli_mcp: "本地程序",
  };

  const state = {
    token: "",
    viewMode: "pipeline",
    categories: [],
    presets: [],
    activeCategory: "global",
    activePresetId: null,
    fetchedModels: [],
    selectedModels: new Set(),
    discovered: { dedicated_tools: [], official_clis: [], local_models: [] },
    agents: [],
    allAgents: [],
    filterCap: "all",
    slots: [],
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
  };

  const CM = window.COPY_MAPPING || {
    ROLE_SUBTITLES: { orchestrator: "任务总管" },
    ACTION_LABELS: { dispatch: "一键派活", approve: "拍板放行", reject: "打回返工", retry: "重跑这一步", archive: "完工存档", envelope: "工序交接单" },
    resolveNodeRole: (slot) => ({ title: (slot && slot.role_name) || "执行步骤", subtitle: "现场施工员（自动执行）", badge: "施工" }),
    mapStatus: (s) => String(s || "等待拆解"),
    humanizeError: (t) => String(t || ""),
  };

  const $ = (id) => document.getElementById(id);

  function escHtml(str) {
    return String(str ?? "")
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;")
      .replaceAll("'", "&#39;");
  }

  function showToast(message, type = "info", duration = 3600) {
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
      throw new Error(msg);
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

  // -------- 能力防呆校验 --------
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
        reason: `「${agent.display_name}」不支持当前步骤需要的能力（${missingLabels}），无法指派`,
        agent,
      };
    }
    return { ok: true, missing: [], agent };
  }

  // -------- 顶部筛选与工具箱刷新 --------
  function initFilterPills() {
    $("filterPills").addEventListener("click", (e) => {
      const btn = e.target.closest(".pill");
      if (!btn) return;
      state.filterCap = btn.dataset.cap || "all";
      document.querySelectorAll("#filterPills .pill").forEach((p) => {
        p.classList.toggle("active", p === btn);
      });
      loadAgents();
    });

    $("refreshAgentsBtn").addEventListener("click", async () => {
      await refreshAgentsAndSlots();
      showToast("工具列表已刷新", "info", 1800);
    });
  }

  // -------- 全模型一键发现与批量接入中心弹窗 --------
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
    const open = (defaultTab = "cloud") => {
      $("addToolModal").classList.remove("hidden");
      switchAddToolTab(defaultTab);
    };
    const close = () => $("addToolModal").classList.add("hidden");

    $("openAddToolBtn").addEventListener("click", () => open("cloud"));
    $("emptyAddToolBtn").addEventListener("click", () => open("local"));
    $("closeAddToolBtn").addEventListener("click", close);
    $("addToolModal").addEventListener("click", (e) => {
      if (e.target === $("addToolModal")) close();
    });

    document.querySelectorAll("#addToolModal .tab-btn").forEach((btn) => {
      btn.addEventListener("click", () => switchAddToolTab(btn.dataset.tab));
    });
  }

  // -------- 标签页 1：20+ 品牌卡片墙 + 自动拉取批量勾选 --------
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
      const firstInCat = state.presets.find((p) => p.category === state.activeCategory) || state.presets[0];
      applyPreset(firstInCat.id);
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

    const isGemini = preset.id === "google_gemini";
    const jumpHtml = isGemini
      ? ` <button type="button" class="btn btn-soft btn-xs" id="jumpToLocalCliBtn" style="margin-left:6px">切到免密钥 Gemini CLI →</button>`
      : "";
    $("vendorGuideBanner").innerHTML = `<strong>申请密钥指路：</strong>${escHtml(preset.key_guide)}${jumpHtml}`;
    const jumpBtn = $("jumpToLocalCliBtn");
    if (jumpBtn) {
      jumpBtn.addEventListener("click", () => switchAddToolTab("local"));
    }

    $("offBaseUrl").value = preset.base_url || "";
    $("offModel").value = preset.model_name || "";
    $("offName").value = preset.display_name_default || preset.name || "";

    const needKey = preset.requires_api_key !== false;
    $("offApiKey").required = needKey;
    $("apiKeyReqTag").textContent = needKey ? "必填" : "可留空";
    $("apiKeyReqTag").className = `field-tag ${needKey ? "tag-req" : "tag-opt"}`;
    $("offApiKey").placeholder = needKey
      ? "粘贴该平台的 API Key，然后点右侧「自动获取模型列表」"
      : "本机免费引擎无需密钥，可直接点右侧「自动获取模型列表」";

    renderCapCheckboxes("offCaps", preset.default_capabilities || ["text"]);
    // 切换品牌时折叠旧拉取结果
    state.fetchedModels = [];
    state.selectedModels.clear();
    $("fetchedModelsPanel").classList.add("hidden");
  }

  function renderFetchedModelsList() {
    const kw = ($("modelSearchInput").value || "").trim().toLowerCase();
    const filtered = kw
      ? state.fetchedModels.filter((m) => m.toLowerCase().includes(kw))
      : state.fetchedModels;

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

    // 自动拉取云端账号可用模型列表
    $("fetchModelsBtn").addEventListener("click", async () => {
      const baseUrl = $("offBaseUrl").value.trim();
      const apiKey = $("offApiKey").value.trim();
      if (!baseUrl) {
        showToast("请先选择品牌卡片或填写接口地址（Base URL）", "error");
        $("offBaseUrl").focus();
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
          showToast(res.message || "模型列表拉取失败", "error", 5200);
          return;
        }
        state.fetchedModels = res.models || [];
        state.selectedModels.clear();
        const defaultModel = $("offModel").value.trim();
        if (defaultModel && state.fetchedModels.includes(defaultModel)) {
          state.selectedModels.add(defaultModel);
        }
        $("modelSearchInput").value = "";
        $("fetchedModelsPanel").classList.remove("hidden");
        renderFetchedModelsList();
        showToast(res.message || `已拉取 ${state.fetchedModels.length} 个可用模型`, "success", 3600);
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
      const visible = kw
        ? state.fetchedModels.filter((m) => m.toLowerCase().includes(kw))
        : state.fetchedModels;
      visible.forEach((m) => state.selectedModels.add(m));
      renderFetchedModelsList();
    });

    $("clearModelsBtn").addEventListener("click", () => {
      state.selectedModels.clear();
      renderFetchedModelsList();
    });

    // 一键批量接入所选模型并自动测通
    $("batchImportBtn").addEventListener("click", async () => {
      const chosen = Array.from(state.selectedModels);
      if (!chosen.length) {
        showToast("请至少勾选 1 个模型再点击批量接入", "error");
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
      btn.textContent = `批量接入中 (0/${chosen.length})...`;
      let okCount = 0;
      let passTestCount = 0;

      try {
        for (let i = 0; i < chosen.length; i++) {
          const modelId = chosen[i];
          btn.textContent = `正在接入并测通 (${i + 1}/${chosen.length})...`;
          try {
            const created = await apiFetch("/api/agents", {
              method: "POST",
              body: JSON.stringify({
                display_name: `${brandPrefix} · ${modelId}`,
                adapter_type: "official_api",
                endpoint_config: {
                  base_url: baseUrl,
                  model_name: modelId,
                  timeout_sec: timeoutSec,
                  vendor_preset: state.activePresetId || null,
                },
                api_key: apiKey || null,
                capabilities: caps,
              }),
            });
            okCount += 1;
            const tRes = await apiFetch(`/api/agents/${encodeURIComponent(created.agent_id)}/test`, {
              method: "POST",
            });
            if (tRes && tRes.ok) passTestCount += 1;
          } catch {
            // 单个失败不中断其余模型批量接入
          }
        }
        $("offApiKey").value = "";
        state.selectedModels.clear();
        $("fetchedModelsPanel").classList.add("hidden");
        $("addToolModal").classList.add("hidden");
        showToast(`批量接入完成：共添加 ${okCount} 个模型，其中 ${passTestCount} 个已测通亮绿灯`, "success", 4600);
        await refreshAgentsAndSlots();
      } finally {
        btn.disabled = false;
        btn.textContent = "一键批量接入";
      }
    });

    // 单模型保存
    $("officialForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      const btn = $("offSubmitBtn");
      btn.disabled = true;
      btn.textContent = "保存中...";
      try {
        const payload = {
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
        };
        const created = await apiFetch("/api/agents", {
          method: "POST",
          body: JSON.stringify(payload),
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

  // -------- 标签页 2：本机与专属工具（一键扫描三组展示 + 一键接入） --------
  function renderDiscoverGroup(containerId, countId, items, emptyText) {
    $(countId).textContent = `${items.length} 项`;
    const box = $(containerId);
    if (!items.length) {
      box.innerHTML = `<div class="scan-empty">${escHtml(emptyText)}</div>`;
      return;
    }

    box.innerHTML = items
      .map((item, idx) => {
        const cfg = item.endpoint_config || {};
        const addr = cfg.command_path || cfg.base_url || "";
        const capsHtml = (item.capabilities || [])
          .map((c) => `<span class="cap-tag">${escHtml(CAP_LABEL_MAP[c] || c)}</span>`)
          .join("");
        return `
        <div class="discover-item">
          <div class="discover-item-left">
            <span class="discover-badge">${escHtml(item.badge || "AI")}</span>
            <div class="discover-info">
              <div class="discover-name">${escHtml(item.display_name)}</div>
              <div class="discover-desc">${escHtml(item.description || "")}</div>
              <div class="discover-path" title="${escHtml(addr)}">${escHtml(addr)}</div>
              <div class="agent-mini-caps" style="margin-top:5px">${capsHtml}</div>
            </div>
          </div>
          <button
            type="button"
            class="btn ${item.already_registered ? "btn-soft" : "btn-primary"} btn-sm"
            data-group="${escHtml(containerId)}"
            data-idx="${idx}"
            ${item.already_registered ? "disabled" : ""}
          >
            ${item.already_registered ? "已接入" : "一键接入"}
          </button>
        </div>`;
      })
      .join("");

    box.querySelectorAll("button[data-idx]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const item = items[Number(btn.dataset.idx)];
        if (!item) return;
        btn.disabled = true;
        btn.textContent = "接入中...";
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
          // 自动测通
          const tRes = await apiFetch(`/api/agents/${encodeURIComponent(created.agent_id)}/test`, {
            method: "POST",
          }).catch(() => null);
          item.already_registered = true;
          btn.className = "btn btn-soft btn-sm";
          btn.textContent = "已接入";
          const note = tRes && tRes.ok ? `（已测通 ${tRes.latency_ms}ms）` : "";
          showToast(`已一键接入「${created.display_name}」${note}`, "success", 3600);
          await refreshAgentsAndSlots();
        } catch (err) {
          btn.disabled = false;
          btn.textContent = "一键接入";
          showToast(err.message, "error", 4800);
        }
      });
    });
  }

  async function runDiscoverLocal() {
    const btn = $("rescanLocalBtn");
    btn.disabled = true;
    btn.textContent = "扫描中...";
    try {
      const data = await apiFetch("/api/agents/discover-local");
      state.discovered = {
        dedicated_tools: data.dedicated_tools || [],
        official_clis: data.official_clis || [],
        local_models: data.local_models || [],
      };
      renderDiscoverGroup(
        "discoverDedicatedList",
        "countDedicated",
        state.discovered.dedicated_tools,
        "未扫描到 dsh / WorkBuddy 文件或 8787 / 8790 监听端口，可在下方手动接入"
      );
      renderDiscoverGroup(
        "discoverCliList",
        "countCli",
        state.discovered.official_clis,
        "未在系统 PATH 或 npm 全局目录中检测到 agy / gemini / claude / codex"
      );
      renderDiscoverGroup(
        "discoverModelList",
        "countLocalModel",
        state.discovered.local_models,
        "未检测到正在运行的 Ollama (11434) 或 LM Studio (1234) 本地模型服务"
      );
    } catch (err) {
      showToast(`扫描本机工具失败：${err.message}`, "error");
    } finally {
      btn.disabled = false;
      btn.textContent = "重新扫描本机工具";
    }
  }

  function initLocalDiscoverAndManual() {
    $("rescanLocalBtn").addEventListener("click", runDiscoverLocal);

    renderCapCheckboxes("cliCaps", ["text", "coding", "desktop"]);
    renderCapCheckboxes("locCaps", ["text", "routing", "reporting"]);

    $("pickFileBtn").addEventListener("click", async () => {
      const btn = $("pickFileBtn");
      btn.disabled = true;
      btn.textContent = "选择中...";
      try {
        const res = await apiFetch("/api/system/pick-file", { method: "POST" });
        if (res.selected && res.file_path) {
          $("cliPath").value = res.file_path;
          if (!$("cliName").value.trim() && res.file_name) {
            $("cliName").value = res.file_name.replace(/\.[^.]+$/, "");
          }
          showToast(res.message || "已填入文件路径", "info", 2600);
        } else if (res.message && res.message !== "已取消选择") {
          showToast(res.message, "error");
        }
      } catch (err) {
        showToast(err.message, "error");
      } finally {
        btn.disabled = false;
        btn.textContent = "浏览文件";
      }
    });

    $("cliForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      const btn = $("cliSubmitBtn");
      btn.disabled = true;
      btn.textContent = "保存中...";
      try {
        const created = await apiFetch("/api/agents", {
          method: "POST",
          body: JSON.stringify({
            display_name: $("cliName").value.trim(),
            adapter_type: "cli_mcp",
            endpoint_config: {
              command_path: $("cliPath").value.trim(),
              args: $("cliArgs").value.trim(),
              timeout_sec: Number($("cliTimeout").value) || 120,
            },
            capabilities: getSelectedCaps("cliCaps"),
          }),
        });
        $("cliPath").value = "";
        $("cliName").value = "";
        $("cliArgs").value = "";
        showToast(`已添加本地程序「${created.display_name}」`, "success");
        await refreshAgentsAndSlots();
        await runDiscoverLocal();
      } catch (err) {
        showToast(err.message, "error");
      } finally {
        btn.disabled = false;
        btn.textContent = "添加本地程序";
      }
    });

    $("localForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      const btn = $("locSubmitBtn");
      btn.disabled = true;
      btn.textContent = "保存中...";
      try {
        const created = await apiFetch("/api/agents", {
          method: "POST",
          body: JSON.stringify({
            display_name: $("locName").value.trim(),
            adapter_type: "local_http",
            endpoint_config: {
              base_url: $("locBaseUrl").value.trim(),
              timeout_sec: Number($("locTimeout").value) || 60,
            },
            capabilities: getSelectedCaps("locCaps"),
          }),
        });
        $("locBaseUrl").value = "";
        $("locName").value = "";
        showToast(`已添加本机服务「${created.display_name}」`, "success");
        await refreshAgentsAndSlots();
        await runDiscoverLocal();
      } catch (err) {
        showToast(err.message, "error");
      } finally {
        btn.disabled = false;
        btn.textContent = "添加本机端口";
      }
    });
  }

  // -------- 工具箱渲染 --------
  function formatAgentMeta(agent) {
    const cfg = agent.endpoint_config || {};
    if (agent.adapter_type === "official_api") {
      return `${cfg.model_name || "未填模型"} · ${cfg.base_url || ""}`;
    }
    if (agent.adapter_type === "local_http") {
      return cfg.base_url || "http://127.0.0.1";
    }
    return cfg.command_path || "本地程序";
  }

  function renderAgents() {
    const listEl = $("agentList");
    const emptyEl = $("agentEmptyState");

    const total = state.allAgents.length;
    const okCount = state.allAgents.filter((a) => a.last_test_ok).length;
    $("headerStats").textContent = `已添加 ${total} 个 · 可用 ${okCount} 个`;

    if (!state.agents.length) {
      listEl.innerHTML = "";
      emptyEl.classList.remove("hidden");
      return;
    }
    emptyEl.classList.add("hidden");

    listEl.innerHTML = state.agents
      .map((a) => {
        const statusCls = a.status === "disabled" ? "disabled" : a.status === "cooldown" ? "cooldown" : "idle";
        const healthText =
          a.last_test_ok === true
            ? `连通${a.last_latency_ms ? ` ${a.last_latency_ms}ms` : ""}`
            : a.last_test_ok === false
              ? "连接失败"
              : "未测试";
        const healthCls = a.last_test_ok === true ? "ok" : a.last_test_ok === false ? "fail" : "";
        const capsHtml = (a.capabilities || [])
          .map((c) => `<span class="cap-tag">${escHtml(CAP_LABEL_MAP[c] || c)}</span>`)
          .join("");
        return `
        <div class="agent-mini-card ${a.status === "disabled" ? "is-disabled" : ""}" draggable="true" data-drag-agent="${escHtml(a.agent_id)}">
          <div class="agent-mini-top">
            <div class="agent-mini-name-wrap">
              <span class="status-dot ${statusCls}" title="状态：${escHtml(a.status)}"></span>
              <span class="agent-mini-name">${escHtml(a.display_name)}</span>
            </div>
            <span class="socket-badge ${escHtml(a.adapter_type)}">${escHtml(ADAPTER_LABEL_MAP[a.adapter_type] || a.adapter_type)}</span>
          </div>
          <div class="agent-mini-meta" title="${escHtml(formatAgentMeta(a))}">${escHtml(formatAgentMeta(a))}</div>
          <div class="agent-mini-caps">${capsHtml}</div>
          <div class="agent-mini-actions">
            <span class="health-chip ${healthCls}">${escHtml(healthText)}</span>
            <div class="mini-btn-group">
              <button type="button" class="btn btn-soft btn-xs" data-act="test" data-id="${escHtml(a.agent_id)}">测试</button>
              <button type="button" class="btn btn-soft btn-xs" data-act="toggle" data-id="${escHtml(a.agent_id)}">${a.status === "disabled" ? "启用" : "停用"}</button>
              <button type="button" class="btn btn-danger-soft btn-xs" data-act="delete" data-id="${escHtml(a.agent_id)}">删除</button>
            </div>
          </div>
        </div>`;
      })
      .join("");

    listEl.querySelectorAll(".agent-mini-card").forEach((card) => {
      card.addEventListener("dragstart", (e) => {
        const agentId = card.dataset.dragAgent;
        state.dragPayload = { type: "agent", agentId };
        e.dataTransfer.effectAllowed = "copy";
        e.dataTransfer.setData("text/plain", `agent:${agentId}`);
      });
      card.addEventListener("dragend", () => {
        state.dragPayload = null;
        clearSlotDropHighlights();
      });
    });

    listEl.querySelectorAll("[data-act]").forEach((btn) => {
      btn.addEventListener("click", (e) => {
        e.stopPropagation();
        const id = btn.dataset.id;
        const act = btn.dataset.act;
        const agent = state.allAgents.find((x) => x.agent_id === id);
        if (!agent) return;
        if (act === "test") handleTestAgent(agent, btn);
        if (act === "toggle") handleToggleAgent(agent);
        if (act === "delete") openDeleteConfirm(agent);
      });
    });
  }

  function initAutoMatchDrag() {
    const autoCard = document.querySelector(".auto-match-card");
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

  async function loadAgents() {
    const qs = state.filterCap !== "all" ? `?capability=${encodeURIComponent(state.filterCap)}` : "";
    const [filteredData, allData] = await Promise.all([
      apiFetch(`/api/agents${qs}`),
      state.filterCap === "all" ? Promise.resolve(null) : apiFetch("/api/agents"),
    ]);
    state.agents = filteredData.agents || [];
    state.allAgents = allData ? allData.agents || [] : state.agents;
    renderAgents();
  }

  async function refreshAgentsAndSlots() {
    await loadAgents();
    renderSlots();
  }

  async function handleTestAgent(agent, btn) {
    btn.disabled = true;
    btn.textContent = "测试中";
    try {
      const res = await apiFetch(`/api/agents/${encodeURIComponent(agent.agent_id)}/test`, {
        method: "POST",
      });
      if (res.ok) {
        showToast(`「${agent.display_name}」连接正常（${res.latency_ms}ms）`, "success");
      } else {
        showToast(`「${agent.display_name}」连接失败：${res.message}`, "error", 5000);
      }
      await loadAgents();
    } catch (err) {
      showToast(err.message, "error");
    } finally {
      btn.disabled = false;
      btn.textContent = "测试";
    }
  }

  async function handleToggleAgent(agent) {
    const nextStatus = agent.status === "disabled" ? "idle" : "disabled";
    try {
      await apiFetch(`/api/agents/${encodeURIComponent(agent.agent_id)}/status`, {
        method: "PATCH",
        body: JSON.stringify({ status: nextStatus }),
      });
      showToast(nextStatus === "idle" ? `已启用「${agent.display_name}」` : `已停用「${agent.display_name}」`, "info", 2200);
      await refreshAgentsAndSlots();
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  function openDeleteConfirm(agent) {
    state.pendingDeleteId = agent.agent_id;
    $("confirmTitle").textContent = `删除「${agent.display_name}」？`;
    $("confirmMessage").textContent = "会一并清除本地保存的密钥，已指派给它的步骤将改为自动分配。";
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
      const id = state.pendingDeleteId;
      if (!id) return;
      try {
        await apiFetch(`/api/agents/${encodeURIComponent(id)}`, { method: "DELETE" });
        close();
        showToast("已删除该工具", "success");
        await refreshAgentsAndSlots();
      } catch (err) {
        showToast(err.message, "error");
      }
    });
  }

  // -------- 执行步骤画布 --------
  function clearSlotDropHighlights() {
    document.querySelectorAll(".slot-card").forEach((c) => {
      c.classList.remove("drop-valid", "drop-invalid", "drop-reorder");
    });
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
    state.agents = state.filterCap === "all"
      ? state.allAgents
      : state.allAgents.filter((a) => (a.capabilities || []).includes(state.filterCap));
    renderAgents();
    renderSlots();
    renderPipelineView();
  }

  function renderSlots() {
    const box = $("slotsContainer");
    if (!box) return;
    if (!state.slots.length) {
      box.innerHTML = `<div class="scan-empty">还没有步骤，点击右上角「+ 添加步骤」开始。</div>`;
      return;
    }

    const agentOptions = (selectedId) => {
      const base = `<option value="">自动分配（按能力匹配）</option>`;
      return (
        base +
        state.allAgents
          .map(
            (a) =>
              `<option value="${escHtml(a.agent_id)}" ${a.agent_id === selectedId ? "selected" : ""}>${escHtml(a.display_name)}</option>`
          )
          .join("")
      );
    };

    const skillOptions = (selectedPath) => {
      const base = `<option value="">不使用指南</option>`;
      const hasCustom = selectedPath && !state.skills.some((s) => s.skill_path === selectedPath);
      const customOpt = hasCustom
        ? `<option value="${escHtml(selectedPath)}" selected>${escHtml(selectedPath)}</option>`
        : "";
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
        const reqSet = new Set(slot.required_capabilities?.length ? slot.required_capabilities : ["text"]);
        const capChips = CAPABILITIES.map(
          (c) => `
          <label class="slot-cap-chip ${reqSet.has(c.key) ? "active" : ""}" data-cap-key="${c.key}">
            <input type="checkbox" value="${c.key}" ${reqSet.has(c.key) ? "checked" : ""} />
            <span>${c.label}</span>
          </label>`
        ).join("");

        return `
        <div class="slot-card" draggable="true" data-slot-idx="${idx}">
          <div class="slot-head">
            <span class="slot-step-pill">第 ${idx + 1} 步</span>
            <div class="slot-order-btns">
              <button type="button" class="btn btn-soft btn-xs" data-move="up" ${idx === 0 ? "disabled" : ""}>前移</button>
              <button type="button" class="btn btn-soft btn-xs" data-move="down" ${idx === state.slots.length - 1 ? "disabled" : ""}>后移</button>
              <button type="button" class="btn btn-danger-soft btn-xs" data-remove="1" ${state.slots.length <= 1 ? "disabled" : ""}>删除</button>
            </div>
          </div>

          <input class="slot-role-input" data-field="role_name" value="${escHtml(slot.role_name)}" placeholder="步骤名称，如：大纲规划" />

          <div class="slot-dropzone">
            <div class="slot-dropzone-label">
              <span>执行工具</span>
              <span class="drop-hint-badge">支持拖入</span>
            </div>
            <select class="slot-select" data-field="bound_agent_id">${agentOptions(slot.bound_agent_id)}</select>
          </div>

          <div>
            <div class="slot-dropzone-label" style="margin-bottom:4px">
              <span>所需能力</span>
            </div>
            <div class="slot-caps-row">${capChips}</div>
          </div>

          <div>
            <div class="slot-dropzone-label" style="margin-bottom:4px">
              <span>步骤指南</span>
            </div>
            <select class="slot-select" data-field="skill_path">${skillOptions(slot.skill_path)}</select>
          </div>

          <div class="slot-approval-row">
            <label class="approval-toggle">
              <input type="checkbox" data-field="require_approval" ${slot.require_approval ? "checked" : ""} />
              <span>完成后需手机确认放行</span>
            </label>
          </div>
        </div>`;
      })
      .join("");

    box.querySelectorAll(".slot-card").forEach((card) => {
      const idx = Number(card.dataset.slotIdx);

      card.addEventListener("dragstart", (e) => {
        if (e.target.closest("input, select, button")) {
          e.preventDefault();
          return;
        }
        state.dragPayload = { type: "slot", index: idx };
        card.classList.add("dragging");
        e.dataTransfer.effectAllowed = "move";
        e.dataTransfer.setData("text/plain", `slot:${idx}`);
      });

      card.addEventListener("dragend", () => {
        card.classList.remove("dragging");
        state.dragPayload = null;
        clearSlotDropHighlights();
      });

      card.addEventListener("dragover", (e) => {
        e.preventDefault();
        if (!state.dragPayload) return;
        if (state.dragPayload.type === "slot") {
          if (state.dragPayload.index !== idx) {
            card.classList.add("drop-reorder");
          }
          return;
        }
        if (state.dragPayload.type === "agent") {
          const check = checkAgentCompatibility(
            state.dragPayload.agentId,
            state.slots[idx].required_capabilities
          );
          card.classList.toggle("drop-valid", check.ok);
          card.classList.toggle("drop-invalid", !check.ok);
        }
      });

      card.addEventListener("dragleave", () => {
        card.classList.remove("drop-valid", "drop-invalid", "drop-reorder");
      });

      card.addEventListener("drop", (e) => {
        e.preventDefault();
        clearSlotDropHighlights();
        const payload = state.dragPayload;
        if (!payload) return;

        if (payload.type === "slot") {
          if (payload.index === idx) return;
          const [moved] = state.slots.splice(payload.index, 1);
          state.slots.splice(idx, 0, moved);
          renderSlots();
          return;
        }

        if (payload.type === "agent") {
          if (payload.agentId === "__auto__") {
            state.slots[idx].bound_agent_id = null;
            renderSlots();
            showToast(`第 ${idx + 1} 步已设为自动分配`, "info", 2200);
            return;
          }
          const check = checkAgentCompatibility(
            payload.agentId,
            state.slots[idx].required_capabilities
          );
          if (!check.ok) {
            showToast(check.reason, "error", 4400);
            return;
          }
          state.slots[idx].bound_agent_id = payload.agentId;
          renderSlots();
          showToast(`已将「${check.agent.display_name}」指派到第 ${idx + 1} 步`, "success", 2400);
        }
      });

      card.querySelector('[data-field="role_name"]').addEventListener("input", (e) => {
        state.slots[idx].role_name = e.target.value;
      });

      const agentSel = card.querySelector('[data-field="bound_agent_id"]');
      agentSel.addEventListener("change", (e) => {
        const chosen = e.target.value || null;
        if (chosen) {
          const check = checkAgentCompatibility(chosen, state.slots[idx].required_capabilities);
          if (!check.ok) {
            showToast(check.reason, "error", 4400);
            e.target.value = state.slots[idx].bound_agent_id || "";
            return;
          }
        }
        state.slots[idx].bound_agent_id = chosen;
      });

      card.querySelector('[data-field="skill_path"]').addEventListener("change", (e) => {
        state.slots[idx].skill_path = e.target.value || null;
      });

      card.querySelector('[data-field="require_approval"]').addEventListener("change", (e) => {
        state.slots[idx].require_approval = e.target.checked;
      });

      card.querySelectorAll(".slot-cap-chip input").forEach((chk) => {
        chk.addEventListener("change", () => {
          const selected = Array.from(card.querySelectorAll(".slot-cap-chip input:checked")).map((i) => i.value);
          const nextCaps = selected.length ? selected : ["text"];
          state.slots[idx].required_capabilities = nextCaps;

          if (state.slots[idx].bound_agent_id) {
            const check = checkAgentCompatibility(state.slots[idx].bound_agent_id, nextCaps);
            if (!check.ok) {
              state.slots[idx].bound_agent_id = null;
              showToast("原指派工具不满足新的能力要求，已切换为自动分配", "info", 3600);
            }
          }
          renderSlots();
        });
      });

      card.querySelector('[data-move="up"]').addEventListener("click", () => {
        if (idx <= 0) return;
        [state.slots[idx - 1], state.slots[idx]] = [state.slots[idx], state.slots[idx - 1]];
        renderSlots();
      });

      card.querySelector('[data-move="down"]').addEventListener("click", () => {
        if (idx >= state.slots.length - 1) return;
        [state.slots[idx + 1], state.slots[idx]] = [state.slots[idx], state.slots[idx + 1]];
        renderSlots();
      });

      card.querySelector('[data-remove="1"]').addEventListener("click", () => {
        if (state.slots.length <= 1) return;
        state.slots.splice(idx, 1);
        renderSlots();
      });
    });
  }

  function setCanvasLocked(locked) {
    $("canvasLockOverlay").classList.toggle("hidden", !locked);
    $("addSlotBtn").disabled = locked;
    $("saveSlotsBtn").disabled = locked;
  }

  function updateHeroStatus(status) {
    state.activeTaskStatus = status;
    const pill = $("heroStatusPill");
    pill.className = "hero-status-pill";
    const map = {
      idle: { text: "待命", cls: "" },
      queued: { text: "准备中", cls: "is-running" },
      running: { text: "运行中", cls: "is-running" },
      waiting_approval: { text: "等待确认", cls: "is-waiting" },
      completed: { text: "已完成", cls: "is-done" },
      stopped: { text: "已停止", cls: "is-stopped" },
      failed: { text: "执行失败", cls: "is-stopped" },
    };
    const item = map[status] || { text: status, cls: "" };
    pill.textContent = item.text;
    if (item.cls) pill.classList.add(item.cls);

    const active = ["queued", "running", "waiting_approval"].includes(status);
    setCanvasLocked(active);
    $("runTaskBtn").disabled = active;
    $("forceStopTaskBtn").classList.toggle("hidden", !active);
    $("approveTaskBtn").classList.toggle("hidden", status !== "waiting_approval");
  }

  function initWorkbench() {
    $("addSlotBtn").addEventListener("click", () => {
      state.slots.push({
        slot_id: "",
        step_order: state.slots.length + 1,
        role_name: `步骤 ${state.slots.length + 1}`,
        bound_agent_id: null,
        required_capabilities: ["text"],
        skill_path: "skills_builtin/02_executor.md",
        require_approval: false,
      });
      renderSlots();
    });

    $("saveSlotsBtn").addEventListener("click", async () => {
      const btn = $("saveSlotsBtn");
      btn.disabled = true;
      btn.textContent = "保存中...";
      try {
        const normalized = state.slots.map((s, i) => ({
          slot_id: s.slot_id || null,
          step_order: i + 1,
          role_name: (s.role_name || `步骤 ${i + 1}`).trim(),
          bound_agent_id: s.bound_agent_id || null,
          required_capabilities: s.required_capabilities?.length ? s.required_capabilities : ["text"],
          skill_path: s.skill_path || null,
          require_approval: Boolean(s.require_approval),
        }));
        const res = await apiFetch("/api/workflows/slots", {
          method: "PUT",
          body: JSON.stringify({ flow_id: "default", slots: normalized }),
        });
        state.slots = res.slots || [];
        renderSlots();
        showToast("步骤已保存", "success", 2600);
      } catch (err) {
        showToast(err.message, "error");
      } finally {
        btn.disabled = false;
        btn.textContent = "保存";
      }
    });

    $("runTaskBtn").addEventListener("click", async () => {
      const prompt = $("taskPromptInput").value.trim();
      if (!prompt) {
        showToast("请先输入任务内容", "error");
        $("taskPromptInput").focus();
        return;
      }
      try {
        const res = await apiFetch("/api/tasks/run", {
          method: "POST",
          body: JSON.stringify({
            prompt,
            flow_id: "default",
            extra_input: $("taskExtraInput").value.trim(),
          }),
        });
        state.activeTaskId = res.task_id;
        $("plPromptInput").value = prompt;
        $("plExtraInput").value = $("taskExtraInput").value.trim();
        updateHeroStatus("running");
        showToast(
          state.viewMode === "pipeline"
            ? "任务总管已一键派活，正在依次接力施工"
            : `任务 ${res.task_id} 已开始运行 (v${res.version})`,
          "success",
          2800
        );
        startTaskPolling(res.task_id);
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    $("approveTaskBtn").addEventListener("click", async () => {
      if (!state.activeTaskId) return;
      try {
        const res = await apiFetch(`/api/tasks/${encodeURIComponent(state.activeTaskId)}/approve`, {
          method: "POST",
        });
        showToast(res.message || "已放行，继续执行下一步", "success");
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    $("forceStopTaskBtn").addEventListener("click", async () => {
      if (!state.activeTaskId) return;
      try {
        const res = await apiFetch(`/api/tasks/${encodeURIComponent(state.activeTaskId)}/force-stop`, {
          method: "POST",
        });
        showToast(res.message || "任务已停止", "info", 3600);
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    $("copyDeliverableBtn").addEventListener("click", async () => {
      const text = state.latestDeliverable || $("liveTaskDeliverable").textContent || "";
      if (!text.trim()) {
        showToast("暂无可复制的内容", "info");
        return;
      }
      try {
        await navigator.clipboard.writeText(text);
        showToast("结果已复制", "success", 2400);
      } catch {
        const ta = document.createElement("textarea");
        ta.value = text;
        document.body.appendChild(ta);
        ta.select();
        document.execCommand("copy");
        ta.remove();
        showToast("结果已复制", "success", 2400);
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
        if (summary.includes("顶班") || summary.includes("切换") || st.includes("fallback")) {
          cls = "status-fallback";
        } else if (st.includes("wait") || st.includes("approval")) {
          cls = "status-waiting";
        } else if (st.includes("fail") || st.includes("error") || st.includes("stop")) {
          cls = "status-error";
        } else if (st.includes("done") || st.includes("ok") || st.includes("complete")) {
          cls = "status-done";
        }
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

  function startTaskPolling(taskId) {
    clearInterval(state.taskPollTimer);
    const poll = async () => {
      try {
        const data = await apiFetch(`/api/tasks/${encodeURIComponent(taskId)}`);
        state.activeTaskData = data;
        $("liveTaskBadge").textContent = `${taskId} · status=${data.status} · v${data.version} · lock=${data.lock_state}${data.author_agent ? ` · author=${data.author_agent}` : ""}`;
        updateHeroStatus(data.status);
        renderTimeline(data.logs || []);

        const output = data.deliverable || data.summary || "正在生成结果...";
        state.latestDeliverable = data.deliverable || "";
        $("liveTaskDeliverable").textContent = output;
        const devEnvEl = $("devRawEnvelope");
        if (devEnvEl) {
          devEnvEl.textContent = JSON.stringify(
            {
              task_id: data.task_id,
              status: data.status,
              version: data.version,
              lock_state: data.lock_state,
              author_agent: data.author_agent,
              current_slot_id: data.current_slot_id,
              envelope: data.envelope || {},
            },
            null,
            2
          );
        }

        renderPipelineView();

        if (["completed", "stopped", "failed"].includes(data.status)) {
          clearInterval(state.taskPollTimer);
          state.taskPollTimer = null;
          loadAgents().catch(() => {});
        }
      } catch {
        // 静默重试
      }
    };
    poll();
    state.taskPollTimer = setInterval(poll, 1100);
  }

  // -------- 离线轻量 Markdown 渲染器（零外部依赖） --------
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
        if (inList) {
          out.push("</ul>");
          inList = false;
        }
        if (inCode) {
          out.push(`<pre><code>${escHtml(codeBuf.join("\n"))}</code></pre>`);
          codeBuf = [];
          inCode = false;
        } else {
          inCode = true;
        }
        continue;
      }
      if (inCode) {
        codeBuf.push(rawLine);
        continue;
      }
      if (!line.trim()) {
        if (inList) {
          out.push("</ul>");
          inList = false;
        }
        continue;
      }
      if (/^#{1,3}\s+/.test(line)) {
        if (inList) {
          out.push("</ul>");
          inList = false;
        }
        const level = line.match(/^(#{1,3})/)[1].length;
        out.push(`<h${level}>${inlineFmt(line.replace(/^#{1,3}\s+/, ""))}</h${level}>`);
        continue;
      }
      if (/^[-*•]\s+/.test(line)) {
        if (!inList) {
          out.push("<ul>");
          inList = true;
        }
        out.push(`<li>${inlineFmt(line.replace(/^[-*•]\s+/, ""))}</li>`);
        continue;
      }
      if (inList) {
        out.push("</ul>");
        inList = false;
      }
      out.push(`<p>${inlineFmt(line)}</p>`);
    }
    if (inList) out.push("</ul>");
    if (inCode) out.push(`<pre><code>${escHtml(codeBuf.join("\n"))}</code></pre>`);
    return out.join("");
  }

  // -------- 双视图模式持久化与流水线视图渲染 --------
  function applyViewMode(mode) {
    const resolved = mode === "developer" ? "developer" : "pipeline";
    state.viewMode = resolved;
    const isDev = resolved === "developer";

    $("pipelineView").classList.toggle("hidden", isDev);
    $("developerView").classList.toggle("hidden", !isDev);
    $("filterPills").classList.toggle("hidden", !isDev);

    const toggleBtn = $("quickViewToggleBtn");
    toggleBtn.classList.toggle("is-developer", isDev);
    $("quickViewToggleText").textContent = isDev ? "开发者看板" : "流水线视图";

    document.querySelectorAll('input[name="view_mode"]').forEach((r) => {
      r.checked = r.value === resolved;
    });
    $("radioCardPipeline").classList.toggle("active", !isDev);
    $("radioCardDeveloper").classList.toggle("active", isDev);

    if (!isDev) {
      renderPipelineView();
    }
  }

  async function persistViewMode(mode, silent = false) {
    const resolved = mode === "developer" ? "developer" : "pipeline";
    applyViewMode(resolved);
    try {
      await apiFetch("/api/settings", {
        method: "POST",
        body: JSON.stringify({ view_mode: resolved }),
      });
      if (!silent) {
        showToast(
          resolved === "developer"
            ? "已切换至「开发者看板（完整调试）」"
            : "已切换至「流水线视图（推荐）」",
          "info",
          2400
        );
      }
    } catch (err) {
      showToast(`保存视图模式失败：${err.message}`, "error");
    }
  }

  async function loadSettings() {
    try {
      const cfg = await apiFetch("/api/settings");
      applyViewMode(cfg.view_mode || "pipeline");
    } catch {
      applyViewMode("pipeline");
    }
  }

  function renderPipelineView() {
    const slots = state.slots || [];
    const total = slots.length || 1;
    const task = state.activeTaskData;
    const rawStatus = task ? String(task.status || "IDLE") : "IDLE";
    const upperStatus = rawStatus.toUpperCase();
    const stepResults = (task && Array.isArray(task.step_results)) ? task.step_results : [];
    const logs = (task && Array.isArray(task.logs)) ? task.logs : [];

    // 计算当前阶段与完成度
    const resultBySlot = new Map();
    for (const sr of stepResults) {
      if (sr && sr.slot_id) resultBySlot.set(sr.slot_id, sr);
    }

    let currentIdx = -1;
    if (task && task.current_slot_id) {
      currentIdx = slots.findIndex((s) => s.slot_id === task.current_slot_id);
    }
    const completedCount =
      upperStatus === "COMPLETED"
        ? total
        : slots.filter((s, idx) => {
            if (resultBySlot.has(s.slot_id) && idx !== currentIdx) return true;
            return currentIdx > 0 && idx < currentIdx;
          }).length;

    const currentStepNum =
      upperStatus === "COMPLETED"
        ? total
        : currentIdx >= 0
          ? currentIdx + 1
          : Math.min(total, completedCount);

    const activeSlot = currentIdx >= 0 ? slots[currentIdx] : slots[0];
    const activeAgent = activeSlot && activeSlot.bound_agent_id
      ? state.allAgents.find((a) => a.agent_id === activeSlot.bound_agent_id)
      : null;
    const activeRole = CM.resolveNodeRole(activeSlot, activeAgent);

    let mappedStatusText = CM.mapStatus(rawStatus);
    if (upperStatus === "RUNNING" && activeRole.key === "dsh_inspector") {
      mappedStatusText = CM.mapStatus("DSH_CHECKING");
    }

    // 顶部全局进度条与状态徽章
    if (!task) {
      $("plProgressHeadline").textContent = `当前进度 0/${total}：${CM.mapStatus("IDLE")}`;
    } else if (upperStatus === "COMPLETED") {
      $("plProgressHeadline").textContent = `当前进度 ${total}/${total}：${CM.mapStatus("COMPLETED")}`;
    } else {
      $("plProgressHeadline").textContent = `当前进度 ${currentStepNum}/${total}：${mappedStatusText}`;
    }

    const pct = upperStatus === "COMPLETED"
      ? 100
      : task
        ? Math.min(95, Math.max(8, Math.round(((completedCount + (upperStatus === "RUNNING" ? 0.5 : 0.25)) / total) * 100)))
        : 0;
    $("plProgressFill").style.width = `${pct}%`;

    const statusPill = $("plStatusPill");
    statusPill.textContent = mappedStatusText;
    statusPill.className = "pl-status-pill";
    if (["RUNNING", "QUEUED"].includes(upperStatus)) statusPill.classList.add("is-running");
    else if (upperStatus === "WAITING_APPROVAL") statusPill.classList.add("is-waiting");
    else if (upperStatus === "COMPLETED") statusPill.classList.add("is-done");
    else if (["FAILED", "STOPPED"].includes(upperStatus)) statusPill.classList.add("is-error");

    // 异常/质检拦截/额度切换人话提示条
    const noticeBox = $("plNoticeBanner");
    const lastAlertLog = [...logs]
      .reverse()
      .find((l) => /fail|error|revise|cooldown|fallback|stop|reject|schema|author|version|429|顶班|拦截|打回/i.test(`${l.status} ${l.summary}`));
    if (lastAlertLog && upperStatus !== "COMPLETED") {
      const friendly = CM.humanizeError(lastAlertLog.summary || lastAlertLog.status);
      noticeBox.textContent = `流程提示：${friendly}`;
      noticeBox.classList.remove("hidden");
    } else {
      noticeBox.classList.add("hidden");
    }

    // 按钮显隐联动
    const isRunning = ["QUEUED", "RUNNING", "WAITING_APPROVAL"].includes(upperStatus);
    $("plDispatchBtn").disabled = isRunning;
    $("plStopBtn").classList.toggle("hidden", !isRunning);
    $("plApproveBtn").classList.toggle("hidden", upperStatus !== "WAITING_APPROVAL");
    $("plRejectBtn").classList.toggle("hidden", upperStatus !== "WAITING_APPROVAL");
    $("plRetryBtn").classList.toggle("hidden", !["FAILED", "STOPPED"].includes(upperStatus));
    $("plArchiveBtn").classList.toggle("hidden", upperStatus !== "COMPLETED");

    // 动态串联接力车道渲染
    $("plStepSummaryHint").textContent = `共 ${slots.length} 个接力步骤`;
    const lane = $("plRelayLane");
    if (!slots.length) {
      lane.innerHTML = `<div class="scan-empty" style="width:100%">暂无流水线步骤，点击右上角「调整步骤」添加。</div>`;
    } else {
      const parts = [];
      slots.forEach((slot, idx) => {
        const boundAgent = slot.bound_agent_id
          ? state.allAgents.find((a) => a.agent_id === slot.bound_agent_id)
          : null;
        const roleInfo = CM.resolveNodeRole(slot, boundAgent);
        const sr = resultBySlot.get(slot.slot_id);

        let cardCls = "is-pending";
        let stateLabel = "等待上一棒交卷";
        if (upperStatus === "COMPLETED" || (sr && idx !== currentIdx && (currentIdx < 0 || idx < currentIdx))) {
          cardCls = "is-done";
          stateLabel = "已交卷";
        } else if (task && idx === currentIdx) {
          if (upperStatus === "WAITING_APPROVAL") {
            cardCls = "is-waiting";
            stateLabel = CM.mapStatus("WAIT_HUMAN");
          } else if (upperStatus === "FAILED") {
            cardCls = "is-rejected";
            stateLabel = CM.mapStatus("REJECTED_BY_DSH");
          } else if (upperStatus === "RUNNING" || upperStatus === "QUEUED") {
            cardCls = "is-active";
            stateLabel = roleInfo.key === "dsh_inspector" ? CM.mapStatus("DSH_CHECKING") : CM.mapStatus("RUNNING");
          } else if (upperStatus === "STOPPED") {
            cardCls = "is-rejected";
            stateLabel = CM.mapStatus("STOPPED");
          }
        }

        // 仅展示精简 Markdown 成果摘要，隐藏原始 JSON / 耗时 / Token
        let summaryMd = "";
        if (sr && (sr.summary || sr.deliverable)) {
          summaryMd = renderSimpleMarkdown(sr.summary || String(sr.deliverable || "").slice(0, 260));
        } else if (cardCls === "is-active") {
          summaryMd = `<p>${escHtml(roleInfo.subtitle)} 正在处理中，请稍候...</p>`;
        } else if (cardCls === "is-waiting") {
          summaryMd = renderSimpleMarkdown((task && task.summary) || "本阶段已提交成果，等待你拍板放行进入下一棒。");
        } else if (cardCls === "is-done") {
          summaryMd = `<p>本阶段已顺利交卷，已自动传递工序交接单至下一棒。</p>`;
        } else {
          summaryMd = `<p>等待上一棒交卷后自动接力启动。</p>`;
        }

        parts.push(`
          <article class="pl-node-card ${cardCls}">
            <div class="pl-node-top">
              <span class="pl-node-step">第 ${idx + 1} 棒</span>
              <span class="pl-node-state">${escHtml(stateLabel)}</span>
            </div>
            <div class="pl-node-role">${escHtml(roleInfo.title)}</div>
            <div class="pl-node-subtitle">${escHtml(roleInfo.subtitle)}</div>
            <div class="pl-node-summary">${summaryMd}</div>
          </article>
        `);

        if (idx < slots.length - 1) {
          const arrowCls =
            cardCls === "is-done"
              ? "is-done"
              : cardCls === "is-active" || cardCls === "is-waiting"
                ? "is-flowing"
                : "";
          parts.push(`<div class="pl-arrow-connector ${arrowCls}" aria-hidden="true">→</div>`);
        }
      });
      lane.innerHTML = parts.join("");
    }

    // 交付物优先 Markdown 预览
    const delivEl = $("plDeliverableMarkdown");
    if (task && (task.deliverable || task.summary)) {
      delivEl.innerHTML = renderSimpleMarkdown(task.deliverable || task.summary);
    } else {
      delivEl.innerHTML = `<p>派发任务后，最终成果会以清晰排版展示在这里。</p>`;
    }

    // 折叠式黑匣子抽屉（原始 JSON 通信信封与底层日志）
    if (task) {
      $("plBlackboxMeta").textContent = `task_id=${task.task_id} · status=${task.status} · version=v${task.version} · lock=${task.lock_state}`;
      $("plRawEnvelope").textContent = JSON.stringify(task.envelope || {}, null, 2);
      $("plRawLogs").textContent = JSON.stringify(logs, null, 2);
    } else {
      $("plBlackboxMeta").textContent = "暂无通信记录（派发任务后可在此查看原始工序交接单 JSON）";
      $("plRawEnvelope").textContent = "{}";
      $("plRawLogs").textContent = "[]";
    }
  }

  function initViewModeAndSettings() {
    // 顶部低调快捷切换胶囊
    $("quickViewToggleBtn").addEventListener("click", () => {
      const next = state.viewMode === "pipeline" ? "developer" : "pipeline";
      persistViewMode(next);
    });

    // 快捷键 Ctrl + Shift + D 一键切换双视图
    document.addEventListener("keydown", (e) => {
      if (e.ctrlKey && e.shiftKey && e.key.toLowerCase() === "d") {
        e.preventDefault();
        const next = state.viewMode === "pipeline" ? "developer" : "pipeline";
        persistViewMode(next);
      }
    });

    // 设置面板弹窗
    const openSettings = () => $("settingsModal").classList.remove("hidden");
    const closeSettings = () => $("settingsModal").classList.add("hidden");
    $("openSettingsBtn").addEventListener("click", openSettings);
    $("closeSettingsBtn").addEventListener("click", closeSettings);
    $("settingsModal").addEventListener("click", (e) => {
      if (e.target === $("settingsModal")) closeSettings();
    });

    document.querySelectorAll('input[name="view_mode"]').forEach((radio) => {
      radio.addEventListener("change", () => {
        if (radio.checked) {
          persistViewMode(radio.value);
        }
      });
    });

    // 流水线视图快捷按钮
    $("plOpenAddToolBtn").addEventListener("click", () => {
      $("addToolModal").classList.remove("hidden");
      switchAddToolTab("local");
    });

    $("plManageStepsBtn").addEventListener("click", () => {
      persistViewMode("developer");
    });

    $("plJumpDevBtn").addEventListener("click", () => {
      persistViewMode("developer");
    });

    $("plDispatchBtn").addEventListener("click", () => {
      const prompt = $("plPromptInput").value.trim();
      if (!prompt) {
        showToast("请先告诉任务总管你想做什么", "error");
        $("plPromptInput").focus();
        return;
      }
      $("taskPromptInput").value = prompt;
      $("taskExtraInput").value = $("plExtraInput").value.trim();
      $("runTaskBtn").click();
    });

    $("plApproveBtn").addEventListener("click", () => $("approveTaskBtn").click());
    $("plStopBtn").addEventListener("click", () => $("forceStopTaskBtn").click());
    $("plCopyDeliverableBtn").addEventListener("click", () => $("copyDeliverableBtn").click());

    $("plRejectBtn").addEventListener("click", async () => {
      if (!state.activeTaskId) return;
      $("forceStopTaskBtn").click();
      showToast("已打回返工，可微调需求后点击「重跑这一步」", "info", 3600);
    });

    $("plRetryBtn").addEventListener("click", () => {
      const prompt = $("plPromptInput").value.trim() || (state.activeTaskData && state.activeTaskData.original_prompt) || "";
      if (!prompt) {
        showToast("请先输入任务内容", "error");
        return;
      }
      $("plPromptInput").value = prompt;
      $("taskPromptInput").value = prompt;
      $("runTaskBtn").click();
    });

    $("plArchiveBtn").addEventListener("click", () => {
      showToast("已完工存档！进度看板已自动写入本机数据目录", "success", 3200);
    });
  }

  // -------- 手机扫码遥控（含发令频道二维码、远程安全 PIN 与远程派活自动接管） --------
  let lastSeenRemoteCmdId = null;

  function renderNtfyPairing(info) {
    state.ntfyPairing = info;
    $("qrImgHttps").src = info.https_qr || "";
    $("qrImgDeeplink").src = info.deep_link_qr || "";
    if ($("qrImgCmd")) $("qrImgCmd").src = info.in_qr || "";
    $("httpsUrlPreview").textContent = info.https_url || "";
    $("deepLinkPreview").textContent = info.deep_link || "";
    if ($("cmdUrlPreview")) $("cmdUrlPreview").textContent = info.in_https_url || "";
    $("openNtfyAppLink").href = info.deep_link || "#";
    $("ntfyMaskedTopic").textContent = info.out_topic_masked || info.out_topic || "";
    if ($("ntfyPinInput") && document.activeElement !== $("ntfyPinInput")) {
      $("ntfyPinInput").value = info.remote_pin || "8848";
    }
    if ($("ntfyServerInput").value.trim() !== (info.server_url || "")) {
      $("ntfyServerInput").value = info.server_url || "https://ntfy.sh";
    }
    $("ntfyListenerStatus").textContent = info.listener_connected
      ? "连接状态：已连接"
      : info.listener_running
        ? "连接状态：重连中..."
        : "连接状态：就绪";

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
          showToast(`收到手机远程派活，已启动任务 ${fb.task_id}`, "success", 3800);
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
    } catch (err) {
      showToast(`获取配对信息失败：${err.message}`, "error");
    }
  }

  function initMobileRemoteModal() {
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
    $("mobileRemoteModal").addEventListener("click", (e) => {
      if (e.target === $("mobileRemoteModal")) close();
    });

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

    if ($("copyCmdTopicBtn")) {
      $("copyCmdTopicBtn").addEventListener("click", async () => {
        const topic = state.ntfyPairing?.in_topic || "";
        if (!topic) return;
        try {
          await navigator.clipboard.writeText(topic);
          showToast("已复制手机发令频道号（在 ntfy 里往该频道发含 PIN 消息即可远程派活）", "success", 3600);
        } catch {
          showToast(`发令频道号：${topic}`, "info", 5000);
        }
      });
    }

    if ($("togglePinBtn")) {
      $("togglePinBtn").addEventListener("click", () => {
        const inp = $("ntfyPinInput");
        const isPwd = inp.type === "password";
        inp.type = isPwd ? "text" : "password";
        $("togglePinBtn").textContent = isPwd ? "隐藏" : "显示";
      });
    }

    if ($("savePinBtn")) {
      $("savePinBtn").addEventListener("click", async () => {
        const newPin = ($("ntfyPinInput").value || "").trim();
        if (newPin.length < 4) {
          showToast("为了防止误触发，远程安全 PIN 至少设置 4 位字符或数字", "error", 3600);
          return;
        }
        try {
          const info = await apiFetch("/api/ntfy/pin", {
            method: "PUT",
            body: JSON.stringify({ pin: newPin }),
          });
          renderNtfyPairing(info);
          showToast(`远程安全 PIN 已更新！手机发消息任意位置包含「${newPin}」即可远程派活`, "success", 4200);
        } catch (err) {
          showToast(err.message, "error");
        }
      });
    }

    $("copyTopicBtn").addEventListener("click", async () => {
      const topic = state.ntfyPairing?.out_topic || "";
      if (!topic) return;
      try {
        await navigator.clipboard.writeText(topic);
        showToast("已复制频道号", "success", 2600);
      } catch {
        showToast(`频道号：${topic}`, "info", 4800);
      }
    });

    $("resetTopicBtn").addEventListener("click", async () => {
      const btn = $("resetTopicBtn");
      btn.disabled = true;
      try {
        const info = await apiFetch("/api/ntfy/reset", { method: "POST" });
        renderNtfyPairing(info);
        showToast("已更换为新频道，旧链接已失效", "success", 3400);
      } catch (err) {
        showToast(err.message, "error");
      } finally {
        btn.disabled = false;
      }
    });

    $("saveNtfyServerBtn").addEventListener("click", async () => {
      const serverUrl = $("ntfyServerInput").value.trim();
      if (!serverUrl) return;
      try {
        const info = await apiFetch("/api/ntfy/config", {
          method: "PUT",
          body: JSON.stringify({ server_url: serverUrl }),
        });
        renderNtfyPairing(info);
        showToast("服务器地址已更新", "success", 2600);
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    $("sendNtfyTestBtn").addEventListener("click", async () => {
      const btn = $("sendNtfyTestBtn");
      btn.disabled = true;
      btn.textContent = "发送中...";
      try {
        const res = await apiFetch("/api/ntfy/test", { method: "POST" });
        if (res.ok) {
          showToast("测试通知已发送，可在手机上点击按钮试试效果", "success", 4600);
        } else {
          showToast(res.message || "发送失败", "error", 5200);
        }
        if (res.pairing) renderNtfyPairing(res.pairing);
      } catch (err) {
        showToast(err.message, "error");
      } finally {
        btn.disabled = false;
        btn.textContent = "发送测试通知";
      }
    });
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
    initWorkbench();
    initMobileRemoteModal();
    initViewModeAndSettings();

    try {
      await Promise.all([loadSettings(), loadPresets(), loadWorkbenchData()]);
      // 轻轮询手机远程派活回执（有新远程任务时自动接管直播）
      setInterval(() => {
        apiFetch("/api/ntfy/pairing")
          .then((info) => {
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
