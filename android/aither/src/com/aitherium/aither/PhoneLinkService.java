package com.aitherium.aither;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.ClipData;
import android.content.ClipboardManager;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.ApplicationInfo;
import android.content.pm.PackageManager;
import android.content.pm.ResolveInfo;
import android.content.pm.ServiceInfo;
import android.graphics.Bitmap;
import android.graphics.Canvas;
import android.graphics.drawable.Drawable;
import android.hardware.display.DisplayManager;
import android.hardware.display.VirtualDisplay;
import android.media.MediaCodec;
import android.media.MediaCodecInfo;
import android.media.MediaFormat;
import android.media.projection.MediaProjection;
import android.media.projection.MediaProjectionManager;
import android.os.Build;
import android.os.Handler;
import android.os.IBinder;
import android.os.Looper;
import android.util.DisplayMetrics;
import android.view.Surface;
import android.webkit.CookieManager;

import org.json.JSONObject;

import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.InetSocketAddress;
import java.net.Socket;
import java.nio.ByteBuffer;
import java.nio.charset.StandardCharsets;
import java.security.SecureRandom;
import java.util.ArrayList;
import java.util.Base64;
import java.util.List;

import javax.net.ssl.SSLSocket;
import javax.net.ssl.SSLSocketFactory;

/**
 * Persistent zero-ADB Phone Link foreground service.
 *
 * Maintains one authenticated RFC 6455 WebSocket (`/link/screen`) to awdesk over:
 *   1. Direct LAN IPv4 (192.168.x.x / 10.x.x.x / 172.16-31.x.x:47938)
 *   2. Direct Tailscale IPv4 (100.64.x.x:47938)
 *   3. Cloudflare Tunnel (`wss://tunnel.aitherium.com/tunnel/desk-link/<meshIp>/link/screen`)
 *
 * Streams hardware-encoded H.264 Annex-B video from MediaProjection + MediaCodec straight to
 * awdesk's WebCodecs canvas, mirrors notifications <-> Fairies, syncs clipboard, and routes
 * remote touch/scroll/keys/nav to PhoneControlService.
 */
public class PhoneLinkService extends Service {
    static final String ACTION_START = "com.aitherium.aither.PHONE_LINK_START";
    static final String ACTION_STOP = "com.aitherium.aither.PHONE_LINK_STOP";
    static final String ACTION_PROJECTION = "com.aitherium.aither.PHONE_LINK_PROJECTION";
    static final String EXTRA_RESULT_CODE = "result_code";
    static final String EXTRA_RESULT_DATA = "result_data";

    private static final String CH = "phone_link";
    private static final int NOTIF_ID = 47938;
    private static final SecureRandom RNG = new SecureRandom();

    static volatile String statusText = "Not connected";
    static volatile boolean connected;
    static volatile boolean streaming;
    private static volatile PhoneLinkService active;

    private final Object writeLock = new Object();
    private final Handler mainHandler = new Handler(Looper.getMainLooper());
    private volatile boolean running;
    private volatile boolean syncingApps;
    private volatile Socket wsSocket;
    private volatile OutputStream wsOut;
    private Thread netThread;

    // Screen capture state
    private volatile MediaProjection projection;
    private volatile VirtualDisplay virtualDisplay;
    private volatile MediaCodec encoder;
    private volatile Surface inputSurface;
    private volatile Thread encodeThread;
    private int streamW;
    private int streamH;
    private ClipboardManager clipboard;
    private ClipboardManager.OnPrimaryClipChangedListener clipListener;
    private String lastClip = "";

    static boolean isRunning() { return active != null && active.running; }

    static void notifyCapabilitiesChanged(Context ctx) {
        PhoneLinkService svc = active;
        if (svc != null && connected) svc.sendHello();
    }

    static boolean sendJson(JSONObject msg) {
        PhoneLinkService svc = active;
        if (svc == null || !connected || msg == null) return false;
        return svc.writeWsFrame(0x1, msg.toString().getBytes(StandardCharsets.UTF_8));
    }

