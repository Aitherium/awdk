package com.aitherium.aither;

import java.net.URI;
import java.net.URLDecoder;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.Collections;
import java.util.List;
import java.util.Locale;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

/**
 * Pure-Java rules for AitherMesh voice & posture routing, shared by both the phone app
 * (awdk/android/aither) and the Wear OS watch app (awdk/android/aither-wear, via build.py
 * WEAR_SHARED). No android.* imports so test/MeshRemoteCheck.java runs it on a desktop JVM.
 *
 * Security boundary:
 * - Only HTTPS URLs on private mesh/LAN hosts (Tailscale 100.64.0.0/10, RFC1918 LAN,
 *   .ts.net, .local) are accepted as mesh voice hubs; public hosts are refused so self-signed
 *   mesh TLS never weakens public internet / aitherium.com connections.
 * - No hardcoded private hub IPs are auto-dialed by default: direct hubs are opted into via
 *   pairing QR / manual entry, and unreachable hubs enter exponential cooldown instead of
 *   stalling every turn against an offline machine.
 * - Target nodes and model postures are validated against strict slug patterns.
 */
final class MeshRemote {
    /** Empty by default so unpaired/stale installs never silently dial an offline private IP. */
    static final String DEFAULT_PRIMARY_HUB = "";
    static final String DEFAULT_FALLBACK_HUB = "";

    /** Friendly display labels for well-known mesh node targets: {id, label}. */
    static final String[][] NODES = {
        {"auto", "Auto (mesh)"},
        {"dgx-spark", "DGX Spark"},
        {"pc", "PC 5090"},
        {"awnix0", "awnix0 (5070)"},
        {"optiplex", "OptiPlex"},
    };

    /**
     * Supported model postures on AitherMesh / awnix nodes: {id, label}.
     * Modern hardware-adaptive {@code awzeal-model-posture} presets come first,
     * followed by legacy fleet aliases for older hubs.
     */
    static final String[][] POSTURES = {
        {"auto", "Auto (hardware-adaptive)"},
        {"skydive-4b-omni", "AitherBits-4B v3 Omni"},
        {"aithercore-3b", "AitherCore-3B"},
        {"aithercore-3b-mixed", "AitherCore-3B Mixed"},
        {"aithercore-8b", "AitherCore-8B"},
        {"aithercore-14b-molora", "AitherCore-14B MoLoRA"},
        {"zeal-35b-128e-omni", "AitherZeal-35B 128E Omni"},
        {"awzeal-35b-5070", "AitherZeal-35B (5070)"},
        {"zeal-35b-engineer", "AitherZeal-35B Engineer"},
        {"aitherapex-552b", "AitherApex-552B"},
        {"media-orchestrator-4b", "Media Orchestrator 4B"},
        {"full-27b", "Bonsai 27B Full"},
        {"unified-192g-app", "Unified 192G"},
        {"mesh-only", "Mesh Only (0 VRAM)"},
        {"fleet-multi", "Fleet Multi"},
        {"heavy-moe", "Heavy MoE"},
        {"creator", "Creator"},
        {"quiet", "Quiet"},
    };

    /** Concise default posture choices shown when a node has not advertised its own list yet. */
    static final String[][] QUICK_POSTURES = {
        {"auto", "Auto (adaptive)"},
        {"skydive-4b-omni", "AitherBits-4B v3 Omni"},
        {"aithercore-8b", "AitherCore-8B"},
        {"aithercore-14b-molora", "AitherCore-14B MoLoRA"},
        {"zeal-35b-128e-omni", "AitherZeal-35B 128E Omni"},
        {"mesh-only", "Mesh Only"},
    };

    private static final Pattern TOKEN_RE = Pattern.compile("[A-Za-z0-9._-]{12,128}");
    private static final Pattern NODE_ID_RE = Pattern.compile("[a-z0-9][a-z0-9._-]{0,63}");
    private static final Pattern POSTURE_SLUG_RE = Pattern.compile("[a-z0-9][a-z0-9_-]{0,63}");

    private MeshRemote() {}

    /** Parsed QR / deep-link pairing parameters. */
    static final class Pair {
        final String hub;
        final String token;
        final String node;

