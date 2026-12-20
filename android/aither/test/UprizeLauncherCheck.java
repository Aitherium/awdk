package com.aitherium.aither;

import java.util.List;

/**
 * Pure Java 11 unit tests for native Android UprizeOS radial geometry, deep-link routing,
 * card launcher catalog, ShadowBroker/SalesCompel parsers, and mesh/notification health summary.
 */
public final class UprizeLauncherCheck {
    private static int passed = 0;

    private static void eq(String name, Object got, Object want) {
        if (want == null ? got != null : !want.equals(got)) {
            throw new AssertionError(name + ": got=" + got + " want=" + want);
        }
        passed++;
    }

    private static void check(String name, boolean cond) {
        if (!cond) throw new AssertionError("FAILED: " + name);
        passed++;
    }

    public static void main(String[] args) {
        // 1. Concentric polar hit-testing (center, 4 inner domains, 8 outer wedges, outside)
        float cR = 40f, iR = 90f, oR = 160f;
        UprizeLauncher.Hit hCenter = UprizeLauncher.hitTest(0, 0, cR, iR, oR, 4, 8);
        eq("center-origin-ring", hCenter.ring, UprizeLauncher.Ring.CENTER);
        eq("center-origin-idx", hCenter.index, 0);

        UprizeLauncher.Hit hOut = UprizeLauncher.hitTest(0, -170f, cR, iR, oR, 4, 8);
        eq("outside-ring", hOut.ring, UprizeLauncher.Ring.NONE);

        // Inner ring: 0=top (0,-65), 1=right (65,0), 2=bottom (0,65), 3=left (-65,0)
        UprizeLauncher.Hit in0 = UprizeLauncher.hitTest(0, -65f, cR, iR, oR, 4, 8);
        eq("inner-top-ring", in0.ring, UprizeLauncher.Ring.INNER);
        eq("inner-top-idx", in0.index, 0);
        UprizeLauncher.Hit in1 = UprizeLauncher.hitTest(65f, 0, cR, iR, oR, 4, 8);
        eq("inner-right-idx", in1.index, 1);
        UprizeLauncher.Hit in2 = UprizeLauncher.hitTest(0, 65f, cR, iR, oR, 4, 8);
        eq("inner-bottom-idx", in2.index, 2);
        UprizeLauncher.Hit in3 = UprizeLauncher.hitTest(-65f, 0, cR, iR, oR, 4, 8);
        eq("inner-left-idx", in3.index, 3);

        // Outer ring: 8 wedges every 45 degrees starting at 12 o'clock
        for (int i = 0; i < 8; i++) {
            double rad = Math.toRadians(-90.0 + i * 45.0);
            float dx = (float) Math.cos(rad) * 125f;
            float dy = (float) Math.sin(rad) * 125f;
            UprizeLauncher.Hit hit = UprizeLauncher.hitTest(dx, dy, cR, iR, oR, 4, 8);
            eq("outer-ring-" + i, hit.ring, UprizeLauncher.Ring.OUTER);
            eq("outer-idx-" + i, hit.index, i);
        }

        // 2. Domain & native launcher cards
        eq("domain-count", UprizeLauncher.DOMAINS.length, 4);
        eq("wedge-count", UprizeLauncher.OUTER_WEDGES.length, 8);
        for (UprizeLauncher.DomainSpec d : UprizeLauncher.DOMAINS) {
            List<UprizeLauncher.CardSpec> cards = UprizeLauncher.cardsForDomain(d.id);
            check("domain-has-cards-" + d.id, cards.size() >= 3);
        }
        check("all-cards-nonempty", UprizeLauncher.cardsForDomain("").size() >= 15);

        // 3. Deep-link recognition, skin presets & domain extraction
        check("aither-radial", UprizeLauncher.isUprizeUri("aither://radial"));
        check("aither-uprize", UprizeLauncher.isUprizeUri("aither://uprize"));
        check("aither-uprize-ring", UprizeLauncher.isUprizeUri("aither://uprize?ring=shadowbroker"));
        check("https-uprize", UprizeLauncher.isUprizeUri("https://uprize.aitherium.com/"));
        check("reject-app-host", !UprizeLauncher.isUprizeUri("https://app.aitherium.com/"));
        check("reject-http-uprize", !UprizeLauncher.isUprizeUri("http://uprize.aitherium.com/"));
        check("reject-evil", !UprizeLauncher.isUprizeUri("https://evil.example/uprize"));

        // Shared skin presets: aitheros (dev), uprizeos (staging, zero Aitherium branding), gargbot (prod)
        eq("skin-default", UprizeLauncher.skinFromUri("aither://radial", "aitheros").id, UprizeLauncher.SKIN_AITHEROS);
        eq("skin-uprize-host", UprizeLauncher.skinFromUri("https://uprize.aitherium.com/", "aitheros").id, UprizeLauncher.SKIN_UPRIZEOS);
        eq("skin-uprize-scheme", UprizeLauncher.skinFromUri("aither://uprize", "aitheros").id, UprizeLauncher.SKIN_UPRIZEOS);
        eq("skin-query-gargbot", UprizeLauncher.skinFromUri("aither://radial?skin=gargbot", "aitheros").id, UprizeLauncher.SKIN_GARGBOT);
        eq("skin-cycle-1", UprizeLauncher.nextSkin(UprizeLauncher.AITHEROS).id, UprizeLauncher.SKIN_UPRIZEOS);
        eq("skin-cycle-2", UprizeLauncher.nextSkin(UprizeLauncher.UPRIZEOS).id, UprizeLauncher.SKIN_GARGBOT);
        eq("skin-cycle-3", UprizeLauncher.nextSkin(UprizeLauncher.GARGBOT).id, UprizeLauncher.SKIN_AITHEROS);

        // Verify UprizeOS & GargBot reskins contain ZERO Aither/Aitherium branding in UI strings
        for (UprizeLauncher.SkinPreset nonAither : new UprizeLauncher.SkinPreset[] {
                UprizeLauncher.UPRIZEOS, UprizeLauncher.GARGBOT}) {
            String fields = (nonAither.shortName + " " + nonAither.topBarTitle + " " + nonAither.voiceLabel
                    + " " + nonAither.meshLabel + " " + nonAither.identityLabel + " "
                    + nonAither.assistantTitle + " " + nonAither.composerHint).toLowerCase(java.util.Locale.ROOT);
            check("skin-no-aither-header-" + nonAither.id, !fields.contains("aither"));
            for (UprizeLauncher.WedgeSpec w : UprizeLauncher.outerWedges(nonAither)) {
                check("skin-no-aither-wedge-" + nonAither.id + "-" + w.id,
                        !(w.label + " " + w.subtitle).toLowerCase(java.util.Locale.ROOT).contains("aither"));
            }
            for (UprizeLauncher.CardSpec c : UprizeLauncher.cardsForDomain("", nonAither)) {
                check("skin-no-aither-card-" + nonAither.id + "-" + c.id,
                        !(c.title + " " + c.subtitle).toLowerCase(java.util.Locale.ROOT).contains("aither"));
            }
        }

        eq("dom-default", UprizeLauncher.domainFromUri("aither://uprize"), UprizeLauncher.DOMAIN_BASICS);
        eq("dom-query-sb", UprizeLauncher.domainFromUri("aither://uprize?ring=shadowbroker"), UprizeLauncher.DOMAIN_SHADOWBROKER);
        eq("dom-query-beadspace", UprizeLauncher.domainFromUri("aither://uprize?domain=beadspace"), UprizeLauncher.DOMAIN_AGENTS);
        eq("dom-path-salescompel", UprizeLauncher.domainFromUri("https://uprize.aitherium.com/salescompel"), UprizeLauncher.DOMAIN_ENTERPRISE);
        eq("dom-path-zeroauthy", UprizeLauncher.domainFromUri("https://uprize.aitherium.com/zeroauthy"), UprizeLauncher.DOMAIN_ENTERPRISE);

        // 4. ShadowBroker & SalesCompel parsers
        UprizeLauncher.ShadowBrokerSummary sbEmpty = UprizeLauncher.parseShadowBroker("");
        eq("sb-empty-level", sbEmpty.threatLevel, "GREEN");
        eq("sb-empty-alerts", sbEmpty.activeAlerts, 0);

        UprizeLauncher.ShadowBrokerSummary sb = UprizeLauncher.parseShadowBroker(
                "{\"status\":\"active\",\"threat_level\":\"amber\",\"active_alerts\":2,\"advisories_count\":5,"
                + "\"items\":[{\"severity\":\"high\",\"title\":\"CVE-2026-9001 patch ready\"},"
                + "{\"severity\":\"medium\",\"title\":\"Mesh peer cert rotation due\"}]}");
        eq("sb-status", sb.status, "active");
        eq("sb-level", sb.threatLevel, "AMBER");
        eq("sb-alerts", sb.activeAlerts, 2);
        eq("sb-advisories", sb.advisories, 5);
        eq("sb-headlines-count", sb.headlines.size(), 2);
        check("sb-headline-0", sb.headlines.get(0).contains("[HIGH] CVE-2026-9001"));

        UprizeLauncher.SalesCompelSummary crm = UprizeLauncher.parseSalesCompel(
                "{\"status\":\"live\",\"open_deals\":7,\"pipeline_value\":\"$142k\",\"tasks_due\":3,"
                + "\"deals\":[{\"name\":\"Garg Engineering\",\"stage\":\"Proposal\"}]}");
        eq("crm-status", crm.status, "live");
        eq("crm-deals", crm.openDeals, 7);
        eq("crm-pipeline", crm.pipelineValue, "$142k");
        eq("crm-tasks", crm.tasksDue, 3);
        eq("crm-highlights", crm.highlights.size(), 1);
        eq("crm-highlight-0", crm.highlights.get(0), "Garg Engineering · Proposal");

        // 5. Mesh & Notification health diagnostics
        UprizeLauncher.HealthSnapshot ok = UprizeLauncher.evaluateHealth(
                true, true, true, true, 3, true, "checked now", "lending");
        check("health-ok", ok.healthy);
        check("health-ok-nodes", ok.headline.contains("3 nodes"));
        check("health-ok-duty", ok.detail.contains("on duty (live)"));

        UprizeLauncher.HealthSnapshot paused = UprizeLauncher.evaluateHealth(
                true, true, true, false, 0, true, "never", "waiting: not on Wi-Fi");
        check("health-paused-unhealthy", !paused.healthy);
        check("health-paused-duty", paused.headline.contains("instant alerts paused"));
        check("health-paused-mesh", paused.headline.contains("mesh nodes unreachable"));

        UprizeLauncher.HealthSnapshot noNotif = UprizeLauncher.evaluateHealth(
                false, false, false, false, 0, false, "", "");
        check("health-no-notif", !noNotif.healthy);
        check("health-no-notif-sign", noNotif.headline.contains("sign in required"));
        check("health-no-notif-perm", noNotif.headline.contains("notifications blocked"));

        // 6. HomeOS preset & license-gated OS evolution cycling
        eq("skin-homeos-id", UprizeLauncher.skinForId("hearth").id, UprizeLauncher.SKIN_HOMEOS);
        eq("skin-homeos-alias", UprizeLauncher.skinForId("homeos").id, UprizeLauncher.SKIN_HOMEOS);
        OsEvolution.Profile comm = OsEvolution.communityDefault();
        eq("comm-clamped-to-homeos", UprizeLauncher.resolveSkin(UprizeLauncher.UPRIZEOS, comm).id, UprizeLauncher.SKIN_HOMEOS);
        OsEvolution.Profile pro = OsEvolution.fromTierAndPacks(
                "pro", java.util.Collections.emptyList(), java.util.Collections.emptyList(), "", false);
        eq("pro-allowed-count", UprizeLauncher.allowedSkins(pro).size(), 3);
        eq("pro-next-from-homeos", UprizeLauncher.nextAllowedSkin(UprizeLauncher.HOMEOS, pro).id, UprizeLauncher.SKIN_AITHEROS);

        System.out.println("UprizeLauncherCheck: PASS (" + passed + " assertions) OK");
    }
}
