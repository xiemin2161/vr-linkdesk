import SwiftUI
import AppKit
import ImageIO
import Combine
import Darwin
import AVFoundation
import AVKit


private struct CaptureFile {
    let id: URL
    let modified: Date
    let fileID: NSNumber
    static let folder = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Movies/VR LinkDesk")

    private static func identity(_ url: URL, modified: Date) -> NSNumber? {
        guard url.deletingLastPathComponent().standardizedFileURL.path == folder.standardizedFileURL.path,
              ["jpg","png","mp4"].contains(url.pathExtension),
              let attributes = try? FileManager.default.attributesOfItem(atPath:url.path),
              attributes[.type] as? FileAttributeType == .typeRegular,
              attributes[.modificationDate] as? Date == modified else { return nil }
        return attributes[.systemFileNumber] as? NSNumber
    }

    func trash() throws {
        guard Self.identity(id, modified:modified) == fileID else { throw CocoaError(.fileReadUnknown) }
        try FileManager.default.trashItem(at:id, resultingItemURL:nil)
    }

    static func list() throws -> [Self] {
        let manager = FileManager.default
        guard manager.fileExists(atPath:folder.path) else { return [] }
        guard try manager.attributesOfItem(atPath:folder.path)[.type] as? FileAttributeType == .typeDirectory else {
            throw CocoaError(.fileReadUnknown)
        }
        let urls = try manager.contentsOfDirectory(at:folder,includingPropertiesForKeys:[.contentModificationDateKey])
        return urls.compactMap { url -> Self? in
            guard let date = try? url.resourceValues(forKeys:[.contentModificationDateKey]).contentModificationDate,
                  let fileID = identity(url,modified:date) else { return nil }
            return Self(id:url,modified:date,fileID:fileID)
        }.sorted { $0.modified > $1.modified }
    }

    static func history(video:Bool) throws -> [Self] {
        try list().filter { file in
            let name = file.id.deletingPathExtension().lastPathComponent
            if video {
                return file.id.pathExtension == "mp4" && name.range(of:"^[a-f0-9]{32}$",options:.regularExpression) != nil
            }
            return file.id.pathExtension != "mp4" && UUID(uuidString:name) != nil
        }
    }
}

private struct LocalCapture: Identifiable {
    let file: CaptureFile
    var id: URL { file.id }
    let preview: NSImage
    let caption: String

    static func recent() -> [Self] {
        let entries = (try? CaptureFile.list()) ?? []
        var result = [Self]()
        for file in entries {
            let url = file.id, date = file.modified
            var caption = date.formatted(.dateTime.month().day().hour().minute())
            let frame: CGImage
            if url.pathExtension == "mp4" {
                let asset = AVURLAsset(url:url)
                let generator = AVAssetImageGenerator(asset:asset)
                generator.maximumSize = CGSize(width:480,height:320)
                generator.appliesPreferredTrackTransform = true
                guard let image = try? generator.copyCGImage(at:.zero,actualTime:nil),
                      asset.duration.seconds.isFinite else { continue }
                frame = image
                let seconds = Int(asset.duration.seconds.rounded())
                caption += String(format:"  %02d:%02d",seconds/60,seconds%60)
            } else {
                guard let source = CGImageSourceCreateWithURL(url as CFURL,nil),
                      let image = CGImageSourceCreateThumbnailAtIndex(source,0,[kCGImageSourceCreateThumbnailFromImageAlways:true,kCGImageSourceThumbnailMaxPixelSize:480] as CFDictionary) else { continue }
                frame = image
            }
            result.append(Self(file:file,preview:NSImage(cgImage:frame,size:.zero),caption:caption))
            if result.count == 3 { break }
        }
        return result
    }
}

private struct NativeCapturePlayer: NSViewRepresentable {
    let player: AVPlayer?
    func makeNSView(context: Context) -> AVPlayerView {
        let view = AVPlayerView()
        view.controlsStyle = .floating
        view.player = player
        return view
    }
    func updateNSView(_ view: AVPlayerView, context: Context) { view.player = player }
    static func dismantleNSView(_ view: AVPlayerView, coordinator: ()) { view.player = nil }
}

private struct CaptureVideoPreview: View {
    let url: URL
    @State private var player: AVPlayer?
    @Environment(\.dismiss) private var dismiss

    var body: some View {
        VStack(spacing: 0) {
            HStack {
                Text("录屏预览").font(.headline)
                Spacer()
                Button("关闭") { dismiss() }
            }.padding()
            NativeCapturePlayer(player: player).frame(minWidth: 640, minHeight: 360)
        }
        .onAppear {
            let next = AVPlayer(url: url)
            player = next
            next.play()
        }
        .onDisappear {
            player?.pause()
            player?.replaceCurrentItem(with: nil)
            player = nil
        }
    }
}

private final class CaptureState: ObservableObject {
    static let shared = CaptureState()
    @Published var cleaning = false
    var scan: UUID?
    @Published var recent = [LocalCapture]()
    @Published var shooting = false
    @Published var session: String?
    @Published var stopping = false
    var stopInFlight = false
    @Published var owner: String?

}

