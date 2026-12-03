"""The trunk hub over Zenoh. Run with: python3 -m unittest discover -s tests

The protocol tests need nothing. The hub tests start a private Zenoh router on
a loopback port inside the test process and use the stub speech backend, so
they need eclipse-zenoh but no engines. They skip when zenoh is missing.
"""

import importlib.util
import json
import socket
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from switchboard_at_home import config, protocol  # noqa: E402

HAS_ZENOH = importlib.util.find_spec("zenoh") is not None


class ProtocolTest(unittest.TestCase):
    def test_keys(self):
        self.assertEqual(protocol.publisher_key("sah", "phone"), "sah/stt-tts/phone/publisher")
        self.assertEqual(protocol.route_key("sah", "echo", "phone"), "sah/stt-tts/echo/phone")
        self.assertEqual(protocol.inbox_pattern("sah", "phone"), "sah/stt-tts/*/phone")
        self.assertEqual(protocol.sender_of("sah/stt-tts/echo/phone"), "echo")
        self.assertEqual(protocol.sender_of("sah/stt-tts/phone/publisher"), "phone")

    def test_names_are_an_allow_list(self):
        for good in ("phone", "echo-2", "a", "x" * 32):
            self.assertIsNone(protocol.check_name(good), good)
        for bad in ("", "Phone", "a/b", "*", "a$b", "a?", "a#", "x" * 33, "a b", "a_b",
                    "'; drop table apps; --", None, 5):
            self.assertIsNotNone(protocol.check_name(bad), bad)
        for reserved in protocol.RESERVED:
            self.assertIn("reserved", protocol.check_name(reserved))

    def test_meta_round_trip(self):
        m = protocol.loads(protocol.meta("a", "b", "audio", "t1", 3, end=True, rate=16000))
        self.assertEqual(m, {"from": "a", "to": "b", "format": "audio", "turn": "t1",
                             "seq": 3, "end": True, "rate": 16000})
        self.assertEqual(protocol.loads(b"not json"), {})


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@unittest.skipUnless(HAS_ZENOH, "eclipse-zenoh not installed")
class HubTest(unittest.TestCase):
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
        cfg["backend"]["class"] = "switchboard_at_home.backends.stub:StubBackend"
        cfg["zenoh"]["connect"] = [endpoint]
        cfg["service"]["prefix"] = "sah-test"
        cfg["trunk"]["turn_timeout_s"] = 1
        cls.prefix = cfg["service"]["prefix"]
        cls.hub = Hub(cfg)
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

    def _names(self):
        from switchboard_at_home.client import directory
        return {a["name"]: a for a in directory(self.session, self.prefix)}

    def test_register_refuses_bad_and_taken_names(self):
        from switchboard_at_home.client import TrunkApp
        with self.assertRaisesRegex(RuntimeError, "lowercase"):
            TrunkApp(self.session, self.prefix, "Bad*Name", "text")
        with self.assertRaisesRegex(RuntimeError, "reserved"):
            TrunkApp(self.session, self.prefix, "publisher", "text")
        with self.assertRaisesRegex(RuntimeError, "format"):
            TrunkApp(self.session, self.prefix, "fmt", "video")
        first = self._app("taken", "text")
        with self.assertRaisesRegex(RuntimeError, "online"):
            TrunkApp(self.session, self.prefix, "taken", "text")
        first.close()

    def test_directory_lists_and_forgets(self):
        app = self._app("lister", "audio")
        self.assertEqual(self._names()["lister"], {"name": "lister", "format": "audio",
                                                  "kind": "user"})
        app.close()
        for _ in range(40):
            if "lister" not in self._names():
                break
            time.sleep(0.1)
        self.assertNotIn("lister", self._names())

    def test_audio_to_text_and_back(self):
        phone, agent = self._app("phone-a", "audio"), self._app("agent-a", "text")
        turn = phone.send("agent-a", b"\x00\x00" * 16000)          # 1 s of audio
        self.assertEqual(phone.wait_notice("queued", turn=turn)["position"], 1)
        heard = agent.messages.get(timeout=5)
        self.assertEqual((heard.sender, heard.format), ("phone-a", "text"))
        self.assertIn("1.0 s", heard.text)
        self.assertIn("1.0 s", phone.wait_notice("transcribed", turn=turn)["text"])

        agent.send("phone-a", "One. Two.")
        reply = phone.messages.get(timeout=5)
        self.assertEqual((reply.sender, reply.format), ("agent-a", "audio"))
        self.assertEqual(reply.sentences, ["One.", "Two."])
        self.assertEqual(len(reply.data), 2 * int(24000 * 0.4) * 2)    # stub: 0.4 s a sentence
        phone.close()
        agent.close()

    def test_queue_is_first_in_first_out(self):
        a, b, agent = self._app("fifo-a", "audio"), self._app("fifo-b", "audio"), \
            self._app("fifo-agent", "text")
        b.send("fifo-agent", b"\x00\x00" * 8000)        # 0.5 s, sent first
        a.send("fifo-agent", b"\x00\x00" * 16000)
        first, second = agent.messages.get(timeout=5), agent.messages.get(timeout=5)
        self.assertEqual((first.sender, second.sender), ("fifo-b", "fifo-a"))
        for app in (a, b, agent):
            app.close()

    def test_turn_without_end_is_sent_after_timeout(self):
        phone, agent = self._app("quiet-phone", "audio"), self._app("quiet-agent", "text")
        self.session.put(protocol.publisher_key(self.prefix, "quiet-phone"), b"\x00\x00" * 320,
                         attachment=protocol.meta("quiet-phone", "quiet-agent", "audio", "t9", 0))
        self.assertEqual(agent.messages.get(timeout=5).sender, "quiet-phone")
        phone.close()
        agent.close()

    def test_unknown_destination_and_spoofed_sender(self):
        phone, agent = self._app("lonely", "audio"), self._app("victim", "text")
        turn = phone.send("nobody", b"\x00\x00" * 320)
        with self.assertRaisesRegex(RuntimeError, "no app named 'nobody'"):
            phone.wait_notice("delivered", turn=turn, timeout=5)
        # claims to be "lonely" on someone else's publisher key: ignored
        self.session.put(protocol.publisher_key(self.prefix, "victim"), "hi",
                         attachment=protocol.meta("lonely", "victim", "text", "x", 0, end=True))
        time.sleep(0.5)
        self.assertTrue(agent.messages.empty())
        phone.close()
        agent.close()


    def test_shutdown_notice(self):
        from switchboard_at_home.hub import Hub
        cfg = config.defaults()
        cfg["backend"]["class"] = "switchboard_at_home.backends.stub:StubBackend"
        cfg["zenoh"]["connect"] = self.hub.cfg["zenoh"]["connect"]
        cfg["service"]["prefix"] = "sah-test-2"
        hub = Hub(cfg)
        time.sleep(0.3)
        from switchboard_at_home.client import TrunkApp
        app = TrunkApp(self.session, "sah-test-2", "stayer", "audio")
        time.sleep(0.3)
        hub.close()
        self.assertEqual(app.wait_notice("shutdown", timeout=5)["reason"], "SaH is shutting down")
        app.close()


if __name__ == "__main__":
    unittest.main()
