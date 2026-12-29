"""Windows“我的设备”五步流程的唯一状态与动作判定模型。"""

import re

FLOW_VERSION = 1

STEP_TITLES = {
    "usb": "USB 连接",
    "pair": "配对并准备",
    "wireless": "头显开启无线调试",
    "connect": "Wi-Fi 连接",
    "auto": "自动重连",
}

ACTIONABLE = {"pair", "prepare", "connect", "disconnect", "auto-on", "auto-off"}

IDENTITY_FIELDS = (("manufacturer", "厂商"), ("brand", "品牌"), ("model", "型号"), ("serial", "序列号"),
                   ("systemVersion", "系统版本"))


def companion_version(state, direct):
    """Only show a version reported by the current paired headset."""
    if state.get("wifiPairingRevoked") or direct.get("awaitingConfirmation") or direct.get("paired") is False:
        return ""
    peer = _text(direct.get("headsetToken"))
    target = _text(state.get("token")) if state.get("usb") or state.get("online") else ""
    usb_target = _text(state.get("autoToken")) if state.get("usb") else ""
    if len({token for token in (peer, target, usb_target) if token}) > 1:
        return ""

    def version(source):
        value = _text(source.get("companionVersion"))
        return value if re.fullmatch(r"[0-9]{1,3}(?:\.[0-9]{1,3}){2}", value) else ""

    if peer and direct.get("paired") and direct.get("online"):
        reported = version(direct)
        if reported:
            return reported
    if not (state.get("pairingVerified") or (direct.get("paired") and peer)):
        return ""
    if usb_target or (target and state.get("online") and state.get("enrolled") and
                      state.get("pairingVerified") and not state.get("wifiVerificationPending")):
        return version(state)
    return ""


def companion_target(state, direct):
    """The connected ADB target, with no conflicting or revoked pairing."""
    if state.get("wifiPairingRevoked") or direct.get("awaitingConfirmation"):
        return ""
    token = _text(state.get("token"))
    if state.get("usb"):
        target = _text(state.get("autoToken")) or token
        if token and target != token:
            return ""
    elif (state.get("online") and state.get("enrolled") and state.get("pairingVerified")
          and not state.get("wifiVerificationPending")):
        target = token
    else:
        return ""
    peer = _text(direct.get("headsetToken"))
    if peer and peer != target:
        return ""
    return target


def companion_connected(state, direct):
    target = companion_target(state, direct)
    if not target:
        return False
    matched = bool(direct.get("paired") and direct.get("headsetToken") == target)
    return bool(state.get("companionRunning") is True or (matched and direct.get("online")) or
                (matched and state.get("usb") and direct.get("usbPairingVerified") is True
                 and state.get("companionRunning") is not False))


def identity_values(identity):
    identity = identity if isinstance(identity, dict) else {}
    return {key: " ".join(_text(identity.get(key)).split()) or "未知" for key, _ in IDENTITY_FIELDS}


def usb_choices(state):
    choices = state.get("usbChoices")
    if not isinstance(choices, list):
        return {}
    return {item["token"]: identity_values(item) for item in choices
            if isinstance(item, dict) and isinstance(item.get("token"), str) and item["token"]}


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


def _usb_debug_label(state, usb, usb_hint, direct):
    if not state and not direct:
        return USB_DEBUG_CHECKING
    if "尚未授权" in usb_hint:
        return USB_DEBUG_PENDING
    value = state.get("usbDebuggingEnabled")
    if value is None and direct.get("usbDebuggingEnabled") is not None:
        value = direct.get("usbDebuggingEnabled")
    if value is True:
        return USB_DEBUG_ON
    if value is False:
        return USB_DEBUG_OFF
    return USB_DEBUG_UNKNOWN


def _step(number, key, label, desktop, headset, *, active=False, action="",
          button="", enabled=False, loading=False, detail="", debugging=""):
    return {
        "number": number,
        "id": key,
        "title": STEP_TITLES[key],
        "label": label,
        "status": label,
        "desktop": desktop,
        "headset": headset,
        "hint": f"电脑端：{desktop}\n头显端：{headset}",
        "active": bool(active),
        "action": action,
        "button": button,
        "enabled": bool(enabled),
        "loading": bool(loading),
        "detail": detail,
        "usbDebuggingStatus": debugging,
    }


