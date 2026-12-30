package com.picoforge.linkdesk.companion;

import android.content.Context;
import android.content.pm.PackageInfo;
import android.content.pm.PackageManager;
import android.content.pm.Signature;
import java.io.*;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.StandardCopyOption;
import java.security.MessageDigest;
import java.util.ArrayList;
import java.util.Collections;
import java.util.List;
import java.util.Locale;
import java.util.TreeMap;
import java.util.concurrent.*;
import java.util.function.LongConsumer;
import org.json.JSONArray;
import org.json.JSONObject;

public final class CompanionUpdate {
    private static final String REPO = "xiemin2161/vr-linkdesk";
    private static final String API = "https://api.github.com/repos/" + REPO + "/releases";
    private static final int PAGE_SIZE = 100;
    private static final String RELEASE = "https://github.com/" + REPO + "/releases/";
    private static final long MAX_PACKAGE = 256L * 1024 * 1024;
    private static final long CHECK_CACHE_NS = 30_000_000_000L;
    private static String cachedInstalled;
    private static Plan cachedUpdate;
    private static long cachedAt;
    public final String version;
    private final String url, digest;
    private final long size;
    private CompanionUpdate delta;
    private String apiAssetUrl;
    private volatile String resolvedUrl;
    private volatile boolean preferApi;

    CompanionUpdate delta() { return delta; }

    private CompanionUpdate(String version, String url, String digest, long size) {
        this.version = version;
        this.url = url;
        this.digest = digest;
        this.size = size;
    }

    public static String current(Context context) {
        try {
            return context.getPackageManager().getPackageInfo(context.getPackageName(), 0).versionName;
        } catch (PackageManager.NameNotFoundException e) {
            throw new IllegalStateException(e);
        }
    }

    static int code(String version) throws IOException {
        if (!version.matches("(0|[1-9][0-9]{0,2})([.](0|[1-9][0-9]{0,2})){2}")) throw new IOException();
        int value = 0;
        for (String part : version.split("[.]")) value = value * 1000 + Integer.parseInt(part);
        return value;
    }

    static final class NoHeadsetPackage extends IOException {}

    static final class Plan {
        final String installedVersion, latestVersion, blockedVersion;
        final List<CompanionUpdate> steps;
        final CompanionUpdate latest;

        Plan(String installedVersion, String latestVersion, String blockedVersion,
             List<CompanionUpdate> steps, CompanionUpdate latest) {
            this.installedVersion = installedVersion;
            this.latestVersion = latestVersion;
            this.blockedVersion = blockedVersion;
            this.steps = Collections.unmodifiableList(new ArrayList<>(steps));
            this.latest = latest;
        }

        boolean incrementalReady() {
            return blockedVersion == null && !steps.isEmpty();
        }
        boolean fullReady() { return latest != null; }

        long downloadSize(boolean full) {
            if (full) return latest.size;
            long total = 0;
            for (CompanionUpdate step : steps) total += step.delta.size;
            return total;
        }

        File download(Context context, boolean full, LongConsumer progress) throws Exception {
            if (!installedVersion.equals(current(context)) || (full ? !fullReady() : !incrementalReady())) {
                throw new IOException();
            }
            File folder = new File(context.getCacheDir(), "updates");
            Files.createDirectories(folder.toPath());
            File apk = new File(folder, "LinkDesk.apk");
            if (latest.matches(apk)) {
                latest.validateApk(context, apk);
                progress.accept(downloadSize(full));
                return apk;
            }
            Files.deleteIfExists(apk.toPath());
            if (!full) {
                return rebuildChain(new File(context.getApplicationInfo().sourceDir), folder, apk,
                        (patch, report) -> patch.fetch(folder, report),
                        (step, candidate) -> step.validateApk(context, candidate), progress);
            }
            File candidate = latest.fetch(folder, progress);
            try {
                latest.validateApk(context, candidate);
                Files.move(candidate.toPath(), apk.toPath(), StandardCopyOption.ATOMIC_MOVE, StandardCopyOption.REPLACE_EXISTING);
                return apk;
            } finally {
                candidate.delete();
            }
        }

