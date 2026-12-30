"""Fetch and verify the official VR LinkDesk Windows installer."""
from dataclasses import asdict, dataclass
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from hashlib import sha256
from http.client import HTTPException, HTTPSConnection
import json
import os
from pathlib import Path
from queue import Queue
import re
import socket
import subprocess
import sys
import shutil
from tempfile import mkdtemp, TemporaryDirectory
from threading import Event, Lock, Thread
from time import monotonic, sleep
from urllib.parse import urlsplit
from urllib.request import HTTPSHandler, HTTPRedirectHandler, ProxyHandler, Request, build_opener


HOME_PAGE = "https://github.com/xiemin2161/vr-linkdesk"
RELEASES = "https://api.github.com/repos/xiemin2161/vr-linkdesk/releases"
LATEST_PAGE = HOME_PAGE + "/releases/latest"
RELEASE_PAGE_SIZE = 50
MAX_RELEASE_PAGES = 100
ASSET_HOSTS = frozenset({"release-assets.githubusercontent.com", "objects.githubusercontent.com"})
MAX_METADATA = 1024 * 1024
MAX_INSTALLER = 256 * 1024 * 1024
SOCKET_TIMEOUT = 8
CHECK_CACHE_SECONDS = 30
SEGMENT_MIN_SIZE = 2 * 1024 * 1024
SEGMENT_COUNT = 4
SLOW_WINDOW = 8
SLOW_BYTES_PER_SECOND = 64 * 1024
VERSION = re.compile(r"(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})")
_latest_cache = None
_route_lock = Lock()
_slow_routes = {}


class UpdateError(RuntimeError):
    pass


class SlowRoute(OSError):
    pass


def direct_addresses(host, port):
    addresses = list(dict.fromkeys(socket.getaddrinfo(host, port, socket.AF_UNSPEC, socket.SOCK_STREAM)))
    if not addresses:
        raise OSError("DNS returned no addresses")
    # Interleave address families, keeping previously slow routes at the end of the race.
    first_family = addresses[0][0]
    primary = [address for address in addresses if address[0] == first_family]
    alternate = [address for address in addresses if address[0] != first_family]
    ordered = []
    while primary or alternate:
        for family in (primary, alternate):
            if family:
                ordered.append(family.pop(0))
    now = monotonic()
    with _route_lock:
        for key, expires in list(_slow_routes.items()):
            if expires <= now:
                del _slow_routes[key]
        ordered.sort(key=lambda address: (host, address[4][0]) in _slow_routes)
    return ordered[:8]


def mark_slow(route):
    if route:
        with _route_lock:
            _slow_routes[route] = monotonic() + 60


class DirectHTTPSConnection(HTTPSConnection):
    def connect(self):
        if self._tunnel_host:
            raise OSError("Proxy connections are disabled")
        addresses = direct_addresses(self.host, self.port)
        result = Queue()
        stop = Event()
        winner_lock = Lock()
        timeout = min(float(self.timeout), SOCKET_TIMEOUT)

        def connect_address(address, delay):
            if stop.wait(delay):
                return
            family, kind, proto, _, target = address
            connection = None
            try:
                connection = socket.socket(family, kind, proto)
                connection.settimeout(timeout)
                connection.connect(target)
                connection = self._context.wrap_socket(connection, server_hostname=self.host)
                connection.settimeout(self.timeout)
                with winner_lock:
                    if not stop.is_set():
                        stop.set()
                        result.put((connection, (self.host, target[0]), None))
                        connection = None
            except OSError as error:
                result.put((None, None, error))
            finally:
                if connection is not None:
                    connection.close()

        with _route_lock:
            slow = [(self.host, address[4][0]) in _slow_routes for address in addresses]
        for i, address in enumerate(addresses):
            delay = i * 0.2 + (2 if slow[i] and not all(slow) else 0)
            Thread(target=connect_address, args=(address, delay), daemon=True).start()
        try:
            for _ in addresses:
                connection, route, error = result.get()
                if connection is not None:
                    self.sock, self.route = connection, route
                    return
            raise OSError("Unable to connect directly to GitHub") from error
        finally:
            stop.set()

    def getresponse(self):
        try:
            response = super().getresponse()
        except (OSError, HTTPException):
            mark_slow(getattr(self, "route", None))
            raise
        response.update_route = self.route
        return response


