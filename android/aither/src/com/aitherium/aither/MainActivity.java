package com.aitherium.aither;

import android.Manifest;
import android.app.Activity;
import android.content.Intent;
import android.net.Uri;
import android.os.Bundle;
import android.webkit.CookieManager;
import android.webkit.WebResourceRequest;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;

/**
 * Aither on Android: AitherOS itself (the aitherium.com app). On EVERY phone it IS the
 * AitherOS desktop, one full-screen WebView edge to edge (Shell); a child's phone is the same
 * OS with the child profile on top (UA_TOKEN_CHILD: the kid-safe apps, the child edge, "Ask a
 * grown-up" for off-site links, the guardian's switches in SettingsActivity). Plus this phone's
 * extras running beside it: the model on this phone (LlmService, 127.0.0.1:8486), lending
 * memory (HolderService) and the household check-in (HeartbeatJob). One app, one icon.
 *
 * Only aitherium.com pages open here; any other link goes to the browser -- except on a
 * child's phone, where it never opens: "Ask a grown-up" (askGrownUp). The first time the
 * local model is available, the page is handed its per-install token through the URL
 * fragment (#local-pair=, never sent to a server), exactly as a separate browser would get it.
 */
public class MainActivity extends Activity implements Shell.Host {
    static final String HOME = "https://app.aitherium.com/";
    /** The first launch on a grown-up's phone opens the same phone-first onboarding the PWA
     *  runs (sign in by browser SSO, pick a workspace, Company Room + Aither chat, enable
     *  notifications): Veil's /?firstrun=1 (welcome-channels/onboarding/Body.tsx). Once. */
    static final String FIRST_RUN = HOME + "?firstrun=1&source=android";
    static final String FIRST_RUN_SEEN = "first_run_seen";
    /** The page hides its own install cards for this (localapp); one app, one icon. The Play
     *  build adds " Play": the page then offers no purchase (Play's payments policy). Every
     *  phone adds " AitherOS": the page is the phone OS (host android-os) and draws its own
     *  chrome. A child's phone adds " AitherKid" too: the OS's child profile (AppTabs.uaToken). */
    static final String UA_TOKEN = AppTabs.uaToken(Config.VERSION, Flavor.STORE, false);
    static final String UA_TOKEN_CHILD = AppTabs.uaToken(Config.VERSION, Flavor.STORE, true);

    /** The frame: the OS, on every phone (Shell). */
    private Shell shell;
    /** Every page WebView, so a call can tell each of them to stop listening (Calls). */
    private final java.util.List<java.lang.ref.WeakReference<WebView>> webs = new java.util.ArrayList<>();
    private Object callWatch;
    private Config cfg;
    /** requestPermissions code for the live camera (the page retries after the answer). */
    static final int ASK_CAMERA = 73;
    private volatile boolean checking;
    private long lastCheck;

    @Override
    protected void onCreate(Bundle b) {
        super.onCreate(b);
        cfg = new Config(this);
        if (android.os.Build.VERSION.SDK_INT >= 33
                && checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != 0) {
            requestPermissions(new String[] {Manifest.permission.POST_NOTIFICATIONS}, 1);
        }
        shell = new Shell(this, cfg.childDevice(), this);
        PageTools.attach(shell);
        setContentView(shell.view());
        Edge.fitShell(shell.view(), shell);
        if (android.os.Build.VERSION.SDK_INT >= 33) {
            // Android 13+ with predictive back (default from target 36) never calls onBackPressed
            getOnBackInvokedDispatcher().registerOnBackInvokedCallback(
                    android.window.OnBackInvokedDispatcher.PRIORITY_DEFAULT, this::back);
        }
        HeartbeatJob.schedule(this);
        Shortcuts.apply(this, cfg.childDevice());
        AitherFunctionService.sync(this, AitherFunctionService.child(cfg));
        if (cfg.approvalsOnDuty()) DutyService.sync(this);
        if (cfg.llmEnabled()) startForegroundService(new Intent(this, LlmService.class));
        if (cfg.enabled()) startForegroundService(new Intent(this, HolderService.class));
        freshIfAsked();
        String pair = pairUrl();
        if (pair != null) shell.background(pair);
        Uri t = target(getIntent());
        if (linkDevice(t)) t = null; // the approve sheet opens over the app's home
        android.content.SharedPreferences once = getSharedPreferences("aither_first_run", MODE_PRIVATE);
        String first = t == null ? firstRunUrl(once.getBoolean(FIRST_RUN_SEEN, false), cfg.childDevice()) : null;
        if (first != null) once.edit().putBoolean(FIRST_RUN_SEEN, true).apply();
        shell.open(first != null ? first : t == null ? null : t.toString());
    }

