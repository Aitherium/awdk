package com.aitherium.aither;

import android.content.Context;
import android.content.Intent;
import android.content.IntentFilter;
import android.content.SharedPreferences;
import android.os.BatteryManager;
import android.os.Build;
import android.os.PowerManager;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.File;
import java.io.FileInputStream;
import java.security.MessageDigest;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.HashMap;
import java.util.List;
import java.util.Map;

/**
 * The device half of the command channel (Identity's identity_node_commands, adk's
 * node_commands): what the owner can ask this phone to do from their device page.
 *
 * The language is CLOSED and enforced here, whatever the server sent: a command runs only
 * when its HMAC-SHA256 over the canonical fields checks out against this phone's key,
 * it names this phone, it has not expired, its id was never run here, and its verb and
 * arguments are in {@link #VERBS}. There is no shell, path, URL or free text. A result is
 * signed with the same key, so Identity can tell it came from this phone.
 */
final class Commands {
    static final String[] SIGNED = {"id", "tenant_id", "node_id", "verb", "args", "issued_by",
            "issued_at", "expires_at"};
    static final String[] RESULT = {"id", "node_id", "ok", "output"};
    static final int SEEN_MAX = 200;

    /** Marks an argument whose value is checked by a rule ({@link #argOk}), not a list. */
    static final List<String> OPEN = new ArrayList<>();

    /** verb -> argument -> allowed values. Everything else is refused. */
    static final Map<String, Map<String, List<String>>> VERBS = new HashMap<>();

    static {
        Map<String, List<String>> none = new HashMap<>();
        Map<String, List<String>> via = new HashMap<>();
        via.put("via", Arrays.asList("lan", "tunnel", "local"));
        VERBS.put("collect-diagnostics", none);
        VERBS.put("lend-on", via);
        VERBS.put("lend-off", none);
        VERBS.put("refresh-app", none);
        VERBS.put("grants-refresh", none); // GrantsRefresh.java
        VERBS.put("update-model", none);
        VERBS.put("check-update", none);
        VERBS.put("update", none); // the adk name for the same thing: check, then prompt
        // Install or update ONE closed-allowlist first-party family app (FamilyApps.java).
        Map<String, List<String>> app = new HashMap<>();
        app.put("app", FamilyApps.ALLOWED);
        VERBS.put("install-app", app);
        // Lend RAM to the pooled model over the mesh (MeshLend, MeshLendService). gb is the
        // one open-ended argument: a decimal "1".."256" checked by MeshLend.gbOk, not a list.
        Map<String, List<String>> gb = new HashMap<>();
        gb.put("gb", OPEN);
        VERBS.put("mesh-lend-on", gb);
        VERBS.put("mesh-lend-off", none);
        // "Help my fleet" (WorkerService): both arguments optional, closed lists checked by
        // Worker.argOk; this phone serves only its own model, so another model is refused.
        Map<String, List<String>> worker = new HashMap<>();
        worker.put("parallel", Worker.PARALLEL);
        worker.put("model", Worker.MODELS);
        VERBS.put("worker-on", worker);
        VERBS.put("worker-off", none);
        // Home Presence & Lost Device Finder (HomePresenceClient): closed zero-arg verbs
        VERBS.put("find-device", none);
        VERBS.put("locate-now", none);
    }

    /** Is {@code v} an allowed value of {@code verb}'s argument {@code k}? */
    static boolean argOk(String verb, String k, Object v, List<String> vals) {
        if (vals == OPEN) return "mesh-lend-on".equals(verb) && "gb".equals(k) && MeshLend.gbOk(v);
        if ("worker-on".equals(verb)) return Worker.argOk(k, v); // strings only, never a number
        return vals.contains(String.valueOf(v));
    }

    private final Context ctx;
    private final NodeLink node;
    private final Config cfg;

    Commands(Context c, NodeLink n) {
        ctx = c;
        node = n;
        cfg = new Config(c);
    }

    /** Why {@code cmd} may not run here, or "" when it may. */
    static String refuse(JSONObject cmd, String keyHex, String nodeId, long nowS, List<String> seen) {
        if (cmd == null) return "not an object";
        if (keyHex == null || keyHex.isEmpty()) return "no command key on this device";
        String expect;
        try {
            expect = Canon.hmac(keyHex, Canon.fields(cmd, SIGNED));
        } catch (Canon.NotCanonical e) {
            return "not canonical: " + e.getMessage();
        }
        if (!Canon.same(expect, cmd.optString("sig", ""))) return "bad signature";
        if (!nodeId.equals(cmd.optString("node_id", ""))) return "addressed to another device";
        Object exp = cmd.opt("expires_at");
        long expires = exp instanceof Integer || exp instanceof Long ? ((Number) exp).longValue() : 0;
        if (expires <= nowS) return "expired";
        if (seen.contains(cmd.optString("id", ""))) return "already run";
        String verb = cmd.optString("verb", "");
        Map<String, List<String>> allowed = VERBS.get(verb);
        if (allowed == null) return "verb not allowed on this device";
        Object a = cmd.opt("args");
        if (a != null && a != JSONObject.NULL && !(a instanceof JSONObject)) return "bad args";
        JSONObject args = a instanceof JSONObject ? (JSONObject) a : new JSONObject();
        for (java.util.Iterator<String> it = args.keys(); it.hasNext(); ) {
            String k = it.next();
            List<String> vals = allowed.get(k);
            if (vals == null || !argOk(verb, k, args.opt(k), vals)) {
                return "argument not allowed for " + verb;
            }
        }
        for (Map.Entry<String, List<String>> e : allowed.entrySet()) {
            // an open argument is required: mesh-lend-on without gb lends nothing
            if (e.getValue() == OPEN && !args.has(e.getKey())) return "argument missing for " + verb;
        }
        return "";
    }

