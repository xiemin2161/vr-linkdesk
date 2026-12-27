package com.picoforge.linkdesk.companion

import android.app.Application
import android.content.Intent
import android.net.ConnectivityManager
import android.net.Network
import android.net.NetworkCapabilities
import android.os.Handler
import android.os.Looper
import android.os.PowerManager
import org.json.JSONObject
import com.picoforge.linkdesk.companion.HeadsetOperation.Op.*
import com.picoforge.linkdesk.companion.HeadsetOperation.Step.*
import com.picoforge.linkdesk.companion.HeadsetOperation.record
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import com.pico.spatial.ui.design.PicoTheme
import com.pico.spatial.ui.foundation.dsl.DefaultWindowContainer
import com.pico.spatial.ui.foundation.dsl.launch
import com.pico.spatial.ui.platform.stub.SpatialLaunchActivity



class SpatialActivity : SpatialLaunchActivity() {
    // Report the displayed computer status without exposing names, addresses or pairing data.
    override fun dump(prefix: String, fd: java.io.FileDescriptor?, writer: java.io.PrintWriter, args: Array<out String>?) {
        super.dump(prefix, fd, writer, args)
        val awake = panel.awakeEnabled
        writer.println("$prefix LinkDesk awakeKnown=true awakeEnabled=$awake awakeLocal=${panel.localAwakeMode} awakeBusy=${panel.awakeBusy}")
        panel.state.computer?.let { row ->
            writer.println("$prefix LinkDesk row=0 wifi=${row.wireless} assistant=${row.status} named=${row.name.isNotBlank()} custom=${row.custom} system=${row.system} usb=${row.usb}")
        }
    }

    override fun onBackPressed() {
        when {
            panel.confirming -> panel.cancelConfirmation()
            panel.confirmClose -> panel.finishClose(false)
            panel.fullUpdatePrompt != null -> panel.finishFullUpdate(false)
            panel.migrationOpen -> panel.closeMigration()
            panel.editing != null -> panel.cancelName()
            panel.helpOpen -> panel.closeHelp()
            panel.filesOpen -> panel.backFromFiles()
            else -> {
                record(PAGE_BACK, COMPLETED)
                super.onBackPressed()
            }
        }
    }
    private val panel get() = application as SpatialApplication
    private val handler = Handler(Looper.getMainLooper())
    private var wirelessRequestedInNewIntent = false
    private val wirelessServiceChanged = Runnable { handler.post { panel.refresh() } }
    private val refresh = object : Runnable {
        override fun run() {
            panel.refresh()
            DirectJob.resume(this@SpatialActivity)
            handler.postDelayed(this, 2000)
        }
    }

    override fun onResume() {
        super.onResume()
        Wireless.watch(wirelessServiceChanged)
        panel.install = { MainActivity.installFile(this, it, panel::showNotice) }
        panel.installUpdate = { MainActivity.installUpdate(this, panel::showNotice) }
        panel.attachUpdate()
        panel.offerPairing(intent)
        if (wirelessRequestedInNewIntent) wirelessRequestedInNewIntent = false
        else panel.changeWireless { Wireless.resume(this) }
        DirectJob.resume(this)
        WirelessKeepOnJob.start(this)
        panel.setAwakePolling(true)
        handler.removeCallbacks(refresh)
        handler.post(refresh)
    }

    override fun onNewIntent(next: Intent) {
        super.onNewIntent(next)
        setIntent(next)
        panel.offerPairing(next)
        wirelessRequestedInNewIntent = true
        panel.changeWireless { Wireless.resume(this) }
    }

    override fun onPause() {
        Wireless.unwatch(wirelessServiceChanged)
        handler.removeCallbacks(refresh)
        panel.setAwakePolling(false)
        panel.install = null
        panel.detachUpdate()
        panel.installUpdate = null
        super.onPause()
    }
}

internal data class UpdateState(
    val available: Boolean,
    val busy: Boolean,
    val downloading: Boolean,
    val startedAt: Long,
    val progress: Float,
    val description: String,
)