enum PicoCastAddress {
    static func url(from input: String) -> URL? {
        let text = input.trimmingCharacters(in: .whitespacesAndNewlines)
        guard var address = URLComponents(string: text.contains("://") ? text : "http://" + text),
              address.scheme == "http" || address.scheme == "https",
              address.user == nil, address.password == nil, address.query == nil, address.fragment == nil,
              address.port == nil || address.port == 3342,
              ["", "/", "/cast", "/cast/"].contains(address.percentEncodedPath),
              let host = address.host else { return nil }
        let octets = host.split(separator: ".", omittingEmptySubsequences: false)
        let numbers = octets.compactMap { UInt8($0) }
        guard octets.count == 4, numbers.count == 4, numbers.map(String.init).joined(separator: ".") == host,
              numbers[0] == 10 || (numbers[0] == 172 && (16...31).contains(numbers[1])) ||
              (numbers[0] == 192 && numbers[1] == 168) else { return nil }
        address.port = 3342
        address.path = "/cast"
        return address.url
    }

    static func verified(_ link: Link) -> URL? {
        guard link.vendor == "pico", link.wifiPairingRevoked != true, link.live || link.wifiConnected else { return nil }
        let host = link.endpoint.split(separator: ":", maxSplits: 1).first.map(String.init) ?? ""
        return url(from: host)
    }

    static func trustedToken(_ link: Link, _ peer: DirectSession.Status?) -> String? {
        guard link.wifiPairingRevoked != true, link.vendor != "quest", peer?.awaitingConfirmation != true else { return nil }
        let target = link.target ?? link.autoToken
        if let token = link.companionCheckToken, !token.isEmpty,
           peer?.headsetToken == nil || peer?.headsetToken == token { return token }
        guard let token = peer?.verifiedHeadsetToken, peer?.online == true,
              target == nil || target == token else { return nil }
        return token
    }
}

private final class PicoCastProcess {
    private let process = Process()
    private let input = Pipe()
    private let output = Pipe()
    private let callback: (String) -> Void

    init(resources: URL, profile: URL, address: URL, fallback: URL?, callback: @escaping (String) -> Void) throws {
        self.callback = callback
        process.executableURL = resources.appendingPathComponent("runtime/Electron.app/Contents/MacOS/Electron")
        process.arguments = [resources.appendingPathComponent("component/main.cjs").path,
                             address.absoluteString, profile.path, CaptureFile.folder.path] + (fallback.map { [$0.absoluteString] } ?? [])
        process.currentDirectoryURL = profile
        process.standardInput = input
        process.standardOutput = output
        let log = profile.appendingPathComponent("launch.log")
        let logFD = open(log.path, O_WRONLY | O_CREAT | O_TRUNC | O_NOFOLLOW | O_CLOEXEC, mode_t(0o600))
        process.standardError = logFD >= 0 ? FileHandle(fileDescriptor: logFD, closeOnDealloc: true) : FileHandle.nullDevice
        guard fcntl(input.fileHandleForWriting.fileDescriptor, F_SETNOSIGPIPE, 1) != -1 else {
            throw POSIXError(.EIO)
        }
    }

    func start() throws {
        try process.run()
        DispatchQueue.global(qos: .userInitiated).async { [output, callback] in
            var pending = Data()
            while true {
                let block = output.fileHandleForReading.availableData
                guard !block.isEmpty else { break }
                pending.append(block)
                while let end = pending.firstIndex(of: 10) {
                    let action = String(decoding: pending[..<end], as: UTF8.self)
                    pending.removeSubrange(...end)
                    DispatchQueue.main.async { callback(action) }
                }
                if pending.count > 1024 { pending.removeAll() }
            }
            DispatchQueue.main.async { callback("ended") }
        }
    }

    var isRunning: Bool { process.isRunning }

    func send(_ fields: [String: Any]) {
        guard process.isRunning, var bytes = try? JSONSerialization.data(withJSONObject: fields) else { return }
        bytes.append(10)
        try? input.fileHandleForWriting.write(contentsOf: bytes)
    }

    func close() {
        send(["command": "close"])
        try? input.fileHandleForWriting.close()
        DispatchQueue.global(qos: .utility).asyncAfter(deadline: .now() + 9) { [process] in
            if process.isRunning { process.terminate() }
        }
    }
}

private final class LiveCaptureWindow: NSObject, NSWindowDelegate, ObservableObject {
    static let shared = LiveCaptureWindow()
    @Published private(set) var retryAvailable = false
    @Published private(set) var opening = false
    private(set) var mediaBusy = false
    private(set) var lastCastAddress: URL?
    private var lastFallback: URL?
    private var window: NSWindow?
    private var cast: PicoCastProcess?
    private var retiringCast: PicoCastProcess?
    private var attempt: UUID?
    private var startupTimeout: DispatchWorkItem?
    private var updates: [AnyCancellable] = []
    private var prepareUpdates: [AnyCancellable] = []
    private var prepareProcesses: [Process] = []
    private var prepareToken: String?
    private var model: Model?
    private var mediaSaved: (() -> Void)?
    private var castTask, closeTask, screenshotTask, recordingTask: NativeTaskRecord?
    private var closeUnconfirmed = false

