"""One explicitly paired companion per computer. USB is used only for setup."""
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import socket
import shlex
import time
import subprocess
import sys
import tempfile
from threading import Lock

ROOT = Path(__file__).resolve().parent
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))
import wireless as w
import task_events as events
from direct_link import Bridge, HEADSET_WIRELESS_FIELDS, HEX_ID, ProtocolError, UpdateGate

FLAGS = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
HOME = w.DIRECT_FOLDER
CONFIG = HOME / "peer.json"
HEARTBEAT_INTERVAL = 10
PAIRING_TIMEOUT = 180
PAIRING_USB_INTERVAL = 6
IDENTITY_CHANGED = "头显序列号已变化，请核对 USB 设备后重新配对。"


class PairingIdentityChanged(RuntimeError):
    pass


def pair_diagnostic(stage, *, status=None, revision=None, task=None):
    # Keep raw receipts, addresses, serials and exception text out of shared logs.
    text = "识别版本 101；" + stage
    if status is not None:
        code = str(status) if type(status) is int and 0 <= status <= 9999 else "未知"
        text += "；状态码：" + code + "；版本标记：" + ("有" if revision else "无")
    with events.bound(task if task is not None else events.current()):
        events.step("配对诊断", "recorded", "PAIR_DIAGNOSTIC", text)


def paired_device_label(peer):
    profile = (peer or {}).get("deviceIdentity")
    if not isinstance(profile, dict):
        return ""
    return " · ".join(f"{label} {profile[key].strip()}" for key, label in
                      (("model", "型号"), ("serial", "序列号"))
                      if isinstance(profile.get(key), str) and profile[key].strip())


def pairing_identity(peer, device, server, token):
    current = w.device_identity(device, server, token)
    if "deviceIdentity" in peer and peer["deviceIdentity"].get("serial") != current["serial"]:
        raise PairingIdentityChanged(IDENTITY_CHANGED)
    return current


