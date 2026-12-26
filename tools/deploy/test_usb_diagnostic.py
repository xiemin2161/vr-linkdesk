"""USB diagnostics must reuse discovery evidence and keep private identifiers out of logs."""
import hashlib
import subprocess
import unittest
from contextlib import ExitStack
from unittest.mock import call, patch

import wireless


HEADSET = "private-headset-transport"
PHONE = "private-phone-transport"
WIFI = "192.0.2.77:49001"
SERIAL = "private-hardware-serial"
TOKEN = hashlib.sha256(SERIAL.encode()).hexdigest()


class UsbDiagnosticTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(wireless, "paired_peer", return_value=None))
        stack.enter_context(patch.object(wireless, "pairing_revoked", return_value=False))
        self.via = stack.enter_context(patch.object(wireless, "via"))
        self.snapshot = stack.enter_context(patch.object(wireless, "_adb_snapshot"))
        self.shell = stack.enter_context(patch.object(wireless, "shell"))

    def tearDown(self):
        self.via.assert_not_called()
        self.snapshot.assert_not_called()

    def check_record(self, view, usb, hint):
        text = view["usbDiagnostic"]
        self.assertRegex(text, r"[一-龥]")
        original = wireless.connection_log(usb, hint, False)
        rows = wireless.connection_log(usb, hint, False, usb_diagnostic_text=text)
        self.assertEqual(len(rows), 4)
        self.assertEqual(rows[:2] + rows[-1:], original)
        self.assertEqual(rows[-2]["code"], "USB_DIAGNOSTIC")
        self.assertEqual(rows[-2]["state"], "recorded")
        self.assertIn(text, rows[-2]["message"])
        for private in (HEADSET, PHONE, WIFI, SERIAL, TOKEN, "private-error"):
            self.assertNotIn(private, str(rows))
        return text

    def test_mixed_devices_reuse_identity_reads_without_recording_raw_identifiers(self):
        rows = [[HEADSET, "device", "usb:1"], [PHONE, "device", "usb:2"],
                [WIFI, "device"], ["emulator-5554", "device"]]
        def read(target, command, server):
            if target == HEADSET:
                return f"B3110\nPICO\nPICO\n{SERIAL}\nEND"
            return "Pixel 8\nGoogle\nGoogle\nprivate-phone-serial\nEND"
        self.shell.side_effect = read
        view = {}
        usb, hint = wireless.probe_usb({5037: rows}, False, view=view)
        self.assertEqual(usb, (5037, HEADSET, TOKEN, "B3110"))
        text = self.check_record(view, True, hint)
        self.assertNotIn("private-phone-serial", text)
        self.assertCountEqual(self.shell.call_args_list,
                              [call(s, wireless.IDENTITY_COMMAND, server=5037) for s in (HEADSET, PHONE)])

    def test_passive_failure_reasons_differ_without_querying_inactive_routes(self):
        reports = set()
        for state in ("offline", "unauthorized", "absent", "failed"):
            with self.subTest(state=state):
                view = {}
                rows = [] if state in ("absent", "failed") else [[HEADSET, state, "usb:1"]]
                usb, hint = wireless.probe_usb({5037: rows}, state == "failed", view=view)
                self.assertIsNone(usb)
                reports.add(self.check_record(view, False, hint))
        self.assertEqual(len(reports), 4)
        self.shell.assert_not_called()

    def test_exception_retains_diagnostic_without_raw_adb_error(self):
        view = {}
        self.shell.side_effect = OSError(f"private-error {HEADSET} {WIFI}")
        with self.assertRaises(RuntimeError) as error:
            wireless.probe_usb({5037: [[HEADSET, "device", "usb:1"]]}, False, view=view)
        self.check_record(view, False, str(error.exception))
        self.shell.assert_called_once_with(HEADSET, wireless.IDENTITY_COMMAND, server=5037)

    def test_duplicate_live_serial_is_rejected_before_identity_probe(self):
        view = {}
        rows = [[HEADSET, "device", "usb:1"], [HEADSET, "device", "usb:2"]]
        with self.assertRaises(RuntimeError) as error:
            wireless.probe_usb({5037: rows}, False, view=view)
        self.assertEqual(str(error.exception), wireless.USB_SELECTION_UNCERTAIN)
        self.check_record(view, False, str(error.exception))
        self.shell.assert_not_called()