class DirectHTTPSHandler(HTTPSHandler):
    def https_open(self, req):
        return self.do_open(DirectHTTPSConnection, req, context=self._context)


@dataclass(frozen=True)
class Update:
    version: str
    name: str
    url: str
    size: int
    digest: str
    notes: str = ""
    incremental: bool = False
    asset_api_url: str | None = None


@dataclass(frozen=True)
class UpdatePlan:
    latest_version: str
    latest_notes: str
    steps: tuple[Update, ...]
    full: Update | None
    step_error: str = ""
    full_error: str = ""


def extract_release_items(body):
    lines = []
    skip = False
    ignored = {"下载", "下载地址", "安装包", "文件下载", "校验", "校验信息",
               "sha256", "sha-256", "checksums", "downloads", "assets"}
    for line in body.splitlines():
        heading = re.match(r"^\s*#{1,6}\s+(.+?)\s*#*\s*$", line)
        if heading:
            skip = heading.group(1).strip().lower() in ignored
            continue
        text = line.strip()
        if skip or not text:
            continue
        if re.search(r"SHA256SUMS(?:\.txt)?|checksums?\.txt", text, re.I):
            continue
        if re.match(r"^(?:旧版.*(?:下载|安装)|请(?:先)?(?:下载|核对|校验)|请用\s*SHA|请勿绕过|Mac 包使用.*签名)", text, re.I):
            continue
        item = re.match(r"^(?:[-*+]\s+|\d+[.)]\s+)(.+)$", text)
        text = item.group(1) if item else text
        text = re.sub(r"\[([^]]+)\]\([^)]+\)", r"\1", text)
        text = text.replace("**", "").replace("__", "").replace("`", "")
        if not item and line[:1].isspace() and lines:
            lines[-1] += "\n" + text
        else:
            lines.append(("• " if item else "") + text)
    return "\n".join(lines)


def release_sections(current, available=None, path=None):
    try:
        current_notes = (path or Path(__file__).with_name("CURRENT_RELEASE.txt")).read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        current_notes = ""
    sections = []
    if isinstance(available, UpdatePlan):
        if available.latest_version != current:
            sections.append((f"v{available.latest_version}（待更新）", extract_release_items(available.latest_notes) or "暂无更新日志"))
        for step in reversed(available.steps[:-1]):
            sections.append((f"v{step.version}", extract_release_items(step.notes) or "暂无更新日志"))
    elif available and available.version != current:
        sections.append((f"v{available.version}（待更新）", extract_release_items(available.notes) or "暂无更新日志"))
    sections.append((f"v{current}（当前版本）", extract_release_items(current_notes) or "暂无更新日志"))
    return sections


class TrustedRedirect(HTTPRedirectHandler):
    def __init__(self, hosts, release_tag=False):
        self.hosts = hosts
        self.release_tag = release_tag

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        try:
            url = urlsplit(newurl)
            trusted = (url.scheme == "https" and url.hostname in self.hosts and url.port in (None, 443)
                       and url.username is None and url.password is None)
            if self.release_tag:
                trusted = trusted and release_page_tag(newurl) is not None and req.full_url == LATEST_PAGE
        except ValueError:
            trusted = False
        if not trusted:
            raise UpdateError("已阻止跳转到未经允许的更新地址。")
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if req.get_method() == "HEAD":
            redirected.method = "HEAD"
        return redirected


def direct_open(request, hosts=(), *, release_tag=False):
    url = urlsplit(request.full_url)
    if (url.scheme != "https" or url.hostname not in {"github.com", "api.github.com", *ASSET_HOSTS}
            or url.port not in (None, 443) or url.username is not None or url.password is not None):
        raise UpdateError("已阻止未经允许的更新地址。")
    opener = build_opener(TrustedRedirect(hosts, release_tag), ProxyHandler({}), DirectHTTPSHandler())
    return opener.open(request, timeout=SOCKET_TIMEOUT)