def brief(step, needs_usb):
    key, label = step["id"], step["label"]
    desktop = headset = ""
    if key == "usb":
        if label in ("身份冲突", "无法核验", "不支持", "无法唯一确认设备"):
            desktop, headset = "点击「重新检测」。", "检查调试授权。"
        elif label == "待选择头显":
            desktop = "点击「选择头显」。"
        elif label == "USB 调试尚未授权":
            headset = "点击「允许」。"
        elif step["usbDebuggingStatus"] == USB_DEBUG_OFF:
            headset = "开启 USB 调试。"
        elif needs_usb and not step["active"] and label != "检测中":
            desktop = "连接 USB 数据线。"
    elif key == "pair":
        if step["enabled"] and step["action"] != "unpair":
            desktop = f'点击「{step["button"]}」。'
        if step["action"] == "pair" and (step["enabled"] or label == "等待确认"):
            headset = "确认电脑并同意配对。"
    elif key == "wireless":
        if label == "未开启":
            headset = "点击「开启无线调试」。"
        elif label == "状态未知":
            headset = "打开头显助手，确认无线调试已开启。"
    elif step["enabled"] and not step["active"]:
        desktop = f'点击「{step["button"]}」。'
    return "\n".join(role + "：" + text for role, text in (("电脑端", desktop), ("头显端", headset)) if text)


