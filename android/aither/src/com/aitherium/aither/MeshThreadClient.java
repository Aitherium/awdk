package com.aitherium.aither;

import java.net.URLEncoder;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.List;
import java.util.Locale;

/**
 * Pure-Java continuous mesh thread protocol helpers shared between the Android phone app
 * (awdk/android/aither) and Wear OS watch app (awdk/android/aither-wear via build.py
 * WEAR_SHARED). Zero android.* or third-party imports so MeshThreadClientCheck runs on
 * a plain desktop JVM with `javac --release 11`.
 *
 * Covers:
 * - Canonical off-LAN cloud endpoints (`https://app.aitherium.com/api/conversation/*`) and
 *   WebView cookie bearer extraction (`aither_auth_token`).
 * - Parsing `/conversation/primary`, `/api/conversation/primary`, and `/api/thread/primary`
 *   snapshots (session_id, latest_seq, recent messages, active activity pills, active speaker).
 * - Parsing live SSE frames (`thread_turn`, `thread_activity`, `thread_briefing`,
 *   `thread_nudge`, `errand_done`, `device_presence`).
 * - Building JSON payloads for presence heartbeats, turn appends, and call-detach errands.
 * - Deterministic client-side active-speaker arbitration (`shouldSpeakHere`) and pause-detach guard.
 */
final class MeshThreadClient {
    static final String CLOUD_ORIGIN = "https://app.aitherium.com";
    static final String CLOUD_THREAD_BASE = CLOUD_ORIGIN + "/api/conversation";

    private MeshThreadClient() {}

    static String urlEncode(String s) {
        if (s == null || s.isEmpty()) return "";
        try {
            return URLEncoder.encode(s, StandardCharsets.UTF_8.name()).replace("+", "%20");
        } catch (Exception ignored) {
            return s;
        }
    }

    static String cloudPrimaryUrl(int limit) {
        return CLOUD_THREAD_BASE + "/primary?limit=" + Math.max(1, limit) + "&include_errands=true";
    }

    static String cloudPresenceUrl() {
        return CLOUD_THREAD_BASE + "/presence";
    }

    static String cloudErrandUrl() {
        return CLOUD_THREAD_BASE + "/errand";
    }

    static String cloudEventsUrl(String sessionId, String deviceId, long afterSeq) {
        return CLOUD_THREAD_BASE + "/events?session_id=" + urlEncode(sessionId)
                + "&device_id=" + urlEncode(deviceId)
                + "&after_seq=" + Math.max(0L, afterSeq);
    }

    static String directEventsQuery(String sessionId, String deviceId, long afterSeq) {
        return "?session_id=" + urlEncode(sessionId)
                + "&device_id=" + urlEncode(deviceId)
                + "&after_seq=" + Math.max(0L, afterSeq);
    }

    /** Extract a named cookie value (e.g. {@code aither_auth_token}) from a Cookie header string. */
    static String extractCookieToken(String cookieHeader, String cookieName) {
        if (cookieHeader == null || cookieHeader.isEmpty() || cookieName == null || cookieName.isEmpty()) {
            return "";
        }
        String prefix = cookieName + "=";
        for (String part : cookieHeader.split(";")) {
            String trimmed = part.trim();
            if (trimmed.startsWith(prefix)) {
                String val = trimmed.substring(prefix.length()).trim();
                if (!val.isEmpty()) return val;
            }
        }
        return "";
    }

    static final class Turn {
        final String id;
        final String role;
        final String content;
        final String modality;
        final String originLabel;
        final long seq;

        Turn(String id, String role, String content, String modality, String originLabel, long seq) {
            this.id = id == null ? "" : id;
            this.role = role == null ? "assistant" : role;
            this.content = content == null ? "" : content;
            this.modality = modality == null || modality.isEmpty() ? "text" : modality;
            this.originLabel = originLabel == null ? "" : originLabel;
            this.seq = seq;
        }
    }

    static final class Pill {
        final String errandId;
        final String kind;
        final String label;
        final String state;
        final String targetNodeLabel;
        final String artifactUrl;

        Pill(String errandId, String kind, String label, String state, String targetNodeLabel, String artifactUrl) {
            this.errandId = errandId == null ? "" : errandId;
            this.kind = kind == null ? "general" : kind;
            this.label = label == null ? "" : label;
            this.state = state == null ? "running" : state;
            this.targetNodeLabel = targetNodeLabel == null ? "" : targetNodeLabel;
            this.artifactUrl = artifactUrl == null ? "" : artifactUrl;
        }

