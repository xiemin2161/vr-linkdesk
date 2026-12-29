"""One verified headset per operation. No global ADB selection or shell on host."""
import base64
from contextlib import contextmanager
import hashlib
import json
import uuid
from pathlib import Path
import re
import shlex
import signal
import subprocess
import sys
import threading
import time

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import wireless as w
import task_events as events
import device_files
import cleanup
from packages import AwaitOutput


def bind(token=None, cancelled=lambda: False):
    try:
        key, model, server, target = w.run("target")
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError("ADB 服务中断，请重新连接头显。") from exc
    if token is not None and (not token or token != key):
        raise RuntimeError("目标头显已变化，请重新选择文件。")
    command = [str(Path(__file__).with_name("adb.exe")) if w.windows else "adb"]
    if server is not None:
        command += ["-P", str(server)]
    command += ["-s", target]
    wireless_transport = not w.possible_usb(target)

    def check_revocation():
        if wireless_transport and (w.pairing_revoked(key) or w.legacy_revocation_unbound()):
            raise RuntimeError(w.REVOKED_PAIRING)

    def invoke(*args, timeout=120, progress=None, verify=False, source=None, destination=None):
        check_revocation()
        cleanup = args[:2] == ("shell", "rm")
        if not cleanup and cancelled():
            raise RuntimeError("已取消安装。")
        if verify or cleanup or args[0] in ("install", "push", "uninstall", "install-multiple") or args[:2] in (("shell", "mv"), ("shell", "mkdir")) or args[:3] == ("shell", "pm", "path"):
            if w.identity(target, server)[0] != key:
                raise RuntimeError("头显已切换，操作已停止。")
        output = bytearray()
        binary_output = args[:2] in (("exec-out", "screencap"), ("exec-out", "cat"))
        def drain():
            stream = p.stdout if destination is None else p.stderr
            for data in iter(lambda: stream.read1(8192), b""):
                output.extend(data)
                if progress:
                    matches = re.findall(rb'([0-9]{1,3})%',data)
                    if matches:
                        progress(min(100,int(matches[-1])))
        with subprocess.Popen(command + list(map(str,args)),
                              stdout=subprocess.PIPE if destination is None else destination,
                              stderr=subprocess.STDOUT if destination is None else subprocess.PIPE,
                              stdin=subprocess.DEVNULL if source is None else source,
                              creationflags=0x08000000 if w.windows else 0) as p:
            reader = threading.Thread(target=drain, daemon=True)
            reader.start()
            end = time.monotonic() + (timeout or 3600)
            try:
                while p.poll() is None:
                    check_revocation()
                    if not cleanup and cancelled():
                        raise RuntimeError("已取消安装。")
                    if time.monotonic() > end:
                        raise TimeoutError("设备操作超时，请检查连接。")
                    try:
                        p.wait(timeout=.08)
                    except subprocess.TimeoutExpired:
                        pass
            finally:
                if p.poll() is None:
                    p.kill()
                p.wait()
                reader.join()
        result = bytes(output) if binary_output else output.decode("utf-8", errors="replace").strip()
        if p.returncode or (not verify and isinstance(result, str) and result.startswith("Failure [")):
            if verify:
                error = device_files.remote_error(result if isinstance(result, str) else "")
                if error:
                    raise RuntimeError(error)
            error_text = result if isinstance(result, str) else result.decode("utf-8", errors="replace")
            for code, reason in (("UPDATE_INCOMPATIBLE","签名不一致，已保留原应用。"),
                                 ("VERSION_DOWNGRADE","版本低于已安装版本。"),
                                 ("INSUFFICIENT_STORAGE","头显空间不足。"),
                                 ("Permission denied","设备未授权写入该目录。"),
                                 ("NO_MATCHING_ABIS","处理器架构不兼容。")):
                if code in error_text:
                    raise RuntimeError(reason)
            if any(msg in error_text.lower() for msg in ("offline", "closed", "not found", "disconnected",
                    "connection reset", "broken pipe", "protocol fault", "cannot connect", "no devices")):
                raise ConnectionError("ADB 连接中断")
            raise RuntimeError("设备操作失败，请检查连接、存储空间和应用权限。")
        return result

    def adb(*args, timeout=120, progress=None, **streams):
        listing = args[0] == "shell" and args[1].startswith("if [ -d /sdcard/Android/obb/")
        retryable = (listing or args[0] == "push" or args[:2] in
                     (("shell", "sha256sum"), ("shell", "df"), ("shell", "mkdir")))
        try:
            return invoke(*args, timeout=timeout, progress=progress, **streams)
        except (OSError, subprocess.SubprocessError) as exc:
            if cancelled():
                raise RuntimeError("已取消安装。") from exc
            if retryable and re.fullmatch(r"[0-9.]+:[0-9]+", target):
                try:
                    with w.auto_lock(key):
                        check_revocation()
                        w.via(server, "connect", target)
                    if w.identity(target, server)[0] != key:
                        raise RuntimeError("重连后头显已变化，操作已停止。")
                    w.require_wireless_pairing(key, server, target)
                    return invoke(*args, timeout=timeout, progress=progress, **streams)
                except (OSError, subprocess.SubprocessError):
                    pass
            if args[0] == "install":
                raise RuntimeError("安装时 ADB 连接中断，请重连并刷新应用列表确认安装结果。") from exc
            raise RuntimeError("ADB 连接中断，请重连同一头显后重新选择文件。") from exc

    return key, "quest" if "quest" in model.lower() else "pico", adb


_SLEEP_KEY = "vr_linkdesk_sleep_seconds"
_SLEEP_LEVELS = ("10", "30", "60", "300")
_SETTINGS_PACKAGE = "com.picovr.settings"


def _sleep_controls(snapshot, seconds, current="-1"):
    """Match the timeout selector or its exact, fully populated system menu."""
    if not snapshot.get("ok") or snapshot.get("truncated") or snapshot.get("packageName") != _SETTINGS_PACKAGE:
        return None
    nodes = {n["id"]: n for n in snapshot["nodes"]
             if n.get("visibleToUser") and n.get("packageName") == _SETTINGS_PACKAGE}
    selectors = [n for n in nodes.values() if n.get("viewIdResourceName") == "settings_auto_sleep"]
    if len(selectors) != 1:
        return None
    selector = selectors[0]
    labels = {"10":"10秒", "30":"30秒", "60":"1分钟", "300":"5分钟"}
    expected = set(labels.values()) | {"永不"}
    groups = {}
    for node in nodes.values():
        label = "".join((node.get("text") or "").split())
        parent = nodes.get(node.get("parentNodeId"))
        if label not in expected or not parent or not parent.get("clickable"):
            continue
        if parent["windowId"] != selector["windowId"]:
            if node.get("windowId") != parent["windowId"]:
                return None
            groups.setdefault((parent["windowId"], parent.get("parentNodeId")), []).append((label, parent))
    if not any(n.get("windowId") == selector["windowId"] and n.get("parentNodeId") == selector["id"] and "".join((n.get("text") or "").split()) == labels.get(current, "永不") for n in nodes.values()):
        return None
    if not groups:
        control = selector
    elif len(groups) == 1:
        items = next(iter(groups.values()))
        if len(items) != len(expected) or set(dict(items)) != expected:
            return None
        control = dict(items)[labels[seconds]]
    else:
        return None
    if (control.get("enabled") and control.get("clickable")
            and any(a.get("id") == 16 for a in control.get("actions", ()))
            and re.fullmatch(r"n_[a-zA-Z0-9_-]+", control["id"])):
        return control["id"], control != selector
    return None


