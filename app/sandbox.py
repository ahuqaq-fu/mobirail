"""Phase 2: 双模式物理沙箱与文件边界隔离管理器（Git Worktree + 非 Git 目录兜底）。

严格遵循公开通用技术标准（Git 原生 worktree/diff/merge + 标准文件系统 API），
确保多路并行任务物理隔离、文件边界可校验、合并冲突零覆盖、退出后彻底清理。
"""

from __future__ import annotations

import difflib
import hashlib
import json
import logging
import os
import shutil
import subprocess
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.config import DATA_DIR

logger = logging.getLogger("mobirail.sandbox")

SANDBOX_SCHEMA = """
CREATE TABLE IF NOT EXISTS task_sandboxes (
    sandbox_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES task_envelopes(task_id) ON DELETE CASCADE,
    branch_key TEXT NOT NULL,
    mode TEXT NOT NULL CHECK (mode IN ('git_worktree', 'isolated_copy', 'readonly_output')),
    source_dir TEXT NOT NULL,
    sandbox_dir TEXT NOT NULL,
    git_branch TEXT NOT NULL DEFAULT '',
    base_commit TEXT NOT NULL DEFAULT '',
    allowed_paths TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'ready', 'merged', 'discarded', 'conflict')),
    diff_stats TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(task_id, branch_key)
);
CREATE INDEX IF NOT EXISTS idx_task_sandboxes_task ON task_sandboxes(task_id, status);
"""

_ENV_FORWARD_FILES: tuple[str, ...] = (".env", ".env.local")
_ENV_MAX_BYTES = 256 * 1024
_COPY_MAX_FILES = 500
_COPY_MAX_BYTES = 50 * 1024 * 1024
_COPY_SKIP_DIRS: frozenset[str] = frozenset({
    ".git",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    "dist",
    "build",
    ".idea",
    ".vscode",
})
_PATCH_MAX_CHARS = 64 * 1024


def _default_sandbox_root() -> Path:
    """优先使用极短纯英文路径，规避 Windows 260 字符路径限制与中文编码兼容问题。"""
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app:
        return (Path(local_app) / "MobiRail" / "wt").resolve()
    return (DATA_DIR / "wt").resolve()