        String displayLine() {
            String glyph;
            if ("done".equals(state)) glyph = "✓";
            else if ("failed".equals(state)) glyph = "!";
            else if ("cancelled".equals(state)) glyph = "✕";
            else if ("needs_approval".equals(state)) glyph = "?";
            else glyph = "⚡";
            String base = glyph + " " + (label.isEmpty() ? "Working" : label);
            if (!targetNodeLabel.isEmpty()
                    && !label.toLowerCase(Locale.ROOT).contains(targetNodeLabel.toLowerCase(Locale.ROOT))) {
                return base + " · " + targetNodeLabel;
            }
            return base;
        }
    }

    /** Proactive headline alert (`thread_briefing`, `thread_nudge`, or `errand_done`). */
    static final class Alert {
        final String kind;
        final String headline;
        final String detail;
        final boolean urgent;
        final String errandId;
        final String artifactUrl;

        Alert(String kind, String headline, String detail, boolean urgent, String errandId, String artifactUrl) {
            this.kind = kind == null ? "nudge" : kind;
            this.headline = headline == null ? "" : headline;
            this.detail = detail == null ? "" : detail;
            this.urgent = urgent;
            this.errandId = errandId == null ? "" : errandId;
            this.artifactUrl = artifactUrl == null ? "" : artifactUrl;
        }

        String displayLine() {
            if ("errand_done".equals(kind)) {
                return "✓ " + (headline.isEmpty() ? "Task finished" : headline);
            }
            if ("briefing".equals(kind)) {
                return "☀ " + (headline.isEmpty() ? "Morning briefing ready" : headline);
            }
            return (urgent ? "⚠ " : "● ") + (headline.isEmpty() ? "New heads up" : headline);
        }

        /** Gentle wrist vibration duration in milliseconds (0 = silent). */
        int hapticMs() {
            if ("nudge".equals(kind) && urgent) return 42;
            if ("errand_done".equals(kind)) return 28;
            if ("briefing".equals(kind)) return 20;
            return 18;
        }

        Pill toPill() {
            if ("errand_done".equals(kind)) {
                return new Pill(errandId, "general",
                        headline.isEmpty() ? "Task finished" : headline, "done", "", artifactUrl);
            }
            if ("briefing".equals(kind)) {
                return new Pill("", "calendar",
                        headline.isEmpty() ? "Morning briefing ready" : headline, "done", "", "");
            }
            return new Pill("", "mail",
                    headline.isEmpty() ? "New heads up" : headline,
                    urgent ? "needs_approval" : "done", "", artifactUrl);
        }
    }

    /** Parsed live SSE frame from `/api/thread/events` or `/api/conversation/events`. */
    static final class ThreadEvent {
        final String type;
        final long seq;
        final Turn turn;
        final Pill pill;
        final Alert alert;
        final String activeSpeakerMode;
        final String activeSpeakerDeviceId;

        ThreadEvent(String type, long seq, Turn turn, Pill pill, Alert alert,
                    String activeSpeakerMode, String activeSpeakerDeviceId) {
            this.type = type == null ? "" : type;
            this.seq = seq;
            this.turn = turn;
            this.pill = pill;
            this.alert = alert;
            this.activeSpeakerMode = activeSpeakerMode == null ? "" : activeSpeakerMode;
            this.activeSpeakerDeviceId = activeSpeakerDeviceId == null ? "" : activeSpeakerDeviceId;
        }
    }

    static final class Snapshot {
        final String sessionId;
        final long latestSeq;
        final String activeSpeakerMode;
        final String activeSpeakerDeviceId;
        final List<Turn> turns;
        final List<Pill> pills;

        Snapshot(String sessionId, long latestSeq, String activeSpeakerMode,
                 String activeSpeakerDeviceId, List<Turn> turns, List<Pill> pills) {
            this.sessionId = sessionId == null ? "" : sessionId;
            this.latestSeq = latestSeq;
            this.activeSpeakerMode = activeSpeakerMode == null ? "push" : activeSpeakerMode;
            this.activeSpeakerDeviceId = activeSpeakerDeviceId == null ? "" : activeSpeakerDeviceId;
            this.turns = turns != null ? turns : new ArrayList<>();
            this.pills = pills != null ? pills : new ArrayList<>();
        }
    }

