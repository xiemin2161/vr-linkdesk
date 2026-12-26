"""Exercise actual Pairing persistence without an Android device."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
from datetime import datetime, timezone

HERE = Path(__file__).resolve().parent
PROJECT = HERE.parents[3]
WORK = PROJECT / '.codex/work/unpair-revocation-test'
WORK.mkdir(parents=True, exist_ok=True)
JAVA = Path(os.environ.get('JAVA_HOME', PROJECT.parents[2] / 'environment/java/temurin-17/Contents/Home')) / 'bin'
state = WORK / 'cleanup-state.json'
state.write_text(json.dumps({'taskId': WORK.name, 'status': 'running', 'startedAtUtc': datetime.now(timezone.utc).isoformat()}))
STUBS = {
'android/util/Log.java': 'package android.util; public class Log { public static int i(String tag, String line){ return 0; } }',
'android/content/Context.java': '''package android.content; public class Context { public static final int MODE_PRIVATE=0; private final SharedPreferences prefs=new SharedPreferences(); public SharedPreferences getSharedPreferences(String x,int y){return prefs;} }''',
'android/content/SharedPreferences.java': '''package android.content; import java.util.*; public class SharedPreferences { private final Map<String,Object> m=new HashMap<>(); public Map<String,?> getAll(){return new HashMap<>(m);} public String getString(String k,String d){return (String)m.getOrDefault(k,d);} public int getInt(String k,int d){return (Integer)m.getOrDefault(k,d);} public long getLong(String k,long d){return (Long)m.getOrDefault(k,d);} public boolean getBoolean(String k,boolean d){return (Boolean)m.getOrDefault(k,d);} public boolean contains(String k){return m.containsKey(k);} public Editor edit(){return new Editor();} public class Editor { private final Map<String,Object> changes=new HashMap<>(); public Editor putString(String k,String v){changes.put(k,v);return this;} public Editor putInt(String k,int v){changes.put(k,v);return this;} public Editor putLong(String k,long v){changes.put(k,v);return this;} public Editor putBoolean(String k,boolean v){changes.put(k,v);return this;} public Editor remove(String k){changes.put(k,null);return this;} public boolean commit(){for(Map.Entry<String,Object> e:changes.entrySet()){if(e.getValue()==null)m.remove(e.getKey());else m.put(e.getKey(),e.getValue());}return true;} public void apply(){commit();} } }''',
'android/content/Intent.java': '''package android.content;
import java.util.HashMap;
public class Intent {
    private final HashMap<String, String> extras = new HashMap<>();
    private final HashMap<String, Boolean> flags = new HashMap<>();
    private String action;
    public Intent setAction(String value) { action = value; return this; }
    public String getAction() { return action; }
    public Intent putExtra(String key, String value) { extras.put(key, value); return this; }
    public Intent putExtra(String key, boolean value) { flags.put(key, value); return this; }
    public String getStringExtra(String key) { return extras.get(key); }
    public boolean hasExtra(String key) { return extras.containsKey(key) || flags.containsKey(key); }
    public boolean getBooleanExtra(String key, boolean fallback) { return flags.getOrDefault(key, fallback); }
    public void removeExtra(String key) { extras.remove(key); flags.remove(key); }
}''',
'android/content/BroadcastReceiver.java': '''package android.content;
public abstract class BroadcastReceiver {
    private int result;
    private String data;
    public abstract void onReceive(Context context, Intent intent);
    public boolean isOrderedBroadcast() { return true; }
    public void setResultCode(int code) { result = code; }
    public int getResultCode() { return result; }
    public void setResultData(String value) { data = value; }
    public String getResultData() { return data; }
    private java.util.concurrent.CountDownLatch finished;
    public class PendingResult {
        public void setResultCode(int code) { result = code; }
        public void setResultData(String value) { data = value; }
        public void finish() { finished.countDown(); }
    }
    public PendingResult goAsync() {
        finished = new java.util.concurrent.CountDownLatch(1);
        return new PendingResult();
    }
    public boolean awaitReply() throws InterruptedException {
        return finished.await(2, java.util.concurrent.TimeUnit.SECONDS);
    }
}''',
'com/picoforge/linkdesk/companion/DirectJob.java': '''package com.picoforge.linkdesk.companion;
import android.content.Context;
final class DirectJob {
    static Pairing cancelled;
    static int retries;
    static void stop(Context context, Pairing peer) { cancelled = peer; }
    static void startRevocations(Context context) { retries++; }
}''',
'com/picoforge/linkdesk/companion/Wireless.java': '''package com.picoforge.linkdesk.companion;
import android.content.Context;
final class Wireless {
    static int refused;
    static int probes;
    static int currentTlsPort(Context context) { probes++; return 37435; }
    static boolean enabled(Context context) { return false; }
    static void setRefusedNetwork(Context context, long handle) { refused = (int) handle; }
    static boolean pauseFromDesktop(Context context, String pin, String token, String stamp, String proof) {
        return false;
    }
}''',
'com/picoforge/linkdesk/companion/WirelessKeepOnJob.java': '''package com.picoforge.linkdesk.companion;
import android.content.Context;
final class WirelessKeepOnJob {
    static int starts;
    static void start(Context context) { starts++; }
}''',
'android/os/SystemClock.java': '''package android.os;
public class SystemClock {
    public static long now;
    public static long elapsedRealtime() { return now; }
}''',
'com/picoforge/linkdesk/companion/RevocationPersistenceTest.java': r'''
package com.picoforge.linkdesk.companion;

import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.os.SystemClock;
import java.nio.charset.StandardCharsets;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.FutureTask;
import javax.crypto.Mac;
import javax.crypto.spec.SecretKeySpec;

public class RevocationPersistenceTest {
    private static final String PIN = "a".repeat(64);
    private static final String TOKEN = "b".repeat(64);
    private static final String OTHER_PIN = "c".repeat(64);
    private static final String OTHER_TOKEN = "d".repeat(64);
    private static final String NONCE = "e".repeat(64);
    private static final String NEW_TOKEN = "f".repeat(64);
    private static final String HOST = "192.168.1.2";
    private static final String OTHER_HOST = "192.168.1.3";

    static void check(boolean ok, String message) {
        if (!ok) throw new AssertionError(message);
    }

    static String sign(String token, String payload) throws Exception {
        Mac mac = Mac.getInstance("HmacSHA256");
        mac.init(new SecretKeySpec(token.getBytes(StandardCharsets.UTF_8), "HmacSHA256"));
        byte[] bytes = mac.doFinal(payload.getBytes(StandardCharsets.UTF_8));
        StringBuilder hex = new StringBuilder();
        for (byte value : bytes) hex.append(String.format("%02x", value & 255));
        return hex.toString();
    }

    static String proof(String action, String pin, String token) throws Exception {
        return sign(token, "VRLinkDeskPairing" + action + "/v1\n" + pin + "\n" + NONCE);
    }

    static int status(Context context, String pin, String token) throws Exception {
        return Pairing.pairingStatus(context, pin, NONCE, proof("Confirmation", pin, token));
    }

    static Pairing offer(Context context, String host, String pin, String token, String revision) {
        return offer(context, host, pin, token, revision, false);
    }

    static Pairing offer(Context context, String host, String pin, String token, String revision, boolean replace) {
        Intent intent = new Intent().putExtra("host", host).putExtra("pin", pin).putExtra("token", token);
        if (revision != null) intent.putExtra("pairingRevision", revision)
                .putExtra("pairingRequestedAt", Long.toString(System.currentTimeMillis()));
        if (replace) intent.putExtra("replaceExisting", true);
        Pairing request = Pairing.from(context, intent);
        check(!intent.hasExtra("token") && !intent.hasExtra("pairingRevision")
                && !intent.hasExtra("pairingRequestedAt") && !intent.hasExtra("replaceExisting"), "consume intent");
        return request;
    }

    static void replaceBound() throws Exception {
        Context c = new Context();
        Pairing first = offer(c, HOST, PIN, TOKEN, Pairing.revision(c)).save(c);
        check(first != null && first.isActive(c), "initial binding");
        Pairing denied = offer(c, OTHER_HOST, OTHER_PIN, NEW_TOKEN, Pairing.revision(c));
        check(denied.checkRequest(c) == Pairing.REQUEST_BOUND && denied.save(c) == null && first.isActive(c),
                "ordinary request cannot replace an existing computer");
        Pairing canceled = offer(c, OTHER_HOST, OTHER_PIN, NEW_TOKEN, Pairing.revision(c), true);
        check(canceled.checkRequest(c) == Pairing.REQUEST_REPLACE && first.isActive(c),
                "replacement is shown as an explicit request and does not mutate before approval");
        Pairing approved = offer(c, OTHER_HOST, OTHER_PIN, NEW_TOKEN, Pairing.revision(c), true);
        Pairing second = approved.save(c);
        check(second != null && second.pin.equals(OTHER_PIN) && second.isActive(c)
                        && second.jobId != first.jobId && Pairing.current(c).pin.equals(OTHER_PIN),
                "approved replacement atomically binds the new computer");
        check(!first.isActive(c) && !first.forget(c) && status(c, OTHER_PIN, NEW_TOKEN) == 1
                        && status(c, PIN, TOKEN) == 2 && Pairing.revocations(c).size() == 1,
                "replaced computer is revoked rather than kept active");
        long stamp = System.currentTimeMillis();
        String oldHeartbeat = sign(TOKEN, "VRLinkDeskWirelessHeartbeat/v1\n" + PIN + "\n" + stamp + "\ntrue");
        check(!Pairing.acceptHeartbeat(c, PIN, stamp, true, oldHeartbeat, null, null),
                "replaced computer cannot keep using its old credential");
        check(approved.save(c) == null && canceled.save(c) == null,
                "replacement approval cannot be replayed or committed twice");
    }

    static void migration() throws Exception {
        Context c = new Context();
        SharedPreferences settings = Pairing.settings(c);
        settings.edit().putString("host", HOST).putString("pin", PIN).putString("token", TOKEN)
                .putBoolean("active", true).putString("received_job", "previous").commit();
        Pairing legacy = Pairing.current(c);
        check(legacy.isActive(c) && legacy.received(c, "previous") && Pairing.all(c).size() == 1,
                "pre-peer legacy migration keeps existing authorization and received job");

        c = new Context();
        settings = Pairing.settings(c);
        SharedPreferences.Editor edit = settings.edit();
        legacyPeer(edit, HOST, PIN, TOKEN, 43821, true);
        legacyPeer(edit, OTHER_HOST, OTHER_PIN, OTHER_TOKEN, 43823, false);
        edit.putString("peer." + OTHER_PIN + ".alias", "已保存的别名").putInt("next_job_id", 43825).commit();
        Pairing first = Pairing.all(c).stream().filter(peer -> peer.pin.equals(PIN)).findFirst().orElseThrow();
        Pairing selected = Pairing.all(c).stream().filter(peer -> peer.pin.equals(OTHER_PIN)).findFirst().orElseThrow();
        check(Pairing.needsSelection(c) && Pairing.current(c) == null && !Pairing.enabled(c),
                "multiple legacy bindings are quarantined");
        check(Pairing.all(c).size() == 2 && Pairing.revocations(c).isEmpty(), "migration does not delete");
        long stamp = System.currentTimeMillis();
        String heartbeat = sign(TOKEN, "VRLinkDeskWirelessHeartbeat/v1\n" + PIN + "\n" + stamp + "\ntrue");
        check(!Pairing.acceptHeartbeat(c, PIN, stamp, true, heartbeat, null, null), "heartbeat denied during migration");
        check(status(c, PIN, TOKEN) == 5 && !Pairing.confirmsPairing(c, PIN, NONCE,
                proof("Confirmation", PIN, TOKEN), null), "approval disabled during migration");
        check(first.changeActive(c, true) == null && !first.forget(c)
                && offer(c, HOST, PIN, TOKEN, Pairing.revision(c)).save(c) == null, "no implicit selection");
        Pairing kept = selected.keep(c);
        check(kept != null && !kept.isActive(c) && kept.displayName(c).equals("已保存的别名"),
                "chosen peer preserves manual disconnect and alias");
        check(Pairing.all(c).size() == 1 && !Pairing.needsSelection(c) && first.keep(c) == null,
                "migration can only commit once");
        check(status(c, PIN, TOKEN) == 2 && status(c, OTHER_PIN, OTHER_TOKEN) == 1,
                "dropped peer queued for delivery");
        check(!Pairing.acceptHeartbeat(c, PIN, stamp, true, heartbeat, null, null), "dropped peer denied");
    }

    static void legacyPeer(SharedPreferences.Editor edit, String host, String pin, String token, int job, boolean active) {
        String prefix = "peer." + pin + ".";
        edit.putString(prefix + "host", host).putString(prefix + "token", token)
                .putString(prefix + "lease", pin).putInt(prefix + "job_id", job).putBoolean(prefix + "active", active);
    }

    static void unpairAndReplay() throws Exception {
        Context c = new Context();
        String initial = Pairing.revision(c);
        check(status(c, PIN, TOKEN) == 3, "unbound");
        Pairing a = offer(c, HOST, PIN, TOKEN, initial).save(c);
        check(a != null && a.isActive(c) && status(c, PIN, TOKEN) == 1, "first explicit approval");
        check(offer(c, OTHER_HOST, OTHER_PIN, OTHER_TOKEN, null).checkRequest(c) == Pairing.REQUEST_BOUND
                && offer(c, HOST, PIN, NEW_TOKEN, null).save(c) == null && status(c, OTHER_PIN, OTHER_TOKEN) == 4,
                "other identity and same-pin replacement denied");
        check(!Pairing.confirmsPairing(c, PIN, NONCE, proof("Confirmation", PIN, TOKEN), OTHER_HOST),
                "address refresh requires confirmation of the approved address");
        check(Pairing.releasePairing(c, PIN, NONCE, proof("Confirmation", PIN, TOKEN)) == 4 && a.isActive(c),
                "confirmation proof cannot release pairing");
        Pairing oldRefresh = offer(c, OTHER_HOST, PIN, TOKEN, Pairing.revision(c));
        check(a.forget(c) && Pairing.current(c) == null && !a.isActive(c),
                "unbind works without contacting the desktop");
        Pairing pending = Pairing.revocations(c).get(0);
        check(status(c, PIN, TOKEN) == 2 && pending.token.equals(TOKEN), "old credential retained for retry");
        check(oldRefresh.save(c) == null && offer(c, HOST, PIN, TOKEN, null).save(c) == null,
                "old approval or old credential cannot rebind");
        check(offer(c, HOST, PIN, NEW_TOKEN, initial).save(c) == null, "stale explicit revision rejected");
        Pairing b = offer(c, HOST, PIN, NEW_TOKEN, Pairing.revision(c)).save(c);
        check(b != null && b.jobId != a.jobId && !a.forget(c), "fresh authorization isolated from old callbacks");
        check(Pairing.finishRevocation(c, pending) && Pairing.revocations(c).isEmpty()
                && status(c, PIN, TOKEN) == 4 && b.isActive(c), "old delivery cannot touch new binding");

        b = b.changeActive(c, false);
        Pairing refreshed = offer(c, OTHER_HOST, PIN, NEW_TOKEN, Pairing.revision(c)).save(c);
        check(refreshed != null && !refreshed.isActive(c) && refreshed.host.equals(OTHER_HOST)
                && refreshed.jobId == b.jobId, "address refresh keeps existing manual pause");
        check(Pairing.releasePairing(c, PIN, NONCE, proof("Release", PIN, NEW_TOKEN)) == 1
                && Pairing.releasePairing(c, PIN, NONCE, proof("Release", PIN, NEW_TOKEN)) == 2
                && Pairing.current(c) == null, "authenticated and idempotent desktop release");
        check(offer(c, HOST, PIN, TOKEN, null).checkRequest(c) == Pairing.REQUEST_STALE,
                "retired credential rejected even after revocation delivery");
    }

    static Intent command(String action, String proof) {
        return new Intent().setAction("com.picoforge.linkdesk.companion.PAIRING_" + action)
                .putExtra("pin", PIN).putExtra("nonce", NONCE).putExtra("proof", proof);
    }

    static void receiverContract() throws Exception {
        Context c = new Context();
        WirelessHeartbeat receiver = new WirelessHeartbeat();
        receiver.onReceive(c, new Intent().setAction("com.picoforge.linkdesk.companion.WIRELESS_ARM"));
        check(receiver.getResultCode() == 1 && WirelessKeepOnJob.starts == 1 && Wireless.refused == 0,
                "USB authorization arms the background job and clears the refused network");
        receiver.onReceive(c, command("STATUS", proof("Confirmation", PIN, TOKEN)));
        String revision = receiver.getResultData();
        check(receiver.getResultCode() == 3 && Pairing.revision(c).equals(revision), "preflight returns revision");
        Pairing pair = offer(c, HOST, PIN, TOKEN, revision).save(c);
        receiver.onReceive(c, command("CONFIRMATION", proof("Confirmation", PIN, TOKEN))
                .putExtra("host", HOST));
        check(receiver.getResultCode() == 1, "USB confirmation recognizes initial approval");
        String query = "com.picoforge.linkdesk.companion.WIRELESS_TLS_PORT";
        Intent request = command("STATUS", proof("Confirmation", PIN, TOKEN)).setAction(query);
        receiver.onReceive(c, request);
        check(receiver.awaitReply() && receiver.getResultCode() == 1 && "tls:37435".equals(receiver.getResultData())
                && Wireless.probes == 1, "active pair can query local TLS port");
        receiver.onReceive(c, command("STATUS", proof("Confirmation", PIN, OTHER_TOKEN)).setAction(query));
        check(receiver.awaitReply() && receiver.getResultCode() == 0 && receiver.getResultData() == null
                && Wireless.probes == 1, "invalid proof cannot query local TLS port");
        receiver.onReceive(c, command("RELEASE", proof("Release", PIN, TOKEN)));
        check(receiver.getResultCode() == 1 && Pairing.revision(c).equals(receiver.getResultData())
                && !revision.equals(receiver.getResultData()), "signed release rotates the revision");
        check(DirectJob.cancelled.jobId == pair.jobId && DirectJob.retries == 1
                && Pairing.revocations(c).size() == 1, "release cancels the active job and queues delivery even offline");
        receiver.onReceive(c, command("RELEASE", proof("Release", PIN, TOKEN)));
        check(receiver.getResultCode() == 2 && DirectJob.retries == 1, "repeated release is idempotent");
        receiver.onReceive(c, request);
        check(receiver.awaitReply() && receiver.getResultCode() == 0 && receiver.getResultData() == null
                && Wireless.probes == 1, "revoked pair cannot query local TLS port");
    }

    static void concurrencyAndExpiry() throws Exception {
        for (int iteration = 0; iteration < 20; iteration++) {
            Context c = new Context();
            String revision = Pairing.revision(c);
            Pairing a = offer(c, HOST, PIN, TOKEN, revision);
            Pairing b = offer(c, OTHER_HOST, OTHER_PIN, OTHER_TOKEN, revision);
            CountDownLatch start = new CountDownLatch(1);
            FutureTask<Pairing> left = new FutureTask<>(() -> { start.await(); return a.save(c); });
            FutureTask<Pairing> right = new FutureTask<>(() -> { start.await(); return b.save(c); });
            new Thread(left).start();
            new Thread(right).start();
            start.countDown();
            check((left.get() != null) != (right.get() != null) && Pairing.all(c).size() == 1, "concurrent approval");
        }
        Context c = new Context();
        String revision = Pairing.revision(c);
        Intent replay = new Intent().putExtra("host", HOST).putExtra("pin", PIN).putExtra("token", TOKEN)
                .putExtra("pairingRevision", revision)
                .putExtra("pairingRequestedAt", Long.toString(System.currentTimeMillis() - 130_000));
        check(Pairing.from(c, replay) == null, "expired launch cannot be reopened");
        Pairing expired = offer(c, HOST, PIN, TOKEN, revision);
        SystemClock.now = 120_000;
        check(expired.checkRequest(c) == Pairing.REQUEST_STALE && expired.save(c) == null, "expired approval");
    }

    public static void main(String[] args) throws Exception {
        migration();
        replaceBound();
        unpairAndReplay();
        receiverContract();
        concurrencyAndExpiry();
        System.out.println("single binding migration, rejection, offline revocation, replay and concurrent approval passed");
    }
}
'''
}
try:
    with tempfile.TemporaryDirectory(dir=WORK) as tmp:
        tmp = Path(tmp)
        sources=[]
        for name, content in STUBS.items():
            path=tmp/name; path.parent.mkdir(parents=True,exist_ok=True); path.write_text(content); sources.append(path)
        main=HERE.parent/'src/com/picoforge/linkdesk/companion'
        sources += [main/'Pairing.java', main/'HeartbeatProof.java', main/'WirelessHeartbeat.java', main/'HeadsetOperation.java']
        subprocess.run([str(JAVA/'javac'),'-encoding','UTF-8','-d',str(tmp),*map(str,sources)],check=True)
        subprocess.run([str(JAVA/'java'),'-cp',str(tmp),'com.picoforge.linkdesk.companion.RevocationPersistenceTest'],check=True)
    state.write_text(json.dumps({'taskId': WORK.name, 'status': 'succeeded', 'completedAtUtc': datetime.now(timezone.utc).isoformat()}))
except Exception:
    state.write_text(json.dumps({'taskId': WORK.name, 'status': 'failed', 'completedAtUtc': datetime.now(timezone.utc).isoformat()}))
    raise