        // Each stage is privately rebuilt and verified before it can serve as the next base.
        File rebuildChain(File base, File folder, File apk, PatchSource source,
                          ArchiveValidator validator, LongConsumer progress) throws Exception {
            if (!incrementalReady()) throw new IOException();
            File staging = Files.createTempDirectory(folder.toPath(), "chain-").toFile();
            File previous = base, candidate = null;
            long completed = 0;
            try {
                for (CompanionUpdate step : steps) {
                    long offset = completed;
                    File patch = source.fetch(step.delta, bytes -> progress.accept(offset + bytes));
                    try {
                        if (!step.delta.matches(patch)) throw new IOException();
                        candidate = File.createTempFile("rebuilt-", ".apk", staging);
                        ApkDelta.apply(previous, patch, candidate, step.size);
                        if (!step.matches(candidate)) throw new IOException();
                        validator.verify(step, candidate);
                    } finally {
                        patch.delete();
                    }
                    if (previous != base) Files.deleteIfExists(previous.toPath());
                    previous = candidate;
                    candidate = null;
                    completed += step.delta.size;
                    progress.accept(completed);
                }
                Files.move(previous.toPath(), apk.toPath(), StandardCopyOption.ATOMIC_MOVE, StandardCopyOption.REPLACE_EXISTING);
                return apk;
            } finally {
                if (candidate != null) candidate.delete();
                if (previous != base) previous.delete();
                staging.delete();
            }
        }
    }

    interface PatchSource {
        File fetch(CompanionUpdate patch, LongConsumer progress) throws Exception;
    }

    interface ArchiveValidator {
        void verify(CompanionUpdate step, File archive) throws Exception;
    }

    static Plan select(JSONArray releases, String installed) throws Exception {
        int installedCode = code(installed);
        TreeMap<Integer, JSONObject> ordered = new TreeMap<>();
        for (int i = 0; i < releases.length(); i++) {
            JSONObject release = releases.getJSONObject(i);
            if (release.getBoolean("draft") || release.getBoolean("prerelease")) continue;
            String tag = release.getString("tag_name");
            if (!tag.startsWith("v")) continue;
            int value;
            try { value = code(tag.substring(1)); }
            catch (IOException unsupportedTag) { continue; }
            if (ordered.put(value, release) != null) throw new IOException();
        }
        if (ordered.isEmpty() || ordered.lastKey() <= installedCode) return null;
        String previous = installed, blockedVersion = null;
        List<CompanionUpdate> steps = new ArrayList<>();
        CompanionUpdate latest = null;
        for (JSONObject release : ordered.tailMap(installedCode, false).values()) {
            String version = release.getString("tag_name").substring(1);
            CompanionUpdate step = null;
            try { step = select(release, previous); }
            catch (IOException | org.json.JSONException unavailable) { /* Invalid or missing asset blocks the chain. */ }
            if (step == null || step.delta == null) {
                if (blockedVersion == null) blockedVersion = version;
            } else if (blockedVersion == null) steps.add(step);
            previous = version;
            latest = step;
        }
        return new Plan(installed, previous, blockedVersion, steps, latest);
    }

    private static String fullName(String version) {
        return "VR-LinkDesk-PICO-arm64-" + version + ".apk";
    }

    static CompanionUpdate select(JSONObject release, String installed) throws Exception {
        if (release.getBoolean("draft") || release.getBoolean("prerelease")) return null;
        String tag = release.getString("tag_name");
        if (!tag.startsWith("v")) throw new IOException();
        String version = tag.substring(1);
        if (code(version) <= code(installed)) return null;
        String name = fullName(version);
        CompanionUpdate full = asset(release, version, name);
        if (full == null) throw new NoHeadsetPackage();
        String patch = "VR-LinkDesk-PICO-arm64-from-" + installed + "-to-" + version + "-Delta.zip";
        try {
            CompanionUpdate delta = asset(release, version, patch);
            if (delta != null && delta.size < full.size) full.delta = delta;
        } catch (IOException | org.json.JSONException invalidDelta) {
            // The independently verified full package still requires explicit consent.
            return full;
        }
        return full;
    }

