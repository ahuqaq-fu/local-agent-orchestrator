/* 流水线协同 · 全界面大白话文案映射字典（仅在「流水线视图」生效，「开发者看板」保持原始技术字段） */

(() => {
  "use strict";

  const ROLE_SUBTITLES = {
    orchestrator: "任务总管",
    planner_agy: "方案规划师（agy · 拆解与终审）",
    executor: "现场施工员（自动执行）",
    dsh_inspector: "质检监工（dsh · 仅核对标准，无修改权）",
  };

  const STATUS_LABELS = {
    IDLE: "等待拆解",
    PENDING: "等待拆解",
    QUEUED: "等待拆解",
    RUNNING: "正在施工",
    EXECUTING: "正在施工",
    REVIEWING: "DSH 质检核验中",
    DSH_CHECKING: "DSH 质检核验中",
    REJECTED_BY_DSH: "DSH 质检拦截（已打回重写）",
    FAILED_VALIDATION: "DSH 质检拦截（已打回重写）",
    REVISE: "DSH 质检拦截（已打回重写）",
    WAIT_HUMAN: "等待你拍板",
    PENDING_APPROVAL: "等待你拍板",
    WAITING_APPROVAL: "等待你拍板",
    COMPLETED: "已验收归档",
    ARCHIVED: "已验收归档",
    DONE: "已验收归档",
    COOLDOWN: "节点限额冷却中",
    RATE_LIMITED: "节点限额冷却中",
    STOPPED: "已暂停施工",
    FAILED: "本轮施工受阻",
  };

  const ACTION_LABELS = {
    dispatch: "一键派活",
    approve: "拍板放行",
    reject: "打回返工",
    retry: "重跑这一步",
    archive: "完工存档",
    envelope: "工序交接单",
    orchestrator: "任务总管",
  };

  const ERROR_RULES = [
    {
      pattern: /json|schema|解析|格式不合法|电子面单/i,
      message: "交接单格式不规范，质检已自动退回重填",
    },
    {
      pattern: /author|越权|无权|权限拦截|permission/i,
      message: "权限拦截：该工具无权修改核心方案，已自动阻止",
    },
    {
      pattern: /version|cas|乐观锁|并发冲突|版本冲突/i,
      message: "任务进度已更新，系统已自动同步最新状态",
    },
    {
      pattern: /429|rate[_\s-]?limit|quota|额度|限流/i,
      message: "当前主力工具额度已满，正在为您自动切换备用工具",
    },
    {
      pattern: /timeout|超时/i,
      message: "当前工具响应超时，已自动切换备用工具继续执行（非额度已满）",
    },
    {
      pattern: /playwright|未安装|找不到指定的本地程序/i,
      message: "当前网页端工具尚未安装 Playwright 依赖，已自动切换本地工具接力",
    },
    {
      pattern: /cooldown|顶班|备用工具|fallback/i,
      message: "当前工具本次执行未成功，已自动切换备用工具接力（可展开底层日志查看原因）",
    },
  ];

  /**
   * 根据步骤岗位与绑定工具自动识别在「流水线视图」中的大白话角色身份。
   */
  function resolveNodeRole(slot, agent) {
    const roleText = String((slot && slot.role_name) || "").toLowerCase();
    const skillText = String((slot && slot.skill_path) || "").toLowerCase();
    const agentName = String((agent && agent.display_name) || "").toLowerCase();
    const cmdPath = String((agent && agent.endpoint_config && agent.endpoint_config.command_path) || "").toLowerCase();
    const caps = new Set((slot && slot.required_capabilities) || []);
    const combined = `${roleText} ${skillText} ${agentName} ${cmdPath}`;

    if (
      combined.includes("dsh") ||
      caps.has("routing") ||
      caps.has("reporting") ||
      combined.includes("质检") ||
      combined.includes("审校") ||
      combined.includes("校验") ||
      combined.includes("review")
    ) {
      return {
        key: "dsh_inspector",
        title: (slot && slot.role_name) || "质检核验",
        subtitle: ROLE_SUBTITLES.dsh_inspector,
        badge: "质检",
      };
    }

    if (
      combined.includes("agy") ||
      combined.includes("antigravity") ||
      combined.includes("规划") ||
      combined.includes("架构") ||
      combined.includes("拆解") ||
      combined.includes("planner")
    ) {
      return {
        key: "planner_agy",
        title: (slot && slot.role_name) || "方案规划",
        subtitle: ROLE_SUBTITLES.planner_agy,
        badge: "规划",
      };
    }

    return {
      key: "executor",
      title: (slot && slot.role_name) || "任务执行",
      subtitle: ROLE_SUBTITLES.executor,
      badge: "施工",
    };
  }

  function mapStatus(rawStatus) {
    const key = String(rawStatus || "IDLE").trim().toUpperCase();
    return STATUS_LABELS[key] || STATUS_LABELS.IDLE;
  }

  function humanizeError(rawText) {
    const text = String(rawText || "").trim();
    if (!text) return "";
    for (const rule of ERROR_RULES) {
      if (rule.pattern.test(text)) {
        return rule.message;
      }
    }
    return text;
  }

  window.COPY_MAPPING = {
    ROLE_SUBTITLES,
    STATUS_LABELS,
    ACTION_LABELS,
    ERROR_RULES,
    resolveNodeRole,
    mapStatus,
    humanizeError,
  };
})();
