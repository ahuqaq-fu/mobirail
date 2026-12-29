"""失败诊断与定点规则自愈闭环（Diagnose -> Patch -> Verify in Copy <= 3 -> Approve/Revert）。

核心原则：
1. 固定现有编排器与原模型，不做盲目原样重试；
2. 严守 Phase 1 禁重放红线：网络/超时/429限流/登录过期/未知提交状态一律不进入诊断重跑；
3. 仅对确定性验收失败或审校打回，归类到 5 个靶向模块之一（prompt/plan/tool_call/memory/context）生成最小增量规则；
4. 仅在运行期副本上试跑（最多 3 次）；验收通过才进入待批准态，用户批准后才固化到该岗位，失败则自动回退零污染。
"""

from __future__ import annotations

import json
import re
import secrets
from typing import Any

DIAGNOSIS_SCHEMA = """
CREATE TABLE IF NOT EXISTS slot_rule_patches (
    patch_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES task_envelopes(task_id) ON DELETE CASCADE,
    slot_id TEXT NOT NULL,
    role_name TEXT NOT NULL DEFAULT '',
    target_module TEXT NOT NULL CHECK (target_module IN ('prompt', 'plan', 'tool_call', 'memory', 'context')),
    diagnosis TEXT NOT NULL,
    rule_patch TEXT NOT NULL,
    attempt INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'trial' CHECK (status IN ('trial', 'verified_pending_approval', 'approved', 'reverted')),
    evidence_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_slot_rule_patches_task ON slot_rule_patches(task_id, slot_id, status);
CREATE INDEX IF NOT EXISTS idx_slot_rule_patches_approved ON slot_rule_patches(slot_id, status);
"""

MAX_DIAGNOSIS_ATTEMPTS = 3

# 外部环境/不确定性故障关键词：遇到这些绝对不触发规则诊断重跑
_ENV_FAILURE_RE = re.compile(
    r"(429|rate.?limit|timeout|timed out|connection|network|dns|ssl|tls|401|403|unauthorized|not logged in|please sign in|提交状态不明|未获得可靠|限流|超时)",
    re.I,
)

# 5 大靶向模块分类特征
_TOOL_RE = re.compile(r"(tool|command|exit.?code|file|path|越界|权限|写入|调用|参数|脚本|blender|穿模|坐标|渲染)", re.I)
_CONTEXT_RE = re.compile(r"(context|token|too long|truncat|截断|过长|冗长|上下文)", re.I)
_PLAN_RE = re.compile(r"(plan|step|拆解|遗漏|顺序|漏掉|分工|步骤)", re.I)
_MEMORY_RE = re.compile(r"(memory|handoff|上游|交接|不一致|前后矛盾|忘记|约束)", re.I)


def is_diagnosable_failure(
    *,
    error_message: str = "",
    review_feedback: str = "",
    is_timeout: bool = False,
    is_rate_limit: bool = False,
    uncertain: bool = False,
) -> bool:
    """仅对确定性业务/验收失败允许诊断，外部环境与未知状态一律拦截。"""
    if is_timeout or is_rate_limit or uncertain:
        return False
    combined = f"{error_message}\n{review_feedback}".strip()
    if not combined:
        return False
    if _ENV_FAILURE_RE.search(error_message or ""):
        return False
    return True


