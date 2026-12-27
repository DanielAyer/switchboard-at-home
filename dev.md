---
component: switchboard-at-home
contract: 1
needs: stt-tts@1
updated: 2026-12-27
---
# switchboard-at-home (SaH, the trunk hub): development context

**Start here.** Clone `stt-tts`, `switchboard-at-home`, `sah-agents` and `agents_at_home` from github.com/DanielAyer side by side. Run `python3 agents_at_home/dev/devctx.py load switchboard-at-home` and read its output. It includes this file and the working rules.

This covers the Python service. The Android app in `android/` is its own component, `phone`, with its own `dev.md`.

## 1. Now

- **State:** working end to end with the phone and the agents.
- **In progress:** nothing.
- **Next:** see Backlog.

## 2. Contract

SaH sits in the middle of every message. An app registers one name and one format, sends to any other registered app, and receives in its own format.

### Keys

`<root>` is `<prefix>/stt-tts`; the prefix is `sah` by default.

| Key | Kind | Written by | Carries |
| --- | --- | --- | --- |
| `<root>/register` | query | app | registration |
| `<root>/directory` | query | anyone | `{"apps": [{"name", "format", "kind"}]}` |
| `<root>/<app>/live` | liveliness | app | presence |
| `<root>/<app>/publisher` | put | app | everything the app sends |
| `<root>/<sender>/<receiver>` | put | SaH | messages, in the receiver's format |
| `<root>/stt-tts/<app>` | put | SaH | notices |

<!-- check: switchboard_at_home/protocol.py :: ^VERSION = 3$ -->
<!-- check: switchboard_at_home/protocol.py :: ^DEFAULT_PREFIX = "sah"$ -->
<!-- check: switchboard_at_home/protocol.py :: ^HUB = "stt-tts" -->
<!-- check: switchboard_at_home/protocol.py :: ^AUDIO_IN_RATE = 16000$ -->
An app needs one subscription, `<root>/*/<self>`. The second-to-last segment is the sender.

### Joining

1. Query `register` with `{"name", "format", "kind"?}`. `format` is `audio` or `text`. `kind` defaults to `user` for audio and `agent` for text.
2. The reply is `{"ok": true, "version": 3, "name", "format", "kind", "keys": {"publisher", "inbox", "live"}, "audio": {"in_rate", "out_rate"}, "liveliness_grace_s"}`, or `{"ok": false, "reason"}`.
3. Declare the liveliness token within 30 s, or the registration is dropped.
4. Subscribe to `keys.inbox`.

- **Names:** 1–32 characters of `a-z`, `0-9`, `-`. Reserved: `stt-tts`, `publisher`, `live`, `register`, `directory`, `subscribe`. Don't use the command word (`computer`) either: SaH speaks to users under that name, though nothing refuses it yet.
- **A name that's online is refused.** To rejoin, drop the old token first and give SaH a moment to notice.
- **SaH remembers nobody across a restart.** A clean stop sends every app a `shutdown` notice; a crash sends nothing. Long-running apps must check the directory now and then, and register again.
<!-- check: switchboard_at_home/protocol.py :: RESERVED = frozenset\(\{HUB, "publisher", "live", "register", "directory", "subscribe"\}\) -->
<!-- check: switchboard_at_home/config.py :: "app_grace_s": 30 -->

### Messages

Payloads are only 16-bit little-endian mono PCM or UTF-8 text. Metadata is JSON in the Zenoh attachment:

| Field | Meaning |
| --- | --- |
| `from`, `to` | app names. `from` must match the publisher key, or the message is silently ignored |
| `format` | what this payload is |
| `turn`, `seq`, `end` | message id, frame number from 0, `true` on the last frame |
| `rate` | on audio |
| `text` | on the first audio chunk of each spoken sentence, from SaH |
| `spool`, `recorded_at`, `memo` | memo fields. SaH passes them through untouched, and only these |
| `stem`, `stem_id` | on a context signal, from SaH |

