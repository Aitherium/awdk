package com.aitherium.aither;

import java.io.BufferedInputStream;
import java.io.ByteArrayOutputStream;
import java.io.EOFException;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.InetSocketAddress;
import java.net.Socket;
import java.net.URI;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.security.SecureRandom;
import java.util.Base64;
import java.util.concurrent.atomic.AtomicBoolean;

import javax.net.ssl.SSLSocket;
import javax.net.ssl.SSLSocketFactory;

/**
 * Pure-Java RFC 6455 WebSocket client for awzeal-core Omni-Duplex (/ws/omni/duplex),
 * shared by both the phone app (awdk/android/aither) and the Wear OS watch app
 * (awdk/android/aither-wear via build.py WEAR_SHARED). Zero android.* imports so
 * test/OmniDuplexCheck.java verifies framing, JSON events, and handshake on desktop JVM.
 *
 * Binary channel prefix (matches awzeal_duplex.py):
 * - 0x01: 16kHz mono PCM16 audio frames
 * - 0x02: Screen JPEG frame
 * - 0x03: Webcam / camera JPEG frame
 *
 * Security boundary:
 * - {@link #open} accepts ONLY private AitherMesh/LAN hubs validated by
 *   {@link MeshRemote#normalizeHubUrl(String)} + {@link MeshRemote#validToken(String)}.
 */
final class OmniDuplex {
    static final byte CHAN_AUDIO = 0x01;
    static final byte CHAN_SCREEN = 0x02;
    static final byte CHAN_WEBCAM = 0x03;

    static final int OP_CONT = 0x0;
    static final int OP_TEXT = 0x1;
    static final int OP_BINARY = 0x2;
    static final int OP_CLOSE = 0x8;
    static final int OP_PING = 0x9;
    static final int OP_PONG = 0xA;

    private static final String WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11";
    private static final int MAX_FRAME_BYTES = 8 << 20;
    private static final SecureRandom RNG = new SecureRandom();

    private OmniDuplex() {}

    /** Parsed JSON server event from /ws/nitrous/duplex and /ws/omni/duplex. */
    static final class Event {
        final String type;
        final String sessionId;
        final String resumeToken;
        final String dspBackend;
        final String text;
        final String phrase;
        final String audioBase64;
        final String decision;
        final String pattern;
        final String tool;
        final String summary;
        final boolean omniMode;
        final boolean nitrousMode;
        final boolean cached;
        final boolean actionable;
        final boolean mmprojResident;

        Event(String type, String sessionId, String resumeToken, String dspBackend,
              String text, String phrase, String audioBase64, String decision,
              String pattern, String tool, String summary,
              boolean omniMode, boolean nitrousMode, boolean cached,
              boolean actionable, boolean mmprojResident) {
            this.type = type;
            this.sessionId = sessionId;
            this.resumeToken = resumeToken;
            this.dspBackend = dspBackend;
            this.text = text;
            this.phrase = phrase;
            this.audioBase64 = audioBase64;
            this.decision = decision;
            this.pattern = pattern;
            this.tool = tool;
            this.summary = summary;
            this.omniMode = omniMode;
            this.nitrousMode = nitrousMode;
            this.cached = cached;
            this.actionable = actionable;
            this.mmprojResident = mmprojResident;
        }

        byte[] audioBytes() {
            if (audioBase64 == null || audioBase64.isEmpty()) return new byte[0];
            try {
                return Base64.getDecoder().decode(audioBase64);
            } catch (IllegalArgumentException e) {
                return new byte[0];
            }
        }
    }