def response_chunks(response, limit, seconds, *, fast=False):
    expires = monotonic() + seconds
    window_start = monotonic()
    window_bytes = 0
    received = 0
    while True:
        if monotonic() >= expires:
            raise UpdateError("更新下载超时，请重试。")
        try:
            data = response.read1(min(128 * 1024, limit - received + 1))
        except (OSError, HTTPException):
            mark_slow(getattr(response, "update_route", None))
            raise
        if not data:
            return
        received += len(data)
        if received > limit:
            raise UpdateError("更新文件超出允许大小。")
        yield data
        window_bytes += len(data)
        elapsed = monotonic() - window_start
        if fast and received < limit and elapsed >= SLOW_WINDOW:
            if window_bytes < SLOW_BYTES_PER_SECOND * elapsed:
                mark_slow(getattr(response, "update_route", None))
                raise SlowRoute("Slow update connection")
            window_start, window_bytes = monotonic(), 0


def formal_version(release):
    if not isinstance(release, dict):
        raise UpdateError("无法识别发布信息。")
    if release.get("draft") is True or release.get("prerelease") is True:
        return None
    if release.get("draft") is not False or release.get("prerelease") is not False:
        raise UpdateError("无法核实发布状态。")
    tag = release.get("tag_name")
    version = VERSION.fullmatch(tag[1:]) if isinstance(tag, str) and tag.startswith("v") else None
    if not version:
        raise UpdateError("正式发布的版本标签格式有误。")
    return version.group()


def version_key(version):
    return tuple(map(int, version.split(".")))


def select_update(release, current, *, full=False):
    if not VERSION.fullmatch(current):
        raise UpdateError("无法识别版本信息。")
    version = formal_version(release)
    if version is None or version_key(version) <= version_key(current):
        return None
    name = (f"VR-LinkDesk-Windows-x64-{version}-Setup.exe" if full else
            f"VR-LinkDesk-Windows-x64-from-{current}-to-{version}-Delta.exe")
    return validated_asset(release, version, name, incremental=not full)


def validated_asset(release, version, name, *, incremental=False):
    assets = release.get("assets")
    url = f"{HOME_PAGE}/releases/download/v{version}/{name}"
    matches = [asset for asset in assets if isinstance(asset, dict) and asset.get("name") == name] if isinstance(assets, list) else []
    if len(matches) != 1:
        raise UpdateError(f"新版 v{version} 缺少唯一的 {'增量包' if incremental else '完整安装包'}。")
    asset = matches[0]
    size = asset.get("size")
    digest = asset.get("digest")
    if asset.get("state") != "uploaded" or asset.get("browser_download_url") != url:
        raise UpdateError("Windows 安装包的发布地址或状态无效。")
    if type(size) is not int or not 0 < size <= MAX_INSTALLER:
        raise UpdateError("Windows 安装包的发布大小无效。")
    if not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-fA-F]{64}", digest):
        raise UpdateError("正式发布未提供有效的 SHA-256 校验值。")
    asset_id = asset.get("id")
    api_url = (f"https://api.github.com/repos/xiemin2161/vr-linkdesk/releases/assets/{asset_id}"
               if type(asset_id) is int and asset_id > 0 else None)
    return Update(version, name, url, size, digest[7:].lower(),
                  release.get("body") if isinstance(release.get("body"), str) else "", incremental, api_url)


def select_update_plan(releases, current):
    if not VERSION.fullmatch(current) or not isinstance(releases, list):
        raise UpdateError("无法识别版本信息。")
    newer = {}
    for release in releases:
        version = formal_version(release)
        if version is None or version_key(version) <= version_key(current):
            continue
        if version in newer:
            raise UpdateError("正式发布的版本标签重复。")
        newer[version] = release
    if not newer:
        return None
    versions = sorted(newer, key=version_key)
    latest = versions[-1]
    steps = []
    full = None
    step_error = full_error = ""
    base = current
    for version in versions:
        try:
            steps.append(select_update(newer[version], base))
        except UpdateError as error:
            step_error = f"v{base} 至 v{version}：" + str(error)
            steps.clear()
            break
        base = version
    try:
        full = select_update(newer[latest], current, full=True)
    except UpdateError as error:
        full_error = str(error)
    latest_notes = newer[latest].get("body")
    return UpdatePlan(latest, latest_notes if isinstance(latest_notes, str) else "", tuple(steps), full,
                      step_error, full_error)