def _restore_sleep_menu(adb, seconds, current="-1"):
    # PICO OS 6.3.1 opens Settings instead of applying a finite timeout.
    # Use the ROM's spatial accessibility nodes, never screen coordinates.
    opened = False
    for _ in range(4):
        raw = adb("shell", "uiautomator", "spatial", "snapshot", "--package", _SETTINGS_PACKAGE,
                  verify=True, timeout=9)
        try:
            target = _sleep_controls(json.loads(raw), seconds, current)
        except (ValueError, KeyError, TypeError, AttributeError):
            return False
        if not target or (opened and not target[1]):
            time.sleep(.3)
            continue
        node, option = target
        if adb("shell", "getprop", "persist.psensor.screenoff.delay", timeout=6) != current:
            return False
        raw = adb("shell", "uiautomator", "spatial", "action", "--package", _SETTINGS_PACKAGE,
                  "--node-id", node, "--action-id", "16", verify=True, timeout=9)
        try:
            if not json.loads(raw).get("ok"):
                return False
        except (ValueError, AttributeError):
            return False
        if option:
            return True
        opened = True
        time.sleep(.3)
    return False


def test_awake(token, action):
    """Keep the original timeout on the headset so either desktop can restore it."""
    if not token or action not in ("on", "off", "status"):
        raise RuntimeError("请选择头显和有效的测试状态。")
    _, kind, adb = bind(token)
    function = "com.pico.assistant.base.intent.actions.SystemControlSetScreenTimeoutImpl#set_screen_timeout"
    unsupported = dict(supported=False, enabled=False, message="当前头显不支持测试常亮。")
    if kind != "pico":
        return unsupported
    probe = ("dumpsys app_function | grep -F " + shlex.quote(function)
             + " >/dev/null && getprop persist.psensor.screenoff.delay && echo supported || echo unavailable")
    def read():
        raw = adb("shell", probe, verify=True, timeout=8).splitlines()
        if not raw or raw[-1] != "supported":
            return None
        value = raw[0] if len(raw) > 1 else ""
        if value not in ("", "-1", *_SLEEP_LEVELS):
            raise RuntimeError("无法识别头显自动熄屏时间，请在头显设置中确认。")
        return value

    current = read()
    if current is None:
        return unsupported
    if not current:
        raise RuntimeError("未读到原息屏时间，已保留头显设置。")
    if action == "status":
        return dict(supported=True, enabled=current == "-1", message="")
    enable = action == "on"
    if enable and current != "-1":
        adb("shell", "settings", "put", "global", _SLEEP_KEY, current, verify=True, timeout=6)
        if adb("shell", "settings", "get", "global", _SLEEP_KEY, timeout=6) != current:
            raise RuntimeError("未能保存原息屏时间，测试常亮未开启。")
    if not enable and current == "-1":
        original = adb("shell", "settings", "get", "global", _SLEEP_KEY, timeout=6)
        if original not in _SLEEP_LEVELS:
            raise RuntimeError("没有可核验的原息屏时间，已保留原来的常亮设置。")
        adb("shell", "cmd", "power", "wakeup", verify=True, timeout=6)
    if enable != (current == "-1"):
        # Older firmware accepts status only. "on" may merely open the settings page.
        params = json.dumps({"status": "off" if enable else "on"})
        raw = adb("shell", "cmd", "app_function", "execute-app-function", "--package", "com.pico.assistant",
                  "--function", function, "--parameters", shlex.quote(params),
                  "--timeout-duration", "8", verify=True, timeout=12)
        try:
            reply = json.loads(raw)["androidAppfunctionsReturnValue"][0]
            accepted = reply["success"] == [True] and reply["code"] in ([0], [2000])
        except (ValueError, KeyError, TypeError, IndexError):
            accepted = False
        if not accepted:
            raise RuntimeError("头显未确认操作，请检查自动熄屏设置。")
    if enable:
        # Wake after changing policy so an old wear-sensor countdown cannot put it back to sleep.
        adb("shell", "cmd", "power", "wakeup", verify=True, timeout=6)
    actual = read()
    if not enable and current == "-1":
        if actual == "-1":
            _restore_sleep_menu(adb, original)
            actual = read()
        elif actual in _SLEEP_LEVELS and actual != original:
            # Some firmware selects its own default. Only act while that exact value is still selected.
            _restore_sleep_menu(adb, original, actual)
            actual = read()
        if actual != original:
            hint = ("当前为 " + actual + " 秒，请在头显设置中选回原时长。" if actual in _SLEEP_LEVELS
                    else "请刷新后再次关闭测试常亮。")
            raise RuntimeError("未确认恢复到原来的 " + original + " 秒，记录已保留。" + hint)
        adb("shell", "settings", "delete", "global", _SLEEP_KEY, verify=True, timeout=6)
    if not actual:
        raise RuntimeError("无法确认测试状态，请在头显设置中检查自动熄屏。")
    enabled = actual == "-1"
    if enable and not enabled:
        raise RuntimeError("未能开启测试常亮，请检查头显自动熄屏设置。")
    if enable:
        power = adb("shell", "dumpsys", "power", timeout=6)
        message = ("已开启测试常亮，测试结束后请关闭。" if "mWakefulness=Awake" in power
                   else "已关闭自动熄屏，尚未确认亮屏，请手动唤醒头显。")
    else:
        message = "已恢复自动熄屏（" + actual + " 秒）。"
    if current != actual:
        try:
            adb("shell", "am", "broadcast", "-n", w.COMPANION_PACKAGE + "/.WirelessHeartbeat",
                "-a", w.COMPANION_PACKAGE + ".AWAKE_CHANGED", timeout=6)
        except (OSError, RuntimeError, subprocess.SubprocessError):
            message += " 未能通知其他设备，请重新打开设备页同步。"
    return dict(supported=True, enabled=enabled, message=message)


def info():
    key, _, adb = bind()
    data = dict(token=key, battery=-1, charging=False, used=0., total=0.)
    try:
        battery = adb("shell", "dumpsys", "battery", timeout=6)
        level = re.search(r"\blevel:\s*(\d+)", battery)
        if level:
            data.update(battery=min(100,int(level[1])), charging=bool(re.search(r"\bstatus:\s*[25]\b",battery)))
    except RuntimeError:
        pass
    try:
        row = adb("shell","df","-k","/data",timeout=6).splitlines()[-1].split()
        data.update(total=int(row[1])*1024/1e9, used=int(row[2])*1024/1e9)
    except (IndexError,ValueError,RuntimeError):
        pass
    return data


