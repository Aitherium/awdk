package com.aitherium.aither;

import java.util.ArrayList;
import java.util.Collections;
import java.util.List;

/**
 * The floating fairy's state, shared by the web OS fairy and this phone's overlay.
 *
 * Reads the SAME open-decisions snapshot ({@code GET /api/decisions?status=open}) and
 * running-sessions snapshot ({@code GET /api/decisions/sessions}) that the desktop
 * fairies and web OS read, so tapping the Android edge orb shows live Antigravity &
 * fleet sessions and answerable decision cards right over any app.
 *
 * Pure Java (no Android types) so a desktop JVM runs its tests
 * (awdk/android/aither/test/FairyOverlayStateCheck.java).
 */
public final class FairyOverlayState {
    public static final class OptionItem {
        public final String key;
        public final String label;

        public OptionItem(String key, String label) {
            this.key = key == null ? "" : key;
            this.label = (label == null || label.isEmpty()) ? this.key : label;
        }
    }

    public static final class DecisionItem {
        public final String id;
        public final String title;
        public final String summary;
        public final String urgency;
        public final String agent;
        public final String source;
        public final String host;
        public final List<OptionItem> options;

        public DecisionItem(String id, String title, String summary, String urgency,
                            String agent, List<OptionItem> options) {
            this(id, title, summary, urgency, agent, "", "", options);
        }

        public DecisionItem(String id, String title, String summary, String urgency,
                            String agent, String source, String host, List<OptionItem> options) {
            this.id = id == null ? "" : id;
            this.title = title == null ? "" : title;
            this.summary = summary == null ? "" : summary;
            this.urgency = urgency == null ? "normal" : urgency;
            this.agent = agent == null ? "" : agent;
            this.source = source == null ? "" : source;
            this.host = host == null ? "" : host;
            this.options = options == null
                    ? Collections.emptyList()
                    : Collections.unmodifiableList(new ArrayList<>(options));
        }

        public String originBadge() {
            StringBuilder sb = new StringBuilder();
            String s = !source.isEmpty() ? source : agent;
            if (!s.isEmpty()) sb.append(s);
            if (!host.isEmpty() && !s.toLowerCase(java.util.Locale.ROOT).contains(host.toLowerCase(java.util.Locale.ROOT))) {
                if (sb.length() > 0) sb.append(" · ");
                sb.append(host);
            }
            if (!id.isEmpty()) {
                if (sb.length() > 0) sb.append(" · ");
                sb.append(id);
            }
            return sb.toString();
        }

        public boolean isUrgent() {
            return "critical".equals(urgency) || "high".equals(urgency);
        }
    }

    public static final class SessionItem {
        public final String id;
        public final String title;
        public final String harness;
        public final String status;
        public final String detail;

        public SessionItem(String id, String title, String harness, String status, String detail) {
            this.id = id == null ? "" : id;
            this.title = title == null ? "" : title;
            this.harness = harness == null ? "" : harness;
            this.status = status == null ? "idle" : status;
            this.detail = detail == null ? "" : detail;
        }

        public boolean isWaiting() {
            String s = status.toLowerCase(java.util.Locale.ROOT);
            return s.contains("wait") || s.contains("block");
        }

        public boolean isWorking() {
            String s = status.toLowerCase(java.util.Locale.ROOT);
            return "working".equals(s) || "busy".equals(s) || "running".equals(s) || "active".equals(s);
        }
    }

    public static final class RolodexItem {
        public final String id;
        public final String title;
        public final String kind;
        public final String target;
        public final String deck;
        public final boolean favorite;

        public RolodexItem(String id, String title, String kind, String target, String deck, boolean favorite) {
            this.id = id == null ? "" : id;
            this.title = title == null ? "" : title;
            this.kind = "url".equals(kind) ? "url" : "app";
            this.target = target == null ? "" : target;
            this.deck = (deck == null || deck.isEmpty()) ? "Custom" : deck;
            this.favorite = favorite;
        }