class SpatialApplication : Application() {
    private data class AwakeContact(val peer: Pairing, val network: Network)
    private data class AwakeResult(val contact: AwakeContact, val enabled: Boolean, val message: String)

    private var remoteAwake by mutableStateOf<Boolean?>(null)
    private var localLock by mutableStateOf<PowerManager.WakeLock?>(null)
    internal val localAwakeMode get() = localLock != null || remoteAwake == null
    internal val awakeEnabled get() = localLock?.isHeld == true || remoteAwake == true
    internal var awakeBusy by mutableStateOf(false)
        private set
    private var awakeContact: AwakeContact? = null
    private var awakePolling = false
    private var readingAwake = false
    private var awakeRetryAt = 0L
    @Volatile private var awakeGeneration = 0
    private var awakeKey: Pair<String, Boolean>? = null
    private val connectivity by lazy { getSystemService(ConnectivityManager::class.java) }
    private var disconnectingWifi: Pairing? = null

    internal fun setAwakePolling(active: Boolean) {
        if (awakePolling == active) return
        awakePolling = active
        ++awakeGeneration
        awakeKey = null
        awakeRetryAt = 0L
        awakeContact = null
        remoteAwake = null
    }

    private fun isWifi(network: Network): Boolean =
        connectivity?.getNetworkCapabilities(network)?.hasTransport(NetworkCapabilities.TRANSPORT_WIFI) == true

    private fun contactAvailable(contact: AwakeContact): Boolean =
        isWifi(contact.network) && contact.peer.isBound(this) && contact.peer.status(this) == "已连接"

    private fun refreshAwake() {
        if (!awakePolling) return
        if (awakeContact?.let(::contactAvailable) == false) {
            awakeContact = null
            remoteAwake = null
            awakeKey = null
        }
        if (readingAwake || awakeBusy) return
        if (android.os.SystemClock.elapsedRealtime() < awakeRetryAt) return
        val network = connectivity?.activeNetwork?.takeIf(::isWifi)
            ?: connectivity?.allNetworks?.firstOrNull(::isWifi)
        val computer = state.computer
        if (network == null || computer == null || computer.status != "已连接") {
            awakeContact = null
            remoteAwake = null
            awakeKey = null
            return
        }
        val key = WirelessHeartbeat.awakeRevision to computer.wireless
        if (awakeKey == key) return
        awakeKey = key
        requestAwake("status", AwakeContact(computer.peer, network))
    }

    // A spatial panel may lose focus while the user looks at another window.
    // Keep the lock on the application, never on an Activity or a transient composition.
    @Suppress("DEPRECATION")
    private fun toggleLocalAwake() {
        val held = localLock
        val operation = if (held?.isHeld == true) AWAKE_DISABLE else AWAKE_ENABLE
        record(operation, REQUESTED)
        val success = runCatching {
            if (held?.isHeld == true) {
                held.release()
                check(!held.isHeld)
                localLock = null
            } else {
                val power = checkNotNull(getSystemService(PowerManager::class.java))
                val lock = power.newWakeLock(PowerManager.SCREEN_BRIGHT_WAKE_LOCK, "VRLinkDesk:Headset")
                lock.acquire()
                check(lock.isHeld)
                localLock = lock
            }
        }.isSuccess
        record(operation, if (success) COMPLETED else FAILED)
        showNotice(when {
            !success -> "未能切换本机唤醒，请检查头显电源设置。"
            localLock != null -> "已开启本机唤醒，助手进程结束后自动释放。"
            remoteAwake == true -> "本机唤醒已关闭，电脑设置的保持唤醒仍开着。"
            else -> "已关闭本机唤醒，息屏时间由系统设置决定。"
        })
    }

    internal fun toggleAwake() {
        if (!awakePolling || awakeBusy) return
        val contact = awakeContact?.takeIf(::contactAvailable)
        if (localAwakeMode || contact == null) {
            if (localLock == null && remoteAwake == true) {
                refreshAwake()
                showNotice("请先恢复电脑连接，再关闭电脑设置的保持唤醒。")
                return
            }
            toggleLocalAwake()
            return
        }
        val enabled = awakeEnabled
        record(if (enabled) AWAKE_DISABLE else AWAKE_ENABLE, REQUESTED)
        requestAwake(if (enabled) "off" else "on", contact)
    }

