"""Access shared headset storage through one bound ADB transport."""
import hashlib
import json
import subprocess
import os
from pathlib import Path
import shlex
import shutil
import stat
import tempfile
import tarfile
import uuid
import zipfile

WINDOWS = os.name == "nt"

ERRORS = {
    "copy": "复制失败，请检查权限、空间或目标目录。",
    "move": "无法移动，请检查源文件和目标文件夹权限。",
    "directory": "无法打开该目录，请刷新文件列表。",
    "link": "该路径包含符号链接，操作已停止。",
    "exists": "已有同名文件或文件夹，请更换名称。",
    "file": "该文件已移动或无法读取，请刷新文件列表。",
    "delete": "删除失败，只能删除文件和空文件夹。",
    "mkdir": "无法新建文件夹，请检查存储空间和权限。",
    "upload": "上传未完成，请检查连接和头显剩余空间。",
    "upload-stage": "上传未完成，无法在目标文件夹内创建临时文件，请检查目录写入权限和存储空间。",
    "upload-write": "上传未完成，写入头显临时文件失败，请检查连接和存储空间。",
    "upload-size": "上传未完成，头显接收的文件字节数与本地不一致，请检查连接后重试。",
    "upload-stat": "上传未完成，无法核验头显临时文件大小，请检查存储权限。",
    "upload-hash": "上传未完成，头显接收的文件内容校验失败，请重新选择文件后重试。",
    "upload-commit": "上传未完成，无法写入目标文件，请检查目录写入权限。",
    "download": "下载未完成，请检查连接和文件权限。",
}

