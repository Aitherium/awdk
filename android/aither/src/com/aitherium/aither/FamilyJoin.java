package com.aitherium.aither;

import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.InetSocketAddress;
import java.net.Socket;
import java.net.URI;
import java.net.URLDecoder;
import java.net.URLEncoder;
import java.nio.charset.StandardCharsets;
import java.util.Collections;
import java.util.LinkedHashMap;
import java.util.Locale;
import java.util.Map;

/**
 * Pure-Java parser, validator, and private-LAN transport for zero-account sovereign family join:
 * {@code aither://family-join?url=<host>&token=<awnboard_tok>&mesh=<id>&pub=<awseal_pub_hex>&role=adult|child}.
 *
 * Zero Android imports so {@code test/FamilyJoinCheck.java} runs on a desktop JVM with no
 * {@code android.jar}. Security boundaries:
 * <ul>
 *   <li>Only private LAN (RFC1918), Tailscale CGNAT (100.64.0.0/10), loopback, {@code .local},
 *       or {@code .ts.net} hosts are accepted; public internet hosts are refused outright.</li>
 *   <li>{@code role} is a closed allowlist: strictly {@code adult} or {@code child}.</li>
 *   <li>{@code pub} must be a 64-char hex Ed25519 household root public key ({@code awseal}).</li>
 *   <li>Direct raw-socket HTTP/1.1 helper talks ONLY to validated private LAN/Tailscale hosts so
 *       Android's {@code network_security_config.xml} keeps {@code cleartextTrafficPermitted="false"}.</li>
 * </ul>
 */
final class FamilyJoin {
    static final String SCHEME = "aither";
    static final String HOST = "family-join";
    static final int DEFAULT_PORT = 8350;
    static final int MAX_HTTP_BODY_BYTES = 2 * 1024 * 1024;

    private FamilyJoin() {}

    /** Validated zero-account family join invitation parsed from QR / deep-link / BLE payload. */
    static final class Invite {
        final String hostUrl;
        final String scheme;
        final String host;
        final int port;
        final String token;
        final String meshId;
        final String pubHex;
        final String role;
        final String label;

        Invite(String hostUrl, String scheme, String host, int port,
               String token, String meshId, String pubHex, String role, String label) {
            this.hostUrl = hostUrl;
            this.scheme = scheme;
            this.host = host;
            this.port = port;
            this.token = token;
            this.meshId = meshId;
            this.pubHex = pubHex;
            this.role = role;
            this.label = label == null ? "" : label;
        }

        boolean isChild() { return "child".equals(role); }
        boolean isAdult() { return "adult".equals(role); }

        String admitUrl() { return hostUrl + "/family/admit"; }
        String roomUrl() { return hostUrl + "/family/room"; }
        String roomMessagesUrl() { return hostUrl + "/family/room/messages"; }
        String shieldPolicyUrl() { return hostUrl + "/family/me/shield"; }
        String dnsQueryUrl() { return hostUrl + "/family/me/dns-query"; }

        String modelUrl(String fileName) {
            return ModelCatalog.lanModelUrl(hostUrl, fileName);
        }

        /** Short human-verifiable fingerprint of the household awseal Ed25519 public key. */
        String pubFingerprint() {
            return pubHex.substring(0, 4) + "-" + pubHex.substring(4, 8) + "-"
                    + pubHex.substring(8, 12) + "-" + pubHex.substring(12, 16);
        }

        /** Canonical deep-link URI suitable for QR encoding via {@link Qr#encode(String)}. */
        String toUri() {
            StringBuilder sb = new StringBuilder();
            sb.append("aither://family-join?url=").append(urlEnc(hostUrl))
                    .append("&token=").append(urlEnc(token))
                    .append("&mesh=").append(urlEnc(meshId))
                    .append("&pub=").append(pubHex)
                    .append("&role=").append(role);
            if (!label.isEmpty()) sb.append("&label=").append(urlEnc(label));
            return sb.toString();
        }
    }

