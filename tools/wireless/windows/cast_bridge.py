"""Video-only PICO receiver. The desktop owns the child and its control pipes."""
import ipaddress
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
from threading import Lock, Thread
from urllib.parse import urlsplit

NETWORKS = tuple(map(ipaddress.ip_network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))


def cast_url(value):
    text = (value or "").strip()
    if not text or any(ch in text for ch in "?#@") or any(ch.isspace() for ch in text):
        return None
    try:
        url = urlsplit(text if "://" in text else "http://" + text)
        host = ipaddress.IPv4Address(url.hostname)
        if (url.scheme in ("http", "https") and url.port in (None, 3342)
                and url.path in ("", "/", "/cast", "/cast/")
                and any(host in network for network in NETWORKS)):
            return f"{url.scheme}://{host}:3342/cast"
    except ValueError:
        pass
    return None


def cast_target(status, direct):
    """Keep an open receiver bound to the currently selected headset."""
    target = status.get("token") or status.get("autoToken")
    if not target and direct.get("paired") and not direct.get("awaitingConfirmation"):
        target = direct.get("headsetToken")
    return target or None


def cast_addresses(status, direct, target=None, *, status_fresh=True, direct_fresh=True):
    """Resolve only recent, verified routes for the selected headset."""
    current = cast_target(status, direct)
    primary = fallback = None
    if (not current or (target and current != target) or status.get("wifiPairingRevoked")
            or status.get("vendor") not in (None, "", "pico")):
        return None, None
    adb_target = status.get("token") or status.get("autoToken")
    usb = bool(status.get("usb") and status.get("live") and
               (not status.get("autoToken") or status["autoToken"] == current))
    wifi = bool(status.get("online") and status.get("enrolled") and status.get("pairingVerified")
                and not status.get("wifiVerificationPending"))
    if (status_fresh and adb_target == current and status.get("vendor") == "pico"
            and (usb or wifi)):
        primary = cast_url((status.get("endpoint") or "").partition(":")[0])
    if (direct_fresh and direct.get("online") and direct.get("paired")
            and not direct.get("awaitingConfirmation") and direct.get("headsetToken") == current):
        fallback = cast_url(direct.get("headsetAddress"))
    return primary or fallback, fallback if primary and primary != fallback else None


class Receiver:
    def __init__(self, address, folder, notify, fallback=None):
        if ((address != "auto" and cast_url(address) != address) or not address
                or (fallback and (address == "auto" or cast_url(fallback) != fallback))):
            raise ValueError("投屏地址无效")
        base = Path(__file__).resolve().parent / "PicoCast"
        profile = Path(os.environ["LOCALAPPDATA"]) / "VR LinkDesk" / "PicoCast"
        profile.mkdir(parents=True, exist_ok=True)
        folder.mkdir(parents=True, exist_ok=True)
        self.ready = False
        self.tasks = {}
        self.exiting = False
        # GUI Electron on Windows can see EOF on inherited stdin at startup.
        self._lock = Lock()
        self._control = None
        self._pending = []
        listener = socket.socket()
        token = secrets.token_hex(32)
        try:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            listener.settimeout(0.25)
            env = {k: v for k, v in os.environ.items() if not k.startswith(("ELECTRON_", "NODE_"))}
            env.update(LINKDESK_CAST_PORT=str(listener.getsockname()[1]), LINKDESK_CAST_TOKEN=token)
            # Electron rejects URL arguments followed by paths without a separator.
            self.process = subprocess.Popen(
                [base / "runtime/electron.exe", base / "component/main.cjs", "--", address, profile, folder,
                 *([fallback] if fallback else [])],
                cwd=base, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW, env=env)
        except OSError:
            listener.close()
            raise
        Thread(target=self._read, args=(listener, token, notify), daemon=True).start()

    def _read(self, listener, token, notify):
        try:
            with listener:
                while self.process.poll() is None:
                    try:
                        client, _ = listener.accept()
                    except TimeoutError:
                        continue
                    with client, client.makefile("rb") as stream:
                        client.settimeout(1)
                        try:
                            if not secrets.compare_digest(stream.readline(66), token.encode() + b"\n"):
                                continue
                        except OSError:
                            continue
                        listener.close()
                        client.settimeout(None)
                        with self._lock:
                            self._control = client
                            for data in self._pending:
                                client.sendall(data)
                            self._pending.clear()
                        for line in stream:
                            notify(self, line.decode("utf-8", "replace").strip())
                        break
        except OSError:
            pass
        finally:
            with self._lock:
                self._control = None
            try:
                self.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.process.terminate()
                self.process.wait()
            notify(self, "exited")

    def command(self, action):
        data = (json.dumps({"command": action}) + "\n").encode()
        with self._lock:
            if self._control is None:
                self._pending.append(data)
            else:
                try:
                    self._control.sendall(data)
                except OSError:
                    pass
