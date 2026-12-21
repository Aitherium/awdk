"""Milestone M1 Android shell & UI contract checks.

    python -m pytest awdk/android/aither/test/test_shell_ui_contracts.py -q
"""

from __future__ import annotations

import re
from pathlib import Path

HERE = Path(__file__).resolve().parent
APP = HERE.parent
SRC = APP / "src" / "com" / "aitherium" / "aither"


def _read(name: str) -> str:
    return (SRC / name).read_text(encoding="utf-8")


def test_early_insets_push_wired_on_page_started():
    main = _read("MainActivity.java")
    shell = _read("Shell.java")
    tabs = _read("AppTabs.java")

    on_started = main.split("public void onPageStarted(", 1)[1].split("\n            }", 1)[0]
    assert "shell.pageStarted(v, url)" in on_started
    assert "shell.pageFinished(v)" in main

    page_started = shell.split("void pageStarted(", 1)[1].split("\n    }", 1)[0]
    assert "v == os" in page_started and "pushInsets(v, url)" in page_started

    page_finished = shell.split("void pageFinished(", 1)[1].split("\n    }", 1)[0]
    assert "v == os" in page_finished and "pushInsets(v, null)" in page_finished

    assert "AppTabs.shouldPushInsets(" in shell
    assert "static boolean shouldPushInsets(String url)" in tabs
    assert "DOMContentLoaded" in tabs
    assert "parseFloat(v)||0" in tabs


def test_dark_bars_and_edge_fit_across_all_native_activities():
    edge = _read("Edge.java")
    main = _read("MainActivity.java")

    assert "static void darkBars(Activity a)" in edge
    assert "APPEARANCE_LIGHT_STATUS_BARS" in edge
    assert "APPEARANCE_LIGHT_NAVIGATION_BARS" in edge
    assert "SYSTEM_UI_FLAG_LIGHT_STATUS_BAR" in edge
    assert "SYSTEM_UI_FLAG_LIGHT_NAVIGATION_BAR" in edge
    assert "Edge.darkBars(this)" in main

    fit_body = edge.split("static void fit(View v)", 1)[1].split("static void fitShell(", 1)[0]
    assert "darkBars(" in fit_body

    for activity in (
        "SettingsActivity.java",
        "MeshActivity.java",
        "UprizeActivity.java",
        "LinkActivity.java",
        "DescribeActivity.java",
        "NearbyDevicesActivity.java",
        "BleJoinActivity.java",
        "AssistActivity.java",
    ):
        assert "Edge.fit(" in _read(activity), activity


def test_assist_activity_theme_and_dark_surface():
    manifest = (APP / "AndroidManifest.xml").read_text(encoding="utf-8")
    assist_block = manifest.split('android:name=".AssistActivity"', 1)[1].split("</activity>", 1)[0]
    assert 'android:theme="@android:style/Theme.DeviceDefault.NoActionBar"' in assist_block

    assist = _read("AssistActivity.java")
    assert "Ui.BG" in assist
    assert "Ui.bar(this)" in assist
    assert "Ui.rule(this)" in assist


def test_process_wide_overlay_suppression_and_window_metrics():
    manifest = (APP / "AndroidManifest.xml").read_text(encoding="utf-8")
    app_open = manifest.split("<application", 1)[1].split(">", 1)[0]
    assert 'android:name=".AitherApp"' in app_open

    app_src = _read("AitherApp.java")
    assert "ActivityLifecycleCallbacks" in app_src
    assert "FairyOverlayService.notifyAppForeground(true)" in app_src
    assert "FairyOverlayService.notifyAppForeground(false)" in app_src
    for excluded in ("ShareActivity", "UpdateActivity", "PasskeyActivity", "EvalActivity"):
        assert excluded in app_src

    main = _read("MainActivity.java")
    assert "FairyOverlayService.notifyAppForeground" not in main

    svc = _read("FairyOverlayService.java")
    assert "AitherApp.isForeground()" in svc
    assert "getCurrentWindowMetrics()" in svc
    assert "getInsetsIgnoringVisibility(" in svc
    assert "WindowInsets.Type.systemBars() | WindowInsets.Type.displayCutout()" in svc
    assert "LAYOUT_IN_DISPLAY_CUTOUT_MODE_SHORT_EDGES" in svc
    assert "setFitInsetsTypes(0)" in svc
    assert "WindowInsets.Type.ime()" in svc
    # Recent HUD updates preserved
    for token in ("FairyOrbView", "DismissTargetView", "answerDecision", "steerSession"):
        assert token in svc


def test_ui_wear_shared_stays_pure_and_branding():
    ui = _read("Ui.java")
    for forbidden in ("android.webkit", "WindowInsetsController", "WindowMetrics"):
        assert forbidden not in ui

    forbidden_brand = "ae" + "ther"
    # ASR dictation lexicon & its test deliberately map spoken mishearings to Aither*
    asr_lexicon_files = {"DictationCommands.java", "DictationCommandsCheck.java"}
    for path in APP.rglob("*"):
        if not path.is_file():
            continue
        if path.name in asr_lexicon_files:
            continue
        if path.suffix.lower() not in {".java", ".xml", ".txt", ".js", ".py"}:
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        assert not re.search(forbidden_brand, text, re.IGNORECASE), str(path)


