package com.aitherium.aither;

import android.Manifest;
import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.content.Context;
import android.content.Intent;
import android.content.IntentFilter;
import android.content.pm.PackageManager;
import android.location.Location;
import android.location.LocationManager;
import android.media.AudioAttributes;
import android.media.Ringtone;
import android.media.RingtoneManager;
import android.net.Uri;
import android.net.wifi.WifiInfo;
import android.net.wifi.WifiManager;
import android.os.BatteryManager;
import android.os.Build;
import android.os.VibrationEffect;
import android.os.Vibrator;
import android.webkit.CookieManager;

import org.json.JSONObject;

import java.io.InputStream;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.util.List;
import java.util.Locale;

/**
 * Sovereign Home Presence check-in & Lost Device Finder for Android.
 *
 * Piggybacks on HeartbeatJob (and signed Commands "find-device" / "locate-now"):
 *   - Reads optional last-known GPS/Network fix ONLY when runtime location permission is granted.
 *   - Sends SHA-256 hash of current Wi-Fi SSID (never raw SSID) + battery % + charging state.
 *   - Posts to POST /api/tutor/me/home/checkin with the signed-in session cookie.
 *   - If the owner triggered Ring / Find Lost Device on ShadowBroker, chimes loudly & vibrates.
 */
final class HomePresenceClient {
    static final String CHECKIN_URL = "https://api.aitherium.com/api/tutor/me/home/checkin";
    private static final String FIND_CHANNEL_ID = "aither_find_device";
    static volatile String lastState = "unknown";

    private HomePresenceClient() {}

    /** Match backend lib/hearth/home_sentinel.py hash_wifi_id(). */
    static String hashWifiId(String rawSsid) {
        if (rawSsid == null) return "";
        String cleaned = rawSsid.trim();
        if (cleaned.startsWith("\"") && cleaned.endsWith("\"") && cleaned.length() >= 2) {
            cleaned = cleaned.substring(1, cleaned.length() - 1).trim();
        }
        if (cleaned.isEmpty() || "<unknown ssid>".equalsIgnoreCase(cleaned)) return "";
        String norm = cleaned.toLowerCase(Locale.ROOT);
        try {
            MessageDigest md = MessageDigest.getInstance("SHA-256");
            byte[] dig = md.digest(("aither-wifi-v1:" + norm).getBytes(StandardCharsets.UTF_8));
            StringBuilder sb = new StringBuilder(64);
            for (byte b : dig) sb.append(String.format(Locale.ROOT, "%02x", b & 0xff));
            return sb.toString();
        } catch (Exception e) {
            return "";
        }
    }

    /** Pure JSON builder (unit-tested on desktop JVM via HomePresenceCheck). */
    static JSONObject buildCheckinPayload(
            String deviceId,
            String label,
            String deviceKind,
            Double lat,
            Double lon,
            Float accuracyM,
            Integer batteryPct,
            boolean charging,
            String wifiSsid,
            boolean ackRing) throws Exception {
        JSONObject o = new JSONObject();
        o.put("device_id", deviceId);
        o.put("label", label == null ? "" : label);
        o.put("device_kind", deviceKind == null || deviceKind.isEmpty() ? "phone" : deviceKind);
        if (lat != null && lon != null) {
            o.put("lat", lat);
            o.put("lon", lon);
            if (accuracyM != null && accuracyM >= 0f) o.put("accuracy_m", accuracyM);
        }
        if (batteryPct != null && batteryPct >= 0 && batteryPct <= 100) {
            o.put("battery_pct", batteryPct);
        }
        o.put("charging", charging);
        String wh = hashWifiId(wifiSsid);
        if (!wh.isEmpty()) o.put("wifi_hash", wh);
        o.put("ack_ring", ackRing);
        return o;
    }

    private static Location bestLastKnownLocation(Context ctx) {
        boolean fine = ctx.checkSelfPermission(Manifest.permission.ACCESS_FINE_LOCATION) == PackageManager.PERMISSION_GRANTED;
        boolean coarse = ctx.checkSelfPermission(Manifest.permission.ACCESS_COARSE_LOCATION) == PackageManager.PERMISSION_GRANTED;
        if (!fine && !coarse) return null;
        try {
            LocationManager lm = ctx.getSystemService(LocationManager.class);
            if (lm == null) return null;
            List<String> providers = lm.getProviders(true);
            Location best = null;
            for (String p : providers) {
                try {
                    Location loc = lm.getLastKnownLocation(p);
                    if (loc == null) continue;
                    if (best == null || loc.getTime() > best.getTime()
                            || (Math.abs(loc.getTime() - best.getTime()) < 60_000L && loc.getAccuracy() < best.getAccuracy())) {
                        best = loc;
                    }
                } catch (SecurityException ignored) { /* permission narrowed */ }
            }
            return best;
        } catch (Exception e) {
            return null;
        }
    }

    private static String currentWifiSsid(Context ctx) {
        try {
            WifiManager wm = (WifiManager) ctx.getApplicationContext().getSystemService(Context.WIFI_SERVICE);
            if (wm == null) return "";
            WifiInfo info = wm.getConnectionInfo();
            return info == null ? "" : String.valueOf(info.getSSID());
        } catch (Exception e) {
            return "";
        }
    }

