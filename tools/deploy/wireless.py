"""USB enrollment and verified wireless ADB for PICO and Quest headsets."""
import argparse
from contextvars import ContextVar
import base64
from contextlib import ExitStack, contextmanager
from functools import lru_cache
import hashlib
import hmac
import ipaddress
import json
import os
import plistlib
import re
from pathlib import Path
import signal
import socket
import ssl
import subprocess
import sys
import time
import uuid

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import task_events as events
import device_flow_model as device_flow

windows = os.name == "nt"
folder = (Path(os.environ["LOCALAPPDATA"]) / "PicoForge" if windows else
          Path(os.environ["FORGE_ROOT"]) / "environment")
cache = folder / "pico-wireless.local"
DIRECT_FOLDER = folder / "direct"
port = "5555"
AUTO_RETRY_SECONDS = 10
WINDOWS_DISCOVERY_TTL = 3
windows_server_snapshot = (float("-inf"), [])
COMPANION_PACKAGE = "com.picoforge.linkdesk.companion"
MIN_COMPANION_VERSION = 85_000
COMPANION_STATUS_TTL = 45
TLS_SERVICE = "_adb-tls-connect._tcp"
LEGACY_SERVICE = "_adb._tcp"
WIRELESS_SWITCH_WAITS = (1.5, 2.5, 3.5, 5.0)
WIRELESS_SWITCH_RETRIES = 3
WIFI_BSSID = re.compile(r"[0-9a-f]{2}(?::[0-9a-f]{2}){5}", re.I)
WIFI_CONNECTED = re.compile(r'^\s*Wifi is connected to "(.*)"\s*$')
WIFI_SCAN_ROW = re.compile(r"^\s*([0-9a-f]{2}(?::[0-9a-f]{2}){5})\s+\S+\s+\S+\s+\S+\s+(.+?)\s*$", re.I)
INVALID_WIFI_BSSIDS = {"00:00:00:00:00:00", "02:00:00:00:00:00", "ff:ff:ff:ff:ff:ff"}


def windows_servers():
    """Match the logged-in user's adb.exe -L arguments to actual loopback listeners."""
    script = r"""
$ErrorActionPreference = 'Stop'
$sid = [System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value
$servers = @{}
foreach ($process in (Get-CimInstance Win32_Process -Filter "Name='adb.exe'")) {
    if ([string]$process.CommandLine -like "*linkdesk-network-only-*") { continue }
    $match = [regex]::Match([string]$process.CommandLine, '(?:^|\s)"?-L"?\s+"?tcp:(?:127\.0\.0\.1:|localhost:)?([0-9]{1,5})"?(?:\s|$)')
    if (-not $match.Success) {
        $match = [regex]::Match([string]$process.CommandLine, '(?:^|\s)"?-P"?\s+"?([0-9]{1,5})"?\s+nodaemon\s+server(?:\s|$)')
    }
    if (-not $match.Success) { continue }
    $portNumber = [int]$match.Groups[1].Value
    try {
        $owner = Invoke-CimMethod -InputObject $process -MethodName GetOwnerSid
        if ($owner.Sid -eq $sid) { $servers[[int]$process.ProcessId] = $portNumber }
    } catch { continue }
}
if ($servers.Count) {
    foreach ($tcp in (Get-NetTCPConnection -State Listen -LocalAddress 127.0.0.1 -ErrorAction SilentlyContinue)) {
        if ($servers[[int]$tcp.OwningProcess] -eq $tcp.LocalPort) { $tcp.LocalPort }
    }
}
"""
    powershell = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    try:
        result = subprocess.run(
            [str(powershell), "-NoLogo", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden",
             "-Command", script], capture_output=True, text=True, errors="replace", timeout=6,
            check=True, creationflags=0x08000000)  # CREATE_NO_WINDOW
    except (OSError, subprocess.SubprocessError):
        return []
    return sorted({int(value) for value in result.stdout.splitlines()
                   if re.fullmatch(r"[0-9]{1,5}", value) and 0 < int(value) <= 65535})


def local_servers(*, prefer_recent=False):
    """Inspect only local TCP listeners belonging to this user's adb processes."""
    if windows:
        global windows_server_snapshot
        checked_at, servers = windows_server_snapshot
        if prefer_recent and time.monotonic() - checked_at < WINDOWS_DISCOVERY_TTL:
            return list(servers)
        servers = windows_servers()
        windows_server_snapshot = (time.monotonic(), list(servers))
        return servers
    if sys.platform != "darwin":
        return []
    try:
        result = subprocess.run(
            ["/usr/sbin/lsof", "-w", "-nP", "-a", "-u", str(os.getuid()),
             "-c", "/^adb$/", "-iTCP", "-sTCP:LISTEN", "-Fpcn"],
            capture_output=True, text=True, timeout=3)
    except (OSError, subprocess.TimeoutExpired):
        return []
    listeners = {}
    pid = None
    for line in result.stdout.splitlines():
        if line.startswith("p") and line[1:].isdigit():
            pid = line[1:]
        if pid and line.startswith("n127.0.0.1:"):
            value = line.rsplit(":", 1)[1]
            if value.isdecimal() and 0 < int(value) <= 65535:
                listeners.setdefault(pid, set()).add(int(value))
    if not listeners:
        return []
    # adb forward also creates listeners. Match the daemon's explicit -L or foreground -P listener.
    try:
        processes = subprocess.run(
            ["/bin/ps", "-ww", "-p", ",".join(listeners), "-o", "pid=,args="],
            capture_output=True, text=True, timeout=2)
    except (OSError, subprocess.TimeoutExpired):
        return []
    servers = set()
    committed_private = recorded_network_server()
    for line in processes.stdout.splitlines():
        match = re.search(r"^\s*(\d+)\s+.*? -L tcp:(?:127\.0\.0\.1:|localhost:)?(\d+)(?:\s|$)", line)
        if not match:
            match = re.search(r"^\s*(\d+)\s+.*? -P (\d+) nodaemon server(?:\s|$)", line)
        if match and int(match[2]) in listeners.get(match[1], set()):
            server = int(match[2])
            # A candidate cannot become a route merely by appearing in lsof before publication.
            if server == committed_private or " --one-device linkdesk-network-only" not in line:
                servers.add(server)
    return sorted(servers)


def _adb_snapshot(server, service):
    # Read just the first smart-socket frame; never start a server on a stale port.
    try:
        with socket.create_connection(("127.0.0.1", server), timeout=1.5) as sock:
            sock.sendall(b"%04x" % len(service) + service)
            with sock.makefile("rb") as stream:
                if stream.read(4) != b"OKAY":
                    return None
                size = int(stream.read(4), 16)
                if not 0 <= size <= 65535:
                    return None
                raw = stream.read(size)
                if len(raw) != size:
                    return None
    except (OSError, ValueError):
        return None
    return raw


def server_devices(server):
    raw = _adb_snapshot(server, b"host:devices-l")
    if raw is None:
        return None
    rows = []
    for line in raw.decode(errors="replace").splitlines():
        row = line.split()
        if len(row) < 2:
            continue
        state = row[1]
        if state in ("device", "offline", "unauthorized", "authorizing", "connecting",
                     "recovery", "rescue", "sideload", "bootloader", "host", "no"):
            rows.append(row)
    return rows


def via(server, *args):
    return adb(*args) if server is None else adb("-P", str(server), *args)


def adb(*args):
    exe = Path(__file__).with_name("adb.exe") if windows else "adb"
    result = subprocess.run([str(exe), *args], timeout=90 if "install" in args else 12, check=True,
                            creationflags=subprocess.CREATE_NO_WINDOW if windows else 0,
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return result.stdout.decode("utf-8").replace("\r\n", "\n").strip()


def shell(target, *args, server=None):
    return via(server, "-s", target, "shell", *args)


def companion_command(server, device, command, timeout):
    adb = str(Path(__file__).with_name("adb.exe")) if windows else "adb"
    return subprocess.run([adb, *(["-P", str(server)] if server else []), "-s", device, "shell", "-T", "sh"],
                          input=(command + "\n").encode(), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          timeout=timeout, creationflags=subprocess.CREATE_NO_WINDOW if windows else 0)


def certificate_pin(cert):
    return hashlib.sha256(ssl.PEM_cert_to_DER_cert(cert.read_text("ascii"))).hexdigest()


def computer_name():
    # A Mac's network hostname can be a reverse-DNS address, not its sharing name.
    try:
        if sys.platform == "darwin":
            raw = subprocess.check_output(["/usr/sbin/scutil", "--get", "ComputerName"],
                                          encoding="utf-8", stderr=subprocess.DEVNULL, timeout=2)
        elif windows:
            raw = os.environ.get("COMPUTERNAME") or socket.gethostname()
        else:
            raw = socket.gethostname()
        value = "".join(c for c in raw if c.isprintable()).strip()[:64]
        try:
            ipaddress.ip_address(value)
        except ValueError:
            return value
    except (OSError, UnicodeError, subprocess.SubprocessError):
        pass
    return ""


def wireless_heartbeat(server, device, pin, secret, online):
    status = "true" if online else "false"
    timestamp = time.time_ns() // 1_000_000
    payload = f"VRLinkDeskWirelessHeartbeat/v1\n{pin}\n{timestamp}\n{status}"
    key = secret.encode("ascii")
    proof = hmac.new(key, payload.encode("ascii"), hashlib.sha256).hexdigest()
    name_fields = ""
    name = computer_name()
    if name:
        encoded = base64.urlsafe_b64encode(name.encode("utf-8")).decode("ascii").rstrip("=")
        name_proof = hmac.new(key, f"{payload}\n{encoded}".encode("ascii"), hashlib.sha256).hexdigest()
        name_fields = f" --es computerName {encoded} --es nameProof {name_proof}"
    result = companion_command(server, device, f"am broadcast --user current --receiver-foreground --include-stopped-packages "
                               f"-n {COMPANION_PACKAGE}/.WirelessHeartbeat "
                               f"--es pin {pin} --es timestamp {timestamp} --es proof {proof} --ez online {status}{name_fields}",
                               timeout=4)
    return not result.returncode and b"Broadcast completed: result=1" in result.stdout.splitlines()


def _paired_broadcast(server, device, pin, secret, action, host=""):
    nonce = os.urandom(32).hex()
    domain = "VRLinkDeskPairingRelease" if action == "PAIRING_RELEASE" else "VRLinkDeskPairingConfirmation"
    payload = f"{domain}/v1\n{pin}\n{nonce}".encode("ascii")
    proof = hmac.new(secret.encode("ascii"), payload, hashlib.sha256).hexdigest()
    if host:
        address(host)
    return companion_command(server, device,
                               f"am broadcast --user current --receiver-foreground --include-stopped-packages "
                               f"-a {COMPANION_PACKAGE}.{action} "
                               f"-n {COMPANION_PACKAGE}/.WirelessHeartbeat --es pin {pin} "
                               f"--es nonce {nonce} --es proof {proof}" + (f" --es host {host}" if host else ""),
                               timeout=4)


def pairing_receipt(server, device, pin, secret, action, *, host=""):
    if not all(isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) for value in (pin, secret)):
        return 0, ""
    result = _paired_broadcast(server, device, pin, secret, action, host)
    if not result.returncode:
        for line in result.stdout.splitlines():
            match = re.fullmatch(rb'Broadcast completed: result=([1-5])'
                                 rb'(?:, data="?([a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12})"?)?', line)
            if match:
                data = match[2].decode("ascii") if match[2] else ""
                return int(match[1]), data
    return 0, ""


def confirm_pairing(server, device, pin, secret, *, host=""):
    return pairing_receipt(server, device, pin, secret, "PAIRING_CONFIRMATION", host=host)[0] == 1


def pairing_status(token, server, device, peer, *, failures=None):
    def failed(reason):
        _observe("PAIR", "未通过：" + {
            "SECRET": "本机凭据检查", "IDENTITY": "设备身份核验", "CERTIFICATE": "电脑证书读取",
            "RECEIPT": "助手回执检查", "REVISION": "回执版本检查", "SDK": "系统能力检查",
            "MISSING": "助手安装检查", "COMPANION": "助手版本或签名检查",
        }.get(reason, "配对核验"))
        if failures is not None:
            failures.append(reason)
        return 0

    secret = wireless_heartbeat_secret(peer, token)
    if not secret:
        return failed("SECRET")
    stage = "IDENTITY"
    try:
        model = verify_auto_peer(token, server, device)
        if not model:
            return failed(stage)
        stage = "CERTIFICATE"
        pin = certificate_pin(DIRECT_FOLDER / "server.pem")
        stage = "RECEIPT"
        result, revision = pairing_receipt(server, device, pin, secret, "PAIRING_STATUS")
        _observe("PAIR", "收到有效结果 " + _switch(bool(result)) + " 含版本 " + _switch(bool(revision)))
        if (not result and peer.get("headsetToken") == token
                and companion_sleeping(device, server)):
            return failed("RECEIPT")
        stage = "SDK"
        setup = supports_wireless_setup(device, server, model)
        stage = "COMPANION"
        state = companion_state(device, server, token, setup, refresh=result in (2, 3, 4, 5))
        if state == "update":
            return -1
        if state != "ready":
            return failed("MISSING" if state == "missing" else stage)
        if not result or not revision:
            return failed("REVISION" if result else "RECEIPT")
        # Absence or conflict cannot identify the headset for an unbound legacy record.
        if result in (3, 4) and peer.get("headsetToken") != token:
            return failed("LEGACY")
        return result
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        return failed(stage)


def wireless_heartbeat_secret(peer, headset):
    if not isinstance(peer, dict) or not isinstance(headset, str) or not re.fullmatch(r"[0-9a-f]{64}", headset):
        return ""
    # Legacy pairings omitted the headset identity. The receiver must still verify this pairing's signature.
    if peer.get("headsetToken", "") not in ("", headset):
        return ""
    secret = peer.get("token")
    return secret if isinstance(secret, str) and re.fullmatch(r"[0-9a-f]{64}", secret) else ""


def report_wireless_disconnect(headset, links):
    try:
        peer = json.loads((DIRECT_FOLDER / "peer.json").read_text("utf-8"))
        secret = wireless_heartbeat_secret(peer, headset)
        if not secret:
            return
        pin = certificate_pin(DIRECT_FOLDER / "server.pem")
    except (OSError, KeyError, AttributeError, TypeError, ValueError):
        return
    for server, target in links:
        try:
            if verify_auto_peer(headset, server, target) and wireless_heartbeat(server, target, pin, secret, False):
                return
        except (OSError, RuntimeError, subprocess.SubprocessError):
            continue


# Keep every identity check, but pay for a single ADB round trip per check.
IDENTITY_COMMAND = ("getprop ro.product.model; getprop ro.product.manufacturer; "
                    "getprop ro.product.brand; getprop ro.serialno; echo END; "
                    "getprop ro.build.display.id; getprop ro.build.version.release; echo VERSION_END")
SPACE_PRO_IDENTITY_COMMAND = ("echo BEGIN; getprop ro.product.vendor.model; "
                              "getprop ro.product.vendor.manufacturer; getprop ro.product.vendor.brand; "
                              "getprop ro.adb.secure; echo END")
PICO_BRANDS = {"pico", "pico interactive", "pico technology", "picoxr", "pico vr"}
NO_USB_HEADSET = "未检测到 USB 头显。请检查数据线和 USB 调试。"
USB_QUERY_FAILED = "无法查询 USB 头显，请检查调试工具和连接后重试。"
MULTIPLE_USB_HEADSETS = "检测到多台 USB 头显，请在「我的设备」选择一台头显。"
USB_SELECTION_HELP = "请检查头显的 USB 调试授权，并确认其他安卓调试设备或模拟器未占用连接。无需拔掉键鼠、U 盘等普通外设。"
USB_SELECTION_UNCERTAIN = "无法确认是否只有一台 USB 头显。" + USB_SELECTION_HELP


class UnsupportedDevice(RuntimeError):
    """Complete identity from an authorized device of another brand."""


class HeadsetIdentity(tuple):
    """Keep the existing (token, model) API without exposing the serial in repr."""
    def __new__(cls, manufacturer, brand, model, serial, system_version=""):
        item = super().__new__(cls, (hashlib.sha256(serial.encode()).hexdigest(), model))
        item.details = dict(manufacturer=manufacturer, brand=brand, model=model, serial=serial)
        if system_version:
            item.details["systemVersion"] = system_version
        return item


def device_identity(device, server, token):
    current = identity(device, server)
    if current[0] != token or not getattr(current, "details", None):
        raise RuntimeError("头显身份已变化，请重新核对设备。")
    return current.details


def check_binding(peer, token, details):
    if peer and peer.get("headsetToken") == token and "deviceIdentity" in peer:
        saved = peer["deviceIdentity"]
        if not isinstance(saved, dict) or not details or saved.get("serial") != details["serial"]:
            raise RuntimeError("头显序列号与配对记录不一致，请核对设备。")


class IdentityUnavailable(RuntimeError):
    """No usable response yet. Never represents an observed identity mismatch."""


QUEST_BRANDS = {"oculus", "meta", "meta platforms", "meta platforms, inc."}
PICO_MODELS = {
    "B3110", "PICOSPACEPRO", "A8110", "A8G10", "PICO4", "PICO4PRO",
    "PICO4ULTRA", "PICO4ENTERPRISE", "PICO4ULTRAENTERPRISE", "PICO4E",
    "A9210", "A7H10", "A7H10EYE", "NEO3", "PICONEO3", "PICONEO3LINK",
    "PICONEO3PRO", "PICONEO3PROEYE",
}
QUEST_MODELS = {"QUEST", "QUEST2", "QUEST3", "QUEST3S", "QUESTPRO"}
VR_FEATURE_COMMAND = "pm list features"


def model_family(model):
    key = re.sub(r"[\s_-]+", "", model.upper())
    if key in PICO_MODELS:
        return "pico"
    if re.sub(r"^(META|OCULUS)", "", key) in QUEST_MODELS:
        return "quest"
    return None


def supports_new_model(target, server):
    # Unknown models need an independent headset signal. Do not treat a
    # manufacturer name alone as evidence that an accessory is a headset.
    try:
        features = shell(target, VR_FEATURE_COMMAND, server=server).splitlines()
    except (OSError, ValueError, subprocess.SubprocessError):
        raise IdentityUnavailable("无法查询新型号的头显能力。") from None
    if not any(line.startswith("feature:") for line in features):
        raise IdentityUnavailable("无法查询新型号的头显能力。")
    return any(line.partition("=")[0].strip() in {
        "feature:android.hardware.vr.headtracking", "feature:android.hardware.xr.headtracking"
    } for line in features)


def identity(target, server=None):
    try:
        fields = shell(target, IDENTITY_COMMAND, server=server).splitlines()
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        _usb_note("身份查询" + _failure_type(error))
        raise IdentityUnavailable("无法读取头显身份，请检查调试连接。") from None
    if len(fields) < 5 or fields[4] != "END":
        _usb_note("身份字段不完整")
        raise IdentityUnavailable("无法核验头显身份，请检查连接。")
    model, manufacturer, brand, serial, _ = (field.strip() for field in fields[:5])
    family = model_family(model)
    brands = {manufacturer.casefold(), brand.casefold()} - {"", "unknown", "null"}
    pico = bool(brands & PICO_BRANDS)
    quest = bool(brands & QUEST_BRANDS)
    _usb_note("型号 " + _model_label(model) + " 厂商 " + ("匹配" if (pico and family == "pico") or (quest and family == "quest") else "待核验" if brands else "缺失")
              + " 序列号有效 " + _switch(serial.casefold() not in ("", "unknown", "null", "0123456789abcdef")))
    message = "未识别到 PICO 或 Quest 头显，请检查型号和授权。"
    if not model or model.casefold() in ("unknown", "null"):
        raise IdentityUnavailable("无法读取设备型号，请检查调试连接。")
    if family == "pico" and model.upper() == "B3110" and not pico:
        _usb_note("需核对备用厂商字段")
        try:
            vendor = [field.strip().casefold() for field in
                      shell(target, SPACE_PRO_IDENTITY_COMMAND, server=server).splitlines()]
        except (OSError, ValueError, subprocess.SubprocessError):
            raise RuntimeError("无法读取 PICO Space Pro 的厂商信息，请检查调试连接。") from None
        pico = (len(vendor) == 6 and vendor[0] == "begin" and vendor[-1] == "end"
                and vendor[1] in ("b3110", "pico space pro") and bool(set(vendor[2:4]) & PICO_BRANDS)
                and vendor[4] == "1")
    if family and not (pico if family == "pico" else quest):
        _usb_note("型号与厂商不符")
        raise RuntimeError(message)
    if not family:
        if not brands:
            raise IdentityUnavailable("无法核验设备厂商，请检查调试连接。")
        # A firmware update can rename all three product fields. Only a
        # verified supported model with an exact live binding survives this.
        peer = paired_peer() or {}
        saved = peer.get("deviceIdentity") or {}
        renamed = (isinstance(saved, dict) and saved.get("serial") == serial
                   and isinstance(saved.get("model"), str) and model_family(saved["model"])
                   and peer.get("headsetToken") == hashlib.sha256(serial.encode()).hexdigest()
                   and not pairing_revoked(peer["headsetToken"]))
        if not renamed and (not (pico or quest) or not supports_new_model(target, server)):
            raise UnsupportedDevice(message)
    if serial.casefold() in ("", "unknown", "null", "0123456789abcdef"):
        _usb_note("硬件序列号无效")
        raise RuntimeError("无法核验头显序列号。")
    # Optional OS metadata must not make a verified headset identity unavailable.
    system_version = ""
    if len(fields) == 8 and fields[-1] == "VERSION_END":
        display_id, android_release = (field.strip() for field in fields[5:7])
        if pico and display_id.casefold() not in ("", "unknown", "null"):
            system_version = display_id if display_id.casefold().startswith("pico os ") else f"PICO OS {display_id}"
        elif android_release.casefold() not in ("", "unknown", "null"):
            system_version = f"Android {android_release}"
    return HeadsetIdentity(manufacturer, brand, model, serial, system_version)


