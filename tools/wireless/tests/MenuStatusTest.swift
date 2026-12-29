import AppKit
import Combine

// Compile with Assistant.swift excluding its @main App, as for TaskRecordsTest.
@main struct MenuStatusTest {
    @MainActor static func main() throws {
        precondition(CompanionVersionCheck(rawValue:"current")?.message == "头显助手版本与当前客户端版本一致")
        precondition(CompanionVersionCheck(rawValue:"available")?.message.contains("上箭头") == true)
        precondition(CompanionVersionCheck(rawValue:"newer")?.message.contains("升级电脑客户端") == true)
        precondition(CompanionVersionCheck(rawValue:"missing")?.message.contains("USB") == true)
        precondition(CompanionVersionCheck(rawValue:"unexpected") == nil)
        var linkVersion = Link()
        var helper = DirectSession.Status(awakeRevision:nil,paired:true,online:true,host:"",
            awaitingConfirmation:false,usbPairingVerified:nil,pairingHint:nil,headsetToken:"A",headsetAddress:nil)
        precondition(linkVersion.assistantVersion(helper) == nil)
        helper.companionVersion = "0.97.1"
        precondition(linkVersion.assistantVersion(helper) == "0.97.1")
        linkVersion.companionVersion = "0.97.2"
        helper.companionVersion = "0.1234.1"
        precondition(linkVersion.assistantVersion(helper) == nil)
        helper.companionVersion = "0.97.1"
        var pendingHelper = DirectSession.Status(awakeRevision:nil,paired:true,online:true,host:"",
            awaitingConfirmation:true,usbPairingVerified:nil,pairingHint:nil,headsetToken:"A",headsetAddress:nil)
        pendingHelper.companionVersion = "0.97.1"
        precondition(linkVersion.assistantVersion(pendingHelper) == nil)
        linkVersion.online = true; linkVersion.token = "A"; linkVersion.pairingVerified = true; linkVersion.enrolled = true
        precondition(linkVersion.assistantVersion(helper) == "0.97.1")
        helper.online = false
        precondition(linkVersion.assistantVersion(helper) == "0.97.2" && linkVersion.assistantVersion(nil) == "0.97.2")
        linkVersion.token = "B"
        precondition(linkVersion.assistantVersion(helper) == nil)
        linkVersion.token = "A"; linkVersion.wifiPairingRevoked = true
        precondition(linkVersion.assistantVersion(helper) == nil)
        linkVersion.wifiPairingRevoked = false; linkVersion.companionVersion = "unknown"
        precondition(linkVersion.assistantVersion(helper) == nil)
        for value in ["未连接", "未配对", "未开启", "已断开", "已暂停", "USB 调试未开启", "配对已失效"] {
            precondition(deviceStatusColor(value) == .red, value)
        }
        for value in ["已连接", "已配对", "已开启", "USB 调试已开启", "USB 已连接", "Wi-Fi 已连接"] {
            precondition(deviceStatusColor(value) == .green, value)
        }
        for value in ["等待连接", "等待确认", "待核验", "已开启，等待重连", "可连接", "状态未知", "USB 调试上次已开启 10:00"] {
            precondition(deviceStatusColor(value) == .yellow, value)
        }
        _ = NSApplication.shared
        NSApp.setActivationPolicy(.accessory)
        let item = NSStatusBar.system.statusItem(withLength:NSStatusItem.squareLength)
        defer { NSStatusBar.system.removeStatusItem(item) }
        let links = CurrentValueSubject<Link,Never>(Link())
        let observer = bindMenuLogo(item, links:links.eraseToAnyPublisher())
        defer { observer.cancel() }
        let cases: [(Bool?,Bool,Bool,Bool,Bool,Bool,String,String)] = [
            (nil,false,false,false,false,false,"检测中","未连接"),
            (nil,false,false,false,false,true,"检测中","已连接"),
            (false,false,false,false,false,true,"未配对","已连接"),
            (true,false,false,false,false,false,"待核验","未连接"),
            (true,true,false,false,false,true,"已配对","已连接"),
            (true,true,false,true,false,false,"未配对","未连接"),
            (true,true,false,false,true,true,"需要配对","已连接")
        ]
        for (paired,online,waiting,other,repair,connected,pair,assistant) in cases {
            let state = paired.map { DirectSession.Status(awakeRevision:nil,paired:$0,online:online,host:"",
                awaitingConfirmation:waiting,usbPairingVerified:nil,pairingHint:nil,headsetToken:"A",headsetAddress:nil) }
            let labels = DirectSession.labels(state,other:other,repair:repair,companionConnected:connected)
            precondition(labels == (pair,assistant))
            print(pair,assistant)
        }
        var observed = Link()
        helper.online = true
        precondition(!observed.companionConnected(helper), "direct communication without USB or Wi-Fi debugging is not connected")
        observed.usb = true
        observed.autoToken = "A"
        observed.token = "A"
        observed.companionRunning = true
        precondition(observed.companionConnected(nil), "running assistant over an authorized USB route")
        precondition(!observed.companionConnected(pendingHelper), "pending pairing must not be considered connected")
        var verifiedUSB = helper
        verifiedUSB.online = false
        verifiedUSB.usbPairingVerified = true
        observed.companionRunning = nil
        precondition(observed.companionConnected(verifiedUSB))
        verifiedUSB.usbPairingVerified = false
        precondition(!observed.companionConnected(verifiedUSB))
        observed.companionRunning = false
        precondition(observed.companionConnected(helper), "matched direct online evidence")
        observed.token = "B"; observed.autoToken = "B"; observed.companionRunning = true
        precondition(observed.companionTarget(helper) == nil && !observed.companionConnected(helper), "identity conflict cannot claim connected")
        observed.token = "A"; observed.autoToken = "A"; observed.wifiPairingRevoked = true
        precondition(observed.companionTarget(helper) == nil && !observed.companionConnected(helper))
        let saved = DirectSession.Status(awakeRevision:nil,paired:true,online:false,host:"",
            awaitingConfirmation:false,usbPairingVerified:true,pairingHint:nil,headsetToken:"A",headsetAddress:nil)
        for (usb, wifi, expected) in [(true,false,"已配对"),(false,false,"待核验"),(false,true,"已配对")] {
            precondition(DirectSession.labels(saved,other:false,linkVerified:wifi,usbConnected:usb).pair == expected)
        }
        for (usb,wifi,valid) in [(false,false,true),(false,true,true),(true,true,true),
                                 (true,false,true),(false,false,true),(true,false,true),
                                 (false,true,true),(false,true,false)] {
            var link = Link()
            link.usb = usb
            link.online = wifi
            link.token = valid ? "fixture" : ""
            links.send(link)
            RunLoop.main.run(until: Date().addingTimeInterval(0.15))
            let image = try bitmap(item.button?.image)
            let pixel = image.colorAt(x:image.pixelsWide/2,y:image.pixelsHigh/2)!.usingColorSpace(.deviceRGB)!
            precondition(image.colorAt(x:0,y:0)!.alphaComponent == 0)
            let expected = valid && (usb || wifi)
            precondition(expected ? pixel.greenComponent > pixel.redComponent : pixel.redComponent > pixel.greenComponent)
            print(link.title,expected ? "绿" : "红")
        }
    }

    static func bitmap(_ image:NSImage?) throws -> NSBitmapImageRep {
        guard let data = image?.tiffRepresentation, let rep = NSBitmapImageRep(data:data) else {
            throw CocoaError(.fileReadCorruptFile)
        }
        return rep
    }
}
