import android.content.ClipData;
import android.content.ClipDescription;
import android.content.ClipboardManager;
import android.content.ContentValues;
import android.content.Context;
import android.net.Uri;
import android.os.Binder;
import android.os.Bundle;
import android.os.IBinder;
import android.os.ParcelFileDescriptor;
import android.content.pm.ApplicationInfo;
import android.content.pm.PackageManager;
import android.content.res.Configuration;
import android.content.res.Resources;
import android.graphics.Bitmap;
import android.graphics.BitmapFactory;
import android.media.MediaMetadataRetriever;
import android.media.ExifInterface;
import android.graphics.Matrix;
import org.json.JSONArray;
import android.graphics.Canvas;
import android.graphics.Color;
import android.graphics.Paint;
import android.graphics.Path;
import android.graphics.PorterDuff;
import android.graphics.PorterDuffXfermode;
import android.graphics.Rect;
import android.graphics.RectF;
import android.graphics.drawable.Drawable;
import android.os.Looper;
import android.util.Base64;
import java.io.ByteArrayOutputStream;
import java.io.File;
import java.util.Locale;
import org.json.JSONObject;

/** Short-lived shell process. No resident service or APK installation. */
public final class AppCatalog {
    private static final int SIDE = 192;

    // Keep the original silhouette. Only enlarge compact marks on pale, empty surrounds.
    private static Bitmap thumbnail(Bitmap raw) {
        Rect opaque = new Rect(), ink = new Rect();
        int[] pixels = new int[SIDE * SIDE];
        raw.getPixels(pixels, 0, SIDE, 0, 0, SIDE, SIDE);
        for (int i = 0; i < pixels.length; i++) {
            int color = pixels[i];
            if (Color.alpha(color) < 48) continue;
            int x = i % SIDE, y = i / SIDE;
            opaque.union(x, y, x + 1, y + 1);
            if (Math.min(Color.red(color), Math.min(Color.green(color), Color.blue(color))) < 235)
                ink.union(x, y, x + 1, y + 1);
        }
        Bitmap result = Bitmap.createBitmap(96, 96, Bitmap.Config.ARGB_8888);
        if (opaque.isEmpty()) return result;
        Canvas canvas = new Canvas(result);
        Paint paint = new Paint(Paint.ANTI_ALIAS_FLAG | Paint.FILTER_BITMAP_FLAG);
        int edge = Math.max(opaque.width(), opaque.height());
        float scale = 96f / edge;
        RectF frame = new RectF(48 - opaque.width()*scale/2, 48 - opaque.height()*scale/2,
                               48 + opaque.width()*scale/2, 48 + opaque.height()*scale/2);
        canvas.drawBitmap(raw, opaque, frame, paint);
        int mark = Math.max(ink.width(), ink.height());
        if (mark > edge * .24f && mark < edge * .72f
                && Math.abs(ink.centerX() - opaque.centerX()) < edge * .08f
                && Math.abs(ink.centerY() - opaque.centerY()) < edge * .08f) {
            int radius = Math.round(mark * .60f);
            Rect crop = new Rect(ink.centerX()-radius, ink.centerY()-radius,
                                 ink.centerX()+radius, ink.centerY()+radius);
            if (opaque.contains(crop)) {
                paint.setXfermode(new PorterDuffXfermode(PorterDuff.Mode.SRC_ATOP));
                canvas.drawBitmap(raw, crop, new RectF(0, 0, 96, 96), paint);
            }
        }
        // Clear only the corners. A prefilled mask leaks into non-square margins.
        Path corners = new Path();
        corners.addRoundRect(0, 0, 96, 96, 20, 20, Path.Direction.CW);
        corners.setFillType(Path.FillType.INVERSE_EVEN_ODD);
        paint.setXfermode(new PorterDuffXfermode(PorterDuff.Mode.CLEAR));
        canvas.drawPath(corners, paint);
        return result;
    }

