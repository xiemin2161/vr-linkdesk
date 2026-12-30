package com.picoforge.linkdesk.companion

import com.picoforge.linkdesk.companion.HeadsetOperation.Op.*
import com.picoforge.linkdesk.companion.HeadsetOperation.Step.*
import com.picoforge.linkdesk.companion.HeadsetOperation.record

import androidx.compose.runtime.*
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.rememberLazyListState
import androidx.compose.ui.text.style.TextOverflow
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import kotlinx.coroutines.delay
import androidx.compose.foundation.Image
import androidx.compose.foundation.Canvas
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.interaction.MutableInteractionSource
import androidx.compose.foundation.interaction.collectIsFocusedAsState
import androidx.compose.foundation.interaction.collectIsHoveredAsState
import androidx.compose.foundation.interaction.collectIsPressedAsState
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.selection.toggleable
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.BasicText
import androidx.compose.foundation.text.BasicTextField
import androidx.compose.foundation.verticalScroll
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.remember
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.ColorFilter
import androidx.compose.ui.graphics.drawscope.DrawScope
import androidx.compose.ui.graphics.drawscope.drawIntoCanvas
import androidx.compose.ui.graphics.nativeCanvas
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.res.painterResource
import androidx.compose.ui.semantics.LiveRegionMode
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.heading
import androidx.compose.ui.semantics.clearAndSetSemantics
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.liveRegion
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.semantics.stateDescription
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.IntOffset
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.pico.spatial.core.platform.SpatialBuild
import com.pico.spatial.ui.foundation.hover.RectangleShape
import com.pico.spatial.ui.foundation.hover.SpatialHoverEffectGroup
import com.pico.spatial.ui.foundation.hover.spatialHoverEffect
import com.pico.spatial.ui.foundation.hover.spatialHoverEffectGroup
import com.pico.spatial.ui.foundation.hover.tween as hoverTween
import com.pico.spatial.ui.foundation.layout.zOffset

private val Ink = Color(0xFF292E36)
private val Secondary = Color(0xFF656B72)
private val Blue = Color(0xFF0089FF)
private val Divider = Color(0xFFD4D6D9)
private val Disabled = Color(0xFF858B91)
private val ControlShape = RoundedCornerShape(8.dp)
private val LocalBlocked = compositionLocalOf { false }
private val LocalActionState = compositionLocalOf { ActionColors.NORMAL }

@Composable
private fun Modifier.actionSurface(shape: androidx.compose.ui.graphics.Shape, danger: Boolean = false): Modifier {
    val state = LocalActionState.current
    return background(Color(ActionColors.fill(danger, state)), shape)
        .border(1.dp, Color(ActionColors.border(danger, state)), shape)
}

