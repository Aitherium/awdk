package com.aitherium.aither;

import android.content.Context;
import android.content.SharedPreferences;
import android.util.Base64;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.BufferedReader;
import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.InputStreamReader;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.security.SecureRandom;
import java.security.cert.X509Certificate;
import java.util.ArrayList;
import java.util.List;
import java.util.concurrent.atomic.AtomicBoolean;

import javax.net.ssl.HttpsURLConnection;
import javax.net.ssl.SSLContext;
import javax.net.ssl.SSLSocketFactory;
import javax.net.ssl.TrustManager;
import javax.net.ssl.X509TrustManager;

/**
 * Direct AitherMesh client for the Wear OS watch app (shares MeshRemote.java via WEAR_SHARED).
 * Lets the watch target whichever nodes in the owner's fleet are currently online over
 * Tailscale/LAN when paired, and switch hardware-adaptive model postures from the wrist.
 * Unreachable hubs enter exponential cooldown and offline pinned targets auto-reroute.
 */
final class WearMesh {
    private static final String PREFS = "wear_mesh";
    static final String CLOUD_THREAD_API = MeshThreadClient.CLOUD_THREAD_BASE;
    private static volatile SSLSocketFactory meshSsl;
    private static volatile List<Node> lastNodes = new ArrayList<>();
    private volatile HttpURLConnection activeEventConn;

    static final String[][] TARGETS = {
        {"auto", "Mesh: Auto"},
        {"phone", "Phone (Local AI)"},
        {"cloud", "Cloud (anywhere)"},
        {"dgx-spark", "DGX Spark"},
        {"awnix0", "awnix0 (5070)"},
        {"pc", "PC 5090"},
        {"optiplex", "OptiPlex"},
    };

    /** Compact 1-tap target pills shown directly under the watch mic Orb. */
    static final String[][] QUICK_TARGETS = {
        {"auto", "Auto"},
        {"phone", "Phone"},
        {"cloud", "Cloud"},
    };

    static final class Node {
        final String id;
        final String name;
        final boolean online;
        final String posture;
        final String model;
        final List<String> availablePostures;

        Node(String id, String name, boolean online, String posture, String model) {
            this(id, name, online, posture, model, new ArrayList<>());
        }

        Node(String id, String name, boolean online, String posture, String model, List<String> availablePostures) {
            this.id = id;
            this.name = name;
            this.online = online;
            this.posture = posture;
            this.model = model;
            this.availablePostures = availablePostures != null ? availablePostures : new ArrayList<>();
        }

        MeshRemote.PeerSummary toPeerSummary() {
            return new MeshRemote.PeerSummary(id, name, online, posture, model, "", 0.0, availablePostures, "");
        }

        String line() {
            if (!online) return name + " · offline";
            return name + " · " + (posture.isEmpty() ? "online" : posture)
                    + (model.isEmpty() ? "" : " · " + model);
        }
    }

    static final class Reply {
        boolean ok;
        String reply = "";
        String node = "";
        String model = "";
        String error = "";
        byte[] audio;
    }

    private final Context ctx;
    private final SharedPreferences p;

    WearMesh(Context c) {
        ctx = c.getApplicationContext();
        p = ctx.getSharedPreferences(PREFS, Context.MODE_PRIVATE);
    }

    String hub() {
        return MeshRemote.normalizeHubUrl(p.getString("hub", MeshRemote.DEFAULT_PRIMARY_HUB));
    }

    String fallbackHub() {
        return MeshRemote.normalizeHubUrl(p.getString("fallback_hub", MeshRemote.DEFAULT_FALLBACK_HUB));
    }

    String token() {
        return p.getString("token", "");
    }

    boolean directPaired() {
        return !hub().isEmpty() && MeshRemote.validToken(token());
    }

    private String wearBearer() {
        try {
            return new WearApi(ctx).token();
        } catch (Throwable ignored) {
            return "";
        }
    }

    boolean cloudSignedIn() {
        return !wearBearer().isEmpty();
    }

    boolean paired() {
        return directPaired() || cloudSignedIn();
    }

