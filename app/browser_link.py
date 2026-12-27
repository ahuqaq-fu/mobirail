"""Opt-in browser connection. A tab grants a revocable, process-local lease."""
import asyncio
import secrets
import time
from collections import deque
from fastapi import APIRouter, HTTPException, Request, Depends
from fastapi.responses import HTMLResponse

from app.adapters.base import ExecuteResult,invalid_reply,clean_output

router=APIRouter()

class BrowserLink:
    def __init__(self):
        self.client=None
        self.until=0
        self.jobs={}
        self.pending=deque()
        self.bound=False

    @property
    def online(self):
        return self.client and self.until>time.monotonic()

    def connect(self):
        if self.online or self.jobs:
            raise HTTPException(409,"另一个浏览器已连接或任务尚未结束")
        self.client=secrets.token_urlsafe(32)
        self.until=time.monotonic()+95
        self.bound=True
        return self.client

    def check(self,token):
        if not self.online or not isinstance(token,str) or not token.isascii() or not secrets.compare_digest(self.client,token):
            raise HTTPException(403,"连接已失效")
        self.until=time.monotonic()+95

    def disconnect(self):
        self.bound=False
        self.client=None
        for job in self.jobs.values():
            if not job["future"].done():
                job["future"].set_result({"error":"disconnected"})
        self.pending.clear()

    async def execute(self,provider,prompt,timeout):
        start=time.monotonic()
        if not self.online:
            return ExecuteResult(False,"",1,error_message="已绑定的浏览器离线，请重新连接，未自动更换账号")
        key=secrets.token_hex(16)
        future=asyncio.get_running_loop().create_future()
        self.jobs[key]=dict(provider=provider,prompt=prompt,future=future,deadline=start+timeout)
        self.pending.append(key)
        try:
            data=await asyncio.wait_for(future,timeout)
            ms=int((time.monotonic()-start)*1000)
            reply=clean_output(data.get("text") or "",None)
            err=data.get("error")
            if err or not reply or invalid_reply(reply) or reply==prompt:
                msg={"login":"请在当前浏览器完成网页登录或人机验证","layout":"网站页面不匹配，未找到输入框或发送按钮",
                     "disconnected":"浏览器已断开","timeout":"没有收到稳定的新回复","navigation":"浏览器跳转到其他网站，已停止"}.get(err,"没有可信的新回复，已阻止交接")
                return ExecuteResult(False,"",ms,error_message=msg)
            return ExecuteResult(True,reply,ms)
        except asyncio.TimeoutError:
            return ExecuteResult(False,"",int((time.monotonic()-start)*1000),error_message="浏览器超时，未确认收到回复",is_timeout=True)
        finally:
            self.jobs.pop(key,None)
            if key in self.pending:self.pending.remove(key)

link=BrowserLink()
_link_key=secrets.token_urlsafe(32)
HTML="""<!doctype html><meta charset="utf-8"><title>MobiRail 浏览器连接</title>
<style>body{font:16px/1.8 "Microsoft YaHei UI";background:#f2f5fa;color:#182336}main{max-width:620px;margin:10vh auto;padding:35px;border-radius:20px;background:white}button{font:inherit;padding:8px 20px;border:0;border-radius:10px;background:#175cc6;color:white}#off{background:#485568}small{color:#536888}p{overflow-wrap:anywhere}</style>
<main><h2>让 MobiRail 使用这个浏览器</h2>
<p>连接后，来自本机 MobiRail 的网页任务会在此浏览器配置中打开新标签，使用当前登录的账号。仅支持 Gemini、DeepSeek、Claude、ChatGPT 和 Kimi。</p>
<p>保留此页即可保持连接。断开后将恢复独立浏览器模式。关闭此页导致意外掉线时，当前进程暂停网页任务，避免换错账号。</p>
<button id="on" disabled>连接这个浏览器</button> <button id="off" hidden>断开连接</button>
<p id="status">尚未检测到扩展，请先加载 MobiRail 浏览器扩展并刷新本页。</p>
<small>不读取或转移密码、Cookie。任务文本将发送给所选网站，可能使用该网站的账号额度。</small></main>"""

@router.get("/browser-link")
async def web_link():
    return HTMLResponse(HTML.replace("<main>",f'<main data-link="{_link_key}">'),headers={"Cache-Control":"no-store","Content-Security-Policy":"default-src 'none'; style-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'"})

@router.post("/browser-link/{op}")
async def bridge(op:str,request:Request):
    if not secrets.compare_digest(request.headers.get("x-mobirail-link",""),_link_key):
        raise HTTPException(403)
    data=await request.json()
    if op=="connect":return {"lease":link.connect()}
    link.check(data.get("lease"))
    if op=="off":
        link.disconnect()
        return {}
    if op=="poll":
        while link.pending:
            key=link.pending.popleft()
            job=link.jobs.get(key)
            if not job:continue
            return dict(id=key,provider=job["provider"],prompt=job["prompt"],ttl=int((job["deadline"]-time.monotonic())*1000))
        return {}
    if op=="answer":
        job=link.jobs.get(data.get("id"))
        if job and not job["future"].done():
            msg=data.get("text")
            if not isinstance(msg,str) or len(msg)>2000000:
                msg=""
            job["future"].set_result({"text":msg,"error":data.get("error")})
        return {}
    raise HTTPException(404)

