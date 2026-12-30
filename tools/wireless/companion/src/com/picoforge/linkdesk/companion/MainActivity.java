package com.picoforge.linkdesk.companion;

import android.Manifest;
import android.animation.ObjectAnimator;
import android.animation.PropertyValuesHolder;
import android.animation.StateListAnimator;
import android.app.Activity;
import android.widget.ListView;
import android.widget.BaseAdapter;
import android.content.ActivityNotFoundException;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.res.ColorStateList;
import android.content.pm.ApplicationInfo;
import android.content.pm.PackageManager;
import android.content.pm.ResolveInfo;
import android.net.Uri;
import android.graphics.Color;
import android.graphics.Typeface;
import android.graphics.drawable.GradientDrawable;
import android.graphics.drawable.StateListDrawable;
import android.os.Build;
import android.os.Bundle;
import android.provider.Settings;
import android.view.Gravity;
import android.view.View;
import android.view.WindowInsets;
import android.widget.Button;
import android.widget.FrameLayout;
import android.widget.LinearLayout;
import android.widget.ImageView;
import android.widget.ScrollView;
import android.widget.Switch;
import android.widget.TextView;
import java.io.IOException;
import java.util.List;
import java.util.Locale;

import static com.picoforge.linkdesk.companion.HeadsetOperation.Op.*;
import static com.picoforge.linkdesk.companion.HeadsetOperation.Step.*;
import static com.picoforge.linkdesk.companion.HeadsetOperation.record;

public final class MainActivity extends Activity {
    private static final int NOTIFICATION_REQUEST = 1;
    private TextView wirelessStatus;
    private TextView wirelessDetail;
    private View wirelessDot;
    private Button wirelessAction;
    private Switch automaticWireless;
    private WirelessFlow.View wirelessView = WirelessFlow.initial();
    private boolean wirelessWasWaiting;
    private TextView directStatus;
    private TextView directDetail;
    private View directDot;
    private Button directAction;
    private Button pairedComputer;
    private TextView computerStates;
    private LinearLayout pairingPage;
    private Pairing pairingCandidate;
    private final Runnable refresh = new Runnable() {
        @Override public void run() {
            if (pairingCandidate != null && pairingCandidate.checkRequest(MainActivity.this) == Pairing.REQUEST_STALE) {
                record(PAIR, EXPIRED);
                closePage();
                showNotice(pairingRequestMessage(Pairing.REQUEST_STALE));
            }
            refreshWireless();
            refreshDirectStatus();
            directStatus.postDelayed(this, 2000);
        }
    };
    private TextView notice;
    private final UpdateAction update = UpdateAction.INSTANCE;
    private View updateButton;
    private final UpdateAction.Observer updateObserver = new UpdateAction.Observer() {
        @Override public void changed() {
            updateButton.setEnabled(!update.busy());
            updateButton.setContentDescription(update.description());
            updateButton.invalidate();
        }

        @Override public void notice(String message) {
            showNotice(message);
        }

        @Override public void confirmFullUpdate(String message, Runnable full) {
            if (isFinishing() || isDestroyed()) return;
            android.app.AlertDialog.Builder dialog = new android.app.AlertDialog.Builder(MainActivity.this)
                    .setTitle("软件更新").setMessage(message).setNegativeButton("取消", null);
            dialog.setPositiveButton("全量更新", (ignored, which) -> full.run());
            dialog.show();
        }

        @Override public void install() {
            installUpdate(MainActivity.this, MainActivity.this::showNotice);
        }
    };
    private boolean wirelessRequestedInNewIntent;
    private final Runnable hideNotice = () -> notice.setVisibility(View.GONE);
    private final Runnable wirelessServiceChanged = () -> runOnUiThread(() -> {
        if (!isFinishing()) refreshWireless();
    });

