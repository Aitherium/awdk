package com.aitherium.aither;

import android.app.ActivityManager;
import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.ComponentCallbacks2;
import android.content.Intent;
import android.content.pm.ServiceInfo;
import android.os.Build;
import android.os.IBinder;
import android.os.PowerManager;

import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.FileDescriptor;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.io.PrintWriter;
import java.net.HttpURLConnection;
import java.net.InetSocketAddress;
import java.net.Socket;
import java.net.URI;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.security.SecureRandom;
import java.util.Locale;

/**
 * The owner's local AI model on this phone, behind LocalProxy on 127.0.0.1:8486.
 *
 * Engine selection is 100% honest:
 * - On {@code --with-awzeal} builds ({@link Flavor#HAS_AWZEAL_ENGINE} with
 *   {@code libawzeal_bonsai.so} + {@code libawzealrunner.so} bundled), picks the best model
 *   for this phone's RAM via {@link ModelCatalog#recommendedForRamMb(long, boolean)} (e.g.
 *   {@code AitherBits-4B-v3-Omni} on 6+ GiB phones, {@code AitherCore-3B-PTQ2} on 4-6 GiB
 *   phones) and runs it natively with 1.58-bit Hadamard TurboQuant KV cache ({@code tq2}).
 * - On {@code llama.cpp}-only builds, {@code bonsai-1.7b} stays the safe fallback via
 *   {@code libllamaserver.so}.
 *
 * Model downloads try the paired LAN sovereign mesh host first
 * ({@code http://<mesh-host>:8350/family/models/<file>}) with exact byte-size & SHA-256
 * verification, and automatically fall back to HuggingFace / weights.aitherium.com if the
 * LAN host is unreachable or does not carry the file.
 */
public class LlmService extends Service implements LocalProxy.Backend {
    static final String MODEL_ID = "bonsai-1.7b";
    static final String MODEL_FILE = "Bonsai-1.7B-Q1_0.gguf";
    static final String MODEL_URL = "https://weights.aitherium.com/" + MODEL_FILE;
    static final String MODEL_SHA256 = "3d7c6c90dd98717a203adb22d5eacd2581850e40aa5327e144b97766cae5f7e3";
    static final long MODEL_BYTES = 248302272L;
    static final String AWZEAL_BONSAI_LIB = "libawzeal_bonsai.so";
    static final String AWZEAL_VULKAN_LIB = "libawzeal_vulkan.so";
    // measured on a Pixel 10 Pro Fold: RSS 720 MB (245 MB of it the mmapped model), 1.4 s load,
    // 37-41 tok/s; the rest is the repacked weights, KV cache and buffers, plus room for the phone
    static final long HEADROOM = 700L << 20;
    static final int INNER_PORT = 18486;
    static final long IDLE_MS = 10 * 60 * 1000;
    private static final int MAX_REDIRECTS = 5;

    static volatile String reason = "off";
    static volatile long loadMs, startedAt;

    /** True when this APK ships the awzeal-core ARM64 PTQ2_A32/PTQ1_0 native library. */
    static boolean hasAwzealEngine(android.content.Context ctx) {
        if (ctx == null) return false;
        String dir = ctx.getApplicationInfo() != null ? ctx.getApplicationInfo().nativeLibraryDir : null;
        return dir != null && new File(dir, AWZEAL_BONSAI_LIB).isFile();
    }

    /** True when this APK also ships the zero-SDK Vulkan compute backend for awzeal-core. */
    static boolean hasAwzealVulkan(android.content.Context ctx) {
        if (ctx == null) return false;
        String dir = ctx.getApplicationInfo() != null ? ctx.getApplicationInfo().nativeLibraryDir : null;
        return dir != null && new File(dir, AWZEAL_VULKAN_LIB).isFile();
    }

    /** Honest on-device runtime summary (never claims AitherBits-4B-v3-Omni runs locally without awzeal). */
    static String engineSummary(android.content.Context ctx) {
        if (hasAwzealEngine(ctx)) {
            return "Engine: awzeal ARM64 (" + (hasAwzealVulkan(ctx) ? "Vulkan + CPU" : "CPU")
                    + ") · AitherBits-4B v3 Omni ready";
        }
        return "Engine: llama-server (Bonsai 1.7B) · AitherBits-4B v3 Omni runs on live mesh nodes";
    }

