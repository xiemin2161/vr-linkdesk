"""Offline tests of PICO wireless enrollment and connection workflows."""
import ast
import hashlib
import io
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[3]
with patch.dict(os.environ, {"FORGE_ROOT": str(ROOT)}), \
     patch.object(sys, "path", [str(ROOT / "tools/deploy"), *sys.path]):
    spec = importlib.util.spec_from_file_location("wireless_backend", ROOT / "tools/deploy/wireless.py")
    wireless = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = wireless
    spec.loader.exec_module(wireless)
    import tls_endpoint
    import win_tls

REAL_PAIRING_STATUS = wireless.pairing_status
TOKEN = hashlib.sha256(b"test-serial").hexdigest()
IP = "192.168.1.8"
ENDPOINT = IP + ":5555"


class WirelessTests(unittest.TestCase):
    def test_passive_usb_removal_is_a_completed_check(self):
        for online in (True, False):
            steps = wireless.connection_log(False, "未检测到 USB 头显。", online)
            self.assertEqual([s["code"] for s in steps], [
                "USB_ABSENT", "WIFI_CONNECTED" if online else "WIFI_DISCONNECTED", "CONNECTION_CHECKED"])
            self.assertTrue(all(s["state"] == "succeeded" and not s["action"] for s in steps))
        self.assertEqual(wireless.usb_diagnostic("未检测到 USB 头显。")[0], "USB_NOT_FOUND")
        self.assertEqual(wireless.connection_log(True, "", False)[0]["code"], "USB_CONNECTED")

    def test_passive_usb_errors_keep_remediation_even_when_wifi_works(self):
        for hint, code in [("尚未授权", "USB_UNAUTHORIZED"), ("当前离线", "USB_OFFLINE"),
                           (wireless.MULTIPLE_USB_HEADSETS, "MULTIPLE_USB_HEADSETS"),
                           ("无法确认是否只有一台", "USB_SELECTION_UNCERTAIN"), ("查询失败", "USB_QUERY_FAILED")]:
            first, wifi, last = wireless.connection_log(False, hint, True)
            expected = "succeeded" if code in ("MULTIPLE_USB_HEADSETS", "USB_UNAUTHORIZED") else "failed"
            self.assertEqual((first["code"], wifi["code"], last["state"]), (code, "WIFI_CONNECTED", expected))
            self.assertTrue(first["action"])

    def setUp(self):
        self.enterContext(patch.object(tls_endpoint, "_probe", return_value=None))
        self.enterContext(patch.object(wireless, "paired_peer", return_value={"headsetToken": TOKEN, "token": "b"*64}))
        self.enterContext(patch.object(wireless, "pairing_status", return_value=1))
        self.records = {}
        self.usb = False
        self.online = False
        self.usb_marker = True
        self.usb_state = "device"
        self.mixed_markers = False
        self.usb_count = 1
        self.serial = "test-serial"
        self.remote_serial = "test-serial"
        self.model = "PICO 4"
        self.manufacturer = "Pico"
        self.tcp_port = "-1"
        self.adb_enabled = "1"
        self.commands = []
        self.alternate_devices = []
        self.usb_port = 17483
        self.routed = []
        self.preferred = "auto"
        self.wlan_available = True
        self.live_ip = IP
        self.network_target = ENDPOINT

    def adb(self, *args):
        if args[0] == "-P":
            self.routed.append(args)
            args = args[2:]
        self.commands.append(args)
        if args == ("devices", "-l"):
            devices = ["List of devices attached"]
            if self.usb:
                for i in range(self.usb_count):
                    marker = " usb:1" if self.usb_marker and (not self.mixed_markers or i == 0) else ""
                    devices.append(f"usb-device{i} {self.usb_state}{marker} model:PICO_4")
            if self.online:
                devices.append(f"{self.network_target} device model:PICO_4")
            return "\n".join(devices)
        if args == ("-d", "get-serialno"):
            if self.usb_count > 1:
                raise subprocess.CalledProcessError(1, args)
            return "usb-device0"
        if args[0] == "mdns":
            return getattr(self, "services", "")
        if args[0] == "connect":
            if getattr(self, "refused", False):
                return "Connection refused"
            self.online = True
            return "connected"
        if args[0] == "disconnect":
            self.online = False
            return "disconnected"
        if args[2:] == ("shell", "settings", "get", "global", "adb_wifi_enabled"):
            return getattr(self, "wifi_setting", "0")
        if args[2:] == ("shell", "settings", "get", "global", "adb_enabled"):
            return self.adb_enabled
        if args[2:] == ("shell", "settings", "put", "global", "adb_wifi_enabled", "1"):
            self.wifi_setting = getattr(self, "wifi_after_request", "0")
            return getattr(self, "wifi_write_reply", "")
        if args[2:] == ("shell", "settings", "put", "global", "adb_wifi_enabled", "0"):
            self.wifi_setting = "0"
            return ""
        if args[2] == "install":
            return "Success"
        if args[2] == "tcpip":
            self.tcp_port = args[3]
            return "restarting"
        if args[2] == "usb":
            self.tcp_port = "-1"
            self.online = False
            return "restarting"
        command = args[3:]
        props = {"ro.serialno": self.remote_serial if args[1] == self.network_target else self.serial,
                 "ro.product.model": self.model, "ro.product.manufacturer": self.manufacturer,
                 "ro.product.brand": self.manufacturer, "ro.adb.secure": "1",
                 "service.adb.tcp.port": self.tcp_port, "ro.build.version.sdk": getattr(self, "sdk", "29"),
                 "ro.build.display.id": getattr(self, "display_id", "6.3.3"), "ro.build.version.release": getattr(self, "android_release", "16"),
                 "service.adb.tls.port": getattr(self, "tls_port", "")}
        if args[1] == "usb-device1":
            props["ro.serialno"] = getattr(self, "second_serial", self.serial)
        if command == (wireless.IDENTITY_COMMAND,):
            return "\n".join(props[part.split()[1]] if part.startswith("getprop ") else part.split()[1]
                             for part in command[0].split("; "))
        if command == (wireless.SPACE_PRO_IDENTITY_COMMAND,):
            return "\n".join(("BEGIN", self.model, self.manufacturer, self.manufacturer, "1", "END"))
        if command == ("cmd", "adb", "is-wifi-supported"):
            return self.wifi_supported
        if command[:3] == ("cmd", "deviceidle", "whitelist"):
            return "Added: " + wireless.COMPANION_PACKAGE
        if command == ("cmd", "wifi", "status"):
            return 'Wifi is connected to "OfficeWiFi"\nBSSID: aa:bb:cc:dd:ee:01'
        if command == ("cmd", "wifi", "start-scan"):
            return ""
        if command == ("cmd", "wifi", "list-scan-results"):
            return "aa:bb:cc:dd:ee:01 5180 -48 0.1 OfficeWiFi [WPA2-PSK-CCMP][ESS]"
        if command[:3] == ("service", "call", "adb"):
            return "Result: Parcel(00000000 00000000 '........')"
        if command[:2] == ("am", "broadcast"):
            return "Broadcast completed: result=1"
        if command[:2] == ("pm", "grant"):
            return ""
        if command[:2] == ("dumpsys", "package"):
            return "android.permission.WRITE_SECURE_SETTINGS: granted=true"
        if command[:1] == ("getprop",):
            return props[command[1]]
        if command[:2] == ("am", "start"):
            return "Status: ok"
        if command == ("pm", "list", "packages", wireless.COMPANION_PACKAGE):
            return ""
        if command == ("ip", "-4", "-o", "addr", "show", "wlan0"):
            if not self.wlan_available:
                raise subprocess.CalledProcessError(1, args)
            return f"2: wlan0 inet {self.live_ip}/24"
        raise AssertionError(f"Unexpected adb command: {args}")

    def save(self, records, token, ip, model):
        records.pop(token, None)
        records[token] = [ip, model]
        self.records = records.copy()

    def run_mode(self, mode, ip=None, windows=False, *, live_assistant=False):
        routes = {}
        if self.alternate_devices:
            routes[16227] = [[ENDPOINT, "device"]] if self.online else []
            routes[self.usb_port] = [[serial, "device"] + (["usb:1"] if self.usb_marker else [])
                                     for serial in self.alternate_devices]
        def package_probe(server, device, command, timeout):
            serial = self.remote_serial if ":" in device else self.serial
            if "command -v pidof" in command:
                output = f"{serial}\nRUNNING\n" if "getprop ro.serialno" in command else "RUNNING\n"
                return subprocess.CompletedProcess([], 0, output.encode())
            self.assertIn("getprop ro.serialno", command)
            self.assertIn("dumpsys package", command)
            return subprocess.CompletedProcess([], 0, f"{serial}\nversionName=0.98.1\n".encode())

        with patch.object(wireless, "companion_command", side_effect=package_probe), \
             patch.object(wireless, "windows", windows), \
             patch.object(wireless, "connection_mode", return_value=self.preferred), \
             patch.object(wireless, "read_records", side_effect=lambda: self.records.copy()), \
             patch.object(wireless, "save", side_effect=self.save), \
             patch.object(wireless, "adb", side_effect=self.adb), \
             patch.object(wireless, "local_servers", return_value=list(routes)), patch.object(wireless, "server_devices", side_effect=routes.get), \
             patch.object(wireless.time, "sleep"), \
             patch.object(wireless.cache.__class__, "exists", return_value=False):
            return wireless.run(mode, ip, authenticated_peer=wireless.paired_peer() if live_assistant else None)

    def test_version_probe_on_verified_usb_and_wifi(self):
        for usb in (False, True):
            self.usb, self.online = usb, not usb
            self.enrolled()
            result = self.run_mode("status", windows=True)
            self.assertEqual(result["companionVersion"], "0.98.1")
            self.assertIs(result["companionRunning"], True)

    def enrolled(self):
        self.records[TOKEN] = [IP, "PICO 4"]

    def test_saved_pair_reconnects_without_live_confirmation_after_usb_session_ends(self):
        self.auto_workspace()
        self.enrolled()
        wireless.save_auto(TOKEN, enabled=True, tls_endpoint=ENDPOINT)
        self.services = "adb-test-serial _adb._tcp " + ENDPOINT
        status = self.run_mode("status")
        self.assertTrue(any(cmd[0] == "connect" for cmd in self.commands))
        self.assertTrue(status["online"] and status["autoActive"])
        self.assertTrue(status["autoEnabled"] and not status["autoPending"])
        self.assertTrue(wireless.auto_state(TOKEN)["enabled"])

    def test_auto_route_requires_headset_confirmation_before_success(self):
        self.auto_workspace()
        self.enrolled()
        wireless.save_auto(TOKEN, enabled=True, tls_endpoint=ENDPOINT)
        trace = []
        with patch.object(wireless.events, "_listener", trace.append), patch.object(wireless, "pairing_status", return_value=3), patch.object(wireless, "disconnect_revoked_wifi"):
            status = self.run_mode("status", live_assistant=True)
        self.assertTrue(status["wifiPairingRevoked"])
        self.assertFalse(status["online"] or status["autoEnabled"])
        self.assertFalse({"WIFI_AUTO_VERIFIED", "WIFI_VERIFIED"} & {row["code"] for row in trace})
        self.assertFalse(wireless.auto_state(TOKEN)["enabled"])

    def test_unpaired_local_records_cannot_enable_or_use_wireless(self):
        self.auto_workspace()
        self.enrolled()
        wireless.save_auto(TOKEN, enabled=True)
        with patch.object(wireless, "paired_peer", return_value=None), patch.object(wireless, "auto_route") as route:
            self.assertFalse(self.run_mode("status")["online"])
            route.assert_not_called()
            for mode in ("connect", "target"):
                with self.assertRaises(RuntimeError):
                    self.run_mode(mode)
            self.online = True
            self.assertEqual(self.run_mode("status")["hint"], wireless.MISSING_PAIRING)
            self.usb = True
            for mode in ("auto-on", "on"):
                with self.assertRaisesRegex(RuntimeError, "先通过 USB"):
                    self.run_mode(mode, TOKEN if mode == "auto-on" else None)
            self.assertEqual(self.run_mode("target")[3], "usb-device0")

    def test_headset_revocation_blocks_saved_transport_status_targets_and_manual_reconnect(self):
        self.auto_workspace()
        self.enrolled()
        self.online = True
        wireless.save_auto(TOKEN, enabled=True, tls_endpoint=ENDPOINT)
        peer = {"headsetToken": TOKEN, "token": "b" * 64}
        with patch.object(wireless, "paired_peer", return_value=peer), \
             patch.object(wireless, "pairing_status", return_value=3) as status, \
             patch.object(wireless, "disconnect_revoked_wifi") as disconnect:
            found = self.run_mode("status")
            self.assertTrue(found["wifiPairingRevoked"])
            self.assertFalse(found["online"] or found["autoEnabled"] or found["enrolled"])
            self.assertEqual(found["endpoint"], "")
            self.assertEqual(found["hint"], wireless.REVOKED_PAIRING)
            self.assertTrue(wireless.pairing_revoked(TOKEN))
            disconnect.assert_called_once()
            for mode in ("target", "connect"):
                with self.assertRaisesRegex(RuntimeError, "已撤销本机配对"):
                    self.run_mode(mode)
            status.assert_called_once()

    def test_wireless_probe_logs_only_fixed_diagnostics(self):
        self.auto_workspace()
        self.enrolled()
        self.online = True
        with patch.object(wireless, "verify_auto_peer", return_value=""):
            failures = []
            self.assertEqual(REAL_PAIRING_STATUS(TOKEN, None, ENDPOINT, wireless.paired_peer(),
                                                 failures=failures), 0)
            self.assertEqual(failures, ["IDENTITY"])
        for reason, state, receipt in (("COMPANION", "unknown", (1, "revision")),
                                       ("RECEIPT", "ready", (0, "")),
                                       ("REVISION", "ready", (1, "")),
                                       ("RECEIPT", "ready", RuntimeError("private-data"))):
            wireless.save_auto(TOKEN, enabled=True, tls_endpoint=ENDPOINT)
            trace = []
            with self.subTest(reason=reason), patch.object(wireless.events, "_listener", trace.append), \
                 patch.object(wireless, "pairing_status", REAL_PAIRING_STATUS), \
                 patch.object(wireless, "certificate_pin", return_value="c" * 64), \
                 patch.object(wireless, "companion_state", return_value=state), \
                 patch.object(wireless, "pairing_receipt", side_effect=[receipt, receipt]):
                status = self.run_mode("status", live_assistant=True)
                code = "WIFI_PAIRING_" + reason
                self.assertEqual(status["connectionLog"][1]["code"], code)
                self.assertEqual(trace[-1]["code"], code)
                with patch.object(wireless, "run", side_effect=wireless.PairingProbeError(reason)):
                    with self.assertRaises(wireless.PairingProbeError):
                        wireless.run_logged("connect")
                self.assertEqual(trace[-1]["code"], code)
                for private in ("private-data", TOKEN, ENDPOINT, "b" * 64, "c" * 64):
                    self.assertNotIn(private, json.dumps(trace))

    def test_bound_wifi_retries_once_and_honors_revocation_after_usb_removal(self):
        self.auto_workspace()
        self.enrolled()
        self.online = True
        wireless.save_auto(TOKEN, enabled=True, tls_endpoint=ENDPOINT)
        with patch.object(wireless, "pairing_status", side_effect=[0, 1, 0, 2]) as probe, \
             patch.object(wireless, "disconnect_revoked_wifi") as disconnect:
            recovered = self.run_mode("status")
            self.assertTrue(recovered["online"] and recovered["pairingVerified"])
            self.assertFalse(recovered["wifiVerificationPending"])
            revoked = self.run_mode("status")
            self.assertTrue(revoked["wifiPairingRevoked"])
            self.assertFalse(revoked["online"] or revoked["autoEnabled"] or revoked["wifiVerificationPending"])
            disconnect.assert_called_once()
            self.assertEqual(probe.call_count, 4)

    def test_unknown_pairing_withholds_wireless_access_without_clearing_auto_setting(self):
        self.auto_workspace()
        self.enrolled()
        self.online = True
        wireless.save_auto(TOKEN, enabled=True, tls_endpoint=ENDPOINT)
        peer = {"headsetToken": TOKEN, "token": "b" * 64}
        with patch.object(wireless, "paired_peer", return_value=peer), \
             patch.object(wireless, "pairing_status", return_value=0):
            found = self.run_mode("status")
            self.assertFalse(found["online"] or found["wifiPairingRevoked"])
            self.assertTrue(found["autoEnabled"])
            self.assertEqual(found["hint"], wireless.UNVERIFIED_PAIRING)
            self.assertTrue(found["wifiVerificationPending"])
            self.assertEqual(found["connectionLog"][1]["code"], "WIFI_PAIRING_NOT_VERIFIED")
            self.assertEqual(found["connectionLog"][-1]["state"], "failed")
            self.assertFalse(wireless.pairing_revoked(TOKEN))
            with self.assertRaisesRegex(RuntimeError, "暂时无法核验"):
                self.run_mode("target")

    def test_wireless_rechecks_after_failed_companion_probe(self):
        self.auto_workspace()
        with patch.object(Path, "is_file", return_value=True), patch.object(
                wireless, "inspect_companion", side_effect=["ready", "unknown", "ready"]) as inspect:
            with patch.object(wireless.time, "time", return_value=100):
                self.assertEqual(wireless.companion_state("usb", None, TOKEN, True), "ready")
            with patch.object(wireless.time, "time", return_value=146):
                self.assertEqual(wireless.companion_state(ENDPOINT, None, TOKEN, True), "unknown")
                self.assertEqual(wireless.companion_state(ENDPOINT, None, TOKEN, True), "ready")
                self.assertEqual(inspect.call_count, 3)

    def auto_workspace(self):
        work = Path(os.environ.get("LINKDESK_TEST_WORK", ROOT / ".codex" / "work" / "test-wireless"))
        work.mkdir(parents=True, exist_ok=True)
        temporary = tempfile.TemporaryDirectory(dir=work)
        self.addCleanup(temporary.cleanup)
        folder_patch = patch.object(wireless, "folder", Path(temporary.name))
        folder_patch.start()
        self.addCleanup(folder_patch.stop)

    def test_pico4_ultra_and_space_pro_share_universal_companion(self):
        with patch.object(wireless, "shell", return_value="34"):
            spatial = wireless.supports_wireless_setup("usb", None, "PICO4ULTRA")
        self.assertFalse(spatial)
        self.assertEqual(wireless.companion_apk(spatial).name, "LinkDeskCompanion.apk")
        with patch.object(wireless, "shell", return_value="36"):
            spatial = wireless.supports_wireless_setup("usb", None, "B3110")
        self.assertTrue(spatial)
        self.assertEqual(wireless.companion_apk(spatial).name, "LinkDeskCompanion.apk")

    def test_auto_opt_in_requires_same_usb_identity_and_launches_companion(self):
        self.auto_workspace()
        self.usb = True
        before = self.run_mode("status")
        self.assertTrue(before["autoAvailable"] and before["autoOffer"])
        self.assertEqual(before["autoToken"], TOKEN)
        with self.assertRaisesRegex(RuntimeError, "USB 头显已变化"):
            self.run_mode("auto-on", "0" * 64)
        self.assertFalse(any("install" in command for command in self.commands))
        is_file = Path.is_file
        with patch.object(Path, "is_file", lambda path: path.name == "LinkDeskCompanion.apk" or is_file(path)):
            self.run_mode("auto-on", TOKEN)
        self.assertTrue(any("install" in command and command[-1].endswith("LinkDeskCompanion.apk")
                            for command in self.commands))
        self.assertTrue(any(command[-2:] == ("-n", wireless.COMPANION_PACKAGE + "/.MainActivity") for command in self.commands))
        status = self.run_mode("status")
        self.assertTrue(status["autoEnabled"] and status["autoActive"] and status["enrolled"])
        self.assertFalse(status["autoOffer"])
        self.assertFalse(any("tcpip" in command or command[0] == "connect" for command in self.commands))

    def test_auto_later_persists_per_usb_headset(self):
        self.auto_workspace()
        self.usb = True
        self.run_mode("auto-later", TOKEN)
        self.assertFalse(self.run_mode("status")["autoOffer"])
        self.serial = "other-usb"
        self.assertTrue(self.run_mode("status")["autoOffer"])

    def test_wireless_setup_verifies_permission_without_silent_network_authorization(self):
        with patch.object(wireless, "verify_auto_peer", return_value="B3110"), \
             patch.object(wireless, "peers", return_value=[["usb-device0", "device", "usb:1"]]), \
             patch.object(wireless, "shell", side_effect=[
                 "", "android.permission.WRITE_SECURE_SETTINGS: granted=true", "35",
             ]) as shell:
            wireless.configure_wireless("usb-device0", None, TOKEN)
            self.assertEqual([call.args[1:3] for call in shell.call_args_list],
                             [("pm", "grant"), ("dumpsys", "package"), ("getprop", "ro.build.version.sdk")])

    def test_wireless_setup_rejects_changed_usb_before_grant(self):
        with patch.object(wireless, "verify_auto_peer", return_value=""), \
             patch.object(wireless, "peers", return_value=[["usb-device0", "device", "usb:1"]]), \
             patch.object(wireless, "shell") as shell:
            with self.assertRaisesRegex(RuntimeError, "USB 头显已变化"):
                wireless.configure_wireless("usb-device0", None, TOKEN)
            shell.assert_not_called()

    def test_wireless_setup_fails_when_permission_not_granted(self):
        with patch.object(wireless, "verify_auto_peer", return_value="B3110"), \
             patch.object(wireless, "peers", return_value=[["usb-device0", "device", "usb:1"]]), \
             patch.object(wireless, "shell", side_effect=["", "granted=false"]):
            with self.assertRaisesRegex(RuntimeError, "未授予"):
                wireless.configure_wireless("usb-device0", None, TOKEN)

    def test_companion_state_checks_signer_version_and_activity(self):
        package = "package:" + wireless.COMPANION_PACKAGE
        for version, pin, spatial, expected in (
            (57_002, "trusted", True, "update"),
            (72_001, "trusted", True, "update"),
            (76_000, "trusted", True, "update"),
            (85_000, "trusted", True, "ready"),
            (48_001, "trusted", False, "update"),
            (76_000, "untrusted", True, "unknown"),
            (85_000, "trusted", False, "unknown"),
        ):
            with self.subTest(expected=expected, version=version, spatial=spatial), \
                 patch.object(wireless, "shell", side_effect=[
                     package, "", "LINKDESK_COMPANION " + json.dumps(dict(version=version, certificate=pin, spatial=spatial)), "",
                 ]), patch.object(wireless, "via"), patch.object(Path, "is_file", return_value=True), \
                 patch.object(wireless, "companion_certificate", return_value="trusted"):
                self.assertEqual(wireless.inspect_companion("usb-device0", None, True), expected)

    def test_ensure_companion_only_installs_missing_or_older_trusted_versions(self):
        self.auto_workspace()
        for state in ("ready", "update", "missing", "unknown"):
            with self.subTest(state=state), patch.object(Path, "is_file", return_value=True), \
                 patch.object(wireless, "identity", return_value=(TOKEN, self.model)), \
                 patch.object(wireless, "shell", return_value="1"), \
                 patch.object(wireless, "companion_state", return_value=state), \
                 patch.object(wireless, "via", return_value="Success") as via:
                if state == "unknown":
                    with self.assertRaisesRegex(RuntimeError, "无法核验"):
                        wireless.ensure_companion("usb-device0", None, TOKEN, True)
                else:
                    wireless.ensure_companion("usb-device0", None, TOKEN, True)
                self.assertEqual(via.call_count, int(state in ("update", "missing")))

    def test_headset_event_vocabulary_matches_android(self):
        source = (ROOT / "tools/wireless/companion/src/com/picoforge/linkdesk/companion/HeadsetOperation.java").read_text()
        for name, values in (("Op", wireless.HEADSET_OPS), ("Step", wireless.HEADSET_STEPS)):
            body = source.split("enum " + name + " {")[1].split("}")[0]
            self.assertEqual({item.strip().lower() for item in body.split(",") if item.strip()}, set(values))

    def test_usb_headset_logs_without_wifi_or_pairing_are_private_and_not_reimported(self):
        self.auto_workspace()
        self.usb = True
        self.wlan_available = False
        rows = []
        def line(op, step):
            return f"v=1 id={wireless.uuid.uuid4()} ts=1700000000000 op={op} step={step}"
        first = line("computer_rename", "saved")
        raw = "\n".join((first, first, line("pair_remove", "completed"), line("wireless_manual_enable", "rolled_back"),
                          line("pair", "approved"), line("private", "saved"), line("pair", "sensitive"), first + " secret"))
        original = self.adb
        def adb(*args):
            if args[3:6] == ("pm", "list", "packages"):
                return "package:" + wireless.COMPANION_PACKAGE + " uid:12345"
            if args[3:5] == ("pm", "path"):
                return "package:/data/app/private/base.apk"
            if args[3:4] == ("logcat",):
                self.assertIn("--uid=12345", args)
                self.assertEqual(args[-1], "LinkDeskHeadsetOps:I")
                return raw
            return original(*args)
        with patch.object(self, "adb", side_effect=adb), patch.object(wireless, "paired_peer", return_value=None), \
             patch.object(wireless.events, "_listener", rows.append), patch.object(wireless, "companion_state", return_value="ready") as verify:
            self.assertEqual(self.run_mode("headset-logs", "0"*64), 0)
            verify.assert_not_called()
            self.assertEqual(self.run_mode("headset-logs", TOKEN), 4)
            self.assertTrue(all(wireless.events.valid_record(row) and row["category"] == "头显日志" for row in rows))
            self.assertEqual([row["state"] for row in rows], ["succeeded", "succeeded", "failed", "recorded"])
            self.assertNotIn("secret", str(rows))
            rows.clear()
            self.assertEqual(self.run_mode("headset-logs", TOKEN), 0)
            self.assertFalse(rows)
            verify.return_value = "unknown"
            raw = line("pair", "saved")
            self.assertEqual(self.run_mode("headset-logs", TOKEN), 0)
            self.assertFalse(rows)

    def test_usb_sync_checks_exact_bundled_version_and_preserves_pairing(self):
        self.auto_workspace()
        self.usb = True
        self.wlan_available = False
        with patch.object(wireless, "pairing_revoked", return_value=True), patch.object(
                wireless, "ensure_companion") as sync, self.assertRaises(RuntimeError):
            self.run_mode("repair-companion", TOKEN, windows=True)
        sync.assert_not_called()
        with patch.object(wireless, "pairing_revoked", return_value=False), patch.object(Path, "is_file", return_value=True), patch.object(
                wireless, "companion_metadata", return_value=("trusted", 87000)), patch.object(
                wireless, "inspect_companion") as inspect:
            for state, label in (("ready", "已确认"), ("update", "已同步"), ("newer", "升级电脑客户端"), ("missing", "已补装")):
                self.commands.clear()
                inspect.side_effect = [state, "ready"]
                self.assertIn(label, self.run_mode("repair-companion", TOKEN, windows=True))
                self.assertEqual(inspect.call_args.kwargs["target_version"], 87000)
                installs = [cmd for cmd in self.commands if "install" in cmd]
                self.assertEqual(len(installs), int(state in ("update", "missing")))
                self.assertTrue(all(cmd[2:4] == ("install", "-r") for cmd in installs))
                self.assertFalse(any("uninstall" in cmd or "clear" in cmd or "grant" in cmd
                                     or "start" in cmd for cmd in self.commands))
            self.commands.clear()
            with patch.object(wireless, "paired_peer", return_value=None):
                inspect.side_effect = ["missing"]
                self.assertIn("未安装", self.run_mode("repair-companion", TOKEN))
            with self.assertRaisesRegex(RuntimeError, "USB 头显已变化"):
                self.run_mode("repair-companion", "0" * 64, windows=True)
            self.assertFalse(any("install" in cmd for cmd in self.commands))
            inspect.side_effect = ["update", "update"]
            with self.assertRaisesRegex(RuntimeError, "安装后未能核验"):
                self.run_mode("repair-companion", TOKEN)
            self.commands.clear()
            inspect.side_effect = ["newer"]
            self.assertIn("升级电脑客户端", self.run_mode("repair-companion", TOKEN))
            self.assertFalse(any("install" in cmd or "uninstall" in cmd for cmd in self.commands))

    def test_registered_spatial_headset_waits_for_tls_instead_of_enabling_legacy(self):
        self.auto_workspace()
        self.enrolled()
        self.usb = True
        wireless.save_auto(TOKEN, enabled=True)
        with patch.object(wireless, "supports_wireless_setup", return_value=True):
            with self.assertRaises(wireless.PairedTLSError) as failure:
                self.run_mode("on")
        self.assertEqual(failure.exception.code, "WIFI_SYSTEM_NOT_ENABLED")
        self.assertFalse(any("tcpip" in command for command in self.commands))

    def test_republished_tls_endpoint_after_restart(self):
        self.auto_workspace()
        self.enrolled()
        wireless.save_auto(TOKEN, enabled=True)
        self.network_target = "192.168.1.22:34705"
        self.services = ("adb-test-serial-random _adb-tls-connect._tcp 192.168.1.22:42977\n"
                         "adb-test-serial-random (2) _adb-tls-connect._tcp 192.168.1.22:34705")
        self.assertTrue(self.run_mode("status", live_assistant=True)["online"])
        self.assertIn(("connect", self.network_target), self.commands)

    def test_auto_connection_is_ready_before_unplugging_usb(self):
        self.auto_workspace()
        self.enrolled()
        wireless.save_auto(TOKEN, enabled=True)
        self.usb = True
        self.network_target = IP + ":33763"
        self.services = "adb-test-serial-random _adb-tls-connect._tcp " + self.network_target
        with patch.object(wireless.time, "time", return_value=100):
            self.assertTrue(self.run_mode("status", windows=True)["online"])
        self.usb = False
        self.preferred = "wifi"
        self.services = ""
        self.assertEqual(self.run_mode("target", windows=True)[-1], self.network_target)
        self.online = False
        self.commands.clear()
        with patch.object(wireless.time, "time", return_value=111):
            self.assertTrue(self.run_mode("status", windows=True, live_assistant=True)["online"])
        self.assertIn(("connect", self.network_target), self.commands)

    def test_connected_tls_routes_verify_identity_without_discovery(self):
        named = "adb-test-serial-random._adb-tls-connect._tcp"
        numeric = IP + ":33763"
        routes = {None: [[named, "device"]], 12345: [[numeric, "device"]]}
        with patch.object(wireless, "verify_auto_peer", return_value=self.model) as verify, \
             patch.object(wireless, "auto_services") as services:
            self.assertEqual(wireless.auto_route(TOKEN, routes, True, numeric)[:3],
                             (12345, numeric, numeric))
            self.assertEqual(wireless.auto_route(TOKEN, {None: routes[None]}, True)[:3],
                             (None, named, named))
            self.assertEqual(verify.call_args_list[0].args, (TOKEN, 12345, numeric))
            self.assertEqual(verify.call_args_list[1].args, (TOKEN, None, named))
            services.assert_not_called()

    def test_passive_lookup_does_not_scan_mdns_without_a_network_transport(self):
        with patch.object(wireless, "auto_services") as services:
            self.assertIsNone(wireless.auto_route(TOKEN, {None: [["usb-device0", "device", "usb:1"]]}, False))
            services.assert_not_called()

    def test_target_prefers_authorized_usb_without_wireless_discovery(self):
        self.auto_workspace()
        self.enrolled()
        self.usb = True
        wireless.save_auto(TOKEN, enabled=True)
        with patch.object(wireless, "auto_route") as resolve:
            self.assertEqual(self.run_mode("target", windows=True)[-1], "usb-device0")
            resolve.assert_not_called()

    def test_auto_reconnect_does_not_verify_wireless_when_usb_is_selected(self):
        self.auto_workspace()
        self.preferred = "usb"
        self.usb = True
        self.tls_port = "33763"
        self.network_target = IP + ":33763"
        self.services = "adb-test-serial-random _adb-tls-connect._tcp " + self.network_target
        wireless.save_auto(TOKEN, enabled=False, enrolled=True, prepared=True,
                           tls_endpoint=self.network_target)
        with patch.object(wireless, "supports_wireless_setup", return_value=True), \
             patch.object(wireless, "usb_tls_endpoint", return_value=self.network_target), \
             patch.object(wireless, "install_companion") as install, \
             patch.object(wireless, "configure_wireless") as configure:
            self.assertEqual(self.run_mode("auto-on", TOKEN, windows=True),
                             "自动重连已开启。断线后会自动尝试连接。")
        self.assertEqual(wireless.connection_mode(), "auto")
        self.assertFalse(any(command[0] == "connect" for command in self.commands))
        self.assertEqual(wireless.auto_state(TOKEN)["tlsEndpoint"], self.network_target)
        self.assertTrue(wireless.auto_state(TOKEN)["enabled"])
        install.assert_not_called()
        configure.assert_not_called()

    def test_ordinary_headsets_use_verified_system_wireless_when_advertised(self):
        self.auto_workspace()
        self.enrolled()
        self.usb = True
        self.tls_port = "33763"
        self.network_target = IP + ":" + self.tls_port
        self.wifi_after_request = "1"
        self.wifi_supported = "true"
        for windows in (True, False):
            for model in ("PICO 4", "PICO 4 Ultra", "PICO Neo3", "PICO 4 Pro",
                          "Quest 2", "Quest 3", "Quest 3S", "Quest Pro"):
                with self.subTest(windows=windows, model=model):
                    self.manufacturer = "Oculus" if model.startswith("Quest") else "Pico"
                    self.model = model
                    self.sdk = "32"
                    self.online = False
                    self.wifi_setting = "0"
                    self.commands.clear()
                    self.assertIn("可以拔下 USB 线", self.run_mode("on", windows=windows))
                    self.assertIn(("connect", self.network_target), self.commands)
                    self.assertEqual(sum("put" in cmd for cmd in self.commands), 1)
                    self.assertFalse(any("grant" in cmd or "tcpip" in cmd for cmd in self.commands))

    def test_auto_reconnect_only_persists_preference_without_granting_or_connecting(self):
        self.auto_workspace()
        self.enrolled()
        self.usb = True
        self.sdk = "30"
        self.model = "PICO 4"
        self.tls_port = "33763"
        self.network_target = IP + ":" + self.tls_port
        self.wifi_supported = "true"
        self.wifi_after_request = "1"
        wireless.save_auto(TOKEN, enabled=False, enrolled=True, prepared=True,
                           tls_endpoint=self.network_target)
        with patch.object(wireless, "ensure_companion") as ensure, \
             patch.object(wireless, "configure_wireless") as grant, \
             patch.object(wireless, "start_companion") as launch, \
             patch.object(wireless, "usb_tls_endpoint", return_value=self.network_target):
            self.assertEqual(self.run_mode("auto-on", TOKEN, windows=True),
                             "自动重连已开启。断线后会自动尝试连接。")
            ensure.assert_not_called()
            grant.assert_not_called()
            launch.assert_not_called()
        self.assertFalse(any(command[0] in ("connect", "tcpip") for command in self.commands))
        self.assertFalse(any("put" in command or "grant" in command for command in self.commands))
        self.assertTrue(wireless.auto_state(TOKEN)["enabled"])

    def test_ordinary_unknown_capability_or_denial_never_switches_to_tcpip(self):
        self.auto_workspace()
        self.enrolled()
        self.usb = True
        self.sdk = "34"
        self.model = "PICO 4"
        for self.wifi_supported, code in (("invalid", "WIFI_CAPABILITY_UNKNOWN"),
                                           ("true", "WIFI_SYSTEM_NOT_ENABLED")):
            with self.assertRaises(wireless.PairedTLSError) as failure:
                self.run_mode("on", windows=True)
            self.assertEqual(failure.exception.code, code)
            self.assertFalse(any("tcpip" in cmd or "connect" in cmd for cmd in self.commands))

    def test_unreadable_sdk_blocks_wireless_requests_without_legacy_fallback(self):
        self.auto_workspace()
        self.enrolled()
        self.usb = True
        for self.sdk in ("", "unknown", "0"):
            for self.model in ("PICO 4", "B3110"):
                for mode in ("on", "auto-on"):
                    with self.subTest(model=self.model, mode=mode, sdk=self.sdk):
                        with self.assertRaises(wireless.PairedTLSError) as failure:
                            self.run_mode(mode, TOKEN if mode == "auto-on" else None, windows=True)
                        self.assertEqual(failure.exception.code, "WIFI_CAPABILITY_UNKNOWN")
                        self.assertFalse(any("tcpip" in cmd or "put" in cmd or "grant" in cmd
                                             or "connect" in cmd for cmd in self.commands))

    def test_ordinary_explicitly_unsupported_keeps_existing_usb_path(self):
        self.auto_workspace()
        self.enrolled()
        self.usb = True
        self.sdk = "34"
        self.wifi_supported = "false"
        self.model = "PICO 4"
        self.run_mode("on", windows=True)
        self.assertTrue(any("tcpip" in cmd for cmd in self.commands))
        self.assertFalse(any("put" in cmd for cmd in self.commands))

    def test_space_pro_once_grants_approves_and_keeps_automatic_off(self):
        self.auto_workspace()
        self.enrolled()
        self.usb = True
        self.model = "B3110"
        self.sdk = "36"
        self.wifi_setting = "0"
        self.wifi_after_request = "1"
        self.tls_port = "33763"
        self.network_target = IP + ":" + self.tls_port
        with patch.object(wireless, "supports_wireless_setup", return_value=True), \
             patch.object(wireless, "usb_tls_endpoint", side_effect=["", "", self.network_target]), \
             patch.object(wireless, "start_companion") as launch:
            self.assertIn("可以拔下 USB 线", self.run_mode("on", windows=True))
            launch.assert_not_called()
        self.assertEqual(sum(cmd[-5:] == ("settings", "put", "global", "adb_wifi_enabled", "1")
                             for cmd in self.commands), 1)
        self.assertTrue(any("grant" in cmd for cmd in self.commands))
        self.assertTrue(any(cmd[3:6] == ("service", "call", "adb") for cmd in self.commands))
        self.assertTrue(any(any("WIRELESS_ARM" in str(part) for part in cmd) for cmd in self.commands))
        self.assertFalse(any("tcpip" in cmd for cmd in self.commands))
        self.assertFalse(wireless.auto_state(TOKEN).get("enabled"))

    def test_space_pro_denied_request_does_not_connect(self):
        self.auto_workspace()
        self.enrolled()
        self.usb = True
        self.model = "B3110"
        self.sdk = "36"
        self.wifi_setting = "0"
        self.wifi_write_reply = "Permission denial"
        with patch.object(wireless, "supports_wireless_setup", return_value=True):
            with self.assertRaises(wireless.PairedTLSError) as failure:
                self.run_mode("on", windows=True)
        self.assertEqual(failure.exception.code, "WIFI_SYSTEM_REQUEST_DENIED")
        self.assertFalse(any("connect" in cmd or "tcpip" in cmd for cmd in self.commands))
        self.assertTrue(any("grant" in cmd for cmd in self.commands))
        self.assertTrue(any(any("WIRELESS_ARM" in str(part) for part in cmd) for cmd in self.commands))

    def test_space_pro_auto_reconnect_does_not_rewrite_system_wireless_settings(self):
        self.auto_workspace()
        self.usb = True
        self.model = "B3110"
        self.sdk = "36"
        self.wifi_setting = "0"
        self.wifi_after_request = "1"
        self.tls_port = "33763"
        self.network_target = IP + ":" + self.tls_port
        wireless.save_auto(TOKEN, enabled=False, enrolled=True, prepared=True,
                           tls_endpoint=self.network_target)
        with patch.object(wireless, "ensure_companion", return_value="ready"), \
             patch.object(wireless, "usb_tls_endpoint", return_value=self.network_target), \
             patch.object(wireless, "start_companion") as launch, \
             patch.object(wireless, "configure_wireless") as grant:
            self.assertEqual(self.run_mode("auto-on", TOKEN, windows=True),
                             "自动重连已开启。断线后会自动尝试连接。")
            launch.assert_not_called()
            grant.assert_not_called()
        self.assertFalse(any("grant" in cmd for cmd in self.commands))
        self.assertFalse(any("deviceidle" in cmd for cmd in self.commands))
        self.assertFalse(any(cmd[3:6] == ("service", "call", "adb") for cmd in self.commands))
        self.assertFalse(any(any("WIRELESS_ARM" in str(part) for part in cmd)
                             for cmd in self.commands))
        self.assertFalse(any(cmd[-5:] == ("settings", "put", "global", "adb_wifi_enabled", "1")
                             for cmd in self.commands))
        self.assertFalse(any(cmd[0] in ("connect", "tcpip") for cmd in self.commands))
        self.assertTrue(wireless.auto_state(TOKEN)["enabled"])

    def test_manual_space_pro_connection_uses_verified_usb_endpoint_without_mdns(self):
        self.auto_workspace()
        self.enrolled()
        self.usb = True
        self.model = "B3110"
        self.wifi_setting = "1"
        self.tls_port = "33763"
        self.network_target = IP + ":" + self.tls_port
        wireless.save_auto(TOKEN, enabled=True, tls_endpoint=IP + ":33762")
        with patch.object(wireless, "supports_wireless_setup", return_value=True):
            self.assertIn("可以拔下 USB 线", self.run_mode("on", windows=True))
        self.assertEqual([cmd for cmd in self.commands if cmd[0] == "connect"],
                         [("connect", self.network_target)])
        self.assertEqual(wireless.auto_state(TOKEN)["tlsEndpoint"], self.network_target)

    def test_enable_mode_confirms_service_without_connecting_the_computer(self):
        self.auto_workspace()
        self.enrolled()
        self.usb = True
        self.model = "B3110"
        self.sdk = "36"
        self.wifi_setting = "1"
        self.tls_port = "33763"
        self.network_target = IP + ":" + self.tls_port
        with patch.object(wireless, "supports_wireless_setup", return_value=True):
            result = self.run_mode("enable", windows=True)
        self.assertEqual(result, "无线调试已开启，可以点击连接。")
        self.assertFalse(self.online)
        self.assertFalse(any(command[0] == "connect" for command in self.commands))
        self.assertEqual(wireless.auto_state(TOKEN)["tlsEndpoint"], self.network_target)

    def test_auto_reconnect_does_not_inspect_or_enable_system_wireless(self):
        self.auto_workspace()
        self.usb = True
        self.wifi_setting = "0"
        wireless.save_auto(TOKEN, enabled=False, enrolled=True, prepared=True,
                           tls_endpoint=ENDPOINT)
        with patch.object(wireless, "supports_wireless_setup", return_value=True), \
             patch.object(wireless, "usb_tls_endpoint", return_value=ENDPOINT), \
             patch.object(wireless, "install_companion") as install:
            self.assertEqual(self.run_mode("auto-on", TOKEN, windows=True),
                             "自动重连已开启。断线后会自动尝试连接。")
        self.assertTrue(wireless.auto_state(TOKEN).get("enabled"))
        self.assertEqual(self.wifi_setting, "0")
        self.assertFalse(any(command[0] == "connect" for command in self.commands))
        self.assertFalse(any("put" in command for command in self.commands))
        install.assert_not_called()

    def test_auto_reconnect_stays_enabled_without_waiting_for_wireless_service(self):
        self.auto_workspace()
        self.usb = True
        self.wifi_setting = "1"
        wireless.save_auto(TOKEN, enabled=False, enrolled=True, prepared=True,
                           tls_endpoint=ENDPOINT)
        with patch.object(wireless, "supports_wireless_setup", return_value=True), \
             patch.object(wireless, "usb_tls_endpoint", side_effect=RuntimeError("pending")), \
             patch.object(wireless, "install_companion") as install:
            self.assertEqual(self.run_mode("auto-on", TOKEN, windows=True),
                             "自动重连已开启。断线后会自动尝试连接。")
        self.assertTrue(wireless.auto_state(TOKEN)["enabled"])
        self.assertFalse(any(command[0] == "connect" for command in self.commands))
        install.assert_not_called()

    def test_running_space_pro_tls_transport_requires_same_headset(self):
        self.auto_workspace()
        self.enrolled()
        self.usb = True
        self.model = "B3110"
        self.wifi_setting = "1"
        self.tls_port = "33763"
        self.network_target = IP + ":" + self.tls_port
        self.remote_serial = "different-headset"
        with patch.object(wireless, "supports_wireless_setup", return_value=True):
            with self.assertRaises(wireless.PairedTLSError) as failure:
                self.run_mode("on", windows=True)
        self.assertEqual(failure.exception.code, "WIFI_TLS_IDENTITY_MISMATCH")
        self.assertNotIn("tlsEndpoint", wireless.auto_state(TOKEN))
        self.assertIn(("disconnect", self.network_target), self.commands)

    def test_explicit_wireless_failure_writes_specific_terminal_record(self):
        error = wireless.PairedTLSError("WIFI_SYSTEM_NOT_ENABLED", "头显系统无线调试尚未开启。", "请检查系统设置。")
        with patch.object(wireless, "run", side_effect=error), \
             patch.object(wireless.events, "deliver") as deliver:
            with self.assertRaises(wireless.PairedTLSError):
                wireless.run_logged("auto-on", TOKEN)
        records = [call.args[0] for call in deliver.call_args_list]
        self.assertEqual([record["code"] for record in records], ["TASK_STARTED", "WIFI_SYSTEM_NOT_ENABLED"])
        self.assertEqual(records[-1]["state"], "failed")
        self.assertTrue(records[-1]["terminal"])

    def test_status_reports_system_setting_independently_of_computer_automatic_setting(self):
        self.auto_workspace()
        self.enrolled()
        self.usb = True
        self.wifi_setting = "1"
        state = self.run_mode("status", windows=True)
        self.assertIs(state["headsetWifiEnabled"], True)
        self.assertFalse(state["autoEnabled"])
        self.wifi_setting = "null"
        self.assertIsNone(self.run_mode("status", windows=True)["headsetWifiEnabled"])

    def test_automatic_status_recovers_via_verified_usb_when_mdns_has_no_service(self):
        self.auto_workspace()
        self.enrolled()
        self.usb = True
        self.model = "B3110"
        self.wifi_setting = "1"
        self.tls_port = "33763"
        self.network_target = IP + ":" + self.tls_port
        wireless.save_auto(TOKEN, enabled=True)
        with patch.object(wireless, "supports_wireless_setup", return_value=True):
            state = self.run_mode("status", windows=True)
        self.assertTrue(state["online"])
        self.assertEqual(wireless.auto_state(TOKEN)["tlsEndpoint"], self.network_target)

    def test_manual_reconnect_resolves_tls_port_even_after_auto_is_stopped(self):
        self.auto_workspace()
        self.enrolled()
        wireless.save_auto(TOKEN, enabled=False, enrolled=True, paused=True)
        self.network_target = IP + ":33763"
        self.services = "adb-test-serial-random _adb-tls-connect._tcp " + self.network_target
        self.run_mode("connect", windows=True)
        self.assertIn(("connect", self.network_target), self.commands)
        self.assertNotIn(("connect", ENDPOINT), self.commands)
        status = self.run_mode("status", windows=True)
        self.assertTrue(status["online"])
        self.assertFalse(status["autoEnabled"])

    def test_unknown_process_uses_current_usb_receipt_but_not_sleeping_exception(self):
        self.auto_workspace()
        self.usb = True
        self.model = "B3110"
        with patch.object(wireless, "companion_running", return_value=None):
            self.assertIs(self.run_mode("status", windows=True)["companionRunning"], True)
            def missing(*args, failures):
                failures.append("RECEIPT")
                return 0
            with patch.object(wireless, "pairing_status", side_effect=missing), patch.object(
                    wireless, "companion_sleeping", return_value=True):
                self.assertIsNone(self.run_mode("status", windows=True)["companionRunning"])

    def test_unregistered_usb_does_not_guess_port_or_accept_missing_wifi_proof(self):
        self.auto_workspace()
        self.usb = True
        self.model = "B3110"
        self.wifi_setting = "1"
        with patch.object(wireless, "companion_tls_port", return_value=""):
            with self.assertRaisesRegex(RuntimeError, "加密调试端口"):
                self.run_mode("connect", windows=True)
        self.assertNotIn(("connect", ENDPOINT), self.commands)
        self.tls_port = "33763"
        self.network_target = IP + ":" + self.tls_port
        with patch.object(wireless, "pairing_status", side_effect=[1, 0, 0]):
            with self.assertRaises(RuntimeError):
                self.run_mode("connect", windows=True)
        self.assertIn(("connect", self.network_target), self.commands)
        self.assertFalse(self.records)

    def test_usb_pair_recovers_missing_registration_only_after_tls_verification(self):
        self.auto_workspace()
        self.usb = True
        self.model = "B3110"
        self.wifi_setting = "1"
        self.tls_port = "33763"
        self.network_target = IP + ":" + self.tls_port
        self.assertFalse(self.records)
        with patch.object(wireless, "pairing_status", return_value=0):
            with self.assertRaises(RuntimeError):
                self.run_mode("connect", windows=True)
        self.assertFalse(self.records)
        self.assertNotIn(("connect", self.network_target), self.commands)
        self.assertIn("可以拔下 USB 线", self.run_mode("connect", windows=True))
        self.assertIn(TOKEN, self.records)
        self.assertNotIn(("connect", ENDPOINT), self.commands)
        self.assertFalse(wireless.auto_state(TOKEN)["enabled"])
        self.usb = False
        self.assertTrue(self.run_mode("status", windows=True)["online"])

    def test_usb_pair_can_read_assistant_port_before_registration(self):
        self.auto_workspace()
        self.usb = True
        self.model = "B3110"
        self.wifi_setting = "1"
        self.network_target = IP + ":33763"
        with patch.object(wireless, "companion_tls_port", return_value="33763"):
            status = self.run_mode("status", windows=True)
            self.assertEqual(status["endpoint"], self.network_target)
            self.assertTrue(status["headsetWirelessReady"])
            self.assertFalse(self.records)
            self.run_mode("connect", windows=True)
        self.assertIn(("connect", self.network_target), self.commands)

    def test_manual_connect_persists_tls_route_and_survives_usb_removal_without_prior_enrollment(self):
        self.auto_workspace()
        self.enrolled()
        wireless.save_auto(TOKEN, enabled=False, enrolled=False, paused=True, prepared=True)
        self.usb = True
        self.model = "B3110"
        self.wifi_setting = "1"
        self.tls_port = "33763"
        self.network_target = IP + ":" + self.tls_port
        with patch.object(wireless, "supports_wireless_setup", return_value=True):
            self.assertIn("可以拔下 USB 线", self.run_mode("connect", windows=True))
        state = wireless.auto_state(TOKEN)
        self.assertTrue(state["enrolled"] and state["prepared"])
        self.assertFalse(state["paused"])
        self.assertFalse(state["enabled"])
        self.assertEqual(state["tlsEndpoint"], self.network_target)
        status = self.run_mode("status", windows=True)
        self.assertTrue(status["online"])
        self.assertEqual(status["flow"]["steps"][3]["label"], "已连接")
        self.usb = False
        status = self.run_mode("status", windows=True)
        self.assertTrue(status["online"])
        self.assertFalse(status["usb"])
        self.assertTrue(status["headsetWirelessReady"])
        self.assertEqual(status["flow"]["steps"][2]["label"], "已开启")

    def test_named_mdns_manual_connect_persists_numeric_tls_endpoint(self):
        self.auto_workspace()
        self.enrolled()
        self.usb = True
        self.model = "B3110"
        self.wifi_setting = "1"
        self.tls_port = "33763"
        named = "adb-test-serial-random._adb-tls-connect._tcp"
        numeric = IP + ":33763"
        self.network_target = named
        self.online = True
        self.services = ""
        wireless.save_auto(TOKEN, enabled=True, enrolled=True, paused=False, prepared=True)
        with patch.object(wireless, "supports_wireless_setup", return_value=True):
            self.assertIn("可以拔下 USB 线", self.run_mode("connect", windows=True))
        self.assertEqual(wireless.auto_state(TOKEN)["tlsEndpoint"], numeric)
        self.assertNotIn(("connect", numeric), self.commands)

        self.usb = False
        self.online = False
        self.services = "adb-test-serial-random _adb-tls-connect._tcp " + numeric
        status = self.run_mode("status", windows=True, live_assistant=True)
        self.assertTrue(status["online"])
        self.assertEqual(status["flow"]["steps"][3]["label"], "已连接")
        self.assertEqual(wireless.auto_state(TOKEN)["tlsEndpoint"], numeric)

    def test_status_reads_usb_debugging_setting_from_authorized_headset(self):
        self.auto_workspace()
        self.usb = True
        for value, expected in (("1", True), ("0", False), ("", None)):
            with self.subTest(value=value):
                self.adb_enabled = value
                self.assertEqual(self.run_mode("status")["usbDebuggingEnabled"], expected)
                if expected is None:
                    status = self.run_mode("status")
                    self.assertEqual(status["flow"]["steps"][0]["usbDebuggingStatus"],
                                     "USB 调试状态未知")

    def test_auto_connect_uses_dynamic_tls_and_stops_after_disconnect(self):
        self.auto_workspace()
        self.enrolled()
        wireless.save_auto(TOKEN, enabled=True)
        self.network_target = "adb-test-serial-random._adb-tls-connect._tcp"
        self.services = ("adb-foreign-random _adb-tls-connect._tcp 192.168.1.20:33763\n"
                         "adb-test-serial-random _adb-tls-pairing._tcp 192.168.1.21:33763\n"
                         "adb-test-serial-random _adb-tls-connect._tcp 192.168.1.22:33763")
        self.assertTrue(self.run_mode("status", live_assistant=True)["online"])
        self.assertIn(("connect", "192.168.1.22:33763"), self.commands)
        self.assertEqual(self.run_mode("target")[-1], self.network_target)
        self.run_mode("auto-off")
        self.assertFalse(self.run_mode("status", live_assistant=True)["autoActive"])
        self.assertEqual(self.run_mode("target")[-1], self.network_target)
        self.run_mode("disconnect")
        self.assertIn(("disconnect", self.network_target), self.commands)
        self.commands.clear()
        self.assertFalse(self.run_mode("status", live_assistant=True)["autoActive"])
        self.assertFalse(any(cmd[0] == "connect" for cmd in self.commands))

    def test_auto_rejects_unmatched_then_throttles_failed_attempt(self):
        self.auto_workspace()
        self.enrolled()
        wireless.save_auto(TOKEN, enabled=True)
        self.remote_serial = "impostor"
        self.services = "adb-test-serial _adb._tcp " + ENDPOINT
        with patch.object(wireless.time, "time", return_value=100):
            self.assertFalse(self.run_mode("status", live_assistant=True)["online"])
            self.assertIn(("disconnect", ENDPOINT), self.commands)
            self.commands.clear()
            self.assertFalse(self.run_mode("status", live_assistant=True)["online"])
            self.assertFalse(any(cmd[0] == "connect" for cmd in self.commands))
        self.run_mode("auto-off")
        self.assertFalse(self.run_mode("status", live_assistant=True)["autoEnabled"])

    def test_reboot_refusal_preserves_pairing_and_recovers_with_usb(self):
        self.enrolled()
        self.refused = True
        with self.assertRaisesRegex(RuntimeError, "头显无线调试服务未就绪.*已开启"):
            self.run_mode("connect")
        self.assertIn(TOKEN, self.records)
        self.refused = False
        self.usb = True
        self.run_mode("on")
        self.assertTrue(self.run_mode("status")["online"])

    def test_rediscover_changed_address(self):
        self.records[TOKEN] = ["192.168.1.22", self.model]
        self.services = "adb-test-serial (2) _adb._tcp " + ENDPOINT
        self.run_mode("connect")
        self.assertEqual(self.records[TOKEN][0], IP)
        self.records[TOKEN][0] = "192.168.1.32"
        self.assertTrue(self.run_mode("status")["online"])
        self.assertEqual(self.records[TOKEN][0], IP)

    def test_quest_usb_target_without_wireless(self):
        self.manufacturer, self.model, self.usb = "Oculus", "Quest 3", True
        self.assertEqual(self.run_mode("status")["vendor"], "quest")
        self.assertEqual(self.run_mode("target"), (TOKEN, self.model, None, "usb-device0"))

    def test_preference_persists_without_accessing_adb(self):
        work = Path(os.environ.get("LINKDESK_TEST_WORK", ROOT / ".codex" / "work" / "test-wireless"))
        work.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=work) as temporary, \
             patch.object(wireless, "folder", Path(temporary)), \
             patch.object(wireless, "local_servers") as servers, \
             patch.object(wireless, "adb") as adb:
            self.assertEqual(wireless.connection_mode(), "auto")
            wireless.run("prefer-usb")
            self.assertEqual(wireless.connection_mode(), "usb")
            wireless.run("prefer-wifi")
            self.assertEqual(wireless.connection_mode(), "wifi")
            with patch.dict(os.environ, {"LINKDESK_AUTO_TRANSPORT": "1"}):
                self.assertEqual(wireless.connection_mode(), "auto")
            self.assertEqual(wireless.connection_mode(), "wifi")
            adb.assert_not_called()
            servers.assert_not_called()

    def test_both_transports_use_selected_server_on_mac_and_windows(self):
        self.enrolled()
        self.online = True
        self.alternate_devices = ["usb-device0"]
        for windows in (False, True):
            for mode, server, target in (("auto", self.usb_port, "usb-device0"),
                                         ("usb", self.usb_port, "usb-device0"),
                                         ("wifi", 16227, ENDPOINT)):
                with self.subTest(windows=windows, mode=mode):
                    self.preferred = mode
                    status = self.run_mode("status", windows=windows)
                    self.assertEqual((status["mode"], status["token"]), (mode, TOKEN))
                    self.assertTrue(status["usb"] and status["online"])
                    self.assertEqual(self.run_mode("target", windows=windows),
                                     (TOKEN, self.model, server, target))
        self.assertFalse(any(c[0] in ("connect", "disconnect") or "tcpip" in c for c in self.commands))

    def test_auto_tracks_cable_removal_without_changing_wifi(self):
        self.enrolled()
        self.preferred = "auto"
        for windows in (False, True):
            for usb, wifi in ((True, False), (True, True), (False, True), (False, False)):
                self.usb, self.online = usb, wifi
                state = self.run_mode("status", windows=windows)
                self.assertEqual((state["usb"], state["online"]), (usb, wifi))
                self.assertEqual(state["token"], TOKEN if usb or wifi else "")
                if usb or wifi:
                    self.assertEqual(self.run_mode("target", windows=windows)[3],
                                     "usb-device0" if usb else ENDPOINT)

    def test_selected_usb_needs_no_wireless_enrollment_or_network(self):
        self.preferred = "usb"
        self.usb = True
        self.wlan_available = False
        status = self.run_mode("status")
        self.assertEqual((status["token"], status["mode"]), (TOKEN, "usb"))
        self.assertFalse(status["online"] or status["enrolled"])
        self.assertEqual(self.run_mode("target"), (TOKEN, self.model, None, "usb-device0"))

    def test_missing_preferred_transport_never_falls_back(self):
        self.enrolled()
        for preferred, usb, wifi in (("usb", False, True), ("wifi", True, False)):
            with self.subTest(preferred=preferred):
                self.preferred, self.usb, self.online = preferred, usb, wifi
                status = self.run_mode("status")
                self.assertEqual((status["token"], status["usb"], status["online"]), ("", usb, wifi))
                with self.assertRaisesRegex(RuntimeError, "USB" if preferred == "usb" else "无线"):
                    self.run_mode("target")

    def test_enabling_wireless_over_usb_respects_preferred_wifi_target(self):
        self.preferred = "wifi"
        self.usb = True
        status = self.run_mode("status")
        self.assertTrue(status["usb"] and status["live"])
        self.assertEqual((status["token"], status["endpoint"]), ("", ENDPOINT))
        self.run_mode("on")
        self.assertEqual(self.run_mode("target"), (TOKEN, self.model, None, ENDPOINT))
        self.assertEqual(self.run_mode("status")["mode"], "wifi")

    def test_wifi_preference_cannot_select_wireless_device_other_than_current_usb(self):
        self.enrolled()
        before = self.records.copy()
        self.preferred = "wifi"
        self.usb = self.online = True
        self.serial = "new-usb-headset"
        self.live_ip = "192.168.1.44"
        for windows in (False, True):
            with self.subTest(windows=windows):
                status = self.run_mode("status", windows=windows)
                self.assertEqual((status["token"], status["endpoint"]), ("", self.live_ip + ":5555"))
                self.assertTrue(status["live"] and status["usb"])
                self.assertFalse(status["online"] or status["enrolled"])
                with self.assertRaisesRegex(RuntimeError, "验证头显的无线"):
                    self.run_mode("target", windows=windows)
        self.assertEqual(self.records, before)
        self.assertFalse(any(c[0] in ("connect", "disconnect") or "tcpip" in c for c in self.commands))

    def test_unverified_wireless_does_not_block_selected_usb(self):
        self.enrolled()
        self.preferred = "usb"
        self.usb = self.online = True
        self.remote_serial = "other-serial"
        self.assertEqual(self.run_mode("status")["token"], TOKEN)
        self.assertFalse(self.run_mode("status")["online"])
        self.assertEqual(self.run_mode("target"), (TOKEN, self.model, None, "usb-device0"))

    def test_usb_enrollment_enables_and_verifies_wireless(self):
        self.usb = True
        self.run_mode("on")
        self.assertEqual(self.records[TOKEN], [IP, "PICO 4"])
        self.assertTrue(self.online)
        self.assertIn(("-s", "usb-device0", "tcpip", "5555"), self.commands)
        self.assertIn(("-s", ENDPOINT, "shell", wireless.IDENTITY_COMMAND), self.commands)

    def test_unknown_usb_cannot_be_registered_by_connect(self):
        self.usb = True
        with self.assertRaisesRegex(RuntimeError, "登记"):
            self.run_mode("connect")
        self.assertEqual(self.records, {})
        self.assertFalse(any(c[0] == "connect" for c in self.commands))

    def test_enrollment_preserves_other_records(self):
        self.records["previous"] = ["10.0.0.1", "PICO 4"]
        self.usb = True
        self.run_mode("on")
        self.assertEqual(set(self.records), {"previous", TOKEN})

    def test_batched_identity_requires_complete_output_and_real_serial(self):
        with patch.object(wireless, "shell", return_value="PICO 4\nPico\nPICO\ntest-serial\nEND") as shell:
            self.assertEqual(wireless.identity(ENDPOINT), (TOKEN, "PICO 4"))
            shell.assert_called_once_with(ENDPOINT, wireless.IDENTITY_COMMAND, server=None)
            shell.return_value = "PICO 4\nPico\n\ntest-serial\nEND"
            self.assertEqual(wireless.identity(ENDPOINT)[0], TOKEN)
            for bad in ("PICO 4\nPico\nPico\ntest-serial", "PICO 4\nPico\nPico\n\nEND",
                        "PICO 4\nPico\nPico\nunknown\nEND", "PICO 4\nOther\nOther\ntest-serial\nEND"):
                shell.return_value = bad
                with self.assertRaises(RuntimeError):
                    wireless.identity(ENDPOINT)

    def test_identity_prefers_pico_os_and_falls_back_to_android(self):
        base = "B3110\nPico\nPICO\ntest-serial\nEND"
        with patch.object(wireless, "shell") as shell:
            for suffix, expected in (("\n6.3.3\n16\nVERSION_END", "PICO OS 6.3.3"),
                                     ("\nPICO OS 6.3.3\n16\nVERSION_END", "PICO OS 6.3.3"),
                                     ("\n\n16\nVERSION_END", "Android 16"),
                                     ("\nunknown\nnull\nVERSION_END", ""), ("\n6.3.3", ""), ("", "")):
                shell.return_value = base + suffix
                current = wireless.identity(ENDPOINT)
                self.assertEqual(current[0], TOKEN)
                self.assertEqual(current.details.get("systemVersion", ""), expected)
            shell.return_value = "Quest 3\nMeta\nMeta\ntest-serial\nEND\nAB123\n16\nVERSION_END"
            self.assertEqual(wireless.identity(ENDPOINT).details["systemVersion"], "Android 16")

    def test_reconnect_verifies_identity(self):
        self.enrolled()
        self.run_mode("connect")
        self.assertTrue(self.online)
        self.assertIn(("-s", ENDPOINT, "shell", wireless.IDENTITY_COMMAND), self.commands)

    def test_wrong_wireless_identity_disconnects_new_connection(self):
        self.enrolled()
        self.remote_serial = "other-serial"
        with self.assertRaisesRegex(RuntimeError, "不符"):
            self.run_mode("connect")
        self.assertFalse(self.online)
        self.assertIn(("disconnect", ENDPOINT), self.commands)

    def test_disconnect_keeps_wireless_mode_enabled(self):
        self.enrolled()
        self.online = True
        self.tcp_port = "5555"
        self.run_mode("disconnect")
        self.assertFalse(self.online)
        self.assertEqual(self.tcp_port, "5555")

    def test_wireless_only_legacy_shutdown_requires_usb_before_any_change(self):
        self.auto_workspace()
        self.enrolled()
        self.online = True
        self.tcp_port = "5555"
        with patch.object(wireless, "stop_companion_automatic") as stop:
            with self.assertRaises(wireless.PairedTLSError) as failure:
                self.run_mode("off")
            self.assertEqual(failure.exception.code, "WIFI_STOP_USB_REQUIRED")
            stop.assert_not_called()
            self.assertEqual(self.tcp_port, "5555")

    def test_cached_5555_is_not_tls_shutdown_evidence(self):
        self.auto_workspace()
        self.enrolled()
        self.online = True
        self.tcp_port = ""
        self.wifi_setting = "1"
        wireless.save_auto(TOKEN, enabled=True, tls_endpoint=ENDPOINT)
        with patch.object(wireless, "stop_companion_automatic") as stop:
            with self.assertRaises(wireless.PairedTLSError) as failure:
                self.run_mode("off")
            self.assertEqual(failure.exception.code, "WIFI_STOP_USB_REQUIRED")
            stop.assert_not_called()
            self.assertTrue(wireless.auto_state(TOKEN)["enabled"])
            self.assertFalse(any("put" in cmd for cmd in self.commands))

    def test_system_shutdown_needs_stable_receipt_and_keeps_pairing(self):
        self.auto_workspace()
        self.enrolled()
        self.usb = True
        wireless.save_auto(TOKEN, enabled=True)
        self.wifi_setting = "1"
        self.tls_port = "34343"
        with patch.object(wireless, "stop_companion_automatic"):
            with self.assertRaises(wireless.PairedTLSError) as error:
                self.run_mode("off")
            self.assertEqual(error.exception.code, "WIFI_STOP_UNCONFIRMED")
            self.assertFalse(wireless.auto_state(TOKEN)["enabled"])
            self.assertTrue(wireless.auto_state(TOKEN)["enrolled"])
            self.tls_port = "-1"
            self.assertIn("已确认", self.run_mode("off"))

    def test_wireless_loss_requires_matching_assistant_receipt(self):
        self.auto_workspace()
        self.enrolled()
        self.online = True
        self.network_target = IP + ":33571"
        wireless.save_auto(TOKEN, enabled=True, tls_endpoint=self.network_target)
        self.wifi_setting = "1"
        with patch.object(wireless, "stop_companion_automatic") as stop:
            with self.assertRaises(wireless.PairedTLSError) as error:
                self.run_mode("off")
            self.assertEqual(error.exception.code, "WIFI_STOP_UNCONFIRMED")
            def reply(_):
                wireless.acknowledge_wireless_stop(wireless.paired_peer(), stop.call_args.args[-1])
            self.wifi_setting = "1"
            with patch.object(wireless.time, "sleep", side_effect=reply), patch.object(wireless, "adb", side_effect=self.adb):
                self.assertIn("已确认", wireless.close_headset_debugging(TOKEN, None, self.network_target, False, tls=True))

    def test_off_changes_headset_setting_without_local_disconnect(self):
        self.enrolled()
        self.usb = True
        self.wifi_setting = "1"
        self.auto_workspace()
        with patch.object(wireless, "stop_companion_automatic"):
            self.run_mode("off")
        self.assertEqual(self.wifi_setting, "0")
        self.assertFalse(any(cmd[0] == "disconnect" for cmd in self.commands))

    def test_off_checks_usb_listener_is_closed(self):
        self.enrolled()
        self.usb = True
        self.tcp_port = "5555"
        self.auto_workspace()
        with patch.object(wireless, "stop_companion_automatic"):
            self.run_mode("off")
        self.assertEqual(self.tcp_port, "-1")
        self.assertIn(("-s", "usb-device0", "shell", "getprop", "service.adb.tcp.port"), self.commands)

    def test_windows_finds_usb_without_usb_marker(self):
        self.usb = True
        self.usb_marker = False
        self.run_mode("on", windows=True)
        self.assertIn(("-d", "get-serialno"), self.commands)
        self.assertIn(TOKEN, self.records)

    def test_windows_server_discovery_hides_powershell_window(self):
        with patch.object(subprocess, "run", return_value=Mock(stdout="32991\n18603\n")) as run:
            self.assertEqual(set(wireless.windows_servers()), {32991, 18603})
        kwargs = run.call_args.kwargs
        self.assertTrue(kwargs.get("capture_output"))
        self.assertTrue(kwargs.get("text"))
        self.assertTrue(kwargs.get("check"))
        self.assertEqual(kwargs.get("creationflags"), 0x08000000)
        self.assertIn(r"nodaemon\s+server", run.call_args.args[0][-1])

    def test_windows_server_discovery_failure_degrades_to_default(self):
        for error in (OSError("unavailable"), subprocess.CalledProcessError(1, "powershell"),
                      subprocess.TimeoutExpired("powershell", 3)):
            with self.subTest(error=type(error).__name__), \
                 patch.object(subprocess, "run", side_effect=error):
                self.assertEqual(wireless.windows_servers(), [])

    def test_windows_local_server_discovery_uses_windows_provider(self):
        with patch.object(wireless, "windows", True), \
             patch.object(wireless, "windows_servers", return_value=[24680]) as provider:
            self.assertEqual(wireless.local_servers(), [24680])
            provider.assert_called_once_with()

    def test_windows_read_only_lookups_share_recent_server_discovery(self):
        with patch.object(wireless, "windows", True), \
             patch.object(wireless, "windows_server_snapshot", (float("-inf"), [])), \
             patch.object(wireless.time, "monotonic", side_effect=[10.0, 10.1, 11.0, 14.0, 14.1]), \
             patch.object(wireless, "windows_servers", side_effect=[[24680], [24681]]) as provider:
            self.assertEqual(wireless.local_servers(prefer_recent=True), [24680])
            self.assertEqual(wireless.local_servers(prefer_recent=True), [24680])
            self.assertEqual(wireless.local_servers(prefer_recent=True), [24681])
            self.assertEqual(provider.call_count, 2)

    def test_windows_dynamic_unmarked_usb_and_wifi_route_separately(self):
        self.enrolled()
        self.online = True
        self.usb_marker = False
        self.alternate_devices = ["usb-device0"]
        for self.usb_port in (18713, 34001, 59001):
            self.routed.clear()
            result = self.run_mode("status", windows=True)
            self.assertTrue(result["usb"] and result["online"])
            self.assertIn(("-P", str(self.usb_port), "-d", "get-serialno"), self.routed)
            self.assertIn(("-P", str(self.usb_port), "-s", "usb-device0", "shell", wireless.IDENTITY_COMMAND), self.routed)
            self.assertIn(("-P", "16227", "-s", ENDPOINT, "shell", wireless.IDENTITY_COMMAND), self.routed)

    def test_windows_dynamic_wrong_wireless_device_is_rejected(self):
        self.enrolled()
        self.online = True
        self.usb_marker = False
        self.alternate_devices = ["usb-device0"]
        self.remote_serial = "other-serial"
        with self.assertRaisesRegex(RuntimeError, "其他设备|不符"):
            self.run_mode("on", windows=True)
        self.assertFalse(any(c[0] in ("connect", "disconnect") or "tcpip" in c for c in self.commands))

    def test_windows_multiple_unmarked_usb_are_rejected(self):
        self.usb = True
        self.usb_count = 2
        self.usb_marker = False
        with self.assertRaisesRegex(RuntimeError, "一台"):
            self.run_mode("on", windows=True)
        self.assertEqual(self.records, {})

    def test_multiple_marked_usb_are_rejected(self):
        self.usb = True
        self.usb_count = 2
        with self.assertRaisesRegex(RuntimeError, "USB"):
            self.run_mode("on")
        self.assertNotIn(("-d", "get-serialno"), self.commands)
        self.assertEqual(self.records, {})

    def test_usb_status_provides_diagnostic_without_selecting_inactive_device(self):
        self.assertIn("未检测到 USB", self.run_mode("status", windows=True)["usbHint"])
        self.usb = True
        for state, message in (("unauthorized", "尚未授权"), ("offline", "当前离线")):
            with self.subTest(state=state):
                self.usb_state = state
                status = self.run_mode("status", windows=True)
                self.assertFalse(status["usb"])
                self.assertIn(message, status["usbHint"])
        self.usb_state = "device"
        self.usb_count = 2
        self.auto_workspace()
        ambiguous = self.run_mode("status", windows=True)
        self.assertFalse(ambiguous["usb"])
        self.assertEqual(ambiguous["usbHint"], wireless.USB_SELECTION_UNCERTAIN)
        self.second_serial = "second-serial"
        emitted = []
        with patch.object(wireless, "paired_peer", return_value=None), \
             patch.object(wireless.events, "_listener", emitted.append), \
             wireless.events.tracked("连接与配对", "刷新状态"):
            status = self.run_mode("status", windows=True)
        self.assertFalse(status["usb"])
        self.assertIn("多台 USB", status["usbHint"])
        self.assertIn("MULTIPLE_USB_HEADSETS", [event["code"] for event in emitted])
        self.assertEqual({item["serial"] for item in status["usbChoices"]}, {self.serial, self.second_serial})
        self.assertNotIn(self.second_serial, repr(emitted))
        self.assertTrue(all(command[-1] == wireless.IDENTITY_COMMAND for command in self.commands if "shell" in command))

    def test_windows_choice_overrides_paired_preference_using_only_token(self):
        self.auto_workspace()
        self.usb, self.usb_count, self.second_serial = True, 2, "second-serial"
        initial = self.run_mode("status", windows=True)
        self.assertEqual(initial["deviceIdentity"]["serial"], self.serial)
        self.assertEqual(initial["deviceIdentity"]["systemVersion"], "PICO OS 6.3.3")
        choice = next(c for c in initial["usbChoices"] if c["serial"] == self.second_serial)
        self.run_mode("select-usb", choice["token"], windows=True)
        selected = self.run_mode("status", windows=True)
        self.assertEqual(selected["deviceIdentity"]["serial"], self.second_serial)
        self.assertEqual(selected["deviceIdentity"]["systemVersion"], "PICO OS 6.3.3")
        self.assertNotIn(self.second_serial, repr(selected["connectionLog"]))
        self.usb_count = 1
        with self.assertRaises(RuntimeError):
            self.run_mode("select-usb", choice["token"], windows=True)

    def test_non_pico_device_is_rejected(self):
        self.usb = True
        self.manufacturer = "Other"
        with self.assertRaisesRegex(RuntimeError, "PICO"):
            self.run_mode("on")
        self.assertEqual(self.records, {})

    def test_b3110_still_requires_pico_manufacturer_or_brand(self):
        self.usb = True
        self.model = "B3110"
        self.manufacturer = "Other"
        with self.assertRaisesRegex(RuntimeError, "PICO"):
            self.run_mode("on")
        self.assertEqual(self.records, {})

    def test_mac_alternate_usb_and_wireless_are_same_device(self):
        self.enrolled()
        self.online = True
        self.alternate_devices = ["usb-device0"]
        result = self.run_mode("status")
        self.assertTrue(result["usb"])
        self.assertTrue(result["online"])
        self.assertIn(("-s", "usb-device0", "shell", wireless.IDENTITY_COMMAND), self.commands)
        self.assertIn(("-s", ENDPOINT, "shell", wireless.IDENTITY_COMMAND), self.commands)

    def test_mac_alternate_usb_and_wireless_mismatch_is_rejected(self):
        self.enrolled()
        self.online = True
        self.alternate_devices = ["usb-device0"]
        self.remote_serial = "other-serial"
        with self.assertRaisesRegex(RuntimeError, "其他设备|不符"):
            self.run_mode("on")
        self.assertFalse(any(c[0] in ("connect", "disconnect") or "tcpip" in c for c in self.commands))

    def test_mac_unmarked_usb_uses_direct_usb_selector(self):
        self.usb = True
        self.usb_marker = False
        self.assertTrue(self.run_mode("status")["usb"])
        self.assertIn(("-d", "get-serialno"), self.commands)

    def test_usb_server_can_move_while_wifi_stays_on_another_port(self):
        self.enrolled()
        self.online = True
        self.alternate_devices = ["usb-device0"]
        for self.usb_port in (18603, 32991, 58712):
            self.routed.clear()
            self.assertTrue(self.run_mode("status")["online"])
            self.assertEqual({cmd[1] for cmd in self.routed if cmd[3] == "usb-device0"}, {str(self.usb_port)})
            self.assertEqual({cmd[1] for cmd in self.routed if cmd[3] == ENDPOINT}, {"16227"})

    def test_only_local_adb_listeners_are_considered(self):
        output = "p231\ncadb\nn127.0.0.1:39000\nn127.0.0.1:39876\nn*:32100\nn127.0.0.1:39000\n"
        with patch.object(wireless.sys, "platform", "darwin"), patch.object(subprocess, "run", side_effect=[Mock(stdout=output), Mock(stdout="231 adb -L tcp:39000 fork-server server")]), patch.object(wireless.os, "getuid", return_value=42, create=True):
            self.assertEqual(wireless.local_servers(), [39000])

    def test_mac_alternate_usb_can_enable_wireless(self):
        self.alternate_devices = ["usb-device0"]
        self.run_mode("on")
        self.assertIn(TOKEN, self.records)
        self.assertIn(("-s", "usb-device0", "tcpip", "5555"), self.commands)

    def test_mac_rejects_mixed_usb_markers(self):
        self.usb = True
        self.usb_count = 2
        self.mixed_markers = True
        with self.assertRaisesRegex(RuntimeError, "一台"):
            self.run_mode("on")

    def test_adb_discovery_rejects_bad_or_truncated_responses(self):
        row = b"test-device device usb:1\n"
        header = b"OKAY%04x" % len(row)
        for reply, expected in [(header + row, [["test-device", "device", "usb:1"]]),
                                (header + row[:-1], None), (b"FAIL", None), (b"OKAY0000", [])]:
            with patch.object(wireless.socket, "create_connection") as connect:
                sock = connect.return_value.__enter__.return_value
                sock.makefile.return_value = io.BytesIO(reply)
                self.assertEqual(wireless.server_devices(28761), expected)
                sock.sendall.assert_called_once_with(b"000ehost:devices-l")
        with patch.object(wireless.socket, "create_connection", side_effect=TimeoutError):
            self.assertIsNone(wireless.server_devices(28761))

    def test_dynamic_connect_and_disconnect(self):
        self.enrolled()
        self.alternate_devices = ["usb-device0"]
        self.run_mode("connect")
        self.assertIn(("-P", str(self.usb_port), "connect", ENDPOINT), self.routed)
        self.run_mode("disconnect")
        self.assertIn(("-P", "16227", "disconnect", ENDPOINT), self.routed)

    def test_windows_refresh_keeps_headset_with_serial_redacted_phone(self):
        self.usb = True
        self.usb_count = 2
        adb = self.adb

        def with_phone(*args):
            if args[-4:] == ("-s", "usb-device1", "shell", wireless.IDENTITY_COMMAND):
                return "Pixel 8\nGoogle\ngoogle\nunknown\nEND"
            return adb(*args)

        with patch.object(self, "adb", side_effect=with_phone):
            for self.mixed_markers in (False, True):
                with self.subTest(mixed=self.mixed_markers):
                    state = self.run_mode("status", windows=True)
                    self.assertTrue(state["usb"])
                    self.assertEqual(state["token"], TOKEN)
                    self.assertEqual(state["connectionLog"][0]["code"], "USB_CONNECTED")

    def test_windows_single_headset_with_phone_and_same_brand_accessory(self):
        import device_flow
        self.usb = True
        self.usb_count = 3
        self.model = "B3110"
        adb = self.adb

        def mixed_adb(*args):
            if args[-4:] == ("-s", "usb-device1", "shell", wireless.IDENTITY_COMMAND):
                return "Pixel 8\nGoogle\ngoogle\nphone\nEND"
            if args[-4:] == ("-s", "usb-device2", "shell", wireless.IDENTITY_COMMAND):
                return "Accessory\nPico\nPico\naccessory\nEND"
            if args[-4:] == ("-s", "usb-device2", "shell", wireless.VR_FEATURE_COMMAND):
                return "feature:android.hardware.bluetooth"
            return adb(*args)

        captured = []
        with patch.object(self, "adb", side_effect=mixed_adb), \
             patch.object(wireless, "paired_peer", return_value=None), \
             patch.object(wireless.events, "_listener", captured.append), \
             wireless.events.tracked("连接与配对", "刷新设备状态"):
            state = self.run_mode("status", windows=True)
            self.assertTrue(state["usb"])
            self.assertEqual(state["token"], TOKEN)
            self.assertEqual(state["deviceIdentity"]["model"], "B3110")
            self.assertFalse(state.get("usbChoices"))
        for rows in (captured, state["connectionLog"]):
            diagnostics = [r["message"] for r in rows if r["code"] == "USB_DIAGNOSTIC"]
            self.assertEqual(len(diagnostics), 1)
            self.assertIn("B3110", diagnostics[0])
            report = device_flow.diagnostic_report(rows, "0.101.0")
            summaries = {row["code"]: row["message"] for row in rows if row["code"].endswith("_DIAGNOSTIC")}
            self.assertEqual(set(summaries), set(device_flow.DIAGNOSTIC_STAGES))
            for summary in summaries.values():
                self.assertIn(summary, report)
            self.assertNotIn(self.serial, report)
            self.assertNotIn("Pixel", report)

    def test_windows_rejects_mixed_marked_and_unmarked_usb(self):
        self.usb = True
        self.usb_count = 2
        self.mixed_markers = True
        with self.assertRaisesRegex(RuntimeError, "一台"):
            self.run_mode("on", windows=True)
        self.assertIn(("-d", "get-serialno"), self.commands)
        self.assertEqual(self.records, {})

    def test_reads_legacy_single_device_record(self):
        cache = Mock()
        cache.exists.return_value = True
        cache.read_text.return_value = f"{TOKEN} {IP}\n"
        with patch.object(wireless, "cache", cache):
            self.assertEqual(wireless.read_records(), {TOKEN: [IP, "B3110"]})
        cache.read_text.assert_called_once_with(encoding="utf-8")

    def test_known_image_mappings_have_existing_assets(self):
        cases = {"B3110": ("PICO Space Pro", "space-pro.png"),
                 "PICO 4 Ultra": ("PICO 4 Ultra", "ultra.png"),
                 "PICO 4": ("PICO 4", "four.png"),
                 "A8110": ("PICO 4", "four.png"),
                 "A8G10": ("PICO 4", "four.png")}
        for model, expected in cases.items():
            with self.subTest(model=model):
                self.assertEqual(wireless.display(model), expected)
                self.assertTrue((ROOT / "tools/wireless/images" / expected[1]).is_file())
        self.assertEqual(wireless.display("PICO unknown"), ("PICO unknown", ""))


class WindowsFlowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        source_path = Path(__file__).with_name("assistant.py")
        cls.source = source_path.read_text(encoding="utf-8")
        flow_path = Path(__file__).with_name("device_flow.py")
        spec = importlib.util.spec_from_file_location("windows_device_flow", flow_path)
        cls.device_flow = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.device_flow)

    @classmethod
    def step(cls, status, direct, key):
        return cls.device_flow.step(
            cls.device_flow.describe(status, direct), key)

    def test_headset_wireless_status_covers_every_step_three_state(self):
        label = lambda state: self.step(state, {}, "wireless")["label"]
        self.assertEqual(label({"wifiPairingRevoked": True}), "配对已失效")
        self.assertEqual(label({"pairingVerified": True, "wirelessPrepared": True,
                                "headsetWirelessReady": True}), "已开启")
        self.assertEqual(label({"pairingVerified": True, "wirelessPrepared": True,
                                "headsetWifiEnabled": True}), "正在开启")
        self.assertEqual(label({"pairingVerified": True, "wirelessPrepared": True,
                                "headsetWifiEnabled": False}), "未开启")
        self.assertEqual(label({}), "等待第 2 步")

    def test_wifi_connection_requires_pairing_and_enabled_wireless_debugging(self):
        ready = {"token": "headset", "autoToken": "headset", "usb": True, "live": True,
                 "pairingVerified": True, "wirelessPrepared": True,
                 "headsetWirelessReady": True}
        unpaired = self.step(
            dict(ready, pairingVerified=False, wirelessPrepared=False), {}, "connect")
        self.assertFalse(unpaired["enabled"])
        self.assertEqual(unpaired["label"], "未连接")
        self.assertIn("第 2 步", unpaired["desktop"])
        paired = self.step(ready, {"paired": True}, "connect")
        self.assertEqual((paired["action"], paired["label"], paired["enabled"]),
                         ("connect", "可连接", True))
        starting = dict(ready, headsetWirelessReady=False, headsetWifiEnabled=True)
        starting_connect = self.step(starting, {"paired": True}, "connect")
        self.assertFalse(starting_connect["enabled"])
        self.assertIn("等待", starting_connect["desktop"])
        connected = {"token": "headset", "autoToken": "headset", "online": True,
                     "pairingVerified": True, "wirelessPrepared": True,
                     "headsetWirelessReady": True}
        connected_step = self.step(connected, {"paired": True}, "connect")
        self.assertEqual((connected_step["action"], connected_step["label"]),
                         ("disconnect", "已连接"))
        revoked = self.step(dict(ready, wifiPairingRevoked=True), {"paired": True}, "connect")
        self.assertFalse(revoked["enabled"])
        self.assertEqual(revoked["label"], "未连接")

    def test_visible_step_hints_name_the_next_action(self):
        model = self.device_flow
        usb = model.hint(model.describe({"usb": True, "token": "headset"}), "usb")
        self.assertIn("电脑端：", usb)
        self.assertIn("头显端：", usb)
        self.assertIn("USB", usb)
        pairing = model.hint(model.describe({"usb": True, "token": "headset"}), "pair")
        self.assertIn("配对", pairing)
        self.assertIn("同意配对", pairing)
        wireless = model.hint(model.describe({"headsetWifiEnabled": False}), "wireless")
        self.assertIn("开启无线调试", wireless)
        self.assertIn("没有开启无线调试按钮", wireless)
        auto = model.hint(
            model.describe({"online": True, "token": "headset", "autoEnabled": True}), "auto")
        self.assertIn("关闭自动重连", auto)
        self.assertIn("头显重启后，请手动打开头显助手。若无线调试未开启，点击「开启无线调试」。", auto)
        waiting_wifi = model.describe(
            {"online": False, "usb": True, "token": "headset", "autoToken": "headset",
             "pairingVerified": True, "wirelessPrepared": True,
             "headsetWirelessReady": True},
            {"paired": True})
        self.assertIn("第 4 步", model.hint(waiting_wifi, "auto"))

    def test_device_page_has_five_ordered_steps_and_separate_actions(self):
        page = self.source.split('device_connection_row(panel, body, "usb"', 1)[1].split("self.device_scroller.FitInside()", 1)[0]
        anchors = ("self.usb_status =", "self.direct_row_setup(", 'device_connection_row(panel, body, "wireless"',
                   'device_connection_row(panel, body, "connect"', 'device_connection_row(panel, body, "auto"')
        positions = [page.index(anchor) for anchor in anchors]
        self.assertEqual(positions, sorted(positions))
        self.assertIn('device_connection_row(panel, body, "pair"', self.source)
        for control in ("self.usb_status =", "self.usb_hint =", "self.direct_pair =",
                        "self.headset_wifi_status =", "self.headset_wifi_guidance =",
                        "self.wifi_status =", "self.wifi_connect_hint =", "self.primary =",
                        "self.auto_label =", "self.auto_button =", "self.auto_stop =",
                        "self.auto_hint ="):
            self.assertIn(control, self.source)
        self.assertNotIn('DeskButton(panel, "开启无线调试"', self.source)
        self.assertNotIn('start("enable")', self.source)
        self.assertIn("initial_flow = device_flow.describe({})", self.source)
        for key in ("usb", "wireless", "connect", "auto"):
            self.assertIn(f'device_flow.hint(initial_flow, "{key}")', self.source)
        self.assertNotIn("self.direct_pair_hint.Hide()", self.source)

    def test_every_step_renders_desktop_and_headset_hints(self):
        render = self.source.split("def render_device_flow(self):", 1)[1].split(
            "def update_headset_wireless_hint", 1)[0]
        for control in ("self.usb_hint", "self.direct_pair_hint",
                        "self.headset_wifi_guidance", "self.wifi_connect_hint",
                        "self.auto_hint"):
            self.assertIn(control, render)
        self.assertIn("show_hint(self.direct_pair_hint, pair)", render)
        self.assertIn("control.Show(bool(text))", render)
        self.assertIn("class DeviceInstruction(wx.Panel):", self.source)
        self.assertIn("self.render_device_flow()", self.source)

    def test_usb_debugging_status_has_consistent_colour_semantics(self):
        colour = self.source.split("class DeviceStatusLabel", 1)[1].split(
            "def __init__", 1)[0]
        self.assertIn("USB 调试未开启", colour.split("return cls.negative", 1)[0])
        self.assertIn("USB 调试已开启", colour.split("return cls.negative", 1)[1].split(
            "return \"#28CD41\"", 1)[0])
        self.assertIn('return "#FFCC00"', colour)

    def test_pairing_prepares_automatically_without_first_setup_dialog(self):
        finish_pair = self.source.split("def finish_setup_pair(self):", 1)[1].split("def companion_setup_copy", 1)[0]
        self.assertIn('self.start("prepare", auto_token=token)', finish_pair)
        self.assertIn('device_flow.can_run(view, "prepare", token)', finish_pair)
        self.assertNotIn('self.start("auto-on"', finish_pair)
        offer = self.source.split("def maybe_offer_first_setup(self):", 1)[1].split("def finish_setup_pair", 1)[0]
        self.assertNotIn("configure_reconnect", offer)
        self.assertIn("return", offer)
        pair = self.source.split("def pair_direct(self, event):", 1)[1].split("def forget_direct", 1)[0]
        self.assertIn('action_name == "prepare"', pair)
        self.assertIn("device_flow.can_run", pair)
        self.assertIn("self.finish_setup_pair()", pair)

    def test_auto_reconnect_and_transient_states_are_explicit(self):
        enable = self.source.split("def start_auto_reconnect(", 1)[1].split("def configure_reconnect", 1)[0]
        self.assertIn('self.start("auto-on", auto_token=token)', enable)
        self.assertIn('device_flow.can_run(view, "auto-on", token)', enable)
        self.assertNotIn("MessageDialog", enable)
        model = self.device_flow
        base = {"token": "headset", "autoToken": "headset", "usb": True, "live": True,
                "pairingVerified": True, "wirelessPrepared": True,
                "headsetWirelessReady": True}
        cases = (
            ("prepare", "pair", "正在准备", dict(base, wirelessPrepared=False)),
            ("connect", "connect", "正在连接", base),
            ("disconnect", "connect", "正在断开", dict(base, online=True)),
            ("auto-on", "auto", "正在开启", dict(base, online=True)),
            ("auto-off", "auto", "正在关闭", dict(base, online=True, autoEnabled=True)),
        )
        for operation, key, label, current in cases:
            view = model.describe(current, {"paired": True}, operation=operation)
            item = model.step(view, key)
            self.assertEqual(item["label"], label)
            self.assertTrue(item["loading"])
            self.assertFalse(item["enabled"])
        self.assertIn("if result[\"ok\"]:\n                self.direct_state = result[\"data\"]",
                      self.source)

    def test_quiet_status_failure_keeps_previous_state_before_retry_limit(self):
        finish = self.source.split("def finish(self, result, quiet", 1)[1].split("def log_connection_change", 1)[0]
        self.assertIn("self.quiet_status_failures += 1", finish)
        self.assertIn("self.quiet_status_failures < 3", finish)
        self.assertLess(finish.index("self.quiet_status_failures < 3"), finish.index("self.auto_status = s or {}"))


if __name__ == "__main__":
    unittest.main()
