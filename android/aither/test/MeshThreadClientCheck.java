package com.aitherium.aither;

/**
 * Pure-JVM unit check for MeshThreadClient (shared phone + Wear OS continuous thread protocol).
 * Run with: javac --release 11 ... MeshThreadClient.java MeshThreadClientCheck.java && java ... MeshThreadClientCheck
 */
public final class MeshThreadClientCheck {
    private static int passed;

    private static void check(boolean cond, String msg) {
        if (!cond) throw new AssertionError("FAILED: " + msg);
        passed++;
    }

    public static void main(String[] args) {
        // 1. Primary snapshot parsing
        String snapJson = "{"
                + "\"ok\":true,"
                + "\"session_id\":\"primary-david\","
                + "\"latest_seq\":42,"
                + "\"active_speaker\":{\"mode\":\"speak\",\"device_id\":\"fold-1\"},"
                + "\"messages\":["
                + "{\"id\":\"m1\",\"role\":\"user\",\"content\":\"Check Spark GPU\",\"modality\":\"voice\","
                + "\"origin_device\":{\"kind\":\"watch\",\"label\":\"Pixel Watch\"},\"seq\":40},"
                + "{\"id\":\"m2\",\"role\":\"assistant\",\"content\":\"Spark is healthy at 121 GB free.\",\"modality\":\"errand\",\"seq\":41}"
                + "],"
                + "\"errands\":["
                + "{\"errand_id\":\"err-9\",\"status\":\"running\",\"pills\":["
                + "{\"errand_id\":\"err-9\",\"kind\":\"mesh_node\",\"label\":\"Running on DGX Spark\",\"state\":\"running\",\"target_node_label\":\"DGX Spark\"}"
                + "]}"
                + "]}";

        MeshThreadClient.Snapshot s = MeshThreadClient.parsePrimarySnapshot(snapJson);
        check("primary-david".equals(s.sessionId), "sessionId=" + s.sessionId);
        check(s.latestSeq == 42L, "latestSeq=" + s.latestSeq);
        check("speak".equals(s.activeSpeakerMode), "speakerMode=" + s.activeSpeakerMode);
        check("fold-1".equals(s.activeSpeakerDeviceId), "speakerDev=" + s.activeSpeakerDeviceId);
        check(s.turns.size() == 2, "turns=" + s.turns.size());
        check("Pixel Watch".equals(s.turns.get(0).originLabel), "origin=" + s.turns.get(0).originLabel);
        check(s.pills.size() == 1, "pills=" + s.pills.size());
        check(s.pills.get(0).displayLine().contains("Running on DGX Spark"), "pill line=" + s.pills.get(0).displayLine());
        check(MeshThreadClient.compactBadge(s, 64).contains("Running on DGX Spark"), "compactBadge");

        // 2. Voice arbitration & pause-detach guard
        check(MeshThreadClient.shouldSpeakHere("speak", "fold-1", "fold-1"), "should speak on fold-1");
        check(!MeshThreadClient.shouldSpeakHere("speak", "onyx-zero", "fold-1"), "must stay quiet when onyx-zero is speaker");
        check(!MeshThreadClient.shouldSpeakHere("push", "", "fold-1"), "push mode stays quiet");
        check(MeshThreadClient.shouldDetachOnPause(true, "Book hotel in Austin"), "detach when in-flight");
        check(!MeshThreadClient.shouldDetachOnPause(false, "Book hotel in Austin"), "no detach when idle");
        check(!MeshThreadClient.shouldDetachOnPause(true, "   "), "no detach on blank prompt");

        // 3. Request builders
        String pres = MeshThreadClient.buildPresenceBody("primary-david", "fold-1", "phone", "Fold", true, false, true);
        check(pres.contains("\"device_id\":\"fold-1\"") && pres.contains("\"focused\":true"), "presence body=" + pres);

        String err = MeshThreadClient.buildErrandBody("primary-david", "Book flight", "dgx-spark", "voice", true, "watch-pixel", "watch", "Wear Watch");
        check(err.contains("\"detach\":true") && err.contains("\"target_node\":\"dgx-spark\"") && err.contains("\"kind\":\"watch\""), "errand body=" + err);

        String tr = MeshThreadClient.formatTranscript(s.turns, 5);
        check(tr.contains("You [Pixel Watch]: Check Spark GPU") && tr.contains("Aither: Spark is healthy"), "transcript=" + tr);

        // 4. Off-LAN Cloud fallback URL builders (https://app.aitherium.com/api/conversation/*)
        check("https://app.aitherium.com/api/conversation/primary?limit=6&include_errands=true"
                .equals(MeshThreadClient.cloudPrimaryUrl(6)), "cloudPrimaryUrl");
        check("https://app.aitherium.com/api/conversation/presence"
                .equals(MeshThreadClient.cloudPresenceUrl()), "cloudPresenceUrl");
        check("https://app.aitherium.com/api/conversation/errand"
                .equals(MeshThreadClient.cloudErrandUrl()), "cloudErrandUrl");
        String evUrl = MeshThreadClient.cloudEventsUrl("primary-david", "watch-Pixel Watch", 42L);
        check(evUrl.equals("https://app.aitherium.com/api/conversation/events?session_id=primary-david&device_id=watch-Pixel%20Watch&after_seq=42"),
                "cloudEventsUrl=" + evUrl);

        // 5. Cookie bearer extraction for Phone cloud fallback
        check("eyJhbGciOi".equals(MeshThreadClient.extractCookieToken(
                "foo=bar; aither_auth_token=eyJhbGciOi; theme=dark", "aither_auth_token")), "extractCookieToken mid");
        check("tok123".equals(MeshThreadClient.extractCookieToken(
                "aither_auth_token=tok123", "aither_auth_token")), "extractCookieToken solo");
        check("".equals(MeshThreadClient.extractCookieToken(
                "other=abc", "aither_auth_token")), "extractCookieToken missing");
        check("".equals(MeshThreadClient.extractCookieToken(null, "aither_auth_token")), "extractCookieToken null");

        // 6. Live SSE frame parser across all 6 event types
        MeshThreadClient.ThreadEvent turnEv = MeshThreadClient.parseSseEvent("thread_turn",
                "{\"message\":{\"id\":\"m9\",\"role\":\"assistant\",\"content\":\"Flight held.\",\"modality\":\"errand\",\"origin_device\":{\"label\":\"DGX Spark\"},\"seq\":43}}", 43L);
        check(turnEv != null && turnEv.turn != null && "Flight held.".equals(turnEv.turn.content), "parseSseEvent thread_turn");

        MeshThreadClient.ThreadEvent actEv = MeshThreadClient.parseSseEvent("thread_activity",
                "{\"type\":\"thread_activity\",\"errand_id\":\"err-9\",\"kind\":\"mail\",\"label\":\"Checking mail\",\"state\":\"running\",\"target_node_label\":\"PC 5090\"}", 44L);
        check(actEv != null && actEv.pill != null && actEv.pill.displayLine().contains("Checking mail · PC 5090"), "parseSseEvent thread_activity");

        MeshThreadClient.ThreadEvent cancelEv = MeshThreadClient.parseSseEvent("thread_activity",
                "{\"type\":\"thread_activity\",\"errand_id\":\"err-9\",\"kind\":\"general\",\"label\":\"Cancelled\",\"state\":\"cancelled\"}", 44L);
        check(cancelEv != null && cancelEv.pill != null && cancelEv.pill.displayLine().equals("✕ Cancelled"), "parseSseEvent cancelled pill");

        MeshThreadClient.ThreadEvent presEv = MeshThreadClient.parseSseEvent("device_presence",
                "{\"active_speaker\":{\"mode\":\"speak\",\"device_id\":\"watch-pw3\"}}", 45L);
        check(presEv != null && "speak".equals(presEv.activeSpeakerMode) && "watch-pw3".equals(presEv.activeSpeakerDeviceId), "parseSseEvent device_presence");

        MeshThreadClient.ThreadEvent briefEv = MeshThreadClient.parseSseEvent("thread_briefing",
                "{\"message_id\":\"b1\",\"card\":{\"kind\":\"daily_briefing\",\"title\":\"Morning Briefing — 2026-12-14\"},\"markdown\":\"# Good morning\\n3 meetings today.\",\"active_speaker\":{\"mode\":\"push\",\"device_id\":\"\"}}", 46L);
        check(briefEv != null && briefEv.alert != null && "briefing".equals(briefEv.alert.kind)
                && briefEv.alert.displayLine().contains("Morning Briefing") && !briefEv.alert.urgent
                && briefEv.alert.hapticMs() == 20, "parseSseEvent thread_briefing");

        MeshThreadClient.ThreadEvent urgentNudge = MeshThreadClient.parseSseEvent("thread_nudge",
                "{\"message_id\":\"n1\",\"card\":{\"kind\":\"nudge\",\"category\":\"urgent_mail\",\"urgency\":\"urgent\",\"title\":\"Client invoice overdue\",\"body\":\"Needs approval today\"},\"active_speaker\":{\"mode\":\"speak\",\"device_id\":\"watch-pw3\"}}", 47L);
        check(urgentNudge != null && urgentNudge.alert != null && urgentNudge.alert.urgent
                && urgentNudge.alert.displayLine().startsWith("⚠ ") && urgentNudge.alert.hapticMs() == 42
                && "watch-pw3".equals(urgentNudge.activeSpeakerDeviceId), "parseSseEvent urgent thread_nudge");

        MeshThreadClient.ThreadEvent normalNudge = MeshThreadClient.parseSseEvent("thread_nudge",
                "{\"card\":{\"title\":\"PR ready to review\",\"urgency\":\"normal\",\"body\":\"All checks green\"}}", 48L);
        check(normalNudge != null && normalNudge.alert != null && !normalNudge.alert.urgent
                && normalNudge.alert.displayLine().startsWith("● ") && normalNudge.alert.hapticMs() == 18, "parseSseEvent normal thread_nudge");

        MeshThreadClient.ThreadEvent doneEv = MeshThreadClient.parseSseEvent("errand_done",
                "{\"errand_id\":\"err-9\",\"summary\":\"Deployed hotfix to Spark\\nAll tests passed.\",\"artifact_url\":\"https://app.aitherium.com/errands/err-9\"}", 49L);
        check(doneEv != null && doneEv.alert != null && "errand_done".equals(doneEv.alert.kind)
                && doneEv.alert.displayLine().equals("✓ Deployed hotfix to Spark")
                && doneEv.alert.hapticMs() == 28 && "err-9".equals(doneEv.alert.errandId), "parseSseEvent errand_done");

        System.out.println("MeshThreadClientCheck OK (" + passed + " assertions passed)");
    }
}
