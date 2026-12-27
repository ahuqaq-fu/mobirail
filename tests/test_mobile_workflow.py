import asyncio
import os
import tempfile
import uuid
from unittest.mock import patch
from types import SimpleNamespace


async def exercise(folder):
    from app.main import create_app
    from app.routers.tasks import delete_task
    from app.routers.workflows import get_default_workflow, update_workflow_slots
    from app.schemas import WorkflowSlotsUpdateRequest
    from fastapi import HTTPException

    app=create_app(folder)
    request=SimpleNamespace(app=app)
    m=app.state.mobile
    m.devices={"admin":1,"reader":0}
    m.orch.launch_task_background=lambda tid:None
    db=m.orch.db
    a=db.create_agent(display_name="测试",adapter_type="cli_mcp",capabilities=["text"],endpoint_config={"base_url":"private"})
    async def send(op,device="admin",**params):
        return await m.command(device,dict(op=op,id=str(uuid.uuid4()),**params))

    plan=(await send("workflow"))["plan"]
    assert "private" not in str(plan)
    assert a["agent_id"] in [i["id"] for i in plan["agents"]]
    old=await get_default_workflow(request)
    first=(await send("run",prompt="第一条",extra="附件"))["task"]
    validation=m.orch.get_task_detail(first)
    assert validation["envelope"]["extra_input"]=="附件"
    plan["slots"].reverse()
    plan["slots"][0].update(role_name="审查",bots=[dict(agent_id=a["agent_id"],duty="检查"),dict(mode="auto",agent_id=None)],
        bound_agent_id=a["agent_id"],ask_popup=True,timeout_skip_sec=90)
    plan["slots"][1]["enabled"]=False
    assert "error" in await send("save_plan","reader",**plan)
    saved=await send("save_plan",**plan)
    assert "message" in saved,saved
    assert "error" in await send("save_plan",**plan)
    wf=await get_default_workflow(request)
    assert wf.slots[0].bots[1].mode=="auto" and not wf.slots[0].bots[1].duty
    assert wf.slots[0].role_name=="审查" and wf.slots[0].bots[0].duty=="检查"
    assert not wf.slots[1].enabled and wf.slots[0].ask_popup
    try:
        await update_workflow_slots(WorkflowSlotsUpdateRequest(**old.model_dump()),request)
        raise AssertionError("stale desktop edit")
    except HTTPException as e:
        assert e.status_code==409
    assert m.orch.get_task_detail(first)["envelope"]["workflow_snapshot"][0]["role_name"]!="审查"
    second=(await send("run",prompt="第二条"))["task"]
    assert (await send("list"))["tasks"][0]["slot"]=="审查"
    for status in ("running","queued","paused","waiting_approval","stopped"):
        await m.orch.update_envelope_cas(first,lambda cur:({**cur["envelope"],"task_status":status},cur["current_slot_id"],cur["author_agent"],status))
        version=m.orch.get_task_detail(first)["version"]
        if status!="stopped":
            assert "error" in await send("delete",task=first,version=version)
            try:
                await delete_task(first,request)
                raise AssertionError("desktop active delete")
            except HTTPException as e:assert e.status_code==409
    assert "error" in await send("delete","reader",task=first,version=version)
    assert "error" in await send("delete",task=first,version=version-1)
    assert "message" in await send("delete",task=first,version=version)
    assert not db.get_task_envelope(first) and not db.list_execution_logs(first)
    await m.orch.force_stop_task(second)
    assert (await delete_task(second,request))["ok"]
    assert (await send("detail",task=second))["gone"]
    assert not (await send("list"))["tasks"]
    print("PASS assignments, conflicts, snapshot, drafts payload, protected deletes, two-way delete")


def test_workflow():
    with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ,LAO_DATA_DIR=tmp):
        asyncio.run(exercise(tmp))


if __name__=="__main__":test_workflow()

