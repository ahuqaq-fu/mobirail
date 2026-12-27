/* 流水线协同 · 全界面大白话文案映射字典（仅在「流水线视图」生效，「开发者看板」保持原始技术字段） */

(() => {
  "use strict";

  const ROLE_SUBTITLES = {
    orchestrator: "协调员",
    planner_agy: "方案规划师（agy · 拆解与终审）",
    executor: "自动执行",
    dsh_inspector: "审核员（dsh · 仅核对标准，无修改权）",
  };

  const STATUS_LABELS = {
    IDLE:"尚未开始", PENDING:"排队中", QUEUED:"排队中", RUNNING:"执行中", EXECUTING:"执行中",
    REVIEWING:"审核中", DSH_CHECKING:"审核中", REJECTED_BY_DSH:"审核未通过", FAILED_VALIDATION:"校验失败", REVISE:"需要修改",
    WAIT_HUMAN:"待审批", PENDING_APPROVAL:"待审批", WAITING_APPROVAL:"待审批", PAUSED:"已暂停",
    COMPLETED:"已完成", SUCCEEDED:"已完成", ARCHIVED:"已归档", DONE:"已完成", COOLDOWN:"冷却中", RATE_LIMITED:"请求受限",
    STOPPED:"已停止", FAILED:"失败", CANCELLED:"已取消"
  };
  const ACTION_LABELS = {dispatch:"开始执行",approve:"批准并继续",reject:"停止任务",retry:"重新发起任务",archive:"导出成果",envelope:"任务信息",orchestrator:"协调员"};
  const ERROR_RULES = [
    {pattern:/已切换至备用执行器/, message:""},
    {pattern:/version|\bcas\b|乐观锁|并发冲突|版本冲突/i,message:"内容已变更，请刷新后核对。"},
    {pattern:/429|rate[_ -]?limit|quota|额度不足|限流/i,message:"请求受限，请检查执行器额度或稍后重试。"},
    {pattern:/timeout|超时/i,message:"执行器响应超时，请检查连接或延长超时时间。"},
    {pattern:/json|schema|解析失败|格式不合法/i,message:"结果格式有误，请查看执行记录。"},
    {pattern:/越权|无权|权限拦截|permission/i,message:"权限不足，请检查执行器授权。"}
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
      badge: "执行",
    };
  }

  function mapStatus(rawStatus) {
    const key = String(rawStatus || "IDLE").trim().toUpperCase();
    return STATUS_LABELS[key] || "状态待确认";
  }

  function humanizeError(rawText) {
    const text = String(rawText || "").trim();
    if (!text) return "";
    for (const rule of ERROR_RULES) {
      if (rule.pattern.test(text)) {
        return rule.message || text;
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