    private static CompanionUpdate asset(JSONObject release, String version, String name) throws Exception {
        String url = "https://github.com/" + REPO + "/releases/download/v" + version + "/" + name;
        JSONArray assets = release.getJSONArray("assets");
        CompanionUpdate result = null;
        for (int i = 0; i < assets.length(); i++) {
            JSONObject asset = assets.getJSONObject(i);
            if (!name.equals(asset.getString("name"))) continue;
            if (result != null) throw new IOException();
            long size = asset.getLong("size");
            String hash = asset.getString("digest");
            if (!url.equals(asset.getString("browser_download_url")) || size <= 0 || size > MAX_PACKAGE
                    || !hash.matches("sha256:[a-fA-F0-9]{64}")) throw new IOException();
            result = new CompanionUpdate(version, url, hash.substring(7), size);
            long id = asset.optLong("id", 0);
            if (id > 0) result.apiAssetUrl = "https://api.github.com/repos/" + REPO + "/releases/assets/" + id;
        }
        return result;
    }

    static ReleaseHttp.Response connect(String location, boolean release, String range) throws IOException {
        return ReleaseHttp.open(new URL(location), release, range, true);
    }

    static String latestVersion(URL redirect) throws IOException {
        ReleaseHttp.checked(redirect, true);
        if (!"github.com".equals(redirect.getHost()) || redirect.getQuery() != null) throw new IOException();
        String prefix = "/" + REPO + "/releases/tag/v";
        if (!redirect.getPath().startsWith(prefix)) throw new IOException();
        String version = redirect.getPath().substring(prefix.length());
        code(version);
        return version;
    }

    static String manifestDigest(String manifest, String name) throws IOException {
        String hash = null;
        for (String line : manifest.split("\\r?\\n")) {
            if (!line.matches("[a-fA-F0-9]{64}  [A-Za-z0-9._-]+")) continue;
            if (!name.equals(line.substring(66))) continue;
            if (hash != null) throw new IOException();
            hash = line.substring(0, 64);
        }
        return hash;
    }

    static long attachmentSize(int status, String range, long length) throws IOException {
        long size;
        if (status == 206 && range != null && range.matches("bytes 0-0/[1-9][0-9]{0,8}")
                && (length == 1 || length < 0)) {
            size = Long.parseLong(range.substring("bytes 0-0/".length()));
        } else if (status == 200 && range == null) size = length;
        else throw new IOException();
        if (size <= 0 || size > MAX_PACKAGE) throw new IOException();
        return size;
    }

    static boolean acceptedSegment(int status, String range, long length, long start, long end, long size) {
        return status == 206 && ("bytes " + start + "-" + end + "/" + size).equals(range)
                && (length < 0 || length == end - start + 1);
    }

    static long acceptedOffset(int status, String range, long length, long offset, long size) throws IOException {
        if (status == 200 && range == null && (length < 0 || length == size)) return 0;
        String expected = "bytes " + offset + "-" + (size - 1) + "/" + size;
        if (status == 206 && offset > 0 && expected.equals(range) && (length < 0 || length == size - offset)) {
            return offset;
        }
        throw new IOException();
    }

    private static class OversizedResponse extends IOException {}

    private static long copy(InputStream input, OutputStream output, long start, long limit, long until,
                             LongConsumer progress, boolean detectSlow) throws IOException {
        long count = start, checkpoint = start, checked = System.nanoTime();
        byte[] buffer = new byte[65536];
        for (int n; (n = input.read(buffer)) != -1;) {
            count += n;
            if (count > limit) throw new OversizedResponse();
            long now = System.nanoTime();
            if (now > until || Thread.currentThread().isInterrupted()) throw new IOException();
            output.write(buffer, 0, n);
            progress.accept(count);
            if (detectSlow && now - checked >= 10_000_000_000L && count < limit) {
                if (count - checkpoint < 640 * 1024) throw new IOException();
                checked = now;
                checkpoint = count;
            }
        }
        return count;
    }

