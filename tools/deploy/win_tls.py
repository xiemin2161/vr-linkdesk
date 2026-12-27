"""Isolate a failed paired TLS connection from a competing Windows ADB server."""
import ctypes
import os
from pathlib import Path
import socket
import struct
import subprocess
import time
import uuid


def _owns_listener(pid, port):
    # MIB_TCPTABLE_OWNER_PID contains a count followed by six DWORDs per row.
    # Query the kernel rather than inferring ownership from an open socket.
    query = ctypes.WinDLL("iphlpapi.dll").GetExtendedTcpTable
    size = ctypes.c_uint32()
    table = None
    for _ in range(3):
        status = query(table, ctypes.byref(size), False, socket.AF_INET, 3, 0)
        if status == 122:  # ERROR_INSUFFICIENT_BUFFER, including the initial size query
            table = ctypes.create_string_buffer(size.value)
            continue
        if status or table is None:
            return False
        count = struct.unpack_from("<I", table)[0]
        if count > (len(table) - 4) // 24:
            return False
        for offset in range(4, 4 + count * 24, 24):
            state, address, local, _, _, owner = struct.unpack_from("<6I", table, offset)
            if owner == pid and state == 2 and socket.ntohs(local & 65535) == port:
                return address == 0x0100007F  # 127.0.0.1, never a wildcard listener
        return False
    return False


def _start(w, port):
    executable = Path(w.__file__).resolve().with_name("adb.exe")
    env = dict(os.environ, ADB_MDNS_AUTO_CONNECT="0", ADB_USB="0", ADB_EMU="0")
    for key in ("ADB_SERVER_SOCKET", "ANDROID_ADB_SERVER_ADDRESS", "ANDROID_ADB_SERVER_PORT"):
        env.pop(key, None)
    return subprocess.Popen(
        [str(executable), "-L", f"tcp:{port}", "--one-device",
         "linkdesk-network-only-" + uuid.uuid4().hex, "nodaemon", "server"],
        creationflags=0x08000000, env=env,  # CREATE_NO_WINDOW
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def release_offline(w, server, endpoint):
    """Recheck the exact route before releasing a stalled Windows transport."""
    port = server if server is not None else 5037
    def snapshot():
        rows = w.server_devices(port)
        if any(row[:2] == [endpoint, "unauthorized"] for row in rows or ()):
            raise w.PairedTLSError("WIFI_TLS_UNAUTHORIZED", "头显未确认本机的无线调试授权。",
                                   "请在当前头显检查授权提示，再点击连接。")
        return rows

    rows = snapshot()
    if rows is None or [row[1] for row in rows if row[0] == endpoint] != ["offline"]:
        return
    w.via(server, "disconnect", endpoint)
    for delay in (0, .1, .25, .5):
        if delay:
            time.sleep(delay)
        rows = snapshot()
        if rows is not None and not any(row[0] == endpoint for row in rows):
            w._observe("WIFI", "已释放目标离线连接；切换调试服务")
            return
    w._observe("WIFI", "尚未确认离线连接已释放；重新核验在线连接")


def recover(w, token, endpoint, failed_servers):
    host, _, service = endpoint.partition(":")
    if not w.valid_tls_port(service):
        return None
    try:
        w.address(host)
    except (ValueError, RuntimeError):
        return None
    if not w.tls_service_reachable(host, service):
        w._observe("WIFI", "电脑无法访问头显加密端口；跳过专用服务")
        return None

    try:
        with w.file_lock(w.folder / "network-server.lock"):
            previous = w.recorded_network_server()
            if previous is not None and previous not in failed_servers:
                # A concurrent recovery may have committed while we waited for the lock.
                rows = w.server_devices(previous) or []
                if any(row[:2] == [endpoint, "device"] for row in rows):
                    model = w.verify_auto_peer(token, previous, endpoint)
                    if model:
                        return previous, endpoint, endpoint, model, w.TLS_SERVICE
            w._observe("WIFI", "正在使用客户端内置调试工具建立专用连接")
            server = w.free_network_port()
            process = _start(w, server)
            committed = False
            try:
                for delay in (0, .1, .2, .4, .6, 1):
                    if delay:
                        time.sleep(delay)
                    if process.poll() is not None:
                        break
                    if _owns_listener(process.pid, server) and w.server_devices(server) is not None:
                        model = w.paired_tls_transport(token, server, endpoint, disconnect_mismatch=True)
                        if not model:
                            return None
                        if process.poll() is not None or not _owns_listener(process.pid, server):
                            break
                        try:
                            w.save_network_server(server)
                        except OSError as exc:
                            raise w.PairedTLSError("WIFI_PRIVATE_SAVE_FAILED", "无法保存专用无线调试服务。",
                                                   "请检查应用数据目录权限后重试。") from exc
                        committed = True
                        w._observe("WIFI", "专用调试服务已核验原配对头显")
                        return server, endpoint, endpoint, model, w.TLS_SERVICE
                raise w.PairedTLSError("WIFI_PRIVATE_START_FAILED", "未能核验专用无线调试服务。",
                                       "请检查电脑的调试工具和本地网络权限后重试。")
            finally:
                if not committed:
                    w.stop_private_candidate(process)
    except (OSError, subprocess.SubprocessError) as exc:
        raise w.PairedTLSError("WIFI_PRIVATE_START_FAILED", "无法建立本机专用无线调试服务。",
                               "请检查应用文件和本地网络权限后重试。") from exc
