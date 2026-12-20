package com.aitherium.aither;

import android.app.Activity;
import android.content.Intent;
import android.net.Uri;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.text.InputType;
import android.view.Gravity;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;
import android.widget.Toast;

import java.util.ArrayList;
import java.util.List;

/**
 * Native AitherMesh Voice & Posture screen on the phone: discovers every live node on the
 * owner's fleet dynamically (over Tailscale hub, Aitherium cloud relay, or Identity), picks
 * which online node answers Ask Aither, switches hardware-adaptive model postures in one tap,
 * and pairs via QR link (aither://mesh?hub=...&token=...).
 */
public class MeshActivity extends Activity {
    private MeshClient mesh;
    private final Handler main = new Handler(Looper.getMainLooper());
    private LinearLayout targetList;
    private LinearLayout nodeList;
    private LinearLayout postureList;
    private TextView nodeNote;
    private TextView targetNote;
    private TextView postureNote;
    private EditText hubInput;
    private EditText fallbackInput;
    private EditText tokenInput;
    private List<MeshClient.NodeInfo> latestNodes = new ArrayList<>();

    @Override
    protected void onCreate(Bundle b) {
        super.onCreate(b);
        mesh = new MeshClient(this);
        if (!mesh.allowed()) {
            Toast.makeText(this, "AitherMesh controls are only for adult devices.", Toast.LENGTH_LONG).show();
            finish();
            return;
        }
        handleUri(getIntent());
        latestNodes = mesh.cachedNodes();

        LinearLayout screen = new LinearLayout(this);
        screen.setOrientation(LinearLayout.VERTICAL);
        screen.setBackgroundColor(Ui.BG);

        LinearLayout bar = Ui.bar(this);
        bar.addView(Ui.icon(this, R.drawable.ic_nav_back, "Back", v -> finish()));
        TextView title = Ui.barTitle(this);
        title.setText("AitherMesh nodes & voice");
        bar.addView(title);
        bar.addView(Ui.icon(this, R.drawable.ic_nav_refresh, "Refresh nodes", v -> refreshNodes(true)));
        screen.addView(bar);
        screen.addView(Ui.rule(this));

        LinearLayout col = new LinearLayout(this);
        col.setOrientation(LinearLayout.VERTICAL);
        int pad = Ui.dp(this, 16);
        col.setPadding(pad, pad / 2, pad, pad * 2);
        col.addView(Ui.note(this, "Route voice and hardware-adaptive model postures across whichever nodes in your fleet are currently online. Offline nodes are bypassed automatically."));

        // ---- Voice target
        col.addView(Ui.section(this, "Ask Aither voice target"));
        LinearLayout targetCard = Ui.card(this);
        targetNote = Ui.note(this, "Active target: " + MeshRemote.nodeLabel(mesh.target()));
        targetCard.addView(targetNote);
        targetList = new LinearLayout(this);
        targetList.setOrientation(LinearLayout.VERTICAL);
        targetCard.addView(targetList);
        targetCard.addView(Ui.action(this, "Open Ask Aither now", v ->
                startActivity(new Intent(this, AssistActivity.class))));
        col.addView(targetCard);

        // ---- Live mesh nodes
        col.addView(Ui.section(this, "Live AitherMesh nodes"));
        LinearLayout nodesCard = Ui.card(this);
        nodeNote = Ui.note(this, mesh.paired() ? "Checking live mesh nodes…" : "Sign in to Aitherium or pair a mesh hub below.");
        nodesCard.addView(nodeNote);
        nodeList = new LinearLayout(this);
        nodeList.setOrientation(LinearLayout.VERTICAL);
        nodesCard.addView(nodeList);
        nodesCard.addView(Ui.action(this, "Refresh node status", v -> refreshNodes(true)));
        col.addView(nodesCard);

        // ---- Model posture switcher
        col.addView(Ui.section(this, "Switch model posture"));
        LinearLayout posCard = Ui.card(this);
        postureNote = Ui.note(this, "");
        posCard.addView(postureNote);
        postureList = new LinearLayout(this);
        postureList.setOrientation(LinearLayout.VERTICAL);
        posCard.addView(postureList);
        col.addView(posCard);

        // ---- Hub pairing
        col.addView(Ui.section(this, "Mesh hub pairing (optional direct LAN/Tailscale)"));
        LinearLayout pairCard = Ui.card(this);
        pairCard.addView(Ui.note(this, "Optional: paste a private Tailscale/LAN voice-hub URL and token for zero-hop direct routing. Leave blank to use Aitherium cloud relay."));
        hubInput = field("Primary hub (e.g. https://100.64.x.y:9448)", mesh.primaryHub(), false);
        fallbackInput = field("Fallback hub (optional)", mesh.fallbackHub(), false);
        tokenInput = field("Mesh bearer token (or paste full QR URL)", mesh.token(), true);
        pairCard.addView(hubInput);
        pairCard.addView(fallbackInput);
        pairCard.addView(tokenInput);
        pairCard.addView(Ui.action(this, "Save & test connection", v -> savePairing()));
        col.addView(pairCard);

        ScrollView scroll = new ScrollView(this);
        scroll.addView(col);
        screen.addView(scroll, new LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, 0, 1f));
        setContentView(screen);
        Edge.fit(screen);

