package com.aitherium.aither;

import android.app.Activity;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.media.projection.MediaProjectionManager;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.provider.Settings;
import android.webkit.CookieManager;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;

import org.json.JSONObject;

import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;

/**
 * Zero-ADB PC Link & Virtual Phone hub.
 *
 * Opened either by:
 *   1. Scanning the QR code in awdesk's Virtual Phone with your normal phone camera
 *      (`aither://pair?v=1&d=...&a=...&m=...&p=47938&c=...`) — pairs over LAN, Tailscale,
 *      or Cloudflare Tunnel in one tap with zero Developer Options and zero USB cable.
 *   2. Tapping "PC Link (Virtual Phone & Fairies)" in Aither Settings.
 */
public class DeskPairActivity extends Activity {
    static final String EXTRA_REQUEST_SCREEN = "request_screen";
    private static final int REQ_PROJECTION = 4793;

    private final Handler main = new Handler(Looper.getMainLooper());
    private TextView statusView;
    private TextView notifView;
    private TextView ctrlView;
    private TextView screenView;
    private boolean autoAskedScreen;

    @Override
    protected void onCreate(Bundle b) {
        super.onCreate(b);
        LinearLayout screen = new LinearLayout(this);
        screen.setOrientation(LinearLayout.VERTICAL);
        screen.setBackgroundColor(Ui.BG);

        LinearLayout bar = Ui.bar(this);
        bar.addView(Ui.icon(this, R.drawable.ic_nav_back, "Back", v -> finish()));
        TextView title = Ui.barTitle(this);
        title.setText("PC Link & Virtual Phone");
        bar.addView(title);
        screen.addView(bar);
        screen.addView(Ui.rule(this));

        LinearLayout body = new LinearLayout(this);
        body.setOrientation(LinearLayout.VERTICAL);
        int pad = Ui.dp(this, 16);
        body.setPadding(pad, pad, pad, pad * 2);

        body.addView(Ui.note(this, "Connect your phone to awdesk over Wi-Fi, Mesh, or Tunnel — "
                + "no USB cable, no Developer Options. Point your phone camera at the QR code in "
                + "awdesk → Virtual Phone to pair."));

        LinearLayout connCard = Ui.card(this);
        statusView = Ui.text(this, "Checking link…", 15, Ui.INK);
        statusView.setPadding(0, Ui.dp(this, 6), 0, Ui.dp(this, 8));
        connCard.addView(statusView);
        connCard.addView(Ui.action(this, "Connect / Reconnect to PC", v -> {
            startForegroundService(new Intent(this, PhoneLinkService.class).setAction(PhoneLinkService.ACTION_START));
            refreshState();
        }));
        connCard.addView(Ui.action(this, "Disconnect PC Link", v -> {
            startService(new Intent(this, PhoneLinkService.class).setAction(PhoneLinkService.ACTION_STOP));
            refreshState();
        }));
        body.addView(connCard);

        body.addView(Ui.section(this, "Permissions (one tap each)"));
        LinearLayout permCard = Ui.card(this);

        notifView = Ui.note(this, "");
        permCard.addView(Ui.action(this, "1. Notifications → Fairies", v -> {
            try { startActivity(new Intent(Settings.ACTION_NOTIFICATION_LISTENER_SETTINGS)); } catch (Exception ignored) {}
        }));
        permCard.addView(notifView);

        ctrlView = Ui.note(this, "");
        permCard.addView(Ui.action(this, "2. Remote touch & keyboard", v -> {
            try { startActivity(new Intent(Settings.ACTION_ACCESSIBILITY_SETTINGS)); } catch (Exception ignored) {}
        }));
        permCard.addView(ctrlView);

        screenView = Ui.note(this, "");
        permCard.addView(Ui.action(this, "3. Share screen to Virtual Phone", v -> requestScreenCapture()));
        permCard.addView(screenView);
        body.addView(permCard);

        ScrollView scroll = new ScrollView(this);
        scroll.addView(body);
        screen.addView(scroll, new LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, 0, 1f));
        setContentView(screen);
        Edge.fit(screen);

