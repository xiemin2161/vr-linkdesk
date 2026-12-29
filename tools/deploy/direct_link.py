"""TLS file exchange with an explicitly paired LinkDesk companion."""

from dataclasses import dataclass
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import socket
import ssl
import stat
import sys
import tempfile
from threading import BoundedSemaphore, Condition, Lock, Thread
from time import monotonic
from typing import BinaryIO

PORT = 43821
POLL_SECONDS = 5
ONLINE_SECONDS = 15
JOB_IDLE_SECONDS = 45
MAX_FILE = 16 * 1024**3
MAX_LIST = 2000
# Covers 2,000 names with 31 parent components and two bytes per escaped character.
MAX_JSON = 32 * 1024**2
BLOCK_SIZE = 256 * 1024
HEX_ID = re.compile(r"[0-9a-f]{64}")
JOB_ROUTE = re.compile(r"/v1/jobs/([0-9a-f]{32})/(file|result)")
LOCAL_NETWORKS = tuple(map(ipaddress.IPv4Network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))


def valid_name(value):
    if not isinstance(value, str) or not value or value in (".", ".."):
        return False
    try:
        width = len(value.encode("utf-8"))
    except UnicodeError:
        return False
    return width <= 255 and not re.search(r"[/\\:\x00-\x1f\x7f]", value)


def valid_size(value):
    return type(value) is int and 0 <= value <= MAX_FILE


class ProtocolError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


@dataclass
class Transfer:
    id: str
    kind: str
    name: str
    size: int
    touched: float
    source: BinaryIO | None = None
    destination: Path | None = None
    file_id: str = ""
    phase: str = "queued"
    error: str | None = None

    directories: tuple = ()
    mkdir: bool = False

    def payload(self):
        reply = dict(id=self.id, kind=self.kind, name=self.name, size=self.size)
        if self.directories or self.mkdir:
            reply.update(directories=list(self.directories), mkdir=self.mkdir)
        if self.file_id:
            reply["fileId"] = self.file_id
        return reply


class LocalServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_port = False

    def __init__(self, bridge, context):
        self.bridge = bridge
        self.context = context
        self.slots = BoundedSemaphore(8)
        self.connections = set()
        self.connections_lock = Lock()
        super().__init__((bridge.host, PORT), Handler)

    def server_bind(self):
        if os.name == "nt":
            self.allow_reuse_address = False
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            request.settimeout(15)
            with self.context.wrap_socket(request, server_side=True, do_handshake_on_connect=False) as secured:
                with self.connections_lock:
                    if self.bridge.server is not self:
                        return
                    self.connections.add(secured)
                try:
                    secured.do_handshake()
                    self.finish_request(secured, client_address)
                    # Let an early rejection reach a client that is still sending a body.
                    secured.shutdown(socket.SHUT_WR)
                    secured.settimeout(.1)
                    secured.recv(64 * 1024)
                finally:
                    with self.connections_lock:
                        self.connections.discard(secured)
        except (OSError, ValueError):
            pass
        finally:
            request.close()
            self.slots.release()

    def close_connections(self):
        with self.connections_lock:
            for connection in self.connections:
                try:
                    connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    def handle_error(self, request, client_address):
        # Request URLs, authorization headers and filenames never go to stdout/stderr.
        pass


class UpdateGate:
    def __init__(self):
        self.lock = Lock()
        self.active = 0
        self.handoff = False

    def enter(self):
        with self.lock:
            if self.handoff:
                return False
            self.active += 1
            return True

    def leave(self):
        with self.lock:
            self.active -= 1

    def begin(self):
        with self.lock:
            if self.active or self.handoff:
                return False
            self.handoff = True
            return True

    def end(self):
        with self.lock:
            self.handoff = False

    def in_handoff(self):
        with self.lock:
            return self.handoff


HEADSET_WIRELESS_FIELDS = ("wirelessAutomatic", "wirelessEnabled", "wirelessReady", "wirelessSupported",
                           "usbDebuggingEnabled", "companionVersion")