    /** "auto" | "phone" | "cloud" | any valid discovered node id. */
    String target() {
        String t = p.getString("target", "auto");
        if ("auto".equals(t) || "phone".equals(t) || "cloud".equals(t) || MeshRemote.validNode(t)) return t;
        return "auto";
    }

    void setTarget(String t) {
        if ("auto".equals(t) || "phone".equals(t) || "cloud".equals(t) || MeshRemote.validNode(t)) {
            p.edit().putString("target", t).apply();
        }
    }

    String targetLabel() {
        String t = target();
        for (String[] row : TARGETS) if (row[0].equals(t)) return row[1];
        return MeshRemote.nodeLabel(t);
    }

    List<MeshRemote.PeerSummary> cachedPeerSummaries() {
        List<MeshRemote.PeerSummary> out = new ArrayList<>();
        for (Node n : lastNodes) out.add(n.toPeerSummary());
        return out;
    }

    private static String hubKey(String hub) {
        return Integer.toHexString(hub.hashCode());
    }

    private boolean isHubCoolingDown(String hub) {
        if (hub == null || hub.isEmpty()) return true;
        return MeshRemote.isCoolingDown(p.getLong("hub_cool_" + hubKey(hub), 0L), System.currentTimeMillis());
    }

    private void markHubFailed(String hub) {
        if (hub == null || hub.isEmpty()) return;
        String k = hubKey(hub);
        int fails = p.getInt("hub_fail_" + k, 0) + 1;
        long until = System.currentTimeMillis() + MeshRemote.cooldownMs(fails);
        p.edit().putInt("hub_fail_" + k, fails).putLong("hub_cool_" + k, until).apply();
    }

    private void markHubOk(String hub) {
        if (hub == null || hub.isEmpty()) return;
        String k = hubKey(hub);
        if (p.getInt("hub_fail_" + k, 0) > 0 || p.getLong("hub_cool_" + k, 0L) > 0L) {
            p.edit().remove("hub_fail_" + k).remove("hub_cool_" + k).apply();
        }
    }

    void clearCooldowns() {
        SharedPreferences.Editor e = p.edit();
        for (String h : configuredHubs()) {
            String k = hubKey(h);
            e.remove("hub_fail_" + k).remove("hub_cool_" + k);
        }
        e.apply();
    }

    boolean save(String rawHub, String rawToken) {
        if (rawToken != null && (rawToken.trim().startsWith("https://") || rawToken.trim().startsWith("aither://"))) {
            MeshRemote.Pair pair = MeshRemote.parsePairUrl(rawToken);
            if (pair == null) return false;
            p.edit().putString("hub", pair.hub).putString("token", pair.token).apply();
            clearCooldowns();
            if ("cloud".equals(target())) setTarget("auto");
            return true;
        }
        String h = MeshRemote.normalizeHubUrl(rawHub);
        if (h.isEmpty() || !MeshRemote.validToken(rawToken)) return false;
        p.edit().putString("hub", h).putString("token", rawToken.trim()).apply();
        clearCooldowns();
        if ("cloud".equals(target())) setTarget("auto");
        return true;
    }

    private List<String> configuredHubs() {
        List<String> list = new ArrayList<>();
        String h1 = hub(), h2 = fallbackHub();
        if (!h1.isEmpty()) list.add(h1);
        if (!h2.isEmpty() && !h2.equals(h1)) list.add(h2);
        return list;
    }

    private List<String> activeHubs() {
        List<String> out = new ArrayList<>();
        for (String h : configuredHubs()) {
            if (!isHubCoolingDown(h)) out.add(h);
        }
        return out;
    }

