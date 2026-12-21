package com.aitherium.aither;

import java.net.URI;
import java.net.URLDecoder;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.Collections;
import java.util.List;
import java.util.Locale;

/**
 * Pure-Java model, polar hit-testing geometry, shared skin/brand presets ({@code aitheros},
 * {@code uprizeos}, {@code gargbot}), native card catalog, deep-link routing, and lightweight
 * JSON parsers for Aither for Android's shared native Radial/Voice OS mode.
 *
 * Architectural invariant: UprizeOS is NOT a separate app or parallel fork — it is a complete
 * reskin/preset ({@link SkinPreset#UPRIZEOS}, zero Aitherium branding) layered directly over
 * the shared AitherOS native radial/voice core alongside {@link SkinPreset#AITHEROS} (dev ring)
 * and {@link SkinPreset#GARGBOT} (prod ring).
 *
 * Zero {@code android.*} imports and zero embedded browser views to {@code uprize.aitherium.com},
 * so {@code test/UprizeLauncherCheck.java} verifies every ring sector, skin preset, card mapping,
 * health check, and parser on a desktop JVM.
 */
final class UprizeLauncher {
    static final String DOMAIN_BASICS = "basics";
    static final String DOMAIN_AGENTS = "agents";
    static final String DOMAIN_SHADOWBROKER = "shadowbroker";
    static final String DOMAIN_ENTERPRISE = "enterprise";

    static final String SKIN_HOMEOS = "hearth";
    static final String SKIN_AITHEROS = "aitheros";
    static final String SKIN_UPRIZEOS = "uprizeos";
    static final String SKIN_GARGBOT = "gargbot";

    /**
     * Brand skin preset over the shared native Radial/Voice OS core:
     * - hearth:   HomeOS stage (warm household AI & Family Shield)
     * - aitheros: AitherOS stage (operator OS, element cyan)
     * - uprizeos: UprizeOS stage (spatial radial OS, zero Aitherium strings)
     * - gargbot:  GargBot prod ring (zero Aitherium strings)
     */
    static final class SkinPreset {
        final String id;
        final String shortName;
        final String topBarTitle;
        final String voiceLabel;
        final String meshLabel;
        final String identityLabel;
        final String assistantTitle;
        final String composerHint;
        final int accentArgb;

        SkinPreset(String id, String shortName, String topBarTitle, String voiceLabel,
                   String meshLabel, String identityLabel, String assistantTitle,
                   String composerHint, int accentArgb) {
            this.id = id;
            this.shortName = shortName;
            this.topBarTitle = topBarTitle;
            this.voiceLabel = voiceLabel;
            this.meshLabel = meshLabel;
            this.identityLabel = identityLabel;
            this.assistantTitle = assistantTitle;
            this.composerHint = composerHint;
            this.accentArgb = accentArgb;
        }
    }

    static final SkinPreset HOMEOS = new SkinPreset(
            SKIN_HOMEOS, "HomeOS", "HomeOS · Hearth", "Ask Home",
            "Home Mesh", "Home ID", "Home AI",
            "Message HomeOS / Mesh…", 0xFFF4A261);

    static final SkinPreset AITHEROS = new SkinPreset(
            SKIN_AITHEROS, "AitherOS", "AitherOS · Native", "Ask Aither",
            "AitherMesh", "AitherIdentity", "Aither",
            "Message BeadSpace / AitherMesh…", 0xFF00E5FF);

    static final SkinPreset UPRIZEOS = new SkinPreset(
            SKIN_UPRIZEOS, "UprizeOS", "UprizeOS · Native", "Voice Assist",
            "Mesh Nodes", "ZeroAuthy", "Assistant",
            "Message BeadSpace / Mesh…", 0xFF38BDF8);

    static final SkinPreset GARGBOT = new SkinPreset(
            SKIN_GARGBOT, "GargBot", "GargBot · Native", "Field Voice",
            "Field Mesh", "Workspace ID", "GargBot",
            "Message GargBot Workspace…", 0xFF34D399);

    static final SkinPreset[] SKINS = {AITHEROS, UPRIZEOS, GARGBOT};

    enum Ring { NONE, CENTER, INNER, OUTER }

    static final class Hit {
        final Ring ring;
        final int index;