def test_uprize_native_mode_has_zero_webview_and_radial_touch_guard():
    """Native Android UprizeOS mode: pure Android Views/Canvas, zero WebView to
    uprize.aitherium.com, touch-first concentric radial menu with requestDisallowInterceptTouchEvent,
    zero TextToSpeech/createSpeechRecognizer/RECORD_AUDIO, and zero 'aither-mini' naming."""
    manifest = (APP / "AndroidManifest.xml").read_text(encoding="utf-8")
    assert 'android:name=".UprizeActivity"' in manifest
    uprize_block = manifest.split('android:name=".UprizeActivity"', 1)[1].split("</activity>", 1)[0]
    assert 'android:scheme="aither" android:host="radial"' in uprize_block
    assert 'android:scheme="aither" android:host="uprize"' in uprize_block
    assert 'android:scheme="https" android:host="uprize.aitherium.com"' in uprize_block

    uprize = _read("UprizeActivity.java")
    radial = _read("UprizeRadialView.java")
    launcher = _read("UprizeLauncher.java")

    assert 'SKIN_AITHEROS = "aitheros"' in launcher
    assert 'SKIN_UPRIZEOS = "uprizeos"' in launcher
    assert 'SKIN_GARGBOT = "gargbot"' in launcher

    for src_text in (uprize, radial, launcher):
        assert "android.webkit" not in src_text
        assert "WebView" not in src_text
        assert "TextToSpeech" not in src_text
        assert "createSpeechRecognizer" not in src_text
        assert "RECORD_AUDIO" not in src_text
        assert "aither-mini" not in src_text.lower()

    assert "requestDisallowInterceptTouchEvent(true)" in radial
    assert "UprizeLauncher.hitTest(" in radial
    assert "AssistActivity.requestVoiceStart()" in uprize
    assert "UprizeLauncher.isUprizeUri(" in _read("MainActivity.java")
    assert "UprizeActivity.class" in _read("SettingsActivity.java")
    assert "UprizeActivity.class" in _read("FairyOverlayService.java")


def test_mesh_and_notification_health_hardening():
    """Verify Android mesh reconnect & agent notification delivery fixes across HeartbeatJob,
    DutyService, HolderService, FamilyNotices, Notices, Session, BootReceiver, and MainActivity."""
    heartbeat = _read("HeartbeatJob.java")
    assert "if (!DutyService.isAlive()) Notices.poll(ctx, 0);" in heartbeat
    assert "Session.cookiesForApi()" in heartbeat

    duty = _read("DutyService.java")
    assert "static boolean isAlive()" in duty
    assert "static void wakeNow()" in duty
    assert "registerNetworkCallback(" in duty

    holder = _read("HolderService.java")
    assert "public void onAvailable(Network n)" in holder
    assert 'js("kvStop(); kvStart();");' in holder

    family = _read("FamilyNotices.java")
    assert "android.os.Build.VERSION.SDK_INT < 33" in family
    assert "Session.cookiesForApi()" in family

    notices = _read("Notices.java")
    assert "Session.cookiesForApi()" in notices

    session = _read("Session.java")
    assert "static String selectAuthCookie(" in session
    assert "static String cookiesForApi()" in session
    assert "static String cookiesForOrigin()" in session

    boot = _read("BootReceiver.java")
    assert "catch (RuntimeException ignored)" in boot

    main = _read("MainActivity.java")
    assert "if (cfg.approvalsOnDuty()) DutyService.sync(this);" in main


def test_dead_hub_circuit_breaker_and_license_os_evolutions():
    """Verify Android never auto-dials hardcoded dead hub IPs, auto-reroutes offline nodes,
    and clamps OS evolutions (HomeOS / AitherOS / UprizeOS) to the owner's license."""
    mr = _read("MeshRemote.java")
    assert 'DEFAULT_PRIMARY_HUB = ""' in mr
    assert 'DEFAULT_FALLBACK_HUB = ""' in mr
    assert "cooldownMs(" in mr
    assert "resolveTarget(" in mr
    assert "parseIdentityNodes(" in mr
    assert "skydive-4b-omni" in mr

    mc = _read("MeshClient.java")
    assert "isHubCoolingDown(" in mc
    assert "markHubFailed(" in mc
    assert "/v1/nodes" in mc
    assert "MeshRemote.resolveTarget(" in mc

    oe = _read("OsEvolution.java")
    assert 'STAGE_HOMEOS = "hearth"' in oe
    assert 'STAGE_AITHEROS = "aitheros"' in oe
    assert 'STAGE_UPRIZEOS = "uprizeos"' in oe
    assert "resolveStage(" in oe

    sess = _read("Session.java")
    assert "OsEvolution.parseProfileJson(" in sess

    cfg = _read("Config.java")
    assert "OsEvolution.Profile licenseProfile()" in cfg
    assert "String osStage()" in cfg

    uprize = _read("UprizeActivity.java")
    assert "UprizeLauncher.resolveSkin(" in uprize
    assert "UprizeLauncher.nextAllowedSkin(" in uprize
    assert "MeshRemote.resolvePostureTarget(" in uprize

    bridge = _read("MeshBridge.java")
    assert "public String osEvolution()" in bridge
    assert "available_postures" in bridge


