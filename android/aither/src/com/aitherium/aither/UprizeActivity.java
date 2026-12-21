package com.aitherium.aither;

import android.app.Activity;
import android.content.Intent;
import android.graphics.Typeface;
import android.net.Uri;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.provider.Settings;
import android.text.TextUtils;
import android.view.Gravity;
import android.view.View;
import android.view.ViewGroup;
import android.view.inputmethod.EditorInfo;
import android.widget.EditText;
import android.widget.HorizontalScrollView;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;
import android.widget.Toast;

import java.io.ByteArrayOutputStream;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.net.URLEncoder;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.List;

/**
 * Shared native Android Radial & Voice OS mode inside Aither for Android — 100% native
 * Android Views + Canvas with zero embedded browser frame to uprize.aitherium.com and zero
 * browser chrome or pointercancel bugs.
 *
 * Architectural invariant: UprizeOS is NOT a separate app or fork — it is a complete brand
 * skin/preset ({@link UprizeLauncher#UPRIZEOS}, zero Aitherium branding) layered directly over
 * this shared native Radial/Voice core alongside {@link UprizeLauncher#AITHEROS} (dev ring) and
 * {@link UprizeLauncher#GARGBOT} (prod ring).
 */
public class UprizeActivity extends Activity {
    private Config cfg;
    private MeshClient mesh;
    private final Handler main = new Handler(Looper.getMainLooper());

    private TextView barTitle;
    private TextView skinPill;
    private UprizeRadialView radialView;
    private TextView healthPill;
    private TextView domainHeading;
    private TextView domainSubheading;
    private TextView healthHeadline;
    private TextView healthDetail;
    private LinearLayout liveDeck;
    private LinearLayout launcherDeck;

    private UprizeLauncher.SkinPreset activeSkin = UprizeLauncher.AITHEROS;
    private int activeDomain = 0;
    private volatile boolean signedIn = false;
    private volatile List<MeshClient.NodeInfo> meshNodes = new ArrayList<>();
    private volatile FairyOverlayState overlayState = FairyOverlayState.empty();
    private volatile MeshThreadClient.Snapshot threadSnap = null;
    private volatile UprizeLauncher.ShadowBrokerSummary sbSummary =
            new UprizeLauncher.ShadowBrokerSummary("standby", "GREEN", 0, 0, new ArrayList<>());
    private volatile UprizeLauncher.SalesCompelSummary crmSummary =
            new UprizeLauncher.SalesCompelSummary("ready", 0, "", 0, new ArrayList<>());

    @Override
    protected void onCreate(Bundle b) {
        super.onCreate(b);
        cfg = new Config(this);
        mesh = new MeshClient(this);
        if (cfg.childDevice() || !mesh.allowed()) {
            Toast.makeText(this, "Native Radial & Voice mode is available on adult devices.", Toast.LENGTH_LONG).show();
            finish();
            return;
        }
        OsEvolution.Profile lic = cfg.licenseProfile();
        String savedSkin = getSharedPreferences("uprize_skin", MODE_PRIVATE).getString("skin", cfg.osStage());
        activeSkin = UprizeLauncher.resolveSkin(UprizeLauncher.skinForId(savedSkin), lic);
        applyIntentParams(getIntent());

        LinearLayout screen = new LinearLayout(this);
        screen.setOrientation(LinearLayout.VERTICAL);
        screen.setBackgroundColor(Ui.BG);

        // ---- Top bar
        LinearLayout bar = Ui.bar(this);
        bar.addView(Ui.icon(this, R.drawable.ic_nav_back, "Back", v -> finish()));
        barTitle = Ui.barTitle(this);
        barTitle.setText(activeSkin.topBarTitle);
        bar.addView(barTitle);
        skinPill = Ui.text(this, activeSkin.shortName, 11, activeSkin.accentArgb);
        skinPill.setTypeface(Typeface.create("sans-serif-medium", Typeface.BOLD));
        skinPill.setPadding(Ui.dp(this, 9), Ui.dp(this, 5), Ui.dp(this, 9), Ui.dp(this, 5));
        skinPill.setBackground(Ui.round(this, Ui.RAISED, 999, Ui.LINE));
        skinPill.setOnClickListener(v -> cycleSkin());
        LinearLayout.LayoutParams spLp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        spLp.rightMargin = Ui.dp(this, 6);
        bar.addView(skinPill, spLp);
        healthPill = Ui.text(this, "Syncing…", 11, activeSkin.accentArgb);
        healthPill.setTypeface(Typeface.create("sans-serif-medium", Typeface.BOLD));
        healthPill.setPadding(Ui.dp(this, 10), Ui.dp(this, 5), Ui.dp(this, 10), Ui.dp(this, 5));
        healthPill.setBackground(Ui.round(this, Ui.RAISED, 999, Ui.LINE));
        healthPill.setOnClickListener(v -> runHealthRepair());
        bar.addView(healthPill);
        bar.addView(Ui.icon(this, R.drawable.ic_nav_refresh, "Refresh", v -> refreshAll()));
        screen.addView(bar);
        screen.addView(Ui.rule(this));

        ScrollView scroll = new ScrollView(this);
        LinearLayout body = new LinearLayout(this);
        body.setOrientation(LinearLayout.VERTICAL);
        int pad = Ui.dp(this, 16);
        body.setPadding(pad, Ui.dp(this, 8), pad, pad * 2);

        // ---- Touch-first concentric Radial Quick Menu
        radialView = new UprizeRadialView(this);
        radialView.setSkin(activeSkin);
        radialView.setSelectedDomain(activeDomain);
        radialView.setListener(new UprizeRadialView.Listener() {
            @Override
            public void onCenterVoiceTap() {
                launchOneTapVoice();
            }

            @Override
            public void onDomainSelected(int domainIndex) {
                selectDomain(domainIndex);
            }

            @Override
            public void onWedgeActivated(int wedgeIndex) {
                if (wedgeIndex < 0 || wedgeIndex >= UprizeLauncher.OUTER_WEDGES.length) return;
                UprizeLauncher.WedgeSpec w = UprizeLauncher.OUTER_WEDGES[wedgeIndex];
                selectDomain(UprizeLauncher.domainIndex(w.domain));
                triggerAction(w.id);
            }
        });
        body.addView(radialView, new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT));

