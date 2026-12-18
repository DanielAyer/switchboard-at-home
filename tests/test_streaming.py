"""Live transcription with the end word, and streamed replies.

Uses a scripted backend: the "audio" frames are UTF-8 text, so the partial
transcript is just what has been fed. Needs eclipse-zenoh; starts its own router.
"""

import importlib.util
import json
import queue
import socket
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from switchboard_at_home import config, protocol  # noqa: E402
from switchboard_at_home.backend import SpeechBackend, SttStream  # noqa: E402

HAS_ZENOH = importlib.util.find_spec("zenoh") is not None
RATE = 24000


class _Script(SttStream):
    def __init__(self):
        self.text = ""

    def feed(self, pcm):
        self.text += pcm.decode()

    def partial(self):
        return self.text.strip()

    def finalize(self):
        out, self.text = self.text.strip(), ""
        return out


class ScriptBackend(SpeechBackend):
    def __init__(self, options=None):
        super().__init__(options)
        self.spoken = []                       # (monotonic time, sentence)

    @property
    def output_rate(self):
        return RATE

    def open_stream(self):
        return _Script()

    def synthesize(self, sentence):
        self.spoken.append((time.monotonic(), sentence))
        return b"\x00\x00" * 2400              # 0.1 s


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class ParseCommandsTest(unittest.TestCase):
    def parse(self, text):
        from switchboard_at_home.hub import parse_commands
        return parse_commands(text, "computer", {"sic"})

    def test_pause_and_resume(self):
        self.assertEqual(self.parse("and then there was computer pause. Cal, what did I do?"),
                         [("text", "and then there was"), ("cmd", "pause"),
                          ("text", "Cal, what did I do?")])
        self.assertEqual(self.parse("Computer resume, lunch last Sunday with Heather."),
                         [("text", ""), ("cmd", "resume"), ("text", "lunch last Sunday with Heather.")])

    def test_plain_and_literal(self):
        self.assertEqual(self.parse("buy a sic computer today"), [("text", "buy a computer today")])
        self.assertEqual(self.parse("hello there"), [("text", "hello there")])

    def test_unknown_and_missing(self):
        self.assertEqual(self.parse("note computer banana then more"),
                         [("text", "note"), ("cmd", "banana"), ("text", "then more")])
        self.assertEqual(self.parse("note computer"), [("text", "note"), ("cmd", ""), ("text", "")])


class CleanTest(unittest.TestCase):
    def setUp(self):
        from switchboard_at_home.hub import Hub
        self.hub = Hub.__new__(Hub)
        self.hub.end_word, self.hub.literal = "process", {"sic"}

    def test_cue(self):
        h = self.hub
        self.assertTrue(h._ends_with_cue("cal add milk process"))
        self.assertTrue(h._ends_with_cue("cal add milk, Process."))
        self.assertFalse(h._ends_with_cue("process this file"))
        self.assertFalse(h._ends_with_cue("note sic process"))
        self.assertFalse(h._ends_with_cue(""))

    def test_clean(self):
        h = self.hub
        self.assertEqual(h._clean("cal add milk, process.", True), "cal add milk")
        self.assertEqual(h._clean("Cal, list the sic process steps", False), "Cal, list the process steps")
        self.assertEqual(h._clean("we need to process it", False), "we need to process it")


