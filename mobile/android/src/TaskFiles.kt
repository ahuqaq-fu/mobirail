package net.mobirail.mobile

import android.app.Activity
import android.content.Intent
import android.net.Uri
import android.provider.OpenableColumns
import android.text.format.Formatter
import android.widget.*
import computer.iroh.EndpointTicket
import kotlinx.coroutines.*
import org.json.JSONObject
import org.json.JSONArray
import java.nio.ByteBuffer

class TaskFiles(val a:Main){
    data class Entry(val uri:Uri,val name:String,val size:Long,var token:String?=null)
    private val entries=mutableListOf<Entry>()
    private var rows:LinearLayout?=null
    private var pending=0
    private var uploading=false
    private val picker=771
    fun detach(){rows=null}
    fun clear(){
        entries.clear()
        rows=null
    }
    fun mount(parent:LinearLayout){
        val choose=a.button("＋ 添加附件",android.graphics.Color.WHITE){
            if(!uploading){
                val i=Intent(Intent.ACTION_OPEN_DOCUMENT).apply{
                    addCategory(Intent.CATEGORY_OPENABLE)
                    type="*/*"
                    putExtra(Intent.EXTRA_ALLOW_MULTIPLE,true)
                    addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
                }
                try{a.startActivityForResult(i,picker)}
                catch(_:Exception){Toast.makeText(a,"无法打开系统文件选择器",Toast.LENGTH_LONG).show()}
            }
        }.apply{setTextColor(a.teal)}
        parent.addView(choose,LinearLayout.LayoutParams(-1,-2).apply{topMargin=a.dp(10)})
        rows=a.column()
        parent.addView(rows,LinearLayout.LayoutParams(-1,-2).apply{topMargin=a.dp(10)})
        render()
    }
    fun picked(code:Int,result:Int,data:Intent?){
        if(code!=picker || result!=Activity.RESULT_OK || data==null)return
        val uris=linkedSetOf<Uri>()
        data.data?.let{uris.add(it)}
        data.clipData?.let{clip->repeat(clip.itemCount){clip.getItemAt(it).uri?.let{uri->uris.add(uri)}}}
        pending++
        a.scope.launch{
            try{
                for(uri in uris){
                    if(uri.scheme!="content" || entries.any{it.uri==uri})continue
                    val entry=withContext(Dispatchers.IO){
                        var name="附件"
                        var size=-1L
                        a.contentResolver.query(uri,arrayOf(OpenableColumns.DISPLAY_NAME,OpenableColumns.SIZE),null,null,null)?.use{
                            if(it.moveToFirst()){
                                name=it.getString(0)?:"附件"
                                if(!it.isNull(1))size=it.getLong(1)
                            }
                        }
                        Entry(uri,name,size)
                    }
                    entries.add(entry)
                    a.prefs.edit().remove("dispatch").apply()
                }
            }catch(_:Exception){Toast.makeText(a,"部分附件无法读取，请重新选择",Toast.LENGTH_LONG).show()}
            finally{pending--;render()}
        }
    }
    private fun render(){
        val list=rows?:return
        list.removeAllViews()
        for(f in entries){
            val row=a.row()
            val suffix=if(f.size<0)"" else " · "+Formatter.formatFileSize(a,f.size)
            row.addView(a.label(f.name+suffix,14),LinearLayout.LayoutParams(0,-2,1f))
            row.addView(a.label("移除",14,a.teal).apply{
                minWidth=a.dp(48);minHeight=a.dp(48);gravity=android.view.Gravity.CENTER
                setOnClickListener{if(!uploading){
                    entries.remove(f);a.prefs.edit().remove("dispatch").apply();render()
                }}
            })
            list.addView(row,LinearLayout.LayoutParams(-1,-2).apply{bottomMargin=a.dp(8)})
        }
        if(entries.isNotEmpty())list.addView(a.label("提交时发送到已配对电脑，仅交给支持附件的本地执行器。",13))
    }
    fun ready()=pending==0 && !uploading
    fun empty()=entries.isEmpty()
    suspend fun send(report:(String)->Unit):JSONArray{
        uploading=true
        try{
            val files=JSONArray()
            for((i,f) in entries.withIndex()){
                report("正在发送附件 "+(i+1)+" / "+entries.size)
                if(f.token==null)f.token=upload(f){bytes->
                    report("附件 "+(i+1)+" / "+entries.size+" · "+Formatter.formatFileSize(a,bytes)+
                        if(f.size>0)" · "+(100.0*bytes/f.size).toInt()+"%" else "")
                }
                files.put(f.token)
            }
            return files
        }finally{uploading=false}
    }
    private suspend fun upload(f:Entry,progress:(Long)->Unit):String=withContext(Dispatchers.IO){
        val ep=requireNotNull(a.endpoint)
        val dest=EndpointTicket.fromString(requireNotNull(a.prefs.getString("ticket",null))).endpointAddr()
        val conn=withTimeout(15000){ep.connect(dest,"mobirail/tasks/1".toByteArray())}
        try{
            require(conn.remoteId().toBytes().contentEquals(dest.id().toBytes()))
            val stream=withTimeout(15000){conn.openBi()}
            val out=stream.send()
            val header=JSONObject().put("name",f.name).put("size",f.size).toString().toByteArray()
            require(header.size<=65535)
            withTimeout(60000){out.writeAll(ByteBuffer.allocate(3+header.size).put(70.toByte()).putShort(header.size.toShort()).put(header).array())}
            val buf=ByteArray(262144+4)
            val prefix=ByteBuffer.wrap(buf)
            var count=0L
            var last=0L
            requireNotNull(a.contentResolver.openInputStream(f.uri)).use{input->
                while(true){
                    ensureActive()
                    val n=input.read(buf,4,buf.size-4)
                    if(n<0)break
                    if(n==0)continue
                    prefix.putInt(0,n)
                    withTimeout(60000){out.writeAll(if(n+4==buf.size)buf else buf.copyOf(n+4))}
                    count+=n
                    val now=android.os.SystemClock.elapsedRealtime()
                    if(now-last>180){withContext(Dispatchers.Main){progress(count)};last=now}
                }
            }
            withTimeout(60000){out.writeAll(ByteArray(4));out.finish()}
            val ack=JSONObject(withTimeout(60000){stream.recv().readToEnd(4096u)}.decodeToString())
            check(ack.getLong("bytes")==count)
            ack.getString("file")
        }finally{conn.close(0L,byteArrayOf())}
    }
}