    private Config cfg;
    private LocalProxy proxy;
    private Process proc;
    private String key;
    private volatile String activeModelId = MODEL_ID;
    private volatile String activeModelLabel = "Bonsai 1.7B";
    private volatile long lastUse;
    private final Object lock = new Object();
    private Thread idleWatch;
    private FamilyShare share;

    @Override
    public void onCreate() {
        super.onCreate();
        cfg = new Config(this);
        NotificationManager nm = getSystemService(NotificationManager.class);
        nm.createNotificationChannel(new NotificationChannel(
                "local-ai", "AI on this phone", NotificationManager.IMPORTANCE_MIN));
        Notification n = note("Ready on this phone");
        if (Build.VERSION.SDK_INT >= 34) startForeground(2, n, ServiceInfo.FOREGROUND_SERVICE_TYPE_SPECIAL_USE);
        else startForeground(2, n);
        proxy = new LocalProxy(cfg, this);
        try {
            proxy.start();
            reason = "ready (loads on first use)";
        } catch (Exception e) {
            reason = "port " + LocalProxy.PORT + " is taken";
            stopSelf();
            return;
        }
        PowerManager pm = getSystemService(PowerManager.class);
        pm.addThermalStatusListener(status -> {
            if (status >= PowerManager.THERMAL_STATUS_SEVERE) unload("unloaded: the phone is hot");
        });
        idleWatch = new Thread(() -> {
            while (true) {
                try { Thread.sleep(30000); } catch (InterruptedException e) { return; }
                if (proc != null && System.currentTimeMillis() - lastUse > IDLE_MS) unload("unloaded: idle");
            }
        }, "aither-llm-idle");
        idleWatch.setDaemon(true);
        idleWatch.start();
        share = new FamilyShare(this, this);
        if (cfg.shareFamily()) share.start();
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        if ((intent != null && "stop".equals(intent.getAction())) || !cfg.llmEnabled()) {
            stopSelf();
        } else if (share != null) {
            if (cfg.shareFamily()) share.start();
            else share.stop();
        }
        return START_STICKY;
    }

    @Override
    public void onDestroy() {
        if (share != null) share.stop();
        unload("off");
        if (proxy != null) proxy.stop();
        if (idleWatch != null) idleWatch.interrupt();
        super.onDestroy();
    }

    @Override
    public void onTrimMemory(int level) {
        super.onTrimMemory(level);
        if (level >= ComponentCallbacks2.TRIM_MEMORY_RUNNING_CRITICAL) unload("unloaded: the phone is low on memory");
    }

    /** {@code adb shell dumpsys activity service com.aitherium.aither/.LlmService}. */
    @Override
    protected void dump(FileDescriptor fd, PrintWriter out, String[] args) {
        out.println("model: " + activeModelId + " · " + reason);
        out.println("awzeal engine: " + hasAwzealEngine());
        out.println("family sharing: " + FamilyShare.state + " ("
                + (System.currentTimeMillis() - FamilyShare.stateAt) / 1000 + " s ago), "
                + FamilyShare.answered + " answered");
        out.println("share switch: " + cfg.shareFamily() + " ac_only=" + cfg.shareAcOnly()
                + " idle_only=" + cfg.shareIdleOnly() + " profile=" + cfg.profileKind());
        out.println("household check-in: " + HeartbeatJob.last);
    }

    @Override
    public IBinder onBind(Intent i) {
        return null;
    }

    // ------------------------------------------------------------ LocalProxy.Backend

    @Override public int port() { return INNER_PORT; }
    @Override public String key() { return key; }
    @Override public String modelId() { return activeModelId; }
    @Override public boolean loaded() { return proc != null; }
    @Override public void touched() { lastUse = System.currentTimeMillis(); }

    @Override
    public String ensure() {
        return load(cfg.localAiBlocked());
    }

    @Override
    public String ensurePool() {
        return load(cfg.poolBlocked());
    }

    private boolean hasAwzealEngine() {
        if (!Flavor.HAS_AWZEAL_ENGINE) return false;
        File dir = new File(getApplicationInfo().nativeLibraryDir);
        return new File(dir, "libawzeal_bonsai.so").exists()
                && new File(dir, "libawzealrunner.so").exists();
    }

    private String pairedLanMeshHost() {
        String sov = cfg.sovereignMeshUrl();
        if (!sov.isEmpty()) return sov;
        try {
            MeshClient mc = new MeshClient(this);
            if (mc.directPaired()) {
                URI u = new URI(mc.primaryHub());
                if (u.getHost() != null && ModelCatalog.isPrivateLanHost(u.getHost())) {
                    return "http://" + u.getHost() + ":" + ModelCatalog.FAMILY_MODEL_PORT;
                }
            }
        } catch (Exception ignored) {
            // no paired LAN mesh host
        }
        return "";
    }

