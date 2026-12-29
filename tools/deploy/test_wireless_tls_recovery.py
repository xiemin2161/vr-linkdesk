"""Offline regression tests for the paired TLS recovery path."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path
from threading import Barrier, Lock
import subprocess
import tempfile
from unittest import TestCase, main
from unittest.mock import MagicMock, Mock, patch

import wireless
import task_events as events
import desk

TOKEN = "a" * 64
ENDPOINT = "192.168.1.9:46593"


class WirelessSetupCapabilityTests(TestCase):
    def test_process_probe_requires_conclusive_negative_evidence(self):
        if not Path("/bin/sh").is_file():
            self.skipTest("Requires a POSIX shell to exercise the Android probe")
        package = wireless.COMPANION_PACKAGE
        for rc, names, expected in (
            (1, "NAME", None), (1, "NAME system_server", False),
            (1, "NAME system_server " + package, True),
            (1, "NAME system_server " + package + ".other", False),
            (127, "NAME system_server", None), (0, "", True),
        ):
            def probe(server, device, command, timeout):
                shell = 'pidof(){ return "$code"; }; ps(){ printf "%s\\n" $rows; }; '
                return subprocess.run(["/bin/sh", "-c", shell + command], capture_output=True,
                                      env={"code": str(rc), "rows": names, "PATH": "/usr/bin:/bin"}, timeout=timeout)

            with self.subTest(rc=rc, names=names), patch.object(wireless, "companion_command", side_effect=probe):
                self.assertIs(wireless.companion_running("usb", None), expected)

    def test_transport_ready_before_shell_is_not_an_identity_mismatch(self):
        with patch.object(wireless, "peers", return_value=[[ENDPOINT, "device"]]), \
             patch.object(wireless, "identity", side_effect=[subprocess.TimeoutExpired("adb", 1), (TOKEN, "B3110")]), \
             patch.object(wireless, "paired_peer", return_value=None), patch.object(wireless, "via") as via, \
             patch.object(wireless, "shell", return_value="1"), patch.object(wireless.time, "sleep"):
            self.assertEqual(wireless.paired_tls_transport(TOKEN, 5037, ENDPOINT), "B3110")
            via.assert_not_called()

    def test_late_advertisement_in_same_click_no_settings_write(self):
        with patch.object(wireless, "usb_tls_endpoint", side_effect=["", "", ENDPOINT]), \
             patch.object(wireless, "headset_wifi_enabled", return_value=True), \
             patch.object(wireless, "request_wireless_once") as request, \
             patch.object(wireless, "paired_tls_transport", return_value="B3110") as connect, \
             patch.object(wireless.time, "sleep"):
            route = wireless.discover_system_route(TOKEN, "usb", 5037, "192.168.1.9", {5037: []}, "")
            self.assertEqual(route[1], ENDPOINT)
            request.assert_not_called()
            connect.assert_called_once_with(TOKEN, 5037, ENDPOINT, disconnect_mismatch=True)

    def test_missing_service_never_falls_back_to_legacy_port(self):
        with patch.object(wireless, "usb_tls_endpoint", return_value=""), \
             patch.object(wireless, "headset_wifi_enabled", return_value=True), \
             patch.object(wireless, "auto_route", return_value=None) as lookup, \
             patch.object(wireless.time, "sleep"), self.assertRaises(wireless.PairedTLSError) as caught:
            wireless.discover_system_route(TOKEN, "usb", 5037, "192.168.1.9", {5037: []}, "192.168.1.9:5555")
        self.assertEqual(caught.exception.code, "WIFI_SERVICE_NOT_FOUND")
        lookup.assert_called_once_with(TOKEN, {5037: []}, True, "", tls_only=True)

    def test_port_from_old_address_cannot_be_spliced_onto_current_host(self):
        with patch.object(wireless, "shell", return_value=""), \
             patch.object(wireless, "auto_services", return_value=[(wireless.TLS_SERVICE, 5037, ENDPOINT, "")]), \
             patch.object(wireless, "tls_service_reachable") as probe:
            self.assertEqual(wireless.usb_tls_endpoint("usb", 5037, "192.168.1.12", TOKEN), "")
            probe.assert_not_called()

    def test_auto_after_unplug_uses_verified_dynamic_port_only(self):
        rows = [["usb", "device"], ["192.168.1.9:5555", "offline"],
                ["192.168.1.8:42421", "device"], [ENDPOINT, "device"]]
        with patch.object(wireless, "verify_auto_peer", side_effect=lambda t, s, ep: ep == ENDPOINT) as verify:
            self.assertEqual(wireless.verified_online_route(TOKEN, {3333: rows}), (3333, ENDPOINT))
            self.assertEqual(verify.call_count, 2)
            self.assertIsNone(wireless.verified_online_route(TOKEN, {3333: rows[:-1]}))
        service = "adb-testserial-abcd." + wireless.TLS_SERVICE + ".local."
        token = wireless.hashlib.sha256(b"testserial").hexdigest()
        with patch.object(wireless, "verify_auto_peer", return_value="B3110") as verify:
            self.assertEqual(wireless.verified_online_route(token, {3333: [[service, "device"]]}), (3333, service))
            verify.assert_called_once_with(token, 3333, service)

    def test_space_pro_uses_sdk_capability_without_rom_version_whitelist(self):
        for version in ("6.3.1", "6.3.3", "6.4.0"):
            with self.subTest(version=version), patch.object(wireless, "shell", return_value="36") as shell:
                self.assertTrue(wireless.supports_wireless_setup("usb", 5037, "B3110"))
                self.assertEqual(shell.call_args.args[1:], ("getprop", "ro.build.version.sdk"))
        for model, sdk in (("unknown", "36"), ("B3110", "29"), ("B3110", "30"), ("B3110", "35"), ("B3110", "invalid")):
            with patch.object(wireless, "shell", return_value=sdk):
                self.assertFalse(wireless.supports_wireless_setup("usb", 5037, model))

    def test_standard_assistant_control_is_sdk_based_not_model_based(self):
        for sdk, expected in (("29", False), ("30", True), ("35", True), ("36", True)):
            with patch.object(wireless, "shell", return_value=sdk):
                self.assertEqual(wireless.supports_wireless_control("usb", 5037), expected)
        with patch.object(wireless, "ensure_companion"), \
             patch.object(wireless, "shell", side_effect=["0", "Status: ok"]), \
             patch.object(wireless, "configure_wireless") as configure:
            wireless.install_companion("usb", 5037, "token", setup=False, control=True)
            configure.assert_called_once_with("usb", 5037, "token", approve_network=False)

    def test_sdk_probe_transport_errors_are_not_legacy_capability(self):
        for model in ("B3110", "Quest 3"):
            with patch.object(wireless, "shell", side_effect=subprocess.TimeoutExpired("sdk", 12)):
                with self.assertRaises(wireless.PairedTLSError) as failure:
                    wireless.supports_system_wireless("usb", 5037, model)
                self.assertEqual(failure.exception.code, "WIFI_CAPABILITY_UNKNOWN")

    def test_capability_query_uses_selected_adb_server_and_never_trusts_transient_errors(self):
        for response, expected in (("true", True), ("false", False), ("Unknown command: is-wifi-supported", False)):
            with patch.object(wireless, "shell", return_value=response) as shell:
                result = wireless.supports_system_wireless("usb", 17230, "Quest 3", control=True)
                self.assertEqual(result, expected)
                shell.assert_called_once_with("usb", "cmd", "adb", "is-wifi-supported", server=17230)
        with patch.object(wireless, "shell", side_effect=subprocess.CalledProcessError(
                1, "probe", stderr=b"Unknown command: is-wifi-supported")):
            self.assertFalse(wireless.supports_system_wireless("usb", 17230, "Quest 3", control=True))
        for error in (subprocess.TimeoutExpired("probe", 12), subprocess.CalledProcessError(1, "probe"),
                      subprocess.CalledProcessError(1, "probe", stderr=b"Can't find service: adb")):
            with patch.object(wireless, "shell", side_effect=error):
                with self.assertRaises(wireless.PairedTLSError) as raised:
                    wireless.supports_system_wireless("usb", 17230, "Quest 3", control=True)
                self.assertEqual(raised.exception.code, "WIFI_CAPABILITY_UNKNOWN")

    def test_older_sdk_setup_checks_permission_without_hidden_wifi_authorization(self):
        commands = []

        def shell(device, *args, **kwargs):
            commands.append(args)
            if args == ("getprop", "ro.build.version.sdk"):
                return "35"
            if args[:2] == ("dumpsys", "package"):
                return "android.permission.WRITE_SECURE_SETTINGS: granted=true"
            return ""

        with patch.object(wireless, "shell", side_effect=shell), \
             patch.object(wireless, "peers", return_value=[]), \
             patch.object(wireless, "usb_candidates", return_value=({"usb"}, set())), \
             patch.object(wireless, "verify_auto_peer", return_value="B3110"):
            wireless.configure_wireless("usb", 5037, "token")
        self.assertIn(("pm", "grant", wireless.COMPANION_PACKAGE, "android.permission.WRITE_SECURE_SETTINGS"), commands)
        self.assertFalse(any(args[:2] in (("service", "call"), ("am", "broadcast"), ("cmd", "deviceidle"))
                             for args in commands))

    def test_android16_setup_grants_approves_every_access_point_and_arms_background_job(self):
        commands = []
        scan = (
            "BSSID / Frequency / RSSI / Age(sec) / SSID / Flags\n"
            'aa:bb:cc:dd:ee:01 5180 -48 0.1 "Office WiFi" [WPA2-PSK-CCMP][ESS]\n'
            'aa:bb:cc:dd:ee:01 5180 -47 0.1 "Office WiFi" [ESS]\n'
            'aa:bb:cc:dd:ee:02 2412 -55 0.2 Office WiFi [WPA2-PSK-CCMP][ESS]\n'
            'aa:bb:cc:dd:ee:03 2412 -60 0.3 "Office WiFi Guest" [ESS]\n'
        )

        def shell(device, *args, **kwargs):
            commands.append(args)
            if args == ("dumpsys", "package", wireless.COMPANION_PACKAGE):
                return "android.permission.WRITE_SECURE_SETTINGS: granted=true"
            if args == ("getprop", "ro.build.version.sdk"):
                return "36"
            if args[:3] == ("cmd", "deviceidle", "whitelist"):
                return "Added: " + wireless.COMPANION_PACKAGE
            if args == ("cmd", "wifi", "status"):
                return 'Wifi is connected to "Office WiFi"\nBSSID: 02:00:00:00:00:00'
            if args == ("cmd", "wifi", "start-scan"):
                return ""
            if args == ("cmd", "wifi", "list-scan-results"):
                return scan
            if args[:3] == ("service", "call", "adb"):
                return "Result: Parcel(00000000 00000000 '........')"
            if args[:2] == ("am", "broadcast"):
                return "Broadcast completed: result=1"
            return ""

        with patch.object(wireless, "shell", side_effect=shell), \
             patch.object(wireless, "verify_wireless_usb"), \
             patch.object(wireless.time, "sleep"):
            wireless.configure_wireless("usb", 5037, "token")
        self.assertIn(("pm", "grant", wireless.COMPANION_PACKAGE, "android.permission.WRITE_SECURE_SETTINGS"), commands)
        self.assertIn(("cmd", "deviceidle", "whitelist", "+" + wireless.COMPANION_PACKAGE), commands)
        self.assertEqual(
            [args[-1] for args in commands if args[:3] == ("service", "call", "adb")],
            ["aa:bb:cc:dd:ee:01", "aa:bb:cc:dd:ee:02"])
        broadcast = next(args for args in commands if args[:2] == ("am", "broadcast"))
        self.assertEqual(broadcast[2:4], ("--user", "current"))
        self.assertIn("--receiver-foreground", broadcast)
        self.assertIn("--include-stopped-packages", broadcast)
        self.assertIn(wireless.COMPANION_PACKAGE + ".WIRELESS_ARM", broadcast)
        self.assertLess(commands.index(("service", "call", "adb", "4", "i32", "1", "s16",
                                        "aa:bb:cc:dd:ee:02")), commands.index(broadcast))

    def test_android16_setup_rejects_old_assistant_that_cannot_arm_background_job(self):
        def shell(device, *args, **kwargs):
            if args == ("dumpsys", "package", wireless.COMPANION_PACKAGE):
                return "android.permission.WRITE_SECURE_SETTINGS: granted=true"
            if args == ("getprop", "ro.build.version.sdk"):
                return "36"
            if args == ("cmd", "wifi", "status"):
                return 'Wifi is connected to "Office WiFi"\nBSSID: aa:bb:cc:dd:ee:01'
            if args == ("cmd", "wifi", "list-scan-results"):
                return "aa:bb:cc:dd:ee:01 5180 -48 0.0 Office\\ WiFi [ESS]"
            if args[:3] == ("service", "call", "adb"):
                return "Result: Parcel(00000000 '........')"
            if args[:2] == ("am", "broadcast"):
                return "Broadcast completed: result=0"
            return ""

        with patch.object(wireless, "shell", side_effect=shell), \
             patch.object(wireless, "verify_wireless_usb"), \
             patch.object(wireless.time, "sleep"), \
             patch.object(wireless, "parse_wifi_scan_bssids", return_value=["aa:bb:cc:dd:ee:01"]):
            with self.assertRaises(wireless.PairedTLSError) as raised:
                wireless.configure_wireless("usb", 5037, "token")
        self.assertEqual(raised.exception.code, "WIFI_BACKGROUND_ARM_FAILED")

    def test_request_reenables_without_reapproving_when_android16_setup_was_already_prepared(self):
        commands = []

        def shell(device, *args, **kwargs):
            commands.append(args)
            if args == ("getprop", "ro.build.version.sdk"):
                return "36"
            if args == ("getprop", "service.adb.tls.port"):
                return "46593"
            return ""

        with patch.object(wireless, "headset_wifi_enabled", side_effect=[False, True]), \
             patch.object(wireless, "verify_wireless_usb"), \
             patch.object(wireless, "require_wireless_pairing"), \
             patch.object(wireless, "configure_wireless") as configure, \
             patch.object(wireless, "shell", side_effect=shell), \
             patch.object(wireless.time, "sleep"):
            self.assertTrue(wireless.request_wireless_once("token", "usb", 5037, configured=True))
        configure.assert_not_called()
        self.assertEqual(commands.count(("settings", "put", "global", "adb_wifi_enabled", "1")), 1)

    def test_request_does_not_accept_system_switch_without_tls_service(self):
        commands = []

        def shell(device, *args, **kwargs):
            commands.append(args)
            if args == ("getprop", "ro.build.version.sdk"):
                return "36"
            if args == ("getprop", "service.adb.tls.port"):
                return ""
            return ""

        with patch.object(wireless, "headset_wifi_enabled", return_value=True), \
             patch.object(wireless, "verify_wireless_usb"), \
             patch.object(wireless, "require_wireless_pairing"), \
             patch.object(wireless, "configure_wireless") as configure, \
             patch.object(wireless, "shell", side_effect=shell), \
             patch.object(wireless.time, "sleep"):
            with self.assertRaises(wireless.PairedTLSError) as raised:
                wireless.request_wireless_once("token", "usb", 5037, configured=True)
        self.assertEqual(raised.exception.code, "WIFI_SERVICE_NOT_FOUND")
        configure.assert_not_called()
        self.assertFalse(any(args[:3] == ("settings", "put", "global") for args in commands))

    def test_mdns_advertised_tls_service_counts_only_when_reachable(self):
        with patch.object(wireless, "shell", return_value=""), \
             patch.object(wireless, "auto_services", return_value=[
                 (wireless.TLS_SERVICE, 5037, "192.168.1.9:46237", "adb-headset")]), \
             patch.object(wireless, "tls_service_reachable", return_value=True):
            self.assertEqual(wireless.usb_tls_port("usb", 5037, TOKEN), "46237")
        with patch.object(wireless, "shell", return_value=""), \
             patch.object(wireless, "auto_services", return_value=[
                 (wireless.TLS_SERVICE, 5037, "192.168.1.9:46237", "adb-headset")]), \
             patch.object(wireless, "tls_service_reachable", return_value=False):
            self.assertEqual(wireless.usb_tls_port("usb", 5037, TOKEN), "")

    def test_request_accepts_enabled_switch_with_reachable_mdns_service_without_write(self):
        commands = []

        def shell(device, *args, **kwargs):
            commands.append(args)
            if args == ("getprop", "service.adb.tls.port"):
                return ""
            return ""

        with patch.object(wireless, "headset_wifi_enabled", return_value=True), \
             patch.object(wireless, "verify_wireless_usb"), \
             patch.object(wireless, "require_wireless_pairing"), \
             patch.object(wireless, "configure_wireless") as configure, \
             patch.object(wireless, "shell", side_effect=shell), \
             patch.object(wireless, "auto_services", return_value=[
                 (wireless.TLS_SERVICE, 5037, "192.168.1.9:46237", "adb-headset")]), \
             patch.object(wireless, "tls_service_reachable", return_value=True), \
             patch.object(wireless.time, "sleep"):
            self.assertFalse(wireless.request_wireless_once(TOKEN, "usb", 5037, configured=True))
        configure.assert_not_called()
        self.assertFalse(any(args[:3] == ("settings", "put", "global") for args in commands))

    def test_request_rewrites_only_after_rollback_and_accepts_late_service(self):
        commands = []

        def shell(device, *args, **kwargs):
            commands.append(args)
            return ""

        with patch.object(wireless, "headset_wifi_enabled", side_effect=[True, False, True]), \
             patch.object(wireless, "usb_tls_port", side_effect=["", "33763"]), \
             patch.object(wireless, "verify_wireless_usb"), \
             patch.object(wireless, "require_wireless_pairing"), \
             patch.object(wireless, "shell", side_effect=shell), \
             patch.object(wireless.time, "sleep") as sleep:
            self.assertFalse(wireless.request_wireless_once("token", "usb", 5037, configured=True))
        self.assertEqual(commands.count(("settings", "put", "global", "adb_wifi_enabled", "1")), 1)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [1.5, 2.5])

    def test_android16_network_approval_runs_before_reading_current_switch(self):
        order = []
        responses = iter([False, True])

        def configure(device, server, token, *, approve_network=None):
            order.append(("configure", approve_network))

        def switch(device, server):
            order.append(("read", None))
            return next(responses)

        def shell(device, *args, **kwargs):
            if args == ("getprop", "ro.build.version.sdk"):
                return "36"
            if args == ("getprop", "service.adb.tls.port"):
                return "33763"
            if args[:3] == ("settings", "put", "global"):
                return ""
            raise AssertionError(args)

        with patch.object(wireless, "configure_wireless", side_effect=configure), \
             patch.object(wireless, "headset_wifi_enabled", side_effect=switch), \
             patch.object(wireless, "verify_wireless_usb"), \
             patch.object(wireless, "require_wireless_pairing"), \
             patch.object(wireless, "shell", side_effect=shell), \
             patch.object(wireless.time, "sleep"):
            self.assertTrue(wireless.request_wireless_once("token", "usb", 5037))
        self.assertEqual(order[:2], [("configure", True), ("read", None)])

    def test_enable_system_wireless_does_not_create_a_computer_connection(self):
        with patch.object(wireless, "request_wireless_once", return_value=False), \
             patch.object(wireless, "headset_wifi_enabled", return_value=True), \
             patch.object(wireless, "usb_tls_endpoint", return_value=ENDPOINT), \
             patch.object(wireless, "via") as via:
            endpoint = wireless.enable_system_wireless("token", "usb", 5037, "192.168.1.9")
        self.assertEqual(endpoint, ENDPOINT)
        via.assert_not_called()

    def test_request_on_older_sdk_writes_switch_without_hidden_network_interface(self):
        commands = []

        def shell(device, *args, **kwargs):
            commands.append(args)
            if args == ("getprop", "ro.build.version.sdk"):
                return "34"
            if args == ("getprop", "service.adb.tls.port"):
                return "46593"
            return ""

        with patch.object(wireless, "headset_wifi_enabled", side_effect=[False, True]), \
             patch.object(wireless, "verify_wireless_usb"), \
             patch.object(wireless, "require_wireless_pairing"), \
             patch.object(wireless, "configure_wireless") as configure, \
             patch.object(wireless, "shell", side_effect=shell), \
             patch.object(wireless.time, "sleep"):
            self.assertTrue(wireless.request_wireless_once("token", "usb", 5037))
        configure.assert_not_called()
        self.assertFalse(any(args[:2] == ("service", "call") or args[:2] == ("am", "broadcast")
                             for args in commands))

    def test_request_fails_after_all_four_android_rollbacks(self):
        commands = []

        def shell(device, *args, **kwargs):
            commands.append(args)
            if args == ("getprop", "ro.build.version.sdk"):
                return "36"
            return ""

        with patch.object(wireless, "headset_wifi_enabled", side_effect=[False] * 5), \
             patch.object(wireless, "verify_wireless_usb"), \
             patch.object(wireless, "require_wireless_pairing"), \
             patch.object(wireless, "configure_wireless"), \
             patch.object(wireless, "shell", side_effect=shell), \
             patch.object(wireless.time, "sleep") as sleep:
            with self.assertRaises(wireless.PairedTLSError) as raised:
                wireless.request_wireless_once("token", "usb", 5037)
        self.assertEqual(raised.exception.code, "WIFI_SYSTEM_NOT_ENABLED")
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [1.5, 2.5, 3.5, 5.0])

    def test_wifi_status_and_scan_parsers_support_android16_columns_and_quotes(self):
        status = 'Wifi is connected to "Office WiFi"\nBSSID: aa:bb:cc:dd:ee:01\n'
        self.assertEqual(wireless.parse_wifi_connected_ssid(status), "Office WiFi")
        self.assertEqual(wireless.parse_wifi_status_bssid(status), "aa:bb:cc:dd:ee:01")
        scan = (
            "BSSID / Frequency / RSSI / Age(sec) / SSID / Flags\n"
            'aa:bb:cc:dd:ee:01 5180 -48 0.1 "Office WiFi" [WPA2][ESS]\n'
            'aa:bb:cc:dd:ee:02 2412 -55 0.2 Office WiFi [ESS]\n'
            'aa:bb:cc:dd:ee:03 2412 -55 0.2 "Office WiFi 2" [ESS]\n'
            'aa:bb:cc:dd:ee:01 5180 -47 0.1 "Office WiFi" [ESS]\n'
        )
        self.assertEqual(wireless.parse_wifi_scan_bssids(scan, "Office WiFi"),
                         ["aa:bb:cc:dd:ee:01", "aa:bb:cc:dd:ee:02"])
        self.assertEqual(wireless.parse_wifi_connected_ssid('Wifi is connected to "<unknown ssid>"'), "")

    def test_wifi_approval_requires_successful_parcel_receipt(self):
        scan = "aa:bb:cc:dd:ee:01 5180 -48 0.1 OfficeWiFi [ESS]"

        def shell(device, *args, **kwargs):
            if args == ("cmd", "wifi", "status"):
                return 'Wifi is connected to "OfficeWiFi"\nBSSID: aa:bb:cc:dd:ee:01'
            if args == ("cmd", "wifi", "start-scan"):
                return ""
            if args == ("cmd", "wifi", "list-scan-results"):
                return scan
            if args[:3] == ("service", "call", "adb"):
                return current_reply
            return ""

        current_reply = "Result: Parcel(00000000 00000000 '........')"
        with patch.object(wireless, "shell", side_effect=shell), patch.object(wireless.time, "sleep"):
            self.assertEqual(wireless.approve_current_wifi("usb", 5037), ["aa:bb:cc:dd:ee:01"])
        for current_reply in ("", "Result: Parcel(00000001 '........')", "Error: permission denied"):
            with patch.object(wireless, "shell", side_effect=shell), patch.object(wireless.time, "sleep"):
                with self.assertRaises(wireless.PairedTLSError) as raised:
                    wireless.approve_current_wifi("usb", 5037)
            self.assertEqual(raised.exception.code, "WIFI_NETWORK_APPROVAL_FAILED")

    def test_wifi_approval_accepts_android_tabbed_parcel_reply(self):
        def shell(device, *args, **kwargs):
            if args == ("cmd", "wifi", "status"):
                return 'Wifi is connected to "OfficeWiFi"\nBSSID: aa:bb:cc:dd:ee:01'
            if args == ("cmd", "wifi", "list-scan-results"):
                return "aa:bb:cc:dd:ee:01 5180 -48 0.1 OfficeWiFi [ESS]"
            if args[:3] == ("service", "call", "adb"):
                return "Result: Parcel(\t00000000    '....')"
            return ""

        with patch.object(wireless, "shell", side_effect=shell), \
             patch.object(wireless.time, "sleep"):
            self.assertEqual(wireless.approve_current_wifi("usb", 5037), ["aa:bb:cc:dd:ee:01"])

    def test_wifi_approval_ignores_optional_band_failure_after_current_network_succeeds(self):
        replies = iter((
            "Result: Parcel(\t00000000    '....')",
            "Result: Parcel(00000001 '........')",
        ))
        scan = (
            "aa:bb:cc:dd:ee:01 5180 -48 0.1 OfficeWiFi [ESS]\n"
            "aa:bb:cc:dd:ee:02 2412 -55 0.2 OfficeWiFi [ESS]"
        )

        def shell(device, *args, **kwargs):
            if args == ("cmd", "wifi", "status"):
                return 'Wifi is connected to "OfficeWiFi"\nBSSID: aa:bb:cc:dd:ee:01'
            if args == ("cmd", "wifi", "list-scan-results"):
                return scan
            if args[:3] == ("service", "call", "adb"):
                return next(replies)
            return ""

        with patch.object(wireless, "shell", side_effect=shell), \
             patch.object(wireless.time, "sleep"):
            self.assertEqual(wireless.approve_current_wifi("usb", 5037), ["aa:bb:cc:dd:ee:01"])

    def test_connect_candidates_prefer_fresh_tls_ports_and_keep_legacy_fallback(self):
        routes = {5037: [("192.168.1.9:5555", "device")]}
        advertised = [
            (wireless.TLS_SERVICE, 5037, "192.168.1.9:46593", "_adb-tls-connect._tcp"),
            (wireless.LEGACY_SERVICE, 5037, "192.168.1.9:5555", "_adb._tcp"),
        ]
        with patch.object(wireless, "auto_services", return_value=advertised), \
             patch.object(wireless, "advertised", return_value="192.168.1.9"):
            self.assertEqual(
                wireless.connect_endpoint_candidates("a" * 64, routes, "192.168.1.9:46594"),
                ["192.168.1.9:46594", "192.168.1.9:46593", "192.168.1.9:5555"])

    def test_auto_state_preserves_prepared_when_auto_is_disabled(self):
        with tempfile.TemporaryDirectory() as scratch, patch.object(wireless, "folder", Path(scratch)):
            token = "b" * 64
            wireless.save_auto(token, enabled=False, prepared=True)
            self.assertTrue(wireless.auto_state(token)["prepared"])
            wireless.save_auto(token, enabled=True)
            wireless.save_auto(token, enabled=False)
            self.assertTrue(wireless.auto_state(token)["prepared"])

    def test_server_devices_ignores_protocol_headers_and_daemon_notices(self):
        raw = (
            b"* daemon not running; starting now at tcp:5037 *\n"
            b"List of devices attached\n"
            b"usb-serial\tdevice usb:1-1 transport_id:4\n"
            b"other-serial\tunauthorized transport_id:5\n"
        )
        with patch.object(wireless, "_adb_snapshot", return_value=raw):
            self.assertEqual(wireless.server_devices(5037), [
                ["usb-serial", "device", "usb:1-1", "transport_id:4"],
                ["other-serial", "unauthorized", "transport_id:5"],
            ])

class PairedTLSRecoveryTests(TestCase):
    def setUp(self):
        self.enterContext(patch.object(wireless, "paired_peer", return_value={"headsetToken": TOKEN, "token": "b"*64}))
        self.enterContext(patch.object(wireless, "pairing_status", return_value=1))
        self.folder = MagicMock()
        self.state = self.folder.__truediv__.return_value
        self.state.read_text.side_effect = FileNotFoundError()

    def test_stale_shared_server_uses_private_server_and_verifies_identity(self):
        def via(server, *args):
            return "No route to host" if server is None else "connected"
        private_checks = iter([[], [[ENDPOINT, "device"]]])
        with patch.object(wireless.sys, "platform", "darwin"), \
             patch.object(wireless, "folder", self.folder), \
             patch.object(wireless, "file_lock", return_value=nullcontext()), \
             patch.object(wireless, "free_network_port", return_value=3333), \
             patch.object(wireless.subprocess, "Popen", return_value=Mock(pid=7412)) as spawn, \
             patch.object(wireless, "owns_private_listener", return_value=True), \
             patch.object(wireless, "server_devices", return_value=[]), \
             patch.object(wireless, "save_network_server") as save, \
             patch.object(wireless, "via", side_effect=via), \
             patch.object(wireless, "peers", side_effect=lambda server, **_: next(private_checks) if server == 3333 else []), \
             patch.object(wireless, "verify_auto_peer", return_value="PICO Space Pro") as verify, \
             patch.object(wireless.socket, "create_connection") as probe, \
             patch.object(wireless.time, "sleep"):
            route = wireless.auto_route(TOKEN, {None: []}, True, ENDPOINT)
        self.assertEqual(route, (3333, ENDPOINT, ENDPOINT, "PICO Space Pro", wireless.TLS_SERVICE))
        spawn.assert_called_once()
        self.assertEqual(spawn.call_args.kwargs["env"]["ADB_MDNS_AUTO_CONNECT"], "0")
        save.assert_called_once_with(3333)
        verify.assert_called_with(TOKEN, 3333, ENDPOINT, connecting=True)
        probe.assert_called_once_with(("192.168.1.9", 46593), timeout=2)

    def test_inaccessible_tls_endpoint_does_not_start_server(self):
        with patch.object(wireless.sys, "platform", "darwin"), \
             patch.object(wireless, "via", return_value="No route to host"), \
             patch.object(wireless, "peers", return_value=[]), \
             patch.object(wireless.socket, "create_connection", side_effect=OSError()), \
             patch.object(wireless, "network_server") as start, \
             patch.object(wireless.time, "sleep"):
            self.assertIsNone(wireless.auto_route(TOKEN, {None: []}, True, ENDPOINT))
        start.assert_not_called()

    def test_identity_mismatch_is_not_committed_and_only_candidate_is_stopped(self):
        private_checks = iter([[], [[ENDPOINT, "device"]]])
        with patch.object(wireless.sys, "platform", "darwin"), \
             patch.object(wireless, "folder", self.folder), \
             patch.object(wireless, "file_lock", return_value=nullcontext()), \
             patch.object(wireless, "free_network_port", return_value=3333), \
             patch.object(wireless, "owns_private_listener", return_value=True), \
             patch.object(wireless, "server_devices", return_value=[]), \
             patch.object(wireless, "save_network_server") as save, \
             patch.object(wireless.subprocess, "Popen", return_value=Mock(pid=7412)) as spawn, \
             patch.object(wireless, "stop_private_candidate") as stop, \
             patch.object(wireless, "via", side_effect=lambda server, *args: "No route" if server is None else "connected") as via, \
             patch.object(wireless, "peers", side_effect=lambda server, **_: next(private_checks) if server == 3333 else []), \
             patch.object(wireless, "verify_auto_peer", return_value=""), \
             patch.object(wireless.socket, "create_connection"), patch.object(wireless.time, "sleep"):
            with self.assertRaises(wireless.PairedTLSError) as failure:
                wireless.auto_route(TOKEN, {None: []}, True, ENDPOINT)
        self.assertEqual(failure.exception.code, "WIFI_TLS_IDENTITY_MISMATCH")
        save.assert_not_called()
        stop.assert_called_once_with(spawn.return_value)
        self.assertTrue(all("kill-server" not in call.args and "disconnect" not in call.args for call in via.call_args_list))

    def test_existing_private_service_identity_mismatch_preserves_other_clients(self):
        with patch.object(wireless, "folder", self.folder), \
             patch.object(wireless, "file_lock", return_value=nullcontext()), \
             patch.object(wireless.socket, "create_connection"), \
             patch.object(wireless, "recorded_network_server", return_value=3333), \
             patch.object(wireless, "server_devices", return_value=[]), \
             patch.object(wireless, "peers", return_value=[[ENDPOINT, "device"]]), \
             patch.object(wireless, "verify_auto_peer", return_value=""), \
             patch.object(wireless.subprocess, "Popen", return_value=Mock(pid=7412)) as spawn, \
             patch.object(wireless, "via") as via:
            with self.assertRaises(wireless.PairedTLSError) as failure:
                wireless.recover_paired_tls(TOKEN, ENDPOINT)
        self.assertEqual(failure.exception.code, "WIFI_TLS_IDENTITY_MISMATCH")
        via.assert_not_called()
        spawn.assert_not_called()

    def test_two_private_rotations_and_followup_reuse_verified_port(self):
        current = [3210]
        authorized = set()
        changes = []
        def save(port):
            self.assertIn(port, authorized)
            changes.append(port)
            current[0] = port

        def via(server, command, *args):
            if command != "connect":
                return ""
            if server in (3220, 3230) and server != current[0]:
                authorized.add(server)
                return "connected"
            return "No route to host"

        def peers(server, **_):
            return [[ENDPOINT, "device"]] if server in authorized else []

        with patch.object(wireless.sys, "platform", "darwin"), \
             patch.object(wireless, "folder", self.folder), \
             patch.object(wireless, "file_lock", return_value=nullcontext()), \
             patch.object(wireless, "recorded_network_server", side_effect=lambda: current[0]), \
             patch.object(wireless, "free_network_port", side_effect=(3220, 3230)), \
             patch.object(wireless, "owns_private_listener", return_value=True), \
             patch.object(wireless, "server_devices", side_effect=peers), \
             patch.object(wireless, "save_network_server", side_effect=save), \
             patch.object(wireless, "stop_private_candidate") as stop, \
             patch.object(wireless.subprocess, "Popen", return_value=Mock(pid=7412)) as spawn, \
             patch.object(wireless, "verify_auto_peer", return_value="PICO Space Pro"), \
             patch.object(wireless, "peers", side_effect=peers), \
             patch.object(wireless, "via", side_effect=via), \
             patch.object(wireless.socket, "create_connection"), patch.object(wireless.time, "sleep"):
            for previous, expected in ((3210, 3220), (3220, 3230)):
                authorized.discard(previous)
                self.assertEqual(wireless.auto_route(TOKEN, {previous: []}, True, ENDPOINT)[0], expected)
                self.assertEqual(wireless.auto_route(TOKEN, {expected: peers(expected)}, True, ENDPOINT)[0], expected)
        self.assertEqual(changes, [3220, 3230])
        self.assertEqual(spawn.call_count, 2)
        stop.assert_not_called()

    def test_discovery_hides_unpublished_or_retired_private_generations(self):
        ports = (3210, 3220, 3230)
        listeners = "\n".join(f"p{port + 1000}\nn127.0.0.1:{port}" for port in ports)
        argv = (f"4210 /opt/adb -L tcp:3210 fork-server server\n"
                f"4220 /opt/adb -L tcp:3220 --one-device linkdesk-network-only-{'a' * 32} nodaemon server\n"
                f"4230 /opt/adb -L tcp:3230 --one-device linkdesk-network-only-{'b' * 32} nodaemon server")
        results = (subprocess.CompletedProcess("lsof", 0, listeners, ""),
                   subprocess.CompletedProcess("ps", 0, argv, ""))
        with patch.object(wireless, "windows", False), \
             patch.object(wireless.sys, "platform", "darwin"), \
             patch.object(wireless, "recorded_network_server", return_value=3220), \
             patch.object(wireless.subprocess, "run", side_effect=results):
            self.assertEqual(wireless.local_servers(), [3210, 3220])

    def test_waiting_recovery_uses_winner_of_the_concurrent_rotation(self):
        current = [3210]
        contenders = Barrier(2)
        lock = Lock()
        published = []
        def use(token, server, endpoint):
            return "PICO Space Pro" if server == 3220 else ""
        def save(port):
            published.append(port)
            current[0] = port
        def recover(_):
            contenders.wait(timeout=2)
            return wireless.recover_paired_tls(TOKEN, ENDPOINT, {3210})

        with patch.object(wireless, "folder", self.folder), \
             patch.object(wireless, "file_lock", return_value=lock), \
             patch.object(wireless, "recorded_network_server", side_effect=lambda: current[0]), \
             patch.object(wireless, "free_network_port", return_value=3220), \
             patch.object(wireless, "server_devices", return_value=[]), \
             patch.object(wireless, "owns_private_listener", return_value=True), \
             patch.object(wireless, "save_network_server", side_effect=save), \
             patch.object(wireless, "paired_tls_transport", side_effect=use), \
             patch.object(wireless.subprocess, "Popen", return_value=Mock(pid=7412)) as spawn, \
             patch.object(wireless.socket, "create_connection"), ThreadPoolExecutor(max_workers=2) as pool:
            routes = list(pool.map(recover, range(2)))
        self.assertEqual([route[0] for route in routes], [3220, 3220])
        self.assertEqual(published, [3220])
        spawn.assert_called_once()

    def test_retirement_stops_only_rechecked_owned_idle_server(self):
        nonce = "a" * 32
        owners = {port: dict(port=port, pid=port + 1000, nonce=nonce) for port in range(3210, 3216)}
        identities = iter((False, True, True, True, True, True))
        sessions = [subprocess.CompletedProcess("lsof", 1, "", ""),
                    subprocess.CompletedProcess("lsof", 0, "p4213", ""),
                    subprocess.CompletedProcess("lsof", 1, "", "Permission denied")]
        def rows(port):
            return [["another-device", "device"]] if port == 3211 else []
        with patch.object(wireless, "private_process_matches", side_effect=lambda owner: next(identities)), \
             patch.object(wireless, "private_listener", return_value=True), \
             patch.object(wireless, "server_devices", side_effect=rows), \
             patch.object(wireless.subprocess, "run", side_effect=sessions), \
             patch.object(wireless.os, "kill") as kill:
            wireless.retire_private_servers(owners, 3215)
        kill.assert_called_once_with(4212, wireless.signal.SIGTERM)
        self.assertNotIn(3210, owners)  # A reused PID is no longer in the ledger.
        self.assertIn(3211, owners)  # Device transport present.
        self.assertIn(3213, owners)  # Another client is still connected.
        self.assertIn(3214, owners)  # Cannot establish idleness.

    def test_retirement_preserves_pid_identity_that_changes_at_the_final_check(self):
        owners = {3321: dict(port=3321, pid=4321, nonce="b" * 32)}
        with patch.object(wireless, "private_process_matches", side_effect=(True, False)), \
             patch.object(wireless, "private_listener", return_value=True), \
             patch.object(wireless, "server_devices", return_value=[]), \
             patch.object(wireless.subprocess, "run", return_value=subprocess.CompletedProcess("lsof", 1, "", "")), \
             patch.object(wireless.os, "kill") as kill:
            wireless.retire_private_servers(owners, 3333)
        kill.assert_not_called()

    def test_failed_replacement_leaves_marker_and_reaps_only_new_child(self):
        for failure_code, newer_result, owned in (("WIFI_PRIVATE_ROUTE_FAILED", "No route", True),
                                                 ("WIFI_TLS_UNAUTHORIZED", "failed to authenticate", True),
                                                 ("WIFI_TLS_OFFLINE", "connected", True),
                                                 ("WIFI_PRIVATE_START_FAILED", "unreached", False)):
            with self.subTest(code=failure_code), \
                 patch.object(wireless, "folder", self.folder), \
                 patch.object(wireless, "file_lock", return_value=nullcontext()), \
                 patch.object(wireless, "recorded_network_server", return_value=3210), \
                 patch.object(wireless, "free_network_port", return_value=3220), \
                 patch.object(wireless, "owns_private_listener", return_value=owned), \
                 patch.object(wireless, "server_devices", return_value=[]), \
                 patch.object(wireless, "save_network_server") as save, \
                 patch.object(wireless, "stop_private_candidate") as stop, \
                 patch.object(wireless.subprocess, "Popen", return_value=Mock(pid=7412)) as spawn, \
                 patch.object(wireless, "peers", return_value=[[ENDPOINT, "offline"]]), \
                 patch.object(wireless, "via", return_value=newer_result), \
                 patch.object(wireless.socket, "create_connection"), patch.object(wireless.time, "sleep"):
                with self.assertRaises(wireless.PairedTLSError) as failure:
                    wireless.recover_paired_tls(TOKEN, ENDPOINT, {3210})
                self.assertEqual(failure.exception.code, failure_code)
                save.assert_not_called()
                stop.assert_called_once_with(spawn.return_value)

    def test_passive_or_other_failure_does_not_start_private_service(self):
        with patch.object(wireless.sys, "platform", "darwin"), \
             patch.object(wireless, "via", return_value="connection refused"), \
             patch.object(wireless, "peers", return_value=[]), \
             patch.object(wireless, "network_server") as start, \
             patch.object(wireless.time, "sleep"):
            self.assertIsNone(wireless.auto_route(TOKEN, {None: []}, False, ENDPOINT))
            self.assertIsNone(wireless.auto_route(TOKEN, {None: []}, True, ENDPOINT))
        start.assert_not_called()

    def test_no_route_from_nonzero_adb_exit_also_recovers(self):
        failure = subprocess.CalledProcessError(1, "adb", stderr=b"No route to host")
        with patch.object(wireless.sys, "platform", "darwin"), \
             patch.object(wireless, "via", side_effect=failure), \
             patch.object(wireless, "recover_paired_tls", return_value=(3333, ENDPOINT, ENDPOINT, "PICO", wireless.TLS_SERVICE)) as recover:
            self.assertEqual(wireless.auto_route(TOKEN, {None: []}, True, ENDPOINT)[0], 3333)
        recover.assert_called_once_with(TOKEN, ENDPOINT, {None})

    def test_installed_service_requires_current_build_and_listener_ownership(self):
        self.state.read_text.side_effect = None
        self.state.read_text.return_value = "3333"
        owners = {}
        with patch.object(wireless, "folder", self.folder), \
             patch.object(wireless, "installed_generation", return_value="new"), \
             patch.object(wireless, "private_owner_records", return_value=owners), \
             patch.object(wireless, "private_process_matches", return_value=True) as matches, \
             patch.object(wireless, "private_listener", return_value=True) as listener:
            self.assertIsNone(wireless.recorded_network_server())
            owners[3333] = dict(pid=1234, generation="old")
            self.assertIsNone(wireless.recorded_network_server())
            owners[3333]["generation"] = "new"
            self.assertEqual(wireless.recorded_network_server(), 3333)
            listener.return_value = False
            self.assertIsNone(wireless.recorded_network_server())
            matches.return_value = False
            listener.return_value = True
            self.assertIsNone(wireless.recorded_network_server())

    def test_network_server_reuses_live_recorded_port_without_starting_another(self):
        self.state.read_text.side_effect = None
        self.state.read_text.return_value = "3333"
        with patch.object(wireless, "folder", self.folder), \
             patch.object(wireless, "file_lock", return_value=nullcontext()), \
             patch.object(wireless, "server_devices", return_value=[]), \
             patch.object(wireless, "adb") as adb:
            self.assertEqual(wireless.network_server(), 3333)
        adb.assert_not_called()

    def test_network_server_creation_is_limited_across_calls(self):
        self.state.read_text.side_effect = [FileNotFoundError(), "3333"]
        listener = MagicMock()
        listener.__enter__.return_value.getsockname.return_value = ("127.0.0.1", 3333)
        with patch.object(wireless, "folder", self.folder), \
             patch.object(wireless, "file_lock", return_value=nullcontext()), \
             patch.object(wireless.socket, "socket", return_value=listener), \
             patch.object(wireless, "server_devices", return_value=[]), \
             patch.object(wireless, "adb") as adb:
            self.assertEqual(wireless.network_server(), 3333)
            self.assertEqual(wireless.network_server(), 3333)
        adb.assert_called_once_with("-P", "3333", "--one-device", "linkdesk-network-only", "start-server")

    def test_capture_binding_uses_the_verified_private_server(self):
        process = MagicMock()
        process.__enter__.return_value = process
        process.poll.return_value = 0
        process.returncode = 0
        process.stdout.read1.side_effect = [b"frame", b""]
        with patch.object(wireless, "run", return_value=(TOKEN, "PICO Space Pro", 3333, ENDPOINT)), \
             patch.object(wireless, "identity", return_value=(TOKEN, "PICO Space Pro")), \
             patch.object(desk.subprocess, "Popen", return_value=process) as popen:
            self.assertEqual(desk.bind(TOKEN)[2]("exec-out", "screencap", "-p", verify=True), b"frame")
        command = popen.call_args.args[0]
        self.assertEqual(command[1:5], ["-P", "3333", "-s", ENDPOINT])

    def test_debugging_cache_is_short_lived_and_device_specific(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(wireless, "folder", Path(tmp)), patch.object(
                wireless, "usb_debugging_setting", return_value=True) as read:
            status = wireless.usb_debugging_status
            self.assertIs(status(TOKEN, "usb", 3333, False), True)
            read.return_value = None
            self.assertIs(status(TOKEN, ENDPOINT, 3333, True), True)
            self.assertIsNone(status("b" * 64, ENDPOINT, 3333, True))
            self.assertIsNone(status(TOKEN, "", 3333, False))
            self.assertIsNone(status(TOKEN, ENDPOINT, 3333, False))
            with patch.object(wireless.time, "time", return_value=wireless.time.time() + 100):
                self.assertIsNone(status(TOKEN, ENDPOINT, 3333, True))
            read.return_value = False
            self.assertIs(status(TOKEN, ENDPOINT, 3333, True), False)

    def test_next_status_and_target_discover_verified_private_server(self):
        self.state.read_text.side_effect = None
        self.state.read_text.return_value = "3333"
        cache = MagicMock()
        cache.exists.return_value = False
        settings = {"enrolled": True, "enabled": True, "tlsEndpoint": ENDPOINT}
        with patch.object(wireless, "folder", self.folder), \
             patch.object(wireless, "cache", cache), \
             patch.object(wireless, "connection_mode", return_value="auto"), \
             patch.object(wireless, "local_servers", return_value=[2222]), \
             patch.object(wireless, "server_devices", side_effect=lambda port: [[ENDPOINT, "device"]] if port == 3333 else []), \
             patch.object(wireless, "peers", return_value=[]), \
             patch.object(wireless, "read_records", return_value={TOKEN: ["192.168.1.9", "B3110"]}), \
             patch.object(wireless, "auto_state", return_value=settings), \
             patch.object(wireless, "auto_lock", return_value=nullcontext()), \
             patch.object(wireless, "verify_auto_peer", return_value="B3110"):
            with patch.object(wireless, "usb_debugging_setting", return_value=True) as read:
                status = wireless.run("status")
                read.assert_called_once_with(ENDPOINT, 3333)
                self.assertIs(status["usbDebuggingEnabled"], True)
                self.assertFalse(status["usb"])
            target = wireless.run("target")
        self.assertTrue(status["online"])
        self.assertEqual(status["token"], TOKEN)
        self.assertEqual(target, (TOKEN, "B3110", 3333, ENDPOINT))

    def test_manual_failure_reports_wireless_code_and_absent_usb_is_not_an_error(self):
        trace = []
        cache = MagicMock()
        cache.exists.return_value = False
        error = wireless.PairedTLSError("WIFI_PRIVATE_ROUTE_FAILED", "本机无线服务没有路由。", "检查本地网络权限。")
        with patch.object(wireless, "folder", self.folder), \
             patch.object(wireless, "cache", cache), \
             patch.object(wireless, "local_servers", return_value=[2222]), \
             patch.object(wireless, "server_devices", return_value=[]), \
             patch.object(wireless, "peers", return_value=[]), \
             patch.object(wireless, "read_records", return_value={TOKEN: ["192.168.1.9", "B3110"]}), \
             patch.object(wireless, "auto_state", return_value={"enrolled": True, "enabled": False, "tlsEndpoint": ENDPOINT}), \
             patch.object(wireless, "auto_lock", return_value=nullcontext()), \
             patch.object(wireless, "auto_route", side_effect=error), \
             patch.object(wireless, "save_auto") as save, \
             patch.object(events, "_listener", trace.append):
            with self.assertRaises(wireless.PairedTLSError):
                wireless.run_logged("connect")
        self.assertIn(("USB_ABSENT", "succeeded"), [(row["code"], row["state"]) for row in trace])
        self.assertEqual([row["code"] for row in trace if row["terminal"]], ["WIFI_PRIVATE_ROUTE_FAILED"])
        self.assertNotIn("TASK_FAILED", {row["code"] for row in trace})
        self.assertTrue(all(ENDPOINT not in str(row) and TOKEN not in str(row) for row in trace))
        save.assert_not_called()

    def test_automatic_recovery_error_keeps_usb_status_and_sets_retry(self):
        cache = MagicMock()
        cache.exists.return_value = False
        settings = {"enrolled": True, "enabled": True, "tlsEndpoint": ENDPOINT, "retryAt": 0}
        def shell(_device, *args, **_kwargs):
            if args[:2] == ("ip", "-4"):
                return "2: wlan0 inet 192.168.1.9/24"
            return "-1"
        with patch.object(wireless, "folder", self.folder), \
             patch.object(wireless, "cache", cache), \
             patch.object(wireless, "connection_mode", return_value="auto"), \
             patch.object(wireless, "local_servers", return_value=[2222]), \
             patch.object(wireless, "server_devices", return_value=[["usb0", "device", "usb:1"]]), \
             patch.object(wireless, "read_records", return_value={TOKEN: ["192.168.1.9", "B3110"]}), \
             patch.object(wireless, "identity", return_value=(TOKEN, "B3110")), \
             patch.object(wireless, "shell", side_effect=shell), \
             patch.object(wireless, "auto_state", return_value=settings), \
             patch.object(wireless, "auto_lock", return_value=nullcontext()), \
             patch.object(wireless, "auto_route", side_effect=RuntimeError("独立连接未成功")), \
             patch.object(wireless, "save_auto") as save, \
             patch.object(wireless, "supports_wireless_control", return_value=False), \
             patch.object(wireless, "supports_wireless_setup", return_value=False), \
             patch.object(wireless, "companion_state", return_value="unknown"), \
             patch.object(wireless.time, "time", return_value=100):
            status = wireless.run("status")
        self.assertTrue(status["usb"])
        self.assertEqual(status["token"], TOKEN)
        self.assertEqual(status["hint"], "独立连接未成功")
        self.assertEqual(save.call_args.kwargs["retry_at"], 110)

    def test_automatic_service_error_keeps_status_and_retry(self):
        cache = MagicMock()
        cache.exists.return_value = False
        settings = {"enrolled": True, "enabled": True, "tlsEndpoint": ENDPOINT, "retryAt": 0}
        for error in (OSError("private service failed"), subprocess.TimeoutExpired("adb", 12)):
            with self.subTest(error=type(error).__name__), \
                 patch.object(wireless, "folder", self.folder), \
                 patch.object(wireless, "cache", cache), \
                 patch.object(wireless, "connection_mode", return_value="auto"), \
                 patch.object(wireless, "local_servers", return_value=[2222]), \
                 patch.object(wireless, "server_devices", return_value=[]), \
                 patch.object(wireless, "read_records", return_value={TOKEN: ["192.168.1.9", "B3110"]}), \
                 patch.object(wireless, "auto_state", return_value=settings), \
                 patch.object(wireless, "auto_lock", return_value=nullcontext()), \
                 patch.object(wireless, "auto_route", side_effect=error), \
                 patch.object(wireless, "save_auto") as save, \
                 patch.object(wireless.time, "time", return_value=100):
                status = wireless.run("status", authenticated_peer=wireless.paired_peer())
            self.assertFalse(status["online"])
            self.assertIn("自动连接暂时失败", status["hint"])
            self.assertEqual(save.call_args.kwargs["retry_at"], 110)

    def test_private_server_marker_is_written_atomically_under_lock(self):
        listener = MagicMock()
        listener.__enter__.return_value.getsockname.return_value = ("127.0.0.1", 3333)
        lock = MagicMock()
        with patch.object(wireless, "folder", self.folder), \
             patch.object(wireless, "file_lock", return_value=lock), \
             patch.object(wireless.socket, "socket", return_value=listener), \
             patch.object(wireless, "server_devices", return_value=[]), \
             patch.object(wireless, "adb") as adb:
            self.assertEqual(wireless.network_server(), 3333)
        lock.__enter__.assert_called_once()
        lock.__exit__.assert_called_once()
        temporary = self.state.with_suffix.return_value
        temporary.write_text.assert_called_once_with("3333")
        temporary.replace.assert_called_once_with(self.state)
        adb.assert_called_once()


if __name__ == "__main__":
    main()
