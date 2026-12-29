import Foundation

struct HeadsetIdentity {
    let manufacturer, brand, model, serial, systemVersion: String
    let token: String?

    init(_ fields: [String:String]?) {
        func display(_ key: String) -> String {
            let value = fields?[key]?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
            return value.isEmpty ? "未知" : value
        }
        manufacturer = display("manufacturer")
        brand = display("brand")
        model = display("model")
        serial = display("serial")
        systemVersion = display("systemVersion")
        token = fields?["token"]
    }

    static func choices(_ devices: [[String:String]]?) -> [HeadsetIdentity] {
        var seen = Set<String>()
        return (devices ?? []).compactMap { fields in
            guard let token = fields["token"], token.utf8.count == 64,
                  token.allSatisfy({ $0.isASCII && $0.isHexDigit }),
                  seen.insert(token).inserted else { return nil }
            return HeadsetIdentity(fields)
        }
    }
}

enum DeviceFlowAction: String, Equatable {
    case pair
    case prepare
    case connect
    case disconnect
    case autoOn = "auto-on"
    case autoOff = "auto-off"

    var icon: String {
        switch self {
        case .pair, .prepare, .connect: return "link"
        case .disconnect: return "wifi.slash"
        case .autoOn: return "arrow.clockwise"
        case .autoOff: return "power"
        }
    }

    var style: DeviceFlowActionStyle {
        switch self {
        case .pair, .prepare, .connect, .autoOn: return .prominent
        case .disconnect: return .standard
        case .autoOff: return .destructive
        }
    }

    var stepID: DeviceFlowStepID {
        switch self {
        case .pair, .prepare: return .pair
        case .connect, .disconnect: return .connect
        case .autoOn, .autoOff: return .auto
        }
    }
}

enum DeviceFlowActionStyle: Equatable {
    case standard
    case prominent
    case destructive
}

enum DeviceFlowStepID: String, CaseIterable {
    case usb
    case pair
    case wireless
    case connect
    case auto
}

struct DeviceFlowStepState: Identifiable, Equatable {
    let id: DeviceFlowStepID
    let number: Int
    let title: String
    let status: String
    let desktop: String
    let headset: String
    let action: DeviceFlowAction?
    let buttonTitle: String?
    let isEnabled: Bool
    let isLoading: Bool
    let isActive: Bool
    let help: String
    let usbDebuggingStatus: String?
    var briefDesktop = ""
    var briefHeadset = ""
}

struct DeviceFlowState: Equatable {
    let steps: [DeviceFlowStepState]
    let fingerprint: String
    let paired: Bool
    let prepared: Bool
    let revoked: Bool
    let autoToken: String?
    let canUnpair: Bool
    let canCloseHeadsetWireless: Bool

    var complete: Bool { steps.allSatisfy { $0.isActive } }

    func step(_ id: DeviceFlowStepID) -> DeviceFlowStepState {
        steps.first { $0.id == id } ?? steps[0]
    }

    func request(for action: DeviceFlowAction) -> DeviceFlowRequest? {
        let target = step(action.stepID)
        guard target.action == action, target.isEnabled, !target.isLoading else { return nil }
        let token: String?
        switch action {
        case .pair, .prepare, .autoOn:
            guard let autoToken, !autoToken.isEmpty else { return nil }
            token = autoToken
        case .connect, .disconnect, .autoOff:
            token = nil
        }
        return DeviceFlowRequest(action: action, token: token, fingerprint: fingerprint)
    }

    func accepts(_ request: DeviceFlowRequest) -> Bool {
        self.request(for: request.action) == request
    }
}

struct DeviceFlowRequest: Equatable {
    let action: DeviceFlowAction
    let token: String?
    let fingerprint: String
}