SCRIPT = r"""
fail() { printf 'linkdesk-files:%s\n' "$1" >&2; exit 1; }
action=$1
path=$2
length=$3
unset CDPATH
storage=$5
[ -n "$storage" ] || storage=/sdcard
cd -P "$storage" 2>/dev/null || fail directory
root=$PWD
if [ "$action" = list ] || [ "$action" = tree ]; then
    parent=$path
else
    parent=
    case "$path" in */*) parent=${path%/*} ;; esac
fi
if [ -n "$parent" ]; then
    cd -P "./$parent" 2>/dev/null || fail directory
    [ "$PWD" = "$root/$parent" ] || fail link
fi
item=./${path##*/}
case "$action" in
    list|tree)
        [ -r . ] || fail directory
        stamp=$(toybox find . -maxdepth 0 -printf '%T@' 2>/dev/null) || stamp=
        case "$stamp" in ''|*[!0-9.]*) stamp= ;; esac
        if [ -n "$stamp" ]; then
            toybox find . -mindepth 1 -maxdepth 1 \
                \( -type d -printf 'd\000%f\0000\000' -o -type f -printf 'f\0%f\0%s:%T@\0' \) || fail directory
            exit 0
        fi
        # On older headsets stat has no find -printf equivalent. Keep names
        # in positional arguments (they can contain newlines), read only sizes.
        list_batch() {
            if sizes=$(stat -c %s:%Y "$@" 2>/dev/null); then
                for file do
                    IFS= read -r size || fail directory
                    printf 'f\0%s\0%s\0' "${file#./}" "$size"
                done <<SIZES
$sizes
SIZES
            else
                # A disappearing file must not shift sizes onto other names.
                for file do
                    size=$(stat -c %s:%Y "$file" 2>/dev/null) || continue
                    printf 'f\0%s\0%s\0' "${file#./}" "$size"
                done
            fi
        }
        set --
        for entry in ./* ./.[!.]* ./..?*; do
            [ ! -L "$entry" ] || continue
            if [ -d "$entry" ]; then
                printf 'd\0%s\0%s\0' "${entry#./}" 0
            elif [ -f "$entry" ]; then
                if [ "$action" = tree ]; then
                    printf 'f\0%s\0%s\0' "${entry#./}" 0
                else
                    set -- "$@" "$entry"
                    if [ "$#" -eq 64 ]; then list_batch "$@"; set --; fi
                fi
            fi
        done
        if [ "$#" -gt 0 ]; then list_batch "$@"; fi
        ;;
    move|copy)
        [ ! -L "$item" ] || fail link
        [ -f "$item" ] || [ -d "$item" ] || fail move
        src=$PWD/${path##*/}
        cd -P "$root" || fail directory
        if [ -n "$4" ]; then
            cd -P "./$4" 2>/dev/null || fail directory
            [ "$PWD" = "$root/$4" ] || fail link
        fi
        if [ -e "$item" ] || [ -L "$item" ]; then fail exists; fi
        if [ "$action" = copy ]; then
            case "$PWD/" in "$src/"*) fail copy ;; esac
            staged=$(mktemp -d ./.linkdesk-XXXXXXXXXX) || fail copy
            trap 'rm -rf "$staged"' EXIT
            trap 'exit 1' HUP INT TERM
            cp -RP "$src" "$staged/data" 2>/dev/null || fail copy
            mv -nT "$staged/data" "$item" 2>/dev/null || fail copy
            [ ! -e "$staged/data" ] || fail exists
            exit 0
        fi
        mv -nT "$src" "$item" 2>/dev/null || fail move
        [ ! -e "$src" ] && [ -e "$item" ] || fail move
        ;;
    mkdir|upload)
        if [ -e "$item" ] || [ -L "$item" ]; then fail exists; fi
        if [ "$action" = mkdir ]; then
            mkdir "$item" 2>/dev/null || fail mkdir
            exit 0
        fi
        staged=$(mktemp ./.linkdesk-XXXXXXXXXX 2>/dev/null) || fail upload-stage
        trap 'rm -f "$staged"' EXIT
        trap 'exit 1' HUP INT TERM
        cat > "$staged" || fail upload-write
        size=$(stat -c %s "$staged" 2>/dev/null) || fail upload-stat
        [ "$size" = "$length" ] || fail upload-size
        mv -nT "$staged" "$item" 2>/dev/null || fail upload-commit
        [ ! -e "$staged" ] || fail exists
        ;;
    upload-reserve|upload-commit|upload-abort)
        staged=./$4
        payload=$staged/payload
        if [ "$action" = upload-reserve ]; then
            if [ -e "$item" ] || [ -L "$item" ]; then fail exists; fi
            mkdir "$staged" 2>/dev/null || fail upload-stage
            exit 0
        fi
        if [ ! -e "$staged" ] && [ ! -L "$staged" ] && [ "$action" = upload-abort ]; then exit 0; fi
        [ ! -L "$staged" ] && [ -d "$staged" ] || fail link
        if [ "$action" = upload-abort ]; then
            if [ -f "$payload" ] || [ -L "$payload" ]; then rm -f "$payload" || fail upload-write; fi
            rmdir "$staged" 2>/dev/null || fail upload-write
            exit 0
        fi
        [ ! -L "$payload" ] && [ -f "$payload" ] || fail upload-stat
        size=$(stat -c %s "$payload" 2>/dev/null) || fail upload-stat
        [ "$size" = "$length" ] || fail upload-size
        digest=$(sha256sum "$payload" 2>/dev/null) || fail upload-stat
        [ "${digest%% *}" = "$6" ] || fail upload-hash
        if [ -e "$item" ] || [ -L "$item" ]; then fail exists; fi
        mv -nT "$payload" "$item" 2>/dev/null || fail upload-commit
        [ ! -e "$payload" ] || fail exists
        rmdir "$staged" 2>/dev/null || :
        ;;
    archive)
        [ ! -L "$item" ] || fail link
        [ -d "$item" ] || fail directory
        tar -cf - "$item" || fail download
        ;;
    remove-file|remove-folder)
        [ ! -L "$item" ] || fail link
        if [ "$action" = remove-folder ]; then
            [ -d "$item" ] && rm -r "$item" 2>/dev/null || fail delete
        else
            [ -f "$item" ] && rm "$item" 2>/dev/null || fail delete
        fi
        ;;
    download|delete)
        [ ! -L "$item" ] || fail link
        if [ "$action" = download ]; then
            [ -f "$item" ] || fail file
            cat "$item" || fail download
        elif [ -f "$item" ]; then
            rm "$item" 2>/dev/null || fail delete
        elif [ -d "$item" ]; then
            rmdir "$item" 2>/dev/null || fail delete
        else
            fail delete
        fi
        ;;
esac
"""


def remote_error(output):
    return next((ERRORS[line.removeprefix("linkdesk-files:")]
                 for line in reversed(output.splitlines())
                 if line.startswith("linkdesk-files:") and line.removeprefix("linkdesk-files:") in ERRORS),
                None)


def list_items(output):
    if not output:
        return []
    fields = output.split("\0")
    if fields[-1] or (len(fields) - 1) % 3:
        raise RuntimeError("读取文件列表失败，请刷新后重试。")
    items = []
    for kind, name, size in zip(fields[0:-1:3], fields[1::3], fields[2::3]):
        size, _, mtime = size.partition(":")
        if kind not in ("d", "f") or not name or not size.isascii() or not size.isdecimal():
            raise RuntimeError("读取文件列表失败，请刷新后重试。")
        items.append(dict(name=name, dir=kind == "d", size=int(size)))
        if mtime and mtime.isascii() and mtime.replace(".", "", 1).isdecimal():
            items[-1]["mtime"] = mtime
    return sorted(items, key=lambda item: (not item["dir"], item["name"].casefold(), item["name"]))


