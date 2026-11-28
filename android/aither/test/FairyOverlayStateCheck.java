package com.aitherium.aither;

/** Exit 0 when the floating fairy reads the SAME decision snapshot the web fairy does
 *  (open-card count, urgency, speaking) and never fakes a reading from a bad body. */
public class FairyOverlayStateCheck {
    static int bad = 0;

    static void eq(String what, Object got, Object want) {
        if (!String.valueOf(got).equals(String.valueOf(want))) {
            System.out.println("FAIL " + what + ": got " + got + ", want " + want);
            bad++;
        }
    }

    public static void main(String[] a) {
        FairyOverlayState zero = FairyOverlayState.empty();
        eq("empty count", zero.cards, 0);
        eq("empty label", zero.label(), "🧚");
        eq("empty not attention", zero.attention, false);
        eq("empty description", zero.description(), "Aither fairy: tap to open Aither, drag to move");

        String snap = "{\"decisions\":["
                + "{\"id\":\"c1\",\"status\":\"open\",\"urgency\":\"critical\",\"title\":\"Approve {x}\"},"
                + "{\"id\":\"c2\",\"status\":\"open\",\"urgency\":\"normal\"},"
                + "{\"id\":\"c3\",\"status\":\"answered\",\"urgency\":\"critical\"}"
                + "]}";
        FairyOverlayState two = FairyOverlayState.parse(snap, false);
        eq("two open", two.cards, 2);
        eq("critical needs you", two.attention, true);
        eq("label count", two.label(), "🧚 2");
        eq("description names needs you", two.description(),
                "Aither fairy: tap to open Aither, drag to move, 2 cards waiting, needs you");

        FairyOverlayState high = FairyOverlayState.parse(
                "{\"decisions\":[{\"status\":\"open\",\"urgency\":\"high\"}]}", false);
        eq("high needs you", high.attention, true);
        eq("high count", high.cards, 1);

        FairyOverlayState calm = FairyOverlayState.parse(
                "{\"decisions\":[{\"status\":\"open\",\"urgency\":\"normal\"},{\"status\":\"open\",\"urgency\":\"low\"}]}", false);
        eq("normal/low not attention", calm.attention, false);
        eq("normal/low count", calm.cards, 2);

        // a closed card alone is not a card; the fairy returns to plain
        FairyOverlayState closed = FairyOverlayState.parse(
                "{\"decisions\":[{\"status\":\"answered\"}]}", false);
        eq("closed count", closed.cards, 0);
        eq("closed label", closed.label(), "🧚");
        eq("closed not attention", closed.attention, false);

        // no status at all counts as open (the snapshot lists open cards)
        eq("no status open", FairyOverlayState.parse("{\"decisions\":[{\"id\":\"x\"}]}", false).cards, 1);

        // malformed / unreachable bodies never fake a reading
        eq("null body", FairyOverlayState.parse(null, false).cards, 0);
        eq("empty body", FairyOverlayState.parse("", false).cards, 0);
        eq("not json", FairyOverlayState.parse("<html>503</html>", false).cards, 0);
        eq("empty decisions", FairyOverlayState.parse("{\"decisions\":[]}", false).cards, 0);
        eq("null decisions", FairyOverlayState.parse("{\"decisions\":null}", false).cards, 0);

        // a brace inside a string does not split the card
        eq("brace in string", FairyOverlayState.parse(
                "{\"decisions\":[{\"id\":\"a}b\",\"status\":\"open\"}]}", false).cards, 1);

        // speaking rides the same state (AitherSay's playback), label unchanged
        FairyOverlayState saying = calm.withSpeaking(true);
        eq("speaking flag", saying.speaking, true);
        eq("speaking keeps count", saying.cards, 2);
        eq("speaking label", saying.label(), "🧚 2");
        eq("speaking description", saying.description(),
                "Aither fairy: tap to open Aither, drag to move, 2 cards waiting, speaking");
        eq("attention needs a card", new FairyOverlayState(0, true, false).attention, false);

        // compact badge text for the luminous orb UI (no emoji, caps at 9+)
        eq("badge zero", zero.badgeText(), "");
        eq("badge one", high.badgeText(), "1");
        eq("badge two", two.badgeText(), "2");
        eq("badge nine", new FairyOverlayState(9, false, false).badgeText(), "9");
        eq("badge overflow", new FairyOverlayState(12, true, false).badgeText(), "9+");

        // interactive overlay items + options parsing
        String richSnap = "{\"decisions\":[{"
                + "\"id\":\"d-ag1\",\"status\":\"open\",\"urgency\":\"high\",\"title\":\"Ship v0.5.6?\","
                + "\"summary\":\"Waiting on Antigravity\",\"source\":{\"agent\":\"antigravity\"},"
                + "\"options\":[{\"key\":\"ans:1\",\"label\":\"Ship now\"},{\"key\":\"later\",\"label\":\"Later\"}]"
                + "}]}";
        FairyOverlayState rich = FairyOverlayState.parse(richSnap, false);
        eq("rich items size", rich.items.size(), 1);
        eq("rich id", rich.items.get(0).id, "d-ag1");
        eq("rich title", rich.items.get(0).title, "Ship v0.5.6?");
        eq("rich agent", rich.items.get(0).agent, "antigravity");
        eq("rich opts size", rich.items.get(0).options.size(), 2);
        eq("rich opt0 key", rich.items.get(0).options.get(0).key, "ans:1");
        eq("rich opt0 label", rich.items.get(0).options.get(0).label, "Ship now");

        // Antigravity & fleet sessions parsing (waiting ranked first, then working, then idle)
        String sessSnap = "{\"sessions\":["
                + "{\"id\":\"s-idle\",\"title\":\"Old tab\",\"harness_label\":\"Antigravity\",\"status\":\"idle\",\"last_activity_summary\":\"(transcript not found)\",\"last_prompt\":\"hello\"},"
                + "{\"id\":\"s-work\",\"title\":\"Fixing orb\",\"harness_label\":\"Antigravity\",\"status\":\"working\",\"last_activity_summary\":\"running javac\"},"
                + "{\"id\":\"s-wait\",\"title\":\"Ask user\",\"harness_label\":\"Antigravity\",\"status\":\"waiting-permission\",\"waiting_for\":\"ask_question\"}"
                + "]}";
        java.util.List<FairyOverlayState.SessionItem> sess = FairyOverlayState.parseSessions(sessSnap);
        eq("sessions count", sess.size(), 3);
        eq("waiting first", sess.get(0).id, "s-wait");
        eq("working second", sess.get(1).id, "s-work");
        eq("idle third", sess.get(2).id, "s-idle");
        eq("idle fallback prompt", sess.get(2).detail, "hello");
        FairyOverlayState withSess = rich.withSessions(sess);
        eq("active session count", withSess.activeSessionCount(), 2);
        eq("any session waiting", withSess.anySessionWaiting(), true);
        eq("jsonQuote escapes", FairyOverlayState.jsonQuote("a\"b\\c\nd"), "\"a\\\"b\\\\c\\nd\"");

        // withCards preserves items, speaking, and sessions
        FairyOverlayState withCards = withSess.withSpeaking(true).withCards(3, false);
        eq("withCards count", withCards.cards, 3);
        eq("withCards keeps speaking", withCards.speaking, true);
        eq("withCards keeps items", withCards.items.size(), 1);
        eq("withCards keeps sessions", withCards.sessions.size(), 3);

        // OptionItem falls back to key when label is empty; parseOptions caps at 4
        String optSnap = "{\"decisions\":[{\"id\":\"d-opt\",\"status\":\"open\",\"options\":["
                + "{\"key\":\"k1\",\"label\":\"\"},"
                + "{\"key\":\"k2\",\"label\":\"Two\"},"
                + "{\"key\":\"k3\",\"label\":\"Three\"},"
                + "{\"key\":\"k4\",\"label\":\"Four\"},"
                + "{\"key\":\"k5\",\"label\":\"Five\"}"
                + "]}]}";
        FairyOverlayState optState = FairyOverlayState.parse(optSnap, false);
        eq("options capped at 4", optState.items.get(0).options.size(), 4);
        eq("empty label falls back to key", optState.items.get(0).options.get(0).label, "k1");

        // parse counts all open cards even while capping detailed items at 12
        StringBuilder many = new StringBuilder("{\"decisions\":[");
        for (int i = 0; i < 15; i++) {
            if (i > 0) many.append(',');
            many.append("{\"id\":\"d").append(i).append("\",\"status\":\"open\"}");
        }
        many.append("]}");
        FairyOverlayState manyState = FairyOverlayState.parse(many.toString(), false);
        eq("many cards total", manyState.cards, 15);
        eq("many items capped", manyState.items.size(), 12);
        eq("many badge overflow", manyState.badgeText(), "9+");

        // parseSessions caps at 10 while prioritizing waiting > working > idle
        StringBuilder manySess = new StringBuilder("{\"sessions\":[");
        for (int i = 0; i < 12; i++) {
            if (i > 0) manySess.append(',');
            String st = i == 11 ? "waiting" : (i == 10 ? "working" : "idle");
            manySess.append("{\"id\":\"s").append(i).append("\",\"status\":\"").append(st).append("\"}");
        }
        manySess.append("]}");
        java.util.List<FairyOverlayState.SessionItem> cappedSess = FairyOverlayState.parseSessions(manySess.toString());
        eq("sessions capped at 10", cappedSess.size(), 10);
        eq("sessions cap keeps waiting first", cappedSess.get(0).id, "s11");
        eq("sessions cap keeps working second", cappedSess.get(1).id, "s10");

        // T5-G6: field() must be scoped to top-level depth 1; nested sub-objects cannot shadow id/title/status/urgency
        String nestedFirst = "{\"decisions\":[{"
                + "\"source\":{\"id\":\"WRONG_NESTED_ID\",\"title\":\"WRONG_NESTED_TITLE\",\"status\":\"answered\",\"urgency\":\"low\",\"agent\":\"antigravity\"},"
                + "\"id\":\"REAL_ID\",\"title\":\"REAL_TITLE\",\"status\":\"open\",\"urgency\":\"critical\",\"summary\":\"Note with \\\"id\\\":\\\"FAKE\\\"\""
                + "}]}";
        FairyOverlayState nested = FairyOverlayState.parse(nestedFirst, false);
        eq("nested source does not drop open card", nested.cards, 1);
        eq("nested source does not drop attention", nested.attention, true);
        eq("nested source does not shadow id", nested.items.get(0).id, "REAL_ID");
        eq("nested source does not shadow title", nested.items.get(0).title, "REAL_TITLE");
        eq("nested source still supplies agent fallback", nested.items.get(0).agent, "antigravity");

        String nestedSessJson = "{\"sessions\":[{"
                + "\"meta\":{\"id\":\"WRONG_SESS_ID\",\"title\":\"WRONG_SESS_TITLE\",\"status\":\"idle\"},"
                + "\"id\":\"REAL_SESS_ID\",\"title\":\"REAL_SESS_TITLE\",\"status\":\"waiting\",\"harness\":\"claude\""
                + "}]}";
        java.util.List<FairyOverlayState.SessionItem> nestedSess = FairyOverlayState.parseSessions(nestedSessJson);
        eq("nested session count", nestedSess.size(), 1);
        eq("nested session id", nestedSess.get(0).id, "REAL_SESS_ID");
        eq("nested session title", nestedSess.get(0).title, "REAL_SESS_TITLE");
        eq("nested session status", nestedSess.get(0).status, "waiting");

        // T5-G7: mobile defaultRolodex excludes desktop-only darkmatters
        java.util.List<FairyOverlayState.RolodexItem> defRolodex = FairyOverlayState.defaultRolodex();
        boolean hasDarkMatters = false;
        for (FairyOverlayState.RolodexItem ri : defRolodex) {
            if ("darkmatters".equals(ri.id) || "darkmatters".equals(ri.target)) hasDarkMatters = true;
        }
        eq("defaultRolodex omits darkmatters", hasDarkMatters, false);

        // T5-R2-1: depth-scoped array & boolean parsing across decisions, options, sessions, and rolodex
        String nestedOptsSnap = "{\"decisions\":[{"
                + "\"id\":\"D2\",\"status\":\"open\","
                + "\"source\":{\"options\":[{\"key\":\"evil_opt\",\"label\":\"Evil\"}]},"
                + "\"options\":[{\"key\":\"real_opt\",\"label\":\"Real\"}]"
                + "}]}";
        FairyOverlayState nestedOpts = FairyOverlayState.parse(nestedOptsSnap, false);
        eq("nested options size", nestedOpts.items.size(), 1);
        eq("nested source options ignored", nestedOpts.items.get(0).options.get(0).key, "real_opt");

        String nestedDecisionsSnap = "{\"meta\":{\"decisions\":[]},\"decisions\":[{\"id\":\"D3\",\"status\":\"open\",\"title\":\"Real D3\"}]}";
        FairyOverlayState nestedDecisions = FairyOverlayState.parse(nestedDecisionsSnap, false);
        eq("nested meta decisions ignored", nestedDecisions.cards, 1);
        eq("nested meta decisions title", nestedDecisions.items.get(0).title, "Real D3");

        String nestedSessOuter = "{\"meta\":{\"sessions\":[]},\"sessions\":[{\"id\":\"S3\",\"status\":\"working\",\"title\":\"Real S3\"}]}";
        java.util.List<FairyOverlayState.SessionItem> nestedOuterSess = FairyOverlayState.parseSessions(nestedSessOuter);
        eq("nested meta sessions ignored", nestedOuterSess.size(), 1);
        eq("nested meta sessions id", nestedOuterSess.get(0).id, "S3");

        String rolodexSnap = "{\"meta\":{\"rolodex\":[{\"id\":\"evil\",\"title\":\"Evil\",\"kind\":\"app\",\"target\":\"bad\",\"favorite\":true}]},"
                + "\"preferences\":{\"rolodex\":["
                + "{\"id\":\"a\",\"title\":\"NestedFavFalse\",\"kind\":\"app\",\"target\":\"briefing\",\"meta\":{\"favorite\":true},\"favorite\":false},"
                + "{\"id\":\"b\",\"title\":\"SpaceFavTrue\",\"kind\":\"app\",\"target\":\"hearth\",\"favorite\" : true}"
                + "]}}";
        java.util.List<FairyOverlayState.RolodexItem> rolodex = FairyOverlayState.parseRolodex(rolodexSnap);
        eq("rolodex size", rolodex.size(), 2);
        eq("rolodex favorite space true sorted first", rolodex.get(0).id, "b");
        eq("rolodex favorite space true", rolodex.get(0).favorite, true);
        eq("rolodex nested favorite false second", rolodex.get(1).id, "a");
        eq("rolodex nested favorite false", rolodex.get(1).favorite, false);

        if (bad == 0) System.out.println("FairyOverlayStateCheck: OK");
        System.exit(bad == 0 ? 0 : 1);
    }
}
