"""Use an already connected ahu browser via the documented MCP stdio client."""
import asyncio,json,os,shutil
from pathlib import Path

class BrowserError(Exception):
    pass

class AhuClient:
    def __init__(self):
        self.seq=0
        self.proc=None
        self.path=Path(os.environ.get("MOBIRAIL_BROWSER_CLI", ""))

    async def start(self):
        node=shutil.which("node.exe" if os.name=="nt" else "node")
        if not node or not self.path.is_file():
            return False
        self.proc=await asyncio.create_subprocess_exec(node,str(self.path),"--no-bridge",
            stdin=-1,stdout=-1,stderr=-3,creationflags=0x08000000 if os.name=="nt" else 0,limit=2**21)
        data=await self.rpc("initialize",dict(protocolVersion="2025-03-26",capabilities={},clientInfo=dict(name="mobirail",version="1.0")))
        if data.get("serverInfo",{}).get("name")!="ahu-browser-tool":
            raise BrowserError("浏览器工具身份不匹配")
        await self.send(dict(jsonrpc="2.0",method="notifications/initialized"))
        info=await self.tool("browser_status")
        self.browser_id=info.get("browserId")
        if (info.get("bridge",{}).get("clientCount") or 0)>1:
            raise BrowserError("多个浏览器在线，请显式连接所需账号")
        return info.get("bridge",{}).get("connected") is True

    async def send(self,m):
        self.proc.stdin.write((json.dumps(m,ensure_ascii=False)+"\n").encode())
        await self.proc.stdin.drain()

    async def rpc(self,method,params):
        self.seq+=1
        await self.send(dict(jsonrpc="2.0",id=self.seq,method=method,params=params))
        while True:
            line=await asyncio.wait_for(self.proc.stdout.readline(),18)
            if not line:raise BrowserError("本机浏览器工具离线")
            m=json.loads(line)
            if m.get("id")==self.seq:
                if "error" in m:raise BrowserError("浏览器工具请求失败")
                return m["result"]

    async def tool(self,name,**args):
        if name not in ("browser_status","browser_tabs","browser_extract_text","browser_type","browser_click","browser_snapshot","browser_wait_for","browser_press_key"):
            raise BrowserError("不支持此操作")
        if getattr(self,"browser_id",None) and name!="browser_status":
            args["browserId"]=self.browser_id
        data=await self.rpc("tools/call",dict(name=name,arguments=args))
        if data.get("isError"):raise BrowserError("浏览器操作失败，请检查网页是否已登录")
        if data.get("structuredContent") is not None:
            return data["structuredContent"]
        if not data.get("content"):
            raise BrowserError("浏览器工具没有返回内容")
        return json.loads(data["content"][0]["text"])

    async def close(self):
        if self.proc:
            self.proc.stdin.close()
            try: await asyncio.wait_for(self.proc.wait(),2)
            except asyncio.TimeoutError:
                if self.proc.returncode is None:self.proc.kill()
                await self.proc.wait()

    async def ask(self,provider,spec,prompt,timeout):
        import time
        from app.adapters.web_playwright import trusted_target
        from app.adapters.base import invalid_reply
        started=time.monotonic()
        # Only a fresh vendor tab created for this request is eligible.
        tab=(await self.tool("browser_tabs",action="open",url=spec["url"],active=True))["tab"]["id"]
        typed=False
        success=False
        async def probe(selector):
            try:
                data=await self.tool("browser_extract_text",tabId=tab,selector=selector,maxChars=100000)
            except BrowserError:return None
            if not trusted_target(provider,data.get("url","")):
                raise BrowserError("网页跳转到登录页或非预期地址")
            if data.get("truncated"):raise BrowserError("网页返回内容被截断，已阻止交接")
            return data.get("text","").strip()
        inputs={
            "chatgpt":"form div[contenteditable=true],#prompt-textarea,main div[contenteditable=true].ProseMirror",
            "gemini":"rich-textarea [contenteditable=true],div.ql-editor[contenteditable=true]",
            "claude":"div.ProseMirror[contenteditable=true]",
            "deepseek":"textarea#chat-input,textarea[placeholder*=DeepSeek]",
            "kimi":"div[role=textbox][contenteditable=true],.chat-input-editor[contenteditable=true]"
        }
        target=inputs[provider]
        reply=",".join(spec["response_selectors"])
        if provider=="chatgpt":
            reply+=',article[data-turn="assistant"] .markdown,article[data-testid^="conversation-turn-"] .markdown'
        stop=",".join(spec["stop_selectors"])
        try:
            for attempt in range(9):
                await asyncio.sleep(1.5)
                try:
                    state=await self.tool("browser_snapshot",tabId=tab,maxNodes=150)
                except BrowserError:continue
                if not trusted_target(provider,state.get("url","")):
                    raise BrowserError("网站跳转或要求登录")
                controls={str(n.get("name") or "").strip().lower() for n in state.get("nodes",[])}
                if any(s.startswith(("gemini 目前不","gemini isn’t currently","gemini is not currently")) for s in controls):
                    raise BrowserError("Gemini 当前不可用，请检查服务地区与账号")
                if state.get("title","").lower().startswith(("请稍候","just a moment","error:")) or any("人机验证" in s or "安全验证" in s for s in controls):
                    raise BrowserError("网站要求验证或拒绝访问，请在浏览器确认")
                if controls.intersection(("登录","立即登录","sign in","log in","登录/注册","登录或注册")):
                    raise BrowserError("当前浏览器未登录该网站")
                if await probe(target)=="":
                    break
            else:raise BrowserError("未找到空白输入框，未覆盖草稿")
            if await probe(reply) is not None:
                raise BrowserError("页面已有回复，拒绝复用旧对话")
            if await probe(target)!="":
                raise BrowserError("输入框已变化，取消发送")
            typed=True
            await self.tool("browser_type",tabId=tab,selector=target,text=prompt,clear=False,submit=False)
            await asyncio.sleep(.8)
            value=await probe(target)
            if not value or " ".join(value.split())!=" ".join(prompt.split()):
                raise BrowserError("网页未完整接收输入，未发送")
            send=",".join(sel for sel in spec["send_selectors"] if "type=" not in sel)
            if await probe(send) is not None:
                await self.tool("browser_click",tabId=tab,selector=send)
            else:
                await self.tool("browser_press_key",tabId=tab,key="Enter")
            last=None
            stable=0
            while time.monotonic()-started<timeout:
                await asyncio.sleep(1)
                text=await probe(reply)
                if not text or text==prompt or await probe(stop) is not None:
                    stable=0
                    continue
                stable=stable+1 if last==text else 0
                last=text
                if stable>=4:
                    if invalid_reply(text): raise BrowserError("网页仅返回了错误信息")
                    success=True
                    return text
            raise BrowserError("未收到稳定的新回复，未重发")
        finally:
            if success or not typed:
                try:await self.tool("browser_tabs",action="close",tabId=tab)
                except Exception:pass
