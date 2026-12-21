package com.aitherium.aither;

import java.net.URI;
import java.util.Locale;

/**
 * The on-device model catalogue: which GGUFs this app knows how to fetch, the exact bytes
 * and SHA-256 each must have, companion omni assets (mmproj, whisper, audioproj, lora),
 * RAM-aware selection, optional LAN sovereign mesh pull override, and whether the engine
 * shipped in this APK can honestly run each entry.
 *
 * Pure Java (no android.*), so test/ModelCatalogCheck.java and test/test_model_catalog.py
 * check it on a desktop JVM without android.jar.
 *
 * Honesty contract:
 * - {@code HAS_AWZEAL_ENGINE} defaults to {@code false} in source and mirrors
 *   {@code Flavor.HAS_AWZEAL_ENGINE} when {@code build.py --with-awzeal} bundles
 *   {@code libawzeal_bonsai.so} + {@code libawzealrunner.so}.
 * - Entries requiring awzeal ({@code PTQ2_A32}, {@code Q8_0+PTQ2_A32}, {@code PTQ1_0}) have
 *   {@code runnable = false} on llama.cpp-only builds and flip to {@code true} ONLY when
 *   {@code HAS_AWZEAL_ENGINE} is true; {@code bonsai-1.7b} stays the safe fallback.
 */
final class ModelCatalog {
    /** Mirrored from Flavor.HAS_AWZEAL_ENGINE by build.py --with-awzeal. */
    static final boolean HAS_AWZEAL_ENGINE = false;

    /** Safe baseline model served on llama.cpp-only builds and <4 GiB devices. */
    static final String ACTIVE_ID = "bonsai-1.7b";

    /** Flagship multimodal local model on 6+ GiB phones when awzeal is bundled. */
    static final String OMNI_ID = "aitherbits-4b-v3-omni";

    /** Public HuggingFace base URL for Aitherium model releases. */
    static final String HF_BASE = "https://huggingface.co/";

    /** Default sovereign family LAN model-distribution port and path prefix. */
    static final int FAMILY_MODEL_PORT = 8350;
    static final String FAMILY_MODELS_PATH = "/family/models/";

    /** The aitherkvcache release the AitherBits v2 parts are published under. */
    static final String RELEASE_BASE = "https://github.com/Aitherium/aitherkvcache/releases/download/";
    static final String AITHERBITS_RELEASE = "aitherbits-4b-v2-ptq1";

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

    /** Companion multimodal asset (vision mmproj, whisper STT encoder, audio projector, LoRA). */
    static final class Companion {
        final String role;
        final String file;
        final String url;
        final long bytes;
        final String sha256;

        Companion(String role, String file, String url, long bytes, String sha256) {
            this.role = role;
            this.file = file;
            this.url = url;
            this.bytes = bytes;
            this.sha256 = sha256;
        }

        boolean consistent() {
            return role != null && !role.isEmpty()
                    && validFileName(file)
                    && url != null && url.startsWith("https://")
                    && bytes > 0
                    && isSha256Hex(sha256);
        }
    }

    static final class Entry {
        final String id;
        final String label;
        final String file;
        final String quant;
        final boolean zeroPle;
        final boolean runnable;
        final boolean requiresAwzeal;
        final int minRamMb;
        final long bytes;
        final String sha256;
        /** In order; the file is the concatenation of the parts. */
        final Part[] parts;
        /** Optional multimodal companion assets (empty for text-only models). */
        final Companion[] companions;
        final String engine;
        final String[] modalities;

        Entry(String id, String label, String file, String quant, boolean zeroPle,
              boolean runnable, long bytes, String sha256, Part[] parts) {
            this(id, label, file, quant, zeroPle, runnable, !runnable, 2048, bytes, sha256, parts, NO_COMPANIONS);
        }

        Entry(String id, String label, String file, String quant, boolean zeroPle,
              boolean runnable, boolean requiresAwzeal, int minRamMb,
              long bytes, String sha256, Part[] parts, Companion[] companions) {
            this.id = id;
            this.label = label;
            this.file = file;
            this.quant = quant;
            this.zeroPle = zeroPle;
            this.runnable = runnable;
            this.requiresAwzeal = requiresAwzeal;
            this.minRamMb = minRamMb;
            this.bytes = bytes;
            this.sha256 = sha256;
            this.parts = parts;
            this.companions = companions == null ? NO_COMPANIONS : companions;
            this.engine = requiresAwzeal ? "awzeal" : "llama-server";
            this.modalities = OMNI_ID.equals(id)
                    ? new String[] {"text", "vision", "audio"}
                    : new String[] {"text"};
        }

        boolean requiresAwzeal() {
            return requiresAwzeal;
        }