    private static List<Node> parseNodes(String body) throws Exception {
        List<Node> out = new ArrayList<>();
        JSONObject j = new JSONObject(body);
        JSONArray arr = j.optJSONArray("nodes");
        if (arr == null) arr = j.optJSONArray("peers");
        for (int i = 0; arr != null && i < arr.length(); i++) {
            JSONObject o = arr.optJSONObject(i);
            if (o == null) continue;
            String id = o.optString("id", o.optString("node_id", ""));
            if (id.isEmpty()) continue;
            List<String> avail = new ArrayList<>();
            JSONArray pa = o.optJSONArray("available_postures");
            for (int k = 0; pa != null && k < pa.length(); k++) {
                String pv = pa.optString(k, "").trim();
                if (!pv.isEmpty()) avail.add(pv);
            }
            String st = o.optString("status", "").toLowerCase(java.util.Locale.ROOT);
            boolean online = o.optBoolean("online", false) || "online".equals(st) || "ready".equals(st) || "active".equals(st);
            out.add(new Node(id, o.optString("name", o.optString("label", o.optString("hostname", id))),
                    online, o.optString("posture", o.optString("model_posture", "")),
                    o.optString("llm_model", o.optString("active_model", o.optString("model", ""))), avail));
        }
        return out;
    }

    private void cacheAndHealTarget(List<Node> fresh) {
        if (fresh == null) return;
        lastNodes = new ArrayList<>(fresh);
        String cur = target();
        if (!"phone".equals(cur) && !"cloud".equals(cur) && !"auto".equals(cur)) {
            if (MeshRemote.resolveTarget(cur, "", cachedPeerSummaries()).rerouted) {
                setTarget("auto");
            }
        }
    }

    List<Node> nodes(String[] errOut) {
        List<Node> out = new ArrayList<>();
        if (!paired()) {
            if (errOut != null && errOut.length > 0) errOut[0] = "Sign in on watch or pair a mesh token first.";
            return out;
        }
        String last = "No mesh hub answered.";
        if (directPaired()) {
            for (String h : activeHubs()) {
                try {
                    Resp r = call("GET", h + "/api/nodes", null, 3000, 6000);
                    if (r.code != 200) {
                        last = "Hub answered " + r.code;
                        if (r.code >= 500) markHubFailed(h);
                        continue;
                    }
                    markHubOk(h);
                    out = parseNodes(r.body);
                    cacheAndHealTarget(out);
                    if (errOut != null && errOut.length > 0) errOut[0] = "";
                    return out;
                } catch (Exception e) {
                    markHubFailed(h);
                    last = e.getClass().getSimpleName();
                }
            }
        }
        if (cloudSignedIn()) {
            try {
                Resp r = cloudCall("GET", WearApi.API + "/api/ecosystem/voice-remote/nodes", null, 6000, 15000);
                if (r.code == 200) {
                    out = parseNodes(r.body);
                    if (!out.isEmpty()) {
                        cacheAndHealTarget(out);
                        if (errOut != null && errOut.length > 0) errOut[0] = "";
                        return out;
                    }
                } else {
                    last = "Relay answered " + r.code;
                }
            } catch (Exception e) {
                last = e.getClass().getSimpleName();
            }
            try {
                Resp r = cloudCall("GET", "https://idp.aitherium.com/v1/nodes", null, 6000, 12000);
                if (r.code == 200 && r.body != null && !r.body.isEmpty()) {
                    for (MeshRemote.PeerSummary ps : MeshRemote.parseIdentityNodes(r.body)) {
                        out.add(new Node(ps.id, ps.name, ps.online, ps.posture, ps.model, ps.availablePostures));
                    }
                    cacheAndHealTarget(out);
                    if (errOut != null && errOut.length > 0) errOut[0] = "";
                    return out;
                }
            } catch (Exception ignored) {}
        }
        if (errOut != null && errOut.length > 0) errOut[0] = last;
        return out;
    }

    String phoneHost() {
        return p.getString("phone_host", "");
    }

    String phoneToken() {
        return p.getString("phone_token", "");
    }

    boolean phonePaired() {
        return validPrivateIp(phoneHost()) && !phoneToken().isEmpty();
    }

    boolean savePhone(String rawHost, String rawToken) {
        String h = rawHost == null ? "" : rawHost.trim().replaceFirst("^https?://", "").replaceFirst(":\\d+.*$", "").replaceFirst("/.*$", "");
        String t = rawToken == null ? "" : rawToken.trim();
        if (!validPrivateIp(h) || t.length() < 8) return false;
        p.edit().putString("phone_host", h).putString("phone_token", t).apply();
        return true;
    }

