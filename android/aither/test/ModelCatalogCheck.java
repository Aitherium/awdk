package com.aitherium.aither;

/**
 * Pure-Java desktop JVM check for ModelCatalog:
 * - All 5 catalog entries (bonsai-1.7b, aitherbits-4b-v3-omni, aithercore-3b-ptq2,
 *   aithercore-3b-mixed, aitherbits-4b-v2) have exact verified byte counts, 64-char SHA-256s,
 *   consistent part sums, and valid companion omni assets (mmproj + whisper + audioproj + lora).
 * - Honest runnable gate: PTQ2_A32 / Q8_0+PTQ2_A32 / PTQ1_0 models are runnable ONLY when
 *   hasAwzealEngine is true; llama.cpp-only builds fall back safely to bonsai-1.7b.
 * - RAM-aware selector picks aitherbits-4b-v3-omni on 6+ GiB, aithercore-3b-ptq2 on 4-6 GiB,
 *   and bonsai-1.7b on <4 GiB or when awzeal is not bundled.
 * - LAN mesh URL override accepts only private LAN/Tailscale hosts and refuses public/traversal inputs.
 */
public class ModelCatalogCheck {
    static int bad = 0;

    static void eq(String what, Object got, Object want) {
        if (!String.valueOf(got).equals(String.valueOf(want))) {
            System.out.println("FAIL " + what + ": got " + got + ", want " + want);
            bad++;
        }
    }

