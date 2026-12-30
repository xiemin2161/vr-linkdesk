import Foundation

@main struct MacDeltaTest {
    actor Events {
        var items:[String] = []
        func add(_ item:String) { items.append(item) }
        func read() -> [String] { items }
    }

    static func main() async throws {
        func asset(_ name:String, _ size:Int, hash:String = String(repeating:"b",count:64)) -> [String:Any] {
            ["name":name,"state":"uploaded","size":size,"digest":"sha256:" + hash,
             "browser_download_url":"https://github.com/xiemin2161/vr-linkdesk/releases/download/v0.102.0/" + name]
        }
        let dmg = asset("VR-LinkDesk-macOS-arm64-0.102.0.dmg",120)
        let name = "VR-LinkDesk-macOS-arm64-from-0.101.3-to-0.102.0-Delta.zip"
        let delta = asset(name,10)
        func candidate(_ assets:[[String:Any]], current:String = "0.101.3") throws -> LinkDeskUpdate {
            let release = try JSONSerialization.data(withJSONObject:[
                "tag_name":"v0.102.0","draft":false,"prerelease":false,"assets":assets
            ])
            return try LinkDeskUpdate.candidate(release,current:current)!
        }
        let selected = try candidate([dmg,delta])
        precondition(selected.isDelta && selected.size == 10 && selected.url.lastPathComponent == name)
        precondition(!selected.fullUpdate.isDelta && selected.fullUpdate.size == 120)
        for assets in [[dmg], [dmg, delta, delta], [dmg, asset(name,121)], [dmg,asset(name,10,hash:"bad")]] {
            let fallback = try candidate(assets)
            precondition(!fallback.isDelta)
        }
        let wrongBase = try candidate([dmg,delta],current:"0.101.2")
        precondition(!wrongBase.isDelta)
        // Formal releases are ordered numerically and the very next release is mandatory.
        func release(_ version:String, from:String, draft:Bool = false, prerelease:Bool = false,
                     deltaHash:String = String(repeating:"a",count:64), includeDelta:Bool = true,
                     includeFull:Bool = true) -> [String:Any] {
            let fullName = "VR-LinkDesk-macOS-arm64-\(version).dmg"
            let patchName = "VR-LinkDesk-macOS-arm64-from-\(from)-to-\(version)-Delta.zip"
            func package(_ name:String, size:Int, hash:String) -> [String:Any] {
                ["name":name,"state":"uploaded","size":size,"digest":"sha256:" + hash,
                 "browser_download_url":"https://github.com/xiemin2161/vr-linkdesk/releases/download/v\(version)/" + name]
            }
            var assets:[[String:Any]] = []
            if includeFull { assets.append(package(fullName,size:120,hash:String(repeating:"b",count:64))) }
            if includeDelta { assets.append(package(patchName,size:10,hash:deltaHash)) }
            return ["tag_name":"v" + version,"draft":draft,"prerelease":prerelease,"body":"- Notes " + version,"assets":assets]
        }
        let r0 = release("0.110.0",from:"0.109.2")
        let r1 = release("0.110.1",from:"0.110.0")
        let r2 = release("0.110.2",from:"0.110.1")
        let excluded = [release("0.109.3",from:"0.109.2",draft:true),
                        release("0.109.4",from:"0.109.2",prerelease:true),
                        release("0.111.0",from:"0.110.2",prerelease:true)]
        func plan(_ releases:[[String:Any]],current:String) throws -> LinkDeskUpdate.Plan? {
            try LinkDeskUpdate.plan(JSONSerialization.data(withJSONObject:releases),current:current)
        }
        let unsorted = [r2,r0,r1] + excluded
        let chain = [("0.109.2","0.110.0"),("0.110.0","0.110.1"),("0.110.1","0.110.2")]
        for (current,next) in chain {
            let result = try plan(unsorted,current:current)!
            precondition(result.latestVersion == "0.110.2" && result.missingVersion == nil)
            let expected = chain.drop(while: { $0.0 != current })
            precondition(result.deltas.map(\.version) == expected.map { $0.1 })
            precondition(zip(result.deltas,expected).allSatisfy { update, pair in
                update.url.lastPathComponent == "VR-LinkDesk-macOS-arm64-from-\(pair.0)-to-\(pair.1)-Delta.zip"
            })
            precondition(result.deltaTotal == 10 * Int64(expected.count))
            precondition(result.full?.version == "0.110.2" && result.full?.isDelta == false)
            precondition(result.releaseNotes.first?.notes == "• Notes " + next && result.releaseNotes.last?.notes == "• Notes 0.110.2")
        }
        let upToDate = try plan(unsorted,current:"0.110.2")
        precondition(upToDate == nil)
        for missing in [release("0.110.0",from:"0.109.2",includeDelta:false),
                        release("0.110.0",from:"0.109.1"),
                        release("0.110.0",from:"0.109.2",deltaHash:"bad")] {
            let directLatestPatch = release("0.110.2",from:"0.109.2")
            let result = try plan([missing,r1,directLatestPatch],current:"0.109.2")!
            precondition(result.missingVersion == "0.110.0" && result.deltas.isEmpty && result.full?.version == "0.110.2")
        }
        let missingFull = try plan([r0,r1,release("0.110.2",from:"0.110.1",includeFull:false)],current:"0.109.2")!
        precondition(missingFull.deltas.isEmpty && missingFull.missingVersion == "0.110.2" && missingFull.full == nil)
        let missingMiddle = try plan([r0,release("0.110.1",from:"0.110.0",includeDelta:false),r2],current:"0.109.2")!
        precondition(missingMiddle.deltas.isEmpty && missingMiddle.missingVersion == "0.110.1" && missingMiddle.full?.version == "0.110.2")
        do {
            _ = try plan([r0,r0,r1],current:"0.109.2")
            preconditionFailure("duplicate releases must fail")
        } catch is UpdateError {}
        let fullName = "VR-LinkDesk-macOS-arm64-0.110.2.dmg"
        let fullDigest = String(repeating:"d",count:64)
        let tagURL = URL(string:"https://github.com/xiemin2161/vr-linkdesk/releases/tag/v0.110.2")!
        let fullOnly = try await LinkDeskUpdate.fallbackPlan(current:"0.109.2", latestTag:{ url in
            precondition(url.absoluteString == "https://github.com/xiemin2161/vr-linkdesk/releases/latest")
            return tagURL
        }, checksums:{ url in
            precondition(url.absoluteString == "https://github.com/xiemin2161/vr-linkdesk/releases/download/v0.110.2/SHA256SUMS.txt")
            return Data("\(fullDigest)  \(fullName)\n".utf8)
        }, probeSize:{ url in
            precondition(url.lastPathComponent == fullName)
            return 120
        })!
        precondition(fullOnly.latestVersion == "0.110.2" && fullOnly.missingVersion == nil && fullOnly.deltas.isEmpty)
        precondition(fullOnly.full?.digest == fullDigest && fullOnly.full?.isDelta == false && fullOnly.full?.size == 120)
        do {
            _ = try await LinkDeskUpdate.fallbackPlan(current:"0.109.2",latestTag:{ _ in tagURL },checksums:{ _ in Data() },probeSize:{ _ in
                preconditionFailure("missing digest must prevent selecting the full package")
            })
            preconditionFailure("missing digest must fail")
        } catch is UpdateError {}
        if CommandLine.arguments.count > 1 {
            let realData = try Data(contentsOf:URL(fileURLWithPath:CommandLine.arguments[1]))
            for (current,_) in chain {
                let result = try LinkDeskUpdate.plan(realData,current:current)!
                let expected = chain.drop(while: { $0.0 != current }).map { $0.1 }
                precondition(result.deltas.map(\.version) == expected && result.full?.version == "0.110.2")
                precondition(result.full?.isDelta == false)
                print(([current] + expected).joined(separator:" → "))
            }
            if CommandLine.arguments.count > 4 {
                let root = URL(fileURLWithPath:CommandLine.arguments[2],isDirectory:true)
                let base = URL(fileURLWithPath:CommandLine.arguments[3],isDirectory:true)
                let cache = URL(fileURLWithPath:CommandLine.arguments[4],isDirectory:true)
                let realPlan = try LinkDeskUpdate.plan(realData,current:"0.109.2")!
                let resources = base.appendingPathComponent("Contents/Resources")
                let identity = Process()
                let receipt = Pipe()
                identity.executableURL = URL(fileURLWithPath:"/usr/bin/codesign")
                identity.arguments = ["-dr","-",base.path]
                identity.standardOutput = receipt
                identity.standardError = receipt
                try identity.run()
                let identityData = receipt.fileHandleForReading.readDataToEndOfFile()
                identity.waitUntilExit()
                precondition(identity.terminationStatus == 0)
                let requirement = String(data:identityData,encoding:.utf8)!
                    .components(separatedBy:.newlines).first { $0.hasPrefix("designated => ") }!
                    .dropFirst("designated => ".count)
                let verify:@Sendable (LinkDeskUpdate,URL) throws -> Void = { step, app in
                    precondition(Bundle(url:app)?.object(forInfoDictionaryKey:"CFBundleShortVersionString") as? String == step.version)
                    let process = Process()
                    process.executableURL = URL(fileURLWithPath:"/usr/bin/codesign")
                    process.arguments = ["--verify","--deep","--strict","--all-architectures","-R=" + requirement,app.path]
                    try process.run()
                    process.waitUntilExit()
                    precondition(process.terminationStatus == 0)
                }
                let events = Events()
                let app = try await LinkDeskUpdate.stageDeltaChain(realPlan,source:base,resources:resources,directory:root,cache:cache,
                    progress: { received,total in
                        precondition(total == realPlan.deltaTotal && received >= 0 && received <= realPlan.deltaTotal)
                    },
                    report: { version, verified in await events.add("\(version) \(verified)") },verify:verify)
                precondition(Bundle(url:base)?.object(forInfoDictionaryKey:"CFBundleShortVersionString") as? String == "0.109.2")
                precondition(Bundle(url:app)?.object(forInfoDictionaryKey:"CFBundleShortVersionString") as? String == "0.110.2")
                let recorded = await events.read()
                precondition(recorded == chain.flatMap { ["\($0.1) false","\($0.1) true"] })
                print("signed staged app: \(app.path)")
                let stageItems = try FileManager.default.contentsOfDirectory(at:root,includingPropertiesForKeys:nil)
                precondition(stageItems.map(\.lastPathComponent) == [realPlan.latestVersion])
                let failed = root.appendingPathComponent("failed",isDirectory:true)
                try FileManager.default.createDirectory(at:failed,withIntermediateDirectories:false)
                let failedEvents = Events()
                do {
                    _ = try await LinkDeskUpdate.stageDeltaChain(realPlan,source:base,resources:resources,directory:failed,cache:cache,
                        progress:{ _,_ in },report:{ version, verified in
                            await failedEvents.add("\(version) \(verified)")
                        }) { step, app in
                            try verify(step,app)
                            if step.version == "0.110.1" { throw UpdateError("模拟签名验证失败") }
                        }
                    preconditionFailure("verification failure must stop chain")
                } catch let error as LinkDeskUpdate.DeltaFailure {
                    precondition(error.target == "0.110.1")
                }
                let failureRecorded = await failedEvents.read()
                precondition(failureRecorded == ["0.110.0 false","0.110.0 true","0.110.1 false"])
                precondition(!FileManager.default.fileExists(atPath:failed.appendingPathComponent("0.110.2").path))
                precondition(Bundle(url:base)?.object(forInfoDictionaryKey:"CFBundleShortVersionString") as? String == "0.109.2")
                print("failed intermediate checkpoint stops before the final release")

            }
        }
    }
}
