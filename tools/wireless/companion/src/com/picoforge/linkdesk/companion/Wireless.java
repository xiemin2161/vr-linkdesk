package com.picoforge.linkdesk.companion;

import android.content.Context;
import android.content.pm.PackageManager;
import android.provider.Settings;
import android.net.ConnectivityManager;
import android.net.NetworkCapabilities;
import android.net.nsd.NsdManager;
import android.net.nsd.NsdServiceInfo;
import android.os.SystemClock;
import java.io.BufferedReader;
import java.io.IOException;
import java.io.InputStreamReader;
import java.net.InetSocketAddress;
import java.net.NetworkInterface;
import java.net.Socket;
import java.util.ArrayList;
import java.util.List;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.ExecutionException;
import java.util.concurrent.FutureTask;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.TimeoutException;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.concurrent.atomic.AtomicInteger;

import static com.picoforge.linkdesk.companion.HeadsetOperation.Op.*;
import static com.picoforge.linkdesk.companion.HeadsetOperation.Step.*;
import static com.picoforge.linkdesk.companion.HeadsetOperation.record;

final class Wireless {
    private static final String KEY = "adb_wifi_enabled";
    private static final String USB_DEBUGGING_KEY = "adb_enabled";
    private static final long CONFIRMATION_MS = 7500;
    private static final long SERVICE_CONFIRMATION_MS = 15000;
    private static final long MIN_SETTLE_MS = 2000;
    private static final long POLL_MS = 750;
    private static final long SERVICE_CACHE_MS = 7000;
    private static final long PROBE_RETRY_MS = 2000;
    private static final int SWITCH_RETRIES = 3;

    static boolean supported(Context c) {
        return state(c) == WirelessSupport.State.READY;
    }

    static WirelessSupport.State state(Context c) {
        return WirelessSupport.state(android.os.Build.MODEL, android.os.Build.VERSION.SDK_INT,
                c.checkSelfPermission("android.permission.WRITE_SECURE_SETTINGS") == PackageManager.PERMISSION_GRANTED);
    }

    static boolean enabled(Context c) {
        return Boolean.TRUE.equals(readEnabled(c));
    }

    static Boolean readEnabled(Context c) {
        try {
            int value = Settings.Global.getInt(c.getContentResolver(), KEY, -1);
            return value == 0 || value == 1 ? Boolean.valueOf(value == 1) : null;
        } catch (SecurityException blocked) {
            return null;
        }
    }

    static Boolean usbDebuggingEnabled(Context c) {
        try {
            int value = Settings.Global.getInt(c.getContentResolver(), USB_DEBUGGING_KEY, -1);
            return value == 0 || value == 1 ? Boolean.valueOf(value == 1) : null;
        } catch (SecurityException blocked) {
            return null;
        }
    }

    static boolean automatic(Context c) {
        return supported(c) && automaticPreference(c);
    }

    static boolean automaticPreference(Context c) {
        return c.getSharedPreferences("wireless", 0).getBoolean("automatic", false);
    }

    static long refusedNetwork(Context c) {
        // Android may reuse network handles on the next boot. Do not carry a
        // previous boot's rollback into a new network session.
        int boot = bootCount(c);
        android.content.SharedPreferences prefs = c.getSharedPreferences("wireless-background", 0);
        if (prefs.getLong("refused_boot", -2) != boot) return 0;
        return prefs.getLong("refused_network", 0);
    }

    private static int bootCount(Context c) {
        try {
            return Settings.Global.getInt(c.getContentResolver(), "boot_count", -1);
        } catch (SecurityException hidden) {
            return -1;
        }
    }

    static void setRefusedNetwork(Context c, long handle) {
        c.getSharedPreferences("wireless-background", 0).edit()
                .putLong("refused_boot", bootCount(c))
                .putLong("refused_network", handle).commit();
    }

    private static void clearRefusedNetwork(Context c) {
        setRefusedNetwork(c, 0);
    }

    static synchronized void setAutomatic(Context c, boolean value) {
        saveAutomatic(c, value, false);
    }

