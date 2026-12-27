package com.picoforge.linkdesk.companion;

import java.io.*;
import java.security.MessageDigest;
import java.util.zip.ZipFile;

/** Copy unchanged compressed entries without recompressing the signed APK. */
final class ApkDelta {
    static void apply(File base, File delta, File output, long targetSize) throws Exception {
        try (ZipFile zip = new ZipFile(delta);
             RandomAccessFile old = new RandomAccessFile(base, "r")) {
            if (zip.size() != 1 || zip.getEntry("patch.bin") == null || old.length() > 256L * 1024 * 1024
                    || targetSize <= 0 || targetSize > 256L * 1024 * 1024) throw new IOException();
            try (DataInputStream patch = new DataInputStream(new BufferedInputStream(
                    zip.getInputStream(zip.getEntry("patch.bin"))))) {
                if (patch.readInt() != 0x564c4431) throw new IOException();
                byte[] source = new byte[32], expected = new byte[32], buffer = new byte[65536];
                patch.readFully(source);
                patch.readFully(expected);
                if (patch.readInt() != targetSize) throw new IOException();
                MessageDigest hash = MessageDigest.getInstance("SHA-256");
                for (int n; (n = old.read(buffer)) != -1;) hash.update(buffer, 0, n);
                if (!MessageDigest.isEqual(source, hash.digest())) throw new IOException();
                try (OutputStream result = new BufferedOutputStream(new FileOutputStream(output))) {
                    long remaining = targetSize;
                    int runs = 0;
                    while (remaining > 0) {
                        int offset = patch.readInt(), length = patch.readInt();
                        if (++runs > 131072 || offset < -1 || length <= 0 || length > remaining ||
                                (offset >= 0 && (long) offset + length > old.length())) throw new IOException();
                        if (offset >= 0) old.seek(offset);
                        remaining -= length;
                        while (length > 0) {
                            if (Thread.currentThread().isInterrupted()) throw new InterruptedIOException();
                            int n = Math.min(buffer.length, length);
                            if (offset < 0) patch.readFully(buffer, 0, n);
                            else old.readFully(buffer, 0, n);
                            result.write(buffer, 0, n);
                            hash.update(buffer, 0, n);
                            length -= n;
                        }
                    }
                    if (patch.read() != -1 || !MessageDigest.isEqual(expected, hash.digest())) throw new IOException();
                }
            }
        }
    }
}