        /** Safe launch URL for this phone: OS apps open in the AitherOS WebView, https URLs open directly. */
        public String launchUrl(String origin) {
            if ("app".equals(kind)) {
                return origin + "/?host=android-os&app=" + target;
            }
            if (target.startsWith("/") && !target.startsWith("//")) {
                return origin + target;
            }
            if (target.startsWith("https://")) {
                return target;
            }
            return origin + "/?host=android-os";
        }
    }

    public final int cards;
    public final boolean attention;
    public final boolean speaking;
    public final List<DecisionItem> items;
    public final List<SessionItem> sessions;
    public final List<RolodexItem> rolodex;

    public FairyOverlayState(int cards, boolean attention, boolean speaking) {
        this(cards, attention, speaking, Collections.emptyList(), Collections.emptyList(), Collections.emptyList());
    }

    public FairyOverlayState(int cards, boolean attention, boolean speaking,
                             List<DecisionItem> items, List<SessionItem> sessions) {
        this(cards, attention, speaking, items, sessions, Collections.emptyList());
    }

    public FairyOverlayState(int cards, boolean attention, boolean speaking,
                             List<DecisionItem> items, List<SessionItem> sessions,
                             List<RolodexItem> rolodex) {
        this.cards = Math.max(0, cards);
        this.attention = attention && this.cards > 0;
        this.speaking = speaking;
        this.items = items == null
                ? Collections.emptyList()
                : Collections.unmodifiableList(new ArrayList<>(items));
        this.sessions = sessions == null
                ? Collections.emptyList()
                : Collections.unmodifiableList(new ArrayList<>(sessions));
        this.rolodex = rolodex == null
                ? Collections.emptyList()
                : Collections.unmodifiableList(new ArrayList<>(rolodex));
    }

    public static FairyOverlayState empty() {
        return new FairyOverlayState(0, false, false);
    }

    public FairyOverlayState withCards(int cards, boolean attention) {
        return new FairyOverlayState(cards, attention, speaking, items, sessions, rolodex);
    }

    public FairyOverlayState withSpeaking(boolean speaking) {
        return new FairyOverlayState(cards, attention, speaking, items, sessions, rolodex);
    }

    public FairyOverlayState withSessions(List<SessionItem> nextSessions) {
        return new FairyOverlayState(cards, attention, speaking, items, nextSessions, rolodex);
    }

    public FairyOverlayState withRolodex(List<RolodexItem> nextRolodex) {
        return new FairyOverlayState(cards, attention, speaking, items, sessions, nextRolodex);
    }

    /** Count of sessions currently waiting on the owner or actively working. */
    public int activeSessionCount() {
        int n = 0;
        for (SessionItem s : sessions) {
            if (s.isWaiting() || s.isWorking()) n++;
        }
        return n;
    }

    /** True when any session is waiting on the owner's input/approval. */
    public boolean anySessionWaiting() {
        for (SessionItem s : sessions) {
            if (s.isWaiting()) return true;
        }
        return false;
    }

    /** What the floating fairy reads: the sprite, plus the count when cards wait. */
    public String label() {
        return cards > 0 ? "🧚 " + cards : "🧚";
    }

    /** Compact count badge for the luminous orb UI (empty when 0, "9+" above 9). */
    public String badgeText() {
        if (cards <= 0) return "";
        return cards > 9 ? "9+" : String.valueOf(cards);
    }

    /** The accessibility description; names the count and whether the person is needed. */
    public String description() {
        StringBuilder s = new StringBuilder("Aither fairy: tap to open Aither, drag to move");
        if (cards > 0) s.append(", ").append(cards).append(cards == 1 ? " card waiting" : " cards waiting");
        if (attention) s.append(", needs you");
        if (speaking) s.append(", speaking");
        return s.toString();
    }