    @Override
    protected void onCreate(Bundle state) {
        super.onCreate(state);
        TransferFolder.initialize(getApplicationContext());
        root = new FrameLayout(this); root.setBackgroundColor(Color.WHITE);
        root.setOnApplyWindowInsetsListener((view, insets) -> {
            android.graphics.Insets safe = insets.getInsets(
                    WindowInsets.Type.systemBars() | WindowInsets.Type.displayCutout());
            view.setPadding(safe.left, safe.top, safe.right, safe.bottom);
            return WindowInsets.CONSUMED;
        });
        ScrollView scroll = new ScrollView(this);
        root.addView(scroll, new FrameLayout.LayoutParams(-1, -1));

        LinearLayout body = new LinearLayout(this);
        body.setOrientation(LinearLayout.VERTICAL);
        body.setPadding(dp(24), dp(28), dp(24), dp(24));
        scroll.addView(body);

        body.setBackgroundColor(Color.WHITE);
        LinearLayout header = new LinearLayout(this);
        header.setGravity(Gravity.CENTER_VERTICAL);
        ImageView logo = new ImageView(this);
        logo.setImageDrawable(getApplicationInfo().loadIcon(getPackageManager()));
        header.addView(logo, new LinearLayout.LayoutParams(dp(72), dp(72)));
        LinearLayout headings = new LinearLayout(this);
        headings.setOrientation(LinearLayout.VERTICAL);
        LinearLayout.LayoutParams headingParams = new LinearLayout.LayoutParams(-1, -2);
        headingParams.leftMargin = dp(14);
        header.addView(headings, headingParams);
        TextView title = text("VR LinkDesk 头显助手", 23);
        title.setTypeface(null, Typeface.BOLD);
        headings.addView(title);
        TextView version = text("版本 " + CompanionUpdate.current(this), 13);
        version.setTextColor(0xff747b84);
        LinearLayout versionRow = new LinearLayout(this);
        versionRow.setGravity(Gravity.CENTER_VERTICAL);
        versionRow.addView(version);
        UpdateGlyph glyph = new UpdateGlyph(this);
        updateButton = new View(this) {
            @Override protected void onDraw(android.graphics.Canvas canvas) {
                int saved = canvas.save();
                canvas.translate((getWidth() - dp(32)) / 2f, (getHeight() - dp(32)) / 2f);
                glyph.draw(canvas, dp(32), update.available(), update.busy(), update.downloading(),
                        update.startedAt(), android.os.SystemClock.uptimeMillis(), update.progress(), isPressed() ? ActionColors.PRESSED
                                : isHovered() || isFocused() ? ActionColors.HOVERED : ActionColors.NORMAL);
                canvas.restoreToCount(saved);
                if (update.busy()) postInvalidateOnAnimation();
            }

            @Override protected void drawableStateChanged() {
                super.drawableStateChanged();
                invalidate();
            }

            @Override public CharSequence getAccessibilityClassName() {
                return Button.class.getName();
            }
        };
        updateButton.setFocusable(true);
        updateButton.setOnClickListener(view -> update.click(this, updateObserver));
        versionRow.addView(updateButton, new LinearLayout.LayoutParams(dp(44), dp(44)));
        headings.addView(versionRow);
        body.addView(header);
        separator(body, 24);
        section(body, "无线调试", "line_wireless", () -> wirelessView.showGuide ? wirelessView.detail : WirelessSettings.INSTRUCTIONS);
        add(body, statusRow(true), 10);
        wirelessAction = button("开启无线调试", () -> {
            WirelessFlow.View view = wirelessView;
            if (!view.actionEnabled) return;
            try {
                if (view.ready) {
                    confirm(WIRELESS_MANUAL_DISABLE, "line_wireless", "关闭无线调试？",
                            "断开 Wi-Fi 调试并暂停自动开启，保留配对。",
                            "取消", "确认关闭", () -> {
                                try {
                                    Wireless.disable(this);
                                    showNotice(WirelessFlow.CLOSED);
                                } catch (IllegalStateException error) {
                                    showNotice(wirelessFailure(error));
                                }
                                refreshWireless();
                            });
                } else {
                    Wireless.startManual(this);
                    showNotice(Wireless.awaitingConfirmation() ? WirelessFlow.STARTING : WirelessFlow.READY);
                }
            } catch (IllegalStateException error) {
                showNotice(wirelessFailure(error));
            }
            refreshWireless();
        });
        setButtonIcon(wirelessAction, "power");
        add(body, wirelessAction, 16);
        automaticWireless = new Switch(this);
        automaticWireless.setContentDescription("连上 Wi-Fi 时自动开启无线调试");
        automaticWireless.setTextSize(15);
        automaticWireless.setTextColor(0xff242d37);
        automaticWireless.setMinHeight(dp(48));
        automaticWireless.setEnabled(false);
        lift(automaticWireless);
        automaticWireless.setOnClickListener(v -> {
            boolean enabled = automaticWireless.isChecked();
            try {
                Wireless.setAutomatic(this, enabled);
                showNotice(WirelessSettings.automaticNotice(enabled));
            } catch (IllegalStateException error) {
                showNotice(wirelessFailure(error));
            }
            refreshWireless();
        });
        add(body, withHelp(automaticWireless, "连上 Wi-Fi 时自动开启无线调试", () -> WirelessSettings.AUTOMATIC_HINT), 8);

        separator(body, 24);
        section(body, "头显助手连接", "line_transfer", () -> WirelessSettings.COMPUTER_HINT);
        add(body, statusRow(false), 16);
        directAction = button("恢复助手连接", () -> {
            if (!Pairing.enabled(this)) toggleDirect();
        });
        directAction.setEnabled(false);
        setButtonIcon(directAction, "link");
        add(body, directAction, 16);
        separator(body, 18);
        add(body, withHelp(button("打开", this::showFiles), "VR LinkDesk 文件夹", () -> WirelessSettings.FILE_HINT), 0);
        pairedComputer = rowButton("已配对电脑", "line_computer", this::showComputer);
        add(body, pairedComputer, 0);

        notice = text("", 15);
        notice.setPadding(dp(16), dp(12), dp(16), dp(12));
        notice.setMaxWidth(dp(340));
        notice.setTextColor(Color.WHITE);
        notice.setAccessibilityLiveRegion(View.ACCESSIBILITY_LIVE_REGION_POLITE);
        GradientDrawable background = new GradientDrawable();
        background.setColor(Color.rgb(36, 54, 72));
        background.setCornerRadius(dp(10));
        notice.setBackground(background);
        notice.setVisibility(View.GONE);
        FrameLayout.LayoutParams overlay = new FrameLayout.LayoutParams(
                -2, -2, Gravity.TOP | Gravity.END);
        overlay.setMargins(dp(16), dp(12), dp(16), 0);
        root.addView(notice, overlay);
        setContentView(root);
        offerPairing(getIntent());
        spatialAction(getIntent());
    }

    @Override
    protected void onResume() {
        super.onResume();
        Wireless.watch(wirelessServiceChanged);
        update.attach(updateObserver);
        update.check(this, updateObserver, false);
        if (wirelessRequestedInNewIntent) wirelessRequestedInNewIntent = false;
        else resumeWireless();
        directStatus.removeCallbacks(refresh);
        directStatus.post(refresh);
        DirectJob.resume(this);
        WirelessKeepOnJob.start(this);
    }

