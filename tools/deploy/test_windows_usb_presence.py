"""Exercise the Windows fallback without a driver, device or running ADB daemon."""
import ctypes
import subprocess
import unittest
from unittest.mock import patch

import wireless as w


class WindowsUsbPresence(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(w, "windows", True))
        self.dll = self.enterContext(patch.object(ctypes, "WinDLL", create=True))
        self.entries = [
            r"USB\VID_1234&PID_0001&MI_02\6&abcdef&0&0002",
            r"USB\VID_1234&PID_0001\7&abc",
            r"USB\VID_1234&PID_0022\Phone",
            r"USB\VID_1234&PID_0001\HeadsetA",
        ]
        self.cm = self.dll.return_value
        self.cm.CM_Get_Device_ID_List_SizeW.side_effect = self.get_size
        self.cm.CM_Get_Device_ID_ListW.side_effect = self.get_list

    def get_size(self, size, enumerator, flags):
        self.assertEqual((enumerator, flags), ("USB", 0x101))
        self.data = "\0".join(self.entries) + "\0\0"
        ctypes.cast(size, ctypes.POINTER(ctypes.c_ulong))[0] = len(self.data)
        return 0

    def get_list(self, enumerator, buffer, size, flags):
        self.assertEqual((enumerator, flags), ("USB", 0x101))
        self.assertEqual(getattr(size, "value", size), len(self.data))
        buffer[:] = self.data
        return 0

    def test_enumerate_present_physical_devices_only(self):
        self.assertEqual(w._present_usb_serials(), {"phone", "headseta"})
        with patch.object(w, "windows", False):
            self.assertEqual(w._present_usb_serials(), set())
        self.dll.assert_called_once()

    def test_list_failures_do_not_leave_stale_evidence(self):
        self.assertTrue(w._present_usb_serials())
        self.cm.CM_Get_Device_ID_ListW.side_effect = None
        self.cm.CM_Get_Device_ID_ListW.return_value = 26
        self.assertEqual(w._present_usb_serials(), set())
        self.dll.side_effect = OSError("unavailable")
        self.assertEqual(w._present_usb_serials(), set())

    def test_usb_and_wifi_same_headset_during_selection_and_setup(self):
        server = 3301
        serial = "HEADSETA"
        rows = [["Phone", "device", "transport_id:3"], [serial, "device", "transport_id:4"],
                ["192.0.2.3:30201", "device", "transport_id:5"],
                ["adb-HEADSETA-x._adb-tls-connect._tcp", "device", "transport_id:6"]]
        hardware = serial

        def shell(name, *args, **kwargs):
            self.assertIn(name, ("Phone", serial))
            if args == ("getprop", "ro.adb.secure"):
                return "1"
            self.assertEqual(args, (w.IDENTITY_COMMAND,))
            if name == "Phone":
                return "Pixel 8\nGoogle\nGoogle\nPhone\nEND"
            return f"B3110\nPico\nPico\n{hardware}\nEND"

        with patch.object(w, "peers", return_value=rows), patch.object(w, "server_devices", return_value=rows), \
             patch.object(w, "shell", side_effect=shell), patch.object(w, "_adb_snapshot", return_value=None), \
             patch.object(w, "paired_peer", return_value=None), patch.object(w, "pairing_revoked", return_value=False), \
             patch.object(w, "via", side_effect=subprocess.CalledProcessError(1, "adb", stderr=b"more than one device")):
            view = {}
            chosen, _ = w.probe_usb({server: rows}, False, view=view)
            self.assertEqual(chosen[:2], (server, serial))
            self.assertNotIn(serial, view["usbDiagnostic"].upper())
            w.verify_wireless_usb(serial, server, chosen[2])
            with self.assertRaises(RuntimeError):
                w.verify_wireless_usb(serial, server, "wrong-token")
            hardware = "different"
            with self.assertRaises(RuntimeError):
                w.select_usb({server: rows}, False)
            hardware = serial
            self.entries.pop()
            with self.assertRaises(RuntimeError):
                w.verify_wireless_usb(serial, server, chosen[2])