    private static String icon(Drawable drawable) {
        if (drawable == null) return "";
        Bitmap raw = Bitmap.createBitmap(SIDE, SIDE, Bitmap.Config.ARGB_8888);
        drawable.setBounds(0, 0, SIDE, SIDE);
        drawable.draw(new Canvas(raw));
        Bitmap image = thumbnail(raw);
        raw.recycle();
        ByteArrayOutputStream data = new ByteArrayOutputStream();
        image.compress(Bitmap.CompressFormat.PNG, 100, data);
        image.recycle();
        return Base64.encodeToString(data.toByteArray(), Base64.NO_WRAP);
    }

    private static long size(ApplicationInfo app) {
        File apk = new File(app.sourceDir);
        if (!apk.isFile()) return -1;
        long bytes = apk.length();
        if (app.splitSourceDirs != null) {
            for (String path : app.splitSourceDirs) bytes += new File(path).length();
        }
        File[] obbs = new File("/sdcard/Android/obb", app.packageName).listFiles();
        if (obbs != null) {
            for (File file : obbs)
                if (file.isFile() && file.getName().endsWith(".obb")) bytes += file.length();
        }
        return bytes;
    }

    private static Bitmap mediaFrame(File file) throws Exception {
        String path = file.getPath();
        String name = file.getName().toLowerCase(Locale.ROOT);
        if (name.matches(".*[.](mp4|m4v|mov|avi|wmv|webm|mkv|3gp|mpeg|mpg|ts|flv)")) {
            MediaMetadataRetriever reader = new MediaMetadataRetriever();
            try {
                try (java.io.FileInputStream input = new java.io.FileInputStream(file)) {
                    reader.setDataSource(input.getFD());
                }
                int w = Integer.parseInt(reader.extractMetadata(MediaMetadataRetriever.METADATA_KEY_VIDEO_WIDTH));
                int h = Integer.parseInt(reader.extractMetadata(MediaMetadataRetriever.METADATA_KEY_VIDEO_HEIGHT));
                float scale = 256f / Math.max(1, Math.max(w, h));
                return reader.getScaledFrameAtTime(-1, MediaMetadataRetriever.OPTION_CLOSEST_SYNC,
                    Math.max(1, Math.round(w * scale)), Math.max(1, Math.round(h * scale)));
            } finally { reader.release(); }
        }
        BitmapFactory.Options opts = new BitmapFactory.Options();
        opts.inJustDecodeBounds = true;
        BitmapFactory.decodeFile(path, opts);
        int side = Math.max(opts.outWidth, opts.outHeight);
        if (side <= 0 || side > 100000) return null;
        opts.inJustDecodeBounds = false;
        opts.inSampleSize = 1;
        while (side / opts.inSampleSize > 384) opts.inSampleSize *= 2;
        Bitmap raw = BitmapFactory.decodeFile(path, opts);
        if (raw == null) return null;
        try {
            int orientation = new ExifInterface(path).getAttributeInt(ExifInterface.TAG_ORIENTATION, 1);
            int rotation = orientation == 6 ? 90 : orientation == 3 ? 180 : orientation == 8 ? 270 : 0;
            if (rotation != 0) {
                Matrix matrix = new Matrix();
                matrix.postRotate(rotation);
                return Bitmap.createBitmap(raw, 0, 0, raw.getWidth(), raw.getHeight(), matrix, true);
            }
        } catch (Exception ignored) { }
        return raw;
    }

    private static void mediaBatch(String encoded) throws Exception {
        JSONArray args = new JSONArray(new String(Base64.decode(encoded, Base64.DEFAULT), "UTF-8"));
        File root = new File("/sdcard").getCanonicalFile();
        File dir = new File(root, args.getString(0));
        if (!dir.equals(dir.getCanonicalFile())) return;
        // Limit concurrent hardware decoders. A bad video must not block
        // thumbnails for the rest of the batch.
        java.util.concurrent.ExecutorService workers = java.util.concurrent.Executors.newFixedThreadPool(2);
        try {
            for (int i = 1; i < args.length() && i <= 12; i++) {
                File file = new File(dir, args.getString(i));
                int index = i - 1;
                workers.execute(() -> printFrame(file, index));
            }
        } finally {
            workers.shutdown();
            workers.awaitTermination(30, java.util.concurrent.TimeUnit.SECONDS);
        }
    }