    private ModelCatalog.Entry selectModel(long totalRamMb, boolean hasAwzeal) {
        String preferred = cfg.localModelId();
        if (!preferred.isEmpty() && ModelCatalog.offerable(preferred, hasAwzeal)) {
            ModelCatalog.Entry e = ModelCatalog.byId(preferred);
            if (e != null) return e;
        }
        String rec = ModelCatalog.recommendedForRamMb(totalRamMb, hasAwzeal);
        ModelCatalog.Entry e = ModelCatalog.byId(rec);
        if (e != null && ModelCatalog.offerable(e.id, hasAwzeal)) return e;
        return ModelCatalog.byId(MODEL_ID);
    }

    private String load(String blocked) {
        synchronized (lock) {
            if (proc != null && proc.isAlive()) return "";
            proc = null;
            if (!blocked.isEmpty()) return reason = blocked;
            PowerManager pm = getSystemService(PowerManager.class);
            if (pm.getCurrentThermalStatus() >= PowerManager.THERMAL_STATUS_SEVERE) {
                return reason = "the phone is hot; try again in a few minutes";
            }
            ActivityManager.MemoryInfo mi = new ActivityManager.MemoryInfo();
            getSystemService(ActivityManager.class).getMemoryInfo(mi);
            long totalRamMb = mi.totalMem >> 20;
            boolean hasAwzeal = hasAwzealEngine();
            ModelCatalog.Entry entry = selectModel(totalRamMb, hasAwzeal);
            if (entry == null) return reason = "no runnable local model";

            File nativeDir = new File(getApplicationInfo().nativeLibraryDir);
            File bin = entry.requiresAwzeal
                    ? new File(nativeDir, "libawzealrunner.so")
                    : new File(nativeDir, "libllamaserver.so");
            if (!bin.exists()) return reason = "this build has no local model engine";

            File model = new File(getFilesDir(), "models/" + entry.file);
            if (!model.exists() || model.length() != entry.bytes) {
                reason = "downloading " + entry.label + " (" + (entry.bytes >> 20) + " MB)";
                String err = download(entry, model, pairedLanMeshHost(), cfg.sovereignDeviceToken());
                if (!err.isEmpty()) return reason = err;
            }
            getSystemService(ActivityManager.class).getMemoryInfo(mi);
            if (mi.availMem < entry.bytes + HEADROOM || mi.lowMemory) {
                return reason = "not enough free memory (" + (mi.availMem >> 20) + " MB free)";
            }
            byte[] k = new byte[24];
            new SecureRandom().nextBytes(k);
            key = android.util.Base64.encodeToString(k, android.util.Base64.NO_WRAP | android.util.Base64.URL_SAFE);
            long t0 = System.currentTimeMillis();
            try {
                ProcessBuilder pb;
                if (entry.requiresAwzeal) {
                    File lib = new File(nativeDir, "libawzeal_bonsai.so");
                    pb = new ProcessBuilder(bin.getAbsolutePath(),
                            "--lib", lib.getAbsolutePath(),
                            "--model", model.getAbsolutePath(),
                            "--host", "127.0.0.1",
                            "--port", String.valueOf(INNER_PORT),
                            "--api-key", key,
                            "--alias", entry.id,
                            "--ctx", "2048",
                            "--threads", "4",
                            "--kv-quant", "tq2");
                } else {
                    pb = new ProcessBuilder(bin.getAbsolutePath(),
                            "-m", model.getAbsolutePath(), "--host", "127.0.0.1", "--port", String.valueOf(INNER_PORT),
                            "--api-key", key, "--alias", entry.id, "-c", "2048", "-np", "1", "-t", "4",
                            "-ub", "128", "--cache-ram", "0", "--no-webui",
                            "--jinja"); // the model's own chat template: tool calls for the on-device agent
                }
                pb.redirectErrorStream(true);
                pb.redirectOutput(new File(getFilesDir(), "llm.log"));
                proc = pb.start();
            } catch (Exception e) {
                proc = null;
                return reason = "the model engine did not start";
            }
            for (int i = 0; i < 600; i++) { // up to 60 s
                if (!proc.isAlive()) { proc = null; return reason = "the model engine exited (see llm.log)"; }
                if (healthy()) {
                    loadMs = System.currentTimeMillis() - t0;
                    startedAt = System.currentTimeMillis();
                    lastUse = startedAt;
                    activeModelId = entry.id;
                    activeModelLabel = entry.label;
                    reason = "loaded " + entry.label + " in " + loadMs + " ms";
                    update();
                    return "";
                }
                try { Thread.sleep(100); } catch (InterruptedException e) { break; }
            }
            unload("the model did not come up");
            return reason;
        }
    }