    /** Client-side voice arbitration guard: true ONLY if this device is the selected speaker
     *  or if no arbitration decision was provided (offline/local-only fallback). */
    static boolean shouldSpeakHere(String activeSpeakerMode, String activeSpeakerDeviceId, String thisDeviceId) {
        if (activeSpeakerMode == null || activeSpeakerMode.isEmpty()) return true;
        if ("push".equals(activeSpeakerMode)) return false;
        if (activeSpeakerDeviceId == null || activeSpeakerDeviceId.isEmpty()) return true;
        return activeSpeakerDeviceId.equals(thisDeviceId);
    }

    /** True when lowering the wrist or pausing should hand off an in-flight voice request to a background errand. */
    static boolean shouldDetachOnPause(boolean inFlight, String prompt) {
        return inFlight && prompt != null && !prompt.trim().isEmpty();
    }

    static String jsonEscape(String s) {
        if (s == null) return "";
        StringBuilder sb = new StringBuilder(s.length() + 16);
        for (int i = 0; i < s.length(); i++) {
            char c = s.charAt(i);
            switch (c) {
                case '"': sb.append("\\\""); break;
                case '\\': sb.append("\\\\"); break;
                case '\n': sb.append("\\n"); break;
                case '\r': sb.append("\\r"); break;
                case '\t': sb.append("\\t"); break;
                default:
                    if (c < 0x20) sb.append(String.format(Locale.ROOT, "\\u%04x", (int) c));
                    else sb.append(c);
            }
        }
        return sb.toString();
    }

    static String buildPresenceBody(String sessionId, String deviceId, String kind, String label,
                                    boolean focused, boolean micLive, boolean interacted) {
        return "{\"session_id\":\"" + jsonEscape(sessionId)
                + "\",\"device_id\":\"" + jsonEscape(deviceId)
                + "\",\"node_id\":\"" + jsonEscape(kind)
                + "\",\"kind\":\"" + jsonEscape(kind)
                + "\",\"label\":\"" + jsonEscape(label)
                + "\",\"focused\":" + focused
                + ",\"mic_live\":" + micLive
                + ",\"audio_capable\":true"
                + ",\"interacted\":" + interacted + "}";
    }

    static String buildErrandBody(String sessionId, String message, String targetNode,
                                  String modality, boolean detach, String deviceId, String kind, String label) {
        return "{\"session_id\":\"" + jsonEscape(sessionId)
                + "\",\"message\":\"" + jsonEscape(message)
                + "\",\"target_node\":\"" + jsonEscape(targetNode)
                + "\",\"modality\":\"" + jsonEscape(modality == null || modality.isEmpty() ? "voice" : modality)
                + "\",\"detach\":" + detach
                + ",\"detached_from_voice\":" + detach
                + ",\"origin_device\":{\"kind\":\"" + jsonEscape(kind)
                + "\",\"label\":\"" + jsonEscape(label)
                + "\",\"device_id\":\"" + jsonEscape(deviceId) + "\"}}";
    }

    static String buildTurnAppendBody(String sessionId, String userText, String assistantText,
                                      String modality, String kind, String label, String source) {
        StringBuilder sb = new StringBuilder();
        sb.append("{\"session_id\":\"").append(jsonEscape(sessionId)).append("\",\"messages\":[");
        boolean first = true;
        if (userText != null && !userText.trim().isEmpty()) {
            sb.append("{\"role\":\"user\",\"content\":\"").append(jsonEscape(userText.trim()))
                    .append("\",\"modality\":\"").append(jsonEscape(modality))
                    .append("\",\"source\":\"").append(jsonEscape(source))
                    .append("\",\"origin_device\":{\"kind\":\"").append(jsonEscape(kind))
                    .append("\",\"label\":\"").append(jsonEscape(label)).append("\"}}");
            first = false;
        }
        if (assistantText != null && !assistantText.trim().isEmpty()) {
            if (!first) sb.append(',');
            sb.append("{\"role\":\"assistant\",\"content\":\"").append(jsonEscape(assistantText.trim()))
                    .append("\",\"agent_id\":\"aither\",\"modality\":\"").append(jsonEscape(modality))
                    .append("\",\"source\":\"").append(jsonEscape(source))
                    .append("\",\"origin_device\":{\"kind\":\"").append(jsonEscape(kind))
                    .append("\",\"label\":\"").append(jsonEscape(label)).append("\"}}");
        }
        sb.append("]}");
        return sb.toString();
    }

