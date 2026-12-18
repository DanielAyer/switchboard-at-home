package io.github.danielayer.stttts.terminal

import android.annotation.SuppressLint
import android.media.AudioAttributes
import android.media.AudioFormat
import android.media.AudioRecord
import android.media.AudioTrack
import android.media.MediaRecorder
import java.util.concurrent.LinkedBlockingQueue
import java.util.concurrent.TimeUnit

/** Mic: 16 kHz mono 16-bit, delivered as 640-byte (20 ms) little-endian frames. */
class Mic(private val onFrame: (ByteArray) -> Unit) {
    /** One open recording. Its own stop flag, so an old thread can never be revived. */
    private class Session(val rec: AudioRecord) {
        @Volatile var running = true
        var thread: Thread? = null
    }

    private var current: Session? = null

    /** Caller must hold RECORD_AUDIO. */
    @SuppressLint("MissingPermission")
    @Synchronized
    fun start() {
        if (current != null) return
        val minBuf = AudioRecord.getMinBufferSize(
            Protocol.AUDIO_IN_RATE, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT)
        // VOICE_COMMUNICATION turns on the phone's own echo canceller / noise suppressor.
        val rec = AudioRecord(
            MediaRecorder.AudioSource.VOICE_COMMUNICATION, Protocol.AUDIO_IN_RATE,
            AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT,
            maxOf(minBuf, Protocol.FRAME_BYTES * 8))
        if (rec.state != AudioRecord.STATE_INITIALIZED) {
            rec.release()
            throw IllegalStateException("Microphone could not be opened")
        }
        try {
            rec.startRecording()
        } catch (e: Exception) {
            rec.release()
            throw e
        }
        val s = Session(rec)
        current = s
        s.thread = Thread({
            val samples = ShortArray(Protocol.FRAME_BYTES / 2)
            try {
                while (s.running) {
                    var got = 0
                    while (s.running && got < samples.size) {
                        val n = rec.read(samples, got, samples.size - got)
                        if (n <= 0) { s.running = false; break }
                        got += n
                    }
                    if (got < samples.size) break
                    val frame = ByteArray(Protocol.FRAME_BYTES)
                    for (i in samples.indices) {
                        val v = samples[i].toInt()
                        frame[2 * i] = (v and 0xFF).toByte()
                        frame[2 * i + 1] = ((v shr 8) and 0xFF).toByte()
                    }
                    try { onFrame(frame) } catch (_: Exception) { }
                }
            } finally {
                s.running = false
                synchronized(s) { runCatching { rec.stop() }; rec.release() }
            }
        }, "mic").apply { start() }
    }

    /** Stop and release the mic. Safe to call from any thread, any number of times. */
    @Synchronized
    fun stop() {
        val s = current ?: return
        current = null
        s.running = false
        // Wake a blocked read() so the thread ends now; it releases the recorder itself.
        synchronized(s) { runCatching { s.rec.stop() } }
        val t = s.thread
        if (t != null && t !== Thread.currentThread()) t.join(2000)
    }
}

/**
 * Speaker: plays PCM as it arrives. SaH sends a reply as fast as it synthesizes it, so the
 * queue can run seconds ahead of playback. afterDrain() runs a callback once everything
 * queued before it has played. flush() drops everything (closing the session).
 */
class Speaker {
    private sealed interface Item
    private class Pcm(val data: ByteArray, val rate: Int) : Item
    private class Drained(val callback: () -> Unit) : Item

    private val queue = LinkedBlockingQueue<Item>()
    @Volatile private var running = true
    @Volatile private var generation = 0
    private var track: AudioTrack? = null
    private var trackRate = 0
    private val lock = Object()

    private val worker = Thread({
        while (running) {
            val item = queue.poll(200, TimeUnit.MILLISECONDS) ?: continue
            val gen = generation
            when (item) {
                is Pcm -> {
                    val t = synchronized(lock) { trackFor(item.rate) }
                    var off = 0
                    while (running && off < item.data.size && gen == generation) {
                        val n = t.write(item.data, off, minOf(item.data.size - off, 4096))
                        if (n <= 0) break
                        off += n
                    }
                }
                is Drained -> {
                    // write() blocks while the track's buffer is full, so at most one buffer is
                    // still unplayed here: wait that long, then report.
                    val ms = synchronized(lock) {
                        track?.let { it.bufferSizeInFrames * 1000L / trackRate } ?: 0L
                    }
                    Thread.sleep(ms + 100)
                    if (gen == generation) item.callback()
                }
            }
        }
    }, "speaker").apply { start() }

    fun enqueue(pcm: ByteArray, rate: Int) {
        if (pcm.isNotEmpty()) queue.offer(Pcm(pcm, rate))
    }

    fun afterDrain(callback: () -> Unit) {
        queue.offer(Drained(callback))
    }

    fun flush() {
        generation++
        queue.clear()
        synchronized(lock) {
            track?.let { it.pause(); it.flush(); it.play() }
        }
    }
    private fun trackFor(rate: Int): AudioTrack {
        track?.let { if (trackRate == rate) return it }
        track?.release()
        val minBuf = AudioTrack.getMinBufferSize(
            rate, AudioFormat.CHANNEL_OUT_MONO, AudioFormat.ENCODING_PCM_16BIT)
        val t = AudioTrack.Builder()
            .setAudioAttributes(AudioAttributes.Builder()
                .setUsage(AudioAttributes.USAGE_MEDIA)
                .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH)
                .build())
            .setAudioFormat(AudioFormat.Builder()
                .setSampleRate(rate)
                .setChannelMask(AudioFormat.CHANNEL_OUT_MONO)
                .setEncoding(AudioFormat.ENCODING_PCM_16BIT)
                .build())
            .setBufferSizeInBytes(maxOf(minBuf, rate * 2 / 5))   // ~200 ms
            .setTransferMode(AudioTrack.MODE_STREAM)
            .build()
        t.play()
        track = t
        trackRate = rate
        return t
    }

    fun release() {
        running = false
        queue.clear()
        worker.join(500)
        synchronized(lock) { track?.release(); track = null }
    }
}