    static JSONObject signResult(String keyHex, JSONObject result) throws Exception {
        result.put("sig", Canon.hmac(keyHex, Canon.fields(result, RESULT)));
        return result;
    }

    /**
     * Verify, run and sign one delivered command. Null when there is nothing to report:
     * a command Identity could not have signed for this phone gets no answer (a result
     * would need this phone's key, and the server records only signed ones anyway).
     */
    JSONObject handle(JSONObject cmd) {
        if (node.key().isEmpty()) return null; // nothing to check a signature with, or sign with
        SharedPreferences p = node.prefs();
        List<String> seen = seen(p);
        String why = refuse(cmd, node.key(), node.nodeId(), System.currentTimeMillis() / 1000, seen);
        String id = cmd == null ? "" : cmd.optString("id", "");
        if ("bad signature".equals(why) || "addressed to another device".equals(why)
                || id.isEmpty() || why.startsWith("not ") || "already run".equals(why)) {
            return null;
        }
        // remembered BEFORE it runs: a crash mid-verb must not make it run twice
        seen.add(id);
        while (seen.size() > SEEN_MAX) seen.remove(0);
        p.edit().putString("seen", new JSONArray(seen).toString()).commit();
        boolean ok;
        JSONObject out = new JSONObject();
        try {
            if (!why.isEmpty()) {
                ok = false;
                out.put("refused", why);
            } else {
                JSONObject args = cmd.optJSONObject("args");
                ok = run(cmd.getString("verb"), args == null ? new JSONObject() : args, out);
            }
        } catch (Exception e) {
            ok = false;
            try { out.put("error", e.getClass().getSimpleName()); } catch (Exception ignored) { /* */ }
        }
        try {
            JSONObject r = new JSONObject().put("id", id).put("node_id", node.nodeId())
                    .put("ok", ok).put("output", out);
            return signResult(node.key(), r);
        } catch (Exception e) {
            return null;
        }
    }

    private static List<String> seen(SharedPreferences p) {
        List<String> l = new ArrayList<>();
        try {
            JSONArray a = new JSONArray(p.getString("seen", "[]"));
            for (int i = 0; i < a.length(); i++) l.add(a.getString(i));
        } catch (Exception e) { /* empty */ }
        return l;
    }

    // ------------------------------------------------------------ the verbs

    private boolean run(String verb, JSONObject args, JSONObject out) throws Exception {
        switch (verb) {
            case "collect-diagnostics":
                diagnostics(out);
                return true;
            case "lend-on":
                return lend(true, out);
            case "lend-off":
                return lend(false, out);
            case "mesh-lend-on":
                // refuse() checked gb; parsed to an int here, so no server text reaches an argv
                return MeshLendService.start(ctx, Integer.parseInt(args.getString("gb")), out);
            case "mesh-lend-off":
                MeshLendService.stop(ctx, out);
                return true;
            case "worker-on":
                return workerOn(args, out);
            case "worker-off":
                cfg.set("worker_on", false);
                WorkerService.sync(ctx);
                WorkerService.report(out.put("state", "worker turned off"));
                return true;
            case "refresh-app":
                // the WebView is the activity's: it clears its cache the next time it is shown
                cfg.set("refresh_app", true);
                out.put("state", "AitherOS reloads fresh the next time it is opened");
                return true;
            case "grants-refresh":
                return GrantsRefresh.request(cfg, out);
            case "update-model":
                return model(out);
            case "check-update":
            case "update":
                Updater.Check c = new Updater(ctx).check(true);
                out.put("current", Config.VERSION).put("latest", c.latest).put("state", c.state);
                return c.ok;
            case "install-app":
                FamilyApps.Outcome fo = new FamilyApps(ctx).install(args.optString("app", ""));
                out.put("app", args.optString("app", ""))
                        .put("package", fo.packageName)
                        .put("version", fo.version)
                        .put("state", fo.state);
                return fo.ok;
            case "find-device":
                HomePresenceClient.ringLostDevice(ctx);
                HomePresenceClient.checkIn(ctx, true);
                out.put("state", "ringing device and updated location");
                return true;
            case "locate-now": {
                JSONObject locReply = HomePresenceClient.checkIn(ctx, false);
                out.put("state", locReply == null ? "checked_in_offline" : locReply.optString("presence_state", "ok"));
                return true;
            }
            default:
                return false;
        }
    }