    static int[] batteryState(Context ctx) {
        try {
            Intent bat = ctx.registerReceiver(null, new IntentFilter(Intent.ACTION_BATTERY_CHANGED));
            if (bat == null) return new int[] {-1, 0};
            int lvl = bat.getIntExtra(BatteryManager.EXTRA_LEVEL, -1);
            int scale = bat.getIntExtra(BatteryManager.EXTRA_SCALE, 100);
            int pct = (lvl >= 0 && scale > 0) ? Math.max(0, Math.min(100, (lvl * 100) / scale)) : -1;
            int plugged = bat.getIntExtra(BatteryManager.EXTRA_PLUGGED, 0);
            return new int[] {pct, plugged != 0 ? 1 : 0};
        } catch (Exception e) {
            return new int[] {-1, 0};
        }
    }

    /** Send a presence & location check-in. Returns the parsed JSON reply or null. */
    static JSONObject checkIn(Context ctx, boolean ackRing) {
        try {
            NodeLink nl = new NodeLink(ctx);
            String devId = nl.wantedId();
            if (devId.isEmpty()) devId = "android-" + NodeLink.hostname(Build.MODEL);
            String cookie = CookieManager.getInstance().getCookie("https://api.aitherium.com");
            if (cookie == null || cookie.isEmpty()) return null;

            Location loc = bestLastKnownLocation(ctx);
            int[] bat = batteryState(ctx);
            JSONObject body = buildCheckinPayload(
                    devId,
                    Build.MODEL == null ? "Android Phone" : Build.MODEL,
                    "phone",
                    loc == null ? null : loc.getLatitude(),
                    loc == null ? null : loc.getLongitude(),
                    loc == null ? null : loc.getAccuracy(),
                    bat[0] >= 0 ? bat[0] : null,
                    bat[1] != 0,
                    currentWifiSsid(ctx),
                    ackRing
            );

            HttpURLConnection c = (HttpURLConnection) new URL(CHECKIN_URL).openConnection();
            c.setRequestMethod("POST");
            c.setConnectTimeout(12000);
            c.setReadTimeout(15000);
            c.setDoOutput(true);
            c.setRequestProperty("Content-Type", "application/json");
            c.setRequestProperty("Origin", "https://aitherium.com");
            c.setRequestProperty("User-Agent", NodeLink.UA);
            c.setRequestProperty("Cookie", cookie);
            try (OutputStream o = c.getOutputStream()) {
                o.write(body.toString().getBytes(StandardCharsets.UTF_8));
            }
            int code = c.getResponseCode();
            if (code >= 200 && code < 300) {
                try (InputStream is = c.getInputStream()) {
                    byte[] raw = is.readAllBytes();
                    JSONObject reply = new JSONObject(new String(raw, StandardCharsets.UTF_8));
                    lastState = reply.optString("presence_state", "home");
                    if (reply.optBoolean("ring_requested", false) && !ackRing) {
                        ringLostDevice(ctx);
                        checkIn(ctx, true);
                    }
                    return reply;
                }
            }
        } catch (Exception ignored) {
            // Best-effort background check-in; never disrupts HeartbeatJob
        }
        return null;
    }

    /** Play an unmistakable Find My Device chime + vibration + high-priority alert notification. */
    static void ringLostDevice(Context ctx) {
        try {
            NotificationManager nm = ctx.getSystemService(NotificationManager.class);
            if (nm != null) {
                NotificationChannel ch = new NotificationChannel(
                        FIND_CHANNEL_ID, "Find Lost Device", NotificationManager.IMPORTANCE_HIGH);
                ch.enableVibration(true);
                nm.createNotificationChannel(ch);
                Notification n = new Notification.Builder(ctx, FIND_CHANNEL_ID)
                        .setSmallIcon(android.R.drawable.ic_lock_idle_alarm)
                        .setContentTitle("Aither Find Device")
                        .setContentText("Owner pinged this phone from ShadowBroker Mesh Tracker.")
                        .setAutoCancel(true)
                        .build();
                nm.notify(4909, n);
            }
        } catch (Exception ignored) { /* best effort */ }

        try {
            Vibrator v = ctx.getSystemService(Vibrator.class);
            if (v != null && v.hasVibrator()) {
                v.vibrate(VibrationEffect.createWaveform(new long[] {0, 450, 200, 450, 200, 600}, -1));
            }
        } catch (Exception ignored) { /* best effort */ }

        try {
            Uri uri = RingtoneManager.getDefaultUri(RingtoneManager.TYPE_ALARM);
            if (uri == null) uri = RingtoneManager.getDefaultUri(RingtoneManager.TYPE_RINGTONE);
            Ringtone r = RingtoneManager.getRingtone(ctx.getApplicationContext(), uri);
            if (r != null) {
                r.setAudioAttributes(new AudioAttributes.Builder()
                        .setUsage(AudioAttributes.USAGE_ALARM)
                        .setContentType(AudioAttributes.CONTENT_TYPE_SONIFICATION)
                        .build());
                r.play();
                new Thread(() -> {
                    try { Thread.sleep(6000L); } catch (InterruptedException ignored) { /* */ }
                    try { r.stop(); } catch (Exception ignored) { /* */ }
                }, "aither-find-ring").start();
            }
        } catch (Exception ignored) { /* best effort */ }
    }
}
