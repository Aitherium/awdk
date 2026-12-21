package com.aitherium.aither;

import android.content.Context;
import android.content.SharedPreferences;
import android.net.Uri;
import android.util.Base64;
import android.webkit.CookieManager;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.security.SecureRandom;
import java.security.cert.X509Certificate;
import java.util.ArrayList;
import java.util.List;

import javax.net.ssl.HttpsURLConnection;
import javax.net.ssl.SSLContext;
import javax.net.ssl.SSLSocketFactory;
import javax.net.ssl.TrustManager;
import javax.net.ssl.X509TrustManager;

/**
 * Direct AitherMesh client on the phone: talks to awnix-voice-remote over the owner's private
 * Tailscale mesh (DGX Spark 100.64.0.38:9448, 5090 PC 100.64.0.46:9449, OptiPlex) with the
 * paired bearer token. Never active on a child's phone.
 *
 * Self-signed HTTPS is accepted ONLY for private mesh/LAN hosts validated by
 * {@link MeshRemote#isPrivateMeshHost(String)}; public hosts are refused outright.
 */
final class MeshClient {
    static final String PREFS = "mesh_remote";
    static final String CLOUD_API = "https://api.aitherium.com/api/ecosystem/voice-remote";
    static final String CLOUD_THREAD_API = MeshThreadClient.CLOUD_THREAD_BASE;
    private static volatile SSLSocketFactory meshSsl;
    private volatile HttpURLConnection activeEventConn;

    static final class NodeInfo {
        final String id;
        final String name;
        final boolean online;
        final String posture;
        final String model;
        final String gpu;
        final double freeGib;
        final List<String> availablePostures;

        NodeInfo(String id, String name, boolean online, String posture, String model, String gpu, double freeGib) {
            this(id, name, online, posture, model, gpu, freeGib, new ArrayList<>());
        }

        NodeInfo(String id, String name, boolean online, String posture, String model, String gpu, double freeGib, List<String> availablePostures) {
            this.id = id;
            this.name = name;
            this.online = online;
            this.posture = posture;
            this.model = model;
            this.gpu = gpu;
            this.freeGib = freeGib;
            this.availablePostures = availablePostures != null ? availablePostures : new ArrayList<>();
        }

        String summary() {
            if (!online) return name + " · offline";
            StringBuilder sb = new StringBuilder(name).append(" · online");
            if (!posture.isEmpty()) sb.append(" · ").append(posture);
            if (!model.isEmpty()) sb.append(" · ").append(model);
            if (freeGib > 0) sb.append(String.format(java.util.Locale.ROOT, " · %.0f GiB free", freeGib));
            return sb.toString();
        }
    }

    static final class ChatReply {
        boolean ok;
        String reply = "";
        String node = "";
        String model = "";
        String error = "";
        byte[] audio;
    }

    static final class PostureResult {
        boolean ok;
        String posture = "";
        String node = "";
        String detail = "";
    }

    private final Context ctx;
    private final SharedPreferences p;

    MeshClient(Context c) {
        ctx = c.getApplicationContext();
        p = ctx.getSharedPreferences(PREFS, Context.MODE_PRIVATE);
    }

    boolean allowed() {
        Config cfg = new Config(ctx);
        return !cfg.childDevice() && !"child".equals(cfg.profileKind());
    }

    String primaryHub() {
        String s = MeshRemote.normalizeHubUrl(p.getString("hub", MeshRemote.DEFAULT_PRIMARY_HUB));
        return s.isEmpty() ? MeshRemote.DEFAULT_PRIMARY_HUB : s;
    }

    String fallbackHub() {
        String s = MeshRemote.normalizeHubUrl(p.getString("fallback_hub", MeshRemote.DEFAULT_FALLBACK_HUB));
        return s.isEmpty() ? MeshRemote.DEFAULT_FALLBACK_HUB : s;
    }

    String token() {
        return p.getString("token", "");
    }

    boolean directPaired() {
        return allowed() && !primaryHub().isEmpty() && MeshRemote.validToken(token());
    }

