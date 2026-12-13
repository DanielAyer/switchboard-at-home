package io.github.danielayer.stttts.terminal

import android.app.Application
import android.content.Context
import android.os.Build
import android.os.SystemClock
import androidx.lifecycle.AndroidViewModel
import androidx.lifecycle.viewModelScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.launch
import org.json.JSONObject
import java.text.SimpleDateFormat
import java.util.ArrayDeque
import java.util.Date
import java.util.Locale
import kotlin.math.sqrt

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
)

class TerminalViewModel(app: Application) : AndroidViewModel(app) {
    companion object {
        const val PRE_ROLL_FRAMES = 15        // 300 ms kept from before speech starts
        const val MAX_TURN_MS = 30_000L
        const val REPLY_TIMEOUT_MS = 30_000L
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
                onAudio = { _, pcm, rate -> onReplyAudio(pcm, rate) },
                onSentence = { from, text ->
                    _ui.update { it.copy(reply = if (it.reply.isBlank()) "$from: $text" else "${it.reply} $text") }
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
    }

    fun disconnect() = io("disconnect") {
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
        val to = _ui.value.destination ?: error("Pick who to talk to first")
        trunk ?: error("Not connected")
        _ui.update { it.copy(transcript = "", reply = "") }
        log("session open with $to")
        listen()
    }

    // --- the session ------------------------------------------------------------------------

    private fun listen() {
        preRoll.clear()
        setPhase(Phase.LISTENING)
        try { mic.start() } catch (e: Exception) { fail("mic", e); setPhase(Phase.OFF) }
    }

    private fun endSession() {
        setPhase(Phase.OFF)
        waitJob?.cancel()
        mic.stop()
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
                    viewModelScope.launch(Dispatchers.IO) { mic.stop() }   // closed until the reply plays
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

    private fun onReplyAudio(pcm: ByteArray, rate: Int) {
        if (phase == Phase.OFF) return
        if (phase != Phase.PLAYING) { waitJob?.cancel(); setPhase(Phase.PLAYING) }
        speaker.enqueue(pcm, rate)
    }

    private fun onReplyEnd(from: String) {
        if (phase == Phase.OFF) {
            log("message from $from ignored: no session open")
            return
        }
        speaker.afterDrain {
            if (phase == Phase.PLAYING || phase == Phase.WAITING) {
                viewModelScope.launch(Dispatchers.IO) { listen() }
            }
        }
    }

    private fun onNotice(n: JSONObject) {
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
                    viewModelScope.launch(Dispatchers.IO) { mic.stop() }   // closed until the reply plays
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
        speaker.release()
        trunk?.close()
        link?.close()
    }
}
