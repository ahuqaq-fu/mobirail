"""Phase 7: 可撤销本地租约浏览器协同层（支持多标签页真并发、流式吐字、语义自愈与人工接管闸门）。

严格遵守合规与防冲突红线：
1. 100% 向下兼容既有 /browser-link 单租约协议；
2. 支持多标签页按 provider 并发注册与互斥调度（零串线）；
3. 遇登录过期或人机验证绝不做任何自动绕过，立刻进入 awaiting_human 挂起交由人工确认；
4. 请求一旦提交至网页标签页，若遇断连或超时返回 not_submitted=False，严禁自动或跨通道重发。
"""

from __future__ import annotations

import asyncio
import secrets
import time
from collections import deque
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse

from app.adapters.base import ExecuteResult, clean_output, invalid_reply
from app.timeline import emit as timeline_emit
from app.web_semantics import SUPPORTED_WEB_PROVIDERS, WebSemanticsCache

router = APIRouter()


class BrowserLink:
    """多标签页可撤销本地租约注册表与并发派发器。"""

    def __init__(self, semantics_cache: WebSemanticsCache | None = None) -> None:
        self.client: str | None = None
        self.until: float = 0.0
        self.jobs: dict[str, dict[str, Any]] = {}
        self.pending: deque[str] = deque()
        self.bound: bool = False
        # 多标签页并发租约池：lease_token -> {provider, origin, state, until, job_id}
        self.leases: dict[str, dict[str, Any]] = {}
        self.semantics = semantics_cache or WebSemanticsCache()

    def _prune_expired_leases(self) -> None:
        now = time.monotonic()
        expired = [tok for tok, info in self.leases.items() if info["until"] <= now]
        for tok in expired:
            info = self.leases.pop(tok, None)
            if info and info.get("job_id"):
                job = self.jobs.get(info["job_id"])
                if job and not job["future"].done():
                    job["future"].set_result({"error": "disconnected", "submitted": job.get("submitted", False)})

    @property
    def online(self) -> bool:
        self._prune_expired_leases()
        if self.client and self.until > time.monotonic():
            return True
        return bool(self.leases)

    def connect(self, *, provider: str = "*", origin: str = "") -> str:
        """建立本地可撤销租约；支持老式单全局连接（provider='*'）与多标签页分站并发连接。"""
        self._prune_expired_leases()
        prov = str(provider or "*").strip().lower()
        if prov == "*":
            if (self.client and self.until > time.monotonic()) or any(
                v["provider"] == "*" for v in self.leases.values()
            ):
                raise HTTPException(409, "另一个浏览器已连接或任务尚未结束")
            tok = secrets.token_urlsafe(32)
            self.client = tok
            self.until = time.monotonic() + 95
            self.bound = True
            self.leases[tok] = {
                "provider": "*",
                "origin": origin,
                "state": "idle",
                "until": self.until,
                "job_id": None,
            }
            return tok

        tok = secrets.token_urlsafe(32)
        exp = time.monotonic() + 95
        self.bound = True
        self.leases[tok] = {
            "provider": prov,
            "origin": origin,
            "state": "idle",
            "until": exp,
            "job_id": None,
        }
        return tok

    def check(self, token: str | None) -> dict[str, Any]:
        self._prune_expired_leases()
        if not isinstance(token, str) or not token.isascii():
            raise HTTPException(403, "连接已失效")
        matched_tok: str | None = None
        for existing in list(self.leases.keys()):
            if secrets.compare_digest(existing, token):
                matched_tok = existing
                break
        if matched_tok is None:
            raise HTTPException(403, "连接已失效")
        info = self.leases[matched_tok]
        info["until"] = time.monotonic() + 95
        if self.client and secrets.compare_digest(self.client, matched_tok):
            self.until = info["until"]
        return info

    def disconnect(self, token: str | None = None) -> None:
        if token is None:
            self.bound = False
            self.client = None
            self.leases.clear()
            for job in self.jobs.values():
                if not job["future"].done():
                    job["future"].set_result({"error": "disconnected", "submitted": job.get("submitted", False)})
            self.pending.clear()
            return

        info = self.leases.pop(token, None)
        if self.client and secrets.compare_digest(self.client, token):
            self.client = None
            self.until = 0.0
        if info and info.get("job_id"):
            job = self.jobs.get(info["job_id"])
            if job and not job["future"].done():
                job["future"].set_result({"error": "disconnected", "submitted": job.get("submitted", False)})
        if not self.leases:
            self.bound = False

    def poll_for_lease(self, token: str) -> dict[str, Any]:
        """仅领取与当前标签页租约匹配的待执行任务，严格保证单标签页互斥零串线。"""
        info = self.check(token)
        if info["state"] != "idle":
            return {}
        lease_prov = info["provider"]
        for _ in range(len(self.pending)):
            key = self.pending.popleft()
            job = self.jobs.get(key)
            if not job or job["future"].done():
                continue
            if lease_prov == "*" or lease_prov == str(job["provider"]).lower():
                info["state"] = "busy"
                info["job_id"] = key
                job["lease"] = token
                job["submitted"] = True
                return {
                    "id": key,
                    "provider": job["provider"],
                    "prompt": job["prompt"],
                    "ttl": max(1000, int((job["deadline"] - time.monotonic()) * 1000)),
                    "semantics": self.semantics.get_rules(job["provider"]),
                }
            # 不属于该标签页站点的任务放回队尾等待匹配租约领取
            self.pending.append(key)
        return {}

    def push_chunk(self, token: str, job_id: str, delta: str) -> None:
        self.check(token)
        job = self.jobs.get(job_id)
        if not job or not isinstance(delta, str) or not delta:
            return
        job["chunks"].append(delta)
        timeline_emit("output.progress", delta=delta)

    def enter_human_gate(self, token: str, job_id: str, reason: str = "login") -> None:
        """遇登录或人机验证：绝不自动绕过，立刻挂起并通知人工接管。"""
        info = self.check(token)
        info["state"] = "awaiting_human"
        job = self.jobs.get(job_id)
        if job:
            job["state"] = "awaiting_human"
            job["human_reason"] = reason
            timeline_emit("tool.updated", tool="browser_human_gate", category="human_gate", status="awaiting_human")

    def resume_from_human_gate(self, token: str, job_id: str) -> None:
        info = self.check(token)
        info["state"] = "busy"
        job = self.jobs.get(job_id)
        if job:
            job["state"] = "running"
            job["deadline"] = max(job["deadline"], time.monotonic() + 60.0)
            timeline_emit("tool.updated", tool="browser_human_gate", category="human_gate", status="resumed")

    def complete_job(self, token: str, job_id: str, *, text: Any = "", error: str | None = None) -> None:
        info = self.check(token)
        info["state"] = "idle"
        info["job_id"] = None
        job = self.jobs.get(job_id)
        if job and not job["future"].done():
            msg = text if isinstance(text, str) and len(text) <= 2_000_000 else ""
            if not msg and job["chunks"] and not error:
                msg = "".join(job["chunks"])
            job["future"].set_result({"text": msg, "error": error, "submitted": job.get("submitted", True)})

    def list_leases(self) -> list[dict[str, Any]]:
        self._prune_expired_leases()
        return [
            {
                "provider": v["provider"],
                "origin": v["origin"],
                "state": v["state"],
                "busy": v["state"] != "idle",
            }
            for v in self.leases.values()
        ]

    async def execute(self, provider: str, prompt: str, timeout: float) -> ExecuteResult:
        start = time.monotonic()
        prov = str(provider or "").strip().lower()
        if not self.online:
            return ExecuteResult(
                False,
                "",
                1,
                error_message="已绑定的浏览器离线，请重新连接，未自动更换账号",
                not_submitted=True,
            )
        # 检查是否存在匹配该站点的在线租约
        has_match = any(v["provider"] in ("*", prov) for v in self.leases.values())
        if not has_match:
            return ExecuteResult(
                False,
                "",
                1,
                error_message=f"当前未授权 {prov} 对应标签页，未提交请求",
                not_submitted=True,
            )

        key = secrets.token_hex(16)
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self.jobs[key] = {
            "provider": prov,
            "prompt": prompt,
            "future": future,
            "deadline": start + timeout,
            "submitted": False,
            "state": "queued",
            "chunks": [],
            "lease": None,
        }
        self.pending.append(key)
        try:
            data = await asyncio.wait_for(future, timeout)
            ms = int((time.monotonic() - start) * 1000)
            reply = clean_output(data.get("text") or "", None)
            err = data.get("error")
            submitted = bool(data.get("submitted", True))
            if err or not reply or invalid_reply(reply) or reply == prompt:
                msg = {
                    "login": "请在当前浏览器完成网页登录或人机验证",
                    "layout": "网站页面不匹配，未找到输入框或发送按钮",
                    "disconnected": "浏览器已断开，提交状态不明，已停止自动重发",
                    "timeout": "没有收到稳定的新回复，提交状态不明，已停止自动重发",
                    "navigation": "浏览器跳转到其他网站，已停止",
                }.get(err, "没有可信的新回复，已阻止交接")
                # 严格防重放红线：已提交后发生的断连/超时一律 not_submitted=False，禁止自动重发
                not_sub = (not submitted) or err in ("layout",)
                return ExecuteResult(
                    False,
                    "",
                    ms,
                    error_message=msg,
                    is_timeout=(err == "timeout"),
                    not_submitted=not_sub,
                )
            return ExecuteResult(True, reply, ms)
        except asyncio.TimeoutError:
            job = self.jobs.get(key) or {}
            submitted = bool(job.get("submitted"))
            return ExecuteResult(
                False,
                "",
                int((time.monotonic() - start) * 1000),
                error_message="浏览器超时，未确认收到回复",
                is_timeout=True,
                not_submitted=not submitted,
            )
        finally:
            job = self.jobs.pop(key, None)
            if job and job.get("lease") and job["lease"] in self.leases:
                linfo = self.leases[job["lease"]]
                if linfo.get("job_id") == key:
                    linfo["state"] = "idle"
                    linfo["job_id"] = None
            if key in self.pending:
                self.pending.remove(key)


