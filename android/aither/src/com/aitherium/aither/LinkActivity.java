package com.aitherium.aither;

import android.app.Activity;
import android.app.ActivityManager;
import android.content.Intent;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.text.InputType;
import android.view.Gravity;
import android.view.View;
import android.webkit.CookieManager;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.TextView;

import org.json.JSONObject;

import java.io.InputStream;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.security.SecureRandom;

/**
 * "Link a device" & Zero-Account Sovereign Family Join:
 * <ul>
 *   <li>Cloud device-link flow ({@code aither://link?code=}, {@code idp.aitherium.com/link}):
 *       signs a watch, TV, or laptop into the account signed in on this phone via
 *       {@code POST /api/auth/device-authorize}.</li>
 *   <li>Zero-account LAN/QR/BLE sovereign join ({@code aither://family-join?url=...&token=...&mesh=...&pub=...&role=adult|child}):
 *       joins a local sovereign household + Family Room + local Family Shield DoH
 *       ({@code http://<host>:8350/family/me/dns-query}) directly against {@code /family/admit}
 *       with ZERO cloud {@code idp.aitherium.com} account.</li>
 * </ul>
 */
public class LinkActivity extends Activity {
    static final String EXTRA_CODE = "code";
    static final String AUTHORIZE = AppTabs.ORIGIN + "/api/auth/device-authorize";

    private Config cfg;
    private LinearLayout body;
    private TextView barTitle;