struct DeviceFlowInput {
    var ready = false
    var usb = false
    var usbConnected = false
    var usbHelp = ""
    var usbHint: String?
    var usbDebuggingEnabled: Bool?
    var model = ""
    var online = false
    var wifiConnected = false
    var enrolled = false
    var live = false
    var endpoint = ""
    var pairingVerified = false
    var wifiPairingRevoked = false
    var wirelessPrepared = false
    var headsetWifiEnabled: Bool?
    var headsetWirelessReady: Bool?
    var autoEnabled = false
    var autoPending = false
    var autoPaused = false
    var autoAvailable = false
    var autoToken: String?
    var target: String?
    var directPaired = false
    var directOnline = false
    var directUSBVerified = false
    var directAwaitingConfirmation = false
    var directPairingAwaitingStatus = false
    var directHeadsetToken: String?
    var directWirelessEnabled: Bool?
    var directWirelessReady: Bool?
    var pairingGeneration: String?
    var wifiVerificationPending = false
    var usbIssue: String?
    var previousDebugging: String?
    var connectionOperation = ""
    var directOperation: String?
    var controlsBlocked = false
}

enum DeviceFlowModel {
    static func state(_ input: DeviceFlowInput) -> DeviceFlowState {
        let operation = clean(input.connectionOperation)
        let directOperation = clean(input.directOperation)
        let connectionBusy = !operation.isEmpty
        let controlsLocked = input.controlsBlocked || connectionBusy
        let revoked = input.wifiPairingRevoked
        let target = clean(input.target)
        let autoToken = clean(input.autoToken).isEmpty ? target : clean(input.autoToken)
        let currentHeadset = target.isEmpty ? clean(input.autoToken) : target
        let directToken = clean(input.directHeadsetToken)
        let otherHeadset = !currentHeadset.isEmpty && !directToken.isEmpty && currentHeadset != directToken
        let awaiting = input.directPairingAwaitingStatus || input.directAwaitingConfirmation
        let verifiedDirectToken = input.directPaired && (input.directOnline || input.directUSBVerified)
            ? directToken : ""
        let matchedDirect = !verifiedDirectToken.isEmpty && !otherHeadset &&
            (target == verifiedDirectToken || (target.isEmpty && input.directOnline))
        let directReady = matchedDirect && input.directWirelessReady == true
        let headsetEnabled = directReady ? true : input.headsetWifiEnabled
            ?? (matchedDirect ? input.directWirelessEnabled : nil)
        let headsetSwitchReady = !revoked && headsetEnabled == true
        let legacyDirectReady = matchedDirect && input.directWirelessReady == nil
            && input.directWirelessEnabled == true
        let verifiedWiFi = input.wifiConnected && input.pairingVerified && !revoked && !otherHeadset && !awaiting
        let headsetReady = verifiedWiFi || (headsetSwitchReady
            && ((input.headsetWirelessReady ?? false) || directReady || legacyDirectReady))
        let directPaired = input.directPaired && !otherHeadset
        let backendPaired = input.pairingVerified && !otherHeadset
            && (directToken.isEmpty || directToken == currentHeadset)
        let paired = !revoked && !awaiting && (directPaired || backendPaired)
        let prepared = !revoked && (input.wirelessPrepared || headsetReady || input.autoEnabled)
        let wifiConnected = input.wifiConnected && !otherHeadset && !revoked && !awaiting
        let canConnect = paired && prepared && headsetReady

        let usbStep = usbState(input, locked: controlsLocked)
        let pairStep = pairState(
            input, locked: controlsLocked, paired: paired, prepared: prepared, awaiting: awaiting,
            revoked: revoked, otherHeadset: otherHeadset, headsetReady: headsetReady,
            operation: operation, directOperation: directOperation
        )
        var observed = input
        observed.headsetWifiEnabled = headsetEnabled
        let wirelessStep = wirelessState(
            observed, paired: paired, prepared: prepared, headsetReady: headsetReady,
            revoked: revoked, operation: operation
        )
        let connectStep = connectState(
            input, locked: controlsLocked, paired: paired, prepared: prepared,
            headsetReady: headsetReady, revoked: revoked, wifiConnected: wifiConnected,
            canConnect: canConnect, operation: operation
        )
        var policy = input
        if revoked || otherHeadset { policy.autoEnabled = false }
        let autoStep = autoState(
            policy, locked: controlsLocked, paired: paired, prepared: prepared,
            revoked: revoked, wifiConnected: wifiConnected, autoToken: autoToken,
            operation: operation
        )
        let steps = [usbStep, pairStep, wirelessStep, connectStep, autoStep].map {
            brief($0, needsUSB: !paired || !prepared)
        }
        let controls = steps.map {
            "\($0.id.rawValue):\($0.status):\($0.action?.rawValue ?? ""):"
                + "\($0.buttonTitle ?? ""):\($0.isEnabled ? 1 : 0):\($0.isLoading ? 1 : 0):"
                + "\($0.usbDebuggingStatus ?? "")"
        }
        let fingerprint = ([
            paired ? "paired" : "unpaired", prepared ? "prepared" : "unprepared",
            wifiConnected ? "wifi-on" : "wifi-off", autoToken, currentHeadset,
            revoked ? "revoked" : "active", operation, directOperation, input.pairingGeneration ?? "",
        ] + controls).joined(separator: "|")
        return DeviceFlowState(
            steps: steps, fingerprint: fingerprint, paired: paired, prepared: prepared,
            revoked: revoked, autoToken: autoToken.isEmpty ? nil : autoToken,
            canUnpair: paired && !awaiting && !controlsLocked,
            canCloseHeadsetWireless: !controlsLocked && paired && headsetReady && (wifiConnected || input.usbConnected)
        )
    }

