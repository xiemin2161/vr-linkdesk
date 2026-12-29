"""五步设备流程的后端状态与文案模型。

底层 ADB、配对和 TLS 能力仍由现有模块提供；本模块只决定用户看到的步骤、
按钮是否可用，以及电脑端和头显端各自应当执行的操作。
"""
from __future__ import annotations

FLOW_VERSION = 1

STEP_TITLES = {
    "usb": "USB 连接",
    "pair": "配对并准备",
    "wireless": "头显开启无线调试",
    "connect": "Wi-Fi 连接",
    "auto": "自动重连",
}

DESKTOP_ACTIONS = {
    "prepare",
    "connect",
    "disconnect",
    "auto-on",
    "auto-off",
    "auto-later",
    "off",
    "repair-companion",
    "check-companion",
    "update-companion",
}


def _text(value):
    return value.strip() if isinstance(value, str) else ""


USB_DEBUG_ON = "USB 调试已开启"
USB_DEBUG_OFF = "USB 调试未开启"
USB_DEBUG_PENDING = "USB 调试待授权"
USB_DEBUG_UNKNOWN = "USB 调试状态未知"
USB_DEBUG_CHECKING = "USB 调试检测中"


def _usb_debug_steps(model, vendor=""):
    name = _text(model).lower()
    brand = _text(vendor).lower()
    if "space pro" in name or "b3110" in name:
        return ("打开头显「设置 → 系统 → 关于本机」，\n连续点击「软件版本号」7 次，按提示开启开发者模式；\n"
                "返回「设置 → 系统 → 开发者」，打开「USB 调试」。")
    if "quest" in name or brand == "quest":
        return ("在手机 Meta Horizon 进入「设备 → 头显设置 → 开发者模式」并开启；\n"
                "戴上头显打开「设置 → 开发者」，开启「MTP Notification」；\n"
                "连接 USB，在「允许 USB 调试」弹窗选择「始终允许这台电脑」并点击「允许」。")
    if "pico" in name or brand == "pico":
        return ("打开头显「设置 → 通用 → 关于本机」，\n连续点击「软件版本号」7 次，按提示开启开发者模式；\n"
                "返回「设置 → 开发者」，打开「USB 调试」。")
    return ("打开头显「设置 → 关于本机」，\n连续点击「软件版本号」7 次，按提示开启开发者模式；\n"
            "再到「设置 → 开发者」打开「USB 调试」。")


def _usb_debug_guidance(label, model, vendor=""):
    steps = _usb_debug_steps(model, vendor)
    prompt = "如出现「允许 USB 调试」弹窗，请选择「始终允许这台电脑」并点击「允许」。"
    if label == USB_DEBUG_ON:
        return f"USB 调试已开启，无需重复设置。\n{prompt}"
    if label == USB_DEBUG_PENDING:
        return "请在头显的「允许 USB 调试」弹窗选择「始终允许这台电脑」并点击「允许」，允许这台电脑调试；\n若没有弹窗，请重新插拔数据线。"
    if label == USB_DEBUG_OFF:
        return f"USB 调试未开启。\n{steps}\n开启后重新插拔 USB，并允许这台电脑调试。"
    return f"请用 USB 数据线连接头显。\n若未出现授权提示：\n{steps}\n开启后重新插拔 USB，并允许这台电脑调试。"


def _usb_debug_label(status, usb, usb_hint):
    if not status:
        return USB_DEBUG_CHECKING
    if "尚未授权" in usb_hint:
        return USB_DEBUG_PENDING
    value = status.get("usbDebuggingEnabled")
    if value is True:
        return USB_DEBUG_ON
    if value is False:
        return USB_DEBUG_OFF
    return USB_DEBUG_UNKNOWN


