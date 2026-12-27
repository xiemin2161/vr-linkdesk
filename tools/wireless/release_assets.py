"""Keep a release's full installers and matching deltas together."""
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from urllib.request import Request, urlopen

VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
REPO = "xiemin2161/vr-linkdesk"


def assets(previous, version):
    if not all(VERSION.fullmatch(v) for v in (previous, version)):
        raise ValueError("版本号格式无效")
    if tuple(map(int, previous.split("."))) >= tuple(map(int, version.split("."))):
        raise ValueError("增量基版必须低于目标版本")
    suffix = f"from-{previous}-to-{version}-Delta"
    return [
        f"VR-LinkDesk-macOS-arm64-{version}.dmg",
        f"VR-LinkDesk-Windows-x64-{version}-Setup.exe",
        f"VR-LinkDesk-PICO-arm64-{version}.apk",
        f"VR-LinkDesk-macOS-arm64-{suffix}.zip",
        f"VR-LinkDesk-Windows-x64-{suffix}.exe",
        f"VR-LinkDesk-PICO-arm64-{suffix}.zip",
    ]


def digest(path):
    if not path.is_file() or path.is_symlink() or not path.stat().st_size:
        raise ValueError(f"缺少有效的发布附件 {path.name}")
    with path.open("rb") as src:
        value = sha256()
        for chunk in iter(lambda: src.read(1024 * 1024), b""):
            value.update(chunk)
        return value.hexdigest()


def latest_release():
    endpoint = f"repos/{REPO}/releases/latest"
    if gh := os.environ.get("GH_BIN"):
        return json.loads(subprocess.check_output([gh, "api", endpoint], text=True))
    request = Request(f"https://api.github.com/{endpoint}", headers={
        "Accept": "application/vnd.github+json", "User-Agent": "VR-LinkDesk"})
    with urlopen(request, timeout=30) as response:
        return json.load(response)


def official_apk(release, version):
    if release["draft"] or release["prerelease"]:
        raise ValueError("GitHub 最新发布不是正式版")
    tag = release["tag_name"]
    if not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", tag):
        raise ValueError("GitHub 正式版标签格式无效")
    previous = tag[1:]
    assets(previous, version)
    name = f"VR-LinkDesk-PICO-arm64-{previous}.apk"
    matches = [item for item in release["assets"] if item["name"] == name]
    if len(matches) != 1:
        raise ValueError("GitHub 正式版缺少唯一的头显安装包")
    item = matches[0]
    if (item["state"] != "uploaded" or not isinstance(item["size"], int) or item["size"] <= 0
            or not re.fullmatch(r"sha256:[a-f0-9]{64}", item.get("digest") or "")):
        raise ValueError("GitHub 正式版头显安装包的大小或摘要无效")
    return previous, name, item["size"], item["digest"].removeprefix("sha256:")


def baseline(folder, version):
    previous, name, size, expected = official_apk(latest_release(), version)
    candidates = [folder / name, *(folder / "history").glob(name[:-4] + "-*.apk")]
    for path in candidates:
        if (path.is_file() and not path.is_symlink() and path.stat().st_size == size
                and digest(path) == expected):
            return previous, path
    raise ValueError(f"GitHub 正式版 {previous} 的头显安装包在本地缺失或摘要不匹配")


def manifest(folder, previous, version):
    return "".join(f"{digest(folder / name)}  {name}\n" for name in assets(previous, version))


def verify_manifest(folder, version):
    content = (folder / "SHA256SUMS.txt").read_text()
    match = re.search(r"-from-([0-9.]+)-to-", content)
    if not match or manifest(folder, match[1], version) != content:
        raise ValueError("缺少完整的三端全量包、增量包或摘要不一致。")
    return match[1], content


if __name__ == "__main__":
    dist = Path("dist")
    target = Path("VERSION").read_text().strip()
    if sys.argv[1:] == ["base"]:
        print(*baseline(dist, target), sep="\n")
    elif len(sys.argv) == 3 and sys.argv[1] == "finish":
        previous, _ = baseline(dist, target)
        if previous != sys.argv[2]:
            sys.exit("GitHub 最新正式版已变化，请重新开始构建。")
        content = manifest(dist, previous, target)
        tmp = dist / ".SHA256SUMS.tmp"
        tmp.write_text(content)
        tmp.replace(dist / "SHA256SUMS.txt")
    elif sys.argv[1:] == ["verify"]:
        verify_manifest(dist, target)
    else:
        sys.exit("请指定 base、finish <基版> 或 verify。")
