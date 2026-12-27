package net.mobirail.mobile

class PanelState {
    var filter=0
    val expanded=mutableSetOf<String>()
    private var status=linkedMapOf<String,String>()
    val ids get()=status.keys
    fun sync(items:List<Pair<String,String>>){
        status=linkedMapOf(*items.toTypedArray())
        expanded.retainAll(ids)
    }
    fun toggle(id:String){if(!expanded.add(id))expanded.remove(id)}
    private fun matches(s:String,f:Int)=when(f){
        1->s in setOf("running","queued","waiting_approval","paused")
        2->s=="failed"
        else->true
    }
    fun projected(query:String,archive:Boolean,title:(String)->String,archived:(String)->Boolean,pinned:(String)->Boolean):Pair<List<String>,List<Int>>{
        val eligible=ids.filter{archived(it)==archive && title(it).contains(query.trim(),true)}
        val visible=eligible.filter{matches(status.getValue(it),filter)}.sortedByDescending{pinned(it)}
        return visible to (0..2).map{f->eligible.count{matches(status.getValue(it),f)}}
    }
    fun visible()=status.filterValues{matches(it,filter)}.keys
    fun count(i:Int)=status.values.count{matches(it,i)}
}