def release_page_tag(address):
    url = urlsplit(address)
    prefix = "/xiemin2161/vr-linkdesk/releases/tag/v"
    if (url.scheme == "https" and url.netloc == "github.com" and not url.query and not url.fragment
            and url.path.startswith(prefix) and VERSION.fullmatch(url.path[len(prefix):])):
        return "v" + url.path[len(prefix):]
    return None


def asset_length(url):
    request = Request(url, headers={"User-Agent": "VR LinkDesk", "Accept-Encoding": "identity"}, method="HEAD")
    with direct_open(request, ASSET_HOSTS) as response:
        value = response.headers.get("Content-Length", "")
        if (response.status != 200 or not re.fullmatch(r"[0-9]{1,10}", value)
                or not 0 < int(value) <= MAX_INSTALLER
                or response.headers.get("Content-Encoding", "identity").lower() != "identity"):
            raise UpdateError("无法核实正式发布的安装包大小。")
        return int(value)


def fallback_update(current):
    request = Request(LATEST_PAGE, headers={"User-Agent": "VR LinkDesk"}, method="HEAD")
    with direct_open(request, ("github.com",), release_tag=True) as response:
        tag = release_page_tag(response.geturl()) if response.status == 200 else None
    if not tag:
        raise UpdateError("无法核实 GitHub 最新正式版本标签。")
    version = tag[1:]
    if version_key(version) <= version_key(current):
        return None
    base = f"{HOME_PAGE}/releases/download/{tag}"
    request = Request(base + "/SHA256SUMS.txt", headers={"User-Agent": "VR LinkDesk", "Accept-Encoding": "identity"})
    with direct_open(request, ASSET_HOSTS) as response:
        if response.status != 200:
            raise UpdateError("无法读取正式发布的 SHA-256 校验清单。")
        checksums = b"".join(response_chunks(response, MAX_METADATA, 15)).decode("ascii")
    digests = {}
    for line in checksums.splitlines():
        match = re.fullmatch(r"([0-9a-fA-F]{64})  ([A-Za-z0-9_.-]+)", line)
        if not match or match[2] in digests:
            raise UpdateError("正式发布的 SHA-256 校验清单无效。")
        digests[match[2]] = match[1].lower()
    full_name = f"VR-LinkDesk-Windows-x64-{version}-Setup.exe"
    # A latest-only manifest cannot establish adjacency, even with a matching patch.
    if full_name not in digests:
        raise UpdateError("未找到最新正式版完整安装包的校验值。")
    url = f"{base}/{full_name}"
    asset = {"name": full_name, "state": "uploaded", "size": asset_length(url),
             "digest": "sha256:" + digests[full_name], "browser_download_url": url}
    full = validated_asset({"assets": [asset]}, version, full_name)
    return UpdatePlan(version, "", (), full, "无法核实连续增量版本，请重新检测更新。")


