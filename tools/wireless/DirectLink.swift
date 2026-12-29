import AppKit
import Darwin
import SwiftUI

private struct DirectRequest: Encodable {
    let op: String
    var pairingGeneration: String? = nil
    var token: String? = nil
    var usbToken: String? = nil
    var wirelessToken: String? = nil
    var verifyPairing: Bool? = nil
    var wifiVerificationPending: Bool? = nil
    var replaceExisting: Bool? = nil
}

private struct DirectReply<Value: Decodable>: Decodable {
    let ok: Bool
    let error: String?
    let errorCode: String?
    let data: Value?
}

private struct DirectLinkError: LocalizedError {
    let errorDescription: String?
    let code: String?
    init(_ message: String, code: String? = nil) {
        errorDescription = message
        self.code = code
    }
}

private final class DirectLinkProcess {
    private let process: Process
    private let input: FileHandle
    private let output: FileHandle
    private let termination: NSObjectProtocol
    private var unread = Data()

    init() throws {
        let stdin = Pipe()
        let stdout = Pipe()
        let process = try Model.process([],script:"direct_session.py",pipe:stdout)
        process.standardInput = stdin
        process.standardError = FileHandle.nullDevice
        let writer = stdin.fileHandleForWriting
        guard fcntl(writer.fileDescriptor,F_SETNOSIGPIPE,1) != -1 else {
            throw DirectLinkError("无法创建头显助手的通信通道。")
        }
        try process.run()
        self.process = process
        input = writer
        output = stdout.fileHandleForReading
        termination = NotificationCenter.default.addObserver(
            forName:NSApplication.willTerminateNotification,object:nil,queue:nil
        ) { _ in
            try? writer.close()
        }
    }

    deinit {
        NotificationCenter.default.removeObserver(termination)
        try? input.close()
        try? output.close()
    }

    var running: Bool { process.isRunning }

    func request<Value: Decodable>(_ request: DirectRequest, as: Value.Type) throws -> Value {
        var bytes = try JSONEncoder().encode(request)
        bytes.append(0x0a)
        try input.write(contentsOf:bytes)
        while true {
            if let end = unread.firstIndex(of:0x0a) {
                let line = Data(unread[..<end])
                unread.removeSubrange(...end)
                let reply = try JSONDecoder().decode(DirectReply<Value>.self,from:line)
                if reply.ok, let value = reply.data { return value }
                throw DirectLinkError(reply.error ?? "头显助手未返回操作结果。", code: reply.errorCode)
            }
            let chunk = output.availableData
            guard !chunk.isEmpty, unread.count + chunk.count <= 64 * 1024 * 1024 else {
                throw CocoaError(.fileReadCorruptFile)
            }
            unread.append(chunk)
        }
    }
}

final class DirectSession: ObservableObject {
    struct Status: Decodable {
        let awakeRevision: String?
        let paired: Bool
        var online: Bool
        let host: String
        let awaitingConfirmation: Bool?
        var usbPairingVerified: Bool?
        let pairingHint: String?
        let headsetToken: String?
        var pairedDeviceLabel: String? = nil
        var companionVersion: String? = nil
        let headsetAddress: String?
        var wirelessAutomatic: Bool?, wirelessEnabled: Bool?, wirelessReady: Bool? = nil, wirelessSupported: Bool?
        var pairingGeneration: String?
        var usbDebuggingEnabled: Bool?
        var hasPairing: Bool { paired || awaitingConfirmation == true }
        var verifiedHeadsetToken: String? {
            guard paired, (online || usbPairingVerified == true), let headsetToken, !headsetToken.isEmpty else { return nil }
            return headsetToken
        }
    }

    @Published private(set) var status: Status?
    private(set) var lastContact: Date?
    private(set) var lastChecked: Date?
    private(set) var revision = 0
    @Published private(set) var pending: String?
    @Published private(set) var pendingOperation: String?
    @Published private(set) var pairingAwaitingStatus = false
    @Published private(set) var replacePairingToken: String?
    private let queue = DispatchQueue(label:"com.picoforge.wireless.direct",qos:.userInitiated)
    private var worker: DirectLinkProcess?
    private var checking = false
    private var afterPairing: ((Status?) -> Void)?
    private var pairEnableAuto = false
    private var replacePairingEnableAuto = false

    @MainActor func beginUpdateHandoff() async throws -> Bool {
        try await withCheckedThrowingContinuation { continuation in
            request(DirectRequest(op:"begin-update-handoff"),Bool.self) { continuation.resume(with:$0) }
        }
    }

    @MainActor func endUpdateHandoff() async throws {
        let _:Bool = try await withCheckedThrowingContinuation { continuation in
            request(DirectRequest(op:"end-update-handoff"),Bool.self) { continuation.resume(with:$0) }
        }
    }