    @Override
    public IBinder onBind(Intent intent) { return null; }

    @Override
    public void onCreate() {
        super.onCreate();
        active = this;
        clipboard = (ClipboardManager) getSystemService(Context.CLIPBOARD_SERVICE);
        if (clipboard != null) {
            clipListener = () -> {
                if (!connected) return;
                try {
                    ClipData cd = clipboard.getPrimaryClip();
                    if (cd == null || cd.getItemCount() == 0) return;
                    CharSequence t = cd.getItemAt(0).coerceToText(this);
                    String s = t == null ? "" : t.toString();
                    if (s.isEmpty() || s.equals(lastClip)) return;
                    lastClip = s;
                    JSONObject m = new JSONObject();
                    m.put("kind", "clipboard");
                    m.put("text", s.length() > 65536 ? s.substring(0, 65536) : s);
                    sendJson(m);
                } catch (Exception ignored) {}
            };
            try { clipboard.addPrimaryClipChangedListener(clipListener); } catch (Exception ignored) {}
        }
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        String action = intent == null ? ACTION_START : intent.getAction();
        if (ACTION_STOP.equals(action)) {
            stopScreenCapture();
            running = false;
            closeSocket();
            stopForeground(STOP_FOREGROUND_REMOVE);
            stopSelf();
            return START_NOT_STICKY;
        }
        startForegroundSafe(false);
        if (!running) {
            running = true;
            netThread = new Thread(this::connectionLoop, "aither-phone-link");
            netThread.start();
        }
        if (ACTION_PROJECTION.equals(action) && intent != null) {
            int code = intent.getIntExtra(EXTRA_RESULT_CODE, 0);
            Intent data = intent.getParcelableExtra(EXTRA_RESULT_DATA);
            if (code != 0 && data != null) {
                startForegroundSafe(true);
                startScreenCapture(code, data, 1280, 60, 6_000_000);
            }
        }
        return START_STICKY;
    }

    @Override
    public void onDestroy() {
        running = false;
        stopScreenCapture();
        closeSocket();
        if (clipboard != null && clipListener != null) {
            try { clipboard.removePrimaryClipChangedListener(clipListener); } catch (Exception ignored) {}
        }
        connected = false;
        streaming = false;
        statusText = "Disconnected";
        if (active == this) active = null;
        super.onDestroy();
    }

    private void startForegroundSafe(boolean withProjection) {
        NotificationManager nm = getSystemService(NotificationManager.class);
        if (nm != null && nm.getNotificationChannel(CH) == null) {
            NotificationChannel c = new NotificationChannel(CH, "Aither PC Link", NotificationManager.IMPORTANCE_LOW);
            nm.createNotificationChannel(c);
        }
        Intent open = new Intent(this, DeskPairActivity.class);
        PendingIntent pi = PendingIntent.getActivity(this, 0, open, PendingIntent.FLAG_IMMUTABLE);
        String body = streaming ? "Streaming Virtual Phone to PC" : (connected ? "Connected to PC" : "Connecting to PC…");
        Notification n = new Notification.Builder(this, CH)
                .setContentTitle("Aither PC Link")
                .setContentText(body)
                .setSmallIcon(R.drawable.aither_mark)
                .setContentIntent(pi)
                .setOngoing(true)
                .build();
        if (Build.VERSION.SDK_INT >= 34) {
            int type = withProjection
                    ? (ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PROJECTION | ServiceInfo.FOREGROUND_SERVICE_TYPE_SPECIAL_USE)
                    : ServiceInfo.FOREGROUND_SERVICE_TYPE_SPECIAL_USE;
            startForeground(NOTIF_ID, n, type);
        } else {
            startForeground(NOTIF_ID, n);
        }
    }

