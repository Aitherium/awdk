package com.aitherium.aither;

import android.accessibilityservice.AccessibilityService;
import android.accessibilityservice.GestureDescription;
import android.content.ClipData;
import android.content.ClipboardManager;
import android.content.Context;
import android.content.Intent;
import android.graphics.Path;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.util.DisplayMetrics;
import android.view.accessibility.AccessibilityEvent;
import android.view.accessibility.AccessibilityNodeInfo;

import java.util.ArrayList;
import java.util.List;

/**
 * Zero-ADB, zero-root remote touch, swipe, scroll, typing, and nav control for awdesk's
 * Virtual Phone. Uses standard Android AccessibilityService APIs (same path as RustDesk).
 * Off by default until the owner enables "Aither Virtual Phone Control" in Accessibility.
 */
public class PhoneControlService extends AccessibilityService {
    private static volatile PhoneControlService active;
    private final Handler main = new Handler(Looper.getMainLooper());
    private final List<float[]> strokePoints = new ArrayList<>();
    private final List<String> undoStack = new ArrayList<>();
    private long strokeDownAt;

    static PhoneControlService instance() {
        return active;
    }

    static boolean isEnabled() {
        return active != null;
    }

    @Override
    protected void onServiceConnected() {
        super.onServiceConnected();
        active = this;
        PhoneLinkService.notifyCapabilitiesChanged(this);
    }

    @Override
    public void onAccessibilityEvent(AccessibilityEvent event) {
        // Driven on demand by awdesk Virtual Phone input frames; no background scraping.
    }

    @Override
    public void onInterrupt() {}

    @Override
    public void onDestroy() {
        if (active == this) active = null;
        PhoneLinkService.notifyCapabilitiesChanged(this);
        super.onDestroy();
    }

    private int[] displaySize() {
        DisplayMetrics dm = getResources().getDisplayMetrics();
        return new int[] {Math.max(1, dm.widthPixels), Math.max(1, dm.heightPixels)};
    }

    /** action: 0 = DOWN, 2 = MOVE, 1 = UP (same encoding as phone-panel-page.js). */
    void onTouch(int action, double x, double y, int srcW, int srcH) {
        main.post(() -> {
            int[] dst = displaySize();
            int w = srcW > 0 ? srcW : dst[0];
            int h = srcH > 0 ? srcH : dst[1];
            float[] pt = PhoneLinkProtocol.mapCoords(x, y, w, h, dst[0], dst[1]);
            if (action == 0) {
                strokePoints.clear();
                strokePoints.add(pt);
                strokeDownAt = System.currentTimeMillis();
            } else if (action == 2) {
                if (!strokePoints.isEmpty()) {
                    float[] prev = strokePoints.get(strokePoints.size() - 1);
                    if (Math.hypot(pt[0] - prev[0], pt[1] - prev[1]) >= 4f && strokePoints.size() < 48) {
                        strokePoints.add(pt);
                    }
                }
            } else if (action == 1) {
                if (strokePoints.isEmpty()) strokePoints.add(pt);
                else strokePoints.add(pt);
                long dur = Math.max(40L, Math.min(1200L, System.currentTimeMillis() - strokeDownAt));
                Path path = new Path();
                float[] first = strokePoints.get(0);
                path.moveTo(first[0], first[1]);
                for (int i = 1; i < strokePoints.size(); i++) {
                    float[] p = strokePoints.get(i);
                    path.lineTo(p[0], p[1]);
                }
                strokePoints.clear();
                try {
                    GestureDescription gd = new GestureDescription.Builder()
                            .addStroke(new GestureDescription.StrokeDescription(path, 0, dur))
                            .build();
                    dispatchGesture(gd, null, null);
                } catch (Exception ignored) {
                    // gesture rejected while locked or transitioning
                }
            }
        });
    }

    void onScroll(double x, double y, double hScroll, double vScroll, int srcW, int srcH) {
        main.post(() -> {
            int[] dst = displaySize();
            int w = srcW > 0 ? srcW : dst[0];
            int h = srcH > 0 ? srcH : dst[1];
            float[] start = PhoneLinkProtocol.mapCoords(x, y, w, h, dst[0], dst[1]);
            float dx = (float) (hScroll * dst[0] * 0.14);
            float dy = (float) (vScroll * dst[1] * 0.14);
            float ex = Math.max(10f, Math.min(dst[0] - 10f, start[0] + dx));
            float ey = Math.max(10f, Math.min(dst[1] - 10f, start[1] + dy));
            Path path = new Path();
            path.moveTo(start[0], start[1]);
            path.lineTo(ex, ey);
            try {
                GestureDescription gd = new GestureDescription.Builder()
                        .addStroke(new GestureDescription.StrokeDescription(path, 0, 180))
                        .build();
                dispatchGesture(gd, null, null);
            } catch (Exception ignored) {
                // ignore
            }
        });
    }

