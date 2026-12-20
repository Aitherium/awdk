package com.aitherium.aither;

import java.nio.charset.StandardCharsets;
import java.util.Arrays;
import java.util.Base64;
import java.util.Collections;

/**
 * Pure Java 11 unit tests for OsEvolution (owner license -> HomeOS / AitherOS / UprizeOS
 * progression, fail-closed clamping, pack SKU unlocks, and signed envelope parsing).
 *
 *   javac --release 11 -d out src/com/aitherium/aither/AppTabs.java \
 *     src/com/aitherium/aither/FairyOverlayState.java \
 *     src/com/aitherium/aither/OsEvolution.java \
 *     src/com/aitherium/aither/UprizeLauncher.java test/OsEvolutionCheck.java
 *   java -cp out com.aitherium.aither.OsEvolutionCheck
 */
public final class OsEvolutionCheck {
    private static int passed;

    private static void eq(String what, Object got, Object want) {
        boolean ok = want == null ? got == null : want.equals(got);
        if (!ok) {
            throw new AssertionError("FAIL " + what + ": got=" + got + " want=" + want);
        }
        passed++;
    }

    private static void check(String what, boolean cond) {
        if (!cond) throw new AssertionError("FAIL " + what);
        passed++;
    }

    public static void main(String[] args) {
        // 1. Fail-closed community default: HomeOS only
        OsEvolution.Profile comm = OsEvolution.communityDefault();
        eq("comm-tier", comm.tier, "community");
        eq("comm-stages", comm.allowedStages, Collections.singletonList("hearth"));
        eq("comm-default", comm.defaultStage, "hearth");
        eq("comm-clamp-aitheros", OsEvolution.resolveStage("aitheros", comm), "hearth");
        eq("comm-clamp-uprizeos", OsEvolution.resolveStage("uprizeos", comm), "hearth");
        eq("comm-next-stays-hearth", OsEvolution.nextAllowedStage("hearth", comm), "hearth");

        // 2. Starter / Builder: HomeOS + AitherOS (UprizeOS still locked)
        OsEvolution.Profile builder = OsEvolution.fromTierAndPacks(
                "builder", Collections.emptyList(), Collections.emptyList(), "", false);
        eq("builder-stages", builder.allowedStages, Arrays.asList("hearth", "aitheros"));
        eq("builder-default", builder.defaultStage, "aitheros");
        check("builder-can-hearth", builder.canUse("homeos"));
        check("builder-can-aitheros", builder.canUse("aitheros"));
        check("builder-cannot-uprizeos", !builder.canUse("uprizeos"));
        eq("builder-clamp-uprize", OsEvolution.resolveStage("uprizeos", builder), "aitheros");
        eq("builder-cycle-1", OsEvolution.nextAllowedStage("hearth", builder), "aitheros");
        eq("builder-cycle-2", OsEvolution.nextAllowedStage("aitheros", builder), "hearth");

        // 3. Community + add-on pack SKU unlocks AitherOS or UprizeOS
        OsEvolution.Profile packUnlock = OsEvolution.fromTierAndPacks(
                "community", Arrays.asList("os.uprizeos"), Collections.emptyList(), "", false);
        eq("pack-stages", packUnlock.allowedStages, Arrays.asList("hearth", "uprizeos"));
        check("pack-can-uprize", packUnlock.canUse("uprizeos"));
        check("pack-cannot-aitheros", !packUnlock.canUse("aitheros"));

        OsEvolution.Profile agentPack = OsEvolution.fromTierAndPacks(
                "starter", Arrays.asList("uprize.os-agent"), Collections.emptyList(), "", false);
        eq("agent-pack-all-3", agentPack.allowedStages, Arrays.asList("hearth", "aitheros", "uprizeos"));

        // 4. Pro / Enterprise: all 3 stages, default aitheros
        OsEvolution.Profile pro = OsEvolution.fromTierAndPacks(
                "professional", Collections.emptyList(), Collections.emptyList(), "", false);
        eq("pro-stages", pro.allowedStages, Arrays.asList("hearth", "aitheros", "uprizeos"));
        eq("pro-default", pro.defaultStage, "aitheros");
        eq("pro-cycle-1", OsEvolution.nextAllowedStage("hearth", pro), "aitheros");
        eq("pro-cycle-2", OsEvolution.nextAllowedStage("aitheros", pro), "uprizeos");
        eq("pro-cycle-3", OsEvolution.nextAllowedStage("uprizeos", pro), "hearth");

        // 5. Sovereign / platform owner: all 3 stages, default uprizeos
        OsEvolution.Profile sov = OsEvolution.fromTierAndPacks(
                "sovereign", Collections.emptyList(), Collections.emptyList(), "", false);
        eq("sov-default", sov.defaultStage, "uprizeos");
        OsEvolution.Profile owner = OsEvolution.fromTierAndPacks(
                "community", Collections.emptyList(), Collections.emptyList(), "", true);
        eq("owner-tier", owner.tier, "internal");
        eq("owner-default", owner.defaultStage, "uprizeos");
        eq("owner-stages", owner.allowedStages, Arrays.asList("hearth", "aitheros", "uprizeos"));

        // 6. Parse /api/profile JSON
        OsEvolution.Profile fromProfile = OsEvolution.parseProfileJson(
                "{\"email\":\"alex@example.com\",\"license_tier\":\"pro\",\"packs\":[\"pack.vision\"],\"roles\":[\"member\"]}",
                false);
        eq("profile-tier", fromProfile.tier, "professional");
        eq("profile-stages", fromProfile.allowedStages, Arrays.asList("hearth", "aitheros", "uprizeos"));

        // 7. Parse signed base64url license envelope
        String inner = "{\"tier\":\"starter\",\"entitlements\":{\"os_stages\":[\"hearth\",\"aitheros\",\"uprizeos\"],\"default_os_stage\":\"uprizeos\"},\"packs\":[\"os.uprizeos\"]}";
        String b64 = Base64.getUrlEncoder().withoutPadding().encodeToString(inner.getBytes(StandardCharsets.UTF_8));
        OsEvolution.Profile fromEnv = OsEvolution.parseProfileJson(
                "{\"payload\":\"" + b64 + "\",\"signature\":\"deadbeef\"}", false);
        eq("env-tier", fromEnv.tier, "starter");
        eq("env-default", fromEnv.defaultStage, "uprizeos");
        eq("env-stages", fromEnv.allowedStages, Arrays.asList("hearth", "aitheros", "uprizeos"));

        // 8. UprizeLauncher license clamping integration
        eq("launcher-comm-clamp", UprizeLauncher.resolveSkin(UprizeLauncher.UPRIZEOS, comm).id, UprizeLauncher.SKIN_HOMEOS);
        eq("launcher-builder-clamp", UprizeLauncher.resolveSkin(UprizeLauncher.UPRIZEOS, builder).id, UprizeLauncher.SKIN_AITHEROS);
        eq("launcher-pro-allows-uprize", UprizeLauncher.resolveSkin(UprizeLauncher.UPRIZEOS, pro).id, UprizeLauncher.SKIN_UPRIZEOS);
        eq("launcher-pro-cycle-1", UprizeLauncher.nextAllowedSkin(UprizeLauncher.HOMEOS, pro).id, UprizeLauncher.SKIN_AITHEROS);
        eq("launcher-pro-cycle-2", UprizeLauncher.nextAllowedSkin(UprizeLauncher.AITHEROS, pro).id, UprizeLauncher.SKIN_UPRIZEOS);
        eq("launcher-pro-cycle-3", UprizeLauncher.nextAllowedSkin(UprizeLauncher.UPRIZEOS, pro).id, UprizeLauncher.SKIN_HOMEOS);

        // 9. Web shell URL
        eq("web-shell-hearth", OsEvolution.webShellUrl("homeos"), "https://app.aitherium.com/?host=android-os&shell=hearth");
        eq("web-shell-uprize", OsEvolution.webShellUrl("uprizeos"), "https://app.aitherium.com/?host=android-os&shell=uprizeos");

        System.out.println("OsEvolutionCheck: PASS (" + passed + " assertions) OK");
    }
}