@unittest.skipUnless(HAS_ZENOH, "needs eclipse-zenoh")
class StreamingTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import zenoh

        from switchboard_at_home.hub import Hub
        from switchboard_at_home.zenoh_session import open_session

        endpoint = f"tcp/127.0.0.1:{_free_port()}"
        rc = zenoh.Config()
        rc.insert_json5("mode", '"router"')
        rc.insert_json5("scouting/multicast/enabled", "false")
        rc.insert_json5("listen/endpoints", json.dumps([endpoint]))
        cls.router = zenoh.open(rc)
        cfg = config.defaults()
        cfg["zenoh"]["connect"] = [endpoint]
        cfg["service"]["prefix"] = "sah-stream"
        cfg["trunk"]["turn_timeout_s"] = 2
        cfg["trunk"]["partial_ms"] = 50
        cfg["trunk"]["end_word"] = "process"        # the optional end word, tested here
        cfg["trunk"]["end_silence_ms"] = 0          # silence: StemTest
        cls.prefix = "sah-stream"
        cls.backend = ScriptBackend()
        cls.hub = Hub(cfg, backend=cls.backend)
        cls.session = open_session(cfg)
        time.sleep(0.5)

    @classmethod
    def tearDownClass(cls):
        cls.session.close()
        cls.hub.close()
        cls.router.close()

    def _app(self, name, fmt):
        from switchboard_at_home.client import TrunkApp
        app = TrunkApp(self.session, self.prefix, name, fmt)
        time.sleep(0.3)
        return app

    def _frame(self, sender, to, turn, seq, data=b"", end=False, fmt="audio"):
        self.session.put(protocol.publisher_key(self.prefix, sender), data,
                         attachment=protocol.meta(sender, to, fmt, turn, seq, end=end))

    def test_end_word_ends_the_turn_and_is_dropped(self):
        phone, agent = self._app("p1", "audio"), self._app("a1", "text")
        for i, words in enumerate([b"cal add ", b"milk, ", b"process. "]):
            self._frame("p1", "a1", "t1", i, words)
            time.sleep(0.05)
        heard = agent.messages.get(timeout=5)                 # no end frame was sent
        self.assertEqual(heard.text, "cal add milk")
        ended = phone.wait_notice("ended", turn="t1")
        self.assertEqual(ended["reason"], "end word")
        self._frame("p1", "a1", "t1", 3, b"and the rest")     # same turn: ignored
        self._frame("p1", "a1", "t1", 4, end=True)
        time.sleep(0.5)
        self.assertTrue(agent.messages.empty())
        phone.close()
        agent.close()

    def test_end_word_needs_a_pause_and_sic_keeps_it(self):
        phone, agent = self._app("p2", "audio"), self._app("a2", "text")
        # "process" said mid-sentence with no pause: not an end
        self._frame("p2", "a2", "t2", 0, b"please process ")
        self._frame("p2", "a2", "t2", 1, b"this file ")
        time.sleep(0.3)
        self._frame("p2", "a2", "t2", 2, b"sic process ")      # literal: not an end either
        time.sleep(0.3)
        self.assertTrue(agent.messages.empty())
        self._frame("p2", "a2", "t2", 3, end=True)              # the turn ends normally
        self.assertEqual(agent.messages.get(timeout=5).text, "please process this file process")
        phone.close()
        agent.close()

    def test_without_end_word_turn_ends_on_end_frame(self):
        phone, agent = self._app("p3", "audio"), self._app("a3", "text")
        self._frame("p3", "a3", "t3", 0, b"hello there")
        self._frame("p3", "a3", "t3", 1, end=True)
        self.assertEqual(agent.messages.get(timeout=5).text, "hello there")
        phone.close()
        agent.close()

    def test_streamed_reply_is_spoken_as_parts_arrive(self):
        phone, agent = self._app("p4", "audio"), self._app("a4", "text")
        first_audio = queue.Queue()
        sub = self.session.declare_subscriber(protocol.route_key(self.prefix, "a4", "p4"),
                                              lambda s: first_audio.put(time.monotonic()))
        start = time.monotonic()
        self._frame("a4", "p4", "r1", 0, b"First sentence. ", fmt="text")
        t_first = first_audio.get(timeout=5)
        time.sleep(0.6)                                          # the model "thinking"
        self._frame("a4", "p4", "r1", 1, b"Second one. ", fmt="text")
        self._frame("a4", "p4", "r1", 2, end=True, fmt="text")
        reply = phone.messages.get(timeout=5)
        self.assertEqual(reply.sentences, ["First sentence.", "Second one."])
        self.assertLess(t_first - start, 0.5)                    # spoken before part 2 existed
        sub.undeclare()
        phone.close()
        agent.close()

    def test_single_message_reply_unchanged(self):
        phone, agent = self._app("p5", "audio"), self._app("a5", "text")
        agent.send("p5", "One. Two.")
        self.assertEqual(phone.messages.get(timeout=5).sentences, ["One.", "Two."])
        phone.close()
        agent.close()