    private static void printFrame(File file, int index) {
        Bitmap frame = null;
        try {
            if (!file.isFile() || !file.equals(file.getCanonicalFile())) return;
            frame = mediaFrame(file);
            if (frame == null) return;
            ByteArrayOutputStream bytes = new ByteArrayOutputStream();
            if (frame.compress(Bitmap.CompressFormat.JPEG, 82, bytes))
                System.out.println(index + ":" + Base64.encodeToString(bytes.toByteArray(), Base64.NO_WRAP));
        } catch (Exception ignored) { /* Keep the file type icon for unsupported media. */ }
        finally { if (frame != null) frame.recycle(); }
    }

    // Never traverse private data, follow symlinks or send file contents to the host.
    private static int visited;
    private static boolean partial;
    private static final long LARGE = 500L * 1024 * 1024;
    private static void inventory(File dir, String prefix, int depth, long deadline) {
        if (depth > 18) { partial = true; return; }
        File[] files = dir.listFiles();
        if (files == null) { partial = true; return; }
        for (File file : files) {
            if (++visited > 40000 || android.os.SystemClock.elapsedRealtime() > deadline) {
                partial = true;
                return;
            }
            String name = file.getName();
            String path = prefix.isEmpty() ? name : prefix + "/" + name;
            String lower = path.toLowerCase(Locale.ROOT);
            try {
                android.system.StructStat st = android.system.Os.lstat(file.getPath());
                boolean folder = android.system.OsConstants.S_ISDIR(st.st_mode);
                boolean appData = lower.startsWith("android/data/") && depth == 2;
                if (folder && !appData) {
                    if (name.startsWith(".") || (depth == 1 && prefix.equalsIgnoreCase("Android")
                            && !lower.equals("android/obb") && !lower.equals("android/data"))) continue;
                    inventory(file, path, depth + 1, deadline);
                    continue;
                }
                if (!folder && !android.system.OsConstants.S_ISREG(st.st_mode)) continue;
                if (!folder && st.st_size < LARGE && !lower.startsWith("android/obb/")
                        && !lower.matches(".*[.](apk|xapk|apks|zip|rar|7z|obb|tmp|log|jpg|jpeg|png|mp4|mov|mkv|webm)$")
                        && !name.startsWith(".linkdesk-") && !name.startsWith("LinkDesk-Recovery-")) continue;
                JSONObject row = new JSONObject();
                row.put("path", path);
                row.put("dir", folder);
                row.put("size", folder ? 0L : st.st_size);
                row.put("mtime", st.st_mtime);
                row.put("inode", st.st_ino);
                row.put("ctime", st.st_ctime);
                System.out.println(row.toString());
            } catch (Exception ignored) { partial = true; }
        }
    }

    // Only reconstructible caches with known layouts. In particular, never descend
    // into video_cache/mdlDownload or mdlManual, even when Android exposes them.
    private static void cacheFiles(File dir, String kind, int depth, java.util.List<File> out)
            throws Exception {
        if (depth > 5 || !dir.isDirectory() || !dir.canWrite()
                || !dir.getCanonicalPath().equals(dir.getPath())) return;
        File[] children = dir.listFiles();
        if (children == null) return;
        for (File f : children) {
            if (++visited > 30000) throw new java.io.IOException();
            String name = f.getName();
            if (name.startsWith(".") || name.length() > 240) continue;
            android.system.StructStat st = android.system.Os.lstat(f.getPath());
            if (android.system.OsConstants.S_ISDIR(st.st_mode)) {
                if (!kind.equals("video_cache") && name.matches("[0-9a-fA-F_-]+"))
                    cacheFiles(f, kind, depth + 1, out);
                continue;
            }
            if (!android.system.OsConstants.S_ISREG(st.st_mode) || st.st_nlink != 1
                    || st.st_size <= 0 || !f.getCanonicalPath().equals(f.getPath())) continue;
            String lower = name.toLowerCase(Locale.ROOT);
            if (kind.equals("video_cache") ? lower.endsWith(".mdl")
                    : kind.equals("video_thumbnail_cache") ? lower.matches(".*[.](png|jpg|webp)")
                    : lower.endsWith(".cnt")) out.add(f);
        }
    }

