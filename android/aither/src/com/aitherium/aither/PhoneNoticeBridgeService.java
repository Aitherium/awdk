package com.aitherium.aither;

import android.app.Notification;
import android.app.RemoteInput;
import android.content.Intent;
import android.content.pm.ApplicationInfo;
import android.content.pm.PackageManager;
import android.os.Bundle;
import android.service.notification.NotificationListenerService;
import android.service.notification.StatusBarNotification;

import org.json.JSONArray;
import org.json.JSONObject;

import java.util.ArrayList;
import java.util.List;
import java.util.Map;
import java.util.concurrent.ConcurrentHashMap;

/**
 * Mirrors Android notifications to awdesk Fairies (Decision Cards) over PhoneLinkService,
 * and executes real Android RemoteInput direct replies, PendingIntent action buttons,
 * and two-way dismissals when the owner answers a Fairy on their PC.
 */
public class PhoneNoticeBridgeService extends NotificationListenerService {
    private static volatile PhoneNoticeBridgeService active;
    private final Map<String, StatusBarNotification> live = new ConcurrentHashMap<>();

    static PhoneNoticeBridgeService instance() {
        return active;
    }

    static boolean isEnabled() {
        return active != null;
    }

    @Override
    public void onListenerConnected() {
        super.onListenerConnected();
        active = this;
        live.clear();
        try {
            StatusBarNotification[] all = getActiveNotifications();
            if (all != null) {
                for (StatusBarNotification sbn : all) {
                    if (sbn != null && sbn.getKey() != null) live.put(sbn.getKey(), sbn);
                }
            }
        } catch (Exception ignored) {}
        PhoneLinkService.notifyCapabilitiesChanged(this);
        syncAll();
    }

    @Override
    public void onListenerDisconnected() {
        if (active == this) active = null;
        live.clear();
        PhoneLinkService.notifyCapabilitiesChanged(this);
        super.onListenerDisconnected();
    }

    @Override
    public void onNotificationPosted(StatusBarNotification sbn) {
        if (sbn == null || sbn.getKey() == null) return;
        if (shouldSkip(sbn)) return;
        live.put(sbn.getKey(), sbn);
        JSONObject item = toJson(sbn);
        if (item == null) return;
        try {
            JSONObject msg = new JSONObject();
            msg.put("kind", "notify.push");
            msg.put("notification", item);
            PhoneLinkService.sendJson(msg);
        } catch (Exception ignored) {}
    }

    @Override
    public void onNotificationRemoved(StatusBarNotification sbn) {
        if (sbn == null || sbn.getKey() == null) return;
        live.remove(sbn.getKey());
        try {
            JSONObject msg = new JSONObject();
            msg.put("kind", "notify.removed");
            msg.put("key", sbn.getKey());
            PhoneLinkService.sendJson(msg);
        } catch (Exception ignored) {}
    }

    void syncAll() {
        try {
            StatusBarNotification[] all = getActiveNotifications();
            if (all != null) {
                live.clear();
                for (StatusBarNotification sbn : all) {
                    if (sbn != null && sbn.getKey() != null && !shouldSkip(sbn)) {
                        live.put(sbn.getKey(), sbn);
                    }
                }
            }
        } catch (Exception ignored) {}
        JSONArray arr = new JSONArray();
        List<StatusBarNotification> items = new ArrayList<>(live.values());
        for (StatusBarNotification sbn : items) {
            JSONObject j = toJson(sbn);
            if (j != null) arr.put(j);
            if (arr.length() >= 25) break;
        }
        try {
            JSONObject msg = new JSONObject();
            msg.put("kind", "notify.sync");
            msg.put("notifications", arr);
            PhoneLinkService.sendJson(msg);
        } catch (Exception ignored) {}
    }