def _paired_state(status, pairing):
    revoked = bool(status.get("wifiPairingRevoked"))
    direct = pairing if isinstance(pairing, dict) else {}
    awaiting = bool(direct.get("awaitingConfirmation"))
    known = _text(status.get("autoToken") or status.get("token"))
    direct_token = _text(direct.get("headsetToken"))
    other = bool(known and direct_token and known != direct_token)
    declared = bool(status.get("pairingVerified"))
    paired = bool(not revoked and not awaiting and not other
                  and (declared or direct.get("paired")))
    return paired, awaiting, other


def _step(number, key, status, *, active, desktop, headset, action="",
          button="", enabled=False, loading=False, detail="", debugging=""):
    return {
        "number": number,
        "id": key,
        "title": STEP_TITLES[key],
        "status": status,
        "label": status,
        "active": bool(active),
        "desktop": desktop,
        "headset": headset,
        "action": action,
        "button": button,
        "enabled": bool(enabled),
        "loading": bool(loading),
        "detail": detail,
        "usbDebuggingStatus": debugging,
    }


def describe(status, pairing=None, operation=""):
    """把底层观测值转换为唯一的一套五步界面状态。"""
    status = status if isinstance(status, dict) else {}
    operation = _text(operation)
    busy = bool(operation)
    usb = bool(status.get("usb"))
    usb_hint = _text(status.get("usbHint"))
    revoked = bool(status.get("wifiPairingRevoked"))
    paired, awaiting, other = _paired_state(status, pairing)
    online = bool(status.get("online") and status.get("token") and not revoked)
    headset_ready = bool(status.get("headsetWirelessReady") or online) and not revoked
    prepared = bool(status.get("wirelessPrepared") or headset_ready
                    or status.get("autoEnabled")) and not revoked
    headset_switch = status.get("headsetWifiEnabled")
    auto_enabled = bool(status.get("autoEnabled"))
    auto_token = _text(status.get("autoToken") or status.get("token"))

    if not status:
        usb_status = "检测中"
    elif usb:
        usb_status = "已连接"
    elif "尚未授权" in usb_hint:
        usb_status = "USB 调试尚未授权"
    elif "多台 USB 头显" in usb_hint:
        usb_status = "待选择头显"
    elif "多台" in usb_hint or "无法确认" in usb_hint:
        usb_status = "无法唯一确认设备"
    elif "离线" in usb_hint:
        usb_status = "头显离线"
    else:
        usb_status = "未连接"
    usb_debug_label = _usb_debug_label(status, usb, usb_hint)
    usb_step = _step(
        1, "usb", usb_status, active=usb,
        desktop="请点击「选择头显」，核对序列号后选择目标设备。" if usb_status == "待选择头显" else
            "已检测到 USB 连接，正在等待头显授权。" if "尚未授权" in usb_hint else
            "USB 调试已连接。" if usb else (
            "请用 USB 数据线连接头显，并在头显中允许这台电脑调试。" if status
            else "正在检测 USB 连接。"),
        headset=_usb_debug_guidance(usb_debug_label, status.get("model", ""), status.get("vendor", "")),
        detail=usb_hint if not usb else "",
        debugging=usb_debug_label,
    )

    if awaiting:
        pair_status = "等待确认"
    elif revoked:
        pair_status = "配对已失效"
    elif other:
        pair_status = "未配对"
    elif paired and prepared:
        pair_status = "已配对"
    elif paired:
        pair_status = "已配对，待准备"
    elif status:
        pair_status = "未配对"
    else:
        pair_status = "检测中"
    pair_action = ""
    pair_button = ""
    pair_enabled = False
    pair_loading = awaiting or operation in ("pair", "prepare")
    if awaiting:
        pair_action = "pair"
        pair_button = "重新配对" if revoked else "配对"
    else:
        if revoked:
            pair_action, pair_button = "pair", "重新配对"
            pair_enabled = bool(usb and not busy)
        elif paired and prepared:
            pair_button = "已配对"
        elif paired:
            pair_action, pair_button = "prepare", "准备无线调试"
            pair_enabled = bool(usb and not busy)
        else:
            pair_action, pair_button = "pair", "配对"
            pair_enabled = bool(usb and not busy)
    if awaiting:
        pair_desktop = "请在头显中确认本次配对，确认后电脑会自动完成准备。"
    elif revoked:
        pair_desktop = "配对已失效；请确认 USB 已连接，点击「重新配对」后再在头显中确认。"
    elif paired and prepared:
        pair_desktop = "已配对，请在第 3 步确认头显无线调试状态。"
    elif paired:
        pair_desktop = "保持 USB 连接，点击「准备无线调试」完成第 2 步。"
    elif usb:
        pair_desktop = "点击「配对」，随后在头显中确认。"
    else:
        pair_desktop = "请先完成第 1 步 USB 连接。"
    pair_headset = (
        "请在头显中核对电脑名称，选择同意配对；如拒绝，本次配对会取消。"
        if awaiting else
        "电脑点击「重新配对」后，请在头显中核对电脑名称并选择同意配对。"
        if revoked else
        "配对已完成，无需再次确认。" if paired and prepared else
        "配对确认后保持头显唤醒并保持 USB 连接，等待电脑完成无线调试准备。"
    )
    pair_step = _step(
        2, "pair", pair_status, active=bool(paired and prepared), action=pair_action,
        button=pair_button, enabled=pair_enabled, loading=pair_loading,
        desktop=pair_desktop, headset=pair_headset,
        detail=status.get("hint", "") if revoked else "",
    )

    if operation == "off":
        wireless_status = "正在关闭"
    elif revoked:
        wireless_status = "配对已失效"
    elif headset_ready:
        wireless_status = "已开启"
    elif not (paired and prepared):
        wireless_status = "等待第 2 步"
    elif headset_switch is True:
        wireless_status = "正在开启"
    elif headset_switch is False:
        wireless_status = "未开启"
    else:
        wireless_status = "状态未知"
    wireless_desktop = (
        "电脑端只查看状态，无需点击操作。"
        if paired and prepared else
        "请先完成第 2 步配对并准备，电脑端没有开启无线调试的按钮。"
    )
    wireless_headset = (
        "保持头显无线调试为「已开启」。"
        if headset_ready else
        "打开 VR LinkDesk 头显助手，在「无线调试」中点击「开启无线调试」，等待状态变为「已开启」。"
    )
    wireless_step = _step(
        3, "wireless", wireless_status, active=headset_ready,
        desktop=wireless_desktop, headset=wireless_headset,
    )

    connected = online and paired
    can_connect = bool(paired and prepared and headset_ready and not revoked)
    connect_loading = operation in ("connect", "disconnect")
    if operation == "disconnect":
        wifi_status = "正在断开"
    elif operation == "connect":
        wifi_status = "正在连接"
    elif connected:
        wifi_status = "已连接"
    elif can_connect:
        wifi_status = "可连接"
    else:
        wifi_status = "未连接"
    wifi_action = "disconnect" if connected else "connect"
    wifi_button = "断开连接" if connected else "连接"
    wifi_enabled = bool(not revoked and not busy and (connected or can_connect))
    if connected:
        wifi_desktop = "已连接；如需释放本机连接，可点击「断开连接」。"
    elif can_connect:
        wifi_desktop = "点击「连接」，电脑会重新获取头显地址并核验连接。"
    elif revoked:
        wifi_desktop = "配对已失效，请先完成第 2 步。"
    elif not paired or not prepared:
        wifi_desktop = "请先完成第 2 步配对并准备。"
    elif not headset_ready:
        wifi_desktop = "请先在头显端完成第 3 步并等待显示「已开启」。"
    else:
        wifi_desktop = "当前条件尚不满足，请按第 2、4 步完成准备。"
    connect_step = _step(
        4, "connect", wifi_status, active=connected, action=wifi_action,
        button=wifi_button, enabled=wifi_enabled, loading=connect_loading,
        desktop=wifi_desktop,
        headset="保持头显无线调试为「已开启」，并让头显和电脑连接同一个 Wi-Fi。",
    )

    auto_loading = operation in ("auto-on", "auto-off")
    if operation == "auto-on":
        auto_status = "正在开启"
    elif operation == "auto-off":
        auto_status = "正在关闭"
    elif auto_enabled and not connected:
        auto_status = "已暂停" if status.get("autoPaused") else "已开启，等待重连"
    elif auto_enabled and status.get("autoPending"):
        auto_status = "已开启，待核验"
    elif auto_enabled:
        auto_status = "已开启"
    else:
        auto_status = "未开启"
    auto_action = "auto-off" if auto_enabled else "auto-on"
    auto_button = "关闭自动重连" if auto_enabled else "开启自动重连"
    auto_enabled_button = bool(
        not busy and not revoked
        and (auto_enabled or (connected and paired and prepared and auto_token))
    )
    if auto_enabled and not connected:
        auto_desktop = ("手动断开后已暂停自动重连，请确认头显无线调试已开启，等第 4 步「连接」可用后点击恢复。" if status.get("autoPaused")
                        else "正在等待头显的无线调试服务，发现后会核验序列号并自动连接。")
    elif auto_enabled:
        auto_desktop = "断线后会自动尝试重新连接；关闭自动重连不会断开当前 Wi-Fi，也不会关闭头显无线调试。"
    elif not connected:
        auto_desktop = "请先完成第 4 步 Wi-Fi 连接，再开启自动重连。"
    elif not paired or not prepared or revoked:
        auto_desktop = "请先完成第 2 步配对并准备。"
    else:
        auto_desktop = "点击「开启自动重连」，电脑会保存断线重试设置。"
    auto_step = _step(
        5, "auto", auto_status, active=auto_enabled, action=auto_action,
        button=auto_button, enabled=auto_enabled_button, loading=auto_loading,
        desktop=auto_desktop,
        headset="头显重启后，请手动打开头显助手。若无线调试未开启，点击「开启无线调试」。",
    )

    steps = [usb_step, pair_step, wireless_step, connect_step, auto_step]
    fingerprint = "|".join((
        "1" if usb else "0",
        pair_status,
        "1" if prepared else "0",
        wireless_status,
        wifi_status,
        auto_status,
        "1" if revoked else "0",
        usb_debug_label,
    ))
    return {
        "version": FLOW_VERSION,
        "fingerprint": fingerprint,
        "complete": all(step["active"] for step in steps),
        "steps": steps,
    }


