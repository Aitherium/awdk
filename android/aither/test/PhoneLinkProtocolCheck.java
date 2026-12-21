package com.aitherium.aither;

import java.io.ByteArrayInputStream;
import java.nio.charset.StandardCharsets;
import java.util.Arrays;

/**
 * Pure-Java JVM unit tests for PhoneLinkProtocol (zero-ADB QR pairing, RFC 6455 WS codec,
 * 13-byte H.264 packet framing, private LAN validation, and coordinate mapping).
 */
public final class PhoneLinkProtocolCheck {
    private static int fails;

    private static void eq(String what, Object got, Object want) {
        boolean ok = want == null ? got == null : want.equals(got);
        if (!ok) {
            fails++;
            System.out.println("FAIL " + what + ": got " + got + ", want " + want);
        }
    }

    public static void main(String[] args) throws Exception {
        // 1. Private LAN vs public IP validation
        eq("lan 192.168", PhoneLinkProtocol.validLanAddr("192.168.1.122"), true);
        eq("lan 10", PhoneLinkProtocol.validLanAddr("10.0.0.5"), true);
        eq("lan 172.16", PhoneLinkProtocol.validLanAddr("172.20.1.9"), true);
        eq("public rejected", PhoneLinkProtocol.validLanAddr("8.8.8.8"), false);
        eq("tailscale not lan", PhoneLinkProtocol.validLanAddr("100.64.0.31"), false);
        eq("tailscale is direct", PhoneLinkProtocol.validDirectHost("100.64.0.31"), true);
        eq("public not direct", PhoneLinkProtocol.validDirectHost("1.1.1.1"), false);

        // 2. aither://pair QR parsing (matches phone-qr.cjs makeAitherPairQr exact output)
        String uri = "aither://pair?v=1&d=adk-1e1233bd-e4b01ad2&n=DESKTOP-EG38V5F"
                + "&a=192.168.1.122%2C192.168.1.232&m=100.64.0.31&p=47938&c=0123456789abcdef01234567";
        PhoneLinkProtocol.PairQr qr = PhoneLinkProtocol.PairQr.parse(uri);
        eq("qr parsed", qr != null, true);
        eq("qr deskId", qr.deskId, "adk-1e1233bd-e4b01ad2");
        eq("qr deskName", qr.deskName, "DESKTOP-EG38V5F");
        eq("qr lans", qr.lanAddrs, Arrays.asList("192.168.1.122", "192.168.1.232"));
        eq("qr mesh", qr.meshAddr, "100.64.0.31");
        eq("qr port", qr.port, 47938);
        eq("qr direct order", qr.directHosts(), Arrays.asList("192.168.1.122", "192.168.1.232", "100.64.0.31"));

        // Reject public-only QR, bad scheme, short code, bad port
        eq("reject bad scheme", PhoneLinkProtocol.PairQr.parse("https://evil.example/pair?d=pc&a=192.168.1.1&c=0123456789abcdef"), null);
        eq("reject public ip only", PhoneLinkProtocol.PairQr.parse("aither://pair?d=pc&a=8.8.8.8&p=47938&c=0123456789abcdef"), null);
        eq("reject short code", PhoneLinkProtocol.PairQr.parse("aither://pair?d=pc&a=192.168.1.1&p=47938&c=abcd"), null);
        eq("reject low port", PhoneLinkProtocol.PairQr.parse("aither://pair?d=pc&a=192.168.1.1&p=80&c=0123456789abcdef"), null);

        // 3. 13-byte H.264 video packet matches phone-stream.cjs layout
        byte[] nal = new byte[] {0, 0, 0, 1, 0x67, 0x42, (byte) 0xe0, 0x1f};
        byte[] pkt = PhoneLinkProtocol.encodeVideoPacket(true, false, 0x0102030405060708L, 1080, 2340, nal);
        eq("pkt len", pkt.length, 13 + nal.length);
        eq("pkt flags", pkt[0] & 0xFF, 1);
        eq("pkt pts hi", pkt[1] & 0xFF, 1);
        eq("pkt pts lo", pkt[8] & 0xFF, 8);
        eq("pkt w", ((pkt[9] & 0xFF) << 8) | (pkt[10] & 0xFF), 1080);
        eq("pkt h", ((pkt[11] & 0xFF) << 8) | (pkt[12] & 0xFF), 2340);
        eq("pkt nal", Arrays.equals(Arrays.copyOfRange(pkt, 13, pkt.length), nal), true);

        // 4. RFC 6455 Sec-WebSocket-Accept test vector (RFC 6455 §1.3)
        eq("ws accept vector",
                PhoneLinkProtocol.wsAcceptExpected("dGhlIHNhbXBsZSBub25jZQ=="),
                "s3pPLMBiTxaQ9kYGzzhZRbK+xOo=");

        // 5. RFC 6455 masked frame encode + readWsFrame round-trip (small + 16-bit extended length)
        byte[] mask = new byte[] {0x12, 0x34, 0x56, 0x78};
        byte[] msg = "{\"kind\":\"hello\"}".getBytes(StandardCharsets.UTF_8);
        byte[] frame = PhoneLinkProtocol.wsMaskFrame(0x1, msg, mask);
        PhoneLinkProtocol.WsFrame parsed = PhoneLinkProtocol.readWsFrame(new ByteArrayInputStream(frame));
        eq("ws opcode", parsed.opcode, 0x1);
        eq("ws text", parsed.text(), "{\"kind\":\"hello\"}");

        byte[] big = new byte[1500];
        Arrays.fill(big, (byte) 0x5A);
        byte[] bigFrame = PhoneLinkProtocol.wsMaskFrame(0x2, big, mask);
        PhoneLinkProtocol.WsFrame bigParsed = PhoneLinkProtocol.readWsFrame(new ByteArrayInputStream(bigFrame));
        eq("ws big opcode", bigParsed.opcode, 0x2);
        eq("ws big eq", Arrays.equals(bigParsed.payload, big), true);

        // 6. Coordinate scaling
        float[] pt = PhoneLinkProtocol.mapCoords(540, 1170, 1080, 2340, 2160, 4680);
        eq("map x", pt[0], 1080f);
        eq("map y", pt[1], 2340f);

        // 7. Zero-account /link/pair-qr JSON body includes 64-hex Ed25519 pub key
        String pub = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef";
        eq("valid pub hex", PhoneLinkProtocol.validPubHex(pub.toUpperCase()), true);
        eq("invalid pub hex", PhoneLinkProtocol.validPubHex("short"), false);
        String pairBody = PhoneLinkProtocol.buildPairQrBody("abcdef0123456789", "Pixel 10", pub.toUpperCase());
        eq("pair body code", pairBody.contains("\"code\":\"abcdef0123456789\""), true);
        eq("pair body model", pairBody.contains("\"model\":\"Pixel 10\""), true);
        eq("pair body pub lower", pairBody.contains("\"pub\":\"" + pub + "\""), true);

        // 8. Virtual Phone Twin App Drawer apps.sync formatting, sorting, dedupe, and byte cap
        eq("valid pkg", PhoneLinkProtocol.validPackageName("com.example.chat"), true);
        eq("invalid pkg slash", PhoneLinkProtocol.validPackageName("../evil"), false);
        eq("cat game", PhoneLinkProtocol.appCategoryName(0), "game");
        eq("cat social", PhoneLinkProtocol.appCategoryName(4), "social");
        eq("cat productivity", PhoneLinkProtocol.appCategoryName(7), "productivity");
        eq("cat default", PhoneLinkProtocol.appCategoryName(-1), "other");
        String sync = PhoneLinkProtocol.buildAppsSyncJson(Arrays.asList(
                new PhoneLinkProtocol.AppEntry("org.zeta.app", "Zeta", "social", "AAAA"),
                new PhoneLinkProtocol.AppEntry("com.alpha.app", "Alpha", "productivity", "BBBB"),
                new PhoneLinkProtocol.AppEntry("com.alpha.app", "Alpha Dup", "other", "CCCC"),
                new PhoneLinkProtocol.AppEntry("bad pkg!", "Bad", "other", "")
        ), 120, PhoneLinkProtocol.MAX_SYNC_FRAME_BYTES);
        eq("apps.sync kind", sync.startsWith("{\"kind\":\"apps.sync\",\"apps\":["), true);
        eq("apps.sync sorted alpha first", sync.indexOf("com.alpha.app") < sync.indexOf("org.zeta.app"), true);
        eq("apps.sync deduped", sync.contains("Alpha Dup"), false);
        eq("apps.sync filtered invalid pkg", sync.contains("bad pkg"), false);
        eq("apps.sync under 1MiB", sync.getBytes(StandardCharsets.UTF_8).length < (1024 * 1024), true);

        if (fails > 0) {
            System.out.println(fails + " FAILED");
            System.exit(1);
        }
        System.out.println("PhoneLinkProtocolCheck: all ok");
    }
}