    /**
     * Parse and strictly validate {@code aither://family-join?url=...&token=...&mesh=...&pub=...&role=adult|child}.
     * Returns {@code null} if any required field is missing or fails validation.
     */
    static Invite parse(String raw) {
        if (raw == null) return null;
        String s = raw.trim();
        if (s.isEmpty() || s.length() > 3072) return null;
        URI u;
        try {
            u = new URI(s);
        } catch (Exception e) {
            return null;
        }
        String scheme = u.getScheme() == null ? "" : u.getScheme().toLowerCase(Locale.ROOT);
        String host = u.getHost() == null ? "" : u.getHost().toLowerCase(Locale.ROOT);
        if (!SCHEME.equals(scheme) || !HOST.equals(host)) return null;
        if (u.getRawQuery() == null || u.getRawQuery().isEmpty()) return null;

        Map<String, String> q = parseQuery(u.getRawQuery());
        String rawUrl = q.get("url");
        String normUrl = normalizeLocalUrl(rawUrl);
        if (normUrl.isEmpty()) return null;

        String token = q.get("token");
        if (!validToken(token)) return null;
        token = token.trim();

        String mesh = q.get("mesh");
        if (!validMeshId(mesh)) return null;
        mesh = mesh.trim();

        String pub = q.get("pub");
        if (!validPubHex(pub)) return null;
        pub = pub.trim().toLowerCase(Locale.ROOT);

        String role = q.get("role");
        if (role == null) return null;
        role = role.trim().toLowerCase(Locale.ROOT);
        if (!"adult".equals(role) && !"child".equals(role)) return null;

        String label = cleanLabel(q.get("label"));
        try {
            URI hostUri = new URI(normUrl);
            int port = hostUri.getPort() > 0 ? hostUri.getPort() : DEFAULT_PORT;
            return new Invite(normUrl, hostUri.getScheme(), hostUri.getHost(), port,
                    token, mesh, pub, role, label);
        } catch (Exception e) {
            return null;
        }
    }

    /** True ONLY for private LAN (RFC1918), Tailscale CGNAT (100.64/10), loopback, .local, or .ts.net. */
    static boolean isSovereignLocalHost(String host) {
        return ModelCatalog.isPrivateLanHost(host);
    }

    /** True when {@code hostUrl} is a valid private local sovereign host URL suitable for local DoH / models. */
    static boolean isSovereignLocalDoH(String hostUrl) {
        return !normalizeLocalUrl(hostUrl).isEmpty();
    }

    /**
     * Normalize a sovereign household host URL to {@code http(s)://<private-host>:<port>} (no trailing slash).
     * Returns {@code ""} if the scheme is not http/https, the host is public/untrusted, or the port is invalid.
     */
    static String normalizeLocalUrl(String raw) {
        if (raw == null) return "";
        String s = raw.trim();
        if (s.isEmpty() || s.length() > 256) return "";
        if (!s.contains("://")) s = "http://" + s;
        try {
            URI u = new URI(s);
            String scheme = u.getScheme() == null ? "" : u.getScheme().toLowerCase(Locale.ROOT);
            if (!"http".equals(scheme) && !"https".equals(scheme)) return "";
            if (u.getUserInfo() != null) return "";
            String host = u.getHost();
            if (!isSovereignLocalHost(host)) return "";
            int port = u.getPort();
            if (port == -1) port = DEFAULT_PORT;
            if (port < 1 || port > 65535) return "";
            String path = u.getPath();
            if (path != null && !path.isEmpty() && !"/".equals(path)) return "";
            if (u.getRawQuery() != null || u.getRawFragment() != null) return "";
            return scheme + "://" + host.toLowerCase(Locale.ROOT) + ":" + port;
        } catch (Exception e) {
            return "";
        }
    }

