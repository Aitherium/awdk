package com.aitherium.aither;

import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.Base64;
import java.util.Collections;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Locale;
import java.util.Set;

/**
 * Pure-Java owner-license to OS-evolution resolver shared across Aither for Android.
 *
 * Mirrors {@code awdk/adk/licensing.py} so the phone adapts its OS shell progression
 * ({@code HomeOS} / {@code hearth} -> {@code AitherOS} / {@code aitheros} -> {@code UprizeOS} /
 * {@code uprizeos}) strictly to whatever license tier and add-on packs the signed-in owner holds.
 *
 * Fail-closed invariant: an unknown, expired, or unverified license clamps to {@code hearth}
 * (HomeOS) and never unlocks higher OS evolutions without a matching tier, add-on pack, or
 * platform-owner claim. Zero {@code android.*} imports so {@code test/OsEvolutionCheck.java}
 * runs directly on a desktop JVM.
 */
final class OsEvolution {
    static final String STAGE_HOMEOS = "hearth";
    static final String STAGE_AITHEROS = "aitheros";
    static final String STAGE_UPRIZEOS = "uprizeos";

    static final String[] STAGE_ORDER = {STAGE_HOMEOS, STAGE_AITHEROS, STAGE_UPRIZEOS};

    static final class StageMeta {
        final String id;
        final String displayName;
        final String role;
        final int accentArgb;
        final String subtitle;

        StageMeta(String id, String displayName, String role, int accentArgb, String subtitle) {
            this.id = id;
            this.displayName = displayName;
            this.role = role;
            this.accentArgb = accentArgb;
            this.subtitle = subtitle;
        }
    }

    static final StageMeta META_HOMEOS = new StageMeta(
            STAGE_HOMEOS, "HomeOS", "Home", 0xFFF4A261,
            "Household AI, Family Shield & everyday voice");
    static final StageMeta META_AITHEROS = new StageMeta(
            STAGE_AITHEROS, "AitherOS", "Pro", 0xFF00E5FF,
            "Operator OS, live mesh nodes & hardware-adaptive model postures");
    static final StageMeta META_UPRIZEOS = new StageMeta(
            STAGE_UPRIZEOS, "UprizeOS", "Spatial", 0xFF10B981,
            "Spatial radial OS, enterprise CRM & multi-fleet ops");

    static final class Profile {
        final String tier;
        final List<String> allowedStages;
        final String defaultStage;
        final List<String> packs;
        final boolean platformOwner;

        Profile(String tier, List<String> allowedStages, String defaultStage,
                List<String> packs, boolean platformOwner) {
            this.tier = normalizeTier(tier);
            List<String> canonical = canonicalStages(allowedStages);
            this.allowedStages = Collections.unmodifiableList(canonical);
            String normDef = normalizeStage(defaultStage);
            this.defaultStage = (!normDef.isEmpty() && canonical.contains(normDef))
                    ? normDef : canonical.get(canonical.size() - 1);
            this.packs = packs == null
                    ? Collections.emptyList()
                    : Collections.unmodifiableList(new ArrayList<>(packs));
            this.platformOwner = platformOwner;
        }

        boolean canUse(String stage) {
            String norm = normalizeStage(stage);
            return !norm.isEmpty() && allowedStages.contains(norm);
        }

        String tierLabel() {
            switch (tier) {
                case "starter": return "Starter";
                case "builder": return "Builder";
                case "professional": return "Pro";
                case "enterprise": return "Enterprise";
                case "sovereign": return "Sovereign";
                case "internal": return "Internal";
                default: return "Community";
            }
        }

        String summary() {
            StringBuilder sb = new StringBuilder(tierLabel()).append(" · ");
            for (int i = 0; i < allowedStages.size(); i++) {
                if (i > 0) sb.append(" + ");
                sb.append(metaFor(allowedStages.get(i)).displayName);
            }
            return sb.toString();
        }
    }

    private OsEvolution() {}

    static StageMeta metaFor(String stage) {
        String s = normalizeStage(stage);
        if (STAGE_AITHEROS.equals(s)) return META_AITHEROS;
        if (STAGE_UPRIZEOS.equals(s)) return META_UPRIZEOS;
        return META_HOMEOS;
    }

    static String normalizeStage(String raw) {
        if (raw == null) return "";
        String s = raw.trim().toLowerCase(Locale.ROOT);
        if (s.isEmpty()) return "";
        if ("hearth".equals(s) || "home".equals(s) || "homeos".equals(s)
                || "home-os".equals(s) || "home_os".equals(s)
                || "family".equals(s) || "personal".equals(s)) {
            return STAGE_HOMEOS;
        }
        if ("aitheros".equals(s) || "aither".equals(s) || "aither-os".equals(s)
                || "aither_os".equals(s) || "pro".equals(s) || "work".equals(s)
                || "operator".equals(s)) {
            return STAGE_AITHEROS;
        }
        if ("uprizeos".equals(s) || "uprize".equals(s) || "uprize-os".equals(s)
                || "uprize_os".equals(s) || "spatial".equals(s) || "enterprise".equals(s)
                || "gargbot".equals(s)) {
            return STAGE_UPRIZEOS;
        }
        return "";
    }