    private static void saveAutomatic(Context c, boolean value, boolean closingWireless) {
        HeadsetOperation.Op operation = value ? WIRELESS_AUTO_PREFERENCE_ON : WIRELESS_AUTO_PREFERENCE_OFF;
        record(operation, REQUESTED);
        requirePermission(c, operation);
        android.content.SharedPreferences prefs = c.getSharedPreferences("wireless", 0);
        android.content.SharedPreferences.Editor edit = prefs.edit();
        // Closing the radio pauses recovery. Only an explicit switch-off persists an opt-out.
        if (closingWireless && prefs.getBoolean("automatic", true)) edit.remove("automatic");
        else edit.putBoolean("automatic", value);
        if (!edit.commit()) {
            record(operation, FAILED);
            throw new IllegalStateException("无法保存自动开启设置，请重试。");
        }
        record(operation, SAVED);
        if (value) {
            clearRefusedNetwork(c);
            WirelessKeepOnJob.start(c);
        } else {
            if (enableOperation == WIRELESS_AUTOMATIC_ENABLE) cancelEnable();
            WirelessKeepOnJob.stop(c);
        }
        if (value && !awaitingConfirmation() && !enabled(c)) {
            cancelEnable();
            resume(c);
        }
    }

    static synchronized boolean pauseFromDesktop(Context c, String pin, String token, String stamp, String proof) {
        if (stamp == null || !stamp.matches("[0-9]{13}")) return false;
        long timestamp = Long.parseLong(stamp);
        android.content.SharedPreferences prefs = c.getSharedPreferences("wireless", 0);
        if (!HeartbeatProof.stopsWireless(pin, token, timestamp, proof,
                System.currentTimeMillis(), prefs.getLong("stop_timestamp", 0))) return false;
        record(WIRELESS_DESKTOP_PAUSE, REQUESTED);
        boolean saved = prefs.edit().putBoolean("automatic", false).putLong("stop_timestamp", timestamp)
                .putString("stop_pin", pin).commit();
        record(WIRELESS_DESKTOP_PAUSE, saved ? SAVED : FAILED);
        if (saved) {
            cancelEnable();
            WirelessKeepOnJob.stop(c);
        }
        return saved;
    }

    static String confirmedStop(Context c, String pin) {
        android.content.SharedPreferences prefs = c.getSharedPreferences("wireless", 0);
        if (!pin.equals(prefs.getString("stop_pin", "")) || automaticPreference(c)
                || !Boolean.FALSE.equals(readEnabled(c))) return null;
        return Long.toString(prefs.getLong("stop_timestamp", 0));
    }

    private static long requestedAt;
    private static boolean pending;
    private static boolean settingsRequired;
    private static boolean stableSwitchOn;
    private static boolean verifiedService;
    private static HeadsetOperation.Op enableOperation;
    private static boolean probing;
    private static long nextProbeAt;
    private static long verifiedLocalUntil;
    private static long probeRevision;
    private static long enableRevision;
    private static volatile Runnable serviceObserver;
    private static volatile Context appContext;
    private static Context manualContext;
    private static int discoveredTlsPort;
    private static long discoveredTlsUntil;
    private static final Object TLS_DISCOVERY_LOCK = new Object();
    private static FutureTask<Integer> tlsProbe;
    private static final String TLS_SERVICE = "_adb-tls-connect._tcp.";
    static java.util.function.BooleanSupplier serviceProbe = Wireless::localTlsListening;

    static synchronized void watch(Runnable observer) {
        serviceObserver = observer;
    }

    static synchronized void unwatch(Runnable observer) {
        if (serviceObserver == observer) serviceObserver = null;
    }

    private static void notifyServiceChanged() {
        Runnable observer = serviceObserver;
        if (observer != null) observer.run();
    }

    static synchronized boolean awaitingConfirmation() {
        return pending;
    }

    static synchronized boolean settingsRequired() {
        return settingsRequired;
    }

    static synchronized void settingsUnavailable() {
        settingsRequired = false;
    }

    private static void rememberContext(Context context) {
        if (context == null || appContext != null) return;
        Context application = context.getApplicationContext();
        appContext = application != null ? application : context;
    }

