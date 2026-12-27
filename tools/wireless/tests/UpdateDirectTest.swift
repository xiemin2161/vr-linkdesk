import Foundation
import Network

@main struct UpdateDirectTest {
    static func main() async throws {
        let config = UpdateTransfer.configuration(direct:true,streaming:false,bounded:true)
        for key in ["HTTPEnable","HTTPSEnable","SOCKSEnable","ProxyAutoConfigEnable","ProxyAutoDiscoveryEnable"] {
            precondition((config.connectionProxyDictionary?[key] as? NSNumber)?.intValue == 0)
        }
        precondition(config.proxyConfigurations.isEmpty)
        precondition(config.timeoutIntervalForRequest < UpdateTransfer.configuration(direct:false,streaming:false).timeoutIntervalForRequest)
        var speed = UpdateTransfer.SpeedWindow(now:0,received:100)
        precondition(!speed.slow(now:7,received:100+1024))
        precondition(speed.slow(now:8,received:100+1024))
        precondition(!speed.slow(now:16,received:100+1024+8*128*1024))
        precondition(speed.slow(now:24,received:100+1024+9*128*1024))

        let url = URL(string:"https://release-assets.githubusercontent.com/asset")!
        func response(_ status:Int, _ fields:[String:String]) -> HTTPURLResponse {
            HTTPURLResponse(url:url,statusCode:status,httpVersion:"HTTP/1.1",headerFields:fields)!
        }
        let range = response(206,["Content-Range":"bytes 0-0/100", "Content-Length":"1"])
        precondition(UpdateTransfer.validRange(range,bytes:0..<1,total:100))
        precondition(!UpdateTransfer.validRange(range,bytes:1..<2,total:100))
        precondition(!UpdateTransfer.validRange(range,bytes:0..<1,total:101))
        let rangeSize = try UpdateTransfer.probedSize(range,limit:100)
        precondition(rangeSize == 100)
        let bodySize = try UpdateTransfer.probedSize(response(200,["Content-Length":"100"]),limit:100)
        precondition(bodySize == 100)
        precondition((try? UpdateTransfer.probedSize(range,limit:99)) == nil)
        let compressed = response(206,["Content-Range":"bytes 0-0/100","Content-Encoding":"gzip"])
        precondition(!UpdateTransfer.validRange(compressed,bytes:0..<1,total:100))
        precondition(!UpdateTransfer.validRange(response(200,["Content-Length":"100"]),bytes:0..<1,total:100))

        let releaseURL = URL(string:"https://github.com/xiemin2161/vr-linkdesk/releases/tag/v1.2.3")!
        let tag = try LinkDeskUpdate.releaseTag(releaseURL)
        precondition(tag == "1.2.3")
        for invalid in [
            "https://github.com/xiemin2161/vr-linkdesk/releases/tag/v1.2.3-rc1",
            "https://github.com/xiemin2161/vr-linkdesk/releases/tag/v1.2.3?extra=1",
            "https://github.com/another/vr-linkdesk/releases/tag/v1.2.3",
            "http://github.com/xiemin2161/vr-linkdesk/releases/tag/v1.2.3"
        ] { precondition((try? LinkDeskUpdate.releaseTag(URL(string:invalid)!)) == nil) }
        let name = "VR-LinkDesk-macOS-arm64-1.2.3.dmg"
        let delta = "VR-LinkDesk-macOS-arm64-from-1.2.2-to-1.2.3-Delta.zip"
        let sha = String(repeating:"a",count:64)
        let sums = Data("\(sha.uppercased())  \(name)\n".utf8)
        let digest = try LinkDeskUpdate.publishedDigest(sums,filename:name)
        precondition(digest == sha)
        let missing = try LinkDeskUpdate.publishedDigest(sums,filename:delta)
        precondition(missing == nil)
        precondition((try? LinkDeskUpdate.publishedDigest(sums+sums,filename:name)) == nil)
        let json = try JSONSerialization.data(withJSONObject:[
            "tag_name":"v1.2.3","draft":false,"prerelease":false,
            "assets":[
                ["name":name,"state":"uploaded","id":123,"browser_download_url":"https://github.com/xiemin2161/vr-linkdesk/releases/download/v1.2.3/\(name)","size":100,"digest":"sha256:"+sha],
                ["name":delta,"state":"uploaded","id":456,"browser_download_url":"https://github.com/xiemin2161/vr-linkdesk/releases/download/v1.2.3/\(delta)","size":50,"digest":"sha256:"+sha]
            ]
        ])
        let update = try LinkDeskUpdate.candidate(json,current:"1.2.2")!
        precondition(update.assetAPI?.absoluteString == "https://api.github.com/repos/xiemin2161/vr-linkdesk/releases/assets/456")
        precondition(update.fullUpdate.assetAPI?.absoluteString == "https://api.github.com/repos/xiemin2161/vr-linkdesk/releases/assets/123")

        let root = URL(fileURLWithPath:CommandLine.arguments[1],isDirectory:true)
        let part = root.appendingPathComponent("segment.part")
        let original = Data([0,1,2])
        try original.write(to:part)
        let output = try FileHandle(forUpdating:part)
        defer { try? output.close() }
        let segmentSize:Int64 = 4*1024*1024
        let total = segmentSize*4 + 13
        do {
            try await UpdateTransfer.segmented(limit:total,output:output,progress:{ _,_ in }) { bytes in
                if bytes.lowerBound >= 3+segmentSize*4 { throw URLError(.timedOut) }
                return Data(repeating:UInt8(bytes.lowerBound % 251),count:bytes.count)
            }
            preconditionFailure("failed segment unexpectedly completed")
        } catch is URLError {}
        let retained = try output.seekToEnd()
        precondition(retained == UInt64(3+segmentSize*4))
        try await UpdateTransfer.segmented(limit:total,output:output,progress:{ _,_ in }) { bytes in
            precondition(bytes.lowerBound == 3+segmentSize*4)
            return Data(repeating:UInt8(bytes.lowerBound % 251),count:bytes.count)
        }
        let bytes = try Data(contentsOf:part)
        precondition(bytes.prefix(3) == original && bytes.count == total)
        for index in stride(from:Int64(3),to:total,by:Int(segmentSize)) {
            precondition(bytes[Int(index)] == UInt8(index % 251))
            precondition(bytes[Int(min(total,index+segmentSize)-1)] == UInt8(index % 251))
        }
    }
}