    private String cloudCookie() {
        try {
            CookieManager cm = CookieManager.getInstance();
            String appC = cm.getCookie(MeshThreadClient.CLOUD_ORIGIN);
            if (appC != null && !appC.trim().isEmpty()) return appC.trim();
            String apiC = cm.getCookie("https://api.aitherium.com");
            return apiC == null ? "" : apiC.trim();
        } catch (Throwable ignored) {
            return "";
        }
    }

    /** AitherIdentity Bearer token for off-LAN https://app.aitherium.com/api/conversation/* fallback. */
    private String cloudBearer() {
        String stored = p.getString("cloud_token", "");
        if (stored != null && !stored.trim().isEmpty()) return stored.trim();
        return MeshThreadClient.extractCookieToken(cloudCookie(), Session.COOKIE);
    }

    boolean cloudSignedIn() {
        return allowed() && (!cloudBearer().isEmpty() || !cloudCookie().isEmpty());
    }

    /** True when either directly paired over Tailscale/LAN OR signed into Aitherium (zero-QR cloud relay). */
    boolean paired() {
        return directPaired() || cloudSignedIn();
    }

    /** "phone" | "auto" | "dgx-spark" | "pc" | "optiplex". */
    String target() {
        String t = p.getString("target", paired() ? "auto" : "phone");
        if ("phone".equals(t) || MeshRemote.validNode(t)) return t;
        return "phone";
    }

    void setTarget(String t) {
        if ("phone".equals(t) || MeshRemote.validNode(t)) {
            p.edit().putString("target", t).apply();
        }
    }

    boolean saveConfig(String hub, String fallback, String tok) {
        String h1 = MeshRemote.normalizeHubUrl(hub);
        String h2 = fallback == null || fallback.trim().isEmpty() ? "" : MeshRemote.normalizeHubUrl(fallback);
        if (h1.isEmpty() || !MeshRemote.validToken(tok)) return false;
        SharedPreferences.Editor e = p.edit().putString("hub", h1).putString("token", tok.trim());
        if (!h2.isEmpty()) e.putString("fallback_hub", h2);
        if ("phone".equals(p.getString("target", "phone"))) e.putString("target", "auto");
        e.apply();
        return true;
    }

    boolean acceptPairUri(Uri uri) {
        if (uri == null || !allowed()) return false;
        MeshRemote.Pair pair = MeshRemote.parsePairUrl(uri.toString());
        if (pair == null) return false;
        SharedPreferences.Editor e = p.edit()
                .putString("hub", pair.hub)
                .putString("token", pair.token);
        if (!pair.node.isEmpty()) e.putString("target", pair.node);
        else if ("phone".equals(p.getString("target", "phone"))) e.putString("target", "auto");
        e.apply();
        return true;
    }

    String statusSummary() {
        if (!allowed()) return "Not available on a child's phone";
        if (directPaired()) {
            return "Paired · target: " + MeshRemote.nodeLabel(target()) + " · " + primaryHub().replaceFirst("^https://", "");
        }
        if (cloudSignedIn()) {
            return "Connected via Aitherium (zero-QR) · target: " + MeshRemote.nodeLabel(target());
        }
        return "Sign in to Aitherium or scan a mesh QR to connect your nodes";
    }

    private List<String> hubs() {
        List<String> list = new ArrayList<>();
        String h1 = primaryHub();
        String h2 = fallbackHub();
        if (!h1.isEmpty()) list.add(h1);
        if (!h2.isEmpty() && !h2.equals(h1)) list.add(h2);
        return list;
    }

    private static List<NodeInfo> parseNodes(String body) throws Exception {
        List<NodeInfo> out = new ArrayList<>();
        JSONObject j = new JSONObject(body);
        JSONArray arr = j.optJSONArray("nodes");
        if (arr == null) arr = j.optJSONArray("peers");
        if (arr != null) {
            for (int i = 0; i < arr.length(); i++) {
                JSONObject o = arr.optJSONObject(i);
                if (o == null) continue;
                List<String> avail = new ArrayList<>();
                JSONArray pa = o.optJSONArray("available_postures");
                for (int k = 0; pa != null && k < pa.length(); k++) {
                    String pv = pa.optString(k, "").trim();
                    if (!pv.isEmpty()) avail.add(pv);
                }
                out.add(new NodeInfo(
                        o.optString("id", ""),
                        o.optString("name", o.optString("label", o.optString("id", ""))),
                        o.optBoolean("online", false),
                        o.optString("posture", ""),
                        o.optString("llm_model", o.optString("model", "")),
                        o.optString("gpu", ""),
                        o.optDouble("free_gib", o.optDouble("mem_avail_gib", 0)),
                        avail));
            }
        }
        return out;
    }

