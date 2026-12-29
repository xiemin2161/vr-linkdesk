import unittest
import json
from contextlib import nullcontext
from unittest.mock import Mock, patch
import os
from pathlib import Path
from tempfile import TemporaryDirectory
with patch.dict(os.environ, FORGE_ROOT=os.environ.get("LINKDESK_TEST_WORK", ".")):
    import direct_session as d

REVISION = "01234567-89ab-cdef-0123-456789abcdef"
PROFILE = dict(manufacturer="PICO", brand="PICO", model="B3110", serial="test-headset")


class UpdateHandoffTests(unittest.TestCase):
    def test_guard_blocks_new_writes_and_releases_after_failure(self):
        session = d.Session()
        with patch.object(session, "handle", return_value="done") as handle:
            self.assertTrue(session.request({"op": "begin-update-handoff"})["data"])
            self.assertFalse(session.request({"op": "send", "path": "/tmp/file"})["ok"])
            self.assertEqual(session.request({"op": "status"})["data"], "done")
            self.assertEqual(handle.call_count, 1)
            session.request({"op": "end-update-handoff"})
            self.assertTrue(session.request({"op": "send", "path": "/tmp/file"})["ok"])

    def test_running_transfer_prevents_handoff_until_finished(self):
        from threading import Event, Thread
        session = d.Session()
        entered, release = Event(), Event()
        def run(**kwargs):
            entered.set()
            self.assertTrue(release.wait(2))
            return "done"
        with patch.object(session, "handle", side_effect=run):
            thread = Thread(target=lambda: session.request({"op": "send", "path": "/tmp/file"}))
            thread.start()
            self.assertTrue(entered.wait(2))
            self.assertFalse(session.request({"op": "begin-update-handoff"})["data"])
            release.set()
            thread.join(2)
            self.assertFalse(thread.is_alive())
            self.assertTrue(session.request({"op": "begin-update-handoff"})["data"])