    private boolean healthy() {
        try {
            HttpURLConnection c = (HttpURLConnection) new URL("http://127.0.0.1:" + INNER_PORT + "/health").openConnection();
            c.setConnectTimeout(500);
            c.setReadTimeout(1000);
            return c.getResponseCode() == 200;
        } catch (Exception e) {
            return false;
        }
    }

    private void unload(String why) {
        synchronized (lock) {
            if (proc != null) {
                proc.destroy();
                proc = null;
            }
            reason = why;
        }
        update();
    }

    /** Fetch the baseline Bonsai 1.7B model once; verified by exact SHA-256 (WorkerService too). */
    static synchronized String download(File model) {
        return download(ModelCatalog.byId(MODEL_ID), model, "", "");
    }

    /**
     * Fetch a catalogue model: tries the paired LAN sovereign mesh host first
     * ({@code http://<mesh-host>:8350/family/models/<file>}) with exact byte-count & SHA-256
     * verification, and automatically falls back to HuggingFace / weights.aitherium.com.
     */
    static synchronized String download(ModelCatalog.Entry entry, File model,
                                        String meshHost, String bearerToken) {
        if (entry == null || !entry.consistent()) return "invalid model catalog entry";
        if (model.exists() && model.length() == entry.bytes) return "";
        model.getParentFile().mkdirs();
        String[] candidates = ModelCatalog.downloadUrls(entry, meshHost);
        String lastErr = "no download URL for " + entry.id;
        for (String url : candidates) {
            String err = fetchVerified(url, model, entry.bytes, entry.sha256, bearerToken);
            if (err.isEmpty()) return "";
            lastErr = err;
        }
        return lastErr;
    }

    /** Stream one URL to {@code model.part}, verify exact byte size + SHA-256, then rename atomically. */
    private static String fetchVerified(String urlStr, File model, long wantBytes,
                                        String wantSha256, String bearerToken) {
        File part = new File(model.getPath() + ".part");
        part.delete();
        try {
            if (urlStr.startsWith("http://")) {
                String err = downloadLanDirect(urlStr, part, wantBytes, wantSha256, bearerToken);
                if (!err.isEmpty()) {
                    part.delete();
                    return err;
                }
            } else {
                String err = downloadHttps(urlStr, part, wantBytes, wantSha256);
                if (!err.isEmpty()) {
                    part.delete();
                    return err;
                }
            }
            if (!part.renameTo(model)) {
                part.delete();
                return "could not store the model";
            }
            return "";
        } catch (Exception e) {
            part.delete();
            return "model download failed: " + e.getClass().getSimpleName();
        }
    }

