package io.github.danielayer.stttts.terminal

import android.Manifest
import android.app.DatePickerDialog
import android.app.TimePickerDialog
import android.content.Context
import android.content.pm.PackageManager
import android.os.Bundle
import androidx.activity.ComponentActivity
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.compose.setContent
import androidx.activity.result.contract.ActivityResultContracts
import androidx.activity.viewModels
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ColumnScope
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.safeDrawingPadding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.material3.Button
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.Card
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.material3.darkColorScheme
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalView
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.core.content.ContextCompat
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import java.text.SimpleDateFormat
import java.util.Calendar
import java.util.Date
import java.util.Locale

class MainActivity : ComponentActivity() {
    private val vm: TerminalViewModel by viewModels()

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContent {
            MaterialTheme(colorScheme = darkColorScheme()) {
                Surface(Modifier.fillMaxSize()) { App(vm) }
            }
        }
    }
}

@Composable
private fun App(vm: TerminalViewModel) {
    val ui by vm.ui.collectAsStateWithLifecycle()
    val context = LocalContext.current
    val askMic = rememberLauncherForActivityResult(ActivityResultContracts.RequestPermission()) { ok ->
        if (ok) vm.toggle()
    }
    fun toggle() {
        val has = ContextCompat.checkSelfPermission(context, Manifest.permission.RECORD_AUDIO) ==
            PackageManager.PERMISSION_GRANTED
        if (has || ui.phase != Phase.OFF) vm.toggle() else askMic.launch(Manifest.permission.RECORD_AUDIO)
    }
    val askMicForMemo = rememberLauncherForActivityResult(ActivityResultContracts.RequestPermission()) { ok ->
        if (ok) vm.toggleMemo()
    }
    fun toggleMemo() {
        val has = ContextCompat.checkSelfPermission(context, Manifest.permission.RECORD_AUDIO) ==
            PackageManager.PERMISSION_GRANTED
        if (has || ui.recording) vm.toggleMemo() else askMicForMemo.launch(Manifest.permission.RECORD_AUDIO)
    }
    var tab by rememberSaveable { mutableStateOf("main") }

    // Keep the screen on during a session or a recording, so the app stays live.
    val view = LocalView.current
    DisposableEffect(ui.phase, ui.recording) {
        view.keepScreenOn = ui.phase != Phase.OFF || ui.recording
        onDispose { view.keepScreenOn = false }
    }

    Column(Modifier.fillMaxSize().safeDrawingPadding().padding(16.dp),
        verticalArrangement = Arrangement.spacedBy(12.dp)) {
        ui.error?.let { msg ->
            Card(Modifier.fillMaxWidth()) {
                Row(Modifier.padding(12.dp), verticalAlignment = Alignment.CenterVertically) {
                    Text(msg, Modifier.weight(1f), color = MaterialTheme.colorScheme.error)
                    OutlinedButton(onClick = vm::clearError) { Text("OK") }
                }
            }
        }
        // Tabs: the main screen (Connect or Talk), memos (works offline), and messages.
        Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
            TabButton(if (ui.connected) "Talk" else "Connect", tab == "main") { tab = "main" }
            TabButton("Memos (${ui.memos.size})" + if (ui.recording) " ●" else "", tab == "memos") { tab = "memos" }
            TabButton("Messages (${ui.inbox.size})", tab == "inbox") { tab = "inbox" }
        }
        when {
            tab == "memos" -> MemoScreen(ui, vm, ::toggleMemo)
            tab == "inbox" -> InboxScreen(ui, vm)
            !ui.connected -> {
                ConnectScreen(ui, vm)
                Spacer(Modifier.weight(1f))
                EventLog(ui.log, Modifier.fillMaxWidth().height(140.dp))
            }
            else -> TalkScreen(ui, vm, ::toggle)
        }
    }
}

@Composable
private fun ConnectScreen(ui: UiState, vm: TerminalViewModel) {
    Text("Agents-At-Home (AAH)", style = MaterialTheme.typography.headlineSmall)
    OutlinedTextField(ui.endpoint, vm::setEndpoint, Modifier.fillMaxWidth(),
        label = { Text("Zenoh router (e.g. tcp/192.168.1.20:7447)") }, singleLine = true)
    OutlinedTextField(ui.prefix, vm::setPrefix, Modifier.fillMaxWidth(),
        label = { Text("Prefix") }, singleLine = true)
    OutlinedTextField(ui.name, vm::setName, Modifier.fillMaxWidth(),
        label = { Text("This phone's name (a-z, 0-9, -)") }, singleLine = true)
    Button(onClick = vm::connect, enabled = !ui.busy, modifier = Modifier.fillMaxWidth()) {
        Text(if (ui.busy) "Connecting…" else "Connect")
    }
}