        Hit(Ring ring, int index) {
            this.ring = ring;
            this.index = index;
        }
    }

    static final class DomainSpec {
        final String id;
        final String label;
        final String shortLabel;
        final String tagline;
        final int accentArgb;

        DomainSpec(String id, String label, String shortLabel, String tagline, int accentArgb) {
            this.id = id;
            this.label = label;
            this.shortLabel = shortLabel;
            this.tagline = tagline;
            this.accentArgb = accentArgb;
        }
    }

    static final class WedgeSpec {
        final String id;
        final String label;
        final String domain;
        final String subtitle;

        WedgeSpec(String id, String label, String domain, String subtitle) {
            this.id = id;
            this.label = label;
            this.domain = domain;
            this.subtitle = subtitle;
        }
    }

    static final class CardSpec {
        final String id;
        final String domain;
        final String title;
        final String subtitle;
        final String badge;

        CardSpec(String id, String domain, String title, String subtitle, String badge) {
            this.id = id;
            this.domain = domain;
            this.title = title;
            this.subtitle = subtitle;
            this.badge = badge;
        }
    }

    static final class ShadowBrokerSummary {
        final String status;
        final String threatLevel;
        final int activeAlerts;
        final int advisories;
        final List<String> headlines;

        ShadowBrokerSummary(String status, String threatLevel, int activeAlerts, int advisories, List<String> headlines) {
            this.status = status;
            this.threatLevel = threatLevel;
            this.activeAlerts = Math.max(0, activeAlerts);
            this.advisories = Math.max(0, advisories);
            this.headlines = headlines == null ? Collections.emptyList() : Collections.unmodifiableList(headlines);
        }
    }

    static final class SalesCompelSummary {
        final String status;
        final int openDeals;
        final String pipelineValue;
        final int tasksDue;
        final List<String> highlights;

        SalesCompelSummary(String status, int openDeals, String pipelineValue, int tasksDue, List<String> highlights) {
            this.status = status;
            this.openDeals = Math.max(0, openDeals);
            this.pipelineValue = pipelineValue == null ? "" : pipelineValue;
            this.tasksDue = Math.max(0, tasksDue);
            this.highlights = highlights == null ? Collections.emptyList() : Collections.unmodifiableList(highlights);
        }
    }

    static final class HealthSnapshot {
        final boolean healthy;
        final String headline;
        final String detail;

        HealthSnapshot(boolean healthy, String headline, String detail) {
            this.healthy = healthy;
            this.headline = headline;
            this.detail = detail;
        }
    }

    /** Four concentric inner-ring domains (90-degree sectors starting at top). */
    static final DomainSpec[] DOMAINS = {
        new DomainSpec(DOMAIN_BASICS, "OS Basics", "Basics",
                "Live mesh nodes, device control, PC Link, Vision & BLE enroll", 0xFF00E5FF),
        new DomainSpec(DOMAIN_AGENTS, "Agents & BeadSpace", "Agents",
                "1-tap voice, live decisions, fleet sessions & continuous threads", 0xFF38BDF8),
        new DomainSpec(DOMAIN_SHADOWBROKER, "ShadowBroker", "Broker",
                "Autonomous SOC feed, threat posture & alert channel health", 0xFFF59E0B),
        new DomainSpec(DOMAIN_ENTERPRISE, "ZeroAuthy & SalesCompel", "ZeroAuthy",
                "OIDC device approval, identity passkeys & SalesCompel CRM", 0xFF34D399),
    };

    /** Eight concentric outer-ring tactile quick actions (45-degree sectors starting at top). */
    static final WedgeSpec[] OUTER_WEDGES = {
        new WedgeSpec("ask", "Voice", DOMAIN_AGENTS, "Native voice & mesh assistant"),
        new WedgeSpec("beadspace", "BeadSpace", DOMAIN_AGENTS, "Continuous mesh thread"),
        new WedgeSpec("decisions", "Decisions", DOMAIN_AGENTS, "Open approvals & sessions"),
        new WedgeSpec("shadowbroker", "Threat SOC", DOMAIN_SHADOWBROKER, "ShadowBroker live feed"),
        new WedgeSpec("zeroauthy", "ZeroAuthy", DOMAIN_ENTERPRISE, "OIDC device & QR approve"),
        new WedgeSpec("salescompel", "SalesCompel", DOMAIN_ENTERPRISE, "Native CRM pipeline"),
        new WedgeSpec("mesh", "Mesh Nodes", DOMAIN_BASICS, "Live nodes & model postures"),
        new WedgeSpec("desk", "PC Link", DOMAIN_BASICS, "Desktop & Fairy bridge"),
    };