def describe(status=None, direct=None, *, needs_repair=False, operation=""):
    """把后端状态与头显直接会话组合为五步视图。

    operation 仅描述当前电脑端在途动作；它会让对应按钮保持原文案但禁用，
    并立即切换状态标签，避免用户重复点击。
    """
    state = status if isinstance(status, dict) else {}
    direct = direct if isinstance(direct, dict) else {}
    operation = _text(operation)
    busy = bool(operation)
    revoked = bool(state.get("wifiPairingRevoked"))
    usb = bool(state.get("usb") and (state.get("token") or state.get("autoToken")))
    known = _text(state.get("autoToken") or state.get("token"))
    direct_token = _text(direct.get("headsetToken"))
    other = bool(known and direct_token and known != direct_token)
    bound_elsewhere = bool(other and direct.get("paired"))
    awaiting = bool(direct.get("awaitingConfirmation") and not other)
    declared_pairing = bool(state.get("pairingVerified"))
    if "paired" in direct:
        declared_pairing = bool(declared_pairing and direct.get("paired"))
    has_pairing = bool(
        not other and not revoked and not awaiting
        and (direct.get("paired") or declared_pairing)
    )
    repair_needed = bool(needs_repair and has_pairing and not revoked)
    verified = bool(
        has_pairing and not repair_needed and (
            declared_pairing
            or direct.get("online")
            or (usb and direct.get("usbPairingVerified"))
            or state.get("online")
        )
    )
    paired = has_pairing and not repair_needed
    prepared = bool(paired and not revoked and (
        state.get("wirelessPrepared")
        or state.get("headsetWirelessReady")
        or state.get("autoEnabled")
        or (direct.get("online") and direct.get("wirelessEnabled"))
    ))
    direct_ready = bool(direct.get("online") and direct.get("wirelessReady") is True)
    legacy_direct_ready = bool(
        paired
        and direct.get("wirelessReady") is None
        and direct.get("online")
        and direct.get("wirelessEnabled") is True
    )
    headset_ready = bool(not revoked and (
        state.get("headsetWirelessReady") is True
        or bool(state.get("online") and state.get("enrolled"))
        or (paired and direct_ready)
        or legacy_direct_ready
    ))
    wifi_connected = bool(state.get("online") and state.get("token") and not revoked and not other and not awaiting)
    if wifi_connected:
        paired = True
        prepared = True
        headset_ready = True
    can_connect = bool(
        verified and paired and prepared and headset_ready and not revoked
        and ((state.get("usb") and state.get("live"))
             or (state.get("enrolled") and state.get("endpoint")))
    )
    auto_enabled = bool(state.get("autoEnabled") and not other and not revoked)
    target = _text(state.get("autoToken") or state.get("token"))
    auto_ready = bool(state.get("autoAvailable", True)) if state else False
    pair_ready = bool(usb and auto_ready)

    usb_hint = _text(state.get("usbHint"))
    choosing = not usb and len(usb_choices(state)) > 1
    issues = {"USB_UNSUPPORTED_DEVICE": "不支持", "USB_SELECTION_UNCERTAIN": "身份冲突",
              "USB_QUERY_FAILED": "无法核验"}
    issue = next((issues[item["code"]] for item in state.get("connectionLog") or []
                  if isinstance(item, dict) and item.get("code") in issues), "")
    if not state:
        usb_label = "检测中"
    elif usb:
        usb_label = "已连接"
    elif choosing:
        usb_label = "待选择头显"
    elif "尚未授权" in usb_hint:
        usb_label = "USB 调试尚未授权"
    elif issue:
        usb_label = issue
    elif "多台" in usb_hint or "无法确认" in usb_hint:
        usb_label = "无法唯一确认设备"
    elif "离线" in usb_hint:
        usb_label = "头显离线"
    else:
        usb_label = "未连接"
    usb_debug_label = _usb_debug_label(
        state, usb, usb_hint,
        direct if not other else {},
    )
    if usb:
        usb_desktop = "USB 调试已连接，无需再次插拔或点击。"
    elif choosing:
        usb_desktop = "点击「选择头显」，核对型号和序列号后选择目标设备。"
    elif "尚未授权" in usb_hint:
        usb_desktop = "已检测到 USB 连接，正在等待头显授权。"
    elif wifi_connected:
        usb_desktop = "当前已通过 Wi-Fi 连接；重新配对或准备时请插 USB。"
    elif state:
        usb_desktop = "用 USB 数据线连接头显。"
    else:
        usb_desktop = "正在检测 USB 连接。"
    usb_step = _step(
        1, "usb", usb_label, usb_desktop,
        "核对目标头显的序列号，无需重新插拔 USB。" if choosing else
        _usb_debug_guidance(usb_debug_label, state.get("model", ""), state.get("vendor", "")),
        active=usb, detail=usb_hint if not usb else "", debugging=usb_debug_label,
    )

    pair_loading = awaiting or operation in ("pair", "prepare", "pair-cancel", "unpair", "unpair-local")
    if not state and not direct:
        pair_label = "检测中"
    elif other:
        pair_label = "未配对"
    elif awaiting:
        pair_label = "等待确认"
    elif revoked:
        pair_label = "配对已失效"
    elif repair_needed:
        pair_label = "需要配对"
    elif operation in ("unpair", "unpair-local"):
        pair_label = "解除中"
    elif operation == "pair":
        pair_label = "正在配对"
    elif operation == "prepare":
        pair_label = "正在准备"
    elif paired and prepared:
        pair_label = "已配对"
    elif has_pairing:
        pair_label = "已配对，待准备"
    else:
        pair_label = "未配对"

    pair_action = ""
    pair_button = "配对"
    pair_enabled = False
    if awaiting:
        pair_action = "pair"
        pair_button = "重新配对" if revoked else "配对"
    else:
        if revoked:
            pair_action, pair_button = "pair", "重新配对"
            pair_enabled = pair_ready
        elif other:
            pair_action, pair_button = "pair", "重新配对"
            pair_enabled = pair_ready
        elif repair_needed:
            pair_action, pair_button = "pair", "重新配对"
            pair_enabled = pair_ready
        elif operation == "prepare" and has_pairing:
            pair_action, pair_button = "prepare", "准备无线调试"
        elif paired and prepared:
            pair_action, pair_button = "unpair", "解除配对"
            pair_enabled = bool(direct.get("paired"))
        elif has_pairing:
            pair_action, pair_button = "prepare", "准备无线调试"
            pair_enabled = pair_ready
        else:
            pair_action, pair_button = "pair", "配对"
            pair_enabled = pair_ready
    pair_enabled = bool(pair_enabled and not busy and not bound_elsewhere)
    if bound_elsewhere:
        pair_button = "配对"

    if awaiting:
        pair_desktop = "正在配对，请在头显中确认；完成后会自动准备。"
    elif bound_elsewhere:
        pair_desktop = "请先选择原头显并解除配对，再选择当前头显配对。"
    elif other:
        pair_desktop = "当前 USB 头显与已配对头显不同，请重新配对。"
    elif revoked:
        pair_desktop = "配对已失效；请确认 USB 已连接，点击「重新配对」后再在头显中确认。"
    elif repair_needed:
        pair_desktop = "保持 USB 连接，点击「重新配对」后再准备。"
    elif operation == "unpair":
        pair_desktop = "正在解除本机与头显的配对，请稍候。"
    elif operation == "pair":
        pair_desktop = "正在配对，请在头显中确认；完成后会自动准备。"
    elif operation == "prepare":
        pair_desktop = "正在准备助手权限与当前 Wi-Fi 授权，请保持 USB。"
    elif paired and prepared:
        pair_desktop = "已配对，请在第 3 步确认头显无线调试状态。"
    elif has_pairing:
        pair_desktop = "保持 USB 连接，点击「准备无线调试」。"
    elif usb and not auto_ready:
        pair_desktop = "USB 已连接，但尚未获取头显 Wi-Fi 地址；请确认头显已连接 Wi-Fi 后再配对。"
    elif usb:
        pair_desktop = "点击「配对」，随后在头显中确认。"
    else:
        pair_desktop = "请先完成第 1 步 USB 连接。"
    if awaiting:
        pair_headset = "核对电脑名称并选择同意配对；拒绝会取消本次配对。"
    elif bound_elsewhere:
        pair_headset = "当前头显无需操作，等待电脑解除原配对。"
    elif revoked:
        pair_headset = "电脑点击「重新配对」后，请在头显中核对电脑名称并选择同意配对。"
    elif paired and prepared:
        pair_headset = "保持头显唤醒和 USB 连接，当前无需再确认。"
    elif paired:
        pair_headset = "配对确认后保持头显唤醒和 USB 连接，等待电脑完成无线调试准备。"
    elif usb and not auto_ready:
        pair_headset = "请先让头显连接到可用的 Wi-Fi，电脑会通过 USB 继续第 2 步。"
    else:
        pair_headset = "电脑点击配对后，核对电脑名称并选择同意配对。"
    pair_step = _step(
        2, "pair", pair_label, pair_desktop, pair_headset,
        active=bool(paired and prepared and operation != "prepare"), action=pair_action, button=pair_button,
        enabled=pair_enabled, loading=pair_loading,
        detail=state.get("hint", "") if revoked else "",
    )

    if operation == "off":
        wireless_label = "正在关闭"
    elif revoked:
        wireless_label = "配对已失效"
    elif headset_ready:
        wireless_label = "已开启"
    elif not paired or not prepared:
        wireless_label = "等待第 2 步"
    elif state.get("headsetWifiEnabled") is True:
        wireless_label = "正在开启"
    elif state.get("headsetWifiEnabled") is False or (direct.get("online") and direct.get("wirelessEnabled") is False):
        wireless_label = "未开启"
    else:
        wireless_label = "状态未知"
    if paired and prepared:
        wireless_desktop = "电脑端只查看状态，没有开启无线调试按钮。"
    else:
        wireless_desktop = "请先完成第 2 步；电脑端没有开启无线调试按钮，第 3 步由头显端操作。"
    if revoked:
        wireless_headset = "配对已失效，请先在电脑端完成第 2 步重新配对。"
    elif operation == "off":
        wireless_desktop = "正在关闭头显无线调试，请稍候。"
        wireless_headset = "等待头显确认关闭；完成后本项会显示「未开启」。"
    elif headset_ready:
        wireless_headset = "保持头显无线调试为「已开启」。"
    elif not paired or not prepared:
        wireless_headset = "请先完成第 2 步配对并准备；完成后再点击「开启无线调试」。"
    elif state.get("headsetWifiEnabled") is True:
        wireless_headset = "等待头显助手显示「已开启」后继续第 4 步。"
    elif wireless_label == "状态未知":
        wireless_headset = "请打开头显助手核验当前状态。"
    else:
        wireless_headset = "在头显助手点击「开启无线调试」，等待显示「已开启」。"
    wireless_step = _step(
        3, "wireless", wireless_label, wireless_desktop, wireless_headset,
        active=headset_ready,
    )

    connect_loading = operation in ("connect", "disconnect")
    if operation == "connect":
        wifi_label = "正在连接"
    elif operation == "disconnect":
        wifi_label = "正在断开"
    elif wifi_connected:
        wifi_label = "已连接"
    elif state.get("wifiVerificationPending"):
        wifi_label = "验证中"
        can_connect = False
    elif can_connect:
        wifi_label = "可连接"
    else:
        wifi_label = "未连接"
    if operation == "connect":
        wifi_action, wifi_button, wifi_enabled = "connect", "连接", False
        wifi_desktop = "正在连接头显 Wi-Fi，请保持 USB 连接并稍候。"
    elif operation == "disconnect":
        wifi_action, wifi_button, wifi_enabled = "disconnect", "断开连接", False
        wifi_desktop = "正在断开本机 Wi-Fi 连接，不会关闭头显无线调试。"
    elif wifi_connected:
        wifi_action, wifi_button = "disconnect", "断开连接"
        wifi_enabled = not busy
        wifi_desktop = "已连接；需要释放本机连接时点击「断开连接」。"
    elif can_connect:
        wifi_action, wifi_button = "connect", "连接"
        wifi_enabled = not busy
        wifi_desktop = "点击「连接」，电脑会重新获取地址并核验连接。"
    else:
        wifi_action, wifi_button, wifi_enabled = "", "连接", False
        if revoked:
            wifi_desktop = "配对已失效，请先完成第 2 步。"
        elif not paired or not prepared:
            wifi_desktop = "请先完成第 2 步配对并准备。"
        elif not headset_ready:
            wifi_desktop = "请等待第 3 步头显显示「已开启」。"
        else:
            wifi_desktop = "请确认两端连接同一 Wi-Fi，并保持 USB 连接。"
    connect_step = _step(
        4, "connect", wifi_label, wifi_desktop,
        "保持无线调试「已开启」，并让头显和电脑连接同一个 Wi-Fi。",
        active=wifi_connected, action=wifi_action, button=wifi_button,
        enabled=bool(wifi_enabled and not busy), loading=connect_loading,
    )

    auto_loading = operation in ("auto-on", "auto-off")
    if operation == "auto-on":
        auto_label = "正在开启"
    elif operation == "auto-off":
        auto_label = "正在关闭"
    elif auto_enabled and not wifi_connected:
        auto_label = "已暂停" if state.get("autoPaused") else "已开启，等待重连"
    elif auto_enabled and state.get("autoPending"):
        auto_label = "已开启，待核验"
    elif auto_enabled:
        auto_label = "已开启"
    else:
        auto_label = "未开启"
    if operation == "auto-on":
        auto_action, auto_button, auto_enabled_button = "auto-on", "开启自动重连", False
        auto_desktop = "正在开启自动重连，请稍候；不会关闭头显无线调试。"
    elif operation == "auto-off":
        auto_action, auto_button, auto_enabled_button = "auto-off", "关闭自动重连", False
        auto_desktop = "正在关闭自动重连，不会断开当前 Wi-Fi，也不会关闭头显无线调试。"
    elif auto_enabled:
        auto_action, auto_button = "auto-off", "关闭自动重连"
        auto_enabled_button = bool(not busy and not revoked)
        auto_desktop = "点击「关闭自动重连」停止断线重试，不会断开当前 Wi-Fi，也不会关闭头显无线调试。"
    else:
        auto_action, auto_button = "auto-on", "开启自动重连"
        auto_enabled_button = bool(
            not busy and not revoked and paired and prepared
            and wifi_connected and target
        )
        if revoked:
            auto_desktop = "配对已失效，请先重新完成第 2 步。"
        elif not paired or not prepared:
            auto_desktop = "请先完成第 2 步配对并准备。"
        elif not wifi_connected:
            auto_desktop = "请先完成第 4 步 Wi-Fi 连接。"
        else:
            auto_desktop = "点击「开启自动重连」，断线后电脑会自动尝试连接。"
    waiting = auto_enabled and not wifi_connected and not auto_loading
    if waiting:
        auto_desktop = ("手动断开后已暂停自动重连，请确认头显无线调试已开启，等第 4 步「连接」可用后点击恢复。" if state.get("autoPaused")
                        else "正在等待头显的无线调试服务，发现后会核验序列号并自动连接。")
    auto_step = _step(
        5, "auto", auto_label, auto_desktop,
        "头显重启后，请手动打开头显助手。若无线调试未开启，点击「开启无线调试」。",
        active=auto_enabled, action=auto_action, button=auto_button,
        enabled=auto_enabled_button, loading=auto_loading,
    )

    steps = [usb_step, pair_step, wireless_step, connect_step, auto_step]
    for step_item in steps:
        step_item["brief"] = brief(step_item, not paired or not prepared)
    assistant = (
        "已连接" if companion_connected(state, direct) else
        "未连接" if state or direct else "检测中"
    )
    return {
        "version": FLOW_VERSION,
        "busy": busy,
        "fingerprint": "|".join((
            _text(direct.get("pairingGeneration")),
            "1" if usb else "0",
            pair_label,
            "1" if prepared else "0",
            wireless_label,
            wifi_label,
            auto_label,
            "1" if revoked else "0",
            usb_debug_label,
            operation,
        )),
        "target": target,
        "steps": steps,
        "complete": all(step["active"] for step in steps),
        "pair": {
            "label": pair_label,
            "assistant": assistant,
            "hasPairing": has_pairing,
            "verified": verified,
            "prepared": prepared,
            "other": other,
            "awaiting": awaiting,
            "repair": repair_needed,
        },
        "wifi": {
            "label": wifi_label,
            "connected": wifi_connected,
            "action": wifi_action,
            "showDisconnect": bool(
                operation == "disconnect"
                or (operation != "connect" and wifi_connected)
            ),
        },
        "auto": {
            "label": auto_label,
            "retry": bool(waiting and not state.get("autoPaused") and not revoked),
            "canRetry": bool(waiting and not state.get("autoPaused") and not busy and
                             has_pairing and not state.get("wifiVerificationPending")),
            "enabled": auto_enabled,
            "showStop": bool(
                operation == "auto-off"
                or (operation != "auto-on" and auto_enabled)
            ),
        },
        "advanced": {
            "unpair": bool(direct.get("paired") and not other and not revoked
                           and not awaiting and not busy),
            "off": bool((wifi_connected or usb) and not revoked and not busy and not other and paired and headset_ready),
        },
    }


