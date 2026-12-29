"""Explicitly paired Android clients. No general-purpose HTTP proxy."""
import asyncio
from app import attachments
import base64
import io
import json
import secrets
import sqlite3
import time
import uuid
from contextlib import closing
from pathlib import Path

from app.workflow_service import read_plan, write_plan
import iroh
import keyring
import segno
from fastapi import APIRouter, Depends, HTTPException, Request
from app.remote_commands import ParsedRemoteCommand
from app.security import verify_local_token

ALPN = b"mobirail/tasks/1"
router = APIRouter(prefix="/api/mobile", dependencies=[Depends(verify_local_token)])


class Mobile:
    def __init__(self, folder, orch):
        self.orch = orch
        self.path = folder / "mobile.db"
        self.host = self.runner = self.invite = self.pending = None
        self.jobs = set()
        self.error = ""
        self.changes = 0
        self.admin_changes = 0
        self.seen = {}
        self.admin_lock = asyncio.Lock()
        self.lock = asyncio.Lock()
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS devices(id TEXT PRIMARY KEY, control INTEGER);
            CREATE TABLE IF NOT EXISTS requests(id TEXT PRIMARY KEY, result TEXT);
            CREATE TABLE IF NOT EXISTS config(id INTEGER PRIMARY KEY, relay TEXT);
            """)
            self.devices = dict(db.execute("SELECT id,control FROM devices"))
            row = db.execute("SELECT relay FROM config").fetchone()
            self.relay = row[0] if row else None

    def write(self, sql, args):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(sql, args)

    def start(self):
        if not self.runner or self.runner.done():
            self.runner = asyncio.create_task(self.serve())

    async def stop(self):
        self.invite = None
        self.decide(False)
        tasks = [*self.jobs]
        if self.runner:
            tasks.append(self.runner)
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.runner = None

    async def serve(self):
        self.error = ""
        try:
            name = "mobirail.mobile.v1"
            user = str(self.path)
            secret = keyring.get_password(name, user)
            if not secret:
                secret = secrets.token_hex(32)
                keyring.set_password(name, user, secret)
            while True:
                try:
                    opts = iroh.EndpointOptions(alpns=[ALPN], secret_key=bytes.fromhex(secret),
                        relay_mode=iroh.RelayMode.custom_from_urls([self.relay]) if self.relay else None)
                    self.host = await iroh.Endpoint.bind(opts)
                    await asyncio.wait_for(self.host.online(), 35)
                    self.error = ""
                    while True:
                        inc = await self.host.accept_next()
                        if inc is None:
                            raise ConnectionError()
                        if len(self.jobs) >= 24:
                            await inc.refuse()
                            continue
                        job = asyncio.create_task(self.worker(inc))
                        self.jobs.add(job)
                        job.add_done_callback(self.jobs.discard)
                except Exception:
                    self.error = "网络暂不可用，正在重连"
                    self.relay = None
                    self.invite = None
                    await asyncio.sleep(3)
                finally:
                    if self.host:
                        host, self.host = self.host, None
                        await host.close()
        except Exception:
            self.error = "设备身份加载失败，请检查 Windows 凭据管理器"

    async def worker(self, inc):
        try:
            async with asyncio.timeout(110) as timeout:
                conn = await (await inc.accept()).connect()
                key = conn.remote_id().to_bytes().hex()
                stream = await conn.accept_bi()
                reader = stream.recv()
                first = await asyncio.wait_for(reader.read_exact(1), 12)
                try:
                    if first == b"F":
                        timeout.reschedule(None)
                        result = await attachments.receive(self.path.parent, key, reader, lambda: bool(self.devices.get(key)))
                    else:
                        msg = first + await asyncio.wait_for(reader.read_to_end(524287), 12)
                        result = await self.command(key, json.loads(msg))
                except OSError:
                    result = {"error":"附件无法写入，请检查电脑磁盘空间和文件名"}
                except Exception:
                    result = {"error":"请求失败，请刷新任务状态后再试"}
                out = json.dumps(result, ensure_ascii=False).encode()
                await stream.send().write_all(out)
                await stream.send().finish()
                await asyncio.wait_for(conn.closed(), 15)
        except Exception:
            return

    def issue(self):
        if self.pending:
            raise HTTPException(409, "请先处理当前配对")
        self.start()
        self.invite = (secrets.token_urlsafe(24),time.monotonic()+150)

    def decide(self, allow, control=False):
        if self.pending:
            key, event = self.pending
            if not event.done():
                if allow and self.invite and time.monotonic() < self.invite[1]:
                    self.write("INSERT OR REPLACE INTO devices VALUES(?,?)",(key,int(control)))
                    self.devices[key] = int(control)
                    self.write("INSERT OR REPLACE INTO config VALUES(1,?)",(self.host.addr().relay_url(),))
                self.invite = None
                event.set_result(True)

    def status(self):
        relay = self.host.addr().relay_url() if self.host else None
        qr = None
        left = int(self.invite[1]-time.monotonic()) if self.invite else 0
        if left>0 and relay and not self.pending:
            addr = iroh.EndpointAddr(self.host.id(),relay,[])
            ticket = str(iroh.EndpointTicket.from_addr(addr))
            buf = io.BytesIO()
            segno.make("mobirail:1:"+ticket+":"+self.invite[0],micro=False).save(buf,kind="png",scale=5)
            qr = base64.b64encode(buf.getvalue()).decode()
        return dict(qr=qr,seconds=max(0,left),devices=self.devices,
            pending=self.pending[0] if self.pending else None,
            state=self.error or ("已联网" if relay else "正在连接" if self.runner else "未开启"))

    async def _once(self, uid, action):
        # 权限检查先于回放。已提交的占位记录保护崩溃后结果不明的外部操作。
        unknown = {"error": "无法确认上次操作结果，请先刷新核对，避免重复执行"}
        with closing(sqlite3.connect(self.path)) as db, db:
            claim = db.execute("INSERT OR IGNORE INTO requests(id,result) VALUES(?,NULL)", (uid,))
            if not claim.rowcount:
                result = db.execute("SELECT result FROM requests WHERE id=?", (uid,)).fetchone()[0]
                return json.loads(result) if result else unknown
        try:
            reply = await action()
        except HTTPException as exc:
            reply = {"error": str(exc.detail)[:120] if exc.status_code == 400 else "请求已被拒绝，请检查参数"}
        except Exception:
            reply = unknown
        self.write("UPDATE requests SET result=? WHERE id=?", (json.dumps(reply), uid))
        return reply

    async def _admin_write(self, request):
        notice = await self.admin.write(request)
        self.admin_changes += 1
        return {"admin": {"notice": notice}}

    async def manage(self,key,r):
        async with self.admin_lock:
            if self.devices.get(key)!=2:
                return {"error":"请先在电脑的「设置 → 设备管理」中授予管理权限"}
            try:
                if r["op"]=="manage":
                    data=await self.admin.read(r)
                    return {"admin":data} if self.devices.get(key)==2 else {"error":"权限已撤销"}
                uid="admin:"+key+str(uuid.UUID(r["id"]))
                return await self._once(uid, lambda: self._admin_write(r))
            except HTTPException as exc:
                return {"error":str(exc.detail)[:120] if exc.status_code==400 else "请求已被拒绝，请检查参数"}
            except Exception:
                return {"error":"操作失败，请检查输入并刷新当前配置"}

    async def command(self,key,r):
        op = r["op"]
        if op in ("manage","manage_write"):
            return await self.manage(key,r)
        if op=="pair" and key not in self.devices:
            if self.pending or not self.invite or time.monotonic()>=self.invite[1] or not secrets.compare_digest(r["code"],self.invite[0]):
                return {"error":"邀请已失效，请重新扫码"}
            event = asyncio.get_running_loop().create_future()
            self.pending = (key,event)
            try:
                await asyncio.wait_for(event, min(75,self.invite[1]-time.monotonic()))
            finally:
                self.pending = self.invite = None
        async with self.lock:
            if key not in self.devices:
                return {"error":"电脑未授权或已解绑，请重新配对"}
            self.seen[key]=time.monotonic()
            if op=="workflow":
                return dict(plan=read_plan(self.orch.db),control=bool(self.devices[key]))
            if op in ("pair","list"):
                names={s["slot_id"]:s["role_name"] for s in self.orch.db.list_workflow_slots()}
                tasks = [dict(id=t["task_id"],status=t["status"],title=t["original_prompt"][:110],
                              step=t.get("step",0),total=len(t.get("steps",[])),summary=str(t.get("summary") or "")[:280],
                              version=t["version"],slot=t.get("role") or names.get(t.get("current_slot_id"),""),updated=t["updated_at"])
                         for t in self.orch.list_tasks(limit=80)]
                return dict(tasks=tasks,control=bool(self.devices[key]),adminAccess=self.devices[key]==2)
            tid = r.get("task","")
            t = self.orch.get_task_detail(tid) if op == "detail" and tid else None
            if op=="detail" and not t:
                return {"error":"未找到这条任务","gone":True}
            if op=="detail" and t:
                steps = [s for s in (t["envelope"].get("workflow_snapshot") or self.orch.db.list_workflow_slots()) if s.get("enabled",True)]
                step = next((i for i,s in enumerate(steps,1) if s["slot_id"]==t.get("current_slot_id")),0)
                return dict(step=step,steps=[s["role_name"] for s in steps],adminAccess=self.devices[key]==2,
                    truncated=len(t.get("deliverable") or "")>60000,
                    task={k:t.get(k) for k in ("task_id","version","status","current_slot_id","updated_at")},
                    filenames=[Path(f["path"]).name for f in t["envelope"].get("attachments", [])],
                    extra=t["envelope"].get("extra_input","")[:5000],prompt=t["original_prompt"][:6000],summary=t.get("summary","")[:4000],
                    result=t.get("deliverable","")[:60000],logs=[str(x.get("summary",""))[:400]+("…" if len(str(x.get("summary","")))>400 else "") for x in t["logs"][-12:]],
                    control=bool(self.devices[key]))
            if not self.devices[key]:
                return {"error":"此设备仅可查看"}
            if op not in ("run","approve","pause","continue","stop","rollback","delete","save_plan"):
                return {"error":"不支持的操作"}
            uid = key+str(uuid.UUID(r["id"]))
            return await self._once(uid, lambda: self._task_write(key, r, uid))

    async def _task_write(self, key, r, uid):
        op = r["op"]
        tid = r.get("task", "")
        t = self.orch.get_task_detail(tid) if tid else None
        if op=="save_plan":
            result = write_plan(self.orch.db,r)
        elif op=="delete":
            if not t or not self.orch.db.delete_task_record(tid,int(r["version"])):
                return {"error":"任务尚未结束或已更新，请刷新后再删除"}
            result = {"message":"两端任务记录已删除","task":""}
        elif op=="run":
            prompt = r["prompt"].strip()
            if not 0<len(prompt)<=5000:
                return {"error":"请输入 1 至 5000 字"}
            extra=str(r.get("extra","")).strip()
            if len(extra)>5000:
                return {"error":"补充要求最多 5000 字"}
            try:
                paths = attachments.uploaded(self.path.parent, key, r.get("files", []))
                rec = self.orch.create_task(prompt=prompt,extra_input=extra,attachments=paths)
            except (ValueError, OSError) as exc:
                return {"error":str(exc)}
            self.orch.launch_task_background(rec["task_id"])
            result = {"message":"任务已提交","task":rec["task_id"]}
        else:
            states = {"rollback":["running","paused","waiting_approval"],"approve":["waiting_approval"],"pause":["running"],"continue":["paused"],
                      "stop":["running","queued","paused","waiting_approval"]}
            if not t or t["task_id"]!=tid or t["version"]!=r["version"] or t["status"] not in states[op]:
                return {"error":"任务已变化，请刷新后再操作"}
            if op=="approve":
                res = await self.orch.approve_task(tid,source="mobile")
            elif op=="rollback":
                res = await self.orch.rollback_task(tid,source="mobile")
            elif op=="stop":
                res = await self.orch.force_stop_task(tid)
            else:
                if self.orch._find_target_task_id(explicit_hint=tid)!=tid:
                    return {"error":"无法定位任务"}
                res = await self.orch.handle_remote_command(ParsedRemoteCommand("intervene",op,target_task_id=tid),uid)
            result = {"message" if res.get("ok") else "error":res.get("message") or "已处理"}
        self.changes += 1
        return result


@router.get("")
async def status(request:Request):
    return request.app.state.mobile.status()


@router.post("")
async def update(request:Request, body:dict):
    m = request.app.state.mobile
    op = body["op"]
    if op=="issue":
        m.issue()
    elif op=="off":
        await m.stop()
        m.write("DELETE FROM devices",())
        m.devices.clear()
    elif op in ("grant_admin","remove_admin","read_only") and body.get("key") in m.devices:
        key=body["key"]
        level={"grant_admin":2,"remove_admin":1,"read_only":0}[op]
        m.write("UPDATE devices SET control=? WHERE id=?",(level,key))
        m.devices[key]=level
    elif op=="revoke":
        m.write("DELETE FROM devices WHERE id=?",(body["key"],))
        m.devices.pop(body["key"],None)
    elif op in ("view","control","deny") and m.pending and m.pending[0]==body.get("key"):
        m.decide(op!="deny",op=="control")
    else:
        raise HTTPException(409,"请刷新配对状态")
    return m.status()


@router.get("/changes")
async def changes(request: Request):
    from app.workflow_service import revision
    m = request.app.state.mobile
    return dict(changes=m.changes, online=any(time.monotonic()-m.seen.get(key,-100)<25 for key in m.devices), admin=m.admin_changes, revision=revision(m.orch.db.list_workflow_slots()))