    private fun requestAwake(action: String, contact: AwakeContact) {
        val writing = action != "status"
        if (writing) {
            ++awakeGeneration
            awakeBusy = true
            showNotice(if (action == "off") "正在恢复息屏时间，系统可能打开显示设置，请稍候。" else "正在开启保持头显唤醒。")
        } else readingAwake = true
        val generation = awakeGeneration
        Thread({
            var failure = ""
            val result = if (awakeGeneration != generation || !contactAvailable(contact)) null
            else runCatching { exchangeAwake(contact, action) }.onFailure {
                failure = (it as? IllegalStateException)?.message.orEmpty()
            }.getOrNull()
            handler.post {
                if (writing) {
                    awakeBusy = false
                    record(if (action == "off") AWAKE_DISABLE else AWAKE_ENABLE,
                        if (result?.enabled == (action == "on")) COMPLETED else FAILED)
                } else readingAwake = false
                if (generation == awakeGeneration && awakePolling) {
                    val current = result?.takeIf { contactAvailable(it.contact) }
                    awakeContact = current?.contact
                    remoteAwake = current?.enabled
                    if (current == null) {
                        awakeKey = null
                        awakeRetryAt = android.os.SystemClock.elapsedRealtime() + 10_000
                    } else awakeRetryAt = 0L
                    if (writing) {
                        showNotice(when {
                            current == null || current.enabled != (action == "on") ->
                                failure.ifBlank { "未能确认头显唤醒状态，请等待状态刷新后重试。" }
                            current.message.isNotBlank() -> current.message
                            current.enabled -> "已开启保持头显唤醒。"
                            else -> "已关闭保持头显唤醒。"
                        })
                    }
                }
                refreshAwake()
            }
        }, "linkdesk-headset-awake").start()
    }

    private fun exchangeAwake(contact: AwakeContact, action: String): AwakeResult? {
        val pinned = PinnedConnection(contact.peer, contact.network)
        val response = pinned.post("/v1/awake", JSONObject().put("action", action), 2500,
            if (action == "status") 2500 else 75_000)
        try {
            if (response.responseCode != 200) {
                val reader = response.errorStream?.bufferedReader()
                val chars = CharArray(512)
                val count = reader?.use { it.read(chars) } ?: -1
                val error = if (count > 0) runCatching { JSONObject(String(chars, 0, count)).optString("error") }.getOrNull().orEmpty() else ""
                throw IllegalStateException(error.take(120).ifBlank { "无法读取头显唤醒状态，请检查电脑连接。" })
            }
            val data = TransferSession.readJson(response)
            if (data.get("supported") != true) throw IllegalStateException(data.optString("message").take(120).ifBlank { "当前头显不支持此唤醒操作。" })
            val enabled = data.get("enabled") as? Boolean ?: return null
            val message = (data.opt("message") as? String).orEmpty().trim().take(120)
            return AwakeResult(contact, enabled, message)
        } finally {
            pinned.finish(response)
        }
    }

    internal var install: ((TransferFolder.Entry) -> Unit)? = null
    internal var installUpdate: (() -> Unit)? = null
    internal var confirmClose by mutableStateOf(false)
        private set

    internal fun requestClose() {
        if (confirmClose) return
        confirmClose = true
        record(WIRELESS_MANUAL_DISABLE, OPENED)
    }

    internal fun finishClose(approved: Boolean) {
        if (!confirmClose) return
        confirmClose = false
        record(WIRELESS_MANUAL_DISABLE, if (approved) APPROVED else CANCELED)
    }
    internal val currentVersion by lazy { CompanionUpdate.current(this) }
    private val update = UpdateAction.INSTANCE
    internal var updateState by mutableStateOf(UpdateState(false, false, false, 0L, -1f, "检查更新"))
        private set