    func show(model: Model, direct: DirectSession, address: URL?, fallback: URL?, mediaSaved: @escaping () -> Void) {
        if let cast {
            cast.send(["command": "raise"])
            return
        }
        if let window {
            window.makeKeyAndOrderFront(nil)
            return
        }
        self.model = model
        self.mediaSaved = mediaSaved
        prepareToken = address == nil ? nil : PicoCastAddress.trustedToken(model.link, direct.status)
        prepareUpdates = [model.$link.sink { [weak self, weak direct] link in
            guard let self, let token = self.prepareToken else { return }
            if PicoCastAddress.trustedToken(link, direct?.status) != token { self.prepareToken = nil }
        }, direct.$status.sink { [weak self, weak model] status in
            guard let self, let model, let token = self.prepareToken else { return }
            if PicoCastAddress.trustedToken(model.link, status) != token { self.prepareToken = nil }
        }]
        let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 840, height: 570),
                              styleMask: [.titled, .closable, .miniaturizable, .resizable],
                              backing: .buffered, defer: false)
        window.title = "实时画面"
        window.contentMinSize = NSSize(width: 480, height: 330)
        window.isReleasedWhenClosed = false
        window.delegate = self
        window.contentViewController = NSHostingController(rootView: LiveCaptureView(
            preview: self, model: model, enteringCastAddress: address == nil,
            close: { [weak window] in window?.performClose(nil) }))
        self.window = window
        window.center()
        window.makeKeyAndOrderFront(nil)
        if let address {
            startCast(address, fallback: fallback, automatic: true)
        } else {
            model.toast("请在头显开启「投屏至网页」，再输入投屏地址。", info: true)
        }
    }

    func startCast(_ address: URL, fallback: URL? = nil, automatic: Bool = false) {
        guard let model else { return }
        if !automatic { prepareToken = nil }
        stop()
        lastCastAddress = address
        lastFallback = fallback
        guard retiringCast?.isRunning != true else {
            fail("正在关闭上一次网页投屏，请稍后重试。")
            return
        }
        retiringCast = nil
        opening = true
        castTask = model.beginRecordedTask("截图、录屏与投屏", "打开实时画面")
        do {
            guard let base = Bundle.main.resourceURL else { throw POSIXError(.ENOENT) }
            let resources = base.appendingPathComponent("PicoCast", isDirectory: true)
            let profile = FileManager.default.homeDirectoryForCurrentUser
                .appendingPathComponent("Library/Application Support/VR LinkDesk/PicoCast", isDirectory: true)
            try FileManager.default.createDirectory(at: profile, withIntermediateDirectories: true,
                                                    attributes: [.posixPermissions: 0o700])
            let id = UUID()
            let bridge = try PicoCastProcess(resources: resources, profile: profile, address: address, fallback: fallback) { [weak self] action in
                guard let self, self.attempt == id else { return }
                self.receive(action)
            }
            try bridge.start()
            cast = bridge
            attempt = id
            let publish = { [weak self] in DispatchQueue.main.async { self?.reportState() } }
            updates = [model.objectWillChange.sink(receiveValue: publish)]
            let timeout = DispatchWorkItem { [weak self] in
                guard let self, self.attempt == id, self.opening else { return }
                self.fail("投屏窗口未能启动，请重试。")
            }
            startupTimeout = timeout
            DispatchQueue.main.asyncAfter(deadline: .now() + 10, execute: timeout)
        } catch {
            fail("无法启动网页投屏组件，请重试。")
        }
    }

    private func reportState() {
        guard let model, !opening else { return }
        cast?.send([
            "notice": model.notice,
            "failed": model.failed
        ])
    }

    private func receive(_ action: String) {
        switch action {
        case "ready":
            startupTimeout?.cancel()
            startupTimeout = nil
            opening = false
            window?.orderOut(nil)
            reportState()
            if let task = castTask { model?.recordTaskStep(task,stage:"接收器启动",state:"running",code:"CAST_READY",message:"接收窗口已打开，等待头显画面。") }
        case "cast-waiting":
            if castTask == nil { castTask = model?.beginRecordedTask("截图、录屏与投屏", "实时画面连接") }
            if let task = castTask {
                model?.recordTaskStep(task, stage:"等待网页投屏", state:"running", code:"CAST_WAITING",
                                      message:"头显暂未接受网页连接，正在自动重连。", action:"如果画面打不开，请在头显端开启「投屏至网页」。")
            }
        case "cast-playing":
            let task = castTask ?? model?.beginRecordedTask("截图、录屏与投屏", "实时画面连接")
            if let task { model?.recordTaskStep(task,stage:"视频连接",state:"succeeded",code:"CAST_PLAYING",message:"已收到头显视频画面。",terminal:true) }
            castTask = nil
        case let prepare where prepare.hasPrefix("cast-prepare:"):
            let ip = String(prepare.dropFirst("cast-prepare:".count))
            guard let token = prepareToken, let model, window != nil, closeTask == nil,
                  cast?.isRunning == true, PicoCastAddress.url(from: ip)?.host == ip,
                  ip == lastCastAddress?.host || ip == lastFallback?.host,
                  PicoCastAddress.trustedToken(model.link, model.directSession?.status) == token else { return }
            let pipe = Pipe()
            // Launch in this window's event handler, then drain off the UI thread.
            if let process = try? Model.process(["cast-prepare", token, ip], script:"desk.py", pipe:pipe),
               (try? process.run()) != nil {
                prepareProcesses.append(process)
                DispatchQueue.global(qos:.utility).async {
                    _ = pipe.fileHandleForReading.readDataToEndOfFile()
                    process.waitUntilExit()
                }
            }
        case let failure where failure.range(of: "^cast-network:ERR_[A-Z0-9_]{1,64}$", options: .regularExpression) != nil:
            let code = String(failure.dropFirst("cast-network:".count))
            let task = castTask ?? model?.beginRecordedTask("截图、录屏与投屏", "实时画面连接")
            let message: String
            let advice: String
            switch code {
            case "ERR_CONNECTION_REFUSED":
                message = "头显拒绝网页连接，自动重连已超时。"
                advice = "如果画面打不开，请在头显端开启「投屏至网页」。"
            case "ERR_CAST_DECLINED":
                message = "头显未接受投屏请求。"
                advice = "请重试并留意头显中的确认提示。"
            case "ERR_CAST_VIDEO_TIMEOUT":
                message = "已打开投屏网页，但等待视频画面超时。"
                advice = "请检查头显中的投屏确认提示。"
            default:
                message = "网页投屏连接失败（\(code)）。"
                advice = "请检查头显网页投屏服务、局域网和防火墙。"
            }
            if let task {
                model?.recordTaskStep(task, stage:"视频连接", state:"failed", code:code,
                                      message:message, action:advice, terminal:true)
            }
            castTask = nil
        case "cast-interrupted":
            guard closeTask == nil else { return }
            let task = castTask ?? model?.beginRecordedTask("截图、录屏与投屏", "实时画面连接")
            if let task { model?.recordTaskStep(task,stage:"视频连接",state:"failed",code:"CAST_INTERRUPTED",message:"头显视频播放已中断。",action:"请检查头显投屏状态后重试。",terminal:true) }
            castTask = nil
        case "cast-closing":
            prepareToken = nil
            closeUnconfirmed = false
            closeTask = model?.beginRecordedTask("截图、录屏与投屏", "退出实时画面")
            if let task = closeTask { model?.recordTaskStep(task,stage:"结束投屏",state:"running",code:"CAST_RELEASING",message:"正在结束头显投屏并保存媒体。") }
        case "cast-release-confirmed":
            if let task = closeTask { model?.recordTaskStep(task,stage:"结束投屏",state:"succeeded",code:"CAST_RELEASED",message:"投屏网页已返回「建立投屏」页面。") }
        case "screenshot-started":
            screenshotTask = model?.beginRecordedTask("截图、录屏与投屏", "实时画面截图")
        case "screenshot-failed":
            if let task = screenshotTask { model?.recordTaskStep(task,stage:"保存截图",state:"failed",code:"SCREENSHOT_FAILED",message:"截图未能保存。",action:"请检查投屏画面与本机存储空间。",terminal:true); screenshotTask = nil }
        case "recording-started":
            recordingTask = model?.beginRecordedTask("截图、录屏与投屏", "实时画面录屏")
            if let task = recordingTask { model?.recordTaskStep(task,stage:"录制",state:"running",code:"RECORDING_STARTED",message:"正在录制本机投屏画面。") }
        case "recording-saving":
            if let task = recordingTask { model?.recordTaskStep(task,stage:"保存录屏",state:"running",code:"RECORDING_SAVING",message:"正在保存录屏。") }
        case "recording-failed":
            let task = recordingTask ?? model?.beginRecordedTask("截图、录屏与投屏", "实时画面录屏")
            if let task { model?.recordTaskStep(task,stage:"录制",state:"failed",code:"RECORDING_FAILED",message:"录屏未能完成。",action:"请检查投屏画面与本机存储空间。",terminal:true) }
            recordingTask = nil
        case "media-busy": mediaBusy = true
        case "media-idle": mediaBusy = false
        case "screenshot-saved":
            if let task = screenshotTask { model?.recordTaskStep(task,stage:"保存截图",state:"succeeded",code:"SCREENSHOT_SAVED",message:"截图已保存到本机。",terminal:true); screenshotTask = nil }; mediaSaved?()
        case "recording-saved":
            if let task = recordingTask { model?.recordTaskStep(task,stage:"保存录屏",state:"succeeded",code:"RECORDING_SAVED",message:"录屏已保存到本机。",terminal:true); recordingTask = nil }; mediaSaved?()
        case let release where release.hasPrefix("cast-release-unconfirmed"):
            closeUnconfirmed = true
            let code: String
            let message: String
            switch release {
            case "cast-release-unconfirmed:control":
                code = "CAST_RELEASE_CONTROL"
                message = "投屏网页未显示「结束投屏」按钮。"
            case "cast-release-unconfirmed:dialog":
                code = "CAST_RELEASE_DIALOG"
                message = "已点击「结束投屏」，网页未显示确认按钮。"
            case "cast-release-unconfirmed:receipt":
                code = "CAST_RELEASE_RECEIPT"
                message = "已请求结束投屏，尚未收到网页确认。"
            default:
                code = "CAST_RELEASE_PAGE"
                message = "投屏网页不可用，无法确认结束状态。"
            }
            if let task = closeTask {
                model?.recordTaskStep(task, stage:"结束投屏", state:"failed", code:code,
                                      message:message, action:"请在头显中查看投屏状态。")
            }
            model?.toast(message + "请在头显中查看投屏状态。", error:true)
        case "close":
            if let task = closeTask { model?.recordTaskStep(task,stage:"关闭窗口",state:closeUnconfirmed ? "failed" : "succeeded",code:closeUnconfirmed ? "CAST_CLOSE_UNCONFIRMED" : "CAST_CLOSED",message:closeUnconfirmed ? "窗口已关闭，头显结束状态未确认。" : "实时画面窗口已关闭。",action:closeUnconfirmed ? "请在头显内查看投屏状态。" : "",terminal:true); closeTask = nil }
            window?.performClose(nil)
        case "failure", "ended": fail("网页投屏已中断，请重试。")
        default: break
        }
    }

    private func fail(_ message: String) {
        if let task = castTask { model?.recordTaskStep(task,stage:"启动接收器",state:"failed",code:"CAST_START_FAILED",message:"投屏接收器未能正常启动。",action:"请检查头显投屏和应用后重试。",terminal:true); castTask = nil }
        stop()
        window?.makeKeyAndOrderFront(nil)
        retryAvailable = lastCastAddress != nil
        model?.toast(message, error: true)
    }

    func stop() {
        for process in prepareProcesses where process.isRunning { process.terminate() }
        prepareProcesses.removeAll()
        if let task = castTask { model?.recordTaskStep(task,stage:"视频连接",state:"cancelled",code:"CAST_CANCELLED",message:"已停止等待头显画面。",terminal:true); castTask = nil }
        attempt = nil
        opening = false
        mediaBusy = false
        startupTimeout?.cancel()
        startupTimeout = nil
        updates.removeAll()
        if let cast {
            retiringCast = cast
            cast.close()
        }
        cast = nil
        retryAvailable = false
    }

    func retry() {
        guard let address = lastCastAddress, retryAvailable, cast == nil else { return }
        startCast(address, fallback: lastFallback, automatic: true)
    }

    func windowShouldClose(_ sender: NSWindow) -> Bool {
        if mediaBusy {
            model?.toast("正在保存投屏画面，请稍候。", info: true)
            return false
        }
        return true
    }

    func windowWillClose(_ notification: Notification) {
        stop()
        prepareToken = nil
        prepareUpdates.removeAll()
        window = nil
        model = nil
        lastCastAddress = nil
        mediaSaved = nil
    }
}