    /**
     * Parse {@code GET /api/decisions?status=open} — keeps full card titles, summaries,
     * agents, and answer options for the floating overlay HUD.
     */
    public static FairyOverlayState parse(String json, boolean speaking) {
        int cards = 0;
        boolean attention = false;
        List<DecisionItem> items = new ArrayList<>();
        if (json != null) {
            String arr = arrayField(json, "decisions");
            if (arr != null) {
                String body = arr.substring(1, arr.length() - 1);
                for (String obj : topLevelObjects(body)) {
                    String status = field(obj, "status");
                    if (status == null || status.isEmpty() || status.equals("open")) {
                        cards++;
                        String urgency = field(obj, "urgency");
                        if ("critical".equals(urgency) || "high".equals(urgency)) attention = true;
                        if (items.size() < 12) {
                            String id = field(obj, "id");
                            String title = field(obj, "title");
                            String summary = field(obj, "summary");
                            String agent = field(obj, "agent");
                            String sourceName = "";
                            String hostName = field(obj, "host");
                            if (hostName == null || hostName.isEmpty()) hostName = field(obj, "node");
                            String srcObj = objectField(obj, "source");
                            if (srcObj != null) {
                                if (agent == null || agent.isEmpty()) agent = field(srcObj, "agent");
                                sourceName = field(srcObj, "service");
                                if (sourceName == null || sourceName.isEmpty()) sourceName = field(srcObj, "app");
                                if (sourceName == null || sourceName.isEmpty()) sourceName = field(srcObj, "name");
                                if (hostName == null || hostName.isEmpty()) hostName = field(srcObj, "host");
                                if (hostName == null || hostName.isEmpty()) hostName = field(srcObj, "node");
                            } else {
                                sourceName = field(obj, "source");
                            }
                            if (sourceName == null || sourceName.isEmpty()) sourceName = field(obj, "origin");
                            List<OptionItem> opts = parseOptions(obj);
                            items.add(new DecisionItem(
                                    id == null ? "" : id,
                                    title == null || title.isEmpty() ? "Decision waiting" : title,
                                    summary == null ? "" : summary,
                                    urgency == null ? "normal" : urgency,
                                    agent == null ? "" : agent,
                                    sourceName == null ? "" : sourceName,
                                    hostName == null ? "" : hostName,
                                    opts));
                        }
                    }
                }
            }
        }
        return new FairyOverlayState(cards, attention, speaking, items, Collections.emptyList());
    }

    private static List<OptionItem> parseOptions(String obj) {
        List<OptionItem> out = new ArrayList<>();
        String arr = arrayField(obj, "options");
        if (arr == null) return out;
        String body = arr.substring(1, arr.length() - 1);
        for (String optObj : topLevelObjects(body)) {
            String key = field(optObj, "key");
            String label = field(optObj, "label");
            if (key != null && !key.isEmpty()) {
                out.add(new OptionItem(key, label == null || label.isEmpty() ? key : label));
                if (out.size() >= 4) break;
            }
        }
        return out;
    }

    /**
     * Parse {@code GET /api/decisions/sessions} — active/recent Antigravity, Claude,
     * and awsh sessions, ordered with waiting first, then working, then recent idle.
     */
    public static List<SessionItem> parseSessions(String json) {
        List<SessionItem> waiting = new ArrayList<>();
        List<SessionItem> working = new ArrayList<>();
        List<SessionItem> idle = new ArrayList<>();
        if (json == null) return Collections.emptyList();
        String arr = arrayField(json, "sessions");
        if (arr == null) return Collections.emptyList();
        String body = arr.substring(1, arr.length() - 1);
        for (String obj : topLevelObjects(body)) {
            String id = field(obj, "id");
            if (id == null || id.isEmpty()) continue;
            String title = field(obj, "title");
            if (title == null || title.isEmpty()) title = field(obj, "name");
            if (title == null || title.isEmpty()) title = id.length() > 8 ? id.substring(0, 8) : id;
            String harness = field(obj, "harness_label");
            if (harness == null || harness.isEmpty()) harness = field(obj, "harness");
            if (harness == null) harness = "";
            String status = field(obj, "status");
            if (status == null || status.isEmpty()) status = "idle";
            String detail = field(obj, "waiting_for");
            if (detail == null || detail.isEmpty()) detail = field(obj, "last_activity_summary");
            if (detail == null || detail.isEmpty() || "(transcript not found)".equals(detail)) {
                detail = field(obj, "last_prompt");
            }
            if (detail == null) detail = "";
            SessionItem item = new SessionItem(id, title, harness, status, detail);
            if (item.isWaiting()) waiting.add(item);
            else if (item.isWorking()) working.add(item);
            else idle.add(item);
        }
        List<SessionItem> merged = new ArrayList<>();
        for (SessionItem s : waiting) { if (merged.size() < 10) merged.add(s); }
        for (SessionItem s : working) { if (merged.size() < 10) merged.add(s); }
        for (SessionItem s : idle)    { if (merged.size() < 10) merged.add(s); }
        return merged;
    }