    internal var fullUpdatePrompt by mutableStateOf<Pair<String, Runnable>?>(null)
        private set

    internal fun finishFullUpdate(approved: Boolean) {
        val prompt = fullUpdatePrompt
        fullUpdatePrompt = null
        if (approved) prompt?.second?.run()
    }

    private val updateObserver = object : UpdateAction.Observer {
        override fun confirmFull(message: String, confirm: Runnable) {
            fullUpdatePrompt = message to confirm
        }

        override fun changed() {
            updateState = UpdateState(update.available(), update.busy(), update.downloading(),
                update.startedAt(), update.progress(), update.description())
        }

        override fun notice(message: String) = showNotice(message)

        override fun install() {
            installUpdate?.invoke()
        }
    }

    internal fun attachUpdate() {
        update.attach(updateObserver)
        update.check(this, updateObserver, false)
    }

    internal fun detachUpdate() {
        fullUpdatePrompt = null
        update.detach(updateObserver)
    }

    internal fun updateClicked() = update.click(this, updateObserver)

    internal var helpOpen by mutableStateOf(false)
        private set
    internal var helpTopic by mutableStateOf<Pair<String, String>?>(null)
        private set
    internal fun explain(title: String, detail: String) {
        helpTopic = title to detail
        openHelp()
    }
    internal fun openHelp() {
        helpOpen = true
        record(HELP, OPENED)
    }
    internal fun closeHelp() {
        helpTopic = null
        helpOpen = false
        record(HELP, COMPLETED)
    }

    internal var filesOpen by mutableStateOf(false)
        private set
    internal fun openFiles() {
        filesOpen = true
        record(FILE_LIST, OPENED)
    }
    internal var selected by mutableStateOf<TransferFolder.Entry?>(null)
    internal var fileAction by mutableStateOf("")
    internal fun backFromFiles() {
        if (selected != null) {
            record(fileOperation(fileAction), if (fileAction == "详情") COMPLETED else CANCELED)
            selected = null
        } else {
            record(PAGE_BACK, COMPLETED)
            filesOpen = false
        }
    }
    internal var state by mutableStateOf(PanelState())
        private set
    internal var notice by mutableStateOf<String?>(null)
        private set
    private var wirelessWasWaiting = false
    internal var editing by mutableStateOf<Pairing?>(null)
    internal var draftName by mutableStateOf("")

    internal fun editName(row: ComputerRow) {
        draftName = row.name
        editing = row.peer
        record(COMPUTER_RENAME, OPENED)
    }

    internal fun cancelName() {
        editing = null
        record(COMPUTER_RENAME, CANCELED)
    }

    internal fun saveName(peer: Pairing, value: String) {
        if (editing !== peer) return
        val operation = if (value.isEmpty()) COMPUTER_RESET_NAME else COMPUTER_RENAME
        record(operation, REQUESTED)
        if (!peer.rename(this, value)) {
            record(operation, FAILED)
            return showNotice("名称保存失败，请检查名称或配对状态。")
        }
        record(operation, SAVED)
        editing = null
        refresh()
        showNotice(if (value.isEmpty()) "已恢复默认名称。" else "已保存电脑名称。")
    }

    internal var confirmation by mutableStateOf<PairingConfirmation?>(null)
        private set
    internal val confirming get() = confirmation != null

    internal var migrationOpen by mutableStateOf(false)
        private set
    internal var migrationPeers by mutableStateOf<List<Pairing>>(emptyList())
        private set

    internal fun openMigration() {
        if (confirming || !Pairing.needsSelection(this)) {
            record(PAIR_MIGRATION, FAILED)
            refresh()
            return
        }
        migrationPeers = Pairing.all(this)
        migrationOpen = true
        record(PAIR_MIGRATION, OPENED)
    }

    internal fun closeMigration(completed: Boolean = false) {
        if (confirming) return
        migrationOpen = false
        migrationPeers = emptyList()
        record(PAIR_MIGRATION, if (completed) COMPLETED else CANCELED)
    }

