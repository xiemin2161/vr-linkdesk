from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from urllib.request import Request

import updater


class Response(BytesIO):
    status = 200


def release(tag="v0.23.0", content=b"installer"):
    name = f"VR-LinkDesk-Windows-x64-{tag[1:]}-Setup.exe"
    asset = {"name": name, "size": len(content), "digest": f"sha256:{sha256(content).hexdigest()}",
             "state": "uploaded", "browser_download_url": f"{updater.HOME_PAGE}/releases/download/{tag}/{name}"}
    return {"tag_name": tag, "draft": False, "prerelease": False, "assets": [asset]}


class UpdateTests(unittest.TestCase):
    def test_only_newer_formal_release(self):
        update = updater.select_update(release("v0.23.10"), "0.23.9")
        self.assertEqual(update.version, "0.23.10")
        self.assertEqual(update.name, "VR-LinkDesk-Windows-x64-0.23.10-Setup.exe")
        for payload in (release(), dict(release("v1.0.0"), draft=True), dict(release("v1.0.0"), prerelease=True)):
            self.assertIsNone(updater.select_update(payload, "0.23.0"))
        self.assertIsNone(updater.select_update(release(), "0.23.1"))
        for tag in ("0.23.0", "V0.23.0", "v0.23", "v0.23.1.0", "v0.23.0-rc.1", "v０.23.0", "v01.2.3"):
            with self.subTest(tag=tag), self.assertRaises(updater.UpdateError):
                updater.select_update(release(tag), "0.22.0")

    def test_delta_is_exact_for_both_versions_and_never_downgrades_invalid_metadata(self):
        payload = release("v0.102.0")
        name = "VR-LinkDesk-Windows-x64-from-0.101.3-to-0.102.0-Delta.exe"
        delta = dict(payload["assets"][0], name=name,
                     browser_download_url=f"{updater.HOME_PAGE}/releases/download/v0.102.0/{name}")
        payload["assets"].append(delta)
        selected = updater.select_update(payload, "0.101.3")
        self.assertTrue(selected.incremental)
        self.assertEqual(selected.name, name)
        self.assertFalse(updater.select_update(payload, "0.101.2").incremental)
        for field in ("size", "digest", "browser_download_url", "state"):
            with self.subTest(field=field), self.assertRaises(updater.UpdateError):
                updater.select_update(dict(payload, assets=[*payload["assets"][:1], dict(delta, **{field: None})]),
                                      "0.101.3")
        payload["assets"].append(delta)
        with self.assertRaises(updater.UpdateError):
            updater.select_update(payload, "0.101.3")

    def test_release_notes_newer_current_and_missing(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "CURRENT_RELEASE.txt"
            path.write_text("- 功能：当前版本的变化。", encoding="utf-8")
            update = updater.select_update(dict(release("v0.24.0"), body="- 新版内容\n- 第二行"), "0.23.0")
            self.assertEqual(updater.release_sections("0.23.0", update, path),
                             [("v0.24.0（待更新）", "• 新版内容\n• 第二行"),
                              ("v0.23.0（当前版本）", "• 功能：当前版本的变化。")])
            self.assertEqual(updater.release_sections("0.24.0", update, path),
                             [("v0.24.0（当前版本）", "• 功能：当前版本的变化。")])
            path.unlink()
            empty = updater.select_update(dict(release("v0.24.0"), body=None), "0.23.0")
            self.assertEqual(updater.release_sections("0.23.0", empty, path),
                             [("v0.24.0（待更新）", "暂无更新日志"), ("v0.23.0（当前版本）", "暂无更新日志")])

    def test_release_items_exclude_download_sections_and_footer(self):
        body = """## VR LinkDesk 0.83.12
### 更新下载与安装
- 复用 SHA-256 匹配的**完整安装包**。
- 阅读 [更新说明](https://example.com)。
旧版请手动下载安装。
请用 SHA256SUMS.txt 核对附件。签名说明。
### 下载
- 不显示安装包链接
### 校验信息
- 不显示哈希
"""
        self.assertEqual(updater.extract_release_items(body),
                         "• 复用 SHA-256 匹配的完整安装包。\n• 阅读 更新说明。")
        self.assertEqual(updater.extract_release_items(""), "")

    def test_plain_numbered_and_continued_release_notes(self):
        body = """### 新功能
新增设备管理功能。
1. 支持导入应用
   继续说明导入后如何处理。
2. 改进更新下载体验，包含 SHA-256 校验。
### 下载地址
1. 安装包链接
### 修复
修复连接中断问题。
"""
        self.assertEqual(updater.extract_release_items(body),
                         "新增设备管理功能。\n• 支持导入应用\n继续说明导入后如何处理。\n"
                         "• 改进更新下载体验，包含 SHA-256 校验。\n修复连接中断问题。")

    def test_requires_unique_exact_asset_with_trusted_metadata(self):
        for field, value in (("digest", None), ("digest", "sha256:" + "g" * 64),
                             ("size", 0), ("size", updater.MAX_INSTALLER + 1), ("size", True),
                             ("name", "unofficial.exe"), ("state", "new"),
                             ("browser_download_url", "https://github.com/other/repo/releases/download/fake.exe")):
            with self.subTest(field=field, value=value), self.assertRaises(updater.UpdateError):
                payload = release()
                payload["assets"][0][field] = value
                updater.select_update(payload, "0.22.0")
        payload = release()
        payload["assets"] *= 2
        with self.assertRaises(updater.UpdateError):
            updater.select_update(payload, "0.22.0")

    def test_check_uses_fixed_latest_api_and_bounds_response(self):
        with patch.object(updater, "build_opener") as opener:
            opener.return_value.open.return_value = Response(json.dumps(release()).encode())
            self.assertEqual(updater.check_latest("0.22.0").version, "0.23.0")
            request = opener.return_value.open.call_args.args[0]
            self.assertEqual(request.full_url, updater.LATEST_RELEASE)
            self.assertFalse(opener.call_args.args[0].hosts)
            opener.return_value.open.return_value = Response(b" " * (updater.MAX_METADATA + 1))
            with self.assertRaises(updater.UpdateError):
                updater.check_latest("0.22.0")

    def test_redirect_policy(self):
        origin = Request(f"{updater.HOME_PAGE}/releases/download/v1.0.0/file.exe")
        handler = updater.TrustedRedirect(updater.ASSET_HOSTS)
        for host in updater.ASSET_HOSTS:
            target = f"https://{host}/file.exe?signature=token"
            redirected = handler.redirect_request(origin, None, 302, "Found", {}, target)
            self.assertEqual(redirected.full_url, target)
        for target in ("http://release-assets.githubusercontent.com/file.exe", "https://evil.example/file.exe",
                       "https://release-assets.githubusercontent.com.evil.example/x",
                       "https://evil.example@release-assets.githubusercontent.com/x",
                       "https://release-assets.githubusercontent.com:444/x", "https://github.com/other/repo/x"):
            with self.subTest(target=target), self.assertRaises(updater.UpdateError):
                handler.redirect_request(origin, None, 302, "Found", {}, target)

    def test_download_requires_size_and_digest_and_cleans_failures(self):
        update = updater.select_update(release(), "0.22.0")
        with TemporaryDirectory() as parent, patch.object(updater, "build_opener") as opener:
            from tempfile import mkdtemp
            with patch.object(updater, "update_cache", return_value=Path(parent)):
                for content in (b"tamper!!!", b"short", b"installer+"):
                    with self.subTest(content=content), self.assertRaises(updater.UpdateError):
                        opener.return_value.open.return_value = Response(content)
                        updater.download(update)
                    self.assertFalse(list(Path(parent).rglob("*.exe")))
                opener.return_value.open.return_value = Response(b"installer")
                installer = updater.download(update)
                self.assertEqual(installer.name, update.name)
                self.assertEqual(installer.read_bytes(), b"installer")
                updater.discard(installer)
                self.assertEqual(list(Path(parent).iterdir()), [])

    def test_download_reports_written_bytes_before_verification(self):
        content = b"D" * (128 * 1024 + 31)
        update = updater.select_update(release(content=content), "0.22.0")
        progress = Mock()
        with TemporaryDirectory() as parent, patch.object(updater, "build_opener") as opener:
            from tempfile import mkdtemp
            opener.return_value.open.return_value = Response(content)
            with patch.object(updater, "update_cache", return_value=Path(parent)):
                installer = updater.download(update, progress=progress)
            self.assertEqual([call.args for call in progress.call_args_list],
                             [(0, len(content)), (128 * 1024, len(content)),
                              (len(content), len(content)), (0, None)])
            self.assertEqual(installer.read_bytes(), content)
            updater.discard(installer)

    def test_resume_after_interruption(self):
        update = updater.select_update(release(), "0.22.0")
        with TemporaryDirectory() as parent, patch.object(updater, "update_cache", return_value=Path(parent)), patch.object(updater, "build_opener") as opener:
            fetch = opener.return_value.open
            fetch.return_value = Response(b"inst")
            with self.assertRaises(updater.UpdateError):
                updater.download(update)
            part = Response(b"aller")
            part.status = 206
            part.headers = {"Content-Range":"bytes 3-8/9"}
            fetch.return_value = part
            with self.assertRaises(updater.UpdateError):
                updater.download(update)
            part = Response(b"aller")
            part.status = 206
            part.headers = {"Content-Range":"bytes 4-8/9"}
            fetch.return_value = part
            installer = updater.download(update)
            self.assertEqual(fetch.call_args.args[0].get_header("Range"), "bytes=4-")
            self.assertEqual(installer.read_bytes(), b"installer")

    def test_verified_legacy_installer_reused_after_process_restart_without_network(self):
        update = updater.select_update(release(), "0.22.0")
        with TemporaryDirectory() as parent:
            folder = Path(parent) / "VR-LinkDesk-Update-legacy"
            folder.mkdir()
            (folder / update.name).write_bytes(b"installer")
            script = """import pathlib, sys, updater
u = updater.Update(sys.argv[2], sys.argv[3], sys.argv[4], int(sys.argv[5]), sys.argv[6])
updater.update_cache = lambda: pathlib.Path(sys.argv[1])
def no_network(*args, **kwargs): raise AssertionError('unexpected package request')
updater.build_opener = no_network
print(updater.download(u))
"""
            result = subprocess.run([sys.executable, "-c", script, parent, update.version, update.name,
                                     update.url, str(update.size), update.digest], capture_output=True, text=True,
                                    cwd=Path(updater.__file__).parent, check=True)
            self.assertEqual(Path(result.stdout.strip()), folder / update.name)

    def test_resume_and_corruption_recovery_in_fresh_process(self):
        update = updater.select_update(release(), "0.22.0")
        script = """import io, json, pathlib, sys, updater
u = updater.Update(sys.argv[2], sys.argv[3], sys.argv[4], int(sys.argv[5]), sys.argv[6])
updater.update_cache = lambda: pathlib.Path(sys.argv[1])
seen = []
class Reply(io.BytesIO): pass
class Opener:
    def open(self, request, timeout):
        position = request.get_header('Range')
        seen.append(position)
        response = Reply(b'aller' if position else b'installer')
        response.status = 206 if position else 200
        response.headers = {'Content-Range': 'bytes 4-8/9'} if position else {}
        return response
updater.build_opener = lambda *args: Opener()
path = updater.download(u)
print(json.dumps({'range': seen, 'data': path.read_text()}))
"""
        for partial, expected in ((b"inst", "bytes=4-"), (b"tampered!", None)):
            with self.subTest(partial=partial), TemporaryDirectory() as parent:
                (Path(parent) / (update.digest + ".part")).write_bytes(partial)
                result = subprocess.run([sys.executable, "-c", script, parent, update.version, update.name,
                                         update.url, str(update.size), update.digest], capture_output=True, text=True,
                                        cwd=Path(updater.__file__).parent, check=True)
                self.assertEqual(json.loads(result.stdout), {"range": [expected], "data": "installer"})

    def test_damaged_or_wrong_version_installer_is_not_reused(self):
        update = updater.select_update(release(), "0.22.0")
        with TemporaryDirectory() as parent, patch.object(updater, "update_cache", return_value=Path(parent)), \
             patch.object(updater, "build_opener") as opener:
            folder = Path(parent) / "VR-LinkDesk-Update-legacy"
            folder.mkdir()
            (folder / update.name).write_bytes(b"tampered!")
            (folder / "VR-LinkDesk-Windows-x64-9.9.9-Setup.exe").write_bytes(b"installer")
            opener.return_value.open.return_value = Response(b"installer")
            selected = updater.download(update)
            opener.return_value.open.assert_called_once()
            self.assertNotEqual(selected.parent, folder)
            self.assertEqual(selected.read_bytes(), b"installer")

    def test_complete_valid_partial_is_reused_without_network(self):
        update = updater.select_update(release(), "0.22.0")
        with TemporaryDirectory() as parent, patch.object(updater, "update_cache", return_value=Path(parent)), \
             patch.object(updater, "build_opener") as opener:
            (Path(parent) / (update.digest + ".part")).write_bytes(b"installer")
            installer = updater.download(update)
            opener.assert_not_called()
            self.assertEqual(installer.read_bytes(), b"installer")

    def test_linked_legacy_directory_is_not_reused(self):
        update = updater.select_update(release(), "0.22.0")
        with TemporaryDirectory() as parent, TemporaryDirectory() as outside, \
             patch.object(updater, "update_cache", return_value=Path(parent)), patch.object(updater, "build_opener") as opener:
            (Path(outside) / update.name).write_bytes(b"installer")
            (Path(parent) / "VR-LinkDesk-Update-link").symlink_to(outside, target_is_directory=True)
            opener.return_value.open.return_value = Response(b"installer")
            installer = updater.download(update)
            opener.return_value.open.assert_called_once()
            self.assertNotEqual(installer.parent.name, "VR-LinkDesk-Update-link")

    def test_corrupt_completed_partial_redownloads_from_start(self):
        update = updater.select_update(release(), "0.22.0")
        with TemporaryDirectory() as parent, patch.object(updater, "update_cache", return_value=Path(parent)), \
             patch.object(updater, "build_opener") as opener:
            (Path(parent) / (update.digest + ".part")).write_bytes(b"tampered!")
            opener.return_value.open.return_value = Response(b"installer")
            installer = updater.download(update)
            self.assertIsNone(opener.return_value.open.call_args.args[0].get_header("Range"))
            self.assertEqual(installer.read_bytes(), b"installer")

    def test_launch_rechecks_cached_installer_before_running(self):
        update = updater.select_update(release(), "0.22.0")
        with TemporaryDirectory() as parent, patch.object(updater, "update_cache", return_value=Path(parent)), \
             patch.object(subprocess, "CREATE_NO_WINDOW", 0x08000000, create=True), patch.object(subprocess, "Popen") as spawn:
            directory = Path(parent) / "VR-LinkDesk-Update-test"
            directory.mkdir()
            installer = directory / update.name
            installer.write_bytes(b"installer")
            updater.launch(installer, update)
            spawn.assert_called_once_with([str(installer), "/LINKDESKUPDATE"], cwd=installer.parent, creationflags=0x08000000,
                                          stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            spawn.reset_mock()
            installer.write_bytes(b"tampered!")
            with self.assertRaises(updater.UpdateError):
                updater.launch(installer, update)
            spawn.assert_not_called()



if __name__ == "__main__":
    unittest.main()
