"""Build a file-level delta or reconstruct a signed Mac app in a fresh directory."""
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import zipfile

APP = "VR LinkDesk.app"
LIMIT = 2 * 1024**3
BLOCK = 64 * 1024


def require(condition):
    if not condition:
        raise ValueError("增量包与当前应用不匹配或文件已损坏。")


def version(app):
    with (app / "Contents/Info.plist").open("rb") as stream:
        info = plistlib.load(stream)
    require(info["CFBundleIdentifier"] == "com.picoforge.wireless")
    value = info["CFBundleShortVersionString"]
    require(re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", value))
    return value


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def sign_check(app, requirement=None):
    args = ["/usr/bin/codesign", "--verify", "--deep", "--strict", "--all-architectures"]
    if requirement:
        args.append("-R=" + requirement)
    subprocess.run([*args, app], check=True, stderr=subprocess.DEVNULL)


def designated(app):
    output = subprocess.check_output(["/usr/bin/codesign", "-dr", "-", app],
                                     stderr=subprocess.STDOUT, text=True)
    return next(line.removeprefix("designated => ") for line in output.splitlines()
                if line.startswith("designated => "))


def make_patch(old, new, output):
    source, target = version(old), version(new)
    require(tuple(map(int, source.split("."))) < tuple(map(int, target.split("."))))
    files, links, directories, blocks = {}, {}, [], {}
    with zipfile.ZipFile(output, "x", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("__main__.py", Path(__file__).read_bytes())
        for path in sorted(new.rglob("*")):
            name = path.relative_to(new).as_posix()
            mode = path.lstat().st_mode
            if stat.S_ISLNK(mode):
                links[name] = os.readlink(path)
            elif stat.S_ISDIR(mode):
                directories.append(name)
            else:
                require(stat.S_ISREG(mode))
                previous = old / name
                sha = digest(path)
                files[name] = [sha, stat.S_IMODE(mode)]
                if previous.is_file() and digest(previous) == sha:
                    continue
                size = path.stat().st_size
                if size >= 1024**2 and previous.is_file() and not previous.is_symlink():
                    # Re-signing a runtime can change only a few blocks of a large binary.
                    offsets = []
                    with previous.open("rb") as before, path.open("rb") as after, \
                            archive.open("blocks/" + name, "w") as changes:
                        for offset in range(0, size, BLOCK):
                            data = after.read(BLOCK)
                            if data != before.read(BLOCK):
                                offsets.append(offset)
                                changes.write(data)
                    blocks[name] = [size, offsets]
                else:
                    archive.write(path, "data/" + name)
        archive.writestr("manifest.json", json.dumps(dict(format=1, source=source,
                         target=target, files=files, links=links, directories=directories, blocks=blocks)))


def safe_path(root, name):
    require(isinstance(name, str) and (name.startswith("Contents/") or name == "Contents"))
    require(all(part not in ("", ".", "..") for part in name.split("/")))
    return root / name


def reconstruct(old, patch, target, app):
    app = app.parent.resolve(strict=True) / app.name
    with zipfile.ZipFile(patch) as archive:
        require(archive.getinfo("manifest.json").file_size < 8 * 1024**2)
        manifest = json.loads(archive.read("manifest.json"))
        source = version(old)
        require(manifest["format"] == 1 and manifest["source"] == source
                and manifest["target"] == target and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", target)
                and tuple(map(int, source.split("."))) < tuple(map(int, target.split("."))))
        require(len(archive.namelist()) == len(set(archive.namelist())))
        app.mkdir(mode=0o755)
        for name in manifest["directories"]:
            safe_path(app, name).mkdir()
        remaining = LIMIT
        for name, (sha, mode) in manifest["files"].items():
            path = safe_path(app, name)
            require(isinstance(mode, int) and 0 <= mode <= 0o777)
            try:
                info = archive.getinfo("data/" + name)
            except KeyError:
                base = safe_path(old, name)
                require(base.resolve(strict=True).is_relative_to(old.resolve())
                        and stat.S_ISREG(base.lstat().st_mode))
                size = base.stat().st_size
                if name in manifest["blocks"]:
                    size, offsets = manifest["blocks"][name]
                    require(isinstance(size, int) and 0 < size <= remaining)
                    require(all(isinstance(i, int) and 0 <= i < size and i % BLOCK == 0 for i in offsets))
                    require(offsets == sorted(set(offsets)))
                    changed = set(offsets)
                    with base.open("rb") as before, archive.open("blocks/" + name) as changes, path.open("xb") as output:
                        for offset in range(0, size, BLOCK):
                            count = min(BLOCK, size - offset)
                            if offset in changed:
                                data = changes.read(count)
                            else:
                                before.seek(offset)
                                data = before.read(count)
                            require(len(data) == count)
                            output.write(data)
                        require(not changes.read(1))
                    remaining -= size
                    require(digest(path) == sha)
                    path.chmod(mode)
                    continue
                source_file = base.open("rb")
            else:
                size, source_file = info.file_size, archive.open(info)
            with source_file, path.open("xb") as output:
                remaining -= size
                require(remaining >= 0)
                shutil.copyfileobj(source_file, output)
            require(digest(path) == sha)
            path.chmod(mode)
        # Create links only after all writes. Never traverse a link from the archive.
        for name, link in manifest["links"].items():
            path = safe_path(app, name)
            require(not os.path.isabs(link) and path.parent.resolve() == path.parent
                    and (path.parent / link).resolve().is_relative_to(app))
            path.symlink_to(link)
        require(version(app) == target)


def build(source, target, destination):
    apps = {}
    for base in Path(".codex/work/wifi-install").glob("package.*/verified-payload"):
        if (base / "Contents/Info.plist").exists():
            try:
                v = version(base)
            except (ValueError, KeyError, OSError):
                continue
            if v in {source, target}:
                apps.setdefault(v, []).append(base)
    old, new = (max(apps[v], key=lambda p: p.stat().st_mtime_ns) for v in (source, target))
    sign_check(old)
    requirement = designated(old)
    sign_check(new, requirement)
    filename = f"VR-LinkDesk-macOS-arm64-from-{source}-to-{target}-Delta.zip"
    output = Path(destination) / filename
    require(not output.exists())
    with tempfile.TemporaryDirectory(dir=new.parent) as folder:
        patch = Path(folder) / filename
        make_patch(old, new, patch)
        app = Path(folder) / APP
        reconstruct(old, patch, target, app)
        sign_check(app, requirement)
        patch.rename(output)
    print(filename, output.stat().st_size, digest(output))


def manual():
    old = Path("/Applications") / APP
    patch = Path(sys.argv[0]).resolve()
    sign_check(old)
    with zipfile.ZipFile(patch) as archive:
        require(archive.getinfo("manifest.json").file_size < 8 * 1024**2)
        target = json.loads(archive.read("manifest.json"))["target"]
    directory = Path(tempfile.mkdtemp(prefix="VR-LinkDesk-", dir=patch.parent))
    try:
        reconstruct(old, patch, target, directory / APP)
        sign_check(directory / APP, designated(old))
    except Exception:
        shutil.rmtree(directory)
        raise
    print(f"已验证新版应用。请退出 VR LinkDesk，将 {directory / APP} 拖入「应用程序」。")
    subprocess.run(["/usr/bin/open", directory])


if __name__ == "__main__":
    try:
        if sys.argv[1:2] == ["build"]:
            build(*sys.argv[2:])
        elif sys.argv[1:2] == ["apply"]:
            _, _, old, patch, target, app = sys.argv
            reconstruct(Path(old), Path(patch), target, Path(app))
        else:
            manual()
    except Exception:
        sys.exit("无法完成增量更新，请核对起始版本、安装完整性及可用空间。")