@Composable
internal fun LinkDeskPanel(
    app: SpatialApplication,
    state: PanelState,
    notice: String?,
    toggleWireless: () -> Unit,
) {
    Box(Modifier.fillMaxSize().background(Color.White)) {
        val confirmation = app.confirmation
        val flow = state.flow
        val confirmClose = app.confirmClose && flow.ready && confirmation == null
        LaunchedEffect(flow.ready, confirmation) {
            if (!flow.ready || confirmation != null) app.finishClose(false)
        }
        val updatePrompt = app.updatePrompt
        val blocked = app.qualityOpen || confirmClose || confirmation != null || app.helpOpen || updatePrompt != null
        CompositionLocalProvider(LocalBlocked provides blocked) {
            Box(Modifier.fillMaxSize().then(if (blocked) Modifier.clearAndSetSemantics {} else Modifier)) {
                if (app.migrationOpen) PairingSelection(app)
                else if (app.editing != null) EditComputerName(app)
                else if (app.filesOpen) TransferPage(app)
                else Column(Modifier.fillMaxSize().verticalScroll(rememberScrollState(), enabled = !blocked).padding(horizontal = 18.dp, vertical = 10.dp)) {
                    Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(14.dp)) {
                        SpatialLogo()
                        // 版本行含 44 dp 的更新按钮，收紧留白但保留完整点击范围。
                        Column(verticalArrangement = Arrangement.spacedBy((-4).dp)) {
                            Label("VR LinkDesk 头显助手", 23, weight = FontWeight.SemiBold, modifier = Modifier.semantics { heading() })
                            Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(4.dp)) {
                                Label("版本 " + app.currentVersion, 13, Secondary)
                                UpdateButton(app.updateState, app::updateClicked)
                            }
                        }
                    }
                    HomeRule()
                    Row(verticalAlignment = Alignment.CenterVertically) {
                        Section("无线调试", R.drawable.line_wireless, compact = true)
                        HelpButton("无线调试") { app.explain("无线调试", if (flow.showGuide) flow.detail else WirelessSettings.INSTRUCTIONS) }
                        Spacer(Modifier.weight(1f))
                        ConnectionBadge(flow.badge)
                    }
                    Row(Modifier.fillMaxWidth().padding(top = 4.dp), verticalAlignment = Alignment.CenterVertically,
                        horizontalArrangement = Arrangement.spacedBy(10.dp)) {
                        DeviceGlyph(R.drawable.line_power)
                        Label(WirelessSettings.brief(flow), 15, Ink,
                            modifier = Modifier.weight(1f))
                        Box(Modifier.size(142.dp, 46.dp)) {
                            ActionButton(flow.actionLabel, R.drawable.line_power,
                                flow.actionEnabled, destructive = flow.ready,
                                action = {
                                    if (flow.ready) app.requestClose() else toggleWireless()
                                })
                        }
                    }
                    val canSetAutomatic = flow.supported
                    Row(Modifier.fillMaxWidth(), verticalAlignment = Alignment.CenterVertically,
                        horizontalArrangement = Arrangement.spacedBy(10.dp)) {
                        DeviceGlyph(R.drawable.connection_wifi)
                        Label("连上 Wi-Fi 时自动开启无线调试", 15, Ink)
                        HelpButton("自动开启无线调试") { app.explain("自动开启无线调试", WirelessSettings.AUTOMATIC_HINT) }
                        Spacer(Modifier.weight(1f))
                        LiftedControl(Modifier.size(48.dp).semantics { contentDescription = "连上 Wi-Fi 时自动开启无线调试" },
                            canSetAutomatic, state.automatic, onClick = {
                                val enabled = !state.automatic
                                app.changeWireless(WirelessSettings.automaticNotice(enabled)) {
                                    Wireless.setAutomatic(app, enabled)
                                }
                            }) { back, front ->
                            SwitchTrack(state.automatic, back, front)
                        }
                    }
                    HomeRule()
                    Row(verticalAlignment = Alignment.CenterVertically) {
                        Section("已配对电脑", R.drawable.line_computer, compact = true)
                        LiftedControl(Modifier.size(44.dp).semantics { contentDescription = "头显助手连接说明" },
                            true, onClick = app::openHelp) { back, front ->
                            RoundGlyph(R.drawable.line_question, back = back, front = front)
                        }
                    }
                    Spacer(Modifier.height(6.dp))
                    ComputerCard(state)
                    if (state.needsSelection) {
                        ActionButton("选择要保留的电脑", R.drawable.line_computer, action = app::openMigration)
                    }
                    HomeRule()
                    Row(Modifier.fillMaxWidth(), verticalAlignment = Alignment.CenterVertically,
                        horizontalArrangement = Arrangement.spacedBy(10.dp)) {
                        DeviceGlyph(R.drawable.line_recording)
                        Label("头显内录画质", 15)
                        HelpButton("头显内录画质") {
                            app.explain("头显内录画质", "请在已配对的电脑打开 VR LinkDesk，保持助手直连和 USB 或 Wi-Fi 调试连接。切换后请用头显系统录屏。4K 录制前先退出投屏和串流，避免系统降低画质。重启头显后需重新设置。")
                        }
                        Spacer(Modifier.weight(1f))
                        Box(Modifier.size(142.dp, 46.dp)) {
                            ActionButton(if (app.changingQuality) "切换中…" else "切换画质",
                                enabled = !app.changingQuality, action = app::openQuality)
                        }
                    }
                    HomeRule()
                    Row(Modifier.fillMaxWidth(), verticalAlignment = Alignment.CenterVertically,
                        horizontalArrangement = Arrangement.spacedBy(10.dp)) {
                        DeviceGlyph(R.drawable.line_folder)
                        Label("VR LinkDesk 文件夹", 15)
                        HelpButton("VR LinkDesk 文件夹") { app.explain("VR LinkDesk 文件夹", WirelessSettings.FILE_HINT) }
                        Spacer(Modifier.weight(1f))
                        Box(Modifier.size(142.dp, 46.dp)) { ActionButton("打开文件夹", action = app::openFiles) }
                    }
                }
            }
        }
        if (confirmation != null) PanelDialog(426) { PairPage(app, confirmation) }
        else if (confirmClose) PanelDialog(210) {
            Column(Modifier.fillMaxSize().padding(22.dp)) {
                Section("关闭无线调试？", R.drawable.line_power, compact = true)
                Spacer(Modifier.height(12.dp))
                Rule()
                Label("将断开 Wi-Fi 调试并暂停自动开启，保留配对。", 15,
                    modifier = Modifier.weight(1f).padding(top = 16.dp))
                Row(horizontalArrangement = Arrangement.spacedBy(12.dp)) {
                    Box(Modifier.weight(1f)) { ActionButton("取消") { app.finishClose(false) } }
                    Box(Modifier.weight(1f)) {
                        ActionButton("确认关闭", destructive = true, enabled = flow.actionEnabled) {
                            app.finishClose(app.state.flow.ready)
                            if (app.state.flow.ready) toggleWireless()
                        }
                    }
                }
            }
        } else if (updatePrompt != null) PanelDialog(250) {
            Column(Modifier.fillMaxSize().padding(22.dp)) {
                Section("软件更新", R.drawable.line_folder, compact = true)
                Spacer(Modifier.height(12.dp))
                Rule()
                Label(updatePrompt.message, 15, modifier = Modifier.weight(1f).padding(top = 12.dp))
                Row(horizontalArrangement = Arrangement.spacedBy(12.dp)) {
                    Box(Modifier.weight(1f)) { ActionButton("取消") { app.finishUpdate(null) } }
                    Box(Modifier.weight(1f)) {
                        ActionButton("全量更新") { app.finishUpdate(updatePrompt.full) }
                    }
                }
            }
        } else if (app.qualityOpen) PanelDialog(278) {
            Column(Modifier.fillMaxSize().padding(22.dp), verticalArrangement = Arrangement.spacedBy(12.dp)) {
                Section("头显内录画质", R.drawable.line_recording, compact = true)
                Rule()
                Column(Modifier.weight(1f).verticalScroll(rememberScrollState())) {
                    Label("2K   2560 × 1440        4K   3840 × 2160", 15, weight = FontWeight.Medium)
                    Spacer(Modifier.height(10.dp))
                    Label("请先停止录屏、投屏和串流，保持电脑连接。选择后立即切换，系统界面可能短暂重启。头显重启后需重新设置。", 15, Secondary)
                }
                Row(horizontalArrangement = Arrangement.spacedBy(12.dp)) {
                    Box(Modifier.weight(1f)) { ActionButton("取消", action = app::closeQuality) }
                    Box(Modifier.weight(1f)) { ActionButton("切换 2K") { app.applyQuality("2K") } }
                    Box(Modifier.weight(1f)) { ActionButton("切换 4K") { app.applyQuality("4K") } }
                }
            }
        } else if (app.helpOpen) PanelDialog(306) { AssistantGuide(app, app::closeHelp) }

        if (notice != null) {
            Box(
                Modifier.align(Alignment.TopEnd).padding(12.dp).widthIn(max = 340.dp)
                    .zOffset { 51.dp.toPx() }
                    .background(Color(0xFF243648), RoundedCornerShape(10.dp))
                    .semantics { liveRegion = LiveRegionMode.Polite }
                    .padding(horizontal = 16.dp, vertical = 12.dp),
            ) {
                Label(notice, 15, Color.White)
            }
        }
    }
}