def validate_path(path):
    if "\0" in path or (path and any(part in ("", ".", "..") for part in path.split("/"))):
        raise RuntimeError("头显文件路径无效。")


def zip_folder(stream, destination, root):
    # Stream regular entries into ZIP without extracting remote paths on the PC.
    with tarfile.open(fileobj=stream, mode="r|") as source, \
            zipfile.ZipFile(destination, "w", zipfile.ZIP_DEFLATED, compresslevel=3) as archive:
        for member in source:
            name = member.name.removeprefix("./")
            validate_path(name)
            if (name.split("/")[0] != root or "\\" in name or ":" in name
                    or not (member.isdir() or member.isfile())):
                raise RuntimeError("目录含链接或不支持的路径，已停止下载。")
            if member.isdir():
                archive.writestr(name + "/", b"")
            else:
                with source.extractfile(member) as src, archive.open(name, "w", force_zip64=member.size >= 2**31) as dst:
                    shutil.copyfileobj(src, dst, 1024 * 1024)
        if not archive.filelist:
            raise RuntimeError("未收到文件夹内容，请重试。")


def upload_tree(adb, root, local, storage):
    # Check every source before creating the top-level directory.
    entries = []
    for source in local.rglob("*"):
        mode = source.lstat().st_mode
        if not (stat.S_ISREG(mode) or stat.S_ISDIR(mode)) or getattr(source, "is_junction", lambda: False)():
            raise RuntimeError("文件夹中含链接或特殊文件，未上传。")
        entries.append((source, stat.S_ISDIR(mode)))
    run(adb, "mkdir", root, storage=storage)
    try:
        for source, directory in sorted(entries):
            path = root + "/" + source.relative_to(local).as_posix()
            run(adb, "mkdir" if directory else "upload", path, str(source), storage)
    except RuntimeError as exc:
        raise RuntimeError(f"上传中断，未完成项目：{source.relative_to(local).as_posix()}。已传内容保留在 {root}。{exc}") from exc


def upload_sync(adb, execute, storage, path, local, source, opened):
    # Windows ADB shell treats binary 0x1A as EOF with redirected file handles.
    # Sync reads the file directly, and the opened source supplies its expected hash.
    digest = hashlib.sha256()
    for block in iter(lambda: source.read(1024 * 1024), b""):
        digest.update(block)

    def check_source():
        current = os.stat(local, follow_symlinks=False)
        if (not os.path.samestat(opened, current) or current.st_size != opened.st_size
                or current.st_mtime_ns != opened.st_mtime_ns):
            raise RuntimeError("本地文件已变化，请重新选择。")

    check_source()
    staged = ".linkdesk-" + uuid.uuid4().hex
    parent = path.rpartition("/")[0]
    remote = "/".join(part for part in (storage, parent, staged, "payload") if part)
    execute(operation="upload-reserve", argument=staged, timeout=30)
    try:
        try:
            adb("push", "-Z", str(local), remote, verify=True, timeout=7200)
        except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
            # The ADB error may include the user's full local filename.
            if str(exc) in ("已取消安装。", "头显已切换，操作已停止。", "头显已撤销本机配对，请通过 USB 重新配对。",
                            "重连后头显已变化，操作已停止。", "设备未授权写入该目录。", "头显空间不足。"):
                raise RuntimeError(str(exc)) from None
            raise RuntimeError("上传未完成，文件同步传输失败，请检查连接、目录权限和存储空间。") from None
        check_source()
        execute(operation="upload-commit", argument=staged, length=opened.st_size,
                digest=digest.hexdigest(), timeout=7200)
    finally:
        try:
            execute(operation="upload-abort", argument=staged, timeout=30)
        except (RuntimeError, OSError, subprocess.SubprocessError):
            pass


def _batch(adb, action, selection, local, storage):
    invalid = "选择列表已失效，请重新选择。"
    try:
        rows = json.loads(selection)
    except ValueError as exc:
        raise RuntimeError(invalid) from exc
    if not isinstance(rows, list) or not rows:
        raise RuntimeError(invalid)
    parents, paths = set(), set()
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("dir"), bool):
            raise RuntimeError(invalid)
        path = row.get("path")
        if not isinstance(path, str) or not path or path in paths:
            raise RuntimeError(invalid)
        validate_path(path)
        parents.add(path.rpartition("/")[0])
        paths.add(path)
    if len(parents) != 1:
        raise RuntimeError(invalid)
    download = action == "batch-download"
    if download and (not local or not Path(local).is_dir()):
        raise RuntimeError("请选择本地保存目录。")
    succeeded = 0
    for row in rows:
        path, folder = row["path"], row["dir"]
        if download:
            name = path.rsplit("/", 1)[-1] + (".zip" if folder else "")
            if os.name == "nt" and (any(c in name for c in '\\/:*?"<>|') or
                                    name.endswith((" ", ".")) or Path(name).is_reserved()):
                continue
            output = Path(local) / name
            verb = "archive" if folder else "download"
        else:
            output = ""
            verb = "remove-folder" if folder else "remove-file"
        try:
            _run(adb, verb, path, output, storage)
        except (RuntimeError, OSError, subprocess.SubprocessError):
            continue
        succeeded += 1
    return {"succeeded": succeeded, "failed": len(rows) - succeeded}


