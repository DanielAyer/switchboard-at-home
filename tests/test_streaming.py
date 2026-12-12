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


if __name__ == "__main__":
    unittest.main()