def user_apps(adb):
    lines = adb("shell","pm","list","packages","-3").splitlines()
    return sorted({s[8:] for s in lines if re.fullmatch(r"package:[a-zA-Z][a-zA-Z0-9_]*(?:\.[a-zA-Z][a-zA-Z0-9_]*)+",s)})


def cache_context(adb, token):
    if adb("shell", "am", "get-current-user", verify=True).strip() != "0":
        raise RuntimeError("仅支持头显主用户。")
    rules = cleanup.run(w.folder, token, adb, "state")["protected"]
    processes = adb("shell", "ps", "-A", "-o", "UID", verify=True).split()
    if processes[:1] != ["UID"] or "0" not in processes:
        raise RuntimeError("无法核实应用运行状态。")
    return rules, set(map(int, processes[1:]))


def cache_blocked(package, row, context):
    if context is None:
        return "无法核实保护设置或运行状态"
    rules, active = context
    uid = row.get("cacheUid")
    if type(uid) is not int or not 10000 <= uid < 20000:
        return "无法核实应用身份"
    if uid in active:
        return "应用运行中，请先退出"
    if not cleanup.cache_allowed(package, dict(active=False, size=1), rules):
        return "已受保护"
    return ""


def record_application(adb, token, package):
    task = events.current()
    if task is None or task.category != "应用管理":
        return
    task.set_application(package)
    if task.application and task.application["name"] != package and task.application["name"] and task.application["icon"]:
        return
    try:
        def bounded(*args, **kwargs):
            return adb(*args, **(kwargs | {"timeout": 8}))
        text = cleanup.run_catalog(bounded, w.folder, token, package)
        for line in text.splitlines():
            if line.startswith("{"):
                row = json.loads(line)
                if row.get("package") == package:
                    task.set_application(package, row.get("name"), row.get("icon"))
                    break
    except (OSError, RuntimeError, ValueError, AttributeError, subprocess.SubprocessError):
        # Metadata is optional. Even restricted catalogs must leave device operations usable.
        pass


def deep(token, package):
    """Open a verified system page only. Never submit an action on the headset."""
    if not token or not cleanup.PACKAGE.fullmatch(package):
        raise RuntimeError("请重新选择头显和应用。")
    adb = bind(token)[2]
    if package not in user_apps(adb):
        raise RuntimeError("应用已变化，请刷新列表。")
    raw = cleanup.run_catalog(adb, w.folder, token, package)
    row = next((json.loads(line) for line in raw.splitlines() if line.startswith("{")), {})
    if row.get("package") != package or type(row.get("cacheSize")) is not int or row["cacheSize"] <= 0:
        raise RuntimeError("未能确认可用缓存，请刷新列表。")
    if task := events.current():
        task.set_application(package, row.get("name"), row.get("icon"))
    blocked = cache_blocked(package, row, cache_context(adb, token))
    if blocked:
        raise RuntimeError(blocked)
    action = "com.android.settings.APP_STORAGE_SETTINGS"
    component = "com.android.settings/.Settings$AppStorageSettingsActivity"
    uri = "package:" + package
    resolved = adb("shell", "cmd", "package", "resolve-activity", "--brief", "--user", "0",
                   "-a", action, "-d", uri, verify=True).strip().splitlines()
    if not resolved or resolved[-1] != component:
        raise RuntimeError("头显未提供可验证的系统存储页，请在头显设置中查看。")
    result = adb("shell", "am", "start", "-W", "--user", "0", "-a", action,
                 "-d", uri, "-n", shlex.quote(component), "--es", "package", package,
                 "--es", "packageName", package, "--es", "android.intent.extra.PACKAGE_NAME",
                 package, verify=True, timeout=15)
    if "Status: ok" not in result.splitlines():
        raise RuntimeError("系统未确认打开存储页。")
    activities = adb("shell", "dumpsys", "activity", "activities", verify=True)
    for record in activities.split("* Hist  #")[1:]:
        header, _, rest = record.partition("\n")
        intent = next((line for line in rest.splitlines() if "Intent {" in line), "")
        if (component in header.split() and "u0" in header.split()
                and "dat=" + uri in intent.split() and "act=" + action in intent.split()
                and header.partition("ActivityRecord{")[2].split(" ")[0] in re.findall(
                    r"topResumedActivity=ActivityRecord\{(\w+) u0 ", activities)):
            return dict(before=row["cacheSize"], message="请在头显核对应用，只点「清除缓存」。如有重要离线内容，请保留。完成后刷新复测。")
    raise RuntimeError("未确认目标存储页仍在前台，请核对头显。")



def apps(token, on_basic=None):
    adb = bind(token)[2]
    ids = user_apps(adb)
    items = {key: dict(package=key, name=key, icon="", size=-1) for key in ids}
    if on_basic is not None:
        on_basic([dict(item) for item in items.values()])
    helper = Path(__file__).with_name("catalog.dex")
    if not ids or not helper.is_file():
        return list(items.values())
    context = None
    context_checked = False
    remote = "/data/local/tmp/linkdesk-" + uuid.uuid4().hex + ".dex"
    try:
        adb("push", str(helper), remote)
        adb("shell", "chmod", "444", remote)
        for index in range(0, len(ids), 100):
            data = adb("shell", "CLASSPATH=" + remote, "app_process", "/system/bin",
                       "AppCatalog", *ids[index:index+100], timeout=60)
            for line in data.splitlines():
                if not line.startswith("{"):
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                key = row.get("package")
                if key in items and isinstance(row.get("name"), str) and isinstance(row.get("size"), int):
                    items[key].update(name=" ".join(row["name"].split()) or key,
                                      size=row["size"], icon=row.get("icon") or "")
                    if type(row.get("usageSize")) is int and row["usageSize"] >= 0:
                        items[key]["usageSize"] = row["usageSize"]
                    if type(row.get("cacheSize")) is int and row["cacheSize"] >= 0:
                        if not context_checked:
                            context_checked = True
                            try:
                                context = cache_context(adb, token)
                            except cleanup.CACHE_ERRORS:
                                pass
                        items[key].update(cacheSize=row["cacheSize"], cacheBlocked=cache_blocked(key, row, context))
    except (OSError, RuntimeError, subprocess.SubprocessError):
        # Restricted firmware may allow pm but not shell app_process.
        pass
    finally:
        try:
            adb("shell", "rm", "-f", remote)
        except (OSError, RuntimeError, subprocess.SubprocessError):
            cleanup.receipt(w.folder, token, remote)
    return sorted(items.values(), key=lambda item: item["name"].casefold())


def diagnose(token, package):
    try:
        return _diagnose(token, package)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError("诊断中断，请检查头显连接后重试。") from exc