    public static void main(String[] a) {
        eq("entry count", ModelCatalog.ENTRIES.length, 5);
        for (ModelCatalog.Entry e : ModelCatalog.ENTRIES) {
            eq(e.id + " consistent", e.consistent(), true);
            eq(e.id + " sha length", e.sha256.length(), 64);
            for (ModelCatalog.Part p : e.parts) eq(e.id + " part sha length", p.sha256.length(), 64);
            for (ModelCatalog.Companion c : e.companions) {
                eq(e.id + " companion " + c.role + " consistent", c.consistent(), true);
            }
        }

        // AitherBits-4B-v3-Omni (1.40 GiB PTQ2_A32 + 4 verified companion omni assets)
        ModelCatalog.Entry omni = ModelCatalog.byId("aitherbits-4b-v3-omni");
        eq("omni listed", omni != null, true);
        eq("omni file", omni.file, "AitherBits-4B-v3-Hadamard-PTQ2_A32.gguf");
        eq("omni quant", omni.quant, "PTQ2_A32");
        eq("omni bytes", omni.bytes, 1502550848L);
        eq("omni sha256", omni.sha256, "475215361d12bd5661977426f3c5d2839916cee3aab791e8cc64036e645d3125");
        eq("omni requiresAwzeal", omni.requiresAwzeal, true);
        eq("omni companion count", omni.companions.length, 4);
        eq("omni mmproj", omni.companion("mmproj").bytes, 366894624L);
        eq("omni whisper", omni.companion("whisper").bytes, 83019616L);
        eq("omni audioproj", omni.companion("audioproj").bytes, 27298784L);
        eq("omni lora", omni.companion("lora").bytes, 60976320L);
        eq("omni total bytes", omni.totalBytesWithCompanions(),
                1502550848L + 366894624L + 83019616L + 27298784L + 60976320L);

        // AitherCore-3B-Hadamard-PTQ2_A32
        ModelCatalog.Entry c3p = ModelCatalog.byId("aithercore-3b-ptq2");
        eq("core3b ptq2 listed", c3p != null, true);
        eq("core3b ptq2 quant", c3p.quant, "PTQ2_A32");
        eq("core3b ptq2 bytes", c3p.bytes, 1284525632L);
        eq("core3b ptq2 sha256", c3p.sha256, "b90a25a543821a8748bd8a15696be3f21eed513aba167fbe91127bcfa889b473");

        // AitherCore-3B-Hadamard-Mixed
        ModelCatalog.Entry c3m = ModelCatalog.byId("aithercore-3b-mixed");
        eq("core3b mixed listed", c3m != null, true);
        eq("core3b mixed quant", c3m.quant, "Q8_0+PTQ2_A32");
        eq("core3b mixed bytes", c3m.bytes, 1897942592L);
        eq("core3b mixed sha256", c3m.sha256, "df367e4b25dd40097839ec0be6e8077c6d4a2c165440201fafe8c62aef3c9a71");

        // AitherBits-4B v2 (multi-part GitHub release)
        ModelCatalog.Entry ab = ModelCatalog.byId("aitherbits-4b-v2");
        eq("aitherbits listed", ab != null, true);
        eq("aitherbits quant", ab.quant, "PTQ1_0");
        eq("aitherbits zero PLE", ab.zeroPle, true);
        eq("aitherbits bytes", ab.bytes, 2571373856L);
        eq("aitherbits parts", ab.parts.length, 2);
        eq("aitherbits url", ab.parts[0].url,
                "https://github.com/Aitherium/aitherkvcache/releases/download/aitherbits-4b-v2-ptq1/"
                + "AitherBits-4B-v2-Qwen35-PTQ1_0.gguf.part00");

        // Honest runnable gate (default checked-in build has HAS_AWZEAL_ENGINE = false)
        eq("default HAS_AWZEAL_ENGINE", ModelCatalog.HAS_AWZEAL_ENGINE, false);
        eq("omni not offered without awzeal", ModelCatalog.offerable("aitherbits-4b-v3-omni", false), false);
        eq("omni offered with awzeal", ModelCatalog.offerable("aitherbits-4b-v3-omni", true), true);
        eq("core3b ptq2 offered with awzeal", ModelCatalog.offerable("aithercore-3b-ptq2", true), true);
        eq("core3b mixed offered with awzeal", ModelCatalog.offerable("aithercore-3b-mixed", true), true);
        eq("aitherbits v2 not offered yet", ModelCatalog.offerable("aitherbits-4b-v2"), false);
        eq("aitherbits v2 offered with awzeal", ModelCatalog.offerable("aitherbits-4b-v2", true), true);
        eq("omni engine", omni.engine, "awzeal");
        eq("omni modalities", omni.modalities.length, 3);
        eq("best offerable without awzeal", ModelCatalog.bestOfferableId(false), "bonsai-1.7b");
        eq("best offerable with awzeal", ModelCatalog.bestOfferableId(true), "aitherbits-4b-v3-omni");
        eq("active model offered", ModelCatalog.offerable(ModelCatalog.ACTIVE_ID), true);
        eq("unknown id", ModelCatalog.byId("nope") == null, true);

        // RAM-aware selector
        eq("ram 12G no awzeal -> bonsai", ModelCatalog.recommendedForRamMb(12288, false), "bonsai-1.7b");
        eq("ram 3G awzeal -> bonsai", ModelCatalog.recommendedForRamMb(3072, true), "bonsai-1.7b");
        eq("ram 4G awzeal -> core3b ptq2", ModelCatalog.recommendedForRamMb(4096, true), "aithercore-3b-ptq2");
        eq("ram 6G awzeal -> omni", ModelCatalog.recommendedForRamMb(6144, true), "aitherbits-4b-v3-omni");
        eq("ram 12G awzeal -> omni", ModelCatalog.recommendedForRamMb(12288, true), "aitherbits-4b-v3-omni");

        // LAN mesh URL override
        eq("lan bare ip", ModelCatalog.lanModelUrl("192.168.1.50", omni.file),
                "http://192.168.1.50:8350/family/models/AitherBits-4B-v3-Hadamard-PTQ2_A32.gguf");
        eq("lan tailscale ip+port", ModelCatalog.lanModelUrl("http://100.64.0.3:8350", omni.file),
                "http://100.64.0.3:8350/family/models/AitherBits-4B-v3-Hadamard-PTQ2_A32.gguf");
        eq("lan refuses public", ModelCatalog.lanModelUrl("8.8.8.8", omni.file), "");
        eq("lan refuses traversal", ModelCatalog.lanModelUrl("192.168.1.50", "../secret"), "");
        String[] urls = ModelCatalog.downloadUrls(omni, "192.168.1.50");
        eq("downloadUrls len", urls.length, 2);
        eq("downloadUrls lan first", urls[0],
                "http://192.168.1.50:8350/family/models/AitherBits-4B-v3-Hadamard-PTQ2_A32.gguf");
        eq("downloadUrls hf fallback", urls[1], ModelCatalog.OMNI_HF_URL);

        if (bad > 0) System.exit(1);
        System.out.println("ModelCatalogCheck: ok");
    }
}