    private SharedPreferences deskPrefs() {
        return getApplicationContext().getSharedPreferences("desklink", MODE_PRIVATE);
    }

    private void connectionLoop() {
        long backoffMs = 1500L;
        while (running) {
            SharedPreferences p = deskPrefs();
            String deskId = p.getString("desk_id", "");
            if (!DeskLink.validDeskId(deskId)) {
                statusText = "Not paired — scan QR from awdesk";
                sleepQuiet(4000);
                continue;
            }
            try {
                String hello = DeskLinkBridge.signForService(this, deskId);
                if (hello == null || hello.isEmpty()) {
                    statusText = "Waiting for device key…";
                    sleepQuiet(4000);
                    continue;
                }
                Socket sock = connectAnyTransport(p, hello);
                if (sock == null) {
                    statusText = "PC unreachable — retrying…";
                    sleepQuiet(backoffMs);
                    backoffMs = Math.min(15_000L, backoffMs * 2);
                    continue;
                }
                backoffMs = 1500L;
                wsSocket = sock;
                wsOut = sock.getOutputStream();
                connected = true;
                String name = p.getString("desk_name", "PC");
                statusText = "Connected to " + name;
                startForegroundSafe(streaming);
                sendHello();
                sendAppsSyncAsync();
                PhoneNoticeBridgeService nb = PhoneNoticeBridgeService.instance();
                if (nb != null) nb.syncAll();

                readLoop(sock.getInputStream());
            } catch (Exception e) {
                statusText = "Reconnecting (" + e.getClass().getSimpleName() + ")…";
            } finally {
                connected = false;
                closeSocket();
                if (running) sleepQuiet(backoffMs);
            }
        }
    }

    private Socket connectAnyTransport(SharedPreferences p, String hello) {
        int port = p.getInt("port", DeskLink.MESH_PORT);
        String lanCsv = p.getString("lan_addrs", "");
        String mesh = p.getString("mesh_addr", "");
        List<String> hosts = new ArrayList<>();
        if (!lanCsv.isEmpty()) {
            for (String ip : lanCsv.split(",")) {
                String t = ip.trim();
                if (PhoneLinkProtocol.validLanAddr(t) && !hosts.contains(t)) hosts.add(t);
            }
        }
        if (DeskLink.validMeshAddr(mesh) && !hosts.contains(mesh)) hosts.add(mesh);

        // 1. Direct LAN + Tailscale TCP (fast, <10ms latency)
        for (String host : hosts) {
            try {
                Socket s = new Socket();
                s.connect(new InetSocketAddress(host, port), 2500);
                s.setTcpNoDelay(true);
                if (wsHandshake(s, host + ":" + port, PhoneLinkProtocol.SCREEN_PATH, hello, null)) {
                    return s;
                }
                s.close();
            } catch (Exception ignored) {}
        }

        // 2. Cloudflare Tunnel WSS fallback (works across any NAT/cellular/firewall!)
        if (DeskLink.validMeshAddr(mesh)) {
            String cookie = CookieManager.getInstance().getCookie("https://tunnel.aitherium.com");
            if (cookie != null && !cookie.isEmpty()) {
                try {
                    SSLSocket s = (SSLSocket) SSLSocketFactory.getDefault().createSocket();
                    s.connect(new InetSocketAddress("tunnel.aitherium.com", 443), 4000);
                    s.startHandshake();
                    s.setTcpNoDelay(true);
                    String path = "/tunnel/desk-link/" + mesh + PhoneLinkProtocol.SCREEN_PATH;
                    if (wsHandshake(s, "tunnel.aitherium.com", path, hello, cookie)) {
                        return s;
                    }
                    s.close();
                } catch (Exception ignored) {}
            }
        }
        return null;
    }

