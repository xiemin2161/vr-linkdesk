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
        void confirmFullUpdate(String message, Runnable full);
    }

    private final Handler handler = new Handler(Looper.getMainLooper());
    private final Set<Observer> observers = new LinkedHashSet<>();
    private CompanionUpdate.Plan available;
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
        if (downloading) return "正在更新至 " + available.latestVersion;
        if (busy) return "正在检查更新";
        if (available == null) return "检查更新";
        return "更新至 " + available.latestVersion;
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
        if (available == null || SystemClock.elapsedRealtime() - checkedAt >= 60_000) check(context, observer, true);
        else offerUpdate(context, observer, available);
    }

    private void offerUpdate(Context context, Observer observer, CompanionUpdate.Plan plan) {
        if (!observers.contains(observer)) return;
        if (plan.incrementalReady()) download(context, observer, plan, false);
        else offerFullUpdate(context, observer, plan, "增量更新链暂不可用。");
    }

    private void offerFullUpdate(Context context, Observer observer, CompanionUpdate.Plan plan, String reason) {
        if (!observers.contains(observer)) return;
        if (!plan.fullReady()) {
            report(observer, reason + "完整安装包暂不可用，请重试检查。");
            return;
        }
        String size = String.format(java.util.Locale.ROOT, "%.1f MB", plan.downloadSize(true) / 1048576.0);
        observer.confirmFullUpdate(reason + "\n是否下载 " + plan.latestVersion + " 完整安装包（" + size + "）？", () -> {
            if (!busy && observers.contains(observer) && available == plan) download(context, observer, plan, true);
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
                CompanionUpdate.Plan update = CompanionUpdate.check(app);
                handler.post(() -> {
                    available = update;
                    if (manual || update != null) record(UPDATE_CHECK, update == null ? CURRENT : AVAILABLE);
                    finish();
                    if (update != null) {
                        if (manual) offerUpdate(context, observer, update);
                        else report(observer, "发现新版本。" + description() + "。");
                    } else if (manual) report(observer, "当前已是最新版本。");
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
                    available = null;
                    if (manual) record(UPDATE_CHECK, FAILED);
                    finish();
                    if (manual) report(observer, "无法检查更新，请检查网络后重试。");
                });
            }
        }, "linkdesk-update-check").start();
    }

    private void download(Context context, Observer observer, CompanionUpdate.Plan plan, boolean full) {
        long size = plan.downloadSize(full);
        Context app = context.getApplicationContext();
        begin(true);
        record(UPDATE_DOWNLOAD, REQUESTED);
        report(observer, "正在下载并验证 " + plan.latestVersion + (full ? " 完整安装包。" : " 增量更新。"));
        new Thread(() -> {
            try {
                plan.download(app, full, new java.util.function.LongConsumer() {
                    private long last = -100;

                    @Override public void accept(long bytes) {
                        long now = SystemClock.elapsedRealtime();
                        if (now - last < 100 && bytes != size) return;
                        last = now;
                        handler.post(() -> {
                            progress = Math.max(progress, (float) bytes / size);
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
                    if (full) report(observer, "下载或验证完整安装包失败，请重试。");
                    else offerFullUpdate(context, observer, plan, "增量更新失败。");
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