    // The settings provider acknowledges writes before Android handles network consent.
    // Keep tracking the attempt after rollback: the user may approve the network later.
    static synchronized void observe(Boolean enabled, boolean serviceReady) {
        boolean switchOn = Boolean.TRUE.equals(enabled);
        if (enableOperation == null) return;
        long now = SystemClock.elapsedRealtime();
        long elapsed = now - requestedAt;
        if (serviceReady) verifiedLocalUntil = Math.max(verifiedLocalUntil, now + SERVICE_CACHE_MS);
        if (pending && elapsed < MIN_SETTLE_MS) return;
        if (serviceReady && !Boolean.FALSE.equals(enabled)) {
            pending = false;
            settingsRequired = false;
            stableSwitchOn = true;
            if (!verifiedService) record(enableOperation, SERVICE_READY);
            verifiedService = true;
            if (enableOperation == WIRELESS_MANUAL_ENABLE && manualContext != null) {
                rememberAutomatic(manualContext);
                manualContext = null;
            }
            return;
        }
        if (pending) {
            if (Boolean.FALSE.equals(enabled) && elapsed >= CONFIRMATION_MS) {
                pending = false;
                stableSwitchOn = false;
                verifiedService = false;
                settingsRequired = true;
                record(enableOperation, ROLLED_BACK);
                return;
            }
            if (elapsed >= SERVICE_CONFIRMATION_MS) {
                pending = false;
                stableSwitchOn = false;
                verifiedService = false;
                settingsRequired = true;
                record(enableOperation, Boolean.FALSE.equals(enabled) ? ROLLED_BACK : SERVICE_UNVERIFIED);
            }
            return;
        }
        if (!switchOn && stableSwitchOn) {
            record(enableOperation, ROLLED_BACK);
            settingsRequired = true;
        } else if (switchOn && stableSwitchOn) {
            record(enableOperation, SERVICE_UNVERIFIED);
        }
        stableSwitchOn = false;
        verifiedService = false;
    }

    static synchronized boolean refreshService(Boolean enabled, boolean desktopVerified) {
        long now = SystemClock.elapsedRealtime();
        boolean switchOn = Boolean.TRUE.equals(enabled);
        boolean probeAllowed = enabled == null || switchOn;
        if (!probeAllowed) {
            clearLocalService();
        } else if (!desktopVerified && now >= verifiedLocalUntil && !probing && now >= nextProbeAt) {
            probing = true;
            nextProbeAt = now + PROBE_RETRY_MS;
            long revision = probeRevision;
            new Thread(() -> {
                boolean listening = false;
                try {
                    listening = serviceProbe.getAsBoolean();
                } catch (RuntimeException ignored) {
                    // Treat an unavailable probe as not ready and retry later.
                }
                synchronized (Wireless.class) {
                    probing = false;
                    if (revision == probeRevision)
                        verifiedLocalUntil = listening ? SystemClock.elapsedRealtime() + SERVICE_CACHE_MS : 0;
                }
                notifyServiceChanged();
            }, "linkdesk-wireless-ready").start();
        }
        if (probeAllowed && desktopVerified) {
            verifiedLocalUntil = Math.max(verifiedLocalUntil, now + SERVICE_CACHE_MS);
        }
        // Keep the last verified state visible while its cache is revalidated. A failed
        // probe clears the cache and notifies the UI, so degradation still happens promptly.
        boolean ready = probeAllowed && (desktopVerified || now < verifiedLocalUntil
                || (probing && verifiedLocalUntil > 0));
        observe(enabled, ready);
        return ready;
    }

    static synchronized boolean serviceProbePending() {
        return probing;
    }

    private static void clearLocalService() {
        ++probeRevision;
        verifiedLocalUntil = 0;
        nextProbeAt = 0;
    }

    // The system advertises this port only for its TLS listener. Probe just the local endpoint.
    static boolean localTlsListening() {
        return localTlsPort() != 0;
    }

    static int currentTlsPort(Context context) {
        if (!enabled(context)) return 0;
        rememberContext(context);
        int port = localTlsPort();
        return validTlsPort(port) && enabled(context) ? port : 0;
    }

