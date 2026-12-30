package com.picoforge.linkdesk.companion;

import java.io.IOException;
import java.io.ByteArrayInputStream;
import java.net.URL;
import java.net.InetAddress;
import java.util.ArrayList;
import java.util.List;
import java.io.File;
import java.util.stream.Stream;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import org.json.JSONObject;
import org.json.JSONArray;

public final class UpdateContractTest {
    public static void main(String[] args) throws Exception {
        verifyReleaseSteps();
        if (args.length > 0) {
            JSONArray published = new JSONArray(Files.readString(Path.of(args[0])));
            verifyPublishedSteps(published);
            if (args.length == 3) verifyRebuild(published, Path.of(args[1]), Path.of(args[2]));
        }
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

    private static JSONObject release(String version, String base) throws Exception {
        JSONObject full = asset(version, "VR-LinkDesk-PICO-arm64-" + version + ".apk", 42);
        JSONObject delta = asset(version, "VR-LinkDesk-PICO-arm64-from-" + base + "-to-" + version + "-Delta.zip", 12);
        return new JSONObject().put("tag_name", "v" + version).put("draft", false).put("prerelease", false)
                .put("assets", new JSONArray().put(full).put(delta));
    }

    private static JSONObject asset(String version, String name, int size) throws Exception {
        return new JSONObject().put("name", name).put("size", size).put("digest", "sha256:" + "a".repeat(64))
                .put("browser_download_url", "https://github.com/xiemin2161/vr-linkdesk/releases/download/v" + version + "/" + name);
    }

    private static void verifyPublishedSteps(JSONArray releases) throws Exception {
        String[] chain = {"0.109.2", "0.110.0", "0.110.1", "0.110.2"};
        for (int i = 0; i < chain.length - 1; i++) {
            CompanionUpdate.Plan plan = CompanionUpdate.select(releases, chain[i]);
            assert plan.latestVersion.equals(chain[3]);
            assert plan.incrementalReady();
            assert plan.steps.size() == chain.length - i - 1;
            long total = 0;
            for (int j = 0; j < plan.steps.size(); j++) {
                CompanionUpdate step = plan.steps.get(j);
                assert step.version.equals(chain[i + j + 1]);
                total += step.delta().size();
            }
            assert plan.downloadSize(false) == total;
            assert plan.fullReady() && plan.latest.version.equals(chain[3]);
        }
        assert CompanionUpdate.select(releases, chain[3]) == null;
    }

    private static void verifyReleaseSteps() throws Exception {
        JSONObject step = release("0.110.0", "0.109.2");
        JSONObject middle = release("0.110.1", "0.110.0");
        JSONObject latest = release("0.110.2", "0.110.1");
        JSONObject draft = release("0.111.0", "0.110.2").put("draft", true);
        JSONObject preview = release("0.109.3", "0.109.2").put("prerelease", true);
        JSONArray releases = new JSONArray().put(latest).put(draft).put(middle).put(preview).put(step);
        verifyPublishedSteps(releases);
        JSONObject patch = step.getJSONArray("assets").getJSONObject(1);
        patch.put("digest", "invalid");
        // A bad next delta cannot advance to a later release, even with a valid latest APK.
        CompanionUpdate.Plan plan = CompanionUpdate.select(releases, "0.109.2");
        assert plan.blockedVersion.equals("0.110.0") && !plan.incrementalReady();
        assert plan.fullReady() && plan.latest.version.equals("0.110.2");
        patch.put("digest", "sha256:" + "a".repeat(64));
        step.getJSONArray("assets").getJSONObject(0).put("digest", "invalid");
        plan = CompanionUpdate.select(releases, "0.109.2");
        assert plan.blockedVersion.equals("0.110.0") && !plan.incrementalReady() && plan.fullReady();
        step.put("assets", new JSONArray());
        plan = CompanionUpdate.select(releases, "0.109.2");
        assert plan.blockedVersion.equals("0.110.0") && !plan.incrementalReady() && plan.fullReady();
        // A direct-to-latest delta is not an alternative to the exact consecutive release.
        latest.getJSONArray("assets").put(asset("0.110.2", "VR-LinkDesk-PICO-arm64-from-0.109.2-to-0.110.2-Delta.zip", 1));
        plan = CompanionUpdate.select(releases, "0.109.2");
        assert plan.blockedVersion.equals("0.110.0") && !plan.incrementalReady();
        // A missing final full package digest blocks the chain before the first download.
        latest.put("assets", new JSONArray());
        plan = CompanionUpdate.select(releases, "0.110.0");
        assert !plan.incrementalReady() && !plan.fullReady() && plan.latestVersion.equals("0.110.2");
        assert plan.blockedVersion.equals("0.110.2");
        // A missing middle asset blocks all incremental execution even if the latest APK is available.
        latest.put("assets", release("0.110.2", "0.110.1").getJSONArray("assets"));
        middle.put("assets", new JSONArray());
        plan = CompanionUpdate.select(releases, "0.110.0");
        assert !plan.incrementalReady() && plan.fullReady() && plan.blockedVersion.equals("0.110.1");
        releases.put(middle);
        try {
            CompanionUpdate.select(releases, "0.110.0");
            throw new AssertionError("重复正式版元数据不能作为完整历史使用");
        } catch (IOException expected) { }
    }

    private static Path historyFile(Path history, String prefix, String suffix) throws Exception {
        try (Stream<Path> files = Files.list(history)) {
            return files.filter(file -> file.getFileName().toString().startsWith(prefix + "-") &&
                    file.getFileName().toString().endsWith(suffix)).findFirst().orElseThrow();
        }
    }

    private static void verifyRebuild(JSONArray releases, Path history, Path work) throws Exception {
        CompanionUpdate.Plan plan = CompanionUpdate.select(releases, "0.109.2");
        Path base = historyFile(history, "VR-LinkDesk-PICO-arm64-0.109.2", ".apk");
        Path latest = historyFile(history, "VR-LinkDesk-PICO-arm64-0.110.2", ".apk");
        for (int fail = 0; fail < 3; fail++) {
            final int failure = fail;
            Path dir = Files.createTempDirectory(work, "headset-chain-");
            Path output = dir.resolve("LinkDesk.apk");
            List<String> fetched = new ArrayList<>(), verified = new ArrayList<>();
            List<Long> progress = new ArrayList<>();
            CompanionUpdate.PatchSource source = (patch, report) -> {
                int index = fetched.size();
                String previous = index == 0 ? plan.installedVersion : fetched.get(index - 1);
                Path original = historyFile(history, "VR-LinkDesk-PICO-arm64-from-" + previous + "-to-" + patch.version, ".zip");
                Path copy = Files.createTempFile(dir, "patch-", ".zip");
                Files.copy(original, copy, java.nio.file.StandardCopyOption.REPLACE_EXISTING);
                if (failure == 1 && index == 1) Files.write(copy, new byte[] {0});
                fetched.add(patch.version);
                report.accept(patch.size());
                return copy.toFile();
            };
            CompanionUpdate.ArchiveValidator validator = (step, candidate) -> {
                assert !Files.exists(output) : "仅最终链完成时发布安装包";
                Path expected = historyFile(history, "VR-LinkDesk-PICO-arm64-" + step.version, ".apk");
                assert Files.mismatch(candidate.toPath(), expected) == -1;
                if (failure == 2 && verified.size() == 1) throw new IOException("Invalid archive identity");
                verified.add(step.version);
            };
            try {
                File result = plan.rebuildChain(base.toFile(), dir.toFile(), output.toFile(), source, validator, progress::add);
                assert failure == 0 : "损坏链必须阻断安装";
                assert result.toPath().equals(output) && Files.mismatch(output, latest) == -1;
                assert fetched.equals(List.of("0.110.0", "0.110.1", "0.110.2"));
                assert verified.equals(fetched) && progress.get(progress.size() - 1) == plan.downloadSize(false);
                long last = 0;
                for (long bytes : progress) { assert bytes >= last; last = bytes; }
            } catch (IOException expected) {
                if (failure == 0) throw expected;
                assert !Files.exists(output) && fetched.size() == 2 && verified.equals(List.of("0.110.0"));
            }
            try (Stream<Path> leftovers = Files.list(dir)) {
                assert leftovers.count() == (failure == 0 ? 1 : 0) : "临时包未清理";
            }
        }
        System.out.println("三段正式头显增量真实重建、逐段摘要/验证、中途失败与最终发布检查通过");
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
