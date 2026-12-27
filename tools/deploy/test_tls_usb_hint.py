"""Exercise the first Wi-Fi connection without a desktop mDNS announcement."""
from contextlib import ExitStack
import subprocess
from unittest import TestCase
from unittest.mock import call, patch

import wireless as w


TOKEN = "a" * 64
SECRET = "b" * 64
USB = "test-headset"
SERVER = 3333
HOST = "192.168.1.9"
ENDPOINT = HOST + ":43210"


class CompanionPortTests(TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)

        def mock(name, **options):
            return stack.enter_context(patch.object(w, name, **options))

        self.peer = mock("paired_peer", return_value={"headsetToken": TOKEN, "token": SECRET})
        self.revoked = mock("pairing_revoked", return_value=False)
        mock("certificate_pin", return_value="c" * 64)
        self.command = mock("companion_command", return_value=subprocess.CompletedProcess(
            [], 0, b'Broadcast completed: result=1, data="tls:43210"\r\n'))
        mock("auto_services", return_value=[])
        mock("tls_service_reachable", return_value=True)
        mock("headset_wifi_enabled", return_value=True)
        self.shell = mock("shell", side_effect=self.read_property)
        self.identity = mock("identity", return_value=(TOKEN, "B3110"))
        self.adb = mock("via", return_value="connected to " + ENDPOINT)
        mock("peers", side_effect=[[], [[ENDPOINT, "device"]]])
        stack.enter_context(patch.object(w.time, "sleep"))

    def read_property(self, target, command, field, server):
        self.assertEqual((command, server), ("getprop", SERVER))
        return {(USB, "service.adb.tls.port"): "", (ENDPOINT, "ro.adb.secure"): "1"}[target, field]

    def discover(self):
        return w.discover_system_route(TOKEN, USB, SERVER, HOST, {SERVER: []}, "")

    def test_first_connect_uses_usb_hint_then_verifies_wireless_identity(self):
        self.assertEqual(self.discover(), (SERVER, ENDPOINT, ENDPOINT, "B3110", w.TLS_SERVICE))
        self.command.assert_called_once()
        server, device, command = self.command.call_args.args[:3]
        self.assertEqual((server, device), (SERVER, USB))
        self.assertIn(".WIRELESS_TLS_PORT", command)
        self.assertNotIn(SECRET, command)
        self.adb.assert_called_once_with(SERVER, "connect", ENDPOINT)
        self.identity.assert_any_call(ENDPOINT, SERVER)

    def test_offline_transport_recovers_within_the_same_click(self):
        with patch.object(w, "peers", side_effect=[
                [], *([[ENDPOINT, "offline"]] for _ in range(3)), [[ENDPOINT, "device"]]]):
            self.assertEqual(self.discover()[1], ENDPOINT)
        self.adb.assert_called_once_with(SERVER, "connect", ENDPOINT)
        self.identity.assert_any_call(ENDPOINT, SERVER)

    def test_persistent_offline_transport_is_replaced_only_once(self):
        other = ["other-device", "device"]
        with patch.object(w, "peers", side_effect=[
                [other], *([[ENDPOINT, "offline"], other] for _ in range(5)),
                [[ENDPOINT, "device"], other]]):
            self.assertEqual(self.discover()[1], ENDPOINT)
        self.assertEqual(self.adb.call_args_list, [
            call(SERVER, "connect", ENDPOINT), call(SERVER, "disconnect", ENDPOINT),
            call(SERVER, "connect", ENDPOINT)])
        self.identity.assert_any_call(ENDPOINT, SERVER)

    def test_offline_remains_a_failure_after_bounded_reconnect(self):
        with patch.object(w, "peers", return_value=[[ENDPOINT, "offline"]]):
            with self.assertRaises(w.PairedTLSError) as failure:
                self.discover()
        self.assertEqual(failure.exception.code, "WIFI_TLS_OFFLINE")
        self.assertEqual(self.adb.call_args_list, [
            call(SERVER, "connect", ENDPOINT), call(SERVER, "disconnect", ENDPOINT),
            call(SERVER, "connect", ENDPOINT)])

    def test_diagnostics_report_recovery_without_endpoint_or_serial(self):
        marker = w._observations.set({})
        self.addCleanup(w._observations.reset, marker)
        with patch.object(w, "peers", side_effect=[
                [], *([[ENDPOINT, "offline"]] for _ in range(5)), [[ENDPOINT, "device"]]]):
            self.assertEqual(self.discover()[1], ENDPOINT)
        facts = w._observations.get()["WIFI"]
        self.assertIn("加密连接尝试 1：传输离线", facts)
        self.assertIn("加密连接尝试 2：已核验原配对头显", facts)
        self.assertNotIn(ENDPOINT, " ".join(facts))
        self.assertNotIn(TOKEN, " ".join(facts))

    def test_unauthorized_transport_is_never_replaced(self):
        with patch.object(w, "peers", side_effect=[[], [[ENDPOINT, "unauthorized"]]]):
            with self.assertRaises(w.PairedTLSError) as failure:
                self.discover()
        self.assertEqual(failure.exception.code, "WIFI_TLS_UNAUTHORIZED")
        self.adb.assert_called_once_with(SERVER, "connect", ENDPOINT)

    def test_offline_on_first_server_does_not_hide_verified_second_server(self):
        error = w.PairedTLSError("WIFI_TLS_OFFLINE", "offline", "")
        with patch.object(w, "paired_tls_transport", side_effect=[error, "B3110"]) as connect:
            route = w.discover_system_route(TOKEN, USB, SERVER, HOST, {SERVER: [], 5037: []}, "")
        self.assertEqual(route, (5037, ENDPOINT, ENDPOINT, "B3110", w.TLS_SERVICE))
        self.assertEqual(connect.call_args_list, [
            call(TOKEN, SERVER, ENDPOINT, disconnect_mismatch=True),
            call(TOKEN, 5037, ENDPOINT, disconnect_mismatch=True)])

    def test_wrong_wireless_device_is_disconnected(self):
        self.identity.side_effect = lambda device, server: (TOKEN if device == USB else "d" * 64, "B3110")
        with self.assertRaises(w.PairedTLSError) as failure:
            self.discover()
        self.assertEqual(failure.exception.code, "WIFI_TLS_IDENTITY_MISMATCH")
        self.assertEqual(self.adb.call_args_list, [call(SERVER, "connect", ENDPOINT),
                                                  call(SERVER, "disconnect", ENDPOINT)])

    def test_missing_or_different_pairing_never_queries_assistant(self):
        for peer in (None, {}, {"token": SECRET}, {"headsetToken": "d" * 64, "token": SECRET}):
            with self.subTest(peer=bool(peer)):
                self.peer.return_value = peer
                self.assertFalse(w.companion_tls_port(USB, SERVER, TOKEN))
        self.command.assert_not_called()

    def test_revoked_pairing_never_queries_assistant(self):
        self.revoked.return_value = True
        self.assertFalse(w.companion_tls_port(USB, SERVER, TOKEN))
        self.command.assert_not_called()

    def test_timeout_does_not_block_a_late_system_port(self):
        self.command.side_effect = subprocess.TimeoutExpired("adb", 4)
        self.shell.side_effect = ["", "43210", "1"]
        self.assertEqual(self.discover()[1], ENDPOINT)
        self.command.assert_called_once()
        self.adb.assert_called_once_with(SERVER, "connect", ENDPOINT)

    def test_untrusted_receipts_cannot_redirect_the_connection(self):
        for reply in (b'result=0, data="tls:43210"', b'result=1, data="tls:5555"',
                      b'result=1, data="tls:1023"', b'result=1, data="tls:65536"',
                      b'result=1, data="tls:192.168.1.1:43210"',
                      b'result=1, data="tls:43210;extra"', b'result=1'):
            with self.subTest(reply=reply):
                self.command.return_value.stdout = b"Broadcast completed: " + reply
                self.assertFalse(w.companion_tls_port(USB, SERVER, TOKEN))
        self.adb.assert_not_called()

    def test_legacy_port_is_never_used_when_discovery_fails(self):
        with patch.object(w, "auto_services", return_value=[
                (w.TLS_SERVICE, 5038, HOST + ":5555", "name")]):
            self.assertIsNone(w.auto_route(TOKEN, {5038: []}, True, HOST + ":5555", tls_only=True))
            self.adb.assert_not_called()
        self.command.return_value.stdout = b'Broadcast completed: result=1, data="tls:5555"'
        with self.assertRaises(w.PairedTLSError) as failure:
            self.discover()
        self.assertEqual(failure.exception.code, "WIFI_SERVICE_NOT_FOUND")
        self.adb.assert_not_called()
