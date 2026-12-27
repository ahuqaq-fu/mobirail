@file:Suppress("DEPRECATION")
package net.mobirail.mobile
import android.app.Activity
import android.os.Bundle
import android.hardware.Camera
import android.view.*
import android.widget.*
import android.content.pm.PackageManager
import computer.iroh.*
import com.google.zxing.*
import com.google.zxing.common.HybridBinarizer
import com.google.zxing.qrcode.QRCodeReader
import kotlinx.coroutines.*
import java.net.URI
import org.json.JSONObject
import org.json.JSONArray
import android.graphics.Color
import android.graphics.drawable.GradientDrawable
import android.app.AlertDialog
import java.util.UUID

class Main : Activity(), SurfaceHolder.Callback {
    val scope = MainScope()
    lateinit var info: TextView
    lateinit var view: SurfaceView
    lateinit var again: Button
    lateinit var scan: Button
    var camera: Camera? = null
    var busy = false
    var host: EndpointAddr? = null
    var endpoint: Endpoint? = null
    internal val prefs by lazy { getSharedPreferences("paired",MODE_PRIVATE) }
    private val key by lazy {
        val store=java.security.KeyStore.getInstance("AndroidKeyStore").apply{load(null)}
        val alias="linklab-identity"
        val wrapping=store.getKey(alias,null) as? javax.crypto.SecretKey ?:
            javax.crypto.KeyGenerator.getInstance("AES","AndroidKeyStore").run {
                init(android.security.keystore.KeyGenParameterSpec.Builder(alias,3)
                    .setBlockModes("GCM").setEncryptionPaddings("NoPadding").build())
                generateKey()
            }
        val cipher=javax.crypto.Cipher.getInstance("AES/GCM/NoPadding")
        val saved=prefs.getString("wrapped",null)
        if(saved==null){
            val raw=ByteArray(32).also{java.security.SecureRandom().nextBytes(it)}
            cipher.init(1,wrapping)
            val enc=cipher.iv+cipher.doFinal(raw)
            check(prefs.edit().putString("wrapped",android.util.Base64.encodeToString(enc,2)).commit())
            raw
        }else{
            val enc=android.util.Base64.decode(saved,2)
            cipher.init(2,wrapping,javax.crypto.spec.GCMParameterSpec(128,enc,0,12))
            cipher.doFinal(enc,12,enc.size-12)
        }
    }
    var shortId = ""
    override fun onRequestPermissionsResult(code:Int,p:Array<out String>,r:IntArray){
        if(r.firstOrNull()==0) startCamera() else info.text="扫码需要相机权限，请在设置中允许"
    }
    override fun surfaceCreated(h:SurfaceHolder){if(scanning)startCamera()}
    override fun surfaceChanged(h:SurfaceHolder,f:Int,w:Int,k:Int){}
    override fun surfaceDestroyed(h:SurfaceHolder){stopCamera()}
    override fun onPause(){stopCamera();active=false;super.onPause()}
    override fun onResume(){super.onResume();active=true;if(scanning)startCamera()}
    fun stopCamera(){camera?.setPreviewCallback(null);camera?.release();camera=null}
    fun startCamera(){
        if(busy || camera!=null || !view.holder.surface.isValid || checkSelfPermission("android.permission.CAMERA")!=0)return
        info.text="将二维码放在取景框中央"
        try {
            val c=Camera.open()
            camera=c
            c.setDisplayOrientation(c.cameraInfoAngle())
            c.setPreviewDisplay(view.holder)
            val params=c.parameters
            if("continuous-picture" in params.supportedFocusModes)params.focusMode="continuous-picture"
            c.parameters=params
            val size=c.parameters.previewSize
            var last=0L
            c.setPreviewCallback { data,_ ->
                val now=android.os.SystemClock.elapsedRealtime()
                if(now-last>350 && !busy && camera===c){
                    last=now
                    val source=PlanarYUVLuminanceSource(data,size.width,size.height,0,0,size.width,size.height,false)
                    val text=try{QRCodeReader().decode(BinaryBitmap(HybridBinarizer(source))).text}catch(_:Exception){null}
                    if(text!=null && text.startsWith("mobirail:1:")){
                        stopCamera()
                        pair(text)
                    }
                }
            }
            c.startPreview()
        }catch(e:Exception){stopCamera();info.text="相机启动失败，请检查权限后重试"}
    }
    fun Camera.cameraInfoAngle():Int {
        val p=Camera.CameraInfo()
        Camera.getCameraInfo(0,p)
        return p.orientation
    }