    private static JSONObject externalCache(ApplicationInfo app, String approved) throws Exception {
        File base = new File(new File("/sdcard").getCanonicalFile(), "Android/data/" + app.packageName + "/cache");
        java.util.List<File> files = new java.util.ArrayList<>();
        visited = 0;
        if (app.packageName.equals("com.ss.android.vrlive") || app.packageName.equals("com.ss.android.picotv")
                || app.packageName.equals("com.ss.android.dreams")) {
            for (String kind : new String[]{"video_cache","video_thumbnail_cache","ImagePipeLine","SmallImagePipeLine"})
                cacheFiles(new File(base, kind), kind, 0, files);
        }
        java.util.Collections.sort(files);
        java.security.MessageDigest md = java.security.MessageDigest.getInstance("SHA-256");
        java.util.List<String> stamps = new java.util.ArrayList<>();
        long bytes = 0;
        for (File f : files) {
            String stamp = cacheStamp(f);
            stamps.add(stamp);
            md.update(stamp.getBytes("UTF-8"));
            bytes += f.length();
        }
        String hash = Base64.encodeToString(md.digest(), Base64.NO_WRAP | Base64.URL_SAFE);
        JSONObject result = new JSONObject().put("size", bytes).put("snapshot", hash);
        if (approved != null) {
            if (!hash.equals(approved)) throw new java.io.IOException();
            long removed = 0;
            int count = 0;
            for (int i = 0; i < files.size(); i++) {
                File f = files.get(i);
                try {
                    if (!stamps.get(i).equals(cacheStamp(f))) continue;
                    android.system.StructStat original = android.system.Os.lstat(f.getPath());
                    File stage = new File(f.getParentFile(), ".linkdesk-" + java.util.UUID.randomUUID());
                    if (stage.exists() || !f.renameTo(stage)) continue;
                    try {
                        android.system.StructStat moved = android.system.Os.lstat(stage.getPath());
                        if (android.system.OsConstants.S_ISREG(moved.st_mode)
                                && stage.getCanonicalPath().equals(stage.getPath())
                                && moved.st_ino == original.st_ino && moved.st_dev == original.st_dev
                                && moved.st_size == original.st_size && moved.st_mtime == original.st_mtime
                                && moved.st_nlink == 1 && stage.delete()) {
                            removed += moved.st_size;
                            count++;
                        }
                    } finally {
                        if (stage.exists() && !f.exists()) stage.renameTo(f);
                    }
                } catch (Exception ignored) { /* Changed or no longer accessible. */ }
            }
            result.put("removed", removed).put("count", count);
        }
        return result;
    }

    private static String cacheStamp(File f) throws Exception {
        android.system.StructStat st = android.system.Os.lstat(f.getPath());
        if (!android.system.OsConstants.S_ISREG(st.st_mode) || st.st_nlink != 1
                || !f.getCanonicalPath().equals(f.getPath())) throw new java.io.IOException();
        return f.getPath() + "\0" + st.st_ino + ":" + st.st_size + ":" + st.st_mtime + ":" + st.st_ctime + "\0";
    }


    private static byte[] clipBytes(java.io.InputStream stream, int limit) throws Exception {
        ByteArrayOutputStream bytes = new ByteArrayOutputStream();
        byte[] buffer = new byte[16384];
        int n;
        while ((n = stream.read(buffer)) != -1) {
            if (bytes.size() + n > limit) throw new java.io.IOException();
            bytes.write(buffer, 0, n);
        }
        if (bytes.size() == 0) throw new java.io.IOException();
        return bytes.toByteArray();
    }

