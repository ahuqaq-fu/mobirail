"""Phase 4: 统一 MCP 工具中心与零配置执行引擎探测视图。

严格基于公开的 Model Context Protocol (MCP) 开放标准与本机公开配置规范，
实现“配置一次、所有合规执行器共享”，环境变量自动脱敏，按权限模式过滤危险写工具。
"""

from __future__ import annotations

import json
import re
import secrets
from pathlib import Path
from typing import Any

MCP_SCHEMA = """
CREATE TABLE IF NOT EXISTS mcp_servers (
    server_id TEXT PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    transport TEXT NOT NULL CHECK (transport IN ('stdio', 'sse', 'streamable_http')),
    command TEXT NOT NULL DEFAULT '',
    args_json TEXT NOT NULL DEFAULT '[]',
    url TEXT NOT NULL DEFAULT '',
    env_json TEXT NOT NULL DEFAULT '{}',
    access_level TEXT NOT NULL DEFAULT 'readonly' CHECK (access_level IN ('readonly', 'workspace_write')),
    enabled INTEGER NOT NULL DEFAULT 1,
    source TEXT NOT NULL DEFAULT 'manual',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_mcp_servers_enabled ON mcp_servers(enabled, access_level);
"""

_SENSITIVE_KEY_RE = re.compile(r"(key|token|secret|password|passwd|auth|cookie|credential)", re.I)


def mask_env(env: dict[str, Any] | None) -> dict[str, str]:
    """对环境变量中的敏感凭证自动脱敏，严禁向前端或日志泄露明文密钥。"""
    masked: dict[str, str] = {}
    for k, v in (env or {}).items():
        ks = str(k)
        vs = str(v or "")
        if _SENSITIVE_KEY_RE.search(ks) and vs:
            masked[ks] = (vs[:3] + "***" + vs[-2:]) if len(vs) > 6 else "***"
        else:
            masked[ks] = vs
    return masked