    private func request<Value: Decodable>(_ request: DirectRequest, _ type: Value.Type, completion: @escaping (Result<Value,Error>) -> Void) {
        queue.async {
            let result = Result {
                do {
                    if self.worker?.running != true { self.worker = try DirectLinkProcess() }
                    guard let worker = self.worker else { throw DirectLinkError("无法启动头显助手。") }
                    return try worker.request(request,as:Value.self)
                } catch let error as DirectLinkError {
                    throw error
                } catch {
                    self.worker = nil
                    throw DirectLinkError("头显助手通信中断，请重试。")
                }
            }
            DispatchQueue.main.async { completion(result) }
        }
    }

    func isOtherHeadset(_ model: Model) -> Bool {
        guard let current = model.link.target ?? (model.link.usb ? model.link.autoToken : nil),
              let paired = status?.headsetToken, !paired.isEmpty else { return false }
        return current != paired
    }

    static func labels(_ state:Status?, other:Bool, repair:Bool = false, linkVerified:Bool = false, usbConnected:Bool = true,
                       companionConnected:Bool = false) -> (pair:String, assistant:String) {
        let pair: String
        if let state {
            if other { pair = "未配对" }
            else if state.awaitingConfirmation == true { pair = "等待确认" }
            else if repair { pair = "需要配对" }
            else if state.paired && !state.online && !(usbConnected && state.usbPairingVerified == true) && !linkVerified { pair = "待核验" }
            else { pair = state.paired ? "已配对" : "未配对" }
        } else { pair = "检测中" }
        return (pair, companionConnected ? "已连接" : "未连接")
    }

    private func labels(_ model: Model) -> (pair:String, assistant:String) {
        let current = model.link.target ?? ""
        let paired = status?.headsetToken ?? ""
        let other = isOtherHeadset(model)
        if model.link.wifiPairingRevoked == true && status?.awaitingConfirmation != true {
            return ("未配对", "未连接")
        }
        return Self.labels(status, other:other, repair:model.currentPairingNeedsRepair,
                    linkVerified:model.link.pairingVerified == true && !current.isEmpty && current == paired,
                    usbConnected:model.link.usbConnected, companionConnected:model.link.companionConnected(status))
    }

    func pairingText(_ model: Model) -> String { labels(model).pair }
    func connectionText(_ model: Model) -> String { labels(model).assistant }

    func refresh(_ link: Link? = nil, retry: Bool = true, verifyPairing: Bool = false) {
        guard !checking, pending == nil else { return }
        checking = true
        let expected = revision
        request(DirectRequest(op:"status", usbToken:link.map { $0.usb ? ($0.autoToken ?? "") : "" }, wirelessToken:link.map { $0.wifiConnected ? ($0.target ?? "") : "" }, verifyPairing:verifyPairing || afterPairing != nil, wifiVerificationPending:link?.wifiVerificationPending),Status.self) { result in
            self.checking = false
            guard self.revision == expected else { return }
            switch result {
            case .success(let status):
                if self.status?.headsetToken != status.headsetToken || self.status?.pairingGeneration != status.pairingGeneration {
                    self.lastContact = nil
                }
                self.lastChecked = Date()
                if status.online { self.lastContact = self.lastChecked }
                self.status = status
                self.pairingAwaitingStatus = false
                if status.awaitingConfirmation != true {
                    let complete = self.afterPairing
                    self.afterPairing = nil
                    complete?(status)
                }
            case .failure:
                if retry { self.refresh(link, retry:false, verifyPairing:verifyPairing) }
                else {
                    self.status?.usbPairingVerified = false
                    let pairingPending = self.pairingAwaitingStatus || self.afterPairing != nil
                    if pairingPending { self.status = nil }
                    else if Date().timeIntervalSince(self.lastContact ?? .distantPast) >= 15 {
                        self.status?.online = false
                    }
                    self.pairingAwaitingStatus = false
                    let complete = self.afterPairing
                    self.afterPairing = nil
                    complete?(nil)
                }
            }
        }
    }

    private func perform(_ request: DirectRequest, pending title: String, model: Model, done: (() -> Void)? = nil) {
        guard pending == nil, !model.installingUpdate, model.installedUpdateVersion == nil else { return }
        model.notice = ""
        revision += 1
        pending = title
        pendingOperation = request.op
        self.request(request,String.self) { result in
            self.pending = nil
            self.pendingOperation = nil
            switch result {
            case .success(let message):
                if request.op == "pair" { self.pairingAwaitingStatus = true }
                model.toast(message)
                done?()
            case .failure(let error):
                if request.op == "pair", request.replaceExisting != true,
                   let failure = error as? DirectLinkError, failure.code == "PAIR_OTHER_COMPUTER_BOUND",
                   let token = request.token {
                    self.replacePairingToken = token
                    self.replacePairingEnableAuto = self.pairEnableAuto
                } else {
                    model.toast(error.localizedDescription,error:true)
                }
            }
            if request.op == "pair" { self.pairEnableAuto = false }
            self.refresh(model.link, verifyPairing:model.currentPairingNeedsRepair)
        }
    }