def _diagnose(token, package):
    adb = bind(token)[2]
    if package not in user_apps(adb):
        raise RuntimeError("当前设备未列出该应用，请刷新应用列表。")
    record_application(adb, token, package)
    entry = "未找到桌面或 VR 入口"
    for category, title in (("android.intent.category.LAUNCHER", "有桌面入口"),
                            ("com.picovr.intent.category.VR", "有 VR 入口"),
                            ("com.oculus.intent.category.VR", "有 Quest 入口")):
        try:
            result = adb("shell", "cmd", "package", "resolve-activity", "--brief",
                         "-a", "android.intent.action.MAIN", "-c", category, "-p", package, timeout=8)
        except RuntimeError:
            entry = "入口查询受限"
            break
        if any(line.strip().startswith(package + "/") for line in result.splitlines()):
            entry = title
            break
    try:
        result = adb("shell", "dumpsys", "activity", "exit-info", package, timeout=8)
        reason = re.search(r"\breason=(\d+)\b", result)
        if reason:
            label = {1:"自行退出", 2:"收到系统信号", 3:"内存不足", 4:"应用崩溃",
                     5:"原生库崩溃", 6:"应用无响应", 7:"初始化失败", 9:"资源占用过高",
                     10:"用户请求退出", 11:"用户停止", 16:"应用更新"}
            status = "最近退出原因：" + label.get(int(reason[1]), "其他或未知")
        else:
            status = "未读到退出记录"
    except RuntimeError:
        status = "退出记录查询受限"
    bind(token)  # Discard the result if the headset changed during the checks.
    return f"已安装 · {entry} · {status}"


def uninstall(token, package):
    adb = bind(token)[2]
    if package not in user_apps(adb):
        raise RuntimeError("只能卸载当前头显上列出的第三方应用。")
    record_application(adb, token, package)
    with events.phase("卸载应用", "APP_UNINSTALL", "正在卸载已核验的应用。", "请刷新应用列表并检查头显连接。"):
        if "Success" not in adb("uninstall", package):
            raise RuntimeError("未能确认卸载成功。")
    cleanup.remember_uninstall(w.folder, token, package)
    return {"ok":True}


def thumbs(token, path, *names):
    device_files.validate_path(path)
    if not token or not 1 <= len(names) <= 12:
        raise RuntimeError("请连接头显并选择最多 12 个媒体文件。")
    for name in names:
        device_files.validate_path(name)
        if not name or "/" in name:
            raise RuntimeError("媒体文件名无效。")
    adb = bind(token)[2]
    helper = Path(__file__).with_name("catalog.dex")
    remote = "/data/local/tmp/linkdesk-" + uuid.uuid4().hex + ".dex"
    images = {}
    # Only encode the directory once. No device filename is interpreted as shell syntax.
    payload = base64.b64encode(json.dumps([path, *names], ensure_ascii=False).encode()).decode()
    try:
        adb("push", str(helper), remote)
        # Keep upload and execution separately verified. Fold chmod and cleanup
        # into the same shell session as the decoder, including its exit status.
        command = (f"chmod 444 {remote} && CLASSPATH={remote} app_process /system/bin "
                   f"AppCatalog --thumbs {payload}; rc=$?; rm -f {remote} || exit 1; exit $rc")
        data = adb("shell", command, verify=True, timeout=35)
        for line in data.splitlines():
            index, sep, image = line.partition(":")
            if sep and index.isascii() and index.isdecimal() and len(index) <= 2 and int(index) < len(names):
                images[names[int(index)]] = image
    except Exception:
        try:
            adb("shell", "rm", "-f", remote)
        except (OSError, RuntimeError, subprocess.SubprocessError):
            cleanup.receipt(w.folder, token, remote)
        raise
    return {"images":images}


def clean(token, action, arg=""):
    # These operations only access the per-headset review.json. cleanup.home
    # validates the device key, and no transport is passed to local operations.
    if w.windows and action in ("state", "protect", "unprotect"):
        adb = None
    else:
        with events.phase("核验清理目标", "CLEAN_TARGET", "正在核验空间管理操作的目标头显。", "请检查头显连接。"):
            adb = bind(token)[2]
    try:
        with events.phase("处理空间任务", "CLEAN_APPLY", "正在执行空间管理操作。",
                          "请检查空间扫描结果与头显存储状态。"):
            result = cleanup.run(w.folder, token, adb, action, arg)
        if result.get("unverified") and (task := events.current()):
            task.finish("failed", "CLEAN_UNVERIFIED", "无法完整核验空间操作结果。", "请重新扫描头显空间。")
        if action == "auto" and (result.get("cleanedCount", 0) or result.get("cleanedApps", 0)):
            events.Task("空间管理", "自动清理头显空间").finish(code="CLEAN_AUTO_DONE", message="已核验自动清理结果。")
        return result
    except (RuntimeError, OSError, ValueError, KeyError, IndexError, subprocess.SubprocessError) as exc:
        if isinstance(exc, RuntimeError):
            raise
        raise RuntimeError("无法读取或验证清理记录，请检查设备连接和电脑可用空间。") from exc


_CAPTURE_FILES = {
    "screenshots": ("DCIM/Screenshots", r"Screenshot_[0-9.\-]+\.(?:jpe?g|png)"),
    "recordings": ("DCIM/ScreenRecording", r"ScreenRecording_[0-9.\-]+\.mp4"),
}
_CAPTURE_CHANGED = "头显截图或录屏已变化，请重新预览后确认。"
_CAPTURE_DIRECTORY = r"""
set -e
cd -P /sdcard
root=$PWD
[ ! -L DCIM ] && [ ! -L "$1" ] || exit 1
"""
_CAPTURE_STAT = r"""capture_stat() { stat -c '%d:%i:%s:%y:%z' "$1"; }"""


def _capture_snapshot(adb, token, directory, pattern):
    script = _CAPTURE_DIRECTORY + _CAPTURE_STAT + r"""
printf 'captures\0'
[ -e "$1" ] || exit 0
cd -P "./$1"
[ "$PWD" = "$root/$1" ] && [ -r . ] && [ -x . ] || exit 1
for file in ./*; do
    [ -f "$file" ] && [ ! -L "$file" ] || continue
    case "$file" in *.[jJ][pP][gG]|*.[jJ][pP][eE][gG]|*.[pP][nN][gG]|*.[mM][pP]4) ;; *) continue ;; esac
    signature=$(capture_stat "$file")
    printf '%s\0%s\0' "${file#./}" "$signature"
done
"""
    output = adb("shell", shlex.join(("sh", "-c", script, "linkdesk-capture", directory)),
                 verify=True, timeout=30)
    marker, separator, rows = output.partition("\0")
    fields = rows.split("\0")
    if not separator or marker != "captures" or fields[-1] or len(fields) % 2 != 1:
        raise RuntimeError("头显媒体列表不完整，请重新预览。")
    files = sorted((name, signature) for name, signature in zip(fields[::2], fields[1::2])
                   if re.fullmatch(pattern, name, re.IGNORECASE))
    snapshot = json.dumps([token, directory, files], ensure_ascii=True).encode()
    return files, hashlib.sha256(snapshot).hexdigest()


def capture_plan(token, kind):
    if kind not in _CAPTURE_FILES:
        raise RuntimeError("头显媒体类型无效。")
    adb = bind(token)[2]
    files, stamp = _capture_snapshot(adb, token, *_CAPTURE_FILES[kind])
    return {"count": len(files), "stamp": stamp}