    /** Fetch all known AitherMesh nodes: direct LAN/Tailscale hub first, then zero-QR Aitherium cloud relay. */
    List<NodeInfo> fetchNodes(String[] errOut) {
        List<NodeInfo> out = new ArrayList<>();
        if (!paired()) {
            if (errOut != null && errOut.length > 0) errOut[0] = "Sign in to Aitherium or pair a mesh hub first.";
            return out;
        }
        String lastErr = "No mesh hub answered.";
        if (directPaired()) {
            for (String hub : hubs()) {
                try {
                    Resp r = request("GET", hub + "/api/nodes", null, 4000, 8000);
                    if (r.code == 401 || r.code == 403) {
                        lastErr = "Token refused by " + hub + " (" + r.code + ").";
                        continue;
                    }
                    if (r.code != 200) {
                        lastErr = hub + " answered " + r.code;
                        continue;
                    }
                    out = parseNodes(r.body);
                    if (errOut != null && errOut.length > 0) errOut[0] = "";
                    return out;
                } catch (Exception e) {
                    lastErr = e.getClass().getSimpleName() + ": " + e.getMessage();
                }
            }
        }
        if (cloudSignedIn()) {
            try {
                Resp r = cloudRequest("GET", CLOUD_API + "/nodes", null, 6000, 15000);
                if (r.code == 200) {
                    out = parseNodes(r.body);
                    if (errOut != null && errOut.length > 0) errOut[0] = "";
                    return out;
                }
                lastErr = "Aitherium relay answered " + r.code;
            } catch (Exception e) {
                lastErr = e.getClass().getSimpleName() + ": " + e.getMessage();
            }
        }
        if (errOut != null && errOut.length > 0) errOut[0] = lastErr;
        return out;
    }

    /** Send a voice/text turn to the chosen AitherMesh node: direct mesh first, then zero-QR Aitherium cloud relay. */
    ChatReply chat(String text, String node, boolean speak) {
        ChatReply out = new ChatReply();
        if (!paired()) {
            out.error = "Sign in to Aitherium or pair AitherMesh in Settings.";
            return out;
        }
        String body = MeshRemote.chatBody(text, node, speak);
        String lastErr = "No mesh node answered.";
        if (directPaired()) {
            for (String hub : hubs()) {
                try {
                    Resp r = request("POST", hub + "/api/chat", body, 4000, 90000);
                    if (r.code == 401 || r.code == 403) {
                        lastErr = "Mesh token rejected (" + r.code + ").";
                        continue;
                    }
                    if (r.code != 200) {
                        lastErr = "Mesh node answered " + r.code;
                        continue;
                    }
                    JSONObject j = new JSONObject(r.body);
                    out.ok = true;
                    out.reply = j.optString("reply", "").trim();
                    out.node = j.optString("node", j.optString("target", node));
                    out.model = j.optString("model", "");
                    String b64 = j.optString("audio_b64", j.optString("audio_wav_b64", ""));
                    if (!b64.isEmpty()) {
                        try { out.audio = Base64.decode(b64, Base64.DEFAULT); } catch (Exception ignored) { /* text stays */ }
                    }
                    return out;
                } catch (Exception e) {
                    lastErr = e.getClass().getSimpleName() + (e.getMessage() == null ? "" : ": " + e.getMessage());
                }
            }
        }
        if (cloudSignedIn()) {
            try {
                Resp r = cloudRequest("POST", CLOUD_API + "/ask", body, 6000, 60000);
                if (r.code == 200) {
                    JSONObject j = new JSONObject(r.body);
                    out.ok = true;
                    out.reply = j.optString("reply", "").trim();
                    out.node = j.optString("target", j.optString("node", node));
                    out.model = j.optString("model", "");
                    String b64 = j.optString("audio_wav_b64", j.optString("audio_b64", ""));
                    if (!b64.isEmpty()) {
                        try { out.audio = Base64.decode(b64, Base64.DEFAULT); } catch (Exception ignored) { /* text stays */ }
                    }
                    return out;
                }
                lastErr = "Aitherium relay answered " + r.code;
            } catch (Exception e) {
                lastErr = e.getClass().getSimpleName() + (e.getMessage() == null ? "" : ": " + e.getMessage());
            }
        }
        out.error = lastErr;
        return out;
    }

