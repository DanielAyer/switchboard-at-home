package io.github.danielayer.stttts.terminal

import android.app.Application
import android.content.Context
import android.media.AudioManager
import android.media.ToneGenerator
import android.os.Build
import android.os.SystemClock
import androidx.lifecycle.AndroidViewModel
import androidx.lifecycle.viewModelScope
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.withTimeoutOrNull
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.launch
import org.json.JSONObject
import java.io.ByteArrayOutputStream
import java.io.File
import java.text.SimpleDateFormat
import java.util.ArrayDeque
import java.util.Date
import java.util.Locale
import java.util.TimeZone
import java.util.UUID
import java.util.concurrent.ConcurrentHashMap
import kotlin.math.sqrt

/** A message that arrived while no session was open: kept until you play or remove it. */
data class InboxItem(val id: String, val from: String, val text: String, val at: Long)

/** Where a session is. The mic is open only in LISTENING and TALKING. */
enum class Phase { OFF, LISTENING, TALKING, WAITING, PLAYING }

data class UiState(
    val endpoint: String,
    val prefix: String,
    val name: String,
    val silenceMs: Int,
    val threshold: Int,
    val connected: Boolean = false,
    val busy: Boolean = false,
    val apps: List<AppEntry> = emptyList(),
    val destination: String? = null,
    val phase: Phase = Phase.OFF,
    val level: Int = 0,                  // mic RMS, to tune the threshold
    val transcript: String = "",
    val reply: String = "",
    val log: List<String> = emptyList(),
    val error: String? = null,
    val recording: Boolean = false,          // a memo is being recorded
    val recordingMs: Long = 0,
    val memos: List<Memo> = emptyList(),     // the outbox, in send order
    val inbox: List<InboxItem> = emptyList(),
)

class TerminalViewModel(app: Application) : AndroidViewModel(app) {
    companion object {
        const val PRE_ROLL_FRAMES = 15        // 300 ms kept from before speech starts
        const val MAX_TURN_MS = 30_000L
        const val REPLY_TIMEOUT_MS = 30_000L
        const val MEMO_TO = "simon"           // memos go to simon, who keeps them for you
        const val MEMO_CONFIRM_MS = 60_000L   // wait this long for SaH to say a memo arrived
        const val OUTBOX_CHECK_MS = 15_000L   // how often to look for due memos while connected
    }

    private val prefs = app.getSharedPreferences("terminal", Context.MODE_PRIVATE)
    private val _ui = MutableStateFlow(UiState(
        endpoint = prefs.getString("endpoint", "tcp/")!!,
        prefix = prefs.getString("prefix", Protocol.DEFAULT_PREFIX)!!,
        name = prefs.getString("name", defaultName())!!,
        silenceMs = silenceSetting(),   // a 2 s pause sends the turn (SaH ends it the same way)
        threshold = prefs.getInt("threshold", 500),
    ))
    val ui: StateFlow<UiState> = _ui

    // --- memos (outbox) and messages that arrive while idle (inbox) ---------------------
    private val outbox = Outbox(File(app.filesDir, "outbox"))
    private val memoMic = Mic(::onMemoFrame)
    private val memoBuf = ByteArrayOutputStream()
    private var memoStart = 0L
    private var flushJob: Job? = null
    private val sending = ConcurrentHashMap<String, CompletableDeferred<String>>()   // turn -> outcome
    private val pendingAudio = ConcurrentHashMap<String, ByteArrayOutputStream>()     // from -> pcm
    private val pendingRate = ConcurrentHashMap<String, Int>()
    private val pendingText = ConcurrentHashMap<String, StringBuilder>()
    private val inboxAudio = ConcurrentHashMap<String, Pair<ByteArray, Int>>()       // id -> pcm, rate
    private val chime by lazy { runCatching { ToneGenerator(AudioManager.STREAM_NOTIFICATION, 80) }.getOrNull() }

    init { _ui.update { it.copy(memos = outbox.list()) } }