def diagnose_failure_evidence(
    *,
    role_name: str,
    error_message: str = "",
    tool_output: str = "",
    review_feedback: str = "",
) -> dict[str, str]:
    """根据失败证据（错误、工具输出、验收反馈）定位唯一靶向模块并生成最小增量规则补丁。"""
    raw = "\n".join(x.strip() for x in (review_feedback, error_message, tool_output) if str(x or "").strip())
    short_issue = re.sub(r"\s+", " ", (review_feedback or error_message or tool_output or "验收未通过")).strip()[:120]

    if _CONTEXT_RE.search(raw):
        module = "context"
        diag = f"上下文过长或关键约束被淹没：{short_issue}"
        patch = f"先压缩无关历史背景，只保留本岗位「{role_name}」核心输入与硬约束，避免输出截断。"
    elif _TOOL_RE.search(raw):
        module = "tool_call"
        diag = f"工具操作或产物验收未达标：{short_issue}"
        patch = f"在「{role_name}」执行工具修改前先核对目标边界与参数，修改后必须逐项自检（重点针对：{short_issue}）。"
    elif _PLAN_RE.search(raw):
        module = "plan"
        diag = f"本岗位内部执行步骤拆解不完整：{short_issue}"
        patch = f"先列出「{role_name}」的检查清单再逐项落实，严禁跳过关键验证步骤（针对：{short_issue}）。"
    elif _MEMORY_RE.search(raw):
        module = "memory"
        diag = f"上游交接信息或既有约束未对齐：{short_issue}"
        patch = f"动工前先复核上一岗位交付与用户原约束，确保产物前后一致（针对：{short_issue}）。"
    else:
        module = "prompt"
        diag = f"岗位输出规则或验收标准未满足：{short_issue}"
        patch = f"输出最终结果前按验收标准逐条核对并显式修正以下问题：{short_issue}。"

    return {
        "target_module": module,
        "diagnosis": diag,
        "rule_patch": patch,
    }


def apply_patch_to_inputs(
    system_prompt: str,
    user_prompt: str,
    patch: dict[str, Any],
) -> tuple[str, str]:
    """仅在本次运行副本上定点注入增量规则，不修改原始岗位模板文件。"""
    module = str(patch.get("target_module") or "prompt")
    rule = str(patch.get("rule_patch") or "").strip()
    if not rule:
        return system_prompt, user_prompt

    module_labels = {
        "prompt": "岗位输出规则补丁",
        "plan": "任务计划补丁",
        "tool_call": "工具调用与验收补丁",
        "memory": "交接记忆对齐补丁",
        "context": "上下文精简补丁",
    }
    label = module_labels.get(module, "岗位执行补丁")
    patched_sys = f"{system_prompt}\n\n【{label}（仅本次副本生效）】\n- {rule}"

    patched_usr = user_prompt
    if module == "context" and len(user_prompt) > 6000:
        # 上下文靶向压缩：保留首尾最关键任务与打回意见，裁掉中间冗长背景
        patched_usr = user_prompt[:3000] + "\n\n[...已按诊断规则压缩中间冗余上下文...]\n\n" + user_prompt[-2500:]
    return patched_sys, patched_usr


