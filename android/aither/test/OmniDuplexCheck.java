package com.aitherium.aither;

import java.io.ByteArrayInputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.ServerSocket;
import java.net.Socket;
import java.nio.charset.StandardCharsets;
import java.util.Arrays;
import java.util.Base64;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicReference;

/**
 * Pure-Java unit + loopback RFC 6455 integration tests for OmniDuplex (shared by phone & Wear OS).
 *   javac --release 11 -d out src/com/aitherium/aither/MeshRemote.java src/com/aitherium/aither/OmniDuplex.java test/OmniDuplexCheck.java
 *   java -cp out com.aitherium.aither.OmniDuplexCheck
 */
public final class OmniDuplexCheck {
    private static int fails;

    private static void eq(String what, Object got, Object want) {
        boolean ok = want == null ? got == null : want.equals(got);
        if (!ok) {
            fails++;
            System.out.println("FAIL " + what + ": got " + got + ", want " + want);
        }
    }

    public static void main(String[] args) throws Exception {
        // 1. Binary channel framing (0x01 audio, 0x02 screen, 0x03 webcam)
        byte[] a = OmniDuplex.frameChannel(OmniDuplex.CHAN_AUDIO, new byte[] {10, 20, 30});
        eq("audio len", a.length, 4);
        eq("audio chan", a[0], (byte) 0x01);
        eq("audio b1", a[1], (byte) 10);

        byte[] s = OmniDuplex.frameChannel(OmniDuplex.CHAN_SCREEN, new byte[] {(byte) 0xFF, (byte) 0xD8});
        eq("screen chan", s[0], (byte) 0x02);
        eq("screen magic", s[1], (byte) 0xFF);

        byte[] w = OmniDuplex.frameChannel(OmniDuplex.CHAN_WEBCAM, new byte[] {1, 2});
        eq("webcam chan", w[0], (byte) 0x03);

        // 2. RFC 6455 Sec-WebSocket-Accept canonical vector (RFC 6455 Section 1.3)
        eq("rfc6455 accept vector",
                OmniDuplex.acceptKey("dGhlIHNhbXBsZSBub25jZQ=="),
                "s3pPLMBiTxaQ9kYGzzhZRbK+xOo=");

        // 3. RFC 6455 masked + unmasked encode/decode (short + 16-bit extended length)
        byte[] payload = "hello omni duplex".getBytes(StandardCharsets.UTF_8);
        byte[] maskedFrame = OmniDuplex.encodeFrame(OmniDuplex.OP_TEXT, payload, true, new byte[] {1, 2, 3, 4});
        OmniDuplex.RawFrame rf = OmniDuplex.readFrame(new ByteArrayInputStream(maskedFrame));
        eq("masked fin", rf.fin, true);
        eq("masked op", rf.opcode, OmniDuplex.OP_TEXT);
        eq("masked payload", new String(rf.payload, StandardCharsets.UTF_8), "hello omni duplex");

        byte[] big = new byte[512];
        Arrays.fill(big, (byte) 0x5A);
        byte[] bigFrame = OmniDuplex.encodeFrame(OmniDuplex.OP_BINARY, big, false, null);
        OmniDuplex.RawFrame brf = OmniDuplex.readFrame(new ByteArrayInputStream(bigFrame));
        eq("big len", brf.payload.length, 512);
        eq("big byte", brf.payload[511], (byte) 0x5A);

        // 4. Minimal JSON event parser (backchannel + audio_base64 + escaped text)
        String wavB64 = Base64.getEncoder().encodeToString("RIFF0000WAVEdata".getBytes(StandardCharsets.US_ASCII));
        OmniDuplex.Event ev = OmniDuplex.parseEvent(
                "{\"type\":\"backchannel.audio\",\"phrase\":\"gotcha.\",\"cached\":true,\"audio_base64\":\"" + wavB64 + "\"}");
        eq("ev type", ev.type, "backchannel.audio");
        eq("ev phrase", ev.phrase, "gotcha.");
        eq("ev cached", ev.cached, true);
        eq("ev wav bytes", new String(ev.audioBytes(), StandardCharsets.US_ASCII), "RIFF0000WAVEdata");

        OmniDuplex.Event ev2 = OmniDuplex.parseEvent(
                "{\"type\":\"intent.speculative\",\"decision\":\"HOLD\",\"actionable\":true,\"text\":\"fix \\\"awzeal\\\" now\"}");
        eq("ev2 type", ev2.type, "intent.speculative");
        eq("ev2 decision", ev2.decision, "HOLD");
        eq("ev2 actionable", ev2.actionable, true);
        eq("ev2 unescaped", ev2.text, "fix \"awzeal\" now");

        // Nitrous events: session.ready resume_token, backchannel.haptic, action.result.ack, nitrousWsUrl
        OmniDuplex.Event ev3 = OmniDuplex.parseEvent(
                "{\"type\":\"session.ready\",\"session_id\":\"nitrous-abc\",\"resume_token\":\"rtok_123456\",\"nitrous_mode\":true,\"dsp_backend\":\"c_native\"}");
        eq("ev3 nitrous", ev3.nitrousMode, true);
        eq("ev3 rtok", ev3.resumeToken, "rtok_123456");
        eq("ev3 dsp", ev3.dspBackend, "c_native");

        OmniDuplex.Event ev4 = OmniDuplex.parseEvent(
                "{\"type\":\"backchannel.haptic\",\"pattern\":\"acting\",\"actionable\":true}");
        eq("ev4 pattern", ev4.pattern, "acting");
        eq("ev4 actionable", ev4.actionable, true);

        eq("nitrous wss url", MeshRemote.nitrousWsUrl("https://100.64.0.1:9448", "AbCdEf0123456789"),
                "wss://100.64.0.1:9448/ws/nitrous/duplex?token=AbCdEf0123456789");

        // 5. Security boundary: public host refused by Session.open
        boolean refusedPublic = false;
        try {
            OmniDuplex.Session.open("https://evil.example:9448", "AbCdEf0123456789", null, 500, null);
        } catch (IOException expected) {
            refusedPublic = true;
        }
        eq("public host refused", refusedPublic, true);

        // 6. Live loopback RFC 6455 WebSocket handshake + bidirectional frame round-trip
        runLoopbackRoundTrip();

        if (fails > 0) {
            System.out.println(fails + " FAILED");
            System.exit(1);
        }
        System.out.println("OmniDuplexCheck OK");
    }