    /** Silence that ends a turn: 2 s. Moves an older saved value (5 s, from the "process"
     *  days) to 2 s once; after that, whatever you set stays. */
    private fun silenceSetting(): Int {
        if (!prefs.getBoolean("silence_2s", false)) {
            prefs.edit().putInt("silence_ms", 2000).putBoolean("silence_2s", true).apply()
        }
        return prefs.getInt("silence_ms", 2000)
    }

    private var link: ZenohLink? = null
    @Volatile private var trunk: Trunk? = null
    private val speaker = Speaker()
    private val mic = Mic(::onFrame)

    // Turn state, touched only from the mic thread (and reset when the session starts).
    @Volatile private var phase = Phase.OFF
    private val preRoll = ArrayDeque<ByteArray>()
    private var turn = ""
    private var seq = 0
    private var turnStart = 0L
    private var lastVoice = 0L
    private var lastLevelUi = 0L
    private var waitJob: Job? = null

    // --- actions from the UI ---------------------------------------------------------------

    fun setEndpoint(v: String) = _ui.update { it.copy(endpoint = v) }
    fun setPrefix(v: String) = _ui.update { it.copy(prefix = v) }
    fun setName(v: String) = _ui.update { it.copy(name = v.lowercase()) }
    fun setDestination(v: String) = _ui.update { it.copy(destination = v) }
    fun clearError() = _ui.update { it.copy(error = null) }

    fun setSilenceMs(v: Int) {
        _ui.update { it.copy(silenceMs = v) }
        prefs.edit().putInt("silence_ms", v).apply()
    }

    fun setThreshold(v: Int) {
        _ui.update { it.copy(threshold = v) }
        prefs.edit().putInt("threshold", v).apply()
    }

    fun connect() = io("connect") {
        val s = _ui.value
        Protocol.checkName(s.name.trim())?.let { error(it) }
        val l = ZenohLink.open(s.endpoint)
        val t = try {
            Trunk(l, s.prefix.trim(), s.name.trim(),
                onAudio = { from, pcm, rate -> onReplyAudio(from, pcm, rate) },
                onSentence = { from, text ->
                    if (phase == Phase.OFF) {
                        pendingText.getOrPut(from) { StringBuilder() }.append(text).append(' ')
                    } else {
                        _ui.update { it.copy(reply = if (it.reply.isBlank()) "$from: $text" else "${it.reply} $text") }
                    }
                },
                onEnd = { from, _ -> onReplyEnd(from) },
                onNotice = ::onNotice)
        } catch (e: Exception) {
            l.close()
            throw e
        }
        val apps = try { t.directory() } catch (e: Exception) { t.close(); l.close(); throw e }
        link = l
        trunk = t
        // Remember the config only once it has worked.
        prefs.edit().putString("endpoint", s.endpoint.trim()).putString("prefix", s.prefix.trim())
            .putString("name", s.name.trim()).apply()
        _ui.update { it.copy(connected = true, apps = others(apps), destination = null) }
        log("registered as ${t.name} on ${s.endpoint}")
        startOutbox()
    }

    fun disconnect() = io("disconnect") {
        flushJob?.cancel()
        flushJob = null
        endSession()
        trunk?.close()
        trunk = null
        link?.close()
        link = null
        _ui.update { it.copy(connected = false, apps = emptyList(), destination = null) }
        log("disconnected")
    }

    fun refresh() = io("refresh") {
        val apps = trunk?.directory() ?: return@io
        _ui.update { s -> s.copy(apps = others(apps),
            destination = s.destination.takeIf { d -> apps.any { it.name == d } }) }
    }

    /** The one button: open a session, or close it from any phase. Caller holds RECORD_AUDIO. */
    fun toggle() = io("toggle") {
        if (phase != Phase.OFF) {
            endSession()
            log("session closed")
            return@io
        }
        if (_ui.value.recording) error("Stop the memo first")
        val to = _ui.value.destination ?: error("Pick who to talk to first")
        trunk ?: error("Not connected")
        _ui.update { it.copy(transcript = "", reply = "") }
        log("session open with $to")
        listen(opening = true)
    }

    // --- the session ------------------------------------------------------------------------

    private val sessionLock = Any()