        handleIntent(getIntent());
    }

    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        setIntent(intent);
        handleIntent(intent);
    }

    @Override
    protected void onResume() {
        super.onResume();
        refreshState();
    }

    private void handleIntent(Intent intent) {
        if (intent == null) return;
        Uri data = intent.getData();
        if (data != null && "aither".equals(data.getScheme()) && "pair".equals(data.getHost())) {
            pairFromQr(data.toString());
            return;
        }
        if (intent.getBooleanExtra(EXTRA_REQUEST_SCREEN, false) && !autoAskedScreen) {
            autoAskedScreen = true;
            requestScreenCapture();
        }
    }

    private void requestScreenCapture() {
        MediaProjectionManager mpm = (MediaProjectionManager) getSystemService(Context.MEDIA_PROJECTION_SERVICE);
        if (mpm != null) {
            startActivityForResult(mpm.createScreenCaptureIntent(), REQ_PROJECTION);
        }
    }

    @Override
    protected void onActivityResult(int req, int res, Intent data) {
        super.onActivityResult(req, res, data);
        if (req == REQ_PROJECTION && res == RESULT_OK && data != null) {
            Intent svc = new Intent(this, PhoneLinkService.class)
                    .setAction(PhoneLinkService.ACTION_PROJECTION)
                    .putExtra(PhoneLinkService.EXTRA_RESULT_CODE, res)
                    .putExtra(PhoneLinkService.EXTRA_RESULT_DATA, data);
            startForegroundService(svc);
            refreshState();
        }
    }

    private void pairFromQr(String uri) {
        Config cfg = new Config(this);
        String refused = DeviceLink.childRefusal(cfg.profileKind(), cfg.childDevice());
        if (refused != null) {
            statusView.setText(refused);
            return;
        }
        PhoneLinkProtocol.PairQr qr = PhoneLinkProtocol.PairQr.parse(uri);
        if (qr == null) {
            statusView.setText("Invalid Aither QR code — click New QR code on your PC and scan again.");
            return;
        }
        statusView.setText("Pairing with " + qr.deskName + "…");
        new Thread(() -> {
            String err = performQrPair(qr);
            main.post(() -> {
                if (err == null) {
                    statusView.setText("Paired with " + qr.deskName + "! Connecting…");
                    startForegroundService(new Intent(this, PhoneLinkService.class).setAction(PhoneLinkService.ACTION_START));
                } else {
                    statusView.setText("Pairing failed: " + err);
                }
                refreshState();
            });
        }, "aither-qr-pair").start();
    }

    /** Calls POST /link/pair-qr across LAN IPs -> Tailscale -> Cloudflare Tunnel. Returns null on success. */
    private String performQrPair(PhoneLinkProtocol.PairQr qr) {
        DeskLinkBridge.SignedHello signed = DeskLinkBridge.signWithPubForService(this, qr.deskId, true);
        if (signed == null || signed.header == null || signed.header.isEmpty()
                || !PhoneLinkProtocol.validPubHex(signed.pubHex)) {
            return "Could not initialize local Ed25519 device key — please try scanning again.";
        }
        String hello = signed.header;
        String body = PhoneLinkProtocol.buildPairQrBody(
                qr.code, Build.MODEL == null ? "Android" : Build.MODEL, signed.pubHex);

        String lastErr = "PC unreachable on Wi-Fi, Mesh, or Tunnel";
        for (String host : qr.directHosts()) {
            try {
                PhoneLinkProtocol.HttpReply r = PhoneLinkProtocol.httpPostDirect(
                        host, qr.port, PhoneLinkProtocol.PAIR_QR_PATH, hello, body, 3000);
                if (r.status == 200) {
                    savePairedDesk(qr);
                    return null;
                }
                lastErr = "HTTP " + r.status + ": " + r.body;
            } catch (Exception e) {
                lastErr = e.getMessage() == null ? e.getClass().getSimpleName() : e.getMessage();
            }
        }

        if (!qr.meshAddr.isEmpty()) {
            String cookie = CookieManager.getInstance().getCookie("https://tunnel.aitherium.com");
            if (cookie != null && !cookie.isEmpty()) {
                HttpURLConnection c = null;
                try {
                    URL u = new URL(DeskLink.REMOTE_BASE + qr.meshAddr + PhoneLinkProtocol.PAIR_QR_PATH);
                    c = (HttpURLConnection) u.openConnection();
                    c.setRequestMethod("POST");
                    c.setConnectTimeout(4000);
                    c.setReadTimeout(8000);
                    c.setDoOutput(true);
                    c.setRequestProperty("Content-Type", "application/json");
                    c.setRequestProperty("Cookie", cookie);
                    c.setRequestProperty(DeskLink.HEADER, hello);
                    try (OutputStream o = c.getOutputStream()) {
                        o.write(body.getBytes(StandardCharsets.UTF_8));
                    }
                    int st = c.getResponseCode();
                    if (st == 200) {
                        savePairedDesk(qr);
                        return null;
                    }
                    lastErr = "Tunnel HTTP " + st;
                } catch (Exception e) {
                    lastErr = "Tunnel: " + e.getMessage();
                } finally {
                    if (c != null) c.disconnect();
                }
            }
        }
        return lastErr;
    }

    private void savePairedDesk(PhoneLinkProtocol.PairQr qr) {
        SharedPreferences p = getApplicationContext().getSharedPreferences("desklink", MODE_PRIVATE);
        p.edit()
                .putString("desk_id", qr.deskId)
                .putString("desk_name", qr.deskName)
                .putString("lan_addrs", String.join(",", qr.lanAddrs))
                .putString("mesh_addr", qr.meshAddr)
                .putInt("port", qr.port)
                .apply();
    }

    private void refreshState() {
        SharedPreferences p = getApplicationContext().getSharedPreferences("desklink", MODE_PRIVATE);
        String name = p.getString("desk_name", "");
        String id = p.getString("desk_id", "");
        if (!id.isEmpty()) {
            statusView.setText((name.isEmpty() ? id : name) + " · " + PhoneLinkService.statusText);
        }
        notifView.setText(PhoneNoticeBridgeService.isEnabled()
                ? "Active — phone notifications fly out as Fairy Decision Cards on your PC."
                : "Off — tap above and allow Aither under Notification access.");
        ctrlView.setText(PhoneControlService.isEnabled()
                ? "Active — click, swipe, and type inside awdesk Virtual Phone."
                : "Off — tap above and enable Aither Virtual Phone Control under Accessibility.");
        screenView.setText(PhoneLinkService.streaming
                ? "Live — streaming 60fps H.264 to awdesk Virtual Phone."
                : "Ready — tap above to mirror your phone screen into awdesk.");
    }
}
