"""Playwright 持久化浏览器上下文网页端 AI 适配器（支持 Gemini / DeepSeek / Claude / ChatGPT / Kimi）。"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import logging
import os
import re
from urllib.parse import urlparse
import time
import weakref
import subprocess
from pathlib import Path
from typing import Any

from app.adapters.base import BaseAdapter, ExecuteResult, TestResult, clean_output
from app.config import DATA_DIR

logger = logging.getLogger(__name__)

_SELECTOR_OVERRIDE_LIST_KEYS: tuple[str, ...] = (
    "input_selectors",
    "send_selectors",
    "stop_selectors",
    "response_selectors",
)


def load_selector_overrides(data_dir: Path | None = None) -> dict[str, dict[str, Any]]:
    """
    从受控数据目录读取可选的 web_selectors.json 热覆盖配置（严禁外部路径穿越）：
    - 未配置或文件损坏时静默降级返回空字典，使用内置默认选择器；
    - 仅允许白名单选择器字段覆盖，避免配置污染。
    """
    base = (Path(data_dir) if data_dir is not None else DATA_DIR).resolve()
    cfg_path = (base / "web_selectors.json").resolve()
    if cfg_path.parent != base or not cfg_path.is_file():
        return {}
    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return {}
        clean: dict[str, dict[str, Any]] = {}
        for prov, entry in raw.items():
            if not isinstance(prov, str) or not isinstance(entry, dict):
                continue
            p_key = prov.strip().lower()
            merged_entry: dict[str, Any] = {}
            if isinstance(entry.get("url"), str) and entry["url"].strip().startswith(("https://", "http://")):
                merged_entry["url"] = entry["url"].strip()
            for lk in _SELECTOR_OVERRIDE_LIST_KEYS:
                vals = entry.get(lk)
                if isinstance(vals, list):
                    valid_sels = [str(s).strip() for s in vals if isinstance(s, str) and str(s).strip()]
                    if valid_sels:
                        merged_entry[lk] = valid_sels
            if merged_entry:
                clean[p_key] = merged_entry
        return clean
    except Exception as exc:
        logger.warning("读取 web_selectors.json 失败，已回退内置默认选择器: %s", exc)
        return {}

# 按事件循环隔离的持久化浏览器目录并发锁，防止同一 user_data_dir 并发冷启动引发 Chromium 目录锁冲突与资源耗尽
_LOOP_PROFILE_LOCKS: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[str, asyncio.Lock]]" = (
    weakref.WeakKeyDictionary()
)


# Each persistent browser starts its own renderer and Playwright driver.
# Limit only the browser fallback; connected tabs and APIs remain independent.
_BROWSER_LIMITS = weakref.WeakValueDictionary()


def _browser_slots() -> asyncio.Semaphore:
    loop_id = id(asyncio.get_running_loop())
    slots = _BROWSER_LIMITS.get(loop_id)
    if slots is None:
        slots = asyncio.Semaphore(2)
        _BROWSER_LIMITS[loop_id] = slots
    return slots


def _get_profile_lock(profile_dir: Path) -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    locks = _LOOP_PROFILE_LOCKS.get(loop)
    if locks is None:
        locks = {}
        _LOOP_PROFILE_LOCKS[loop] = locks
    key = str(profile_dir.resolve()).lower()
    lock = locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        locks[key] = lock
    return lock

WEB_AI_PROVIDERS: dict[str, dict[str, Any]] = {
    "gemini": {
        "name": "网页端 - Gemini",
        "url": "https://gemini.google.com/app",
        "input_selectors": [
            'div.ql-editor[contenteditable="true"]',
            'rich-textarea div[contenteditable="true"]',
            'div[role="textbox"][contenteditable="true"]',
            "textarea",
        ],
        "send_selectors": [
            'button[aria-label*="Send"]',
            'button[aria-label*="发送"]',
            "button.send-button",
        ],
        "stop_selectors": [
            'button[aria-label*="Stop"]',
            'button[aria-label*="停止"]',
        ],
        "response_selectors": [
            "model-response .markdown",
            "message-content .markdown",
            "model-response",
        ],
    },
    "deepseek": {
        "name": "网页端 - DeepSeek",
        "url": "https://chat.deepseek.com/",
        "input_selectors": [
            "textarea#chat-input",
            'textarea[placeholder*="DeepSeek"]',
            "textarea",
            'div[contenteditable="true"]',
        ],
        "send_selectors": [

            'button[aria-label*="Send"]',
            'button[aria-label*="发送"]',
        ],
        "stop_selectors": [
            'button[aria-label*="Stop"]',
            'button[aria-label*="停止"]',
        ],
        "response_selectors": [
            ".ds-markdown",
        ],
    },
    "claude": {
        "name": "网页端 - Claude",
        "url": "https://claude.ai/new",
        "input_selectors": [
            'div.ProseMirror[contenteditable="true"]',
            'div[contenteditable="true"]',
            "textarea",
        ],
        "send_selectors": [
            'button[aria-label*="Send"]',
            'button[aria-label*="发送"]',
            'button[type="submit"]',
        ],
        "stop_selectors": [
            'button[aria-label*="Stop"]',
            'button[aria-label*="停止"]',
        ],
        "response_selectors": [
            '[data-test-render-count] .font-claude-message',
            ".font-claude-response",

        ],
    },
    "chatgpt": {
        "name": "网页端 - ChatGPT",
        "url": "https://chatgpt.com/",
        "input_selectors": [
            "div#prompt-textarea",
            'textarea[data-id="root"]',
            'div[contenteditable="true"]',
            "textarea",
        ],
        "send_selectors": [
            'button[data-testid="send-button"]',
            'button[aria-label*="Send"]',
        ],
        "stop_selectors": [
            'button[data-testid="stop-button"]',
            'button[aria-label*="Stop"]',
        ],
        "response_selectors": [
            '[data-message-author-role="assistant"] .markdown',
            '[data-message-author-role="assistant"]',
        ],
    },
    "kimi": {
        "name": "网页端 - Kimi",
        "url": "https://www.kimi.com/",
        "input_selectors": [
            'div[contenteditable="true"][role="textbox"]',
            'div[contenteditable="true"]',
            "textarea",
        ],
        "send_selectors": [
            'button[aria-label*="发送"]',
            'div[class*="sendButton"]',
            'button[type="submit"]',
        ],
        "stop_selectors": [
            'button[aria-label*="停止"]',
            'div[class*="stop"]',
        ],
        "response_selectors": [
            '[class*="markdown"]',

        ],
    },
}

_VERIFICATION_MARKERS = (
    "verify you are human",
    "cf-turnstile",
    "recaptcha",
    "hcaptcha",
    "人机验证",
    "安全验证",
)


def is_playwright_available() -> bool:
    return importlib.util.find_spec("playwright") is not None


def system_browsers():
    """Use an installed browser with a dedicated, per-provider profile."""
    for channel, suffix in (("chrome", "Google/Chrome/Application/chrome.exe"),
                            ("msedge", "Microsoft/Edge/Application/msedge.exe")):
        for key in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
            root = os.environ.get(key)
            if root and (Path(root) / suffix).is_file():
                yield channel, Path(root) / suffix
                break


def selected_channel(profile):
    marker = profile / ".mobirail-browser"
    if not marker.is_file():
        return None
    channel = marker.read_text(encoding="ascii").strip()
    if channel not in ("chrome", "msedge"):
        raise RuntimeError("浏览器选择无效，请重新接入账号")
    return channel


async def launch_browser(pw,profile_dir,headless):
    channel_name = selected_channel(profile_dir)
    engines = [channel_name] if channel_name else ["msedge","chrome",None]
    installed = dict(system_browsers())
    proxy=os.getenv("MOBIRAIL_WEB_PROXY")
    if proxy and not re.fullmatch(r"http://127\.0\.0\.1:[0-9]{1,5}",proxy):
        raise ValueError("浏览器代理地址仅支持本机回环端口")
    for channel in engines:
        try:
            return await pw.chromium.launch_persistent_context(user_data_dir=str(profile_dir),chromium_sandbox=True,
                channel=None if channel in installed else channel,executable_path=str(installed[channel]) if channel in installed else None,proxy={"server":proxy} if proxy else None,headless=headless,viewport={"width":1280,"height":840},timeout=32000,args=["--no-first-run","--disable-background-mode"])
        except Exception as e:
            if "ProcessSingleton" in str(e) or "user data directory is already in use" in str(e):
                raise RuntimeError("该网站的独立浏览器正在使用。请先完成登录并关闭其窗口。") from e
    raise RuntimeError("没有可用的 Chrome、Edge 或 Playwright Chromium。请安装其中一款并检查浏览器策略。")


def trusted_target(provider,url):
    from urllib.parse import urlparse
    parsed=urlparse(url)
    host=urlparse(WEB_AI_PROVIDERS[provider]["url"]).hostname
    return parsed.scheme=="https" and parsed.hostname in ({host,"www.kimi.com","kimi.com","kimi.moonshot.cn"} if provider=="kimi" else {host}) and parsed.port in (443,None)


class WebPlaywrightAdapter(BaseAdapter):
    """基于本机 Playwright 持久化浏览器上下文驱动网页端 AI 对话框。"""

    adapter_type = "web_playwright"

    def _resolve_provider(self, data_dir: Path | None = None) -> tuple[str, dict[str, Any]]:
        raw = str(self.endpoint_config.get("provider") or "").strip().lower()
        chosen_key = "gemini"
        if raw in WEB_AI_PROVIDERS:
            chosen_key = raw
        else:
            url = str(self.endpoint_config.get("base_url") or "").strip().lower()
            for key, spec in WEB_AI_PROVIDERS.items():
                if key in url or spec["url"].split("//", 1)[-1].split("/", 1)[0] in url:
                    chosen_key = key
                    break
        base_spec = dict(WEB_AI_PROVIDERS[chosen_key])
        overrides = load_selector_overrides(data_dir=data_dir)
        if chosen_key in overrides:
            base_spec.update(overrides[chosen_key])
        # Phase 7: 合并 W3C 无障碍语义定位与本地自愈缓存作为抗改版兜底
        from app.web_semantics import WebSemanticsCache
        aria_rules = WebSemanticsCache(data_dir=data_dir).get_rules(chosen_key)
        for lk in _SELECTOR_OVERRIDE_LIST_KEYS:
            existing = list(base_spec.get(lk) or [])
            base_spec[lk] = list(dict.fromkeys(existing + list(aria_rules.get(lk) or [])))
        return chosen_key, base_spec

    def _resolve_profile_dir(self, provider: str) -> Path:
        """严格将浏览器持久化配置目录锁定在 data/browser_profiles/ 隔离根目录下，禁止指向宿主机真实浏览器目录。"""
        sandbox_root = (DATA_DIR / "browser_profiles").resolve()
        sandbox_root.mkdir(parents=True, exist_ok=True)
        custom = str(self.endpoint_config.get("profile_dir") or "").strip()
        if custom:
            cand = Path(custom)
            resolved = cand.resolve() if cand.is_absolute() else (sandbox_root / cand).resolve()
            try:
                resolved.relative_to(sandbox_root)
            except ValueError as exc:
                raise PermissionError(
                    f"安全拦截：浏览器 profile_dir 必须位于隔离目录 {sandbox_root} 内，禁止访问宿主机真实浏览器目录"
                ) from exc
            p = resolved
        else:
            safe_prov = "".join(ch for ch in provider if ch.isalnum() or ch in ("_", "-")) or "default"
            p = (sandbox_root / safe_prov).resolve()
        p.mkdir(parents=True, exist_ok=True)
        return p

    async def account_action(self, automatic=False):
        provider, _ = self._resolve_provider()
        profile = self._resolve_profile_dir(provider)
        marker = profile / ".mobirail-browser"
        if _get_profile_lock(profile).locked():
            raise RuntimeError("该网站正在执行任务，请稍后再切换账号")
        if automatic:
            marker.unlink(missing_ok=True)
            return "已恢复自动选择，原登录资料仍保留在本机"
        installed = dict(system_browsers())
        if not installed:
            raise RuntimeError("未检测到本机 Chrome 或 Edge，请检查浏览器安装")
        channel = selected_channel(profile) or ("msedge" if "msedge" in installed else next(iter(installed)))
        if channel not in installed:
            raise RuntimeError("原浏览器已移除，请先恢复自动选择")
        # Open only the fixed vendor login destination. No remote debugging or credentials.
        process = subprocess.Popen([str(installed[channel]), "--user-data-dir=" + str(profile),
                                    "--no-first-run", "--no-default-browser-check",
                                    "--disable-background-mode", "--new-window",
                                    WEB_AI_PROVIDERS[provider]["url"]],
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL)
        await asyncio.sleep(0.35)
        if process.poll() not in (None, 0):
            raise RuntimeError("未能启动登录窗口，请检查浏览器策略")
        marker.write_text(channel, encoding="ascii")
        return "请在独立窗口登录，关闭该窗口后点「实测问答」。当前尚未验证账号。"

    async def test_connection(self) -> TestResult:
        started = time.perf_counter()
        provider, spec = self._resolve_provider()
        target_url = str(self.endpoint_config.get("base_url") or spec["url"]).strip()
        if provider=="kimi" and urlparse(target_url).hostname=="kimi.moonshot.cn":
            target_url=spec["url"]
        profile_dir = self._resolve_profile_dir(provider)

        if not is_playwright_available():
            latency_ms = max(1, int((time.perf_counter() - started) * 1000))
            return TestResult(
                ok=False,
                latency_ms=latency_ms,
                message="尚未安装 Playwright 浏览器驱动，请先执行：pip install playwright && playwright install chromium",
                raw_preview=target_url,
            )

        try:
            from playwright.async_api import async_playwright
            async with _browser_slots(), async_playwright() as pw:
                import tempfile
                with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp:
                    check=await launch_browser(pw,Path(temp),True)
                    await check.close()
            return TestResult(True,int((time.perf_counter()-started)*1000),"仅验证浏览器启动，未验证登录或回答")
        except Exception as exc:
            return TestResult(False,int((time.perf_counter()-started)*1000),str(exc)[:150])

    async def execute(self, system_prompt: str, user_prompt: str) -> ExecuteResult:
        started = time.perf_counter()
        provider, spec = self._resolve_provider()
        target_url = str(self.endpoint_config.get("base_url") or spec["url"]).strip()
        if provider=="kimi" and urlparse(target_url).hostname=="kimi.moonshot.cn":
            target_url=spec["url"]
        profile_dir = self._resolve_profile_dir(provider)

        if not is_playwright_available():
            return ExecuteResult(
                ok=False,
                output="",
                latency_ms=max(1, int((time.perf_counter() - started) * 1000)),
                error_message="未安装 Playwright，请先执行 pip install playwright && playwright install chromium",
                retryable=False,
            )

        combined_prompt = (
            f"{system_prompt.strip()}\n\n{user_prompt.strip()}"
            if system_prompt.strip()
            else user_prompt.strip()
        )

        from playwright.async_api import async_playwright

        profile_lock = _get_profile_lock(profile_dir)
        lock_wait_sec = max(15.0, min(self.timeout_sec, 60.0))
        try:
            await asyncio.wait_for(profile_lock.acquire(), timeout=lock_wait_sec)
        except (asyncio.TimeoutError, TimeoutError):
            return ExecuteResult(
                ok=False,
                output="",
                latency_ms=max(1, int((time.perf_counter() - started) * 1000)),
                error_message=f"{spec['name']} 浏览器目录正忙（等待并发锁超过 {int(lock_wait_sec)} 秒），请稍后重试",
                retryable=True,
            )

        try:
            from app.browser_link import link
            if not trusted_target(provider,target_url):
                return ExecuteResult(False,"",1,error_message="网页地址与所选服务商不符，未发送任务")
            dedicated = getattr(self, "background_only", False) or selected_channel(profile_dir)
            if not dedicated and link.bound:
                return await link.execute(provider,combined_prompt,self.timeout_sec)
            from app.ahu_client import AhuClient,BrowserError
            client=AhuClient()
            try:
                try:
                    ready=not dedicated and await asyncio.wait_for(client.start(),6)
                except (OSError,ValueError,asyncio.TimeoutError):
                    ready=False
                if ready:
                    text=await asyncio.wait_for(client.ask(provider,spec,combined_prompt,self.timeout_sec),self.timeout_sec+5)
                    return ExecuteResult(True,text,int((time.perf_counter()-started)*1000))
            finally:
                await client.close()
            async with _browser_slots(), async_playwright() as pw:
                context=await launch_browser(pw,profile_dir,getattr(self,"background_only",False) or getattr(self,"probe_headless",True))
                page=await context.new_page()
                try:
                    await page.goto(target_url,wait_until="domcontentloaded",timeout=25000)
                    try:
                        await page.locator(",".join(spec["input_selectors"])).first.wait_for(state="visible",timeout=10000)
                    except Exception:
                        pass
                    await asyncio.sleep(1)
                    if not trusted_target(provider,page.url):
                        return ExecuteResult(False,"",1,error_message="网站要求登录或已跳转，未发送任务。请点「接入账号」")
                    if (await page.title()).lower().startswith(("just a moment", "请稍候", "checking your browser")):
                        return ExecuteResult(False,"",1,error_message="网站正在验证浏览器，请先在「网页端接入」中完成验证")
                    content=(await page.locator("body").inner_text(timeout=12000)).lower()
                    if any(marker in content for marker in _VERIFICATION_MARKERS):
                        return ExecuteResult(False,"",1,error_message="请点「接入账号」在浏览器完成验证后重试")
                    if await page.get_by_text(re.compile(r"^(sign in|log in|登录|登录/注册|立即登录)$",re.I)).first.is_visible():
                        return ExecuteResult(False,"",1,error_message="请点「接入账号」完成登录，关闭登录窗口后再试")
                    box=None
                    for sel in spec["input_selectors"]:
                        el=page.locator(sel).first
                        if await el.is_visible() and await el.is_editable():
                            box=el
                            break
                    if box is None:
                        return ExecuteResult(False,"",1,error_message="未找到可编辑的输入框，请检查登录和网站布局")
                    if not trusted_target(provider,page.url):
                        return ExecuteResult(False,"",1,error_message="网站地址已变化，已停止")
                    draft = await box.evaluate("e => e.value ?? e.innerText")
                    if draft.strip():
                        return ExecuteResult(False,"",1,error_message="输入框中有草稿，已停止发送")
                    await box.fill(combined_prompt,timeout=5000)
                    value = await box.evaluate("e => e.value ?? e.innerText")
                    if not trusted_target(provider,page.url) or " ".join(value.split()) != " ".join(combined_prompt.split()):
                        return ExecuteResult(False,"",1,error_message="页面变化或输入不完整，已停止发送")
                    baseline={sel:await page.locator(sel).count() for sel in spec["response_selectors"]}
                    for sel in spec["send_selectors"]:
                        btn=page.locator(sel).last
                        if await btn.is_visible() and await btn.is_enabled():
                            await btn.click(timeout=4000)
                            break
                    else:
                        await box.press("Enter",timeout=4000)
                    deadline=time.monotonic()+self.timeout_sec
                    last=None
                    stable=0
                    while time.monotonic()<deadline:
                        await asyncio.sleep(1)
                        if not trusted_target(provider,page.url):
                            break
                        if await page.locator(",".join(spec["stop_selectors"])).last.is_visible():
                            stable=0
                            continue
                        current=""
                        for sel,n in baseline.items():
                            loc=page.locator(sel)
                            if await loc.count()>n and await loc.last.is_visible():
                                current=clean_output(await loc.last.inner_text(timeout=3000),None)
                                if current:break
                        if not current or current in (combined_prompt,user_prompt,system_prompt):
                            stable=0
                            continue
                        stable=stable+1 if current==last else 0
                        last=current
                        if stable>=3:
                            from app.adapters.base import invalid_reply
                            if invalid_reply(current):
                                break
                            return ExecuteResult(True,current,int((time.perf_counter()-started)*1000))
                    return ExecuteResult(False,"",int((time.perf_counter()-started)*1000),error_message="未收到可确认的新回复，已阻止交接")
                finally:
                    try:
                        await asyncio.wait_for(context.close(), 10)
                    except (TimeoutError, asyncio.TimeoutError):
                        # Do not replace a verified result or a useful site error with a cleanup timeout.
                        logger.warning("Web profile close timed out for %s", provider)
        except Exception as exc:
            msg=(str(exc).strip() or ("等待网页超时，未重发" if isinstance(exc, asyncio.TimeoutError) else type(exc).__name__)).splitlines()[0][:180]
            return ExecuteResult(False,"",int((time.perf_counter()-started)*1000),error_message="浏览器执行失败："+msg, is_timeout=isinstance(exc, TimeoutError) or type(exc).__name__=="TimeoutError")
        finally:
            profile_lock.release()
