import SwiftUI

struct InputSection: View {
    @ObservedObject var model:Model
    @ObservedObject var meter:LiveMeter
    @State private var spinning = false
    @State private var dragging = false
    private var selection:some View {
        HStack(spacing:10) {
            Text("输入设备").fixedSize()
            HStack(spacing:10) {
            DeskDropdown(title:model.selectedInput?.name ?? (model.inputLocked ? "等待设备重连" : "设备未连接"),
                         field:true,width:.infinity,choices:model.microphoneDevices.map { device in
                DeskDropdownChoice(title:device.name,selected:device.key == model.selectedMicrophoneID) {
                    model.selectedMicrophoneID = device.key
                }
            })
                .disabled(model.recoveringMicrophone || model.inputLocked || model.microphoneDevices.isEmpty)
                .accessibilityLabel("选择设备").help(model.inputLocked ? "请先解除锁定再选择其他设备" : "选择输入设备")
            let lockAction = model.inputLocked ? "解锁设备" : "锁定设备"
            Button { model.lockInput(!model.inputLocked) } label: {
                DeskLock(locked:model.inputLocked)
                    .frame(width:28,height:28).contentShape(Rectangle())
            }.buttonStyle(.plain).deskHover(tint:Color.black.opacity(0.06))
                .disabled(model.recoveringMicrophone || (!model.inputLocked && model.selectedInput == nil))
                .help(lockAction)
                .accessibilityLabel(lockAction)
            }.frame(maxWidth:.infinity,alignment:.leading)
            Button {
                spinning = true
                model.refreshMicrophoneDevices()
                DispatchQueue.main.asyncAfter(deadline:.now()+0.7) { spinning = false }
            } label: {
                if spinning {
                    TimelineView(.animation) { tick in UpdateRing().rotationEffect(.degrees(tick.date.timeIntervalSinceReferenceDate*510)) }
                } else { UpdateRing() }
            }.buttonStyle(DeskControlStyle(round:true)).disabled(spinning).help("刷新设备列表").accessibilityLabel("刷新设备列表")
            DeskAction(model.recoveringMicrophone && !model.restartingWand ? "设置中…" : "设为默认",
                       icon:"checkmark.circle",prominent:true) {
                model.recoverMicrophone()
            }
            .disabled(model.selectedInput == nil || model.recoveringMicrophone)
            .help("设为 Mac 默认输入设备并刷新音量")
        }
    }

    private var levels:some View {
        VStack(spacing:6) {
            HStack(spacing:10) {
                Text("输入音量").frame(width:74,alignment:.leading)
                Slider(value:Binding(get:{ model.microphoneVolume },set:model.setMicrophoneVolume),in:0...1,onEditingChanged:{
                    dragging = $0
                    model.setVolumeEditing($0)
                })
                .disabled(!model.volumeSupported || model.recoveringMicrophone).accessibilityLabel("输入音量")
                Text(model.volumeSupported ? "\(Int((model.microphoneVolume*100).rounded()))%" : "不可调")
                    .monospacedDigit().frame(width:46,alignment:.trailing)
                if model.inputMuted == true {
                    DeskAction("解除静音",icon:"mic.slash") { model.unmuteInput() }
                }
            }.frame(minHeight:DeskControlStyle.height)
            HStack(spacing:10) {
                Text("输入电平").frame(width:74,alignment:.leading)
                if !model.levelMonitoring || meter.unavailable || meter.power == nil {
                    Text(model.levelMonitorStatus).font(.callout).foregroundStyle(.secondary)
                        .frame(maxWidth:.infinity,alignment:.leading)
                } else {
                    HStack(spacing:4) {
                        ForEach(0..<20,id:\.self) { index in
                            Capsule().fill(Double(index) < (meter.power ?? 0)*20 && model.inputMuted != true
                                           ? Color.green : Color.secondary.opacity(0.24))
                                .frame(maxWidth:7).frame(height:14)
                        }
                    }.frame(maxWidth:.infinity,alignment:.leading).accessibilityElement(children:.ignore)
                        .accessibilityLabel("输入电平").accessibilityValue("\(Int((meter.power ?? 0)*100))%")
                }
            }
        }
    }

    var body:some View {
        VStack(alignment:.leading,spacing:8) {
            HStack {
                Label("Mac 音频输入设备",deskImage:"mic").font(.title3.bold())
                Spacer()
                Toggle("启用 Mac 音频输入设备",isOn:Binding(get:{model.audioInputEnabled},set:model.setAudioInputEnabled))
                    .labelsHidden().toggleStyle(.switch).controlSize(.small).fixedSize()
                    .disabled(model.recoveringMicrophone)
                    .help("开启后使用已保存的输入设备设置；关闭后停止音频后台功能。")
            }
            Text("如果 PICO 互联自动切换了麦克风，导致你的本地麦克风无法正常使用，可以开启此功能，并锁定常用的输入设备。")
                .font(.callout).foregroundStyle(.secondary).fixedSize(horizontal:false,vertical:true)
            if model.audioInputEnabled {
              VStack(alignment:.leading,spacing:8) {
                selection
                Divider()
                levels
                DeskSwitch(title:"监测输入电平",icon:"waveform",isOn:Binding(get:{model.levelMonitoring},set:model.setLevelMonitoring))
                    .help("监测所选输入设备。切换页面后继续监测，只读取电平，不保存声音。")
                Divider()
                DeskSwitch(title:"防止 PICO 互联静音并检查收音",icon:"checkmark.shield",isOn:$model.protectionOn)
                    .disabled(model.recoveringMicrophone)
                    .help("仅在确认 PICO 互联将所选麦克风静音后恢复输入，不会解除手动静音。")
                DeskSwitch(title:"PICO 静音恢复后重连魔杖电脑接收",icon:"link",isOn:$model.reconnectWandInStandby)
                    .disabled(!model.protectionOn || model.recoveringMicrophone)
                    .help("需要开启上方静音保护。仅在原接收已开启时尝试重连，需要辅助功能权限。")
                HStack {
                    Text("魔杖电脑接收").font(.headline)
                    Spacer()
                    DeskAction(model.restartingWand ? "正在重连…" : "重连魔杖电脑接收",icon:"arrow.clockwise") { model.restoreWand() }
                        .disabled(model.recoveringMicrophone)
                        .help("手动重连魔杖电脑接收，需要辅助功能权限。")
                }
              }
              .onChange(of:model.selectedMicrophoneID) { _,value in
                  UserDefaults.standard.set(value,forKey:"selectedMicrophoneID")
                  model.refreshMicrophoneMetrics()
              }
              .onReceive(NotificationCenter.default.publisher(for:NSApplication.didBecomeActiveNotification)) { _ in
                  model.refreshMicrophoneMetrics()
              }
              .onReceive(Timer.publish(every:0.6,on:.main,in:.common).autoconnect()) { _ in
                  model.refreshMicrophoneMetrics(includeVolume:!dragging && !model.recoveringMicrophone)
              }
            }
        }
        .onDisappear { model.setVolumeEditing(false) }
    }
}
