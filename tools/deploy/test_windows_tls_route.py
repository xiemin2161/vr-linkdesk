"""Cover USB-reported TLS ports on a Windows host sharing ADB with another app."""
from contextlib import ExitStack
from unittest import TestCase
from unittest.mock import patch

import tls_endpoint
import win_tls
import wireless as w


class WindowsRouteTests(TestCase):
    token = "a" * 64
    endpoint = "192.168.1.9:43210"

    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        def mock(module, name, **options):
            return stack.enter_context(patch.object(module, name, **options))
        mock(w, "windows", new=True)
        mock(w, "usb_tls_endpoint", return_value="")
        mock(w, "companion_tls_port", return_value="43210")
        mock(w, "paired_peer", return_value={"headsetToken": self.token, "token": "b" * 64})
        mock(w, "pairing_revoked", return_value=False)
        mock(w, "shell", return_value="7: wlan0    inet 192.168.1.9/24 scope global wlan0")
        mock(w, "usb_tls_port", return_value="")
        self.verify = mock(w, "verify_auto_peer", return_value="B3110")
        self.probe = mock(tls_endpoint, "_probe", return_value=None)
        self.rows = mock(w, "server_devices", return_value=[])
        self.peers = mock(w, "peers", return_value=[[self.endpoint, "offline"]])
        self.command = mock(w, "via", return_value="failed to connect")
        self.recover = mock(win_tls, "recover", return_value=(31337, self.endpoint, self.endpoint, "B3110", w.TLS_SERVICE))
        mock(w.time, "sleep")

    def connect(self):
        return w.discover_system_route(self.token, "usb", 5100, "192.168.1.9", {5100: []}, "")

    def test_failed_external_server_is_not_retried_or_reset(self):
        self.assertEqual(self.connect()[0], 31337)
        self.command.assert_called_once_with(5100, "connect", self.endpoint)
        self.recover.assert_called_once()

    def test_network_isolation_stops_before_adb_connect(self):
        self.probe.return_value = "WIFI_TLS_TCP_TIMEOUT"
        with self.assertRaises(w.PairedTLSError) as caught:
            self.connect()
        self.assertEqual(caught.exception.code, "WIFI_TLS_TCP_TIMEOUT")
        self.assertEqual(self.probe.call_count, 2)
        self.command.assert_not_called()
        self.recover.assert_not_called()

    def test_late_mdns_alias_is_verified_before_new_server(self):
        alias = "adb-unit-xyz." + w.TLS_SERVICE
        self.rows.return_value = [[alias, "device"]]
        with patch.object(w, "matching_instance", return_value=True):
            self.assertEqual(self.connect()[1], alias)
        self.verify.assert_called_with(self.token, 5100, alias)
        self.recover.assert_not_called()

    def test_denied_device_cannot_start_another_server(self):
        self.peers.return_value = [[self.endpoint, "unauthorized"]]
        with self.assertRaises(w.PairedTLSError) as caught:
            self.connect()
        self.assertEqual(caught.exception.code, "WIFI_TLS_UNAUTHORIZED")
        self.recover.assert_not_called()

    def test_stale_target_released_before_private_connect(self):
        from unittest.mock import call
        other = ["another", "offline"]
        self.rows.side_effect = [[[self.endpoint, "offline"], other], [other], [other]]
        self.command.side_effect = ["already connected", "disconnected"]
        self.assertEqual(self.connect()[0], 31337)
        self.assertEqual(self.command.call_args_list, [
            call(5100, "connect", self.endpoint), call(5100, "disconnect", self.endpoint)])

    def test_target_now_online_is_not_disconnected(self):
        self.rows.return_value = [[self.endpoint, "device"]]
        self.command.return_value = "already connected"
        self.assertEqual(self.connect()[0], 5100)
        self.command.assert_called_once()
        self.recover.assert_not_called()

    def test_private_missing_transport_is_not_proof_of_tls_failure(self):
        self.peers.return_value = []
        with self.assertRaises(w.PairedTLSError) as caught:
            w.paired_tls_transport(self.token, 31337, self.endpoint)
        self.assertEqual(caught.exception.code, "WIFI_TLS_NO_TRANSPORT")
        self.verify.assert_not_called()

    def test_alias_appearing_during_private_failure_requires_verification(self):
        alias = "adb-unit-xyz." + w.TLS_SERVICE
        self.peers.return_value = []
        self.rows.side_effect = [[], [[alias, "device"]]]
        self.recover.side_effect = w.PairedTLSError("WIFI_TLS_NO_TRANSPORT", "", "")
        with patch.object(w, "matching_instance", return_value=True):
            self.assertEqual(self.connect()[1], alias)
        self.verify.assert_called_with(self.token, 5100, alias)

    def test_auth_error_on_stdout_is_not_hidden_by_stderr(self):
        import subprocess
        self.peers.return_value = []
        self.command.side_effect = subprocess.CalledProcessError(
            1, "adb", output=b"failed to authenticate", stderr=b"daemon started")
        with self.assertRaises(w.PairedTLSError) as caught:
            self.connect()
        self.assertEqual(caught.exception.code, "WIFI_TLS_UNAUTHORIZED")
        self.recover.assert_not_called()

    def test_late_denial_stops_recovery(self):
        offline = [[self.endpoint, "offline"]]
        denied = [[self.endpoint, "unauthorized"]]
        for snapshots in ([denied], [offline, denied], [[], denied]):
            self.rows.side_effect = snapshots
            with self.assertRaises(w.PairedTLSError) as caught:
                self.connect()
            self.assertEqual(caught.exception.code, "WIFI_TLS_UNAUTHORIZED")
            self.recover.assert_not_called()

    def test_verified_online_private_transport_skips_new_connection(self):
        routes = {5100: [[self.endpoint, "offline"]], 31337: [[self.endpoint, "device"]]}
        result = w.discover_system_route(self.token, "usb", 5100, "192.168.1.9", routes, "")
        self.assertEqual(result[:2], (31337, self.endpoint))
        self.verify.assert_called_with(self.token, 31337, self.endpoint)
        self.command.assert_not_called()
        self.recover.assert_not_called()
        self.probe.assert_not_called()