    private static String readText(String location, boolean release, int limit) throws IOException {
        ByteArrayOutputStream bytes = new ByteArrayOutputStream();
        long until = System.nanoTime() + 15_000_000_000L;
        try (ReleaseHttp.Response response = connect(location, release, null)) {
            if (response.status != 200 || response.length > limit) throw new IOException();
            copy(response.body, bytes, 0, limit, until, ignored -> {}, false);
        }
        return bytes.toString(StandardCharsets.UTF_8.name());
    }

    private static CompanionUpdate fallbackAsset(String manifest, String version, String name) throws IOException {
        String digest = manifestDigest(manifest, name);
        if (digest == null) return null;
        String url = RELEASE + "download/v" + version + "/" + name;
        try (ReleaseHttp.Response response = connect(url, true, "bytes=0-0")) {
            return new CompanionUpdate(version, url, digest,
                    attachmentSize(response.status, response.header("content-range"), response.length));
        }
    }

    private static Plan fallback(String installed) throws IOException {
        String version;
        URL latest = new URL(RELEASE + "latest");
        try (ReleaseHttp.Response response = ReleaseHttp.open(latest, true, null, false)) {
            if (!response.redirect() || response.header("location") == null) throw new IOException();
            version = latestVersion(new URL(latest, response.header("location")));
        }
        if (code(version) <= code(installed)) return null;
        String manifest = readText(RELEASE + "download/v" + version + "/SHA256SUMS.txt", true, 65536);
        CompanionUpdate full = fallbackAsset(manifest, version, fullName(version));
        if (full == null) throw new NoHeadsetPackage();
        // The latest redirect cannot establish which official release immediately follows the installed version.
        return new Plan(installed, version, version, Collections.emptyList(), full);
    }

    private static JSONArray releases() throws Exception {
        JSONArray releases = new JSONArray();
        for (int page = 1; page <= 100; page++) {
            JSONArray batch = new JSONArray(readText(API + "?per_page=" + PAGE_SIZE + "&page=" + page, false, 8388608));
            if (batch.length() > PAGE_SIZE) throw new org.json.JSONException("Invalid release page");
            for (int i = 0; i < batch.length(); i++) releases.put(batch.getJSONObject(i));
            if (batch.length() < PAGE_SIZE) return releases;
        }
        throw new org.json.JSONException("Incomplete release history");
    }

    public static synchronized Plan check(Context context) throws Exception {
        String installed = current(context);
        if (installed.equals(cachedInstalled) && System.nanoTime() - cachedAt < CHECK_CACHE_NS) return cachedUpdate;
        JSONArray metadata;
        try {
            metadata = releases();
        } catch (IOException unavailable) {
            if (Thread.currentThread().isInterrupted()) throw unavailable;
            metadata = null;
        }
        // Never replace a rejected API identity or digest with alternate metadata.
        Plan result = metadata == null ? fallback(installed) : select(metadata, installed);
        cachedInstalled = installed;
        cachedUpdate = result;
        cachedAt = System.nanoTime();
        return result;
    }

    private static Signature signer(PackageInfo info) throws IOException {
        if (info == null || info.signingInfo == null) throw new IOException();
        Signature[] signers = info.signingInfo.getApkContentsSigners();
        if (signers == null || signers.length != 1) throw new IOException();
        return signers[0];
    }

    long size() {
        return size;
    }

