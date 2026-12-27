package net.mobirail.mobile

import android.app.AlertDialog
import android.view.*
import android.widget.*
import android.text.InputType
import computer.iroh.EndpointTicket
import kotlinx.coroutines.*
import org.json.JSONObject
import org.json.JSONArray
import java.util.UUID

class Admin(private val main:Main) {
    private var data=JSONObject()
    private val lists=mutableMapOf<Boolean,Pair<LinearLayout,TextView>>()
    private val status get()=lists.getValue(main.deck.index==3).second
    private val kinds=mapOf("official_api" to "API","local_http" to "本机服务","web_playwright" to "网页端","cli_mcp" to "CLI")
    private fun say(text:String){Toast.makeText(main,text,Toast.LENGTH_LONG).show()}
    private fun stack()=main.column().apply{setPadding(main.dp(16),main.dp(14),main.dp(16),main.dp(14))}
    private fun add(parent:LinearLayout,title:String,action:()->Unit){
        parent.addView(main.button(title){if(!main.busy)action()},LinearLayout.LayoutParams(-1,-2).apply{bottomMargin=main.dp(16)})
    }
    private fun menu(title:String,entries:List<String>,choose:(Int)->Unit){
        if(entries.isEmpty()){say("没有可选项目");return}
        val rows=main.column()
        val page=main.deck.push(title,rows)
        entries.forEachIndexed{i,text->
            val row=main.label(text+"    ›",16).apply{
                background=main.bg(android.graphics.Color.WHITE)
                setPadding(main.dp(16),main.dp(17),main.dp(16),main.dp(17))
                setOnClickListener{
                    if(!main.busy){
                        if(title=="选择模型")page.dismiss()
                        choose(i)
                    }
                }
            }
            rows.addView(row,LinearLayout.LayoutParams(-1,-2).apply{bottomMargin=main.dp(12)})
        }
    }
    private fun confirm(text:String,yes:()->Unit){
        AlertDialog.Builder(main).setMessage(text).setNegativeButton("取消",null).setPositiveButton("确定"){_,_->if(!main.busy)yes()}.show()
    }
    private fun form(title:String,fields:LinearLayout,submit:(Deck.Page)->Unit){
        fields.background=main.bg(android.graphics.Color.WHITE)
        val d=main.deck.push(title,fields,"保存",secure=true)
        d.primary.setOnClickListener{if(!main.busy)submit(d)}
    }
    private fun secret(h:String,limit:Int=2048)=main.field(h,"",limit).apply{
        inputType=InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_PASSWORD
        setSingleLine(true);isSaveEnabled=false;importantForAutofill=View.IMPORTANT_FOR_AUTOFILL_NO_EXCLUDE_DESCENDANTS
        imeOptions=imeOptions or android.view.inputmethod.EditorInfo.IME_FLAG_NO_PERSONALIZED_LEARNING
    }
    private fun select(parent:LinearLayout,items:List<Pair<String,String>>,initial:String):()->String{
        return main.options(parent,items,initial)
    }
    private fun target(a:JSONObject)=JSONObject().put("agent",a.getString("id")).put("version",a.getString("version"))
    private var cache:JSONObject?=null
    private var plan:JSONObject?=null
    private var synced=0L
    private var loading:Job?=null
    private var planning:Job?=null
    private var waiting:TextView?=null
    private val opened get()=lists.isNotEmpty()
    fun clear(reset:Boolean=true){
        if(reset){lists.clear();waiting=null;main.deck.drop(2);main.deck.drop(3)}

        loading?.cancel();planning?.cancel()
        cache=null;plan=null;synced=0
        data=JSONObject()
    }
    private suspend fun read(op:String):JSONObject{
        val dest=EndpointTicket.fromString(requireNotNull(main.prefs.getString("ticket",null))).endpointAddr()
        val query=JSONObject().put("op",op)
        if(op=="manage")query.put("action","home")
        return withTimeout(12000){main.exchange(requireNotNull(main.endpoint),dest,query,true)}
    }
    fun warm(){
        val now=android.os.SystemClock.elapsedRealtime()
        if(synced!=0L && now-synced<60000)return
        synced=now
        if(main.admin)load()
        loadPlan()
    }
    private fun loadPlan(){
        if(planning?.isActive==true)return
        planning=main.scope.launch{
            try{
                val r=read("workflow")
                ensureActive()
                val previous=plan?.optString("revision")
                plan=r.optJSONObject("plan")
                if(plan==null)error("workflow")
                if(waiting!=null || previous!=plan?.optString("revision") && main.deck.hasPlan()){
                    waiting=null
                    main.deck.replacePlan{workflow()}
                }
            }catch(e:Exception){
                if(isActive)waiting?.text="暂时无法同步工作流，请确认电脑在线后重试。"
            }
        }
    }
    fun workflow(){
        plan?.let{main.editPlan(JSONObject(it.toString()));return}
        val info=main.label("首次同步工作流…")
        waiting=info
        val page=main.deck.push("工作流与分工",info,"重试",tab=1)
        page.primary.setOnClickListener{info.text="正在同步工作流…";loadPlan()}
        loadPlan()
    }
    private fun load(){
        if(loading?.isActive==true)return
        loading=main.scope.launch{
            try{
                val r=read("manage")
                ensureActive()
                cache=r.optJSONObject("admin")
                if(cache==null){
                    data=JSONObject()
                    if(opened)render()
                    error("home")
                }
                if(opened)render()
            }catch(e:Exception){
                lists.values.forEach{it.second.text=if(cache==null)"电脑暂不可用，点刷新重试" else "暂时离线 · 显示上次同步内容"}
            }
        }
    }
    private fun request(action:String,args:JSONObject=JSONObject(),write:Boolean=false,done:(JSONObject)->Unit={}){
        if(main.busy)return
        main.busy=true
        status.text="正在提交…"
        args.put("op",if(write)"manage_write" else "manage").put("action",action)
        if(write)args.put("id",UUID.randomUUID().toString())
        main.scope.launch{
            var refresh=false
            try{
                val dest=EndpointTicket.fromString(requireNotNull(main.prefs.getString("ticket",null))).endpointAddr()
                val result=main.exchange(requireNotNull(main.endpoint),dest,args)
                if(result.has("error")){
                    status.text=result.getString("error");say(status.text.toString())
                }else if(opened || write){
                    val payload=result.getJSONObject("admin")
                    status.text=payload.optString("notice","已同步")
                    if(payload.has("notice"))say(status.text.toString())
                    done(payload)
                    refresh=write
                }
            }catch(e:Exception){
                if(isActive){status.text="连接未完成，请刷新核对保存状态";say(status.text.toString())}
            }finally{
                args.remove("secret");main.busy=false
                if(refresh){main.deck.switch(main.deck.index);clear(false);warm();if(opened)render()}
                if(!opened && isActive && !main.scanning)main.reload()
            }
        }
    }
    fun open(settingsPage:Boolean=false){
        val box=main.column()
        val hint=main.label("",14,main.teal)
        lists[settingsPage]=box to hint
        val page=main.deck.push(if(settingsPage)"设置" else "接入管理",box,"刷新",tab=if(settingsPage)3 else 2)
        page.primary.setOnClickListener{hint.text="正在同步…";load()}
        renderList(settingsPage,box,hint)
        if(cache==null)load()
    }
    private fun render(){
        lists.forEach{(settings,pair)->renderList(settings,pair.first,pair.second)}
    }
    private fun renderList(settings:Boolean,box:LinearLayout,status:TextView){
            val d=cache
            if(d!=null)data=d
            box.removeAllViews();box.addView(status)
            status.text=if(d!=null)"上次同步的配置" else "首次同步中…"
            status.setPadding(main.dp(4),0,0,main.dp(12))
            if(settings){
                fun entry(title:String,desc:String,local:Boolean=false,action:()->Unit){
                    val v=stack().apply{background=main.bg(android.graphics.Color.WHITE)}
                    v.addView(main.label(title,19))
                    v.addView(main.label(desc,14,main.teal))
                    v.setOnClickListener{
                        if(d==null && !local){say("需要先同步电脑配置");load()}
                        else if(!main.busy)action()
                    }
                    box.addView(v,LinearLayout.LayoutParams(-1,-2).apply{bottomMargin=main.dp(14)})
                }
                entry("已连接的电脑","查看配对信息    ›",true){
                    main.deck.push("配对信息",main.label("本机编号 "+main.shortId+" · 管理员"))
                }
                entry("执行器与密钥","接入执行器、更换接口密钥    ›",true){
                    main.deck.go(2)
                }
                entry("工作流设置","全局协调员、岗位说明书    ›"){
                    menu("工作流设置",listOf("全局协调员","岗位说明书")){if(it==0)preferences() else skills()}
                }
                entry("通知与指令","ntfy 频道、指令口令（PIN）    ›"){notifications()}
                entry("显示设置","电脑视图与主题    ›"){preferences()}
                return
            }
            if(d==null)return
            add(box,"本机发现与其他接入"){create()}
            add(box,"接入 API"){agentForm(JSONObject().put("kind","official_api"),false)}
            add(box,"网页端接入"){
                menu("选择网页服务",listOf("Gemini","ChatGPT","Claude","DeepSeek","Kimi")){i->
                    val provider=listOf("gemini","chatgpt","claude","deepseek","kimi")[i]
                    val known=main.objects(data.getJSONArray("agents")).firstOrNull{
                        it.optString("kind")=="web_playwright" && it.optString("provider")==provider
                    }
                    if(known!=null)agentActions(known)
                    else agentForm(JSONObject().put("kind","web_playwright").put("provider",provider)
                        .put("name",listOf("Gemini","ChatGPT","Claude","DeepSeek","Kimi")[i]+" 网页"),false)
                }
            }
            box.addView(main.label("网页账号在配对电脑上登录。检查连接仅确认通道状态，问答请在电脑实测。",14,main.teal))
            val agents=main.objects(d.getJSONArray("agents"))
            box.addView(main.label("模型与账号 · "+agents.size+" 项配置",18))
            for(a in agents){
                val state=when(a.optString("status")){"busy"->"忙碌";"disabled"->"已停用";"cooldown"->"冷却中";else->if(a.optBoolean("tested"))"连接检查通过" else "空闲"}
                val key=if(a.optBoolean("hasKey"))" · 已设置接口密钥" else ""
                val group=stack().apply{background=main.bg(android.graphics.Color.WHITE)}
                val model=a.optString("model").takeIf{it.isNotBlank() && it!="null"}
                if(model!=null)group.addView(main.label("配置模型 · "+model,14))
                group.addView(main.label(kinds[a.getString("kind")].orEmpty()+" · "+state+key,13,main.teal))
                group.addView(main.button(a.getString("name")+"   ›",android.graphics.Color.rgb(246,247,249)){agentActions(a)}.apply{setTextColor(main.ink);gravity=android.view.Gravity.START or android.view.Gravity.CENTER_VERTICAL},LinearLayout.LayoutParams(-1,-2).apply{topMargin=main.dp(10)})
                box.addView(group,LinearLayout.LayoutParams(-1,-2).apply{topMargin=main.dp(14)})
            }
    }
    private fun agentActions(a:JSONObject){
        val name=a.getString("name")
        val items=mutableListOf("编辑配置","检查连接",if(a.optString("status")=="disabled")"启用" else "停用")
        if(a.optString("kind")=="official_api")items.add("设置或替换接口密钥")
        if(a.optBoolean("hasKey"))items.add("清除接口密钥")
        items.add("删除执行器")
        menu(name,items){i->
            when(val label=items[i]){
                "编辑配置"->agentForm(a,true)
                "检查连接"->confirm("测试 $name 的连接？可能调用模型或打开电脑端工具。"){request("test",target(a),true)}
                "启用","停用"->confirm("$label $name？"){request("toggle",target(a),true)}
                "设置或替换接口密钥"->{
                    val v=stack()
                    v.addView(main.label(a.optString("url")))
                    val field=secret("输入新接口密钥")
                    v.addView(field)
                    form(name,v){dlg->
                        if(field.text.isBlank()){field.error="请输入密钥";return@form}
                        request("rotate",target(a).put("secret",field.text.toString()),true){dlg.dismiss()}
                        field.text.clear()
                    }
                }
                "清除接口密钥"->confirm("从电脑凭据库清除 $name 的密钥？需要重新填写才能恢复。"){request("clear",target(a),true)}
                "删除执行器"->confirm("从电脑删除 $name 和关联密钥？"){request("remove",target(a),true)}
            }
        }
    }
    private fun create(){
        menu("接入方式",listOf("电脑自动发现 · CLI 及本地模型","扫描电脑本机服务","厂商预设","自定义API","本机 HTTP 服务","网页端 AI")){i->
            when(i){
                0->request("discover"){d->
                    val found=main.objects(d.getJSONArray("found"))
                    val files=d.getJSONArray("downloaded")
                    if(files.length()>0)say("另有 "+files.length()+" 个已下载模型尚未启动")
                    menu("电脑可接入的工具",found.map{it.optString("name")}){j->
                        confirm("接入 "+found[j].getString("name")+"？"){request("import",JSONObject().put("item",found[j].getString("id")),true)}
                    }
                }
                1->request("ports"){d->
                    val ports=main.objects(d.getJSONArray("ports"))
                    menu("可用服务",ports.map{it.getString("name")+" "+it.getString("url")}){j->agentForm(ports[j].put("kind","local_http"),false)}
                }
                2->{
                    val presets=main.objects(data.getJSONArray("presets"))
                    menu("选择厂商",presets.map{it.optString("name")}){j->
                        val p=presets[j]
                        agentForm(JSONObject().put("kind","official_api").put("name",p.optString("name")).put("model",p.optString("model_name"))
                            .put("url",p.optString("base_url")).put("caps",p.optJSONArray("default_capabilities")),false)
                    }
                }
                else->agentForm(JSONObject().put("kind",listOf("official_api","local_http","web_playwright")[i-3]),false)
            }
        }
    }
    private fun agentForm(a:JSONObject,edit:Boolean){
        val kind=a.getString("kind");val v=stack()
        val name=main.field("执行器名称",a.optString("name"))
        val url=main.field("接口地址",a.optString("url"),1024)
        val model=main.field("模型代号",a.optString("model"),256)
        val health=main.field("健康检查路径",if(a.isNull("health"))"" else a.optString("health"),256)
        val timeout=main.field("超时秒数",a.optInt("timeout",60).toString(),3).apply{inputType=2}
        val key=secret(if(a.optBoolean("hasKey"))"已有接口密钥，留空保留" else "接口密钥")
        v.addView(name)
        if(kind=="official_api" || kind=="local_http"){v.addView(url);v.addView(model)}
        if(kind=="local_http")v.addView(health)
        if(kind=="official_api"){
            v.addView(key)
            add(v,"获取模型列表"){
                val payload=if(edit)target(a) else JSONObject()
                confirm("向 "+url.text.toString()+" 请求模型列表？"){
                    request("models",payload.put("url",url.text.toString()).put("secret",key.text.toString())){d->
                        val arr=d.getJSONArray("models")
                        val names=List(arr.length()){arr.getString(it)}
                        menu("选择模型",names){i->model.setText(names[i])}
                    }
                }
            }
        }
        val provider=if(kind=="web_playwright")select(v,listOf("gemini","chatgpt","claude","deepseek","kimi").map{it to it},a.optString("provider")) else null
        v.addView(main.label("执行超时（3 至 600 秒）"));v.addView(timeout)
        v.addView(main.label("支持能力"))
        val current=a.optJSONArray("caps")?:JSONArray().put("text")
        val caps=mapOf("text" to "文本","reasoning" to "推理","coding" to "编程","vision" to "图像","desktop" to "桌面","routing" to "调度","reporting" to "汇报").mapValues{(id,title)->
            CheckBox(main).apply{text=title;isChecked=(0 until current.length()).any{current.getString(it)==id};v.addView(this)}
        }
        form(if(edit)"编辑执行器" else "接入执行器",v){dlg->
            val enabled=caps.filterValues{it.isChecked}.keys
            val seconds=timeout.text.toString().toIntOrNull()
            if(name.text.isBlank() || seconds==null || seconds !in 3..600 || enabled.isEmpty()){say("请检查名称、超时和能力");return@form}
            val payload=if(edit)target(a) else JSONObject().put("kind",kind)
            payload.put("name",name.text.toString()).put("timeout",seconds).put("caps",JSONArray(enabled))
                .put("url",url.text.toString()).put("model",model.text.toString()).put("health",health.text.toString())
                .put("provider",provider?.invoke()).put("secret",key.text.toString())
            request(if(edit)"edit" else "create",payload,true){dlg.dismiss()}
            key.text.clear()
        }
    }
    private fun preferences(){
        val v=stack();val revision=data.getString("revision");val cfg=data.getJSONObject("settings")
        v.addView(main.label("电脑视图"))
        val view=select(v,listOf("pipeline" to "流水线","developer" to "开发者"),cfg.optString("view"))
        v.addView(main.label("电脑主题"))
        val theme=select(v,listOf("comic" to "漫画","minimal" to "极简"),cfg.optString("theme"))
        v.addView(main.label("全局协调员"))
        val agents=main.objects(data.getJSONArray("agents"))
        val coord=select(v,listOf("builtin_dsh" to "内置协调员")+agents.map{it.getString("id") to it.getString("name")},cfg.optString("coordinator"))
        form("系统设置",v){dlg->
            request("preferences",JSONObject().put("revision",revision).put("view",view()).put("theme",theme()).put("coordinator",coord()),true){dlg.dismiss()}
        }
    }
    private fun notifications(){
        val revision=data.getString("revision");val cfg=data.getJSONObject("settings")
        menu("通知管理",listOf("配置服务器和频道",if(cfg.optBoolean("pin"))"替换指令口令（PIN）" else "设置指令口令（PIN）","发送测试通知","重置频道")){i->
            val v=stack()
            when(i){
                0->{
                    val enabled=CheckBox(main).apply{text="启用 ntfy";isChecked=cfg.optBoolean("notify")}
                    v.addView(enabled)
                    v.addView(main.label(if(cfg.optBoolean("connected"))"监听已连接" else "监听未连接"))
                    val server=main.field("服务器 HTTPS 地址",cfg.optString("server"),512)
                    val out=secret("汇报频道 · 留空保留",128);val inbound=secret("指令频道 · 留空保留",128)
                    v.addView(server);v.addView(main.label("汇报 "+cfg.optString("out")+" · 指令 "+cfg.optString("inbound")))
                    v.addView(out);v.addView(inbound)
                    form("通知配置",v){dlg->request("notify",JSONObject().put("revision",revision)
                        .put("server",server.text.toString()).put("enabled",enabled.isChecked).put("out",out.text.toString()).put("inbound",inbound.text.toString()),true){dlg.dismiss()}}
                }
                1->{
                    val pin=secret("4 到 32 位口令",32);v.addView(pin)
                    form("指令口令（PIN）",v){dlg->request("pin",JSONObject().put("secret",pin.text.toString()),true){dlg.dismiss()};pin.text.clear()}
                }
                2->confirm("向当前汇报频道发送测试消息？"){request("notify_test",write=true)}
                3->confirm("重置两个通知频道？其他订阅需要重新绑定。"){request("reset",write=true)}
            }
        }
    }
    private fun skills(){
        val items=main.objects(data.getJSONArray("skills"))
        menu("岗位说明书",items.map{it.getString("name")}){i->
            val id=items[i].getString("id")
            request("skill",JSONObject().put("skill",id)){d->
                val v=stack()
                val input=main.field("说明书内容",d.getString("text"),60000).apply{minLines=6;setSelection(0)}
                v.addView(input)
                form(items[i].getString("name"),v){dlg->
                    confirm("覆盖电脑上的这份岗位说明书？"){
                        request("skill_save",JSONObject().put("skill",id).put("version",d.getString("version")).put("text",input.text.toString()),true){dlg.dismiss()}
                    }
                }
            }
        }
    }
}