    private static String clipboard(Context shell, String mode) throws Exception {
        ClipboardManager manager = shell.getSystemService(ClipboardManager.class);
        boolean image = mode.endsWith("-image");
        int limit = image ? 8388608 : 240000;
        if (mode.startsWith("get-")) {
            ClipData clip = manager.getPrimaryClip();
            if (clip == null || clip.getItemCount() == 0) return null;
            ClipData.Item item = clip.getItemAt(0);
            byte[] data;
            if (image) {
                Uri uri = item.getUri();
                if (uri == null || !"content".equals(uri.getScheme())
                        || !clip.getDescription().hasMimeType("image/*")) return null;
                return clipboardImage(shell, manager, uri, null, limit);
            } else {
                if (item.getText() == null) return null;
                data = item.getText().toString().getBytes("UTF-8");
                if (data.length == 0 || data.length > limit) return null;
            }
            return Base64.encodeToString(data, Base64.NO_WRAP);
        }
        byte[] data = clipBytes(System.in, limit);
        if (!image) {
            String text = new String(data, "UTF-8");
            manager.setPrimaryClip(ClipData.newPlainText("LinkDesk", text));
            ClipData result = manager.getPrimaryClip();
            return result != null && text.contentEquals(result.getItemAt(0).getText()) ? "OK" : null;
        }
        if (!validClipboardImage(data, true)) return null;
        return clipboardImage(shell, manager, android.provider.MediaStore.Images.Media.EXTERNAL_CONTENT_URI,
                data, limit);
    }

    private static boolean validClipboardImage(byte[] data, boolean png) {
        BitmapFactory.Options options = new BitmapFactory.Options();
        options.inJustDecodeBounds = true;
        BitmapFactory.decodeByteArray(data, 0, data.length, options);
        return options.outWidth > 0 && options.outHeight > 0
            && (long)options.outWidth * options.outHeight <= 32000000
            && (!png || "image/png".equals(options.outMimeType));
    }

    private static String clipboardImage(Context shell, ClipboardManager manager, Uri uri,
            byte[] data, int limit) throws Exception {
        // As with Android's content command, app_process has no registered application thread.
        Class<?> amType = Class.forName("android.app.IActivityManager");
        Object am = android.app.ActivityManager.class.getMethod("getService").invoke(null);
        Binder token = new Binder();
        int user = android.os.Process.myUid() / 100000;
        String authority = uri.getAuthority();
        Object holder = amType.getMethod("getContentProviderExternal", String.class, int.class,
            IBinder.class, String.class).invoke(am, authority, user, token, "*linkdesk*");
        if (holder == null) return null;
        try {
            Object provider = holder.getClass().getField("provider").get(holder);
            if (provider == null) return null;
            Class<?> type = Class.forName("android.content.IContentProvider");
            Class<?> sourceType = Class.forName("android.content.AttributionSource");
            Object source = Context.class.getMethod("getAttributionSource").invoke(shell);
            java.lang.reflect.Method open = type.getMethod("openFile", sourceType, Uri.class,
                String.class, Class.forName("android.os.ICancellationSignal"));
            if (data == null) {
                try (java.io.InputStream stream = new ParcelFileDescriptor.AutoCloseInputStream(
                        (ParcelFileDescriptor)open.invoke(provider, source, uri, "r", null))) {
                    byte[] bytes = clipBytes(stream, limit);
                    return validClipboardImage(bytes, false) ? Base64.encodeToString(bytes, Base64.NO_WRAP) : null;
                }
            }
            ContentValues values = new ContentValues();
            values.put("_display_name", "LinkDesk-" + java.util.UUID.randomUUID() + ".png");
            values.put("mime_type", "image/png");
            Uri image = (Uri)type.getMethod("insert", sourceType, Uri.class, ContentValues.class, Bundle.class)
                .invoke(provider, source, uri, values, null);
            if (image == null) return null;
            boolean sent = false;
            try {
                try (java.io.OutputStream output = new ParcelFileDescriptor.AutoCloseOutputStream(
                        (ParcelFileDescriptor)open.invoke(provider, source, image, "w", null))) {
                    output.write(data);
                }
                manager.setPrimaryClip(new ClipData(new ClipDescription("LinkDesk", new String[]{"image/png"}),
                    new ClipData.Item(image)));
                sent = true;
                ClipData result = manager.getPrimaryClip();
                return result != null && image.equals(result.getItemAt(0).getUri()) ? "OK" : null;
            } finally {
                if (!sent) type.getMethod("delete", sourceType, Uri.class, Bundle.class)
                    .invoke(provider, source, image, null);
            }
        } finally {
            amType.getMethod("removeContentProviderExternalAsUser", String.class, IBinder.class, int.class)
                .invoke(am, authority, token, user);
        }
    }