private struct LiveCaptureView: View {
    @ObservedObject var preview: LiveCaptureWindow
    @ObservedObject var model: Model
    @State var enteringCastAddress: Bool
    let close: () -> Void
    @State private var castInput = ""

    private func connectCast() {
        guard let address = PicoCastAddress.url(from: castInput) else {
            model.toast("请输入头显「投屏至网页」显示的局域网地址。", error: true)
            return
        }
        enteringCastAddress = false
        preview.startCast(address)
    }

    var body: some View {
        VStack(spacing: 0) {
            Color.black.accessibilityLabel("头显实时画面")
            Divider()
            HStack(spacing: DeskControlStyle.actionGap) {
                Spacer()
                DeskAction("网页投屏") {
                    castInput = (preview.lastCastAddress ?? PicoCastAddress.verified(model.link))?.absoluteString ?? ""
                    enteringCastAddress = true
                }.disabled(preview.opening)
                DeskAction("重试", action: preview.retry)
                    .disabled(!preview.retryAvailable)
                DeskAction("退出", action: close)
            }.padding(12)
        }
        .overlay(alignment: .topTrailing) {
            LinkDeskToast(model: model, additionalPending: preview.opening ? "正在打开实时画面…" : nil)
        }
        .sheet(isPresented: $enteringCastAddress) {
            VStack(alignment: .leading, spacing: 14) {
                Text("网页投屏").font(.headline)
                TextField("头显「投屏至网页」显示的地址", text: $castInput)
                    .onSubmit(connectCast)
                HStack(spacing: DeskControlStyle.actionGap) {
                    Spacer()
                    DeskAction("取消") { enteringCastAddress = false }
                    DeskAction("连接", prominent: true, action: connectCast)
                        .disabled(castInput.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
                }
            }
            .padding(18)
            .frame(width: 416)
            .overlay(alignment: .topTrailing) { LinkDeskToast(model: model) }
        }
    }
}

struct CaptureSection: View {
    static func closeLivePreview() { LiveCaptureWindow.shared.stop() }

