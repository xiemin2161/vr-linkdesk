"""Pairing diagnostics must follow the pairing task without changing its terminal result."""
import unittest
from unittest.mock import MagicMock, patch

import direct_session as direct
from direct_session import events, w


class PairDiagnosticTests(unittest.TestCase):
    def setUp(self):
        self.rows = []
        listener = patch.object(events, "deliver", side_effect=self.rows.append)
        listener.start()
        self.addCleanup(listener.stop)
        self.task = events.Task("连接与配对", "电脑与头显配对")
        self.session = object.__new__(direct.Session)
        self.session.pending = {"headsetToken": "private-headset"}
        self.session.pairing_task = self.task

    def diagnostics(self):
        rows = [r for r in self.rows if r["code"] == "PAIR_DIAGNOSTIC"]
        self.assertTrue(rows)
        for r in rows:
            self.assertEqual((r["stage"], r["state"], r["taskId"]), ("配对诊断", "recorded", self.task.id))
            self.assertFalse(r["terminal"])
            self.assertRegex(r["message"], r"^识别版本 101；(?:[一-龥 ；：、]|[0-9]{1,4}(?![0-9])){1,1024}$")
            self.assertLessEqual(len(r["message"]), 1024)
        return [r["message"] for r in rows]

    def test_prepare_receipt_with_and_without_revision(self):
        current = dict(self.session.pending, token="private-secret")
        for revision in ("private-version", ""):
            self.rows.clear()
            with events.bound(self.task), patch.object(w, "verify_auto_peer", return_value="B3110"), \
                 patch.object(direct, "pairing_identity"), patch.object(w, "supports_wireless_setup"), \
                 patch.object(w, "ensure_companion"), patch.object(direct, "identity", return_value=(1, 2, "private-pin")), \
                 patch.object(w, "pairing_receipt", return_value=(2, revision)):
                args = (5037, "private-device", "private-headset", "private-host", current)
                if revision:
                    self.assertEqual(self.session.prepare_pairing(*args)[-1], 2)
                else:
                    with self.assertRaises(RuntimeError):
                        self.session.prepare_pairing(*args)
            messages = self.diagnostics()
            self.assertIn("头显助手准备完成", messages[1])
            self.assertIn("状态码：2；版本标记：" + ("有" if revision else "无"), messages[2])
            if revision:
                self.assertIn("重新配对", messages[-1])

    def test_timeout_and_confirmation_keep_original_terminal(self):
        for online in (True, False, None):
            self.rows.clear()
            s = self.session
            s.pending = {"headsetToken": "private-headset"}
            self.task = s.pairing_task = events.Task("连接与配对", "电脑与头显配对")
            s.deadline = 0 if online is None else float("inf")
            s.bridge = MagicMock()
            s.bridge.status.return_value = {"online": online}
            s.pairing_confirmed_via_usb = MagicMock(return_value=(True, ""))
            s.commit_pairing = MagicMock()
            s.close = MagicMock()
            with patch.object(direct, "HOME", MagicMock()), patch.object(direct, "pairing_identity"), \
                 patch.object(w, "run", return_value=("private-headset", "B3110", 5037, "private-device")), \
                 events.bound(events.Task("连接与配对", "状态刷新")):
                s.advance_pairing("private-headset")
            self.assertIn({True: "局域网确认完成", False: "有线确认完成", None: "等待确认超时"}[online],
                          self.diagnostics()[0])
            self.assertEqual([r["code"] for r in self.rows if r["terminal"]],
                             ["PAIR_CONFIRM_TIMEOUT" if online is None else "TASK_COMPLETED"])

    def test_release_records_only_status_and_revision_presence(self):
        self.session.peer = {"token": "private-secret"}
        with events.bound(self.task), patch.object(w, "run", return_value=("private-headset", "", 5037, "")), \
             patch.object(w, "pairing_status", return_value=1), patch.object(w, "certificate_pin"), \
             patch.object(w, "pairing_receipt", return_value=(1, "private-version")):
            self.assertEqual(self.session.release_headset_pairing("private-headset"), "private-headset")
        self.assertIn("解除配对回执；状态码：1；版本标记：有", self.diagnostics()[0])