    private static void companionInfo(PackageManager pm) throws Exception {
        String name = "com.picoforge.linkdesk.companion";
        android.content.pm.PackageInfo info;
        try {
            info = pm.getPackageInfo(name, PackageManager.GET_SIGNING_CERTIFICATES | PackageManager.GET_ACTIVITIES);
        } catch (PackageManager.NameNotFoundException error) {
            System.out.println("LINKDESK_COMPANION missing");
            return;
        }
        android.content.pm.Signature[] signers = info.signingInfo == null ? null : info.signingInfo.getApkContentsSigners();
        if (signers == null || signers.length != 1) return;
        byte[] digest = java.security.MessageDigest.getInstance("SHA-256").digest(signers[0].toByteArray());
        boolean spatial = false;
        boolean main = false;
        if (info.applicationInfo != null && info.applicationInfo.enabled && info.activities != null) {
            for (android.content.pm.ActivityInfo activity : info.activities) {
                if (!activity.enabled || !activity.exported
                        || pm.getComponentEnabledSetting(new android.content.ComponentName(name, activity.name))
                                >= PackageManager.COMPONENT_ENABLED_STATE_DISABLED) continue;
                spatial |= (name + ".SpatialActivity").equals(activity.name);
                main |= (name + ".MainActivity").equals(activity.name);
            }
        }
        String pin = Base64.encodeToString(digest, Base64.NO_WRAP);
        System.out.println("LINKDESK_COMPANION " + new JSONObject().put("version", info.getLongVersionCode())
            .put("certificate", pin).put("spatial", spatial).put("main", main));
    }