    /** Parse favorites from {@code GET /api/settings/preferences} ({@code preferences.rolodex}). */
    public static List<RolodexItem> parseRolodex(String json) {
        if (json == null || json.isEmpty()) return defaultRolodex();
        String arr = arrayField(json, "rolodex");
        if (arr == null) {
            String prefs = objectField(json, "preferences");
            if (prefs != null) arr = arrayField(prefs, "rolodex");
        }
        if (arr == null) return defaultRolodex();
        List<String> objs = topLevelObjects(arr.substring(1, arr.length() - 1));
        List<RolodexItem> favs = new ArrayList<>();
        List<RolodexItem> rest = new ArrayList<>();
        for (String obj : objs) {
            String title = field(obj, "title");
            String target = field(obj, "target");
            if (title == null || title.isEmpty() || target == null || target.isEmpty()) continue;
            String kind = field(obj, "kind");
            String id = field(obj, "id");
            String deck = field(obj, "deck");
            boolean fav = boolField(obj, "favorite");
            RolodexItem item = new RolodexItem(id, title, kind, target, deck, fav);
            if (fav) favs.add(item);
            else rest.add(item);
        }
        List<RolodexItem> out = new ArrayList<>();
        for (RolodexItem r : favs) { if (out.size() < 12) out.add(r); }
        for (RolodexItem r : rest) { if (out.size() < 12) out.add(r); }
        return out.isEmpty() ? defaultRolodex() : out;
    }

    /** Fallback quick-launch deck when preferences.rolodex has not been customized yet. */
    public static List<RolodexItem> defaultRolodex() {
        List<RolodexItem> out = new ArrayList<>();
        out.add(new RolodexItem("rolodex", "Rolodex", "app", "rolodex", "Play", true));
        out.add(new RolodexItem("saga-studio", "Saga", "app", "saga", "Play", true));
        out.add(new RolodexItem("mediaforge", "Media Forge", "app", "mediaforge", "Create", true));
        out.add(new RolodexItem("world-studio", "World Studio", "url", "https://app.aitherium.com/studio?mode=world", "Create", true));
        out.add(new RolodexItem("swarm-board", "Swarm", "url", "https://app.aitherium.com/swarm", "Ops", true));
        return out;
    }

    /** Encode a string safely for a minimal JSON payload. */
    public static String jsonQuote(String raw) {
        String s = raw == null ? "" : raw;
        StringBuilder out = new StringBuilder(s.length() + 2);
        out.append('"');
        for (int i = 0; i < s.length(); i++) {
            char ch = s.charAt(i);
            if (ch == '"') out.append("\\\"");
            else if (ch == '\\') out.append("\\\\");
            else if (ch == '\n') out.append("\\n");
            else if (ch == '\r') out.append("\\r");
            else if (ch == '\t') out.append("\\t");
            else if (ch >= 0x20) out.append(ch);
        }
        out.append('"');
        return out.toString();
    }

    /** The top-level {@code {...}} spans of an array body, as raw text. */
    static List<String> topLevelObjects(String body) {
        List<String> out = new ArrayList<>();
        boolean inStr = false;
        for (int i = 0; i < body.length(); i++) {
            char ch = body.charAt(i);
            if (inStr) {
                if (ch == '\\') i++;
                else if (ch == '"') inStr = false;
                continue;
            }
            if (ch == '"') {
                inStr = true;
            } else if (ch == '{') {
                int c = matchEnd(body, i, '{', '}');
                if (c < 0) break;
                out.add(body.substring(i, c + 1));
                i = c;
            }
        }
        return out;
    }