    static String normalizeTier(String raw) {
        if (raw == null) return "community";
        String s = raw.trim().toLowerCase(Locale.ROOT);
        if (s.isEmpty() || "free".equals(s) || "community".equals(s) || "home".equals(s)) return "community";
        if ("starter".equals(s) || "basic".equals(s)) return "starter";
        if ("builder".equals(s) || "plus".equals(s) || "dev".equals(s)) return "builder";
        if ("pro".equals(s) || "professional".equals(s) || "team".equals(s)) return "professional";
        if ("enterprise".equals(s) || "business".equals(s) || "org".equals(s)) return "enterprise";
        if ("sovereign".equals(s) || "fleet".equals(s)) return "sovereign";
        if ("internal".equals(s) || "owner".equals(s) || "founder".equals(s) || "admin".equals(s)) return "internal";
        return "community";
    }

    static List<String> canonicalStages(List<String> raw) {
        Set<String> seen = new LinkedHashSet<>();
        if (raw != null) {
            for (String item : raw) {
                String n = normalizeStage(item);
                if (!n.isEmpty()) seen.add(n);
            }
        }
        seen.add(STAGE_HOMEOS); // HomeOS is always the fail-closed base stage
        List<String> out = new ArrayList<>();
        for (String st : STAGE_ORDER) {
            if (seen.contains(st)) out.add(st);
        }
        return out;
    }

    /** Compute the entitled OS evolution profile from tier, add-on packs, and explicit overrides. */
    static Profile fromTierAndPacks(String rawTier, List<String> packs,
                                    List<String> explicitStages, String explicitDefault,
                                    boolean platformOwner) {
        String tier = normalizeTier(rawTier);
        List<String> stages = new ArrayList<>();
        String defStage;

        if (platformOwner || "sovereign".equals(tier) || "internal".equals(tier)) {
            stages.add(STAGE_HOMEOS);
            stages.add(STAGE_AITHEROS);
            stages.add(STAGE_UPRIZEOS);
            defStage = STAGE_UPRIZEOS;
            if (platformOwner && "community".equals(tier)) tier = "internal";
        } else if ("professional".equals(tier) || "enterprise".equals(tier)) {
            stages.add(STAGE_HOMEOS);
            stages.add(STAGE_AITHEROS);
            stages.add(STAGE_UPRIZEOS);
            defStage = STAGE_AITHEROS;
        } else if ("starter".equals(tier) || "builder".equals(tier)) {
            stages.add(STAGE_HOMEOS);
            stages.add(STAGE_AITHEROS);
            defStage = STAGE_AITHEROS;
        } else {
            stages.add(STAGE_HOMEOS);
            defStage = STAGE_HOMEOS;
        }

        // Apply explicit os_stages from signed license envelope when present.
        if (explicitStages != null && !explicitStages.isEmpty()) {
            List<String> parsed = new ArrayList<>();
            for (String s : explicitStages) {
                String norm = normalizeStage(s);
                if (!norm.isEmpty()) parsed.add(norm);
            }
            if (!parsed.isEmpty()) {
                stages = parsed;
            }
        }

        // Pack SKUs unlock their matching OS evolution stage.
        List<String> cleanPacks = new ArrayList<>();
        if (packs != null) {
            for (String p : packs) {
                if (p == null) continue;
                String sku = p.trim().toLowerCase(Locale.ROOT);
                if (sku.isEmpty()) continue;
                cleanPacks.add(sku);
                if ("os.homeos".equals(sku) || "os.hearth".equals(sku)) {
                    stages.add(STAGE_HOMEOS);
                } else if ("os.aitheros".equals(sku)) {
                    stages.add(STAGE_AITHEROS);
                } else if ("os.uprizeos".equals(sku) || "uprize.os-agent".equals(sku)) {
                    stages.add(STAGE_UPRIZEOS);
                }
            }
        }

        String normExplicitDef = normalizeStage(explicitDefault);
        if (!normExplicitDef.isEmpty()) {
            defStage = normExplicitDef;
        }
        return new Profile(tier, stages, defStage, cleanPacks, platformOwner);
    }

    /** Fail-closed default profile when offline or unsigned: HomeOS only. */
    static Profile communityDefault() {
        return fromTierAndPacks("community", Collections.emptyList(), Collections.emptyList(), STAGE_HOMEOS, false);
    }

    /**
     * Clamp a requested OS stage to what the owner's license profile actually permits.
     * Never returns an unentitled stage.
     */
    static String resolveStage(String requested, Profile profile) {
        Profile p = profile != null ? profile : communityDefault();
        String norm = normalizeStage(requested);
        if (!norm.isEmpty() && p.canUse(norm)) return norm;
        return p.defaultStage;
    }