    /** Event callbacks invoked on the Session reader thread (callers post to UI as needed). */
    interface Listener {
        default void onReady(String sessionId, boolean omniMode) {}
        default void onNitrousReady(String sessionId, String resumeToken, String dspBackend) {}
        default void onResumed(String sessionId) {}
        default void onPartial(String text) {}
        default void onFinal(String text) {}
        default void onBackchannel(String phrase, byte[] wavBytes, boolean cached) {}
        default void onHapticBackchannel(String pattern, boolean actionable) {}
        default void onIntent(String type, String text, String decision, boolean actionable) {}
        default void onProbeAck(String tool, String summary) {}
        default void onApprovalRequired(String text) {}
        default void onTruthGated(String text) {}
        default void onTtsChunk(String text, byte[] wavBytes) {}
        default void onSelfCorrection(String text) {}
        default void onTurnDone() {}
        default void onError(String message) {}
        default void onClosed() {}
    }

    /** Prefix payload with an Omni-Duplex channel byte (0x01 audio, 0x02 screen, 0x03 webcam). */
    static byte[] frameChannel(byte channel, byte[] payload) {
        int n = payload == null ? 0 : payload.length;
        byte[] out = new byte[1 + n];
        out[0] = channel;
        if (n > 0) System.arraycopy(payload, 0, out, 1, n);
        return out;
    }

    /** Compute RFC 6455 Sec-WebSocket-Accept for a client key. */
    static String acceptKey(String clientKey) {
        try {
            MessageDigest md = MessageDigest.getInstance("SHA-1");
            byte[] dig = md.digest((clientKey.trim() + WS_GUID).getBytes(StandardCharsets.US_ASCII));
            return Base64.getEncoder().encodeToString(dig);
        } catch (Exception e) {
            throw new IllegalStateException("SHA-1 unavailable", e);
        }
    }

    /** Encode one RFC 6455 frame (client-to-server frames are always masked per RFC 6455). */
    static byte[] encodeFrame(int opcode, byte[] payload, boolean mask, byte[] maskKeyOverride) {
        byte[] data = payload == null ? new byte[0] : payload;
        int len = data.length;
        int hdrLen = 2 + (len <= 125 ? 0 : (len <= 65535 ? 2 : 8)) + (mask ? 4 : 0);
        byte[] out = new byte[hdrLen + len];
        out[0] = (byte) (0x80 | (opcode & 0x0F));
        int off = 2;
        if (len <= 125) {
            out[1] = (byte) ((mask ? 0x80 : 0) | len);
        } else if (len <= 65535) {
            out[1] = (byte) ((mask ? 0x80 : 0) | 126);
            out[2] = (byte) ((len >>> 8) & 0xFF);
            out[3] = (byte) (len & 0xFF);
            off = 4;
        } else {
            out[1] = (byte) ((mask ? 0x80 : 0) | 127);
            long l = len;
            for (int i = 0; i < 8; i++) {
                out[2 + i] = (byte) ((l >>> (56 - 8 * i)) & 0xFF);
            }
            off = 10;
        }
        if (mask) {
            byte[] mk = (maskKeyOverride != null && maskKeyOverride.length == 4)
                    ? maskKeyOverride : new byte[4];
            if (maskKeyOverride == null || maskKeyOverride.length != 4) RNG.nextBytes(mk);
            System.arraycopy(mk, 0, out, off, 4);
            off += 4;
            for (int i = 0; i < len; i++) {
                out[off + i] = (byte) (data[i] ^ mk[i & 3]);
            }
        } else if (len > 0) {
            System.arraycopy(data, 0, out, off, len);
        }
        return out;
    }

    /** Decoded raw WebSocket frame. */
    static final class RawFrame {
        final boolean fin;
        final int opcode;
        final byte[] payload;

        RawFrame(boolean fin, int opcode, byte[] payload) {
            this.fin = fin;
            this.opcode = opcode;
            this.payload = payload;
        }
    }