        renderTargets();
        renderPostures();
        if (mesh.paired()) refreshNodes(false);
    }

    @Override
    protected void onNewIntent(Intent i) {
        super.onNewIntent(i);
        if (handleUri(i)) {
            if (hubInput != null) hubInput.setText(mesh.primaryHub());
            if (tokenInput != null) tokenInput.setText(mesh.token());
            renderTargets();
            renderPostures();
            refreshNodes(true);
        }
    }

    private boolean handleUri(Intent i) {
        Uri u = i == null ? null : i.getData();
        if (u == null) return false;
        if (mesh.acceptPairUri(u)) {
            Toast.makeText(this, "Paired AitherMesh hub: " + mesh.primaryHub(), Toast.LENGTH_LONG).show();
            return true;
        }
        return false;
    }

    private void renderTargets() {
        if (targetList == null || targetNote == null) return;
        targetNote.setText("Active target: " + MeshRemote.nodeLabel(mesh.target()));
        targetList.removeAllViews();
        String[][] base = {
            {"auto", "Auto (best online mesh node)"},
            {"cloud", "Cloud (anywhere)"},
            {"phone", "This phone (on-device AI)"},
        };
        for (String[] t : base) {
            targetList.addView(Ui.action(this, t[1], v -> selectTarget(t[0], t[1])));
        }
        for (MeshClient.NodeInfo n : latestNodes) {
            if (!n.online || !MeshRemote.validNode(n.id)) continue;
            String label = n.name + (n.posture.isEmpty() ? " (online)" : " · " + n.posture);
            targetList.addView(Ui.action(this, label, v -> selectTarget(n.id, n.name)));
        }
    }

    private void selectTarget(String id, String displayName) {
        mesh.setTarget(id);
        renderTargets();
        renderPostures();
        Toast.makeText(this, "Voice target: " + displayName, Toast.LENGTH_SHORT).show();
    }

    private void renderPostures() {
        if (postureList == null || postureNote == null) return;
        List<MeshRemote.PeerSummary> peers = mesh.cachedPeerSummaries();
        String targetNode = MeshRemote.resolvePostureTarget(mesh.target(), peers);
        postureNote.setText("Applies to: " + MeshRemote.nodeLabel(targetNode)
                + ("auto".equals(targetNode) ? " (first online node)" : ""));
        postureList.removeAllViews();

        MeshRemote.PeerSummary peer = MeshRemote.findPeer(peers, targetNode);
        if (peer != null && !peer.availablePostures.isEmpty()) {
            for (String pId : peer.availablePostures) {
                if (!MeshRemote.validDynamicPosture(pId)) continue;
                String lbl = MeshRemote.postureLabel(pId);
                String text = lbl.equals(pId) ? pId : (lbl + " (" + pId + ")");
                postureList.addView(Ui.action(this, text, v -> applyPosture(pId)));
            }
            return;
        }
        for (String[] p : MeshRemote.QUICK_POSTURES) {
            postureList.addView(Ui.action(this, p[1] + " (" + p[0] + ")", v -> applyPosture(p[0])));
        }
    }

    private EditText field(String hint, String value, boolean secret) {
        EditText e = new EditText(this);
        e.setHint(hint);
        e.setText(value);
        e.setTextColor(Ui.INK);
        e.setHintTextColor(Ui.FAINT);
        e.setTextSize(14);
        e.setSingleLine(true);
        e.setBackground(Ui.round(this, Ui.RAISED, Ui.RADIUS_SM, Ui.LINE));
        int p = Ui.dp(this, 10);
        e.setPadding(p, p, p, p);
        e.setInputType(secret
                ? (InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_VISIBLE_PASSWORD)
                : (InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_URI));
        LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT);
        lp.bottomMargin = Ui.dp(this, 8);
        e.setLayoutParams(lp);
        return e;
    }

    private void savePairing() {
        String tok = tokenInput.getText().toString().trim();
        // Allow pasting a full QR pairing URL directly into the token field
        if (tok.startsWith("https://") || tok.startsWith("aither://")) {
            MeshRemote.Pair pair = MeshRemote.parsePairUrl(tok);
            if (pair == null) {
                Toast.makeText(this, "Invalid AitherMesh pairing URL.", Toast.LENGTH_LONG).show();
                return;
            }
            hubInput.setText(pair.hub);
            tokenInput.setText(pair.token);
            tok = pair.token;
        }
        if (!mesh.saveConfig(hubInput.getText().toString(), fallbackInput.getText().toString(), tok)) {
            Toast.makeText(this, "Need a private Tailscale/LAN https:// hub URL and valid token.", Toast.LENGTH_LONG).show();
            return;
        }
        renderTargets();
        renderPostures();
        Toast.makeText(this, "Saved. Testing AitherMesh…", Toast.LENGTH_SHORT).show();
        refreshNodes(true);
    }

    private void refreshNodes(boolean forceProbe) {
        nodeNote.setText("Probing live AitherMesh nodes…");
        nodeList.removeAllViews();
        new Thread(() -> {
            String[] err = {""};
            List<MeshClient.NodeInfo> nodes = mesh.fetchNodes(err, forceProbe);
            main.post(() -> {
                if (isDestroyed()) return;
                latestNodes = nodes != null ? nodes : new ArrayList<>();
                nodeList.removeAllViews();
                renderTargets();
                renderPostures();
                if (!err[0].isEmpty()) {
                    nodeNote.setText(err[0]);
                    return;
                }
                if (latestNodes.isEmpty()) {
                    nodeNote.setText("Connected, but no peers reported.");
                    return;
                }
                int onlineCount = 0;
                for (MeshClient.NodeInfo n : latestNodes) if (n.online) onlineCount++;
                nodeNote.setText(onlineCount + " online / " + latestNodes.size() + " discovered node(s):");
                for (MeshClient.NodeInfo n : latestNodes) {
                    TextView row = Ui.text(this, (n.online ? "● " : "○ ") + n.summary(), 14, n.online ? Ui.INK : Ui.FAINT);
                    row.setPadding(0, Ui.dp(this, 6), 0, Ui.dp(this, 6));
                    row.setGravity(Gravity.START);
                    row.setOnClickListener(v -> {
                        if (!n.online) {
                            Toast.makeText(this, n.name + " is offline; keeping live routing.", Toast.LENGTH_SHORT).show();
                            return;
                        }
                        if (MeshRemote.validNode(n.id)) {
                            selectTarget(n.id, n.name);
                        }
                    });
                    nodeList.addView(row);
                }
            });
        }, "aither-mesh-nodes").start();
    }

    private void applyPosture(String posture) {
        String node = MeshRemote.resolvePostureTarget(mesh.target(), mesh.cachedPeerSummaries());
        postureNote.setText("Applying " + posture + " on " + MeshRemote.nodeLabel(node) + "…");
        new Thread(() -> {
            MeshClient.PostureResult res = mesh.setPosture(posture, node);
            main.post(() -> {
                if (isDestroyed()) return;
                postureNote.setText((res.ok ? "Applied: " : "Failed: ") + res.detail);
                if (res.ok) refreshNodes(false);
            });
        }, "aither-mesh-posture").start();
    }
}
