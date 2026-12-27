"""Windows paired TLS fallback, isolated from the host's ADB and devices."""
from contextlib import nullcontext
from pathlib import Path
import struct
import socket
import unittest
from unittest.mock import Mock, patch

import win_tls
import wireless


class WinTlsTests(unittest.TestCase):
    endpoint = "192.168.1.9:41111"

    def setUp(self):
        self.w = Mock(folder=Path("."), TLS_SERVICE=wireless.TLS_SERVICE,
                      PairedTLSError=wireless.PairedTLSError,
                      valid_tls_port=wireless.valid_tls_port, address=wireless.address)
        self.w.__file__ = wireless.__file__
        self.w.file_lock.return_value = nullcontext()
        self.w.tls_service_reachable.return_value = True
        self.w.recorded_network_server.return_value = None
        self.w.free_network_port.return_value = 49311
        self.w.server_devices.return_value = []
        self.w.paired_tls_transport.return_value = "B3110"
        self.process = Mock(pid=910)
        self.process.poll.return_value = None
        self.spawn = self.enterContext(patch.object(win_tls.subprocess, "Popen", return_value=self.process))
        self.listener = self.enterContext(patch.object(win_tls, "_owns_listener", return_value=True))
        self.enterContext(patch.object(win_tls.time, "sleep"))

    def recover(self):
        return win_tls.recover(self.w, "token", self.endpoint, {5037: []})

    def test_verified_private_server_is_published_after_identity_check(self):
        with patch.dict(win_tls.os.environ, {"ADB_SERVER_SOCKET": "tcp:localhost:5037"}):
            self.assertEqual(self.recover(), (49311, self.endpoint, self.endpoint, "B3110", wireless.TLS_SERVICE))
        args, kwargs = self.spawn.call_args
        self.assertEqual(Path(args[0][0]), Path(wireless.__file__).resolve().with_name("adb.exe"))
        self.assertEqual(args[0][1:4], ["-L", "tcp:49311", "--one-device"])
        self.assertTrue(args[0][4].startswith("linkdesk-network-only-"))
        self.assertEqual(args[0][5:], ["nodaemon", "server"])
        self.assertEqual(kwargs["creationflags"], 0x08000000)
        self.assertEqual(kwargs["env"]["ADB_MDNS_AUTO_CONNECT"], "0")
        self.assertEqual(kwargs["env"]["ADB_USB"], "0")
        self.assertEqual(kwargs["env"]["ADB_EMU"], "0")
        self.assertNotIn("ADB_SERVER_SOCKET", kwargs["env"])
        self.w.paired_tls_transport.assert_called_once_with("token", 49311, self.endpoint, disconnect_mismatch=True)
        self.w.save_network_server.assert_called_once_with(49311)
        self.w.stop_private_candidate.assert_not_called()

    def test_mismatched_listener_or_exit_is_never_committed(self):
        self.listener.side_effect = [True, False]
        with self.assertRaises(wireless.PairedTLSError):
            self.recover()
        self.w.save_network_server.assert_not_called()
        self.w.stop_private_candidate.assert_called_once_with(self.process)

    def test_identity_failure_stops_only_our_process(self):
        self.w.paired_tls_transport.side_effect = wireless.PairedTLSError("WIFI_TLS_IDENTITY_MISMATCH", "", "")
        with self.assertRaises(wireless.PairedTLSError) as failure:
            self.recover()
        self.assertEqual(failure.exception.code, "WIFI_TLS_IDENTITY_MISMATCH")
        self.w.save_network_server.assert_not_called()
        self.w.stop_private_candidate.assert_called_once_with(self.process)

    def test_save_error_preserves_recorded_daemon(self):
        self.w.recorded_network_server.return_value = 5037
        self.w.save_network_server.side_effect = OSError()
        with self.assertRaises(wireless.PairedTLSError) as failure:
            self.recover()
        self.assertEqual(failure.exception.code, "WIFI_PRIVATE_SAVE_FAILED")
        self.w.stop_private_candidate.assert_called_once_with(self.process)

    def test_no_legacy_port_or_public_or_unreachable_service(self):
        for endpoint in ("192.168.1.9:5555", "1.1.1.1:43210", "invalid"):
            self.assertIsNone(win_tls.recover(self.w, "token", endpoint, {}))
        self.w.tls_service_reachable.return_value = False
        self.assertIsNone(self.recover())
        self.spawn.assert_not_called()

    def test_concurrent_success_reuses_only_verified_endpoint(self):
        self.w.recorded_network_server.return_value = 49312
        self.w.server_devices.return_value = [[self.endpoint, "device"]]
        self.w.verify_auto_peer.return_value = "B3110"
        self.assertEqual(self.recover()[0], 49312)
        self.spawn.assert_not_called()
        self.w.verify_auto_peer.assert_called_once_with("token", 49312, self.endpoint)


class ListenerTests(unittest.TestCase):
    def test_loopback_port_and_pid_must_all_match(self):
        def query(table, size, *args):
            if table is None:
                size._obj.value = 28
                return 122
            struct.pack_into("<7I", table, 0, 1, 2, 0x0100007F, socket.htons(42314), 0, 0, 993)
            return 0
        with patch.object(win_tls.ctypes, "WinDLL", create=True) as dll:
            dll.return_value.GetExtendedTcpTable.side_effect = query
            self.assertTrue(win_tls._owns_listener(993, 42314))
            self.assertFalse(win_tls._owns_listener(991, 42314))
            self.assertFalse(win_tls._owns_listener(993, 42315))
