package com.aitherium.aither;

import android.Manifest;
import android.app.Activity;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.content.res.ColorStateList;
import android.graphics.Typeface;
import android.media.AudioFormat;
import android.media.AudioRecord;
import android.media.MediaRecorder;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.speech.RecognitionListener;
import android.speech.RecognizerIntent;
import android.speech.SpeechRecognizer;
import android.view.Gravity;
import android.view.View;
import android.view.inputmethod.EditorInfo;
import android.widget.Button;
import android.widget.CheckBox;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;
import java.util.Locale;

/**
 * Aither as the phone's assistant: what long-press power (or the assistant gesture) opens
 * once the owner makes Aither the assistant in Android's own role dialog. Ask in words, typed
 * or spoken; an on-device agent answers with the model on this phone and the tools the owner
 * allowed, and reads the answer aloud. Voice never leaves the phone (Talk says how).
 */
public class AssistActivity extends Activity {
    private static final int ASK_MIC = 3;
    private static final int ASK_OMNI_MIC = 4;
    /**
     * A question handed over by AitherFunctionService (Gemini's askAither), asked on open.
     * Held in this process, not in an intent extra: this activity is exported (the ASSIST
     * role), and another app must not be able to start it asking something.
     */
    private static String handed = "";
    private static long handedAt;

    static synchronized void hand(String question) {
        handed = question;
        handedAt = System.currentTimeMillis();
        handedDraft = false;
    }

    /** Text shared from another app (ShareActivity): shown in the box, never asked on its own. */
    static synchronized void handDraft(String text) {
        handed = text;
        handedAt = System.currentTimeMillis();
        handedDraft = true;
    }

    private static boolean handedDraft;
    private static long voiceRequestedAt;

    /** Process-internal 1-tap voice start (from UprizeActivity radial center hub). */
    static synchronized void requestVoiceStart() {
        voiceRequestedAt = System.currentTimeMillis();
    }

    private static synchronized boolean takeVoiceRequest() {
        boolean ok = System.currentTimeMillis() - voiceRequestedAt < 10_000L;
        voiceRequestedAt = 0L;
        return ok;
    }

    private static synchronized String takeHanded() {
        String q = System.currentTimeMillis() - handedAt < 30_000L ? handed : "";
        handed = "";
        return q;
    }
    private static final String HINT = "What's on my calendar this week?";
    private final Handler main = new Handler(Looper.getMainLooper());
    private TextView log;
    private EditText input;
    private Button send;
    private Button mic;
    private Button omniBtn;
    private CheckBox speak;
    private volatile boolean busy;
    private boolean listening;
    private volatile boolean omniActive;
    private volatile OmniDuplex.Session omniSession;
    private volatile AudioRecord omniRec;
    private String lastNitrousSid = "";
    private String lastNitrousResumeTok = "";
    /** On screen: an answer that lands after the person left is shown, not spoken. */
    private boolean resumed;
    private String lastAnswer = "";
    /** The Aither page under the assistant when it opened, if any: its WebMCP tools. */
    private PageTools page;
    private Config cfg;
    /** Made on the first Talk tap (after the microphone is granted), on-device only. */
    private SpeechRecognizer recognizer;
    /** Aither's own voice, never the phone's built-in TTS (owner: "NO FALLBACKS"). */
    private AitherSay voice;
    private MeshClient mesh;
    private LinearLayout chipBar;
    private TextView targetBar;
    private TextView pillBar;
    private volatile String primaryThreadId = "";
    private volatile long primaryThreadSeq = 0L;
    private volatile String activeSpeakerMode = "";
    private volatile String activeSpeakerDeviceId = "";
    private volatile String inFlightPrompt = "";
    private volatile java.util.concurrent.atomic.AtomicBoolean activeSseFlag;
    private final java.util.concurrent.atomic.AtomicInteger sseGen = new java.util.concurrent.atomic.AtomicInteger(0);
    private volatile Thread sseThread;