    /** Switch model posture on an AitherMesh node: direct mesh first, then zero-QR Aitherium cloud relay. */
    PostureResult setPosture(String posture, String node) {
        PostureResult out = new PostureResult();
        out.posture = posture;
        out.node = node;
        if (!paired()) {
            out.detail = "Sign in to Aitherium or pair AitherMesh first.";
            return out;
        }
        String body = MeshRemote.postureBody(posture, node);
        if (body.isEmpty()) {
            out.detail = "Unknown posture: " + posture;
            return out;
        }
        String lastErr = "No mesh hub answered.";
        if (directPaired()) {
            for (String hub : hubs()) {
                try {
                    Resp r = request("POST", hub + "/api/posture", body, 4000, 60000);
                    if (r.code == 200) {
                        JSONObject j = new JSONObject(r.body);
                        out.ok = j.optBoolean("ok", true);
                        out.posture = j.optString("posture", posture);
                        out.node = j.optString("node", node);
                        out.detail = j.optString("message", j.optString("detail", out.posture + " applied on " + out.node));
                        return out;
                    }
                    lastErr = "Mesh answered " + r.code + ": " + r.body;
                } catch (Exception e) {
                    lastErr = e.getClass().getSimpleName() + ": " + e.getMessage();
                }
            }
        }
        if (cloudSignedIn()) {
            try {
                Resp r = cloudRequest("POST", CLOUD_API + "/posture", body, 6000, 65000);
                if (r.code == 200) {
                    JSONObject j = new JSONObject(r.body);
                    out.ok = j.optBoolean("ok", true);
                    out.posture = j.optString("posture", posture);
                    out.node = j.optString("node", node);
                    out.detail = j.optString("message", j.optString("detail", out.posture + " applied on " + out.node));
                    return out;
                }
                lastErr = "Aitherium relay answered " + r.code + ": " + r.body;
            } catch (Exception e) {
                lastErr = e.getClass().getSimpleName() + ": " + e.getMessage();
            }
        }
        out.detail = lastErr;
        return out;
    }

    /** Standard CA-verified HTTPS call to Aitherium cloud endpoints using AitherIdentity Bearer + WebView session cookie. */
    private Resp cloudRequest(String method, String urlStr, String jsonBody, int connMs, int readMs) throws Exception {
        URL u = new URL(urlStr);
        HttpsURLConnection c = (HttpsURLConnection) u.openConnection();
        c.setRequestMethod(method);
        c.setConnectTimeout(connMs);
        c.setReadTimeout(readMs);
        c.setInstanceFollowRedirects(false);
        String bearer = cloudBearer();
        if (!bearer.isEmpty()) c.setRequestProperty("Authorization", "Bearer " + bearer);
        String cookie = cloudCookie();
        if (!cookie.isEmpty()) c.setRequestProperty("Cookie", cookie);
        c.setRequestProperty("Origin",
                urlStr.startsWith(MeshThreadClient.CLOUD_ORIGIN) ? MeshThreadClient.CLOUD_ORIGIN : "https://aitherium.com");
        c.setRequestProperty("Accept", "application/json");
        try {
            if (jsonBody != null) {
                c.setDoOutput(true);
                c.setRequestProperty("Content-Type", "application/json");
                byte[] bytes = jsonBody.getBytes(StandardCharsets.UTF_8);
                c.setFixedLengthStreamingMode(bytes.length);
                try (OutputStream o = c.getOutputStream()) { o.write(bytes); }
            }
            int code = c.getResponseCode();
            InputStream in = code < 400 ? c.getInputStream() : c.getErrorStream();
            ByteArrayOutputStream buf = new ByteArrayOutputStream();
            if (in != null) {
                try (InputStream i = in) {
                    byte[] b = new byte[16384];
                    int n;
                    while ((n = i.read(b)) > 0) {
                        if (buf.size() + n > (16 << 20)) throw new IOException("relay reply too large");
                        buf.write(b, 0, n);
                    }
                }
            }
            return new Resp(code, buf.toString("UTF-8"));
        } finally {
            c.disconnect();
        }
    }