    private static int localTlsPort() {
        Process reader = null;
        try {
            reader = new ProcessBuilder("/system/bin/getprop", "service.adb.tls.port").start();
            if (reader.waitFor(400, TimeUnit.MILLISECONDS) && reader.exitValue() == 0) {
                int port;
                try (BufferedReader stdout = new BufferedReader(new InputStreamReader(reader.getInputStream()))) {
                    port = Integer.parseInt(stdout.readLine());
                }
                if (validTlsPort(port) && canConnect(port)) return port;
            }
        } catch (IOException | RuntimeException unavailable) {
            // Fall through to the system mDNS advertisement.
        } catch (InterruptedException stopped) {
            Thread.currentThread().interrupt();
            return 0;
        } finally {
            if (reader != null) reader.destroy();
        }
        // The desktop query may overlap the panel's background probe. Share
        // its result without holding the lock used by UI state updates.
        FutureTask<Integer> probe;
        synchronized (TLS_DISCOVERY_LOCK) {
            if (tlsProbe == null || tlsProbe.isDone()) {
                tlsProbe = new FutureTask<>(Wireless::discoverLocalPort);
                new Thread(tlsProbe, "linkdesk-local-tls").start();
            }
            probe = tlsProbe;
        }
        try {
            return probe.get(2400, TimeUnit.MILLISECONDS);
        } catch (InterruptedException stopped) {
            Thread.currentThread().interrupt();
            return 0;
        } catch (ExecutionException | TimeoutException unavailable) {
            return 0;
        }
    }

    private static int discoverLocalPort() {
        int cached = discoveredTlsPort;
        if (cached > 0 && SystemClock.elapsedRealtime() < discoveredTlsUntil && canConnect(cached))
            return cached;
        // The resolver verifies the local interface and loopback listener.
        discoveredTlsPort = mdnsTlsPort();
        discoveredTlsUntil = SystemClock.elapsedRealtime() + SERVICE_CACHE_MS;
        return discoveredTlsPort;
    }

    private static boolean validTlsPort(int port) {
        return port > 1023 && port <= 65535 && port != 5555;
    }

    private static boolean canConnect(int port) {
        try (Socket socket = new Socket()) {
            socket.connect(new InetSocketAddress("127.0.0.1", port), 400);
            return true;
        } catch (IOException | RuntimeException unavailable) {
            return false;
        }
    }

    private static int mdnsTlsPort() {
        Context context = appContext;
        if (context == null) return 0;
        NsdManager manager;
        try {
            manager = context.getSystemService(NsdManager.class);
        } catch (RuntimeException unavailable) {
            return 0;
        }
        return manager == null ? 0 : new MdnsTlsProbe(manager).awaitPort();
    }

    private static final class MdnsTlsProbe {
        private final NsdManager manager;
        private final CountDownLatch finished = new CountDownLatch(1);
        private final List<NsdServiceInfo> services = new ArrayList<>();
        private final AtomicBoolean resolving = new AtomicBoolean();
        private final AtomicInteger port = new AtomicInteger();
        private final NsdManager.DiscoveryListener discovery = new NsdManager.DiscoveryListener() {
            @Override public void onDiscoveryStarted(String serviceType) { }
            @Override public void onServiceFound(NsdServiceInfo service) {
                if (finished.getCount() == 0) return;
                synchronized (services) { services.add(service); }
                resolveNext();
            }
            @Override public void onServiceLost(NsdServiceInfo service) { }
            @Override public void onDiscoveryStopped(String serviceType) { }
            @Override public void onStartDiscoveryFailed(String serviceType, int errorCode) {
                finished.countDown();
            }
            @Override public void onStopDiscoveryFailed(String serviceType, int errorCode) { }
        };
        private final NsdManager.ResolveListener resolver = new NsdManager.ResolveListener() {
            @Override public void onResolveFailed(NsdServiceInfo service, int errorCode) {
                resolving.set(false);
                resolveNext();
            }
            @Override public void onServiceResolved(NsdServiceInfo service) {
                int candidate = service.getPort();
                if (validTlsPort(candidate) && isLocal(service) && canConnect(candidate)) {
                    port.compareAndSet(0, candidate);
                    finished.countDown();
                    return;
                }
                resolving.set(false);
                resolveNext();
            }
        };

        MdnsTlsProbe(NsdManager manager) {
            this.manager = manager;
        }

        private static boolean isLocal(NsdServiceInfo service) {
            try {
                return service.getHost() != null && NetworkInterface.getByInetAddress(service.getHost()) != null;
            } catch (IOException | RuntimeException unavailable) {
                return false;
            }
        }

        int awaitPort() {
            try {
                manager.discoverServices(TLS_SERVICE, NsdManager.PROTOCOL_DNS_SD, discovery);
                finished.await(1600, TimeUnit.MILLISECONDS);
            } catch (InterruptedException stopped) {
                Thread.currentThread().interrupt();
            } catch (RuntimeException unavailable) {
                // Treat an unavailable discovery service as not ready and retry later.
            } finally {
                try {
                    manager.stopServiceDiscovery(discovery);
                } catch (RuntimeException unavailable) {
                    // Discovery may have failed before it was registered.
                }
            }
            return port.get();
        }

