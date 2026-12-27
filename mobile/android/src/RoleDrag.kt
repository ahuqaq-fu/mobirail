package net.mobirail.mobile

import android.view.*
import android.view.animation.DecelerateInterpolator
import android.widget.*
import kotlin.math.abs

/** Keep document order stable while dragging. Commit exactly once after settling. */
class RoleDrag(private val a:Main, private val list:LinearLayout, private val commit:(Int,Int)->Unit){
    private val scroll get()=list.parent.parent as ScrollView
    private var from=-1
    private var to=-1
    private var start=0f
    private var finger=0f
    private var initialScroll=0
    private var scrolling=false
    private val pos=IntArray(2)
    private val curve=DecelerateInterpolator(1.5f)
    private val edge=a.dp(60)
    private val tick=object:Runnable{
        override fun run(){
            if(!scrolling || !list.isAttachedToWindow)return
            scroll.getLocationOnScreen(pos)
            val y=finger-pos[1]
            val speed=when{
                y<edge->(y-edge)/edge
                y>scroll.height-edge->(y-scroll.height+edge)/edge
                else->0f
            }
            if(speed!=0f && abs(finger-start)>a.dp(5)){
                scroll.scrollBy(0,(speed.coerceIn(-1f,1f)*a.dp(8)).toInt())
                update()
            }
            list.postOnAnimation(this)
        }
    }
    private fun update(){
        val current=list.getChildAt(from)
        val y=(current.top+finger-start+scroll.scrollY-initialScroll).coerceIn(0f,(list.height-current.height).coerceAtLeast(0).toFloat())
        current.translationY=y-current.top
        var next=from
        for(i in 0 until list.childCount){
            val other=list.getChildAt(i)
            if(i<from && y<other.top+other.height/2f)next=minOf(next,i)
            if(i>from && y+current.height>other.top+other.height/2f)next=maxOf(next,i)
        }
        if(next!=to){
            to=next
            current.performHapticFeedback(HapticFeedbackConstants.CLOCK_TICK)
            moveOthers()
        }
    }
    private fun moveOthers(){
        val current=list.getChildAt(from)
        for(i in 0 until list.childCount){
            if(i==from)continue
            val offset=when{
                i in (from+1)..to->-current.height
                i in to until from->current.height
                else->0
            }
            list.getChildAt(i).animate().translationY(offset.toFloat()).setInterpolator(curve).setDuration(145).start()
        }
    }
    private fun finish(cancel:Boolean){
        scrolling=false
        list.removeCallbacks(tick)
        list.requestDisallowInterceptTouchEvent(false)
        if(cancel)to=from
        moveOthers()
        val current=list.getChildAt(from)
        val dest=list.getChildAt(to)
        val shift=(if(to>from)dest.bottom-current.bottom else dest.top-current.top).toFloat()
        current.animate().translationY(shift).scaleX(1f).scaleY(1f).translationZ(0f).setDuration(160).setInterpolator(curve).withEndAction{
            a.deck.reordering=false
            if(from!=to)commit(from,to)
        }.start()
    }
    fun bind(header:View,i:Int,title:String){
        header.contentDescription="长按拖动岗位 · "+title
        header.setOnLongClickListener{v->
            if(a.deck.reordering || list.childCount<2)return@setOnLongClickListener false
            a.deck.reordering=true
            v.parent.requestDisallowInterceptTouchEvent(true)
            from=i;to=i;start=finger;initialScroll=scroll.scrollY
            val current=list.getChildAt(i)
            current.animate().translationZ(a.dp(7).toFloat()).scaleX(0.98f).scaleY(0.98f).setDuration(100).start()
            scrolling=true
            list.postOnAnimation(tick)
            true
        }
        header.setOnTouchListener{v,e->
            finger=e.rawY
            if(!scrolling || i!=from)return@setOnTouchListener false
            when(e.actionMasked){
                MotionEvent.ACTION_MOVE->update()
                MotionEvent.ACTION_UP,MotionEvent.ACTION_CANCEL->{
                    v.isPressed=false
                    finish(e.actionMasked==MotionEvent.ACTION_CANCEL)
                }
            }
            true
        }
    }
}
