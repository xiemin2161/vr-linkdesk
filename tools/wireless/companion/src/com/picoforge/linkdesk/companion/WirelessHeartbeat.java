package com.picoforge.linkdesk.companion;

import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.os.SystemClock;

public final class WirelessHeartbeat extends BroadcastReceiver {
    // Receiver and panel both run on the main thread. Never persist across boots.
    private static String contactPin;
    private static long lastContact;

    static volatile String awakeRevision = "";

    @Override public void onReceive(Context context, Intent intent) {
        String action = intent.getAction();
        if ("com.picoforge.linkdesk.companion.WIRELESS_TLS_PORT".equals(action)) {
            if (!isOrderedBroadcast()) return;
            String pin = intent.getStringExtra("pin");
            String nonce = intent.getStringExtra("nonce");
            String proof = intent.getStringExtra("proof");
            PendingResult reply = goAsync();
            new Thread(() -> {
                int port = 0;
                try {
                    if (Pairing.pairingStatus(context, pin, nonce, proof) == 1) {
                        int candidate = Wireless.currentTlsPort(context);
                        if (candidate > 0 && Pairing.pairingStatus(context, pin, nonce, proof) == 1)
                            port = candidate;
                    }
                } catch (RuntimeException unavailable) {
                    // Never return stale data when the headset cannot verify the request.
                } finally {
                    reply.setResultCode(port > 0 ? 1 : 0);
                    reply.setResultData(port > 0 ? "tls:" + port : null);
                    reply.finish();
                }
            }, "linkdesk-tls-port").start();
            return;
        }
        if ("com.picoforge.linkdesk.companion.WIRELESS_ARM".equals(action)) {
            Wireless.setRefusedNetwork(context, 0);
            WirelessKeepOnJob.start(context);
            if (isOrderedBroadcast()) setResultCode(1);
            return;
        }
        if ("com.picoforge.linkdesk.companion.WIRELESS_STOP".equals(action)) {
            if (isOrderedBroadcast()) {
                synchronized (Pairing.class) {
                    Pairing peer = Pairing.current(context);
                    boolean paused = peer != null && peer.pin.equals(intent.getStringExtra("pin"))
                            && Wireless.pauseFromDesktop(context, peer.pin, peer.token,
                                    intent.getStringExtra("timestamp"), intent.getStringExtra("proof"));
                    setResultCode(paused ? 1 : 0);
                }
            }
            return;
        }
        boolean release = "com.picoforge.linkdesk.companion.PAIRING_RELEASE".equals(action);
        if (release || "com.picoforge.linkdesk.companion.PAIRING_STATUS".equals(action)) {
            if (isOrderedBroadcast()) {
                String pin = intent.getStringExtra("pin");
                String nonce = intent.getStringExtra("nonce");
                String proof = intent.getStringExtra("proof");
                Pairing revoked;
                int result;
                synchronized (Pairing.class) {
                    revoked = release ? Pairing.current(context) : null;
                    result = release ? Pairing.releasePairing(context, pin, nonce, proof)
                            : Pairing.pairingStatus(context, pin, nonce, proof);
                    if (result != 0) setResultData(Pairing.revision(context));
                    setResultCode(result);
                }
                if (revoked != null && result == 1) {
                    clear(revoked.pin);
                    DirectJob.stop(context, revoked);
                    DirectJob.startRevocations(context);
                    HeadsetOperation.record(HeadsetOperation.Op.PAIR_REMOVE, HeadsetOperation.Step.COMPLETED);
                }
            }
            return;
        }
        if ("com.picoforge.linkdesk.companion.PAIRING_CONFIRMATION".equals(action)) {
            if (isOrderedBroadcast() && Pairing.confirmsPairing(context, intent.getStringExtra("pin"),
                    intent.getStringExtra("nonce"), intent.getStringExtra("proof"), intent.getStringExtra("host"))) {
                setResultCode(1);
            }
            return;
        }
        // Only invalidate cached state. Never take a setting value from a broadcast.
        if ("com.picoforge.linkdesk.companion.AWAKE_CHANGED".equals(intent.getAction())) {
            awakeRevision = java.util.UUID.randomUUID().toString();
            return;
        }
        String pin = intent.getStringExtra("pin");
        String proof = intent.getStringExtra("proof");
        String stamp = intent.getStringExtra("timestamp");
        if (stamp == null || !stamp.matches("[0-9]{13}") || !intent.hasExtra("online")) return;
        long timestamp = Long.parseLong(stamp);
        boolean online = intent.getBooleanExtra("online", false);
        if (!Pairing.acceptHeartbeat(context, pin, timestamp, online, proof,
                intent.getStringExtra("computerName"), intent.getStringExtra("nameProof"))) return;
        if (online && Wireless.enabled(context)) {
            contactPin = pin;
            lastContact = SystemClock.elapsedRealtime();
        } else clear(pin);
        if (isOrderedBroadcast()) setResultCode(1);
    }

    static void clear(String pin) {
        if (pin.equals(contactPin)) reset();
    }

    static boolean connected(String pin) {
        return pin.equals(contactPin) && SystemClock.elapsedRealtime() - lastContact < 30_000;
    }

    static void reset() { contactPin = null; }
}
