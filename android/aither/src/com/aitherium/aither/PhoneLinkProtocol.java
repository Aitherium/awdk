package com.aitherium.aither;

import java.io.ByteArrayOutputStream;
import java.io.EOFException;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.InetSocketAddress;
import java.net.Socket;
import java.net.URLDecoder;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.util.ArrayList;
import java.util.Base64;
import java.util.Collections;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

/**
 * Pure-Java protocol core for zero-ADB Aither Phone Link (runs on desktop JVM in
 * test/PhoneLinkProtocolCheck.java with zero Android imports).
 *
 * Covers:
 *   1. `aither://pair?v=1&d=<deskId>&n=<name>&a=<lanIps>&m=<meshIp>&p=<port>&c=<code>` parsing & validation.
 *   2. Exact 13-byte H.264 Annex-B video packet header matching awdesk's phone-stream.cjs.
 *   3. Spec-compliant RFC 6455 WebSocket client framing (masked C->S, unmasked S->C).
 *   4. Raw-socket HTTP/1.1 POST strictly to validated private LAN / Tailscale IPv4s
 *      (keeps network_security_config.xml cleartextTrafficPermitted="false" intact!).
 */
final class PhoneLinkProtocol {
    static final String WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11";
    static final String SCREEN_PATH = "/link/screen";
    static final String PAIR_QR_PATH = "/link/pair-qr";
    static final int VIDEO_HEADER_BYTES = 13;
    static final int MAX_WS_FRAME_BYTES = 4 * 1024 * 1024;
    static final int MAX_SYNC_APPS = 120;
    static final int MAX_SYNC_FRAME_BYTES = 900 * 1024;
    static final int APP_ICON_PX = 48;
    static final int MAX_ICON_B64_CHARS = 12 * 1024;

    private PhoneLinkProtocol() {}