def _clear_capture_files(token, kind, stamp):
    adb = bind(token)[2]
    directory, pattern = _CAPTURE_FILES[kind]
    files, actual_stamp = _capture_snapshot(adb, token, directory, pattern)
    if stamp and stamp != actual_stamp:
        raise RuntimeError(_CAPTURE_CHANGED)
    script = _CAPTURE_DIRECTORY + _CAPTURE_STAT + r"""
cd -P "./$1"
[ "$PWD" = "$root/$1" ] || exit 1
file=./$2
[ -f "$file" ] && [ ! -L "$file" ] || exit 1
[ "$(capture_stat "$file")" = "$3" ] || exit 1
rm -- "$file"
"""
    for name, signature in files:
        try:
            adb("shell", shlex.join(("sh", "-c", script, "linkdesk-capture", directory, name, signature)),
                verify=True, timeout=10)
        except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
            raise RuntimeError("头显媒体清理已停止，请检查连接并重新预览剩余文件。") from exc
    return {"ok": True, "count": len(files)}


def clear_screenshots(token, stamp=""):
    return _clear_capture_files(token, "screenshots", stamp)


def clear_recordings(token, stamp=""):
    return _clear_capture_files(token, "recordings", stamp)


def _storage_rows(adb):
    """Return only mounted, writable shared-storage roots discovered from the headset."""
    probe = ("for d in /storage/*; do "
             "[ -d \"$d\" ] || continue; "
             "r=$(readlink -f \"$d\" 2>/dev/null) || continue; "
             "[ -d \"$r\" ] && [ -w \"$r\" ] && printf '%s\\t%s\\n' \"$d\" \"$r\"; "
             "done; exit 0")
    try:
        raw = adb("shell", probe, verify=True, timeout=10)
    except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError("无法读取头显存储设备，请刷新后重试。") from exc
    volume_kinds = {}
    try:
        volumes = adb("shell", "sm", "list-volumes", "all", verify=True, timeout=10)
        for volume in str(volumes).splitlines():
            fields = volume.split()
            if len(fields) >= 3 and fields[1] == "mounted" and fields[0].startswith("public:"):
                volume_id = fields[-1].casefold()
                volume_kinds[volume_id] = "tf" if fields[0].split(",", 1)[0] == "public:179" else "otg"
    except (RuntimeError, OSError, subprocess.SubprocessError):
        pass
    rows = []
    for line in str(raw).splitlines():
        shown, sep, root = line.partition("\t")
        if not sep or not shown.startswith("/storage/") or not root.startswith("/"):
            continue
        name = shown.rsplit("/", 1)[-1]
        if not name or any(part in ("", ".", "..") for part in root.split("/")[1:]):
            continue
        lowered = name.casefold()
        if lowered in ("emulated", "self"):
            continue
        kind = volume_kinds.get(lowered, "tf" if (re.fullmatch(r"[0-9a-f]{4}-[0-9a-f]{4}", lowered)
                         or any(word in lowered for word in ("sd", "tf", "microsd"))) else "otg")
        # Keep the public /storage path for operations. The canonical path was
        # checked above and only proves the mounted target exists and is writable.
        rows.append((shown, shown, kind))
    return rows


def storage_targets(token):
    key, _, adb = bind(token)
    rows = _storage_rows(adb)
    targets = [{"id":"internal", "name":"内部存储", "root":"/sdcard", "kind":"internal", "installLocation":1}]
    seen = {"/sdcard"}
    for shown, root, kind in rows:
        if root in seen:
            continue
        seen.add(root)
        targets.append({"id": kind + "-" + root.rsplit("/", 1)[-1],
                        "name":"存储卡" if kind == "tf" else "移动硬盘",
                        "root":root, "kind":kind, "installLocation":2})
    return {"token": key, "targets": targets}


def directories(token, storage="internal"):
    adb = bind(token)[2]
    root = _storage_for(adb, storage)["root"]
    try:
        output = adb("shell", "find", root, "-mindepth", "1", "-maxdepth", "4", "-type", "d", "-print", verify=True, timeout=20)
    except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError("无法读取头显目录，请刷新后重试。") from exc
    prefix = root.rstrip("/") + "/"
    return {"directories": sorted({line[len(prefix):] for line in str(output).splitlines()
                                    if line.startswith(prefix) and line[len(prefix):] and "/." not in line})}


def _storage_for(adb, target):
    if target in (None, "", "internal", "/sdcard"):
        return {"id":"internal", "root":"/sdcard", "kind":"internal", "installLocation":1}
    for item in _storage_rows(adb):
        shown, root, kind = item
        item_id = kind + "-" + root.rsplit("/", 1)[-1]
        if target in (item_id, root, shown):
            return {"id":item_id, "root":root, "kind":kind, "installLocation":2}
    raise RuntimeError("所选存储已断开，请刷新存储列表。")


def files(token, action, path, local="", storage="internal"):
    if not token:
        raise RuntimeError("请先选择头显。")
    with events.phase("核验文件目标", "FILE_TARGET", "正在核验目标头显和存储。",
                      "请检查连接及选中的存储介质。"):
        adb = bind(token)[2]
        selected = _storage_for(adb, storage)
    with events.phase("处理文件", "FILE_APPLY", "正在处理头显文件。", "请检查文件、连接和可用空间。"):
        result = device_files.run(adb, action, path, local, selected["root"])
        if result.get("failed") and (task := events.current()):
            task.finish("failed", "FILE_BATCH_INCOMPLETE",
                        f"已完成 {result['succeeded']} 项，失败 {result['failed']} 项。")
        return result


def clipboard_read(token):
    adb = bind(token)[2]
    try:
        raw = adb("shell", "cmd", "clipboard", "get", verify=True, timeout=10)
    except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError("头显不支持读取剪贴板，请检查系统版本。") from exc
    text = str(raw).strip()
    match = re.search(r"text=(?:\"((?:\\.|[^\"])*)\"|(.+?))(?:\s*[,}])?$", text)
    if match:
        value = match.group(1) if match.group(1) is not None else match.group(2)
        if match.group(1) is not None:
            try:
                value = json.loads('"' + value + '"')
            except (TypeError, ValueError):
                pass
        return {"text": value or ""}
    if text and "Clipboard" not in text and not text.lower().startswith(("error", "failed")):
        return {"text": text}
    raise RuntimeError("头显不支持读取剪贴板，请检查系统版本。")


def clipboard_write(token, text):
    if not isinstance(text, str) or len(text) > 1_000_000:
        raise RuntimeError("剪贴板内容无效或超过 1 MB。")
    adb = bind(token)[2]
    try:
        result = adb("shell", "cmd", "clipboard", "set", text, verify=True, timeout=10)
    except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError("头显不支持写入剪贴板，请检查系统版本。") from exc
    if isinstance(result, str) and any(word in result.casefold() for word in ("error", "failed", "unknown")):
        raise RuntimeError("头显不支持写入剪贴板，请检查系统版本。")
    return {"ok": True}


_APP_FUNCTION_SCREENSHOT = (
    "com.pico.assistant.base.intent.actions.SystemControlScreenshotImpl#screenshot"
)
_APP_FUNCTION_SCREENSHOT_DIR = "/sdcard/DCIM/Screenshots"


