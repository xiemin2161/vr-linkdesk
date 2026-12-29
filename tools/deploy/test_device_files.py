import contextlib
import io
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault("FORGE_ROOT", os.getcwd())
import desk
import device_files


@unittest.skipIf(os.name == "nt", "共享存储模拟依赖本机 POSIX shell")
class SharedStorageTests(unittest.TestCase):
    def setUp(self):
        work = Path(os.environ.get("LINKDESK_TEST_WORK", Path.cwd() / ".codex" / "work" / "test-device-files"))
        work.mkdir(parents=True, exist_ok=True)
        temporary = tempfile.TemporaryDirectory(dir=work)
        self.addCleanup(temporary.cleanup)
        self.local = Path(temporary.name).resolve()
        self.device = self.local / "sdcard"
        self.device.mkdir()

    def adb(self, shell, no_tty, command, *, verify, timeout, source=None, destination=None):
        self.assertEqual((shell, no_tty, verify), ("shell", "-T", True))
        args = shlex.split(command)
        args[2] = args[2].replace("/sdcard", shlex.quote(str(self.device)))
        if len(args) > 8 and args[8] == "/sdcard":
            args[8] = str(self.device)
        if sys.platform == "darwin":
            args[2] = args[2].replace("stat -c %s:%Y", "stat -f %z:%m").replace("stat -c %s", "stat -f %z").replace("mv -nT", "mv -n")
        output = subprocess.run(args, env=dict(os.environ, COPYFILE_DISABLE="1"), stdin=source if source is not None else subprocess.DEVNULL,
                                stdout=destination or subprocess.PIPE,
                                stderr=subprocess.PIPE, check=False, timeout=timeout)
        if output.returncode:
            raise RuntimeError(device_files.remote_error(output.stderr.decode()) or "模拟设备操作失败")
        return output.stdout.decode() if destination is None else ""

    def run_files(self, action, path, local=""):
        return device_files.run(self.adb, action, path, local)

    def test_protection_tree_names_and_types_only(self):
        (self.device / "相册").mkdir()
        (self.device / "相册" / "图片.jpg").write_bytes(b"abc")
        (self.device / "shortcut").symlink_to(self.device / "相册")
        self.assertEqual(self.run_files("tree", "")["items"], [{"name":"相册", "dir":True}])
        self.assertEqual(self.run_files("tree", "相册")["items"], [{"name":"图片.jpg", "dir":False}])
        self.assertEqual(self.run_files("list", "相册")["items"][0]["size"], 3)
        with self.assertRaises(RuntimeError):
            self.run_files("tree", "shortcut")

    def test_batch_sizes_preserve_unusual_names_and_batch_boundaries(self):
        expected = {f"{i:03d} 中文\n* ?": i for i in range(135)}
        expected[".hidden"] = 91
        for name, size in expected.items():
            (self.device / name).write_bytes(b"x" * size)
        (self.device / "folder").mkdir()
        (self.device / "ignored").symlink_to(self.device / ".hidden")
        rows = self.run_files("list", "")["items"]
        self.assertEqual(rows[0], dict(name="folder", dir=True, size=0))
        self.assertEqual({r["name"]:r["size"] for r in rows[1:]}, expected)

    def test_binary_transfer_listing_and_deletion(self):
        name = "中文 'a\"; $() *\t\n文件.bin"
        directory = "共享 空间"
        binary = bytes(range(256)) * 257
        source = self.local / "来 源.bin"
        source.write_bytes(binary)
        self.assertEqual(self.run_files("list", ""), {"items": []})
        self.assertEqual(self.run_files("mkdir", directory), {})
        self.assertEqual(self.run_files("upload", directory + "/" + name, source), {})
        self.assertEqual(self.run_files("list", directory), {
            "items": [{"name": name, "dir": False, "size": len(binary), "mtime":str(int((self.device / directory / name).stat().st_mtime))}],
        })
        self.assertEqual(self.run_files("list", ""), {
            "items": [{"name": directory, "dir": True, "size": 0}],
        })
        destination = self.local / "下 载.bin"
        self.assertEqual(self.run_files("download", directory + "/" + name, destination), {})
        self.assertEqual(destination.read_bytes(), binary)
        with self.assertRaisesRegex(RuntimeError, "空文件夹"):
            self.run_files("delete", directory)
        self.assertEqual(self.run_files("delete", directory + "/" + name), {})
        self.assertEqual(self.run_files("delete", directory), {})

    def test_move_across_directories_and_back_to_root(self):
        name = "带空格 ' &.jpg"
        (self.device/name).write_bytes(b"image")
        self.run_files("mkdir", "相册")
        self.run_files("mkdir", "归档")
        self.run_files("move", name, "相册")
        self.assertFalse((self.device/name).exists())
        self.run_files("move", "相册", "归档")
        self.run_files("move", "归档/相册/" + name, "")
        self.assertEqual((self.device/name).read_bytes(), b"image")
        self.assertEqual(self.run_files("list", "归档/相册"), {"items":[]})

    def test_move_rejects_conflicts_and_escape(self):
        self.run_files("mkdir", "a")
        self.run_files("mkdir", "a/b")
        (self.device/"x").write_text("src")
        (self.device/"a/x").write_text("dst")
        (self.device/"link").symlink_to(self.local, target_is_directory=True)
        for src, dst in [("a","a"), ("a","a/b"), ("x","a"), ("x","../"), ("x","link"),
                         ("x",""), ("link","a"), ("a/b","a")]:
            with self.subTest(src=src, dst=dst), self.assertRaises(RuntimeError):
                self.run_files("move", src, dst)
        self.assertEqual((self.device/"x").read_text(), "src")
        self.assertEqual((self.device/"a/x").read_text(), "dst")

    def test_batch_mixed(self):
        import zipfile
        folder = self.device / "目录"
        folder.mkdir()
        (folder / "内容.txt").write_bytes(b"inside")
        single = self.device / "a ' ;.txt"
        single.write_bytes(b"outside")
        rows = [{"path": single.name, "dir":False}, {"path":folder.name, "dir":True}]
        data = json.dumps(rows)
        self.assertEqual(self.run_files("batch-download", data, self.local), {"succeeded":2, "failed":0})
        self.assertEqual((self.local / single.name).read_bytes(), b"outside")
        with zipfile.ZipFile(self.local / "目录.zip") as z:
            self.assertEqual(z.read("目录/内容.txt"), b"inside")
        self.assertEqual(self.run_files("batch-download", data, self.local)["failed"], 2)
        for bad in ("", ".", "..", "/root", "other/b", single.name):
            with self.assertRaises(RuntimeError):
                self.run_files("batch-delete", json.dumps([rows[0], {"path":bad,"dir":True}]))
            self.assertTrue(single.exists())
        self.assertEqual(self.run_files("batch-delete", data), {"succeeded":2,"failed":0})
        self.assertEqual(list(self.device.iterdir()), [])

    def test_batch_partial_link_and_type_change(self):
        (self.device / "real").mkdir()
        (self.device / "link").symlink_to(self.local)
        (self.device / "file").touch()
        rows = [{"path":n, "dir":n=="link"} for n in ("real","link","file")]
        self.assertEqual(self.run_files("batch-delete", json.dumps(rows)), {"succeeded":1,"failed":2})
        self.assertTrue((self.device / "real").is_dir())
        self.assertTrue((self.device / "link").is_symlink())

    def test_thumbnail_batch(self):
        adb = Mock(return_value="warning\n0:YWJj\n2:ignored")
        with patch.object(desk, "bind", return_value=("key","pico",adb)):
            result = desk.thumbs("key", "相册", "图 1.png","视频.mp4")
            self.assertEqual(result, {"images":{"图 1.png":"YWJj"}})
            self.assertEqual(adb.call_count, 2)
            self.assertIn("rm -f ", adb.call_args.args[1])
            self.assertTrue(adb.call_args.kwargs["verify"])
            for names in [[], ["../outside"], ["a/b"], ["a.jpg"]*13]:
                with self.assertRaises(RuntimeError):
                    desk.thumbs("key", "", *names)

    def test_no_overwrite_on_either_side(self):
        source = self.local / "existing"
        source.write_bytes(b"host content")
        remote = self.device / "existing"
        remote.write_bytes(b"headset content")
        for action in ("upload", "download", "mkdir"):
            with self.subTest(action=action), self.assertRaisesRegex(RuntimeError, "同名"):
                self.run_files(action, remote.name, source)
        self.assertEqual(remote.read_bytes(), b"headset content")
        self.assertEqual(source.read_bytes(), b"host content")

    def test_invalid_paths_and_symbolic_links(self):
        outside = self.local / "outside"
        outside.mkdir()
        (outside / "safe").write_text("outside data")
        (self.device / "escape").symlink_to(outside, target_is_directory=True)
        (self.device / "inside").symlink_to(outside / "safe")
        for path in ("../outside", "/outside", "a//b", "a/../b", "a/.", "a/", "x\0"):
            with self.subTest(path=path), self.assertRaisesRegex(RuntimeError, "路径无效"):
                self.run_files("list", path)
        with self.assertRaisesRegex(RuntimeError, "请选择共享"):
            self.run_files("delete", "")
        for action, path in (("list", "escape"), ("delete", "escape/safe"), ("delete", "inside")):
            with self.subTest(action=action), self.assertRaisesRegex(RuntimeError, "符号链接"):
                self.run_files(action, path)
        self.assertEqual(self.run_files("list", ""), {"items": []})
        self.assertEqual((outside / "safe").read_text(), "outside data")

    def test_directory_upload_copy_and_zip(self):
        import zipfile
        source = self.local / "测试 目录"
        (source / "子目录" / "空目录").mkdir(parents=True)
        (source / "子目录" / "文字.txt").write_bytes(b"hello")
        self.run_files("upload", source.name, source)
        self.run_files("mkdir", "目标")
        self.run_files("copy", source.name, "目标")
        self.assertTrue((self.device / source.name).is_dir())
        for target in ("目标", source.name, source.name + "/子目录"):
            with self.assertRaises(RuntimeError):
                self.run_files("copy", source.name, target)
        output = self.local / "文件夹.zip"
        self.run_files("archive", "目标/" + source.name, output)
        with zipfile.ZipFile(output) as archive:
            self.assertEqual(archive.read("测试 目录/子目录/文字.txt"), b"hello")
            self.assertIn("测试 目录/子目录/空目录/", archive.namelist())
        with self.assertRaises(RuntimeError):
            self.run_files("archive", source.name, output)

    def test_link_not_followed_in_directory(self):
        source = self.device / "test"
        source.mkdir()
        (source / "link").symlink_to(self.local)
        with self.assertRaises(RuntimeError):
            self.run_files("upload", "另一份", source)
        with self.assertRaises(RuntimeError):
            self.run_files("archive", "test", self.local / "bad.zip")
        self.assertFalse((self.local / "bad.zip").exists())

    def test_interrupted_upload_removes_staging_file(self):
        command = shlex.join(("sh", "-c", device_files.SCRIPT, "linkdesk-files", "upload", "file", "5"))
        with self.assertRaisesRegex(RuntimeError, "上传未完成.*接收.*字节数"):
            self.adb("shell", "-T", command, verify=True, timeout=10)
        self.assertEqual(list(self.device.iterdir()), [])

    def test_upload_identifies_staging_and_commit_failure(self):
        source = self.local / "main.1.example.obb"
        source.write_bytes(b"sample")
        for function, expected in (
                ("mktemp() { return 1; }", "创建临时文件"),
                ("mv() { return 1; }", "写入目标文件")):
            with self.subTest(function=function), source.open("rb") as stream:
                script = function + "\n" + device_files.SCRIPT
                command = shlex.join(("sh", "-c", script, "linkdesk-files", "upload", source.name, "6"))
                with self.assertRaisesRegex(RuntimeError, expected):
                    self.adb("shell", "-T", command, verify=True, timeout=10, source=stream)
                self.assertEqual(list(self.device.iterdir()), [])

    def test_folder_upload_reports_failed_child_without_overwriting(self):
        source = self.local / "example.package"
        source.mkdir()
        (source / "main.1.example.package.obb").write_bytes(b"sample")
        (self.device / "Android" / "obb").mkdir(parents=True)

        def failing_adb(*args, **kwargs):
            if kwargs.get("source") is not None:
                # Simulate a shell transfer with an unexpectedly empty input stream.
                kwargs["source"] = None
            return self.adb(*args, **kwargs)

        target = "Android/obb/example.package"
        with self.assertRaisesRegex(RuntimeError, "上传中断.*main\\.1\\.example\\.package\\.obb.*字节数"):
            device_files.run(failing_adb, "upload", target, source)
        self.assertEqual(list((self.device / target).iterdir()), [])

    def sync_adb(self, *args, **kwargs):
        if args[:2] == ("push", "-Z"):
            self.assertTrue(kwargs["verify"])
            remote = self.device / args[3].removeprefix("/sdcard/")
            self.assertTrue(remote.parent.name.startswith(".linkdesk-"))
            self.assertEqual(remote.name, "payload")
            shutil.copyfile(args[2], remote)
            return ""
        if kwargs.get("source") is not None:
            # Windows adb shell -T reads inherited file stdin in text mode,
            # treating 0x1A as EOF. Reproduce the demonstrated Windows failure.
            with tempfile.TemporaryFile() as truncated:
                truncated.write(kwargs["source"].read().split(b"\x1a", 1)[0])
                truncated.seek(0)
                return self.adb(*args, **dict(kwargs, source=truncated))
        return self.adb(*args, **kwargs)

    def test_windows_folder_upload_binary_obb_uses_sync(self):
        target = "Android/obb/example.package"
        (self.device / "Android" / "obb").mkdir(parents=True)
        source = self.local / "example.package"
        source.mkdir()
        binary = bytes(range(256)) * 8192
        obb = "main.1.example.package.obb"
        (source / obb).write_bytes(binary)
        with patch.object(device_files, "WINDOWS", False), self.assertRaisesRegex(RuntimeError, "字节数"):
            device_files.run(self.sync_adb, "upload", target, source)
        self.assertEqual(list((self.device / target).iterdir()), [])

        target += "-retry"
        with patch.object(device_files, "WINDOWS", True):
            self.assertEqual(device_files.run(self.sync_adb, "upload", target, source), {})
        self.assertEqual((self.device / target / obb).read_bytes(), binary)
        self.assertEqual(list((self.device / target).iterdir()), [self.device / target / obb])

    def test_windows_sync_staging_verifies_integrity_and_never_overwrites(self):
        source = self.local / "main.1.example.package.obb"
        source.write_bytes(b"expected")
        destination = self.device / source.name

        for failure, expected in (("short", "字节数"), ("corrupt", "内容校验失败"),
                                  ("conflict", "同名"), ("transport", "同步传输失败"),
                                  ("replace-source", "本地文件已变化")):
            def failing_adb(*args, **kwargs):
                if args[:2] == ("push", "-Z"):
                    if failure == "transport":
                        raise RuntimeError(str(source) + " network failed")
                    result = self.sync_adb(*args, **kwargs)
                    staged = self.device / args[3].removeprefix("/sdcard/")
                    if failure == "short":
                        staged.write_bytes(b"short")
                    elif failure == "corrupt":
                        staged.write_bytes(b"corrupt!")
                    elif failure == "conflict":
                        destination.write_bytes(b"original")
                    elif failure == "replace-source":
                        replacement = source.with_suffix(".new")
                        replacement.write_bytes(b"changed!")
                        replacement.replace(source)
                    return result
                return self.adb(*args, **kwargs)

            with self.subTest(failure=failure), patch.object(device_files, "WINDOWS", True):
                with self.assertRaisesRegex(RuntimeError, expected) as caught:
                    device_files.run(failing_adb, "upload", source.name, source)
                self.assertNotIn(str(source), str(caught.exception))
                if failure == "conflict":
                    self.assertEqual(destination.read_bytes(), b"original")
                    destination.unlink()
                self.assertEqual(list(self.device.iterdir()), [])

    def test_windows_sync_does_not_enter_link_parent_or_existing_target(self):
        source = self.local / "file"
        source.write_bytes(b"content")
        (self.device / "link").symlink_to(self.local, target_is_directory=True)
        destination = self.device / "existing"
        destination.write_bytes(b"original")
        with patch.object(device_files, "WINDOWS", True):
            for target, error in (("link/file", "符号链接"), ("existing", "同名")):
                with self.subTest(target=target), self.assertRaisesRegex(RuntimeError, error):
                    device_files.run(self.sync_adb, "upload", target, source)
        self.assertEqual(destination.read_bytes(), b"original")
        self.assertEqual(source.read_bytes(), b"content")

    def test_failed_download_does_not_create_destination(self):
        destination = self.local / "missing"
        with self.assertRaisesRegex(RuntimeError, "无法读取"):
            self.run_files("download", "missing", destination)
        self.assertFalse(destination.exists())


class FilesEntryTests(unittest.TestCase):
    def test_output_is_one_json_document_and_token_is_bound(self):
        adb = Mock(return_value="f\0文件.bin\0" "123\0")
        output = io.StringIO()
        with patch.object(desk, "bind", return_value=("token", "pico", adb)) as bind, \
             contextlib.redirect_stdout(output):
            desk.main("files", "token", "list", "")
        bind.assert_called_once_with("token")
        self.assertTrue(adb.call_args.kwargs["verify"])
        self.assertEqual(json.loads(output.getvalue()), {"items": [
            {"name": "文件.bin", "dir": False, "size": 123},
        ]})

    def test_transfer_rechecks_device_before_running_adb(self):
        with patch.object(desk.w, "run", return_value=("original", "Pico", 123, "target")), \
             patch.object(desk.w, "identity", return_value=("other", "Pico")), \
             patch.object(desk.subprocess, "Popen") as child:
            with self.assertRaisesRegex(RuntimeError, "头显已切换"):
                desk.files("original", "delete", "file")
        child.assert_not_called()


if __name__ == "__main__":
    unittest.main()
