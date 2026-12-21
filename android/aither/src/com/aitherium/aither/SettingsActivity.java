package com.aitherium.aither;

import android.Manifest;
import android.app.Activity;
import android.content.Intent;
import android.net.Uri;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.os.PowerManager;
import android.provider.Settings;
import android.view.View;
import android.widget.LinearLayout;
import android.widget.Switch;
import android.widget.TextView;

import org.json.JSONObject;

/** The owner's controls on the phone: what it lends, when, and a stop switch. */
public class SettingsActivity extends Activity {
    private Config cfg;
    private TextView status;
    private TextView storageStatus;
    private TextView localStatus;
    private TextView nodeStatus;
    private TextView alertsStatus;
    private TextView workerStatus;
    private TextView fileIndexStatus;
    private TextView meshStatus;
    private Switch fileIndex;
    private Switch alerts;
    private TextView connected;
    private TextView mdmStrip;
    private final LinearLayout[] tabPanels = new LinearLayout[4];
    private final TextView[] tabButtons = new TextView[4];
    private int activeTab = 0;
    private final Handler h = new Handler(Looper.getMainLooper());
    private int ticks;

    @Override
    protected void onCreate(Bundle b) {
        super.onCreate(b);
        cfg = new Config(this);
        if (android.os.Build.VERSION.SDK_INT >= 33
                && checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != 0) {
            getSharedPreferences("push", MODE_PRIVATE).edit().putBoolean("notif_asked", true).apply();
            requestPermissions(new String[] {Manifest.permission.POST_NOTIFICATIONS}, 1);
        }
        // A child's phone gets the lite screen: no lending, assistant, calendar or model switches.
        boolean lite = cfg.childDevice();
        int pad = Ui.dp(this, 16);
        status = dim(); // lending status, refreshed every second by tick
        storageStatus = dim(); // the family storage pool, refreshed by tick
        localStatus = dim(); // the model on this phone
        nodeStatus = dim(); // version, workspace node, updates
        alertsStatus = dim(); // instant alerts: duty + permission

        LinearLayout pFleet = tabColumn(pad);
        LinearLayout pFairies = tabColumn(pad);
        LinearLayout pAi = tabColumn(pad);
        LinearLayout pSystem = tabColumn(pad);
        tabPanels[0] = pFleet;
        tabPanels[1] = pFairies;
        tabPanels[2] = pAi;
        tabPanels[3] = pSystem;

        // ==================== TAB 0: FLEET MDM ====================
        if (!lite) {
            pFleet.addView(Ui.section(this, "Fleet command & nodes"));
            LinearLayout meshCard = Ui.card(this);
            row(meshCard, Ui.action(this, "Native Radial & Voice OS (HomeOS / AitherOS / UprizeOS)", v ->
                    startActivity(new Intent(this, UprizeActivity.class))),
                    "Shared native radial quick menu & voice OS matched to your license evolution ("
                            + cfg.licenseProfile().summary() + ").");
            row(meshCard, Ui.action(this, "AitherMesh nodes & voice", v ->
                    startActivity(new Intent(this, MeshActivity.class))),
                    "Route voice/inference across online mesh nodes and switch hardware-adaptive postures.");
            meshStatus = dim();
            meshCard.addView(meshStatus);
            if (Flavor.allowsPcLink()) {
                row(meshCard, Ui.action(this, "PC Link (awdesk & Desktop Fairies)", v ->
                        startActivity(new Intent(this, DeskPairActivity.class))),
                        "Pair with awdesk over Wi-Fi, Mesh, or Tunnel — mirror phone & sync Fairies.");
            }
            pFleet.addView(meshCard);

            pFleet.addView(Ui.section(this, "Pair & enroll devices"));
            LinearLayout pairCard = Ui.card(this);
            row(pairCard, Ui.action(this, "Link a device (Watch / TV / Laptop)", v ->
                    startActivity(new Intent(this, LinkActivity.class))),
                    "Scan a device code with your camera or enter it to enroll into your fleet.");
            row(pairCard, Ui.action(this, "Nearby devices (Bluetooth)", v ->
                    startActivity(new Intent(this, NearbyDevicesActivity.class))),
                    "Discover and pair a Pixel Watch or phone next to you over BLE.");
            row(pairCard, Ui.action(this, "Add this phone nearby", v ->
                    startActivity(new Intent(this, BleJoinActivity.class))),
                    "Join your fleet from another phone that is already enrolled.");
            pFleet.addView(pairCard);

            // ---- Help my fleet (WorkerService): this phone takes whole small jobs in parallel
            pFleet.addView(Ui.section(this, "Help my fleet"));
            LinearLayout fleet = Ui.card(this);
            row(fleet, workerToggle("Help my fleet: run small jobs", "worker_on", cfg.workerOn()),
                    "Bonsai 1.7B on this phone answers small jobs for your AitherOS fleet "
                    + "(tagging, sorting, short summaries) over your private Tailscale mesh.");
            TextView par = Ui.action(this, parallelLabel(), null);
            par.setOnClickListener(v -> {
                cfg.set("worker_parallel", cfg.workerParallel() % Worker.MAX_PARALLEL + 1);
                par.setText(parallelLabel());
                WorkerService.sync(this);
            });
            row(fleet, par, "Tap to change concurrency (1 to 4).");
            row(fleet, workerToggle("Only when charging and on Wi-Fi", "worker_guard", cfg.workerGuard()),
                    "Stops worker immediately if unplugged or off Wi-Fi.");
            Switch gpu = Ui.style(new Switch(this));
            gpu.setText("Use the GPU");
            gpu.setChecked(false);
            gpu.setEnabled(false);
            row(fleet, gpu, "CPU engine active; GPU offload lands in v0.5.7.");
            workerStatus = dim();
            fleet.addView(workerStatus);
            pFleet.addView(fleet);

            pFleet.addView(Ui.section(this, "Memory lending (KVHolder)"));
            LinearLayout lend = Ui.card(this);
            row(lend, toggle("Lend memory to my models", "enabled", cfg.enabled()),
                    "Allow fleet models to keep part of their KV cache on this phone.");
            row(lend, toggle("Only while charging", "only_charging", cfg.onlyCharging()),
                    "Lend only while plugged in.");
            row(lend, toggle("Only on Wi-Fi", "only_wifi", cfg.onlyWifi()),
                    "Never use mobile data for lending.");
            lend.addView(status);
            pFleet.addView(lend);
        }

        // ==================== TAB 1: FAIRIES & ALERTS ====================
        if (!lite) {
            pFairies.addView(Ui.section(this, "Fairy presence & sync"));
            LinearLayout fCard = Ui.card(this);
            if (Flavor.allowsOverlay()) { // Play and --family-shield drop SYSTEM_ALERT_WINDOW / FairyOverlayService
                Switch fairy = Ui.style(new Switch(this));
                fairy.setText("Floating fairy over other apps");
                fairy.setChecked(getSharedPreferences("fairy", MODE_PRIVATE).getBoolean("on", false)
                        && Settings.canDrawOverlays(this));
                fairy.setOnCheckedChangeListener((v, checked) -> setFairy(fairy, checked));
                row(fCard, fairy, "Synced live with Desktop (awdesk), Watch, awconnect & aitherium.com — tap to talk or answer decision cards.");
            }
            row(fCard, Ui.action(this, "Make Aither this phone's assistant", v -> askAssistantRole()),
                    "Hold the home button or swipe corner to summon Aither anywhere.");
            if (Flavor.allowsPcLink()) {
                row(fCard, Ui.action(this, "Open PC Link & Desktop Fairies", v ->
                        startActivity(new Intent(this, DeskPairActivity.class))),
                        "Sync fairy state, notifications, and handoffs with your desktop.");
            }
            pFairies.addView(fCard);

            if (!"child".equals(cfg.profileKind())) {
                pFairies.addView(Ui.section(this, "Alerts & decision cards"));
                LinearLayout al = Ui.card(this);
                alerts = Ui.style(new Switch(this));
                alerts.setText("Instant alerts on this phone");
                alerts.setChecked(alertsOn());
                alerts.setOnCheckedChangeListener((v, checked) -> setAlerts(checked));
                row(al, alerts, "Decision cards & household approvals arrive in seconds even when closed.");
                al.addView(alertsStatus);
                row(al, Ui.action(this, "Send a test alert", v -> sendTest()),
                        "Verify end-to-end decision alert delivery to this phone.");
                pFairies.addView(al);
            }
        }

        // ==================== TAB 2: ON-DEVICE AI ====================
        if (!lite) {
            pAi.addView(Ui.section(this, "AI & voice on this phone"));
            LinearLayout ai = Ui.card(this);
            row(ai, toggleLlm(), "Run Bonsai on-device so Phone & paired Watch work offline.");
            row(ai, toggleNano(), NANO_DISCLOSURE);
            row(ai, Ui.action(this, "Use it from AitherOS in the browser", v -> {
                String t = cfg.rotateLlmToken();
                cfg.set("llm_paired", true);
                Uri u = Uri.parse("https://app.aitherium.com/#local-pair=" + t + "&port=" + LocalProxy.PORT);
                try { startActivity(new Intent(Intent.ACTION_VIEW, u).addCategory(Intent.CATEGORY_BROWSABLE)); }
                catch (RuntimeException e) { /* no browser */ }
            }), "Pairs aitherium.com / awconnect in your browser with this phone's local model.");
            ai.addView(localStatus);
            pAi.addView(ai);

            pAi.addView(Ui.section(this, "On-device vision"));
            LinearLayout vis = Ui.card(this);
            row(vis, toggleVision(), "SmolVLM 500M (" + Vision.sizeMb() + ", Apache-2.0) — runs locally; off routes to Aither online.");
            row(vis, Ui.action(this, "Ask about a picture", v ->
                    startActivity(new Intent(this, DescribeActivity.class))),
                    "Take or pick a photo and analyze it on-device.");
            pAi.addView(vis);
        }

        // ==================== TAB 3: SYSTEM & ACCOUNT ====================
        LinearLayout sysTarget = lite ? pFleet : pSystem;
        sysTarget.addView(Ui.section(this, "Account & this phone"));
        LinearLayout acct = Ui.card(this);
        if (!lite) {
            row(acct, Ui.action(this, "My account", v -> startActivity(new Intent(Intent.ACTION_VIEW,
                    Uri.parse(AppTabs.ORIGIN + AppTabs.ACCOUNT_PATH)).setClass(this, MainActivity.class))),
                    "Profile, passkeys, and security in Aither.");
            OsEvolution.Profile lic = cfg.licenseProfile();
            TextView osBtn = Ui.action(this, osStageButtonLabel(lic), null);
            osBtn.setOnClickListener(v -> {
                OsEvolution.Profile curLic = cfg.licenseProfile();
                String next = OsEvolution.nextAllowedStage(cfg.osStage(), curLic);
                if (next.equals(cfg.osStage())) {
                    android.widget.Toast.makeText(this,
                            OsEvolution.metaFor(next).displayName + " active (" + curLic.tierLabel()
                                    + " license — upgrade tier to unlock additional OS evolutions)",
                            android.widget.Toast.LENGTH_LONG).show();
                } else {
                    cfg.setOsStage(next);
                    osBtn.setText(osStageButtonLabel(curLic));
                    android.widget.Toast.makeText(this,
                            "OS evolution switched to " + OsEvolution.metaFor(next).displayName,
                            android.widget.Toast.LENGTH_SHORT).show();
                }
            });
            row(acct, osBtn, "License: " + lic.summary() + ". Tap to switch among your licensed OS evolutions.");
        }
        row(acct, Ui.action(this, "Allow running with the screen off", v -> askBattery()),
                "Prevents Android doze from pausing fleet check-ins and instant alerts.");
        if (!lite) {
            Switch cal = Ui.style(new Switch(this));
            cal.setText("Agents may read my calendar");
            cal.setChecked(cfg.toolCalendar());
            cal.setOnCheckedChangeListener((v, checked) -> {
                cfg.set("tool_calendar", checked);
                if (checked && checkSelfPermission(Manifest.permission.READ_CALENDAR) != 0) {
                    requestPermissions(new String[] {Manifest.permission.READ_CALENDAR}, 2);
                }
                syncHearth(checked);
            });
            row(acct, cal, "Next 14 days synced to Hearth (titles, times, places). Off deletes them.");
            connected = dim();
            connected.setText("Connected: checking…");
            acct.addView(connected);
            row(acct, Ui.action(this, "Connect email", v -> startActivity(new Intent(Intent.ACTION_VIEW,
                    Uri.parse(AppTabs.ORIGIN + "/workspace/settings?tab=mail-calendar")).setClass(this, MainActivity.class))),
                    "Read-only mailbox for Hearth (sends always require approval).");
            refreshConnected();
        }
        sysTarget.addView(acct);

        if (!lite) {
            sysTarget.addView(Ui.section(this, "Files"));
            LinearLayout files = Ui.card(this);
            row(files, fileIndexToggle(), FILE_INDEX_EXPLAIN);
            row(files, Ui.action(this, "Add a folder", v -> pickFolder()),
                    "Pick another folder to index in Strata.");
            fileIndexStatus = dim();
            files.addView(fileIndexStatus);
            sysTarget.addView(files);
        }

        sysTarget.addView(Ui.section(this, "Updates"));
        LinearLayout upd = Ui.card(this);
        if (Flavor.allowsSelfUpdate()) {
            TextView updState = dim();
            updState.setText("Version " + Config.VERSION);
            row(upd, Ui.action(this, "Check for an update", v -> {
                updState.setText("Checking…");
                new Thread(() -> {
                    Updater.Check c = new Updater(this).check(false);
                    String said = UpdateAnswer.of(c.apk != null, c.latest, c.state);
                    runOnUiThread(() -> updState.setText(said));
                    if (c.apk != null) startActivity(new Intent(this, UpdateActivity.class));
                }, "aither-update").start();
            }), "Aither also checks automatically and alerts you when an OTA is ready.");
            upd.addView(updState);
        } else {
            row(upd, Ui.text(this, Flavor.STORE
                    ? "Google Play keeps Aither up to date"
                    : "Family Shield build: in-app APK installs are disabled", 16, Ui.INK),
                    "Nothing to do here.");
        }
        sysTarget.addView(upd);

        sysTarget.addView(Ui.section(this, "Family"));
        LinearLayout famCard = Ui.card(this);
        Switch fam = Ui.style(new Switch(this));
        fam.setText("Share it with my family (only while charging)");
        fam.setChecked(cfg.shareFamily());
        if ("child".equals(cfg.profileKind())) {
            fam.setEnabled(false);
            fam.setText("Shared with the family when your guardian turns it on");
        }
        fam.setOnCheckedChangeListener((v, checked) -> {
            cfg.setShareLocally(checked);
            if (cfg.llmEnabled()) startForegroundService(new Intent(this, LlmService.class));
        });
        row(famCard, fam, lite ? "Your grown-up decides this."
                : "Your family's devices may use this phone's AI while it charges.");
        row(famCard, storageToggle(), "child".equals(cfg.profileKind())
                ? "Your grown-up decides this, and how much space it may use."
                : "Lends free space to your family's mesh while charging on Wi-Fi.");
        famCard.addView(storageStatus);
        sysTarget.addView(famCard);

        sysTarget.addView(Ui.section(this, "About"));
        LinearLayout about = Ui.card(this);
        row(about, Ui.action(this, "Report a problem or an AI answer", v -> Report.open(this, "", "Aither settings")),
                "Send diagnostics straight to the team.");
        about.addView(nodeStatus);
        sysTarget.addView(about);

        LinearLayout host = new LinearLayout(this);
        host.setOrientation(LinearLayout.VERTICAL);
        host.addView(pFleet);
        if (!lite) {
            host.addView(pFairies);
            host.addView(pAi);
            host.addView(pSystem);
        }

        android.widget.ScrollView scroll = new android.widget.ScrollView(this);
        scroll.addView(host);
        LinearLayout screen = new LinearLayout(this);
        screen.setOrientation(LinearLayout.VERTICAL);
        screen.setBackgroundColor(Ui.BG);
        LinearLayout bar = Ui.bar(this);
        bar.addView(Ui.icon(this, R.drawable.ic_nav_back, "Back to Aither", v -> finish()));
        TextView title = Ui.barTitle(this);
        title.setText(lite ? "Settings" : "Fleet & Device Control");
        bar.addView(title);
        screen.addView(bar);
        screen.addView(Ui.rule(this));

        if (!lite) {
            // Live Fleet MDM Telemetry Strip
            mdmStrip = Ui.text(this, "Fleet MDM · loading…", 12, Ui.DIM);
            mdmStrip.setPadding(pad, Ui.dp(this, 8), pad, Ui.dp(this, 8));
            mdmStrip.setBackgroundColor(Ui.CARD);
            screen.addView(mdmStrip);
            screen.addView(Ui.rule(this));

            // 4-Tab Segmented MDM Control Bar
            LinearLayout tabBar = new LinearLayout(this);
            tabBar.setOrientation(LinearLayout.HORIZONTAL);
            tabBar.setPadding(Ui.dp(this, 10), Ui.dp(this, 8), Ui.dp(this, 10), Ui.dp(this, 8));
            tabBar.setBackgroundColor(Ui.BG);
            String[] labels = {"Fleet", "Fairies", "Local AI", "System"};
            for (int i = 0; i < 4; i++) {
                final int idx = i;
                TextView tb = Ui.text(this, labels[i], 13, Ui.INK);
                tb.setGravity(android.view.Gravity.CENTER);
                tb.setPadding(Ui.dp(this, 4), Ui.dp(this, 9), Ui.dp(this, 4), Ui.dp(this, 9));
                tb.setOnClickListener(v -> selectTab(idx, scroll));
                LinearLayout.LayoutParams tlp = new LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f);
                if (i > 0) tlp.leftMargin = Ui.dp(this, 6);
                tabBar.addView(tb, tlp);
                tabButtons[i] = tb;
            }
            screen.addView(tabBar);
            screen.addView(Ui.rule(this));
            selectTab(0, scroll);
        }