        private void resolveNext() {
            if (finished.getCount() == 0 || !resolving.compareAndSet(false, true)) return;
            NsdServiceInfo next;
            synchronized (services) {
                next = services.isEmpty() ? null : services.remove(0);
            }
            if (next == null) {
                resolving.set(false);
                return;
            }
            try {
                manager.resolveService(next, resolver);
            } catch (RuntimeException unavailable) {
                resolving.set(false);
            }
        }
    }

    private static void cancelEnable() {
        manualContext = null;
        ++enableRevision;
        if (pending && enableOperation != null) record(enableOperation, CANCELED);
        pending = false;
        enableOperation = null;
        settingsRequired = false;
        stableSwitchOn = false;
        verifiedService = false;
        clearLocalService();
    }

    static synchronized boolean requestNow(Context c) {
        return request(c, WIRELESS_MANUAL_ENABLE);
    }

    // The activity calls this on its UI thread. The first write is synchronous so
    // permission/Wi-Fi errors still show immediately; retries run off the UI thread.
    static synchronized void startManual(Context c) {
        if (pending) return;
        if (request(c, WIRELESS_MANUAL_ENABLE)) {
            rememberAutomatic(c);
            return;
        }
        if (!pending) return;
        manualContext = c.getApplicationContext();
        final long revision = enableRevision;
        final HeadsetOperation.Op operation = enableOperation;
        Thread retry = new Thread(() -> confirmSwitch(c, operation, revision),
                "linkdesk-wireless-retry");
        retry.setDaemon(true);
        retry.start();
    }

    private static void confirmSwitch(Context c, HeadsetOperation.Op operation, long revision) {
        int retries = 0;
        long deadline = SystemClock.elapsedRealtime() + SERVICE_CONFIRMATION_MS;
        while (true) {
            Boolean current;
            boolean wrote = false;
            synchronized (Wireless.class) {
                if (!pending || revision != enableRevision || enableOperation != operation) return;
                current = readEnabled(c);
                if (Boolean.FALSE.equals(current) && retries < SWITCH_RETRIES) {
                    try {
                        writeSwitch(c, true, operation);
                        retries++;
                        wrote = true;
                    } catch (IllegalStateException error) {
                        pending = false;
                        enableOperation = null;
                        record(operation, FAILED);
                        break;
                    }
                }
            }
            if (Thread.currentThread().isInterrupted()) return;
            if (wrote) {
                if (!pause()) return;
                continue;
            }
            boolean serviceReady = Boolean.TRUE.equals(current) && serviceProbe.getAsBoolean();
            boolean finished = false;
            synchronized (Wireless.class) {
                if (!pending || revision != enableRevision || enableOperation != operation) return;
                if (serviceReady) observe(Boolean.TRUE, true);
                if (!pending) {
                    finished = true;
                } else {
                    long now = SystemClock.elapsedRealtime();
                    if (now >= deadline) {
                        observe(current, false);
                        finished = true;
                    }
                }
            }
            if (finished) {
                notifyServiceChanged();
                return;
            }
            if (!pause()) return;
        }
        notifyServiceChanged();
    }

    private static synchronized void rememberAutomatic(Context c) {
        android.content.SharedPreferences preferences = c.getSharedPreferences("wireless", 0);
        // A fresh manual enable can seed the preference. Once a user opts out,
        // only the separate automatic switch may restore background recovery.
        if (preferences.contains("automatic")) {
            if (!preferences.getBoolean("automatic", false)) return;
        } else if (!preferences.edit().putBoolean("automatic", true).commit()) return;
        clearRefusedNetwork(c);
        WirelessKeepOnJob.start(c);
    }

    private static boolean pause() {
        try {
            Thread.sleep(POLL_MS);
            return true;
        } catch (InterruptedException stopped) {
            Thread.currentThread().interrupt();
            return false;
        }
    }

    // Called by WirelessKeepOnJob on a worker thread. Poll the TLS listener and only
    // rewrite the switch when Android rolls the setting back.
    static boolean enableAutomatically(Context c) {
        return enableAutomatically(c, () -> true);
    }

    static boolean enableAutomatically(Context c, java.util.function.BooleanSupplier authorized) {
        return tryAutomatic(c, authorized) == AutomaticResult.READY;
    }

