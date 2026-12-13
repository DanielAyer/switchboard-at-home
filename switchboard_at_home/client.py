"""Reference client for the trunk, and the test tools built on it.

    sah test-app --name echo           a text app that answers "You said: ..."
    sah test-terminal clip.wav --to echo
                                       an audio app: speaks a WAV, saves the spoken reply

TrunkApp is also the reference for the phone app: every step an app takes is
here, in order (register, hold liveliness, subscribe to its inbox, publish).
"""

from __future__ import annotations

import json
import queue
import secrets
import threading
import time
import wave

from . import protocol
from .zenoh_session import open_session

FRAME_BYTES = 640            # 20 ms at 16 kHz, 16-bit mono


def _get_json(session, key: str, payload: dict | None = None, timeout: float = 5.0) -> dict:
    for reply in session.get(key, payload=json.dumps(payload or {}), timeout=timeout):
        if reply.ok is not None:
            return protocol.loads(reply.ok.payload)
    raise RuntimeError(f"No answer on {key}. Is `sah serve` running and reachable?")


def directory(session, prefix: str) -> list[dict]:
    return _get_json(session, protocol.directory_key(prefix)).get("apps", [])


class Received:
    """One whole message from one sender, assembled from its frames."""

    def __init__(self, sender: str, meta: dict) -> None:
        self.sender = sender
        self.format = meta.get("format")
        self.turn = meta.get("turn")
        self.rate = meta.get("rate", 0)
        self.meta = meta                    # the first frame's metadata (e.g. stem, stem_id)
        self.parts: list[bytes] = []
        self.sentences: list[str] = []

    @property
    def data(self) -> bytes:
        return b"".join(self.parts)

    @property
    def text(self) -> str:
        return self.data.decode("utf-8", "replace")


class TrunkApp:
    """Registers, stays online, receives whole messages and SaH's notices, sends messages."""

    def __init__(self, session, prefix: str, name: str, fmt: str, kind: str | None = None) -> None:
        self.session = session
        self.prefix = prefix
        req = {"name": name, "format": fmt}
        if kind:
            req["kind"] = kind
        self.info = _get_json(session, protocol.register_key(prefix), req)
        if not self.info.get("ok"):
            raise RuntimeError(f"Registration refused: {self.info.get('reason')}")
        self.name, self.format = name, fmt
        self.keys = self.info["keys"]
        self.messages: queue.Queue = queue.Queue()     # whole Received messages
        self.notices: queue.Queue = queue.Queue()      # dicts from SaH
        self._partial: dict[tuple[str, str], Received] = {}
        self.token = session.liveliness().declare_token(self.keys["live"])
        self.sub = session.declare_subscriber(self.keys["inbox"], self._on_sample)

    def _on_sample(self, sample) -> None:
        sender = protocol.sender_of(str(sample.key_expr))
        m = protocol.sample_meta(sample)
        if sender == protocol.HUB:
            self.notices.put(protocol.loads(sample.payload))
            return
        k = (sender, str(m.get("turn")))
        msg = self._partial.setdefault(k, Received(sender, m))
        data = sample.payload.to_bytes()
        if data:
            msg.parts.append(data)
            msg.rate = m.get("rate", msg.rate)
        if m.get("text"):
            msg.sentences.append(m["text"])
        if m.get("end"):
            self.messages.put(self._partial.pop(k))

    def send(self, to: str, data: bytes | str, frame_bytes: int | None = None,
             realtime: bool = False) -> str:
        """Send one whole message; audio goes out in frames (paced like a mic if realtime)."""
        if isinstance(data, str):
            data = data.encode()
        turn = secrets.token_hex(6)
        step = frame_bytes or (FRAME_BYTES if self.format == "audio" else len(data) or 1)
        pieces = [data[i:i + step] for i in range(0, len(data), step)] or [b""]
        for seq, piece in enumerate(pieces):
            extra = {"rate": protocol.AUDIO_IN_RATE} if self.format == "audio" else {}
            self.session.put(self.keys["publisher"], piece, attachment=protocol.meta(
                self.name, to, self.format, turn, seq, end=seq == len(pieces) - 1, **extra))
            if realtime:
                time.sleep(len(piece) / 2 / protocol.AUDIO_IN_RATE)
        return turn

    def wait_notice(self, *events: str, turn: str | None = None, timeout: float = 30.0) -> dict:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            try:
                n = self.notices.get(timeout=max(0.05, end - time.monotonic()))
            except queue.Empty:
                break
            if n.get("event") in events and (turn is None or n.get("turn") == turn):
                return n
            if n.get("event") == "error" and (turn is None or n.get("turn") == turn):
                raise RuntimeError(f"SaH: {n.get('reason')}")
        raise TimeoutError(f"no {'/'.join(events)} notice within {timeout:.0f} s")

    def close(self) -> None:
        self.sub.undeclare()
        self.token.undeclare()