        /** The parts add up to the whole file and every hash/companion is well-formed. */
        boolean consistent() {
            if (!validFileName(file) || !isSha256Hex(sha256) || parts == null || parts.length == 0) {
                return false;
            }
            long sum = 0;
            for (Part p : parts) {
                if (p == null || p.bytes <= 0 || !isSha256Hex(p.sha256)) return false;
                sum += p.bytes;
            }
            if (sum != bytes) return false;
            for (Companion c : companions) {
                if (c == null || !c.consistent()) return false;
            }
            return true;
        }

        /** Total download bytes including all companion omni assets. */
        long totalBytesWithCompanions() {
            long total = bytes;
            for (Companion c : companions) total += c.bytes;
            return total;
        }

        /** Find a companion asset by role ("mmproj", "whisper", "audioproj", "lora"), or null. */
        Companion companion(String role) {
            if (role == null) return null;
            for (Companion c : companions) {
                if (role.equals(c.role)) return c;
            }
            return null;
        }
    }

    private static final Companion[] NO_COMPANIONS = new Companion[0];

    private static final String BONSAI_SHA256 =
            "3d7c6c90dd98717a203adb22d5eacd2581850e40aa5327e144b97766cae5f7e3";
    private static final String AB_FILE = "AitherBits-4B-v2-Qwen35-PTQ1_0.gguf";

    static final String OMNI_REPO = "Aitherium/AitherBits-4B-v3-Omni";
    static final String OMNI_FILE = "AitherBits-4B-v3-Hadamard-PTQ2_A32.gguf";
    static final long OMNI_BYTES = 1502550848L;
    static final String OMNI_SHA256 =
            "475215361d12bd5661977426f3c5d2839916cee3aab791e8cc64036e645d3125";
    static final String OMNI_HF_URL = HF_BASE + OMNI_REPO + "/resolve/main/" + OMNI_FILE;

    static final String CORE3B_REPO = "Aitherium/AitherCore-3B-Hadamard-PTQ2_A32";
    static final String CORE3B_PTQ2_FILE = "AitherCore-3B-Hadamard-PTQ2_A32.gguf";
    static final long CORE3B_PTQ2_BYTES = 1284525632L;
    static final String CORE3B_PTQ2_SHA256 =
            "b90a25a543821a8748bd8a15696be3f21eed513aba167fbe91127bcfa889b473";
    static final String CORE3B_PTQ2_HF_URL = HF_BASE + CORE3B_REPO + "/resolve/main/" + CORE3B_PTQ2_FILE;

    static final String CORE3B_MIXED_FILE = "AitherCore-3B-Hadamard-Mixed.gguf";
    static final long CORE3B_MIXED_BYTES = 1897942592L;
    static final String CORE3B_MIXED_SHA256 =
            "df367e4b25dd40097839ec0be6e8077c6d4a2c165440201fafe8c62aef3c9a71";
    static final String CORE3B_MIXED_HF_URL = HF_BASE + CORE3B_REPO + "/resolve/main/" + CORE3B_MIXED_FILE;

    /** Verified companion omni assets published alongside AitherBits-4B-v3-Omni on HuggingFace. */
    static final Companion[] OMNI_COMPANIONS = new Companion[] {
        new Companion(
                "mmproj",
                "Ternary-Bonsai-2-4B-mmproj-Q8_0.gguf",
                HF_BASE + OMNI_REPO + "/resolve/main/Ternary-Bonsai-2-4B-mmproj-Q8_0.gguf",
                366894624L,
                "db939d5f9b7014137810205e91d05e5f54afd72b0b3af9d33bd7d82f7906a55d"),
        new Companion(
                "whisper",
                "whisper-base-q8_0.gguf",
                HF_BASE + OMNI_REPO + "/resolve/main/whisper-base-q8_0.gguf",
                83019616L,
                "5a6caf7ea68df4ae93b2f195bb39d179686f56c94723ae39d9ced1e7f29e372c"),
        new Companion(
                "audioproj",
                "AitherBits-4B-v3-WhisperBase-AudioProj.audioproj.gguf",
                HF_BASE + OMNI_REPO + "/resolve/main/AitherBits-4B-v3-WhisperBase-AudioProj.audioproj.gguf",
                27298784L,
                "911aab5579b3854c5304aa4fffe616d00d328424f4fb0bf7ed4771927ae287b5"),
        new Companion(
                "lora",
                "AitherBits-4B-v3-Omni-AudioVision-LoRA.gguf",
                HF_BASE + OMNI_REPO + "/resolve/main/AitherBits-4B-v3-Omni-AudioVision-LoRA.gguf",
                60976320L,
                "61a3d2e8b8c6ea2f88e531c70ace32154e18a06d3eb15e43135b96c131e51476"),
    };