def step(view, key):
    return next((item for item in view["steps"] if item["id"] == key), None)


def can_run(view, action, token=None):
    """拦截过期或当前未启用的动作，并校验目标头显没有变化。"""
    if action not in ACTIONABLE:
        return False
    match = next((item for item in view["steps"] if item["action"] == action), None)
    if not match or not match["enabled"]:
        return False
    if token is not None and token != view.get("target", ""):
        return False
    return True


def hint(view, key):
    item = step(view, key)
    return item["hint"] if item else ""


LOG_STEPS = {"USB": "usb", "配对": "pair", "无线调试": "wireless",
             "Wi-Fi": "connect", "自动重连": "auto", "助手": "assistant"}


def _event_step(code):
    if code.startswith("HEADSET_"):
        code = code[8:].partition("__")[0]
    if code == "WIRELESS_DISCONNECT":
        return "connect"
    if code == "AUTO_PAUSED":
        return "connect"
    if code == "SETUP_DIAGNOSTIC":
        return "wireless"
    return next((key for prefix, key in (
        ("PAIR", "pair"), ("UNPAIR", "pair"),
        ("WIFI_AUTO_", "auto"), ("AUTO_", "auto"), ("WIFI_PREPARE", "pair"),
        ("WIRELESS_", "wireless"), ("ASSISTANT_", "assistant"), ("COMPANION_", "assistant"),
        ("AWAKE_", "assistant"), ("COMPUTER_", "pair"), ("USB_", "usb"), ("WIFI_", "connect"))
        if code.startswith(prefix)), None)