    static var blocksExit: Bool {
        let state = CaptureState.shared
        return state.session != nil || state.shooting || state.stopping || state.cleaning || LiveCaptureWindow.shared.mediaBusy
    }

    @ObservedObject var model: Model
    @ObservedObject var direct: DirectSession
    let target: String?
    @ObservedObject private var state = CaptureState.shared
    @State private var hovered: URL?
    @State private var videoPreview: LocalCapture?


    private struct Batch {
        let video: Bool
        let target: String?
        let files: [CaptureFile]
        let count: Int
        let stamp: String
        var kind: String { video ? "录屏" : "截图" }
        var title: String { (target == nil ? "本机" : "头显") + kind }
    }
    @State private var pending: Batch?

    private func prepare(video:Bool, headset:Bool) {
        guard !state.cleaning, !state.shooting, state.session == nil else { return }
        let device = headset ? target : nil
        if headset && (device == nil || device != model.link.target || !model.ready || model.fileBusy) {
            model.toast("请连接头显并等待当前任务完成",error:true)
            return
        }
        state.cleaning = true
        DispatchQueue.global(qos:.userInitiated).async {
            do {
                let batch: Batch
                if let device {
                    struct Plan: Decodable { let count:Int; let stamp:String }
                    let data = try Model.run(["capture-plan",device,video ? "recordings":"screenshots"],script:"desk.py")
                    let plan = try JSONDecoder().decode(Plan.self,from:data)
                    guard !plan.stamp.isEmpty else { throw CocoaError(.fileReadUnknown) }
                    batch = Batch(video:video,target:device,files:[],count:plan.count,stamp:plan.stamp)
                } else {
                    let files = try CaptureFile.history(video:video)
                    batch = Batch(video:video,target:nil,files:files,count:files.count,stamp:"")
                }
                DispatchQueue.main.async {
                    state.cleaning = false
                    if let device, device != model.link.target || !model.ready {
                        model.toast("头显连接已变化，请重试",error:true)
                    } else if batch.count == 0 { model.toast("暂无可清除的" + batch.title) }
                    else { pending = batch }
                }
            } catch {
                DispatchQueue.main.async {
                    state.cleaning = false
                    model.toast(headset ? "无法读取头显文件，请检查连接" : "无法读取本机历史文件夹",error:true)
                }
            }
        }
    }