    private static void runLoopbackRoundTrip() throws Exception {
        CountDownLatch gotReady = new CountDownLatch(1);
        CountDownLatch gotBackchannel = new CountDownLatch(1);
        AtomicReference<String> readySid = new AtomicReference<>("");
        AtomicReference<String> bcPhrase = new AtomicReference<>("");
        AtomicReference<byte[]> bcWav = new AtomicReference<>(new byte[0]);
        AtomicReference<byte[]> serverSawBinary = new AtomicReference<>(new byte[0]);
        CountDownLatch serverSawLatch = new CountDownLatch(1);

        try (ServerSocket srv = new ServerSocket(0)) {
            int port = srv.getLocalPort();
            Thread serverThread = new Thread(() -> {
                try (Socket c = srv.accept()) {
                    InputStream in = c.getInputStream();
                    OutputStream out = c.getOutputStream();
                    StringBuilder hdr = new StringBuilder();
                    while (!hdr.toString().endsWith("\r\n\r\n")) {
                        int b = in.read();
                        if (b < 0) return;
                        hdr.append((char) b);
                    }
                    String key = "";
                    for (String line : hdr.toString().split("\r\n")) {
                        if (line.toLowerCase(java.util.Locale.ROOT).startsWith("sec-websocket-key:")) {
                            key = line.substring(line.indexOf(':') + 1).trim();
                        }
                    }
                    String accept = OmniDuplex.acceptKey(key);
                    String resp = "HTTP/1.1 101 Switching Protocols\r\n"
                            + "Upgrade: websocket\r\n"
                            + "Connection: Upgrade\r\n"
                            + "Sec-WebSocket-Accept: " + accept + "\r\n\r\n";
                    out.write(resp.getBytes(StandardCharsets.US_ASCII));
                    byte[] readyJson = "{\"type\":\"session.ready\",\"session_id\":\"omni-loop-1\",\"omni_mode\":true}"
                            .getBytes(StandardCharsets.UTF_8);
                    out.write(OmniDuplex.encodeFrame(OmniDuplex.OP_TEXT, readyJson, false, null));
                    out.flush();

                    OmniDuplex.RawFrame clientFrame = OmniDuplex.readFrame(in);
                    if (clientFrame != null && clientFrame.opcode == OmniDuplex.OP_BINARY) {
                        serverSawBinary.set(clientFrame.payload);
                        serverSawLatch.countDown();
                        String b64 = Base64.getEncoder().encodeToString("RIFFTESTWAV".getBytes(StandardCharsets.US_ASCII));
                        byte[] bcJson = ("{\"type\":\"backchannel.audio\",\"phrase\":\"on it.\",\"cached\":true,\"audio_base64\":\"" + b64 + "\"}")
                                .getBytes(StandardCharsets.UTF_8);
                        out.write(OmniDuplex.encodeFrame(OmniDuplex.OP_TEXT, bcJson, false, null));
                        out.flush();
                    }
                    // Keep socket briefly open until client closes
                    OmniDuplex.readFrame(in);
                } catch (Exception ignored) {}
            }, "omni-test-srv");
            serverThread.setDaemon(true);
            serverThread.start();

            Socket cli = new Socket("127.0.0.1", port);
            OmniDuplex.Session sess = OmniDuplex.Session.openRawSocket(
                    cli, "127.0.0.1:" + port, "/ws/omni/duplex", new OmniDuplex.Listener() {
                        @Override public void onReady(String sessionId, boolean omniMode) {
                            readySid.set(sessionId);
                            gotReady.countDown();
                        }
                        @Override public void onBackchannel(String phrase, byte[] wavBytes, boolean cached) {
                            bcPhrase.set(phrase);
                            bcWav.set(wavBytes);
                            gotBackchannel.countDown();
                        }
                    });
            eq("loopback ready", gotReady.await(3, TimeUnit.SECONDS), true);
            eq("loopback sid", readySid.get(), "omni-loop-1");

            sess.sendAudioPcm16(new byte[] {0x11, 0x22, 0x33, 0x44});
            eq("server got binary", serverSawLatch.await(3, TimeUnit.SECONDS), true);
            byte[] seen = serverSawBinary.get();
            eq("server binary chan", seen.length > 0 ? seen[0] : 0, (byte) 0x01);
            eq("server binary len", seen.length, 5);

            eq("loopback backchannel", gotBackchannel.await(3, TimeUnit.SECONDS), true);
            eq("loopback bc phrase", bcPhrase.get(), "on it.");
            eq("loopback bc wav", new String(bcWav.get(), StandardCharsets.US_ASCII), "RIFFTESTWAV");
            sess.close();
        }
    }
}