@Composable
private fun ColumnScope.TalkScreen(ui: UiState, vm: TerminalViewModel, toggle: () -> Unit) {
    val idle = ui.phase == Phase.OFF
    Row(verticalAlignment = Alignment.CenterVertically) {
        Text(ui.name, style = MaterialTheme.typography.titleLarge, modifier = Modifier.weight(1f))
        OutlinedButton(onClick = vm::refresh, enabled = idle && !ui.busy) { Text("Refresh") }
        Spacer(Modifier.size(8.dp))
        OutlinedButton(onClick = vm::disconnect) { Text("Disconnect") }
    }
    Text("Talk to", style = MaterialTheme.typography.labelLarge)
    if (ui.apps.isEmpty()) Text("No other apps registered. Start one, e.g. `sah test-app`, then Refresh.")
    LazyColumn(Modifier.fillMaxWidth().heightIn(max = 160.dp),
        verticalArrangement = Arrangement.spacedBy(4.dp)) {
        items(ui.apps, key = { it.name }) { a ->
            val picked = a.name == ui.destination
            OutlinedButton(onClick = { vm.setDestination(a.name) }, enabled = idle,
                modifier = Modifier.fillMaxWidth(),
                colors = if (picked) ButtonDefaults.outlinedButtonColors(
                    containerColor = MaterialTheme.colorScheme.primaryContainer) else ButtonDefaults.outlinedButtonColors()) {
                Text("${a.name}  ·  ${a.kind}", Modifier.weight(1f))
            }
        }
    }
    if (ui.transcript.isNotBlank()) Text("You: ${ui.transcript}", Modifier.fillMaxWidth())
    if (ui.reply.isNotBlank()) Text(ui.reply, Modifier.fillMaxWidth())
    Spacer(Modifier.weight(1f))
    val (label, color) = when (ui.phase) {
        Phase.OFF -> "Tap to start" to Color(0xFF1565C0)
        Phase.LISTENING -> "Listening" to Color(0xFFC62828)
        Phase.TALKING -> "Hearing you" to Color(0xFFE65100)
        Phase.WAITING -> "Waiting for reply" to Color(0xFF6A1B9A)
        Phase.PLAYING -> "Playing reply" to Color(0xFF2E7D32)
    }
    Button(onClick = toggle, shape = CircleShape, enabled = !idle || ui.destination != null,
        colors = ButtonDefaults.buttonColors(containerColor = color),
        modifier = Modifier.size(220.dp).align(Alignment.CenterHorizontally)) {
        Text(if (idle) label else "$label\ntap to stop", fontSize = 20.sp,
            textAlign = TextAlign.Center, color = Color.White)
    }
    Spacer(Modifier.weight(1f))
    Stepper("Mic level ${ui.level} · threshold", ui.threshold, 50) { vm.setThreshold(it.coerceIn(50, 5000)) }
    Stepper("Silence ends turn (ms)", ui.silenceMs, 100) { vm.setSilenceMs(it.coerceIn(300, 10000)) }
    EventLog(ui.log, Modifier.fillMaxWidth().height(110.dp))
}

@Composable
private fun TabButton(label: String, picked: Boolean, onClick: () -> Unit) {
    OutlinedButton(onClick = onClick, colors = if (picked) ButtonDefaults.outlinedButtonColors(
        containerColor = MaterialTheme.colorScheme.primaryContainer) else ButtonDefaults.outlinedButtonColors()) {
        Text(label)
    }
}

private val clockFmt = SimpleDateFormat("EEE d MMM HH:mm", Locale.getDefault())
private fun whenText(ms: Long) = clockFmt.format(Date(ms))

/** Pick a date, then a time; calls back with ms since the epoch. */
private fun pickTime(context: Context, done: (Long) -> Unit) {
    val c = Calendar.getInstance()
    DatePickerDialog(context, { _, y, m, d ->
        TimePickerDialog(context, { _, h, min ->
            val at = Calendar.getInstance().apply { set(y, m, d, h, min, 0) }
            done(at.timeInMillis)
        }, c.get(Calendar.HOUR_OF_DAY), c.get(Calendar.MINUTE), true).show()
    }, c.get(Calendar.YEAR), c.get(Calendar.MONTH), c.get(Calendar.DAY_OF_MONTH)).show()
}