    private func clear(_ batch: Batch) {
        guard !state.cleaning, !state.shooting, state.session == nil else {
            model.toast("请等待截图或录屏完成",error:true)
            return
        }
        if let device = batch.target {
            guard device == model.link.target, model.ready, !model.fileBusy else {
                model.toast("头显连接或任务状态已变化，请重试",error:true)
                return
            }
            model.fileBusy = true
        }
        state.cleaning = true
        DispatchQueue.global(qos:.userInitiated).async {
            let count: Int
            if let device = batch.target {
                do {
                    struct Reply: Decodable { let count:Int }
                    let data = try Model.run([batch.video ? "clear-recordings":"clear-screenshots",device,batch.stamp],script:"desk.py")
                    count = try JSONDecoder().decode(Reply.self,from:data).count
                } catch {
                    DispatchQueue.main.async {
                        model.fileBusy = false
                        state.cleaning = false
                        model.toast("头显清除未完成，请检查连接和剩余文件后重试",error:true)
                    }
                    return
                }
            } else {
                count = batch.files.filter { (try? $0.trash()) != nil }.count
            }
            DispatchQueue.main.async {
                state.cleaning = false
                if batch.target != nil { model.invalidateDirectories(); model.fileBusy = false } else { reload() }
                let result = batch.target == nil ? "已移到废纸篓" : "已永久删除"
                let missed = batch.count - count
                model.toast("\(batch.title) \(count) 个\(result)" + (missed > 0 ? "，\(missed) 个未清除" : ""),error:missed > 0)
            }
        }
    }

    private func trash(_ item: LocalCapture) {
        guard !state.cleaning else { return }
        do {
            try item.file.trash()
            hovered = nil
            state.recent.removeAll { $0.id == item.id }
            model.toast("已移到废纸篓")
        } catch {
            model.toast("删除失败，请检查本机文件是否已更改或被占用",error:true)
        }
        reload()
    }

    private func reload() {
        let scan = UUID()
        state.scan = scan
        DispatchQueue.global(qos:.utility).async {
            let entries = LocalCapture.recent()
            DispatchQueue.main.async { if state.scan == scan { state.recent = entries } }
        }
    }