def private_file(path, data):
    with open(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as stream:
        stream.write(data)


def pairing_generation(peer):
    secret = (peer or {}).get("token")
    return hashlib.sha256(secret.encode()).hexdigest()[:24] if isinstance(secret, str) and secret else ""


def identity():
    HOME.mkdir(mode=0o700, parents=True, exist_ok=True)
    cert, key = HOME / "server.pem", HOME / "server.key"
    if not (cert.exists() and key.exists()):
        with tempfile.TemporaryDirectory(dir=HOME) as scratch:
            scratch = Path(scratch)
            store = scratch / "identity.p12"
            password = secrets.token_hex(32)
            def java(tool, *args):
                exe = ROOT / "jre/bin" / (tool + ".exe" if w.windows else tool)
                return subprocess.run([str(exe), *args], check=True, timeout=30, cwd=scratch,
                                      input=password.encode(), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                      creationflags=FLAGS, env=dict(os.environ, VRLD_STORE=password)).stdout
            java("keytool", "-genkeypair", "-alias", "direct", "-keyalg", "RSA", "-keysize", "2048",
                 "-dname", "CN=VR LinkDesk", "-validity", "3650", "-storetype", "PKCS12",
                 "-storepass:env", "VRLD_STORE", "-keystore", str(store))
            public, secret = java("java", "-cp", str(ROOT / "linkdesk.jar"), "LinkDeskIdentity", str(store)).splitlines()
            for path, label, data in ((key, b"PRIVATE KEY", secret), (cert, b"CERTIFICATE", public)):
                temp = scratch / path.name
                private_file(temp, b"-----BEGIN " + label + b"-----\n" + base64.encodebytes(base64.b64decode(data))
                             + b"-----END " + label + b"-----\n")
                temp.replace(path)
    return cert, key, w.certificate_pin(cert)


def route(ip):
    w.address(ip)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.connect((ip, 43821))
        host = sock.getsockname()[0]
    w.address(host)
    return host


def verified_usb(token):
    if not token or not re.fullmatch(r"[0-9a-f]{64}", token):
        raise RuntimeError("请先用 USB 连接并允许调试。")
    current, _, server, device = w.run("usb-target")
    if current != token:
        raise RuntimeError("USB 头显已变化，请重新配对。")
    fields = w.shell(device, "ip", "-4", "-o", "addr", "show", "wlan0", server=server).split()
    try:
        return server, device, route(fields[fields.index("inet")+1].split("/")[0])
    except (OSError, ValueError, IndexError):
        raise RuntimeError("请检查头显和电脑是否接入同一 Wi-Fi。") from None


def launch(server, device, host, pin, token, spatial, revision, replace_existing=False):
    # Pass the name as one shell argument. Never expose the pairing token in process arguments.
    name = shlex.quote(w.computer_name())
    activity = "SpatialActivity" if spatial else "MainActivity"
    command = (f"am start -W -n {w.COMPANION_PACKAGE}/.{activity} "
               f"--es computerName {name} --es host {host} --es pin {pin} --es token {token} "
               f"--es pairingRevision {revision} --es pairingRequestedAt {time.time_ns() // 1_000_000}"
               + (" --ez replaceExisting true" if replace_existing else ""))
    result = w.companion_command(server, device, command, timeout=20)
    if result.returncode or b"Status: ok" not in result.stdout.splitlines():
        raise RuntimeError("无法打开头显配对页面，请检查 USB 和安装权限。")


class Session:
    def __init__(self):
        self.bridge = None
        self.work_gate = UpdateGate()
        self.pending = None
        self.pairing_lock = Lock()
        self.peer = json.loads(CONFIG.read_text("utf-8")) if CONFIG.is_file() else None
        self.pin = ""
        self.heartbeat_route = None
        self.heartbeat_headset = ""
        self.verified_legacy_usb = ""
        self.heartbeat_retry_at = 0
        self.pairing_usb_retry_at = 0
        self.restore_usb_checked = ""
        self.restore_usb_target = None
        self.restore_retry_at = 0
        self.restore_retryable = False
        self.restore_attempts = 0
        self.pairing_hint = ""
        self.pairing_task = None
        self.last_assistant_online = None
        self.lan_retry_at = 0
        self.usb_pairing_check_at = 0

    def start(self, peer):
        cert, key, pin = identity()
        self.pin = pin
        w.address(peer["host"])
        bridge = Bridge(peer["host"], peer["token"], cert, key)
        bridge.require_single_pairing = True
        bridge.work_gate = self.work_gate
        bridge.computer_name = w.computer_name()
        bridge.headset_log_sink = lambda lines: self.receive_headset_logs(peer, bridge, lines)
        bridge.stop_receipt = lambda stamp: w.acknowledge_wireless_stop(peer, stamp) if (
            self.peer is peer and self.bridge is bridge and not self.pending and not self.pairing_was_revoked()) else None
        bridge.recording_quality_action = lambda quality: self.recording_quality(peer, bridge, quality)
        bridge.disconnect_action = lambda: self.disconnect_wifi(peer, bridge)
        bridge.revoke_action = lambda acknowledge: self.revoke_from_headset(peer, bridge, acknowledge)
        bridge.revocation_check = lambda: self.peer is peer and self.pairing_was_revoked()
        bridge.start()
        self.bridge = bridge
        return pin

    def receive_headset_logs(self, peer, bridge, lines):
        if not self.pairing_lock.acquire(blocking=False):
            return []
        try:
            if (self.pending or self.peer is not peer or self.bridge is not bridge
                    or self.pairing_was_revoked() or not peer.get("headsetToken")):
                return []
            return w.accept_headset_logs(peer["headsetToken"], lines)[0]
        finally:
            self.pairing_lock.release()

    def revoke_from_headset(self, peer, bridge, acknowledge):
        if not self.pairing_lock.acquire(blocking=False):
            raise ProtocolError(409, "正在核验配对状态，请重试。")
        headset = server = None
        try:
            if self.pending or self.peer is not peer or self.bridge is not bridge:
                raise ProtocolError(409, "本机配对已变化，请重试。")
            if bridge.revoked:
                acknowledge()
                return
            headset = peer.get("headsetToken") or self.verified_legacy_usb or self.heartbeat_headset
            server = self.heartbeat_route[0] if self.heartbeat_headset == headset and self.heartbeat_route else None
            if headset:
                w.revoke_pairing(headset, peer, disconnect=False)
                if not w.pairing_revoked(headset):
                    raise ProtocolError(409, "本机配对已变化，请重试。")
            else:
                w.legacy_revocation_path().touch()
            bridge.revoke()
            acknowledge()
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            raise ProtocolError(503, "无法保存配对撤销结果，请重试。") from exc
        finally:
            self.pairing_lock.release()
            if headset and w.pairing_revoked(headset):
                with w.auto_lock(headset):
                    if w.pairing_revoked(headset):
                        w.disconnect_revoked_wifi(headset, server)

    def pairing_was_revoked(self):
        if not self.peer:
            return False
        bound = self.peer.get("headsetToken")
        return (getattr(self.bridge, "revoked", False) is True or
                (w.pairing_revoked(bound) if bound else w.legacy_revocation_path().exists()))

    def clear_revoked_pairing(self):
        if self.pending or not self.pairing_was_revoked():
            return
        self.heartbeat_route = None
        self.close()
        CONFIG.unlink(missing_ok=True)
        (HOME / "pending-peer.json").unlink(missing_ok=True)
        self.peer = None
        self.verified_legacy_usb = ""
        self.pairing_hint = w.REVOKED_PAIRING
        events.Task("连接与配对", "头显撤销本机配对").finish(
            code="PAIRING_REVOKED", message="头显已撤销本机配对，已停用对应的无线调试。")

    def remember_verified_device(self, token, server, device):
        # Caller holds the device lock and has verified this route. Keep the
        # peer object shared with the bridge, and never revive a removed peer.
        peer = self.peer
        if (not peer or self.pending or peer.get("headsetToken") != token
                or peer.get("deviceIdentity") or self.pairing_was_revoked() or w.paired_peer() != peer):
            return
        try:
            profile = w.device_identity(device, server, token)
            if self.pairing_was_revoked() or self.peer is not peer or w.paired_peer() != peer:
                return
            with tempfile.TemporaryDirectory(dir=HOME) as scratch:
                temp = Path(scratch) / "peer"
                private_file(temp, json.dumps(dict(peer, deviceIdentity=profile)).encode())
                temp.replace(CONFIG)
            peer["deviceIdentity"] = profile
        except (RuntimeError, OSError, ValueError, subprocess.SubprocessError):
            return

    def check_usb_revocation(self, token):
        if (not token or self.pending or not self.peer or self.peer.get("headsetToken", "") not in ("", token)
                or time.monotonic() < self.usb_pairing_check_at):
            return
        self.usb_pairing_check_at = time.monotonic() + HEARTBEAT_INTERVAL
        try:
            connected, _, server, device = w.run("usb-target")
            if connected != token:
                return
            status = w.pairing_status(token, server, device, self.peer)
            if status in (2, 3, 4):
                w.revoke_pairing(token, self.peer, server)
            elif status in (-1, 5):
                self.pairing_hint = w.pairing_problem(status)
            elif status == 1:
                if not self.peer.get("deviceIdentity"):
                    with w.auto_lock(token):
                        self.remember_verified_device(token, server, device)
                if self.pairing_hint in (w.PAIRING_UPDATE_REQUIRED, w.LEGACY_PAIRING_SELECTION):
                    self.pairing_hint = ""
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            pass

    def recording_quality(self, peer, bridge, quality):
        import desk

        def changed():
            return (self.pending or self.peer is not peer or self.bridge is not bridge
                    or self.pairing_was_revoked())

        token = peer.get("headsetToken")
        if changed() or not isinstance(token, str) or not HEX_ID.fullmatch(token):
            raise ProtocolError(403, "请先确认当前头显的配对。")
        try:
            _, kind, adb = desk.bind(token, cancelled=changed)
            if kind != "pico" or adb("shell", "getprop", "ro.product.model", verify=True, timeout=6) not in (
                    "B3110", "PICO Space Pro"):
                raise ProtocolError(422, "仅支持 PICO Space Pro。")
            with desk.recording_lock(token):
                desk.set_recording_resolution(adb, quality)
            return {"quality": quality}
        except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as exc:
            raise ProtocolError(409, "未确认内录画质，请检查头显调试连接。") from exc

    def disconnect_wifi(self, peer, bridge):
        if self.pending or self.peer is not peer or self.bridge is not bridge or self.pairing_was_revoked():
            raise ProtocolError(403, "请先在头显中确认配对。")
        route, headset = self.heartbeat_route, self.heartbeat_headset
        if not route or not w.wireless_heartbeat_secret(peer, headset):
            raise ProtocolError(409, "尚未核验这台电脑的无线连接。")
        server, device, pin, secret = route
        try:
            with w.auto_lock(headset):
                if self.pairing_was_revoked():
                    raise ProtocolError(403, "头显已撤销本机配对。")
                if not w.verify_auto_peer(headset, server, device):
                    raise ProtocolError(409, "无线头显身份已变化。")
                if not w.wireless_heartbeat(server, device, pin, secret, False):
                    raise ProtocolError(403, "头显未确认此电脑的配对身份。")
                automatic = w.auto_state(headset)
                if automatic.get("enrolled"):
                    w.save_auto(headset, enabled=False, enrolled=True, paused=True,
                                tls_endpoint=automatic.get("tlsEndpoint", ""))
                self.heartbeat_route = None
                self.heartbeat_headset = ""
                self.heartbeat_retry_at = 0
                w.via(server, "disconnect", device)
                if any(row[0] == device for row in w.peers(server)):
                    raise ProtocolError(409, "无线连接尚未断开。")
            return {"ok": True}
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            raise ProtocolError(503, "断开无线连接失败，请检查调试连接。") from exc

    def close(self):
        if self.pairing_task:
            self.pairing_task.emit("等待头显同意", "cancelled", "PAIR_CANCELLED",
                                   "已停止等待本次配对。", terminal=True)
            self.pairing_task = None
        self.last_assistant_online = None
        self.stop_wireless_heartbeat()
        if self.bridge:
            self.bridge.stop()
            self.bridge = None

    def stop_wireless_heartbeat(self):
        route = self.heartbeat_route
        self.heartbeat_route = None
        self.heartbeat_headset = ""
        self.heartbeat_retry_at = 0
        if route:
            try:
                w.wireless_heartbeat(*route, online=False)
            except (OSError, subprocess.SubprocessError):
                pass

    def refresh_wireless_heartbeat(self, headset):
        secret = w.wireless_heartbeat_secret(self.peer, headset)
        if self.pending or not secret:
            self.stop_wireless_heartbeat()
            return
        now = time.monotonic()
        if now < self.heartbeat_retry_at:
            return
        self.heartbeat_retry_at = now + HEARTBEAT_INTERVAL
        if not self.pin:
            return
        try:
            current, _, server, device = w.run("target", wifi_target=True)
            if current != headset:
                return
            with w.auto_lock(headset):
                if self.pairing_was_revoked():
                    return
                if w.shell(device, "getprop", "ro.adb.secure", server=server) != "1":
                    return
                self.remember_verified_device(headset, server, device)
                route = (server, device, self.pin, secret)
                if w.wireless_heartbeat(*route, online=True):
                    self.heartbeat_route = route
                    self.heartbeat_headset = headset
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            pass

    def verify_legacy_usb(self, token):
        if not self.peer or not self.pin or not w.wireless_heartbeat_secret(self.peer, token):
            return False
        try:
            current, _, server, device = w.run("usb-target")
            return current == token and w.pairing_status(token, server, device, self.peer) == 1
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            return False

    def pairing_confirmed_via_usb(self, usb_token):
        headset = self.pending["headsetToken"]
        now = time.monotonic()
        if usb_token != headset or now < self.pairing_usb_retry_at:
            return False, ""
        self.pairing_usb_retry_at = now + PAIRING_USB_INTERVAL
        try:
            connected, _, server, device = w.run("usb-target")
            if connected != headset or not w.verify_auto_peer(headset, server, device):
                return False, ""
            pairing_identity(self.pending, device, server, headset)
            secret = self.pending["token"]
            status, revision = w.pairing_receipt(server, device, self.pin, secret, "PAIRING_STATUS")
            if self.pairing_task:
                pair_diagnostic("有线确认回执", status=status, revision=revision, task=self.pairing_task)
            if status == 4 and self.pending.get("replaceExisting"):
                return False, ""
            if status in (4, 5) and revision:
                return False, w.pairing_problem(status)
            return (status == 1 and bool(revision) and w.confirm_pairing(
                server, device, self.pin, secret, host=self.pending["host"])), ""
        except PairingIdentityChanged:
            return False, IDENTITY_CHANGED
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            return False, ""

    def verify_paired_usb(self, usb_token):
        peer = self.peer or {}
        if not usb_token or usb_token != peer.get("headsetToken") or not self.pin:
            return False
        try:
            connected, _, server, device = w.run("usb-target")
            return connected == usb_token and w.pairing_status(usb_token, server, device, peer) == 1
        except (KeyError, OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            return False

    def restore_wireless_permission(self, token):
        self.restore_retryable = False
        if not w.auto_state(token).get("enabled", False):
            return ""
        try:
            connected, model, server, device = w.run("usb-target")
            if (connected != token or w.verify_auto_peer(token, server, device) != model
                    or not w.supports_wireless_control(device, server)):
                return ""
            spatial = w.supports_wireless_setup(device, server, model)
            if w.companion_state(device, server, token, spatial, refresh=True) != "ready":
                return "头显助手来源或版本未能核验，请保持 USB 连接，在电脑端第 2 步重新完成配对准备。"
            permission = "android.permission.WRITE_SECURE_SETTINGS"
            state = w.shell(device, "dumpsys", "package", w.COMPANION_PACKAGE, server=server)
            if permission + ": granted=true" in state:
                return ""
            w.shell(device, "pm", "grant", w.COMPANION_PACKAGE, permission, server=server)
            state = w.shell(device, "dumpsys", "package", w.COMPANION_PACKAGE, server=server)
            if permission + ": granted=true" not in state:
                raise RuntimeError("permission not granted")
            return ""
        except (OSError, subprocess.TimeoutExpired):
            self.restore_retryable = True
            return "头显连接暂时不可用，正在等待重试；请保持 USB 连接。"
        except (RuntimeError, ValueError, subprocess.SubprocessError):
            return "无法恢复头显助手权限，请保持 USB 连接，在电脑端第 2 步重新完成配对准备。"

    def advance_pairing(self, usb_token):
        if not self.pending:
            return
        if time.monotonic() >= self.deadline:
            if self.pairing_task:
                pair_diagnostic("等待确认超时", task=self.pairing_task)
                self.pairing_task.emit("等待头显同意", "failed", "PAIR_CONFIRM_TIMEOUT", "等待本次配对确认超时。",
                                       "保持 USB 连接，在头显内确认后再试。", terminal=True)
            self.close()
            self.pending = None
            (HOME / "pending-peer.json").unlink(missing_ok=True)
            self.pairing_hint = "未收到本次配对确认。请保持 USB 连接，再试一次配对。"
            return
        online = self.bridge.status()["online"]
        if online:
            # A LAN acknowledgement alone cannot tell whether the USB target
            # changed while the confirmation page was open.
            try:
                headset = self.pending["headsetToken"]
                current, _, server, device = w.run("usb-target")
                if current != headset:
                    raise PairingIdentityChanged(IDENTITY_CHANGED)
                pairing_identity(self.pending, device, server, headset)
            except PairingIdentityChanged:
                confirmed, refusal = False, IDENTITY_CHANGED
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                self.pairing_hint = "请保持原头显 USB 连接，等待身份核验。"
                return
            else:
                confirmed, refusal = True, ""
        else:
            confirmed, refusal = self.pairing_confirmed_via_usb(usb_token)
        if refusal:
            if self.pairing_task:
                self.pairing_task.finish("failed", "PAIR_HEADSET_BLOCKED", refusal)
                self.pairing_task = None
            self.close()
            self.pending = None
            (HOME / "pending-peer.json").unlink(missing_ok=True)
            self.pairing_hint = refusal
        if not confirmed:
            return
        if time.monotonic() >= self.deadline:
            return
        self.commit_pairing(self.pending)
        self.pairing_hint = ""
        self.pending = None
        if self.pairing_task:
            pair_diagnostic("局域网确认完成" if online else "有线确认完成", task=self.pairing_task)
            self.pairing_task.emit("等待头显同意", "succeeded", "PAIR_LAN_CONFIRMED" if online else "PAIR_USB_CONFIRMED",
                                   "通过局域网收到头显确认。" if online else "通过已核验的 USB 收到头显确认。")
            self.pairing_task.finish(message="本次配对已确认。")
            self.pairing_task = None

    def commit_pairing(self, peer):
        headset = peer["headsetToken"]
        with tempfile.TemporaryDirectory(dir=HOME) as scratch, w.auto_lock(headset):
            temp = Path(scratch) / "peer"
            private_file(temp, json.dumps(peer).encode())
            temp.replace(CONFIG)
            (HOME / "pending-peer.json").unlink(missing_ok=True)
            w.revoked_path(headset).unlink(missing_ok=True)
            w.legacy_revocation_path().unlink(missing_ok=True)
        self.peer = peer

    def recover_pending(self, headset):
        try:
            path = HOME / "pending-peer.json"
            if not 0 <= time.time() - path.stat().st_mtime < PAIRING_TIMEOUT:
                return {}
            candidate = json.loads(path.read_text("utf-8"))
        except (OSError, ValueError):
            return {}
        return candidate if (w.wireless_heartbeat_secret(candidate, headset)
                             and candidate.get("headsetToken") == headset) else {}

    def prepare_pairing(self, server, device, headset, host, current, replace_existing=False):
        model = w.verify_auto_peer(headset, server, device)
        if not model:
            raise RuntimeError("USB 头显身份或调试授权已变化。")
        saved = current or self.recover_pending(headset)
        profile = pairing_identity(saved, device, server, headset)
        spatial = w.supports_wireless_setup(device, server, model)
        pair_diagnostic("开始准备头显助手")
        w.ensure_companion(device, server, headset, spatial)
        pair_diagnostic("头显助手准备完成")
        _, _, pin = identity()
        secret = saved.get("token") or secrets.token_hex(32)
        status, revision = w.pairing_receipt(server, device, pin, secret, "PAIRING_STATUS")
        pair_diagnostic("配对状态回执", status=status, revision=revision)
        if not revision:
            raise RuntimeError(w.PAIRING_UPDATE_REQUIRED)
        if status == 4 and not replace_existing:
            raise RuntimeError(w.OTHER_COMPUTER_PAIRED)
        if status == 4:
            secret = secrets.token_hex(32)
        if status in (2, 3) and current:
            pair_diagnostic("旧配对失效；重新配对")
            if current.get("headsetToken") != headset:
                raise RuntimeError("无法核验旧配对属于这台头显，请连接原头显解除配对。")
            secret = secrets.token_hex(32)
        elif status == 2 or (status == 3 and saved):
            secret = secrets.token_hex(32)
        if status not in (1, 2, 3, 4):
            raise RuntimeError(w.pairing_problem(status))
        peer = dict(headsetToken=headset, host=host, token=secret, deviceIdentity=profile)
        if status == 4:
            peer["replaceExisting"] = True
        return spatial, pin, peer, revision, status

    def release_headset_pairing(self, bound):
        if self.peer is None:
            return
        for usb in (True, False):
            try:
                connected, _, server, device = (w.run("usb-target") if usb else w.run("target", wifi_target=True))
                if bound and connected != bound:
                    continue
                status = w.pairing_status(connected, server, device, self.peer)
                if status in (2, 3, 4):
                    return connected
                if status == 5:
                    raise RuntimeError(w.LEGACY_PAIRING_SELECTION)
                if status == 1:
                    pin = w.certificate_pin(HOME / "server.pem")
                    result, revision = w.pairing_receipt(server, device, pin, self.peer["token"], "PAIRING_RELEASE")
                    pair_diagnostic("解除配对回执", status=result, revision=revision)
                    if result in (1, 2) and revision:
                        return connected
            except (OSError, ValueError, subprocess.SubprocessError):
                continue
            except RuntimeError as error:
                if str(error) == w.LEGACY_PAIRING_SELECTION:
                    raise
                if bound and w.pairing_revoked(bound):
                    return bound
        raise RuntimeError("暂时无法在头显上解除配对。请连接这台头显的 USB，或直接在头显助手中解除。")

    def handle(self, op, token="", path="", id="", wirelessToken=None, usbToken=None, verifyPairing=False, pairingGeneration="",
               wifiVerificationPending=False, replaceExisting=False):
        if pairingGeneration and pairingGeneration != pairing_generation(self.pending or self.peer):
            raise RuntimeError("配对已变化，请刷新后重试。")
        if op == "pair-cancel":
            if not self.pending:
                raise RuntimeError("配对请求已结束，请刷新设备状态。")
            self.close()
            self.pending = None
            (HOME / "pending-peer.json").unlink(missing_ok=True)
            self.pairing_hint = ""
            return "已取消本次配对请求。"
        if op in ("status", "pair", "unpair", "unpair-local"):
            self.clear_revoked_pairing()
        elif self.pairing_was_revoked():
            raise RuntimeError(w.REVOKED_PAIRING)
        pending_before = self.pending
        if op not in ("pair", "unpair", "unpair-local") and self.pending and self.work_gate.enter():
            try:
                self.advance_pairing(usbToken if op == "status" else None)
            finally:
                self.work_gate.leave()
        if op in ("unpair", "unpair-local"):
            if self.pending:
                raise RuntimeError("请等待头显确认配对后，再解除配对。")
            if not self.peer:
                return "本机配对已解除。"
            bound = self.peer.get("headsetToken") or self.verified_legacy_usb
            if op == "unpair-local" and (not bound or (self.bridge and self.bridge.online())):
                raise RuntimeError("请核对设备并使用「解除配对」。")
            pair_diagnostic("仅解除本机配对" if op == "unpair-local" else "开始解除头显配对")
            confirmed = bound if op == "unpair-local" else self.release_headset_pairing(bound)
            w.revoke_pairing(confirmed, self.peer, disconnect=False)
            if self.bridge:
                self.bridge.revoke()
            self.stop_wireless_heartbeat()
            with events.phase("断开无线调试", "UNPAIR_WIFI", "正在核验并断开对应头显的无线连接。", "请检查无线调试状态后重试。"):
                verified = w.disconnect_paired_wifi(confirmed)
            self.pending = None
            self.close()
            CONFIG.unlink(missing_ok=True)
            (HOME / "pending-peer.json").unlink(missing_ok=True)
            self.peer = None
            self.verified_legacy_usb = ""
            self.pairing_hint = ""
            if op == "unpair-local":
                events.step("本机清理", "recorded", "PAIR_LOCAL_REMOVED", "仅本机已移除，请在头显中解除配对。")
                return "仅本机已移除，请在头显中解除配对。"
            if not verified:
                return "已解除本机配对，无法核验部分无线连接，请检查 Wi-Fi 调试状态。"
            return "已解除本机配对。"
        if op == "pair":
            task = events.Task("连接与配对", "电脑与头显配对")
            task.emit("核验 USB", "running", "PAIR_USB_CHECK", "正在核验 USB 头显身份与授权。")
            try:
                with events.bound(task):
                    pair_diagnostic("替换配对核验开始" if replaceExisting else "配对核验开始")
                    server, device, host = verified_usb(token)
            except Exception:
                task.finish("failed", "PAIR_USB_FAILED", "无法核验配对所需的 USB 与局域网。",
                            "请检查 USB 调试授权，以及两端是否接入同一局域网。")
                raise
            task.emit("核验 USB", "succeeded", "PAIR_USB_VERIFIED", "USB 头显及局域网路由已核验。")
            try:
                if self.pending:
                    raise RuntimeError("正在等待头显确认当前配对。")
                current = self.peer or {}
                if current.get("headsetToken", "") not in ("", token):
                    raise RuntimeError("本机已配对另一台头显，请先解除原配对。")
                with events.bound(task):
                    spatial, pin, peer, revision, status = self.prepare_pairing(
                        server, device, token, host, current, replace_existing=replaceExisting)
            except RuntimeError as error:
                task.finish("failed", "PAIR_PREFLIGHT_FAILED", str(error))
                raise
            if status == 1 and w.confirm_pairing(server, device, pin, peer["token"], host=host):
                try:
                    pairing_identity(peer, device, server, token)
                except RuntimeError as error:
                    task.finish("failed", "PAIR_IDENTITY_CHANGED", str(error))
                    raise
                pair_diagnostic("有线确认完成", task=task)
                if self.peer and current == peer:
                    task.finish(message="已核验这台电脑的头显配对。")
                    return "这台电脑已与头显配对。"
                self.close()
                self.commit_pairing(peer)
                self.pairing_hint = ""
                task.finish(message="已通过 USB 恢复这台电脑的配对。")
                return "已恢复这台电脑的头显配对。"
            self.close()
            self.pending = None
            self.verified_legacy_usb = ""
            self.pairing_hint = ""
            self.pairing_usb_retry_at = 0
            try:
                try:
                    task.emit("启动助手服务", "running", "PAIR_LISTENER_START", "正在启动本机助手服务。")
                    pin = self.start(peer)
                except OSError as error:
                    task.emit("启动助手服务", "failed", "PAIR_LISTENER_FAILED", "本机助手服务无法绑定局域网地址。",
                              "请检查电脑当前网络和端口占用。", terminal=True)
                    raise RuntimeError("电脑无法在当前局域网地址启动头显助手服务，请检查网络或端口占用。") from error
                task.emit("启动助手服务", "succeeded", "PAIR_LISTENER_READY", "本机助手服务已启动。")
                with events.bound(task):
                    if not w.verify_auto_peer(token, server, device):
                        raise RuntimeError("USB 头显身份已变化，已取消配对。")
                    pairing_identity(peer, device, server, token)
                    if not self.peer:
                        with tempfile.TemporaryDirectory(dir=HOME) as scratch:
                            candidate = Path(scratch) / "pending-peer"
                            private_file(candidate, json.dumps(peer).encode())
                            candidate.replace(HOME / "pending-peer.json")
                    launch(server, device, host, pin, peer["token"], spatial, revision, replaceExisting)
                self.pending = peer
                self.pairing_task = task
                self.deadline = time.monotonic() + PAIRING_TIMEOUT
                task.emit("等待头显同意", "running", "PAIR_REQUEST_SENT", "已打开本次配对确认页。")
            except Exception:
                (HOME / "pending-peer.json").unlink(missing_ok=True)
                task.finish("failed", "PAIR_LAUNCH_FAILED", "无法打开头显配对确认页。",
                            "请检查 USB 状态以及头显助手安装情况。")
                self.close()
                raise
            return "请在头显中核对电脑地址并确认配对。"
        listener_unavailable = False
        if self.peer and not self.bridge:
            try:
                self.start(self.peer)
            except OSError:
                if op != "status":
                    raise RuntimeError("无法监听原电脑地址，请检查局域网或通过 USB 重新配对。") from None
                listener_unavailable = True
        if op == "status":
            if wirelessToken is not None and not wifiVerificationPending:
                self.refresh_wireless_heartbeat(wirelessToken)
            if not pending_before:
                self.check_usb_revocation(usbToken)
            self.clear_revoked_pairing()
            if self.bridge and usbToken is not None:
                bound = (self.peer or {}).get("headsetToken")
                if not bound:
                    if usbToken != self.verified_legacy_usb:
                        self.verified_legacy_usb = usbToken if self.verify_legacy_usb(usbToken) else ""
                    bound = self.verified_legacy_usb
                self.bridge.usb_seen = (time.monotonic() if not self.pending and bound and usbToken == bound
                                        else None)
            state = self.bridge.status() if self.bridge else dict(online=False, folder="")
            if self.peer and not self.pending:
                online = bool(state["online"])
                # Only this live, authenticated bridge can resume a saved Wi-Fi preference without USB.
                bound = self.peer.get("headsetToken", "")
                if (online and bound and not usbToken and wirelessToken == "" and time.monotonic() >= self.lan_retry_at
                        and w.auto_state(bound).get("enabled") and self.work_gate.enter()):
                    try:
                        self.lan_retry_at = time.monotonic() + w.AUTO_RETRY_SECONDS
                        w.run("status", authenticated_peer=self.peer)
                        self.clear_revoked_pairing()
                        if not self.peer:
                            state = dict(online=False, folder="")
                            online = False
                    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                        pass
                    finally:
                        self.work_gate.leave()
                if online != self.last_assistant_online:
                    connection = events.Task("连接与配对", "头显助手局域网连接")
                    if online:
                        connection.finish(code="ASSISTANT_LAN_ONLINE", message="已收到头显助手的认证连接。")
                    else:
                        connection.finish("failed", "ASSISTANT_LAN_OFFLINE", "尚未收到头显助手的局域网连接。",
                                          "请检查两端网络及电脑本地网络权限。")
                    self.last_assistant_online = online
            current = self.pending or self.peer
            hint = self.pairing_hint
            if self.pending and not hint:
                hint = "请在头显内确认本次配对。已确认时，请保持 USB 连接以便电脑核验。"
            elif listener_unavailable and not hint:
                hint = "助手服务无法使用原配对地址。若电脑已切换网络，请通过 USB 重新配对。"
            elif self.peer and not state["online"] and not hint:
                hint = ("配对已确认，助手直连尚未建立。请检查两端是否接入同一局域网，以及 Windows 私有网络防火墙是否允许 VR LinkDesk 通信。"
                        if w.windows else "配对已确认，助手直连尚未建立。请检查两端是否接入同一局域网及本地网络权限。")
            if usbToken != self.restore_usb_target:
                self.restore_usb_target = usbToken
                self.restore_usb_checked = ""
                self.restore_retry_at = 0
                self.restore_attempts = 0
            should_restore = bool(usbToken and self.peer and usbToken == self.peer.get("headsetToken")
                                  and self.restore_usb_checked != usbToken and self.restore_attempts < 3
                                  and not self.work_gate.in_handoff()
                                  and w.auto_state(usbToken).get("enabled", False)
                                  and time.monotonic() >= self.restore_retry_at)
            if should_restore:
                self.restore_attempts += 1
                self.restore_retry_at = time.monotonic() + PAIRING_USB_INTERVAL * self.restore_attempts
            usb_verified = bool(not self.pending and self.peer and usbToken and (
                (pending_before is self.peer and not state["online"] and usbToken == self.peer.get("headsetToken"))
                or ((verifyPairing is True or should_restore) and self.verify_paired_usb(usbToken))))
            if should_restore and not usb_verified and self.restore_attempts >= 3:
                self.pairing_hint = hint = "无法核验头显配对，请重新连接 USB 并在电脑端重新配对。"
            if usb_verified and (should_restore or pending_before is self.peer) and self.work_gate.enter():
                try:
                    permission_hint = self.restore_wireless_permission(usbToken)
                    if not self.restore_retryable:
                        self.restore_usb_checked = usbToken
                    if self.restore_retryable and self.restore_attempts >= 3:
                        permission_hint = "头显连接未恢复，请重新连接 USB，在电脑端第 2 步重新完成配对准备。"
                    if permission_hint:
                        self.pairing_hint = hint = permission_hint
                    elif self.pairing_hint.startswith("头显连接暂时不可用"):
                        self.pairing_hint = hint = ""
                finally:
                    self.work_gate.leave()
            wireless_state = {}
            if self.peer and self.pending is None and state["online"]:
                wireless_state = {key: state[key] for key in HEADSET_WIRELESS_FIELDS if key in state}
            if self.peer and not self.pending and not state["online"] and not usb_verified and not self.pairing_hint and not listener_unavailable:
                hint = w.UNVERIFIED_PAIRING
            return dict(paired=bool(self.peer) and self.pending is None, awaitingConfirmation=bool(self.pending),
                        pairedDeviceLabel=paired_device_label(self.peer), pairingGeneration=pairing_generation(current),
                        usbPairingVerified=usb_verified,
                        pairingHint=hint,
                        host=current["host"] if current else "", headsetToken=current.get("headsetToken", "") if current else "",
                        headsetAddress=state.get("headsetAddress") if self.peer and self.pending is None else None,
                        awakeRevision=state.get("awakeRevision", ""), online=not self.pending and bool(state["online"]),
                        folder="" if self.pending else state.get("folder") or "",
                        canDelete=not self.pending and state.get("canDelete") is True, **wireless_state)
        if self.pending or not self.bridge or not self.bridge.status()["online"]:
            raise RuntimeError("助手未连接，请检查头显与电脑是否在同一 Wi-Fi。")
        if op == "list":
            return self.bridge.list()
        if op == "delete":
            return self.bridge.delete(id)
        if not Path(path).is_absolute():
            raise RuntimeError("请选择本机文件。")
        if op == "send":
            return self.bridge.send(path)
        if op == "receive":
            return self.bridge.receive(id, path)
        raise RuntimeError("不支持此操作。")

    def request(self, args):
        op = args.get("op")
        if op == "begin-update-handoff":
            return dict(ok=True, data=self.work_gate.begin())
        if op == "end-update-handoff":
            self.work_gate.end()
            return dict(ok=True, data=True)
        pairing_action = op in ("unpair", "unpair-local")
        guarded = pairing_action or op in ("pair", "pair-cancel", "send", "receive", "delete")
        if guarded and not self.work_gate.enter():
            return dict(ok=False, error="电脑正在准备更新，请稍后重试。")
        try:
            title = {"unpair": "解除头显配对", "unpair-local": "仅移除本机记录",
                     "send": "发送文件到头显", "receive": "接收头显文件",
                     "delete": "删除头显共享文件", "list": "读取头显共享目录"}.get(args.get("op"))
            if title is None:
                if op in ("pair", "status", "pair-cancel"):
                    with self.pairing_lock:
                        return dict(ok=True, data=self.handle(**args))
                return dict(ok=True, data=self.handle(**args))
            category = "连接与配对" if pairing_action else "文件管理"
            if pairing_action:
                with self.pairing_lock:
                    return dict(ok=True, data=events.execute(category, title, self.handle, **args))
            return dict(ok=True, data=events.execute(category, title, self.handle, **args))
        except Exception as exc:
            message = str(exc) if isinstance(exc, RuntimeError) and re.search("[一-龥]", str(exc)) else "直连操作失败，请检查网络、文件及头显授权。"
            reply = dict(ok=False, error=message)
            if isinstance(exc, RuntimeError) and str(exc) == w.OTHER_COMPUTER_PAIRED:
                reply["errorCode"] = "PAIR_OTHER_COMPUTER_BOUND"
            return reply
        finally:
            if guarded:
                self.work_gate.leave()


if __name__ == "__main__":
    session = Session()
    try:
        for line in sys.stdin.buffer:
            print(json.dumps(session.request(json.loads(line)), ensure_ascii=False), flush=True)
    finally:
        session.close()