    /** Read one RFC 6455 frame from a stream; returns null on clean EOF before header. */
    static RawFrame readFrame(InputStream in) throws IOException {
        int b0 = in.read();
        if (b0 < 0) return null;
        int b1 = in.read();
        if (b1 < 0) throw new EOFException("truncated ws header");
        boolean fin = (b0 & 0x80) != 0;
        int opcode = b0 & 0x0F;
        boolean masked = (b1 & 0x80) != 0;
        long len = b1 & 0x7F;
        if (len == 126) {
            byte[] ext = readExact(in, 2);
            len = ((ext[0] & 0xFF) << 8) | (ext[1] & 0xFF);
        } else if (len == 127) {
            byte[] ext = readExact(in, 8);
            len = 0;
            for (int i = 0; i < 8; i++) len = (len << 8) | (ext[i] & 0xFF);
        }
        if (len < 0 || len > MAX_FRAME_BYTES) {
            throw new IOException("ws frame too large: " + len);
        }
        byte[] mk = masked ? readExact(in, 4) : null;
        byte[] payload = len == 0 ? new byte[0] : readExact(in, (int) len);
        if (masked && mk != null) {
            for (int i = 0; i < payload.length; i++) payload[i] = (byte) (payload[i] ^ mk[i & 3]);
        }
        return new RawFrame(fin, opcode, payload);
    }

    private static byte[] readExact(InputStream in, int n) throws IOException {
        byte[] buf = new byte[n];
        int off = 0;
        while (off < n) {
            int got = in.read(buf, off, n - off);
            if (got < 0) throw new EOFException("unexpected eof");
            off += got;
        }
        return buf;
    }

    /** Minimal dependency-free parser for awzeal-nitrous / Omni-Duplex JSON events. */
    static Event parseEvent(String json) {
        if (json == null || json.isEmpty()) {
            return new Event("", "", "", "", "", "", "", "", "", "", "", false, false, false, false, false);
        }
        String type = jsonString(json, "type");
        String sid = jsonString(json, "session_id");
        String rtok = jsonString(json, "resume_token");
        String dsp = jsonString(json, "dsp_backend");
        String text = jsonString(json, "text");
        if (text.isEmpty()) text = jsonString(json, "corrected_text");
        String phrase = jsonString(json, "phrase");
        String b64 = jsonString(json, "audio_base64");
        String decision = jsonString(json, "decision");
        String pattern = jsonString(json, "pattern");
        String tool = jsonString(json, "tool");
        String summary = jsonString(json, "summary");
        boolean omni = jsonBool(json, "omni_mode");
        boolean nitrous = jsonBool(json, "nitrous_mode");
        boolean cached = jsonBool(json, "cached");
        boolean actionable = jsonBool(json, "actionable");
        boolean mmproj = jsonBool(json, "mmproj_resident");
        return new Event(type, sid, rtok, dsp, text, phrase, b64, decision, pattern, tool, summary,
                omni, nitrous, cached, actionable, mmproj);
    }

    /** Extract a top-level or flat JSON string field value with escape unescaping. */
    static String jsonString(String json, String key) {
        String needle = "\"" + key + "\"";
        int idx = findJsonKey(json, needle);
        if (idx < 0) return "";
        int i = skipWs(json, idx + needle.length());
        if (i >= json.length() || json.charAt(i) != ':') return "";
        i = skipWs(json, i + 1);
        if (i >= json.length() || json.charAt(i) != '"') return "";
        i++;
        StringBuilder sb = new StringBuilder();
        while (i < json.length()) {
            char c = json.charAt(i++);
            if (c == '"') return sb.toString();
            if (c == '\\' && i < json.length()) {
                char e = json.charAt(i++);
                if (e == '"' || e == '\\' || e == '/') sb.append(e);
                else if (e == 'n') sb.append('\n');
                else if (e == 'r') sb.append('\r');
                else if (e == 't') sb.append('\t');
                else if (e == 'b') sb.append('\b');
                else if (e == 'f') sb.append('\f');
                else if (e == 'u' && i + 4 <= json.length()) {
                    try {
                        sb.append((char) Integer.parseInt(json.substring(i, i + 4), 16));
                    } catch (NumberFormatException ignored) {}
                    i += 4;
                } else {
                    sb.append(e);
                }
            } else {
                sb.append(c);
            }
        }
        return sb.toString();
    }