def display(model):
    key = model.upper().replace(" ", "").replace("_", "")
    if key in ("A8110", "A8G10"):
        key = "PICO4"
    if key == "A9210":
        key = "PICO4ULTRA"
    return {"B3110": ("PICO Space Pro", "space-pro.png"),
            "PICOSPACEPRO": ("PICO Space Pro", "space-pro.png"),
            "PICO4ULTRA": ("PICO 4 Ultra", "ultra.png"),
            "PICO4": ("PICO 4", "four.png")}.get(key, (model, ""))


def address(ip):
    host = ipaddress.IPv4Address(ip)
    if not any(host in ipaddress.ip_network(net) for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")):
        raise RuntimeError("请使用可信局域网的内网地址。")
    return f"{host}:{port}"


def peers(server=None, *, include_inactive=False):
    return [row for line in via(server, "devices", "-l").splitlines()[1:]
            if len(row := line.split()) >= 2 and (include_inactive or row[1] == "device")]


def mdns_name(value):
    # Keep the instance (and thus serial) case-sensitive. Only the local
    # domain and terminal root dot are optional across ADB mDNS backends.
    name = value.rstrip(".")
    return name[:-6] if name.casefold().endswith(".local") else name


def possible_usb(serial):
    name = mdns_name(serial).casefold()
    return (":" not in serial and not serial.startswith("emulator-")
            and not name.endswith(("." + TLS_SERVICE, "." + LEGACY_SERVICE, "._adb-tls-pairing._tcp")))


# Diagnostics observe the current selection only. Never log raw ADB output,
# serials, server addresses, device names, SSIDs, or arbitrary exception text.
_usb_trace = ContextVar("usb_trace", default=None)
_observations = ContextVar("connection_observations", default=None)
_STAGES = {"WIFI": "无线诊断", "SETUP": "准备诊断", "AUTO": "重连诊断", "PAIR": "配对诊断"}


def _observe(kind, fact):
    """Collect fixed facts for passive state and explicit operation logs."""
    bucket = _observations.get()
    if bucket is not None:
        parts = bucket.setdefault(kind, [])
        if fact in parts or len(parts) >= 20:
            return
        parts.append(fact)
    if events.current():
        events.step(_STAGES[kind], "recorded", kind + "_DIAGNOSTIC", _diag_text([fact]))


def _failure_type(error):
    if isinstance(error, (TimeoutError, subprocess.TimeoutExpired)):
        return "超时"
    if isinstance(error, subprocess.CalledProcessError):
        return "命令返回失败"
    if isinstance(error, OSError):
        return "系统调用失败"
    return "结果不可用"


def _usb_note(text):
    trace = _usb_trace.get()
    if trace is not None:
        trace.append(text)


def _diag_text(parts):
    # Bound the UI and clipboard cost while preserving the final decision.
    text = "识别版本 101；" + "；".join(parts)
    if len(text) > 1024:
        text = text[:640].rsplit("；", 1)[0] + "；中间记录省略；" + text[-345:].split("；", 1)[-1]
    return text


def _switch(value):
    return "未知" if value is None else ("是" if value else "否")


def _model_label(model):
    key = re.sub(r"[\s_-]+", "", model.upper())
    if key in PICO_MODELS:
        return "B3110" if key == "PICOSPACEPRO" else "NEO3" if "NEO3" in key else key
    if model_family(model) == "quest":
        return key[key.index("QUEST"):]
    return "其他"


def probe_usb(routes, query_failed, *, requested=None, view=None):
    parts = [f"调试服务 {len(routes)}", "查询异常 " + _switch(query_failed)]
    marker = _usb_trace.set(parts)
    try:
        usb, hint = select_usb(routes, query_failed, requested=requested, view=view)
        parts.append("选中型号 " + _model_label(usb[3]) if usb else "未选中头显")
        return usb, hint
    except RuntimeError:
        parts.append("已停止选择")
        raise
    finally:
        _usb_trace.reset(marker)
        text = _diag_text(parts)
        if view is not None:
            view["usbDiagnostic"] = text
        events.step("USB 诊断", "recorded", "USB_DIAGNOSTIC", text)



def _usb_path(server, transport_id):
    try:
        path = via(server, "-t", transport_id, "get-devpath")
    except (ValueError, OSError, subprocess.SubprocessError):
        return False
    return bool(re.fullmatch(r"usb:\S+", path, re.I))


def _present_usb_serials():
    """Read present USB device instances only, never historical registry entries."""
    if not windows:
        return set()
    import ctypes
    try:
        cm = ctypes.WinDLL("cfgmgr32", winmode=0x800)
        size = ctypes.c_ulong()
        flags = 0x101  # CM_GETIDLIST_FILTER_ENUMERATOR | CM_GETIDLIST_FILTER_PRESENT
        if cm.CM_Get_Device_ID_List_SizeW(ctypes.byref(size), "USB", flags) or not 0 < size.value <= 1048576:
            return set()
        data = ctypes.create_unicode_buffer(size.value)
        if cm.CM_Get_Device_ID_ListW("USB", data, size, flags):
            return set()
        return {item.rsplit("\\", 1)[-1].casefold() for item in data[:].split("\0")
                if re.fullmatch(r"USB\\VID_[0-9A-F]{4}&PID_[0-9A-F]{4}\\[^\\&]+", item, re.I)}
    except (OSError, AttributeError):
        return set()


def _probe_unmarked(server, ids, rows, multiple_usb):
    # A missing snapshot is not evidence of USB. First exclude unsupported
    # hardware, then independently prove the transport of each headset.
    supported = {}
    excluded = {}
    for name, tid in ids.items():
        try:
            current = identity(name, server)
        except UnsupportedDevice:
            _usb_note("跳过不支持的设备")
            excluded[name] = "UNSUPPORTED"
            continue
        except (ValueError, OSError, RuntimeError, subprocess.SubprocessError):
            _usb_note("候选身份核验失败")
            continue
        supported[name] = (tid, getattr(current, "details", {}).get("serial"))
    _usb_note(f"逐台核验支持头显 {len(supported)}")
    if not supported:
        return {}
    present = _present_usb_serials()
    local_count = sum(possible_usb(row[0]) for row in rows)
    proven = {}
    for name, (tid, hardware) in supported.items():
        if _usb_path(server, tid):
            _usb_note("传输路径确认有线")
        elif hardware and name.casefold() == hardware.casefold() and name.casefold() in present:
            _usb_note("系统在场设备序列号匹配")
        elif multiple_usb and local_count == len(ids) == 2:
            _usb_note("调试服务明确报告两条有线连接")
        else:
            continue
        proven[name] = "USB"
    if proven:
        fresh = server_devices(server)
        if fresh is None or sorted(fresh) != sorted(rows):
            _usb_note("核验期间连接列表变化")
            return {}
        proven.update(excluded)
    return proven


def _transport_types(server, rows, *, fallback=False, multiple_usb=False):
    # Both snapshots must describe the same daemon, serial and transport generation.
    if server is None:
        if any(os.environ.get(name) for name in ("ADB_SERVER_SOCKET", "ANDROID_ADB_SERVER_ADDRESS",
                                                 "ANDROID_ADB_SERVER_PORT")):
            _usb_note("调试服务地址已重定向，无法核对同一服务快照")
            return {}
        server = 5037
    ids = {}
    for row in rows:
        if row[1] != "device" or not possible_usb(row[0]):
            continue
        fields = [field.split(":")[1] for field in row if re.fullmatch(r"transport_id:[1-9][0-9]*", field)]
        if len(fields) > 1 or (fields and fields[0] in ids.values()):
            _usb_note("原因 01 传输标识重复")
            raise RuntimeError(USB_SELECTION_UNCERTAIN)
        if fields:
            ids[row[0]] = fields[0]
    if not ids:
        _usb_note("缺少传输标识")
        return {}
    raw = _adb_snapshot(server, b"host:track-devices-proto-text")
    if not raw:
        _usb_note("传输类型快照不可用")
        if fallback and len(ids) >= 2:
            return _probe_unmarked(server, ids, rows, multiple_usb)
        return {}
    result = {}
    seen = set()
    blocked = set()
    by_id = {tid: name for name, tid in ids.items()}
    for block in re.findall(r"(?m)^device \{\r?\n(.*?)^\}", raw.decode(errors="replace"), re.S):
        pairs = re.findall(r"(?m)^\s*(serial|connection_type|transport_id|state): ([^\r\n]+)", block)
        fields = dict(pairs)
        if len(fields) != len(pairs):
            _usb_note("原因 02 快照字段重复")
            raise RuntimeError(USB_SELECTION_UNCERTAIN)
        serial = fields.get("serial", "")
        if not re.fullmatch(r'"[^"\\]+"', serial):
            continue
        serial = serial[1:-1]
        owner = by_id.get(fields.get("transport_id"))
        if owner and owner != serial:
            blocked.add(owner)
        if serial in ids and (fields.get("connection_type") == "SOCKET"
                              or fields.get("state") not in (None, "DEVICE")
                              or fields.get("transport_id") not in (None, ids[serial])):
            blocked.add(serial)
        # ADB may retain a previous generation after a replug. Match only
        # active candidates; a duplicate live serial remains ambiguous.
        if serial not in ids or fields.get("state") == "OFFLINE":
            continue
        if serial in seen:
            _usb_note("原因 03 快照存在重复在线设备")
            raise RuntimeError(USB_SELECTION_UNCERTAIN)
        seen.add(serial)
        if (ids[serial] == fields.get("transport_id") and fields.get("state") == "DEVICE"
                and fields.get("connection_type") in ("USB", "SOCKET")):
            result[serial] = fields["connection_type"]
    if windows and fallback and len(ids) >= 2 and not result:
        # An incomplete snapshot cannot prove USB. Never override conflicting records.
        eligible = {name: tid for name, tid in ids.items() if name not in blocked}
        _usb_note(f"快照未匹配当前传输；可逐台核验 {len(eligible)} 冲突 {len(blocked)}")
        if eligible:
            return _probe_unmarked(server, eligible, rows, multiple_usb=False)
    return result


def usb_candidates(server, rows):
    # Inactive generations are not selectable. Two live transports with the
    # same adb serial cannot be addressed reliably with adb -s.
    all_rows = rows
    rows = [row for row in rows if row[1] == "device"]
    names = [row[0] for row in rows if possible_usb(row[0])]
    if len(names) != len(set(names)):
        _usb_note("原因 04 同一调试服务出现重复设备名")
        raise RuntimeError(USB_SELECTION_UNCERTAIN)
    confirmed = {row[0] for row in rows if possible_usb(row[0])
                 and any(field.startswith("usb:") for field in row)}
    unresolved = set(names) - confirmed
    _usb_note(f"明确有线 {len(confirmed)} 待确认 {len(unresolved)}")
    if unresolved:
        ambiguous = False
        multiple_usb = False
        try:
            serial = via(server, "-d", "get-serialno")
            _usb_note("单设备查询命中候选 " + _switch(serial in unresolved))
            if serial in unresolved:
                confirmed.add(serial)
                unresolved.remove(serial)
        except subprocess.CalledProcessError as error:
            detail = str(error.stderr or error.stdout or "").casefold()
            ambiguous = "more than one device" in detail or "more than one usb device" in detail
            multiple_usb = "more than one usb device" in detail
            _usb_note("单设备查询返回多个设备" if ambiguous else "单设备查询命令返回失败")
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            _usb_note("单设备查询" + _failure_type(error))
        if unresolved:
            transports = _transport_types(server, all_rows, fallback=ambiguous and not confirmed,
                                          multiple_usb=multiple_usb)
            _usb_note(f"核验确认有线 {list(transports.values()).count('USB')} 网络 {list(transports.values()).count('SOCKET')}")
            confirmed.update(key for key in unresolved if transports.get(key) == "USB")
            unresolved.difference_update(transports)
            if ambiguous and unresolved and not confirmed:
                _usb_note("原因 05 多条连接且无法核实有线类型")
                raise RuntimeError(USB_SELECTION_UNCERTAIN)
    return confirmed, unresolved


def _verified_usb(candidates, *, requested=None, view=None):
    # The adb name addresses a transport. Only a verified hardware identity
    # groups routes, and two different live devices on one daemon stay distinct.
    devices = {}
    details = {}
    sources = set()
    for serial, servers in candidates.items():
        _usb_note(f"候选设备 {len(servers)} 条路径")
        verified = None
        unsupported = False
        problem = USB_QUERY_FAILED
        for server in servers:
            try:
                current = identity(serial, server)
            except UnsupportedDevice:
                _usb_note("跳过不支持的设备")
                unsupported = True
                continue
            except RuntimeError as error:
                problem = str(error)
                _usb_note("身份读取失败" if isinstance(error, IdentityUnavailable) else "身份不符合要求")
                continue
            except (OSError, ValueError, subprocess.SubprocessError):
                continue
            token, model = current
            _usb_note("序列号已核验 " + _model_label(model))
            profile = getattr(current, "details", None)
            if verified and verified != token:
                _usb_note("原因 06 跨服务硬件身份不一致")
                raise RuntimeError("同一 USB 序列在多个调试服务中的头显身份不一致，已停止连接。")
            if (server, token) in sources:
                _usb_note("原因 07 同一服务重复硬件序列号")
                raise RuntimeError(USB_SELECTION_UNCERTAIN)
            sources.add((server, token))
            verified = token
            devices.setdefault(token, (server, serial, token, model))
            details.setdefault(token, profile)
        if verified and unsupported:
            _usb_note("原因 08 跨服务支持状态不一致")
            raise RuntimeError(USB_SELECTION_UNCERTAIN)
        if not verified and not unsupported:
            _usb_note("原因 09 候选设备身份读取或核验失败")
            raise RuntimeError(USB_SELECTION_UNCERTAIN if len(candidates) > 1 else problem)
    if not devices:
        raise UnsupportedDevice("未识别到 PICO 或 Quest 头显，请检查型号和授权。")

    peer = paired_peer() or {}
    if view is not None and len(devices) > 1:
        view["usbChoices"] = [dict(details[t], token=t) for t in sorted(devices) if details[t]]
    if requested is not None:
        if requested not in devices:
            raise RuntimeError("所选头显已断开，请刷新设备列表。")
        selected = requested
    elif len(devices) == 1:
        selected = next(iter(devices))
    else:
        try:
            selected = (folder / "selected-usb.local").read_text("ascii").strip()
        except (OSError, UnicodeError):
            selected = ""
        if selected not in devices:
            selected = peer.get("headsetToken")
            if selected not in devices or pairing_revoked(selected):
                raise RuntimeError(MULTIPLE_USB_HEADSETS)
    if view is not None:
        view["deviceIdentity"] = details[selected]
    if not pairing_revoked(selected):
        check_binding(peer, selected, details[selected])
    return devices[selected]


def _unsupported_usb(serial, server):
    try:
        identity(serial, server)
    except UnsupportedDevice:
        return True
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        pass
    return False


def select_usb(routes, query_failed, *, requested=None, view=None):
    candidates = {}
    unresolved = {}
    states = set()
    for index, (server, rows) in enumerate(routes.items(), 1):
        local = [r for r in rows if possible_usb(r[0])]
        active = [r for r in local if r[1] == "device"]
        marked = sum(any(f.startswith("usb:") for f in r) for r in active)
        kind = "默认" if server in (None, 5037) else "其他"
        _usb_note(f"服务 {index} {kind} 在线 {len(active)} 有线标记 {marked} "
                  f"未授权 {sum(r[1] in ('no', 'unauthorized', 'authorizing') for r in local)} "
                  f"离线 {sum(r[1] == 'offline' for r in local)} 网络或模拟器 {len(rows)-len(local)}")
        states.update(row[1] for row in local)
        confirmed, uncertain = usb_candidates(server, rows)
        _usb_note(f"确认有线 {len(confirmed)} 类型待定 {len(uncertain)}")
        for serial in uncertain:
            unresolved.setdefault(serial, []).append(server)
        for serial in sorted(confirmed):
            candidates.setdefault(serial, []).append(server)
    for serial in unresolved.keys() - candidates.keys():
        if all(_unsupported_usb(serial, server) for server in unresolved[serial]):
            continue
        if len(candidates.keys() | unresolved.keys()) > 1:
            _usb_note("原因 10 其他设备传输类型未确认")
            raise RuntimeError(USB_SELECTION_UNCERTAIN)
        raise RuntimeError(USB_QUERY_FAILED)
    if candidates:
        return _verified_usb(candidates, requested=requested, view=view), ""
    if "unauthorized" in states or "no" in states or "authorizing" in states:
        return None, "USB 调试尚未授权，请在头显内允许这台电脑调试。"
    if "offline" in states:
        return None, "USB 头显当前离线，请唤醒头显并重新插拔数据线。"
    return None, USB_QUERY_FAILED if query_failed else NO_USB_HEADSET


def read_records():
    if not cache.exists():
        return {}
    raw = cache.read_text(encoding="utf-8").strip()
    if raw.startswith("{"):
        return json.loads(raw)
    token, ip = raw.split()
    return {token: [ip, "B3110"]}


def save(records, token, ip, model):
    records.pop(token, None)
    records[token] = [ip, model]
    cache.parent.mkdir(parents=True, exist_ok=True)
    tmp = cache.with_suffix(".tmp-" + str(os.getpid()))
    tmp.write_text(json.dumps(records), encoding="utf-8")
    tmp.replace(cache)


def advertised(server, token):
    """Only use legacy ADB advertisements whose serial matches our USB record."""
    for service, _, endpoint, _ in reversed(auto_services(server, token)):
        if service == LEGACY_SERVICE:
            return endpoint.partition(":")[0]
    return ""


def auto_path(token):
    return folder / ("auto-wireless-" + token + ".local")


def auto_state(token):
    if not re.fullmatch(r"[0-9a-f]{64}", token):
        return {}
    try:
        return json.loads(auto_path(token).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


def reconnect_task(state):
    task = events.Task("连接与配对", "无线调试自动重连")
    pending = state.get("waitingTask")
    if isinstance(pending, dict) and re.fullmatch("[0-9a-f]{32}", str(pending.get("id", ""))):
        start = pending.get("start")
        if type(start) in (int, float) and 0 < start <= task.started_at:
            task.id = pending["id"]
            task.started -= task.started_at - start
            task.started_at = start
    return task


def save_auto(token, *, enabled, enrolled=False, paused=False, retry_at=0, tls_endpoint="",
              reconnect_result="", prepared=None, waiting_task=None):
    path = auto_path(token)
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(saved, dict):
            saved = {}
    except (OSError, ValueError, TypeError):
        saved = {}
    if prepared is None:
        prepared = bool(saved.get("prepared", False))
    extra = {}
    if waiting_task and enabled and not paused:
        extra["waitingTask"] = dict(id=waiting_task.id, start=waiting_task.started_at)
    elif saved.get("waitingTask") and reconnect_result in ("", "WIFI_AUTO_WAITING") and enabled and not paused:
        extra["waitingTask"] = saved["waitingTask"]
        reconnect_result = "WIFI_AUTO_WAITING"
    temporary = path.with_suffix(".tmp-" + str(os.getpid()))
    temporary.write_text(json.dumps(dict(enabled=enabled, enrolled=enrolled or enabled,
                                         paused=paused, retryAt=retry_at, tlsEndpoint=tls_endpoint,
                                         reconnectResult=reconnect_result, **extra,
                                         prepared=bool(prepared or enrolled or enabled))), encoding="utf-8")
    temporary.replace(path)
    if saved.get("waitingTask") and (paused or not enabled):
        reconnect_task(saved).finish("cancelled", "WIFI_AUTO_CANCELLED", "已停止等待无线连接。")


def finish_pending_reconnect(token):
    with auto_lock(token):
        state = auto_state(token)
        if state.get("waitingTask") and state.get("enabled") and not state.get("paused"):
            save_auto(token, enabled=True, enrolled=True, tls_endpoint=state.get("tlsEndpoint", ""),
                      reconnect_result="WIFI_AUTO_VERIFIED")
            reconnect_task(state).finish("succeeded", "WIFI_AUTO_VERIFIED", "已核验头显无线调试连接。")


@contextmanager
def file_lock(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as lock:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        yield


def auto_lock(token):
    """Serialize one headset's opt-in, reconnect and stop across status processes."""
    return file_lock(auto_path(token).with_suffix(".lock"))


def valid_tls_port(value):
    return bool(isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{3,4}", value)
                and 1024 <= int(value) <= 65535 and value != port)


def resolve_tls_endpoint(token, server, endpoint, host=""):
    """Map a connected named mDNS transport to its numeric LAN endpoint."""
    if not isinstance(endpoint, str) or not endpoint:
        return ""
    if ":" in endpoint:
        return endpoint
    target = mdns_name(endpoint)
    for service, candidate_server, value, service_name in auto_services(server, token):
        if service == TLS_SERVICE and candidate_server == server and service_name.rstrip(".") == target:
            return value
    try:
        value = shell(endpoint, "getprop", "service.adb.tls.port", server=server).strip()
        if not valid_tls_port(value):
            return ""
        try:
            fields = shell(endpoint, "ip", "-4", "-o", "addr", "show", "wlan0", server=server).split()
            if "inet" in fields:
                host = fields[fields.index("inet") + 1].split("/")[0]
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            pass
        host = str(host).partition(":")[0]
        address(host)
        return f"{host}:{value}"
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        return ""


def commit_verified_connection(token, records, host, model, endpoint, *, server=None):
    """Persist a verified transport so the next status refresh and USB removal keep it."""
    save(records, token, host, model)
    if not re.fullmatch(r"[0-9a-f]{64}", token):
        return
    with auto_lock(token):
        previous = auto_state(token)
        resolved = resolve_tls_endpoint(token, server, endpoint, host) or previous.get("tlsEndpoint", "")
        save_auto(token, enabled=bool(previous.get("enabled", False)), enrolled=True, paused=False,
                  retry_at=0, tls_endpoint=resolved, prepared=True)


REVOKED_PAIRING = "头显已撤销本机配对，请通过 USB 重新配对。"
UNVERIFIED_PAIRING = "暂时无法核验头显配对，请保持头显在线或使用 USB。"
MISSING_PAIRING = "请先通过 USB 将这台电脑与头显配对。"
OTHER_COMPUTER_PAIRED = "头显已配对其他电脑，请先在头显助手中解除原配对，再连接这台电脑。"
LEGACY_PAIRING_SELECTION = "头显有多条旧配对，请先在头显助手中选择要保留的电脑。"
PAIRING_UPDATE_REQUIRED = "请通过 USB 升级头显助手后，继续配对或使用无线调试。"


class PairingProbeError(RuntimeError):
    messages = {
        "SECRET": "本机配对凭据缺失或与头显不匹配。",
        "IDENTITY": "无法确认头显身份或 ADB 调试授权。",
        "CERTIFICATE": "无法读取本机配对证书。",
        "RECEIPT": "未收到有效的头显配对回执。",
        "REVISION": "头显配对回执缺少有效的版本标识。",
        "SDK": "无法读取头显系统版本。",
        "COMPANION": "未能核验头显助手的签名、版本或入口。",
        "MISSING": "头显上未找到配对助手。",
        "LEGACY": "旧配对记录无法确认头显身份。",
        "CHANGED": "核验期间本机配对记录已变化。",
    }

    def __init__(self, reason):
        super().__init__(UNVERIFIED_PAIRING)
        self.code = "WIFI_PAIRING_" + reason
        self.message = self.messages[reason]
        self.advice = UNVERIFIED_PAIRING


def pairing_problem(status):
    return {-1: PAIRING_UPDATE_REQUIRED, 4: OTHER_COMPUTER_PAIRED, 5: LEGACY_PAIRING_SELECTION}.get(
        status, UNVERIFIED_PAIRING)


def revoked_path(token):
    return folder / ("pairing-revoked-" + token + ".local")


def pairing_revoked(token):
    return bool(token and re.fullmatch(r"[0-9a-f]{64}", token) and revoked_path(token).is_file() is True)


def paired_peer():
    try:
        return json.loads((DIRECT_FOLDER / "peer.json").read_text("utf-8"))
    except FileNotFoundError:
        return None


def legacy_revocation_path():
    return DIRECT_FOLDER / "revoked-legacy-pairing.local"


def legacy_revocation_unbound():
    try:
        return not legacy_revocation_path().read_text("ascii")
    except FileNotFoundError:
        return False


def revoke_pairing(token, peer, server=None, *, disconnect=True):
    if not token or not re.fullmatch(r"[0-9a-f]{64}", token):
        return
    with auto_lock(token):
        revoke_pairing_locked(token, peer, server, disconnect)


def revoke_pairing_locked(token, peer, server, disconnect=True):
    if paired_peer() != peer:
        return
    revoked_path(token).touch()
    save_auto(token, enabled=False, paused=True)
    if not peer.get("headsetToken"):
        legacy_revocation_path().write_text(token, "ascii")
    if disconnect:
        disconnect_revoked_wifi(token, server)


def disconnect_revoked_wifi(token, server=None):
    if token:
        try:
            disconnect_paired_wifi_locked(token, {5037, recorded_network_server(), server} - {None})
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            # The marker blocks every LinkDesk route even if a transport is already down.
            pass


def companion_sleeping(device, server):
    """True only when the headset assistant process is confirmed not running.

    PICO fully stops the assistant when its spatial window closes and blocks
    background starts from broadcasts and JobScheduler. A missing receipt from
    such a stopped process is expected; callers still require a bound peer and
    an identity-verified transport before relaxing the receipt check.
    """
    return companion_running(device, server) is False


def companion_running(device, server, token=None):
    """Read process liveness only. An inconclusive probe never proves a stop."""
    prefix = "getprop ro.serialno; " if token else ""
    try:
        result = companion_command(
            server, device,
            prefix + f"rc=127; if command -v pidof >/dev/null 2>&1; then pidof {COMPANION_PACKAGE} >/dev/null 2>&1; rc=$?; fi; "
            'if [ "$rc" -eq 0 ]; then echo RUNNING; elif names=$(ps -A -o NAME 2>/dev/null); then '
            f'if echo "$names" | grep -Fxq {COMPANION_PACKAGE}; then echo RUNNING; '
            'elif [ "$?" -eq 1 ] && [ "$rc" -eq 1 ] && echo "$names" | grep -Fxq system_server; '
            'then echo STOPPED; else echo UNAVAILABLE; fi; else echo UNAVAILABLE; fi',
            timeout=2 if token else 4)
    except (OSError, subprocess.SubprocessError):
        return None
    lines = [line.strip() for line in result.stdout.decode("utf-8", errors="replace").splitlines() if line.strip()]
    if token and (len(lines) != 2 or hashlib.sha256(lines.pop(0).encode()).hexdigest() != token):
        return None
    if not result.returncode and len(lines) == 1:
        return {"RUNNING": True, "STOPPED": False}.get(lines[0])
    return None


def require_wireless_pairing(token, server, transport, *, locked=False, require_receipt=False, live_receipts=None):
    if pairing_revoked(token):
        raise RuntimeError(REVOKED_PAIRING)
    peer = paired_peer()
    if legacy_revocation_unbound() and not (isinstance(peer, dict) and peer.get("headsetToken")):
        raise RuntimeError(REVOKED_PAIRING)
    if not isinstance(peer, dict) or peer.get("headsetToken", "") not in ("", token):
        raise RuntimeError(MISSING_PAIRING)
    verified_profile = None
    if "deviceIdentity" in peer:
        verified_profile = device_identity(transport, server, token)
        check_binding(peer, token, verified_profile)
    failures = []
    status = pairing_status(token, server, transport, peer, failures=failures)
    # A transport switch may interrupt a probe. Repeat the entire challenge once,
    # only for this same bound peer. Never use a previous success as authorization.
    if (status == 0 and peer.get("headsetToken") == token and not pairing_revoked(token)
            and paired_peer() == peer):
        status = pairing_status(token, server, transport, peer, failures=failures)
    if status in (2, 3, 4):
        (revoke_pairing_locked if locked else revoke_pairing)(token, peer, server)
    if status == 4:
        raise RuntimeError(OTHER_COMPUTER_PAIRED)
    if pairing_revoked(token):
        raise RuntimeError(REVOKED_PAIRING)
    if (not require_receipt and status == 0 and failures and failures[-1] == "RECEIPT"
            and peer.get("headsetToken") == token and companion_sleeping(transport, server)):
        if pairing_revoked(token):
            raise RuntimeError(REVOKED_PAIRING)
        if paired_peer() != peer:
            raise PairingProbeError("CHANGED")
        return verified_profile
    if status == 0 and failures:
        raise PairingProbeError(failures[-1])
    if status != 1:
        raise RuntimeError(pairing_problem(status))
    if paired_peer() != peer:
        raise PairingProbeError("CHANGED")
    if live_receipts is not None:
        live_receipts.add((server, transport))
    return verified_profile


@contextmanager
def disconnect_lock(token):
    with ExitStack() as stack:
        try:
            stack.enter_context(auto_lock(token))
        except OSError:
            # A missing local lock must not block an explicit ADB disconnect.
            pass
        yield


def matching_instance(instance, token):
    if not re.fullmatch(r"adb-[A-Za-z0-9_-]+", instance):
        return False
    label = instance[4:]
    return any(hashlib.sha256(candidate.encode()).hexdigest() == token
               for candidate in (label, label.rsplit("-", 1)[0]))


def auto_services(server, token):
    try:
        services = via(server, "mdns", "services")
    except (OSError, subprocess.SubprocessError):
        return []
    candidates = []
    for row in services.splitlines():
        # Bonjour appends a collision number while the old port is still cached.
        parts = row.split()
        if len(parts) == 4 and re.fullmatch(r"\([1-9][0-9]*\)", parts[1]):
            parts.pop(1)
        if len(parts) != 3:
            continue
        instance, service, endpoint = parts
        # Different ADB mDNS backends may include the fully qualified local domain.
        service = mdns_name(service).casefold()
        if service not in (TLS_SERVICE, LEGACY_SERVICE) or not matching_instance(instance, token):
            continue
        host, _, service_port = endpoint.partition(":")
        try:
            address(host)
        except (ValueError, RuntimeError):
            continue
        if service == TLS_SERVICE and not valid_tls_port(service_port):
            continue
        if service == LEGACY_SERVICE and service_port != port:
            continue
        candidates.append((service, server, endpoint, f"{instance}.{service}"))
    return candidates


def disconnect_paired_wifi(token):
    """Pause background attempts before enumerating links, including private ADB servers."""
    if not token or not re.fullmatch(r"[0-9a-f]{64}", token):
        return False
    with auto_lock(token):
        state = auto_state(token)
        if state.get("enrolled"):
            save_auto(token, enabled=state.get("enabled", False), enrolled=True,
                      paused=True, tls_endpoint=state.get("tlsEndpoint", ""))
        servers = set(local_servers()) | {5037}
        recorded = recorded_network_server()
        if recorded:
            servers.add(recorded)
        return disconnect_paired_wifi_locked(token, servers)


def disconnect_paired_wifi_locked(token, servers):
    verified = True
    for server in sorted(servers):
        for serial, status, *_ in server_devices(server) or []:
            if status != "device" or possible_usb(serial) or serial.startswith("emulator-"):
                continue
            try:
                digest, _ = identity(serial, server)
            except (OSError, RuntimeError, subprocess.SubprocessError):
                verified = False
                continue
            if digest != token:
                continue
            try:
                via(server, "disconnect", serial)
            except (OSError, subprocess.SubprocessError):
                raise RuntimeError("无线调试断开失败，请重试解除配对。") from None
            if any(row[:2] == [serial, "device"] for row in server_devices(server) or []):
                raise RuntimeError("无线调试仍在连接，请重试解除配对。")
    return verified


def verified_online_route(token, routes):
    for server, rows in routes.items():
        for row in rows:
            if len(row) < 2 or row[1] != "device":
                continue
            instance, service, suffix = mdns_name(row[0]).partition("." + TLS_SERVICE)
            if service and not suffix and matching_instance(instance, token):
                if verify_auto_peer(token, server, row[0]):
                    return server, row[0]
                continue
            host, _, number = row[0].partition(":")
            if not re.fullmatch(r"[0-9]{1,5}", number) or not 0 < int(number) <= 65535:
                continue
            try:
                address(host)
            except (ValueError, RuntimeError):
                continue
            if verify_auto_peer(token, server, row[0]):
                return server, row[0]
    return None


def verify_auto_peer(token, server, transport, *, connecting=False):
    try:
        current = identity(transport, server)
        digest, model = current
        if digest == token:
            check_binding(paired_peer(), token, getattr(current, "details", None))
        if digest == token and shell(transport, "getprop", "ro.adb.secure", server=server) == "1":
            return model
    except (IdentityUnavailable, OSError, subprocess.SubprocessError) as exc:
        if connecting:
            raise IdentityUnavailable("无线调试通道尚未返回头显身份。") from exc
    except RuntimeError:
        pass
    return ""


class PairedTLSError(RuntimeError):
    def __init__(self, code, message, advice):
        super().__init__(message + advice)
        self.code = code
        self.message = message
        self.advice = advice


def paired_tls_transport(token, server, endpoint, *, disconnect_mismatch=False):
    """Return a verified model, or an empty string only for this server's route failure."""
    result = ""
    state = ""
    try:
        existing = next((row[1] for row in peers(server, include_inactive=True) if row[0] == endpoint), "")
        for attempt in range(2):
            if attempt or existing != "device":
                try:
                    result = via(server, "connect", endpoint).lower()
                except subprocess.CalledProcessError as error:
                    result = ((error.stdout or b"") + b" " + (error.stderr or b"")).decode("utf-8", errors="replace").lower()
                reply = next((label for marker, label in (
                    ("unauthorized", "尚未授权"), ("authenticate", "认证失败"),
                    ("refused", "连接被拒绝"), ("10061", "连接被拒绝"),
                    ("timed out", "连接超时"), ("10060", "连接超时"),
                    ("no route", "无路由"), ("unreachable", "网络不可达"),
                    ("10065", "网络不可达"), ("10051", "网络不可达"),
                    ("already connected", "已有连接"), ("connected", "已发起连接"),
                    ("10054", "连接被重置"), ("10053", "本机中止连接"),
                    ("10013", "本机拒绝网络访问"), ("reset by peer", "连接被重置"),
                    ("failed", "连接失败"), ("cannot", "无法连接"),
                ) if marker in result), "返回结果待核验")
                _observe("WIFI", f"加密连接尝试 {attempt + 1}：{reply}")
            if any(reason in result for reason in ("no route", "unreachable", "10065", "10051")):
                return ""
            if "refused" in result or "10061" in result:
                raise PairedTLSError("WIFI_TLS_REFUSED", "头显拒绝了无线调试连接。",
                                     "请在头显确认无线调试已开启，再点击连接。")
            for delay in (0, .35, .8, 1, 1.5):
                if delay:
                    time.sleep(delay)
                state = next((row[1] for row in peers(server, include_inactive=True) if row[0] == endpoint), "")
                status_label = {
                    "device": "在线", "offline": "离线", "unauthorized": "尚未授权",
                    "connecting": "连接中", "authorizing": "授权中", "": "无目标传输",
                }.get(state, "其他状态")
                _observe("WIFI", f"加密连接尝试 {attempt + 1}：传输{status_label}")
                if state == "device":
                    try:
                        model = verify_auto_peer(token, server, endpoint, connecting=True)
                    except IdentityUnavailable as exc:
                        _observe("WIFI", "加密传输在线；头显身份暂未返回")
                        if delay < 1.5:
                            continue
                        raise PairedTLSError("WIFI_PRIVATE_QUERY_FAILED", str(exc), "请保持头显唤醒并检查网络。") from exc
                    if model:
                        _observe("WIFI", f"加密连接尝试 {attempt + 1}：已核验原配对头显")
                        return model
                    if (disconnect_mismatch and (attempt or not existing)
                            and (result == "connected" or result == f"connected to {endpoint}")):
                        try:
                            via(server, "disconnect", endpoint)
                        except (OSError, subprocess.SubprocessError):
                            pass
                    raise PairedTLSError("WIFI_TLS_IDENTITY_MISMATCH", "未能核验原配对头显的身份或调试授权。",
                                         "请确认当前头显及无线调试状态。")
                if state == "unauthorized" or "authenticate" in result or "unauthorized" in result:
                    break
            if windows and state == "offline" and "authenticate" not in result and "unauthorized" not in result:
                # The original server can keep reconnecting an offline TCP transport
                # while our private server is trying to authenticate the same endpoint.
                import win_tls
                win_tls.release_offline(sys.modules[__name__], server, endpoint)
                break
            if windows and ("failed" in result or "cannot" in result or "10060" in result):
                _observe("WIFI", "调试服务连接失败；停止重复请求同一服务")
                break
            if (attempt or state != "offline" or "authenticate" in result
                    or "unauthorized" in result):
                break
            # A stale ADB transport can survive a successful connect command.
            _observe("WIFI", "加密传输仍离线；重新建立目标端点连接")
            via(server, "disconnect", endpoint)
    except (OSError, subprocess.SubprocessError) as error:
        raise PairedTLSError("WIFI_PRIVATE_QUERY_FAILED", "本机专用无线调试服务未返回连接结果。",
                             "请检查 VR LinkDesk 的本地网络权限后重试。") from error
    if state == "unauthorized" or "authenticate" in result or "unauthorized" in result:
        raise PairedTLSError("WIFI_TLS_UNAUTHORIZED", "头显未确认本机的无线调试授权。",
                             "请在当前头显检查授权提示，再点击连接。")
    if state == "offline":
        raise PairedTLSError("WIFI_TLS_OFFLINE", "头显无线调试传输仍离线。",
                             "请唤醒头显，确认无线调试已开启后重试。")
    if windows and not state:
        raise PairedTLSError("WIFI_TLS_NO_TRANSPORT", "调试服务未建立头显无线连接。",
                             "请重新插拔一次 USB，待头显显示已连接后再点「连接」。若仍失败，请检查无线调试授权和 adb.exe 网络权限。")
    raise PairedTLSError("WIFI_TLS_HANDSHAKE_FAILED", "头显无线调试握手未完成。",
                         "请在头显检查无线调试状态后重试。")


def private_listener(pid, server):
    try:
        result = subprocess.run(
            ["/usr/sbin/lsof", "-w", "-nP", "-a", "-p", str(pid),
             f"-iTCP@127.0.0.1:{server}", "-sTCP:LISTEN", "-Fp"],
            capture_output=True, text=True, timeout=1)
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0 and f"p{pid}" in result.stdout.splitlines()


def owns_private_listener(process, server):
    return process.poll() is None and private_listener(process.pid, server)


def private_owner_records():
    try:
        obj = json.loads((folder / "network-server-owners.local").read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(obj, list):
        return {}
    return {row["port"]: row for row in obj
            if isinstance(row, dict) and type(row.get("port")) is int and 0 < row["port"] < 65536
            and type(row.get("pid")) is int and row["pid"] > 1
            and isinstance(row.get("nonce"), str) and re.fullmatch(r"[0-9a-f]{32}", row["nonce"])}


def save_private_owners(owners):
    write_network_marker("network-server-owners.local", json.dumps(list(owners.values())))


def private_process_matches(owner):
    try:
        result = subprocess.run(
            ["/bin/ps", "-ww", "-p", str(owner["pid"]), "-o", "args="],
            capture_output=True, text=True, timeout=1)
    except (OSError, subprocess.SubprocessError):
        return None
    if not result.stdout.strip():
        return False if result.returncode == 1 else None
    args = private_server_arguments(owner["port"], owner["nonce"])
    return result.returncode == 0 and result.stdout.strip().endswith(" " + " ".join(args[1:]))


def private_server_arguments(server, nonce):
    return ["adb", "-L", f"tcp:{server}", "--one-device",
            "linkdesk-network-only-" + nonce, "nodaemon", "server"]


def retire_private_servers(owners, active):
    for server, owner in list(owners.items()):
        if server == active:
            continue
        match = private_process_matches(owner)
        if match is False:
            del owners[server]
            continue
        if match is None or not private_listener(owner["pid"], server) or server_devices(server) != []:
            continue
        try:
            sessions = subprocess.run(
                ["/usr/sbin/lsof", "-w", "-nP", "-a", "-p", str(owner["pid"]),
                 "-iTCP", "-sTCP:ESTABLISHED", "-Fp"],
                capture_output=True, text=True, timeout=1)
            if (sessions.returncode == 1 and not sessions.stdout.strip() and not sessions.stderr.strip()
                    and private_process_matches(owner) and private_listener(owner["pid"], server)):
                os.kill(owner["pid"], signal.SIGTERM)
        except ProcessLookupError:
            del owners[server]
        except (OSError, subprocess.SubprocessError):
            continue


def stop_private_candidate(process):
    """Stop only the foreground child created for this attempt."""
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def start_private_candidate():
    try:
        server = free_network_port()
        nonce = uuid.uuid4().hex
        process = subprocess.Popen(
            private_server_arguments(server, nonce),
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            env={**os.environ, "ADB_MDNS_AUTO_CONNECT": "0"}, start_new_session=True)
    except OSError as error:
        raise PairedTLSError("WIFI_PRIVATE_START_FAILED", "无法启动本机专用无线调试服务。",
                             "请检查应用资源及本地网络权限后重试。") from error
    try:
        for delay in (0, .1, .2, .4, .6):
            if delay:
                time.sleep(delay)
            if owns_private_listener(process, server) and server_devices(server) is not None:
                break
        else:
            raise PairedTLSError("WIFI_PRIVATE_START_FAILED", "未能确认新的专用无线调试服务已启动。",
                                 "请检查本机调试工具和本地网络权限后重试。")
        return server, process, nonce
    except BaseException:
        stop_private_candidate(process)
        raise


def recover_paired_tls(token, endpoint, failed_servers=()):
    """Keep the recorded daemon until a current-version private child verifies the same headset."""
    host, _, service_port = endpoint.partition(":")
    try:
        with socket.create_connection((host, int(service_port)), timeout=2):
            pass
    except (OSError, ValueError):
        return None
    with file_lock(folder / "network-server.lock"):
        previous = recorded_network_server()
        if previous is not None and previous not in failed_servers and server_devices(previous) is not None:
            model = paired_tls_transport(token, previous, endpoint)
            if model:
                return previous, endpoint, endpoint, model, TLS_SERVICE
        events.step("恢复专用无线服务", "running", "WIFI_PRIVATE_REFRESH",
                    "正在验证新的专用无线调试服务。")
        process = None
        committed = False
        owners = private_owner_records()
        recorded_candidate = False
        try:
            server, process, nonce = start_private_candidate()
            owners[server] = dict(port=server, pid=process.pid, nonce=nonce, generation=installed_generation())
            try:
                save_private_owners(owners)
            except OSError as error:
                raise PairedTLSError("WIFI_PRIVATE_SAVE_FAILED", "无法登记新建的专用调试进程。",
                                     "请检查应用数据目录权限后重试。") from error
            recorded_candidate = True
            model = paired_tls_transport(token, server, endpoint)
            if not model:
                raise PairedTLSError("WIFI_PRIVATE_ROUTE_FAILED", "新的专用无线调试服务仍无法访问头显。",
                                     "请检查 VR LinkDesk 和调试工具的本地网络权限后重试。")
            try:
                save_network_server(server)
            except OSError as error:
                raise PairedTLSError("WIFI_PRIVATE_SAVE_FAILED", "已验证无线连接，但无法保存专用服务。",
                                     "请检查应用数据目录权限后重试。") from error
            committed = True
            retire_private_servers(owners, server)
            try:
                save_private_owners(owners)
            except OSError:
                pass  # A cleanup bookkeeping failure must not invalidate the verified connection.
            events.step("恢复专用无线服务", "succeeded", "WIFI_PRIVATE_VERIFIED",
                        "已核验原配对头显并启用新的专用无线服务。")
            return server, endpoint, endpoint, model, TLS_SERVICE
        except PairedTLSError as error:
            events.step("恢复专用无线服务", "failed", error.code, error.message, error.advice)
            raise
        finally:
            if process is not None and not committed:
                stop_private_candidate(process)
                if recorded_candidate:
                    del owners[server]
                    try:
                        save_private_owners(owners)
                    except OSError:
                        pass


def auto_route(token, routes, attempt, tls_endpoint="", *, tls_only=False):
    """Return only a transport whose identity was verified over authorized ADB."""
    remembered = []
    checked = set()
    if isinstance(tls_endpoint, str):
        host, _, tls_port = tls_endpoint.partition(":")
        # Older enrollments also stored their explicit legacy endpoint here.
        # Never let that entry satisfy a system TLS discovery request.
        legacy = tls_port == port and not tls_only
        if host and (valid_tls_port(tls_port) or legacy):
            try:
                address(host)
            except (ValueError, RuntimeError):
                pass
            else:
                service = LEGACY_SERVICE if legacy else TLS_SERVICE
                remembered = [(service, server, tls_endpoint, "") for server in routes]
                for _, server, endpoint, _ in remembered:
                    if any(row[0] == endpoint for row in routes[server]):
                        checked.add((server, endpoint))
                        model = verify_auto_peer(token, server, endpoint)
                        if model:
                            return server, endpoint, endpoint, model, service
    # Verify live transports before asking ADB to perform network discovery.
    for server, rows in routes.items():
        for row in rows:
            transport = row[0]
            instance, found, rest = mdns_name(transport).partition("." + TLS_SERVICE)
            if found and not rest and matching_instance(instance, token):
                checked.add((server, transport))
                model = verify_auto_peer(token, server, transport)
                if model:
                    return server, transport, transport, model, TLS_SERVICE
    discovery_servers = routes if attempt else [
        server for server, rows in routes.items()
        if any(":" in row[0] or mdns_name(row[0]).endswith("." + LEGACY_SERVICE) for row in rows)]
    candidates = sorted((candidate for server in discovery_servers for candidate in auto_services(server, token)
                         if (not tls_only or candidate[0] == TLS_SERVICE)
                         and (candidate[0] != TLS_SERVICE or valid_tls_port(candidate[2].partition(":")[2]))),
                        key=lambda candidate: candidate[0] != TLS_SERVICE)
    for service, server, endpoint, service_name in candidates:
        for row in routes[server]:
            transport = row[0]
            if (server, transport) not in checked and (transport == endpoint or mdns_name(transport) == service_name):
                checked.add((server, transport))
                model = verify_auto_peer(token, server, transport)
                if model:
                    return server, transport, endpoint, model, service
    _observe("WIFI", f"服务发现查询数 {len(discovery_servers)} 加密候选 {sum(c[0] == TLS_SERVICE for c in candidates)}"
             + f" 普通候选 {sum(c[0] != TLS_SERVICE for c in candidates)} 缓存路径 {len(remembered)}")
    candidates = remembered + candidates
    if not attempt or not candidates:
        return None

    tried = set()
    # A reboot can rotate both the IP and the TLS port. Keep route failures
    # associated with the advertised endpoint, not just the pre-reboot cache.
    tls_no_route = {}
    for service, server, endpoint, service_name in reversed([x for x in candidates if x[0] == TLS_SERVICE] or candidates):
        if (server, endpoint) in tried or len(tried) >= 3:
            continue
        if any(row[0] == endpoint or mdns_name(row[0]) == service_name for row in routes[server]):
            continue
        tried.add((server, endpoint))
        try:
            result = via(server, "connect", endpoint).lower()
            reply = next((label for marker, label in (
                ("unauthorized", "尚未授权"), ("authenticate", "认证失败"), ("refused", "连接被拒绝"),
                ("timed out", "连接超时"), ("no route", "无路由"), ("unreachable", "网络不可达"),
                ("failed", "连接失败"), ("cannot", "无法连接"), ("connected to", "已连接待核验身份"),
            ) if marker in result), "返回结果待核验")
            _observe("WIFI", f"尝试 {len(tried)} " + ("加密" if service == TLS_SERVICE else "普通") + "通道：" + reply)
            if service == TLS_SERVICE and any(
                    reason in result for reason in ("no route", "unreachable")):
                tls_no_route.setdefault(endpoint, set()).add(server)
                continue
            for delay in (0, .35, .8):
                if delay:
                    time.sleep(delay)
                for row in peers(server):
                    transport = row[0]
                    if transport == endpoint or mdns_name(transport) == service_name:
                        try:
                            model = verify_auto_peer(token, server, transport, connecting=True)
                        except IdentityUnavailable as exc:
                            if delay < .8:
                                break
                            raise PairedTLSError("WIFI_PRIVATE_QUERY_FAILED", str(exc), "请保持头显唤醒并检查网络。") from exc
                        if model:
                            return server, transport, endpoint, model, service
                        if result.strip() in ("connected", f"connected to {endpoint}"):
                            via(server, "disconnect", transport)
                        return None
        except subprocess.CalledProcessError as error:
            _observe("WIFI", f"尝试 {len(tried)} 无线命令返回失败")
            details = b" ".join(value for value in (error.stdout, error.stderr) if isinstance(value, bytes))
            if service == TLS_SERVICE and any(
                    reason in details.lower() for reason in (b"no route", b"unreachable")):
                _observe("WIFI", "加密通道网络不可达")
                tls_no_route.setdefault(endpoint, set()).add(server)
        except (OSError, subprocess.SubprocessError) as error:
            _observe("WIFI", f"尝试 {len(tried)} 无线查询" + _failure_type(error))
    if sys.platform == "darwin":
        for endpoint, failed_servers in tls_no_route.items():
            recovered = recover_paired_tls(token, endpoint, failed_servers)
            if recovered:
                return recovered
    return None


def supports_wireless_setup(device, server, model):
    if model != "B3110":
        return False
    sdk = shell(device, "getprop", "ro.build.version.sdk", server=server)
    return sdk.isdigit() and int(sdk) >= 36


def supports_wireless_control(device, server):
    try:
        sdk = shell(device, "getprop", "ro.build.version.sdk", server=server)
        if re.fullmatch(r"[1-9][0-9]*", sdk):
            return int(sdk) >= 30
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    raise PairedTLSError("WIFI_CAPABILITY_UNKNOWN", "无法读取头显 Android 系统版本。",
                         "请保持 USB 调试连接，唤醒头显后重试。")


def supports_system_wireless(device, server, model, *, spatial=None, control=None):
    """Keep the proven Space Pro route independent of package or UI selection."""
    if spatial is None:
        try:
            spatial = supports_wireless_setup(device, server, model)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            raise PairedTLSError("WIFI_CAPABILITY_UNKNOWN", "无法读取头显 Android 系统版本。",
                                 "请保持 USB 调试连接，唤醒头显后重试。") from error
    if spatial:
        return True
    if control is None:
        control = supports_wireless_control(device, server)
    if not control:
        return False
    try:
        reply = shell(device, "cmd", "adb", "is-wifi-supported", server=server)
    except subprocess.CalledProcessError as error:
        # Old vendor ROMs can lack this read-only AOSP command.
        message = b" ".join((error.stdout or b"", error.stderr or b"")).lower()
        if b"unknown command" in message and b"can't find service" not in message:
            return False
        raise PairedTLSError("WIFI_CAPABILITY_UNKNOWN", "无法核验系统无线调试能力。",
                             "请保持 USB 调试连接，唤醒头显后再试。") from error
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise PairedTLSError("WIFI_CAPABILITY_UNKNOWN", "无法核验系统无线调试能力。",
                             "请保持 USB 调试连接，唤醒头显后再试。") from error
    if reply in ("true", "false"):
        return reply == "true"
    if reply.lower().startswith("unknown command"):
        return False
    raise PairedTLSError("WIFI_CAPABILITY_UNKNOWN", "系统无线调试能力返回异常。",
                         "请保持 USB 调试授权并唤醒头显后重试。")


def wireless_setup_action(description, action, *args, **kwargs):
    try:
        return action(*args, **kwargs)
    except subprocess.TimeoutExpired:
        raise RuntimeError(description + "超时。请保持 USB 连接并唤醒头显，然后重试。") from None
    except UnicodeDecodeError:
        raise RuntimeError(description + "失败，头显返回了无法识别的 UTF-8 数据。") from None
    except (OSError, subprocess.SubprocessError):
        raise RuntimeError(description + "失败。请检查 USB 调试授权和头显状态。") from None


def verify_wireless_usb(device, server, token):
    rows = wireless_setup_action("核验 USB 连接", peers, server, include_inactive=True)
    confirmed, unresolved = usb_candidates(server, rows)
    if device in confirmed:
        unresolved = {s for s in unresolved if not _unsupported_usb(s, server)}
    if len(confirmed) > 1 and not unresolved:
        confirmed = {_verified_usb({serial: [server] for serial in confirmed})[1]}
    if confirmed != {device} or unresolved - confirmed or not verify_auto_peer(token, server, device):
        raise RuntimeError("USB 头显已变化，已停止设置。")


def parse_wifi_connected_ssid(status):
    for line in status.splitlines():
        match = WIFI_CONNECTED.fullmatch(line)
        if match and match.group(1).strip() not in ("", "<unknown ssid>"):
            return match.group(1)
    return ""


def parse_wifi_status_bssid(status):
    match = re.search(r"\bBSSID:\s*([0-9a-f]{2}(?::[0-9a-f]{2}){5})\b", status, re.I)
    return match.group(1).lower() if match else ""


def parse_wifi_scan_bssids(results, ssid):
    matches = []
    for line in results.splitlines():
        row = WIFI_SCAN_ROW.match(line)
        if not row:
            continue
        name = re.split(r"\s+\[", row.group(2), maxsplit=1)[0].strip()
        if len(name) >= 2 and name[0] == name[-1] == '"':
            name = name[1:-1]
        if name == ssid:
            bssid = row.group(1).lower()
            if bssid not in INVALID_WIFI_BSSIDS and bssid not in matches:
                matches.append(bssid)
    return matches


def wifi_approval_succeeded(reply):
    return bool(re.search(r"Parcel\(\s*(?:0x)?0{8}\b", reply or "", re.I))


def approve_current_wifi(device, server):
    def cmd(description, *args):
        return wireless_setup_action(description, shell, device, *args, server=server)

    events.step("授权当前 Wi-Fi 网络", "running", "WIFI_NETWORK_AUTHORIZE",
                "正在通过 USB 读取并授权头显当前连接的 Wi-Fi 网络。")
    status = cmd("读取当前 Wi-Fi 网络", "cmd", "wifi", "status")
    ssid = parse_wifi_connected_ssid(status)
    if not ssid:
        events.step("授权当前 Wi-Fi 网络", "failed", "WIFI_NETWORK_UNAVAILABLE",
                    "未能读取头显当前连接的 Wi-Fi 网络。")
        raise PairedTLSError("WIFI_NETWORK_UNAVAILABLE", "头显当前未连接可识别的 Wi-Fi。",
                             "请在头显上连接 Wi-Fi 并保持 USB 连接后重试。")
    current = parse_wifi_status_bssid(status)
    try:
        cmd("扫描当前 Wi-Fi 接入点", "cmd", "wifi", "start-scan")
    except RuntimeError:
        pass
    points = []
    for attempt in range(10):
        time.sleep(.5 if attempt else .15)
        try:
            results = cmd("读取当前 Wi-Fi 接入点", "cmd", "wifi", "list-scan-results")
        except RuntimeError:
            break
        found = parse_wifi_scan_bssids(results, ssid)
        if found:
            points = found
            break
    if current and current not in points and current not in INVALID_WIFI_BSSIDS:
        points.append(current)
    if not points:
        events.step("授权当前 Wi-Fi 网络", "failed", "WIFI_NETWORK_NOT_FOUND",
                    "未能发现当前 Wi-Fi 的接入点信息。")
        raise PairedTLSError("WIFI_NETWORK_NOT_FOUND", "未能发现头显当前 Wi-Fi 的接入点。",
                             "请关闭并重新打开头显 Wi-Fi，保持 USB 连接后重试。")
    accepted = []
    failures = []
    for index, bssid in enumerate(points):
        if index:
            time.sleep(1)
        reply = cmd("授权当前 Wi-Fi 接入点", "service", "call", "adb", "4", "i32", "1", "s16", bssid)
        if wifi_approval_succeeded(reply):
            accepted.append(bssid)
        else:
            failures.append((bssid, reply.strip()))
    if not accepted:
        events.step("授权当前 Wi-Fi 网络", "failed", "WIFI_NETWORK_APPROVAL_FAILED",
                    "系统未接受当前 Wi-Fi 的无线调试授权。")
        raise PairedTLSError("WIFI_NETWORK_APPROVAL_FAILED", "系统未授权当前 Wi-Fi 接入点。",
                             "请确认头显当前 Wi-Fi 正常连接，并保持 USB 调试授权后重试。")
    if failures:
        # A phone can expose the same SSID on several bands; authorizing every discovered
        # BSSID is optional once the system accepted at least one current network entry.
        events.step("授权当前 Wi-Fi 网络", "succeeded", "WIFI_NETWORK_AUTHORIZED",
                    f"已授权当前 Wi-Fi 的 {len(accepted)} 个接入点，其余 {len(failures)} 个接入点未接受。")
        return accepted
    events.step("授权当前 Wi-Fi 网络", "succeeded", "WIFI_NETWORK_AUTHORIZED",
                f"已授权当前 Wi-Fi 的 {len(accepted)} 个接入点。")
    return accepted


def configure_wireless(device, server, token, *, approve_network=None):
    def cmd(description, *args):
        return wireless_setup_action(description, shell, device, *args, server=server)

    verify_wireless_usb(device, server, token)
    cmd("授予头显助手无线调试设置权限", "pm", "grant", COMPANION_PACKAGE, "android.permission.WRITE_SECURE_SETTINGS")
    if "android.permission.WRITE_SECURE_SETTINGS: granted=true" not in cmd(
        "核验头显助手无线调试设置权限", "dumpsys", "package", COMPANION_PACKAGE
    ):
        raise RuntimeError("系统未授予头显助手无线调试设置权限。")
    _observe("SETUP", "无线调试设置权限核验通过")
    sdk = cmd("读取头显 Android 系统版本", "getprop", "ro.build.version.sdk").strip()
    _observe("SETUP", "系统接口级别 " + (sdk if re.fullmatch("[0-9]{1,3}", sdk) else "未知"))
    if sdk == "36" and approve_network is not False:
        whitelist = cmd("将头显助手加入电池优化白名单", "cmd", "deviceidle", "whitelist",
                        "+" + COMPANION_PACKAGE)
        if any(marker in whitelist.casefold() for marker in ("error", "exception", "unknown command")):
            raise PairedTLSError("WIFI_WHITELIST_FAILED", "未能将头显助手加入电池优化白名单。",
                                 "请保持 USB 调试连接后重试。")
        approve_current_wifi(device, server)
        armed = cmd("启用头显后台保持无线调试", "am", "broadcast", "--user", "current", "--receiver-foreground",
                    "--include-stopped-packages", "-a",
                    COMPANION_PACKAGE + ".WIRELESS_ARM", "-n",
                    COMPANION_PACKAGE + "/.WirelessHeartbeat")
        if "Broadcast completed: result=1" not in armed:
            raise PairedTLSError("WIFI_BACKGROUND_ARM_FAILED", "未能启用在头显后台保持无线调试。",
                                 "请通过 USB 更新并打开头显助手后重试。")
    verify_wireless_usb(device, server, token)


def installed_companion_version(device, server, token):
    """Read the visible package version even when the paired assistant is offline."""
    try:
        result = companion_command(server, device,
            f"getprop ro.serialno; dumpsys package {COMPANION_PACKAGE} | grep -m 1 '^[[:space:]]*versionName='", 2)
        if result.returncode:
            return None
        serial, line = result.stdout.decode().splitlines()
        if not serial or hashlib.sha256(serial.strip().encode()).hexdigest() != token:
            return None
        match = re.fullmatch(r"versionName=([0-9]{1,3}(?:\.[0-9]{1,3}){2})", line.strip())
        return match[1] if match else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def companion_apk(setup):
    return Path(__file__).with_name("LinkDeskCompanion.apk")


@lru_cache(maxsize=2)
def companion_metadata(apk):
    runtime = apk.parent
    java = runtime / "jre/bin" / ("java.exe" if windows else "java")
    digest = subprocess.run(
        [str(java), "-cp", str(runtime / "linkdesk.jar"), "LinkDeskSigner", "--companion", str(apk)],
        capture_output=True, text=True, timeout=12, check=True,
        creationflags=subprocess.CREATE_NO_WINDOW if windows else 0).stdout.strip()
    digest, _, version = digest.partition(" ")
    if not re.fullmatch(r"[0-9a-f]{64}", digest) or not version.isdigit() or int(version) < MIN_COMPANION_VERSION:
        raise RuntimeError("无法验证桌面内置头显助手的签名。")
    return base64.b64encode(bytes.fromhex(digest)).decode("ascii"), int(version)


def companion_certificate(apk):
    return companion_metadata(apk)[0]


def inspect_companion(device, server, setup, *, target_version=None):
    try:
        packages = shell(device, "pm", "list", "packages", COMPANION_PACKAGE, server=server)
        names = [line.removeprefix("package:").strip() for line in packages.splitlines()]
        if packages and any(not line.startswith("package:") for line in packages.splitlines()):
            return "unknown"
        if COMPANION_PACKAGE not in names:
            return "missing"
        helper = Path(__file__).with_name("catalog.dex")
        if not helper.is_file():
            return "unknown"
        remote = "/data/local/tmp/linkdesk-" + uuid.uuid4().hex + ".dex"
        try:
            via(server, "-s", device, "push", str(helper), remote)
            shell(device, "chmod", "444", remote, server=server)
            output = shell(device, "CLASSPATH=" + remote, "app_process", "/system/bin",
                           "AppCatalog", "--companion", server=server)
        finally:
            try:
                shell(device, "rm", "-f", remote, server=server)
            except (OSError, subprocess.SubprocessError):
                pass
        line = next(line for line in output.splitlines() if line.startswith("LINKDESK_COMPANION "))
        payload = line.removeprefix("LINKDESK_COMPANION ")
        if payload == "missing":
            return "missing"
        info = json.loads(payload)
        if type(info["version"]) is not int or info["certificate"] != companion_certificate(companion_apk(setup)):
            return "unknown"
        if target_version is not None and info["version"] != target_version:
            return "update" if info["version"] < target_version else "newer"
        if info["version"] < MIN_COMPANION_VERSION:
            return "update"
        return "ready" if info["spatial" if setup else "main"] is True else "unknown"
    except (KeyError, TypeError, StopIteration, ValueError, OSError, RuntimeError, subprocess.SubprocessError):
        return "unknown"


def companion_state(device, server, token, setup, *, refresh=False, package_key=None):
    if not companion_apk(setup).is_file():
        return "unknown"
    path = folder / ("companion-state-" + token + ".local")
    if not refresh:
        try:
            cached = json.loads(path.read_text(encoding="utf-8"))
            if (cached["spatial"] == setup and cached.get("minimumVersion") == MIN_COMPANION_VERSION
                    and (package_key is None or cached.get("packageKey") == package_key)
                    and 0 <= time.time() - cached["time"] < COMPANION_STATUS_TTL
                    and cached["state"] in ("ready", "update", "missing")):
                return cached["state"]
        except (OSError, KeyError, TypeError, ValueError):
            pass
    state = inspect_companion(device, server, setup)
    try:
        folder.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".tmp-" + uuid.uuid4().hex)
        temporary.write_text(json.dumps(dict(spatial=setup, time=time.time(), state=state,
                                             minimumVersion=MIN_COMPANION_VERSION, packageKey=package_key)), encoding="utf-8")
        temporary.replace(path)
    except OSError:
        pass
    return state


def verify_update_peer(device, server, token):
    if ((paired_peer() or {}).get("headsetToken") != token or pairing_revoked(token)
            or not verify_auto_peer(token, server, device)):
        raise RuntimeError("无线头显身份或配对已变化，已停止更新。")
    require_wireless_pairing(token, server, device, locked=True)


def ensure_companion(device, server, token, setup, *, automatic=False, registered=False, wireless=False,
                     check_only=False):
    # Pairing, automatic USB checks and explicit setup may run in different processes.
    with file_lock(folder / ("companion-install-" + token + ".lock")):
        return _ensure_companion(device, server, token, setup, automatic, registered, wireless, check_only)


def _ensure_companion(device, server, token, setup, automatic, registered, wireless=False, check_only=False):
    def record_state(value):
        _observe("SETUP", ("无线" if wireless else "有线") + "核验助手：" + {
            "ready": "版本一致", "update": "需要更新", "missing": "未安装", "newer": "头显版本更高",
        }.get(value, "无法确认版本或签名"))
    verify_install = verify_update_peer if wireless else verify_wireless_usb
    events.step("核验助手", "running", "COMPANION_CHECK", "正在核验头显助手签名、版本和入口。")
    if identity(device, server)[0] != token or shell(device, "getprop", "ro.adb.secure", server=server) != "1":
        raise RuntimeError("头显身份或调试授权已变化，请重新核验。")
    apk = companion_apk(setup)
    if not apk.is_file():
        raise RuntimeError("安装包缺少 LinkDesk 头显助手，请重新安装桌面端。")
    if automatic or check_only:
        try:
            _, target_version = companion_metadata(apk)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            raise RuntimeError("无法核验内置助手的签名或版本，请重新安装桌面端。") from error
        state = inspect_companion(device, server, setup, target_version=target_version)
        record_state(state)
        if state in ("ready", "update", "missing", "newer"):
            verify_install(device, server, token)
        if check_only and state in ("ready", "update", "missing", "newer"):
            outcome, message = {
                "ready": ("current", "头显助手版本与当前客户端版本一致。"),
                "update": ("available", "有可用的头显助手更新。"),
                "missing": ("missing", "未安装头显助手，请使用 USB 配对安装。"),
                "newer": ("newer", "头显助手版本更高，请升级电脑客户端。"),
            }[state]
            events.step("核验助手", "succeeded", "COMPANION_" + outcome.upper(), message)
            return outcome
        if state == "newer":
            events.step("核验助手", "succeeded", "COMPANION_NEWER",
                        "头显助手版本更高，请升级电脑客户端。")
            return "newer"
        if state == "missing" and not registered:
            return "missing"
    else:
        state = companion_state(device, server, token, setup, refresh=True)
        record_state(state)
    if check_only or state == "unknown":
        events.step("核验助手", "failed", "COMPANION_UNVERIFIED", "头显助手签名、版本或入口无法核验。",
                    "请检查头显助手是否来自 VR LinkDesk 正式安装包。")
        raise RuntimeError("无法核验头显助手的签名、版本或入口，请检查头显上的助手来源。")
    install = state in ("missing", "update")
    if install:
        if not automatic and identity(device, server)[0] != token:
            raise RuntimeError("USB 头显已变化，已停止安装头显助手。")
        events.step("安装头显助手", "running", "COMPANION_INSTALL", "正在安装或升级通过签名核验的头显助手。")
        try:
            installed = via(server, "-s", device, "install", "-r", str(apk))
        except subprocess.CalledProcessError:
            installed = ""
        if "Success" not in installed.splitlines():
            events.step("安装头显助手", "failed", "COMPANION_INSTALL_FAILED", "头显未确认助手安装。",
                        "请检查设备连接和头显应用安装权限。")
            raise RuntimeError("LinkDesk 头显助手安装失败，请检查设备连接后重试。")
        if automatic:
            verify_install(device, server, token)
            if inspect_companion(device, server, setup, target_version=target_version) != "ready":
                raise RuntimeError("安装后未能核验助手版本、签名或启动入口，请重新连接设备后重试。")
        events.step("安装头显助手", "succeeded", "COMPANION_INSTALLED", "头显已确认安装助手。")
        try:
            (folder / ("companion-state-" + token + ".local")).unlink(missing_ok=True)
        except OSError:
            pass
    if identity(device, server)[0] != token:
        raise RuntimeError("头显已变化，未启动头显助手。")
    if not install:
        events.step("核验助手", "succeeded", "COMPANION_CHECKED", "头显助手签名和安装状态已核验。")
    if automatic and state == "update":
        return "synced"
    return "installed" if install else state


def install_companion(device, server, token, setup=False, control=False, *, system_wireless=False):
    wireless_setup_action("准备头显助手", ensure_companion, device, server, token, setup)
    if control and (
        system_wireless
        or wireless_setup_action("读取头显无线调试状态", shell, device, "settings", "get", "global",
                                 "adb_wifi_enabled", server=server) != "1"
        or "android.permission.WRITE_SECURE_SETTINGS: granted=true" not in
        wireless_setup_action("核验头显助手无线调试设置权限", shell, device, "dumpsys", "package",
                              COMPANION_PACKAGE, server=server)
    ):
        configure_wireless(device, server, token, approve_network=system_wireless)
    # For system wireless debugging the desktop requests the switch directly. Starting the
    # activity here would also trigger resume() and could repeat a denied request.
    if not (setup or system_wireless):
        start_companion(device, server, setup)


def start_companion(device, server, setup):
    # PICO OS 6.3.1 resolves the launcher with pm but rejects the implicit am start.
    try:
        result = shell(device, "am", "start", "-W", "-n",
                       COMPANION_PACKAGE + ("/.SpatialActivity" if setup else "/.MainActivity"), server=server)
    except subprocess.SubprocessError:
        raise RuntimeError("头显助手已安装，但无法启动。请在头显中打开助手后重新设置。") from None
    if "Status: ok" not in result.splitlines():
        raise RuntimeError("无法启动 LinkDesk 头显助手，请在头显中打开后重试。")


def headset_wifi_enabled(device, server):
    value = wireless_setup_action("核验头显无线调试是否开启", shell, device, "settings", "get",
                                  "global", "adb_wifi_enabled", server=server)
    return {"0": False, "1": True}.get(value)


def usb_debugging_setting(device, server):
    try:
        value = shell(device, "settings", "get", "global", "adb_enabled", server=server).strip()
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return None
    return {"0": False, "1": True}.get(value)


def usb_debugging_status(token, device, server, wireless_ready):
    if not device:
        return None
    value = usb_debugging_setting(device, server)
    if not re.fullmatch(r"[0-9a-f]{64}", token or ""):
        return value
    name = f"usb-debugging-{token}.local"
    path = folder / name
    try:
        previous = path.read_bytes() if path.exists() else b""
        if value is not None:
            # Refresh periodically so stale settings cannot survive a long absence.
            marker = "1" if value else "0"
            if previous != marker.encode() or time.time() - path.stat().st_mtime > 30:
                write_network_marker(name, marker)
        elif wireless_ready and previous and 0 <= time.time() - path.stat().st_mtime <= 90:
            return {b"1": True, b"0": False}.get(previous)
    except OSError:
        pass
    return value


def companion_tls_port(device, server, token):
    """Request only a port from the bound USB assistant, never a remote address."""
    try:
        peer = paired_peer()
        secret = wireless_heartbeat_secret(peer, token)
        if not secret or peer.get("headsetToken") != token or pairing_revoked(token):
            _observe("WIFI", "助手端口查询跳过：缺少有效配对")
            return ""
        pin = certificate_pin(DIRECT_FOLDER / "server.pem")
        result = _paired_broadcast(server, device, pin, secret, "WIRELESS_TLS_PORT")
        if not result.returncode:
            for line in result.stdout.splitlines():
                match = re.fullmatch(rb'Broadcast completed: result=1, data=("?)tls:([1-9][0-9]{3,4})\1', line)
                if match and valid_tls_port(match[2].decode("ascii")):
                    _observe("WIFI", "已通过有线助手获取本机加密端口")
                    return match[2].decode("ascii")
        _observe("WIFI", "助手未返回可用加密端口")
    except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as exc:
        _observe("WIFI", "助手端口查询" + _failure_type(exc))
    return ""


def usb_tls_endpoint(device, server, host, token=""):
    # The selected headset can supply its port even when Windows mDNS has no announcement.
    current_port = usb_tls_port(device, server, token, expected_host=host)
    if current_port:
        return address(host).partition(":")[0] + ":" + current_port
    return ""


def tls_service_reachable(host, port):
    try:
        with socket.create_connection((host, int(port)), timeout=0.6):
            return True
    except (OSError, ValueError):
        return False


def usb_tls_port(device, server, token="", *, expected_host=""):
    current_port = wireless_setup_action("查询头显无线调试端口", shell, device,
                                         "getprop", "service.adb.tls.port", server=server)
    if valid_tls_port(current_port):
        _observe("WIFI", "系统已提供加密端口")
        return current_port
    _observe("WIFI", "系统未提供有效加密端口")
    # Some Android 16 builds leave the property empty even while adbd listens and
    # advertises itself over mDNS. Accept only this headset's live, reachable port.
    if re.fullmatch(r"[0-9a-f]{64}", token or ""):
        for service, _, endpoint, _ in auto_services(server, token):
            if service != TLS_SERVICE:
                continue
            host, _, candidate = endpoint.partition(":")
            if expected_host and host != expected_host:
                continue
            if valid_tls_port(candidate) and tls_service_reachable(host, candidate):
                _observe("WIFI", "电脑发现匹配的加密服务")
                return candidate
    return ""


def request_wireless_once(token, device, server, *, configured=False):
    # Explicit desktop action only. Never change the companion's automatic preference.
    if not configured:
        sdk = wireless_setup_action("读取头显 Android 系统版本", shell, device, "getprop",
                                    "ro.build.version.sdk", server=server).strip()
        if sdk == "36":
            configure_wireless(device, server, token, approve_network=True)
    already_enabled = headset_wifi_enabled(device, server)
    if already_enabled and usb_tls_port(device, server, token):
        return False
    verify_wireless_usb(device, server, token)
    require_wireless_pairing(token, server, device, locked=True)
    if already_enabled:
        # Keep the system switch on while adbd publishes its TLS port. The caller still
        # verifies the real transport before reporting the wireless connection as ready.
        events.step("检查无线调试服务", "running", "WIFI_SERVICE_DISCOVERY",
                    "正在等待头显无线调试服务就绪。")
        retries = 0
        for wait in WIRELESS_SWITCH_WAITS:
            time.sleep(wait)
            current = headset_wifi_enabled(device, server)
            if current is False:
                if retries >= WIRELESS_SWITCH_RETRIES:
                    events.step("检查无线调试服务", "failed", "WIFI_SYSTEM_NOT_ENABLED",
                                "头显系统已关闭无线调试。")
                    raise PairedTLSError("WIFI_SYSTEM_NOT_ENABLED", "头显系统无线调试已关闭。",
                                         "请保持 USB 和 Wi-Fi 连接，在头显助手中点击「立即开启」后重试。")
                try:
                    reply = shell(device, "settings", "put", "global", "adb_wifi_enabled", "1", server=server)
                except (OSError, ValueError, subprocess.SubprocessError) as exc:
                    raise PairedTLSError("WIFI_SYSTEM_REQUEST_FAILED", "无法重新请求开启无线调试。",
                                         "请检查 USB 调试授权和头显助手权限后重试。") from exc
                if reply.strip():
                    events.step("检查无线调试服务", "failed", "WIFI_SYSTEM_REQUEST_DENIED",
                                "系统未接受无线调试开关请求。")
                    raise PairedTLSError("WIFI_SYSTEM_REQUEST_DENIED", "系统未接受无线调试开关请求。",
                                         "请检查 USB 调试授权和头显助手权限后重试。")
                retries += 1
                continue
            if usb_tls_port(device, server, token):
                events.step("检查无线调试服务", "succeeded", "WIFI_SERVICE_READY",
                            "头显无线调试服务已就绪。")
                return False
        events.step("检查无线调试服务", "failed", "WIFI_SERVICE_NOT_FOUND",
                    "头显系统开关显示已开启，但无线调试服务尚未就绪。")
        raise PairedTLSError("WIFI_SERVICE_NOT_FOUND", "头显系统开关已开启，但无线调试服务尚未就绪。",
                             "请保持 USB 和 Wi-Fi 连接，唤醒头显后在头显助手中点击「立即开启」。")
    events.step("请求开启无线调试", "running", "WIFI_SYSTEM_REQUEST",
                "正在通过 USB 启动头显的系统无线调试。")
    current = False
    for attempt, wait in enumerate(WIRELESS_SWITCH_WAITS):
        if attempt == 0 or current is False:
            try:
                reply = shell(device, "settings", "put", "global", "adb_wifi_enabled", "1", server=server)
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                raise PairedTLSError("WIFI_SYSTEM_REQUEST_FAILED", "无法通过 USB 请求开启无线调试。",
                                     "请检查 USB 调试授权和头显助手权限后重试。") from exc
            if reply.strip():
                events.step("请求开启无线调试", "failed", "WIFI_SYSTEM_REQUEST_DENIED",
                            "系统未接受无线调试开关请求。")
                raise PairedTLSError("WIFI_SYSTEM_REQUEST_DENIED", "系统未接受无线调试开关请求。",
                                     "请检查 USB 调试授权和头显助手权限后重试。")
        time.sleep(wait)
        current = headset_wifi_enabled(device, server)
        if current and usb_tls_port(device, server, token):
            events.step("请求开启无线调试", "succeeded", "WIFI_SYSTEM_ENABLED",
                        "系统已保持无线调试开启。")
            return True
    if current is True:
        events.step("检查无线调试服务", "failed", "WIFI_SERVICE_NOT_FOUND",
                    "头显系统开关显示已开启，但无线调试服务尚未就绪。")
        raise PairedTLSError("WIFI_SERVICE_NOT_FOUND", "头显系统开关已开启，但无线调试服务尚未就绪。",
                             "请保持 USB 和 Wi-Fi 连接，唤醒头显后在头显助手中点击「立即开启」。")
    events.step("请求开启无线调试", "failed", "WIFI_SYSTEM_NOT_ENABLED",
                "头显系统在开启后又关闭了无线调试。")
    raise PairedTLSError("WIFI_SYSTEM_NOT_ENABLED", "头显系统未保持无线调试开启。",
                         "请保持 USB 和 Wi-Fi 连接，在头显助手中点击「立即开启」；如系统要求，电脑会重新授权当前 Wi-Fi。")


def enable_system_wireless(token, device, server, host, *, configured=False):
    request_wireless_once(token, device, server, configured=configured)
    for attempt in range(6):
        if attempt:
            time.sleep(.5)
        if headset_wifi_enabled(device, server) is False:
            raise PairedTLSError("WIFI_SYSTEM_NOT_ENABLED", "头显系统无线调试未保持开启。",
                                 "请保持 USB 和 Wi-Fi 连接，在头显助手中点击「立即开启」后重试。")
        endpoint = usb_tls_endpoint(device, server, host, token)
        if endpoint:
            events.step("核验无线调试", "succeeded", "WIFI_SYSTEM_ENABLED", "头显无线调试已开启并确认服务就绪。")
            return endpoint
    raise PairedTLSError("WIFI_SERVICE_NOT_FOUND", "头显系统开关已开启，但无线调试服务尚未就绪。",
                         "请保持 USB 和 Wi-Fi 连接，唤醒头显后在头显助手中点击「立即开启」。")


def system_wireless_route(token, device, server, host, routes, remembered, *, configured=False):
    requested = request_wireless_once(token, device, server, configured=configured)
    events.step("核验头显系统开关", "running", "WIFI_SYSTEM_CHECK", "正在检查头显系统的无线调试状态。")
    for attempt in range(12):
        if attempt:
            time.sleep(.5)
        enabled = headset_wifi_enabled(device, server)
        if enabled:
            break
    else:
        if enabled is None:
            raise PairedTLSError("WIFI_SYSTEM_STATE_UNKNOWN", "未能读取头显系统无线调试开关。",
                                 "请保持 USB 调试连接后重试。")
        raise PairedTLSError("WIFI_SYSTEM_NOT_ENABLED", "头显系统无线调试尚未开启。",
                             "请保持 USB 和 Wi-Fi 连接，在头显助手中点击「立即开启」后重试。")
    events.step("核验头显系统开关", "succeeded", "WIFI_SYSTEM_ENABLED", "头显系统无线调试已开启。")
    return discover_system_route(token, device, server, host, routes, remembered, wait=requested)


def refreshed_windows_route(token, routes, endpoint):
    """ADB may publish a verified TLS alias while the numeric connect is pending."""
    for candidate in routes:
        for row in server_devices(candidate if candidate is not None else 5037) or ():
            if row[0] == endpoint and row[1] == "unauthorized":
                raise PairedTLSError("WIFI_TLS_UNAUTHORIZED", "头显未确认本机的无线调试授权。",
                                     "请在当前头显检查授权提示，再点击连接。")
            if row[1] != "device":
                continue
            transport = row[0]
            instance, service, suffix = mdns_name(transport).partition("." + TLS_SERVICE)
            named = service and not suffix and matching_instance(instance, token)
            if not named and transport != endpoint:
                continue
            model = verify_auto_peer(token, candidate, transport)
            if model:
                _observe("WIFI", "已重新发现并核验在线加密传输")
                return candidate, transport, transport, model, TLS_SERVICE
    return None


def discover_system_route(token, device, server, host, routes, remembered, *, wait=True):
    """Observe an already enabled headset. Never write settings or assume port 5555."""
    events.step("发现无线调试服务", "running", "WIFI_SERVICE_DISCOVERY", "正在查询头显的无线调试服务。")
    deadline = time.monotonic() + 5
    for attempt in range(8 if wait else 1):
        if attempt:
            if time.monotonic() >= deadline:
                break
            time.sleep(.5)
            if headset_wifi_enabled(device, server) is False:
                raise PairedTLSError("WIFI_SYSTEM_NOT_ENABLED", "头显系统无线调试未保持开启。",
                                     "请在头显助手中开启无线调试。")
        endpoint = usb_tls_endpoint(device, server, host, token)
        if not endpoint and attempt == 0:
            _observe("WIFI", "电脑未发现可用端口：向已配对头显查询")
            reported = companion_tls_port(device, server, token)
            if reported:
                endpoint = address(host).partition(":")[0] + ":" + reported
        if not endpoint:
            endpoint = next((ep for other in routes if other != server
                             for kind, _, ep, _ in auto_services(other, token)
                             if kind == TLS_SERVICE and ep.partition(":")[0] == host
                             and valid_tls_port(ep.partition(":")[2])
                             and tls_service_reachable(host, ep.partition(":")[2])), "")
        if endpoint:
            break
    if endpoint:
        events.step("发现无线调试服务", "succeeded", "WIFI_SERVICE_FROM_USB", "已通过 USB 获取头显无线调试端口。")
        events.step("验证无线连接", "running", "WIFI_RECONNECT", "正在连接并核验已配对的头显。")
        # Windows may already have the exact TLS route on a different daemon.
        # Check its live identity before opening another socket on the USB daemon.
        if windows:
            for candidate, rows in routes.items():
                if any(row[0] == endpoint and row[1] == "device" for row in rows):
                    model = verify_auto_peer(token, candidate, endpoint)
                    if model:
                        _observe("WIFI", "已核验并复用当前在线的加密连接")
                        return candidate, endpoint, endpoint, model, TLS_SERVICE
        # ADB can expose an active TLS transport only under its mDNS name.
        # Verify that transport before requesting a duplicate numeric connection.
        if any(mdns_name(row[0]).endswith("." + TLS_SERVICE) for rows in routes.values() for row in rows):
            live = auto_route(token, routes, False, endpoint, tls_only=True)
            if live:
                return live[0], live[1], endpoint, live[3], TLS_SERVICE
        candidates = dict.fromkeys((server, *routes))
        if windows:
            import tls_endpoint
            try:
                endpoint = tls_endpoint.resolve(sys.modules[__name__], token, device, server, endpoint, routes)
            except PairedTLSError as error:
                if error.code in ("WIFI_TLS_TCP_TIMEOUT", "WIFI_TLS_REFUSED", "WIFI_TLS_UNREACHABLE",
                                  "WIFI_TLS_TCP_BLOCKED", "WIFI_TLS_TCP_FAILED"):
                    live = refreshed_windows_route(token, candidates, endpoint)
                    if live:
                        return live
                raise
        route_failure = None
        for candidate in candidates:
            try:
                model = paired_tls_transport(token, candidate, endpoint, disconnect_mismatch=True)
            except PairedTLSError as error:
                if error.code not in ("WIFI_TLS_OFFLINE", "WIFI_TLS_HANDSHAKE_FAILED") and not (
                        windows and error.code in ("WIFI_TLS_REFUSED", "WIFI_PRIVATE_QUERY_FAILED", "WIFI_TLS_NO_TRANSPORT")):
                    raise
                route_failure = error
                if windows:
                    live = refreshed_windows_route(token, candidates, endpoint)
                    if live:
                        return live
                continue
            if model:
                return candidate, endpoint, endpoint, model, TLS_SERVICE
        if windows:
            import win_tls
            try:
                recovered = win_tls.recover(sys.modules[__name__], token, endpoint, candidates)
            except PairedTLSError as error:
                if error.code not in ("WIFI_TLS_NO_TRANSPORT", "WIFI_TLS_OFFLINE", "WIFI_TLS_HANDSHAKE_FAILED"):
                    raise
                # The original daemon may finish its own mDNS connection during fallback.
                recovered = refreshed_windows_route(token, candidates, endpoint)
                if not recovered:
                    raise
            if recovered:
                return recovered
        elif sys.platform == "darwin" and route_failure is None:
            recovered = recover_paired_tls(token, endpoint, routes)
            if recovered:
                return recovered
        if route_failure:
            raise route_failure
        raise PairedTLSError("WIFI_TLS_UNREACHABLE", "本机无法访问头显无线调试端口。",
                             "请确认两端接入同一局域网，检查本机 ADB 的网络访问权限后重试。")
    route = auto_route(token, routes, True, remembered if not remembered.endswith(":5555") else "", tls_only=True)
    if not route:
        version = installed_companion_version(device, server, token)
        if version and tuple(map(int, version.split("."))) < (0, 101, 2):
            raise PairedTLSError("WIFI_SERVICE_NOT_FOUND", "电脑未发现无线服务，当前头显助手不支持回传端口。",
                                 "请保持 USB 连接，在更多操作中将头显助手更新至 0.101.2 或更高版本后重试。")
        raise PairedTLSError("WIFI_SERVICE_NOT_FOUND", "暂未发现可验证的无线调试服务。",
                             "请确认两端连接同一 Wi-Fi，并在头显查看无线调试状态。")
    return route


@lru_cache(maxsize=1)
def installed_generation():
    # The same path can point at a different executable after an in-place update.
    resources = Path(__file__).resolve().parent
    if sys.platform != "darwin" or resources.name != "Resources" or resources.parent.name != "Contents":
        return ""
    info = plistlib.loads((resources.parent / "Info.plist").read_bytes())
    binary = (resources / "bin" / "adb").stat()
    return ":".join(str(value) for value in (
        info["CFBundleIdentifier"], info["CFBundleShortVersionString"], info["CFBundleVersion"],
        binary.st_dev, binary.st_ino))


def recorded_network_server():
    try:
        server = int((folder / "network-server.local").read_text())
    except (OSError, ValueError):
        return None
    if not 0 < server < 65536:
        return None
    generation = installed_generation()
    if generation:
        owner = private_owner_records().get(server)
        if (not owner or owner.get("generation") != generation
                or not private_process_matches(owner) or not private_listener(owner["pid"], server)):
            return None
    return server


def free_network_port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def write_network_marker(name, contents):
    private = folder / name
    temporary = private.with_suffix(".tmp-" + str(os.getpid()))
    try:
        temporary.write_text(contents)
        temporary.replace(private)
    except OSError:
        temporary.unlink(missing_ok=True)
        raise


def save_network_server(server):
    write_network_marker("network-server.local", str(server))


def _network_server_locked():
    previous = recorded_network_server()
    if previous is not None and server_devices(previous) is not None:
        return previous, False
    if installed_generation():
        owners = private_owner_records()
        server, process, nonce = start_private_candidate()
        try:
            owners[server] = dict(port=server, pid=process.pid, nonce=nonce, generation=installed_generation())
            save_private_owners(owners)
            save_network_server(server)
        except BaseException:
            stop_private_candidate(process)
            raise
        return server, True
    server = free_network_port()
    adb("-P", str(server), "--one-device", "linkdesk-network-only", "start-server")
    if server_devices(server) is None:
        raise RuntimeError("独立无线服务启动失败，请检查本机权限。")
    save_network_server(server)
    return server, True


def network_server():
    # Dedicated loopback listener, no USB capture. Never kill another app's ADB.
    with file_lock(folder / "network-server.lock"):
        return _network_server_locked()[0]


def connect_endpoint_candidates(token, routes, *preferred):
    candidates = []

    def add(value):
        if not isinstance(value, str) or ":" not in value:
            return
        try:
            host, _, value_port = value.rpartition(":")
            address(host)
            if not re.fullmatch(r"[1-9][0-9]{0,4}", value_port) or int(value_port) > 65535:
                return
            normalized = host + ":" + value_port
        except (ValueError, RuntimeError):
            return
        if normalized not in candidates:
            candidates.append(normalized)

    for endpoint in preferred:
        add(endpoint)
    for server in routes:
        try:
            services = auto_services(server, token)
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            services = []
        for service, _, endpoint, _ in reversed(services):
            if service == TLS_SERVICE:
                add(endpoint)
        try:
            legacy = advertised(server, token)
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            legacy = ""
        if legacy:
            add(address(legacy))
    return candidates[:6]


def connect_route(preferred, routes, endpoint):
    candidates = list(dict.fromkeys([preferred, *routes]))
    failed_route = False
    result = ""
    # Retry through other detected ADB servers before creating a private one.
    for server in candidates:
        try:
            result = via(server, "connect", endpoint).lower()
        except (subprocess.TimeoutExpired, subprocess.CalledProcessError):
            result = ""
        if "authenticate" in result or "unauthorized" in result:
            raise RuntimeError("请在头显内允许 USB 调试，再重试连接。")
        if "refused" in result or "10061" in result:
            raise RuntimeError("地址拒绝连接。若头显已重启，请插 USB，在头显助手点击「立即开启」后重试。")
        if any(reason in result for reason in ("no route", "unreachable", "10065", "10051")):
            failed_route = True
            continue
        for delay in (0, .35, .8, 1.5):
            if delay:
                time.sleep(delay)
            if any(row[0] == endpoint for row in peers(server)):
                return server
    if failed_route:
        try:
            with socket.create_connection((endpoint.split(":")[0], int(port)), timeout=2):
                pass
        except OSError:
            raise RuntimeError("无线调试端口无法连接，请检查头显无线调试和本地网络权限。") from None
        private = folder / "network-server.local"
        try:
            previous = int(private.read_text())
        except (OSError, ValueError):
            previous = None
        if previous is None or previous not in routes:
            server = network_server()
            via(server, "connect", endpoint)
            for delay in (0, .4, 1):
                time.sleep(delay)
                if any(row[0] == endpoint for row in peers(server)):
                    return server
        raise RuntimeError("头显地址可达，但 ADB 未连接。请检查「隐私与安全性 → 本地网络」中的 VR LinkDesk 和 ADB 权限。")
    raise RuntimeError("未能连接。请唤醒头显并检查同一局域网；若重启后服务关闭，请插 USB 并在头显助手点击「立即开启」。")


def connection_mode():
    # Unified desktop clients no longer expose the old per-transport tabs.
    if os.environ.get("LINKDESK_AUTO_TRANSPORT") == "1":
        return "auto"
    try:
        value = (folder / "connection-mode.local").read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return "auto"
    return value if value in ("usb", "wifi") else "auto"


def prefer_connection(value):
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "connection-mode.local"
    temporary = path.with_suffix(".tmp-" + str(os.getpid()))
    temporary.write_text(value, encoding="utf-8")
    temporary.replace(path)
    return {"usb": "已选择 USB 连接。", "wifi": "已选择无线连接。", "auto": "已选择自动连接。"}[value]


def stop_receipt_path(headset, secret, stamp):
    key = hmac.new(secret.encode("ascii"), f"stop/{headset}/{stamp}".encode("ascii"), hashlib.sha256)
    return folder / ("wireless-stop-" + key.hexdigest() + ".local")


def acknowledge_wireless_stop(peer, stamp):
    headset = peer.get("headsetToken")
    secret = wireless_heartbeat_secret(peer, headset)
    if not secret or not re.fullmatch(r"[0-9]{13}", stamp):
        return
    path = stop_receipt_path(headset, secret, stamp)
    try:
        with path.open("r+b") as receipt:
            if receipt.read() == b"pending":
                receipt.seek(0)
                receipt.write(b"stopped")
    except OSError:
        pass


def stop_companion_automatic(server, target, secret, stamp):
    pin = certificate_pin(DIRECT_FOLDER / "server.pem")
    payload = f"VRLinkDeskWirelessStop/v1\n{pin}\n{stamp}".encode("ascii")
    proof = hmac.new(secret.encode("ascii"), payload, hashlib.sha256).hexdigest()
    result = companion_command(server, target,
        f"am broadcast --user current --receiver-foreground --include-stopped-packages "
        f"-a {COMPANION_PACKAGE}.WIRELESS_STOP -n {COMPANION_PACKAGE}/.WirelessHeartbeat "
        f"--es pin {pin} --es timestamp {stamp} --es proof {proof}", timeout=5)
    if result.returncode or b"Broadcast completed: result=1" not in result.stdout.splitlines():
        raise PairedTLSError("WIFI_STOP_ASSISTANT", "助手未确认关闭自动开启。",
                             "请通过 USB 更新并打开头显助手后重试，或在头显中关闭无线调试。")


def close_headset_debugging(headset, server, target, usb, *, tls=False):
    def command(*args):
        return shell(target, *args, server=server).strip()

    if usb:
        verify_wireless_usb(target, server, headset)
    elif not verify_auto_peer(headset, server, target):
        raise RuntimeError("无线设备身份未核验，已停止关闭。")
    require_wireless_pairing(headset, server, target, locked=True)
    peer = paired_peer()
    secret = wireless_heartbeat_secret(peer, headset)
    if not secret:
        raise RuntimeError(MISSING_PAIRING)
    stamp = str(time.time_ns() // 1_000_000)
    receipt = stop_receipt_path(headset, secret, stamp)
    unresolved = PairedTLSError("WIFI_STOP_UNCONFIRMED", "未能确认头显无线调试已关闭。",
                                "请连接 USB 并保持头显唤醒后重新关闭。")
    success = "已确认头显无线调试关闭，配对已保留。"
    inactive = ("", "-1", "0")
    try:
        legacy = command("getprop", "service.adb.tcp.port")
        state = command("settings", "get", "global", "adb_wifi_enabled")
        if legacy not in (*inactive, port) or state not in ("0", "1", "null"):
            raise unresolved
        if not usb and (not tls or legacy == port or target.endswith(":" + port)):
            raise PairedTLSError("WIFI_STOP_USB_REQUIRED", "请通过 USB 关闭传统无线调试。",
                                 "需要在停止监听后核验端口，不能仅凭无线连接断开判断。")
        stop_companion_automatic(server, target, secret, stamp)
        automatic = auto_state(headset)
        if automatic.get("enrolled"):
            save_auto(headset, enabled=False, enrolled=True, paused=True,
                      tls_endpoint=automatic.get("tlsEndpoint", ""))
        if paired_peer() != peer or pairing_revoked(headset) or not verify_auto_peer(headset, server, target):
            raise unresolved
        if not usb:
            receipt.write_bytes(b"pending")
            report_wireless_disconnect(headset, [(server, target)])
        if state != "0":
            try:
                if command("settings", "put", "global", "adb_wifi_enabled", "0"):
                    raise unresolved
            except (OSError, subprocess.SubprocessError):
                if usb:
                    raise unresolved
        if legacy == port:
            via(server, "-s", target, "usb")
            time.sleep(2)
        if not usb:
            for _ in range(24):
                if receipt.read_bytes() == b"stopped" and paired_peer() == peer and not pairing_revoked(headset):
                    return success
                time.sleep(.5)
            raise unresolved
        stable = 0
        for _ in range(10):
            time.sleep(.4)
            if (command("settings", "get", "global", "adb_wifi_enabled") == "0"
                    and command("getprop", "service.adb.tls.port") in inactive
                    and command("getprop", "service.adb.tcp.port") in inactive):
                stable += 1
                if stable >= 2 and verify_auto_peer(headset, server, target):
                    return success
            else:
                stable = 0
        raise unresolved
    except (OSError, ValueError, subprocess.SubprocessError):
        raise unresolved from None
    finally:
        if not usb:
            receipt.unlink(missing_ok=True)


HEADSET_OPS = {
    "wireless_manual_enable": "开启无线调试", "wireless_manual_disable": "关闭无线调试",
    "wireless_automatic_enable": "自动开启无线调试", "wireless_auto_preference_on": "启用自动开启",
    "wireless_auto_preference_off": "停用自动开启", "wireless_desktop_pause": "电脑端请求停止自动开启",
    "wireless_open_settings": "打开开发者设置", "wireless_disconnect": "断开无线连接",
    "pair": "配对电脑", "pair_remove": "解除电脑配对", "pair_migration": "迁移电脑配对",
    "pair_keep": "保留配对电脑", "computer_list": "查看已配对电脑", "computer_rename": "修改电脑名称",
    "computer_reset_name": "恢复电脑名称", "assistant_connect": "连接电脑", "assistant_disconnect": "断开助手连接",
    "assistant_stop_retry": "停止连接重试", "awake_enable": "保持头显唤醒", "awake_disable": "停止保持头显唤醒",
    "help": "查看使用指引", "file_list": "查看传输文件", "file_details": "查看文件详情",
    "file_receive": "接收文件", "file_send": "发送文件", "file_remote_delete": "电脑端删除文件",
    "file_delete": "删除文件", "file_install": "安装文件", "update_check": "检查助手更新",
    "update_download": "下载助手更新", "update_install": "安装助手更新", "page_back": "返回上一页",
}
HEADSET_STEPS = {
    "requested": ("recorded", "已发起请求"), "started": ("recorded", "已开始"),
    "waiting": ("recorded", "等待系统确认"), "write_accepted": ("recorded", "系统已接受写入请求"),
    "permission_required": ("failed", "缺少系统设置权限"), "wifi_required": ("failed", "需要连接 Wi-Fi"),
    "write_rejected": ("failed", "系统拒绝写入"), "service_ready": ("succeeded", "无线调试服务已就绪"),
    "service_unverified": ("failed", "未能确认无线调试服务启动"), "rolled_back": ("failed", "系统已将开关恢复为关闭"),
    "switch_off": ("succeeded", "开关已关闭"), "switch_unverified": ("failed", "未能核验系统开关"),
    "saved": ("succeeded", "已保存"), "failed": ("failed", "操作失败"), "opened": ("succeeded", "已打开"),
    "approved": ("succeeded", "已确认"), "canceled": ("cancelled", "已取消"), "rejected": ("failed", "已拒绝"),
    "expired": ("failed", "请求已过期"), "connected": ("succeeded", "已连接"), "completed": ("succeeded", "已完成"),
    "available": ("succeeded", "发现新版本"), "current": ("succeeded", "已是最新版本"),
    "settings_opened": ("succeeded", "已打开系统设置"),
}
HEADSET_LINE = re.compile(
    r"v=1 id=([0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}) "
    r"ts=([0-9]{13}) op=([a-z_]{1,40}) step=([a-z_]{1,40})"
    r"(?: group=([0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12})"
    r" final=([01]) start=([0-9]{13}))?")


def headset_record(line, token):
    if not isinstance(line, str) or len(line) > 256:
        return None
    match = HEADSET_LINE.fullmatch(line)
    if not match:
        return None
    uid, stamp, op, step, group, final, start = match.groups()
    if op not in HEADSET_OPS or step not in HEADSET_STEPS:
        return None
    when = int(stamp) / 1000
    if when < 946684800 or when > time.time() + 86400:
        return None
    state, message = HEADSET_STEPS[step]
    if op == "pair" and step == "approved":
        state, message = "recorded", "已点击同意配对"
    key = hashlib.sha256(f"{token}/{uid}".encode("ascii")).hexdigest()[:32]
    task = key
    started = int(start or stamp)
    if not 946684800000 <= started <= int(stamp):
        return None
    code = "HEADSET_" + step.upper()
    if group:
        task = hashlib.sha256(f"{token}/{op}/{group}".encode("ascii")).hexdigest()[:32]
        code = f"HEADSET_{op.upper()}__{step.upper()}"
        if final == "0":
            state = "running"
    return dict(id=key, taskId=task, category="头显日志", task=HEADSET_OPS[op], stage="头显助手",
                state=state, code=code, message=message, action="",
                at=when, startedAt=started / 1000, elapsedMs=int(stamp)-started,
                stageElapsedMs=0, terminal=final != "0")


def import_headset_logs(token, device, server, model):
    # Pairing may already be revoked by the action we are importing. Only trust
    # the current authorized USB transport, signed package and its Android UID.
    verify_wireless_usb(device, server, token)
    setup = supports_wireless_setup(device, server, model)
    package = shell(device, "pm", "list", "packages", "-U", COMPANION_PACKAGE, server=server)
    match = re.fullmatch(r"package:" + re.escape(COMPANION_PACKAGE) + r" uid:([1-9][0-9]{4,9})", package)
    if not match:
        return 0
    apk_path = shell(device, "pm", "path", COMPANION_PACKAGE, server=server)
    if not apk_path.startswith("package:/"):
        return 0
    package_key = hashlib.sha256((package + "/" + apk_path).encode()).hexdigest()
    if companion_state(device, server, token, setup, package_key=package_key) not in ("ready", "update"):
        return 0
    raw = shell(device, "logcat", "--uid=" + match[1], "-b", "main", "-t", "300", "-v", "raw",
                "-s", "LinkDeskHeadsetOps:I", server=server)
    verify_wireless_usb(device, server, token)
    return accept_headset_logs(token, raw.splitlines()[-300:])[1]


def accept_headset_logs(token, lines):
    """One receipt ledger for USB, paired HTTPS, and retries after a lost response."""
    if not isinstance(token, str) or not re.fullmatch("[0-9a-f]{64}", token):
        return [], 0
    records = []
    acknowledged = []
    for line in lines:
        record = headset_record(line, token)
        if record and events.valid_record(record):
            records.append((HEADSET_LINE.fullmatch(line)[1], record))
        elif isinstance(line, str) and len(line) <= 256 and (old := HEADSET_LINE.fullmatch(line)):
            # Drain retired events from pre-upgrade 32-entry batches without
            # displaying them or acknowledging unrelated unknown operations.
            if old[3] in ("bluetooth_link", "bluetooth_unlink", "bluetooth_wake"):
                acknowledged.append(old[1])
    if not records:
        return acknowledged, 0
    # Retain only opaque event fingerprints across history clears and restarts.
    path = folder / ("headset-logs-" + token + ".local")
    with file_lock(path.with_suffix(".lock")):
        try:
            seen = dict.fromkeys(path.read_text("ascii").splitlines())
        except FileNotFoundError:
            seen = {}
        count = 0
        for uid, record in records:
            if record["id"] not in seen:
                if not events.deliver(record):
                    break
                seen[record["id"]] = None
                count += 1
            acknowledged.append(uid)
        if count:
            temp = path.with_suffix(".tmp")
            temp.write_text("\n".join(list(seen)[-600:]), encoding="ascii")
            temp.replace(path)
        return acknowledged, count


def run(mode, ip=None, *, wifi_target=False, authenticated_peer=None, expected_token=None):
    observations = {}
    marker = _observations.set(observations)
    try:
        result = _run(mode, ip, wifi_target=wifi_target, authenticated_peer=authenticated_peer,
                      expected_token=expected_token)
        if mode == "status" and isinstance(result, dict) and result.get("connectionLog"):
            for kind, parts in observations.items():
                result["connectionLog"].insert(-1, dict(stage=_STAGES[kind], state="recorded",
                    code=kind + "_DIAGNOSTIC", message=_diag_text(parts), action=""))
        return result
    finally:
        _observations.reset(marker)


def _run(mode, ip=None, *, wifi_target=False, authenticated_peer=None, expected_token=None):
    if mode in ("prefer-usb", "prefer-wifi"):
        return prefer_connection(mode.removeprefix("prefer-"))
    if mode in ("repair-companion", "check-companion", "update-companion"):
        # Resolve once through the same verified route as other device actions.
        known, model, usb_server, device = run("target", wifi_target=wifi_target)
        wireless = bool(device) and not possible_usb(device)
        if not device or ip != known:
            raise RuntimeError("无线头显已变化，请重新连接后再检查助手。" if wireless else
                               "USB 头显已变化，请重新授权后再检查助手。")
        with auto_lock(known):
            if pairing_revoked(known):
                raise RuntimeError(REVOKED_PAIRING)
            if wireless:
                verify_update_peer(device, usb_server, known)
            setup = supports_wireless_setup(device, usb_server, model)
            bound = (paired_peer() or {}).get("headsetToken")
            registered = not wireless and mode == "repair-companion" and (bound == known or known in read_records())
            if not wireless and bound and bound != known:
                raise RuntimeError("请先配对目标头显。")
            state = ensure_companion(device, usb_server, known, setup, automatic=True, registered=registered,
                                     wireless=wireless, check_only=mode == "check-companion")
        if mode == "check-companion":
            return state
        if mode == "update-companion":
            if state == "missing":
                raise RuntimeError("头显助手未安装，请用 USB 重新配对安装。")
            if state == "ready":
                return "头显助手版本与当前客户端版本一致。"
        return {"installed": "已补装 VR LinkDesk 头显助手。",
                "ready": "已确认头显助手可用。",
                "missing": "未安装头显助手，可通过 USB 配对安装。",
                "newer": "头显助手版本更高，请升级电脑客户端。",
                "synced": "已同步内置头显助手，已保留原有数据。"}[state]
    preferred = "wifi" if wifi_target else connection_mode() if mode in ("status", "target") else "auto"
    wifi_only = preferred == "wifi"
    # Revisit retired owners after their last client disconnects, even without a new recovery.
    if installed_generation() and mode in ("status", "connect") and private_owner_records():
        with file_lock(folder / "network-server.lock"):
            owners = private_owner_records()
            count = len(owners)
            retire_private_servers(owners, recorded_network_server())
            if len(owners) != count:
                save_private_owners(owners)
    # Refresh routes on every invocation. A USB transport and its Wi-Fi
    # counterpart can belong to different servers, even within one session.
    events.step("发现 USB", "running", "USB_DISCOVERY", "正在查询本机 USB 调试连接。")
    routes = {}
    query_failed = False
    for server in local_servers(prefer_recent=mode in ("status", "target")):
        rows = server_devices(server)
        if rows is not None:
            routes[server] = rows
        else:
            query_failed = True
    # A network-only fallback cannot see a newly plugged USB headset.
    private_port = recorded_network_server()
    if private_port is not None and private_port not in routes:
        rows = server_devices(private_port)
        if rows is not None:
            routes[private_port] = rows
    if not routes or (private_port is not None and set(routes) == {private_port}):
        try:
            routes[None] = peers(include_inactive=True)
        except (OSError, ValueError, subprocess.SubprocessError):
            query_failed = True
            routes.setdefault(None, [])
    elif 5037 not in routes:
        rows = server_devices(5037)
        if rows is not None:
            routes[5037] = rows
    usb_selection_failed = False
    identity_view = {}
    if mode == "select-usb" and not re.fullmatch(r"[0-9a-f]{64}", ip or ""):
        raise RuntimeError("请选择当前列表中的头显。")
    try:
        usb, usb_problem = probe_usb(routes, query_failed, requested=ip if mode == "select-usb" else None,
                                      view=identity_view)
    except RuntimeError as error:
        # Only conclusively unsupported USB devices may be ignored for Wi-Fi.
        # Keep ambiguous identities and explicit USB operations fail-closed.
        if isinstance(error, UnsupportedDevice) and mode in ("status", "target") and preferred != "usb":
            usb, usb_problem = None, str(error)
        else:
            code, message, action = usb_diagnostic(str(error))
            waiting = mode == "status" and code == "MULTIPLE_USB_HEADSETS"
            events.step("发现 USB", "succeeded" if waiting else "failed", code, message, action)
            if mode != "status":
                if task := events.current():
                    task.finish("failed", code, message, action)
                raise
            usb, usb_problem = None, str(error)
            usb_selection_failed = True
    routes = {server: [row for row in rows if row[1] == "device"] for server, rows in routes.items()}
    usb_server, device, usb_token, usb_model = usb if usb else (None, None, "", "")
    if mode == "select-usb":
        if not device or usb_token != ip:
            raise RuntimeError("所选 USB 头显不可用，请重新选择。")
        write_network_marker("selected-usb.local", usb_token)
        return "已选择 USB 头显。"
    if device:
        events.step("发现 USB", "succeeded", "USB_VERIFIED", "已核验目标 USB 头显。")
    elif not usb_selection_failed and usb_problem:
        code, message, action = usb_diagnostic(usb_problem)
        if code == "USB_UNSUPPORTED_DEVICE" and mode in ("status", "target") and preferred != "usb":
            events.step("发现 USB", "recorded", code, "已跳过不支持的 USB 设备，继续核验无线连接。")
        elif code == "USB_NOT_FOUND" and mode in ("connect", "status", "target"):
            events.step("发现 USB", "succeeded", "USB_ABSENT", "未检测到 USB，继续检查无线调试。")
        elif code == "USB_UNAUTHORIZED" and mode == "status":
            events.step("发现 USB", "succeeded", code, "正在等待头显授权。", action)
        else:
            events.step("发现 USB", "failed", code, message, action)
    if mode == "headset-logs":
        if not device or ip != usb_token:
            return 0
        return import_headset_logs(usb_token, device, usb_server, usb_model)
    if mode == "usb-target" or (mode == "target" and preferred != "wifi" and (device or preferred == "usb")):
        if not device:
            raise RuntimeError(usb_problem)
        return usb_token, usb_model, usb_server, device
    if not device and mode in ("on", "enable", "auto-later", "prepare"):
        raise RuntimeError(usb_problem)
    try:
        records = read_records()
    except (OSError, ValueError):
        if preferred != "usb":
            raise
        records = {}
    known = next(reversed(records), "")
    if not device and len(records) > 1:
        bound = (paired_peer() or {}).get("headsetToken")
        if bound in records and not pairing_revoked(bound):
            known = bound
    live_ip = ""
    if device:
        known, model = usb_token, usb_model
        if mode in ("on", "enable", "status", "connect", "auto-on", "prepare") or wifi_only:
            try:
                fields = shell(device, "ip", "-4", "-o", "addr", "show", "wlan0", server=usb_server).split()
                if "inet" in fields:
                    candidate = fields[fields.index("inet")+1].split("/")[0]
                    address(candidate)
                    live_ip = candidate
            except (IndexError, ValueError, OSError, RuntimeError, subprocess.SubprocessError):
                if mode in ("on", "enable", "connect", "prepare") and preferred == "auto":
                    raise
    else:
        model = records.get(known, ["", ""])[1]
    if expected_token is not None and (not expected_token or expected_token != known
                                       or (paired_peer() or {}).get("headsetToken") != expected_token):
        raise RuntimeError("目标头显已变化，已停止操作。")
    if mode == "prepare":
        if not device or ip != known:
            raise RuntimeError("USB 头显已变化，请重新连接后完成无线调试准备。")
        with auto_lock(known):
            if pairing_revoked(known) or legacy_revocation_unbound():
                raise RuntimeError(REVOKED_PAIRING)
            if not live_ip:
                raise RuntimeError("请将头显接入可信 Wi-Fi，并保持 USB 连接后重试。")
            require_wireless_pairing(known, usb_server, device, locked=True)
            control = supports_wireless_control(device, usb_server)
            setup = supports_wireless_setup(device, usb_server, model)
            system_wireless = supports_system_wireless(device, usb_server, model,
                                                       spatial=setup, control=control)
            with events.phase("准备头显无线调试", "WIFI_PREPARE",
                              "正在准备头显助手权限与当前 Wi-Fi 的无线调试授权。",
                              "请保持 USB 连接并唤醒头显后重试。"):
                install_companion(device, usb_server, known, setup, control,
                                  system_wireless=system_wireless)
            previous = auto_state(known)
            save(records, known, live_ip, model)
            save_auto(known, enabled=previous.get("enabled", False), enrolled=True,
                      paused=previous.get("paused", False),
                      tls_endpoint=previous.get("tlsEndpoint", ""), prepared=True)
        return "配对完成，头显无线调试准备完成。"
    if mode in ("auto-on", "auto-later"):
        with auto_lock(known):
            if mode == "auto-later":
                if not device or ip != known:
                    raise RuntimeError("USB 头显已变化，请刷新后重新选择。")
                if not auto_state(known):
                    save_auto(known, enabled=False)
                return "已记录选择。"
            if pairing_revoked(known) or legacy_revocation_unbound():
                raise RuntimeError(REVOKED_PAIRING)
            if device and ip != known:
                raise RuntimeError("USB 头显已变化，请刷新后重新选择。")
            previous_state = auto_state(known)
            previous = previous_state.get("tlsEndpoint", "")
            prepared = bool(previous_state.get("prepared") or previous_state.get("enrolled"))
            if not device:
                # Android assigns a new TLS port on each wireless debugging restart.
                route = verified_online_route(known, routes) if known in records else None
                if not route:
                    raise RuntimeError("请先完成 USB 配对准备并连接头显 Wi-Fi，再开启自动重连。")
                server, stored_endpoint = route
                require_wireless_pairing(known, server, stored_endpoint, locked=True)
                save_auto(known, enabled=True, enrolled=True, paused=False,
                          tls_endpoint=stored_endpoint if ":" in stored_endpoint else previous, prepared=True)
                return "自动重连已开启。断线后会自动尝试连接。"
            if not live_ip:
                raise RuntimeError("请将头显接入可信 Wi-Fi，并保持 USB 连接后重试。")
            require_wireless_pairing(known, usb_server, device, locked=True)
            if prepared:
                tls_endpoint = previous
                try:
                    tls_endpoint = usb_tls_endpoint(device, usb_server, live_ip, known) or previous
                except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                    tls_endpoint = previous
                save_auto(known, enabled=True, enrolled=True, paused=False,
                          tls_endpoint=tls_endpoint, prepared=True)
                if connection_mode() == "usb":
                    prefer_connection("auto")
                return "自动重连已开启。断线后会自动尝试连接。"
            control = supports_wireless_control(device, usb_server)
            setup = supports_wireless_setup(device, usb_server, model)
            system_wireless = supports_system_wireless(device, usb_server, model, spatial=setup, control=control)
            if not prepared:
                with events.phase("准备头显助手", "WIFI_COMPANION_PREPARE", "正在核验头显助手与无线调试权限。",
                                  "请保持 USB 连接，唤醒头显后重试。"):
                    install_companion(device, usb_server, known, setup, control,
                                      system_wireless=system_wireless)
            tls_endpoint = previous
            if not tls_endpoint and system_wireless:
                try:
                    tls_endpoint = usb_tls_endpoint(device, usb_server, live_ip, known) or ""
                except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                    tls_endpoint = ""
            save(records, known, live_ip, model)
            save_auto(known, enabled=True, enrolled=True, paused=False,
                      tls_endpoint=tls_endpoint, prepared=True)
            if connection_mode() == "usb":
                prefer_connection("auto")
        return "自动重连已开启。请确认第 5 步 Wi-Fi 已连接。"

    if mode in ("on", "enable") and supports_system_wireless(device, usb_server, model):
        if not live_ip:
            raise RuntimeError("请连接 USB、允许调试并接入可信 Wi-Fi。")
        with auto_lock(known):
            require_wireless_pairing(known, usb_server, device, locked=True)
            automatic = auto_state(known)
            previous = automatic.get("tlsEndpoint", "")
            if mode == "enable":
                resolved = enable_system_wireless(known, device, usb_server, live_ip)
                save(records, known, live_ip, model)
                save_auto(known, enabled=automatic.get("enabled", False), enrolled=True,
                          tls_endpoint=resolved)
                return "无线调试已开启，可以点击连接。"
            server, transport, resolved, model, _ = system_wireless_route(
                known, device, usb_server, live_ip, routes, previous)
            require_wireless_pairing(known, server, transport, locked=True)
            save(records, known, live_ip, model)
            save_auto(known, enabled=automatic.get("enabled", False), enrolled=True,
                      tls_endpoint=resolved if ":" in resolved else previous)
            events.step("验证无线连接", "succeeded", "WIFI_VERIFIED", "已核验头显无线调试连接。")
        return "无线连接已验证，可以拔下 USB 线。"

    automatic = auto_state(known)
    enabled = automatic.get("enabled", False)
    prepared = bool(automatic.get("prepared") or automatic.get("enrolled") or enabled)
    if (mode in ("auto-off", "disconnect") and re.fullmatch(r"[0-9a-f]{64}", known)
            and (automatic or auto_path(known).with_suffix(".lock").is_file())):
        with auto_lock(known):
            automatic = auto_state(known)
            if automatic.get("enrolled"):
                save_auto(known, enabled=mode == "disconnect" and automatic.get("enabled", False), enrolled=True,
                          paused=mode != "auto-off" or automatic.get("paused", False),
                          tls_endpoint=automatic.get("tlsEndpoint", ""))
                if mode != "auto-off":
                    routes = {server: peers(server) for server in routes}
    if mode == "auto-off":
        return "自动重连已关闭。当前 Wi-Fi 连接和头显无线调试保持不变。"

    revoked = pairing_revoked(known) or legacy_revocation_unbound()
    peer = paired_peer()
    can_verify_wireless = bool(known and isinstance(peer, dict) and peer.get("headsetToken", "") in ("", known))
    confirmed = bool(can_verify_wireless and peer == authenticated_peer and peer.get("headsetToken") == known)
    live_receipts = set()
    if mode == "status" and device and can_verify_wireless and not revoked and not confirmed:
        try:
            require_wireless_pairing(known, usb_server, device, live_receipts=live_receipts)
            confirmed = True
        except RuntimeError:
            revoked = pairing_revoked(known)
    if revoked:
        enabled = False
    if revoked and mode in ("connect", "on", "enable", "off"):
        raise RuntimeError(REVOKED_PAIRING)
    enrolled = known in records and not revoked
    host = ip or live_ip or records.get(known, [""])[0]
    try:
        endpoint = address(host) if host else ""
    except (ValueError, RuntimeError):
        if preferred != "usb":
            raise
        endpoint = ""
    # An already authorized transport can survive DHCP changes on another server.
    if enrolled and not ip and not any(row[0] == endpoint for rows in routes.values() for row in rows):
        for server, rows in routes.items():
            for row in rows:
                candidate = row[0]
                if ":" not in candidate:
                    continue
                try:
                    new_host = candidate.split(":")[0]
                    address(new_host)
                    current = identity(candidate, server)
                    if current[0] == known:
                        check_binding(paired_peer(), known, getattr(current, "details", None))
                        host, endpoint = new_host, candidate
                        break
                except (ValueError, RuntimeError, subprocess.SubprocessError):
                    continue
            else:
                continue
            break
    matches = [server for server, rows in routes.items() if not revoked and any(p[0] == endpoint for p in rows)]
    online = bool(matches)
    wifi_server = matches[0] if online else (usb_server if device else next(iter(routes)))
    transport = endpoint
    automatic_route = None
    auto_problem = ""
    probe_error = None
    manual_routes = []
    wireless_profile = None
    if automatic.get("enrolled") and enrolled:
        if mode in ("disconnect", "off"):
            for server, rows in routes.items():
                found = auto_route(known, {server: rows}, False, automatic.get("tlsEndpoint", ""))
                if found:
                    manual_routes.append(found)
                elif server in matches:
                    verified = verify_auto_peer(known, server, endpoint)
                    if verified:
                        manual_routes.append((server, endpoint, endpoint, verified, LEGACY_SERVICE))
            automatic_route = next(iter(manual_routes), None)
        elif can_verify_wireless and ((mode in ("status", "target") and preferred != "usb" and not automatic.get("paused")
               and (not device or not online)) or (mode in ("connect", "on") and not ip and not online)):
            with auto_lock(known):
                automatic = auto_state(known)
                enabled = automatic.get("enabled", False)
                now = time.time()
                manual = mode in ("connect", "on")
                paused = automatic.get("paused", False)
                retry_at = automatic.get("retryAt", 0)
                previous_endpoint = automatic.get("tlsEndpoint", "")
                tls_endpoint = previous_endpoint
                reconnect_result = automatic.get("reconnectResult", "")
                attempt = manual or (enabled and not paused and mode == "status"
                                     and not usb_selection_failed and now >= retry_at)
                recovery_error = None
                _observe("AUTO", "手动请求 " + _switch(manual) + " 允许本轮尝试 " + _switch(attempt)
                         + " 有缓存端点 " + _switch(tls_endpoint) + " 正在退避 " + _switch(now < retry_at)
                         + " 有线选择异常 " + _switch(usb_selection_failed))
                trace = reconnect_task(automatic) if attempt and not manual else None
                if trace and not reconnect_result:
                    trace.emit("验证无线连接", "running", "WIFI_AUTO_START", "正在核验头显无线调试连接。")
                if not pairing_revoked(known) and not legacy_revocation_unbound() and paired_peer() == peer and (manual or not paused):
                    try:
                        if attempt:
                            events.step("验证无线连接", "running", "WIFI_RECONNECT",
                                        "正在连接并核验已配对的头显。")
                        usb_endpoint = ""
                        system_wireless = bool(attempt and device and live_ip and
                                               supports_system_wireless(device, usb_server, model))
                        if system_wireless and manual:
                            if headset_wifi_enabled(device, usb_server) is False:
                                raise PairedTLSError("WIFI_SYSTEM_NOT_ENABLED", "头显无线调试未开启。",
                                                     "请在头显助手中开启无线调试。")
                            automatic_route = discover_system_route(known, device, usb_server, live_ip, routes, tls_endpoint)
                        else:
                            if system_wireless and headset_wifi_enabled(device, usb_server):
                                usb_endpoint = usb_tls_endpoint(device, usb_server, live_ip, known)
                                if not usb_endpoint:
                                    reported = companion_tls_port(device, usb_server, known)
                                    if reported:
                                        usb_endpoint = address(live_ip).partition(":")[0] + ":" + reported
                            automatic_route = auto_route(known, routes, attempt, usb_endpoint or tls_endpoint,
                                                         tls_only=system_wireless)
                        if automatic_route:
                            wireless_profile = require_wireless_pairing(
                                known, automatic_route[0], automatic_route[1], locked=True)
                        if attempt and automatic_route:
                            events.step("验证无线连接", "succeeded", "WIFI_VERIFIED",
                                        "已核验头显无线调试连接。")
                    except (RuntimeError, OSError, subprocess.SubprocessError) as error:
                        if automatic_route:
                            online = False
                            confirmed = False
                        automatic_route = None
                        if pairing_revoked(known):
                            revoked = True
                            online = enabled = enrolled = False
                        if isinstance(error, PairingProbeError):
                            probe_error = recovery_error = error
                        elif isinstance(error, PairedTLSError):
                            recovery_error = error
                            if manual:
                                events.step("验证无线连接", "failed", error.code, error.message, error.advice)
                                if task := events.current():
                                    task.finish("failed", error.code, error.message, error.advice)
                        if mode != "status":
                            raise
                        auto_problem = (str(error) if isinstance(error, RuntimeError) else
                                        "自动连接暂时失败，请检查本机无线调试服务后重试。")
                if trace:
                    code, message, action = (
                        ("WIFI_AUTO_VERIFIED", "已核验头显无线调试连接。", "") if automatic_route else
                        ("WIFI_AUTO_QUERY_FAILED", "无线调试服务查询失败。", "请检查本机无线调试服务及两端网络。")
                        if auto_problem else ("WIFI_AUTO_WAITING", "尚未发现可核验的头显无线连接。",
                                              "请检查头显无线调试授权与两端网络。"))
                    if auto_problem in (REVOKED_PAIRING, UNVERIFIED_PAIRING, MISSING_PAIRING, OTHER_COMPUTER_PAIRED,
                                       LEGACY_PAIRING_SELECTION, PAIRING_UPDATE_REQUIRED):
                        code, message, action = "WIFI_PAIRING_NOT_VERIFIED", "未能核验头显与本机的配对。", auto_problem
                    if recovery_error is not None:
                        code, message, action = recovery_error.code, recovery_error.message, recovery_error.advice
                    if code != reconnect_result or (code == "WIFI_AUTO_WAITING" and not automatic.get("waitingTask")):
                        for kind, parts in (_observations.get() or {}).items():
                            trace.emit(_STAGES[kind], "recorded", kind + "_DIAGNOSTIC", _diag_text(parts))
                    if code == "WIFI_AUTO_WAITING":
                        if not automatic.get("waitingTask"):
                            trace.emit("等待无线调试", "running", code, message, action)
                    elif code != reconnect_result:
                        trace.finish("succeeded" if automatic_route else "failed", code, message, action)
                    reconnect_result = code
                if automatic_route:
                    route_server, route_transport, resolved, _, service = automatic_route
                    if service == TLS_SERVICE:
                        candidate = resolved if isinstance(resolved, str) and ":" in resolved else route_transport
                        numeric = resolve_tls_endpoint(known, route_server, candidate, live_ip or host)
                        if numeric:
                            tls_endpoint = numeric
                            automatic_route = (route_server, route_transport, numeric, automatic_route[3], service)
                resumed = manual and paused and automatic_route is not None
                if not revoked and ((attempt and not manual) or tls_endpoint != previous_endpoint or resumed):
                    save_auto(known, enabled=enabled, enrolled=True, paused=paused and not automatic_route,
                              retry_at=now + AUTO_RETRY_SECONDS if attempt else retry_at, tls_endpoint=tls_endpoint,
                              reconnect_result=reconnect_result,
                              waiting_task=trace if reconnect_result == "WIFI_AUTO_WAITING" else None)
        if automatic_route:
            wifi_server, transport, endpoint, model, _ = automatic_route
            host = endpoint.split(":")[0] if ":" in endpoint else host
            online = True
    # Preparation may have stopped after pairing but before saving the network record.
    # Recover only this USB peer, using a fresh receipt and its live address.
    recovering = bool(mode == "connect" and not enrolled and device and live_ip and not ip
                      and model == "B3110" and known and (peer or {}).get("headsetToken") == known)
    if recovering:
        if headset_wifi_enabled(device, usb_server) is not True:
            raise RuntimeError("请先在头显助手中开启无线调试。")
        require_wireless_pairing(known, usb_server, device, require_receipt=True)
        if shell(device, "getprop", "ro.adb.secure", server=usb_server) != "1":
            raise RuntimeError("头显未启用 ADB 身份验证。")
        online = False
    elif mode in ("on", "enable"):
        if not device or not live_ip:
            raise RuntimeError("请连接 USB、允许调试并接入可信 Wi-Fi。")
        require_wireless_pairing(known, usb_server, device)
        if shell(device, "getprop", "ro.adb.secure", server=usb_server) != "1":
            raise RuntimeError("头显未启用 ADB 身份验证。")
    elif not enrolled and mode not in ("status", "target") and not (mode == "off" and device):
        raise RuntimeError("请先用 USB 登记这台头显。")
    if online and not automatic_route and (enrolled or mode in ("on", "enable")):
        try:
            current = identity(endpoint, wifi_server)
            token, remote = current
            if token != known:
                raise RuntimeError("无线地址指向其他设备，已停止。")
            check_binding(peer, token, getattr(current, "details", None))
            model = remote
        except (OSError, RuntimeError, subprocess.SubprocessError):
            if mode != "status":
                raise
            online = False
            auto_problem = "无法核对无线头显序列号，未连接。"
    if online and not automatic_route and mode not in ("disconnect", "auto-off", "auto-later") and not (mode == "off" and device):
        try:
            wireless_profile = require_wireless_pairing(known, wifi_server, transport, live_receipts=live_receipts)
        except RuntimeError as error:
            if mode != "status":
                raise
            auto_problem = str(error)
            if isinstance(error, PairingProbeError):
                probe_error = error
            online = False
            revoked = pairing_revoked(known)
            if revoked:
                enabled = enrolled = False
    if online and automatic.get("waitingTask") and mode in ("status", "connect", "on"):
        finish_pending_reconnect(known)
    if automatic_route and mode in ("connect", "on"):
        commit_verified_connection(known, records, host or live_ip, model, endpoint, server=wifi_server)
        return "无线连接已验证，可以拔下 USB 线。"
    if mode == "target":
        if revoked and (wifi_only or not device):
            raise RuntimeError(REVOKED_PAIRING)
        if wifi_only:
            if not (online and enrolled):
                raise RuntimeError("请先连接并验证头显的无线连接。")
            return known, model, wifi_server, transport
        if not device and not (online and enrolled):
            raise RuntimeError(usb_problem)
        return (known, model, usb_server if device else wifi_server, device or transport)
    if mode == "status":
        try:
            listening = bool(device and shell(device, "getprop", "service.adb.tcp.port", server=usb_server) == port)
        except (OSError, RuntimeError, subprocess.SubprocessError):
            if preferred == "auto":
                raise
            listening = False
        if preferred != "usb":
            if enrolled and live_ip and (records[known][0] != live_ip or known != next(reversed(records))):
                save(records, known, live_ip, model)
            if online and enrolled and not device and not ip and records[known][0] != host:
                save(records, known, host, model)
        name, image = display(model)
        supported = supports_wireless_setup(device, usb_server, model) if device else model == "B3110"
        package_state = companion_state(device, usb_server, known, supported) if device else "unknown"
        control_available = supported
        if device and not supported:
            try:
                control_available = supports_wireless_control(device, usb_server)
            except PairedTLSError:
                control_available = False
        headset_wifi = None
        if device or online:
            try:
                headset_wifi = (headset_wifi_enabled(device, usb_server) if device else
                                headset_wifi_enabled(transport, wifi_server))
            except RuntimeError:
                pass
        headset_wireless_ready = bool(online and enrolled)
        if not headset_wireless_ready and device and headset_wifi:
            try:
                current_port = usb_tls_port(device, usb_server, known, expected_host=live_ip)
                if not current_port and not listening and (enrolled or confirmed):
                    current_port = companion_tls_port(device, usb_server, known)
                headset_wireless_ready = bool(current_port or listening)
                if current_port and live_ip:
                    endpoint = live_ip + ":" + current_port
                elif not listening and model == "B3110":
                    endpoint = ""
            except RuntimeError:
                pass
        wifi_pending = not online and not revoked and auto_problem == UNVERIFIED_PAIRING
        auto_pending = bool(enabled and not (confirmed or (online and enrolled)))
        hint = (auto_problem if auto_problem and not online else
                REVOKED_PAIRING if revoked else
                usb_problem if usb_problem != NO_USB_HEADSET and not device and not online else
                UNVERIFIED_PAIRING if auto_pending else
                "自动连接等待头显发布已授权的无线调试服务。"
                if enabled and not device and not online and preferred != "usb" else
                "仅有上次记录。若重启后无线调试已关闭，请插 USB 重新开启。"
                if enrolled and not device and not online else usb_problem if not online else "")

        ready = (bool(device) and not wifi_only) or (preferred != "usb" and online and enrolled)
        running = companion_version = None
        if ready and not revoked:
            current_device, current_server = (device, usb_server) if device and not wifi_only else (transport, wifi_server)
            running = companion_running(current_device, current_server, known)
            if running is None and (current_server, current_device) in live_receipts:
                running = True
            if (paired_peer() or {}).get("headsetToken") == known:
                companion_version = installed_companion_version(current_device, current_server, known)
        usb_debugging = None
        if device or (online and enrolled):
            usb_debugging = usb_debugging_status(
                known, device or transport, usb_server if device else wifi_server,
                headset_wireless_ready and headset_wifi is not False)
        # A quick unplug/replug can happen between consecutive desktop status polls.
        transport_id = next((field for row in routes.get(usb_server, []) if device and row[0] == device
                             for field in row[2:] if re.fullmatch(r"transport_id:[1-9][0-9]*", field)), "")
        result = dict(token=known if ready else "", usbSession=f"{usb_server or 5037}/{transport_id}" if device else "", hint=hint, usbHint=usb_problem, mode=preferred,
                      connectionLog=connection_log(bool(device), usb_problem, online and enrolled, wifi_pending, probe_error,
                                                   usb_diagnostic_text=identity_view.pop("usbDiagnostic", "")),
                      wifiVerificationPending=wifi_pending,
                      vendor="quest" if "quest" in model.lower() else "pico", usb=bool(device), online=online and enrolled, listening=listening,
                      endpoint="" if revoked else endpoint, live=bool(live_ip) and not revoked, enrolled=enrolled,
                      wifiPairingRevoked=revoked,
                      usbDebuggingEnabled=usb_debugging,
                      companionRunning=running, companionVersion=companion_version, companionState=package_state,
                      model=name, image=image, updated=cache.stat().st_mtime if cache.exists() else 0,
                      communityAvailable=control_available,
                      headsetWifiEnabled=headset_wifi, headsetWirelessReady=headset_wireless_ready,
                      wirelessPrepared=bool(prepared or headset_wireless_ready),
                      autoEnabled=enabled, autoPending=auto_pending,
                      autoPaused=bool(automatic.get("paused")),
                      autoActive=enabled and not auto_pending and preferred != "usb" and not automatic.get("paused"),
                      pairingVerified=bool(confirmed or (online and enrolled)) and not revoked,
                      autoAvailable=bool(device and live_ip), autoToken=known if device else "",
                      autoOffer=bool(device and live_ip and not automatic and not revoked))
        if online and enrolled and not device and not usb_selection_failed:
            try:
                current = wireless_profile or device_identity(transport, wifi_server, known)
                check_binding(paired_peer(), known, current)
                identity_view["deviceIdentity"] = current
            except (RuntimeError, OSError, subprocess.SubprocessError):
                pass
        _observe("SETUP", "有线调试已开启 " + _switch(usb_debugging) + " 助手进程运行 " + _switch(running)
                 + " 准备完成 " + _switch(result["wirelessPrepared"]))
        _observe("PAIR", "本机已登记 " + _switch(enrolled) + " 配对已撤销 " + _switch(revoked)
                 + " 核验通过 " + _switch(result["pairingVerified"]) + " 等待核验 " + _switch(wifi_pending))
        _observe("WIFI", "头显无线调试已开启 " + _switch(headset_wifi) + " 无线服务就绪 " + _switch(headset_wireless_ready)
                 + " 当前地址已获取 " + _switch(live_ip) + " 无线在线 " + _switch(online and enrolled))
        _observe("AUTO", "自动重连已开启 " + _switch(enabled) + " 已暂停 " + _switch(automatic.get("paused", False))
                 + " 等待重连 " + _switch(auto_pending))
        result.update(identity_view)
        result["flow"] = device_flow.describe(result)
        return result
    if mode == "disconnect":
        if online:
            links = [(server, target) for server, target, _, _, _ in manual_routes] or [(wifi_server, transport)]
            with disconnect_lock(known):
                report_wireless_disconnect(known, links)
                for server, target in links:
                    via(server, "disconnect", target)
            for server, target in links:
                if any(p[0] == target for p in peers(server)):
                    raise RuntimeError("无线连接尚未断开。")
        return "本机已断开，头显仍允许无线调试。"
    if mode == "off":
        if not device and not online:
            raise RuntimeError("请先连接头显，再关闭头显无线调试。")
        target = device or transport
        server = usb_server if device else wifi_server
        with auto_lock(known):
            return close_headset_debugging(known, server, target, bool(device),
                                           tls=bool(automatic_route and automatic_route[4] == TLS_SERVICE
                                                    and not automatic_route[2].endswith(":" + port)))
    else:
        if mode in ("on", "enable") and shell(device, "getprop", "service.adb.tcp.port", server=usb_server) != port:
            save(records, known, host, model)
            via(usb_server, "-s", device, "tcpip", port)
            time.sleep(2)
            online = False
        if mode == "enable":
            save(records, known, host, model)
            return "无线调试已开启，可以点击连接。"
        if not online:
            if not can_verify_wireless:
                raise RuntimeError(MISSING_PAIRING)
            fresh = []
            if device and live_ip:
                try:
                    fresh_endpoint = usb_tls_endpoint(device, usb_server, live_ip, known)
                except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                    fresh_endpoint = ""
                if not fresh_endpoint and (peer or {}).get("headsetToken") == known:
                    helper_port = companion_tls_port(device, usb_server, known)
                    if helper_port:
                        fresh_endpoint = live_ip + ":" + helper_port
                if fresh_endpoint:
                    fresh.append(fresh_endpoint)
            if recovering and not fresh:
                raise RuntimeError("未读取到加密调试端口，请保持头显助手打开，在头显确认无线调试授权后重试。")
            candidates = fresh if recovering else connect_endpoint_candidates(known, routes, *fresh)
            if not recovering and endpoint and endpoint not in candidates:
                candidates.append(endpoint)
            candidates = candidates[:6]
            if not candidates:
                raise RuntimeError("未找到头显无线调试地址，请确认电脑与头显连接同一 Wi-Fi。")
            last_error = None
            refused = failed_route = False
            with auto_lock(known):
                if pairing_revoked(known) or legacy_revocation_unbound():
                    raise RuntimeError(REVOKED_PAIRING)
                for candidate in candidates:
                    candidate_server = wifi_server
                    try:
                        candidate_server = connect_route(candidate_server, routes, candidate)
                        token, remote = identity(candidate, candidate_server)
                        if token != known:
                            raise RuntimeError("无线设备与登记头显不符，已停止。")
                        require_wireless_pairing(known, candidate_server, candidate, locked=True, require_receipt=recovering)
                    except (RuntimeError, subprocess.SubprocessError) as error:
                        last_error = error
                        detail = str(error)
                        refused = refused or "拒绝连接" in detail or "refused" in detail.lower()
                        failed_route = failed_route or "同一 Wi-Fi" in detail or "同一局域网" in detail
                        try:
                            via(candidate_server, "disconnect", candidate)
                        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                            pass
                        continue
                    wifi_server, endpoint, model, online = candidate_server, candidate, remote, True
                    host = candidate.split(":")[0] if ":" in candidate else host
                    break
            if not online:
                pairing_messages = (REVOKED_PAIRING, UNVERIFIED_PAIRING, MISSING_PAIRING,
                                    OTHER_COMPUTER_PAIRED, LEGACY_PAIRING_SELECTION,
                                    PAIRING_UPDATE_REQUIRED)
                detail = str(last_error) if last_error else ""
                if isinstance(last_error, PairingProbeError) or detail in pairing_messages:
                    raise last_error or RuntimeError(UNVERIFIED_PAIRING)
                if refused:
                    raise RuntimeError("头显无线调试服务未就绪，请确认头显仍显示「已开启」后重试。")
                if failed_route or not detail:
                    raise RuntimeError("电脑无法连接到头显，请确认两台设备处于同一 Wi-Fi，且网络允许设备互连。")
                raise RuntimeError(detail)
        target = endpoint
    commit_verified_connection(known, records, host or live_ip, model, endpoint, server=wifi_server)
    return "无线连接已验证，可以拔下 USB 线。"


def usb_diagnostic(hint):
    if "未识别到 PICO 或 Quest" in hint:
        return "USB_UNSUPPORTED_DEVICE", "未识别到 PICO 或 Quest 头显。", "请检查连接的设备型号和调试授权。"
    if hint == MULTIPLE_USB_HEADSETS:
        return "MULTIPLE_USB_HEADSETS", "检测到多台 USB 头显。", "请点击「选择头显」，核对序列号后选择目标设备。"
    if "无法确认是否只有一台" in hint:
        return "USB_SELECTION_UNCERTAIN", "无法唯一确认目标 USB 头显。", USB_SELECTION_HELP
    if "尚未授权" in hint:
        return "USB_UNAUTHORIZED", "USB 调试尚未授权。", "请在头显内允许这台电脑调试。"
    if "当前离线" in hint:
        return "USB_OFFLINE", "USB 头显当前离线。", "请唤醒头显并重新插拔 USB 数据线。"
    if "未检测到" in hint:
        return "USB_NOT_FOUND", "未检测到 USB 头显。", "请检查 USB 数据线及头显的 USB 调试状态。"
    return "USB_QUERY_FAILED", "无法核验 USB 头显。", "请检查目标设备的调试连接后重试。"


def connection_log(usb, hint, online, pending=False, probe_error=None, *, usb_diagnostic_text=""):
    """One passive observation for both clients. USB-only commands still require a device."""
    code, message, action = usb_diagnostic(hint or "未检测到 USB 头显。")
    if usb:
        code, message, action = "USB_CONNECTED", "USB 调试已连接。", ""
    elif code == "USB_NOT_FOUND":
        code, message, action = "USB_ABSENT", "未检测到 USB 头显。", ""
    elif online and code == "USB_UNSUPPORTED_DEVICE":
        message, action = "已跳过不支持的 USB 设备。", ""
    waiting = code in ("USB_UNAUTHORIZED", "MULTIPLE_USB_HEADSETS")
    state = "failed" if action and not waiting else "succeeded"
    return [
        dict(stage="USB 发现", state=state, code=code, message=message, action=action),
        dict(stage="无线连接", state="failed", code=probe_error.code if probe_error else "WIFI_PAIRING_NOT_VERIFIED",
             message=probe_error.message if probe_error else "无线调试配对待核验。", action=UNVERIFIED_PAIRING) if pending else
        dict(stage="无线连接", state="succeeded", code="WIFI_CONNECTED" if online else "WIFI_DISCONNECTED",
             message="无线调试已连接。" if online else "无线调试未连接。", action=""),
        *([dict(stage="USB 诊断", state="recorded", code="USB_DIAGNOSTIC", message=usb_diagnostic_text,
                action="")] if usb_diagnostic_text else []),
        dict(stage="检查完成", state="failed", code="WIFI_NEEDS_ATTENTION",
             message="无线调试配对待核验。", action=UNVERIFIED_PAIRING) if pending and (not action or waiting) else
        dict(stage="检查完成", state="succeeded", code="CONNECTION_CHECKED",
             message="等待头显授权。" if code == "USB_UNAUTHORIZED" else "等待选择头显。", action="") if waiting else
        dict(stage="检查完成", state=state, code="USB_NEEDS_ATTENTION" if action else "CONNECTION_CHECKED",
             message="USB 调试需要处理。" if action else "已完成设备连接状态检查。",
             action="请查看 USB 发现阶段的提示。" if action else ""),
    ]


WIRELESS_TASKS = {"enable": "开启无线调试", "on": "开启无线调试", "off": "关闭头显无线调试", "connect": "连接 Wi-Fi",
                  "disconnect": "断开 Wi-Fi", "auto-on": "开启自动重连", "auto-off": "关闭自动重连",
                  "auto-later": "保存无线调试选择", "prepare": "准备头显无线调试",
                  "repair-companion": "检查头显助手",
                  "check-companion": "检查头显助手更新", "update-companion": "更新头显助手",
                  "prefer-usb": "选择 USB 调试", "prefer-wifi": "选择无线调试"}


def run_logged(mode, ip=None):
    name = WIRELESS_TASKS.get(mode)
    if not name:
        return run(mode, ip)
    with events.tracked("连接与配对", name) as task:
        try:
            result = run(mode, ip)
            if mode == "auto-on":
                events.step("保存偏好", "succeeded", "AUTO_SAVED", "已开启自动重连。")
            elif mode == "auto-off":
                events.step("保存偏好", "succeeded", "AUTO_OFF", "已关闭自动重连，当前连接保留。")
            elif mode == "disconnect":
                events.step("断开连接", "succeeded", "AUTO_PAUSED", "Wi-Fi 已断开，手动连接可恢复。")
            return result
        except (PairedTLSError, PairingProbeError) as error:
            task.finish("failed", error.code, error.message, error.advice)
            raise
        except RuntimeError as error:
            detail = str(error)
            if detail in (REVOKED_PAIRING, UNVERIFIED_PAIRING, MISSING_PAIRING, OTHER_COMPUTER_PAIRED,
                          LEGACY_PAIRING_SELECTION, PAIRING_UPDATE_REQUIRED):
                task.finish("failed", "WIFI_PAIRING_NOT_VERIFIED", "未能核验头显与本机的配对。", detail)
            normalized = device_flow.friendly_error(error)
            if mode == "connect" and not task.terminal:
                message = normalized if re.fullmatch(r"[\u4e00-\u9fff WiFiUSB-]+[。，！、；\u4e00-\u9fff WiFiUSB-]*", normalized) else "无线连接未完成。"
                task.finish("failed", "WIFI_CONNECT_FAILED", message, "请查看无线调试服务及配对核验状态。")
            if normalized != detail:
                raise RuntimeError(normalized) from error
            raise


def main():
    parser = argparse.ArgumentParser(description="PICO 无线调试")
    parser.add_argument("mode", choices=["select-usb", "enable", "on", "off", "connect", "disconnect", "status", "prefer-usb", "prefer-wifi",
                                         "auto-on", "auto-off", "auto-later", "prepare", "repair-companion",
                                         "check-companion", "update-companion", "headset-logs"])
    parser.add_argument("ip", nargs="?")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    if args.ip and args.mode not in ("select-usb", "headset-logs", "connect", "auto-on", "auto-later",
                                     "prepare", "repair-companion", "check-companion", "update-companion"):
        parser.error("仅 connect 可指定地址，其他操作仅在 USB 设置时可指定头显凭据")
    result = (device_flow.run_action(args.mode, args.ip)
              if args.mode not in ("select-usb", "status", "target", "headset-logs", "prefer-usb", "prefer-wifi")
              else run_logged(args.mode, args.ip))
    if args.mode == "status":
        if args.json:
            print(json.dumps(result))
        else:
            print(result["model"], "无线连接已验证" if result["online"] else
                  "仅 USB 已连接" if result["usb"] else "头显未连接", result["endpoint"])
    else:
        print(result)


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as exc:
        print(str(exc) if isinstance(exc, RuntimeError) else "连接失败，请确认 USB 授权和 Wi-Fi 状态再重试。", file=sys.stderr)
        sys.exit(1)