        Pair(String hub, String token, String node) {
            this.hub = hub;
            this.token = token;
            this.node = node;
        }
    }

    /** Voice routing hint extracted from a spoken/typed prompt. */
    static final class IntentRoute {
        final String node;     // "" when unchanged
        final String posture;  // "" unless an explicit posture switch command
        final boolean meshRelevant;

        IntentRoute(String node, String posture, boolean meshRelevant) {
            this.node = node;
            this.posture = posture;
            this.meshRelevant = meshRelevant;
        }
    }

    /** Pure-Java snapshot of one discovered mesh peer (from hub, cloud relay, or Identity). */
    static final class PeerSummary {
        final String id;
        final String name;
        final boolean online;
        final String posture;
        final String model;
        final String gpu;
        final double freeGib;
        final List<String> availablePostures;
        final String hubUrl;

        PeerSummary(String id, String name, boolean online, String posture, String model,
                    String gpu, double freeGib, List<String> availablePostures, String hubUrl) {
            this.id = id == null ? "" : id.trim();
            this.name = (name == null || name.trim().isEmpty()) ? this.id : name.trim();
            this.online = online;
            this.posture = posture == null ? "" : posture.trim();
            this.model = model == null ? "" : model.trim();
            this.gpu = gpu == null ? "" : gpu.trim();
            this.freeGib = freeGib;
            this.availablePostures = availablePostures != null
                    ? Collections.unmodifiableList(new ArrayList<>(availablePostures))
                    : Collections.emptyList();
            this.hubUrl = hubUrl == null ? "" : normalizeHubUrl(hubUrl);
        }
    }

    /** Result of resolving a target node against currently live peers. */
    static final class TargetResolution {
        final String target;
        final boolean rerouted;
        final String reason;

        TargetResolution(String target, boolean rerouted, String reason) {
            this.target = target;
            this.rerouted = rerouted;
            this.reason = reason == null ? "" : reason;
        }
    }

    /** Exponential cooldown for unreachable direct hubs: 2m -> 5m -> 15m -> 30m cap. */
    static long cooldownMs(int consecutiveFailures) {
        if (consecutiveFailures <= 0) return 0L;
        if (consecutiveFailures == 1) return 2L * 60_000L;
        if (consecutiveFailures == 2) return 5L * 60_000L;
        if (consecutiveFailures == 3) return 15L * 60_000L;
        return 30L * 60_000L;
    }

    static boolean isCoolingDown(long cooldownUntilMs, long nowMs) {
        return cooldownUntilMs > nowMs;
    }

    /** True for well-known targets and any safe dynamic node identifier from mesh/Identity. */
    static boolean validNode(String id) {
        if (id == null) return false;
        String s = id.trim();
        if (s.isEmpty() || s.contains("..")) return false;
        return NODE_ID_RE.matcher(s).matches();
    }

    static String normalizeNode(String id, String fallback) {
        if (id == null) return fallback;
        String s = id.trim().toLowerCase(Locale.ROOT);
        if (s.isEmpty()) return fallback;
        if ("spark".equals(s) || "dgx".equals(s)) return "dgx-spark";
        if ("5090".equals(s) || "desktop".equals(s) || "rtx5090".equals(s)) return "pc";
        if ("5070".equals(s) || "rtx5070".equals(s) || "rtx5070-awnix0".equals(s) || "laptop".equals(s)) return "awnix0";
        if (validNode(s)) return s;
        return fallback;
    }

    static String nodeLabel(String id) {
        if (id == null || id.trim().isEmpty()) return "Auto (mesh)";
        String norm = id.trim().toLowerCase(Locale.ROOT);
        if ("phone".equals(norm)) return "This phone";
        if ("cloud".equals(norm)) return "Cloud (anywhere)";
        for (String[] n : NODES) if (n[0].equals(norm)) return n[1];
        return id.trim();
    }

    static boolean validPosture(String id) {
        if (id == null) return false;
        String s = id.trim().toLowerCase(Locale.ROOT);
        for (String[] p : POSTURES) if (p[0].equals(s)) return true;
        return false;
    }