def check_latest(current, *, refresh=False):
    global _latest_cache
    if not VERSION.fullmatch(current):
        raise UpdateError("无法识别版本信息。")
    if not refresh and _latest_cache and _latest_cache[0] == current and monotonic() < _latest_cache[1]:
        return _latest_cache[2]
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
               "User-Agent": "VR LinkDesk"}
    releases = []
    try:
        # A latest-only response cannot establish the next formal version.
        for page in range(1, MAX_RELEASE_PAGES + 1):
            request = Request(f"{RELEASES}?per_page={RELEASE_PAGE_SIZE}&page={page}", headers=headers)
            with direct_open(request) as response:
                if response.status != 200:
                    raise UpdateError("无法读取正式发布列表。")
                batch = json.loads(b"".join(response_chunks(response, MAX_METADATA, 15)))
            if not isinstance(batch, list) or len(batch) > RELEASE_PAGE_SIZE:
                raise UpdateError("正式发布列表格式无效。")
            releases.extend(batch)
            if len(batch) < RELEASE_PAGE_SIZE:
                break
        else:
            raise UpdateError("正式发布列表超出允许页数。")
    except (OSError, HTTPException, ValueError, RecursionError, UpdateError):
        try:
            available = fallback_update(current)
        except (OSError, HTTPException, ValueError, RecursionError, UpdateError) as error:
            raise UpdateError("暂时无法读取 GitHub 正式发布信息，请稍后重试。") from error
    else:
        available = select_update_plan(releases, current)
    _latest_cache = (current, monotonic() + CHECK_CACHE_SECONDS, available)
    return available


def update_cache():
    return Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "VR LinkDesk" / "Updates"


def is_link_or_junction(path):
    return path.is_symlink() or getattr(path, "is_junction", lambda: False)()


def verified_installer(path, update):
    if is_link_or_junction(path) or not path.is_file() or path.stat().st_size != update.size:
        return False
    digest = sha256()
    with path.open("rb") as source:
        while block := source.read(1024 * 1024):
            digest.update(block)
    return digest.hexdigest() == update.digest


def asset_request(update, url, byte_range=None):
    headers = {"User-Agent": "VR LinkDesk", "Accept-Encoding": "identity"}
    if url == update.asset_api_url:
        headers["Accept"] = "application/octet-stream"
    if byte_range:
        headers["Range"] = byte_range
    return Request(url, headers=headers)


def open_asset(update, url, byte_range=None):
    try:
        response = direct_open(asset_request(update, url, byte_range), ASSET_HOSTS)
    except (OSError, HTTPException):
        if not update.asset_api_url or url != update.url:
            raise
        url = update.asset_api_url
        response = direct_open(asset_request(update, url, byte_range), ASSET_HOSTS)
    return response, getattr(response, "geturl", lambda: url)()


def matches_range(response, start, end, total):
    headers = getattr(response, "headers", {})
    length = headers.get("Content-Length")
    return (response.status == 206 and headers.get("Content-Range") == f"bytes {start}-{end}/{total}"
            and (length is None or length == str(end - start + 1))
            and headers.get("Content-Encoding", "identity").lower() == "identity")