    internal fun offerKeep(peer: Pairing) {
        if (migrationOpen && !confirming && migrationPeers.any { it === peer }) {
            confirmation = PairingConfirmation(peer, PairingAction.KEEP)
            record(PAIR_KEEP, OPENED)
        }
    }

    private fun confirmKeep(peer: Pairing) {
        val kept = peer.keep(this)
        if (kept == null) {
            record(PAIR_KEEP, FAILED)
            closeMigration()
            refresh()
            showNotice("配对已变更，请重新打开「已配对电脑」。")
            return
        }
        migrationPeers.filter { it.pin != kept.pin }.forEach {
            WirelessHeartbeat.clear(it.pin)
            DirectJob.stop(this, it)
        }
        record(PAIR_KEEP, SAVED)
        closeMigration(completed = true)
        DirectJob.start(this)
        refresh()
        showNotice("已保留所选电脑的配对。")
    }

    internal fun offerRemoval(peer: Pairing) {
        if (confirming || !peer.isBound(this)) {
            record(PAIR_REMOVE, FAILED)
            return
        }
        confirmation = PairingConfirmation(peer, PairingAction.REMOVE)
        record(PAIR_REMOVE, OPENED)
    }

    internal fun offerPairing(intent: Intent) {
        if (!intent.hasExtra("host") && !intent.hasExtra("token") && !intent.hasExtra("pin")) return
        record(PAIR, REQUESTED)
        val next = Pairing.from(this, intent)
        intent.removeExtra("host")
        intent.removeExtra("token")
        intent.removeExtra("pin")
        if (next == null) {
            record(PAIR, FAILED)
            return showNotice("配对信息无效，请从电脑重新发起。")
        }
        val status = next.checkRequest(this)
        if (status != Pairing.REQUEST_READY && status != Pairing.REQUEST_REPLACE) {
            record(PAIR, if (status == Pairing.REQUEST_STALE) EXPIRED else FAILED)
            showNotice(MainActivity.pairingRequestMessage(status))
            return
        }
        val pending = confirmation
        if (pending != null && (pending.action != PairingAction.PAIR ||
                pending.peer.checkRequest(this) == Pairing.REQUEST_READY ||
                pending.peer.checkRequest(this) == Pairing.REQUEST_REPLACE)) return
        if (pending != null) record(PAIR, EXPIRED)
        confirmation = PairingConfirmation(next, PairingAction.PAIR)
        record(PAIR, OPENED)
    }

    internal fun cancelConfirmation(expected: PairingConfirmation? = confirmation, rejected: Boolean = false) {
        if (expected == null || confirmation !== expected) return
        confirmation = null
        record(expected.action.operation, if (rejected && expected.action == PairingAction.PAIR) REJECTED else CANCELED)
    }

    internal fun confirmPairing(expected: PairingConfirmation) {
        if (confirmation !== expected) return
        confirmation = null
        record(expected.action.operation, APPROVED)
        val peer = expected.peer
        when (expected.action) {
            PairingAction.KEEP -> {
                confirmKeep(peer)
                return
            }
            PairingAction.REMOVE -> {
                val removed = peer.forget(this)
                record(PAIR_REMOVE, if (removed) COMPLETED else FAILED)
                if (removed) {
                    WirelessHeartbeat.clear(peer.pin)
                    DirectJob.stop(this, peer)
                    DirectJob.startRevocations(this)
                }
                showNotice(when {
                    !removed -> "配对已变更，请重新打开「已配对电脑」。"
                    else -> "已解除电脑配对。"
                })
            }
            PairingAction.PAIR -> {
                val replaced = Pairing.current(this)
                val saved = peer.save(this)
                if (saved == null) {
                    val status = peer.checkRequest(this)
                    record(PAIR, if (status == Pairing.REQUEST_STALE) EXPIRED else FAILED)
                    showNotice(MainActivity.pairingRequestMessage(status))
                } else {
                    record(PAIR, SAVED)
                    if (replaced != null && replaced.pin != saved.pin) {
                        WirelessHeartbeat.clear(replaced.pin)
                        DirectJob.startRevocations(this)
                    }
                    DirectJob.stop(this, saved)
                    val scheduled = DirectJob.startApproved(this, saved)
                    record(ASSISTANT_CONNECT, if (scheduled) STARTED else FAILED)
                    showNotice(if (scheduled) "已配对，正在连接电脑。" else "已配对，请点连接助手重试。")
                }
            }
        }
        refresh()
    }