class SelfDiagnosisController:
    """管理岗位失败诊断、≤3 次副本试跑、验收通过待批准及失败自动回退。"""

    def __init__(self, db: Any, *, max_attempts: int = MAX_DIAGNOSIS_ATTEMPTS) -> None:
        self.db = db
        self.max_attempts = max(1, min(3, int(max_attempts)))

    def _row_to_dict(self, row: Any) -> dict[str, Any]:
        return {
            "patch_id": row["patch_id"],
            "task_id": row["task_id"],
            "slot_id": row["slot_id"],
            "role_name": row["role_name"],
            "target_module": row["target_module"],
            "diagnosis": row["diagnosis"],
            "rule_patch": row["rule_patch"],
            "attempt": int(row["attempt"]),
            "status": row["status"],
            "evidence": json.loads(row["evidence_json"] or "{}"),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def count_attempts(self, task_id: str, slot_id: str) -> int:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT COUNT(1) AS cnt FROM slot_rule_patches WHERE task_id = ? AND slot_id = ?",
                (task_id, slot_id),
            ).fetchone()
        return int(row["cnt"]) if row else 0

    def diagnose_and_create_trial(
        self,
        *,
        task_id: str,
        slot_id: str,
        role_name: str,
        error_message: str = "",
        tool_output: str = "",
        review_feedback: str = "",
        is_timeout: bool = False,
        is_rate_limit: bool = False,
        uncertain: bool = False,
    ) -> dict[str, Any] | None:
        """若符合诊断条件且未超过 3 次上限，创建一条运行期试跑补丁；否则返回 None。"""
        if not is_diagnosable_failure(
            error_message=error_message,
            review_feedback=review_feedback,
            is_timeout=is_timeout,
            is_rate_limit=is_rate_limit,
            uncertain=uncertain,
        ):
            return None
        used = self.count_attempts(task_id, slot_id)
        if used >= self.max_attempts:
            return None

        diag = diagnose_failure_evidence(
            role_name=role_name,
            error_message=error_message,
            tool_output=tool_output,
            review_feedback=review_feedback,
        )
        patch_id = f"patch_{secrets.token_hex(5)}"
        attempt = used + 1
        evidence = {
            "error_message": str(error_message or "")[:500],
            "tool_output": str(tool_output or "")[:800],
            "review_feedback": str(review_feedback or "")[:500],
        }
        with self.db.connect() as conn:
            conn.execute(
                """
                INSERT INTO slot_rule_patches (
                    patch_id, task_id, slot_id, role_name, target_module,
                    diagnosis, rule_patch, attempt, status, evidence_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'trial', ?)
                """,
                (
                    patch_id,
                    task_id,
                    slot_id,
                    role_name,
                    diag["target_module"],
                    diag["diagnosis"],
                    diag["rule_patch"],
                    attempt,
                    json.dumps(evidence, ensure_ascii=False),
                ),
            )
        return self.get_patch(patch_id)

    def get_patch(self, patch_id: str) -> dict[str, Any] | None:
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM slot_rule_patches WHERE patch_id = ?", (patch_id,)).fetchone()
        return self._row_to_dict(row) if row else None

    def mark_verified(self, patch_id: str) -> dict[str, Any] | None:
        """副本验收通过：转为待批准固化状态，绝不未经批准直接写进岗位永久规则。"""
        with self.db.connect() as conn:
            cur = conn.execute(
                "UPDATE slot_rule_patches SET status = 'verified_pending_approval', updated_at = CURRENT_TIMESTAMP WHERE patch_id = ? AND status = 'trial'",
                (patch_id,),
            )
        return self.get_patch(patch_id) if cur.rowcount else None

    def revert_slot_trials(self, task_id: str, slot_id: str) -> int:
        """超过 3 次仍未通过或中途失败：自动回退全部试跑补丁。"""
        with self.db.connect() as conn:
            cur = conn.execute(
                "UPDATE slot_rule_patches SET status = 'reverted', updated_at = CURRENT_TIMESTAMP WHERE task_id = ? AND slot_id = ? AND status = 'trial'",
                (task_id, slot_id),
            )
        return int(cur.rowcount)

    def approve_patch(self, patch_id: str) -> dict[str, Any] | None:
        """用户批准后固化到该岗位（仅影响该 slot_id，不影响其他岗位）。"""
        with self.db.connect() as conn:
            cur = conn.execute(
                "UPDATE slot_rule_patches SET status = 'approved', updated_at = CURRENT_TIMESTAMP WHERE patch_id = ? AND status IN ('verified_pending_approval', 'trial')",
                (patch_id,),
            )
        return self.get_patch(patch_id) if cur.rowcount else None

    def reject_patch(self, patch_id: str) -> dict[str, Any] | None:
        with self.db.connect() as conn:
            cur = conn.execute(
                "UPDATE slot_rule_patches SET status = 'reverted', updated_at = CURRENT_TIMESTAMP WHERE patch_id = ? AND status IN ('verified_pending_approval', 'trial')",
                (patch_id,),
            )
        return self.get_patch(patch_id) if cur.rowcount else None

    def list_task_patches(self, task_id: str) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM slot_rule_patches WHERE task_id = ? ORDER BY created_at ASC, attempt ASC",
                (task_id,),
            ).fetchall()
        return [self._row_to_dict(r) for r in rows]

    def list_approved_for_slot(self, slot_id: str, limit: int = 5) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM slot_rule_patches WHERE slot_id = ? AND status = 'approved' ORDER BY updated_at DESC LIMIT ?",
                (slot_id, limit),
            ).fetchall()
        return [self._row_to_dict(r) for r in rows]