    @Override
    protected void onCreate(Bundle b) {
        super.onCreate(b);
        cfg = new Config(this);
        body = new LinearLayout(this);
        body.setOrientation(LinearLayout.VERTICAL);
        int pad = Ui.dp(this, 16);
        body.setPadding(pad, pad, pad, pad * 2);

        android.widget.ScrollView scroll = new android.widget.ScrollView(this);
        scroll.addView(body);
        LinearLayout screen = new LinearLayout(this);
        screen.setOrientation(LinearLayout.VERTICAL);
        screen.setBackgroundColor(Ui.BG);
        LinearLayout bar = Ui.bar(this);
        bar.addView(Ui.icon(this, R.drawable.ic_nav_back, "Back", v -> finish()));
        barTitle = Ui.barTitle(this);
        barTitle.setText("Link a device");
        bar.addView(barTitle);
        screen.addView(bar);
        screen.addView(Ui.rule(this));
        screen.addView(scroll, new LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, 0, 1f));
        setContentView(screen);
        Edge.fit(screen);
        route(getIntent());
    }

    @Override
    protected void onNewIntent(Intent i) {
        super.onNewIntent(i);
        route(i);
    }

    private void route(Intent i) {
        FamilyJoin.Invite inv = familyInviteOf(i);
        if (inv != null) {
            showFamilyJoin(inv);
            return;
        }
        barTitle.setText("Link a device");
        show(codeOf(i));
    }

    /** A zero-account {@code aither://family-join?...} invite carried by this intent, or null. */
    static FamilyJoin.Invite familyInviteOf(Intent i) {
        if (i == null) return null;
        Uri u = i.getData();
        return u == null ? null : FamilyJoin.parse(u.toString());
    }

    /** The code an intent carries: our extra, or a link (aither://link, the /link pages). */
    static String codeOf(Intent i) {
        if (i == null) return null;
        String c = DeviceLink.normalize(i.getStringExtra(EXTRA_CODE));
        if (c != null) return c;
        Uri u = i.getData();
        return u == null ? null : DeviceLink.codeFrom(u.toString());
    }

    // ------------------------------------------------------------ Zero-account Sovereign Family Join

    private void showFamilyJoin(FamilyJoin.Invite inv) {
        body.removeAllViews();
        barTitle.setText("Join Family Mesh");
        String title = inv.label.isEmpty() ? inv.meshId : inv.label + " (" + inv.meshId + ")";
        body.addView(Ui.note(this, "Join this local sovereign household over your home network. "
                + "No cloud account or idp.aitherium.com sign-in is required."));
        body.addView(Ui.text(this,
                "Household: " + title
                + "\nRole: " + (inv.isChild() ? "Child (Family Shield DNS enabled)" : "Adult member")
                + "\nLocal host: " + inv.hostUrl
                + "\nHousehold key: " + inv.pubFingerprint(),
                15, Ui.INK));

        TextView result = Ui.text(this, "", 14, Ui.DIM);
        result.setPadding(0, Ui.dp(this, 10), 0, Ui.dp(this, 10));
        TextView join = Ui.action(this, "Join household", null);
        TextView cancel = Ui.action(this, "Cancel", v -> finish());

        join.setOnClickListener(v -> {
            join.setEnabled(false);
            result.setText("Joining " + inv.host + "…");
            new Thread(() -> {
                String msg = admitSovereign(inv);
                runOnUiThread(() -> {
                    result.setText(msg);
                    join.setEnabled(true);
                    if (msg.startsWith("Joined ")) {
                        join.setVisibility(View.GONE);
                        cancel.setText("Done");
                    }
                });
            }, "aither-family-join").start();
        });

        body.addView(join);
        body.addView(cancel);
        body.addView(result);
    }

    /** Complete zero-account local admission against {@code /family/admit} (zero cloud calls). */
    private String admitSovereign(FamilyJoin.Invite inv) {
        try {
            String devicePub = ensureLocalDevicePubHex();
            String modelName = Build.MANUFACTURER + " " + Build.MODEL;
            ActivityManager.MemoryInfo mi = new ActivityManager.MemoryInfo();
            getSystemService(ActivityManager.class).getMemoryInfo(mi);
            long ramMb = mi.totalMem >> 20;

            String reqBody = FamilyJoin.buildAdmitBody(inv.token, devicePub, Build.MODEL, modelName, ramMb);
            byte[] payload = reqBody.getBytes(StandardCharsets.UTF_8);

            int status;
            String respText;
            if ("http".equals(inv.scheme)) {
                FamilyJoin.RawHttpReply r = FamilyJoin.httpExchangeDirect(
                        "POST", inv.host, inv.port, "/family/admit",
                        "application/json", "application/json", "", "", payload, 5000, 15000);
                status = r.status;
                respText = r.text();
            } else {
                HttpURLConnection c = (HttpURLConnection) new URL(inv.admitUrl()).openConnection();
                c.setConnectTimeout(5000);
                c.setReadTimeout(15000);
                c.setRequestMethod("POST");
                c.setDoOutput(true);
                c.setRequestProperty("Content-Type", "application/json");
                c.setRequestProperty("Accept", "application/json");
                try {
                    try (OutputStream o = c.getOutputStream()) { o.write(payload); }
                    status = c.getResponseCode();
                    InputStream in = status < 400 ? c.getInputStream() : c.getErrorStream();
                    if (in == null) {
                        respText = "{}";
                    } else {
                        try (InputStream s = in) {
                            respText = new String(s.readAllBytes(), StandardCharsets.UTF_8);
                        }
                    }
                } finally {
                    c.disconnect();
                }
            }

            JSONObject j = new JSONObject(respText.isEmpty() ? "{}" : respText);
            if (status < 200 || status >= 300) {
                String detail = j.optString("detail", j.optString("error", "refused (" + status + ")"));
                return "Could not join household: " + detail;
            }
            String hostPub = j.optString("household_pubkey", j.optString("host_pubkey", "")).trim();
            if (!hostPub.isEmpty() && !hostPub.equalsIgnoreCase(inv.pubHex)) {
                return "Refused: household public key mismatch (possible MITM).";
            }
            String deviceToken = j.optString("bearer_token",
                    j.optString("device_token",
                            j.optString("session_token", j.optString("token", "")))).trim();
            if (deviceToken.isEmpty()) {
                return "Household host did not return a device token.";
            }
            String deviceId = j.optString("device_id", "");
            String shieldMode = j.optString("shield_mode", "");
            if (shieldMode.isEmpty()) {
                JSONObject sh = j.optJSONObject("shield");
                if (sh != null) {
                    JSONObject sp = sh.optJSONObject("payload");
                    JSONObject pol = sp != null ? sp.optJSONObject("policy") : sh.optJSONObject("policy");
                    if (pol != null) shieldMode = pol.optString("mode", "");
                }
            }
            if (shieldMode.isEmpty()) shieldMode = inv.isChild() ? "filtered" : "off";
            cfg.saveSovereignJoin(inv.hostUrl, inv.meshId, inv.pubHex, inv.role,
                    deviceToken, deviceId, shieldMode);

            if (inv.isChild() || (!"off".equals(shieldMode) && !shieldMode.isEmpty())) {
                ShieldVpnService.sync(this);
                runOnUiThread(() -> ShieldVpnService.askConsent(this, MainActivity.SHIELD_CONSENT));
            } else if (cfg.llmEnabled()) {
                try { startForegroundService(new Intent(this, LlmService.class)); }
                catch (RuntimeException ignored) { /* starts on next open */ }
            }
            return "Joined " + inv.meshId + " as " + inv.role
                    + (inv.isChild() ? " (local Family Shield DoH active)." : " (LAN models & Family Room ready).");
        } catch (Exception e) {
            return "Could not reach " + inv.hostUrl + ": " + e.getClass().getSimpleName();
        }
    }

    private String ensureLocalDevicePubHex() {
        String existing = cfg.pubkey();
        if (FamilyJoin.validPubHex(existing)) return existing.toLowerCase(java.util.Locale.ROOT);
        byte[] raw = new byte[32];
        new SecureRandom().nextBytes(raw);
        StringBuilder sb = new StringBuilder(64);
        for (byte b : raw) sb.append(String.format(java.util.Locale.ROOT, "%02x", b & 0xff));
        String pub = sb.toString();
        cfg.set("pubkey", pub);
        return pub;
    }

    @Override
    protected void onActivityResult(int request, int result, Intent data) {
        super.onActivityResult(request, result, data);
        if (request == MainActivity.SHIELD_CONSENT && result == RESULT_OK) {
            ShieldVpnService.sync(this);
        }
    }

    // ------------------------------------------------------------ Cloud device-link flow

    private void show(String code) {
        body.removeAllViews();
        String no = DeviceLink.childRefusal(cfg.profileKind(), cfg.childDevice());
        if (no != null) {
            body.addView(Ui.note(this, no));
            body.addView(Ui.action(this, "Close", v -> finish()));
            return;
        }
        body.addView(Ui.note(this, "Point your phone's camera at the code on your watch, TV or laptop, "
                + "or type the code it shows."));
        EditText box = new EditText(this);
        box.setHint("ABCD-2345");
        box.setTextColor(Ui.INK);
        box.setHintTextColor(Ui.FAINT);
        box.setTextSize(24);
        box.setGravity(Gravity.CENTER);
        box.setTypeface(android.graphics.Typeface.MONOSPACE);
        box.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_FLAG_CAP_CHARACTERS
                | InputType.TYPE_TEXT_FLAG_NO_SUGGESTIONS);
        if (code != null) box.setText(code);
        body.addView(box, new LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT,
                LinearLayout.LayoutParams.WRAP_CONTENT));
        TextView ask = Ui.text(this, code == null ? "" : DeviceLink.question(code), 16, Ui.INK);
        ask.setPadding(0, Ui.dp(this, 12), 0, Ui.dp(this, 8));
        body.addView(ask);
        TextView result = Ui.text(this, "", 14, Ui.DIM);
        TextView approve = Ui.action(this, "Approve", null);
        TextView cancel = Ui.action(this, "Cancel", v -> finish());
        approve.setOnClickListener(v -> {
            String c = DeviceLink.codeFrom(box.getText().toString());
            if (c == null) {
                result.setText("That isn't a device code. It looks like ABCD-2345.");
                return;
            }
            ask.setText(DeviceLink.question(c));
            approve.setEnabled(false);
            result.setText("Linking…");
            new Thread(() -> {
                String said = authorize(c);
                runOnUiThread(() -> {
                    result.setText(said);
                    approve.setEnabled(true);
                    if (said.contains("is signed in")) {
                        approve.setVisibility(View.GONE);
                        cancel.setText("Done");
                    }
                });
            }, "aither-link").start();
        });
        body.addView(approve);
        body.addView(cancel);
        body.addView(result);
    }

    /** The approve call with this app's session; the outcome in words. Blocking. */
    private String authorize(String code) {
        String cookies = CookieManager.getInstance().getCookie(AppTabs.ORIGIN);
        if (!Session.hasSession(cookies)) return DeviceLink.refusal(401, "");
        HttpURLConnection c = null;
        try {
            c = (HttpURLConnection) new URL(AUTHORIZE).openConnection();
            c.setConnectTimeout(10000);
            c.setReadTimeout(20000);
            c.setRequestMethod("POST");
            c.setDoOutput(true);
            c.setRequestProperty("Content-Type", "application/json");
            c.setRequestProperty("Accept", "application/json");
            c.setRequestProperty("Cookie", cookies);
            String token = bearer(cookies);
            if (!token.isEmpty()) c.setRequestProperty("Authorization", "Bearer " + token);
            byte[] out = new JSONObject().put("user_code", code).toString().getBytes(StandardCharsets.UTF_8);
            try (OutputStream o = c.getOutputStream()) { o.write(out); }
            int status = c.getResponseCode();
            JSONObject j = read(status < 400 ? c.getInputStream() : c.getErrorStream());
            if (status == 200 && "authorized".equals(j.optString("status"))) {
                return DeviceLink.approved(j.optString("client_name"));
            }
            return DeviceLink.refusal(status, j.optString("detail", j.optString("error")));
        } catch (Exception e) {
            return DeviceLink.refusal(0, "");
        } finally {
            if (c != null) c.disconnect();
        }
    }

    private static String bearer(String cookies) {
        for (String kv : cookies.split(";")) {
            String s = kv.trim();
            if (s.startsWith(Session.COOKIE + "=")) return s.substring(Session.COOKIE.length() + 1);
        }
        return "";
    }

    private static JSONObject read(InputStream in) {
        if (in == null) return new JSONObject();
        try (InputStream s = in) {
            return new JSONObject(new String(s.readAllBytes(), StandardCharsets.UTF_8));
        } catch (Exception e) {
            return new JSONObject();
        }
    }
}
