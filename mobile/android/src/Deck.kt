package net.mobirail.mobile

import android.animation.ValueAnimator
import android.animation.Animator
import android.animation.AnimatorListenerAdapter
import android.view.animation.DecelerateInterpolator
import android.view.*
import android.widget.*
import kotlin.math.abs

class Deck(val a:Main, root:LinearLayout, val nav:LinearLayout):FrameLayout(a){
    private val home=a.column()
    private val stacks=Array(4){mutableListOf<Page>()}
    var index=0
        private set
    var dirty=false
    var reordering=false
    private var x=0f
    private var y=0f
    private var tracking=false
    private var dragging=false
    private var target=-1
    private val slop=ViewConfiguration.get(a).scaledTouchSlop
    init{
        while(root.childCount>0){
            val v=root.getChildAt(0)
            root.removeView(v);home.addView(v)
        }
        addView(home)
        root.addView(this,a.fill())
        root.addView(nav)
    }
    inner class Page(val tab:Int,title:String,body:View,action:String?,val secure:Boolean){
        val view=a.column()
        val primary=a.label(action.orEmpty(),15,a.teal).apply{
            gravity=Gravity.CENTER;minHeight=a.dp(48)
        }
        init{
            val bar=a.row().apply{gravity=Gravity.CENTER_VERTICAL}
            if(stacks[tab].isNotEmpty())bar.addView(a.label("‹",27,a.teal).apply{
                contentDescription="返回";gravity=Gravity.CENTER;minWidth=a.dp(48);minHeight=a.dp(48)
                setOnClickListener{if(!a.busy)dismiss()}
            })
            bar.addView(a.label(title,19).apply{minHeight=a.dp(50);gravity=Gravity.CENTER_VERTICAL},LinearLayout.LayoutParams(0,-2,1f))
            if(action!=null)bar.addView(primary,LinearLayout.LayoutParams(-2,-2).apply{marginStart=a.dp(8)})
            view.addView(bar,LinearLayout.LayoutParams(-1,-2).apply{bottomMargin=a.dp(8)})
            view.addView(ScrollView(a).apply{addView(body)},a.fill().apply{bottomMargin=a.dp(8)})
        }
        fun dismiss(){
            val stack=stacks[tab]
            if(stack.lastOrNull()!==this)return
            removeView(view);stack.removeAt(stack.lastIndex)
            if(tab==index && stack.isEmpty())switch(0) else showCurrent()
        }
    }
    fun push(title:String,body:View,action:String?=null,secure:Boolean=false,tab:Int=index):Page{
        val p=Page(tab,title,body,action,secure)
        stacks[tab].add(p);addView(p.view)
        showCurrent()
        return p
    }
    fun top()=stacks[index].lastOrNull()
    private fun surface(i:Int):View=if(i==0)home else stacks[i].last().view
    private fun showCurrent(){
        a.activeOptions?.collapse()
        val visible=surface(index)
        for(i in 0 until childCount){
            val v=getChildAt(i)
            v.translationX=0f
            v.visibility=if(v===visible)View.VISIBLE else View.INVISIBLE
        }
        val flag=WindowManager.LayoutParams.FLAG_SECURE
        if(stacks[index].any{it.secure})a.window.addFlags(flag) else a.window.clearFlags(flag)
        a.editing=index!=0
        a.board.select(index)
    }
    fun hasPlan()=stacks[1].isNotEmpty()
    private var animation:ValueAnimator?=null
    private var progress=0f
    fun swiping()=reordering || dragging || animation!=null
    private fun frame(to:Int,t:Float){
        progress=t
        val dir=if(to>index)1 else -1
        surface(index).translationX=-dir*width*t
        surface(to).apply{visibility=View.VISIBLE;translationX=dir*width*(1f-t)}
        a.board.progress(index+(to-index)*t)
    }
    private fun settle(to:Int,start:Float,commit:Boolean){
        val end=if(commit)1f else 0f
        val anim=ValueAnimator.ofFloat(start,end)
        animation=anim
        anim.duration=(110+abs(end-start)*175).toLong()
        anim.interpolator=DecelerateInterpolator(1.6f)
        anim.addUpdateListener{frame(to,it.animatedValue as Float)}
        anim.addListener(object:AnimatorListenerAdapter(){
            override fun onAnimationEnd(animator:Animator){
                animation=null
                if(commit)index=to
                showCurrent()
            }
        })
        anim.start()
    }
    fun go(i:Int){
        if(dragging || reordering)return
        animation?.end()
        if(i==index || stacks[index].size>1){switch(i);return}
        prepare(i)
        settle(i,0f,true)
    }
    fun replacePlan(create:()->Unit){
        if(dirty || reordering || stacks[1].size>1)return
        stacks[1].forEach{removeView(it.view)}
        stacks[1].clear()
        create()
    }
    fun drop(tab:Int){
        if(index==tab)switch(0)
        stacks[tab].forEach{removeView(it.view)}
        stacks[tab].clear()
    }
    fun reset(){
        for(t in 1..3)drop(t)
        dirty=false
    }
    fun back():Boolean{
        if(reordering)return true
        animation?.end()
        if(index==0)return false
        if(stacks[index].size>1)top()?.dismiss() else switch(0)
        return true
    }
    private fun prepare(i:Int){
        if(i==0 || stacks[i].isNotEmpty())return
        if(i==1)a.panels.workflow()
        else if(a.admin)a.panels.open(i==3)
        else push(if(i==2)"执行器" else "设置",a.label("请在电脑的设备管理中授予管理权限。"),tab=i)
    }
    fun switch(i:Int){
        if(i !in 0..3)return
        if(i!=index)while(stacks[index].size>1)top()?.dismiss()
        if(i==index){
            if(i==0)a.scroll.smoothScrollTo(0,0)
            else while(stacks[i].size>1)top()?.dismiss()
            return
        }
        prepare(i)
        index=i
        showCurrent()
    }
    override fun dispatchTouchEvent(e:MotionEvent):Boolean{
        if(reordering){tracking=false;return super.dispatchTouchEvent(e)}
        when(e.actionMasked){
            MotionEvent.ACTION_DOWN->{
                animation?.end()
                x=e.x;y=e.y;target=-1;dragging=false
                tracking=(nav.visibility==View.VISIBLE || a.board.homeVisible) && stacks[index].size<=1 && !a.scanning && (!a.busy || a.polling())
            }
            MotionEvent.ACTION_POINTER_DOWN->tracking=false
            MotionEvent.ACTION_MOVE->if(tracking){
                val dx=e.x-x
                val dy=abs(e.y-y)
                if(!dragging && dy>slop && dy>=abs(dx))tracking=false
                if(!dragging && abs(dx)>slop*2 && abs(dx)>dy*1.6f){
                    target=index+(if(dx<0)1 else -1)
                    if(target !in 0..3 || a.busy && !a.polling()){tracking=false;return super.dispatchTouchEvent(e)}
                    val cancel=MotionEvent.obtain(e)
                    cancel.action=MotionEvent.ACTION_CANCEL
                    super.dispatchTouchEvent(cancel);cancel.recycle()
                    a.stopPoll()
                    prepare(target)
                    dragging=true
                }
                if(dragging){
                    val dir=target-index
                    val offset=(-dx*dir).coerceIn(0f,width.toFloat())
                    frame(target,offset/width)
                    return true
                }
            }
            MotionEvent.ACTION_UP,MotionEvent.ACTION_CANCEL->if(dragging){
                val commit=tracking && e.actionMasked==MotionEvent.ACTION_UP && progress>0.18f
                tracking=false;dragging=false
                settle(target,progress,commit)
                return true
            }
        }
        return super.dispatchTouchEvent(e) || tracking
    }
}
