"""Shared validation and revisions for the desktop and paired devices."""
import hashlib
import json

from fastapi import HTTPException
from app.schemas import WorkflowSlotsUpdateRequest
from app.skill_loader import list_available_skills, resolve_skill_path


def revision(slots):
    return hashlib.sha256(json.dumps(slots, sort_keys=True).encode()).hexdigest()


def save(db, payload, extra_dirs=None):
    if payload.revision and payload.revision != revision(db.list_workflow_slots(payload.flow_id)):
        raise HTTPException(409, "另一端已修改分工，请重新加载后再保存")
    slots = [item.model_dump() for item in payload.slots]
    for item in slots:
        sp = (item.get("skill_path") or "").strip()
        if sp and resolve_skill_path(sp, extra_dirs=extra_dirs) is None:
            raise HTTPException(403, "步骤技能必须来自有效技能目录")
    return db.replace_workflow_slots(payload.flow_id, slots)


def catalog(db):
    agents = [dict(id=a["agent_id"],name=a["display_name"],status=a["status"],
                   capabilities=a["capabilities"]) for a in db.list_agents()]
    skills = {hashlib.sha256(s["skill_path"].encode()).hexdigest():s
              for s in list_available_skills()}
    return agents, skills


def read_plan(db):
    slots = db.ensure_default_workflow_slots("default")
    agents, skills = catalog(db)
    paths = {s["skill_path"]:k for k,s in skills.items()}
    data = []
    for item in slots:
        row = dict(item)
        path = row.pop("skill_path")
        row["skill"] = paths.get(path, "missing" if path else "")
        data.append(row)
    return dict(revision=revision(slots),slots=data,agents=agents,
                skills=[dict(id=k,name=s["name"]) for k,s in skills.items()])


def write_plan(db, req):
    old = db.list_workflow_slots("default")
    if req.get("revision") != revision(old):
        return {"error":"分工已在另一端更新，请重新打开工作流再修改"}
    agents, skills = catalog(db)
    known = {a["id"] for a in agents}
    ids = {s["slot_id"] for s in old}
    rows = []
    for i, raw in enumerate(req["slots"],1):
        s = dict(raw)
        if s.get("slot_id"):
            if s["slot_id"] not in ids:
                return {"error":"步骤不存在或重复"}
            ids.remove(s["slot_id"])
        s["step_order"] = i
        s["role_name"] = s["role_name"].strip()
        if any(a and a not in known for a in [s.get("bound_agent_id"),*[b.get("agent_id") for b in s.get("bots",[])]]):
            return {"error":"执行器已不存在，请重新选择"}
        if s.get("skill") and s["skill"] not in skills:
            return {"error":"技能已不存在，请重新选择"}
        s["skill_path"] = skills[s["skill"]]["skill_path"] if s.get("skill") else None
        rows.append(s)
    if not any(s.get("enabled",True) for s in rows):
        return {"error":"至少启用一个步骤"}
    try:
        save(db, WorkflowSlotsUpdateRequest(slots=rows,revision=req["revision"]))
    except (ValueError,HTTPException):
        return {"error":"请检查岗位名、技能、能力和审批时限"}
    return {"message":"已保存，新任务将使用这份分工。","task":""}