    /** Extract a JSON string value for key in a flat or nested JSON fragment (pure Java). */
    static String jsonStr(String json, String key) {
        if (json == null || key == null) return "";
        String needle = "\"" + key + "\"";
        int idx = 0;
        while ((idx = json.indexOf(needle, idx)) >= 0) {
            int p = idx + needle.length();
            while (p < json.length() && Character.isWhitespace(json.charAt(p))) p++;
            if (p >= json.length() || json.charAt(p) != ':') { idx = p; continue; }
            p++;
            while (p < json.length() && Character.isWhitespace(json.charAt(p))) p++;
            if (p >= json.length() || json.charAt(p) != '"') { idx = p; continue; }
            p++;
            StringBuilder out = new StringBuilder();
            while (p < json.length()) {
                char c = json.charAt(p++);
                if (c == '"') return out.toString();
                if (c == '\\' && p < json.length()) {
                    char n = json.charAt(p++);
                    switch (n) {
                        case '"': out.append('"'); break;
                        case '\\': out.append('\\'); break;
                        case '/': out.append('/'); break;
                        case 'n': out.append('\n'); break;
                        case 'r': out.append('\r'); break;
                        case 't': out.append('\t'); break;
                        case 'u':
                            if (p + 4 <= json.length()) {
                                try {
                                    out.append((char) Integer.parseInt(json.substring(p, p + 4), 16));
                                    p += 4;
                                } catch (NumberFormatException ignored) { /* keep */ }
                            }
                            break;
                        default: out.append(n);
                    }
                } else {
                    out.append(c);
                }
            }
            return out.toString();
        }
        return "";
    }

    static boolean jsonBool(String json, String key) {
        if (json == null || key == null) return false;
        String needle = "\"" + key + "\"";
        int idx = 0;
        while ((idx = json.indexOf(needle, idx)) >= 0) {
            int p = idx + needle.length();
            while (p < json.length() && Character.isWhitespace(json.charAt(p))) p++;
            if (p >= json.length() || json.charAt(p) != ':') { idx = p; continue; }
            p++;
            while (p < json.length() && Character.isWhitespace(json.charAt(p))) p++;
            if (json.startsWith("true", p)) return true;
            if (json.startsWith("false", p)) return false;
            idx = p;
        }
        return false;
    }

    static long jsonLong(String json, String key, long def) {
        if (json == null || key == null) return def;
        String needle = "\"" + key + "\"";
        int idx = 0;
        while ((idx = json.indexOf(needle, idx)) >= 0) {
            int p = idx + needle.length();
            while (p < json.length() && Character.isWhitespace(json.charAt(p))) p++;
            if (p >= json.length() || json.charAt(p) != ':') { idx = p; continue; }
            p++;
            while (p < json.length() && Character.isWhitespace(json.charAt(p))) p++;
            int start = p;
            if (p < json.length() && json.charAt(p) == '-') p++;
            while (p < json.length() && Character.isDigit(json.charAt(p))) p++;
            if (p > start) {
                try { return Long.parseLong(json.substring(start, p)); } catch (NumberFormatException ignored) {}
            }
            idx = p;
        }
        return def;
    }

    /** Extract top-level JSON object slice `{...}` for a named object key. */
    static String jsonObjectSlice(String json, String key) {
        if (json == null || key == null) return "";
        String needle = "\"" + key + "\"";
        int idx = json.indexOf(needle);
        if (idx < 0) return "";
        int p = json.indexOf('{', idx + needle.length());
        if (p < 0) return "";
        int depth = 0;
        boolean inStr = false;
        for (int i = p; i < json.length(); i++) {
            char c = json.charAt(i);
            if (inStr) {
                if (c == '\\') { i++; continue; }
                if (c == '"') inStr = false;
            } else {
                if (c == '"') inStr = true;
                else if (c == '{') depth++;
                else if (c == '}') {
                    depth--;
                    if (depth == 0) return json.substring(p, i + 1);
                }
            }
        }
        return "";
    }

