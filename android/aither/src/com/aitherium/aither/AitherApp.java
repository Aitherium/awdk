package com.aitherium.aither;

import android.app.Activity;
import android.app.Application;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;

import java.util.HashSet;
import java.util.Set;

/**
 * Process-wide UI foreground tracking so {@link FairyOverlayService} stays hidden
 * whenever any in-app UI activity is active (MainActivity, SettingsActivity,
 * MeshActivity, LinkActivity, NearbyDevicesActivity, BleJoinActivity,
 * AssistActivity, DescribeActivity), with a short leave debounce to avoid flicker
 * across activity transitions and configuration changes.
 *
 * Translucent / headless trampoline activities (ShareActivity, UpdateActivity,
 * PasskeyActivity, EvalActivity) are excluded so they never suppress or toggle
 * the overlay unexpectedly over third-party apps.
 */
public class AitherApp extends Application {
    private static final long LEAVE_DEBOUNCE_MS = 150L;

    private static volatile boolean foreground = false;

    private final Handler main = new Handler(Looper.getMainLooper());
    private final Set<Integer> resumedIds = new HashSet<>();
    private boolean leaveScheduled = false;

    private final Runnable leaveTask = new Runnable() {
        @Override
        public void run() {
            leaveScheduled = false;
            if (resumedIds.isEmpty()) {
                foreground = false;
                FairyOverlayService.notifyAppForeground(false);
            }
        }
    };

    static boolean isForeground() {
        return foreground;
    }

    private static boolean isExcluded(Activity a) {
        return a instanceof ShareActivity
                || a instanceof UpdateActivity
                || a instanceof PasskeyActivity
                || a instanceof EvalActivity;
    }

    private void scheduleLeaveIfIdle() {
        if (resumedIds.isEmpty() && foreground && !leaveScheduled) {
            leaveScheduled = true;
            main.postDelayed(leaveTask, LEAVE_DEBOUNCE_MS);
        }
    }

    @Override
    public void onCreate() {
        super.onCreate();
        registerActivityLifecycleCallbacks(new ActivityLifecycleCallbacks() {
            @Override
            public void onActivityCreated(Activity a, Bundle savedInstanceState) {}

            @Override
            public void onActivityStarted(Activity a) {}

            @Override
            public void onActivityResumed(Activity a) {
                if (isExcluded(a)) return;
                resumedIds.add(System.identityHashCode(a));
                main.removeCallbacks(leaveTask);
                leaveScheduled = false;
                foreground = true;
                FairyOverlayService.notifyAppForeground(true);
            }

            @Override
            public void onActivityPaused(Activity a) {
                if (isExcluded(a)) return;
                resumedIds.remove(System.identityHashCode(a));
                scheduleLeaveIfIdle();
            }

            @Override
            public void onActivityStopped(Activity a) {
                if (isExcluded(a)) return;
                resumedIds.remove(System.identityHashCode(a));
                if (!a.isChangingConfigurations()) scheduleLeaveIfIdle();
            }

            @Override
            public void onActivitySaveInstanceState(Activity a, Bundle outState) {}

            @Override
            public void onActivityDestroyed(Activity a) {
                if (isExcluded(a)) return;
                resumedIds.remove(System.identityHashCode(a));
                if (!a.isChangingConfigurations()) scheduleLeaveIfIdle();
            }
        });
    }
}