    private static final class Resp {
        final int code;
        final String body;
        Resp(int code, String body) { this.code = code; this.body = body; }
    }

    private Resp request(String method, String urlStr, String jsonBody, int connMs, int readMs) throws Exception {
        URL u = new URL(urlStr);
        if (!"https".equalsIgnoreCase(u.getProtocol()) || !MeshRemote.isPrivateMeshHost(u.getHost())) {
            throw new IOException("refused non-mesh host: " + u.getHost());
        }
        HttpsURLConnection c = (HttpsURLConnection) u.openConnection();
        c.setSSLSocketFactory(privateMeshSsl());
        c.setHostnameVerifier((host, session) -> MeshRemote.isPrivateMeshHost(host));
        c.setRequestMethod(method);
        c.setConnectTimeout(connMs);
        c.setReadTimeout(readMs);
        c.setInstanceFollowRedirects(false);
        c.setRequestProperty("Authorization", "Bearer " + token());
        c.setRequestProperty("Accept", "application/json");
        try {
            if (jsonBody != null) {
                c.setDoOutput(true);
                c.setRequestProperty("Content-Type", "application/json");
                byte[] bytes = jsonBody.getBytes(StandardCharsets.UTF_8);
                c.setFixedLengthStreamingMode(bytes.length);
                try (OutputStream o = c.getOutputStream()) { o.write(bytes); }
            }
            int code = c.getResponseCode();
            InputStream in = code < 400 ? c.getInputStream() : c.getErrorStream();
            ByteArrayOutputStream buf = new ByteArrayOutputStream();
            if (in != null) {
                try (InputStream i = in) {
                    byte[] b = new byte[16384];
                    int n;
                    while ((n = i.read(b)) > 0) {
                        if (buf.size() + n > (16 << 20)) throw new IOException("mesh reply too large");
                        buf.write(b, 0, n);
                    }
                }
            }
            return new Resp(code, buf.toString("UTF-8"));
        } finally {
            c.disconnect();
        }
    }

    /** Open a live awzeal-core Omni-Duplex WSS session against the first reachable private mesh hub. */
    OmniDuplex.Session openOmniDuplex(OmniDuplex.Listener listener) throws IOException {
        if (!directPaired()) {
            throw new IOException("Pair a direct AitherMesh hub token first for Omni-Duplex.");
        }
        Exception last = null;
        for (String hub : hubs()) {
            try {
                return OmniDuplex.Session.open(hub, token(), privateMeshSsl(), 6000, listener);
            } catch (Exception e) {
                last = e;
            }
        }
        throw new IOException("No AitherMesh Omni-Duplex hub answered"
                + (last != null && last.getMessage() != null ? ": " + last.getMessage() : ""));
    }

    /** Callback for live continuous mesh thread SSE events. */
    interface ThreadEventListener {
        void onTurn(MeshThreadClient.Turn turn, long seq);
        void onPill(MeshThreadClient.Pill pill, long seq);
        void onPresence(String activeSpeakerMode, String activeSpeakerDeviceId);
        default void onAlert(MeshThreadClient.Alert alert, long seq) {}
    }

    String deviceId() {
        String id = p.getString("mesh_device_id", "");
        if (id == null || id.isEmpty()) {
            id = "phone-" + Integer.toHexString((android.os.Build.MODEL + System.currentTimeMillis()).hashCode());
            p.edit().putString("mesh_device_id", id).apply();
        }
        return id;
    }