    private func perform(_ args:[String], completion:@escaping (Bool)->Void) {
        DispatchQueue.global(qos:.userInitiated).async {
            do {
                let data = try Model.run(args,script:"desk.py")
                if args.first == "capture" {
                    struct Reply: Decodable { let image:Data }
                    let image = try JSONDecoder().decode(Reply.self,from:data).image
                    let folder = CaptureFile.folder
                    try FileManager.default.createDirectory(at:folder,withIntermediateDirectories:true)
                    try image.write(to:folder.appendingPathComponent(UUID().uuidString).appendingPathExtension(image.first == 255 ? "jpg":"png"),options:.withoutOverwriting)
                } else if args.first == "recording" {
                    struct Reply: Decodable { let ok:Bool; let path:String? }
                    let reply = try JSONDecoder().decode(Reply.self,from:data)
                    guard reply.ok, args[3] != "start" || !(reply.path ?? "").isEmpty else {
                        throw NSError(domain:"PICO", code:1, userInfo:[NSLocalizedDescriptionKey:"录制未能完成，请检查头显连接。"])
                    }
                }
                DispatchQueue.main.async { completion(true) }
            } catch {
                DispatchQueue.main.async { model.toast(error.localizedDescription,error:true); completion(false) }
            }
        }
    }

    private func shoot() {
        guard let target, target == model.link.target, model.ready, !state.shooting, !state.cleaning else { return }
        state.shooting = true
        perform(["capture",target]) { ok in
            state.shooting = false
            if ok { reload(); model.toast("截图已保存到本机") }
        }
    }

    private func record(quality:String? = nil) {
        guard let target, target == model.link.target, model.ready, !state.cleaning,
              state.session == nil, !state.stopping else { return }
        let id = UUID().uuidString.lowercased().replacingOccurrences(of:"-",with:"")
        state.session = id
        state.owner = target
        model.toast("正在启动头显" + (quality.map { " " + $0 + " " } ?? "") + "录制，最长 3 分钟。",info:true)
        perform(["recording",target,id,"start"] + (quality.map { [$0] } ?? [])) { ok in
            guard state.session == id else { return }
            state.session = nil
            state.owner = nil
            if !state.stopInFlight { state.stopping = false }
            reload()
            if ok { model.toast("录制已保存到本机") }
        }
    }

    private func stopRecording() {
        guard let target, target == model.link.target, model.ready, let session = state.session,
              state.owner == target, !state.stopping else { return }
        state.stopping = true
        state.stopInFlight = true
        perform(["recording",target,session,"stop"]) { ok in
            state.stopInFlight = false
            if state.session == nil || !ok { state.stopping = false }
        }
    }