        // ---- 1-Tap Quick Control Strip (Voice, Mesh, Alerts, Orb)
        HorizontalScrollView stripScroll = new HorizontalScrollView(this);
        stripScroll.setHorizontalScrollBarEnabled(false);
        LinearLayout strip = new LinearLayout(this);
        strip.setOrientation(LinearLayout.HORIZONTAL);
        strip.setPadding(0, Ui.dp(this, 4), 0, Ui.dp(this, 10));
        strip.addView(pill("1-Tap Voice", Ui.ACCENT, Ui.BG, v -> launchOneTapVoice()));
        strip.addView(pill("Mesh Nodes", Ui.RAISED, Ui.INK, v -> triggerAction("mesh")));
        strip.addView(pill("Sync Alerts", Ui.RAISED, Ui.INK, v -> runHealthRepair()));
        strip.addView(pill("ZeroAuthy QR", Ui.RAISED, Ui.INK, v -> triggerAction("zeroauthy")));
        if (!Flavor.STORE) {
            strip.addView(pill("Fairy Orb", Ui.RAISED, Ui.ACCENT, v -> triggerAction("orb")));
        }
        stripScroll.addView(strip);
        body.addView(stripScroll);

        // ---- Mesh & Notification Health Card
        LinearLayout healthCard = Ui.card(this);
        healthHeadline = Ui.text(this, "Checking mesh & alert channels…", 14, Ui.INK);
        healthHeadline.setTypeface(Typeface.create("sans-serif-medium", Typeface.BOLD));
        healthHeadline.setPadding(0, Ui.dp(this, 6), 0, Ui.dp(this, 2));
        healthCard.addView(healthHeadline);
        healthDetail = Ui.note(this, "Probing session, DutyService, Notices inbox, and Tailscale/cloud mesh…");
        healthCard.addView(healthDetail);
        healthCard.addView(Ui.action(this, "Reconnect mesh & sync alerts now", v -> runHealthRepair()));
        body.addView(healthCard);

        // ---- Active Domain Header
        domainHeading = Ui.section(this, UprizeLauncher.DOMAINS[activeDomain].label);
        body.addView(domainHeading);
        domainSubheading = Ui.note(this, UprizeLauncher.DOMAINS[activeDomain].tagline);
        body.addView(domainSubheading);

        // ---- Live Domain Telemetry / Interactive Card Deck
        liveDeck = new LinearLayout(this);
        liveDeck.setOrientation(LinearLayout.VERTICAL);
        body.addView(liveDeck);

        // ---- Native Activity & Deep-Action Launcher Cards
        body.addView(Ui.section(this, "Native Actions & Launchers"));
        launcherDeck = new LinearLayout(this);
        launcherDeck.setOrientation(LinearLayout.VERTICAL);
        body.addView(launcherDeck);

