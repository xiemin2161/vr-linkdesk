"""Exercise the companion protocol against a real local TLS listener."""

from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPSConnection
import ipaddress
import json
import os
from pathlib import Path
import shutil
import ssl
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import direct_link

TOKEN = "a" * 64
FILE_ID = "b" * 64
SHARED = {"folder": "收件箱", "files": [{"id": FILE_ID, "name": "头显文件.txt", "size": 3}]}


@unittest.skipUnless(shutil.which("openssl"), "openssl required for the test certificate")
class DirectLinkTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        project = Path(__file__).resolve().parents[2]
        work = Path(os.environ.get("LINKDESK_TEST_WORK", project / ".codex/work/direct-link-tests"))
        work.mkdir(parents=True, exist_ok=True)
        workspace = tempfile.TemporaryDirectory(dir=work)
        cls.addClassCleanup(workspace.cleanup)
        cls.directory = Path(workspace.name)
        cls.cert = cls.directory / "test-cert.pem"
        cls.key = cls.directory / "test-key.pem"
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
             "-subj", "/CN=127.0.0.1", "-keyout", str(cls.key), "-out", str(cls.cert)],
            capture_output=True, check=True)
        cls.context = ssl.create_default_context(cafile=str(cls.cert))
        cls.context.check_hostname = False

    def setUp(self):
        with patch.object(direct_link, "LOCAL_NETWORKS", (ipaddress.IPv4Network("127.0.0.0/8"),)), \
             patch.object(direct_link, "PORT", 0):
            self.bridge = direct_link.Bridge("127.0.0.1", TOKEN, self.cert, self.key)
            self.bridge.start()
        self.port = self.bridge.server.server_port
        self.jobs = ThreadPoolExecutor()
        self.addCleanup(self.jobs.shutdown)
        self.addCleanup(self.bridge.stop)
        delay = patch.object(direct_link, "POLL_SECONDS", .2)
        delay.start()
        self.addCleanup(delay.stop)

    def request(self, method, path, body=None, token=TOKEN, headers=None):
        fields = {"Authorization": "Bearer " + token}
        if headers:
            fields.update(headers)
        if isinstance(body, dict):
            fields["Content-Type"] = "application/json"
            body = json.dumps(body).encode()
        connection = HTTPSConnection("127.0.0.1", self.port, context=self.context, timeout=4)
        try:
            connection.request(method, path, body, fields)
            reply = connection.getresponse()
            return reply.status, reply.read()
        finally:
            connection.close()

    def poll(self, manifest=SHARED):
        status, body = self.request("POST", "/v1/poll", manifest)
        self.assertEqual(status, 200)
        return json.loads(body)["job"]

    def test_retired_wake_requests_cannot_activate_wireless(self):
        status, body = self.request("POST", "/v1/wireless-wake", {})
        self.assertEqual(status, 404)
        self.assertNotIn(b"enableWireless", body)

    def test_headset_logs_authenticated_poll_receipt_and_retry(self):
        from unittest.mock import Mock
        ingest = self.bridge.headset_log_sink = Mock(side_effect=[OSError(), ["accepted"]])
        body = dict(SHARED, headsetLogs=["one"])
        self.bridge.require_single_pairing = True
        headers = {"X-LinkDesk-Pairing": "single"}
        def send(payload):
            status, data = self.request("POST", "/v1/poll", payload, headers=headers)
            self.assertEqual(status, 200)
            return json.loads(data)
        self.assertEqual(self.request("POST", "/v1/poll", body, token="wrong")[0], 401)
        self.assertEqual(self.request("POST", "/v1/poll", body)[0], 403)
        for lines in ([], "bad", ["one"] * 33):
            self.assertNotIn("headsetLogAck", send(dict(SHARED, headsetLogs=lines)))
        ingest.assert_not_called()
        self.assertEqual(send(body)["headsetLogAck"], [])
        self.assertEqual(send(body)["headsetLogAck"], ["accepted"])
        self.bridge.revoke()
        self.assertEqual(self.request("POST", "/v1/poll", body, headers=headers)[0], 401)
        self.assertEqual(ingest.call_count, 2)

    def test_shutdown_receipt_requires_authenticated_disabled_state(self):
        receipts = []
        self.bridge.stop_receipt = receipts.append
        doc = dict(SHARED, wirelessEnabled=False, wirelessAutomatic=False, wirelessStopNonce="1234567890123")
        self.assertNotEqual(self.request("POST", "/v1/poll", doc, token="wrong")[0], 200)
        self.poll(dict(doc, wirelessEnabled=True))
        self.poll(dict(doc, wirelessAutomatic=True))
        self.assertFalse(receipts)
        self.poll(doc)
        self.assertEqual(receipts, ["1234567890123"])

    def test_disconnect_wifi_requires_auth_and_empty_object(self):
        with patch.object(self.bridge, "disconnect_action", return_value={"ok": True}) as action:
            self.assertEqual(self.request("POST", "/v1/disconnect-wifi", {}, token="c" * 64)[0], 401)
            self.assertEqual(self.request("POST", "/v1/disconnect-wifi", {"other": True})[0], 400)
            self.assertEqual(self.request("GET", "/v1/disconnect-wifi")[0], 404)
            status, body = self.request("POST", "/v1/disconnect-wifi", {})
            self.assertEqual((status, json.loads(body)), (200, {"ok": True}))
            action.assert_called_once_with()

    def test_revocation_requires_current_bearer_and_stops_the_session(self):
        def revoke(acknowledge):
            self.bridge.revoke()
            acknowledge()

        self.bridge.revoke_action = revoke
        self.poll()
        path = "/v1/revoke-pairing"
        self.assertEqual(self.request("POST", path, {}, token="c" * 64)[0], 401)
        self.assertEqual(self.request("POST", path, {"other": True})[0], 400)
        self.assertTrue(self.bridge.status()["online"])
        for _ in range(2):
            status, body = self.request("POST", path, {})
            self.assertEqual((status, json.loads(body)), (200, {"ok": True}))
        self.assertFalse(self.bridge.status()["online"])
        self.assertEqual(self.request("POST", "/v1/poll", SHARED)[0], 401)

    def test_single_pairing_listener_blocks_old_poll_but_accepts_revocation(self):
        self.bridge.require_single_pairing = True
        self.assertEqual(self.request("POST", "/v1/poll", SHARED)[0], 403)
        self.assertFalse(self.bridge.status()["online"])
        headers = {"X-LinkDesk-Pairing": "single"}
        self.assertEqual(self.request("POST", "/v1/poll", SHARED, token="c" * 64, headers=headers)[0], 401)
        self.assertEqual(self.request("POST", "/v1/poll", SHARED, headers=headers)[0], 200)
        def revoke(acknowledge):
            self.bridge.revoke()
            acknowledge()
        self.bridge.revoke_action = revoke
        self.assertEqual(self.request("POST", "/v1/revoke-pairing", {})[0], 200)
        self.assertFalse(self.bridge.status()["online"])

    def test_poll_usb_state_expires(self):
        with patch.object(direct_link, "monotonic", return_value=100):
            self.bridge.usb_seen = 90
            self.assertTrue(json.loads(self.request("POST", "/v1/poll", SHARED)[1])["usbConnected"])
        with patch.object(direct_link, "monotonic", return_value=106):
            self.assertFalse(json.loads(self.request("POST", "/v1/poll", SHARED)[1])["usbConnected"])

    def test_wireless_settings_are_fresh_authenticated_booleans(self):
        manifest = dict(SHARED, wirelessAutomatic=True, wirelessEnabled=False,
                        wirelessReady=False, wirelessSupported=True, usbDebuggingEnabled=True)
        with patch.object(direct_link, "monotonic", return_value=100):
            self.assertEqual(self.request("POST", "/v1/poll", manifest, token="c"*64)[0], 401)
            self.assertNotIn("wirelessAutomatic", self.bridge.status())
            self.poll(manifest)
            state = self.bridge.status()
            self.assertIs(state["wirelessAutomatic"], True)
            self.assertIs(state["wirelessEnabled"], False)
            self.assertIs(state["wirelessReady"], False)
            self.assertIs(state["wirelessSupported"], True)
            self.assertIs(state["usbDebuggingEnabled"], True)
        with patch.object(direct_link, "monotonic", return_value=101 + direct_link.ONLINE_SECONDS):
            self.bridge.last_seen = direct_link.monotonic()
            self.assertTrue(self.bridge.status()["online"])
            self.assertNotIn("wirelessEnabled", self.bridge.status())
        self.poll(dict(SHARED, wirelessAutomatic="false", wirelessEnabled=1, wirelessReady="true"))
        self.assertTrue(self.bridge.status()["online"])
        self.assertTrue(all(field not in self.bridge.status() for field in direct_link.HEADSET_WIRELESS_FIELDS))

    def test_companion_version_requires_fresh_valid_report(self):
        self.poll(dict(SHARED, companionVersion="0.98.1"))
        self.assertEqual(self.bridge.status()["companionVersion"], "0.98.1")
        for invalid in (True, 981, None, "0.98.1\n", "0.98", "1.0.1-beta"):
            self.poll(dict(SHARED, companionVersion=invalid))
            self.assertNotIn("companionVersion", self.bridge.status())
        self.poll(dict(SHARED, companionVersion="0.98.0"))
        self.poll()
        self.assertNotIn("companionVersion", self.bridge.status())

    def test_awake_event_is_stable_until_next_change(self):
        self.poll()
        self.assertNotIn("awakeRevision", self.bridge.status())
        for event in ("first", "first", "second"):
            self.poll(dict(SHARED, awakeRevision=event))
            self.assertEqual(self.bridge.status()["awakeRevision"], event)

    def test_poll_reports_local_system_independent_of_display_name(self):
        self.bridge.computer_name = "同名电脑"
        for platform, expected in (("darwin", "macOS"), ("win32", "Windows"), ("linux", "")):
            with patch.object(direct_link.sys, "platform", platform):
                status, body = self.request("POST", "/v1/poll", SHARED)
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)["computerSystem"], expected)

    def test_unauthenticated_and_untrusted_paths_never_publish_files(self):
        self.assertEqual(self.request("POST", "/v1/poll", SHARED, token="c" * 64)[0], 401)
        contents = {"folder": "收件箱", "files": [{"id": FILE_ID, "name": "../private", "size": 3}]}
        self.assertEqual(self.request("POST", "/v1/poll", contents)[0], 400)
        self.assertEqual(self.request("GET", "/v1/jobs/../../file")[0], 404)
        self.assertEqual(self.request("POST", "/v1/poll", b"", headers={"Content-Length": str(direct_link.MAX_JSON + 1)})[0], 413)
        self.assertEqual(self.bridge.status(), {"online": False, "folder": "", "canDelete": False})
        self.assertEqual(self.bridge.list(), [])

    def test_recording_quality_is_paired_fixed_choice_and_update_gated(self):
        route = "/v1/recording-quality"
        calls = []
        def apply(quality):
            calls.append(quality)
            return {"quality": quality}
        self.bridge.recording_quality_action = apply
        self.assertEqual(self.request("POST", route, {"quality": "4K"}, token="x"*64)[0], 401)
        for payload in ({}, {"quality": "8K"}, {"quality": "2K", "cmd": "extra"}, {"quality": []}):
            self.assertEqual(self.request("POST", route, payload)[0], 400)
        for quality in ("4K", "2K"):
            status, body = self.request("POST", route, {"quality": quality})
            self.assertEqual((status, json.loads(body)), (200, {"quality": quality}))
        self.assertTrue(self.bridge.work_gate.begin())
        try:
            self.assertEqual(self.request("POST", route, {"quality": "2K"})[0], 409)
        finally:
            self.bridge.work_gate.end()
        self.assertEqual(calls, ["4K", "2K"])

    def test_paired_headset_cannot_set_or_read_desktop_awake_control(self):
        for action in ("status", "on", "off"):
            self.assertEqual(self.request("POST", "/v1/awake", {"action": action})[0], 404)
        self.assertFalse(hasattr(self.bridge, "awake_action"))
        self.assertTrue(self.bridge.work_gate.begin())
        try:
            self.assertIsNone(self.poll())
        finally:
            self.bridge.work_gate.end()

    def test_send_waits_for_companion_to_confirm_after_downloading(self):
        self.assertIsNone(self.poll())
        self.assertEqual(self.bridge.status(), {"online": True, "folder": "收件箱", "canDelete": False})
        self.assertEqual(self.bridge.list(), SHARED["files"])
        source = self.directory / "桌面文件.apk"
        source.write_bytes(b"payload")
        future = self.jobs.submit(self.bridge.send, str(source))
        job = self.poll()
        self.assertEqual((job["kind"], job["name"], job["size"]), ("send", source.name, 7))
        url = f"/v1/jobs/{job['id']}"
        self.assertEqual(self.request("POST", url + "/result", {"ok": True})[0], 409)
        self.assertEqual(self.request("GET", url + "/file"), (200, b"payload"))
        self.assertFalse(future.done())
        entries = SHARED["files"] + [
            dict(id="c" * 64, name=source.name, size=7, modified=1776000000000, directories=["安装包"])
        ]
        manifest = dict(SHARED, files=entries, canDelete=True)
        invalid = dict(manifest, files=[dict(entries[-1], directories=[".."])])
        self.assertEqual(self.request("POST", url + "/result", {"ok": True, "manifest": invalid})[0], 400)
        self.assertFalse(future.done())
        self.assertEqual(self.request("POST", url + "/result", {"ok": True, "manifest": manifest})[0], 200)
        self.assertEqual(future.result(3), "文件已发送到头显。")
        self.assertEqual(self.bridge.list(), entries)
        self.assertEqual(self.request("GET", url + "/file")[0], 404)

    def test_poll_accepts_full_manifest_of_deeply_nested_files(self):
        component = '"' * 255
        files = [dict(id=f"{index:064x}", name=component, size=1, modified=1776000000000,
                      directories=[component] * 31) for index in range(direct_link.MAX_LIST)]
        self.assertIsNone(self.poll(dict(SHARED, files=files)))
        self.assertEqual(self.bridge.list(), files)

    def test_tree_requires_capability_and_preserves_nested_paths(self):
        source = self.directory / "测试目录"
        (source / "a").mkdir(parents=True)
        (source / "b").mkdir()
        (source / "a" / "中文.txt").write_bytes(b"demo")
        self.poll()
        with self.assertRaisesRegex(RuntimeError, "更新"):
            self.bridge.send(source)

        def poll_folder():
            code, data = self.request("POST", "/v1/poll", dict(SHARED, folders=True))
            self.assertEqual(code, 200)
            return json.loads(data)["job"]
        poll_folder()
        future = self.jobs.submit(self.bridge.send, source)
        for parents, name, mkdir, content in [(["测试目录", "a"], "中文.txt", False, b"demo"),
                                                (["测试目录"], "b", True, b"")]:
            job = poll_folder()
            self.assertEqual((job["directories"], job["name"], job["mkdir"]), (parents, name, mkdir))
            url = f"/v1/jobs/{job['id']}"
            self.assertEqual(self.request("GET", url + "/file"), (200, content))
            self.assertEqual(self.request("POST", url + "/result", {"ok": True})[0], 200)
            self.assertFalse(future.done())
        poll_folder()
        self.assertIn("文件夹已发送", future.result(3))

    def test_delete_requires_capability_and_replaces_list_before_returning(self):
        self.poll()
        with self.assertRaisesRegex(RuntimeError, "未开启"):
            self.bridge.delete(FILE_ID)
        manifest = dict(SHARED, canDelete=True)
        self.poll(manifest)
        self.assertTrue(self.bridge.status()["canDelete"])
        with self.assertRaisesRegex(RuntimeError, "已没有"):
            self.bridge.delete("/storage/secret.txt")
        future = self.jobs.submit(self.bridge.delete, FILE_ID)
        job = self.poll(manifest)
        self.assertEqual(job["kind"], "delete")
        self.assertEqual(job["fileId"], FILE_ID)
        self.assertNotIn("path", job)
        url = f"/v1/jobs/{job['id']}"
        self.assertEqual(self.request("GET", url + "/file")[0], 409)
        result = {"ok": True, "manifest": dict(manifest, files=[])}
        self.assertEqual(self.request("POST", url + "/result", result)[0], 200)
        self.assertEqual(future.result(3), "已删除头显文件。")
        self.assertEqual(self.bridge.list(), [])

    def test_no_partial_transfer_on_unsafe_child(self):
        root = self.directory / "unsafe"
        root.mkdir()
        (root / "a.txt").write_text("ok")
        (root / "b").symlink_to(self.directory)
        self.bridge.folders = True
        with patch.object(self.bridge, "submit") as submit:
            with self.assertRaisesRegex(RuntimeError, "链接"):
                self.bridge.send(root)
            submit.assert_not_called()

    def test_receive_requires_expected_length_and_commits_only_complete_file(self):
        self.poll()
        destination = self.directory / "received.txt"
        future = self.jobs.submit(self.bridge.receive, FILE_ID, str(destination))
        job = self.poll()
        self.assertEqual((job["kind"], job["fileId"]), ("receive", FILE_ID))
        url = f"/v1/jobs/{job['id']}/file"
        self.assertEqual(self.request("PUT", url, b"x")[0], 400)
        self.assertFalse(destination.exists())
        self.assertEqual(self.request("PUT", url, b"new")[0], 200)
        self.assertEqual(future.result(3), "头显文件已保存。")
        self.assertEqual(destination.read_bytes(), b"new")
        self.assertEqual(list(self.directory.glob(".linkdesk-*.part")), [])

    def test_receive_preserves_destination_created_during_transfer(self):
        self.poll()
        destination = self.directory / "competing.txt"
        future = self.jobs.submit(self.bridge.receive, FILE_ID, str(destination))
        job = self.poll()
        destination.write_bytes(b"created after selecting the save location")
        self.assertEqual(self.request("PUT", f"/v1/jobs/{job['id']}/file", b"new")[0], 409)
        with self.assertRaisesRegex(RuntimeError, "已有同名文件"):
            future.result(3)
        self.assertEqual(destination.read_bytes(), b"created after selecting the save location")
        self.assertEqual(list(self.directory.glob(".linkdesk-*.part")), [])

    def test_stop_unblocks_pending_local_transfer(self):
        self.poll()
        destination = self.directory / "interrupted.txt"
        future = self.jobs.submit(self.bridge.receive, FILE_ID, str(destination))
        self.assertEqual(self.poll()["kind"], "receive")
        self.bridge.stop()
        with self.assertRaisesRegex(RuntimeError, "已停止"):
            future.result(3)
        self.assertFalse(destination.exists())