    /** True for any safe dynamic posture slug advertised by a live node. */
    static boolean validDynamicPosture(String id) {
        if (id == null) return false;
        String s = id.trim().toLowerCase(Locale.ROOT);
        return !s.isEmpty() && POSTURE_SLUG_RE.matcher(s).matches();
    }

    static String postureLabel(String id) {
        if (id == null) return "";
        String s = id.trim().toLowerCase(Locale.ROOT);
        for (String[] p : POSTURES) if (p[0].equals(s)) return p[1];
        return id.trim();
    }

    static boolean validToken(String token) {
        return token != null && TOKEN_RE.matcher(token.trim()).matches();
    }

    /**
     * Resolve the live target node for a chat turn so an offline pinned node (e.g. a powered-off
     * 5090 PC) is never silently dialed when online peers exist.
     */
    static TargetResolution resolveTarget(String savedTarget, String intentNode, List<PeerSummary> peers) {
        String rawIntent = intentNode == null ? "" : intentNode.trim();
        String chosen = !rawIntent.isEmpty()
                ? normalizeNode(rawIntent, "auto")
                : normalizeNode(savedTarget, "auto");
        if ("phone".equals(chosen) || "cloud".equals(chosen)) {
            return new TargetResolution(chosen, false, "");
        }
        if (peers == null || peers.isEmpty()) {
            return new TargetResolution(chosen, false, "");
        }
        PeerSummary bestOnline = pickBestOnlinePeer(peers);
        if ("auto".equals(chosen)) {
            return new TargetResolution("auto", false, "");
        }
        PeerSummary matched = findPeer(peers, chosen);
        if (matched != null && matched.online) {
            return new TargetResolution(matched.id, false, "");
        }
        if (matched != null && !matched.online) {
            if (bestOnline != null) {
                return new TargetResolution(
                        bestOnline.id,
                        true,
                        matched.name + " is offline; rerouted to " + bestOnline.name);
            }
            return new TargetResolution(
                    "auto",
                    true,
                    matched.name + " is offline; falling back to auto/cloud");
        }
        // Saved target is not even present in the owner's live fleet anymore.
        if (rawIntent.isEmpty() && bestOnline != null) {
            return new TargetResolution(
                    bestOnline.id,
                    true,
                    nodeLabel(chosen) + " not in fleet; rerouted to " + bestOnline.name);
        }
        return new TargetResolution(chosen, false, "");
    }

    /** Resolve the node that should receive a posture switch (never hardcodes a dead node). */
    static String resolvePostureTarget(String savedTarget, List<PeerSummary> peers) {
        String norm = normalizeNode(savedTarget, "auto");
        boolean concrete = !norm.isEmpty() && !"auto".equals(norm) && !"phone".equals(norm) && !"cloud".equals(norm);
        if (peers != null && !peers.isEmpty()) {
            if (concrete) {
                PeerSummary matched = findPeer(peers, norm);
                if (matched != null && matched.online) return matched.id;
            }
            PeerSummary best = pickBestOnlinePeer(peers);
            if (best != null) return best.id;
        }
        return concrete ? norm : "auto";
    }

    static PeerSummary findPeer(List<PeerSummary> peers, String targetId) {
        if (peers == null || targetId == null) return null;
        String want = normalizeNode(targetId, targetId.trim().toLowerCase(Locale.ROOT));
        for (PeerSummary p : peers) {
            if (p == null) continue;
            String pid = p.id.toLowerCase(Locale.ROOT);
            if (pid.equals(want) || normalizeNode(pid, pid).equals(want)) {
                return p;
            }
        }
        return null;
    }

    static PeerSummary pickBestOnlinePeer(List<PeerSummary> peers) {
        if (peers == null) return null;
        PeerSummary best = null;
        for (PeerSummary p : peers) {
            if (p == null || !p.online) continue;
            String pid = p.id.toLowerCase(Locale.ROOT);
            if (pid.isEmpty() || "phone".equals(pid) || "cloud".equals(pid) || "auto".equals(pid)) continue;
            if (best == null || p.freeGib > best.freeGib) {
                best = p;
            }
        }
        return best;
    }