    private UprizeLauncher() {}

    static SkinPreset skinForId(String id) {
        if (id == null) return AITHEROS;
        String s = id.trim().toLowerCase(Locale.ROOT);
        if (SKIN_HOMEOS.equals(s) || "homeos".equals(s) || "home".equals(s)) return HOMEOS;
        if (SKIN_UPRIZEOS.equals(s) || "uprize".equals(s)) return UPRIZEOS;
        if (SKIN_GARGBOT.equals(s) || "garg".equals(s)) return GARGBOT;
        return AITHEROS;
    }

    static SkinPreset skinForStage(String stage) {
        String s = OsEvolution.normalizeStage(stage);
        if (OsEvolution.STAGE_AITHEROS.equals(s)) return AITHEROS;
        if (OsEvolution.STAGE_UPRIZEOS.equals(s)) return UPRIZEOS;
        return HOMEOS;
    }

    static String stageForSkin(SkinPreset skin) {
        if (skin == null) return OsEvolution.STAGE_HOMEOS;
        if (SKIN_HOMEOS.equals(skin.id)) return OsEvolution.STAGE_HOMEOS;
        if (SKIN_AITHEROS.equals(skin.id)) return OsEvolution.STAGE_AITHEROS;
        return OsEvolution.STAGE_UPRIZEOS;
    }

    /** Return all OS evolution skins unlocked by the owner's license profile in progression order. */
    static List<SkinPreset> allowedSkins(OsEvolution.Profile profile) {
        OsEvolution.Profile p = profile != null ? profile : OsEvolution.communityDefault();
        List<SkinPreset> out = new ArrayList<>();
        for (String stage : p.allowedStages) {
            out.add(skinForStage(stage));
        }
        return out;
    }

    /** Clamp a requested skin preset to what the owner's license entitles (fail-closed). */
    static SkinPreset resolveSkin(SkinPreset requested, OsEvolution.Profile profile) {
        OsEvolution.Profile p = profile != null ? profile : OsEvolution.communityDefault();
        if (requested != null) {
            if (SKIN_GARGBOT.equals(requested.id) && p.canUse(OsEvolution.STAGE_UPRIZEOS)) {
                return GARGBOT;
            }
            String reqStage = stageForSkin(requested);
            if (p.canUse(reqStage)) {
                return requested;
            }
        }
        return skinForStage(p.defaultStage);
    }

    /** Advance strictly through the OS evolution skins unlocked by the owner's license. */
    static SkinPreset nextAllowedSkin(SkinPreset cur, OsEvolution.Profile profile) {
        OsEvolution.Profile p = profile != null ? profile : OsEvolution.communityDefault();
        String curStage = cur != null ? stageForSkin(cur) : p.defaultStage;
        String nextStage = OsEvolution.nextAllowedStage(curStage, p);
        return skinForStage(nextStage);
    }

    static SkinPreset nextSkin(SkinPreset cur) {
        if (cur == null) return UPRIZEOS;
        for (int i = 0; i < SKINS.length; i++) {
            if (SKINS[i].id.equals(cur.id)) {
                return SKINS[(i + 1) % SKINS.length];
            }
        }
        return AITHEROS;
    }

    /** Resolve outer-ring wedge labels for the active skin preset (zero Aitherium strings in uprizeos/gargbot). */
    static WedgeSpec[] outerWedges(SkinPreset skin) {
        SkinPreset p = skin == null ? AITHEROS : skin;
        WedgeSpec[] out = new WedgeSpec[OUTER_WEDGES.length];
        for (int i = 0; i < OUTER_WEDGES.length; i++) {
            WedgeSpec w = OUTER_WEDGES[i];
            if ("ask".equals(w.id)) {
                out[i] = new WedgeSpec(w.id, p.voiceLabel, w.domain, w.subtitle);
            } else if ("mesh".equals(w.id)) {
                out[i] = new WedgeSpec(w.id, p.meshLabel, w.domain, w.subtitle);
            } else if ("zeroauthy".equals(w.id) && (SKIN_GARGBOT.equals(p.id) || SKIN_HOMEOS.equals(p.id))) {
                out[i] = new WedgeSpec(w.id, p.identityLabel, w.domain, w.subtitle);
            } else {
                out[i] = w;
            }
        }
        return out;
    }