class WirelessDiagnosticTests(unittest.TestCase):
    def status(self, probe):
        def run_probe(*args, **kwargs):
            probe()
            return {"connectionLog": wireless.connection_log(False, "", False)}
        with patch.object(wireless, "_run", side_effect=run_probe):
            rows = wireless.run("status")["connectionLog"]
        self.assertEqual(rows[-1]["stage"], "检查完成")
        for value in (WIFI, SERIAL, TOKEN, "private-error", "a" * 64, "private-revision"):
            self.assertNotIn(value, str(rows))
        return [row for row in rows if row["state"] == "recorded"]

    def test_wireless_result_classes_are_sanitized_and_do_not_prove_connection(self):
        for reply, expected in (("unauthorized", "尚未授权"), ("failed to authenticate", "认证失败"),
                                ("connection refused", "连接被拒绝"), ("timed out", "连接超时"),
                                ("no route to host", "无路由"), ("unreachable", "网络不可达"),
                                ("failed", "连接失败"), ("cannot", "无法连接"),
                                ("connected to", "已连接待核验身份"), ("unexpected", "返回结果待核验")):
            candidate = (wireless.TLS_SERVICE, 5037, WIFI, SERIAL)
            with self.subTest(reply=reply), patch.object(wireless, "auto_services", return_value=[candidate]), \
                 patch.object(wireless, "via", return_value=f"{reply} {WIFI} private-error {TOKEN}") as via, \
                 patch.object(wireless, "peers", return_value=[]), patch.object(wireless.time, "sleep"), \
                 patch.object(wireless, "recover_paired_tls", return_value=None):
                rows = self.status(lambda: self.assertIsNone(wireless.auto_route(TOKEN, {5037: []}, True)))
                via.assert_called_once_with(5037, "connect", WIFI)
                self.assertEqual([r["code"] for r in rows], ["WIFI_DIAGNOSTIC"])
                self.assertIn("加密候选 1", rows[0]["message"])
                self.assertIn("加密通道：" + expected, rows[0]["message"])

    def test_wireless_command_exceptions_do_not_leak_command_or_stderr(self):
        for error, expected in (
            (subprocess.CalledProcessError(1, TOKEN, stderr=b"private-error unreachable"), "无线命令返回失败"),
            (subprocess.TimeoutExpired(WIFI, 12), "无线查询超时"),
            (OSError("private-error"), "无线查询系统调用失败"),
        ):
            with self.subTest(error=error), patch.object(wireless, "auto_services", return_value=[(wireless.TLS_SERVICE, 5037, WIFI, SERIAL)]), \
                 patch.object(wireless, "via", side_effect=error), patch.object(wireless, "recover_paired_tls", return_value=None):
                rows = self.status(lambda: self.assertIsNone(wireless.auto_route(TOKEN, {5037: []}, True)))
                self.assertIn(expected, rows[0]["message"])
                if isinstance(error, subprocess.CalledProcessError):
                    self.assertIn("加密通道网络不可达", rows[0]["message"])

    def test_pairing_receipt_reports_presence_without_credential_or_revision(self):
        peer = dict(headsetToken=TOKEN, token="a" * 64)
        for result, revision, reason in ((0, "", "助手回执检查"), (1, "", "回执版本检查"),
                                         (1, "private-revision", "")):
            with self.subTest(result=result, revision=revision), patch.object(wireless, "verify_auto_peer", return_value="B3110"), \
                 patch.object(wireless, "certificate_pin", return_value=TOKEN), patch.object(wireless, "companion_sleeping", return_value=False), \
                 patch.object(wireless, "pairing_receipt", return_value=(result, revision)) as receipt, \
                 patch.object(wireless, "supports_wireless_setup", return_value=True), patch.object(wireless, "companion_state", return_value="ready"):
                rows = self.status(lambda: self.assertEqual(wireless.pairing_status(TOKEN, 5037, WIFI, peer), int(bool(revision))))
                receipt.assert_called_once()
                self.assertEqual([r["code"] for r in rows], ["PAIR_DIAGNOSTIC"])
                text = rows[0]["message"]
                self.assertIn("收到有效结果 " + ("是" if result else "否"), text)
                self.assertIn("含版本 " + ("是" if revision else "否"), text)
                if reason:
                    self.assertIn(reason, text)
                else:
                    self.assertNotIn("未通过", text)

    def test_nested_and_failed_status_queries_restore_parent_observations(self):
        def failed(*args, **kwargs):
            wireless._observe("PAIR", "内部失败")
            raise RuntimeError("private-error")
        def parent():
            wireless._observe("WIFI", "外层检查")
            inner = self.status(lambda: wireless._observe("AUTO", "内部重连"))
            self.assertEqual([r["code"] for r in inner], ["AUTO_DIAGNOSTIC"])
            with patch.object(wireless, "_run", side_effect=failed), self.assertRaises(RuntimeError):
                wireless.run("status")
            wireless._observe("WIFI", "外层检查")
            wireless._observe("WIFI", "继续检查")
        rows = self.status(parent)
        self.assertEqual([r["code"] for r in rows], ["WIFI_DIAGNOSTIC"])
        self.assertEqual(rows[0]["message"].count("外层检查"), 1)
        self.assertIn("继续检查", rows[0]["message"])
        self.assertEqual(self.status(lambda: None), [])