    private boolean wsHandshake(Socket sock, String hostHdr, String path, String hello, String cookie) throws IOException {
        byte[] nonce = new byte[16];
        RNG.nextBytes(nonce);
        String secKey = Base64.getEncoder().encodeToString(nonce);
        StringBuilder req = new StringBuilder();
        req.append("GET ").append(path).append(" HTTP/1.1\r\n");
        req.append("Host: ").append(hostHdr).append("\r\n");
        req.append("Upgrade: websocket\r\n");
        req.append("Connection: Upgrade\r\n");
        req.append("Sec-WebSocket-Key: ").append(secKey).append("\r\n");
        req.append("Sec-WebSocket-Version: 13\r\n");
        req.append(DeskLink.HEADER).append(": ").append(hello).append("\r\n");
        if (cookie != null && !cookie.isEmpty()) req.append("Cookie: ").append(cookie).append("\r\n");
        req.append("\r\n");
        OutputStream out = sock.getOutputStream();
        out.write(req.toString().getBytes(StandardCharsets.US_ASCII));
        out.flush();

        sock.setSoTimeout(5000);
        InputStream in = sock.getInputStream();
        ByteArrayOutputStream hdr = new ByteArrayOutputStream();
        int prev3 = 0, prev2 = 0, prev1 = 0, cur;
        while ((cur = in.read()) >= 0) {
            hdr.write(cur);
            if (hdr.size() > 16384) return false;
            if (prev3 == '\r' && prev2 == '\n' && prev1 == '\r' && cur == '\n') break;
            prev3 = prev2; prev2 = prev1; prev1 = cur;
        }
        String text = hdr.toString("UTF-8");
        if (!text.startsWith("HTTP/1.1 101")) return false;
        String want = PhoneLinkProtocol.wsAcceptExpected(secKey);
        if (!text.contains(want)) return false;
        sock.setSoTimeout(0); // blocking read loop once upgraded
        return true;
    }

    private void readLoop(InputStream in) throws IOException {
        while (running) {
            PhoneLinkProtocol.WsFrame f = PhoneLinkProtocol.readWsFrame(in);
            if (f == null) return;
            if (f.opcode == 0x8) return; // close
            if (f.opcode == 0x9) { // ping -> pong
                writeWsFrame(0xA, f.payload);
                continue;
            }
            if (f.opcode == 0x1) {
                try {
                    handleServerMessage(new JSONObject(f.text()));
                } catch (Exception ignored) {}
            }
        }
    }

    private void handleServerMessage(JSONObject msg) {
        String kind = msg.optString("kind", "");
        PhoneControlService ctl = PhoneControlService.instance();
        switch (kind) {
            case "screen.start":
                if (projection != null && !streaming) {
                    startEncoderFromProjection(msg.optInt("maxSize", 1280), msg.optInt("fps", 60), msg.optInt("bitrate", 6_000_000));
                } else if (!streaming) {
                    Intent ask = new Intent(this, DeskPairActivity.class);
                    ask.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
                    ask.putExtra(DeskPairActivity.EXTRA_REQUEST_SCREEN, true);
                    startActivity(ask);
                }
                break;
            case "screen.stop":
                stopScreenCapture();
                break;
            case "touch":
                if (ctl != null) ctl.onTouch(msg.optInt("action", 0), msg.optDouble("x", 0),
                        msg.optDouble("y", 0), msg.optInt("screenW", streamW), msg.optInt("screenH", streamH));
                break;
            case "scroll":
                if (ctl != null) ctl.onScroll(msg.optDouble("x", 0), msg.optDouble("y", 0),
                        msg.optDouble("hScroll", 0), msg.optDouble("vScroll", 0),
                        msg.optInt("screenW", streamW), msg.optInt("screenH", streamH));
                break;
            case "back":
            case "home":
            case "recents":
            case "notifications":
            case "power":
                if (ctl != null) ctl.performNav(kind);
                break;
            case "text":
                if (ctl != null) ctl.insertText(msg.optString("text", ""), false, false);
                break;
            case "clipboard":
                if (ctl != null) ctl.insertText(msg.optString("text", ""), true, msg.optBoolean("paste", true));
                break;
            case "key":
                if (msg.optInt("action", 0) == 0 && ctl != null) ctl.handleKey(msg.optInt("keycode", 0));
                break;
            case "open-app":
                openApp(msg.optString("pkg", ""));
                break;
            case "apps.list":
                sendAppsSyncAsync();
                break;
            case "notify.cmd": {
                PhoneNoticeBridgeService nb = PhoneNoticeBridgeService.instance();
                if (nb != null) nb.handleCommand(msg);
                break;
            }
            default:
                break;
        }
    }