    /** Native Activity & live-card launcher catalog, branded cleanly for the active skin preset. */
    static List<CardSpec> cardsForDomain(String domainId) {
        return cardsForDomain(domainId, AITHEROS);
    }

    static List<CardSpec> cardsForDomain(String domainId, SkinPreset skin) {
        SkinPreset p = skin == null ? AITHEROS : skin;
        CardSpec[] all = {
            // OS Basics
            new CardSpec("mesh", DOMAIN_BASICS, p.meshLabel + " Nodes & Postures",
                    "Probe live online mesh nodes, switch hardware-adaptive postures and voice target", "NATIVE"),
            new CardSpec("settings", DOMAIN_BASICS, "Fleet & Device Control",
                    "Instant alerts, KV memory lending, on-device AI & updates", "NATIVE"),
            new CardSpec("desk", DOMAIN_BASICS, "PC Link & Desktop Fairies",
                    "Zero-ADB pairing with desktop, virtual phone mirror & notification bridge", "NATIVE"),
            new CardSpec("ble-join", DOMAIN_BASICS, "Enroll Nearby via Bluetooth",
                    "Join your household or fleet from another enrolled phone over BLE", "BLE"),
            new CardSpec("vision", DOMAIN_BASICS, "On-Device Vision",
                    "Analyze photos locally with SmolVLM 500M or cloud vision on tap", "LOCAL AI"),
            new CardSpec("nearby", DOMAIN_BASICS, "Nearby Bluetooth Devices",
                    "Discover and enroll a Pixel Watch or nearby phone over BLE SAS", "BLE"),
            // Agents & BeadSpace
            new CardSpec("ask", DOMAIN_AGENTS, p.voiceLabel + " (Voice & Mesh)",
                    "1-tap on-device + live mesh voice, Nitrous Rant & local AI", "VOICE"),
            new CardSpec("decisions", DOMAIN_AGENTS, "Live Decisions & Sessions",
                    "Answer waiting agent cards and steer active agent / fleet runs", "LIVE"),
            new CardSpec("beadspace", DOMAIN_AGENTS, "BeadSpace Mesh Thread",
                    "Read and reply on your continuous cross-device mesh conversation", "MESH"),
            new CardSpec("orb", DOMAIN_AGENTS, "Floating Spirit Orb",
                    "Launch or dock the edge-snapping spirit overlay over any app", "OVERLAY"),
            // ShadowBroker
            new CardSpec("shadowbroker", DOMAIN_SHADOWBROKER, "ShadowBroker Threat Feed",
                    "Live autonomous SOC advisories, OSINT signals & urgent triage", "SOC"),
            new CardSpec("posture-guard", DOMAIN_SHADOWBROKER, "Mesh Posture Guard",
                    "Switch online nodes between adaptive 4B Omni, 14B MoLoRA, 35B MoE & Mesh Only", "MESH"),
            new CardSpec("health-sync", DOMAIN_SHADOWBROKER, "Mesh & Alerts Health Check",
                    "Force background check-in, DutyService reconnect & inbox sync now", "HEALTH"),
            // ZeroAuthy & SalesCompel
            new CardSpec("zeroauthy", DOMAIN_ENTERPRISE, p.identityLabel + " Device Approve",
                    "Approve OIDC device codes, QR logins & sovereign passkey grants natively", "OIDC"),
            new CardSpec("zeroauthy-session", DOMAIN_ENTERPRISE, p.identityLabel + " Session Status",
                    "Verify signed-in identity session, tenant role & passkey readiness", "AUTH"),
            new CardSpec("salescompel", DOMAIN_ENTERPRISE, "SalesCompel CRM Pipeline",
                    "Inspect live deals, follow-ups & run 1-tap CRM voice briefs", "CRM"),
        };
        String want = domainId == null ? "" : domainId.trim().toLowerCase(Locale.ROOT);
        List<CardSpec> out = new ArrayList<>();
        for (CardSpec c : all) {
            if (want.isEmpty() || c.domain.equals(want)) out.add(c);
        }
        return out;
    }