    /**
     * Direct private-LAN HTTP/1.1 download from {@code http://<mesh-host>:8350/family/models/<file>}
     * without weakening {@code network_security_config.xml} cleartext rules.
     */
    private static String downloadLanDirect(String urlStr, File part, long wantBytes,
                                            String wantSha256, String bearerToken) throws Exception {
        URI u = new URI(urlStr);
        String host = u.getHost();
        if (!ModelCatalog.isPrivateLanHost(host)) return "refused non-private LAN model host";
        int port = u.getPort() > 0 ? u.getPort() : ModelCatalog.FAMILY_MODEL_PORT;
        String path = u.getRawPath();
        if (path == null || !path.startsWith(ModelCatalog.FAMILY_MODELS_PATH)) return "invalid LAN model path";

        try (Socket sock = new Socket()) {
            sock.connect(new InetSocketAddress(host, port), 5000);
            sock.setSoTimeout(30000);
            StringBuilder req = new StringBuilder();
            req.append("GET ").append(path).append(" HTTP/1.1\r\n");
            req.append("Host: ").append(host).append(':').append(port).append("\r\n");
            req.append("User-Agent: AitherAndroid/").append(Config.VERSION).append("\r\n");
            if (bearerToken != null && !bearerToken.isEmpty()) {
                req.append("Authorization: Bearer ").append(bearerToken).append("\r\n");
                req.append("X-Aither-Device-Token: ").append(bearerToken).append("\r\n");
            }
            req.append("Connection: close\r\n\r\n");
            OutputStream so = sock.getOutputStream();
            so.write(req.toString().getBytes(StandardCharsets.US_ASCII));
            so.flush();

            InputStream in = sock.getInputStream();
            ByteArrayOutputStream hb = new ByteArrayOutputStream();
            int state = 0;
            int b;
            while ((b = in.read()) >= 0) {
                hb.write(b);
                if (hb.size() > 65536) return "LAN model header too large";
                state = (b == '\r' && (state == 0 || state == 2)) ? state + 1
                        : (b == '\n' && (state == 1 || state == 3)) ? state + 1 : 0;
                if (state == 4) break;
            }
            if (state != 4) return "LAN model response truncated";
            String[] lines = hb.toString("ISO-8859-1").split("\r\n");
            String[] status = lines[0].split(" ");
            int code = status.length >= 2 ? Integer.parseInt(status[1]) : 0;
            if (code != 200 && code != 206) return "LAN model pull refused (" + code + ")";
            for (int i = 1; i < lines.length; i++) {
                int idx = lines[i].indexOf(':');
                if (idx <= 0) continue;
                String k = lines[i].substring(0, idx).trim().toLowerCase(Locale.ROOT);
                String v = lines[i].substring(idx + 1).trim();
                if ("x-aither-sha256".equals(k) && !v.equalsIgnoreCase(wantSha256)) {
                    return "LAN model header SHA-256 mismatch";
                }
            }
            return streamAndVerify(in, part, wantBytes, wantSha256);
        }
    }

    /** HTTPS download (HuggingFace / weights.aitherium.com) following up to 5 HTTPS redirects. */
    private static String downloadHttps(String startUrl, File part, long wantBytes,
                                        String wantSha256) throws Exception {
        String current = startUrl;
        for (int hop = 0; hop <= MAX_REDIRECTS; hop++) {
            if (!current.startsWith("https://")) return "refused non-HTTPS model fallback URL";
            HttpURLConnection c = (HttpURLConnection) new URL(current).openConnection();
            c.setInstanceFollowRedirects(false);
            c.setRequestProperty("User-Agent", "Mozilla/5.0 (Linux; Android) Aither/" + Config.VERSION);
            c.setConnectTimeout(20000);
            c.setReadTimeout(60000);
            try {
                int code = c.getResponseCode();
                if (code == 301 || code == 302 || code == 303 || code == 307 || code == 308) {
                    String loc = c.getHeaderField("Location");
                    if (loc == null || loc.isEmpty()) return "model download redirect missing Location";
                    current = new URL(new URL(current), loc).toString();
                    continue;
                }
                if (code != 200) return "model download refused (" + code + ")";
                return streamAndVerify(c.getInputStream(), part, wantBytes, wantSha256);
            } finally {
                c.disconnect();
            }
        }
        return "too many redirects downloading model";
    }

    private static String streamAndVerify(InputStream in, File part, long wantBytes,
                                          String wantSha256) throws Exception {
        MessageDigest md = MessageDigest.getInstance("SHA-256");
        long written = 0;
        try (InputStream src = in; OutputStream out = new FileOutputStream(part)) {
            byte[] buf = new byte[1 << 16];
            int n;
            while ((n = src.read(buf)) > 0) {
                written += n;
                if (written > wantBytes) return "model download exceeded expected size";
                out.write(buf, 0, n);
                md.update(buf, 0, n);
            }
        }
        if (written != wantBytes) {
            return "model download size mismatch (" + written + " != " + wantBytes + ")";
        }
        StringBuilder hex = new StringBuilder();
        for (byte b : md.digest()) hex.append(String.format("%02x", b & 0xff));
        if (!wantSha256.equals(hex.toString())) {
            return "the model download was corrupt; will retry";
        }
        return "";
    }

    // ------------------------------------------------------------ notification

    private Notification note(String text) {
        PendingIntent pi = PendingIntent.getActivity(this, 2, new Intent(this, SettingsActivity.class),
                PendingIntent.FLAG_IMMUTABLE);
        return new Notification.Builder(this, "local-ai")
                .setSmallIcon(android.R.drawable.ic_menu_manage)
                .setContentTitle("AI on this phone")
                .setContentText(text)
                .setOngoing(true)
                .setContentIntent(pi)
                .build();
    }

    private void update() {
        getSystemService(NotificationManager.class).notify(2,
                note(proc != null ? activeModelLabel + " loaded" : reason));
    }
}
