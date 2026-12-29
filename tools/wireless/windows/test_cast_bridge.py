import socket
import unittest
from threading import Event
from unittest.mock import patch
from pathlib import Path
import cast_bridge as bridge


class VideoTests(unittest.TestCase):
    def test_addresses(self):
        for value in ("127.0.0.1", "example.org", "192.168.1.2:5555", "10.0.0.1/other", "https://user@10.0.0.2"):
            self.assertIsNone(bridge.cast_url(value))
        self.assertEqual(bridge.cast_url("10.0.0.1"), "http://10.0.0.1:3342/cast")

    def test_target(self):
        direct = dict(online=True, paired=True, headsetToken="a", headsetAddress="192.168.1.1")
        self.assertIsNone(bridge.cast_addresses(dict(token="b"), direct)[0])
        self.assertEqual(bridge.cast_addresses({}, direct)[0], "http://192.168.1.1:3342/cast")
        status = dict(vendor="pico", online=True, token="a", enrolled=True, pairingVerified=True,
                      endpoint="10.0.0.2:5555")
        self.assertEqual(bridge.cast_addresses(status, {})[0], "http://10.0.0.2:3342/cast")
        self.assertEqual(bridge.cast_addresses(status | {"token": ""}, {}), (None, None))
        for change in (dict(pairingVerified=False), dict(enrolled=False), dict(wifiVerificationPending=True)):
            self.assertEqual(bridge.cast_addresses(status | change, {}), (None, None))

    def test_usb_route_and_pinned_device(self):
        status = dict(vendor="pico", usb=True, live=True, token="a", autoToken="a", endpoint="10.0.0.2:5555")
        direct = dict(online=True, paired=True, headsetToken="b", headsetAddress="192.168.1.6")
        self.assertEqual(bridge.cast_addresses(status, direct), ("http://10.0.0.2:3342/cast", None))
        self.assertEqual(bridge.cast_addresses(status | dict(live=False), direct), (None, None))
        self.assertEqual(bridge.cast_addresses(status | dict(autoToken="b"), direct), (None, None))
        self.assertEqual(bridge.cast_addresses(status, direct, "b"), (None, None))
        self.assertEqual(bridge.cast_addresses({}, direct, "a"), (None, None))
        self.assertEqual(bridge.cast_addresses(status, direct, "a", status_fresh=False), (None, None))
        self.assertEqual(bridge.cast_addresses({}, direct, direct_fresh=False), (None, None))

    def test_video_only(self):
        path = Path(__file__).parent
        for file in (path/"assistant.py", path.parent.parent/"deploy/desk.py"):
            self.assertNotIn("live_frames", file.read_text(encoding="utf8"))

    def test_windows_receiver_control(self):
        events = []
        exited = Event()

        def notify(receiver, action):
            events.append(action)
            if action == "exited":
                exited.set()

        with patch.dict(bridge.os.environ, LOCALAPPDATA="profile"), patch.object(Path, "mkdir"), \
                patch.object(bridge.subprocess, "CREATE_NO_WINDOW", 0, create=True), \
                patch.object(bridge.subprocess, "Popen") as spawn:
            spawn.return_value.poll.return_value = None
            address = "auto"
            receiver = bridge.Receiver(address, Path("媒体 文件"), notify)
            args, kwargs = spawn.call_args
            self.assertEqual(args[0][2:4], ["--", address])
            env = kwargs["env"]
            endpoint = ("127.0.0.1", int(env["LINKDESK_CAST_PORT"]))
            receiver.command("raise")
            with socket.create_connection(endpoint, timeout=2) as stranger:
                stranger.sendall(b"wrong\nready\n")
            with socket.create_connection(endpoint, timeout=2) as client, client.makefile("rb") as reply:
                client.sendall(env["LINKDESK_CAST_TOKEN"].encode() + b"\nready\ncast-resolve\ncast-playing\n")
                self.assertEqual(bridge.json.loads(reply.readline()), {"command": "raise"})
                receiver.command("route:http://10.0.0.1:3342/cast")
                self.assertEqual(bridge.json.loads(reply.readline()), {"command": "route:http://10.0.0.1:3342/cast"})
                receiver.command("close")
                self.assertEqual(bridge.json.loads(reply.readline()), {"command": "close"})
            self.assertTrue(exited.wait(2))
            self.assertEqual(events, ["ready", "cast-resolve", "cast-playing", "exited"])

    def test_fallback_requires_same_online_confirmed_headset(self):
        status = dict(vendor="pico", online=True, token="a", enrolled=True, pairingVerified=True,
                      endpoint="192.168.1.5:49801")
        direct = dict(online=True, paired=True, headsetToken="a", headsetAddress="192.168.1.6")
        first, second = bridge.cast_addresses(status, direct)
        self.assertEqual((first, second), ("http://192.168.1.5:3342/cast", "http://192.168.1.6:3342/cast"))
        for change in (dict(online=False), dict(paired=False), dict(awaitingConfirmation=True),
                       dict(headsetToken="b"), dict(headsetAddress="192.168.1.5"),
                       dict(headsetAddress="8.8.8.8")):
            self.assertEqual(bridge.cast_addresses(status, direct | change), (first, None))
        self.assertEqual(bridge.cast_addresses(status | dict(online=False), direct), (second, None))
        self.assertEqual(bridge.cast_addresses(status | dict(wifiPairingRevoked=True), direct), (None, None))
        self.assertEqual(bridge.cast_addresses(status | dict(vendor="quest"), direct), (None, None))

    def test_no_menu_or_http_preflight(self):
        source = Path(bridge.__file__).read_text(encoding="utf8")
        for forbidden in ("uiautomator", "HTTPConnection", "desk.bind"):
            self.assertNotIn(forbidden, source)