def _app_function_screenshot(adb, *, preserve=False, temporary=False):
    """Capture the headset user view on PICO ROMs that protect SurfaceFlinger."""
    # The ROM only publishes the screenshot artifact after its display is awake.
    # Match the PICO CLI preflight without exposing any captured content.
    if not temporary:
        adb("shell", "cmd", "power", "wakeup", verify=True, timeout=10)
        time.sleep(.3)
    limit = 5 if temporary else 15
    metadata_timeout = 5 if temporary else 10

    def listing():
        if temporary:
            result = adb("shell", f"if [ -d {_APP_FUNCTION_SCREENSHOT_DIR} ]; then "
                         f"ls -1 {_APP_FUNCTION_SCREENSHOT_DIR}; fi", verify=True, timeout=metadata_timeout)
        else:
            result = adb("shell", "ls", "-1", _APP_FUNCTION_SCREENSHOT_DIR, verify=True, timeout=metadata_timeout)
        return set(str(result).splitlines())

    before = listing()
    created = set()
    retained = None
    try:
        raw = adb("shell", "cmd", "app_function", "execute-app-function",
                  "--package", "com.pico.assistant", "--function", _APP_FUNCTION_SCREENSHOT,
                  "--parameters", "{}", "--timeout-duration", str(limit), verify=True, timeout=limit + 5)
        try:
            response = json.loads(str(raw))
            result = response["androidAppfunctionsReturnValue"][0]
            success = result.get("success", [False])
            code = result.get("code", [None])
            if not (isinstance(success, list) and success and success[0] is True
                    and isinstance(code, list) and code and code[0] == 0):
                raise ValueError("App Function screenshot was not accepted")
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
            raise RuntimeError("头显未返回可用画面。") from exc

        deadline = time.monotonic() + limit
        while time.monotonic() < deadline:
            candidates = sorted(name for name in listing() - before
                                if re.fullmatch(r"Screenshot_[0-9.\-]+\.jpe?g", name, re.IGNORECASE))
            created.update(candidates)
            if temporary and len(created) > 1:
                raise RuntimeError("头显同时保存了多张截图，请重试实时画面。")
            if candidates:
                remote = _APP_FUNCTION_SCREENSHOT_DIR + "/" + candidates[-1]
                try:
                    size = int(str(adb("shell", "stat", "-c", "%s", remote,
                                       verify=True, timeout=metadata_timeout)).strip())
                except (TypeError, ValueError, RuntimeError, OSError, subprocess.SubprocessError):
                    size = 0
                if size > 0:
                    image = adb("exec-out", "cat", remote, verify=True, timeout=limit)
                    if isinstance(image, (bytes, bytearray)) and image.startswith(b"\xff\xd8"):
                        if not temporary or (len(image) == size and image.endswith(b"\xff\xd9")):
                            retained = remote
                            return bytes(image), "" if temporary else remote
                    if not temporary:
                        raise RuntimeError("头显返回的画面格式无效。")
            time.sleep(.2)
        raise RuntimeError("头显未返回画面文件。")
    finally:
        try:
            created.update(name for name in listing() - before
                           if re.fullmatch(r"Screenshot_[0-9.\-]+\.jpe?g", name, re.IGNORECASE))
        except (RuntimeError, OSError, subprocess.SubprocessError):
            pass
        for name in created if not temporary or len(created) == 1 else ():
            remote = _APP_FUNCTION_SCREENSHOT_DIR + "/" + name
            if preserve or (not temporary and remote == retained):
                continue
            try:
                adb("shell", "rm", "-f", remote, timeout=metadata_timeout)
            except (RuntimeError, OSError, subprocess.SubprocessError):
                pass


def _screenshot_lock(key):
    return w.file_lock(w.folder / ("screenshot-" + key + ".lock"))


def qr(token, *, preserve=False):
    key, _, adb = bind(token)
    cleanup_path = ""
    try:
        with _screenshot_lock(key):
            image, cleanup_path = _app_function_screenshot(adb, preserve=preserve)
    except (RuntimeError, OSError, subprocess.SubprocessError):
        try:
            # Older firmware has no App Function. Keep the legacy PNG route as a fallback.
            image = adb("exec-out", "screencap", "-p", verify=True, timeout=15)
        except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
            raise RuntimeError("无法读取头显画面，请保持头显连接并重试。") from exc
    if not isinstance(image, (bytes, bytearray)) or not (image.startswith(b"\x89PNG") or image.startswith(b"\xff\xd8")):
        raise RuntimeError("无法读取头显画面，请保持头显连接并重试。")
    return {"image": base64.b64encode(image).decode("ascii"), "cleanupPath": cleanup_path}


def capture(token):
    return qr(token, preserve=True)


_RECORDING_DIMENSIONS = {"4K": (3840, 2160), "2K": (2560, 1440)}
_CAPTURE_PROPERTIES = ("res_w", "res_h", "vision_w", "vision_h")


def recording_dimensions(quality):
    if not isinstance(quality, str) or quality not in _RECORDING_DIMENSIONS:
        raise RuntimeError("录制清晰度无效。")
    return _RECORDING_DIMENSIONS[quality]


def set_recording_resolution(adb, quality):
    width, height = recording_dimensions(quality)
    if adb("shell", "getprop", "ro.product.model", verify=True, timeout=8) not in ("B3110", "PICO Space Pro"):
        raise RuntimeError("当前 PICO 头显尚未支持切换录制清晰度。")
    names = ["debug.pxr.cap." + name for name in _CAPTURE_PROPERTIES]
    values = tuple(map(str, (width, height, width, height)))

    def read(name):
        return adb("shell", "getprop", name, verify=True, timeout=8)

    def write(name, value):
        adb("shell", shlex.join(("setprop", name, value)), verify=True, timeout=8)
        if read(name) != value:
            raise RuntimeError("头显未接受录制清晰度设置。")

    original = tuple(map(read, names))
    changed = [(name, old, new) for name, old, new in zip(names, original, values) if old != new]
    if not changed:
        return False
    refresh_attempted = False
    try:
        for name, _, value in changed:
            write(name, value)
        if tuple(map(read, names)) != values:
            raise RuntimeError("头显录制清晰度设置未完整生效。")
        refresh_attempted = True
        adb("shell", "am", "force-stop", "com.picoxr.systemui", verify=True, timeout=12)
        for _ in range(15):
            time.sleep(1)
            current_ui = adb("shell", "pidof com.picoxr.systemui || true", verify=True, timeout=8).strip()
            # OS 6.3.3 may keep the persistent main UI process and restart only
            # the decor process. Confirm liveness and settings, then inspect the MP4.
            if current_ui and tuple(map(read, names)) == values:
                return True
        raise RuntimeError("头显系统界面未恢复。")
    except Exception as exc:
        restored = True
        for name, previous, _ in changed:
            try:
                if read(name) != previous:
                    write(name, previous)
            except Exception:
                restored = False
        if not restored:
            raise RuntimeError("录制清晰度设置失败，原设置未能完整恢复，请检查头显。") from exc
        if refresh_attempted:
            raise RuntimeError("录制清晰度设置失败，已恢复原属性，但未确认实际效果，请检查头显。") from exc
        raise RuntimeError("录制清晰度设置失败，已恢复原设置，请检查头显。") from exc


