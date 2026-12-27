package com.picoforge.linkdesk.companion;

import java.io.File;
import java.io.IOException;
import java.nio.file.Files;
import java.util.Arrays;

/** Run with the original APK, release delta ZIP, signed target APK and a scratch path. */
public final class ApkDeltaTest {
    public static void main(String[] args) throws Exception {
        File base = new File(args[0]), patch = new File(args[1]), target = new File(args[2]), out = new File(args[3]);
        ApkDelta.apply(base, patch, out, target.length());
        assert Arrays.equals(Files.readAllBytes(target.toPath()), Files.readAllBytes(out.toPath()));
        try {
            ApkDelta.apply(target, patch, out, target.length());
            throw new AssertionError("必须拒绝错误的基版");
        } catch (IOException expected) { }
        try {
            ApkDelta.apply(base, patch, out, target.length() + 1);
            throw new AssertionError("必须拒绝错误的目标大小");
        } catch (IOException expected) { }
        System.out.println("增量重建及错误基版、大小检查通过");
    }
}
