package com.aitherium.aither;

/**
 * The on-device model catalogue: which GGUFs this app knows how to fetch, the exact bytes
 * and SHA-256 each must have, and whether the engine shipped in this APK can run it.
 *
 * Pure Java (no android.*), so test/ModelCatalogCheck.java and test/test_model_catalog.py
 * check it on a desktop. LlmService still serves {@link #ACTIVE_ID}; a catalogue entry is
 * only offered for download once its {@code runnable} flag is true.
 *
 * aitherbits-4b-v2 is listed with runnable=false: the llama.cpp pinned by build_llama.py has
 * no reader for the PTQ1_0 tensor type (143), so the phone cannot decode it yet. Flip the
 * flag in the same change that ships a PTQ1_0 engine for Android.
 */
final class ModelCatalog {
    /** What LlmService serves today. */
    static final String ACTIVE_ID = "bonsai-1.7b";

    /** The aitherkvcache release the AitherBits parts are published under. */
    static final String RELEASE_BASE = "https://github.com/Aitherium/aitherkvcache/releases/download/";
    static final String AITHERBITS_RELEASE = "aitherbits-4b-v2-ptq1";

    static final String OMNI_ID = "aitherbits-4b-v3-omni";
    static final String OMNI_FILE = "AitherBits-4B-v3-Hadamard-PTQ2_A32.gguf";
    static final long OMNI_BYTES = 1502550848L;
    static final String OMNI_SHA256 =
            "475215361d12bd5661977426f3c5d2839916cee3aab791e8cc64036e645d3125";
    static final String OMNI_URL =
            "https://huggingface.co/Aitherium/AitherBits-4B-v3-Omni/resolve/main/" + OMNI_FILE;

    static final class Part {
        final String url;
        final long bytes;
        final String sha256;

        Part(String url, long bytes, String sha256) {
            this.url = url;
            this.bytes = bytes;
            this.sha256 = sha256;
        }
    }

    static final class Entry {
        final String id;
        final String label;
        final String file;
        final String quant;
        final boolean zeroPle;
        final boolean runnable;
        final long bytes;
        final String sha256;
        /** In order; the file is the concatenation of the parts. */
        final Part[] parts;
        final String engine;
        final String[] modalities;

        Entry(String id, String label, String file, String quant, boolean zeroPle,
              boolean runnable, long bytes, String sha256, Part[] parts) {
            this(id, label, file, quant, zeroPle, runnable, bytes, sha256, parts,
                    ("PTQ1_0".equals(quant) || "PTQ2_A32".equals(quant)) ? "awzeal" : "llama-server",
                    new String[] {"text"});
        }

        Entry(String id, String label, String file, String quant, boolean zeroPle,
              boolean runnable, long bytes, String sha256, Part[] parts,
              String engine, String[] modalities) {
            this.id = id;
            this.label = label;
            this.file = file;
            this.quant = quant;
            this.zeroPle = zeroPle;
            this.runnable = runnable;
            this.bytes = bytes;
            this.sha256 = sha256;
            this.parts = parts;
            this.engine = engine;
            this.modalities = modalities;
        }

        boolean requiresAwzeal() {
            return "awzeal".equals(engine);
        }

        /** The parts add up to the whole file. */
        boolean consistent() {
            long sum = 0;
            for (Part p : parts) sum += p.bytes;
            return sum == bytes && parts.length > 0;
        }
    }

    private static final String BONSAI_SHA256 =
            "3d7c6c90dd98717a203adb22d5eacd2581850e40aa5327e144b97766cae5f7e3";
    private static final String AB_FILE = "AitherBits-4B-v2-Qwen35-PTQ1_0.gguf";

    static final Entry[] ENTRIES = new Entry[] {
        // same values as LlmService.MODEL_*; test_model_catalog.py fails if they ever differ
        new Entry("bonsai-1.7b", "Bonsai 1.7B", "Bonsai-1.7B-Q1_0.gguf", "Q1_0", true, true,
                248302272L, BONSAI_SHA256,
                new Part[] { new Part("https://weights.aitherium.com/Bonsai-1.7B-Q1_0.gguf", 248302272L, BONSAI_SHA256) }),
        new Entry("aitherbits-4b-v2", "AitherBits-4B v2", AB_FILE, "PTQ1_0", true, false,
                2571373856L, "3b50ace7772c2f734a830ea460130c45f2d2ef26c703a49fd9d247cdfc6e5b48",
                new Part[] {
                    new Part(RELEASE_BASE + AITHERBITS_RELEASE + "/" + AB_FILE + ".part00", 1288490189L,
                            "64218a3482aa1b6ce6652c5a548b293fd19e65811df53061b97ad5f2c697f5e3"),
                    new Part(RELEASE_BASE + AITHERBITS_RELEASE + "/" + AB_FILE + ".part01", 1282883667L,
                            "d31e4c983fe8c421f16f7634f24bdf7d8873872ef0516e026da1af47f37bb631"),
                }),
        // AitherBits-4B-v3-Omni: 1.40 GiB Hadamard PTQ2_A32 base (native voice + vision via awzeal-core).
        // runnable=false until libawzeal_bonsai.so is packaged (build_awzeal.py); offerable(id, hasAwzealEngine) unlocks it automatically.
        new Entry(OMNI_ID, "AitherBits-4B v3 Omni", OMNI_FILE, "PTQ2_A32", true, false,
                OMNI_BYTES, OMNI_SHA256,
                new Part[] { new Part(OMNI_URL, OMNI_BYTES, OMNI_SHA256) },
                "awzeal", new String[] {"text", "vision", "audio"}),
    };

    private ModelCatalog() { }

    /** The entry with this id, or null. */
    static Entry byId(String id) {
        for (Entry e : ENTRIES) if (e.id.equals(id)) return e;
        return null;
    }

    /** Can this phone be offered this model's download using the stock llama.cpp engine? */
    static boolean offerable(String id) {
        return offerable(id, false);
    }

    /** Can this phone be offered this model's download given whether libawzeal_bonsai.so is packaged? */
    static boolean offerable(String id, boolean hasAwzealEngine) {
        Entry e = byId(id);
        if (e == null || !e.consistent()) return false;
        return e.runnable || (hasAwzealEngine && e.requiresAwzeal());
    }

    /** Preferred on-device model id for this APK's packaged engines. */
    static String bestOfferableId(boolean hasAwzealEngine) {
        if (hasAwzealEngine && offerable(OMNI_ID, true)) return OMNI_ID;
        return ACTIVE_ID;
    }
}