    /** True ONLY for Tailscale 100.64.0.0/10, RFC1918 private IPv4, .ts.net, or .local hosts. */
    static boolean isPrivateMeshHost(String host) {
        if (host == null) return false;
        String h = host.trim().toLowerCase(Locale.ROOT);
        if (h.isEmpty() || h.contains("/") || h.contains("@")) return false;
        if (h.endsWith(".ts.net") || h.endsWith(".local")) {
            return h.matches("[a-z0-9][a-z0-9.-]{1,120}");
        }
        String[] parts = h.split("\\.", -1);
        if (parts.length != 4) return false;
        int[] o = new int[4];
        for (int i = 0; i < 4; i++) {
            if (parts[i].isEmpty() || parts[i].length() > 3) return false;
            for (int j = 0; j < parts[i].length(); j++) {
                char c = parts[i].charAt(j);
                if (c < '0' || c > '9') return false;
            }
            o[i] = Integer.parseInt(parts[i]);
            if (o[i] > 255) return false;
        }
        if (o[0] == 100 && o[1] >= 64 && o[1] <= 127) return true; // Tailscale CGNAT / AitherMesh
        if (o[0] == 10) return true;                                // RFC1918 10/8
        if (o[0] == 192 && o[1] == 168) return true;                // RFC1918 192.168/16
        return o[0] == 172 && o[1] >= 16 && o[1] <= 31;             // RFC1918 172.16/12
    }

    /** Normalized "https://host:port" for a valid private mesh hub, else "". */
    static String normalizeHubUrl(String raw) {
        if (raw == null) return "";
        String s = raw.trim();
        if (s.isEmpty()) return "";
        if (!s.contains("://")) s = "https://" + s;
        try {
            URI u = new URI(s);
            if (!"https".equalsIgnoreCase(u.getScheme())) return "";
            String host = u.getHost();
            if (!isPrivateMeshHost(host)) return "";
            int port = u.getPort();
            if (port == -1) port = 9448;
            if (port < 1 || port > 65535) return "";
            return "https://" + host.toLowerCase(Locale.ROOT) + ":" + port;
        } catch (Exception e) {
            return "";
        }
    }

    /**
     * Parse either:
     * - aither://mesh?hub=https://100.64.0.38:9448&token=<TOK>[&node=dgx-spark]
     * - https://100.64.0.38:9448/?token=<TOK> (awnix-voice-remote QR code directly)
     * Returns null when the hub or token is invalid.
     */
    static Pair parsePairUrl(String raw) {
        if (raw == null || raw.trim().isEmpty()) return null;
        try {
            URI u = new URI(raw.trim());
            String scheme = u.getScheme() == null ? "" : u.getScheme().toLowerCase(Locale.ROOT);
            String query = u.getRawQuery() == null ? "" : u.getRawQuery();
            String hub = "";
            String token = "";
            String node = "";
            for (String kv : query.split("&")) {
                int eq = kv.indexOf('=');
                if (eq <= 0) continue;
                String k = URLDecoder.decode(kv.substring(0, eq), StandardCharsets.UTF_8.name());
                String v = URLDecoder.decode(kv.substring(eq + 1), StandardCharsets.UTF_8.name());
                if ("hub".equals(k)) hub = v;
                else if ("token".equals(k) || "t".equals(k)) token = v;
                else if ("node".equals(k)) node = v;
            }
            if ("aither".equals(scheme) && "mesh".equalsIgnoreCase(u.getHost())) {
                hub = normalizeHubUrl(hub);
            } else if ("https".equals(scheme)) {
                int port = u.getPort() > 0 ? u.getPort() : 9448;
                hub = normalizeHubUrl("https://" + u.getHost() + ":" + port);
            } else {
                return null;
            }
            if (hub.isEmpty() || !validToken(token)) return null;
            String normNode = node.isEmpty() ? "" : normalizeNode(node, "");
            return new Pair(hub, token.trim(), normNode);
        } catch (Exception e) {
            return null;
        }
    }