    /** Split top-level `{...}` elements inside a named JSON array `"key":[...]`. */
    static List<String> jsonArrayObjects(String json, String key) {
        List<String> out = new ArrayList<>();
        if (json == null || key == null) return out;
        String needle = "\"" + key + "\"";
        int idx = json.indexOf(needle);
        if (idx < 0) return out;
        int arrStart = json.indexOf('[', idx + needle.length());
        if (arrStart < 0) return out;
        int depth = 0;
        int objStart = -1;
        boolean inStr = false;
        for (int i = arrStart + 1; i < json.length(); i++) {
            char c = json.charAt(i);
            if (inStr) {
                if (c == '\\') { i++; continue; }
                if (c == '"') inStr = false;
                continue;
            }
            if (c == '"') { inStr = true; continue; }
            if (c == ']' && depth == 0) break;
            if (c == '{') {
                if (depth == 0) objStart = i;
                depth++;
            } else if (c == '}') {
                depth--;
                if (depth == 0 && objStart >= 0) {
                    out.add(json.substring(objStart, i + 1));
                    objStart = -1;
                }
            }
        }
        return out;
    }

    static String firstLine(String s) {
        if (s == null || s.isEmpty()) return "";
        for (String raw : s.split("\\r?\\n")) {
            String line = raw.trim().replaceFirst("^[#*\\->\\s]+", "").trim();
            if (!line.isEmpty()) return line;
        }
        return "";
    }

    static String clip(String s, int maxChars) {
        if (s == null) return "";
        String t = s.trim();
        if (maxChars < 4 || t.length() <= maxChars) return t;
        return t.substring(0, maxChars - 1).trim() + "…";
    }

    static Pill parsePill(String json) {
        if (json == null || json.isEmpty()) return null;
        String label = jsonStr(json, "label");
        if (label.isEmpty()) return null;
        return new Pill(
                jsonStr(json, "errand_id"),
                jsonStr(json, "kind"),
                label,
                jsonStr(json, "state"),
                jsonStr(json, "target_node_label"),
                jsonStr(json, "artifact_url"));
    }

    static Turn parseTurn(String msgJson) {
        if (msgJson == null || msgJson.isEmpty()) return null;
        String content = jsonStr(msgJson, "content");
        if (content.isEmpty()) return null;
        String origin = jsonObjectSlice(msgJson, "origin_device");
        String originLabel = origin.isEmpty() ? "" : jsonStr(origin, "label");
        return new Turn(
                jsonStr(msgJson, "id"),
                jsonStr(msgJson, "role"),
                content,
                jsonStr(msgJson, "modality"),
                originLabel,
                jsonLong(msgJson, "seq", 0L));
    }