    /** Advance to the next licensed OS evolution stage (wraps within allowedStages). */
    static String nextAllowedStage(String current, Profile profile) {
        Profile p = profile != null ? profile : communityDefault();
        List<String> allowed = p.allowedStages;
        if (allowed.size() <= 1) return allowed.get(0);
        String cur = resolveStage(current, p);
        for (int i = 0; i < allowed.size(); i++) {
            if (allowed.get(i).equals(cur)) {
                return allowed.get((i + 1) % allowed.size());
            }
        }
        return p.defaultStage;
    }

    /** Web shell URL on app.aitherium.com for a resolved OS evolution stage. */
    static String webShellUrl(String stage) {
        String s = normalizeStage(stage);
        if (s.isEmpty()) s = STAGE_HOMEOS;
        return AppTabs.ORIGIN + "/?host=android-os&shell=" + s;
    }

    /**
     * Parse either {@code GET /api/profile} JSON or {@code GET /auth/license} JSON (including
     * base64url signed envelope payloads) into an {@link OsEvolution.Profile}.
     */
    static Profile parseProfileJson(String json, boolean platformOwner) {
        if (json == null || json.trim().isEmpty()) {
            return fromTierAndPacks("community", Collections.emptyList(), Collections.emptyList(), "", platformOwner);
        }
        String src = unwrapSignedEnvelopePayload(json);
        String tier = firstNonEmpty(
                jsonStr(src, "license_tier"),
                jsonStr(src, "tier"),
                jsonStr(src, "plan"),
                jsonStr(src, "subscription_tier"));
        if (tier.isEmpty()) {
            String licObj = jsonObjectSlice(src, "license");
            if (!licObj.isEmpty()) {
                tier = firstNonEmpty(jsonStr(licObj, "tier"), jsonStr(licObj, "plan"));
            }
        }
        List<String> packs = new ArrayList<>();
        packs.addAll(jsonStringArray(src, "packs"));
        packs.addAll(jsonStringArray(src, "addons"));
        packs.addAll(jsonStringArray(src, "entitlements"));
        String entObj = jsonObjectSlice(src, "entitlements");
        List<String> explicitStages = new ArrayList<>();
        explicitStages.addAll(jsonStringArray(src, "os_stages"));
        if (!entObj.isEmpty()) {
            explicitStages.addAll(jsonStringArray(entObj, "os_stages"));
            packs.addAll(jsonStringArray(entObj, "packs"));
        }
        String explicitDef = firstNonEmpty(
                jsonStr(src, "default_os_stage"),
                entObj.isEmpty() ? "" : jsonStr(entObj, "default_os_stage"));

        // Also detect platform owner from roles/tenant_id when not already passed in.
        boolean isOwner = platformOwner;
        if (!isOwner) {
            List<String> roles = new ArrayList<>(jsonStringArray(src, "roles"));
            String singleRole = jsonStr(src, "role");
            if (!singleRole.isEmpty()) roles.add(singleRole);
            String tenant = firstNonEmpty(jsonStr(src, "tenant_id"), jsonStr(src, "tenant"));
            isOwner = AppTabs.platformOwner(roles, tenant);
        }
        return fromTierAndPacks(tier, packs, explicitStages, explicitDef, isOwner);
    }

    /** If {@code json} is a signed license envelope {"payload":"<b64url>",...}, decode payload JSON. */
    private static String unwrapSignedEnvelopePayload(String json) {
        String payload = jsonStr(json, "payload");
        if (payload.isEmpty() || payload.startsWith("{")) return json;
        try {
            byte[] decoded = Base64.getUrlDecoder().decode(payload);
            String inner = new String(decoded, StandardCharsets.UTF_8).trim();
            if (inner.startsWith("{") && inner.endsWith("}")) return inner;
        } catch (IllegalArgumentException ignored) {
            // Not base64url; fall through to top-level json
        }
        return json;
    }

    /** Encode/decode pack lists cleanly in SharedPreferences without external libraries. */
    static String joinPacks(List<String> packs) {
        if (packs == null || packs.isEmpty()) return "";
        StringBuilder sb = new StringBuilder();
        for (String p : packs) {
            if (p == null || p.trim().isEmpty()) continue;
            if (sb.length() > 0) sb.append(',');
            sb.append(p.trim().toLowerCase(Locale.ROOT));
        }
        return sb.toString();
    }

    static List<String> splitPacks(String csv) {
        if (csv == null || csv.trim().isEmpty()) return Collections.emptyList();
        List<String> out = new ArrayList<>();
        for (String part : csv.split(",")) {
            String s = part.trim().toLowerCase(Locale.ROOT);
            if (!s.isEmpty()) out.add(s);
        }
        return out;
    }

    private static String firstNonEmpty(String... vals) {
        for (String v : vals) {
            if (v != null && !v.trim().isEmpty()) return v.trim();
        }
        return "";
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

    private static String jsonObjectSlice(String obj, String key) {
        int i = findKeyValueStart(obj, key);
        if (i < 0 || i >= obj.length() || obj.charAt(i) != '{') return "";
        int end = findMatching(obj, i, '{', '}');
        return end < 0 ? "" : obj.substring(i, end + 1);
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
}