@Composable
private fun PanelDialog(height: Int, content: @Composable () -> Unit) {
    val shape = RoundedCornerShape(16.dp)
    Box(Modifier.fillMaxSize().zOffset { 6.dp.toPx() }.background(Color(0x55000000))
        .clickable(remember { MutableInteractionSource() }, null) {},
        contentAlignment = Alignment.Center) {
        Box(Modifier.padding(16.dp).widthIn(max = 480.dp).fillMaxWidth().height(height.dp)
            .background(Color.White, shape).border(1.dp, Divider, shape)) { content() }
    }
}

@Composable
private fun HelpButton(title: String, action: () -> Unit) {
    LiftedControl(Modifier.size(44.dp).semantics { contentDescription = title + "说明" },
        true, onClick = action) { back, front ->
        RoundGlyph(R.drawable.line_question, back = back, front = front)
    }
}

@Composable
private fun AssistantGuide(app: SpatialApplication, close: () -> Unit) {
    val topic = app.helpTopic
    Column(Modifier.fillMaxSize().padding(24.dp)) {
        Section(topic?.first ?: "头显助手使用指引", R.drawable.connection_assistant)
        Rule()
        Column(Modifier.weight(1f).verticalScroll(rememberScrollState()).padding(vertical = 18.dp),
            verticalArrangement = Arrangement.spacedBy(12.dp)) {
            if (topic != null) {
                Label(topic.second, 15)
                return@Column
            }
            Label(WirelessSettings.COMPUTER_HINT, 15)
        }
        if (topic == null) app.state.computer?.let { computer ->
            if (computer.status == "已断开") {
                ActionButton("恢复助手连接") { app.toggleDirect(computer.peer) }
            }
            if (computer.status != "已连接") {
                ActionButton("移除离线电脑") { app.offerRemoval(computer.peer) }
            }
        }
        ActionButton("知道了", action = close)
    }
}

@Composable
private fun Section(title: String, icon: Int, compact: Boolean = false) {
    Row(
        if (compact) Modifier else Modifier.padding(top = 22.dp, bottom = 15.dp),
        verticalAlignment = Alignment.CenterVertically,
        horizontalArrangement = Arrangement.spacedBy(11.dp),
    ) {
        Box(Modifier.size(32.dp)) { RoundGlyph(icon) }
        Label(title, 19, weight = FontWeight.SemiBold, modifier = Modifier.semantics { heading() })
    }
}