    internal fun toggleDirect(peer: Pairing) {
        val connect = !peer.isActive(this)
        val operation = when {
            connect -> ASSISTANT_CONNECT
            peer.status(this) == "等待连接" -> ASSISTANT_STOP_RETRY
            else -> ASSISTANT_DISCONNECT
        }
        record(operation, REQUESTED)
        val current = peer.changeActive(this, connect)
        if (current == null) {
            record(operation, FAILED)
            return refresh()
        }
        DirectJob.stop(this, current)
        val scheduled = connect && DirectJob.start(this, current)
        record(operation, if (!connect) COMPLETED else if (scheduled) STARTED else FAILED)
        showNotice(when {
            !connect -> "已断开与这台电脑的助手连接。"
            scheduled -> "正在连接电脑。"
            else -> "暂时无法连接，请重试。"
        })
        refresh()
    }

    internal fun disconnectWifi(peer: Pairing) {
        record(WIRELESS_DISCONNECT, REQUESTED)
        val current = Pairing.current(this)?.takeIf { peer.isBound(this) }
        if (current == null) {
            record(WIRELESS_DISCONNECT, FAILED)
            showNotice("配对已变更，请重新选择。")
            refresh()
            return
        }
        val network = connectivity.activeNetwork?.takeIf(::isWifi)
            ?: connectivity.allNetworks.firstOrNull(::isWifi)
        if (network == null) {
            record(WIRELESS_DISCONNECT, WIFI_REQUIRED)
            showNotice("当前没有可用的 Wi-Fi 连接，请连接后重试。")
            return
        }
        if (disconnectingWifi?.isBound(this) == true) return
        disconnectingWifi = current
        showNotice("正在断开这台电脑的 Wi-Fi 无线调试。")
        Thread({
            val disconnected = current.isBound(this) && runCatching {
                val pinned = PinnedConnection(current, network)
                val response = pinned.post("/v1/disconnect-wifi", JSONObject(), 2500, 5000)
                try {
                    response.responseCode == 200 && TransferSession.readJson(response).opt("ok") == true
                } finally {
                    pinned.finish(response)
                }
            }.getOrDefault(false)
            handler.post {
                if (disconnectingWifi === current) disconnectingWifi = null
                record(WIRELESS_DISCONNECT, if (disconnected && current.isBound(this)) COMPLETED else FAILED)
                when {
                    !current.isBound(this) -> showNotice("配对已变更，请重新打开「已配对电脑」。")
                    disconnected -> {
                        WirelessHeartbeat.clear(current.pin)
                        showNotice("已断开这台电脑的 Wi-Fi 无线调试。")
                    }
                    else -> showNotice("断开这台电脑的 Wi-Fi 无线调试失败，请重试。")
                }
                refresh()
            }
        }, "linkdesk-wifi-disconnect").start()
    }

    private val handler = Handler(Looper.getMainLooper())
    private val clearNotice = Runnable { notice = null }

    override fun onCreate() {
        super.onCreate()
        TransferFolder.initialize(this)
        refresh()
        launch {
            DefaultWindowContainer {
                PicoTheme {
                    LinkDeskPanel(this@SpatialApplication, state, notice, ::toggleWireless)
                }
            }
        }
    }