def download_parallel(update, output, offset, cache, progress):
    remaining = update.size - offset
    url = update.url
    if remaining < SEGMENT_MIN_SIZE * 2:
        return url
    try:
        probe, url = open_asset(update, url, f"bytes={offset}-{offset}")
        with probe:
            if not matches_range(probe, offset, offset, update.size):
                return url
    except (OSError, HTTPException):
        return url

    count = min(SEGMENT_COUNT, remaining // SEGMENT_MIN_SIZE)
    boundaries = [offset + remaining * index // count for index in range(count + 1)]
    progress_lock = Lock()
    received = [0] * count
    if progress:
        progress(offset, update.size)

    with TemporaryDirectory(prefix="ranges-", dir=cache) as directory:
        paths = [Path(directory) / str(index) for index in range(count)]

        def fetch_range(index):
            start, end = boundaries[index], boundaries[index + 1] - 1
            address = url
            # The first range is already contiguous and can be resumed after a process exit.
            base = offset if index == 0 else 0
            with (nullcontext(output) if index == 0 else paths[index].open("wb")) as segment:
                for attempt in range(3):
                    position = start + segment.tell() - base
                    if position > end:
                        return
                    try:
                        response, address = open_asset(update, address, f"bytes={position}-{end}")
                        with response:
                            if not matches_range(response, position, end, update.size):
                                return
                            for data in response_chunks(response, end - position + 1, 900, fast=True):
                                segment.write(data)
                                if index == 0:
                                    segment.flush()
                                if progress:
                                    with progress_lock:
                                        received[index] += len(data)
                                        progress(offset + sum(received), update.size)
                        if start + segment.tell() - base > end:
                            return
                    except (OSError, HTTPException):
                        if attempt == 2:
                            return
                        if update.asset_api_url and address == update.url:
                            address = update.asset_api_url

        with ThreadPoolExecutor(max_workers=count) as executor:
            futures = [executor.submit(fetch_range, index) for index in range(count)]
            for index, future in enumerate(futures):
                try:
                    future.result()
                except (OSError, HTTPException, UpdateError):
                    pass
                # Retain only the contiguous prefix so an ordinary Range can finish the download.
                if index and paths[index].is_file() and output.tell() == boundaries[index]:
                    with paths[index].open("rb") as segment:
                        while block := segment.read(128 * 1024):
                            output.write(block)
                    output.flush()
    if progress:
        progress(output.tell(), update.size)
    return url


def download_single(update, output, url, progress):
    for attempt in range(3):
        offset = output.seek(0, 2)
        if offset == update.size:
            return
        try:
            response, url = open_asset(update, url, f"bytes={offset}-" if offset else None)
            with response:
                if response.status == 200:
                    if getattr(response, "headers", {}).get("Content-Encoding", "identity").lower() != "identity":
                        raise UpdateError("服务器返回的更新文件编码无效。")
                    output.truncate(0)
                    offset = output.seek(0)
                elif not (offset and matches_range(response, offset, update.size - 1, update.size)):
                    raise UpdateError("服务器返回的续传位置不匹配，已停止写入。")
                if progress:
                    progress(offset, update.size)
                for data in response_chunks(response, update.size - offset, 3600, fast=attempt < 2):
                    output.write(data)
                    output.flush()
                    if progress:
                        progress(output.tell(), update.size)
            return
        except (OSError, HTTPException):
            if attempt == 2:
                raise
            if update.asset_api_url and (url == update.url or attempt == 1):
                url = update.asset_api_url


def download(update, *, progress=None):
    cache = update_cache()
    partial = cache / (update.digest + ".part")
    try:
        cache.mkdir(parents=True, exist_ok=True)
        if is_link_or_junction(cache):
            raise UpdateError("更新缓存路径无效。")
        for directory in cache.glob("VR-LinkDesk-Update-*"):
            if is_link_or_junction(directory) or not directory.is_dir():
                continue
            installer = directory / update.name
            if verified_installer(installer, update):
                return installer
        if is_link_or_junction(partial):
            raise UpdateError("更新缓存路径无效。")
        with partial.open("a+b") as output:
            offset = output.seek(0, 2)
            if offset > update.size or (offset == update.size and not verified_installer(partial, update)):
                output.truncate(0)
                offset = output.seek(0)
            if offset < update.size:
                url = download_parallel(update, output, offset, cache, progress)
                download_single(update, output, url, progress)
                os.fsync(output.fileno())
            if output.tell() != update.size:
                raise UpdateError("下载中断，已保留进度，请再次点击更新。")
            if progress:
                progress(0, None)
            output.seek(0)
            digest = sha256()
            while block := output.read(1024 * 1024):
                digest.update(block)
            if digest.hexdigest() != update.digest:
                output.truncate(0)
                raise UpdateError("安装包校验不一致，请重新下载。")
        installer = Path(mkdtemp(prefix="VR-LinkDesk-Update-", dir=cache)) / update.name
        partial.replace(installer)
        return installer
    except (OSError, HTTPException, ValueError) as error:
        raise UpdateError("下载或写入失败，请检查网络和磁盘空间后重试，可继续下载。") from error


def discard(installer):
    try:
        installer.unlink(missing_ok=True)
        installer.parent.rmdir()
    except OSError:
        pass


def require_verified_installer(installer, update):
    installer = Path(installer)
    cache = update_cache()
    if (installer.parent.parent != cache or not installer.parent.name.startswith("VR-LinkDesk-Update-")
            or installer.name != update.name or is_link_or_junction(cache)
            or is_link_or_junction(installer.parent) or not verified_installer(installer, update)):
        raise UpdateError("安装包已变化或缓存路径无效，请重新下载。")
    return installer


def launch(installer, update):
    installer = require_verified_installer(installer, update)
    subprocess.Popen([str(installer), "/LINKDESKUPDATE"], cwd=installer.parent, creationflags=subprocess.CREATE_NO_WINDOW,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def download_chain(steps, *, progress=None):
    total = sum(step.size for step in steps)
    completed = 0
    installers = []
    for step in steps:
        def report(received, size):
            if progress:
                progress(completed + (received if size else step.size), total)
        installers.append(download(step, progress=report))
        completed += step.size
        if progress:
            progress(completed, total)
    return installers


def installed_version(root):
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                        r"Software\Microsoft\Windows\CurrentVersion\Uninstall\PicoLinkDesk") as key:
        version, _ = winreg.QueryValueEx(key, "DisplayVersion")
        location, _ = winreg.QueryValueEx(key, "InstallLocation")
    if (not isinstance(version, str) or not VERSION.fullmatch(version)
            or not isinstance(location, str) or Path(location).resolve() != Path(root).resolve()
            or (Path(root) / "runtime" / "VERSION").read_text(encoding="utf-8").strip() != version):
        raise UpdateError("当前安装版本或路径不一致。")
    return version


@contextmanager
def protect_installer(path):
    if os.name != "nt":
        yield
        return
    import ctypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.restype = ctypes.c_void_p
    # Prevent concurrent writes and deletion between the final hash check and execution.
    handle = kernel.CreateFileW(str(path), 0x80000000, 1, None, 3, 0x00200080, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        yield
    finally:
        kernel.CloseHandle(ctypes.c_void_p(handle))


def apply_chain(root, current, steps, installers):
    if not steps or len(steps) != len(installers):
        raise UpdateError("连续增量包清单无效。")
    # Verify the entire chain before the first installation changes any file.
    base = current
    for step, installer in zip(steps, installers):
        if (not step.incremental or not VERSION.fullmatch(step.version)
                or version_key(step.version) <= version_key(base)
                or step.name != f"VR-LinkDesk-Windows-x64-from-{base}-to-{step.version}-Delta.exe"):
            raise UpdateError("连续增量包版本不匹配。")
        require_verified_installer(installer, step)
        base = step.version
    for step, installer in zip(steps, installers):
        if installed_version(root) != current:
            raise UpdateError("当前软件版本已变化，请重新检测更新。")
        with protect_installer(installer):
            installer = require_verified_installer(installer, step)
            result = subprocess.run([str(installer), "/S"], cwd=installer.parent,
                                    creationflags=subprocess.CREATE_NO_WINDOW, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if result.returncode or installed_version(root) != step.version:
            raise UpdateError(f"增量安装至 v{step.version} 失败，请重试或选择完整安装包。")
        current = step.version
    return current


def failed_update(current, target):
    try:
        failure = json.loads((update_cache() / "chain-failure.json").read_text(encoding="utf-8"))
        return failure.get("current") == current and version_key(target) >= version_key(failure.get("target", ""))
    except (OSError, ValueError, AttributeError, TypeError):
        return False


def record_chain_failure(root, target):
    current = (Path(root) / "runtime" / "VERSION").read_text(encoding="utf-8").strip()
    if not VERSION.fullmatch(current):
        raise UpdateError("无法识别当前版本。")
    path = update_cache() / "chain-failure.json"
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps({"current": current, "target": target}), encoding="utf-8")
    temporary.replace(path)


def launch_chain(installers, steps, current):
    for installer, step in zip(installers, steps):
        require_verified_installer(installer, step)
    # The embedded Python runtime must be separate from the installation being replaced.
    runtime = Path(__file__).resolve().parent
    if not steps or len(steps) != len(installers) or installed_version(runtime.parent) != current:
        raise UpdateError("当前安装版本已变化，请重新检测更新。")
    cache = update_cache()
    for old in cache.glob("VR-LinkDesk-Chain-*"):
        if not is_link_or_junction(old) and (old / "finished").is_file():
            shutil.rmtree(old, ignore_errors=True)
    helper = Path(mkdtemp(prefix="VR-LinkDesk-Chain-", dir=cache))
    try:
        for file in runtime.iterdir():
            if file.is_file() and (file.suffix.lower() in (".dll", ".pyd") and
                                   file.name not in {"AdbWinApi.dll", "AdbWinUsbApi.dll"} or file.name in
                                   {"pythonw.exe", "updater.py", "python312.zip", "python312._pth"}):
                shutil.copy2(file, helper / file.name)
        manifest = {"parent": os.getpid(), "root": str(runtime.parent), "current": current,
                    "steps": [asdict(step) for step in steps], "installers": [str(path) for path in installers]}
        (helper / "chain.json").write_text(json.dumps(manifest), encoding="utf-8")
        process = subprocess.Popen([str(helper / "pythonw.exe"), "-B", "updater.py", "--run-chain"],
                                   cwd=helper, creationflags=subprocess.CREATE_NO_WINDOW,
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = monotonic() + 5
        while monotonic() < deadline:
            if process.poll() is not None:
                raise UpdateError("无法启动增量更新程序。")
            if (helper / "ready").is_file():
                return
            sleep(0.05)
        process.terminate()
        process.wait()
        raise UpdateError("增量更新程序启动超时。")
    except Exception:
        shutil.rmtree(helper, ignore_errors=True)
        raise


def chain_running():
    import ctypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenMutexW.restype = ctypes.c_void_p
    mutex = kernel.OpenMutexW(0x100000, False, "Local\\VRLinkDeskUpdateChain")
    if mutex:
        kernel.CloseHandle(ctypes.c_void_p(mutex))
    return bool(mutex)


def run_chain():
    import ctypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.restype = ctypes.c_void_p
    kernel.OpenProcess.restype = ctypes.c_void_p
    ctypes.set_last_error(0)
    mutex = kernel.CreateMutexW(None, False, "Local\\VRLinkDeskUpdateChain")
    if not mutex or ctypes.get_last_error() == 183:
        if mutex:
            kernel.CloseHandle(ctypes.c_void_p(mutex))
        return 1
    helper = Path(__file__).resolve().parent
    root = target = None
    parent = None
    failed = False
    should_restart = False
    try:
        manifest = json.loads((helper / "chain.json").read_text(encoding="utf-8"))
        root = Path(manifest["root"])
        steps = tuple(Update(**step) for step in manifest["steps"])
        current, target = manifest["current"], steps[-1].version
        parent = kernel.OpenProcess(0x100000, False, manifest["parent"])
        if not parent or installed_version(root) != current:
            raise UpdateError("无法确认当前软件进程或安装版本。")
        (helper / "ready").touch()
        if kernel.WaitForSingleObject(ctypes.c_void_p(parent), 60000) != 0:
            raise UpdateError("当前软件尚未退出，请重新更新。")
        should_restart = True
        apply_chain(root, current, steps, manifest["installers"])
        (update_cache() / "chain-failure.json").unlink(missing_ok=True)
    except (OSError, ValueError, TypeError, KeyError, IndexError, UpdateError):
        failed = True
        if root and target:
            try:
                record_chain_failure(root, target)
            except (OSError, UpdateError):
                pass
    finally:
        if parent:
            kernel.CloseHandle(ctypes.c_void_p(parent))
        kernel.CloseHandle(ctypes.c_void_p(mutex))
        try:
            (helper / "finished").touch()
        except OSError:
            pass
    if should_restart:
        try:
            subprocess.Popen([str(root / "VR LinkDesk.exe")], cwd=helper,
                             creationflags=subprocess.CREATE_NO_WINDOW)
        except OSError:
            failed = True
    if failed:
        ctypes.windll.user32.MessageBoxW(None, "连续增量更新未完成。请重新打开软件检查更新，并根据提示重试或确认完整安装包。",
                                         "VR LinkDesk 更新", 0x30)
    return int(failed)


if __name__ == "__main__" and sys.argv[1:] == ["--run-chain"]:
    raise SystemExit(run_chain())