    // Only a busy operation or missing Wi-Fi before the first write can be retried.
    enum AutomaticResult { READY, BUSY, WAIT_FOR_WIFI, STOP }

    static AutomaticResult tryAutomatic(Context c, java.util.function.BooleanSupplier authorized) {
        rememberContext(c);
        Boolean initial;
        synchronized (Wireless.class) {
            if (!automatic(c) || !authorized.getAsBoolean()) return AutomaticResult.STOP;
            initial = readEnabled(c);
        }
        if (Boolean.TRUE.equals(initial) && serviceProbe.getAsBoolean()) {
            synchronized (Wireless.class) {
                if (!automatic(c) || !authorized.getAsBoolean()) return AutomaticResult.STOP;
                stableSwitchOn = true;
                verifiedService = true;
                settingsRequired = false;
                verifiedLocalUntil = SystemClock.elapsedRealtime() + SERVICE_CACHE_MS;
                return AutomaticResult.READY;
            }
        }
        final long revision;
        synchronized (Wireless.class) {
            if (!automatic(c) || !authorized.getAsBoolean()) return AutomaticResult.STOP;
            if (pending) return AutomaticResult.BUSY;
            record(WIRELESS_AUTOMATIC_ENABLE, REQUESTED);
            try {
                requirePermission(c, WIRELESS_AUTOMATIC_ENABLE);
            } catch (IllegalStateException error) {
                return AutomaticResult.STOP;
            }
            try {
                requireWifi(c);
            } catch (IllegalStateException error) {
                record(WIRELESS_AUTOMATIC_ENABLE, WIFI_REQUIRED);
                return AutomaticResult.WAIT_FOR_WIFI;
            }
            WirelessHeartbeat.reset();
            clearLocalService();
            requestedAt = SystemClock.elapsedRealtime();
            pending = true;
            settingsRequired = false;
            stableSwitchOn = false;
            verifiedService = false;
            enableOperation = WIRELESS_AUTOMATIC_ENABLE;
            revision = ++enableRevision;
            record(enableOperation, WAITING);
        }
        int retries = 0;
        long deadline = SystemClock.elapsedRealtime() + SERVICE_CONFIRMATION_MS;
        while (true) {
            Boolean current;
            boolean wrote = false;
            synchronized (Wireless.class) {
                if (!pending || revision != enableRevision || enableOperation != WIRELESS_AUTOMATIC_ENABLE
                        || !automaticPreference(c) || !authorized.getAsBoolean()) {
                    if (enableOperation == WIRELESS_AUTOMATIC_ENABLE && revision == enableRevision) cancelEnable();
                    return AutomaticResult.STOP;
                }
                current = readEnabled(c);
                if (Boolean.FALSE.equals(current) && retries < SWITCH_RETRIES) {
                    try {
                        writeSwitch(c, true, WIRELESS_AUTOMATIC_ENABLE);
                        retries++;
                        wrote = true;
                    } catch (IllegalStateException error) {
                        pending = false;
                        enableOperation = null;
                        record(WIRELESS_AUTOMATIC_ENABLE, FAILED);
                        return AutomaticResult.STOP;
                    }
                }
            }
            if (wrote) {
                if (!pause()) return AutomaticResult.STOP;
                continue;
            }
            boolean serviceReady = Boolean.TRUE.equals(current) && serviceProbe.getAsBoolean();
            synchronized (Wireless.class) {
                if (!pending || revision != enableRevision || enableOperation != WIRELESS_AUTOMATIC_ENABLE
                        || !automaticPreference(c) || !authorized.getAsBoolean()) {
                    if (enableOperation == WIRELESS_AUTOMATIC_ENABLE && revision == enableRevision) cancelEnable();
                    return AutomaticResult.STOP;
                }
                if (serviceReady) {
                    pending = false;
                    enableOperation = null;
                    settingsRequired = false;
                    stableSwitchOn = true;
                    verifiedService = true;
                    verifiedLocalUntil = SystemClock.elapsedRealtime() + SERVICE_CACHE_MS;
                    record(WIRELESS_AUTOMATIC_ENABLE, SERVICE_READY);
                    notifyServiceChanged();
                    return AutomaticResult.READY;
                }
                if (SystemClock.elapsedRealtime() >= deadline) {
                    pending = false;
                    enableOperation = null;
                    settingsRequired = true;
                    record(WIRELESS_AUTOMATIC_ENABLE,
                            Boolean.FALSE.equals(current) ? ROLLED_BACK : SERVICE_UNVERIFIED);
                    notifyServiceChanged();
                    return AutomaticResult.STOP;
                }
            }
            if (!pause()) return AutomaticResult.STOP;
        }
    }