    @Override
    protected void onCreate(Bundle b) {
        super.onCreate(b);
        page = PageTools.onScreen(this); // now: the app's frame is paused under us, not yet stopped
        cfg = new Config(this);
        int pad = Ui.dp(this, 16);
        LinearLayout screen = new LinearLayout(this);
        screen.setOrientation(LinearLayout.VERTICAL);
        screen.setBackgroundColor(Ui.BG);
        LinearLayout bar = Ui.bar(this);
        bar.addView(Ui.icon(this, R.drawable.ic_nav_back, "Back", v -> finish()));
        TextView title = Ui.barTitle(this);
        title.setText("Ask Aither");
        bar.addView(title);
        screen.addView(bar);
        screen.addView(Ui.rule(this));

        LinearLayout col = new LinearLayout(this);
        col.setOrientation(LinearLayout.VERTICAL);
        col.setBackgroundColor(Ui.BG);
        col.setPadding(pad, pad / 2, pad, pad);
        mesh = new MeshClient(this);
        if (mesh.allowed()) {
            chipBar = new LinearLayout(this);
            chipBar.setOrientation(LinearLayout.HORIZONTAL);
            chipBar.setPadding(0, pad / 3, 0, 0);
            rebuildTargetChips();
            col.addView(chipBar);
            targetBar = new TextView(this);
            targetBar.setTextSize(12);
            targetBar.setTextColor(Ui.FAINT);
            targetBar.setPadding(0, pad / 3, 0, 0);
            refreshTargetBar();
            col.addView(targetBar);
            pillBar = new TextView(this);
            pillBar.setTextSize(12);
            pillBar.setTextColor(Ui.ACCENT);
            pillBar.setPadding(Ui.dp(this, 8), Ui.dp(this, 4), Ui.dp(this, 8), Ui.dp(this, 4));
            pillBar.setBackground(Ui.round(this, Ui.CARD, Ui.RADIUS_SM, Ui.LINE));
            pillBar.setVisibility(View.GONE);
            LinearLayout.LayoutParams pillLp = new LinearLayout.LayoutParams(
                    LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT);
            pillLp.topMargin = Ui.dp(this, 4);
            col.addView(pillBar, pillLp);
        }
        log = new TextView(this);
        log.setTextSize(16);
        log.setTextColor(Ui.INK);
        log.setPadding(0, pad, 0, pad);
        ScrollView scroll = new ScrollView(this);
        scroll.addView(log);
        col.addView(scroll, new LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, 0, 1f));
        LinearLayout row = new LinearLayout(this);
        row.setGravity(Gravity.CENTER_VERTICAL);
        row.setPadding(0, Ui.dp(this, 4), 0, Ui.dp(this, 6));
        input = new EditText(this);
        input.setHint(HINT);
        input.setTextColor(Ui.INK);
        input.setHintTextColor(Ui.FAINT);
        input.setBackground(Ui.round(this, Ui.RAISED, Ui.RADIUS_SM, Ui.LINE));
        input.setPadding(Ui.dp(this, 12), Ui.dp(this, 10), Ui.dp(this, 12), Ui.dp(this, 10));
        input.setImeOptions(EditorInfo.IME_ACTION_SEND);
        input.setSingleLine(true);
        input.setOnEditorActionListener((v, id, e) -> {
            ask();
            return true;
        });
        row.addView(input, new LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f));
        // push to talk: tap, speak, and it asks when you stop (tap again to stop early)
        mic = new Button(this);
        mic.setText("Talk");
        mic.setAllCaps(false);
        mic.setTextColor(Ui.INK);
        mic.setBackground(Ui.round(this, Ui.RAISED, Ui.RADIUS_SM, Ui.LINE));
        mic.setMinimumHeight(0);
        mic.setMinHeight(0);
        mic.setPadding(Ui.dp(this, 12), Ui.dp(this, 10), Ui.dp(this, 12), Ui.dp(this, 10));
        mic.setContentDescription("Talk to Aither");
        mic.setOnClickListener(v -> talk());
        if (!onDeviceListening()) mic.setVisibility(View.GONE); // no on-device recognizer: type
        LinearLayout.LayoutParams micLp = new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.WRAP_CONTENT, LinearLayout.LayoutParams.WRAP_CONTENT);
        micLp.leftMargin = Ui.dp(this, 6);
        row.addView(mic, micLp);
        send = new Button(this);
        send.setText("Ask");
        send.setAllCaps(false);
        send.setTextColor(Ui.BG);
        send.setTypeface(Typeface.create("sans-serif-medium", Typeface.BOLD));
        send.setBackground(Ui.round(this, Ui.ACCENT, Ui.RADIUS_SM, 0));
        send.setMinimumHeight(0);
        send.setMinHeight(0);
        send.setPadding(Ui.dp(this, 14), Ui.dp(this, 10), Ui.dp(this, 14), Ui.dp(this, 10));
        send.setOnClickListener(v -> ask());
        LinearLayout.LayoutParams sendLp = new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.WRAP_CONTENT, LinearLayout.LayoutParams.WRAP_CONTENT);
        sendLp.leftMargin = Ui.dp(this, 6);
        row.addView(send, sendLp);
        col.addView(row);
        speak = new CheckBox(this);
        speak.setText("Speak answers");
        speak.setTextColor(Ui.DIM);
        speak.setButtonTintList(ColorStateList.valueOf(Ui.ACCENT));
        speak.setChecked(cfg.assistSpeak());
        speak.setOnCheckedChangeListener((v, on) -> {
            cfg.set(Talk.PREF_SPEAK, on);
            if (!on && voice != null) voice.stop();
        });
        col.addView(speak);
        if (mesh != null && mesh.allowed()) {
            omniBtn = new Button(this);
            omniBtn.setText("⚡ Nitrous Rant: OFF");
            omniBtn.setAllCaps(false);
            omniBtn.setTextColor(Ui.ACCENT);
            omniBtn.setBackground(Ui.round(this, Ui.CARD, Ui.RADIUS_SM, Ui.LINE));
            omniBtn.setMinimumHeight(0);
            omniBtn.setMinHeight(0);
            omniBtn.setPadding(Ui.dp(this, 12), Ui.dp(this, 10), Ui.dp(this, 12), Ui.dp(this, 10));
            omniBtn.setOnClickListener(v -> toggleOmniRant());
            LinearLayout.LayoutParams omniLp = new LinearLayout.LayoutParams(
                    LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT);
            omniLp.topMargin = Ui.dp(this, 6);
            col.addView(omniBtn, omniLp);
        }
        Button picture = new Button(this); // "what's in this picture?" (DescribeActivity)
        picture.setText("Ask about a picture");
        picture.setAllCaps(false);
        picture.setTextColor(Ui.INK);
        picture.setBackground(Ui.round(this, Ui.CARD, Ui.RADIUS_SM, Ui.LINE));
        picture.setMinimumHeight(0);
        picture.setMinHeight(0);
        picture.setPadding(Ui.dp(this, 12), Ui.dp(this, 10), Ui.dp(this, 12), Ui.dp(this, 10));
        picture.setOnClickListener(v -> startActivity(new Intent(this, DescribeActivity.class)));
        LinearLayout.LayoutParams picLp = new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT);
        picLp.topMargin = Ui.dp(this, 6);
        col.addView(picture, picLp);
        Button report = new Button(this); // flag an answer (Google Play's generative-AI policy)
        report.setText("Report an answer");
        report.setAllCaps(false);
        report.setTextColor(Ui.DIM);
        report.setBackground(Ui.round(this, Ui.CARD, Ui.RADIUS_SM, Ui.LINE));
        report.setMinimumHeight(0);
        report.setMinHeight(0);
        report.setPadding(Ui.dp(this, 12), Ui.dp(this, 10), Ui.dp(this, 12), Ui.dp(this, 10));
        report.setOnClickListener(v -> Report.open(this, lastAnswer, "Ask Aither"));
        LinearLayout.LayoutParams repLp = new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT);
        repLp.topMargin = Ui.dp(this, 6);
        col.addView(report, repLp);
        screen.addView(col, new LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, 0, 1f));
        setContentView(screen);
        Edge.fit(screen);
        String blocked = cfg.localAiBlocked();
        if (!blocked.isEmpty()) {
            log.setText("The assistant is off: " + blocked + ".");
            input.setEnabled(false);
            send.setEnabled(false);
            mic.setVisibility(View.GONE);
            speak.setVisibility(View.GONE);
            return;
        }
        if (cfg.llmEnabled()) {
            startForegroundService(new Intent(this, LlmService.class));
        } else {
            log.setText("Turn on \"Run Bonsai 1.7B here\" in Aither on this phone first.");
        }
        voice = new AitherSay(this);
        offerNano(col);
        askHanded();
        if (takeVoiceRequest()) main.post(this::talk);
    }

    @Override
    protected void onNewIntent(Intent i) { // singleTask: already open when Gemini hands one over
        super.onNewIntent(i);
        setIntent(i);
        if (input != null && input.isEnabled()) {
            askHanded();
            if (takeVoiceRequest()) main.post(this::talk);
        }
    }

    private void askHanded() {
        boolean draft;
        synchronized (AssistActivity.class) { draft = handedDraft; }
        String asked = takeHanded();
        if (asked.isEmpty() || busy) return;
        input.setText(asked);
        if (draft) { // shared from another app: the person reads it and taps Send
            input.setSelection(input.getText().length());
            input.requestFocus();
            return;
        }
        main.post(this::ask); // after onResume, so the turn counts as on screen
    }

    /**
     * Gemini Nano, when this build carries it (GeminiNano): the owner's switch once the phone
     * has it, or a one-time offer to download it. AICore fetches the model from Google; the
     * owner's questions are never part of that.
     */
    private void offerNano(LinearLayout col) {
        // Opt-in only: the owner turns it on in Settings (with the ML Kit disclosure) first.
        if (GeminiNano.engine(this) == null || !cfg.nanoPreferred() || !cfg.localAiBlocked().isEmpty()) return;
        CheckBox use = new CheckBox(this);
        use.setText("Use Gemini Nano for short questions");
        use.setTextColor(Ui.DIM);
        use.setButtonTintList(ColorStateList.valueOf(Ui.ACCENT));
        use.setChecked(cfg.nanoPreferred());
        use.setOnCheckedChangeListener((v, on) -> cfg.set("nano_preferred", on));
        use.setVisibility(View.GONE);
        col.addView(use);
        LinearLayout offer = new LinearLayout(this);
        offer.setVisibility(View.GONE);
        offer.setPadding(0, Ui.dp(this, 6), 0, 0);
        Button get = new Button(this);
        get.setText("Get Gemini Nano");
        get.setAllCaps(false);
        get.setTextColor(Ui.BG);
        get.setBackground(Ui.round(this, Ui.ACCENT, Ui.RADIUS_SM, 0));
        get.setMinimumHeight(0);
        get.setMinHeight(0);
        get.setPadding(Ui.dp(this, 12), Ui.dp(this, 8), Ui.dp(this, 12), Ui.dp(this, 8));
        Button no = new Button(this);
        no.setText("Not now");
        no.setAllCaps(false);
        no.setTextColor(Ui.DIM);
        no.setBackground(Ui.round(this, Ui.RAISED, Ui.RADIUS_SM, Ui.LINE));
        no.setMinimumHeight(0);
        no.setMinHeight(0);
        no.setPadding(Ui.dp(this, 12), Ui.dp(this, 8), Ui.dp(this, 12), Ui.dp(this, 8));
        offer.addView(get);
        LinearLayout.LayoutParams noLp = new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.WRAP_CONTENT, LinearLayout.LayoutParams.WRAP_CONTENT);
        noLp.leftMargin = Ui.dp(this, 8);
        offer.addView(no, noLp);
        col.addView(offer);
        no.setOnClickListener(v -> {
            cfg.set("nano_declined", true);
            offer.setVisibility(View.GONE);
        });
        get.setOnClickListener(v -> {
            get.setEnabled(false);
            note("Downloading Gemini Nano through Android (AICore). Nothing you ask is sent.");
            GeminiNano.engine(this).download(new GeminiNano.Progress() {
                @Override public void bytes(long done) {}
                @Override public void done() {
                    GeminiNano.forgetStatus();
                    main.post(() -> {
                        offer.setVisibility(View.GONE);
                        use.setVisibility(View.VISIBLE);
                        note("Gemini Nano is ready on this phone.");
                    });
                }
                @Override public void failed(int code) {
                    main.post(() -> {
                        get.setEnabled(true);
                        note("The Gemini Nano download did not finish (code " + code + ").");
                    });
                }
            });
        });
        new Thread(() -> {
            int s = GeminiNano.status(this);
            main.post(() -> {
                if (isDestroyed()) return;
                use.setVisibility(s == NanoRoute.UNAVAILABLE ? View.GONE : View.VISIBLE);
                boolean ask = NanoRoute.offerDownload(cfg.localAiBlocked(), s, cfg.nanoDeclined());
                offer.setVisibility(ask ? View.VISIBLE : View.GONE);
            });
        }, "aither-nano-status").start();
    }

    private boolean onDeviceListening() {
        return Talk.canListen(Build.VERSION.SDK_INT,
                Build.VERSION.SDK_INT >= 31 && SpeechRecognizer.isOnDeviceRecognitionAvailable(this));
    }

    private void rebuildTargetChips() {
        if (chipBar == null || mesh == null) return;
        chipBar.removeAllViews();
        java.util.List<String[]> picks = new java.util.ArrayList<>();
        picks.add(new String[] {"phone", "Phone"});
        picks.add(new String[] {"auto", "Auto"});
        int addedPeers = 0;
        for (MeshClient.NodeInfo n : mesh.cachedNodes()) {
            if (!n.online || !MeshRemote.validNode(n.id)) continue;
            if (addedPeers >= 2) break;
            String shortName = n.name.length() > 10 ? n.name.substring(0, 10) : n.name;
            picks.add(new String[] {n.id, shortName});
            addedPeers++;
        }
        if (addedPeers == 0) {
            picks.add(new String[] {"cloud", "Cloud"});
        }
        String cur = mesh.target();
        for (String[] pk : picks) {
            Button chip = new Button(this);
            chip.setText(pk[1]);
            chip.setTextSize(12);
            chip.setAllCaps(false);
            boolean active = pk[0].equals(cur);
            chip.setTextColor(active ? Ui.ACCENT : Ui.INK);
            chip.setBackground(Ui.round(this, Ui.RAISED, Ui.RADIUS_SM, active ? Ui.ACCENT : Ui.LINE));
            chip.setMinimumHeight(0);
            chip.setMinHeight(0);
            chip.setPadding(Ui.dp(this, 6), Ui.dp(this, 8), Ui.dp(this, 6), Ui.dp(this, 8));
            chip.setOnClickListener(v -> {
                mesh.setTarget(pk[0]);
                rebuildTargetChips();
                refreshTargetBar();
            });
            LinearLayout.LayoutParams cLp = new LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f);
            cLp.rightMargin = Ui.dp(this, 6);
            chipBar.addView(chip, cLp);
        }
        Button cfgBtn = new Button(this);
        cfgBtn.setText("Nodes");
        cfgBtn.setTextSize(12);
        cfgBtn.setAllCaps(false);
        cfgBtn.setTextColor(Ui.ACCENT);
        cfgBtn.setBackground(Ui.round(this, Ui.RAISED, Ui.RADIUS_SM, Ui.LINE));
        cfgBtn.setMinimumHeight(0);
        cfgBtn.setMinHeight(0);
        cfgBtn.setPadding(Ui.dp(this, 10), Ui.dp(this, 8), Ui.dp(this, 10), Ui.dp(this, 8));
        cfgBtn.setOnClickListener(v -> startActivity(new Intent(this, MeshActivity.class)));
        chipBar.addView(cfgBtn);
    }

    private void refreshLiveNodes() {
        if (mesh == null || !mesh.paired()) return;
        new Thread(() -> {
            mesh.fetchNodes(null, false);
            main.post(() -> {
                if (isDestroyed()) return;
                rebuildTargetChips();
                refreshTargetBar();
            });
        }, "aither-assist-nodes").start();
    }

    private void refreshTargetBar() {
        if (targetBar == null || mesh == null) return;
        String t = mesh.target();
        MeshRemote.TargetResolution tr = MeshRemote.resolveTarget(t, "", mesh.cachedPeerSummaries());
        String label = "Target: " + MeshRemote.nodeLabel(tr.target);
        if (tr.rerouted && !tr.reason.isEmpty()) label += " (" + tr.reason + ")";
        else if (!"phone".equals(t) && !mesh.paired()) label += " (tap Nodes to pair AitherMesh)";
        targetBar.setText(label);
    }

    private void say(String answer) {
        if (voice == null || !resumed || !speak.isChecked()) return;
        String s = Talk.spoken(answer);
        if (!s.isEmpty()) voice.speak(s, () -> main.post(() ->
                log.append(" (Aither's voice is unavailable right now.)")));
    }

    /** The Talk button. The microphone is asked for here, on the first tap, never before. */
    private void talk() {
        if (voice != null) voice.stop();
        if (!cfg.localAiBlocked().isEmpty()) { // became a child's phone while this stayed open
            mic.setVisibility(View.GONE);
            speak.setVisibility(View.GONE);
            return;
        }
        if (listening) {
            if (recognizer != null) recognizer.stopListening(); // what was said so far still asks
            return;
        }
        if (busy) return;
        if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
            askMicPermission(ASK_MIC);
            return;
        }
        listen();
    }

    private void askMicPermission(int code) {
        requestPermissions(new String[] {Manifest.permission.RECORD_AUDIO}, code);
    }

    @Override
    public void onRequestPermissionsResult(int code, String[] perms, int[] results) {
        super.onRequestPermissionsResult(code, perms, results);
        if (code == ASK_OMNI_MIC) {
            if (results.length > 0 && results[0] == PackageManager.PERMISSION_GRANTED) {
                startOmniRant();
            } else {
                note("Omni Rant needs microphone permission.");
            }
            return;
        }
        if (code != ASK_MIC) return;
        if (results.length > 0 && results[0] == PackageManager.PERMISSION_GRANTED) {
            listen();
        } else {
            note("Without the microphone you can still type your question.");
        }
    }

    private void toggleOmniRant() {
        if (omniActive) {
            stopOmniRant();
            return;
        }
        if (mesh == null || !mesh.directPaired()) {
            note("Pair your AitherMesh hub token in Nodes first to stream Omni Rant to awzeal-core.");
            return;
        }
        if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
            askMicPermission(ASK_OMNI_MIC);
            return;
        }
        startOmniRant();
    }

    private void startOmniRant() {
        stopOmniRant();
        if (voice != null) voice.stop();
        if (listening && recognizer != null) {
            recognizer.cancel();
            doneListening();
        }
        omniActive = true;
        if (omniBtn != null) omniBtn.setText("⚡ Nitrous Rant: CONNECTING…");
        new Thread(() -> {
            try {
                OmniDuplex.Session sess = mesh.openOmniDuplex(new OmniDuplex.Listener() {
                    @Override public void onReady(String sessionId, boolean omniMode) {
                        main.post(() -> {
                            if (omniBtn != null && omniActive) omniBtn.setText("⚡ Nitrous Rant: LIVE (tap to stop)");
                            note("⚡ awzeal-nitrous live (" + sessionId + ") — rant freely, Aither listens & probes in parallel.");
                        });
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
                    @Override public void onResumed(String sessionId) {
                        main.post(() -> {
                            if (targetBar != null) targetBar.setText("↻ Resumed session " + sessionId);
                        });
                    }
                    @Override public void onProbeAck(String tool, String summary) {
                        main.post(() -> {
                            if (targetBar != null) targetBar.setText("⚡ P2 " + tool + ": " + summary);
                        });
                    }
                    @Override public void onApprovalRequired(String text) {
                        main.post(() -> note("⚠ Tier-2 action held for your explicit approval: " + text));
                    }
                    @Override public void onTruthGated(String text) {
                        main.post(() -> { if (targetBar != null) targetBar.setText("🛡 Truth-gated pending receipt"); });
                    }
                    @Override public void onPartial(String text) {
                        if (text == null || text.isEmpty()) return;
                        main.post(() -> { if (targetBar != null) targetBar.setText("🎙 " + text); });
                    }
                    @Override public void onFinal(String text) {
                        if (text == null || text.isEmpty()) return;
                        inFlightPrompt = text;
                        main.post(() -> note("You: " + text));
                        if (mesh != null && !primaryThreadId.isEmpty()) {
                            new Thread(() -> mesh.appendTurn(primaryThreadId, text, "", "voice", "android-omni"), "aither-omni-sync").start();
                        }
                    }
                    @Override public void onBackchannel(String phrase, byte[] wav, boolean cached) {
                        main.post(() -> {
                            if (targetBar != null && phrase != null && !phrase.isEmpty()) {
                                targetBar.setText("👂 Aither: " + phrase);
                            }
                            if (resumed && speak.isChecked() && voice != null && wav != null && wav.length > 32) {
                                voice.enqueueAudio(wav, 0.72f);
                            }
                        });
                    }
                    @Override public void onTtsChunk(String text, byte[] wav) {
                        inFlightPrompt = "";
                        main.post(() -> {
                            if (text != null && !text.isEmpty()) {
                                lastAnswer = text;
                                note("Aither: " + text);
                            }
                            if (resumed && speak.isChecked() && voice != null && wav != null && wav.length > 32) {
                                voice.enqueueAudio(wav, 1.0f);
                            }
                        });
                        if (text != null && !text.isEmpty() && mesh != null && !primaryThreadId.isEmpty()) {
                            new Thread(() -> mesh.appendTurn(primaryThreadId, "", text, "voice", "android-omni"), "aither-omni-sync").start();
                        }
                    }
                    @Override public void onSelfCorrection(String text) {
                        main.post(() -> {
                            if (targetBar != null) targetBar.setText("↻ self-correcting…");
                            if (text != null && !text.isEmpty()) note("Aither (corrected): " + text);
                        });
                    }
                    @Override public void onError(String message) {
                        main.post(() -> {
                            note("Omni Rant error: " + message);
                            stopOmniRant();
                        });
                    }
                    @Override public void onClosed() {
                        main.post(() -> { if (omniActive) stopOmniRant(); });
                    }
                });
                omniSession = sess;
                int minBuf = AudioRecord.getMinBufferSize(16000, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT);
                int bufBytes = Math.max(minBuf, 4096);
                AudioRecord rec = new AudioRecord(
                        MediaRecorder.AudioSource.VOICE_COMMUNICATION,
                        16000, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT, bufBytes);
                if (rec.getState() != AudioRecord.STATE_INITIALIZED) {
                    rec.release();
                    throw new java.io.IOException("microphone init failed");
                }
                omniRec = rec;
                rec.startRecording();
                byte[] chunk = new byte[1024]; // 32ms @ 16kHz PCM16
                while (omniActive && sess.isOpen()) {
                    int n = rec.read(chunk, 0, chunk.length);
                    if (n > 0) {
                        byte[] frame = (n == chunk.length) ? chunk : java.util.Arrays.copyOf(chunk, n);
                        sess.sendAudioPcm16(frame);
                    } else if (n < 0) {
                        break;
                    }
                }
            } catch (Exception e) {
                main.post(() -> {
                    if (omniActive) note("Omni Rant failed: " + (e.getMessage() != null ? e.getMessage() : e.getClass().getSimpleName()));
                    stopOmniRant();
                });
            }
        }, "aither-omni-mic").start();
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
        if (omniBtn != null) omniBtn.setText("⚡ Nitrous Rant: OFF");
        refreshTargetBar();
    }

    private Intent speechIntent() {
        Intent i = new Intent(RecognizerIntent.ACTION_RECOGNIZE_SPEECH);
        i.putExtra(RecognizerIntent.EXTRA_LANGUAGE_MODEL, RecognizerIntent.LANGUAGE_MODEL_FREE_FORM);
        i.putExtra(RecognizerIntent.EXTRA_LANGUAGE, Locale.getDefault().toLanguageTag());
        i.putExtra(RecognizerIntent.EXTRA_PREFER_OFFLINE, true); // the recognizer is on-device anyway
        i.putExtra(RecognizerIntent.EXTRA_PARTIAL_RESULTS, true);
        return i;
    }

    private void listen() {
        if (!onDeviceListening()) { // never the default recognizer: it may upload the audio
            mic.setVisibility(View.GONE);
            return;
        }
        if (recognizer == null) {
            recognizer = SpeechRecognizer.createOnDeviceSpeechRecognizer(this);
            recognizer.setRecognitionListener(new Heard());
        }
        listening = true;
        if (mesh != null && mesh.paired() && !primaryThreadId.isEmpty()) {
            new Thread(() -> mesh.postPresence(primaryThreadId, true, true, true), "aither-pres-mic").start();
        }
        mic.setText("Stop");
        input.setText("");
        input.setHint("Listening…");
        recognizer.startListening(speechIntent());
    }

    private void doneListening() {
        listening = false;
        mic.setText("Talk");
        input.setHint(HINT);
    }

    private void note(String s) {
        log.append((log.length() > 0 ? "\n\n" : "") + s);
    }

    /** The recognizer's callbacks (main thread): words as they come, then ask with the last. */
    private final class Heard implements RecognitionListener {
        @Override public void onResults(Bundle r) {
            doneListening();
            String q = Talk.heard(r.getStringArrayList(SpeechRecognizer.RESULTS_RECOGNITION));
            if (q.isEmpty()) {
                note(Talk.errorText(SpeechRecognizer.ERROR_NO_MATCH));
                return;
            }
            input.setText(q);
            ask();
        }
        @Override public void onPartialResults(Bundle r) {
            String q = Talk.heard(r.getStringArrayList(SpeechRecognizer.RESULTS_RECOGNITION));
            if (!q.isEmpty()) input.setText(q);
        }
        @Override public void onError(int error) {
            doneListening();
            if (error == Talk.ERROR_LANGUAGE_UNAVAILABLE && Build.VERSION.SDK_INT >= 33 && recognizer != null) {
                recognizer.triggerModelDownload(speechIntent()); // fetches the speech pack; sends nothing
            }
            note(Talk.errorText(error));
        }
        @Override public void onReadyForSpeech(Bundle p) {}
        @Override public void onBeginningOfSpeech() {}
        @Override public void onRmsChanged(float db) {}
        @Override public void onBufferReceived(byte[] buf) {}
        @Override public void onEndOfSpeech() {}
        @Override public void onEvent(int type, Bundle p) {}
    }

    private void ask() {
        String q = input.getText().toString().trim();
        if (q.isEmpty()) return;
        // Back-to-back non-blocking errand queue while an earlier turn is still answering
        if (busy) {
            if (mesh != null && mesh.paired()) {
                input.setText("");
                note("You (queued): " + q);
                String targetNode = mesh.target();
                new Thread(() -> mesh.detachErrand(primaryThreadId, q, "phone".equals(targetNode) ? "auto" : targetNode, "text"), "aither-errand").start();
                if (pillBar != null) {
                    pillBar.setText("⚡ Queued background task…");
                    pillBar.setVisibility(View.VISIBLE);
                }
            }
            return;
        }
        inFlightPrompt = q;
        if (listening) { // typed and sent mid-listen: the typed question wins, the mic stops
            if (recognizer != null) recognizer.cancel();
            doneListening();
        }
        busy = true;
        send.setEnabled(false);
        mic.setEnabled(false);
        input.setText("");
        log.append((log.length() > 0 ? "\n\n" : "") + "You: " + q + "\n");
        // the answer line starts here: Nano's stream rewrites it, the final answer replaces it
        CharSequence before = log.getText().toString();
        log.append("…");
        StringBuilder streamed = new StringBuilder();
        boolean foreground = resumed;
        boolean wantSpeak = speak.isChecked();
        new Thread(() -> {
            MeshRemote.IntentRoute intent = MeshRemote.routeIntent(q);
            String target = mesh != null && mesh.allowed() ? mesh.target() : "phone";
            boolean useMesh = mesh != null && mesh.paired()
                    && (!"phone".equals(target) || intent.meshRelevant);
            if (useMesh) {
                String routeNode = !intent.node.isEmpty() ? intent.node
                        : ("phone".equals(target) ? "auto" : target);
                if (!intent.posture.isEmpty()) {
                    MeshClient.PostureResult pr = mesh.setPosture(intent.posture, routeNode);
                    String replyText = pr.ok
                            ? ("Switched " + MeshRemote.nodeLabel(pr.node) + " to " + MeshRemote.postureLabel(pr.posture) + ": " + pr.detail)
                            : ("Could not switch posture (" + pr.detail + ").");
                    main.post(() -> {
                        lastAnswer = "Q: " + q + "\nA: " + replyText;
                        inFlightPrompt = "";
                        log.setText(before + "Aither: " + replyText);
                        busy = false;
                        send.setEnabled(true);
                        mic.setEnabled(true);
                        if (!isDestroyed()) say(replyText);
                    });
                    return;
                }
                MeshClient.ChatReply mr = mesh.chat(q, routeNode, wantSpeak);
                if (mr.ok && !mr.reply.isEmpty()) {
                    String tag = "  [" + MeshRemote.nodeLabel(mr.node)
                            + (mr.model.isEmpty() ? "" : " · " + mr.model)
                            + (mr.rerouteNote.isEmpty() ? "" : " · " + mr.rerouteNote) + "]";
                    main.post(() -> {
                        lastAnswer = "Q: " + q + "\nA: " + mr.reply;
                        inFlightPrompt = "";
                        log.setText(before + "Aither: " + mr.reply + tag);
                        busy = false;
                        send.setEnabled(true);
                        mic.setEnabled(true);
                        if (!isDestroyed() && resumed && speak.isChecked()) {
                            if (mr.audio != null && mr.audio.length > 32 && voice != null) {
                                voice.playAudio(mr.audio, () -> say(mr.reply));
                            } else {
                                say(mr.reply);
                            }
                        }
                    });
                    return;
                }
            }
            Agent.Turn t = new Agent(this, false, page).ask(q, foreground, chunk -> main.post(() -> {
                streamed.append(chunk);
                if (busy) log.setText(before + "Aither: " + streamed + " …");
            }));
            StringBuilder names = new StringBuilder();
            for (int i = 0; i < t.toolsCalled.length(); i++) {
                names.append(i > 0 ? ", " : "").append(t.toolsCalled.optString(i));
            }
            String used = names.length() > 0 ? "  [used " + names + "]" : "";
            String by = "gemini-nano".equals(t.engine) ? "  [Gemini Nano, on this phone]" : "";
            String text = t.error.isEmpty() ? t.answer : "Sorry, that did not work (" + t.error + ").";
            main.post(() -> {
                lastAnswer = "Q: " + q + "\nA: " + text;
                inFlightPrompt = "";
                log.setText(before + "Aither: " + text + used + by);
                busy = false;
                send.setEnabled(true);
                mic.setEnabled(true);
                if (!isDestroyed()) say(text);
            });
        }, "aither-assist").start();
    }

    private void startMeshThreadSync() {
        if (mesh == null || !mesh.paired()) return;
        stopMeshThreadSync();
        final java.util.concurrent.atomic.AtomicBoolean genRunning = new java.util.concurrent.atomic.AtomicBoolean(true);
        activeSseFlag = genRunning;
        final int gen = sseGen.incrementAndGet();
        Thread t = new Thread(() -> {
            long backoffMs = 4000L;
            while (genRunning.get() && sseGen.get() == gen) {
                MeshThreadClient.Snapshot snap = mesh.fetchPrimaryThread(12);
                if (!genRunning.get() || sseGen.get() != gen) break;
                if (snap != null && !snap.sessionId.isEmpty()) {
                    primaryThreadId = snap.sessionId;
                    primaryThreadSeq = Math.max(primaryThreadSeq, snap.latestSeq);
                    activeSpeakerMode = snap.activeSpeakerMode;
                    activeSpeakerDeviceId = snap.activeSpeakerDeviceId;
                    mesh.postPresence(primaryThreadId, true, omniActive || listening, true);
                    final String hydrated = MeshThreadClient.formatTranscript(snap.turns, 8);
                    final String pillTxt = snap.pills.isEmpty() ? "" : snap.pills.get(0).displayLine();
                    main.post(() -> {
                        if (log.length() == 0 && !hydrated.isEmpty()) log.setText(hydrated);
                        if (pillBar != null && !pillTxt.isEmpty()) {
                            pillBar.setText(pillTxt);
                            pillBar.setVisibility(View.VISIBLE);
                        }
                    });
                    backoffMs = 4000L;
                    mesh.streamThreadEvents(primaryThreadId, primaryThreadSeq, genRunning, new MeshClient.ThreadEventListener() {
                        @Override public void onTurn(MeshThreadClient.Turn turn, long seq) {
                            if (!genRunning.get() || sseGen.get() != gen) return;
                            primaryThreadSeq = Math.max(primaryThreadSeq, seq);
                            main.post(() -> {
                                String cur = log.getText().toString();
                                if (!turn.content.isEmpty() && !cur.contains(turn.content)) {
                                    String who = "user".equals(turn.role) ? "You" : "Aither";
                                    String tag = !turn.originLabel.isEmpty() ? " [" + turn.originLabel + "]" : "";
                                    note(who + tag + ": " + turn.content);
                                    if (!"user".equals(turn.role) && resumed && speak.isChecked()
                                            && MeshThreadClient.shouldSpeakHere(activeSpeakerMode, activeSpeakerDeviceId, mesh.deviceId())) {
                                        say(turn.content);
                                    }
                                }
                            });
                        }
                        @Override public void onPill(MeshThreadClient.Pill pill, long seq) {
                            if (!genRunning.get() || sseGen.get() != gen) return;
                            primaryThreadSeq = Math.max(primaryThreadSeq, seq);
                            main.post(() -> {
                                if (pillBar != null) {
                                    pillBar.setText(pill.displayLine());
                                    pillBar.setVisibility(View.VISIBLE);
                                }
                            });
                        }
                        @Override public void onAlert(MeshThreadClient.Alert alert, long seq) {
                            if (!genRunning.get() || sseGen.get() != gen) return;
                            primaryThreadSeq = Math.max(primaryThreadSeq, seq);
                            main.post(() -> {
                                if (pillBar != null) {
                                    pillBar.setText(alert.displayLine());
                                    pillBar.setVisibility(View.VISIBLE);
                                }
                            });
                        }
                        @Override public void onPresence(String mode, String devId) {
                            if (!genRunning.get() || sseGen.get() != gen) return;
                            activeSpeakerMode = mode;
                            activeSpeakerDeviceId = devId;
                        }
                    });
                }
                if (!genRunning.get() || sseGen.get() != gen) break;
                try {
                    Thread.sleep(backoffMs);
                } catch (InterruptedException ignored) {
                    break;
                }
                backoffMs = Math.min(20000L, backoffMs + 4000L);
            }
        }, "aither-mesh-sse");
        t.setDaemon(true);
        sseThread = t;
        t.start();
    }

    private void stopMeshThreadSync() {
        java.util.concurrent.atomic.AtomicBoolean prev = activeSseFlag;
        activeSseFlag = null;
        if (prev != null) prev.set(false);
        sseGen.incrementAndGet();
        if (mesh != null) mesh.closeEventStream();
        Thread t = sseThread;
        sseThread = null;
        if (t != null) t.interrupt();
    }

    @Override
    protected void onResume() {
        super.onResume();
        resumed = true;
        rebuildTargetChips();
        refreshTargetBar();
        refreshLiveNodes();
        startMeshThreadSync();
    }

    @Override
    protected void onPause() {
        super.onPause();
        resumed = false;
        stopMeshThreadSync();
        // Call-detach: if a voice/chat task is still running when hanging up or locking,
        // hand it off to 5090/DGX Spark in the background so it finishes and updates the thread!
        String pending = inFlightPrompt;
        if (MeshThreadClient.shouldDetachOnPause(busy || omniActive, pending) && mesh != null && mesh.paired()) {
            inFlightPrompt = "";
            String targetNode = mesh.target();
            new Thread(() -> mesh.detachErrand(primaryThreadId, pending, "phone".equals(targetNode) ? "auto" : targetNode, "voice"), "aither-detach").start();
        }
        if (mesh != null && mesh.paired() && !primaryThreadId.isEmpty()) {
            new Thread(() -> mesh.postPresence(primaryThreadId, false, false, false), "aither-pres-off").start();
        }
        stopOmniRant();
        // out of view: stop listening (nothing half-heard is asked) and stop talking
        if (listening && recognizer != null) {
            recognizer.cancel();
            doneListening();
        }
        if (voice != null) voice.stop();
    }

    @Override
    protected void onDestroy() {
        stopMeshThreadSync();
        stopOmniRant();
        if (recognizer != null) recognizer.destroy();
        if (voice != null) voice.shutdown();
        super.onDestroy();
    }
}
