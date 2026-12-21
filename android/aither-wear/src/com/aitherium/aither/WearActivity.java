package com.aitherium.aither;

import android.Manifest;
import android.app.Activity;
import android.app.KeyguardManager;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.PackageManager;
import android.graphics.Typeface;
import android.graphics.drawable.GradientDrawable;
import android.media.AudioFormat;
import android.media.AudioRecord;
import android.media.MediaRecorder;
import android.os.Build;
import android.os.Bundle;
import android.os.SystemClock;
import android.os.VibrationEffect;
import android.os.Vibrator;
import android.speech.RecognitionListener;
import android.speech.RecognizerIntent;
import android.speech.SpeechRecognizer;
import android.text.InputType;
import android.text.SpannableStringBuilder;
import android.text.Spanned;
import android.text.style.BackgroundColorSpan;
import android.text.style.ForegroundColorSpan;
import android.util.Log;
import android.view.Gravity;
import android.view.View;
import android.view.inputmethod.EditorInfo;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;

import java.util.List;
import java.util.Locale;
import java.util.Map;

/**
 * Aither on the watch: one round-friendly screen in the watch face's look (WearTheme). Signed
 * out it shows a short code to enter on the phone (WearApi, the web's device grant). Signed in
 * it is a talk button for the chosen agent, the household approvals this account can still
 * answer (Approve / Deny, only from a locking watch that is unlocked: WearRules.guard), and a
 * few one-tap asks.
 *
 * Talking: the on-device recognizer only (Talk's rule); a watch without one gets a text box.
 * The answer STREAMS: each token is shown as it arrives and each finished sentence is spoken
 * at once (WearFeed -> WearVoice), the words lighting up as the voice reaches them, so the
 * text and the voice stay together instead of the voice starting after the whole answer.
 * Every turn logs its timings under the "AitherWearLat" tag.
 *
 * The "Talk to Aither" launcher entry (an alias of this activity) opens straight into
 * listening; it is what the owner can put on the watch's button.
 * Plain views, no AndroidX, no Play Services.
 */
public class WearActivity extends Activity {
    private static final int ASK_MIC = 1;
    private static final int ASK_OMNI_MIC = 2;
    private static final String LAT = "AitherWearLat";
    static final String TALK_ALIAS = "com.aitherium.aither.TalkToAither";

    private WearApi api;
    private WearMesh mesh;
    private WearTheme th;
    private SharedPreferences prefs;
    private LinearLayout col;
    private ScrollView scroll;
    private volatile boolean omniActive;
    private volatile OmniDuplex.Session omniSession;
    private volatile AudioRecord omniRec;
    private String lastNitrousSid = "";
    private String lastNitrousResumeTok = "";
    /** Canonical continuous mesh thread state (synced live while screen is active). */
    private volatile String primaryThreadId = "";
    private volatile long primaryThreadSeq = 0L;
    private volatile String activeSpeakerMode = "";
    private volatile String activeSpeakerDeviceId = "";
    private volatile String inFlightPrompt = "";
    private volatile boolean askInFlight;
    private volatile String lastMeshBadge = "";
    private volatile String lastAlertText = "";
    private volatile boolean lastAlertUrgent;
    private TextView liveMeshPill;
    private TextView liveAlertBanner;
    private volatile java.util.concurrent.atomic.AtomicBoolean activeMeshSyncFlag;
    private final java.util.concurrent.atomic.AtomicInteger meshSyncGen = new java.util.concurrent.atomic.AtomicInteger(0);
    private volatile Thread meshSyncThread;
    /** Bumped on every screen change, so a late answer for an old screen is dropped. */
    private volatile int screen;
    private boolean home = true;
    private boolean talkOnStart;
    private SpeechRecognizer recognizer;
    /** Reads answers aloud in Aither's own voice (WearVoice), never another voice. */
    private WearVoice voice;
    /** When the last words were heard (elapsed ms), for the turn's timings. */
    private long heardAt;
    /** When home was last drawn: a wrist raise within a minute keeps its scroll position. */
    private long homeAt;
    /**
     * The conversation going on ("" = none). Every turn carries it as the chat's session id,
     * so a follow-up has the context; after each answer the mic opens again by itself until
     * a goodbye, ~8 s of quiet, Done/back, leaving the app or the screen going off.
     */
    private String convo = "";
    private int turn;
    /** The recording in progress (to cancel it when the conversation ends). */
    private volatile WearMic mic;
    private boolean resumed;
    /** When the last answer's voice finished (elapsed ms; 0 = none), for the mic-open gap. */
    private long lastAudioAt;
    /** The last answer, kept small above the next "Listening…". */
    private String lastAnswer = "";
    /** The open mic was re-opened by the conversation itself (not a tap): turns must be TO Aither. */
    private boolean autoOpen;
    /** Re-opens since the last tap (WearRules.MAX_AUTO_RELISTENS). */
    private int autoTurns;
    /** May the mic re-open by itself here? null until the profile is read; a child only with the
     *  guardian's "handsfree" grant. Unknown counts as no (push-to-talk). */
    private volatile Boolean loopAllowed;
    /** Ends the conversation the moment a call (ringing, cellular, VoIP) starts. */
    private Object modeListener;
    private final android.content.BroadcastReceiver screenOff = new android.content.BroadcastReceiver() {
        @Override public void onReceive(android.content.Context c, Intent i) {
            maybeDetachInFlight();
            endConversation("screen off");
        }
    };