    /** Execute a reply, action button, or dismiss answered from a Fairy on the PC. */
    void handleCommand(JSONObject msg) {
        if (msg == null) return;
        String key = msg.optString("key", "");
        String cmd = msg.optString("cmd", msg.optString("action", "dismiss"));
        if (key.isEmpty()) return;
        if ("dismiss".equals(cmd)) {
            try { cancelNotification(key); } catch (Exception ignored) {}
            live.remove(key);
            return;
        }
        StatusBarNotification sbn = live.get(key);
        if (sbn == null || sbn.getNotification() == null) return;
        Notification.Action[] acts = sbn.getNotification().actions;
        if (acts == null || acts.length == 0) return;

        if ("reply".equals(cmd)) {
            String text = msg.optString("text", "").trim();
            if (text.isEmpty()) return;
            int idx = msg.optInt("actionIndex", -1);
            Notification.Action target = (idx >= 0 && idx < acts.length && hasRemoteInput(acts[idx]))
                    ? acts[idx] : firstReplyAction(acts);
            if (target == null || target.actionIntent == null) return;
            RemoteInput[] inputs = target.getRemoteInputs();
            if (inputs == null || inputs.length == 0) return;
            try {
                Intent fill = new Intent();
                Bundle res = new Bundle();
                res.putCharSequence(inputs[0].getResultKey(), text);
                RemoteInput.addResultsToIntent(inputs, fill, res);
                target.actionIntent.send(this, 0, fill);
            } catch (Exception ignored) {}
            return;
        }
        if ("action".equals(cmd)) {
            int idx = msg.optInt("actionIndex", -1);
            if (idx >= 0 && idx < acts.length && acts[idx] != null && acts[idx].actionIntent != null) {
                try { acts[idx].actionIntent.send(); } catch (Exception ignored) {}
            }
        }
    }

    private boolean shouldSkip(StatusBarNotification sbn) {
        String pkg = sbn.getPackageName();
        if (pkg == null || pkg.equals(getPackageName()) || "android".equals(pkg) || "com.android.systemui".equals(pkg)) {
            return true;
        }
        Notification n = sbn.getNotification();
        if (n == null) return true;
        if (sbn.isOngoing() || (n.flags & Notification.FLAG_GROUP_SUMMARY) != 0) return true;
        return false;
    }

    private JSONObject toJson(StatusBarNotification sbn) {
        if (shouldSkip(sbn)) return null;
        Notification n = sbn.getNotification();
        Bundle ex = n.extras;
        if (ex == null) return null;
        String title = str(ex.getCharSequence(Notification.EXTRA_TITLE));
        String big = str(ex.getCharSequence(Notification.EXTRA_BIG_TEXT));
        String text = big.isEmpty() ? str(ex.getCharSequence(Notification.EXTRA_TEXT)) : big;
        String sub = str(ex.getCharSequence(Notification.EXTRA_SUB_TEXT));
        if (title.isEmpty() && text.isEmpty()) return null;

        String appLabel = appName(sbn.getPackageName());
        boolean canReply = false;
        String replyLabel = "Reply";
        JSONArray actionsJson = new JSONArray();
        if (n.actions != null) {
            for (int i = 0; i < n.actions.length && actionsJson.length() < 4; i++) {
                Notification.Action a = n.actions[i];
                if (a == null || a.title == null) continue;
                String at = a.title.toString().trim();
                if (at.isEmpty()) continue;
                boolean ri = hasRemoteInput(a);
                if (ri && !canReply) {
                    canReply = true;
                    replyLabel = at;
                }
                try {
                    JSONObject aj = new JSONObject();
                    aj.put("index", i);
                    aj.put("title", at);
                    aj.put("hasRemoteInput", ri);
                    actionsJson.put(aj);
                } catch (Exception ignored) {}
            }
        }
        try {
            JSONObject j = new JSONObject();
            j.put("key", sbn.getKey());
            j.put("pkg", sbn.getPackageName());
            j.put("app", appLabel);
            j.put("title", title);
            j.put("text", text);
            j.put("subText", sub);
            j.put("category", n.category == null ? "" : n.category);
            j.put("ongoing", false);
            j.put("canReply", canReply);
            j.put("replyLabel", replyLabel);
            j.put("actions", actionsJson);
            j.put("timestamp", sbn.getPostTime());
            return j;
        } catch (Exception e) {
            return null;
        }
    }

    private String appName(String pkg) {
        try {
            PackageManager pm = getPackageManager();
            ApplicationInfo ai = pm.getApplicationInfo(pkg, 0);
            CharSequence l = pm.getApplicationLabel(ai);
            if (l != null && l.length() > 0) return l.toString();
        } catch (Exception ignored) {}
        return pkg;
    }

    private static boolean hasRemoteInput(Notification.Action a) {
        return a != null && a.getRemoteInputs() != null && a.getRemoteInputs().length > 0;
    }

    private static Notification.Action firstReplyAction(Notification.Action[] acts) {
        for (Notification.Action a : acts) if (hasRemoteInput(a)) return a;
        return null;
    }

    private static String str(CharSequence c) {
        return c == null ? "" : c.toString().trim();
    }
}