    static boolean validToken(String token) {
        if (token == null) return false;
        String t = token.trim();
        if (t.length() < 12 || t.length() > 1536) return false;
        for (int i = 0; i < t.length(); i++) {
            char c = t.charAt(i);
            boolean ok = (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z')
                    || (c >= '0' && c <= '9')
                    || c == '.' || c == '_' || c == '-' || c == '~'
                    || c == ':' || c == '+' || c == '=' || c == '/';
            if (!ok) return false;
        }
        return true;
    }

    static boolean validMeshId(String meshId) {
        if (meshId == null) return false;
        String m = meshId.trim();
        if (m.length() < 3 || m.length() > 80 || m.contains("..")) return false;
        for (int i = 0; i < m.length(); i++) {
            char c = m.charAt(i);
            boolean ok = (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z')
                    || (c >= '0' && c <= '9') || c == '.' || c == '_' || c == '-';
            if (!ok) return false;
        }
        return true;
    }

    static boolean validPubHex(String pubHex) {
        if (pubHex == null) return false;
        String p = pubHex.trim();
        if (p.length() != 64) return false;
        for (int i = 0; i < 64; i++) {
            char c = p.charAt(i);
            boolean ok = (c >= '0' && c <= '9') || (c >= 'a' && c <= 'f') || (c >= 'A' && c <= 'F');
            if (!ok) return false;
        }
        return true;
    }

    static String cleanLabel(String raw) {
        if (raw == null) return "";
        StringBuilder sb = new StringBuilder();
        String trimmed = raw.trim();
        for (int i = 0; i < trimmed.length() && sb.length() < 64; i++) {
            char c = trimmed.charAt(i);
            if (c >= 0x20 && c != 0x7f) sb.append(c);
        }
        return sb.toString().trim();
    }

    /** Map sovereign join role ("adult"|"child") to Aither Android's Config.profileKind(). */
    static String profileKindForRole(String role) {
        return "child".equalsIgnoreCase(role) ? "child" : "member";
    }

    /** Build the JSON payload posted to {@code /family/admit} (zero Android/org.json dependency). */
    static String buildAdmitBody(String token, String devicePubHex, String displayName,
                                 String deviceModel, long ramMb) {
        return "{\"token\":" + jsonStr(token)
                + ",\"device_pubkey\":" + jsonStr(devicePubHex)
                + ",\"display_name\":" + jsonStr(displayName)
                + ",\"device_model\":" + jsonStr(deviceModel)
                + ",\"ram_mb\":" + Math.max(0L, ramMb) + "}";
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
                // skip malformed entry
            }
        }
        return out;
    }

    private static String urlEnc(String s) {
        try {
            return URLEncoder.encode(s, "UTF-8").replace("+", "%20");
        } catch (Exception e) {
            return s;
        }
    }

    static String jsonStr(String s) {
        if (s == null) return "\"\"";
        StringBuilder sb = new StringBuilder(s.length() + 2);
        sb.append('"');
        for (int i = 0; i < s.length(); i++) {
            char c = s.charAt(i);
            if (c == '"') sb.append("\\\"");
            else if (c == '\\') sb.append("\\\\");
            else if (c == '\n') sb.append("\\n");
            else if (c == '\r') sb.append("\\r");
            else if (c == '\t') sb.append("\\t");
            else if (c < 0x20) sb.append(String.format(Locale.ROOT, "\\u%04x", (int) c));
            else sb.append(c);
        }
        sb.append('"');
        return sb.toString();
    }

    // ------------------------------------------------------------ private-LAN raw HTTP/1.1

    static final class RawHttpReply {
        final int status;
        final Map<String, String> headers;
        final byte[] body;

        RawHttpReply(int status, Map<String, String> headers, byte[] body) {
            this.status = status;
            this.headers = Collections.unmodifiableMap(headers);
            this.body = body;
        }

        String text() {
            return new String(body, StandardCharsets.UTF_8);
        }
    }

