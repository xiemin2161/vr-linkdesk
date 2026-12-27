"""Keep a release's full installers and matching deltas together."""
from hashlib import sha256
from pathlib import Path
import re
import sys

VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")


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


def baseline(folder, version):
    sums = (folder / "SHA256SUMS.txt").read_text().splitlines()
    rows = [line for line in sums if re.fullmatch(
        r"[a-f0-9]{64}  VR-LinkDesk-PICO-arm64-[0-9]+\.[0-9]+\.[0-9]+\.apk", line)]
    if len(rows) != 1:
        raise ValueError("无法确定唯一的上一版头显安装包")
    expected, name = rows[0].split()
    previous = name.removeprefix("VR-LinkDesk-PICO-arm64-").removesuffix(".apk")
    assets(previous, version)
    candidates = [folder / name, *(folder / "history").glob(name[:-4] + "-*.apk")]
    for path in candidates:
        if path.exists() and digest(path) == expected:
            return previous, path
    raise ValueError("上一版头显安装包缺失或摘要不匹配")


def manifest(folder, previous, version):
    return "".join(f"{digest(folder / name)}  {name}\n" for name in assets(previous, version))


if __name__ == "__main__":
    dist = Path("dist")
    target = Path("VERSION").read_text().strip()
    if sys.argv[1:] == ["base"]:
        print(*baseline(dist, target), sep="\n")
    elif sys.argv[1:] == ["finish"]:
        previous, _ = baseline(dist, target)
        content = manifest(dist, previous, target)
        tmp = dist / ".SHA256SUMS.tmp"
        tmp.write_text(content)
        tmp.replace(dist / "SHA256SUMS.txt")
    elif sys.argv[1:] == ["verify"]:
        content = (dist / "SHA256SUMS.txt").read_text()
        match = re.search(r"-from-([0-9.]+)-to-", content)
        if not match or manifest(dist, match[1], target) != content:
            sys.exit("缺少完整的三端全量包、增量包或摘要不一致。")
    else:
        sys.exit("请指定 base、finish 或 verify。")