    private void sendHello() {
        try {
            DisplayMetrics dm = getResources().getDisplayMetrics();
            JSONObject caps = new JSONObject();
            caps.put("screen", true);
            caps.put("control", PhoneControlService.isEnabled());
            caps.put("notifications", PhoneNoticeBridgeService.isEnabled());
            caps.put("apps", true);
            JSONObject m = new JSONObject();
            m.put("kind", "hello");
            m.put("model", Build.MODEL == null ? "Android" : Build.MODEL);
            m.put("width", dm.widthPixels);
            m.put("height", dm.heightPixels);
            m.put("capabilities", caps);
            sendJson(m);
        } catch (Exception ignored) {}
    }

    /**
     * Launch an installed phone app from awdesk Virtual Phone Twin.
     * Uses PhoneControlService when Accessibility is enabled, and falls back directly to
     * PackageManager.getLaunchIntentForPackage + FLAG_ACTIVITY_NEW_TASK so launching works
     * even before Accessibility is turned on.
     */
    private void openApp(String pkg) {
        if (!PhoneLinkProtocol.validPackageName(pkg)) return;
        PhoneControlService ctl = PhoneControlService.instance();
        if (ctl != null) {
            ctl.openPackage(pkg);
            return;
        }
        mainHandler.post(() -> {
            try {
                Intent i = getPackageManager().getLaunchIntentForPackage(pkg);
                if (i != null) {
                    i.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
                    startActivity(i);
                }
            } catch (Exception ignored) {
                // package unavailable or launch refused
            }
        });
    }

    /** Query launcher apps off the WebSocket reader thread and send one bounded apps.sync frame. */
    private void sendAppsSyncAsync() {
        if (!connected || syncingApps) return;
        syncingApps = true;
        Thread t = new Thread(() -> {
            try {
                String json = collectAppsSyncJson();
                if (connected && json != null && !json.isEmpty()) {
                    writeWsFrame(0x1, json.getBytes(StandardCharsets.UTF_8));
                }
            } catch (Exception ignored) {
                // best-effort app drawer sync
            } finally {
                syncingApps = false;
            }
        }, "aither-apps-sync");
        t.setDaemon(true);
        t.start();
    }

    private String collectAppsSyncJson() {
        PackageManager pm = getPackageManager();
        if (pm == null) return "";
        Intent query = new Intent(Intent.ACTION_MAIN);
        query.addCategory(Intent.CATEGORY_LAUNCHER);
        List<ResolveInfo> resolved = pm.queryIntentActivities(query, 0);
        if (resolved == null) return PhoneLinkProtocol.buildAppsSyncJson(new ArrayList<>(),
                PhoneLinkProtocol.MAX_SYNC_APPS, PhoneLinkProtocol.MAX_SYNC_FRAME_BYTES);
        String selfPkg = getPackageName();
        List<PhoneLinkProtocol.AppEntry> entries = new ArrayList<>(resolved.size());
        for (ResolveInfo ri : resolved) {
            if (ri == null || ri.activityInfo == null) continue;
            String pkg = ri.activityInfo.packageName;
            if (!PhoneLinkProtocol.validPackageName(pkg) || pkg.equals(selfPkg)) continue;
            CharSequence rawLabel = ri.loadLabel(pm);
            String label = rawLabel == null ? "" : rawLabel.toString();
            ApplicationInfo ai = ri.activityInfo.applicationInfo;
            String category = ai != null ? PhoneLinkProtocol.appCategoryName(ai.category) : "other";
            String iconB64 = "";
            if (entries.size() < PhoneLinkProtocol.MAX_SYNC_APPS) {
                try {
                    iconB64 = encodeIconPngBase64(ri.loadIcon(pm), PhoneLinkProtocol.APP_ICON_PX);
                } catch (Throwable ignored) {
                    iconB64 = "";
                }
            }
            entries.add(new PhoneLinkProtocol.AppEntry(pkg, label, category, iconB64));
        }
        return PhoneLinkProtocol.buildAppsSyncJson(entries,
                PhoneLinkProtocol.MAX_SYNC_APPS, PhoneLinkProtocol.MAX_SYNC_FRAME_BYTES);
    }