    private static boolean validPrivateIp(String h) {
        if (h == null || h.isEmpty()) return false;
        return h.startsWith("192.168.") || h.startsWith("10.")
                || h.matches("^172\\.(1[6-9]|2[0-9]|3[0-1])\\..*")
                || h.matches("^100\\.(6[4-9]|[7-9][0-9]|1[0-1][0-9]|12[0-7])\\..*");
    }

    /** Direct Watch -> paired Phone LocalProxy (:8486) over raw Socket (respects cleartextTrafficPermitted=false). */
    private Reply chatPhone(String text) {
        Reply out = new Reply();
        if (!phonePaired()) {
            out.error = "Pair your Phone Local AI IP + token in Mesh settings first.";
            return out;
        }
        try {
            JSONObject req = new JSONObject()
                    .put("model", "local")
                    .put("max_tokens", 160)
                    .put("messages", new JSONArray()
                            .put(new JSONObject().put("role", "system").put("content", "You are Aither on a watch. Reply in 1-2 short spoken sentences."))
                            .put(new JSONObject().put("role", "user").put("content", text)));
            byte[] bodyBytes = req.toString().getBytes(StandardCharsets.UTF_8);
            try (java.net.Socket sock = new java.net.Socket()) {
                sock.connect(new java.net.InetSocketAddress(phoneHost(), 8486), 4000);
                sock.setSoTimeout(30000);
                OutputStream os = sock.getOutputStream();
                String hdr = "POST /v1/chat/completions HTTP/1.1\r\n"
                        + "Host: " + phoneHost() + ":8486\r\n"
                        + "Authorization: Bearer " + phoneToken() + "\r\n"
                        + "Content-Type: application/json\r\n"
                        + "Content-Length: " + bodyBytes.length + "\r\n"
                        + "Connection: close\r\n\r\n";
                os.write(hdr.getBytes(StandardCharsets.US_ASCII));
                os.write(bodyBytes);
                os.flush();
                InputStream is = sock.getInputStream();
                ByteArrayOutputStream baos = new ByteArrayOutputStream();
                byte[] buf = new byte[4096];
                int n;
                while ((n = is.read(buf)) > 0) baos.write(buf, 0, n);
                String raw = baos.toString("UTF-8");
                int split = raw.indexOf("\r\n\r\n");
                String respBody = split >= 0 ? raw.substring(split + 4) : raw;
                JSONObject j = new JSONObject(respBody);
                JSONArray ch = j.optJSONArray("choices");
                if (ch != null && ch.length() > 0) {
                    JSONObject msg = ch.getJSONObject(0).optJSONObject("message");
                    out.reply = msg != null ? msg.optString("content", "").trim() : "";
                    out.ok = !out.reply.isEmpty();
                    out.node = "phone";
                    out.model = j.optString("model", "phone-local");
                    return out;
                }
                out.error = "Phone Local AI returned empty reply.";
            }
        } catch (Exception e) {
            out.error = "Phone Local AI unreachable (" + e.getClass().getSimpleName() + ").";
        }
        return out;
    }

