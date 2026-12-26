import Foundation
import AppKit

@main struct TaskRecordsTest {
    struct Legacy: Codable { let id:UUID, date:Date, name:String, result:String }

    static func main() throws {
        func audio(_ explicit:Bool?, _ locked:String? = nil, _ monitor:Bool = false,
                   _ protect:Bool = false, _ reconnect:Bool = false) -> Bool {
            AudioInputPolicy.enabled(explicit:explicit,lockedUID:locked,monitoring:monitor,
                                     protection:protect,reconnect:reconnect)
        }
        precondition(!audio(nil) && !audio(nil,""))
        precondition(audio(nil,"saved-device") && audio(nil,nil,true) && audio(nil,nil,false,true))
        precondition(audio(nil,nil,false,false,true) && audio(true))
        precondition(!audio(false,"saved-device",true,true,true))
        let legacy = Legacy(id:UUID(),date:Date(),name:"旧版安装记录",result:"安装成功")
        let old = try JSONDecoder().decode(Record.self,from:JSONEncoder().encode(legacy))
        precondition(old.recordCategory == "应用管理" && old.events == nil)
        precondition(old.logOutcome == "succeeded")
        for (message, outcome) in [("未完成","failed"), ("已取消","cancelled"), ("已卸载","succeeded")] {
            var record = old
            record.result = message
            precondition(record.logOutcome == outcome)
        }

        func event(_ id:String, _ stage:String, _ state:String, _ time:Double,
                   _ message:String = "检查完成。", _ terminal:Bool = false) -> TaskRecordEvent {
            TaskRecordEvent(id:String(repeating:id,count:32),taskId:String(repeating:"b",count:32),
                category:"连接与配对",task:"连接 Wi-Fi",stage:stage,state:state,code:"USB_CHECK",
                message:message,action:"",at:time,startedAt:100,elapsedMs:Int((time-100)*1000),terminal:terminal)
        }
        for state in ["running","cancelled","succeeded","failed"] {
            var record = old
            record.events = [event("a", "检查", state, 101, "检查完成。", state != "running")]
            precondition(record.logOutcome == state)
        }

        let start = event("a","开始","running",100,"正在检查。")
        let summary = "识别版本 101；调试服务 2；在线 1；型号 B3110；型号 QUEST3S；" + String(repeating:"设备 1；",count:60)
        func diagnostic(_ message:String, code:String = "USB_DIAGNOSTIC", stage:String = "USB 诊断",
                        state:String = "recorded") -> TaskRecordEvent {
            TaskRecordEvent(id:String(repeating:"e",count:32),taskId:start.taskId,category:"连接与配对",
                task:"刷新设备状态",stage:stage,state:state,code:code,message:message,action:"",
                at:101,startedAt:100,elapsedMs:1000,terminal:false)
        }
        for (code,stage) in [("USB_DIAGNOSTIC","USB 诊断"),("WIFI_DIAGNOSTIC","无线诊断"),
                             ("PAIR_DIAGNOSTIC","配对诊断"),("SETUP_DIAGNOSTIC","准备诊断"),
                             ("AUTO_DIAGNOSTIC","重连诊断")] {
            let row = diagnostic(summary,code:code,stage:stage)
            precondition(row.safe && row.diagnosticLine.hasSuffix(summary))
        }
        for text in [summary+"PB3110EXAMPLE",summary+"12345",summary+"192.168.1.2",summary+"B3110X",
                     summary+"A7H10EYE3",summary+"\n",summary+String(repeating:"字",count:1024),"不含版本"] {
            let row = diagnostic(text)
            precondition(!row.safe && !row.diagnosticLine.contains(text))
        }
        precondition(!diagnostic(summary,stage:"发现 USB").safe && !diagnostic(summary,state:"running").safe)
        precondition(!diagnostic(summary,code:"TASK_STARTED").safe)
        var observed:[Record] = []
        precondition(TaskRecordStore.merge([start,diagnostic(summary),event("f","结束","failed",102,"未确认目标",true)],into:&observed))
        let report = TaskRecordEvent.diagnosticText(observed[0].events!)
        precondition(report.hasPrefix("VR LinkDesk ") && report.contains(" · macOS\n"))
        precondition(report.contains(summary) && !report.contains("未确认目标"))
        precondition(observed[0].logOutcome == "failed" && observed[0].connectionTopic == "USB")
        let keys = ["在线 1","在线 2"].map { value in
            ConnectionLogStep(stage:"USB 诊断",state:"recorded",code:"USB_DIAGNOSTIC",
                              message:"识别版本 101；"+value,action:"").observationKey
        }
        precondition(keys[0] != keys[1])
        let autoKeys = ["是", "否"].map {
            ConnectionLogStep(stage:"重连诊断",state:"recorded",code:"AUTO_DIAGNOSTIC",
                message:"识别版本 101；正在退避 " + $0,action:"").observationKey
        }
        precondition(autoKeys[0] == autoKeys[1])
        var automatic = Record(id:UUID(),date:Date(),name:"设备连接状态",result:"已连接",category:"连接与配对")
        automatic.events = [diagnostic("已连接",code:"WIFI_CONNECTED",stage:"无线连接",state:"succeeded"),
                            diagnostic(summary,code:"AUTO_DIAGNOSTIC",stage:"重连诊断")]
        precondition(automatic.connectionTopic == "Wi-Fi")
        var failed = old
        var terminalFailure = event("c","结束","failed",102,"操作未完成。",true)
        terminalFailure = TaskRecordEvent(id:terminalFailure.id,taskId:terminalFailure.taskId,category:"连接与配对",
            task:"连接 Wi-Fi",stage:"结束",state:"failed",code:"TASK_FAILED",message:"操作未完成。",
            action:"请查看失败阶段。",at:102,startedAt:100,elapsedMs:2000,terminal:true)
        failed.events = [start,event("d","核验无线连接","failed",101,"服务暂不可达。"),terminalFailure]
        precondition(failed.failureSummary == "核验无线连接 · 服务暂不可达。")
        failed.events = [start,event("d","发现无线服务","running",101,"正在发现。"),terminalFailure]
        precondition(failed.failureSummary == "未完成 · 发现无线服务")
        let finish = event("c","完成","succeeded",102,"检查完成。",true)
        var tied:[Record] = []
        precondition(TaskRecordStore.merge([finish],into:&tied))
        precondition(TaskRecordStore.merge([event("a","阶段","running",102)],into:&tied))
        precondition(tied.count == 1 && tied[0].events?.last?.id == finish.id && tied[0].logOutcome == "succeeded")
        let manual = NativeTaskRecord(category:"连接与配对",title:"菜单 · 手动连接 Wi-Fi")
        precondition(manual.detail(finish) == nil)
        let resumed = TaskRecordEvent(id:finish.id,taskId:finish.taskId,category:"连接与配对",task:"自动重连",
            stage:"结束",state:"succeeded",code:"WIFI_AUTO_VERIFIED",message:"已连接。",
            action:"",at:102,startedAt:100,elapsedMs:2000,terminal:true)
        precondition(manual.detail(resumed)?.taskId == resumed.taskId && manual.detail(resumed)?.terminal == true)
        precondition(manual.detail(terminalFailure)?.terminal == false && manual.detail(start)?.taskId == manual.id)
        for (name,code,state,topic) in [
            ("设备连接状态","USB_QUERY_FAILED","failed","USB"),
            ("准备头显无线调试","WIFI_PREPARE","succeeded","配对"),
            ("偏好","HEADSET_WIRELESS_AUTO_PREFERENCE_ON__SAVED","succeeded","无线调试"),
            ("断开 Wi-Fi","AUTO_PAUSED","succeeded","Wi-Fi"),
            ("自动重连","WIFI_AUTO_WAITING","running","自动重连"),
            ("连接电脑","HEADSET_COMPLETED","succeeded","助手"),
            ("查看使用指引","HEADSET_COMPLETED","succeeded","")] {
            let row = TaskRecordEvent(id:finish.id,taskId:finish.taskId,category:"头显日志",task:name,
                stage:"阶段",state:state,code:code,message:"记录",action:"",at:102,startedAt:100,
                elapsedMs:2000,terminal:state != "running")
            var records:[Record] = []
            precondition(TaskRecordStore.merge([row],into:&records))
            precondition((records.first?.connectionTopic ?? "") == topic)
            precondition(row.diagnosticLine.contains(code) && row.diagnosticLine.hasSuffix("2000 毫秒"))
        }
        var history = [old]
        precondition(TaskRecordStore.merge([finish,start],into:&history))
        precondition(history.count == 2 && history[0].events?.map(\.id) == [start.id,finish.id])
        precondition(history[0].result == "检查完成。")
        precondition(!TaskRecordStore.merge([finish],into:&history) && history[0].events?.count == 2)
        precondition(!TaskRecordStore.merge([event("9","重复结束","failed",105,"迟到失败。",true)],into:&history))
        precondition(!TaskRecordStore.merge([event("8","重复阶段","running",109)],into:&history))
        precondition(history[0].logOutcome == "succeeded")
        let unsafe = event("d","阶段","failed",103,"地址 192.168.1.9 不可达。",true)
        precondition(!unsafe.safe && !TaskRecordStore.merge([unsafe],into:&history))
        let secret = event("e","阶段","failed",103,String(repeating:"f",count:64),true)
        precondition(!secret.safe)
        precondition(!event("f","阶段","failed",104,"硬件地址AA:BB:CC:DD:EE:FF。",true).safe)
        let blocked = TaskRecordEvent(id:String(repeating:"3",count:32),taskId:String(repeating:"4",count:32),
            category:"更新与设置",task:"更新应用",stage:"准备更新",state:"failed",code:"UPDATE_BLOCKED",
            message:"文件操作尚未结束。",action:"请等待当前操作结束后重试。",at:103,startedAt:100,elapsedMs:3000,terminal:true)
        var updateHistory:[Record] = []
        precondition(blocked.safe && TaskRecordStore.merge([blocked],into:&updateHistory))
        precondition(updateHistory[0].recordCategory == "更新与设置" && updateHistory[0].logOutcome == "failed")
        let encoded = try JSONEncoder().encode(history)
        let restored = try JSONDecoder().decode([Record].self,from:encoded)
        precondition(restored.count == 2 && restored[0].events?.count == 2)
        let png = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII="
        let app = RecordedApplication(package:"com.example.demo",name:"示例应用",icon:png)
        precondition(app.valid && !RecordedApplication(package:"bad/package",name:"示例",icon:png).valid)
        precondition(!RecordedApplication(package:"com.example.demo",name:"示例",icon:String(repeating:"A",count:65540)).valid)
        var oldApp = Record(id:UUID(),date:Date(),name:app.package,result:"卸载成功")
        oldApp.category = "应用管理"
        var records = [oldApp]
        precondition(TaskRecordStore.backfill(&records,from:[app]))
        precondition(records[0].application == app && records[0].result == "卸载成功")
        let saved = try JSONEncoder().encode(records)
        var reloaded = try JSONDecoder().decode([Record].self,from:saved)
        precondition(reloaded[0].application == app && !TaskRecordStore.backfill(&reloaded,from:[]))
        var unavailable = [Record(id:UUID(),date:Date(),name:"com.linkdesk.tourdemo",result:"卸载成功")]
        precondition(!TaskRecordStore.backfill(&unavailable,from:[app]) && unavailable[0].application == nil)
        var appEvent = TaskRecordEvent(id:String(repeating:"1",count:32),taskId:String(repeating:"2",count:32),
            category:"应用管理",task:"卸载应用",stage:"结束",state:"succeeded",code:"TASK_COMPLETED",
            message:"操作已完成。",action:"",at:101,startedAt:100,elapsedMs:1000,terminal:true)
        appEvent.application = app
        var appHistory = [oldApp]
        precondition(TaskRecordStore.merge([appEvent],into:&appHistory) && appHistory.count == 2)
        precondition(appHistory.allSatisfy { $0.application == app })
        let appReloaded = try JSONDecoder().decode([Record].self,from:JSONEncoder().encode(appHistory))
        precondition(appReloaded.allSatisfy { $0.application == app })
        let categoryWidth = TaskRecordsLayout.requiredCategoryWidth()
        precondition(categoryWidth <= TaskRecordsLayout.availableCategoryWidth,
                     "操作日志分类栏超出最小窗口宽度：需要 \(categoryWidth)，可用 \(TaskRecordsLayout.availableCategoryWidth)")
        print("Task records: legacy, merge, order, dedup and privacy checks passed.")
    }
}
