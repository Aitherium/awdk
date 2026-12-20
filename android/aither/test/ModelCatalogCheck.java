package com.aitherium.aither;

/** Exit 0 when the model catalogue's table is self-consistent and AitherBits-4B v2 is listed
 *  but not yet offered (no PTQ1_0 engine in this APK). */
public class ModelCatalogCheck {
    static int bad = 0;

    static void eq(String what, Object got, Object want) {
        if (!String.valueOf(got).equals(String.valueOf(want))) {
            System.out.println("FAIL " + what + ": got " + got + ", want " + want);
            bad++;
        }
    }

    public static void main(String[] a) {
        for (ModelCatalog.Entry e : ModelCatalog.ENTRIES) {
            eq(e.id + " parts add up", e.consistent(), true);
            eq(e.id + " sha length", e.sha256.length(), 64);
            for (ModelCatalog.Part p : e.parts) eq(e.id + " part sha length", p.sha256.length(), 64);
        }
        ModelCatalog.Entry ab = ModelCatalog.byId("aitherbits-4b-v2");
        eq("aitherbits listed", ab != null, true);
        eq("aitherbits quant", ab.quant, "PTQ1_0");
        eq("aitherbits zero PLE", ab.zeroPle, true);
        eq("aitherbits bytes", ab.bytes, 2571373856L);
        eq("aitherbits parts", ab.parts.length, 2);
        eq("aitherbits url", ab.parts[0].url,
                "https://github.com/Aitherium/aitherkvcache/releases/download/aitherbits-4b-v2-ptq1/"
                + "AitherBits-4B-v2-Qwen35-PTQ1_0.gguf.part00");
        eq("aitherbits not offered yet", ModelCatalog.offerable("aitherbits-4b-v2"), false);
        eq("aitherbits offered with awzeal", ModelCatalog.offerable("aitherbits-4b-v2", true), true);

        ModelCatalog.Entry omni = ModelCatalog.byId("aitherbits-4b-v3-omni");
        eq("omni listed", omni != null, true);
        eq("omni quant", omni.quant, "PTQ2_A32");
        eq("omni zero PLE", omni.zeroPle, true);
        eq("omni bytes", omni.bytes, 1502550848L);
        eq("omni sha256", omni.sha256, "475215361d12bd5661977426f3c5d2839916cee3aab791e8cc64036e645d3125");
        eq("omni engine", omni.engine, "awzeal");
        eq("omni modalities", omni.modalities.length, 3);
        eq("omni not offered without awzeal", ModelCatalog.offerable("aitherbits-4b-v3-omni"), false);
        eq("omni offered with awzeal", ModelCatalog.offerable("aitherbits-4b-v3-omni", true), true);
        eq("best offerable without awzeal", ModelCatalog.bestOfferableId(false), "bonsai-1.7b");
        eq("best offerable with awzeal", ModelCatalog.bestOfferableId(true), "aitherbits-4b-v3-omni");

        eq("active model offered", ModelCatalog.offerable(ModelCatalog.ACTIVE_ID), true);
        eq("unknown id", ModelCatalog.byId("nope") == null, true);
        if (bad > 0) System.exit(1);
        System.out.println("ModelCatalogCheck: ok");
    }
}