def friendly_error(error):
    """将历史能力层漏出的旧文案统一为当前流程用语。"""
    message = _text(getattr(error, "message", "") or str(error))
    message = message.replace("立即开启", "开启无线调试")
    message = message.replace("请先连接 Wi-Fi 后再开启无线调试。",
                              "请先将头显连接到 Wi-Fi，再开启无线调试。")
    if "尚未完成授权" in message and "Wi-Fi" in message:
        return "当前 Wi-Fi 尚未完成无线调试授权，请用 USB 连接电脑并完成第 2 步配对准备后重试。"
    if "尚未完成授权" in message and "助手" in message:
        return "头显助手尚未完成授权，请用 USB 连接电脑完成第 2 步配对准备后重试。"
    if "没有无线调试权限" in message:
        return "头显尚未完成无线调试授权，请用 USB 连接电脑完成第 2 步配对准备后重试。"
    return message


def run_action(mode, ip=None, *, wireless_module=None):
    """执行电脑端公开动作，并在边界统一错误文案。"""
    if mode in ("enable", "on"):
        raise RuntimeError("无线调试只能在头显端开启，请在头显助手点击「开启无线调试」。")
    if mode not in DESKTOP_ACTIONS:
        raise ValueError("不支持的设备流程动作。")
    if wireless_module is None:
        import wireless as wireless_module
    try:
        return wireless_module.run_logged(mode, ip)
    except RuntimeError as error:
        normalized = friendly_error(error)
        if isinstance(error, wireless_module.PairedTLSError):
            raise wireless_module.PairedTLSError(error.code, normalized, error.advice) from error
        raise RuntimeError(normalized) from error