    /** Valid Android package identifier matching phone-stream.cjs PKG_RE. */
    static boolean validPackageName(String pkg) {
        if (pkg == null || pkg.isEmpty() || pkg.length() > 160) return false;
        char first = pkg.charAt(0);
        if (!((first >= 'A' && first <= 'Z') || (first >= 'a' && first <= 'z'))) return false;
        for (int i = 1; i < pkg.length(); i++) {
            char c = pkg.charAt(i);
            boolean ok = (c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z')
                    || (c >= '0' && c <= '9') || c == '_' || c == '.';
            if (!ok) return false;
        }
        return true;
    }

    /** Valid 64-character hex Ed25519 raw public key matching phone-link.cjs PUB_HEX. */
    static boolean validPubHex(String pub) {
        if (pub == null) return false;
        String s = pub.trim();
        if (s.length() != 64) return false;
        for (int i = 0; i < 64; i++) {
            char c = s.charAt(i);
            boolean hex = (c >= '0' && c <= '9') || (c >= 'a' && c <= 'f') || (c >= 'A' && c <= 'F');
            if (!hex) return false;
        }
        return true;
    }

    /**
     * Build the JSON body for {@code POST /link/pair-qr}. Includes the phone's 64-hex Ed25519
     * {@code pub} key alongside {@code code} and {@code model} so zero-account offline LAN QR
     * pairing works without cloud Identity.
     */
    static String buildPairQrBody(String code, String model, String pubHex) {
        String cleanModel = (model == null || model.trim().isEmpty()) ? "Android" : model.trim();
        if (cleanModel.length() > 60) cleanModel = cleanModel.substring(0, 60);
        StringBuilder sb = new StringBuilder(160);
        sb.append("{\"code\":").append(jsonStr(code == null ? "" : code.trim()));
        sb.append(",\"model\":").append(jsonStr(cleanModel));
        if (validPubHex(pubHex)) {
            sb.append(",\"pub\":").append(jsonStr(pubHex.trim().toLowerCase(java.util.Locale.ROOT)));
        }
        sb.append('}');
        return sb.toString();
    }

    /** Map Android ApplicationInfo.CATEGORY_* integer constants to awdesk App Drawer categories. */
    static String appCategoryName(int androidCategory) {
        switch (androidCategory) {
            case 0: return "game";
            case 1: return "audio";
            case 2: return "video";
            case 3: return "image";
            case 4: return "social";
            case 5: return "news";
            case 6: return "maps";
            case 7: return "productivity";
            case 8: return "accessibility";
            default: return "other";
        }
    }

    /** One installed launcher app entry for {@code apps.sync}. */
    static final class AppEntry {
        final String pkg;
        final String label;
        final String category;
        final String iconB64;

        AppEntry(String pkg, String label, String category, String iconB64) {
            this.pkg = pkg == null ? "" : pkg.trim();
            this.label = cleanLabel(label, this.pkg);
            this.category = cleanCategory(category);
            this.iconB64 = cleanIconB64(iconB64);
        }

        private static String cleanLabel(String raw, String fallbackPkg) {
            String s = raw == null ? "" : raw;
            StringBuilder sb = new StringBuilder();
            boolean lastSpace = false;
            for (int i = 0; i < s.length() && sb.length() < 80; i++) {
                char c = s.charAt(i);
                if (c < 0x20 || c == 0x7f) c = ' ';
                if (Character.isWhitespace(c)) {
                    if (sb.length() > 0 && !lastSpace) {
                        sb.append(' ');
                        lastSpace = true;
                    }
                } else {
                    sb.append(c);
                    lastSpace = false;
                }
            }
            String out = sb.toString().trim();
            if (!out.isEmpty()) return out;
            int dot = fallbackPkg.lastIndexOf('.');
            return dot >= 0 && dot + 1 < fallbackPkg.length() ? fallbackPkg.substring(dot + 1) : fallbackPkg;
        }

        private static String cleanCategory(String raw) {
            if (raw == null || raw.isEmpty()) return "other";
            StringBuilder sb = new StringBuilder();
            String lower = raw.toLowerCase(java.util.Locale.ROOT);
            for (int i = 0; i < lower.length() && sb.length() < 32; i++) {
                char c = lower.charAt(i);
                if ((c >= 'a' && c <= 'z') || (c >= '0' && c <= '9') || c == '_' || c == '-') sb.append(c);
            }
            return sb.length() == 0 ? "other" : sb.toString();
        }

        private static String cleanIconB64(String raw) {
            if (raw == null || raw.isEmpty() || raw.length() > MAX_ICON_B64_CHARS) return "";
            for (int i = 0; i < raw.length(); i++) {
                char c = raw.charAt(i);
                boolean ok = (c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z')
                        || (c >= '0' && c <= '9') || c == '+' || c == '/' || c == '=';
                if (!ok) return "";
            }
            return raw;
        }
    }

    /**
     * Build a bounded {@code {"kind":"apps.sync","apps":[...]}} frame matching phone-stream.cjs.
     * Deduplicates by package, sorts case-insensitively by label, caps count to {@code maxApps},
     * and guarantees total UTF-8 size stays at or below {@code maxBytes} (drops icons on later
     * entries first before truncating the app list).
     */
    static String buildAppsSyncJson(List<AppEntry> rawApps, int maxApps, int maxBytes) {
        int capApps = Math.max(0, maxApps);
        int capBytes = Math.max(64, maxBytes);
        Map<String, AppEntry> byPkg = new LinkedHashMap<>();
        if (rawApps != null) {
            for (AppEntry e : rawApps) {
                if (e == null || !validPackageName(e.pkg)) continue;
                if (!byPkg.containsKey(e.pkg)) byPkg.put(e.pkg, e);
            }
        }
        List<AppEntry> sorted = new ArrayList<>(byPkg.values());
        sorted.sort((a, b) -> {
            int cmp = a.label.compareToIgnoreCase(b.label);
            return cmp != 0 ? cmp : a.pkg.compareTo(b.pkg);
        });
        if (sorted.size() > capApps) {
            sorted = sorted.subList(0, capApps);
        }

        String prefix = "{\"kind\":\"apps.sync\",\"apps\":[";
        String suffix = "]}";
        StringBuilder sb = new StringBuilder(Math.min(capBytes, 8192));
        sb.append(prefix);
        int usedBytes = prefix.length() + suffix.length();
        boolean first = true;
        for (AppEntry app : sorted) {
            String fullItem = formatAppItem(app, app.iconB64);
            int fullBytes = fullItem.getBytes(StandardCharsets.UTF_8).length + (first ? 0 : 1);
            if (usedBytes + fullBytes <= capBytes) {
                if (!first) sb.append(',');
                sb.append(fullItem);
                usedBytes += fullBytes;
                first = false;
                continue;
            }
            // Over byte budget with icon: retry without icon so the app remains searchable/launchable
            if (!app.iconB64.isEmpty()) {
                String bareItem = formatAppItem(app, "");
                int bareBytes = bareItem.getBytes(StandardCharsets.UTF_8).length + (first ? 0 : 1);
                if (usedBytes + bareBytes <= capBytes) {
                    if (!first) sb.append(',');
                    sb.append(bareItem);
                    usedBytes += bareBytes;
                    first = false;
                    continue;
                }
            }
            break;
        }
        sb.append(suffix);
        return sb.toString();
    }

    private static String formatAppItem(AppEntry app, String iconB64) {
        return "{\"pkg\":" + jsonStr(app.pkg)
                + ",\"label\":" + jsonStr(app.label)
                + ",\"category\":" + jsonStr(app.category)
                + ",\"iconB64\":" + jsonStr(iconB64) + "}";
    }

    /** Private RFC 1918 IPv4 address (10/8, 172.16/12, 192.168/16). Refuses public IPs. */
    static boolean validLanAddr(String a) {
        if (a == null || !a.matches("\\d{1,3}\\.\\d{1,3}\\.\\d{1,3}\\.\\d{1,3}")) return false;
        String[] p = a.split("\\.");
        int[] o = new int[4];
        for (int i = 0; i < 4; i++) {
            o[i] = Integer.parseInt(p[i]);
            if (o[i] < 0 || o[i] > 255) return false;
        }
        return o[0] == 10
                || (o[0] == 172 && o[1] >= 16 && o[1] <= 31)
                || (o[0] == 192 && o[1] == 168);
    }

    /** Any direct private address the phone may dial over raw TCP: LAN or Tailscale CGNAT. */
    static boolean validDirectHost(String a) {
        return validLanAddr(a) || DeskLink.validMeshAddr(a);
    }

    /** Parsed and validated payload from an `aither://pair?...` QR code. */
    static final class PairQr {
        final String deskId;
        final String deskName;
        final List<String> lanAddrs;
        final String meshAddr;
        final int port;
        final String code;

        PairQr(String deskId, String deskName, List<String> lanAddrs, String meshAddr, int port, String code) {
            this.deskId = deskId;
            this.deskName = deskName;
            this.lanAddrs = Collections.unmodifiableList(lanAddrs);
            this.meshAddr = meshAddr;
            this.port = port;
            this.code = code;
        }

        /** Parse an `aither://pair?...` URI, or return null if invalid/untrusted. */
        static PairQr parse(String raw) {
            if (raw == null) return null;
            String s = raw.trim();
            if (!s.startsWith("aither://pair?")) return null;
            Map<String, String> q = parseQuery(s.substring("aither://pair?".length()));
            String d = q.getOrDefault("d", "");
            if (!DeskLink.validDeskId(d)) return null;
            String c = q.getOrDefault("c", "");
            if (!c.matches("[0-9a-fA-F]{16,64}")) return null;
            int p;
            try {
                p = Integer.parseInt(q.getOrDefault("p", String.valueOf(DeskLink.MESH_PORT)));
            } catch (NumberFormatException e) {
                return null;
            }
            if (p < 1024 || p > 65535) return null;
            List<String> lans = new ArrayList<>();
            String a = q.getOrDefault("a", "");
            if (!a.isEmpty()) {
                for (String item : a.split(",")) {
                    String ip = item.trim();
                    if (validLanAddr(ip) && !lans.contains(ip) && lans.size() < 4) lans.add(ip);
                }
            }
            String m = q.getOrDefault("m", "").trim();
            if (!DeskLink.validMeshAddr(m)) m = "";
            if (lans.isEmpty() && m.isEmpty()) return null;
            String n = q.getOrDefault("n", "Your PC").trim();
            if (n.isEmpty()) n = "Your PC";
            if (n.length() > 48) n = n.substring(0, 48);
            return new PairQr(d, n, lans, m, p, c.toLowerCase(java.util.Locale.ROOT));
        }

        /** Ordered list of direct IPv4 hosts to try (LAN first, then Tailscale mesh). */
        List<String> directHosts() {
            List<String> out = new ArrayList<>(lanAddrs);
            if (!meshAddr.isEmpty() && !out.contains(meshAddr)) out.add(meshAddr);
            return out;
        }
    }

    static Map<String, String> parseQuery(String query) {
        Map<String, String> out = new LinkedHashMap<>();
        if (query == null || query.isEmpty()) return out;
        for (String pair : query.split("&")) {
            int eq = pair.indexOf('=');
            if (eq <= 0) continue;
            try {
                String k = URLDecoder.decode(pair.substring(0, eq), "UTF-8");
                String v = URLDecoder.decode(pair.substring(eq + 1), "UTF-8");
                out.put(k, v);
            } catch (Exception ignored) {
                // skip malformed query part
            }
        }
        return out;
    }

    /**
     * Exact 13-byte binary header + Annex-B H.264 payload matching electron/phone-stream.cjs:
     *   [0]      uint8  flags (bit 0 = config SPS/PPS, bit 1 = keyframe IDR)
     *   [1..8]   uint64 ptsUs big-endian
     *   [9..10]  uint16 width big-endian
     *   [11..12] uint16 height big-endian
     *   [13..]   H.264 Annex-B NAL bytes
     */
    static byte[] encodeVideoPacket(boolean config, boolean key, long ptsUs, int width, int height, byte[] nal) {
        int n = nal == null ? 0 : nal.length;
        byte[] out = new byte[VIDEO_HEADER_BYTES + n];
        out[0] = (byte) ((config ? 1 : 0) | (key ? 2 : 0));
        long pts = Math.max(0L, ptsUs);
        for (int i = 0; i < 8; i++) {
            out[1 + i] = (byte) ((pts >>> (56 - i * 8)) & 0xFF);
        }
        int w = Math.max(0, Math.min(65535, width));
        int h = Math.max(0, Math.min(65535, height));
        out[9] = (byte) ((w >>> 8) & 0xFF);
        out[10] = (byte) (w & 0xFF);
        out[11] = (byte) ((h >>> 8) & 0xFF);
        out[12] = (byte) (h & 0xFF);
        if (n > 0) System.arraycopy(nal, 0, out, VIDEO_HEADER_BYTES, n);
        return out;
    }

    /** RFC 6455 Sec-WebSocket-Accept for a client's Sec-WebSocket-Key. */
    static String wsAcceptExpected(String secKey) {
        try {
            MessageDigest sha1 = MessageDigest.getInstance("SHA-1");
            byte[] dig = sha1.digest((secKey.trim() + WS_GUID).getBytes(StandardCharsets.US_ASCII));
            return Base64.getEncoder().encodeToString(dig);
        } catch (Exception e) {
            throw new IllegalStateException(e);
        }
    }

    /** Encode one masked RFC 6455 client->server frame (text=0x1, binary=0x2, close=0x8, pong=0xA). */
    static byte[] wsMaskFrame(int opcode, byte[] payload, byte[] mask4) {
        byte[] data = payload == null ? new byte[0] : payload;
        if (mask4 == null || mask4.length != 4) throw new IllegalArgumentException("mask4 must be 4 bytes");
        int len = data.length;
        int hdrLen = len < 126 ? 2 : (len < 65536 ? 4 : 10);
        byte[] out = new byte[hdrLen + 4 + len];
        out[0] = (byte) (0x80 | (opcode & 0x0F));
        if (len < 126) {
            out[1] = (byte) (0x80 | len);
        } else if (len < 65536) {
            out[1] = (byte) (0x80 | 126);
            out[2] = (byte) ((len >>> 8) & 0xFF);
            out[3] = (byte) (len & 0xFF);
        } else {
            out[1] = (byte) (0x80 | 127);
            long big = len;
            for (int i = 0; i < 8; i++) out[2 + i] = (byte) ((big >>> (56 - i * 8)) & 0xFF);
        }
        System.arraycopy(mask4, 0, out, hdrLen, 4);
        int base = hdrLen + 4;
        for (int i = 0; i < len; i++) {
            out[base + i] = (byte) (data[i] ^ mask4[i & 3]);
        }
        return out;
    }

    static final class WsFrame {
        final int opcode;
        final byte[] payload;
        WsFrame(int opcode, byte[] payload) {
            this.opcode = opcode;
            this.payload = payload;
        }
        String text() { return new String(payload, StandardCharsets.UTF_8); }
    }

    /** Read one RFC 6455 frame from an InputStream; returns null on clean EOF. */
    static WsFrame readWsFrame(InputStream in) throws IOException {
        int b0 = in.read();
        if (b0 < 0) return null;
        int b1 = in.read();
        if (b1 < 0) throw new EOFException("truncated ws header");
        int opcode = b0 & 0x0F;
        boolean masked = (b1 & 0x80) != 0;
        long len = b1 & 0x7F;
        if (len == 126) {
            byte[] ext = readExact(in, 2);
            len = ((ext[0] & 0xFF) << 8) | (ext[1] & 0xFF);
        } else if (len == 127) {
            byte[] ext = readExact(in, 8);
            len = 0;
            for (int i = 0; i < 8; i++) len = (len << 8) | (ext[i] & 0xFFL);
        }
        if (len < 0 || len > MAX_WS_FRAME_BYTES) throw new IOException("ws frame too large: " + len);
        byte[] mask = masked ? readExact(in, 4) : null;
        byte[] data = readExact(in, (int) len);
        if (mask != null) {
            for (int i = 0; i < data.length; i++) data[i] = (byte) (data[i] ^ mask[i & 3]);
        }
        return new WsFrame(opcode, data);
    }

    static byte[] readExact(InputStream in, int n) throws IOException {
        byte[] buf = new byte[n];
        int off = 0;
        while (off < n) {
            int r = in.read(buf, off, n - off);
            if (r < 0) throw new EOFException("unexpected eof");
            off += r;
        }
        return buf;
    }

    /** Scale (x, y) from stream coordinates to real phone display pixels. */
    static float[] mapCoords(double x, double y, int srcW, int srcH, int dstW, int dstH) {
        double sx = srcW > 0 ? Math.max(0.0, Math.min(1.0, x / (double) srcW)) : 0.0;
        double sy = srcH > 0 ? Math.max(0.0, Math.min(1.0, y / (double) srcH)) : 0.0;
        float px = (float) Math.max(0.0, Math.min(Math.max(1, dstW) - 1, Math.round(sx * dstW)));
        float py = (float) Math.max(0.0, Math.min(Math.max(1, dstH) - 1, Math.round(sy * dstH)));
        return new float[] {px, py};
    }

    static final class HttpReply {
        final int status;
        final String body;
        HttpReply(int status, String body) {
            this.status = status;
            this.body = body;
        }
    }

    /**
     * Minimal raw-socket HTTP/1.1 POST strictly to a validated private LAN or Tailscale IPv4.
     * Refuses any public/non-private host. Avoids Android's HttpURLConnection cleartext block
     * without weakening network_security_config.xml.
     */
    static HttpReply httpPostDirect(String host, int port, String path, String helloHeader,
            String jsonBody, int timeoutMs) throws IOException {
        if (!validDirectHost(host)) throw new IOException("refused non-private host: " + host);
        byte[] bodyBytes = (jsonBody == null ? "{}" : jsonBody).getBytes(StandardCharsets.UTF_8);
        try (Socket sock = new Socket()) {
            sock.connect(new InetSocketAddress(host, port), timeoutMs);
            sock.setSoTimeout(timeoutMs);
            StringBuilder req = new StringBuilder();
            req.append("POST ").append(path).append(" HTTP/1.1\r\n");
            req.append("Host: ").append(host).append(':').append(port).append("\r\n");
            req.append("Content-Type: application/json\r\n");
            req.append("Content-Length: ").append(bodyBytes.length).append("\r\n");
            req.append("Connection: close\r\n");
            if (helloHeader != null && !helloHeader.isEmpty()) {
                req.append(DeskLink.HEADER).append(": ").append(helloHeader).append("\r\n");
            }
            req.append("\r\n");
            OutputStream out = sock.getOutputStream();
            out.write(req.toString().getBytes(StandardCharsets.US_ASCII));
            out.write(bodyBytes);
            out.flush();

            ByteArrayOutputStream raw = new ByteArrayOutputStream();
            InputStream in = sock.getInputStream();
            byte[] buf = new byte[8192];
            int r;
            while ((r = in.read(buf)) > 0) {
                if (raw.size() + r > 1024 * 1024) break;
                raw.write(buf, 0, r);
            }
            String full = raw.toString("UTF-8");
            int split = full.indexOf("\r\n\r\n");
            if (split < 0) throw new IOException("malformed HTTP response");
            String head = full.substring(0, split);
            String body = full.substring(split + 4);
            String first = head.split("\r\n", 2)[0];
            String[] parts = first.split(" ");
            int status = parts.length >= 2 ? Integer.parseInt(parts[1]) : 0;
            return new HttpReply(status, body);
        }
    }

    /** JSON escape helper (zero Android org.json dependency in pure-Java core). */
    static String jsonStr(String s) {
        if (s == null) return "\"\"";
        StringBuilder sb = new StringBuilder(s.length() + 2);
        sb.append('"');
        for (int i = 0; i < s.length(); i++) {
            char c = s.charAt(i);
            switch (c) {
                case '"': sb.append("\\\""); break;
                case '\\': sb.append("\\\\"); break;
                case '\n': sb.append("\\n"); break;
                case '\r': sb.append("\\r"); break;
                case '\t': sb.append("\\t"); break;
                default:
                    if (c < 0x20) sb.append(String.format(java.util.Locale.ROOT, "\\u%04x", (int) c));
                    else sb.append(c);
            }
        }
        sb.append('"');
        return sb.toString();
    }
}