@unittest.skipUnless(HAS_ZENOH, "needs eclipse-zenoh")
class StemTest(unittest.TestCase):
    """Silence ends turns; "computer pause/resume" nest contexts (the example from the design)."""

    @classmethod
    def setUpClass(cls):
        import zenoh

        from switchboard_at_home.hub import Hub
        from switchboard_at_home.zenoh_session import open_session

        endpoint = f"tcp/127.0.0.1:{_free_port()}"
        rc = zenoh.Config()
        rc.insert_json5("mode", '"router"')
        rc.insert_json5("scouting/multicast/enabled", "false")
        rc.insert_json5("listen/endpoints", json.dumps([endpoint]))
        cls.router = zenoh.open(rc)
        cfg = config.defaults()
        cfg["zenoh"]["connect"] = [endpoint]
        cfg["service"]["prefix"] = cls.prefix = "sah-stem"
        cfg["trunk"]["partial_ms"] = 50
        cfg["trunk"]["end_silence_ms"] = 400
        cls.backend = ScriptBackend()
        cls.hub = Hub(cfg, backend=cls.backend)
        cls.session = open_session(cfg)
        time.sleep(0.5)

    @classmethod
    def tearDownClass(cls):
        cls.session.close()
        cls.hub.close()
        cls.router.close()

    def _app(self, name, fmt):
        from switchboard_at_home.client import TrunkApp
        app = TrunkApp(self.session, self.prefix, name, fmt)
        time.sleep(0.3)
        return app

    def say(self, sender, to, turn, *chunks):
        for i, words in enumerate(chunks):
            self.session.put(protocol.publisher_key(self.prefix, sender), words.encode(),
                             attachment=protocol.meta(sender, to, "audio", turn, i))
            time.sleep(0.05)

    def got(self, app):
        m = app.messages.get(timeout=5)
        return (m.meta.get("stem"), m.meta.get("stem_id")) if m.meta.get("stem") else m.text

    def test_silence_ends_the_turn(self):
        phone, agent = self._app("s1", "audio"), self._app("r1", "text")
        self.say("s1", "r1", "t1", "cal add ", "milk")            # then nothing: 0.4 s of silence
        self.assertEqual(agent.messages.get(timeout=5).text, "cal add milk")
        self.assertEqual(phone.wait_notice("ended", turn="t1")["reason"], "silence")
        phone.close()
        agent.close()

    def test_pause_side_talk_resume(self):
        phone, simon = self._app("s2", "audio"), self._app("r2", "text")
        self.say("s2", "r2", "a", "and then there was ", "computer pause. ",
                 "Cal, what did I do last Sunday at 4pm?")
        kind, sid = self.got(simon)
        self.assertEqual(kind, "pause")                            # first: the signal
        self.assertEqual(self.got(simon), "Cal, what did I do last Sunday at 4pm?")
        self.assertEqual(phone.wait_notice("paused", turn="a")["depth"], 1)
        self.say("s2", "r2", "b", "Computer resume, ", "lunch last Sunday with Heather.")
        self.assertEqual(self.got(simon), ("resume", sid))
        self.assertEqual(self.got(simon), "and then there was lunch last Sunday with Heather.")
        phone.close()
        simon.close()

    def test_nested_and_unknown(self):
        phone, simon = self._app("s3", "audio"), self._app("r3", "text")
        self.say("s3", "r3", "a", "one ", "computer pause ", "two ", "computer pause ", "three")
        k1, id1 = self.got(simon)
        k2, id2 = self.got(simon)
        self.assertEqual((k1, k2), ("pause", "pause"))
        self.assertEqual(self.got(simon), "three")
        self.say("s3", "r3", "b", "computer resume ", "and four")       # back to "two"
        self.assertEqual(self.got(simon), ("resume", id2))
        self.assertEqual(self.got(simon), "two and four")
        self.say("s3", "r3", "c", "computer resume ", "five")           # back to "one"
        self.assertEqual(self.got(simon), ("resume", id1))
        self.assertEqual(self.got(simon), "one five")
        # Unknown: pauses, and the phone is asked what was meant.
        self.say("s3", "r3", "d", "draft computer banana")
        self.assertEqual(self.got(simon)[0], "pause")
        reply = phone.messages.get(timeout=5)
        self.assertEqual(reply.sender, "computer")
        self.assertIn("Unknown command: banana", " ".join(reply.sentences))
        self.say("s3", "r3", "e", "computer resume ", "done")
        self.assertEqual(self.got(simon)[0], "resume")
        self.assertEqual(self.got(simon), "draft done")
        phone.close()
        simon.close()

    def test_memo_passes_through_whole(self):
        """A phone's recorded memo: no command parsing, no pause cut-off, markers kept."""
        phone, simon = self._app("s5", "audio"), self._app("r5", "text")
        meta = {"spool": True, "recorded_at": "2026-12-18T15:10:00", "memo": "m1"}
        for i, words in enumerate(["cal add dentist ", "computer pause ", "on Friday"]):
            self.session.put(protocol.publisher_key(self.prefix, "s5"), words.encode(),
                             attachment=protocol.meta("s5", "r5", "audio", "memo-1", i, **meta))
            time.sleep(0.6)                                   # longer than end_silence (0.4 s)
        self.session.put(protocol.publisher_key(self.prefix, "s5"), b"",
                         attachment=protocol.meta("s5", "r5", "audio", "memo-1", 3, end=True, **meta))
        m = simon.messages.get(timeout=5)
        self.assertEqual(m.text, "cal add dentist computer pause on Friday")
        self.assertEqual((m.meta["spool"], m.meta["recorded_at"], m.meta["memo"]),
                         (True, "2026-12-18T15:10:00", "m1"))
        self.assertEqual(phone.wait_notice("delivered", turn="memo-1")["to"], "r5")
        phone.close()
        simon.close()

    def test_paused_contexts_expire(self):
        phone, simon = self._app("s4", "audio"), self._app("r4", "text")
        old = self.hub.stem_timeout_s
        self.hub.stem_timeout_s = 0.5
        try:
            self.say("s4", "r4", "a", "keep this ", "computer pause")
            kind, sid = self.got(simon)
            self.assertEqual(self.got(simon), ("drop", sid))            # within a sweep or two
            self.assertIn("timed out", " ".join(phone.messages.get(timeout=5).sentences))
        finally:
            self.hub.stem_timeout_s = old
        phone.close()
        simon.close()


if __name__ == "__main__":
    unittest.main()
