package com.aitherium.aither;

import android.content.Context;
import android.content.Intent;
import android.net.Uri;
import android.provider.Settings;

/**
 * Which channel and native engine capabilities this build ships with.
 *
 * <ul>
 *   <li>{@code build.py --store} compiles a copy with {@code STORE = true} (Google Play build:
 *       no self-update, no restricted dropper/overlay/screen-capture permissions).</li>
 *   <li>{@code build.py --family-shield} compiles a copy with {@code FAMILY_SHIELD = true}
 *       (Play-Protect-clean Family Shield + Hearth + Family Room + local AI build: strips all
 *       dropper, overlay, screen-capture, notification-listener, and accessibility triggers while
 *       keeping DNS-only {@link ShieldVpnService}, BLE/QR zero-account join, and local AI).</li>
 *   <li>{@code build.py --with-awzeal} compiles a copy with {@code HAS_AWZEAL_ENGINE = true}
 *       ONLY when {@code libawzeal_bonsai.so} and {@code libawzealrunner.so} are bundled in the
 *       APK/AAB, unlocking native {@code PTQ2_A32} / {@code PTQ1_0} models such as
 *       {@code AitherBits-4B-v3-Omni} and {@code AitherCore-3B}.</li>
 * </ul>
 */
final class Flavor {
    static final boolean STORE = false;
    static final boolean FAMILY_SHIELD = false;
    static final boolean HAS_AWZEAL_ENGINE = false;

    private Flavor() {}

    /** Whether in-app APK self-update and companion APK installs are permitted in this build. */
    static boolean allowsSelfUpdate() {
        return !STORE && !FAMILY_SHIELD;
    }

    /** Whether SYSTEM_ALERT_WINDOW floating fairy overlay is included in this build. */
    static boolean allowsOverlay() {
        return !STORE && !FAMILY_SHIELD;
    }

    /** Whether PC Link (screen capture / notification bridge / remote control) is included. */
    static boolean allowsPcLink() {
        return !STORE && !FAMILY_SHIELD;
    }

    /** Android's "let Aither run in the background" screen for this build. */
    static Intent battery(Context c) {
        if (STORE || FAMILY_SHIELD) return new Intent(Settings.ACTION_IGNORE_BATTERY_OPTIMIZATION_SETTINGS);
        return new Intent(Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS,
                Uri.parse("package:" + c.getPackageName()));
    }
}