@Composable
private fun HomeRule() {
    Box(Modifier.padding(vertical = 14.dp)) { Rule() }
}

@Composable
private fun ConnectionBadge(value: String) {
    val badge = WirelessSettings.badge(value)
    Label(value, 13, Color(badge.ink), FontWeight.Medium,
        Modifier.background(Color(badge.fill), RoundedCornerShape(6.dp)).padding(horizontal = 9.dp, vertical = 4.dp))
}

@Composable
private fun SwitchTrack(checked: Boolean, back: Modifier, front: Modifier) {
    Box(back.size(48.dp, 27.dp).background(if (checked) Blue else Color(0xFFB7BDC4), CircleShape))
    Box(
        front.size(48.dp, 27.dp).padding(2.dp),
        contentAlignment = if (checked) Alignment.CenterEnd else Alignment.CenterStart,
    ) {
        Box(Modifier.size(23.dp).background(Color.White, CircleShape))
    }
}

@Composable
private fun ActionButton(title: String, icon: Int? = null, enabled: Boolean = true,
                         destructive: Boolean = icon == R.drawable.link_broken || icon == R.drawable.trash, action: () -> Unit) {
    LiftedControl(Modifier.fillMaxWidth().height(46.dp), enabled, onClick = action) { back, front ->
        val ink = Color(ActionColors.ink(destructive, LocalActionState.current))
        Box(back.fillMaxSize().actionSurface(ControlShape, destructive))
        Row(
            front.fillMaxSize(),
            verticalAlignment = Alignment.CenterVertically,
            horizontalArrangement = Arrangement.spacedBy(8.dp, Alignment.CenterHorizontally),
        ) {
            if (icon != null) ControlGlyph(icon, ink)
            Label(title, 15, ink, FontWeight.Medium)
        }
    }
}

@Composable
private fun Rule() {
    Box(Modifier.fillMaxWidth().height(1.dp).background(Divider))
}

@Composable
private fun Label(
    value: String,
    size: Int,
    color: Color = Ink,
    weight: FontWeight = FontWeight.Normal,
    modifier: Modifier = Modifier,
) {
    BasicText(value, modifier, TextStyle(color = color, fontSize = size.sp, fontWeight = weight))
}

@Composable
private fun UpdateButton(update: UpdateState, onClick: () -> Unit) {
    val context = LocalContext.current
    val glyph = remember(context) { UpdateGlyph(context) }
    val frame = remember { mutableStateOf(android.os.SystemClock.uptimeMillis()) }
    LaunchedEffect(update.busy) {
        if (update.busy) while (true) withFrameNanos { frame.value = android.os.SystemClock.uptimeMillis() }
    }
    val disk: DrawScope.(Int) -> Unit = { colorState ->
        val now = if (update.busy && update.progress < 0) frame.value else update.startedAt
        drawIntoCanvas {
            glyph.drawSpatialDisk(it.nativeCanvas, size.minDimension, update.busy,
                update.startedAt, now, update.progress, colorState)
        }
    }
    val symbol: DrawScope.() -> Unit = {
        val now = if (update.downloading) frame.value else update.startedAt
        drawIntoCanvas {
            glyph.drawSpatialSymbol(it.nativeCanvas, size.minDimension, update.available,
                update.downloading, update.startedAt, now)
        }
    }
    LiftedControl(
        Modifier.size(44.dp).semantics { contentDescription = update.description },
        enabled = !update.busy,
        keepRaised = update.downloading,
        onClick = onClick,
        flatContent = { plane ->
            val colorState = if (update.busy) ActionColors.NORMAL else LocalActionState.current
            Canvas(plane.size(32.dp)) {
                disk(colorState)
                symbol()
            }
        },
    ) { back, front ->
        val colorState = if (update.busy) ActionColors.NORMAL else LocalActionState.current
        Canvas(back.size(32.dp)) { disk(colorState) }
        Canvas(front.size(32.dp), onDraw = symbol)
    }
}

@Composable
private fun RoundGlyph(icon: Int, enabled: Boolean = true, danger: Boolean = false,
                       back: Modifier = Modifier, front: Modifier = Modifier) {
    val state = if (enabled) LocalActionState.current else ActionColors.DISABLED
    val ink = Color(ActionColors.ink(danger, state))
    Box(back.size(32.dp).actionSurface(CircleShape, danger))
    Box(front.size(32.dp), contentAlignment = Alignment.Center) {
        ControlGlyph(icon, ink)
    }
}