    private static String encodeIconPngBase64(Drawable drawable, int px) {
        if (drawable == null || px <= 0) return "";
        Bitmap bmp = null;
        try {
            bmp = Bitmap.createBitmap(px, px, Bitmap.Config.ARGB_8888);
            Canvas canvas = new Canvas(bmp);
            drawable.setBounds(0, 0, px, px);
            drawable.draw(canvas);
            ByteArrayOutputStream baos = new ByteArrayOutputStream(2048);
            if (!bmp.compress(Bitmap.CompressFormat.PNG, 90, baos)) return "";
            byte[] png = baos.toByteArray();
            if (png.length == 0 || png.length > 8192) return "";
            return Base64.getEncoder().encodeToString(png);
        } catch (Throwable ignored) {
            return "";
        } finally {
            if (bmp != null) bmp.recycle();
        }
    }

    private void sendScreenState(boolean live) {
        try {
            JSONObject m = new JSONObject();
            m.put("kind", "screen-state");
            m.put("live", live);
            m.put("width", streamW);
            m.put("height", streamH);
            sendJson(m);
        } catch (Exception ignored) {}
    }

    // ── Hardware H.264 MediaProjection + MediaCodec pipeline ────────────────────

    private void startScreenCapture(int resultCode, Intent data, int maxSize, int fps, int bitrate) {
        stopScreenCapture();
        try {
            MediaProjectionManager mpm = (MediaProjectionManager) getSystemService(Context.MEDIA_PROJECTION_SERVICE);
            if (mpm == null) return;
            projection = mpm.getMediaProjection(resultCode, data);
            if (projection == null) return;
            projection.registerCallback(new MediaProjection.Callback() {
                @Override
                public void onStop() {
                    stopScreenCapture();
                }
            }, null);
            startEncoderFromProjection(maxSize, fps, bitrate);
        } catch (Exception e) {
            statusText = "Screen capture failed: " + e.getMessage();
            stopScreenCapture();
        }
    }

