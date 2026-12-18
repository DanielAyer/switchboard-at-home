package io.github.danielayer.stttts.terminal

import io.zenoh.bytes.Encoding
import io.zenoh.keyexpr.KeyExpr
import io.zenoh.liveliness.LivelinessToken
import io.zenoh.pubsub.Subscriber
import io.zenoh.sample.Sample
import org.json.JSONObject
import java.util.UUID

/**
 * This phone on the trunk, as an audio app. Same steps, in the same order, as TrunkApp in
 * switchboard_at_home/client.py: register, hold liveliness, subscribe to the inbox, publish.
 * Callbacks arrive on Zenoh threads.
 */
class Trunk(
    private val link: ZenohLink,
    private val prefix: String,
    val name: String,
    private val onAudio: (from: String, pcm: ByteArray, rate: Int) -> Unit,
    private val onSentence: (from: String, text: String) -> Unit,
    private val onEnd: (from: String, turn: String) -> Unit,
    private val onNotice: (JSONObject) -> Unit,
) {
    private val live: LivelinessToken
    private val inbox: Subscriber<Unit>
    private val publisher: KeyExpr
    private val audioEncoding = Encoding.ZENOH_BYTES.withSchema(Protocol.AUDIO_IN_ENCODING)
    @Volatile var outRate: Int = Protocol.DEFAULT_OUT_RATE
        private set

    init {
        Protocol.checkName(name)?.let { throw IllegalArgumentException(it) }
        val reply = link.query(Protocol.registerKey(prefix),
            JSONObject().put("name", name).put("format", "audio").put("kind", "user"))
        if (!reply.optBoolean("ok")) {
            throw RuntimeException("Registration refused: ${reply.optString("reason", reply.toString())}")
        }
        val keys = reply.getJSONObject("keys")
        outRate = reply.optJSONObject("audio")?.optInt("out_rate", outRate) ?: outRate
        live = link.liveliness(keys.getString("live"))
        publisher = link.keyExpr(keys.getString("publisher"))
        inbox = link.subscribe(keys.getString("inbox"), ::onSample)
    }

    private fun onSample(s: Sample) {
        val from = Protocol.senderOf(s.keyExpr.toString())
        if (from == Protocol.HUB) {
            onNotice(Protocol.parse(s.payload.toString()))
            return
        }
        val m = Protocol.parse(s.attachment?.toString())
        if (m.optString("format") != "audio") return          // this app only takes audio
        m.optString("text").takeIf { it.isNotBlank() }?.let { onSentence(from, it) }
        val pcm = s.payload.toBytes()
        if (pcm.isNotEmpty()) onAudio(from, pcm, m.optInt("rate", outRate))
        if (m.optBoolean("end")) onEnd(from, m.optString("turn"))
    }

    fun directory(): List<AppEntry> {
        val arr = link.query(Protocol.directoryKey(prefix)).optJSONArray("apps")
        return (0 until (arr?.length() ?: 0)).map { AppEntry.fromJson(arr!!.getJSONObject(it)) }
    }

    fun newTurn(): String = UUID.randomUUID().toString().take(12)

    /** One 20 ms frame of 16 kHz mono 16-bit LE PCM; end = true on the turn's last frame.
     *  extra: metadata SaH passes on to the receiver (a memo's spool, recorded_at, memo). */
    fun sendFrame(to: String, turn: String, seq: Int, frame: ByteArray, end: Boolean,
                  extra: JSONObject? = null) {
        link.put(publisher, frame, audioEncoding,
            Protocol.meta(name, to, "audio", turn, seq, end, Protocol.AUDIO_IN_RATE, extra))
    }

    fun close() {
        runCatching { inbox.undeclare() }
        runCatching { live.undeclare() }
    }
}