# --- test tools ------------------------------------------------------------------

def run_test_app(cfg: dict, name: str = "echo") -> int:
    session = open_session(cfg)
    app = TrunkApp(session, cfg["service"]["prefix"], name, "text", kind="agent")
    print(f"Registered '{name}' (text). Waiting for messages; Ctrl-C to stop.")
    stop = threading.Event()

    def loop() -> None:
        while not stop.is_set():
            try:
                msg = app.messages.get(timeout=0.5)
            except queue.Empty:
                continue
            print(f"{msg.sender}: {msg.text}")
            app.send(msg.sender, f"You said: {msg.text}" if msg.text else "I didn't catch that.")

    worker = threading.Thread(target=loop, daemon=True)
    worker.start()
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        pass
    stop.set()
    app.close()
    session.close()
    return 0


def _read_wav_16k(path: str) -> bytes:
    with wave.open(path, "rb") as wav:
        channels, width, rate = wav.getnchannels(), wav.getsampwidth(), wav.getframerate()
        raw = wav.readframes(wav.getnframes())
    if width != 2:
        raise ValueError(f"{path}: need 16-bit PCM")
    if (channels, rate) != (1, 16000):
        import numpy as np
        audio = np.frombuffer(raw, dtype="<i2").reshape(-1, channels).mean(axis=1)
        audio = np.interp(np.arange(0, len(audio), rate / 16000), np.arange(len(audio)), audio)
        raw = audio.astype("<i2").tobytes()
    return raw


def run_test_terminal(cfg: dict, wav_path: str, to: str = "echo", name: str = "test-terminal",
                      out_path: str = "reply.wav") -> int:
    session = open_session(cfg)
    prefix = cfg["service"]["prefix"]
    names = [a["name"] for a in directory(session, prefix)]
    if to not in names:
        print(f"No app named '{to}'. Registered: {', '.join(names) or 'none'}")
        session.close()
        return 1
    app = TrunkApp(session, prefix, name, "audio", kind="user")
    time.sleep(0.3)                                   # let SaH see our liveliness token
    pcm = _read_wav_16k(wav_path)
    print(f"Sending {len(pcm) / 32000:.1f} s to '{to}'")
    turn = app.send(to, pcm, realtime=True)
    sent = time.monotonic()
    heard = app.wait_notice("transcribed", turn=turn, timeout=60)
    print(f"Transcript: {heard.get('text')}")
    reply = app.messages.get(timeout=120)
    took = time.monotonic() - sent
    with wave.open(out_path, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(reply.rate or 24000)
        wav.writeframes(reply.data)
    print(f"Reply from {reply.sender}: {' '.join(reply.sentences)}")
    print(f"{len(reply.data) / 2 / (reply.rate or 24000):.1f} s of audio saved to {out_path}; "
          f"whole reply {took:.2f} s after the last frame")
    app.close()
    session.close()
    return 0