    private void startEncoderFromProjection(int maxSize, int fps, int bitrate) {
        if (projection == null) return;
        try {
            DisplayMetrics dm = getResources().getDisplayMetrics();
            int rawW = Math.max(360, dm.widthPixels);
            int rawH = Math.max(640, dm.heightPixels);
            float scale = Math.min(1f, (float) maxSize / (float) Math.max(rawW, rawH));
            streamW = (Math.round(rawW * scale) / 16) * 16;
            streamH = (Math.round(rawH * scale) / 16) * 16;
            if (streamW < 320) streamW = 320;
            if (streamH < 320) streamH = 320;

            MediaFormat fmt = MediaFormat.createVideoFormat(MediaFormat.MIMETYPE_VIDEO_AVC, streamW, streamH);
            fmt.setInteger(MediaFormat.KEY_COLOR_FORMAT, MediaCodecInfo.CodecCapabilities.COLOR_FormatSurface);
            fmt.setInteger(MediaFormat.KEY_BIT_RATE, bitrate);
            fmt.setInteger(MediaFormat.KEY_FRAME_RATE, fps);
            fmt.setInteger(MediaFormat.KEY_I_FRAME_INTERVAL, 1);
            fmt.setInteger(MediaFormat.KEY_REPEAT_PREVIOUS_FRAME_AFTER, 100_000);
            if (Build.VERSION.SDK_INT >= 30) fmt.setInteger(MediaFormat.KEY_LOW_LATENCY, 1);

            encoder = MediaCodec.createEncoderByType(MediaFormat.MIMETYPE_VIDEO_AVC);
            encoder.configure(fmt, null, null, MediaCodec.CONFIGURE_FLAG_ENCODE);
            inputSurface = encoder.createInputSurface();
            encoder.start();

            virtualDisplay = projection.createVirtualDisplay(
                    "AitherVirtualPhone", streamW, streamH, dm.densityDpi,
                    DisplayManager.VIRTUAL_DISPLAY_FLAG_AUTO_MIRROR,
                    inputSurface, null, null);
            streaming = true;
            startForegroundSafe(true);
            sendScreenState(true);

            encodeThread = new Thread(this::drainEncoderLoop, "aither-h264-encode");
            encodeThread.start();
        } catch (Exception e) {
            statusText = "Encoder error: " + e.getMessage();
            stopScreenCapture();
        }
    }

    private void drainEncoderLoop() {
        MediaCodec.BufferInfo info = new MediaCodec.BufferInfo();
        while (streaming && encoder != null) {
            try {
                int idx = encoder.dequeueOutputBuffer(info, 25_000);
                if (idx >= 0) {
                    ByteBuffer buf = encoder.getOutputBuffer(idx);
                    if (buf != null && info.size > 0 && connected) {
                        buf.position(info.offset);
                        buf.limit(info.offset + info.size);
                        byte[] nal = new byte[info.size];
                        buf.get(nal);
                        boolean config = (info.flags & MediaCodec.BUFFER_FLAG_CODEC_CONFIG) != 0;
                        boolean key = (info.flags & MediaCodec.BUFFER_FLAG_KEY_FRAME) != 0;
                        byte[] pkt = PhoneLinkProtocol.encodeVideoPacket(config, key, info.presentationTimeUs, streamW, streamH, nal);
                        writeWsFrame(0x2, pkt);
                    }
                    encoder.releaseOutputBuffer(idx, false);
                }
            } catch (Exception e) {
                break;
            }
        }
    }

    private void stopScreenCapture() {
        boolean was = streaming;
        streaming = false;
        try { if (virtualDisplay != null) virtualDisplay.release(); } catch (Exception ignored) {}
        virtualDisplay = null;
        try { if (encoder != null) { encoder.stop(); encoder.release(); } } catch (Exception ignored) {}
        encoder = null;
        try { if (inputSurface != null) inputSurface.release(); } catch (Exception ignored) {}
        inputSurface = null;
        try { if (projection != null) projection.stop(); } catch (Exception ignored) {}
        projection = null;
        if (was && connected) sendScreenState(false);
    }

    private boolean writeWsFrame(int opcode, byte[] payload) {
        OutputStream out = wsOut;
        if (out == null) return false;
        byte[] mask = new byte[4];
        RNG.nextBytes(mask);
        byte[] frame = PhoneLinkProtocol.wsMaskFrame(opcode, payload, mask);
        synchronized (writeLock) {
            try {
                out.write(frame);
                out.flush();
                return true;
            } catch (IOException e) {
                closeSocket();
                return false;
            }
        }
    }

    private void closeSocket() {
        Socket s = wsSocket;
        wsSocket = null;
        wsOut = null;
        if (s != null) {
            try { s.close(); } catch (Exception ignored) {}
        }
    }

    private static void sleepQuiet(long ms) {
        try { Thread.sleep(ms); } catch (InterruptedException ignored) {}
    }
}
