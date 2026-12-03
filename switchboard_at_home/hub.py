"""The trunk hub: SaH in the middle of every message.

    sah serve

Apps register a name and a format, then publish on their publisher key with
"to" in the metadata. The hub collects each sender's frames into whole turns,
queues the turns, and one worker takes them first in, first out: it converts
each turn to the receiver's format with the speech backend (stt-tts by default)
and publishes the result, chunk by chunk as it is made, on the route key
<root>/<sender>/<receiver>, ending with an empty end=true frame.

See protocol.py for keys and metadata.
"""

from __future__ import annotations

import logging
import queue
import threading
import time
from dataclasses import dataclass, field

from . import backend as backends
from . import protocol
from .zenoh_session import open_session

log = logging.getLogger("switchboard_at_home.hub")
CHUNK_MS = 100
MAX_TURN_S = 60          # a longer audio turn is cut and sent as it stands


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


class Hub:
    def __init__(self, cfg: dict, backend: backends.SpeechBackend | None = None) -> None:
        import zenoh

        self.zenoh = zenoh
        self.cfg = cfg
        self.backend = backend or backends.load(cfg)
        self.prefix = cfg["service"]["prefix"]
        self.grace_s = float(cfg["service"]["app_grace_s"])
        self.turn_timeout_s = float(cfg["trunk"]["turn_timeout_s"])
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
                stale = [k for k, t in self.turns.items() if now - t.last > self.turn_timeout_s]
                turns = [self.turns.pop(k) for k in stale]
            for t in turns:
                log.info("turn %s from %s timed out; sending what arrived", t.id, t.sender)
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
        with self.lock:
            t = self.turns.get((sender, turn_id))
            if t is None:
                t = self.turns[(sender, turn_id)] = Turn(sender, str(to), fmt, turn_id)
            if data:
                t.parts.append(data)
                t.size += len(data)
            t.last = time.monotonic()
            too_long = fmt == "audio" and t.size >= MAX_TURN_S * protocol.AUDIO_IN_RATE * 2
            if end or too_long:
                del self.turns[(sender, turn_id)]
            else:
                t = None
        if t is not None:
            self.queue.put(t)
            self.notice(sender, "queued", turn=turn_id, position=self.queue.qsize())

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
            self.notice(t.sender, "error", turn=t.id, reason=f"no app named '{t.to}' is registered")
            return
        key = protocol.route_key(self.prefix, t.sender, t.to)
        seq = -1
        for seq, (chunk, extra) in enumerate(self.convert(t, receiver.format)):
            self.session.put(key, chunk, attachment=protocol.meta(
                t.sender, t.to, receiver.format, t.id, seq, **extra))
        if seq < 0:
            return  # nothing to send (e.g. no speech heard); convert() told the sender
        self.session.put(key, b"", attachment=protocol.meta(
            t.sender, t.to, receiver.format, t.id, seq + 1, end=True))
        self.notice(t.sender, "delivered", turn=t.id, to=t.to)

    def convert(self, t: Turn, target: str):
        """Yield (payload, extra metadata) in the receiver's format."""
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
