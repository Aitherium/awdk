package com.aitherium.aither;

import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.content.pm.PackageInstaller;

/**
 * Receives Android's PackageInstaller callback for companion family app installs
 * initiated by {@link FamilyApps}. When Android requires a one-time user confirmation
 * (first install of a new package), posts a notification carrying Android's EXTRA_INTENT
 * so one tap opens the system confirmation dialog via {@link UpdateActivity}.
 */
public class FamilyInstallResult extends BroadcastReceiver {
    @Override
    public void onReceive(Context ctx, Intent i) {
        int st = i.getIntExtra(PackageInstaller.EXTRA_STATUS, PackageInstaller.STATUS_FAILURE);
        String app = i.getStringExtra("app");
        String label = i.getStringExtra("label");
        String version = i.getStringExtra("version");
        String msg = i.getStringExtra(PackageInstaller.EXTRA_STATUS_MESSAGE);
        String name = (label == null || label.isEmpty() ? "App" : label)
                + (version == null || version.isEmpty() ? "" : " " + version);
        if (st == PackageInstaller.STATUS_SUCCESS) {
            Updater.remember(ctx, name + " installed");
            return;
        }
        if (st == PackageInstaller.STATUS_PENDING_USER_ACTION) {
            @SuppressWarnings("deprecation")
            Intent confirm = i.getParcelableExtra(Intent.EXTRA_INTENT);
            if (!new Config(ctx).childDevice() && confirm != null) {
                Updater.remember(ctx, name + " awaiting one-tap confirmation");
                FamilyApps.notifyConfirm(ctx, app, label == null ? "App" : label,
                        version == null ? "" : version, confirm);
                return;
            }
        }
        Updater.remember(ctx, name + " install status " + UpdatePolicy.statusName(st)
                + (msg == null || msg.isEmpty() ? "" : " (" + msg + ")"));
    }
}