    private void diagnostics(JSONObject out) throws Exception {
        Intent bat = ctx.registerReceiver(null, new IntentFilter(Intent.ACTION_BATTERY_CHANGED));
        int level = bat == null ? -1 : bat.getIntExtra(BatteryManager.EXTRA_LEVEL, -1);
        int plugged = bat == null ? 0 : bat.getIntExtra(BatteryManager.EXTRA_PLUGGED, 0);
        PowerManager pm = ctx.getSystemService(PowerManager.class);
        out.put("app_version", Config.VERSION)
                .put("android_sdk", Build.VERSION.SDK_INT)
                .put("model", Build.MANUFACTURER + " " + Build.MODEL)
                .put("battery_pct", level)
                .put("charging", plugged != 0)
                .put("thermal_status", pm.getCurrentThermalStatus())
                .put("lend_enabled", cfg.enabled())
                .put("lend_paired", cfg.paired())
                .put("lend_state", HolderService.reason)
                .put("local_ai", cfg.llmEnabled())
                .put("local_ai_blocked", cfg.localAiBlocked())
                .put("local_ai_state", LlmService.reason)
                .put("model_ready", node.modelReady())
                .put("household_checkin", HeartbeatJob.last)
                .put("profile_kind", cfg.profileKind())
                .put("update_state", Updater.last)
                .put("mesh_lend", MeshLendService.report(new JSONObject().put("state", MeshLendService.state)))
                .put("worker", WorkerService.report(new JSONObject()));
        // who installed this app and owns its updates, and the last installer status code
        JSONObject upd = new JSONObject();
        Updater.diagnostics(ctx, upd);
        out.put("update", upd);
    }

    /** worker-on: refuse() checked the arguments; this phone serves only its own model. */
    private boolean workerOn(JSONObject args, JSONObject out) throws Exception {
        String model = args.optString("model", Worker.PHONE_MODEL);
        if (!Worker.PHONE_MODEL.equals(model)) {
            out.put("state", "this phone serves only " + Worker.PHONE_MODEL);
            return false;
        }
        if (cfg.childDevice()) {
            out.put("state", "never on a child's phone");
            return false;
        }
        if (args.has("parallel")) cfg.set("worker_parallel", Integer.parseInt(args.getString("parallel")));
        cfg.set("worker_on", true);
        WorkerService.sync(ctx);
        WorkerService.report(out.put("state", "worker turned on (" + cfg.workerParallel()
                + " parallel jobs; it serves once the phone's own conditions hold)"));
        out.put("state_now", WorkerService.state);
        return true;
    }

    private boolean lend(boolean on, JSONObject out) throws Exception {
        if (on && cfg.relay().isEmpty()) {
            out.put("state", "this phone has no workspace relay; pair it for lending first");
            return false;
        }
        cfg.set("enabled", on);
        Intent i = new Intent(ctx, HolderService.class);
        try {
            if (on) ctx.startForegroundService(i);
            else ctx.startService(i.setAction("stop"));
            out.put("state", on ? "lending turned on" : "lending turned off");
        } catch (RuntimeException e) {
            // Android may refuse to start a service from the background: the setting
            // holds, and the service follows it the next time Aither runs.
            out.put("state", (on ? "on" : "off") + " from the next time Aither runs ("
                    + e.getClass().getSimpleName() + ")");
        }
        return true;
    }

    /** Check the model against its pin; a damaged copy is removed and fetched again on use. */
    private boolean model(JSONObject out) throws Exception {
        File m = new File(ctx.getFilesDir(), "models/" + LlmService.MODEL_FILE);
        out.put("pinned_sha256", LlmService.MODEL_SHA256);
        if (!m.exists()) {
            out.put("state", "not downloaded yet; it downloads on first use");
            return true;
        }
        MessageDigest md = MessageDigest.getInstance("SHA-256");
        try (FileInputStream in = new FileInputStream(m)) {
            byte[] b = new byte[1 << 16];
            int n;
            while ((n = in.read(b)) > 0) md.update(b, 0, n);
        }
        StringBuilder hex = new StringBuilder();
        for (byte x : md.digest()) hex.append(String.format("%02x", x & 0xff));
        if (LlmService.MODEL_SHA256.equals(hex.toString())) {
            out.put("state", "the model on this phone matches its pin");
            return true;
        }
        boolean gone = m.delete();
        out.put("state", gone ? "the model did not match its pin; removed, it downloads again on use"
                : "the model did not match its pin and could not be removed");
        return gone;
    }
}
