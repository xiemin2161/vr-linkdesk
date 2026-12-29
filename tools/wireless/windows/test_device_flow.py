"""Windows 五步设备流程状态模型测试。"""
from pathlib import Path
import sys
import unittest


sys.path.insert(0, str(Path(__file__).resolve().parent))
import device_flow


TOKEN = "a" * 64


def status(**overrides):
    value = {
        "usb": True,
        "usbHint": "",
        "online": False,
        "token": TOKEN,
        "autoToken": TOKEN,
        "enrolled": False,
        "live": True,
        "pairingVerified": False,
        "wifiPairingRevoked": False,
        "wirelessPrepared": False,
        "headsetWirelessReady": False,
        "headsetWifiEnabled": None,
        "autoEnabled": False,
        "autoPending": False,
    }
    value.update(overrides)
    return value


def by_id(view, key):
    return next(item for item in view["steps"] if item["id"] == key)


class WindowsDeviceFlowTests(unittest.TestCase):
    def test_restart_then_manual_assistant_open_without_usb(self):
        saved = status(usb=False, live=False, token="", enrolled=True, autoEnabled=True,
                       wirelessPrepared=True, endpoint="192.0.2.10:34123")
        peer = dict(paired=True, online=False, headsetToken=TOKEN)
        waiting = device_flow.describe(saved, peer)
        self.assertEqual(by_id(waiting, "wireless")["brief"], "头显端：打开头显助手，确认无线调试已开启。")
        self.assertFalse(by_id(waiting, "connect")["enabled"])
        peer.update(online=True, wirelessEnabled=True, wirelessReady=True)
        ready = device_flow.describe(saved, peer)
        self.assertEqual(by_id(ready, "wireless")["label"], "已开启")
        self.assertFalse(ready["wifi"]["connected"])
        connected = device_flow.describe(dict(saved, online=True, token=TOKEN), peer)
        self.assertTrue(connected["wifi"]["connected"])
        self.assertEqual(by_id(connected, "auto")["label"], "已开启")
        self.assertFalse(by_id(connected, "usb")["brief"])

    def test_repeated_pair_reboot_and_revoke_cycle(self):
        for generation in range(10):
            with self.subTest(generation=generation):
                direct = dict(paired=True, online=True, headsetToken=TOKEN,
                              pairingGeneration=str(generation))
                state = status(online=True, pairingVerified=True, wirelessPrepared=True,
                               autoEnabled=True, enrolled=True)
                linked = device_flow.describe(state, direct)
                self.assertTrue(linked["pair"]["hasPairing"] and linked["wifi"]["connected"] and linked["auto"]["enabled"])
                for usb in (False, True, False):
                    offline = device_flow.describe(dict(state, usb=usb), dict(direct, online=False))
                    self.assertEqual(offline["pair"]["assistant"], "未连接")
                    self.assertTrue(offline["wifi"]["connected"])
                reboot = device_flow.describe(dict(state, token="", autoToken="", online=False, usb=False),
                                               dict(direct, online=False))
                self.assertEqual(by_id(reboot, "pair")["label"], "已配对")
                self.assertEqual(by_id(reboot, "wireless")["label"], "状态未知")
                self.assertFalse(by_id(reboot, "usb")["brief"])
                self.assertIn("打开头显助手", by_id(reboot, "wireless")["brief"])
                self.assertIn("头显重启后", by_id(reboot, "auto")["headset"])
                self.assertTrue(reboot["auto"]["canRetry"])
                revoked = device_flow.describe(dict(state, wifiPairingRevoked=True), direct)
                self.assertTrue(device_flow.can_run(revoked, "pair", TOKEN))
                self.assertFalse(revoked["wifi"]["connected"])
                rebound = device_flow.describe(state, dict(direct, pairingGeneration=str(generation + 1)))
                self.assertNotEqual(linked["fingerprint"], rebound["fingerprint"])

    def test_wrong_device_never_reports_connected(self):
        view = device_flow.describe(status(online=True, pairingVerified=True),
                                    dict(paired=True, online=True, headsetToken="other"))
        self.assertFalse(view["wifi"]["connected"])

    def test_assistant_connection_uses_running_app_and_current_verified_route(self):
        peer = dict(paired=True, online=False, headsetToken=TOKEN)
        for connected in (status(companionRunning=True),
                          status(usb=False, autoToken="", online=True, enrolled=True,
                                 pairingVerified=True, companionRunning=True)):
            for operation in ("", "repair-companion", "check-companion", "update-companion"):
                self.assertEqual(device_flow.describe(connected, peer, operation=operation)["pair"]["assistant"],
                                 "已连接")
            self.assertEqual(device_flow.describe(dict(connected, companionRunning=False), peer)["pair"]["assistant"],
                             "未连接")
            self.assertEqual(device_flow.describe(connected, dict(peer, headsetToken="other"))["pair"]["assistant"],
                             "未连接")
            self.assertEqual(device_flow.describe(dict(connected, wifiPairingRevoked=True), peer)["pair"]["assistant"],
                             "未连接")
            self.assertEqual(device_flow.describe(dict(connected, companionRunning=None),
                                                  dict(peer, online=True))["pair"]["assistant"], "已连接")
        self.assertEqual(device_flow.describe(status(usb=False, online=False, companionRunning=True),
                                              dict(peer, online=True))["pair"]["assistant"], "未连接")

    def test_assistant_connection_accepts_current_usb_receipt_when_process_probe_is_unknown(self):
        state = status(pairingVerified=True, companionRunning=None)
        peer = dict(paired=True, online=False, usbPairingVerified=True, headsetToken=TOKEN)
        self.assertTrue(device_flow.companion_connected(state, peer))
        self.assertEqual(device_flow.describe(state, peer)["pair"]["assistant"], "已连接")
        for update in (dict(usb=False), dict(companionRunning=False), dict(wifiPairingRevoked=True)):
            self.assertFalse(device_flow.companion_connected(dict(state, **update), peer))
        for update in (dict(usbPairingVerified=False), dict(headsetToken="other"),
                       dict(awaitingConfirmation=True), dict(paired=False)):
            self.assertFalse(device_flow.companion_connected(state, dict(peer, **update)))

    def test_specific_failures_outrank_generic_summary_and_unrelated_steps(self):
        rows = [dict(task="设备连接状态", state="failed", code="USB_QUERY_FAILED", stage="发现", message="无法读取"),
                dict(state="succeeded", code="WIFI_DISCONNECTED"),
                dict(state="failed", code="TASK_FAILED", stage="结束", message="失败")]
        self.assertEqual(device_flow.log_steps(rows), ["usb"])
        self.assertEqual(device_flow.failure_summary(rows), "发现 · 无法读取")
        for title, code, key in (("准备头显无线调试", "WIFI_PREPARE_FAILED", "pair"),
                                 ("断开无线连接", "AUTO_PAUSED", "connect"),
                                 ("启用自动开启", "HEADSET_WIRELESS_AUTO_PREFERENCE_ON__SAVED", "wireless"),
                                 ("连接电脑", "HEADSET_COMPLETED", "assistant"),
                                 ("查看帮助", "HEADSET_COMPLETED", "")):
            self.assertEqual(device_flow.log_steps([dict(task=title, state="failed", code=code)]),
                             [key] if key else [])

    def test_diagnostic_export_excludes_private_text_and_ids(self):
        rows = [dict(task="测试", category="连接与配对", state="failed", code="WIFI_CONNECT_FAILED",
                     message="192.0.2.1 ABC123 AA:BB:CC:DD:EE:FF", taskId="private", elapsedMs=420)]
        self.assertEqual(device_flow.log_steps(rows), ["connect"])
        self.assertEqual(device_flow.diagnostic_report(rows), "失败　WIFI_CONNECT_FAILED　420 毫秒")
        self.assertNotIn("SECRET123", device_flow.diagnostic_report([dict(rows[0], code="SECRET123")]))

    def test_export_only_recognized_usb_diagnostic_summary(self):
        summary = "识别版本 101；调试服务 2；在线 1；设备 1 型号 太空旗舰；原因 04 传输标识重复"
        row = dict(state="recorded", stage="USB 诊断", code="USB_DIAGNOSTIC", message=summary,
                   elapsedMs=45, taskId="private", action="192.0.2.1")
        self.assertEqual(device_flow.diagnostic_report([row]), "记录　USB_DIAGNOSTIC　45 毫秒　" + summary)
        for suffix in ("192.0.2.1", "设备 12345", "AA:BB:CC:DD:EE:FF", "AB123", "\n", "测" * 1024):
            self.assertEqual(device_flow.diagnostic_report([dict(row, message=summary + suffix)]),
                             "记录　USB_DIAGNOSTIC　45 毫秒")
        for update in (dict(stage="检查"), dict(state="failed"), dict(code="USB_QUERY_FAILED"),
                       dict(message="用户自定义文本")):
            candidate = dict(row, **update)
            self.assertNotIn(candidate["message"], device_flow.diagnostic_report([candidate]))

    def test_all_diagnostic_kinds_include_version_and_only_whole_known_models(self):
        for code, stage in device_flow.DIAGNOSTIC_STAGES.items():
            row = dict(state="recorded", stage=stage, code=code, elapsedMs=13)
            for model in ("B3110", "A7H10EYE", "PICO4ULTRAENTERPRISE", "QUEST3S", "NEO3"):
                message = f"识别版本 101；设备 1 型号 {model}；型号 {model}"
                report = device_flow.diagnostic_report([dict(row, message=message)], "0.101.0")
                self.assertEqual(report.splitlines(), ["VR LinkDesk 0.101.0 · Windows", f"记录　{code}　13 毫秒　{message}"])
            for model in ("PB3110", "B3110X", "B3110000", "B3110私有", "识别B3110"):
                message = f"识别版本 101；型号 {model}"
                self.assertNotIn(model, device_flow.diagnostic_report([dict(row, message=message)]))

    def test_diagnostic_summary_does_not_redirect_log_navigation(self):
        rows = [dict(task="设备连接状态", state="succeeded", code="WIFI_CONNECTED"),
                dict(state="recorded", code="USB_DIAGNOSTIC"),
                dict(state="succeeded", code="CONNECTION_CHECKED")]
        self.assertEqual(device_flow.log_steps(rows), ["connect"])
        self.assertEqual(device_flow.log_steps([dict(code="SETUP_DIAGNOSTIC")]), ["wireless"])

    def test_reboot_waits_for_service_unless_paused(self):
        for paused, label in ((False, "已开启，等待重连"), (True, "已暂停")):
            view = device_flow.describe(status(usb=False, autoEnabled=True, autoPending=True, autoPaused=paused))
            self.assertEqual(by_id(view, "auto")["label"], label)

    def test_multiple_headsets_require_selection_without_replugging(self):
        state = status(usb=False, token="", autoToken="", usbChoices=[
            {"token": "a", "model": "B3110", "serial": "example-1"},
            {"token": "b", "model": "B3110", "serial": "example-2"},
        ])
        flow = device_flow.describe(state)
        step = by_id(flow, "usb")
        self.assertEqual(step["label"], "待选择头显")
        self.assertIn("选择头显", step["desktop"])
        self.assertNotIn("开发者模式", step["headset"])
        self.assertFalse(by_id(flow, "pair")["enabled"])
        self.assertNotIn("example-1", repr(flow))

    def test_companion_version_source_is_live_paired_and_matching(self):
        status = dict(token="A", online=True, enrolled=True, pairingVerified=True, companionVersion="0.98.0")
        direct = dict(paired=True, online=True, headsetToken="A", companionVersion="0.98.1")
        read = device_flow.companion_version
        self.assertEqual(read(status, direct), "0.98.1")
        self.assertEqual(read({}, direct), "0.98.1")
        self.assertEqual(read(status, dict(direct, online=False)), "0.98.0")
        self.assertEqual(read(status, {}), "0.98.0")
        self.assertEqual(read(dict(status, usb=True, autoToken="A", online=False), {}), "0.98.0")
        for invalid in (None, "", 12, "1.0", "1234.5.1", "1.2222.3", "1.2.3333", "0.9.0\\n帮助", "not-a-version"):
            self.assertEqual(read(status, dict(direct, companionVersion=invalid)), "0.98.0")
        for state, peer in ((dict(status, wifiPairingRevoked=True), direct),
                            (dict(status, usb=True, autoToken="B"), direct),
                            (dict(status, usb=True, token="B", autoToken="A"), direct),
                            (dict(status, enrolled=False), dict(direct, online=False)),
                            (dict(status, pairingVerified=False), dict(direct, online=False)),
                            (dict(status, wifiVerificationPending=True), dict(direct, online=False)),
                            (dict(status, wifiVerificationPending=True), {}),
                            (dict(status, token="B"), direct), (status, dict(direct, paired=False)),
                            (dict(status, online=False), dict(direct, online=False)),
                            (dict(status, pairingVerified=False), {}),
                            ({}, dict(direct, headsetToken="")), ({}, {})):
            self.assertEqual(read(state, peer), "")

    def test_identity_uses_only_confirmed_fields(self):
        self.assertEqual(device_flow.identity_values(None),
                         dict(manufacturer="未知", brand="未知", model="未知", serial="未知", systemVersion="未知"))
        self.assertEqual(device_flow.identity_values({"systemVersion": "PICO OS 6.3.3"})["systemVersion"],
                         "PICO OS 6.3.3")
        self.assertEqual(device_flow.identity_values({"serial": "  DE\nMO ", "token": "secret"})["serial"],
                         "DE MO")
        self.assertFalse(device_flow.usb_choices({"usbChoices": [None, {}, {"token": ""}]}))

    def test_package_manifest_includes_windows_and_backend_flow_models(self):
        project = Path(__file__).resolve().parents[3]
        source = (project / "tools/wireless/windows/build.py").read_text(encoding="utf-8")
        for packaged in ('src/"device_flow.py"', 'root/"tools/deploy/device_flow_model.py"'):
            self.assertIn(packaged, source)

    def test_brief_instructions_follow_usb_and_pairing(self):
        def shown(s, d=None):
            return {item["id"]:item["brief"] for item in device_flow.describe(s,d)["steps"] if item["brief"]}
        self.assertEqual(shown({}), {})
        self.assertEqual(shown({"usb":False}), {"usb":"电脑端：连接 USB 数据线。"})
        self.assertEqual(shown({"usb":False,"usbHint":"USB 调试尚未授权"}), {"usb":"头显端：点击「允许」。"})
        self.assertEqual(shown(status()), {"pair":"电脑端：点击「配对」。\n头显端：确认电脑并同意配对。"})
        ready = status(pairingVerified=True,wirelessPrepared=True,headsetWifiEnabled=False)
        self.assertEqual(shown(ready, {"paired":True}), {
            "wireless":"头显端：点击「开启无线调试」。"})
        linked = dict(paired=True, online=True, headsetToken=TOKEN,
                      pairingGeneration="g1")
        ready.update(online=True, headsetWirelessReady=True)
        self.assertEqual(shown(ready, linked), {"auto":"电脑端：点击「开启自动重连」。"})
        self.assertEqual(shown(dict(ready,autoEnabled=True), linked), {})

    def test_every_step_has_both_desktop_and_headset_guidance(self):
        view = device_flow.describe(status())
        self.assertEqual([item["number"] for item in view["steps"]], [1, 2, 3, 4, 5])
        self.assertEqual([item["id"] for item in view["steps"]], ["usb", "pair", "wireless", "connect", "auto"])
        for item in view["steps"]:
            with self.subTest(step=item["id"]):
                self.assertIn("电脑端：", item["hint"])
                self.assertIn("头显端：", item["hint"])
                self.assertTrue(item["desktop"])
                self.assertTrue(item["headset"])
                self.assertEqual(item["hint"], f"电脑端：{item['desktop']}\n头显端：{item['headset']}")

    def test_desktop_has_no_enable_wireless_debugging_action(self):
        for state in ({}, status(), status(pairingVerified=True, wirelessPrepared=True)):
            view = device_flow.describe(state, {"paired": True})
            for item in view["steps"]:
                self.assertNotIn(item["action"], ("on", "enable"))
                self.assertNotIn(item["button"], ("开启无线调试", "立即开启"))

    def test_usb_only_allows_pairing_but_not_wifi_or_auto(self):
        view = device_flow.describe(status())
        self.assertEqual(by_id(view, "usb")["label"], "已连接")
        pairing = by_id(view, "pair")
        self.assertEqual((pairing["action"], pairing["button"], pairing["enabled"]),
                         ("pair", "配对", True))
        self.assertFalse(by_id(view, "connect")["enabled"])
        self.assertFalse(by_id(view, "auto")["enabled"])
        self.assertIn("第 2 步", by_id(view, "connect")["desktop"])

    def test_pairing_survives_backend_status_without_direct_session_snapshot(self):
        view = device_flow.describe(status(pairingVerified=True))
        pairing = by_id(view, "pair")
        self.assertEqual(pairing["label"], "已配对，待准备")
        self.assertEqual((pairing["action"], pairing["button"], pairing["enabled"]),
                         ("prepare", "准备无线调试", True))
        self.assertIn("准备无线调试", pairing["desktop"])

    def test_prepared_without_headset_wireless_keeps_connect_disabled(self):
        view = device_flow.describe(
            status(pairingVerified=True, wirelessPrepared=True, headsetWifiEnabled=False),
            {"paired": True},
        )
        self.assertEqual(by_id(view, "pair")["button"], "解除配对")
        self.assertEqual(by_id(view, "wireless")["label"], "未开启")
        self.assertEqual(by_id(view, "connect")["label"], "未连接")
        self.assertFalse(by_id(view, "connect")["enabled"])
        self.assertIn("开启无线调试", by_id(view, "wireless")["headset"])

    def test_already_enabled_headset_is_detected_without_reopening_wireless_debugging(self):
        for paired in (False, True):
            with self.subTest(paired=paired):
                view = device_flow.describe(
                    status(
                        pairingVerified=paired,
                        wirelessPrepared=paired,
                        headsetWifiEnabled=True,
                        headsetWirelessReady=True,
                    ),
                    {"paired": paired},
                )
                wireless = by_id(view, "wireless")
                self.assertEqual(wireless["label"], "已开启")
                self.assertTrue(wireless["active"])
                self.assertIn("保持头显无线调试为「已开启」", wireless["headset"])
                self.assertEqual(by_id(view, "connect")["enabled"], paired)

    def test_live_direct_probe_recovers_stale_backend_switch_state(self):
        view = device_flow.describe(
            status(pairingVerified=True, wirelessPrepared=True, headsetWifiEnabled=False),
            {"paired": True, "online": True, "wirelessEnabled": True, "wirelessReady": True},
        )
        self.assertEqual(by_id(view, "wireless")["label"], "已开启")
        self.assertTrue(by_id(view, "connect")["enabled"])

    def test_direct_switch_without_live_probe_is_not_reported_as_ready(self):
        view = device_flow.describe(
            status(pairingVerified=True, wirelessPrepared=True, headsetWifiEnabled=True),
            {"paired": True, "online": True, "wirelessEnabled": True, "wirelessReady": False},
        )
        self.assertEqual(by_id(view, "wireless")["label"], "正在开启")
        self.assertFalse(by_id(view, "connect")["enabled"])

    def test_ready_headset_enables_connect_only_after_preparation(self):
        view = device_flow.describe(
            status(pairingVerified=True, wirelessPrepared=True, headsetWirelessReady=True),
            {"paired": True},
        )
        connect = by_id(view, "connect")
        self.assertEqual((connect["label"], connect["action"], connect["button"], connect["enabled"]),
                         ("可连接", "connect", "连接", True))
        self.assertFalse(by_id(view, "auto")["enabled"])
        self.assertIn("同一个 Wi-Fi", connect["headset"])

    def test_connected_wifi_is_required_before_auto_reconnect(self):
        view = device_flow.describe(
            status(
                online=True,
                pairingVerified=True,
                wirelessPrepared=True,
                headsetWirelessReady=True,
            ),
            {"paired": True},
        )
        connect = by_id(view, "connect")
        self.assertEqual((connect["label"], connect["action"], connect["button"]),
                         ("已连接", "disconnect", "断开连接"))
        auto = by_id(view, "auto")
        self.assertEqual((auto["action"], auto["button"], auto["enabled"]),
                         ("auto-on", "开启自动重连", True))

    def test_auto_reconnect_off_keeps_wifi_and_headset_rules(self):
        view = device_flow.describe(
            status(
                online=True,
                pairingVerified=True,
                wirelessPrepared=True,
                headsetWirelessReady=True,
                autoEnabled=True,
            ),
            {"paired": True},
        )
        auto = by_id(view, "auto")
        self.assertEqual((auto["label"], auto["action"], auto["button"], auto["enabled"]),
                         ("已开启", "auto-off", "关闭自动重连", True))
        self.assertIn("不会断开当前 Wi-Fi", auto["desktop"])
        self.assertIn("头显重启后，请手动打开头显助手。若无线调试未开启，点击「开启无线调试」。", auto["headset"])
        self.assertEqual(by_id(view, "connect")["action"], "disconnect")

    def test_awaiting_confirmation_disables_duplicate_pair_click(self):
        view = device_flow.describe(status(), {"paired": False, "awaitingConfirmation": True})
        pairing = by_id(view, "pair")
        self.assertEqual((pairing["label"], pairing["button"], pairing["enabled"], pairing["loading"]),
                         ("等待确认", "配对", False, True))
        self.assertIn("同意配对", pairing["headset"])

    def test_other_paired_headset_never_reuses_current_usb_permissions(self):
        view = device_flow.describe(status(), {"paired": True, "headsetToken": "b" * 64})
        self.assertEqual(by_id(view, "pair")["label"], "未配对")
        self.assertEqual(by_id(view, "pair")["action"], "pair")
        self.assertFalse(by_id(view, "pair")["enabled"])
        self.assertIn("解除配对", by_id(view, "pair")["desktop"])
        self.assertTrue(by_id(device_flow.describe(status(), {"paired": False}), "pair")["enabled"])
        self.assertFalse(by_id(view, "connect")["enabled"])
        self.assertFalse(by_id(view, "auto")["enabled"])

    def test_revoked_pairing_allows_repair_but_disables_connective_actions(self):
        view = device_flow.describe(
            status(
                pairingVerified=True,
                wifiPairingRevoked=True,
                wirelessPrepared=True,
                headsetWirelessReady=True,
                autoEnabled=True,
            ),
            {"paired": True},
        )
        pairing = by_id(view, "pair")
        self.assertEqual(pairing["label"], "配对已失效")
        self.assertEqual((pairing["action"], pairing["button"], pairing["enabled"]),
                         ("pair", "重新配对", True))
        self.assertIn("重新配对", pairing["desktop"])
        self.assertIn("重新配对", pairing["headset"])
        for key in ("connect", "auto"):
            self.assertFalse(by_id(view, key)["enabled"], key)

    def test_revoked_pairing_waits_while_headset_confirmation_is_pending(self):
        view = device_flow.describe(
            status(wifiPairingRevoked=True),
            {"paired": False, "awaitingConfirmation": True},
        )
        pairing = by_id(view, "pair")
        self.assertEqual(pairing["label"], "等待确认")
        self.assertEqual((pairing["button"], pairing["enabled"], pairing["loading"]),
                         ("重新配对", False, True))

    def test_in_flight_actions_keep_button_copy_and_show_progress(self):
        cases = (
            ("prepare", "pair", "正在准备", "准备无线调试",
             status(pairingVerified=True, wirelessPrepared=False), {"paired": True}),
            ("connect", "connect", "正在连接", "连接",
             status(pairingVerified=True, wirelessPrepared=True,
                    headsetWirelessReady=True), {"paired": True}),
            ("disconnect", "connect", "正在断开", "断开连接",
             status(online=True, pairingVerified=True, wirelessPrepared=True,
                    headsetWirelessReady=True), {"paired": True}),
            ("auto-on", "auto", "正在开启", "开启自动重连",
             status(online=True, pairingVerified=True, wirelessPrepared=True,
                    headsetWirelessReady=True), {"paired": True}),
            ("auto-off", "auto", "正在关闭", "关闭自动重连",
             status(online=True, pairingVerified=True, wirelessPrepared=True,
                    headsetWirelessReady=True, autoEnabled=True), {"paired": True}),
        )
        for operation, key, label, button, current, direct in cases:
            with self.subTest(operation=operation):
                view = device_flow.describe(current, direct, operation=operation)
                item = by_id(view, key)
                self.assertEqual(item["label"], label)
                self.assertEqual(item["button"], button)
                self.assertTrue(item["loading"])
                self.assertFalse(item["enabled"])

    def test_can_run_rejects_stale_target_and_disabled_step(self):
        ready = status(
            pairingVerified=True,
            wirelessPrepared=True,
            headsetWirelessReady=True,
        )
        view = device_flow.describe(ready, {"paired": True})
        self.assertTrue(device_flow.can_run(view, "connect", TOKEN))
        self.assertFalse(device_flow.can_run(view, "connect", "b" * 64))
        self.assertFalse(device_flow.can_run(view, "auto-on", TOKEN))
        self.assertFalse(device_flow.can_run(view, "enable", TOKEN))

    def test_fingerprint_changes_when_meaningful_state_changes(self):
        first = device_flow.describe(status(), {"paired": False})
        second = device_flow.describe(
            status(pairingVerified=True, wirelessPrepared=True),
            {"paired": True},
        )
        self.assertNotEqual(first["fingerprint"], second["fingerprint"])

    def test_usb_debugging_status_and_device_specific_setup_guidance(self):
        space_pro = device_flow.describe(status(
            usb=False, model="PICO Space Pro", vendor="pico",
            usbDebuggingEnabled=False,
        ))
        step = by_id(space_pro, "usb")
        self.assertEqual(step["label"], "未连接")
        self.assertEqual(step["usbDebuggingStatus"], "USB 调试未开启")
        self.assertIn("设置 → 系统 → 关于本机", step["headset"])
        self.assertIn("软件版本号", step["headset"])
        self.assertIn("7 次", step["headset"])

        quest = device_flow.describe(status(
            usb=False, model="Quest 3", vendor="quest",
            usbDebuggingEnabled=False,
        ))
        self.assertIn("Meta Horizon", by_id(quest, "usb")["headset"])
        self.assertIn("开发者模式", by_id(quest, "usb")["headset"])
        self.assertIn("设置 → 开发者", by_id(quest, "usb")["headset"])
        self.assertIn("MTP Notification", by_id(quest, "usb")["headset"])
        self.assertNotIn("设置 → 系统 → 开发者", by_id(quest, "usb")["headset"])

        live = device_flow.describe(status(
            usb=False, model="PICO 4", usbDebuggingEnabled=True,
        ), {"paired": True, "usbDebuggingEnabled": True})
        self.assertEqual(by_id(live, "usb")["usbDebuggingStatus"], "USB 调试已开启")
        self.assertIn("无需重复设置", by_id(live, "usb")["headset"])

    def test_unreadable_usb_debugging_setting_is_unknown_not_assumed_enabled(self):
        view = device_flow.describe(status(
            usb=True, model="PICO Space Pro", vendor="pico",
            usbDebuggingEnabled=None,
        ))
        step = by_id(view, "usb")
        self.assertEqual(step["label"], "已连接")
        self.assertEqual(step["usbDebuggingStatus"], "USB 调试状态未知")
        self.assertIn("设置 → 系统 → 关于本机", step["headset"])
        self.assertIn("软件版本号", step["headset"])
        self.assertIn("7 次", step["headset"])

    def test_friendly_error_unifies_old_and_permission_copy(self):
        self.assertEqual(
            device_flow.friendly_error("请先在头显助手点击「立即开启」后重试。"),
            "请先在头显助手点击「开启无线调试」后重试。",
        )
        self.assertIn(
            "第 2 步配对准备",
            device_flow.friendly_error("当前 Wi-Fi 尚未完成授权，请检查。"),
        )
        self.assertIn(
            "第 2 步配对准备",
            device_flow.friendly_error("当前没有无线调试权限。"),
        )


