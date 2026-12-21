"""Wave 5 Android Phone Link + Virtual Phone Twin App Drawer contract tests.

    python -m pytest awdk/android/aither/test/test_phonelink_android.py -q

Verifies:
1. Zero-account LAN QR pairing (`DeskPairActivity.java`, `DeskLinkBridge.java`, `assets/desk-link.html`,
   `PhoneLinkProtocol.java`): includes 64-hex Ed25519 `pub` alongside `code` & `model` in
   `POST /link/pair-qr`, generates local Ed25519 device key + persistent local device ID when not
   yet enrolled with cloud Identity, and signs `X-Aither-Device-Hello` with that exact key.
2. Phone App Drawer sync (`PhoneLinkService.java`, `PhoneControlService.java`, `PhoneLinkProtocol.java`):
   handles `apps.list`, auto-sends bounded `apps.sync` (< 1 MiB, 48x48 PNG base64 icons, max 120 apps)
   right after `sendHello()`, and launches apps via `open-app` fallback even without Accessibility.
3. Play-Store-safe `<queries>` (`AndroidManifest.xml`): declares `ACTION_MAIN` + `CATEGORY_LAUNCHER`
   intent query without `QUERY_ALL_PACKAGES`, while `--family-shield` still strips all PC-Link /
   Accessibility / NotificationListener / MediaProjection components cleanly.
"""

from __future__ import annotations

import importlib.util
import re
import xml.etree.ElementTree as ET
from pathlib import Path

HERE = Path(__file__).resolve().parent
APP = HERE.parent
SRC = APP / "src" / "com" / "aitherium" / "aither"
ANDROID_NS = "http://schemas.android.com/apk/res/android"
A_NAME = f"{{{ANDROID_NS}}}name"


def _read(name: str) -> str:
    return (SRC / name).read_text(encoding="utf-8")