class CastAddressTests(unittest.TestCase):
    def test_poll_timeout_cannot_keep_closed_assistant_online(self):
        bridge = direct_link.Bridge("192.168.1.3", TOKEN, None, None)
        bridge.server = object()
        manifest = ("共享文件", {}, True, False)
        with patch.object(direct_link, "monotonic", return_value=100) as now, patch.object(
                bridge.changed, "wait_for", side_effect=lambda *a, **kw: setattr(now, "return_value", 105)):
            bridge.poll(bridge.server, manifest)
            self.assertTrue(bridge.status()["online"])
            now.return_value = 116
            self.assertFalse(bridge.status()["online"])

    def test_recent_authenticated_peer_and_conflict(self):
        bridge = direct_link.Bridge("192.168.1.3", TOKEN, None, None)
        bridge.server = object()
        manifest = ("共享文件", {}, True, False)
        moment = 0
        with patch.object(direct_link, "POLL_SECONDS", 0), patch.object(direct_link, "monotonic", lambda: moment):
            bridge.poll(bridge.server, manifest, "203.0.113.2")
            self.assertNotIn("headsetAddress", bridge.status())
            bridge.poll(bridge.server, manifest, "192.168.1.8")
            self.assertEqual(bridge.status()["headsetAddress"], "192.168.1.8")
            moment += 1
            bridge.poll(bridge.server, manifest, "192.168.1.9")
            self.assertNotIn("headsetAddress", bridge.status())
            moment += direct_link.ONLINE_SECONDS + 1
            bridge.poll(bridge.server, manifest, "192.168.1.9")
            self.assertEqual(bridge.status()["headsetAddress"], "192.168.1.9")
            moment += direct_link.ONLINE_SECONDS + 1
            self.assertNotIn("headsetAddress", bridge.status())


if __name__ == "__main__":
    unittest.main()
