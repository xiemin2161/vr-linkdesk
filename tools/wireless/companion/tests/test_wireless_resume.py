"""Exercise Wireless.resume with simulated Android settings and permissions."""
import json
import os
from datetime import datetime, timezone
from pathlib import Path
import subprocess
import unittest

HERE = Path(__file__).resolve().parent
PROJECT = HERE.parents[3]
WORK = PROJECT / ".codex/work/wireless-resume-test"
JAVA = Path(os.environ.get("JAVA_HOME", PROJECT.parents[2] / "environment/java/temurin-17/Contents/Home")) / "bin"

STUBS = {
    "com/picoforge/linkdesk/companion/Pairing.java": """package com.picoforge.linkdesk.companion;
class Pairing { static void clearContacts(android.content.Context context) {} }""",
    "com/picoforge/linkdesk/companion/DirectJob.java": """package com.picoforge.linkdesk.companion;
class DirectJob { static void start(android.content.Context context) {} }""",
    "com/picoforge/linkdesk/companion/ReminderJob.java": """package com.picoforge.linkdesk.companion;
class ReminderJob {
 static boolean enabled(android.content.Context context) { return false; }
 static void waitForWifi(android.content.Context context) {}
}""",
    "android/util/Log.java": """package android.util;
public class Log {
 public static final java.util.ArrayList<String> events = new java.util.ArrayList<>();
 public static int i(String tag, String message) {
  if (!"LinkDeskHeadsetOps".equals(tag)) throw new AssertionError(tag);
  if (!message.matches("v=1 id=[a-f0-9-]{36} ts=[0-9]{13} op=[a-z_]{1,40} step=[a-z_]{1,40} group=[a-f0-9-]{36} final=[01] start=[0-9]{13}"))
   throw new AssertionError(message);
  events.add(message.substring(0, message.indexOf(" group=")));
  return message.length();
 }
}""",
    "com/picoforge/linkdesk/companion/WirelessHeartbeat.java": """package com.picoforge.linkdesk.companion;
public class WirelessHeartbeat { static int resets; static void reset() { resets++; } }""",
    "android/os/SystemClock.java": """package android.os;
public class SystemClock { public static long now = 100; public static long elapsedRealtime() { return now; } }""",
    "android/content/Context.java": """package android.content;
import android.app.job.JobScheduler;
import android.net.ConnectivityManager;
public class Context {
 public static final int MODE_PRIVATE = 0;
 public boolean permission = true;
 public android.net.nsd.NsdManager nsd;
 public final SharedPreferences prefs = new SharedPreferences();
 public final SharedPreferences background = new SharedPreferences();
 public final ContentResolver resolver = new ContentResolver();
 public final ConnectivityManager network = new ConnectivityManager();
 public final JobScheduler jobs = new JobScheduler();
 public int checkSelfPermission(String p) { return permission ? 0 : -1; }
 public Context getApplicationContext() { return this; }
 public SharedPreferences getSharedPreferences(String n, int m) {
  return "wireless-background".equals(n) ? background : prefs;
 }
 public ContentResolver getContentResolver() { return resolver; }
 public <T> T getSystemService(Class<T> type) {
  if (type == ConnectivityManager.class) return type.cast(network);
  if (type == JobScheduler.class) return type.cast(jobs);
  if (type == android.net.nsd.NsdManager.class) return type.cast(nsd);
  return null;
 }
}""",
    "android/net/nsd/NsdServiceInfo.java": """package android.net.nsd;
public class NsdServiceInfo {
 public final String name;
 public final int port;
 public NsdServiceInfo(String name, int port) { this.name = name; this.port = port; }
 public int getPort() { return port; }
 public java.net.InetAddress getHost() { return java.net.InetAddress.getLoopbackAddress(); }
}""",
    "android/net/nsd/NsdManager.java": """package android.net.nsd;
import java.util.ArrayList;
import java.util.List;
public class NsdManager {
 public static final int PROTOCOL_DNS_SD = 1;
 public static int discoverCalls, stopCalls;
 public final java.util.concurrent.CountDownLatch started = new java.util.concurrent.CountDownLatch(1);
 public final java.util.concurrent.CountDownLatch proceed = new java.util.concurrent.CountDownLatch(1);
 public static List<NsdServiceInfo> services = new ArrayList<>();
 public interface DiscoveryListener {
  void onDiscoveryStarted(String serviceType);
  void onServiceFound(NsdServiceInfo serviceInfo);
  void onServiceLost(NsdServiceInfo serviceInfo);
  void onDiscoveryStopped(String serviceType);
  void onStartDiscoveryFailed(String serviceType, int errorCode);
  void onStopDiscoveryFailed(String serviceType, int errorCode);
 }
 public interface ResolveListener {
  void onResolveFailed(NsdServiceInfo serviceInfo, int errorCode);
  void onServiceResolved(NsdServiceInfo serviceInfo);
 }
 public void discoverServices(String serviceType, int protocol, DiscoveryListener listener) {
  discoverCalls++;
  started.countDown();
  try { proceed.await(1, java.util.concurrent.TimeUnit.SECONDS); }
  catch (InterruptedException stop) { throw new AssertionError(stop); }
  listener.onDiscoveryStarted(serviceType);
  for (NsdServiceInfo service : services) listener.onServiceFound(service);
 }
 public void resolveService(NsdServiceInfo service, ResolveListener listener) {
  listener.onServiceResolved(service);
 }
 public void stopServiceDiscovery(DiscoveryListener listener) { stopCalls++; }
}""",
    "android/content/ContentResolver.java": """package android.content;
public class ContentResolver { public int value = 0, boot = 1; public int writes = 0; public boolean accept=true, apply=true, blocked=false; }""",
    "android/content/SharedPreferences.java": """package android.content;
public class SharedPreferences {
 public Boolean automatic;
 public boolean contains(String key) { return "automatic".equals(key) && automatic != null; }
 public boolean writable = true;
 private java.util.Map<String,Long> longs = new java.util.HashMap<>();
 private String pin = "";
 public boolean getBoolean(String k, boolean d) { return automatic == null ? d : automatic; }
 public long getLong(String k, long d) { return longs.getOrDefault(k,d); }
 public String getString(String k, String d) { return pin; }
 public Editor edit() { return new Editor(); }
 public class Editor {
  private Boolean nextAutomatic = automatic;
  private java.util.Map<String,Long> nextLongs = new java.util.HashMap<>(longs);
  private String nextPin = pin;
  public Editor putBoolean(String k, boolean v) { nextAutomatic=v; return this; }
  public Editor remove(String k) { if ("automatic".equals(k)) nextAutomatic=null; return this; }
  public Editor putLong(String k, long v) { nextLongs.put(k,v); return this; }
  public Editor putString(String k, String v) { nextPin=v; return this; }
  public boolean commit() {
   if (!writable) return false;
   automatic = nextAutomatic;
   longs = nextLongs;
   pin = nextPin;
   return true;
  }
 }
}""",
    "android/content/pm/PackageManager.java": """package android.content.pm;
public class PackageManager { public static final int PERMISSION_GRANTED = 0; }""",
    "android/os/Build.java": """package android.os;
public class Build { public static String MODEL = "B3110";
 public static class VERSION { public static int SDK_INT = 36; } }""",
    "android/net/Network.java": """package android.net;
public class Network {
 public final long handle;
 public Network() { this(77); }
 public Network(long value) { handle = value; }
 public long getNetworkHandle() { return handle; }
}""",
    "android/net/NetworkCapabilities.java": """package android.net;
public class NetworkCapabilities { public static final int TRANSPORT_WIFI = 1, TRANSPORT_VPN = 4;
 public int transport;
 public boolean hasTransport(int value) { return value == transport; } }""",
    "android/content/BroadcastReceiver.java": """package android.content;
public abstract class BroadcastReceiver { public abstract void onReceive(Context c, Intent i); }""",
    "android/content/Intent.java": """package android.content;
public class Intent {
 public static final String ACTION_BOOT_COMPLETED="android.intent.action.BOOT_COMPLETED";
 public static final String ACTION_MY_PACKAGE_REPLACED="android.intent.action.MY_PACKAGE_REPLACED";
 private final String action;
 public Intent(String action) { this.action = action; }
 public String getAction() { return action; }
}""",
    "android/net/ConnectivityManager.java": """package android.net;
public class ConnectivityManager { public boolean wifi = true, vpn = false, restricted = false;
 public Network active = new Network();
 public Network getActiveNetwork() { return active; }
 public Network[] getAllNetworks() {
   if (restricted) throw new SecurityException();
   return wifi || vpn ? new Network[]{new Network()} : new Network[0];
 }
 public NetworkCapabilities getNetworkCapabilities(Network n) {
   NetworkCapabilities cap = new NetworkCapabilities();
   cap.transport = vpn ? NetworkCapabilities.TRANSPORT_VPN : NetworkCapabilities.TRANSPORT_WIFI;
   return cap;
 } }""",
    "android/net/Uri.java": """package android.net;
public class Uri {
 public final String value;
 private Uri(String text) { value = text; }
 public static Uri parse(String text) { return new Uri(text); }
}""",
    "android/net/NetworkRequest.java": """package android.net;
public class NetworkRequest {
 public final int transport;
 private NetworkRequest(int value) { transport = value; }
 public static class Builder {
  private int transport;
  public Builder clearCapabilities() { transport = 0; return this; }
  public Builder addTransportType(int value) { transport = value; return this; }
  public NetworkRequest build() { return new NetworkRequest(transport); }
 }
}""",
    "android/content/ComponentName.java": """package android.content;
public class ComponentName {
 public final String packageName, className;
 public ComponentName(Context context, Class<?> type) {
  packageName = "com.picoforge.linkdesk.companion";
  className = type.getName();
 }
}""",
    "android/app/job/JobParameters.java": """package android.app.job;
public class JobParameters {
 public android.net.Network network;
 public android.net.Network getNetwork() { return network; }
}""",
    "android/app/job/JobInfo.java": """package android.app.job;
import android.content.ComponentName;
import android.net.NetworkRequest;
import android.net.Uri;
public class JobInfo {
 public final int id;
 public final ComponentName component;
 public final NetworkRequest network;
 public final TriggerContentUri trigger;
 public final long updateDelay, maxDelay;
 public final boolean persisted;
 private JobInfo(Builder b) {
  persisted = b.persisted;
  id = b.id; component = b.component; network = b.network; trigger = b.trigger;
  updateDelay = b.updateDelay; maxDelay = b.maxDelay;
 }
 public static class TriggerContentUri {
  public final Uri uri;
  public final int flags;
  public TriggerContentUri(Uri value, int options) { uri = value; flags = options; }
 }
 public static class Builder {
  private final int id;
  private final ComponentName component;
  private NetworkRequest network;
  private TriggerContentUri trigger;
  private long updateDelay, maxDelay;
  private boolean persisted;
  public Builder(int value, ComponentName name) { id = value; component = name; }
  public Builder setRequiredNetwork(NetworkRequest value) { network = value; return this; }
 public Builder setPersisted(boolean value) { persisted=value; return this; }
  public Builder addTriggerContentUri(TriggerContentUri value) { trigger = value; return this; }
  public Builder setTriggerContentUpdateDelay(long value) { updateDelay = value; return this; }
  public Builder setTriggerContentMaxDelay(long value) { maxDelay = value; return this; }
  public JobInfo build() { return new JobInfo(this); }
 }
}""",
    "android/app/job/JobScheduler.java": """package android.app.job;
import java.util.ArrayList;
public class JobScheduler {
 public final ArrayList<JobInfo> scheduled = new ArrayList<>();
 public JobInfo getPendingJob(int id) {
  for (JobInfo info : scheduled) if (info.id == id) return info;
  return null;
 }
 public int schedule(JobInfo info) {
  cancel(info.id);
  scheduled.add(info);
  return 1;
 }
 public void cancel(int id) {
  scheduled.removeIf(item -> item.id == id);
 }
}""",
    "android/app/job/JobService.java": """package android.app.job;
public abstract class JobService extends android.content.Context {
 public volatile int finished;
 public final void jobFinished(JobParameters p, boolean again) { finished++; }
 public abstract boolean onStartJob(JobParameters p);
 public abstract boolean onStopJob(JobParameters p);
}""",
    "android/provider/Settings.java": """package android.provider;
import android.content.ContentResolver;
import android.net.Uri;
public class Settings { public static class Global {
 public static int getInt(ContentResolver c, String k, int d) { if(c.blocked)throw new SecurityException(); return "boot_count".equals(k) ? c.boot : c.value; }
 public static boolean putInt(ContentResolver c, String k, int v) { c.writes++; if(!c.accept)return false; if(c.apply)c.value=v; return true; }
 public static Uri getUriFor(String k) { return Uri.parse("content://settings/global/" + k); }
} }""",
    "com/picoforge/linkdesk/companion/WirelessResumeTest.java": """package com.picoforge.linkdesk.companion;
import android.content.Context;
import java.nio.charset.StandardCharsets;
import javax.crypto.Mac;
import javax.crypto.spec.SecretKeySpec;
public class WirelessResumeTest {
 public static void main(String[] args) throws Exception {
  Context c = new Context();
  if (Wireless.automaticPreference(c))
   throw new AssertionError("fresh install must not auto-enable before user action");
  Wireless.resume(c);
  if (c.resolver.writes != 0 || Wireless.awaitingConfirmation())
   throw new AssertionError("fresh open must wait for an explicit user request");
  c.prefs.automatic = true;
  WirelessKeepOnJob.start(c);
  if (c.jobs.scheduled.size() != 1 || c.jobs.scheduled.get(0).id != 41
        || c.jobs.scheduled.get(0).persisted || c.jobs.scheduled.get(0).trigger != null
        || c.jobs.scheduled.get(0).network == null
        || c.jobs.scheduled.get(0).network.transport != android.net.NetworkCapabilities.TRANSPORT_WIFI)
   throw new AssertionError("automatic wireless job was not scheduled for Wi-Fi");
  WirelessKeepOnJob.stop(c);
  if (!c.jobs.scheduled.isEmpty()) throw new AssertionError("stopping the job left a pending job");
  c.prefs.automatic = false;
  WirelessKeepOnJob.start(c);
  if (!c.jobs.scheduled.isEmpty()) throw new AssertionError("disabled automatic preference scheduled a job");
  c.prefs.automatic = false;
  Wireless.resume(c);
  if (c.resolver.writes != 0) throw new AssertionError("disabled preference must not write");
  c.prefs.automatic = true;
  c.permission = false;
  if (!Wireless.automaticPreference(c)) throw new AssertionError("stored preference survives missing permission");
  if (Wireless.automatic(c)) throw new AssertionError("missing permission blocks automatic operation");
  Wireless.resume(c);
  if (c.resolver.writes != 0) throw new AssertionError("missing permission must not write");
  c.permission = true;
  c.network.wifi = false;
  try { Wireless.resume(c); throw new AssertionError("missing wifi must fail"); }
  catch (IllegalStateException expected) {}
  if (c.resolver.writes != 0) throw new AssertionError("missing wifi must not write");
  c.network.wifi = true;
  Wireless.resume(c);
  if (c.resolver.writes != 1 || c.resolver.value != 1) throw new AssertionError("enabled request");
  Wireless.resume(c);
  if (c.resolver.writes != 1) throw new AssertionError("already enabled must not write again");
  c.resolver.accept = false;
  try { Wireless.disable(c); throw new AssertionError("rejected write"); }
  catch (IllegalStateException expected) {}
  if (!c.prefs.automatic) throw new AssertionError("failed disable changed preference");
  c.resolver.accept = true;
  android.os.SystemClock.now += 500;
  c.resolver.value = 0; // Android rolls back the provisionally visible value.
  Wireless.resume(c);
  Wireless.observe(false, false);
  if (!Wireless.awaitingConfirmation() || c.resolver.writes != 2) throw new AssertionError("early rollback restarted enable");
  android.os.SystemClock.now += 7000;
  Wireless.resume(c);
  if (Wireless.awaitingConfirmation() || !Wireless.settingsRequired() || c.resolver.writes != 2)
   throw new AssertionError("rollback needs settings without retry");
  if (!android.util.Log.events.stream().anyMatch(line -> line.endsWith("op=wireless_automatic_enable step=rolled_back")))
   throw new AssertionError("missing rollback event");
  long readyBefore = android.util.Log.events.stream().filter(line -> line.endsWith("step=service_ready")).count();
  android.os.SystemClock.now += 15000;
  c.resolver.value = 1; // The user grants consent in system settings after the assistant times out.
  if (!Wireless.refreshService(true, true) || Wireless.settingsRequired())
   throw new AssertionError("late consent did not recover the original request");
  Wireless.observe(true, true);
  if (android.util.Log.events.stream().filter(line -> line.endsWith("step=service_ready")).count() != readyBefore + 1)
   throw new AssertionError("late consent lost or duplicated its service verification");
  c.resolver.value = 0;
  Wireless.resume(c);
  if (c.resolver.writes != 2 || !Wireless.settingsRequired())
   throw new AssertionError("late system rollback retried without a new user request");
  c.prefs.automatic = false;
  int resets = WirelessHeartbeat.resets;
  if (Wireless.requestNow(c)) throw new AssertionError("provisional readback returned success");
  if (c.resolver.value != 1 || c.prefs.automatic || WirelessHeartbeat.resets != resets + 1)
   throw new AssertionError("one-shot request must invalidate stale heartbeats");
  Wireless.observe(true, true);
  if (!Wireless.awaitingConfirmation()) throw new AssertionError("provisional heartbeat accepted");
  android.os.SystemClock.now += 2000;
  Wireless.observe(true, true);
  if (Wireless.awaitingConfirmation() || Wireless.settingsRequired()) throw new AssertionError("verified service still pending");
  if (!android.util.Log.events.stream().anyMatch(line -> line.endsWith("op=wireless_manual_enable step=service_ready")))
   throw new AssertionError("missing service confirmation");
  c.resolver.value = 0;
  c.network.wifi = false;
  c.permission = false;
  int writes = c.resolver.writes;
  try { Wireless.requestNow(c); throw new AssertionError("no permission"); }
  catch (IllegalStateException expected) {}
  c.permission = true;
  try { Wireless.requestNow(c); throw new AssertionError("no wifi"); }
  catch (IllegalStateException expected) {}
  if (c.resolver.writes != writes) throw new AssertionError("offline write");
  c.network.wifi = true;
  c.resolver.apply = false;
  if (Wireless.requestNow(c) || Wireless.requestNow(c)) throw new AssertionError("pending reads as success");
  if (!Wireless.awaitingConfirmation() || Wireless.enabled(c)) throw new AssertionError("pending consent");
  android.os.SystemClock.now += 7500;
  c.network.wifi = true;
  c.prefs.automatic = true;
  Wireless.resume(c);
  if (Wireless.awaitingConfirmation() || c.resolver.writes != writes+1) throw new AssertionError("denied retry");
  c.prefs.automatic = false;
  c.resolver.apply = true;
  if (Wireless.requestNow(c)) throw new AssertionError("enable readback alone must stay pending");
  if (!Wireless.enabled(c) || c.prefs.automatic) throw new AssertionError("manual after denial");
  android.os.SystemClock.now += 2000;
  Wireless.observe(true, false);
  if (!Wireless.awaitingConfirmation()) throw new AssertionError("readback without TLS service counted as success");
  Wireless.observe(true, true);
  if (Wireless.awaitingConfirmation()) throw new AssertionError("TLS service did not complete pending enable");
  Context manual = new Context();
  manual.resolver.apply = true;
  manual.resolver.value = 0;
  Wireless.serviceProbe = () -> true;
  Wireless.startManual(manual);
  for (int spin = 0; spin < 100 && Wireless.awaitingConfirmation(); spin++) {
   android.os.SystemClock.now += 1000;
   Thread.sleep(10);
  }
  if (Wireless.awaitingConfirmation() || !Wireless.enabled(manual) || !manual.prefs.automatic)
   throw new AssertionError("successful explicit enable must remember automatic recovery");
  Wireless.disable(manual);
  if (Wireless.automatic(manual)) throw new AssertionError("closing must pause automatic recovery");
  Wireless.serviceProbe = () -> false;
  Wireless.startManual(manual);
  if (Wireless.automatic(manual)) throw new AssertionError("enabled before TLS confirmation");
  android.os.SystemClock.now += 2000;
  Wireless.refreshService(true, true);
  if (!Wireless.automatic(manual)) throw new AssertionError("UI confirmation lost the default");
  Wireless.setAutomatic(manual, false);
  if (!Wireless.enabled(manual)) throw new AssertionError("opt-out closed current connection");
  Wireless.disable(manual);
  Wireless.serviceProbe = () -> true;
  Wireless.startManual(manual);
  for (int spin = 0; spin < 100 && Wireless.awaitingConfirmation(); spin++) {
   android.os.SystemClock.now += 1000;
   Thread.sleep(10);
  }
  if (Wireless.awaitingConfirmation() || !Wireless.enabled(manual) || manual.prefs.automatic
        || !manual.jobs.scheduled.isEmpty())
   throw new AssertionError("one-shot manual enable undid an explicit opt-out");
  Context delayed = new Context();
  Wireless.serviceProbe = () -> false;
  Wireless.startManual(delayed);
  android.os.SystemClock.now += 16000;
  Wireless.observe(true, false);
  if (Wireless.awaitingConfirmation() || Wireless.automatic(delayed))
   throw new AssertionError("timeout should not enable recovery");
  Wireless.observe(true, true);
  if (!Wireless.automatic(delayed)) throw new AssertionError("late confirmation lost automatic recovery");
  Wireless.setAutomatic(delayed, false);
  Wireless.observe(true, true);
  if (Wireless.automatic(delayed)) throw new AssertionError("repeat observation undid opt-out");
  Context cached = new Context();
  cached.resolver.value = 1;
  Wireless.startManual(cached);
  if (!Wireless.automatic(cached) || cached.resolver.writes != 0)
   throw new AssertionError("already verified service did not save the default");
  Wireless.disable(cached);
  Context alreadyOn = new Context();
  alreadyOn.prefs.automatic = false;
  alreadyOn.resolver.value = 1;
  Wireless.serviceProbe = () -> false;
  android.os.SystemClock.now += 2000;
  Wireless.resume(alreadyOn);
  if (Wireless.requestNow(alreadyOn) || alreadyOn.resolver.writes != 0
        || !Wireless.awaitingConfirmation())
   throw new AssertionError("already-open switch was rewritten while TLS service was still starting");
  Wireless.serviceProbe = () -> true;
  android.os.SystemClock.now += 2000;
  Wireless.observe(true, true);
  if (Wireless.awaitingConfirmation() || alreadyOn.resolver.writes != 0)
   throw new AssertionError("TLS readiness did not complete without rewriting the switch");
  Wireless.serviceProbe = Wireless::localTlsListening;
  android.os.SystemClock.now += 7500;
  Wireless.observe(true, false);
  if (Wireless.awaitingConfirmation() || Wireless.settingsRequired()) throw new AssertionError("switch on without paired heartbeat");
  if (!android.util.Log.events.stream().anyMatch(line -> line.endsWith("op=wireless_manual_enable step=service_unverified")))
   throw new AssertionError("missing service-unverified event");
  c.resolver.blocked = true;
  if (Wireless.readEnabled(c) != null || Wireless.enabled(c)) throw new AssertionError("blocked read");
  c.prefs.automatic = true;
  try { Wireless.disable(c); throw new AssertionError("unknown disable"); }
  catch (IllegalStateException expected) {}
  if (Wireless.automaticPreference(c)) throw new AssertionError("accepted disable with unknown readback should still pause");
  c.resolver.blocked = false;
  c.resolver.value = -1;
  if (Wireless.readEnabled(c) != null) throw new AssertionError("missing setting");
  c.network.wifi = false;
  c.network.vpn = true;
  Wireless.requestNow(c);
  Wireless.disable(c);
  c.network.vpn = false;
  c.network.restricted = true;
  Wireless.requestNow(c);
  Wireless.disable(c);
  c.network.restricted = false;
  c.network.wifi = true;
  for (String model : new String[]{"PICO 4", "PICO 4 Ultra", "PICO Neo3", "PICO 4 Pro", "Quest 2", "Quest 3", "Quest 3S", "Quest Pro"}) {
    android.os.Build.MODEL = model;
    android.os.Build.VERSION.SDK_INT = 30;
    c.resolver.value = 0;
    c.prefs.automatic = false;
    android.os.SystemClock.now += 7501;
    Wireless.requestNow(c);
    if (!Wireless.enabled(c) || c.prefs.automatic) throw new AssertionError(model);
    Wireless.disable(c);
    Wireless.setAutomatic(c, true);
    if (!Wireless.enabled(c) || !Wireless.automatic(c)) throw new AssertionError(model);
    c.permission = false;
    if (Wireless.supported(c)) throw new AssertionError(model);
    c.permission = true;
    Wireless.disable(c);
  }
  Wireless.setAutomatic(c, true);
  String pin = "a".repeat(64), token = "b".repeat(64);
  String stamp = Long.toString(System.currentTimeMillis());
  Mac mac = Mac.getInstance("HmacSHA256");
  mac.init(new SecretKeySpec(token.getBytes(StandardCharsets.US_ASCII), "HmacSHA256"));
  String signed = "VRLinkDeskWirelessStop/v1\\n" + pin + "\\n" + stamp;
  String proof = java.util.HexFormat.of().formatHex(mac.doFinal(signed.getBytes(StandardCharsets.US_ASCII)));
  c.prefs.writable = false;
  if (Wireless.pauseFromDesktop(c, pin, token, stamp, proof)) throw new AssertionError("persistence failure");
  c.prefs.writable = true;
  if (Wireless.pauseFromDesktop(c, pin, token, stamp, "0".repeat(64))) throw new AssertionError("invalid proof");
  if (!Wireless.pauseFromDesktop(c, pin, token, stamp, proof) || c.prefs.automatic)
    throw new AssertionError("remote pause was not stored");
  if (Wireless.confirmedStop(c, pin) != null) throw new AssertionError("switch still on");
  c.resolver.value = 0;
  writes = c.resolver.writes;
  Wireless.resume(c);
  if (c.resolver.writes != writes || !stamp.equals(Wireless.confirmedStop(c, pin))
        || Wireless.confirmedStop(c, "c".repeat(64)) != null)
    throw new AssertionError("remote stop receipt without verified shutdown or for another peer");
  Wireless.setAutomatic(c, true);
  if (Wireless.pauseFromDesktop(c, pin, token, stamp, proof) || !c.prefs.automatic)
    throw new AssertionError("replay suppressed explicit re-enable");
  Wireless.disable(c);
  Context automatic = new Context();
  automatic.prefs.automatic = true;
  automatic.resolver.apply = true;
  automatic.resolver.value = 0;
  Wireless.serviceProbe = () -> true;
  automatic.network.wifi = false;
  if (Wireless.tryAutomatic(automatic, () -> true) != Wireless.AutomaticResult.WAIT_FOR_WIFI
        || automatic.resolver.writes != 0) throw new AssertionError("offline wake wrote settings");
  automatic.network.wifi = true;
  if (Wireless.enableAutomatically(automatic, () -> false) || automatic.resolver.writes != 0)
   throw new AssertionError("denied automatic enable changed wireless settings");
  java.util.concurrent.atomic.AtomicInteger grants = new java.util.concurrent.atomic.AtomicInteger();
  if (Wireless.enableAutomatically(automatic, () -> grants.incrementAndGet() == 1)
        || automatic.resolver.writes != 0 || Wireless.awaitingConfirmation())
   throw new AssertionError("revocation before first write must cancel automatic enable");
  boolean automaticEnabled = Wireless.enableAutomatically(automatic, () -> true);
  if (!automaticEnabled || automatic.resolver.writes != 1
        || automatic.resolver.value != 1)
   throw new AssertionError("background retry did not keep the switch on: ok=" + automaticEnabled
        + " writes=" + automatic.resolver.writes + " value=" + automatic.resolver.value);
  Wireless.serviceProbe = Wireless::localTlsListening;
  Context stopping = new Context();
  stopping.prefs.automatic = true;
  stopping.resolver.apply = false;
  stopping.resolver.value = 0;
  boolean[] retried = {true};
  Thread worker = new Thread(() -> { retried[0] = Wireless.enableAutomatically(stopping); });
  worker.start();
  for (int spin = 0; spin < 100 && stopping.resolver.writes == 0; spin++) Thread.sleep(10);
  if (stopping.resolver.writes == 0) throw new AssertionError("automatic retry did not start");
  if (Wireless.tryAutomatic(stopping, () -> true) != Wireless.AutomaticResult.BUSY)
      throw new AssertionError("pending enable was not distinguished");
  Wireless.setAutomatic(stopping, false);
  worker.join(2500);
  if (worker.isAlive() || retried[0] || Wireless.awaitingConfirmation())
   throw new AssertionError("disabling automatic preference left background retry alive");
  Context reopening = new Context();
  reopening.prefs.automatic = false;
  reopening.resolver.value = -1;
  Wireless.serviceProbe = () -> true;
  java.util.concurrent.atomic.AtomicInteger notifications = new java.util.concurrent.atomic.AtomicInteger();
  Runnable listener = notifications::incrementAndGet;
  Wireless.watch(listener);
  Wireless.resume(reopening);
  int before = notifications.get();
  if (Wireless.refreshService(Wireless.readEnabled(reopening), false))
   throw new AssertionError("fresh reopen reported ready before probing");
  for (int spin = 0; spin < 100 && notifications.get() == before; spin++) Thread.sleep(10);
  if (notifications.get() == before) throw new AssertionError("service probe did not notify UI");
  if (!Wireless.refreshService(Wireless.readEnabled(reopening), false)
        || Wireless.serviceProbePending())
   throw new AssertionError("listening TLS service could not recover an unreadable setting");
  java.util.concurrent.CountDownLatch probeStarted = new java.util.concurrent.CountDownLatch(1);
  java.util.concurrent.CountDownLatch probeRelease = new java.util.concurrent.CountDownLatch(1);
  Wireless.serviceProbe = () -> {
   probeStarted.countDown();
   try { probeRelease.await(); } catch (InterruptedException error) { Thread.currentThread().interrupt(); }
   return false;
  };
  android.os.SystemClock.now += 7001;
  if (!Wireless.refreshService(Boolean.TRUE, false))
   throw new AssertionError("cache revalidation briefly hid an already verified service");
  probeStarted.await(1, java.util.concurrent.TimeUnit.SECONDS);
  if (!Wireless.refreshService(Boolean.TRUE, false))
   throw new AssertionError("in-flight revalidation briefly hid the verified service");
  probeRelease.countDown();
  for (int spin = 0; spin < 100 && Wireless.serviceProbePending(); spin++) Thread.sleep(10);
  if (Wireless.refreshService(Boolean.TRUE, false))
   throw new AssertionError("failed revalidation left the service marked ready");
  Wireless.unwatch(listener);
  Wireless.serviceProbe = () -> true;
  Context automaticReopen = new Context();
  automaticReopen.prefs.automatic = true;
  automaticReopen.resolver.value = -1;
  int reopenWrites = automaticReopen.resolver.writes;
  Wireless.resume(automaticReopen);
  if (automaticReopen.resolver.writes != reopenWrites || Wireless.awaitingConfirmation())
   throw new AssertionError("unreadable setting triggered a write before the TLS probe");
  if (Wireless.refreshService(Wireless.readEnabled(automaticReopen), false))
   throw new AssertionError("fresh automatic reopen reported ready before probing");
  for (int spin = 0; spin < 100 && Wireless.serviceProbePending(); spin++) Thread.sleep(10);
  if (!Wireless.refreshService(Wireless.readEnabled(automaticReopen), false)
        || automaticReopen.resolver.writes != reopenWrites || Wireless.awaitingConfirmation())
   throw new AssertionError("listening TLS service did not recover automatic reopen without writing: ready="
        + Wireless.refreshService(Wireless.readEnabled(automaticReopen), false)
        + " writes=" + automaticReopen.resolver.writes + " expected=" + reopenWrites
        + " pending=" + Wireless.awaitingConfirmation());
  Wireless.serviceProbe = Wireless::localTlsListening;
  java.net.ServerSocket tlsListener = new java.net.ServerSocket(0, 50, java.net.InetAddress.getByName("127.0.0.1"));
  Thread accepting = new Thread(() -> {
   try {
    while (!tlsListener.isClosed()) tlsListener.accept().close();
   } catch (java.io.IOException ignored) { }
  });
  accepting.setDaemon(true);
  accepting.start();
  android.net.nsd.NsdManager nsd = new android.net.nsd.NsdManager();
  nsd.services.add(new android.net.nsd.NsdServiceInfo("adb-headset", tlsListener.getLocalPort()));
  c.nsd = nsd;
  c.resolver.value = 0;
  if (Wireless.currentTlsPort(c) != 0 || nsd.discoverCalls != 0)
   throw new AssertionError("disabled wireless debugging must not expose a port");
  c.resolver.value = 1;
  nsd.services.add(0, new android.net.nsd.NsdServiceInfo("remote", tlsListener.getLocalPort()) {
   public java.net.InetAddress getHost() {
    try { return java.net.InetAddress.getByName("192.0.2.1"); }
    catch (java.io.IOException failure) { throw new AssertionError(failure); }
   }
  });
  nsd.services.add(0, new android.net.nsd.NsdServiceInfo("legacy", 5555));
  java.util.concurrent.FutureTask<Boolean> panelProbe = new java.util.concurrent.FutureTask<>(Wireless::localTlsListening);
  new Thread(panelProbe).start();
  if (!nsd.started.await(2, java.util.concurrent.TimeUnit.SECONDS)) throw new AssertionError("no panel discovery");
  java.util.concurrent.FutureTask<Integer> query = new java.util.concurrent.FutureTask<>(() -> Wireless.currentTlsPort(c));
  new Thread(query).start();
  Thread.sleep(50);
  nsd.proceed.countDown();
  if (!panelProbe.get() || query.get() != tlsListener.getLocalPort())
   throw new AssertionError("local TLS port unavailable");
  if (!Wireless.localTlsListening())
   throw new AssertionError("mDNS listener fallback did not recover the empty property");
  if (nsd.discoverCalls != 1 || nsd.stopCalls != 1)
   throw new AssertionError("mDNS discovery was not scoped to one probe");
  nsd.discoverCalls = 0;
  if (!Wireless.localTlsListening() || nsd.discoverCalls != 0)
   throw new AssertionError("verified mDNS port was not reused while still listening");
  tlsListener.close();
  c.nsd = null;
  testBootWithoutPanel();
  if (android.util.Log.events.stream().map(line -> line.split(" ")[1]).distinct().count()
        != android.util.Log.events.size()) throw new AssertionError("duplicate event IDs");
 }

 static void testBootWithoutPanel() throws Exception {
  WirelessKeepOnJob job = new WirelessKeepOnJob();
  job.prefs.automatic = true;
  BootReceiver receiver = new BootReceiver();
  android.content.Intent boot = new android.content.Intent(android.content.Intent.ACTION_BOOT_COMPLETED);
  android.app.job.JobParameters params = new android.app.job.JobParameters();
  job.network.wifi = false;
  receiver.onReceive(job, new android.content.Intent("unrelated"));
  if (!job.jobs.scheduled.isEmpty()) throw new AssertionError("unrelated broadcast started recovery");
  receiver.onReceive(job, boot);
  android.app.job.JobInfo pending = job.jobs.getPendingJob(41);
  if (pending == null || pending.persisted || pending.trigger != null || job.jobs.scheduled.size() != 1
        || pending.network.transport != android.net.NetworkCapabilities.TRANSPORT_WIFI
        || job.resolver.writes != 0)
   throw new AssertionError("boot must only schedule an immediate Wi-Fi job");
  job.jobs.cancel(41);
  if (job.onStartJob(params) || job.resolver.writes != 0) throw new AssertionError("offline write");
  job.network.wifi = true;
  params.network = job.network.active;
  job.permission = false;
  if (job.onStartJob(params) || job.resolver.writes != 0) throw new AssertionError("unprivileged write");
  job.permission = true;
  Wireless.setRefusedNetwork(job, params.network.getNetworkHandle());
  if (job.onStartJob(params)) throw new AssertionError("reused refused network in same boot");
  job.jobs.scheduled.clear();
  job.resolver.boot++;
  receiver.onReceive(job, boot);
  if (job.jobs.getPendingJob(41) == null) throw new AssertionError("boot did not re-arm Wi-Fi");
  job.jobs.cancel(41);
  Wireless.serviceProbe = () -> true;
  if (!job.onStartJob(params)) throw new AssertionError("old handle blocked a new boot");
  for (int i = 0; i < 300 && job.finished == 0; i++) Thread.sleep(10);
  if (job.finished != 1 || job.resolver.value != 1 || job.resolver.writes != 1)
   throw new AssertionError("no background recovery after delayed Wi-Fi");
  if (job.onStartJob(params) || job.resolver.writes != 1)
   throw new AssertionError("already enabled switch must not start another write");
  android.app.job.JobInfo change = job.jobs.getPendingJob(42);
  if (change == null || change.persisted || change.trigger == null
        || !change.trigger.uri.value.equals("content://settings/global/adb_wifi_enabled")
        || change.network.transport != android.net.NetworkCapabilities.TRANSPORT_WIFI
        || job.jobs.scheduled.size() != 1)
   throw new AssertionError("missing wireless settings observer");
  job.jobs.cancel(42);
  job.resolver.value = 0;
  if (!job.onStartJob(params)) throw new AssertionError("setting rollback ignored");
  for (int i = 0; i < 300 && job.finished < 2; i++) Thread.sleep(10);
  if (job.finished != 2 || job.resolver.writes != 2 || job.resolver.value != 1
        || job.jobs.getPendingJob(42) == null)
   throw new AssertionError("rollback not recovered or observer not re-armed");
  Wireless.disable(job);
  receiver.onReceive(job, boot);
  if (!job.jobs.scheduled.isEmpty() || job.onStartJob(params) || job.resolver.value != 0)
   throw new AssertionError("manual disable did not cancel recovery");
 }
}""",
}