    static final Entry[] ENTRIES = new Entry[] {
        // same values as LlmService.MODEL_*; test_model_catalog.py fails if they ever differ
        new Entry("bonsai-1.7b", "Bonsai 1.7B", "Bonsai-1.7B-Q1_0.gguf", "Q1_0", true,
                true, false, 2048,
                248302272L, BONSAI_SHA256,
                new Part[] { new Part("https://weights.aitherium.com/Bonsai-1.7B-Q1_0.gguf", 248302272L, BONSAI_SHA256) },
                NO_COMPANIONS),
        new Entry("aitherbits-4b-v3-omni", "AitherBits-4B v3 Omni", OMNI_FILE, "PTQ2_A32", true,
                HAS_AWZEAL_ENGINE, true, 6144,
                OMNI_BYTES, OMNI_SHA256,
                new Part[] { new Part(OMNI_HF_URL, OMNI_BYTES, OMNI_SHA256) },
                OMNI_COMPANIONS),
        new Entry("aithercore-3b-ptq2", "AitherCore 3B PTQ2", CORE3B_PTQ2_FILE, "PTQ2_A32", true,
                HAS_AWZEAL_ENGINE, true, 4096,
                CORE3B_PTQ2_BYTES, CORE3B_PTQ2_SHA256,
                new Part[] { new Part(CORE3B_PTQ2_HF_URL, CORE3B_PTQ2_BYTES, CORE3B_PTQ2_SHA256) },
                NO_COMPANIONS),
        new Entry("aithercore-3b-mixed", "AitherCore 3B Mixed", CORE3B_MIXED_FILE, "Q8_0+PTQ2_A32", true,
                HAS_AWZEAL_ENGINE, true, 8192,
                CORE3B_MIXED_BYTES, CORE3B_MIXED_SHA256,
                new Part[] { new Part(CORE3B_MIXED_HF_URL, CORE3B_MIXED_BYTES, CORE3B_MIXED_SHA256) },
                NO_COMPANIONS),
        new Entry("aitherbits-4b-v2", "AitherBits-4B v2", AB_FILE, "PTQ1_0", true,
                HAS_AWZEAL_ENGINE, true, 8192,
                2571373856L, "3b50ace7772c2f734a830ea460130c45f2d2ef26c703a49fd9d247cdfc6e5b48",
                new Part[] {
                    new Part(RELEASE_BASE + AITHERBITS_RELEASE + "/" + AB_FILE + ".part00", 1288490189L,
                            "64218a3482aa1b6ce6652c5a548b293fd19e65811df53061b97ad5f2c697f5e3"),
                    new Part(RELEASE_BASE + AITHERBITS_RELEASE + "/" + AB_FILE + ".part01", 1282883667L,
                            "d31e4c983fe8c421f16f7634f24bdf7d8873872ef0516e026da1af47f37bb631"),
                },
                NO_COMPANIONS),
    };

    private ModelCatalog() { }

    /** The entry with this id, or null. */
    static Entry byId(String id) {
        if (id == null) return null;
        for (Entry e : ENTRIES) if (e.id.equals(id)) return e;
        return null;
    }

    /** Honest runtime check: PTQ2_A32 / PTQ1_0 / Mixed models require the bundled awzeal engine. */
    static boolean isRunnable(Entry e, boolean hasAwzealEngine) {
        return e != null && (!e.requiresAwzeal || hasAwzealEngine);
    }

    /** Can this phone be offered this model's download under the build's compiled engine? */
    static boolean offerable(String id) {
        return offerable(id, HAS_AWZEAL_ENGINE);
    }

    /** Can this phone be offered this model's download given {@code hasAwzealEngine}? */
    static boolean offerable(String id, boolean hasAwzealEngine) {
        Entry e = byId(id);
        return e != null && isRunnable(e, hasAwzealEngine) && e.consistent();
    }

    /**
     * Pick the best local model for this phone's total RAM and bundled engine:
     * - Without awzeal ({@code llama.cpp}-only): always safe fallback {@code bonsai-1.7b}.
     * - With awzeal bundled:
     *   - {@code >= 6144 MB} (6+ GiB phones): {@code aitherbits-4b-v3-omni} (1.40 GiB omni model)
     *   - {@code >= 4096 MB} (4-6 GiB phones): {@code aithercore-3b-ptq2} (1.20 GiB 3B model)
     *   - {@code < 4096 MB}: {@code bonsai-1.7b} (237 MiB)
     */
    static String recommendedForRamMb(long totalRamMb, boolean hasAwzealEngine) {
        if (!hasAwzealEngine) return ACTIVE_ID;
        if (totalRamMb >= 6144L) return OMNI_ID;
        if (totalRamMb >= 4096L) return "aithercore-3b-ptq2";
        return ACTIVE_ID;
    }