class PairingTests(unittest.TestCase):
    def test_recording_quality_uses_only_active_bound_headset(self):
        token = "a" * 64
        session = object.__new__(d.Session)
        session.peer = peer = dict(headsetToken=token)
        session.bridge = bridge = object()
        session.pending = False
        session.pairing_was_revoked = Mock(return_value=False)
        adb = Mock(return_value="B3110")
        with patch("desk.bind", return_value=(token, "pico", adb)) as bind, patch(
                "desk.recording_lock", return_value=nullcontext()) as lock, patch(
                "desk.set_recording_resolution") as apply:
            for bad_peer, bad_bridge in ((dict(peer), bridge), (peer, object())):
                with self.assertRaises(d.ProtocolError):
                    session.recording_quality(bad_peer, bad_bridge, "4K")
            bind.assert_not_called()
            self.assertEqual(session.recording_quality(peer, bridge, "4K"), {"quality": "4K"})
            self.assertEqual(bind.call_args.args, (token,))
            lock.assert_called_once_with(token)
            session.pairing_was_revoked.return_value = True
            self.assertTrue(bind.call_args.kwargs["cancelled"]())
            with self.assertRaises(d.ProtocolError):
                session.recording_quality(peer, bridge, "2K")
            session.pairing_was_revoked.return_value = False
            adb.return_value = "other"
            with self.assertRaises(d.ProtocolError):
                session.recording_quality(peer, bridge, "4K")
            apply.assert_called_once_with(adb, "4K")

    def test_bound_legacy_profile_backfill_survives_restart_without_live_device(self):
        token = "a" * 64
        old = dict(headsetToken=token, host="192.168.1.2", token="b"*64)
        with TemporaryDirectory() as folder, patch.object(d, "HOME", Path(folder)), patch.object(
                d, "CONFIG", Path(folder)/"peer.json"), patch.object(d.w, "DIRECT_FOLDER", Path(folder)), patch.object(
                d.w, "folder", Path(folder)), patch.object(d.w, "device_identity", return_value=PROFILE) as read:
            d.CONFIG.write_text(json.dumps(old))
            session = d.Session()
            session.remember_verified_device("c"*64, 3333, "wifi")
            read.assert_not_called()
            with patch.object(d.w, "run", return_value=(token, "B3110", 3333, "usb")), patch.object(
                    d.w, "pairing_status", return_value=1):
                session.check_usb_revocation(token)
            self.assertEqual(d.w.paired_peer(), dict(old, deviceIdentity=PROFILE))
            self.assertEqual(d.CONFIG.stat().st_mode & 0o777, 0o600)
            with patch.object(d.Session, "start", side_effect=OSError):
                self.assertEqual(d.Session().handle("status")["pairedDeviceLabel"],
                                 "型号 B3110 · 序列号 test-headset")
            d.CONFIG.unlink()
            self.assertFalse(d.Session().handle("status")["pairedDeviceLabel"])

    def test_legacy_pairing_is_upgraded_only_after_verified_usb_confirmation(self):
        headset, secret = "a"*64, "b"*64
        old = dict(headsetToken=headset, host="192.168.1.2", token=secret)
        with TemporaryDirectory(dir=os.getenv("LINKDESK_TEST_WORK")) as folder, \
             patch.object(d, "HOME", Path(folder)), patch.object(d, "CONFIG", Path(folder)/"peer.json"), \
             patch.object(d.w, "folder", Path(folder)), patch.object(d.w, "DIRECT_FOLDER", Path(folder)), \
             patch.object(d, "verified_usb", return_value=(5037, "usb", old["host"])), \
             patch.object(d, "identity", return_value=("cert", "key", "c"*64)), \
             patch.object(d.w, "verify_auto_peer", return_value="B3110"), \
             patch.object(d.w, "device_identity", return_value=PROFILE), \
             patch.object(d.w, "supports_wireless_setup", return_value=False), patch.object(d.w, "ensure_companion"), \
             patch.object(d.w, "pairing_receipt", return_value=(1, REVISION)), \
             patch.object(d.w, "confirm_pairing", return_value=True) as confirm:
            d.CONFIG.write_text(json.dumps(old))
            session = d.Session()
            self.assertEqual(session.peer, old)
            session.handle("pair", token=headset)
            confirm.assert_called_once()
            self.assertEqual(d.w.paired_peer(), dict(old, deviceIdentity=PROFILE))
            self.assertEqual(d.CONFIG.stat().st_mode & 0o777, 0o600)

    def test_changed_identity_cannot_reuse_existing_pairing(self):
        with patch.object(d.w, "verify_auto_peer", return_value="B3110"), patch.object(
                d.w, "ensure_companion") as ensure, patch.object(d.w, "pairing_receipt") as receipt:
            for key in ("serial",):
                with self.subTest(field=key), patch.object(
                        d.w, "device_identity", return_value={**PROFILE, key: "changed"}):
                    with self.assertRaisesRegex(RuntimeError, d.IDENTITY_CHANGED):
                        d.Session().prepare_pairing(5037, "usb", "a"*64, "192.168.1.2",
                                                    {"deviceIdentity": PROFILE})
            ensure.assert_not_called()
            receipt.assert_not_called()

    def test_identity_switch_before_confirmation_rejects_both_lan_and_usb(self):
        headset = "a"*64
        for online in (True, False):
            with self.subTest(online=online), patch.object(d.w, "run", return_value=(
                    headset, "B3110", 5037, "usb")), patch.object(d.w, "verify_auto_peer", return_value="B3110"), \
                    patch.object(d.w, "device_identity", return_value=dict(PROFILE, serial="other")), \
                    patch.object(d.w, "pairing_receipt") as receipt:
                session = d.Session()
                session.bridge = Mock()
                session.bridge.status.return_value = {"online": online}
                session.pending = dict(headsetToken=headset, deviceIdentity=PROFILE, token="b"*64)
                session.deadline = d.time.monotonic() + 180
                with patch.object(session, "commit_pairing") as commit:
                    session.advance_pairing(headset)
                    commit.assert_not_called()
                receipt.assert_not_called()
                self.assertIsNone(session.pending)
                self.assertEqual(session.pairing_hint, d.IDENTITY_CHANGED)

    def test_headset_revocation_persists_before_ack_and_is_seen_after_restart(self):
        headset = "a" * 64
        peer = {"headsetToken": headset, "host": "192.168.1.2", "token": "b" * 64}
        with TemporaryDirectory(dir=os.getenv("LINKDESK_TEST_WORK")) as directory:
            folder = Path(directory)
            direct = folder / "direct"
            direct.mkdir()
            config = direct / "peer.json"
            config.write_text(json.dumps(peer), "utf-8")
            with patch.object(d.w, "folder", folder), patch.object(d.w, "DIRECT_FOLDER", direct), \
                 patch.object(d, "CONFIG", config), patch.object(d.w, "disconnect_revoked_wifi") as disconnect:
                session = d.Session()
                session.bridge = Mock(revoked=False)
                session.bridge.revoke.side_effect = lambda: setattr(session.bridge, "revoked", True)

                def acknowledge():
                    self.assertTrue(d.w.pairing_revoked(headset))
                    self.assertFalse(d.w.auto_state(headset)["enabled"])
                    self.assertTrue(session.bridge.revoked)
                    disconnect.assert_not_called()

                d.w.save_auto("c" * 64, enabled=True)
                session.revoke_from_headset(session.peer, session.bridge, acknowledge)
                disconnect.assert_called_once_with(headset, None)
                self.assertTrue(d.w.auto_state("c" * 64)["enabled"])
                self.assertTrue(config.exists())
                restarted = d.Session()
                self.assertFalse(restarted.request({"op": "status"})["data"]["paired"])
                self.assertFalse(config.exists())
                self.assertTrue(d.w.pairing_revoked(headset))

    def test_new_pairing_clears_revoked_marker_and_restores_wireless_access(self):
        headset = "a" * 64
        peer = {"headsetToken": headset, "host": "192.168.1.3", "token": "c" * 64}
        with TemporaryDirectory(dir=os.getenv("LINKDESK_TEST_WORK")) as directory:
            folder = Path(directory)
            direct = folder / "direct"
            direct.mkdir()
            config = direct / "peer.json"
            with patch.object(d.w, "folder", folder), patch.object(d.w, "DIRECT_FOLDER", direct), \
                 patch.object(d, "HOME", direct), patch.object(d, "CONFIG", config):
                d.w.revoked_path(headset).touch()
                d.w.legacy_revocation_path().write_text(headset, "ascii")
                self.assertTrue(d.w.pairing_revoked(headset))
                session = d.Session()
                session.commit_pairing(peer)
                self.assertFalse(d.w.pairing_revoked(headset))
                self.assertFalse(d.w.legacy_revocation_path().exists())
                self.assertEqual(json.loads(config.read_text("utf-8")), peer)

    def test_legacy_pairing_requires_positive_proof_before_wireless_operations(self):
        headset = "a" * 64
        peer = {"host": "192.168.1.2", "token": "b" * 64}
        with patch.object(d.w, "paired_peer", return_value=peer), \
             patch.object(d.w, "pairing_status", side_effect=[0, 1]), \
             patch.object(d.w, "revoke_pairing") as revoke:
            with self.assertRaisesRegex(RuntimeError, "暂时无法核验"):
                d.w.require_wireless_pairing(headset, 5037, "wireless")
            d.w.require_wireless_pairing(headset, 5037, "wireless")
            revoke.assert_not_called()

    def test_explicit_absence_requires_bound_headset_and_companion_authenticity(self):
        headset = "a" * 64
        peer = {"headsetToken": headset, "token": "b" * 64}
        with patch.object(d.w, "verify_auto_peer", return_value="B3110"), \
             patch.object(d.w, "certificate_pin", return_value="c" * 64), \
             patch.object(d.w, "pairing_receipt", return_value=(3, REVISION)), \
             patch.object(d.w, "supports_wireless_setup", return_value=True), \
             patch.object(d.w, "companion_state", side_effect=["unknown", "ready", "ready"]) as companion:
            self.assertEqual(d.w.pairing_status(headset, 5037, "wireless", peer), 0)
            self.assertEqual(d.w.pairing_status(headset, 5037, "wireless", peer), 3)
            del peer["headsetToken"]
            self.assertEqual(d.w.pairing_status(headset, 5037, "wireless", peer), 0)
            self.assertEqual(companion.call_count, 3)

    def test_stopped_companion_does_not_invalidate_the_verified_wireless_transport(self):
        headset = "a" * 64
        peer = {"headsetToken": headset, "token": "b" * 64}

        def receipt_only(_token, _server, _transport, _peer, *, failures):
            failures.append("RECEIPT")
            return 0

        with patch.object(d.w, "paired_peer", return_value=peer), \
             patch.object(d.w, "pairing_revoked", return_value=False), \
             patch.object(d.w, "legacy_revocation_unbound", return_value=False), \
             patch.object(d.w, "pairing_status", side_effect=receipt_only), \
             patch.object(d.w, "companion_sleeping", return_value=True) as sleeping:
            d.w.require_wireless_pairing(headset, 3333, "192.168.1.9:37435")
        sleeping.assert_called_once_with("192.168.1.9:37435", 3333)

    def test_sleeping_companion_does_not_depend_on_a_cached_helper_state(self):
        headset = "a" * 64
        peer = {"headsetToken": headset, "token": "b" * 64}
        failures = []
        with patch.object(d.w, "verify_auto_peer", return_value="B3110"), \
             patch.object(d.w, "certificate_pin", return_value="c" * 64), \
             patch.object(d.w, "pairing_receipt", return_value=(0, "")), \
             patch.object(d.w, "companion_sleeping", return_value=True), \
             patch.object(d.w, "companion_state") as companion:
            self.assertEqual(
                d.w.pairing_status(headset, 3333, "192.168.1.9:37435", peer, failures=failures), 0)
        self.assertEqual(failures, ["RECEIPT"])
        companion.assert_not_called()

    def test_running_or_unverifiable_companion_still_requires_a_receipt(self):
        headset = "a" * 64
        peer = {"headsetToken": headset, "token": "b" * 64}

        def receipt_only(_token, _server, _transport, _peer, *, failures):
            failures.append("RECEIPT")
            return 0

        with patch.object(d.w, "paired_peer", return_value=peer), \
             patch.object(d.w, "pairing_revoked", return_value=False), \
             patch.object(d.w, "legacy_revocation_unbound", return_value=False), \
             patch.object(d.w, "pairing_status", side_effect=receipt_only), \
             patch.object(d.w, "companion_sleeping", return_value=False), \
             patch.object(d.w, "revoke_pairing") as revoke:
            with self.assertRaises(d.w.PairingProbeError) as error:
                d.w.require_wireless_pairing(headset, 3333, "192.168.1.9:37435")
            self.assertEqual(error.exception.code, "WIFI_PAIRING_RECEIPT")
            revoke.assert_not_called()

    def test_stopped_companion_never_bypasses_explicit_pairing_revocation(self):
        headset = "a" * 64
        with patch.object(d.w, "pairing_revoked", return_value=True), \
             patch.object(d.w, "pairing_status") as status, \
             patch.object(d.w, "companion_sleeping", return_value=True):
            with self.assertRaisesRegex(RuntimeError, "已撤销本机配对"):
                d.w.require_wireless_pairing(headset, 3333, "192.168.1.9:37435")
        status.assert_not_called()

    def test_stopped_companion_does_not_bypass_a_concurrent_pairing_change(self):
        headset = "a" * 64
        peer = {"headsetToken": headset, "token": "b" * 64}
        replacement = {"headsetToken": headset, "token": "d" * 64}

        def receipt_only(_token, _server, _transport, _peer, *, failures):
            failures.append("RECEIPT")
            return 0

        with patch.object(d.w, "paired_peer", side_effect=[peer, peer, replacement]), \
             patch.object(d.w, "pairing_revoked", return_value=False), \
             patch.object(d.w, "legacy_revocation_unbound", return_value=False), \
             patch.object(d.w, "pairing_status", side_effect=receipt_only), \
             patch.object(d.w, "companion_sleeping", return_value=True) as sleeping:
            with self.assertRaises(d.w.PairingProbeError) as error:
                d.w.require_wireless_pairing(headset, 3333, "192.168.1.9:37435")
        self.assertEqual(error.exception.code, "WIFI_PAIRING_CHANGED")
        sleeping.assert_called_once_with("192.168.1.9:37435", 3333)

    def test_stopped_companion_does_not_bypass_revocation_during_the_probe(self):
        headset = "a" * 64
        peer = {"headsetToken": headset, "token": "b" * 64}

        def receipt_only(_token, _server, _transport, _peer, *, failures):
            failures.append("RECEIPT")
            return 0

        with patch.object(d.w, "paired_peer", return_value=peer), \
             patch.object(d.w, "pairing_revoked", side_effect=[False, False, False, True]), \
             patch.object(d.w, "legacy_revocation_unbound", return_value=False), \
             patch.object(d.w, "pairing_status", side_effect=receipt_only), \
             patch.object(d.w, "companion_sleeping", return_value=True) as sleeping:
            with self.assertRaisesRegex(RuntimeError, "已撤销本机配对"):
                d.w.require_wireless_pairing(headset, 3333, "192.168.1.9:37435")
        sleeping.assert_called_once_with("192.168.1.9:37435", 3333)

    def test_companion_process_probe_accepts_only_an_explicit_stopped_result(self):
        outputs = [
            (0, b"STOPPED\n", True),
            (0, b"RUNNING\n", False),
            (0, b"UNAVAILABLE\n", False),
            (0, b"UNKNOWN:127\n", False),
            (0, b"", False),
            (1, b"STOPPED\n", False),
            (0, b"noise\nSTOPPED\n", False),
        ]
        for returncode, stdout, expected in outputs:
            result = Mock(returncode=returncode, stdout=stdout)
            with self.subTest(returncode=returncode, stdout=stdout), \
                 patch.object(d.w, "companion_command", return_value=result):
                self.assertEqual(d.w.companion_sleeping("192.168.1.9:37435", 3333), expected)
        with patch.object(d.w, "companion_command", side_effect=OSError("offline")):
            self.assertFalse(d.w.companion_sleeping("192.168.1.9:37435", 3333))

    def test_delete_uses_shared_id_without_a_local_path(self):
        with patch.object(d, "CONFIG") as config, patch.object(d, "Bridge") as bridge:
            config.is_file.return_value = False
            session = d.Session()
            session.bridge = bridge.return_value
            session.bridge.status.return_value = {"online": True, "canDelete": True}
            self.assertTrue(session.handle("status")["canDelete"])
            session.handle("delete", id="a" * 64)
            session.bridge.delete.assert_called_once_with("a" * 64)

    def test_wrong_usb(self):
        with patch.object(d.w, "run", return_value=("b"*64, "other", None, "usb")), patch.object(d.w,"via") as via:
            with self.assertRaises(RuntimeError):
                d.verified_usb("a"*64)
            via.assert_not_called()

    @patch.object(d.w, "device_identity", new=Mock(return_value=PROFILE))
    def test_device_changed_or_install_failed(self):
        for model, failure in (("", None), ("PICO", RuntimeError("安装失败"))):
            with patch.object(d.w, "verify_auto_peer", return_value=model), \
                 patch.object(d.w, "supports_wireless_setup", return_value=False), \
                 patch.object(d.w, "ensure_companion", side_effect=failure), \
                 patch.object(d.w, "pairing_receipt") as receipt:
                with self.assertRaises(RuntimeError):
                    d.Session().prepare_pairing(None, "usb", "a"*64, "192.168.1.1", {})
                receipt.assert_not_called()

    @patch.object(d.w, "device_identity", new=Mock(return_value=PROFILE))
    def test_preflight_blocks_other_and_unresolved_legacy_binding_without_launching(self):
        headset = "a" * 64
        with patch.object(d, "CONFIG") as config, \
             patch.object(d, "verified_usb", return_value=(5037, "usb", "192.168.1.2")), \
             patch.object(d, "identity", return_value=("cert", "key", "b" * 64)), \
             patch.object(d.w, "verify_auto_peer", return_value="PICO"), \
             patch.object(d.w, "supports_wireless_setup", return_value=False), \
             patch.object(d.w, "ensure_companion"), patch.object(d.w, "pairing_receipt") as receipt, \
             patch.object(d, "launch") as launch, patch.object(d, "Bridge") as bridge:
            config.is_file.return_value = False
            session = d.Session()
            for code, revision, message in ((4, REVISION, d.w.OTHER_COMPUTER_PAIRED),
                                            (5, REVISION, d.w.LEGACY_PAIRING_SELECTION),
                                            (1, "", d.w.PAIRING_UPDATE_REQUIRED)):
                receipt.return_value = (code, revision)
                expected = dict(ok=False, error=message)
                if code == 4:
                    expected["errorCode"] = "PAIR_OTHER_COMPUTER_BOUND"
                self.assertEqual(session.request(dict(op="pair", token=headset)), expected)
            launch.assert_not_called()
            bridge.assert_not_called()
            self.assertIsNone(session.pending)

    @patch.object(d.w, "device_identity", new=Mock(return_value=PROFILE))
    def test_force_replacement_is_explicit_and_keeps_original_binding_pending_confirmation(self):
        headset = "a" * 64
        with patch.object(d, "CONFIG") as config, \
             patch.object(d, "identity", return_value=("cert", "key", "b" * 64)), \
             patch.object(d.w, "verify_auto_peer", return_value="PICO"), \
             patch.object(d.w, "supports_wireless_setup", return_value=False), \
             patch.object(d.w, "ensure_companion"), \
             patch.object(d.w, "pairing_receipt", return_value=(4, REVISION)), \
             patch.object(d.secrets, "token_hex", side_effect=["c" * 64, "d" * 64, "e" * 64]):
            config.is_file.return_value = False
            session = d.Session()
            with self.assertRaisesRegex(RuntimeError, "头显已配对其他电脑"):
                session.prepare_pairing(None, "usb", headset, "192.168.1.2", {})
            spatial, pin, peer, revision, status = session.prepare_pairing(
                None, "usb", headset, "192.168.1.2", {}, replace_existing=True)
        self.assertEqual(status, 4)
        self.assertTrue(peer["replaceExisting"])
        self.assertEqual(peer["token"], "e" * 64)
        self.assertEqual(revision, REVISION)
        self.assertFalse(spatial)

    @patch.object(d.w, "device_identity", new=Mock(return_value=PROFILE))
    def test_force_replacement_pending_request_ignores_bound_status_until_headset_approves(self):
        headset = "a" * 64
        session = d.Session()
        session.pin = "b" * 64
        session.pending = dict(headsetToken=headset, host="192.168.1.2", token="c" * 64,
                               replaceExisting=True)
        with patch.object(d.w, "run", return_value=(headset, "PICO", 5037, "usb")), \
             patch.object(d.w, "verify_auto_peer", return_value="PICO"), \
             patch.object(d.w, "pairing_receipt", return_value=(4, REVISION)):
            self.assertEqual(session.pairing_confirmed_via_usb(headset), (False, ""))

    def test_replace_flag_is_passed_only_to_explicit_headset_launch(self):
        import subprocess
        launched = subprocess.CompletedProcess([], 0, b"Status: ok\n")
        with patch.object(d.w, "companion_command", return_value=launched) as command:
            d.launch(5037, "usb", "192.168.1.2", "b" * 64, "c" * 64, True, REVISION, True)
        self.assertIn("--ez replaceExisting true", command.call_args.args[2])

    @patch.object(d.w, "device_identity", new=Mock(return_value=PROFILE))
    def test_forced_pair_flow_confirms_only_after_replacement_and_commits_new_credential(self):
        headset, pin = "a" * 64, "b" * 64
        with TemporaryDirectory(dir=os.getenv("LINKDESK_TEST_WORK")) as folder, \
             patch.object(d, "HOME", Path(folder)), patch.object(d, "CONFIG", Path(folder) / "peer.json"), \
             patch.object(d, "verified_usb", return_value=(5037, "usb", "192.168.1.2")), \
             patch.object(d, "identity", return_value=("cert", "key", pin)), \
             patch.object(d, "Bridge", return_value=Mock()) as bridge, patch.object(d, "launch") as launch, \
             patch.object(d.w, "run", return_value=(headset, "PICO", 5037, "usb")), \
             patch.object(d.w, "verify_auto_peer", return_value="PICO"), \
             patch.object(d.w, "supports_wireless_setup", return_value=False), \
             patch.object(d.w, "ensure_companion"), \
             patch.object(d.w, "pairing_receipt", side_effect=[(4, REVISION), (4, REVISION), (1, REVISION)]), \
             patch.object(d.w, "confirm_pairing", return_value=True) as confirmed:
            bridge.return_value.status.return_value = {"online": False}
            session = d.Session()
            first = session.request({"op": "pair", "token": headset})
            self.assertFalse(first["ok"])
            self.assertEqual(first["errorCode"], "PAIR_OTHER_COMPUTER_BOUND")
            self.assertFalse(d.CONFIG.exists())
            launched = session.handle("pair", token=headset, replaceExisting=True)
            self.assertIn("请在头显", launched)
            self.assertTrue(session.pending["replaceExisting"])
            self.assertIs(launch.call_args.args[-1], True)
            state = session.handle("status", usbToken=headset)
            self.assertTrue(state["paired"])
            self.assertFalse(state["awaitingConfirmation"])
            committed = json.loads(d.CONFIG.read_text("utf-8"))
            self.assertTrue(committed["replaceExisting"])
            confirmed.assert_called_once_with(5037, "usb", pin, committed["token"], host="192.168.1.2")
            session.close()

    def test_offline_release_keeps_config_and_listener(self):
        headset = "a" * 64
        with patch.object(d, "CONFIG") as config, patch.object(d.w, "run", side_effect=RuntimeError("离线")), \
             patch.object(d.w, "disconnect_paired_wifi") as disconnect:
            config.read_text.return_value = json.dumps(dict(headsetToken=headset, token="b"*64))
            session = d.Session()
            session.bridge = Mock(revoked=False)
            with self.assertRaisesRegex(RuntimeError, "暂时无法在头显上解除"):
                session.handle("unpair")
            session.bridge.stop.assert_not_called()
            config.unlink.assert_not_called()
            disconnect.assert_not_called()

    @patch.object(d.w, "device_identity", new=Mock(return_value=PROFILE))
    def test_missing_confirmation_receipt_recovers_same_computer_from_verified_usb(self):
        headset, secret, pin = "a" * 64, "b" * 64, "c" * 64
        peer = dict(headsetToken=headset, host="192.168.1.2", token=secret, deviceIdentity=PROFILE)
        with TemporaryDirectory(dir=os.getenv("LINKDESK_TEST_WORK")) as folder, \
             patch.object(d, "HOME", Path(folder)), patch.object(d, "CONFIG", Path(folder)/"peer.json"), \
             patch.object(d, "verified_usb", return_value=(5037, "usb", peer["host"])), \
             patch.object(d, "identity", return_value=("cert", "key", pin)), \
             patch.object(d.secrets, "token_hex", return_value=secret), \
             patch.object(d.w, "verify_auto_peer", return_value="PICO"), \
             patch.object(d.w, "supports_wireless_setup", return_value=False), \
             patch.object(d.w, "ensure_companion"), patch.object(d.w, "pairing_receipt",
                 side_effect=[(3, REVISION), (1, REVISION)]) as receipt, \
             patch.object(d.w, "confirm_pairing", return_value=True) as confirmed, \
             patch.object(d, "launch") as launch, patch.object(d, "Bridge"):
            session = d.Session()
            session.handle("pair", token=headset)
            candidate = d.HOME / "pending-peer.json"
            self.assertEqual(candidate.stat().st_mode & 0o777, 0o600)
            self.assertEqual(json.loads(candidate.read_text("utf-8")), peer)
            self.assertFalse(d.CONFIG.exists())
            session.close()

            restarted = d.Session()
            self.assertIsNone(restarted.peer)
            self.assertIn("已恢复", restarted.handle("pair", token=headset))
            self.assertEqual(json.loads(d.CONFIG.read_text("utf-8")), peer)
            self.assertFalse(candidate.exists())
            receipt.assert_called_with(5037, "usb", pin, secret, "PAIRING_STATUS")
            confirmed.assert_called_once_with(5037, "usb", pin, secret, host=peer["host"])
            self.assertEqual(launch.call_count, 1)

    def test_unpair_disconnects_only_bound_wifi_and_pauses_enabled_preference(self):
        token = "a" * 64
        target = "192.168.1.8:39212"
        other = "192.168.1.9:5555"
        rows = {5037: [["USB123", "device"], [other, "device"]], 5040: [[target, "device"]]}
        with patch.object(d, "CONFIG") as config, patch.object(d.w, "auto_lock", return_value=nullcontext()), patch.object(
                d.w, "auto_state", return_value=dict(enrolled=True, enabled=True, tlsEndpoint=target)), patch.object(
                d.w, "save_auto") as save, patch.object(d.w, "local_servers", return_value=[5037]), patch.object(
                d.w, "recorded_network_server", return_value=5040), patch.object(
                d.w, "server_devices", side_effect=rows.get), patch.object(d.w, "identity",
                side_effect=lambda serial, port: (token if serial == target else "b"*64, "PICO")) as identify, patch.object(
                d.w, "via") as adb, patch.object(d.Session, "release_headset_pairing", return_value=token), \
                patch.object(d.w, "revoke_pairing"):
            config.read_text.return_value = json.dumps(dict(headsetToken=token))
            session = d.Session()
            with self.assertRaisesRegex(RuntimeError, "仍在连接"):
                session.handle("unpair")
            config.unlink.assert_not_called()
            adb.assert_called_once_with(5040, "disconnect", target)
            save.assert_called_once_with(token, enabled=True, enrolled=True, paused=True, tls_endpoint=target)
            self.assertEqual(identify.call_count, 2)
            adb.side_effect = lambda server, op, serial: rows.pop(server)
            session.handle("unpair")
            config.unlink.assert_called_once()
            self.assertEqual(len(rows[5037]), 2)

    def test_unpair_stops_listener(self):
        with patch.object(d,"CONFIG") as config, patch.object(d,"identity", return_value=("cert","key","pin")), \
             patch.object(d,"Bridge") as bridge, patch.object(d.Session,"release_headset_pairing", return_value="a"*64), \
             patch.object(d.w,"revoke_pairing"), patch.object(d.w,"disconnect_paired_wifi"):
            config.read_text.return_value='{"host":"192.168.1.2","token":"test"}'
            session=d.Session()
            session.handle("status")
            session.handle("unpair")
            bridge.return_value.stop.assert_called_once()
            config.unlink.assert_called_once()
            self.assertFalse(session.handle("status")["paired"])

    @patch.object(d.w, "run", new=Mock(return_value=("a"*64, "B3110", 5037, "usb")))
    @patch.object(d.w, "device_identity", new=Mock(return_value=PROFILE))
    def test_pair_waits_for_authenticated_contact(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory(dir=os.getenv("LINKDESK_TEST_WORK")) as directory, \
             patch.object(d, "HOME", Path(directory)), patch.object(d, "CONFIG", Path(directory)/"peer.json"), \
             patch.object(d, "verified_usb", return_value=(None, "usb", "192.168.1.2")), \
             patch.object(d, "identity", return_value=("cert", "key", "pin")), \
             patch.object(d, "Bridge", return_value=Mock()) as bridge, patch.object(d, "launch"), \
             patch.object(d.w, "verify_auto_peer", return_value="PICO"), \
             patch.object(d.w, "supports_wireless_setup", return_value=False), patch.object(d.w, "ensure_companion"), \
             patch.object(d.w, "pairing_receipt", side_effect=[(3, REVISION), (1, REVISION)]), \
             patch.object(d.w, "confirm_pairing", return_value=False):
            session = d.Session()
            session.handle("pair", token="a"*64)
            bridge.return_value.status.return_value = {"online": False}
            self.assertTrue(session.handle("status")["awaitingConfirmation"])
            self.assertFalse(session.handle("status")["paired"])
            self.assertFalse(d.CONFIG.exists())
            bridge.return_value.status.return_value = {"online": True}
            self.assertTrue(session.handle("status")["paired"])
            original = d.CONFIG.read_bytes()
            session.handle("pair", token="a"*64)
            bridge.return_value.status.return_value = {"online": False}
            session.deadline = 0
            self.assertTrue(session.handle("status")["paired"])
            self.assertEqual(original, d.CONFIG.read_bytes())

    def test_restore_permission_requires_enabled_setting_and_trusted_headset(self):
        session = d.Session()
        token = "a" * 64
        with patch.object(d.w, "auto_state", return_value={"enabled": False}), \
             patch.object(d.w, "shell") as shell:
            self.assertEqual(session.restore_wireless_permission(token), "")
            shell.assert_not_called()
        with patch.object(d.w, "auto_state", return_value={"enabled": True}), \
             patch.object(d.w, "run", return_value=(token, "B3110", 5037, "usb")), \
             patch.object(d.w, "verify_auto_peer", return_value="B3110"), \
             patch.object(d.w, "supports_wireless_setup", return_value=True), \
             patch.object(d.w, "supports_wireless_control", return_value=True), \
             patch.object(d.w, "companion_state", return_value="ready"), \
             patch.object(d.w, "shell", side_effect=["permission missing", "", "android.permission.WRITE_SECURE_SETTINGS: granted=true"]) as shell:
            self.assertEqual(session.restore_wireless_permission(token), "")
            self.assertEqual(shell.call_args_list[1].args[1:3], ("pm", "grant"))
        with patch.object(d.w, "auto_state", return_value={"enabled": True}), \
             patch.object(d.w, "run", return_value=("other", "B3110", 5037, "usb")), \
             patch.object(d.w, "shell") as shell:
            self.assertEqual(session.restore_wireless_permission(token), "")
            shell.assert_not_called()

    def test_restore_rejects_untrusted_assistant_and_reports_failed_grant(self):
        session = d.Session()
        token = "a" * 64
        common = [patch.object(d.w, "auto_state", return_value={"enabled": True}),
                  patch.object(d.w, "run", return_value=(token, "B3110", 5037, "usb")),
                  patch.object(d.w, "verify_auto_peer", return_value="B3110"),
                  patch.object(d.w, "supports_wireless_setup", return_value=True),
                  patch.object(d.w, "supports_wireless_control", return_value=True)]
        for item in common:
            item.start()
            self.addCleanup(item.stop)
        with patch.object(d.w, "companion_state", return_value="unknown"), patch.object(d.w, "shell") as shell:
            self.assertIn("未能核验", session.restore_wireless_permission(token))
            shell.assert_not_called()
        with patch.object(d.w, "companion_state", return_value="ready"), \
             patch.object(d.w, "shell", side_effect=["missing", "", "still missing"]):
            self.assertIn("配对准备", session.restore_wireless_permission(token))

    def test_only_authenticated_live_bridge_can_resume_saved_wireless_preference(self):
        session = d.Session()
        session.peer = {"headsetToken": "a" * 64, "host": "127.0.0.1", "token": "b" * 64}
        session.bridge = Mock()
        session.bridge.status.return_value = {"online": False}
        with patch.object(d.w, "auto_state", return_value={"enabled": True}), patch.object(d.w, "run") as run:
            status = session.handle("status", usbToken="", wirelessToken="")
            self.assertEqual(status["pairingHint"], d.w.UNVERIFIED_PAIRING)
            run.assert_not_called()
            session.bridge.status.return_value = {"online": True}
            session.handle("status", usbToken="", wirelessToken="")
            session.handle("status", usbToken="", wirelessToken="")
            run.assert_called_once_with("status", authenticated_peer=session.peer)

    def test_existing_pair_restores_once_per_usb_connection(self):
        session = d.Session()
        token = "a" * 64
        session.peer = {"headsetToken": token, "host": "127.0.0.1", "token": "c" * 64}
        session.bridge = Mock()
        session.bridge.status.return_value = {"online": False}
        with patch.object(d.w, "auto_state", return_value={"enabled": True}), \
             patch.object(session, "verify_paired_usb", return_value=True) as verify, \
             patch.object(session, "restore_wireless_permission", return_value="") as restore:
            self.assertTrue(session.handle("status", usbToken=token)["usbPairingVerified"])
            self.assertFalse(session.handle("status", usbToken=token)["usbPairingVerified"])
            verify.assert_called_once_with(token)
            restore.assert_called_once_with(token)
            session.handle("status", usbToken="")
            self.assertTrue(session.handle("status", usbToken=token)["usbPairingVerified"])
            self.assertEqual(restore.call_count, 2)

    def test_direct_usb_device_switch_resets_recovery_attempts(self):
        session = d.Session()
        a, b = "a" * 64, "b" * 64
        session.peer = {"headsetToken": a, "host": "127.0.0.1", "token": "c" * 64}
        session.bridge = Mock()
        session.bridge.status.return_value = {"online": False}
        with patch.object(d.w, "auto_state", return_value={"enabled": True}), \
             patch.object(session, "verify_paired_usb", return_value=False) as verify:
            for _ in range(3):
                session.restore_retry_at = 0
                session.handle("status", usbToken=a)
            self.assertEqual(session.restore_attempts, 3)
            session.handle("status", usbToken=b)
            self.assertEqual(session.restore_attempts, 0)
            session.handle("status", usbToken=a)
            self.assertEqual(session.restore_attempts, 1)
            self.assertEqual(verify.call_count, 4)

    def test_permission_restore_retries_transient_but_not_denial(self):
        token = "a" * 64
        session = d.Session()
        session.peer = {"headsetToken": token, "host": "127.0.0.1", "token": "c" * 64}
        session.bridge = Mock()
        session.bridge.status.return_value = {"online": False}
        def transient(_):
            session.restore_retryable = True
            return "头显连接暂时不可用"
        with patch.object(d.w, "auto_state", return_value={"enabled": True}), \
             patch.object(session, "verify_paired_usb", return_value=True), \
             patch.object(session, "restore_wireless_permission", side_effect=transient) as restore, \
             patch.object(d.time, "monotonic", side_effect=[100] * 20 + [107] * 20 + [120] * 20 + [150] * 20):
            for _ in range(20):
                session.handle("status", usbToken=token)
            self.assertEqual(restore.call_count, 3)
        session.restore_usb_checked = ""
        session.restore_attempts = 0
        session.restore_retry_at = 0
        def denied(_):
            session.restore_retryable = False
            return "无法恢复头显助手权限"
        with patch.object(d.w, "auto_state", return_value={"enabled": True}), \
             patch.object(session, "verify_paired_usb", return_value=True), \
             patch.object(session, "restore_wireless_permission", side_effect=denied) as restore:
            for _ in range(4):
                session.handle("status", usbToken=token)
            restore.assert_called_once_with(token)

    def test_pairing_verification_exhaustion_reports_recovery_without_trusting(self):
        token = "a" * 64
        session = d.Session()
        session.peer = {"headsetToken": token, "host": "127.0.0.1", "token": "c" * 64}
        session.bridge = Mock()
        session.bridge.status.return_value = {"online": False}
        with patch.object(d.w, "auto_state", return_value={"enabled": True}), \
             patch.object(session, "verify_paired_usb", return_value=False), \
             patch.object(session, "restore_wireless_permission") as restore:
            for _ in range(3):
                session.restore_retry_at = 0
                result = session.handle("status", usbToken=token)
            self.assertFalse(result["usbPairingVerified"])
            self.assertIn("无法核验", result["pairingHint"])
            restore.assert_not_called()

    def test_existing_pairing_requires_matching_usb_and_confirmed_receipt(self):
        session = d.Session()
        headset = "a" * 64
        session.peer = {"headsetToken": headset, "token": "c" * 64}
        session.pin = "b" * 64
        with patch.object(d.w, "run", return_value=(headset, "pico", 5037, "usb")) as run, \
             patch.object(d.w, "verify_auto_peer", return_value=True), \
             patch.object(d.w, "pairing_status", side_effect=[0, 1]):
            self.assertFalse(session.verify_paired_usb("d" * 64))
            run.assert_not_called()
            self.assertFalse(session.verify_paired_usb(headset))
            self.assertTrue(session.verify_paired_usb(headset))

    @patch.object(d.w, "device_identity", new=Mock(return_value=PROFILE))
    def test_usb_receipt_confirms_same_attempt_without_marking_lan_online(self):
        import tempfile
        from pathlib import Path
        headset = "a" * 64
        pin = "b" * 64
        emitted = []
        with tempfile.TemporaryDirectory(dir=os.getenv("LINKDESK_TEST_WORK")) as directory, \
             patch.object(d.events, "_listener", emitted.append), \
             patch.object(d, "HOME", Path(directory)), patch.object(d, "CONFIG", Path(directory) / "peer.json"), \
             patch.object(d, "verified_usb", return_value=(5037, "usb", "192.168.1.2")), \
             patch.object(d, "identity", return_value=("cert", "key", pin)), \
             patch.object(d, "Bridge", return_value=Mock()) as bridge, patch.object(d, "launch"), \
             patch.object(d.w, "run", return_value=(headset, "B3110", 5037, "usb")) as run, \
             patch.object(d.w, "verify_auto_peer", return_value="B3110") as verify, \
             patch.object(d.w, "supports_wireless_setup", return_value=False), patch.object(d.w, "ensure_companion"), \
             patch.object(d.w, "pairing_receipt", side_effect=[(3, REVISION), (1, REVISION), (1, REVISION)]), \
             patch.object(d.w, "confirm_pairing", side_effect=[False, True]) as receipt:
            bridge.return_value.status.return_value = {"online": False}
            session = d.Session()
            session.handle("pair", token=headset)
            original = dict(session.pending)
            self.assertTrue(session.handle("status", usbToken="d" * 64)["awaitingConfirmation"])
            run.assert_not_called()
            self.assertTrue(session.handle("status", usbToken=headset)["awaitingConfirmation"])
            self.assertFalse(d.CONFIG.exists())
            receipt.assert_called_once_with(5037, "usb", pin, original["token"], host=original["host"])
            session.handle("status", usbToken=headset)
            self.assertEqual(receipt.call_count, 1)
            session.pairing_usb_retry_at = 0
            state = session.handle("status", usbToken=headset)
            self.assertTrue(state["paired"])
            self.assertFalse(state["awaitingConfirmation"])
            self.assertFalse(state["online"])
            self.assertIn("助手直连尚未建立", state["pairingHint"])
            self.assertEqual(json.loads(d.CONFIG.read_bytes()), original)
            verify.assert_called_with(headset, 5037, "usb")
            with self.assertRaisesRegex(RuntimeError, "助手未连接"):
                session.handle("list")
            bridge.return_value.status.return_value = {"online": True}
            self.assertTrue(session.handle("status")["online"])
            bridge.return_value.list.assert_not_called()
            paired = [event for event in emitted if event["task"] == "电脑与头显配对"]
            stages = {event["stage"]: event for event in paired}
            self.assertEqual(stages["启动助手服务"]["code"], "PAIR_LISTENER_READY")
            self.assertEqual(stages["等待头显同意"]["code"], "PAIR_USB_CONFIRMED")
            self.assertEqual(stages["等待头显同意"]["state"], "succeeded")
            self.assertEqual(sum(event["terminal"] for event in paired), 1)

    def test_usb_receipt_is_not_requested_for_changed_untrusted_or_expired_device(self):
        headset = "a" * 64
        with patch.object(d, "CONFIG") as config, patch.object(d.w, "run") as route, \
             patch.object(d.w, "verify_auto_peer", return_value="") as verify, \
             patch.object(d.w, "confirm_pairing") as receipt:
            config.is_file.return_value = False
            session = d.Session()
            session.pending = dict(headsetToken=headset, token="b" * 64, host="192.168.1.2")
            session.bridge = Mock()
            session.bridge.status.return_value = {"online": False}
            session.deadline = d.time.monotonic() + 180
            route.return_value = ("c" * 64, "B3110", 5037, "different")
            self.assertTrue(session.handle("status", usbToken=headset)["awaitingConfirmation"])
            verify.assert_not_called()
            session.pairing_usb_retry_at = 0
            route.return_value = (headset, "B3110", 5037, "usb")
            self.assertTrue(session.handle("status", usbToken=headset)["awaitingConfirmation"])
            verify.assert_called_once_with(headset, 5037, "usb")
            session.deadline = 0
            self.assertIn("未收到本次配对确认", session.handle("status", usbToken=headset)["pairingHint"])
            receipt.assert_not_called()
            config.unlink.assert_not_called()

    def test_usb_receipt_uses_separate_confirmation_action_with_no_raw_token(self):
        import hashlib
        import hmac
        import subprocess
        pin, secret = "a" * 64, "b" * 64
        nonce = "01" * 32
        proof = hmac.new(secret.encode(), f"VRLinkDeskPairingConfirmation/v1\n{pin}\n{nonce}".encode(),
                         hashlib.sha256).hexdigest()
        with patch.object(d.w.os, "urandom", return_value=b"\x01" * 32), \
             patch.object(d.w, "companion_command", return_value=subprocess.CompletedProcess([], 0,
                          b"Broadcast completed: result=1\r\n")) as command:
            self.assertTrue(d.w.confirm_pairing(5037, "usb", pin, secret))
            server, target, args = command.call_args.args
            self.assertEqual((server, target), (5037, "usb"))
            self.assertIn("--receiver-foreground --include-stopped-packages", args)
            self.assertIn(f".PAIRING_CONFIRMATION -n {d.w.COMPANION_PACKAGE}/.WirelessHeartbeat", args)
            self.assertIn(f"--es pin {pin} --es nonce {nonce} --es proof {proof}", args)
            self.assertNotIn(secret, args)
            command.return_value.stdout = b"Broadcast completed: result=0\n"
            self.assertFalse(d.w.confirm_pairing(5037, "usb", pin, secret))


class WirelessHeartbeatTests(unittest.TestCase):
    HEADSET = "a" * 64
    PIN = "b" * 64
    SECRET = "c" * 64

    def session(self):
        with patch.object(d, "CONFIG") as config:
            config.is_file.return_value = False
            session = d.Session()
        session.peer = dict(headsetToken=self.HEADSET, host="192.168.1.2", token=self.SECRET)
        session.pin = self.PIN
        session.bridge = Mock()
        session.bridge.status.return_value = {"online": False}
        return session

    def test_only_matching_verified_wireless_route_is_reported(self):
        session = self.session()
        with patch.object(d.w, "run", return_value=("d" * 64, "PICO", 5037, "192.168.1.3:5555")) as run, \
             patch.object(d.w, "shell") as shell, patch.object(d.w, "wireless_heartbeat") as heartbeat:
            session.handle("status", wirelessToken="e" * 64)
            run.assert_not_called()
            session.handle("status", wirelessToken=self.HEADSET)
            run.assert_called_once_with("target", wifi_target=True)
            shell.assert_not_called()
            heartbeat.assert_not_called()

    def test_reports_and_clears_wireless_without_marking_transfer_online(self):
        session = self.session()
        route = (5037, "192.168.1.3:5555", self.PIN, self.SECRET)
        with patch.object(d.w, "run", return_value=(self.HEADSET, "PICO", *route[:2])) as run, \
             patch.object(d.w, "auto_lock", return_value=nullcontext()), patch.object(d.w, "shell", return_value="1"), \
             patch.object(d.w, "wireless_heartbeat", return_value=True) as heartbeat:
            state = session.handle("status", wirelessToken=self.HEADSET)
            self.assertFalse(state["online"])
            heartbeat.assert_called_once_with(*route, online=True)
            session.handle("status", wirelessToken=self.HEADSET)
            run.assert_called_once()
            session.handle("status")
            heartbeat.assert_called_once()
            session.handle("status", wirelessToken="", wifiVerificationPending=True)
            heartbeat.assert_called_once()
            session.handle("status", wirelessToken="")
            heartbeat.assert_called_with(*route, online=False)
            count = heartbeat.call_count
            session.close()
            self.assertEqual(heartbeat.call_count, count)

    def test_legacy_peer_uses_only_verified_wifi_and_keeps_its_missing_binding(self):
        session = self.session()
        del session.peer["headsetToken"]
        route = (5037, "192.168.1.3:5555", self.PIN, self.SECRET)
        with patch.object(d.w, "run", return_value=(self.HEADSET, "PICO", *route[:2])) as run, \
             patch.object(d.w, "auto_lock", return_value=nullcontext()), patch.object(d.w, "shell", return_value="1") as shell, \
             patch.object(d.w, "wireless_heartbeat", side_effect=[False, True, True]) as heartbeat:
            session.handle("status", wirelessToken="d" * 64)
            shell.assert_not_called()
            heartbeat.assert_not_called()
            session.heartbeat_retry_at = 0
            session.handle("status", wirelessToken=self.HEADSET)
            self.assertIsNone(session.heartbeat_route)
            session.heartbeat_retry_at = 0
            state = session.handle("status", wirelessToken=self.HEADSET)
            self.assertFalse(state["online"])
            self.assertEqual(state["headsetToken"], "")
            self.assertNotIn("headsetToken", session.peer)
            self.assertTrue(all(call.kwargs == {"wifi_target": True} for call in run.call_args_list))
            heartbeat.assert_called_with(*route, online=True)
            session.handle("status", wirelessToken="")
            heartbeat.assert_called_with(*route, online=False)

    def test_empty_legacy_headset_identity_is_equivalent_to_missing(self):
        peer = dict(headsetToken="", token=self.SECRET)
        self.assertEqual(d.w.wireless_heartbeat_secret(peer, self.HEADSET), self.SECRET)
        self.assertEqual(d.w.wireless_heartbeat_secret(peer, ""), "")

    def test_disconnect_requires_verified_pair_and_pauses_reconnect(self):
        session = self.session()
        session.heartbeat_headset = self.HEADSET
        session.heartbeat_route = (5037, "192.168.1.3:5555", self.PIN, self.SECRET)
        with patch.object(d.w, "auto_lock", return_value=nullcontext()), \
             patch.object(d.w, "verify_auto_peer", return_value="PICO"), \
             patch.object(d.w, "wireless_heartbeat", return_value=True), \
             patch.object(d.w, "auto_state", return_value={"enrolled": True, "tlsEndpoint": "host"}), \
             patch.object(d.w, "save_auto") as save, patch.object(d.w, "via") as via, \
             patch.object(d.w, "peers", return_value=[]):
            self.assertEqual(session.disconnect_wifi(session.peer, session.bridge), {"ok": True})
            save.assert_called_once_with(self.HEADSET, enabled=False, enrolled=True, paused=True, tls_endpoint="host")
            via.assert_called_once_with(5037, "disconnect", "192.168.1.3:5555")
            with self.assertRaises(d.ProtocolError):
                session.disconnect_wifi(session.peer, session.bridge)

    def test_disconnect_rejects_wrong_pair_and_failed_signature(self):
        session = self.session()
        session.heartbeat_headset = self.HEADSET
        session.heartbeat_route = (5037, "192.168.1.3:5555", self.PIN, self.SECRET)
        with patch.object(d.w, "auto_lock", return_value=nullcontext()), \
             patch.object(d.w, "verify_auto_peer", return_value="PICO"), \
             patch.object(d.w, "wireless_heartbeat", return_value=False), patch.object(d.w, "via") as via:
            with self.assertRaises(d.ProtocolError):
                session.disconnect_wifi(session.peer, session.bridge)
            session.peer["headsetToken"] = "d" * 64
            with self.assertRaises(d.ProtocolError):
                session.disconnect_wifi(session.peer, session.bridge)
            via.assert_not_called()

    def test_usb_status_requires_matching_pair_and_legacy_signature(self):
        session = self.session()
        with patch.object(d.time, "monotonic", return_value=42):
            session.handle("status", usbToken=self.HEADSET)
            self.assertEqual(session.bridge.usb_seen, 42)
            session.handle("status", usbToken="d" * 64)
            self.assertIsNone(session.bridge.usb_seen)
            del session.peer["headsetToken"]
            with patch.object(session, "verify_legacy_usb", return_value=False):
                session.handle("status", usbToken=self.HEADSET)
                self.assertIsNone(session.bridge.usb_seen)
            with patch.object(session, "verify_legacy_usb", return_value=True):
                session.handle("status", usbToken=self.HEADSET)
                self.assertEqual(session.bridge.usb_seen, 42)
                session.handle("status", usbToken="")
                self.assertIsNone(session.bridge.usb_seen)

    def test_legacy_usb_verifies_device_and_pairing_signature(self):
        session = self.session()
        del session.peer["headsetToken"]
        with patch.object(d.w, "run", return_value=(self.HEADSET, "PICO", 5037, "usb")), \
             patch.object(d.w, "pairing_status", side_effect=[1, 0]) as status:
            self.assertTrue(session.verify_legacy_usb(self.HEADSET))
            status.assert_called_once_with(self.HEADSET, 5037, "usb", session.peer)
            self.assertFalse(session.verify_legacy_usb(self.HEADSET))

    def test_computer_name_is_not_network_address(self):
        with patch.object(d.w.sys, "platform", "darwin"), patch.object(d.w.subprocess, "check_output",
                return_value="客厅的 Mac Mini\n") as scutil:
            self.assertEqual(d.w.computer_name(), "客厅的 Mac Mini")
            self.assertEqual(scutil.call_args.args[0][-1], "ComputerName")
            scutil.return_value = "192.168.1.10"
            self.assertEqual(d.w.computer_name(), "")
        with patch.object(d.w.sys, "platform", "win32"), patch.object(d.w, "windows", True), \
                patch.dict(d.w.os.environ, {"COMPUTERNAME": "OFFICE-PC"}):
            self.assertEqual(d.w.computer_name(), "OFFICE-PC")

    def test_broadcast_signs_canonical_payload_without_transmitting_pairing_key(self):
        import re
        with patch.object(d.time, "time_ns", return_value=1_800_000_000_000_000_000), \
             patch.object(d.w, "computer_name", return_value="客厅 电脑"), \
             patch.object(d.w, "companion_command", return_value=Mock(returncode=0, stdout=b"Broadcast completed: result=1\n")) as command:
            self.assertTrue(d.w.wireless_heartbeat(5037, "wireless", self.PIN, self.SECRET, True))
        server, device, sent = command.call_args.args
        self.assertEqual((server, device), (5037, "wireless"))
        self.assertNotIn(self.SECRET, sent)
        self.assertIn(f"--es pin {self.PIN} --es timestamp 1800000000000", sent)
        proof = re.search(r"--es proof ([0-9a-f]{64}) --ez online true", sent)
        self.assertIsNotNone(proof)
        payload = f"VRLinkDeskWirelessHeartbeat/v1\n{self.PIN}\n1800000000000\ntrue"
        self.assertEqual(proof[1], d.w.hmac.digest(self.SECRET.encode(), payload.encode(), "sha256").hex())
        name_fields = re.search(r"--es computerName ([A-Za-z0-9_-]+) --es nameProof ([0-9a-f]{64})$", sent)
        self.assertIsNotNone(name_fields)
        self.assertEqual(name_fields[1], "5a6i5Y6FIOeUteiEkQ")
        self.assertEqual(name_fields[2], d.w.hmac.digest(self.SECRET.encode(),
                         f"{payload}\n{name_fields[1]}".encode(), "sha256").hex())

    def test_disconnect_reports_only_the_paired_route_before_teardown(self):
        target = "192.168.1.3:5555"
        for result, legacy in ((True, False), (OSError("disconnected"), False), (True, True)):
            self.assert_disconnect_reports_first("disconnect", target, ("disconnect", target), result, legacy)

    def test_system_shutdown_signed_for_one_paired_headset(self):
        stamp = "1700000000000"
        with patch.object(d.w, "certificate_pin", return_value=self.PIN), patch.object(d.w, "companion_command") as send:
            send.return_value.returncode = 0
            send.return_value.stdout = b"Broadcast completed: result=1\n"
            d.w.stop_companion_automatic(5037, "usb", self.SECRET, stamp)
            payload = f"VRLinkDeskWirelessStop/v1\n{self.PIN}\n{stamp}".encode()
            proof = d.w.hmac.digest(self.SECRET.encode(), payload, "sha256").hex()
            self.assertIn("--receiver-foreground --include-stopped-packages", send.call_args.args[2])
            self.assertIn(f"--es timestamp {stamp} --es proof {proof}", send.call_args.args[2])
            send.return_value.stdout = b"Broadcast completed: result=0\n"
            with self.assertRaises(d.w.PairedTLSError):
                d.w.stop_companion_automatic(5037, "usb", self.SECRET, stamp)

    def assert_disconnect_reports_first(self, mode, target, adb_args, result, legacy=False):
        with self.subTest(mode=mode, result=result), patch.object(d.w, "DIRECT_FOLDER") as folder, \
                 patch.object(d.w, "local_servers", return_value=[]), \
                 patch.object(d.w, "peers", side_effect=[[[target, "device"]], []]), \
                 patch.object(d.w, "read_records", return_value={self.HEADSET: ["192.168.1.3", "PICO"]}), \
                 patch.object(d.w, "identity", return_value=(self.HEADSET, "PICO")), \
                 patch.object(d.w, "auto_state", return_value={}), \
                 patch.object(d.w, "auto_lock", return_value=nullcontext()), \
                 patch.object(d.w.time, "sleep"), \
                 patch.object(d.w, "certificate_pin", return_value=self.PIN), \
                 patch.object(d.w, "pairing_status", return_value=1), \
                 patch.object(d.w, "verify_auto_peer", return_value="PICO") as verify, \
                 patch.object(d.w, "wireless_heartbeat", side_effect=[result]) as heartbeat, \
                 patch.object(d.w, "via") as via:
            peer = self.session().peer
            if legacy:
                del peer["headsetToken"]
            folder.__truediv__.return_value.read_text.return_value = json.dumps(peer)
            via.side_effect = lambda *args: heartbeat.assert_called_once_with(None, target, self.PIN, self.SECRET, False)
            d.w.run(mode)
            verify.assert_called_once_with(self.HEADSET, None, target)
            via.assert_called_once_with(None, *adb_args)

    def test_disconnect_never_signs_for_an_explicitly_different_headset(self):
        with patch.object(d.w, "DIRECT_FOLDER") as folder, patch.object(d.w, "verify_auto_peer") as verify, \
             patch.object(d.w, "wireless_heartbeat") as heartbeat:
            folder.__truediv__.return_value.read_text.return_value = json.dumps(self.session().peer)
            d.w.report_wireless_disconnect("d" * 64, [(None, "192.168.1.3:5555")])
            verify.assert_not_called()
            heartbeat.assert_not_called()