    internal fun refresh() {
        val pending = confirmation
        if (pending?.action == PairingAction.PAIR && pending.peer.checkRequest(this) == Pairing.REQUEST_STALE) {
            confirmation = null
            record(PAIR, EXPIRED)
            showNotice(MainActivity.pairingRequestMessage(Pairing.REQUEST_STALE))
        }
        val current = Wireless.readEnabled(this)
        if (current != true) WirelessHeartbeat.reset()
        val peer = Pairing.current(this)
        val connected = peer?.let { WirelessHeartbeat.connected(it.pin) } == true
        val serviceReady = Wireless.refreshService(current, connected)
        val confirming = Wireless.awaitingConfirmation()
        val wasWaiting = wirelessWasWaiting
        val supported = Wireless.supported(this)
        val unsupported = Wireless.state(this) == WirelessSupport.State.UNSUPPORTED
        val rolledBack = !(supported && confirming) && supported && Wireless.settingsRequired()
        val stored = getSharedPreferences("wireless-flow", MODE_PRIVATE)
        val lastKnownReady = stored.getBoolean("ready", false)
        val input = WirelessFlow.Input().apply {
            this.supported = supported
            this.unsupported = unsupported
            this.rawEnabled = current
            this.serviceReady = serviceReady
            this.confirming = confirming
            this.connected = connected
            this.rolledBack = rolledBack
            this.serviceProbePending = Wireless.serviceProbePending()
            this.lastKnownReady = lastKnownReady
        }
        val flow = WirelessFlow.resolve(input)
        if (flow.rememberReady && !lastKnownReady) {
            stored.edit().putBoolean("ready", true).apply()
        } else if (flow.clearMemory && lastKnownReady) {
            stored.edit().remove("ready").apply()
        }
        state = PanelState(
            requested = rolledBack,
            confirming = confirming,
            supported = supported,
            unsupported = unsupported,
            enabled = flow.ready,
            rawEnabled = current == true,
            wirelessKnown = current != null,
            serviceReady = serviceReady,
            serviceProbePending = Wireless.serviceProbePending(),
            automatic = Wireless.automatic(this),
            needsSelection = Pairing.needsSelection(this),
            computer = peer?.let { ComputerRow(it, it.status(this), it.usbConnected(this),
                connected, it.displayName(this), it.hasAlias(this), it.computerSystem(this)) },
            flow = flow,
        )
        wirelessWasWaiting = flow.waiting
        if (wasWaiting && !flow.waiting && flow.completionNotice.isNotEmpty()) {
            showNotice(flow.completionNotice)
        }
        refreshAwake()
    }

    internal fun changeWireless(message: String? = null, action: () -> Unit) {
        try {
            action()
            message?.let(::showNotice)
        } catch (error: IllegalStateException) {
            showNotice(WirelessFlow.failureMessage(error))
        } finally {
            refresh()
        }
    }

    private fun toggleWireless() {
        val view = state.flow
        if (!view.actionEnabled) return
        val enabled = view.ready
        changeWireless {
            if (enabled) {
                Wireless.disable(this)
                showNotice(WirelessFlow.CLOSED)
            } else {
                Wireless.startManual(this)
                showNotice(if (Wireless.awaitingConfirmation()) WirelessFlow.STARTING else WirelessFlow.READY)
            }
        }
    }

    internal fun showNotice(message: String) {
        handler.removeCallbacks(clearNotice)
        notice = message
        handler.postDelayed(clearNotice, 3200)
    }
}

internal enum class PairingAction(val operation: HeadsetOperation.Op) {
    PAIR(HeadsetOperation.Op.PAIR),
    REMOVE(HeadsetOperation.Op.PAIR_REMOVE),
    KEEP(HeadsetOperation.Op.PAIR_KEEP),
}

internal class PairingConfirmation(val peer: Pairing, val action: PairingAction)

internal data class PanelState(
    val requested: Boolean = false,
    val confirming: Boolean = false,
    val supported: Boolean = false,
    val unsupported: Boolean = false,
    val enabled: Boolean = false,
    val rawEnabled: Boolean = false,
    val wirelessKnown: Boolean = false,
    val serviceReady: Boolean = false,
    val serviceProbePending: Boolean = false,
    val automatic: Boolean = false,
    val needsSelection: Boolean = false,
    val computer: ComputerRow? = null,
    val flow: WirelessFlow.View = WirelessFlow.initial(),
)

internal data class ComputerRow(val peer: Pairing, val status: String, val usb: Boolean, val wireless: Boolean,
    val name: String, val custom: Boolean, val system: String)
