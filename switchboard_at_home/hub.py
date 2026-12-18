"""The trunk hub: SaH in the middle of every message.

    sah serve

Apps register a name and a format, then publish on their publisher key with
"to" in the metadata. The hub collects each sender's frames into whole turns,
queues the turns, and one worker takes them first in, first out: it converts
each turn to the receiver's format with the speech backend (stt-tts by default)
and publishes the result, chunk by chunk as it is made, on the route key
<root>/<sender>/<receiver>, ending with an empty end=true frame.

Two things overlap with the speaker instead of waiting for them:

  Live transcription. Audio for a text app is fed to its own speech-to-text
  stream as it arrives (one listener thread per turn), so little is left to
  transcribe when the turn ends. When the live transcript stops changing for
  [trunk].end_silence_ms (2 s), the turn ends right there: the sender gets an
  "ended" notice and the rest of that turn's audio is ignored. (An optional
  end_word does the same when said last.)

  Commands ("stems"). "computer <command>" in a turn is a command, not text
  ("sic computer" keeps the word). "computer pause" parks what was said so far
  and opens a new context, so you can talk to anyone; "computer resume" sends
  the current context, closes it and continues the one before (its parked text
  plus what follows). Contexts nest, per sender. Anything else after "computer"
  pauses and asks what was meant. Parked contexts are dropped after
  [trunk].stem_timeout_s. The receiver gets an empty message with stem=pause,
  resume or drop (and stem_id) in its metadata at each step, in order, so a
  router can keep its own context stack in step (simon does).

  Streamed replies. A text turn for an audio app that arrives in parts (seq 0,
  1, ... and end=true on the last) is queued at its first part and spoken part
  by part as the parts arrive, so playback starts after the first sentence.

See protocol.py for keys and metadata.
"""

from __future__ import annotations

import logging
import queue
import re
import threading
import time
import uuid
from dataclasses import dataclass, field

from . import backend as backends
from . import protocol
from .zenoh_session import open_session

log = logging.getLogger("switchboard_at_home.hub")
CHUNK_MS = 100
END = object()           # closes a live turn's frame queue or a streamed turn's part queue
CLOSED_KEEP_S = 120      # how long frames of a turn closed by the end word are ignored
MAX_TURN_S = 60          # a longer audio turn is cut and sent as it stands
MAX_MEMO_S = 600         # a recorded memo (spool=true) may run longer
# Sender metadata passed through to the receiver: a phone's recorded memo arrives at simon
# marked as such, with when it was recorded.
PASS_THROUGH = ("spool", "recorded_at", "memo")


@dataclass
class App:
    name: str
    format: str
    kind: str
    registered: float = field(default_factory=time.time)
    live: bool = False


@dataclass
class Turn:
    sender: str
    to: str
    format: str
    id: str
    parts: list = field(default_factory=list)
    size: int = 0
    last: float = field(default_factory=time.monotonic)
    frames: queue.Queue | None = None     # live transcription: audio waiting for the listener
    text: str | None = None               # live transcription: the finished transcript
    incoming: queue.Queue | None = None   # streamed text: parts waiting to be spoken
    stem: dict | None = None              # a command signal for the receiver (no text)
    extra: dict = field(default_factory=dict)   # sender metadata passed through (PASS_THROUGH)


def _norm(word: str) -> str:
    return re.sub(r"[^\w']", "", word).lower()


def parse_commands(text: str, command_word: str, literal: set[str]) -> list[tuple[str, str]]:
    """Split a transcript at "<command_word> <command>": [("text", ...), ("cmd", name), ...].

    "sic computer" keeps "computer" as text. A command word with nothing after it is
    the command "" (unknown)."""
    words = text.split()
    if not command_word or not any(_norm(w) == command_word for w in words):
        return [("text", text.strip())]
    items: list[tuple[str, str]] = []
    buf: list[str] = []
    i = 0
    while i < len(words):
        w = words[i]
        if _norm(w) == command_word:
            if buf and _norm(buf[-1]) in literal:
                buf[-1] = w                              # "sic computer": just the word
                i += 1
                continue
            items.append(("text", " ".join(buf).strip().rstrip(",;:").strip()))
            items.append(("cmd", _norm(words[i + 1]) if i + 1 < len(words) else ""))
            buf = []
            i += 2
            continue
        buf.append(w)
        i += 1
    rest = " ".join(buf).strip()
    items.append(("text", rest.lstrip(",;:.!? ").strip() if items else rest))
    return items


