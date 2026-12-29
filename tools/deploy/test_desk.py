import os
import shlex
from contextlib import nullcontext
from tempfile import TemporaryDirectory
from pathlib import Path
import unittest
from unittest.mock import patch, Mock

os.environ.setdefault('FORGE_ROOT', os.getcwd())
import desk
import packages
import wireless as w


class CastPreparationTests(unittest.TestCase):
    def test_prepare_requires_matching_pico_wlan_and_active_request(self):
        addr = "192.168.2.5"
        for key, vendor, ip, cancelled in [
                ("other", "pico", addr, False), ("target", "quest", addr, False),
                ("target", "pico", "192.168.2.6", False), ("target", "pico", addr, True),
                ("target", "pico", addr, False)]:
            adb = Mock(side_effect=["2: wlan0 inet " + addr + "/24", "Status: ok"])
            with patch.object(desk, "bind", return_value=(key, vendor, adb)):
                result = desk.prepare_cast("target", ip, cancelled=lambda: cancelled)
            allowed = key == "target" and vendor == "pico" and ip == addr and not cancelled
            self.assertEqual(result["opened"], allowed)
            self.assertEqual(adb.call_count == 2, allowed)
            if allowed:
                adb.assert_called_with("shell", "am", "start", "-W", "-a", "android.intent.action.MAIN",
                                       "-n", "com.pvr.picocast/.view.CastMainActivity", verify=True, timeout=8)


