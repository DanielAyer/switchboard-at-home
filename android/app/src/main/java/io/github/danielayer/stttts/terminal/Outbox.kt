package io.github.danielayer.stttts.terminal

import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.util.UUID

/**
 * A recorded voice memo waiting to go to simon. Audio is 16 kHz mono 16-bit PCM in
 * <dir>/<id>.pcm; the queue (order, schedule) is <dir>/index.json.
 *
 * sendAt: 0 = as soon as connected, else not before this time (ms since the epoch).
 * held: SaH heard no speech in it, so it isn't retried until rescheduled.
 */
data class Memo(
    val id: String,
    val recordedAt: Long,
    val durationMs: Long,
    val sendAt: Long = 0L,
    val held: Boolean = false,
) {
    fun toJson(): JSONObject = JSONObject().put("id", id).put("recordedAt", recordedAt)
        .put("durationMs", durationMs).put("sendAt", sendAt).put("held", held)

    companion object {
        fun fromJson(o: JSONObject) = Memo(o.getString("id"), o.getLong("recordedAt"),
            o.optLong("durationMs"), o.optLong("sendAt"), o.optBoolean("held"))
    }
}

/** The memo queue, in send order. Every method is safe to call from any thread. */
class Outbox(private val dir: File) {
    private val index = File(dir, "index.json")

    init { dir.mkdirs() }

    @Synchronized fun list(): List<Memo> {
        if (!index.exists()) return emptyList()
        return try {
            val arr = JSONArray(index.readText())
            (0 until arr.length()).map { Memo.fromJson(arr.getJSONObject(it)) }
                .filter { File(dir, "${it.id}.pcm").exists() }
        } catch (e: Exception) {
            emptyList()
        }
    }

    @Synchronized private fun save(memos: List<Memo>) {
        val tmp = File(dir, "index.json.tmp")
        tmp.writeText(JSONArray().apply { memos.forEach { put(it.toJson()) } }.toString())
        tmp.renameTo(index)
    }

    @Synchronized fun add(pcm: ByteArray, recordedAt: Long): Memo {
        val memo = Memo(UUID.randomUUID().toString().take(12), recordedAt,
            pcm.size / 2 * 1000L / Protocol.AUDIO_IN_RATE)
        File(dir, "${memo.id}.pcm").writeBytes(pcm)
        save(list() + memo)
        return memo
    }

    @Synchronized fun pcm(id: String): ByteArray? =
        File(dir, "$id.pcm").takeIf { it.exists() }?.readBytes()

    @Synchronized fun remove(id: String) {
        File(dir, "$id.pcm").delete()
        save(list().filter { it.id != id })
    }

    /** Move one place earlier (delta = -1) or later (+1) in the queue. */
    @Synchronized fun move(id: String, delta: Int) {
        val memos = list().toMutableList()
        val i = memos.indexOfFirst { it.id == id }
        val j = i + delta
        if (i < 0 || j < 0 || j >= memos.size) return
        memos.add(j, memos.removeAt(i))
        save(memos)
    }

    @Synchronized fun sortByTime() = save(list().sortedBy { it.recordedAt })

    /** Send at this time (0 = as soon as connected). Also clears "held". */
    @Synchronized fun schedule(id: String, sendAt: Long) =
        save(list().map { if (it.id == id) it.copy(sendAt = sendAt, held = false) else it })

    @Synchronized fun hold(id: String) =
        save(list().map { if (it.id == id) it.copy(held = true) else it })

    /** Memos ready to send now, in queue order. */
    fun due(now: Long): List<Memo> = list().filter { !it.held && it.sendAt <= now }
}