class WirelessResumeTest(unittest.TestCase):
    def test_awake_switch_requires_confirmed_pico_policy(self):
        src = HERE.parent / "spatial/src/main/java/com/picoforge/linkdesk/companion"
        panel = (src / "LinkDeskPanel.kt").read_text()
        activity = (src / "SpatialActivity.kt").read_text()
        self.assertIn("!app.awakeBusy, awake, onClick = app::toggleAwake", panel)
        self.assertNotIn("awake != null &&", panel)
        self.assertNotIn("SCREEN_BRIGHT_WAKE_LOCK", activity)
        self.assertIn("val awakeEnabled get() = remoteAwake == true", activity)
        self.assertIn("requestedAwake = desired.takeIf { readingAwake }", activity)
        self.assertIn("else -> changeAwake(current.contact, desired)", activity)
        self.assertIn('if (!app.awakeKnown) Label("待确认"', panel)

    def test_poll_reports_independent_preference_and_actual_state(self):
        poll = (HERE.parent / "src/com/picoforge/linkdesk/companion/TransferSession.java").read_text()
        wireless = (HERE.parent / "src/com/picoforge/linkdesk/companion/Wireless.java").read_text()
        self.assertIn('.put("wirelessAutomatic", Wireless.automaticPreference(context))', poll)
        self.assertIn('Boolean wirelessEnabled = Wireless.readEnabled(context);', poll)
        self.assertIn('boolean wirelessReady = Wireless.refreshService(wirelessEnabled, false);', poll)
        self.assertIn('.put("wirelessEnabled", wirelessEnabled)', poll)
        self.assertIn('.put("wirelessReady", wirelessReady)', poll)
        self.assertIn('.put("usbDebuggingEnabled", Wireless.usbDebuggingEnabled(context))', poll)
        self.assertIn('.put("wirelessStopNonce", Wireless.confirmedStop(context, pairing.pin))', poll)
        self.assertIn('.put("wirelessSupported", Wireless.supported(context))', poll)
        self.assertIn('USB_DEBUGGING_KEY = "adb_enabled"', wireless)

    def test_explicit_request_uses_guarded_resume_in_both_activities(self):
        ordinary = (HERE.parent / "src/com/picoforge/linkdesk/companion/MainActivity.java").read_text()
        spatial = (HERE.parent / "spatial/src/main/java/com/picoforge/linkdesk/companion/SpatialActivity.kt").read_text()
        ordinary_intent = ordinary.split("protected void onNewIntent(Intent intent)", 1)[1].split("private void resumeWireless()", 1)[0]
        ordinary_resume = ordinary.split("private void resumeWireless()", 1)[1].split("private ObjectAnimator", 1)[0]
        spatial_intent = spatial.split("override fun onNewIntent(next: Intent)", 1)[1].split("override fun onPause()", 1)[0]
        self.assertIn("resumeWireless();", ordinary_intent)
        self.assertIn("Wireless.resume(this)", ordinary_resume)
        self.assertIn("Wireless.resume(this)", spatial_intent)

    def test_success_requires_tls_service_and_never_shows_switch_only_state(self):
        ordinary = (HERE.parent / "src/com/picoforge/linkdesk/companion/MainActivity.java").read_text()
        spatial = (HERE.parent / "spatial/src/main/java/com/picoforge/linkdesk/companion/SpatialActivity.kt").read_text()
        panel = (HERE.parent / "spatial/src/main/java/com/picoforge/linkdesk/companion/LinkDeskPanel.kt").read_text()
        self.assertNotIn("开关已开启", ordinary + spatial + panel)
        for source in (ordinary, panel):
            self.assertIn("自动开启无线调试", source)
            self.assertIn("WirelessSettings.AUTOMATIC_HINT", source)
            self.assertIn("WirelessSettings.automaticNotice(enabled)", source)
        self.assertIn("automaticWireless.setChecked(Wireless.automatic(this))", ordinary)
        self.assertIn("automaticWireless.setEnabled(view.supported)", ordinary)
        self.assertIn("Wireless.setAutomatic(this, enabled)", ordinary)
        self.assertIn("Wireless.setAutomatic(app, enabled)", panel)
        self.assertIn("SwitchTrack(state.automatic, back, front)", panel)
        for component in ("LiftedControl", "LayeredLogo"):
            body = panel.split("private fun " + component + "(", 1)[1].split("\n}", 1)[0]
            static = body.split("if (LocalBlocked.current)", 1)[1].split("return", 1)[0]
            self.assertNotIn("spatialHoverEffect", static)
            self.assertNotIn("RaisedPlanes(", static)
            self.assertIn("return", body.split("spatialHoverEffectGroup", 1)[0])
        self.assertIn("flatContent(Modifier) else content(Modifier, Modifier)", panel)
        self.assertIn("zOffset { 6.dp.toPx() }", panel)
        self.assertIn("selected != null && !covered) PanelDialog", panel)
        self.assertIn("val canSetAutomatic = flow.supported", panel)
        self.assertLess(panel.index("Label(WirelessSettings.brief(flow)"), panel.index("ActionButton(flow.actionLabel"))
        self.assertLess(panel.index("ActionButton(flow.actionLabel"), panel.index("SwitchTrack(state.automatic"))
        awake = panel.index("val awake = app.awakeEnabled")
        self.assertIn('DeviceGlyph(R.drawable.line_power)', panel[:awake])
        self.assertIn('DeviceGlyph(R.drawable.connection_wifi)', panel[:awake])
        self.assertIn('Label(WirelessSettings.brief(flow), 15, Ink', panel)
        for title, topic in [("无线调试", "无线调试"), ("连上 Wi-Fi 时自动开启无线调试", "自动开启无线调试"),
                             ("保持头显唤醒", "保持头显唤醒"),
                             ("VR LinkDesk 文件夹", "VR LinkDesk 文件夹")]:
            line = panel.index('"' + title + '"')
            help_button = panel.index('HelpButton("' + topic + '"', line)
            self.assertNotIn("weight(1f)", panel[line:help_button])
        self.assertLess(panel.index("SwitchTrack(state.automatic"), awake)
        for topic in ("自动开启无线调试", "保持头显唤醒", "无线调试", "VR LinkDesk 文件夹"):
            self.assertIn(f'HelpButton("{topic}")', panel)
        self.assertIn('ActionButton("知道了", action = close)', panel)
        self.assertIn('detail.get(), "知道了", null, null', ordinary)
        self.assertNotIn("Label(WirelessSettings.AUTOMATIC_HINT", panel)
        self.assertIn("WirelessFlow.resolve(input)", ordinary)
        self.assertIn("WirelessFlow.resolve(input)", spatial)
        self.assertIn("wirelessAction.setEnabled(view.actionEnabled);", ordinary)
        self.assertIn("wirelessAction.setText(view.actionLabel);", ordinary)
        self.assertIn("if (view.ready) {", ordinary)
        self.assertIn("ConnectionBadge(flow.badge)", panel)
        self.assertIn("ActionButton(flow.actionLabel", panel)
        self.assertIn("flow.actionEnabled", panel)
        self.assertIn("val enabled = view.ready", spatial)

    def test_reconnect_without_presence_service(self):
        base = HERE.parent
        panel = (base / "spatial/src/main/java/com/picoforge/linkdesk/companion/LinkDeskPanel.kt").read_text()
        card = panel.split("private fun ComputerCard(", 1)[1].split("private fun AddressTag", 1)[0]
        self.assertEqual(card.count("ConnectionRow("), 4)
        for title in ("USB 连接", "电脑与头显配对", "Wi-Fi 连接", "头显助手连接"):
            self.assertIn(title, card)
        for command in ("ActionButton(", "LiftedControl(", ".clickable", "toggleDirect(", "disconnectWifi("):
            self.assertNotIn(command, card)
        flat = (base / "src/com/picoforge/linkdesk/companion/MainActivity.java").read_text()
        self.assertNotIn("rowButton(", flat.split("private void showComputer()", 1)[1].split("footer(panel", 1)[0])
        manifest = (base / "AndroidManifest.xml").read_text()
        self.assertNotIn("COMPANION_DEVICE_PRESENCE", manifest)
        self.assertNotIn("BIND_COMPANION_DEVICE_SERVICE", manifest)
        for source in (flat, (base / "spatial/src/main/java/com/picoforge/linkdesk/companion/SpatialActivity.kt").read_text()):
            self.assertIn("Wireless.resume(this)", source)
            self.assertIn("DirectJob.resume(this)", source)

    def test_async_completion_reports_result_once(self):
        ordinary = (HERE.parent / "src/com/picoforge/linkdesk/companion/MainActivity.java").read_text()
        spatial = (HERE.parent / "spatial/src/main/java/com/picoforge/linkdesk/companion/SpatialActivity.kt").read_text()
        wireless = (HERE.parent / "src/com/picoforge/linkdesk/companion/Wireless.java").read_text()
        settings = (HERE.parent / "src/com/picoforge/linkdesk/companion/WirelessSettings.java").read_text()
        flow = (HERE.parent / "src/com/picoforge/linkdesk/companion/WirelessFlow.java").read_text()
        self.assertIn("Boolean.FALSE.equals(current) && automatic(c)", wireless)
        self.assertIn("boolean wasWaiting = wirelessWasWaiting;", ordinary)
        self.assertIn("if (wasWaiting && !view.waiting", ordinary)
        self.assertIn("showNotice(view.completionNotice)", ordinary)
        self.assertIn('static final String GUIDE =', flow)
        self.assertIn("当前 Wi-Fi 尚未获系统允许，请用 USB 连接电脑完成配对准备后重试。", flow)
        self.assertIn("static final String GUIDE = WirelessFlow.GUIDE;", settings)
        self.assertIn("val wasWaiting = wirelessWasWaiting", spatial)
        self.assertIn("if (wasWaiting && !flow.waiting", spatial)
        self.assertIn("showNotice(flow.completionNotice)", spatial)

    def test_boot_receiver_and_job_are_registered(self):
        from xml.etree import ElementTree
        manifest = ElementTree.parse(HERE.parent / "AndroidManifest.xml")
        ns = {"a": "http://schemas.android.com/apk/res/android"}
        self.assertIsNotNone(manifest.find(
            "uses-permission[@a:name='android.permission.RECEIVE_BOOT_COMPLETED']", ns))
        self.assertIsNotNone(manifest.find(
            "application/receiver[@a:name='.BootReceiver']/intent-filter/"
            "action[@a:name='android.intent.action.BOOT_COMPLETED']", ns))
        self.assertIsNotNone(manifest.find(
            "application/service[@a:name='.WirelessKeepOnJob'][@a:permission='android.permission.BIND_JOB_SERVICE']", ns))

    def test_shared_wireless_flow_state_machine(self):
        source = HERE.parent / "src/com/picoforge/linkdesk/companion/WirelessFlow.java"
        test = HERE / "WirelessFlowTest.java"
        with __import__("tempfile").TemporaryDirectory() as temp:
            classes = Path(temp) / "classes"
            classes.mkdir()
            subprocess.run([str(JAVA / "javac"), "-encoding", "UTF-8", "-d", str(classes),
                            str(source), str(source.with_name("WirelessSettings.java")), str(test)], check=True)
            subprocess.run([str(JAVA / "java"), "-cp", str(classes),
                            "com.picoforge.linkdesk.companion.WirelessFlowTest"], check=True)

    def test_resume_honors_preference_and_permission(self):
        WORK.mkdir(parents=True, exist_ok=True)
        state = WORK / "cleanup-state.json"
        state.write_text(json.dumps({"taskId": WORK.name, "status": "running", "startedAtUtc": datetime.now(timezone.utc).isoformat()}))
        paths = []
        for name, source in STUBS.items():
            path = WORK / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(source)
            paths.append(str(path))
        source = HERE.parent / "src/com/picoforge/linkdesk/companion"
        classes = WORK / "classes"
        classes.mkdir(exist_ok=True)
        subprocess.run([str(JAVA / "javac"), "-d", str(classes), *paths,
                        str(source / "Wireless.java"), str(source / "WirelessSupport.java"),
                        str(source / "HeartbeatProof.java"), str(source / "HeadsetOperation.java"),
                        str(source / "BootReceiver.java"), str(source / "WirelessKeepOnJob.java")], check=True)
        subprocess.run([str(JAVA / "java"), "-cp", str(classes),
                        "com.picoforge.linkdesk.companion.WirelessResumeTest"], check=True)
        state.write_text(json.dumps({"taskId": WORK.name, "status": "succeeded",
                                     "completedAtUtc": datetime.now(timezone.utc).isoformat()}))


if __name__ == "__main__":
    unittest.main()