    private static func clean(_ value: String?) -> String {
        value?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
    }

    private static func usbDebugSteps(_ model: String) -> String {
        let name = model.lowercased()
        if name.contains("space pro") || name.contains("b3110") {
            return "打开头显「设置 → 系统 → 关于本机」，\n连续点击「软件版本号」7 次，按提示开启开发者模式；\n返回「设置 → 系统 → 开发者」，打开「USB 调试」。"
        }
        if name.contains("quest") || name.contains("oculus") {
            return "在手机 Meta Horizon 进入「设备 → 头显设置 → 开发者模式」并开启；\n戴上头显打开「设置 → 开发者」，开启「MTP Notification」；\n连接 USB，在「允许 USB 调试」弹窗选择「始终允许这台电脑」并点击「允许」。"
        }
        if name.contains("pico") {
            return "打开头显「设置 → 通用 → 关于本机」，\n连续点击「软件版本号」7 次，按提示开启开发者模式；\n返回「设置 → 开发者」，打开「USB 调试」。"
        }
        return "打开头显「设置 → 关于本机」，\n连续点击「软件版本号」7 次，按提示开启开发者模式；\n再到「设置 → 开发者」打开「USB 调试」。"
    }

    private static func usbDebugLabel(_ input: DeviceFlowInput) -> String {
        if !input.ready && !input.usbConnected {
            return "USB 调试检测中"
        }
        if clean(input.usbHint).contains("尚未授权") {
            return "USB 调试待授权"
        }
        if input.usbDebuggingEnabled == true {
            return "USB 调试已开启"
        }
        if input.usbDebuggingEnabled == false {
            return "USB 调试未开启"
        }
        return input.previousDebugging ?? "USB 调试状态未知"
    }

    private static func usbDebugGuidance(_ label: String, model: String) -> String {
        let steps = usbDebugSteps(model)
        let prompt = "如出现「允许 USB 调试」弹窗，请选择「始终允许这台电脑」并点击「允许」。"
        if label == "USB 调试已开启" {
            return "USB 调试已开启，无需重复设置。\n\(prompt)"
        }
        if label == "USB 调试待授权" {
            return "请在头显的「允许 USB 调试」弹窗选择「始终允许这台电脑」并点击「允许」，允许这台电脑调试；\n若没有弹窗，请重新插拔数据线。"
        }
        if label == "USB 调试未开启" {
            return "USB 调试未开启。\n\(steps)\n开启后重新插拔 USB，并允许这台电脑调试。"
        }
        return "请用 USB 数据线连接头显。\n若未出现授权提示：\n\(steps)\n开启后重新插拔 USB，并允许这台电脑调试。"
    }