    /**
     * Open the mic for the next turn. Callbacks that arrive late ("listen again" after a
     * reply, a timeout or an empty transcript) do nothing once the session is closed, so
     * they can't reopen the mic behind your back.
     */
    private fun listen(opening: Boolean = false) {
        synchronized(sessionLock) {
            if (!opening && phase == Phase.OFF) return
            preRoll.clear()
            setPhase(Phase.LISTENING)
            try { mic.start() } catch (e: Exception) { fail("mic", e); setPhase(Phase.OFF) }
        }
    }

    /** Close the mic while waiting for a reply, unless the next turn has already begun. */
    private fun pauseMic() {
        synchronized(sessionLock) {
            if (phase == Phase.WAITING || phase == Phase.OFF) mic.stop()
        }
    }

    private fun endSession() {
        synchronized(sessionLock) {
            setPhase(Phase.OFF)
            waitJob?.cancel()
            mic.stop()
        }
        speaker.flush()
        _ui.update { it.copy(level = 0) }
    }

    /** Mic thread: find the start of speech, stream the turn, end it after silence. */
    private fun onFrame(frame: ByteArray) {
        val t = trunk ?: return
        val to = _ui.value.destination ?: return
        val now = SystemClock.elapsedRealtime()
        val level = rms(frame)
        if (now - lastLevelUi > 100) { lastLevelUi = now; _ui.update { it.copy(level = level) } }
        val loud = level >= _ui.value.threshold
        when (phase) {
            Phase.LISTENING -> {
                preRoll.addLast(frame)
                if (preRoll.size > PRE_ROLL_FRAMES) preRoll.removeFirst()
                if (!loud) return
                turn = t.newTurn(); seq = 0; turnStart = now; lastVoice = now
                _ui.update { it.copy(transcript = "", reply = "") }
                setPhase(Phase.TALKING)
                while (preRoll.isNotEmpty()) send(t, to, preRoll.removeFirst(), false)
            }
            Phase.TALKING -> {
                if (loud) lastVoice = now
                val done = now - lastVoice >= _ui.value.silenceMs || now - turnStart >= MAX_TURN_MS
                send(t, to, frame, false)
                if (done) {
                    send(t, to, ByteArray(0), true)
                    setPhase(Phase.WAITING)
                    viewModelScope.launch(Dispatchers.IO) { pauseMic() }   // closed until the reply plays
                    startReplyTimer()
                }
            }
            else -> Unit
        }
    }

    private fun send(t: Trunk, to: String, frame: ByteArray, end: Boolean) {
        try { t.sendFrame(to, turn, seq++, frame, end) } catch (e: Exception) { /* drop; notices will tell */ }
    }

    private fun startReplyTimer() {
        waitJob?.cancel()
        waitJob = viewModelScope.launch(Dispatchers.IO) {
            delay(REPLY_TIMEOUT_MS)
            if (phase == Phase.WAITING) {
                log("no reply in ${REPLY_TIMEOUT_MS / 1000} s; listening again")
                listen()
            }
        }
    }

    private fun onReplyAudio(from: String, pcm: ByteArray, rate: Int) {
        if (phase == Phase.OFF) {
            // No session open: keep it for the inbox (a chime, then you tap to play).
            pendingAudio.getOrPut(from) { ByteArrayOutputStream() }.write(pcm)
            pendingRate[from] = rate
            return
        }
        if (phase != Phase.PLAYING) { waitJob?.cancel(); setPhase(Phase.PLAYING) }
        speaker.enqueue(pcm, rate)
    }

    private fun onReplyEnd(from: String) {
        if (phase == Phase.OFF) {
            val pcm = pendingAudio.remove(from)?.toByteArray() ?: ByteArray(0)
            val text = pendingText.remove(from)?.toString()?.trim() ?: ""
            val rate = pendingRate.remove(from) ?: Protocol.DEFAULT_OUT_RATE
            if (pcm.isEmpty() && text.isEmpty()) return
            val item = InboxItem(UUID.randomUUID().toString().take(8), from, text, System.currentTimeMillis())
            if (pcm.isNotEmpty()) inboxAudio[item.id] = pcm to rate
            _ui.update { it.copy(inbox = it.inbox + item) }
            chime?.startTone(ToneGenerator.TONE_PROP_ACK, 250)
            log("message from $from waiting: tap to play")
            return
        }
        speaker.afterDrain {
            if (phase == Phase.PLAYING || phase == Phase.WAITING) {
                viewModelScope.launch(Dispatchers.IO) { listen() }
            }
        }
    }