    /**
     * Minimal raw-socket HTTP/1.1 request strictly to a validated private LAN / Tailscale host.
     * Refuses public hosts; avoids Android's HttpURLConnection cleartext block so
     * {@code network_security_config.xml} keeps {@code cleartextTrafficPermitted="false"}.
     */
    static RawHttpReply httpExchangeDirect(String method, String host, int port, String path,
                                           String contentType, String accept,
                                           String bearerToken, String deviceToken,
                                           byte[] body, int connectMs, int readMs) throws IOException {
        if (!isSovereignLocalHost(host)) {
            throw new IOException("refused non-private sovereign host: " + host);
        }
        if (port < 1 || port > 65535) throw new IOException("invalid port: " + port);
        if (path == null || !path.startsWith("/") || path.contains("\r") || path.contains("\n")) {
            throw new IOException("invalid path");
        }
        byte[] payload = body == null ? new byte[0] : body;
        try (Socket sock = new Socket()) {
            sock.connect(new InetSocketAddress(host, port), connectMs);
            sock.setSoTimeout(readMs);
            StringBuilder req = new StringBuilder();
            req.append(method).append(' ').append(path).append(" HTTP/1.1\r\n");
            req.append("Host: ").append(host).append(':').append(port).append("\r\n");
            if (accept != null && !accept.isEmpty()) {
                req.append("Accept: ").append(accept).append("\r\n");
            }
            if (contentType != null && !contentType.isEmpty()) {
                req.append("Content-Type: ").append(contentType).append("\r\n");
            }
            if (bearerToken != null && !bearerToken.isEmpty()) {
                req.append("Authorization: Bearer ").append(bearerToken).append("\r\n");
            }
            if (deviceToken != null && !deviceToken.isEmpty()) {
                req.append("X-Aither-Device-Token: ").append(deviceToken).append("\r\n");
            }
            if (payload.length > 0 || "POST".equalsIgnoreCase(method) || "PUT".equalsIgnoreCase(method)) {
                req.append("Content-Length: ").append(payload.length).append("\r\n");
            }
            req.append("Connection: close\r\n\r\n");

            OutputStream out = sock.getOutputStream();
            out.write(req.toString().getBytes(StandardCharsets.US_ASCII));
            if (payload.length > 0) out.write(payload);
            out.flush();

            InputStream in = sock.getInputStream();
            ByteArrayOutputStream headBuf = new ByteArrayOutputStream();
            int state = 0;
            int b;
            while ((b = in.read()) >= 0) {
                headBuf.write(b);
                if (headBuf.size() > 65536) throw new IOException("HTTP header too large");
                state = (b == '\r' && (state == 0 || state == 2)) ? state + 1
                        : (b == '\n' && (state == 1 || state == 3)) ? state + 1 : 0;
                if (state == 4) break;
            }
            if (state != 4) throw new IOException("malformed HTTP response");
            String headStr = headBuf.toString("ISO-8859-1");
            String[] lines = headStr.split("\r\n");
            String[] statusParts = lines[0].split(" ");
            int status = statusParts.length >= 2 ? Integer.parseInt(statusParts[1]) : 0;
            Map<String, String> hdrs = new LinkedHashMap<>();
            for (int i = 1; i < lines.length; i++) {
                int idx = lines[i].indexOf(':');
                if (idx > 0) {
                    hdrs.put(lines[i].substring(0, idx).trim().toLowerCase(Locale.ROOT),
                            lines[i].substring(idx + 1).trim());
                }
            }
            ByteArrayOutputStream bodyBuf = new ByteArrayOutputStream();
            byte[] chunk = new byte[8192];
            int n;
            while ((n = in.read(chunk)) > 0) {
                if (bodyBuf.size() + n > MAX_HTTP_BODY_BYTES) throw new IOException("HTTP reply too large");
                bodyBuf.write(chunk, 0, n);
            }
            byte[] rawBody = bodyBuf.toByteArray();
            if ("chunked".equalsIgnoreCase(hdrs.get("transfer-encoding"))) {
                rawBody = decodeChunked(rawBody);
            }
            return new RawHttpReply(status, hdrs, rawBody);
        }
    }

    /** Minimal RFC 9112 chunked transfer-encoding decoder for raw socket responses. */
    static byte[] decodeChunked(byte[] in) throws IOException {
        ByteArrayOutputStream out = new ByteArrayOutputStream();
        int i = 0;
        while (i < in.length) {
            int crlf = findCrlf(in, i);
            if (crlf < 0) break;
            String line = new String(in, i, crlf - i, StandardCharsets.US_ASCII).trim();
            int semi = line.indexOf(';');
            if (semi >= 0) line = line.substring(0, semi).trim();
            int len;
            try {
                len = Integer.parseInt(line, 16);
            } catch (NumberFormatException e) {
                throw new IOException("invalid chunk size");
            }
            i = crlf + 2;
            if (len == 0) break;
            if (len < 0 || i + len > in.length) throw new IOException("truncated chunk");
            out.write(in, i, len);
            i += len + 2;
        }
        return out.toByteArray();
    }

    private static int findCrlf(byte[] b, int start) {
        for (int i = start; i + 1 < b.length; i++) {
            if (b[i] == '\r' && b[i + 1] == '\n') return i;
        }
        return -1;
    }
}
