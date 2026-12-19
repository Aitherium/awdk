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
        eq("active model offered", ModelCatalog.offerable(ModelCatalog.ACTIVE_ID), true);
        eq("unknown id", ModelCatalog.byId("nope") == null, true);
        if (bad > 0) System.exit(1);
        System.out.println("ModelCatalogCheck: ok");
    }
}
