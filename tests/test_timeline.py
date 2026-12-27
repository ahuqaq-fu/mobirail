import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
import httpx
from app.main import create_app
from app.timeline import emit,invoke,page
from app.adapters.base import ExecuteResult
from app.adapters.codex_native import CodexPeer,ProtocolError
from app.adapters.acp import Channel


class Example:
    async def execute(self, phrase):
        emit("session.ready",protocol="acp")
        emit("output.progress",delta=phrase)
        await asyncio.sleep(.01)
        emit("output.progress",delta="!")
        return ExecuteResult(True, phrase,1)


class Sink:
    def __init__(self):
        self.sent=[]
    async def drain(self):
        pass
    def write(self,data):
        self.sent.append(json.loads(data))


def fake(*msgs):
    reader=asyncio.StreamReader()
    for m in msgs:
        reader.feed_data(json.dumps(m).encode()+b"\n")
    reader.feed_eof()
    return SimpleNamespace(stdin=Sink(),stdout=reader)


class TimelineTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.app=create_app(data_dir=Path(temp.name),force_fallback_vault=True)
        self.db=self.app.state.db
        self.db.create_task_envelope(task_id="example",flow_id="default",current_slot_id="slot",
            author_agent=None,envelope_data={"task_status":"running"})
        self.client=httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app),base_url="http://127.0.0.1:12450")
        self.addAsyncCleanup(self.client.aclose)
        self.headers={"X-DSH-Token":self.app.state.security.token}

    def call(self,adapter,member,prompt):
        return invoke(self.db,"example",{"slot_id":"slot"},{"agent_id":"a"},member,adapter,prompt)

    def done(self):
        self.assertTrue(self.db.update_envelope_cas_once(task_id="example",expected_version=1,
            envelope_data={"task_status":"completed"},current_slot_id=None,author_agent=None,lock_state="completed"))

    async def test_stream(self):
        await asyncio.gather(self.call(Example(),"lead","privateA"),self.call(Example(),"worker-1","privateB"))
        self.done()
        url="/api/tasks/example/events"
        for suffix in ("","/stream","/stream?include_text=true"):
            self.assertIn((await self.client.get(url+suffix)).status_code,(401,403))
        r=await self.client.get(url+"?limit=3",headers=self.headers)
        self.assertTrue(r.json()["more"])
        cursor=r.json()["cursor"]
        r=await self.client.get(url+"/stream",headers={**self.headers,"Last-Event-ID":str(cursor)})
        self.assertNotIn("private",r.text)
        self.assertIn("event: end",r.text)
        seq=[int(l[4:]) for l in r.text.splitlines() if l.startswith("id: ")]
        self.assertEqual(seq,sorted(set(seq)))
        self.assertGreater(min(seq),cursor)
        r=await self.client.get(url+"/stream?include_text=true",headers=self.headers)
        self.assertIn("privateA",r.text)
        records=page(self.db,"example",0,250)["events"]
        self.assertEqual(len({e["attempt"] for e in records if e["kind"]=="call.started"}),2)
        self.assertNotIn("private",str(records))
        self.assertTrue(self.db.delete_task_record("example"))
        with self.db.connect() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM rail_events").fetchone()[0],0)
        self.assertFalse(self.db.recent_text.cache)

    async def test_acp(self):
        def upd(event_type,**data):
            return dict(jsonrpc="2.0",method="session/update",params=dict(sessionId="s",update=dict(sessionUpdate=event_type,**data)))
        proc=fake(upd("plan",entries=[{"status":"completed","content":"private"}]),
                  upd("agent_thought_chunk",content={"type":"text","text":"private"}),
                  upd("tool_call",toolCallId="secret",kind="read",status="pending",title="private"),
                  upd("tool_call_update",toolCallId="secret",status="completed"),
                  {"jsonrpc":"2.0","id":1,"result":{"stopReason":"end_turn"}})
        c=Channel(proc);c.session="s"
        class Agent:
            async def execute(self,_):
                await c.request("session/prompt")
                return ExecuteResult(True,"ok",1)
        await self.call(Agent(),"lead","")
        rows=page(self.db,"example",0,100,True)["events"]
        self.assertNotIn("private",str(rows))
        self.assertNotIn("secret",str(rows))
        self.assertEqual([e["data"]["tool"] for e in rows if e["kind"]=="tool.updated"],[1,1])
        self.assertTrue(any(e["kind"]=="plan.updated" for e in rows))

    async def test_native(self):
        def notice(method,**p):
            return dict(method=method,params=dict(threadId="t",turnId="a",**p))
        proc=fake(dict(id=1,result={}),dict(id=2,result={"thread":{"id":"t"}}),
                  notice("item/agentMessage/delta",delta="text"),
                  notice("item/completed",item=dict(type="agentMessage",phase="commentary",text="skip",id="c")),
                  notice("item/completed",item=dict(type="agentMessage",text="final",id="b")),
                  dict(id=3,result={"turn":{"id":"a"}}),
                  notice("turn/completed",turn=dict(id="a",status="completed")))
        self.assertEqual(await CodexPeer(proc).run("D:/test","hello",None),"final")
        self.assertEqual(proc.stdin.sent[2]["params"]["sandbox"],"read-only")
        with self.assertRaises(ProtocolError):
            await CodexPeer(fake(dict(id=1,error={"code":429}))).run("D:/test","hello",None)

    async def test_cancel(self):
        class Slow:
            async def execute(self,_):
                await asyncio.sleep(30)
        task=asyncio.create_task(self.call(Slow(),"lead",""))
        await asyncio.sleep(.03)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(page(self.db,"example",0,100)["events"][-1]["data"]["status"],"cancelled")

    async def test_catalog(self):
        r=await self.client.get("/api/agents/runtime/capabilities",headers=self.headers)
        self.assertIn("codex_server",r.json()["transports"])
        self.assertNotIn("endpoint_config",r.text)
