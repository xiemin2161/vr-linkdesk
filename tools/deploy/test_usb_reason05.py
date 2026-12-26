"""Regression for two online ADB rows without USB markers or a usable snapshot."""
from contextlib import ExitStack
import subprocess
import unittest
from unittest.mock import patch

import wireless as w


class MissingTransportMetadataTests(unittest.TestCase):
    headset = ["headset", "device", "transport_id:11"]
    phone = ["phone", "device", "transport_id:22"]
    second = ["second", "device", "transport_id:33"]

    def setUp(self):
        def fields(target, command, server):
            self.assertEqual(server, 3333)
            self.assertEqual(command, w.IDENTITY_COMMAND)
            if target == "phone":
                return "Pixel 8\nGoogle\nGoogle\nphone-private\nEND"
            self.assertIn(target, ("headset", "second"))
            return f"B3110\nPico\nPico\n{target}-private\nEND"

        self.error = b"more than one device"

        def ambiguous(server, *args):
            self.assertEqual((server, *args), (3333, "-d", "get-serialno"))
            raise subprocess.CalledProcessError(1, "adb", stderr=self.error)

        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(w, "paired_peer", return_value=None))
        stack.enter_context(patch.object(w, "pairing_revoked", return_value=False))
        stack.enter_context(patch.object(w, "via", side_effect=ambiguous))
        stack.enter_context(patch.object(w, "_adb_snapshot", return_value=None))
        self.present = stack.enter_context(patch.object(w, "_present_usb_serials", return_value=set()))
        self.devices = stack.enter_context(patch.object(w, "server_devices", return_value=[self.phone, self.headset]))
        self.read = stack.enter_context(patch.object(w, "shell", side_effect=fields))
        self.path = stack.enter_context(patch.object(w, "_usb_path", return_value=True))

    def test_headset_and_phone_in_either_order(self):
        for windows in (True, False):
            for rows in ([self.phone, self.headset], [self.headset, self.phone]):
                with self.subTest(windows=windows, rows=rows), patch.object(w, "windows", windows):
                    self.read.reset_mock()
                    view = {}
                    usb, hint = w.probe_usb({3333: rows}, False, view=view)
                    self.assertEqual((usb[1], usb[3], hint), ("headset", "B3110", ""))
                    self.assertEqual({c.args[0] for c in self.read.call_args_list}, {"headset", "phone"})
                    self.assertNotIn("-private", view["usbDiagnostic"])

    def test_phone_path_does_not_prove_headset_is_wired(self):
        self.path.side_effect = lambda server, transport_id: str(transport_id) == "22"
        with self.assertRaises(RuntimeError):
            w.select_usb({3333: [self.phone, self.headset]}, False)

    def test_identity_alone_never_proves_usb(self):
        self.path.return_value = False
        with self.assertRaises(RuntimeError):
            w.select_usb({3333: [self.phone, self.headset]}, False)

    def test_windows_present_usb_requires_matching_transport_and_serial(self):
        self.path.return_value = False
        self.present.return_value = {"headset-private"}
        with self.assertRaises(RuntimeError):
            w.select_usb({3333: [self.phone, self.headset]}, False)
        rows = [self.phone, ["headset-private", "device", "transport_id:11"]]
        self.devices.return_value = rows
        self.read.side_effect = lambda target, command, server: (
            "B3110\nPico\nPico\nheadset-private\nEND" if target == "headset-private"
            else "Pixel 8\nGoogle\nGoogle\nphone-private\nEND")
        with patch.object(w, "windows", True):
            self.assertEqual(w.select_usb({3333: rows}, False)[0][1], "headset-private")

    def test_explicit_multiple_usb_proves_two_but_not_three_rows(self):
        self.error = b"more than one USB device"
        self.path.return_value = False
        rows = [self.phone, self.headset]
        self.assertEqual(w.select_usb({3333: rows}, False)[0][1], "headset")
        self.devices.return_value = rows + [["192.0.2.1:5555", "device", "transport_id:44"]]
        self.assertEqual(w.select_usb({3333: self.devices.return_value}, False)[0][1], "headset")
        self.devices.return_value = rows + [["third", "unauthorized", "transport_id:45"]]
        with self.assertRaises(RuntimeError):
            w.select_usb({3333: self.devices.return_value}, False)

    def test_generation_changed_after_check_rejects_stale_proof(self):
        self.devices.return_value = [self.phone, ["headset", "device", "transport_id:99"]]
        with self.assertRaises(RuntimeError):
            w.select_usb({3333: [self.phone, self.headset]}, False)
        self.devices.assert_called_once_with(3333)

    def test_wifi_and_mdns_aliases_never_compete_with_usb(self):
        rows = [self.phone, ["192.0.2.1:37501", "device", "transport_id:14"],
                ["adb-peer._adb-tls-connect._tcp", "device", "transport_id:15"], self.headset]
        self.devices.return_value = rows
        usb, hint = w.select_usb({3333: rows}, False)
        self.assertEqual((usb[1], hint), ("headset", ""))

    def test_two_same_model_headsets_require_choice(self):
        rows = [self.headset, self.second]
        self.devices.return_value = rows
        view = {}
        with patch.object(w, "folder") as folder:
            folder.__truediv__.return_value.read_text.side_effect = FileNotFoundError
            with self.assertRaises(RuntimeError) as failure:
                w.select_usb({3333: rows}, False, view=view)
        self.assertEqual(str(failure.exception), w.MULTIPLE_USB_HEADSETS)
        choices = view["usbChoices"]
        self.assertEqual(len(choices), 2)
        for choice in choices:
            usb, _ = w.select_usb({3333: rows}, False, requested=choice["token"])
            self.assertEqual(usb[1] + "-private", choice["serial"])
