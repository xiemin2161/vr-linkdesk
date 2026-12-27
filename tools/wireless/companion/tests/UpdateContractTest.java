package com.picoforge.linkdesk.companion;

import java.io.IOException;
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