class McpHub:
    """统一管理本机与远程 MCP 工具注册表、权限过滤与标准配置发现。"""

    def __init__(self, db: Any) -> None:
        self.db = db

    def _row_to_dict(self, row: Any, *, include_raw_env: bool = False) -> dict[str, Any]:
        raw_env = json.loads(row["env_json"] or "{}")
        return {
            "server_id": row["server_id"],
            "name": row["name"],
            "transport": row["transport"],
            "command": row["command"],
            "args": json.loads(row["args_json"] or "[]"),
            "url": row["url"],
            "env": raw_env if include_raw_env else mask_env(raw_env),
            "access_level": row["access_level"],
            "enabled": bool(row["enabled"]),
            "source": row["source"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def list_servers(self, *, enabled_only: bool = False, include_raw_env: bool = False) -> list[dict[str, Any]]:
        sql = "SELECT * FROM mcp_servers"
        if enabled_only:
            sql += " WHERE enabled = 1"
        sql += " ORDER BY name ASC"
        with self.db.connect() as conn:
            rows = conn.execute(sql).fetchall()
        return [self._row_to_dict(r, include_raw_env=include_raw_env) for r in rows]

    def get_server(self, server_id: str, *, include_raw_env: bool = False) -> dict[str, Any] | None:
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM mcp_servers WHERE server_id = ?", (server_id,)).fetchone()
        return self._row_to_dict(row, include_raw_env=include_raw_env) if row else None

    def upsert_server(
        self,
        *,
        name: str,
        transport: str = "stdio",
        command: str = "",
        args: list[str] | None = None,
        url: str = "",
        env: dict[str, str] | None = None,
        access_level: str = "readonly",
        enabled: bool = True,
        source: str = "manual",
        server_id: str | None = None,
    ) -> dict[str, Any]:
        clean_name = name.strip()
        if not clean_name:
            raise ValueError("MCP 工具名称不能为空")
        if transport not in ("stdio", "sse", "streamable_http"):
            raise ValueError(f"不支持的 MCP 传输协议: {transport}")
        if transport == "stdio" and not command.strip():
            raise ValueError("stdio 类型的 MCP 工具必须指定启动命令")
        if transport in ("sse", "streamable_http") and not url.strip():
            raise ValueError(f"{transport} 类型的 MCP 工具必须指定服务端 URL")
        if access_level not in ("readonly", "workspace_write"):
            raise ValueError(f"不支持的权限级别: {access_level}")

        sid = server_id or f"mcp_{secrets.token_hex(4)}"
        clean_args = [str(a) for a in (args or [])]
        clean_env = {str(k): str(v) for k, v in (env or {}).items()}
        with self.db.connect() as conn:
            existing = conn.execute("SELECT server_id FROM mcp_servers WHERE name = ?", (clean_name,)).fetchone()
            if existing:
                sid = existing["server_id"]
                conn.execute(
                    """
                    UPDATE mcp_servers
                    SET transport = ?, command = ?, args_json = ?, url = ?, env_json = ?,
                        access_level = ?, enabled = ?, source = ?, updated_at = CURRENT_TIMESTAMP
                    WHERE server_id = ?
                    """,
                    (
                        transport,
                        command.strip(),
                        json.dumps(clean_args, ensure_ascii=False),
                        url.strip(),
                        json.dumps(clean_env, ensure_ascii=False),
                        access_level,
                        1 if enabled else 0,
                        source,
                        sid,
                    ),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO mcp_servers (
                        server_id, name, transport, command, args_json, url, env_json,
                        access_level, enabled, source
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        sid,
                        clean_name,
                        transport,
                        command.strip(),
                        json.dumps(clean_args, ensure_ascii=False),
                        url.strip(),
                        json.dumps(clean_env, ensure_ascii=False),
                        access_level,
                        1 if enabled else 0,
                        source,
                    ),
                )
        out = self.get_server(sid)
        assert out is not None
        return out

    def toggle_server(self, server_id: str, enabled: bool) -> dict[str, Any] | None:
        with self.db.connect() as conn:
            cur = conn.execute(
                "UPDATE mcp_servers SET enabled = ?, updated_at = CURRENT_TIMESTAMP WHERE server_id = ?",
                (1 if enabled else 0, server_id),
            )
        if cur.rowcount == 0:
            return None
        return self.get_server(server_id)

    def delete_server(self, server_id: str) -> bool:
        with self.db.connect() as conn:
            cur = conn.execute("DELETE FROM mcp_servers WHERE server_id = ?", (server_id,))
        return cur.rowcount > 0

    def export_for_permission(self, permission_mode: str = "readonly") -> list[dict[str, Any]]:
        """按当前任务权限模式导出可挂载的已启用 MCP 工具清单（只读任务自动过滤写工具）。"""
        servers = self.list_servers(enabled_only=True, include_raw_env=True)
        if permission_mode == "workspace_write":
            return servers
        return [s for s in servers if s["access_level"] == "readonly"]

    @staticmethod
    def discover_local_mcp_configs(search_paths: list[Path] | None = None) -> list[dict[str, Any]]:
        """只读发现本机标准 JSON 配置文件中的 MCP 定义（返回脱敏候选，不自动入库）。"""
        home = Path.home()
        candidates_files = search_paths if search_paths is not None else [
            home / ".claude.json",
            home / ".cursor" / "mcp.json",
            home / ".gemini" / "settings.json",
        ]
        found: list[dict[str, Any]] = []
        seen_names: set[str] = set()
        for fp in candidates_files:
            try:
                if not fp.is_file() or fp.stat().st_size > 2 * 1024 * 1024:
                    continue
                data = json.loads(fp.read_text(encoding="utf-8", errors="replace"))
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict):
                continue
            mcp_map = data.get("mcpServers")
            if not isinstance(mcp_map, dict):
                continue
            for name, cfg in mcp_map.items():
                if not isinstance(cfg, dict):
                    continue
                sname = str(name).strip()
                if not sname or sname in seen_names:
                    continue
                seen_names.add(sname)
                url = str(cfg.get("url") or "").strip()
                cmd = str(cfg.get("command") or "").strip()
                if url:
                    transport = "streamable_http" if "http" in str(cfg.get("type") or "").lower() else "sse"
                elif cmd:
                    transport = "stdio"
                else:
                    continue
                raw_args = cfg.get("args") if isinstance(cfg.get("args"), list) else []
                raw_env = cfg.get("env") if isinstance(cfg.get("env"), dict) else {}
                found.append({
                    "name": sname,
                    "transport": transport,
                    "command": cmd,
                    "args": [str(a) for a in raw_args],
                    "url": url,
                    "env_preview": mask_env(raw_env),
                    "source_file": str(fp),
                })
        return found


def build_detected_engines_view(agents: list[dict[str, Any]], discovered: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """将已注册执行器与本机探测结果整合为与岗位配置解耦的 DetectedEngine 零配置视图。"""
    from app.router_policy import infer_vendor

    engines: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for ag in agents:
        aid = str(ag.get("agent_id") or "")
        if not aid or aid in seen_ids:
            continue
        seen_ids.add(aid)
        cfg = ag.get("endpoint_config") or {}
        adapter_type = str(ag.get("adapter_type") or "")
        # 旧版网页自动化默认不出现在零配置主视图
        if adapter_type == "web_playwright":
            continue
        protocol = str(cfg.get("cli_transport") or adapter_type or "unknown")
        status = str(ag.get("status") or "idle")
        ready = status == "idle" and bool(ag.get("last_test_ok") or adapter_type in ("cli_mcp", "local_http"))
        engines.append({
            "engine_id": aid,
            "display_name": ag.get("display_name") or aid,
            "vendor": infer_vendor(ag),
            "protocol": protocol,
            "status": status,
            "ready": ready,
            "capabilities": list(ag.get("capabilities") or []),
            "source": "registered",
        })

    for item in (discovered or {}).get("tools") or []:
        if not isinstance(item, dict):
            continue
        tid = str(item.get("id") or item.get("name") or "")
        if not tid or tid in seen_ids:
            continue
        seen_ids.add(tid)
        engines.append({
            "engine_id": tid,
            "display_name": item.get("display_name") or item.get("name") or tid,
            "vendor": infer_vendor({"display_name": item.get("name"), "endpoint_config": item}),
            "protocol": str(item.get("protocol") or item.get("adapter_type") or "cli"),
            "status": "detected",
            "ready": bool(item.get("available", True)),
            "capabilities": list(item.get("capabilities") or ["text"]),
            "source": "auto_detected",
        })
    return engines
