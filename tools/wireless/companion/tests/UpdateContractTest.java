package com.picoforge.linkdesk.companion;

import java.io.IOException;
import java.io.ByteArrayInputStream;
import java.net.URL;
import java.net.InetAddress;
import java.util.List;
import java.nio.charset.StandardCharsets;
import org.json.JSONObject;
import org.json.JSONArray;

public final class UpdateContractTest {
    public static void main(String[] args) throws Exception {
        String name = "VR-LinkDesk-PICO-arm64-0.50.0.apk";
        JSONObject asset = new JSONObject().put("name", name).put("size", 42)
                .put("digest", "sha256:" + "a".repeat(64))
                .put("browser_download_url", "https://github.com/xiemin2161/vr-linkdesk/releases/download/v0.50.0/" + name);
        JSONObject release = new JSONObject().put("tag_name", "v0.50.0").put("draft", false)
                .put("prerelease", false).put("assets", new JSONArray().put(asset));
        assert CompanionUpdate.select(release, "0.49.9").version.equals("0.50.0");
        assert CompanionUpdate.select(release, "0.49.9").delta() == null;
        String deltaName = "VR-LinkDesk-PICO-arm64-from-0.49.9-to-0.50.0-Delta.zip";
        JSONObject delta = new JSONObject().put("name", deltaName).put("size", 12)
                .put("digest", "sha256:" + "b".repeat(64))
                .put("browser_download_url", "https://github.com/xiemin2161/vr-linkdesk/releases/download/v0.50.0/" + deltaName);
        release.getJSONArray("assets").put(delta);
        assert CompanionUpdate.select(release, "0.49.9").delta().size() == 12;
        assert CompanionUpdate.select(release, "0.49.8").delta() == null;
        delta.put("size", -1);
        assert CompanionUpdate.select(release, "0.49.9").delta() == null;
        delta.put("size", 43);
        assert CompanionUpdate.select(release, "0.49.9").delta() == null;
        assert CompanionUpdate.select(release, "0.50.0") == null;
        assert CompanionUpdate.select(release, "1.0.0") == null;
        assert CompanionUpdate.select(release.put("prerelease", true), "0.49.0") == null;
        release.put("prerelease", false);
        assert CompanionUpdate.select(release.put("draft", true), "0.49.0") == null;
        release.put("draft", false);
        for (String field : new String[]{"size","digest","browser_download_url"}) {
            Object original = asset.get(field);
            asset.put(field, field.equals("size") ? -1 : "invalid");
            try {
                CompanionUpdate.select(release, "0.49.0");
                throw new AssertionError(field);
            } catch (IOException expected) { }
            asset.put(field, original);
        }
        asset.put("name", "VR-LinkDesk-Windows-x64-0.50.0-Setup.exe");
        assertNoHeadsetPackage(release);
        release.put("assets", new JSONArray());
        assertNoHeadsetPackage(release);
        assert CompanionUpdate.select(release, "0.50.0") == null;
        assert CompanionUpdate.acceptedOffset(200, null, 42, 0, 42) == 0;
        assert CompanionUpdate.acceptedOffset(200, null, 42, 20, 42) == 0;
        assert CompanionUpdate.acceptedOffset(206, "bytes 20-41/42", 22, 20, 42) == 20;
        assert CompanionUpdate.acceptedOffset(206, "bytes 20-41/42", -1, 20, 42) == 20;
        assertInvalidRange(206, "bytes 0-21/42", 22);
        assertInvalidRange(206, "bytes 20-41/43", 22);
        assertInvalidRange(206, "bytes 20-41/42", 21);
        assertInvalidRange(200, null, 41);
        assertInvalidRange(416, "bytes */42", 0);
        assert CompanionUpdate.acceptedSegment(206, "bytes 10-19/42", 10, 10, 19, 42);
        assert !CompanionUpdate.acceptedSegment(206, "bytes 10-20/42", 10, 10, 19, 42);
        assert !CompanionUpdate.acceptedSegment(206, "bytes 10-19/43", 10, 10, 19, 42);
        assert !CompanionUpdate.acceptedSegment(200, null, 42, 10, 19, 42);
        assert CompanionUpdate.attachmentSize(206, "bytes 0-0/42", 1) == 42;
        assert CompanionUpdate.attachmentSize(200, null, 42) == 42;
        try {
            CompanionUpdate.attachmentSize(206, "bytes 0-1/42", 2);
            throw new AssertionError();
        } catch (IOException expected) { }
        String manifest = "a".repeat(64) + "  " + name + "\n" + "b".repeat(64) + "  " + deltaName + "\n";
        assert CompanionUpdate.manifestDigest(manifest, name).equals("a".repeat(64));
        assert CompanionUpdate.manifestDigest(manifest, "missing.apk") == null;
        try {
            CompanionUpdate.manifestDigest(manifest + manifest, name);
            throw new AssertionError();
        } catch (IOException expected) { }
        assert CompanionUpdate.latestVersion(new URL("https://github.com/xiemin2161/vr-linkdesk/releases/tag/v0.50.0")).equals("0.50.0");
        for (String invalid : new String[]{"https://github.com/other/vr-linkdesk/releases/tag/v0.50.0",
                "https://github.com/xiemin2161/vr-linkdesk/releases/tag/v0.50.0?foo=1",
                "http://github.com/xiemin2161/vr-linkdesk/releases/tag/v0.50.0",
                "https://github.com.evil.test/xiemin2161/vr-linkdesk/releases/tag/v0.50.0"}) {
            try {
                CompanionUpdate.latestVersion(new URL(invalid));
                throw new AssertionError(invalid);
            } catch (IOException expected) { }
        }
        InetAddress ipv4 = InetAddress.getByName("192.0.2.1"), ipv42 = InetAddress.getByName("192.0.2.2");
        InetAddress ipv6 = InetAddress.getByName("2001:db8::1");
        assert ReleaseHttp.ordered(new InetAddress[]{ipv4, ipv42, ipv6}, "github.com").equals(List.of(ipv4, ipv6, ipv42));
        ReleaseHttp.Body chunks = new ReleaseHttp.Body(new ByteArrayInputStream(
                "2\r\nab\r\n3\r\ncde\r\n0\r\nX-Test: ok\r\n\r\n".getBytes(StandardCharsets.US_ASCII)), -1, true);
        assert new String(chunks.readAllBytes(), StandardCharsets.US_ASCII).equals("abcde");
        ReleaseHttp.Body truncated = new ReleaseHttp.Body(new ByteArrayInputStream(new byte[]{1}), 2, false);
        try {
            truncated.readAllBytes();
            throw new AssertionError();
        } catch (IOException expected) { }
        assert UpdateMotion.spatialOffset(0) == 26;
        assert UpdateMotion.spatialOffset(225) == 13;
        assert UpdateMotion.spatialOffset(450) == 0;
        assert UpdateMotion.spatialOffset(1350) == 0;
        assert UpdateMotion.spatialOffset(1575) == -13;
        assert UpdateMotion.spatialOffset(1800) == 26;
        assert UpdateMotion.spatialAngle(450) == 0;
        assert UpdateMotion.spatialAngle(675) == Math.PI / 2;
        assert UpdateMotion.spatialAngle(900) == Math.PI;
        assert UpdateMotion.spatialAngle(1125) == Math.PI * 1.5;
        assert UpdateMotion.spatialAngle(1350) == 0;
        float[] near = new float[9];
        float[] far = new float[9];
        UpdateMotion.projectLayer(near, 0, 1, -1.8f);
        UpdateMotion.projectLayer(far, 0, 1, 1.8f);
        assert near[2] == -1.8f && far[2] == 1.8f; // Visible thickness at 90°.
        assert near[4] == 1 && near[6] < 0; // Upright Y with perspective.
        assert ActionColors.fill(false, ActionColors.NORMAL) == 0xffe4ecff;
        assert ActionColors.fill(false, ActionColors.HOVERED) == 0xffd2e0ff;
        assert ActionColors.fill(false, ActionColors.PRESSED) == 0xffbccfff;
        assert ActionColors.border(false, ActionColors.NORMAL) == 0xffb9c9fa;
        assert ActionColors.border(false, ActionColors.HOVERED) == 0xff96aef2;
        assert ActionColors.border(false, ActionColors.PRESSED) == 0xff738fe5;
        assert ActionColors.ink(false, ActionColors.NORMAL) == 0xff2549f8;
        assert ActionColors.fill(true, ActionColors.HOVERED) == 0xfff9d8db;
        assert ActionColors.fill(true, ActionColors.PRESSED) == 0xfff4c7cb;
        assert ActionColors.fill(true, ActionColors.DISABLED) == ActionColors.fill(false, ActionColors.DISABLED);
        System.out.println("升级元数据、断点续传、空间箭头关键帧及按钮颜色回归通过");
    }

    private static void assertInvalidRange(int status, String range, long length) throws Exception {
        try {
            CompanionUpdate.acceptedOffset(status, range, length, 20, 42);
            throw new AssertionError("异常响应不得写入更新缓存");
        } catch (IOException expected) { }
    }

    private static void assertNoHeadsetPackage(JSONObject release) throws Exception {
        try {
            CompanionUpdate.select(release, "0.49.0");
            throw new AssertionError("新版缺头显 APK 应与已是最新区分");
        } catch (CompanionUpdate.NoHeadsetPackage expected) { }
    }
}
