package net.mobirail.mobile

import android.view.*
import android.widget.*
import android.app.AlertDialog
import android.graphics.*
import org.json.JSONObject

class Board(val a:Main,root:LinearLayout) {
    val panel=PanelState()
    private val nav=object:LinearLayout(a){
        var position=0f
        private val paint=Paint(Paint.ANTI_ALIAS_FLAG).apply{color=Color.rgb(232,237,245)}
        init{orientation=HORIZONTAL;background=a.bg(Color.WHITE);setWillNotDraw(false)}
        override fun onDraw(canvas:Canvas){
            super.onDraw(canvas)
            val w=width/4f
            val d=a.dp(5).toFloat()
            canvas.drawRoundRect(w*position+d,d,w*(position+1)-d,height-d,d*2,d*2,paint)
        }
    }
    var ready=false
    val homeVisible get()=welcome.parent!=null
    private val history=ScrollView(a)
    private val welcome=a.column().apply{
        gravity=Gravity.CENTER
        addView(a.label("今天想完成什么？",25).apply{
            gravity=Gravity.CENTER
            setTextColor(a.teal)
        })
    }
    private val input=a.field("给 MobiRail 发消息",limit=5000).apply{
        background=null;minHeight=a.dp(52);maxLines=5;textSize=17f
        gravity=Gravity.CENTER_VERTICAL;setTextColor(a.ink);setHintTextColor(Color.rgb(95,99,104))
        setPadding(a.dp(14),a.dp(10),a.dp(14),a.dp(8))
    }
    fun restoreDraft(){
        val s=a.prefs.getString("draft","").orEmpty()
        if(input.text.toString()!=s){input.setText(s);input.setSelection(s.length)}
    }
    private val create=a.column().apply{
        background=a.bg(Color.rgb(241,244,249)).apply{cornerRadius=a.dp(26).toFloat()}
        setPadding(a.dp(6),a.dp(4),a.dp(6),a.dp(6))
        addView(input)
        val tools=a.row().apply{gravity=Gravity.CENTER_VERTICAL}
        fun tool(name:String,desc:String,run:()->Unit)=a.label(name,if(name.length==1)22 else 14).apply{
            contentDescription=desc;minHeight=a.dp(48);minWidth=a.dp(48);gravity=Gravity.CENTER
            setOnClickListener{a.stopPoll();if(!a.busy)run()}
        }
        tools.addView(tool("＋","附件和补充要求"){a.compose()})
        tools.addView(tool("工作流","工作流"){a.deck.go(1)},LinearLayout.LayoutParams(-2,-2).apply{marginStart=a.dp(10)})
        tools.addView(View(a),LinearLayout.LayoutParams(0,1,1f))
        tools.addView(tool("↑","发送"){
            val text=input.text.toString()
            if(text.isBlank())input.requestFocus()
            else if(!a.taskFiles.empty() || !a.prefs.getString("extra","").isNullOrBlank())a.compose()
            else{
                val id=a.prefs.getString("dispatch",null)?:java.util.UUID.randomUUID().toString()
                a.prefs.edit().putString("dispatch",id).apply()
                a.getSystemService(android.view.inputmethod.InputMethodManager::class.java).hideSoftInputFromWindow(windowToken,0)
                a.fetch(JSONObject().put("op","run").put("id",id).put("prompt",text).put("extra",""))
            }
        }.apply{background=a.bg(a.teal).apply{cornerRadius=a.dp(24).toFloat()};setTextColor(Color.WHITE)})
        addView(tools,LinearLayout.LayoutParams(-1,-2).apply{topMargin=a.dp(10)})
    }
    fun mount(){
        val sheet=a.drawer.sheet
        val top=a.row().apply{gravity=Gravity.CENTER_VERTICAL}
        fun link(s:String,run:()->Unit)=a.label(s,15,a.teal).apply{
            minHeight=a.dp(48);minWidth=a.dp(48);gravity=Gravity.CENTER;setOnClickListener{a.stopPoll();if(!a.busy)run()}
        }
        top.addView(link("＋  新对话"){a.drawer.close();if(a.selected.isNotEmpty()){a.selected="";a.reload()}else input.requestFocus()},weight())
        top.addView(link("×"){a.drawer.close()}.apply{contentDescription="关闭侧栏";textSize=23f},LinearLayout.LayoutParams(-2,-2).apply{marginStart=a.dp(10)})
        sheet.addView(top,space())
        val body=a.column();body.addView(header);body.addView(list);body.addView(empty)
        history.addView(body);sheet.addView(history,a.fill())
        val links=a.row()
        listOf("工作流","模型","设置").forEachIndexed{i,title->
            links.addView(link(title){a.drawer.close();a.selected="";showHome();a.deck.go(i)},weight().apply{if(i>0)marginStart=a.dp(8)})
        }
        sheet.addView(links,space(0).apply{topMargin=a.dp(10)})
        restoreDraft()
        input.addTextChangedListener(object:android.text.TextWatcher{
            override fun beforeTextChanged(s:CharSequence?,start:Int,count:Int,after:Int){}
            override fun onTextChanged(s:CharSequence?,start:Int,before:Int,count:Int){}
            override fun afterTextChanged(s:android.text.Editable?){
                if(s.toString()!=a.prefs.getString("draft",""))a.prefs.edit().putString("draft",s.toString()).remove("dispatch").apply()
            }
        })
    }
    private val header=a.column()
    private val list=a.column()
    private val empty=a.label("",15).apply{gravity=Gravity.CENTER;setPadding(0,a.dp(50),0,a.dp(50))}
    private val chips=a.row()
    private val rendered=mutableMapOf<String,String>()
    private val cards=mutableMapOf<String,LinearLayout>()
    private var tasks=listOf<JSONObject>()
    private val muted=Color.rgb(95,99,104)
    private val red=Color.rgb(197,34,31)
    private fun weight(w:Float=1f)=LinearLayout.LayoutParams(0,-2,w)
    private fun space(h:Int=10)=LinearLayout.LayoutParams(-1,-2).apply{bottomMargin=a.dp(h)}
    private var query=""
    private var archive=false
    private val store=a.getSharedPreferences("board-local",0)
    private fun pinned(id:String)=store.getBoolean("pin:$id",false)
    private fun archived(id:String)=store.getBoolean("archive:$id",false)
    private fun menu(t:JSONObject){
        val id=t.getString("id")
        val options=mutableListOf(if(pinned(id))"取消置顶" else "置顶")
        if(a.terminal(t.getString("status")))options.add(if(archived(id))"取消归档" else "归档到本机")
        if(a.control && a.terminal(t.getString("status")))options.add("删除任务记录")
        AlertDialog.Builder(a).setItems(options.toTypedArray()){_,i->
            when(options[i]){
                "删除任务记录"->a.confirm(JSONObject(t.toString()).put("task_id",id),"delete","两端的记录将被删除，无法恢复。不会删除成果文件。确认删除？")
                "置顶","取消置顶"->store.edit().putBoolean("pin:$id",!pinned(id)).apply()
                else->store.edit().putBoolean("archive:$id",!archived(id)).apply()
            }
            render(false)
        }.show()
    }
    private var lastY=0
    private var generation=0
    init {
        val title=a.row().apply{gravity=Gravity.CENTER_VERTICAL}
        val heading=a.label("最近任务",17).apply{maxLines=2;ellipsize=android.text.TextUtils.TruncateAt.END}
        val compact=a.resources.configuration.screenWidthDp<360 || a.resources.configuration.fontScale>1.2f
        if(compact){header.addView(heading);title.gravity=Gravity.END} else title.addView(heading,weight())
        fun action(name:String,run:()->Unit)=a.label(name,13,a.teal).apply{
            minWidth=a.dp(48);minHeight=a.dp(48);gravity=Gravity.CENTER
            setOnClickListener{run()}
        }
        title.addView(action("搜索"){
            val input=a.field("输入任务关键词",query,120)
            AlertDialog.Builder(a).setTitle("搜索任务").setView(input)
                .setPositiveButton("搜索"){_,_->query=input.text.toString().trim();heading.text=query.ifBlank{if(archive)"已归档" else "最近任务"};render(false)}
                .setNeutralButton("清空"){_,_->query="";heading.text=if(archive)"已归档" else "最近任务";render(false)}
                .setNegativeButton("取消",null).show()
        },LinearLayout.LayoutParams(-2,-2).apply{marginEnd=a.dp(8)})
        val folder=action("归档"){}
        folder.setOnClickListener{
            archive=!archive;panel.filter=0;query=""
            heading.text=if(archive)"已归档" else "最近任务"
            folder.text=if(archive)"返回" else "归档"
            render(false)
        }
        title.addView(folder,LinearLayout.LayoutParams(-2,-2).apply{marginEnd=a.dp(8)})
        title.addView(a.label("刷新",13,a.teal).apply{minWidth=a.dp(48);minHeight=a.dp(48);gravity=Gravity.CENTER;setOnClickListener{a.reload()}})
        header.addView(title,space(10))
        listOf("全部","进行中","失败").forEachIndexed{i,s->
            val chip=a.label(s,13).apply{
                gravity=Gravity.CENTER;minHeight=a.dp(48);setTypeface(typeface,1)
                setOnClickListener{panel.filter=i;render(false)}
            }
            chips.addView(chip,weight(if(i==1)1.25f else 1f).apply{if(i<2)rightMargin=a.dp(8)})
        }
        header.addView(chips,space())
        listOf("任务","工作流","模型","设置").forEachIndexed{i,s->
            val tab=a.label(s,12).apply{
                gravity=Gravity.CENTER;minHeight=a.dp(56)
                setOnClickListener{
                    a.stopPoll()
                    if(!a.busy)a.deck.go(i)
                }
            }
            nav.addView(tab,weight().apply{marginStart=a.dp(4);marginEnd=a.dp(4)})
        }
        root.addView(create,space(10).apply{topMargin=a.dp(10)});a.deck=Deck(a,root,nav)
        select(0);hide()
    }
    private fun icon(i:Int,c:Int):android.graphics.drawable.Drawable{
        val size=a.dp(20)
        val bmp=Bitmap.createBitmap(size,size,Bitmap.Config.ARGB_8888)
        val g=Canvas(bmp);g.scale(size/24f,size/24f)
        val p=Paint(Paint.ANTI_ALIAS_FLAG).apply{color=c;style=Paint.Style.STROKE;strokeWidth=1.8f;strokeCap=Paint.Cap.ROUND}
        fun line(x:Int,y:Int,u:Int,v:Int)=g.drawLine(x.toFloat(),y.toFloat(),u.toFloat(),v.toFloat(),p)
        when(i){
            4->{g.drawCircle(12f,12f,12f,Paint(Paint.ANTI_ALIAS_FLAG).apply{color=a.teal});line(12,6,12,18);line(7,11,12,6);line(12,6,17,11)}
            0->{g.drawRoundRect(4f,3f,20f,22f,3f,3f,p);line(9,2,15,2);line(8,12,11,15);line(11,15,16,9)}
            1->{g.drawCircle(12f,4f,2.6f,p);line(12,7,12,11);line(5,11,19,11);for(x in listOf(5,19)){line(x,11,x,16);g.drawCircle(x.toFloat(),19f,2.6f,p)}}
            2->{g.drawRoundRect(2f,4f,22f,20f,3f,3f,p);line(6,9,9,12);line(9,12,6,15);line(12,15,17,15)}
            3->{g.drawCircle(12f,12f,7.5f,p);g.drawCircle(12f,12f,3f,p);repeat(8){line(12,2,12,4);g.rotate(45f,12f,12f)}}
        }
        return android.graphics.drawable.BitmapDrawable(a.resources,bmp).apply{setBounds(0,0,size,size)}
    }
    fun progress(position:Float){
        nav.position=position;nav.invalidate()
        for(i in 0..3){
            val tab=nav.getChildAt(i) as TextView
            val weight=(1f-kotlin.math.abs(i-position)).coerceAtLeast(0f)
            val c=android.animation.ArgbEvaluator().evaluate(weight,a.ink,a.teal) as Int
            tab.setTextColor(c)
            tab.compoundDrawables[1]?.setTint(c)
            tab.translationY=0f
            tab.scaleX=1f;tab.scaleY=1f
        }
    }
    fun select(which:Int){
        nav.visibility=if(which==0)View.GONE else View.VISIBLE
        for(i in 0..3){
            val tab=nav.getChildAt(i) as TextView
            if(tab.compoundDrawables[1]==null)tab.setCompoundDrawables(null,icon(i,a.ink),null,null)
            tab.isSelected=i==which
        }
        progress(which.toFloat())
    }
    fun hide(){
        a.content.gravity=Gravity.TOP;a.scroll.isFillViewport=false
        if(list.parent!=null)lastY=history.scrollY
        generation++
        create.visibility=View.GONE;nav.visibility=View.GONE;a.again.visibility=View.VISIBLE
    }
    fun reset(){ready=false;tasks=emptyList();hide();query="";archive=false;panel.expanded.clear();panel.filter=0;lastY=0;cards.clear();rendered.clear();list.removeAllViews()}
    private fun showHome(){
        if(!homeVisible){
            select(0);a.content.removeAllViews();a.scroll.isFillViewport=true
            a.content.gravity=Gravity.CENTER
            a.content.addView(welcome)
            restoreDraft()
        }
        a.again.visibility=View.GONE
        create.visibility=if(a.control)View.VISIBLE else View.GONE
        (welcome.getChildAt(0) as TextView).text=if(a.control)"今天想完成什么？" else "从左侧查看历史任务"
    }
    fun show(data:JSONObject){
        val attached=homeVisible
        ready=true
        showHome()
        tasks=a.objects(data.getJSONArray("tasks"))
        panel.sync(tasks.map{it.getString("id") to it.getString("status")})
        cards.keys.retainAll(panel.ids);rendered.keys.retainAll(panel.ids)
        render(true,attached)
    }
    private fun render(keep:Boolean,attached:Boolean=true){
        val seq=++generation
        val y=if(!keep)0 else if(attached)history.scrollY else lastY
        val anchor=if(keep && attached && y>list.top)(0 until list.childCount).map{list.getChildAt(it)}.firstOrNull{it.bottom+list.top>y} else null
        val offset=anchor?.let{y-it.top}?:0
        val byId=tasks.associateBy{it.getString("id")}
        val (visible,counts)=panel.projected(query,archive,{byId.getValue(it).optString("title")},::archived,::pinned)
        listOf("全部","进行中","失败").forEachIndexed{i,name->
            val on=panel.filter==i
            (chips.getChildAt(i) as TextView).apply{
                text=name+" "+counts[i]
                setTextColor(if(on)a.teal else muted);isSelected=on
                background=a.bg(if(on)Color.rgb(232,240,254) else Color.rgb(246,247,249))
            }
        }
        for(i in list.childCount-1 downTo 0)if(list.getChildAt(i).tag !in visible)list.removeViewAt(i)
        visible.forEachIndexed{i,id->
            val t=byId.getValue(id)
            val v=cards.getOrPut(id){a.column().apply{
                tag=id;background=a.bg(Color.rgb(246,247,249));setPadding(a.dp(10),a.dp(6),a.dp(10),a.dp(7))
            }}
            if(list.getChildAt(i)!==v){list.removeView(v);list.addView(v,i,space())}
            val key=t.toString()+panel.expanded.contains(id)+a.control+pinned(id)
            if(rendered[id]!=key){
                rendered[id]=key;v.removeAllViews();bind(v,t,id)
            }
        }
        empty.visibility=if(visible.isEmpty())View.VISIBLE else View.GONE
        empty.text=if(query.isNotBlank())"没有匹配的任务" else if(archive)"没有已归档任务" else listOf("暂无任务","没有进行中的任务","没有失败的任务")[panel.filter]
        history.post{if(seq==generation)history.scrollTo(0,if(anchor!=null && anchor.parent===list)anchor.top+offset else y)}
    }
    private fun bind(v:LinearLayout,t:JSONObject,id:String){
        val row=a.row().apply{gravity=Gravity.CENTER_VERTICAL}
        val text=a.column()
        text.addView(a.label((if(pinned(id))"★  " else "")+t.optString("title").ifBlank{id},15).apply{
            maxLines=1;ellipsize=android.text.TextUtils.TruncateAt.END
        })
        val st=t.getString("status")
        if(st!="completed" && st!="succeeded")text.addView(a.label(a.state(st)+(if(t.optInt("step")>0)" · 第 "+t.optInt("step")+" 步" else ""),12,if(st=="failed")red else a.teal))
        row.addView(text,weight())
        row.addView(a.label("⋯",19,muted).apply{
            contentDescription="更多操作";minWidth=a.dp(48);minHeight=a.dp(48);gravity=Gravity.CENTER
            setOnClickListener{menu(t)}
        },LinearLayout.LayoutParams(-2,-2).apply{marginStart=a.dp(8)})
        v.addView(row)
        v.setOnLongClickListener{menu(t);true}
        v.setOnClickListener{a.stopPoll();if(!a.busy){a.drawer.close();a.selected=id;a.reload()}}
    }
}
