package com.aitherium.aither;

/**
 * Pure-Java unit tests for MeshRemote (shared by phone and Wear OS apps).
 *   javac --release 11 -d out src/com/aitherium/aither/MeshRemote.java test/MeshRemoteCheck.java
 *   java -cp out com.aitherium.aither.MeshRemoteCheck
 */
public final class MeshRemoteCheck {
    private static int fails;

    private static void eq(String what, Object got, Object want) {
        boolean ok = want == null ? got == null : want.equals(got);
        if (!ok) {
            fails++;
            System.out.println("FAIL " + what + ": got " + got + ", want " + want);
        }
    }

    public static void main(String[] args) {
        // Private mesh host allowlist: Tailscale 100.64/10, RFC1918, .ts.net, .local ONLY
        eq("tailscale spark", MeshRemote.isPrivateMeshHost("100.64.0.38"), true);
        eq("tailscale pc", MeshRemote.isPrivateMeshHost("100.127.255.254"), true);
        eq("not tailscale 100.128", MeshRemote.isPrivateMeshHost("100.128.0.1"), false);
        eq("lan 192.168", MeshRemote.isPrivateMeshHost("192.168.1.125"), true);
        eq("lan 10", MeshRemote.isPrivateMeshHost("10.0.0.5"), true);
        eq("lan 172.16", MeshRemote.isPrivateMeshHost("172.16.4.2"), true);
        eq("lan 172.32 denied", MeshRemote.isPrivateMeshHost("172.32.0.1"), false);
        eq("ts.net", MeshRemote.isPrivateMeshHost("dgx-spark.tail123.ts.net"), true);
        eq("local", MeshRemote.isPrivateMeshHost("dgx-spark.local"), true);
        eq("public domain denied", MeshRemote.isPrivateMeshHost("app.aitherium.com"), false);
        eq("public ip denied", MeshRemote.isPrivateMeshHost("8.8.8.8"), false);
        eq("evil path denied", MeshRemote.isPrivateMeshHost("100.64.0.38/foo"), false);

        // Hub URL normalization
        eq("hub with port", MeshRemote.normalizeHubUrl("https://100.64.0.38:9448"), "https://100.64.0.38:9448");
        eq("hub default port", MeshRemote.normalizeHubUrl("100.64.0.38"), "https://100.64.0.38:9448");
        eq("http refused", MeshRemote.normalizeHubUrl("http://100.64.0.38:9448"), "");
        eq("public hub refused", MeshRemote.normalizeHubUrl("https://evil.example:9448"), "");

        // QR / deep-link pairing parser
        MeshRemote.Pair p1 = MeshRemote.parsePairUrl("https://100.64.0.38:9448/?token=AbCdEf0123456789");
        eq("qr hub", p1 != null ? p1.hub : null, "https://100.64.0.38:9448");
        eq("qr token", p1 != null ? p1.token : null, "AbCdEf0123456789");

        MeshRemote.Pair p2 = MeshRemote.parsePairUrl(
                "aither://mesh?hub=https%3A%2F%2F100.64.0.46%3A9449&token=MySecretToken_99&node=pc");
        eq("deep link hub", p2 != null ? p2.hub : null, "https://100.64.0.46:9449");
        eq("deep link token", p2 != null ? p2.token : null, "MySecretToken_99");
        eq("deep link node", p2 != null ? p2.node : null, "pc");

        eq("bad public pair", MeshRemote.parsePairUrl("https://evil.example/?token=AbCdEf0123456789"), null);
        eq("short token refused", MeshRemote.parsePairUrl("https://100.64.0.38:9448/?token=short"), null);

        // Voice intent detection
        MeshRemote.IntentRoute r1 = MeshRemote.routeIntent("On the Spark, how much memory is free?");
        eq("spark route", r1.node, "dgx-spark");
        eq("spark mesh", r1.meshRelevant, true);
        eq("spark no posture", r1.posture, "");

        MeshRemote.IntentRoute r2 = MeshRemote.routeIntent("Switch the DGX Spark to heavy MoE");
        eq("switch node", r2.node, "dgx-spark");
        eq("switch posture", r2.posture, "heavy-moe");

        MeshRemote.IntentRoute r3 = MeshRemote.routeIntent("On my PC, run a quick check");
        eq("pc route", r3.node, "pc");
        eq("pc mesh", r3.meshRelevant, true);

        MeshRemote.IntentRoute r4 = MeshRemote.routeIntent("What is the weather in Portland?");
        eq("plain not mesh", r4.meshRelevant, false);
        eq("plain node", r4.node, "");

        MeshRemote.IntentRoute r5 = MeshRemote.routeIntent("Check GPU status on awnix0");
        eq("awnix0 route", r5.node, "awnix0");
        eq("awnix0 mesh", r5.meshRelevant, true);
        eq("awnix0 alias", MeshRemote.normalizeNode("5070", "auto"), "awnix0");
        eq("laptop alias", MeshRemote.normalizeNode("laptop", "auto"), "awnix0");

        MeshRemote.IntentRoute r6 = MeshRemote.routeIntent("On my laptop, check git status");
        eq("laptop route", r6.node, "awnix0");
        eq("laptop mesh", r6.meshRelevant, true);

        MeshRemote.IntentRoute r7 = MeshRemote.routeIntent("On my phone, check battery");
        eq("phone route", r7.node, "phone");
        eq("phone mesh", r7.meshRelevant, true);

        // Omni-Duplex WSS URL builder (strict private mesh boundary)
        eq("omni wss ok", MeshRemote.omniWsUrl("https://100.64.0.1:9448", "AbCdEf0123456789"),
                "wss://100.64.0.1:9448/ws/omni/duplex?token=AbCdEf0123456789");
        eq("omni wss public refused", MeshRemote.omniWsUrl("https://evil.example:9448", "AbCdEf0123456789"), "");
        eq("omni wss short token refused", MeshRemote.omniWsUrl("https://100.64.0.2:9449", "bad"), "");

        // JSON builders
        eq("chat body", MeshRemote.chatBody("hi \"there\"", "spark", true),
                "{\"text\":\"hi \\\"there\\\"\",\"node\":\"dgx-spark\",\"speak\":true}");
        eq("posture body", MeshRemote.postureBody("heavy-moe", "auto"),
                "{\"posture\":\"heavy-moe\",\"node\":\"dgx-spark\"}");
        eq("invalid posture", MeshRemote.postureBody("rm -rf", "dgx-spark"), "");

        // No hardcoded dead default hub IPs
        eq("empty default primary hub", MeshRemote.DEFAULT_PRIMARY_HUB, "");
        eq("empty default fallback hub", MeshRemote.DEFAULT_FALLBACK_HUB, "");

        // Dead-hub exponential circuit breaker cooldowns (2m -> 5m -> 15m -> 30m cap)
        eq("cooldown 0", MeshRemote.cooldownMs(0), 0L);
        eq("cooldown 1", MeshRemote.cooldownMs(1), 120_000L);
        eq("cooldown 2", MeshRemote.cooldownMs(2), 300_000L);
        eq("cooldown 3", MeshRemote.cooldownMs(3), 900_000L);
        eq("cooldown cap", MeshRemote.cooldownMs(9), 1_800_000L);
        eq("cooling down true", MeshRemote.isCoolingDown(2000L, 1000L), true);
        eq("cooling down false", MeshRemote.isCoolingDown(1000L, 2000L), false);

        // Dynamic node IDs accepted, malicious paths/shell strings rejected
        eq("dynamic peer valid", MeshRemote.validNode("homelab-m4.node"), true);
        eq("bad peer traversal", MeshRemote.validNode("../pc"), false);
        eq("bad peer space", MeshRemote.validNode("pc; rm -rf"), false);

        // Offline RTX 5090 PC auto-reroutes to an online peer instead of stalling
        java.util.List<MeshRemote.PeerSummary> peers = java.util.Arrays.asList(
                new MeshRemote.PeerSummary("pc", "PC 5090", false, "", "", "RTX 5090", 0.0,
                        java.util.Collections.emptyList(), ""),
                new MeshRemote.PeerSummary("awnix0", "awnix0 (5070)", true, "skydive-4b-omni",
                        "AitherBits-4B-v3-Omni", "RTX 5070", 11.2,
                        java.util.Arrays.asList("auto", "skydive-4b-omni", "aithercore-14b-molora", "custom-edge-4b"),
                        "https://100.64.0.99:9448")
        );
        MeshRemote.TargetResolution trDeadPc = MeshRemote.resolveTarget("pc", "", peers);
        eq("dead pc rerouted", trDeadPc.rerouted, true);
        eq("dead pc -> online peer", trDeadPc.target, "awnix0");
        eq("dead pc reason mentions offline", trDeadPc.reason.contains("offline"), true);

        MeshRemote.TargetResolution trOnline = MeshRemote.resolveTarget("awnix0", "", peers);
        eq("online peer kept", trOnline.rerouted, false);
        eq("online peer target", trOnline.target, "awnix0");

        // Dynamic posture target never hardcodes offline/missing dgx-spark
        eq("posture target skips dead pc", MeshRemote.resolvePostureTarget("pc", peers), "awnix0");
        eq("posture target from auto picks online", MeshRemote.resolvePostureTarget("auto", peers), "awnix0");
        eq("dynamic posture body allows modern omni",
                MeshRemote.postureBody("skydive-4b-omni", "auto", peers),
                "{\"posture\":\"skydive-4b-omni\",\"node\":\"awnix0\"}");
        eq("dynamic posture body allows peer-advertised slug",
                MeshRemote.postureBody("custom-edge-4b", "awnix0", peers),
                "{\"posture\":\"custom-edge-4b\",\"node\":\"awnix0\"}");
        eq("dynamic posture rejects injection",
                MeshRemote.postureBody("skydive; id", "awnix0", peers), "");

        // Spoken modern posture voice intent detection
        MeshRemote.IntentRoute rOmni = MeshRemote.routeIntent("Switch awnix0 to AitherBits Omni");
        eq("omni intent node", rOmni.node, "awnix0");
        eq("omni intent posture", rOmni.posture, "skydive-4b-omni");

        MeshRemote.IntentRoute rCore14 = MeshRemote.routeIntent("Use AitherCore 14B MoLoRA on the Spark");
        eq("14b intent node", rCore14.node, "dgx-spark");
        eq("14b intent posture", rCore14.posture, "aithercore-14b-molora");

        MeshRemote.IntentRoute rMeshOnly = MeshRemote.routeIntent("Switch laptop to mesh only");
        eq("mesh-only node", rMeshOnly.node, "awnix0");
        eq("mesh-only posture", rMeshOnly.posture, "mesh-only");

        // Pure-Java Identity /v1/nodes parser
        String idJson = "{\"nodes\":["
                + "{\"node_id\":\"pc\",\"hostname\":\"rtx5090-pc\",\"status\":\"offline\",\"gpu_name\":\"RTX 5090\"},"
                + "{\"node_id\":\"awnix0\",\"hostname\":\"awnix0\",\"status\":\"online\","
                + "\"model_posture\":\"skydive-4b-omni\",\"active_model\":\"AitherBits-4B-v3-Hadamard-PTQ2_A32.gguf\","
                + "\"tailscale_ip\":\"100.64.0.77\",\"free_gib\":9.5,"
                + "\"available_postures\":[\"auto\",\"skydive-4b-omni\",\"aithercore-8b\"]}"
                + "]}";
        java.util.List<MeshRemote.PeerSummary> parsed = MeshRemote.parseIdentityNodes(idJson);
        eq("identity nodes count", parsed.size(), 2);
        eq("identity pc offline", parsed.get(0).online, false);
        eq("identity awnix0 online", parsed.get(1).online, true);
        eq("identity awnix0 posture", parsed.get(1).posture, "skydive-4b-omni");
        eq("identity awnix0 hub url", parsed.get(1).hubUrl, "https://100.64.0.77:9448");
        eq("identity awnix0 avail count", parsed.get(1).availablePostures.size(), 3);

        if (fails > 0) {
            System.out.println(fails + " FAILED");
            System.exit(1);
        }
        System.out.println("MeshRemoteCheck OK");
    }
}