@Composable
private fun ControlGlyph(icon: Int, ink: Color) {
    // Match the painted long edge, accounting for the insets of each 24-unit vector.
    val extent = when (icon) {
        R.drawable.line_computer, R.drawable.line_wireless, R.drawable.line_folder, R.drawable.link_broken -> 22f
        R.drawable.line_power -> 21f
        R.drawable.edit_name, R.drawable.line_link, R.drawable.line_question -> 20f
        else -> 22f
    }
    Box(Modifier.size(24.dp), contentAlignment = Alignment.Center) {
        Image(painterResource(icon), null, Modifier.size((20f * 24f / extent).dp), colorFilter = ColorFilter.tint(ink))
    }
}

@Composable
private fun LiftedControl(
    modifier: Modifier,
    enabled: Boolean,
    checked: Boolean? = null,
    keepRaised: Boolean = false,
    onClick: () -> Unit,
    flatContent: (@Composable (Modifier) -> Unit)? = null,
    content: @Composable (Modifier, Modifier) -> Unit,
) {
    // A disabled hit target alone leaves the native gaze responders alive.
    // Remove both spatial poses, including the update icon, behind a modal.
    if (LocalBlocked.current) {
        val resting = if (!enabled && !keepRaised) ActionColors.DISABLED else ActionColors.NORMAL
        CompositionLocalProvider(LocalActionState provides resting) {
            Box(modifier, contentAlignment = Alignment.Center) {
                if (flatContent != null) flatContent(Modifier) else content(Modifier, Modifier)
            }
        }
        return
    }
    val interactive = enabled
    val input = remember { MutableInteractionSource() }
    val spatial = remember { SpatialBuild.isSpatialPlatform() }
    val group = remember { SpatialHoverEffectGroup.obtain() }
    val focused by input.collectIsFocusedAsState()
    val hovered by input.collectIsHoveredAsState()
    val pressed by input.collectIsPressedAsState()
    val forceRaised = interactive && (focused || hovered || pressed)
    val trigger = remember(group, flatContent != null) {
        if (flatContent == null) group else group.behavior(SpatialHoverEffectGroup.Behavior.Trigger)
    }
    val target = if (interactive && spatial) modifier.spatialHoverEffectGroup(trigger)
        .spatialHoverEffect { clipShape(ControlShape, it.size) } else modifier
    val action = if (checked == null) {
        target.clickable(input, null, interactive, role = Role.Button, onClick = onClick)
    } else {
        target.toggleable(checked, input, null, interactive, Role.Switch) { onClick() }
    }
    Box(action, contentAlignment = Alignment.Center) {
        val frontDepth = if (checked != null) 44 else 37
        val actionState = when {
            !enabled && !keepRaised -> ActionColors.DISABLED
            pressed -> ActionColors.PRESSED
            focused || hovered -> ActionColors.HOVERED
            else -> ActionColors.NORMAL
        }
        CompositionLocalProvider(LocalActionState provides actionState) {
            if (keepRaised && spatial) content(controlPlane(20), controlPlane(frontDepth))
            else if (flatContent == null) RaisedPlanes(enabled && spatial, group, forceRaised, frontDepth, content)
            else if (!enabled || !spatial) flatContent(Modifier)
            else {
                val responder = remember(group) { group.behavior(SpatialHoverEffectGroup.Behavior.Responder) }
                flatContent(updatePlane(0, responder))
                content(updatePlane(20, responder), updatePlane(frontDepth, responder))
            }
        }
    }
}

private fun controlPlane(depth: Int): Modifier = if (depth == 0) Modifier
    else Modifier.zOffset { depth.dp.toPx() }.clearAndSetSemantics {}

// Clip each depth on the same native gaze signal. A clipped pose cannot leave
// translucent copies behind, even when the panel is viewed from the side.
private fun updatePlane(depth: Int, group: SpatialHoverEffectGroup): Modifier =
    controlPlane(depth).spatialHoverEffectGroup(group).spatialHoverEffect { state ->
        val visible = state.isActive == (depth > 0)
        animation(hoverTween(durationMillis = 1, delayMillis = 0)) {
            clipShape(RectangleShape, state.size,
                if (visible) IntOffset.Zero else IntOffset(2 * state.size.width, 0))
        }
    }

// The stationary hit target controls both poses. No cross-fade: at an oblique
// angle the two projections can be far enough apart to look like two controls.
@Composable
private fun RaisedPlanes(spatial: Boolean, group: SpatialHoverEffectGroup, focused: Boolean,
                         frontDepth: Int, layers: @Composable (Modifier, Modifier) -> Unit) {
    if (!spatial) {
        layers(Modifier, Modifier)
        return
    }
    val responder = remember(group) { group.behavior(SpatialHoverEffectGroup.Behavior.Responder) }
    fun plane(depth: Int): Modifier {
        return controlPlane(depth).spatialHoverEffectGroup(responder).spatialHoverEffect { state ->
            animation(hoverTween(durationMillis = 0, delayMillis = 0)) {
                alpha(if ((focused || state.isActive) == (depth > 0)) 1f else 0f)
            }
        }
    }
    layers(plane(0), plane(0))
    layers(plane(20), plane(frontDepth))
}

