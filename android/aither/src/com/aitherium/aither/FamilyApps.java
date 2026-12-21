package com.aitherium.aither;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.content.Context;
import android.content.Intent;
import android.content.pm.PackageInfo;
import android.content.pm.PackageInstaller;
import android.content.pm.PackageManager;
import android.content.pm.Signature;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.security.MessageDigest;
import java.util.Arrays;
import java.util.Collections;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;

/**
 * First-party Aitherium family app installer for enrolled Android devices.
 *
 * Driven by the closed MDM verb {@code install-app} with {@code {"app": "<key>"}}.
 * No URL, path or package name ever travels from the server: the phone maps the key
 * through {@link #CATALOG}, fetches only that app's release from Aitherium/awdk,
 * verifies SHA-256 against SHA256SUMS, checks the archive's package name AND verifies
 * that it is signed by exactly one certificate matching {@link Updater#RELEASE_CERT}.
 *
 * Android OS boundaries:
 * - Play Store builds ({@link Flavor#STORE}) drop REQUEST_INSTALL_PACKAGES and refuse here.
 * - Supervised child phones ({@link Config#childDevice()}) are refused here.
 * - First install of a new package shows one Android confirmation notification; Aither
 *   requests update ownership so subsequent updates can install without user action.
 */
final class FamilyApps {
    static final String RELEASES = "https://api.github.com/repos/Aitherium/awdk/releases?per_page=40";
    static final List<String> ALLOWED = Collections.unmodifiableList(
            Arrays.asList("openaw", "aionyn", "wesyn", "eusyra"));

    static final class AppSpec {
        final String key;
        final String label;
        final String packageName;
        final String tagPrefix;
        final String apkPrefix;

        AppSpec(String key, String label, String packageName, String tagPrefix, String apkPrefix) {
            this.key = key;
            this.label = label;
            this.packageName = packageName;
            this.tagPrefix = tagPrefix;
            this.apkPrefix = apkPrefix;
        }

        String apkName(String version) {
            return apkPrefix + "-" + version + ".apk";
        }
    }

    static final Map<String, AppSpec> CATALOG;
    static {
        Map<String, AppSpec> m = new LinkedHashMap<>();
        m.put("openaw", new AppSpec("openaw", "openAW", "org.openaw.app", "openaw-android-v", "openaw"));
        m.put("aionyn", new AppSpec("aionyn", "Aionyn", "com.aitherium.aionyn", "aionyn-android-v", "aionyn"));
        m.put("wesyn", new AppSpec("wesyn", "Wesyn", "org.wesyn.app", "wesyn-android-v", "wesyn"));
        m.put("eusyra", new AppSpec("eusyra", "Eusyra Studio", "com.eusyra.studio", "eusyra-android-v", "eusyra"));
        CATALOG = Collections.unmodifiableMap(m);
    }

    static AppSpec spec(String key) {
        return key == null ? null : CATALOG.get(key);
    }

    /** Pure-Java policy check (testable on a desktop JVM without Android framework). */
    static String policyBlock(String appKey, boolean storeBuild, boolean childDevice, boolean releaseSigned) {
        if (storeBuild) return "store build cannot install companion apps";
        if (childDevice) return "companion app installs are blocked on child devices";
        if (!releaseSigned) return "this Aither build is not release-signed";
        if (spec(appKey) == null) return "unknown family app: " + appKey;
        return "";
    }

    /** Parse a SHA256SUMS file for {@code apkName}; returns 64-char lowercase hex or "". */
    static String parseSha256Sums(String body, String apkName) {
        if (body == null || apkName == null || apkName.isEmpty()) return "";
        for (String line : body.split("\n")) {
            String[] f = line.trim().split("\\s+\\*?");
            if (f.length == 2 && f[1].equals(apkName) && f[0].matches("(?i)[0-9a-f]{64}")) {
                return f[0].toLowerCase(Locale.ROOT);
            }
        }
        return "";
    }

    static final class Outcome {
        boolean ok;
        String state = "";
        String version = "";
        String packageName = "";
    }

    private final Context ctx;

    FamilyApps(Context c) {
        ctx = c.getApplicationContext();
    }