    static int domainIndex(String domainId) {
        if (domainId == null) return 0;
        String d = domainId.trim().toLowerCase(Locale.ROOT);
        for (int i = 0; i < DOMAINS.length; i++) {
            if (DOMAINS[i].id.equals(d)) return i;
        }
        return 0;
    }

    /**
     * Concentric polar hit-test relative to the wheel center (dx, dy).
     * Angles start at top (-90 deg) and sweep clockwise so sector 0 is always 12 o'clock.
     */
    static Hit hitTest(float dx, float dy, float centerR, float innerR, float outerR,
                       int innerCount, int outerCount) {
        double dist = Math.hypot(dx, dy);
        if (centerR > 0 && dist <= centerR) {
            return new Hit(Ring.CENTER, 0);
        }
        if (dist > outerR || outerR <= 0) {
            return new Hit(Ring.NONE, -1);
        }
        // Angle clockwise from 12 o'clock in [0, 360)
        double deg = Math.toDegrees(Math.atan2(dy, dx)) + 90.0;
        if (deg < 0) deg += 360.0;
        if (dist <= innerR && innerCount > 0) {
            double sector = 360.0 / innerCount;
            double shifted = (deg + sector * 0.5) % 360.0;
            int idx = (int) Math.floor(shifted / sector);
            if (idx < 0) idx = 0;
            if (idx >= innerCount) idx = innerCount - 1;
            return new Hit(Ring.INNER, idx);
        }
        if (outerCount > 0) {
            double sector = 360.0 / outerCount;
            double shifted = (deg + sector * 0.5) % 360.0;
            int idx = (int) Math.floor(shifted / sector);
            if (idx < 0) idx = 0;
            if (idx >= outerCount) idx = outerCount - 1;
            return new Hit(Ring.OUTER, idx);
        }
        return new Hit(Ring.NONE, -1);
    }

    /** True for native radial/UprizeOS deep links (aither://radial, aither://uprize) or uprize.aitherium.com URLs. */
    static boolean isUprizeUri(String raw) {
        if (raw == null || raw.trim().isEmpty()) return false;
        try {
            URI u = new URI(raw.trim());
            String scheme = u.getScheme() == null ? "" : u.getScheme().toLowerCase(Locale.ROOT);
            String host = u.getHost() == null ? "" : u.getHost().toLowerCase(Locale.ROOT);
            if ("aither".equals(scheme) && ("uprize".equals(host) || "radial".equals(host))) return true;
            return "https".equals(scheme) && "uprize.aitherium.com".equals(host);
        } catch (Exception e) {
            return false;
        }
    }

    /** Resolve skin preset from URI (?skin=aitheros|uprizeos|gargbot, or host uprize -> uprizeos). */
    static SkinPreset skinFromUri(String raw, String fallbackSkinId) {
        SkinPreset fallback = skinForId(fallbackSkinId);
        if (raw == null || raw.trim().isEmpty()) return fallback;
        try {
            URI u = new URI(raw.trim());
            String query = u.getRawQuery();
            if (query != null) {
                for (String kv : query.split("&")) {
                    int eq = kv.indexOf('=');
                    if (eq <= 0) continue;
                    String k = URLDecoder.decode(kv.substring(0, eq), StandardCharsets.UTF_8.name());
                    String v = URLDecoder.decode(kv.substring(eq + 1), StandardCharsets.UTF_8.name());
                    if ("skin".equals(k) || "brand".equals(k) || "preset".equals(k)) {
                        return skinForId(v);
                    }
                }
            }
            String host = u.getHost() == null ? "" : u.getHost().toLowerCase(Locale.ROOT);
            if ("uprize".equals(host) || "uprize.aitherium.com".equals(host)) {
                return UPRIZEOS;
            }
        } catch (Exception ignored) { /* fallback */ }
        return fallback;
    }

