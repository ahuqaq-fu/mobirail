"""Independent task timeline. Do not journal prompt text, command lines or tool payloads."""
from __future__ import annotations
import asyncio
from contextvars import ContextVar
from collections import OrderedDict
import threading
from threading import Lock
from datetime import datetime, timezone
import json
import logging
import secrets
import sqlite3
import time
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS rail_events (
 seq INTEGER PRIMARY KEY AUTOINCREMENT,
 task_id TEXT NOT NULL REFERENCES task_envelopes(task_id) ON DELETE CASCADE,
 slot_id TEXT, agent_id TEXT, member TEXT, attempt TEXT,
 kind TEXT NOT NULL, data TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS rail_cursor ON rail_events(task_id,seq);
CREATE TRIGGER IF NOT EXISTS rail_new AFTER INSERT ON task_envelopes BEGIN
 INSERT INTO rail_events(task_id,slot_id,kind,data,created_at)
 VALUES(NEW.task_id,NEW.current_slot_id,'task.state',json_object('status',NEW.lock_state,'version',NEW.version),NEW.updated_at);
END;
CREATE TRIGGER IF NOT EXISTS rail_change AFTER UPDATE ON task_envelopes
 WHEN NEW.lock_state IS NOT OLD.lock_state OR NEW.current_slot_id IS NOT OLD.current_slot_id
 BEGIN
 INSERT INTO rail_events(task_id,slot_id,agent_id,kind,data,created_at)
 VALUES(NEW.task_id,NEW.current_slot_id,NEW.author_agent,'task.state',json_object('status',NEW.lock_state,'version',NEW.version),NEW.updated_at);
END;
CREATE TRIGGER IF NOT EXISTS rail_logs AFTER INSERT ON execution_logs
 WHEN EXISTS(SELECT 1 FROM task_envelopes WHERE task_id=NEW.task_id)
 BEGIN
 INSERT INTO rail_events(task_id,slot_id,agent_id,kind,data,created_at)
 VALUES(NEW.task_id,NEW.slot_id,NEW.agent_id,'workflow.log',json_object('status',NEW.status,'log_id',NEW.log_id),NEW.created_at);
END;
"""
_active = ContextVar("rail_activity", default=None)


class RecentText:
    """Volatile, database-local replay window. No stdout, tool arguments or thought events."""
    def __init__(self):
        self.lock = Lock()
        self.cache = OrderedDict()
        self.size = 0

    def prune(self):
        while self.cache:
            when, text = next(iter(self.cache.values()))
            if self.size <= 1000000 and len(self.cache)<=1024 and when>time.monotonic()-120:
                break
            self.cache.popitem(last=False)
            self.size -= len(text)

    def put(self, task, seq, text):
        with self.lock:
            self.cache[task,seq] = (time.monotonic(),text)
            self.size += len(text)
            self.prune()

    def get(self,task,seq):
        with self.lock:
            self.prune()
            return self.cache.get((task,seq),(None,None))[1]

    def discard(self,task):
        with self.lock:
            for key in list(self.cache):
                if key[0]==task:
                    self.size -= len(self.cache.pop(key)[1])


class TimelineEventBus:
    """线程安全的轻量级内存事件总线：写入即唤醒 SSE/移动端订阅者，彻底消除高频轮询。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subs: dict[str, set[tuple[asyncio.AbstractEventLoop, asyncio.Queue[int]]]] = {}

    def subscribe(self, task_id: str) -> tuple[asyncio.Queue[int], Any]:
        loop = asyncio.get_running_loop()
        q: asyncio.Queue[int] = asyncio.Queue(maxsize=64)
        entry = (loop, q)
        with self._lock:
            self._subs.setdefault(task_id, set()).add(entry)

        def unsubscribe() -> None:
            with self._lock:
                bucket = self._subs.get(task_id)
                if bucket:
                    bucket.discard(entry)
                    if not bucket:
                        self._subs.pop(task_id, None)

        return q, unsubscribe

    def publish(self, task_id: str, seq: int = 0) -> None:
        with self._lock:
            targets = list(self._subs.get(task_id) or ())
        for loop, q in targets:
            if loop.is_closed():
                continue

            def _put(queue: asyncio.Queue[int] = q, val: int = seq) -> None:
                if queue.full():
                    try:
                        queue.get_nowait()
                    except asyncio.QueueEmpty:
                        pass
                try:
                    queue.put_nowait(val)
                except asyncio.QueueFull:
                    pass

            try:
                loop.call_soon_threadsafe(_put)
            except RuntimeError:
                pass

    def subscriber_count(self, task_id: str) -> int:
        with self._lock:
            return len(self._subs.get(task_id) or ())


event_bus = TimelineEventBus()


def page(db, task_id, after, limit, include_text=False):
    with db.connect() as conn:
        conn.execute("BEGIN")
        task = conn.execute("SELECT version,lock_state FROM task_envelopes WHERE task_id=?", (task_id,)).fetchone()
        if not task:
            return None
        rows = conn.execute("SELECT * FROM rail_events WHERE task_id=? AND seq>? ORDER BY seq LIMIT ?",
                            (task_id,after,limit+1)).fetchall()
    items = [dict(row) for row in rows[:limit]]
    for item in items:
        item["data"] = json.loads(item["data"])
        if include_text and item["kind"]=="output.progress":
            item["data"]["delta"] = db.recent_text.get(task_id,item["seq"])
    return dict(events=items, cursor=items[-1]["seq"] if items else after, more=len(rows)>limit,
                status=task["lock_state"],version=task["version"])


class Activity:
    def __init__(self, db, task_id, slot, agent, member):
        self.db = db
        self.identity = (task_id,slot["slot_id"],agent["agent_id"],member,secrets.token_hex(12))
        self.count = self.last = self.written = 0
        self.pending = {}
        self.fragments = []
        self.tools = {}

    def write(self, kind, *, fragment=None, **data):
        try:
            with self.db.connect() as conn:
                cur = conn.execute("""INSERT INTO rail_events(task_id,slot_id,agent_id,member,attempt,kind,data,created_at)
                              VALUES(?,?,?,?,?,?,?,?)""",
                             (*self.identity,kind,json.dumps(data),datetime.now(timezone.utc).isoformat()))
                if fragment:
                    self.db.recent_text.put(self.identity[0],cur.lastrowid,fragment)
                event_bus.publish(self.identity[0], int(cur.lastrowid or 0))
        except sqlite3.Error:
            logging.warning("Timeline unavailable for %s",self.identity[-1])

    def update(self, kind, **data):
        if self.written >= 1000:
            return
        if kind == "output.progress":
            delta = data["delta"]
            self.fragments.append(delta)
            self.count += len(delta)
            self.pending = {"characters":self.count}
            if time.monotonic()-self.last < .4 and len(self.fragments)<256:
                return
            self.flush()
            return
        if "tool" in data:
            key = str(data["tool"])
            data["tool"] = self.tools.setdefault(key,len(self.tools)+1)
        self.write(kind,**data)
        self.written += 1

    def flush(self):
        if self.pending:
            self.write("output.progress",fragment="".join(self.fragments),**self.pending)
            self.fragments.clear()
            self.pending.clear()
            self.last = time.monotonic()
            self.written += 1


def emit(kind, **data):
    activity = _active.get()
    if activity:
        activity.update(kind,**data)


async def invoke(db,task_id,slot,agent,member,adapter,*args):
    activity = Activity(db,task_id,slot,agent,member)
    token = _active.set(activity)
    transport = agent.get("adapter_type")
    if transport == "cli_mcp":
        transport = (agent.get("endpoint_config") or {}).get("cli_transport") or "cli"
    activity.write("call.started",transport=transport)
    final = {"status":"failed"}
    try:
        from app.execution import Execution
        machine = Execution(db, agent)
        result = await machine.run(adapter, *args, notify=activity.write)
        from app.adapters.base import ExecuteResult,invalid_reply
        if result.ok and invalid_reply(result.output):
            result=ExecuteResult(False,"",result.latency_ms,error_message="未返回有效模型正文，已阻止交接")
        final = dict(status="returned" if result.ok else "timeout" if result.is_timeout else
                     "limited" if result.is_rate_limit else "failed",duration_ms=result.latency_ms, execution_state=result.failure_kind or ("completed" if result.ok else "failed"), attempts=machine.attempts)
        return result
    except asyncio.CancelledError:
        final = {"status":"cancelled"}
        raise
    finally:
        _active.reset(token)
        if activity.written >= 1000:
            activity.write("call.truncated")
        activity.flush()
        activity.write("call.finished",**final)