    private static func usbState(_ input: DeviceFlowInput, locked: Bool) -> DeviceFlowStepState {
        let choosing = !input.usbConnected && clean(input.usbHint).contains("多台 USB 头显")
        let pending = !input.usbConnected && clean(input.usbHint).contains("尚未授权")
        let status: String
        if input.usbConnected {
            status = "已连接"
        } else if !input.ready {
            status = "检测中"
        } else if choosing {
            status = "待选择头显"
        } else if pending {
            status = "USB 调试尚未授权"
        } else if let issue = input.usbIssue {
            status = issue
        } else if clean(input.usbHint).contains("离线") {
            status = "头显离线"
        } else {
            status = "未连接"
        }
        let desktop = choosing ? "点击「选择头显」，核对型号和序列号后选择目标设备。"
            : pending ? "已检测到 USB 连接，正在等待头显授权。"
            : input.usbConnected
            ? (clean(input.usbHelp).isEmpty ? "USB 调试已连接。" : input.usbHelp)
            : (input.ready ? "请用 USB 数据线连接头显，并在头显中允许这台电脑调试。" : "正在检测 USB 连接。")
        let debugging = usbDebugLabel(input)
        return DeviceFlowStepState(
            id: .usb, number: 1, title: "USB 连接", status: status,
            desktop: desktop,
            headset: choosing ? "核对目标头显的序列号，无需重新插拔 USB。" : usbDebugGuidance(debugging, model: input.model),
            action: nil, buttonTitle: nil, isEnabled: false, isLoading: false,
            isActive: input.usbConnected, help: desktop, usbDebuggingStatus: debugging
        )
    }

    private static func pairState(
        _ input: DeviceFlowInput, locked: Bool, paired: Bool, prepared: Bool,
        awaiting: Bool, revoked: Bool, otherHeadset: Bool, headsetReady: Bool,
        operation: String, directOperation: String
    ) -> DeviceFlowStepState {
        let status: String
        if directOperation == "unpair" || directOperation == "unpair-local" {
            status = "解除中"
        } else if awaiting {
            status = "等待确认"
        } else if revoked {
            status = "配对已失效"
        } else if paired && operation == "prepare" {
            status = "正在准备"
        } else if paired && prepared {
            status = "已配对"
        } else if paired {
            status = "已配对，待准备"
        } else if !input.ready {
            status = "检测中"
        } else {
            status = "未配对"
        }
        let action: DeviceFlowAction?
        let button: String?
        let loading: Bool
        let enabled: Bool
        let boundElsewhere = otherHeadset && input.directPaired
        let available = input.usbConnected && input.autoAvailable && !boundElsewhere
        if awaiting || directOperation == "pair" || operation == "pair" {
            action = .pair
            button = revoked ? "重新配对" : "配对"
            loading = true
            enabled = false
        } else if revoked {
            action = .pair
            button = "重新配对"
            loading = false
            enabled = available && !locked
        } else if paired && operation == "prepare" {
            action = .prepare
            button = "准备无线调试"
            loading = true
            enabled = false
        } else if paired && prepared {
            action = nil
            button = nil
            loading = false
            enabled = false
        } else if paired {
            action = .prepare
            button = "准备无线调试"
            loading = operation == "prepare"
            enabled = available && !locked
        } else {
            action = .pair
            button = "配对"
            loading = operation == "pair"
            enabled = available && !locked
        }
        let desktop: String
        if awaiting {
            desktop = "请在头显中确认本次配对，确认后电脑会自动完成无线调试准备。"
        } else if boundElsewhere {
            desktop = "请先选择原头显并解除配对，再选择当前头显配对。"
        } else if revoked {
            desktop = "配对已失效；请确认 USB 已连接，点击「重新配对」后再在头显中确认。"
        } else if paired && operation == "prepare" {
            desktop = "正在完成无线调试准备，请保持头显唤醒和 USB 连接。"
        } else if paired && prepared {
            desktop = "已配对，请在第 3 步确认头显无线调试状态。"
        } else if paired {
            desktop = "配对已完成；请保持 USB 连接，点击「准备无线调试」完成无线调试授权。"
        } else if otherHeadset {
            desktop = "当前头显未与本机配对；请完成 USB 连接后点击「配对」。"
        } else if input.usbConnected {
            desktop = "点击「配对」，头显确认后会自动完成无线调试准备。"
        } else if input.ready {
            desktop = "请先完成第 1 步 USB 连接。"
        } else {
            desktop = "正在读取配对状态。"
        }
        let headset: String
        if awaiting {
            headset = "请在头显中核对电脑名称并选择同意配对；拒绝后本次配对会取消。"
        } else if boundElsewhere {
            headset = "暂时无需操作，等待电脑解除原头显配对。"
        } else if revoked {
            headset = "电脑点击「重新配对」后，请在头显中核对电脑名称并选择同意配对。"
        } else if paired && prepared {
            headset = "配对已完成，无需再次确认。"
        } else if paired {
            headset = headsetReady
                ? "保持头显无线调试为「已开启」。"
                : "保持头显唤醒和 USB 连接，等待电脑完成无线调试准备。"
        } else {
            headset = "电脑点击「配对」后，请在头显中核对电脑名称并选择同意配对。"
        }
        return DeviceFlowStepState(
            id: .pair, number: 2, title: "配对并准备", status: status,
            desktop: desktop, headset: headset, action: action, buttonTitle: button,
            isEnabled: enabled, isLoading: loading,
            isActive: paired && prepared && operation != "prepare",
            help: desktop, usbDebuggingStatus: nil
        )
    }

