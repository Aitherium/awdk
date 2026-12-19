package com.aitherium.aither;

/** Pure-Java unit tests for WearSprite (run on desktop JVM with --release 11). */
public final class WearSpriteCheck {
    private static int failed;

    private static void eq(String name, Object got, Object want) {
        if (got == null ? want != null : !got.equals(want)) {
            System.err.println("FAIL " + name + ": got=" + got + " want=" + want);
            failed++;
        }
    }

    public static void main(String[] args) {
        WearSprite w = new WearSprite("Windrunner", "egg", "curious", 0.5, 0,
                false, "", false, 0.51, 0.91, 1.0, 0.29);
        eq("watchChip", w.watchChip(), "✦ Windrunner · Curious");
        eq("subtitle", w.subtitle(), "egg · 0 learned · Curious");
        eq("vitalsLine", w.vitalsLine(), "Cur 51% · Eng 91% · Clr 100% · Bnd 29%");
        eq("nextStageLabel", w.nextStageLabel(), "Next: Child");
        eq("nextStageTarget", w.nextStageTarget(), 1);
        eq("aura curious", w.auraColor(), 0xFF7CC8FF);
        eq("low awake", WearSprite.needIsLow(0.18, false), true);
        eq("low dormant never red", WearSprite.needIsLow(0.18, true), false);
        eq("care valid", WearSprite.validCareAction("play"), true);
        eq("care invalid", WearSprite.validCareAction("explode"), false);

        WearSprite away = new WearSprite("Windrunner", "child", "dormant", 2.0, 3,
                true, "away", false, 0.1, 0.1, 0.1, 0.1);
        eq("asleepAway", away.asleepAway(), true);
        eq("wakeLabel", away.wakeLabel(), "Wake Windrunner");
        eq("moodLabel sleeping", away.moodLabel(), "Sleeping");

        WearSprite hungry = new WearSprite("Windrunner", "teen", "grumpy", 5.0, 12,
                false, "", true, 0.12, 0.8, 0.8, 0.8);
        eq("hungry hint", hungry.lowestHint(), "Hungry for a fact — tap Teach.");
        eq("clamp high", WearSprite.clamp01(1.9), 1.0);
        eq("clamp low", WearSprite.clamp01(-0.4), 0.0);

        if (failed > 0) System.exit(1);
        System.out.println("WearSpriteCheck: all assertions passed");
    }
}
