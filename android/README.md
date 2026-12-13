# Agents-At-Home (AAH) phone app (Android)

A test jig for the switchboard-at-home trunk. The phone registers as an audio app, lists the other registered apps, and lets you talk to one with a single button. Built with Kotlin and Jetpack Compose. Zenoh comes from `org.eclipse.zenoh:zenoh-kotlin-android:1.9.0`, which talks to zenohd 1.10.2 fine.

**Why 1.9.0:** 1.10.1 switched to a new native layer (`libzenoh_flat_jni.so`) that crashes on Android as soon as a message arrives. Its native threads look up `io.zenoh.jni.pubsub.EntityGlobalId` and can't see the app's classes. Check for a fixed 1.10.x release before moving up. On phones with 16 KB memory pages, Android warns that 1.9.0's `libzenoh_jni.so` isn't 16 KB aligned. It still runs, but the Play Store would reject it.

## Build and install

You need Android Studio (it bundles JDK 17) and a phone on **Android 11 or later**, because zenoh-kotlin requires API 30.

1. In Android Studio, choose **Open** and pick this `android/` folder. Let Gradle sync.
2. Turn on USB debugging on the phone, plug it in, and press **Run**.

## Use

1. On the server, `sah serve` must be running, plus at least one other app, for example `sah test-app --name echo`.
2. In the app, enter:
   - the router endpoint by IP, for example `tcp/192.168.1.20:7447`
   - the prefix `sah`
   - a name for this phone: lowercase `a–z`, `0–9` and `-`
   
   Then tap **Connect**. The app saves this setup only after it registers and loads the directory successfully.
3. Pick who to talk to from the list. Use **Refresh** if an app started after you connected.
4. Tap the big button to open a session. Tap it again to close the session, whatever it's doing.

A session runs in a loop:

| Phase | What happens |
|---|---|
| Listening | The mic is open and waiting for speech. Speech starts when the mic level crosses the threshold. |
| Hearing you | Frames stream to SaH, with 300 ms of pre-roll. The turn ends after the silence setting (1.2 s by default), or at 30 s. |
| Waiting for reply | The mic is closed. If nothing comes back within 30 s, or SaH reports that it heard nothing, the app goes back to Listening. |
| Playing reply | The reply plays in the sender's voice. When it finishes, the mic reopens and the app is Listening again. |

The mic level is shown next to the threshold setting. Set the threshold above the level you see while you're quiet and below the level while you talk. Both settings are remembered.

The mic uses `VOICE_COMMUNICATION`, so the phone's echo canceller and noise suppressor are on. The screen stays on during a session.

## How it maps to the protocol

| Step | Code |
|---|---|
| query `<root>/register` with `{"name", "format": "audio", "kind": "user"}` | `Trunk` init |
| liveliness token on `keys.live`; subscribe to `keys.inbox` (`<root>/*/<name>`) | `Trunk` init |
| query `<root>/directory` | `Trunk.directory` |
| 640-byte frames on `keys.publisher`, metadata in the attachment, `end: true` on the last frame | `TerminalViewModel.onFrame` → `Trunk.sendFrame` |
| reply audio, with `text` on each sentence's first chunk, and the end frame | `Trunk.onSample` → `Speaker` |
| SaH notices (`transcribed`, `delivered`, `error`, `shutdown`) from sender `stt-tts` | `TerminalViewModel.onNotice` |

The steps run in the same order as `TrunkApp` in `switchboard_at_home/client.py`.

## Not yet

- Input bindings and learn mode. Only tap → toggle session exists today.
- Background mode: a media session plus a foreground service of type `microphone`.
- An SQLite cache, TLS to the router, and end-to-end encryption.