    private static boolean request(Context c, HeadsetOperation.Op operation) {
        rememberContext(c);
        if (pending) return false;
        record(operation, REQUESTED);
        requirePermission(c, operation);
        boolean switchOn = Boolean.TRUE.equals(readEnabled(c));
        if (switchOn && SystemClock.elapsedRealtime() < verifiedLocalUntil) {
            settingsRequired = false;
            stableSwitchOn = true;
            verifiedService = true;
            return true;
        }
        try {
            requireWifi(c);
        } catch (IllegalStateException error) {
            record(operation, WIFI_REQUIRED);
            throw error;
        }
        WirelessHeartbeat.reset();
        clearLocalService();
        clearRefusedNetwork(c);
        if (!switchOn) writeSwitch(c, true, operation);
        requestedAt = SystemClock.elapsedRealtime();
        pending = true;
        manualContext = null;
        settingsRequired = false;
        stableSwitchOn = false;
        verifiedService = false;
        enableOperation = operation;
        ++enableRevision;
        record(operation, WAITING);
        return false;
    }

    private static void requirePermission(Context c, HeadsetOperation.Op operation) {
        if (supported(c)) return;
        record(operation, PERMISSION_REQUIRED);
        throw new IllegalStateException("头显助手尚未完成授权，请用 USB 连接电脑完成第 2 步配对准备后重试。");
    }

    private static void requireWifi(Context c) {
        ConnectivityManager cm = c.getSystemService(ConnectivityManager.class);
        if (cm == null) return;
        try {
            // A VPN or Ethernet default network can hide a connected Wi-Fi network.
            android.net.Network[] networks = cm.getAllNetworks();
            if (networks == null) return;
            for (android.net.Network network : networks) {
                NetworkCapabilities net = cm.getNetworkCapabilities(network);
                if (net == null || net.hasTransport(NetworkCapabilities.TRANSPORT_WIFI)
                        || net.hasTransport(NetworkCapabilities.TRANSPORT_VPN)) return;
            }
        } catch (SecurityException unavailable) {
            return; // Let Android decide when network visibility is restricted.
        }
        throw new IllegalStateException("请先将头显连接到 Wi-Fi，再开启无线调试。");
    }

    private static void writeSwitch(Context c, boolean value, HeadsetOperation.Op operation) {
        try {
            if (!Settings.Global.putInt(c.getContentResolver(), KEY, value ? 1 : 0)) {
                record(operation, WRITE_REJECTED);
                throw new IllegalStateException("系统未接受无线调试设置，请保持 USB 连接后重试。");
            }
        } catch (SecurityException error) {
            record(operation, WRITE_REJECTED);
            throw new IllegalStateException("头显助手尚未完成授权，请用 USB 连接电脑完成第 2 步配对准备后重试。");
        }
        record(operation, WRITE_ACCEPTED);
    }

    static synchronized void disable(Context c) {
        record(WIRELESS_MANUAL_DISABLE, REQUESTED);
        requirePermission(c, WIRELESS_MANUAL_DISABLE);
        writeSwitch(c, false, WIRELESS_MANUAL_DISABLE);
        cancelEnable();
        saveAutomatic(c, false, true);
        if (!Boolean.FALSE.equals(readEnabled(c))) {
            record(WIRELESS_MANUAL_DISABLE, SWITCH_UNVERIFIED);
            throw new IllegalStateException("系统尚未确认关闭无线调试，请保持连接后重试。");
        }
        record(WIRELESS_MANUAL_DISABLE, SWITCH_OFF);
    }

    static synchronized void resume(Context c) {
        rememberContext(c);
        nextProbeAt = 0;
        verifiedLocalUntil = 0;
        Boolean current = readEnabled(c);
        if (!pending || Boolean.FALSE.equals(current)) observe(current, false);
        if (enableOperation == null && !settingsRequired && Boolean.FALSE.equals(current) && automatic(c)) {
            request(c, WIRELESS_AUTOMATIC_ENABLE);
        }
    }
}