    /** The first launch's page, or null (seen before, or a child's phone: a child's first
     *  page is their OS, never the grown-up onboarding). */
    static String firstRunUrl(boolean seen, boolean child) {
        return seen || child ? null : FIRST_RUN;
    }

    /** A device-link QR (app.aitherium.com/auth/device?code=, idp.aitherium.com/link) goes
     *  to the native approve sheet, not the web page. True when it was one. */
    private boolean linkDevice(Uri u) {
        String code = u == null ? null : DeviceLink.codeFrom(u.toString());
        if (code == null) return false;
        startActivity(new Intent(this, LinkActivity.class).putExtra(LinkActivity.EXTRA_CODE, code));
        return true;
    }

    /** Every WebView in the app (each tab, a window, the pairing hand-off) is made here, so
     *  all of them get the same settings, the AitherApp bridge and the same link rules. */
    @Override
    public WebView newWeb() {
        WebView web = new WebView(this);
        web.setBackgroundColor(Ui.BG);
        webs.add(new java.lang.ref.WeakReference<>(web));
        WebSettings s = web.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);
        s.setDatabaseEnabled(true);
        s.setMediaPlaybackRequiresUserGesture(false);
        s.setAllowFileAccess(false);
        s.setAllowContentAccess(false);
        s.setUserAgentString(s.getUserAgentString() + (cfg.childDevice() ? UA_TOKEN_CHILD : UA_TOKEN));
        CookieManager.getInstance().setAcceptCookie(true);
        CookieManager.getInstance().setAcceptThirdPartyCookies(web, true); // api.aitherium.com
        // window.AitherApp: the page reads and asks for the app's notification permission
        // (it has no web Notification API in here). Only aitherium.com pages load.
        web.addJavascriptInterface(new FamilyNotices.Bridge(this), "AitherApp");
        // window.AitherMCP: the page's WebMCP tools answer the phone's agent (PageTools)
        web.addJavascriptInterface(new PageTools.Bridge(), "AitherMCP");
        // window.AitherVoice: push-to-talk with the on-device recognizer (a child's Sprite)
        web.addJavascriptInterface(new PageVoice.Bridge(this, web), "AitherVoice");
        // window.AitherNearby: devices in pairing mode on this Wi-Fi (NearbyDevices, 5 minutes)
        web.addJavascriptInterface(new NearbyDevices.Bridge(this, web), "AitherNearby");
        // window.AitherDeskLink: drive the owner's PC over the USB cable (DeskLink, adb reverse)
        web.addJavascriptInterface(new DeskLinkBridge(this, web), "AitherDeskLink");
        // window.AitherMesh: inspect AitherMesh peers and switch model postures (MeshBridge)
        web.addJavascriptInterface(new MeshBridge(this, web), "AitherMesh");
        web.setWebChromeClient(new android.webkit.WebChromeClient() {
            @Override
            public boolean onConsoleMessage(android.webkit.ConsoleMessage m) {
                // Only the voice's own line (awkit learnVoice): the exact text handed to
                // text-to-speech, so "nothing like *blinks* is read aloud" can be checked on a
                // phone. Every other console line stays in the page.
                String msg = m.message();
                if (msg != null && msg.startsWith("[aither-speak] ")) {
                    android.util.Log.i("AitherSpeak", msg.substring(15));
                }
                return false;
            }

            /** The page's own voice stack (getUserMedia: on-device Whisper, then Aither's
             *  recognizer) gets the mic, and the live camera gets the camera, ONLY on an https
             *  aitherium.com page and only what the app itself holds (PageMedia). A camera
             *  request before the app has CAMERA asks for it once; the page's next tap works. */
            @Override
            public void onPermissionRequest(android.webkit.PermissionRequest req) {
                String origin = req.getOrigin() == null ? "" : req.getOrigin().toString();
                boolean originOk = Hear.pageMayHear(origin);
                // never during a phone call (Calls): a page loop must not hear the call
                boolean mic = !Calls.inCall(MainActivity.this) && PageVoice.pageMayUseMic(MainActivity.this, origin);
                boolean cam = checkSelfPermission(android.Manifest.permission.CAMERA)
                        == android.content.pm.PackageManager.PERMISSION_GRANTED;
                String[] wanted = req.getResources();
                String[] grant = PageMedia.grants(wanted, originOk, mic, cam);
                if (PageMedia.needsCameraPermission(wanted, originOk, cam)) {
                    requestPermissions(new String[] {android.Manifest.permission.CAMERA}, ASK_CAMERA);
                }
                if (grant.length > 0) req.grant(grant);
                else req.deny();
            }
        });
        web.setWebViewClient(new WebViewClient() {
            @Override
            public boolean shouldOverrideUrlLoading(WebView v, WebResourceRequest r) {
                Uri u = r.getUrl();
                if (Purchases.refuse(Flavor.STORE, u.getHost())) { // Play payments policy
                    android.widget.Toast.makeText(MainActivity.this, Purchases.REFUSED,
                            android.widget.Toast.LENGTH_LONG).show();
                    return true;
                }
                if (!cfg.childDevice() && UprizeLauncher.isUprizeUri(u.toString())) {
                    startActivity(new Intent(MainActivity.this, UprizeActivity.class).setData(u));
                    return true;
                }
                // docs/plans/2026-10-17-mobile-shell.md: app pages stay in the app (a tap on
                // an OS app's page opens its OS window), sign-in runs in place, every other web
                // page opens in a Custom Tab, a child's phone never leaves the app origin.
                switch (AppTabs.navigate(cfg.childDevice(), u.toString(), r.hasGesture(),
                        r.isRedirect(), shell.tabOf(v))) {
                    case LOAD:
                        return false;
                    case ROUTE:
                        shell.openFromLink(u.toString());
                        return true;
                    case ASK_GROWNUP:
                        askGrownUp(u.toString());
                        return true;
                    case CUSTOM_TAB:
                        openCustomTab(u);
                        return true;
                    default:
                        try { startActivity(new Intent(Intent.ACTION_VIEW, u)); } catch (RuntimeException e) { /* none */ }
                        return true;
                }
            }

            @Override
            public android.webkit.WebResourceResponse shouldInterceptRequest(WebView v, WebResourceRequest r) {
                // a payment page in a frame or a script is refused too, not only a navigation
                if (!Purchases.refuse(Flavor.STORE, r.getUrl().getHost())) return null;
                return new android.webkit.WebResourceResponse("text/plain", "utf-8", 403, "Forbidden",
                        null, new java.io.ByteArrayInputStream(new byte[0]));
            }

            @Override
            public void doUpdateVisitedHistory(WebView v, String url, boolean reload) {
                shell.pageChanged(v); // a single-page app moves history without a page load
                pageMoved(url); // the sign-in page hands over to the page it came from this way
            }

            @Override
            public void onPageStarted(WebView v, String url, android.graphics.Bitmap icon) {
                PageTools.inject(v, url); // document.modelContext, on aitherium.com pages only
                shell.pageStarted(v, url);
            }

            @Override
            public void onPageFinished(WebView v, String url) {
                PageTools.inject(v, url); // again: onPageStarted can land before the new document
                shell.pageFinished(v); // the OS gets this phone's safe areas again
                if (!ours(Uri.parse(url))) return;
                CookieManager.getInstance().flush();
                readHousehold(false);
                pageMoved(url);
            }

            @Override
            public boolean onRenderProcessGone(WebView v, android.webkit.RenderProcessGoneDetail d) {
                // Unhandled, Android kills the whole app with the renderer. A page that ran out
                // of memory (a 3D avatar) gets a fresh WebView in its own tab instead.
                if (!shell.renderGone(v)) {
                    if (v.getParent() instanceof android.view.ViewGroup) {
                        ((android.view.ViewGroup) v.getParent()).removeView(v);
                    }
                    v.destroy(); // the pairing hand-off, loaded out of sight
                }
                return true;
            }
        });
        return web;
    }

    /**
     * A web page that is not part of the app, in a Chrome Custom Tab: the browser's own
     * engine and sign-ins, Aither's colours, and an X that comes straight back here. Built
     * without androidx.browser: a Custom Tab is an ACTION_VIEW carrying the session extra.
     * A phone with no Custom Tabs browser opens the page in its browser instead.
     */
    private void openCustomTab(Uri u) {
        Intent i = new Intent(Intent.ACTION_VIEW, u);
        Bundle extras = new Bundle();
        extras.putBinder("android.support.customtabs.extra.SESSION", null);
        i.putExtras(extras);
        i.putExtra("android.support.customtabs.extra.TOOLBAR_COLOR", Ui.BG);
        i.putExtra("androidx.browser.customtabs.extra.COLOR_SCHEME", 2); // dark
        i.putExtra("android.support.customtabs.extra.TITLE_VISIBILITY", 1);
        i.putExtra("android.support.customtabs.extra.SHARE_STATE", 1);
        try {
            startActivity(i);
        } catch (RuntimeException e) {
            try { startActivity(new Intent(Intent.ACTION_VIEW, u)); } catch (RuntimeException e2) { /* none */ }
        }
    }

    /**
     * A child tapped a link outside aitherium.com: no browser opens. The child sees a kind
     * card ("Ask a grown-up") and their grown-ups get one in their family inbox
     * (POST /api/tutor/me/link-requests with this phone's session; the server derives the
     * child and the guardians from it). Scheme, host and path only are sent.
     */
    private void askGrownUp(String url) {
        String body = AppTabs.linkRequestBody(url);
        android.app.AlertDialog card = new android.app.AlertDialog.Builder(this)
                .setTitle("Ask a grown-up")
                .setMessage(body.isEmpty() ? AppTabs.askMessage(-1, "") : AppTabs.ASKING)
                .setPositiveButton("OK", null)
                .show();
        if (body.isEmpty()) return;
        new Thread(() -> {
            int status = -1;
            String answer = "";
            try {
                String cookie = CookieManager.getInstance().getCookie(HeartbeatJob.API);
                if (cookie != null && !cookie.isEmpty()) {
                    java.net.HttpURLConnection c = (java.net.HttpURLConnection)
                            new java.net.URL(HeartbeatJob.API + "/api/tutor/me/link-requests").openConnection();
                    c.setRequestMethod("POST");
                    c.setConnectTimeout(20000);
                    c.setReadTimeout(30000);
                    c.setDoOutput(true);
                    c.setRequestProperty("Content-Type", "application/json");
                    c.setRequestProperty("Origin", "https://aitherium.com");
                    c.setRequestProperty("Cookie", cookie);
                    try (java.io.OutputStream o = c.getOutputStream()) {
                        o.write(body.getBytes(java.nio.charset.StandardCharsets.UTF_8));
                    }
                    status = c.getResponseCode(); // 201 + told:true only when a card is stored
                    if (status == 200 || status == 201) {
                        try (java.io.InputStream in = c.getInputStream()) {
                            byte[] buf = new byte[2048];
                            int n = in.read(buf);
                            answer = n > 0 ? new String(buf, 0, n, java.nio.charset.StandardCharsets.UTF_8) : "";
                        }
                    }
                    c.disconnect();
                }
            } catch (Exception e) { /* offline: the card says to show a grown-up */ }
            final String say = AppTabs.askMessage(status, answer);
            runOnUiThread(() -> { if (card.isShowing()) card.setMessage(say); });
        }, "ask-grownup").start();
    }

    @Override
    public void exit() {
        moveTaskToBack(true); // what Android does for a launcher activity's last back
    }

    /**
     * Edge to edge for the OS, on every phone: transparent status and navigation bars, the
     * window drawn under them (the page reads the safe areas). Called from the Shell's
     * constructor, before `shell` is set: touches only the window.
     */
    @Override
    public void edgeToEdge() {
        android.view.Window w = getWindow();
        if (android.os.Build.VERSION.SDK_INT >= 30) {
            w.setDecorFitsSystemWindows(false);
            w.setStatusBarColor(android.graphics.Color.TRANSPARENT);
            w.setNavigationBarColor(android.graphics.Color.TRANSPARENT);
            w.setNavigationBarContrastEnforced(false);
            w.setStatusBarContrastEnforced(false);
            Edge.darkBars(this);
            w.getDecorView().requestApplyInsets();
        } else {
            Edge.darkBars(this);
        }
    }

    /**
     * What the household page left in this WebView's storage: the device it enrolled
     * (family: aither.family.device) and, from a guardian's QR, a single-use pairing code
     * for the workspace (aither.family.device.pair), and whether a child uses this phone
     * (aither.device.child: the launcher shortcuts follow it). Read on every page load and
     * every few seconds while AitherOS is on screen, because the page signs in without
     * reloading.
     */
    private void readHousehold(boolean quiet) {
        WebView web = shell.anyWeb();
        if (web == null) { // the native Home, no page open yet: still check in on open
            checkInOnOpen(false, quiet);
            return;
        }
        web.evaluateJavascript("(function(){try{return JSON.stringify({d:localStorage.getItem('aither.family.device')||'',"
                        + "p:localStorage.getItem('aither.family.device.pair')||'',"
                        + "k:localStorage.getItem('aither.device.child')==='1'})}catch(e){return '{}'}})()",
                val -> {
                    boolean fresh = false;
                    try {
                        // evaluateJavascript hands back a JSON string literal holding our JSON
                        Object lit = new org.json.JSONTokener(val).nextValue();
                        org.json.JSONObject j = new org.json.JSONObject(String.valueOf(lit));
                        String dev = j.optString("d", "");
                        if (dev.startsWith("{") && !dev.equals(cfg.familyDevice())) {
                            cfg.set("family_device", dev);
                            new Thread(() -> HeartbeatJob.beat(MainActivity.this)).start();
                            fresh = true;
                        }
                        fresh |= cfg.acceptPairCode(j.optString("p", ""));
                        // a page may turn child mode ON, never off (AppTabs.afterPageReport):
                        // a signed-out page reports no child and must not unlock the phone
                        boolean child = AppTabs.afterPageReport(cfg.childDevice(),
                                j.optBoolean("k", false));
                        if (j.has("k") && child != cfg.childDevice()) {
                            cfg.set("child_device", child);
                            Shortcuts.apply(MainActivity.this, child);
                            AitherFunctionService.sync(MainActivity.this, AitherFunctionService.child(cfg));
                            ticks.post(() -> shell.setChild(child)); // the OS reloads with the child profile
                        }
                        if (!cfg.familyDevice().isEmpty()) askBatteryOnce();
                    } catch (Exception e) { /* nothing stored yet */ }
                    checkInOnOpen(fresh, quiet);
                });
    }

    /** On every open (and at once when the page just handed over a device or a pairing
     *  code): link this phone, collect what the owner sent it. */
    private void checkInOnOpen(boolean fresh, boolean quiet) {
        long since = System.currentTimeMillis() - lastCheck;
        if (!checking && (fresh || (!quiet && since > 60_000))) {
            checking = true;
            lastCheck = System.currentTimeMillis();
            new Thread(() -> {
                HeartbeatJob.checkIn(MainActivity.this);
                checking = false;
            }, "aither-open-checkin").start();
        }
    }

    private final android.os.Handler ticks = new android.os.Handler(android.os.Looper.getMainLooper());
    private final Runnable poll = new Runnable() {
        @Override
        public void run() {
            WebView web = shell.anyWeb();
            if (web != null && ours(Uri.parse(String.valueOf(web.getUrl())))) readHousehold(true);
            checkSession(false);
            ticks.postDelayed(this, 5000);
        }
    };

    // ---- the session (Session): one sign-in for every tab

    private volatile boolean probing;
    private long lastProbe;
    private long lastSignedIn;

    /** A page loaded or moved. While signed out, leaving the sign-in page is the moment a
     *  sign-in finished: ask now. (With no session cookie a check costs no request.) */
    private void pageMoved(String url) {
        if (!ours(Uri.parse(String.valueOf(url)))) return;
        checkSession(Session.last != Session.State.IN && !AppTabs.isSignIn(url));
    }

    /** Ask the server whether this phone is signed in: every 2 minutes while it is, every
     *  15 seconds while it is not or did not answer, and at once when `now`. */
    private void checkSession(boolean now) {
        long since = System.currentTimeMillis() - lastProbe;
        long every = Session.last == Session.State.IN ? 120_000 : 15_000;
        if (probing || (!now && since < every)) return;
        probing = true;
        lastProbe = System.currentTimeMillis();
        new Thread(() -> {
            Session.State s = Session.check();
            probing = false;
            ticks.post(() -> applySession(s));
        }, "aither-session").start();
    }

    /**
     * What the frame shows for an answer. Signed out: the OS's own sign-in, or on a child's
     * phone the kid door (Shell.signedOut). Signed in after a sign-out or an outage, or with
     * the OS left on the sign-in page: keep the cookie, load the OS again, check in. No
     * answer: nothing changes; an outage never signs anyone out.
     */
    private void applySession(Session.State s) {
        if (s == Session.State.OUT) shell.signedOut(true);
        if (s != Session.State.IN) return;
        shell.signedOut(false);
        Boolean owner = Session.owner;
        if (owner != null && owner != cfg.platformOwner()) {
            cfg.set("platform_owner", owner.booleanValue()); // the OS gates its own apps
        }
        if (Session.licenseProfile != null) {
            cfg.saveLicenseProfile(Session.licenseProfile);
        }
        if (cfg.approvalsOnDuty()) DutyService.sync(this);
        long sinceReload = System.currentTimeMillis() - lastSignedIn;
        // a page that stays on the sign-in page with a good session is reloaded once, not in a loop
        if (Session.troubled || (shell.onSignIn() && sinceReload > 10 * 60_000)) {
            Session.troubled = false;
            lastSignedIn = System.currentTimeMillis();
            CookieManager.getInstance().flush();
            shell.signedIn();
            checkInOnOpen(true, false);
        }
    }

    /** A link meant for this app: an aitherium.com page, or aither://open?url=<that page>. */
    static Uri target(Intent i) {
        Uri u = i == null ? null : i.getData();
        if (u == null) return null;
        if ("aither".equals(u.getScheme()) && "open".equals(u.getHost())) {
            String inner = u.getQueryParameter("url");
            u = inner == null ? null : Uri.parse(inner);
        }
        return u != null && ours(u) ? u : null;
    }

    /** The local model's pairing hand-off, once (the Shell loads it out of sight), or null. */
    private String pairUrl() {
        if (cfg.llmEnabled() && !cfg.llmPaired() && cfg.localAiBlocked().isEmpty()) {
            String token = cfg.llmToken(); // first: making a token resets "paired"
            cfg.set("llm_paired", true);
            return HOME + "#local-pair=" + token + "&port=" + LocalProxy.PORT;
        }
        return null;
    }

    static boolean ours(Uri u) {
        String h = u.getHost();
        return "https".equals(u.getScheme()) && h != null
                && (h.equals("aitherium.com") || h.endsWith(".aitherium.com"));
    }

    @Override
    protected void onNewIntent(Intent i) {
        super.onNewIntent(i);
        Uri t = target(i);
        if (t != null && !linkDevice(t)) shell.open(t.toString()); // into the OS
    }

    @Override
    public void onBackPressed() { // Android 12 and older
        back();
    }

    private void back() {
        shell.back(); // the OS answers first (AppTabs.osBack), on every phone
    }

    @Override
    protected void onStart() {
        super.onStart();
        PageTools.shown(true);
    }

    @Override
    protected void onStop() {
        PageTools.shown(false);
        super.onStop();
    }

    @Override
    public void onRequestPermissionsResult(int code, String[] perms, int[] results) {
        super.onRequestPermissionsResult(code, perms, results);
        if (code == PageVoice.ASK_MIC) {
            PageVoice.of(this).onPermission(results.length > 0 && results[0] == 0);
        }
    }

    @Override
    protected void onDestroy() {
        PageVoice.of(this).destroy();
        super.onDestroy();
    }

    @Override
    protected void onPause() {
        Calls.unwatch(this, callWatch);
        callWatch = null;
        PageVoice.of(this).stop();
        PageVoice.of(this).stopSpeaking(); // a reply never keeps talking after the app is left
        ticks.removeCallbacks(poll);
        CookieManager.getInstance().flush();
        super.onPause();
    }

    @Override
    protected void onResume() {
        super.onResume();
        Edge.darkBars(this);
        if (callWatch == null) callWatch = Calls.watch(this, this::callChanged);
        if (freshIfAsked()) shell.reloadAll();
        readHousehold(false); // every open checks in, even on the native Home
        // after the pages restored their session into the cookie (a cold start writes it late)
        ticks.postDelayed(() -> checkSession(true), 3000);
        ticks.postDelayed(poll, 5000);
        // Family Shield: Android's one-time VPN prompt, once the guardian turned it on
        ShieldVpnService.askConsent(this, SHIELD_CONSENT);
    }

    @Override
    public void onWindowFocusChanged(boolean hasFocus) {
        super.onWindowFocusChanged(hasFocus);
        if (hasFocus) Edge.darkBars(this);
    }

    /** A call started or ended: stop listening and speaking, and tell every page. */
    private void callChanged(boolean active) {
        if (active) {
            PageVoice.of(this).stop();
            PageVoice.of(this).stopSpeaking();
        }
        String js = "window.dispatchEvent(new CustomEvent('aither:call',{detail:{active:" + active + "}}))";
        for (java.lang.ref.WeakReference<WebView> r : webs) {
            WebView w = r.get();
            if (w != null) try { w.evaluateJavascript(js, null); } catch (Exception e) { /* gone */ }
        }
    }

    static final int SHIELD_CONSENT = 0x5e1d;

    @Override
    protected void onActivityResult(int request, int result, Intent data) {
        super.onActivityResult(request, result, data);
        if (request == SHIELD_CONSENT && result == RESULT_OK) ShieldVpnService.sync(this);
    }

    /**
     * Once, when this phone is in a household: Android's own "let Aither run in the
     * background" dialog. Without it a phone that rarely opens the app drops to the RARE
     * standby bucket and the 15-minute check-in runs about once a day (measured on both
     * kids' phones, 2026-10-04), so the household sees a stale phone and sharing never wakes.
     */
    private void askBatteryOnce() {
        android.os.PowerManager pm = getSystemService(android.os.PowerManager.class);
        if (pm == null || pm.isIgnoringBatteryOptimizations(getPackageName())) return;
        if (cfg.batteryAsked()) return;
        cfg.set("battery_asked", true);
        try {
            startActivity(Flavor.battery(this));
        } catch (RuntimeException e) { /* settings app refused: Settings has the button */ }
    }

    static final int REPORT_ID = 0x4a17;

    /**
     * "Report" on any text selected in AitherOS: the in-app way to flag an AI answer
     * (Google Play's generative-AI policy). Report asks what is wrong and files it.
     */
    @Override
    public void onActionModeStarted(android.view.ActionMode mode) {
        super.onActionModeStarted(mode);
        android.view.Menu m = mode.getMenu();
        if (m.findItem(REPORT_ID) != null) return;
        m.add(android.view.Menu.NONE, REPORT_ID, 200, "Report").setOnMenuItemClickListener(item -> {
            WebView web = shell.current();
            if (web == null) {
                mode.finish();
                Report.open(this, "", "Aither");
                return true;
            }
            web.evaluateJavascript("(function(){try{return String(window.getSelection())}catch(e){return ''}})()",
                    val -> {
                        String sel = "";
                        try { sel = String.valueOf(new org.json.JSONTokener(val).nextValue()); }
                        catch (Exception e) { /* nothing selected */ }
                        mode.finish();
                        Report.open(this, sel, String.valueOf(web.getUrl()));
                    });
            return true;
        });
    }

    /** The owner's refresh-app command: drop the cached AitherOS so it loads fresh. */
    private boolean freshIfAsked() {
        if (!cfg.refreshApp()) return false;
        WebView open = shell.anyWeb();
        WebView web = open != null ? open : new WebView(this);
        web.clearCache(true); // the cache is per app: one WebView clears it for every tab
        if (open == null) web.destroy();
        cfg.set("refresh_app", false);
        return true;
    }
}