    /** Fetch the canonical continuous thread snapshot (`primary-<uid>`): direct AitherMesh hub first, then off-LAN https://app.aitherium.com/api/conversation/primary. */
    MeshThreadClient.Snapshot fetchPrimaryThread(int limit) {
        if (!paired()) return null;
        if (directPaired()) {
            for (String hub : hubs()) {
                try {
                    Resp r = request("GET", hub + "/api/thread/primary?limit=" + limit, null, 3500, 6000);
                    if (r.code == 200 && r.body != null && !r.body.isEmpty()) {
                        MeshThreadClient.Snapshot s = MeshThreadClient.parsePrimarySnapshot(r.body);
                        if (!s.sessionId.isEmpty()) return s;
                    }
                } catch (Exception ignored) {}
            }
        }
        if (cloudSignedIn()) {
            try {
                Resp r = cloudRequest("GET", MeshThreadClient.cloudPrimaryUrl(limit), null, 4500, 8000);
                if (r.code == 200 && r.body != null && !r.body.isEmpty()) {
                    MeshThreadClient.Snapshot s = MeshThreadClient.parsePrimarySnapshot(r.body);
                    if (!s.sessionId.isEmpty()) return s;
                }
            } catch (Exception ignored) {}
        }
        return null;
    }

    /** Heartbeat phone presence (focused / mic_live) for single active-speaker voice arbitration, with off-LAN cloud fallback. */
    void postPresence(String sessionId, boolean focused, boolean micLive, boolean interacted) {
        if (!paired()) return;
        String body = MeshThreadClient.buildPresenceBody(
                sessionId == null ? "" : sessionId,
                deviceId(), "phone", android.os.Build.MODEL, focused, micLive, interacted);
        if (directPaired()) {
            for (String hub : hubs()) {
                try {
                    Resp r = request("POST", hub + "/api/thread/presence", body, 2500, 4000);
                    if (r.code == 200) return;
                } catch (Exception ignored) {}
            }
        }
        if (cloudSignedIn()) {
            try { cloudRequest("POST", MeshThreadClient.cloudPresenceUrl(), body, 3500, 5000); }
            catch (Exception ignored) {}
        }
    }

    /** Append voice/text turns to the canonical continuous thread across the mesh. */
    void appendTurn(String sessionId, String userText, String assistantText, String modality, String source) {
        if (!paired() || sessionId == null || sessionId.isEmpty()) return;
        String body = MeshThreadClient.buildTurnAppendBody(
                sessionId, userText, assistantText, modality, "phone", android.os.Build.MODEL, source);
        if (directPaired()) {
            for (String hub : hubs()) {
                try {
                    Resp r = request("POST", hub + "/api/thread/append", body, 3000, 6000);
                    if (r.code == 200) return;
                } catch (Exception ignored) {}
            }
        }
        if (cloudSignedIn()) {
            try { cloudRequest("POST", "https://api.aitherium.com/conversation/append", body, 4000, 8000); }
            catch (Exception ignored) {}
        }
    }

    /** Detach an in-flight voice/chat task onto 5090/DGX Spark when hanging up or locking the phone, with off-LAN cloud fallback. */
    void detachErrand(String sessionId, String message, String targetNode, String modality) {
        if (!paired() || message == null || message.trim().isEmpty()) return;
        String body = MeshThreadClient.buildErrandBody(
                sessionId == null ? "" : sessionId,
                message.trim(),
                targetNode == null ? "" : targetNode,
                modality, true, deviceId(), "phone", android.os.Build.MODEL);
        if (directPaired()) {
            for (String hub : hubs()) {
                try {
                    Resp r = request("POST", hub + "/api/thread/errand", body, 3500, 8000);
                    if (r.code == 200) return;
                } catch (Exception ignored) {}
            }
        }
        if (cloudSignedIn()) {
            try { cloudRequest("POST", MeshThreadClient.cloudErrandUrl(), body, 4500, 8000); }
            catch (Exception ignored) {}
        }
    }

    /** Immediately close any open SSE stream (called in onPause to prevent duplicate streams). */
    void closeEventStream() {
        HttpURLConnection c = activeEventConn;
        activeEventConn = null;
        if (c != null) {
            try { c.disconnect(); } catch (Exception ignored) {}
        }
    }

