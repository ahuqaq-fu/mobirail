"""Opt-in ACP v1 transport. One isolated process/session per scheduler step."""
import asyncio
from app.timeline import emit
import json
import os
import time
from app.adapters.base import ExecuteResult, TestResult, clean_output
from app.adapters.cli_mcp import CliMcpAdapter, _kill_process_tree, _WIN_NO_WINDOW_FLAGS


class ProtocolError(Exception):
    pass


class Channel:
    def __init__(self, proc):
        self.proc = proc
        self.seq = 0
        self.session = None
        self.parts = []
        self.size = 0
        self.denied = False

    async def send(self, **msg):
        self.proc.stdin.write((json.dumps(dict(jsonrpc="2.0", **msg), ensure_ascii=False)+"\n").encode())
        await self.proc.stdin.drain()

    async def request(self, method, **params):
        self.seq += 1
        await self.send(id=self.seq, method=method, params=params)
        while True:
            line = await self.proc.stdout.readline()
            if not line:
                raise ProtocolError("ACP 进程提前退出，请确认启动参数和登录状态")
            if not line.strip():
                continue
            m = json.loads(line)
            if not isinstance(m, dict) or m.get("jsonrpc") != "2.0":
                raise ProtocolError("未收到有效的 ACP 消息")
            kind = m.get("method")
            if kind:
                if "id" in m:
                    if kind == "session/request_permission":
                        self.denied = True
                        emit("permission.denied")
                        await self.send(id=m["id"], result={"outcome":{"outcome":"cancelled"}})
                    else:
                        await self.send(id=m["id"], error={"code":-32601,"message":"Unsupported client method"})
                    continue
                p = m.get("params") or {}
                if method != "session/prompt" or kind != "session/update" or p.get("sessionId") != self.session:
                    continue
                update = p.get("update") or {}
                event = update.get("sessionUpdate")
                if event == "plan":
                    steps = update.get("entries") or []
                    emit("plan.updated",total=len(steps),completed=sum(x.get("status")=="completed" for x in steps))
                elif event in ("tool_call","tool_call_update"):
                    category = update.get("kind")
                    status = update.get("status")
                    emit("tool.updated",tool=update.get("toolCallId"),
                         category=category if category in ("read","edit","delete","move","search","execute","fetch") else "other",
                         status=status if status in ("pending","in_progress","completed","failed") else "updated")
                block = update.get("content") or {}
                if update.get("sessionUpdate") == "agent_message_chunk" and block.get("type") == "text":
                    text = block["text"]
                    self.size += len(text)
                    if self.size > 4000000:
                        raise ProtocolError("ACP 回复超过 400 万字符，请拆分任务")
                    if text:
                        self.parts.append(text)
                        emit("output.progress",delta=text)
                continue
            if m.get("id") != self.seq:
                continue
            if "error" in m:
                error = m["error"]
                hint = str(error.get("message","")).lower()
                if str(error.get("code")) == "429" or any(x in hint for x in ("rate limit","quota","resource_exhausted","429")):
                    raise ProtocolError("429 · 智能体额度或请求频率受限")
                if error.get("code") == -32000 or any(x in hint for x in ("auth","login","sign in")):
                    raise ProtocolError("请先在本机登录对应智能体")
                raise ProtocolError(f"ACP {method} 失败，错误码 {error.get('code')}")
            if not isinstance(m.get("result"),dict):
                raise ProtocolError("ACP 响应缺少结果")
            return m["result"]


class AcpAdapter(CliMcpAdapter):
    protocol = "ACP"
    async def exchange(self, prompt):
        path = self._resolve_command_path()
        args = list(self.endpoint_config.get("args") or [])
        if any("{prompt}" in x or "{system_prompt}" in x for x in args):
            raise ProtocolError("ACP 启动参数不能包含提示词占位符")
        if path.stem.lower() == "agy" and not args:
            args = ["acp"]
        cwd = self._resolve_safe_cwd()
        proc = await self._open_peer(path,args,cwd)
        wire = Channel(proc)
        try:
            hello = await wire.request("initialize", protocolVersion=1, clientCapabilities={},
                                       clientInfo={"name":"mobirail","version":"1.0"})
            if hello.get("protocolVersion") != 1:
                raise ProtocolError("该执行器未协商到 ACP v1")
            if prompt is None:
                return "ACP v1 握手成功（未调用模型）"
            session = await wire.request("session/new", cwd=str(cwd), mcpServers=[])
            wire.session = session.get("sessionId")
            if not isinstance(wire.session,str) or not wire.session:
                raise ProtocolError("ACP 未返回会话编号")
            emit("session.ready",protocol="acp")
            result = await wire.request("session/prompt", sessionId=wire.session,
                                        prompt=[{"type":"text","text":prompt}])
            if wire.denied:
                raise ProtocolError("执行器请求额外权限，已拒绝。请在原工具中审核")
            if result.get("stopReason") != "end_turn":
                raise ProtocolError("智能体中断或输出未完成，未交给下一岗位")
            answer = clean_output("".join(wire.parts), max_len=None)
            if not answer:
                raise ProtocolError("智能体没有返回正文")
            return answer
        except asyncio.CancelledError:
            if wire.session and proc.returncode is None:
                try:
                    await asyncio.wait_for(wire.send(method="session/cancel",params={"sessionId":wire.session}),.4)
                except Exception:
                    pass
            raise
        finally:
            await self._close_peer(proc, .5)

    async def _open_peer(self, path, args, cwd):
        argv = self._build_exec_argv(path,args)
        return await asyncio.create_subprocess_exec(
            *argv, cwd=cwd, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, limit=4*1024*1024,
            creationflags=_WIN_NO_WINDOW_FLAGS if os.name=="nt" else 0)

    @staticmethod
    async def _close_peer(proc, grace):
        proc.stdin.close()
        try:
            await asyncio.wait_for(proc.wait(),grace)
        except asyncio.TimeoutError:
            if proc.returncode is None:
                await asyncio.to_thread(_kill_process_tree,proc)
            if proc.returncode is None:
                proc.kill()
            await asyncio.wait_for(proc.wait(),3)

    async def _run(self, prompt):
        start = time.monotonic()
        error, output, timeout = "", "", False
        try:
            output = await asyncio.wait_for(self.exchange(prompt),self.timeout_sec)
        except asyncio.TimeoutError:
            error, timeout = f"{self.protocol} 调用超时", True
        except (ProtocolError, FileNotFoundError, PermissionError) as e:
            error = str(e)[:240]
        except Exception as e:
            error = f"{self.protocol} 通信失败（{type(e).__name__}），请检查命令与协议"
        limited = error.startswith("429")
        return ExecuteResult(ok=not error, output=output, error_message=error,
            latency_ms=max(1,int((time.monotonic()-start)*1000)), is_timeout=timeout,
            is_rate_limit=limited, retryable=timeout or limited, is_plain_text_tool=True)

    async def test_connection(self):
        result = await self._run(None)
        return TestResult(result.ok,result.latency_ms,result.output or result.error_message)

    async def execute(self, system_prompt, user_prompt):
        return await self._run("\n\n".join(x.strip() for x in (system_prompt,user_prompt) if x.strip()))