    /** Extract a JSON boolean field value. */
    static boolean jsonBool(String json, String key) {
        String needle = "\"" + key + "\"";
        int idx = findJsonKey(json, needle);
        if (idx < 0) return false;
        int i = skipWs(json, idx + needle.length());
        if (i >= json.length() || json.charAt(i) != ':') return false;
        i = skipWs(json, i + 1);
        return json.startsWith("true", i);
    }

    private static int findJsonKey(String json, String needle) {
        boolean inStr = false;
        int nLen = needle.length();
        for (int i = 0; i < json.length(); i++) {
            char c = json.charAt(i);
            if (inStr) {
                if (c == '\\') i++;
                else if (c == '"') inStr = false;
                continue;
            }
            if (c == '"') {
                if (json.startsWith(needle, i)) {
                    int after = skipWs(json, i + nLen);
                    if (after < json.length() && json.charAt(after) == ':') return i;
                }
                inStr = true;
            }
        }
        return -1;
    }

    private static int skipWs(String s, int i) {
        while (i < s.length()) {
            char c = s.charAt(i);
            if (c == ' ' || c == '\t' || c == '\r' || c == '\n') i++;
            else break;
        }
        return i;
    }

    /** Live bidirectional Omni-Duplex WebSocket session. */
    static final class Session {
        private final Socket sock;
        private final BufferedInputStream in;
        private final OutputStream out;
        private final Listener listener;
        private final Object writeLock = new Object();
        private final AtomicBoolean closed = new AtomicBoolean(false);
        private volatile String sessionId = "";

        private Session(Socket sock, BufferedInputStream in, OutputStream out, Listener listener) {
            this.sock = sock;
            this.in = in;
            this.out = out;
            this.listener = listener != null ? listener : new Listener() {};
        }

        boolean isOpen() {
            return !closed.get() && !sock.isClosed();
        }

        String sessionId() {
            return sessionId;
        }

        /** Open a TLS Omni-Duplex session to a validated private AitherMesh hub. */
        static Session open(String hubUrl, String token, SSLSocketFactory sslFactory,
                            int connectTimeoutMs, Listener listener) throws IOException {
            String norm = MeshRemote.normalizeHubUrl(hubUrl);
            if (norm.isEmpty() || !MeshRemote.validToken(token)) {
                throw new IOException("refused non-mesh hub or invalid token");
            }
            URI u = URI.create(norm);
            String host = u.getHost();
            int port = u.getPort() > 0 ? u.getPort() : 9448;
            if (!MeshRemote.isPrivateMeshHost(host)) {
                throw new IOException("refused non-mesh host: " + host);
            }
            Socket raw = new Socket();
            raw.connect(new InetSocketAddress(host, port), Math.max(1000, connectTimeoutMs));
            raw.setTcpNoDelay(true);
            SSLSocket tls = (SSLSocket) sslFactory.createSocket(raw, host, port, true);
            tls.setSoTimeout(Math.max(4000, connectTimeoutMs));
            tls.startHandshake();
            String path = "/ws/nitrous/duplex?token=" + token.trim();
            return openRawSocket(tls, host + ":" + port, path, listener);
        }