    private static final Pattern SPARK_RE = Pattern.compile("\\b(dgx|spark|dgx[- ]spark)\\b", Pattern.CASE_INSENSITIVE);
    private static final Pattern PC_RE = Pattern.compile("\\b(my pc|the pc|5090|desktop|workstation|windows pc)\\b", Pattern.CASE_INSENSITIVE);
    private static final Pattern AWNIX0_RE = Pattern.compile("\\b(awnix0|awnix zero|5070|rtx[- ]?5070|laptop)\\b", Pattern.CASE_INSENSITIVE);
    private static final Pattern PHONE_RE = Pattern.compile("\\b(my phone|the phone|on phone|this phone)\\b", Pattern.CASE_INSENSITIVE);
    private static final Pattern OPTI_RE = Pattern.compile("\\b(optiplex|opti)\\b", Pattern.CASE_INSENSITIVE);
    private static final Pattern MESH_Q_RE = Pattern.compile(
            "\\b(aither ?mesh|mesh status|mesh nodes|which nodes|what'?s running on|posture|heavy[- ]?moe|fleet[- ]?multi|creator mode|quiet mode|aither[- ]?bits[- ]?omni|skydive|aither[- ]?core|aither[- ]?zeal|aither[- ]?apex|mesh[- ]?only)\\b",
            Pattern.CASE_INSENSITIVE);
    private static final Pattern SWITCH_RE = Pattern.compile(
            "\\b(switch|set|change|put|apply|use)\\b.{0,48}\\b("
                    + "skydive(?:[- ]?4b)?(?:[- ]?omni)?|aither[- ]?bits(?:[- ]?4b)?(?:[- ]?v3)?[- ]?omni|bits[- ]?omni|4b[- ]?omni"
                    + "|aither[- ]?core[- ]?3b[- ]?mixed|aither[- ]?core[- ]?3b|aither[- ]?core[- ]?8b|aither[- ]?core[- ]?14b(?:[- ]?molora)?|14b[- ]?molora"
                    + "|zeal[- ]?35b[- ]?128e(?:[- ]?omni)?|aither[- ]?zeal[- ]?35b[- ]?128e|awzeal[- ]?35b[- ]?5070"
                    + "|(?:aither[- ]?)?zeal[- ]?35b[- ]?engineer|engineer[- ]?35b"
                    + "|aither[- ]?apex(?:[- ]?552b)?|552b"
                    + "|media[- ]?orchestrator(?:[- ]?4b)?|full[- ]?27b|unified[- ]?192g(?:[- ]?app)?|mesh[- ]?only|auto[- ]?posture"
                    + "|fleet[- ]?multi|heavy[- ]?moe|284b|creator|quiet"
                    + ")\\b",
            Pattern.CASE_INSENSITIVE);

    /** Normalized "wss://host:port/ws/omni/duplex?token=..." for a valid private mesh hub, else "". */
    static String omniWsUrl(String hubUrl, String token) {
        String norm = normalizeHubUrl(hubUrl);
        if (norm.isEmpty() || !validToken(token)) return "";
        return "wss://" + norm.substring("https://".length()) + "/ws/omni/duplex?token=" + token.trim();
    }

    /** Normalized "wss://host:port/ws/nitrous/duplex?token=..." for a valid private mesh hub, else "". */
    static String nitrousWsUrl(String hubUrl, String token) {
        String norm = normalizeHubUrl(hubUrl);
        if (norm.isEmpty() || !validToken(token)) return "";
        return "wss://" + norm.substring("https://".length()) + "/ws/nitrous/duplex?token=" + token.trim();
    }

