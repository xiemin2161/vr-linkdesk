import Foundation

@main struct DeviceFlowStateTest {
    static func main() throws {
        let token = String(repeating: "a", count: 64)
        let first = ["manufacturer":"PICO Company","brand":"PICO","model":"B3110","serial":"test-01","systemVersion":"PICO OS 6.3.3","token":token]
        let second = ["manufacturer":"PICO Company","brand":"PICO","model":"B3110","serial":"test-02","token":String(repeating:"b", count:64)]
        let choices = HeadsetIdentity.choices([first,first,second,["token":"test-01"],[:]])
        precondition(choices.count == 2 && choices.map(\.serial) == ["test-01","test-02"])
        precondition(choices[0].manufacturer == "PICO Company" && choices[0].brand == "PICO")
        precondition(choices[1].model == "B3110" && choices[1].token == second["token"])
        precondition(choices[0].systemVersion == "PICO OS 6.3.3" && choices[1].systemVersion == "未知")
        precondition(HeadsetIdentity(nil).serial == "未知" && HeadsetIdentity.choices(nil).isEmpty)
        var base = DeviceFlowInput()
        base.ready = true
        base.usb = true
        base.usbConnected = true
        base.usbHelp = "USB 调试已授权。"
        base.usbDebuggingEnabled = true
        base.model = "PICO Space Pro"
        base.autoAvailable = true
        base.autoToken = token
        base.target = token

        var flow = DeviceFlowModel.state(base)
        var initial = DeviceFlowInput()
        initial.ready = true
        let firstSteps = DeviceFlowModel.state(initial).steps
        precondition(firstSteps.map(\.id) == [.usb,.pair,.wireless,.connect,.auto])
        precondition(firstSteps[0].briefDesktop == "连接 USB 数据线。")
        precondition(firstSteps[0].briefHeadset.isEmpty)
        initial.usbHint = "USB 调试尚未授权，请在头显内允许这台电脑调试。"
        let permission = DeviceFlowModel.state(initial).step(.usb)
        precondition(permission.briefHeadset == "点击「允许」。" && permission.briefDesktop.isEmpty)
        precondition(firstSteps.dropFirst().allSatisfy { $0.briefDesktop.isEmpty && $0.briefHeadset.isEmpty })
        precondition(flow.step(.pair).briefDesktop == "点击「配对」。")
        precondition(flow.step(.pair).briefHeadset == "确认电脑并同意配对。")
        precondition(flow.steps.map(\.number) == [1, 2, 3, 4, 5])
        precondition(flow.steps.allSatisfy { !$0.desktop.isEmpty && !$0.headset.isEmpty })
        precondition(flow.step(.usb).status == "已连接")
        precondition(flow.step(.usb).usbDebuggingStatus == "USB 调试已开启")
        precondition(flow.step(.pair).action == .pair && flow.step(.pair).buttonTitle == "配对")
        precondition(flow.step(.pair).isEnabled)
        precondition(flow.step(.wireless).status == "等待第 2 步")
        precondition(!flow.step(.connect).isEnabled && flow.step(.connect).action == .connect)
        precondition(!flow.step(.auto).isEnabled && flow.step(.auto).action == .autoOn)

        base.directPairingAwaitingStatus = true
        flow = DeviceFlowModel.state(base)
        precondition(flow.step(.pair).status == "等待确认")
        precondition(flow.step(.pair).briefDesktop.isEmpty)
        precondition(flow.step(.pair).buttonTitle == "配对")
        precondition(flow.step(.pair).isLoading && !flow.step(.pair).isEnabled)
        precondition(flow.step(.pair).headset.contains("同意配对"))
        base.directPairingAwaitingStatus = false

        var paired = base
        paired.pairingVerified = true
        paired.directPaired = true
        paired.directUSBVerified = true
        paired.directHeadsetToken = token
        paired.wirelessPrepared = true
        paired.headsetWifiEnabled = false
        flow = DeviceFlowModel.state(paired)
        precondition(flow.paired && flow.prepared)
        precondition(flow.step(.pair).status == "已配对")
        precondition(flow.step(.pair).action == nil && flow.step(.pair).isActive)
        precondition(flow.step(.wireless).status == "未开启")
        precondition(flow.step(.wireless).briefDesktop.isEmpty && flow.step(.wireless).briefHeadset == "点击「开启无线调试」。")
        precondition(!flow.step(.connect).isEnabled)

        var preparing = paired
        preparing.connectionOperation = "prepare"
        flow = DeviceFlowModel.state(preparing)
        precondition(flow.step(.pair).status == "正在准备")
        precondition(flow.step(.pair).buttonTitle == "准备无线调试")
        precondition(flow.step(.pair).isLoading && !flow.step(.pair).isEnabled)

        var ready = paired
        ready.headsetWifiEnabled = true
        ready.headsetWirelessReady = true
        flow = DeviceFlowModel.state(ready)
        precondition(flow.step(.wireless).status == "已开启")
        precondition(flow.step(.wireless).isActive)
        precondition(flow.step(.connect).status == "可连接")
        precondition(flow.step(.connect).briefDesktop == "点击「连接」。" && flow.step(.connect).briefHeadset.isEmpty)
        precondition(flow.step(.connect).action == .connect && flow.step(.connect).isEnabled)
        precondition(!flow.step(.auto).isEnabled)
        precondition(flow.step(.wireless).headset.contains("保持头显无线调试为「已开启」"))

        var usbBlip = ready
        usbBlip.usb = false
        usbBlip.usbConnected = false
        usbBlip.usbHint = "USB 未连接。"
        flow = DeviceFlowModel.state(usbBlip)
        precondition(flow.step(.wireless).status == "已开启")
        precondition(flow.step(.connect).action == .connect && flow.step(.connect).isEnabled)

        var running = ready
        running.connectionOperation = "connect"
        flow = DeviceFlowModel.state(running)
        precondition(flow.step(.connect).status == "正在连接")
        precondition(flow.step(.connect).isLoading && !flow.step(.connect).isEnabled)
        precondition(flow.step(.connect).buttonTitle == "连接")
        precondition(!flow.step(.pair).isEnabled && !flow.step(.auto).isEnabled)

        let connectRequest = DeviceFlowModel.state(ready).request(for: .connect)
        precondition(connectRequest?.action == .connect)
        precondition(connectRequest?.fingerprint == DeviceFlowModel.state(ready).fingerprint)
        precondition(DeviceFlowModel.state(ready).accepts(connectRequest!))
        precondition(!DeviceFlowModel.state(running).accepts(connectRequest!))
        precondition(DeviceFlowModel.state(running).request(for: .connect) == nil)

        var connected = ready
        connected.online = true
        connected.wifiConnected = true
        flow = DeviceFlowModel.state(connected)
        precondition(flow.step(.connect).status == "已连接")
        precondition(flow.step(.connect).action == .disconnect)
        precondition(flow.step(.connect).buttonTitle == "断开连接")
        precondition(flow.step(.auto).action == .autoOn && flow.step(.auto).isEnabled)
        precondition(flow.step(.auto).briefDesktop == "点击「开启自动重连」。" && flow.step(.auto).briefHeadset.isEmpty)
        precondition(flow.step(.connect).headset.contains("同一个 Wi-Fi"))

        var automatic = connected
        automatic.autoEnabled = true
        flow = DeviceFlowModel.state(automatic)
        precondition(flow.step(.auto).status == "已开启")
        precondition(flow.steps.allSatisfy { $0.briefDesktop.isEmpty && $0.briefHeadset.isEmpty })
        precondition(flow.step(.auto).action == .autoOff && flow.step(.auto).isEnabled)
        precondition(flow.step(.auto).desktop.contains("不会断开当前 Wi-Fi"))
        precondition(flow.step(.auto).headset == "头显重启后，请手动打开头显助手。若无线调试未开启，点击「开启无线调试」。")
        precondition(flow.step(.connect).action == .disconnect)

        var reboot = automatic
        reboot.usb = false
        reboot.usbConnected = false
        reboot.directUSBVerified = false
        reboot.wifiConnected = false
        reboot.online = false
        reboot.directOnline = false
        reboot.headsetWifiEnabled = nil
        reboot.headsetWirelessReady = nil
        let afterRestart = DeviceFlowModel.state(reboot)
        precondition(afterRestart.step(.wireless).status == "状态未知")
        precondition(afterRestart.step(.wireless).briefHeadset == "打开头显助手，确认无线调试已开启。")
        precondition(!afterRestart.step(.connect).isEnabled && afterRestart.step(.auto).status == "已开启，等待重连")
        reboot.directOnline = true
        reboot.directWirelessReady = true
        let available = DeviceFlowModel.state(reboot)
        precondition(available.step(.wireless).isActive && available.step(.connect).isEnabled)
        reboot.wifiConnected = true
        precondition(DeviceFlowModel.state(reboot).step(.connect).status == "已连接")

        var autoPending = automatic
        autoPending.autoPending = true
        flow = DeviceFlowModel.state(autoPending)
        precondition(flow.step(.auto).status == "已开启，待核验")
        autoPending.wifiConnected = false
        precondition(DeviceFlowModel.state(autoPending).step(.auto).status == "已开启，等待重连")
        autoPending.autoPaused = true
        precondition(DeviceFlowModel.state(autoPending).step(.auto).status == "已暂停")

        var revoked = connected
        for generation in 0..<10 {
            var sample = automatic
            sample.pairingGeneration = String(generation)
            sample.directOnline = true
            let linked = DeviceFlowModel.state(sample)
            let old = linked.request(for:.disconnect)!
            sample.directOnline = false
            sample.usbConnected = false
            sample.usb = false
            sample.headsetWifiEnabled = nil
            sample.headsetWirelessReady = nil
            let offline = DeviceFlowModel.state(sample)
            precondition(offline.step(.wireless).status == "已开启")
            precondition(offline.step(.connect).status == "已连接")
            precondition(offline.paired && offline.step(.connect).isActive && offline.step(.auto).isActive)
            sample.wifiPairingRevoked = true
            let unpaired = DeviceFlowModel.state(sample)
            precondition(!unpaired.paired && !unpaired.canUnpair && !unpaired.step(.connect).isActive)
            sample = automatic
            sample.pairingGeneration = String(generation + 1)
            precondition(!DeviceFlowModel.state(sample).accepts(old))
        }
        revoked.wifiPairingRevoked = true
        flow = DeviceFlowModel.state(revoked)
        precondition(flow.step(.pair).status == "配对已失效")
        precondition(flow.step(.pair).action == .pair)
        precondition(flow.step(.pair).buttonTitle == "重新配对")
        precondition(flow.step(.pair).isEnabled && !flow.step(.pair).isLoading)
        precondition(!flow.step(.connect).isEnabled && !flow.step(.auto).isEnabled)
        precondition(!flow.canUnpair && !flow.canCloseHeadsetWireless)
        precondition(flow.step(.connect).desktop.contains("第 2 步"))
        precondition(flow.step(.pair).desktop.contains("重新配对"))
        precondition(flow.step(.pair).headset.contains("重新配对"))

        var revokedPairing = revoked
        revokedPairing.directPairingAwaitingStatus = true
        flow = DeviceFlowModel.state(revokedPairing)
        precondition(flow.step(.pair).status == "等待确认")
        precondition(flow.step(.pair).buttonTitle == "重新配对")
        precondition(flow.step(.pair).isLoading && !flow.step(.pair).isEnabled)

        var other = paired
        other.directPaired = true
        other.pairingVerified = false
        other.directHeadsetToken = String(repeating: "b", count: 64)
        flow = DeviceFlowModel.state(other)
        precondition(!flow.paired)
        precondition(flow.step(.pair).status == "未配对")
        precondition(!flow.step(.pair).isEnabled && flow.step(.pair).desktop.contains("解除配对"))
        other.directPaired = false
        flow = DeviceFlowModel.state(other)
        precondition(flow.step(.pair).action == .pair && flow.step(.pair).isEnabled)
        precondition(!flow.step(.connect).isEnabled)

        var backendVerified = base
        backendVerified.pairingVerified = true
        flow = DeviceFlowModel.state(backendVerified)
        precondition(flow.paired)
        precondition(flow.step(.pair).status == "已配对，待准备")
        precondition(flow.step(.pair).action == .prepare)
        precondition(flow.step(.pair).buttonTitle == "准备无线调试")

        var switching = paired
        switching.headsetWifiEnabled = true
        switching.headsetWirelessReady = false
        flow = DeviceFlowModel.state(switching)
        precondition(flow.step(.wireless).status == "正在开启")
        precondition(!flow.step(.wireless).headset.contains("点击「开启无线调试」"))
        precondition(flow.step(.wireless).desktop.contains("重新检测"))
        var waiting = paired
        waiting.headsetWifiEnabled = nil
        let unknown = DeviceFlowModel.state(waiting).step(.wireless)
        precondition(unknown.status == "状态未知" && !unknown.headset.contains("点击「开启无线调试」"))
        precondition(!flow.step(.wireless).isActive)
        precondition(!flow.step(.connect).isEnabled)

        var alreadyEnabled = base
        alreadyEnabled.headsetWifiEnabled = true
        alreadyEnabled.headsetWirelessReady = true
        flow = DeviceFlowModel.state(alreadyEnabled)
        precondition(flow.step(.wireless).status == "已开启")
        precondition(flow.step(.wireless).isActive)
        precondition(!flow.step(.connect).isEnabled)

        var liveDirectReady = paired
        liveDirectReady.headsetWifiEnabled = false
        liveDirectReady.directOnline = true
        liveDirectReady.directWirelessEnabled = true
        liveDirectReady.directWirelessReady = true
        flow = DeviceFlowModel.state(liveDirectReady)
        precondition(flow.step(.wireless).status == "已开启")
        precondition(flow.step(.connect).isEnabled)

        var directNotReady = liveDirectReady
        directNotReady.headsetWifiEnabled = true
        directNotReady.directWirelessReady = false
        flow = DeviceFlowModel.state(directNotReady)
        precondition(flow.step(.wireless).status == "正在开启")
        precondition(!flow.step(.connect).isEnabled)

        var otherDirectReady = liveDirectReady
        otherDirectReady.directWirelessReady = true
        otherDirectReady.directHeadsetToken = String(repeating: "b", count: 64)
        flow = DeviceFlowModel.state(otherDirectReady)
        precondition(!flow.paired)
        precondition(flow.step(.wireless).status != "已开启")

        let before = DeviceFlowModel.state(base)
        base.controlsBlocked = true
        let after = DeviceFlowModel.state(base)
        precondition(before.fingerprint != after.fingerprint)
        precondition(!after.step(.pair).isEnabled && !after.step(.connect).isEnabled)

        base.controlsBlocked = false
        base.usbConnected = false
        base.usbHint = "USB 调试尚未授权。"
        flow = DeviceFlowModel.state(base)
        precondition(flow.step(.usb).status == "USB 调试尚未授权")
        precondition(flow.step(.usb).desktop.contains("等待头显授权"))
        var choosing = base
        choosing.usbHint = "检测到多台 USB 头显，请在「我的设备」选择一台头显。"
        precondition(DeviceFlowModel.state(choosing).step(.usb).status == "待选择头显")
        precondition(flow.step(.usb).usbDebuggingStatus == "USB 调试待授权")
        precondition(flow.step(.usb).headset.contains("允许这台电脑调试"))
        precondition(!flow.step(.pair).isEnabled)

        var unknownDebugging = base
        unknownDebugging.usbHint = ""
        unknownDebugging.usbDebuggingEnabled = nil
        unknownDebugging.model = "PICO Space Pro"
        flow = DeviceFlowModel.state(unknownDebugging)
        precondition(flow.step(.usb).usbDebuggingStatus == "USB 调试状态未知")
        precondition(flow.step(.usb).headset.contains("设置 → 系统 → 关于本机"))
        precondition(flow.step(.usb).headset.contains("软件版本号"))
        precondition(flow.step(.usb).headset.contains("7 次"))

        var debuggingOff = base
        debuggingOff.ready = true
        debuggingOff.usbHint = ""
        debuggingOff.usbDebuggingEnabled = false
        debuggingOff.model = "PICO Space Pro"
        flow = DeviceFlowModel.state(debuggingOff)
        precondition(flow.step(.usb).usbDebuggingStatus == "USB 调试未开启")
        precondition(flow.step(.usb).headset.contains("设置 → 系统 → 关于本机"))
        precondition(flow.step(.usb).headset.contains("软件版本号"))
        precondition(flow.step(.usb).headset.contains("7 次"))

        var quest = debuggingOff
        quest.model = "Quest 3"
        flow = DeviceFlowModel.state(quest)
        precondition(flow.step(.usb).headset.contains("Meta Horizon"))
        precondition(flow.step(.usb).headset.contains("开发者模式"))
        precondition(flow.step(.usb).headset.contains("设置 → 开发者"))
        precondition(flow.step(.usb).headset.contains("MTP Notification"))
        precondition(!flow.step(.usb).headset.contains("设置 → 系统 → 开发者"))

        let root = URL(fileURLWithPath: #filePath)
            .deletingLastPathComponent().deletingLastPathComponent()
        let assistant = try String(contentsOf: root.appendingPathComponent("Assistant.swift"), encoding: .utf8)
        let build = try String(contentsOf: root.appendingPathComponent("build.sh"), encoding: .utf8)
        precondition(assistant.contains("let flow = DeviceFlowModel.state(input)"))
        precondition(assistant.contains("ForEach(flow.steps)"))
        let advanced = assistant.components(separatedBy: "if advancedExpanded {").last!
            .components(separatedBy: "KeepHeadsetAwake(").first!
        precondition(!advanced.contains("头显无线调试："))
        precondition(advanced.components(separatedBy: "DeviceRowLabel(title:").dropFirst().first?.hasPrefix("\"无线地址\"") == true)
        precondition(assistant.contains("@State private var expanded = false"))
        precondition(assistant.contains("expanded ? step.desktop : step.briefDesktop"))
        precondition(assistant.contains("expanded ? step.headset : step.briefHeadset"))
        precondition(assistant.contains("按五步操作") && assistant.contains("第 3 步请打开头显助手"))
        precondition(assistant.contains("directWirelessReady: status?.wirelessReady"))
        precondition(assistant.contains("instruction(label:\"电脑端\""))
        precondition(assistant.contains("instruction(label:\"头显端\""))
        precondition(assistant.contains("step.usbDebuggingStatus"))
        precondition(!assistant.contains("private func pairDetail("))
        precondition(!assistant.contains("private func autoDetail("))
        precondition(!assistant.contains("立即开启"))
        for action in ["允许 USB 调试", "同意配对", "开启无线调试", "连上 Wi-Fi 时自动开启无线调试"] {
            for control in ["DeskAction","Button","addAction"] {
                precondition(!assistant.contains(control + "(\"" + action + "\""))
            }
        }
        precondition(!assistant.contains("model.perform(\"enable\")"))
        precondition(!assistant.contains("autoSetupToken"))
        precondition(!assistant.contains("firstAutoSetupOffer"))
        precondition(build.contains("Assistant,DeviceFlow,DirectLink"))
    }
}
