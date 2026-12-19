package com.aitherium.aither;

import java.util.Locale;

/**
 * Pure-Java Tamagotchi state model for the owner's AitherSprite on Wear OS.
 * Zero android.* / org.json.* imports so test/WearSpriteCheck.java runs on a desktop JVM.
 */
final class WearSprite {
    static final String[] CARE_ACTIONS = {"play", "clean", "rest", "pet"};
    static final double LOW_THRESHOLD = 0.25;

    final String name;
    final String stage;
    final String mood;
    final double ageDays;
    final int knowledgeCount;
    final boolean dormant;
    final String dormantReason;
    final boolean missedYou;
    final double curiosity;
    final double energy;
    final double clarity;
    final double bond;

    WearSprite(
            String name,
            String stage,
            String mood,
            double ageDays,
            int knowledgeCount,
            boolean dormant,
            String dormantReason,
            boolean missedYou,
            double curiosity,
            double energy,
            double clarity,
            double bond) {
        this.name = (name == null || name.trim().isEmpty()) ? "Sprite" : name.trim();
        this.stage = (stage == null || stage.trim().isEmpty()) ? "egg" : stage.trim().toLowerCase(Locale.ROOT);
        this.mood = (mood == null || mood.trim().isEmpty()) ? "curious" : mood.trim().toLowerCase(Locale.ROOT);
        this.ageDays = Math.max(0.0, ageDays);
        this.knowledgeCount = Math.max(0, knowledgeCount);
        this.dormant = dormant;
        this.dormantReason = dormantReason == null ? "" : dormantReason.trim().toLowerCase(Locale.ROOT);
        this.missedYou = missedYou;
        this.curiosity = clamp01(curiosity);
        this.energy = clamp01(energy);
        this.clarity = clamp01(clarity);
        this.bond = clamp01(bond);
    }

    static double clamp01(double v) {
        if (Double.isNaN(v) || Double.isInfinite(v)) return 0.0;
        return Math.max(0.0, Math.min(1.0, v));
    }

    static boolean needIsLow(double value, boolean dormant) {
        return !dormant && value < LOW_THRESHOLD;
    }

    static boolean validCareAction(String action) {
        if (action == null) return false;
        for (String a : CARE_ACTIONS) if (a.equals(action)) return true;
        return false;
    }

    boolean asleepAway() {
        return dormant && "away".equals(dormantReason);
    }

    /** Mood halo accent ARGB matching SpritePanel / orb.html fairy aura tints. */
    int auraColor() {
        if (dormant) return 0xFF64748B;
        switch (mood) {
            case "joyful": return 0xFF34D399;
            case "content": return 0xFF818CF8;
            case "curious": return 0xFF7CC8FF;
            case "sleepy": return 0xFFA78BFA;
            case "grumpy": return 0xFFF59E0B;
            case "sad": return 0xFF94A3B8;
            default: return 0xFF7CC8FF;
        }
    }

    String moodLabel() {
        if (dormant) return asleepAway() ? "Sleeping" : "Dormant";
        if (mood.isEmpty()) return "Curious";
        return Character.toUpperCase(mood.charAt(0)) + mood.substring(1);
    }

    String nextStageLabel() {
        switch (stage) {
            case "egg": return "Next: Child";
            case "baby":
            case "child": return "Next: Teen";
            case "teen": return "Next: Adult";
            case "adult": return "Next: Elder";
            default: return "Elder";
        }
    }

    int nextStageTarget() {
        switch (stage) {
            case "egg": return 1;
            case "baby":
            case "child": return 5;
            case "teen": return 15;
            case "adult": return 40;
            default: return Math.max(1, knowledgeCount);
        }
    }

    String watchChip() {
        return "✦ " + name + " · " + moodLabel();
    }

    String subtitle() {
        return stage + " · " + knowledgeCount + " learned · " + moodLabel();
    }

    String vitalsLine() {
        return String.format(Locale.US, "Cur %d%% · Eng %d%% · Clr %d%% · Bnd %d%%",
                Math.round(curiosity * 100),
                Math.round(energy * 100),
                Math.round(clarity * 100),
                Math.round(bond * 100));
    }

    String wakeLabel() {
        return asleepAway() ? "Wake " + name : "Revive " + name;
    }

    String lowestHint() {
        if (dormant) return asleepAway() ? name + " curled up to sleep while you were away." : name + " went dormant.";
        if (needIsLow(curiosity, false)) return "Hungry for a fact — tap Teach.";
        if (needIsLow(energy, false)) return "Low energy — tap Rest.";
        if (needIsLow(clarity, false)) return "Needs clarity — tap Clean.";
        if (needIsLow(bond, false)) return "Tap " + name + " to pet or play.";
        if (missedYou) return "✦ Missed you — tap to pet.";
        return "Tap " + name + " to pet.";
    }
}
