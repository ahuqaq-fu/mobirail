package net.mobirail.mobile
import android.view.*
import android.widget.*
import android.graphics.Color
import kotlin.math.abs

class HistoryDrawer(val a:Main,root:View):FrameLayout(a){
    val sheet=a.column()
    private val shade=View(a)
    var opened=false
        private set
    private var x=0f
    private var y=0f
    private var tracking=false
    private var sliding=false
    private val slop=ViewConfiguration.get(a).scaledTouchSlop
    init{
        addView(root)
        shade.setBackgroundColor(0x55000000)
        shade.setOnClickListener{close()}
        addView(shade)
        sheet.setBackgroundColor(Color.rgb(248,250,253))
        addView(sheet,LayoutParams(minOf(a.dp(390),(resources.displayMetrics.widthPixels*.87f).toInt()),-1))
        sheet.setOnApplyWindowInsetsListener{v,i->
            v.setPadding(a.dp(14)+i.systemWindowInsetLeft,i.systemWindowInsetTop+a.dp(6),a.dp(14),i.systemWindowInsetBottom+a.dp(10));i
        }
        sheet.isClickable=true
        shade.visibility=GONE;sheet.visibility=GONE
    }
    private fun reveal(f:Float){
        sheet.animate().cancel();shade.animate().cancel()
        shade.visibility=VISIBLE;sheet.visibility=VISIBLE
        sheet.translationX=(f-1)*sheet.layoutParams.width
        shade.alpha=f
    }
    fun open(){
        if(!opened && !sliding)reveal(0f)
        opened=true
        a.getSystemService(android.view.inputmethod.InputMethodManager::class.java).hideSoftInputFromWindow(windowToken,0)
        sheet.animate().translationX(0f).setDuration(190).start()
        shade.animate().alpha(1f).setDuration(190).start()
    }
    fun close(){
        if(!opened && !sliding)return
        opened=false
        sheet.animate().translationX(-sheet.layoutParams.width.toFloat()).setDuration(170).withEndAction{
            if(!opened && !sliding){shade.visibility=GONE;sheet.visibility=GONE}
        }.start()
        shade.animate().alpha(0f).setDuration(170).start()
    }
    override fun dispatchTouchEvent(e:MotionEvent):Boolean{
        val dx=e.x-x
        when(e.actionMasked){
            MotionEvent.ACTION_DOWN->{
                x=e.x;y=e.y;sliding=false
                tracking=opened || (a.deck.index==0 && !a.scanning && a.board.ready && x<width*.65f && y<height-a.dp(136))
            }
            MotionEvent.ACTION_MOVE->if(tracking){
                if(!sliding && abs(e.y-y)>slop && abs(e.y-y)>abs(dx))tracking=false
                if(tracking && !sliding && abs(dx)>slop){
                    if((dx>0)==opened)tracking=false else{
                        sliding=true
                        val cancel=MotionEvent.obtain(e);cancel.action=MotionEvent.ACTION_CANCEL
                        super.dispatchTouchEvent(cancel);cancel.recycle()
                    }
                }
                if(sliding){
                    reveal(((if(opened)1f else 0f)+dx/sheet.layoutParams.width).coerceIn(0f,1f))
                    return true
                }
            }
            MotionEvent.ACTION_UP,MotionEvent.ACTION_CANCEL->if(sliding){
                val change=e.actionMasked==MotionEvent.ACTION_UP && abs(dx)>a.dp(44)
                if(opened!=change)open() else close()
                sliding=false;tracking=false;return true
            }
        }
        return super.dispatchTouchEvent(e) || tracking
    }
}