def video_dimensions(path):
    """Read the video sample description without rewriting or decoding the original MP4."""
    with Path(path).open("rb") as stream:
        def boxes(start, end):
            while start + 8 <= end:
                stream.seek(start)
                header = stream.read(8)
                size, kind = int.from_bytes(header[:4], "big"), header[4:]
                payload = start + 8
                if size == 1:
                    size = int.from_bytes(stream.read(8), "big")
                    payload += 8
                elif size == 0:
                    size = end - start
                if size < payload - start or start + size > end:
                    raise RuntimeError("录制文件结构不完整。")
                yield kind, payload, start + size
                start += size

        def children(box, kind):
            return [child for child in boxes(box[1], box[2]) if child[0] == kind]

        end = stream.seek(0, 2)
        for movie in children((b"", 0, end), b"moov"):
            for track in children(movie, b"trak"):
                for media in children(track, b"mdia"):
                    for handler in children(media, b"hdlr"):
                        stream.seek(handler[1] + 8)
                        if stream.read(4) != b"vide":
                            continue
                        for info in children(media, b"minf"):
                            for table in children(info, b"stbl"):
                                for desc in children(table, b"stsd"):
                                    for _, start, finish in boxes(desc[1] + 8, desc[2]):
                                        if start + 28 > finish:
                                            continue
                                        stream.seek(start + 24)
                                        width = int.from_bytes(stream.read(2), "big")
                                        height = int.from_bytes(stream.read(2), "big")
                                        if width and height:
                                            return width, height
    raise RuntimeError("录制文件未包含可核验的视频尺寸。")


def _pico_record(adb, root, quality=None):
    directory = "/sdcard/DCIM/ScreenRecording"

    def listing():
        names = adb("shell", f"ls -1 {directory} 2>/dev/null || true", verify=True, timeout=8)
        return {name for name in names.splitlines() if re.fullmatch(r"ScreenRecording_[0-9.\-]+[.]mp4", name)}

    def control(action):
        function = f"com.pico.assistant.base.intent.actions.SystemControl{action}ScreenRecordingImpl#{action.lower()}_screen_recording"
        raw = adb("shell", "cmd", "app_function", "execute-app-function", "--package", "com.pico.assistant",
                  "--function", function, "--parameters", "{}", "--timeout-duration", "15", verify=True, timeout=20)
        reply = json.loads(raw)["androidAppfunctionsReturnValue"][0]
        if reply.get("success") != [True] or reply.get("code") != [0]:
            raise RuntimeError("头显无法切换录制状态，请检查系统录屏。")

    adb("shell", "mkdir", "-m", "700", root, verify=True, timeout=8)
    adb("shell", "cmd", "power", "wakeup", verify=True, timeout=10)
    if quality is not None:
        with events.phase("设置录制清晰度", "RECORD_QUALITY", "正在设置头显录制清晰度。", "请检查头显系统界面和连接。"):
            set_recording_resolution(adb, quality)
    before = listing()
    control("Start")
    try:
        adb("shell", f"i=0; while [ ! -f {root}/stop ] && [ $i -lt 180 ]; do sleep 1; i=$((i+1)); done",
            verify=True, timeout=190)
    finally:
        control("Stop")
    previous = 0
    for _ in range(12):
        time.sleep(.5)
        candidates = listing() - before
        if len(candidates) > 1:
            raise RuntimeError("发现多条新录制，请从头显文件管理中选择。")
        if candidates:
            remote = directory + "/" + candidates.pop()
            size = int(adb("shell", "stat", "-c", "%s", remote, verify=True, timeout=10))
            if size and previous == size:
                return remote
            previous = size
    raise RuntimeError("未找到完整录制，请检查头显录屏目录。")


