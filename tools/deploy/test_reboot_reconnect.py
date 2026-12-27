"""Reboot with no USB and no active headset assistant, using the desktop status path."""
import hashlib
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

with patch.dict(os.environ, FORGE_ROOT=os.getenv("LINKDESK_TEST_WORK", ".")):
    import wireless as w


class RebootReconnect(TestCase):
    old = "192.168.1.7:33763"
    fresh = "192.168.1.29:40113"

    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory(dir=os.getenv("LINKDESK_TEST_WORK"))))
        direct = root / "direct"
        direct.mkdir()
        self.serial = "mock-headset"
        self.token = hashlib.sha256(self.serial.encode()).hexdigest()
        self.peer = dict(headsetToken=self.token, token="b"*64, deviceIdentity={
            "serial": self.serial, "model": "B3110", "manufacturer": "PICO", "brand": "PICO"})
        (direct / "peer.json").write_text(json.dumps(self.peer))
        self.services = f"adb-{self.serial}-new _adb-tls-connect._tcp. {self.fresh}"
        self.connected = ""
        self.secure = "1"
        self.attempts = []
        self.no_route = False
        self.enterContext(patch.multiple(
            w, folder=root, cache=root / "devices.local", DIRECT_FOLDER=direct,
            local_servers=Mock(return_value=[5037]), server_devices=self.rows, peers=self.rows,
            shell=self.shell, via=self.adb, certificate_pin=Mock(return_value="test-pin"),
            companion_sleeping=Mock(return_value=True), pairing_receipt=Mock(return_value=(0, "")),
            connection_mode=Mock(return_value="auto"), recorded_network_server=Mock(return_value=None)))
        self.enterContext(patch.object(w.time, "sleep"))
        self.enterContext(patch.object(w.time, "time", return_value=1000))
        w.save({}, self.token, "192.168.1.7", "B3110")
        w.save_auto(self.token, enabled=True, tls_endpoint=self.old)

    def rows(self, server, **kwargs):
        return [[self.connected, "device"]] if self.connected else []

    def shell(self, target, *args, server):
        self.assertEqual(target, self.connected)
        if args == (w.IDENTITY_COMMAND,):
            return f"B3110\nPICO\nPICO\n{self.serial}\nEND"
        if args == ("getprop", "ro.adb.secure"):
            return self.secure
        if args[:3] == ("settings", "get", "global"):
            return "1"
        self.fail(f"Unexpected operation {args}")

    def adb(self, server, op, arg):
        if (op, arg) == ("mdns", "services"):
            return self.services
        if op == "connect":
            self.attempts.append(arg)
            if self.no_route:
                return "no route to host"
            if arg == self.fresh:
                self.connected = arg
                return f"connected to {arg}"
            return "connection refused"
        if op == "disconnect":
            self.connected = ""
            return ""
        self.fail(f"Unexpected ADB operation {op}")

    def assert_reconnected(self):
        status = w.run("status")
        self.assertFalse(status["usb"])
        self.assertTrue(status["online"] and status["pairingVerified"])
        self.assertTrue(status["autoActive"])
        self.assertEqual(status["deviceIdentity"], self.peer["deviceIdentity"])
        self.assertEqual(w.auto_state(self.token)["tlsEndpoint"], self.fresh)
        self.assertEqual(w.read_records()[self.token][0], "192.168.1.29")
        self.assertEqual(w.run("target", wifi_target=True)[3], self.fresh)

    def test_unrelated_usb_does_not_hide_live_wifi_details(self):
        self.connected = self.fresh
        rows = self.rows(5037) + [["phone", "device", "usb:1"]]
        original = w.identity

        def identify(target, server):
            if target == "phone":
                raise w.UnsupportedDevice("未识别到 PICO 或 Quest 头显，请检查型号和授权。")
            return original(target, server)

        with patch.object(w, "server_devices", return_value=rows), patch.object(w, "identity", identify):
            status = w.run("status")
            self.assertTrue(status["online"])
            self.assertFalse(status["usb"])
            self.assertEqual(status["deviceIdentity"], self.peer["deviceIdentity"])
            self.assertEqual(w.run("target")[3], self.fresh)
            self.assertEqual(w.run("target", wifi_target=True)[3], self.fresh)
            import desk
            from io import BytesIO
            from unittest.mock import MagicMock

            def adb_process(command, **kwargs):
                self.assertEqual(command[command.index("-s") + 1], self.fresh)
                output = {("dumpsys", "battery"): b"status: 2\nlevel: 76",
                          ("df", "-k", "/data"): b"/dev/mock 2000000 500000 1500000 25% /data"}
                process = MagicMock(returncode=0)
                process.__enter__.return_value = process
                process.poll.return_value = 0
                process.stdout = BytesIO(output[tuple(command[command.index("shell") + 1:])])
                return process

            with patch.object(w.subprocess, "Popen", adb_process):
                self.assertEqual(desk.info(), dict(token=self.token, battery=76, charging=True,
                                                   used=0.512, total=2.048))
            with patch.object(w, "connection_mode", return_value="usb"), self.assertRaises(w.UnsupportedDevice):
                w.run("target")
            with self.assertRaises(w.UnsupportedDevice):
                w.run("usb-target")

            self.serial = "different"
            with self.assertRaises(RuntimeError):
                w.run("target")

    def test_wifi_status_reads_process_without_checking_updates(self):
        self.connected = self.fresh
        response = Mock(returncode=0)
        with patch.object(w, "companion_command", return_value=response) as probe, \
                patch.object(w, "inspect_companion") as inspect:
            for output, running in ((b"mock-headset\nRUNNING", True), (b"mock-headset\nSTOPPED", False),
                                    (b"other\nRUNNING", None), (b"mock-headset\nUNAVAILABLE", None)):
                response.stdout = output
                self.assertIs(w.run("status")["companionRunning"], running)
                self.assertTrue(any("pidof" in c.args[2] for c in probe.call_args_list))
            inspect.assert_not_called()

    def test_version_over_wifi_is_from_matched_package(self):
        self.connected = self.fresh
        response = Mock(returncode=0, stdout=b"mock-headset\n    versionName=0.97.2\n")
        with patch.object(w, "companion_command", return_value=response) as probe:
            self.assertEqual(w.run("status")["companionVersion"], "0.97.2")
            self.assertEqual(probe.call_args.args[1], self.fresh)
            for invalid in (b"other\nversionName=0.98.1", b"mock-headset\nversionName=null", b""):
                response.stdout = invalid
                self.assertIsNone(w.installed_companion_version(self.fresh, 5037, self.token))
            probe.side_effect = w.subprocess.TimeoutExpired("adb", 2)
            state = w.run("status")
            self.assertTrue(state["online"])
            self.assertIsNone(state["companionRunning"])

    def test_paired_wifi_updates_only_older_helper(self):
        self.connected = self.fresh
        apk = Path(__file__)
        inspect = Mock(side_effect=["update", "ready", "ready", "newer", "missing", "unknown"])
        install = Mock(return_value="Success")
        self.enterContext(patch.multiple(
            w, supports_wireless_setup=Mock(return_value=True),
            companion_apk=Mock(return_value=apk), companion_metadata=Mock(return_value=("pin", 42)),
            inspect_companion=inspect, via=install))
        self.assertIn("已同步", w.run("repair-companion", self.token))
        for expected in ("已确认", "版本更高", "未安装"):
            self.assertIn(expected, w.run("repair-companion", self.token))
        with self.assertRaises(RuntimeError):
            w.run("repair-companion", self.token)
        self.assertEqual([c.args for c in install.call_args_list if "install" in c.args],
                         [(5037, "-s", self.fresh, "install", "-r", str(apk))])

    def test_manual_wifi_with_unrelated_usb_on_other_server(self):
        self.exercise_wifi_update("update-companion")

    def test_automatic_wifi_with_unrelated_usb_on_other_server(self):
        self.exercise_wifi_update("repair-companion")

    def exercise_wifi_update(self, mode):
        self.connected = self.fresh
        original = w.identity
        def identify(target, server):
            if target == "phone":
                raise w.UnsupportedDevice("未识别到 PICO 或 Quest 头显，请检查型号和授权。")
            return original(target, server)

        def via(server, *args):
            if server == 5038 and args == ("-d", "get-serialno"):
                return "phone"
            if "install" in args:
                return "Success"
            return self.adb(server, *args)

        calls = Mock(side_effect=via)
        apk = Path(__file__)
        self.enterContext(patch.multiple(
            w, local_servers=Mock(return_value=[5038, 5037]),
            server_devices=lambda server, **kw: [["phone", "device"]] if server == 5038 else self.rows(server),
            identity=identify, supports_wireless_setup=Mock(return_value=True),
            companion_apk=Mock(return_value=apk), companion_metadata=Mock(return_value=("pin", 42)),
            inspect_companion=Mock(side_effect=["update", "update", "ready"]), via=calls))
        status = w.run("status")
        self.assertTrue(status["online"])
        self.assertEqual(status["connectionLog"][-1]["code"], "CONNECTION_CHECKED")
        self.assertEqual(status["connectionLog"][0]["code"], "USB_UNSUPPORTED_DEVICE")
        with patch.object(w.events, "step") as step:
            self.assertEqual(w.run("check-companion", self.token), "available")
            self.assertFalse(any("install" in c.args for c in calls.call_args_list))
            self.assertIn("已同步", w.run(mode, self.token))
            self.assertFalse(any(c.args[1] == "failed" for c in step.call_args_list))
            self.assertTrue(any(c.args[2] == "USB_UNSUPPORTED_DEVICE" for c in step.call_args_list))
        with self.assertRaises(RuntimeError):
            w.run("update-companion", "0"*64)
        with patch.object(w, "connection_mode", return_value="usb"), self.assertRaises(RuntimeError):
            w.run("update-companion", self.token)
        self.assertEqual([c.args for c in calls.call_args_list if "install" in c.args],
                         [(5037, "-s", self.fresh, "install", "-r", str(apk))])

    def test_manual_check_never_installs_and_update_rechecks(self):
        self.connected = self.fresh
        inspect = Mock(side_effect=["ready", "update", "newer", "missing", "unknown",
                                    "ready", "newer", "missing", "update", "ready"])
        via = Mock(return_value="Success")
        self.enterContext(patch.multiple(
            w, supports_wireless_setup=Mock(return_value=True),
            companion_apk=Mock(return_value=Path(__file__)), companion_metadata=Mock(return_value=("pin", 42)),
            inspect_companion=inspect, via=via))
        def action(mode):
            return w.device_flow.run_action(mode, self.token, wireless_module=w)
        for expected in ("current", "available", "newer", "missing"):
            self.assertEqual(action("check-companion"), expected)
        with self.assertRaises(RuntimeError):
            action("check-companion")
        self.assertIn("版本一致", action("update-companion"))
        self.assertIn("版本更高", action("update-companion"))
        with self.assertRaises(RuntimeError):
            action("update-companion")
        self.assertFalse(any("install" in call.args for call in via.call_args_list))
        self.assertIn("已同步", action("update-companion"))
        self.assertEqual(sum("install" in call.args for call in via.call_args_list), 1)
        self.assertTrue(all(call.kwargs.get("target_version") == 42 for call in inspect.call_args_list))

    def test_update_rechecks_target_even_when_not_installing(self):
        self.connected = self.fresh
        for state in ("newer", "missing", "ready", "update"):
            with self.subTest(state=state), patch.multiple(
                    w, supports_wireless_setup=Mock(return_value=True),
                    companion_apk=Mock(return_value=Path(__file__)), companion_metadata=Mock(return_value=("pin", 42)),
                    inspect_companion=Mock(return_value=state),
                    verify_update_peer=Mock(side_effect=[None, RuntimeError("设备已变化")])):
                with self.assertRaisesRegex(RuntimeError, "设备已变化"):
                    w.run("update-companion", self.token)

    def test_wifi_update_rejects_wrong_token_and_revocation(self):
        self.connected = self.fresh
        with patch.object(w, "ensure_companion") as install:
            for mode in ("repair-companion", "check-companion", "update-companion"):
                with self.assertRaises(RuntimeError):
                    w.run(mode, "c"*64)
                with patch.object(w, "pairing_revoked", return_value=True), self.assertRaises(RuntimeError):
                    w.run(mode, self.token)
            install.assert_not_called()

    def test_reboot_waits_for_service_then_recovers_without_bridge(self):
        service, self.services = self.services, ""
        self.assertFalse(w.run("status")["online"])
        self.assertTrue(w.auto_state(self.token)["enabled"])
        self.services = service.replace("._tcp.", "._tcp.local.")
        self.assertFalse(w.run("status")["online"])
        w.time.time.return_value += w.AUTO_RETRY_SECONDS + 1
        self.assert_reconnected()

    def test_private_recovery_follows_new_advertised_port(self):
        self.no_route = True

        def recover(token, address, servers):
            self.assertEqual((token, address, servers), (self.token, self.fresh, {5037}))
            self.connected = address
            return 3333, address, address, "B3110", w.TLS_SERVICE

        with patch.object(w.sys, "platform", "darwin"), patch.object(w, "recover_paired_tls", side_effect=recover):
            self.assert_reconnected()

    def test_already_connected_named_transport_after_reboot(self):
        self.connected = f"adb-{self.serial}-new._adb-tls-connect._tcp.local."
        status = w.run("status")
        self.assertTrue(status["online"])
        self.assertEqual(self.attempts, [])
        self.assertEqual(w.auto_state(self.token)["tlsEndpoint"], self.fresh)
        self.assertEqual(w.read_records()[self.token][0], "192.168.1.29")
        self.assertEqual(w.run("target", wifi_target=True)[3], self.connected)

    def test_reboot_without_assistant_rejects_insecure_and_wrong_devices(self):
        for serial, secure in [("different", "1"), ("mock-headset", "0")]:
            with self.subTest(serial=serial):
                self.serial, self.secure = serial, secure
                w.time.time.return_value += w.AUTO_RETRY_SECONDS + 1
                self.assertFalse(w.run("status")["online"])
                self.assertEqual(w.auto_state(self.token)["tlsEndpoint"], self.old)

    def test_paused_disabled_and_revoked_do_not_initiate_connections(self):
        for enabled, paused in [(True, True), (False, False), (True, False)]:
            w.save_auto(self.token, enabled=enabled, enrolled=True, paused=paused, tls_endpoint=self.old)
            if enabled and not paused:
                w.revoked_path(self.token).touch()
            status = w.run("status")
            self.assertFalse(status["online"])
            if paused:
                self.assertTrue(status["autoPaused"])
            self.assertEqual(self.attempts, [])
