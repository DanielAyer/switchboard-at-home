"""The switchboard-at-home (SaH) trunk protocol: key layout, names and metadata.

Every app (a phone, an agent, a script) registers once with a name and the
format it speaks: "audio" or "text". After that it talks to any other
registered app through SaH, which sits in the middle of every message:

    app A --publisher--> SaH (queue, convert with stt-tts) --route--> app B

Keys, with <root> = "<prefix>/stt-tts" (prefix "sah" by default):

  <root>/register                 queryable  app -> SaH     {"name", "format"} -> keys, or a refusal
  <root>/directory                queryable  anyone         registered apps: name, format, kind
  <root>/<app>/live               liveliness the app holds it; when it vanishes SaH forgets the app
  <root>/<app>/publisher          pub        the app        everything it sends, in its own format
  <root>/<sender>/<receiver>      pub        SaH            sender's messages, in the receiver's format
  <root>/stt-tts/<app>            pub        SaH            notices for the app (JSON); fits <root>/*/<app>

An app therefore needs one subscription, <root>/*/<self>: the second-to-last
key segment says who a message is from ("stt-tts" for SaH's own notices).

Metadata rides in the Zenoh attachment of every put, as JSON:

  from    sender name (must match the <app> in the publisher key)
  to      receiver name
  format  "audio" or "text": what this payload is
  turn    id of the whole message this frame belongs to
  seq     frame number within the turn, from 0
  end     true on the last frame of a turn
  rate    sample rate, on audio frames

Payloads are only audio (16-bit little-endian mono PCM) or UTF-8 text. Audio
sent to SaH is 16 kHz; audio from SaH carries its rate in the metadata.

A text sender may put a whole message in one put with end=true. An audio
sender streams frames and marks the last one end=true; SaH queues the turn
only when it is whole.

Nothing here is secret yet: anyone on the router can listen to anything.
Keep the router off the internet and use TLS until signing is added.
"""

from __future__ import annotations

import json
import re

VERSION = 3
DEFAULT_PREFIX = "sah"
HUB = "stt-tts"              # SaH's own name on the trunk, and the sender of its notices
FORMATS = ("audio", "text")
AUDIO_IN_RATE = 16000
# Names that would clash with SaH's own key segments.
RESERVED = frozenset({HUB, "publisher", "live", "register", "directory", "subscribe"})
NAME_RE = re.compile(r"^[a-z0-9-]{1,32}$")


def root(prefix: str) -> str:
    return f"{prefix}/{HUB}"


def register_key(prefix: str) -> str:
    return f"{root(prefix)}/register"


def directory_key(prefix: str) -> str:
    return f"{root(prefix)}/directory"


def publisher_key(prefix: str, app: str) -> str:
    return f"{root(prefix)}/{app}/publisher"


def publisher_pattern(prefix: str) -> str:
    return f"{root(prefix)}/*/publisher"


def route_key(prefix: str, sender: str, receiver: str) -> str:
    return f"{root(prefix)}/{sender}/{receiver}"


def inbox_pattern(prefix: str, app: str) -> str:
    return f"{root(prefix)}/*/{app}"


def live_key(prefix: str, app: str) -> str:
    return f"{root(prefix)}/{app}/live"


def live_pattern(prefix: str) -> str:
    return f"{root(prefix)}/*/live"


def keys_for(prefix: str, app: str) -> dict:
    return {"publisher": publisher_key(prefix, app), "inbox": inbox_pattern(prefix, app),
            "live": live_key(prefix, app)}


def check_name(name) -> str | None:
    """None if the name is allowed, else the reason it isn't.

    An allow-list: lowercase a-z, 0-9 and '-', 1-32 characters, not reserved.
    Zenoh wildcards and separators ('*', '$', '?', '#', '/') can never get in,
    so a name can't widen a subscription or add key levels.
    """
    if not isinstance(name, str) or not NAME_RE.match(name):
        return "names are 1-32 characters of lowercase a-z, 0-9 and '-'"
    if name in RESERVED:
        return f"'{name}' is reserved"
    return None


def sender_of(key: str) -> str:
    """'sah/stt-tts/echo/phone' -> 'echo'; also works for publisher keys."""
    parts = str(key).split("/")
    return parts[-2] if len(parts) >= 2 else ""


def meta(sender: str, to: str, fmt: str, turn: str, seq: int, end: bool = False, **extra) -> str:
    m = {"from": sender, "to": to, "format": fmt, "turn": turn, "seq": seq, "end": end}
    m.update(extra)
    return dumps(m)


def loads(payload) -> dict:
    """Parse a JSON payload or attachment (ZBytes, bytes or str); {} if empty or invalid."""
    if payload is None:
        return {}
    try:
        text = payload.to_string() if hasattr(payload, "to_string") else (
            payload.decode() if isinstance(payload, bytes) else str(payload))
        value = json.loads(text) if text.strip() else {}
        return value if isinstance(value, dict) else {}
    except (ValueError, UnicodeDecodeError):
        return {}


def dumps(message: dict) -> str:
    return json.dumps(message, separators=(",", ":"))


def sample_meta(sample) -> dict:
    return loads(getattr(sample, "attachment", None))
