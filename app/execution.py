"""Per-call state and persistent authorization gate, independent of workflow routing."""
import asyncio
import re
from enum import Enum
from pathlib import PureWindowsPath
from app.adapters.base import ExecuteResult


class State(str, Enum):
    READY = "ready"
    RUNNING = "running"
    WAIT = "backoff"
    AUTH = "awaiting_authorization"
    CRASH = "crashed"
    TIMEOUT = "network_timeout"
    QUOTA = "quota_exhausted"
    BUSY = "rate_limited"
    NETWORK = "temporary_network"
    FAILED = "failed"
    DONE = "completed"


def classify(r):
    if r.ok:
        return State.DONE
    s = r.error_message.lower()
    if r.status_code == 401 or re.search(r"authentication required|unauthenticated|invalid[_ ]api[_ ]key|not (?:logged|signed) in|not logged into|please (?:use /login|sign in|log in)|token expired|invalid_grant|需要单独登录|请先.{0,16}登录|未登录|要求登录|接入账号」完成登录|登录失效|登录已过期|认证失效|人机验证|captcha|正在验证浏览器|在浏览器完成验证|缺少官方 api key", s):
        return State.AUTH
    if r.status_code == 402 or re.search(r"insufficient[_ ]quota|quota (?:exceeded|exhausted)|insufficient balance|余额不足|额度耗尽|配额耗尽|欠费", s):
        return State.QUOTA
    if r.status_code == 403:
        return State.FAILED
    if r.failure_kind == "crashed" or re.search(r"segmentation fault|access violation|程序崩溃|进程提前退出|进程异常退出", s):
        return State.CRASH
    if r.is_timeout or r.status_code in (408, 504):
        return State.TIMEOUT
    if r.status_code == 429 or r.is_rate_limit:
        return State.BUSY
    if r.status_code in (502, 503) or r.failure_kind == "temporary_network":
        return State.NETWORK
    return State.FAILED


def interactive(agent):
    cfg = agent.get("endpoint_config") or {}
    return agent.get("adapter_type") == "cli_mcp" and PureWindowsPath(
        str(cfg.get("command_path", "")).strip().strip(chr(34)).strip(chr(39))).stem.lower() in {"agy", "antigravity", "gemini", "workbuddy"}


def key(agent):
    return "runtime.auth." + agent["agent_id"]


def login(db, agent):
    return db.get_setting(key(agent), "unknown") if hasattr(db, "get_setting") else "unknown"


def record(db, agent, value):
    if hasattr(db, "set_setting"):
        db.set_setting(key(agent), value)


class Execution:
    def __init__(self, db, agent):
        self.db, self.agent = db, agent
        self.state = State.READY
        self.attempts = 0

    async def run(self, adapter, *args, notify=None):
        if self.state != State.READY:
            raise RuntimeError("执行实例不可复用")
        status = login(self.db, self.agent)
        if status == "required" or (getattr(adapter, "may_open_login", False)
                                    and interactive(self.agent) and status != "verified"):
            self.state = State.AUTH
            return ExecuteResult(False, "", 0, error_message="请前往设置中的模型与执行器，完成授权验证后手动继续",
                                 not_submitted=True, failure_kind=self.state.value)
        if self.agent.get("adapter_type") == "web_playwright":
            adapter.background_only = True
        while True:
            if self.attempts and login(self.db, self.agent) == "required":
                self.state = State.AUTH
                return ExecuteResult(False, "", 0, error_message="认证失效，请主动授权", not_submitted=True,
                                     failure_kind=self.state.value)
            self.state = State.RUNNING
            self.attempts += 1
            try:
                r = await adapter.execute(*args)
            except TimeoutError:
                r = ExecuteResult(False, "", 0, error_message="响应超时", is_timeout=True)
            except ChildProcessError:
                r = ExecuteResult(False, "", 0, failure_kind="crashed")
            self.state = classify(r)
            r.failure_kind = "" if r.ok else self.state.value
            r.retryable = False
            r.is_rate_limit = self.state == State.BUSY
            if self.state == State.AUTH:
                record(self.db, self.agent, "required")
                r.error_message = "需要验证，请前往设置中的模型与执行器，完成授权后手动继续"
            elif self.state == State.QUOTA:
                r.error_message = "额度耗尽，请检查账户额度"
            elif self.state == State.CRASH:
                r.error_message = "模型程序异常退出，请检查程序状态"
            elif self.state == State.BUSY:
                r.error_message = "请求过于频繁，请稍后再试"
                # The router may select a different executor after an explicit rejection.
                r.retryable = r.status_code == 429 or r.not_submitted
            elif self.state in (State.TIMEOUT, State.NETWORK) and r.not_submitted and self.attempts < 3:
                self.state = State.WAIT
                if notify:
                    notify("call.retry", reason=r.failure_kind, attempt=self.attempts + 1)
                await asyncio.sleep(0.5 * 2 ** (self.attempts - 1))
                continue
            return r
