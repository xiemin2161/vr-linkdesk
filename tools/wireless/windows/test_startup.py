import ast
from functools import lru_cache
import json
from collections import namedtuple, OrderedDict
from concurrent.futures import Future
import os
from pathlib import Path, PureWindowsPath
from re import findall, fullmatch
import sys
from time import localtime, monotonic, strftime
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch
import xml.etree.ElementTree as ET

import start
import device_flow
sys.path.append(str(Path(__file__).resolve().parents[2] / "deploy"))


class StartupTests(unittest.TestCase):
    def test_history_outcomes_for_legacy_entries(self):
        contents = self.setup_methods(None)["task_record_contents"]
        for message, state in (("已完成","succeeded"), ("失败","failed"), ("未完成","failed"),
                               ("已取消","cancelled"), ("已卸载","succeeded")):
            self.assertEqual(contents(None, ["日期", "任务    " + message])[3], state)

    def test_device_status_colours_follow_text_on_disconnect(self):
        source = Path(__file__).with_name("assistant.py")
        tree = ast.parse(source.read_text(encoding="utf-8"))
        tree.body = [node for node in tree.body if isinstance(node, ast.ClassDef) and node.name in ("DeviceStatusLabel", "ConnectionBadge")]
        scope = {"DeskLabel": object}
        exec(compile(tree, str(source), "exec"), scope)
        colour = scope["DeviceStatusLabel"].colour
        for expected, labels in (
            ("#28CD41", ("已连接", "已配对", "已开启", "USB 调试已开启", "Wi-Fi 已连接")),
            ("#FF3B30", ("未连接", "未配对", "未开启", "已暂停", "USB 调试未开启", "USB 调试尚未授权", "已断开")),
            ("#FFCC00", ("等待头显确认", "等待重连", "USB 调试待授权",
                         "已开启，等待重连", "可连接", "状态未知", "正在连接", "待核验")),
        ):
            for label in labels:
                with self.subTest(label=label):
                    self.assertEqual(colour(label), expected)
                    self.assertEqual(scope["ConnectionBadge"].colors(label)[1], expected)


    def test_login_start_is_opt_in_and_changes_only_its_registry_value(self):
        source = Path(__file__).with_name("assistant.py")
        tree = ast.parse(source.read_text(encoding="utf-8"))
        tree.body = [node for node in tree.body if
                     isinstance(node, ast.FunctionDef) and node.name in
                     {"login_start_command", "login_start_enabled", "set_login_start"} or
                     isinstance(node, ast.Assign) and any(isinstance(item, ast.Name) and
                     item.id.startswith("LOGIN_RUN_") for item in node.targets)]
        class InstalledPath(PureWindowsPath):
            def resolve(self):
                return self

            def is_file(self):
                return self.name == "VR LinkDesk.exe"

        scope = {"__file__": r"C:\VR LinkDesk\runtime\assistant.py", "Path": InstalledPath}
        exec(compile(tree, str(source), "exec"), scope)
        registry = MagicMock(REG_SZ=1, KEY_SET_VALUE=2)
        registry.QueryValueEx.side_effect = FileNotFoundError
        with patch.dict(sys.modules, winreg=registry):
            self.assertFalse(scope["login_start_enabled"]())
            scope["set_login_start"](True)
            command = '"C:\\VR LinkDesk\\VR LinkDesk.exe" --login-start'
            registry.SetValueEx.assert_called_once_with(registry.CreateKeyEx().__enter__(),
                                                       "PicoForge.VRLinkDesk", 0, registry.REG_SZ, command)
            registry.QueryValueEx.side_effect = None
            registry.QueryValueEx.return_value = (command, registry.REG_SZ)
            self.assertTrue(scope["login_start_enabled"]())
            scope["set_login_start"](False)
            registry.DeleteValue.assert_called_once_with(registry.OpenKey().__enter__(), "PicoForge.VRLinkDesk")
        installer = Path(__file__).with_name("setup.nsi").read_text(encoding="utf-8")
        self.assertIn(f'DeleteRegValue HKCU "{scope["LOGIN_RUN_KEY"]}" "{scope["LOGIN_RUN_NAME"]}"',
                      installer.split('Section "Uninstall"', 1)[1])

    def test_login_start_dispatches_without_popup_on_failure(self):
        assistant = Mock()
        user32 = Mock()
        with patch.dict(sys.modules, assistant=assistant), patch.object(sys, "argv", ["start.py", "--login-start"]), \
                patch.object(start.ctypes, "windll", SimpleNamespace(user32=user32), create=True), \
                patch.object(start, "startup_message", return_value="启动失败") as diagnostic:
            self.assertEqual(start.main(), 0)
            assistant.main.assert_called_once_with(login_background=True)
            assistant.main.side_effect = RuntimeError
            self.assertEqual(start.main(), 1)
            diagnostic.assert_called_once()
            user32.MessageBoxW.assert_not_called()

    def test_installer_waits_for_consent_and_exit_before_writing(self):
        installer = Path(__file__).with_name("setup.nsi").read_text()
        required = installer.split('Section "VR LinkDesk（必选）"', 1)[1]
        self.assertLess(required.index("Call RequireClosedApp"), required.index('SetOutPath "$INSTDIR"'))
        close = installer.split("Function RequireClosedApp", 1)[1].split("FunctionEnd", 1)[0]
        self.assertIn("ExecWait", close)
        self.assertIn("$1 == 0", close)
        self.assertEqual(close.count("Abort"), 2)
        helper = Path(__file__).with_name("close_running.c").read_text()
        self.assertIn("QueryFullProcessImageNameW", helper)
        self.assertIn("WaitForSingleObject", helper)
        self.assertIn("退出并继续升级", helper)
        self.assertLess(helper.index("!confirm_close(owner)"), helper.index("EnumWindows(close_main_window"))
        self.assertIn("WM_CLOSE", helper)
        self.assertNotIn("TerminateProcess", helper)
        self.assertIn('SetPropW(window, L"VRLinkDesk.UpgradeExit"', helper)
        self.assertNotIn("IsWindowVisible", helper)

    def test_action_buttons_fit_label_and_icon_at_shared_height(self):
        source = Path(__file__).with_name("assistant.py")
        tree = ast.parse(source.read_text(encoding="utf-8"))
        metrics = [node for node in tree.body if isinstance(node, ast.Assign)
                              and any(isinstance(target, ast.Name) and target.id in ("CONTROL_HEIGHT", "ACTION_GAP")
                                      for target in node.targets)]
        styles = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "action_style")
        button = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "DeskButton")
        size = next(node for node in button.body if isinstance(node, ast.FunctionDef) and node.name == "DoGetBestSize")
        storage = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "StorageMenu")
        selection = next(node for node in storage.body if isinstance(node, ast.FunctionDef) and node.name == "SetSelection")
        loader = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "load_glyphs")
        tree.body = [loader, *metrics, styles, size, selection]
        scope = {"__file__": str(source), "json": __import__("json"), "Path": Path, "wx": SimpleNamespace(Size=namedtuple("Size", "width height"))}
        exec(compile(tree, str(source), "exec"), scope)
        scope["GLYPHS"] = scope["load_glyphs"]()
        self.assertEqual(scope["action_style"]("解除配对"), (scope["GLYPHS"]["link.badge.minus"], True))
        subject = SimpleNamespace(kind="compact", action=True, GetLabel=lambda: "重新配对",
                                  GetTextExtent=lambda _: (64, 16), FromDIP=lambda value: value,
                                  icon=SimpleNamespace(GetWidth=lambda: 16), arrow=None)
        self.assertEqual(scope["DoGetBestSize"](subject), (108, 32))
        subject.kind = "dialog"
        subject.icon = None
        self.assertEqual(scope["DoGetBestSize"](subject), (88, 32))
        self.assertTrue(scope["action_style"]("永久删除")[1])
        self.assertFalse(scope["action_style"]("下载")[1])
        menu = Mock(choices=["内部存储", "USB 外接存储"], adaptive_width=True, kind="plain", icon=None)
        menu.SetLabel.side_effect = lambda label: setattr(menu, "label", label)
        menu.GetLabel.side_effect = lambda: menu.label
        menu.GetTextExtent.side_effect = lambda label: (len(label) * 10, 16)
        menu.FromDIP.side_effect = lambda value: value
        menu.arrow.GetWidth.return_value = 14
        menu.DoGetBestSize.side_effect = lambda: scope["DoGetBestSize"](menu)
        menu.GetMinSize.return_value.width = -1
        scope["SetSelection"](menu, 1)
        menu.SetMinSize.assert_called_with((len("USB 外接存储") * 10 + 14 + 8 + 24, 32))
        scope["SetSelection"](menu, 0)
        menu.SetMinSize.assert_called_with((len("内部存储") * 10 + 14 + 8 + 24, 32))

    def setup_methods(self, wx):
        source = Path(__file__).with_name("assistant.py")
        tree = ast.parse(source.read_text(encoding="utf-8"))
        assistant = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "Assistant")
        functions = [node for node in tree.body if isinstance(node, ast.FunctionDef)
                     and node.name in {"connection_label", "request", "wifi_action", "wifi_connection_status",
                                       "wifi_connection_hint", "usb_connection_hint",
                                       "headset_wireless_guidance", "headset_wireless_hint",
                                       "auto_reconnect_hint"}]
        constants = [node for node in tree.body if isinstance(node, ast.Assign)
                     and any(isinstance(target, ast.Name) and target.id in {"LINKDESK_FOLDER", "FILE_SHORTCUTS"}
                             for target in node.targets)]
        tree.body = constants + functions + [node for node in assistant.body if isinstance(node, ast.FunctionDef)
                     and node.name in {"configure_reconnect", "finish_setup_pair", "maybe_offer_first_setup",
                                       "pair_direct", "companion_setup_copy", "update_direct_pair_label",
                                       "current_pairing_needs_repair", "maybe_check_companion",
                                       "assistant_result", "spin_assistant", "refresh_assistant_button",
                                       "recheck_assistant", "complete_assistant_action", "finish",
                                       "update_test_awake_switch", "toggle_test_awake", "request_test_awake",
                                       "finish_test_awake", "available_other_target",
                                       "show_file_shortcuts", "switch_storage", "upload_files", "move_file", "download_file",
                                       "cast_event", "cast_start_timeout", "cast_route", "open_live_capture", "close", "footer_exit", "hide_to_background", "exit_application", "show_from_tray", "update_device_header",
                                       "change_wifi_connection", "cancel_pair_request", "finish_cancel_connect", "tray_action", "start", "defer_app_action", "set_apps_enabled", "direct_request", "direct_done", "forget_direct",
                                       "compute_device_flow", "render_device_flow", "choose_usb_headset", "update_headset_wireless_hint",
                                       "start_auto_reconnect", "confirm", "is_paired", "is_wireless_prepared",
                                       "set_connection_loading",
                                       "load_files", "finished", "task_record_contents", "clearable_records",
                                       "log_connection_change"}]
        scope = {"wx": wx, "desk": SimpleNamespace(test_awake=Mock()),
                 "events": SimpleNamespace(execute=Mock(), current=Mock(return_value=None), Task=Mock()),
                 "device_flow": device_flow, "GLYPHS": {"wifi.slash": "", "link": "", "link.badge.minus": "", "arrow.clockwise": ""},
                 "icon_bitmap": lambda *args, **kwargs: None, "ACTION_ICON_SIZE": 16,
                 "DEVICE_PAGE": 0, "os": os,
                 "APPS_PAGE": 1, "FILES_PAGE": 2, "SPACE_PAGE": 3, "SETTINGS_PAGE": 6, "INSTALL_TAB": 0,
                 "LINKDESK_FOLDER": "Android/media/com.picoforge.linkdesk.companion/VR LinkDesk",
                 "Path": Path, "PureWindowsPath": PureWindowsPath, "fullmatch": fullmatch,
                 "localtime": localtime, "monotonic": monotonic, "strftime": strftime, "time": lambda: 1000}
        exec(compile(tree, str(source), "exec"), scope)
        return scope

    def test_cast_prepare_is_async_bound_to_current_route_and_cancellable(self):
        scope = self.setup_methods(None)
        clock = [100]
        scope["monotonic"] = lambda: clock[0]
        scope["Thread"] = Mock()
        scope["desk"].prepare_cast = Mock()
        receiver = SimpleNamespace(tasks={}, target="a", exiting=False)
        window = SimpleNamespace(live_capture=receiver,
                                 auto_status={"token": "a"}, direct_state={},
                                 cast_route=Mock(return_value=("a", "http://192.168.1.9:3342/cast", None)))
        emit = lambda value: scope["cast_event"](window, receiver, value)
        for invalid in ("cast-prepare:192.168.1.10", "cast-prepare:127.0.0.1", "cast-prepare:192.168.1.9:3342"):
            emit(invalid)
        scope["Thread"].assert_not_called()
        emit("cast-prepare:192.168.1.9")
        scope["desk"].prepare_cast.assert_not_called()
        thread = scope["Thread"].call_args.kwargs
        self.assertTrue(thread["daemon"])
        thread["target"]()
        call = scope["desk"].prepare_cast.call_args
        self.assertEqual(call.args, ("a", "192.168.1.9"))
        cancelled = call.kwargs["cancelled"]
        self.assertFalse(cancelled())
        receiver.closing = True
        self.assertTrue(cancelled())
        receiver.closing = False
        window.auto_status["token"] = "b"
        self.assertTrue(cancelled())
        scope["desk"].prepare_cast.reset_mock()
        thread["target"]()
        scope["desk"].prepare_cast.assert_not_called()
        window.auto_status["token"] = "a"
        clock[0] = 115
        self.assertTrue(cancelled())
        thread["target"]()
        scope["desk"].prepare_cast.assert_not_called()
        clock[0] = 100
        window.live_capture = None
        self.assertTrue(cancelled())

    def test_cast_release_outcomes_never_claim_an_unconfirmed_close(self):
        scope = self.setup_methods(None)
        receiver = SimpleNamespace(tasks={}, closing=True)
        window = SimpleNamespace(live_capture=receiver, toast=Mock())
        scope["events"].Task = Mock()
        task = scope["events"].Task.return_value
        scope["cast_event"](window, receiver, "cast-release-confirmed")
        self.assertEqual(task.finish.call_args.kwargs["code"], "CAST_RELEASED")
        window.toast.assert_not_called()
        for phase in ("control", "dialog", "receipt", "page"):
            task.reset_mock()
            window.toast.reset_mock()
            scope["cast_event"](window, receiver, "cast-release-unconfirmed:" + phase)
            task.finish.assert_called_once()
            self.assertEqual(task.finish.call_args.args[:2], ("failed", "CAST_RELEASE_" + phase.upper()))
            window.toast.assert_called_once()
            self.assertIn("请在头显中查看投屏状态", window.toast.call_args.args[0])
            self.assertNotIn("已结束投屏", window.toast.call_args.args[0])

    def test_cast_cold_start_timeout_is_not_a_headset_error(self):
        scope = self.setup_methods(None)
        process = Mock(returncode=1)
        process.poll.return_value = None
        task = Mock()
        receiver = SimpleNamespace(tasks={"cast": task}, ready=False, exiting=False, process=process)
        window = SimpleNamespace(live_capture=receiver, toast=Mock())
        scope["cast_start_timeout"](window, receiver)
        process.terminate.assert_called_once()
        scope["cast_event"](window, receiver, "exited")
        self.assertEqual(task.finish.call_args.args[:2], ("failed", "CAST_START_TIMEOUT"))
        self.assertIn("启动超时", window.toast.call_args.args[0])

    def test_cast_wait_then_recover_or_cancel_without_interruption(self):
        scope = self.setup_methods(None)
        scope["events"].Task = Mock()
        for playing in (False, True):
            task = Mock()
            receiver = SimpleNamespace(tasks={"cast": task}, ready=True, exiting=False,
                                       process=SimpleNamespace(returncode=0))
            window = SimpleNamespace(live_capture=receiver)
            def emit(event):
                scope["cast_event"](window, receiver, event)
            emit("cast-waiting")
            task.finish.assert_not_called()
            self.assertEqual(task.emit.call_args.args[1:3], ("running", "CAST_WAITING"))
            self.assertIn("投屏至网页", task.emit.call_args.args[4])
            if playing:
                emit("cast-playing")
            emit("cast-closing")
            emit("cast-interrupted")
            emit("exited")
            task.finish.assert_called_once()
            if playing:
                self.assertEqual(task.finish.call_args.kwargs["code"], "CAST_PLAYING")
            else:
                self.assertEqual(task.finish.call_args.args[:2], ("cancelled", "CAST_CANCELLED"))
            scope["events"].Task.assert_not_called()

    def test_cast_failure_distinguishes_network_permission_and_video(self):
        callback = self.setup_methods(None)["cast_event"]
        for code, phrase in (("ERR_CONNECTION_REFUSED", "拒绝网页连接"), ("ERR_CAST_DECLINED", "未接受投屏请求"),
                             ("ERR_CAST_VIDEO_TIMEOUT", "等待视频画面超时"), ("ERR_TIMED_OUT", "ERR_TIMED_OUT"),
                             ("ERR_CONNECTION_TIMED_OUT", "ERR_CONNECTION_TIMED_OUT")):
            task = Mock()
            receiver = SimpleNamespace(tasks={"cast": task})
            callback(SimpleNamespace(live_capture=receiver), receiver, "cast-network:" + code)
            task.finish.assert_called_once()
            self.assertEqual(task.finish.call_args.args[:2], ("failed", code))
            self.assertIn(phrase, task.finish.call_args.args[2])
            if code in ("ERR_TIMED_OUT", "ERR_CONNECTION_TIMED_OUT"):
                self.assertIn("投屏至网页", task.finish.call_args.args[3])
            self.assertNotIn("cast", receiver.tasks)

    def test_cast_opens_without_address_and_resolves_same_headset(self):
        wx = SimpleNamespace(CallAfter=Mock(), CallLater=Mock())
        scope = self.setup_methods(wx)
        scope["monotonic"] = lambda: 100
        frame = SimpleNamespace(auto_status={}, direct_state={}, cast_status_checked_at=None,
                                cast_direct_checked_at=None, live_capture=None, media_folder=Path("media"),
                                pending=None, active=None, direct_busy=False, setup_pair_token=None, reconnect_requested=None,
                                cast_event=Mock(), cast_start_timeout=Mock(), toast=Mock(), start=Mock(), direct_request=Mock())
        frame.cast_route = lambda target=None: scope["cast_route"](frame, target)
        receiver = SimpleNamespace(tasks={}, target=None, exiting=False, command=Mock())
        with patch("cast_bridge.Receiver", return_value=receiver) as spawn:
            scope["open_live_capture"](frame, None)
        self.assertEqual(spawn.call_args.args[0], "auto")
        self.assertIs(frame.live_capture, receiver)
        scope["cast_event"](frame, receiver, "cast-resolve")
        receiver.command.assert_called_with("route:none")
        frame.auto_status = dict(token="a", autoToken="a", usb=True, live=True, vendor="pico", endpoint="10.0.0.2:5555")
        frame.cast_status_checked_at = 99
        frame.direct_state = dict(online=True, paired=True, headsetToken="a", headsetAddress="10.0.0.3")
        frame.cast_direct_checked_at = 99
        scope["cast_event"](frame, receiver, "cast-resolve")
        self.assertEqual(receiver.target, "a")
        receiver.command.assert_called_with("route:http://10.0.0.2:3342/cast|http://10.0.0.3:3342/cast")
        frame.auto_status["endpoint"] = "10.0.0.4:5555"
        frame.direct_state = {}
        scope["cast_event"](frame, receiver, "cast-resolve")
        receiver.command.assert_called_with("route:http://10.0.0.4:3342/cast")
        frame.cast_status_checked_at = 80
        scope["cast_event"](frame, receiver, "cast-resolve")
        receiver.command.assert_called_with("route:none")
        frame.cast_status_checked_at = 99
        frame.auto_status.update(token="b", autoToken="b")
        scope["cast_event"](frame, receiver, "cast-resolve")
        receiver.command.assert_called_with("route:none")
        self.assertEqual(receiver.target, "a")
        frame.start.assert_called_once_with(quiet=True)
        frame.direct_request.assert_called_once_with("status")
        scope["monotonic"] = lambda: 107
        frame.pending = object()
        scope["cast_event"](frame, receiver, "cast-resolve")
        frame.start.assert_called_once_with(quiet=True)
        self.assertEqual(frame.direct_request.call_count, 2)
        scope["cast_event"](frame, receiver, "cast-network:ERR_CAST_ADDRESS_UNAVAILABLE")
        self.assertIn("暂未获得当前头显", frame.toast.call_args.args[0])

    def test_task_history_displays_same_task_with_stage_and_stable_failure_code(self):
        render = self.setup_methods(None)["task_record_contents"]
        window = SimpleNamespace(live_task_ids={"test-task"})
        event = dict(taskId="test-task", category="连接与配对", task="电脑与头显配对",
                     state="running", code="PAIR_REQUEST_SENT", stage="等待头显同意",
                     at=1000, startedAt=999, elapsedMs=1000, message="等待确认。", action="")
        entry = {"events": [event]}
        name, timestamp, lines, state, running_since = render(window, entry)
        self.assertEqual((name, state, running_since), ("电脑与头显配对", "running", 999))
        self.assertTrue(timestamp.startswith("连接与配对   进行中   "))
        self.assertEqual(lines[0], "进行中 1 秒")
        self.assertEqual("等待头显同意 · 等待确认。", lines[1])
        entry["events"].append(dict(event, at=1002, stage="结束", terminal=True,
                                    state="failed", elapsedMs=3000, code="PAIR_CONFIRM_TIMEOUT",
                                    action="保持 USB 连接后重试。"))
        _, _, lines, state, running_since = render(window, entry)
        self.assertEqual((state, running_since), ("failed", None))
        self.assertNotIn("PAIR_REQUEST_SENT", lines[1])
        self.assertIn("PAIR_CONFIRM_TIMEOUT", lines[2])
        self.assertIn("保持 USB", lines[2])
        self.assertEqual(render(window, ["旧时间", "旧任务    安装完成"])[:3],
                         ("旧任务", "旧时间", ["安装完成"]))

    def test_restored_waiting_records_are_protected_until_terminal(self):
        scope = self.setup_methods(None)
        rows = [dict(taskId=key, task="连接", category=category, state="running", code=key,
                     stage="检查", message="等待", action="", elapsedMs=1000, at=1000, startedAt=999)
                for key, category in (("WIFI_AUTO_WAITING", "连接与配对"),
                                      ("HEADSET_WIRELESS_ENABLE__STARTED", "头显日志"),
                                      ("TASK_STARTED", "连接与配对"))]
        entries = [{"events": [row]} for row in rows]
        window = SimpleNamespace(entries=entries, live_task_ids=device_flow.resumable_tasks(entries))
        self.assertEqual(scope["clearable_records"](window), entries[2:])
        self.assertEqual([scope["task_record_contents"](window, entry)[3] for entry in entries],
                         ["running", "running", "cancelled"])
        rows[1].update(terminal=True, state="recorded")
        window.live_task_ids = device_flow.resumable_tasks(entries)
        self.assertEqual(scope["clearable_records"](window), entries[1:])
        _, summary, lines, _, started = scope["task_record_contents"](window, entries[1])
        self.assertEqual(lines[0], "过程记录")
        self.assertNotIn("记录", summary)
        self.assertIsNone(started)

    def test_file_shortcuts_only_navigate_selected_internal_directory(self):
        menu = Mock()
        methods = self.setup_methods(SimpleNamespace(Menu=lambda: menu, ID_ANY=-1, EVT_MENU=1))
        window = Mock(token="headset")
        methods["show_file_shortcuts"](window, None)
        window.load_files.assert_not_called()
        self.assertEqual([call.args[1] for call in menu.Append.call_args_list],
                         ["VR LinkDesk 文件夹", "相册", "截图", "录屏", "下载", "文档", "图片", "视频", "音乐"])
        paths = [methods["LINKDESK_FOLDER"], "DCIM", "DCIM/Screenshots", "DCIM/ScreenRecording",
                 "Download", "Documents", "Pictures", "Movies", "Music"]
        for call, path in zip(menu.Bind.call_args_list, paths, strict=True):
            call.args[1](None)
            window.load_files.assert_called_once_with(path, notify=True, storage="internal")
            window.load_files.reset_mock()
        window.token = "different"
        menu.Bind.call_args.args[1](None)
        window.load_files.assert_not_called()
        menu.Destroy.assert_called_once()

    def test_view_headset_opens_only_requested_capture_folder(self):
        menu = Mock()
        methods = self.setup_methods(SimpleNamespace(Menu=lambda: menu, ID_ANY=-1, EVT_MENU=1))
        window = Mock(token="headset")
        methods["show_file_shortcuts"](window, None, media=True)
        window.headset_media.PopupMenu.assert_called_once()
        window.select.assert_not_called()
        self.assertEqual([call.args[1] for call in menu.Append.call_args_list], ["截图", "录屏"])
        for call, path in zip(menu.Bind.call_args_list, ["DCIM/Screenshots", "DCIM/ScreenRecording"], strict=True):
            window.load_files.return_value = True
            call.args[1](None)
            window.load_files.assert_called_once_with(path, notify=True, storage="internal")
            window.select.assert_called_once_with(methods["FILES_PAGE"])
            window.reset_mock()
            window.load_files.return_value = None
            call.args[1](None)
            window.select.assert_not_called()
            window.reset_mock()

    def test_storage_switch_defers_selection_until_loading_target(self):
        switch = self.setup_methods(None)["switch_storage"]
        window = Mock(pending=True, closing=False, token="headset", storage_ids=["internal", "external"])
        switch(window, 1)
        window.load_files.assert_not_called()
        window.pending = False
        switch(window, 1)
        window.load_files.assert_called_once_with("", storage="external")
        window.file_storage.SetSelection.assert_not_called()
        window.load_files.reset_mock()
        window.pending = True
        window.pending_quiet_status = True
        switch(window, 1)
        window.load_files.assert_called_once_with("", storage="external")

    def test_file_upload_keeps_target_for_both_files_and_directories(self):
        methods = self.setup_methods(None)
        window = Mock()
        context = ("headset", "当前目录", "internal")
        files = methods["desk"].files = Mock()
        with patch.object(Path, "is_file", autospec=True, side_effect=lambda path: path.suffix == ".txt"), \
                patch.object(Path, "is_dir", autospec=True, side_effect=lambda path: path.name == "照片"):
            entered = methods["upload_files"](window, context, context[1], ["/local/test.txt", "/local/照片"])
        self.assertTrue(entered)
        run, _ = window.submit.call_args.args
        window.file_context.return_value = ("headset", "其他目录", "external")
        self.assertEqual(run(), 2)
        self.assertEqual([call.args for call in files.call_args_list], [
            ("headset", "upload", "当前目录/test.txt", "/local/test.txt", "internal"),
            ("headset", "upload", "当前目录/照片", "/local/照片", "internal"),
        ])

    def test_upload_failure_reaches_task_runner_and_preserves_count(self):
        methods = self.setup_methods(None)
        window = Mock()
        context = ("headset", "Android/obb", "internal")
        window.file_context.return_value = context
        for count in (0, 1):
            import task_events as events
            def write(*args):
                with events.phase("处理文件", "FILE_APPLY", "正在写入。", "请重试。"):
                    if args[2].endswith("/b") or not count:
                        raise RuntimeError("写入失败")
                    return {}
            methods["desk"].files = write
            with patch.object(Path, "is_dir", return_value=True):
                methods["upload_files"](window, context, context[1], ["a", "b"])
            run, done = window.submit.call_args.args
            emitted = []
            with patch.object(events, "_listener", emitted.append), self.assertRaises(RuntimeError) as failure:
                events.execute(*window.submit.call_args.kwargs["log"], run)
            self.assertEqual([r["code"] for r in emitted if r["terminal"]], ["TASK_FAILED"])
            self.assertEqual(emitted[-2]["code"], "FILE_APPLY_FAILED")
            message = f"已上传 {count}/2 项\n写入失败"
            self.assertEqual(str(failure.exception), message)
            done(None, message)
            window.toast.assert_called_with(message, True)

    def test_file_copy_reuses_target_guard(self):
        methods = self.setup_methods(None)
        window = Mock()
        context = ("headset", "", "internal")
        run = methods["move_file"]
        self.assertFalse(run(window, context, "资料", "资料/子目录", action="copy"))
        window.file_change.assert_not_called()
        run(window, context, "资料", "归档", action="copy")
        window.file_change.assert_called_once_with(context, "copy", "资料", "已复制", "归档")

    def test_folder_download_saves_through_archive(self):
        dialog = Mock()
        context_manager = Mock()
        context_manager.__enter__ = Mock(return_value=dialog)
        context_manager.__exit__ = Mock(return_value=False)
        wx = SimpleNamespace(FileDialog=Mock(return_value=context_manager), FD_SAVE=1, ID_OK=2)
        dialog.ShowModal.return_value = wx.ID_OK
        dialog.GetPath.return_value = "C:\\本地\\资料.zip"
        context = ("headset", "共享", "internal")
        window = Mock()
        window.file_context.return_value = context
        window.selected_file.return_value = {"name": "资料", "dir": True}
        window.child_file_path.return_value = "共享/资料"
        with patch.object(os.path, "lexists", return_value=False):
            self.setup_methods(wx)["download_file"](window, None)
        self.assertEqual(wx.FileDialog.call_args.kwargs["defaultFile"], "资料.zip")
        window.file_change.assert_called_once_with(context, "archive", "共享/资料",
                                                   "已保存文件夹 ZIP", dialog.GetPath.return_value)

    def test_explicit_exit_removes_tray_and_respects_recording(self):
        methods = self.setup_methods(None)
        tray = Mock()
        window = Mock(tray=tray, updating=False, recording_session=True, active=None, pending=False,
                      consume_upgrade_exit=Mock(return_value=False))
        event = Mock()
        event.CanVeto.return_value = True
        window.Close.side_effect = lambda: methods["close"](window, event)
        methods["exit_application"](window)
        event.Veto.assert_called_once()
        tray.RemoveIcon.assert_not_called()
        self.assertFalse(window.exit_requested)
        window.recording_session = False
        window.live_capture = Mock()
        methods["exit_application"](window)
        window.live_capture.command.assert_called_once_with("close")
        tray.RemoveIcon.assert_not_called()
        window.live_capture = None
        methods["exit_application"](window)
        tray.RemoveIcon.assert_called_once()
        tray.Destroy.assert_called_once()
        window.Destroy.assert_called_once()
        window.Hide.assert_not_called()
        self.assertFalse(window.exit_requested)

    def test_footer_exit_defaults_to_background_and_obeys_saved_mode(self):
        action = self.setup_methods(None)["footer_exit"]
        window = SimpleNamespace(prefs=Mock(), exit_application=Mock(), hide_to_background=Mock())
        window.prefs.ReadBool.side_effect = lambda key, default: default
        action(window)
        window.prefs.ReadBool.assert_called_once_with("quitCompletely", False)
        window.hide_to_background.assert_called_once_with()
        window.exit_application.assert_not_called()
        window.prefs.ReadBool.side_effect = None
        window.prefs.ReadBool.return_value = True
        action(window)
        window.exit_application.assert_called_once_with()
        window.hide_to_background.assert_called_once_with()

    def test_footer_only_hides_and_keeps_a_restore_path_without_tray(self):
        hide = self.setup_methods(None)["hide_to_background"]
        window = SimpleNamespace(tray=Mock(), Hide=Mock(), Iconize=Mock())
        hide(window)
        window.Hide.assert_called_once_with()
        window.tray.Destroy.assert_not_called()
        window.Iconize.assert_not_called()
        window.tray = None
        hide(window)
        window.Iconize.assert_called_once_with(True)
        window.Hide.assert_called_once_with()

    def test_regular_tray_close_hides_and_upgrade_close_reaches_busy_guard(self):
        methods = self.setup_methods(None)
        window = SimpleNamespace(tray=Mock(), exit_requested=False, consume_upgrade_exit=Mock(return_value=False),
                                 Hide=Mock(), updating=True, show_from_tray=Mock(), toast=Mock(), poll=Mock())
        event = Mock()
        event.CanVeto.return_value = True
        methods["close"](window, event)
        window.Hide.assert_called_once_with()
        window.poll.Stop.assert_not_called()
        window.toast.assert_not_called()
        window.consume_upgrade_exit.return_value = True
        methods["close"](window, event)
        window.show_from_tray.assert_called_once_with()
        self.assertEqual(window.Hide.call_count, 1)
        self.assertEqual(event.Veto.call_count, 2)

    def setup_dialog(self):
        dialog = Mock()
        context = Mock()
        context.__enter__ = Mock(return_value=dialog)
        context.__exit__ = Mock(return_value=False)
        wx = SimpleNamespace(MessageDialog=Mock(return_value=context), YES_NO=1, NO_DEFAULT=2,
                             ICON_INFORMATION=4, ID_YES=7, Dialog=type("Dialog", (), {}), GetTopLevelWindows=lambda: [])
        return wx, dialog

    def setup_window(self, methods):
        window = SimpleNamespace(auto_status={"autoToken": "headset", "autoAvailable": True,
                                               "autoOffer": True, "companionState": "ready", "usb": True},
                                 auto_prompted=set(), direct_state={"paired": False}, closing=False, pending=False,
                                 direct_busy=False, active=False, queue=[], updating=False, reconnect_prompt_open=False,
                                 login_background=False,
                                 cleanup=SimpleNamespace(busy=False), file_drag=False, file_picker_open=False,
                                 direct_timer=Mock(), assistant_timer=Mock(), poll=Mock(), direct_request=Mock(), toast=Mock(), start=Mock(),
                                 reconnect_requested=None, pending_quiet_status=False, setup_pair_token=None,
                                 checked_companion_session=None, prefs=Mock(),
                                 update_direct_pair_label=Mock())
        window.prefs.ReadBool.return_value = False
        window.companion_setup_copy = lambda action: methods["companion_setup_copy"](window, action)
        window.configure_reconnect = lambda **kw: methods["configure_reconnect"](window, **kw)
        window.current_pairing_needs_repair = lambda: methods["current_pairing_needs_repair"](window)
        window.compute_device_flow = lambda operation=None: methods["compute_device_flow"](window, operation)
        return window

    def test_awake_only_queues_behind_quiet_refresh(self):
        methods = self.setup_methods(SimpleNamespace())
        window = SimpleNamespace(token="headset", pending=Future(), pending_quiet_status=True,
                                 active=None, cleanup=SimpleNamespace(busy=False), toast=Mock(),
                                 test_awake_state=dict(supported=True, enabled=False), request_test_awake=Mock())
        window.available_other_target = lambda **kw: methods["available_other_target"](window, **kw)
        methods["toggle_test_awake"](window, None)
        window.request_test_awake.assert_called_once_with("on")
        window.toast.assert_not_called()
        self.assertIsNone(window.available_other_target())
        for quiet, active, cleaning in [(False, None, False), (True, object(), False), (True, None, True)]:
            window.pending_quiet_status, window.active, window.cleanup.busy = quiet, active, cleaning
            methods["toggle_test_awake"](window, None)
        window.request_test_awake.assert_called_once_with("on")

    def test_awake_refresh_toggle_and_manual_restore_use_confirmed_state(self):
        methods = self.setup_methods(SimpleNamespace(CallAfter=lambda callback, *args: callback(*args)))
        read = Future()
        mutation = Future()
        window = SimpleNamespace(test_awake_state=None, test_awake_future=None, closing=False, token="headset",
                                 book=SimpleNamespace(GetSelection=Mock(return_value=4)), awake_worker=Mock(),
                                 test_awake_switch=Mock(), paint_switch=Mock(), toast=Mock(),
                                 available_other_target=lambda **kwargs: "headset")
        for name in ("update_test_awake_switch", "request_test_awake", "finish_test_awake"):
            setattr(window, name, lambda *args, method=name: methods[method](window, *args))
        window.awake_worker.submit.side_effect = [read, mutation]

        window.request_test_awake()
        window.awake_worker.submit.assert_not_called()
        window.book.GetSelection.return_value = methods["DEVICE_PAGE"]
        window.request_test_awake()
        window.awake_worker.submit.assert_called_once_with(methods["desk"].test_awake, "headset", "status")
        window.test_awake_switch.Enable.assert_called_with(False)
        read.set_result({"supported": True, "enabled": True, "message": ""})
        window.test_awake_switch.Enable.assert_called_with(True)

        methods["toggle_test_awake"](window, None)
        window.paint_switch.assert_called_with(window.test_awake_switch, False)
        window.awake_worker.submit.assert_called_with(methods["events"].execute, "其他", "设置头显常亮",
                                                      methods["desk"].test_awake, "headset", "off")
        methods["toggle_test_awake"](window, None)
        self.assertEqual(window.awake_worker.submit.call_count, 2)
        mutation.set_result({"supported": True, "enabled": True, "message": "请在头显中选择自动熄屏时间。"})
        window.paint_switch.assert_called_with(window.test_awake_switch, True)
        window.toast.assert_called_once_with("请在头显中选择自动熄屏时间。", False, info=True)

    def test_awake_remote_changes_and_late_poll_cannot_undo_user_choice(self):
        methods = self.setup_methods(SimpleNamespace(CallAfter=lambda fn, *args: fn(*args)))
        window = SimpleNamespace(test_awake_state=None, test_awake_future=None, closing=False, token="headset",
                                 book=SimpleNamespace(GetSelection=Mock(return_value=methods["DEVICE_PAGE"])),
                                 awake_worker=Mock(), test_awake_switch=Mock(), paint_switch=Mock(), toast=Mock(),
                                 available_other_target=lambda **kwargs: "headset")
        for name in ("update_test_awake_switch", "request_test_awake", "finish_test_awake"):
            setattr(window, name, lambda *args, method=name: methods[method](window, *args))
        read_on, read_off, late, write = [Future() for _ in range(4)]
        window.awake_worker.submit.side_effect = [read_on, read_off, late, write]
        for poll, enabled in ((read_on, True), (read_off, False)):
            window.request_test_awake()
            poll.set_result(dict(supported=True, enabled=enabled))
            window.paint_switch.assert_called_with(window.test_awake_switch, enabled)
        window.request_test_awake()
        window.test_awake_switch.Enable.assert_called_with(True)
        methods["toggle_test_awake"](window, None)
        window.awake_worker.submit.assert_called_with(methods["events"].execute, "其他", "设置头显常亮",
                                                      methods["desk"].test_awake, "headset", "on")
        window.paint_switch.assert_called_with(window.test_awake_switch, True)
        window.test_awake_switch.Enable.assert_called_with(False)
        write.set_result(dict(supported=True, enabled=True))
        late.set_result(dict(supported=True, enabled=False))
        failed, refreshed = Future(), Future()
        window.awake_worker.submit.side_effect = [failed, refreshed]
        methods["toggle_test_awake"](window, None)
        window.paint_switch.assert_called_with(window.test_awake_switch, False)
        failed.set_exception(RuntimeError("设置失败"))
        window.paint_switch.assert_called_with(window.test_awake_switch, True)
        window.test_awake_switch.Enable.assert_called_with(True)
        self.assertTrue(window.test_awake_state["enabled"])
        window.awake_worker.submit.assert_called_with(methods["desk"].test_awake, "headset", "status")
        refreshed.set_result(dict(supported=True, enabled=False, message=""))
        self.assertFalse(window.test_awake_state["enabled"])

    def test_awake_ignores_stale_result_and_disables_when_disconnected(self):
        methods = self.setup_methods(None)
        pending = Future()
        pending.set_result({"supported": True, "enabled": True, "message": "已开启"})
        window = SimpleNamespace(test_awake_state=None, test_awake_future=Future(), token="", closing=False,
                                 test_awake_switch=Mock(), paint_switch=Mock(), toast=Mock())
        methods["finish_test_awake"](window, pending, "previous-headset", "on")
        self.assertIsNone(window.test_awake_state)
        window.toast.assert_not_called()
        methods["update_test_awake_switch"](window)
        window.test_awake_switch.Enable.assert_called_once_with(False)
        window.paint_switch.assert_called_once_with(window.test_awake_switch, False)

    def test_pair_dialog_only_pairs_then_prepares_after_confirmation(self):
        for answer in ("yes", "cancel"):
            with self.subTest(answer=answer):
                wx, dialog = self.setup_dialog()
                methods = self.setup_methods(wx)
                window = self.setup_window(methods)
                dialog.ShowModal.return_value = wx.ID_YES if answer == "yes" else 0
                methods["pair_direct"](window, None)
                dialog.SetYesNoLabels.assert_called_once_with("配对", "取消")
                self.assertEqual(wx.MessageDialog.call_args.args[2], "电脑与头显配对？")
                message = wx.MessageDialog.call_args.args[1]
                self.assertNotIn("自动重连", message)
                self.assertNotIn("修改系统设置", message)
                window.start.assert_not_called()
                if answer == "cancel":
                    window.direct_request.assert_not_called()
                    continue
                window.direct_request.assert_called_once_with("pair", token="headset")
                window.direct_state = {"awaitingConfirmation": True}
                methods["finish_setup_pair"](window)
                window.start.assert_not_called()
                self.assertEqual(window.setup_pair_token, "headset")
                window.direct_state = {"paired": True, "headsetToken": "headset",
                                       "usbPairingVerified": True}
                methods["finish_setup_pair"](window)
                window.start.assert_called_once_with("prepare", auto_token="headset")

    def test_device_page_never_shows_combined_first_setup_prompt(self):
        wx, dialog = self.setup_dialog()
        methods = self.setup_methods(wx)
        window = self.setup_window(methods)
        methods["maybe_offer_first_setup"](window)
        methods["maybe_offer_first_setup"](window)
        wx.MessageDialog.assert_not_called()
        window.start.assert_not_called()
        window.direct_request.assert_not_called()

    def test_pair_copy_and_prepare_wait_for_verified_same_headset(self):
        wx, dialog = self.setup_dialog()
        methods = self.setup_methods(wx)
        window = self.setup_window(methods)
        window.auto_status["companionState"] = "update"
        self.assertIn("升级 VR LinkDesk 头显助手", window.companion_setup_copy("配对")[1])
        window.auto_status["companionState"] = "missing"
        self.assertEqual(window.companion_setup_copy("配对")[0], "安装并配对")
        window.auto_status["companionState"] = "unknown"
        self.assertEqual(window.companion_setup_copy("配对")[0], "检查并继续")
        dialog.ShowModal.return_value = wx.ID_YES
        methods["pair_direct"](window, None)
        dialog.SetYesNoLabels.assert_called_once_with("检查并继续", "取消")
        window.direct_request.assert_called_once_with("pair", token="headset")
        window.setup_pair_token = "headset"
        window.direct_state = {"awaitingConfirmation": True}
        methods["finish_setup_pair"](window)
        window.start.assert_not_called()
        window.direct_state = {"paired": True, "headsetToken": "headset",
                               "usbPairingVerified": True}
        methods["finish_setup_pair"](window)
        window.start.assert_called_once_with("prepare", auto_token="headset")
        window.start.reset_mock()
        window.setup_pair_token = "headset"
        window.auto_status["autoToken"] = "different-headset"
        methods["finish_setup_pair"](window)
        window.start.assert_not_called()

    def test_windows_setup_click_queues_during_quiet_refresh(self):
        wx, dialog = self.setup_dialog()
        methods = self.setup_methods(wx)
        window = self.setup_window(methods)
        window.pending = True
        window.pending_quiet_status = True
        window.configure_reconnect()
        self.assertEqual(window.reconnect_requested, "headset")
        wx.MessageDialog.assert_not_called()
        window.pending = False
        window.pending_quiet_status = False
        window.auto_status["autoToken"] = "different-headset"
        window.configure_reconnect(expected_token=window.reconnect_requested)
        wx.MessageDialog.assert_not_called()
        window.auto_status["autoToken"] = "headset"
        dialog.ShowModal.return_value = wx.ID_YES
        window.configure_reconnect(expected_token=window.reconnect_requested)
        wx.MessageDialog.assert_called_once()

    def test_manual_usb_pairing_requires_confirmation_and_same_headset(self):
        wx, dialog = self.setup_dialog()
        methods = self.setup_methods(wx)
        window = self.setup_window(methods)
        pair = methods["pair_direct"]
        dialog.ShowModal.return_value = 0
        pair(window, None)
        window.direct_request.assert_not_called()

        def change_device():
            window.auto_status["autoToken"] = "different-headset"
            return wx.ID_YES

        dialog.ShowModal.side_effect = change_device
        pair(window, None)
        window.direct_request.assert_not_called()
        dialog.ShowModal.side_effect = None
        dialog.ShowModal.return_value = wx.ID_YES
        window.auto_status["autoToken"] = "headset"
        pair(window, None)
        window.direct_request.assert_called_once_with("pair", token="headset")

    def test_bound_pairing_offers_force_unbind_and_resends_explicit_confirmation(self):
        wx, dialog = self.setup_dialog()
        wx.ID_NO, wx.ID_YES, wx.CANCEL, wx.ICON_WARNING = 8, 7, 16, 32
        methods = self.setup_methods(wx)
        window = SimpleNamespace(
            closing=False, direct_busy=True, direct_pair_token="headset", setup_pair_token="headset",
            auto_status={"autoToken": "headset", "autoAvailable": True},
            direct_timer=Mock(), direct_request=Mock(), set_connection_loading=Mock(),
            direct_pair=object(), toast=Mock(), update_direct_pair_label=Mock(),
            update_headset_wireless_hint=Mock(), device_scroller=Mock(), direct_state={},
            refresh_after_unpair=Mock(), render_device_flow=Mock(),
        )
        dialog.ShowModal.return_value = wx.ID_YES
        methods["direct_done"](window, "pair", {
            "ok": False, "error": "bound", "errorCode": "PAIR_OTHER_COMPUTER_BOUND",
        })
        dialog.SetYesNoLabels.assert_called_with("解除并配对", "取消")
        self.assertEqual(window.setup_pair_token, "headset")
        window.direct_request.assert_called_once_with("pair", token="headset", replaceExisting=True)
        window.toast.assert_not_called()

        window.direct_request.reset_mock()
        window.direct_pair_token = "headset"
        dialog.ShowModal.return_value = wx.ID_NO
        methods["direct_done"](window, "pair", {
            "ok": False, "error": "bound", "errorCode": "PAIR_OTHER_COMPUTER_BOUND",
        })
        window.direct_request.assert_not_called()
        self.assertIsNone(window.setup_pair_token)

    def flow_window(self, methods, *, auto_status=None, direct_state=None, repair=False):
        window = Mock()
        window.auto_status = auto_status or {}
        window.step_badges = {key: Mock() for key in ("usb", "pair", "wireless", "connect", "auto")}
        window.expanded_steps = set()
        window.help_motion = {}
        window.step_help = {key: Mock() for key in window.step_badges}
        window.saved_identity_token = window.saved_identity = None
        window.identity_values = {key: Mock() for key, _ in device_flow.IDENTITY_FIELDS}
        window.direct_state = direct_state or {}
        window.device_flow_operation = ""
        window.connection_loading = set()
        window.direct_busy = False
        window.pending = None
        window.quiet_status_action = None
        window.prefs = Mock()
        window.prefs.ReadBool.return_value = repair
        window.current_pairing_needs_repair = lambda: methods["current_pairing_needs_repair"](window)
        window.compute_device_flow = lambda operation=None: methods["compute_device_flow"](window, operation)
        window.render_device_flow = lambda: methods["render_device_flow"](window)
        window.animate_connection_loading = Mock()
        window.connection_loading_timer = Mock()
        window.connection_loading_timer.IsRunning.return_value = False
        window.connection_loading_frame = 0
        window.set_connection_loading = lambda button, active: methods["set_connection_loading"](
            window, button, active)
        return window

    def test_cancel_wifi_cannot_disconnect_replaced_pairing(self):
        methods = self.setup_methods(None)
        methods["wireless"] = Mock()
        methods["direct_session"] = Mock()
        methods["direct_session"].pairing_generation.return_value = "new"
        from threading import Lock
        window = SimpleNamespace(direct_session=SimpleNamespace(pairing_lock=Lock(), peer={}),
                                 direct_state={"pairingGeneration": "old"})
        task = Mock()
        call = methods["finish_cancel_connect"]
        self.assertTrue(call(window, dict(online=True, token="A"), "A", "old", task)[2])
        methods["wireless"].run.assert_not_called()
        methods["direct_session"].pairing_generation.return_value = "old"
        methods["wireless"].run.return_value = {"online": False}
        self.assertFalse(call(window, dict(online=True, token="A"), "A", "old", task)[2])
        methods["wireless"].run.assert_any_call("disconnect", expected_token="A")
        task.finish.assert_called_with("cancelled", "USER_CANCELLED", "已取消连接。")

    def test_tray_revalidates_action_after_device_switch(self):
        methods = self.setup_methods(None)
        window = self.flow_window(methods, auto_status=dict(online=True, token="A", pairingVerified=True),
                                  direct_state=dict(headsetToken="A", paired=True, online=True))
        view = window.compute_device_flow()
        window.auto_status["token"] = "B"
        methods["tray_action"](window, "connect", view)
        window.change_wifi_connection.assert_not_called()
        window.auto_status["token"] = "A"
        methods["tray_action"](window, "connect", view)
        window.change_wifi_connection.assert_called_once_with(None)
        window.direct_busy = True
        methods["tray_action"](window, "connect", view)
        window.change_wifi_connection.assert_called_once()

    def test_identity_fields_clear_offline_and_selection_passes_only_token(self):
        wx = Mock()
        wx.Menu.return_value.Append.side_effect = [Mock(GetId=lambda: 10), Mock(GetId=lambda: 11)]
        methods = self.setup_methods(wx)
        first = dict(manufacturer="PICO", brand="PICO", model="B3110", serial="demo-one", systemVersion="PICO OS 6.3.3")
        choices = [dict(first, token="A"), dict(first, token="B", serial="demo-two")]
        state = dict(usb=True, token="A", deviceIdentity=first, usbChoices=choices)
        window = self.flow_window(methods, auto_status=state)
        window.render_device_flow()
        for key, value in first.items():
            window.identity_values[key].SetLabelText.assert_called_with(value)
        window.usb_picker.Show.assert_called_with(True)
        window.usb_picker.GetPopupMenuSelectionFromUser.return_value = 11
        methods["choose_usb_headset"](window, None)
        window.start.assert_called_once_with("select-usb", auto_token="B")
        self.assertIn("demo-two", wx.Menu.return_value.Append.call_args.args[1])
        wx.Menu.return_value.Destroy.assert_called_once()
        self.assertNotIn("demo-one", repr(window.device_flow_view))
        window.auto_status = {}
        window.render_device_flow()
        for control in window.identity_values.values():
            control.SetLabelText.assert_called_with("未知")
            control.SetToolTip.assert_called_with("未知")
        window.usb_picker.Show.assert_called_with(False)

    def test_offline_identity_requires_same_bound_device_and_clears_on_revocation(self):
        window = self.flow_window(self.setup_methods(None), auto_status={
            "usb": True, "token": "A", "deviceIdentity": {"serial": "demo-one", "systemVersion": "PICO OS 6.3.3"}},
            direct_state={"paired": True, "headsetToken": "A"})
        window.render_device_flow()
        for status, expected in (({}, "demo-one"), ({"autoToken": "B"}, "未知"),
                                 ({"wifiPairingRevoked": True}, "未知"), ({}, "未知")):
            window.auto_status = status
            window.render_device_flow()
            window.identity_last_read.Show.assert_called_with(expected != "未知")
            window.identity_values["serial"].SetLabelText.assert_called_with(expected)
            window.identity_values["systemVersion"].SetLabelText.assert_called_with("PICO OS 6.3.3" if expected != "未知" else "未知")

    def test_usb_picker_rechecks_deferred_choice_after_refresh(self):
        methods = self.setup_methods(None)
        window = self.flow_window(methods, auto_status={"usbChoices": [{"token": "A"}, {"token": "B"}]})
        window.start = lambda mode, auto_token: methods["start"](window, mode, auto_token=auto_token)
        window.pending = Future()
        window.pending_quiet_status = True
        window.start("select-usb", auto_token="B")
        window.usb_picker.Disable.assert_called_once()
        window.pending = None
        window.auto_status = {}
        window.quiet_status_action()
        window.toast.assert_called_once_with("目标头显已断开，请刷新后重新选择。", True)
        window.worker.submit.assert_not_called()

    def test_pair_identity_kept_offline_until_unpair(self):
        label = "型号 B3110 · 序列号 demo-one"
        window = self.flow_window(self.setup_methods(None), direct_state={
            "paired": True, "online": False, "pairedDeviceLabel": label})
        window.render_device_flow()
        window.paired_device_label.SetLabelText.assert_called_with(label)
        window.direct_state = {}
        window.render_device_flow()
        window.paired_device_label.SetLabelText.assert_called_with("")

    def test_device_flow_renders_all_five_steps_with_both_sides_guidance(self):
        methods = self.setup_methods(None)
        state = {"usb": True, "token": "A", "autoToken": "A", "autoAvailable": True,
                 "live": True, "pairingVerified": True, "wirelessPrepared": True,
                 "headsetWirelessReady": True}
        window = self.flow_window(methods, auto_status=state,
                                  direct_state={"paired": True, "online": True, "headsetToken": "A"})
        window.render_device_flow()
        for step in window.device_flow_view["steps"]:
            window.step_badges[step["id"]].set_active.assert_called_with(step["active"])
        window.usb_hint.Show.assert_called_with(False)
        window.direct_pair_hint.Show.assert_called_with(False)
        window.wifi_connect_hint.SetLabel.assert_called_with("电脑端：点击「连接」。")
        window.expanded_steps.add("usb")
        window.render_device_flow()
        window.usb_hint.Show.assert_called_with(True)
        window.step_help["usb"].SetToolTip.assert_called_with("收起说明")
        window.direct_pair_hint.Show.assert_called_with(False)
        window.expanded_steps.update(window.step_badges)
        window.render_device_flow()
        for control in (window.usb_hint, window.direct_pair_hint,
                        window.headset_wifi_guidance, window.wifi_connect_hint, window.auto_hint):
            text = control.SetLabel.call_args.args[0]
            self.assertIn("电脑端：", text)
            self.assertIn("头显端：", text)
            lines = text.splitlines()
            self.assertGreaterEqual(len(lines), 2)
            self.assertTrue(lines[0].startswith("电脑端："))
            self.assertTrue(lines[1].startswith("头显端："))
        window.primary.SetLabel.assert_called_with("连接")
        window.primary.Enable.assert_called_with(True)
        window.auto_button.Enable.assert_called_with(False)
        window.direct_forget.Show.assert_called_with(True)
        window.direct_pair.Show.assert_called_with(False)
        window.direct_pair.Enable.assert_called_with(False)

        connected = dict(state, online=True)
        window = self.flow_window(methods, auto_status=connected,
                                  direct_state={"paired": True, "online": True, "headsetToken": "A"})
        window.render_device_flow()
        window.primary.SetLabel.assert_called_with("断开连接")
        window.auto_button.Enable.assert_called_with(True)

    def test_flow_rendering_requires_live_pairing_and_tracks_connected_headset(self):
        methods = self.setup_methods(None)
        base = {"usb": True, "token": "A", "autoToken": "A", "autoAvailable": True}
        window = self.flow_window(methods, auto_status=base,
                                  direct_state={"paired": True, "online": False, "headsetToken": "A"})
        window.render_device_flow()
        window.direct_pair_label.SetLabel.assert_called_with("已配对，待准备")
        window.direct_badge.SetLabel.assert_called_with("未连接")
        window.assistant_status.SetLabel.assert_called_with("未连接")
        window.direct_forget.Show.assert_called_with(True)
        window.direct_forget.Enable.assert_called_with(True)

        window = self.flow_window(methods,
                                  auto_status=dict(base, pairingVerified=True),
                                  direct_state={"paired": True, "online": True, "headsetToken": "A"})
        window.render_device_flow()
        window.direct_pair_label.SetLabel.assert_called_with("已配对，待准备")
        window.direct_badge.SetLabel.assert_called_with("已连接")
        window.assistant_status.SetLabel.assert_called_with("已连接")

        window = self.flow_window(methods, auto_status=base,
                                  direct_state={"paired": True, "online": True, "headsetToken": "B"})
        window.render_device_flow()
        window.direct_pair_label.SetLabel.assert_called_with("未配对")
        window.direct_forget.Show.assert_called_with(False)

    def test_pairing_wait_disables_repeat_without_changing_label(self):
        methods = self.setup_methods(None)
        window = self.flow_window(
            methods,
            auto_status={"usb": True, "token": "A", "autoToken": "A", "autoAvailable": True},
            direct_state={"paired": False, "awaitingConfirmation": True, "headsetToken": "A"},
        )
        window.render_device_flow()
        window.direct_pair_label.SetLabel.assert_called_with("等待确认")
        window.direct_pair.SetLabel.assert_called_with("配对")
        window.direct_pair.Enable.assert_called_with(False)

    def test_sidebar_pairing_and_helper_statuses(self):
        methods = self.setup_methods(None)
        base = {"usb": True, "token": "A", "autoToken": "A", "autoAvailable": True}
        cases = [
            ({}, {}, "", "检测中", "检测中"),
            (base, {"paired": False, "online": False}, "", "未配对", "未连接"),
            (dict(base, companionRunning=True), {"paired": False, "online": False}, "", "未配对", "已连接"),
            (base, {"paired": False, "online": True, "awaitingConfirmation": True},
             "", "等待确认", "未连接"),
            (dict(base, pairingVerified=True), {"paired": True, "online": True, "headsetToken": "A"},
             "", "已配对，待准备", "已连接"),
            (dict(base, pairingVerified=True), {"paired": True, "online": True, "headsetToken": "B"},
             "", "未配对", "未连接"),
            (dict(base, pairingVerified=True), {"paired": True, "online": True, "headsetToken": "A"},
             "check-companion", "已配对，待准备", "已连接"),
            (dict(base, pairingVerified=True), {"paired": True, "online": True, "headsetToken": "A"},
             "update-companion", "已配对，待准备", "已连接"),
        ]
        for status, direct, operation, pair, helper in cases:
            with self.subTest(pair=pair, helper=helper):
                window = self.flow_window(methods, auto_status=status, direct_state=direct)
                window.device_flow_operation = operation
                window.render_device_flow()
                window.pair_badge.SetLabel.assert_called_with({"已配对，待准备": "待准备", "配对已失效": "已失效"}.get(pair, pair))
                window.direct_badge.SetLabel.assert_called_with(helper)
                window.assistant_status.SetLabel.assert_called_with(helper)

    def test_offline_headset_replaces_management_content_until_reconnection(self):
        methods = self.setup_methods(None)
        for page, tab, requires_device in (("FILES_PAGE", 0, True), ("SPACE_PAGE", 0, True),
                                           ("APPS_PAGE", 1, True), ("APPS_PAGE", 0, False),
                                           ("DEVICE_PAGE", 0, False), ("SETTINGS_PAGE", 0, False)):
            window = Mock(auto_status={})
            window.book.GetSelection.return_value = methods[page]
            window.app_tabs.GetSelection.return_value = tab
            for token in ("", "online", ""):
                with self.subTest(page=page, tab=tab, token=token):
                    window.token = token
                    methods["update_device_header"](window)
                    offline = requires_device and not token
                    window.book.Show.assert_called_with(not offline)
                    window.offline.Show.assert_called_with(offline)

    def test_device_headers_hide_cached_identity_and_restore_it_on_reconnect(self):
        methods = self.setup_methods(None)
        methods["CONTENT_RIGHT"] = 20
        window = Mock(token="old", auto_status={}, model_name="PICO Space Pro", image_name="cached.png",
                      storage_available=True, FromDIP=lambda value:value,
                      device_margin=lambda:0)
        window.app_tabs.GetSelection.return_value = methods["INSTALL_TAB"]
        for page in (methods["DEVICE_PAGE"], methods["APPS_PAGE"]):
            devices = page == methods["DEVICE_PAGE"]
            window.book.GetSelection.return_value = page
            for status in ({}, {"online": True}, {"usb": True}):
                with self.subTest(devices=devices, status=status):
                    window.auto_status = status
                    methods["update_device_header"](window)
                    connected = bool(status)
                    window.main_layout.Show.assert_called_with(window.device_header, True)
                    window.device_header_line.Show.assert_called_with(True)
                    window.refresh.Show.assert_called_with(devices)
                    window.install_model.SetLabel.assert_called_with("PICO Space Pro" if connected else "未知")
                    if not connected:
                        window.link.SetLabel.assert_called_with("未连接")
                        window.battery_text.SetLabel.assert_called_with("未知")
                        window.storage.SetLabel.assert_called_with("未知")
                        window.meter.SetValue.assert_called_with(0)
        self.assertEqual(window.model_name, "PICO Space Pro")

    def test_connection_badge_prioritizes_usb_and_changes_after_unplugging(self):
        label = self.setup_methods(None)["connection_label"]
        status = {"mode": "wifi", "token": "headset", "usb": True, "online": True}
        self.assertEqual(label(status), "USB 已连接")
        status.update(usb=False, mode="usb")
        self.assertEqual(label(status), "Wi-Fi 已连接")
        status["online"] = False
        self.assertEqual(label(status), "未连接")
        self.assertEqual(label({"token": "", "online": True}), "未连接")

    def test_device_wifi_button_uses_adb_and_disconnects_only_this_computer(self):
        wx, dialog = self.setup_dialog()
        dialog.ShowModal.return_value = wx.ID_YES
        methods = self.setup_methods(wx)
        change_wifi = methods["change_wifi_connection"]
        window = self.flow_window(
            methods,
            auto_status={"online": True, "token": "headset", "usb": True,
                         "pairingVerified": True, "wirelessPrepared": True,
                         "headsetWirelessReady": True},
        )
        window.pending = None
        change_wifi(window, None)
        window.start.assert_called_once_with("disconnect")
        window.start.reset_mock()
        window.auto_status = {"usb": True, "companionState": "missing"}
        change_wifi(window, None)
        window.start.assert_not_called()
        window.toast.assert_called_once()
        window.toast.reset_mock()
        window.start.reset_mock()
        window.auto_status = {"usb": True, "live": True, "pairingVerified": True,
                              "wirelessPrepared": True, "headsetWirelessReady": True}
        change_wifi(window, None)
        window.start.assert_called_once_with("connect")
        window.start.reset_mock()
        window.auto_status = {"enrolled": True, "endpoint": "192.168.1.8:5555",
                              "pairingVerified": True, "wirelessPrepared": True,
                              "headsetWirelessReady": True}
        change_wifi(window, None)
        window.start.assert_called_once_with("connect")
        window.start.reset_mock()
        window.auto_status = {"paired": True}
        change_wifi(window, None)
        window.start.assert_not_called()

    def test_windows_has_no_desktop_wireless_enable_action(self):
        methods = self.setup_methods(None)
        self.assertNotIn("wireless_enable_action", methods)
        self.assertNotIn("change_wireless_enable", methods)
        source = Path(__file__).with_name("assistant.py").read_text(encoding="utf-8")
        self.assertNotIn("self.enable", source)
        self.assertNotIn('DeskButton(panel, "开启无线调试"', source)
        self.assertNotIn('start("enable")', source)

    def test_wifi_connection_prompts_follow_headset_readiness(self):
        methods = self.setup_methods(None)
        hint, guidance, action = (methods["wifi_connection_hint"],
                                  methods["headset_wireless_guidance"], methods["wifi_action"])
        prepared = {"usb": True, "live": True, "pairingVerified": True,
                    "wirelessPrepared": True}
        off = dict(prepared, headsetWifiEnabled=False)
        self.assertIsNone(action(off))
        self.assertEqual(hint(off), "请等待第 3 步头显显示「已开启」。")
        self.assertEqual(guidance(off), "在头显助手点击「开启无线调试」，等待显示「已开启」。")
        starting = dict(prepared, headsetWifiEnabled=True)
        self.assertIsNone(action(starting))
        self.assertEqual(hint(starting), "请等待第 3 步头显显示「已开启」。")
        self.assertEqual(guidance(starting), "等待头显助手显示「已开启」后继续第 4 步。")
        ready = dict(prepared, headsetWirelessReady=True, headsetWifiEnabled=True)
        self.assertEqual(action(ready), "connect")
        self.assertEqual(hint(ready), "点击「连接」，电脑会重新获取地址并核验连接。")
        self.assertEqual(guidance(ready), "保持头显无线调试为「已开启」。")
        connected = {"online": True, "token": "headset", "pairingVerified": True,
                     "wirelessPrepared": True, "headsetWirelessReady": True}
        self.assertEqual(action(connected), "disconnect")
        self.assertEqual(hint(connected), "已连接；需要释放本机连接时点击「断开连接」。")
        self.assertEqual(guidance(connected), "保持头显无线调试为「已开启」。")
        revoked = dict(ready, wifiPairingRevoked=True, hint="请在头显端重新配对。")
        self.assertIsNone(action(revoked))
        self.assertEqual(hint(revoked), "配对已失效，请先完成第 2 步。")
        self.assertEqual(guidance(revoked), "配对已失效，请先在电脑端完成第 2 步重新配对。")
        unknown = {"usb": True}
        self.assertIsNone(action(unknown))
        self.assertEqual(hint(unknown), "请先完成第 2 步配对并准备。")
        self.assertEqual(guidance(unknown),
                         "请先完成第 2 步配对并准备；完成后再点击「开启无线调试」。")

    def test_wifi_click_during_quiet_refresh_rechecks_target(self):
        wx, dialog = self.setup_dialog()
        dialog.ShowModal.return_value = wx.ID_YES
        methods = self.setup_methods(wx)
        change = methods["change_wifi_connection"]
        for next_token in ("headset", "other"):
            window = self.flow_window(
                methods,
                auto_status={"online": True, "token": "headset",
                             "endpoint": "192.168.1.8:5555", "pairingVerified": True,
                             "wirelessPrepared": True, "headsetWirelessReady": True},
                direct_state={"paired": True, "online": True, "headsetToken": "headset"},
            )
            window.pending = Future()
            window.pending_quiet_status = True
            change(window, None)
            window.start.assert_not_called()
            window.pending = None
            window.auto_status["token"] = next_token
            window.quiet_status_action()
            if next_token == "headset":
                window.start.assert_called_once_with("disconnect")
            else:
                window.start.assert_not_called()

    def test_usb_diagnostic_is_retained_once_in_manual_and_automatic_records(self):
        import task_events
        methods = self.setup_methods(None)
        summary = "识别版本 101；" + "设备 1 型号 B3110；" * 55 + "原因 04 传输标识重复"
        diagnostic = dict(code="USB_DIAGNOSTIC", stage="USB 诊断", state="recorded", message=summary, action="")
        failure = dict(code="USB_SELECTION_UNCERTAIN", stage="USB 发现", state="failed",
                       message="无法唯一确认目标 USB 头显。", action="检查授权。")
        status = dict(connectionLog=[failure, diagnostic, dict(failure, stage="检查完成", code="USB_NEEDS_ATTENTION")])

        def read_status(*args):
            task_events.step(**diagnostic)
            return status, "", False

        methods.update(events=task_events, monotonic=lambda: 0, request=read_status)
        for quiet in (True, False):
            rows = []
            window = Mock(pending=None, closing=False, file_drag=False, file_picker_open=False,
                          cleanup=SimpleNamespace(busy=False), reconnect_prompt_open=False,
                          storage_checked_at=0, live_task_ids=set())
            with patch.object(task_events, "_listener", rows.append):
                if quiet:
                    methods["log_connection_change"](window, {}, status)
                    methods["log_connection_change"](window, status, status)
                else:
                    methods["start"](window, quiet=False)
                    fn, *args = window.worker.submit.call_args.args
                    fn(*args)
            self.assertTrue(all(map(task_events.valid_record, rows)))
            self.assertTrue(rows[-1]["terminal"])
            _, _, details, state, _ = methods["task_record_contents"](window, {"events": rows})
            self.assertEqual(state, "failed")
            self.assertEqual(details.count("USB 诊断 · " + summary), 1)
            self.assertEqual(device_flow.diagnostic_report(rows, "0.101.0").count(summary), 1)
            self.assertEqual(device_flow.log_steps(rows), ["usb"])

    def test_quiet_refresh_ignores_retry_window_but_records_usb_and_auto_changes(self):
        methods = self.setup_methods(None)
        log = methods["log_connection_change"]
        task = methods["events"].Task
        initial = dict(autoEnabled=True, connectionLog=[
            dict(code="USB_DIAGNOSTIC", message="识别版本 101；在线 1"),
            dict(code="AUTO_DIAGNOSTIC", message="识别版本 101；正在退避 是"),
            dict(code="CONNECTION_CHECKED")])
        current = dict(initial, connectionLog=[dict(item) for item in initial["connectionLog"]])
        current["connectionLog"][1]["message"] = "识别版本 101；正在退避 否"
        log(None, initial, current)
        task.assert_not_called()
        log(None, initial, dict(current, autoEnabled=False))
        task.assert_called_once()
        current["connectionLog"][0]["message"] = "识别版本 101；在线 2"
        log(None, initial, current)
        self.assertEqual(task.call_count, 2)

    def test_refresh_reports_usb_failure_without_losing_status(self):
        for code in ("MULTIPLE_USB_HEADSETS", "USB_UNAUTHORIZED", "USB_OFFLINE", "USB_ABSENT"):
            for quiet in (True, False):
                methods = self.setup_methods(None)
                step = dict(code=code, state="succeeded" if code == "USB_ABSENT" else "failed",
                            message="检查结果", action="处理建议")
                status = dict(online=True, token="A", connectionLog=[step])
                task = Mock()
                methods["events"].current = Mock(return_value=task)
                methods.update(monotonic=lambda: 0, request=lambda *_: (status, "", False))
                window = Mock(pending=None, closing=False, file_drag=False, file_picker_open=False,
                              cleanup=SimpleNamespace(busy=False), reconnect_prompt_open=False, storage_checked_at=0)
                methods["start"](window, quiet=quiet)
                data, message, failed, *_ = window.worker.submit.call_args.args[-1]()
                self.assertIs(data, status)
                self.assertEqual(failed, not quiet and code != "USB_ABSENT")
                if failed:
                    task.finish.assert_called_once_with("failed", code, "检查结果", "处理建议")
                    self.assertEqual(message, "检查结果 处理建议")
                else:
                    task.finish.assert_not_called()
                    self.assertEqual(message, "")

    def test_headset_wireless_hint_requires_verified_live_target(self):
        hint = self.setup_methods(None)["headset_wireless_hint"]
        state = dict(usb=True, token="A", autoEnabled=False, online=False, headsetWifiEnabled=None)
        direct = dict(paired=True, online=True, headsetToken="A", wirelessEnabled=False,
                      wirelessAutomatic=True, wirelessSupported=True)
        self.assertEqual(hint(state, direct), "头显无线调试：已关闭，头显后台保持：已开启")
        self.assertEqual(hint(dict(state, headsetWifiEnabled=True), dict(direct, wirelessSupported=False)),
                         "头显无线调试：正在开启，头显后台保持：不支持")
        self.assertEqual(hint(dict(state, headsetWifiEnabled=True, headsetWirelessReady=True),
                              dict(direct, wirelessSupported=False)),
                         "头显无线调试：已开启，头显后台保持：不支持")
        unknown = "头显无线调试：未知，头显后台保持：未知"
        for changes in (dict(headsetToken="B"), dict(paired=False), dict(online=False),
                        dict(awaitingConfirmation=True), dict(wirelessEnabled=1, wirelessAutomatic="false")):
            self.assertEqual(hint(state, dict(direct, **changes)), unknown)
        for changes in (dict(wifiPairingRevoked=True), dict(usb=False), dict(token="")):
            self.assertEqual(hint(dict(state, **changes), direct), unknown)

    def test_background_status_keeps_wifi_action_enabled(self):
        methods = self.setup_methods(None)
        methods["monotonic"] = lambda: 0
        window = self.flow_window(
            methods,
            auto_status={"online": True, "token": "headset", "pairingVerified": True,
                         "wirelessPrepared": True, "headsetWirelessReady": True},
            direct_state={"paired": True, "online": True, "headsetToken": "headset"},
        )
        window.pending = None
        window.closing = False
        window.file_drag = False
        window.file_picker_open = False
        window.cleanup = SimpleNamespace(busy=False)
        window.reconnect_prompt_open = False
        window.storage_checked_at = 0
        methods["start"](window, quiet=True)
        for button in (window.primary, window.refresh, window.off, window.copy, window.auto_stop, window.auto_button):
            button.Disable.assert_not_called()
        window.set_apps_enabled.assert_not_called()
        self.assertTrue(window.pending_quiet_status)
        window.pending = None
        methods["start"](window, "disconnect")
        window.primary.Disable.assert_called()
        window.set_apps_enabled.assert_called_once_with(False)
        self.assertFalse(window.pending_quiet_status)

    def test_stop_during_poll_rechecks_target(self):
        methods = self.setup_methods(None)
        start = methods["start"]
        for mode in ("off", "auto-off"):
            for changed in (False, True):
                window = self.flow_window(
                    methods,
                    auto_status=dict(token="A", online=True, autoEnabled=True),
                    direct_state={"paired": True, "online": True, "headsetToken": "A"},
                )
                window.pending = True
                window.pending_quiet_status = True
                window.quiet_status_action = None
                start(window, mode)
                window.start.assert_not_called()
                if changed:
                    window.auto_status["token"] = "B"
                window.quiet_status_action()
                if changed:
                    window.start.assert_not_called()
                    window.toast.assert_called_once()
                else:
                    window.start.assert_called_once_with(mode)

    def test_app_button_repaint_only_when_parent_changes(self):
        methods = self.setup_methods(None)
        methods["DeskButton"] = Mock
        methods["DeskLabel"] = SimpleNamespace
        window = Mock()
        for listing in (window.uninstall_list, window.deep_list):
            listing.view.GetChildren.return_value = [Mock(), SimpleNamespace(Refresh=Mock()), object()]
            listing.view.Enable.side_effect = [False, True, False]
        for count in (0, 1, 1):
            methods["set_apps_enabled"](window, True)
            for listing in (window.uninstall_list, window.deep_list):
                for button in listing.view.GetChildren()[:2]:
                    self.assertEqual(button.Refresh.call_count, count)

    def test_app_click_during_poll_rechecks_headset_and_page(self):
        defer = self.setup_methods(None)["defer_app_action"]
        for changed in ("none", "device", "page", "closing"):
            window = Mock(pending=Future(), pending_quiet_status=True, token="a", closing=False)
            action = Mock()
            self.assertTrue(defer(window, "a", action))
            action.assert_not_called()
            window.pending = None
            if changed == "device":
                window.token = "b"
            if changed == "page":
                window.active_app_list.return_value = None
            window.closing = changed == "closing"
            window.quiet_status_action()
            self.assertEqual(action.call_count, int(changed == "none"))

    def test_direct_status_does_not_block_unpair_and_unpair_rechecks_queued_target(self):
        wx, dialog = self.setup_dialog()
        methods = self.setup_methods(wx)
        wx.CallAfter = lambda callback, *args: callback(*args)
        for headset in ("headset", "other"):
            peer = {"headsetToken": headset, "host": "192.168.1.8"}
            window = Mock(closing=False, direct_busy=False, direct_status_pending=False,
                          auto_status={}, direct_state={"paired": True, "headsetToken": "headset", "host": "192.168.1.8"},
                          direct_session=SimpleNamespace(pending=None, peer=peer, request=Mock()))
            window.device_flow_operation = ""
            window.connection_loading = set()
            window.connection_loading_timer = Mock()
            window.connection_loading_frame = 0
            window.animate_connection_loading = Mock()
            window.current_pairing_needs_repair = Mock(return_value=False)
            window.compute_device_flow = lambda operation=None: methods["compute_device_flow"](window, operation)
            window.render_device_flow = Mock()
            window.set_connection_loading = lambda button, active: methods["set_connection_loading"](
                window, button, active)
            window.direct_request.side_effect = lambda op, **kwargs: methods["direct_request"](window, op, **kwargs)
            window.direct_done.side_effect = lambda op, result: methods["direct_done"](window, op, result)
            status, mutation = Future(), Future()
            window.direct_pool.submit.side_effect = [status, mutation]
            window.direct_request("status")
            window.direct_request("status")
            self.assertEqual(window.direct_pool.submit.call_count, 1)
            self.assertFalse(window.direct_busy)
            window.direct_forget.Disable.assert_not_called()
            dialog.ShowModal.return_value = wx.ID_YES
            methods["forget_direct"](window, None)
            methods["forget_direct"](window, None)
            self.assertTrue(window.direct_busy)
            self.assertEqual(window.direct_pool.submit.call_count, 2)
            window.direct_forget.Disable.assert_called_once()
            status.set_result({"ok": True, "data": {"paired": True}})
            self.assertFalse(window.direct_status_pending)
            self.assertTrue(window.direct_busy)
            run = window.direct_pool.submit.call_args.args[0]
            if headset == "headset":
                run()
                window.direct_session.request.assert_called_once_with({"op": "unpair"})
            else:
                self.assertFalse(run()["ok"])
                window.direct_session.request.assert_not_called()

    def test_successful_directory_list_resumes_polling_without_forcing_status_read(self):
        methods = self.setup_methods(None)
        window = Mock(token="headset", file_token="headset", pending=None, closing=False, file_picker_open=False,
                      file_directory_cache=OrderedDict(), file_thumb_cache=OrderedDict(), file_route_generation=0,
                      file_path="", storage_ids=["internal"], file_next_route=None)
        window.selected_storage.return_value = "internal"
        window.file_context.side_effect = lambda: (window.file_token, window.file_path, "internal")
        methods["load_files"](window, "Download")
        action, done = window.submit.call_args.args
        self.assertEqual(window.submit.call_args.kwargs, {"refresh_status": False, "loading": "files"})
        future = Future()
        future.set_result({"items": []})
        methods["finished"](window, future, done, refresh_status=False)
        window.start.assert_not_called()
        window.advance.assert_called_once()

    def test_manual_assistant_result_is_bound_to_paired_headset(self):
        scope = self.setup_methods(None)
        window = self.setup_window(scope)
        window.assistant_action = ""
        window.assistant_update_token = None
        window.direct_state = dict(paired=True, headsetToken="headset")
        window.auto_status.update(token="headset", pairingVerified=True)
        check, result = scope["recheck_assistant"], scope["assistant_result"]
        check(window, None)
        window.start.assert_called_once_with("check-companion", quiet=True, auto_token="headset")
        for code, expected, failed in (("current", "头显助手版本与当前客户端版本一致", False),
                                       ("newer", "版本更高", False), ("missing", "未找到", True),
                                       ("unknown", "未能识别", True), ("available", "上箭头", False)):
            text, error = result(window, "check-companion", "headset", code, False)
            self.assertIn(expected, text)
            self.assertEqual(error, failed)
            self.assertEqual(window.assistant_update_token, "headset" if code == "available" else None)
        check(window, None)
        window.start.assert_called_with("update-companion", quiet=True, auto_token="headset")
        text, error = result(window, "update-companion", "headset", "安装失败", True)
        self.assertTrue(error)
        self.assertIn("安装失败", text)
        self.assertEqual(window.assistant_update_token, "headset")
        window.auto_status["autoToken"] = "another"
        self.assertTrue(result(window, "check-companion", "headset", "available", False)[1])
        self.assertIsNone(window.assistant_update_token)
        window.start.reset_mock()
        check(window, None)
        window.start.assert_not_called()

    def test_assistant_check_install_animation_and_minimum_interval(self):
        scope = self.setup_methods(Mock())
        scope.update(monotonic=lambda: 1.5, update_progress_bitmap=Mock(return_value="ring"))
        window = Mock(closing=False, assistant_action="check-companion", assistant_started=1,
                      FromDIP=lambda x:x, check_frames=list(range(24)))
        scope["spin_assistant"](window, None)
        window.check_assistant.SetBitmapDisabled.assert_called_once_with(17)
        scope["complete_assistant_action"](window, "future", "token")
        window.finish.assert_not_called()
        scope["wx"].CallLater.assert_called_once()
        window.assistant_action = "update-companion"
        scope["monotonic"] = lambda: 2
        scope["spin_assistant"](window, None)
        scope["update_progress_bitmap"].assert_called_once_with(32, 180, 79, 25)
        window.check_assistant.SetBitmapDisabled.assert_called_with("ring")
        scope["complete_assistant_action"](window, "future", "token")
        window.finish.assert_called_once_with("future", True, "token", "update-companion")
        self.assertEqual(window.assistant_action, "")

    def test_failed_version_check_keeps_last_verified_connection_and_session(self):
        methods = self.setup_methods(None)
        state = dict(online=True, enrolled=True, pairingVerified=True, token="headset",
                     companionRunning=True)
        session = ("headset", "wifi", "192.0.2.10:5555")
        window = Mock(auto_status=state, direct_state=dict(paired=True, headsetToken="headset"),
                      token="headset", pending_quiet_status=False, closing=False,
                      direct_busy=False, connection_operation_button=None,
                      apps_request=None, update_waiting=False, checked_companion_session=session)
        window.assistant_result.side_effect = lambda *args: methods["assistant_result"](window, *args)
        future = Future()
        future.set_result((None, "设备暂时未响应。", True, {}, None))
        for operation in ("check-companion", "repair-companion"):
            with self.subTest(operation=operation):
                methods["finish"](window, future, True, "headset", operation)
                self.assertIs(window.auto_status, state)
                self.assertEqual(window.checked_companion_session, session)
                self.assertEqual(window.token, "headset")
                self.assertEqual(window.device_flow_operation, "")
                self.assertTrue(window.toast.call_args.args[1])

    def test_companion_check_does_not_retry_same_session_and_tracks_replug(self):
        methods = self.setup_methods(None)
        methods["monotonic"] = lambda: 100
        window = self.setup_window(methods)
        window.auto_status.update(usbSession="5037/transport_id:1")
        check = methods["maybe_check_companion"]
        self.assertTrue(check(window))
        self.assertFalse(check(window))
        # Later polls must never retry the same connection after failure.
        for timestamp in (130, 180, 500):
            methods["monotonic"] = lambda: timestamp
            self.assertFalse(check(window))
        window.auto_status.update(usbSession="5037/transport_id:2")
        self.assertTrue(check(window))
        self.assertEqual(window.start.call_count, 2)

    def test_wifi_companion_check_once_per_verified_connection(self):
        methods = self.setup_methods(None)
        methods["monotonic"] = lambda: 100
        window = self.setup_window(methods)
        window.auto_status = dict(usb=False, token="paired", online=True, enrolled=True,
                                  pairingVerified=True, autoEnabled=False)
        check = methods["maybe_check_companion"]
        self.assertTrue(check(window))
        window.start.assert_called_once_with("repair-companion", quiet=True, auto_token="paired")
        for _ in range(10):
            self.assertFalse(check(window))
        window.auto_status.update(online=False, token="", wifiVerificationPending=True)
        self.assertFalse(check(window))
        window.auto_status.update(online=True, token="paired", wifiVerificationPending=False)
        self.assertFalse(check(window))
        window.auto_status["online"] = False
        self.assertFalse(check(window))
        window.auto_status["online"] = True
        self.assertTrue(check(window))
        self.assertFalse(check(window))
        methods["monotonic"] = lambda: 130
        self.assertFalse(check(window))
        window.auto_status.update(usb=True, autoToken="paired", usbSession="3333/transport_id:2")
        self.assertTrue(check(window))
        window.auto_status.update(usb=False, autoToken="", usbSession="")
        self.assertTrue(check(window))
        self.assertFalse(check(window))

    def test_wifi_companion_check_forwards_verified_token_to_backend(self):
        methods = self.setup_methods(None)
        methods["monotonic"] = lambda: 100
        methods["wireless"] = Mock()
        window = self.setup_window(methods)
        window.auto_status = dict(usb=False, autoToken="", token="a"*64, online=True,
                                  enrolled=True, pairingVerified=True)
        methods["wireless"].run.return_value = window.auto_status
        window.token = window.auto_status["token"]
        window.storage_checked_at = 100
        window.worker = Mock()
        window.start = lambda *args, **kwargs: methods["start"](window, *args, **kwargs)
        for attr in ("primary", "off", "auto_button", "auto_stop", "direct_pair", "refresh",
                     "set_apps_enabled", "render_device_flow", "check_assistant"):
            setattr(window, attr, Mock())
        self.assertTrue(methods["maybe_check_companion"](window))
        window.check_assistant.show_ring.assert_called_once_with(True)
        read = window.worker.submit.call_args.args[0]
        self.assertFalse(read()[2])
        methods["wireless"].run_logged.assert_called_once_with("repair-companion", window.token)
        methods["wireless"].run.assert_called_once_with("status")

    def test_wifi_companion_check_requires_verified_pairing(self):
        methods = self.setup_methods(None)
        window = self.setup_window(methods)
        for change in (dict(token=""), dict(online=False), dict(enrolled=False),
                       dict(pairingVerified=False), dict(wifiPairingRevoked=True)):
            window.auto_status = dict(usb=False, token="paired", online=True, enrolled=True, pairingVerified=True)
            window.auto_status.update(change)
            self.assertFalse(methods["maybe_check_companion"](window))
        window.start.assert_not_called()

    def test_companion_update_rejects_conflicting_bound_headset(self):
        methods = self.setup_methods(None)
        window = self.setup_window(methods)
        window.direct_state = dict(paired=True, headsetToken="other", online=True)
        window.assistant_update_token = "headset"
        window.assistant_action = ""
        self.assertFalse(methods["maybe_check_companion"](window))
        methods["recheck_assistant"](window, None)
        window.start.assert_not_called()
        window.check_assistant = Mock()
        window.check_frames = ["check"]
        methods["refresh_assistant_button"](window, window.compute_device_flow())
        self.assertIsNone(window.assistant_update_token)
        window.check_assistant.Enable.assert_called_once_with(False)

    def test_each_authorized_usb_connection_checks_companion_without_wifi(self):
        methods = self.setup_methods(None)
        window = self.setup_window(methods)
        window.auto_status.update(autoAvailable=False, autoOffer=False, autoEnabled=True, companionState="ready")
        check = methods["maybe_check_companion"]
        self.assertTrue(check(window))
        self.assertFalse(check(window))
        self.assertEqual(window.checked_companion_session, ("headset", "usb", None))
        window.start.assert_called_once_with("repair-companion", quiet=True, auto_token="headset")
        window.auto_status["autoToken"] = "different-headset"
        self.assertTrue(check(window))
        window.start.assert_called_with("repair-companion", quiet=True, auto_token="different-headset")

    def test_companion_check_waits_for_direct_usb_operation(self):
        methods = self.setup_methods(None)
        window = self.setup_window(methods)
        window.direct_busy = True
        self.assertFalse(methods["maybe_check_companion"](window))
        window.start.assert_not_called()
        window.direct_busy = False
        self.assertTrue(methods["maybe_check_companion"](window))
        window.start.assert_called_once_with("repair-companion", quiet=True, auto_token="headset")

    def test_repaired_headset_requests_explicit_confirmation_despite_old_pairing(self):
        wx, dialog = self.setup_dialog()
        methods = self.setup_methods(wx)
        window = self.setup_window(methods)
        window.auto_status.update(autoOffer=False, autoEnabled=True, companionState="ready")
        window.direct_state = {"paired": True, "headsetToken": "headset"}
        window.prefs.ReadBool.side_effect = lambda key, default=False: key.startswith("repairedHeadset/")
        self.assertEqual(window.compute_device_flow()["pair"]["label"], "需要配对")
        dialog.ShowModal.return_value = wx.ID_YES
        methods["pair_direct"](window, None)
        dialog.SetYesNoLabels.assert_called_once_with("重新配对", "取消")
        self.assertEqual(wx.MessageDialog.call_args.args[2], "电脑与头显配对？")
        window.direct_request.assert_called_once_with("pair", token="headset")
        window.start.assert_not_called()

    def test_svg_icons_use_windows_byte_buffer(self):
        # Exercise the shipped functions without requiring wxPython on the build Mac.
        source = Path(__file__).with_name("assistant.py")
        tree = ast.parse(source.read_text(encoding="utf-8"))
        tree.body = [fn for fn in tree.body if
                     (isinstance(fn, ast.FunctionDef) and fn.name in {"connection_icons", "icon_bitmap", "artwork_bitmap"})
                     or (isinstance(fn, ast.Assign) and getattr(fn.targets[0], "id", "") == "CONNECTION_KEYS")]
        loaded = []

        def from_svg(data, size):
            self.assertIsInstance(data, bytes)
            svg = ET.fromstring(data)
            self.assertTrue(svg.tag.endswith("svg"))
            loaded.append(svg)
            return SimpleNamespace(GetBitmap=lambda requested: requested)

        scope = {"__file__": str(source), "Path": Path, "wx": SimpleNamespace(Size=lambda x, y: (x, y),
                                       BitmapBundle=SimpleNamespace(FromSVG=from_svg))}
        exec(compile(tree, str(source), "exec"), scope)
        self.assertEqual(scope["artwork_bitmap"]("ellipsis.circle.svg", 18), (18, 18))
        for side in (16, 18):
            loaded.clear()
            self.assertEqual(scope["connection_icons"](side),
                             dict.fromkeys(("usb", "wifi", "pair", "assistant", "awake"), (side, side)))
            self.assertEqual(len(loaded), 5)
            for svg in loaded:
                self.assertEqual(svg.get("viewBox"), "0 0 24 24")
                self.assertEqual(svg[0].get("stroke-width"), "1.65")
                self.assertEqual(svg[0].get("stroke-linecap"), "round")
        self.assertEqual(scope["icon_bitmap"](30, "M0 0L12 12", "#FFFFFF", 90), (30, 30))

    def test_diagnostic_excludes_error_content(self):
        with TemporaryDirectory() as root, patch.dict(os.environ, LOCALAPPDATA=root):
            path = Path(root) / "PicoForge" / "startup.log"
            with patch.object(start, "__file__", str(Path(__file__).resolve().parents[3] / "start.py")):
                try:
                    raise TypeError("private-example")
                except TypeError as error:
                    message = start.startup_message(error)
            data = path.read_text(encoding="utf-8")
            self.assertIn(str(path), message)
            self.assertIn("TypeError", data)
            self.assertIn("test_startup.py:", data)
            self.assertNotIn("private-example", data + message)

    def test_unavailable_log_directory(self):
        with patch.dict(os.environ, clear=True):
            self.assertIn("ImportError", start.startup_message(ImportError("private-example")))