    /** Parse one SSE event frame into a typed {@link ThreadEvent}, or null if unrecognized. */
    static ThreadEvent parseSseEvent(String eventName, String data, long seq) {
        if (data == null || data.trim().isEmpty()) return null;
        String ev = eventName != null ? eventName.trim() : "";
        if (ev.isEmpty()) ev = jsonStr(data, "type");
        if (ev.isEmpty()) return null;

        String spkObj = jsonObjectSlice(data, "active_speaker");
        String spkMode = spkObj.isEmpty() ? "" : jsonStr(spkObj, "mode");
        String spkDev = spkObj.isEmpty() ? "" : jsonStr(spkObj, "device_id");

        if ("thread_turn".equals(ev)) {
            String msgObj = jsonObjectSlice(data, "message");
            Turn t = parseTurn(msgObj.isEmpty() ? data : msgObj);
            if (t == null) return null;
            return new ThreadEvent(ev, seq, t, null, null, spkMode, spkDev);
        }
        if ("thread_activity".equals(ev)) {
            Pill p = parsePill(data);
            if (p == null) return null;
            return new ThreadEvent(ev, seq, null, p, null, spkMode, spkDev);
        }
        if ("device_presence".equals(ev)) {
            if (spkMode.isEmpty() && spkDev.isEmpty()) return null;
            return new ThreadEvent(ev, seq, null, null, null, spkMode, spkDev);
        }
        if ("thread_briefing".equals(ev)) {
            String card = jsonObjectSlice(data, "card");
            String title = card.isEmpty() ? "" : jsonStr(card, "title");
            String md = jsonStr(data, "markdown");
            String headline = !title.isEmpty() ? title : firstLine(md);
            if (headline.isEmpty()) headline = "Morning briefing ready";
            Alert a = new Alert("briefing", headline, firstLine(md), false, "", "");
            return new ThreadEvent(ev, seq, null, a.toPill(), a, spkMode, spkDev);
        }
        if ("thread_nudge".equals(ev)) {
            String card = jsonObjectSlice(data, "card");
            String title = card.isEmpty() ? jsonStr(data, "title") : jsonStr(card, "title");
            String body = card.isEmpty() ? jsonStr(data, "markdown") : jsonStr(card, "body");
            if (body.isEmpty()) body = jsonStr(data, "markdown");
            String urg = (card.isEmpty() ? jsonStr(data, "urgency") : jsonStr(card, "urgency")).toLowerCase(Locale.ROOT);
            String sev = (card.isEmpty() ? jsonStr(data, "severity") : jsonStr(card, "severity")).toLowerCase(Locale.ROOT);
            boolean urgent = "urgent".equals(urg) || "high".equals(urg) || "critical".equals(urg)
                    || "urgent".equals(sev) || "high".equals(sev) || "critical".equals(sev)
                    || jsonBool(card.isEmpty() ? data : card, "urgent");
            String actionUrl = card.isEmpty() ? "" : jsonStr(card, "action_url");
            String headline = !title.isEmpty() ? title : firstLine(body);
            if (headline.isEmpty()) headline = "New heads up";
            Alert a = new Alert("nudge", headline, firstLine(body), urgent, "", actionUrl);
            return new ThreadEvent(ev, seq, null, a.toPill(), a, spkMode, spkDev);
        }
        if ("errand_done".equals(ev)) {
            String summary = jsonStr(data, "summary");
            String headline = firstLine(summary);
            if (headline.isEmpty()) headline = "Background task finished";
            String errandId = jsonStr(data, "errand_id");
            String artifactUrl = jsonStr(data, "artifact_url");
            Alert a = new Alert("errand_done", headline, summary, true, errandId, artifactUrl);
            return new ThreadEvent(ev, seq, null, a.toPill(), a, spkMode, spkDev);
        }
        return null;
    }

    static Snapshot parsePrimarySnapshot(String json) {
        String sid = jsonStr(json, "session_id");
        long latestSeq = jsonLong(json, "latest_seq", 0L);
        String spkObj = jsonObjectSlice(json, "active_speaker");
        String spkMode = spkObj.isEmpty() ? "" : jsonStr(spkObj, "mode");
        String spkDev = spkObj.isEmpty() ? "" : jsonStr(spkObj, "device_id");
        List<Turn> turns = new ArrayList<>();
        for (String mObj : jsonArrayObjects(json, "messages")) {
            Turn t = parseTurn(mObj);
            if (t != null) turns.add(t);
        }
        List<Pill> pills = new ArrayList<>();
        for (String eObj : jsonArrayObjects(json, "errands")) {
            List<String> ep = jsonArrayObjects(eObj, "pills");
            if (!ep.isEmpty()) {
                Pill last = parsePill(ep.get(ep.size() - 1));
                if (last != null) pills.add(last);
            }
        }
        return new Snapshot(sid, latestSeq, spkMode, spkDev, turns, pills);
    }

    /** Pick a single compact watch/phone badge from a primary thread snapshot. */
    static String compactBadge(Snapshot snap, int maxChars) {
        if (snap == null) return "";
        String badge = !snap.pills.isEmpty()
                ? snap.pills.get(0).displayLine()
                : (!snap.turns.isEmpty() ? "Mesh · " + firstLine(snap.turns.get(snap.turns.size() - 1).content) : "");
        return clip(badge, maxChars);
    }

    /** Format a compact conversation transcript from hydrated primary turns. */
    static String formatTranscript(List<Turn> turns, int maxTurns) {
        if (turns == null || turns.isEmpty()) return "";
        int start = Math.max(0, turns.size() - Math.max(1, maxTurns));
        StringBuilder sb = new StringBuilder();
        for (int i = start; i < turns.size(); i++) {
            Turn t = turns.get(i);
            if (sb.length() > 0) sb.append("\n\n");
            String who = "user".equals(t.role) ? "You" : "Aither";
            String tag = !t.originLabel.isEmpty() ? " [" + t.originLabel + "]" : "";
            sb.append(who).append(tag).append(": ").append(t.content);
        }
        return sb.toString();
    }
}
