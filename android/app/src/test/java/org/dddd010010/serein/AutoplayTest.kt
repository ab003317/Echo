package org.dddd010010.serein

import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

class AutoplayTest {
    private data class S(val id:String,val artist:String)
    private fun next(candidates:List<S>,queued:List<S>,limit:Int=15)=Autoplay.offline(candidates,queued,{it.id},{it.artist},limit)

    @Test fun creditsOfOneArtistShareAKey() {
        assertEquals("yoasobi",Autoplay.artistKey("YOASOBI"))
        assertEquals("yoasobi",Autoplay.artistKey("YOASOBI / Ado"))
        assertEquals("mili",Autoplay.artistKey("Mili feat. KIHOW"))
        assertEquals("ヰ世界情緒",Autoplay.artistKey("ヰ世界情緒、花譜"))
    }

    @Test fun offlineContinuationSkipsQueuedSongsAndSpreadsArtists() {
        val queued=listOf(S("q1","YOASOBI"))
        val candidates=listOf(S("q1","YOASOBI"),S("y1","YOASOBI"),S("y2","YOASOBI / Ado"),S("a","Ado"),S("m","Mili"),S("k","Kanaria"),S("e","Eve"))
        val picks=next(candidates,queued).map{it.id}
        assertTrue("q1" !in picks)
        // Right after a YOASOBI song come three other artists before YOASOBI returns.
        assertEquals(listOf("a","m","k","y1"),picks.take(4))
        assertEquals(candidates.size-1,picks.size)
    }

    @Test fun offlineContinuationStillPlaysWhenOnlyOneArtistIsLeft() {
        val picks=next(listOf(S("y1","YOASOBI"),S("y2","YOASOBI")),listOf(S("q","YOASOBI")),limit=5)
        assertEquals(listOf("y1","y2"),picks.map{it.id})
    }
}