def _join(*parts: str) -> str:
    return " ".join(p.strip() for p in parts if p and p.strip())


class Hub:
    def __init__(self, cfg: dict, backend: backends.SpeechBackend | None = None) -> None:
        import zenoh

        self.zenoh = zenoh
        self.cfg = cfg
        self.backend = backend or backends.load(cfg)
        self.prefix = cfg["service"]["prefix"]
        self.grace_s = float(cfg["service"]["app_grace_s"])
        trunk = cfg["trunk"]
        self.turn_timeout_s = float(trunk["turn_timeout_s"])
        self.live_stt = bool(trunk.get("live_stt", True))
        self.end_word = str(trunk.get("end_word", "")).strip().lower()
        self.end_silence_s = float(trunk.get("end_silence_ms", 2000)) / 1000
        self.command_word = str(trunk.get("command_word", "computer")).strip().lower()
        self.stem_timeout_s = float(trunk.get("stem_timeout_s", 1800))
        self.literal = {w.lower() for w in trunk.get("literal_words", ["sic"])}
        self.stems: dict[str, list[dict]] = {}     # per sender: parked contexts, newest last
        self.partial_s = float(trunk.get("partial_ms", 300)) / 1000
        self.stream_gap_s = float(trunk.get("stream_gap_s", 30))
        self.closed: dict[tuple[str, str], float] = {}
        self.session = open_session(cfg)
        self.lock = threading.Lock()
        self.apps: dict[str, App] = {}
        self.turns: dict[tuple[str, str], Turn] = {}
        self.queue: queue.Queue = queue.Queue()
        self.stt = self.backend.open_stream()      # used by the worker thread only
        self._stop = threading.Event()
        self._decls = [
            self.session.declare_queryable(protocol.register_key(self.prefix), self._on_register),
            self.session.declare_queryable(protocol.directory_key(self.prefix), self._on_directory),
            self.session.declare_subscriber(protocol.publisher_pattern(self.prefix), self._on_publish),
            self.session.liveliness().declare_subscriber(protocol.live_pattern(self.prefix),
                                                         self._on_liveliness, history=True),
        ]
        self._threads = [threading.Thread(target=self._work, name="hub-worker", daemon=True),
                         threading.Thread(target=self._sweep, name="hub-sweep", daemon=True)]
        for t in self._threads:
            t.start()

    # --- directory ------------------------------------------------------------------

    def _reply(self, query, message: dict) -> None:
        query.reply(query.key_expr, protocol.dumps(message),
                    encoding=self.zenoh.Encoding.APPLICATION_JSON)

    def _on_register(self, query) -> None:
        req = protocol.loads(query.payload)
        name, fmt = req.get("name"), req.get("format")
        reason = protocol.check_name(name)
        if reason is None and fmt not in protocol.FORMATS:
            reason = f"format must be one of {', '.join(protocol.FORMATS)}"
        kind = str(req.get("kind") or ("user" if fmt == "audio" else "agent"))[:16]
        with self.lock:
            current = self.apps.get(name) if reason is None else None
            if current is not None and current.live:
                reason = f"'{name}' is already registered and online"
            if reason is None:
                self.apps[name] = App(name, fmt, kind)
        if reason:
            self._reply(query, {"ok": False, "reason": reason})
            return
        self._reply(query, {
            "ok": True, "version": protocol.VERSION, "name": name, "format": fmt, "kind": kind,
            "keys": protocol.keys_for(self.prefix, name),
            "audio": {"in_rate": protocol.AUDIO_IN_RATE, "out_rate": self.backend.output_rate},
            "liveliness_grace_s": self.grace_s,
        })
        log.info("registered %s (%s, %s)", name, fmt, kind)

    def _on_directory(self, query) -> None:
        with self.lock:
            apps = [{"name": a.name, "format": a.format, "kind": a.kind}
                    for a in sorted(self.apps.values(), key=lambda a: a.name)]
        self._reply(query, {"apps": apps})

    def _on_liveliness(self, sample) -> None:
        key = str(sample.key_expr)
        name = protocol.sender_of(key)
        alive = sample.kind == self.zenoh.SampleKind.PUT
        with self.lock:
            app = self.apps.get(name)
            if app is None:
                return
            if alive:
                app.live = True
                return
            del self.apps[name]
            for k in [k for k in self.turns if k[0] == name]:
                del self.turns[k]
        log.info("%s went away", name)

    def _sweep(self) -> None:
        """Drop apps that never came online; send audio turns whose sender went quiet."""
        while not self._stop.wait(1.0):
            now, wall = time.monotonic(), time.time()
            with self.lock:
                for name in [n for n, a in self.apps.items()
                             if not a.live and wall - a.registered > self.grace_s]:
                    del self.apps[name]
                    log.info("dropped %s: never declared its liveliness token", name)
                stale = [k for k, t in self.turns.items()
                         if now - t.last > (self.stream_gap_s if t.incoming else self.turn_timeout_s)]
                turns = [self.turns.pop(k) for k in stale]
                for k in [k for k, at in self.closed.items() if now - at > CLOSED_KEEP_S]:
                    del self.closed[k]
            self._expire_stems()
            for t in turns:
                log.info("turn %s from %s timed out; sending what arrived", t.id, t.sender)
                if t.frames is not None:
                    t.frames.put(END)          # the listener finishes and queues it
                elif t.incoming is not None:
                    t.incoming.put(END)        # already queued; the worker stops waiting
                else:
                    self.queue.put(t)

    # --- intake: frames -> whole turns -> queue --------------------------------------

    def _on_publish(self, sample) -> None:
        sender = protocol.sender_of(str(sample.key_expr))
        m = protocol.sample_meta(sample)
        to, fmt, turn_id = m.get("to"), m.get("format"), str(m.get("turn") or "")
        with self.lock:
            known = sender in self.apps
        if not known or m.get("from") != sender:
            return  # unregistered, or claims to be someone else: ignore
        if fmt not in protocol.FORMATS or not turn_id:
            self.notice(sender, "error", reason="metadata needs format and turn", turn=turn_id)
            return
        data = sample.payload.to_bytes()
        end = bool(m.get("end"))
        key = (sender, turn_id)
        start_listener = queue_now = False
        with self.lock:
            if key in self.closed:             # ended by the end word: ignore the rest
                if end:
                    del self.closed[key]
                return
            t = self.turns.get(key)
            if t is None:
                t = self.turns[key] = Turn(sender, str(to), fmt, turn_id,
                                           extra={k: m[k] for k in PASS_THROUGH if k in m})
                receiver = self.apps.get(str(to))
                if fmt == "audio" and self.live_stt and receiver and receiver.format == "text":
                    t.frames = queue.Queue()
                    start_listener = True
                elif fmt == "text" and not end and receiver and receiver.format == "audio":
                    t.incoming = queue.Queue()
                    queue_now = True           # speak each part as it comes
            if data:
                t.size += len(data)
                if t.frames is not None:
                    t.frames.put(data)
                elif t.incoming is not None:
                    t.incoming.put(data)
                else:
                    t.parts.append(data)
            t.last = time.monotonic()
            limit = MAX_MEMO_S if t.extra.get("spool") else MAX_TURN_S
            too_long = fmt == "audio" and t.size >= limit * protocol.AUDIO_IN_RATE * 2
            done = end or too_long
            if done:
                del self.turns[key]
        if start_listener:
            threading.Thread(target=self._listen, args=(t,), name=f"listen-{sender}",
                             daemon=True).start()
        if t.frames is not None:
            if done:
                t.frames.put(END)              # the listener finishes and queues it
            return
        if t.incoming is not None:
            if queue_now:
                self.queue.put(t)
                self.notice(sender, "queued", turn=turn_id, position=self.queue.qsize())
            if done:
                t.incoming.put(END)
            return
        if done:
            self.queue.put(t)
            self.notice(sender, "queued", turn=turn_id, position=self.queue.qsize())

    # --- live transcription and the end word -----------------------------------------

    def _ends_with_cue(self, text: str) -> bool:
        words = [w for w in (re.sub(r"[^\w']", "", x).lower() for x in text.split()) if w]
        return bool(self.end_word and words and words[-1] == self.end_word
                    and not (len(words) > 1 and words[-2] in self.literal))

    def _clean(self, text: str, cued: bool) -> str:
        """Drop the end word (if it ended the turn) and the marker in "sic <end word>"."""
        if not self.end_word:
            return text.strip()
        word = re.escape(self.end_word)
        if cued:
            text = re.sub(rf"[\s,;:]*\b{word}\b[\s.!?,;:]*$", "", text, flags=re.I)
        lit = "|".join(re.escape(w) for w in self.literal) or "(?!)"
        text = re.sub(rf"\b(?:{lit})\s+({word})\b", r"\1", text, flags=re.I)
        return text.strip()

    def _listen(self, t: Turn) -> None:
        """Feed one turn's audio to its own stream as it arrives; watch for the end word."""
        stream = self.backend.open_stream()
        cued, last_check, previous = "", 0.0, None
        quiet_since = changed_at = time.monotonic()
        # A recorded memo is sent whole: no end word or pause cuts it short.
        watching = bool(self.end_word or self.end_silence_s) and not t.extra.get("spool")
        try:
            while True:
                try:
                    item = t.frames.get(timeout=self.partial_s if watching else 1.0)
                except queue.Empty:
                    item = None                            # a gap: still check the end word
                    if time.monotonic() - quiet_since > self.turn_timeout_s + 5:
                        break                              # the sweep normally ends it first
                if item is END:
                    break
                if item is not None:
                    stream.feed(item)
                    quiet_since = time.monotonic()
                now = time.monotonic()
                if watching and now - last_check >= self.partial_s:
                    last_check = now
                    partial = stream.partial()
                    if partial != previous:
                        changed_at = now
                    # The end word must be last *and* unchanged since the previous check,
                    # i.e. followed by a short pause: "process this file" doesn't end the turn.
                    if (self.end_word and partial and partial == previous
                            and self._ends_with_cue(partial)):
                        cued = "end word"
                        break
                    # Nothing new for end_silence_s: you've stopped talking; send it.
                    if self.end_silence_s and partial and now - changed_at >= self.end_silence_s:
                        cued = "silence"
                        break
                    previous = partial
            text = stream.finalize()
        except Exception as exc:  # noqa: BLE001
            log.exception("live transcription of %s from %s failed", t.id, t.sender)
            self.notice(t.sender, "error", turn=t.id, reason=f"transcription failed: {exc}")
            return
        finally:
            stream.close()
        if cued:
            with self.lock:
                self.turns.pop((t.sender, t.id), None)
                self.closed[(t.sender, t.id)] = time.monotonic()
            self.notice(t.sender, "ended", turn=t.id, reason=cued)
            log.info("turn %s from %s ended (%s)", t.id, t.sender, cued)
        self._dispatch(t, self._clean(text, cued == "end word"))

    # --- commands: "computer pause" / "computer resume" ----------------------------------

    def _dispatch(self, t: Turn, text: str) -> None:
        """Queue a transcribed turn, split at its commands, with the stem signals in order."""
        # A recorded memo is kept word for word: "computer ..." in it isn't a command.
        items = ([("text", text.strip())] if t.extra.get("spool")
                 else parse_commands(text, self.command_word, self.literal))
        if len(items) == 1:
            t.text = items[0][1]
            self.queue.put(t)
            self.notice(t.sender, "queued", turn=t.id, position=self.queue.qsize())
            return
        out: list[Turn] = []
        spoken = False
        to, base, cur = t.to, "", []

        def part(text: str, to: str) -> Turn:
            return Turn(t.sender, to, t.format, f"{t.id}.{len(out)}", text=text)

        def signal(kind: str, sid: str, to: str) -> Turn:
            return Turn(t.sender, to, t.format, f"{t.id}.{len(out)}",
                        stem={"stem": kind, "stem_id": sid})

        for kind, value in items:
            if kind == "text":
                cur.append(value)
                continue
            if value == "resume":
                done = _join(base, *cur)
                if done:
                    out.append(part(done, to))
                with self.lock:
                    stack = self.stems.get(t.sender) or []
                    ctx = stack.pop() if stack else None
                if ctx is None:
                    out.append(self._speech(t.sender, "Nothing is paused."))
                    spoken = True
                    to, base = t.to, ""
                else:
                    out.append(signal("resume", ctx["id"], ctx["to"]))
                    to, base = ctx["to"], ctx["text"]
                    self.notice(t.sender, "resumed", turn=t.id, depth=self._depth(t.sender))
                cur = []
                continue
            # "pause", or an unknown command: park this context, open a new one.
            sid = uuid.uuid4().hex[:12]
            with self.lock:
                self.stems.setdefault(t.sender, []).append(
                    {"id": sid, "text": _join(base, *cur), "to": to, "at": time.monotonic()})
            out.append(signal("pause", sid, to))
            self.notice(t.sender, "paused", turn=t.id, depth=self._depth(t.sender),
                        command=value)
            if value != "pause":
                said = f"Unknown command: {value}." if value else "I heard computer, but no command."
                out.append(self._speech(t.sender, f"{said} You're paused. What did you mean? "
                                                  "Say computer resume to go back."))
                spoken = True
            to, base, cur = t.to, "", []
        final = _join(base, *cur)
        if final:
            out.append(part(final, to))
        for d in out:
            self.queue.put(d)
        if not any(d.text for d in out) and not spoken:
            # Nothing to send and nothing to say: let the phone listen again right away.
            self.notice(t.sender, "transcribed", turn=t.id, text="")

    def _depth(self, sender: str) -> int:
        with self.lock:
            return len(self.stems.get(sender) or [])

    def _speech(self, to: str, text: str) -> Turn:
        """A short spoken message from "<command word>" to the sender."""
        return Turn(self.command_word or "sah", to, "text", f"cmd-{uuid.uuid4().hex[:8]}",
                    parts=[text.encode()])

    def _expire_stems(self) -> None:
        if not self.stem_timeout_s:
            return
        now = time.monotonic()
        dropped: list[tuple[str, dict]] = []
        with self.lock:
            for sender, stack in self.stems.items():
                keep = [c for c in stack if now - c["at"] <= self.stem_timeout_s]
                dropped += [(sender, c) for c in stack if c not in keep]
                stack[:] = keep
        for sender, c in dropped:
            log.info("dropped a paused context of %s (%s): timed out", sender, c["id"])
            self.queue.put(Turn(sender, c["to"], "audio", f"drop-{c['id']}",
                                stem={"stem": "drop", "stem_id": c["id"]}))
            with self.lock:
                online = sender in self.apps
            if online:
                self.notice(sender, "dropped", stem_id=c["id"])
                minutes = round(self.stem_timeout_s / 60)
                self.queue.put(self._speech(sender, f"A paused turn from {minutes} minutes ago "
                                                    "timed out and was dropped."))

    # --- the worker: one whole turn at a time ----------------------------------------

    def _work(self) -> None:
        while not self._stop.is_set():
            t = self.queue.get()
            if t is None:
                return
            try:
                self._deliver(t)
            except Exception as exc:  # noqa: BLE001
                log.exception("turn %s from %s failed", t.id, t.sender)
                self.notice(t.sender, "error", turn=t.id, reason=str(exc))

    def _deliver(self, t: Turn) -> None:
        with self.lock:
            receiver = self.apps.get(t.to)
        if receiver is None:
            if t.stem is None:
                self.notice(t.sender, "error", turn=t.id, reason=f"no app named '{t.to}' is registered")
            return
        key = protocol.route_key(self.prefix, t.sender, t.to)
        if t.stem is not None:                 # a command signal: one empty frame, in order
            self.session.put(key, b"", attachment=protocol.meta(
                t.sender, t.to, receiver.format, t.id, 0, end=True, **t.stem))
            return
        seq = -1
        for seq, (chunk, extra) in enumerate(self.convert(t, receiver.format)):
            self.session.put(key, chunk, attachment=protocol.meta(
                t.sender, t.to, receiver.format, t.id, seq, **{**t.extra, **extra}))
        if seq < 0:
            return  # nothing to send (e.g. no speech heard); convert() told the sender
        self.session.put(key, b"", attachment=protocol.meta(
            t.sender, t.to, receiver.format, t.id, seq + 1, end=True, **t.extra))
        self.notice(t.sender, "delivered", turn=t.id, to=t.to)

    def convert(self, t: Turn, target: str):
        """Yield (payload, extra metadata) in the receiver's format."""
        if t.text is not None:                             # transcribed live already
            self.notice(t.sender, "transcribed", turn=t.id, text=t.text)
            if t.text:
                yield t.text.encode(), {}
            return
        if t.incoming is not None:                         # streamed text, part by part
            rate = self.backend.output_rate
            while True:
                try:
                    part = t.incoming.get(timeout=self.stream_gap_s)
                except queue.Empty:
                    log.info("streamed turn %s from %s stalled; ending it", t.id, t.sender)
                    return
                if part is END:
                    return
                for sentence in self.backend.sentences(part.decode("utf-8", "replace")):
                    yield from self._chunks(self.backend.synthesize(sentence), rate, text=sentence)
        data = b"".join(t.parts)
        if t.format == "audio" and target == "text":
            self.stt.feed(data)
            text = self.stt.finalize().strip()
            self.notice(t.sender, "transcribed", turn=t.id, text=text)
            if text:
                yield text.encode(), {}
        elif t.format == "text" and target == "audio":
            rate = self.backend.output_rate
            for sentence in self.backend.sentences(data.decode("utf-8", "replace")):
                pcm = self.backend.synthesize(sentence)
                yield from self._chunks(pcm, rate, text=sentence)
        elif target == "audio":
            yield from self._chunks(data, protocol.AUDIO_IN_RATE)
        else:
            yield data, {}

    @staticmethod
    def _chunks(pcm: bytes, rate: int, text: str | None = None):
        step = rate * 2 * CHUNK_MS // 1000
        for i in range(0, len(pcm), step):
            extra = {"rate": rate}
            if text is not None and i == 0:
                extra["text"] = text   # the sentence this audio speaks, on its first chunk
            yield pcm[i:i + step], extra

    # --- notices and shutdown -----------------------------------------------------------

    def notice(self, app: str, event: str, **data) -> None:
        key = protocol.route_key(self.prefix, protocol.HUB, app)
        self.session.put(key, protocol.dumps({"event": event, "t": time.time(), **data}),
                         attachment=protocol.meta(protocol.HUB, app, "notice", "", 0, end=True))

    def close(self) -> None:
        """Tell every registered app SaH is going away, then stop the worker and Zenoh."""
        with self.lock:
            names = list(self.apps)
        for name in names:
            self.notice(name, "shutdown", reason="SaH is shutting down")
        log.info("shutting down; told %d app(s)", len(names))
        self._stop.set()
        self.queue.put(None)
        for t in self._threads:
            t.join(2)
        for decl in self._decls:
            decl.undeclare()
        self.stt.close()
        self.backend.close()
        self.session.close()