    @Override
    protected void onCreate(Bundle state) {
        super.onCreate(state);
        api = new WearApi(this);
        mesh = new WearMesh(this);
        voice = new WearVoice(this, api);
        android.content.IntentFilter off = new android.content.IntentFilter(Intent.ACTION_SCREEN_OFF);
        if (Build.VERSION.SDK_INT >= 33) registerReceiver(screenOff, off, RECEIVER_NOT_EXPORTED);
        else registerReceiver(screenOff, off);
        prefs = getSharedPreferences("wear", MODE_PRIVATE);
        th = WearTheme.load(this);
        scroll = new ScrollView(this);
        scroll.setFillViewport(true);
        scroll.setVerticalScrollBarEnabled(true);
        // the crown scrolls a focused ScrollView (rotary input)
        scroll.setFocusable(true);
        scroll.setFocusableInTouchMode(true);
        col = new LinearLayout(this);
        col.setOrientation(LinearLayout.VERTICAL);
        col.setGravity(Gravity.CENTER_HORIZONTAL);
        // a round face: keep text inside the inscribed square (inset = (1 - 1/sqrt 2) / 2)
        int w = getResources().getDisplayMetrics().widthPixels;
        boolean round = getResources().getConfiguration().isScreenRound();
        int side = round ? Math.round(w * 0.146f) : Ui.dp(this, 8);
        col.setPadding(side, round ? Math.round(side * 0.7f) : Ui.dp(this, 8), side, round ? side * 2 : Ui.dp(this, 16));
        scroll.addView(col);
        setContentView(scroll);
        paint();
        talkOnStart = wantsTalk(getIntent());
    }

    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        setIntent(intent);
        if (wantsTalk(intent)) talkOnStart = true;
    }

    private static boolean wantsTalk(Intent i) {
        return i != null && i.getComponent() != null && TALK_ALIAS.equals(i.getComponent().getClassName());
    }

    @Override
    protected void onResume() {
        super.onResume();
        new WearNodeLink(this).beatIfDue();
        WearBeatJob.schedule(this); // the same check-in with the app closed (no-op when pending)
        new WearUpdater(this).maybeCheck(); // OTA from the GitHub release, every 6 h (WearUpdater)
        WearUpdater.showPending(this); // a watch-face update waiting for its one tap
        resumed = true;
        work(api::renewIfDue); // keeps the 30-day sliding session alive (WearApi)
        if (loopAllowed == null && !api.token().isEmpty()) work(this::readLoopPolicy);
        watchCalls(true);
        scroll.requestFocus();
        if (talkOnStart && !api.token().isEmpty()) {
            talkOnStart = false;
            talk();
        } else if (home && (col.getChildCount() == 0 || SystemClock.elapsedRealtime() - homeAt > 60_000)) {
            render();
        }
        if (!api.token().isEmpty() && mesh.paired() && !isMeshSyncActive()) {
            startMeshThreadSync();
        }
    }

    @Override
    protected void onPause() {
        super.onPause();
        resumed = false;
        watchCalls(false);
        stopMeshThreadSync();
        maybeDetachInFlight();
        if (mesh != null && mesh.paired() && !primaryThreadId.isEmpty()) {
            final String sid = primaryThreadId;
            work(() -> mesh.postPresence(sid, false, false));
        }
        // wrist down, a swipe away, another app: never keep listening (or talking) unseen
        endConversation("left the screen");
    }

    /** Idempotent call-detach when lowering wrist or turning off screen with a request in flight. */
    private synchronized void maybeDetachInFlight() {
        String pending = inFlightPrompt;
        if (!MeshThreadClient.shouldDetachOnPause(askInFlight || omniActive, pending)) return;
        inFlightPrompt = "";
        askInFlight = false;
        if (mesh == null || !mesh.paired()) return;
        final String sid = !primaryThreadId.isEmpty() ? primaryThreadId : convo;
        String rawTarget = mesh.target();
        final String targetNode = ("phone".equals(rawTarget) || "cloud".equals(rawTarget)) ? "auto" : rawTarget;
        work(() -> mesh.detachErrand(sid, pending, targetNode, "voice"));
    }

    @Override
    protected void onDestroy() {
        stopMeshThreadSync();
        try { unregisterReceiver(screenOff); } catch (Exception e) { /* not registered */ }
        if (recognizer != null) recognizer.destroy();
        if (voice != null) voice.shutdown();
        super.onDestroy();
    }

    @Override
    public void onBackPressed() {
        if (home) {
            super.onBackPressed();
        } else {
            endConversation("back");
            render();
        }
    }

    // ------------------------------------------------------------------ building blocks

    private void paint() {
        scroll.setBackgroundColor(th.bg);
        getWindow().getDecorView().setBackgroundColor(th.bg);
    }

    private int clear(boolean isHome) {
        home = isHome;
        if (isHome) homeAt = SystemClock.elapsedRealtime();
        // a conversation keeps the screen on (the answer is read while it is spoken)
        if (isHome) getWindow().clearFlags(android.view.WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
        else getWindow().addFlags(android.view.WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
        liveMeshPill = null;
        liveAlertBanner = null;
        col.removeAllViews();
        scroll.scrollTo(0, 0);
        return ++screen;
    }

    private TextView line(String s, float sp, int color) {
        TextView t = Ui.text(this, s, sp, color);
        t.setGravity(Gravity.CENTER_HORIZONTAL);
        t.setPadding(0, Ui.dp(this, 4), 0, Ui.dp(this, 4));
        col.addView(t, new LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT,
                LinearLayout.LayoutParams.WRAP_CONTENT));
        return t;
    }

    private TextView button(String label, boolean primary, View.OnClickListener l) {
        TextView b = Ui.text(this, label, 15, primary ? th.onAccent : th.ink);
        b.setTypeface(Typeface.create("sans-serif-medium", Typeface.NORMAL));
        b.setGravity(Gravity.CENTER);
        b.setMinHeight(Ui.dp(this, 48)); // Wear's touch target
        b.setPadding(Ui.dp(this, 12), Ui.dp(this, 8), Ui.dp(this, 12), Ui.dp(this, 8));
        b.setBackground(Ui.round(this, primary ? th.accent : th.raised, 24, primary ? 0 : th.line));
        b.setOnClickListener(l);
        LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT,
                LinearLayout.LayoutParams.WRAP_CONTENT);
        lp.topMargin = Ui.dp(this, 6);
        col.addView(b, lp);
        return b;
    }

    /** A small section label, the watch face's mono caps. */
    private void label(String s) {
        TextView t = line(s.toUpperCase(Locale.ROOT), 10, th.faint);
        t.setTypeface(Typeface.create("monospace", Typeface.NORMAL));
        t.setLetterSpacing(0.12f);
        t.setPadding(0, Ui.dp(this, 12), 0, Ui.dp(this, 2));
    }

    /** Off the main thread; what it shows goes through onUi. */
    private static void work(Runnable job) {
        new Thread(job, "aither-wear").start();
    }

    /** On the main thread, and only while the screen {@code at} is still the one shown. */
    private void onUi(int at, Runnable r) {
        runOnUiThread(() -> { if (at == screen) r.run(); });
    }

    private String agent() {
        return WearApi.agentId(prefs.getString("agent", WearApi.AGENT));
    }

    // ------------------------------------------------------------------ screens

    private void render() {
        if (api.token().isEmpty()) signedOut(); else signedIn();
    }

    private void signedOut() {
        clear(true);
        brand();
        line("Sign in with your phone to talk to Aither and answer your home's requests.", 13, th.dim);
        button("Sign in", true, v -> signIn());
        if (!WearBlePair.linked(this) && !new WearNodeLink(this).linked()) {
            button("Add to my devices", false, v -> startActivity(new Intent(this, WearBlePair.class)));
        }
    }

    /** The wordmark: "aitherOS" with the accent dot, as on the watch face. */
    private void brand() {
        SpannableStringBuilder b = new SpannableStringBuilder("aitherOS •");
        b.setSpan(new ForegroundColorSpan(th.accent), 9, 10, Spanned.SPAN_EXCLUSIVE_EXCLUSIVE);
        TextView t = line("", 17, th.ink);
        t.setText(b);
        t.setTypeface(Typeface.create("sans-serif-light", Typeface.NORMAL));
        t.setLetterSpacing(0.08f);
    }

    private void signIn() {
        int at = clear(false);
        TextView status = line("Getting a code…", 13, th.dim);
        work(() -> {
            WearApi.Resp r = api.deviceCode();
            String device = r.str("device_code");
            if (r.code != 200 || device.isEmpty()) {
                onUi(at, () -> {
                    status.setText(WearRules.signInError(r.code, r.str("error")));
                    button("Back", false, v -> render());
                });
                return;
            }
            String code = WearRules.showCode(r.str("user_code"));
            String where = r.str("verification_uri").replaceFirst("^https?://", "");
            String page = where.isEmpty() ? WearApi.VERIFY : where;
            long until = System.currentTimeMillis() + Math.max(60, r.json.optInt("expires_in", 900)) * 1000L;
            // The QR is the App Link the phone's camera opens straight into Aither's approve
            // sheet (DeviceLink); the code under it is for typing in Settings > Link a device.
            String link = DeviceLink.linkUrl(code);
            onUi(at, () -> {
                if (!link.isEmpty()) {
                    status.setText("Scan with your phone's camera");
                    col.addView(qrView(link));
                    TextView big = line(code, 18, th.ink);
                    big.setTypeface(Typeface.create("monospace", Typeface.BOLD));
                    line("or in Aither on your phone: Settings > Link a device", 11, th.dim);
                } else {
                    status.setText("On your phone, open");
                    line(page, 13, th.accent);
                    TextView big = line(code, 24, th.ink);
                    big.setTypeface(Typeface.create("monospace", Typeface.BOLD));
                    line("and enter this code", 13, th.dim);
                }
            });
            int interval = Math.max(5, r.json.optInt("interval", 5));
            while (at == screen && System.currentTimeMillis() < until) {
                try { Thread.sleep(interval * 1000L); } catch (InterruptedException e) { return; }
                if (at != screen) return;
                WearApi.Resp t = api.deviceToken(device);
                String token = t.str("access_token");
                if (t.code == 200 && !token.isEmpty()) {
                    api.keep(token, t.json.optLong("expires_in", 0));
                    onUi(at, this::render);
                    return;
                }
                if (!WearRules.keepPolling(t.code)) {
                    onUi(at, () -> {
                        status.setText(WearRules.signInError(t.code, t.str("error")));
                        button("Try again", true, v -> signIn());
                    });
                    return;
                }
                interval = WearRules.nextInterval(interval, t.code, t.json == null ? 0 : t.json.optInt("interval", 0));
            }
            onUi(at, () -> {
                status.setText(WearRules.signInError(400, "expired_token"));
                button("Try again", true, v -> signIn());
            });
        });
    }

    /** The QR as a crisp bitmap (one pixel a module, scaled without smoothing), white with
     *  a 4-module quiet zone so a phone camera finds it on the watch's black face. */
    private View qrView(String text) {
        boolean[][] m = Qr.encode(text);
        int quiet = 4, n = m.length + quiet * 2;
        int[] px = new int[n * n];
        java.util.Arrays.fill(px, 0xFFFFFFFF);
        for (int y = 0; y < m.length; y++) {
            for (int x = 0; x < m.length; x++) {
                if (m[y][x]) px[(y + quiet) * n + x + quiet] = 0xFF000000;
            }
        }
        android.graphics.Bitmap bmp = android.graphics.Bitmap.createBitmap(px, n, n, android.graphics.Bitmap.Config.ARGB_8888);
        int side = Math.round(getResources().getDisplayMetrics().widthPixels * 0.62f) / n * n;
        android.graphics.drawable.BitmapDrawable d = new android.graphics.drawable.BitmapDrawable(getResources(), bmp);
        d.setFilterBitmap(false);
        d.setAntiAlias(false);
        android.widget.ImageView iv = new android.widget.ImageView(this);
        iv.setImageDrawable(d);
        iv.setScaleType(android.widget.ImageView.ScaleType.FIT_XY);
        iv.setContentDescription("Sign-in code " + text);
        LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(side, side);
        lp.gravity = Gravity.CENTER_HORIZONTAL;
        lp.topMargin = Ui.dp(this, 4);
        iv.setLayoutParams(lp);
        return iv;
    }

    private void signedIn() {
        int at = clear(true);
        brand();
        // the talk orb: tap to talk to the chosen agent, the name under it picks another
        TextView orb = Ui.text(this, "Talk", 16, th.onAccent);
        orb.setTypeface(Typeface.create("sans-serif-medium", Typeface.NORMAL));
        orb.setGravity(Gravity.CENTER);
        GradientDrawable disc = new GradientDrawable();
        disc.setShape(GradientDrawable.OVAL);
        disc.setColor(th.accent);
        disc.setStroke(Ui.dp(this, 6), th.glow);
        orb.setBackground(disc);
        orb.setContentDescription("Talk to " + WearApi.agentName(agent()));
        orb.setOnClickListener(v -> talk());
        orb.setOnLongClickListener(v -> { agents(); return true; });
        int orbSide = Ui.dp(this, 84);
        LinearLayout.LayoutParams olp = new LinearLayout.LayoutParams(orbSide, orbSide);
        olp.gravity = Gravity.CENTER_HORIZONTAL;
        olp.topMargin = Ui.dp(this, 4);
        col.addView(orb, olp);
        TextView who = line(WearApi.agentName(agent()) + "  ›", 13, th.accent);
        who.setOnClickListener(v -> agents());
        who.setMinHeight(Ui.dp(this, 34));
        who.setGravity(Gravity.CENTER);
        // 1-tap Fleet Target Bar right under the Talk Orb (Auto / Phone / Spark / 5090 / 5070 / Cloud)
        addQuickTargetBar(mesh.target());
        // Live continuous mesh thread activity pill + proactive briefing/nudge/errand alert banner
        TextView meshPill = line("", 11, th.accent);
        meshPill.setVisibility(View.GONE);
        liveMeshPill = meshPill;
        TextView alertBanner = Ui.text(this, "", 11, th.ink);
        alertBanner.setGravity(Gravity.CENTER_HORIZONTAL);
        alertBanner.setPadding(Ui.dp(this, 8), Ui.dp(this, 6), Ui.dp(this, 8), Ui.dp(this, 6));
        alertBanner.setVisibility(View.GONE);
        alertBanner.setOnClickListener(v -> {
            lastAlertText = "";
            lastAlertUrgent = false;
            alertBanner.setVisibility(View.GONE);
        });
        LinearLayout.LayoutParams alertLp = new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT);
        alertLp.topMargin = Ui.dp(this, 4);
        col.addView(alertBanner, alertLp);
        liveAlertBanner = alertBanner;
        applyLiveMeshViews();
        if (resumed && mesh.paired() && !isMeshSyncActive()) {
            startMeshThreadSync();
        }
        TextView spriteBtn = button("✦ Sprite  ›", false, v -> spriteScreen(null, null));
        voiceOffNote("home");

        work(() -> {
            int[] st = {0};
            WearSprite sp = api.spriteStatus(st);
            if (sp != null) {
                onUi(at, () -> {
                    spriteBtn.setText(sp.watchChip() + "  ›");
                    spriteBtn.setOnClickListener(v -> spriteScreen(sp, null));
                });
            }
        });

        label("Quick asks");
        for (String[] q : WearApi.QUICK) {
            button(q[0], false, v -> {
                if (convo.isEmpty()) {
                    convo = !primaryThreadId.isEmpty()
                            ? primaryThreadId
                            : "wear-" + java.util.UUID.randomUUID().toString().replace("-", "").substring(0, 20);
                    turn = 0;
                }
                ask(q[1], q[2].isEmpty() ? agent() : q[2]);
            });
        }
        if (mesh.directPaired()) {
            button("⚡ Omni Rant", true, v -> omniRantScreen());
        }
        button("Mesh & posture  ›", false, v -> meshScreen());

        label("Waiting for you");
        TextView count = line("Checking…", 13, th.dim);
        LinearLayout cards = new LinearLayout(this);
        cards.setOrientation(LinearLayout.VERTICAL);
        col.addView(cards);

        label("Asks for you");
        TextView askCount = line("Checking…", 13, th.dim);
        LinearLayout asks = new LinearLayout(this);
        asks.setOrientation(LinearLayout.VERTICAL);
        col.addView(asks);

        // device join (WearNodeLink): the watch becomes a node on the owner's devices.
        // Joined by EITHER route counts: same-account/QR (WearNodeLink) or Bluetooth
        // (WearBlePair). Checking only the BLE flag left "Add to my devices" on screen
        // after a successful same-account join (owner, 2026-10-08).
        WearNodeLink node = new WearNodeLink(this);
        if (!WearBlePair.linked(this) && !node.linked()) {
            label("This watch");
            button("Add this watch to my devices", false, v ->
                    node.show(this, col, api, clear(false), () -> screen, () -> button("Done", true, x -> render())));
            button("Add nearby (Bluetooth)", false, v -> startActivity(new Intent(this, WearBlePair.class)));
        }

        // Look, spoken answers and sign-out live one screen down, each change behind a
        // confirm: on 0.3.19 stray taps on the round edge turned the voice off and signed
        // the watch out (owner, 2026-10-08).
        label("Settings");
        button("Settings  ›", false, v -> settings());
        work(() -> {
            int[] status = {0};
            Map<String, ApprovalCard> byId = api.inbox(status);
            onUi(at, () -> {
                if (byId == null) {
                    if (status[0] == 401) { render(); return; }
                    count.setText(status[0] == 0 ? "No connection." : "Couldn't read your requests (" + status[0] + ").");
                    return;
                }
                List<ApprovalCard> waiting = WearRules.waiting(byId);
                WearTile.changed(this, "tile_approvals", waiting.size());
                count.setText(WearRules.countLine(waiting.size()));
                for (ApprovalCard c : waiting) cards.addView(card(c));
            });
        });
        work(() -> {
            int[] status = {0};
            List<WearDecision> open = api.decisions(status);
            onUi(at, () -> {
                if (open == null) {
                    askCount.setText(status[0] == 0 ? "No connection." : "Couldn't read your asks (" + status[0] + ").");
                    return;
                }
                WearTile.changed(this, "tile_asks", open.size());
                askCount.setText(open.isEmpty() ? "Nothing waiting." : open.size() == 1 ? "1 ask is waiting."
                        : open.size() + " asks are waiting.");
                for (WearDecision d : WearDecision.order(open)) asks.addView(ask(d));
            });
        });
    }

    private void restyle() {
        th = WearTheme.load(this);
        paint();
        settings();
    }

    /** "Voice off · tap to turn on", wherever an answer would be spoken, while it is off. */
    private void voiceOffNote(String where) {
        if (voice.on()) return;
        TextView note = line("Voice off · tap to turn on", 12, th.accent);
        note.setMinHeight(Ui.dp(this, 40));
        note.setGravity(Gravity.CENTER);
        note.setOnClickListener(v -> {
            voice.setOn(true, where + " banner");
            note.setVisibility(View.GONE);
        });
    }

    /** Look, spoken answers and sign-out: one screen down from home, changes confirmed. */
    private void settings() {
        clear(false);
        label("Look");
        button("Style: " + WearTheme.name(WearTheme.STYLES, WearTheme.STYLE_NAMES, th.style), false, v -> {
            WearTheme.save(this, WearTheme.next(WearTheme.STYLES, th.style), th.accentName);
            restyle();
        });
        button("Accent: " + WearTheme.name(WearTheme.ACCENTS, WearTheme.ACCENT_NAMES, th.accentName), false, v -> {
            WearTheme.save(this, th.style, WearTheme.next(WearTheme.ACCENTS, th.accentName));
            restyle();
        });
        label("Voice");
        button(voice.on() ? "Spoken answers: on" : "Spoken answers: off", false, v -> {
            if (!voice.on()) {
                voice.setOn(true, "settings");
                settings();
                return;
            }
            confirm("Turn off spoken answers?", "Answers will only show on screen.", "Turn off",
                    () -> { voice.setOn(false, "settings (confirmed)"); settings(); });
        });
        label("Updates");
        String ver = "0.5.3";
        try {
            ver = getPackageManager().getPackageInfo(getPackageName(), 0).versionName;
        } catch (Exception ignored) { /* fallback */ }
        TextView updState = line("Version " + ver + " · " + WearUpdater.last, 11, th.dim);
        button("Check for update", false, v -> {
            updState.setText("Checking for update…");
            int at = screen;
            work(() -> {
                new WearUpdater(this).check();
                onUi(at, () -> updState.setText(WearUpdater.last));
            });
        });
        label("Account");
        button("Sign out", false, v -> confirm("Sign out of Aither on this watch?",
                "You'll need your phone to sign in again.", "Sign out",
                () -> { endConversation("sign out"); api.signOut("Sign out in Settings (confirmed)"); render(); }));
        button("Back", false, v -> render());
    }

    /** Compact 2-row 1-tap machine selector directly under the watch Talk Orb. */
    private void addQuickTargetBar(String activeId) {
        String[][] items = WearMesh.QUICK_TARGETS;
        for (int rowStart = 0; rowStart < items.length; rowStart += 3) {
            LinearLayout row = new LinearLayout(this);
            row.setOrientation(LinearLayout.HORIZONTAL);
            row.setGravity(Gravity.CENTER);
            LinearLayout.LayoutParams rlp = new LinearLayout.LayoutParams(
                    LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT);
            rlp.topMargin = Ui.dp(this, rowStart == 0 ? 4 : 5);
            for (int i = rowStart; i < Math.min(rowStart + 3, items.length); i++) {
                final String id = items[i][0];
                final String labelText = items[i][1];
                boolean on = id.equals(activeId);
                TextView pill = new TextView(this);
                pill.setText(labelText);
                pill.setTextSize(11);
                pill.setGravity(Gravity.CENTER);
                pill.setTextColor(on ? 0xFF05070B : th.ink);
                pill.setPadding(Ui.dp(this, 8), Ui.dp(this, 6), Ui.dp(this, 8), Ui.dp(this, 6));
                pill.setMinHeight(Ui.dp(this, 30));
                android.graphics.drawable.GradientDrawable bg = new android.graphics.drawable.GradientDrawable();
                bg.setCornerRadius(Ui.dp(this, 14));
                bg.setColor(on ? th.accent : 0xFF141821);
                bg.setStroke(Ui.dp(this, 1), on ? th.accent : 0x33FFFFFF);
                pill.setBackground(bg);
                pill.setOnClickListener(v -> {
                    mesh.setTarget(id);
                    v.performHapticFeedback(android.view.HapticFeedbackConstants.CLOCK_TICK);
                    signedIn();
                });
                LinearLayout.LayoutParams plp = new LinearLayout.LayoutParams(
                        0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f);
                int gap = Ui.dp(this, 2);
                plp.setMargins(gap, 0, gap, 0);
                row.addView(pill, plp);
            }
            col.addView(row, rlp);
        }
    }

    /** AitherMesh target picker, live node status, posture switcher, and hub pairing on the wrist. */
    private void meshScreen() {
        int at = clear(false);
        if (mesh.directPaired()) {
            button("⚡ Omni Rant (awzeal-core)", true, v -> omniRantScreen());
        }
        label("Voice target");
        String cur = mesh.target();
        for (String[] t : WearMesh.TARGETS) {
            button(t[1] + (t[0].equals(cur) ? "  ✓" : ""), t[0].equals(cur), v -> {
                mesh.setTarget(t[0]);
                signedIn();
            });
        }
        label("Switch posture");
        String posNode = MeshRemote.resolvePostureTarget(cur, mesh.cachedPeerSummaries());
        TextView posState = line(mesh.paired()
                ? ("Applies to " + MeshRemote.nodeLabel(posNode) + ".")
                : "Pair mesh token below to switch postures directly.", 11, th.dim);
        for (String[] p : MeshRemote.QUICK_POSTURES) {
            button(p[1], false, v -> {
                posState.setText("Applying " + p[0] + " on " + MeshRemote.nodeLabel(posNode) + "…");
                work(() -> {
                    String res = mesh.setPosture(p[0], posNode);
                    onUi(at, () -> posState.setText(res));
                });
            });
        }
        label("Live mesh nodes");
        TextView nodeState = line(mesh.paired() ? "Checking…" : "Not paired yet.", 11, th.dim);
        LinearLayout nodeBox = new LinearLayout(this);
        nodeBox.setOrientation(LinearLayout.VERTICAL);
        col.addView(nodeBox);
        if (mesh.paired()) {
            work(() -> {
                String[] err = {""};
                List<WearMesh.Node> list = mesh.nodes(err);
                onUi(at, () -> {
                    nodeBox.removeAllViews();
                    if (!err[0].isEmpty()) { nodeState.setText(err[0]); return; }
                    nodeState.setText(list.size() + " node(s):");
                    for (WearMesh.Node n : list) {
                        TextView row = Ui.text(this, n.line(), 12, n.online ? th.ink : th.faint);
                        row.setGravity(Gravity.CENTER_HORIZONTAL);
                        row.setPadding(0, Ui.dp(this, 3), 0, Ui.dp(this, 3));
                        nodeBox.addView(row);
                    }
                });
            });
        }
        label("Pair mesh hub");
        EditText hubIn = new EditText(this);
        hubIn.setHint("https://100.64.0.1:9448");
        hubIn.setText(mesh.hub());
        hubIn.setTextColor(th.ink);
        hubIn.setHintTextColor(th.faint);
        hubIn.setSingleLine(true);
        col.addView(hubIn);
        EditText tokIn = new EditText(this);
        tokIn.setHint("Mesh token or pairing URL");
        tokIn.setText(mesh.token());
        tokIn.setTextColor(th.ink);
        tokIn.setHintTextColor(th.faint);
        tokIn.setSingleLine(true);
        col.addView(tokIn);
        TextView pairMsg = line("", 11, th.accent);
        button("Save mesh", true, v -> {
            if (mesh.save(hubIn.getText().toString(), tokIn.getText().toString())) {
                meshScreen();
            } else {
                pairMsg.setText("Need a private Tailscale/LAN https:// hub and valid token.");
            }
        });
        label("Pair Phone Local AI (offline)");
        EditText phoneIpIn = new EditText(this);
        phoneIpIn.setHint("Phone IP (e.g. 192.168.1.209)");
        phoneIpIn.setText(mesh.phoneHost());
        phoneIpIn.setTextColor(th.ink);
        phoneIpIn.setHintTextColor(th.faint);
        phoneIpIn.setSingleLine(true);
        col.addView(phoneIpIn);
        EditText phoneTokIn = new EditText(this);
        phoneTokIn.setHint("Phone Local AI token");
        phoneTokIn.setText(mesh.phoneToken());
        phoneTokIn.setTextColor(th.ink);
        phoneTokIn.setHintTextColor(th.faint);
        phoneTokIn.setSingleLine(true);
        col.addView(phoneTokIn);
        TextView phonePairMsg = line(mesh.phonePaired() ? "Paired to " + mesh.phoneHost() + ":8486" : "", 11, th.accent);
        button("Save Phone AI", false, v -> {
            if (mesh.savePhone(phoneIpIn.getText().toString(), phoneTokIn.getText().toString())) {
                mesh.setTarget("phone");
                meshScreen();
            } else {
                phonePairMsg.setText("Need private LAN/Tailscale IP and Phone Local AI token.");
            }
        });
        button("Back", false, v -> render());
    }

    /** One question, the action and Cancel (Cancel first: it is what a stray tap hits). */
    private void confirm(String question, String detail, String action, Runnable yes) {
        clear(false);
        TextView q = line(question, 15, th.ink);
        q.setTypeface(Typeface.create("sans-serif-medium", Typeface.NORMAL));
        line(detail, 12, th.dim);
        button("Cancel", true, v -> settings());
        button(action, false, v -> yes.run());
    }

    /** Pick who answers: Aither by default, or one of the owner's agents. */
    private void agents() {
        clear(false);
        label("Talk to");
        String now = agent();
        for (String[] a : WearApi.AGENTS) {
            button(a[1] + (a[0].equals(now) ? "  ✓" : ""), a[0].equals(now), v -> {
                prefs.edit().putString("agent", a[0]).apply();
                render();
            });
        }
    }

    private View card(ApprovalCard c) {
        LinearLayout box = new LinearLayout(this);
        box.setOrientation(LinearLayout.VERTICAL);
        box.setPadding(Ui.dp(this, 10), Ui.dp(this, 8), Ui.dp(this, 10), Ui.dp(this, 8));
        box.setBackground(Ui.round(this, th.card, Ui.RADIUS_SM, c.urgent ? th.accent : th.line));
        TextView title = Ui.text(this, c.title.isEmpty() ? "Aither needs your OK" : c.title, 14, th.ink);
        title.setTypeface(Typeface.create("sans-serif-medium", Typeface.NORMAL));
        box.addView(title);
        if (!c.body.isEmpty()) box.addView(Ui.text(this, ApprovalCard.clip(c.body, 140), 12, th.dim));
        TextView status = Ui.text(this, c.statusLine(), 11, th.faint);
        box.addView(status);
        LinearLayout row = new LinearLayout(this);
        row.setOrientation(LinearLayout.HORIZONTAL);
        TextView yes = chip("Approve", true);
        TextView no = chip("Deny", false);
        row.addView(yes, new LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1));
        LinearLayout.LayoutParams gap = new LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1);
        gap.leftMargin = Ui.dp(this, 6);
        row.addView(no, gap);
        box.addView(row);
        yes.setOnClickListener(v -> decide(c, true, status, row));
        no.setOnClickListener(v -> decide(c, false, status, row));
        LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT,
                LinearLayout.LayoutParams.WRAP_CONTENT);
        lp.topMargin = Ui.dp(this, 8);
        box.setLayoutParams(lp);
        return box;
    }

    /** One agent ask: tap an option to answer here, or the card's page on the phone. */
    private View ask(WearDecision d) {
        LinearLayout box = new LinearLayout(this);
        box.setOrientation(LinearLayout.VERTICAL);
        box.setPadding(Ui.dp(this, 10), Ui.dp(this, 8), Ui.dp(this, 10), Ui.dp(this, 8));
        box.setBackground(Ui.round(this, th.card, Ui.RADIUS_SM, d.urgent() ? th.accent : th.line));
        TextView title = Ui.text(this, d.title.isEmpty() ? "An agent is asking" : ApprovalCard.clip(d.title, 90), 14, th.ink);
        title.setTypeface(Typeface.create("sans-serif-medium", Typeface.NORMAL));
        box.addView(title);
        if (!d.summary.isEmpty()) box.addView(Ui.text(this, ApprovalCard.clip(d.summary, 140), 12, th.dim));
        TextView status = Ui.text(this, "", 11, th.faint);
        LinearLayout opts = new LinearLayout(this);
        opts.setOrientation(LinearLayout.VERTICAL);
        if (d.onWatch()) {
            for (String[] o : d.options) {
                TextView b = chip(ApprovalCard.clip(o[1], 40), o[0].equals(d.defaultKey));
                LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT,
                        LinearLayout.LayoutParams.WRAP_CONTENT);
                lp.topMargin = Ui.dp(this, 4);
                opts.addView(b, lp);
                b.setOnClickListener(v -> answer(d, o, status, opts));
            }
        } else {
            status.setText("Answer on your phone: " + d.page().replaceFirst("^https://", ""));
        }
        box.addView(opts);
        box.addView(status);
        LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT,
                LinearLayout.LayoutParams.WRAP_CONTENT);
        lp.topMargin = Ui.dp(this, 8);
        box.setLayoutParams(lp);
        return box;
    }

    private void answer(WearDecision d, String[] option, TextView status, View buttons) {
        KeyguardManager km = getSystemService(KeyguardManager.class);
        String why = WearRules.guard(km != null && km.isDeviceSecure(), km == null || km.isDeviceLocked());
        if (why != null) {
            status.setText(why);
            return;
        }
        int at = screen;
        buttons.setVisibility(View.GONE);
        status.setText("Sending…");
        work(() -> {
            WearApi.Resp r = api.answer(d, option[0]);
            String text = WearDecision.outcome(r.code, option[1]);
            if (r.code == 403) text += " " + d.page().replaceFirst("^https://", "");
            String shown = text;
            onUi(at, () -> {
                status.setText(shown);
                if (r.code != 200 && r.code != 403 && r.code != 409 && r.code != 404) buttons.setVisibility(View.VISIBLE);
            });
        });
    }

    private TextView chip(String label, boolean primary) {
        TextView b = Ui.text(this, label, 13, primary ? th.onAccent : th.ink);
        b.setGravity(Gravity.CENTER);
        b.setMinHeight(Ui.dp(this, 40));
        b.setBackground(Ui.round(this, primary ? th.accent : th.raised, 20, primary ? 0 : th.line));
        return b;
    }

    private void decide(ApprovalCard c, boolean allow, TextView status, View buttons) {
        KeyguardManager km = getSystemService(KeyguardManager.class);
        String why = WearRules.guard(km != null && km.isDeviceSecure(), km == null || km.isDeviceLocked());
        if (why != null) {
            status.setText(why);
            return;
        }
        int at = screen;
        buttons.setVisibility(View.GONE);
        status.setText("Sending…");
        work(() -> {
            WearApi.Resp r = api.decide(c, allow);
            ApprovalCard after = r.code == 200 && r.json != null ? WearApi.parse(r.json) : null;
            String text;
            if (after != null && after.matches(c.noticeId, c.digest)) {
                text = after.statusLine();
                String err = r.str("error");
                if (!err.isEmpty() && allow) text += " (" + ApprovalCard.clip(err, 80) + ")";
            } else {
                // the phone's words without its "Tap to open Aither" (there is no Aither page here)
                text = ApprovalCard.refusal(r.code, r.str("detail")).replaceAll(" Tap .*$", "");
            }
            String shown = text;
            onUi(at, () -> status.setText(shown));
        });
    }

    // ------------------------------------------------------------------ talk

    // ------------------------------------------------------------------ listening safety

    /** A call (ringing, cellular, VoIP) is active on this watch. */
    private boolean inCall() {
        android.media.AudioManager am = getSystemService(android.media.AudioManager.class);
        return am != null && WearRules.inCallMode(am.getMode());
    }

    /** End the conversation the moment a call starts; never open the mic during one. */
    private void watchCalls(boolean on) {
        if (Build.VERSION.SDK_INT < 31) return;
        android.media.AudioManager am = getSystemService(android.media.AudioManager.class);
        if (am == null) return;
        if (on && modeListener == null) {
            android.media.AudioManager.OnModeChangedListener l = mode -> {
                if (WearRules.inCallMode(mode)) runOnUiThread(() -> {
                    if (!convo.isEmpty()) {
                        endConversation("call");
                        render();
                    }
                });
            };
            am.addOnModeChangedListener(getMainExecutor(), l);
            modeListener = l;
        } else if (!on && modeListener != null) {
            am.removeOnModeChangedListener((android.media.AudioManager.OnModeChangedListener) modeListener);
            modeListener = null;
        }
    }

    /** A child account loops only with the guardian's "handsfree" grant; any fault: push-to-talk. */
    private void readLoopPolicy() {
        WearApi.Resp me = api.get("/api/profile", 15000);
        if (me.code != 200 || me.json == null) return; // unknown: stays push-to-talk, read again next time
        org.json.JSONObject meta = me.json.optJSONObject("metadata");
        org.json.JSONObject user = me.json.optJSONObject("user");
        org.json.JSONObject u = user != null ? user : me.json;
        if (meta == null) meta = u.optJSONObject("metadata");
        boolean child = WearRules.isChildProfile(u.optString("account_type", ""),
                meta == null ? "" : meta.optString("account_type", ""), u.optString("auth_method", ""));
        boolean granted = false;
        if (child) {
            WearApi.Resp apps = api.get("/api/tutor/me/apps", 15000);
            org.json.JSONArray rows = apps.json == null ? null : apps.json.optJSONArray("apps");
            for (int i = 0; rows != null && i < rows.length(); i++) {
                org.json.JSONObject r = rows.optJSONObject(i);
                if (r != null && "handsfree".equals(r.optString("app")) && "open".equals(r.optString("state"))) granted = true;
            }
        }
        loopAllowed = WearRules.mayLoop(child, granted);
        Log.i(LAT, "conversation loop " + (loopAllowed ? "on" : "off (child, push-to-talk)"));
    }

    /** Start talking: a new conversation (the orb, the Talk tile, the launcher shortcut). */
    private void talk() {
        if (convo.isEmpty()) {
            convo = !primaryThreadId.isEmpty()
                    ? primaryThreadId
                    : "wear-" + java.util.UUID.randomUUID().toString().replace("-", "").substring(0, 20);
            turn = 0;
            lastAnswer = "";
            Log.i(LAT, "conversation started");
        }
        talk(false);
    }

    /** Listen for the next turn; {@code followUp}: the mic re-opened by itself after an answer. */
    private void talk(boolean followUp) {
        voice.stop(); // barge-in: taking the mic silences the last answer
        boolean auto = autoOpen;
        autoOpen = false;
        if (!auto) autoTurns = 0; // a tap is a fresh start
        if (inCall()) {
            endConversation("call");
            int at = clear(false);
            line("You're on a call. Talk to Aither when it ends.", 14, th.ink);
            typed(at);
            return;
        }
        if (convo.isEmpty()) {
            talk();
            return;
        }
        int at = clear(false);
        if (followUp && !lastAnswer.isEmpty()) {
            TextView prev = line(ApprovalCard.clip(lastAnswer, 90), 11, th.faint);
            prev.setMaxLines(2);
        }
        TextView who = line(WearApi.agentName(agent()), 11, th.accent);
        who.setTypeface(Typeface.create("monospace", Typeface.NORMAL));
        TextView heard = line("", 15, th.ink);
        if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
            heard.setText("Aither needs the microphone to listen.");
            requestPermissions(new String[] {Manifest.permission.RECORD_AUDIO}, ASK_MIC);
            typed(at);
            return;
        }
        boolean self = auto;
        if (onDeviceListening()) listen(at, heard, self); else listenAither(at, heard, followUp, self);
    }

    /** Paint the latest live continuous-mesh pill and briefing/nudge/errand alert on the home screen. */
    private void applyLiveMeshViews() {
        TextView pill = liveMeshPill;
        if (pill != null) {
            if (!lastMeshBadge.isEmpty()) {
                pill.setText(lastMeshBadge);
                pill.setVisibility(View.VISIBLE);
            } else {
                pill.setVisibility(View.GONE);
            }
        }
        TextView alert = liveAlertBanner;
        if (alert != null) {
            if (!lastAlertText.isEmpty()) {
                alert.setText(lastAlertText);
                alert.setBackground(Ui.round(this, th.card, Ui.RADIUS_SM, lastAlertUrgent ? th.accent : th.line));
                alert.setVisibility(View.VISIBLE);
            } else {
                alert.setVisibility(View.GONE);
            }
        }
    }

    private boolean isMeshSyncActive() {
        java.util.concurrent.atomic.AtomicBoolean f = activeMeshSyncFlag;
        return f != null && f.get();
    }

    /**
     * Battery-friendly continuous mesh sync while the watch screen is active:
     * hydrates primary-<uid> (direct Tailscale mesh -> off-LAN app.aitherium.com fallback),
     * listens for live SSE `thread_activity` pills, `thread_briefing`/`thread_nudge`/`errand_done`
     * alerts (with gentle wrist haptics), and falls back to periodic polling if SSE drops.
     * Stopped immediately in {@link #onPause()}.
     */
    private void startMeshThreadSync() {
        if (mesh == null || !mesh.paired()) return;
        stopMeshThreadSync();
        final java.util.concurrent.atomic.AtomicBoolean genRunning = new java.util.concurrent.atomic.AtomicBoolean(true);
        activeMeshSyncFlag = genRunning;
        final int gen = meshSyncGen.incrementAndGet();
        Thread t = new Thread(() -> {
            long pollBackoffMs = 12_000L;
            while (genRunning.get() && meshSyncGen.get() == gen && resumed) {
                MeshThreadClient.Snapshot snap = mesh.fetchPrimaryThread(6);
                if (!genRunning.get() || meshSyncGen.get() != gen) break;
                if (snap != null && !snap.sessionId.isEmpty()) {
                    primaryThreadId = snap.sessionId;
                    primaryThreadSeq = Math.max(primaryThreadSeq, snap.latestSeq);
                    activeSpeakerMode = snap.activeSpeakerMode;
                    activeSpeakerDeviceId = snap.activeSpeakerDeviceId;
                    if (convo.isEmpty()) convo = snap.sessionId;
                    mesh.postPresence(primaryThreadId, true, mic != null || omniActive);
                    String badge = MeshThreadClient.compactBadge(snap, 64);
                    if (!badge.isEmpty()) {
                        lastMeshBadge = badge;
                        runOnUiThread(this::applyLiveMeshViews);
                    }
                    boolean streamed = mesh.streamThreadEvents(primaryThreadId, primaryThreadSeq, genRunning,
                            new WearMesh.ThreadEventListener() {
                                @Override public void onTurn(MeshThreadClient.Turn turn, long seq) {
                                    if (!genRunning.get() || meshSyncGen.get() != gen) return;
                                    primaryThreadSeq = Math.max(primaryThreadSeq, seq);
                                    String line = MeshThreadClient.firstLine(turn.content);
                                    if (!line.isEmpty()) {
                                        lastMeshBadge = MeshThreadClient.clip("Mesh · " + line, 64);
                                        runOnUiThread(WearActivity.this::applyLiveMeshViews);
                                    }
                                }
                                @Override public void onPill(MeshThreadClient.Pill pill, long seq) {
                                    if (!genRunning.get() || meshSyncGen.get() != gen) return;
                                    primaryThreadSeq = Math.max(primaryThreadSeq, seq);
                                    lastMeshBadge = MeshThreadClient.clip(pill.displayLine(), 64);
                                    final boolean cue = "done".equals(pill.state) || "needs_approval".equals(pill.state);
                                    runOnUiThread(() -> {
                                        applyLiveMeshViews();
                                        if (cue && resumed) hapticTick(18);
                                    });
                                }
                                @Override public void onAlert(MeshThreadClient.Alert alert, long seq) {
                                    if (!genRunning.get() || meshSyncGen.get() != gen) return;
                                    primaryThreadSeq = Math.max(primaryThreadSeq, seq);
                                    lastAlertText = MeshThreadClient.clip(alert.displayLine(), 80);
                                    lastAlertUrgent = alert.urgent;
                                    if ("errand_done".equals(alert.kind)) {
                                        lastMeshBadge = MeshThreadClient.clip(alert.displayLine(), 64);
                                    }
                                    final int ms = alert.hapticMs();
                                    runOnUiThread(() -> {
                                        applyLiveMeshViews();
                                        if (resumed && ms > 0) hapticTick(ms);
                                    });
                                }
                                @Override public void onPresence(String mode, String devId) {
                                    if (!genRunning.get() || meshSyncGen.get() != gen) return;
                                    activeSpeakerMode = mode;
                                    activeSpeakerDeviceId = devId;
                                }
                            });
                    pollBackoffMs = streamed ? 8_000L : Math.min(25_000L, pollBackoffMs + 5_000L);
                } else {
                    pollBackoffMs = Math.min(25_000L, pollBackoffMs + 5_000L);
                }
                if (!genRunning.get() || meshSyncGen.get() != gen || !resumed) break;
                try {
                    Thread.sleep(pollBackoffMs);
                } catch (InterruptedException ignored) {
                    break;
                }
            }
        }, "wear-mesh-sync");
        t.setDaemon(true);
        meshSyncThread = t;
        t.start();
    }

    private void stopMeshThreadSync() {
        java.util.concurrent.atomic.AtomicBoolean prev = activeMeshSyncFlag;
        activeMeshSyncFlag = null;
        if (prev != null) prev.set(false);
        meshSyncGen.incrementAndGet();
        if (mesh != null) mesh.closeEventStream();
        Thread t = meshSyncThread;
        meshSyncThread = null;
        if (t != null) t.interrupt();
    }

    /** End the conversation: the mic closes, the voice stops, the next Talk starts fresh. */
    private void endConversation(String why) {
        stopOmniRant();
        askInFlight = false;
        inFlightPrompt = "";
        WearMic m = mic;
        mic = null;
        if (m != null) m.cancel();
        if (recognizer != null) try { recognizer.cancel(); } catch (Exception e) { /* idle */ }
        voice.stop();
        if (convo.isEmpty()) return;
        Log.i(LAT, "conversation ended: " + why + " after " + turn + " turn" + (turn == 1 ? "" : "s"));
        convo = "";
        turn = 0;
        lastAudioAt = 0;
        autoOpen = false;
        autoTurns = 0;
    }

    /** After an answer: listen again, but only while the conversation is on and the screen is seen. */
    private void nextTurn(int at) {
        if (at != screen || convo.isEmpty()) return;
        android.os.PowerManager pm = getSystemService(android.os.PowerManager.class);
        if (!resumed || (pm != null && !pm.isInteractive())) {
            endConversation("screen not on");
            return;
        }
        if (inCall()) {
            endConversation("call");
            render();
            return;
        }
        if (!Boolean.TRUE.equals(loopAllowed)) {
            endConversation("push-to-talk");
            render();
            return;
        }
        if (autoTurns >= WearRules.MAX_AUTO_RELISTENS) {
            endConversation("waits for a tap after " + autoTurns + " re-opens");
            render();
            return;
        }
        autoTurns++;
        autoOpen = true;
        talk(true);
    }

    /** The mic is open: a short tick on the wrist, the moment to speak. */
    private void micOpenCue() {
        try {
            android.os.Vibrator v = getSystemService(android.os.Vibrator.class);
            if (v != null && v.hasVibrator()) {
                v.vibrate(android.os.VibrationEffect.createOneShot(25, android.os.VibrationEffect.DEFAULT_AMPLITUDE));
            }
        } catch (Exception e) { /* no haptics: the "Listening…" on screen is the cue */ }
    }

    /**
     * No on-device recognizer (the Pixel Watch has none): record here, Aither's own
     * speech-to-text hears it (WearMic). Never Google's recognizer.
     */
    private void listenAither(int at, TextView heard, boolean followUp, boolean self) {
        heard.setText("Listening…");
        WearMic mic = new WearMic(followUp ? WearMicRules.FOLLOW_UP_NO_SPEECH_MS : WearMicRules.NO_SPEECH_MS);
        this.mic = mic;
        // Talk ends by itself on trailing quiet (WearMicRules); this is only a fallback
        TextView done = button("Tap to send now", false, v -> mic.stop());
        done.setTextSize(12);
        done.setMinHeight(Ui.dp(this, 40));
        button("Type instead", false, v -> {
            mic.cancel();
            int now = clear(false);
            line("Ask " + WearApi.agentName(agent()), 14, th.ink);
            typed(now);
        });
        GradientDrawable ring = new GradientDrawable();
        ring.setShape(GradientDrawable.OVAL);
        ring.setColor(th.glow);
        View dot = new View(this);
        dot.setBackground(ring);
        int d = Ui.dp(this, 56);
        LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(d, d);
        lp.gravity = Gravity.CENTER_HORIZONTAL;
        lp.topMargin = Ui.dp(this, 6);
        col.addView(dot, 2, lp);
        // touching the pulse and letting go sends at once (hold to talk)
        dot.setOnTouchListener((v, ev) -> {
            if (ev.getAction() == android.view.MotionEvent.ACTION_UP) mic.stop();
            return true;
        });
        dot.setContentDescription("Listening. Let go to send.");
        long[] endAt = {0};
        work(() -> {
            String[] err = {null};
            String q = mic.hear(api, new WearMic.Listener() {
                @Override public void level(float v) {
                    onUi(at, () -> { float s = 0.7f + 0.6f * v; dot.setScaleX(s); dot.setScaleY(s); });
                }
                @Override public void sending() {
                    endAt[0] = SystemClock.elapsedRealtime();
                    onUi(at, () -> { heard.setText("Hearing you…"); heard.setTextColor(th.dim); done.setVisibility(View.GONE); });
                }
                @Override public void open() {
                    long open = SystemClock.elapsedRealtime();
                    if (followUp && lastAudioAt > 0) {
                        Log.i(LAT, "mic_open ms=" + (open - lastAudioAt) + " after last_audio (turn " + (turn + 1) + ")");
                    }
                    onUi(at, WearActivity.this::micOpenCue);
                }
            }, err);
            if (WearActivity.this.mic == mic) WearActivity.this.mic = null;
            long now = SystemClock.elapsedRealtime();
            if (endAt[0] > 0) Log.i(LAT, "recognized ms=" + (now - endAt[0]) + " after end of speech (aither stt)");
            onUi(at, () -> {
                if (q.isEmpty() && err[0] == null && !mic.heardSpeech) {
                    Log.i(LAT, "no speech: closed quietly");
                    endConversation(followUp ? "quiet after the answer" : "nobody spoke");
                    render(); // nobody spoke: back home, no error
                    return;
                }
                if (WearRules.endsConversation(q)) {
                    Log.i(LAT, "heard a goodbye: \"" + q + "\"");
                    endConversation("goodbye");
                    render();
                    return;
                }
                if (self && !q.isEmpty() && !WearRules.addressedToAither(q)) {
                    Log.i(LAT, "not addressed to Aither: dropped, conversation ended");
                    endConversation("side conversation");
                    render();
                    return;
                }
                if (q.isEmpty()) {
                    heard.setText(err[0] == null ? "I didn't catch that. Tap Try again." : err[0]);
                    done.setVisibility(View.VISIBLE);
                    done.setText("Try again");
                    done.setOnClickListener(v -> talk());
                    return;
                }
                heardAt = now;
                ask(q, agent());
            });
        });
    }

    /** Android's on-device recognizer only (Talk.canListen): the default one may upload audio. */
    private boolean onDeviceListening() {
        return Build.VERSION.SDK_INT >= 31
                && Talk.canListen(Build.VERSION.SDK_INT, SpeechRecognizer.isOnDeviceRecognitionAvailable(this));
    }

    @Override
    public void onRequestPermissionsResult(int code, String[] perms, int[] results) {
        super.onRequestPermissionsResult(code, perms, results);
        if (code == ASK_OMNI_MIC && results.length > 0 && results[0] == PackageManager.PERMISSION_GRANTED) {
            omniRantScreen();
            return;
        }
        if (code == ASK_MIC && results.length > 0 && results[0] == PackageManager.PERMISSION_GRANTED && !home) {
            talk();
        }
    }

    /** Subtle 18ms wrist haptic pulse for backchannels / mid-rant actionable detections. */
    private void hapticTick(int ms) {
        try {
            Vibrator v = getSystemService(Vibrator.class);
            if (v != null && v.hasVibrator()) {
                v.vibrate(VibrationEffect.createOneShot(ms, VibrationEffect.DEFAULT_AMPLITUDE));
            }
        } catch (Exception ignored) {}
    }

    /** Full-duplex Omni Rant screen on Wear OS streaming PCM16 to awzeal-core via Mesh TLS. */
    private void omniRantScreen() {
        stopOmniRant();
        voice.stop();
        int at = clear(false);
        TextView hdr = line("⚡ NITROUS RANT", 12, th.accent);
        hdr.setTypeface(Typeface.create("monospace", Typeface.BOLD));
        TextView status = line("Connecting to awzeal-nitrous…", 13, th.dim);
        TextView heard = line("", 14, th.ink);
        TextView reply = line("", 14, th.ink);
        if (!mesh.directPaired()) {
            status.setText("Pair a direct AitherMesh hub token in Mesh & posture first.");
            button("Mesh setup", true, v -> meshScreen());
            button("Back", false, v -> render());
            return;
        }
        if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
            status.setText("Aither needs the microphone for Omni Rant.");
            requestPermissions(new String[] {Manifest.permission.RECORD_AUDIO}, ASK_OMNI_MIC);
            button("Back", false, v -> render());
            return;
        }
        button("Stop Rant", true, v -> { stopOmniRant(); render(); });
        omniActive = true;
        voice.begin(new WearVoice.Progress() {
            @Override public void speaking(WearFeed.Sentence s, int upTo) {}
            @Override public void started() {}
            @Override public void done() {}
        });
        new Thread(() -> {
            try {
                OmniDuplex.Session sess = mesh.openOmniDuplex(new OmniDuplex.Listener() {
                    @Override public void onReady(String sessionId, boolean omniMode) {
                        onUi(at, () -> { status.setText("Nitrous · rant freely"); hapticTick(18); });
                    }
                    @Override public void onNitrousReady(String sessionId, String resumeToken, String dspBackend) {
                        if (!lastNitrousSid.isEmpty() && !lastNitrousResumeTok.isEmpty()
                                && !lastNitrousSid.equals(sessionId)) {
                            OmniDuplex.Session cur = omniSession;
                            if (cur != null && cur.isOpen()) {
                                try { cur.sendResume(lastNitrousSid, lastNitrousResumeTok); } catch (Exception ignored) {}
                            }
                        } else if (!sessionId.isEmpty() && !resumeToken.isEmpty()) {
                            lastNitrousSid = sessionId;
                            lastNitrousResumeTok = resumeToken;
                        }
                    }
                    @Override public void onHapticBackchannel(String pattern, boolean actionable) {
                        int ms = "confirm".equals(pattern) ? 45 : (actionable || "acting".equals(pattern) ? 28 : 18);
                        onUi(at, () -> hapticTick(ms));
                    }
                    @Override public void onProbeAck(String tool, String summary) {
                        onUi(at, () -> { hapticTick(20); status.setText("⚡ " + tool); });
                    }
                    @Override public void onApprovalRequired(String text) {
                        onUi(at, () -> { hapticTick(48); status.setText("⚠ Needs OK"); });
                    }
                    @Override public void onPartial(String text) {
                        if (text != null && !text.isEmpty()) onUi(at, () -> heard.setText("🎙 " + text));
                    }
                    @Override public void onFinal(String text) {
                        if (text != null && !text.isEmpty()) {
                            inFlightPrompt = text;
                            onUi(at, () -> heard.setText("✓ " + text));
                        }
                    }
                    @Override public void onBackchannel(String phrase, byte[] wav, boolean cached) {
                        onUi(at, () -> {
                            hapticTick(18);
                            if (phrase != null && !phrase.isEmpty()) status.setText("👂 " + phrase);
                            if (wav != null && wav.length > 32) {
                                String ph = phrase == null ? "" : phrase;
                                voice.addPreRendered(new WearFeed.Sentence(0, ph.length(), 0, ph, ph), wav);
                            }
                        });
                    }
                    @Override public void onIntent(String type, String text, String decision, boolean actionable) {
                        if (actionable) onUi(at, () -> { hapticTick(28); status.setText("⚡ Acting on rant…"); });
                    }
                    @Override public void onTtsChunk(String text, byte[] wav) {
                        inFlightPrompt = "";
                        onUi(at, () -> {
                            if (text != null && !text.isEmpty()) {
                                String prev = reply.getText().toString();
                                reply.setText(prev.isEmpty() ? text : (prev + " " + text));
                            }
                            if (wav != null && wav.length > 32) {
                                String t = text == null ? "" : text;
                                voice.addPreRendered(new WearFeed.Sentence(0, t.length(), 0, t, Talk.spoken(t)), wav);
                            }
                        });
                    }
                    @Override public void onSelfCorrection(String text) {
                        onUi(at, () -> status.setText("↻ self-correcting…"));
                    }
                    @Override public void onError(String message) {
                        onUi(at, () -> { status.setText("Error: " + message); stopOmniRant(); });
                    }
                    @Override public void onClosed() {
                        onUi(at, () -> { if (omniActive) { status.setText("Disconnected"); stopOmniRant(); } });
                    }
                });
                omniSession = sess;
                int minBuf = AudioRecord.getMinBufferSize(16000, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT);
                AudioRecord rec = new AudioRecord(
                        MediaRecorder.AudioSource.VOICE_COMMUNICATION,
                        16000, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT, Math.max(minBuf, 4096));
                if (rec.getState() != AudioRecord.STATE_INITIALIZED) {
                    rec.release();
                    throw new java.io.IOException("mic init failed");
                }
                omniRec = rec;
                rec.startRecording();
                byte[] chunk = new byte[1024];
                while (omniActive && at == screen && sess.isOpen()) {
                    int n = rec.read(chunk, 0, chunk.length);
                    if (n > 0) {
                        byte[] frame = (n == chunk.length) ? chunk : java.util.Arrays.copyOf(chunk, n);
                        sess.sendAudioPcm16(frame);
                    } else if (n < 0) {
                        break;
                    }
                }
            } catch (Exception e) {
                onUi(at, () -> {
                    status.setText("Omni Rant: " + (e.getMessage() != null ? e.getMessage() : e.getClass().getSimpleName()));
                    stopOmniRant();
                });
            }
        }, "wear-omni-mic").start();
    }

    private void stopOmniRant() {
        omniActive = false;
        AudioRecord r = omniRec;
        omniRec = null;
        if (r != null) {
            try { r.stop(); } catch (Exception ignored) {}
            try { r.release(); } catch (Exception ignored) {}
        }
        OmniDuplex.Session s = omniSession;
        omniSession = null;
        if (s != null) s.close();
    }

    private void typed(int at) {
        EditText input = new EditText(this);
        input.setHint("Type or speak");
        input.setTextColor(th.ink);
        input.setHintTextColor(th.faint);
        input.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_FLAG_CAP_SENTENCES);
        input.setImeOptions(EditorInfo.IME_ACTION_SEND);
        input.setOnEditorActionListener((v, id, ev) -> {
            String q = input.getText().toString().trim();
            if (!q.isEmpty() && at == screen) { heardAt = SystemClock.elapsedRealtime(); ask(q, agent(), false); }
            return true;
        });
        col.addView(input, new LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT,
                LinearLayout.LayoutParams.WRAP_CONTENT));
        button("Ask", true, v -> {
            String q = input.getText().toString().trim();
            if (!q.isEmpty()) { heardAt = SystemClock.elapsedRealtime(); ask(q, agent(), false); }
        });
    }

    private void listen(int at, TextView heard, boolean self) {
        if (recognizer == null) recognizer = SpeechRecognizer.createOnDeviceSpeechRecognizer(this);
        heard.setText("Listening…");
        long[] endAt = {0};
        TextView stop = button("Type instead", false, v -> {
            recognizer.cancel();
            int now = clear(false);
            line("Ask " + WearApi.agentName(agent()), 14, th.ink);
            typed(now);
        });
        recognizer.setRecognitionListener(new RecognitionListener() {
            @Override public void onResults(Bundle r) {
                if (at != screen) return;
                String q = Talk.heard(r.getStringArrayList(SpeechRecognizer.RESULTS_RECOGNITION));
                if (q.isEmpty()) {
                    heard.setText(Talk.errorText(SpeechRecognizer.ERROR_NO_MATCH));
                    stop.setText("Try again");
                    stop.setOnClickListener(v -> talk());
                    return;
                }
                heardAt = SystemClock.elapsedRealtime();
                if (endAt[0] > 0) Log.i(LAT, "recognized ms=" + (heardAt - endAt[0]) + " after end of speech");
                if (WearRules.endsConversation(q)) {
                    endConversation("goodbye");
                    render();
                    return;
                }
                if (self && !WearRules.addressedToAither(q)) {
                    Log.i(LAT, "not addressed to Aither: dropped, conversation ended");
                    endConversation("side conversation");
                    render();
                    return;
                }
                ask(q, agent());
            }
            @Override public void onPartialResults(Bundle r) {
                String q = Talk.heard(r.getStringArrayList(SpeechRecognizer.RESULTS_RECOGNITION));
                if (!q.isEmpty() && at == screen) heard.setText(q);
            }
            @Override public void onError(int error) {
                if (at != screen) return;
                if (error == Talk.ERROR_LANGUAGE_UNAVAILABLE && Build.VERSION.SDK_INT >= 33) {
                    recognizer.triggerModelDownload(speechIntent()); // fetches the pack; sends nothing
                }
                heard.setText(Talk.errorText(error).replace("Tap the mic", "Tap Try again").replace("Tap Talk", "Tap Try again"));
                stop.setText("Try again");
                stop.setOnClickListener(v -> talk());
            }
            @Override public void onReadyForSpeech(Bundle p) {}
            @Override public void onBeginningOfSpeech() {}
            @Override public void onRmsChanged(float db) {}
            @Override public void onBufferReceived(byte[] buf) {}
            @Override public void onEndOfSpeech() {
                endAt[0] = SystemClock.elapsedRealtime();
                if (at == screen) heard.setTextColor(th.dim);
            }
            @Override public void onEvent(int type, Bundle p) {}
        });
        recognizer.startListening(speechIntent());
    }

    private Intent speechIntent() {
        Intent i = new Intent(RecognizerIntent.ACTION_RECOGNIZE_SPEECH);
        i.putExtra(RecognizerIntent.EXTRA_LANGUAGE_MODEL, RecognizerIntent.LANGUAGE_MODEL_FREE_FORM);
        i.putExtra(RecognizerIntent.EXTRA_LANGUAGE, Locale.getDefault().toLanguageTag());
        i.putExtra(RecognizerIntent.EXTRA_PREFER_OFFLINE, true);
        i.putExtra(RecognizerIntent.EXTRA_PARTIAL_RESULTS, true);
        return i;
    }

    /**
     * Ask {@code agentId} and stream the answer: text as it arrives, each finished sentence
     * spoken at once with its words lit as the voice reaches them.
     */
    private void ask(String q, String agentId) {
        ask(q, agentId, true);
    }

    /**
     * {@code listenAfter}: in a conversation, open the mic again once this answer has been
     * said (a typed question does not: the person chose not to speak).
     */
    private void ask(String q, String agentId, boolean listenAfter) {
        voice.stop();
        int at = clear(false);
        turn++;
        if (convo.isEmpty() && !primaryThreadId.isEmpty()) convo = primaryThreadId;
        String session = convo;
        inFlightPrompt = q;
        askInFlight = true;
        if (mesh != null && mesh.paired() && !primaryThreadId.isEmpty()) {
            final String sid = primaryThreadId;
            work(() -> mesh.postPresence(sid, true, true));
        }
        if (heardAt == 0) heardAt = SystemClock.elapsedRealtime();
        long t0 = heardAt;
        heardAt = 0;
        TextView who = line(WearApi.agentName(agentId), 11, th.accent);
        who.setTypeface(Typeface.create("monospace", Typeface.NORMAL));
        line(q, 13, th.dim);
        TextView answer = line("…", 15, th.ink);
        answer.setGravity(Gravity.START);
        // barge-in: a tap on the answer stops the voice and listens (same conversation)
        answer.setOnClickListener(v -> { if (!convo.isEmpty()) talk(true); });
        voiceOffNote("answer screen");
        WearFeed feed = new WearFeed();
        // the turn is over (and the voice may finish) at a closed stream or an ended segment
        // that does not promise more (WearRules.turnOver)
        boolean[] closed = {false}, segOpen = {false}, finished = {false};
        int[] segEnded = {0};
        Runnable maybeFinish = () -> {
            if (!finished[0] && WearRules.turnOver(closed[0], segEnded[0], segOpen[0], feed.text())) {
                finished[0] = true;
                voice.finish();
            }
        };
        boolean speaking = voice.on();
        // where the voice is: absolute characters in feed.text(), for this display generation
        int[] spokenTo = {0}, spokenGen = {0}, curStart = {0};
        long[] t = new long[5]; // first token, first sentence, first audio, last token, last audio
        Runnable paint = () -> answer.setText(highlight(feed.text(), speaking, spokenGen[0] == feed.gen(),
                curStart[0], spokenTo[0]));
        voice.begin(new WearVoice.Progress() {
            @Override public void speaking(WearFeed.Sentence s, int upTo) {
                onUi(at, () -> {
                    if (s.gen != feed.gen()) return;
                    spokenGen[0] = s.gen;
                    curStart[0] = s.start;
                    spokenTo[0] = s.start + upTo;
                    paint.run();
                });
            }
            boolean noted;
            @Override public void unavailable() {
                if (noted) return;
                noted = true;
                Log.w(LAT, "voice_unavailable ms=" + (SystemClock.elapsedRealtime() - t0));
                onUi(at, () -> col.addView(line("Voice unavailable right now", 12, th.accent)));
            }
            @Override public void started() {
                t[2] = SystemClock.elapsedRealtime();
                Log.i(LAT, "first_audio ms=" + (t[2] - t0) + " (after first sentence " + (t[1] > 0 ? t[2] - t[1] : -1) + ")");
            }
            @Override public void done() {
                t[4] = SystemClock.elapsedRealtime();
                Log.i(LAT, "last_audio ms=" + (t[4] - t0) + " (after last token " + (t[3] > 0 ? t[4] - t[3] : -1) + ")");
                lastAudioAt = t[4];
                onUi(at, () -> {
                    spokenTo[0] = feed.text().length();
                    spokenGen[0] = feed.gen();
                    paint.run();
                    lastAnswer = feed.text().trim();
                    if (!listenAfter || lastAnswer.isEmpty()) return;
                    nextTurn(at);
                });
            }
        });
        TextView[] after = new TextView[1];
        work(() -> {
            MeshRemote.IntentRoute intent = MeshRemote.routeIntent(q);
            String target = mesh.target();
            boolean useMesh = mesh.paired() && (!"cloud".equals(target) || intent.meshRelevant);
            if (useMesh) {
                String routeNode = !intent.node.isEmpty() ? intent.node
                        : ("cloud".equals(target) ? "auto" : target);
                WearMesh.Reply mr = mesh.chat(q, routeNode, speaking);
                if (mr.ok && !mr.reply.isEmpty()) {
                    if (at == screen) {
                        askInFlight = false;
                        inFlightPrompt = "";
                    }
                    onUi(at, () -> {
                        who.setText(MeshRemote.nodeLabel(mr.node)
                                + (mr.model.isEmpty() ? "" : " · " + mr.model));
                        List<WearFeed.Sentence> done = feed.last(mr.reply);
                        if (mr.audio != null && mr.audio.length > 32 && !done.isEmpty()) {
                            String txt = feed.text();
                            WearFeed.Sentence whole = new WearFeed.Sentence(
                                    0, txt.length(), feed.gen(), txt, Talk.spoken(txt));
                            voice.addPreRendered(whole, mr.audio);
                        } else {
                            voice.addAll(done);
                        }
                        paint.run();
                        closed[0] = true;
                        maybeFinish.run();
                        showAfter(at, after);
                    });
                    return;
                }
            }
            Log.i(LAT, "ask agent=" + agentId + " chars=" + q.length() + " turn=" + turn
                    + (session.isEmpty() ? "" : " (conversation)"));
            String[] err = {null};
            int code = api.stream(q, agentId, session, new WearApi.Stream() {
                @Override public void segment(String kind) {
                    onUi(at, () -> { segOpen[0] = true; voice.addAll(feed.segment(kind)); paint.run(); });
                }
                @Override public void token(String text) {
                    long now = SystemClock.elapsedRealtime();
                    if (t[0] == 0) { t[0] = now; Log.i(LAT, "first_token ms=" + (now - t0)); }
                    t[3] = now;
                    onUi(at, () -> {
                        List<WearFeed.Sentence> done = feed.token(text);
                        if (!done.isEmpty() && t[1] == 0) {
                            t[1] = SystemClock.elapsedRealtime();
                            Log.i(LAT, "first_sentence ms=" + (t[1] - t0));
                        }
                        voice.addAll(done);
                        paint.run();
                    });
                }
                @Override public void segmentEnd() {
                    onUi(at, () -> {
                        List<WearFeed.Sentence> done = feed.flush();
                        if (!done.isEmpty() && t[1] == 0) t[1] = SystemClock.elapsedRealtime();
                        voice.addAll(done);
                        paint.run();
                        segOpen[0] = false;
                        segEnded[0]++;
                        maybeFinish.run();
                        showAfter(at, after);
                    });
                }
                @Override public void answer(String text) {
                    onUi(at, () -> { voice.addAll(feed.last(text)); paint.run(); });
                }
                @Override public void error(String why) { err[0] = why; }
            }, () -> at == screen);
            Log.i(LAT, "stream_closed ms=" + (SystemClock.elapsedRealtime() - t0) + " code=" + code);
            if (at == screen) {
                askInFlight = false;
                inFlightPrompt = "";
            }
            onUi(at, () -> {
                voice.addAll(feed.flush());
                closed[0] = true;
                maybeFinish.run();
                if (feed.text().trim().isEmpty()) {
                    answer.setText(code == 401 ? "Signed out. Sign in again."
                            : code == 0 ? "No connection."
                            : code != 200 ? "Aither answered " + code + "."
                            : err[0] != null ? err[0] : "No answer came back.");
                    if (api.token().isEmpty()) { button("Sign in", true, v -> render()); return; }
                }
                showAfter(at, after);
            });
        });
    }

    /** The buttons under an answer, once (at the first segment end, or when the stream closes). */
    private void showAfter(int at, TextView[] after) {
        if (after[0] != null || at != screen) return;
        after[0] = button(convo.isEmpty() ? "Ask again" : "Talk", true, v -> talk(true));
        button("Done", false, v -> { endConversation("Done"); render(); });
        if (!convo.isEmpty()) {
            // continue this conversation on the phone, tablet or desktop: a notice to the
            // owner's own inbox; a tap there opens it (Veil AitherChat ?session=)
            final String sid = convo;
            final String last = lastAnswer;
            TextView[] hand = new TextView[1];
            hand[0] = button("Continue on phone", false, v -> {
                hand[0].setText("Sending…");
                new Thread(() -> {
                    int code = 0;
                    try {
                        org.json.JSONObject b = new org.json.JSONObject()
                                .put("kind", "notice").put("audience", "self")
                                .put("title", "Continue from your watch")
                                .put("body", ApprovalCard.clip(last.isEmpty() ? "Tap to pick up where you left off." : last, 200))
                                .put("url", "/?app=aitherchat&session=" + java.net.URLEncoder.encode(sid, "UTF-8"));
                        code = api.post("/api/push/notify", b, true, 15000).code;
                    } catch (Exception e) { code = 0; }
                    final int c = code;
                    Log.i(LAT, "handoff code=" + c);
                    runOnUiThread(() -> hand[0].setText(c == 201 || c == 200 ? "Sent to your phone" : "Could not send"));
                }, "wear-handoff").start();
            });
        }
    }

    // ------------------------------------------------------------------ sprite tamagotchi

    /** Round-watch Tamagotchi screen: animated Luminous Fairy with 4 radial vital arcs,
     *  tap-to-pet haptics, care actions, voice teaching, and Sprite chat (Aither-only STT/TTS). */
    private void spriteScreen(WearSprite initial, String banner) {
        int at = clear(false);
        if (initial == null) {
            label("Sprite");
            TextView loading = line("Waking your Sprite…", 13, th.dim);
            button("Back", false, v -> render());
            work(() -> {
                int[] st = {0};
                WearSprite sp = api.spriteStatus(st);
                onUi(at, () -> {
                    if (sp != null) {
                        spriteScreen(sp, banner);
                    } else if (st[0] == 404) {
                        loading.setText("Hatch your Sprite on your phone first.");
                    } else if (st[0] == 401) {
                        render();
                    } else {
                        loading.setText(st[0] == 0 ? "No connection." : "Couldn't reach Sprite (" + st[0] + ").");
                    }
                });
            });
            return;
        }

        final WearSprite[] cur = {initial};
        TextView title = line(initial.name, 16, th.ink);
        title.setTypeface(Typeface.create("sans-serif-medium", Typeface.NORMAL));
        TextView sub = line(initial.subtitle(), 11, th.accent);

        TextView msg = line(banner != null && !banner.isEmpty() ? banner : initial.lowestHint(), 12, th.dim);

        int dialSide = Math.min(Ui.dp(this, 164), Math.round(getResources().getDisplayMetrics().widthPixels * 0.70f));
        WearSpriteView[] dialHolder = new WearSpriteView[1];
        WearSpriteView dial = new WearSpriteView(this, initial, () -> {
            micOpenCue();
            if (cur[0].dormant) return;
            msg.setText("✦ " + cur[0].name + " fluttered happily!");
            work(() -> {
                int[] st = {0};
                WearSprite next = api.spriteCare("pet", st);
                if (next != null) {
                    onUi(at, () -> {
                        cur[0] = next;
                        dialHolder[0].update(next);
                        sub.setText(next.subtitle());
                    });
                }
            });
        });
        dialHolder[0] = dial;
        LinearLayout.LayoutParams dlp = new LinearLayout.LayoutParams(dialSide, dialSide);
        dlp.gravity = Gravity.CENTER_HORIZONTAL;
        dlp.topMargin = Ui.dp(this, 4);
        dlp.bottomMargin = Ui.dp(this, 4);
        col.addView(dial, dlp);

        TextView vitals = line(initial.vitalsLine(), 10, th.faint);
        vitals.setTypeface(Typeface.create("monospace", Typeface.NORMAL));
        line(initial.nextStageLabel() + " · " + initial.knowledgeCount + " / " + initial.nextStageTarget(), 10, th.dim);

        if (initial.dormant) {
            button(initial.wakeLabel(), true, v -> {
                micOpenCue();
                msg.setText("Waking " + cur[0].name + "…");
                work(() -> {
                    int[] st = {0};
                    WearSprite next = api.spriteRevive(st);
                    onUi(at, () -> {
                        if (next != null) spriteScreen(next, "✦ " + next.name + " woke up!");
                        else msg.setText(st[0] == 0 ? "No connection." : "Couldn't wake (" + st[0] + ").");
                    });
                });
            });
        } else {
            button("✦ Voice Teach", true, v -> spriteVoiceAction(cur[0], true));
            button("Talk to " + initial.name, false, v -> spriteVoiceAction(cur[0], false));

            label("Care");
            button("◎ Play", false, v -> spriteCareAction(at, cur, dial, sub, vitals, msg, "play", 0xFF34D399, "Played with "));
            button("✧ Clean", false, v -> spriteCareAction(at, cur, dial, sub, vitals, msg, "clean", 0xFF38BDF8, "Refreshed "));
            button("☾ Rest", false, v -> spriteCareAction(at, cur, dial, sub, vitals, msg, "rest", 0xFFA78BFA, "Rested "));
        }
        button("Refresh", false, v -> spriteScreen(null, null));
        button("Back", false, v -> render());
    }

    private void spriteCareAction(
            int at,
            WearSprite[] cur,
            WearSpriteView dial,
            TextView sub,
            TextView vitals,
            TextView msg,
            String action,
            int pulseColor,
            String verb) {
        micOpenCue();
        dial.pulse(pulseColor);
        msg.setText(verb + cur[0].name + "…");
        work(() -> {
            int[] st = {0};
            WearSprite next = api.spriteCare(action, st);
            onUi(at, () -> {
                if (next != null) {
                    cur[0] = next;
                    dial.update(next);
                    sub.setText(next.subtitle());
                    vitals.setText(next.vitalsLine());
                    msg.setText("✦ " + verb + next.name + "!");
                } else {
                    msg.setText(st[0] == 0 ? "No connection." : "Care failed (" + st[0] + ").");
                }
            });
        });
    }

    private void spriteVoiceAction(WearSprite sp, boolean teachMode) {
        if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
            requestPermissions(new String[]{Manifest.permission.RECORD_AUDIO}, ASK_MIC);
            return;
        }
        int at = clear(false);
        label(teachMode ? "Teach " + sp.name : "Talk to " + sp.name);
        TextView heard = line(teachMode ? "Speak a fact or concept…" : "Listening…", 13, th.accent);
        WearMic m = new WearMic(WearMicRules.NO_SPEECH_MS);
        this.mic = m;
        button("Tap to send now", false, v -> m.stop());
        button("Cancel", false, v -> { m.stop(); spriteScreen(sp, null); });
        work(() -> {
            String[] err = {null};
            String spoken = m.hear(api, new WearMic.Listener() {
                @Override public void level(float v) { /* steady */ }
                @Override public void sending() { onUi(at, () -> heard.setText("Hearing you…")); }
                @Override public void open() { onUi(at, WearActivity.this::micOpenCue); }
            }, err);
            if (WearActivity.this.mic == m) WearActivity.this.mic = null;
            if (spoken == null || spoken.trim().isEmpty()) {
                onUi(at, () -> spriteScreen(sp, err[0] != null ? err[0] : "Didn't catch that."));
                return;
            }
            String text = spoken.trim();
            if (teachMode) {
                onUi(at, () -> heard.setText("Teaching: " + ApprovalCard.clip(text, 64)));
                String title = ApprovalCard.clip(text, 48);
                WearApi.Resp r = api.spriteTeach(title, text);
                WearSprite next = api.spriteStatus(new int[1]);
                onUi(at, () -> spriteScreen(next != null ? next : sp,
                        r.code == 200 || r.code == 201
                                ? "✦ Taught " + sp.name + ": " + ApprovalCard.clip(title, 36)
                                : "Couldn't store (" + r.code + ")."));
            } else {
                onUi(at, () -> heard.setText("Asking " + sp.name + "…"));
                WearApi.Resp r = api.spriteTalk(text);
                String reply = r.json != null ? r.json.optString("reply", "") : "";
                WearSprite next = r.json != null && r.json.optJSONObject("sprite") != null
                        ? WearApi.parseSprite(r.json.optJSONObject("sprite"))
                        : sp;
                onUi(at, () -> {
                    if (!reply.isEmpty() && voice.on()) {
                        WearFeed f = new WearFeed();
                        f.segment("initial");
                        voice.addAll(f.last(reply));
                        voice.addAll(f.flush());
                    }
                    spriteScreen(next != null ? next : sp,
                            !reply.isEmpty() ? reply : "Couldn't reach " + sp.name + " (" + r.code + ").");
                });
            }
        });
    }

    /**
     * The answer as shown: what the voice has said in full ink, the word being said in the
     * accent, what is still to come dimmed. Without speech, all of it in full ink.
     */
    private CharSequence highlight(String text, boolean speaking, boolean sameGen, int wordFrom, int upTo) {
        SpannableStringBuilder b = new SpannableStringBuilder(text);
        if (!speaking || text.isEmpty()) return b;
        int said = sameGen ? Math.min(upTo, text.length()) : 0;
        if (said < text.length()) {
            b.setSpan(new ForegroundColorSpan(th.dim), said, text.length(), Spanned.SPAN_EXCLUSIVE_EXCLUSIVE);
        }
        if (said > 0 && said < text.length()) {
            int w = said;
            while (w > Math.max(0, wordFrom) && !Character.isWhitespace(text.charAt(w - 1))) w--;
            if (w < said) {
                b.setSpan(new ForegroundColorSpan(th.onAccent), w, said, Spanned.SPAN_EXCLUSIVE_EXCLUSIVE);
                b.setSpan(new BackgroundColorSpan(th.accent), w, said, Spanned.SPAN_EXCLUSIVE_EXCLUSIVE);
            }
        }
        return b;
    }
}
