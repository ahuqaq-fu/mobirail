"""核心动态调度引擎与防撞车状态机（CAS 乐观锁 + 能力顶班 Fallback + 自动冷却 + 只读看板）。"""

from __future__ import annotations
from app import attachments as files_api

import asyncio
import json
import logging
import re
import secrets
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from app.branch_ledger import UncertainDelivery, can_resume, invoke
from app.adapters import BaseAdapter, ExecuteResult, build_adapter
from app.database import Database
from app.dsh_coordinator import DshCoordinator
from app.envelope import (
    TaskEnvelopePayload,
    parse_and_repair_envelope,
)
from app.power_guard import PowerGuard
from app.router_policy import RouterPolicy, infer_vendor
from app.sandbox import WorkspaceSandboxManager
from app.self_diagnosis import SelfDiagnosisController, apply_patch_to_inputs
from app.remote_commands import (
    MAX_BRIEF_REPORT_CHARS,
    ParsedRemoteCommand,
    build_diff_report,
    build_offline_brief_report,
    extract_smart_context,
    package_task_artifacts_zip,
)
from app.security import SecurityManager
from app.skill_loader import build_step_system_prompt, load_skill_content

logger = logging.getLogger(__name__)

MAX_REMOTE_NOTE_CHARS = 2000
MAX_ACCUMULATED_EXTRA_CHARS = 6000
_TASK_ID_HINT_RE = re.compile(r"(?:#|@)?(task_[A-Za-z0-9_-]{4,40})")

AdapterFactory = Callable[[dict[str, Any], str | None], BaseAdapter]


def _default_adapter_factory(agent: dict[str, Any], api_key: str | None) -> BaseAdapter:
    return build_adapter(
        agent["adapter_type"],
        agent["endpoint_config"],
        api_key=api_key,
    )


class CasConflictError(RuntimeError):
    """乐观锁版本号连续冲突达到重试上限。"""


