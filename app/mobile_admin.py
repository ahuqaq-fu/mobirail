"""Restricted, typed operations for desktop-authorized administrators."""
from urllib.parse import urlsplit

from fastapi import HTTPException
from app import schemas
from app.config import APP_VERSION, VENDOR_PRESETS
from app.routers import agents, settings, system, ntfy, workflows
from app.workflow_service import catalog, revision


def fail(message):
    raise HTTPException(400, message)


def safe_url(value, require_tls=True):
    raw = str(value or "").strip().rstrip("/")
    u = urlsplit(raw)
    if (not u.hostname or u.username is not None or u.password is not None or u.query or
            u.fragment or "\\" in raw or any(c.isspace() for c in raw) or
            not (u.scheme=="https" or (not require_tls and u.scheme=="http" and
                 u.hostname in ("localhost","127.0.0.1","::1")))):
        fail("请使用不带凭据和查询参数的 HTTPS 地址，HTTP 仅限本机")
    return raw


def display_url(value):
    try:
        return safe_url(value,False)
    except (HTTPException,ValueError):
        return ""


def public_agent(a):
    cfg=a["endpoint_config"]
    return dict(id=a["agent_id"], name=a["display_name"], kind=a["adapter_type"],
                status=a["status"], hasKey=bool(a.get("key_ref")), tested=bool(a["last_test_ok"]),
                caps=a["capabilities"], version=a["updated_at"],
                url=display_url(cfg.get("base_url")), model=cfg.get("model_name") or "",
                provider=cfg.get("provider") or "", timeout=cfg.get("timeout_sec") or 60,
                health=cfg.get("health_path") if "?" not in str(cfg.get("health_path")) else "")