    /** True when {@code fileName} is a clean canonical GGUF filename with no path traversal. */
    static boolean validFileName(String fileName) {
        if (fileName == null || fileName.isEmpty() || fileName.length() > 160) return false;
        if (fileName.contains("..") || fileName.startsWith(".")) return false;
        for (int i = 0; i < fileName.length(); i++) {
            char c = fileName.charAt(i);
            boolean ok = (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z')
                    || (c >= '0' && c <= '9') || c == '.' || c == '_' || c == '-';
            if (!ok) return false;
        }
        return true;
    }

    static boolean isSha256Hex(String sha) {
        if (sha == null || sha.length() != 64) return false;
        for (int i = 0; i < 64; i++) {
            char c = sha.charAt(i);
            boolean hex = (c >= '0' && c <= '9') || (c >= 'a' && c <= 'f');
            if (!hex) return false;
        }
        return true;
    }

    /** True ONLY for private LAN (RFC1918), Tailscale CGNAT (100.64/10), loopback, .local, or .ts.net. */
    static boolean isPrivateLanHost(String host) {
        if (host == null) return false;
        String h = host.trim().toLowerCase(Locale.ROOT);
        if (h.isEmpty() || h.contains("/") || h.contains("@") || h.contains("..")) return false;
        if ("localhost".equals(h) || "127.0.0.1".equals(h)) return true;
        if (h.endsWith(".ts.net") || h.endsWith(".local")) {
            return h.matches("[a-z0-9][a-z0-9.-]{1,120}");
        }
        String[] parts = h.split("\\.", -1);
        if (parts.length != 4) return false;
        int[] o = new int[4];
        for (int i = 0; i < 4; i++) {
            if (parts[i].isEmpty() || parts[i].length() > 3) return false;
            for (int j = 0; j < parts[i].length(); j++) {
                char c = parts[i].charAt(j);
                if (c < '0' || c > '9') return false;
            }
            o[i] = Integer.parseInt(parts[i]);
            if (o[i] > 255) return false;
        }
        if (o[0] == 100 && o[1] >= 64 && o[1] <= 127) return true;
        if (o[0] == 10) return true;
        if (o[0] == 192 && o[1] == 168) return true;
        return o[0] == 172 && o[1] >= 16 && o[1] <= 31;
    }

    /**
     * Build a validated LAN sovereign mesh model URL ({@code http://<mesh-host>:8350/family/models/<file>})
     * from a paired MeshHost (bare IP/hostname, {@code host:port}, or {@code http(s)://host[:port]}).
     * Returns {@code ""} if {@code meshHost} is empty, public, or invalid, or if {@code fileName} is unsafe.
     */
    static String lanModelUrl(String meshHost, String fileName) {
        if (meshHost == null || !validFileName(fileName)) return "";
        String raw = meshHost.trim();
        if (raw.isEmpty()) return "";
        String normalized = raw.contains("://") ? raw : "http://" + raw;
        try {
            URI u = new URI(normalized);
            String scheme = u.getScheme() == null ? "" : u.getScheme().toLowerCase(Locale.ROOT);
            if (!"http".equals(scheme) && !"https".equals(scheme)) return "";
            if (u.getUserInfo() != null) return "";
            String host = u.getHost();
            if (!isPrivateLanHost(host)) return "";
            int port = u.getPort();
            if (port == -1) port = FAMILY_MODEL_PORT;
            if (port < 1 || port > 65535) return "";
            return scheme + "://" + host.toLowerCase(Locale.ROOT) + ":" + port + FAMILY_MODELS_PATH + fileName;
        } catch (Exception e) {
            return "";
        }
    }

    /**
     * Ordered candidate URLs for a single-part model entry: paired LAN sovereign mesh host first
     * (when valid and private), followed by the pinned HuggingFace / weights remote URL.
     */
    static String[] downloadUrls(Entry e, String meshHost) {
        if (e == null || e.parts == null || e.parts.length == 0) return new String[0];
        String lan = lanModelUrl(meshHost, e.file);
        String remote = e.parts[0].url;
        if (lan.isEmpty()) return new String[] { remote };
        return new String[] { lan, remote };
    }

    /** Ordered candidate URLs for a companion omni asset: LAN sovereign mesh host first, then HuggingFace. */
    static String[] companionDownloadUrls(Companion c, String meshHost) {
        if (c == null || !c.consistent()) return new String[0];
        String lan = lanModelUrl(meshHost, c.file);
        if (lan.isEmpty()) return new String[] { c.url };
        return new String[] { lan, c.url };
    }

    /** Preferred on-device model id for this APK's packaged engines. */
    static String bestOfferableId(boolean hasAwzealEngine) {
        if (hasAwzealEngine && offerable(OMNI_ID, true)) return OMNI_ID;
        return ACTIVE_ID;
    }
}
