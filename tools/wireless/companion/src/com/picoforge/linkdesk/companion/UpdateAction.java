package com.picoforge.linkdesk.companion;

import android.content.Context;
import android.os.Handler;
import android.os.Looper;
import android.os.SystemClock;
import java.util.LinkedHashSet;
import java.util.Set;
import static com.picoforge.linkdesk.companion.HeadsetOperation.Op.*;
import static com.picoforge.linkdesk.companion.HeadsetOperation.Step.*;
import static com.picoforge.linkdesk.companion.HeadsetOperation.record;

/** Process-wide state for the ordinary and spatial update buttons. Called on the main thread. */
final class UpdateAction {
    static final UpdateAction INSTANCE = new UpdateAction();

    interface Observer {
        void changed();
        void notice(String message);
        void install();
        void confirmFull(String message, Runnable confirm);
    }

    private final Handler handler = new Handler(Looper.getMainLooper());
    private final Set<Observer> observers = new LinkedHashSet<>();
    private CompanionUpdate available;
    private boolean busy;
    private boolean downloading;
    private long checkedAt = -60_000L;
    private long startedAt;
    private float progress = -1;

    boolean busy() { return busy; }
    boolean downloading() { return downloading; }
    boolean available() { return available != null; }
    long startedAt() { return startedAt; }
    float progress() { return progress; }

    String description() {
        if (downloading) return "正在更新";
        if (busy) return "正在检查更新";
        return available == null ? "检查更新" : "更新到 " + available.version;
    }

    void attach(Observer observer) {
        observers.add(observer);
        observer.changed();
    }

    void detach(Observer observer) {
        observers.remove(observer);
    }

    void click(Context context, Observer observer) {
        if (busy) return;
        if (available == null) check(context, observer, true);
        else if (available.delta() != null) download(context, observer, available, false);
        else offerFull(context, observer, available, "没有适用于当前版本的增量包。");
    }

    private void offerFull(Context context, Observer observer, CompanionUpdate update, String reason) {
        if (!observers.contains(observer)) return;
        String size = String.format(java.util.Locale.ROOT, "%.1f MB", update.size() / 1048576.0);
        observer.confirmFull(reason + "是否下载 " + update.version + " 的完整安装包（" + size + "）？", () -> {
            if (!busy && observers.contains(observer) && available == update) download(context, observer, update, true);
        });
    }

    void check(Context context, Observer observer, boolean manual) {
        long now = SystemClock.elapsedRealtime();
        if (busy || (!manual && now - checkedAt < 60_000)) return;
        checkedAt = now;
        Context app = context.getApplicationContext();
        begin(false);
        if (manual) {
            record(UPDATE_CHECK, REQUESTED);
            report(observer, "正在检查更新。");
        }
        new Thread(() -> {
            try {
                CompanionUpdate update = CompanionUpdate.check(app);
                handler.post(() -> {
                    available = update;
                    if (manual || update != null) record(UPDATE_CHECK, update == null ? CURRENT : AVAILABLE);
                    finish();
                    if (update != null) report(observer, "发现新版本 " + update.version + "。");
                    else if (manual) report(observer, "当前已是最新版本。");
                });
            } catch (CompanionUpdate.NoHeadsetPackage missing) {
                handler.post(() -> {
                    available = null;
                    if (manual) record(UPDATE_CHECK, FAILED);
                    finish();
                    if (manual) report(observer, "新版本暂无可用头显安装包。");
                });
            } catch (Exception error) {
                handler.post(() -> {
                    if (manual) record(UPDATE_CHECK, FAILED);
                    finish();
                    if (manual) report(observer, "无法检查更新，请检查网络后重试。");
                });
            }
        }, "linkdesk-update-check").start();
    }

    private void download(Context context, Observer observer, CompanionUpdate update, boolean full) {
        long size = (full ? update : update.delta()).size();
        Context app = context.getApplicationContext();
        begin(true);
        record(UPDATE_DOWNLOAD, REQUESTED);
        report(observer, full ? "正在下载并验证完整安装包。" : "正在下载并验证增量更新。");
        new Thread(() -> {
            try {
                update.download(app, full, new java.util.function.LongConsumer() {
                    private long last = -100;

                    @Override public void accept(long bytes) {
                        long now = SystemClock.elapsedRealtime();
                        if (now - last < 100 && bytes != size) return;
                        last = now;
                        handler.post(() -> {
                            progress = (float) bytes / size;
                            changed();
                        });
                    }
                });
                handler.post(() -> {
                    record(UPDATE_DOWNLOAD, COMPLETED);
                    finish();
                    if (observers.contains(observer)) observer.install();
                    else for (Observer active : observers) active.notice("更新已下载，请点击更新继续安装。");
                });
            } catch (Exception error) {
                handler.post(() -> {
                    record(UPDATE_DOWNLOAD, FAILED);
                    finish();
                    if (full) report(observer, "下载或验证更新失败，请重试。");
                    else offerFull(context, observer, update, "增量更新失败。取消后可重试。");
                });
            }
        }, "linkdesk-update-download").start();
    }

    private void begin(boolean downloading) {
        busy = true;
        this.downloading = downloading;
        startedAt = SystemClock.uptimeMillis();
        progress = -1;
        changed();
    }

    private void finish() {
        busy = false;
        downloading = false;
        progress = -1;
        changed();
    }

    private void changed() {
        for (Observer observer : observers) observer.changed();
    }

    private void report(Observer observer, String message) {
        if (observers.contains(observer)) observer.notice(message);
    }
}