def log_steps(rows):
    """One primary destination for filtering and navigation, including legacy titles."""
    if not rows:
        return []
    for row in reversed(rows):
        code = row.get("code", "")
        if row.get("state") == "failed" and not code.endswith("NEEDS_ATTENTION"):
            key = _event_step(code)
            if key:
                return [key]
    title = rows[0].get("task", "")
    for key, names in (
        ("auto", ("自动重连",)),
        ("pair", ("配对", "准备头显无线调试", "准备无线调试", "电脑名称")),
        ("assistant", ("助手", "连接电脑", "停止连接重试", "保持头显唤醒")),
        ("wireless", ("无线调试", "自动开启", "开发者设置")),
        ("connect", ("Wi-Fi", "断开无线连接")), ("usb", ("USB",))):
        if any(name in title for name in names):
            return [key]
    diagnostic = None
    for row in reversed(rows):
        code = row.get("code", "")
        key = _event_step(code)
        if code in DIAGNOSTIC_STAGES:
            diagnostic = diagnostic or key
        elif key:
            return [key]
    return [diagnostic] if diagnostic else []


def resumable_tasks(entries):
    """Only the reconnect worker and grouped headset events can finish after relaunch."""
    result = set()
    for entry in entries:
        rows = entry.get("events") if isinstance(entry, dict) else None
        if not rows or any(row.get("terminal") for row in rows):
            continue
        if any(row["code"] == "WIFI_AUTO_WAITING" or (
                row["category"] == "头显日志" and row["code"].startswith("HEADSET_")
                and "__" in row["code"]) for row in rows):
            result.add(rows[0]["taskId"])
    return result