    void performNav(String kind) {
        main.post(() -> {
            switch (kind) {
                case "back": performGlobalAction(GLOBAL_ACTION_BACK); break;
                case "home": performGlobalAction(GLOBAL_ACTION_HOME); break;
                case "recents": performGlobalAction(GLOBAL_ACTION_RECENTS); break;
                case "notifications": performGlobalAction(GLOBAL_ACTION_NOTIFICATIONS); break;
                case "power": performGlobalAction(GLOBAL_ACTION_LOCK_SCREEN); break;
                default: break;
            }
        });
    }

    void insertText(String text, boolean replaceClipboard, boolean paste) {
        if (text == null) return;
        main.post(() -> {
            if (replaceClipboard) {
                ClipboardManager cm = (ClipboardManager) getSystemService(Context.CLIPBOARD_SERVICE);
                if (cm != null) cm.setPrimaryClip(ClipData.newPlainText("Aither PC", text));
                if (!paste) return;
            }
            AccessibilityNodeInfo focus = findFocus(AccessibilityNodeInfo.FOCUS_INPUT);
            if (focus == null) return;
            try {
                if (paste && replaceClipboard) {
                    if (focus.performAction(AccessibilityNodeInfo.ACTION_PASTE)) return;
                }
                CharSequence cur = focus.getText();
                String existing = cur == null ? "" : cur.toString();
                Bundle args = new Bundle();
                args.putCharSequence(AccessibilityNodeInfo.ACTION_ARGUMENT_SET_TEXT_CHARSEQUENCE, existing + text);
                focus.performAction(AccessibilityNodeInfo.ACTION_SET_TEXT, args);
            } finally {
                focus.recycle();
            }
        });
    }

    void handleKey(int keycode) {
        if (keycode == 111) { performNav("back"); return; }
        main.post(() -> {
            AccessibilityNodeInfo focus = findFocus(AccessibilityNodeInfo.FOCUS_INPUT);
            if (focus == null) return;
            try {
                if (keycode == 67) { // Backspace
                    CharSequence cur = focus.getText();
                    if (cur != null && cur.length() > 0) {
                        Bundle args = new Bundle();
                        args.putCharSequence(AccessibilityNodeInfo.ACTION_ARGUMENT_SET_TEXT_CHARSEQUENCE,
                                cur.subSequence(0, cur.length() - 1));
                        focus.performAction(AccessibilityNodeInfo.ACTION_SET_TEXT, args);
                    }
                } else if (keycode == 66) { // Enter
                    focus.performAction(AccessibilityNodeInfo.AccessibilityAction.ACTION_IME_ENTER.getId());
                }
            } finally {
                focus.recycle();
            }
        });
    }

    private void pushUndo(String prev) {
        if (prev == null) return;
        if (!undoStack.isEmpty() && prev.equals(undoStack.get(undoStack.size() - 1))) return;
        undoStack.add(prev);
        while (undoStack.size() > 16) undoStack.remove(0);
    }

    /** Inject dictated text into the currently focused input field with auto-leading-space. */
    void injectDictation(String text, boolean pressEnter) {
        if (text == null || text.isEmpty()) return;
        main.post(() -> {
            AccessibilityNodeInfo focus = findFocus(AccessibilityNodeInfo.FOCUS_INPUT);
            if (focus == null) return;
            try {
                CharSequence cur = focus.getText();
                String existing = cur == null ? "" : cur.toString();
                pushUndo(existing);
                String next = DictationCommands.withAutoLeadingSpace(existing, text);
                Bundle args = new Bundle();
                args.putCharSequence(AccessibilityNodeInfo.ACTION_ARGUMENT_SET_TEXT_CHARSEQUENCE, next);
                focus.performAction(AccessibilityNodeInfo.ACTION_SET_TEXT, args);
                if (pressEnter) {
                    focus.performAction(AccessibilityNodeInfo.AccessibilityAction.ACTION_IME_ENTER.getId());
                }
            } finally {
                focus.recycle();
            }
        });
    }

    /** Replace the entire focused input field (used by "select all and replace with ..."). */
    void replaceAllText(String newText) {
        main.post(() -> {
            AccessibilityNodeInfo focus = findFocus(AccessibilityNodeInfo.FOCUS_INPUT);
            if (focus == null) return;
            try {
                CharSequence cur = focus.getText();
                pushUndo(cur == null ? "" : cur.toString());
                Bundle args = new Bundle();
                args.putCharSequence(AccessibilityNodeInfo.ACTION_ARGUMENT_SET_TEXT_CHARSEQUENCE,
                        newText == null ? "" : newText);
                focus.performAction(AccessibilityNodeInfo.ACTION_SET_TEXT, args);
            } finally {
                focus.recycle();
            }
        });
    }

