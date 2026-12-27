package net.mobirail.mobile

import android.graphics.Canvas
import android.graphics.Color
import android.graphics.Paint
import android.graphics.Rect
import android.view.Gravity
import android.view.View
import android.widget.LinearLayout

/** In-flow choices share their measured width with the field. No popup window. */
class OptionField(private val a:Main,private val items:List<Pair<String,String>>,initial:String,private val changed:((String)->Unit)?=null):LinearLayout(a){
    private var index=items.indexOfFirst{it.first==initial}.coerceAtLeast(0)
    private val field=a.row().apply{
        gravity=Gravity.CENTER_VERTICAL
        minimumHeight=a.dp(48)
        setPadding(a.dp(12),a.dp(4),a.dp(12),a.dp(4))
    }
    private val value=a.label(items[index].second,15).apply{
        setPadding(0,a.dp(6),0,a.dp(6))
        gravity=Gravity.CENTER_VERTICAL
    }
    private val arrow=object:View(a){
        private val pen=Paint(Paint.ANTI_ALIAS_FLAG).apply{
            color=a.teal;strokeWidth=a.dp(2).toFloat();strokeCap=Paint.Cap.ROUND
        }
        override fun onDraw(canvas:Canvas){
            val x=width/2f
            val y=height/2f
            val d=a.dp(5).toFloat()
            canvas.drawLine(x-d,y-d/2,x,y+d/2,pen)
            canvas.drawLine(x,y+d/2,x+d,y-d/2,pen)
        }
    }
    private val menu=a.column().apply{visibility=View.GONE}
    init{
        orientation=VERTICAL
        field.addView(value,LayoutParams(0,-2,1f))
        field.addView(arrow,LayoutParams(a.dp(24),a.dp(24)).apply{marginStart=a.dp(8)})
        addView(field,LayoutParams(-1,-2))
        addView(menu,LayoutParams(-1,-2))
        field.setOnClickListener{if(menu.visibility==VISIBLE)collapse() else expand()}
        update(false)
    }
    fun selected()=items[index].first
    private fun update(open:Boolean){
        field.background=a.bg(Color.WHITE).apply{if(open)setStroke(a.dp(1),a.teal)}
        field.contentDescription=(if(open)"收起选项 · " else "展开选项 · ")+items[index].second
        arrow.animate().rotation(if(open)180f else 0f).setDuration(150).start()
    }
    private fun reveal(open:Boolean){
        post{
            if(isShown)requestRectangleOnScreen(Rect(0,0,width,minOf(height,field.height+if(open)a.dp(100) else 0)),true)
        }
    }
    private fun expand(){
        a.activeOptions?.collapse()
        a.activeOptions=this
        menu.removeAllViews()
        for((i,item) in items.withIndex()){
            val current=i==index
            val option=a.label(item.second,15,if(current)a.teal else a.ink).apply{
                minHeight=a.dp(48);gravity=Gravity.CENTER_VERTICAL
                setPadding(a.dp(12),a.dp(10),a.dp(12),a.dp(10))
                isSelected=current
                setBackgroundColor(if(current)Color.rgb(232,240,254) else Color.WHITE)
                setOnClickListener{
                    index=i;value.text=item.second
                    collapse();changed?.invoke(selected());reveal(false)
                }
            }
            menu.addView(option,LayoutParams(-1,-2).apply{if(i>0)topMargin=a.dp(10)})
        }
        menu.setBackgroundColor(Color.rgb(246,247,249))
        menu.visibility=VISIBLE
        update(true);reveal(true)
    }
    fun collapse(){
        if(a.activeOptions===this)a.activeOptions=null
        menu.visibility=GONE
        menu.removeAllViews()
        update(false)
    }
    override fun onDetachedFromWindow(){
        if(a.activeOptions===this)a.activeOptions=null
        super.onDetachedFromWindow()
    }
}

fun Main.options(parent:LinearLayout,items:List<Pair<String,String>>,initial:String):()->String{
    val choice=OptionField(this,items,initial)
    parent.addView(choice,LinearLayout.LayoutParams(-1,-2).apply{topMargin=dp(10);bottomMargin=dp(10)})
    return choice::selected
}