@Composable
private fun FileIcon(icon: Int, title: String, name: String, click: () -> Unit) {
    val danger = icon == R.drawable.trash
    LiftedControl(Modifier.size(46.dp).semantics { contentDescription = "$title $name" }, true, onClick = click) { back, front ->
        RoundGlyph(icon, danger = danger, back = back, front = front)
    }
}

internal fun fileOperation(action: String) = when (action) {
    "安装" -> FILE_INSTALL
    "删除" -> FILE_DELETE
    else -> FILE_DETAILS
}

@Composable
private fun TransferPage(app: SpatialApplication) {
    val scroll = rememberLazyListState()
    var files by remember { mutableStateOf<List<TransferFolder.Entry>?>(null) }
    var failed by remember { mutableStateOf(false) }
    var revision by remember { mutableStateOf(0) }
    val selected = app.selected
    var firstRead by remember { mutableStateOf(true) }
    LaunchedEffect(revision, selected) {
        while (selected == null) {
            val read = withContext(Dispatchers.IO) { runCatching { TransferFolder(app).entries() } }
            if (firstRead || failed != read.isFailure) {
                record(FILE_LIST, if (read.isFailure) FAILED else COMPLETED)
                firstRead = false
            }
            failed = read.isFailure
            files = read.getOrNull()
            delay(3000)
        }
    }
    val covered = LocalBlocked.current
    CompositionLocalProvider(LocalBlocked provides (covered || selected != null)) {
        Column(Modifier.fillMaxSize().padding(24.dp)
            .then(if (selected != null) Modifier.clearAndSetSemantics {} else Modifier)) {
            Section("VR LinkDesk", R.drawable.line_folder)
            Label("内部存储 / Android / media / " + app.packageName + " / VR LinkDesk", 13, Secondary)
            Spacer(Modifier.height(14.dp))
            Rule()
            val entries = files
            if (entries.isNullOrEmpty()) {
                Box(Modifier.fillMaxWidth().weight(1f), contentAlignment = Alignment.Center) {
                    Label(when {
                        failed -> "读取失败，正在重试…"
                        entries == null -> "正在读取文件…"
                        else -> "暂无文件。请在电脑端打开「文件管理 → VR LinkDesk 文件夹」，拖入文件即可上传。"
                    }, 15, Secondary)
                }
            } else {
                LazyColumn(Modifier.fillMaxWidth().weight(1f), state = scroll, userScrollEnabled = !LocalBlocked.current) {
                    items(entries.size, key = { entries[it].id }) { index ->
                        val file = entries[index]
                        val apk = file.name.endsWith(".apk", ignoreCase = true)
                        fun select(action: String) {
                            app.fileAction = action
                            app.selected = file
                            record(fileOperation(action), if (action == "安装") REQUESTED else OPENED)
                        }
                        Row(Modifier.fillMaxWidth().padding(vertical = 12.dp), verticalAlignment = Alignment.CenterVertically) {
                            Column(Modifier.weight(1f), verticalArrangement = Arrangement.spacedBy(5.dp)) {
                                BasicText(file.name, style = TextStyle(color = Ink, fontSize = 16.sp),
                                    maxLines = 2, overflow = TextOverflow.Ellipsis)
                                Label(android.text.format.Formatter.formatFileSize(app, file.size), 13, Secondary)
                            }
                            if (apk) FileIcon(R.drawable.install, "安装", file.name) { select("安装") }
                            FileIcon(R.drawable.info, "详情", file.name) { select("详情") }
                            FileIcon(R.drawable.trash, "删除", file.name) { select("删除") }
                        }
                        Rule()
                    }
                }
            }
            Spacer(Modifier.height(16.dp))
            ActionButton("返回", action = app::backFromFiles)
        }
    }
    if (selected != null && !covered) PanelDialog(426) {
        Column(Modifier.fillMaxSize().padding(24.dp)) {
            val action = app.fileAction
            Section(when(action) { "删除" -> "删除文件？"; "安装" -> "安装应用？"; else -> "文件详情" }, R.drawable.doc)
            Rule()
            Column(Modifier.weight(1f).verticalScroll(rememberScrollState()).padding(vertical = 20.dp),
                   verticalArrangement = Arrangement.spacedBy(14.dp)) {
                Label(selected.name, 17, weight = FontWeight.Medium)
                Label(android.text.format.Formatter.formatFileSize(app, selected.size), 15, Secondary)
                Label("内部存储 / Android / media / " + app.packageName + " / VR LinkDesk", 14, Secondary)
                if (action == "删除") Label("将从头显永久删除此文件，无法撤销。电脑上的副本会保留。", 15, Color(0xFFB72323))
                if (action == "安装") Label("请确认来源可信。下一步需在系统安装界面确认。", 15, Secondary)
            }
            if (action != "详情") {
                ActionButton(if (action == "删除") "确认删除" else "继续安装",
                    destructive = action == "删除") {
                    if (app.selected === selected) {
                        record(fileOperation(action), APPROVED)
                        if (action == "删除") {
                            try {
                                selected.remove(app)
                                files = files?.filterNot { it.id == selected.id }
                                record(FILE_DELETE, COMPLETED)
                                app.showNotice("文件已删除")
                            } catch (e: Exception) {
                                record(FILE_DELETE, FAILED)
                                app.showNotice("删除失败，请检查文件是否已变化。")
                            }
                            revision++
                        } else {
                            val install = app.install
                            if (install == null) record(FILE_INSTALL, FAILED) else install(selected)
                        }
                        app.selected = null
                    }
                }
                Spacer(Modifier.height(12.dp))
            }
            ActionButton("返回列表", action = app::backFromFiles)
        }
    }
}