class ProtectionTreeTests(unittest.TestCase):
    def setUp(self):
        source = Path(__file__).with_name("assistant.py")
        tree = ast.parse(source.read_text(encoding="utf-8"))
        tree.body = [node for node in tree.body if isinstance(node, ast.ClassDef)
                     and node.name in ("CleanupPage", "ProtectionRows")]
        normalize = __import__("unicodedata").normalize
        cleanup = SimpleNamespace(normalized=lambda path: normalize("NFC", path).casefold().strip("/"))
        self.files = Mock()
        self.scope = {"wx": SimpleNamespace(VListBox=object, NOT_FOUND=-1),
                      "desk": SimpleNamespace(cleanup=cleanup, files=self.files)}
        exec(compile(tree, str(source), "exec"), self.scope)
        self.page = object.__new__(self.scope["CleanupPage"])
        self.page.token = "headset"
        self.page.frame = SimpleNamespace(token="headset", closing=False, queue=[], pending=None, accept_file_root=Mock(),
                                          pending_quiet_status=False, file_drag=False, file_picker_open=False,
                                          advance=Mock(), toast=Mock(), submit=Mock())
        self.page.busy = False
        self.page.data = {"protected": []}
        self.page.protection_request = None
        self.page.root_read = None
        self.page.root_spinner = Mock()
        self.page.update_controls = Mock()

    def test_inherits_protection_only_within_its_path_and_preserves_explicit_child_rule(self):
        rows = object.__new__(self.scope["ProtectionRows"])
        rows.Refresh = Mock()
        rows.cleanup = SimpleNamespace(frame=self.page.frame, request_protection=Mock())
        rows.set_rules(["CAFÉ", "Café/照片.jpg"])
        self.assertEqual(rows.protection("Cafe\u0301/照片.jpg"), ("inherited", "CAFÉ"))
        self.assertEqual(rows.protection("caféteria/照片.jpg"), ("unlocked", "caféteria/照片.jpg"))
        rows.activate("Café/照片.jpg", True)
        rows.cleanup.request_protection.assert_not_called()
        rows.set_rules(["Café/照片.jpg"])
        rows.activate("Cafe\u0301/照片.jpg", True)
        rows.cleanup.request_protection.assert_called_once_with("unprotect", "Café/照片.jpg")

    def test_root_preload_coalesces_and_ignores_stale_results(self):
        page = self.page
        page.protected = Mock(children={})
        page.protection_root_failed = False
        page.update_protection_view = Mock()
        app = page.frame
        app.pending = Future()
        app.pending_quiet_status = True
        app.protection_worker = Mock()
        old = Future()
        old.set_running_or_notify_cancel()
        current = Future()
        app.protection_worker.submit.side_effect = [old, current]
        self.scope["wx"].CallAfter = lambda func, *args: func(*args)
        page.preload_root()
        page.preload_root()
        app.protection_worker.submit.assert_called_once_with(self.files, "headset", "list", "", storage="internal")
        page.invalidate_protection_tree()
        page.preload_root()
        old.set_result({"items": [{"name": "stale", "dir": True}]})
        self.assertEqual(page.protected.children, {})
        self.assertIs(page.root_read, current)
        current.set_result({"items": []})
        self.assertEqual(page.protected.children, {"": []})
        app.accept_file_root.assert_called_once_with("headset", [])
        page.preload_root()
        self.assertEqual(app.protection_worker.submit.call_count, 2)

    def test_protection_writes_bypass_quiet_refresh_but_not_real_work(self):
        app = self.page.frame
        app.pending = object()
        app.pending_quiet_status = True
        self.page.run = Mock(return_value=True)
        self.page.request_protection("protect", "DCIM")
        self.page.run.assert_called_once_with("protect", "DCIM")
        app.toast.assert_not_called()
        self.assertIsNone(self.page.protection_request)
        app.pending = object()
        app.pending_quiet_status = False
        self.page.request_protection("protect", "Movies")
        self.assertIsNone(self.page.protection_request)
        app.toast.assert_called_once_with("头显正在处理任务，请稍后重试。", info=True)

    def test_reads_only_requested_internal_directory_and_drops_disconnected_result(self):
        self.page.protected = SimpleNamespace(children={}, expanded=set(), update_rows=Mock())
        self.page.protection_request = ("list", "DCIM")
        self.assertTrue(self.page.advance_protection())
        read, done = self.page.frame.submit.call_args.args
        read()
        self.files.assert_called_once_with("headset", "tree", "DCIM", storage="internal")
        self.page.frame.token = "other"
        done({"items": [{"name": "照片.jpg", "dir": False}]}, "")
        self.assertEqual(self.page.protected.children, {})
        self.page.protected.update_rows.assert_not_called()

    def test_root_listing_failure_allows_retry_and_distinguishes_empty_storage(self):
        rows = self.page.protected = SimpleNamespace(children={}, expanded=set(), update_rows=Mock(),
                                                     reset=Mock(), set_rules=Mock())
        self.page.update_protection_view = Mock()
        self.page.protection_request = ("list", "")
        self.assertTrue(self.page.advance_protection())
        self.page.frame.submit.call_args.args[1](None, "无法读取目录")
        self.assertTrue(self.page.protection_root_failed)
        self.assertNotIn("", rows.children)
        self.page.reload_protection()
        rows.reset.assert_called_once()
        self.assertEqual(self.page.protection_request, ("list", ""))
        self.assertTrue(self.page.advance_protection())
        self.page.frame.submit.call_args.args[1]({"items": []}, "")
        self.assertFalse(self.page.protection_root_failed)
        self.assertEqual(rows.children[""], [])


