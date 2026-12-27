import Foundation

@main struct MacDeltaTest {
    static func main() throws {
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
    }
}