/** Record memos (offline too) and manage the outbox: play, reorder, schedule, delete. */
@Composable
private fun ColumnScope.MemoScreen(ui: UiState, vm: TerminalViewModel, toggleMemo: () -> Unit) {
    val context = LocalContext.current
    Button(onClick = toggleMemo, enabled = ui.recording || ui.phase == Phase.OFF,
        colors = ButtonDefaults.buttonColors(containerColor = if (ui.recording) Color(0xFFC62828) else Color(0xFF1565C0)),
        modifier = Modifier.fillMaxWidth().height(64.dp)) {
        Text(if (ui.recording) "Stop and keep (${ui.recordingMs / 1000} s)" else "Record a memo",
            fontSize = 18.sp, color = Color.White)
    }
    Row(verticalAlignment = Alignment.CenterVertically) {
        Text(if (ui.connected) "Sent to simon in this order when due" else "Sent to simon once you connect",
            Modifier.weight(1f), style = MaterialTheme.typography.bodySmall)
        OutlinedButton(onClick = vm::sortMemosByTime, enabled = ui.memos.size > 1) { Text("Sort by time") }
    }
    if (ui.memos.isEmpty()) Text("No memos waiting.")
    LazyColumn(Modifier.fillMaxWidth().weight(1f), verticalArrangement = Arrangement.spacedBy(6.dp)) {
        items(ui.memos, key = { it.id }) { m ->
            Card(Modifier.fillMaxWidth()) {
                Column(Modifier.padding(8.dp)) {
                    val sched = when {
                        m.held -> " · no speech heard: reschedule or delete"
                        m.sendAt > 0 -> " · sends ${whenText(m.sendAt)}"
                        else -> ""
                    }
                    Text("${whenText(m.recordedAt)} · ${m.durationMs / 1000} s$sched",
                        style = MaterialTheme.typography.bodySmall)
                    Row(horizontalArrangement = Arrangement.spacedBy(4.dp)) {
                        OutlinedButton(onClick = { vm.playMemo(m.id) }) { Text("▶") }
                        OutlinedButton(onClick = { vm.moveMemo(m.id, -1) }) { Text("▲") }
                        OutlinedButton(onClick = { vm.moveMemo(m.id, 1) }) { Text("▼") }
                        OutlinedButton(onClick = { pickTime(context) { vm.scheduleMemo(m.id, it) } }) { Text("Time") }
                        if (m.sendAt > 0 || m.held) OutlinedButton(onClick = { vm.scheduleMemo(m.id, 0) }) { Text("Now") }
                        OutlinedButton(onClick = { vm.deleteMemo(m.id) }) { Text("✕") }
                    }
                }
            }
        }
    }
}

/** Messages that arrived while no session was open (each one chimed). */
@Composable
private fun ColumnScope.InboxScreen(ui: UiState, vm: TerminalViewModel) {
    if (ui.inbox.isEmpty()) Text("No messages waiting. Messages that arrive while you're not in a session show up here with a chime.")
    LazyColumn(Modifier.fillMaxWidth().weight(1f), verticalArrangement = Arrangement.spacedBy(6.dp)) {
        items(ui.inbox, key = { it.id }) { m ->
            Card(Modifier.fillMaxWidth()) {
                Row(Modifier.padding(8.dp), verticalAlignment = Alignment.CenterVertically) {
                    Column(Modifier.weight(1f)) {
                        Text("${m.from} · ${whenText(m.at)}", style = MaterialTheme.typography.labelLarge)
                        if (m.text.isNotBlank()) Text(m.text, style = MaterialTheme.typography.bodySmall)
                    }
                    OutlinedButton(onClick = { vm.playInbox(m.id) }) { Text("▶") }
                    Spacer(Modifier.size(4.dp))
                    OutlinedButton(onClick = { vm.deleteInbox(m.id) }) { Text("✕") }
                }
            }
        }
    }
}

@Composable
private fun Stepper(label: String, value: Int, step: Int, set: (Int) -> Unit) {
    Row(verticalAlignment = Alignment.CenterVertically) {
        Text("$label: $value", Modifier.weight(1f), style = MaterialTheme.typography.bodySmall)
        OutlinedButton(onClick = { set(value - step) }) { Text("−") }
        Spacer(Modifier.size(4.dp))
        OutlinedButton(onClick = { set(value + step) }) { Text("+") }
    }
}

@Composable
private fun EventLog(lines: List<String>, modifier: Modifier) {
    Box(modifier) {
        LazyColumn {
            items(lines) { Text(it, fontFamily = FontFamily.Monospace, fontSize = 11.sp, color = Color.Gray) }
        }
    }
}