    var scanning=false
    var active=false
    var control=false
    var selected=""
    lateinit var drawer:HistoryDrawer
    lateinit var board:Board
    lateinit var deck:Deck
    fun polling()=poll?.isActive==true
    val panels by lazy { Admin(this) }
    private var poll:Job?=null
    fun stopPoll(){
        if(poll?.isActive==true){
            poll?.cancel();busy=false;again.isEnabled=true;scan.isEnabled=true
        }
        poll=null
    }
    var admin=false
    fun connected() { info.text="●  电脑已连接  ·  "+(if(admin)"管理员" else if(control)"可控制" else "只读");info.setTextColor(Color.rgb(27,122,61)) }
    lateinit var content:LinearLayout
    lateinit var scroll:ScrollView
    val ink=Color.rgb(32,33,36)
    val teal=Color.rgb(24,92,197)
    fun dp(n:Int)=(resources.displayMetrics.density*n).toInt()
    // Central spacing guard for stacked native controls, including newly added actions.
    fun column():LinearLayout=object:LinearLayout(this@Main){
        init{orientation=VERTICAL}
        override fun onViewAdded(child:View){
            super.onViewAdded(child)
            val i=indexOfChild(child)
            if(i<=0)return
            val prior=getChildAt(i-1)
            if(child !is Button && prior !is Button)return
            if(child is CompoundButton || prior is CompoundButton)return
            val before=prior.layoutParams as LinearLayout.LayoutParams
            val after=child.layoutParams as LinearLayout.LayoutParams
            after.topMargin=maxOf(after.topMargin,dp(10)-before.bottomMargin)
        }
    }
    private fun LinearLayout.actionRow(item:View){
        addView(item,LinearLayout.LayoutParams(-1,-2).apply{topMargin=dp(12)})
    }
    fun row()=LinearLayout(this).apply{orientation=LinearLayout.HORIZONTAL}
    fun fill()=LinearLayout.LayoutParams(-1,0,1f)
    fun bg(c:Int)=GradientDrawable().apply{setColor(c);cornerRadius=dp(13).toFloat();if(c==Color.WHITE)setStroke(dp(1),Color.rgb(229,231,235))}
    fun label(s:String,size:Int=15,c:Int=ink)=TextView(this).apply{
        text=s;textSize=size.toFloat();setTextColor(c);setPadding(dp(5),dp(5),dp(5),dp(5))
        if(size>=19) setTypeface(typeface,1)
    }
    fun button(s:String,color:Int=teal,f:()->Unit)=Button(this).apply{
        stateListAnimator=null;elevation=0f;text=s;isAllCaps=false;textSize=14f;setTextColor(Color.WHITE);background=bg(color)
        minHeight=dp(48);minimumHeight=dp(48);minWidth=0;minimumWidth=0
        setPadding(dp(12),dp(6),dp(12),dp(6))
        setOnClickListener{stopPoll();if(!busy)f()}
    }
    fun card():LinearLayout{
        val v=column().apply{background=bg(Color.WHITE);setPadding(dp(13),dp(10),dp(13),dp(14))}
        content.addView(v,LinearLayout.LayoutParams(-1,-2).apply{bottomMargin=dp(12)})
        return v
    }
    override fun onCreate(saved:Bundle?){
        super.onCreate(saved)
        window.statusBarColor=Color.WHITE
        window.navigationBarColor=window.statusBarColor
        window.decorView.systemUiVisibility=View.SYSTEM_UI_FLAG_LIGHT_STATUS_BAR or View.SYSTEM_UI_FLAG_LIGHT_NAVIGATION_BAR
        val root=column().apply{setBackgroundColor(Color.WHITE)}
        root.setOnApplyWindowInsetsListener{v,i->
            val gutter=dp(if(resources.configuration.screenWidthDp<360)12 else 16)
            v.setPadding(gutter+i.systemWindowInsetLeft,i.systemWindowInsetTop+dp(4),gutter+i.systemWindowInsetRight,i.systemWindowInsetBottom+dp(6));i
        }
        val bar=row().apply{gravity=Gravity.CENTER_VERTICAL}
        bar.addView(label("☰",23).apply{
            gravity=Gravity.CENTER;contentDescription="历史任务";minWidth=dp(48);minHeight=dp(48)
            setOnClickListener{if(board.ready && !scanning)drawer.open()}
        },LinearLayout.LayoutParams(-2,-2).apply{marginEnd=dp(8)})
        bar.addView(label("MobiRail",19),LinearLayout.LayoutParams(0,-2,1f))
        scan=button("扫码配对",Color.rgb(240,245,255)){showScan()}.apply{setTextColor(teal);textSize=14f}
        bar.addView(scan)
        root.addView(bar)
        info=label("正在连接电脑",13,teal)
        root.addView(info)
        content=column()
        scroll=ScrollView(this).apply{isVerticalScrollBarEnabled=false;setPadding(0,0,0,dp(12));addView(content)}
        root.addView(scroll,fill())
        view=SurfaceView(this).apply{visibility=View.GONE}
        root.addView(view,fill())
        again=button("刷新任务"){if(scanning && !prefs.contains("ticket"))showScan() else reload()}
        root.actionRow(again)
        board=Board(this,root)
        drawer=HistoryDrawer(this,root)
        board.mount()
        setContentView(drawer)
        view.holder.addCallback(this)
        if(prefs.contains("ticket")) reload() else showScan()
        scope.launch{
            while(isActive){
                delay(8000)
                if(active && !deck.swiping() && !editing && !busy && !scanning && prefs.contains("ticket"))reload(true)
            }
        }
    }
    fun showScan(){
        board.hide()
        scanning=true
        scroll.visibility=View.GONE
        view.visibility=View.VISIBLE
        again.text=if(prefs.contains("ticket"))"返回任务" else "重新打开相机"
        if(checkSelfPermission("android.permission.CAMERA")!=PackageManager.PERMISSION_GRANTED)
            requestPermissions(arrayOf("android.permission.CAMERA"),1)
        else startCamera()
    }
    fun showTasks(){
        scanning=false
        stopCamera()
        view.visibility=View.GONE
        scroll.visibility=View.VISIBLE
        again.text="刷新任务"
    }
    fun pair(qr:String){
        val parts=qr.split(":")
        if(parts.size!=4 || !parts[3].matches(Regex("[a-zA-Z0-9_-]{32}"))){showScan();return}
        selected=""
        taskFiles.clear();deck.reset();panels.clear();endpoint?.close();endpoint=null
        fetch(JSONObject().put("op","pair").put("code",parts[3]),parts[2])
    }
    fun reload(auto:Boolean=false){
        val req=JSONObject().put("op",if(selected.isBlank())"list" else "detail").put("task",selected)
        fetch(req,null,auto)
    }
    suspend fun exchange(ep:Endpoint,dest:EndpointAddr,req:JSONObject,silent:Boolean=false):JSONObject{
        val pairing=req.getString("op")=="pair"
        for(i in 1..4){
            try{
                val conn=withTimeout(12000){ep.connect(dest,"mobirail/tasks/1".toByteArray())}
                try{
                    require(conn.remoteId().toBytes().contentEquals(dest.id().toBytes()))
                    val stream=withTimeout(9000){
                        val stream=conn.openBi()
                        stream.send().writeAll(req.toString().toByteArray())
                        stream.send().finish()
                        stream
                    }
                    if(pairing)info.text="请在电脑核对编号 "+shortId+" 并选择权限"
                    val bytes=withTimeout(if(pairing || req.optString("op").startsWith("manage"))90000L else 22000L){stream.recv().readToEnd(1048576u)}
                    return withContext(Dispatchers.Default){JSONObject(bytes.decodeToString())}
                }finally{conn.close(0L,byteArrayOf())}
            }catch(e:Exception){
                currentCoroutineContext().ensureActive()
                if(i==4 || silent)throw e
                info.text="正在重连 · 第 "+(i+1)+" 次"
                delay(700)
            }
        }
        error("timeout")
    }
    fun fetch(req:JSONObject,ticket:String?=null,auto:Boolean=false){
        if(!auto)stopPoll()
        if(busy)return
        showTasks()
        busy=true
        again.isEnabled=false
        scan.isEnabled=false
        if(!auto){info.setTextColor(teal);info.text="正在连接电脑…"}
        if(ticket!=null){board.reset();content.removeAllViews()}
        val task=scope.launch{
            try{
                IrohAndroid.installAndroidContext(applicationContext)
                val dest=EndpointTicket.fromString(ticket?:requireNotNull(prefs.getString("ticket",null))).endpointAddr()
                val url=requireNotNull(dest.relayUrl())
                val uri=URI(url)
                require(uri.scheme=="https" && uri.host.trimEnd('.').endsWith(".relay.n0.iroh.link") && uri.port == -1 && dest.directAddresses().isEmpty())
                val ep=endpoint?:Endpoint.bind(EndpointOptions(secretKey=key,relayMode=RelayMode.customFromUrls(listOf(url)))).also{endpoint=it}
                shortId=ep.id().toBytes().take(6).joinToString(""){"%02x".format(it)}
                var data=if(auto)withTimeout(12000){exchange(ep,dest,req,true)} else exchange(ep,dest,req)
                if(data.optBoolean("gone")){
                    selected=""
                    Toast.makeText(this@Main,"未找到这条任务，已返回任务列表。",Toast.LENGTH_SHORT).show()
                    data=exchange(ep,dest,JSONObject().put("op","list"))
                }
                if(data.has("error")){
                    if(ticket!=null){ep.close();endpoint=null}
                    info.text=data.optString("error")
                    if(req.optString("op")=="run"){
                        Toast.makeText(this@Main,info.text,Toast.LENGTH_LONG).show()
                        return@launch
                    }
                    deck.reset();panels.clear();board.hide();content.removeAllViews()
                    selected=""
                    return@launch
                }
                if(ticket!=null)prefs.edit().putString("ticket",ticket).apply()
                if(data.has("plan")){
                    control=data.optBoolean("control")
                    info.text="已连接 · 工作流"
                    editPlan(data.getJSONObject("plan"))
                    return@launch
                }
                if(data.has("message")){
                    if(req.optString("op")=="run"){taskFiles.clear();prefs.edit().remove("draft").remove("extra").remove("dispatch").apply()}
                    Toast.makeText(this@Main,data.optString("message"),Toast.LENGTH_LONG).show()
                    selected=data.optString("task",selected)
                    data=exchange(ep,dest,JSONObject().put("op",if(selected=="")"list" else "detail").put("task",selected))
                }
                if(data.has("error")){info.text=data.optString("error");selected="";return@launch}
                if(control!=data.optBoolean("control") || admin!=data.optBoolean("adminAccess")){deck.reset();panels.clear()}
                control=data.optBoolean("control")
                admin=data.optBoolean("adminAccess")
                connected()
                if(data.has("tasks")){board.show(data);panels.warm()}
                else {
                    val y=if(auto)scroll.scrollY else 0
                    board.hide()
                    content.removeAllViews()
                    detailPage(data)
                    scroll.post{scroll.scrollTo(0,y)}
                }
            }catch(e:Exception){
                if(!isActive)return@launch
                if(ticket!=null){endpoint?.close();endpoint=null}
                board.select(0)
                info.text="同步失败，请检查两端网络和电脑上的 mobirail，再点刷新。"
            }finally{if(isActive){busy=false;again.isEnabled=true;scan.isEnabled=true}}
        }
        if(auto)poll=task
    }
    fun state(s:String)=mapOf("queued" to "排队中","running" to "执行中","waiting_approval" to "待审批","paused" to "已暂停","completed" to "已完成","succeeded" to "已完成","failed" to "失败","stopped" to "已停止","cancelled" to "已取消")[s]?:s
    override fun onBackPressed(){
        if(drawer.opened){drawer.close();return}
        activeOptions?.let{it.collapse();return}
        if(deck.index!=0){if(!busy)deck.back();return}
        if(busy)return
        if(scanning && prefs.contains("ticket")){showTasks();reload()}
        else if(selected.isNotEmpty()){selected="";reload()}
        else super.onBackPressed()
    }
    fun detailPage(data:JSONObject){
        val t=data.getJSONObject("task")
        val status=t.getString("status")
        content.addView(button("‹ 历史任务",Color.rgb(241,245,251)){drawer.open()}.apply{setTextColor(teal)},
            LinearLayout.LayoutParams(-1,-2).apply{bottomMargin=dp(12)})
        val v=card()
        v.addView(label(state(status),21,teal))
        val stages=data.optJSONArray("steps")?:JSONArray()
        val step=data.optInt("step")
        if(step>0)v.addView(label("第 $step / "+stages.length()+" 步 · "+stages.optString(step-1),14,teal))

        v.addView(label(data.optString("prompt"),16).apply{background=bg(Color.rgb(240,245,255));setPadding(dp(14),dp(12),dp(14),dp(12));setTextIsSelectable(true)})
        data.optJSONArray("filenames")?.let{names->
            for(i in 0 until names.length())v.addView(label("附件 · "+names.getString(i),14,teal))
        }
        if(data.optString("extra").isNotBlank())v.addView(label(data.optString("extra")))
        data.optString("summary").takeIf{it.isNotBlank() && it!=data.optString("result")}?.let{v.addView(label(it))}
        if(control){
            val actions=when(status){
                "running"->listOf("pause" to "暂停任务")
                "paused"->listOf("continue" to "继续任务")
                "waiting_approval"->listOf("approve" to "批准并继续")
                else->emptyList()
            }
            val narrow=resources.configuration.screenWidthDp<350 || resources.configuration.fontScale>1.15f
            val bar=if(narrow)column() else row()
            for((op,name) in actions)bar.addView(button(name){confirm(t,op,name)})
            if(actions.isNotEmpty()||status=="queued")bar.addView(button("停止任务",Color.rgb(159,54,40)){confirm(t,"stop","停止任务")})
            if(!narrow)for(i in 0 until bar.childCount)bar.getChildAt(i).layoutParams=LinearLayout.LayoutParams(0,-2,1f).apply{if(i>0)marginStart=dp(10)}
            if(bar.childCount>0)v.actionRow(bar)
            if(actions.isNotEmpty() && data.optInt("step")>1)v.actionRow(button("返回上一步",ink){confirm(t,"rollback","将重新执行上一步，继续吗")})
            v.actionRow(button("再次提问"){compose(data.optString("prompt"),data.optString("extra"))})
            if(terminal(status))v.actionRow(button("删除任务记录",Color.WHITE){
                confirm(t,"delete","两端的任务、日志和审批记录将被删除，无法恢复。已生成的文件保留。确认删除")
            }.apply{setTextColor(Color.rgb(162,47,36));elevation=0f})
        }
        if(stages.length()>0){
            val progress=card();progress.addView(label("执行进度",19))
            for(i in 0 until stages.length()){
                val done=i+1<step || status in listOf("completed","succeeded")
                val marker=if(done)"✓" else if(i+1==step)"●" else "○"
                progress.addView(label(marker+"   "+stages.getString(i)+(if(!done && i+1==step)" · "+state(status) else ""),15,if(i+1==step && status=="failed")Color.rgb(193,54,24) else if(done || i+1==step)teal else ink))
            }
        }
        val result=data.optString("result")
        if(result.isNotBlank()){
            val r=card()
            r.addView(label("任务成果",19))
            if(data.optBoolean("truncated"))r.addView(label("仅显示前 6 万字符，完整成果请在电脑导出。",14,Color.rgb(175,58,17)))
            r.addView(label(result).apply{setTextIsSelectable(true)})
            r.actionRow(button("复制成果",ink){
                val clip=getSystemService(CLIPBOARD_SERVICE) as android.content.ClipboardManager
                clip.setPrimaryClip(android.content.ClipData.newPlainText("任务成果",result))
                info.text="已复制当前成果"
            })
            r.actionRow(button(if(data.optBoolean("truncated"))"保存当前内容" else "保存为 Markdown"){exportText=result;startActivityForResult(android.content.Intent("android.intent.action.CREATE_DOCUMENT").apply{
                type="text/markdown";addCategory("android.intent.category.OPENABLE");putExtra("android.intent.extra.TITLE",selected+".md")},7)})
        }
        val logs=data.getJSONArray("logs")
        val l=card()
        l.addView(label("执行记录 · 最近 12 条",16))
        for(i in logs.length()-1 downTo 0)l.addView(label(logs.getString(i)))
        if((0 until logs.length()).any{logs.getString(it).endsWith("…")})l.addView(label("完整记录请在电脑查看",13,teal))
    }
    var exportText=""
    override fun onActivityResult(code:Int,result:Int,data:android.content.Intent?){
        super.onActivityResult(code,result,data)
        if(code!=7){taskFiles.picked(code,result,data);return}
        if(result==RESULT_OK)try{
            require(exportText.isNotEmpty())
            requireNotNull(contentResolver.openOutputStream(requireNotNull(data?.data))).use{it.write(exportText.toByteArray())}
            info.text="已保存"
        }catch(e:Exception){info.text="保存失败，请重试"}
        exportText=""
    }
    fun confirm(t:JSONObject,op:String,name:String){
        AlertDialog.Builder(this).setTitle(name+"？").setMessage(t.getString("task_id")+" · "+state(t.getString("status")))
            .setNegativeButton("取消",null).setPositiveButton("确认"){_,_->
                fetch(JSONObject().put("op",op).put("task",t.getString("task_id")).put("version",t.getInt("version")).put("id",UUID.randomUUID().toString()))
            }.show()
    }
    var activeOptions:OptionField?=null
    val taskFiles by lazy{TaskFiles(this)}
    var editing=false
    fun terminal(s:String)=s in setOf("completed","stopped","failed","cancelled","succeeded")
    fun field(h:String,value:String="",limit:Int=80)=EditText(this).apply{
        hint=h;setText(value);setSelection(value.length);gravity=Gravity.TOP
        filters=arrayOf(android.text.InputFilter.LengthFilter(limit))
    }
    fun compose(seed:String?=null,more:String?=null){
        editing=true
        val box=column().apply{setPadding(dp(18),dp(8),dp(18),dp(8))}
        val draft=prefs.getString("draft","").orEmpty()
        val extra=prefs.getString("extra","").orEmpty()
        val prompt=field("输入任务，或添加参考文件…",seed?:draft,5000).apply{minLines=4;maxLines=10}
        val notes=field("补充要求或参考材料（可不填）",more?:extra,5000).apply{maxLines=6}
        prompt.apply{
            background=bg(Color.rgb(246,247,249));setTextColor(ink);setHintTextColor(Color.rgb(95,99,104))
            setPadding(dp(16),dp(14),dp(16),dp(14));minLines=3;maxLines=7;textSize=16f
        }
        box.addView(prompt,LinearLayout.LayoutParams(-1,-2).apply{bottomMargin=dp(10)})
        val toggle=label(if(notes.text.isEmpty())"＋ 补充要求" else "收起补充要求",14,teal).apply{
            minHeight=dp(48);gravity=Gravity.CENTER_VERTICAL
            setOnClickListener{
                val open=notes.visibility!=View.VISIBLE
                notes.visibility=if(open)View.VISIBLE else View.GONE
                text=if(open)"收起补充要求" else if(notes.text.isBlank())"＋ 补充要求" else "查看补充要求 · 已填写"
                if(open)notes.requestFocus() else prompt.requestFocus()
            }
        }
        notes.visibility=if(notes.text.isEmpty())View.GONE else View.VISIBLE
        box.addView(toggle)
        box.addView(notes)

        if(seed!=null)taskFiles.clear()
        taskFiles.mount(box)
        val progress=label("",14,teal)
        box.addView(progress)
        var job:Job?=null
        var sent=false
        fun remember(){
            val a=prompt.text.toString();val b=notes.text.toString()
            val save=prefs.edit()
            if(a!=prefs.getString("draft","") || b!=prefs.getString("extra",""))save.remove("dispatch")
            save.putString("draft",a).putString("extra",b).apply()
        }
        val dialog=AlertDialog.Builder(this).setTitle("今天要完成什么？").setView(ScrollView(this).apply{addView(box)})
            .setNegativeButton("留作草稿",null).setPositiveButton("开始执行",null).create()
        dialog.setOnDismissListener{editing=false;taskFiles.detach();if(!sent){job?.cancel();remember();board.restoreDraft()}}
        dialog.show()
        dialog.window?.apply{
            setGravity(Gravity.BOTTOM)
            setLayout(ViewGroup.LayoutParams.MATCH_PARENT,ViewGroup.LayoutParams.WRAP_CONTENT)
            setBackgroundDrawable(GradientDrawable().apply{
                setColor(Color.WHITE)
                val radius=dp(22).toFloat()
                cornerRadii=floatArrayOf(radius,radius,radius,radius,0f,0f,0f,0f)
            })
        }
        val submitButton=dialog.getButton(-1)
        submitButton.apply{
            background=bg(teal);setTextColor(Color.WHITE);minHeight=dp(48)
            setPadding(dp(18),dp(8),dp(18),dp(8))
        }
        dialog.getButton(-2).apply{
            setTextColor(teal);minHeight=dp(48)
            (layoutParams as? ViewGroup.MarginLayoutParams)?.let{it.marginEnd=dp(10);layoutParams=it}
        }
        dialog.getButton(-1).setOnClickListener{
            if(prompt.text.isBlank()){prompt.error="请先填写任务";return@setOnClickListener}
            remember()
            val id=prefs.getString("dispatch",null)?:UUID.randomUUID().toString()
            prefs.edit().putString("dispatch",id).apply()
            if(!taskFiles.ready()){progress.text="正在读取附件，请稍候";return@setOnClickListener}
            val req=JSONObject().put("op","run").put("id",id).put("prompt",prompt.text.toString()).put("extra",notes.text.toString())
            if(taskFiles.empty()){
                sent=true;dialog.dismiss();fetch(req)
                return@setOnClickListener
            }
            val submit=dialog.getButton(-1)
            submit.isEnabled=false;prompt.isEnabled=false;notes.isEnabled=false
            dialog.getButton(-2).text="取消发送"
            job=scope.launch{
                try{
                    req.put("files",taskFiles.send{progress.text=it})
                    ensureActive()
                    sent=true;dialog.dismiss();fetch(req)
                }catch(_:Exception){
                    if(isActive)progress.text="附件未传完，任务未提交。请检查文件权限、连接和电脑空间后重试。"
                }finally{
                    submit.isEnabled=true;prompt.isEnabled=true;notes.isEnabled=true
                    dialog.getButton(-2).text="留作草稿"
                }
            }
        }
        prompt.requestFocus()
        dialog.window?.setSoftInputMode(WindowManager.LayoutParams.SOFT_INPUT_STATE_ALWAYS_VISIBLE or WindowManager.LayoutParams.SOFT_INPUT_ADJUST_RESIZE)
    }