    var body: some View {
        VStack(alignment:.leading,spacing:14) {
            Label("截图、录屏与投屏",deskImage:"video").font(.title3.bold()).foregroundStyle(.primary)
            HStack(spacing:DeskControlStyle.actionGap) {
                Group {
                    DeskAction(state.shooting ? "截图中…" : "一键截图",icon:"camera",prominent:true,action:shoot)
                        .disabled(state.shooting)
                    if state.session == nil && !state.stopping {
                        let modelName = model.link.deviceIdentity?["model"] ?? model.link.model
                        let qualities = ["B3110","PICO Space Pro"].contains(modelName) || model.link.vendor == "quest"
                        DeskDropdown(title:"一键录制",icon:"record.circle",choices:qualities ? [
                            DeskDropdownChoice(title:"4K（3840×2160） 30 帧") { record(quality:"4K") },
                            DeskDropdownChoice(title:"2K（2560×1440） 30 帧") { record(quality:"2K") }
                        ] : [DeskDropdownChoice(title:"系统默认") { record() }])
                        .help("每次最多录制 3 分钟，切换前请停止录屏、投屏和串流，可能短暂重启头显系统界面")
                    } else {
                        DeskAction(state.stopping ? "保存中…" : "停止录制",icon:"stop.fill",role:.destructive,action:stopRecording)
                            .disabled(state.stopping || state.owner != target)
                    }
                }.disabled(state.cleaning || target == nil || !model.ready || target != model.link.target)
                DeskAction("查看本机",icon:"folder") {
                    do {
                        try FileManager.default.createDirectory(at:CaptureFile.folder,withIntermediateDirectories:true)
                        if !NSWorkspace.shared.open(CaptureFile.folder) { model.toast("无法打开历史文件夹",error:true) }
                    } catch { model.toast(error.localizedDescription,error:true) }
                }.help("打开本机截图与录屏文件夹")
                DeskDropdown(title:"查看头显",icon:"vision.pro",choices:Model.headsetMedia.map { entry in
                    DeskDropdownChoice(title:entry.name) { model.showHeadsetMedia(entry.path,target:target) }
                }).help("在文件管理中查看头显截图或录屏")
                .disabled(!model.ready || target == nil || target != model.link.target)
                DeskAction("实时画面",icon:"video") {
                    let link = model.link
                    let primary = PicoCastAddress.verified(link)
                    let target = link.target ?? link.autoToken
                    let peer = direct.status
                    let eligible = link.wifiPairingRevoked != true && link.vendor != "quest" &&
                        peer?.online == true && peer?.awaitingConfirmation != true &&
                        peer?.verifiedHeadsetToken != nil && (target == nil || target == peer?.verifiedHeadsetToken) &&
                        (primary == nil || target != nil)
                    let paired = eligible ? peer?.headsetAddress.flatMap(PicoCastAddress.url(from:)) : nil
                    let fallback = primary != nil && primary != paired ? paired : nil
                    LiveCaptureWindow.shared.show(model:model, direct:direct, address:primary ?? paired,
                                                  fallback:fallback, mediaSaved:reload)
                }
            }
            if state.recent.isEmpty {
                Text("暂无截图或录制").foregroundStyle(.secondary).frame(maxWidth:.infinity,minHeight:74)
            } else {
            HStack(spacing:10) {
                ForEach(state.recent) { item in
                    Button {
                        if item.id.pathExtension.lowercased() == "mp4" { videoPreview = item }
                        else { NSWorkspace.shared.open(item.id) }
                    } label: {
                        VStack(alignment:.leading,spacing:6) {
                            Color.black.aspectRatio(16.0/9.0,contentMode:.fit)
                                .overlay(Image(nsImage:item.preview).resizable().scaledToFill())
                                .overlay {
                                    if item.id.pathExtension.lowercased() == "mp4" {
                                        Image(systemName:"play.fill")
                                            .font(.system(size:18,weight:.semibold))
                                            .foregroundStyle(.white)
                                            .frame(width:44,height:44)
                                            .background(.black.opacity(0.68),in:Circle())
                                            .accessibilityHidden(true)
                                    }
                                }
                                .clipShape(RoundedRectangle(cornerRadius:7))
                            Text(item.caption).font(.caption).foregroundStyle(.secondary).lineLimit(1).minimumScaleFactor(0.7)
                        }
                        .padding(8)
                        .background(Color.accentColor.opacity(hovered == item.id ? 0.08 : 0),
                                    in:RoundedRectangle(cornerRadius:12))
                        .contentShape(Rectangle())
                    }
                    .buttonStyle(.plain)
                    .overlay(alignment:.topTrailing) {
                        if hovered == item.id && !state.cleaning {
                            Button { trash(item) } label: {
                                Image(deskName:"trash")
                                    .font(.system(size:14,weight:.medium))
                                    .foregroundStyle(.white)
                                    .frame(width:30,height:30)
                                    .background(.black.opacity(0.68),in:Circle())
                                    .frame(width:40,height:40)
                                    .contentShape(Rectangle())
                            }
                            .buttonStyle(.plain)
                            .help("移到本机废纸篓")
                            .accessibilityLabel(item.id.pathExtension == "mp4" ? "删除本机录屏" : "删除本机截图")
                            .padding(8)
                        }
                    }
                    .onHover { inside in
                        if inside { hovered = item.id }
                        else if hovered == item.id { hovered = nil }
                    }
                    .accessibilityAction(named:"移到本机废纸篓") { trash(item) }
                }
                ForEach(state.recent.count..<3,id: \.self) { _ in Color.clear.frame(height:1) }
            }
            }
            HStack(spacing:DeskControlStyle.actionGap) {
                DeskAction("清除本机截图",icon:"trash",role:.destructive) { prepare(video:false,headset:false) }
                DeskAction("清除本机录屏",icon:"trash",role:.destructive) { prepare(video:true,headset:false) }
                Divider().frame(height:14)
                Group {
                    DeskAction("清除头显截图",icon:"trash",role:.destructive) { prepare(video:false,headset:true) }
                    DeskAction("清除头显录屏",icon:"trash",role:.destructive) { prepare(video:true,headset:true) }
                }.disabled(target == nil || !model.ready || target != model.link.target || model.fileBusy)
                if state.cleaning { ProgressView().controlSize(.small) }
            }
            .disabled(state.cleaning || state.shooting || state.session != nil)
        }.buttonStyle(PressFeedback()).frame(maxWidth:.infinity,alignment:.leading).onAppear { if state.scan == nil { reload() } }
        .sheet(item:$videoPreview) { item in CaptureVideoPreview(url:item.id) }
        .alert("清除\(pending?.title ?? "")？",isPresented:Binding(get:{pending != nil},set:{if !$0 { pending = nil }}),presenting:pending) { batch in
            Button("取消",role:.cancel) {}
            Button(batch.target == nil ? "移到废纸篓" : "永久删除",role:.destructive) { clear(batch) }
        } message: { batch in
            Text(batch.target == nil
                 ? "将 VR LinkDesk 在本机保存的全部 \(batch.count) 个\(batch.kind)移到废纸篓。头显相册不受影响。"
                 : "将永久删除当前头显相册中匹配的 \(batch.count) 个\(batch.kind)，无法撤销。本机副本不受影响。")
        }
    }
}