def failure_summary(rows):
    if not rows or rows[-1].get("state") != "failed":
        return ""
    detail = next((r for r in reversed(rows) if r["state"] == "failed" and r["code"] != "TASK_FAILED"), rows[-1])
    if detail["code"] == "TASK_FAILED":
        attempt = next((r for r in reversed(rows) if r["state"] == "running" and r["code"] != "TASK_STARTED"), None)
        if attempt:
            return "未完成 · " + attempt["stage"]
    return " · ".join(v for v in (detail["stage"], detail["message"]) if v)


DIAGNOSTIC_STAGES = {"USB_DIAGNOSTIC": "USB 诊断", "PAIR_DIAGNOSTIC": "配对诊断",
                     "WIFI_DIAGNOSTIC": "无线诊断", "SETUP_DIAGNOSTIC": "准备诊断",
                     "AUTO_DIAGNOSTIC": "重连诊断"}
_KNOWN_MODEL = re.compile(
    r"(?<=[ ；])(?:B3110|A8110|A8G10|A9210|A7H10(?:EYE)?|PICO4(?:PRO|ULTRA|ENTERPRISE|ULTRAENTERPRISE|E)?"
    r"|NEO3|QUEST(?:2|3S?|PRO)?)(?=[ ；]|\Z)")


def diagnostic_report(rows, version=None):
    # Deliberately exclude arbitrary text, task ids, addresses and device identifiers.
    labels = {"succeeded": "成功", "failed": "失败", "running": "进行中",
              "cancelled": "已取消", "recorded": "记录"}
    result = [f"VR LinkDesk {version} · Windows"] if version else []
    for row in rows:
        code = row.get("code", "")
        if not re.fullmatch(r"[A-Z]{2,16}(?:_{1,2}[A-Z]{2,24}){1,8}", code):
            code = "过程记录"
        line = f'{labels.get(row.get("state"), "记录")}　{code}　{int(row.get("elapsedMs", 0))} 毫秒'
        # Only fixed backend summaries may include text. Remove known, whole
        # model tokens for validation so arbitrary device names cannot leak.
        summary = row.get("message")
        if (code in DIAGNOSTIC_STAGES and row.get("stage") == DIAGNOSTIC_STAGES[code]
                and row.get("state") == "recorded" and isinstance(summary, str)
                and len(summary) <= 1024
                and re.fullmatch(r"识别版本 101；[一-鿿0-9 ；：、]+", _KNOWN_MODEL.sub("型号", summary))
                and not re.search(r"[0-9]{5}", summary)):
            line += "　" + summary
        result.append(line)
    return "\n".join(result)


def friendly_error(error):
    """把底层旧文案统一为当前五步流程用语。"""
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


def headset_wireless_hint(status, direct):
    """高级详情中的头显开关摘要。"""
    state = status if isinstance(status, dict) else {}
    paired = direct if isinstance(direct, dict) else {}
    target = state.get("token") if state.get("usb") or state.get("online") else None
    trusted = bool(target and not state.get("wifiPairingRevoked")
                   and paired.get("paired") and paired.get("online")
                   and paired.get("headsetToken") == target and not paired.get("awaitingConfirmation"))
    direct = paired if trusted else {}

    def label(value):
        return "已开启" if value is True else "已关闭" if value is False else "未知"

    enabled = state.get("headsetWifiEnabled")
    if not isinstance(enabled, bool):
        enabled = direct.get("wirelessEnabled")
    automatic = "不支持" if direct.get("wirelessSupported") is False else label(direct.get("wirelessAutomatic"))
    ready = bool(state.get("headsetWirelessReady") or (state.get("online") and state.get("enrolled")))
    enabled_label = "正在开启" if enabled is True and not ready else label(enabled)
    return f"头显无线调试：{enabled_label}，头显后台保持：{automatic}"