    @Override
    protected void onPause() {
        Wireless.unwatch(wirelessServiceChanged);
        update.detach(updateObserver);
        directStatus.removeCallbacks(refresh);
        super.onPause();
    }

    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        setIntent(intent);
        offerPairing(intent);
        spatialAction(intent);
        wirelessRequestedInNewIntent = true;
        resumeWireless();
    }

    private void resumeWireless() {
        try {
            Wireless.resume(this);
        } catch (IllegalStateException error) {
            showNotice(wirelessFailure(error));
        }
        refreshWireless();
    }

    private ObjectAnimator depth(float z, int duration) {
        ObjectAnimator animator = ObjectAnimator.ofPropertyValuesHolder((Object)null,
                PropertyValuesHolder.ofFloat(View.TRANSLATION_Z, z));
        animator.setDuration(duration);
        animator.setInterpolator(new android.view.animation.DecelerateInterpolator());
        return animator;
    }

    private void lift(View target) {
        StateListAnimator states = new StateListAnimator();
        int enabled = android.R.attr.state_enabled;
        states.addState(new int[]{enabled, android.R.attr.state_pressed}, depth(dp(2), 55));
        states.addState(new int[]{enabled, android.R.attr.state_hovered}, depth(dp(9), 115));
        states.addState(new int[]{enabled, android.R.attr.state_focused}, depth(dp(9), 115));
        states.addState(new int[]{}, depth(0, 145));
        target.setStateListAnimator(states);
        if (target instanceof Switch) target.setBackground(flatSurface());
    }

    private GradientDrawable flatSurface() {
        GradientDrawable surface = new GradientDrawable();
        surface.setCornerRadius(dp(10));
        surface.setColor(Color.WHITE);
        return surface;
    }

    private FrameLayout root;
    private LinearLayout page;
    private int fileRequest;
    private HeadsetOperation.Op pageOperation;

    private void detachPage() {
        if (page == pairingPage) {
            pairingPage = null;
            pairingCandidate = null;
        }
        if (page != null) root.removeView(page);
    }

    private void closePage() {
        fileRequest++;
        detachPage();
        if (previousList != null) {
            page = previousList;
            pageOperation = previousListOperation;
            previousList = null;
            root.addView(page, root.indexOfChild(notice), new FrameLayout.LayoutParams(-1, -1));
            return;
        }
        page = null;
        root.getChildAt(0).setVisibility(View.VISIBLE);
        if (getPackageName().equals(getCallingPackage())) finish();
    }

    @Override public void onBackPressed() {
        if (page != null) {
            if (pageOperation == FILE_LIST) record(PAGE_BACK, COMPLETED);
            else record(pageOperation, CANCELED);
            closePage();
        } else {
            record(PAGE_BACK, COMPLETED);
            super.onBackPressed();
        }
    }

    private LinearLayout page(HeadsetOperation.Op operation, String icon, String title) {
        fileRequest++;
        detachPage();
        previousList = null;
        pageOperation = operation;
        page = new LinearLayout(this);
        page.setOrientation(LinearLayout.VERTICAL);
        page.setBackgroundColor(Color.WHITE);
        page.setClickable(true);
        page.setPadding(dp(24), dp(20), dp(24), dp(20));
        root.addView(page, root.indexOfChild(notice), new FrameLayout.LayoutParams(-1, -1));
        root.getChildAt(0).setVisibility(View.GONE);
        section(page, title, icon);
        separator(page, 16);
        return page;
    }

    private void footer(LinearLayout panel, String cancel, String confirm, boolean danger, Runnable accept) {
        HeadsetOperation.Op operation = pageOperation;
        LinearLayout bar = new LinearLayout(this);
        Button back = button(cancel, () -> {
            if (panel == page) {
                if (operation == FILE_LIST) record(PAGE_BACK, COMPLETED);
                else record(operation, operation == PAIR ? REJECTED : accept == null ? COMPLETED : CANCELED);
                closePage();
            }
        });
        bar.addView(back, new LinearLayout.LayoutParams(0, dp(46), 1));
        if (accept != null) {
            Button next = button(confirm, () -> {
                if (panel != page) return;
                record(operation, APPROVED);
                accept.run();
                if (panel == page) closePage();
            });
            styleButton(next, danger);
            LinearLayout.LayoutParams params = new LinearLayout.LayoutParams(0, dp(46), 1);
            params.leftMargin = dp(12);
            bar.addView(next, params);
        }
        add(panel, bar, 16);
    }

    private void confirm(HeadsetOperation.Op operation, String icon, String title, String detail,
                         String cancel, String action, Runnable run) {
        LinearLayout panel = page(operation, icon, title);
        record(operation, operation == FILE_INSTALL ? REQUESTED : OPENED);
        ScrollView scroll = new ScrollView(this);
        TextView info = text(detail, 16);
        info.setTextColor(0xff454c57);
        info.setLineSpacing(dp(5), 1f);
        info.setPadding(0, dp(20), 0, dp(16));
        scroll.addView(info);
        panel.addView(scroll, new LinearLayout.LayoutParams(-1, 0, 1));
        footer(panel, cancel, action, icon.equals("trash") || icon.equals("unpair"), run);
    }

    private void filePage(String location, List<TransferFolder.Entry> files) {
        LinearLayout panel = page(FILE_LIST, "line_folder", "传输文件");
        TextView summary = text(location + "  ·  " + files.size() + " 个文件", 14);
        summary.setTextColor(0xff646b76);
        add(panel, summary, 14);
        TextView path = text("内部存储 / Android / media / " + getPackageName() + " / VR LinkDesk", 13);
        path.setTextColor(0xff646b76);
        add(panel, path, 6);
        ListView list = new ListView(this);
        list.setDivider(new android.graphics.drawable.ColorDrawable(0xffe3e5e8));
        list.setDividerHeight(dp(1));
        panel.addView(list, new LinearLayout.LayoutParams(-1, 0, 1));
        LinearLayout empty = new LinearLayout(this);
        empty.setOrientation(LinearLayout.VERTICAL);
        empty.setGravity(Gravity.CENTER);
        ImageView folder = new ImageView(this);
        folder.setImageResource(iconId("tray"));
        folder.setColorFilter(0xff0068da);
        empty.addView(folder, new LinearLayout.LayoutParams(dp(48), dp(48)));
        TextView heading = text("暂无文件", 18);
        heading.setGravity(Gravity.CENTER);
        heading.setTypeface(null, Typeface.BOLD);
        add(empty, heading, 10);
        TextView hint = text("在电脑端打开「文件管理 → VR LinkDesk 文件夹」，拖入文件即可上传。", 14);
        hint.setGravity(Gravity.CENTER);
        hint.setTextColor(0xff646b76);
        add(empty, hint, 8);
        panel.addView(empty, new LinearLayout.LayoutParams(-1, 0, 1));
        list.setEmptyView(empty);
        list.setAdapter(new BaseAdapter() {
            public int getCount() { return files.size(); }
            public TransferFolder.Entry getItem(int pos) { return files.get(pos); }
            public long getItemId(int pos) { return pos; }
            public View getView(int pos, View recycled, android.view.ViewGroup parent) {
                TransferFolder.Entry file = getItem(pos);
                boolean apk = file.name.toLowerCase(Locale.ROOT).endsWith(".apk");
                LinearLayout row = (LinearLayout) recycled;
                if (row == null) {
                    row = new LinearLayout(MainActivity.this);
                    row.setGravity(Gravity.CENTER_VERTICAL);
                    row.setPadding(0, dp(14), 0, dp(14));
                    ImageView image = new ImageView(MainActivity.this);
                    image.setColorFilter(0xff0068da);
                    row.addView(image, new LinearLayout.LayoutParams(dp(28), dp(28)));
                    LinearLayout labels = new LinearLayout(MainActivity.this);
                    labels.setOrientation(LinearLayout.VERTICAL);
                    labels.setPadding(dp(12), 0, dp(8), 0);
                    TextView name = text("", 16);
                    name.setMaxLines(2);
                    name.setEllipsize(android.text.TextUtils.TruncateAt.END);
                    add(labels, name, 0);
                    TextView size = text("", 13);
                    size.setTextColor(0xff646b76);
                    add(labels, size, 4);
                    row.addView(labels, new LinearLayout.LayoutParams(0, -2, 1));
                    for (String kind : new String[]{"install","info","trash"}) {
                        android.widget.ImageButton icon = new android.widget.ImageButton(MainActivity.this);
                        icon.setImageResource(iconId(kind));
                        icon.setScaleType(ImageView.ScaleType.FIT_CENTER);
                        icon.setPadding(dp(9), dp(9), dp(9), dp(9));
                        boolean danger = kind.equals("trash");
                        icon.setImageTintList(buttonInk(danger));
                        icon.setBackground(buttonBackground(danger));
                        lift(icon);
                        row.addView(icon, new LinearLayout.LayoutParams(dp(44), dp(44)));
                    }
                }
                ((ImageView)row.getChildAt(0)).setImageResource(iconId(apk ? "tray" : "doc"));
                LinearLayout labels = (LinearLayout)row.getChildAt(1);
                ((TextView)labels.getChildAt(0)).setText(file.name);
                ((TextView)labels.getChildAt(1)).setText((apk ? "应用安装包" : "文件") + "  ·  "
                        + android.text.format.Formatter.formatFileSize(MainActivity.this, file.size));
                View install = row.getChildAt(2), info = row.getChildAt(3), trash = row.getChildAt(4);
                install.setVisibility(apk ? View.VISIBLE : View.GONE);
                install.setContentDescription("安装 " + file.name);
                info.setContentDescription("详情 " + file.name);
                trash.setContentDescription("删除 " + file.name);
                install.setOnClickListener(v -> openFile(file, true));
                info.setOnClickListener(v -> openFile(file, false));
                trash.setOnClickListener(v -> {
                    LinearLayout original = page;
                    confirm(FILE_DELETE, "trash", "删除文件？", file.name + "\n\n此操作将永久删除头显中的文件。", "取消", "确认删除", () -> {
                        try {
                            file.remove(MainActivity.this);
                            files.remove(file);
                            notifyDataSetChanged();
                            summary.setText(location + "  ·  " + files.size() + " 个文件");
                            record(FILE_DELETE, COMPLETED);
                            showNotice("文件已删除");
                        } catch (IOException | RuntimeException ex) {
                            record(FILE_DELETE, FAILED);
                            showNotice("删除失败，请刷新后重试。");
                        }
                    });
                    previousList = original;
                    previousListOperation = FILE_LIST;
                });
                return row;
            }
        });
        list.setOnItemClickListener((parent, view, position, id) -> openFile(files.get(position), false));
        footer(panel, "返回", null, false, null);
    }

    private Button button(String label, Runnable action) {
        Button button = new Button(this);
        button.setText(label);
        button.setTextSize(15);
        button.setAllCaps(false);
        button.setMinHeight(dp(46));
        button.setMinimumHeight(dp(46));
        button.setPadding(dp(12), 0, dp(12), 0);
        styleButton(button, false);
        button.setOnClickListener(view -> action.run());
        lift(button);
        return button;
    }

    static String pairingRequestMessage(int state) {
        switch (state) {
            case Pairing.REQUEST_BOUND: return "请先在头显助手中解除当前电脑的配对，再用 USB 配对新电脑。";
            case Pairing.REQUEST_REPLACE: return "这台电脑请求解除上一台电脑的配对。";
            case Pairing.REQUEST_MIGRATION: return "请先在「已配对电脑」中选择保留的电脑。";
            default: return "配对请求已失效，请在电脑端重新发起。";
        }
    }

    private void offerPairing(Intent intent) {
        boolean submitted = intent.hasExtra("host") || intent.hasExtra("pin") || intent.hasExtra("token");
        if (!submitted) return;
        record(PAIR, REQUESTED);
        Pairing pair = Pairing.from(this, intent);
        intent.removeExtra("host");
        intent.removeExtra("pin");
        intent.removeExtra("token");
        if (pair == null) {
            record(PAIR, FAILED);
            showNotice("配对信息无效，请从电脑重新发起。");
            return;
        }
        int state = pair.checkRequest(this);
        boolean replacing = state == Pairing.REQUEST_REPLACE;
        if (state != Pairing.REQUEST_READY && !replacing) {
            record(PAIR, state == Pairing.REQUEST_STALE ? EXPIRED : FAILED);
            showNotice(pairingRequestMessage(state));
            return;
        }
        if (page != null && page == pairingPage &&
                (pairingCandidate == null || pairingCandidate.checkRequest(this) == Pairing.REQUEST_READY
                        || pairingCandidate.checkRequest(this) == Pairing.REQUEST_REPLACE)) return;
        if (pairingCandidate != null) record(PAIR, EXPIRED);
        confirm(PAIR, "line_computer", replacing ? "解除上一台电脑并配对？" : "允许电脑连接？", pair.label()
                        + "\n\n" + (replacing
                        ? "确认后会解除头显与上一台电脑的配对，再与这台电脑配对。上一台电脑将失去访问权限，头显文件会保留。"
                        : "这台电脑将获得 VR LinkDesk 文件夹的读写权限。"),
                "拒绝", replacing ? "解除并配对" : "同意配对", () -> {
                    Pairing replaced = Pairing.current(this);
                    Pairing saved = pair.save(this);
                    if (saved == null) {
                        int status = pair.checkRequest(this);
                        record(PAIR, status == Pairing.REQUEST_STALE ? EXPIRED : FAILED);
                        showNotice(pairingRequestMessage(status));
                        return;
                    }
                    record(PAIR, SAVED);
                    if (replaced != null && !replaced.pin.equals(saved.pin)) {
                        WirelessHeartbeat.clear(replaced.pin);
                        DirectJob.startRevocations(this);
                    }
                    DirectJob.stop(this, saved);
                    boolean scheduled = DirectJob.startApproved(this, saved);
                    record(ASSISTANT_CONNECT, scheduled ? STARTED : FAILED);
                    refreshDirectStatus();
                    showNotice(scheduled ? "已配对，正在等待 Wi-Fi 连接。" : "已配对，请点击连接电脑重试。");
                });
        pairingPage = page;
        pairingCandidate = pair;
    }

    private void toggleDirect() {
        Pairing current = Pairing.current(this);
        if (current == null) {
            record(ASSISTANT_CONNECT, FAILED);
            showNotice(Pairing.needsSelection(this) ? pairingRequestMessage(Pairing.REQUEST_MIGRATION)
                    : "请在电脑上用 USB 发起首次配对。");
            return;
        }
        boolean active = current.isActive(this);
        HeadsetOperation.Op operation = !active ? ASSISTANT_CONNECT :
                "等待连接".equals(current.status(this)) ? ASSISTANT_STOP_RETRY : ASSISTANT_DISCONNECT;
        record(operation, REQUESTED);
        Pairing updated = current.changeActive(this, !active);
        if (updated == null) {
            record(operation, FAILED);
            showNotice("配对已变更，请重新打开「已配对电脑」。");
            refreshDirectStatus();
            return;
        }
        DirectJob.stop(this, updated);
        if (active) {
            record(operation, COMPLETED);
            showNotice("已断开 Wi-Fi 直连。");
        } else {
            boolean scheduled = DirectJob.start(this, updated);
            record(operation, scheduled ? STARTED : FAILED);
            showNotice(scheduled ? "正在等待 Wi-Fi 连接。" : "暂时无法连接，请稍后重试。");
        }
        refreshDirectStatus();
    }

    private void showComputer() {
        if (Pairing.needsSelection(this)) {
            showPairingSelection();
            return;
        }
        Pairing peer = Pairing.current(this);
        if (peer == null) {
            record(COMPUTER_LIST, FAILED);
            showNotice("请在电脑上用 USB 配对这台头显。");
            return;
        }
        LinearLayout panel = page(COMPUTER_LIST, "line_computer", "已配对电脑");
        record(COMPUTER_LIST, OPENED);
        LinearLayout card = new LinearLayout(this);
        card.setOrientation(LinearLayout.VERTICAL);
        card.setPadding(dp(16), dp(12), dp(16), dp(12));
        GradientDrawable surface = new GradientDrawable();
        surface.setColor(0xfff3f6fa);
        surface.setCornerRadius(dp(14));
        card.setBackground(surface);
        TextView name = text(computerLabel(peer), 17);
        name.setTypeface(null, Typeface.BOLD);
        add(card, name, 0);
        computerStates = text("", 15);
        computerStates.setSingleLine(false);
        computerStates.setMaxLines(10);
        computerStates.setLineSpacing(dp(8), 1);
        add(card, computerStates, 6);
        updateComputerStates(peer);
        ScrollView scroll = new ScrollView(this);
        scroll.addView(card);
        panel.addView(scroll, new LinearLayout.LayoutParams(-1, 0, 1));
        footer(panel, "返回", null, false, null);
    }

    private String computerLabel(Pairing peer) {
        String name = peer.displayName(this);
        return name.isEmpty() ? peer.label() : name + " · " + peer.host;
    }

    private void offerRemoval(LinearLayout panel, Pairing peer) {
        if (page != panel) return;
        confirm(PAIR_REMOVE, "unpair", "解除电脑配对？", computerLabel(peer)
                        + "\n\n停止本机自动重连。这台电脑将失去文件访问权限，头显文件会保留。",
                "取消", "解除配对", () -> {
                    boolean removed = peer.forget(this);
                    record(PAIR_REMOVE, removed ? COMPLETED : FAILED);
                    if (removed) {
                        WirelessHeartbeat.clear(peer.pin);
                        DirectJob.stop(this, peer);
                        DirectJob.startRevocations(this);
                    }
                    refreshDirectStatus();
                    previousList = null;
                    showNotice(!removed ? "配对已变更，请重新打开「已配对电脑」。"
                            : "已解除电脑配对。");
                });
        pairingPage = page;
        pairingCandidate = null;
        previousList = panel;
        previousListOperation = COMPUTER_LIST;
    }

    private void showPairingSelection() {
        List<Pairing> peers = Pairing.all(this);
        LinearLayout panel = page(PAIR_MIGRATION, "line_computer", "选择要保留的电脑");
        record(PAIR_MIGRATION, OPENED);
        ScrollView scroll = new ScrollView(this);
        LinearLayout rows = new LinearLayout(this);
        rows.setOrientation(LinearLayout.VERTICAL);
        add(rows, text("这台头显有旧版配对记录。请选择一台电脑继续配对。", 16), 12);
        for (Pairing peer : peers) {
            add(rows, rowButton(computerLabel(peer), "line_computer", () -> {
                if (page != panel) return;
                confirm(PAIR_KEEP, "unpair", "保留这台电脑？", computerLabel(peer)
                                + "\n\n确认后会解除其余电脑的配对，头显上的文件会保留。",
                        "返回选择", "确认保留", () -> {
                            Pairing kept = peer.keep(this);
                            record(PAIR_KEEP, kept == null ? FAILED : SAVED);
                            if (kept == null) {
                                previousList = null;
                                showComputer();
                                showNotice("配对已变更，请重新选择。");
                                return;
                            }
                            for (Pairing other : peers) {
                                if (kept.pin.equals(other.pin)) continue;
                                WirelessHeartbeat.clear(other.pin);
                                DirectJob.stop(this, other);
                            }
                            DirectJob.start(this);
                            refreshDirectStatus();
                            showComputer();
                            showNotice("已保留所选电脑的配对。");
                        });
                pairingPage = page;
                pairingCandidate = null;
                previousList = panel;
                previousListOperation = PAIR_MIGRATION;
            }), 0);
        }
        scroll.addView(rows);
        panel.addView(scroll, new LinearLayout.LayoutParams(-1, 0, 1));
        footer(panel, "返回", null, false, null);
    }

    public static String directState(android.content.Context context) {
        if (Pairing.needsSelection(context)) return "待选择";
        Pairing current = Pairing.current(context);
        return current == null ? "未配对" : current.status(context);
    }

    private void spatialAction(Intent intent) {
        String action = intent.getStringExtra("spatialAction");
        if (action == null || !getPackageName().equals(getCallingPackage())) return;
        intent.removeExtra("spatialAction");
        switch (action) {
            case "direct": toggleDirect(); finish(); break;
            case "files": showFiles(); break;
            case "forget": showComputer(); break;
        }
    }

    private void updateComputerStates(Pairing peer) {
        if (computerStates == null || pageOperation != COMPUTER_LIST) return;
        if (peer == null) {
            computerStates.setText(coloredStates("未配对"));
            return;
        }
        String assistant = peer.status(this);
        computerStates.setText(coloredStates("USB 连接　" + (peer.usbConnected(this) ? "已连接" : "未连接")
                + "\n电脑与头显配对　已配对"
                + "\nWi-Fi 连接　" + (wirelessView.ready && WirelessHeartbeat.connected(peer.pin) ? "已连接" : "未连接")
                + "\n头显助手连接　" + ("等待连接".equals(assistant) ? "等待重连" :
                    "已断开".equals(assistant) ? "未连接" : assistant)));
    }

    private CharSequence coloredStates(String text) {
        android.text.SpannableString result = new android.text.SpannableString(text);
        int start = 0;
        for (String line : text.split("\n")) {
            int offset = line.lastIndexOf('　') + 1;
            int color = WirelessSettings.badge(line.substring(offset)).ink;
            result.setSpan(new android.text.style.ForegroundColorSpan(color), start + offset,
                    start + line.length(), android.text.Spanned.SPAN_EXCLUSIVE_EXCLUSIVE);
            start += line.length() + 1;
        }
        return result;
    }

    private void refreshDirectStatus() {
        String state = directState(this);
        boolean selecting = "待选择".equals(state);
        boolean paired = !selecting && !"未配对".equals(state);
        boolean active = paired && Pairing.enabled(this);
        boolean online = "已连接".equals(state);
        directStatus.setText(state);
        directDetail.setText(selecting ? "请在「已配对电脑」中选择要保留的电脑。"
                : paired ? (online ? "头显助手已连接电脑" : "头显助手尚未连接电脑")
                : "请在电脑上用 USB 配对这台头显。");
        setDot(directDot, directStatus);
        directAction.setEnabled(paired && !active);
        updateComputerStates(Pairing.current(this));
        pairedComputer.setEnabled(paired || selecting);
    }

    private void showFiles() {
        record(FILE_LIST, REQUESTED);
        final int request = ++fileRequest;
        new Thread(() -> {
            try {
                TransferFolder folder = new TransferFolder(this);
                List<TransferFolder.Entry> files = folder.entries();
                String label = folder.folder();
                runOnUiThread(() -> {
                    if (!isFinishing() && !isDestroyed() && request == fileRequest) {
                        filePage(label, files);
                        record(FILE_LIST, COMPLETED);
                    }
                });
            } catch (IOException | RuntimeException error) {
                record(FILE_LIST, FAILED);
                runOnUiThread(() -> showNotice("无法读取 VR LinkDesk 文件夹，请检查头显存储空间。"));
            }
        }, "linkdesk-inbox-list").start();
    }

    private void openFile(TransferFolder.Entry entry, boolean install) {
        boolean apk = install && entry.name.toLowerCase(Locale.ROOT).endsWith(".apk");
        String detail = entry.name + "\n\n" + android.text.format.Formatter.formatFileSize(this, entry.size);
        if (apk) detail += "\n\n请确认安装包来源可信。下一步将在系统安装界面确认。";
        LinearLayout listPage = page;
        confirm(apk ? FILE_INSTALL : FILE_DETAILS, apk ? "tray" : "doc", apk ? "安装应用？" : "文件详情", detail,
                "返回列表", "继续安装", apk ? () -> requestInstall(entry) : null);
        previousList = listPage;
        previousListOperation = FILE_LIST;
    }

    private LinearLayout previousList;
    private HeadsetOperation.Op previousListOperation;

    private void requestInstall(TransferFolder.Entry entry) {
        installFile(this, entry, this::showNotice);
    }

    static void installFile(Activity activity, TransferFolder.Entry entry, java.util.function.Consumer<String> report) {
        installPackage(activity, InboxApkProvider.apkUri(entry), false, report);
    }

    static void installUpdate(Activity activity, java.util.function.Consumer<String> report) {
        installPackage(activity, InboxApkProvider.updateUri(), true, report);
    }

    private static void installPackage(Activity activity, Uri apk, boolean update,
                                       java.util.function.Consumer<String> report) {
        HeadsetOperation.Op operation = update ? UPDATE_INSTALL : FILE_INSTALL;
        if (update) record(operation, REQUESTED);
        if (!activity.getPackageManager().canRequestPackageInstalls()) {
            record(operation, PERMISSION_REQUIRED);
            try {
                activity.startActivity(new Intent(Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES,
                        Uri.parse("package:" + activity.getPackageName())));
                record(operation, SETTINGS_OPENED);
                report.accept(update ? "允许此来源后，请返回并再次点击更新。" : "允许此来源后，请返回并再次选择 APK。");
            } catch (ActivityNotFoundException | SecurityException unavailable) {
                record(operation, FAILED);
                report.accept("当前固件无法打开安装授权设置。");
            }
            return;
        }
        Intent install = new Intent(Intent.ACTION_INSTALL_PACKAGE);
        install.setDataAndType(apk, InboxApkProvider.APK_TYPE);
        install.addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION);
        for (ResolveInfo handler : activity.getPackageManager().queryIntentActivities(install, PackageManager.MATCH_DEFAULT_ONLY)) {
            int flags = handler.activityInfo.applicationInfo.flags;
            if ((flags & (ApplicationInfo.FLAG_SYSTEM | ApplicationInfo.FLAG_UPDATED_SYSTEM_APP)) != 0) {
                install.setClassName(handler.activityInfo.packageName, handler.activityInfo.name);
                try {
                    activity.startActivity(install);
                    record(operation, OPENED);
                    return;
                } catch (ActivityNotFoundException | SecurityException unavailable) {
                    break;
                }
            }
        }
        record(operation, FAILED);
        report.accept("系统没有可用的安装界面，或无法读取该 APK。");
    }

    private void refreshWireless() {
        boolean supported = Wireless.supported(this);
        boolean unsupported = Wireless.state(this) == WirelessSupport.State.UNSUPPORTED;
        Boolean current = Wireless.readEnabled(this);
        Pairing peer = Pairing.current(this);
        boolean connected = peer != null && WirelessHeartbeat.connected(peer.pin);
        boolean serviceReady = Wireless.refreshService(current, connected);
        boolean waiting = supported && Wireless.awaitingConfirmation();
        boolean wasWaiting = wirelessWasWaiting;
        boolean rolledBack = !waiting && supported && Wireless.settingsRequired();
        SharedPreferences stored = getSharedPreferences("wireless-flow", MODE_PRIVATE);
        boolean lastKnownReady = stored.getBoolean("ready", false);
        WirelessFlow.Input input = new WirelessFlow.Input();
        input.supported = supported;
        input.unsupported = unsupported;
        input.rawEnabled = current;
        input.serviceReady = serviceReady;
        input.confirming = Wireless.awaitingConfirmation();
        input.connected = connected;
        input.rolledBack = rolledBack;
        input.serviceProbePending = Wireless.serviceProbePending();
        input.lastKnownReady = lastKnownReady;
        WirelessFlow.View view = WirelessFlow.resolve(input);
        wirelessView = view;
        wirelessWasWaiting = view.waiting;
        if (view.rememberReady && !lastKnownReady) {
            stored.edit().putBoolean("ready", true).apply();
        } else if (view.clearMemory && lastKnownReady) {
            stored.edit().remove("ready").apply();
        }
        wirelessStatus.setText(view.badge);
        wirelessDetail.setText(WirelessSettings.brief(view));
        setDot(wirelessDot, wirelessStatus);
        wirelessAction.setEnabled(view.actionEnabled);
        automaticWireless.setChecked(Wireless.automatic(this));
        automaticWireless.setEnabled(view.supported);
        wirelessAction.setText(view.actionLabel);
        styleButton(wirelessAction, view.ready);
        if (wasWaiting && !view.waiting && !view.completionNotice.isEmpty()) {
            showNotice(view.completionNotice);
        }
    }

    private static String wirelessFailure(IllegalStateException error) {
        return WirelessFlow.failureMessage(error);
    }

    private int iconId(String name) {
        return getResources().getIdentifier(name, "drawable", getPackageName());
    }

    private void setButtonIcon(Button button, String name) {
        android.graphics.drawable.Drawable icon = getDrawable(iconId(name)).mutate();
        icon.setBounds(0, 0, dp(24), dp(24));
        button.setCompoundDrawablePadding(dp(8));
        button.setCompoundDrawables(icon, null, null, null);
    }

    private LinearLayout statusRow(boolean wireless) {
        LinearLayout row = new LinearLayout(this);
        row.setOrientation(LinearLayout.HORIZONTAL);
        View dot = new View(this);
        LinearLayout.LayoutParams dotParams = new LinearLayout.LayoutParams(dp(8), dp(8));
        dotParams.topMargin = dp(6);
        dotParams.leftMargin = dp(8);
        dotParams.rightMargin = dp(20);
        row.addView(dot, dotParams);
        LinearLayout labels = new LinearLayout(this);
        labels.setOrientation(LinearLayout.VERTICAL);
        TextView title = text("", 15);
        title.setTypeface(null, Typeface.BOLD);
        TextView detail = text("", 13);
        detail.setTextColor(0xff747b84);
        labels.addView(title);
        add(labels, detail, 4);
        row.addView(labels, new LinearLayout.LayoutParams(0, -2, 1));
        if (wireless) { wirelessDot = dot; wirelessStatus = title; wirelessDetail = detail; }
        else { directDot = dot; directStatus = title; directDetail = detail; }
        return row;
    }

    private void setDot(View dot, TextView status) {
        GradientDrawable shape = new GradientDrawable();
        shape.setShape(GradientDrawable.OVAL);
        int ink = WirelessSettings.badge(status.getText().toString()).ink;
        shape.setColor(ink);
        status.setTextColor(ink);
        dot.setBackground(shape);
    }

    private void separator(LinearLayout body, int margin) {
        View line = new View(this);
        line.setBackgroundColor(0xffe3e5e8);
        LinearLayout.LayoutParams params = new LinearLayout.LayoutParams(-1, dp(1));
        params.topMargin = dp(margin);
        body.addView(line, params);
    }

    private android.graphics.drawable.Drawable roundGlyph(String name) {
        GradientDrawable circle = new GradientDrawable();
        circle.setShape(GradientDrawable.OVAL);
        circle.setSize(dp(32), dp(32));
        circle.setColor(0xffeaf3ff);
        android.graphics.drawable.Drawable glyph = getDrawable(iconId(name)).mutate();
        glyph.setTint(0xff0068da);
        android.graphics.drawable.LayerDrawable result = new android.graphics.drawable.LayerDrawable(
                new android.graphics.drawable.Drawable[]{circle, glyph});
        result.setLayerSize(1, dp(19), dp(19));
        result.setLayerGravity(1, Gravity.CENTER);
        result.setBounds(0, 0, dp(32), dp(32));
        return result;
    }

    private LinearLayout withHelp(View control, String title, java.util.function.Supplier<String> detail) {
        LinearLayout row = new LinearLayout(this);
        row.setGravity(Gravity.CENTER_VERTICAL);
        ImageView icon = new ImageView(this);
        icon.setImageDrawable(roundGlyph(control == automaticWireless ? "connection_wifi" : "line_folder"));
        icon.setPadding(0, 0, dp(10), 0);
        row.addView(icon, new LinearLayout.LayoutParams(dp(28), dp(18)));
        row.addView(text(title, 15));
        ImageView help = helpButton(title, detail);
        row.addView(help, new LinearLayout.LayoutParams(dp(48), dp(48)));
        row.addView(new View(this), new LinearLayout.LayoutParams(0, 1, 1));
        row.addView(control, new LinearLayout.LayoutParams(control == automaticWireless ? -2 : dp(116), dp(48)));
        return row;
    }

    private ImageView helpButton(String title, java.util.function.Supplier<String> detail) {
        ImageView help = new ImageView(this);
        help.setImageDrawable(roundGlyph("line_question"));
        help.setContentDescription(title + "说明");
        help.setFocusable(true);
        help.setOnClickListener(v -> confirm(HELP, "line_question", title + "说明",
                detail.get(), "知道了", null, null));
        lift(help);
        return help;
    }

    private void section(LinearLayout body, String title, String icon) {
        section(body, title, icon, null);
    }

    private void section(LinearLayout body, String title, String icon, java.util.function.Supplier<String> detail) {
        LinearLayout row = new LinearLayout(this);
        row.setGravity(Gravity.CENTER_VERTICAL);
        ImageView image = new ImageView(this);
        image.setImageDrawable(roundGlyph(icon));
        row.addView(image, new LinearLayout.LayoutParams(dp(32), dp(32)));
        TextView label = text(title, 20);
        label.setTypeface(null, Typeface.BOLD);
        LinearLayout.LayoutParams params = new LinearLayout.LayoutParams(-2, -2);
        params.leftMargin = dp(12);
        row.addView(label, params);
        if (detail != null) row.addView(helpButton(title, detail), new LinearLayout.LayoutParams(dp(48), dp(48)));
        add(body, row, 22);
    }

    private Button rowButton(String label, String icon, Runnable action) {
        Button result = button(label, action);
        result.setMinHeight(dp(49));
        result.setGravity(Gravity.CENTER_VERTICAL | Gravity.START);
        result.setPadding(dp(12), 0, dp(12), 0);
        result.setCompoundDrawablePadding(dp(12));
        android.graphics.drawable.Drawable drawable = getDrawable(iconId(icon)).mutate();
        drawable.setBounds(0, 0, dp(24), dp(24));
        android.graphics.drawable.Drawable chevron = getDrawable(iconId("chevron")).mutate();
        chevron.setBounds(0, 0, dp(24), dp(24));
        result.setCompoundDrawables(drawable, null, chevron, null);
        return result;
    }

    private static final int[][] BUTTON_STATES = {
            {-android.R.attr.state_enabled}, {android.R.attr.state_pressed},
            {android.R.attr.state_hovered}, {android.R.attr.state_focused}, {}
    };
    private static final int[] BUTTON_COLORS = {ActionColors.DISABLED, ActionColors.PRESSED,
            ActionColors.HOVERED, ActionColors.HOVERED, ActionColors.NORMAL};

    private void styleButton(Button button, boolean danger) {
        if (Boolean.valueOf(danger).equals(button.getTag())) return;
        button.setTag(danger);
        ColorStateList ink = buttonInk(danger);
        button.setTextColor(ink);
        button.setCompoundDrawableTintList(ink);
        button.setBackground(buttonBackground(danger));
    }

    private ColorStateList buttonInk(boolean danger) {
        int[] colors = new int[BUTTON_COLORS.length];
        for (int i = 0; i < colors.length; i++) colors[i] = ActionColors.ink(danger, BUTTON_COLORS[i]);
        return new ColorStateList(BUTTON_STATES, colors);
    }

    private StateListDrawable buttonBackground(boolean danger) {
        StateListDrawable states = new StateListDrawable();
        for (int i = 0; i < BUTTON_STATES.length; i++) {
            int state = BUTTON_COLORS[i];
            GradientDrawable shape = new GradientDrawable();
            shape.setColor(ActionColors.fill(danger, state));
            shape.setCornerRadius(dp(8));
            shape.setStroke(dp(1), ActionColors.border(danger, state));
            states.addState(BUTTON_STATES[i], shape);
        }
        return states;
    }

    private TextView text(String value, int size) {
        TextView text = new TextView(this);
        text.setText(value);
        text.setTextSize(size);
        text.setTextColor(Color.rgb(31, 48, 72));
        return text;
    }

    private void add(LinearLayout body, View view, int topMargin) {
        LinearLayout.LayoutParams layout = new LinearLayout.LayoutParams(-1, -2);
        layout.topMargin = dp(topMargin);
        body.addView(view, layout);
    }

    private void showNotice(String message) {
        if (getPackageName().equals(getCallingPackage())) setResult(RESULT_OK, new Intent().putExtra("spatialNotice", message));
        notice.removeCallbacks(hideNotice);
        notice.setText(message);
        notice.setVisibility(View.VISIBLE);
        notice.postDelayed(hideNotice, 4000);
    }

    private int dp(int value) {
        return Math.round(value * getResources().getDisplayMetrics().density);
    }
}