class LocalProtectionTests(unittest.TestCase):
    def test_windows_rules_are_local_and_scoped_to_device(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as home, patch.object(w, "folder", Path(home)), \
                patch.object(w, "windows", True), patch.object(desk, "bind", side_effect=RuntimeError("offline")) as bind:
            key = "a" * 64
            self.assertEqual(desk.clean(key, "protect", "DCIM")["protected"], ["DCIM"])
            self.assertEqual(desk.clean("b" * 64, "state")["protected"], [])
            self.assertEqual(desk.clean(key, "unprotect", "DCIM")["protected"], [])
            with self.assertRaises(RuntimeError):
                desk.clean("../bad", "protect", "DCIM")
            bind.assert_not_called()
            with self.assertRaisesRegex(RuntimeError, "offline"):
                desk.clean(key, "safe")
            bind.assert_called_once_with(key)


class AppCatalogTests(unittest.TestCase):
    def test_basic_list_is_emitted_before_catalog_without_requery(self):
        seen = []
        def call(*args, **kwargs):
            if args[:2] == ("shell", "pm"):
                return "package:com.example.demo"
            if "AppCatalog" in args:
                self.assertEqual(seen[0][0]["name"], "com.example.demo")
                return '{"package":"com.example.demo","name":"测试应用","icon":"","size":42}'
            return ""
        adb = Mock(side_effect=call)
        with patch.object(desk, "bind", return_value=("key", "pico", adb)), patch.object(desk.Path, "is_file", return_value=True):
            result = desk.apps("key", on_basic=seen.append)
        self.assertEqual(seen[0][0]["name"], "com.example.demo")
        self.assertEqual(result[0]["name"], "测试应用")
        self.assertEqual(sum(args.args[:2] == ("shell", "pm") for args in adb.call_args_list), 1)

    def fetch(self, result):
        adb = Mock(side_effect=["package:com.example.demo", "", "", result, ""])
        with patch.object(desk, "bind", return_value=("key", "pico", adb)), patch.object(desk.Path, "is_file", return_value=True):
            items = desk.apps("key")
        self.assertEqual(adb.call_args.args[:3], ("shell","rm","-f"))
        self.assertEqual(adb.call_args.args[-1], adb.call_args_list[1].args[-1])
        return items

    def test_display_and_target(self):
        self.assertEqual(self.fetch('{"package":"com.example.demo","name":"测试应用","icon":"YWJj","size":8100000000}'),
                         [dict(package="com.example.demo",name="测试应用",icon="YWJj",size=8100000000)])

    def test_restricted_firmware(self):
        self.assertEqual(self.fetch(RuntimeError("受限"))[0]["size"], -1)

    def test_cannot_add_an_unlisted_package(self):
        items = self.fetch('{"package":"com.unknown","name":"无关应用","size":42}')
        self.assertEqual([x["package"] for x in items],["com.example.demo"])


class Diagnostics(unittest.TestCase):
    def test_vr_entry_and_latest_exit(self):
        adb = Mock(side_effect=["package:com.example.app", "No activity found",
                               "com.example.app/.VR", "reason=5 (CRASH NATIVE) reason=6 (ANR)"])
        with patch.object(desk, "bind", return_value=("key", "pico", adb)):
            self.assertEqual(desk.diagnose("key", "com.example.app"), "已安装 · 有 VR 入口 · 最近退出原因：原生库崩溃")

    def test_missing_history(self):
        adb = Mock(side_effect=["package:com.example.app", "com.example.app/.Main", ""])
        with patch.object(desk, "bind", return_value=("key", "pico", adb)):
            self.assertIn("未读到退出记录", desk.diagnose("key", "com.example.app"))

    def test_disconnect_hides_transport_details(self):
        with patch.object(desk, "bind", side_effect=OSError("private")):
            with self.assertRaisesRegex(RuntimeError, "^诊断中断，请检查头显连接后重试。$"):
                desk.diagnose("key", "com.example.app")

    def test_changed_headset(self):
        adb = Mock(side_effect=["package:com.example.app", "com.example.app/.Main", ""])
        with patch.object(desk, "bind", side_effect=[("key","pico",adb), RuntimeError("目标头显已变化")]):
            with self.assertRaisesRegex(RuntimeError, "变化"):
                desk.diagnose("key", "com.example.app")

    def test_unlisted_package(self):
        adb = Mock(return_value="package:com.example.app")
        with patch.object(desk, "bind", return_value=("key", "pico", adb)):
            with self.assertRaisesRegex(RuntimeError, "未列出"):
                desk.diagnose("key", "com.other.app")
        self.assertEqual(adb.call_count, 1)


class ConnectionRecovery(unittest.TestCase):
    def test_mac_nodaemon_and_fork_servers_skip_forward_listeners(self):
        listeners = "p10\ncadb\nn127.0.0.1:5041\nn127.0.0.1:9876\np11\ncadb\nn127.0.0.1:5037\np12\ncadb\nn127.0.0.1:5123\n"
        processes = "10 adb -P 5041 nodaemon server\n11 adb -L tcp:5037 fork-server server\n12 adb -P 5123 forward tcp:5123 tcp:5555\n"
        with patch.object(w,'windows',False), patch.object(w.sys,'platform','darwin'), \
             patch.object(w.os,'getuid',return_value=501,create=True), \
             patch.object(w.subprocess,'run',side_effect=[Mock(stdout=listeners),Mock(stdout=processes)]):
            self.assertEqual(w.local_servers(),[5037,5041])

    def test_route_fallback_reuses_another_server(self):
        with patch.object(w, 'via', side_effect=['No route to host','connected']), \
             patch.object(w, 'peers',return_value=[['headset:5555','device']]), \
             patch.object(w,'network_server') as start:
            self.assertEqual(w.connect_route(1111,[1111,2222],'headset:5555'),2222)
            start.assert_not_called()

    def test_private_fallback_once_only(self):
        path = Mock()
        path.read_text.side_effect = [FileNotFoundError(), '3333']
        from unittest.mock import MagicMock
        directory = MagicMock()
        directory.__truediv__.return_value = path
        with patch.object(w, 'folder',directory), patch.object(w.socket,'create_connection'), \
             patch.object(w, 'via',return_value='No route to host'), \
             patch.object(w, 'peers',return_value=[['headset:5555','device']]), \
             patch.object(w,'network_server',return_value=3333) as start:
            self.assertEqual(w.connect_route(1111,[1111,2222],'headset:5555'),3333)
            with self.assertRaisesRegex(RuntimeError, '隐私'):
                w.connect_route(1111,[1111,2222,3333],'headset:5555')
            start.assert_called_once()

    def test_binding_change_blocks_uninstall(self):
        with patch.object(w,'run',return_value=('new','Quest 3',123,'dev')), \
             patch.object(desk.subprocess,'Popen') as child:
            with self.assertRaisesRegex(RuntimeError,'变化'):
                desk.uninstall('old','com.example.app')
            child.assert_not_called()

    def test_retry_requires_same_headset(self):
        route = ("known", "pico", 123, "127.0.0.1:5555")
        with patch.object(w, "run", return_value=route), patch.object(w, "via") as reconnect, \
             patch.object(w, "identity", side_effect=[desk.subprocess.CalledProcessError(1, "adb"), ("other","pico")]), \
             patch.object(desk.subprocess, "Popen") as child:
            with self.assertRaisesRegex(RuntimeError, "变化"):
                desk.bind("known")[2]("push","file","remote")
            reconnect.assert_called_once()
            child.assert_not_called()

    def test_install_never_retried_after_disconnect(self):
        with patch.object(w, "run", return_value=("known", "pico", 123, "127.0.0.1:5555")), \
             patch.object(w, "identity", side_effect=desk.subprocess.TimeoutExpired("adb", 12)), \
             patch.object(w, "via") as reconnect:
            with self.assertRaisesRegex(RuntimeError, "重连"):
                desk.bind("known")[2]("install","-r","file")
            reconnect.assert_not_called()

    def test_commit_protected_against_late_cancel(self):
        cancel = [False]
        def fake_bind(token, stopped):
            return token, 'pico', stopped
        def fake_install(path, stopped, vendor, emit, cancelled, *, original=False, follow=False):
            emit(78,'正在安装 APK')
            cancel[0] = True
            emit(95,'正在应用已校验的 OBB')
            self.assertFalse(stopped())
        with patch.object(desk,'bind',fake_bind), patch.object(packages,'install',fake_install):
            desk.install('known','a.apk',lambda *_:None,lambda:cancel[0])


class DeepCleaningTests(unittest.TestCase):
    package = 'com.example.player'
    component = 'com.android.settings/.Settings$AppStorageSettingsActivity'

    def setUp(self):
        self.adb = Mock(side_effect=self.invoke)
        self.rules = []
        self.processes = 'UID 0 2000'
        self.target = self.package
        self.resolver = self.component
        self.row = dict(package=self.package, cacheSize=500, cacheUid=10100)
        for p in (patch.object(desk, 'bind', return_value=('key','pico',self.adb)),
                  patch.object(desk.cleanup, 'run_catalog', side_effect=lambda *a: desk.json.dumps(self.row)),
                  patch.object(desk.cleanup, 'run', return_value=dict(protected=self.rules))):
            p.start()
            self.addCleanup(p.stop)

    def invoke(self, *args, **kw):
        self.assertTrue(args[0] == 'shell')
        if args[1:4] == ('pm','list','packages'):
            return 'package:' + self.package
        self.assertTrue(kw['verify'])
        if args[1:3] == ('am','get-current-user'):
            return '0'
        if args[1] == 'ps':
            return self.processes
        if args[1:4] == ('cmd','package','resolve-activity'):
            return self.resolver
        if args[1:3] == ('am','start'):
            self.assertIn('package:'+self.package, args)
            return 'Status: ok'
        if args[1:] == ('dumpsys','activity','activities'):
            line = 'ActivityRecord{abc u0 ' + self.component + ' t55}'
            return ('topResumedActivity=' + line + '\n* Hist  #0: ' + line +
                    '\n  Intent { act=com.android.settings.APP_STORAGE_SETTINGS dat=package:' + self.target + ' }')
        self.fail('unexpected command')

    def test_only_opens_storage(self):
        result = desk.deep('key',self.package)
        self.assertIn('只点', result['message'])
        self.assertEqual(result['before'], 500)
        self.assertFalse(any('clear' in str(call) or 'input' in str(call) for call in self.adb.call_args_list))

    def test_wrong_target_is_not_success(self):
        self.target += '.other'
        with self.assertRaises(RuntimeError):
            desk.deep('key',self.package)

    def test_fail_closed(self):
        for case in ('protected','active','resolver','empty','no_uid'):
            self.rules[:] = ['Android/data/'+self.package+'/files'] if case=='protected' else []
            self.processes = 'UID 0 10100' if case=='active' else 'UID 0'
            self.resolver = 'untrusted/.Activity' if case=='resolver' else self.component
            self.row.update(cacheSize=0 if case=='empty' else 10,cacheUid=None if case=='no_uid' else 10100)
            with self.assertRaises(RuntimeError):
                desk.deep('key',self.package)
        self.assertFalse(any('start' in call.args for call in self.adb.call_args_list))

    def test_invalid_input(self):
        for token, pkg in [('',self.package),('key','com.example.invalid;foo'),('key','com.unlisted.app')]:
            with self.assertRaises(RuntimeError):
                desk.deep(token,pkg)


class ScreenshotSafetyTests(unittest.TestCase):
    def test_preview_keeps_gallery_files_when_origin_is_ambiguous(self):
        result = '{"androidAppfunctionsReturnValue":[{"success":[true],"code":[0]}]}'
        gallery = "Screenshot_2026.12.20-12.34.56.jpeg\nScreenshot_2026.12.20-12.34.57.jpeg"
        adb = Mock(side_effect=["", result, gallery, gallery])
        with self.assertRaisesRegex(RuntimeError, "同时保存了多张截图"):
            desk._app_function_screenshot(adb, temporary=True)
        self.assertEqual(adb.call_count, 4)
        self.assertTrue(all(call.args[:2] != ("shell", "rm") for call in adb.call_args_list))


class CaptureCleaningTests(unittest.TestCase):
    screenshot = "Screenshot_2026.12.20-12.34.56.jpeg"
    recording = "ScreenRecording_2026.12.20-12.34.56.mp4"

    def setUp(self):
        self.adb = Mock()
        binding = patch.object(desk, "bind", return_value=("key", "pico", self.adb))
        binding.start()
        self.addCleanup(binding.stop)

    @staticmethod
    def rows(*entries):
        return "captures\0" + "".join(f"{name}\0{signature}\0" for name, signature in entries)

    def test_cli_preview_and_confirm_select_only_screenshots(self):
        listing = self.rows((self.screenshot, "one"), (self.recording, "two"),
                            (f"unrelated\n{self.screenshot}", "three"),
                            (f"nested/{self.screenshot}", "four"))
        self.adb.side_effect = [listing, listing, ""]
        with patch("builtins.print") as printed:
            plan = desk.main("capture-plan", "key", "screenshots")
            self.assertEqual(desk.json.loads(printed.call_args.args[0]), plan)
        self.assertEqual(plan["count"], 1)
        self.assertEqual(desk.clear_screenshots("key", plan["stamp"]), {"ok": True, "count": 1})
        delete = self.adb.call_args
        self.assertEqual(shlex.split(delete.args[1])[-3:], ["DCIM/Screenshots", self.screenshot, "one"])
        self.assertTrue(delete.kwargs["verify"])

    def test_stale_snapshot_checks_content_metadata_and_names(self):
        before = self.rows((self.recording, "one"))
        for changed in (self.rows((self.recording, "two")), self.rows()):
            with self.subTest(changed=changed):
                self.adb.reset_mock()
                self.adb.side_effect = [before, changed]
                plan = desk.capture_plan("key", "recordings")
                with self.assertRaisesRegex(RuntimeError, "重新预览"):
                    desk.clear_recordings("key", plan["stamp"])
                self.assertEqual(self.adb.call_count, 2)

    def test_recording_filter_and_legacy_clear(self):
        self.adb.side_effect = [self.rows(("personal.mp4", "one"), (self.recording.upper(), "two")), ""]
        self.assertEqual(desk.clear_recordings("key")["count"], 1)
        self.assertEqual(shlex.split(self.adb.call_args.args[1])[-3:],
                         ["DCIM/ScreenRecording", self.recording.upper(), "two"])

    def test_native_screenshot_formats(self):
        prefix = self.screenshot.rsplit(".", 1)[0]
        self.adb.return_value = self.rows(*((f"{prefix}.{suffix}", suffix)
                                         for suffix in ("jpg", "jpeg", "png", "webp")))
        self.assertEqual(desk.capture_plan("key", "screenshots")["count"], 3)

    def test_disconnect_makes_no_further_delete_attempts(self):
        another = "Screenshot_2026.12.20-12.34.57.jpeg"
        self.adb.side_effect = [self.rows((self.screenshot, "one"), (another, "two")),
                                ConnectionError("offline")]
        with self.assertRaisesRegex(RuntimeError, "清理已停止"):
            desk.clear_screenshots("key")
        self.assertEqual(self.adb.call_count, 2)

    def test_empty_preview_and_malformed_listing(self):
        self.adb.side_effect = [self.rows(), "captures\0" + self.screenshot + "\0"]
        self.assertEqual(desk.capture_plan("key", "recordings")["count"], 0)
        with self.assertRaisesRegex(RuntimeError, "列表不完整"):
            desk.clear_screenshots("key")
        with self.assertRaisesRegex(RuntimeError, "类型无效"):
            desk.capture_plan("key", "other")
        self.assertEqual(self.adb.call_count, 2)


if __name__ == '__main__':
    unittest.main()


class TestAwakeTests(unittest.TestCase):
    backup_key = "vr_linkdesk_sleep_seconds"

    def setUp(self):
        self.current = "30"
        self.backup = None
        self.accept_function = True
        self.enable_changes_timeout = True
        self.save_backup = True
        self.app_restore = None
        self.operations = []
        self.adb = Mock(side_effect=self.invoke)
        self.restore = Mock(return_value=False)
        restore_patch = patch.object(desk, "_restore_sleep_menu", self.restore, create=True)
        restore_patch.start()
        self.addCleanup(restore_patch.stop)

    def invoke(self, *args, **kwargs):
        self.assertEqual(args[0], "shell")
        command = args[1:]
        if len(command) == 1 and command[0].startswith("dumpsys app_function | "):
            self.operations.append(("probe", self.current))
            return "unavailable" if self.current is None else f"{self.current}\nsupported"
        if command[:1] == ("settings",):
            verb = command[1]
            self.assertEqual(command[2:4], ("global", self.backup_key))
            if verb == "get":
                self.operations.append(("get", self.backup))
                return self.backup or "null"
            self.assertTrue(kwargs["verify"])
            if verb == "put":
                value = str(command[4])
                self.operations.append(("save", value))
                if self.save_backup:
                    self.backup = value
                return ""
            if verb == "delete":
                self.operations.append(("delete", self.backup, self.current))
                self.backup = None
                return ""
        if command[:3] == ("cmd", "app_function", "execute-app-function"):
            self.assertTrue(kwargs["verify"])
            status = desk.json.loads(shlex.split(command[command.index("--parameters") + 1])[0])["status"]
            self.operations.append(("function", status))
            if not self.accept_function:
                return "{}"
            if status == "off" and self.enable_changes_timeout:
                self.current = "-1"
            if status == "on" and self.app_restore is not None:
                self.current = self.app_restore
            return '{"androidAppfunctionsReturnValue":[{"success":[true],"code":[2000]}]}'
        if command == ("cmd", "power", "wakeup"):
            self.assertTrue(kwargs["verify"])
            self.operations.append(("wake",))
            return ""
        if command[:2] == ("am", "broadcast"):
            self.assertEqual(command[-1], "com.picoforge.linkdesk.companion.AWAKE_CHANGED")
            return ""
        if command == ("dumpsys", "power"):
            return "mWakefulness=Awake"
        self.fail(f"unexpected command {command!r}")

    def call(self, action, kind="pico"):
        with patch.object(desk, "bind", return_value=("key", kind, self.adb)):
            return desk.test_awake("key", action)

    def test_enable_saves_and_verifies_before_changing_policy_or_waking(self):
        self.assertTrue(self.call("on")["enabled"])
        self.assertEqual(self.backup, "30")
        order = [("save", "30"), ("get", "30"), ("function", "off"), ("wake",), ("probe", "-1")]
        indices = [self.operations.index(item) for item in order]
        self.assertEqual(indices, sorted(indices))

    def test_repeated_enable_preserves_original_timeout(self):
        self.call("on")
        self.operations.clear()
        self.assertTrue(self.call("on")["enabled"])
        self.assertEqual(self.backup, "30")
        self.assertFalse(any(item[0] in ("save", "function") for item in self.operations))

    def test_unverified_backup_blocks_enable(self):
        self.save_backup = False
        with self.assertRaises(RuntimeError):
            self.call("on")
        self.assertEqual(self.current, "30")
        self.assertNotIn(("function", "off"), self.operations)
        self.assertNotIn(("wake",), self.operations)

    def test_close_restores_exact_prior_timeout_and_verifies_before_clearing_backup(self):
        self.call("on")
        self.operations.clear()

        def select_timeout(adb, original):
            self.assertIs(adb, self.adb)
            self.assertEqual(str(original), "30")
            self.assertIn(("function", "on"), self.operations)
            self.assertEqual(self.current, "-1")
            self.current = "30"
            return True

        self.restore.side_effect = select_timeout
        result = self.call("off")
        self.assertFalse(result["enabled"])
        self.assertIsNone(self.backup)
        self.assertEqual(self.restore.call_count, 1)
        self.assertLess(self.operations.index(("probe", "30")),
                        self.operations.index(("delete", "30", "30")))

    def test_native_restoration_needs_no_menu(self):
        self.current, self.backup = "-1", "60"
        self.app_restore = "60"
        self.assertFalse(self.call("off")["enabled"])
        self.restore.assert_not_called()
        self.assertIsNone(self.backup)

    def test_opening_settings_or_unverified_menu_is_not_restoration(self):
        self.current, self.backup = "-1", "60"
        self.restore.return_value = True
        with self.assertRaisesRegex(RuntimeError, "未确认恢复"):
            self.call("off")
        self.assertEqual(self.restore.call_count, 1)
        self.assertEqual(self.backup, "60")
        self.assertFalse(any(item[0] == "delete" for item in self.operations))

    def test_restore_error_retains_backup(self):
        self.current, self.backup = "-1", "60"
        self.restore.side_effect = RuntimeError("设置页不可用")
        with self.assertRaises(RuntimeError):
            self.call("off")
        self.assertEqual(self.restore.call_count, 1)
        self.assertEqual(self.backup, "60")

    def test_finite_timeout_other_than_original_does_not_clear_backup(self):
        self.current, self.backup = "-1", "60"
        self.app_restore = "10"
        with self.assertRaisesRegex(RuntimeError, "未确认恢复"):
            self.call("off")
        self.assertEqual(self.backup, "60")
        self.restore.assert_called_once_with(self.adb, "60", "10")

    def test_correct_firmware_default_from_verified_menu(self):
        self.current, self.backup, self.app_restore = "-1", "60", "10"
        self.restore.side_effect = lambda adb, original, current: setattr(self, "current", original)
        self.assertFalse(self.call("off")["enabled"])
        self.assertEqual(self.current, "60")
        self.assertIsNone(self.backup)

    def test_missing_original_does_not_guess_or_change_timeout(self):
        self.current = "-1"
        with self.assertRaisesRegex(RuntimeError, "没有可核验的原息屏时间"):
            self.call("off")
        self.assertEqual(self.operations, [("probe", "-1"), ("get", None)])
        self.restore.assert_not_called()

    def test_finite_manual_change_is_preserved(self):
        self.current, self.backup = "300", "30"
        self.assertFalse(self.call("off")["enabled"])
        self.assertEqual(self.current, "300")
        self.assertFalse(any(item[0] in ("function", "wake", "save") for item in self.operations))
        self.restore.assert_not_called()

    def test_empty_timeout_is_not_confirmed_off(self):
        self.current = ""
        with self.assertRaisesRegex(RuntimeError, "未读到原息屏时间"):
            self.call("status")
        self.assertEqual(self.operations, [("probe", "")])

    def test_status_does_not_modify_the_headset(self):
        self.assertFalse(self.call("status")["enabled"])
        self.assertEqual(self.operations, [("probe", "30")])

    def test_unsupported_and_unknown(self):
        self.assertFalse(self.call("on", "quest")["supported"])
        self.adb.assert_not_called()
        self.current = None
        self.assertFalse(self.call("on")["supported"])
        self.current = "999"
        with self.assertRaises(RuntimeError):
            self.call("on")
        self.assertEqual(self.operations, [("probe", None), ("probe", "999")])

    def test_rejected_and_unverified_enable_never_report_success(self):
        self.accept_function = False
        with self.assertRaises(RuntimeError):
            self.call("on")
        self.accept_function = True
        self.enable_changes_timeout = False
        with self.assertRaises(RuntimeError):
            self.call("on")
        self.assertEqual(self.current, "30")


class RecordingQualityTests(unittest.TestCase):
    @staticmethod
    def movie(width, height):
        def box(kind, payload):
            return (len(payload) + 8).to_bytes(4, "big") + kind + payload
        video = box(b"avc1", b"\x00" * 24 + width.to_bytes(2, "big") + height.to_bytes(2, "big"))
        description = box(b"stsd", b"\x00" * 7 + b"\x01" + video)
        handler = box(b"hdlr", b"\x00" * 8 + b"vide")
        media = box(b"mdia", handler + box(b"minf", box(b"stbl", description)))
        audio = box(b"trak", box(b"mdia", box(b"hdlr", b"\x00" * 8 + b"soun")))
        return box(b"ftyp", b"isom") + box(b"moov", audio + box(b"trak", media))

    def setUp(self):
        self.values = {"debug.pxr.cap." + k: "" for k in desk._CAPTURE_PROPERTIES}
        self.pid = "100"
        self.restarts = 0
        self.reject = None
        self.adb = Mock(side_effect=self.call)

    def call(self, *args, **kwargs):
        self.assertTrue(kwargs.get("verify"))
        if args[:2] == ("shell", "getprop"):
            return "B3110" if args[2] == "ro.product.model" else self.values[args[2]]
        if args[1].startswith("setprop "):
            _, key, value = shlex.split(args[1])
            if key != self.reject:
                self.values[key] = value
        elif args[:3] == ("shell", "am", "force-stop"):
            self.restarts += 1
            # PICO OS 6.3.3 can retain the main SystemUI process across a refresh.
            self.pid = "100"
        elif args[1] == "pidof com.picoxr.systemui || true":
            return self.pid
        else:
            self.fail(f"Unexpected adb call: {args}")
        return ""

    def test_quality_controls_both_property_pairs_and_restarts_once(self):
        self.assertEqual(desk.recording_dimensions("4K"), (3840, 2160))
        self.assertEqual(desk.recording_dimensions("2K"), (2560, 1440))
        with patch.object(desk.time, "sleep"):
            self.assertTrue(desk.set_recording_resolution(self.adb, "4K"))
            self.assertFalse(desk.set_recording_resolution(self.adb, "4K"))
        self.assertEqual(tuple(self.values.values()), ("3840", "2160", "3840", "2160"))
        self.assertEqual(self.restarts, 1)

    def test_failed_property_update_rolls_back_without_restarting(self):
        self.reject = "debug.pxr.cap.vision_w"
        with patch.object(desk.time, "sleep"), self.assertRaisesRegex(RuntimeError, "已恢复原设置"):
            desk.set_recording_resolution(self.adb, "2K")
        self.assertEqual(tuple(self.values.values()), ("", "", "", ""))
        self.assertEqual(self.restarts, 0)

    def test_invalid_quality_and_unrelated_model_are_rejected(self):
        with self.assertRaisesRegex(RuntimeError, "清晰度无效"):
            desk.set_recording_resolution(self.adb, "720p")
        self.adb.assert_not_called()
        self.adb.side_effect = None
        self.adb.return_value = "PICO 4"
        with self.assertRaisesRegex(RuntimeError, "尚未支持"):
            desk.set_recording_resolution(self.adb, "4K")
        self.adb.assert_called_once_with("shell", "getprop", "ro.product.model", verify=True, timeout=8)

    def test_video_dimensions_comes_from_video_track_after_audio(self):
        with TemporaryDirectory() as temp:
            path = Path(temp) / "clip.mp4"
            path.write_bytes(self.movie(2560, 1440))
            self.assertEqual(desk.video_dimensions(path), (2560, 1440))
            with self.assertRaisesRegex(RuntimeError, "结构不完整"):
                path.write_bytes(self.movie(3840, 2160)[:-1])
                desk.video_dimensions(path)

    def test_recording_lock_rejects_concurrent_start_but_releases_for_next(self):
        with TemporaryDirectory() as temp, patch.object(desk.w, "folder", Path(temp)):
            with desk.recording_lock("verified"):
                with self.assertRaisesRegex(RuntimeError, "正在录制"):
                    with desk.recording_lock("verified"):
                        self.fail("Second owner acquired the same lock")
            with desk.recording_lock("verified"):
                pass

    def test_native_size_mismatch_is_reported_without_rewriting_or_deleting_video(self):
        movie = self.movie(1920, 1080)
        native = "/sdcard/DCIM/ScreenRecording/ScreenRecording_2026.12.20-12.30.00.mp4"
        token, session = "headset", "a" * 32
        def transfer(*args, **kwargs):
            if args[0] == "exec-out":
                kwargs["destination"].write(movie)
                return b""
            if args[1].startswith("dumpsys app_function"):
                return "yes"
            if args[:2] == ("shell", "stat"):
                return str(len(movie))
            if args[:2] in (("shell", "rm"), ("shell", "rmdir")):
                self.assertNotIn(native, args)
                return ""
            self.fail(f"Unexpected adb call: {args}")
        adb = Mock(side_effect=transfer)
        with TemporaryDirectory() as temp, patch.object(desk.Path, "home", return_value=Path(temp)), \
                patch.object(desk.w, "folder", Path(temp)), patch.object(desk, "bind", return_value=(token, "pico", adb)), \
                patch.object(desk, "_pico_record", return_value=native) as record:
            with self.assertRaisesRegex(RuntimeError, "实际尺寸为 1920×1080"):
                desk.recording(token, session, "start", "4K")
            record.assert_called_once_with(adb, "/data/local/tmp/linkdesk-" + session, "4K")
            paths = list(Path(temp).rglob("*.mp4"))
            self.assertEqual(len(paths), 1)
            self.assertEqual(paths[0].read_bytes(), movie)
            adb.assert_any_call("shell", "rm", "-f", "/data/local/tmp/linkdesk-" + session + "/stop", verify=True, timeout=10)
            adb.assert_any_call("shell", "rmdir", "/data/local/tmp/linkdesk-" + session, verify=True, timeout=10)
