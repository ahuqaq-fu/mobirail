"""Durable per-call checkpoints. Never hold a transaction over network I/O."""
from dataclasses import asdict
import hashlib
import json

from app.adapters.base import ExecuteResult
from app.timeline import invoke as dispatch


class UncertainDelivery(RuntimeError):
    """No safe retry without independent confirmation of delivery."""


def can_resume(db, task_id, checkpoint):
    if not checkpoint:
        return False
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT state FROM branch_attempts WHERE task_id=? AND step=? AND revision=?",
            (task_id, checkpoint["step"], checkpoint["round"]),
        ).fetchall()
    return bool(rows) and all(row[0] in ("failed", "success") for row in rows)


def _claim(db, key, fingerprint):
    with db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM branch_attempts WHERE task_id=? AND step=? AND revision=? AND member=?",
            key,
        ).fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO branch_attempts(task_id,step,revision,member,fingerprint,attempt,state) "
                "VALUES(?,?,?,?,?,1,'inflight')", (*key, fingerprint))
            return None
        if row["state"] == "success":
            if fingerprint != row["fingerprint"]:
                raise UncertainDelivery("已保存分支的输入或模型发生变化，已阻止重复调用")
            return ExecuteResult(**json.loads(row["response"]))
        if row["state"] != "failed":
            raise UncertainDelivery("上次请求可能已提交，已暂停重发")
        conn.execute(
            "UPDATE branch_attempts SET state='inflight', attempt=attempt+1, fingerprint=?, "
            "updated_at=CURRENT_TIMESTAMP WHERE task_id=? AND step=? AND revision=? AND member=?",
            (fingerprint, *key))
    return None


async def invoke(db, task_id, slot, agent, member, adapter, *args):
    checkpoint = slot.get("_checkpoint")
    if checkpoint is None:
        return await dispatch(db, task_id, slot, agent, member, adapter, *args)
    key = (task_id, checkpoint["step"], checkpoint["round"], member)
    identity = (agent["agent_id"], agent.get("adapter_type"), agent.get("endpoint_config"), args)
    fingerprint = hashlib.sha256(json.dumps(identity, sort_keys=True, default=str).encode()).hexdigest()
    cached = _claim(db, key, fingerprint)
    if cached is not None:
        return cached
    # Cancellation, crash or a failed commit leaves inflight. This is intentionally
    # conservative: an absent reply is not evidence that the provider did nothing.
    result = await dispatch(db, task_id, slot, agent, member, adapter, *args)
    if result.ok and result.output.strip():
        state = "success"
    elif (result.not_submitted or result.failure_kind in ("awaiting_authorization", "quota_exhausted")
          or (not result.is_timeout and result.status_code in (400,401,403,404,413,422,429))):
        state = "failed"
    else:
        state = "unknown"
    with db.connect() as conn:
        conn.execute(
            "UPDATE branch_attempts SET state=?,response=?,updated_at=CURRENT_TIMESTAMP "
            "WHERE task_id=? AND step=? AND revision=? AND member=? AND state='inflight'",
            (state, json.dumps(asdict(result), ensure_ascii=False) if state == "success" else None, *key))
    if state == "unknown":
        raise UncertainDelivery((result.error_message or "未获得可靠的执行结果") + "；提交状态不明，已阻止自动重发")
    return result
