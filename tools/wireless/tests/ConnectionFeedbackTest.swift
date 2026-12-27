import Foundation

// Compile against a temporary Assistant.swift copy with @main removed and test state exposed.
@main struct ConnectionFeedbackTest {
    static func main() {
        var link = Link()
        link.online = true
        link.token = "headset"
        link.connectionLog = [
            ConnectionLogStep(stage:"USB", state:"failed", code:"USB_ERROR", message:"授权失败。", action:"请检查授权。"),
            ConnectionLogStep(stage:"无线", state:"succeeded", code:"OK", message:"已连接", action:"")
        ]
        precondition(link.refreshFailure(op:"status", quiet:false) == "授权失败。 请检查授权。")
        precondition(link.wifiConnected && link.refreshFailure(op:"status", quiet:true) == nil)
        var verified = link
        verified.pairingVerified = true
        precondition(verified.verifiedWiFi(for:"headset"))
        precondition(!verified.verifiedWiFi(for:"other"))
        verified.wifiVerificationPending = true
        precondition(!verified.verifiedWiFi(for:"headset"))
        verified.wifiVerificationPending = false
        verified.wifiPairingRevoked = true
        precondition(!verified.verifiedWiFi(for:"headset"))
        let stale = Model()
        stale.ready = true
        stale.link = link
        let readFailure = NSError(domain:"fixture",code:1,userInfo:[NSLocalizedDescriptionKey:"复查失败。"])
        precondition(stale.acceptStatusFailure(readFailure,actionError:"首次连接失败，请检查端口。",quiet:false))
        precondition(stale.notice == "首次连接失败，请检查端口。" && stale.failed)
        let checking = DirectSession().flowInput(stale)
        precondition(checking.controlsBlocked && stale.link.wifiConnected)
        precondition(DeviceFlowModel.state(checking).step(.connect).status == "验证中")
        precondition(stale.acceptStatusFailure(readFailure,actionError:nil,quiet:true))
        precondition(!stale.acceptStatusFailure(readFailure,actionError:nil,quiet:true))
        precondition(stale.notice == "首次连接失败，请检查端口。")
        precondition(link.refreshFailure(op:"connect", quiet:false) == nil)
        let payload = #"{"paired":true,"online":true,"host":"","headsetToken":"headset","wirelessAutomatic":true,"wirelessEnabled":false,"wirelessReady":false,"wirelessSupported":true}"#
        var status = try! JSONDecoder().decode(DirectSession.Status.self,from:Data(payload.utf8))
        for field in ["paired", "online"] {
            let invalid = payload.replacingOccurrences(of:"\"\(field)\":true", with:"\"\(field)\":false")
            let stale = try! JSONDecoder().decode(DirectSession.Status.self,from:Data(invalid.utf8))
            precondition(link.headsetWirelessHint(stale) == "头显无线调试：未知，头显后台保持：未知")
        }
        link.autoEnabled = false
        precondition(link.headsetWirelessHint(status) == "头显无线调试：已关闭，头显后台保持：已开启")
        link.token = "other"
        precondition(link.headsetWirelessHint(status) == link.headsetWirelessHint(nil))
        link.token = "headset"
        link.headsetWifiEnabled = true
        status.wirelessSupported = false
        precondition(link.headsetWirelessHint(status) == "头显无线调试：正在开启，头显后台保持：不支持")
        status.wirelessEnabled = true
        status.wirelessReady = true
        link.headsetWifiEnabled = false
        precondition(link.headsetWirelessEnabled(status) == true)
        precondition(link.headsetWirelessReadyForConnect(status))
        precondition(link.headsetWirelessLabel(status) == "已开启")
        status.wirelessReady = false
        precondition(!link.headsetWirelessReadyForConnect(status))
        var connect = Link()
        connect.token = "headset"
        connect.enrolled = true
        connect.endpoint = "192.0.2.1:33763"
        precondition(!connect.wifiConnectionAllowed(nil))
        precondition(connect.wifiConnectionHint(nil) == "请先在头显端确认无线调试已开启，再点击连接。")
        precondition(connect.headsetWirelessGuidance(nil) == "头显无线调试状态未知，请先在头显端确认")
        connect.headsetWifiEnabled = false
        precondition(!connect.wifiConnectionAllowed(nil))
        precondition(connect.headsetWirelessLabel(nil) == "未开启")
        precondition(connect.headsetWirelessGuidance(nil) == "头显端未开启，请先在头显助手点击「开启无线调试」")
        precondition(connect.wifiConnectionHint(nil) == "请先在头显助手点击「开启无线调试」，确认无线调试已开启后再连接。")
        connect.headsetWifiEnabled = true
        precondition(!connect.wifiConnectionAllowed(nil), "raw switch alone must not enable desktop connect")
        precondition(connect.headsetWirelessLabel(nil) == "正在开启")
        precondition(connect.headsetWirelessGuidance(nil) == "头显无线调试正在开启，请等待显示「已开启」")
        precondition(connect.wifiConnectionHint(nil) == "头显无线调试正在开启，请等待头显显示「已开启」后再连接。")
        connect.headsetWirelessReady = true
        precondition(connect.wifiConnectionAllowed(nil))
        precondition(connect.headsetWirelessLabel(nil) == "已开启")
        precondition(connect.headsetWirelessGuidance(nil) == "头显无线调试：已开启")
        precondition(connect.wifiConnectionHint(nil) == "头显无线调试已开启，点击连接本机。")
        connect.online = true
        precondition(connect.wifiConnectionAllowed(nil))
        precondition(connect.wifiConnectionHint(nil) == "断开本机的 Wi-Fi 调试连接。")
        precondition(connect.headsetWirelessGuidance(nil) == "无线调试已连接")
        connect.wifiPairingRevoked = true
        precondition(!connect.wifiConnectionAllowed(nil))
        precondition(connect.wifiConnectionHint(nil) == "请在头显端重新配对后再连接。")
        precondition(connect.headsetWirelessGuidance(nil) == "配对已撤销，请在头显端重新确认配对")
        let sourcePath = URL(fileURLWithPath: #filePath)
            .deletingLastPathComponent().deletingLastPathComponent().appendingPathComponent("Assistant.swift")
        let assistant = try! String(contentsOf: sourcePath, encoding: .utf8)
        precondition(!assistant.contains("DeskAction(\"开启无线调试\""))
        precondition(!assistant.contains("model.perform(\"enable\")"))
        precondition(assistant.contains("guard op != \"enable\""))
        let model = Model()
        precondition(model.connectionOperation.isEmpty)
        model.ready = true
        model.link.usb = true
        model.link.token = "headset"
        model.link.autoToken = "headset"
        model.link.usbSession = "5037/transport_id:1"
        model.link.autoAvailable = false
        let usb = CompanionConnection(token:"headset",transport:"usb:5037/transport_id:1")
        precondition(model.companionCandidate == usb)
        model.checkedCompanionConnection = usb
        precondition(model.companionCandidate == nil, "same USB session must not recheck, even after an error")
        model.link.usbSession = "5037/transport_id:2"
        let newUSB = CompanionConnection(token:"headset",transport:"usb:5037/transport_id:2")
        precondition(model.companionCandidate == newUSB)
        model.directPairingToken = "headset"
        precondition(model.companionCandidate == nil)
        model.directPairingToken = nil
        model.checkedCompanionConnection = newUSB
        model.link.online = true
        model.link.enrolled = true
        model.link.endpoint = "192.0.2.1:34567"
        model.link.pairingVerified = true
        precondition(model.companionCandidate == nil, "USB wins when both transports are available")
        model.link.usb = false
        model.link.autoToken = ""
        model.link.usbSession = ""
        let wifi = CompanionConnection(token:"headset",transport:"wifi:192.0.2.1:34567")
        precondition(model.companionCandidate == wifi, "switch to wireless triggers its own check")
        model.checkedCompanionConnection = wifi
        precondition(model.companionCandidate == nil)
        model.link.endpoint = "192.0.2.1:34568"
        precondition(model.companionCandidate == CompanionConnection(token:"headset",transport:"wifi:192.0.2.1:34568"))
        model.link.endpoint = "192.0.2.1:34567"
        precondition(model.companionCandidate == nil)
        model.link.wifiPairingRevoked = true
        precondition(model.companionCandidate == nil)
        model.link.wifiPairingRevoked = false
        model.link.wifiVerificationPending = true
        precondition(model.companionCandidate == nil)
        model.observeCompanionConnection(model.link)
        model.link.wifiVerificationPending = false
        precondition(model.companionCandidate == nil)
        model.link.companionRunning = true
        let session = DirectSession()
        model.busy = "repair-companion"
        precondition(session.connectionText(model) == "已连接", "checking must not alter assistant connection")
        model.busy = ""
        model.finishCompanionOperation("check-companion",token:"headset",message:"USB_UNSUPPORTED_DEVICE",problem:true)
        precondition(model.failed && session.connectionText(model) == "已连接")
        precondition(model.companionCandidate == nil, "failed version check does not schedule another automatic check")
        model.finishCompanionOperation("check-companion",token:"headset",message:"available",problem:false)
        precondition(model.companionUpdateAvailable)
        model.link.online = false
        model.observeCompanionConnection(model.link)
        precondition(!model.companionUpdateAvailable && model.companionCandidate == nil)
        model.link.online = true
        precondition(model.companionCandidate == wifi, "reconnection starts a new wireless session")
        model.checkedCompanionConnection = wifi
        model.finishCompanionOperation("check-companion",token:"headset",message:"available",problem:false)
        model.link.token = "other"
        model.observeCompanionConnection(model.link)
        precondition(!model.companionUpdateAvailable)
        precondition(model.companionCandidate == CompanionConnection(token:"other",transport:"wifi:192.0.2.1:34567"))
        model.link.token = "headset"
        precondition(!model.companionUpdateAvailable, "the prior update offer must not return after device switching")
        model.queued = ("connect",nil,false,nil,nil,nil)
        precondition(model.connectionOperation == "connect", "queued interaction must show immediately")
        model.queued = nil
        model.busy = "connect"
        precondition(model.connectionOperation == "connect", "spinner must stay visible while connecting")
        model.busy = ""
        precondition(model.connectionOperation.isEmpty, "spinner must clear after completion or failure")
        model.busy = "repair-companion"
        model.showDirectPairing()
        precondition(model.notice == "正在处理头显助手，请稍候再配对。", "busy companion operation must explain why pairing is unavailable")
        precondition(model.directPairingToken == nil)
    }
}
