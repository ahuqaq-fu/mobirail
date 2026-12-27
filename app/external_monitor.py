"""外部官方 AI 客户端只读会话监视器（Antigravity / Codex / Claude）。

严格只读解析本机标准会话日志尾部元数据，提取会话标题、活跃状态与当前步骤摘要；
不读取、不返回隐藏思考内容（thinking）或敏感密钥。
"""

from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_SECRET_RE = re.compile(
    r"(sk-[A-Za-z0-9_-]{12,}|AIza[0-9A-Za-z_-]{20,}|ghp_[A-Za-z0-9]{20,}|Bearer\s+[A-Za-z0-9._-]{12,})",
    re.IGNORECASE,
)


def _sanitize_text(raw: str, max_len: int = 72) -> str:
    text = re.sub(r"\s+", " ", str(raw or "")).strip()
    text = _SECRET_RE.sub("[已脱敏]", text)
    if len(text) > max_len:
        return text[: max_len - 1] + "…"
    return text


def _read_head_lines(path: Path, max_bytes: int = 16384, max_lines: int = 24) -> list[str]:
    try:
        with path.open("rb") as f:
            chunk = f.read(max_bytes)
        lines = chunk.decode("utf-8", errors="ignore").splitlines()
        return [l for l in lines[:max_lines] if l.strip()]
    except OSError:
        return []


def _read_tail_lines(path: Path, max_bytes: int = 24576, max_lines: int = 24) -> list[str]:
    try:
        size = path.stat().st_size
        with path.open("rb") as f:
            if size > max_bytes:
                f.seek(size - max_bytes)
            chunk = f.read()
        lines = chunk.decode("utf-8", errors="ignore").splitlines()
        if size > max_bytes and len(lines) > 1:
            lines = lines[1:]
        return [l for l in lines[-max_lines:] if l.strip()]
    except OSError:
        return []


def _iso_from_mtime(mtime: float) -> str:
    return datetime.fromtimestamp(mtime, tz=timezone.utc).isoformat()