    /** Index of the closer matching the opener at {@code open}, or -1. Skips quoted strings. */
    static int matchEnd(String s, int open, char openCh, char closeCh) {
        int depth = 0;
        boolean inStr = false;
        for (int i = open; i < s.length(); i++) {
            char ch = s.charAt(i);
            if (inStr) {
                if (ch == '\\') i++;
                else if (ch == '"') inStr = false;
                continue;
            }
            if (ch == '"') inStr = true;
            else if (ch == openCh) depth++;
            else if (ch == closeCh && --depth == 0) return i;
        }
        return -1;
    }

    /** The value span start (after ':') of top-level key {@code "name"} in {@code obj}, or -1. */
    private static int findTopLevelFieldValue(String obj, String name) {
        if (obj == null || name == null) return -1;
        int depth = 0;
        boolean inStr = false;
        for (int i = 0; i < obj.length(); i++) {
            char ch = obj.charAt(i);
            if (inStr) {
                if (ch == '\\') i++;
                else if (ch == '"') inStr = false;
                continue;
            }
            if (ch == '"') {
                if (depth == 1) {
                    StringBuilder key = new StringBuilder();
                    int j = i + 1;
                    boolean closed = false;
                    for (; j < obj.length(); j++) {
                        char c = obj.charAt(j);
                        if (c == '\\' && j + 1 < obj.length()) {
                            key.append(decodeEscape(obj.charAt(++j)));
                        } else if (c == '"') {
                            closed = true;
                            break;
                        } else {
                            key.append(c);
                        }
                    }
                    if (!closed) return -1;
                    int p = j + 1;
                    while (p < obj.length() && Character.isWhitespace(obj.charAt(p))) p++;
                    if (p < obj.length() && obj.charAt(p) == ':') {
                        p++;
                        while (p < obj.length() && Character.isWhitespace(obj.charAt(p))) p++;
                        if (name.equals(key.toString())) return p;
                    }
                    i = j;
                    continue;
                }
                inStr = true;
            } else if (ch == '{' || ch == '[') {
                depth++;
            } else if (ch == '}' || ch == ']') {
                depth--;
            }
        }
        return -1;
    }

    private static char decodeEscape(char n) {
        if (n == 'n') return '\n';
        if (n == 'r') return '\r';
        if (n == 't') return '\t';
        return n;
    }

    /** The raw JSON object value of top-level {@code "name"} in {@code obj}, or null. */
    static String objectField(String obj, String name) {
        int p = findTopLevelFieldValue(obj, name);
        if (p < 0 || p >= obj.length() || obj.charAt(p) != '{') return null;
        int end = matchEnd(obj, p, '{', '}');
        return end < 0 ? null : obj.substring(p, end + 1);
    }

    /** The raw JSON array value of top-level {@code "name"} in {@code obj}, or null. */
    static String arrayField(String obj, String name) {
        int p = findTopLevelFieldValue(obj, name);
        if (p < 0 || p >= obj.length() || obj.charAt(p) != '[') return null;
        int end = matchEnd(obj, p, '[', ']');
        return end < 0 ? null : obj.substring(p, end + 1);
    }

    /** The boolean value of top-level {@code "name"} in {@code obj}, or false if missing/not {@code true}. */
    static boolean boolField(String obj, String name) {
        int p = findTopLevelFieldValue(obj, name);
        if (p < 0 || p + 4 > obj.length() || !obj.startsWith("true", p)) return false;
        if (p + 4 == obj.length()) return true;
        char after = obj.charAt(p + 4);
        return after == ',' || after == '}' || after == ']' || Character.isWhitespace(after);
    }

    /** The string value of top-level {@code "name"} in {@code obj}, or null. */
    static String field(String obj, String name) {
        int p = findTopLevelFieldValue(obj, name);
        if (p < 0 || p >= obj.length() || obj.charAt(p) != '"') return null;
        StringBuilder v = new StringBuilder();
        for (int i = p + 1; i < obj.length(); i++) {
            char ch = obj.charAt(i);
            if (ch == '\\' && i + 1 < obj.length()) {
                v.append(decodeEscape(obj.charAt(++i)));
            } else if (ch == '"') {
                return v.toString();
            } else {
                v.append(ch);
            }
        }
        return null;
    }
}
