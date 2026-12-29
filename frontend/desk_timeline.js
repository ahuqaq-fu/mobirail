/* MobiRail 桌面端 · 任务详情到会话时间线条目转换器（纯函数模块，无网络副作用） */
(() => {
  "use strict";

  const LIVE_STATUSES = new Set(["queued", "running", "waiting_approval", "paused"]);

  const ERROR_CATEGORIES = [
    {
      key: "stopped",
      label: "主动停止",
      test: (text, status) => status === "stopped" || status === "cancelled" || /主动停止|已停止|紧急停止|cancelled|stopped/i.test(text),
    },
    {
      key: "authorization",
      label: "等待授权",
      test: text => /认证失效|完成授权|授权验证|需要验证|主动授权|人机验证/.test(text),
    },
    {
      key: "crashed",
      label: "程序异常退出",
      test: text => /程序异常退出|程序崩溃/.test(text),
    },
    {
      key: "network",
      label: "网络连接异常",
      test: (text) => /network|fetch|econnrefused|econnreset|dns|socket|断网|连接中断|无法连接|connection refused|offline/i.test(text),
    },
    {
      key: "quota",
      label: "额度不足",
      test: text => /quota|额度耗尽|额度不足|余额不足/i.test(text),
    },
    {
      key: "rate_limit",
      label: "请求过于频繁",
      test: text => /429|rate[_ -]?limit|限流|请求受限|请求过于频繁/i.test(text),
    },
    {
      key: "permission",
      label: "权限被拒绝",
      test: (text) => /401|403|unauthorized|forbidden|permission|越权|无权|权限拒绝|权限不足|token/i.test(text),
    },
    {
      key: "timeout",
      label: "执行超时",
      test: (text) => /timeout|timed out|deadline|超时/i.test(text),
    },
  ];

  /**
   * 分类错误原因：无法可靠判定时返回“原因待核实”，绝不把普通连接失败误报为额度耗尽。
   */
  function classifyTaskError(rawText, rawStatus) {
    const text = String(rawText || "").trim();
    const status = String(rawStatus || "").trim().toLowerCase();
    for (const rule of ERROR_CATEGORIES) {
      if (rule.test(text, status)) {
        return { key: rule.key, label: rule.label };
      }
    }
    return { key: "unknown", label: "原因待核实" };
  }

  function formatDurationMs(ms) {
    if (!Number.isFinite(ms) || ms < 0) return "";
    const sec = Math.floor(ms / 1000);
    if (sec < 60) return `${sec} 秒`;
    const min = Math.floor(sec / 60);
    const rem = sec % 60;
    return rem ? `${min} 分 ${rem} 秒` : `${min} 分钟`;
  }

  function formatTimeShort(iso) {
    if (!iso) return "";
    try {
      const d = new Date(iso);
      if (Number.isNaN(d.getTime())) return String(iso).slice(11, 19) || String(iso);
      return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
    } catch {
      return "";
    }
  }

  function safeFileName(item) {
    if (!item) return "";
    if (typeof item === "string") return item.split(/[\\/]/).pop() || item;
    if (item.name) return String(item.name);
    if (item.path) return String(item.path).split(/[\\/]/).pop() || "";
    return "";
  }

  function cleanAgentDisplayName(agent) {
    if (!agent) return "自动分配";
    const raw = String(agent.display_name || agent.model_name || agent.agent_id || "").trim();
    const portMatch = raw.match(/[·\s](\d{4,5})[）)]?$/);
    let name = raw
      .replace(/^(网页端(?: AI)?|本地 CLI|本地 ACP|本机服务|云端 API)\s*[-–—·]\s*/i, "")
      .replace(/[（(][^（）()]*[）)]\s*$/g, "")
      .replace(/^Google\s+Gemini(?:\s+CLI)?$/i, "Gemini")
      .replace(/^OpenAI\s+Codex(?:\s+CLI)?$/i, "Codex")
      .trim();
    if (!name) name = raw;
    if (portMatch && !name.includes(portMatch[1])) name = `${name} · ${portMatch[1]}`;
    const trans = agent.endpoint_config && agent.endpoint_config.cli_transport;
    if (trans === "codex_server") return `${name} (原生)`;
    if (agent.adapter_type === "cli_mcp" && trans === "acp") return `${name} (ACP)`;
    if (agent.adapter_type === "web_playwright") return `${name} 网页`;
    if (agent.adapter_type === "cli_mcp" && /^(Gemini|Codex)$/i.test(name)) return `${name} CLI`;
    return name;
  }

  function resolveAgentLabel(agentId, allAgents) {
    if (!agentId) return "自动分配";
    const found = (allAgents || []).find((a) => a.agent_id === agentId);
    if (!found) return String(agentId);
    return cleanAgentDisplayName(found);
  }

  function resolveTransportBadge(agent) {
    if (!agent) return { key: "auto", label: "自动" };
    const t = String(agent.transport || agent.adapter_type || agent.provider_type || "").toLowerCase();
    const cfg = agent.endpoint_config || {};
    const cfgT = String(cfg.transport || cfg.protocol || "").toLowerCase();
    if (t.includes("acp") || cfgT === "acp") return { key: "acp", label: "ACP" };
    if (t.includes("codex_server") || cfgT === "codex_server") return { key: "codex_server", label: "Codex 原生" };
    if (t.includes("web") || cfg.web_site || cfg.site) return { key: "web", label: "网页自动化" };
    if (t.includes("cli") || cfg.command_path) return { key: "cli", label: "CLI" };
    if (t.includes("local") || String(cfg.base_url || "").includes("127.0.0.1") || String(cfg.base_url || "").includes("localhost")) {
      return { key: "local_http", label: "本地 HTTP" };
    }
    return { key: "cloud_api", label: "云端 API" };
  }

  /**
   * 核心转换函数：任务详情 → 标准化时间线条目列表
   * 每条包含：id, taskId, stepId, agentId, kind, status, time, summary, artifactRef (+ 展示用辅助字段)
   * 未来后端提供原生事件流时，只需替换此函数的输入源。
   */
  function buildTaskTimeline(task, slotsInput, allAgents, rawEvents) {
    if (!task || !task.task_id) return [];
    const taskId = task.task_id;
    const status = String(task.status || "idle").toLowerCase();
    const slots = ((task.envelope && task.envelope.workflow_snapshot) || slotsInput || []).filter(
      (s) => s && s.enabled !== false
    );
    const stepResults = Array.isArray(task.step_results) ? task.step_results : [];
    const logs = Array.isArray(task.logs) ? task.logs : [];
    const events = Array.isArray(rawEvents) ? rawEvents : [];

    const resultBySlot = new Map();
    for (const sr of stepResults) {
      if (sr && sr.slot_id) resultBySlot.set(sr.slot_id, sr);
    }

    const currentIdx = task.current_slot_id
      ? slots.findIndex((s) => s.slot_id === task.current_slot_id)
      : -1;

    const entries = [];

    // 1. 用户需求条目
    const attachments = (task.attachments || (task.envelope && task.envelope.attachments) || [])
      .map(safeFileName)
      .filter(Boolean);
    entries.push({
      id: `${taskId}:user-request`,
      taskId,
      stepId: null,
      agentId: null,
      kind: "user_request",
      status: "done",
      time: task.created_at || task.updated_at || "",
      summary: task.original_prompt || "未命名任务",
      extraInput: task.extra_input || (task.envelope && task.envelope.extra_input) || "",
      attachments,
      artifactRef: null,
    });

    // 2. 各岗位执行条目
    slots.forEach((slot, idx) => {
      const sr = resultBySlot.get(slot.slot_id) || null;
      let stepStatus = "pending";
      if (status === "completed" || status === "succeeded") {
        stepStatus = "completed";
      } else if (sr && idx !== currentIdx && (currentIdx < 0 || idx < currentIdx)) {
        stepStatus = "completed";
      } else if (idx === currentIdx) {
        if (status === "waiting_approval") stepStatus = "waiting_approval";
        else if (status === "failed") stepStatus = "failed";
        else if (status === "stopped" || status === "cancelled") stepStatus = "stopped";
        else if (LIVE_STATUSES.has(status)) stepStatus = "running";
      }

      const leadAgent = slot.bound_agent_id
        ? (allAgents || []).find((a) => a.agent_id === slot.bound_agent_id)
        : null;
      const members = [
        {
          role: "主责",
          agentId: slot.bound_agent_id || null,
          agentName: leadAgent ? cleanAgentDisplayName(leadAgent) : "自动分配",
          sourceLabel: slot.bound_agent_id ? "指定执行器" : "按能力自动匹配",
          dutyMode: "lead",
          dutyText: slot.role_name || `步骤 ${idx + 1}`,
        },
        ...(slot.bots || []).map((b, n) => {
          const botAgent = b.agent_id ? (allAgents || []).find((a) => a.agent_id === b.agent_id) : null;
          return {
            role: `协作 ${n + 1}`,
            agentId: b.agent_id || null,
            agentName: botAgent ? cleanAgentDisplayName(botAgent) : "自动分配",
            sourceLabel: b.agent_id ? "指定执行器" : "按能力自动匹配",
            dutyMode: b.mode === "auto" ? "auto" : "custom",
            dutyText: b.mode === "auto" ? "自动分工" : b.duty || "未填写职责",
          };
        }),
      ];

      const slotLogs = logs.filter((l) => l && l.slot_id === slot.slot_id);
      const slotEvents = events.filter((e) => e && e.slot_id === slot.slot_id);
      const lastSlotLog = slotLogs.length ? slotLogs[slotLogs.length - 1] : null;
      const lastSlotEvent = slotEvents.length ? slotEvents[slotEvents.length - 1] : null;

      // 整理该岗位下实际参与执行的全部日志（含备用切换 fallback 与各执行器反馈）
      const logTrail = slotLogs.map((l) => ({
        agentId: l.agent_id || null,
        agentName: resolveAgentLabel(l.agent_id, allAgents),
        status: String(l.status || "").toLowerCase(),
        summary: String(l.summary || "").trim(),
        time: l.created_at || "",
      })).filter((x) => x.summary);

      let summaryText = "";
      if (sr && (sr.summary || sr.deliverable)) {
        summaryText = sr.summary || String(sr.deliverable).slice(0, 280);
      } else if (stepStatus === "running") {
        summaryText = lastSlotLog?.summary || "正在执行中，等待成员返回结果…";
      } else if (stepStatus === "waiting_approval") {
        summaryText = task.summary || lastSlotLog?.summary || "该岗位已完成阶段输出，等待你的审批决定。";
      } else if (stepStatus === "failed") {
        summaryText = lastSlotLog?.summary || task.summary || "该岗位执行异常，请查看详情或重试。";
      } else if (stepStatus === "stopped") {
        summaryText = "任务已在此步骤停止。";
      } else {
        summaryText = "等待前置步骤完成";
      }

      const errorInfo =
        stepStatus === "failed" || stepStatus === "stopped"
          ? classifyTaskError(summaryText + " " + (task.summary || ""), stepStatus)
          : null;

      entries.push({
        id: `${taskId}:step:${slot.slot_id}`,
        taskId,
        stepId: slot.slot_id,
        stepIndex: idx,
        stepTotal: slots.length,
        stepTitle: slot.role_name || `步骤 ${idx + 1}`,
        agentId: sr?.agent_id || slot.bound_agent_id || null,
        agentName: resolveAgentLabel(sr?.agent_id || slot.bound_agent_id, allAgents),
        requireApproval: Boolean(slot.require_approval),
        kind: stepStatus === "waiting_approval" ? "approval" : errorInfo ? "error" : "step",
        status: stepStatus,
        time: sr?.completed_at || lastSlotEvent?.created_at || lastSlotLog?.created_at || "",
        summary: summaryText,
        deliverable: sr?.deliverable || "",
        artifactRef: sr?.deliverable ? { type: "step_deliverable", slotId: slot.slot_id } : null,
        members,
        logTrail,
        errorCategory: errorInfo,
        logCount: slotLogs.length + slotEvents.length,
      });
    });

    // 3. 若没有匹配到具体步骤的异常，补一条任务级异常卡片
    if ((status === "failed" || status === "stopped") && !entries.some((e) => e.kind === "error")) {
      const rawErr = task.summary || (logs.length ? logs[logs.length - 1].summary : "") || "";
      entries.push({
        id: `${taskId}:task-error`,
        taskId,
        stepId: task.current_slot_id || null,
        agentId: task.author_agent || null,
        kind: "error",
        status,
        time: task.updated_at || "",
        summary: rawErr || (status === "stopped" ? "任务已主动停止" : "执行失败，请查看执行记录"),
        artifactRef: null,
        errorCategory: classifyTaskError(rawErr, status),
      });
    }

    return entries;
  }

  window.DESK_TIMELINE = {
    LIVE_STATUSES,
    classifyTaskError,
    formatDurationMs,
    formatTimeShort,
    safeFileName,
    resolveAgentLabel,
    resolveTransportBadge,
    buildTaskTimeline,
  };
})();