class Administration:
    def __init__(self, app):
        from starlette.requests import Request
        self.request=Request({"type":"http","app":app,"headers":[]})
        self.state=app.state
        self.discovered={}

    def preferences(self):
        db=self.state.db
        n=self.state.ntfy
        status=n.get_public_status()
        return dict(view=db.get_setting("view_mode","pipeline"),theme=db.get_setting("ui_theme","comic"),
                    coordinator=db.get_setting("coordinator_agent_id","builtin_dsh"),
                    notify=status["enabled"], connected=status["listener_connected"],
                    server=display_url(n.config.get("server_url")),pin=n.is_pin_configured(),
                    out=status["out_topic_masked"], inbound=status["in_topic_masked"],
                    ntfyVersion=n.config.get("updated_at",""))

    def overview(self):
        opts=self.preferences()
        _,skills=catalog(self.state.db)
        return dict(version=APP_VERSION,agents=[public_agent(a) for a in self.state.db.list_agents()],
                    settings=opts,revision=revision(opts),
                    skills=[dict(id=k,name=v["name"]) for k,v in skills.items()],
                    presets=[{k:p.get(k) for k in ("name","base_url","model_name","default_capabilities")}
                             for p in VENDOR_PRESETS if p.get("base_url")])

    async def read(self, r):
        op=r["action"]
        if op=="home":
            return self.overview()
        if op=="discover":
            data=await agents.discover_local(self.request,[])
            picks={}
            for group in ("official_clis","dedicated_tools","local_models"):
                for a in data[group]:
                    if not a["already_registered"]:
                        picks[revision(a)]=a
            self.discovered=picks
            return dict(found=[dict(id=k,name=a["display_name"],kind=a["adapter_type"]) for k,a in picks.items()],
                        downloaded=[str(x.get("model_name","")) for x in data["downloaded_models"][:100]])
        if op=="ports":
            info=await system.scan_ports(self.request)
            return dict(ports=[dict(name=s.guessed_name,url=s.base_url) for s in info.services if not s.already_registered])
        if op=="models":
            url=safe_url(r["url"],False)
            key=r.get("secret") or None
            if key and not url.startswith("https://"):
                fail("携带密钥需要 HTTPS")
            if r.get("agent") and not key:
                a=self.lookup(r)
                if a["adapter_type"]!="official_api" or url!=display_url(a["endpoint_config"].get("base_url")):
                    fail("变更地址后请提供新密钥")
                if a["key_ref"]:
                    safe_url(url)
                    key=self.state.security.get_secret(a["key_ref"])
            result=await agents.fetch_models(schemas.FetchModelsRequest(base_url=url,api_key=key))
            return dict(models=result.models[:500] if result.ok else [])
        if op=="skill":
            path=self.skill(r)
            text=(await workflows.get_skill_content(self.request,path))["content"]
            if len(text)>60000:
                fail("说明书超过手机编辑上限")
            return dict(text=text,version=revision(text))
        fail("不支持的查询")

    def skill(self,r):
        _,skills=catalog(self.state.db)
        if r["skill"] not in skills:
            fail("技能不存在，请刷新")
        return skills[r["skill"]]["skill_path"]

    def lookup(self,r):
        a=self.state.db.get_agent(r["agent"])
        if not a or a["updated_at"]!=r.get("version"):
            fail("执行器有变化，请刷新后重试")
        if a["status"]=="busy":
            fail("执行器正在使用中")
        return a

    async def write(self,r):
        op=r["action"]
        req=self.request
        db=self.state.db
        if op=="import":
            a=self.discovered.get(r["item"])
            if not a:
                fail("请重新扫描电脑")
            if any(x["adapter_type"]==a["adapter_type"] and all(x["endpoint_config"].get(k)==a["endpoint_config"].get(k)
                    for k in ("command_path","base_url","model_name")) for x in db.list_agents()):
                fail("该工具已接入")
            await agents.create_agent(schemas.AgentCreateRequest(**a),req)
            return "已接入本机工具"
        if op=="skill_save":
            path=self.skill(r)
            if revision((await workflows.get_skill_content(req,path))["content"])!=r["version"]:
                fail("电脑上的技能已更新，请重新打开")
            await workflows.update_skill_content(workflows.SkillContentUpdateRequest(skill_path=path,content=r["text"]),req)
            return "岗位说明书已保存"
        if op=="preferences":
            if r["revision"]!=revision(self.preferences()):
                fail("设置有变化，请重新打开")
            payload=schemas.SettingsUpdateRequest(ui_theme=r["theme"],view_mode=r["view"])
            await system.switch_dsh_coordinator(system.DshCoordinatorSwitchRequest(agent_id=r["coordinator"]),req)
            await settings.update_settings(payload,req)
            return "系统设置已保存"
        if op=="notify":
            if r["revision"]!=revision(self.preferences()):
                fail("通知设置有变化，请刷新")
            url=safe_url(r["server"],False)
            if url!=self.preferences()["server"] and not (r.get("out") and r.get("inbound")):
                fail("更换服务器须填写两条新频道")
            await ntfy.update_ntfy_config(schemas.NtfyConfigUpdateRequest(enabled=r["enabled"],server_url=url,
                    out_topic=r.get("out") or None,in_topic=r.get("inbound") or None),req)
            return "通知设置已保存"
        if op=="pin":
            await ntfy.update_ntfy_pin(schemas.NtfyPinUpdateRequest(pin=r["secret"]),req)
            return "指令口令已更新"
        if op=="reset":
            await ntfy.reset_ntfy_topics(req)
            return "已切换到新频道。请重新订阅，并取消旧频道订阅。"
        if op=="notify_test":
            result=await ntfy.send_ntfy_test(req)
            return "通知已提交至 ntfy，请在手机上确认是否收到。" if result.get("ok") else "未能发送，请检查通知设置"
        a=None if op=="create" else self.lookup(r)
        aid=a["agent_id"] if a else None
        if op=="test":
            key=self.state.security.get_secret(a["key_ref"]) if a.get("key_ref") else None
            adapter=agents.build_adapter(a["adapter_type"],a["endpoint_config"],api_key=key)
            test=await adapter.test_connection()
            db.update_test_result(aid,ok=test.ok,message="连接成功" if test.ok else "连接失败")
            return ("连接正常" if test.ok else "连接失败")+f" · {test.latency_ms} ms"
        if op=="toggle":
            status="idle" if a["status"]=="disabled" else "disabled"
            await agents.patch_agent_status(aid,schemas.AgentStatusPatchRequest(status=status),req)
            return "已启用" if status=="idle" else "已停用"
        if op=="remove":
            if db.get_setting("coordinator_agent_id","builtin_dsh")==aid or any(
                s["bound_agent_id"]==aid or any(b.get("agent_id")==aid for b in s["bots"])
                for s in db.list_workflow_slots()):
                fail("请先解除工作流或协调员绑定")
            await agents.delete_agent(aid,req)
            return "已删除执行器及关联密钥"
        if op=="clear":
            ref=a["key_ref"]
            if ref:
                self.state.security.delete_secret(ref)
                if self.state.security.get_secret(ref):
                    fail("凭据库清除失败")
                from app.database import _utc_now
                with db.connect() as conn:
                    conn.execute("UPDATE agent_registry SET key_ref=NULL,last_test_ok=0,last_test_msg='',updated_at=? WHERE agent_id=? AND key_ref=?",(_utc_now(),aid,ref))
            return "已清除密钥"
        if op not in ("create","edit","rotate"):
            fail("不支持的管理操作")
        kind=a["adapter_type"] if a else r["kind"]
        cfg=dict(a["endpoint_config"]) if a else {}
        secret=(r.get("secret") or "").strip()
        if secret and (kind!="official_api" or len(secret)>2048):
            fail("请检查密钥长度与执行器类型")
        if op=="rotate":
            if not secret:
                fail("请输入新密钥")
            safe_url(cfg.get("base_url"))
            await agents.update_agent(aid,schemas.AgentUpdateRequest(api_key=secret),req)
            db.update_test_result(aid,ok=False,message="密钥已修改，请重新测试")
            return "密钥已更新"
        if kind in ("official_api","local_http"):
            url=safe_url(r["url"],False)
            if a and a.get("key_ref") and not secret and url!=display_url(cfg.get("base_url")):
                fail("变更地址必须重新输入密钥")
            if secret or (a and a.get("key_ref")):
                safe_url(url)
            cfg.update(base_url=url,model_name=r.get("model",""))
            if kind=="local_http":
                cfg["health_path"]=r.get("health","")
        elif kind=="web_playwright":
            from app.adapters.web_playwright import WEB_AI_PROVIDERS
            provider=r["provider"]
            if provider not in WEB_AI_PROVIDERS:
                fail("请选择受支持的网页平台")
            cfg.update(provider=provider,base_url=WEB_AI_PROVIDERS[provider]["url"])
        elif kind!="cli_mcp" or not a:
            fail("命令行工具请通过本机发现接入")
        cfg["timeout_sec"]=int(r["timeout"])
        args=dict(display_name=r["name"].strip(),capabilities=r["caps"],endpoint_config=cfg,api_key=secret or None)
        if a:
            await agents.update_agent(aid,schemas.AgentUpdateRequest(**args),req)
            db.update_test_result(aid,ok=False,message="配置已修改，请重新测试")
        else:
            await agents.create_agent(schemas.AgentCreateRequest(adapter_type=kind,**args),req)
        return "执行器已保存"