<!-- check: switchboard_at_home/hub.py :: ^PASS_THROUGH = \("spool", "recorded_at", "memo"\)$ -->

- Audio **to** SaH is 16 kHz. Audio **from** SaH states its `rate`.
- Every message from SaH ends with an empty frame marked `end`.
- `format` is per message: a text app may send audio to an audio app, and SaH passes it through unconverted.
- Messages are delivered whole and in the order they were queued, one at a time across all apps.
- A streamed text reply to an audio app (`seq` 0, 1, … then `end`) is spoken part by part. A gap over 30 s ends it.
- If no speech is heard, the receiver gets nothing and the sender gets `transcribed` with empty `text`.

### How a spoken turn ends

Audio for a text app is transcribed while it arrives. The turn ends at the first of: the sender's `end` frame, 2 s with no new words, 10 s with no frames, or 60 s of audio. When SaH ends it, the sender gets `ended`, and later frames of that turn are ignored.

A turn marked `spool: true` (a memo) is different: no pause rule, no commands, up to 10 minutes.
<!-- check: switchboard_at_home/config.py :: "end_silence_ms": 2000 -->
<!-- check: switchboard_at_home/config.py :: "turn_timeout_s": 10 -->
<!-- check: switchboard_at_home/hub.py :: ^MAX_TURN_S = 60\b -->
<!-- check: switchboard_at_home/hub.py :: ^MAX_MEMO_S = 600\b -->

### Spoken commands and stems

| Said | Effect |
| --- | --- |
| "computer pause" | parks the text so far, opens a new context |
| "computer resume" | sends the current context, closes it, continues the one before |
| "computer" and anything else | pauses, and asks what was meant |
| "sic computer" | the plain word |

Contexts nest per sender and expire after 30 minutes. At each step the receiver gets an **empty** message with `stem` = `pause`, `resume` or `drop`, and `stem_id`, in order with the text. A receiver that keeps routing state must follow them; others can ignore them. A turn split by commands arrives as several messages with ids `<turn>.0`, `<turn>.1`, …, and its notices use those ids.
<!-- check: switchboard_at_home/config.py :: "command_word": "computer" -->
<!-- check: switchboard_at_home/config.py :: "literal_words": \["sic"\] -->
<!-- check: switchboard_at_home/config.py :: "stem_timeout_s": 1800 -->

### Notices

JSON `{"event", "t", …}` from sender `stt-tts`:

| Event | Extra fields | Meaning |
| --- | --- | --- |
| `queued` | `turn`, `position` | the whole turn is waiting |
| `ended` | `turn`, `reason` | SaH ended the turn: stop sending |
| `transcribed` | `turn`, `text` | what was heard |
| `delivered` | `turn`, `to` | published to the receiver. Not proof that it acted |
| `error` | `turn`, `reason` | not delivered |
| `paused`, `resumed` | `turn`, `depth` (`command` on `paused`) | context changes |
| `dropped` | `stem_id` | a paused context expired |
| `shutdown` | `reason` | SaH is stopping |

### Python client

Other Python components import these names:

| Name | Use |
| --- | --- |
| `zenoh_session.open_session(cfg)` | reads `cfg["zenoh"]`: `mode`, `connect`, `tls` |
| `client.TrunkApp(session, prefix, name, fmt, kind)` | registers and stays present. Has `.keys`, `.messages`, `.notices`, `.send(to, data)`, `.close()` |
| `client.Received` | items in `.messages`: `sender`, `text`, `data`, `turn`, `meta` (the first frame's metadata) |
| `client.directory(session, prefix)` | list of registered apps |
| `protocol.meta(…)`, `protocol.AUDIO_IN_RATE` | for sending frames by hand |

<!-- check: switchboard_at_home/client.py :: def __init__\(self, session, prefix: str, name: str, fmt: str, kind: str \| None = None\) -->
<!-- check: switchboard_at_home/client.py :: ^def directory\(session, prefix: str\) -->
<!-- check: switchboard_at_home/zenoh_session.py :: ^def open_session\(cfg: dict\) -->
<!-- check: switchboard_at_home/protocol.py :: ^def meta\(sender: str, to: str, fmt: str, turn: str, seq: int, end: bool = False, \*\*extra\) -->
`TrunkApp` is also the reference for apps in other languages.

### Install and config

- `./install.sh` installs or updates the `sah` command. `./install.sh --service` also writes and starts `sah.service`, after `zenohd.service`.
- The `sah` launcher is read by another installer: the line `export PYTHONPATH="<app>…"` must stay.
<!-- check: install.sh :: echo "export PYTHONPATH= -->
- `sah config set zenoh.connect <endpoint>` points it at a router. `sah directory` lists who's on.
- Config: `$SAH_CONFIG`, else `~/.config/switchboard-at-home/config.toml`.

### Known gaps others should allow for

- No security: any app on the router can listen, or register as anyone who's offline.
- Closing a session on the phone isn't signalled to anyone.

### Changes

- **1** (2026-12-27): first written contract, for trunk protocol version 3.

## 3. Depends on

| Component | What is used | Where |
| --- | --- | --- |
| stt-tts | `Core`: `input_rate`, `output_rate`, `open_stream`, `sentences`, `synthesize`, `close`; `config.load` | `backends/stt_tts.py`, the only file that imports it |
| stt-tts | the three launcher lines, to link its code and engines into SaH's venv | `install.sh` |

Outside: a Zenoh 1.x router, `eclipse-zenoh`, Python 3.11+.

## 4. Asks

None.

## 5. Inside

| Path | Role |
| --- | --- |
| `switchboard_at_home/hub.py` | the service: directory, intake, live transcription, commands, worker |
| `protocol.py` | keys, names, metadata. Its docstring is the wire format |
| `backend.py`, `backends/` | the speech interface and its implementations (`stt_tts`, `stub`) |
| `client.py` | `TrunkApp` and the test tools |
| `config.py` | defaults; every key is explained there |

- **Threads:** Zenoh callbacks take frames in; one listener thread per live turn; one worker delivers. Only the worker calls `synthesize`, because stt-tts allows one caller at a time. Keep it so.
- **`self.lock` guards** `apps`, `turns`, `closed` and `stems`. Don't call Zenoh or the backend while holding it.
- **Order matters:** a stem signal and the text around it go through the same queue. simon depends on that.
- **Three files know the protocol:** `protocol.py` here, `Protocol.kt` in the phone, and the pass-through list in `hub.py`. Change them together, through the contract.

## 6. Build, test, deliver

```bash
STT_TTS_PATH=../stt-tts python3 -m unittest discover -s tests     # needs eclipse-zenoh
sah test-app --name echo                                          # a stand-in agent
sah test-terminal clip.wav --to echo -o reply.wav                 # a stand-in phone
```

2026-12-27: 30 tests, all passing, on a private router with a stub speech backend. Update on the trunk hub's machine with `./install.sh`, then `sudo systemctl restart sah`.

## 7. Decisions

- **One registration, a hub in the middle,** instead of a channel pair per conversation ("doublets"). Addressing lives in metadata, so any app can reach any other.
- **SaH keeps only what routing needs.** Conversation and memory belong to the endpoints.
- **A 2 s pause sends a turn.** It replaced the end word "process", which still exists as an option, switched off.
- **"computer" is the command word;** an unknown command pauses rather than guessing, so nothing half-said gets sent.
- **Framework first, security second.**

## 8. Backlog

- [ ] Refuse the command word as an app name.
- [ ] Treat "computer" as a command only at the start of a clause, if everyday speech trips it.
- [ ] More commands as needed (cancel, scratch that).
- [ ] Let the same app rejoin under its name without a wait.
- [ ] A dedicated service account, with TLS and signing.
- [ ] Per-app voices, once stt-tts supports them.
- [ ] Choose a license.