class DesktopLayoutTests(unittest.TestCase):
    def methods(self, name, selected):
        source = Path(__file__).with_name("assistant.py")
        tree = ast.parse(source.read_text(encoding="utf-8"))
        cls = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == name)
        tree.body = [node for node in cls.body if isinstance(node, ast.FunctionDef) and node.name in selected]
        scope = {"wx": SimpleNamespace(NOT_FOUND=-1, DefaultPosition=(-1,-1)), "CONTENT_RIGHT":20, "monotonic": monotonic}
        exec(compile(tree, str(source), "exec"), scope)
        return scope

    def test_overlay_scrollbar_geometry_handles_empty_resized_and_extreme_ranges(self):
        source = Path(__file__).with_name("assistant.py")
        tree = ast.parse(source.read_text(encoding="utf-8"))
        tree.body = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "scroll_thumb"]
        scope = {}
        exec(compile(tree, str(source), "exec"), scope)
        thumb = scope["scroll_thumb"]
        for total in (0, 4, 5):
            self.assertEqual(thumb(300, 28, 0, 5, total), (0, 0))
        self.assertEqual(thumb(20, 28, 5, 1, 10), (0, 20))
        self.assertEqual(thumb(300, 28, -5, 5, 1000), (0, 28))
        self.assertEqual(thumb(300, 28, 1001, 5, 1000), (272, 28))
        for length in (48, 409, 651, 1024):
            origins = [thumb(length, 28, i, 20, 80)[0] for i in range(61)]
            self.assertEqual(origins, sorted(origins))
            self.assertEqual(origins[-1] + thumb(length, 28, 60, 20, 80)[1], length)

    def test_scroller_uses_logical_units_even_when_native_range_is_hidden(self):
        methods = self.methods("DeskScroller", {"scroll_metrics", "scroll_to"})
        panel = Mock(horizontal=False, ClientSize=(651, 409), VirtualSize=(699, 790))
        panel.GetScrollPixelsPerUnit.return_value = (10, 12)
        panel.GetViewStart.return_value = (3, 4)
        self.assertEqual(methods["scroll_metrics"](panel), (4, 34, 66))
        methods["scroll_to"](panel, 32)
        panel.Scroll.assert_called_with(-1, 32)
        panel.horizontal = True
        self.assertEqual(methods["scroll_metrics"](panel), (3, 65, 70))
        methods["scroll_to"](panel, 5)
        panel.Scroll.assert_called_with(5, -1)
        panel.VirtualSize = panel.ClientSize
        self.assertEqual(methods["scroll_metrics"](panel), (0, 0, 0))

    def test_grid_hit_testing_uses_the_same_columns_and_scroll_offset_as_paint(self):
        methods = self.methods("FileGrid", {"layout_tiles", "target"})
        grid = SimpleNamespace(ClientSize=SimpleNamespace(width=800), FromDIP=lambda n:n,
                               frame=SimpleNamespace(file_items=list(range(9))), SetVirtualSize=Mock(),
                               CalcUnscrolledPosition=lambda x,y:(x, y+164))
        methods["layout_tiles"](grid)
        self.assertEqual(grid.columns, 4)
        self.assertEqual((grid.preview_top, grid.preview_height, grid.title_top, grid.tile_height), (8, 100, 112, 148))
        hit = lambda x,y: methods["target"](grid, (x,y))
        self.assertEqual(hit(5, 5), (4, ""))
        self.assertEqual(hit(grid.tile_width-38, 116), (4, "操作"))
        self.assertEqual(hit(grid.tile_width-11, 143), (4, "操作"))
        self.assertEqual(hit(grid.tile_width-39, 120), (4, ""))
        self.assertEqual(hit(grid.tile_width-10, 120), (4, ""))
        self.assertEqual(hit(grid.tile_width-11, 115), (4, ""))
        self.assertEqual(hit(grid.tile_width-11, 144), (4, ""))
        self.assertEqual(hit(grid.tile_width+1, 40), (-1, ""))
        self.assertEqual(hit(grid.stride+2, 40), (5, ""))
        self.assertEqual(hit(grid.stride+2, 151), (5, ""))
        self.assertEqual(hit(grid.stride+2, 152), (-1, ""))
        grid.ClientSize.width = 488
        methods["layout_tiles"](grid)
        self.assertEqual(grid.columns, 3)
        self.assertEqual(hit(5, 5), (3, ""))

    def test_hand_cursor_respects_disabled_state_and_hit_target(self):
        source = Path(__file__).with_name("assistant.py")
        tree = ast.parse(source.read_text(encoding="utf-8"))
        tree.body = [node for node in tree.body if getattr(node, "name", "") == "bind_hand_cursor"]
        scope = {"wx": SimpleNamespace(Cursor=lambda value:value, CURSOR_HAND="hand", CURSOR_NO_ENTRY="no-entry",
                                        EVT_SET_CURSOR="cursor", Point=lambda x,y:(x,y))}
        exec(compile(tree, str(source), "exec"), scope)
        geometry = SimpleNamespace(Contains=lambda point: 0 <= point[0] < 8 and 0 <= point[1] < 8)
        parent = SimpleNamespace(Bind=Mock(), IsTopLevel=lambda:True, ClientToScreen=lambda point:point,
                                 ScreenToClient=lambda point:point, GetClientRect=lambda:geometry)
        window = SimpleNamespace(Bind=Mock(), GetParent=lambda:parent, IsTopLevel=lambda:False, IsShown=lambda:True,
                                 GetScreenRect=lambda:geometry, GetClientRect=lambda:geometry,
                                 ClientToScreen=lambda point:point, ScreenToClient=lambda point:point, IsEnabled=Mock())
        parent.GetChildren = lambda:[window]
        active = lambda point: point == (2, 3)
        scope["bind_hand_cursor"](window, active)
        cursor_event, handler = window.Bind.call_args.args
        self.assertEqual(cursor_event, "cursor")
        parent_handler = parent.Bind.call_args.args[1]
        for callback in (handler, parent_handler):
            for enabled, point, expected in ((True, (2, 3), "hand"), (False, (2, 3), "no-entry"),
                                             (True, (4, 5), None), (False, (10, 3), None)):
                window.IsEnabled.return_value = enabled
                event = Mock(GetX=lambda:point[0], GetY=lambda:point[1])
                callback(event)
                if expected:
                    event.SetCursor.assert_called_once_with(expected)
                    event.Skip.assert_not_called()
                else:
                    event.SetCursor.assert_not_called()
                    event.Skip.assert_called_once()

    def test_cached_protection_root_is_reused_until_invalidated(self):
        methods = self.methods("Assistant", {"advance_cleanup"})
        methods.update(SPACE_PAGE=3, CLEANUP_TAB=0)
        root = {"": []}
        cleanup = Mock(ready=lambda:True, needs_state=False, root_read=None, protection_request=None, protection_root_failed=False,
                       protected=SimpleNamespace(children=root))
        cleanup.sections.GetSelection.return_value = 2
        window = Mock(token="A", cleanup_auto_token="A", cleanup=cleanup, queue=[], file_drag=False, file_picker_open=False)
        window.book.GetSelection.return_value = 3
        window.space_tabs.GetSelection.return_value = 0
        methods["advance_cleanup"](window)
        self.assertIsNone(cleanup.protection_request)
        root.clear()
        cleanup.protection_root_failed = True
        methods["advance_cleanup"](window)
        self.assertIsNone(cleanup.protection_request)
        cleanup.protection_root_failed = False
        methods["advance_cleanup"](window)
        self.assertEqual(cleanup.protection_request, ("list", ""))

    def test_read_only_apps_start_during_quiet_status_and_reject_old_device(self):
        methods = self.methods("Assistant", {"load_apps"})
        queue = []
        methods["wx"].CallAfter = lambda fn, *args: queue.append((fn, args))
        basic = [dict(package="com.test", name="com.test", icon="", size=-1)]
        complete = [dict(package="com.test", name="测试", icon="", size=42)]
        methods["desk"] = SimpleNamespace(apps=lambda token, on_basic: (on_basic(basic), complete)[1])
        future = Future()
        worker = Mock()
        worker.submit.side_effect = lambda work: (future.set_result(work()), future)[1]
        status = Future()
        window = Mock(pending=status, pending_quiet_status=True, quiet_status_action=None,
                      apps_request=None, apps_token="", app_items=[], token="a", closing=False, apps_worker=worker,
                      cleanup=SimpleNamespace(busy=False))
        methods["load_apps"](window)
        self.assertIs(window.pending, status)
        self.assertIs(window.apps_request, future)
        self.assertFalse(window.pending_quiet_status)
        queue.pop(0)[0](basic)
        self.assertEqual(window.app_items, basic)
        self.assertEqual(window.apps_token, "a")
        window.token = "b"
        queue.pop(0)[0](future, lambda *_: None)
        self.assertEqual(window.app_items, basic)

    def test_protection_keeps_viewport_until_directory_result(self):
        update = self.methods("CleanupPage", {"update_protection_view"})["update_protection_view"]
        page = Mock(protection_root_failed=False)
        for children, visible in (({}, True), ({"": []}, False), ({"": ["a"]}, True)):
            page.protected.children = children
            update(page)
            page.protected.Show.assert_called_with(visible)
            page.protection_placeholder.Show.assert_called_with(not visible)

    def test_qr_dialog_requires_detection_and_same_headset(self):
        from base64 import b64decode
        methods = self.methods("Assistant", {"show_qr"})
        methods.update(desk=Mock(), b64decode=b64decode)
        methods["desk"].qr.return_value = {"image": "YWJj"}
        for token, found in (("a", None), ("b", object()), ("a", object())):
            window = Mock(token="a", qr_open=False)
            window.available_other_target.return_value = "a"
            window.focus_qr.return_value = found
            methods["show_qr"](window, None)
            window.show_qr_dialog.assert_not_called()
            capture, done = window.submit.call_args.args
            result = capture()
            window.focus_qr.assert_called_once_with(b"abc")
            window.token = token
            done(result, "")
            self.assertFalse(window.qr_open)
            if token == "a" and found:
                window.show_qr_dialog.assert_called_once_with(found)
            else:
                window.show_qr_dialog.assert_not_called()
                self.assertTrue(window.toast.call_args.args[1])

    def test_root_preload_requires_matching_device_storage_and_path(self):
        methods = self.methods("Assistant", {"accept_file_root", "load_files"})
        methods.update(FILES_PAGE=2)
        window = Mock(token="A", file_token="A", closing=False, file_refresh_needed=True,
                      file_path="", file_ready=False, pending=None, file_directory_cache=OrderedDict(),
                      file_thumb_cache=OrderedDict(), file_route_generation=0, file_request=None,
                      file_next_route=None, storage_ids=["internal", "usb"])
        window.book.GetSelection.return_value = 2
        window.selected_storage.return_value = "internal"
        window.file_context.side_effect = lambda: (window.file_token, window.file_path, window.selected_storage.return_value)
        accept = methods["accept_file_root"]
        accept(window, "stale", [])
        window.file_path = "Download"
        accept(window, "A", [])
        window.file_path = ""
        window.selected_storage.return_value = "usb"
        accept(window, "A", [])
        window.render_files.assert_not_called()
        window.selected_storage.return_value = "internal"
        accept(window, "A", [])
        window.render_files.assert_called_once()
        self.assertTrue(window.file_ready)
        self.assertFalse(window.file_refresh_needed)
        root = window.cleanup.root_read = Future()
        methods["load_files"](window, "")
        self.assertEqual(window.submit.call_args.args[0], root.result)
        methods["load_files"](window, "", notify=True)
        self.assertNotEqual(window.submit.call_args.args[0], root.result)

    def test_directory_cache_is_read_only_and_only_latest_navigation_is_requested(self):
        methods = self.methods("Assistant", {"load_files", "file_actions_ready"})
        methods["desk"] = Mock()
        target = ("A", "Pictures", "internal")
        cached = [{"name": "old.png", "dir": False, "size": 10}]
        window = Mock(token="A", file_token="A", closing=False, pending=None,
                      pending_quiet_status=False, file_request=None, file_next_route=None,
                      file_path="", file_ready=True, file_items=[], file_route_generation=0,
                      file_directory_cache=OrderedDict({target: cached}), file_thumb_cache=OrderedDict(),
                      storage_ids=["internal"])
        window.file_context.side_effect = lambda: (window.file_token, window.file_path, "internal")
        window.selected_storage.return_value = "internal"
        callbacks = []

        def submit(read, done, **kwargs):
            callbacks.append((read, done))
            window.pending = window.file_request = object()

        window.submit.side_effect = submit
        methods["load_files"](window, "Pictures")
        self.assertIs(window.file_items, cached)
        self.assertFalse(methods["file_actions_ready"](window))
        methods["load_files"](window, "Documents")
        methods["load_files"](window, "Download")
        self.assertEqual(window.file_path, "Download")
        self.assertEqual(len(callbacks), 1)
        window.pending = window.file_request = None
        callbacks[0][1]({"items": [{"name": "stale", "dir": False}]}, "")
        self.assertEqual(len(callbacks), 2)
        callbacks[1][0]()
        methods["desk"].files.assert_called_once_with("A", "list", "Download", storage="internal")
        self.assertEqual(window.file_items, [])
        self.assertFalse(methods["file_actions_ready"](window))
        fresh = [{"name": "fresh.txt", "dir": False, "size": 1}]
        window.pending = window.file_request = None
        callbacks[1][1]({"items": fresh}, "")
        self.assertTrue(methods["file_actions_ready"](window))
        self.assertEqual(window.file_directory_cache[("A", "Download", "internal")], fresh)

    def test_mixed_file_selection_and_batch_delete_uses_one_confirmation(self):
        methods = self.methods("Assistant", {"toggle_file_selection", "select_all_files", "batch_file_change"})
        methods.update(json=json, desk=Mock())
        wx = methods["wx"]
        wx.ID_YES, wx.YES_NO, wx.NO_DEFAULT, wx.ICON_WARNING = 1, 1, 2, 4
        dialog = MagicMock()
        dialog.__enter__.return_value = dialog
        dialog.ShowModal.return_value = wx.ID_YES
        wx.MessageDialog = Mock(return_value=dialog)
        window = Mock(file_multi_mode=True, file_items=[{"name":"a.png", "dir":False}, {"name":"sub", "dir":True}],
                      file_selected_names=set(), file_thumb_cache=OrderedDict(), file_directory_cache=OrderedDict())
        window.file_context.return_value = ("A", "Pictures", "internal")
        window.child_file_path.side_effect = lambda name: "Pictures/" + name
        window.file_actions_ready.return_value = window.check_file_context.return_value = True
        select = methods["toggle_file_selection"]
        select(window, 0)
        self.assertEqual(window.file_selected_names, {"a.png"})
        methods["select_all_files"](window)
        self.assertEqual(window.file_selected_names, {"a.png", "sub"})
        methods["select_all_files"](window)
        self.assertEqual(window.file_selected_names, set())
        methods["select_all_files"](window)
        methods["batch_file_change"](window, "batch-delete")
        wx.MessageDialog.assert_called_once()
        self.assertIn("全部内容也将删除", wx.MessageDialog.call_args.args[1])
        work, done = window.submit.call_args.args
        work()
        self.assertEqual(methods["desk"].files.call_args.args[:2], ("A", "batch-delete"))
        self.assertEqual(json.loads(methods["desk"].files.call_args.args[2]),
                         [{"path":"Pictures/a.png", "dir":False}, {"path":"Pictures/sub", "dir":True}])
        done({"succeeded":1, "failed":1}, "")
        self.assertEqual(window.file_selected_names, set())
        self.assertTrue(window.file_refresh_needed)
        window.toast.assert_called_with("已删除 1 项，失败 1 项", True)
        methods["select_all_files"](window)
        wx.ID_OK, wx.DD_DEFAULT_STYLE, wx.DD_DIR_MUST_EXIST = 2, 1, 2
        dialog.ShowModal.return_value = wx.ID_OK
        dialog.GetPath.return_value = r"C:\Downloads"
        wx.DirDialog = Mock(return_value=dialog)
        methods["batch_file_change"](window, "batch-download")
        wx.DirDialog.assert_called_once()
        window.submit.call_args.args[0]()
        self.assertEqual(methods["desk"].files.call_args.args[1:],
                         ("batch-download", '[{"path":"Pictures/a.png","dir":false},{"path":"Pictures/sub","dir":true}]',
                          r"C:\Downloads", "internal"))

    def test_files_reentry_restores_pending_request_without_duplicate(self):
        methods = self.methods("Assistant", {"select"})
        methods.update(FILES_PAGE=2, SPACE_PAGE=3, DEVICE_PAGE=0, OTHER_PAGE=4,
                       SETTINGS_PAGE=6, HISTORY_PAGE=5)
        pending = Future()
        window = MagicMock(token="a", pending=pending, file_request=pending, file_refresh_needed=False)
        window.book.GetSelection.return_value = 5
        methods["select"](window, 2)
        window.begin_content_loading.assert_called_once_with(pending, "files")
        window.load_files.assert_not_called()

    def test_loading_starts_immediately_and_retries_layout(self):
        methods = self.methods("Assistant", {"begin_content_loading"})
        methods["wx"].CallAfter = Mock()
        window = Mock(closing=False, pending=Future())
        page = window.file_list.GetParent.return_value
        window.loading_page.return_value = page
        methods["begin_content_loading"](window, window.pending, "files")
        window.file_empty.Hide.assert_called_once()
        window.show_content_indicator.assert_called_once()
        methods["wx"].CallAfter.assert_called_once_with(window.show_content_indicator)

    def test_page_spinner_only_on_initial_blank_list_loads(self):
        methods = self.methods("Assistant", {"loading_page", "begin_content_loading"})
        methods.update(FILES_PAGE=2, SPACE_PAGE=3, CLEANUP_TAB=0)
        methods["wx"].CallAfter = Mock()
        window = Mock(token="a", apps_token="", app_items=[], file_items=[], file_ready=False,
                      pending=Future(), closing=False, content_loading_page=None)
        page = methods["loading_page"]
        window.book.GetSelection.return_value = 1
        self.assertIs(page(window, "apps"), window.active_app_list.return_value.view.GetParent.return_value)
        window.apps_token = "a"
        self.assertIsNone(page(window, "apps"))
        window.apps_token = ""
        window.app_items = ["existing"]
        self.assertIsNone(page(window, "apps"))
        window.book.GetSelection.return_value = 2
        self.assertIs(page(window, "files"), window.book.GetCurrentPage.return_value)
        window.file_ready = True
        self.assertIsNone(page(window, "files"))
        window.file_ready = False
        window.file_items = ["existing"]
        self.assertIsNone(page(window, "files"))
        window.book.GetSelection.return_value = 3
        window.space_tabs.GetSelection.return_value = 0
        window.cleanup.sections.GetSelection.return_value = 2
        window.cleanup.protection_root_failed = False
        window.cleanup.protected.children = {}
        self.assertIs(page(window, "protection"), window.cleanup.sections.GetCurrentPage.return_value)
        window.cleanup.protected.children = {"": []}
        self.assertIsNone(page(window, "protection"))
        window.cleanup.protected.children = {}
        window.cleanup.protection_root_failed = True
        self.assertIsNone(page(window, "protection"))
        window.pending.set_exception(ValueError("load failed"))
        methods["begin_content_loading"](window, window.pending, "protection")
        window.loading_page.assert_not_called()
        window.show_content_indicator.assert_not_called()

    def test_update_arrow_frames_render_inside_circle_without_svg_clip(self):
        import math
        source = Path(__file__).with_name("assistant.py")
        tree = ast.parse(source.read_text(encoding="utf-8"))
        tree.body = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "update_arrow_segments"]
        scope = {"sqrt": math.sqrt}
        exec(compile(tree, str(source), "exec"), scope)
        frames = []
        for phase in range(30):
            segments = scope["update_arrow_segments"](phase)
            self.assertTrue(segments)
            pixels = set()
            for x1, y1, x2, y2 in segments:
                for i in range(101):
                    x, y = x1 + (x2 - x1) * i / 100, y1 + (y2 - y1) * i / 100
                    for dx in range(-8, 9):
                        for dy in range(-8, 9):
                            if dx * dx + dy * dy <= 8 * 8:
                                px, py = round(x * 10) + dx, round(y * 10) + dy
                                pixels.add((px, py))
            self.assertTrue(all((x - 120) ** 2 + (y - 120) ** 2 < 92 ** 2 for x, y in pixels))
            frames.append(pixels)
        self.assertNotEqual(frames[0], frames[15])
        self.assertNotEqual(frames[15], frames[29])
        self.assertEqual(scope["update_arrow_segments"](0), scope["update_arrow_segments"](30)[-3:])

    def test_shared_button_colors_cover_primary_secondary_and_danger(self):
        source = Path(__file__).with_name("assistant.py")
        tree = ast.parse(source.read_text(encoding="utf-8"))
        tree.body = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in ("action_surface", "action_border")]
        scope = {}
        exec(compile(tree, str(source), "exec"), scope)
        surface = scope["action_surface"]
        self.assertEqual([surface("#E4ECFF", hover, pressed) for hover, pressed in ((False, False), (True, False), (True, True))],
                         ["#E4ECFF", "#D2E0FF", "#BCCFFF"])
        self.assertEqual([scope["action_border"]("#E4ECFF", hover, pressed) for hover, pressed in ((False, False), (True, False), (True, True))],
                         ["#B9C9FA", "#96AEF2", "#738FE5"])
        self.assertEqual([surface("#FDE9E9", True, pressed) for pressed in (False, True)], ["#F9D8DB", "#F4C7CB"])
        self.assertEqual([surface("#EFEFF0", True, pressed) for pressed in (False, True)], ["#E0EBFF", "#CFDEFF"])

    def test_pairing_spinner_tracks_wait_success_and_failure(self):
        methods = self.methods("Assistant", {"direct_done"})
        window = Mock(closing=False, direct_busy=False, direct_state={}, test_awake_future=None,
                      setup_pair_token=None)
        for result, expected in (({"ok": True, "data": {"awaitingConfirmation": True}}, True),
                                 ({"ok": True, "data": {"paired": True}}, False),
                                 ({"ok": False, "error": "失败"}, False)):
            methods["direct_done"](window, "status", result)
            window.set_connection_loading.assert_called_with(window.direct_pair, expected)
        methods["direct_done"](window, "pair", {"ok": False, "error": "失败"})
        window.set_connection_loading.assert_called_with(window.direct_pair, False)

    def test_failed_direct_status_discards_previous_usb_receipt(self):
        methods = self.methods("Assistant", {"direct_done"})
        window = Mock(closing=False, direct_busy=False, direct_state={"paired": True, "online": False,
                      "headsetToken": "headset", "usbPairingVerified": True}, test_awake_future=None,
                      setup_pair_token=None)
        methods["direct_done"](window, "status", {"ok": False, "error": "失败"})
        self.assertTrue(window.direct_state["paired"])
        self.assertFalse(window.direct_state["usbPairingVerified"])
        state = dict(usb=True, autoToken="headset", companionRunning=None)
        self.assertFalse(device_flow.companion_connected(state, window.direct_state))

    def test_connection_spinner_does_not_change_button_label_or_width(self):
        methods = self.methods("Assistant", {"set_connection_loading", "animate_connection_loading"})
        methods.update(ACTION_ICON_SIZE=16, CHECK_PATH="spinner", icon_bitmap=Mock(return_value="frame"))
        button = Mock(FromDIP=lambda size: size)
        window = Mock(connection_loading=set(), connection_loading_frame=0)
        window.animate_connection_loading.side_effect = lambda event: methods["animate_connection_loading"](window, event)
        methods["set_connection_loading"](window, button, True)
        self.assertEqual(button.loading_icon, "frame")
        self.assertIn(button, window.connection_loading)
        button.SetLabel.assert_not_called()
        button.SetMinSize.assert_not_called()
        methods["set_connection_loading"](window, button, False)
        self.assertIsNone(button.loading_icon)
        self.assertFalse(window.connection_loading)
        window.connection_loading_timer.Stop.assert_called_once()

    def test_update_check_loading_stays_on_button(self):
        methods = self.methods("Assistant", {"check_updates", "spin_update"})
        methods.update(monotonic=lambda:1, events=Mock(), updater=Mock())
        window = Mock(closing=False, checking_update=False, updating=False, check_frames=["frame"], pending=None)
        window.update_worker.submit.return_value = Future()
        methods["check_updates"](window, manual=True)
        methods["spin_update"](window, None)
        window.check_update_button.Disable.assert_called_once()
        window.check_update_button.show_ring.assert_called_once_with(True)
        window.check_update_button.SetBitmapDisabled.assert_called_once_with("frame")
        window.begin_content_loading.assert_not_called()
        self.assertIsNone(window.pending)

    def test_update_check_displays_latest_target_on_one_arrow(self):
        methods = self.methods("Assistant", {"finish_update_check"})
        import updater
        methods.update(updater=updater)
        window = Mock(closing=False, current_version="0.109.2", check_frames=["check"], install_icon="install")
        for steps in ((Mock(), Mock()), ()):
            window.reset_mock()
            result = Future()
            plan = updater.UpdatePlan("0.110.2", "最新日志", steps, Mock(),
                                      "缺少增量包" if not steps else "")
            result.set_result(plan)
            with patch.object(updater, "failed_update", return_value=False):
                methods["finish_update_check"](window, result, True)
            window.release_notes.update_notes.assert_called_once_with(plan)
            window.update_badge.display.assert_called_once_with("最新 v0.110.2")
            window.check_update_button.SetBitmap.assert_called_once_with("install")
            window.check_update_button.SetName.assert_called_once_with("更新至 v0.110.2")
            window.next_update_button.assert_not_called()
            window.full_update_button.assert_not_called()

    def test_delta_failure_never_downloads_full_automatically(self):
        methods = self.methods("Assistant", {"install_update"})
        wx = MagicMock(YES_NO=1, CANCEL=2, NO_DEFAULT=4, ID_YES=3, ID_NO=5)
        methods.update(monotonic=lambda: 1, updater=Mock(), wx=wx)
        full = SimpleNamespace(version="0.110.2", incremental=False, size=1048576)
        steps = (SimpleNamespace(version="0.110.0"), SimpleNamespace(version="0.110.2"))
        plan = SimpleNamespace(latest_version=full.version, steps=steps, full=full, step_error="")
        window = Mock(closing=False, updating=False, update_waiting=False, checking_update=False,
                      update_failed=False, available_update=plan, pending=None, update_blocking_reason=Mock(return_value=""))
        methods["install_update"](window, None)
        window.submit.call_args.args[0]()
        self.assertEqual(methods["updater"].download_chain.call_args.args[0], steps)
        window.submit.call_args.args[1](None, "增量包校验失败")
        window.submit.assert_called_once()
        wx.MessageDialog.assert_not_called()
        self.assertTrue(window.update_failed)
        dialog = wx.MessageDialog.return_value.__enter__.return_value
        dialog.ShowModal.return_value = wx.ID_YES
        methods["install_update"](window, None)
        self.assertEqual(window.submit.call_count, 2)
        window.submit.call_args.args[0]()
        self.assertIs(methods["updater"].download.call_args.args[0], full)

    def test_full_installer_requires_explicit_consent(self):
        methods = self.methods("Assistant", {"install_update"})
        wx = MagicMock(YES_NO=1, CANCEL=2, NO_DEFAULT=4, ID_YES=3, ID_NO=5)
        methods.update(monotonic=lambda: 1, updater=Mock(), wx=wx)
        full = SimpleNamespace(version="0.110.2", incremental=False, size=1048576)
        window = Mock(closing=False, updating=False, update_waiting=False, checking_update=False,
                      update_failed=False,
                      available_update=SimpleNamespace(latest_version="0.110.2", steps=(), full=full, step_error="缺少增量包"),
                      pending=None, update_blocking_reason=Mock(return_value=""))
        dialog = wx.MessageDialog.return_value.__enter__.return_value
        dialog.ShowModal.return_value = 0
        methods["install_update"](window, None)
        window.submit.assert_not_called()
        dialog.ShowModal.return_value = wx.ID_NO
        methods["install_update"](window, None)
        window.check_updates.assert_called_once_with(manual=True)
        window.submit.assert_not_called()
        dialog.ShowModal.return_value = wx.ID_YES
        methods["install_update"](window, None)
        window.submit.assert_called_once()
        window.submit.call_args.args[0]()
        self.assertIs(methods["updater"].download.call_args.args[0], full)

    def test_install_update_progress_and_failure_stay_on_arrow_button(self):
        methods = self.methods("Assistant", {"install_update", "spin_update"})
        bitmap = Mock()
        updater = Mock()
        methods.update(monotonic=lambda:1.5, updater=updater, update_progress_bitmap=bitmap)
        update = SimpleNamespace(version="0.77.0", incremental=True)
        window = Mock(closing=False, updating=False, update_waiting=False, checking_update=False, update_failed=False, available_update=SimpleNamespace(latest_version=update.version, steps=(update,), full=None),
                      pending=None, update_blocking_reason=Mock(return_value=""), FromDIP=lambda n:n)
        start, draw = methods["install_update"], methods["spin_update"]
        start(window, None)
        start(window, None)
        window.submit.assert_called_once()
        self.assertTrue(window.updating)
        action, finish = window.submit.call_args.args
        action()
        report = updater.download_chain.call_args.kwargs["progress"]
        report(5, 10)
        draw(window, None)
        bitmap.assert_called_with(32, 0, 180, 0)
        report(0, None)
        methods["monotonic"] = lambda:2.0
        draw(window, None)
        bitmap.assert_called_with(32, 90, 79, 12)
        finish(None, "更新下载失败")
        self.assertFalse(window.updating)
        window.spin_timer.Stop.assert_called_once()
        window.check_update_button.Enable.assert_called_once()
        window.check_update_button.SetBitmapDisabled.assert_called_with(window.install_icon)
        window.check_update_button.SetName.assert_called_with("更新至 v0.77.0")
        window.begin_content_loading.assert_not_called()
        updater.launch_chain.assert_not_called()

    def test_download_handoff_launches_once_and_rechecks_real_work(self):
        methods = self.methods("Assistant", {"install_update"})
        updater = Mock()
        methods.update(monotonic=lambda: 1, events=Mock(), updater=updater)
        for blocker in ("", "空间管理任务正在执行"):
            with self.subTest(blocker=blocker):
                updater.reset_mock()
                window = Mock(closing=False, updating=False, update_waiting=False, checking_update=False,
                              update_failed=False, current_version="0.99.0", available_update=SimpleNamespace(latest_version="1.0.0", steps=(SimpleNamespace(version="1.0.0", incremental=True),), full=None), pending=None,
                              update_blocking_reason=Mock(side_effect=["", blocker]))
                methods["install_update"](window, None)
                methods["install_update"](window, None)
                window.submit.assert_called_once()
                done = window.submit.call_args.args[1]
                done("installer.exe", "")
                if blocker:
                    updater.discard.assert_not_called()
                    updater.launch_chain.assert_not_called()
                    window.log_update_blocked.assert_called_once_with("启动安装向导", blocker)
                    window.exit_application.assert_not_called()
                else:
                    updater.launch_chain.assert_called_once_with("installer.exe", window.available_update.steps, window.current_version)
                    window.exit_application.assert_called_once()

    def test_update_handoff_does_not_interrupt_direct_work_and_releases_on_launch_failure(self):
        methods = self.methods("Assistant", {"install_update"})
        updater = Mock(UpdateError=RuntimeError)
        events = Mock()
        methods.update(monotonic=lambda: 1, events=events, updater=updater)
        for claim in (False, True):
            with self.subTest(claim=claim):
                updater.reset_mock()
                updater.launch_chain.side_effect = OSError("not available")
                window = Mock(closing=False, updating=False, update_waiting=False, checking_update=False,
                              update_failed=False, current_version="0.99.0", available_update=SimpleNamespace(latest_version="1.0.0", steps=(SimpleNamespace(version="1.0.0", incremental=True),), full=None), pending=None,
                              update_blocking_reason=Mock(return_value=""))
                window.direct_session.request.return_value = {"ok": True, "data": claim}
                methods["install_update"](window, None)
                window.submit.call_args.args[1]("installer.exe", "")
                if claim:
                    self.assertEqual([call.args[0]["op"] for call in window.direct_session.request.call_args_list],
                                     ["begin-update-handoff", "end-update-handoff"])
                    window.exit_application.assert_not_called()
                else:
                    updater.launch_chain.assert_not_called()
                    window.log_update_blocked.assert_called_once_with("启动安装向导", "头显直连操作正在执行")

    def test_update_wait_does_not_stick_if_status_future_fails(self):
        methods = self.methods("Assistant", {"finish"})
        result = Future()
        result.set_exception(RuntimeError("transport failed"))
        window = Mock(closing=False, apps_request=None, update_waiting=True, pending=result, quiet_status_action=None)
        methods["finish"](window, result, True)
        self.assertFalse(window.update_waiting)
        self.assertIsNone(window.pending)
        window.check_update_button.Enable.assert_called_once()
        window.install_update.assert_called_once_with(None)
        window.log_update_blocked.assert_not_called()
        window.schedule_refresh.assert_not_called()

    def test_queued_missing_chain_starts_after_status_checks(self):
        methods = self.methods("Assistant", {"install_update", "finish"})
        full = SimpleNamespace(version="0.110.2", incremental=False, size=1048576)
        result = Future()
        window = Mock(closing=False, apps_request=None, updating=False, checking_update=False, update_waiting=False,
                      update_failed=False, available_update=SimpleNamespace(latest_version="0.110.2", steps=(), full=full),
                      pending=result, pending_quiet_status=True, quiet_status_action=None,
                      update_blocking_reason=Mock(return_value=""))
        methods["install_update"](window, None)
        self.assertTrue(window.update_waiting)
        result.set_exception(RuntimeError("transport failed"))
        methods["finish"](window, result, True)
        window.install_update.assert_called_once_with(None)
        window.submit.assert_not_called()

    def test_failed_status_with_queued_action_does_not_start_update(self):
        methods = self.methods("Assistant", {"finish"})
        result = Future()
        result.set_exception(RuntimeError("transport failed"))
        action = Mock()
        window = Mock(closing=False, apps_request=None, update_waiting=True, pending=result, quiet_status_action=action)
        methods["finish"](window, result, True)
        action.assert_not_called()
        window.install_update.assert_not_called()
        window.log_update_blocked.assert_called_once_with("准备下载", "设备状态检查失败，待执行操作未完成")
        self.assertFalse(window.update_waiting)

    def test_update_waits_for_quiet_poll_and_starts_once(self):
        methods = self.methods("Assistant", {"install_update"})
        methods.update(monotonic=lambda: 1, events=Mock(), updater=Mock())
        window = Mock(closing=False, updating=False, update_waiting=False, checking_update=False,
                      update_failed=False, current_version="0.99.0", available_update=SimpleNamespace(latest_version="1.0.0", steps=(SimpleNamespace(version="1.0.0", incremental=True),), full=None), pending=Future(),
                      pending_quiet_status=True, quiet_status_action=None,
                      update_blocking_reason=Mock(return_value=""))
        window.install_update.side_effect = lambda event: methods["install_update"](window, event)
        methods["install_update"](window, None)
        methods["install_update"](window, None)
        window.submit.assert_not_called()
        self.assertIsNone(window.quiet_status_action)
        window.pending = None
        window.update_waiting = False
        window.install_update(None)
        window.submit.assert_called_once()
        self.assertTrue(window.updating)
        self.assertFalse(window.update_waiting)

    def test_update_block_records_reason_and_failed_filter(self):
        import task_events
        emitted = []
        methods = self.methods("Assistant", {"update_blocking_reason", "log_update_blocked", "install_update"})
        methods.update(events=task_events, monotonic=lambda: 1, updater=Mock())
        window = Mock(closing=False, updating=False, update_waiting=False, checking_update=False,
                      update_failed=False, current_version="0.99.0", available_update=SimpleNamespace(latest_version="1.0.0", steps=(SimpleNamespace(version="1.0.0", incremental=True),), full=None), pending=None, queue=[], active=None,
                      cleanup=SimpleNamespace(busy=False), file_drag=False, file_picker_open=False,
                      file_thumb_pending=True, file_preview=None, recording_session=None, live_capture=None,
                      direct_busy=False, test_awake_future=None)
        window.update_blocking_reason.side_effect = lambda: methods["update_blocking_reason"](window)
        window.log_update_blocked.side_effect = lambda stage, reason: methods["log_update_blocked"](window, stage, reason)
        self.assertEqual(window.update_blocking_reason(), "")
        window.file_preview = object()
        with patch.object(task_events, "_listener", emitted.append):
            methods["install_update"](window, None)
        window.submit.assert_not_called()
        self.assertEqual((emitted[0]["category"], emitted[0]["state"], emitted[0]["stage"]),
                         ("更新与设置", "failed", "准备下载"))
        self.assertIn("文件预览", emitted[0]["message"])
        self.assertTrue(emitted[0]["terminal"])
        record = self.methods("Assistant", {"add_task_event", "task_record_contents", "record_category"})
        record.update(events=task_events, strftime=strftime, localtime=localtime)
        record["wx"].CallLater = Mock(return_value=object())
        log = Mock(closing=False, entries=[], live_task_ids=set(), keep=False, saved_task_batch=None)
        record["add_task_event"](log, emitted[0])
        self.assertEqual(record["record_category"](log.entries[0]), "更新与设置")
        self.assertEqual(record["task_record_contents"](log, log.entries[0])[3], "failed")

    def test_late_headset_stage_same_timestamp_merges_without_reopening_task(self):
        import task_events
        emitted = []
        with patch.object(task_events, "_listener", emitted.append):
            task = task_events.Task("头显日志", "开启无线调试")
            task.emit("开始", "running", "HEADSET_WIRELESS_ENABLE__STARTED", "开始")
            task.finish("succeeded", "HEADSET_WIRELESS_ENABLE__COMPLETED", "成功")
        emitted[0]["at"] = emitted[1]["at"]
        scope = self.methods("Assistant", {"add_task_event", "task_record_contents"})
        scope.update(events=task_events, strftime=strftime, localtime=localtime)
        log = Mock(closing=False, entries=[], live_task_ids=set(), keep=False, saved_task_batch=1)
        for event in emitted[::-1] * 3:
            scope["add_task_event"](log, event)
        self.assertEqual(len(log.entries), 1)
        self.assertEqual(log.entries[0]["events"], emitted)
        self.assertFalse(log.live_task_ids)
        self.assertEqual(scope["task_record_contents"](log, log.entries[0])[3], "succeeded")

    def test_old_application_record_is_enriched_and_survives_reopening(self):
        import task_events
        names = {"valid_saved_record", "record_category", "saved_application", "application_snapshot",
                 "backfill_record_applications"}
        methods = self.methods("Assistant", names)
        methods.update(events=task_events, findall=findall)
        legacy = ["2026-12-23", "已卸载 com.example.guide"]
        unknown = ["2026-12-23", "卸载失败"]
        window = SimpleNamespace(entries=[legacy, unknown], save_records=Mock(),
                                 app_items=[dict(package="com.example.guide", name="空间导览", icon="")])
        window.record_category = methods["record_category"]
        window.saved_application = methods["saved_application"]
        window.application_snapshot = lambda package: methods["application_snapshot"](window, package)
        methods["backfill_record_applications"](window)
        window.save_records.assert_called_once()
        restored = json.loads(json.dumps(window.entries))
        self.assertTrue(all(methods["valid_saved_record"](record) for record in restored))
        self.assertEqual(methods["record_category"](restored[0]), "应用管理")
        self.assertEqual(restored[0]["legacy"], legacy)
        self.assertEqual(methods["saved_application"](restored[0]),
                         dict(package="com.example.guide", name="空间导览", icon=""))
        self.assertIsNone(methods["saved_application"](restored[1]))

    def test_verified_media_duration_is_read_without_loading_the_video(self):
        methods = self.methods("Assistant", set())
        source = Path(__file__).with_name("assistant.py")
        module = ast.parse(source.read_text(encoding="utf-8"))
        assistant = next(node for node in module.body if isinstance(node, ast.ClassDef) and node.name == "Assistant")
        definition = next(node for node in assistant.body if isinstance(node, ast.FunctionDef) and node.name == "media_duration")
        definition.decorator_list = [decorator for decorator in definition.decorator_list if isinstance(decorator, ast.Call)]
        methods.update(os=os, lru_cache=lru_cache)
        exec(compile(ast.Module(body=[definition], type_ignores=[]), str(source), "exec"), methods)
        read_duration = methods["media_duration"]

        def atom(name, payload):
            return (8 + len(payload)).to_bytes(4, "big") + name + payload

        def body(version, duration):
            size = 8 if version else 4
            return bytes([version]) + bytes(3 + size * 2) + (1000).to_bytes(4, "big") + duration.to_bytes(size, "big")

        with TemporaryDirectory(dir=os.getenv("LINKDESK_TEST_WORK")) as temp:
            path = Path(temp) / "record.mp4"
            for version in (0, 1):
                path.write_bytes(atom(b"mdat", b"video") + atom(b"moov", atom(b"mvhd", body(version, 7000))))
                self.assertEqual(read_duration(path, version), 7)
            path.write_bytes(atom(b"moov", atom(b"mvhd", b"bad")))
            self.assertIsNone(read_duration(path, 2))

    def test_reentering_application_list_loads_only_after_invalidation(self):
        methods = self.methods("Assistant", {"refresh_section"})
        methods.update(SPACE_PAGE=3, CLEANUP_TAB=0)
        window = Mock(token="A", apps_token="A", apps_request=None, pending=None, cleanup=SimpleNamespace(busy=False))
        window.book.GetSelection.return_value = 1
        methods["refresh_section"](window)
        window.render_apps.assert_called_once_with(window.active_app_list.return_value)
        window.load_apps.assert_not_called()
        window.apps_token = ""
        methods["refresh_section"](window)
        window.load_apps.assert_called_once_with()

    def test_application_list_shows_loading_while_another_request_is_pending(self):
        methods = self.methods("Assistant", {"refresh_section"})
        methods.update(SPACE_PAGE=3, CLEANUP_TAB=0)
        request = Mock()
        window = Mock(token="A", apps_token="", apps_request=None, pending=request, pending_quiet_status=False, cleanup=SimpleNamespace(busy=False))
        window.book.GetSelection.return_value = 1
        methods["refresh_section"](window)
        window.begin_content_loading.assert_called_once_with(request, "apps")
        window.load_apps.assert_not_called()

    def test_grid_paints_full_rounded_card_and_reserves_title_space_for_menu(self):
        methods = self.methods("FileGrid", {"layout_tiles", "paint"})
        dc = Mock(GetCharHeight=lambda:14)
        rounded = Mock(return_value="background")
        ellipsize = Mock(return_value="example")
        methods["wx"].AutoBufferedPaintDC = lambda _:dc
        methods["wx"].Brush = lambda color:color
        methods["wx"].Control = SimpleNamespace(Ellipsize=ellipsize)
        methods["wx"].ELLIPSIZE_MIDDLE = 1
        methods.update(rounded_bitmap=rounded, draw_text=Mock(), Path=Path, IMAGE_TYPES=(), VIDEO_TYPES=())
        icon = SimpleNamespace(Width=18, Height=18)
        grid = Mock(ClientSize=SimpleNamespace(width=340, height=200), FromDIP=lambda n:n,
                    frame=SimpleNamespace(file_items=[{"name":"example", "dir":False}], file_actions_ready=Mock()),
                    CalcUnscrolledPosition=lambda x,y:(x,y), icons={"doc":icon}, thumbs={}, more=icon, selection=-1)
        methods["layout_tiles"](grid)
        for fill in ("#F5F5F7", "#EFF5FF", "#E1EAFF"):
            grid.item_fill.return_value = fill
            methods["paint"](grid, None)
            rounded.assert_called_with(grid.tile_width, 148, "#FFFFFF", ((0, 0, grid.tile_width, 148, 12, fill),))
            ellipsize.assert_called_with("example", dc, 1, grid.tile_width - 2 * 10 - 28 - 8)
            dc.DrawBitmap.assert_called_with(icon, grid.tile_width - 33, 121, True)
        methods["wx"].TRANSPARENT_PEN = "transparent"
        methods["action_surface"] = Mock(return_value="#E0EBFF")
        grid.hovered_item, grid.hovered_action, grid.pressed = 0, "操作", (-1, "")
        grid.frame.file_actions_ready.return_value = False
        methods["paint"](grid, None)
        dc.DrawRoundedRectangle.assert_not_called()
        grid.frame.file_actions_ready.return_value = True
        methods["paint"](grid, None)
        dc.DrawRoundedRectangle.assert_called_once_with(grid.tile_width - 38, 116, 28, 28, 8)
        dc.SetBrush.assert_called_with("#E0EBFF")

    def test_native_action_list_repaints_hover_and_restores_prior_row(self):
        methods = self.methods("DeskActionList", {"on_hover", "clear_hover"})
        methods["wx"].Colour = lambda value:value
        view = Mock(hovered=-1, available=None)
        view.IsEnabled.return_value = True
        view.GetCount.return_value = 2
        view.GetBackgroundColour.return_value = "#FFFFFF"
        view.clear_hover = methods["clear_hover"].__get__(view)
        view.HitTest.side_effect = (0, 1, -1)
        event = Mock()
        for _ in range(3):
            methods["on_hover"](view, event)
        self.assertEqual([call.args for call in view.SetItemBackgroundColour.call_args_list],
                         [(0, "#EFF5FF"), (0, "#FFFFFF"), (1, "#EFF5FF"), (1, "#FFFFFF")])
        self.assertEqual(view.Refresh.call_count, 4)
        self.assertEqual(view.hovered, -1)

    def test_report_row_actions_require_current_item_and_confirmation(self):
        act = self.methods("CleanupPage", {"row_action"})["row_action"]
        item = dict(id="entry", canClean=True, safe=False, kind="文件", reason="待复核", path="Download/a")
        page = SimpleNamespace(data={"items":[item], "trash":[item]}, confirm=Mock(), run=Mock())
        act(page, "purge", dict(item))
        page.confirm.assert_not_called()
        for action in ("purge", "clean"):
            act(page, action, item)
            self.assertEqual(page.confirm.call_args.args[:2], (action, "entry"))
        page.run.assert_not_called()
        act(page, "restore", item)
        page.run.assert_called_once_with("restore", "entry")

    def test_thumbnail_menu_dispatch_and_refresh_guards(self):
        methods = self.methods("FileInteraction", {"popup_actions", "run"})
        methods.update(FILES_PAGE=2, ACTION_ICON_SIZE=16, MEDIA_TYPES={".png", ".mp4"}, Path=Path,
                       GLYPHS=MagicMock(), icon_bitmap=Mock())
        wx = methods["wx"]
        wx.ID_ANY = -1
        wx.CallAfter = lambda callback: callback()
        frame = Mock(closing=False, pending=None, file_ready=True, file_token="A", token="A")
        frame.file_items = [dict(name="目录", dir=True), dict(name="图片.PNG", dir=False),
                            dict(name="说明.txt", dir=False)]
        frame.book.GetSelection.return_value = 2
        frame.file_context.return_value = ("A", "Download", "internal")
        view = frame.file_list = Mock(frame=frame)
        view.run.side_effect = lambda i, label: methods["run"](view, i, label)
        common = ["复制", "移动", "详情", "删除"]
        cases = [["打开", "下载为 ZIP"] + common, ["预览", "下载"] + common, ["下载"] + common]
        handlers = {"打开":frame.load_files, "预览":frame.preview_file, "下载":frame.download_file,
                    "下载为 ZIP":frame.download_file, "复制":frame.pick_copy_folder,
                    "移动":frame.pick_move_folder, "详情":frame.show_file_details, "删除":frame.delete_file}
        def popup(index, choice):
            # wx.Menu is not a context manager.
            menu = Mock()
            wx.Menu = Mock(return_value=menu)
            menu.Append.side_effect = lambda _, text: Mock(GetId=lambda:cases[index].index(text)+1)
            view.GetPopupMenuSelectionFromUser.return_value = cases[index].index(choice)+1 if choice else -1
            methods["popup_actions"](view, index)
            self.assertEqual([call.args[1] for call in menu.Append.call_args_list], cases[index])
            menu.Destroy.assert_called_once()
        for index, labels in enumerate(cases):
            for label in labels:
                handler = handlers[label]
                handler.reset_mock()
                popup(index, label)
                handler.assert_called_once()
                view.SetSelection.assert_called_with(index)
        view.run.reset_mock()
        popup(0, None)
        view.run.assert_not_called()
        for changed in (False, True):
            frame.pending_quiet_status = True
            frame.pending = pending = Future()
            view.run.reset_mock()
            popup(1, "详情")
            view.run.assert_not_called()
            if changed:
                frame.file_items[1] = dict(frame.file_items[1])
            frame.pending = None
            pending.set_result(None)
            if changed:
                view.run.assert_not_called()
            else:
                view.run.assert_called_once_with(1, "详情")

    def test_double_click_during_quiet_refresh_opens_only_the_current_directory(self):
        methods = self.methods("FileInteraction", {"activate", "run"})
        methods["FILES_PAGE"] = 2
        for current in (True, False):
            frame = Mock(pending=Future(), pending_quiet_status=True, closing=False,
                         file_ready=True, token="headset", file_token="headset" if current else "other")
            frame.book.GetSelection.return_value = 2
            frame.file_context.return_value = ("headset", "", "internal")
            frame.file_items = [{"name": "目录", "dir": True}]
            frame.child_file_path.side_effect = lambda name: name
            frame.file_actions_ready.side_effect = lambda: not frame.pending
            view = frame.file_list = Mock(frame=frame)
            view.target.return_value = (0, "")
            view.run.side_effect = lambda i, label: methods["run"](view, i, label)
            methods["activate"](view, Mock())
            if current:
                frame.load_files.assert_called_once_with("目录")
            else:
                frame.load_files.assert_not_called()

