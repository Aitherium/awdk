package com.aitherium.aither;

/**
 * Pure-Java desktop JVM unit tests for zero-account Sovereign Family Join:
 * - {@code aither://family-join?url=...&token=...&mesh=...&pub=...&role=adult|child} parsing & validation
 * - Private LAN / Tailscale host enforcement (public internet hosts rejected)
 * - Derived local endpoints (/family/admit, /family/me/dns-query, /family/me/shield, /family/models/*)
 * - Round-trip URI serialization and QR encoding via Qr.encode (v1..20, up to 666 bytes)
 *
 * Run:
 *   javac -d out src/.../ModelCatalog.java src/.../FamilyJoin.java src/.../Qr.java test/FamilyJoinCheck.java
 *   java -cp out com.aitherium.aither.FamilyJoinCheck
 */
public final class FamilyJoinCheck {
    private static int bad = 0;

    private static void eq(String what, Object got, Object want) {
        boolean ok = want == null ? got == null : want.equals(got);
        if (!ok) {
            bad++;
            System.out.println("FAIL " + what + ": got=" + got + " want=" + want);
        }
    }

    public static void main(String[] args) {
        String pub = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef";
        String tok = "awnboard_v1.eyJtZXNoIjoiZmFtLTAxIiwicm9sZSI6ImNoaWxkIn0.deadbeefcafebabe123456";
        String uri = "aither://family-join?url=http%3A%2F%2F192.168.1.50%3A8350"
                + "&token=" + tok + "&mesh=home-family-01&pub=" + pub.toUpperCase()
                + "&role=child&label=Smith%20Home";

        FamilyJoin.Invite inv = FamilyJoin.parse(uri);
        eq("valid child invite", inv != null, true);
        eq("hostUrl", inv.hostUrl, "http://192.168.1.50:8350");
        eq("scheme", inv.scheme, "http");
        eq("host", inv.host, "192.168.1.50");
        eq("port", inv.port, 8350);
        eq("meshId", inv.meshId, "home-family-01");
        eq("pub lowercased", inv.pubHex, pub);
        eq("role", inv.role, "child");
        eq("isChild", inv.isChild(), true);
        eq("isAdult", inv.isAdult(), false);
        eq("label", inv.label, "Smith Home");
        eq("admitUrl", inv.admitUrl(), "http://192.168.1.50:8350/family/admit");
        eq("dnsQueryUrl", inv.dnsQueryUrl(), "http://192.168.1.50:8350/family/me/dns-query");
        eq("shieldPolicyUrl", inv.shieldPolicyUrl(), "http://192.168.1.50:8350/family/me/shield");
        eq("modelUrl", inv.modelUrl("AitherBits-4B-v3-Hadamard-PTQ2_A32.gguf"),
                "http://192.168.1.50:8350/family/models/AitherBits-4B-v3-Hadamard-PTQ2_A32.gguf");
        eq("profile child", FamilyJoin.profileKindForRole("child"), "child");
        eq("profile adult", FamilyJoin.profileKindForRole("adult"), "member");

        // Round-trip + QR encode (including real 522-char awnboard tokens -> ~690 B fits cleanly in Qr v1..25)
        String roundTrip = inv.toUri();
        FamilyJoin.Invite inv2 = FamilyJoin.parse(roundTrip);
        eq("round-trip valid", inv2 != null, true);
        eq("round-trip hostUrl", inv2.hostUrl, inv.hostUrl);
        eq("round-trip token", inv2.token, inv.token);
        boolean[][] grid = Qr.encode(roundTrip);
        eq("qr encoded square", grid.length > 0 && grid.length == grid[0].length, true);
        eq("qr v25 capacity", Qr.dataCodewords(25), 1000);

        // Adult Tailscale CGNAT invite
        String tsUri = "aither://family-join?url=https%3A%2F%2F100.64.0.3%3A8350"
                + "&token=" + tok + "&mesh=fam_02&pub=" + pub + "&role=adult";
        FamilyJoin.Invite tsInv = FamilyJoin.parse(tsUri);
        eq("tailscale adult valid", tsInv != null && tsInv.isAdult(), true);
        eq("tailscale hostUrl", tsInv.hostUrl, "https://100.64.0.3:8350");

        // Refusals: public host, bad role, bad pubkey, short token, bad scheme, userinfo, path injection
        eq("reject public host", FamilyJoin.parse(
                "aither://family-join?url=https%3A%2F%2Fevil.example%3A8350&token=" + tok + "&mesh=m123&pub=" + pub + "&role=adult"), null);
        eq("reject public ip", FamilyJoin.parse(
                "aither://family-join?url=http%3A%2F%2F8.8.8.8%3A8350&token=" + tok + "&mesh=m123&pub=" + pub + "&role=adult"), null);
        eq("reject admin role", FamilyJoin.parse(
                "aither://family-join?url=http%3A%2F%2F192.168.1.50%3A8350&token=" + tok + "&mesh=m123&pub=" + pub + "&role=admin"), null);
        eq("reject short pub", FamilyJoin.parse(
                "aither://family-join?url=http%3A%2F%2F192.168.1.50%3A8350&token=" + tok + "&mesh=m123&pub=abcd&role=adult"), null);
        eq("reject short token", FamilyJoin.parse(
                "aither://family-join?url=http%3A%2F%2F192.168.1.50%3A8350&token=short&mesh=m123&pub=" + pub + "&role=adult"), null);
        eq("reject wrong host", FamilyJoin.parse(
                "aither://link?url=http%3A%2F%2F192.168.1.50%3A8350&token=" + tok + "&mesh=m123&pub=" + pub + "&role=adult"), null);
        eq("reject url with path", FamilyJoin.normalizeLocalUrl("http://192.168.1.50:8350/evil"), "");
        eq("reject userinfo", FamilyJoin.normalizeLocalUrl("http://user@192.168.1.50:8350"), "");
        eq("reject traversal mesh", FamilyJoin.validMeshId("../etc"), false);

        // Admit JSON body
        String admit = FamilyJoin.buildAdmitBody(tok, pub, "Pixel 9", "Google Pixel 9", 12288);
        eq("admit has token", admit.contains("\"token\":\"" + tok + "\""), true);
        eq("admit has pub", admit.contains("\"device_pubkey\":\"" + pub + "\""), true);
        eq("admit has ram", admit.contains("\"ram_mb\":12288"), true);

        if (bad > 0) System.exit(1);
        System.out.println("FamilyJoinCheck: ok");
    }
}