class Bridge:
    def __init__(self, host, token, cert_path, key_path):
        candidate = ipaddress.IPv4Address(host)
        if not any(candidate in network for network in LOCAL_NETWORKS):
            raise ValueError("直连服务需要绑定已核验连接的局域网 IPv4。")
        if not isinstance(token, str) or not HEX_ID.fullmatch(token):
            raise ValueError("直连配对凭据无效。")
        self.computer_name = ""
        self.host = str(candidate)
        self.token = ("Bearer " + token).encode("ascii")
        self.cert_path, self.key_path = cert_path, key_path
        self.changed = Condition()
        self.lifecycle = Lock()
        self.disconnect_lock = Lock()
        self.work_gate = UpdateGate()
        self.headset_log_sink = None
        self.disconnect_action = None
        self.recording_quality_action = None
        self.revoke_action = None
        self.revocation_check = None
        self.revoked = False
        self.require_single_pairing = False
        self.usb_seen = None
        self.server = self.thread = self.job = None
        self.files = {}
        self.folder = ""
        self.last_seen = None
        self.headset_wireless = None
        self.cast_source = None
        self.cast_conflict_until = 0
        self.folders = False
        self.can_delete = False

    def start(self):
        with self.lifecycle:
            if self.server:
                return
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            context.load_cert_chain(self.cert_path, self.key_path)
            server = LocalServer(self, context)
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": .15}, daemon=True)
            with self.changed:
                self.server, self.thread = server, thread
            thread.start()

    def stop(self):
        with self.lifecycle, self.disconnect_lock:
            with self.changed:
                server, thread = self.server, self.thread
                self.server = self.thread = None
                self.folder = ""
                self.last_seen = None
                self.headset_wireless = None
                self.cast_source = None
                self.cast_conflict_until = 0
                self.files = {}
                self.folders = self.can_delete = False
                if self.job:
                    self.finish(self.job, "直连服务已停止。")
                self.changed.notify_all()
            if server:
                server.shutdown()
                server.close_connections()
                server.server_close()
                thread.join()

    def recording_quality(self, server, document):
        if set(document) != {"quality"} or document["quality"] not in ("2K", "4K"):
            raise ProtocolError(400, "请选择 2K 或 4K。")
        if not self.work_gate.enter():
            raise ProtocolError(409, "电脑正在准备更新，请稍后重试。")
        try:
            with self.disconnect_lock:
                if self.server is not server or self.is_revoked() or not self.recording_quality_action:
                    raise ProtocolError(403, "请重新确认配对。")
                return self.recording_quality_action(document["quality"])
        finally:
            self.work_gate.leave()

    def disconnect_wifi(self, server):
        if not self.work_gate.enter():
            raise ProtocolError(409, "电脑正在准备更新，请稍后重试。")
        try:
            with self.disconnect_lock:
                if self.server is not server or self.disconnect_action is None:
                    raise ProtocolError(503, "当前直连服务无法断开无线连接。")
                return self.disconnect_action()
        finally:
            self.work_gate.leave()

    def online(self):
        return (not self.is_revoked() and self.server is not None and self.last_seen is not None
                and monotonic() - self.last_seen <= ONLINE_SECONDS)

    def is_revoked(self):
        return self.revoked or (self.revocation_check is not None and self.revocation_check())

    def revoke(self):
        with self.changed:
            self.revoked = True
            if self.job:
                self.finish(self.job, "头显已撤销本机配对。")
            self.changed.notify_all()

    def status(self):
        with self.changed:
            online = self.online()
            state = dict(online=online, folder=self.folder if online else "", canDelete=online and self.can_delete)
            revision = getattr(self, "awake_revision", "")
            if online and revision:
                state["awakeRevision"] = revision
            now = monotonic()
            if online and self.headset_wireless and now - self.headset_wireless[0] <= ONLINE_SECONDS:
                state.update(self.headset_wireless[1])
            if (online and self.cast_source and now - self.cast_source[1] <= ONLINE_SECONDS
                    and now >= self.cast_conflict_until):
                state["headsetAddress"] = self.cast_source[0]
            return state

    def list(self):
        with self.changed:
            return [dict(entry, directories=list(entry["directories"])) if "directories" in entry else entry.copy()
                    for entry in self.files.values()] if self.online() else []

    def send(self, path):
        root = Path(path)
        plan = []

        def collect(source, parents):
            info = source.lstat()
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise RuntimeError("选择中包含链接，请移除链接后重试。")
            if not valid_name(source.name) or source.name.startswith(".linkdesk-part-") or len(parents) > 31:
                raise RuntimeError("文件名无效或目录层级过深。")
            if stat.S_ISDIR(info.st_mode):
                if not self.folders:
                    raise RuntimeError("请先将头显助手更新至 0.55.0 或更高版本，再发送文件夹。")
                children = sorted(source.iterdir())
                if children:
                    for child in children:
                        collect(child, parents + (source.name,))
                    return
            elif not stat.S_ISREG(info.st_mode) or not valid_size(info.st_size):
                raise RuntimeError("请选择不超过 16 GiB 的普通文件。")
            plan.append((source, parents, info))

        completed = 0
        try:
            collect(root, ())
            for source, parents, info in plan:
                mkdir = stat.S_ISDIR(info.st_mode)
                flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
                with os.fdopen(os.open(os.devnull if mkdir else source, flags), "rb") as stream:
                    if not mkdir:
                        actual = os.fstat(stream.fileno())
                        if not os.path.samestat(info, actual) or actual.st_size != info.st_size:
                            raise RuntimeError("文件在传输前发生变化，请重新选择。")
                    self.submit(Transfer(secrets.token_hex(16), "send", source.name,
                                         0 if mkdir else info.st_size, monotonic(), source=stream,
                                         directories=parents, mkdir=mkdir))
                completed += 1
        except (OSError, RuntimeError) as error:
            reason = str(error) if isinstance(error, RuntimeError) else "无法读取所选项目，请检查文件及权限。"
            prefix = f"已发送 {completed}/{len(plan)} 项。" if completed else ""
            raise RuntimeError(prefix + reason) from None
        return "文件夹已发送到头显。" if plan[0][1] or stat.S_ISDIR(plan[0][2].st_mode) else "文件已发送到头显。"

    def receive(self, id, path):
        with self.changed:
            entry = self.files.get(id) if isinstance(id, str) else None
            if not entry:
                raise RuntimeError("头显共享列表中已没有这个文件，请刷新后重试。")
        self.submit(Transfer(secrets.token_hex(16), "receive", entry["name"], entry["size"],
                             monotonic(), destination=Path(path), file_id=id))
        return "头显文件已保存。"

    def delete(self, id):
        with self.changed:
            if not self.online() or not self.can_delete:
                raise RuntimeError("头显未开启文件删除功能，请检查头显助手及共享目录。")
            entry = self.files.get(id) if isinstance(id, str) else None
            if not entry:
                raise RuntimeError("头显共享列表中已没有这个文件，请刷新后重试。")
        self.submit(Transfer(secrets.token_hex(16), "delete", entry["name"], entry["size"],
                             monotonic(), file_id=id))
        return "已删除头显文件。"

    def submit(self, job):
        with self.changed:
            if not self.online():
                raise RuntimeError("头显直连未就绪，请先在头显中开启共享。")
            if self.job:
                raise RuntimeError("已有一个文件正在传输，请稍后再试。")
            self.job = job
            self.changed.notify_all()
            try:
                while job.error is None:
                    remaining = job.touched + JOB_IDLE_SECONDS - monotonic()
                    if remaining <= 0:
                        message = ("头显已完成操作，刷新共享列表超时。" if job.phase == "refreshing"
                                   else "头显响应超时，请检查网络后重试。")
                        self.finish(job, message)
                        break
                    self.changed.wait(remaining)
                if job.error:
                    raise RuntimeError(job.error)
            finally:
                self.job = None
                self.changed.notify_all()

    def publish_manifest(self, folder, files, folders, can_delete):
        self.folder, self.files = folder, files
        self.folders, self.can_delete = folders, can_delete
        self.last_seen = monotonic()

    def poll(self, server, manifest, source=None, *, headset_wireless=None):
        try:
            address = ipaddress.IPv4Address(source)
        except (ValueError, TypeError):
            address = None
        with self.changed:
            if self.is_revoked() or self.server is not server:
                raise ProtocolError(503, "直连服务已停止。")
            if address and any(address in network for network in LOCAL_NETWORKS):
                now = monotonic()
                previous = self.cast_source
                if previous and previous[0] != str(address) and now - previous[1] <= ONLINE_SECONDS:
                    self.cast_conflict_until = now + ONLINE_SECONDS
                self.cast_source = (str(address), now)
            self.publish_manifest(*manifest)
            self.headset_wireless = (self.last_seen, headset_wireless) if headset_wireless else None
            if self.job and self.job.phase == "refreshing":
                self.finish(self.job)
            self.changed.wait_for(lambda: self.is_revoked() or self.server is not server or
                                  (self.job is not None and self.job.phase == "queued"), timeout=POLL_SECONDS)
            if self.is_revoked() or self.server is not server:
                raise ProtocolError(503, "直连服务已停止。")
            # Completing our own long poll is not a heartbeat from the headset.
            if self.job is None or self.job.phase != "queued":
                return None
            if (self.job.directories or self.job.mkdir) and not self.folders:
                self.finish(self.job, "头显助手不支持接收文件夹，请先更新。")
                return None
            if self.job.kind == "delete" and not self.can_delete:
                self.finish(self.job, "头显未开启文件删除功能，请检查头显助手及共享目录。")
                return None
            self.job.phase = "assigned"
            self.job.touched = monotonic()
            return self.job.payload()

    def current(self, server, id, *, kind=None, phase=None):
        job = self.job
        if self.is_revoked() or self.server is not server or job is None or job.id != id or job.error is not None:
            raise ProtocolError(404, "传输任务已失效。")
        if (kind and job.kind != kind) or (phase and job.phase != phase):
            raise ProtocolError(409, "传输任务当前不可执行。")
        return job

    def progress(self, server, job):
        with self.changed:
            self.current(server, job.id, phase="transferring")
            job.touched = self.last_seen = monotonic()

    def finish(self, job, error=""):
        if job.error is None:
            job.error = error
            job.phase = "finished"
            self.changed.notify_all()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    @property
    def bridge(self):
        return self.server.bridge

    def respond(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def length(self, maximum):
        values = self.headers.get_all("Content-Length", [])
        if (self.headers.get("Transfer-Encoding") or len(values) != 1
                or not re.fullmatch(r"[0-9]{1,12}", values[0])):
            raise ProtocolError(400, "请求必须提供有效的 Content-Length。")
        length = int(values[0])
        if length > maximum:
            raise ProtocolError(413, "请求超过允许的大小。")
        return length

    def read_json(self, maximum=MAX_JSON):
        try:
            document = json.loads(self.rfile.read(self.length(maximum)).decode("utf-8"))
        except (ValueError, RecursionError):
            raise ProtocolError(400, "无效的 JSON 请求。") from None
        if not isinstance(document, dict):
            raise ProtocolError(400, "无效的 JSON 请求。")
        return document

    @staticmethod
    def manifest(document):
        if not isinstance(document, dict):
            raise ProtocolError(400, "共享文件列表无效。")
        folder, entries = document.get("folder"), document.get("files")
        if not valid_name(folder) or not isinstance(entries, list) or len(entries) > MAX_LIST:
            raise ProtocolError(400, "共享文件列表无效。")
        files = {}
        for entry in entries:
            if not isinstance(entry, dict):
                raise ProtocolError(400, "共享文件列表无效。")
            id, name, size = entry.get("id"), entry.get("name"), entry.get("size")
            if (not isinstance(id, str) or not HEX_ID.fullmatch(id) or id in files
                    or not valid_name(name) or not valid_size(size)):
                raise ProtocolError(400, "共享文件列表无效。")
            files[id] = dict(id=id, name=name, size=size)
            if "modified" in entry:
                modified = entry["modified"]
                if type(modified) is not int or not 0 <= modified <= 2**63 - 1:
                    raise ProtocolError(400, "共享文件修改时间无效。")
                files[id]["modified"] = modified
            if "directories" in entry:
                directories = entry["directories"]
                if (not isinstance(directories, list) or len(directories) > 31
                        or not all(valid_name(name) for name in directories)):
                    raise ProtocolError(400, "共享文件目录无效。")
                files[id]["directories"] = directories
        return folder, files, document.get("folders") is True, document.get("canDelete") is True

    def poll(self):
        document = self.read_json()
        manifest = self.manifest(document)
        revision = document.get("awakeRevision")
        if isinstance(revision, str) and len(revision) <= 36:
            self.bridge.awake_revision = revision
        wireless_state = {key: document[key] for key in HEADSET_WIRELESS_FIELDS
                          if key != "companionVersion"
                          and type(document.get(key)) is bool}
        version = document.get("companionVersion")
        if isinstance(version, str) and re.fullmatch(r"[0-9]{1,3}(?:\.[0-9]{1,3}){2}", version):
            wireless_state["companionVersion"] = version
        acknowledgements = {}
        stamp = document.get("wirelessStopNonce")
        if (isinstance(stamp, str) and wireless_state.get("wirelessAutomatic") is False
                and wireless_state.get("wirelessEnabled") is False
                and getattr(self.bridge, "stop_receipt", None)):
            self.bridge.stop_receipt(stamp)
        job = self.bridge.poll(self.server, manifest, self.client_address[0],
                               headset_wireless=wireless_state)
        logs = document.get("headsetLogs")
        if (self.bridge.headset_log_sink and isinstance(logs, list) and 0 < len(logs) <= 32
                and self.bridge.server is self.server and not self.bridge.is_revoked()):
            try:
                acknowledgements["headsetLogAck"] = self.bridge.headset_log_sink(logs)
            except Exception:
                # A busy inbox must not break the heartbeat or lose queued events.
                acknowledgements["headsetLogAck"] = []
        self.respond(200, {"job": job,
                           **acknowledgements,
                           "usbConnected": (self.bridge.usb_seen is not None and monotonic() - self.bridge.usb_seen <= 15),
                           "computerName": self.bridge.computer_name,
                           "computerSystem": {"darwin": "macOS", "win32": "Windows"}.get(sys.platform, "")})

    def disconnect_wifi(self):
        if self.read_json(256):
            raise ProtocolError(400, "请求必须为空对象。")
        self.respond(200, self.bridge.disconnect_wifi(self.server))

    def revoke_pairing(self):
        if self.read_json(256):
            raise ProtocolError(400, "请求必须为空对象。")
        bridge = self.bridge
        if bridge.server is not self.server or bridge.revoke_action is None:
            raise ProtocolError(503, "当前直连服务无法撤销配对。")
        bridge.revoke_action(lambda: self.respond(200, {"ok": True}))

    def download(self, id):
        bridge = self.bridge
        with bridge.changed:
            job = bridge.current(self.server, id, kind="send", phase="assigned")
            stream = os.fdopen(os.dup(job.source.fileno()), "rb")
            job.phase = "transferring"
        try:
            with stream:
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(job.size))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                remaining = job.size
                while remaining:
                    bridge.progress(self.server, job)
                    block = stream.read(min(remaining, BLOCK_SIZE))
                    if not block:
                        raise OSError("本地文件传输期间缩短。")
                    self.wfile.write(block)
                    remaining -= len(block)
            with bridge.changed:
                bridge.current(self.server, id, phase="transferring")
                job.phase = "downloaded"
                job.touched = bridge.last_seen = monotonic()
                bridge.changed.notify_all()
        except (OSError, ProtocolError):
            with bridge.changed:
                bridge.finish(job, "发送中断，请重新发送。")

    def upload(self, id):
        bridge = self.bridge
        length = self.length(MAX_FILE)
        with bridge.changed:
            job = bridge.current(self.server, id, kind="receive", phase="assigned")
            if length != job.size:
                raise ProtocolError(400, "上传长度与共享文件列表不一致。")
            job.phase = "transferring"
        temporary = None
        try:
            with tempfile.NamedTemporaryFile("wb", prefix=".linkdesk-", suffix=".part",
                                             dir=job.destination.parent, delete=False) as stream:
                temporary = Path(stream.name)
                remaining = length
                while remaining:
                    bridge.progress(self.server, job)
                    block = self.rfile.read1(min(remaining, BLOCK_SIZE))
                    if not block:
                        raise OSError("连接中断。")
                    stream.write(block)
                    remaining -= len(block)
            with bridge.changed:
                bridge.current(self.server, id, phase="transferring")
                if os.name == "nt":
                    os.rename(temporary, job.destination)
                else:
                    os.link(temporary, job.destination)
                bridge.last_seen = monotonic()
                bridge.finish(job)
        except FileExistsError:
            message = "电脑保存位置已有同名文件，请选择其他文件名。"
            with bridge.changed:
                bridge.finish(job, message)
            raise ProtocolError(409, message) from None
        except (OSError, ProtocolError):
            with bridge.changed:
                bridge.finish(job, "接收中断，请检查网络和电脑保存位置。")
            raise ProtocolError(409, "未能保存收到的文件。") from None
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass
        self.respond(200, {"ok": True})

    def result(self, id):
        document = self.read_json()
        ok = document.get("ok")
        if type(ok) is not bool:
            raise ProtocolError(400, "无效的传输结果。")
        manifest = self.manifest(document["manifest"]) if ok and "manifest" in document else None
        bridge = self.bridge
        with bridge.changed:
            job = bridge.current(self.server, id)
            if job.phase not in ("assigned", "transferring", "downloaded"):
                raise ProtocolError(409, "任务还未交给头显。")
            if ok and job.kind == "send" and job.phase == "transferring":
                bridge.changed.wait_for(lambda: job.phase != "transferring", timeout=2)
            if ok:
                if job.kind == "delete":
                    bridge.current(self.server, id, phase="assigned")
                else:
                    bridge.current(self.server, id, kind="send", phase="downloaded")
                if manifest is None:
                    bridge.files = {}
                    job.phase = "refreshing"
                    job.touched = bridge.last_seen = monotonic()
                else:
                    bridge.publish_manifest(*manifest)
                    bridge.finish(job)
            else:
                bridge.last_seen = monotonic()
                message = document.get("error")
                if not isinstance(message, str) or not valid_name(message):
                    message = "头显未能完成文件传输。"
                bridge.finish(job, message)
        self.respond(200, {"ok": True})

    def dispatch(self):
        values = self.headers.get_all("Authorization", [])
        if len(values) != 1 or not hmac.compare_digest(values[0].encode("latin-1"), self.bridge.token):
            self.respond(401, {"error": "需要有效的配对凭据。"})
            return
        try:
            if self.command == "POST" and self.path == "/v1/revoke-pairing":
                self.revoke_pairing()
                return
            if self.bridge.require_single_pairing and self.headers.get_all("X-LinkDesk-Pairing", []) != ["single"]:
                raise ProtocolError(403, "请通过 USB 升级头显助手。")
            if self.bridge.is_revoked():
                raise ProtocolError(401, "头显已撤销本机配对。")
            if self.command == "POST" and self.path == "/v1/poll":
                self.poll()
                return
            if self.command == "POST" and self.path == "/v1/recording-quality":
                self.respond(200, self.bridge.recording_quality(self.server, self.read_json(128)))
                return
            if self.command == "POST" and self.path == "/v1/disconnect-wifi":
                self.disconnect_wifi()
                return
            match = JOB_ROUTE.fullmatch(self.path)
            if match:
                id, target = match.groups()
                methods = {("GET", "file"): self.download, ("PUT", "file"): self.upload,
                           ("POST", "result"): self.result}
                action = methods.get((self.command, target))
                if action:
                    action(id)
                    return
            raise ProtocolError(404, "直连请求不存在。")
        except ProtocolError as error:
            self.respond(error.status, {"error": str(error)})

    do_GET = do_POST = do_PUT = dispatch
