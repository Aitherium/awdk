package com.aitherium.aither;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.Context;
import android.content.Intent;
import android.content.pm.ServiceInfo;
import android.net.ConnectivityManager;
import android.net.Network;
import android.net.NetworkCapabilities;
import android.net.NetworkRequest;
import android.os.Build;
import android.os.IBinder;

/**
 * "On duty for approvals": while the guardian leaves it on, this foreground service holds
 * ONE outbound long-poll on the household inbox (Notices.poll, 25 s per round), so an
 * approval card reaches this phone within seconds with Aither closed, without Google Play
 * Services and without any inbound path to the phone. The same long-poll carries the owner's
 * decision cards (urgent notices). Off by default; an adult turns it on with Settings >
 * Alerts > "Instant alerts on this phone" (or the page asks through window.AitherApp.setApprovalsOnDuty).
 *
 * Errors back off from 5 s to 2 min, and wake immediately when the network reconnects or when
 * the app signs in again. Android's battery optimisation can still pause the network in deep
 * sleep: the settings row "Allow running with the screen off" is what keeps duty working then.
 */
public class DutyService extends Service {
    static final int NOTE_ID = 7;
    static volatile String state = "off";
    private static volatile boolean alive;
    private static volatile DutyService instance;
    private final Object wakeMonitor = new Object();
    private volatile boolean running;
    private Thread loop;
    private ConnectivityManager.NetworkCallback netCallback;

    static boolean isAlive() {
        return alive;
    }

    /** Wake a sleeping backoff immediately (e.g. after sign-in or network reconnect). */
    static void wakeNow() {
        DutyService svc = instance;
        if (svc == null) return;
        synchronized (svc.wakeMonitor) {
            svc.wakeMonitor.notifyAll();
        }
    }

    static void sync(Context c) {
        Intent svc = new Intent(c, DutyService.class);
        if (new Config(c).approvalsOnDuty()) {
            try {
                c.startForegroundService(svc);
                wakeNow();
            } catch (RuntimeException e) {
                state = "starts when Aither next opens";
            }
        } else {
            c.stopService(svc);
        }
    }

    @Override
    public void onCreate() {
        super.onCreate();
        instance = this;
        NotificationManager nm = getSystemService(NotificationManager.class);
        nm.createNotificationChannel(new NotificationChannel("duty", "Instant alerts (on duty)", NotificationManager.IMPORTANCE_MIN));
        PendingIntent open = PendingIntent.getActivity(this, NOTE_ID,
                new Intent(this, SettingsActivity.class), PendingIntent.FLAG_IMMUTABLE);
        Notification n = new Notification.Builder(this, "duty")
                .setSmallIcon(android.R.drawable.ic_lock_idle_lock)
                .setContentTitle("Instant alerts on")
                .setContentText("Decisions and approvals reach this phone right away")
                .setContentIntent(open)
                .setOngoing(true)
                .build();
        if (Build.VERSION.SDK_INT >= 34) {
            startForeground(NOTE_ID, n, ServiceInfo.FOREGROUND_SERVICE_TYPE_SPECIAL_USE);
        } else {
            startForeground(NOTE_ID, n);
        }
        try {
            ConnectivityManager cm = getSystemService(ConnectivityManager.class);
            if (cm != null) {
                netCallback = new ConnectivityManager.NetworkCallback() {
                    @Override
                    public void onAvailable(Network network) {
                        wakeNow();
                    }

                    @Override
                    public void onCapabilitiesChanged(Network network, NetworkCapabilities caps) {
                        if (caps != null && caps.hasCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET)) {
                            wakeNow();
                        }
                    }
                };
                cm.registerNetworkCallback(
                        new NetworkRequest.Builder()
                                .addCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET)
                                .build(),
                        netCallback);
            }
        } catch (Exception ignored) { /* best-effort reconnect wake */ }
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        if (!new Config(this).approvalsOnDuty()) {
            stopSelf();
            return START_NOT_STICKY;
        }
        if (loop == null || !loop.isAlive()) {
            running = true;
            loop = new Thread(this::run, "aither-duty");
            loop.start();
        } else {
            wakeNow();
        }
        return START_STICKY;
    }

    private boolean sleepInterruptible(long ms) {
        synchronized (wakeMonitor) {
            if (!running) return false;
            try {
                wakeMonitor.wait(ms);
            } catch (InterruptedException e) {
                return false;
            }
            return running;
        }
    }

    private void run() {
        alive = true;
        long backoff = 5_000L;
        try {
            while (running) {
                int code = Notices.poll(this, 25);
                if (code == 200) {
                    state = "on duty · " + Notices.last;
                    backoff = 5_000L;
                    // a server that answers at once (no long-poll) must not become a busy loop
                    if (!sleepInterruptible(1_000L)) return;
                    continue;
                }
                state = code == 401 ? "waiting for you to sign in"
                        : code == 403 ? "notifications are off for Aither" : "reconnecting (" + code + ")";
                long wait = code == 401 || code == 403 ? 120_000L : backoff;
                backoff = Math.min(backoff * 2, 120_000L);
                if (!sleepInterruptible(wait)) return;
            }
        } finally {
            alive = false;
        }
    }

    @Override
    public void onDestroy() {
        running = false;
        alive = false;
        if (instance == this) instance = null;
        if (netCallback != null) {
            try {
                ConnectivityManager cm = getSystemService(ConnectivityManager.class);
                if (cm != null) cm.unregisterNetworkCallback(netCallback);
            } catch (Exception ignored) { /* already unregistered */ }
            netCallback = null;
        }
        synchronized (wakeMonitor) {
            wakeMonitor.notifyAll();
        }
        if (loop != null) loop.interrupt();
        state = "off";
        super.onDestroy();
    }

    @Override
    public IBinder onBind(Intent intent) { return null; }
}