    /** Inspect a spoken/typed turn for explicit mesh node or posture intent. */
    static IntentRoute routeIntent(String text) {
        if (text == null || text.trim().isEmpty()) return new IntentRoute("", "", false);
        String t = text.trim();
        String node = "";
        if (SPARK_RE.matcher(t).find()) node = "dgx-spark";
        else if (PC_RE.matcher(t).find()) node = "pc";
        else if (AWNIX0_RE.matcher(t).find()) node = "awnix0";
        else if (PHONE_RE.matcher(t).find()) node = "phone";
        else if (OPTI_RE.matcher(t).find()) node = "optiplex";

        String posture = "";
        Matcher sw = SWITCH_RE.matcher(t);
        if (sw.find()) {
            String raw = sw.group(2).toLowerCase(Locale.ROOT).replace(' ', '-');
            if (raw.contains("skydive") || raw.contains("bits-omni") || raw.contains("4b-omni") || raw.contains("omni")) {
                if (raw.contains("35b") || raw.contains("128e") || raw.contains("zeal")) {
                    posture = "zeal-35b-128e-omni";
                } else {
                    posture = "skydive-4b-omni";
                }
            } else if (raw.contains("14b") || raw.contains("molora")) posture = "aithercore-14b-molora";
            else if (raw.contains("8b")) posture = "aithercore-8b";
            else if (raw.contains("3b") && raw.contains("mixed")) posture = "aithercore-3b-mixed";
            else if (raw.contains("3b")) posture = "aithercore-3b";
            else if (raw.contains("engineer")) posture = "zeal-35b-engineer";
            else if (raw.contains("5070")) posture = "awzeal-35b-5070";
            else if (raw.contains("128e")) posture = "zeal-35b-128e-omni";
            else if (raw.contains("apex") || raw.contains("552b")) posture = "aitherapex-552b";
            else if (raw.contains("media-orchestrator")) posture = "media-orchestrator-4b";
            else if (raw.contains("27b")) posture = "full-27b";
            else if (raw.contains("192g")) posture = "unified-192g-app";
            else if (raw.contains("mesh-only")) posture = "mesh-only";
            else if (raw.contains("auto")) posture = "auto";
            else if (raw.contains("fleet")) posture = "fleet-multi";
            else if (raw.contains("heavy") || raw.contains("284")) posture = "heavy-moe";
            else if (raw.contains("creator")) posture = "creator";
            else if (raw.contains("quiet")) posture = "quiet";
        }
        boolean mesh = !node.isEmpty() || !posture.isEmpty() || MESH_Q_RE.matcher(t).find();
        return new IntentRoute(node, posture, mesh);
    }

    /** Minimal JSON body for POST /api/chat. */
    static String chatBody(String text, String node, boolean speak) {
        String n = normalizeNode(node, "auto");
        return "{\"text\":\"" + jsonEscape(text == null ? "" : text)
                + "\",\"node\":\"" + n
                + "\",\"speak\":" + speak + "}";
    }

    /** Minimal JSON body for POST /api/posture, or "" when posture is invalid. */
    static String postureBody(String posture, String node) {
        if (!validPosture(posture)) return "";
        String p = posture.trim().toLowerCase(Locale.ROOT);
        String n = normalizeNode(node, "dgx-spark");
        if ("auto".equals(n)) n = "dgx-spark";
        return "{\"posture\":\"" + p + "\",\"node\":\"" + n + "\"}";
    }

    /** Dynamic-fleet JSON body for POST /api/posture using live peers (never targets an offline node). */
    static String postureBody(String posture, String node, List<PeerSummary> livePeers) {
        if (posture == null) return "";
        String p = posture.trim().toLowerCase(Locale.ROOT);
        String target = resolvePostureTarget(node, livePeers);
        boolean allowed = validPosture(p);
        if (!allowed && validDynamicPosture(p) && livePeers != null) {
            PeerSummary peer = findPeer(livePeers, target);
            if (peer != null) {
                for (String ap : peer.availablePostures) {
                    if (p.equalsIgnoreCase(ap)) {
                        allowed = true;
                        break;
                    }
                }
            }
        }
        if (!allowed) return "";
        return "{\"posture\":\"" + p + "\",\"node\":\"" + jsonEscape(target) + "\"}";
    }