    Outcome install(String appKey) {
        Outcome out = new Outcome();
        AppSpec spec = spec(appKey);
        if (spec != null) out.packageName = spec.packageName;
        boolean releaseSigned = Updater.RELEASE_CERT.equals(new Updater(ctx).ownCert());
        String block = policyBlock(appKey, !Flavor.allowsSelfUpdate(), new Config(ctx).childDevice(), releaseSigned);
        if (!block.isEmpty()) {
            out.state = block;
            return out;
        }
        try {
            String body = httpGet(RELEASES);
            JSONArray rels = new JSONArray(body);
            String best = "";
            JSONObject bestRel = null;
            for (int i = 0; i < rels.length(); i++) {
                JSONObject rel = rels.getJSONObject(i);
                String tag = rel.optString("tag_name", "");
                if (!tag.startsWith(spec.tagPrefix) || rel.optBoolean("draft") || rel.optBoolean("prerelease")) {
                    continue;
                }
                String v = tag.substring(spec.tagPrefix.length());
                if (Updater.newer(v, best.isEmpty() ? "0" : best)) {
                    best = v;
                    bestRel = rel;
                }
            }
            if (bestRel == null) {
                out.state = "no published release found for " + spec.label + " (" + spec.tagPrefix + "*)";
                return out;
            }
            out.version = best;
            String apkName = spec.apkName(best);
            String apkUrl = assetUrl(bestRel, apkName);
            String sumsUrl = assetUrl(bestRel, "SHA256SUMS");
            if (apkUrl.isEmpty() || sumsUrl.isEmpty()) {
                out.state = best + " release is missing " + (apkUrl.isEmpty() ? apkName : "SHA256SUMS");
                return out;
            }
            String want = parseSha256Sums(httpGet(sumsUrl), apkName);
            if (want.length() != 64) {
                out.state = "SHA256SUMS does not list " + apkName;
                return out;
            }
            File dir = new File(ctx.getFilesDir(), "family-apps");
            dir.mkdirs();
            File apk = new File(dir, apkName);
            if (!apk.exists() || !want.equals(sha256(apk))) {
                download(apkUrl, apk);
            }
            String why = verifyArchive(apk, want, spec);
            if (!why.isEmpty()) {
                apk.delete();
                out.state = "refused " + spec.label + " " + best + ": " + why;
                return out;
            }
            boolean alreadyInstalled = installedVersionCode(spec.packageName) >= 0;
            commitSession(apk, spec, best, alreadyInstalled);
            out.ok = true;
            out.state = spec.label + " " + best + (alreadyInstalled
                    ? " verified; update committed"
                    : " verified; install ready (tap notification to confirm)");
            return out;
        } catch (Exception e) {
            out.state = "install-app failed: " + e.getClass().getSimpleName();
            return out;
        }
    }

    private long installedVersionCode(String pkg) {
        try {
            PackageInfo pi = ctx.getPackageManager().getPackageInfo(pkg, 0);
            return pi.getLongVersionCode();
        } catch (PackageManager.NameNotFoundException e) {
            return -1L;
        }
    }

    private String verifyArchive(File apk, String wantSha, AppSpec spec) {
        try {
            if (!wantSha.equals(sha256(apk))) return "SHA-256 does not match SHA256SUMS";
            PackageManager pm = ctx.getPackageManager();
            PackageInfo pi = pm.getPackageArchiveInfo(apk.getPath(), PackageManager.GET_SIGNING_CERTIFICATES);
            if (pi == null || pi.signingInfo == null) return "not a readable APK";
            if (!spec.packageName.equals(pi.packageName)) return "unexpected package " + pi.packageName;
            long current = installedVersionCode(spec.packageName);
            if (current >= 0 && pi.getLongVersionCode() <= current) {
                return "already installed at versionCode " + current;
            }
            Signature[] s = pi.signingInfo.hasMultipleSigners()
                    ? pi.signingInfo.getApkContentsSigners() : pi.signingInfo.getSigningCertificateHistory();
            if (s == null || s.length != 1) return "not signed by exactly one certificate";
            if (!Updater.RELEASE_CERT.equals(certSha(s[0]))) return "not signed with the Aither release certificate";
            return "";
        } catch (Exception e) {
            return "could not be checked (" + e.getClass().getSimpleName() + ")";
        }
    }

    private void commitSession(File apk, AppSpec spec, String version, boolean quiet) throws Exception {
        PackageInstaller pi = ctx.getPackageManager().getPackageInstaller();
        PackageInstaller.SessionParams sp = new PackageInstaller.SessionParams(
                PackageInstaller.SessionParams.MODE_FULL_INSTALL);
        sp.setAppPackageName(spec.packageName);
        if (quiet && android.os.Build.VERSION.SDK_INT >= 31) {
            sp.setRequireUserAction(PackageInstaller.SessionParams.USER_ACTION_NOT_REQUIRED);
        }
        boolean own = android.os.Build.VERSION.SDK_INT >= 34 && ctx.checkSelfPermission(
                "android.permission.ENFORCE_UPDATE_OWNERSHIP") == PackageManager.PERMISSION_GRANTED;
        if (own) sp.setRequestUpdateOwnership(true);
        int id;
        try {
            id = pi.createSession(sp);
        } catch (SecurityException e) {
            if (!own) throw e;
            sp.setRequestUpdateOwnership(false);
            id = pi.createSession(sp);
        }
        try (PackageInstaller.Session s = pi.openSession(id);
             InputStream in = new FileInputStream(apk);
             OutputStream o = s.openWrite(spec.apkName(version), 0, apk.length())) {
            byte[] buf = new byte[1 << 16];
            int n;
            while ((n = in.read(buf)) > 0) o.write(buf, 0, n);
            s.fsync(o);
        }
        Intent back = new Intent(ctx, FamilyInstallResult.class)
                .putExtra("app", spec.key)
                .putExtra("label", spec.label)
                .putExtra("version", version);
        PendingIntent cb = PendingIntent.getBroadcast(ctx, id, back,
                PendingIntent.FLAG_MUTABLE | PendingIntent.FLAG_UPDATE_CURRENT);
        try (PackageInstaller.Session s = pi.openSession(id)) {
            s.commit(cb.getIntentSender());
        }
    }

