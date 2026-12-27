"""Recheck a paired headset's own Wi-Fi addresses before Windows ADB connects."""
import errno
import re
import socket
import subprocess


_ERRORS = {
    "WIFI_TLS_TCP_TIMEOUT": ("连接头显无线调试端口超时。", "请检查两端局域网是否互通，以及防火墙和无线网络的设备隔离设置。"),
    "WIFI_TLS_REFUSED": ("头显拒绝了无线调试端口连接。", "请在头显助手中确认无线调试已开启，再点击连接。"),
    "WIFI_TLS_UNREACHABLE": ("电脑没有到头显无线调试端口的可用网络路径。", "请检查电脑网卡和两端局域网连接。"),
    "WIFI_TLS_TCP_BLOCKED": ("系统阻止了无线调试端口连接。", "请检查电脑的网络访问权限。"),
    "WIFI_TLS_TCP_FAILED": ("电脑无法建立到头显无线调试端口的连接。", "请检查局域网连接与头显无线调试状态。"),
}


def _probe(host, port):
    try:
        with socket.create_connection((host, int(port)), timeout=0.6):
            return None
    except OSError as error:
        code = getattr(error, "winerror", None) or error.errno
        if isinstance(error, TimeoutError) or code in (errno.ETIMEDOUT, 10060):
            return "WIFI_TLS_TCP_TIMEOUT"
        if code in (errno.ECONNREFUSED, 10061):
            return "WIFI_TLS_REFUSED"
        if code in (errno.ENETUNREACH, errno.EHOSTUNREACH, 10051, 10065):
            return "WIFI_TLS_UNREACHABLE"
        if code in (errno.EPERM, errno.EACCES, 10013):
            return "WIFI_TLS_TCP_BLOCKED"
        return "WIFI_TLS_TCP_FAILED"


def _addresses(w, token, device, server):
    try:
        peer = w.paired_peer()
        if (not device or not w.wireless_heartbeat_secret(peer, token)
                or w.pairing_revoked(token) or not w.verify_auto_peer(token, server, device)):
            raise RuntimeError
    except (RuntimeError, OSError, subprocess.SubprocessError) as error:
        raise w.PairedTLSError("WIFI_TLS_IDENTITY_MISMATCH", "无法复核已配对的 USB 头显身份。",
                               "请检查 USB 连接与调试授权。") from error
    try:
        output = w.shell(device, "ip", "-4", "-o", "addr", "show", "wlan0", server=server)
    except (OSError, RuntimeError, subprocess.SubprocessError):
        output = ""
    addresses = []
    for line in output.splitlines():
        match = re.search(r"^\s*\d+:\s+wlan0(?:@\S+)?\s+inet\s+([0-9.]+)/[0-9]+\b", line)
        if not match:
            continue
        host = match[1]
        try:
            w.address(host)
        except (ValueError, RuntimeError):
            continue
        if host not in addresses:
            addresses.append(host)
    if not addresses:
        raise w.PairedTLSError("WIFI_TLS_NO_ADDRESS", "无法确认头显当前的无线局域网地址。",
                               "请保持 USB 连接，确认头显已连接 Wi-Fi 后重试。")
    return addresses[:4]


def resolve(w, token, device, server, endpoint, routes):
    """Use only a live USB address and a known TLS port. A TCP success still requires ADB verification."""
    host, _, port = endpoint.partition(":")
    failure = "WIFI_TLS_TCP_FAILED"
    for attempt in range(2):
        addresses = _addresses(w, token, device, server)
        w._observe("WIFI", f"复核头显无线地址 {len(addresses)} 个；原地址" +
                   ("仍有效" if host in addresses else "已变化"))
        if host in addresses:
            addresses.remove(host)
            addresses.insert(0, host)
        elif not attempt:
            continue
        if attempt:
            w._observe("WIFI", "重新查询头显当前加密端口")
            try:
                port = w.usb_tls_port(device, server, token, expected_host=addresses[0])
            except (OSError, RuntimeError, subprocess.SubprocessError):
                port = ""
            if not port:
                port = w.companion_tls_port(device, server, token)
        if not w.valid_tls_port(port):
            break
        for index, address in enumerate(addresses, start=1):
            failure = _probe(address, port)
            status = _ERRORS[failure][0].rstrip("。") if failure else "端口可达；等待加密身份核验"
            w._observe("WIFI", f"第 {attempt + 1} 轮无线地址 {index}：{status}")
            if not failure:
                return f"{address}:{port}"
    raise w.PairedTLSError(failure, *_ERRORS[failure])
