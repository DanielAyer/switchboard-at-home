package io.github.danielayer.stttts.terminal

import android.Manifest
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

    // Keep the screen on during a session, so the app stays live.
    val view = LocalView.current
    DisposableEffect(ui.phase) {
        view.keepScreenOn = ui.phase != Phase.OFF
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
        if (!ui.connected) {
            ConnectScreen(ui, vm)
            Spacer(Modifier.weight(1f))
            EventLog(ui.log, Modifier.fillMaxWidth().height(140.dp))
        } else {
            TalkScreen(ui, vm, ::toggle)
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
