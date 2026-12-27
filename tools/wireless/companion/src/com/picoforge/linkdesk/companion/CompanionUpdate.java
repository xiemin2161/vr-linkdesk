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
import java.util.Locale;
import java.util.function.LongConsumer;
import javax.net.ssl.HttpsURLConnection;
import org.json.JSONArray;
import org.json.JSONObject;

public final class CompanionUpdate {
    private static final String REPO = "xiemin2161/vr-linkdesk";
    private static final String API = "https://api.github.com/repos/" + REPO + "/releases/latest";
    public final String version;
    private final String url, digest;
    private final long size;
    private CompanionUpdate delta;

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

    static CompanionUpdate select(JSONObject release, String installed) throws Exception {
        if (release.getBoolean("draft") || release.getBoolean("prerelease")) return null;
        String tag = release.getString("tag_name");
        if (!tag.startsWith("v")) throw new IOException();
        String version = tag.substring(1);
        if (code(version) <= code(installed)) return null;
        String name = "VR-LinkDesk-PICO-arm64-" + version + ".apk";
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
        for (int i = 0; i < assets.length(); i++) {
            JSONObject asset = assets.getJSONObject(i);
            if (!name.equals(asset.getString("name"))) continue;
            long size = asset.getLong("size");
            String hash = asset.getString("digest");
            if (!url.equals(asset.getString("browser_download_url")) || size <= 0 || size > 256L*1024*1024
                    || !hash.matches("sha256:[a-fA-F0-9]{64}")) throw new IOException();
            return new CompanionUpdate(version, url, hash.substring(7), size);
        }
        return null;
    }

    private static HttpsURLConnection connect(String location, boolean release, long offset) throws IOException {
        URL target = new URL(location);
        for (int redirects = 0; redirects <= 3; redirects++) {
            String host = target.getHost();
            if (!"https".equals(target.getProtocol()) || target.getUserInfo() != null || target.getPort() != -1
                    || !(release ? "github.com".equals(host) || "release-assets.githubusercontent.com".equals(host)
                    || "objects.githubusercontent.com".equals(host) : "api.github.com".equals(host))) {
                throw new IOException();
            }
            HttpsURLConnection conn = (HttpsURLConnection) target.openConnection();
            boolean transfer = false;
            try {
                conn.setConnectTimeout(8000);
                conn.setReadTimeout(12000);
                conn.setInstanceFollowRedirects(false);
                conn.setRequestProperty("User-Agent", "VR-LinkDesk-PICO");
                conn.setRequestProperty("Accept-Encoding", "identity");
                if (offset > 0) conn.setRequestProperty("Range", "bytes=" + offset + "-");
                int status = conn.getResponseCode();
                if (status == 301 || status == 302 || status == 307 || status == 308) {
                    String next = conn.getHeaderField("Location");
                    if (next == null) throw new IOException();
                    target = new URL(target, next);
                    continue;
                }
                transfer = true;
                return conn;
            } finally {
                if (!transfer) conn.disconnect();
            }
        }
        throw new IOException();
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
                             LongConsumer progress) throws IOException {
        long count = start;
        byte[] buffer = new byte[65536];
        for (int n; (n = input.read(buffer)) != -1;) {
            count += n;
            if (count > limit) throw new OversizedResponse();
            if (System.nanoTime() > until || Thread.currentThread().isInterrupted()) throw new IOException();
            output.write(buffer, 0, n);
            progress.accept(count);
        }
        return count;
    }

    public static CompanionUpdate check(Context context) throws Exception {
        ByteArrayOutputStream bytes = new ByteArrayOutputStream();
        long until = System.nanoTime() + 15_000_000_000L;
        HttpsURLConnection conn = connect(API, false, 0);
        try {
            if (conn.getResponseCode() != 200 || conn.getContentLengthLong() > 2097152) throw new IOException();
            try (InputStream input = conn.getInputStream()) {
                copy(input, bytes, 0, 2097152, until, ignored -> {});
            }
        } finally {
            conn.disconnect();
        }
        return select(new JSONObject(bytes.toString(StandardCharsets.UTF_8.name())), current(context));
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

    File download(Context context, boolean full, LongConsumer progress) throws Exception {
        CompanionUpdate transfer = full ? this : delta;
        if (transfer == null) throw new IOException();
        File folder = new File(context.getCacheDir(), "updates");
        Files.createDirectories(folder.toPath());
        File apk = new File(folder, "LinkDesk.apk");
        if (matches(apk)) {
            validateApk(context, apk);
            progress.accept(transfer.size);
            return apk;
        }

        Files.deleteIfExists(apk.toPath());
        File partial = transfer.fetch(folder, progress);
        File candidate = partial;
        try {
            if (!full) {
                candidate = File.createTempFile("release-rebuilt-", ".apk", folder);
                ApkDelta.apply(new File(context.getApplicationInfo().sourceDir), partial, candidate, size);
                if (!matches(candidate)) throw new IOException();
            }
            validateApk(context, candidate);
            Files.move(candidate.toPath(), apk.toPath(), StandardCopyOption.ATOMIC_MOVE, StandardCopyOption.REPLACE_EXISTING);
            return apk;
        } finally {
            candidate.delete();
            if (!full) partial.delete();
        }
    }

    private File fetch(File folder, LongConsumer progress) throws Exception {
        File partial = new File(folder, "release-" + version + "-" + size + "-" + digest.toLowerCase(Locale.ROOT) + ".part.apk");
        File[] stale = folder.listFiles((directory, name) -> name.startsWith("release-") && name.endsWith(".apk")
                && !name.equals(partial.getName()));
        if (stale != null) for (File file : stale) Files.deleteIfExists(file.toPath());
        if (partial.length() > size || Files.isSymbolicLink(partial.toPath())) Files.deleteIfExists(partial.toPath());

        if (partial.length() < size) {
            long offset = partial.length();
            long until = System.nanoTime() + 180_000_000_000L;
            HttpsURLConnection conn = connect(url, true, offset);
            try {
                if (offset > 0 && conn.getResponseCode() == 416) {
                    conn.disconnect();
                    offset = 0;
                    conn = connect(url, true, 0);
                }
                long start = acceptedOffset(conn.getResponseCode(), conn.getHeaderField("Content-Range"),
                        conn.getContentLengthLong(), offset, size);
                progress.accept(start);
                try (InputStream input = conn.getInputStream();
                     OutputStream output = new FileOutputStream(partial, start > 0)) {
                    if (copy(input, output, start, size, until, progress) != size) throw new IOException();
                }
            } catch (OversizedResponse e) {
                Files.deleteIfExists(partial.toPath());
                throw e;
            } finally {
                conn.disconnect();
            }
        } else {
            progress.accept(size);
        }

        try {
            if (!matches(partial)) throw new IOException();
        } catch (Exception invalid) {
            Files.deleteIfExists(partial.toPath());
            throw invalid;
        }
        return partial;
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