if __name__ == "__main__":
    unittest.main()


class InstructionLayoutTests(unittest.TestCase):
    def test_record_detail_height_is_bounded_and_scroll_position_survives_refresh(self):
        import ast
        from types import SimpleNamespace
        from unittest.mock import MagicMock
        source = Path(__file__).with_name("assistant.py")
        cls = next(n for n in ast.parse(source.read_text(encoding="utf-8")).body
                   if isinstance(n, ast.ClassDef) and n.name == "Assistant")
        render = next(n for n in cls.body if getattr(n, "name", None) == "render_records")
        for measured, expected in ((90, 90), (1000, 260)):
            with self.subTest(measured=measured):
                card, detail = MagicMock(), MagicMock()
                card.GetSizer.return_value.CalcMin.return_value.height = 340
                detail.GetSizer.return_value.CalcMin.return_value.height = measured
                previous = MagicMock()
                previous.GetViewStart.return_value = (0, 5)
                entry = {"events": [{"taskId": "test"}]}
                frame = MagicMock(entries=[entry], FromDIP=lambda n: n,
                                  record_filter="全部", log_result=None,
                                  expanded_records={"test"}, record_detail_views={"test": previous})
                frame.history.ClientSize.width = 500
                frame.record_category.return_value = "应用管理"
                frame.saved_application.return_value = None
                frame.task_record_contents.return_value = ("任务", "日期", ["耗时 1 秒", "长日志"], "succeeded", None)
                wx = MagicMock()
                labels = MagicMock()
                scope = dict(wx=wx, RoundedSurface=lambda *a, **k: card,
                             DeviceScroller=lambda *a, **k: detail, DeskLabel=labels,
                             DeskButton=MagicMock(), desk_font=MagicMock(), icon_bitmap=MagicMock(),
                             GLYPHS={"checkmark.circle": "", "chevron.down": ""},
                             device_flow=SimpleNamespace(failure_summary=lambda rows: ""),
                             CONTROL_TEXT_SIZE=13, ROW_ICON_SIZE=18, scroll_contents=MagicMock())
                exec(compile(ast.Module(body=[render], type_ignores=[]), str(source), "exec"), scope)
                scope["render_records"](frame)
                detail.SetMinSize.assert_called_once_with((1, expected))
                detail.Scroll.assert_called_once_with(0, 5)
                card.SetMinSize.assert_called_once_with((472, 340))
                self.assertEqual(frame.record_detail_views, {"test": detail})
                labels.assert_called_with(detail, style=wx.ST_NO_AUTORESIZE)
                frame.wrap_record_label.assert_called_with(labels.return_value, "长日志", 402)

    def test_record_label_minimum_height_matches_wrapped_paint_lines(self):
        import ast
        from unittest.mock import MagicMock
        source = Path(__file__).with_name("assistant.py")
        cls = next(n for n in ast.parse(source.read_text(encoding="utf-8")).body
                   if isinstance(n, ast.ClassDef) and n.name == "Assistant")
        method = next(n for n in cls.body if getattr(n, "name", None) == "wrap_record_label")
        wx, label, wrap = MagicMock(), MagicMock(), MagicMock(return_value="长文本\n换行\n第三行")
        wx.ClientDC.return_value.GetCharHeight.return_value = 20
        label.FromDIP.side_effect = lambda n: n * 2
        scope = dict(wx=wx, wordwrap=wrap)
        exec(compile(ast.Module(body=[method], type_ignores=[]), str(source), "exec"), scope)
        scope["wrap_record_label"](label, "长文本换行第三行", 160)
        wrap.assert_called_once_with("长文本换行第三行", 160, wx.ClientDC.return_value, breakLongWords=True)
        label.SetLabelText.assert_called_once_with("长文本\n换行\n第三行")
        label.SetMinSize.assert_called_once_with((1, 64))

    def test_record_filter_repaints_gap_and_preserves_scroll_on_refresh(self):
        import ast
        from unittest.mock import MagicMock, call
        source = Path(__file__).with_name("assistant.py")
        cls = next(n for n in ast.parse(source.read_text(encoding="utf-8")).body
                   if isinstance(n, ast.ClassDef) and n.name == "Assistant")
        methods = [n for n in cls.body if getattr(n, "name", None) in
                   ("render_records", "select_record_filter", "select_connection_log")]
        scope = dict(wx=MagicMock(), icon_bitmap=MagicMock(), GLYPHS={"clock": ""},
                     DeskLabel=MagicMock(), desk_font=MagicMock())
        exec(compile(ast.Module(body=methods, type_ignores=[]), str(source), "exec"), scope)
        frame = MagicMock(entries=[], FromDIP=lambda n: n)
        frame.history.ClientSize.width = 760
        frame.render_records = scope["render_records"].__get__(frame)
        frame.select_record_filter = scope["select_record_filter"].__get__(frame)
        page = frame.history.GetParent.return_value
        for _ in range(3):
            frame.select_record_filter("连接与配对")
            scope["select_connection_log"](frame, "connect")
            frame.select_record_filter("全部")
        self.assertEqual(frame.log_steps.Show.call_args_list, [call(True), call(True), call(False)] * 3)
        self.assertEqual(page.method_calls, [
            call.Freeze(), call.Layout(), call.Thaw(), call.Refresh(eraseBackground=True)] * 9)
        self.assertEqual(frame.history.Scroll.call_args_list, [call(0, 0)] * 9)
        frame.render_records()
        self.assertEqual(frame.history.Scroll.call_count, 9)

    def test_usb_lines_and_width_changes(self):
        import ast
        import textwrap
        from types import SimpleNamespace
        from unittest.mock import Mock
        source = Path(__file__).with_name("assistant.py")
        cls = next(n for n in ast.parse(source.read_text()).body if isinstance(n, ast.ClassDef)
                   and n.name == "DeviceInstruction")
        method = next(n for n in cls.body if getattr(n, "name", None) == "reflow")
        dc = Mock()
        dc.GetCharHeight.return_value = 16
        scope = dict(wx=SimpleNamespace(ClientDC=lambda _: dc),
                     wordwrap=lambda line, width, _: textwrap.fill(line, width // 10))
        exec(compile(ast.Module(body=[method], type_ignores=[]), str(source), "exec"), scope)
        panel = Mock(layout_key=None, FromDIP=lambda n: n, rows=[(Mock(), Mock()), (Mock(), Mock())])
        panel.text = "电脑端：" + "测试" * 12 + "\n头显端：开启 USB\n点击确认"
        for label, _ in panel.rows:
            label.GetCharHeight.return_value = 16
        panel.GetClientSize.return_value.width = 400
        self.assertTrue(scope["reflow"](panel))
        panel.rows[1][1].SetLabelText.assert_called_with("开启 USB\n点击确认")
        panel.rows[0][0].SetSize.assert_called_with(0, 0, 38, 16)
        panel.rows[0][1].SetSize.assert_called_with(46, 0, 354, 16)
        panel.SetMinSize.assert_called_with((1, 55))
        self.assertFalse(scope["reflow"](panel))
        panel.GetClientSize.return_value.width = 146
        self.assertTrue(scope["reflow"](panel))
        panel.SetMinSize.assert_called_with((1, 87))
