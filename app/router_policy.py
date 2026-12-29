"""Phase 3: 模型选路、异常冷却、能力匹配与异构厂商打散策略模块。

从 WorkflowOrchestrator 中解耦出独立的选路策略层，支持：
1. 岗位绑定工具优先 + 能力标签全覆盖校验；
2. 异常冷却记录与期满自动恢复；
3. 并行分支的异构厂商反亲和性排序（优先打散到不同厂商，降低单账号 429 限流概率）。
"""

from __future__ import annotations

import time
from typing import Any

from app import attachments as files_api


def infer_vendor(agent: dict[str, Any]) -> str:
    """从执行器配置推断所属厂商标识，用于并行异构打散调度。"""
    cfg = agent.get("endpoint_config") or {}
    explicit = str(cfg.get("vendor") or "").strip().lower()
    if explicit:
        return explicit

    adapter_type = str(agent.get("adapter_type") or "").strip().lower()
    text = " ".join(
        str(x or "")
        for x in (
            agent.get("display_name"),
            cfg.get("command"),
            cfg.get("model_name"),
            cfg.get("base_url"),
            cfg.get("provider"),
        )
    ).lower()

    for key, vendor in (
        ("claude", "anthropic"),
        ("anthropic", "anthropic"),
        ("gemini", "google"),
        ("google", "google"),
        ("codex", "openai"),
        ("openai", "openai"),
        ("gpt-", "openai"),
        ("deepseek", "deepseek"),
        ("qwen", "qwen"),
        ("ollama", "local_ollama"),
        ("lmstudio", "local_lmstudio"),
        ("antigravity", "antigravity"),
    ):
        if key in text:
            return vendor
    return adapter_type or "unknown"


class RouterPolicy:
    """独立模型选路与冷却策略引擎。"""

    def __init__(self, db: Any, *, cooldown_sec: float = 60.0) -> None:
        self.db = db
        self.cooldown_sec = float(cooldown_sec)
        self._cooldown_until: dict[str, float] = {}

    def mark_agent_cooldown(
        self,
        agent_id: str,
        *,
        cooldown_sec: float | None = None,
    ) -> None:
        duration = self.cooldown_sec if cooldown_sec is None else float(cooldown_sec)
        self._cooldown_until[agent_id] = time.monotonic() + max(0.0, duration)
        self.db.update_agent(agent_id, status="cooldown")

    def recover_expired_cooldowns(self) -> list[str]:
        """自动将冷却期满的工具恢复为 idle 状态。"""
        now = time.monotonic()
        recovered: list[str] = []
        for aid, until in list(self._cooldown_until.items()):
            if now >= until:
                del self._cooldown_until[aid]
                agent = self.db.get_agent(aid)
                if agent and agent["status"] == "cooldown":
                    self.db.update_agent(aid, status="idle")
                    recovered.append(aid)
        return recovered

    @staticmethod
    def agent_matches_capabilities(
        agent: dict[str, Any],
        required_caps: list[str],
    ) -> bool:
        have = {str(c).lower() for c in (agent.get("capabilities") or [])}
        need = {str(c).lower() for c in (required_caps or []) if str(c).strip()}
        return need.issubset(have)

    def resolve_agent_for_slot(
        self,
        slot: dict[str, Any],
        *,
        exclude_agent_ids: set[str] | None = None,
        prefer_avoid_vendors: set[str] | None = None,
    ) -> tuple[dict[str, Any] | None, bool, str]:
        """为岗位或并行分支解析最优执行体，支持异构厂商反亲和优先。"""
        self.recover_expired_cooldowns()
        excluded = exclude_agent_ids or set()
        avoid_vendors = {v.lower() for v in (prefer_avoid_vendors or set()) if v}
        req_caps = list(slot.get("required_capabilities") or ["text"])
        files = slot.get("_files", [])
        bound_id = slot.get("bound_agent_id")
        fallback_reason = ""

        if bound_id:
            bound = self.db.get_agent(bound_id)
            if (
                bound
                and bound["agent_id"] not in excluded
                and files_api.accepts(bound, files)
                and bound["status"] == "idle"
                and self.agent_matches_capabilities(bound, req_caps)
            ):
                return bound, False, ""
            if not bound:
                fallback_reason = f"指定工具 {bound_id} 不存在"
            elif not files_api.accepts(bound, files):
                fallback_reason = f"「{bound['display_name']}」不支持附件路径、格式或大小，已跳过"
            elif bound["agent_id"] in excluded:
                fallback_reason = f"原定工具「{bound['display_name']}」本步未能完成"
            elif bound["status"] != "idle":
                fallback_reason = f"原定工具「{bound['display_name']}」处于 {bound['status']} 状态"
            else:
                fallback_reason = f"原定工具「{bound['display_name']}」不具备所需能力标签 {req_caps}"

        candidates = [
            a
            for a in self.db.list_agents(status="idle")
            if a["agent_id"] not in excluded
            and files_api.accepts(a, files)
            and self.agent_matches_capabilities(a, req_caps)
        ]
        if not candidates:
            return None, bool(bound_id), fallback_reason or f"没有具备能力 {req_caps} 的可用工具"

        # 排序：若指定了异构避让厂商，则不同厂商优先；其次最近测通优先、最近更新优先
        candidates.sort(
            key=lambda a: (
                0 if (avoid_vendors and infer_vendor(a) in avoid_vendors) else 1,
                1 if a.get("last_test_ok") else 0,
                str(a.get("updated_at") or ""),
            ),
            reverse=True,
        )
        chosen = candidates[0]
        is_fallback = bool(bound_id) or bool(excluded)
        if not fallback_reason and excluded:
            fallback_reason = "原执行器不可用，已自动切换备用工具"
        return chosen, is_fallback, fallback_reason