    /**
     * Pure-Java parser for Identity {@code GET /v1/nodes} or voice-remote {@code /api/nodes}
     * JSON payloads so the phone/watch can discover real online nodes dynamically even when no
     * static hub IP is configured.
     */
    static List<PeerSummary> parseIdentityNodes(String json) {
        List<PeerSummary> out = new ArrayList<>();
        if (json == null || json.trim().isEmpty()) return out;
        List<String> objs = jsonArrayObjects(json, "nodes");
        if (objs.isEmpty()) objs = jsonArrayObjects(json, "peers");
        if (objs.isEmpty() && json.trim().startsWith("[")) {
            objs = splitTopLevelArrayObjects(json.trim());
        }
        for (String o : objs) {
            String rawId = firstNonEmpty(jsonStr(o, "id"), jsonStr(o, "node_id"), jsonStr(o, "hostname"));
            if (rawId.isEmpty()) continue;
            String id = normalizeNode(rawId, rawId.toLowerCase(Locale.ROOT));
            String name = firstNonEmpty(jsonStr(o, "name"), jsonStr(o, "label"), jsonStr(o, "hostname"), nodeLabel(id));
            String status = jsonStr(o, "status").toLowerCase(Locale.ROOT);
            boolean online = jsonBool(o, "online", false)
                    || "online".equals(status)
                    || "ready".equals(status)
                    || "active".equals(status);
            String posture = firstNonEmpty(jsonStr(o, "posture"), jsonStr(o, "model_posture"));
            String model = firstNonEmpty(jsonStr(o, "llm_model"), jsonStr(o, "active_model"), jsonStr(o, "model"));
            String gpu = firstNonEmpty(jsonStr(o, "gpu"), jsonStr(o, "gpu_name"));
            double freeGib = jsonDouble(o, "free_gib", jsonDouble(o, "mem_avail_gib", 0.0));
            List<String> avail = jsonStringArray(o, "available_postures");
            String hubUrl = firstNonEmpty(jsonStr(o, "voice_hub_url"), jsonStr(o, "hub_url"));
            if (hubUrl.isEmpty()) {
                String tsIp = jsonStr(o, "tailscale_ip");
                if (isPrivateMeshHost(tsIp)) {
                    hubUrl = "https://" + tsIp + ":9448";
                }
            }
            out.add(new PeerSummary(id, name, online, posture, model, gpu, freeGib, avail, hubUrl));
        }
        return out;
    }

    private static String firstNonEmpty(String... vals) {
        for (String v : vals) {
            if (v != null && !v.trim().isEmpty()) return v.trim();
        }
        return "";
    }

    private static List<String> jsonArrayObjects(String json, String key) {
        String needle = "\"" + key + "\"";
        int idx = json.indexOf(needle);
        if (idx < 0) return Collections.emptyList();
        int colon = json.indexOf(':', idx + needle.length());
        if (colon < 0) return Collections.emptyList();
        int start = json.indexOf('[', colon + 1);
        if (start < 0) return Collections.emptyList();
        int end = findMatching(json, start, '[', ']');
        if (end < 0) return Collections.emptyList();
        return splitTopLevelArrayObjects(json.substring(start, end + 1));
    }

    private static List<String> splitTopLevelArrayObjects(String arr) {
        List<String> out = new ArrayList<>();
        boolean inStr = false;
        boolean esc = false;
        int depth = 0;
        int objStart = -1;
        for (int i = 0; i < arr.length(); i++) {
            char c = arr.charAt(i);
            if (inStr) {
                if (esc) esc = false;
                else if (c == '\\') esc = true;
                else if (c == '"') inStr = false;
                continue;
            }
            if (c == '"') { inStr = true; continue; }
            if (c == '{') {
                if (depth == 0) objStart = i;
                depth++;
            } else if (c == '}') {
                depth--;
                if (depth == 0 && objStart >= 0) {
                    out.add(arr.substring(objStart, i + 1));
                    objStart = -1;
                }
            }
        }
        return out;
    }

    private static int findMatching(String s, int openIdx, char openCh, char closeCh) {
        boolean inStr = false;
        boolean esc = false;
        int depth = 0;
        for (int i = openIdx; i < s.length(); i++) {
            char c = s.charAt(i);
            if (inStr) {
                if (esc) esc = false;
                else if (c == '\\') esc = true;
                else if (c == '"') inStr = false;
                continue;
            }
            if (c == '"') { inStr = true; continue; }
            if (c == openCh) depth++;
            else if (c == closeCh) {
                depth--;
                if (depth == 0) return i;
            }
        }
        return -1;
    }

