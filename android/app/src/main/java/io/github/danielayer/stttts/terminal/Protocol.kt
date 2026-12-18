package io.github.danielayer.stttts.terminal

import org.json.JSONObject

/**
 * The switchboard-at-home trunk protocol (VERSION 3), app side.
 * Mirrors switchboard_at_home/protocol.py: every key sits under <prefix>/stt-tts.
 */
object Protocol {
    const val VERSION = 3
    const val DEFAULT_PREFIX = "sah"
    const val HUB = "stt-tts"                 // SaH's own name: the sender of its notices
    const val AUDIO_IN_ENCODING = "audio/L16;rate=16000"
    const val AUDIO_IN_RATE = 16000
    const val FRAME_BYTES = 640               // 20 ms at 16 kHz, mono, 16-bit
    const val DEFAULT_OUT_RATE = 24000

    private val RESERVED = setOf(HUB, "publisher", "live", "register", "directory", "subscribe")
    private val NAME_RE = Regex("^[a-z0-9-]{1,32}$")

    fun root(prefix: String) = "$prefix/$HUB"
    fun registerKey(prefix: String) = "${root(prefix)}/register"
    fun directoryKey(prefix: String) = "${root(prefix)}/directory"

    /** Null if the name is allowed, else why not. Same rule as SaH, checked here to fail fast. */
    fun checkName(name: String): String? = when {
        !NAME_RE.matches(name) -> "Names are 1–32 characters of lowercase a–z, 0–9 and '-'"
        name in RESERVED -> "'$name' is reserved"
        else -> null
    }

    /** 'sah/stt-tts/echo/phone' -> 'echo'. */
    fun senderOf(key: String): String = key.split("/").let { if (it.size >= 2) it[it.size - 2] else "" }

    fun meta(from: String, to: String, format: String, turn: String, seq: Int, end: Boolean,
             rate: Int? = null, extra: JSONObject? = null): String =
        JSONObject().put("from", from).put("to", to).put("format", format).put("turn", turn)
            .put("seq", seq).put("end", end).apply {
                rate?.let { put("rate", it) }
                extra?.let { e -> e.keys().forEach { k -> put(k, e.get(k)) } }
            }.toString()

    fun parse(text: String?): JSONObject =
        try { if (text.isNullOrBlank()) JSONObject() else JSONObject(text) } catch (e: Exception) { JSONObject() }
}

/** One entry from <root>/directory. */
data class AppEntry(val name: String, val format: String, val kind: String) {
    companion object {
        fun fromJson(o: JSONObject) =
            AppEntry(o.optString("name"), o.optString("format"), o.optString("kind"))
    }
}