def _run_git(cwd: Path, *args: str, timeout: float = 30.0) -> subprocess.CompletedProcess[str]:
    kwargs: dict[str, Any] = {
        "cwd": str(cwd),
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    return subprocess.run(["git", *args], **kwargs)


def _normalize_rel(path_str: str) -> str:
    return path_str.replace("\\", "/").strip().lstrip("./")


def _path_allowed(rel_path: str, allowed_paths: list[str]) -> bool:
    if not allowed_paths:
        return True
    norm = _normalize_rel(rel_path)
    for raw in allowed_paths:
        pat = _normalize_rel(raw)
        if not pat:
            continue
        if pat.endswith("/"):
            if norm.startswith(pat):
                return True
        elif norm == pat or norm.startswith(pat + "/"):
            return True
    return False


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _scan_dir_hashes(root: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    if not root.is_dir():
        return result
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _COPY_SKIP_DIRS]
        base = Path(dirpath)
        for name in filenames:
            fp = base / name
            rel = _normalize_rel(str(fp.relative_to(root)))
            try:
                result[rel] = _file_sha256(fp)
            except OSError:
                continue
    return result


def _can_isolated_copy(source_dir: Path) -> bool:
    file_count = 0
    total_bytes = 0
    for dirpath, dirnames, filenames in os.walk(source_dir):
        dirnames[:] = [d for d in dirnames if d not in _COPY_SKIP_DIRS]
        base = Path(dirpath)
        for name in filenames:
            file_count += 1
            if file_count > _COPY_MAX_FILES:
                return False
            try:
                total_bytes += (base / name).stat().st_size
            except OSError:
                continue
            if total_bytes > _COPY_MAX_BYTES:
                return False
    return True


def _copy_workspace_tree(src: Path, dst: Path) -> None:
    dst.mkdir(parents=True, exist_ok=True)
    for dirpath, dirnames, filenames in os.walk(src):
        dirnames[:] = [d for d in dirnames if d not in _COPY_SKIP_DIRS]
        rel_dir = Path(dirpath).relative_to(src)
        target_dir = dst / rel_dir
        target_dir.mkdir(parents=True, exist_ok=True)
        for name in filenames:
            shutil.copy2(Path(dirpath) / name, target_dir / name)


def _forward_env_files(src: Path, dst: Path) -> None:
    """安全透传轻量 .env 配置文件到隔离工作区，避免并行测试缺环境变量。"""
    for fname in _ENV_FORWARD_FILES:
        src_file = src / fname
        dst_file = dst / fname
        try:
            if src_file.is_file() and not dst_file.exists() and src_file.stat().st_size <= _ENV_MAX_BYTES:
                shutil.copy2(src_file, dst_file)
        except OSError:
            continue


def _unified_text_diff(old_path: Path | None, new_path: Path | None, rel_path: str) -> tuple[str, int, int]:
    old_lines: list[str] = []
    new_lines: list[str] = []
    try:
        if old_path and old_path.is_file():
            old_lines = old_path.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
        if new_path and new_path.is_file():
            new_lines = new_path.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
    except OSError:
        return "", 0, 0
    diff_lines = list(
        difflib.unified_diff(
            old_lines,
            new_lines,
            fromfile=f"a/{rel_path}",
            tofile=f"b/{rel_path}",
            n=3,
        )
    )
    added = sum(1 for ln in diff_lines if ln.startswith("+") and not ln.startswith("+++"))
    deleted = sum(1 for ln in diff_lines if ln.startswith("-") and not ln.startswith("---"))
    return "".join(diff_lines), added, deleted


@dataclass(slots=True)
class SandboxHandle:
    sandbox_id: str
    task_id: str
    branch_key: str
    mode: str
    source_dir: Path
    sandbox_dir: Path
    git_branch: str = ""
    base_commit: str = ""
    allowed_paths: list[str] = field(default_factory=list)
    status: str = "active"


class WorkspaceSandboxManager:
    """统一管理 Git Worktree 与非 Git 目录双模式隔离沙箱。"""

    def __init__(self, db: Any, sandbox_root: Path | None = None) -> None:
        self.db = db
        self.sandbox_root = (sandbox_root or _default_sandbox_root()).resolve()
        self._deferred_cleanup: list[Path] = []

    def _detect_git_repo(self, source_dir: Path) -> tuple[Path | None, str]:
        """判断目录是否属于有效 Git 仓库且存在可分叉的 HEAD 提交。"""
        try:
            top = _run_git(source_dir, "rev-parse", "--show-toplevel")
            if top.returncode != 0 or not top.stdout.strip():
                return None, ""
            head = _run_git(source_dir, "rev-parse", "HEAD")
            if head.returncode != 0 or not head.stdout.strip():
                return None, ""
            return Path(top.stdout.strip()).resolve(), head.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return None, ""

    def _safe_branch_slug(self, branch_key: str) -> str:
        cleaned = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in branch_key).strip("_")
        return (cleaned or "b")[:24]

    def provision(
        self,
        *,
        task_id: str,
        branch_key: str,
        source_dir: str | Path,
        allowed_paths: list[str] | None = None,
    ) -> SandboxHandle:
        """为单个任务分支分配物理隔离沙箱（Git 自动 worktree，非 Git 自动安全兜底）。"""
        src = Path(source_dir).expanduser().resolve()
        if not src.is_dir():
            raise ValueError(f"工作目录不存在: {src}")

        existing = self.get_sandbox(task_id, branch_key)
        if existing and existing.status in ("active", "ready") and existing.sandbox_dir.is_dir():
            return existing

        short_task = "".join(ch for ch in task_id if ch.isalnum())[:8] or uuid.uuid4().hex[:8]
        slug = self._safe_branch_slug(branch_key)
        uniq = uuid.uuid4().hex[:4]
        sandbox_id = f"sb_{short_task}_{slug}_{uniq}"
        sandbox_dir = (self.sandbox_root / f"{short_task}_{uniq}" / slug).resolve()
        sandbox_dir.parent.mkdir(parents=True, exist_ok=True)
        allowed = [_normalize_rel(p) for p in (allowed_paths or []) if str(p).strip()]

        git_root, base_commit = self._detect_git_repo(src)
        if git_root is not None and base_commit:
            git_branch = f"mobirail/{short_task}-{slug}-{uniq}"
            res = _run_git(git_root, "worktree", "add", "-b", git_branch, str(sandbox_dir), base_commit)
            if res.returncode != 0:
                raise RuntimeError(f"创建 Git Worktree 沙箱失败: {res.stderr.strip() or res.stdout.strip()}")
            # 若用户传入的是仓库子目录，计算对应子路径并透传 .env
            try:
                rel_sub = src.relative_to(git_root)
            except ValueError:
                rel_sub = Path(".")
            effective_dir = (sandbox_dir / rel_sub).resolve() if str(rel_sub) != "." else sandbox_dir
            _forward_env_files(src, effective_dir)
            handle = SandboxHandle(
                sandbox_id=sandbox_id,
                task_id=task_id,
                branch_key=branch_key,
                mode="git_worktree",
                source_dir=git_root,
                sandbox_dir=sandbox_dir,
                git_branch=git_branch,
                base_commit=base_commit,
                allowed_paths=allowed,
                status="active",
            )
            self._save_handle(handle, diff_stats={"effective_working_dir": str(effective_dir)})
            return handle

        # 非 Git 目录：绝不初始化 .git 污染原目录
        if _can_isolated_copy(src):
            _copy_workspace_tree(src, sandbox_dir)
            mode = "isolated_copy"
            base_hashes = _scan_dir_hashes(src)
            init_meta: dict[str, Any] = {
                "effective_working_dir": str(sandbox_dir),
                "base_hashes": base_hashes,
            }
        else:
            out_dir = sandbox_dir / "out"
            out_dir.mkdir(parents=True, exist_ok=True)
            mode = "readonly_output"
            init_meta = {
                "effective_working_dir": str(out_dir),
                "readonly_source_dir": str(src),
            }

        handle = SandboxHandle(
            sandbox_id=sandbox_id,
            task_id=task_id,
            branch_key=branch_key,
            mode=mode,
            source_dir=src,
            sandbox_dir=sandbox_dir,
            git_branch="",
            base_commit="",
            allowed_paths=allowed,
            status="active",
        )
        self._save_handle(handle, diff_stats=init_meta)
        return handle

    def _save_handle(self, handle: SandboxHandle, diff_stats: dict[str, Any] | None = None) -> None:
        with self.db.connect() as conn:
            conn.execute(
                """
                INSERT INTO task_sandboxes (
                    sandbox_id, task_id, branch_key, mode, source_dir, sandbox_dir,
                    git_branch, base_commit, allowed_paths, status, diff_stats
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(task_id, branch_key) DO UPDATE SET
                    sandbox_id = excluded.sandbox_id,
                    mode = excluded.mode,
                    source_dir = excluded.source_dir,
                    sandbox_dir = excluded.sandbox_dir,
                    git_branch = excluded.git_branch,
                    base_commit = excluded.base_commit,
                    allowed_paths = excluded.allowed_paths,
                    status = excluded.status,
                    diff_stats = excluded.diff_stats,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (
                    handle.sandbox_id,
                    handle.task_id,
                    handle.branch_key,
                    handle.mode,
                    str(handle.source_dir),
                    str(handle.sandbox_dir),
                    handle.git_branch,
                    handle.base_commit,
                    json.dumps(handle.allowed_paths, ensure_ascii=False),
                    handle.status,
                    json.dumps(diff_stats or {}, ensure_ascii=False),
                ),
            )

    def _row_to_dict(self, row: Any) -> dict[str, Any]:
        return {
            "sandbox_id": row["sandbox_id"],
            "task_id": row["task_id"],
            "branch_key": row["branch_key"],
            "mode": row["mode"],
            "source_dir": row["source_dir"],
            "sandbox_dir": row["sandbox_dir"],
            "git_branch": row["git_branch"],
            "base_commit": row["base_commit"],
            "allowed_paths": json.loads(row["allowed_paths"] or "[]"),
            "status": row["status"],
            "diff_stats": json.loads(row["diff_stats"] or "{}"),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def get_sandbox(self, task_id: str, branch_key: str) -> SandboxHandle | None:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM task_sandboxes WHERE task_id = ? AND branch_key = ?",
                (task_id, branch_key),
            ).fetchone()
        if not row:
            return None
        return SandboxHandle(
            sandbox_id=row["sandbox_id"],
            task_id=row["task_id"],
            branch_key=row["branch_key"],
            mode=row["mode"],
            source_dir=Path(row["source_dir"]),
            sandbox_dir=Path(row["sandbox_dir"]),
            git_branch=row["git_branch"],
            base_commit=row["base_commit"],
            allowed_paths=json.loads(row["allowed_paths"] or "[]"),
            status=row["status"],
        )

    def list_task_sandboxes(self, task_id: str) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM task_sandboxes WHERE task_id = ? ORDER BY created_at ASC, branch_key ASC",
                (task_id,),
            ).fetchall()
        return [self._row_to_dict(r) for r in rows]

    def get_effective_working_dir(self, task_id: str, branch_key: str) -> Path | None:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT sandbox_dir, diff_stats FROM task_sandboxes WHERE task_id = ? AND branch_key = ?",
                (task_id, branch_key),
            ).fetchone()
        if not row:
            return None
        stats = json.loads(row["diff_stats"] or "{}")
        eff = stats.get("effective_working_dir")
        return Path(eff) if eff else Path(row["sandbox_dir"])

    def collect_diff(self, task_id: str, branch_key: str) -> dict[str, Any]:
        """提取单个沙箱的变更文件清单、增删行数、越界校验与截断安全补丁。"""
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM task_sandboxes WHERE task_id = ? AND branch_key = ?",
                (task_id, branch_key),
            ).fetchone()
        if not row:
            raise KeyError(f"沙箱不存在: {task_id}/{branch_key}")
        rec = self._row_to_dict(row)
        mode = rec["mode"]
        sandbox_dir = Path(rec["sandbox_dir"])
        source_dir = Path(rec["source_dir"])
        allowed_paths: list[str] = rec["allowed_paths"]
        prev_stats: dict[str, Any] = rec["diff_stats"]

        changed_files: list[str] = []
        added_lines = 0
        deleted_lines = 0
        patch_chunks: list[str] = []

        if mode == "git_worktree" and sandbox_dir.is_dir():
            # 1) 检查未跟踪新文件（-uall 展开新建子目录内的每个文件）与已修改文件
            status_res = _run_git(sandbox_dir, "status", "--porcelain", "-uall")
            untracked: list[str] = []
            dirty_tracked: set[str] = set()
            for line in (status_res.stdout or "").splitlines():
                if len(line) < 4:
                    continue
                code = line[:2]
                fpath = _normalize_rel(line[3:].strip().strip('"'))
                if not fpath:
                    continue
                if code == "??":
                    untracked.append(fpath)
                else:
                    dirty_tracked.add(fpath)

            base_commit = rec["base_commit"] or "HEAD"
            numstat = _run_git(sandbox_dir, "diff", "--numstat", base_commit)
            diff_tracked: set[str] = set()
            for line in (numstat.stdout or "").splitlines():
                parts = line.split("\t")
                if len(parts) >= 3:
                    add_s, del_s, fpath = parts[0], parts[1], _normalize_rel(parts[-1])
                    diff_tracked.add(fpath)
                    if add_s.isdigit():
                        added_lines += int(add_s)
                    if del_s.isdigit():
                        deleted_lines += int(del_s)

            all_changed = sorted(diff_tracked | dirty_tracked | set(untracked))
            changed_files = all_changed

            diff_res = _run_git(sandbox_dir, "diff", base_commit)
            if diff_res.stdout:
                patch_chunks.append(diff_res.stdout)
            for uf in sorted(untracked):
                p_txt, a_cnt, _ = _unified_text_diff(None, sandbox_dir / uf, uf)
                added_lines += a_cnt
                if p_txt:
                    patch_chunks.append(p_txt)

        elif mode == "isolated_copy" and sandbox_dir.is_dir():
            base_hashes: dict[str, str] = prev_stats.get("base_hashes") or _scan_dir_hashes(source_dir)
            new_hashes = _scan_dir_hashes(sandbox_dir)
            all_keys = sorted(set(base_hashes.keys()) | set(new_hashes.keys()))
            for rel in all_keys:
                if base_hashes.get(rel) != new_hashes.get(rel):
                    changed_files.append(rel)
                    old_p = (source_dir / rel) if rel in base_hashes else None
                    new_p = (sandbox_dir / rel) if rel in new_hashes else None
                    p_txt, a_cnt, d_cnt = _unified_text_diff(old_p, new_p, rel)
                    added_lines += a_cnt
                    deleted_lines += d_cnt
                    if p_txt:
                        patch_chunks.append(p_txt)

        elif mode == "readonly_output":
            out_dir = sandbox_dir / "out"
            out_hashes = _scan_dir_hashes(out_dir)
            for rel in sorted(out_hashes.keys()):
                changed_files.append(rel)
                p_txt, a_cnt, _ = _unified_text_diff(None, out_dir / rel, rel)
                added_lines += a_cnt
                if p_txt:
                    patch_chunks.append(p_txt)

        out_of_bounds = [f for f in changed_files if not _path_allowed(f, allowed_paths)]
        full_patch = "\n".join(patch_chunks)
        truncated = len(full_patch) > _PATCH_MAX_CHARS
        if truncated:
            full_patch = full_patch[:_PATCH_MAX_CHARS] + "\n... [diff truncated]"

        new_stats = dict(prev_stats)
        new_stats.update({
            "changed_files": changed_files,
            "file_count": len(changed_files),
            "added_lines": added_lines,
            "deleted_lines": deleted_lines,
            "out_of_bounds_files": out_of_bounds,
            "patch": full_patch,
            "patch_truncated": truncated,
        })
        new_status = rec["status"]
        if new_status == "active":
            new_status = "ready"
        with self.db.connect() as conn:
            conn.execute(
                "UPDATE task_sandboxes SET status = ?, diff_stats = ?, updated_at = CURRENT_TIMESTAMP WHERE sandbox_id = ?",
                (new_status, json.dumps(new_stats, ensure_ascii=False), rec["sandbox_id"]),
            )
        return {
            "sandbox_id": rec["sandbox_id"],
            "branch_key": branch_key,
            "mode": mode,
            "status": new_status,
            "changed_files": changed_files,
            "file_count": len(changed_files),
            "added_lines": added_lines,
            "deleted_lines": deleted_lines,
            "out_of_bounds_files": out_of_bounds,
            "patch": full_patch,
            "patch_truncated": truncated,
        }

    def precheck_task(self, task_id: str) -> dict[str, Any]:
        """汇总全部并行沙箱改动，计算文件两两交集冲突与越界告警。"""
        sandboxes = self.list_task_sandboxes(task_id)
        active_items = [s for s in sandboxes if s["status"] in ("active", "ready", "conflict")]
        branch_reports: list[dict[str, Any]] = []
        file_owners: dict[str, list[str]] = {}
        all_out_of_bounds: dict[str, list[str]] = {}

        for item in active_items:
            rep = self.collect_diff(task_id, item["branch_key"])
            branch_reports.append(rep)
            for f in rep["changed_files"]:
                file_owners.setdefault(f, []).append(item["branch_key"])
            if rep["out_of_bounds_files"]:
                all_out_of_bounds[item["branch_key"]] = rep["out_of_bounds_files"]

        overlap_files = {f: owners for f, owners in file_owners.items() if len(owners) > 1}
        conflict_branches = {b for owners in overlap_files.values() for b in owners}

        if conflict_branches:
            with self.db.connect() as conn:
                for b in conflict_branches:
                    conn.execute(
                        "UPDATE task_sandboxes SET status = 'conflict', updated_at = CURRENT_TIMESTAMP WHERE task_id = ? AND branch_key = ?",
                        (task_id, b),
                    )
            for rep in branch_reports:
                if rep["branch_key"] in conflict_branches:
                    rep["status"] = "conflict"

        total_added = sum(r["added_lines"] for r in branch_reports)
        total_deleted = sum(r["deleted_lines"] for r in branch_reports)
        unique_files = sorted(file_owners.keys())

        return {
            "task_id": task_id,
            "sandbox_count": len(branch_reports),
            "unique_changed_files": unique_files,
            "total_added_lines": total_added,
            "total_deleted_lines": total_deleted,
            "overlap_files": overlap_files,
            "out_of_bounds": all_out_of_bounds,
            "has_conflicts": bool(overlap_files),
            "can_auto_merge": bool(branch_reports) and not overlap_files and not all_out_of_bounds,
            "branches": branch_reports,
        }

    def merge_task(self, task_id: str, *, allow_out_of_bounds: bool = False) -> dict[str, Any]:
        """三阶段安全合入：Pre-Check 拦截冲突 → 原子合入原目录 → 彻底清理沙箱与临时分支。"""
        check = self.precheck_task(task_id)
        if check["sandbox_count"] == 0:
            return {"ok": False, "reason": "no_active_sandboxes", "message": "当前任务没有待合并的沙箱改动", "precheck": check}
        if check["has_conflicts"]:
            return {
                "ok": False,
                "reason": "file_overlap_conflict",
                "message": f"检测到 {len(check['overlap_files'])} 个文件存在并行修改冲突，已拦截合并并完整保护原目录",
                "precheck": check,
            }
        if check["out_of_bounds"] and not allow_out_of_bounds:
            return {
                "ok": False,
                "reason": "out_of_bounds",
                "message": "部分并行分支修改了超出分工边界的文件，请先确认后再合并",
                "precheck": check,
            }

        sandboxes = [s for s in self.list_task_sandboxes(task_id) if s["status"] in ("active", "ready")]
        merged_branches: list[str] = []
        merged_files: list[str] = []

        for item in sandboxes:
            mode = item["mode"]
            source_dir = Path(item["source_dir"])
            sandbox_dir = Path(item["sandbox_dir"])
            stats = item["diff_stats"]
            changed: list[str] = stats.get("changed_files") or []
            if not changed:
                self._cleanup_single_sandbox(item, final_status="merged")
                merged_branches.append(item["branch_key"])
                continue

            if mode == "git_worktree":
                # 先在隔离 worktree 内将所有工作区变更提交到临时分支
                _run_git(sandbox_dir, "add", "-A")
                has_staged = _run_git(sandbox_dir, "diff", "--cached", "--quiet")
                if has_staged.returncode != 0:
                    cm = _run_git(
                        sandbox_dir,
                        "-c", "user.name=MobiRail",
                        "-c", "user.email=mobirail@local",
                        "commit", "-m", f"mobirail: merge {task_id}/{item['branch_key']}",
                    )
                    if cm.returncode != 0:
                        return {
                            "ok": False,
                            "reason": "git_commit_failed",
                            "message": f"临时分支提交失败: {cm.stderr.strip()}",
                            "precheck": check,
                        }
                # 合入主仓库，如遇冲突立即 abort 回滚，保护原目录
                mg = _run_git(
                    source_dir,
                    "-c", "user.name=MobiRail",
                    "-c", "user.email=mobirail@local",
                    "merge", "--no-ff", item["git_branch"],
                    "-m", f"mobirail: apply {task_id}/{item['branch_key']}",
                )
                if mg.returncode != 0:
                    _run_git(source_dir, "merge", "--abort")
                    with self.db.connect() as conn:
                        conn.execute(
                            "UPDATE task_sandboxes SET status = 'conflict', updated_at = CURRENT_TIMESTAMP WHERE sandbox_id = ?",
                            (item["sandbox_id"],),
                        )
                    return {
                        "ok": False,
                        "reason": "git_merge_conflict",
                        "message": f"合并分支 {item['branch_key']} 时发生 Git 冲突，已自动回滚并保护原目录: {mg.stderr.strip()}",
                        "precheck": check,
                    }
                merged_files.extend(changed)
                self._cleanup_single_sandbox(item, final_status="merged")
                merged_branches.append(item["branch_key"])

            elif mode in ("isolated_copy", "readonly_output"):
                src_root = sandbox_dir if mode == "isolated_copy" else (sandbox_dir / "out")
                for rel in changed:
                    src_fp = src_root / rel
                    dst_fp = source_dir / rel
                    if src_fp.is_file():
                        dst_fp.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(src_fp, dst_fp)
                    elif mode == "isolated_copy" and dst_fp.is_file():
                        dst_fp.unlink(missing_ok=True)
                merged_files.extend(changed)
                self._cleanup_single_sandbox(item, final_status="merged")
                merged_branches.append(item["branch_key"])

        return {
            "ok": True,
            "task_id": task_id,
            "merged_branches": merged_branches,
            "merged_files": sorted(set(merged_files)),
            "message": f"已安全合入 {len(set(merged_files))} 个文件并清理全部临时沙箱",
        }

    def discard_task(self, task_id: str) -> dict[str, Any]:
        """放弃该任务下所有未合并的沙箱并清理临时分支与目录。"""
        sandboxes = [s for s in self.list_task_sandboxes(task_id) if s["status"] in ("active", "ready", "conflict")]
        discarded: list[str] = []
        for item in sandboxes:
            self._cleanup_single_sandbox(item, final_status="discarded")
            discarded.append(item["branch_key"])
        return {
            "ok": True,
            "task_id": task_id,
            "discarded_branches": discarded,
            "message": f"已放弃并清理 {len(discarded)} 个沙箱",
        }

    def _cleanup_single_sandbox(self, item: dict[str, Any], *, final_status: str) -> None:
        mode = item["mode"]
        source_dir = Path(item["source_dir"])
        sandbox_dir = Path(item["sandbox_dir"])
        git_branch = item.get("git_branch") or ""

        if mode == "git_worktree":
            try:
                _run_git(source_dir, "worktree", "remove", "--force", str(sandbox_dir))
            except (OSError, subprocess.SubprocessError):
                pass
            if git_branch:
                try:
                    _run_git(source_dir, "branch", "-D", git_branch)
                except (OSError, subprocess.SubprocessError):
                    pass
            try:
                _run_git(source_dir, "worktree", "prune")
            except (OSError, subprocess.SubprocessError):
                pass

        if sandbox_dir.exists():
            try:
                shutil.rmtree(sandbox_dir)
            except OSError:
                self._deferred_cleanup.append(sandbox_dir)
        # 若父级短任务目录已空则顺手移除
        parent_dir = sandbox_dir.parent
        if parent_dir != self.sandbox_root and parent_dir.is_dir():
            try:
                if not any(parent_dir.iterdir()):
                    parent_dir.rmdir()
            except OSError:
                pass

        with self.db.connect() as conn:
            conn.execute(
                "UPDATE task_sandboxes SET status = ?, updated_at = CURRENT_TIMESTAMP WHERE sandbox_id = ?",
                (final_status, item["sandbox_id"]),
            )

    def prune_deferred(self) -> int:
        """重试清理因 Windows 杀软/文件句柄短暂占用而延迟删除的临时沙箱目录。"""
        cleaned = 0
        remaining: list[Path] = []
        for path in self._deferred_cleanup:
            if not path.exists():
                cleaned += 1
                continue
            try:
                shutil.rmtree(path)
                cleaned += 1
            except OSError:
                remaining.append(path)
        self._deferred_cleanup = remaining
        return cleaned