        screen.addView(scroll, new LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, 0, 1f));
        setContentView(screen);
        Edge.fit(screen);
        // only a fresh launch carries a link to act on, never a task restored from history
        if (b == null && (getIntent().getFlags() & Intent.FLAG_ACTIVITY_LAUNCHED_FROM_HISTORY) == 0) {
            handle(getIntent());
        }
    }

    private LinearLayout tabColumn(int pad) {
        LinearLayout c = new LinearLayout(this);
        c.setOrientation(LinearLayout.VERTICAL);
        c.setPadding(pad, pad / 2, pad, pad * 2);
        return c;
    }

    private void selectTab(int idx, android.widget.ScrollView scroll) {
        activeTab = idx;
        for (int i = 0; i < tabPanels.length; i++) {
            if (tabPanels[i] != null) tabPanels[i].setVisibility(i == idx ? View.VISIBLE : View.GONE);
            if (tabButtons[i] != null) {
                boolean on = (i == idx);
                tabButtons[i].setTextColor(on ? Ui.BG : Ui.DIM);
                tabButtons[i].setBackground(Ui.round(this, on ? Ui.ACCENT : Ui.CARD, 10, on ? 0 : Ui.LINE));
            }
        }
        if (scroll != null) scroll.scrollTo(0, 0);
    }

    @Override
    protected void onNewIntent(Intent i) {
        super.onNewIntent(i);
        handle(i);
    }

    @Override
    protected void onResume() {
        super.onResume();
        syncAlertsSwitch(); // back from Android's notification or battery page
        h.post(tick);
    }

    /** Instant alerts are on: on duty AND Aither may post notifications. */
    private boolean alertsOn() {
        return cfg.approvalsOnDuty() && FamilyNotices.allowed(this);
    }

    private void syncAlertsSwitch() {
        if (alerts == null) return;
        alerts.setOnCheckedChangeListener(null);
        alerts.setChecked(alertsOn());
        alerts.setOnCheckedChangeListener((v, checked) -> setAlerts(checked));
    }

    /** One switch: on duty (DutyService), the notification permission, then the battery hint
     *  (deep sleep pauses the long-poll unless Aither may run with the screen off). */
    private void setAlerts(boolean on) {
        cfg.set("approvals_duty", on);
        DutyService.sync(this);
        if (!on) return;
        if (FamilyNotices.askAlerts(this, 4)) askBattery(); // else after Android's answer
    }

    @Override
    public void onRequestPermissionsResult(int code, String[] perms, int[] results) {
        super.onRequestPermissionsResult(code, perms, results);
        // READ_CALENDAR granted for the calendar switch: send Hearth the calendar now
        if (code == 2 && results.length > 0 && results[0] == 0) syncHearth(true);
        if (code == 4) {
            if (results.length > 0 && results[0] == 0) {
                DutyService.sync(this);
                askBattery();
            } else {
                android.widget.Toast.makeText(this, "Aither needs notifications to alert you. "
                        + "Tap the switch again to open Android's settings.", android.widget.Toast.LENGTH_LONG).show();
            }
        }
    }

    /** What turning on "Index my files in Strata" means, in plain words, under its switch. */
    static final String FILE_INDEX_EXPLAIN =
            "Off unless you turn it on. You pick the folders; Aither sends their file names, sizes and "
            + "dates to your Strata so you can find them from any of your devices. Never the files "
            + "themselves. Runs while charging on Wi-Fi, about every 6 hours. Off forgets the folders; "
            + "the list already sent stays in Strata.";

    static final int PICK_FOLDER = 7;

    /** "Index my files in Strata": on asks Android's folder picker first; nothing without a pick. */
    private View fileIndexToggle() {
        fileIndex = Ui.style(new Switch(this));
        fileIndex.setText("Index my files in Strata");
        fileIndex.setChecked(FileIndexJob.enabled(this));
        fileIndex.setOnCheckedChangeListener((v, checked) -> {
            if (v.getTag() != null) return;
            if (!checked) {
                FileIndexJob.setOn(this, false);
                return;
            }
            if (FileIndexJob.grants(this).isEmpty()) pickFolder();
            else {
                FileIndexJob.setOn(this, true);
                FileIndexJob.runSoon(this);
            }
        });
        return fileIndex;
    }

    /** Android's own folder picker (Storage Access Framework): read access to that folder only. */
    private void pickFolder() {
        Intent i = new Intent(Intent.ACTION_OPEN_DOCUMENT_TREE)
                .addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION | Intent.FLAG_GRANT_PERSISTABLE_URI_PERMISSION);
        try {
            startActivityForResult(i, PICK_FOLDER);
        } catch (RuntimeException e) {
            android.widget.Toast.makeText(this, "This phone has no folder picker", android.widget.Toast.LENGTH_LONG).show();
            syncFileIndexSwitch();
        }
    }

    @Override
    protected void onActivityResult(int code, int result, Intent data) {
        super.onActivityResult(code, result, data);
        if (code != PICK_FOLDER) return;
        Uri tree = result == RESULT_OK && data != null ? data.getData() : null;
        if (tree != null) {
            if (!FileIndex.AUTHORITY.equals(tree.getAuthority())
                    || FileIndex.pathOf(android.provider.DocumentsContract.getTreeDocumentId(tree)) == null) {
                android.widget.Toast.makeText(this, "Pick a folder on this phone's own storage",
                        android.widget.Toast.LENGTH_LONG).show();
            } else {
                getContentResolver().takePersistableUriPermission(tree, Intent.FLAG_GRANT_READ_URI_PERMISSION);
                FileIndexJob.setOn(this, true);
                FileIndexJob.runSoon(this);
            }
        }
        syncFileIndexSwitch();
    }

    private void syncFileIndexSwitch() {
        if (fileIndex == null) return;
        boolean on = FileIndexJob.enabled(this);
        if (fileIndex.isChecked() == on) return;
        // a cancelled picker leaves it off; setOn(false) would forget the folders already granted
        fileIndex.setTag(Boolean.TRUE); // the listener skips a change made here
        fileIndex.setChecked(on);
        fileIndex.setTag(null);
    }

    /** Settings > Alerts > "Send a test alert". */
    private void sendTest() {
        android.widget.Toast.makeText(this, "Sending a test alert…", android.widget.Toast.LENGTH_SHORT).show();
        new Thread(() -> {
            int code = Notices.test(this);
            String say = code == 201 ? (FamilyNotices.allowed(this) ? "Sent. It should show in a moment."
                            : "Sent, but notifications are off for Aither: turn on Instant alerts.")
                    : code == 401 ? "Sign in to Aither first, then try again."
                    : code == 429 ? "That's enough tests for now. Try again in a few minutes."
                    : code == 0 ? "No connection. Try again." : "The test was not sent (" + code + ").";
            runOnUiThread(() -> android.widget.Toast.makeText(this, say, android.widget.Toast.LENGTH_LONG).show());
        }, "aither-alert-test").start();
    }

    @Override
    protected void onPause() {
        h.removeCallbacks(tick);
        super.onPause();
    }

    /** A control and the one plain line under it that says what it does. */
    /** The floating fairy (FairyOverlayService). Drawing over other apps needs the person's
     *  own grant in Android's settings; until it is given the switch stays off, and the
     *  person flips it again after granting. */
    private void setFairy(Switch sw, boolean on) {
        if (on && !Settings.canDrawOverlays(this)) {
            sw.setChecked(false);
            try {
                startActivity(new Intent(Settings.ACTION_MANAGE_OVERLAY_PERMISSION,
                        Uri.parse("package:" + getPackageName())));
            } catch (RuntimeException e) {
                // no overlay settings screen on this device: nothing to open
            }
            return;
        }
        getSharedPreferences("fairy", MODE_PRIVATE).edit().putBoolean("on", on).apply();
        Intent i = new Intent(this, FairyOverlayService.class)
                .setAction(on ? FairyOverlayService.ACTION_SHOW : FairyOverlayService.ACTION_HIDE);
        try {
            if (on) startForegroundService(i);
            else startService(i);
        } catch (RuntimeException e) {
            // a refused foreground start: the stored switch is the record; it starts next time
        }
    }

    private void row(LinearLayout card, View control, String explain) {
        card.addView(control);
        card.addView(Ui.note(this, explain));
    }

    /** A live status line (tick fills it). */
    private TextView dim() {
        TextView t = Ui.text(this, "", 12, Ui.FAINT);
        t.setPadding(0, Ui.dp(this, 2), 0, Ui.dp(this, 10));
        return t;
    }

    private void handle(Intent i) {
        Uri u = i == null ? null : i.getData();
        if (u != null && cfg.acceptPairLink(u)) {
            startForegroundService(new Intent(this, HolderService.class));
            askBattery();
        } else if (cfg.enabled()) {
            startForegroundService(new Intent(this, HolderService.class));
        }
    }

    /** Android's own dialog: the owner decides, and can undo it in Android's settings. */
    private void askAssistantRole() {
        android.app.role.RoleManager rm = getSystemService(android.app.role.RoleManager.class);
        if (rm == null || !rm.isRoleAvailable(android.app.role.RoleManager.ROLE_ASSISTANT)) return;
        if (rm.isRoleHeld(android.app.role.RoleManager.ROLE_ASSISTANT)) {
            android.widget.Toast.makeText(this, "Aither is already the assistant", android.widget.Toast.LENGTH_SHORT).show();
            return;
        }
        try {
            startActivityForResult(rm.createRequestRoleIntent(android.app.role.RoleManager.ROLE_ASSISTANT), 3);
        } catch (RuntimeException e) {
            // some phones only offer it in Settings > Apps > Default apps > Digital assistant app
            try { startActivity(new Intent(Settings.ACTION_VOICE_INPUT_SETTINGS)); } catch (RuntimeException ignored) { /* none */ }
        }
    }

    private void askBattery() {
        PowerManager pm = getSystemService(PowerManager.class);
        if (pm.isIgnoringBatteryOptimizations(getPackageName())) return;
        try { startActivity(Flavor.battery(this)); } catch (RuntimeException e) { /* settings app refused */ }
    }

    private View toggleLlm() {
        Switch s = Ui.style(new Switch(this));
        s.setText("Run Bonsai 1.7B here for AitherOS");
        s.setChecked(cfg.llmEnabled());
        s.setOnCheckedChangeListener((v, checked) -> {
            cfg.set("llm_enabled", checked);
            Intent svc = new Intent(this, LlmService.class);
            if (checked) startForegroundService(svc);
            else stopService(svc);
        });
        return s;
    }

    /** The picture model (Vision): on = may be offered and kept; off = deleted, not offered. */
    private View toggleVision() {
        Switch s = Ui.style(new Switch(this));
        s.setText("Look at pictures on this phone");
        s.setChecked(!cfg.visionDeclined());
        s.setOnCheckedChangeListener((v, checked) -> {
            cfg.set("vision_declined", !checked);
            if (!checked) new Thread(() -> VisionEngine.remove(this), "aither-vision-remove").start();
        });
        return s;
    }

    /** What turning Gemini Nano on means, in plain words, shown under its switch. */
    static final String NANO_DISCLOSURE =
            "Off unless you turn it on. Gemini Nano is Google's model built into Android; your questions "
            + "stay on this phone. Google's ML Kit, which Aither uses to reach it, sends Google usage "
            + "diagnostics (device, app, how long answers took). Bonsai stays the default.";

    /** "Use Gemini Nano on this phone": opt-in, never on a child's phone (NanoRoute's gate). */
    private View toggleNano() {
        Switch s = Ui.style(new Switch(this));
        s.setText("Use Gemini Nano on this phone");
        boolean built = GeminiNano.engine(this) != null;
        s.setChecked(built && cfg.nanoPreferred());
        s.setEnabled(built && cfg.localAiBlocked().isEmpty());
        if (!built) s.setText("Use Gemini Nano on this phone (not in this version)");
        s.setOnCheckedChangeListener((v, checked) -> cfg.set("nano_preferred", checked));
        return s;
    }

    /** Quotas offered when the owner turns storage sharing on (GiB). */
    static final int[] STORAGE_QUOTAS = {4, 8, 16, 32, 64};

    /**
     * "Share storage with my family's mesh": off by default. An adult picks how much
     * (a quota is required) and the household is told; a child's phone shows the switch
     * disabled, because only the guardian can turn it on (from Family in any browser).
     */
    private View storageToggle() {
        Switch s = Ui.style(new Switch(this));
        s.setText("Share storage with my family's mesh");
        s.setChecked(cfg.storageShare() && cfg.storageQuotaGb() > 0);
        if ("child".equals(cfg.profileKind())) {
            s.setEnabled(false);
            s.setText("Storage shared with the family when your guardian turns it on");
            return s;
        }
        s.setOnCheckedChangeListener((v, checked) -> {
            if (!checked) {
                sendStorage(s, false, 0);
                return;
            }
            String[] labels = new String[STORAGE_QUOTAS.length];
            for (int i = 0; i < labels.length; i++) labels[i] = "Up to " + STORAGE_QUOTAS[i] + " GB";
            new android.app.AlertDialog.Builder(this)
                    .setTitle("How much space may your family use?")
                    .setItems(labels, (d, which) -> sendStorage(s, true, STORAGE_QUOTAS[which]))
                    .setOnCancelListener(d -> {
                        s.setOnCheckedChangeListener(null);
                        s.setChecked(false);
                        recreate();
                    })
                    .show();
        });
        return s;
    }

    private void sendStorage(Switch s, boolean on, int quotaGb) {
        new Thread(() -> {
            String err = StorageShare.optIn(this, on, quotaGb);
            runOnUiThread(() -> {
                if (!err.isEmpty()) {
                    android.widget.Toast.makeText(this, err, android.widget.Toast.LENGTH_LONG).show();
                    s.setOnCheckedChangeListener(null);
                    s.setChecked(!on);
                    recreate();
                }
            });
        }, "aither-storage-share").start();
    }

    private String parallelLabel() {
        return "Parallel jobs: " + cfg.workerParallel();
    }

    /** A "Help my fleet" switch: store it, then let the service follow it. */
    private View workerToggle(String label, String key, boolean on) {
        Switch s = Ui.style(new Switch(this));
        s.setText(label);
        s.setChecked(on);
        s.setOnCheckedChangeListener((v, checked) -> {
            cfg.set(key, checked);
            WorkerService.sync(this);
        });
        return s;
    }

    private View toggle(String label, String key, boolean on) {
        Switch s = Ui.style(new Switch(this));
        s.setText(label);
        s.setChecked(on);
        s.setOnCheckedChangeListener((v, checked) -> {
            cfg.set(key, checked);
            Intent svc = new Intent(this, HolderService.class);
            if ("enabled".equals(key) && !checked) svc.setAction("stop");
            startForegroundService(svc);
        });
        return s;
    }

    private final Runnable tick = new Runnable() {
        @Override
        public void run() {
            StringBuilder sb = new StringBuilder();
            sb.append("Device: ").append(cfg.deviceId().isEmpty() ? "-" : cfg.deviceId()).append('\n');
            sb.append("Relay: ").append(cfg.relay().isEmpty() ? "-" : cfg.relay()).append('\n');
            sb.append("Lends up to ").append(cfg.mb()).append(" MB\n");
            // the public half of this phone's device key: the owner can compare it with the
            // workspace's record (or add it to a sovereign relay's --keys-file)
            sb.append("Key: ").append(cfg.pubkey().isEmpty() ? "-" : cfg.pubkey()).append("\n\n");
            sb.append(HolderService.reason).append('\n');
            try {
                JSONObject st = new JSONObject(HolderService.lastStatus);
                if (st.length() > 0) {
                    sb.append(st.optString("state")).append(" · ").append(st.optString("held"))
                            .append(" keys · ").append(st.optString("calls")).append(" calls · ")
                            .append(st.optString("engine"));
                }
            } catch (Exception e) { /* nothing yet */ }
            status.setText(sb.toString());
            if (ticks++ % 5 == 0) StorageShare.verdict(SettingsActivity.this); // disk + power, every 5 s
            storageStatus.setText("Family storage: " + StorageShare.state + " · " + StorageWorker.last);
            String blocked = cfg.localAiBlocked();
            localStatus.setText((blocked.isEmpty() ? LlmService.reason : "Off: " + blocked)
                    + "\n" + LlmService.engineSummary(SettingsActivity.this)
                    + "\nFamily sharing: " + FamilyShare.state
                    + "\nHousehold check-in: " + HeartbeatJob.last
                    + (cfg.profileKind().isEmpty() ? "" : " (" + cfg.profileKind() + ")")
                    + "\nApprovals: " + (cfg.approvalsOnDuty() ? DutyService.state : "each check-in · " + Notices.last));
            alertsStatus.setText(!cfg.approvalsOnDuty() ? "Off · each check-in · " + Notices.last
                    : !FamilyNotices.allowed(SettingsActivity.this) ? "Notifications are off for Aither: tap the switch"
                    : "On · " + DutyService.state);
            if (fileIndexStatus != null) {
                fileIndexStatus.setText("Files in Strata: " + FileIndexJob.status(SettingsActivity.this));
            }
            if (workerStatus != null) {
                workerStatus.setText("Fleet worker: " + (cfg.workerOn() ? WorkerService.state : "off"));
            }
            if (meshStatus != null) {
                String ms = new MeshClient(SettingsActivity.this).statusSummary();
                meshStatus.setText("AitherMesh: " + ms);
                if (mdmStrip != null) {
                    boolean fairyOn = getSharedPreferences("fairy", MODE_PRIVATE).getBoolean("on", false)
                            && Settings.canDrawOverlays(SettingsActivity.this);
                    String aiShort = cfg.llmEnabled() ? "On" : "Off";
                    String wrkShort = cfg.workerOn() ? "On (" + cfg.workerParallel() + ")" : "Off";
                    String osName = OsEvolution.metaFor(cfg.osStage()).displayName;
                    mdmStrip.setText("MDM · OS: " + osName + " · Mesh: " + ms + " · AI: " + aiShort
                            + " · Fairy: " + (fairyOn ? "Live" : "Off")
                            + " · Worker: " + wrkShort + " · v" + Config.VERSION);
                }
            }
            NodeLink n = new NodeLink(SettingsActivity.this);
            nodeStatus.setText("Version " + Config.VERSION
                    + "\nOS evolution: " + OsEvolution.metaFor(cfg.osStage()).displayName
                    + " (" + cfg.licenseProfile().summary() + ")"
                    + "\nWorkspace node: " + (n.linked() ? n.nodeId() : "-") + " · " + NodeLink.last
                    + "\nUpdates: " + Updater.last);
            h.postDelayed(this, 1000);
        }
    };

    private String osStageButtonLabel(OsEvolution.Profile lic) {
        OsEvolution.StageMeta meta = OsEvolution.metaFor(cfg.osStage());
        return "OS evolution: " + meta.displayName + " (" + lic.tierLabel() + ")";
    }

    /** The calendar switch moved: push this phone's calendar to Hearth now, or forget it. */
    private void syncHearth(boolean on) {
        new Thread(() -> {
            if (on) HearthLink.push(this);
            else HearthLink.forget(this);
            refreshConnected();
        }, "aither-hearth-sources").start();
    }

    /** "Calendar: phone ✓ · Email: you@example.com ✓", from Hearth itself. */
    private void refreshConnected() {
        new Thread(() -> {
            String line = HearthLink.connectedLine(this);
            h.post(() -> {
                if (connected != null) connected.setText(line == null ? "Connected: not reachable right now" : line);
            });
        }, "aither-hearth-connected").start();
    }
}
