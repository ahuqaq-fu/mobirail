import asyncio, json, tempfile, os, secrets, uuid
from unittest.mock import patch
from pathlib import Path
import iroh

async def exercise(folder):
    from app.main import create_app
    from app.mobile import ALPN, Mobile
    app = create_app(folder)
    m = app.state.mobile
    launched=[]
    m.orch.launch_task_background=launched.append
    dev = [await iroh.Endpoint.bind(iroh.EndpointOptions(relay_mode=iroh.RelayMode.disabled())) for _ in range(2)]
    async def rpc(n,req):
        c = await dev[n].connect(m.host.addr(),ALPN)
        try:
            stream = await c.open_bi()
            await stream.send().write_all(json.dumps(req).encode())
            await stream.send().finish()
            return json.loads(await stream.recv().read_to_end(1048576))
        finally:
            c.close(0,b"")
    async def upload(n, size):
        c = await dev[n].connect(m.host.addr(), ALPN)
        try:
            stream = await c.open_bi()
            data = json.dumps(dict(name="测试 文档.txt", size=size)).encode()
            await stream.send().write_all(b"F"+len(data).to_bytes(2,"big")+data)
            for i in range(size//262144):
                await stream.send().write_all((262144).to_bytes(4,"big")+bytes([i%256])*262144)
            await stream.send().write_all(bytes(4))
            await stream.send().finish()
            return json.loads(await stream.recv().read_to_end(4096))
        finally:
            c.close(0,b"")
    async def pair(n):
        m.issue()
        code=m.invite[0]
        t=asyncio.create_task(rpc(n,dict(op="pair",code=code)))
        while not m.pending:
            if t.done(): raise AssertionError(t.result())
            await asyncio.sleep(.01)
        m.decide(True,n==0)
        assert (await t)["control"]==(n==0)
        return code
    try:
        m.start()
        while m.host is None: await asyncio.sleep(.01)
        first=await pair(0)
        assert "error" in await rpc(1,dict(op="pair",code=first))
        await pair(1)
        assert len(Mobile(Path(folder),m.orch).devices)==2
        run=dict(op="run",prompt="isolated test",id=str(uuid.uuid4()))
        assert "error" in await rpc(1,run)
        result=await rpc(0,run)
        assert result==await rpc(0,run) and launched==[result["task"]]
        tid=result["task"]
        assert (await rpc(1,dict(op="list")))["tasks"][0]["id"]==tid
        detail=await rpc(0,dict(op="detail",task=tid))
        assert detail["prompt"]==run["prompt"]
        assert "error" in await rpc(0,dict(op="stop",task=tid,version=-1,id=str(uuid.uuid4())))
        from app import attachments
        assert "error" in await upload(1,0)
        assert "error" in await upload(0,1)
        assert not list(Path(folder).rglob("*.partial"))
        big = await upload(0,17*1024**2)
        assert big["bytes"]==17*1024**2
        key = dev[0].id().to_bytes().hex()
        paths = attachments.uploaded(Path(folder),key,[big["file"]])
        assert Path(paths[0]).read_bytes()==b"".join(bytes([i])*262144 for i in range(68))
        assert "error" in await rpc(0,dict(op="run",files=[str(uuid.uuid4())],prompt="test",id=str(uuid.uuid4())))
        slot = dict(_files=attachments.references(paths),bound_agent_id="builtin_web_gemini",required_capabilities=["text"])
        assert not attachments.accepts({"adapter_type":"official_api"},slot["_files"])
        cli = dict(adapter_type="cli_mcp",endpoint_config=dict(command_path="agy",file_limit_bytes=42))
        assert not attachments.accepts(cli,slot["_files"])
        cli["endpoint_config"].update(file_limit_bytes=0,file_types=["pdf"])
        assert not attachments.accepts(cli,slot["_files"])
        cli["endpoint_config"].update(file_types=["txt"])
        assert attachments.accepts(cli,slot["_files"])
        m.orch.db.ensure_builtin_tool_pool()
        chosen, fallback, why=m.orch.resolve_agent_for_slot(slot)
        assert chosen and fallback and chosen["adapter_type"]=="cli_mcp", (chosen,why)
        sent=await rpc(0,dict(op="run",files=[big["file"]],prompt="test",id=str(uuid.uuid4())))
        assert "task" in sent,sent
        assert m.orch.get_task_detail(sent["task"])["envelope"]["attachments"]==slot["_files"]
        print("PASS streamed 17 MiB, ownership, size/type rules, fallback and mobile task references")
        m.devices.clear()
        assert "error" in await rpc(0,dict(op="list"))
        print("PASS pair/replay/read-only/dedup/list/detail/version/revoke")
    finally:
        await m.stop()
        for d in dev: await d.close()

def test_link():
    with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ,LAO_DATA_DIR=tmp), patch("keyring.get_password",return_value=secrets.token_hex(32)),patch.object(iroh.Endpoint,"online",return_value=None):
        asyncio.run(asyncio.wait_for(exercise(tmp),25))

if __name__=="__main__":test_link()