@Composable
private fun DeviceGlyph(icon: Int) {
    Image(painterResource(icon), null, Modifier.size(18.dp), colorFilter = ColorFilter.tint(Ink))
}

@Composable
private fun ConnectionRow(icon: Int, title: String, status: String) {
    Row(Modifier.fillMaxWidth(), verticalAlignment = Alignment.CenterVertically,
        horizontalArrangement = Arrangement.spacedBy(8.dp)) {
        DeviceGlyph(icon)
        Label(title, 15, Ink, modifier = Modifier.weight(1f))
        Box(Modifier.width(76.dp), contentAlignment = Alignment.Center) { ConnectionBadge(status) }
    }
}

@Composable
private fun ComputerCard(state: PanelState) {
    val computer = state.computer
    Column(Modifier.fillMaxWidth().background(Color(0xFFF3F6FA), RoundedCornerShape(14.dp)).padding(horizontal = 10.dp, vertical = 6.dp),
        verticalArrangement = Arrangement.spacedBy(4.dp)) {
        Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(8.dp)) {
            val system = computer?.system.orEmpty()
            val (icon, badge) = when (system) {
                "Windows" -> R.drawable.system_windows to Color(0xFF0068DA)
                "macOS" -> R.drawable.system_apple to Color(0xFF272A30)
                else -> R.drawable.line_computer to Color(0xFF56677E)
            }
            LayeredLogo(Modifier.size(32.dp), system.ifBlank { "电脑" }) { back, front ->
                Box(back.background(badge, CircleShape))
                Box(front, contentAlignment = Alignment.Center) {
                    Image(painterResource(icon), null, Modifier.size(20.dp), colorFilter = ColorFilter.tint(Color.White))
                }
            }
            BasicText(computer?.name?.ifBlank { "等待电脑上报名称" } ?: "请在电脑上用 USB 配对",
                Modifier.weight(1f, fill = false), TextStyle(color = Ink, fontSize = 17.sp, fontWeight = FontWeight.SemiBold),
                maxLines = 1, overflow = TextOverflow.Ellipsis)
            if (computer != null) AddressTag(computer.peer)
        }
        ConnectionRow(R.drawable.connection_usb, "USB 连接", if (computer == null) "待核验" else if (computer.usb) "已连接" else "未连接")
        ConnectionRow(R.drawable.connection_pair, "电脑与头显配对", if (computer == null) "未配对" else "已配对")
        ConnectionRow(R.drawable.connection_wifi, "Wi-Fi 连接", if (state.enabled && computer?.wireless == true) "已连接" else "未连接")
        ConnectionRow(R.drawable.connection_assistant, "头显助手连接", when (val status = computer?.status) {
            null, "已断开" -> "未连接"
            "等待连接" -> "等待重连"
            else -> status
        })
    }
}

@Composable
private fun AddressTag(peer: Pairing) {
    Label("IP  " + peer.host, 13, Color(0xFF405676), FontWeight.Medium,
        Modifier.background(Color(0xFFE1E9F5), RoundedCornerShape(6.dp)).padding(horizontal = 8.dp, vertical = 3.dp))
}

@Composable
private fun EditComputerName(app: SpatialApplication) {
    val peer = app.editing ?: return
    Column(Modifier.fillMaxSize().verticalScroll(rememberScrollState(), enabled = !LocalBlocked.current).padding(28.dp),
        verticalArrangement = Arrangement.spacedBy(16.dp)) {
        Section("编辑电脑名称", R.drawable.edit_name)
        AddressTag(peer)
        Label("此名称只在这台头显上显示，最多 64 个字符。", 15, Secondary)
        BasicTextField(
            enabled = !LocalBlocked.current,
            value = app.draftName,
            onValueChange = { if (it.codePointCount(0, it.length) <= 64) app.draftName = it },
            singleLine = true,
            textStyle = TextStyle(color = Ink, fontSize = 17.sp),
            modifier = Modifier.fillMaxWidth().background(Color(0xFFF3F6FA), ControlShape)
                .padding(16.dp).semantics { contentDescription = "电脑名称" },
            decorationBox = { input ->
                Box {
                    if (app.draftName.isEmpty()) Label("输入电脑名称", 17, Secondary)
                    input()
                }
            },
        )
        ActionButton("保存", R.drawable.edit_name, app.draftName.isNotBlank()) {
            app.saveName(peer, app.draftName.trim())
        }
        ActionButton("恢复默认名称", R.drawable.refresh, peer.hasAlias(app)) { app.saveName(peer, "") }
        ActionButton("取消", action = app::cancelName)
    }
}