class LocalMediaCleanupTests(unittest.TestCase):
    def setUp(self):
        tree = ast.parse(Path(__file__).with_name("assistant.py").read_text(encoding="utf-8"))
        assistant = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "Assistant")
        methods = [n for n in assistant.body if isinstance(n, ast.FunctionDef)
                   and n.name in ("submit_local_media", "clear_media", "media_is_managed")]
        wx = MagicMock()
        wx.CallAfter.side_effect = lambda callback, future: callback(future)
        self.confirm = wx.MessageDialog.return_value.__enter__.return_value.ShowModal
        self.confirm.return_value = wx.ID_YES
        self.process = Mock()
        scope = dict(wx=wx, fullmatch=fullmatch, json=json, subprocess=self.process,
                     events=SimpleNamespace(execute=lambda category, title, action: action()))
        exec(compile(ast.Module(body=methods, type_ignores=[]), "assistant.py", "exec"), scope)
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.shot = self.root / "截图-20261223-122000-01234567.png"
        self.video = self.root / ("a" * 32 + ".mp4")
        for path in (self.shot, self.video, self.root / "personal.png"):
            path.write_bytes(b"sample")
        self.pending = Future()
        self.owner = SimpleNamespace(media_folder=self.root, closing=False, recording_session=None,
                                     active=None, cleanup=SimpleNamespace(busy=False), pending=self.pending,
                                     local_media_pending=None, media_worker=Mock(), toast=Mock(),
                                     refresh_media_previews=Mock(), submit=Mock(),
                                     media_is_managed=scope["media_is_managed"])
        self.queue = []
        def submit(action, *args):
            future = Future()
            self.queue.append((future, lambda: action(*args)))
            return future
        self.owner.media_worker.submit.side_effect = submit
        self.owner.submit_local_media = scope["submit_local_media"].__get__(self.owner)
        self.clear = scope["clear_media"].__get__(self.owner)

    def advance(self):
        future, run = self.queue.pop(0)
        try:
            result = run()
        except Exception as error:
            future.set_exception(error)
        else:
            future.set_result(result)

    def test_local_cleanup_during_poll_and_double_click(self):
        for kind, path in (("screenshots", self.shot), ("recordings", self.video)):
            self.clear("computer", kind)
            self.clear("computer", kind)
            self.assertEqual(len(self.queue), 1)
            self.advance()
            self.assertIsNotNone(self.owner.local_media_pending)
            self.advance()
            self.assertEqual(json.loads(self.process.run.call_args.kwargs["input"]), [str(path)])
            self.assertIs(self.owner.pending, self.pending)
            self.assertIsNone(self.owner.local_media_pending)
        self.owner.submit.assert_not_called()
        self.assertEqual(self.process.run.call_count, 2)

    def test_cancel_and_changed_selection_are_safe(self):
        self.confirm.return_value = None
        self.clear("computer", "screenshots")
        self.advance()
        self.assertIsNone(self.owner.local_media_pending)
        self.confirm.return_value = self.clear.__globals__["wx"].ID_YES
        self.clear("computer", "screenshots", selected=self.shot)
        self.advance()
        self.shot.write_bytes(b"replacement")
        self.advance()
        self.process.run.assert_not_called()
        self.assertIsNone(self.owner.local_media_pending)

    def test_headset_and_recording_guards(self):
        self.clear("headset", "screenshots")
        self.owner.recording_session = object()
        self.clear("computer", "recordings")
        self.assertFalse(self.queue)
        self.owner.submit.assert_not_called()
        self.confirm.assert_not_called()


class MediaPlaybackTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        source = Path(__file__).with_name('assistant.py')
        tree = ast.parse(source.read_text(encoding='utf-8'))
        assistant = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == 'Assistant')
        functions = [n for n in assistant.body if isinstance(n, ast.FunctionDef)
                     and n.name in ('open_media_at', 'open_media_folder', 'close_file_preview',
                                    'recording_stop_done', 'recording_done', 'toggle_headset_recording',
                                    'start_headset_recording')]
        frame = next(n for n in tree.body if isinstance(n, ast.FunctionDef)
                     and n.name == 'protection_lock_frame')
        scope = {'os': os, 'wx': Mock(), 'events': Mock(), 'desk': Mock(),
                 'uuid4': lambda: SimpleNamespace(hex='a' * 32)}
        exec(compile(ast.Module(body=functions + [frame], type_ignores=[]), str(source), 'exec'), scope)
        cls.methods = scope

    def test_file_management_preview_still_releases_player(self):
        file = Mock(suffix=".mp4")
        file.name = "recording.mp4"
        file.is_file.return_value = True
        owner = SimpleNamespace(media_paths=[file], show_file_preview=Mock())
        self.methods["open_media_at"](owner, 0)
        owner.show_file_preview.assert_called_once_with("recording.mp4", None, file)
        player, dialog = Mock(), Mock()
        dialog.GetChildren.return_value = [player]
        owner.file_preview = (dialog, None)
        self.methods['close_file_preview'](owner)
        player.Stop.assert_called_once()
        dialog.Destroy.assert_called_once()
        self.assertIsNone(owner.file_preview)

    def test_lock_hinge_stays_attached_at_both_endpoints(self):
        for value in (0, 0.3, 1):
            shape, colour = self.methods['protection_lock_frame'](value)
            self.assertIn('M 10 12 L 10.000', shape)
        self.assertEqual(self.methods['protection_lock_frame'](0)[1], '#087BFF')
        self.assertEqual(self.methods['protection_lock_frame'](1)[1], '#595C61')

    def test_capture_section_keeps_three_previews_and_has_no_duplicate_history(self):
        source = Path(__file__).with_name('assistant.py')
        tree = ast.parse(source.read_text(encoding='utf-8'))
        assistant = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == 'Assistant')
        method = next(n for n in assistant.body if isinstance(n, ast.FunctionDef) and n.name == "build_other_page")
        labels = {n.value for n in ast.walk(method) if isinstance(n, ast.Constant) and isinstance(n.value, str)}
        self.assertTrue({"截图、录屏与投屏", "一键截图", "一键录制", "实时画面", "查看本机", "查看头显"} <= labels)
        self.assertIn("暂无截图或录制", labels)
        self.assertTrue({"截图与录制历史", "打开所选文件"}.isdisjoint(labels))
        names = {n.attr for n in ast.walk(assistant) if isinstance(n, ast.Attribute)}
        self.assertIn("recent_media", names)
        self.assertIn("refresh_media_previews", names)
        self.assertIn("media_empty", names)
        self.assertTrue({"refresh_media_history", "media_history", "open_selected"}.isdisjoint(names))
        self.assertIn("range(3)", ast.unparse(method))

    def test_open_folder_uses_existing_media_directory(self):
        folder = Mock()
        owner = SimpleNamespace(media_folder=folder, toast=Mock())
        with patch.object(os, "startfile", create=True) as open_folder:
            self.methods["open_media_folder"](owner, None)
            folder.mkdir.assert_called_once_with(parents=True, exist_ok=True)
            open_folder.assert_called_once_with(folder)
        owner.toast.assert_not_called()

    def test_recording_menu_selects_quality_and_stop_never_reopens_menu(self):
        wx = self.methods["wx"]
        wx.reset_mock()
        menu = wx.Menu.return_value
        button = Mock()
        button.GetSize.return_value.height = 32
        owner = SimpleNamespace(token="headset", recording_session=None, recording_stopping=False,
                                auto_status={"deviceIdentity": {"model": "B3110"}},
                                available_other_target=Mock(return_value=True), recording_button=button,
                                media_worker=Mock(), update_other_controls=Mock(), toast=Mock(),
                                recording_done=Mock(), recording_stop_done=Mock())
        owner.start_headset_recording = self.methods["start_headset_recording"].__get__(owner)
        self.methods["toggle_headset_recording"](owner, None)
        self.assertEqual([c.args[1] for c in menu.Append.call_args_list], ["4K（3840×2160） 30 帧", "2K（2560×1440） 30 帧"])
        owner.media_worker.submit.assert_not_called()
        choose_2k = menu.Bind.call_args_list[1].args[1]
        choose_2k(None)
        self.assertEqual(owner.media_worker.submit.call_args.args[-4:], ("headset", "a" * 32, "start", "2K"))
        menu.Bind.call_args_list[0].args[1](None)
        self.assertEqual(owner.media_worker.submit.call_count, 1)
        self.methods["toggle_headset_recording"](owner, None)
        self.assertEqual(owner.media_worker.submit.call_args.args[-3:], ("headset", "a" * 32, "stop"))
        self.methods["toggle_headset_recording"](owner, None)
        choose_2k(None)
        self.assertEqual(owner.media_worker.submit.call_count, 2)
        wx.Menu.assert_called_once()

    def test_recording_reports_stop_and_save_through_public_notice(self):
        owner = SimpleNamespace(closing=False, recording_session=("headset", "session"),
                                recording_stopping=True, recording_button=Mock(),
                                update_other_controls=Mock(), refresh_media_previews=Mock(), toast=Mock())
        stopped = Future()
        stopped.set_result({"ok": True})
        self.methods["recording_stop_done"](owner, "session", stopped)
        owner.toast.assert_called_once_with("已请求停止录制，正在保存视频…", info=True)
        saved = Future()
        saved.set_result({"ok": True, "path": "saved.mp4"})
        self.methods["recording_done"](owner, "session", saved)
        owner.toast.assert_called_with("录制已保存到电脑。")
        owner.refresh_media_previews.assert_called_once()
        self.assertIsNone(owner.recording_session)

class WirelessDeviceLayoutTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        source = Path(__file__).with_name('assistant.py')
        tree = ast.parse(source.read_text(encoding='utf-8'))
        assistant = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == 'Assistant')
        methods = [n for n in assistant.body if isinstance(n, ast.FunctionDef)
                   and n.name in ('toggle_wireless_details', 'animate_wireless_details', 'animate_help', 'copy_address')]
        clipboard = Mock()
        clipboard.Open.return_value = True
        clipboard.SetData.return_value = True
        cls.clipboard = clipboard
        cls.scope = {'wx': SimpleNamespace(TheClipboard=clipboard, TextDataObject=lambda text: text)}
        exec(compile(ast.Module(body=methods, type_ignores=[]), str(source), 'exec'), cls.scope)

    def test_toggle_expands_details_and_updates_layout(self):
        owner = Mock(wifi_fraction=0, wifi_expanded=False)
        owner.wifi_details.GetSizer().GetMinSize().height = 96
        self.scope['monotonic'] = lambda: now
        toggle, tick = self.scope['toggle_wireless_details'], self.scope['animate_wireless_details']
        now = 0
        toggle(owner, None)
        owner.wifi_more.SetLabel.assert_called_with('收起高级操作')
        now = 0.09
        tick(owner, None)
        owner.wifi_clip.SetMinSize.assert_called_with((1, 48))
        toggle(owner, None)
        now = 0.2
        tick(owner, None)
        owner.wifi_clip.Show.assert_called_with(False)
        owner.wifi_more.SetLabel.assert_called_with('更多操作')
        owner.wifi_timer.Stop.assert_called_once()
        self.assertEqual(owner.device_scroller.Layout.call_count, 2)
        owner.device_scroller.scroll_metrics.return_value = (0, 30, 62)
        toggle(owner, None)
        now = 0.5
        tick(owner, None)
        owner.wifi_clip.SetMinSize.assert_called_with((1, 96))
        owner.device_scroller.Scroll.assert_called_once_with(0, 62)

    def test_help_animation_keeps_intermediate_frames_after_event_loop_stalls(self):
        control = Mock()
        for start, end in ((0, 48), (48, 0)):
            owner = Mock(help_motion={"usb": (control, start, end, 0, 0)})
            sizes = []
            for now in range(1, 5):
                self.scope["monotonic"] = lambda: now
                self.scope["animate_help"](owner, None)
                sizes.append(control.SetMinSize.call_args.args[0][1])
            self.assertEqual(sizes, [8, 24, 40, 48] if end else [40, 24, 8, 0])
            owner.help_timer.Stop.assert_called_once()
            owner.render_device_flow.assert_called_once()

    def test_copy_uses_current_address_and_rejects_missing(self):
        self.clipboard.reset_mock()
        owner = SimpleNamespace(auto_status={'endpoint': '192.0.2.1:5555'}, toast=Mock())
        self.scope['copy_address'](owner, None)
        self.clipboard.SetData.assert_called_once_with('192.0.2.1:5555')
        self.clipboard.reset_mock()
        owner.auto_status = {}
        self.scope['copy_address'](owner, None)
        self.clipboard.Open.assert_not_called()
        owner.toast.assert_called_with('无线地址尚未获取。', True)

    def test_main_row_and_expanded_controls_have_expected_parents(self):
        source = Path(__file__).with_name('assistant.py').read_text(encoding='utf-8')
        titles = ('usb', 'pair', 'wireless',
                  'connect', 'auto')
        for title in titles:
            self.assertIn(f'device_connection_row(panel, body, "{title}"', source)
        self.assertEqual(source.count("device_flow.hint("), 5)
        self.assertIn("class DeviceInstruction(wx.Panel):", source)
        self.assertIn("body.Add(hint, 0, wx.EXPAND | wx.LEFT, self.FromDIP(32))", source)
        section = source.split(
            'row = self.device_connection_row(panel, body, "connect"', 1
        )[1].split('row = self.device_connection_row(panel, body, "auto"', 1)[0]
        self.assertLess(section.index('self.wifi_status ='), section.index('self.primary ='))
        self.assertLess(section.index('self.primary ='), section.index('self.cancel_wifi ='))
        self.assertLess(section.index('self.cancel_wifi ='), section.index('self.wifi_connect_hint ='))
        self.assertLess(source.index('self.auto_hint ='), source.index('self.wifi_more ='))
        self.assertLess(section.index('self.wifi_connect_hint ='), section.index('self.wifi_clip ='))
        self.assertNotIn('self.headset_wifi_hint', section)
        self.assertIn('self.off = DeskButton(details, "关闭头显无线调试"', section)
        self.assertIn('self.primary.Disable()', section)
        self.assertNotIn('self.enable', section)
        self.assertNotIn('DeskButton(panel, "开启无线调试"', source)
        self.assertNotIn("divider(details)", section)
        self.assertEqual(section.count("details_layout.Add(row, 0, wx.EXPAND | wx.TOP, dip(12))"), 2)
        self.assertIn('self.wifi_address = DeskLabel(details,', section)
        self.assertIn('self.copy = DeskButton(details,', section)
        self.assertIn('self.address_source = DeskLabel(details,', section)
        self.assertNotIn('DeskButton(details, "解除配对"', section)
        self.assertIn('self.direct_forget = DeskButton(panel, "解除配对"', source)
        self.assertIn('self.off = DeskButton(details, "关闭头显无线调试"', section)
        self.assertIn('self.assistant_status = DeviceStatusLabel(details,', section)
        self.assertIn('self.build_test_awake(details, details_layout, icons["awake"])', section)
        auto_section = source.split(
            'row = self.device_connection_row(panel, body, "auto"', 1
        )[1].split('self.render_device_flow()', 1)[0]
        self.assertIn('self.auto_label = DeviceStatusLabel(', auto_section)
        self.assertIn('self.auto_stop = DeskButton(panel,', auto_section)
        self.assertIn('self.auto_button = DeskButton(panel,', auto_section)
        self.assertIn('self.auto_hint = self.device_hint', auto_section)
        self.assertNotIn('DeskLabel(details, label="无线调试")', section)
