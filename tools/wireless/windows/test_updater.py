from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import sleep
import unittest
from unittest.mock import Mock, patch
from urllib.request import Request

import updater


class Response(BytesIO):
    status = 200


class Reply(Response):
    def __init__(self, data=b"", status=200, headers=None, url=""):
        super().__init__(data)
        self.status, self.headers, self.url = status, headers or {}, url

    def geturl(self):
        return self.url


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
        with patch.object(updater, "_latest_cache", None), patch.object(updater, "build_opener") as opener:
            opener.return_value.open.return_value = Response(json.dumps(release()).encode())
            self.assertEqual(updater.check_latest("0.22.0").version, "0.23.0")
            request = opener.return_value.open.call_args.args[0]
            self.assertEqual(request.full_url, updater.LATEST_RELEASE)
            self.assertFalse(opener.call_args.args[0].hosts)
            self.assertEqual(opener.call_args.args[1].proxies, {})
            self.assertIsInstance(opener.call_args.args[2], updater.DirectHTTPSHandler)
            opener.return_value.open.return_value = Response(b" " * (updater.MAX_METADATA + 1))
            self.assertEqual(updater.check_latest("0.22.0").version, "0.23.0")
            self.assertEqual(opener.return_value.open.call_count, 1)
            with patch.object(updater, "monotonic", return_value=updater._latest_cache[1] + 1), \
                 patch.object(updater, "fallback_update", side_effect=OSError), self.assertRaises(updater.UpdateError):
                updater.check_latest("0.22.0")

    def test_official_fallback_metadata_and_exact_redirect(self):
        update = updater.select_update(release(), "0.22.0")
        tag_url = updater.HOME_PAGE + "/releases/tag/v0.23.0"
        manifest = f"{update.digest}  {update.name}\n".encode()
        replies = [OSError("API unavailable"), Reply(url=tag_url), Reply(manifest),
                   Reply(headers={"Content-Length": str(update.size)})]
        with patch.object(updater, "_latest_cache", None), patch.object(updater, "direct_open", side_effect=replies) as fetch:
            self.assertEqual(updater.check_latest("0.22.0"), update)
            requests = [call.args[0] for call in fetch.call_args_list]
            self.assertEqual([req.full_url for req in requests],
                             [updater.LATEST_RELEASE, updater.LATEST_PAGE,
                              updater.HOME_PAGE + "/releases/download/v0.23.0/SHA256SUMS.txt", update.url])
            self.assertEqual([req.get_method() for req in requests], ["GET", "HEAD", "GET", "HEAD"])
        origin = Request(updater.LATEST_PAGE, method="HEAD")
        handler = updater.TrustedRedirect(("github.com",), release_tag=True)
        self.assertEqual(handler.redirect_request(origin, None, 302, "Found", {}, tag_url).get_method(), "HEAD")
        with self.assertRaises(updater.UpdateError):
            handler.redirect_request(origin, None, 302, "Found", {}, "https://github.com/other/releases/tag/v0.23.0")
        with patch.object(updater, "direct_open", side_effect=[Reply(url=tag_url), Reply(manifest * 2)]):
            with self.assertRaises(updater.UpdateError):
                updater.fallback_update("0.22.0")
        delta = f"{update.digest}  VR-LinkDesk-Windows-x64-from-0.22.0-to-0.23.0-Delta.exe\n".encode()
        with patch.object(updater, "direct_open", side_effect=[Reply(url=tag_url), Reply(manifest + delta),
                                                             Reply(headers={"Content-Length": str(update.size)}), OSError()]):
            self.assertEqual(updater.fallback_update("0.22.0"), update)

    def test_direct_race_and_slow_route_priority(self):
        v6 = (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2001:db8::1", 443, 0, 0))
        v4 = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.1", 443))
        v6_again = (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2001:db8::2", 443, 0, 0))
        with patch.object(socket, "getaddrinfo", return_value=[v6, v6_again, v4]), \
             patch.object(updater, "_slow_routes", {}):
            self.assertEqual(updater.direct_addresses("github.com", 443), [v6, v4, v6_again])
            updater.mark_slow(("github.com", v6[4][0]))
            self.assertEqual(updater.direct_addresses("github.com", 443), [v4, v6_again, v6])
        connection = updater.DirectHTTPSConnection("github.com", timeout=1)
        v6_socket, v4_socket = Mock(), Mock()
        v6_socket.connect.side_effect = lambda _: sleep(0.6)
        with patch.object(updater, "direct_addresses", return_value=[v6, v4]), \
             patch.object(updater, "_slow_routes", {}), \
             patch.object(socket, "socket", side_effect=lambda family, *_: v6_socket if family == socket.AF_INET6 else v4_socket), \
             patch.object(connection._context, "wrap_socket", side_effect=lambda sock, **_: sock) as tls:
            connection.connect()
            self.assertIs(connection.sock, v4_socket)
            self.assertEqual(connection.route, ("github.com", v4[4][0]))
            self.assertEqual(tls.call_args.kwargs["server_hostname"], "github.com")
            sleep(0.5)
            v6_socket.close.assert_called_once()

    def test_parallel_uses_once_resolved_api_asset_url_and_verifies(self):
        content = bytes(range(64))
        payload = release(content=content)
        payload["assets"][0]["id"] = 123
        update = updater.select_update(payload, "0.22.0")
        cdn = "https://release-assets.githubusercontent.com/test?signature=signed"
        requests = []

        def fetch(request, *_):
            requests.append(request)
            if request.full_url == update.url:
                raise OSError("github.com connection failed")
            if request.full_url == update.asset_api_url:
                self.assertEqual(request.get_header("Accept"), "application/octet-stream")
            start, end = (int(value) for value in request.get_header("Range")[6:].split("-"))
            return Reply(content[start:end+1], 206, {"Content-Range": f"bytes {start}-{end}/{len(content)}"}, cdn)

        with TemporaryDirectory() as directory, patch.object(updater, "update_cache", return_value=Path(directory)), \
             patch.object(updater, "SEGMENT_MIN_SIZE", 8), patch.object(updater, "direct_open", side_effect=fetch):
            installer = updater.download(update)
            self.assertEqual(installer.read_bytes(), content)
            self.assertEqual(sum(req.full_url == update.asset_api_url for req in requests), 1)
            ranges = {req.get_header("Range") for req in requests if req.full_url == cdn}
            self.assertEqual(ranges, {"bytes=0-15", "bytes=16-31", "bytes=32-47", "bytes=48-63"})

    def test_failed_segment_preserves_contiguous_prefix_for_single_resume(self):
        content = bytes(range(64))
        update = updater.select_update(release(content=content), "0.22.0")
        requests = []

        def fetch(request, *_):
            position = request.get_header("Range")
            requests.append(position)
            start_text, end_text = position[6:].split("-")
            start, end = int(start_text), int(end_text or len(content) - 1)
            if start == 16 and end == 31:
                return Reply(content[start:end+1], 200, url=update.url)
            return Reply(content[start:end+1], 206, {"Content-Range": f"bytes {start}-{end}/{len(content)}"}, update.url)

        with TemporaryDirectory() as directory, patch.object(updater, "update_cache", return_value=Path(directory)), \
             patch.object(updater, "SEGMENT_MIN_SIZE", 8), patch.object(updater, "direct_open", side_effect=fetch):
            installer = updater.download(update)
            self.assertEqual(requests[-1], "bytes=16-")
            self.assertEqual(installer.read_bytes(), content)

    def test_parallel_first_range_is_persisted_and_retried_from_written_offset(self):
        content = bytes(range(64))
        update = updater.select_update(release(content=content), "0.22.0")
        requests = []
        with TemporaryDirectory() as directory:
            partial = Path(directory) / (update.digest + ".part")
            class Interrupted(Reply):
                def read1(self, size):
                    if self.tell():
                        self.assert_persisted()
                        raise TimeoutError("connection stalled")
                    return super().read1(4)

                def assert_persisted(self):
                    if partial.read_bytes() != content[:4]:
                        raise AssertionError("first segment was not persisted")

            def fetch(request, *_):
                position = request.get_header("Range")
                requests.append(position)
                start, end = map(int, position[6:].split("-"))
                response = Interrupted if position == "bytes=0-15" else Reply
                return response(content[start:end+1], 206,
                                {"Content-Range": f"bytes {start}-{end}/{len(content)}"}, update.url)

            with patch.object(updater, "update_cache", return_value=Path(directory)), \
                 patch.object(updater, "SEGMENT_MIN_SIZE", 8), patch.object(updater, "direct_open", side_effect=fetch):
                installer = updater.download(update)
                self.assertIn("bytes=4-15", requests)
                self.assertEqual(installer.read_bytes(), content)

    def test_last_single_attempt_accepts_slow_progress(self):
        content = b"installer"
        update = updater.select_update(release(content=content), "0.22.0")
        attempts = []
        def chunks(response, limit, seconds, *, fast=False):
            attempts.append(fast)
            if fast:
                yield response.read(1)
                raise updater.SlowRoute("slow route")
            yield response.read()

        def fetch(request, *_):
            position = request.get_header("Range")
            if not position:
                return Reply(content, url=update.url)
            start = int(position[6:-1])
            return Reply(content[start:], 206, {"Content-Range": f"bytes {start}-8/9"}, update.url)

        with TemporaryDirectory() as directory, patch.object(updater, "update_cache", return_value=Path(directory)), \
             patch.object(updater, "direct_open", side_effect=fetch), patch.object(updater, "response_chunks", side_effect=chunks):
            installer = updater.download(update)
            self.assertEqual(attempts, [True, True, False])
            self.assertEqual(installer.read_bytes(), content)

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