@Composable
private fun PairingSelection(app: SpatialApplication) {
    Column(Modifier.fillMaxSize().padding(28.dp)) {
        Section("选择要保留的电脑", R.drawable.line_computer)
        Rule()
        Column(Modifier.weight(1f).verticalScroll(rememberScrollState(), enabled = !LocalBlocked.current).padding(vertical = 20.dp),
            verticalArrangement = Arrangement.spacedBy(12.dp)) {
            Label("这台头显有旧版配对记录。请选择一台电脑继续配对。", 16, Secondary)
            app.migrationPeers.forEach { peer ->
                val name = peer.displayName(app).ifBlank { peer.label() }
                ActionButton("选择 $name", R.drawable.line_computer) { app.offerKeep(peer) }
                AddressTag(peer)
            }
        }
        ActionButton("返回", action = { app.closeMigration() })
    }
}

@Composable
private fun PairPage(app: SpatialApplication, confirmation: PairingConfirmation) {
    val keeping = confirmation.action == PairingAction.KEEP
    val removing = confirmation.action == PairingAction.REMOVE
    val pending = confirmation.peer
    val replacing = confirmation.action == PairingAction.PAIR && pending.replacesCurrent(app)
    Column(Modifier.fillMaxSize().padding(28.dp)) {
        Section(when {
            keeping -> "保留这台电脑？"
            removing -> "解除电脑配对？"
            replacing -> "解除上一台电脑并配对？"
            else -> "允许电脑连接？"
        }, if (removing) R.drawable.link_broken else R.drawable.line_computer)
        Rule()
        Column(Modifier.weight(1f).verticalScroll(rememberScrollState()).padding(vertical = 20.dp),
            verticalArrangement = Arrangement.spacedBy(16.dp)) {
            Label(pending.displayName(app).ifBlank { "等待电脑上报名称" }, 17, weight = FontWeight.Medium)
            AddressTag(pending)
            Label(when {
                keeping -> "确认后会解除其余电脑的配对，头显上的文件会保留。"
                removing -> "停止本机自动重连。这台电脑将失去文件访问权限，头显文件会保留。"
                replacing -> "确认后会解除头显与上一台电脑的配对，再与这台电脑配对。上一台电脑将失去访问权限，头显文件会保留。"
                else -> "配对后，这台电脑将获得 VR LinkDesk 文件夹的读写权限。"
            }, 16)
            if (removing) Label("再次使用互传需要通过 USB 重新配对。", 15, Secondary)
        }
        ActionButton(when {
            keeping -> "确认保留"
            removing -> "解除配对"
            replacing -> "解除并配对"
            else -> "同意配对"
        }, destructive = keeping || removing) {
            app.confirmPairing(confirmation)
        }
        Spacer(Modifier.height(12.dp))
        ActionButton(when {
            keeping -> "返回选择"
            removing -> "取消"
            else -> "拒绝"
        }) { app.cancelConfirmation(confirmation, rejected = true) }
    }
}

// Separate compositor planes keep the lenses in front of the gradient during gaze.
@Composable
private fun SpatialLogo() {
    LayeredLogo(Modifier.size(64.dp), "VR LinkDesk") { back, front ->
        Box(back) {
            Image(painterResource(R.drawable.icon_3d_layer_0), null, Modifier.matchParentSize())
            Image(painterResource(R.drawable.icon_3d_layer_1), null, Modifier.matchParentSize())
        }
        Image(painterResource(R.drawable.icon_3d_layer_2), null, front)
    }
}

@Composable
private fun LayeredLogo(modifier: Modifier, description: String, layers: @Composable (Modifier, Modifier) -> Unit) {
    val spatial = remember { SpatialBuild.isSpatialPlatform() }
    val group = remember { SpatialHoverEffectGroup.obtain() }
    if (LocalBlocked.current) {
        Box(modifier) { layers(Modifier.matchParentSize(), Modifier.matchParentSize()) }
        return
    }
    val target = modifier.semantics { contentDescription = description }
    Box(if (spatial) target.spatialHoverEffectGroup(group).spatialHoverEffect { clipShape(CircleShape, it.size) } else target, contentAlignment = Alignment.Center) {
        RaisedPlanes(spatial, group, false, 44) { back, front ->
            layers(back.matchParentSize(), front.matchParentSize())
        }
    }
}