def run(adb, action, path, local="", storage="/sdcard"):
    if action in ("batch-download", "batch-delete"):
        return _batch(adb, action, path, local, storage)
    if action in ("remove-folder", "remove-file"):
        raise RuntimeError("无法识别文件操作。")
    return _run(adb, action, path, local, storage)


def _run(adb, action, path, local, storage):
    if action not in ("list", "tree", "upload", "download", "delete", "mkdir", "move", "copy", "archive", "remove-file", "remove-folder"):
        raise RuntimeError("无法识别文件操作。")
    validate_path(path)
    if "\0" in storage or not storage.startswith("/") or any(part in ("", ".", "..") for part in storage.split("/")[1:]):
        raise RuntimeError("存储目标无效，请刷新存储列表。")
    if action in ("move", "copy"):
        validate_path(local)
        if local == path or local.startswith(path + "/"):
            raise RuntimeError("不能移动或复制到自身或其子文件夹。")
        if local == path.rpartition("/")[0]:
            raise RuntimeError("目标与当前位置相同。")
    if not path and action not in ("list", "tree"):
        raise RuntimeError("请选择共享存储中的文件或文件夹。")
    if action in ("upload", "download", "archive") and not local:
        raise RuntimeError("请选择本地文件路径。")

    def execute(*, length=0, operation=action, argument=None, digest=None, **streams):
        arguments = ("sh", "-c", SCRIPT, "linkdesk-files", operation, path, str(length),
                     argument if argument is not None else local if action in ("move", "copy") else "")
        if storage != "/sdcard" or digest is not None:
            arguments += (storage,)
        if digest is not None:
            arguments += (digest,)
        command = shlex.join(arguments)
        return adb("shell", "-T", command, verify=True, **streams)

    if action in ("list", "tree"):
        items = list_items(execute(timeout=30))
        if action == "tree":
            for item in items:
                del item["size"]
                item.pop("mtime", None)
        return {"items": items}
    if action == "upload":
        try:
            path_info = os.stat(local, follow_symlinks=False)
            if stat.S_ISDIR(path_info.st_mode) and not getattr(Path(local), "is_junction", lambda: False)():
                upload_tree(adb, path, Path(local), storage)
                return {}
            if not stat.S_ISREG(path_info.st_mode):
                raise RuntimeError("请选择本地普通文件。")
            with open(local, "rb") as source:
                opened = os.fstat(source.fileno())
                if not os.path.samestat(path_info, opened):
                    raise RuntimeError("本地文件已变化，请重新选择。")
                if WINDOWS:
                    upload_sync(adb, execute, storage, path, local, source, opened)
                else:
                    execute(timeout=3600, length=opened.st_size, source=source)
        except (OSError, ValueError) as exc:
            raise RuntimeError("无法读取本地文件，请检查文件和权限。") from exc
    elif action in ("download", "archive"):
        target = Path(local)
        try:
            if os.path.lexists(target):
                raise FileExistsError(local)
            with tempfile.TemporaryFile(dir=target.parent) as temporary:
                execute(timeout=3600, destination=temporary)
                temporary.seek(0)
                created = None
                try:
                    with target.open("xb") as destination:
                        created = os.fstat(destination.fileno())
                        if action == "archive":
                            zip_folder(temporary, destination, path.rsplit("/", 1)[-1])
                        else:
                            shutil.copyfileobj(temporary, destination)
                except Exception:
                    if created is not None:
                        try:
                            if os.path.samestat(created, target.lstat()):
                                target.unlink()
                        except FileNotFoundError:
                            pass
                    raise
        except (tarfile.TarError, zipfile.LargeZipFile) as exc:
            raise RuntimeError("文件夹数据不完整，无法生成压缩包。") from exc
        except FileExistsError as exc:
            raise RuntimeError("本地已有同名文件或文件夹，请更换保存位置。") from exc
        except (OSError, ValueError) as exc:
            raise RuntimeError("无法保存到本地，请检查存储空间和目录权限。") from exc
    else:
        execute(timeout=3600 if action in ("copy", "remove-folder") else 30)
    return {}