link = BrowserLink()
_link_key = secrets.token_urlsafe(32)
HTML = """<!doctype html><meta charset="utf-8"><title>MobiRail 浏览器连接</title>
<style>body{font:16px/1.8 "Microsoft YaHei UI";background:#f2f5fa;color:#182336}main{max-width:620px;margin:10vh auto;padding:35px;border-radius:20px;background:white}button{font:inherit;padding:8px 20px;border:0;border-radius:10px;background:#175cc6;color:white}#off{background:#485568}small{color:#536888}p{overflow-wrap:anywhere}</style>
<main><h2>让 MobiRail 使用这个浏览器</h2>
<p>连接后，来自本机 MobiRail 的网页任务会在此浏览器配置中运行，使用当前登录的账号。实测支持 Gemini、DeepSeek、Claude、ChatGPT 和 Kimi（支持多标签页并发与实时吐字）。</p>
<p>保留此页即可保持连接。断开后将恢复免插件系统浏览器模式。如遇登录或人机验证，系统将暂停并请你亲自操作，绝不做任何绕过。</p>
<button id="on" disabled>连接这个浏览器</button> <button id="off" hidden>断开连接</button>
<p id="status">尚未检测到扩展，请先加载 MobiRail 浏览器扩展并刷新本页。</p>
<small>不读取或转移密码、Cookie。任务文本将发送给所选网站，可能使用该网站的账号额度。</small></main>"""