    private File fetch(File folder, LongConsumer progress) throws Exception {
        File partial = new File(folder, "release-" + version + "-" + size + "-" + digest.toLowerCase(Locale.ROOT) + ".part.apk");
        File[] stale = folder.listFiles((directory, name) -> name.startsWith("release-") && name.endsWith(".apk")
                && !name.equals(partial.getName()));
        if (stale != null) for (File file : stale) Files.deleteIfExists(file.toPath());
        if (partial.length() > size || Files.isSymbolicLink(partial.toPath())) Files.deleteIfExists(partial.toPath());

        if (partial.length() < size) {
            long until = System.nanoTime() + TimeUnit.MINUTES.toNanos(30);
            if (size - partial.length() >= 4L * 1024 * 1024) {
                try {
                    try (ReleaseHttp.Response probe = transferConnect("bytes=0-0")) {
                        if (!acceptedSegment(probe.status, probe.header("content-range"), probe.length, 0, 0, size))
                            throw new IOException();
                    }
                    fetchSegments(partial, Math.min(until, System.nanoTime() + 100_000_000_000L), progress);
                } catch (InterruptedException stopped) {
                    Thread.currentThread().interrupt();
                    throw new IOException(stopped);
                } catch (IOException unsupportedOrSlow) { /* resume with the established single-stream path */ }
            }
            if (partial.length() < size) fetchSingle(partial, until, progress);
        } else progress.accept(size);

        try {
            if (!matches(partial)) throw new IOException();
        } catch (Exception invalid) {
            Files.deleteIfExists(partial.toPath());
            throw invalid;
        }
        return partial;
    }

    private static boolean usable(ReleaseHttp.Response response) {
        String type = response.header("content-type");
        return (response.status == 200 || response.status == 206 || response.status == 416)
                && (type == null || !type.toLowerCase(Locale.ROOT).contains("json"));
    }

    private ReleaseHttp.Response transferConnect(String range) throws IOException {
        String resolved = resolvedUrl;
        if (resolved != null) {
            try {
                ReleaseHttp.Response response = connect(resolved, true, range);
                if (usable(response)) return response;
                response.close();
            } catch (IOException expiredOrSlow) { /* obtain a fresh official redirect */ }
            preferApi = true;
            resolvedUrl = null;
        }
        synchronized (this) {
            if (resolvedUrl != null) {
                try {
                    ReleaseHttp.Response response = connect(resolvedUrl, true, range);
                    if (usable(response)) return response;
                    response.close();
                } catch (IOException expiredOrSlow) { /* obtain a fresh official redirect */ }
                resolvedUrl = null;
                preferApi = true;
            }
            String[] entries = preferApi ? new String[] {apiAssetUrl, url} : new String[] {url, apiAssetUrl};
            for (String entry : entries) {
                if (entry == null) continue;
                try {
                    ReleaseHttp.Response response = connect(entry, true, range);
                    if (usable(response)) {
                        resolvedUrl = response.url.toString();
                        return response;
                    }
                    response.close();
                } catch (IOException unavailable) { /* try the second official GitHub entry */ }
            }
        }
        throw new IOException();
    }

    private void routeSlow(ReleaseHttp.Response response) {
        response.slow();
        preferApi = true;
        if (response.url.toString().equals(resolvedUrl)) resolvedUrl = null;
    }

    private void fetchSingle(File partial, long until, LongConsumer progress) throws IOException {
        IOException failure = null;
        for (int attempt = 0; attempt < 3 && System.nanoTime() < until; attempt++) {
            if (Thread.currentThread().isInterrupted()) throw new IOException();
            long offset = partial.length();
            if (offset == size) return;
            ReleaseHttp.Response response = null;
            try {
                response = transferConnect(offset > 0 ? "bytes=" + offset + "-" : null);
                if (offset > 0 && response.status == 416) {
                    response.close();
                    offset = 0;
                    response = transferConnect(null);
                }
                long start = acceptedOffset(response.status, response.header("content-range"), response.length, offset, size);
                progress.accept(start);
                try (OutputStream output = new FileOutputStream(partial, start > 0)) {
                    if (copy(response.body, output, start, size, until, progress, attempt < 2) != size) throw new IOException();
                }
                return;
            } catch (OversizedResponse e) {
                Files.deleteIfExists(partial.toPath());
                throw e;
            } catch (IOException e) {
                failure = e;
                if (response != null) routeSlow(response);
            } finally {
                if (response != null) response.close();
            }
        }
        throw failure == null ? new IOException() : failure;
    }