        /** Complete RFC 6455 handshake on an already-connected socket and spawn reader thread. */
        static Session openRawSocket(Socket sock, String hostHeader, String path, Listener listener)
                throws IOException {
            byte[] nonce = new byte[16];
            RNG.nextBytes(nonce);
            String key = Base64.getEncoder().encodeToString(nonce);
            String expectAccept = acceptKey(key);

            OutputStream out = sock.getOutputStream();
            BufferedInputStream in = new BufferedInputStream(sock.getInputStream(), 16384);
            String hs = "GET " + path + " HTTP/1.1\r\n"
                    + "Host: " + hostHeader + "\r\n"
                    + "Upgrade: websocket\r\n"
                    + "Connection: Upgrade\r\n"
                    + "Sec-WebSocket-Key: " + key + "\r\n"
                    + "Sec-WebSocket-Version: 13\r\n"
                    + "User-Agent: AitherAndroid-OmniDuplex/1.0\r\n\r\n";
            out.write(hs.getBytes(StandardCharsets.US_ASCII));
            out.flush();

            String headers = readHttpHeaders(in);
            if (!headers.contains(" 101 ") || !headers.toLowerCase(java.util.Locale.ROOT).contains("upgrade")) {
                try { sock.close(); } catch (IOException ignored) {}
                throw new IOException("omni ws upgrade failed: " + firstLine(headers));
            }
            if (!headers.contains(expectAccept)) {
                try { sock.close(); } catch (IOException ignored) {}
                throw new IOException("omni ws bad Sec-WebSocket-Accept");
            }
            // Streaming read loop uses long idle timeout so quiet listening stays connected.
            sock.setSoTimeout(0);
            Session s = new Session(sock, in, out, listener);
            Thread t = new Thread(s::readLoop, "aither-omni-ws");
            t.setDaemon(true);
            t.start();
            return s;
        }

        private static String readHttpHeaders(InputStream in) throws IOException {
            ByteArrayOutputStream buf = new ByteArrayOutputStream(512);
            int state = 0;
            while (buf.size() < 16384) {
                int b = in.read();
                if (b < 0) throw new EOFException("eof during ws handshake");
                buf.write(b);
                if (state == 0 && b == '\r') state = 1;
                else if (state == 1 && b == '\n') state = 2;
                else if (state == 2 && b == '\r') state = 3;
                else if (state == 3 && b == '\n') break;
                else state = (b == '\r') ? 1 : 0;
            }
            return buf.toString("UTF-8");
        }

        private static String firstLine(String s) {
            int nl = s.indexOf('\n');
            return (nl > 0 ? s.substring(0, nl) : s).trim();
        }

        private void sendRaw(int opcode, byte[] payload) throws IOException {
            if (closed.get()) throw new IOException("session closed");
            byte[] frame = encodeFrame(opcode, payload, true, null);
            synchronized (writeLock) {
                out.write(frame);
                out.flush();
            }
        }

        void sendText(String json) throws IOException {
            sendRaw(OP_TEXT, json.getBytes(StandardCharsets.UTF_8));
        }

        void sendAudioPcm16(byte[] pcm16) throws IOException {
            if (pcm16 == null || pcm16.length == 0) return;
            sendRaw(OP_BINARY, frameChannel(CHAN_AUDIO, pcm16));
        }

        void sendScreenJpeg(byte[] jpeg) throws IOException {
            if (jpeg == null || jpeg.length == 0) return;
            sendRaw(OP_BINARY, frameChannel(CHAN_SCREEN, jpeg));
        }

        void sendWebcamJpeg(byte[] jpeg) throws IOException {
            if (jpeg == null || jpeg.length == 0) return;
            sendRaw(OP_BINARY, frameChannel(CHAN_WEBCAM, jpeg));
        }

        void sendRantAppend(String text) throws IOException {
            if (text == null || text.trim().isEmpty()) return;
            sendText("{\"type\":\"rant.append\",\"text\":\"" + MeshRemote.jsonEscape(text.trim()) + "\"}");
        }

        void sendCommit() throws IOException {
            sendText("{\"type\":\"commit\"}");
        }

        void warmBackchannels() throws IOException {
            sendText("{\"type\":\"backchannel.warm\"}");
        }

        void sendResume(String targetSessionId, String targetResumeToken) throws IOException {
            if (targetSessionId == null || targetSessionId.isEmpty()
                    || targetResumeToken == null || targetResumeToken.isEmpty()) return;
            sendText("{\"type\":\"session.resume\",\"session_id\":\""
                    + MeshRemote.jsonEscape(targetSessionId)
                    + "\",\"resume_token\":\"" + MeshRemote.jsonEscape(targetResumeToken) + "\"}");
        }

        void sendShutter(boolean screenOpen, boolean webcamOpen) throws IOException {
            sendText("{\"type\":\"shutter.set\",\"screen\":" + screenOpen + ",\"webcam\":" + webcamOpen + "}");
        }