    private fun onNotice(n: JSONObject) {
        sending[n.optString("turn")]?.let { done ->
            when (n.optString("event")) {
                "delivered" -> done.complete("delivered")
                "error" -> done.complete("error: ${n.optString("reason")}")
                "transcribed" -> if (n.optString("text").isBlank()) done.complete("empty")
            }
            if (n.optString("event") in setOf("delivered", "error", "transcribed", "queued")) return
        }
        when (n.optString("event")) {
            "transcribed" -> {
                val text = n.optString("text")
                _ui.update { it.copy(transcript = text) }
                if (text.isBlank() && phase == Phase.WAITING) {
                    log("nothing heard; listening again")
                    viewModelScope.launch(Dispatchers.IO) { waitJob?.cancel(); listen() }
                }
            }
            "error" -> {
                log("SaH: ${n.optString("reason")}")
                if (phase == Phase.WAITING) viewModelScope.launch(Dispatchers.IO) { waitJob?.cancel(); listen() }
            }
            "ended" -> {
                // SaH ended this turn (a 2 s pause, or the end word): stop sending, as after silence.
                if (phase == Phase.TALKING && n.optString("turn") == turn) {
                    setPhase(Phase.WAITING)
                    viewModelScope.launch(Dispatchers.IO) { pauseMic() }   // closed until the reply plays
                    startReplyTimer()
                }
            }
            "delivered" -> log("delivered to ${n.optString("to")}")
            "shutdown" -> {
                log("SaH is shutting down")
                disconnect()
                _ui.update { it.copy(error = "SaH shut down. Connect again once the server is back.") }
            }
        }
    }

    // --- memos -----------------------------------------------------------------------------

    /** Record a memo, or stop and keep it. Works offline. Caller holds RECORD_AUDIO. */
    fun toggleMemo() = io("memo") {
        if (_ui.value.recording) {
            memoMic.stop()
            val pcm = synchronized(memoBuf) { memoBuf.toByteArray().also { memoBuf.reset() } }
            _ui.update { it.copy(recording = false, recordingMs = 0) }
            if (pcm.size < Protocol.FRAME_BYTES * 10) { log("memo too short; not kept"); return@io }
            val memo = outbox.add(pcm, memoStart)
            refreshMemos()
            log("memo kept (${memo.durationMs / 1000} s)")
            if (trunk != null) startOutbox()
            return@io
        }
        if (phase != Phase.OFF) error("Close the session first")
        synchronized(memoBuf) { memoBuf.reset() }
        memoStart = System.currentTimeMillis()
        memoMic.start()
        _ui.update { it.copy(recording = true, recordingMs = 0) }
    }

    private fun onMemoFrame(frame: ByteArray) {
        val size = synchronized(memoBuf) { memoBuf.write(frame); memoBuf.size() }
        val ms = size / 2 * 1000L / Protocol.AUDIO_IN_RATE
        if (ms / 1000 != _ui.value.recordingMs / 1000) _ui.update { it.copy(recordingMs = ms) }
    }

    fun playMemo(id: String) {
        outbox.pcm(id)?.let { speaker.enqueue(it, Protocol.AUDIO_IN_RATE) }
    }
    fun deleteMemo(id: String) = io("delete memo") { outbox.remove(id); refreshMemos() }
    fun moveMemo(id: String, delta: Int) = io("move memo") { outbox.move(id, delta); refreshMemos() }
    fun sortMemosByTime() = io("sort memos") { outbox.sortByTime(); refreshMemos() }
    /** sendAt: ms since the epoch, or 0 to send as soon as connected. */
    fun scheduleMemo(id: String, sendAt: Long) = io("schedule memo") {
        outbox.schedule(id, sendAt)
        refreshMemos()
        if (trunk != null) startOutbox()
    }

    private fun refreshMemos() = _ui.update { it.copy(memos = outbox.list()) }