        scroll.addView(body);
        screen.addView(scroll, new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, 0, 1f));
        setContentView(screen);
        Edge.fit(screen);

        renderDomain();
        refreshAll();
    }

    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        setIntent(intent);
        applyIntentParams(intent);
        applySkinUi();
        if (radialView != null) radialView.setSelectedDomain(activeDomain);
        renderDomain();
        refreshAll();
    }

    @Override
    protected void onResume() {
        super.onResume();
        if (cfg != null && cfg.approvalsOnDuty()) DutyService.sync(this);
        refreshAll();
    }

    private void applyIntentParams(Intent intent) {
        OsEvolution.Profile lic = cfg.licenseProfile();
        Uri data = intent == null ? null : intent.getData();
        String explicitSkin = intent == null ? null : intent.getStringExtra("skin");
        if (explicitSkin != null && !explicitSkin.trim().isEmpty()) {
            activeSkin = UprizeLauncher.resolveSkin(UprizeLauncher.skinForId(explicitSkin), lic);
            persistSkin(activeSkin);
        } else if (data != null) {
            UprizeLauncher.SkinPreset wanted = UprizeLauncher.skinFromUri(data.toString(), activeSkin.id);
            activeSkin = UprizeLauncher.resolveSkin(wanted, lic);
            persistSkin(activeSkin);
        } else {
            activeSkin = UprizeLauncher.resolveSkin(activeSkin, lic);
        }
        if (data != null) {
            activeDomain = UprizeLauncher.domainIndex(UprizeLauncher.domainFromUri(data.toString()));
        }
    }

    private void persistSkin(UprizeLauncher.SkinPreset preset) {
        getSharedPreferences("uprize_skin", MODE_PRIVATE).edit().putString("skin", preset.id).apply();
        cfg.setOsStage(UprizeLauncher.stageForSkin(preset));
    }

    private void cycleSkin() {
        OsEvolution.Profile lic = cfg.licenseProfile();
        UprizeLauncher.SkinPreset next = UprizeLauncher.nextAllowedSkin(activeSkin, lic);
        if (next.id.equals(activeSkin.id)) {
            Toast.makeText(this,
                    activeSkin.shortName + " active (" + lic.tierLabel()
                            + " license — upgrade tier to unlock additional OS evolutions)",
                    Toast.LENGTH_LONG).show();
            return;
        }
        activeSkin = next;
        persistSkin(activeSkin);
        applySkinUi();
        renderDomain();
        Toast.makeText(this, "OS evolution: " + activeSkin.shortName + " (" + lic.tierLabel() + ")", Toast.LENGTH_SHORT).show();
    }

    private void applySkinUi() {
        if (barTitle != null) barTitle.setText(activeSkin.topBarTitle);
        if (skinPill != null) {
            skinPill.setText(activeSkin.shortName);
            skinPill.setTextColor(activeSkin.accentArgb);
        }
        if (radialView != null) radialView.setSkin(activeSkin);
    }

    private TextView pill(String label, int bg, int fg, View.OnClickListener onClick) {
        TextView tv = Ui.text(this, label, 12.5f, fg);
        tv.setTypeface(Typeface.create("sans-serif-medium", Typeface.BOLD));
        tv.setPadding(Ui.dp(this, 13), Ui.dp(this, 8), Ui.dp(this, 13), Ui.dp(this, 8));
        tv.setBackground(Ui.round(this, bg, 999, bg == Ui.ACCENT ? 0 : Ui.LINE));
        tv.setOnClickListener(onClick);
        LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        lp.rightMargin = Ui.dp(this, 8);
        tv.setLayoutParams(lp);
        return tv;
    }

    private void selectDomain(int index) {
        activeDomain = Math.max(0, Math.min(UprizeLauncher.DOMAINS.length - 1, index));
        if (radialView != null) radialView.setSelectedDomain(activeDomain);
        renderDomain();
    }

    private void launchOneTapVoice() {
        AssistActivity.requestVoiceStart();
        startActivity(new Intent(this, AssistActivity.class));
    }

    private void triggerAction(String actionId) {
        switch (actionId) {
            case "mesh":
                startActivity(new Intent(this, MeshActivity.class));
                return;
            case "settings":
                startActivity(new Intent(this, SettingsActivity.class));
                return;
            case "desk":
                startActivity(new Intent(this, DeskPairActivity.class));
                return;
            case "ble-join":
                startActivity(new Intent(this, BleJoinActivity.class));
                return;
            case "vision":
                startActivity(new Intent(this, DescribeActivity.class));
                return;
            case "nearby":
                startActivity(new Intent(this, NearbyDevicesActivity.class));
                return;
            case "ask":
                startActivity(new Intent(this, AssistActivity.class));
                return;
            case "zeroauthy":
                startActivity(new Intent(this, LinkActivity.class));
                return;
            case "zeroauthy-session":
                runHealthRepair();
                return;
            case "health-sync":
                runHealthRepair();
                return;
            case "orb":
                launchFairyOrb();
                return;
            case "decisions":
                selectDomain(UprizeLauncher.domainIndex(UprizeLauncher.DOMAIN_AGENTS));
                refreshAll();
                return;
            case "beadspace":
                selectDomain(UprizeLauncher.domainIndex(UprizeLauncher.DOMAIN_AGENTS));
                refreshAll();
                return;
            case "shadowbroker":
            case "posture-guard":
                selectDomain(UprizeLauncher.domainIndex(UprizeLauncher.DOMAIN_SHADOWBROKER));
                refreshAll();
                return;
            case "salescompel":
                selectDomain(UprizeLauncher.domainIndex(UprizeLauncher.DOMAIN_ENTERPRISE));
                refreshAll();
                return;
            default:
                Toast.makeText(this, "Action: " + actionId, Toast.LENGTH_SHORT).show();
        }
    }

    private void launchFairyOrb() {
        if (Flavor.STORE) return;
        if (!Settings.canDrawOverlays(this)) {
            Toast.makeText(this, "Grant overlay permission to float the Aither orb.", Toast.LENGTH_LONG).show();
            try {
                startActivity(new Intent(Settings.ACTION_MANAGE_OVERLAY_PERMISSION,
                        Uri.parse("package:" + getPackageName())));
            } catch (RuntimeException ignored) {}
            return;
        }
        getSharedPreferences("fairy", MODE_PRIVATE).edit().putBoolean("on", true).apply();
        try {
            startForegroundService(new Intent(this, FairyOverlayService.class)
                    .setAction(FairyOverlayService.ACTION_SHOW));
            Toast.makeText(this, "Floating Aither orb active.", Toast.LENGTH_SHORT).show();
        } catch (RuntimeException e) {
            Toast.makeText(this, "Could not start orb: " + e.getMessage(), Toast.LENGTH_SHORT).show();
        }
    }

    private void runHealthRepair() {
        if (healthPill != null) healthPill.setText("Syncing…");
        Toast.makeText(this, "Syncing AitherMesh, session & notification inbox…", Toast.LENGTH_SHORT).show();
        new Thread(() -> {
            Session.check();
            if (Session.licenseProfile != null) cfg.saveLicenseProfile(Session.licenseProfile);
            if (cfg.approvalsOnDuty()) {
                DutyService.sync(this);
                DutyService.wakeNow();
            }
            HeartbeatJob.checkIn(this);
            refreshAllBlocking();
            main.post(() -> {
                if (isDestroyed()) return;
                activeSkin = UprizeLauncher.resolveSkin(activeSkin, cfg.licenseProfile());
                applySkinUi();
                renderHealth();
                renderDomain();
                Toast.makeText(this, "Mesh & alert sync complete.", Toast.LENGTH_SHORT).show();
            });
        }, "uprize-health-repair").start();
    }

    private void refreshAll() {
        new Thread(() -> {
            refreshAllBlocking();
            main.post(() -> {
                if (isDestroyed()) return;
                activeSkin = UprizeLauncher.resolveSkin(activeSkin, cfg.licenseProfile());
                applySkinUi();
                renderHealth();
                renderDomain();
            });
        }, "uprize-refresh").start();
    }

    private void refreshAllBlocking() {
        String cookies = Session.cookiesForOrigin();
        signedIn = Session.hasSession(cookies);
        if (signedIn && Session.last != Session.State.IN) {
            Session.State st = Session.check();
            if (st == Session.State.OUT) signedIn = false;
        }
        if (signedIn && Session.licenseProfile != null) {
            cfg.saveLicenseProfile(Session.licenseProfile);
        }

        // 1. Live AitherMesh nodes
        try {
            String[] err = {""};
            List<MeshClient.NodeInfo> nodes = mesh.fetchNodes(err);
            if (nodes != null) meshNodes = nodes;
        } catch (Exception ignored) {}

        // 2. Live BeadSpace / continuous primary mesh thread
        try {
            MeshThreadClient.Snapshot snap = mesh.fetchPrimaryThread(4);
            if (snap != null) threadSnap = snap;
        } catch (Exception ignored) {}

        if (!signedIn) {
            overlayState = FairyOverlayState.empty();
            return;
        }

        // 3. Live open decisions & active agent sessions
        try {
            String decJson = getJson(AppTabs.ORIGIN + "/api/decisions?status=open", cookies);
            FairyOverlayState next = decJson != null
                    ? FairyOverlayState.parse(decJson, AitherSay.speaking)
                    : overlayState;
            String sessJson = getJson(AppTabs.ORIGIN + "/api/decisions/sessions", cookies);
            if (sessJson != null) next = next.withSessions(FairyOverlayState.parseSessions(sessJson));
            overlayState = next;
        } catch (Exception ignored) {}

        // 4. ShadowBroker summary (optional backend endpoint; falls back gracefully)
        try {
            String sbJson = getJson(AppTabs.ORIGIN + "/api/shadowbroker/summary", cookies);
            if (sbJson != null) sbSummary = UprizeLauncher.parseShadowBroker(sbJson);
        } catch (Exception ignored) {}

        // 5. SalesCompel CRM summary (optional backend endpoint; falls back gracefully)
        try {
            String crmJson = getJson(AppTabs.ORIGIN + "/api/salescompel/summary", cookies);
            if (crmJson != null) crmSummary = UprizeLauncher.parseSalesCompel(crmJson);
        } catch (Exception ignored) {}
    }

    private void renderHealth() {
        int onlineNodes = 0;
        for (MeshClient.NodeInfo n : meshNodes) {
            if (n.online) onlineNodes++;
        }
        UprizeLauncher.HealthSnapshot hs = UprizeLauncher.evaluateHealth(
                signedIn,
                FamilyNotices.allowed(this),
                cfg.approvalsOnDuty(),
                DutyService.isAlive(),
                onlineNodes,
                mesh.paired(),
                Notices.last,
                HolderService.reason);
        if (healthPill != null) {
            healthPill.setText(hs.healthy ? "● LIVE" : "● CHECK");
            healthPill.setTextColor(hs.healthy ? 0xFF34D399 : 0xFFF59E0B);
        }
        if (healthHeadline != null) {
            healthHeadline.setText(hs.headline);
            healthHeadline.setTextColor(hs.healthy ? 0xFF34D399 : 0xFFF59E0B);
        }
        if (healthDetail != null) {
            healthDetail.setText(hs.detail);
        }
        if (radialView != null) {
            radialView.setOpenDecisionCount(overlayState.cards);
        }
    }

    private void renderDomain() {
        if (domainHeading == null || liveDeck == null || launcherDeck == null) return;
        UprizeLauncher.DomainSpec dom = UprizeLauncher.DOMAINS[activeDomain];
        domainHeading.setText(dom.label.toUpperCase(java.util.Locale.ROOT));
        domainHeading.setTextColor(dom.accentArgb);
        domainSubheading.setText(dom.tagline);

        liveDeck.removeAllViews();
        if (UprizeLauncher.DOMAIN_BASICS.equals(dom.id)) {
            liveDeck.addView(buildMeshOverviewCard());
        } else if (UprizeLauncher.DOMAIN_AGENTS.equals(dom.id)) {
            liveDeck.addView(buildDecisionsAndSessionsCard());
            liveDeck.addView(buildBeadSpaceThreadCard());
        } else if (UprizeLauncher.DOMAIN_SHADOWBROKER.equals(dom.id)) {
            liveDeck.addView(buildShadowBrokerCard());
        } else if (UprizeLauncher.DOMAIN_ENTERPRISE.equals(dom.id)) {
            liveDeck.addView(buildEnterpriseCard());
        }

        launcherDeck.removeAllViews();
        for (UprizeLauncher.CardSpec spec : UprizeLauncher.cardsForDomain(dom.id, activeSkin)) {
            launcherDeck.addView(buildLauncherCard(spec, dom.accentArgb));
        }
    }

    private View buildMeshOverviewCard() {
        LinearLayout card = spacedCard();
        card.addView(cardTitle(activeSkin.meshLabel + " Fleet Telemetry", activeSkin.accentArgb));
        card.addView(Ui.note(this, mesh.statusSummary()));
        if (meshNodes.isEmpty()) {
            card.addView(Ui.text(this, "No mesh peers reported yet. Tap Mesh Nodes to pair or probe.", 13, Ui.DIM));
        } else {
            for (MeshClient.NodeInfo n : meshNodes) {
                TextView row = Ui.text(this, (n.online ? "● " : "○ ") + n.summary(), 13, n.online ? Ui.INK : Ui.FAINT);
                row.setPadding(0, Ui.dp(this, 4), 0, Ui.dp(this, 4));
                card.addView(row);
            }
        }
        card.addView(Ui.action(this, "Open " + activeSkin.meshLabel + " & Voice Target", v -> triggerAction("mesh")));
        return card;
    }

    private View buildDecisionsAndSessionsCard() {
        LinearLayout card = spacedCard();
        FairyOverlayState s = overlayState;
        card.addView(cardTitle("Live Decisions (" + s.cards + ") · Sessions (" + s.sessions.size() + ")", 0xFF38BDF8));
        if (!signedIn) {
            card.addView(Ui.note(this, "Sign in inside Aither to sync decision cards and live agent runs."));
            card.addView(Ui.action(this, "Open Aither Sign-In", v ->
                    startActivity(new Intent(this, MainActivity.class))));
            return card;
        }
        if (s.items.isEmpty()) {
            card.addView(Ui.note(this, "No open decisions waiting on you right now."));
        } else {
            int shown = 0;
            for (FairyOverlayState.DecisionItem item : s.items) {
                if (shown++ >= 4) break;
                TextView t = Ui.text(this, (item.isUrgent() ? "[URGENT] " : "") + item.title, 13.5f, Ui.INK);
                t.setTypeface(Typeface.create("sans-serif-medium", Typeface.BOLD));
                t.setPadding(0, Ui.dp(this, 6), 0, Ui.dp(this, 2));
                card.addView(t);
                if (!item.summary.isEmpty()) {
                    TextView sum = Ui.text(this, item.summary, 12.5f, Ui.DIM);
                    sum.setMaxLines(2);
                    sum.setEllipsize(TextUtils.TruncateAt.END);
                    card.addView(sum);
                }
                if (!item.options.isEmpty() && !item.id.isEmpty()) {
                    LinearLayout row = new LinearLayout(this);
                    row.setOrientation(LinearLayout.HORIZONTAL);
                    row.setPadding(0, Ui.dp(this, 6), 0, Ui.dp(this, 4));
                    for (int i = 0; i < Math.min(3, item.options.size()); i++) {
                        FairyOverlayState.OptionItem opt = item.options.get(i);
                        row.addView(pill(opt.label, i == 0 ? Ui.ACCENT : Ui.RAISED,
                                i == 0 ? Ui.BG : Ui.INK,
                                v -> answerDecision(item.id, opt.key, opt.label)));
                    }
                    card.addView(row);
                }
            }
        }
        if (!s.sessions.isEmpty()) {
            card.addView(Ui.rule(this));
            int shown = 0;
            for (FairyOverlayState.SessionItem sess : s.sessions) {
                if (shown++ >= 3) break;
                String tag = sess.isWaiting() ? "● WAITING" : (sess.isWorking() ? "● WORKING" : "○ IDLE");
                TextView row = Ui.text(this, tag + " · " + sess.title, 12.5f,
                        sess.isWaiting() ? 0xFFF59E0B : Ui.DIM);
                row.setPadding(0, Ui.dp(this, 4), 0, Ui.dp(this, 4));
                card.addView(row);
            }
        }
        return card;
    }

    private View buildBeadSpaceThreadCard() {
        LinearLayout card = spacedCard();
        card.addView(cardTitle("BeadSpace · Continuous Mesh Thread", activeSkin.accentArgb));
        if (threadSnap == null || threadSnap.turns.isEmpty()) {
            card.addView(Ui.note(this, "Send a turn below to speak directly to your mesh ("
                    + MeshRemote.nodeLabel(mesh.target()) + ")."));
        } else {
            int start = Math.max(0, threadSnap.turns.size() - 3);
            for (int i = start; i < threadSnap.turns.size(); i++) {
                MeshThreadClient.Turn turn = threadSnap.turns.get(i);
                String who = "assistant".equalsIgnoreCase(turn.role) ? activeSkin.assistantTitle : "You";
                TextView tv = Ui.text(this, who + ": " + turn.content, 13f,
                        "assistant".equalsIgnoreCase(turn.role) ? Ui.INK : Ui.DIM);
                tv.setMaxLines(3);
                tv.setEllipsize(TextUtils.TruncateAt.END);
                tv.setPadding(0, Ui.dp(this, 4), 0, Ui.dp(this, 4));
                card.addView(tv);
            }
        }

        LinearLayout composer = new LinearLayout(this);
        composer.setOrientation(LinearLayout.HORIZONTAL);
        composer.setGravity(Gravity.CENTER_VERTICAL);
        composer.setPadding(0, Ui.dp(this, 8), 0, Ui.dp(this, 6));
        EditText input = new EditText(this);
        input.setHint(activeSkin.composerHint);
        input.setTextColor(Ui.INK);
        input.setHintTextColor(Ui.FAINT);
        input.setTextSize(13.5f);
        input.setSingleLine(true);
        input.setImeOptions(EditorInfo.IME_ACTION_SEND);
        input.setBackground(Ui.round(this, Ui.RAISED, Ui.RADIUS_SM, Ui.LINE));
        int p = Ui.dp(this, 10);
        input.setPadding(p, p, p, p);
        TextView sendBtn = pill("Send", Ui.ACCENT, Ui.BG, v -> sendMeshPrompt(input));
        input.setOnEditorActionListener((v, id, ev) -> {
            sendMeshPrompt(input);
            return true;
        });
        LinearLayout.LayoutParams iLp = new LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f);
        iLp.rightMargin = Ui.dp(this, 8);
        composer.addView(input, iLp);
        composer.addView(sendBtn);
        card.addView(composer);
        return card;
    }

    private View buildShadowBrokerCard() {
        LinearLayout card = spacedCard();
        UprizeLauncher.ShadowBrokerSummary sb = sbSummary;
        card.addView(cardTitle("ShadowBroker · Threat Level " + sb.threatLevel, 0xFFF59E0B));
        card.addView(Ui.note(this, "Status: " + sb.status + " · Active alerts: " + sb.activeAlerts
                + " · Advisories: " + sb.advisories));
        if (sb.headlines.isEmpty()) {
            card.addView(Ui.text(this, "No active ShadowBroker threat advisories in feed.", 13, Ui.DIM));
        } else {
            for (String h : sb.headlines) {
                TextView row = Ui.text(this, "• " + h, 13, Ui.INK);
                row.setPadding(0, Ui.dp(this, 3), 0, Ui.dp(this, 3));
                card.addView(row);
            }
        }
        HorizontalScrollView postureScroll = new HorizontalScrollView(this);
        postureScroll.setHorizontalScrollBarEnabled(false);
        LinearLayout postureRow = new LinearLayout(this);
        postureRow.setOrientation(LinearLayout.HORIZONTAL);
        postureRow.setPadding(0, Ui.dp(this, 10), 0, Ui.dp(this, 6));
        postureRow.addView(pill("Auto", Ui.RAISED, Ui.ACCENT, v -> applyMeshPosture("auto")));
        postureRow.addView(pill("4B Omni", Ui.RAISED, Ui.INK, v -> applyMeshPosture("skydive-4b-omni")));
        postureRow.addView(pill("14B MoLoRA", Ui.RAISED, Ui.INK, v -> applyMeshPosture("aithercore-14b-molora")));
        postureRow.addView(pill("Mesh Only", Ui.RAISED, Ui.DIM, v -> applyMeshPosture("mesh-only")));
        postureScroll.addView(postureRow);
        card.addView(postureScroll);
        return card;
    }

    private View buildEnterpriseCard() {
        LinearLayout card = spacedCard();
        card.addView(cardTitle(activeSkin.identityLabel + " & SalesCompel CRM", 0xFF34D399));
        card.addView(Ui.note(this, "Identity: " + (signedIn ? (activeSkin.identityLabel + " active") : "Sign in to activate OIDC/passkeys")
                + " · License: " + cfg.licenseProfile().summary()
                + " · NodeLink: " + NodeLink.last));
        UprizeLauncher.SalesCompelSummary crm = crmSummary;
        String crmLine = "SalesCompel: " + crm.status + " · Open deals: " + crm.openDeals
                + (crm.pipelineValue.isEmpty() ? "" : " · Pipeline " + crm.pipelineValue)
                + (crm.tasksDue > 0 ? " · " + crm.tasksDue + " due" : "");
        card.addView(Ui.text(this, crmLine, 13, Ui.INK));
        for (String h : crm.highlights) {
            TextView row = Ui.text(this, "• " + h, 12.5f, Ui.DIM);
            row.setPadding(0, Ui.dp(this, 3), 0, Ui.dp(this, 3));
            card.addView(row);
        }
        LinearLayout actions = new LinearLayout(this);
        actions.setOrientation(LinearLayout.HORIZONTAL);
        actions.setPadding(0, Ui.dp(this, 10), 0, Ui.dp(this, 6));
        actions.addView(pill("Approve Device", 0xFF34D399, Ui.BG, v -> triggerAction("zeroauthy")));
        actions.addView(pill("CRM Voice Brief", Ui.RAISED, Ui.ACCENT, v -> {
            AssistActivity.hand("Give me a concise SalesCompel CRM pipeline and priority follow-up brief.");
            startActivity(new Intent(this, AssistActivity.class));
        }));
        card.addView(actions);
        return card;
    }

    private View buildLauncherCard(UprizeLauncher.CardSpec spec, int accent) {
        LinearLayout card = spacedCard();
        LinearLayout top = new LinearLayout(this);
        top.setOrientation(LinearLayout.HORIZONTAL);
        top.setGravity(Gravity.CENTER_VERTICAL);
        TextView title = Ui.text(this, spec.title, 15, Ui.INK);
        title.setTypeface(Typeface.create("sans-serif-medium", Typeface.BOLD));
        top.addView(title, new LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f));
        TextView badge = Ui.text(this, spec.badge, 10, accent);
        badge.setTypeface(Typeface.create("sans-serif-medium", Typeface.BOLD));
        badge.setPadding(Ui.dp(this, 8), Ui.dp(this, 3), Ui.dp(this, 8), Ui.dp(this, 3));
        badge.setBackground(Ui.round(this, Ui.RAISED, 999, Ui.LINE));
        top.addView(badge);
        top.setPadding(0, Ui.dp(this, 6), 0, Ui.dp(this, 2));
        card.addView(top);
        card.addView(Ui.note(this, spec.subtitle));
        card.setClickable(true);
        card.setOnClickListener(v -> triggerAction(spec.id));
        return card;
    }

    private LinearLayout spacedCard() {
        LinearLayout card = Ui.card(this);
        LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        lp.bottomMargin = Ui.dp(this, 10);
        card.setLayoutParams(lp);
        return card;
    }

    private TextView cardTitle(String text, int color) {
        TextView tv = Ui.text(this, text, 14, color);
        tv.setTypeface(Typeface.create("sans-serif-medium", Typeface.BOLD));
        tv.setPadding(0, Ui.dp(this, 6), 0, Ui.dp(this, 4));
        return tv;
    }

    private void sendMeshPrompt(EditText input) {
        String prompt = input.getText().toString().trim();
        if (prompt.isEmpty()) return;
        input.setText("");
        Toast.makeText(this, "Sending over " + activeSkin.meshLabel + "…", Toast.LENGTH_SHORT).show();
        new Thread(() -> {
            MeshClient.ChatReply reply = mesh.chat(prompt, mesh.target(), false);
            if (reply.ok && threadSnap != null && !threadSnap.sessionId.isEmpty()) {
                mesh.appendTurn(threadSnap.sessionId, prompt, reply.reply, "text", "uprize-native");
            }
            refreshAllBlocking();
            main.post(() -> {
                if (isDestroyed()) return;
                renderDomain();
                Toast.makeText(this, reply.ok ? ("Reply from " + reply.node) : ("Mesh error: " + reply.error),
                        Toast.LENGTH_LONG).show();
            });
        }, "uprize-mesh-send").start();
    }

    private void applyMeshPosture(String posture) {
        String node = MeshRemote.resolvePostureTarget(mesh.target(), mesh.cachedPeerSummaries());
        Toast.makeText(this, "Applying " + posture + " on " + MeshRemote.nodeLabel(node) + "…", Toast.LENGTH_SHORT).show();
        new Thread(() -> {
            MeshClient.PostureResult res = mesh.setPosture(posture, node);
            refreshAllBlocking();
            main.post(() -> {
                if (isDestroyed()) return;
                renderHealth();
                renderDomain();
                Toast.makeText(this, (res.ok ? "Applied: " : "Failed: ") + res.detail, Toast.LENGTH_LONG).show();
            });
        }, "uprize-posture").start();
    }

    private void answerDecision(String cardId, String choiceKey, String label) {
        Toast.makeText(this, "Sending \"" + label + "\"…", Toast.LENGTH_SHORT).show();
        new Thread(() -> {
            HttpURLConnection c = null;
            try {
                String cookies = Session.cookiesForOrigin();
                if (!Session.hasSession(cookies)) return;
                String path = "/api/decisions/" + URLEncoder.encode(cardId, "UTF-8") + "/answer";
                String body = "{\"choice\":" + FairyOverlayState.jsonQuote(choiceKey)
                        + ",\"note\":\"\",\"via\":\"uprize-native\"}";
                c = (HttpURLConnection) new URL(AppTabs.ORIGIN + path).openConnection();
                c.setRequestMethod("POST");
                c.setConnectTimeout(8000);
                c.setReadTimeout(20000);
                c.setDoOutput(true);
                c.setRequestProperty("Accept", "application/json");
                c.setRequestProperty("Content-Type", "application/json");
                c.setRequestProperty("Origin", AppTabs.ORIGIN);
                c.setRequestProperty("Cookie", cookies);
                try (OutputStream o = c.getOutputStream()) {
                    o.write(body.getBytes(StandardCharsets.UTF_8));
                }
                int code = c.getResponseCode();
                refreshAllBlocking();
                main.post(() -> {
                    if (isDestroyed()) return;
                    renderHealth();
                    renderDomain();
                    Toast.makeText(this, code >= 200 && code < 300
                            ? "Answered: " + label : "Failed (HTTP " + code + ")", Toast.LENGTH_SHORT).show();
                });
            } catch (Exception e) {
                main.post(() -> Toast.makeText(this, "Offline: could not send decision.", Toast.LENGTH_SHORT).show());
            } finally {
                if (c != null) c.disconnect();
            }
        }, "uprize-answer").start();
    }

    private static String getJson(String url, String cookies) throws Exception {
        HttpURLConnection c = (HttpURLConnection) new URL(url).openConnection();
        c.setConnectTimeout(6000);
        c.setReadTimeout(12000);
        c.setRequestProperty("Accept", "application/json");
        if (cookies != null && !cookies.isEmpty()) c.setRequestProperty("Cookie", cookies);
        try {
            if (c.getResponseCode() != 200) return null;
            ByteArrayOutputStream buf = new ByteArrayOutputStream();
            try (InputStream in = c.getInputStream()) {
                byte[] b = new byte[8192];
                int n;
                while ((n = in.read(b)) > 0) buf.write(b, 0, n);
            }
            return buf.toString(StandardCharsets.UTF_8.name());
        } finally {
            c.disconnect();
        }
    }
}