    private static func brief(_ step: DeviceFlowStepState, needsUSB: Bool) -> DeviceFlowStepState {
        var result = step
        switch step.id {
        case .usb:
            if ["身份冲突","无法核验","不支持"].contains(step.status) {
                result.briefDesktop = "点击「重新检测」。"
                result.briefHeadset = "检查调试授权。"
            } else if step.status == "待选择头显" {
                result.briefDesktop = "点击「选择头显」。"
            } else if step.status == "USB 调试尚未授权" {
                result.briefHeadset = "点击「允许」。"
            } else if step.usbDebuggingStatus == "USB 调试未开启" {
                result.briefHeadset = "开启 USB 调试。"
            } else if needsUSB && !step.isActive && step.status != "检测中" {
                result.briefDesktop = "连接 USB 数据线。"
            }
        case .pair:
            if step.isEnabled, let title = step.buttonTitle { result.briefDesktop = "点击「\(title)」。" }
            if step.action == .pair && (step.isEnabled || step.status == "等待确认") {
                result.briefHeadset = "确认电脑并同意配对。"
            }
        case .wireless:
            if step.status == "未开启" { result.briefHeadset = "点击「开启无线调试」。" }
            if step.status == "状态未知" { result.briefHeadset = step.headset }
        case .connect, .auto:
            if step.isEnabled && !step.isActive, let title = step.buttonTitle {
                result.briefDesktop = "点击「\(title)」。"
            }
        }
        return result
    }

    private static func wirelessState(
        _ input: DeviceFlowInput, paired: Bool, prepared: Bool, headsetReady: Bool,
        revoked: Bool, operation: String
    ) -> DeviceFlowStepState {
        let status: String
        if operation == "off" {
            status = "正在关闭"
        } else if revoked {
            status = "配对已失效"
        } else if headsetReady {
            status = "已开启"
        } else if !paired || !prepared {
            status = "等待第 2 步"
        } else if input.headsetWifiEnabled == true {
            status = "正在开启"
        } else if input.headsetWifiEnabled == false {
            status = "未开启"
        } else {
            status = "状态未知"
        }
        let desktop: String
        let headset: String
        switch status {
        case "未开启":
            desktop = "检测到无线调试服务后，第 4 步可连接。"
            headset = "打开头显助手，在「无线调试」中点击「开启无线调试」。"
        case "已开启":
            desktop = "已核验无线调试服务。"
            headset = "保持头显无线调试为「已开启」。"
        case "正在开启":
            desktop = "请等待服务就绪，或点击「重新检测」。"
            headset = "请确认已连接 Wi-Fi，如有系统授权提示请确认。"
        case "正在关闭":
            desktop = "正在核验关闭结果。"
            headset = "请保持头显唤醒。"
        case "状态未知":
            desktop = "请点击「重新检测」核验无线调试。"
            headset = "打开头显助手，确认无线调试已开启。"
        default:
            desktop = "请先完成第 2 步配对并准备。"
            headset = "请确认电脑的配对请求。"
        }
        return DeviceFlowStepState(
            id: .wireless, number: 3, title: "头显开启无线调试", status: status,
            desktop: desktop, headset: headset, action: nil, buttonTitle: nil,
            isEnabled: false, isLoading: operation == "off", isActive: headsetReady,
            help: headset, usbDebuggingStatus: nil
        )
    }