class WorkflowOrchestrator:
    """全自动接力大脑与动态换位调度器。"""

    def __init__(
        self,
        db: Database,
        security: SecurityManager,
        data_dir: Path,
        *,
        adapter_factory: AdapterFactory | None = None,
        cooldown_sec: float = 60.0,
        default_max_revisions: int = 2,
        power_guard: PowerGuard | None = None,
        ntfy_service: Any | None = None,
        dsh: DshCoordinator | None = None,
    ) -> None:
        self.db = db
        self.security = security
        self.data_dir = Path(data_dir).resolve()
        self.board_path = self.data_dir / "任务进度看板.md"
        self.adapter_factory: AdapterFactory = adapter_factory or _default_adapter_factory
        self.cooldown_sec = float(cooldown_sec)
        self.default_max_revisions = int(default_max_revisions)
        self.power_guard = power_guard or PowerGuard()
        self.router_policy = RouterPolicy(self.db, cooldown_sec=self.cooldown_sec)
        self.sandbox = WorkspaceSandboxManager(self.db)
        self.diagnosis = SelfDiagnosisController(self.db)
        self.ntfy_service = ntfy_service
        self.dsh = dsh or DshCoordinator()
        self._cooldown_until = self.router_policy._cooldown_until
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._running_tasks: dict[str, asyncio.Task[Any]] = {}
        self._approval_events: dict[str, asyncio.Event] = {}
        self._pending_gates: dict[str, dict[str, Any]] = {}
        self._pause_events: dict[str, asyncio.Event] = {}
        self._agent_override: dict[str, str] = {}
        self._gate_lock = threading.Lock()
        self._watcher_stop = threading.Event()
        self._watcher_thread: threading.Thread | None = None
        self._stop_requested: set[str] = set()
        self._rollback_requested: set[str] = set()
        # 确保默认 4 步标准业务岗位就绪
        self.db.ensure_default_workflow_slots("default")

    def start_timeout_watcher(self) -> None:
        """启动独立后台守护线程：每 0.5 秒巡检待审批卡点超时，离席时非阻塞自动跳过。"""
        if self._watcher_thread is not None and self._watcher_thread.is_alive():
            return
        self._watcher_stop.clear()
        self._watcher_thread = threading.Thread(
            target=self._gate_timeout_thread_loop,
            name="dsh-gate-timeout-watcher",
            daemon=True,
        )
        self._watcher_thread.start()

    def stop_timeout_watcher(self) -> None:
        self._watcher_stop.set()

    def _gate_timeout_thread_loop(self) -> None:
        while not self._watcher_stop.is_set():
            now = time.time()
            expired_list: list[dict[str, Any]] = []
            with self._gate_lock:
                for gate in list(self._pending_gates.values()):
                    dl = float(gate.get("deadline_ts") or 0.0)
                    if dl > 0.0 and now >= dl and not gate.get("resolved"):
                        expired_list.append(gate)

            for gate in expired_list:
                claimed = self.db.claim_gate_decision(
                    gate_id=gate["gate_id"],
                    task_id=gate["task_id"],
                    decision="skip",
                    source="timeout_auto_skip",
                )
                if not claimed:
                    continue
                with self._gate_lock:
                    gate["resolved"] = True
                    gate["decision"] = "skip"
                    gate["source"] = "timeout_auto_skip"
                ev: asyncio.Event | None = gate.get("event")
                loop: asyncio.AbstractEventLoop | None = gate.get("loop")
                if ev is not None and loop is not None and not loop.is_closed():
                    loop.call_soon_threadsafe(ev.set)
            self._watcher_stop.wait(0.5)

    def _resolve_pending_gate(
        self,
        task_id: str,
        *,
        decision: str,
        source: str,
        note: str = "",
    ) -> dict[str, Any]:
        """
        使用 SQLite 原子锁安全解决等待中的卡点：
        防止按钮点击与超时自动跳过在同一毫秒并发触发导致重复流转。
        """
        with self._gate_lock:
            gate = self._pending_gates.get(task_id)
        if gate is None:
            return {"ok": False, "reason": "no_pending_gate", "task_id": task_id, "message": "该任务当前未处于弹窗等待状态"}

        claimed = self.db.claim_gate_decision(
            gate_id=gate["gate_id"],
            task_id=task_id,
            decision=decision,
            source=source,
        )
        if not claimed:
            existing = self.db.get_gate_decision(gate["gate_id"])
            prev_src = existing.get("source") if existing else "other"
            return {
                "ok": False,
                "already_decided": True,
                "task_id": task_id,
                "message": f"该卡点已由 {prev_src} 率先完成流转，已自动防重拦截",
            }

        with self._gate_lock:
            gate["resolved"] = True
            gate["decision"] = decision
            gate["source"] = source
            gate["note"] = note
        ev: asyncio.Event | None = gate.get("event")
        if ev is not None:
            ev.set()
        return {"ok": True, "task_id": task_id, "decision": decision, "gate_id": gate["gate_id"]}

    # -------- 启动自愈：收敛重启残留僵尸任务与失效冷却态 --------
    def recover_stale_state_on_startup(self) -> dict[str, int]:
        """进程启动时自动清理异常退出/重启遗留的僵尸任务与永久冷却工具，防止阻塞手机放行与调度。"""
        recovered_tasks = 0
        recovered_agents = 0

        for agent in self.db.list_agents(status="cooldown"):
            self.db.update_agent(agent["agent_id"], status="idle")
            recovered_agents += 1

        for row in self.db.unfinished_tasks():
            task_status = str(row.get("envelope", {}).get("task_status") or "")
            if task_status == "waiting_approval" and self._restore_gate(row):
                continue
            if task_status in ("queued", "running", "waiting_approval"):
                tid = row["task_id"]
                new_env = {
                    **row["envelope"],
                    "task_status": "stopped",
                    "summary": "软件已重启，上次未完成的任务已停止，请先核对提交状态",
                }
                if not self.db.update_envelope_cas_once(
                    task_id=tid,
                    expected_version=row["version"],
                    envelope_data=new_env,
                    current_slot_id=row.get("current_slot_id"),
                    author_agent=row.get("author_agent"),
                    lock_state="stopped",
                ):
                    continue
                self.db.add_execution_log(
                    task_id=tid,
                    slot_id=row.get("current_slot_id"),
                    agent_id="system",
                    status="stopped",
                    summary="软件启动自检：上次退出时遗留的未完成任务已自动收口为停止态",
                    duration_ms=0,
                )
                recovered_tasks += 1

        if recovered_tasks:
            try:
                self.render_readonly_board()
            except Exception:
                pass
        return {"recovered_tasks": recovered_tasks, "recovered_agents": recovered_agents}

    # -------- 冷却管理（委托 RouterPolicy） --------
    def mark_agent_cooldown(
        self,
        agent_id: str,
        *,
        cooldown_sec: float | None = None,
    ) -> None:
        self.router_policy.mark_agent_cooldown(agent_id, cooldown_sec=cooldown_sec)

    def recover_expired_cooldowns(self) -> list[str]:
        """自动将冷却期满的工具恢复为 idle 状态。"""
        return self.router_policy.recover_expired_cooldowns()

    # -------- 乐观锁并发更新（CAS 防覆盖） --------
    async def update_envelope_cas(
        self,
        task_id: str,
        mutate_fn: Callable[[dict[str, Any]], tuple[dict[str, Any], str | None, str | None, str | None]],
        *,
        expected_version: int | None = None,
        max_retries: int = 3,
    ) -> tuple[dict[str, Any], int]:
        """
        基于版本号的乐观锁更新（CAS）。
        若 rowcount == 0，重新读取最新记录并做最多 max_retries 次退避重试，杜绝并发覆盖。
        返回: (最新 task_envelopes 记录, 触发冲突重试次数)
        """
        retries = 0
        for attempt in range(max_retries + 1):
            latest = self.db.get_task_envelope(task_id)
            if not latest:
                raise KeyError(f"任务不存在: {task_id}")
            use_version = (
                int(expected_version)
                if (attempt == 0 and expected_version is not None)
                else int(latest["version"])
            )
            next_env, next_slot_id, next_author, next_lock = mutate_fn(latest)
            updated_ok = self.db.update_envelope_cas_once(
                task_id=task_id,
                expected_version=use_version,
                envelope_data=next_env,
                current_slot_id=next_slot_id,
                author_agent=next_author,
                lock_state=next_lock,
            )
            if updated_ok:
                refreshed = self.db.get_task_envelope(task_id)
                assert refreshed is not None
                from app.timeline import event_bus
                event_bus.publish(task_id, 0)
                return refreshed, retries

            retries += 1
            if attempt < max_retries:
                await asyncio.sleep(0.02 * (attempt + 1))

        raise CasConflictError(f"任务 {task_id} 乐观锁更新连续冲突 {max_retries} 次")

    # -------- 岗位解耦与能力标签自动顶班（委托 RouterPolicy） --------
    def _agent_matches_capabilities(
        self,
        agent: dict[str, Any],
        required_caps: list[str],
    ) -> bool:
        return self.router_policy.agent_matches_capabilities(agent, required_caps)

    def resolve_agent_for_slot(
        self,
        slot: dict[str, Any],
        *,
        exclude_agent_ids: set[str] | None = None,
        prefer_avoid_vendors: set[str] | None = None,
    ) -> tuple[dict[str, Any] | None, bool, str]:
        return self.router_policy.resolve_agent_for_slot(
            slot,
            exclude_agent_ids=exclude_agent_ids,
            prefer_avoid_vendors=prefer_avoid_vendors,
        )

    # -------- 创建与后台派发任务 --------
    def create_task(
        self,
        *,
        prompt: str,
        extra_input: str = "",
        attachments: list[str] | None = None,
        flow_id: str = "default",
        max_revisions: int | None = None,
        agent_id: str | None = None,
        slots_override: list[dict[str, Any]] | None = None,
        workspace_dir: str | None = None,
        permission_mode: str = "readonly",
        continuation: tuple[str, int] | None = None,
    ) -> dict[str, Any]:
        resolved_ws: str | None = None
        perm = "workspace_write" if permission_mode == "workspace_write" else "readonly"
        if workspace_dir and str(workspace_dir).strip():
            ws_path = Path(str(workspace_dir).strip()).resolve()
            if not ws_path.exists() or not ws_path.is_dir():
                raise ValueError(f"工作区目录不存在：{ws_path}")
            if ws_path == ws_path.parent or str(ws_path).lower().startswith(("c:\\windows", "c:\\program files")):
                raise ValueError("安全限制：不能将磁盘根目录或系统目录设为工作区")
            resolved_ws = str(ws_path)
        if perm == "workspace_write" and not resolved_ws:
            default_ws = (Path(self.db.db_path).parent / "workspace").resolve()
            default_ws.mkdir(parents=True, exist_ok=True)
            resolved_ws = str(default_ws)
        if agent_id:
            agent = next((a for a in self.db.list_agents() if a["agent_id"] == agent_id), None)
            if not agent:
                raise ValueError(f"找不到指定的执行器：{agent_id}")
            if agent.get("status") == "disabled":
                raise ValueError(f"执行器「{agent.get('display_name') or agent_id}」已停用，无法直接调用")
            slots = [
                {
                    "slot_id": "slot_direct_1",
                    "flow_id": flow_id,
                    "step_order": 1,
                    "role_name": "单模型直出",
                    "bound_agent_id": agent_id,
                    "required_capabilities": list(agent.get("capabilities") or ["text"])[:1] or ["text"],
                    "skill_path": "skills_builtin/02_worker.md",
                    "require_approval": False,
                    "ask_popup": False,
                    "timeout_skip_sec": 180,
                    "enabled": True,
                    "bots": [],
                }
            ]
        elif slots_override:
            slots = []
            for idx, raw in enumerate(slots_override, start=1):
                if not isinstance(raw, dict):
                    continue
                slots.append(
                    {
                        "slot_id": str(raw.get("slot_id") or f"slot_custom_{idx}"),
                        "flow_id": flow_id,
                        "step_order": idx,
                        "role_name": str(raw.get("role_name") or f"步骤 {idx}").strip()[:40],
                        "bound_agent_id": raw.get("bound_agent_id") or None,
                        "required_capabilities": list(raw.get("required_capabilities") or ["text"]),
                        "skill_path": str(raw.get("skill_path") or "skills_builtin/02_worker.md"),
                        "require_approval": bool(raw.get("require_approval", False)),
                        "ask_popup": bool(raw.get("ask_popup", False)),
                        "timeout_skip_sec": int(raw.get("timeout_skip_sec") or 180),
                        "enabled": raw.get("enabled", True) is not False,
                        "bots": list(raw.get("bots") or []),
                    }
                )
            if not slots:
                raise ValueError("自定义任务步骤不能为空")
        else:
            slots = self.db.ensure_default_workflow_slots(flow_id)
            if not slots:
                raise ValueError(f"工作流 {flow_id} 没有任何岗位槽位")

        files = files_api.references(attachments or [])
        if files:
            candidates = [a for a in self.db.list_agents() if a["status"] != "disabled" and files_api.accepts(a, files)]
            for slot in slots:
                if slot.get("enabled", True) and not any(self._agent_matches_capabilities(a, slot.get("required_capabilities") or ["text"]) for a in candidates):
                    raise ValueError(f"「{slot['role_name']}」没有支持全部附件格式、大小和岗位能力的本地执行器，请调整分工或执行器")
        task_id = continuation[0] if continuation else f"task_{secrets.token_hex(5)}"
        effective_extra = extra_input.strip()
        if resolved_ws:
            ws_note = (
                f"【当前工作区：{resolved_ws}｜权限：{'允许在该目录读写文件' if perm == 'workspace_write' else '仅只读参考，禁止修改文件'}】"
            )
            effective_extra = f"{ws_note}\n{effective_extra}".strip()

        initial_envelope: dict[str, Any] = {
            "task_id": task_id,
            "flow_id": flow_id,
            "task_status": "queued",
            "workflow_snapshot": slots,
            "attachments": files,
            "workspace_dir": resolved_ws,
            "permission_mode": perm,
            "original_prompt": prompt.strip(),
            "extra_input": effective_extra,
            "max_revisions": self.default_max_revisions if max_revisions is None else int(max_revisions),
            "revisions_used": 0,
            "summary": "任务已创建，等待流水线启动",
            "deliverable": "",
            "latest_envelope": None,
            "step_results": [],
        }
        if continuation:
            running = self._running_tasks.get(task_id)
            if running and not running.done():
                raise ValueError("任务仍在收尾，请稍后发送")
            record = self.db.append_turn(task_id, continuation[1], initial_envelope, slots[0]["slot_id"])
        else:
            record = self.db.create_task_envelope(
                task_id=task_id, flow_id=flow_id, current_slot_id=slots[0]["slot_id"],
                author_agent="system", envelope_data=initial_envelope, lock_state="queued",
            )
        self.db.add_execution_log(
            task_id=task_id,
            slot_id=None,
            agent_id="system",
            status="queued",
            summary=f"任务已创建（共 {len(slots)} 个岗位槽位）",
            duration_ms=0,
        )
        self.render_readonly_board()
        return record

    async def resume_task(self, task_id: str, expected_version: int) -> dict[str, Any]:
        row = self.db.get_task_envelope(task_id)
        if not row:
            raise KeyError(task_id)
        env = row["envelope"]
        if (row["version"] != expected_version or task_id in self._running_tasks
                or env["task_status"] not in ("failed", "stopped")
                or not can_resume(self.db, task_id, env.get("checkpoint"))):
            raise ValueError("任务版本已改变、仍在执行，或有未确认的提交，无法恢复")
        claimed = self.db.update_envelope_cas_once(
            task_id=task_id, expected_version=expected_version,
            envelope_data={**env, "task_status": "queued"},
            current_slot_id=row["current_slot_id"], author_agent=row["author_agent"],
            lock_state="queued")
        if not claimed:
            raise ValueError("任务已经更新，请重新查看")
        self.launch_task_background(task_id)
        return {"ok": True, "task_id": task_id, "status": "queued"}

    def launch_task_background(self, task_id: str) -> asyncio.Task[Any]:
        """在后台事件循环中异步启动任务调度，并保持强引用直至完成。"""
        previous = self._running_tasks.get(task_id)
        if previous and not previous.done():
            return previous
        t = asyncio.create_task(self.run_task(task_id))
        self._bg_tasks.add(t)
        self._running_tasks[task_id] = t

        def _cleanup(done_task: asyncio.Task[Any]) -> None:
            self._bg_tasks.discard(done_task)
            if self._running_tasks.get(task_id) is done_task:
                self._running_tasks.pop(task_id, None)

        t.add_done_callback(_cleanup)
        return t

    def _restore_gate(self, row: dict[str, Any]) -> bool:
        """Only restore a committed step with its original workflow. Never auto-skip after restart."""
        tid, env = row["task_id"], row["envelope"]
        steps = env.get("step_results") or []
        slots = [s for s in env.get("workflow_snapshot") or [] if s.get("enabled", True)]
        if not steps or not slots:
            return False
        sid = steps[-1].get("slot_id")
        idx = next((i for i, s in enumerate(slots) if s["slot_id"] == sid), None)
        if idx is None or not (slots[idx].get("ask_popup") or slots[idx].get("require_approval")):
            return False
        # 写入审批状态时 current_slot_id 已指向后继岗位，终止时保留本岗位。
        # 达到打回上限也会提前结束，不能仅凭模型 next_action 推算。
        target = row["current_slot_id"]
        finished = target == sid
        if not finished and (idx + 1 >= len(slots) or target != slots[idx + 1]["slot_id"]):
            return False
        if not finished and steps[-1].get("next_action") == "finish":
            return False
        gate_id = self._gate_id(tid, sid, len(steps), env)
        if self.db.get_gate_decision(gate_id):
            # An interrupted decision must not trigger an automatic replay.
            return False
        with self._gate_lock:
            self._pending_gates.setdefault(tid, dict(
                gate_id=gate_id, task_id=tid, slot_id=sid, role_name=slots[idx]["role_name"],
                deadline_ts=0, restored_step=idx, finished=finished, version=row["version"]))
        return True

    @staticmethod
    def _gate_id(tid, sid, step, env):
        turn = env.get("turn_no", 1)
        key = f"{tid}:{sid}:{step}"
        return key if turn == 1 else f"{key}:turn-{turn}"

    def _approve_restored_gate(self, gate, decision, source, note):
        tid = gate["task_id"]
        row = self.db.get_task_envelope(tid)
        stale = {"ok": False, "task_id": tid, "message": "审批状态已更新，请刷新"}
        if not row or row["version"] != gate["version"] or row["envelope"]["task_status"] != "waiting_approval":
            return stale
        env = row["envelope"]
        slots = [s for s in env["workflow_snapshot"] if s.get("enabled", True)]
        steps = env["step_results"]
        idx = gate["restored_step"]
        feedback = ""
        if decision == "redo":
            feedback = note or "用户要求重做当前步骤，请提升交付质量"
        elif decision == "rollback":
            if idx == 0:
                return {"ok": False, "message": "当前处于第 1 步，无法继续返回上一步"}
            idx -= 1
            feedback = note or "用户要求回滚至上一步重新调整"
        elif decision in ("continue", "skip", "archive"):
            idx = len(slots) if gate["finished"] else idx + 1
        else:
            return {"ok": False, "message": "不支持的审批操作"}
        done = idx >= len(slots)
        status = "completed" if done else "queued"
        point = None if done else dict(step=idx, round=len(steps), feedback=feedback)
        if not self.db.update_envelope_cas_once(
                task_id=tid, expected_version=row["version"],
                envelope_data={**env, "task_status": status, "checkpoint": point},
                current_slot_id=gate["slot_id"] if done else slots[idx]["slot_id"],
                author_agent=row["author_agent"], lock_state=status,
                approval=(gate["gate_id"], decision, source)):
            return stale
        with self._gate_lock:
            self._pending_gates.pop(tid, None)
        if not done:
            self.launch_task_background(tid)
        self.db.add_execution_log(task_id=tid, slot_id=gate["slot_id"], agent_id=source,
                                  status="approved" if not feedback else decision,
                                  summary="已处理重启前的审批", duration_ms=0)
        self.render_readonly_board()
        return {"ok": True, "task_id": tid, "decision": decision, "message": "已处理审批"}

    async def approve_task(
        self,
        task_id: str = "",
        *,
        decision: str = "continue",
        source: str = "mobile_remote",
        note: str = "",
    ) -> dict[str, Any]:
        """放行/跳过/重做/回滚/归档处于 waiting_approval 挂起状态的任务（受 SQLite 原子并发卡点锁保护）。"""
        target_id = task_id.strip()
        if not target_id or target_id == "test_ping":
            if target_id == "test_ping":
                return {"ok": True, "action": decision, "message": f"已收到手机端【{decision}】测试指令"}
            for item in self.list_tasks(limit=20):
                if item["status"] == "waiting_approval":
                    target_id = item["task_id"]
                    break
        if not target_id:
            return {"ok": False, "message": "当前没有等待确认放行的任务"}

        gate = self._pending_gates.get(target_id)
        if gate and "restored_step" in gate:
            return self._approve_restored_gate(gate, decision, source, note)
        if target_id in self._pending_gates:
            res = self._resolve_pending_gate(target_id, decision=decision, source=source, note=note)
            if not res.get("ok"):
                return res
            label_map = {
                "skip": "已跳过本次审批等待，继续推进流水线",
                "continue": "已收到批准指令，继续执行",
                "redo": f"已收到重做指令，原地重跑本步{('（意见：' + note[:60] + '）') if note else ''}",
                "rollback": "已收到回滚指令，退回上一步重新执行",
                "archive": "已收到确认归档指令，正在完成最终验收归档",
            }
            self.db.add_execution_log(
                task_id=target_id,
                slot_id=None,
                agent_id=source,
                status="approved" if decision in ("continue", "skip", "archive") else decision,
                summary=label_map.get(decision, f"已执行卡点决策：{decision}"),
                duration_ms=0,
            )
            return {"ok": True, "task_id": target_id, "decision": decision, "message": label_map.get(decision, "已批准")}

        ev = self._approval_events.get(target_id)
        if ev is not None:
            self.db.add_execution_log(
                task_id=target_id,
                slot_id=None,
                agent_id=source,
                status="approved",
                summary="已收到批准指令，继续执行下一步骤",
                duration_ms=0,
            )
            ev.set()
            return {"ok": True, "task_id": target_id, "message": f"任务 {target_id} 已批准"}
        return {"ok": False, "task_id": target_id, "message": "该任务当前未处于等待审批状态"}

    def _find_target_task_id(self, prefer_waiting: bool = False, explicit_hint: str = "") -> str:
        """定位当前最相关的活跃或最近任务 ID（支持手机指令携带 #task_xxx 定向控制，避免多任务并发误命中）。"""
        if explicit_hint:
            m = _TASK_ID_HINT_RE.search(explicit_hint)
            if m:
                candidate = m.group(1)
                if self.db.get_task_envelope(candidate) is not None:
                    return candidate
                for item in self.list_tasks(limit=30):
                    if item["task_id"].startswith(candidate):
                        return item["task_id"]
        tasks = self.list_tasks(limit=20)
        if prefer_waiting:
            for item in tasks:
                if item["status"] == "waiting_approval":
                    return item["task_id"]
        for item in tasks:
            if item["status"] in ("waiting_approval", "running", "paused", "queued"):
                return item["task_id"]
        return tasks[0]["task_id"] if tasks else ""

    async def _run_ai_review_brief(self, detail: dict[str, Any], *, strict_mode: bool = False) -> str:
        """
        调用智能上下文提取器 + 可用验收 AI 生成 <=1200 字的四段式手机体检简报；
        若当前无可用外部 AI 或调用超时，自动降级为离线结构化体检简报，确保手机指令永不无响应。
        """
        # 严格工作区白名单：默认仅允许 data_dir/workspace，禁止从模型输出自动扫描宿主机任意目录
        allowed_roots = [self.data_dir / "workspace"]
        raw_ws = (self.db.get_user_setting("allowed_workspaces", "") or "").strip()
        if raw_ws:
            for item in raw_ws.splitlines():
                clean_p = item.strip()
                if clean_p:
                    allowed_roots.append(Path(clean_p))
        smart_ctx = extract_smart_context(
            original_prompt=str(detail.get("original_prompt") or ""),
            extra_input=str(detail.get("envelope", {}).get("extra_input") or ""),
            deliverable=str(detail.get("deliverable") or ""),
            step_results=list(detail.get("step_results") or []),
            allowed_workspaces=allowed_roots,
        )
        review_agents = [
            a for a in self.db.list_agents(status="idle")
            if files_api.accepts(a, detail.get("envelope", {}).get("attachments", []))
            and a.get("adapter_type") != "web_playwright"
            and any(c in (a.get("capabilities") or []) for c in ("reasoning", "coding", "text"))
        ]
        review_agents.sort(key=lambda a: (1 if a.get("last_test_ok") else 0, str(a.get("updated_at") or "")), reverse=True)

        if review_agents:
            chosen = review_agents[0]
            sys_prompt = (
                "你是资深技术验收审查官，请基于给定上下文输出一份适合手机阅读的【严格缺陷审查报告】（总字数严格不超过 1200 字），"
                "逐条列出安全风险、逻辑漏洞、边界隐患与修改建议。"
                if strict_mode
                else "你是资深交付验收官，请基于原始需求与最新产物输出【严格 1200 字以内】的四段式手机体检简报，"
                "必须包含且仅包含以下四节：\n"
                "一、交付概览（进度、体量与整体完成度）\n"
                "二、核心提炼（关键产出要点）\n"
                "三、风险瑕疵（发现的缺陷、缺漏或待确认点）\n"
                "四、审批建议（明确建议确认归档、重做本步或具体修改方向）"
            )
            try:
                api_key = self.security.get_secret(chosen["key_ref"]) if chosen.get("key_ref") else None
                adapter = self.adapter_factory(chosen, api_key)
                from app.execution import Execution
                res = await asyncio.wait_for(Execution(self.db, chosen).run(adapter, sys_prompt, smart_ctx), timeout=45.0)
                if res.ok and res.output.strip():
                    return res.output.strip()[:MAX_BRIEF_REPORT_CHARS]
            except Exception:
                pass

        return build_offline_brief_report(
            task_id=str(detail.get("task_id") or ""),
            status=str(detail.get("status") or ""),
            original_prompt=str(detail.get("original_prompt") or ""),
            deliverable=str(detail.get("deliverable") or ""),
            step_results=list(detail.get("step_results") or []),
            logs=list(detail.get("logs") or []),
        )

    async def handle_remote_command(self, parsed: ParsedRemoteCommand, cmd_id: str) -> dict[str, Any]:
        """
        全量 4 大类 16 条手机远程指令路由器（严格遵循 dsh 仅做路由/汇报、不改任务架构的权责底线）：
        - 侦察类：status / view_artifact / view_logs
        - 验收类：brief_report / strict_review / diff_compare
        - 干预类：revise_with_note / append_extra / handover_antigravity / skip / pause / continue / redo_step / rollback / stop
        - 交付类：send_original / confirm_archive
        """
        action = parsed.action
        task_id = self._find_target_task_id(
            prefer_waiting=(action in ("skip", "continue", "redo_step", "rollback", "confirm_archive", "revise_with_note")),
            explicit_hint=parsed.target_task_id,
        )

        async def _push(title: str, msg: str, *, scene: str = "checkpoint_mid", actions: bool = False, priority: int = 3) -> None:
            if self.ntfy_service is not None:
                try:
                    tagged_title = f"{title} [#{task_id}]" if (task_id and task_id not in title) else title
                    await self.ntfy_service.send_mobile_notification(
                        title=tagged_title,
                        message=msg,
                        task_id=task_id,
                        include_actions=actions,
                        scene=scene,
                        priority=priority,
                    )
                except Exception:
                    pass

        # ---- 1. 侦察类 ----
        if action == "status":
            snap = self.dsh.get_snapshot()
            detail = self.get_task_detail(task_id) if task_id else None
            gate_info = self._pending_gates.get(task_id) if task_id else None
            countdown = ""
            if gate_info and float(gate_info.get("deadline_ts") or 0) > 0:
                rem = max(0, int(float(gate_info["deadline_ts"]) - time.time()))
                countdown = f"\n审批等待剩余 {rem} 秒，超时后自动继续"
            if detail:
                msg = (
                    f"任务：{detail['task_id']}\n"
                    f"状态：{detail['status']} | 协调员：{snap['coordinator_name']} ({snap['state_label']})\n"
                    f"当前节点：步骤 {snap['current_step']}/{snap['total_steps']} · {snap['current_role']}\n"
                    f"最新摘要：{detail.get('summary') or '等待中'}{countdown}"
                )
            else:
                msg = f"当前无活跃任务。协调员 {snap['coordinator_name']} 待命监听中。"
            await _push("📊 流水线实时状态", msg, actions=bool(gate_info), scene="checkpoint_mid")
            return {"ok": True, "action": action, "task_id": task_id, "message": msg}

        if action == "view_artifact":
            if not task_id:
                msg = "暂无可查看的产物记录。"
                await _push("📄 产物预览", msg)
                return {"ok": False, "action": action, "message": msg}
            detail = self.get_task_detail(task_id) or {}
            deliv = str(detail.get("deliverable") or "（当前尚未生成正文产物）").strip()
            msg = f"任务 {task_id} 最新产物（共 {len(deliv)} 字）：\n\n{deliv[:950]}"
            await _push("📄 最新产物预览", msg, actions=True, scene="brief_report")
            return {"ok": True, "action": action, "task_id": task_id, "message": msg}

        if action == "view_logs":
            if not task_id:
                msg = "暂无执行日志。"
                await _push("🧾 执行日志", msg)
                return {"ok": False, "action": action, "message": msg}
            logs = self.db.list_execution_logs(task_id)[-8:]
            lines = [f"• [{l['status']}] {str(l.get('summary') or '')[:110]}" for l in logs]
            msg = f"任务 {task_id} 最近 {len(lines)} 条日志：\n" + ("\n".join(lines) or "无记录")
            await _push("🧾 流水线执行日志", msg)
            return {"ok": True, "action": action, "task_id": task_id, "message": msg}

        # ---- 2. 验收类 ----
        if action in ("brief_report", "strict_review"):
            if not task_id:
                msg = "当前没有可验收的任务成果。"
                await _push("📋 成果验收汇报", msg)
                return {"ok": False, "action": action, "message": msg}
            detail = self.get_task_detail(task_id) or {}
            report = await self._run_ai_review_brief(detail, strict_mode=(action == "strict_review"))
            title = "🔍 严格审查风险清单" if action == "strict_review" else "📋 现有成果手机体检简报"
            await _push(title, report, actions=True, scene="brief_report", priority=4)
            return {"ok": True, "action": action, "task_id": task_id, "report": report, "message": report}

        if action == "diff_compare":
            if not task_id:
                msg = "暂无任务产物可供对比差异。"
                await _push("🔀 产物差异对比", msg)
                return {"ok": False, "action": action, "message": msg}
            detail = self.get_task_detail(task_id) or {}
            diff_text = build_diff_report(step_results=list(detail.get("step_results") or []))
            await _push("🔀 版本差异对比", diff_text, actions=True, scene="brief_report")
            return {"ok": True, "action": action, "task_id": task_id, "message": diff_text}

        # ---- 3. 干预类 ----
        if action == "skip":
            res = await self.approve_task(task_id, decision="skip", source="mobile_remote")
            await _push("⏭️ 已跳过本次审批等待", str(res.get("message") or "流水线继续推进"), priority=3)
            return res

        if action == "continue":
            # 优先解除暂停，再尝试解锁审批卡点
            pe = self._pause_events.pop(task_id, None) if task_id else None
            if pe is not None:
                pe.set()
                await self.update_envelope_cas(
                    task_id,
                    lambda cur: ({**cur["envelope"], "task_status": "running"}, cur["current_slot_id"], cur["author_agent"], "running"),
                )
                msg = f"任务 {task_id} 已解除暂停，继续运行"
                await _push("▶️ 流水线已继续", msg)
                return {"ok": True, "action": "continue", "task_id": task_id, "message": msg}
            res = await self.approve_task(task_id, decision="continue", source="mobile_remote")
            await _push("✅ 已收到手机放行口令", str(res.get("message") or "卡点已解锁"), priority=3)
            return res

        if action == "pause":
            if not task_id or task_id not in self._running_tasks:
                msg = "当前没有正在运行中的任务可暂停"
                await _push("⏸️ 暂停提示", msg)
                return {"ok": False, "action": action, "message": msg}
            ev = asyncio.Event()
            self._pause_events[task_id] = ev
            await self.update_envelope_cas(
                task_id,
                lambda cur: ({**cur["envelope"], "task_status": "paused", "summary": "任务已暂停，选择「继续任务」恢复"}, cur["current_slot_id"], cur["author_agent"], "paused"),
            )
            msg = f"任务 {task_id} 将在当前步骤安全点暂停，发送「你的PIN 继续」即可恢复"
            await _push("⏸️ 流水线已暂停", msg)
            return {"ok": True, "action": action, "task_id": task_id, "message": msg}

        if action == "redo_step":
            res = await self.approve_task(task_id, decision="redo", source="mobile_remote")
            await _push("🔄 已触发重做本步", str(res.get("message") or "正在重跑当前步骤"), priority=4)
            return res

        if action == "rollback":
            res = await self.rollback_task(task_id, source="mobile_remote")
            await _push("⏪ 已触发回滚上一步", str(res.get("message") or "正在退回上一步"), priority=4)
            return res

        if action == "revise_with_note":
            note = parsed.argument.strip()[:MAX_REMOTE_NOTE_CHARS]
            if not task_id:
                msg = "暂无可修改的目标任务"
                await _push("✏️ 修改提示", msg)
                return {"ok": False, "action": action, "message": msg}
            if task_id in self._pending_gates:
                res = await self.approve_task(task_id, decision="redo", source="mobile_remote", note=note)
                await _push("✏️ 已注入修改意见并重做本步", f"修改意见：{note[:180]}", priority=4)
                return res
            # 若任务已完结，基于原产物自动发起定向修订任务（严格限制累计上下文长度防膨胀）
            detail = self.get_task_detail(task_id) or {}
            base_prompt = str(detail.get("original_prompt") or "").strip()
            if len(base_prompt) > MAX_ACCUMULATED_EXTRA_CHARS - len(note) - 80:
                keep = max(400, MAX_ACCUMULATED_EXTRA_CHARS - len(note) - 100)
                base_prompt = base_prompt[:keep] + "\n...（历史修订已截断）"
            new_rec = self.create_task(
                prompt=f"{base_prompt}\n\n【用户手机定向修改意见】\n{note}",
                extra_input=f"基于上一版成果修订：{str(detail.get('deliverable') or '')[:1500]}",
            )
            self.launch_task_background(new_rec["task_id"])
            msg = f"已基于原成果发起定向修订任务 {new_rec['task_id']}，意见：{note[:120]}"
            await _push("✏️ 已启动定向修订流水线", msg, actions=True, scene="checkpoint_mid", priority=4)
            return {"ok": True, "action": action, "task_id": new_rec["task_id"], "message": msg}

        if action == "append_extra":
            cond = parsed.argument.strip()[:MAX_REMOTE_NOTE_CHARS]
            if not task_id:
                msg = "当前没有活跃任务可追加要求"
                await _push("➕ 补充要求提示", msg)
                return {"ok": False, "action": action, "message": msg}

            def _append_bounded_extra(cur: dict[str, Any]) -> tuple[dict[str, Any], str, str, str | None]:
                prev = str(cur["envelope"].get("extra_input") or "").strip()
                merged = (f"{prev}\n[手机追加要求] {cond}").strip() if prev else f"[手机追加要求] {cond}"
                if len(merged) > MAX_ACCUMULATED_EXTRA_CHARS:
                    merged = "...（早期补充要求已截断）\n" + merged[-(MAX_ACCUMULATED_EXTRA_CHARS - 24):]
                return (
                    {**cur["envelope"], "extra_input": merged},
                    cur["current_slot_id"],
                    cur["author_agent"],
                    None,
                )

            await self.update_envelope_cas(task_id, _append_bounded_extra)
            msg = f"已向任务 {task_id} 追加补充要求：{cond[:150]}"
            await _push("➕ 补充要求已注入", msg)
            return {"ok": True, "action": action, "task_id": task_id, "message": msg}

        if action == "handover_antigravity":
            agy_agent = next(
                (a for a in self.db.list_agents(status="idle") if "antigravity" in a["display_name"].lower() or a["agent_id"] == "builtin_antigravity"),
                None,
            )
            if agy_agent is None:
                msg = "未找到可用的 Antigravity 执行器，请先在电脑端确认其状态为就绪"
                await _push("⚠️ 切换失败", msg)
                return {"ok": False, "action": action, "message": msg}
            if task_id:
                self._agent_override[task_id] = agy_agent["agent_id"]
                if task_id in self._pending_gates:
                    await self.approve_task(task_id, decision="redo", source="mobile_remote", note="已切交 Antigravity 接管重做本步")
            msg = f"已将任务 {task_id or '后续步骤'} 优先交由「{agy_agent['display_name']}」接管执行"
            await _push("🤖 已交由 Antigravity 接管", msg, priority=4)
            return {"ok": True, "action": action, "task_id": task_id, "agent_id": agy_agent["agent_id"], "message": msg}

        if action == "stop":
            res = await self.force_stop_task(task_id)
            await _push("🛑 流水线已紧急停止", str(res.get("message") or "任务已停止"), priority=4)
            return res

        # ---- 4. 交付类 ----
        if action in ("send_original", "confirm_archive"):
            if not task_id:
                msg = "暂无可打包发送的任务产物"
                await _push("📦 交付提示", msg)
                return {"ok": False, "action": action, "message": msg}

            if action == "confirm_archive" and task_id in self._pending_gates:
                await self.approve_task(task_id, decision="archive", source="mobile_remote")

            detail = self.get_task_detail(task_id) or {}
            zip_path, size_bytes = package_task_artifacts_zip(
                data_dir=self.data_dir,
                task_id=task_id,
                detail=detail,
                archive_mode=(action == "confirm_archive"),
            )
            attach_res: dict[str, Any] = {"ok": False, "message": "未配置 ntfy 附件服务"}
            if self.ntfy_service is not None:
                attach_res = await self.ntfy_service.send_file_attachment(
                    file_path=zip_path,
                    title="📦 成果归档成品原件" if action == "confirm_archive" else "📦 最新任务成果原件",
                    message=f"任务 {task_id} 成果压缩包（{size_bytes / 1024:.1f} KB）",
                )
            if not attach_res.get("ok"):
                await _push(
                    "📦 成果打包完成",
                    f"{attach_res.get('message')}\n本地归档路径：{zip_path}",
                    priority=4,
                )
            self.db.add_execution_log(
                task_id=task_id,
                slot_id=None,
                agent_id="mobile_remote",
                status="archived" if action == "confirm_archive" else "exported",
                summary=f"成果已打包至 {zip_path.name}（{size_bytes / 1024:.1f} KB），手机直传：{'成功' if attach_res.get('ok') else attach_res.get('message')}",
                duration_ms=0,
            )
            return {
                "ok": True,
                "action": action,
                "task_id": task_id,
                "zip_path": str(zip_path),
                "size_bytes": size_bytes,
                "attachment": attach_res,
                "message": str(attach_res.get("message") or f"已打包至 {zip_path}"),
            }

        return {"ok": False, "action": action, "message": f"未识别的远程指令：{action}"}

    async def rollback_task(self, task_id: str = "", *, source: str = "desktop_ui") -> dict[str, Any]:
        """定向回滚指定任务至上一环节（支持 waiting_approval / running / paused 且当前步骤 > 1）。"""
        target_id = str(task_id or "").lstrip("#").strip()
        if not target_id:
            return {"ok": False, "message": "未指定目标任务编号，无法执行返回上一步"}

        detail = self.get_task_detail(target_id)
        if not detail:
            return {"ok": False, "task_id": target_id, "message": "找不到对应的任务记录"}

        status = str(detail.get("status") or "").lower()
        if status not in ("running", "waiting_approval", "paused"):
            return {"ok": False, "task_id": target_id, "message": "仅执行中、已暂停或待审批的任务可以返回上一步"}

        active_slots = [s for s in (detail["envelope"].get("workflow_snapshot") or self.db.list_workflow_slots(detail["flow_id"])) if s.get("enabled", True)]
        cur_slot_id = detail.get("current_slot_id")
        cur_idx = next((i for i, s in enumerate(active_slots) if s["slot_id"] == cur_slot_id), -1)
        if cur_idx <= 0:
            # 兜底看已完成步骤数（若正在第 1 步且尚未推进到第 2 步，拒绝回滚）
            if len(detail.get("step_results") or []) <= 1 and cur_idx <= 0:
                return {"ok": False, "task_id": target_id, "message": "当前处于第 1 步，无法继续返回上一步"}

        if target_id in self._pending_gates:
            return await self.approve_task(target_id, decision="rollback", source=source)

        self._rollback_requested.add(target_id)
        pause_ev = self._pause_events.pop(target_id, None)
        if pause_ev is not None:
            pause_ev.set()
        self.db.add_execution_log(
            task_id=target_id,
            slot_id=cur_slot_id,
            agent_id=source,
            status="rollback",
            summary="已收到返回上一步指令，当前步骤结束后将重新执行上一步",
            duration_ms=0,
        )
        return {
            "ok": True,
            "task_id": target_id,
            "decision": "rollback",
            "message": f"任务 {target_id} 已触发返回上一步",
        }

    async def force_stop_task(self, task_id: str = "") -> dict[str, Any]:
        """强制终止任务及正在执行的子进程树（支持手机【立即停止】按钮与前端急停）。"""
        target_id = task_id.strip()
        if target_id == "test_ping":
            return {"ok": True, "action": "stop", "message": "已收到手机端【立即停止】测试指令"}

        targets: list[str] = []
        if target_id:
            targets = [target_id]
        else:
            targets = list(set(self._running_tasks) | set(self._approval_events) | set(self._pending_gates))

        stopped_ids: list[str] = []
        for tid in targets:
            self._stop_requested.add(tid)
            ev = self._approval_events.pop(tid, None)
            if ev is not None:
                ev.set()
            pe = self._pause_events.pop(tid, None)
            if pe is not None:
                pe.set()
            with self._gate_lock:
                self._pending_gates.pop(tid, None)
            self._agent_override.pop(tid, None)
            running = self._running_tasks.get(tid)
            if running and not running.done():
                running.cancel()
                try:
                    await running
                except asyncio.CancelledError:
                    pass
                except Exception:
                    pass
            row = self.db.get_task_envelope(tid)
            if row and row["envelope"].get("task_status") not in ("completed", "stopped"):
                await self.update_envelope_cas(
                    tid,
                    lambda cur: (
                        {
                            **cur["envelope"],
                            "task_status": "stopped",
                            "summary": "任务已被用户强制停止",
                        },
                        cur["current_slot_id"],
                        cur["author_agent"],
                        "stopped",
                    ),
                )
                self.db.add_execution_log(
                    task_id=tid,
                    slot_id=row["current_slot_id"],
                    agent_id="system",
                    status="stopped",
                    summary="已执行强制停止，终止任务及关联子进程",
                    duration_ms=0,
                )
                self.render_readonly_board()
            self.power_guard.release(tid)
            stopped_ids.append(tid)

        if stopped_ids:
            self.dsh.issue_directive(
                task_id=stopped_ids[-1],
                current_step=self.dsh.current_step,
                action="stop",
                next_role="已紧急停止",
                assigned_tool=self.dsh.assigned_tool,
                phone_notify=f"任务 {stopped_ids[-1]} 已被紧急停止",
                total_steps=self.dsh.total_steps,
            )

        return {
            "ok": True,
            "stopped_tasks": stopped_ids,
            "message": f"已强制停止 {len(stopped_ids)} 个任务" if stopped_ids else "当前没有运行中的任务",
        }

    def _build_step_user_prompt(
        self,
        *,
        original_prompt: str,
        extra_input: str,
        prev_envelope: dict[str, Any] | None,
        revision_feedback: str,
    ) -> str:
        sections: list[str] = [f"【用户原始任务】\n{original_prompt}"]
        if extra_input:
            sections.append(f"【附加参考材料】\n{extra_input}")
        if prev_envelope:
            sections.append(
                f"【上一岗位（{prev_envelope.get('role_name', '前置步骤')}）交接摘要】\n"
                f"{prev_envelope.get('summary', '')}"
            )
            if prev_envelope.get("deliverable"):
                sections.append(
                    f"【上一岗位交付正文】\n{prev_envelope.get('deliverable', '')}"
                )
            if prev_envelope.get("bot_reports"):
                sections.append("上一岗位已完成全部并行分工。请综合各项交付，保留分歧与约束，按当前职责继续。")
        if revision_feedback:
            sections.append(
                f"【审查打回修改意见（请务必重点修正以下问题）】\n{revision_feedback}"
            )
        return "\n\n".join(sections)

    async def _plan_team(self, task_id, slot, leader, prompt, workers):
        # Work on a run-local copy only. Never store generated assignments in the template.
        bots = [dict(b) for b in slot["bots"]]
        free = [b for b in bots if b.get("mode")=="auto"]
        if not free:
            return
        fixed = [b["duty"] for b in bots if b.get("mode")!="auto"]
        capabilities = [a.get("capabilities", []) for b,a in workers if b.get("mode")=="auto"]
        spec = load_skill_content(slot.get("skill_path")) or ""
        key = self.security.get_secret(leader["key_ref"]) if leader.get("key_ref") else None
        planner = self.adapter_factory(leader, key)
        result = await invoke(self.db,task_id,slot,leader,"planner",planner,
            f"你只做分工规划。当前岗位「{slot['role_name']}」。不执行任务、不调用工具、不修改文件。"
            "依据原任务、上游各项交付和当前岗位说明，优先延续可独立的工作线，人数变化时拆分或合并。"
            "保留手动职责，给主责和每个自动成员各分配一项具体、互不重复、可同时开始的职责，明确产出及文件边界。"
            "不可拆分的写操作归主责，其余成员独立核验不同风险。不得改变流程、权限或执行器。"
            f"仅返回 JSON 字符串数组，共 {len(free)+1} 项，第一项给主责，后面依次给自动成员，每项至多500字。",
            prompt + "\n岗位说明：" + spec + "\n已由其他成员负责：" + json.dumps(fixed,ensure_ascii=False)
            + "\n自动成员能力（按顺序）：" + json.dumps(capabilities,ensure_ascii=False))
        if task_id in self._stop_requested:
            raise ValueError("任务已停止")
        if not result.ok and result.failure_kind in ("awaiting_authorization", "quota_exhausted", "crashed", "network_timeout"):
            raise ValueError(result.error_message)
        try:
            raw_parts = json.loads(result.output.strip().removeprefix("\x60\x60\x60json").removeprefix("\x60\x60\x60").removesuffix("\x60\x60\x60"))
            if not result.ok or not isinstance(raw_parts, list) or len(raw_parts) != len(free) + 1:
                raise ValueError
            parts: list[str] = []
            allowed_list: list[list[str]] = []
            for item in raw_parts:
                if isinstance(item, str):
                    duty_txt = item.strip()
                    paths_val: list[str] = []
                elif isinstance(item, dict) and isinstance(item.get("duty"), str):
                    duty_txt = item["duty"].strip()
                    raw_paths = item.get("allowed_paths")
                    paths_val = [str(p).strip() for p in raw_paths if str(p).strip()] if isinstance(raw_paths, list) else []
                else:
                    raise ValueError
                if not 0 < len(duty_txt) <= 500:
                    raise ValueError
                parts.append(duty_txt)
                allowed_list.append(paths_val)
            if len(set(parts)) != len(parts) or set(parts).intersection(fixed):
                raise ValueError
        except (ValueError, AttributeError):
            raise ValueError("无法生成互不重复的分工，请重试或改用自定义职责") from None
        slot["_main_duty"] = parts[0]
        if allowed_list[0]:
            slot["_main_allowed_paths"] = allowed_list[0]
        for bot, duty, paths_val in zip(free, parts[1:], allowed_list[1:]):
            bot["duty"] = duty
            if paths_val:
                bot["allowed_paths"] = paths_val
        slot["bots"] = bots
        self.db.add_execution_log(task_id=task_id,slot_id=slot["slot_id"],agent_id=leader["agent_id"],
            status="success",summary="自动分工完成 · 主责与 %d 名自动成员" % len(free),duration_ms=result.latency_ms)

    def _prepare_agent_for_branch(
        self,
        task_id: str,
        agent: dict[str, Any],
        branch_key: str,
        *,
        isolate: bool,
        allowed_paths: list[str] | None = None,
    ) -> dict[str, Any]:
        """按任务工作区权限自动配置工作目录；并行写模式强制分配物理隔离沙箱。"""
        rec_env = (self.db.get_task_envelope(task_id) or {}).get("envelope") or {}
        workspace_dir = str(rec_env.get("workspace_dir") or "").strip()
        if not workspace_dir or rec_env.get("permission_mode") != "workspace_write":
            return agent
        cfg_copy = dict(agent.get("endpoint_config") or {})
        if isolate:
            handle = self.sandbox.provision(
                task_id=task_id,
                branch_key=branch_key,
                source_dir=workspace_dir,
                allowed_paths=allowed_paths,
            )
            eff_dir = self.sandbox.get_effective_working_dir(task_id, branch_key) or handle.sandbox_dir
            cfg_copy["working_dir"] = str(eff_dir)
            cfg_copy["trust_workspace"] = True
            cfg_copy["sandbox_isolated"] = True
            cfg_copy["sandbox_write"] = True
            cfg_copy["sandbox_id"] = handle.sandbox_id
        else:
            cfg_copy["working_dir"] = workspace_dir
            cfg_copy["trust_workspace"] = True
        return {**agent, "endpoint_config": cfg_copy}

    def get_task_sandbox_report(self, task_id: str) -> dict[str, Any]:
        return self.sandbox.precheck_task(task_id)

    def merge_task_sandboxes(self, task_id: str, *, allow_out_of_bounds: bool = False) -> dict[str, Any]:
        return self.sandbox.merge_task(task_id, allow_out_of_bounds=allow_out_of_bounds)

    def discard_task_sandboxes(self, task_id: str) -> dict[str, Any]:
        return self.sandbox.discard_task(task_id)

    async def _parallel_reports(self, task_id, slot, leader, user_prompt, primary):
        limit = asyncio.Semaphore(3)
        workers = []
        used_vendors: set[str] = {infer_vendor(leader)}
        use_vendor_spread = bool(slot.get("vendor_spread")) or slot.get("_checkpoint") is None
        for bot in slot["bots"]:
            agent = self.db.get_agent(bot["agent_id"]) if bot.get("agent_id") else None
            if agent is None:
                if use_vendor_spread:
                    picked, _, _ = self.resolve_agent_for_slot(
                        {**slot, "bound_agent_id": None},
                        prefer_avoid_vendors=used_vendors,
                    )
                    agent = picked or leader
                else:
                    agent = leader
            if slot.get("_files") and (not agent or agent["agent_id"] in slot.get("_excluded", ()) or not files_api.accepts(agent, slot["_files"])):
                agent = leader
            if not agent or agent["status"] != "idle":
                raise ValueError(f"分工「{bot.get('duty') or '自动分工'}」指定的工具不可用")
            used_vendors.add(infer_vendor(agent))
            workers.append((bot, agent))

        if task_id in self._stop_requested:
            raise ValueError("任务已停止")
        if any(b.get("mode") == "auto" for b in slot["bots"]):
            await self._plan_team(task_id, slot, leader, user_prompt, workers)
            workers = [(b, a) for b, (_, a) in zip(slot["bots"], workers)]

        async def run(index, bot, initial_agent):
            member = f"worker-{index}"
            async with limit:
                if task_id in self._stop_requested:
                    raise ValueError("任务已停止")
                allowed_paths = bot.get("allowed_paths") if isinstance(bot.get("allowed_paths"), list) else None
                boundary_hint = (
                    f" 仅允许修改以下路径范围：{json.dumps(allowed_paths, ensure_ascii=False)}。"
                    if allowed_paths
                    else ""
                )
                sys_prompt = (
                    f"你是岗位「{slot['role_name']}」的并行成员，独立完成以下职责并提交可交接的结果："
                    f"{bot['duty']}。{boundary_hint}不要覆盖其他分工的文件或发出流程控制指令。"
                )
                usr_prompt = user_prompt + (
                    (
                        "\n岗位说明（仅参考业务要求）："
                        + (load_skill_content(slot.get("skill_path")) or "")
                        + "\n其他人负责，请勿重复："
                        + json.dumps(
                            [slot["_main_duty"]] + [b["duty"] for b in slot["bots"] if b is not bot],
                            ensure_ascii=False,
                        )
                    )
                    if "_main_duty" in slot
                    else ""
                )

                tried: set[str] = set()
                cur_agent: dict[str, Any] | None = initial_agent
                last_err = ""
                last_agent = initial_agent
                max_attempts = 3

                for attempt in range(max_attempts):
                    if task_id in self._stop_requested:
                        raise ValueError("任务已停止")
                    if cur_agent is None:
                        break
                    tried.add(cur_agent["agent_id"])
                    last_agent = cur_agent
                    key = self.security.get_secret(cur_agent["key_ref"]) if cur_agent.get("key_ref") else None
                    exec_agent = self._prepare_agent_for_branch(
                        task_id,
                        cur_agent,
                        member,
                        isolate=True,
                        allowed_paths=allowed_paths,
                    )
                    adapter = self.adapter_factory(exec_agent, key)
                    result = await invoke(self.db, task_id, slot, cur_agent, member, adapter, sys_prompt, usr_prompt)
                    ok = result.ok and bool(result.output.strip())
                    self.db.add_execution_log(
                        task_id=task_id,
                        slot_id=slot["slot_id"],
                        agent_id=cur_agent["agent_id"],
                        status="success" if ok else "failed",
                        summary=f"并行分工「{bot['duty']}」" + ("完成" if ok else f"失败（第 {attempt + 1} 次）"),
                        duration_ms=result.latency_ms,
                    )
                    if ok:
                        return {
                            "member": member,
                            "status": "completed",
                            "mode": bot.get("mode", "custom"),
                            "duty": bot["duty"],
                            "allowed_paths": allowed_paths or [],
                            "agent_id": cur_agent["agent_id"],
                            "agent_name": cur_agent["display_name"],
                            "report": result.output.strip(),
                            "attempts": attempt + 1,
                        }

                    last_err = result.error_message or "无输出"
                    if result.is_rate_limit:
                        self.mark_agent_cooldown(cur_agent["agent_id"])
                    allow_branch_fallback = bool(slot.get("enable_branch_fallback")) or slot.get("_checkpoint") is None
                    can_self_heal = allow_branch_fallback and result.retryable
                    if not can_self_heal or attempt + 1 >= max_attempts:
                        break
                    await asyncio.sleep(0.5 * 2 ** attempt)
                    if task_id in self._stop_requested:
                        break
                    nxt, _, _ = self.resolve_agent_for_slot(
                        {**slot, "bound_agent_id": None},
                        exclude_agent_ids=tried,
                        prefer_avoid_vendors={infer_vendor(cur_agent)},
                    )
                    cur_agent = nxt

                return {
                    "member": member,
                    "status": "failed",
                    "mode": bot.get("mode", "custom"),
                    "duty": bot["duty"],
                    "allowed_paths": allowed_paths or [],
                    "agent_id": last_agent["agent_id"],
                    "agent_name": last_agent["display_name"],
                    "report": "",
                    "error": last_err or "执行失败",
                    "attempts": len(tried),
                }

        async def lead():
            async with limit:
                return await primary()

        results = await asyncio.gather(lead(), *(run(i, bot, agent) for i, (bot, agent) in enumerate(workers, 1)), return_exceptions=True)
        if isinstance(results[0], BaseException):
            raise results[0]
        allow_partial = bool(slot.get("allow_partial_success")) or slot.get("_checkpoint") is None
        reports: list[dict[str, Any]] = []
        for idx, res in enumerate(results[1:], 1):
            if isinstance(res, UncertainDelivery):
                raise res
            if isinstance(res, BaseException):
                if not allow_partial:
                    raise res
                bot_i, ag_i = workers[idx - 1]
                reports.append({
                    "member": f"worker-{idx}",
                    "status": "failed",
                    "mode": bot_i.get("mode", "custom"),
                    "duty": bot_i.get("duty", ""),
                    "allowed_paths": bot_i.get("allowed_paths") or [],
                    "agent_id": ag_i["agent_id"],
                    "agent_name": ag_i["display_name"],
                    "report": "",
                    "error": str(res) or "执行异常",
                })
            else:
                if not allow_partial and res.get("status") == "failed":
                    raise ValueError(f"{res.get('duty') or res.get('member')}：{res.get('error') or '无输出'}")
                reports.append(res)
        return results[0], reports

    async def retry_parallel_branch(
        self,
        task_id: str,
        member: str,
        *,
        note: str = "",
        step_order: int | None = None,
    ) -> dict[str, Any]:
        """精准单路补跑（Surgical Retry）：仅重跑指定并行成员，零重复调用已成功的主责及其他分支。"""
        row = self.db.get_task_envelope(task_id)
        if not row:
            raise KeyError(f"任务不存在: {task_id}")
        env = dict(row["envelope"] or {})
        history = list(env.get("step_history") or [])
        if not history:
            raise ValueError("该任务暂无已完成的步骤记录，无法单路补跑")

        target_idx: int | None = None
        for idx in range(len(history) - 1, -1, -1):
            st = history[idx]
            if step_order is not None and int(st.get("step_order", -1)) != int(step_order):
                continue
            if any(
                (r.get("member") == member or f"worker-{i}" == member)
                for i, r in enumerate(st.get("bot_reports") or [], 1)
            ):
                target_idx = idx
                break
        if target_idx is None:
            raise KeyError(f"未找到可补跑的并行分支: {member}")

        step_rec = dict(history[target_idx])
        reports = [dict(r) for r in (step_rec.get("bot_reports") or [])]
        rep_pos = next(
            i for i, r in enumerate(reports)
            if r.get("member") == member or f"worker-{i + 1}" == member
        )
        target_rep = reports[rep_pos]
        duty = str(target_rep.get("duty") or member)
        allowed_paths = target_rep.get("allowed_paths") if isinstance(target_rep.get("allowed_paths"), list) else None

        slot_stub = {
            "slot_id": step_rec.get("slot_id") or row.get("current_slot_id") or "slot_retry",
            "step_order": int(step_rec.get("step_order", 1)),
            "role_name": step_rec.get("role_name") or "并行补跑",
            "bound_agent_id": target_rep.get("agent_id"),
            "required_capabilities": ["text"],
        }
        chosen, _, _ = self.resolve_agent_for_slot(slot_stub)
        if not chosen:
            raise ValueError("当前没有可用的空闲执行器可用于单路补跑")

        key = self.security.get_secret(chosen["key_ref"]) if chosen.get("key_ref") else None
        exec_agent = self._prepare_agent_for_branch(
            task_id,
            chosen,
            member,
            isolate=True,
            allowed_paths=allowed_paths,
        )
        adapter = self.adapter_factory(exec_agent, key)
        sys_prompt = f"你是岗位「{slot_stub['role_name']}」的并行成员，请单独补跑以下职责并给出完整可交接结果：{duty}。"
        usr_sections = [f"【用户原始任务】\n{env.get('original_prompt', '')}"]
        if note.strip():
            usr_sections.append(f"【针对本路分工的补充/修正要求】\n{note.strip()}")
        if target_rep.get("report"):
            usr_sections.append(f"【本路上一版输出（供改进）】\n{target_rep['report']}")
        res = await invoke(self.db, task_id, slot_stub, chosen, member, adapter, sys_prompt, "\n\n".join(usr_sections))
        ok = res.ok and bool(res.output.strip())
        self.db.add_execution_log(
            task_id=task_id,
            slot_id=slot_stub["slot_id"],
            agent_id=chosen["agent_id"],
            status="success" if ok else "failed",
            summary=f"单路补跑「{duty}」({member})" + ("成功" if ok else "失败"),
            duration_ms=res.latency_ms,
        )
        if not ok:
            raise ValueError(f"单路补跑失败：{res.error_message or '无输出'}")

        reports[rep_pos] = {
            **target_rep,
            "member": member,
            "status": "completed",
            "agent_id": chosen["agent_id"],
            "agent_name": chosen["display_name"],
            "report": res.output.strip(),
            "error": "",
        }
        step_rec["bot_reports"] = reports
        lead_block = str(step_rec.get("deliverable") or "").split("\n\n【并行分工")[0]
        blocks = [lead_block] if lead_block else []
        for n, part in enumerate(reports, 1):
            if part.get("status") == "failed":
                blocks.append(f"【并行分工 {n} · {part['duty']} · {part['agent_name']} · 失败待补】\n错误：{part.get('error', '未知错误')}")
            else:
                blocks.append(f"【并行分工 {n} · {part['duty']} · {part['agent_name']}】\n{part['report']}")
        new_deliverable = "\n\n".join(blocks)
        step_rec["deliverable"] = new_deliverable
        history[target_idx] = step_rec

        def _mutate(cur: dict[str, Any]) -> tuple[dict[str, Any], str | None, str | None, str | None]:
            e = dict(cur["envelope"] or {})
            e["step_history"] = history
            if target_idx == len(history) - 1:
                e["deliverable"] = new_deliverable
                e["bot_reports"] = reports
            return e, cur["current_slot_id"], cur["author_agent"], cur["lock_state"]

        await self.update_envelope_cas(task_id, _mutate)
        return {
            "ok": True,
            "task_id": task_id,
            "member": member,
            "agent_id": chosen["agent_id"],
            "agent_name": chosen["display_name"],
            "report": res.output.strip(),
        }

    @staticmethod
    def _join_reports(envelope, leader, reports):
        blocks = [f"【岗位主责 · {leader['display_name']}】\n{envelope.deliverable or envelope.summary}"]
        for n, part in enumerate(reports, 1):
            if part.get("status") == "failed":
                blocks.append(
                    f"【并行分工 {n} · {part['duty']} · {part['agent_name']} · 失败待补】\n"
                    f"失败原因：{part.get('error') or '执行未完成'}（可单独补跑 {part.get('member', f'worker-{n}')}）"
                )
            else:
                blocks.append(f"【并行分工 {n} · {part['duty']} · {part['agent_name']}】\n{part['report']}")
        return envelope.model_copy(update={"deliverable": "\n\n".join(blocks)})

    async def _invoke_agent_with_envelope(
        self,
        *,
        agent: dict[str, Any],
        slot: dict[str, Any],
        task_id: str,
        system_prompt: str,
        user_prompt: str,
    ) -> tuple[TaskEnvelopePayload | None, ExecuteResult, bool]:
        """执行单次 Agent 调用，并完成电子面单清洗、1 次原地纠错重生成或纯文本包装。"""
        api_key = self.security.get_secret(agent["key_ref"]) if agent.get("key_ref") else None
        exec_agent = self._prepare_agent_for_branch(
            task_id,
            agent,
            "lead",
            isolate=bool(slot.get("bots")),
            allowed_paths=slot.get("_main_allowed_paths"),
        )
        adapter = self.adapter_factory(exec_agent, api_key)
        exec_res = await invoke(self.db,task_id,slot,agent,"lead",adapter,system_prompt,user_prompt)
        if not exec_res.ok:
            return None, exec_res, False

        parsed = parse_and_repair_envelope(
            exec_res.output,
            task_id=task_id,
            step_order=int(slot["step_order"]),
            role_name=slot["role_name"],
            author_agent=agent["agent_id"],
            allow_plain_text_wrap=exec_res.is_plain_text_tool,
        )
        if parsed.ok and parsed.envelope is not None:
            return parsed.envelope, exec_res, parsed.repaired

        # 严格 JSON 解析失败：触发 1 次原地打回重写
        retry_res = await invoke(self.db,task_id,slot,agent,"repair",adapter,system_prompt,parsed.repair_prompt)
        total_ms = exec_res.latency_ms + retry_res.latency_ms
        if not retry_res.ok:
            retry_res.retryable = False
            return None, retry_res, False
        if retry_res.ok:
            parsed2 = parse_and_repair_envelope(
                retry_res.output,
                task_id=task_id,
                step_order=int(slot["step_order"]),
                role_name=slot["role_name"],
                author_agent=agent["agent_id"],
                allow_plain_text_wrap=True,
            )
            merged_res = ExecuteResult(
                ok=True,
                output=retry_res.output,
                latency_ms=total_ms,
                status_code=retry_res.status_code,
            )
            if parsed2.ok and parsed2.envelope is not None:
                return parsed2.envelope, merged_res, True

        # 兜底：若重写依然失败，将首次输出包装为信封保证不丢失用户内容
        fallback_parsed = parse_and_repair_envelope(
            exec_res.output,
            task_id=task_id,
            step_order=int(slot["step_order"]),
            role_name=slot["role_name"],
            author_agent=agent["agent_id"],
            allow_plain_text_wrap=True,
        )
        return fallback_parsed.envelope, exec_res, True

    async def run_task(self, task_id: str) -> dict[str, Any]:
        """执行完整动态接力流水线（含自动顶班、异常冷却、防死循环、手机审批挂起与防休眠）。"""
        row = self.db.get_task_envelope(task_id)
        if not row:
            raise KeyError(f"任务不存在: {task_id}")

        if row["envelope"]["task_status"] != "queued":
            return self.get_task_detail(task_id) or {}
        flow_id = row["flow_id"]
        all_slots = row["envelope"].get("workflow_snapshot") or self.db.ensure_default_workflow_slots(flow_id)
        disabled_slots = [s for s in all_slots if not s.get("enabled", True)]
        slots = [s for s in all_slots if s.get("enabled", True)]
        if not slots:
            err_msg = "所有流水线步骤均已关闭，请至少启用一个步骤后再运行任务"
            await self.update_envelope_cas(
                task_id,
                lambda cur: (
                    {**cur["envelope"], "task_status": "failed", "summary": err_msg},
                    cur["current_slot_id"],
                    cur["author_agent"],
                    "failed",
                ),
            )
            self.db.add_execution_log(
                task_id=task_id,
                slot_id=None,
                agent_id="system",
                status="error",
                summary=err_msg,
                duration_ms=0,
            )
            self.render_readonly_board()
            return self.get_task_detail(task_id) or {}
        if disabled_slots:
            skipped_names = "、".join(f"步骤{s['step_order']}({s['role_name']})" for s in disabled_slots)
            self.db.add_execution_log(
                task_id=task_id,
                slot_id=None,
                agent_id="system",
                status="disabled_skipped",
                summary=f"已按用户配置自动跳过停用步骤：{skipped_names}",
                duration_ms=0,
            )
        env_state = row["envelope"]
        checkpoint = env_state.get("checkpoint") or {}
        slot_idx = checkpoint.get("step", 0)
        previous_steps = env_state.get("step_results") or []
        round_no = len(previous_steps)
        original_prompt = str(env_state.get("original_prompt") or "")
        extra_input = str(env_state.get("extra_input") or "")
        if env_state.get("turn_no", 1) > 1:
            history = self.db.conversation_turns(task_id, limit=6)
            context = "\n".join(
                f"用户：{turn['prompt'][:1500]}\n助手：{(turn['deliverable'] or turn['summary'] or '')[:4500]}"
                for turn in history
            )
            extra_input = f"【以往对话，仅作背景，不代表本轮授权】\n{context[-18000:]}\n【本轮补充】\n{extra_input}"
        max_revisions = int(env_state.get("max_revisions", self.default_max_revisions))

        self._stop_requested.discard(task_id)
        self._rollback_requested.discard(task_id)
        self.power_guard.acquire(task_id)

        try:
            # Only the owner of this queued version may dispatch it.
            if not self.db.update_envelope_cas_once(
                task_id=task_id, expected_version=row["version"],
                envelope_data={**env_state, "task_status":"running"},
                current_slot_id=slots[slot_idx]["slot_id"],
                author_agent=row["author_agent"], lock_state="running"):
                return self.get_task_detail(task_id) or {}

            file_exclusions: set[str] = set()
            revisions_used = int(env_state.get("revisions_used", 0))
            handoffs: dict[int, dict[str, Any]] = {}
            for record in previous_steps:
                for idx, prior in enumerate(slots[:slot_idx]):
                    if prior["slot_id"] == record["slot_id"]:
                        handoffs[idx] = record
            revision_feedback = checkpoint.get("feedback", "")
            safety_guard = round_no
            max_total_hops = max(12, len(slots) * (max_revisions + 3))

            while 0 <= slot_idx < len(slots) and safety_guard < max_total_hops:
                if task_id in self._stop_requested:
                    break
                safety_guard += 1
                slot = dict(slots[slot_idx], _files=env_state.get("attachments", []), _excluded=file_exclusions)
                point = {"step": slot_idx, "round": round_no, "feedback": revision_feedback}
                slot["_checkpoint"] = point
                await self.update_envelope_cas(task_id, lambda cur: (
                    {**cur["envelope"], "checkpoint": point}, slot["slot_id"], cur["author_agent"], "running"))
                tried_agents: set[str] = set()
                step_envelope: TaskEnvelopePayload | None = None
                used_agent: dict[str, Any] | None = None
                reports = None
                last_error_msg = ""

                while True:
                    if task_id in self._stop_requested:
                        break
                    override_aid = self._agent_override.get(task_id)
                    effective_slot = (
                        {**slot, "bound_agent_id": override_aid}
                        if override_aid and override_aid not in tried_agents
                        else slot
                    )
                    try:
                        if slot["_files"] and files_api.references([f["path"] for f in slot["_files"]]) != slot["_files"]:
                            raise ValueError("附件路径或大小已改变，请重新提交任务")
                    except ValueError as exc:
                        last_error_msg = str(exc)
                        break
                    agent, is_fallback, fb_reason = self.resolve_agent_for_slot(
                        effective_slot,
                        exclude_agent_ids=tried_agents | file_exclusions,
                    )
                    if agent is None:
                        last_error_msg = last_error_msg or fb_reason or "无符合能力要求的空闲工具可用"
                        break

                    tried_agents.add(agent["agent_id"])
                    self.dsh.issue_directive(
                        task_id=task_id,
                        current_step=int(slot["step_order"]),
                        action="retry" if is_fallback else "route",
                        next_role=slot["role_name"],
                        assigned_tool=agent["display_name"],
                        phone_notify=f"步骤 {slot['step_order']}/{len(slots)}「{slot['role_name']}」由 {agent['display_name']} 接手执行",
                        total_steps=len(slots),
                    )
                    if is_fallback:
                        self.db.add_execution_log(
                            task_id=task_id,
                            slot_id=slot["slot_id"],
                            agent_id=agent["agent_id"],
                            status="fallback",
                            summary=(
                                f"岗位「{slot['role_name']}」{fb_reason or '原定工具不可用'}，"
                                f"已切换至备用执行器「{agent['display_name']}」({agent['agent_id']}) 接力"
                            ),
                            duration_ms=0,
                        )

                    system_prompt = build_step_system_prompt(
                        role_name=slot["role_name"],
                        skill_path=slot.get("skill_path"),
                        task_id=task_id,
                        step_order=int(slot["step_order"]),
                        author_agent=agent["agent_id"],
                    )
                    # 加载该岗位已批准固化的增量规则（仅影响当前岗位）
                    approved_patches = self.diagnosis.list_approved_for_slot(slot["slot_id"])
                    if approved_patches:
                        rules_txt = "\n".join(f"- {p['rule_patch']}" for p in approved_patches)
                        system_prompt += f"\n\n【本岗位已批准的执行规则】\n{rules_txt}"

                    user_prompt = self._build_step_user_prompt(
                        original_prompt=original_prompt,
                        extra_input=extra_input,
                        prev_envelope=handoffs.get(slot_idx - 1),
                        revision_feedback=revision_feedback,
                    )

                    # 若为审校打回重做：先诊断再定点打运行期局部补丁（最多 3 次，绝不改动原模板）
                    trial_patch: dict[str, Any] | None = None
                    if revision_feedback:
                        trial_patch = self.diagnosis.diagnose_and_create_trial(
                            task_id=task_id,
                            slot_id=slot["slot_id"],
                            role_name=slot["role_name"],
                            review_feedback=revision_feedback,
                        )
                        if trial_patch:
                            system_prompt, user_prompt = apply_patch_to_inputs(system_prompt, user_prompt, trial_patch)

                    user_prompt += files_api.context(slot["_files"])
                    async def primary():
                        instructions = system_prompt
                        if slot.get("bots"):
                            if "_main_duty" in slot:
                                instructions += "\n本次主责分工：" + slot["_main_duty"]
                            duties = [b["duty"] for b in slot["bots"]]
                            instructions += "\n你负责本岗位主任务和流转判断。以下职责由同岗位成员同步完成，系统会统一交接结果，请勿重复承担：" + json.dumps(duties, ensure_ascii=False)
                        return await self._invoke_agent_with_envelope(
                            agent=agent, slot=slot, task_id=task_id,
                            system_prompt=instructions, user_prompt=user_prompt,
                        )

                    if slot.get("bots") and reports is None:
                        try:
                            outcome, reports = await self._parallel_reports(task_id, slot, agent, user_prompt, primary)
                        except Exception as exc:
                            last_error_msg = f"并行分工失败：{exc}"
                            break
                    else:
                        # Retrying the primary must not repeat successful side work.
                        try:
                            outcome = await primary()
                        except Exception as exc:
                            last_error_msg = str(exc) or "执行中断，需核对提交状态"
                            break
                    if task_id in self._stop_requested:
                        break
                    env_obj, exec_res, was_repaired = outcome
                    if reports and exec_res.ok and env_obj is not None:
                        env_obj = self._join_reports(env_obj, agent, reports)

                    if exec_res.ok and env_obj is not None:
                        step_envelope = env_obj
                        used_agent = agent
                        if trial_patch:
                            self.diagnosis.mark_verified(trial_patch["patch_id"])
                        self.db.add_execution_log(
                            task_id=task_id,
                            slot_id=slot["slot_id"],
                            agent_id=agent["agent_id"],
                            status="success",
                            summary=(
                                f"[{slot['role_name']}] {env_obj.summary}"
                                + ("（已自动清洗修复 JSON 格式）" if was_repaired else "")
                            ),
                            duration_ms=exec_res.latency_ms,
                        )
                        break

                    # 仅真正触发 429/额度限流时置入冷却；单次超时或普通报错仅在本步尝试备用执行器，不误伤后续步骤
                    last_error_msg = exec_res.error_message or "执行失败"
                    if slot["_files"] and re.search(r"file too large|unsupported file|cannot read file|access denied|permission denied|文件过大|不支持.{0,8}格式|无法读取附件|无法访问文件",last_error_msg,re.I):
                        file_exclusions.add(agent["agent_id"])
                    should_cooldown = bool(exec_res.is_rate_limit)
                    if should_cooldown:
                        self.mark_agent_cooldown(agent["agent_id"])
                    retry = exec_res.retryable and len(tried_agents) < 3
                    fail_suffix = "（限流，尝试备用执行器）" if retry else ""
                    self.db.add_execution_log(
                        task_id=task_id,
                        slot_id=slot["slot_id"],
                        agent_id=agent["agent_id"],
                        status="cooldown" if should_cooldown else "failed",
                        summary=f"[{slot['role_name']}] 工具「{agent['display_name']}」执行失败：{last_error_msg}{fail_suffix}",
                        duration_ms=exec_res.latency_ms,
                    )
                    if not retry:
                        break
                    await asyncio.sleep(0.5 * 2 ** (len(tried_agents) - 1))

                if task_id in self._stop_requested:
                    break

                if step_envelope is None or used_agent is None:
                    # 所有候选工具都失败 -> 任务置为 failed
                    await self.update_envelope_cas(
                        task_id,
                        lambda cur: (
                            {
                                **cur["envelope"],
                                "task_status": "failed",
                                "summary": f"岗位「{slot['role_name']}」执行失败：{last_error_msg}",
                                "revisions_used": revisions_used,
                            },
                            slot["slot_id"],
                            cur["author_agent"],
                            "failed",
                        ),
                    )
                    self.render_readonly_board()
                    return self.get_task_detail(task_id)  # type: ignore[return-value]

                step_dict = step_envelope.model_dump()
                step_record = {
                    **step_dict,
                    **({"main_duty": slot["_main_duty"]} if "_main_duty" in slot else {}),
                    **({"bot_reports": reports} if reports else {}),
                    "slot_id": slot["slot_id"],
                    "agent_name": used_agent["display_name"],
                    "completed_at": datetime.now(timezone.utc).isoformat(),
                }

                # 决定下一步流转方向
                next_action = step_envelope.next_action
                will_revise = (
                    next_action == "revise"
                    and slot_idx > 0
                    and revisions_used < max_revisions
                )
                will_finish = (
                    next_action == "finish"
                    or (not will_revise and slot_idx == len(slots) - 1)
                )

                if will_revise:
                    revisions_used += 1
                    revision_feedback = f"{step_envelope.summary}\n{step_envelope.deliverable}".strip()
                    next_slot_idx = slot_idx - 1
                    next_lock = "running"
                    next_task_status = "running"
                    self.db.add_execution_log(
                        task_id=task_id,
                        slot_id=slot["slot_id"],
                        agent_id=used_agent["agent_id"],
                        status="revise",
                        summary=f"审查打回至上一步「{slots[next_slot_idx]['role_name']}」（第 {revisions_used}/{max_revisions} 次回退）",
                        duration_ms=0,
                    )
                elif next_action == "revise" and revisions_used >= max_revisions:
                    will_finish = True
                    next_slot_idx = len(slots)
                    next_lock = "completed"
                    next_task_status = "completed"
                    self.db.add_execution_log(
                        task_id=task_id,
                        slot_id=slot["slot_id"],
                        agent_id=used_agent["agent_id"],
                        status="limit_reached",
                        summary=f"已达到最大打回次数上限（{max_revisions} 次），为防止死循环已结束本次任务",
                        duration_ms=0,
                    )
                elif will_finish:
                    revision_feedback = ""
                    next_slot_idx = len(slots)
                    next_lock = "completed"
                    next_task_status = "completed"
                else:
                    revision_feedback = ""
                    next_slot_idx = slot_idx + 1
                    next_lock = "running"
                    next_task_status = "running"

                needs_approval = bool(slot.get("ask_popup") or slot.get("require_approval")) and not will_revise
                if needs_approval:
                    next_lock = "waiting_approval"
                    next_task_status = "waiting_approval"

                next_slot_id = (
                    slots[next_slot_idx]["slot_id"]
                    if 0 <= next_slot_idx < len(slots)
                    else slot["slot_id"]
                )

                def _apply_step(cur: dict[str, Any]) -> tuple[dict[str, Any], str | None, str | None, str | None]:
                    prev_steps = list(cur["envelope"].get("step_results") or [])
                    prev_steps.append(step_record)
                    next_env_payload = {
                        **cur["envelope"],
                        "task_status": next_task_status,
                        "revisions_used": revisions_used,
                        "summary": step_envelope.summary,
                        "deliverable": step_envelope.deliverable,
                        "latest_envelope": step_record,
                        "step_results": prev_steps,
                        "checkpoint": None,
                    }
                    return next_env_payload, next_slot_id, used_agent["agent_id"], next_lock

                await self.update_envelope_cas(task_id, _apply_step)
                self.render_readonly_board()

                round_no += 1
                handoffs[slot_idx] = step_record
                gate_decision = "continue"

                if needs_approval:
                    self.start_timeout_watcher()
                    ev = asyncio.Event()
                    self._approval_events[task_id] = ev
                    timeout_skip_sec = max(0, int(slot.get("timeout_skip_sec", 180)))
                    gate_id = self._gate_id(task_id, slot["slot_id"], safety_guard, env_state)
                    deadline_ts = (time.time() + timeout_skip_sec) if timeout_skip_sec > 0 else 0.0
                    gate_entry: dict[str, Any] = {
                        "gate_id": gate_id,
                        "task_id": task_id,
                        "slot_id": slot["slot_id"],
                        "role_name": slot["role_name"],
                        "deadline_ts": deadline_ts,
                        "event": ev,
                        "loop": asyncio.get_running_loop(),
                        "resolved": False,
                        "decision": "continue",
                        "source": "",
                        "note": "",
                    }
                    with self._gate_lock:
                        self._pending_gates[task_id] = gate_entry

                    scene_name = "checkpoint_final" if will_finish else "checkpoint_mid"
                    timeout_tip = (
                        f"（{timeout_skip_sec} 秒内未操作将自动继续）"
                        if timeout_skip_sec > 0
                        else "（等待手动确认后推进）"
                    )
                    self.dsh.issue_directive(
                        task_id=task_id,
                        current_step=int(slot["step_order"]),
                        action="wait_human",
                        next_role="待审批" if will_finish else (slots[next_slot_idx]["role_name"] if 0 <= next_slot_idx < len(slots) else slot["role_name"]),
                        assigned_tool=used_agent["display_name"],
                        phone_notify=f"步骤「{slot['role_name']}」已完成{timeout_tip}",
                        total_steps=len(slots),
                    )
                    self.db.add_execution_log(
                        task_id=task_id,
                        slot_id=slot["slot_id"],
                        agent_id="system",
                        status="waiting_approval",
                        summary=f"步骤「{slot['role_name']}」已完成，等待审批{timeout_tip}",
                        duration_ms=0,
                    )
                    if self.ntfy_service is not None:
                        await self.ntfy_service.send_mobile_notification(
                            title=f"等待确认 · {slot['role_name']}",
                            message=f"步骤已完成：{step_envelope.summary}\n{timeout_tip}",
                            task_id=task_id,
                            include_actions=True,
                            scene=scene_name,
                            priority=4,
                        )
                    try:
                        await ev.wait()
                    finally:
                        self._approval_events.pop(task_id, None)
                        with self._gate_lock:
                            self._pending_gates.pop(task_id, None)

                    if task_id in self._stop_requested:
                        break

                    gate_decision = str(gate_entry.get("decision") or "continue")
                    gate_source = str(gate_entry.get("source") or "")
                    gate_note = str(gate_entry.get("note") or "")

                    if gate_source == "timeout_auto_skip":
                        self.db.add_execution_log(
                            task_id=task_id,
                            slot_id=slot["slot_id"],
                            agent_id="system",
                            status="auto_skipped",
                            summary=f"步骤「{slot['role_name']}」超过 {timeout_skip_sec} 秒未人工操作，后台守护线程已自动结束等待并继续执行",
                            duration_ms=0,
                        )
                        if self.ntfy_service is not None:
                            await self.ntfy_service.send_mobile_notification(
                                title=f"⏭️ 审批超时，自动继续 · {slot['role_name']}",
                                message=f"超过 {timeout_skip_sec} 秒未操作，已自动跳过询问并推进后续流程。",
                                task_id=task_id,
                                include_actions=False,
                                priority=3,
                            )

                    if gate_decision == "redo":
                        revision_feedback = gate_note or "用户要求重做当前步骤，请提升交付质量"
                        will_finish = False
                        next_slot_idx = slot_idx
                        await self.update_envelope_cas(
                            task_id,
                            lambda cur: ({**cur["envelope"], "task_status": "running"}, slot["slot_id"], cur["author_agent"], "running"),
                        )
                    elif gate_decision == "rollback" and slot_idx > 0:
                        revision_feedback = gate_note or "用户要求回滚至上一步重新调整"
                        will_finish = False
                        next_slot_idx = slot_idx - 1
                        await self.update_envelope_cas(
                            task_id,
                            lambda cur: ({**cur["envelope"], "task_status": "running"}, slots[next_slot_idx]["slot_id"], cur["author_agent"], "running"),
                        )
                    elif will_finish:
                        await self.update_envelope_cas(
                            task_id,
                            lambda cur: (
                                {**cur["envelope"], "task_status": "completed"},
                                slot["slot_id"],
                                used_agent["agent_id"],
                                "completed",
                            ),
                        )
                        self.render_readonly_board()
                    else:
                        await self.update_envelope_cas(
                            task_id,
                            lambda cur: (
                                {**cur["envelope"], "task_status": "running"},
                                next_slot_id,
                                cur["author_agent"],
                                "running",
                            ),
                        )

                # 支持手机远程暂停点等待
                pause_ev = self._pause_events.get(task_id)
                if pause_ev is not None and not will_finish:
                    await pause_ev.wait()
                    if task_id in self._stop_requested:
                        break

                # 支持桌面端/手机端对运行中或暂停中任务的定向回滚
                if task_id in self._rollback_requested:
                    self._rollback_requested.discard(task_id)
                    if slot_idx > 0:
                        revision_feedback = "用户要求返回上一步重新调整"
                        will_finish = False
                        next_slot_idx = slot_idx - 1
                        await self.update_envelope_cas(
                            task_id,
                            lambda cur: (
                                {**cur["envelope"], "task_status": "running"},
                                slots[next_slot_idx]["slot_id"],
                                cur["author_agent"],
                                "running",
                            ),
                        )

                if will_finish:
                    self.dsh.issue_directive(
                        task_id=task_id,
                        current_step=int(slot["step_order"]),
                        action="complete",
                        next_role="done",
                        assigned_tool=used_agent["display_name"],
                        phone_notify=f"任务 {task_id} 已完成：{step_envelope.summary[:120]}",
                        total_steps=len(slots),
                    )
                    if self.ntfy_service is not None:
                        await self.ntfy_service.send_mobile_notification(
                            title=f"任务已完成 · {slot['role_name']} [#{task_id}]",
                            message=step_envelope.summary,
                            task_id=task_id,
                            include_actions=True,
                            scene="checkpoint_final",
                            priority=3,
                        )
                    self.render_readonly_board()
                    break

                if next_slot_idx <= slot_idx:
                    for stale in [i for i in handoffs if i >= next_slot_idx]:
                        del handoffs[stale]
                slot_idx = next_slot_idx

            if task_id in self._stop_requested:
                cur_row = self.db.get_task_envelope(task_id)
                if cur_row and cur_row["envelope"].get("task_status") != "stopped":
                    await self.update_envelope_cas(
                        task_id,
                        lambda cur: (
                            {
                                **cur["envelope"],
                                "task_status": "stopped",
                                "summary": "任务已被用户强制停止",
                            },
                            cur["current_slot_id"],
                            cur["author_agent"],
                            "stopped",
                        ),
                    )
                    self.render_readonly_board()

            return self.get_task_detail(task_id)  # type: ignore[return-value]
        except asyncio.CancelledError:
            try:
                cur_row = self.db.get_task_envelope(task_id)
                if (cur_row and cur_row["envelope"].get("task_status") == "waiting_approval"
                        and task_id not in self._stop_requested):
                    raise
                if cur_row and cur_row["envelope"].get("task_status") not in ("completed", "stopped"):
                    await self.update_envelope_cas(
                        task_id,
                        lambda cur: (
                            {
                                **cur["envelope"],
                                "task_status": "stopped",
                                "summary": "任务已被用户强制停止",
                            },
                            cur["current_slot_id"],
                            cur["author_agent"],
                            "stopped",
                        ),
                    )
                    self.render_readonly_board()
            except Exception:
                pass
            raise
        finally:
            self._approval_events.pop(task_id, None)
            self._stop_requested.discard(task_id)
            self._rollback_requested.discard(task_id)
            self.power_guard.release(task_id)

    def _build_task_stats(
        self,
        step_results: list[dict[str, Any]],
        logs: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """汇总单次任务总耗时、各步耗时/工具与顶班/重试/超时跳过统计（零副作用，兼容历史记录）。"""
        slot_dur: dict[str, int] = {}
        total_ms = 0
        fallback_cnt = 0
        retry_cnt = 0
        auto_skip_cnt = 0
        disabled_skip_cnt = 0

        for lg in logs:
            st = str(lg.get("status") or "").lower()
            dur = max(0, int(lg.get("duration_ms") or 0))
            total_ms += dur
            sid = str(lg.get("slot_id") or "")
            if sid and dur > 0:
                slot_dur[sid] = slot_dur.get(sid, 0) + dur
            if st == "fallback":
                fallback_cnt += 1
            elif st in ("retry", "error", "revising"):
                retry_cnt += 1
            elif st == "auto_skipped":
                auto_skip_cnt += 1
            elif st == "disabled_skipped":
                disabled_skip_cnt += 1

        step_timings: list[dict[str, Any]] = []
        for sr in step_results:
            sid = str(sr.get("slot_id") or "")
            step_timings.append(
                {
                    "step_order": int(sr.get("step_order") or 0),
                    "role_name": str(sr.get("role_name") or ""),
                    "agent_name": str(sr.get("agent_name") or sr.get("author_agent") or ""),
                    "duration_ms": slot_dur.get(sid, 0),
                }
            )

        return {
            "total_duration_ms": total_ms,
            "steps_executed": len(step_results),
            "fallback_count": fallback_cnt,
            "retry_count": retry_cnt,
            "auto_skip_count": auto_skip_cnt,
            "disabled_skip_count": disabled_skip_cnt,
            "step_timings": step_timings,
        }

    def get_task_detail(self, task_id: str) -> dict[str, Any] | None:
        row = self.db.get_task_envelope(task_id)
        if not row:
            return None
        env = row["envelope"]
        logs = self.db.list_execution_logs(task_id)
        step_results = list(env.get("step_results") or [])
        return {
            "task_id": row["task_id"],
            "flow_id": row["flow_id"],
            "status": str(env.get("task_status") or row["lock_state"]),
            "lock_state": row["lock_state"],
            "version": row["version"],
            "current_slot_id": row["current_slot_id"],
            "author_agent": row["author_agent"],
            "original_prompt": str(env.get("original_prompt") or ""),
            "summary": str(env.get("summary") or ""),
            "deliverable": str(env.get("deliverable") or ""),
            "revisions_used": int(env.get("revisions_used") or 0),
            "step_results": step_results,
            "logs": logs,
            "stats": self._build_task_stats(step_results, logs),
            "envelope": env,
            "updated_at": row["updated_at"],
        }

    def list_tasks(self, limit: int = 50) -> list[dict[str, Any]]:
        rows = self.db.list_task_envelopes(limit=limit)
        items: list[dict[str, Any]] = []
        fallback = self.db.list_workflow_slots()
        totals = self.db.execution_totals([row["task_id"] for row in rows])
        for row in rows:
            env = row["envelope"]
            total_ms = totals.get(row["task_id"], 0)
            steps = [s for s in (env.get("workflow_snapshot") or fallback) if s.get("enabled", True)]
            index = next((i for i,s in enumerate(steps,1) if s["slot_id"]==row["current_slot_id"]),0)
            items.append(
                {
                    "steps": [str(s["role_name"]) for s in steps],
                    "step": len(steps) if env.get("task_status") in ("completed","succeeded") else index,
                    "task_id": row["task_id"],
                    "flow_id": row["flow_id"],
                    "status": str(env.get("task_status") or row["lock_state"]),
                    "lock_state": row["lock_state"],
                    "version": row["version"],
                    "current_slot_id": row["current_slot_id"],
                    "author_agent": row["author_agent"],
                    "original_prompt": str(env.get("thread_title") or env.get("original_prompt") or ""),
                    "extra_input": str(env.get("extra_input") or ""),
                    "attachments": env.get("attachments", []),
                    "summary": str(env.get("summary") or ""),
                    "role": next((s["role_name"] for s in env.get("workflow_snapshot",[]) if s["slot_id"] == row["current_slot_id"]), None),
                    "deliverable_preview": str(env.get("deliverable") or "")[:220],
                    "total_duration_ms": total_ms,
                    "updated_at": row["updated_at"],
                }
            )
        return items

    # -------- 只读任务看板单向渲染（绝不反向解析） --------
    def render_readonly_board(self) -> Path:
        """将当前任务与步骤执行进度单向覆盖渲染至 data/任务进度看板.md（UTF-8）。"""
        self.data_dir.mkdir(parents=True, exist_ok=True)
        tasks = self.db.list_task_envelopes(limit=20)
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        lines: list[str] = [
            "# 多 Agent 编排任务进度看板",
            "",
            "> **本文件由调度引擎自动生成，仅供只读查看，请勿手动编辑。**",
            f"> 最近渲染时间：{now_str}",
            "",
        ]
        if not tasks:
            lines.append("当前暂无执行中的任务。")
        else:
            lines.extend(
                [
                    "## 任务总览",
                    "",
                    "| 任务编号 | 状态 | 版本号 | 原始需求 | 最新摘要 | 更新时间 |",
                    "| :--- | :--- | :---: | :--- | :--- | :--- |",
                ]
            )
            for row in tasks:
                env = row["envelope"]
                status = str(env.get("task_status") or row["lock_state"])
                orig = str(env.get("original_prompt") or "").replace("|", "｜").replace("\n", " ")[:40]
                summ = str(env.get("summary") or "").replace("|", "｜").replace("\n", " ")[:60]
                lines.append(
                    f"| `{row['task_id']}` | `{status}` | v{row['version']} | {orig} | {summ} | {row['updated_at']} |"
                )

            lines.append("")
            lines.append("## 各任务接力明细")
            lines.append("")
            for row in tasks[:8]:
                env = row["envelope"]
                steps = list(env.get("step_results") or [])
                lines.append(f"### 任务 `{row['task_id']}`（状态：`{env.get('task_status', row['lock_state'])}` · v{row['version']}）")
                if not steps:
                    lines.append("- 尚未产出步骤成果。")
                else:
                    for st in steps:
                        s_sum = str(st.get("summary") or "").replace("\n", " ")
                        lines.append(
                            f"- **第 {st.get('step_order')} 步 · {st.get('role_name')}** "
                            f"（执行工具：`{st.get('agent_name') or st.get('author_agent')}` / 动作：`{st.get('next_action')}`）：{s_sum}"
                        )
                lines.append("")

        self.board_path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
        return self.board_path
