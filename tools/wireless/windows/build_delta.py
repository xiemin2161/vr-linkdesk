"""Build an NSIS updater from two staged VR LinkDesk Windows payloads."""
from hashlib import file_digest
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from updater import VERSION

SOURCE = Path(__file__).resolve().parent
ROOT = SOURCE.parents[2]
WORK = ROOT / ".codex/work/win-pico"


def digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def inventory(root, version):
    if (root / "runtime/VERSION").read_text().strip() != version:
        raise ValueError("安装文件与指定版本不一致。")
    entries = {}
    names = set()
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise ValueError("安装文件不能包含符号链接。")
        if not path.is_file():
            continue
        name = str(path.relative_to(root).as_posix())
        if (name.casefold() in names or any(c in name for c in '\\:*?"<>|$\r\n')
                or name.casefold() == 'uninstall.exe'):
            raise ValueError(f"安装文件名无效或重复：{name}")
        names.add(name.casefold())
        entries[name] = digest(path)
    return entries


def build(base, target, before, after, output, work=WORK):
    if not all(VERSION.fullmatch(v) for v in (base, target)) or (
            tuple(map(int, base.split("."))) >= tuple(map(int, target.split(".")))):
        raise ValueError("增量更新的起始版本必须低于目标版本。")
    if output.exists():
        raise FileExistsError("该版本的增量包已存在。")
    old, new = inventory(before, base), inventory(after, target)
    with TemporaryDirectory(dir=work, prefix="delta-") as directory:
        stage = Path(directory)
        files = stage / "files"
        manifest = stage / "uninstall.nsh"
        header = stage / "entries.h"
        with header.open("w", encoding="utf-8") as out:
            for key in sorted(old.keys() | new.keys(), key=lambda k: (k == "runtime/VERSION", k)):
                if old.get(key) != new.get(key) and key in new:
                    path = files / key
                    path.parent.mkdir(parents=True, exist_ok=True)
                    os.link(after / key, path)
                path_literal = json.dumps(key.replace("/", "\\"), ensure_ascii=False)
                print(f'{{L{path_literal}, "{old.get(key, "")}", "{new.get(key, "")}"}},', file=out)
        with manifest.open("w", encoding="utf-8-sig") as out:
            for path in sorted(after.rglob("*"), reverse=True):
                verb = "RMDir" if path.is_dir() else "Delete"
                name = str(path.relative_to(after)).replace("/", "\\").replace("$", "$$")
                print(f'{verb} "$INSTDIR\\{name}"', file=out)
        helper = stage / "apply.exe"
        env = dict(os.environ, ZIG_GLOBAL_CACHE_DIR=str(work / "global"),
                   ZIG_LOCAL_CACHE_DIR=str(work / "local"), TMPDIR=str(work))
        subprocess.run([work / "ziglang/zig", "cc", "-target", "x86_64-windows-gnu", "-Os",
                        "-Wl,--subsystem,windows", "-I", stage, SOURCE / "delta.c",
                        "-lshell32", "-ladvapi32", "-o", helper], env=env, check=True)
        artifact = stage / output.name
        subprocess.run(["makensis", "-V2", "-INPUTCHARSET", "UTF8", f"-DVERSION={target}",
                        f"-DBASE={base}", f"-DOUTPUT={artifact}", f"-DPAYLOAD={after}",
                        f"-DMANIFEST={manifest}", f"-DCLOSEHELPER={work / 'close_running.exe'}",
                        f"-DDELTA={files}", f"-DAPPLY={helper}", SOURCE / "setup.nsi"], check=True)
        artifact.rename(output)


if __name__ == "__main__":
    base, = sys.argv[1:]
    target = (ROOT / "VERSION").read_text().strip()
    output = ROOT / "dist" / f"VR-LinkDesk-Windows-x64-from-{base}-to-{target}-Delta.exe"
    build(base, target, WORK / f"payload-{base}", WORK / f"payload-{target}", output)
    print(digest(output), output.name)