    static void notifyConfirm(Context ctx, String appKey, String label, String version, Intent confirm) {
        NotificationManager nm = ctx.getSystemService(NotificationManager.class);
        if (nm == null) return;
        nm.createNotificationChannel(new NotificationChannel("update", "App updates",
                NotificationManager.IMPORTANCE_DEFAULT));
        Intent open = new Intent(ctx, UpdateActivity.class);
        if (confirm != null) open.putExtra(UpdateActivity.CONFIRM, confirm);
        int reqCode = 40 + Math.abs((appKey == null ? "" : appKey).hashCode() % 100);
        PendingIntent pi = PendingIntent.getActivity(ctx, reqCode, open,
                PendingIntent.FLAG_IMMUTABLE | PendingIntent.FLAG_UPDATE_CURRENT);
        Notification n = new Notification.Builder(ctx, "update")
                .setSmallIcon(android.R.drawable.stat_sys_download_done)
                .setContentTitle(label + " " + version + " is ready")
                .setContentText("Tap once to install. Future updates install quietly.")
                .setContentIntent(pi)
                .setAutoCancel(true)
                .build();
        nm.notify(reqCode, n);
    }

    private static String assetUrl(JSONObject rel, String name) {
        JSONArray a = rel.optJSONArray("assets");
        if (a == null) return "";
        for (int i = 0; i < a.length(); i++) {
            JSONObject o = a.optJSONObject(i);
            if (o != null && name.equals(o.optString("name"))) {
                String u = o.optString("browser_download_url", "");
                if (u.startsWith("https://")) return u;
            }
        }
        return "";
    }

    private static String httpGet(String url) throws Exception {
        HttpURLConnection c = (HttpURLConnection) new URL(url).openConnection();
        c.setConnectTimeout(15000);
        c.setReadTimeout(20000);
        c.setRequestProperty("Accept", "application/vnd.github+json");
        c.setRequestProperty("User-Agent", "AitherAndroid/" + Config.VERSION);
        int code = c.getResponseCode();
        if (code != 200) throw new java.io.IOException("HTTP " + code);
        try (InputStream in = c.getInputStream()) {
            ByteArrayOutputStream out = new ByteArrayOutputStream();
            byte[] b = new byte[8192];
            int n;
            while ((n = in.read(b)) > 0) out.write(b, 0, n);
            return out.toString("UTF-8");
        } finally {
            c.disconnect();
        }
    }

    private static void download(String url, File dest) throws Exception {
        File tmp = new File(dest.getPath() + ".part");
        HttpURLConnection c = (HttpURLConnection) new URL(url).openConnection();
        c.setConnectTimeout(15000);
        c.setReadTimeout(60000);
        c.setInstanceFollowRedirects(true);
        c.setRequestProperty("User-Agent", "AitherAndroid/" + Config.VERSION);
        int code = c.getResponseCode();
        if (code != 200) throw new java.io.IOException("HTTP " + code);
        try (InputStream in = c.getInputStream(); OutputStream out = new FileOutputStream(tmp)) {
            byte[] b = new byte[1 << 16];
            int n;
            while ((n = in.read(b)) > 0) out.write(b, 0, n);
        } finally {
            c.disconnect();
        }
        if (!tmp.renameTo(dest)) {
            tmp.delete();
            throw new java.io.IOException("rename failed");
        }
    }

    private static String sha256(File f) throws Exception {
        MessageDigest md = MessageDigest.getInstance("SHA-256");
        try (InputStream in = new FileInputStream(f)) {
            byte[] b = new byte[1 << 16];
            int n;
            while ((n = in.read(b)) > 0) md.update(b, 0, n);
        }
        return hex(md.digest());
    }

    private static String certSha(Signature sig) throws Exception {
        MessageDigest md = MessageDigest.getInstance("SHA-256");
        return hex(md.digest(sig.toByteArray()));
    }

    private static String hex(byte[] b) {
        StringBuilder sb = new StringBuilder(b.length * 2);
        for (byte x : b) sb.append(String.format("%02x", x & 0xff));
        return sb.toString();
    }
}