    private static int findKeyValueStart(String obj, String key) {
        String needle = "\"" + key + "\"";
        boolean inStr = false;
        boolean esc = false;
        int depth = 0;
        for (int i = 0; i < obj.length(); i++) {
            char c = obj.charAt(i);
            if (inStr) {
                if (esc) esc = false;
                else if (c == '\\') esc = true;
                else if (c == '"') inStr = false;
                continue;
            }
            if (c == '{' || c == '[') depth++;
            else if (c == '}' || c == ']') depth--;
            else if (c == '"' && depth == 1 && obj.startsWith(needle, i)) {
                int j = i + needle.length();
                while (j < obj.length() && Character.isWhitespace(obj.charAt(j))) j++;
                if (j < obj.length() && obj.charAt(j) == ':') {
                    j++;
                    while (j < obj.length() && Character.isWhitespace(obj.charAt(j))) j++;
                    return j;
                }
            } else if (c == '"') {
                inStr = true;
            }
        }
        return -1;
    }

    private static String jsonStr(String obj, String key) {
        int i = findKeyValueStart(obj, key);
        if (i < 0 || i >= obj.length() || obj.charAt(i) != '"') return "";
        StringBuilder sb = new StringBuilder();
        boolean esc = false;
        for (int k = i + 1; k < obj.length(); k++) {
            char c = obj.charAt(k);
            if (esc) {
                if (c == 'n') sb.append('\n');
                else if (c == 'r') sb.append('\r');
                else if (c == 't') sb.append('\t');
                else sb.append(c);
                esc = false;
            } else if (c == '\\') {
                esc = true;
            } else if (c == '"') {
                return sb.toString();
            } else {
                sb.append(c);
            }
        }
        return "";
    }

    private static boolean jsonBool(String obj, String key, boolean def) {
        int i = findKeyValueStart(obj, key);
        if (i < 0) return def;
        if (obj.startsWith("true", i)) return true;
        if (obj.startsWith("false", i)) return false;
        return def;
    }

    private static double jsonDouble(String obj, String key, double def) {
        int i = findKeyValueStart(obj, key);
        if (i < 0) return def;
        int end = i;
        while (end < obj.length()) {
            char c = obj.charAt(end);
            if ((c >= '0' && c <= '9') || c == '.' || c == '-' || c == '+' || c == 'e' || c == 'E') {
                end++;
            } else {
                break;
            }
        }
        if (end == i) return def;
        try {
            return Double.parseDouble(obj.substring(i, end));
        } catch (NumberFormatException e) {
            return def;
        }
    }

    private static List<String> jsonStringArray(String obj, String key) {
        int i = findKeyValueStart(obj, key);
        if (i < 0 || i >= obj.length() || obj.charAt(i) != '[') return Collections.emptyList();
        int end = findMatching(obj, i, '[', ']');
        if (end < 0) return Collections.emptyList();
        List<String> out = new ArrayList<>();
        int k = i + 1;
        while (k < end) {
            while (k < end && obj.charAt(k) != '"') k++;
            if (k >= end) break;
            StringBuilder sb = new StringBuilder();
            boolean esc = false;
            k++;
            while (k < end) {
                char c = obj.charAt(k++);
                if (esc) { sb.append(c); esc = false; }
                else if (c == '\\') esc = true;
                else if (c == '"') break;
                else sb.append(c);
            }
            String s = sb.toString().trim();
            if (!s.isEmpty()) out.add(s);
        }
        return out;
    }

    static String jsonEscape(String s) {
        StringBuilder b = new StringBuilder(s.length() + 16);
        for (int i = 0; i < s.length(); i++) {
            char c = s.charAt(i);
            if (c == '"' || c == '\\') b.append('\\').append(c);
            else if (c == '\n') b.append("\\n");
            else if (c == '\r') b.append("\\r");
            else if (c == '\t') b.append("\\t");
            else if (c < 0x20) b.append(String.format(Locale.ROOT, "\\u%04x", (int) c));
            else b.append(c);
        }
        return b.toString();
    }
}
