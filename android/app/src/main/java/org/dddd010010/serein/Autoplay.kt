package org.dddd010010.serein

import org.json.JSONArray
import org.json.JSONObject
import java.util.UUID

/** Endless listening: when the queue runs low, songs like the one it started from follow it.
 *  A radio starts from one song; any other queue is continued from its last song. */
object Autoplay {
    /** The current queue: `token` changes whenever the owner replaces it, `seed` is the radio's song
     *  (blank until a list is first continued), `added` are the songs autoplay put in the queue. */
    data class State(val token:String,val seed:String,val since:Double,val fresh:Boolean,val added:Set<String>,val radio:Boolean=false)

    fun state():State {
        val o=Library.obj("station")
        val added=o.optJSONArray("added")?.let{a->(0 until a.length()).map{a.getString(it)}.toSet()} ?: emptySet()
        return State(o.optString("token"),o.optString("seed"),o.optDouble("since",0.0),o.optBoolean("fresh"),added,o.optBoolean("radio"))
    }
    fun save(state:State)=Library.save("station",JSONObject().put("token",state.token).put("seed",state.seed).put("since",state.since)
        .put("fresh",state.fresh).put("radio",state.radio).put("added",JSONArray(state.added.toList().takeLast(500))),notify=false)

    var enabled:Boolean
        get()=Library.setting("autoplay",1)==1
        set(value){Library.setting("autoplay",if(value)1 else 0,true);Library.changed()}

    private fun now()=System.currentTimeMillis()/1000.0
    /** The owner picked a list; autoplay will continue from its last song. */
    fun list()=save(State(UUID.randomUUID().toString(),"",now(),false,emptySet()))
    /** A radio from `song`; the first request also lets the server fetch a few new songs for it. */
    fun radio(song:Song)=save(State(UUID.randomUUID().toString(),song.id,now(),true,emptySet(),radio=true))

    /** Credit key for spacing: "YOASOBI", "YOASOBI / Ado" and "yoasobi feat. X" share "yoasobi". */
    fun artistKey(artist:String)=artist.lowercase().split(Regex("""\s*[/,、&×]\s*|\s+(?:feat\.?|ft\.?|x)\s+"""))
        .first().filter{it.isLetterOrDigit()}

    /** Continuation without the server: candidates in preference order, minus what is queued,
     *  never one artist twice within four songs while another artist is available. */
    fun <S> offline(candidates:List<S>,queued:List<S>,id:(S)->String,artist:(S)->String,limit:Int=15):List<S> {
        val inQueue=queued.map(id).toSet()
        val pool=candidates.filter{id(it) !in inQueue}.distinctBy(id).toMutableList()
        val recent=queued.takeLast(3).map{artistKey(artist(it))}.toMutableList()
        val picks=mutableListOf<S>()
        while(picks.size<limit && pool.isNotEmpty()) {
            val pick=pool.firstOrNull{artistKey(artist(it)) !in recent.takeLast(3)} ?: pool.first()
            pool.remove(pick);picks.add(pick);recent.add(artistKey(artist(pick)))
        }
        return picks
    }
}
