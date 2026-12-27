"""Fetch and verify the official VR LinkDesk Windows installer."""
from dataclasses import dataclass
from hashlib import sha256
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import mkdtemp
from time import monotonic
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


HOME_PAGE = "https://github.com/xiemin2161/vr-linkdesk"
LATEST_RELEASE = "https://api.github.com/repos/xiemin2161/vr-linkdesk/releases/latest"
ASSET_HOSTS = frozenset({"release-assets.githubusercontent.com", "objects.githubusercontent.com"})
MAX_METADATA = 1024 * 1024
MAX_INSTALLER = 256 * 1024 * 1024
SOCKET_TIMEOUT = 8
VERSION = re.compile(r"(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})")


class UpdateError(RuntimeError):
    pass


@dataclass(frozen=True)
class Update:
    version: str
    name: str
    url: str
    size: int
    digest: str
    notes: str = ""
    incremental: bool = False
    full: "Update | None" = None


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
    if available and available.version != current:
        sections.append((f"v{available.version}（待更新）", extract_release_items(available.notes) or "暂无更新日志"))
    sections.append((f"v{current}（当前版本）", extract_release_items(current_notes) or "暂无更新日志"))
    return sections


class TrustedRedirect(HTTPRedirectHandler):
    def __init__(self, hosts):
        self.hosts = hosts

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        try:
            url = urlsplit(newurl)
            trusted = (url.scheme == "https" and url.hostname in self.hosts and url.port in (None, 443)
                       and url.username is None and url.password is None)
        except ValueError:
            trusted = False
        if not trusted:
            raise UpdateError("已阻止跳转到未经允许的更新地址。")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def response_chunks(response, limit, seconds):
    expires = monotonic() + seconds
    received = 0
    while True:
        if monotonic() >= expires:
            raise UpdateError("更新下载超时，请重试。")
        data = response.read1(min(128 * 1024, limit - received + 1))
        if not data:
            return
        received += len(data)
        if received > limit:
            raise UpdateError("更新文件超出允许大小。")
        yield data


def select_update(release, current):
    installed = VERSION.fullmatch(current)
    if not installed or not isinstance(release, dict):
        raise UpdateError("无法识别版本信息。")
    if release.get("draft") is True or release.get("prerelease") is True:
        return None
    if release.get("draft") is not False or release.get("prerelease") is not False:
        raise UpdateError("无法核实发布状态。")
    tag = release.get("tag_name")
    latest = VERSION.fullmatch(tag[1:]) if isinstance(tag, str) and tag.startswith("v") else None
    if not latest:
        raise UpdateError("正式发布的版本标签格式有误。")
    if tuple(map(int, latest.groups())) <= tuple(map(int, installed.groups())):
        return None
    version = latest.group()
    assets = release.get("assets")
    delta = f"VR-LinkDesk-Windows-x64-from-{current}-to-{version}-Delta.exe"
    incremental = isinstance(assets, list) and any(
        isinstance(item, dict) and item.get("name") == delta for item in assets)
    full = validated_asset(release, version, f"VR-LinkDesk-Windows-x64-{version}-Setup.exe")
    return validated_asset(release, version, delta, full) if incremental else full


def validated_asset(release, version, name, full=None):
    assets = release.get("assets")
    url = f"{HOME_PAGE}/releases/download/v{version}/{name}"
    matches = [asset for asset in assets if isinstance(asset, dict) and asset.get("name") == name] if isinstance(assets, list) else []
    if len(matches) != 1:
        raise UpdateError(f"新版 {version} 缺少可用的 Windows 安装包。")
    asset = matches[0]
    size = asset.get("size")
    digest = asset.get("digest")
    if asset.get("state") != "uploaded" or asset.get("browser_download_url") != url:
        raise UpdateError("Windows 安装包的发布地址或状态无效。")
    if type(size) is not int or not 0 < size <= MAX_INSTALLER:
        raise UpdateError("Windows 安装包的发布大小无效。")
    if not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-fA-F]{64}", digest):
        raise UpdateError("正式发布未提供有效的 SHA-256 校验值。")
    return Update(version, name, url, size, digest[7:].lower(),
                  release.get("body") if isinstance(release.get("body"), str) else "", full is not None, full)


def check_latest(current):
    request = Request(LATEST_RELEASE, headers={"Accept": "application/vnd.github+json",
                                              "X-GitHub-Api-Version": "2022-11-28",
                                              "User-Agent": "VR LinkDesk"})
    try:
        with build_opener(TrustedRedirect(())).open(request, timeout=SOCKET_TIMEOUT) as response:
            release = json.loads(b"".join(response_chunks(response, MAX_METADATA, 15)))
    except (OSError, HTTPException, ValueError, RecursionError) as error:
        raise UpdateError("暂时无法读取 GitHub 正式发布信息，请稍后重试。") from error
    return select_update(release, current)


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
                request = Request(update.url, headers={"User-Agent": "VR LinkDesk", "Accept-Encoding": "identity"})
                if offset:
                    request.add_header("Range", f"bytes={offset}-")
                with build_opener(TrustedRedirect(ASSET_HOSTS)).open(request, timeout=60) as response:
                    if response.status == 200:
                        output.truncate(0)
                        offset = output.seek(0)
                    elif not (response.status == 206 and offset and
                              response.headers.get("Content-Range") == f"bytes {offset}-{update.size-1}/{update.size}"):
                        raise UpdateError("服务器返回的续传位置不匹配，已停止写入。")
                    if progress:
                        progress(offset, update.size)
                    for data in response_chunks(response, update.size - offset, 3600):
                        output.write(data)
                        output.flush()
                        if progress:
                            progress(output.tell(), update.size)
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


def launch(installer, update):
    installer = Path(installer)
    cache = update_cache()
    if (installer.parent.parent != cache or not installer.parent.name.startswith("VR-LinkDesk-Update-")
            or installer.name != update.name or is_link_or_junction(cache)
            or is_link_or_junction(installer.parent) or not verified_installer(installer, update)):
        raise UpdateError("安装包已变化或缓存路径无效，请重新下载。")
    subprocess.Popen([str(installer), "/LINKDESKUPDATE"], cwd=installer.parent, creationflags=subprocess.CREATE_NO_WINDOW,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