    /** While connected: send due memos to simon, in order, one at a time, each confirmed. */
    private fun startOutbox() {
        if (flushJob?.isActive == true) return
        flushJob = viewModelScope.launch(Dispatchers.IO) {
            while (isActive && trunk != null) {
                try { sendDueMemos() } catch (e: Exception) { log("outbox: ${e.message}") }
                delay(OUTBOX_CHECK_MS)
            }
        }
    }

    private suspend fun sendDueMemos() {
        for (memo in outbox.due(System.currentTimeMillis())) {
            val t = trunk ?: return
            val pcm = outbox.pcm(memo.id) ?: continue
            val turnId = "memo-" + memo.id
            val extra = JSONObject().put("spool", true).put("memo", memo.id)
                .put("recorded_at", iso.format(Date(memo.recordedAt)))
            val done = CompletableDeferred<String>()
            sending[turnId] = done
            try {
                var seq = 0
                var off = 0
                while (off < pcm.size) {
                    val n = minOf(Protocol.FRAME_BYTES, pcm.size - off)
                    t.sendFrame(MEMO_TO, turnId, seq++, pcm.copyOfRange(off, off + n), false, extra)
                    off += n
                }
                t.sendFrame(MEMO_TO, turnId, seq, ByteArray(0), true, extra)
                when (val outcome = withTimeoutOrNull(MEMO_CONFIRM_MS) { done.await() }) {
                    "delivered" -> { outbox.remove(memo.id); log("memo sent to $MEMO_TO") }
                    "empty" -> { outbox.hold(memo.id); log("memo: no speech heard; kept, not sent") }
                    null -> { log("memo: no answer from SaH; will retry"); return }
                    else -> { log("memo: $outcome; will retry"); return }
                }
            } finally {
                sending.remove(turnId)
                refreshMemos()
            }
        }
    }

    // --- inbox (arrived while idle) ---------------------------------------------------------

    fun playInbox(id: String) {
        inboxAudio[id]?.let { (pcm, rate) -> speaker.enqueue(pcm, rate) }
    }

    fun deleteInbox(id: String) {
        inboxAudio.remove(id)
        _ui.update { s -> s.copy(inbox = s.inbox.filter { it.id != id }) }
    }

    private val iso = SimpleDateFormat("yyyy-MM-dd'T'HH:mm:ssXXX", Locale.US)
        .apply { timeZone = TimeZone.getDefault() }

    // --- helpers ----------------------------------------------------------------------------

    private fun setPhase(p: Phase) {
        phase = p
        _ui.update { it.copy(phase = p) }
    }

    private fun others(apps: List<AppEntry>) = apps.filter { it.name != trunk?.name }

    private fun rms(frame: ByteArray): Int {
        var sum = 0.0
        val n = frame.size / 2
        for (i in 0 until n) {
            val v = ((frame[2 * i + 1].toInt() shl 8) or (frame[2 * i].toInt() and 0xFF)).toDouble()
            sum += v * v
        }
        return if (n == 0) 0 else sqrt(sum / n).toInt()
    }

    private fun defaultName(): String =
        ("phone-" + Build.MODEL.lowercase().replace(Regex("[^a-z0-9]+"), "-")).trim('-').take(32)

    private val clock = SimpleDateFormat("HH:mm:ss", Locale.US)
    private fun log(line: String) =
        _ui.update { it.copy(log = (listOf("${clock.format(Date())}  $line") + it.log).take(60)) }

    private fun fail(what: String, e: Throwable) {
        val msg = e.message ?: e.javaClass.simpleName
        log("$what failed: $msg")
        _ui.update { it.copy(error = msg) }
    }

    private fun io(what: String, block: suspend () -> Unit) {
        viewModelScope.launch(Dispatchers.IO) {
            _ui.update { it.copy(busy = true) }
            try { block() } catch (e: Exception) { fail(what, e) }
            finally { _ui.update { it.copy(busy = false) } }
        }
    }

    override fun onCleared() {
        phase = Phase.OFF
        mic.stop()
        memoMic.stop()
        chime?.release()
        speaker.release()
        trunk?.close()
        link?.close()
    }
}
