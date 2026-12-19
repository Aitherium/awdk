package com.aitherium.aither;

import android.app.Activity;
import android.graphics.Color;
import android.graphics.Insets;
import android.graphics.drawable.ColorDrawable;
import android.os.Build;
import android.view.View;
import android.view.Window;
import android.view.WindowInsets;
import android.view.WindowInsetsController;

/**
 * Edge to edge: an app targeting Android 15+ draws under the status and navigation bars and
 * Android 16 removed the opt-out. Each screen pads its root by the bars, the cutout and the
 * keyboard (which also replaces adjustResize), on top of the padding it already had.
 */
final class Edge {
    private Edge() {}

    /** Ensure dark Obsidian window/status backdrop with crisp light (white) status/nav bar icons. */
    static void darkBars(Activity a) {
        if (a == null) return;
        Window w = a.getWindow();
        if (w == null) return;
        w.setBackgroundDrawable(new ColorDrawable(Ui.BG));
        View decor = w.getDecorView();
        if (decor != null) decor.setBackgroundColor(Ui.BG);
        if (Build.VERSION.SDK_INT >= 30) {
            w.setDecorFitsSystemWindows(false);
            w.setStatusBarColor(Color.TRANSPARENT);
            w.setNavigationBarColor(Color.TRANSPARENT);
            w.setStatusBarContrastEnforced(false);
            w.setNavigationBarContrastEnforced(false);
            int mask = WindowInsetsController.APPEARANCE_LIGHT_STATUS_BARS
                    | WindowInsetsController.APPEARANCE_LIGHT_NAVIGATION_BARS;
            WindowInsetsController c = w.getInsetsController();
            if (c != null) c.setSystemBarsAppearance(0, mask);
            if (decor != null) {
                WindowInsetsController dc = decor.getWindowInsetsController();
                if (dc != null && dc != c) dc.setSystemBarsAppearance(0, mask);
            }
        } else {
            darkBarsLegacy(w);
        }
    }

    @SuppressWarnings("deprecation")
    private static void darkBarsLegacy(Window w) {
        w.setStatusBarColor(Ui.BG);
        w.setNavigationBarColor(Ui.BG);
        View decor = w.getDecorView();
        if (decor != null) {
            int flags = decor.getSystemUiVisibility();
            flags &= ~(View.SYSTEM_UI_FLAG_LIGHT_STATUS_BAR | View.SYSTEM_UI_FLAG_LIGHT_NAVIGATION_BAR);
            decor.setSystemUiVisibility(flags);
        }
    }

    static void fit(View v) {
        if (v.getContext() instanceof Activity) {
            Activity a = (Activity) v.getContext();
            darkBars(a);
            v.post(() -> darkBars(a));
        }
        if (Build.VERSION.SDK_INT < 30) return; // before Android 11 nothing draws under the bars
        int l = v.getPaddingLeft(), t = v.getPaddingTop(), r = v.getPaddingRight(), b = v.getPaddingBottom();
        v.setOnApplyWindowInsetsListener((view, ins) -> {
            Insets i = ins.getInsets(WindowInsets.Type.systemBars() | WindowInsets.Type.displayCutout()
                    | WindowInsets.Type.ime());
            view.setPadding(l + i.left, t + i.top, r + i.right, b + i.bottom);
            return WindowInsets.CONSUMED;
        });
        v.requestApplyInsets();
    }

    /**
     * The app's main frame (Shell). The OS draws edge to edge under transparent bars on
     * every phone, a child's included: the frame pads for the keyboard only, hands the page
     * its safe areas in CSS px (Shell.insets, AppTabs.insetsJs) and passes the bars on to the
     * WebView so env(safe-area-inset-*) can see them where WebView supports it. With the
     * keyboard up the bottom bar is under it: bottom inset 0.
     */
    static void fitShell(View v, Shell s) {
        if (v.getContext() instanceof Activity) {
            Activity a = (Activity) v.getContext();
            darkBars(a);
            v.post(() -> darkBars(a));
        }
        if (Build.VERSION.SDK_INT < 30) return;
        int l = v.getPaddingLeft(), t = v.getPaddingTop(), r = v.getPaddingRight(), b = v.getPaddingBottom();
        v.setOnApplyWindowInsetsListener((view, ins) -> {
            if (view.getContext() instanceof Activity) darkBars((Activity) view.getContext());
            Insets bars = ins.getInsets(WindowInsets.Type.systemBars() | WindowInsets.Type.displayCutout());
            Insets ime = ins.getInsets(WindowInsets.Type.ime());
            boolean keyboard = ime.bottom > 0;
            // Pad top natively by status bar + display cutout so NO web alert, toast, or fixed
            // banner can ever bleed under the status bar or camera punch-hole, while keeping
            // the status bar backdrop solid Obsidian (Ui.BG) and passing 0 top inset to the page
            // to prevent double-padding.
            view.setPadding(l, t + bars.top, r, b + (keyboard ? ime.bottom : 0));
            float d = view.getResources().getDisplayMetrics().density;
            s.insets(0, Math.round(bars.right / d),
                    keyboard ? 0 : Math.round(bars.bottom / d), Math.round(bars.left / d));
            WindowInsets.Builder pass = new WindowInsets.Builder(ins)
                    .setInsets(WindowInsets.Type.statusBars(), Insets.NONE)
                    .setInsets(WindowInsets.Type.displayCutout(), Insets.NONE)
                    .setInsets(WindowInsets.Type.ime(), Insets.NONE);
            if (keyboard) pass.setInsets(WindowInsets.Type.navigationBars(), Insets.NONE);
            return pass.build();
        });
        v.requestApplyInsets();
    }
}