    Reply chat(String text, String node, boolean speak) {
        if ("phone".equals(node)) return chatPhone(text);
        Reply out = new Reply();
        if (!paired()) { out.error = "Sign in on watch or pair mesh."; return out; }
        String effectiveNode = MeshRemote.resolveTarget(target(), node, cachedPeerSummaries()).target;
        String body = MeshRemote.chatBody(text, effectiveNode, speak);
        String last = "No mesh hub answered.";
        if (directPaired()) {
            for (String h : activeHubs()) {
                try {
                    Resp r = call("POST", h + "/api/chat", body, 3500, 60000);
                    if (r.code != 200) {
                        last = "Mesh answered " + r.code;
                        if (r.code >= 502) markHubFailed(h);
                        continue;
                    }
                    markHubOk(h);
                    JSONObject j = new JSONObject(r.body);
                    out.ok = true;
                    out.reply = j.optString("reply", "").trim();
                    out.node = j.optString("node", j.optString("target", effectiveNode));
                    out.model = j.optString("model", "");
                    String b64 = j.optString("audio_b64", j.optString("audio_wav_b64", ""));
                    if (!b64.isEmpty()) {
                        try { out.audio = Base64.decode(b64, Base64.DEFAULT); } catch (Exception ignored) {}
                    }
                    return out;
                } catch (Exception e) {
                    markHubFailed(h);
                    last = e.getClass().getSimpleName();
                }
            }
        }
        if (cloudSignedIn()) {
            try {
                Resp r = cloudCall("POST", WearApi.API + "/api/ecosystem/voice-remote/ask", body, 6000, 60000);
                if (r.code == 200) {
                    JSONObject j = new JSONObject(r.body);
                    out.ok = true;
                    out.reply = j.optString("reply", "").trim();
                    out.node = j.optString("target", j.optString("node", effectiveNode));
                    out.model = j.optString("model", "");
                    String b64 = j.optString("audio_wav_b64", j.optString("audio_b64", ""));
                    if (!b64.isEmpty()) {
                        try { out.audio = Base64.decode(b64, Base64.DEFAULT); } catch (Exception ignored) {}
                    }
                    return out;
                }
                last = "Relay answered " + r.code;
            } catch (Exception e) {
                last = e.getClass().getSimpleName();
            }
        }
        out.error = last;
        return out;
    }

    String setPosture(String posture, String node) {
        if (!paired()) return "Sign in on watch or pair mesh first.";
        List<MeshRemote.PeerSummary> peers = cachedPeerSummaries();
        String targetNode = MeshRemote.resolvePostureTarget(node, peers);
        String body = MeshRemote.postureBody(posture, targetNode, peers);
        if (body.isEmpty()) return "Unknown posture.";
        String last = "No mesh hub answered.";
        if (directPaired()) {
            for (String h : activeHubs()) {
                try {
                    Resp r = call("POST", h + "/api/posture", body, 3500, 45000);
                    if (r.code == 200) {
                        markHubOk(h);
                        JSONObject j = new JSONObject(r.body);
                        return j.optString("message", j.optString("detail", posture + " applied"));
                    }
                    if (r.code >= 502) markHubFailed(h);
                    last = "Mesh answered " + r.code;
                } catch (Exception e) {
                    markHubFailed(h);
                    last = e.getClass().getSimpleName();
                }
            }
        }
        if (cloudSignedIn()) {
            try {
                Resp r = cloudCall("POST", WearApi.API + "/api/ecosystem/voice-remote/posture", body, 6000, 65000);
                if (r.code == 200) {
                    JSONObject j = new JSONObject(r.body);
                    return j.optString("message", j.optString("detail", posture + " applied"));
                }
                last = "Relay answered " + r.code;
            } catch (Exception e) {
                last = e.getClass().getSimpleName();
            }
        }
        return last;
    }

