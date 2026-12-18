# switchboard-at-home (SaH)

SaH routes speech and text between people and agents on a [Zenoh](https://zenoh.io) router. It holds the directory, the message queue and the Zenoh plumbing; a separate **speech backend** does the conversion. The default backend is [stt-tts](https://github.com/DanielAyer/stt-tts), which is now a plain call/response converter with no Zenoh in it.

```
apps (agents, phone)  ──Zenoh──  switchboard-at-home  ──function calls──  speech backend (stt-tts)
```

SaH runs the trunk described below. The design for where it is going (call-by-name routing, reply queue) is in the design doc.

## Install

Needs Python 3.11+, a Zenoh router (zenohd 1.x), and, for the default backend, stt-tts installed first.

```bash
git clone https://github.com/DanielAyer/switchboard-at-home
cd switchboard-at-home
./install.sh            # run again after every git pull
sah backend             # check that the speech backend loads
```

`install.sh` puts the program in `~/.local/opt/switchboard-at-home` with its own venv (plus `eclipse-zenoh`) and writes the `sah` launcher to `~/.local/bin`. If stt-tts is installed, its code and engine packages are linked into SaH's venv read-only, so both use the same engines, models and stt-tts config. `./install.sh --uninstall` removes the program and launcher and keeps your config.

## Run

```bash
sah serve                                  # the trunk hub; needs a router
sah directory                              # list registered apps
sah test-app --name echo                   # a stand-in agent: replies "You said: ..."
sah test-terminal clip.wav --to echo -o reply.wav
```

`test-terminal` registers as an audio app, streams the WAV to the app you name in real time, saves the spoken reply, and prints the transcript and the reply text. If no app has that name, it lists the ones that are registered.

## Run at boot

```bash
./install.sh --service           # once; needs sudo. Run plain ./install.sh after later git pulls
journalctl -u sah -f             # follow the hub's log
sudo systemctl restart sah       # after updating; status / stop work the same way
./install.sh --remove-service    # take it out again
```

This writes `/etc/systemd/system/sah.service`. It runs `sah serve` as your user, after `zenohd.service`, and restarts it if it crashes. The filesystem is read-only to it except `~/.cache`. Only the hub starts; apps such as `sah test-app` start themselves. At shutdown systemd sends SIGTERM and SaH sends every registered app a `shutdown` notice before it closes. systemd stops SaH before zenohd, the reverse of the start order.

## Speech backend

SaH asks the backend for exactly two things: a speech-to-text stream (`feed`, `partial`, `finalize`) and text-to-speech per sentence. The interface is `switchboard_at_home/backend.py`. Choose the backend in config:

```bash
sah config set backend.class switchboard_at_home.backends.stt_tts:SttTtsBackend   # default
sah config set backend.class switchboard_at_home.backends.stub:StubBackend        # no engines (tests)
sah config set backend.class my_package.my_module:MyBackend                       # your own
```

A backend is built as `Class(options)` with the `[backend]` table, so it can read its own keys there. The stt-tts backend reads one optional key, `backend.stt_tts_config`, to point at a different stt-tts config file; engines and voices are set in stt-tts (`stt-tts setup engines`).

## Configuration

`~/.config/switchboard-at-home/config.toml` (or `$SAH_CONFIG`). Every key has a default.

| Setting | Default | Meaning |
| --- | --- | --- |
| `backend.class` | stt-tts backend | speech backend, `module:Class` |
| `zenoh.connect` | `tcp/localhost:7447` | router endpoints |
| `zenoh.tls.*` | off | mutual TLS: `root_ca`, `cert`, `key`; endpoints become `tls/host:port` |
| `service.prefix` | `sah` | root of every key below |
| `service.app_grace_s` | `30` | forget a registration whose app hasn't come online within this long |
| `trunk.turn_timeout_s` | `10` | send an audio turn that never got its end frame after this many quiet seconds |
| `trunk.live_stt` | `true` | transcribe audio for text apps while it arrives, not only after the turn ends |
| `trunk.end_silence_ms` | `2000` | a pause this long (no new words) ends your turn and sends it; `0` leaves it to the app's silence timer |
| `trunk.command_word` | `"computer"` | "computer pause" / "computer resume" (see below) |
| `trunk.stem_timeout_s` | `1800` | paused contexts nobody resumes are dropped after this long |
| `trunk.end_word` | `""` | optional: said last, ends your turn at once and is dropped from the text |
| `trunk.literal_words` | `["sic"]` | a word right before the command word (or end word) keeps it as text ("sic computer") |
| `trunk.partial_ms` | `300` | how often the live transcript is checked for the end word |
| `trunk.stream_gap_s` | `30` | a streamed text turn ends if no part arrives for this long |

`sah config show | get KEY | set KEY VALUE | path`.

## Trunk

Every app (a phone, an agent, a script) registers once with a name and the format it speaks, `audio` or `text`, then talks to any other registered app. SaH sits in the middle of every message: it collects each sender's frames into whole turns, queues them, and one worker converts each turn to the receiver's format with the speech backend and publishes it, chunk by chunk as it is made. Turns are handled first in, first out.

`<root>` is `<service.prefix>/stt-tts`, so `sah/stt-tts` by default.

| Key | Kind | Who writes | What |
| --- | --- | --- | --- |
| `<root>/register` | query | app | `{"name", "format", "kind"?}` → `ok`, keys, audio rates; or `ok: false` with a `reason` |
| `<root>/directory` | query | anyone | registered apps: name, format, kind (`user` for audio, `agent` for text by default) |
| `<root>/<app>/live` | liveliness | app | presence; when it goes, SaH forgets the app |
| `<root>/<app>/publisher` | pub | app | everything the app sends, in its own format |
| `<root>/<sender>/<receiver>` | pub | SaH | the sender's messages, in the receiver's format |
| `<root>/stt-tts/<app>` | pub | SaH | notices (JSON): `queued`, `transcribed` (with `text`), `delivered`, `error` (with `reason`), `shutdown` |

An app needs one subscription, `<root>/*/<self>`; the second-to-last key segment is the sender.

**Metadata** rides in each put's Zenoh attachment as JSON: `from`, `to`, `format`, `turn`, `seq`, `end`, plus `rate` on audio and `text` on the first audio chunk of each spoken sentence. Payloads are only PCM (16-bit mono; 16 kHz into SaH) or UTF-8 text. Every message ends with a frame marked `end: true`; SaH's own messages end with an empty one. An audio turn that never gets its end frame is sent as it stands after `trunk.turn_timeout_s` quiet seconds.

**Names** are an allow-list: 1–32 characters of lowercase `a–z`, `0–9` and `-`. Reserved: `stt-tts`, `publisher`, `live`, `register`, `directory`, `subscribe`. A name already online is refused.

**Not secured yet.** SaH ignores a message whose `from` differs from its publisher key, but anyone on the router can listen to or publish anything. Keep the router off the internet and use TLS.

### Ending a turn, and streamed replies

**Ending a turn: a 2-second pause.** Audio sent to a text app is transcribed while you speak, each turn on its own stream. When the transcript stops changing for 2 seconds (`trunk.end_silence_ms`), SaH ends the turn and sends it; the sender gets an `ended` notice and anything else sent in that turn is ignored. The phone's own silence timer is 2 s as well.

**Commands: "computer pause" and "computer resume".** "computer" followed by a command is a command, not text. Commands work anywhere in a turn and nest:

| You say | What happens |
| --- | --- |
| "computer pause" | what you've said so far is parked (not sent) and a new context opens: talk to anyone |
| "computer resume" | the current context is sent and closed; the one before it continues, so its parked text plus what you say next is sent together, to where it was going |
| "computer" + anything else | pauses as well, and asks what you meant |
| "sic computer" | just the word |

Example:
> "… and then there was **computer pause**. Cal, what did I do last Sunday at 4pm?"
> *cal:* "You had lunch with Heather."
> "**Computer resume**, lunch last Sunday with Heather."

The recipient gets "… and then there was lunch last Sunday with Heather." Each step reaches the receiver as an empty message with `stem` (`pause`, `resume` or `drop`) and `stem_id` in its metadata, in order, so a router can keep its own context in step: simon clears its sticky target on pause and restores it on resume. Paused contexts are dropped after 30 minutes (`trunk.stem_timeout_s`), with a spoken notice. Because "computer" is a command word, say "sic computer" when you mean the word.

**Streamed replies.** A text app can send its reply to an audio app in parts: the same `turn`, `seq` 0, 1, …, and `end: true` on the last part. SaH queues the turn at its first part and speaks each part as it arrives, so you hear the first sentence while the rest is still being written. A reply sent as one message works as before.

## Phone app: Agents-At-Home (AAH) (Android)

`android/` is a Kotlin app that registers as an audio app, lists the directory, and talks to the app you pick with the phone's mic and speaker. Open it in Android Studio and run it on an Android 11+ phone; see [android/README.md](android/README.md). Its default prefix is `sah`.


**Memos (works offline).** The Memos tab records voice memos whenever you like, connected or not. They're kept on the phone in a queue you can play, reorder (▲▼, or "Sort by time"), schedule ("Time": not before a date and time; "Now" clears it) and delete. While connected, due memos go to simon one at a time, in order, each marked `spool=true` with `recorded_at`; a memo leaves the queue only once SaH confirms delivery. SaH passes memos through whole: no "computer" commands, no 2-second cut-off, up to 10 minutes. A memo with no speech in it is kept and marked, not resent.

**Messages while idle.** With no session open, the app stays connected: a message from an agent chimes and waits in the Messages tab; tap ▶ to play it. If the phone is offline altogether, agents' replies go to simon, who keeps them for you and tells you when you're back.

## Development

```bash
python3 -m unittest discover -s tests                                # stub backend; hub tests need eclipse-zenoh
STT_TTS_PATH=../stt-tts python3 -m unittest discover -s tests        # also test the stt-tts backend
```

The hub tests start a private Zenoh router on a loopback port, so they need no external router.