    private void fetchSegments(File partial, long until, LongConsumer progress) throws IOException, InterruptedException {
        long offset = partial.length(), remaining = size - offset;
        int count = (int) Math.min(4, Math.max(2, remaining / (2 * 1024 * 1024)));
        long segmentSize = (remaining + count - 1) / count;
        File[] files = new File[count];
        long[] received = new long[count];
        ExecutorService workers = Executors.newFixedThreadPool(count);
        CompletionService<Void> completions = new ExecutorCompletionService<>(workers);
        try {
            for (int i = 0; i < count; i++) files[i] = File.createTempFile("release-segment-", ".part.apk", partial.getParentFile());
            for (int i = 0; i < count; i++) {
                final int index = i;
                long start = offset + i * segmentSize, end = Math.min(size - 1, start + segmentSize - 1);
                completions.submit(() -> {
                    fetchSegment(files[index], start, end, until, bytes -> {
                        synchronized (received) {
                            received[index] = bytes;
                            long total = offset;
                            for (long done : received) total += done;
                            progress.accept(total);
                        }
                    });
                    return null;
                });
            }
            for (int i = 0; i < count; i++) {
                Future<Void> done = completions.poll(Math.max(1, until - System.nanoTime()), TimeUnit.NANOSECONDS);
                if (done == null) throw new IOException();
                done.get();
            }
            // Only completed, validated ranges are appended to the original resumable file.
            try (OutputStream output = new FileOutputStream(partial, true)) {
                for (File segment : files) Files.copy(segment.toPath(), output);
            }
        } catch (ExecutionException failed) {
            throw new IOException(failed.getCause());
        } finally {
            workers.shutdownNow();
            try {
                workers.awaitTermination(10, TimeUnit.SECONDS);
            } finally {
                for (File segment : files) if (segment != null) segment.delete();
            }
        }
    }

    private void fetchSegment(File file, long start, long end, long until, LongConsumer progress) throws IOException {
        IOException failure = null;
        for (int attempt = 0; attempt < 2 && System.nanoTime() < until; attempt++) {
            if (Thread.currentThread().isInterrupted()) throw new IOException();
            long offset = start + file.length();
            if (offset == end + 1) return;
            try (ReleaseHttp.Response response = transferConnect("bytes=" + offset + "-" + end)) {
                if (!acceptedSegment(response.status, response.header("content-range"), response.length, offset, end, size)) {
                    throw new IOException();
                }
                try (OutputStream output = new FileOutputStream(file, true)) {
                    if (copy(response.body, output, offset - start, end - start + 1, until, progress, attempt == 0) != end - start + 1)
                        throw new IOException();
                } catch (IOException e) {
                    routeSlow(response);
                    throw e;
                }
                return;
            } catch (OversizedResponse e) {
                throw e;
            } catch (IOException e) {
                failure = e;
            }
        }
        throw failure == null ? new IOException() : failure;
    }

    private boolean matches(File file) throws Exception {
        if (!file.isFile() || file.length() != size || Files.isSymbolicLink(file.toPath())) return false;
        MessageDigest hash = MessageDigest.getInstance("SHA-256");
        try (InputStream input = new FileInputStream(file)) {
            byte[] buffer = new byte[65536];
            for (int n; (n = input.read(buffer)) != -1;) hash.update(buffer, 0, n);
        }
        String actual = String.format(Locale.ROOT, "%064x", new java.math.BigInteger(1, hash.digest()));
        return digest.equalsIgnoreCase(actual);
    }

    private void validateApk(Context context, File apk) throws Exception {
        PackageManager pm = context.getPackageManager();
        PackageInfo installed = pm.getPackageInfo(context.getPackageName(), PackageManager.GET_SIGNING_CERTIFICATES);
        PackageInfo next = pm.getPackageArchiveInfo(apk.getPath(),
                PackageManager.GET_SIGNING_CERTIFICATES | PackageManager.GET_ACTIVITIES);
        if (next == null || !installed.packageName.equals(next.packageName) || !version.equals(next.versionName)
                || next.getLongVersionCode() != code(version) || next.getLongVersionCode() <= installed.getLongVersionCode()
                || !signer(installed).equals(signer(next)) || next.activities == null) throw new IOException();
        for (android.content.pm.ActivityInfo activity : next.activities) {
            if ((installed.packageName + ".SpatialActivity").equals(activity.name)) return;
        }
        throw new IOException();
    }
}