def _extract_user_text(raw: str) -> str:
    s = str(raw or "")
    m = re.search(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", s, re.DOTALL | re.IGNORECASE)
    if m:
        return m.group(1).strip()
    s = re.sub(r"<ADDITIONAL_METADATA>.*?</ADDITIONAL_METADATA>", "", s, flags=re.DOTALL | re.IGNORECASE)
    s = re.sub(r"<[^>]+>", " ", s)
    return s.strip()


def _parse_antigravity_session(conv_dir: Path, now: float) -> dict[str, Any] | None:
    log_file = conv_dir / ".system_generated" / "logs" / "transcript.jsonl"
    if not log_file.is_file():
        return None
    try:
        mtime = log_file.stat().st_mtime
    except OSError:
        return None
    if now - mtime > 86400 * 2:
        return None

    title = ""
    for line in _read_head_lines(log_file, max_bytes=32768, max_lines=40):
        try:
            row = json.loads(line)
        except Exception:
            continue
        if str(row.get("type", "")).upper() in ("USER_INPUT", "USER", "USER_MESSAGE") or str(row.get("source", "")).lower() == "user":
            c = row.get("content")
            if isinstance(c, str):
                cleaned = _extract_user_text(c)
                if cleaned:
                    title = _sanitize_text(cleaned, 48)
                    break

    if not title:
        mds = sorted(conv_dir.glob("*.md"), key=lambda p: p.stat().st_mtime, reverse=True)
        title = _sanitize_text(mds[0].stem, 48) if mds else f"Antigravity 会话 {conv_dir.name[:6]}"

    tail = _read_tail_lines(log_file, max_bytes=32768, max_lines=20)
    last_row: dict[str, Any] = {}
    last_step_summary = ""
    last_tool_name = ""
    step_num = 0
    for line in tail:
        try:
            row = json.loads(line)
        except Exception:
            continue
        last_row = row
        if isinstance(row.get("step_index"), int):
            step_num = max(step_num, row["step_index"])
        tcalls = row.get("tool_calls")
        if isinstance(tcalls, list) and tcalls:
            tc = tcalls[-1]
            if isinstance(tc, dict):
                tname = tc.get("name") or tc.get("tool_name") or ""
                args = tc.get("arguments") or tc.get("args") or {}
                tsum = args.get("toolSummary") or args.get("focus") or "" if isinstance(args, dict) else ""
                last_tool_name = _sanitize_text(str(tsum or tname).strip('"\' '), 56)

    age = max(0.0, now - mtime)
    rtype = str(last_row.get("type", "")).upper()
    has_pending_tools = bool(last_row.get("tool_calls")) and rtype == "PLANNER_RESPONSE"
    is_running = (age <= 25.0) and (has_pending_tools or rtype in ("USER_INPUT", "GENERIC") or str(last_row.get("status", "")).upper() == "RUNNING")

    if is_running:
        status = "running"
        last_step_summary = f"正在执行：{last_tool_name}" if last_tool_name else f"处理中 · 第 {step_num} 步"
    elif age <= 300.0:
        status = "idle"
        last_step_summary = f"等待输入 · 最近：{last_tool_name}" if last_tool_name else f"已完成第 {step_num} 步，等待下一条指令"
    else:
        status = "idle"
        last_step_summary = f"共 {step_num} 步" if step_num else "空闲"

    return {
        "session_id": f"ext_ag_{conv_dir.name}",
        "client": "Antigravity",
        "source_key": "antigravity",
        "title": title,
        "status": status,
        "step_summary": last_step_summary,
        "step_count": step_num,
        "updated_at": _iso_from_mtime(mtime),
        "age_sec": int(age),
    }


def _parse_codex_session(jsonl_file: Path, now: float) -> dict[str, Any] | None:
    try:
        mtime = jsonl_file.stat().st_mtime
    except OSError:
        return None
    if now - mtime > 86400 * 3:
        return None

    title = ""
    cwd_name = ""
    for line in _read_head_lines(jsonl_file, max_bytes=24576, max_lines=30):
        try:
            row = json.loads(line)
        except Exception:
            continue
        payload = row.get("payload") if isinstance(row.get("payload"), dict) else {}
        if row.get("type") == "session_meta" and payload.get("cwd"):
            cwd_name = Path(str(payload["cwd"])).name
        if row.get("type") == "event_msg" and payload.get("type") == "user_message":
            msg = payload.get("message") or ""
            if isinstance(msg, str) and msg.strip():
                title = _sanitize_text(msg, 56)
                break

    if not title:
        title = _sanitize_text(cwd_name or jsonl_file.stem, 56)

    tail = _read_tail_lines(jsonl_file, max_bytes=24576, max_lines=20)
    last_evt_type = ""
    last_detail = ""
    for line in tail:
        try:
            row = json.loads(line)
        except Exception:
            continue
        payload = row.get("payload") if isinstance(row.get("payload"), dict) else {}
        etype = str(payload.get("type") or row.get("type") or "")
        if etype:
            last_evt_type = etype
        if etype in ("exec_command_begin", "mcp_tool_call_begin", "patch_apply_begin"):
            last_detail = _sanitize_text(payload.get("command") or payload.get("tool") or etype, 48)
        elif etype in ("agent_message", "task_complete"):
            last_detail = "本轮已完成"

    age = max(0.0, now - mtime)
    is_running = (age <= 25.0) and last_evt_type not in ("task_complete", "turn_aborted")
    status = "running" if is_running else "idle"
    step_summary = (
        f"执行中：{last_detail or last_evt_type}"
        if is_running
        else (last_detail or "等待输入")
    )

    return {
        "session_id": f"ext_codex_{jsonl_file.stem}",
        "client": "Codex",
        "source_key": "codex",
        "title": title,
        "status": status,
        "step_summary": step_summary,
        "step_count": 0,
        "updated_at": _iso_from_mtime(mtime),
        "age_sec": int(age),
    }


def _parse_claude_session(jsonl_file: Path, now: float) -> dict[str, Any] | None:
    try:
        mtime = jsonl_file.stat().st_mtime
    except OSError:
        return None
    if now - mtime > 86400 * 3:
        return None
    age = max(0.0, now - mtime)
    status = "running" if age <= 25.0 else "idle"
    return {
        "session_id": f"ext_claude_{jsonl_file.stem[-12:]}",
        "client": "Claude",
        "source_key": "claude",
        "title": _sanitize_text(jsonl_file.parent.name or jsonl_file.stem, 56),
        "status": status,
        "step_summary": "执行中" if status == "running" else "等待输入",
        "step_count": 0,
        "updated_at": _iso_from_mtime(mtime),
        "age_sec": int(age),
    }


def scan_external_sessions(limit: int = 12) -> dict[str, Any]:
    """扫描本机官方 AI 客户端最近活跃的外部会话（严格只读）。"""
    now = time.time()
    home = Path.home()
    items: list[dict[str, Any]] = []
    sources: list[dict[str, Any]] = []

    # 1. Antigravity
    ag_root = home / ".gemini" / "antigravity" / "brain"
    if ag_root.is_dir():
        ag_dirs = []
        for d in ag_root.iterdir():
            if not d.is_dir():
                continue
            lf = d / ".system_generated" / "logs" / "transcript.jsonl"
            if lf.is_file():
                try:
                    ag_dirs.append((lf.stat().st_mtime, d))
                except OSError:
                    pass
        ag_dirs.sort(key=lambda x: x[0], reverse=True)
        ag_found = 0
        for _, d in ag_dirs[:8]:
            parsed = _parse_antigravity_session(d, now)
            if parsed:
                items.append(parsed)
                ag_found += 1
        sources.append({"key": "antigravity", "label": "Antigravity", "available": True, "count": ag_found})
    else:
        sources.append({"key": "antigravity", "label": "Antigravity", "available": False, "count": 0})

    # 2. Codex CLI / App
    cx_root = home / ".codex" / "sessions"
    if cx_root.is_dir():
        cx_files = []
        for f in cx_root.rglob("*.jsonl"):
            try:
                cx_files.append((f.stat().st_mtime, f))
            except OSError:
                pass
        cx_files.sort(key=lambda x: x[0], reverse=True)
        cx_found = 0
        for _, f in cx_files[:6]:
            parsed = _parse_codex_session(f, now)
            if parsed:
                items.append(parsed)
                cx_found += 1
        sources.append({"key": "codex", "label": "Codex", "available": True, "count": cx_found})
    else:
        sources.append({"key": "codex", "label": "Codex", "available": False, "count": 0})

    # 3. Claude Code
    cl_root = home / ".claude" / "projects"
    if cl_root.is_dir():
        cl_files = []
        for f in cl_root.rglob("*.jsonl"):
            try:
                cl_files.append((f.stat().st_mtime, f))
            except OSError:
                pass
        cl_files.sort(key=lambda x: x[0], reverse=True)
        cl_found = 0
        for _, f in cl_files[:4]:
            parsed = _parse_claude_session(f, now)
            if parsed:
                items.append(parsed)
                cl_found += 1
        sources.append({"key": "claude", "label": "Claude", "available": True, "count": cl_found})
    else:
        sources.append({"key": "claude", "label": "Claude", "available": False, "count": 0})

    items.sort(key=lambda x: (0 if x["status"] == "running" else 1, x["age_sec"]))
    return {
        "sessions": items[:limit],
        "sources": sources,
        "scanned_at": _iso_from_mtime(now),
    }


def get_external_session_detail(session_id: str, limit: int = 25) -> dict[str, Any] | None:
    """只读读取指定外部官方会话的最近步骤时间线（脱敏、不返回 thinking）。"""
    now = time.time()
    home = Path.home()
    events: list[dict[str, Any]] = []
    meta: dict[str, Any] | None = None

    if session_id.startswith("ext_ag_"):
        raw_id = session_id[len("ext_ag_"):]
        if "/" in raw_id or "\\" in raw_id or ".." in raw_id:
            return None
        conv_dir = home / ".gemini" / "antigravity" / "brain" / raw_id
        log_file = conv_dir / ".system_generated" / "logs" / "transcript.jsonl"
        if not log_file.is_file():
            return None
        meta = _parse_antigravity_session(conv_dir, now)
        for line in _read_tail_lines(log_file, max_bytes=98304, max_lines=60):
            try:
                row = json.loads(line)
            except Exception:
                continue
            ts = str(row.get("created_at") or "")
            rtype = str(row.get("type", "")).upper()
            step_idx = row.get("step_index")
            if rtype in ("USER_INPUT", "USER", "USER_MESSAGE") or str(row.get("source", "")).lower() == "user":
                txt = _extract_user_text(row.get("content") or "")
                if txt:
                    events.append({"kind": "user", "label": "用户输入", "summary": _sanitize_text(txt, 140), "time": ts, "step": step_idx})
            elif rtype == "PLANNER_RESPONSE":
                tcalls = row.get("tool_calls") or []
                if isinstance(tcalls, list) and tcalls:
                    for tc in tcalls[-3:]:
                        if not isinstance(tc, dict):
                            continue
                        tname = tc.get("name") or tc.get("tool_name") or "tool"
                        args = tc.get("arguments") or tc.get("args") or {}
                        tsum = args.get("toolSummary") or args.get("focus") or "" if isinstance(args, dict) else ""
                        events.append({
                            "kind": "tool",
                            "label": str(tname),
                            "summary": _sanitize_text(str(tsum or tname).strip('"\' '), 120),
                            "time": ts,
                            "step": step_idx,
                        })
                elif isinstance(row.get("content"), str) and row["content"].strip():
                    events.append({"kind": "reply", "label": "助手回复", "summary": _sanitize_text(row["content"], 160), "time": ts, "step": step_idx})
            elif rtype == "GENERIC" and row.get("exit_code") is not None:
                code = row.get("exit_code")
                events.append({"kind": "status", "label": "命令结果", "summary": f"命令结束（exit={code}）", "time": ts, "step": step_idx})

    elif session_id.startswith("ext_codex_"):
        stem = session_id[len("ext_codex_"):]
        if "/" in stem or "\\" in stem or ".." in stem:
            return None
        cx_root = home / ".codex" / "sessions"
        matches = list(cx_root.rglob(f"{stem}.jsonl")) if cx_root.is_dir() else []
        if not matches:
            return None
        jf = matches[0]
        meta = _parse_codex_session(jf, now)
        for line in _read_tail_lines(jf, max_bytes=98304, max_lines=60):
            try:
                row = json.loads(line)
            except Exception:
                continue
            ts = str(row.get("timestamp") or "")
            payload = row.get("payload") if isinstance(row.get("payload"), dict) else {}
            etype = str(payload.get("type") or row.get("type") or "")
            if etype == "user_message":
                events.append({"kind": "user", "label": "用户输入", "summary": _sanitize_text(payload.get("message") or "", 140), "time": ts})
            elif etype in ("exec_command_begin", "mcp_tool_call_begin", "patch_apply_begin"):
                events.append({"kind": "tool", "label": etype, "summary": _sanitize_text(payload.get("command") or payload.get("tool") or etype, 120), "time": ts})
            elif etype in ("agent_message", "task_complete"):
                msg = payload.get("message") or payload.get("last_agent_message") or "本轮已完成"
                events.append({"kind": "reply", "label": "Codex", "summary": _sanitize_text(msg, 160), "time": ts})

    if not meta:
        return None
    return {
        "session": meta,
        "events": events[-max(1, min(limit, 50)):],
        "scanned_at": _iso_from_mtime(now),
    }
