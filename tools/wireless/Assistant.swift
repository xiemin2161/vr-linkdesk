import QuickLook
import Combine
import AppKit
import AVFoundation
import CoreAudio
import CryptoKit
import Network
import OSLog
import Security
import ServiceManagement
import SwiftUI
import UniformTypeIdentifiers
import Vision

private enum NetworkSettings {
    static let bundle = "com.apple.systempreferences"
    static func navigate() -> Bool {
        func value(_ node:AXUIElement,_ key:String)->AnyObject? {
            var result:CFTypeRef?
            guard AXUIElementCopyAttributeValue(node,key as CFString,&result) == .success else { return nil }
            return result
        }
        func find(_ node:AXUIElement,_ depth:Int) -> AXUIElement? {
            guard depth < 12 else { return nil }
            if let id = value(node,"AXIdentifier") as? String,
               ["本地网络_Navigator","Local Network_Navigator","區域網路_Navigator","本機網路_Navigator"].contains(String(id.prefix(while:{$0 != ","}))),
               value(node,"AXRole") as? String == "AXButton" { return node }
            for child in value(node,"AXChildren") as? [AXUIElement] ?? [] {
                if let button = find(child,depth+1) { return button }
            }
            return nil
        }
        var pressed = false
        for _ in 0..<18 {
            Thread.sleep(forTimeInterval:0.2)
            guard let app = NSRunningApplication.runningApplications(withBundleIdentifier:bundle).first, app.isActive else {
                if pressed { return false }
                continue
            }
            let root = AXUIElementCreateApplication(app.processIdentifier)
            AXUIElementSetMessagingTimeout(root,0.4)
            guard let window = (value(root,"AXWindows") as? [AXUIElement])?.first,
                  let title = value(window,"AXTitle") as? String else { continue }
            if ["本地网络","Local Network","區域網路","本機網路"].contains(title) { return true }
            if !pressed, ["隐私与安全","隐私与安全性","Privacy & Security","隱私權與安全性"].contains(title),
               let button = find(window,0), app.isActive {
                pressed = AXUIElementPerformAction(button,"AXPress" as CFString) == .success
            }
        }
        return false
    }
}

struct ConnectionLogStep: Decodable {
    let stage, state, code, message, action: String

    var observationKey: String {
        // Keep transient retry/backoff observations out of the polling key.
        code != "AUTO_DIAGNOSTIC" && TaskRecordEvent.diagnosticCodes.contains(code) ? code + ":" + message : code
    }
}

enum CompanionVersionCheck:String {
    case current, available, newer, missing

    var message:String {
        switch self {
        case .current: return "头显助手版本与当前客户端版本一致"
        case .available: return "发现新版头显助手，请点击上箭头更新。"
        case .newer: return "头显助手版本更高，请升级电脑客户端。"
        case .missing: return "未找到头显助手，请连接 USB 并重新配对。"
        }
    }
}

struct CompanionConnection: Equatable {
    let token: String
    let transport: String
}

struct Link: Decodable {
    var companionVersion:String?

    func assistantVersion(_ status:DirectSession.Status?) -> String? {
        guard wifiPairingRevoked != true, status?.paired != false, status?.awaitingConfirmation != true else { return nil }
        func valid(_ value:String?) -> String? {
            guard let value, value.range(of:#"^[0-9]{1,3}(?:\.[0-9]{1,3}){2}$"#,options:.regularExpression) != nil else { return nil }
            return value
        }
        if let paired = status?.headsetToken, !paired.isEmpty {
            guard target == nil || target == paired, !usb || autoToken == nil || autoToken == paired else { return nil }
            if status?.online == true, let version = valid(status?.companionVersion) { return version }
            return companionCheckToken == paired ? valid(companionVersion) : nil
        }
        return pairingVerified == true && companionCheckToken != nil ? valid(companionVersion) : nil
    }
    func verifiedWiFi(for expected:String?) -> Bool {
        guard let expected, !expected.isEmpty else { return false }
        return wifiConnected && target == expected && pairingVerified == true &&
            wifiVerificationPending != true && wifiPairingRevoked != true
    }
    var deviceIdentity: [String:String]?
    var usbChoices: [[String:String]]?
    var connectionLog: [ConnectionLogStep]?
    var usb = false, online = false, listening = false, endpoint = "", live = false, enrolled = false, updated = 0.0
    var model = "", image = ""
    var token: String?, vendor: String?, hint: String?, usbHint: String?, mode: String?
    var autoEnabled: Bool?, autoAvailable: Bool?, autoOffer: Bool?, autoActive: Bool?, autoPending: Bool?, pairingVerified: Bool?
    var autoPaused: Bool?
    var headsetWifiEnabled: Bool?
    var headsetWirelessReady: Bool?
    var wirelessPrepared: Bool?
    var usbDebuggingEnabled: Bool?
    func refreshFailure(op: String, quiet: Bool) -> String? {
        guard op == "status", !quiet, let step = connectionLog?.first(where: { $0.state == "failed" }) else { return nil }
        let detail = [step.message, step.action].filter { !$0.isEmpty }.joined(separator:" ")
        return detail.isEmpty ? "连接检查失败，请查看日志。" : detail
    }
    var wifiVerificationPending: Bool?
    var wifiPairingRevoked: Bool?
    var communityAvailable: Bool?
    var autoToken: String?
    var usbSession: String?
    var companionState: String?
    var companionRunning: Bool?
    var target: String? { (online || usb) && token?.isEmpty == false ? token : nil }
    var usbConnected: Bool { usb && target != nil }
    var usbHelp: String { usb ? "USB 调试已授权。" : usbHint ?? "使用 USB 数据线连接头显。" }
    var wifiConnected: Bool { online && target != nil }
    var companionCheckToken: String? {
        guard wifiPairingRevoked != true else { return nil }
        if usb {
            let connected = autoToken?.isEmpty == false ? autoToken : target
            guard let connected, target == nil || target == connected else { return nil }
            return connected
        }
        guard wifiConnected, enrolled, pairingVerified == true,
              wifiVerificationPending != true else { return nil }
        return target
    }
    var companionConnection: CompanionConnection? {
        guard let token = companionCheckToken else { return nil }
        return CompanionConnection(token:token,transport:usb ? "usb:" + (usbSession ?? "") : "wifi:" + endpoint)
    }
    func companionTarget(_ status:DirectSession.Status?) -> String? {
        guard let target = companionCheckToken, status?.awaitingConfirmation != true else { return nil }
        if let peer = status?.headsetToken, !peer.isEmpty, peer != target { return nil }
        return target
    }
    func companionConnected(_ status:DirectSession.Status?) -> Bool {
        guard let target = companionTarget(status) else { return false }
        return companionRunning == true || (status?.verifiedHeadsetToken == target &&
            (status?.online == true || (usb && companionRunning == nil && status?.usbPairingVerified == true)))
    }
    var canConnect: Bool { wifiPairingRevoked != true && (usb ? live : enrolled && !endpoint.isEmpty) }
    var title: String {
        if usbConnected { return "USB 已连接" }
        return wifiConnected ? "Wi-Fi 已连接" : "未连接"
    }
}

extension Link {
    private func matchedWirelessStatus(_ status: DirectSession.Status?) -> DirectSession.Status? {
        target != nil && wifiPairingRevoked != true && status?.online == true
            && status?.awaitingConfirmation != true && status?.verifiedHeadsetToken == target ? status : nil
    }

    func headsetWirelessEnabled(_ status: DirectSession.Status?) -> Bool? {
        if matchedWirelessStatus(status)?.wirelessReady == true { return true }
        return headsetWifiEnabled ?? matchedWirelessStatus(status)?.wirelessEnabled
    }

    func headsetWirelessReadyForConnect(_ status: DirectSession.Status?) -> Bool {
        guard wifiPairingRevoked != true else { return false }
        let matched = matchedWirelessStatus(status)
        let directReady = matched?.wirelessReady == true
        guard headsetWirelessEnabled(status) == true else { return false }
        if let ready = headsetWirelessReady { return ready || directReady }
        if matched?.wirelessReady == nil {
            return matched?.online == true && matched?.wirelessEnabled == true
        }
        return directReady
    }

    func headsetWirelessLabel(_ status: DirectSession.Status?) -> String {
        let enabled = headsetWirelessEnabled(status)
        if enabled == true { return headsetWirelessReadyForConnect(status) ? "已开启" : "正在开启" }
        return enabled == false ? "未开启" : "状态未知"
    }

    func headsetWirelessHint(_ status: DirectSession.Status?) -> String {
        let matched = matchedWirelessStatus(status)
        func label(_ value: Bool?) -> String { value.map { $0 ? "已开启" : "已关闭" } ?? "未知" }
        let enabled = headsetWirelessEnabled(status)
        let automatic = matched?.wirelessSupported == false ? "不支持" : label(matched?.wirelessAutomatic)
        let enabledLabel = enabled == true && !headsetWirelessReadyForConnect(status) ? "正在开启" : label(enabled)
        return "头显无线调试：\(enabledLabel)，头显后台保持：\(automatic)"
    }

    func headsetWirelessGuidance(_ status: DirectSession.Status?) -> String {
        if wifiPairingRevoked == true { return "配对已撤销，请在头显端重新确认配对" }
        if wifiConnected { return "无线调试已连接" }
        if headsetWirelessReadyForConnect(status) { return "头显无线调试：已开启" }
        switch headsetWirelessEnabled(status) {
        case true?: return "头显无线调试正在开启，请等待显示「已开启」"
        case false?: return "头显端未开启，请先在头显助手点击「开启无线调试」"
        default: return "头显无线调试状态未知，请先在头显端确认"
        }
    }

    func wifiConnectionAllowed(_ status: DirectSession.Status?) -> Bool {
        guard wifiPairingRevoked != true else { return false }
        return wifiConnected || (canConnect && headsetWirelessReadyForConnect(status))
    }

    func wifiConnectionHint(_ status: DirectSession.Status?) -> String {
        if wifiPairingRevoked == true { return hint ?? "请在头显端重新配对后再连接。" }
        if wifiConnected { return "断开本机的 Wi-Fi 调试连接。" }
        if headsetWirelessReadyForConnect(status) {
            return canConnect ? "头显无线调试已开启，点击连接本机。" :
                "头显无线调试已开启，请先通过 USB 完成配对并连接同一 Wi-Fi。"
        }
        switch headsetWirelessEnabled(status) {
        case true?: return "头显无线调试正在开启，请等待头显显示「已开启」后再连接。"
        case false?: return "请先在头显助手点击「开启无线调试」，确认无线调试已开启后再连接。"
        default: return "请先在头显端确认无线调试已开启，再点击连接。"
        }
    }

    var flowPrepared: Bool {
        wirelessPrepared == true || headsetWirelessReady == true || autoEnabled == true
    }
}

private func focusQRCode(_ image:NSImage) -> NSImage? {
    var proposed = CGRect.zero
    guard let cgImage = image.cgImage(forProposedRect:&proposed,context:nil,hints:nil) else { return nil }
    // A small code at the edge of a wide headset frame can be lost during downsampling.
    func detect(in frame: CGImage) -> CGRect? {
        let request = VNDetectBarcodesRequest()
        request.symbologies = [.qr]
        guard (try? VNImageRequestHandler(cgImage:frame,options:[:]).perform([request])) != nil else { return nil }
        return request.results?.max(by:{ $0.boundingBox.width * $0.boundingBox.height < $1.boundingBox.width * $1.boundingBox.height })?.boundingBox
    }
    func locate() -> CGRect? {
        if let full = detect(in:cgImage) { return full }
        let w = CGFloat(cgImage.width), h = CGFloat(cgImage.height)
        guard max(w,h) > 1200 else { return nil }
        var best: CGRect?
        for x in [CGFloat(0), 0.4] {
            for y in [CGFloat(0), 0.4] {
                let area = CGRect(x:x*w,y:y*h,width:w*0.6,height:h*0.6).integral
                guard let tile = cgImage.cropping(to:area), let box = detect(in:tile) else { continue }
                let candidate = CGRect(x:(area.minX + box.minX*area.width)/w,
                                       y:1 - (area.minY + (1-box.minY)*area.height)/h,
                                       width:box.width*area.width/w,height:box.height*area.height/h)
                if let old = best, old.width*old.height >= candidate.width*candidate.height { continue }
                best = candidate
            }
        }
        return best
    }
    guard let bounds = locate() else { return nil }
    let width = CGFloat(cgImage.width), height = CGFloat(cgImage.height)
    let rect = CGRect(x:bounds.minX * width,
                      y:(1 - bounds.maxY) * height,
                      width:bounds.width * width,
                      height:bounds.height * height)
    let padding = max(rect.width,rect.height) * 0.22
    let crop = rect.insetBy(dx:-padding,dy:-padding).intersection(CGRect(x:0,y:0,width:width,height:height))
    guard let cropped = cgImage.cropping(to:crop) else { return nil }
    return NSImage(cgImage:cropped,size:NSSize(width:520,height:520))
}

struct DeviceInfo: Decodable {
    let token: String, battery: Int, charging: Bool, used: Double, total: Double
}

struct StorageTarget: Decodable, Identifiable, Hashable {
    let id: String, name: String, root: String, kind: String, installLocation: Int
}

struct InstalledApp: Decodable {
    let package: String, name: String, icon: String
    let size: Int64
    let usageSize: Int64?
    let cacheSize: Int64?
    let cacheBlocked: String?
    var title: String { name.isEmpty ? package : name }
    var hasSystemUsage: Bool { (usageSize ?? -1) >= 0 }
    var displaySize: Int64 { hasSystemUsage ? (usageSize ?? size) : size }
    var sizeLabel: String {
        displaySize < 0 ? "大小未知" : ByteCountFormatter.string(fromByteCount:displaySize,countStyle:.file)
    }
    var cacheIssue: String? {
        if let cacheBlocked, !cacheBlocked.isEmpty { return cacheBlocked }
        guard let cacheSize, cacheSize >= 0 else { return "缓存大小不可用" }
        return cacheSize == 0 ? "暂无缓存" : nil
    }
}

struct Job: Identifiable {
    let id = UUID()
    let url: URL, token: String
    let original: Bool
    let storage: String
    var percent = 0, message = "等待安装"
    var waitingFor: URL?
    var stamp: String?
    var deadline: Date?
    var size: String {
        guard let bytes = try? url.resourceValues(forKeys:[.fileSizeKey]).fileSize, !url.hasDirectoryPath else { return "应用文件夹" }
        return ByteCountFormatter.string(fromByteCount:Int64(bytes),countStyle:.file)
    }
}

struct RecordedApplication: Codable, Equatable {
    let package: String
    var name: String
    var icon: String

    var valid: Bool {
        guard package.utf8.count <= 255,
              package.range(of:#"^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z][A-Za-z0-9_]*)+$"#,options:.regularExpression) != nil,
              name.count <= 120, !name.unicodeScalars.contains(where:{ CharacterSet.controlCharacters.contains($0) }),
              icon.utf8.count <= 65536 else { return false }
        if icon.isEmpty { return true }
        guard let bytes = Data(base64Encoded:icon), bytes.count >= 33,
              Array(bytes.prefix(8)) == [137,80,78,71,13,10,26,10],
              Array(bytes[8..<12]) == [0,0,0,13],
              Array(bytes[12..<16]) == [73,72,68,82] else { return false }
        let width = bytes[16..<20].reduce(0) { ($0 << 8) | Int($1) }
        let height = bytes[20..<24].reduce(0) { ($0 << 8) | Int($1) }
        return (1...128).contains(width) && (1...128).contains(height)
    }

    func fillingMissing(from other: RecordedApplication?) -> RecordedApplication {
        guard let other, other.package == package else { return self }
        return RecordedApplication(package:package,name:name.isEmpty ? other.name : name,icon:icon.isEmpty ? other.icon : icon)
    }
}

struct TaskRecordEvent: Codable {
    let id, taskId, category, task, stage, state, code, message, action: String
    let at, startedAt: Double
    let elapsedMs: Int
    let terminal: Bool
    var application: RecordedApplication? = nil

    static func precedes(_ left: Self, _ right: Self) -> Bool {
        if left.at != right.at { return left.at < right.at }
        return !left.terminal && right.terminal
    }

    static let diagnosticCodes: Set<String> = ["USB_DIAGNOSTIC", "PAIR_DIAGNOSTIC", "WIFI_DIAGNOSTIC",
                                               "SETUP_DIAGNOSTIC", "AUTO_DIAGNOSTIC"]
    private var safeSummary: Bool {
        guard Self.diagnosticCodes.contains(code), state == "recorded", stage.hasSuffix("诊断"),
              message.count <= 1024, message.hasPrefix("识别版本 101；") else { return false }
        // Only fixed model tokens may contain Latin letters. Never copy raw ADB fields.
        let models = #"(?<=[ ；])(?:B3110|A8110|A8G10|A9210|A7H10(?:EYE)?|PICO4(?:PRO|ULTRA|ENTERPRISE|ULTRAENTERPRISE|E)?|NEO3|QUEST(?:2|3S?|PRO)?)(?=[ ；]|\z)"#
        let summary = message.replacingOccurrences(of:models,with:"",options:.regularExpression)
        return summary.range(of:#"[^一-鿿0-9 ；：、]|[0-9]{5}"#,options:.regularExpression) == nil
    }

    static func diagnosticText(_ events:[Self]) -> String {
        let version = Bundle.main.object(forInfoDictionaryKey:"CFBundleShortVersionString") as? String ?? "开发版"
        return (["VR LinkDesk \(version) · macOS"] + events.filter(\.safe).map(\.diagnosticLine)).joined(separator:"\n")
    }

    var diagnosticLine: String {
        let labels = ["succeeded":"成功","failed":"失败","running":"进行中","cancelled":"已取消","recorded":"记录"]
        let publicCode = code.range(of:#"^[A-Z]{2,16}(?:_{1,2}[A-Z]{2,24}){1,8}$"#,options:.regularExpression) == nil ? "过程记录" : code
        let line = "\(labels[state] ?? "记录")　\(publicCode)　\(elapsedMs) 毫秒"
        return safeSummary ? line + "　" + message : line
    }

    var connectionTopic: String? {
        let key = code.hasPrefix("HEADSET_") ? String(code.dropFirst(8)).components(separatedBy:"__")[0] : code
        if key == "WIRELESS_DISCONNECT" || key == "AUTO_PAUSED" { return "Wi-Fi" }
        if key == "SETUP_DIAGNOSTIC" { return "无线调试" }
        let prefixes = [("PAIR", "配对"), ("UNPAIR", "配对"),
                        ("WIFI_AUTO_", "自动重连"), ("AUTO_", "自动重连"), ("WIFI_PREPARE", "配对"),
                        ("WIRELESS_", "无线调试"), ("ASSISTANT_", "助手"), ("COMPANION_", "助手"),
                        ("AWAKE_", "助手"), ("COMPUTER_", "配对"), ("USB_", "USB"), ("WIFI_", "Wi-Fi")]
        return prefixes.first { key.hasPrefix($0.0) }?.1
    }

    var safe: Bool {
        let categories = ["连接与配对", "头显日志", "应用管理", "文件管理", "空间管理", "截图与录制", "截图、录屏与投屏", "更新与设置", "其他"]
        let fields = [task, stage, action]
        let sensitive = #"(?i)(https?://|(?:[a-z]:\\\\)|/(?:Users|Volumes|home|data|sdcard)/|\b(?:\d{1,3}\.){3}\d{1,3}\b|\b[a-f0-9]{48,}\b|(?:[a-f0-9]{2}[:-]){5}[a-f0-9]{2})"#
        return id.range(of:#"^[0-9a-f]{32}$"#,options:.regularExpression) != nil &&
            taskId.range(of:#"^[0-9a-f]{32}$"#,options:.regularExpression) != nil &&
            categories.contains(category) && ["running","succeeded","failed","cancelled","recorded"].contains(state) &&
            code.range(of:#"^[A-Z0-9_]{1,64}$"#,options:.regularExpression) != nil &&
            (Self.diagnosticCodes.contains(code) ? safeSummary :
                (message.count <= 240 && message.range(of:sensitive,options:.regularExpression) == nil)) &&
            fields.allSatisfy { $0.count <= 240 && $0.range(of:sensitive,options:.regularExpression) == nil } &&
            at.isFinite && startedAt.isFinite && at >= startedAt && elapsedMs >= 0 &&
            (application?.valid ?? true)
    }
}

struct Record: Codable, Identifiable {
    let id: UUID, date: Date, name: String
    var result: String
    var category: String? = nil
    var taskId: String? = nil
    var events: [TaskRecordEvent]? = nil
    var application: RecordedApplication? = nil
    var logOutcome: String {
        if let last = events?.last { return last.terminal ? last.state : "running" }
        if result.contains("取消") { return "cancelled" }
        if result.contains("失败") || result.contains("错误") || result.contains("未完成") { return "failed" }
        return ["成功","完成","已卸载"].contains(where:result.contains) ? "succeeded" : "failed"
    }

    var recordCategory: String { category == "截图与录制" ? "截图、录屏与投屏" : category ?? "应用管理" }
    var connectionTopic: String? {
        guard ["连接与配对", "头显日志"].contains(recordCategory) else { return nil }
        let rows = (events ?? []).reversed()
        for row in rows where row.state == "failed" && !row.code.hasSuffix("NEEDS_ATTENTION") {
            if let topic = row.connectionTopic { return topic }
        }
        let names = [("自动重连", ["自动重连"]),
                     ("配对", ["配对", "准备头显无线调试", "准备无线调试", "电脑名称"]),
                     ("助手", ["助手", "连接电脑", "停止连接重试", "保持头显唤醒"]),
                     ("无线调试", ["无线调试", "自动开启", "开发者设置"]),
                     ("Wi-Fi", ["Wi-Fi", "断开无线连接"]), ("USB", ["USB"])]
        for (topic, hints) in names where hints.contains(where: { name.contains($0) }) { return topic }
        // A diagnostic is supporting evidence, not the operation's destination.
        return rows.lazy.filter { !TaskRecordEvent.diagnosticCodes.contains($0.code) }
            .compactMap(\.connectionTopic).first ?? rows.lazy.compactMap(\.connectionTopic).first
    }
    var failureSummary: String? {
        guard logOutcome == "failed", let events else { return nil }
        let failed = events.last { $0.state == "failed" && $0.code != "TASK_FAILED" && $0.safe }
        guard let detail = failed ?? events.last, detail.safe else { return nil }
        if detail.code == "TASK_FAILED", let attempted = events.last(where: { $0.state == "running" && $0.code != "TASK_STARTED" && $0.safe }) {
            return "未完成 · " + attempted.stage
        }
        return [detail.stage,detail.message].filter { !$0.isEmpty }.joined(separator:" · ")
    }
}

struct NativeTaskRecord {
    let id = UUID().uuidString.replacingOccurrences(of:"-",with:"").lowercased()
    let startedAt = Date().timeIntervalSince1970
    let category, title: String

    var inbox: URL? { TaskEventInbox.directory?.appendingPathComponent(id,isDirectory:true) }

    func detail(_ event:TaskRecordEvent) -> TaskRecordEvent? {
        // A manual operation can also finish a previously waiting auto-reconnect task.
        // Only the command's own stages belong to the manual verification task.
        guard ["连接 Wi-Fi","断开 Wi-Fi","菜单 · 连接 Wi-Fi","菜单 · 断开 Wi-Fi"].contains(event.task) else { return event }
        guard event.safe, event.code != "TASK_STARTED", !event.terminal || event.state == "failed" else { return nil }
        return TaskRecordEvent(id:event.id,taskId:id,category:category,task:title,stage:event.stage,
            state:event.state,code:event.code,message:event.message,action:event.action,
            at:max(startedAt,event.at),startedAt:startedAt,
            elapsedMs:max(0,Int((event.at-startedAt)*1000)),terminal:false)
    }
}

enum AudioInputPolicy {
    static func enabled(explicit:Bool?, lockedUID:String?, monitoring:Bool, protection:Bool, reconnect:Bool) -> Bool {
        explicit ?? ((lockedUID?.isEmpty == false) || monitoring || protection || reconnect)
    }
}

enum TaskRecordStore {
    static func backfill(_ history:inout [Record], from snapshots:[RecordedApplication]) -> Bool {
        var known: [String:RecordedApplication] = [:]
        for app in snapshots + history.compactMap(\.application) where app.valid {
            if let previous = known[app.package] { known[app.package] = previous.fillingMissing(from:app) }
            else { known[app.package] = app }
        }
        var changed = false
        for index in history.indices where history[index].recordCategory == "应用管理" {
            let package = history[index].application?.package ?? history[index].name
            guard let knownApp = known[package] else { continue }
            let merged = history[index].application?.fillingMissing(from:knownApp) ?? knownApp
            if history[index].application != merged { history[index].application = merged; changed = true }
        }
        return changed
    }

    static func merge(_ incoming:[TaskRecordEvent], into history:inout [Record]) -> Bool {
        var changed = false
        for event in incoming.sorted(by:TaskRecordEvent.precedes) where event.safe {
            if let index = history.firstIndex(where:{ $0.taskId == event.taskId }) {
                var record = history.remove(at:index)
                var events = record.events ?? []
                guard !events.contains(where:{ $0.id == event.id }) else { history.insert(record,at:index); continue }
                if let final = events.first(where: \.terminal), event.terminal || event.at > final.at {
                    history.insert(record,at:index)
                    continue
                }
                if event.terminal { events.removeAll { $0.at > event.at } }
                events.append(event)
                events.sort(by:TaskRecordEvent.precedes)
                record.events = Array(events.suffix(80))
                if let newest = events.reversed().compactMap(\.application).first {
                    let earlier = events.reversed().compactMap(\.application).dropFirst()
                    record.application = earlier.reduce(newest) { $0.fillingMissing(from:$1) }.fillingMissing(from:record.application)
                }
                record.result = events.last?.message ?? event.message
                history.insert(record,at:0)
            } else {
                var record = Record(id:UUID(),date:Date(timeIntervalSince1970:event.startedAt),name:event.task,result:event.message)
                record.category = event.category
                record.taskId = event.taskId
                record.events = [event]
                record.application = event.application
                history.insert(record,at:0)
            }
            changed = true
        }
        if changed { history = Array(history.prefix(100)); _ = backfill(&history,from:[]) }
        return changed
    }
}

enum TaskEventInbox {
    static let directory: URL? = {
        let url = FileManager.default.temporaryDirectory.appendingPathComponent("VRLinkDesk-events-" + UUID().uuidString, isDirectory:true)
        do {
            try FileManager.default.createDirectory(at:url,withIntermediateDirectories:false,
                attributes:[.posixPermissions:0o700])
            return url
        } catch { return nil }
    }()
}

struct CleanupItem: Decodable, Identifiable {
    let id,name,path,kind,reason:String
    let size:Int64
    let safe,canClean:Bool
}
struct CleanupReport: Decodable {
    let items,trash:[CleanupItem]
    let history,protected:[String]
    let autoScan,autoClean:Bool
    let warning,message:String
    let total,free:Int64
    let scanned:Bool?, cleanedBytes:Int64?, cleanedCount:Int?
    let totalCleanedBytes:Int64?, totalCleanedCount:Int?
    let cleanedApps:Int?, totalCleanedApps:Int?
    let cacheStatus:String?, unverified:Bool?
}

private struct UpdateError: LocalizedError {
    let reason: String
    init(_ reason:String) { self.reason = reason }
    var errorDescription: String? { reason }
}

private struct UpdateHandoffBlocked: LocalizedError {
    let reason:String
    var errorDescription:String? { reason }
}

struct MicrophoneDevice: Identifiable, Hashable {
    let id: AudioDeviceID
    let name: String
    let key: String
}

enum MicrophoneRecovery {
    private static let logger = Logger(subsystem: "com.picoforge.wireless", category: "microphone")


    static func devices() -> [MicrophoneDevice] {
        guard let ids = try? deviceIDs() else { return [] }
        return ids.compactMap { id in
            let name = name(of:id)
            guard inputChannels(id) > 0, !name.isEmpty, let uid = uid(id) else { return nil }
            return MicrophoneDevice(id:id,name:name,key:uid)
        }
    }

    static func restoreDefault(id: AudioDeviceID,report:AudioChangeReport) throws -> String {
        let device = id
        guard isAlive(device), inputChannels(device) > 0 else {
            throw UpdateError("麦克风恢复失败，请检查输入设备和语音应用")
        }
        try setDefaultInput(device,report:report)
        guard defaultInput() == device, isAlive(device) else { throw UpdateError("无法确认默认输入设备，请检查系统声音设置") }
        guard muted(device) == false, let level = volume(device), level > 0 else {
            return "默认输入已设置，保留原音量和静音状态"
        }
        do { try refreshInputGain(device,report:report) }
        catch {
            if report.hasChanges { report.record("gain-refresh","",to:"音量刷新未完成，请检查当前输入音量。") }
            throw UpdateError("默认输入已设置，音量刷新未完成，请检查输入音量")
        }
        return "默认输入已设置，请讲话检查电平"
    }

    private static func address(_ selector: AudioObjectPropertySelector, scope: AudioObjectPropertyScope = kAudioObjectPropertyScopeGlobal,
                                element: AudioObjectPropertyElement = kAudioObjectPropertyElementMain) -> AudioObjectPropertyAddress {
        AudioObjectPropertyAddress(mSelector:selector,mScope:scope,mElement:element)
    }

    private static func deviceIDs() throws -> [AudioDeviceID] {
        var address = address(kAudioHardwarePropertyDevices)
        var size: UInt32 = 0
        var status = AudioObjectGetPropertyDataSize(AudioObjectID(kAudioObjectSystemObject), &address, 0, nil, &size)
        guard status == noErr else { throw UpdateError("无法枚举麦克风设备") }
        var ids = Array(repeating: AudioDeviceID(0), count: Int(size) / MemoryLayout<AudioDeviceID>.stride)
        status = AudioObjectGetPropertyData(AudioObjectID(kAudioObjectSystemObject), &address, 0, nil, &size, &ids)
        guard status == noErr else { throw UpdateError("无法枚举麦克风设备") }
        return ids
    }

    private static func name(of device: AudioDeviceID) -> String {
        var value: Unmanaged<CFString>?
        var size = UInt32(MemoryLayout<CFString?>.size)
        var property = address(kAudioObjectPropertyName)
        guard AudioObjectGetPropertyData(device, &property, 0, nil, &size, &value) == noErr,
              let value else { return "" }
        return value.takeUnretainedValue() as String
    }

    private static func defaultInput() -> AudioDeviceID {
        var value = AudioDeviceID(0)
        var size = UInt32(MemoryLayout<AudioDeviceID>.size)
        var property = address(kAudioHardwarePropertyDefaultInputDevice)
        guard AudioObjectGetPropertyData(AudioObjectID(kAudioObjectSystemObject), &property, 0, nil, &size, &value) == noErr else { return 0 }
        return value
    }

    static func uid(_ id:AudioDeviceID) -> String? {
        var value:Unmanaged<CFString>?
        var size = UInt32(MemoryLayout<CFString?>.size)
        var property = address(kAudioDevicePropertyDeviceUID)
        guard AudioObjectGetPropertyData(id,&property,0,nil,&size,&value) == noErr else { return nil }
        return value?.takeRetainedValue() as String?
    }
    static func current(_ item:MicrophoneDevice) -> Bool {
        defaultInput() == item.id && uid(item.id) == item.key && isAlive(item.id)
    }
    static func muted(_ id:AudioDeviceID) -> Bool? {
        var v:UInt32 = 0, size:UInt32 = 4
        var prop = address(kAudioDevicePropertyMute,scope:kAudioDevicePropertyScopeInput)
        guard AudioObjectGetPropertyData(id,&prop,0,nil,&size,&v) == noErr else { return nil }
        return v != 0
    }
    static func unmute(_ device:MicrophoneDevice) -> Bool {
        guard uid(device.id) == device.key, isAlive(device.id) else { return false }
        var off:UInt32 = 0
        var prop = address(kAudioDevicePropertyMute,scope:kAudioDevicePropertyScopeInput)
        return AudioObjectSetPropertyData(device.id,&prop,0,nil,4,&off) == noErr
    }
    static func volume(_ id:AudioDeviceID) -> Float32? {
        var v:Float32 = 0
        var size:UInt32 = 4
        var prop = address(kAudioDevicePropertyVolumeScalar,scope:kAudioDevicePropertyScopeInput)
        guard AudioObjectGetPropertyData(id,&prop,0,nil,&size,&v) == noErr else { return nil }
        return v
    }
    static func setVolume(id: AudioDeviceID, value: Float32, report:AudioChangeReport) -> Bool {
        var v = min(1,max(0,value))
        let before = volume(id)
        if before == v { return true }
        var prop = address(kAudioDevicePropertyVolumeScalar,scope:kAudioDevicePropertyScopeInput)
        guard AudioObjectSetPropertyData(id,&prop,0,nil,4,&v) == noErr else { return false }
        if let before, let after = volume(id), before.isFinite, after.isFinite, abs(after-v) < 0.01,
           abs(before-after) > 0.00001 {
            report.record("volume:\(id)","\(name(of:id)) 输入音量",from:AudioChange.percent(before),
                          to:AudioChange.percent(after))
        }
        return true
    }

    static func enforceInput(_ device:MicrophoneDevice) throws {
        guard uid(device.id) == device.key, isAlive(device.id), inputChannels(device.id) > 0 else {
            throw UpdateError("锁定的输入设备不可用")
        }
        if defaultInput() != device.id { try setDefaultInput(device.id,report:AudioChangeReport()) }
    }

    private static func setDefaultInput(_ device: AudioDeviceID,report:AudioChangeReport) throws {
        let previous = defaultInput()
        if previous == device { return }
        let previousName = name(of:previous)
        let targetName = name(of:device)
        var value = device
        var property = address(kAudioHardwarePropertyDefaultInputDevice)
        let status = AudioObjectSetPropertyData(AudioObjectID(kAudioObjectSystemObject), &property, 0, nil,
                                                UInt32(MemoryLayout<AudioDeviceID>.size), &value)
        guard status == noErr else {
            logger.error("setting default input failed: \(status, privacy: .public)")
            throw UpdateError("麦克风恢复失败，请检查输入设备和语音应用")
        }
        for _ in 0..<10 where defaultInput() != device { usleep(30_000) }
        guard defaultInput() == device else { throw UpdateError("无法确认默认输入设备，请检查系统声音设置") }
        let namesMatch = !previousName.isEmpty && previousName == targetName
        let before = previousName.isEmpty ? "未识别" : namesMatch ? "\(previousName)（\(previous)）" : previousName
        let after = targetName.isEmpty ? "设备 \(device)" : namesMatch ? "\(targetName)（\(device)）" : targetName
        report.record("default-input","默认输入",from:before,to:after)
    }

    private static func isAlive(_ device: AudioDeviceID) -> Bool {
        var value: UInt32 = 0
        var size = UInt32(MemoryLayout<UInt32>.size)
        var property = address(kAudioDevicePropertyDeviceIsAlive)
        guard AudioObjectGetPropertyData(device, &property, 0, nil, &size, &value) == noErr else { return false }
        return value != 0
    }

    private static func inputChannels(_ device: AudioDeviceID) -> Int {
        var size: UInt32 = 0
        var property = address(kAudioDevicePropertyStreamConfiguration, scope:kAudioDevicePropertyScopeInput)
        guard AudioObjectGetPropertyDataSize(device, &property, 0, nil, &size) == noErr else { return 0 }
        let raw = UnsafeMutableRawPointer.allocate(byteCount:Int(size),alignment:MemoryLayout<AudioBufferList>.alignment)
        defer { raw.deallocate() }
        guard AudioObjectGetPropertyData(device, &property, 0, nil, &size, raw) == noErr else { return 0 }
        let buffers = UnsafeMutableAudioBufferListPointer(raw.assumingMemoryBound(to:AudioBufferList.self))
        return buffers.reduce(0) { $0 + Int($1.mNumberChannels) }
    }

    private static func refreshInputGain(_ device: AudioDeviceID,report:AudioChangeReport) throws {
        guard let original = volume(device), original > 0, muted(device) == false else {
            throw UpdateError("输入音量不可调或已静音，已保留原设置")
        }
        let temp = original + (original < 0.99 ? 0.01 : -0.01)
        guard setVolume(id:device,value:temp,report:report) else { throw UpdateError("无法调整输入音量") }
        usleep(80_000)
        if let now = volume(device), abs(now-temp) > 0.006 && abs(now-original) > 0.006 { throw UpdateError("输入音量已变化，请检查设备") }
        for _ in 0..<2 {
            if setVolume(id:device,value:original,report:report),
               let now = volume(device), abs(now-original) < 0.006 { return }
            usleep(30_000)
            guard let now = volume(device), abs(now-temp) < 0.006 else { break }
        }
        throw UpdateError("无法恢复输入音量，请检查设备")
    }
}

private final class UpdateTransfer: NSObject, URLSessionDataDelegate, @unchecked Sendable {
    struct SpeedWindow {
        private var started:TimeInterval
        private var bytes:Int64
        init(now:TimeInterval, received:Int64) {
            started = now
            bytes = received
        }
        mutating func slow(now:TimeInterval, received:Int64) -> Bool {
            let elapsed = now - started
            guard elapsed >= 8 else { return false }
            let rate = Double(received-bytes) / elapsed
            started = now
            bytes = received
            return rate < 128 * 1024
        }
    }
    private final class RequestTask: @unchecked Sendable {
        private let lock = NSLock()
        private var task:URLSessionTask?
        private var cancelled = false
        func start(_ task:URLSessionTask) {
            lock.lock()
            defer { lock.unlock() }
            self.task = task
            if cancelled { task.cancel() } else { task.resume() }
        }
        func cancel() {
            lock.lock()
            defer { lock.unlock() }
            cancelled = true
            task?.cancel()
        }
    }
    private enum Mode {
        case body
        case latestTag
        case assetSize
        case range(Range<Int64>, Int64)
    }
    private struct Result {
        let data: Data
        let url: URL?
        let size: Int64?
    }
    private let hosts: Set<String>
    private let limit: Int64
    private let output: FileHandle?
    private let mode: Mode
    private let retrySlow:Bool
    private let completion: CheckedContinuation<Result,Error>
    private let progress: (@Sendable (Int64,Int64?) -> Void)?
    private var received: Int64 = 0
    private var expected: Int64?
    private var data = Data()
    private var failure: Error?
    private var metadata: Result?
    private var speedWindow:SpeedWindow?

    private init(hosts:Set<String>, limit:Int64, output:FileHandle?, mode:Mode, progress:(@Sendable (Int64,Int64?) -> Void)?, retrySlow:Bool, completion:CheckedContinuation<Result,Error>) {
        self.hosts = hosts
        self.limit = limit
        self.output = output
        self.mode = mode
        self.retrySlow = retrySlow
        self.progress = progress
        self.completion = completion
    }

    static func allowed(_ url:URL?, hosts:Set<String>) -> Bool {
        guard let url, let host = url.host, url.scheme == "https", url.user == nil,
              url.password == nil, url.port == nil else { return false }
        return hosts.contains(host)
    }

    static func fetch(_ url:URL, hosts:Set<String>, limit:Int64, output:FileHandle? = nil, progress:(@Sendable (Int64,Int64?) -> Void)? = nil, direct:Bool = false, retrySlow:Bool = false) async throws -> Data {
        try await request(url,hosts:hosts,limit:limit,output:output,mode:.body,progress:progress,direct:direct,retrySlow:retrySlow).data
    }

    static func latestTagURL(_ url:URL) async throws -> URL {
        guard let finalURL = try await request(url,hosts:["github.com"],limit:0,mode:.latestTag,direct:true).url else {
            throw UpdateError("无法确认 GitHub 最新版本标签。")
        }
        return finalURL
    }

    static func assetSize(_ url:URL, hosts:Set<String>, limit:Int64) async throws -> Int64 {
        guard let size = try await request(url,hosts:hosts,limit:limit,mode:.assetSize,direct:true).size else {
            throw UpdateError("无法确认 GitHub 安装包大小。")
        }
        return size
    }

    private static func assetLocation(_ url:URL, hosts:Set<String>, size:Int64) async throws -> URL {
        let result = try await request(url,hosts:hosts,limit:size,mode:.assetSize,direct:true)
        guard let finalURL = result.url, result.size == size else {
            throw UpdateError("安装包大小与 GitHub 记录不符。")
        }
        return finalURL
    }

    private static func range(_ url:URL, hosts:Set<String>, bytes:Range<Int64>, total:Int64, retrySlow:Bool) async throws -> Data {
        try await request(url,hosts:hosts,limit:Int64(bytes.count),mode:.range(bytes,total),direct:true,retrySlow:retrySlow).data
    }

    static func configuration(direct:Bool, streaming:Bool, bounded:Bool = false) -> URLSessionConfiguration {
        let configuration = URLSessionConfiguration.ephemeral
        configuration.timeoutIntervalForRequest = direct ? (bounded ? 10 : 20) : (streaming ? 60 : 30)
        configuration.timeoutIntervalForResource = streaming ? 3600 : (direct ? 40 : 90)
        if direct {
            // Keep DNS, IPv4/IPv6 connection racing, TLS hostname and trust with CFNetwork.
            configuration.connectionProxyDictionary = [
                "HTTPEnable":0, "HTTPSEnable":0, "SOCKSEnable":0,
                "ProxyAutoConfigEnable":0, "ProxyAutoDiscoveryEnable":0
            ]
            configuration.proxyConfigurations = []
        }
        return configuration
    }

    private static func request(_ url:URL, hosts:Set<String>, limit:Int64, output:FileHandle? = nil, mode:Mode, progress:(@Sendable (Int64,Int64?) -> Void)? = nil, direct:Bool, retrySlow:Bool = false) async throws -> Result {
        guard allowed(url,hosts:hosts) else { throw UpdateError("更新下载地址无效。") }
        let control = RequestTask()
        return try await withTaskCancellationHandler {
            try await withCheckedThrowingContinuation { continuation in
                let bounded:Bool
                if case .body = mode { bounded = output == nil } else { bounded = true }
                let configuration = configuration(direct:direct,streaming:output != nil,bounded:bounded)
                if direct, url.host == "api.github.com", url.path == "/repos/xiemin2161/vr-linkdesk/releases" {
                    configuration.timeoutIntervalForRequest = 6
                    configuration.timeoutIntervalForResource = 7
                }
                let delegate = UpdateTransfer(hosts:hosts,limit:limit,output:output,mode:mode,progress:progress,retrySlow:retrySlow,completion:continuation)
                let session = URLSession(configuration:configuration,delegate:delegate,delegateQueue:nil)
                var request = URLRequest(url:url,cachePolicy:.reloadIgnoringLocalCacheData)
                request.setValue("VR-LinkDesk",forHTTPHeaderField:"User-Agent")
                if let output {
                    do { delegate.received = Int64(try output.seekToEnd()) }
                    catch { session.invalidateAndCancel(); continuation.resume(throwing:error); return }
                }
                delegate.configure(&request)
                control.start(session.dataTask(with:request))
            }
        } onCancel: { control.cancel() }
    }

    private func configure(_ request:inout URLRequest) {
        if request.url?.host == "api.github.com",
           request.url?.path.hasPrefix("/repos/xiemin2161/vr-linkdesk/releases/assets/") == true {
            request.setValue("application/octet-stream",forHTTPHeaderField:"Accept")
        }
        switch mode {
        case .body:
            if output != nil {
                request.setValue("identity",forHTTPHeaderField:"Accept-Encoding")
                if received > 0 { request.setValue("bytes=\(received)-",forHTTPHeaderField:"Range") }
            }
        case .latestTag:
            request.httpMethod = "HEAD"
        case .assetSize:
            request.setValue("identity",forHTTPHeaderField:"Accept-Encoding")
            request.setValue("bytes=0-0",forHTTPHeaderField:"Range")
        case let .range(bytes,_):
            request.setValue("identity",forHTTPHeaderField:"Accept-Encoding")
            request.setValue("bytes=\(bytes.lowerBound)-\(bytes.upperBound-1)",forHTTPHeaderField:"Range")
        }
    }

    func urlSession(_ session:URLSession, task:URLSessionTask, willPerformHTTPRedirection response:HTTPURLResponse,
                    newRequest request:URLRequest, completionHandler:@escaping (URLRequest?) -> Void) {
        if Self.allowed(request.url,hosts:hosts) {
            var next = request
            configure(&next)
            completionHandler(next)
        }
        else {
            failure = UpdateError("更新下载跳转到了未经允许的地址。")
            completionHandler(nil)
        }
    }

    func urlSession(_ session:URLSession, dataTask:URLSessionDataTask, didReceive response:URLResponse,
                    completionHandler:@escaping (URLSession.ResponseDisposition) -> Void) {
        do {
            guard let http = response as? HTTPURLResponse, Self.allowed(response.url,hosts:hosts) else {
                throw UpdateError("更新响应无效或超出大小限制。")
            }
            switch mode {
            case .latestTag:
                guard http.statusCode == 200 else { throw UpdateError("无法确认 GitHub 最新版本标签。") }
                metadata = Result(data:Data(),url:response.url,size:nil)
                completionHandler(.cancel)
                return
            case .assetSize:
                let size = try Self.probedSize(http,limit:limit)
                metadata = Result(data:Data(),url:response.url,size:size)
                completionHandler(.cancel)
                return
            case let .range(bytes,total):
                guard Self.validRange(http,bytes:bytes,total:total) else {
                    throw UpdateError("服务器不支持此次分段下载。")
                }
                expected = limit
                if retrySlow { speedWindow = SpeedWindow(now:ProcessInfo.processInfo.systemUptime,received:received) }
                completionHandler(.allow)
                return
            case .body: break
            }
            guard response.expectedContentLength <= limit else { throw UpdateError("更新响应无效或超出大小限制。") }
            if http.statusCode == 206, output != nil, received > 0 {
                guard http.value(forHTTPHeaderField:"Content-Range") == "bytes \(received)-\(limit-1)/\(limit)" else {
                    throw UpdateError("服务器返回的续传位置不匹配，已停止写入。")
                }
            } else if http.statusCode == 200 {
                if let output, received > 0 {
                    try output.truncate(atOffset:0)
                    try output.seek(toOffset:0)
                    received = 0
                }
            } else { throw UpdateError("GitHub 下载请求失败（HTTP \(http.statusCode)）。") }
            expected = output != nil ? limit : (response.expectedContentLength > 0 ? response.expectedContentLength : nil)
            if retrySlow, output != nil { speedWindow = SpeedWindow(now:ProcessInfo.processInfo.systemUptime,received:received) }
        } catch {
            failure = failure ?? error
            completionHandler(.cancel)
            return
        }
        progress?(received,expected)
        completionHandler(.allow)
    }

    func urlSession(_ session:URLSession, dataTask:URLSessionDataTask, didReceive chunk:Data) {
        received += Int64(chunk.count)
        do {
            guard received <= limit else { throw UpdateError("更新下载超出大小限制。") }
            if let output { try output.write(contentsOf:chunk) }
            else { data.append(chunk) }
            progress?(received,expected)
            if let expected, received < expected,
               speedWindow?.slow(now:ProcessInfo.processInfo.systemUptime,received:received) == true {
                // The caller retries on a fresh connection, keeping the bytes written so far.
                throw URLError(.timedOut)
            }
        } catch {
            failure = error
            dataTask.cancel()
        }
    }

    func urlSession(_ session:URLSession, task:URLSessionTask, didCompleteWithError error:Error?) {
        if let failure { completion.resume(throwing:failure) }
        else if let metadata { completion.resume(returning:metadata) }
        else if let error { completion.resume(throwing:error) }
        else if case .range = mode, received != limit {
            completion.resume(throwing:UpdateError("分段下载长度不匹配。"))
        } else { completion.resume(returning:Result(data:data,url:task.response?.url,size:expected)) }
        session.finishTasksAndInvalidate()
    }

    static func validRange(_ http:HTTPURLResponse, bytes:Range<Int64>, total:Int64) -> Bool {
        http.statusCode == 206 &&
        http.value(forHTTPHeaderField:"Content-Range") == "bytes \(bytes.lowerBound)-\(bytes.upperBound-1)/\(total)" &&
        (http.expectedContentLength == -1 || http.expectedContentLength == Int64(bytes.count)) &&
        identityEncoding(http)
    }

    private static func identityEncoding(_ http:HTTPURLResponse) -> Bool {
        guard let value = http.value(forHTTPHeaderField:"Content-Encoding") else { return true }
        return value.lowercased() == "identity"
    }

    static func probedSize(_ http:HTTPURLResponse, limit:Int64) throws -> Int64 {
        let size:Int64
        if http.statusCode == 206, let value = http.value(forHTTPHeaderField:"Content-Range"),
           value.hasPrefix("bytes 0-0/"), let total = Int64(value.dropFirst(10)),
           validRange(http,bytes:0..<1,total:total) {
            size = total
        } else if http.statusCode == 200, identityEncoding(http) {
            size = http.expectedContentLength
        } else { throw UpdateError("无法确认 GitHub 安装包大小。") }
        guard size > 0, size <= limit else { throw UpdateError("更新响应无效或超出大小限制。") }
        return size
    }

    static func download(_ url:URL, alternate:URL?, hosts:Set<String>, limit:Int64, output:FileHandle, progress:@escaping @Sendable (Int64,Int64?) -> Void, retrySlow:Bool) async throws {
        // The fixed repository's numeric asset API can reach the same official CDN when github.com is slow.
        var source = url
        var sourceHosts = hosts
        if let alternate {
            let apiHosts = hosts.union(["api.github.com"])
            if let location = try? await assetLocation(alternate,hosts:apiHosts,size:limit) {
                source = location
                sourceHosts = location.host == "api.github.com" ? apiHosts : hosts
            } else if let location = try? await assetLocation(url,hosts:hosts,size:limit) {
                source = location
            }
        } else if let location = try? await assetLocation(url,hosts:hosts,size:limit) {
            source = location
        }
        let remaining = limit - Int64(try output.seekToEnd())
        if !retrySlow || remaining <= 4 * 1024 * 1024 {
            _ = try await fetch(source,hosts:sourceHosts,limit:limit,output:output,progress:progress,direct:true,retrySlow:retrySlow)
            return
        }
        do {
            try await segmented(source,hosts:sourceHosts,limit:limit,output:output,progress:progress)
        } catch {
            try Task.checkCancellation()
            // Only committed contiguous bytes remain in the partial file.
            _ = try await fetch(source,hosts:sourceHosts,limit:limit,output:output,progress:progress,direct:true,retrySlow:retrySlow)
        }
    }

    static func segmented(limit:Int64, output:FileHandle, progress:@escaping @Sendable (Int64,Int64?) -> Void,
                          fetch:@escaping @Sendable (Range<Int64>) async throws -> Data) async throws {
        var offset = Int64(try output.seekToEnd())
        let segmentSize:Int64 = 4 * 1024 * 1024
        while offset < limit {
            let end = min(limit,offset + segmentSize * 4)
            let segments = stride(from:offset,to:end,by:Int(segmentSize)).map { $0..<min(end,$0+segmentSize) }
            // Finish a bounded batch before appending, preserving the resume offset on failure.
            let blocks = try await withThrowingTaskGroup(of:(Int64,Data).self) { group in
                for bytes in segments {
                    group.addTask {
                        let data = try await fetch(bytes)
                        guard data.count == bytes.count else { throw UpdateError("分段下载长度不匹配。") }
                        return (bytes.lowerBound,data)
                    }
                }
                var blocks:[(Int64,Data)] = []
                for try await block in group { blocks.append(block) }
                return blocks.sorted { $0.0 < $1.0 }
            }
            for (_,data) in blocks {
                try output.write(contentsOf:data)
                offset += Int64(data.count)
                progress(offset,limit)
            }
        }
    }

    private static func segmented(_ url:URL, hosts:Set<String>, limit:Int64, output:FileHandle, progress:@escaping @Sendable (Int64,Int64?) -> Void) async throws {
        try await segmented(limit:limit,output:output,progress:progress) { bytes in
            // A fresh direct session gets another chance to use the system's available routes.
            do { return try await range(url,hosts:hosts,bytes:bytes,total:limit,retrySlow:true) }
            catch is URLError {
                try Task.checkCancellation()
                return try await range(url,hosts:hosts,bytes:bytes,total:limit,retrySlow:false)
            }
        }
    }
}

private struct LinkDeskUpdate {
    private actor LatestCache {
        var entry:(current:String, value:Plan?, expiry:ContinuousClock.Instant)?
        func latest(current:String,force:Bool) async throws -> Plan? {
            if !force, let entry, entry.current == current, entry.expiry > .now { return entry.value }
            let value: Plan?
            do {
                value = try await LinkDeskUpdate.releasePlan(current:current)
            } catch {
                try Task.checkCancellation()
                value = try await LinkDeskUpdate.fallbackPlan(current:current)
            }
            entry = (current,value,.now.advanced(by:.seconds(30)))
            return value
        }
    }
    private static let latestCache = LatestCache()
    struct ManualInstall {
        let image: URL
        let reason: String
    }

    struct Plan {
        let latestVersion: String
        let releaseNotes: [(version:String, notes:String?)]
        let deltas: [LinkDeskUpdate]
        let missingVersion: String?
        let full: LinkDeskUpdate?

        var missingReason: String {
            missingVersion.map { "缺少通往 v\($0) 的可核验增量包。" } ?? "无法核实连续增量更新链。"
        }
        var deltaTotal: Int64 { deltas.reduce(0) { $0 + $1.size } }
    }

    private struct Release: Decodable {
        let tag_name: String
        let draft, prerelease: Bool
        let assets: [Asset]?
        let body: String?
    }
    private struct Asset: Decodable {
        let name, state: String?
        let browser_download_url: URL?
        let size: Int64?
        let digest: String?
        let id: Int64?
    }

    static let homepage = URL(string:"https://github.com/xiemin2161/vr-linkdesk")!
    static let converterDownload = URL(string:"https://github.com/ovrport/app/releases/latest")!
    private static let endpoint = URL(string:"https://api.github.com/repos/xiemin2161/vr-linkdesk/releases")!
    fileprivate static let assetHosts: Set<String> = ["github.com","release-assets.githubusercontent.com","objects.githubusercontent.com"]
    private static let bundleID = "com.picoforge.wireless"
    private static let appName = "VR LinkDesk.app"

    let version: String
    let url: URL
    let size: Int64
    let digest: String
    var notes: String? = nil
    var assetAPI:URL? = nil
    var fullPackage: (url:URL, size:Int64, digest:String, assetAPI:URL?)?
    var isDelta: Bool { fullPackage != nil }
    var fullUpdate: Self {
        guard let fullPackage else { return self }
        return Self(version:version,url:fullPackage.url,size:fullPackage.size,digest:fullPackage.digest,notes:notes,assetAPI:fullPackage.assetAPI)
    }

    static func versionParts(_ value:String) -> [Int]? {
        guard value.range(of:"\\A[0-9]+\\.[0-9]+\\.[0-9]+\\z",options:.regularExpression) != nil else { return nil }
        let parts = value.split(separator:".").compactMap { Int($0) }
        return parts.count == 3 ? parts : nil
    }

    static func displayNotes(_ body:String?) -> String? {
        guard let body else { return nil }
        var skipSection = false
        var items:[String] = []
        for line in body.components(separatedBy:.newlines) {
            let trimmed = line.trimmingCharacters(in:.whitespacesAndNewlines)
            if trimmed.hasPrefix("#") {
                let title = trimmed.trimmingCharacters(in:CharacterSet(charactersIn:"# ")).lowercased()
                skipSection = ["下载", "下载地址", "安装包", "文件下载", "校验", "校验信息", "sha256", "sha-256", "checksums", "downloads", "assets"].contains(title)
                continue
            }
            guard !skipSection, !trimmed.isEmpty else { continue }
            let isItem = trimmed.range(of:"^(?:[-*+]|[0-9]+[.)])\\s+",options:.regularExpression) != nil
            if !isItem && (trimmed.hasPrefix("旧版无法") || trimmed.hasPrefix("请用 SHA") || trimmed.hasPrefix("请勿绕过") || trimmed.contains("SHA256SUMS")) { continue }
            var item = trimmed.replacingOccurrences(of:"^(?:[-*+]|[0-9]+[.)])\\s+",with:"",options:.regularExpression)
            item = item.replacingOccurrences(of:"\\[([^\\]]+)\\]\\([^)]*\\)",with:"$1",options:.regularExpression)
            item = item.replacingOccurrences(of:"[*`_]",with:"",options:.regularExpression)
            guard !item.isEmpty else { continue }
            if !isItem && line.first?.isWhitespace == true && !items.isEmpty { items[items.count - 1] += "\n" + item }
            else { items.append((isItem ? "• " : "") + item) }
        }
        return items.isEmpty ? nil : items.joined(separator:"\n")
    }

    static func candidate(_ data:Data, current:String, converter:Bool = false) throws -> Self? {
        try candidate(JSONDecoder().decode(Release.self,from:data),current:current,converter:converter)
    }

    private static func candidate(_ release:Release,current:String,converter:Bool = false) throws -> Self? {
        guard let installed = versionParts(current) else { throw UpdateError("当前版本无法用于检查更新。") }
        guard !release.draft, !release.prerelease, converter || release.tag_name.hasPrefix("v") else { return nil }
        let version = release.tag_name.hasPrefix("v") ? String(release.tag_name.dropFirst()) : release.tag_name
        guard let latest = versionParts(version), installed.lexicographicallyPrecedes(latest) else { return nil }
        let filename = converter ? "desktop-macos.zip" : "VR-LinkDesk-macOS-arm64-\(version).dmg"
        let repository = converter ? URL(string:"https://github.com/ovrport/app")! : homepage
        let url = repository.appendingPathComponent("releases/download/\(release.tag_name)/\(filename)")
        let assets = release.assets ?? []
        let matches = assets.filter { $0.name == filename }
        guard matches.count == 1, let asset = matches.first, asset.state == "uploaded", asset.browser_download_url == url,
              let fullSize = asset.size, fullSize > 0, fullSize <= 512 * 1024 * 1024, let digest = asset.digest,
              digest.range(of:"\\Asha256:[0-9a-fA-F]{64}\\z",options:.regularExpression) != nil else {
            throw UpdateError("新版缺少可核验的 macOS 安装包或 SHA-256 校验值。")
        }
        let full = Self(version:version,url:url,size:fullSize,digest:String(digest.dropFirst(7)).lowercased(),notes:displayNotes(release.body),
                        assetAPI:converter ? nil : assetAPI(asset.id))
        guard !converter else { return full }
        let deltaName = "VR-LinkDesk-macOS-arm64-from-\(current)-to-\(version)-Delta.zip"
        let deltaURL = repository.appendingPathComponent("releases/download/\(release.tag_name)/\(deltaName)")
        let deltas = assets.filter { $0.name == deltaName }
        guard deltas.count == 1, let delta = deltas.first, delta.state == "uploaded",
              delta.browser_download_url == deltaURL, let deltaSize = delta.size, deltaSize > 0, deltaSize < fullSize,
              let sha = delta.digest, sha.range(of:"\\Asha256:[0-9a-fA-F]{64}\\z",options:.regularExpression) != nil else {
            return full
        }
        return Self(version:version,url:deltaURL,size:deltaSize,digest:String(sha.dropFirst(7)).lowercased(),
                    notes:full.notes,assetAPI:assetAPI(delta.id),fullPackage:(full.url,full.size,full.digest,full.assetAPI))
    }

    private static func assetAPI(_ id:Int64?) -> URL? {
        guard let id, id > 0 else { return nil }
        return URL(string:"https://api.github.com/repos/xiemin2161/vr-linkdesk/releases/assets/\(id)")
    }

    static func latestConverter(current:String) async throws -> Self? {
        let url = URL(string:"https://api.github.com/repos/ovrport/app/releases/latest")!
        let data = try await UpdateTransfer.fetch(url,hosts:["api.github.com"],limit:2 * 1024 * 1024)
        return try candidate(data,current:current,converter:true)
    }

    static func latest(current:String,force:Bool = false) async throws -> Plan? {
        try await latestCache.latest(current:current,force:force)
    }

    static func plan(_ data:Data,current:String) throws -> Plan? {
        try plan(JSONDecoder().decode([Release].self,from:data),current:current)
    }

    private static func plan(_ releases:[Release],current:String) throws -> Plan? {
        guard let installed = versionParts(current) else { throw UpdateError("当前版本无法用于检查更新。") }
        let newer = releases.compactMap { release -> (version:String, parts:[Int], release:Release)? in
            guard !release.draft, !release.prerelease, release.tag_name.hasPrefix("v") else { return nil }
            let version = String(release.tag_name.dropFirst())
            guard let parts = versionParts(version), version == parts.map(String.init).joined(separator:"."),
                  installed.lexicographicallyPrecedes(parts) else { return nil }
            return (version,parts,release)
        }.sorted { $0.parts.lexicographicallyPrecedes($1.parts) }
        guard Set(newer.map(\.version)).count == newer.count else { throw UpdateError("GitHub 正式版列表存在重复版本。") }
        guard let latest = newer.last else { return nil }
        var source = current
        var deltas:[Self] = []
        var missingVersion:String?
        for release in newer {
            guard let delta = try? candidate(release.release,current:source), delta.isDelta else {
                missingVersion = release.version
                deltas.removeAll()
                break
            }
            deltas.append(delta)
            source = release.version
        }
        return Plan(latestVersion:latest.version,
                    releaseNotes:newer.map { ($0.version,displayNotes($0.release.body)) },
                    deltas:deltas,missingVersion:missingVersion,
                    full:(try? candidate(latest.release,current:current))?.fullUpdate)
    }

    private static func releasePlan(current:String) async throws -> Plan? {
        guard versionParts(current) != nil else { throw UpdateError("当前版本无法用于检查更新。") }
        var releases:[Release] = []
        let pageSize = 100
        for page in 1...100 {
            let url = URL(string:endpoint.absoluteString + "?per_page=\(pageSize)&page=\(page)")!
            let data:Data
            do {
                data = try await UpdateTransfer.fetch(url,hosts:["api.github.com"],limit:8 * 1024 * 1024,direct:true)
            } catch {
                try Task.checkCancellation()
                data = try await UpdateTransfer.fetch(url,hosts:["api.github.com"],limit:8 * 1024 * 1024)
            }
            let batch = try JSONDecoder().decode([Release].self,from:data)
            guard batch.count <= pageSize else { throw UpdateError("GitHub 正式版列表分页无效。") }
            releases.append(contentsOf:batch)
            if batch.count < pageSize { return try plan(releases,current:current) }
        }
        throw UpdateError("GitHub 正式版列表过长，无法确认下一版本。")
    }

    static func releaseTag(_ url:URL) throws -> String {
        let prefix = homepage.absoluteString + "/releases/tag/v"
        let value = url.absoluteString
        guard value.hasPrefix(prefix), versionParts(String(value.dropFirst(prefix.count))) != nil else {
            throw UpdateError("GitHub 最新版本标签无效。")
        }
        return String(value.dropFirst(prefix.count))
    }

    static func publishedDigest(_ sums:Data, filename:String) throws -> String? {
        guard let text = String(data:sums,encoding:.utf8) else { throw UpdateError("GitHub 校验文件格式无效。") }
        let matches = text.components(separatedBy:.newlines).compactMap { line -> String? in
            let fields = line.split(whereSeparator:\.isWhitespace)
            guard fields.count == 2, fields[1] == filename else { return nil }
            return String(fields[0]).lowercased()
        }
        guard matches.count <= 1 else { throw UpdateError("GitHub 校验文件存在重复附件。") }
        guard let sha = matches.first else { return nil }
        guard sha.range(of:"\\A[0-9a-f]{64}\\z",options:.regularExpression) != nil else {
            throw UpdateError("GitHub 附件 SHA-256 校验值无效。")
        }
        return sha
    }

    static func fallbackPlan(current:String,
                             latestTag:(URL) async throws -> URL = { try await UpdateTransfer.latestTagURL($0) },
                             checksums:(URL) async throws -> Data = { try await UpdateTransfer.fetch($0,hosts:assetHosts,limit:64 * 1024,direct:true) },
                             probeSize:(URL) async throws -> Int64 = { try await UpdateTransfer.assetSize($0,hosts:assetHosts,limit:512 * 1024 * 1024) }) async throws -> Plan? {
        guard let installed = versionParts(current) else { throw UpdateError("当前版本无法用于检查更新。") }
        let redirect = try await latestTag(homepage.appendingPathComponent("releases/latest"))
        let version = try releaseTag(redirect)
        guard let latest = versionParts(version), installed.lexicographicallyPrecedes(latest) else { return nil }
        let base = homepage.appendingPathComponent("releases/download/v\(version)")
        let sums = try await checksums(base.appendingPathComponent("SHA256SUMS.txt"))
        let name = "VR-LinkDesk-macOS-arm64-\(version).dmg"
        let url = base.appendingPathComponent(name)
        guard let digest = try publishedDigest(sums,filename:name) else {
            throw UpdateError("新版缺少可核验的 macOS 安装包或 SHA-256 校验值。")
        }
        let size = try await probeSize(url)
        guard size > 0, size <= 512 * 1024 * 1024 else { throw UpdateError("GitHub 安装包大小无效。") }
        return Plan(latestVersion:version,releaseNotes:[(version,nil)],deltas:[],missingVersion:nil,
                    full:Self(version:version,url:url,size:size,digest:digest))
    }

    func validateImage(_ image:URL) throws {
        let input = try FileHandle(forReadingFrom:image)
        defer { try? input.close() }
        var actual: Int64 = 0
        var hash = SHA256()
        while let block = try input.read(upToCount:1024 * 1024), !block.isEmpty {
            actual += Int64(block.count)
            guard actual <= size else { throw UpdateError("安装包大小与 GitHub 记录不符。") }
            hash.update(data:block)
        }
        guard actual == size, hash.finalize().map({ String(format:"%02x",$0) }).joined() == digest else {
            throw UpdateError("安装包大小或 SHA-256 校验不符。")
        }
    }

    private static func diskImage(_ args:[String], timeout:TimeInterval, output:FileHandle = .nullDevice) throws {
        let process = Process()
        let finished = DispatchSemaphore(value:0)
        process.executableURL = URL(fileURLWithPath:"/usr/bin/hdiutil")
        process.arguments = args
        process.standardOutput = output
        process.standardError = FileHandle.nullDevice
        process.terminationHandler = { _ in finished.signal() }
        try process.run()
        if finished.wait(timeout:.now() + timeout) == .timedOut {
            if process.isRunning { process.terminate() }
            if finished.wait(timeout:.now() + 2) == .timedOut && process.isRunning {
                kill(process.processIdentifier,SIGKILL)
            }
            throw UpdateError("更新磁盘映像操作超时。")
        }
        guard process.terminationStatus == 0 else { throw UpdateError("无法挂载或卸载更新磁盘映像。") }
    }

    private func verifyApp(_ app:URL) throws {
        let values = try app.resourceValues(forKeys:[.isSymbolicLinkKey,.isDirectoryKey])
        guard values.isDirectory == true, values.isSymbolicLink != true, let bundle = Bundle(url:app),
              bundle.bundleIdentifier == Self.bundleID,
              bundle.object(forInfoDictionaryKey:"CFBundleShortVersionString") as? String == version else {
            throw UpdateError("安装包中的应用标识或版本不符。")
        }
        var current: SecCode?
        var installed: SecStaticCode?
        var requirement: SecRequirement?
        guard SecCodeCopySelf([], &current) == errSecSuccess, let current,
              SecCodeCopyStaticCode(current, [], &installed) == errSecSuccess, let installed,
              SecCodeCopyDesignatedRequirement(installed, [], &requirement) == errSecSuccess, let requirement else {
            throw UpdateError("无法确认当前应用的签名身份，已停止升级。")
        }
        var code: SecStaticCode?
        let flags = SecCSFlags(rawValue:kSecCSStrictValidate | kSecCSCheckNestedCode | kSecCSCheckAllArchitectures)
        guard SecStaticCodeCreateWithPath(app as CFURL,[],&code) == errSecSuccess, let code,
              SecStaticCodeCheckValidity(code,flags,requirement) == errSecSuccess else {
            throw UpdateError("安装包签名无效或与当前版本身份不一致，已停止升级。")
        }
    }

    private static func permissionDenied(_ error:Error) -> Bool {
        let ns = error as NSError
        if ns.domain == NSPOSIXErrorDomain && [Int(EACCES),Int(EPERM),Int(EROFS)].contains(ns.code) { return true }
        if ns.domain == NSCocoaErrorDomain && ns.code == NSFileWriteNoPermissionError { return true }
        return (ns.userInfo[NSUnderlyingErrorKey] as? Error).map(permissionDenied) ?? false
    }

    private func replaceApp(from app:URL, in directory:URL) throws {
        let files = FileManager.default
        let target = directory.appendingPathComponent(Self.appName,isDirectory:true)
        let exists = files.fileExists(atPath:target.path)
        if exists {
            let values = try target.resourceValues(forKeys:[.isSymbolicLinkKey,.isDirectoryKey])
            guard values.isDirectory == true, values.isSymbolicLink != true,
                  let bundle = Bundle(url:target), bundle.bundleIdentifier == Self.bundleID,
                  let current = bundle.object(forInfoDictionaryKey:"CFBundleShortVersionString") as? String,
                  let installed = Self.versionParts(current), let next = Self.versionParts(version),
                  installed.lexicographicallyPrecedes(next) else {
                throw UpdateError("应用程序目录中的副本身份或版本不符合升级条件。")
            }
        }
        let stage = directory.appendingPathComponent(".vr-linkdesk-\(UUID().uuidString)",isDirectory:true)
        try files.createDirectory(at:stage,withIntermediateDirectories:false,attributes:[.posixPermissions:0o700])
        defer { try? files.removeItem(at:stage) }
        let staged = stage.appendingPathComponent(Self.appName,isDirectory:true)
        try files.copyItem(at:app,to:staged)
        try verifyApp(staged)
        // An atomic swap leaves the old bundle at the staging path upon success, and untouched upon failure.
        guard renamex_np(staged.path,target.path,UInt32(exists ? RENAME_SWAP : RENAME_EXCL)) == 0 else {
            throw NSError(domain:NSPOSIXErrorDomain,code:Int(errno))
        }
    }

    private static let installDirectory = URL(fileURLWithPath:"/Applications",isDirectory:true)

    static func scheduleRelaunch() throws {
        // Launch Services must not forward the open request to the exiting process.
        let helper = Process()
        helper.executableURL = URL(fileURLWithPath:"/bin/sh")
        helper.arguments = ["-c", """
            attempt=0
            while [ "$attempt" -lt 300 ]; do
                attempt=$((attempt + 1))
                if ! kill -0 "$1" 2>/dev/null; then
                    exec /usr/bin/open "$2"
                fi
                /bin/sleep 0.1
            done
            """, "linkdesk-relaunch", String(ProcessInfo.processInfo.processIdentifier),
            installDirectory.appendingPathComponent(appName).path]
        helper.standardInput = FileHandle.nullDevice
        helper.standardOutput = FileHandle.nullDevice
        helper.standardError = FileHandle.nullDevice
        try helper.run()
    }

    func download(in cache:URL, progress:@escaping @Sendable (Int64,Int64?) -> Void,
                  fetch:(@Sendable (URL,Set<String>,Int64,FileHandle,@escaping @Sendable (Int64,Int64?) -> Void) async throws -> Void)? = nil) async throws {
        let files = FileManager.default
        try files.createDirectory(at:cache,withIntermediateDirectories:true,attributes:[.posixPermissions:0o700])
        let partial = cache.appendingPathComponent(version + "-" + digest + ".part")
        let legacy = cache.appendingPathComponent(digest + ".part")
        if !files.fileExists(atPath:partial.path),
           let values = try? legacy.resourceValues(forKeys:[.isRegularFileKey,.isSymbolicLinkKey,.fileSizeKey]),
           values.isRegularFile == true, values.isSymbolicLink != true,
           let length = values.fileSize, length <= size {
            try? files.moveItem(at:legacy,to:partial)
        }
        let fd = open(partial.path,O_CREAT | O_RDWR | O_NOFOLLOW | O_CLOEXEC,0o600)
        guard fd >= 0 else { throw UpdateError("无法写入更新缓存，请检查磁盘空间及权限。") }
        let output = FileHandle(fileDescriptor:fd,closeOnDealloc:true)
        defer { try? output.close() }
        guard flock(fd,LOCK_EX | LOCK_NB) == 0 else { throw UpdateError("另一个更新任务正在下载。") }
        for attempt in 0...2 {
            var offset = Int64(try output.seekToEnd())
            if offset > size { try output.truncate(atOffset:0); offset = 0 }
            progress(offset,size)
            if offset < size {
                do {
                    if let fetch { try await fetch(url,Self.assetHosts,size,output,progress) }
                    else { try await UpdateTransfer.download(url,alternate:assetAPI,hosts:Self.assetHosts,limit:size,output:output,progress:progress,retrySlow:attempt < 2) }
                    try output.synchronize()
                } catch let error as URLError {
                    if attempt == 2 { throw error }
                    try await Task.sleep(nanoseconds:UInt64(attempt+1)*1_000_000_000)
                    continue
                }
            }
            if try output.seekToEnd() < UInt64(size) { continue }
            progress(0,nil)
            do { try validateImage(partial); return }
            catch {
                try output.truncate(atOffset:0)
                if offset == 0 || attempt == 2 { throw error }
            }
        }
        throw UpdateError("下载中断，已保留进度。请再次点击更新。")
    }

    private func reconstruct(_ patch:URL, source:URL, resources:URL, app:URL) throws {
        guard let bundle = Bundle(url:source), bundle.bundleIdentifier == Self.bundleID,
              let current = bundle.object(forInfoDictionaryKey:"CFBundleShortVersionString") as? String,
              url.lastPathComponent == "VR-LinkDesk-macOS-arm64-from-\(current)-to-\(version)-Delta.zip" else {
            throw UpdateError("增量包与当前版本不匹配。")
        }
        let process = Process()
        process.executableURL = resources.appendingPathComponent("bin/python3.12")
        process.arguments = ["-I","-B","-S",resources.appendingPathComponent("mac_delta.py").path,
                             "apply",source.path,patch.path,version,app.path]
        process.standardInput = FileHandle.nullDevice
        process.standardOutput = FileHandle.nullDevice
        process.standardError = FileHandle.nullDevice
        try process.run()
        process.waitUntilExit()
        guard process.terminationStatus == 0 else {
            throw UpdateError("无法重建新版应用，请检查当前应用完整性和可用空间。")
        }
    }

    private static func updateCache() throws -> URL {
        try FileManager.default.url(for:.applicationSupportDirectory,in:.userDomainMask,appropriateFor:nil,create:true)
            .appendingPathComponent("VR LinkDesk/Updates",isDirectory:true)
    }

    private func acquireImage(in directory:URL, cache:URL, localPatch:URL? = nil,
                              progress:@escaping @Sendable (Int64,Int64?) -> Void) async throws -> URL {
        let files = FileManager.default
        let image = directory.appendingPathComponent(url.lastPathComponent)
        if let localPatch {
            let values = try localPatch.resourceValues(forKeys:[.isRegularFileKey,.isSymbolicLinkKey,.fileSizeKey])
            guard isDelta, values.isRegularFile == true, values.isSymbolicLink != true,
                  Int64(values.fileSize ?? -1) == size else { throw UpdateError("请选择匹配的增量包。") }
            try files.copyItem(at:localPatch,to:image)
        } else {
            try await download(in:cache,progress:progress)
            let partial = cache.appendingPathComponent(version + "-" + digest + ".part")
            try files.copyItem(at:partial,to:image)
        }
        try validateImage(image)
        return image
    }

    struct DeltaFailure: LocalizedError {
        let target: String
        let reason: String
        var errorDescription: String? { "增量 v\(target) 失败。\(reason)" }
    }

    // Only the trusted running app provides the reconstruction tool. The base
    // advances to each verified output while the installed bundle stays intact.
    static func stageDeltaChain(_ plan:Plan, source:URL, resources:URL, directory:URL, cache:URL,
                                localPatch:URL? = nil,
                                progress:@escaping @Sendable (Int64,Int64?) -> Void,
                                report:@escaping @Sendable (String,Bool) async -> Void,
                                verify:(Self,URL) throws -> Void) async throws -> URL {
        guard let final = plan.deltas.last, final.version == plan.latestVersion else {
            throw UpdateError(plan.missingReason)
        }
        let total = plan.deltaTotal
        let files = FileManager.default
        var base = source
        var completed:Int64 = 0
        for (index, step) in plan.deltas.enumerated() {
            try Task.checkCancellation()
            await report(step.version,false)
            let stage = directory.appendingPathComponent(step.version,isDirectory:true)
            do {
                try files.createDirectory(at:stage,withIntermediateDirectories:false,attributes:[.posixPermissions:0o700])
                let offset = completed
                let image = try await step.acquireImage(in:stage,cache:cache,localPatch:index == 0 ? localPatch : nil,
                                                        progress: { received, length in
                    progress(offset + (length == nil ? step.size : min(step.size,max(0,received))),total)
                })
                let app = stage.appendingPathComponent(appName,isDirectory:true)
                try step.reconstruct(image,source:base,resources:resources,app:app)
                try verify(step,app)
                try files.removeItem(at:image)
                if index > 0 { try files.removeItem(at:base.deletingLastPathComponent()) }
                base = app
                completed += step.size
                progress(completed,total)
                await report(step.version,true)
            } catch is CancellationError {
                throw CancellationError()
            } catch {
                let reason = (error as? UpdateError)?.reason ?? error.localizedDescription
                throw DeltaFailure(target:step.version,reason:reason)
            }
        }
        return base
    }

    static func installDeltaChain(_ plan:Plan, localPatch:URL? = nil,
                                  progress:@escaping @Sendable (Int64,Int64?) -> Void,
                                  report:@escaping @Sendable (String,Bool) async -> Void,
                                  authorizeHandoff:@escaping @Sendable () async throws -> Void) async throws {
        guard let final = plan.deltas.last, let resources = Bundle.main.resourceURL else {
            throw UpdateError("无法确认连续增量更新及当前应用资源。")
        }
        let files = FileManager.default
        let directory = files.temporaryDirectory.appendingPathComponent("vr-linkdesk-\(UUID().uuidString)",isDirectory:true)
        try files.createDirectory(at:directory,withIntermediateDirectories:false,attributes:[.posixPermissions:0o700])
        defer { try? files.removeItem(at:directory) }
        let cache = try updateCache()
        let app = try await stageDeltaChain(plan,source:Bundle.main.bundleURL,resources:resources,directory:directory,cache:cache,
                                            localPatch:localPatch,progress:progress,report:report) { step, app in
            try step.verifyApp(app)
        }
        try await authorizeHandoff()
        try final.replaceApp(from:app,in:installDirectory)
    }

    func install(progress:@escaping @Sendable (Int64,Int64?) -> Void = { _,_ in }, authorizeHandoff:@escaping @Sendable () async throws -> Void) async throws -> ManualInstall? {
        guard !isDelta else { throw UpdateError("完整安装包无效。") }
        let files = FileManager.default
        let directory = files.temporaryDirectory.appendingPathComponent("vr-linkdesk-\(UUID().uuidString)",isDirectory:true)
        try files.createDirectory(at:directory,withIntermediateDirectories:false,attributes:[.posixPermissions:0o700])
        let attachPlist = directory.appendingPathComponent("attach.plist")
        var keepImage = false
        defer {
            try? files.removeItem(at:attachPlist)
            if !keepImage { try? files.removeItem(at:directory.appendingPathComponent(url.lastPathComponent)) }
            _ = rmdir(directory.path)
        }
        let image = try await acquireImage(in:directory,cache:Self.updateCache(),progress:progress)
        var disk: String?
        defer {
            if let disk { try? Self.diskImage(["detach",disk,"-quiet"],timeout:8) }
        }
        let mount: URL
        do {
            guard files.createFile(atPath:attachPlist.path,contents:nil,attributes:[.posixPermissions:0o600]) else {
                throw UpdateError("无法创建磁盘挂载回执。")
            }
            let receipt = try FileHandle(forWritingTo:attachPlist)
            defer { try? receipt.close() }
            try Self.diskImage(["attach",image.path,"-readonly","-nobrowse","-noautoopen","-plist"],timeout:45,output:receipt)
            let plist = try PropertyListSerialization.propertyList(from:Data(contentsOf:attachPlist),format:nil)
            guard let entities = (plist as? [String:Any])?["system-entities"] as? [[String:Any]] else {
                throw UpdateError("无法读取磁盘挂载回执。")
            }
            let disks = entities.compactMap { $0["dev-entry"] as? String }.filter {
                $0.range(of:"\\A/dev/disk[0-9]+\\z",options:.regularExpression) != nil
            }
            guard disks.count == 1 else { throw UpdateError("无法确认本次挂载的磁盘。") }
            disk = disks[0]
            let volumes = try entities.compactMap { entity -> URL? in
                guard let path = entity["mount-point"] as? String else { return nil }
                let volume = URL(fileURLWithPath:path,isDirectory:true)
                guard volume.deletingLastPathComponent().path == "/Volumes", volume.standardizedFileURL.path == path else { return nil }
                let values = try volume.resourceValues(forKeys:[.isDirectoryKey,.isSymbolicLinkKey])
                return values.isDirectory == true && values.isSymbolicLink != true ? volume : nil
            }
            guard volumes.count == 1 else { throw UpdateError("无法确认安装包的挂载路径。") }
            mount = volumes[0]
        } catch {
            keepImage = true
            return ManualInstall(image:image,reason:"无法自动挂载。安装包已通过 SHA-256 校验。")
        }
        let app = mount.appendingPathComponent(Self.appName,isDirectory:true)
        try verifyApp(app)
        try await authorizeHandoff()
        do {
            try replaceApp(from:app,in:Self.installDirectory)
            return nil
        } catch where Self.permissionDenied(error) {
            keepImage = true
            return ManualInstall(image:image,reason:"应用程序目录没有写入权限。安装包和应用已通过校验。")
        }
    }
}

private enum ConverterUpdate {
    static let bundleID = "moe.crx.overport.app"
    static let installedApp = URL(fileURLWithPath:"/Applications/overport.app",isDirectory:true)

    enum Result {
        case installed(backup:URL)
        case manual(app:URL, reason:String)
    }

    static func version(at app:URL) -> String? {
        let info = app.appendingPathComponent("Contents/Info.plist")
        guard let data = try? Data(contentsOf:info),
              let plist = (try? PropertyListSerialization.propertyList(from:data,format:nil)) as? [String:Any],
              plist["CFBundleIdentifier"] as? String == bundleID else { return nil }
        return plist["CFBundleShortVersionString"] as? String
    }

    private static func staticCode(at app:URL) -> SecStaticCode? {
        guard let values = try? app.resourceValues(forKeys:[.isDirectoryKey,.isSymbolicLinkKey]),
              values.isDirectory == true, values.isSymbolicLink != true else { return nil }
        var code: SecStaticCode?
        guard SecStaticCodeCreateWithPath(app as CFURL,[],&code) == errSecSuccess else { return nil }
        return code
    }

    private static let verifyFlags = SecCSFlags(rawValue:kSecCSStrictValidate | kSecCSCheckNestedCode | kSecCSCheckAllArchitectures)

    private static func developerRequirement(for code:SecStaticCode) -> SecRequirement? {
        var details: CFDictionary?
        let flags = SecCSFlags(rawValue:kSecCSSigningInformation)
        guard SecCodeCopySigningInformation(code,flags,&details) == errSecSuccess,
              let team = (details as? [String:Any])?[kSecCodeInfoTeamIdentifier as String] as? String,
              team.range(of:"\\A[A-Z0-9]{10}\\z",options:.regularExpression) != nil else { return nil }
        let expression = """
            anchor apple generic and identifier "\(bundleID)" and certificate leaf[subject.OU] = "\(team)"
            and certificate leaf[field.1.2.840.113635.100.6.1.13] exists
            """
        var requirement: SecRequirement?
        guard SecRequirementCreateWithString(expression as CFString,[],&requirement) == errSecSuccess else { return nil }
        return requirement
    }

    static func install(_ update:LinkDeskUpdate, previous:String) async throws -> Result {
        let files = FileManager.default
        let work = files.temporaryDirectory.appendingPathComponent("overport-update-\(UUID().uuidString)",isDirectory:true)
        try files.createDirectory(at:work,withIntermediateDirectories:false,attributes:[.posixPermissions:0o700])
        var keep = false
        defer { if !keep { try? files.removeItem(at:work) } }
        let archive = work.appendingPathComponent("desktop-macos.zip")
        guard files.createFile(atPath:archive.path,contents:nil,attributes:[.posixPermissions:0o600]) else {
            throw UpdateError("无法创建 overport 更新下载文件。")
        }
        let output = try FileHandle(forWritingTo:archive)
        defer { try? output.close() }
        _ = try await UpdateTransfer.fetch(update.url,hosts:LinkDeskUpdate.assetHosts,limit:update.size,output:output)
        try output.close()
        try update.validateImage(archive)

        let extracted = work.appendingPathComponent("已验证的 overport 更新",isDirectory:true)
        let unpack = Process()
        unpack.executableURL = URL(fileURLWithPath:"/usr/bin/ditto")
        unpack.arguments = ["-x","-k",archive.path,extracted.path]
        unpack.standardOutput = FileHandle.nullDevice
        unpack.standardError = FileHandle.nullDevice
        try unpack.run()
        unpack.waitUntilExit()
        let app = extracted.appendingPathComponent("app/overport.app",isDirectory:true)
        guard unpack.terminationStatus == 0,
              app.resolvingSymlinksInPath().path == extracted.resolvingSymlinksInPath().appendingPathComponent("app/overport.app").path,
              staticCode(at:app) != nil, version(at:app) == update.version else {
            throw UpdateError("overport 安装包中的应用标识或版本校验失败。")
        }
        try (app as NSURL).setResourceValue([
            kLSQuarantineAgentNameKey as String: "VR LinkDesk",
            kLSQuarantineTypeKey as String: kLSQuarantineTypeWebDownload as String,
            kLSQuarantineDataURLKey as String: update.url
        ],forKey:.quarantinePropertiesKey)
        try? files.removeItem(at:archive)
        do {
            return .installed(backup:try replace(app,version:update.version,previous:previous))
        } catch {
            keep = true
            return .manual(app:app,reason:(error as? UpdateError)?.reason ?? "无法安全替换「应用程序」里的 overport。")
        }
    }

    private static func replace(_ app:URL, version newVersion:String, previous:String) throws -> URL {
        guard version(at:installedApp) == previous, let installed = staticCode(at:installedApp),
              let requirement = developerRequirement(for:installed),
              SecStaticCodeCheckValidity(installed,verifyFlags,requirement) == errSecSuccess,
              let incoming = staticCode(at:app),
              SecStaticCodeCheckValidity(incoming,verifyFlags,requirement) == errSecSuccess else {
            throw UpdateError("无法确认两版 overport 具有同一受信任的开发者签名。")
        }
        let files = FileManager.default
        let backup = installedApp.deletingLastPathComponent().appendingPathComponent(".overport-backup-\(UUID().uuidString)",isDirectory:true)
        try files.createDirectory(at:backup,withIntermediateDirectories:false,attributes:[.posixPermissions:0o700])
        var swapped = false
        defer { if !swapped { try? files.removeItem(at:backup) } }
        let staged = backup.appendingPathComponent("overport.app",isDirectory:true)
        try files.copyItem(at:app,to:staged)
        guard version(at:staged) == newVersion, let copied = staticCode(at:staged),
              SecStaticCodeCheckValidity(copied,verifyFlags,requirement) == errSecSuccess,
              version(at:installedApp) == previous, let current = staticCode(at:installedApp),
              SecStaticCodeCheckValidity(current,verifyFlags,requirement) == errSecSuccess else {
            throw UpdateError("无法重新确认 overport 的安装状态。")
        }
        guard NSRunningApplication.runningApplications(withBundleIdentifier:bundleID).isEmpty else {
            throw UpdateError("overport 正在运行。")
        }
        guard renamex_np(staged.path,installedApp.path,UInt32(RENAME_SWAP)) == 0 else {
            throw NSError(domain:NSPOSIXErrorDomain,code:Int(errno))
        }
        swapped = true
        return staged
    }
}

final class Model: ObservableObject {
    static let headsetMedia = [(name:"截图", path:"DCIM/Screenshots"), (name:"录屏", path:"DCIM/ScreenRecording")]
    fileprivate var fileDestination: (target:String, path:String)?
    func showHeadsetMedia(_ path:String, target:String?) {
        guard let target, target == link.target, ready, Self.headsetMedia.contains(where: { $0.path == path }) else {
            toast("请先确认头显连接。",error:true)
            return
        }
        fileDestination = (target, path)
        navigate(.files)
    }
    @Published private(set) var converterUpdateBusy = false
    @Published private var converterUpdate: LinkDeskUpdate?
    @Published private var converterVersionAtCheck: String?
    var converterVersion: String? { Self.converter.flatMap { ConverterUpdate.version(at:$0) } }
    var availableConverterVersion: String? { converterVersion == converterVersionAtCheck ? converterUpdate?.version : nil }

    func checkConverterUpdate() {
        guard !converterUpdateBusy else { return }
        guard let current = converterVersion else {
            toast("本机未检测到 overport 版本，可从官方下载。",info:true)
            return
        }
        converterUpdateBusy = true
        let record = beginRecordedTask("更新与设置","检查 overport 更新")
        recordTaskStep(record,stage:"检查版本",state:"running",code:"CONVERTER_CHECKING",message:"正在检查更新。")
        Task { @MainActor in
            defer { converterUpdateBusy = false }
            do {
                converterUpdate = try await LinkDeskUpdate.latestConverter(current:current)
                converterVersionAtCheck = current
                recordTaskStep(record,stage:"检查版本",state:"succeeded",code:"CONVERTER_CHECKED",message:converterUpdate == nil ? "当前已是最新版本。" : "发现可用更新。",terminal:true)
                toast(converterUpdate.map { "发现 overport 新版本 \($0.version)" } ?? "overport 当前已是最新版本")
            } catch {
                recordTaskStep(record,stage:"检查版本",state:"failed",code:"CONVERTER_CHECK_FAILED",message:"无法完成更新检查。",action:"请检查网络后重试。",terminal:true)
                toast((error as? UpdateError)?.reason ?? "无法检查 overport 更新，请稍后重试。",error:true)
            }
        }
    }

    func installConverterUpdate() {
        guard !converterUpdateBusy, let current = converterVersion, current == converterVersionAtCheck,
              let update = converterUpdate else { return }
        converterUpdateBusy = true
        let record = beginRecordedTask("更新与设置","更新 overport")
        recordTaskStep(record,stage:"下载并验证",state:"running",code:"CONVERTER_INSTALLING",message:"正在下载、验证并准备安装。")
        toast("正在下载并验证 overport \(update.version)。",info:true)
        Task { @MainActor in
            defer { converterUpdateBusy = false }
            do {
                let result = try await Task.detached(priority:.utility) {
                    try await ConverterUpdate.install(update,previous:current)
                }.value
                switch result {
                case .installed(let backup):
                    converterUpdate = nil
                    recordTaskStep(record,stage:"安装更新",state:"succeeded",code:"CONVERTER_INSTALLED",message:"更新已安装。",terminal:true)
                    toast("overport 已更新至 \(update.version)。回退副本保存在 \(backup.deletingLastPathComponent().path)。")
                case .manual(let app,let reason):
                    NSWorkspace.shared.activateFileViewerSelecting([app])
                    recordTaskStep(record,stage:"安装更新",state:"succeeded",code:"CONVERTER_MANUAL_REQUIRED",message:"更新已准备好，等待手动安装。",action:"请按提示手动安装。",terminal:true)
                    toast("\(reason)已在访达定位校验过 SHA-256、应用标识和版本的新版。请保留旧版后手动更新。",info:true)
                }
            } catch {
                recordTaskStep(record,stage:"下载并安装",state:"failed",code:"CONVERTER_INSTALL_FAILED",message:"更新未能完成。",action:"请检查网络和安装权限后重试。",terminal:true)
                toast((error as? UpdateError)?.reason ?? "无法下载或验证 overport 更新，请稍后重试。",error:true)
            }
        }
    }

    @Published private(set) var checkingUpdate = false
    @Published private(set) var installingUpdate = false
    @Published private(set) var updateProgress: Double?
    private var updateProgressID: UUID?
    @Published var confirmFullUpdate = false
    @Published private(set) var fullUpdateReason = ""
    var deltaAvailable: Bool { !(updatePlan?.deltas.isEmpty ?? true) }
    var fullUpdateSize: String {
        ByteCountFormatter.string(fromByteCount:updatePlan?.full?.size ?? 0, countStyle:.file)
    }
    var latestUpdateVersion: String? { updatePlan?.latestVersion }
    var updateReleaseNotes: [(version:String, notes:String?)] { updatePlan?.releaseNotes ?? [] }
    @Published private(set) var installedUpdateVersion: String?
    @Published private(set) var recoveringMicrophone = false
    @Published private(set) var restartingWand = false
    @Published private(set) var audioInputEnabled = AudioInputPolicy.enabled(
        explicit:UserDefaults.standard.object(forKey:"audioInputEnabled") as? Bool,
        lockedUID:UserDefaults.standard.string(forKey:"lockedInputUID"),
        monitoring:UserDefaults.standard.bool(forKey:"monitorInputLevel"),
        protection:UserDefaults.standard.bool(forKey:"protectInput"),
        reconnect:UserDefaults.standard.bool(forKey:"reconnectWandInStandby"))
    @Published private var savedProtection = UserDefaults.standard.bool(forKey:"protectInput")
    @Published private var savedWandReconnect = UserDefaults.standard.bool(forKey:"reconnectWandInStandby")
    var protectionOn:Bool {
        get { audioInputEnabled && savedProtection }
        set {
            guard audioInputEnabled else { return }
            savedProtection = newValue
            UserDefaults.standard.set(newValue,forKey:"protectInput")
            syncProtection()
        }
    }
    var reconnectWandInStandby:Bool {
        get { protectionOn && savedWandReconnect }
        set {
            guard protectionOn else { return }
            savedWandReconnect = newValue
            UserDefaults.standard.set(newValue,forKey:"reconnectWandInStandby")
            syncProtection()
        }
    }
    private let protection = InputProtection()
    private var lastWandAttempt = Date.distantPast
    private func syncProtection() {
        let active = audioInputEnabled && protectionOn
        protection.watch(active ? selectedInput : nil, enabled:active,
                         reconnect:active && reconnectWandInStandby)
    }
    @Published var microphoneDevices: [MicrophoneDevice] = []
    @Published var selectedMicrophoneID: String = UserDefaults.standard.string(forKey:"selectedMicrophoneID") ?? "" {
        didSet { if oldValue != selectedMicrophoneID { syncProtection() } }
    }
    @Published var microphoneVolume: Double = 0
    @Published var inputMuted:Bool?
    @Published var volumeSupported = false
    @Published private(set) var lockedInputUID = UserDefaults.standard.string(forKey:"lockedInputUID")
    @Published private(set) var inputLockAnimationSerial = 0
    var inputLocked:Bool { audioInputEnabled && lockedInputUID != nil }
    private var lockMonitor:Timer?
    private var lockWarning:String?
    private var lastSwitch = Date.distantPast
    private var volumeAdjustmentReport:AudioChangeReport?
    let inputLevelMeter = LiveMeter()
    @Published private var savedLevelMonitoring = UserDefaults.standard.bool(forKey:"monitorInputLevel")
    var levelMonitoring:Bool { audioInputEnabled && savedLevelMonitoring }
    @Published private(set) var levelMonitorStatus = "监测已关闭"
    private var levelMonitorTimer:Timer?
    private var levelMonitorDeviceID:String?
    private var monitorAnnouncedDeviceID:String?
    private var levelHealthDeviceID:String?
    private var levelHealth = InputLevelHealth()

    func lockInput(_ enabled:Bool) {
        guard audioInputEnabled, !recoveringMicrophone else { return }
        if enabled {
            guard let device = selectedInput else { toast("请先选择已连接的输入设备",error:true); return }
            lockedInputUID = device.key
        } else {
            lockedInputUID = nil
        }
        UserDefaults.standard.set(lockedInputUID,forKey:"lockedInputUID")
        inputLockAnimationSerial += 1
        configureInputLock()
    }

    private func configureInputLock() {
        lockMonitor?.invalidate()
        lockWarning = nil
        lastSwitch = .distantPast
        guard audioInputEnabled, inputLocked else { return }
        enforceInputLock()
        lockMonitor = Timer.scheduledTimer(withTimeInterval:2,repeats:true) { [weak self] _ in
            self?.enforceInputLock()
        }
    }

    private func enforceInputLock() {
        guard audioInputEnabled, let key = lockedInputUID else { return }
        func warn(_ reason:String) {
            if lockWarning != reason { toast(reason,error:true); lockWarning = reason }
        }
        guard let device = microphoneDevices.first(where:{ $0.key == key }) else {
            warn("锁定的麦克风已断开，等待重连。Mac 可能改用其他输入。")
            return
        }
        if MicrophoneRecovery.current(device) { lockWarning = nil; return }
        guard Date().timeIntervalSince(lastSwitch) > 0.4 else { return }
        lastSwitch = Date()
        do { try MicrophoneRecovery.enforceInput(device) }
        catch { warn("暂时无法切回锁定的麦克风，正在重试") }
    }
    private var audioObserver:AudioObjectPropertyListenerBlock?
    private var defaultInputObserver:AudioObjectPropertyListenerBlock?
    var selectedInput:MicrophoneDevice? { microphoneDevices.first { $0.key == selectedMicrophoneID } }

    func startAudioInput() {
        guard audioInputEnabled, audioObserver == nil else { return }
        AudioSystemNotifications.configure { [weak self] message in self?.toast(message,info:true) }
        protection.stateChanged = { [weak self] device,value in
            guard let self, self.audioInputEnabled, self.selectedInput == device else { return }
            self.inputMuted = value
        }
        protection.notify = { [weak self] message,failed in
            guard let self, self.audioInputEnabled, self.protectionOn else { return }
            self.toast(message,error:failed,info:!failed)
        }
        protection.interrupted = { [weak self] device,pid,valid,report in
            guard let self, self.audioInputEnabled, self.protectionOn, self.reconnectWandInStandby,
                  self.selectedInput == device, valid(), Date().timeIntervalSince(self.lastWandAttempt) > 10 else { return }
            self.restoreWand(previous:pid,valid:valid,report:report)
        }
        if levelMonitoring { startLevelMonitorTimer() }
        refreshMicrophoneDevices()
        if inputLocked { configureInputLock() }
        let block:AudioObjectPropertyListenerBlock = { [weak self] _,_ in self?.refreshMicrophoneDevices() }
        audioObserver = block
        var prop = AudioObjectPropertyAddress(mSelector:kAudioHardwarePropertyDevices,mScope:kAudioObjectPropertyScopeGlobal,mElement:0)
        AudioObjectAddPropertyListenerBlock(AudioObjectID(kAudioObjectSystemObject),&prop,.main,block)
        prop.mSelector = kAudioHardwarePropertyDefaultInputDevice
        let defaultBlock:AudioObjectPropertyListenerBlock = { [weak self] _,_ in
            self?.enforceInputLock()
        }
        defaultInputObserver = defaultBlock
        AudioObjectAddPropertyListenerBlock(AudioObjectID(kAudioObjectSystemObject),&prop,.main,defaultBlock)
    }

    func setAudioInputEnabled(_ enabled:Bool) {
        guard enabled != audioInputEnabled, !recoveringMicrophone else { return }
        audioInputEnabled = enabled
        UserDefaults.standard.set(enabled,forKey:"audioInputEnabled")
        if enabled { startAudioInput(); return }
        syncProtection()
        lockMonitor?.invalidate(); lockMonitor = nil
        levelMonitorTimer?.invalidate(); levelMonitorTimer = nil
        AudioSystemNotifications.disable()
        var prop = AudioObjectPropertyAddress(mSelector:kAudioHardwarePropertyDevices,mScope:kAudioObjectPropertyScopeGlobal,mElement:0)
        if let audioObserver { AudioObjectRemovePropertyListenerBlock(AudioObjectID(kAudioObjectSystemObject),&prop,.main,audioObserver) }
        audioObserver = nil
        prop.mSelector = kAudioHardwarePropertyDefaultInputDevice
        if let defaultInputObserver { AudioObjectRemovePropertyListenerBlock(AudioObjectID(kAudioObjectSystemObject),&prop,.main,defaultInputObserver) }
        defaultInputObserver = nil
        volumeAdjustmentReport = nil
        monitorAnnouncedDeviceID = nil
        levelHealthDeviceID = nil
        pollInputLevel()
        microphoneDevices = []
        inputMuted = nil
        volumeSupported = false
    }

    @Published private var updatePlan: LinkDeskUpdate.Plan?
    private var updateHandoffHeld = false
    private var checkedOnStart = false
    func updateBlockReason(ignoreCurrentUpdate:Bool = false) -> String? {
        if CaptureSection.blocksExit { return "截图、录屏或投屏任务尚未结束。" }
        if converterUpdateBusy { return "overport 更新尚未结束。" }
        if !cleaning.isEmpty && !["auto", "state"].contains(cleaning) { return "空间管理任务尚未结束。" }
        if fileBusy { return "文件操作尚未结束。" }
        if removing { return "卸载任务尚未结束。" }
        if !jobs.isEmpty { return "安装队列尚未结束。" }
        if pendingAction != nil { return "设备操作尚未结束。" }
        if loadingApps || !busy.isEmpty || queued != nil { return "设备操作尚未结束。" }
        if (!ignoreCurrentUpdate && installingUpdate) || installedUpdateVersion != nil { return "应用更新正在进行或等待重启。" }
        return nil
    }

    private(set) var updateAnimationStart = Date()

    func refreshMicrophoneDevices() {
        guard audioInputEnabled else { return }
        let devices = MicrophoneRecovery.devices()
        microphoneDevices = devices
        if let lockedInputUID {
            selectedMicrophoneID = lockedInputUID
            enforceInputLock()
        } else if selectedMicrophoneID.isEmpty || UInt32(selectedMicrophoneID) != nil {
            selectedMicrophoneID = devices.first(where:MicrophoneRecovery.current)?.key ?? ""
            UserDefaults.standard.set(selectedMicrophoneID,forKey:"selectedMicrophoneID")
        }
        syncProtection()
        refreshMicrophoneMetrics()
    }

    func unmuteInput() {
        guard audioInputEnabled, let device = selectedInput else { return }
        let wasMuted = MicrophoneRecovery.muted(device.id) == true
        let accepted = MicrophoneRecovery.unmute(device)
        DispatchQueue.main.asyncAfter(deadline:.now()+0.15) { [weak self] in
            guard let self, self.audioInputEnabled, self.selectedInput == device else { return }
            if wasMuted && accepted && MicrophoneRecovery.uid(device.id) == device.key &&
                MicrophoneRecovery.muted(device.id) == false {
                AudioChangeReport().record("mute:\(device.id)","\(device.name) 输入静音",from:"开",to:"关")
            }
            self.refreshMicrophoneMetrics()
            if !accepted || self.inputMuted != false {
                self.toast("未能解除静音，请检查输入设备",error:true)
            } else {
                self.toast(self.microphoneVolume == 0 && self.volumeSupported ? "已解除静音，请调高输入音量" : "已解除静音")
            }
        }
    }

    func refreshMicrophoneMetrics(includeVolume:Bool = true) {
        guard audioInputEnabled else { return }
        guard let device = selectedInput else { inputMuted = nil; volumeSupported = false; return }
        let level = MicrophoneRecovery.volume(device.id)
        volumeSupported = level != nil
        if includeVolume { microphoneVolume = Double(level ?? 0) }
        inputMuted = MicrophoneRecovery.muted(device.id)
    }

    func setMicrophoneVolume(_ value: Double) {
        guard audioInputEnabled, let device = selectedInput, MicrophoneRecovery.uid(device.id) == device.key,
              MicrophoneRecovery.setVolume(id:device.id,value:Float32(value),
                                            report:volumeAdjustmentReport ?? AudioChangeReport()) else {
            toast("无法设置输入音量",error:true)
            return
        }
        microphoneVolume = value
    }

    func setVolumeEditing(_ editing:Bool) {
        if editing {
            if volumeAdjustmentReport == nil { volumeAdjustmentReport = AudioChangeReport() }
        } else {
            volumeAdjustmentReport = nil
        }
    }

    func setLevelMonitoring(_ enabled:Bool) {
        guard audioInputEnabled else { return }
        savedLevelMonitoring = enabled
        UserDefaults.standard.set(enabled,forKey:"monitorInputLevel")
        if enabled {
            startLevelMonitorTimer()
            if AVCaptureDevice.authorizationStatus(for:.audio) == .notDetermined {
                AVCaptureDevice.requestAccess(for:.audio) { granted in
                    DispatchQueue.main.async {
                        guard self.audioInputEnabled, self.levelMonitoring else { return }
                        self.pollInputLevel()
                        if !granted { self.toast("请在系统设置中允许 VR LinkDesk 访问麦克风。",info:true) }
                    }
                }
            } else if AVCaptureDevice.authorizationStatus(for:.audio) != .authorized {
                toast("请在系统设置中允许 VR LinkDesk 访问麦克风。",info:true)
            }
        } else {
            levelMonitorTimer?.invalidate()
            levelMonitorTimer = nil
            monitorAnnouncedDeviceID = nil
            levelHealthDeviceID = nil
            pollInputLevel()
        }
    }

    private func startLevelMonitorTimer() {
        guard audioInputEnabled else { return }
        if levelMonitorTimer == nil {
            let timer = Timer(timeInterval:1,repeats:true) { [weak self] _ in self?.pollInputLevel() }
            RunLoop.main.add(timer,forMode:.common)
            levelMonitorTimer = timer
        }
        pollInputLevel()
    }

    private func pollInputLevel() {
        func setStatus(_ status:String) {
            if levelMonitorStatus != status { levelMonitorStatus = status }
        }
        func monitor(_ uid:String?) {
            guard levelMonitorDeviceID != uid else { return }
            levelMonitorDeviceID = uid
            inputLevelMeter.monitor(uid)
        }
        guard audioInputEnabled, levelMonitoring, AVCaptureDevice.authorizationStatus(for:.audio) == .authorized,
              !recoveringMicrophone else {
            monitor(nil)
            levelHealth = InputLevelHealth()
            setStatus(!audioInputEnabled || !levelMonitoring ? "监测已关闭" :
                      recoveringMicrophone ? "操作期间暂停监测" : "需要麦克风权限")
            return
        }
        guard let device = selectedInput, MicrophoneRecovery.uid(device.id) == device.key else {
            monitor(nil)
            setStatus("输入设备未连接")
            if let message = levelHealth.check(deviceAvailable:false,lastReading:nil,now:Date()) {
                AudioChangeReport().record("level-health","",to:message)
            }
            return
        }
        if MicrophoneRecovery.muted(device.id) == true || MicrophoneRecovery.volume(device.id) == 0 {
            monitor(nil)
            levelHealth = InputLevelHealth()
            setStatus("静音或输入音量为零，监测已暂停")
            return
        }
        if let previous = levelHealthDeviceID, previous != device.key { levelHealth = InputLevelHealth() }
        levelHealthDeviceID = device.key
        monitor(device.key)
        if inputLevelMeter.lastReading != nil, monitorAnnouncedDeviceID != device.key {
            monitorAnnouncedDeviceID = device.key
            AudioChangeReport().record("level-monitor","",to:"已开始监测 \(device.name) 输入电平")
        }
        let now = Date()
        if let message = levelHealth.check(deviceAvailable:true,lastReading:inputLevelMeter.lastReading,
                                           now:now) {
            AudioChangeReport().record("level-health",device.name,to:message)
        }
        if levelHealth.issue == .stalled {
            inputLevelMeter.clearStaleLevel()
            if !inputLevelMeter.changingSession, levelHealth.takeRestart(now:now) {
                inputLevelMeter.monitor(device.key)
            }
        }
        setStatus(levelHealth.issue?.detail ?? (inputLevelMeter.unavailable ? "无法读取所选设备的电平" :
                  inputLevelMeter.lastReading == nil ? "正在启动电平监测" : "正在监测输入电平"))
    }

    @Published private(set) var accessibilityAllowed = false
    private var permissionChecked = false

    func checkAccessibility(startup:Bool = false) {
        guard audioInputEnabled else { return }
        let allowed = WandRecovery.authorized()
        if accessibilityAllowed != allowed { accessibilityAllowed = allowed }
        guard startup, !permissionChecked else { return }
        permissionChecked = true
        let key = "didOfferWandAccessibility"
        guard !allowed else { return }
        toast("当前版本未获魔杖控制权限，请在「设置」中检查辅助功能。",info:true)
        if !UserDefaults.standard.bool(forKey:key) {
            UserDefaults.standard.set(true,forKey:key)
            _ = WandRecovery.authorized(prompt:true)
        }
    }

    private var navigatingNetwork = false
    func openPrivacy(network:Bool = false) {
        guard !navigatingNetwork else { return }
        checkAccessibility()
        let pane = network ? "Privacy_LocalNetwork" : "Privacy_Accessibility"
        guard let url = URL(string:"x-apple.systempreferences:com.apple.settings.PrivacySecurity.extension?\(pane)"),
              NSWorkspace.shared.open(url) else {
            toast("请打开系统设置 → 隐私与安全性 → " + (network ? "本地网络" : "辅助功能"),error:true)
            return
        }
        guard network else { return }
        // Some releases accept the URL but only open the privacy overview.
        // Request access to System Settings only on an explicit navigation action.
        if #available(macOS 27.3, *) {
            let options:[String:Any] = [
                kAXTrustedCheckOptionTargetBundleIdentifier as String:NetworkSettings.bundle,
                kAXTrustedCheckOptionPrompt.takeUnretainedValue() as String:true
            ]
            guard AXIsProcessTrustedWithOptions(options as CFDictionary) else {
                toast("如只打开隐私与安全，请允许控制系统设置后重试，或点「本地网络」。",info:true)
                return
            }
        } else if !AXIsProcessTrusted() {
            toast("若未直接跳转，请在隐私与安全中点「本地网络」。",info:true)
            return
        }
        navigatingNetwork = true
        DispatchQueue.global(qos:.userInitiated).async {
            let opened = NetworkSettings.navigate()
            DispatchQueue.main.async {
                self.navigatingNetwork = false
                if !opened { self.toast("未能确认跳转，请在隐私与安全中点「本地网络」。",info:true) }
            }
        }
    }

    func restoreWand(previous:pid_t? = nil, valid:@escaping () -> Bool = { true }, report:AudioChangeReport = AudioChangeReport()) {
        guard audioInputEnabled, !recoveringMicrophone, !restartingWand else { return }
        guard let selected = selectedInput, MicrophoneRecovery.uid(selected.id) == selected.key,
              MicrophoneRecovery.muted(selected.id) == false, (MicrophoneRecovery.volume(selected.id) ?? 0) > 0 else {
            toast("请确认所选设备未静音且输入音量大于零",error:true)
            return
        }
        checkAccessibility()
        guard accessibilityAllowed else {
            toast("请在辅助功能中允许 VR LinkDesk 后重试",info:true)
            return
        }
        lastWandAttempt = Date()
        restartingWand = true
        recoveringMicrophone = true
        pollInputLevel()
        toast("正在重连魔杖收音…",info:true)
        DispatchQueue.global(qos:.userInitiated).async {
            let result = Result {
                try WandRecovery.restart(selected,previous:previous,allowStandby:previous != nil,report:report) {
                    DispatchQueue.main.sync {
                        self.audioInputEnabled && self.selectedInput == selected && valid() &&
                            (previous == nil || (self.protectionOn && self.reconnectWandInStandby))
                    }
                }
            }
            DispatchQueue.main.async {
                self.restartingWand = false
                self.recoveringMicrophone = false
                self.pollInputLevel()
                self.refreshMicrophoneMetrics()
                switch result {
                case .success(.forwarding): self.toast("已重连魔杖转发，请讲话验证收音")
                case .success(.standby): self.toast("已重连魔杖接收，请按魔杖语音键",info:true)
                case .success(.skipped): self.toast("未确认魔杖接收状态，未执行重连。",info:true)
                case .failure(let error):
                    if report.hasChanges { report.record("wand-recovery","",to:error.localizedDescription) }
                    self.toast(error.localizedDescription,error:true)
                }
            }
        }
    }

    func recoverMicrophone() {
        guard audioInputEnabled, !recoveringMicrophone else { return }
        guard let device = microphoneDevices.first(where: { $0.key == selectedMicrophoneID }) else {
            toast("麦克风恢复失败，请先选择输入设备。",error:true)
            return
        }
        UserDefaults.standard.set(selectedMicrophoneID,forKey:"selectedMicrophoneID")
        recoveringMicrophone = true
        pollInputLevel()
        toast("正在设置默认麦克风。", info:true)
        DispatchQueue.global(qos:.utility).async {
            let report = AudioChangeReport()
            do {
                guard MicrophoneRecovery.uid(device.id) == device.key else { throw UpdateError("输入设备已变化") }
                let result = try MicrophoneRecovery.restoreDefault(id:device.id,report:report)
                DispatchQueue.main.async {
                    self.recoveringMicrophone = false
                    self.pollInputLevel()
                    self.refreshMicrophoneMetrics()
                    self.toast(result,info:true)
                }
            } catch {
                DispatchQueue.main.async {
                    self.recoveringMicrophone = false
                    self.pollInputLevel()
                    self.toast(error.localizedDescription,error:true)
                }
            }
        }
    }
    func checkForUpdate(manual:Bool = false, installWith direct:DirectSession? = nil) {
        guard !checkingUpdate, !installingUpdate, installedUpdateVersion == nil, manual || !checkedOnStart else { return }
        checkedOnStart = true
        guard let current = Bundle.main.object(forInfoDictionaryKey:"CFBundleShortVersionString") as? String else {
            if manual { toast("无法识别当前应用版本。",error:true) }
            return
        }
        updateAnimationStart = Date()
        checkingUpdate = true
        let record = manual ? beginRecordedTask("更新与设置","检查应用更新") : nil
        if let record { recordTaskStep(record,stage:"检查版本",state:"running",code:"UPDATE_CHECKING",message:"正在检查应用更新。") }
        Task { @MainActor in
            defer { checkingUpdate = false }
            do {
                async let result = LinkDeskUpdate.latest(current:current,force:manual)
                if manual { try await Task.sleep(for:.milliseconds(700)) }
                let update = try await result
                updatePlan = update
                let message = update.map { plan in
                    "最新正式版 v\(plan.latestVersion)，" + (plan.deltas.isEmpty ? plan.missingReason : "已核实 \(plan.deltas.count) 个连续增量包。")
                } ?? "当前已是最新版本。"
                if let record { recordTaskStep(record,stage:"检查版本",state:"succeeded",code:"UPDATE_CHECKED",message:message,terminal:true) }
                if let direct, update != nil {
                    checkingUpdate = false
                    installUpdate(direct:direct)
                } else if manual {
                    toast(message,error:update != nil && !deltaAvailable)
                }
            } catch {
                updatePlan = nil
                if let record { recordTaskStep(record,stage:"检查版本",state:"failed",code:"UPDATE_CHECK_FAILED",message:"无法完成更新检查。",action:"请检查网络后重试。",terminal:true) }
                if manual { toast((error as? UpdateError)?.reason ?? "无法检查 GitHub 更新，请稍后重试。",error:true) }
            }
        }
    }

    @MainActor func installUpdate(direct:DirectSession, full:Bool = false, localPatch:URL? = nil) {
        guard !checkingUpdate, !installingUpdate, let plan = updatePlan else { return }
        guard full ? plan.full != nil : !plan.deltas.isEmpty else {
            let reason = full ? "最新版本缺少可核验的完整安装包。" : plan.missingReason
            let record = beginRecordedTask("更新与设置","更新应用")
            recordTaskStep(record,stage:"准备更新",state:"failed",code:"UPDATE_ASSET_MISSING",message:reason,action:"请重新检测更新或确认下载完整安装包。",terminal:true)
            if !full && plan.full != nil {
                fullUpdateReason = reason
                confirmFullUpdate = true
            } else {
                toast(reason + "请重新检测更新。",error:true)
            }
            return
        }
        if let reason = direct.pending != nil ? "头显助手操作尚未结束。" : updateBlockReason() {
            let record = beginRecordedTask("更新与设置","更新应用")
            recordTaskStep(record,stage:"准备更新",state:"failed",code:"UPDATE_BLOCKED",message:reason,action:"请等待当前操作结束后重试。",terminal:true)
            toast(reason + "请等待当前操作结束后重试。",error:true)
            return
        }
        updateAnimationStart = Date()
        installingUpdate = true
        updateProgress = nil
        let progressID = UUID()
        updateProgressID = progressID
        let reportProgress: @MainActor @Sendable (Int64,Int64?) -> Void = { [weak self] received,total in
            guard let self, self.updateProgressID == progressID, self.installingUpdate else { return }
            self.updateProgress = total.map { min(1,max(0,Double(received) / Double($0))) }
        }
        let record = beginRecordedTask("更新与设置","更新应用")
        recordTaskStep(record,stage:"下载并验证",state:"running",code:"UPDATE_INSTALLING",message:"正在准备 v\(plan.latestVersion) 更新，\(full ? "完整安装包" : "共 \(plan.deltas.count) 个连续增量包")。")
        toast("正在下载并验证 v\(plan.latestVersion) 更新。", info:true)
        Task { @MainActor in
            defer { installingUpdate = false; updateProgress = nil; updateProgressID = nil }
            do {
                let manual = try await Task.detached(priority:.utility) {
                    let progress:@Sendable (Int64,Int64?) -> Void = { received,total in
                        DispatchQueue.main.async { reportProgress(received,total) }
                    }
                    let authorizeHandoff:@Sendable () async throws -> Void = {
                        guard try await direct.beginUpdateHandoff() else {
                            throw UpdateHandoffBlocked(reason:"头显助手操作尚未结束。请等待当前操作结束后重试。")
                        }
                        try await MainActor.run {
                            self.updateHandoffHeld = true
                            if let reason = direct.pending != nil ? "头显助手操作尚未结束。" : self.updateBlockReason(ignoreCurrentUpdate:true) {
                                throw UpdateHandoffBlocked(reason:reason + "请等待当前操作结束后重试。")
                            }
                        }
                    }
                    if full, let update = plan.full {
                        return try await update.install(progress:progress,authorizeHandoff:authorizeHandoff)
                    }
                    try await LinkDeskUpdate.installDeltaChain(plan,localPatch:localPatch,progress:progress,
                        report: { version, verified in
                            await MainActor.run {
                                self.recordTaskStep(record,stage:"增量 v\(version)",state:verified ? "succeeded" : "running",
                                    code:verified ? "UPDATE_DELTA_VERIFIED" : "UPDATE_DELTA_PREPARING",
                                    message:verified ? "v\(version) 已重建并通过签名验证。" : "正在下载、校验并重建 v\(version)。")
                            }
                        },authorizeHandoff:authorizeHandoff)
                    return nil as LinkDeskUpdate.ManualInstall?
                }.value
                if let manual {
                    if updateHandoffHeld {
                        do { try await direct.endUpdateHandoff(); updateHandoffHeld = false }
                        catch { toast("无法恢复头显助手连接，请重新启动应用。",error:true) }
                    }
                    recordTaskStep(record,stage:"安装更新",state:"succeeded",code:"UPDATE_MANUAL_REQUIRED",message:"安装包已准备好，等待手动安装。",action:"请退出应用后按提示安装。",terminal:true)
                    NSWorkspace.shared.activateFileViewerSelecting([manual.image])
                    toast("\(manual.reason)请退出 VR LinkDesk，在访达双击安装包，再将新版拖入「应用程序」。",error:true)
                } else {
                    installedUpdateVersion = plan.latestVersion
                    updatePlan = nil
                    do {
                        try LinkDeskUpdate.scheduleRelaunch()
                        recordTaskStep(record,stage:"安装更新",state:"succeeded",code:"UPDATE_INSTALLED",message:"v\(plan.latestVersion) 已安装，正在重新启动。",terminal:true)
                        NSApp.terminate(nil)
                    } catch {
                        recordTaskStep(record,stage:"重新启动",state:"failed",code:"UPDATE_RELAUNCH_FAILED",message:"更新已安装，但无法自动重启。",action:"请从应用程序重新打开。",terminal:true)
                        toast("新版已安装，但无法自动重启。请退出后从「应用程序」打开新版。",error:true)
                    }
                }
            } catch {
                if updateHandoffHeld {
                    do { try await direct.endUpdateHandoff(); updateHandoffHeld = false }
                    catch { toast("无法恢复头显助手连接，请重新启动应用。",error:true) }
                }
                let reason: String
                if let blocked = error as? UpdateHandoffBlocked {
                    reason = blocked.reason
                } else if let delta = error as? LinkDeskUpdate.DeltaFailure {
                    reason = delta.localizedDescription
                } else if let network = error as? URLError {
                    reason = "下载连接失败（\(network.errorCode)），请检查网络后重试，已下载部分可续传。"
                } else {
                    reason = (error as? UpdateError)?.reason ?? "更新文件处理失败（\((error as NSError).code)），请检查磁盘空间与安装权限。"
                }
                recordTaskStep(record,stage:error is UpdateHandoffBlocked ? "准备交接" : "下载并安装",state:"failed",code:error is UpdateHandoffBlocked ? "UPDATE_HANDOFF_BLOCKED" : "UPDATE_INSTALL_FAILED",message:reason,action:"请根据提示重试。",terminal:true)
                toast(reason,error:true)
                if !full, error is LinkDeskUpdate.DeltaFailure, plan.full != nil {
                    fullUpdateReason = reason
                    confirmFullUpdate = true
                }
            }
        }
    }

    @Published var report:CleanupReport?
    @Published var cleaning = ""
    @Published var cleanupFailure = ""
    @Published var didClean = false
    private var autoTarget:String?

    func canManageStorage(target:String) -> Bool {
        ready && link.target == target && !working && jobs.isEmpty && !loadingApps && busy.isEmpty && queued == nil
    }

    func cleanup(_ action:String, target:String, arg:String? = nil) {
        guard canManageStorage(target:target) else {
            if action != "auto" { toast("设备已切换或正在执行任务，请稍后重试。",error:true) }
            return
        }
        if action == "auto" {
            guard autoTarget != target else { return }
            autoTarget = target
        }
        fileBusy = true
        let removing = ["safe","clean"].contains(action)
        let earliestFinish = DispatchTime.now() + (removing ? 1.1 : 0)
        cleaning = action
        if !["state","auto"].contains(action) { notice = "" }
        cleanupFailure = ""
        didClean = false
        DispatchQueue.global(qos:.utility).async {
            let result = Result {
                let args = ["clean",target,action] + (arg.map { [$0] } ?? [])
                return try JSONDecoder().decode(CleanupReport.self,from:Self.run(args,script:"desk.py"))
            }
            DispatchQueue.main.asyncAfter(deadline:earliestFinish) {
                self.fileBusy = false
                self.cleaning = ""
                if removing || action == "restore" {
                    self.invalidateDirectories()
                    self.appsLoadedFor = nil
                }
                if self.showingApps { self.ensureApps() }
                guard self.link.target == target else { return }
                switch result {
                case .success(let value):
                    self.report = value
                    if removing {
                        let apps = value.cleanedApps ?? 0
                        guard let count = value.cleanedCount, let size = value.cleanedBytes,
                              count >= 0, size >= 0, apps >= 0, count > 0 || apps > 0 || size == 0 else {
                            self.cleanupFailure = "结果未核实"
                            self.toast("未收到有效的清理统计，请重新扫描。",error:true)
                            return
                        }
                        if value.unverified == true { self.cleanupFailure = "结果未核实" }
                        else { self.didClean = true }
                    }
                    let message = [value.message,value.warning].filter { !$0.isEmpty }.joined(separator:"\n")
                    if !message.isEmpty { self.toast(message,error:!value.warning.isEmpty) }
                    if ["clean","safe","restore","auto"].contains(action) { self.readInfo() }
                case .failure(let error):
                    if ["scan","auto","clean","safe"].contains(action) {
                        self.cleanupFailure = ["clean","safe"].contains(action) ? "清理失败" : "扫描失败"
                    }
                    self.toast(error.localizedDescription,error:true)
                }
            }
        }
    }

    @Published var info: DeviceInfo?
    @Published var original = false
    @Published var jobs: [Job] = []
    @Published var storages: [StorageTarget] = [StorageTarget(id:"internal",name:"内部存储",root:"/sdcard",kind:"internal",installLocation:1)]
    @Published var selectedStorageID = "internal"
    @Published var apps: [InstalledApp] = []
    private var appsLoadedFor: String?
    private var appsRequest = UUID()
    private var appsRequestTarget: String?
    @Published private(set) var appsAttemptedFor: String?
    fileprivate var directorySnapshot: (target:String, storage:String, path:String, items:[RemoteFile])?
    fileprivate var directoryCache: [FileDirectoryKey:[RemoteFile]] = [:]
    @Published fileprivate var directoryGeneration = UUID()
    fileprivate let fileThumbnails: NSCache<NSString,NSImage> = {
        let cache = NSCache<NSString,NSImage>()
        cache.countLimit = 256
        cache.totalCostLimit = 48 * 1024 * 1024
        return cache
    }()
    @Published fileprivate var protectedListings: [Data:[RemoteFile]] = [:]
    @Published fileprivate var expandedFolders: Set<Data> = []

    @Published fileprivate var rootRead: UUID?

    func preloadRoot(_ target:String) {
        guard rootRead == nil, directorySnapshot == nil, protectedListings[Data()] == nil else { return }
        let request = UUID()
        rootRead = request
        DispatchQueue.global(qos:.utility).async {
            let items = try? RemoteFile.listing(target:target,directory:"",storage:"internal")
            DispatchQueue.main.async {
                guard self.rootRead == request else { return }
                defer { self.rootRead = nil }
                guard self.link.target == target, let items else { return }
                self.protectedListings[Data()] = items
                if self.directorySnapshot == nil { self.directorySnapshot = (target, "internal", "", items) }
            }
        }
    }

    func invalidateDirectories() {
        rootRead = nil
        directorySnapshot = nil
        directoryGeneration = UUID()
        directoryCache.removeAll()
        fileThumbnails.removeAllObjects()
        protectedListings.removeAll()
        expandedFolders.removeAll()
    }

    func ensureApps() {
        if appsLoadedFor != link.target { loadApps() }
    }
    private struct CachePage: Decodable { let before:Int64; let message:String }
    private struct CacheCheck {
        let before: Int64
        var after: Int64?
    }
    @Published private var cacheChecks: [String:[String:CacheCheck]] = [:]
    @Published var fileBusy = false
    @Published var loadingApps = false
    @Published var removing = false
    @Published var cancelling = false
    @Published var history = (try? JSONDecoder().decode([Record].self,from:UserDefaults.standard.data(forKey:"history") ?? Data())) ?? []
    var clearableLogIDs: Set<UUID> {
        Set(history.filter { $0.events?.last?.terminal != false }.map { $0.id })
    }

    func clearLogs(_ ids:Set<UUID>) {
        history.removeAll { ids.contains($0.id) && $0.events?.last?.terminal != false }
        if history.isEmpty || !(UserDefaults.standard.object(forKey:"keepHistory") as? Bool ?? true) {
            UserDefaults.standard.removeObject(forKey:"history")
        } else {
            UserDefaults.standard.set(try? JSONEncoder().encode(history),forKey:"history")
        }
        toast("已清空已结束的操作日志。")
    }

    private var knownApplicationSnapshots: [String:RecordedApplication] = [:]
    var showingApps = false
    private var readingInfo = false
    private var running: Process?
    var working: Bool { fileBusy || jobs.contains { $0.waitingFor == nil } || removing || installingUpdate || installedUpdateVersion != nil }

    private func record(_ name:String, _ result:String) {
        guard UserDefaults.standard.object(forKey:"keepHistory") as? Bool ?? true else { return }
        history.insert(Record(id:UUID(),date:Date(),name:name,result:result),at:0)
        history = Array(history.prefix(100))
        UserDefaults.standard.set(try? JSONEncoder().encode(history),forKey:"history")
    }

    func beginRecordedTask(_ category:String, _ title:String) -> NativeTaskRecord {
        let task = NativeTaskRecord(category:category,title:title)
        recordTaskStep(task,stage:"开始",state:"running",code:"TASK_STARTED",message:"正在执行。")
        return task
    }

    func recordTaskStep(_ task:NativeTaskRecord, stage:String, state:String, code:String,
                        message:String, action:String = "", terminal:Bool = false) {
        let now = Date().timeIntervalSince1970
        let event = TaskRecordEvent(id:UUID().uuidString.replacingOccurrences(of:"-",with:"").lowercased(),
            taskId:task.id, category:task.category, task:task.title, stage:stage, state:state,
            code:code, message:message, action:action, at:now, startedAt:task.startedAt,
            elapsedMs:max(0,Int((now - task.startedAt) * 1000)), terminal:terminal)
        if event.safe { acceptTaskEvents([event]) }
    }

    private var headsetLogsPending = false
    private var nextHeadsetLogCheck = Date.distantPast

    func pollHeadsetLogs() {
        guard !headsetLogsPending, ready, link.usb, !busy.hasSuffix("-companion"),
              let token = link.autoToken, !token.isEmpty, Date() >= nextHeadsetLogCheck,
              TaskEventInbox.directory != nil,
              UserDefaults.standard.object(forKey:"keepHistory") as? Bool ?? true else { return }
        headsetLogsPending = true
        nextHeadsetLogCheck = Date().addingTimeInterval(8)
        DispatchQueue.global(qos:.utility).async {
            _ = try? Self.run(["headset-logs",token])
            DispatchQueue.main.async { self.headsetLogsPending = false }
        }
    }

    func consumeTaskEvents() {
        acceptTaskEvents(Self.takeEvents(TaskEventInbox.directory))
    }

    private static func takeEvents(_ folder:URL?) -> [TaskRecordEvent] {
        guard let directory = folder,
              let files = try? FileManager.default.contentsOfDirectory(at:directory,
                    includingPropertiesForKeys:[.isRegularFileKey,.isSymbolicLinkKey]) else { return [] }
        var incoming: [TaskRecordEvent] = []
        for file in files where file.pathExtension == "json" {
            guard file.deletingPathExtension().lastPathComponent.range(of:#"^[0-9a-f]{32}$"#,
                    options:.regularExpression) != nil,
                  let attrs = try? file.resourceValues(forKeys:[.isRegularFileKey,.isSymbolicLinkKey]),
                  attrs.isRegularFile == true, attrs.isSymbolicLink != true else { continue }
            if let data = try? Data(contentsOf:file), data.count <= 80 * 1024,
               let event = try? JSONDecoder().decode(TaskRecordEvent.self,from:data), event.safe,
               event.id == file.deletingPathExtension().lastPathComponent {
                incoming.append(event)
            }
            try? FileManager.default.removeItem(at:file)
        }
        return incoming
    }

    private func acceptTaskEvents(_ incoming:[TaskRecordEvent]) {
        guard UserDefaults.standard.object(forKey:"keepHistory") as? Bool ?? true else { return }
        let changed = TaskRecordStore.merge(incoming,into:&history)
        let filled = TaskRecordStore.backfill(&history,from:Array(knownApplicationSnapshots.values))
        if changed || filled {
            UserDefaults.standard.set(try? JSONEncoder().encode(history),forKey:"history")
        }
    }

    private func rememberApplications(_ entries:[InstalledApp]) {
        guard UserDefaults.standard.object(forKey:"keepHistory") as? Bool ?? true else { return }
        let snapshots = entries.compactMap { app -> RecordedApplication? in
            var snapshot = RecordedApplication(package:app.package,name:app.name,icon:app.icon)
            if !snapshot.valid { snapshot.icon = "" }
            return snapshot.valid ? snapshot : nil
        }
        for app in snapshots {
            knownApplicationSnapshots[app.package] = app.fillingMissing(from:knownApplicationSnapshots[app.package])
        }
        if TaskRecordStore.backfill(&history,from:snapshots) {
            UserDefaults.standard.set(try? JSONEncoder().encode(history),forKey:"history")
        }
    }

    func readInfo() {
        guard link.target != nil, !readingInfo else { return }
        readingInfo = true
        DispatchQueue.global().async {
            let value = try? JSONDecoder().decode(DeviceInfo.self,from:Self.run(["info"],script:"desk.py"))
            DispatchQueue.main.async {
                self.readingInfo = false
                self.info = value?.token == self.link.target ? value : nil
            }
        }
    }

    func loadStorages() {
        guard let target = link.target else { return }
        DispatchQueue.global(qos:.userInitiated).async {
            struct Reply: Decodable { let token:String; let targets:[StorageTarget] }
            let result = Result { try JSONDecoder().decode(Reply.self,from:Self.run(["storages",target],script:"desk.py")) }
            DispatchQueue.main.async {
                guard self.link.target == target else { return }
                if case .success(let reply) = result, reply.token == target, !reply.targets.isEmpty {
                    self.storages = reply.targets
                    if !reply.targets.contains(where: { $0.id == self.selectedStorageID }) { self.selectedStorageID = "internal" }
                } else {
                    self.storages = [StorageTarget(id:"internal",name:"内部存储",root:"/sdcard",kind:"internal",installLocation:1)]
                    self.selectedStorageID = "internal"
                }
            }
        }
    }

    func loadApps(recheckCache:Bool = false) {
        guard cleaning.isEmpty, let target = link.target,
              !loadingApps || appsRequestTarget != target else { return }
        let request = UUID()
        appsRequest = request
        appsRequestTarget = target
        loadingApps = true
        DispatchQueue.global().async {
            struct Batch: Decodable { let stage:String; let apps:[InstalledApp] }
            var completed = false
            var receivedBasic = false
            let result = Result {
                let pipe = Pipe()
                let process = try Self.process(["apps-stream",target],script:"desk.py",pipe:pipe)
                try process.run()
                var pending = Data()
                while true {
                    let chunk = pipe.fileHandleForReading.availableData
                    if chunk.isEmpty { break }
                    pending.append(chunk)
                    while let newline = pending.firstIndex(of:10) {
                        let line = Data(pending[..<newline])
                        pending.removeSubrange(...newline)
                        guard let batch = try? JSONDecoder().decode(Batch.self,from:line),
                              batch.stage == "basic" || batch.stage == "complete" else { continue }
                        if batch.stage == "complete" { completed = true }
                        if batch.stage == "basic" { receivedBasic = true }
                        let packages = batch.apps.sorted { $0.title.localizedStandardCompare($1.title) == .orderedAscending }
                        DispatchQueue.main.async {
                            guard self.appsRequest == request, self.link.target == target else { return }
                            if batch.stage == "basic" {
                                self.loadingApps = false
                                self.appsAttemptedFor = target
                                self.appsLoadedFor = target
                                self.apps = packages
                            } else {
                                if recheckCache, let checks = self.cacheChecks[target] {
                                    let sizes = Dictionary(packages.compactMap { app in
                                        app.cacheSize.flatMap { $0 >= 0 ? (app.package,$0) : nil }
                                    },uniquingKeysWith:{ first,_ in first })
                                    self.cacheChecks[target] = checks.reduce(into:[:]) { updated, entry in
                                        updated[entry.key] = CacheCheck(before:entry.value.before,after:sizes[entry.key])
                                    }
                                }
                                self.apps = packages
                                self.rememberApplications(packages)
                            }
                        }
                    }
                }
                process.waitUntilExit()
                guard process.terminationStatus == 0, completed else {
                    throw NSError(domain:"PICO",code:1,userInfo:[NSLocalizedDescriptionKey:"未能读取完整应用信息，请刷新重试。"])
                }
            }
            let needsLoadingReset = !receivedBasic
            DispatchQueue.main.async {
                guard self.appsRequest == request, self.link.target == target else { return }
                self.appsRequestTarget = nil
                if case .failure(let error) = result {
                    if needsLoadingReset { self.loadingApps = false }
                    self.appsAttemptedFor = target
                    self.toast(error.localizedDescription,error:true)
                }
            }
        }
    }

    func cacheChange(for package:String) -> Int64? {
        guard let target = link.target, let check = cacheChecks[target]?[package], let after = check.after else { return nil }
        return after - check.before
    }

    func openCacheSettings(_ app:InstalledApp) {
        guard let target = link.target, ready, !working, !loadingApps, busy.isEmpty, queued == nil,
              app.cacheIssue == nil else { return }
        loadingApps = true
        notice = ""
        pendingAction = "正在打开头显应用设置…"
        DispatchQueue.global().async {
            let result = Result { try JSONDecoder().decode(CachePage.self,from:Self.run(["deep",target,app.package],script:"desk.py")) }
            DispatchQueue.main.async {
                self.pendingAction = nil
                self.loadingApps = false
                guard self.link.target == target else { self.loadApps(); return }
                switch result {
                case .success(let page):
                    self.cacheChecks[target,default:[:]][app.package] = CacheCheck(before:page.before)
                    self.toast(page.message)
                case .failure(let error): self.toast(error.localizedDescription,error:true)
                }
            }
        }
    }

    func diagnose(_ package:String) {
        guard let target = link.target, !working, !loadingApps else { return }
        loadingApps = true
        notice = ""
        pendingAction = "正在诊断应用…"
        DispatchQueue.global().async {
            let result = Result { try JSONDecoder().decode(String.self,from:Self.run(["diagnose",target,package],script:"desk.py")) }
            DispatchQueue.main.async {
                self.pendingAction = nil
                self.loadingApps = false
                guard self.link.target == target else { self.loadApps(); return }
                switch result {
                case .success(let message):
                    self.toast(message)
                case .failure(let error): self.toast(error.localizedDescription,error:true)
                }
            }
        }
    }

    func uninstall(_ package:String, target:String) {
        guard link.target == target, apps.contains(where:{ $0.package == package }), !working, busy.isEmpty, queued == nil else {
            toast("设备或任务状态已改变，请刷新后重试。",error:true); return
        }
        appsRequest = UUID()
        appsRequestTarget = nil
        rememberApplications(apps.filter { $0.package == package })
        removing = true
        notice = ""
        DispatchQueue.global().async {
            let result = Result { try Self.run(["uninstall",target,package],script:"desk.py") }
            DispatchQueue.main.async {
                self.removing = false
                self.appsLoadedFor = nil
                switch result {
                case .success:
                    self.cacheChecks[target]?[package] = nil
                    self.toast("卸载成功")
                case .failure(let error): self.toast(error.localizedDescription,error:true)
                }
                self.loadApps()
                self.perform(quiet:true)
            }
        }
    }

    static func installationURL(_ url:URL) -> URL? {
        guard url.isFileURL,
              let values = try? url.resourceValues(forKeys:[.isDirectoryKey,.isRegularFileKey,.isSymbolicLinkKey]),
              values.isSymbolicLink != true else { return nil }
        if values.isDirectory == true { return URL(fileURLWithPath:url.path, isDirectory:true) }
        guard values.isRegularFile == true, ["apk","zip"].contains(url.pathExtension.lowercased()) else { return nil }
        return url
    }

    @discardableResult func enqueue(_ urls:[URL]) -> Bool {
        guard !installingUpdate, installedUpdateVersion == nil else {
            toast("正在更新，请等待应用自动重启后再安装。",error:true)
            return false
        }
        guard let token = link.target, busy.isEmpty, !removing, !fileBusy, queued == nil else {
            toast("请先在“我的设备”中确认头显已连接且空闲。",error:true); return false
        }
        let previous = jobs.count
        for source in urls {
            guard let url = Self.installationURL(source) else {
                toast("仅支持 APK、ZIP 或解压后的整个文件夹。",error:true); continue
            }
            guard !jobs.contains(where:{ $0.url == url }) else { continue }
            jobs.append(Job(url:url,token:token,original:original,storage:selectedStorageID))
        }
        guard jobs.count > previous else { return false }
        original = false
        next()
        return true
    }

    func cancel(_ job:Job) {
        if jobs.first?.id == job.id && running != nil {
            guard jobs[0].percent < 78 else { return }
            cancelling = true
            if let running, running.isRunning { running.terminate() }
        } else {
            jobs.removeAll { $0.id == job.id }
            record("安装头显应用","已取消")
        }
    }

    private struct Progress: Decodable {
        let percent:Int, message:String
        let output:String?, stamp:String?
    }

    static var converter: URL? {
        let id = ConverterUpdate.bundleID
        let installed = ConverterUpdate.installedApp
        if Bundle(url:installed)?.bundleIdentifier == id { return installed }
        return NSWorkspace.shared.urlForApplication(withBundleIdentifier:id)
    }

    private func observe(_ id:UUID) {
        DispatchQueue.main.asyncAfter(deadline:.now()+2) { [weak self] in
            guard let self, let i = self.jobs.firstIndex(where:{$0.id == id}),
                  let file = self.jobs[i].waitingFor else { return }
            if (self.jobs[i].deadline ?? .distantPast) <= Date() {
                self.jobs.remove(at:i)
                let message = "30 分钟内未收到转换结果，请转换后重新拖入"
                self.record("安装头显应用",message)
                self.toast(message,error:true)
            } else if FileManager.default.fileExists(atPath:file.path) {
                self.jobs[i].waitingFor = nil
                self.jobs[i].message = "转换结果已就绪"
            } else {
                self.observe(id)
                return
            }
            self.next()
        }
    }

    private func next() {
        guard !installingUpdate, installedUpdateVersion == nil, running == nil, let i = jobs.firstIndex(where:{$0.waitingFor == nil}) else { return }
        if !busy.isEmpty || removing || fileBusy || queued != nil {
            DispatchQueue.main.asyncAfter(deadline:.now()+1) { [weak self] in self?.next() }
            return
        }
        if i != 0 { let ready = jobs.remove(at:i); jobs.insert(ready,at:0) }
        let job = jobs[0]
        let pipe = Pipe()
        let process: Process
        do {
            process = try Self.process([job.original ? "install-original" : "install",job.token,job.url.path,job.stamp ?? "",job.storage],script:"desk.py",pipe:pipe)
            try process.run()
        } catch {
            finish(job,"无法启动安装工具",failed:true)
            return
        }
        running = process
        jobs[0].message = "正在检查应用"
        DispatchQueue.global(qos:.userInitiated).async {
            var pending = Data(), problem = ""
            var deferred: Progress?
            func consume(_ line:Data) {
                if let event = try? JSONDecoder().decode(Progress.self,from:line) {
                    if event.output != nil { deferred = event; return }
                    DispatchQueue.main.async {
                        guard self.jobs.first?.id == job.id else { return }
                        self.jobs[0].percent = min(100,max(0,event.percent))
                        self.jobs[0].message = event.message
                    }
                } else if !line.isEmpty { problem = String(decoding:line,as:UTF8.self) }
            }
            let handle = pipe.fileHandleForReading
            while true {
                let chunk = handle.availableData
                if chunk.isEmpty { break }
                pending.append(chunk)
                while let newline = pending.firstIndex(of:10) {
                    consume(Data(pending[..<newline]))
                    pending.removeSubrange(...newline)
                }
            }
            consume(pending)
            process.waitUntilExit()
            let failed = process.terminationStatus != 0
            DispatchQueue.main.async { [problem,deferred] in
                if process.terminationStatus == 42, deferred != nil, !self.cancelling {
                    self.running = nil
                    let message = "请先在 overport 完成 Quest 转 PICO，再拖入转换后的 APK 或文件夹安装。"
                    self.jobs.removeFirst()
                    self.toast(message,error:true)
                    self.next()
                    return
                }
                let message = failed ? (problem.isEmpty ? (self.cancelling ? "已取消" : "安装失败") : problem) : (job.original ? "原包已安装，未验证运行" : "安装成功")
                self.finish(job,message,failed:failed && !message.contains("已取消"))
            }
        }
    }

    private func finish(_ job:Job, _ message:String, failed:Bool) {
        let wasStarted = running != nil
        running = nil
        cancelling = false
        jobs.removeFirst()
        appsLoadedFor = nil
        if !wasStarted { record("安装头显应用","无法启动安装工具。") }
        toast(job.url.lastPathComponent + " · " + message,error:failed)
        if jobs.isEmpty {
            perform(quiet:true)
            if showingApps { loadApps() }
        } else { DispatchQueue.main.async { self.next() } }
    }

    @Published var link = Link()
    private(set) var lastLinkCheck:Date?
    private(set) var savedIdentity:[String:String]?
    private(set) var savedIdentityToken:String?
    private(set) var previousDebugging:(token:String,enabled:Bool,at:Date)?
    private var expectedHeadset:String? {
        link.target ?? (link.autoToken?.isEmpty == false ? link.autoToken : directSession?.status?.headsetToken)
    }
    @Published var busy = ""
    @Published var notice = ""
    @Published var failed = false
    @Published var informational = false
    @Published var ready = false
    @Published private(set) var autoReconnectActive = false
    @Published var directPairingToken: String?
    @Published fileprivate var navigation: (id:UUID,page:Page,step:DeviceFlowStepID?,assistant:Bool)?
    fileprivate func navigate(_ page:Page, step:DeviceFlowStepID? = nil, assistant:Bool = false) {
        navigation = (UUID(),page,step,assistant)
    }
    @Published fileprivate var disconnectRequest: DeviceFlowRequest?
    fileprivate var disconnectFromMenu = false
    weak var directSession: DirectSession?
    @Published private(set) var cancellingConnection = false
    func cancelConnection() {
        guard connectionOperation == "connect", !cancellingConnection else { return }
        if queued?.op == "connect" {
            recordCancellation("手动连接 Wi-Fi",menu:queued?.menu == true)
            queued = nil
            toast("已取消连接。",info:true)
        } else {
            cancellingConnection = true
        }
    }
    func recordCancellation(_ name:String,menu:Bool = false) {
        let task = beginRecordedTask("连接与配对",(menu ? "菜单 · " : "") + name)
        recordTaskStep(task,stage:"取消",state:"cancelled",code:"USER_CANCELLED",message:"操作已取消。",terminal:true)
    }
    private func finishConnection(_ task:NativeTaskRecord, cancelling:Bool, confirmed:Bool, usb:Bool = false) {
        let code = cancelling ? (confirmed ? "USER_CANCELLED" : "WIFI_CANCEL_UNCONFIRMED") :
            (confirmed ? "TASK_COMPLETED" : "WIFI_NOT_VERIFIED")
        let message = cancelling ? (confirmed ? "已取消连接。" : "未能确认取消结果，请检查 Wi-Fi 状态。") :
            (confirmed ? (usb ? "Wi-Fi 已连接，可以拔下 USB。" : "Wi-Fi 已连接。") : "尚未核验无线连接，请重新检测。")
        recordTaskStep(task,stage:cancelling ? "取消" : "核验连接",
            state:confirmed ? (cancelling ? "cancelled" : "succeeded") : "failed",
            code:code,message:message,terminal:true)
        toast(message,error:!confirmed,info:cancelling && confirmed)
    }
    private var checkedCompanionConnection: CompanionConnection?
    @Published private var repairedHeadsets = Set(UserDefaults.standard.stringArray(forKey:"repairedHeadsets") ?? [])
    @Published private var availableCompanionToken:String?
    private var availableCompanionGeneration:String?
    private(set) var companionAnimationStart = Date()
    var companionUpdateAvailable:Bool {
        availableCompanionToken != nil && availableCompanionToken == link.companionTarget(directSession?.status) &&
            availableCompanionGeneration == directSession?.status?.pairingGeneration
    }

    func clearCompanionOffer() {
        availableCompanionToken = nil
        availableCompanionGeneration = nil
    }

    private func finishCompanionOperation(_ op:String, token:String?, message:String, problem:Bool) {
        guard let token, link.companionTarget(directSession?.status) == token else {
            clearCompanionOffer()
            toast("头显连接已变化，请重新检查助手更新。",error:true)
            return
        }
        if problem {
            toast((op == "check-companion" ? "检查头显助手失败，" : "更新头显助手失败，") + message,error:true)
        } else if op == "update-companion" {
            clearCompanionOffer()
            toast(message.isEmpty ? "头显助手更新完成。" : message,info:message.contains("版本更高"))
        } else if let check = CompanionVersionCheck(rawValue:message) {
            clearCompanionOffer()
            if check == .available {
                availableCompanionGeneration = directSession?.status?.pairingGeneration
                availableCompanionToken = token
            }
            toast(check.message,error:check == .missing,info:check == .newer || check == .available)
        } else {
            toast("未能识别头显助手版本，请重新检查。",error:true)
        }
    }
    var companionCandidate: CompanionConnection? {
        guard ready, !linkCheckPending, !working, busy.isEmpty, !polling, directSession?.pending == nil,
              directSession?.pairingAwaitingStatus != true, directSession?.status?.awaitingConfirmation != true,
              directPairingToken == nil, let connection = link.companionConnection,
              link.companionTarget(directSession?.status) == connection.token,
              connection != checkedCompanionConnection else { return nil }
        return connection
    }

    private func observeCompanionConnection(_ current:Link) {
        if current.companionConnection == nil && current.wifiVerificationPending != true {
            checkedCompanionConnection = nil
        }
        if current.companionTarget(directSession?.status) != availableCompanionToken {
            clearCompanionOffer()
        }
    }

    private func checkCompanionIfNeeded() {
        guard let connection = companionCandidate else { return }
        checkedCompanionConnection = connection
        perform("repair-companion",token:connection.token)
    }

    var currentPairingNeedsRepair: Bool {
        guard let token = link.target else { return false }
        return repairedHeadsets.contains(token)
    }

    func acknowledgeVerifiedPairing(_ token: String) {
        if repairedHeadsets.remove(token) != nil {
            UserDefaults.standard.set(repairedHeadsets.sorted(),forKey:"repairedHeadsets")
        }
    }

    private var polling = false
    private var statusFailures = 0
    @Published private(set) var linkCheckPending = false
    func acceptStatusFailure(_ error:Error, actionError:String?, quiet:Bool) -> Bool {
        statusFailures += 1
        let retain = ready && statusFailures < 3
        linkCheckPending = retain
        if !quiet || (!retain && notice.isEmpty) {
            let detail = error is DecodingError ? "未能读取连接状态，请刷新重试。" : error.localizedDescription
            toast(actionError.flatMap { $0.isEmpty ? nil : $0 } ?? detail,error:true)
        }
        return retain
    }
    private var lastLinkObservation = ""
    @Published private var queued: (op: String, token: String?, menu:Bool, target:String?, generation:String?, completed: ((Link) -> Void)?)?
    var connectionOperation: String { queued?.op ?? busy }
    private var expiry: DispatchWorkItem?
    func toast(_ text: String, error: Bool = false, info: Bool = false) {
        informational = info
        expiry?.cancel()
        notice = text
        failed = error
        let task = DispatchWorkItem { [weak self] in self?.notice = "" }
        expiry = task
        DispatchQueue.main.asyncAfter(deadline: .now() + (error ? 6 : 3), execute: task)
    }

    private func observeConnection(_ current:Link, refresh:Bool, menu:Bool) {
        guard let steps = current.connectionLog, !steps.isEmpty else { return }
        let fingerprint = (current.target ?? current.autoToken ?? "") + ":" + steps.map(\.observationKey).joined(separator:":")
        guard refresh || fingerprint != lastLinkObservation else { return }
        lastLinkObservation = fingerprint
        let task = beginRecordedTask("连接与配对",refresh ? (menu ? "菜单 · 刷新设备状态" : "刷新设备状态") : "设备连接状态")
        for (index, step) in steps.enumerated() {
            recordTaskStep(task,stage:step.stage,state:step.state,code:step.code,
                message:step.message,action:step.action,terminal:index == steps.count - 1)
        }
    }

    static func process(_ args:[String], script:String, pipe:Pipe) throws -> Process {
        guard let resources = Bundle.main.resourceURL else {
            throw NSError(domain:"PICO",code:2,userInfo:[NSLocalizedDescriptionKey:"找不到应用资源，请重新解压。"])
        }
        let p = Process()
        p.executableURL = resources.appendingPathComponent("bin/python3.12")
        p.arguments = ["-I", "-S", "-B", "-u", resources.appendingPathComponent(script).path] + args
        var environment = ProcessInfo.processInfo.environment
        environment["PATH"] = resources.appendingPathComponent("bin").path + ":/usr/bin:/bin"
        environment["LINKDESK_AUTO_TRANSPORT"] = "1"
        if let directory = TaskEventInbox.directory { environment["LINKDESK_TASK_EVENTS_DIR"] = directory.path }
        environment["FORGE_ROOT"] = FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/Application Support/PICO LinkDesk").path
        p.environment = environment
        p.standardOutput = pipe
        p.standardError = pipe
        return p
    }

    static func run(_ args:[String], script:String = "wireless.py", menu:Bool = false, manual:NativeTaskRecord? = nil) throws -> Data {
        let pipe = Pipe()
        let p = try process(args,script:script,pipe:pipe)
        if let manual {
            p.environment?.removeValue(forKey:"LINKDESK_TASK_EVENTS_DIR")
            if let directory = manual.inbox {
                try? FileManager.default.createDirectory(at:directory,withIntermediateDirectories:false,attributes:[.posixPermissions:0o700])
                p.environment?["LINKDESK_TASK_EVENTS_DIR"] = directory.path
            }
        }
        if menu { p.environment?["LINKDESK_ACTION_SOURCE"] = "menu" }
        do { try p.run() } catch { throw NSError(domain:"PICO",code:3,userInfo:[NSLocalizedDescriptionKey:"无法运行连接工具，请检查本机执行权限。"]) }
        let data = pipe.fileHandleForReading.readDataToEndOfFile()
        p.waitUntilExit()
        if p.terminationStatus != 0 {
            let msg = String(decoding: data, as: UTF8.self).split(separator:"\n").last.map(String.init).flatMap { $0.range(of:"[一-龥]",options:.regularExpression) == nil ? nil : $0 }
            throw NSError(domain:"PICO", code:1, userInfo:[NSLocalizedDescriptionKey:msg ?? "请检查头显和数据线。"])
        }
        return data
    }
    @Published private(set) var readingQR = false
    @Published private(set) var qrImage: NSImage?
    private var qrCleanup: (target:String, path:String)?

    @Published fileprivate var pendingAction: String?
    var pendingNotice: String? {
        if let pendingAction { return pendingAction }
        if busy == "select-usb" { return "正在核验所选头显…" }
        if busy == "auto-on" { return "正在设置无线调试自动重连…" }
        if busy == "check-companion" || busy == "repair-companion" { return "正在检查头显助手…" }
        if busy == "update-companion" { return "正在更新头显助手…" }
        if busy == "auto-off" { return "正在关闭自动重连…" }
        if readingQR { return "正在截取头显画面并识别二维码…" }
        if !cleaning.isEmpty && !["state","auto"].contains(cleaning) { return "正在处理空间管理任务…" }
        if removing { return "正在卸载应用…" }
        return nil
    }

    private static func discardQR(_ target:String, _ path:String?) {
        guard let path, !path.isEmpty else { return }
        DispatchQueue.global(qos:.utility).async { _ = try? Self.run(["qr-cleanup", target, path], script:"desk.py") }
    }

    func showQRCode() {
        guard !readingQR, qrImage == nil else { return }
        guard let target = link.target, ready, !working else { toast("请先连接并等待头显空闲。", error:true); return }
        readingQR = true
        notice = ""
        DispatchQueue.global(qos:.userInitiated).async {
            struct Reply: Decodable { let image:String; let cleanupPath:String? }
            let result = Result { () throws -> (NSImage, String?) in
                let data = try Self.run(["qr", target], script:"desk.py")
                let reply = try? JSONDecoder().decode(Reply.self, from:data)
                guard let reply, let bytes = Data(base64Encoded:reply.image), let image = NSImage(data:bytes) else {
                    Self.discardQR(target, reply?.cleanupPath)
                    throw NSError(domain:"PICO", code:1, userInfo:[NSLocalizedDescriptionKey:"未能读取头显二维码。"])
                }
                guard let focused = focusQRCode(image) else {
                    Self.discardQR(target, reply.cleanupPath)
                    throw NSError(domain:"PICO",code:1,userInfo:[NSLocalizedDescriptionKey:"没检测到完整二维码，请将二维码完整移入头显画面后重试。"])
                }
                return (focused, reply.cleanupPath)
            }
            DispatchQueue.main.async {
                self.readingQR = false
                guard self.ready, self.link.target == target else {
                    if case .success(let pair) = result { Self.discardQR(target, pair.1) }
                    self.toast("头显连接已变化，请重新读取二维码。",error:true)
                    return
                }
                switch result {
                case .success(let (image,path)):
                    self.qrCleanup = path.map { (target,$0) }
                    self.qrImage = image
                case .failure(let error): self.toast(error.localizedDescription,error:true)
                }
            }
        }
    }
    func clearQRCode() {
        qrImage = nil
        if let cleanup = qrCleanup { Self.discardQR(cleanup.target, cleanup.path) }
        qrCleanup = nil
    }
    func clearCaptureFiles(_ operation:String, target:String) {
        guard ready, link.target == target, !fileBusy else { toast("请先连接头显并等待当前操作完成。",error:true); return }
        fileBusy = true
        notice = ""
        pendingAction = operation == "clear-screenshots" ? "正在清理头显截图…" : "正在清理头显录屏…"
        DispatchQueue.global(qos:.utility).async {
            do {
                struct Reply: Decodable { let count:Int }
                let reply = try JSONDecoder().decode(Reply.self,from:Self.run([operation,target],script:"desk.py"))
                DispatchQueue.main.async { self.invalidateDirectories(); self.pendingAction = nil; self.fileBusy = false; self.toast("已清理 \(reply.count) 个文件") }
            } catch { DispatchQueue.main.async { self.pendingAction = nil; self.fileBusy = false; self.toast(error.localizedDescription,error:true) } }
        }
    }
    func writeClipboard() {
        guard let target = link.target, let text = NSPasteboard.general.string(forType:.string), !text.isEmpty else { toast("电脑剪贴板没有可发送的文本。",error:true); return }
        DispatchQueue.global().async { do { _ = try Self.run(["clipboard-write",target,text],script:"desk.py"); DispatchQueue.main.async { self.toast("已发送到头显剪贴板") } } catch { DispatchQueue.main.async { self.toast(error.localizedDescription,error:true) } } }
    }
    func sendClipboardText(_ text:String, target:String) {
        guard !text.isEmpty else { toast("请输入要发送的文本。",error:true); return }
        DispatchQueue.global().async { do { _ = try Self.run(["clipboard-write",target,text],script:"desk.py"); DispatchQueue.main.async { self.toast("已发送到头显剪贴板") } } catch { DispatchQueue.main.async { self.toast(error.localizedDescription,error:true) } } }
    }
    func readClipboard() {
        guard let target = link.target else { return }
        DispatchQueue.global().async { do {
            let data = try Self.run(["clipboard-read",target],script:"desk.py")
            struct Reply: Decodable { let text:String }
            guard let text = try? JSONDecoder().decode(Reply.self,from:data).text, !text.isEmpty else {
                throw NSError(domain:"PICO",code:1,userInfo:[NSLocalizedDescriptionKey:"头显剪贴板没有可读取的文本。"])
            }
            DispatchQueue.main.async { NSPasteboard.general.clearContents(); NSPasteboard.general.setString(text,forType:.string); self.toast("已读取头显剪贴板") }
        } catch { DispatchQueue.main.async { self.toast(error.localizedDescription,error:true) } } }
    }

    func showDirectPairing() {
        guard directPairingToken == nil else { return }
        guard !["repair-companion","check-companion","update-companion"].contains(connectionOperation) else {
            toast("正在处理头显助手，请稍候再配对。",info:true)
            return
        }
        guard link.autoAvailable == true, let token = link.autoToken, !token.isEmpty else {
            toast("请用 USB 连接头显并允许调试，确认电脑和头显已接入同一 Wi-Fi。",info:true)
            return
        }
        directPairingToken = token
    }

    func perform(_ op: String = "status", quiet: Bool = false, token: String? = nil, menu:Bool = false, cancellingTask:NativeTaskRecord? = nil, completed: ((Link) -> Void)? = nil) {
        if let task = cancellingTask, polling || !busy.isEmpty || working {
            finishConnection(task,cancelling:true,confirmed:false)
            return
        }
        // Mode preferences do not change the transport already bound by the background scan.
        guard op != "enable", busy.isEmpty, !working || (cleaning == "auto" && op.hasPrefix("prefer-")) else { return }
        let targetAtStart = expectedHeadset
        let generation = directSession?.status?.pairingGeneration
        if polling {
            if !quiet && queued == nil { queued = (op, token, menu, targetAtStart, generation, completed) }
            return
        }
        if op == "select-usb" {
            guard ready, let token, HeadsetIdentity.choices(link.usbChoices).contains(where: { $0.token == token }) else {
                toast("USB 设备列表已变化，请重新选择头显。",error:true)
                return
            }
        }
        let automaticCompanion = op == "repair-companion"
        let companionOperation = op == "check-companion" || op == "update-companion"
        if op == "update-companion", !companionUpdateAvailable {
            toast("请先检查头显助手更新。",info:true)
            return
        }
        if op == "auto-on" || op == "auto-later" || companionOperation || automaticCompanion || op == "prepare" {
            let usableAutoToken = link.autoToken?.isEmpty == false ? link.autoToken : link.target
            let expected = (companionOperation || automaticCompanion) ? link.companionTarget(directSession?.status) :
                (op == "auto-on" ? usableAutoToken : link.autoToken)
            guard let token, !token.isEmpty, token == expected else {
                if companionOperation { toast("头显连接已变化，请重新检查助手更新。",error:true) }
                if op == "auto-on" { toast("头显连接已变化，请重新连接后设置自动重连。",error:true) }
                if op == "prepare" { toast("USB 头显连接已变化，请重新连接后再准备无线调试。",error:true) }
                return
            }
        }
        let revision = directSession?.revision
        if companionOperation || automaticCompanion { companionAnimationStart = Date() }
        if quiet {
            guard directSession?.pending == nil else { return }
            polling = true
        } else {
            busy = op
            if !automaticCompanion { notice = "" }
        }
        let earliestFinish = DispatchTime.now() + ((op == "check-companion" || op == "update-companion") ? 0.7 : 0)
        let manual = op == "connect" ? beginRecordedTask("连接与配对",menu ? "菜单 · 手动连接 Wi-Fi" : "手动连接 Wi-Fi") : cancellingTask
        DispatchQueue.global(qos:.userInitiated).async {
            var message = "", problem = false
            if op != "status" {
                do {
                    let response = try Self.run([op] + (token.map { [$0] } ?? []),menu:menu,manual:manual)
                    message = String(decoding:response, as:UTF8.self).split(separator:"\n").first.map(String.init) ?? ""
                } catch { problem = true; message = error.localizedDescription }
            }
            if let task = manual, let folder = task.inbox {
                let details = Self.takeEvents(folder).compactMap(task.detail)
                _ = rmdir(folder.path)
                DispatchQueue.main.async { self.acceptTaskEvents(details) }
            }
            func readStatus() throws -> Link {
                try JSONDecoder().decode(Link.self, from: Self.run(["status","--json"],menu:menu))
            }
            let result = Result {
                do { return try readStatus() }
                catch {
                    guard quiet && op == "status" else { throw error }
                    return try readStatus()
                }
            }
            DispatchQueue.main.asyncAfter(deadline:earliestFinish) { [message,problem] in
                self.busy = ""; self.polling = false
                let cancelled = self.cancellingConnection && op == "connect"
                let cancelling = cancelled || cancellingTask != nil
                if cancelled { self.cancellingConnection = false }
                var observedConnection = false
                if automaticCompanion, !problem, message == "已补装 VR LinkDesk 头显助手。", let token {
                    self.repairedHeadsets.insert(token)
                    UserDefaults.standard.set(self.repairedHeadsets.sorted(),forKey:"repairedHeadsets")
                }
                defer {
                    if let next = self.queued {
                        self.queued = nil
                        let sameTarget = next.target == self.expectedHeadset
                        if ["select-usb","status"].contains(next.op) || next.op.hasPrefix("prefer-") ||
                            (self.ready && !self.linkCheckPending && sameTarget && next.generation == self.directSession?.status?.pairingGeneration &&
                            (next.op != "disconnect" || self.link.wifiConnected) &&
                            (next.op != "connect" || !self.link.wifiConnected)) {
                            self.perform(next.op, token:next.token, menu:next.menu, completed:next.completed)
                        } else {
                            self.toast("设备状态已变化，请重新操作。",info:true)
                        }
                    } else if observedConnection {
                        self.checkCompanionIfNeeded()
                    }
                }
                if revision != self.directSession?.revision ||
                    (generation?.isEmpty == false && generation != self.directSession?.status?.pairingGeneration) {
                    if let manual { self.finishConnection(manual,cancelling:cancelling,confirmed:false) }
                    else if companionOperation { self.clearCompanionOffer(); self.toast("配对状态已变化，正在重新核验。",info:true) }
                    else if !quiet && !automaticCompanion { self.toast("配对状态已变化，正在重新核验。",info:true) }
                    if self.queued == nil { self.perform(quiet:true) }
                    return
                }
                switch result {
                case .success(let current):
                    observedConnection = true
                    self.observeCompanionConnection(current)
                    self.statusFailures = 0
                    self.linkCheckPending = false
                    self.lastLinkCheck = Date()
                    if current.wifiPairingRevoked == true {
                        self.savedIdentity = nil
                        self.previousDebugging = nil
                    } else if let token = current.target {
                        if let identity = current.deviceIdentity {
                            self.savedIdentity = identity
                            self.savedIdentityToken = token
                        }
                        if let enabled = current.usbDebuggingEnabled {
                            self.previousDebugging = (token,enabled,Date())
                        }
                    }
                    self.observeConnection(current,refresh:op == "status" && !quiet,menu:menu)
                    let changed = self.link.target != current.target
                    self.link = current; self.ready = true
                    self.autoReconnectActive = current.autoActive == true
                    if changed { self.appsRequest = UUID(); if self.appsRequestTarget != nil { self.loadingApps = false }; self.appsRequestTarget = nil; self.appsLoadedFor = nil; self.invalidateDirectories(); self.apps = []; self.info = nil; self.report = nil; self.autoTarget = nil; self.storages = [StorageTarget(id:"internal",name:"内部存储",root:"/sdcard",kind:"internal",installLocation:1)]; self.selectedStorageID = "internal" }
                    if changed, let target = current.target, !self.installingUpdate { self.preloadRoot(target) }
                    if !self.installingUpdate { self.readInfo(); self.loadStorages() }
                    if companionOperation {
                        self.finishCompanionOperation(op,token:token,message:message,problem:problem)
                        return
                    }
                    if automaticCompanion {
                        if !problem { self.clearCompanionOffer() }
                        if self.notice.isEmpty && (problem || message == "已补装 VR LinkDesk 头显助手。" ||
                            message == "已同步内置头显助手，已保留原有数据。" || message == "头显助手版本更高，请升级电脑客户端。") {
                            self.toast(message,error:problem)
                        }
                        return
                    }
                    if let task = cancellingTask {
                        self.finishConnection(task,cancelling:true,confirmed:!problem && !current.wifiConnected)
                        return
                    }
                    if cancelled, let manual {
                        if current.wifiConnected {
                            guard current.verifiedWiFi(for:targetAtStart),
                                  generation == self.directSession?.status?.pairingGeneration else {
                                self.finishConnection(manual,cancelling:true,confirmed:false)
                                return
                            }
                            self.perform("disconnect",menu:menu,cancellingTask:manual)
                        } else { self.finishConnection(manual,cancelling:true,confirmed:true) }
                        return
                    }
                    if let manual {
                        let verified = !problem && current.verifiedWiFi(for:targetAtStart)
                        self.finishConnection(manual,cancelling:false,confirmed:verified,usb:current.usbConnected)
                        if !verified {
                            if problem && !message.isEmpty { self.toast(message,error:true) }
                            return
                        }
                    } else if let failure = current.refreshFailure(op:op, quiet:quiet) {
                        self.toast(failure, error:true)
                    } else if !message.isEmpty {
                        self.toast(message, error:problem)
                    }
                    if !problem { completed?(current) }
                    if let target = current.target, !self.installingUpdate { self.cleanup("auto",target:target) }
                    if changed && self.showingApps && !self.installingUpdate { self.loadApps() }
                case .failure(let error):
                    if let manual { self.finishConnection(manual,cancelling:cancelling,confirmed:false) }
                    if companionOperation {
                        self.finishCompanionOperation(op,token:token,message:message,problem:problem)
                        return
                    }
                    if automaticCompanion {
                        if !problem { self.clearCompanionOffer() }
                        if self.notice.isEmpty && problem { self.toast(message,error:true) }
                        return
                    }
                    if self.acceptStatusFailure(error,actionError:problem ? message : nil,quiet:quiet) { return }
                    self.statusFailures = 0
                    self.ready = false
                    self.clearCompanionOffer()
                    self.appsRequest = UUID(); if self.appsRequestTarget != nil { self.loadingApps = false }; self.appsRequestTarget = nil
                    self.link = Link(); self.appsLoadedFor = nil; self.invalidateDirectories(); self.info = nil; self.apps = []; self.report = nil; self.autoTarget = nil
                }
            }
        }
    }
}

private struct ConnectionLabelStyle: LabelStyle {
    func makeBody(configuration: Configuration) -> some View {
        HStack(spacing: 8) {
            configuration.icon.frame(width: 18)
            configuration.title
        }
    }
}

private enum DeskArtwork {
    static let images: [String:NSImage] = {
        guard let directory = Bundle.main.resourceURL?.appendingPathComponent("images"),
              let data = try? Data(contentsOf:directory.appendingPathComponent("glyphs.json")),
              let paths = try? JSONDecoder().decode([String:String].self,from:data) else { return [:] }
        var result = paths.compactMapValues { path in
            let svg = #"<svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24"><path d="\#(path)" fill="none" stroke="black" stroke-width="1.65" stroke-linecap="round" stroke-linejoin="round"/></svg>"#
            return NSImage(data:Data(svg.utf8))
        }
        result["ellipsis.circle"] = NSImage(contentsOf:directory.appendingPathComponent("ellipsis.circle.svg"))
        for key in ["usb","pair","wifi","assistant","awake"] {
            result[key] = NSImage(contentsOf:directory.appendingPathComponent("connection-" + key + ".svg"))
        }
        for (key,source) in ["power":"awake","link":"pair","plus.square.on.square":"doc.on.doc",
                             "checkmark.circle.fill":"checkmark.circle","exclamationmark.circle.fill":"exclamationmark.circle"] {
            result[key] = result[source]
        }
        return result
    }()
}

extension Image {
    init(deskName name: String, side: CGFloat = 16) {
        guard let image = DeskArtwork.images[name]?.copy() as? NSImage else {
            self.init(systemName:name)
            return
        }
        image.size = NSSize(width:side,height:side)
        self = Image(nsImage:image).renderingMode(.template)
    }
}

extension Label where Title == Text, Icon == Image {
    init(_ title: String, deskImage name: String) {
        self.init { Text(title) } icon: { Image(deskName:name) }
    }
}

private struct DeviceExplanationButton: View {
    let title:String
    @Binding var expanded:Bool
    var body:some View {
        Button {
            withAnimation(.easeInOut(duration:0.16)) { expanded.toggle() }
        } label: {
            Image(deskName:"questionmark.circle",side:15).foregroundStyle(Color.accentColor)
                .frame(width:22,height:22).contentShape(Circle())
        }
        .buttonStyle(.plain).deskHover(radius:nil)
        .accessibilityLabel(title + "说明")
        .accessibilityValue(expanded ? "已展开" : "已收起")
        .help(expanded ? "收起说明" : "展开说明")
    }
}

struct DeviceRowLabel: View {
    let title: String
    let icon: String
    var body: some View {
        HStack(spacing:8) {
            Image(deskName:icon,side:18).frame(width:18,height:18).accessibilityHidden(true)
            Text(title)
        }
    }
}

private struct AssistantConnectionHelp: View {
    @State private var presented = false
    var body: some View {
        Button { presented = true } label: {
            Image(deskName:"questionmark.circle",side:15).foregroundStyle(Color.accentColor)
                .frame(width:22,height:22).contentShape(Circle())
        }
        .buttonStyle(.plain).deskHover(radius:nil)
        .accessibilityLabel("头显助手连接说明").help("查看头显助手连接说明")
        .sheet(isPresented:$presented) {
            VStack(alignment:.leading,spacing:10) {
                Text("头显助手连接说明").font(.title2.bold())
                Text("USB 或 Wi-Fi 已连接且头显助手正在运行时，这里显示“已连接”。配对状态和助手版本检查结果各自显示。USB 或 Wi-Fi 调试已连接时，可安装和卸载应用、管理文件、清理空间、截图和录屏。")
                Text("以下操作需要头显助手通信").font(.headline).padding(.top,4)
                Text("• 每台头显只配对一台电脑。更换电脑前，请在头显助手中解除原配对。")
                Text("• 在头显上单独断开这台电脑的 Wi-Fi 调试。")
                Text("• 在头显上更新电脑名称、系统类型和 USB 调试状态。")
                Text("用不到以上功能时，可以在头显上退出助手，无需让它一直在后台运行。")
                Text("需要连接时，请让电脑和头显接入同一局域网，保持电脑客户端运行，并打开头显助手。").foregroundStyle(.secondary).padding(.top,4)
                Divider()
                HStack {
                    Spacer()
                    DeskAction("知道了") { presented = false }.keyboardShortcut(.cancelAction)
                }
            }.frame(width:440,alignment:.leading).fixedSize(horizontal:false,vertical:true).padding(22)
        }
    }
}

private enum ConnectionSymbol {
    static let wifi = "wifi"
    static let source = "mappin.and.ellipse"
}

private struct QRImageBox: Identifiable { let id = "qr"; let image:NSImage }

func deviceStatusColor(_ status: String) -> Color {
    switch status {
    case "检查失败", "无法读取状态", "身份冲突", "无法核验",
         "未连接", "未配对", "未开启", "已断开", "已关闭", "已暂停", "头显离线",
         "未授权", "不支持", "需要配对", "已失效", "配对已失效",
         "USB 调试尚未授权", "USB 调试未开启": return .red
    case "已连接", "USB 已连接", "Wi-Fi 已连接", "已配对", "已开启", "USB 调试已开启": return .green
    // 处理中、待确认和上次记录都不能当作当前已连接。
    default: return .yellow
    }
}

extension DirectSession {
    func flowInput(_ model: Model) -> DeviceFlowInput {
        let direct = self
        let status = direct.status
        let usbIssue = model.link.connectionLog?.compactMap {
            ["USB_UNSUPPORTED_DEVICE":"不支持", "USB_SELECTION_UNCERTAIN":"身份冲突", "USB_QUERY_FAILED":"无法核验"][$0.code]
        }.first
        let connectionBusy = !model.connectionOperation.isEmpty
        return DeviceFlowInput(
            ready: model.ready,
            usb: model.link.usb,
            usbConnected: model.link.usbConnected,
            usbHelp: model.link.usbHelp,
            usbHint: model.link.usbHint,
            usbDebuggingEnabled: model.link.usbDebuggingEnabled
                ?? (status?.verifiedHeadsetToken == nil || direct.isOtherHeadset(model) ? nil : status?.usbDebuggingEnabled),
            model: model.link.model,
            online: model.link.online,
            wifiConnected: model.link.wifiConnected,
            enrolled: model.link.enrolled,
            live: model.link.live,
            endpoint: model.link.endpoint,
            pairingVerified: model.link.pairingVerified == true,
            wifiPairingRevoked: model.link.wifiPairingRevoked == true,
            wirelessPrepared: model.link.flowPrepared,
            headsetWifiEnabled: model.link.headsetWifiEnabled,
            headsetWirelessReady: model.link.headsetWirelessReady,
            autoEnabled: model.link.autoEnabled == true,
            autoPending: model.link.autoPending == true,
            autoPaused: model.link.autoPaused == true,
            autoAvailable: model.link.autoAvailable == true,
            autoToken: model.link.autoToken,
            target: model.link.target,
            directPaired: status?.paired == true,
            directOnline: status?.online == true,
            directUSBVerified: status?.usbPairingVerified == true,
            directAwaitingConfirmation: status?.awaitingConfirmation == true,
            directPairingAwaitingStatus: direct.pairingAwaitingStatus,
            directHeadsetToken: status?.headsetToken,
            directWirelessEnabled: status?.wirelessEnabled,
            directWirelessReady: status?.wirelessReady,
            pairingGeneration: status?.pairingGeneration,
            wifiVerificationPending: model.link.wifiVerificationPending == true || model.linkCheckPending,
            usbIssue: usbIssue,
            previousDebugging: model.previousDebugging.flatMap { prior in
                guard model.link.target == prior.token, Date().timeIntervalSince(prior.at) < 30 else { return nil }
                return "USB 调试上次" + (prior.enabled ? "已开启" : "未开启") + " " + prior.at.formatted(date:.omitted,time:.shortened)
            },
            connectionOperation: model.connectionOperation,
            directOperation: direct.pendingOperation,
            controlsBlocked: model.working || !model.ready || model.linkCheckPending || connectionBusy || direct.pending != nil
        )
    }

}

private struct ConnectionRows: View {
    @ObservedObject var model: Model
    @ObservedObject var direct: DirectSession
    let inMenu: Bool

    var open: ((DeviceFlowStepID?) -> Void)? = nil
    private func row(_ label:String,_ value:String,_ icon:String,_ step:DeviceFlowStepID?) -> some View {
        Button {
            if let open { open(step) }
            else { model.navigate(.devices,step:step,assistant:step == nil) }
        } label: {
            sidebarStatus(label,value,icon:icon).contentShape(Rectangle())
        }.buttonStyle(.plain).deskHover()
    }
    var body: some View {
        let flow = DeviceFlowModel.state(direct.flowInput(model))
        let usb = flow.step(.usb).status
        let pair = flow.step(.pair).status
        let wifi = flow.step(.connect).status
        let auto = flow.step(.auto).status
        let wireless = wifi != "未连接" && wifi != "可连接" ? wifi :
            auto == "已暂停" ? "已暂停" : auto.contains("等待重连") ? "等待重连" : "未连接"
        VStack(spacing: 6) {
            row("USB 连接",["USB 调试尚未授权":"待授权","待选择头显":"待选择"][usb] ?? usb,"usb",.usb)
            row("电脑与头显配对",["已配对，待准备":"待准备","配对已失效":"已失效"][pair] ?? pair,"pair",.pair)
            row("Wi-Fi 连接",wireless,"wifi",.connect)
            row("头显助手连接",direct.connectionText(model),"assistant",nil)
        }
        .padding(.horizontal, inMenu ? 16 : 0).padding(.bottom, inMenu ? 0 : 4)
    }
}

private func sidebarStatus(_ label: String, _ value: String, assistantHelp: Bool = false, icon: String) -> some View {
    let color = deviceStatusColor(value)
    return HStack(spacing: 0) {
        Image(deskName:icon,side:16).padding(.trailing,8).accessibilityHidden(true)
        Text(label).font(.system(size: 13, weight: .medium)).foregroundStyle(.primary)
            .lineLimit(1).fixedSize(horizontal: true, vertical: false)
        if assistantHelp { AssistantConnectionHelp() }
        Spacer(minLength: 2)
        Text(value).font(.system(size: 12, weight: .medium)).fixedSize()
            .foregroundStyle(color).padding(.horizontal, 8).frame(height: 22)
            .background(color.opacity(0.12), in: RoundedRectangle(cornerRadius: 6))
    }
    .accessibilityElement(children: assistantHelp ? .contain : .combine)
}

private struct MenuDeviceSummary: View {
    @ObservedObject var model: Model

    var body: some View {
        let s = model.link
        let info = s.target == nil ? nil : model.info
        let status = s.title
        let total = info?.total ?? 0
        let used = info?.used ?? 0
        VStack(spacing:6) {
            HStack(spacing:12) {
                Group {
                    if s.target != nil, !s.image.isEmpty,
                       let url = Bundle.main.url(forResource:s.image,withExtension:nil,subdirectory:"images"),
                       let photo = NSImage(contentsOf:url) {
                        Image(nsImage:photo).resizable().scaledToFit()
                    } else {
                        Image(systemName:"visionpro.fill").resizable().scaledToFit().foregroundStyle(.blue)
                    }
                }.frame(width:60,height:48)
                VStack(alignment:.leading,spacing:5) {
                    let serial = s.deviceIdentity?["serial"] ?? ""
                    let suffix = serial.count > 4 ? " · …" + serial.suffix(4) : ""
                    Text(s.target == nil || s.model.isEmpty ? "未知" : s.model + suffix).font(.system(size:14,weight:.semibold))
                    HStack(spacing:3) {
                        Circle().fill(deviceStatusColor(status)).frame(width:8,height:8).padding(.trailing,2)
                        Text(status).foregroundStyle(deviceStatusColor(status))
                        Divider().frame(height:14).padding(.horizontal,5)
                        if let info, info.battery >= 0 {
                            Image(systemName:info.charging ? "battery.100percent.bolt" : "battery.\(min(100,(info.battery+12)/25*25))percent").foregroundStyle(.green)
                            Text("\(info.battery)%")
                        } else {
                            Image(systemName:"battery.0percent").foregroundStyle(.secondary)
                            Text("未知")
                        }
                    }
                }.frame(maxWidth:.infinity,alignment:.leading)
            }
            HStack {
                Image(deskName:"storage.drive").accessibilityHidden(true)
                Text("存储空间").fontWeight(.medium)
                Spacer()
                Text(total > 0 ? String(format:"%.1f GB / %.1f GB",used,total) : "未知")
            }
            GeometryReader { bounds in
                Capsule().fill(Color.secondary.opacity(0.14))
                if total > 0 && used > 0 {
                    Capsule().fill(Color.blue).frame(width:bounds.size.width * min(used/total,1))
                }
            }.frame(height:8).accessibilityHidden(true)
        }.font(.system(size:12)).lineLimit(1).minimumScaleFactor(0.85).padding(.horizontal,16)
    }
}

private struct OfflineHeadset: View {
    private static let mark = Bundle.main.url(forResource:"headset-offline",withExtension:"svg",subdirectory:"images")
        .flatMap { NSImage(contentsOf:$0) }

    var body: some View {
        VStack(spacing:10) {
            if let mark = Self.mark {
                Image(nsImage:mark).resizable().frame(width:52,height:52).accessibilityHidden(true)
            }
            Text("请先连接头显").font(.system(size:15,weight:.bold))
                .foregroundStyle(Color(red:104/255,green:104/255,blue:106/255))
        }
        .padding(.bottom,12)
        .frame(maxWidth:.infinity,maxHeight:.infinity)
    }
}

private struct DefaultHeadsetMark: View {
    var body: some View {
        Image(deskName:"vision.pro.fill", side:104).resizable().scaledToFit()
            .frame(width:104,height:104).foregroundStyle(.blue)
    }
}

struct DevicePage: View {
    @ObservedObject var model: Model
    @ObservedObject var direct: DirectSession
    @State private var advancedExpanded = false
    @State private var confirmWirelessOff = false
    @State private var assistantExpanded = false
    @State private var confirmUnpair = false
    @State private var confirmationKey = ""
    @State private var localRemoval = false
    private var pairingKey: String {
        (direct.status?.headsetToken ?? "") + ":" + (direct.status?.pairingGeneration ?? "")
    }
    private var offline: Bool { direct.status?.online != true && model.link.target == nil }
    private func confirmCurrent(_ action:() -> Void) {
        guard confirmationKey == pairingKey, !direct.isOtherHeadset(model), direct.pending == nil,
              model.connectionOperation.isEmpty, !model.working else {
            model.toast("设备状态已变化，请重新操作。",info:true)
            return
        }
        action()
    }

    private func identityField(_ title: String, _ value: String) -> some View {
        HStack(alignment:.firstTextBaseline,spacing:10) {
            Text(title).foregroundStyle(.secondary).frame(width:60,alignment:.leading)
            Text(verbatim:value).textSelection(.enabled).fixedSize(horizontal:false,vertical:true)
        }.frame(maxWidth:.infinity,alignment:.leading)
    }

    private var identitySection: some View {
        let offlineRecord = model.link.deviceIdentity == nil && direct.status?.paired == true &&
            model.link.wifiPairingRevoked != true && !direct.isOtherHeadset(model) &&
            direct.status?.headsetToken == model.savedIdentityToken && model.savedIdentity != nil
        let identity = HeadsetIdentity(offlineRecord ? model.savedIdentity : model.link.deviceIdentity)
        let choices = HeadsetIdentity.choices(model.link.usbChoices)
        return VStack(alignment:.leading,spacing:8) {
            if offlineRecord { Text("上次读取").font(.caption).foregroundStyle(.secondary) }
            if choices.count > 1 {
                DeskDropdown(title:"选择头显",field:true,choices:choices.map { choice in
                    DeskDropdownChoice(title:"\(choice.brand) \(choice.model) · \(choice.serial)",
                                       selected:model.link.usbConnected && model.link.target == choice.token) {
                        model.perform("select-usb",token:choice.token)
                    }
                })
                .disabled(input.controlsBlocked || direct.status?.awaitingConfirmation == true)
            }
            HStack(alignment:.firstTextBaseline,spacing:20) {
                identityField("厂商",identity.manufacturer)
                identityField("品牌",identity.brand)
            }
            HStack(alignment:.firstTextBaseline,spacing:20) {
                identityField("型号",identity.model)
                identityField("序列号",identity.serial)
            }
            identityField("系统版本",identity.systemVersion)
        }
    }

    private var input: DeviceFlowInput { direct.flowInput(model) }

    var body: some View {
        let flow = DeviceFlowModel.state(input)
        let s = model.link
        let controlsLocked = input.controlsBlocked
        ScrollViewReader { proxy in
        ScrollView {
            VStack(alignment:.leading,spacing:12) {
                identitySection
                Divider()
                ForEach(flow.steps) { step in
                    DeviceFlowStepView(step: step, pairedDeviceLabel: step.id == .pair && flow.paired ? direct.status?.pairedDeviceLabel : nil,
                                       checked: model.lastLinkCheck,
                                       focus: model.navigation?.step == step.id ? model.navigation?.id : nil) {
                        actionView(step, expectedFingerprint: flow.fingerprint)
                    }.id(step.id.rawValue)
                    if step.id != .auto { Divider() }
                }
                Divider()
                DeskAction(advancedExpanded ? "收起高级操作" : "更多操作",icon:"ellipsis.circle") {
                    withAnimation(.easeInOut(duration:0.18)) { advancedExpanded.toggle() }
                }
                .id("advanced")
                if advancedExpanded {
                    VStack(alignment:.leading,spacing:12) {
                        HStack {
                            DeviceRowLabel(title:"无线地址",icon:"wifi")
                            Spacer()
                            Text(s.endpoint.isEmpty ? "未获取" : s.endpoint).monospacedDigit().textSelection(.enabled)
                            DeskAction("复制",icon:"doc.on.doc") {
                                NSPasteboard.general.clearContents()
                                NSPasteboard.general.setString(s.endpoint,forType:.string)
                                model.toast("地址已复制")
                            }.disabled(s.endpoint.isEmpty).help("复制无线地址").accessibilityLabel("复制无线地址")
                        }.frame(minHeight:32)
                        HStack {
                            DeviceRowLabel(title:"地址来源",icon:ConnectionSymbol.source)
                            Spacer()
                            Text(s.online ? "无线已核验" : s.live ? "实时读取" : s.endpoint.isEmpty ? "等待头显" : "上次记录")
                            if s.live {
                                Text(Date(),format:.dateTime.hour().minute()).foregroundStyle(Color.primary.opacity(0.77))
                            } else if s.updated > 0 {
                                Text(Date(timeIntervalSince1970:s.updated),format:.dateTime.month().day().hour().minute())
                                    .foregroundStyle(Color.primary.opacity(0.77))
                            }
                        }.frame(minHeight:32)
                        let version = s.assistantVersion(direct.status)
                        HStack(spacing:10) {
                            DeviceRowLabel(title:"头显助手连接",icon:"assistant")
                            DeviceExplanationButton(title:"头显助手连接",expanded:$assistantExpanded)
                            Text(version.map { "版本 " + $0 } ?? "版本未知").font(.callout).foregroundStyle(.secondary)
                            Spacer(minLength:0)
                            let assistant = direct.connectionText(model)
                            Text(assistant).foregroundStyle(deviceStatusColor(assistant)).fixedSize()
                            HStack(spacing:DeskControlStyle.actionGap) {
                                DeskAction("关闭头显无线调试",icon:"power",role:.destructive,
                                           loading:model.connectionOperation == "off") { confirmationKey = pairingKey; confirmWirelessOff = true }
                                    .disabled(!flow.canCloseHeadsetWireless)
                                let checking = ["repair-companion","check-companion"].contains(model.connectionOperation)
                                let installing = model.connectionOperation == "update-companion"
                                let available = model.companionUpdateAvailable
                                DeskUpdateButton(title:installing ? "正在更新头显助手" : checking ? "正在检查头显助手" : available ? "更新头显助手" : "检查头显助手更新",
                                                 checking:checking,installing:installing,available:available,progress:nil,
                                                 started:model.companionAnimationStart) {
                                    if let token = s.companionTarget(direct.status) {
                                        model.perform(available ? "update-companion" : "check-companion",token:token)
                                    }
                                }.disabled(controlsLocked || s.companionTarget(direct.status) == nil)
                            }
                        }.frame(minHeight:32)
                        if assistantExpanded {
                            let client = Bundle.main.object(forInfoDictionaryKey:"CFBundleShortVersionString") as? String ?? "未知"
                            let date = direct.isOtherHeadset(model) || s.wifiPairingRevoked == true ? nil : direct.lastContact
                            VStack(alignment:.leading,spacing:6) {
                                Text("最近通信　" + (date?.formatted(date:.abbreviated,time:.standard) ?? "未知"))
                                Text("客户端版本　" + client + "　　头显助手版本　" + (version ?? "未知"))
                            }.font(.callout).foregroundStyle(.secondary).padding(.leading,26)
                        }
                        KeepHeadsetAwake(model:model,revision:direct.status?.awakeRevision,
                                         assistantOnline:direct.status?.online == true)
                            .disabled(controlsLocked)
                    }
                }
            }
            .labelStyle(ConnectionLabelStyle())
            .frame(maxWidth:.infinity,alignment:.leading).padding(.top,12).padding(.bottom,20)
        }.deskScrollMargins()
        .onChange(of:model.navigation?.id,initial:true) { _,_ in
            guard let nav = model.navigation, nav.page == .devices else { return }
            if nav.assistant { advancedExpanded = true }
            DispatchQueue.main.async { proxy.scrollTo(nav.assistant ? "advanced" : nav.step?.rawValue ?? "usb",anchor:.center) }
        }
        }
        .id(pairingKey + (model.link.target ?? direct.status?.headsetToken ?? ""))
        .alert("关闭头显无线调试？",isPresented:$confirmWirelessOff) {
            Button("取消",role:.cancel){ model.recordCancellation("关闭头显无线调试") }
            Button("关闭头显无线调试",role:.destructive){confirmCurrent { if flow.canCloseHeadsetWireless { model.perform("off") } }}
        } message: {
            Text("将断开无线调试连接，并暂停自动开启和本机重连。")
        }
        .alert("解除头显助手配对？",isPresented:$confirmUnpair) {
            Button("取消",role:.cancel) { model.recordCancellation("解除电脑配对") }
            Button(localRemoval ? "仅移除本机记录" : "解除配对",role:.destructive) {
                confirmCurrent {
                    guard flow.canUnpair, localRemoval == offline else {
                        model.toast("连接状态已变化，请重新确认。",info:true)
                        return
                    }
                    direct.unpair(using:model,local:localRemoval)
                }
            }
        } message: {
            Text(localRemoval ? "头显离线，仅移除本机记录。请在头显中另行解除配对。" : "同时断开本机 Wi-Fi 并关闭本机自动重连。确定解除？")
        }
    }

    @ViewBuilder
    private func actionView(_ step: DeviceFlowStepState, expectedFingerprint: String) -> some View {
        if let action = step.action, let title = step.buttonTitle {
            DeskAction(title, icon: action.icon, role: action.style == .destructive ? .destructive : nil,
                       prominent: action.style == .prominent, loading: step.isLoading) {
                dispatch(action, expectedFingerprint: expectedFingerprint)
            }
            .disabled(!step.isEnabled)
            .help(step.help)
        }
        let flow = DeviceFlowModel.state(input)
        if step.id == .pair && direct.status?.awaitingConfirmation == true {
            DeskAction("取消请求",icon:"xmark") { direct.cancelPairing(using:model,resend:false) }
                .disabled(input.controlsBlocked)
            DeskAction("重新发送",icon:"arrow.clockwise") { direct.cancelPairing(using:model,resend:true) }
                .disabled(input.controlsBlocked || !model.link.usbConnected)
        }
        if step.id == .pair && flow.paired {
            DeskAction("解除配对",icon:"link.badge.minus",role:.destructive,
                       loading:direct.pendingOperation?.hasPrefix("unpair") == true) {
                confirmationKey = pairingKey
                localRemoval = offline
                confirmUnpair = true
            }.disabled(!flow.canUnpair || direct.status?.paired != true)
        }
        if (step.id == .usb && input.usbIssue != nil) || (step.id == .wireless && ["状态未知","正在开启"].contains(step.status)) {
            DeskAction("重新检测",icon:"arrow.clockwise") { model.perform(); direct.refresh(model.link, verifyPairing:model.currentPairingNeedsRepair) }
                .disabled(input.controlsBlocked)
        }
        if step.id == .connect && input.connectionOperation == "connect" {
            DeskAction("取消",icon:"xmark") { model.cancelConnection() }.disabled(model.cancellingConnection)
        }
        if step.id == .auto && step.status.contains("等待重连") {
            DeskAction("立即重试",icon:"arrow.clockwise") {
                if flow.step(.connect).isEnabled { dispatch(.connect,expectedFingerprint:expectedFingerprint) }
                else { model.perform(); direct.refresh(model.link, verifyPairing:model.currentPairingNeedsRepair) }
            }.disabled(input.controlsBlocked || !flow.paired)
        }
    }

    private func dispatch(_ action: DeviceFlowAction, expectedFingerprint: String) {
        let current = DeviceFlowModel.state(input)
        guard let request = current.request(for: action),
              request.fingerprint == expectedFingerprint else {
            model.toast("设备状态已变化，请按当前步骤重试。", info:true)
            return
        }
        switch request.action {
        case .pair:
            model.showDirectPairing()
        case .prepare:
            guard let token = request.token else {
                model.toast("USB 头显连接已变化，请重新连接后再准备无线调试。", error:true)
                return
            }
            model.perform("prepare", token:token)
        case .connect:
            model.perform("connect")
        case .disconnect:
            model.disconnectFromMenu = false
            model.disconnectRequest = request
        case .autoOn:
            guard let token = request.token else {
                model.toast("暂时无法确认头显身份，请刷新后重试。", error:true)
                return
            }
            model.perform("auto-on", token:token)
        case .autoOff:
            model.perform("auto-off")
        }
    }
}

private struct DeviceFlowStepView<Accessory: View>: View {
    @State private var expanded = false
    let step: DeviceFlowStepState
    let pairedDeviceLabel: String?
    let checked: Date?
    let focus: UUID?
    let accessory: () -> Accessory

    init(step: DeviceFlowStepState, pairedDeviceLabel: String?, checked:Date?, focus:UUID?, @ViewBuilder accessory: @escaping () -> Accessory) {
        self.checked = checked
        self.focus = focus
        self.pairedDeviceLabel = pairedDeviceLabel
        self.step = step
        self.accessory = accessory
    }

    var body: some View {
        VStack(alignment:.leading,spacing:7) {
            HStack(spacing:10) {
                Text("\(step.number)")
                    .font(.system(size:11,weight:.bold))
                    .foregroundStyle(step.isActive ? Color.white : Color.secondary)
                    .frame(width:22,height:22)
                    .background(Circle().fill(step.isActive ? Color.accentColor : Color.secondary.opacity(0.16)))
                DeviceRowLabel(title:step.title,icon:stepIcon)
                DeviceExplanationButton(title:step.title,expanded:$expanded)
                if let pairedDeviceLabel, !pairedDeviceLabel.isEmpty {
                    Text(verbatim:pairedDeviceLabel).font(.callout).foregroundStyle(.secondary)
                        .textSelection(.enabled).fixedSize(horizontal:false,vertical:true)
                        .help(pairedDeviceLabel)
                }
                Spacer()
                Text(step.status).foregroundStyle(deviceStatusColor(step.status)).fixedSize().layoutPriority(1)
                if let debugging = step.usbDebuggingStatus, !debugging.isEmpty {
                    Text(debugging)
                        .font(.caption.weight(.medium))
                        .foregroundStyle(deviceStatusColor(debugging))
                        .padding(.horizontal,7).padding(.vertical,3)
                        .background(Capsule().fill(deviceStatusColor(debugging).opacity(0.12)))
                }
                HStack(spacing:8) { accessory() }.fixedSize().layoutPriority(1)
            }.frame(minHeight:32)
            let desktop = expanded ? step.desktop : step.briefDesktop
            let headset = expanded ? step.headset : step.briefHeadset
            if !desktop.isEmpty { instruction(label:"电脑端", text:desktop) }
            if !headset.isEmpty { instruction(label:"头显端", text:headset) }
            if expanded, let checked {
                instruction(label:"核验",text:checked.formatted(date:.abbreviated,time:.standard))
            }
        }.onChange(of:focus,initial:true) { _,id in if id != nil { expanded = true } }
    }

    private func instruction(label: String, text: String) -> some View {
        HStack(alignment:.top,spacing:8) {
            Text(label).font(.caption.weight(.semibold)).foregroundStyle(.secondary)
                .frame(width:38,alignment:.leading)
            Text(text).font(.callout).foregroundStyle(.secondary)
                .fixedSize(horizontal:false,vertical:true)
        }.padding(.leading,32)
    }

    private var stepIcon: String {
        switch step.id {
        case .usb: return "usb"
        case .pair: return "pair"
        case .wireless: return "power"
        case .connect: return "wifi"
        case .auto: return "arrow.clockwise"
        }
    }
}

private struct KeepHeadsetAwake: View {
    @ObservedObject var model: Model
    private struct TestAwakeStatus: Decodable {
        let supported: Bool
        let enabled: Bool
        let message: String
    }

    @State private var testAwakeTarget: String?
    @State private var testAwakeStatus: TestAwakeStatus?
    @State private var testAwakeRequest: UUID?
    @State private var writingAwake = false
    @State private var refreshPending = false
    let revision: String?
    let assistantOnline: Bool

    private struct Connection: Equatable {
        let target: String?
        let usb, wifi, assistant: Bool
        let revision: String?
    }

    var body: some View {
        let state = Connection(target:model.ready ? model.link.target : nil, usb:model.link.usbConnected,
                               wifi:model.link.wifiConnected, assistant:assistantOnline, revision:revision)
        testAwakeControls.onChange(of:state, initial:true) { _, value in
            readTestAwake(for:value.target)
        }
    }

    private var testAwakeControls: some View {
        let connected = model.ready && model.link.target != nil
        let status = connected && model.link.target == testAwakeTarget ? testAwakeStatus : nil
        return VStack(alignment:.leading,spacing:5) {
            DeskSwitch(title:"保持头显唤醒",icon:"awake",isOn:Binding(get:{status?.enabled == true},set:{ enabled in
                guard status?.supported == true, let target = model.link.target else { return }
                requestTestAwake(enabled ? "on" : "off",target:target)
            }))
            .disabled(status?.supported != true || writingAwake || !model.busy.isEmpty || model.working)
            Text(status?.supported == false ? "当前头显不支持此功能。" :
                    "摘下头显后仍保持唤醒，方便调试，会增加耗电。关闭后恢复原息屏时间。退出电脑端不会自动关闭。")
                .font(.callout).foregroundStyle(.secondary).fixedSize(horizontal:false,vertical:true)
        }
    }

    private func readTestAwake(for target: String?, reportFailure: Bool = false) {
        if testAwakeTarget != target {
            refreshPending = false
            testAwakeTarget = target
            testAwakeStatus = nil
            testAwakeRequest = nil
            writingAwake = false
        }
        if testAwakeRequest != nil { refreshPending = true; return }
        if let target { requestTestAwake("status",target:target,reportFailure:reportFailure) }
    }

    private func requestTestAwake(_ action: String, target: String, reportFailure: Bool = false) {
        guard model.ready, model.link.target == target, testAwakeTarget == target, !writingAwake,
              action != "status" || testAwakeRequest == nil else { return }
        writingAwake = action != "status"
        let request = UUID()
        testAwakeRequest = request
        if action != "status" { model.toast("正在设置“保持头显唤醒”…",info:true) }
        DispatchQueue.global(qos:.userInitiated).async {
            let result = Result {
                let data = try Model.run(["test-awake",target,action],script:"desk.py")
                return try JSONDecoder().decode(TestAwakeStatus.self,from:data)
            }
            DispatchQueue.main.async {
                guard testAwakeRequest == request else { return }
                testAwakeRequest = nil
                writingAwake = false
                guard model.ready, model.link.target == target, testAwakeTarget == target else { return }
                switch result {
                case .success(let status):
                    testAwakeStatus = status
                    if action != "status" {
                        let confirmed = status.supported && status.enabled == (action == "on")
                        let message = status.message.isEmpty
                            ? (confirmed ? (status.enabled ? "已开启头显唤醒设置" : "已关闭头显唤醒设置") : "未能确认头显唤醒设置")
                            : status.message
                        model.toast(message,error:!status.supported,info:status.supported && !confirmed)
                    }
                case .failure(let error):
                    testAwakeStatus = nil
                    if action != "status" || reportFailure {
                        let fallback = action == "status" ? "无法读取头显唤醒设置，请重新连接后刷新。" : "未能确认头显唤醒设置，请刷新后重试。"
                        model.toast(error is DecodingError ? fallback : error.localizedDescription,error:true)
                    }
                    if action != "status" { refreshPending = true }
                }
                if refreshPending {
                    refreshPending = false
                    readTestAwake(for:target)
                }
            }
        }
    }

}

private struct RemoteFile: Decodable, Identifiable {
    let name: String, dir: Bool, size: Int64
    let mtime: String?
    var id: Data { Data(name.utf8) }
    var media: Bool {
        guard !dir, let type = UTType(filenameExtension:(name as NSString).pathExtension) else { return false }
        return type.conforms(to:.image) || type.conforms(to:.movie)
    }

    static func listing(target:String, directory:String, storage:String) throws -> [RemoteFile] {
        try decodeListing(Model.run(["files",target,"list",directory,"",storage],script:"desk.py"))
    }

    static func protectionListing(target:String, directory:String) throws -> [RemoteFile] {
        if directory.isEmpty { return try listing(target:target,directory:"",storage:"internal") }
        struct Entry: Decodable { let name:String, dir:Bool }
        struct Tree: Decodable { let items:[Entry] }
        let data = try Model.run(["files",target,"tree",directory,"","internal"],script:"desk.py")
        return try JSONDecoder().decode(Tree.self,from:data).items
            .map { RemoteFile(name:$0.name,dir:$0.dir,size:-1,mtime:nil) }.sorted(by:ordered)
    }

    private static func ordered(_ a:RemoteFile, _ b:RemoteFile) -> Bool {
        a.dir != b.dir ? a.dir : a.name.localizedStandardCompare(b.name) == .orderedAscending
    }

    static func decodeListing(_ data:Data) throws -> [RemoteFile] {
        struct Listing: Decodable { let items:[RemoteFile] }
        return try JSONDecoder().decode(Listing.self,from:data).items.sorted(by:ordered)
    }
}

private struct FileDirectoryKey: Hashable {
    let target: String, storage: String, path: String

    static func == (left:Self, right:Self) -> Bool {
        left.target == right.target && left.storage == right.storage && left.path.utf8.elementsEqual(right.path.utf8)
    }

    func hash(into hasher:inout Hasher) {
        hasher.combine(target)
        hasher.combine(storage)
        hasher.combine(Data(path.utf8))
    }

    func thumbnail(_ item:RemoteFile) -> NSString {
        let fields = [target,storage,path,item.name,String(item.size),item.mtime ?? ""].joined(separator:"\u{0}")
        return Data(fields.utf8).base64EncodedString() as NSString
    }
}

private actor ThumbnailReader {
    static let shared = ThumbnailReader()
    func read(_ target:String, _ path:String, _ names:[String]) -> [String:String] {
        struct Reply: Decodable { let images:[String:String] }
        guard !Task.isCancelled,
              let data = try? Model.run(["thumbs",target,path] + names,script:"desk.py"),
              let reply = try? JSONDecoder().decode(Reply.self,from:data) else { return [:] }
        return reply.images
    }
}

// Only mounted content contributes to the indicator. Removing it cancels the delay.
struct DeskLoadingKey: PreferenceKey {
    static let defaultValue = false
    static func reduce(value: inout Bool, nextValue: () -> Bool) {
        value = value || nextValue()
    }
}

private struct DeskLoadingIndicator: View {
    @State private var visible = false
    var body: some View {
        ZStack {
            if visible {
                ProgressView()
                    .progressViewStyle(.circular)
                    .controlSize(.regular)
                    .accessibilityLabel("加载中")
            }
        }
        .allowsHitTesting(false)
        .task {
            do { try await Task.sleep(for: .milliseconds(200)) } catch { return }
            if !Task.isCancelled { visible = true }
        }
    }
}

private extension View {
    func deskListLoading(_ loading: Bool) -> some View {
        frame(maxWidth:.infinity, maxHeight:.infinity)
            .overlay(alignment:.center) {
                if loading { DeskLoadingIndicator() }
            }
    }
}

struct DeskCapsules<Value: Equatable>: View {
    let title: String
    @Binding var selection: Value
    let first: (String, Value)
    let second: (String, Value)
    var third: (String, Value)? = nil
    var fourth: (String, Value)? = nil
    var fifth: (String, Value)? = nil

    var body: some View {
        HStack(spacing:0) {
            option(first)
            option(second)
            if let third { option(third) }
            if let fourth { option(fourth) }
            if let fifth { option(fifth) }
        }
        .fixedSize()
        .background(Color.secondary.opacity(0.12), in:Capsule())
        .accessibilityElement(children:.contain)
        .accessibilityLabel(title)
    }

    private func option(_ item:(String, Value)) -> some View {
        let selected = selection == item.1
        return Button { selection = item.1 } label: {
            Text(item.0).font(.system(size:13))
                .foregroundStyle(selected ? Color.white : Color.primary)
                .padding(.horizontal,14).frame(height:28)
                .background(selected ? Color(red:0.02,green:0.34,blue:1) : .clear, in:Capsule())
                .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .deskHover(radius:nil,tint:selected ? .black.opacity(0.14) : .accentColor.opacity(0.13))
        .accessibilityAddTraits(selected ? .isSelected : [])
    }
}

private struct DeskViewSwitcher: View {
    @Binding var grid: Bool

    var body: some View {
        HStack(spacing: 0) {
            option(false, "列表", "list.bullet")
            option(true, "缩略图", "square.grid.2x2")
        }
        .background(Color.secondary.opacity(0.12), in: Capsule())
        .accessibilityElement(children: .contain)
        .accessibilityLabel("显示方式")
    }

    private func option(_ value: Bool, _ title: String, _ glyph: String) -> some View {
        let selected = grid == value
        return Button { grid = value } label: {
            Image(deskName: glyph)
                .foregroundStyle(selected ? Color.white : Color.primary)
                .frame(width: DeskControlStyle.height, height: DeskControlStyle.height)
                .background(selected ? Color(red: 0.02, green: 0.34, blue: 1) : .clear, in: Circle())
                .contentShape(Rectangle())
        }
        .buttonStyle(.plain).deskHover(radius:nil,tint:selected ? .black.opacity(0.14) : .accentColor.opacity(0.13))
        .help(title)
        .accessibilityLabel(title)
        .accessibilityAddTraits(selected ? .isSelected : [])
    }
}

private struct DeskHover: ViewModifier {
    @Environment(\.isEnabled) private var enabled
    @State private var inside = false
    let radius: CGFloat?
    let tint: Color
    let segmented: Bool
    @State private var pointerX: CGFloat = 0

    @available(macOS 15.0, *)
    private static let prohibited: PointerStyle = {
        let cursor = NSCursor.operationNotAllowed
        let size = cursor.image.size
        return .image(Image(nsImage:cursor.image), hotSpot:UnitPoint(
            x:cursor.hotSpot.x / size.width, y:cursor.hotSpot.y / size.height))
    }()

    func body(content: Content) -> some View {
        let control = content.overlay {
            if enabled && inside {
                GeometryReader { geometry in
                    let width = geometry.size.width / (segmented ? 2 : 1)
                    Group {
                        if let radius {
                            RoundedRectangle(cornerRadius:radius).fill(tint)
                        } else {
                            Capsule().fill(tint)
                        }
                    }
                        .frame(width:width)
                        .offset(x:segmented && pointerX >= width ? width : 0)
                }.allowsHitTesting(false).accessibilityHidden(true)
            }
        }
        .onContinuousHover { phase in
            switch phase {
            case .active(let point):
                if segmented { pointerX = point.x }
                if !inside { inside = true }
            case .ended: inside = false
            }
        }
        .onDisappear { inside = false }

        if #available(macOS 15.0, *) {
            control.pointerStyle(enabled ? nil : Self.prohibited)
        } else {
            control
        }
    }
}

extension View {
    func deskHover(radius:CGFloat? = 7, tint:Color = Color.accentColor.opacity(0.12),
                   segmented:Bool = false) -> some View {
        modifier(DeskHover(radius:radius, tint:tint, segmented:segmented))
    }
}

private struct FileEntryHover: ViewModifier {
    let grid: Bool
    let targeted: Bool
    @State private var inside = false
    @Environment(\.colorScheme) private var scheme
    @Environment(\.isEnabled) private var enabled

    func body(content: Content) -> some View {
        let tint = scheme == .dark ? Color.blue.opacity(0.22) : Color(red: 239/255, green: 245/255, blue: 1)
        let base = scheme == .dark ? Color.white.opacity(0.07) : Color(red:245/255, green:245/255, blue:247/255)
        let fill = targeted ? Color.accentColor.opacity(0.18) : enabled && inside ? tint : grid ? base : .clear
        content
            .background(fill, in: RoundedRectangle(cornerRadius: grid ? 12 : 0))
            .onHover { inside = $0 }
            .onDisappear { inside = false }
    }
}

private struct FileBrowser: View {
    private static let shortcuts: [(name:String, path:String)] = [
        ("VR LinkDesk 文件夹", "Android/media/com.picoforge.linkdesk.companion/VR LinkDesk"),
        ("相册", "DCIM")
    ] + Model.headsetMedia + [
        ("下载", "Download"), ("文档", "Documents"), ("图片", "Pictures"),
        ("视频", "Movies"), ("音乐", "Music")
    ]
    @AppStorage("fileGrid") private var grid = false
    @State private var revision = UUID()
    @State private var thumbnails: [Data:NSImage] = [:]
    @State private var moving: RemoteFile?
    @State private var origin = ""
    @State private var copying = false
    @State private var selecting = false
    @State private var selection: Set<Data> = []
    @State private var batchDeletion = false
    private var selectedItems: [RemoteFile] { items.filter { selection.contains($0.id) } }
    private var allSelected: Bool { !items.isEmpty && selection.count == items.count }
    private var currentShortcut: String {
        guard storageID == "internal" else { return "快捷入口" }
        return Self.shortcuts.filter { path == $0.path || path.hasPrefix($0.path + "/") }
            .max(by: { $0.path.count < $1.path.count })?.name ?? "快捷入口"
    }
    private var visibleItems:[RemoteFile] {
        moving == nil ? items : items.filter { $0.dir && child($0.name) != moveSource }
    }
    private var moveSource:String {
        (origin.isEmpty ? "" : origin + "/") + (moving?.name ?? "")
    }

    private func fetchThumbnails() async {
        let version = revision
        let generation = model.directoryGeneration
        let key = FileDirectoryKey(target:target,storage:storageID,path:path)
        guard key.storage == "internal" else { return }
        let media = items.filter { $0.media && thumbnails[$0.id] == nil }
        for start in stride(from:0,to:media.count,by:12) {
            guard !Task.isCancelled, version == revision, generation == model.directoryGeneration else { return }
            let batch = media[start..<min(start+12,media.count)]
            let images = await ThumbnailReader.shared.read(key.target,key.path,batch.map(\.name))
            guard !Task.isCancelled, version == revision, generation == model.directoryGeneration, target == model.link.target else { return }
            for item in batch {
                if let encoded = images[item.name], let data = Data(base64Encoded:encoded), let image = NSImage(data:data) {
                    thumbnails[item.id] = image
                    model.fileThumbnails.setObject(image,forKey:key.thumbnail(item),cost:data.count + Int(image.size.width * image.size.height) * 4)
                }
            }
        }
    }

    private func cachedThumbnails(_ files:[RemoteFile], key:FileDirectoryKey) -> [Data:NSImage] {
        guard key.storage == "internal" else { return [:] }
        return Dictionary(uniqueKeysWithValues:files.compactMap { item in
            guard item.media, let image = model.fileThumbnails.object(forKey:key.thumbnail(item)) else { return nil }
            return (item.id,image)
        })
    }

    private func relocate(_ source:String, to directory:String, returning:String, copy:Bool = false) {
        let action = copy ? "复制" : "移动"
        perform("正在\(action)", mutating:true) {
            try Model.run(["files",target,copy ? "copy" : "move",source,directory,storageID],script:"desk.py")
        } done: { _ in
            moving = nil
            model.toast("已\(action)到 " + location(directory))
            load(returning)
        }
    }

    // A per-list opaque URL carries no device identity or path outside the app.
    private func dragURL(_ item:RemoteFile) -> URL {
        URL(string:"linkdesk-move://\(revision.uuidString)/\(item.id.base64EncodedString())")!
    }

    private func drop(_ urls:[URL], into folder:RemoteFile) -> Bool {
        guard !blocked, !readingDirectory, !selecting, moving == nil else { return false }
        if urls.count == 1, let source = items.first(where:{ dragURL($0) == urls[0] }) {
            guard source.id != folder.id else { return false }
            relocate(child(source.name),to:child(folder.name),returning:path)
            return true
        }
        return upload(urls,to:path)
    }

    @ObservedObject var model: Model
    let target: String
    @State private var path = ""
    @State private var items: [RemoteFile] = []
    @State private var loaded = false
    @State private var directoryAttempted = false
    @State private var waitingForInitialLoad = true
    @State private var readingDirectory = false
    @State private var directoryRequest = UUID()
    @State private var displayedGeneration: UUID?
    @State private var creating = false
    @State private var folderName = ""
    @State private var deletion: RemoteFile?
    @State private var detail: RemoteFile?
    @State private var preview: URL?
    @State private var active = false
    @State private var storageID = "internal"
    @State private var hovering = false
    @State private var hoveredFolder: Data?
    private var blocked: Bool { model.rootRead != nil || model.working || !model.busy.isEmpty || !model.ready || model.link.target != target }
    private func child(_ name:String) -> String { path.isEmpty ? name : path + "/" + name }
    private func location(_ directory:String) -> String {
        let storage = model.storages.first(where:{ $0.id == storageID })?.name ?? "内部存储"
        return directory.isEmpty ? storage : storage + " / " + directory
    }

    private func perform(_ title:String? = nil, temporary:URL? = nil, mutating:Bool = false, work:@escaping () throws -> Data, done:@escaping (Data) throws -> Void) {
        guard active, !blocked, !readingDirectory else { return }
        if mutating { model.invalidateDirectories() }
        waitingForInitialLoad = false
        readingDirectory = true
        if let title { model.pendingAction = title + "…" }
        model.fileBusy = true
        DispatchQueue.global(qos:.userInitiated).async {
            let result = Result { try work() }
            DispatchQueue.main.async {
                readingDirectory = false
                model.fileBusy = false
                if let title, model.pendingAction == title + "…" { model.pendingAction = nil }
                guard active, model.link.target == target, model.ready else {
                    if let temporary, case .success = result { Self.clean(temporary) }
                    return
                }
                directoryAttempted = true
                do { try done(result.get()) }
                catch {
                    model.toast(error.localizedDescription,error:true)
                    if mutating { load(path) }
                }
            }
        }
    }

    private func load(_ directory:String, storage:String? = nil) {
        guard active, !blocked else { return }
        let selectedStorage = storage ?? storageID
        let key = FileDirectoryKey(target:target,storage:selectedStorage,path:directory)
        let request = UUID()
        let generation = model.directoryGeneration
        directoryRequest = request
        displayedGeneration = generation
        revision = request
        selection.removeAll()
        storageID = selectedStorage
        path = directory
        waitingForInitialLoad = false
        directoryAttempted = false
        readingDirectory = true
        var cached = model.directoryCache[key]
        if cached == nil, let snapshot = model.directorySnapshot,
           snapshot.target == target && snapshot.storage == selectedStorage && snapshot.path.utf8.elementsEqual(directory.utf8) {
            cached = snapshot.items
        }
        items = cached ?? []
        thumbnails = cachedThumbnails(items,key:key)
        loaded = cached != nil
        DispatchQueue.global(qos:.userInitiated).async {
            let result = Result { try RemoteFile.listing(target:target,directory:directory,storage:selectedStorage) }
            DispatchQueue.main.async {
                guard active, directoryRequest == request, model.link.target == target, model.ready else { return }
                readingDirectory = false
                guard generation == model.directoryGeneration else {
                    items = []; thumbnails = [:]; loaded = false
                    return
                }
                directoryAttempted = true
                switch result {
                case .success(let files):
                    items = files
                    thumbnails = cachedThumbnails(files,key:key)
                    loaded = true
                    if model.directoryCache.count >= 32, model.directoryCache[key] == nil,
                       let evicted = model.directoryCache.keys.first { model.directoryCache.removeValue(forKey:evicted) }
                    model.directoryCache[key] = files
                    model.directorySnapshot = (target, selectedStorage, directory, files)
                    if selectedStorage == "internal" && directory.isEmpty { model.protectedListings[Data()] = files }
                case .failure(let error):
                    items = []; thumbnails = [:]; loaded = false; selection.removeAll()
                    model.directoryCache.removeValue(forKey:key)
                    if let snapshot = model.directorySnapshot, snapshot.target == target,
                       snapshot.storage == selectedStorage, snapshot.path.utf8.elementsEqual(directory.utf8) { model.directorySnapshot = nil }
                    model.toast(error is DecodingError ? "无法读取目录列表，请重试。" : error.localizedDescription,error:true)
                }
            }
        }
    }

    private func restoreDirectory() {
        guard !blocked else { return }
        if let request = model.fileDestination {
            model.fileDestination = nil
            if request.target == target {
                load(request.path, storage:"internal")
                return
            }
        }
        guard let cached = model.directorySnapshot, cached.target == target,
              model.storages.contains(where: { $0.id == cached.storage }) else { load(""); return }
        load(cached.path,storage:cached.storage)
    }

    private func change(_ action:String, name:String) {
        let destination = child(name)
        perform(action == "mkdir" ? "正在新建文件夹" : "正在删除", mutating:true) {
            try Model.run(["files",target,action,destination,"",storageID],script:"desk.py")
        } done: { _ in
            model.toast(action == "mkdir" ? "已新建文件夹" : "已删除")
            load(path)
        }
    }

    private func upload(_ urls:[URL], to directory:String) -> Bool {
        guard loaded, !readingDirectory, !blocked, !selecting, moving == nil else { return false }
        guard !urls.isEmpty, urls.allSatisfy({ url in
            guard url.isFileURL,
                  let info = try? url.resourceValues(forKeys:[.isRegularFileKey,.isDirectoryKey,.isSymbolicLinkKey])
            else { return false }
            return info.isSymbolicLink != true && (info.isRegularFile == true || info.isDirectory == true)
        }) else { model.toast("请选择本机普通文件或文件夹。",error:true); return false }
        let volume = storageID
        perform("正在上传（共 \(urls.count) 项）", mutating:true) {
            for (index,url) in urls.enumerated() {
                let destination = directory.isEmpty ? url.lastPathComponent : directory + "/" + url.lastPathComponent
                do { _ = try Model.run(["files",target,"upload",destination,url.path,volume],script:"desk.py") }
                catch {
                    return Data("已上传 \(index)/\(urls.count)，在「\(url.lastPathComponent)」处停止。\(error.localizedDescription)".utf8)
                }
            }
            return Data()
        } done: { error in
            model.toast(error.isEmpty ? "已上传 \(urls.count) 项" : String(decoding:error,as:UTF8.self),error:!error.isEmpty)
            load(path,storage:volume)
        }
        return true
    }

    private func download(_ item:RemoteFile, previewing:Bool) {
        guard loaded, !readingDirectory else { return }
        let destination:URL
        if previewing {
            let directory = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
            destination = directory.appendingPathComponent("预览").appendingPathExtension((item.name as NSString).pathExtension)
        } else {
            let panel = NSSavePanel()
            panel.nameFieldStringValue = item.dir ? item.name + ".zip" : item.name
            if item.dir { panel.allowedContentTypes = [.zip] }
            panel.prompt = "保存"
            guard panel.runModal() == .OK, let url = panel.url else { return }
            guard !FileManager.default.fileExists(atPath:url.path) else { model.toast("文件已存在，请另存为其他名称。",error:true); return }
            destination = url
        }
        let source = child(item.name)
        let title = item.dir ? "正在压缩并下载文件夹" : previewing ? "正在准备预览" : "正在下载"
        perform(title,temporary:previewing ? destination : nil) {
            if previewing {
                try FileManager.default.createDirectory(at:destination.deletingLastPathComponent(),withIntermediateDirectories:false,attributes:[.posixPermissions:0o700])
            }
            do { return try Model.run(["files",target,item.dir ? "archive" : "download",source,destination.path,storageID],script:"desk.py") }
            catch {
                if previewing { Self.clean(destination) }
                throw error
            }
        } done: { _ in
            if previewing { preview = destination } else { model.toast(item.dir ? "文件夹已保存为 ZIP" : "下载完成") }
        }
    }

    private func toggleSelection(_ item:RemoteFile) {
        guard !readingDirectory else { return }
        if !selection.insert(item.id).inserted { selection.remove(item.id) }
    }

    private func batch(_ deleting:Bool) {
        struct Entry: Encodable { let path:String, dir:Bool }
        struct Reply: Decodable { let succeeded:Int, failed:Int }
        guard loaded, !readingDirectory, !blocked, !selectedItems.isEmpty else { return }
        let entries = selectedItems.map { Entry(path:child($0.name),dir:$0.dir) }
        let volume = storageID
        var destination = ""
        if !deleting {
            let panel = NSOpenPanel()
            panel.canChooseDirectories = true
            panel.canChooseFiles = false
            panel.canCreateDirectories = true
            panel.prompt = "保存"
            guard panel.runModal() == .OK, let url = panel.url else { return }
            destination = url.path
        }
        let action = deleting ? "删除" : "下载"
        let encoder = JSONEncoder()
        var batches:[(payload:String,count:Int)] = []
        var parts:[String] = []
        var bytes = 2
        for entry in entries {
            guard let data = try? encoder.encode(entry) else { return }
            if bytes + data.count + 1 > 64 * 1024 || parts.count == 100 {
                batches.append(("[" + parts.joined(separator:",") + "]",parts.count))
                parts = []; bytes = 2
            }
            parts.append(String(decoding:data,as:UTF8.self)); bytes += data.count + 1
        }
        if !parts.isEmpty { batches.append(("[" + parts.joined(separator:",") + "]",parts.count)) }
        perform("正在批量\(action)（共 \(entries.count) 项）",mutating:deleting) {
            var succeeded = 0
            for batch in batches {
                do {
                    let result = try Model.run(["files",target,deleting ? "batch-delete" : "batch-download",batch.payload,destination,volume],script:"desk.py")
                    let reply = try JSONDecoder().decode(Reply.self,from:result)
                    guard reply.succeeded >= 0, reply.succeeded <= batch.count, reply.failed == batch.count - reply.succeeded else { break }
                    succeeded += reply.succeeded
                } catch { break }
            }
            return Data(String(succeeded).utf8)
        } done: { data in
            let succeeded = Int(String(decoding:data,as:UTF8.self)) ?? 0
            let failed = entries.count - succeeded
            selection.removeAll()
            model.toast("已\(action) \(succeeded) 项" + (failed == 0 ? "" : "，\(failed) 项未完成"),error:failed != 0)
            if deleting || failed > 0 { load(path) }
        }
    }

    private static func clean(_ url:URL) {
        try? FileManager.default.removeItem(at:url)
        _ = rmdir(url.deletingLastPathComponent().path)
    }

    var body: some View {
        VStack(spacing:12) {
            HStack(spacing:DeskControlStyle.actionGap) {
                let storageName = model.storages.first { $0.id == storageID }?.name ?? "内部存储"
                DeskDropdown(title:storageName,field:true,choices:model.storages.map { storage in
                    DeskDropdownChoice(title:storage.name,selected:storage.id == storageID) { load("",storage:storage.id) }
                }).disabled(moving != nil)
                .accessibilityLabel("存储位置").accessibilityValue(storageName).help(storageName)
                Spacer(minLength:0)
                Button { load(path) } label:{ Image(deskName:"arrow.clockwise") }
                    .buttonStyle(DeskControlStyle(round:true)).help("刷新").accessibilityLabel("刷新")
                if moving != nil {
                    DeskAction("根目录",icon:"folder") { load("") }.disabled(path.isEmpty)
                } else {
                    DeskDropdown(title:currentShortcut,icon:"tray",width:180,choices:Self.shortcuts.map { entry in
                        DeskDropdownChoice(title:entry.name,selected:currentShortcut == entry.name) { load(entry.path,storage:"internal") }
                    }).help(currentShortcut + " · 打开头显内部存储中的常用文件夹")
                    .accessibilityLabel("快捷入口").accessibilityValue(currentShortcut)
                    DeskAction("新建文件夹",icon:"folder.badge.plus") { folderName = ""; creating = true }.disabled(!loaded || readingDirectory || selecting)
                    DeskAction("上传文件",icon:"arrow.up.circle",prominent:true) {
                        let panel = NSOpenPanel()
                        panel.canChooseDirectories = true
                        panel.canChooseFiles = true
                        panel.allowsMultipleSelection = true
                        if panel.runModal() == .OK { _ = upload(panel.urls,to:path) }
                    }.disabled(!loaded || readingDirectory || selecting)
                }
                DeskViewSwitcher(grid: $grid)
            }.deskPagePadding()
            HStack(spacing:DeskControlStyle.actionGap) {
                Text(location(path))
                    .lineLimit(1).truncationMode(.middle)
                    .help((model.storages.first(where:{ $0.id == storageID })?.root ?? "/sdcard") + "/" + path)
                if !path.isEmpty {
                    Button { load(path.split(separator:"/").dropLast().joined(separator:"/")) } label: {
                        Image(deskName:"arrow.turn.up.left")
                    }.buttonStyle(DeskControlStyle(round:true)).help("返回上一级").accessibilityLabel("返回上一级")
                }
                Spacer(minLength:0)
            }.deskPagePadding()
            HStack(spacing:DeskControlStyle.actionGap) {
                if let moving {
                    Text("选择「\(moving.name)」的\(copying ? "复制" : "移动")目标文件夹")
                        .lineLimit(1).truncationMode(.middle)
                    Spacer()
                    DeskAction("取消") { self.moving = nil; load(origin) }
                    DeskAction(copying ? "复制到此" : "移动到此",prominent:true) {
                        relocate(moveSource,to:path,returning:origin,copy:copying)
                    }
                        .disabled(path == origin || readingDirectory)
                } else if selecting {
                    DeskAction(allSelected ? "取消全选" : "全选") {
                        if allSelected { selection.removeAll() } else { selection = Set(items.map(\.id)) }
                    }.disabled(!loaded || readingDirectory || items.isEmpty)
                    Text("已选 \(selection.count) 项").lineLimit(1)
                    Spacer(minLength:0)
                    DeskAction("下载",icon:"arrow.down",prominent:true) { batch(false) }
                        .disabled(selection.isEmpty || readingDirectory)
                    DeskAction("删除",icon:"trash",role:.destructive) { batchDeletion = true }
                        .disabled(selection.isEmpty || readingDirectory)
                    DeskAction("取消") { selecting = false; selection.removeAll() }
                } else {
                    Text("拖入本机文件或文件夹即可上传，拖动头显内的项目到文件夹即可移动")
                        .lineLimit(1)
                    Spacer(minLength:0)
                    if loaded { Text("\(items.count) 项") }
                    DeskAction("多选",icon:"checkmark.square") { selecting = true }
                        .disabled(!loaded || readingDirectory || items.isEmpty)
                }
            }.foregroundStyle(.secondary).deskPagePadding()
            ScrollView {
                if grid {
                    LazyVGrid(columns:[GridItem(.adaptive(minimum:148),spacing:12)],spacing:16) {
                        entries
                    }.padding(.vertical,4)
                } else {
                    LazyVStack(spacing:0) { entries }
                }
            }.deskScrollMargins().id(revision)
            .task(id:grid && moving == nil && !blocked && !readingDirectory ? revision : nil) {
                if grid && moving == nil && !blocked && !readingDirectory { await fetchThumbnails() }
            }.deskListLoading(!loaded && !directoryAttempted && (readingDirectory || waitingForInitialLoad))
            .overlay {
                if (!readingDirectory || directoryAttempted) && !waitingForInitialLoad && visibleItems.isEmpty && !blocked {
                    ContentUnavailableView(loaded ? (moving == nil ? "空文件夹" : "没有可进入的子目录") : "请刷新目录",systemImage:"folder")
                        .frame(maxWidth:.infinity,maxHeight:.infinity)
                }
            }
        }.padding(.top,16).frame(maxWidth:.infinity,maxHeight:.infinity).contentShape(Rectangle()).disabled(blocked)
        .overlay { if hovering && hoveredFolder == nil { RoundedRectangle(cornerRadius:10).stroke(Color.accentColor,lineWidth:2).allowsHitTesting(false) } }
        .dropDestination(for:URL.self) { urls,_ in upload(urls,to:path) } isTargeted: {
            hovering = $0 && !blocked && loaded && !readingDirectory && !selecting && moving == nil
        }
        .onAppear { active = true; restoreDirectory() }
        .onChange(of:blocked) { _, busy in
            if active && !busy && waitingForInitialLoad { restoreDirectory() }
            else if active && !busy && displayedGeneration != model.directoryGeneration { load(path) }
        }
        .onChange(of:model.directoryGeneration) { _, generation in
            if active && !blocked && displayedGeneration != generation { load(path) }
        }
        .onDisappear {
            active = false
            directoryRequest = UUID()
            if let preview { Self.clean(preview) }
            preview = nil
        }
        .onReceive(NotificationCenter.default.publisher(for:NSApplication.willTerminateNotification)) { _ in
            if let preview { Self.clean(preview) }
        }
        .quickLookPreview($preview)
        .onChange(of:preview) { old,_ in if let old { Self.clean(old) } }
        .alert("新建文件夹",isPresented:$creating) {
            TextField("文件夹名称",text:$folderName)
            Button("取消",role:.cancel) {}
            Button("新建") { change("mkdir",name:folderName) }
                .disabled(folderName.trimmingCharacters(in:.whitespacesAndNewlines).isEmpty || [".",".."].contains(folderName) || folderName.contains("/"))
        }
        .alert("确认删除？",isPresented:Binding(get:{deletion != nil},set:{if !$0 { deletion = nil }}),presenting:deletion) { item in
            Button("取消",role:.cancel) {}
            Button("删除",role:.destructive) { change("delete",name:item.name) }
        } message: { item in Text("将永久删除 \(location(child(item.name)))。仅可删除文件或空文件夹。") }
        .alert("确认批量删除？",isPresented:$batchDeletion) {
            Button("取消",role:.cancel) {}
            Button("删除",role:.destructive) { batch(true) }
        } message: {
            Text("将永久删除所选 \(selection.count) 项，包括文件夹内的全部内容，无法恢复。")
        }
        .alert("文件详情",isPresented:Binding(get:{detail != nil},set:{if !$0 { detail = nil }}),presenting:detail) { _ in
            Button("关闭",role:.cancel) {}
        } message: { item in
            Text(location(child(item.name)) + "\n\n" + (item.dir ? "文件夹" : formattedSize(item)))
        }
    }

    private var entries: some View {
        ForEach(visibleItems) { item in
            if moving != nil || selecting || readingDirectory {
                entry(item)
            } else if item.dir {
                entry(item).draggable(dragURL(item))
                    .dropDestination(for:URL.self) { urls,_ in drop(urls,into:item) }
                    isTargeted: { over in
                        if over { hoveredFolder = item.id } else if hoveredFolder == item.id { hoveredFolder = nil }
                    }
            } else {
                entry(item).draggable(dragURL(item))
            }
            if !grid { Divider() }
        }
    }

    private func entry(_ item:RemoteFile) -> some View {
        let movie = UTType(filenameExtension:(item.name as NSString).pathExtension)?.conforms(to:.movie) == true
        let icon = Image(deskName:item.dir ? "folder" : item.media ? (movie ? "video" : "photo") : "doc", side:grid ? 44 : 22)
            .foregroundStyle(item.dir ? Color.accentColor : .secondary)
        let name = Text(item.name).lineLimit(1).truncationMode(.middle).help(item.name)
        return Group {
            if grid {
                VStack(spacing:4) {
                    ZStack {
                        if let image = thumbnails[item.id] {
                            Image(nsImage:image).resizable().scaledToFit()
                            if movie { Image(deskName:"play.circle.fill").font(.title).foregroundStyle(.white).shadow(radius:3) }
                        } else { icon.font(.system(size:44)) }
                    }.frame(maxWidth:.infinity).frame(height:100).clipShape(RoundedRectangle(cornerRadius:10))
                    HStack(spacing:8) {
                        name.frame(maxWidth:.infinity,alignment:.leading)
                        if selecting { selectionMark(item) }
                        else {
                            Menu { actions(item) } label: { Image(deskName:"ellipsis.circle",side:18).frame(width:28,height:28).contentShape(Rectangle()) }
                                .menuStyle(.borderlessButton).menuIndicator(.hidden).deskDropdownInk().fixedSize().deskHover(radius:14).accessibilityLabel("操作 " + item.name)
                                .disabled(readingDirectory)
                        }
                    }.frame(height:28)
                }
                .padding(.horizontal,10).padding(.vertical,8)
                .contentShape(Rectangle()).contextMenu { if !selecting && !readingDirectory { actions(item) } }
                .onTapGesture(count:selecting ? 1 : 2) { if selecting { toggleSelection(item) } else { open(item) } }
                .accessibilityAction(named:Text(selecting ? "选择" : item.dir ? "打开" : "详情")) {
                    if selecting { toggleSelection(item) } else if item.dir { open(item) } else { detail = item }
                }
            } else {
                HStack(spacing:DeskControlStyle.actionGap) {
                    if selecting { selectionMark(item) }
                    icon.font(.title2).frame(width:30)
                    name.frame(maxWidth:.infinity,alignment:.leading)
                    if !item.dir { Text(formattedSize(item)).foregroundStyle(.secondary) }
                    if moving == nil && !selecting {
                        Group {
                            rowAction(item.dir ? "下载为 ZIP" : "下载",icon:"arrow.down",item:item) { download(item,previewing:false) }
                            rowAction("复制",icon:"plus.square.on.square",item:item) { selectDestination(for:item,copy:true) }
                            rowAction("移动",icon:"folder.move",item:item) { selectDestination(for:item,copy:false) }
                            rowAction("详情",icon:"info.circle",item:item) { detail = item }
                            rowAction("删除",icon:"trash",item:item,role:.destructive) { deletion = item }
                        }.disabled(readingDirectory)
                    }
                }.padding(.vertical,10).contentShape(Rectangle())
                .onTapGesture(count:selecting ? 1 : 2) { if selecting { toggleSelection(item) } else { open(item) } }
                .accessibilityAction(named:Text(selecting ? "选择" : item.dir ? "打开" : "详情")) {
                    if selecting { toggleSelection(item) } else if item.dir { open(item) } else { detail = item }
                }
            }
        }.modifier(FileEntryHover(grid: grid, targeted: hoveredFolder == item.id || selection.contains(item.id)))
            .accessibilityAddTraits(selection.contains(item.id) ? .isSelected : [])
    }

    private func selectionMark(_ item:RemoteFile) -> some View {
        Image(systemName:selection.contains(item.id) ? "checkmark.square.fill" : "square")
            .font(.system(size:18)).foregroundStyle(selection.contains(item.id) ? Color.accentColor : Color.secondary)
            .frame(width:28,height:28).accessibilityHidden(true)
    }

    private func open(_ item:RemoteFile) {
        if item.dir { load(child(item.name)) }
        else if item.media { download(item,previewing:true) }
    }

    private func formattedSize(_ item:RemoteFile) -> String {
        ByteCountFormatter.string(fromByteCount:item.size,countStyle:.file)
    }

    private func selectDestination(for item:RemoteFile,copy:Bool) {
        origin = path
        copying = copy
        moving = item
    }

    private func rowAction(_ title:String, icon:String, item:RemoteFile, role:ButtonRole? = nil,
                           action:@escaping () -> Void) -> some View {
        Button(role:role,action:action) { Image(deskName:icon) }
            .buttonStyle(DeskControlStyle(round:true)).help(title).accessibilityLabel("\(title) \(item.name)")
    }

    @ViewBuilder private func actions(_ item:RemoteFile) -> some View {
        if item.dir { Button { open(item) } label: { Label("打开",deskImage:"folder") } }
        if item.media { Button { open(item) } label: { Label("预览",deskImage:"eye") } }
        if moving == nil {
            Button { download(item,previewing:false) } label: { Label(item.dir ? "下载为 ZIP" : "下载",deskImage:"arrow.down") }
            Button { selectDestination(for:item,copy:true) } label: { Label("复制",deskImage:"plus.square.on.square") }
            Button { selectDestination(for:item,copy:false) } label: { Label("移动",deskImage:"folder.move") }
            Button { detail = item } label: { Label("详情",deskImage:"info.circle") }
            Button(role:.destructive) { deletion = item } label: { Label("删除",deskImage:"trash") }
        }
    }
}

private struct ProtectionShackle: Shape {
    var turn: CGFloat
    var lift: CGFloat
    var animatableData: AnimatablePair<CGFloat,CGFloat> {
        get { AnimatablePair(turn,lift) }
        set { turn = newValue.first; lift = newValue.second }
    }
    func path(in rect:CGRect) -> Path {
        let scale = rect.width / 24
        func point(_ x:CGFloat,_ y:CGFloat) -> CGPoint { CGPoint(x:x * scale,y:y * scale) }
        let top = 2 - lift
        var path = Path()
        path.move(to:point(10,12))
        path.addLine(to:point(10,7-lift))
        path.addCurve(to:point(20 - 18 * turn,7-lift),
                      control1:point(10,top), control2:point(20 - 18 * turn,top))
        path.addLine(to:point(20 - 18 * turn,12 - lift - 2 * turn))
        return path
    }
}

struct DeskLock: View {
    let locked: Bool
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    var body: some View {
        let color = locked ? Color(red:0.031,green:0.482,blue:1) : Color(red:0.35,green:0.36,blue:0.38)
        ZStack {
            Path { p in
                p.addRect(CGRect(x:9,y:12,width:13,height:9))
                p.move(to:CGPoint(x:15.5,y:15)); p.addLine(to:CGPoint(x:15.5,y:18))
            }.stroke(color,style:StrokeStyle(lineWidth:1.65,lineCap:.round,lineJoin:.round))
            ProtectionShackle(turn:locked ? 0 : 1,lift:locked ? 0 : 2)
                .stroke(color,style:StrokeStyle(lineWidth:1.65,lineCap:.round,lineJoin:.round))
                .transaction { $0.animation = nil }
        }
        .frame(width:24,height:24).scaleEffect(0.75).frame(width:18,height:18)
        .offset(x:locked ? -2.625 : 0)
        .phaseAnimator(reduceMotion ? [false] : [false,true,false],trigger:locked) { content, phase in
            content.scaleEffect(phase ? 1.1 : 1)
        } animation: { _ in .easeInOut(duration:0.12) }
    }
}

private struct StorageProtectionTree: View {
    @ObservedObject var model:Model
    let target:String
    let requestedState:Bool
    @State private var rootFailed = false
    @State private var readingDirectory = false

    private struct Row: Identifiable {
        let item:RemoteFile, path:String, depth:Int
        var id:Data { Data(path.utf8) }
    }

    private var rows:[Row] {
        var result:[Row] = []
        func append(_ directory:String, depth:Int) {
            for item in model.protectedListings[Data(directory.utf8)] ?? [] {
                let path = directory.isEmpty ? item.name : directory + "/" + item.name
                let row = Row(item:item,path:path,depth:depth)
                result.append(row)
                if item.dir && model.expandedFolders.contains(row.id) { append(path,depth:depth + 1) }
            }
        }
        append("",depth:0)
        return result
    }

    private var available:Bool { model.rootRead == nil && model.canManageStorage(target:target) }

    private func load(_ directory:String) {
        guard available else { return }
        model.notice = ""
        model.fileBusy = true
        readingDirectory = true
        let key = Data(directory.utf8)
        DispatchQueue.global(qos:.userInitiated).async {
            let result = Result { try RemoteFile.protectionListing(target:target,directory:directory) }
            DispatchQueue.main.async {
                readingDirectory = false
                model.fileBusy = false
                guard model.ready, model.link.target == target else { return }
                switch result {
                case .success(let items):
                    model.protectedListings[key] = items
                    if directory.isEmpty {
                        rootFailed = false
                        if model.directorySnapshot == nil {
                            model.directorySnapshot = (target, "internal", "", items)
                        }
                    }
                case .failure(let error):
                    if directory.isEmpty { rootFailed = true }
                    else { model.expandedFolders.remove(key) }
                    model.toast(error is DecodingError ? "无法读取目录列表，请重试。" : error.localizedDescription,error:true)
                }
            }
        }
    }

    private static func folded(_ path:String) -> String {
        path.trimmingCharacters(in:CharacterSet(charactersIn:"/"))
            .precomposedStringWithCanonicalMapping
            .folding(options:.caseInsensitive,locale:Locale(identifier:"en_US_POSIX"))
    }


    static func protection(_ path:String, rules:[String]) -> (explicit:String?, inherited:Bool) {
        let key = folded(path)
        let explicit = rules.first { folded($0) == key }
        let inherited = rules.contains { key.hasPrefix(folded($0) + "/") }
        return (explicit,inherited)
    }

    private func rowView(_ row:Row) -> some View {
        let open = model.expandedFolders.contains(row.id)
        let protection = Self.protection(row.path,rules:model.report?.protected ?? [])
        let locked = protection.inherited || protection.explicit != nil
        let compatible = !row.path.contains("\\") && !row.path.unicodeScalars.contains { $0.value < 32 }
        let action = protection.inherited ? "由上级目录保护" : locked ? "解除保护" : compatible ? "添加保护" : "此路径无法设置保护"
        return HStack(spacing:8) {
            if row.item.dir {
                Button {
                    if open { model.expandedFolders.remove(row.id) }
                    else {
                        model.expandedFolders.insert(row.id)
                        if model.protectedListings[row.id] == nil { load(row.path) }
                    }
                } label: {
                    Image(deskName:"chevron.down")
                        .rotationEffect(.degrees(open ? 0 : -90))
                        .frame(width:24,height:24).contentShape(Rectangle())
                }.buttonStyle(.borderless).deskHover()
                    .help(open ? "收起目录" : "展开目录")
                    .accessibilityLabel((open ? "收起 " : "展开 ") + row.item.name)
            } else { Color.clear.frame(width:24,height:24).accessibilityHidden(true) }
            Image(deskName:row.item.dir ? "folder" : "doc").accessibilityHidden(true)
            Text(row.item.name).lineLimit(1).truncationMode(.middle).help(row.path)
            Spacer(minLength:8)
            Button {
                if let rule = protection.explicit { model.cleanup("unprotect",target:target,arg:rule) }
                else { model.cleanup("protect",target:target,arg:row.path) }
            } label: {
                DeskLock(locked:locked)
                    .frame(width:28,height:28).contentShape(Rectangle())
            }.buttonStyle(.plain).deskHover(tint:Color.black.opacity(0.06)).help(action)
                .accessibilityLabel(action + " · " + row.item.name)
                .disabled(!available || model.report == nil || protection.inherited || (!compatible && !locked))
        }.padding(.leading,CGFloat(min(row.depth,12)) * 16)
    }

    var body:some View {
        VStack(alignment:.leading,spacing:8) {
            HStack(spacing:DeskControlStyle.actionGap) {
                Text("内部存储").font(.headline)
                Button { model.invalidateDirectories(); load("") } label: { Image(deskName:"arrow.clockwise") }
                    .buttonStyle(DeskControlStyle(round:true)).help("刷新目录").accessibilityLabel("刷新目录").disabled(!available)
                Spacer()
                if requestedState && model.report == nil && model.cleaning != "state" {
                    DeskAction("重试读取保护状态",icon:"arrow.clockwise") {
                        model.notice = ""
                        model.cleanup("state",target:target)
                    }.disabled(!available)
                }
            }.frame(minHeight:DeskControlStyle.height).deskPagePadding()
            if let root = model.protectedListings[Data()] {
                if root.isEmpty {
                    ContentUnavailableView("内部存储为空",systemImage:"folder")
                        .frame(maxWidth:.infinity,maxHeight:.infinity)
                } else {
                    List(rows) { rowView($0) }.listStyle(.plain).deskScrollMargins()
                }
            } else if rootFailed {
                ContentUnavailableView {
                    Label("无法读取内部存储",systemImage:"folder")
                } actions: {
                    DeskAction("重试",icon:"arrow.clockwise") { load("") }.disabled(!available)
                }.frame(maxWidth:.infinity,maxHeight:.infinity)
            } else { Spacer(minLength:0) }
        }.preference(key: DeskLoadingKey.self, value: (readingDirectory || model.rootRead != nil) && model.protectedListings[Data()] == nil && !rootFailed)
        .onChange(of:available,initial:true) { _, available in
            if available && model.protectedListings[Data()] == nil && !rootFailed { load("") }
        }
    }
}

private struct CleanupPage: View {
    @ObservedObject var model:Model
    let target:String
    @State private var section = "首页"
    @State private var requestedState = false
    @State private var pending:String?
    @State private var argument:String?
    @State private var explanation = ""
    private func bytes(_ value:Int64) -> String {
        value == 0 ? "0 B" : ByteCountFormatter.string(fromByteCount:value,countStyle:.file)
    }
    private func cleanedItems(files:Int, apps:Int) -> String {
        guard apps > 0 else { return "\(files) 个文件" }
        let caches = "\(apps) 个应用的缓存"
        return files > 0 ? "\(files) 个文件 · \(caches)" : caches
    }
    private func ask(_ action:String, _ arg:String?, _ message:String) {
        argument = arg
        explanation = message
        pending = action
    }
    private func option(_ title:String, _ key:String, _ enabled:Bool) -> some View {
        DeskSwitch(title:title,isOn:Binding(get:{ enabled },set:{ on in
            if key == "autoScan" && on && model.report?.autoClean == true {
                ask(key,"1","重新开启扫描会恢复工具残留自动清理。应用缓存需手动清理。")
            } else if key == "autoClean" && on {
                ask(key,"1","仅在连接后自动扫描开启时生效。直接移除有本机记录且校验相符的本工具过期临时组件。应用缓存需手动清理。")
            } else { model.cleanup(key,target:target,arg:on ? "1" : "0") }
        }))
    }
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    private func ring(_ title:String, _ value:String, _ detail:String, spinning:Bool, removing:Bool = false) -> some View {
        ZStack {
            Circle().stroke(Color.accentColor.opacity(0.09),lineWidth:14)
            TimelineView(.animation(minimumInterval:1/30,paused:!spinning || reduceMotion)) { context in
                let period = removing ? 0.92 : 1.4
                let turns = context.date.timeIntervalSinceReferenceDate.truncatingRemainder(dividingBy:period) / period
                ZStack {
                if removing {
                    Circle().trim(from:0,to:0.4)
                        .stroke(Color.mint,style:StrokeStyle(lineWidth:6,lineCap:.round)).padding(15)
                        .rotationEffect(.degrees(reduceMotion ? 90 : -turns * 360))
                }
                Circle().trim(from:0,to:spinning ? 0.68 : 1)
                    .stroke(AngularGradient(colors:spinning ? [.cyan.opacity(0.05),.cyan,.blue,.cyan.opacity(0.05)] : [.blue,.cyan,.blue],center:.center),
                            style:StrokeStyle(lineWidth:14,lineCap:.round))
                    .rotationEffect(.degrees(spinning && !reduceMotion ? turns * 360 : -90))
                }
            }.accessibilityHidden(true)
            VStack(spacing:8) {
                Text(title).font(.system(size:15,weight:.medium)).foregroundStyle(.secondary)
                    .lineLimit(1).minimumScaleFactor(0.7)
                Text(value).font(.system(size:38,weight:.semibold,design:.rounded)).monospacedDigit()
                    .lineLimit(1).minimumScaleFactor(0.55)
                Text(detail).font(.callout).foregroundStyle(.secondary)
                    .lineLimit(1).minimumScaleFactor(0.7)
            }.frame(width:188).multilineTextAlignment(.center)
        }.frame(width:224,height:224).padding(7).accessibilityElement(children:.combine)
    }

    private var home:some View {
        let report = model.report
        let safe = report?.items.filter { $0.canClean && $0.safe } ?? []
        let direct = safe.reduce(Int64(0)) { $0 + $1.size }
        let scanned = report?.scanned == true
        let cleaned = report?.cleanedCount ?? 0
        let cleanedApps = report?.cleanedApps ?? 0
        let cacheStatus = report?.cacheStatus ?? ""
        let noSafeItems = scanned && safe.isEmpty
        let availableDetail = report.map { $0.total > 0 ? "剩余可用空间：\(bytes($0.free))" : "空间信息暂不可用" } ?? "空间信息暂不可用"
        let working = !model.cleaning.isEmpty
        let removing = ["safe","clean"].contains(model.cleaning)
        let failed = model.cleanupFailure
        let finished = model.didClean && failed.isEmpty
        let canStart = scanned && !finished && failed.isEmpty && !safe.isEmpty
        return VStack(spacing:22) {
            Spacer(minLength:4)
            if working {
                ring("头显存储",removing ? "清理中" : model.cleaning == "state" ? "读取中" : "扫描中","请保持设备连接",spinning:true,removing:removing)
            } else if !failed.isEmpty {
                ring("头显存储",failed,"请重新扫描",spinning:false)
            } else if finished {
                ring("本次已清理",bytes(report?.cleanedBytes ?? 0),cleaned > 0 || cleanedApps > 0 ? "清理完成" : "未清理任何项目",spinning:false)
            } else if scanned {
                ring("可清理空间估算",noSafeItems ? "没有可清理项目" : bytes(direct),noSafeItems ? availableDetail : "共 \(safe.count) 项",spinning:false)
            } else {
                ring("可用空间",report.map { $0.total > 0 ? bytes($0.free) : "待扫描" } ?? "待扫描",
                     report.map { $0.total > 0 ? "共 " + bytes($0.total) : "头显存储" } ?? "头显存储",spinning:false)
            }
            Group {
                if working {
                    Text(removing ? "正在复核并清理所选项目" : "正在核对头显存储")
                } else if finished {
                    Text("本次清理 \(cleanedItems(files:cleaned,apps:cleanedApps))").font(.headline).foregroundStyle(.primary)
                } else if !failed.isEmpty {
                    Text(failed == "结果未核实" ? "未确认释放空间，请重新扫描" : "请检查设备连接后重试")
                } else if noSafeItems {
                    if !cacheStatus.isEmpty { Text(cacheStatus) } else { EmptyView() }
                } else if !cacheStatus.isEmpty {
                    Text(cacheStatus)
                } else {
                    Text("应用缓存清理后，部分内容可能需要重新下载")
                }
            }.foregroundStyle(.secondary).font(.system(size:14))
                .lineLimit(1).minimumScaleFactor(0.65).multilineTextAlignment(.center)
            HStack(spacing:DeskControlStyle.actionGap) {
                DeskAction("一键清理截图",icon:"trash",role:.destructive) { model.clearCaptureFiles("clear-screenshots",target:target) }
                DeskAction("一键清理录屏",icon:"trash",role:.destructive) { model.clearCaptureFiles("clear-recordings",target:target) }
            }.disabled(working)
            DeskAction(working ? "请稍候" : canStart ? "开始清理" :
                       finished || noSafeItems || !failed.isEmpty ? "重新扫描" : "开始扫描",
                       icon:canStart ? "trash" : "magnifyingglass",prominent:true) {
                model.cleanup(canStart ? "safe" : "scan",target:target)
            }.disabled(working)
            Spacer(minLength:4)
        }.frame(maxWidth:.infinity,maxHeight:.infinity)
    }

    var body:some View {
        VStack(alignment:.leading,spacing:14) {
            HStack(spacing:DeskControlStyle.actionGap) {
                if section != "首页" {
                    DeskAction("返回首页",icon:"chevron.left") { section = "首页" }
                }
                Spacer()
                ForEach([("明细","storage.details"), ("文件保护","storage.protect"),
                         ("回收站","storage.trash"), ("清理历史","storage.history"),
                         ("设置","storage.settings")], id: \.0) { item, icon in
                    DeskAction(item,icon:icon,prominent:section == item,selection:true) { section = item }
                        .accessibilityAddTraits(section == item ? .isSelected : [])
                        .disabled(model.report == nil && item != "文件保护")
                }
            }.deskPagePadding()
            if section == "首页" { ScrollView { home.padding(.bottom,12) }.deskScrollMargins() }
            else if section == "文件保护" {
                StorageProtectionTree(model:model,target:target,requestedState:requestedState)
            }
            else if let report = model.report { content(report) }
        }.padding(.top,16)
        .disabled(model.working || !model.busy.isEmpty || model.loadingApps || !model.jobs.isEmpty)
        .onChange(of:model.canManageStorage(target:target),initial:true) { _, available in
            if available && model.report == nil && !requestedState {
                requestedState = true
                model.cleanup("state",target:target)
            }
        }
        .alert(pending == "purge" ? "永久删除本机备份？" : "确认操作？",isPresented:Binding(get:{pending != nil},set:{if !$0 { pending = nil }}),presenting:pending) { action in
            Button("取消",role:.cancel) {}
            Button(action == "purge" ? "永久删除" : "确认",role:.destructive) {
                if ["clean","safe"].contains(action) { section = "首页" }
                model.cleanup(action,target:target,arg:argument)
            }
        } message: { _ in Text(explanation) }
    }

    @ViewBuilder private func content(_ report:CleanupReport) -> some View {
        switch section {
        case "设置":
            ScrollView {
                VStack(alignment:.leading) {
                    option("连接后自动扫描","autoScan",report.autoScan)
                    option("自动清理工具残留","autoClean",report.autoScan && report.autoClean)
                        .disabled(!report.autoScan)
                    Text("关闭自动扫描后，自动清理暂停。应用缓存需手动清理。").foregroundStyle(.secondary)
                }
            }.deskScrollMargins()
        case "清理历史":
            if report.history.isEmpty { ContentUnavailableView("暂无清理记录",systemImage:"clock").frame(maxWidth:.infinity,maxHeight:.infinity) }
            List(report.history.indices,id:\.self) { index in Text(report.history[index]) }.listStyle(.plain).deskScrollMargins()
        case "回收站":
            Text("备份保存在本机，建议保留 7 天。永久删除需手动确认。").foregroundStyle(.secondary).deskPagePadding()
            rows(report.trash,trash:true)
        default:
            Text("累计清理 \(bytes(report.totalCleanedBytes ?? 0)) · \(cleanedItems(files:report.totalCleanedCount ?? 0,apps:report.totalCleanedApps ?? 0))")
                .font(.headline).deskPagePadding()
            rows(report.items,trash:false)
        }
    }

    @ViewBuilder private func rows(_ items:[CleanupItem], trash:Bool) -> some View {
        if items.isEmpty {
            ContentUnavailableView(trash ? "回收站为空" : "暂无结果，可重新扫描",systemImage:trash ? "trash" : "magnifyingglass")
                .frame(maxWidth:.infinity,maxHeight:.infinity)
        } else {
            ScrollView {
                LazyVStack {
                    ForEach(items) { item in
                        HStack(spacing:DeskControlStyle.actionGap) {
                            VStack(alignment:.leading,spacing:4) {
                                Text(item.name).font(.headline)
                                Text(item.path).lineLimit(2).truncationMode(.middle).help(item.path)
                                Text([item.kind,item.reason].filter { !$0.isEmpty }.joined(separator:" · ")).foregroundStyle(.secondary)
                            }.frame(maxWidth:.infinity,alignment:.leading)
                            Text((item.kind == "应用缓存" ? "约 " : "") + bytes(item.size)).monospacedDigit()
                            if trash {
                                DeskAction("恢复",icon:"arrow.uturn.backward") { model.cleanup("restore",target:target,arg:item.id) }
                                DeskAction("彻底删除",icon:"trash",role:.destructive) { ask("purge",item.id,"永久删除本机备份 \(item.path)，此操作无法撤销。不会删除头显上的文件。") }
                            } else if item.canClean {
                                DeskAction(item.safe ? "清理" : "手动清理",icon:"trash",role:.destructive) {
                                    let message = item.kind == "应用缓存"
                                        ? "将清理该应用的缓存。应用可能需要重新下载缓存内容。"
                                        : item.safe
                                        ? "仅在有本机记录且校验相符时，直接移除本工具过期临时组件，不备份。"
                                        : "将文件备份到本机回收站并校验后，从头显移除。"
                                    ask("clean",item.id,"\(item.reason)\n\(item.path)\n\(message)")
                                }
                            } else { Text("仅查看").foregroundStyle(.secondary) }
                        }.padding(.vertical,6)
                        Divider()
                    }
                }
            }.deskScrollMargins()
        }
    }
}

struct DeskControlStyle: ButtonStyle {
    static let actionGap: CGFloat = 8
    static let height: CGFloat = 32
    var prominent = false
    var round = false
    var expand = false
    var selection = false
    @Environment(\.isEnabled) private var enabled
    @Environment(\.isFocused) private var focused
    @Environment(\.colorScheme) private var colorScheme
    @State private var hovering = false

    func makeBody(configuration: Configuration) -> some View {
        let destructive = configuration.role == .destructive
        let ink = destructive ? Color.red : prominent ? (selection || !enabled ? Color.white : Color(red:37/255,green:73/255,blue:248/255)) : Color.primary
        let fill = destructive ? Color.red : Color.accentColor
        let active = enabled && (hovering || configuration.isPressed)
        let light = colorScheme == .light
        let background:Color = {
            if selection { return prominent ? fill : Color.secondary.opacity(0.10) }
            if prominent && !destructive {
                if !enabled { return fill }
                if configuration.isPressed { return Color(red:188/255,green:207/255,blue:1) }
                if hovering { return Color(red:210/255,green:224/255,blue:1) }
                return Color(red:228/255,green:236/255,blue:1)
            }
            if destructive {
                if active && light { return configuration.isPressed ? Color(red:244/255,green:199/255,blue:203/255) : Color(red:249/255,green:216/255,blue:219/255) }
                return fill.opacity(active ? (configuration.isPressed ? 0.25 : 0.18) : 0.10)
            }
            if active && light { return configuration.isPressed ? Color(red:207/255,green:222/255,blue:255/255) : Color(red:224/255,green:235/255,blue:1) }
            return Color.secondary.opacity(active ? (configuration.isPressed ? 0.22 : 0.16) : 0.10)
        }()
        let border:Color = {
            guard prominent && !destructive && enabled && !selection else { return focused ? Color.accentColor : fill.opacity(destructive ? 0.24 : 0.16) }
            if configuration.isPressed { return Color(red:115/255,green:143/255,blue:229/255) }
            if hovering { return Color(red:150/255,green:174/255,blue:242/255) }
            return Color(red:185/255,green:201/255,blue:250/255)
        }()
        let shape = RoundedRectangle(cornerRadius:round ? Self.height / 2 : 7)
        return configuration.label
            .font(.system(size:13,weight:.medium))
            .labelStyle(.titleAndIcon)
            .fixedSize(horizontal:!expand,vertical:false)
            .padding(.horizontal,round ? 0 : 10)
            .frame(width:round ? Self.height : nil,height:Self.height)
            .frame(maxWidth:expand ? .infinity : nil)
            .foregroundStyle(ink)
            .background(background,in:shape)
            .overlay(shape.strokeBorder(border))
            .contentShape(shape)
            .onHover { hovering = $0 }
            .deskHover(radius:round ? Self.height / 2 : 7,tint:selection ? (prominent ? .black.opacity(0.13) : fill.opacity(0.12)) : .clear)
            .opacity(!enabled ? 0.43 : selection && configuration.isPressed ? 0.66 : 1)
    }
}

struct UpdateProgressBorder: View {
    let progress: Double?
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    var body: some View {
        TimelineView(.animation(minimumInterval:1.0/30,paused:progress != nil || reduceMotion)) { context in
            let start = progress == nil && !reduceMotion ? context.date.timeIntervalSinceReferenceDate.truncatingRemainder(dividingBy:2) / 2 : 0
            let length = progress.map { min(1,max(0,$0)) } ?? 0.22
            let end = start + length
            ZStack {
                Circle().trim(from:start,to:min(1,end)).stroke(Color.accentColor,style:StrokeStyle(lineWidth:2.5,lineCap:.round))
                if end > 1 { Circle().trim(from:0,to:end-1).stroke(Color.accentColor,style:StrokeStyle(lineWidth:2.5,lineCap:.round)) }
            }.rotationEffect(.degrees(-90)).padding(1.5)
        }.allowsHitTesting(false).accessibilityHidden(true)
    }
}

private struct DeskUpdateButton: View {
    let title:String
    let checking, installing, available:Bool
    let progress:Double?
    let started:Date
    let action:() -> Void
    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    var body: some View {
        DeskCircularActionButton(title:title,busy:installing || checking,progress:progress,action:action) {
            Group {
                if (installing || checking) && !reduceMotion {
                    TimelineView(.animation) { context in
                        let elapsed = max(0,context.date.timeIntervalSince(started))
                        if installing {
                            let phase = elapsed.truncatingRemainder(dividingBy:1.2) / 1.2
                            ZStack {
                                Image(deskName:"arrow.up").offset(y:-32 * phase)
                                Image(deskName:"arrow.up").offset(y:32 - 32 * phase)
                            }.frame(width:32,height:32).clipShape(Circle())
                        } else {
                            Image(deskName:"arrow.clockwise").rotationEffect(.degrees(elapsed * 360 / 0.7))
                        }
                    }
                } else {
                    Image(deskName:available || installing ? "arrow.up" : "arrow.clockwise")
                }
            }
            .foregroundStyle(available || installing ? Color.accentColor : Color.primary)
        }
        .disabled(checking || installing)
    }
}

private struct DeskCircularActionButton<Content: View>: View {
    let title: String
    let busy: Bool
    let progress: Double?
    let action: () -> Void
    let content: Content

    init(title: String, busy: Bool, progress: Double?, action: @escaping () -> Void,
         @ViewBuilder content: () -> Content) {
        self.title = title
        self.busy = busy
        self.progress = progress
        self.action = action
        self.content = content()
    }

    var body: some View {
        Button(action: action) {
            content
                .frame(width:32,height:32)
                .background(Color.accentColor.opacity(0.09),in:Circle())
                .overlay(Circle().stroke(Color.accentColor.opacity(0.2)))
                .contentShape(Circle())
        }
        .buttonStyle(.plain)
        .overlay { if busy { UpdateProgressBorder(progress:progress) } }
        .help(title)
        .accessibilityLabel(title)
    }
}

struct DeskAction: View {
    let title: String
    let icon: String?
    let role: ButtonRole?
    let prominent: Bool
    let loading: Bool
    let selection: Bool
    let action: () -> Void

    init(_ title: String, icon: String? = nil, role: ButtonRole? = nil,
         prominent: Bool = false, loading:Bool = false, selection:Bool = false, action: @escaping () -> Void) {
        self.title = title
        self.icon = icon
        self.role = role
        self.prominent = prominent
        self.loading = loading
        self.selection = selection
        self.action = action
    }

    var body: some View {
        Button(role:role,action:action) {
            if let icon {
                Label { Text(title) } icon: {
                    ZStack {
                        Image(deskName:icon).opacity(loading ? 0 : 1)
                        if loading { ProgressView().controlSize(.small).scaleEffect(0.7) }
                    }.frame(width:16,height:16)
                }
            } else { Text(title) }
        }.buttonStyle(DeskControlStyle(prominent:prominent,selection:selection))
    }
}

struct DeskDropdownChoice {
    let title: String
    var selected = false
    let action: () -> Void
}

struct DeskDropdown: View {
    let title: String
    var icon: String? = nil
    var field = false
    var width: CGFloat? = nil
    let choices: [DeskDropdownChoice]
    @Environment(\.isEnabled) private var enabled
    @State private var presented = false

    var body: some View {
        Button { presented.toggle() } label: {
            HStack(spacing:8) {
                if let icon { Image(deskName:icon) }
                Text(title).lineLimit(1).truncationMode(.middle)
                if width != nil { Spacer(minLength:2) }
                Image(systemName:"chevron.down").font(.system(size:10,weight:.semibold))
                    .accessibilityHidden(true)
            }
            .font(.system(size:13,weight:.medium))
            .foregroundStyle(Color.primary)
            .padding(.horizontal,10)
            .frame(maxWidth:width,alignment:.leading)
            .frame(height:DeskControlStyle.height)
            .background(field ? Color(nsColor:.controlBackgroundColor) : Color.secondary.opacity(0.10),in:RoundedRectangle(cornerRadius:7))
            .overlay { if field { RoundedRectangle(cornerRadius:7).strokeBorder(Color.accentColor.opacity(0.16)) } }
            .contentShape(Rectangle())
        }.buttonStyle(.plain).fixedSize(horizontal:width == nil,vertical:true)
            .deskHover(radius:7).opacity(enabled ? 1 : 0.43)
            .accessibilityLabel(title).accessibilityAddTraits(.isButton)
            .onChange(of:enabled) { _, value in if !value { presented = false } }
            .popover(isPresented:$presented,attachmentAnchor:.rect(.bounds),arrowEdge:.bottom) {
                let font = NSFont.systemFont(ofSize:13)
                let contentWidth = choices.map { ($0.title as NSString).size(withAttributes:[.font:font]).width }.max() ?? 0
                // 两侧内边距 28、行内间距 16、勾选图标 16，另留 20 给滚动条和字体取整。
                ScrollView {
                    VStack(spacing:2) {
                        ForEach(Array(choices.enumerated()),id:\.offset) { _, choice in
                            Button {
                                presented = false
                                choice.action()
                            } label: {
                                HStack(spacing:8) {
                                    Text(choice.title).font(.system(size:13)).lineLimit(1).truncationMode(.middle)
                                    Spacer(minLength:0)
                                    Image(systemName:"checkmark").foregroundStyle(Color.accentColor)
                                        .frame(width:16)
                                        .opacity(choice.selected ? 1 : 0).accessibilityHidden(true)
                                }.foregroundStyle(Color.primary).padding(.horizontal,8).frame(height:30)
                                    .contentShape(Rectangle())
                            }.buttonStyle(.plain).deskHover(radius:5).help(choice.title)
                                .accessibilityAddTraits(choice.selected ? .isSelected : [])
                        }
                    }.padding(6)
                }.frame(width:min(380,max(150,ceil(contentWidth)+80)),height:min(320,CGFloat(choices.count)*32+10))
            }
    }
}

struct DeskSwitch: View {
    var showHelp: (() -> Void)? = nil
    let title: String
    var icon: String? = nil
    @Binding var isOn: Bool

    var body: some View {
        HStack(spacing:12) {
            Group {
                if icon == "awake" { DeviceRowLabel(title:title,icon:"awake") }
                else if let icon { Label(title,deskImage:icon) } else { Text(title) }
            }.fixedSize(horizontal:false,vertical:true).accessibilityHidden(true)
            if let showHelp {
                Button(action:showHelp) {
                    Image(deskName:"questionmark.circle").foregroundStyle(Color.accentColor)
                        .frame(width:24,height:24).contentShape(Circle())
                }.buttonStyle(.plain).deskHover(radius:nil)
                    .accessibilityLabel(title + "说明").help("查看" + title + "说明")
            }
            Spacer(minLength:8)
            Toggle(title,isOn:$isOn).labelsHidden().toggleStyle(.switch).controlSize(.small).fixedSize().deskHover(radius:14,tint:.accentColor.opacity(0.18))
        }.frame(minHeight:DeskControlStyle.height)
    }
}

extension View {
    func deskPagePadding(_ inset:CGFloat = 20) -> some View {
        padding(.leading,inset).padding(.trailing,inset+8)
    }

    func deskScrollMargins(_ inset:CGFloat = 20) -> some View {
        contentMargins(.leading,inset,for:.scrollContent)
            .contentMargins(.trailing,inset+8,for:.scrollContent)
            .scrollIndicators(.automatic,axes:.vertical)
    }

    func deskField() -> some View {
        padding(.horizontal,8)
            .frame(height:DeskControlStyle.height)
            .background(Color(nsColor:.controlBackgroundColor),in:RoundedRectangle(cornerRadius:7))
            .overlay(RoundedRectangle(cornerRadius:7).strokeBorder(Color.accentColor.opacity(0.16)))
    }

    func deskDropdownInk() -> some View {
        tint(.primary).foregroundStyle(.primary)
    }
}

struct PressFeedback: ButtonStyle {
    var link = false
    @Environment(\.isEnabled) private var enabled
    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    func makeBody(configuration: Configuration) -> some View {
        Group {
            if link { configuration.label.foregroundStyle(Color.accentColor) }
            else { configuration.label }
        }
        .contentShape(Rectangle())
        .opacity(!enabled ? 0.45 : configuration.isPressed ? 0.55 : 1)
        .background {
            RoundedRectangle(cornerRadius:5)
                .fill(Color.accentColor.opacity(configuration.isPressed ? 0.16 : 0))
                .padding(-3).allowsHitTesting(false)
        }
        .animation(reduceMotion || configuration.isPressed ? nil : .easeOut(duration:0.14),value:configuration.isPressed).deskHover()
    }
}

struct QRButton: View {
    @ObservedObject var model: Model
    let target: String?
    var body: some View {
        Button { model.showQRCode() } label: {
            HStack(spacing:6) {
                if model.readingQR { ProgressView().controlSize(.small) }
                else { Image(deskName:"qrcode") }
                Text(model.readingQR ? "识别中…" : "显示二维码")
            }
        }.buttonStyle(DeskControlStyle())
            .disabled(target == nil || model.readingQR)
    }
}

private struct OtherFunctionsPage: View {
    @ObservedObject var model: Model
    @ObservedObject var direct: DirectSession
    let target: String?
    var body: some View {
        ScrollView {
            VStack(alignment:.leading,spacing:16) {
                HStack {
                    Label("头显二维码",deskImage:"qrcode").font(.title3.bold())
                    Spacer()
                    QRButton(model:model,target:target)
                }
                Divider()
                ClipboardSection(model:model,target:target)
                Divider()
                CaptureSection(model:model,direct:direct,target:target)
                Divider()
                InputSection(model:model,meter:model.inputLevelMeter)
            }.padding(.vertical,16)
        }.deskScrollMargins()
        .sheet(item:Binding(get:{ model.qrImage.map { QRImageBox(image:$0) } },set:{ _ in model.clearQRCode() })) { box in
            VStack { Text("头显当前二维码").font(.headline); Image(nsImage:box.image).resizable().interpolation(.none).scaledToFit().frame(width:500,height:500); DeskAction("关闭") { model.clearQRCode() } }.padding(24).frame(width:560,height:620)
        }
    }
}

private enum Page: String, CaseIterable {
    case devices = "我的设备", applications = "应用管理", files = "文件管理", cleanup = "空间管理", other = "其他功能", history = "任务记录", settings = "设置"
    var title: String { self == .history ? "操作日志" : rawValue }
    var icon: String {
        switch self {
        case .devices: "vision.pro"
        case .applications: "square.grid.2x2"
        case .files: "folder"
        case .cleanup: "trash"
        case .other: "wrench.and.screwdriver"
        case .history: "clock"
        case .settings: "gearshape"
        }
    }
}

// Keep the arc center on the button axis regardless of the arrowhead bounds.
struct UpdateRing: View {
    var body: some View {
        Path { path in
            path.addArc(center:CGPoint(x:15,y:15), radius:7.5,
                        startAngle:.degrees(45), endAngle:.degrees(315), clockwise:false)
            path.addLine(to:CGPoint(x:21.7,y:11.1))
            path.move(to:CGPoint(x:17.1,y:11.1))
            path.addLine(to:CGPoint(x:21.7,y:11.1))
            path.addLine(to:CGPoint(x:21.7,y:6.5))
        }
        .stroke(style:StrokeStyle(lineWidth:2.2,lineCap:.round,lineJoin:.round))
        .frame(width:30,height:30)
    }
}

private struct InstallGuide: View {
    @Environment(\.dismiss) private var dismiss

    private func steps(_ title: String, _ lines: [String]) -> some View {
        VStack(alignment:.leading,spacing:9) {
            Text(title).font(.headline)
            ForEach(lines.indices,id:\.self) { i in
                HStack(alignment:.top,spacing:9) {
                    Text(String(i+1)).font(.caption.bold()).foregroundStyle(.blue)
                        .frame(width:18,height:18).background(.blue.opacity(0.1),in:Circle())
                    Text(lines[i]).fixedSize(horizontal:false,vertical:true)
                }
            }
        }
    }

    var body: some View {
        VStack(alignment:.leading,spacing:14) {
            Text("安装说明").font(.title2.bold()).deskPagePadding(22)
            ScrollView {
                VStack(alignment:.leading,spacing:16) {
                    steps("安装 APK、ZIP 或文件夹", [
                        "连接头显，确认目标设备。将可信的 APK、ZIP 或文件夹拖入安装区，也可以点击「选择文件」或「选择文件夹」。拖入后即开始安装。",
                        "每个文件夹只放一个应用，保留 APK 和配套的 OBB 数据包。安装进度见队列，完成后可在「操作日志」查看结果。",
                    ])
                }.frame(maxWidth:.infinity,alignment:.leading)
            }.deskScrollMargins(22)
            Divider()
            HStack {
                DeskAction("overport 官方下载",icon:"arrow.down.circle") { NSWorkspace.shared.open(LinkDeskUpdate.converterDownload) }
                Spacer()
                DeskAction("关闭") { dismiss() }.keyboardShortcut(.cancelAction)
            }.deskPagePadding(22)
        }.padding(.vertical,22).frame(width:520,height:300)
    }
}

private struct QuestGuide: View {
    @Environment(\.dismiss) private var dismiss
    var body: some View {
        VStack(alignment:.leading,spacing:14) {
            Text("Quest 应用转 PICO 应用说明").font(.title2.bold()).deskPagePadding(22)
            ScrollView {
                VStack(alignment:.leading,spacing:14) {
                    Text("需要转换 Quest 应用时，请先完成转换，再回到 VR LinkDesk 安装。普通 APK、ZIP 或文件夹不需要这个流程。")
                    Text("1. 在电脑上打开 overport，选择需要转换的 Quest APK，完成 Quest 转 PICO。")
                    Text("2. 等待 overport 完成转换并导出结果。请保留原 APK 和配套数据包，不要覆盖原文件。")
                    Text("3. 回到 VR LinkDesk，保持「原包安装」关闭，把转换后的 APK 或应用文件夹拖入安装区。")
                    Text("4. VR LinkDesk 会核对转换结果、匹配数据包并开始安装。")
                }.frame(maxWidth:.infinity,alignment:.leading)
            }.deskScrollMargins(22)
            Divider()
            HStack { DeskAction("overport 官方下载",icon:"arrow.down.circle") { NSWorkspace.shared.open(LinkDeskUpdate.converterDownload) }; Spacer(); DeskAction("关闭") { dismiss() } }.deskPagePadding(22)
        }.padding(.vertical,22).frame(width:580,height:400)
    }
}

struct LinkDeskToast: View {
    @ObservedObject var model: Model
    var additionalPending: String? = nil

    var body: some View {
        let pending = model.notice.isEmpty ? (additionalPending ?? model.pendingNotice) : nil
        if pending != nil || !model.notice.isEmpty {
            let tint: Color = pending != nil ? .blue : model.failed ? .red : model.informational ? .blue : .green
            let symbol = model.failed ? "xmark" : model.informational ? "info" : "checkmark"
            HStack(spacing:8) {
                if pending != nil { ProgressView().controlSize(.small) }
                else { Image(deskName:symbol).font(.system(size:10,weight:.bold))
                    .foregroundStyle(.white).frame(width:18,height:18)
                    .background(tint,in:Circle()).accessibilityHidden(true) }
                if model.failed && pending == nil {
                    Button("查看日志") { model.navigate(.history); model.notice = "" }.buttonStyle(.link)
                }
                Text(pending ?? model.notice).font(.system(size:13)).foregroundStyle(.primary)
                    .fixedSize(horizontal:false,vertical:true)
            }
                .padding(.horizontal,12).padding(.vertical,10)
                .frame(maxWidth:320).fixedSize(horizontal:true,vertical:true)
                .background(tint.opacity(0.12),in:RoundedRectangle(cornerRadius:12))
                .background(.regularMaterial,in:RoundedRectangle(cornerRadius:12))
                .shadow(color:.black.opacity(0.14),radius:8).padding(12).allowsHitTesting(model.failed && pending == nil)
        }
    }
}

private struct DeskWindowDrag: NSViewRepresentable {
    final class Region: NSView {
        override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }
        override func mouseDown(with event: NSEvent) {
            window?.performDrag(with: event)
        }
    }

    func makeNSView(context: Context) -> Region { Region() }
    func updateNSView(_ view: Region, context: Context) {}
}

private struct ReleaseNotesView: View {
    let current:String
    let currentNotes:String
    let releases:[(version:String, notes:String?)]
    var body: some View {
        VStack(alignment:.leading,spacing:8) {
            Text("更新日志").font(.callout.weight(.medium))
            ScrollView {
                VStack(alignment:.leading,spacing:10) {
                    ForEach(releases.reversed().map { $0.version },id:\.self) { version in
                        VStack(alignment:.leading,spacing:4) {
                            Text("v\(version)\(version == releases.last?.version ? "（最新正式版）" : "")").fontWeight(.medium)
                            let notes = releases.first { $0.version == version }?.notes?.trimmingCharacters(in:.whitespacesAndNewlines) ?? ""
                            Text(notes.isEmpty ? "暂无更新日志" : notes).fixedSize(horizontal:false,vertical:true).textSelection(.enabled)
                        }
                    }
                    VStack(alignment:.leading,spacing:4) {
                        Text("v\(current)（当前版本）").fontWeight(.medium)
                        Text(currentNotes).fixedSize(horizontal:false,vertical:true).textSelection(.enabled)
                    }
                }.frame(maxWidth:.infinity,alignment:.leading)
            }.frame(maxHeight:160)
        }.font(.callout).frame(maxWidth:.infinity,alignment:.leading)
    }

}

private struct Dashboard: View {
    private enum StorageSection {
        case cleanup, deep
    }

    @ObservedObject var model: Model
    @State private var showOriginalGuide = false
    @State private var showInstallGuide = false
    @State private var showQuestGuide = false
    @ObservedObject var direct: DirectSession
    @State private var logResult = "全部结果"
    @State private var logsToClear = Set<UUID>()
    @State private var confirmClearLogs = false
    @State private var page:Page = CommandLine.arguments.contains("--other") ? .other : .devices
    @State private var uninstalling = false
    @State private var storageSection = StorageSection.cleanup
    @State private var largestAppsFirst = true
    @State private var largestCacheFirst = true
    @State private var hovering = false
    @State private var removal: String?
    @State private var appSearch = ""
    @State private var cacheSearch = ""
    let hideMainWindow: () -> Void
    @State private var launchesAtLogin = SMAppService.mainApp.status == .enabled
    @AppStorage("quitCompletely") private var quitCompletely = false
    @AppStorage("refresh") private var refresh = true
    @AppStorage("keepHistory") private var keepHistory = true
    private let timer = Timer.publish(every:6, on:.main, in:.common).autoconnect()
    private let blue = Color(red:0.02, green:0.34, blue:1)

    private func setLaunchAtLogin(_ enabled:Bool) {
        let service = SMAppService.mainApp
        defer { launchesAtLogin = service.status == .enabled }
        if enabled, service.status == .requiresApproval {
            model.toast("请在「系统设置 → 通用 → 登录项与扩展」中允许 VR LinkDesk 开机启动。",info:true)
            SMAppService.openSystemSettingsLoginItems()
            return
        }
        guard enabled != (service.status == .enabled) else { return }
        do {
            if enabled { try service.register() }
            else { try service.unregister() }
            if enabled, service.status == .requiresApproval {
                model.toast("请在「系统设置 → 通用 → 登录项与扩展」中允许 VR LinkDesk 开机启动。",info:true)
                SMAppService.openSystemSettingsLoginItems()
            } else if enabled == (service.status == .enabled) {
                model.toast(enabled ? "已开启开机自启动" : "已关闭开机自启动")
            } else {
                model.toast("未能确认开机自启动设置，请检查系统登录项。",error:true)
            }
        } catch {
            model.toast(enabled ? "无法开启开机自启动，请检查系统登录项。" : "无法关闭开机自启动，请检查系统登录项。",error:true)
        }
    }

    private func navigation(_ item: Page) -> some View {
        Button { model.navigation = nil; model.fileDestination = nil; page = item } label: {
            HStack(spacing:13) {
                Image(deskName:item.icon, side:22).frame(width:26)
                Text(item.title).font(.system(size:17,weight:.medium))
                Spacer()
            }.foregroundStyle(page == item ? blue : Color.primary)
                .padding(.horizontal,12).frame(height:42)
                .background(blue.opacity(page == item ? 0.14 : 0),in:RoundedRectangle(cornerRadius:10))
                .contentShape(Rectangle())
        }.buttonStyle(.plain).deskHover(radius:10,tint:blue.opacity(page == item ? 0.10 : 0.075)).accessibilityAddTraits(page == item ? .isSelected : [])
        .disabled(["safe","clean","restore","purge"].contains(model.cleaning)
                  || (model.installedUpdateVersion != nil && item != .settings))
    }

    private func footerButton(_ title: String, _ icon: String, _ color: Color,
                              action: @escaping () -> Void) -> some View {
        Button(action: action) {
            HStack(spacing: 5) {
                Image(deskName:icon).frame(width: 16).accessibilityHidden(true)
                Text(title).lineLimit(1)
            }
            .font(.system(size: 14, weight: .medium))
            .foregroundStyle(.white)
            .frame(maxWidth: .infinity, minHeight: 40)
            .background(color, in: RoundedRectangle(cornerRadius: 9))
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain).deskHover(radius:9,tint:.black.opacity(0.14))
    }

    private var sidebarFooter: some View {
        let cleaning = ["safe", "clean", "restore", "purge"].contains(model.cleaning)
        return HStack(spacing:DeskControlStyle.actionGap) {
            footerButton("设置", "gearshape", blue) { page = .settings }
                .accessibilityAddTraits(page == .settings ? .isSelected : [])
                .disabled(cleaning)
            footerButton("退出", "power", Color(red: 0.82, green: 0.13, blue: 0.19)) {
                guard quitCompletely else { hideMainWindow(); return }
                NSApp.terminate(nil)
            }
            .help(quitCompletely ? "彻底退出 VR LinkDesk，停止后台运行" : "隐藏主窗口，VR LinkDesk 继续在菜单栏运行")
        }
    }

    private var versionRow: some View {
        let version = Bundle.main.object(forInfoDictionaryKey:"CFBundleShortVersionString") as? String ?? "开发版"
        let action = model.installingUpdate ? "正在更新至 v\(model.latestUpdateVersion ?? "")" : model.checkingUpdate ? "正在检测更新" : model.latestUpdateVersion.map { "更新至 v\($0)" } ?? "检测更新"
        let updating = model.checkingUpdate || model.installingUpdate || model.installedUpdateVersion != nil
        return VStack(alignment:.leading,spacing:8) {
            HStack(alignment:.center,spacing:8) {
                Text("版本")
                Spacer()
                Text(version)
                if let latest = model.latestUpdateVersion {
                    Text("最新 v\(latest)").font(.caption.weight(.medium))
                        .foregroundStyle(.green).padding(.horizontal,6).padding(.vertical,3)
                        .background(.green.opacity(0.12),in:RoundedRectangle(cornerRadius:4))
                }
                DeskUpdateButton(title:action,checking:model.checkingUpdate,installing:model.installingUpdate,
                                 available:model.latestUpdateVersion != nil,progress:model.updateProgress,started:model.updateAnimationStart) {
                    if model.latestUpdateVersion != nil { model.installUpdate(direct:direct) }
                    else { model.checkForUpdate(manual:true,installWith:direct) }
                }
                .accessibilityValue(model.installingUpdate ? model.updateProgress.map { "下载进度 \(Int($0 * 100))%" } ?? "正在下载或验证" : "")
                .disabled(updating)
                .contextMenu {
                    if model.deltaAvailable {
                        Button("选择已下载的增量包") {
                            let panel = NSOpenPanel()
                            panel.allowedContentTypes = [.zip]
                            panel.allowsMultipleSelection = false
                            if panel.runModal() == .OK, let patch = panel.url {
                                model.installUpdate(direct:direct,localPatch:patch)
                            }
                        }
                    }
                    Button("重新检测更新") { model.checkForUpdate(manual:true) }
                }
            }
        }
        .alert("下载完整安装包？",isPresented:$model.confirmFullUpdate) {
            Button("取消",role:.cancel) {}
            Button("全量更新") { model.installUpdate(direct:direct,full:true) }
        } message: {
            Text("\(model.fullUpdateReason) 是否下载最新正式版 v\(model.latestUpdateVersion ?? "") 的完整安装包（\(model.fullUpdateSize)）？")
        }
    }

    private var releaseNotes: some View {
        let current = Bundle.main.object(forInfoDictionaryKey:"CFBundleShortVersionString") as? String ?? "开发版"
        let resourceNotes = Bundle.main.url(forResource:"CURRENT_RELEASE",withExtension:"txt")
            .flatMap { try? String(contentsOf:$0,encoding:.utf8) }?
            .trimmingCharacters(in:.whitespacesAndNewlines)
        let currentNotes = LinkDeskUpdate.displayNotes(resourceNotes) ?? "暂无更新日志"
        return ReleaseNotesView(current:current,currentNotes:currentNotes,releases:model.updateReleaseNotes)
    }

    var body: some View {
        HStack(spacing:0) {
            VStack(spacing:9) {
                HStack(spacing:9) {
                    Image(nsImage: NSImage(named: "LinkDesk") ?? NSApp.applicationIconImage!)
                        .resizable().frame(width:44,height:44)
                    VStack(alignment: .leading, spacing: 1) {
                        Text("VR LinkDesk").font(.system(size: 20, weight: .bold))
                        Text("版本 " + (Bundle.main.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String ?? "开发版"))
                            .font(.system(size: 12)).foregroundStyle(.secondary)
                    }.lineLimit(1)
                }
                .frame(maxWidth:.infinity)
                .padding(.bottom,14)
                .overlay { DeskWindowDrag().padding(.horizontal,-10).padding(.top,-18) }
                ForEach(Page.allCases.dropLast(), id:\.self) { navigation($0) }
                Spacer()
                ConnectionRows(model:model,direct:direct,inMenu:false)
                sidebarFooter
            }.padding(.horizontal,10).padding(.top,18).padding(.bottom,10).frame(width:226)
                .background(Color(nsColor:.controlBackgroundColor).opacity(0.32).ignoresSafeArea())
            Divider()
            VStack(alignment:.leading,spacing:0) {
                HStack {
                    Text(page.title).font(.system(size:31,weight:.bold)).allowsHitTesting(false)
                    if page == .devices {
                        Spacer()
                        if !model.busy.isEmpty { ProgressView().controlSize(.small) }
                        Button {
                            model.perform(); direct.refresh(model.link, verifyPairing:model.currentPairingNeedsRepair)
                        } label:{ Image(deskName:"arrow.clockwise") }.disabled(model.working)
                            .buttonStyle(DeskControlStyle(round:true))
                            .help("刷新连接状态").accessibilityLabel("刷新连接状态").keyboardShortcut("r")
                    } else if page == .other {
                        Spacer()
                        if model.ready, model.link.target != nil {
                            Circle().fill(.green).frame(width:9,height:9).allowsHitTesting(false)
                            Text(model.link.model + " 已连接").font(.callout).allowsHitTesting(false)
                        }
                    } else if page == .history {
                        Spacer()
                        DeskCapsules(title:"操作结果",selection:$logResult,
                                     first:("全部","全部结果"),second:("进行中","进行中"),third:("成功","成功"),fourth:("失败","失败"),fifth:("已取消","已取消"))
                            .frame(height:DeskControlStyle.height)
                        DeskAction("清空日志",icon:"trash",role:.destructive) {
                            logsToClear = model.clearableLogIDs
                            confirmClearLogs = true
                        }
                        .disabled(model.clearableLogIDs.isEmpty)
                        .alert("确认清空日志",isPresented:$confirmClearLogs) {
                            Button("取消",role:.cancel) {}
                            Button("清空",role:.destructive) { model.clearLogs(logsToClear) }
                        } message: {
                            Text("将清空本机所有分类中已结束的操作日志，无法恢复。进行中的任务和文件不受影响。")
                        }
                    } else if page == .applications {
                        Spacer()
                        DeskCapsules(title:"应用管理",selection:$uninstalling,first:("安装",false),second:("卸载",true)).frame(height:DeskControlStyle.height)
                    } else if page == .cleanup {
                        Spacer()
                        DeskCapsules(title:"空间管理",selection:$storageSection,first:("清理",.cleanup),second:("深度清理",.deep)).frame(height:DeskControlStyle.height)
                            .disabled(["safe","clean","restore","purge"].contains(model.cleaning))
                    }
                }
                .frame(maxWidth:.infinity,alignment:.leading)
                .deskPagePadding().padding(.bottom,14)
                .background { DeskWindowDrag().padding(.top,-20) }
                Divider()
                VStack(spacing: 0) {
                    if page == .devices || (page == .applications && !uninstalling) {
                        summary.deskPagePadding()
                        Divider()
                    }
                    switch page {
                    case .devices:
                        DevicePage(model:model,direct:direct).frame(maxWidth:.infinity)
                    case .applications:
                        if uninstalling && (model.link.target == nil || !model.ready) {
                            OfflineHeadset()
                        } else if uninstalling {
                            applications
                        } else {
                            VStack(spacing:6) {
                                HStack(spacing:DeskControlStyle.actionGap) {
                                    Text("安装位置").fixedSize()
                                    DeskDropdown(title:model.storages.first { $0.id == model.selectedStorageID }?.name ?? "内部存储",
                                                 field:true,width:145,choices:model.storages.map { storage in
                                        DeskDropdownChoice(title:storage.name,selected:storage.id == model.selectedStorageID) { model.selectedStorageID = storage.id }
                                    }).accessibilityLabel("安装位置")
                                    Spacer(minLength:0)
                                    DeskAction("安装说明",icon:"questionmark.circle") { showInstallGuide = true }
                                        .sheet(isPresented:$showInstallGuide) { InstallGuide() }
                                    DeskAction("Quest 应用转 PICO 应用说明",icon:"arrow.triangle.2.circlepath") { showQuestGuide = true }
                                        .sheet(isPresented:$showQuestGuide) { QuestGuide() }
                                }
                                DeskSwitch(showHelp:{ showOriginalGuide = true },title:"原包安装（仅下一批）",isOn:$model.original)
                                    .alert("原包安装说明",isPresented:$showOriginalGuide) {
                                        Button("知道了",role:.cancel) {}
                                    } message: {
                                        Text("开启后，下一批应用会保留原始 APK 和签名，自动匹配 OBB 数据包，不做平台转换。加入安装队列后，开关会自动关闭。\n\n仅在确认应用来源可信、适合直接安装时开启。Quest 专用应用即使安装成功，也可能无法在 PICO 上运行。")
                                    }
                                    .help("仅安装可信文件。保留 APK 和签名，自动匹配数据包，不做平台转换，可能无法运行。")
                            }
                            .deskPagePadding().padding(.top,12)
                            dropArea.deskPagePadding().padding(.top,8)
                            if !model.jobs.isEmpty { queue }
                        }
                    case .files:
                        if let target = model.link.target, model.ready {
                            FileBrowser(model:model,target:target).id(target)
                        } else {
                            OfflineHeadset()
                        }
                    case .cleanup:
                        if let target = model.link.target, model.ready {
                            if deepCleaning { applications }
                            else { CleanupPage(model:model,target:target).id(target) }
                        } else { OfflineHeadset() }
                    case .other:
                        OtherFunctionsPage(model:model,direct:direct,target:model.link.target)
                            .frame(maxWidth:.infinity,maxHeight:.infinity)
                    case .history:
                        records
                    case .settings:
                        Form {
                            DeskSwitch(title:"开机自启动",icon:"power",isOn:Binding(
                                get:{ launchesAtLogin },set:setLaunchAtLogin
                            ))
                                .help("登录 macOS 后在菜单栏后台启动。")
                                .onAppear { launchesAtLogin = SMAppService.mainApp.status == .enabled }
                            DeskSwitch(title:"每 6 秒自动刷新设备状态",isOn:$refresh)
                                .help("Wi-Fi 自动重连开启时，应用会继续检查连接状态。")
                            DeskSwitch(title:"在本机保留最近 100 条操作日志",isOn:$keepHistory)
                                .onChange(of:keepHistory) { _, enabled in
                                    if !enabled { UserDefaults.standard.removeObject(forKey:"history") }
                                }
                            LabeledContent("退出方式") {
                                Picker("退出方式", selection: $quitCompletely) {
                                    Text("前台退出").tag(false)
                                    Text("彻底退出").tag(true)
                                }.labelsHidden().pickerStyle(.segmented).fixedSize().deskHover(segmented:true)
                            }
                            Text(quitCompletely ? "点击左下角“退出”时，关闭窗口和后台程序。" : "点击左下角“退出”时，保留菜单栏图标和后台连接。")
                                .foregroundStyle(.secondary)
                            Section("Mac 权限") {
                                if model.audioInputEnabled {
                                HStack {
                                    Label("辅助功能",deskImage:"accessibility")
                                    Spacer()
                                    Label(model.accessibilityAllowed ? "已获授权" : "当前版本未获授权",deskImage:model.accessibilityAllowed ? "checkmark.circle.fill" : "exclamationmark.circle")
                                        .foregroundStyle(model.accessibilityAllowed ? Color.green : Color.orange)
                                    DeskAction("打开系统设置",icon:"gearshape") { model.openPrivacy() }
                                }
                                Text(model.accessibilityAllowed
                                     ? "已允许当前版本控制魔杖管家，用于重连收音。"
                                     : "请允许 VR LinkDesk 控制魔杖管家。若升级后列表已有同名应用，请移除旧条目，再从「应用程序」添加当前版本。")
                                    .font(.callout).foregroundStyle(.secondary)
                                }
                                HStack {
                                    Label("本地网络",deskImage:"network")
                                    Spacer()
                                    DeskAction("打开系统设置",icon:"gearshape") { model.openPrivacy(network:true) }
                                }
                                Text("用于通过 Wi-Fi 连接头显。连接失败时，请检查 VR LinkDesk 和 ADB 的本地网络权限。")
                                    .font(.callout).foregroundStyle(.secondary)
                            }.onAppear { model.checkAccessibility() }
                            Section("关于 VR LinkDesk") {
                                versionRow
                                releaseNotes
                                DeskAction("VR LinkDesk 官方主页",icon:"arrow.up.right.square") { NSWorkspace.shared.open(LinkDeskUpdate.homepage) }
                            }
                            Section("关于 overport") {
                                HStack(alignment:.center,spacing:8) {
                                    Text("本机 overport")
                                    Spacer()
                                    HStack(spacing:8) {
                                        Text(model.converterVersion ?? "未检测到")
                                        let version = model.availableConverterVersion
                                        let action = model.converterUpdateBusy ? "正在处理 overport 更新" :
                                            version.map { "更新至 \($0)" } ?? "检测 overport 更新"
                                        if let version {
                                            Text("更新至 \(version)").font(.caption.weight(.medium))
                                                .foregroundStyle(.green).padding(.horizontal,6).padding(.vertical,3)
                                                .background(.green.opacity(0.12),in:RoundedRectangle(cornerRadius:4))
                                        }
                                        DeskCircularActionButton(title:action,
                                                                 busy:model.converterUpdateBusy,
                                                                 progress:nil,
                                                                 action:{
                                            if version == nil { model.checkConverterUpdate() }
                                            else { model.installConverterUpdate() }
                                        }) {
                                            Image(deskName:version == nil ? "arrow.clockwise" : "arrow.up")
                                                .foregroundStyle(version == nil ? Color.primary : Color.accentColor)
                                        }
                                        .disabled(model.converterUpdateBusy)
                                    }
                                }
                                Text("安装普通 APK 无需 overport。若要将 Quest 应用转换为 PICO 应用，需使用外部工具进行转换。请先在电脑上安装 overport，再手动完成转换。VR LinkDesk 不会代你操作 overport。").fixedSize(horizontal:false,vertical:true)
                                Text("overport 由 ovrport 团队独立开发。").foregroundStyle(.secondary)
                                HStack(spacing: 8) {
                                    DeskAction("overport 官方下载",icon:"arrow.down.circle") { NSWorkspace.shared.open(LinkDeskUpdate.converterDownload) }
                                    DeskAction("查看 overport 项目与许可",icon:"arrow.up.right.square") { NSWorkspace.shared.open(URL(string:"https://github.com/ovrport/app")!) }
                                }
                            }
                            Section("关于 VR LinkDesk 头显助手") {
                                Text("你可以通过 VR LinkDesk 头显助手开启无线调试。此功能需要头显系统支持。")
                                    .fixedSize(horizontal:false,vertical:true)
                                Text("首次连接时，请让头显和电脑接入同一个可信的 Wi-Fi，用 USB 数据线连接两台设备，在头显内允许调试。随后在电脑端「我的设备」按五步操作；每一步会同时显示电脑端和头显端要做什么。第 3 步请打开头显助手点击「开启无线调试」，显示「已开启」后再回电脑端点击「连接」。")
                                    .fixedSize(horizontal:false,vertical:true)
                            }
                        }.formStyle(.grouped).deskScrollMargins()
                    }
                    Spacer(minLength:0)
                }
                .frame(maxWidth: .infinity, maxHeight: .infinity)
                .overlayPreferenceValue(DeskLoadingKey.self) { loading in
                    if loading { DeskLoadingIndicator().id(page) }
                }
            }.padding(.top,20).padding(.bottom,12).frame(maxWidth:.infinity,maxHeight:.infinity,alignment:.topLeading)
                .background(Color(nsColor:.textBackgroundColor).ignoresSafeArea())
        }.frame(minWidth:TaskRecordsLayout.minimumWindowWidth,minHeight:620).tint(blue)
        .disabled(model.installingUpdate)
        .overlay(alignment:.topTrailing) { LinkDeskToast(model:model,additionalPending:direct.pending) }
        .onAppear { model.startAudioInput(); model.perform(quiet:true); model.checkForUpdate(); model.checkAccessibility(startup:true); direct.refresh() }
        .onChange(of:model.navigation?.id,initial:true) { _,id in
            if id != nil, let nav = model.navigation { page = nav.page }
        }
        .alert("断开连接？",isPresented:Binding(get:{model.disconnectRequest != nil},set:{if !$0 { model.disconnectRequest = nil }}),
               presenting:model.disconnectRequest) { request in
            Button("取消",role:.cancel) { model.recordCancellation("断开 Wi-Fi",menu:model.disconnectFromMenu) }
            Button("断开连接",role:.destructive) {
                guard DeviceFlowModel.state(direct.flowInput(model)).accepts(request) else {
                    model.toast("设备状态已变化，请重新操作。",info:true)
                    return
                }
                model.perform("disconnect",menu:model.disconnectFromMenu)
            }
        } message: { _ in Text(model.link.autoEnabled == true ? "断开本机 Wi-Fi，自动重连将暂停。" : "断开本机 Wi-Fi，保留配对和头显无线调试。") }
        .alert("电脑与头显配对？",isPresented:Binding(
            get:{ model.directPairingToken != nil },
            set:{ if !$0 { model.directPairingToken = nil } }
        ),presenting:model.directPairingToken) { token in
            Button("取消",role:.cancel) { model.recordCancellation("配对电脑") }
            Button(companionAction("配对")) {
                direct.pair(token,using:model)
            }
        } message: { _ in
            Text(companionSetupNote + "如头显要求确认，请核对电脑地址后确认。配对完成后电脑会自动通过 USB 完成头显助手与当前 Wi-Fi 的无线调试准备。")
        }
        .alert("解除上一台电脑并配对？",isPresented:Binding(
            get:{ direct.replacePairingToken != nil },
            set:{ if !$0 { direct.cancelReplacePairing() } }
        )) {
            Button("取消",role:.cancel) { direct.cancelReplacePairing(); model.recordCancellation("配对电脑") }
            Button("解除并配对",role:.destructive) { direct.confirmReplacePairing(using:model) }
        } message: {
            Text("确认后会解除头显与上一台电脑的配对，再与这台电脑配对。上一台电脑将失去访问权限，头显文件会保留。")
        }
        .onChange(of:direct.status?.pairingGeneration) { _,_ in
            model.clearCompanionOffer()
        }
        .onChange(of:model.link.companionTarget(direct.status)) { _,_ in
            model.clearCompanionOffer()
        }
        .onChange(of:direct.status?.verifiedHeadsetToken,initial:true) { _, token in
            if let token { model.acknowledgeVerifiedPairing(token) }
        }
        .onReceive(NotificationCenter.default.publisher(for:NSApplication.didBecomeActiveNotification)) { _ in
            model.checkAccessibility()
            launchesAtLogin = SMAppService.mainApp.status == .enabled
        }
        .onReceive(Timer.publish(every:2,on:.main,in:.common).autoconnect()) { _ in
            if page == .settings { model.checkAccessibility() }
        }
        .onReceive(timer) { _ in
            direct.refresh(model.link, verifyPairing:model.currentPairingNeedsRepair)
            if (refresh || model.autoReconnectActive) && removal == nil && !model.installingUpdate && model.installedUpdateVersion == nil {
                model.perform(quiet:true)
            }
        }
        .onReceive(Timer.publish(every:12,on:.main,in:.common).autoconnect()) { _ in
            if !refresh && !model.autoReconnectActive && removal == nil { model.perform(quiet:true) }
        }
        .onChange(of:appListPage) { _, current in
            model.showingApps = current != nil
            if current != nil { model.ensureApps() }
        }
    }

    private func companionAction(_ action: String) -> String {
        switch model.link.companionState {
        case "ready": return action
        case "update": return "升级并" + action
        case "missing": return "安装并" + action
        default: return "检查并继续"
        }
    }

    private var companionSetupNote: String {
        switch model.link.companionState {
        case "ready": return ""
        case "update": return "将通过 USB 升级 VR LinkDesk 头显助手。\n\n"
        case "missing": return "将通过 USB 安装 VR LinkDesk 头显助手。\n\n"
        default: return "将先检查 VR LinkDesk 头显助手的状态。\n\n"
        }
    }

    private var folder: some View {
        ZStack {
            Image(deskName:"folder").resizable().foregroundStyle(.cyan.gradient).frame(width:136,height:100)
            ForEach(["APK","ZIP"],id:\.self) { ext in
                Text(ext).font(.system(size:18,weight:.bold)).foregroundStyle(blue)
                    .frame(width:61,height:74).background(.white.gradient,in:RoundedRectangle(cornerRadius:7))
                    .rotationEffect(.degrees(ext == "APK" ? -13 : 15)).offset(x:ext == "APK" ? -25 : 24,y:-31)
            }
            Image(deskName:"arrow.down", side:32).foregroundStyle(blue.gradient)
                .frame(width:135,height:65).background(LinearGradient(colors:[.cyan.opacity(0.85),.blue],startPoint:.topLeading,endPoint:.bottomTrailing),in:RoundedRectangle(cornerRadius:13)).offset(y:21)
        }.shadow(color:blue.opacity(0.18),radius:5,y:4).padding(.top,22).accessibilityHidden(true)
    }

    private func choose(directory:Bool) {
        let panel = NSOpenPanel()
        panel.canChooseDirectories = directory
        panel.canChooseFiles = !directory
        panel.prompt = directory ? "选择文件夹" : "选择文件"
        panel.allowsMultipleSelection = true
        if !directory { panel.allowedContentTypes = [.zip,UTType(filenameExtension:"apk") ?? .data] }
        if panel.runModal() == .OK { model.enqueue(panel.urls) }
    }

    private var dropArea: some View {
        let empty = model.jobs.isEmpty
        let picker = HStack(spacing:DeskControlStyle.actionGap) {
            DeskAction("选择文件",icon:"doc",prominent:true) { choose(directory:false) }
                .keyboardShortcut("o")
            DeskAction("选择文件夹",icon:"folder") { choose(directory:true) }
                .keyboardShortcut("o",modifiers:[.command,.shift])
        }
        return Group {
            if empty {
                VStack(spacing:10) {
                    folder
                    Text("将应用拖到这里").font(.system(size:29,weight:.bold)).padding(.top,10)
                    Text("支持 APK、ZIP 或解压后的整个文件夹").font(.system(size:18)).foregroundStyle(.secondary)
                    picker.padding(.vertical,10)
                    Text(model.original ? "仅安装可信原包，保留签名和数据包，不转换，可能无法运行" : "普通应用文件可直接安装").font(.system(size:16)).foregroundStyle(.secondary)
                }.frame(maxWidth:.infinity,maxHeight:.infinity)
            } else {
                HStack(spacing:14) {
                    Image(deskName:"folder", side:25).foregroundStyle(blue)
                    Text("拖入更多应用").font(.system(size:17,weight:.semibold))
                    Spacer()
                    picker
                }.padding(.horizontal,16).frame(height:60)
            }
        }.background(blue.opacity(hovering ? 0.16 : 0.06),in:RoundedRectangle(cornerRadius:14))
            .overlay(RoundedRectangle(cornerRadius:14).stroke(blue,style:StrokeStyle(lineWidth:1,dash:[7,4])).allowsHitTesting(false))
            .contentShape(Rectangle())
            .dropDestination(for:URL.self) { urls,_ in model.enqueue(urls) }
                isTargeted: { hovering = $0 }
    }

    private var summary: some View {
        let s = model.link
        let info = s.target == nil ? nil : model.info
        return HStack(spacing:22) {
            Group {
                if s.target != nil, !s.image.isEmpty, let url = Bundle.main.url(forResource:s.image,withExtension:nil,subdirectory:"images"),
                   let photo = NSImage(contentsOf:url) {
                    Image(nsImage:photo).resizable().scaledToFit()
                } else {
                    DefaultHeadsetMark()
                }
            }.frame(width:148,height:110)
            VStack(alignment:.leading,spacing:12) {
                DeskAction(s.target == nil || s.model.isEmpty ? "未知" : s.model,icon:"vision.pro") {
                    if page == .devices { model.perform(); direct.refresh(model.link, verifyPairing:model.currentPairingNeedsRepair) }
                    else { page = .devices }
                }
                .help(page == .devices ? "刷新连接状态" : "查看连接详情")
                HStack(spacing:8) {
                    HStack(spacing:6) {
                        let status = s.title
                        Circle().fill(deviceStatusColor(status)).frame(width:10,height:10)
                            .accessibilityHidden(true)
                        Text(status).foregroundStyle(deviceStatusColor(status)).fixedSize(horizontal:true,vertical:false)
                    }
                    Divider().frame(height:18)
                    HStack(spacing:5) {
                        if let info, info.battery >= 0 {
                            Image(deskName:info.charging ? "battery.100.bolt" : "battery.\(min(100, (info.battery + 12) / 25 * 25))").foregroundStyle(.green)
                            Text("\(info.battery)%").monospacedDigit()
                        } else {
                            Image(systemName:"battery.0percent").foregroundStyle(.secondary)
                            Text("未知")
                        }
                    }
                }
                .font(.system(size:16,weight:.medium))
                .lineLimit(1)
                .fixedSize(horizontal:true,vertical:false)
            }
            Spacer(minLength:0)
            Divider().frame(height:76)
            VStack(alignment:.leading,spacing:6) {
                HStack(spacing:8) {
                    Image(deskName:"storage.drive").accessibilityHidden(true)
                    Text("存储空间").fontWeight(.semibold)
                }
                if let info, info.total > 0 {
                    Text(String(format:"%.1f GB / %.1f GB",info.used,info.total)).monospacedDigit()
                    ProgressView(value:max(0,min(info.used / info.total,1))).padding(.top,4)
                } else {
                    Text("未知")
                    ProgressView(value:0.0).padding(.top,4).accessibilityHidden(true)
                }
            }.font(.system(size:16)).frame(width:194,alignment:.leading)
        }.frame(minHeight:118)
    }

    private var queue: some View {
        VStack(alignment:.leading,spacing:13) {
            HStack {
                Text("安装队列").font(.system(size:25,weight:.bold))
                Text("\(model.jobs.count)").padding(.horizontal,8).padding(.vertical,3).background(.quaternary,in:RoundedRectangle(cornerRadius:5))
            }.deskPagePadding()
            ScrollView {
                LazyVStack(spacing:14) {
                    ForEach(model.jobs) { job in
                        jobRow(job,active:job.waitingFor == nil && job.id == model.jobs.first?.id)
                        Divider()
                    }
                }
            }.deskScrollMargins()
        }.padding(.top,24)
    }

    private func jobRow(_ job:Job, active:Bool) -> some View {
        HStack(spacing:15) {
            Image(nsImage:NSWorkspace.shared.icon(forFile:job.url.path)).resizable().scaledToFit()
                .frame(width:active ? 102 : 80,height:active ? 102 : 80)
            VStack(alignment:.leading,spacing:8) {
                HStack {
                    Text((job.original ? "原包 · " : "") + job.url.lastPathComponent).font(.system(size:20,weight:.bold)).lineLimit(1).truncationMode(.middle)
                    Spacer()
                    if active {
                        Text(model.cancelling ? "正在取消…" : job.message).foregroundStyle(blue).lineLimit(2)
                        Text("\(job.percent)%").bold().foregroundStyle(blue).monospacedDigit()
                    } else {
                        Label("等待安装",deskImage:"clock").foregroundStyle(.secondary)
                    }
                }
                if active { ProgressView(value:Double(job.percent),total:100) }
                HStack {
                    Text(job.waitingFor == nil ? job.size : "请手动转换并保存到原 APK 旁，完成后自动安装")
                        .foregroundStyle(.secondary).lineLimit(2)
                    Spacer()
                    DeskAction("取消",icon:"xmark") { model.cancel(job) }.disabled(active && (model.cancelling || job.percent >= 78))
                }
            }.font(.system(size:16))
        }
    }

    @State private var removalTarget = ""
    private var deepCleaning: Bool { page == .cleanup && storageSection == .deep }
    private var appListPage: Page? {
        deepCleaning || (page == .applications && uninstalling) ? page : nil
    }
    private var visibleApps: [InstalledApp] {
        let search = deepCleaning ? cacheSearch : appSearch
        let largestFirst = deepCleaning ? largestCacheFirst : largestAppsFirst
        return model.apps.filter {
            search.isEmpty || $0.title.localizedCaseInsensitiveContains(search)
                || $0.package.localizedCaseInsensitiveContains(search)
        }.sorted {
            let first = deepCleaning ? ($0.cacheSize ?? -1) : $0.displaySize
            let second = deepCleaning ? ($1.cacheSize ?? -1) : $1.displaySize
            if first < 0 || second < 0 { return first >= 0 && second < 0 }
            return largestFirst ? first > second : first < second
        }
    }

    private var applications: some View {
        VStack(spacing:12) {
            HStack(spacing:DeskControlStyle.actionGap) {
                TextField("搜索应用名称或包名",text:deepCleaning ? $cacheSearch : $appSearch).textFieldStyle(.plain).deskField()
                if deepCleaning {
                    DeskAction(largestCacheFirst ? "缓存从大到小" : "缓存从小到大",icon:"arrow.up.arrow.down") { largestCacheFirst.toggle() }
                        .help("切换应用缓存排序方向")
                } else {
                    DeskAction(largestAppsFirst ? "占用从大到小" : "占用从小到大",icon:"arrow.up.arrow.down") { largestAppsFirst.toggle() }
                        .help("切换应用占用排序方向")
                }
                Button { model.loadApps(recheckCache:deepCleaning) } label:{ Image(deskName:"arrow.clockwise") }
                    .buttonStyle(DeskControlStyle(round:true)).help(deepCleaning ? "刷新复测" : "刷新")
                    .accessibilityLabel(deepCleaning ? "刷新复测" : "刷新")
                    .disabled(model.loadingApps || model.working || model.link.target == nil)
            }.deskPagePadding()
            if deepCleaning {
                Text("在头显中只点「清除缓存」，不要点「清除数据」。缓存可能包含离线内容。完成后可刷新复测，缓存差额仅供参考。")
                    .font(.callout).foregroundStyle(.secondary)
                    .frame(maxWidth:.infinity,alignment:.leading).deskPagePadding()
            }
            if model.apps.isEmpty && !model.loadingApps {
                ContentUnavailableView("未读取到第三方应用",systemImage:"square.grid.2x2").frame(maxWidth:.infinity,maxHeight:.infinity)
            } else {
                ScrollView {
                    LazyVStack(spacing:0) {
                        ForEach(visibleApps,id:\.package) { app in
                            applicationRow(app)
                            Divider()
                        }
                    }
                }.deskScrollMargins()
                .deskListLoading(model.loadingApps && model.apps.isEmpty)
            }
        }.padding(.top,16)
        .alert("卸载应用？",isPresented:Binding(get:{removal != nil},set:{if !$0 { removal = nil }}),presenting:removal) { package in
            Button("取消",role:.cancel) {}
            Button("卸载",role:.destructive) { model.uninstall(package,target:removalTarget) }
        } message: { package in Text("将从头显卸载 \(package)，应用数据也可能被删除。") }
    }

    private func applicationRow(_ app:InstalledApp) -> some View {
        HStack(spacing:12) {
            Group {
                if !app.icon.isEmpty, let data = Data(base64Encoded:app.icon), let image = NSImage(data:data) {
                    Image(nsImage:image).resizable().scaledToFit()
                } else {
                    Image(deskName:"app.dashed", side:32).foregroundStyle(.secondary)
                }
            }.frame(width:44,height:44).accessibilityHidden(true)
            VStack(alignment:.leading,spacing:4) {
                Text(app.title).font(.system(size:17,weight:.semibold)).lineLimit(1)
                Text(app.package).font(.system(size:13)).foregroundStyle(.secondary).lineLimit(1).truncationMode(.middle)
                if deepCleaning, let issue = app.cacheIssue {
                    Text(issue).font(.caption).foregroundStyle(.secondary).fixedSize(horizontal:false,vertical:true)
                }
            }.textSelection(.enabled).frame(maxWidth:.infinity,alignment:.leading)
            if deepCleaning {
                cacheActions(app)
            } else {
                VStack(alignment:.trailing,spacing:3) {
                    Text(app.sizeLabel).font(.callout.monospacedDigit())
                        .padding(.horizontal,9).padding(.vertical,4)
                        .background(.secondary.opacity(0.12),in:Capsule())
                    if app.displaySize >= 0 {
                        Text(app.hasSystemUsage ? "系统统计" : "APK 与 OBB").font(.caption).foregroundStyle(.secondary)
                    }
                }.fixedSize()
                    .help(app.hasSystemUsage ? "Android 系统统计的应用本体与数据（含缓存）。" : "统计 APK（含拆分包）和 OBB，不含存档和缓存。")
                HStack(spacing:DeskControlStyle.actionGap) {
                    DeskAction("诊断",icon:"stethoscope") { model.diagnose(app.package) }
                        .help("检查启动入口和最近一次退出原因，不启动应用")
                        .disabled(model.working || model.loadingApps || !model.busy.isEmpty)
                    DeskAction("卸载",icon:"trash",role:.destructive) {
                        removalTarget = model.link.target ?? ""
                        removal = app.package
                    }.disabled(model.working || model.loadingApps || !model.busy.isEmpty)
                }
            }
        }.padding(.vertical,10)
    }

    private func cacheActions(_ app:InstalledApp) -> some View {
        let size = app.cacheSize ?? -1
        return HStack(spacing:12) {
            VStack(alignment:.trailing,spacing:3) {
                Text(size < 0 ? "缓存未知" : "缓存 \(ByteCountFormatter.string(fromByteCount:size,countStyle:.file))")
                    .font(.callout.monospacedDigit())
                if let change = model.cacheChange(for:app.package) {
                    let amount = ByteCountFormatter.string(fromByteCount:abs(change),countStyle:.file)
                    Text(change == 0 ? "复测无变化" : change < 0 ? "复测减少 \(amount)" : "复测增加 \(amount)")
                        .font(.caption).foregroundStyle(.secondary)
                }
            }.fixedSize()
            DeskAction("打开清理页",icon:"trash") { model.openCacheSettings(app) }
                .disabled(app.cacheIssue != nil || model.working || model.loadingApps || !model.busy.isEmpty)
        }
    }

    private var records: some View { TaskRecordsView(history:model.history,resultFilter:logResult,locate:{ step in
        model.navigate(.devices,step:step,assistant:step == nil)
    },retry:{ step in
        model.navigate(.devices,step:step,assistant:step == nil)
        guard !direct.flowInput(model).controlsBlocked else { return }
        model.perform()
        direct.refresh(model.link,verifyPairing:true)
    }) }
}

enum TaskRecordsLayout {
    static let categories = ["全部", "连接与配对", "头显日志", "应用管理", "文件管理", "空间管理", "截图、录屏与投屏", "更新与设置", "其他"]
    static let sidebarWidth: CGFloat = 226
    static let dividerWidth: CGFloat = 1
    static let horizontalInsets: CGFloat = 40
    static let minimumWindowWidth: CGFloat = 1000

    static func requiredCategoryWidth(font: NSFont = .systemFont(ofSize: 13)) -> CGFloat {
        let buttons = categories.reduce(CGFloat(0)) { total, category in
            let text = (category as NSString).size(withAttributes: [.font: font]).width
            return total + ceil(text) + 14
        }
        return buttons + CGFloat(max(categories.count - 1, 0)) * DeskControlStyle.actionGap + horizontalInsets
    }

    static var availableCategoryWidth: CGFloat {
        minimumWindowWidth - sidebarWidth - dividerWidth
    }
}

private struct LogDetailsStyle: DisclosureGroupStyle {
    func makeBody(configuration: Configuration) -> some View {
        VStack(alignment: .leading, spacing: 6) {
            Button {
                configuration.isExpanded.toggle()
            } label: {
                HStack(spacing: 6) {
                    Image(systemName: configuration.isExpanded ? "chevron.down" : "chevron.right")
                        .frame(width: 14).accessibilityHidden(true)
                    if configuration.isExpanded { Text("收起详情") } else { configuration.label }
                }
                .foregroundStyle(Color.accentColor)
                .frame(maxWidth: .infinity, minHeight: 32, alignment: .leading)
                .contentShape(Rectangle())
            }.buttonStyle(.plain)
            if configuration.isExpanded { configuration.content }
        }
    }
}

struct TaskRecordsView: View {
    let history: [Record]
    var resultFilter = "全部结果"
    var locate: ((DeviceFlowStepID?) -> Void)?
    var retry: ((DeviceFlowStepID?) -> Void)?
    @State private var recordCategory = "全部"
    @State private var topic = "全部"
    private static let topics = ["全部","USB","配对","无线调试","Wi-Fi","自动重连","助手"]
    private func eventDetails(_ record:Record) -> some View {
        let step = ["USB":DeviceFlowStepID.usb,"配对":.pair,"无线调试":.wireless,"Wi-Fi":.connect,"自动重连":.auto][record.connectionTopic ?? ""]
        let events = (record.events ?? []).filter(\.safe).sorted(by:TaskRecordEvent.precedes)
        return DisclosureGroup("查看详情") {
            VStack(alignment:.leading,spacing:6) {
                ForEach(events,id:\.id) { event in
                    Text("\(event.stage) · \(event.message)").fixedSize(horizontal:false,vertical:true)
                    if event.state == "failed" { Text("代码：\(event.code)").foregroundStyle(.secondary) }
                    if !event.action.isEmpty { Text("建议：\(event.action)").foregroundStyle(.secondary) }
                }
                HStack {
                    if record.connectionTopic != nil {
                        Button("定位步骤") { locate?(step) }
                        if record.logOutcome == "failed" {
                            Button("重新检测") { retry?(step) }.help("重新核验当前设备，到对应步骤确认后重试。")
                        }
                    }
                    Button("复制诊断信息") {
                        NSPasteboard.general.clearContents()
                        NSPasteboard.general.setString(TaskRecordEvent.diagnosticText(events),forType:.string)
                    }
                }.buttonStyle(.link)
            }.frame(maxWidth:.infinity,alignment:.leading)
        }.disclosureGroupStyle(LogDetailsStyle()).font(.system(size:13))
    }

    var body: some View {
        let categories = TaskRecordsLayout.categories
        let selected = history.filter {
            (recordCategory == "全部" || $0.recordCategory == recordCategory) &&
            (recordCategory != "连接与配对" || topic == "全部" || $0.connectionTopic == topic) &&
            (resultFilter == "全部结果" || $0.logOutcome == ["进行中":"running","已取消":"cancelled","成功":"succeeded","失败":"failed"][resultFilter])
        }
        return VStack(alignment:.leading,spacing:12) {
            ScrollView(.horizontal,showsIndicators:true) {
                HStack(spacing:DeskControlStyle.actionGap) {
                    ForEach(categories,id:\.self) { category in
                        Button(category) { recordCategory = category }
                            .buttonStyle(.plain).font(.system(size:13)).padding(.horizontal,7).frame(height:DeskControlStyle.height)
                            .background(recordCategory == category ? Color.accentColor.opacity(0.14) : Color.secondary.opacity(0.08),
                                        in:Capsule())
                            .foregroundStyle(recordCategory == category ? Color.accentColor : Color.primary)
                            .accessibilityAddTraits(recordCategory == category ? .isSelected : [])
                    }
                }
            }.contentMargins(.horizontal,20,for:.scrollContent).padding(.top,12)
            if recordCategory == "连接与配对" {
                Picker("连接分类",selection:$topic) {
                    ForEach(Self.topics,id:\.self) { Text($0).tag($0) }
                }.pickerStyle(.segmented).labelsHidden().deskPagePadding()
            }
            if selected.isEmpty {
                VStack(spacing:20) {
                    Image(deskName:"clock",side:40).foregroundStyle(.tertiary)
                    Text(history.isEmpty ? "暂无操作日志" : "没有符合筛选条件的操作日志")
                        .font(.system(size:15,weight:.semibold)).foregroundStyle(.secondary)
                }
                    .frame(maxWidth:.infinity,maxHeight:.infinity)
            } else {
                ScrollView {
                    LazyVStack(alignment:.leading,spacing:10) {
                        ForEach(selected) { record in
                            let events = record.events ?? []
                            let last = events.last
                            let success = record.logOutcome == "succeeded"
                            let running = last != nil && last?.terminal == false
                            let app = record.recordCategory == "应用管理" && record.application?.valid == true ? record.application : nil
                            HStack(alignment:.top,spacing:12) {
                                if let app, !app.icon.isEmpty, let data = Data(base64Encoded:app.icon), let image = NSImage(data:data) {
                                    Image(nsImage:image).resizable().scaledToFit().frame(width:40,height:40)
                                        .accessibilityLabel(app.name.isEmpty ? app.package : app.name)
                                }
                                Image(deskName:running || record.logOutcome == "recorded" ? "clock" : success ? "checkmark.circle" : "exclamationmark.circle",side:18)
                                    .foregroundStyle(running ? Color.accentColor : success ? Color.green : ["cancelled","recorded"].contains(record.logOutcome) ? Color.secondary : Color.red).font(.title3)
                                VStack(alignment:.leading,spacing:5) {
                                    Text(app.map { $0.name.isEmpty ? $0.package : $0.name } ?? record.name).font(.headline).lineLimit(2)
                                    if let app {
                                        if !app.name.isEmpty && app.name != app.package { Text(app.package).font(.caption).foregroundStyle(.secondary).textSelection(.enabled) }
                                        if record.name != app.package { Text(record.name).font(.callout).foregroundStyle(.secondary) }
                                    }
                                    HStack {
                                        Text(record.recordCategory)
                                        Text(["succeeded":"成功","failed":"失败","cancelled":"已取消","running":"进行中"][record.logOutcome] ?? "")
                                        Text(record.date.formatted(date:.abbreviated,time:.shortened))
                                        if record.recordCategory == "头显日志" {
                                            if record.logOutcome == "recorded" { Text("过程记录") }
                                        } else if let first = events.first, let last {
                                            TimelineView(.periodic(from:.now,by:1)) { context in
                                                let seconds = running ? max(0,Int(context.date.timeIntervalSince1970 - first.startedAt)) : last.elapsedMs / 1000
                                                Text("\(running ? "进行中" : "耗时") \(seconds) 秒")
                                            }
                                        }
                                    }.font(.caption).foregroundStyle(.secondary)
                                    if let failure = record.failureSummary {
                                        Text(failure).font(.callout).foregroundStyle(.red).fixedSize(horizontal:false,vertical:true)
                                    }
                                    if events.isEmpty {
                                        Text(record.result).foregroundStyle(.secondary).fixedSize(horizontal:false,vertical:true)
                                    } else {
                                        eventDetails(record)
                                    }
                                }.frame(maxWidth:.infinity,alignment:.leading)
                            }.padding(14).background(.background,in:RoundedRectangle(cornerRadius:12))
                                .overlay(RoundedRectangle(cornerRadius:12).stroke(Color.secondary.opacity(0.14)))
                        }
                    }.frame(maxWidth:760,alignment:.leading).frame(maxWidth:.infinity).padding(.vertical,4)
                }.deskScrollMargins()
            }
        }
    }

}

private final class LinkDeskAppDelegate: NSObject, NSApplicationDelegate, NSWindowDelegate, NSMenuDelegate {
    private var menuIcons: [NSMenuItem:(title:String, image:NSImage)] = [:]

    private func updateActionTitle(_ item:NSMenuItem, highlighted:Bool) {
        guard let (title, source) = menuIcons[item] else { return }
        let image = NSImage(size:NSSize(width:16,height:16),flipped:false) { rect in
            source.draw(in:rect)
            (highlighted ? NSColor.white : NSColor.labelColor).setFill()
            rect.fill(using:.sourceAtop)
            return true
        }
        let attachment = NSTextAttachment()
        attachment.image = image
        attachment.bounds = NSRect(x:0,y:-3,width:16,height:16)
        let label = NSMutableAttributedString(attachment:attachment)
        label.append(NSAttributedString(string:"  " + title))
        item.attributedTitle = label
    }

    func menu(_ menu:NSMenu, willHighlight item:NSMenuItem?) {
        for entry in menuIcons.keys {
            updateActionTitle(entry,highlighted:entry === item)
        }
    }

    private var menuFlow:DeviceFlowState { DeviceFlowModel.state(direct.flowInput(model)) }
    private var menuRequests = [DeviceFlowStepID:DeviceFlowRequest]()
    func menuWillOpen(_ menu:NSMenu) {
        let flow = menuFlow
        menuRequests.removeAll()
        for entry in menu.items {
            if entry.action == #selector(refreshDevices) {
                entry.isEnabled = !model.working && model.connectionOperation.isEmpty && direct.pending == nil
            }
            guard entry.action == #selector(toggleConnection) || entry.action == #selector(toggleReconnect) else { continue }
            let id:DeviceFlowStepID = entry.action == #selector(toggleConnection) ? .connect : .auto
            let step = flow.step(id)
            guard let title = step.buttonTitle, let action = step.action else { entry.isEnabled = false; continue }
            menuRequests[id] = flow.request(for:action)
            entry.isEnabled = menuRequests[id] != nil
            entry.title = title
            entry.setAccessibilityLabel(title)
            if let icon = menuIcons[entry]?.image {
                menuIcons[entry] = (title,icon)
                updateActionTitle(entry,highlighted:false)
            }
        }
    }

    @objc private func openDevices() { showMainWindow(); model.navigate(.devices,step:.usb) }
    @objc private func openRecords() { showMainWindow(); model.navigate(.history) }
    @objc private func openSettings() { showMainWindow(); model.navigate(.settings) }
    @objc private func refreshDevices() {
        guard !model.working, model.connectionOperation.isEmpty, direct.pending == nil else { return }
        model.perform(menu:true)
        direct.refresh(model.link, verifyPairing:model.currentPairingNeedsRepair)
    }
    @objc private func toggleConnection() { runShortcut(.connect) }
    @objc private func toggleReconnect() { runShortcut(.auto) }
    private func runShortcut(_ id:DeviceFlowStepID) {
        guard let request = menuRequests[id], menuFlow.accepts(request) else {
            openDevices()
            model.toast("设备状态已变化，请重新操作。",info:true)
            return
        }
        if request.action == .disconnect {
            showMainWindow()
            model.disconnectFromMenu = true
            model.disconnectRequest = request
        } else {
            model.perform(request.action.rawValue,token:request.token,menu:true)
        }
    }

    func menuDidClose(_ menu:NSMenu) {
        for entry in menuIcons.keys { updateActionTitle(entry,highlighted:false) }
    }

    private var statusItem: NSStatusItem?
    private var connectionObserver: AnyCancellable?
    private lazy var model = Model()
    private var mainWindow: NSWindow?
    private lazy var direct = DirectSession()
    private var backgroundPoll: Timer?
    private var taskEventPoll: Timer?
    private var lifecycle: LinkDeskInstanceLifecycle?
    private var isPrimary = false
    private var takeoverRequester: pid_t?
    private var startupPanel: NSPanel?
    private var startupNotice: String?

    func applicationDidFinishLaunching(_ notification:Notification) {
        let event = NSAppleEventManager.shared().currentAppleEvent
        let login = event?.eventID == kAEOpenApplication &&
            event?.paramDescriptor(forKeyword:keyAEPropData)?.enumCodeValue == keyAELaunchedAsLogInItem
        do {
            lifecycle = try LinkDeskInstanceLifecycle(
                ready: { [weak self] in self?.startPrimary(login: login) },
                focus: { [weak self] in self?.showMainWindow() },
                requestQuit: { [weak self] in self?.requestTakeover(from: $0) },
                notice: { [weak self] in self?.showStartupNotice($0, error: $1) },
                exit: { NSApp.terminate(nil) }
            )
            lifecycle?.start()
        } catch {
            showStartupNotice("无法核验应用签名或单实例状态，请确认已打开的版本后重试。", error: true)
        }
    }

    private func startPrimary(login: Bool) {
        isPrimary = true
        model.directSession = direct
        let item = NSStatusBar.system.statusItem(withLength:28)
        statusItem = item
        let menu = NSMenu()
        let header = NSMenuItem()
        let summary = NSHostingView(rootView:MenuDeviceSummary(model:model).frame(width:280,height:100))
        summary.frame = NSRect(x:0,y:0,width:280,height:100)
        header.view = summary
        menu.addItem(header)
        menu.addItem(.separator())
        let status = NSMenuItem()
        let view = NSHostingView(rootView:ConnectionRows(model:model,direct:direct,inMenu:true) { [weak self,weak menu] step in
            menu?.cancelTracking()
            self?.showMainWindow()
            self?.model.navigate(.devices,step:step,assistant:step == nil)
        }.frame(width:280,height:112))
        view.frame = NSRect(x:0,y:0,width:280,height:112)
        status.view = view
        menu.addItem(status)
        menu.addItem(.separator())
        menu.delegate = self
        func addAction(_ title:String, icon:String, action:Selector, target:AnyObject) {
            let entry = menu.addItem(withTitle:title,action:action,keyEquivalent:"")
            entry.target = target
            guard let image = DeskArtwork.images[icon] else { return }
            self.menuIcons[entry] = (title, image)
            self.updateActionTitle(entry,highlighted:false)
            entry.setAccessibilityLabel(title)
        }
        menu.autoenablesItems = false
        addAction("打开我的设备",icon:"eye",action:#selector(openDevices),target:self)
        addAction("刷新",icon:"arrow.clockwise",action:#selector(refreshDevices),target:self)
        addAction("连接",icon:"wifi",action:#selector(toggleConnection),target:self)
        addAction("开启自动重连",icon:"arrow.clockwise",action:#selector(toggleReconnect),target:self)
        addAction("查看操作日志",icon:"clock",action:#selector(openRecords),target:self)
        menu.addItem(.separator())
        addAction("设置",icon:"gearshape",action:#selector(openSettings),target:self)
        addAction("退出 VR LinkDesk",icon:"power",action:#selector(NSApplication.terminate(_:)),target:NSApp)
        let inset = NSMenuItem()
        inset.isEnabled = false
        inset.view = NSView(frame:NSRect(x:0,y:0,width:280,height:5))
        menu.addItem(inset)
        item.menu = menu
        connectionObserver = bindMenuLogo(item, links:model.$link.eraseToAnyPublisher())
        taskEventPoll = Timer.scheduledTimer(withTimeInterval:1,repeats:true) { [weak self] _ in
            self?.model.consumeTaskEvents()
            self?.model.pollHeadsetLogs()
        }
        if login {
            model.startAudioInput()
            model.perform(quiet:true)
            direct.refresh()
            backgroundPoll = Timer.scheduledTimer(withTimeInterval:6,repeats:true) { [weak self] _ in
                guard let self, !self.model.installingUpdate, self.model.installedUpdateVersion == nil else { return }
                self.model.perform(quiet:true)
                self.direct.refresh(self.model.link, verifyPairing:self.model.currentPairingNeedsRepair)
            }
        } else {
            showMainWindow()
        }
    }

    private var canQuit: Bool {
        !CaptureSection.blocksExit && !["safe", "clean", "restore", "purge"].contains(model.cleaning) &&
            (!model.installingUpdate || model.installedUpdateVersion != nil) && !model.converterUpdateBusy &&
            !model.fileBusy && !model.removing && model.jobs.isEmpty && direct.pending == nil &&
            model.busy.isEmpty && model.pendingAction == nil
    }

    private func requestTakeover(from pid: pid_t) {
        if canQuit {
            NSApp.terminate(nil)
        } else if takeoverRequester != pid {
            takeoverRequester = pid
            showMainWindow()
            model.toast("新版正在等待。请先完成录制、传输或其他正在进行的任务。", info: true)
        }
    }

    private func showStartupNotice(_ message: String?, error: Bool) {
        guard startupNotice != message else { return }
        startupNotice = message
        startupPanel?.orderOut(nil)
        startupPanel = nil
        guard let message, let screen = NSScreen.main else { return }
        let panel = NSPanel(contentRect: NSRect(x: 0, y: 0, width: 350, height: 110),
                            styleMask: [.borderless, .nonactivatingPanel], backing: .buffered, defer: false)
        if error { model.toast(message, error: true) }
        panel.contentViewController = NSHostingController(rootView:
            LinkDeskToast(model: model, additionalPending: error ? nil : message)
                .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topTrailing))
        panel.backgroundColor = .clear
        panel.isOpaque = false
        panel.hasShadow = false
        panel.ignoresMouseEvents = true
        panel.level = .floating
        panel.setFrameTopLeftPoint(NSPoint(x: screen.visibleFrame.maxX - panel.frame.width,
                                           y: screen.visibleFrame.maxY))
        startupPanel = panel
        panel.orderFrontRegardless()
    }

    func hideMainWindow() { mainWindow?.orderOut(nil) }

    func windowShouldClose(_ sender:NSWindow) -> Bool {
        hideMainWindow()
        return false
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender:NSApplication) -> Bool { false }

    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        guard isPrimary, !canQuit else { return .terminateNow }
        showMainWindow()
        model.toast("有任务正在进行，请完成后再退出。", error: true)
        return .terminateCancel
    }

    func applicationWillTerminate(_ notification: Notification) {
        if isPrimary { CaptureSection.closeLivePreview() }
    }

    func applicationShouldHandleReopen(_ sender:NSApplication, hasVisibleWindows flag:Bool) -> Bool {
        showMainWindow()
        return false
    }

    @objc func showMainWindow() {
        guard isPrimary else { startupPanel?.orderFrontRegardless(); return }
        NSApp.setActivationPolicy(.regular)
        if mainWindow == nil {
            backgroundPoll?.invalidate()
            backgroundPoll = nil
            let window = NSWindow(
                contentRect:NSRect(x:0,y:0,width:1046,height:790),
                styleMask:[.titled,.closable,.miniaturizable,.resizable,.fullSizeContentView],
                backing:.buffered,
                defer:false
            )
            window.title = "VR LinkDesk"
            window.titleVisibility = .hidden
            window.titlebarAppearsTransparent = true
            window.contentMinSize = NSSize(width:TaskRecordsLayout.minimumWindowWidth,height:620)
            window.contentViewController = NSHostingController(rootView:Dashboard(model:model,direct:direct,hideMainWindow:{ [weak self] in
                self?.hideMainWindow()
            }))
            window.isReleasedWhenClosed = false
            window.delegate = self
            window.setFrameAutosaveName("VR LinkDesk")
            if !window.setFrameUsingName("VR LinkDesk") { window.center() }
            let minimumFrame = window.frameRect(forContentRect:NSRect(origin:.zero, size:window.contentMinSize))
            if window.frame.width < minimumFrame.width || window.frame.height < minimumFrame.height {
                var frame = window.frame
                frame.size.width = max(frame.width,minimumFrame.width)
                frame.size.height = max(frame.height,minimumFrame.height)
                if let visible = (window.screen ?? NSScreen.main)?.visibleFrame {
                    frame.origin.x = min(max(frame.origin.x,visible.minX),visible.maxX - frame.width)
                    frame.origin.y = min(max(frame.origin.y,visible.minY),visible.maxY - frame.height)
                }
                window.setFrame(frame,display:false)
            }
            mainWindow = window
        }
        if mainWindow?.isMiniaturized == true { mainWindow?.deminiaturize(nil) }
        mainWindow?.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps:true)
    }
}

func bindMenuLogo(_ item:NSStatusItem, links:AnyPublisher<Link,Never>) -> AnyCancellable {
    // Use the emitted value: @Published sends before model.link changes.
    links.map { $0.usbConnected || $0.wifiConnected }.removeDuplicates()
        .receive(on:DispatchQueue.main)
        .sink { [weak item] connected in
            item?.button?.image = menuLogo(connected:connected)
            item?.button?.setAccessibilityLabel(connected ? "VR LinkDesk，头显已连接" : "VR LinkDesk，头显未连接")
        }
}

private func menuLogo(connected:Bool) -> NSImage {
    NSImage(size:NSSize(width:22,height:18),flipped:true) { _ in
        let visor = NSBezierPath()
        visor.move(to:NSPoint(x:0.5,y:9))
        visor.curve(to:NSPoint(x:11,y:2.5),controlPoint1:NSPoint(x:0.5,y:3.5),controlPoint2:NSPoint(x:4,y:2.5))
        visor.curve(to:NSPoint(x:21.5,y:9),controlPoint1:NSPoint(x:18,y:2.5),controlPoint2:NSPoint(x:21.5,y:3.5))
        visor.curve(to:NSPoint(x:14,y:14),controlPoint1:NSPoint(x:21.5,y:15),controlPoint2:NSPoint(x:18,y:17))
        visor.curve(to:NSPoint(x:8,y:14),controlPoint1:NSPoint(x:12,y:12),controlPoint2:NSPoint(x:10,y:12))
        visor.curve(to:NSPoint(x:0.5,y:9),controlPoint1:NSPoint(x:4,y:17),controlPoint2:NSPoint(x:0.5,y:15))
        visor.close()
        (connected ? NSColor.systemGreen : NSColor.systemRed).setFill()
        visor.fill()
        return true
    }
}

@main struct Assistant: App {
    @NSApplicationDelegateAdaptor(LinkDeskAppDelegate.self) private var appDelegate

    init() {
        // AppKit reads milliseconds. Registration stays local to this process.
        UserDefaults.standard.register(defaults: ["NSInitialToolTipDelay": 200])
    }

    var body: some Scene {
        Settings { EmptyView() }
    }
}