@router.get("/browser-link")
async def web_link() -> HTMLResponse:
    return HTMLResponse(
        HTML.replace("<main>", f'<main data-link="{_link_key}">'),
        headers={
            "Cache-Control": "no-store",
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'",
        },
    )


@router.get("/api/browser-link/status")
async def browser_link_status() -> dict[str, Any]:
    return {
        "online": link.online,
        "leases": link.list_leases(),
        "supported_providers": SUPPORTED_WEB_PROVIDERS,
    }


@router.post("/browser-link/{op}")
async def bridge(op: str, request: Request) -> dict[str, Any]:
    if not secrets.compare_digest(request.headers.get("x-mobirail-link", ""), _link_key):
        raise HTTPException(403)
    data = await request.json()
    if op == "connect":
        tok = link.connect(
            provider=str(data.get("provider") or "*"),
            origin=str(data.get("origin") or ""),
        )
        return {"lease": tok, "supported_providers": list(SUPPORTED_WEB_PROVIDERS.keys())}

    tok = data.get("lease")
    link.check(tok)
    if op == "off":
        link.disconnect(tok if data.get("scope") == "tab" else None)
        return {}
    if op == "poll":
        return link.poll_for_lease(tok)
    if op == "chunk":
        link.push_chunk(tok, str(data.get("id") or ""), str(data.get("delta") or ""))
        return {}
    if op == "human_gate":
        link.enter_human_gate(tok, str(data.get("id") or ""), str(data.get("reason") or "login"))
        return {}
    if op == "human_resumed":
        link.resume_from_human_gate(tok, str(data.get("id") or ""))
        return {}
    if op == "semantics":
        return {"rules": link.semantics.get_rules(str(data.get("provider") or ""))}
    if op == "heal":
        rules = link.semantics.heal_from_a11y_snapshot(
            str(data.get("provider") or ""),
            data.get("nodes") if isinstance(data.get("nodes"), list) else [],
        )
        return {"rules": rules}
    if op == "answer":
        link.complete_job(tok, str(data.get("id") or ""), text=data.get("text"), error=data.get("error"))
        return {}
    raise HTTPException(404)