    /** Extract the target radial domain from a deep link, defaulting to OS Basics. */
    static String domainFromUri(String raw) {
        if (raw == null || raw.trim().isEmpty()) return DOMAIN_BASICS;
        try {
            URI u = new URI(raw.trim());
            String query = u.getRawQuery();
            if (query != null) {
                for (String kv : query.split("&")) {
                    int eq = kv.indexOf('=');
                    if (eq <= 0) continue;
                    String k = URLDecoder.decode(kv.substring(0, eq), StandardCharsets.UTF_8.name());
                    String v = URLDecoder.decode(kv.substring(eq + 1), StandardCharsets.UTF_8.name());
                    if ("ring".equals(k) || "domain".equals(k) || "tab".equals(k)) {
                        String mapped = mapAlias(v);
                        if (!mapped.isEmpty()) return mapped;
                    }
                }
            }
            String path = u.getRawPath();
            if (path != null && !path.isEmpty()) {
                for (String seg : path.split("/")) {
                    String mapped = mapAlias(seg);
                    if (!mapped.isEmpty()) return mapped;
                }
            }
        } catch (Exception ignored) { /* fallback to basics */ }
        return DOMAIN_BASICS;
    }

    private static String mapAlias(String raw) {
        if (raw == null) return "";
        String s = raw.trim().toLowerCase(Locale.ROOT);
        if (s.equals(DOMAIN_BASICS) || s.equals("os") || s.equals("mesh") || s.equals("fleet")) {
            return DOMAIN_BASICS;
        }
        if (s.equals(DOMAIN_AGENTS) || s.equals("beadspace") || s.equals("decisions") || s.equals("voice")) {
            return DOMAIN_AGENTS;
        }
        if (s.equals(DOMAIN_SHADOWBROKER) || s.equals("soc") || s.equals("broker") || s.equals("shield")) {
            return DOMAIN_SHADOWBROKER;
        }
        if (s.equals(DOMAIN_ENTERPRISE) || s.equals("zeroauthy") || s.equals("salescompel") || s.equals("crm") || s.equals("oidc")) {
            return DOMAIN_ENTERPRISE;
        }
        return "";
    }

    /** Synthesize live Android mesh + notification health state for the native HUD pill. */
    static HealthSnapshot evaluateHealth(boolean signedIn, boolean notifAllowed, boolean dutyEnabled,
                                         boolean dutyAlive, int onlineMeshNodes, boolean meshPaired,
                                         String noticesLast, String holderReason) {
        List<String> issues = new ArrayList<>();
        if (!signedIn) issues.add("sign in required");
        if (!notifAllowed) issues.add("notifications blocked");
        if (dutyEnabled && !dutyAlive) issues.add("instant alerts paused");
        if (meshPaired && onlineMeshNodes <= 0) issues.add("mesh nodes unreachable");

        boolean healthy = issues.isEmpty() && signedIn && notifAllowed;
        String headline;
        if (healthy) {
            headline = "Mesh & Alerts Healthy"
                    + (onlineMeshNodes > 0 ? " · " + onlineMeshNodes + " node" + (onlineMeshNodes == 1 ? "" : "s") : "");
        } else {
            headline = "Needs attention: " + String.join(" · ", issues);
        }
        StringBuilder detail = new StringBuilder();
        detail.append("Session: ").append(signedIn ? "signed in" : "signed out");
        detail.append(" · Alerts: ").append(!notifAllowed ? "OS permission off"
                : (dutyEnabled ? (dutyAlive ? "on duty (live)" : "reconnecting") : "15m check-in"));
        if (noticesLast != null && !noticesLast.isEmpty() && !"never".equals(noticesLast)) {
            detail.append(" (").append(noticesLast).append(")");
        }
        detail.append(" · Mesh: ");
        if (onlineMeshNodes > 0) {
            detail.append(onlineMeshNodes).append(" online");
        } else {
            detail.append(meshPaired ? "probing" : "unpaired");
        }
        if (holderReason != null && !holderReason.isEmpty() && !"starting".equals(holderReason)) {
            detail.append(" · KV: ").append(holderReason);
        }
        return new HealthSnapshot(healthy, headline, detail.toString());
    }