    func pair(_ token: String, using model: Model, enableAuto: Bool = false, replaceExisting: Bool = false) {
        guard model.link.autoAvailable == true, model.link.autoToken == token else {
            model.toast("USB 头显连接已变化，请重新连接后再配对。",error:true)
            return
        }
        guard !pairingAwaitingStatus, status?.awaitingConfirmation != true else { return }
        pairEnableAuto = enableAuto
        perform(DirectRequest(op:"pair",token:token,replaceExisting:replaceExisting ? true : nil),
                pending:"正在启动头显配对，请在头显中确认…",model:model) {
            self.afterPairing = { status in
                guard status?.verifiedHeadsetToken == token else {
                    model.toast(status?.pairingHint ?? "未能确认头显配对，请重新连接 USB 后再试。",error:true)
                    return
                }
                if enableAuto {
                    guard model.link.autoToken == token else {
                        model.toast("USB 头显连接已变化，请重新连接后设置自动重连。",error:true)
                        return
                    }
                    model.perform("auto-on",token:token)
                } else {
                    model.perform("prepare",token:token)
                }
            }
        }
    }

    func confirmReplacePairing(using model: Model) {
        guard let token = replacePairingToken else { return }
        let enableAuto = replacePairingEnableAuto
        replacePairingToken = nil
        replacePairingEnableAuto = false
        pair(token,using:model,enableAuto:enableAuto,replaceExisting:true)
    }

    func cancelReplacePairing() {
        replacePairingToken = nil
        replacePairingEnableAuto = false
    }

    func cancelPairing(using model: Model, resend: Bool) {
        guard status?.awaitingConfirmation == true, pending == nil else { return }
        let target = model.link.autoToken
        afterPairing = nil
        perform(DirectRequest(op:"pair-cancel",pairingGeneration:status?.pairingGeneration),pending:"正在取消配对请求…",model:model) {
            self.pairingAwaitingStatus = false
            self.status = nil
            if resend, let target { self.pair(target,using:model) }
        }
    }

    func unpair(using model: Model, local: Bool = false) {
        guard status?.paired == true, !isOtherHeadset(model), model.connectionOperation.isEmpty, !model.working else { return }
        perform(DirectRequest(op:local ? "unpair-local" : "unpair",pairingGeneration:status?.pairingGeneration),pending:"正在解除头显助手配对…",model:model) {
            self.status = nil
            self.lastContact = nil
            model.perform()
        }
    }
}

struct DirectLinkRows: View {
    @ObservedObject var model: Model
    @ObservedObject var session: DirectSession
    @State private var confirmingUnpair = false

    var body: some View {
        let revoked = model.link.wifiPairingRevoked == true
        let hasPairing = !revoked && session.status?.paired == true && !session.isOtherHeadset(model)
        let status = session.pairingText(model)
        let hint = revoked ? (model.link.hint ?? "") : session.isOtherHeadset(model) ? "" : session.status?.pairingHint ?? ""
        VStack(alignment:.leading,spacing:6) {
            HStack(spacing:DeskControlStyle.actionGap) {
                DeviceRowLabel(title:"电脑与头显配对",icon:"pair")
                Spacer()
                Text(status)
                    .foregroundStyle(deviceStatusColor(status))
                    .help(hint)
                DeskAction(hasPairing ? "核验配对" : "USB 配对",icon:"link",loading:session.pendingOperation == "pair" || session.pairingAwaitingStatus || session.status?.awaitingConfirmation == true) { model.showDirectPairing() }
                    .frame(width:100)
                    .disabled(model.link.autoAvailable != true || ["repair-companion","check-companion","update-companion"].contains(model.connectionOperation)
                              || session.pairingAwaitingStatus || session.status?.awaitingConfirmation == true)
                    .help(hint)
                if hasPairing {
                    DeskAction("解除配对",icon:"link.badge.minus",role:.destructive,loading:session.pendingOperation == "unpair") { confirmingUnpair = true }
                }
            }
            if status == "待核验" && !model.link.usbConnected {
                Text("请连接 USB 以核验配对。").font(.callout).foregroundStyle(.secondary)
            }
        }
        .disabled(session.pending != nil)
        .alert("解除头显助手配对？",isPresented:$confirmingUnpair) {
            Button("取消",role:.cancel) {}
            Button("解除配对",role:.destructive) { session.unpair(using:model) }
        } message: {
            Text("将解除头显与本机的配对，并断开本机的 Wi-Fi 调试。再次使用需通过 USB 配对。")
        }
    }
}