    fun objects(array:JSONArray)=MutableList(array.length()){array.getJSONObject(it)}
    fun editPlan(plan:JSONObject){
        editing=true
        val steps=objects(plan.getJSONArray("slots"))
        val agents=objects(plan.getJSONArray("agents")).map{it.getString("id") to it.getString("name")}
        val skills=objects(plan.getJSONArray("skills")).map{it.getString("id") to it.getString("name")}
        val box=column().apply{setPadding(0,0,0,dp(8))}
        val initial=JSONArray(steps).toString()
        val dlg=deck.push("工作流与分工",box,if(control)"保存分工" else null,tab=1)
        fun render(changed:Boolean=true){
            if(changed)deck.dirty=JSONArray(steps).toString()!=initial
            box.removeAllViews()
            box.addView(label(if(control)"长按岗位标题拖动排序 · 保存后对新任务生效" else "当前设备仅可查看",13))
            val list=column()
            box.addView(list)
            val drag=RoleDrag(this,list){from,to->
                steps.add(to,steps.removeAt(from))
                render(true)
            }
            steps.forEachIndexed{i,s->
                val section=column().apply{setPadding(0,0,0,dp(12))}
                list.addView(section)
                val unit=column().apply{
                    background=bg(Color.WHITE)
                    setPadding(dp(12),dp(4),dp(12),dp(12))
                }
                section.addView(unit)
                val title=s.optString("role_name")
                val peers=objects(s.optJSONArray("bots")?:JSONArray())
                val header=row().apply{gravity=Gravity.CENTER_VERTICAL;minimumHeight=dp(48)}
                header.addView(label("${i+1}. "+title,18).apply{setTypeface(typeface,1)},LinearLayout.LayoutParams(0,-2,1f))
                val mode=when{
                    !s.optBoolean("enabled")->"已停用"
                    s.optBoolean("ask_popup")->"完成后审批"
                    else->"自动继续"
                }
                header.addView(label(mode,13,teal))
                if(control)drag.bind(header,i,title)
                unit.addView(header)
                val members=column()
                if(peers.isNotEmpty()){
                    members.background=bg(Color.rgb(241,247,255)).apply{setStroke(dp(1),Color.rgb(166,197,237))}
                    members.setPadding(dp(6),dp(5),dp(6),dp(6))
                    members.addView(label("并行 · ${peers.size+1} 个分工",13,teal))
                }
                fun member(duty:String,id:String,defaultName:String){
                    val who=agents.find{it.first==id}?.second?:if(id.isBlank() || id=="null")defaultName else "执行器已失效"
                    val compact=resources.configuration.screenWidthDp<350 || resources.configuration.fontScale>1.15f
                    val line=if(compact)column() else row().apply{gravity=Gravity.CENTER_VERTICAL}
                    fun cell(text:String,color:Int,weight:Float){
                        line.addView(label(text,14,color),if(compact)LinearLayout.LayoutParams(-1,-2) else LinearLayout.LayoutParams(0,-2,weight))
                    }
                    if(peers.isNotEmpty())cell(duty,ink,1f)
                    cell(who,teal,1.5f)
                    members.addView(line)
                }
                member("岗位主责",s.optString("bound_agent_id"),"自动匹配")
                for(peer in peers){
                    members.addView(View(this).apply{setBackgroundColor(Color.rgb(211,227,245))},LinearLayout.LayoutParams(-1,dp(1)))
                    member(if(peer.optString("mode")=="auto")"自动分工" else peer.optString("duty"),peer.optString("agent_id"),"沿用岗位执行器")
                }
                unit.addView(members)
                val bar=row().apply{setPadding(0,dp(8),0,0)}
                fun action(title:String,color:Int=ink,click:()->Unit){
                    val item=button(title,color){if(!deck.reordering)click()}.apply{
                        if(color==Color.WHITE)setTextColor(ink)
                        minimumWidth=0;minWidth=0;textSize=14f
                        setPadding(dp(2),dp(6),dp(2),dp(6))
                        minHeight=dp(48);minimumHeight=dp(48)
                    }
                    bar.addView(item,LinearLayout.LayoutParams(0,-2,1f).apply{
                        if(bar.childCount>0)leftMargin=dp(8)
                    })
                }
                action(if(control)"编辑" else "查看",teal){editStep(s,agents,skills){render()}}
                if(control){
                    if(steps.size>1)action("移除",Color.WHITE){
                        AlertDialog.Builder(this).setMessage("移除「$title」及其全部分工？")
                            .setNegativeButton("取消",null).setPositiveButton("移除"){_,_->steps.removeAt(i);render()}.show()
                    }
                }
                unit.addView(bar)
            }
            if(control && steps.size<50)box.addView(button("添加步骤",ink){
                val s=JSONObject().put("role_name","").put("enabled",true).put("timeout_skip_sec",180)
                    .put("required_capabilities",JSONArray().put("text")).put("bots",JSONArray())
                editStep(s,agents,skills){steps.add(s);render()}
            })
        }
        render(false)
        if(control)dlg.primary.setOnClickListener{
            if(deck.reordering)return@setOnClickListener
            if(steps.none{it.optBoolean("enabled")}){Toast.makeText(this,"请至少启用一步",Toast.LENGTH_SHORT).show();return@setOnClickListener}
            deck.dirty=false;dlg.dismiss();panels.clear()
            fetch(JSONObject().put("op","save_plan").put("revision",plan.getString("revision"))
                .put("id",UUID.randomUUID().toString()).put("slots",JSONArray(steps)))
        }
    }
    fun editStep(s:JSONObject,agents:List<Pair<String,String>>,skills:List<Pair<String,String>>,done:()->Unit){
        val box=column().apply{setPadding(dp(20),dp(12),dp(20),dp(16));showDividers=LinearLayout.SHOW_DIVIDER_MIDDLE;dividerDrawable=GradientDrawable().apply{setSize(1,dp(8))}}
        val name=field("岗位名称",s.optString("role_name"))
        box.addView(name)
        fun toggle(text:String,on:Boolean)=CheckBox(this).apply{this.text=text;isChecked=on;box.addView(this)}
        val enabled=toggle("启用此步骤",s.optBoolean("enabled"))
        val approval=toggle("完成后等待审批",s.optBoolean("ask_popup"))
        val timeout=field("等待秒数",s.optInt("timeout_skip_sec",180).toString(),4).apply{inputType=2}
        box.addView(label("审批等待时间（秒） · 超时后自动继续。填 0 则一直等待批准。"));box.addView(timeout)
        fun choice(parent:LinearLayout,label:String,items:List<Pair<String,String>>,id:String):()->String{
            val options=mutableListOf("" to label)
            options.addAll(items)
            if(id!="" && id!="null" && items.none{it.first==id})options.add(id to "原绑定不可用，请重选")
            return this.options(parent,options,id)
        }
        val team=column().apply{background=bg(Color.WHITE);setPadding(dp(12),dp(10),dp(12),dp(10))}
        box.addView(team)
        team.addView(label("岗位主责",16))
        val lead=choice(team,"按能力自动匹配",agents,s.optString("bound_agent_id"))
        box.addView(label("岗位说明书"))
        val skill=choice(box,"不挂载技能",skills,s.optString("skill"))
        box.addView(label("所需能力"))
        val capLabels=mapOf("text" to "文本","reasoning" to "推理","coding" to "编程","vision" to "图像","desktop" to "桌面","routing" to "调度","reporting" to "汇报")
        val caps=capLabels.mapValues{(id,title)->toggle(title,s.getJSONArray("required_capabilities").toString().contains("\""+id+"\""))}
        val helpers=column()
        class Member(val duty:EditText,val agent:()->String,val mode:OptionField)
        val bots=mutableListOf<Member>()
        fun addBot(b:JSONObject){
            if(bots.size>=8)return
            val group=column().apply{setPadding(0,dp(8),0,dp(10))}
            group.addView(label("并行成员 · 执行器",15))
            val agent=choice(group,"沿用岗位执行器",agents,b.optString("agent_id"))
            val duty=field("例如：核对数据，列出差异和依据",b.optString("duty"),500)
            val hint=label("",13,teal)
            fun describe(mode:String){
                duty.visibility=if(mode=="custom")View.VISIBLE else View.GONE
                hint.text=if(mode=="custom")"只负责你写的内容，自动分工会避开这部分。" else "主责根据任务、上游结果和岗位说明拆分工作，保留手动指定的职责。所有成员完成后一起交给下一岗。"
            }
            group.addView(label("职责安排",15))
            val mode=OptionField(this,listOf("auto" to "自动分工 · 沿用工作流","custom" to "自定义职责"),b.optString("mode",if(b.optString("duty").isBlank())"auto" else "custom")){describe(it)}
            group.addView(mode,LinearLayout.LayoutParams(-1,-2))
            group.addView(hint)
            group.addView(duty)
            describe(mode.selected())
            val item=Member(duty,agent,mode)
            bots.add(item)
            if(control)group.addView(button("移除此分工",ink){bots.remove(item);helpers.removeView(group)})
            helpers.addView(group)
        }
        team.addView(helpers)
        objects(s.optJSONArray("bots")?:JSONArray()).forEach{addBot(it)}
        if(control)team.addView(button("添加并行分工"){
            if(bots.size>=8)Toast.makeText(this,"每个岗位最多添加 8 项分工",Toast.LENGTH_SHORT).show()
            else addBot(JSONObject())
        })
        else {
            fun disable(v:View){v.isEnabled=false;if(v is ViewGroup)for(i in 0 until v.childCount)disable(v.getChildAt(i))}
            disable(box)
        }
        val dlg=deck.push("步骤安排",box,if(control)"确定" else null)
        if(control)dlg.primary.setOnClickListener{
            val limit=timeout.text.toString().toIntOrNull()
            val required=caps.filterValues{it.isChecked}.keys
            if(name.text.isBlank() || limit==null || limit !in 0..3600 || required.isEmpty() || bots.any{it.mode.selected()=="custom" && it.duty.text.isBlank()}){
                Toast.makeText(this,when{ name.text.isBlank()->"请填写岗位名称";limit==null || limit !in 0..3600->"审批等待时间请输入 0 到 3600 之间的整数";required.isEmpty()->"请选择至少一项能力";else->"请填写自定义职责，或改用自动分工" },Toast.LENGTH_LONG).show()
                return@setOnClickListener
            }
            val entries=JSONArray()
            for(item in bots)entries.put(JSONObject().put("mode",item.mode.selected()).put("duty",if(item.mode.selected()=="custom")item.duty.text.toString().trim() else "").put("agent_id",item.agent().ifBlank{null}))
            s.put("role_name",name.text.toString().trim()).put("enabled",enabled.isChecked)
                .put("ask_popup",approval.isChecked).put("require_approval",approval.isChecked)
                .put("timeout_skip_sec",limit).put("skill",skill()).put("bound_agent_id",lead().ifBlank{null})
                .put("required_capabilities",JSONArray(required)).put("bots",entries)
            dlg.dismiss();done()
        }
    }
    override fun onDestroy(){scope.cancel();endpoint?.close();super.onDestroy()}
}
