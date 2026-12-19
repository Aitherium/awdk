package com.aitherium.aither;

/** Pure-Java desktop JVM check for FamilyApps closed allowlist, policy gates, and SHA256SUMS parsing. */
public final class FamilyAppsCheck {
    private static void check(boolean cond, String msg) {
        if (!cond) throw new AssertionError("FAIL: " + msg);
    }

    public static void main(String[] args) {
        check(FamilyApps.spec("openaw") != null, "openaw in catalog");
        check("org.openaw.app".equals(FamilyApps.spec("openaw").packageName), "openaw package");
        check("openaw-0.1.0.apk".equals(FamilyApps.spec("openaw").apkName("0.1.0")), "openaw apk name");
        check(FamilyApps.spec("evil.apk") == null, "unknown app refused");

        // Policy gates
        check(!FamilyApps.policyBlock("openaw", true, false, true).isEmpty(), "store build refused");
        check(!FamilyApps.policyBlock("openaw", false, true, true).isEmpty(), "child device refused");
        check(!FamilyApps.policyBlock("openaw", false, false, false).isEmpty(), "debug build refused");
        check(!FamilyApps.policyBlock("unknown", false, false, true).isEmpty(), "unknown key refused");
        check(FamilyApps.policyBlock("openaw", false, false, true).isEmpty(), "valid adult release allowed");

        // SHA256SUMS parser
        String sha = "968409c20b15ca9da9cae572b9700bb4a54d13fd416efe2a3fb9e27e8ec44b34";
        String sums = sha + " *openaw-0.1.0.apk\n" + sha + "  other.apk\n";
        check(sha.equals(FamilyApps.parseSha256Sums(sums, "openaw-0.1.0.apk")), "star format parsed");
        check("".equals(FamilyApps.parseSha256Sums(sums, "missing.apk")), "missing returns empty");
        check("".equals(FamilyApps.parseSha256Sums("not-hex *openaw-0.1.0.apk\n", "openaw-0.1.0.apk")), "bad hex refused");

        System.out.println("FamilyAppsCheck: ALL PASSED");
    }
}