        void sendAmbientMode(String mode) throws IOException {
            if (mode == null || mode.isEmpty()) return;
            sendText("{\"type\":\"ambient.set\",\"mode\":\"" + MeshRemote.jsonEscape(mode) + "\"}");
        }

        void close() {
            if (!closed.compareAndSet(false, true)) return;
            try {
                byte[] closeFrame = encodeFrame(OP_CLOSE, new byte[] {0x03, (byte) 0xE8}, true, null);
                synchronized (writeLock) {
                    out.write(closeFrame);
                    out.flush();
                }
            } catch (Exception ignored) {}
            try { sock.close(); } catch (Exception ignored) {}
        }

        private void readLoop() {
            ByteArrayOutputStream frag = null;
            int fragOp = 0;
            try {
                while (!closed.get()) {
                    RawFrame f = readFrame(in);
                    if (f == null) break;
                    if (f.opcode == OP_PING) {
                        try { sendRaw(OP_PONG, f.payload); } catch (Exception ignored) {}
                        continue;
                    }
                    if (f.opcode == OP_PONG) continue;
                    if (f.opcode == OP_CLOSE) break;

                    int op = f.opcode;
                    byte[] payload = f.payload;
                    if (op == OP_CONT) {
                        if (frag == null) continue;
                        frag.write(payload);
                        if (!f.fin) continue;
                        op = fragOp;
                        payload = frag.toByteArray();
                        frag = null;
                    } else if (!f.fin) {
                        fragOp = op;
                        frag = new ByteArrayOutputStream(Math.max(256, payload.length * 2));
                        frag.write(payload);
                        continue;
                    }

                    if (op == OP_TEXT) {
                        dispatchText(new String(payload, StandardCharsets.UTF_8));
                    }
                }
            } catch (Exception e) {
                if (!closed.get()) listener.onError(e.getMessage() != null ? e.getMessage() : e.getClass().getSimpleName());
            } finally {
                closed.set(true);
                try { sock.close(); } catch (Exception ignored) {}
                listener.onClosed();
            }
        }

        private void dispatchText(String raw) {
            Event ev = parseEvent(raw);
            switch (ev.type) {
                case "session.ready":
                    sessionId = ev.sessionId;
                    listener.onReady(ev.sessionId, ev.omniMode);
                    if (ev.nitrousMode || !ev.resumeToken.isEmpty()) {
                        listener.onNitrousReady(ev.sessionId, ev.resumeToken, ev.dspBackend);
                    }
                    break;
                case "session.resumed":
                    if (!ev.sessionId.isEmpty()) sessionId = ev.sessionId;
                    listener.onResumed(ev.sessionId);
                    break;
                case "stt.partial":
                    listener.onPartial(ev.text);
                    break;
                case "stt.final":
                    listener.onFinal(ev.text);
                    break;
                case "backchannel.audio":
                    listener.onBackchannel(ev.phrase, ev.audioBytes(), ev.cached);
                    break;
                case "backchannel.haptic":
                    listener.onHapticBackchannel(ev.pattern, ev.actionable);
                    break;
                case "intent.speculative":
                case "intent.commit":
                    listener.onIntent(ev.type, ev.text, ev.decision, ev.actionable);
                    break;
                case "action.result.ack":
                    listener.onProbeAck(ev.tool, ev.summary);
                    break;
                case "action.approval_required":
                    listener.onApprovalRequired(ev.text);
                    break;
                case "truth.gated":
                    listener.onTruthGated(ev.text);
                    break;
                case "tts.chunk":
                    listener.onTtsChunk(ev.text, ev.audioBytes());
                    break;
                case "self.correction":
                    listener.onSelfCorrection(ev.text);
                    break;
                case "turn.done":
                    listener.onTurnDone();
                    break;
                case "error":
                    listener.onError(ev.text.isEmpty() ? raw : ev.text);
                    break;
                default:
                    break;
            }
        }
    }
}