    /** Stream live multi-device SSE events (turns, activity pills, alerts, presence): direct mesh first, then off-LAN https://app.aitherium.com/api/conversation/events. */
    void streamThreadEvents(String sessionId, long afterSeq, java.util.concurrent.atomic.AtomicBoolean running, ThreadEventListener listener) {
        if (!paired() || sessionId == null || sessionId.isEmpty() || listener == null) return;
        String devId = deviceId();
        String directQs = MeshThreadClient.directEventsQuery(sessionId, devId, afterSeq);
        List<String> urls = new ArrayList<>();
        if (directPaired()) {
            for (String hub : hubs()) urls.add(hub + "/api/thread/events" + directQs);
        }
        if (cloudSignedIn()) {
            urls.add(MeshThreadClient.cloudEventsUrl(sessionId, devId, afterSeq));
        }
        for (String urlStr : urls) {
            if (!running.get()) return;
            HttpURLConnection c = null;
            try {
                boolean isPrivate = urlStr.contains("/api/thread/events");
                if (isPrivate && !MeshRemote.isPrivateMeshHost(new URL(urlStr).getHost())) continue;
                c = (HttpURLConnection) new URL(urlStr).openConnection();
                activeEventConn = c;
                if (!running.get()) return;
                if (isPrivate && c instanceof HttpsURLConnection) {
                    HttpsURLConnection hc = (HttpsURLConnection) c;
                    hc.setSSLSocketFactory(privateMeshSsl());
                    hc.setHostnameVerifier((h, s) -> MeshRemote.isPrivateMeshHost(h));
                    hc.setRequestProperty("Authorization", "Bearer " + token());
                } else {
                    String bearer = cloudBearer();
                    if (!bearer.isEmpty()) c.setRequestProperty("Authorization", "Bearer " + bearer);
                    String cookie = cloudCookie();
                    if (!cookie.isEmpty()) c.setRequestProperty("Cookie", cookie);
                    c.setRequestProperty("Origin", MeshThreadClient.CLOUD_ORIGIN);
                }
                if (afterSeq > 0) c.setRequestProperty("Last-Event-ID", String.valueOf(afterSeq));
                c.setRequestMethod("GET");
                c.setConnectTimeout(4500);
                c.setReadTimeout(65000);
                c.setRequestProperty("Accept", "text/event-stream");
                if (c.getResponseCode() != 200) continue;
                try (java.io.BufferedReader br = new java.io.BufferedReader(
                        new java.io.InputStreamReader(c.getInputStream(), StandardCharsets.UTF_8))) {
                    String evName = "";
                    long evId = afterSeq;
                    String line;
                    while (running.get() && (line = br.readLine()) != null) {
                        if (line.isEmpty()) {
                            evName = "";
                            continue;
                        }
                        if (line.startsWith("id:")) {
                            try { evId = Long.parseLong(line.substring(3).trim()); } catch (NumberFormatException ignored) {}
                        } else if (line.startsWith("event:")) {
                            evName = line.substring(6).trim();
                        } else if (line.startsWith("data:")) {
                            String data = line.substring(5).trim();
                            MeshThreadClient.ThreadEvent ev = MeshThreadClient.parseSseEvent(evName, data, evId);
                            if (ev == null) continue;
                            if (!ev.activeSpeakerMode.isEmpty()) {
                                listener.onPresence(ev.activeSpeakerMode, ev.activeSpeakerDeviceId);
                            }
                            if (ev.turn != null) listener.onTurn(ev.turn, evId);
                            if (ev.pill != null) listener.onPill(ev.pill, evId);
                            if (ev.alert != null) listener.onAlert(ev.alert, evId);
                        }
                    }
                }
                return;
            } catch (Exception ignored) {
            } finally {
                if (activeEventConn == c) activeEventConn = null;
                if (c != null) {
                    try { c.disconnect(); } catch (Exception ignored) {}
                }
            }
        }
    }

    /** Self-signed TLS factory used ONLY for validated private mesh/LAN hosts (never public internet). */
    private static SSLSocketFactory privateMeshSsl() throws Exception {
        if (meshSsl != null) return meshSsl;
        synchronized (MeshClient.class) {
            if (meshSsl != null) return meshSsl;
            TrustManager[] tm = new TrustManager[] {
                new X509TrustManager() {
                    @Override public void checkClientTrusted(X509Certificate[] c, String a) {}
                    @Override public void checkServerTrusted(X509Certificate[] c, String a) {}
                    @Override public X509Certificate[] getAcceptedIssuers() { return new X509Certificate[0]; }
                }
            };
            SSLContext sc = SSLContext.getInstance("TLS");
            sc.init(null, tm, new SecureRandom());
            meshSsl = sc.getSocketFactory();
            return meshSsl;
        }
    }
}