    public static void main(String[] args) throws Exception {
        if (args.length == 1 && args[0].equals("--inventory")) {
            inventory(new File("/sdcard").getCanonicalFile(), "", 0,
                android.os.SystemClock.elapsedRealtime() + 15000);
            System.out.println(partial ? "PARTIAL" : "DONE");
            return;
        }
        Looper.prepareMainLooper();
        Class<?> thread = Class.forName("android.app.ActivityThread");
        Object instance = thread.getMethod("systemMain").invoke(null);
        if (args.length == 2 && args[0].equals("--thumbs")) {
            mediaBatch(args[1]);
            return;
        }
        Context context = (Context)thread.getMethod("getSystemContext").invoke(instance);
        if (args.length == 1 && args[0].equals("--companion")) {
            companionInfo(context.getPackageManager());
            return;
        }
        if (args.length == 2 && args[0].equals("--clip")) {
            try {
                // A context derived from the system context keeps its "android" AppOps identity.
                ApplicationInfo shell = context.getPackageManager().getApplicationInfo("com.android.shell", 0);
                if (shell.uid != android.os.Process.myUid()) return;
                Class<?> compatibility = Class.forName("android.content.res.CompatibilityInfo");
                Object loaded = thread.getMethod("getPackageInfoNoCheck", ApplicationInfo.class, compatibility)
                    .invoke(instance, shell, compatibility.getField("DEFAULT_COMPATIBILITY_INFO").get(null));
                java.lang.reflect.Method createAppContext = context.getClass().getDeclaredMethod(
                    "createAppContext", thread, Class.forName("android.app.LoadedApk"));
                createAppContext.setAccessible(true);
                String reply = clipboard((Context)createAppContext.invoke(null, instance, loaded), args[1]);
                if (reply != null) System.out.println("LINKDESK_CLIP " + reply);
            } catch (Exception ignored) { /* Never print clipboard contents or URIs. */ }
            return;
        }
        Configuration config = new Configuration(context.getResources().getConfiguration());
        config.setLocale(Locale.SIMPLIFIED_CHINESE);
        PackageManager pm = context.createConfigurationContext(config).getPackageManager();
        if (args.length == 5 && args[0].equals("--evict")) {
            ApplicationInfo app = pm.getApplicationInfo(args[1], 0);
            if (app.uid < 10000 || app.uid >= 20000 || !app.enabled || app.uid != Integer.parseInt(args[2])
                    || (app.flags & (ApplicationInfo.FLAG_SYSTEM | ApplicationInfo.FLAG_UPDATED_SYSTEM_APP)) != 0
                    || pm.getPackagesForUid(app.uid).length != 1
                    || pm.getPackageInfo(app.packageName, 0).lastUpdateTime != Long.parseLong(args[3])) return;
            System.out.println(externalCache(app, args[4]).toString());
            return;
        }
        if (args.length == 1 && (args[0].equals("--caches") || args[0].equals("--external"))) {
            boolean external = args[0].equals("--external");
            Context shell = context.createPackageContext("com.android.shell", 0);
            android.app.usage.StorageStatsManager stats =
                shell.getSystemService(android.app.usage.StorageStatsManager.class);
            int errors = 0;
            for (ApplicationInfo app : pm.getInstalledApplications(0)) {
                if ((app.flags & (ApplicationInfo.FLAG_SYSTEM | ApplicationInfo.FLAG_UPDATED_SYSTEM_APP)) != 0
                        || app.uid < 10000 || app.uid >= 20000 || !app.enabled) continue;
                try {
                    String[] owners = pm.getPackagesForUid(app.uid);
                    if (owners == null || owners.length != 1 || !owners[0].equals(app.packageName)) continue;
                    JSONObject item = external ? externalCache(app, null) : new JSONObject();
                    if (!external) item.put("size", stats.queryStatsForPackage(app.storageUuid,
                        app.packageName, android.os.Process.myUserHandle()).getCacheBytes());
                    item.put("package", app.packageName);
                    item.put("uid", app.uid);
                    item.put("installed", pm.getPackageInfo(app.packageName, 0).lastUpdateTime);
                    item.put("name", app.loadLabel(pm).toString());
                    System.out.println(item.toString());
                } catch (Exception ignored) { errors++; }
            }
            System.out.println("CACHES " + errors);
            return;
        }
        for (String id : args) {
            try {
                ApplicationInfo app = pm.getApplicationInfo(id, 0);
                JSONObject item = new JSONObject();
                item.put("package", id);
                item.put("size", size(app));
                try {
                    Context shell = context.createPackageContext("com.android.shell", 0);
                    android.app.usage.StorageStats usage = shell.getSystemService(
                        android.app.usage.StorageStatsManager.class).queryStatsForPackage(
                            app.storageUuid, id, android.os.Process.myUserHandle());
                    item.put("usageSize", usage.getAppBytes() + usage.getDataBytes());
                    item.put("cacheSize", usage.getCacheBytes());
                    String[] owners = pm.getPackagesForUid(app.uid);
                    if (app.enabled && owners != null && owners.length == 1 && id.equals(owners[0])
                            && (app.flags & (ApplicationInfo.FLAG_SYSTEM | ApplicationInfo.FLAG_UPDATED_SYSTEM_APP)) == 0)
                        item.put("cacheUid", app.uid);
                } catch (Exception ignored) { /* Keep APK + OBB estimate. */ }
                String name = id;
                try {
                    Resources res = pm.getResourcesForApplication(app);
                    Configuration locale = new Configuration(res.getConfiguration());
                    locale.setLocale(Locale.SIMPLIFIED_CHINESE);
                    res.updateConfiguration(locale, res.getDisplayMetrics());
                    name = app.labelRes != 0 ? res.getText(app.labelRes).toString() : app.loadLabel(pm).toString();
                } catch (Exception ignored) { name = app.loadLabel(pm).toString(); }
                item.put("name", name);
                try { item.put("icon", icon(app.loadIcon(pm))); } catch (Exception ignored) {}
                System.out.println(item.toString());
            } catch (Exception ignored) { /* Package removed or unavailable during enumeration. */ }
        }
    }
}