    /** Parse ShadowBroker JSON summary (pure Java, using FairyOverlayState's zero-dep JSON scanner). */
    static ShadowBrokerSummary parseShadowBroker(String json) {
        if (json == null || json.trim().isEmpty()) {
            return new ShadowBrokerSummary("standby", "GREEN", 0, 0, Collections.emptyList());
        }
        String status = nonEmpty(FairyOverlayState.field(json, "status"), "online");
        String level = nonEmpty(FairyOverlayState.field(json, "threat_level"),
                nonEmpty(FairyOverlayState.field(json, "posture"), "GREEN")).toUpperCase(Locale.ROOT);
        int alerts = intField(json, "active_alerts", intField(json, "open_alerts", 0));
        int advisories = intField(json, "advisories_count", intField(json, "total", 0));
        List<String> headlines = new ArrayList<>();
        String arr = FairyOverlayState.arrayField(json, "items");
        if (arr == null) arr = FairyOverlayState.arrayField(json, "alerts");
        if (arr == null) arr = FairyOverlayState.arrayField(json, "advisories");
        if (arr != null && arr.length() >= 2) {
            for (String obj : FairyOverlayState.topLevelObjects(arr.substring(1, arr.length() - 1))) {
                String title = nonEmpty(FairyOverlayState.field(obj, "title"),
                        nonEmpty(FairyOverlayState.field(obj, "summary"), ""));
                String sev = nonEmpty(FairyOverlayState.field(obj, "severity"), "");
                if (!title.isEmpty()) {
                    headlines.add((sev.isEmpty() ? "" : "[" + sev.toUpperCase(Locale.ROOT) + "] ") + title);
                    if (headlines.size() >= 4) break;
                }
            }
        }
        if (alerts == 0 && !headlines.isEmpty()) alerts = headlines.size();
        return new ShadowBrokerSummary(status, level, alerts, advisories, headlines);
    }

    /** Parse SalesCompel CRM JSON summary (pure Java). */
    static SalesCompelSummary parseSalesCompel(String json) {
        if (json == null || json.trim().isEmpty()) {
            return new SalesCompelSummary("ready", 0, "", 0, Collections.emptyList());
        }
        String status = nonEmpty(FairyOverlayState.field(json, "status"), "connected");
        int deals = intField(json, "open_deals", intField(json, "deals_count", 0));
        String pipeline = nonEmpty(FairyOverlayState.field(json, "pipeline_value"),
                nonEmpty(FairyOverlayState.field(json, "pipeline_formatted"), ""));
        int tasks = intField(json, "tasks_due", intField(json, "followups_due", 0));
        List<String> highlights = new ArrayList<>();
        String arr = FairyOverlayState.arrayField(json, "deals");
        if (arr == null) arr = FairyOverlayState.arrayField(json, "items");
        if (arr != null && arr.length() >= 2) {
            for (String obj : FairyOverlayState.topLevelObjects(arr.substring(1, arr.length() - 1))) {
                String name = nonEmpty(FairyOverlayState.field(obj, "name"),
                        nonEmpty(FairyOverlayState.field(obj, "title"), ""));
                String stage = nonEmpty(FairyOverlayState.field(obj, "stage"), "");
                if (!name.isEmpty()) {
                    highlights.add(name + (stage.isEmpty() ? "" : " · " + stage));
                    if (highlights.size() >= 4) break;
                }
            }
        }
        if (deals == 0 && !highlights.isEmpty()) deals = highlights.size();
        return new SalesCompelSummary(status, deals, pipeline, tasks, highlights);
    }

    private static String nonEmpty(String v, String fallback) {
        return (v != null && !v.trim().isEmpty()) ? v.trim() : fallback;
    }

    private static int intField(String json, String key, int fallback) {
        if (json == null || key == null) return fallback;
        String needle = "\"" + key + "\"";
        int idx = json.indexOf(needle);
        if (idx < 0) return fallback;
        int colon = json.indexOf(':', idx + needle.length());
        if (colon < 0) return fallback;
        int p = colon + 1;
        while (p < json.length() && Character.isWhitespace(json.charAt(p))) p++;
        int start = p;
        if (p < json.length() && json.charAt(p) == '-') p++;
        while (p < json.length() && Character.isDigit(json.charAt(p))) p++;
        if (p <= start || (p == start + 1 && json.charAt(start) == '-')) return fallback;
        try {
            return Integer.parseInt(json.substring(start, p));
        } catch (NumberFormatException e) {
            return fallback;
        }
    }
}