    /** Inline voice replace ("replace X with Y") inside the focused input field. */
    void editFocusedField(String oldText, String newText) {
        if (oldText == null || oldText.isEmpty()) return;
        main.post(() -> {
            AccessibilityNodeInfo focus = findFocus(AccessibilityNodeInfo.FOCUS_INPUT);
            if (focus == null) return;
            try {
                CharSequence cur = focus.getText();
                String existing = cur == null ? "" : cur.toString();
                String updated = DictationCommands.applyExactReplace(existing, oldText, newText);
                if (updated != null && !updated.equals(existing)) {
                    pushUndo(existing);
                    Bundle args = new Bundle();
                    args.putCharSequence(AccessibilityNodeInfo.ACTION_ARGUMENT_SET_TEXT_CHARSEQUENCE, updated);
                    focus.performAction(AccessibilityNodeInfo.ACTION_SET_TEXT, args);
                }
            } finally {
                focus.recycle();
            }
        });
    }

    /** Strip the last sentence from the focused input field ("delete last sentence"). */
    void deleteLastSentence() {
        main.post(() -> {
            AccessibilityNodeInfo focus = findFocus(AccessibilityNodeInfo.FOCUS_INPUT);
            if (focus == null) return;
            try {
                CharSequence cur = focus.getText();
                String existing = cur == null ? "" : cur.toString();
                if (existing.isEmpty()) return;
                pushUndo(existing);
                String next = DictationCommands.deleteLastSentence(existing);
                Bundle args = new Bundle();
                args.putCharSequence(AccessibilityNodeInfo.ACTION_ARGUMENT_SET_TEXT_CHARSEQUENCE, next);
                focus.performAction(AccessibilityNodeInfo.ACTION_SET_TEXT, args);
            } finally {
                focus.recycle();
            }
        });
    }

    /** Dispatch keyboard-free input/navigation actions from voice or Fairy overlay bar. */
    void sendControlAction(String cmd) {
        if (cmd == null) return;
        switch (cmd) {
            case "enter": handleKey(66); return;
            case "backspace": handleKey(67); return;
            case "escape": performNav("back"); return;
            case "home": performNav("home"); return;
            default: break;
        }
        main.post(() -> {
            AccessibilityNodeInfo focus = findFocus(AccessibilityNodeInfo.FOCUS_INPUT);
            if (focus == null) return;
            try {
                CharSequence cur = focus.getText();
                String existing = cur == null ? "" : cur.toString();
                if ("select_all".equals(cmd)) {
                    Bundle args = new Bundle();
                    args.putInt(AccessibilityNodeInfo.ACTION_ARGUMENT_SELECTION_START_INT, 0);
                    args.putInt(AccessibilityNodeInfo.ACTION_ARGUMENT_SELECTION_END_INT, existing.length());
                    focus.performAction(AccessibilityNodeInfo.ACTION_SET_SELECTION, args);
                } else if ("copy".equals(cmd)) {
                    ClipboardManager cm = (ClipboardManager) getSystemService(Context.CLIPBOARD_SERVICE);
                    if (cm != null && !existing.isEmpty()) {
                        cm.setPrimaryClip(ClipData.newPlainText("Aither", existing));
                    }
                    focus.performAction(AccessibilityNodeInfo.ACTION_COPY);
                } else if ("paste".equals(cmd)) {
                    if (!focus.performAction(AccessibilityNodeInfo.ACTION_PASTE)) {
                        ClipboardManager cm = (ClipboardManager) getSystemService(Context.CLIPBOARD_SERVICE);
                        if (cm != null && cm.hasPrimaryClip() && cm.getPrimaryClip() != null
                                && cm.getPrimaryClip().getItemCount() > 0) {
                            CharSequence clip = cm.getPrimaryClip().getItemAt(0).coerceToText(this);
                            if (clip != null) {
                                pushUndo(existing);
                                Bundle args = new Bundle();
                                args.putCharSequence(AccessibilityNodeInfo.ACTION_ARGUMENT_SET_TEXT_CHARSEQUENCE,
                                        existing + clip.toString());
                                focus.performAction(AccessibilityNodeInfo.ACTION_SET_TEXT, args);
                            }
                        }
                    }
                } else if ("undo".equals(cmd)) {
                    if (!undoStack.isEmpty()) {
                        String prev = undoStack.remove(undoStack.size() - 1);
                        Bundle args = new Bundle();
                        args.putCharSequence(AccessibilityNodeInfo.ACTION_ARGUMENT_SET_TEXT_CHARSEQUENCE, prev);
                        focus.performAction(AccessibilityNodeInfo.ACTION_SET_TEXT, args);
                    }
                } else if ("tab".equals(cmd)) {
                    focus.performAction(AccessibilityNodeInfo.ACTION_NEXT_HTML_ELEMENT);
                }
            } finally {
                focus.recycle();
            }
        });
    }

    void openPackage(String pkg) {
        if (!PhoneLinkProtocol.validPackageName(pkg)) return;
        main.post(() -> {
            try {
                Intent i = getPackageManager().getLaunchIntentForPackage(pkg);
                if (i != null) {
                    i.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
                    startActivity(i);
                }
            } catch (Exception ignored) {
                // package unavailable
            }
        });
    }
}
