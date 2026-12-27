package net.mobirail.mobile

fun main(){
    val p=PanelState()
    val base=listOf("a" to "failed","b" to "running","c" to "failed","d" to "stopped")
    p.sync(base)
    p.filter=2
    p.toggle("a")
    for(i in 1..3){
        p.sync((if(i%2==1)base.reversed() else base)+("extra$i" to "failed"))
        check(p.filter==2 && p.visible()==setOf("a","c","extra$i"))
        check(p.expanded==setOf("a"))
    }
    p.sync(base.drop(1))
    check(p.expanded.isEmpty())
    p.sync(base)
    p.filter=0
    val titles=mapOf("a" to "Demo","b" to "Demo 2","c" to "任务","d" to "Demo 3")
    fun view(q:String,arch:Boolean)=p.projected(q,arch,{titles.getValue(it)},{it=="d"},{it=="b"})
    check(view(" demo ",false)==(listOf("b","a") to listOf(2,1,1)))
    check(view("",true).first==listOf("d"))
    p.filter=2
    check(view("任务",false).first==listOf("c"))
    check(view("",true).first.isEmpty())
    println("PASS search, archive, pin and filtered counts")
    println("PASS Android panel: 3 updates and deletion")
}
