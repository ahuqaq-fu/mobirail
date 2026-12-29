"""Opt-in native Codex transport. Each workflow attempt owns its own stdio peer."""
import asyncio
from collections import deque
import json
from app.adapters.acp import AcpAdapter, ProtocolError
from app.adapters.base import clean_output
from app.timeline import emit
from app.process_supervisor import STREAM_LIMIT


class CodexPeer:
    def __init__(self,proc):
        self.proc = proc
        self.thread = self.turn = None
        self.seq = self.size = 0
        self.answers = {}
        self.early = deque()
        self.denied = False

    async def send(self,**data):
        self.proc.stdin.write((json.dumps(data,ensure_ascii=False)+"\n").encode())
        await self.proc.stdin.drain()

    async def receive(self):
        while True:
            line = await self.proc.stdout.readline()
            if not line:
                raise ProtocolError("Codex 服务提前退出")
            m = json.loads(line)
            if "method" in m and "id" in m:
                self.denied = True
                emit("permission.denied")
                await self.send(id=m["id"],error={"code":-32601,"message":"Client permission unavailable"})
                continue
            return m

    async def call(self,method,params):
        self.seq += 1
        await self.send(id=self.seq,method=method,params=params)
        while True:
            m = await self.receive()
            if m.get("id") == self.seq:
                if "error" in m:
                    self.fail(m["error"])
                return m["result"]
            if method == "turn/start" and m.get("method"):
                if len(self.early)>=256 or len(json.dumps(m))>65536:
                    raise ProtocolError("Codex 启动消息过多或过长")
                self.early.append(m)
            if m.get("method") == "turn/started" and m["params"].get("threadId")==self.thread:
                self.turn = m["params"]["turn"]["id"]

    @staticmethod
    def fail(error):
        hint = str(error).lower()
        if any(k in hint for k in ("usage_limit","usagelimit","insufficient_quota","quota exceeded","quota exhausted")):
            raise ProtocolError("额度耗尽")
        if any(k in hint for k in ("429","rate limit")):
            raise ProtocolError("429 · Codex 额度或速率受限")
        if "auth" in hint or "401" in hint:
            raise ProtocolError("请先完成 Codex 登录")
        raise ProtocolError("Codex 未完成本轮任务")

    async def run(self,cwd,prompt,model,*,sandbox_mode="read-only"):
        await self.call("initialize",{"clientInfo":{"name":"mobirail","title":"MobiRail","version":"1.0"}})
        await self.send(method="initialized")
        if prompt is None:
            return "Codex App Server 握手成功（未调用模型）"
        params = dict(cwd=cwd,approvalPolicy="never",sandbox=sandbox_mode,ephemeral=True)
        if model:
            params["model"] = model
        self.thread = (await self.call("thread/start",params))["thread"]["id"]
        emit("session.ready",protocol="codex")
        result = await self.call("turn/start",dict(threadId=self.thread,input=[{"type":"text","text":prompt,"text_elements":[]}]))
        self.turn = result["turn"]["id"]
        while True:
            msg = self.early.popleft() if self.early else await self.receive()
            method, p = msg.get("method"),msg.get("params") or {}
            if p.get("threadId") != self.thread:
                continue
            if method == "turn/completed":
                turn = p["turn"]
                if turn.get("id") != self.turn:
                    continue
                if self.denied:
                    raise ProtocolError("Codex 请求额外权限，已拒绝")
                if turn.get("status") != "completed":
                    self.fail(turn.get("error"))
                answer = clean_output("\n".join(self.answers.values()),max_len=None)
                if not answer:
                    raise ProtocolError("Codex 未返回最终正文")
                return answer
            if p.get("turnId") != self.turn:
                continue
            if method == "item/agentMessage/delta":
                text = p.get("delta","")
                self.size += len(text.encode("utf-8"))
                if self.size > STREAM_LIMIT:
                    raise ProtocolError("Codex 输出过长")
                emit("output.progress",delta=text)
            elif method == "turn/plan/updated":
                steps = p.get("plan") or []
                emit("plan.updated",total=len(steps),completed=sum(x.get("status")=="completed" for x in steps))
            elif method in ("item/started","item/completed"):
                item = p["item"]
                typ = item.get("type")
                if typ == "agentMessage" and method == "item/completed" and item.get("phase") != "commentary":
                    self.answers[item["id"]] = item["text"]
                    if sum(map(len,self.answers.values()))>4000000:
                        raise ProtocolError("Codex 输出过长")
                if typ in ("commandExecution","fileChange","mcpToolCall","webSearch","dynamicToolCall","collabAgentToolCall"):
                    state = item.get("status")
                    emit("tool.updated",tool=item.get("id"),category=typ,
                         status=state if state in ("failed","declined","inProgress","completed") else method.split("/")[1])


class CodexAdapter(AcpAdapter):
    protocol = "Codex"
    async def exchange(self,prompt):
        path = self._resolve_command_path()
        if path.stem.lower() != "codex" or self.endpoint_config.get("args"):
            raise ProtocolError("原生通道请指定 codex，启动参数留空")
        cwd = str(self._resolve_safe_cwd())
        sandbox_mode = (
            "workspace-write"
            if self.endpoint_config.get("sandbox_isolated") is True
            and self.endpoint_config.get("sandbox_write") is True
            else "read-only"
        )
        proc = await self._open_peer(path, ["app-server","--listen","stdio://"], cwd)
        peer = CodexPeer(proc)
        try:
            return await peer.run(cwd,prompt,self.endpoint_config.get("model_name"),sandbox_mode=sandbox_mode)
        except asyncio.CancelledError:
            if peer.turn and proc.returncode is None:
                try:
                    await asyncio.wait_for(peer.send(id=999,method="turn/interrupt",
                        params=dict(threadId=peer.thread,turnId=peer.turn)),.05)
                except (OSError,TimeoutError):
                    pass
            raise
        finally:
            await self._close_peer(proc, 1)