    private Resp cloudCall(String method, String urlStr, String jsonBody, int connMs, int readMs) throws Exception {
        URL u = new URL(urlStr);
        HttpsURLConnection c = (HttpsURLConnection) u.openConnection();
        c.setRequestMethod(method);
        c.setConnectTimeout(connMs);
        c.setReadTimeout(readMs);
        c.setInstanceFollowRedirects(false);
        c.setRequestProperty("Authorization", "Bearer " + wearBearer());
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
                        if (buf.size() + n > (12 << 20)) throw new IOException("too large");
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

    private Resp call(String method, String urlStr, String jsonBody, int connMs, int readMs) throws Exception {
        URL u = new URL(urlStr);
        if (!"https".equalsIgnoreCase(u.getProtocol()) || !MeshRemote.isPrivateMeshHost(u.getHost())) {
            throw new IOException("refused non-mesh host");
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
                        if (buf.size() + n > (12 << 20)) throw new IOException("too large");
                        buf.write(b, 0, n);
                    }
                }
            }
            return new Resp(code, buf.toString("UTF-8"));
        } finally {
            c.disconnect();
        }
    }

    /** Live continuous mesh thread SSE callbacks for the Wear OS watch. */
    interface ThreadEventListener {
        void onTurn(MeshThreadClient.Turn turn, long seq);
        void onPill(MeshThreadClient.Pill pill, long seq);
        void onAlert(MeshThreadClient.Alert alert, long seq);
        void onPresence(String activeSpeakerMode, String activeSpeakerDeviceId);
    }

    String deviceId() {
        String id = p.getString("mesh_device_id", "");
        if (id == null || id.isEmpty()) {
            String model = android.os.Build.MODEL == null ? ""
                    : android.os.Build.MODEL.replaceAll("[^A-Za-z0-9_-]", "");
            id = "watch-" + (model.isEmpty() ? "wear" : model);
            p.edit().putString("mesh_device_id", id).apply();
        }
        return id;
    }

    /** Fetch canonical continuous thread snapshot (`primary-<uid>`): active mesh hub first, then off-LAN cloud. */
    MeshThreadClient.Snapshot fetchPrimaryThread(int limit) {
        if (!paired()) return null;
        if (directPaired()) {
            for (String h : activeHubs()) {
                try {
                    Resp r = call("GET", h + "/api/thread/primary?limit=" + limit, null, 3000, 5000);
                    if (r.code == 200 && r.body != null && !r.body.isEmpty()) {
                        markHubOk(h);
                        MeshThreadClient.Snapshot s = MeshThreadClient.parsePrimarySnapshot(r.body);
                        if (!s.sessionId.isEmpty()) return s;
                    } else if (r.code >= 502) {
                        markHubFailed(h);
                    }
                } catch (Exception ignored) {
                    markHubFailed(h);
                }
            }
        }
        if (cloudSignedIn()) {
            try {
                Resp r = cloudCall("GET", MeshThreadClient.cloudPrimaryUrl(limit), null, 4500, 8000);
                if (r.code == 200 && r.body != null && !r.body.isEmpty()) {
                    MeshThreadClient.Snapshot s = MeshThreadClient.parsePrimarySnapshot(r.body);
                    if (!s.sessionId.isEmpty()) return s;
                }
            } catch (Exception ignored) {}
        }
        return null;
    }

    /** Heartbeat watch presence for voice arbitration: active mesh hub first, then off-LAN cloud. */
    void postPresence(String sessionId, boolean focused, boolean micLive) {
        if (!paired()) return;
        String body = MeshThreadClient.buildPresenceBody(
                sessionId == null ? "" : sessionId, deviceId(), "watch", "Wear Watch", focused, micLive, focused || micLive);
        if (directPaired()) {
            for (String h : activeHubs()) {
                try {
                    Resp r = call("POST", h + "/api/thread/presence", body, 2500, 4000);
                    if (r.code == 200) {
                        markHubOk(h);
                        return;
                    }
                } catch (Exception ignored) {
                    markHubFailed(h);
                }
            }
        }
        if (cloudSignedIn()) {
            try { cloudCall("POST", MeshThreadClient.cloudPresenceUrl(), body, 3500, 5000); }
            catch (Exception ignored) {}
        }
    }

    /** Detach an in-flight watch voice request onto an online mesh node when the user lowers their wrist. */
    void detachErrand(String sessionId, String message, String targetNode, String modality) {
        if (!paired() || message == null || message.trim().isEmpty()) return;
        String resolvedNode = MeshRemote.resolveTarget(target(), targetNode, cachedPeerSummaries()).target;
        String body = MeshThreadClient.buildErrandBody(
                sessionId == null ? "" : sessionId,
                message.trim(),
                resolvedNode == null ? "" : resolvedNode,
                modality, true, deviceId(), "watch", "Wear Watch");
        if (directPaired()) {
            for (String h : activeHubs()) {
                try {
                    Resp r = call("POST", h + "/api/thread/errand", body, 3000, 7000);
                    if (r.code == 200) {
                        markHubOk(h);
                        return;
                    }
                } catch (Exception ignored) {
                    markHubFailed(h);
                }
            }
        }
        if (cloudSignedIn()) {
            try { cloudCall("POST", MeshThreadClient.cloudErrandUrl(), body, 4500, 8000); }
            catch (Exception ignored) {}
        }
    }

    /** Immediately close any open SSE stream (called in onPause to save watch battery). */
    void closeEventStream() {
        HttpURLConnection c = activeEventConn;
        activeEventConn = null;
        if (c != null) {
            try { c.disconnect(); } catch (Exception ignored) {}
        }
    }

    /** Stream live multi-device SSE events (pills, briefings, nudges, errand_done, turns, presence). */
    boolean streamThreadEvents(String sessionId, long afterSeq, AtomicBoolean running, ThreadEventListener listener) {
        if (!paired() || sessionId == null || sessionId.isEmpty() || listener == null) return false;
        String devId = deviceId();
        String directQs = MeshThreadClient.directEventsQuery(sessionId, devId, afterSeq);
        List<String> urls = new ArrayList<>();
        if (directPaired()) {
            for (String h : activeHubs()) urls.add(h + "/api/thread/events" + directQs);
        }
        if (cloudSignedIn()) {
            urls.add(MeshThreadClient.cloudEventsUrl(sessionId, devId, afterSeq));
        }
        for (String urlStr : urls) {
            if (!running.get()) return false;
            HttpURLConnection c = null;
            boolean isPrivate = urlStr.contains("/api/thread/events");
            String hubOrigin = isPrivate ? urlStr.substring(0, urlStr.indexOf("/api/thread/events")) : "";
            try {
                if (isPrivate && !MeshRemote.isPrivateMeshHost(new URL(urlStr).getHost())) continue;
                c = (HttpURLConnection) new URL(urlStr).openConnection();
                activeEventConn = c;
                if (!running.get()) return false;
                if (isPrivate && c instanceof HttpsURLConnection) {
                    HttpsURLConnection hc = (HttpsURLConnection) c;
                    hc.setSSLSocketFactory(privateMeshSsl());
                    hc.setHostnameVerifier((h, s) -> MeshRemote.isPrivateMeshHost(h));
                    hc.setRequestProperty("Authorization", "Bearer " + token());
                } else {
                    c.setRequestProperty("Authorization", "Bearer " + wearBearer());
                    c.setRequestProperty("Origin", MeshThreadClient.CLOUD_ORIGIN);
                }
                if (afterSeq > 0) c.setRequestProperty("Last-Event-ID", String.valueOf(afterSeq));
                c.setRequestMethod("GET");
                c.setConnectTimeout(4000);
                c.setReadTimeout(45000);
                c.setRequestProperty("Accept", "text/event-stream");
                if (c.getResponseCode() != 200) {
                    if (isPrivate) markHubFailed(hubOrigin);
                    continue;
                }
                if (isPrivate) markHubOk(hubOrigin);
                try (BufferedReader br = new BufferedReader(
                        new InputStreamReader(c.getInputStream(), StandardCharsets.UTF_8))) {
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
                return true;
            } catch (Exception ignored) {
                if (isPrivate) markHubFailed(hubOrigin);
            } finally {
                if (activeEventConn == c) activeEventConn = null;
                if (c != null) {
                    try { c.disconnect(); } catch (Exception ignored) {}
                }
            }
        }
        return false;
    }

    /** Open a live awzeal-core Omni-Duplex WSS session against the first reachable private mesh hub. */
    OmniDuplex.Session openOmniDuplex(OmniDuplex.Listener listener) throws IOException {
        if (!directPaired()) {
            throw new IOException("Pair a direct AitherMesh hub token first for Omni-Duplex.");
        }
        Exception last = null;
        for (String h : activeHubs()) {
            try {
                OmniDuplex.Session s = OmniDuplex.Session.open(h, token(), privateMeshSsl(), 5000, listener);
                markHubOk(h);
                return s;
            } catch (Exception e) {
                markHubFailed(h);
                last = e;
            }
        }
        throw new IOException("No AitherMesh Omni-Duplex hub answered"
                + (last != null && last.getMessage() != null ? ": " + last.getMessage() : " (direct hubs cooling down)"));
    }

    private static SSLSocketFactory privateMeshSsl() throws Exception {
        if (meshSsl != null) return meshSsl;
        synchronized (WearMesh.class) {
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