    private static func connectState(
        _ input: DeviceFlowInput, locked: Bool, paired: Bool, prepared: Bool,
        headsetReady: Bool, revoked: Bool, wifiConnected: Bool, canConnect: Bool,
        operation: String
    ) -> DeviceFlowStepState {
        let status: String
        if operation == "disconnect" {
            status = "正在断开"
        } else if operation == "connect" {
            status = "正在连接"
        } else if input.wifiVerificationPending {
            status = "验证中"
        } else if wifiConnected {
            status = "已连接"
        } else if canConnect {
            status = "可连接"
        } else {
            status = "未连接"
        }
        let action: DeviceFlowAction = wifiConnected ? .disconnect : .connect
        let title = wifiConnected ? "断开连接" : "连接"
        let loading = operation == "connect" || operation == "disconnect"
        let enabled = !revoked && !locked && (wifiConnected || (canConnect && !input.wifiVerificationPending))
        let desktop: String
        if wifiConnected {
            desktop = "已连接；如需释放本机连接，可点击「断开连接」。"
        } else if revoked {
            desktop = "配对已失效，请先完成第 2 步。"
        } else if !paired || !prepared {
            desktop = "请先完成第 2 步配对并准备。"
        } else if !headsetReady {
            desktop = "请先在头显端完成第 3 步并等待显示「已开启」。"
        } else if canConnect {
            desktop = "点击「连接」，电脑会重新获取头显无线调试地址并核验连接。"
        } else {
            desktop = "请确认电脑和头显接入同一 Wi-Fi，并检查 USB 调试授权。"
        }
        return DeviceFlowStepState(
            id: .connect, number: 4, title: "Wi-Fi 连接", status: status,
            desktop: desktop,
            headset: "保持头显无线调试为「已开启」，并让头显和电脑连接同一个 Wi-Fi。",
            action: action, buttonTitle: title, isEnabled: enabled, isLoading: loading,
            isActive: wifiConnected, help: desktop, usbDebuggingStatus: nil
        )
    }

    private static func autoState(
        _ input: DeviceFlowInput, locked: Bool, paired: Bool, prepared: Bool,
        revoked: Bool, wifiConnected: Bool, autoToken: String, operation: String
    ) -> DeviceFlowStepState {
        let status: String
        if operation == "auto-on" {
            status = "正在开启"
        } else if operation == "auto-off" {
            status = "正在关闭"
        } else if input.autoEnabled && !wifiConnected && input.autoPaused {
            status = "已暂停"
        } else if input.autoEnabled && !wifiConnected {
            status = "已开启，等待重连"
        } else if input.autoEnabled && input.autoPending {
            status = "已开启，待核验"
        } else if input.autoEnabled {
            status = "已开启"
        } else {
            status = "未开启"
        }
        let action: DeviceFlowAction = input.autoEnabled ? .autoOff : .autoOn
        let title = input.autoEnabled ? "关闭自动重连" : "开启自动重连"
        let loading = operation == "auto-on" || operation == "auto-off"
        let enabled = !revoked && !locked && (
            input.autoEnabled || (wifiConnected && paired && prepared && !autoToken.isEmpty)
        )
        let desktop: String
        if input.autoEnabled && !wifiConnected && input.autoPaused {
            desktop = "手动断开后已暂停自动重连，请确认头显无线调试已开启，等第 4 步「连接」可用后点击恢复。"
        } else if input.autoEnabled && !wifiConnected {
            desktop = "正在等待头显的无线调试服务，发现后会核验序列号并自动连接。"
        } else if input.autoEnabled {
            desktop = "断线后会自动尝试重新连接；关闭自动重连不会断开当前 Wi-Fi，也不会关闭头显无线调试。"
        } else if !wifiConnected {
            desktop = "请先完成第 4 步 Wi-Fi 连接，再开启自动重连。"
        } else if !paired || !prepared || revoked {
            desktop = "请先完成第 2 步配对并准备。"
        } else if autoToken.isEmpty {
            desktop = "暂时无法确认头显身份，请刷新后重试。"
        } else {
            desktop = "点击「开启自动重连」，电脑会保存断线重试设置。"
        }
        return DeviceFlowStepState(
            id: .auto, number: 5, title: "自动重连", status: status,
            desktop: desktop,
            headset: "头显重启后，请手动打开头显助手。若无线调试未开启，点击「开启无线调试」。",
            action: action, buttonTitle: title, isEnabled: enabled, isLoading: loading,
            isActive: input.autoEnabled, help: desktop, usbDebuggingStatus: nil
        )
    }
}
