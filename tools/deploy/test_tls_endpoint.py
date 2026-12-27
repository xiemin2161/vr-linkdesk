import subprocess
from unittest import TestCase
from unittest.mock import Mock, patch, call

import wireless
import tls_endpoint


class EndpointTests(TestCase):
    def setUp(self):
        self.w = Mock(wraps=wireless)
        self.w.PairedTLSError = wireless.PairedTLSError
        self.token = "a" * 64
        self.w.paired_peer.return_value = {"token": "b" * 64, "headsetToken": self.token}
        self.w.pairing_revoked.return_value = False
        self.w.verify_auto_peer.return_value = "B3110"
        self.w.shell.return_value = "3: wlan0 inet 192.168.1.20/24 scope global wlan0"
        self.w.usb_tls_port.return_value = ""
        self.w.companion_tls_port.return_value = "41001"
        self.w._observe = Mock()
        patcher = patch.object(tls_endpoint.socket, "create_connection")
        self.connect = patcher.start()
        self.addCleanup(patcher.stop)

    def resolve(self, endpoint="192.168.1.20:41000"):
        return tls_endpoint.resolve(self.w, self.token, "usb", 5037, endpoint, {})

    def test_success_needs_no_refresh(self):
        self.assertEqual(self.resolve(), "192.168.1.20:41000")
        self.w.usb_tls_port.assert_not_called()
        self.w.companion_tls_port.assert_not_called()
        self.w.verify_auto_peer.assert_called_once_with(self.token, 5037, "usb")

    def test_select_only_live_private_wifi_addresses(self):
        self.w.shell.return_value += ("\n4: eth0 inet 192.168.1.22/24\n3: wlan0 inet 8.8.8.8/24"
                                      "\n3: wlan0 inet 192.168.1.21/24")
        self.connect.side_effect = [TimeoutError(), self.connect.return_value]
        self.assertEqual(self.resolve(), "192.168.1.21:41000")
        self.assertEqual(self.connect.call_args_list, [
            call(("192.168.1.20", 41000), timeout=0.6), call(("192.168.1.21", 41000), timeout=0.6)])

    def test_new_address_requires_fresh_port(self):
        self.assertEqual(self.resolve("192.168.1.99:41000"), "192.168.1.20:41001")
        self.connect.assert_called_once_with(("192.168.1.20", 41001), timeout=0.6)
        self.w.companion_tls_port.assert_called_once()

    def test_refreshed_service(self):
        self.connect.side_effect = [OSError(10061, "refused"), self.connect.return_value]
        self.assertEqual(self.resolve(), "192.168.1.20:41001")
        self.w.companion_tls_port.assert_called_once()
        self.assertNotIn("192.168", str(self.w._observe.call_args_list))
        self.assertNotIn("41001", str(self.w._observe.call_args_list))

    def test_classification_bounded(self):
        for code, expected in [(10060, "TCP_TIMEOUT"), (10061, "REFUSED"), (10051, "UNREACHABLE"),
                               (10065, "UNREACHABLE"), (10013, "TCP_BLOCKED"), (10054, "TCP_FAILED")]:
            with self.subTest(code=code):
                self.connect.reset_mock()
                self.connect.side_effect = OSError(code, "error")
                with self.assertRaises(wireless.PairedTLSError) as caught:
                    self.resolve()
                self.assertEqual(caught.exception.code, "WIFI_TLS_" + expected)
                self.assertEqual(self.connect.call_count, 2)

    def test_invalid_or_legacy_port(self):
        for port in ("5555", "0", "99999", "unknown"):
            with self.assertRaises(wireless.PairedTLSError):
                self.resolve("192.168.1.20:" + port)
        self.connect.assert_not_called()

    def test_missing_or_changed_identity(self):
        self.w.verify_auto_peer.return_value = ""
        with self.assertRaises(wireless.PairedTLSError) as caught:
            self.resolve()
        self.assertEqual(caught.exception.code, "WIFI_TLS_IDENTITY_MISMATCH")
        self.connect.assert_not_called()

    def test_no_probe_after_usb_loss(self):
        self.w.shell.side_effect = subprocess.TimeoutExpired("adb", 1)
        with self.assertRaises(wireless.PairedTLSError) as caught:
            self.resolve()
        self.assertEqual(caught.exception.code, "WIFI_TLS_NO_ADDRESS")
        self.connect.assert_not_called()

    def test_revoked_between_rounds(self):
        self.w.pairing_revoked.side_effect = [False, True]
        self.connect.side_effect = TimeoutError()
        with self.assertRaises(wireless.PairedTLSError):
            self.resolve()
        self.connect.assert_called_once()
        self.w.companion_tls_port.assert_not_called()