def _load_build():
    spec = importlib.util.spec_from_file_location("aither_build_phonelink_test", APP / "build.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_zero_account_pair_qr_includes_ed25519_pub_and_local_key_init() -> None:
    html = (APP / "assets" / "desk-link.html").read_text(encoding="utf-8")
    assert "window.deskHelloWithPub = async (reqId, relay, nodeId, createIfMissing)" in html
    assert "{create: Boolean(createIfMissing)}" in html
    assert "JSON.stringify({hello: hello, pub: dev.publicHex})" in html

    bridge = _read("DeskLinkBridge.java")
    assert "static final class SignedHello" in bridge
    assert "static String localDeviceId(" in bridge
    assert "local_device_id" in bridge
    assert "static SignedHello signWithPubForService(" in bridge
    assert "deskHelloWithPub(" in bridge
    assert "PhoneLinkProtocol.validPubHex(pub)" in bridge

    pair = _read("DeskPairActivity.java")
    assert "DeskLinkBridge.signWithPubForService(this, qr.deskId, true)" in pair
    assert "PhoneLinkProtocol.buildPairQrBody(" in pair
    assert "signed.pubHex" in pair

    proto = _read("PhoneLinkProtocol.java")
    assert "import android." not in proto
    assert "import org.json." not in proto
    assert "static boolean validPubHex(String pub)" in proto
    assert "static String buildPairQrBody(String code, String model, String pubHex)" in proto
    assert '",\\"pub\\":".' not in proto  # sanity check
    assert '",\\"pub\\":"' in proto


def test_phone_app_drawer_apps_sync_and_open_app_fallback() -> None:
    proto = _read("PhoneLinkProtocol.java")
    assert "MAX_SYNC_APPS = 120;" in proto
    assert "MAX_SYNC_FRAME_BYTES = 900 * 1024;" in proto
    assert "APP_ICON_PX = 48;" in proto
    assert "static boolean validPackageName(String pkg)" in proto
    assert "static String appCategoryName(int androidCategory)" in proto
    assert "static String buildAppsSyncJson(List<AppEntry> rawApps, int maxApps, int maxBytes)" in proto
    assert '\\"kind\\":\\"apps.sync\\",\\"apps\\":[' in proto

    svc = _read("PhoneLinkService.java")
    # Auto-send apps.sync right after sendHello() on /link/screen connect
    assert re.search(r"sendHello\(\);\s*sendAppsSyncAsync\(\);", svc)
    # Handle incoming apps.list from PC
    assert 'case "apps.list":' in svc
    assert "sendAppsSyncAsync();" in svc
    # Advertise apps capability in hello
    assert 'caps.put("apps", true);' in svc
    # Query launcher apps and encode 48x48 PNG base64 icons
    assert "Intent.ACTION_MAIN" in svc
    assert "Intent.CATEGORY_LAUNCHER" in svc
    assert "pm.queryIntentActivities(" in svc
    assert "Bitmap.CompressFormat.PNG" in svc
    assert "PhoneLinkProtocol.APP_ICON_PX" in svc
    assert "PhoneLinkProtocol.buildAppsSyncJson(" in svc
    # open-app falls back to PackageManager launch even when PhoneControlService is null
    assert 'case "open-app":' in svc
    assert "openApp(msg.optString(\"pkg\", \"\"));" in svc
    assert "getPackageManager().getLaunchIntentForPackage(pkg)" in svc
    assert "Intent.FLAG_ACTIVITY_NEW_TASK" in svc
    assert "startActivity(i);" in svc

    ctl = _read("PhoneControlService.java")
    assert "PhoneLinkProtocol.validPackageName(pkg)" in ctl


def test_play_store_safe_launcher_queries_without_query_all_packages(tmp_path: Path) -> None:
    manifest_text = (APP / "AndroidManifest.xml").read_text(encoding="utf-8")
    assert "QUERY_ALL_PACKAGES" not in manifest_text

    root = ET.fromstring(manifest_text)
    perms = {el.attrib.get(A_NAME) for el in root.findall("uses-permission")}
    assert "android.permission.QUERY_ALL_PACKAGES" not in perms
    queries = root.find("queries")
    assert queries is not None
    found_launcher_intent = False
    for intent in queries.findall("intent"):
        actions = {a.attrib.get(A_NAME) for a in intent.findall("action")}
        cats = {c.attrib.get(A_NAME) for c in intent.findall("category")}
        if "android.intent.action.MAIN" in actions and "android.intent.category.LAUNCHER" in cats:
            found_launcher_intent = True
    assert found_launcher_intent, "AndroidManifest.xml <queries> must declare ACTION_MAIN + CATEGORY_LAUNCHER"

    # --family-shield still strips all PC Link / Accessibility / NotificationListener / MediaProjection components
    mod = _load_build()
    fs_manifest = mod.family_shield_manifest(tmp_path)
    fs_text = fs_manifest.read_text(encoding="utf-8")
    assert "QUERY_ALL_PACKAGES" not in fs_text
    fs_root = ET.fromstring(fs_text)
    app = fs_root.find("application")
    assert app is not None
    comp_names = {
        el.attrib.get(A_NAME)
        for tag in ("activity", "service", "receiver", "provider")
        for el in app.findall(tag)
    }
    for stripped in (
        ".DeskPairActivity",
        ".PhoneLinkService",
        ".PhoneControlService",
        ".PhoneNoticeBridgeService",
        ".FairyOverlayService",
    ):
        assert stripped not in comp_names, f"--family-shield leaked {stripped}"
    assert ".ShieldVpnService" in comp_names
    assert ".LinkActivity" in comp_names


def test_wave5_modified_java_files_have_balanced_syntax() -> None:
    token_re = re.compile(
        r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|//[^\n]*|/\*.*?\*/',
        re.S,
    )
    for name in (
        "DeskLinkBridge.java",
        "DeskPairActivity.java",
        "PhoneLinkProtocol.java",
        "PhoneLinkService.java",
        "PhoneControlService.java",
    ):
        text = _read(name)
        assert text.startswith("package com.aitherium.aither;"), name
        cleaned = token_re.sub(
            lambda m: '""' if m.group(0).startswith('"') else ("''" if m.group(0).startswith("'") else ""),
            text,
        )
        assert cleaned.count("{") == cleaned.count("}"), f"unbalanced braces in {name}"
        assert cleaned.count("(") == cleaned.count(")"), f"unbalanced parens in {name}"