@contextmanager
def recording_lock(token):
    path = w.folder / ("recording-" + hashlib.sha256(token.encode()).hexdigest() + ".lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as lock:
        try:
            lock.seek(0)
            if w.windows:
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError("头显正在录制或切换清晰度，请稍候。") from exc
        yield


def recording(token, session, action, quality=None):
    if not re.fullmatch("[0-9a-f]{32}", session) or action not in ("start", "stop") or (action == "stop" and quality is not None):
        raise RuntimeError("录制参数无效。")
    dimensions = recording_dimensions(quality) if quality is not None else None
    _, kind, adb = bind(token)
    root = "/data/local/tmp/linkdesk-" + session
    if action == "stop":
        with events.phase("请求停止录制", "RECORD_STOP", "正在向已核验的头显请求停止录制。",
                          "请检查头显连接后重试。"):
            adb("shell", f"for i in 1 2 3 4 5; do [ -d {root} ] && break; sleep 1; done; touch {root}/stop",
                verify=True, timeout=10)
        return {"ok": True}
    # The shell only signals its own child. A lost connection cannot redirect a stop.
    options = (f"--size {dimensions[0]}x{dimensions[1]} --bit-rate 20000000" if dimensions else "--bit-rate 6000000")
    command = (f"mkdir -m 700 {root} && cd {root} || exit 1; "
               f"screenrecord {options} --time-limit 180 clip.mp4 & pid=$!; "
               "while kill -0 $pid 2>/dev/null; do "
               "if [ -f stop ]; then kill -INT $pid; break; fi; sleep 1; done; wait $pid")
    native = kind == "pico" and adb("shell", "dumpsys app_function | grep SystemControlStartScreenRecordingImpl >/dev/null && echo yes || true", verify=True, timeout=10) == "yes"
    with recording_lock(token), events.phase("录制头显画面", "RECORD_CAPTURE", "正在录制头显画面。", "请检查头显连接和录制状态。"):
        if native:
            remote = _pico_record(adb, root, quality)
        else:
            adb("shell", command, verify=True, timeout=200)
            remote = root + "/clip.mp4"
    events.step("保存录屏", "running", "RECORD_SAVE", "正在传输和核验录屏文件。")
    size = int(adb("shell", "stat", "-c", "%s", remote, verify=True, timeout=10))
    folder = Path.home() / ("Videos" if w.windows else "Movies") / "VR LinkDesk"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / (session + ".mp4")
    partial = path.with_suffix(".partial")
    with partial.open("xb") as stream:
        adb("exec-out", "cat", remote, verify=True, destination=stream, timeout=240)
    with partial.open("rb") as stream:
        if partial.stat().st_size != size or stream.read(8)[4:] != b"ftyp":
            raise RuntimeError("录制文件不完整，请检查头显连接。")
    import os
    os.link(partial, path)
    partial.unlink()
    try:
        adb("shell", "rm", "-f", root + "/stop", *([] if native else [remote]), verify=True, timeout=10)
        adb("shell", "rmdir", root, verify=True, timeout=10)
    except (RuntimeError, OSError, subprocess.SubprocessError):
        pass
    if dimensions is not None:
        try:
            actual = video_dimensions(path)
        except RuntimeError as exc:
            raise RuntimeError("录制文件已保存到本机，但未能核验清晰度。") from exc
        if actual != dimensions:
            raise RuntimeError(f"录制文件已保存到本机，实际尺寸为 {actual[0]}×{actual[1]}，未达到所选 {quality}。")
    events.step("保存录屏", "succeeded", "RECORD_SAVED", "已核验完整录屏并保存到本机。")
    return {"ok": True, "path": str(path)}


def qr_cleanup(token, path):
    if not isinstance(path, str) or not re.fullmatch(
            r"/sdcard/DCIM/Screenshots/Screenshot_[0-9.\-]+\.jpe?g", path, re.IGNORECASE):
        raise RuntimeError("二维码截图路径无效。")
    adb = bind(token)[2]
    adb("shell", "rm", "-f", path, verify=True, timeout=10)
    return {"ok": True}


def install(token, path, emit, cancelled, *, original=False, resume=None, storage="internal"):
    import packages
    committing = False
    phase = None

    def report(percent, message):
        nonlocal committing, phase
        if percent >= 78:
            committing = True
        next_phase = ("确认安装", "PACKAGE_VERIFY", "正在核对头显安装结果。") if percent >= 95 else (
            ("安装 APK", "PACKAGE_APK", "正在安装 APK。") if percent >= 78 else
            ("传输与校验", "PACKAGE_TRANSFER", "正在传输和校验安装数据。") if percent >= 14 else
            ("准备安装包", "PACKAGE_PREPARE", "正在检查安装包和配套数据。"))
        if phase != next_phase and percent < 100:
            if phase:
                events.step(phase[0], "succeeded", phase[1] + "_DONE", "该阶段已完成。")
            phase = next_phase
            events.step(phase[0], "running", phase[1], phase[2])
        emit(percent, message)

    _, vendor, adb = bind(token, lambda: not committing and cancelled())
    selected = _storage_for(adb, storage)
    kwargs = dict(original=original, follow=resume or True)
    if selected["id"] != "internal":
        kwargs["storage_target"] = selected
    if task := events.current():
        kwargs["describe"] = task.set_application
    try:
        result = packages.install(path, adb, vendor, report, cancelled, **kwargs)
    except AwaitOutput:
        if task := events.current():
            task.finish("cancelled", "PACKAGE_CONVERSION_REQUIRED", "需要转换安装包。",
                        "完成转换后重新添加安装包。")
        raise
    except Exception:
        if task := events.current():
            if cancelled():
                task.finish("cancelled", "PACKAGE_CANCELLED", "安装已取消。")
            elif phase:
                task.emit(phase[0], "failed", phase[1] + "_FAILED", "该安装阶段未完成。",
                          "请检查头显连接、安装包及存储空间。", terminal=True)
        raise
    if phase:
        events.step(phase[0], "succeeded", phase[1] + "_DONE", "该阶段已完成。")
    if task and isinstance(result, str):
        record_application(adb, token, result)
    return result


DESK_TASKS = {
    "uninstall": ("应用管理", "卸载头显应用"), "diagnose": ("应用管理", "检查应用"), "deep": ("应用管理", "深度检查应用"),
    "clipboard-read": ("其他", "读取头显剪贴板"), "clipboard-write": ("其他", "写入头显剪贴板"),
    "capture": ("截图、录屏与投屏", "头显截图"), "recording": ("截图、录屏与投屏", "头显录制"),
    "qr": ("截图、录屏与投屏", "读取头显二维码"), "clear-screenshots": ("截图、录屏与投屏", "清理截图"),
    "clear-recordings": ("截图、录屏与投屏", "清理录屏"), "test-awake": ("其他", "设置头显常亮"),
}


def prepare_cast(token, ip, cancelled=lambda: False):
    """Open PICO's casting activity only for the verified WLAN route. Never accept consent."""
    if not token or cancelled():
        return {"opened": False}
    key, vendor, adb = bind(token, cancelled=cancelled)
    if key != token or vendor != "pico" or cancelled():
        return {"opened": False}
    fields = adb("shell", "ip", "-4", "-o", "addr", "show", "wlan0", verify=True, timeout=5).split()
    if not any(field == "inet" and value.partition("/")[0] == ip
               for field, value in zip(fields, fields[1:])) or cancelled():
        return {"opened": False}
    result = adb("shell", "am", "start", "-W", "-a", "android.intent.action.MAIN",
                 "-n", "com.pvr.picocast/.view.CastMainActivity", verify=True, timeout=8)
    return {"opened": "Status: ok" in result}


def main(op, *args):
    if op == "apps-stream":
        def emit(stage, entries):
            print(json.dumps(dict(stage=stage, apps=entries), ensure_ascii=False), flush=True)
        emit("complete", apps(*args, on_basic=lambda entries: emit("basic", entries)))
        return
    if op in ("install", "install-original"):
        stop = threading.Event()
        signal.signal(signal.SIGTERM, lambda *_: stop.set())
        def report(percent, message):
            print(json.dumps(dict(percent=percent,message=message)),flush=True)
        try:
            resume = args[2] if len(args) >= 3 else None
            storage = args[3] if len(args) >= 4 else "internal"
            # A fresh queue has no conversion stamp. Accept a storage ID in the
            # third position for callers that omit that empty placeholder.
            if (len(args) == 3 and isinstance(args[2], str)
                    and (args[2] == "internal" or args[2].startswith(("tf-", "otg-")))):
                resume, storage = None, args[2]
            events.execute("应用管理", "安装头显应用", install, *args[:2], report, stop.is_set,
                           original=op == "install-original", resume=resume, storage=storage)
        except AwaitOutput as pending:
            if stop.is_set():
                raise RuntimeError("安装已取消")
            print(json.dumps(dict(percent=7, message=str(pending), output=pending.output,
                                  stamp=pending.stamp)), flush=True)
            sys.exit(42)
    else:
        handlers = {"cast-prepare":prepare_cast,"test-awake":test_awake,"info":info,"apps":apps,"uninstall":uninstall,"diagnose":diagnose,"deep":deep,
                    "files":files,"thumbs":thumbs,"clean":clean,"storage":storage_targets,"storages":storage_targets,
                    "clipboard-read":clipboard_read,"clipboard-write":clipboard_write,
                    "capture":capture,"recording":recording,"qr":qr,"qr-cleanup":qr_cleanup,
                    "capture-plan":capture_plan,"clear-screenshots":clear_screenshots,
                    "clear-recordings":clear_recordings,"directories":directories}
        task = DESK_TASKS.get(op)
        if op == "files" and len(args) > 1 and args[1] not in ("list", "tree"):
            task = ("文件管理", {"batch-delete":"批量删除", "batch-download":"批量下载"}.get(args[1], "操作头显文件"))
        elif op == "clean" and len(args) > 1 and args[1] not in ("state", "auto"):
            task = ("空间管理", "管理头显空间")
        result = events.execute(*task, handlers[op], *args) if task else handlers[op](*args)
        print(json.dumps(result, ensure_ascii=False))
        return result


if __name__ == "__main__":
    try:
        main(*sys.argv[1:])
    except Exception as error:
        print(str(error) if isinstance(error,RuntimeError) else "操作失败，请检查头显授权和文件。",file=sys.stderr)
        sys.exit(1)
