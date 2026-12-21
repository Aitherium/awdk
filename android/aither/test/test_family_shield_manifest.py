"""Automated Play-Protect & Play-Store manifest verification tests for build.py.

    python -m pytest awdk/android/aither/test/test_family_shield_manifest.py -q

Proves:
- `--family-shield` and `--store` manifests parse as valid XML and contain ZERO dropper,
  overlay, battery-exemption, screen-capture, accessibility, or notification-listener
  permissions or components that trigger Google Play Protect "harmful app" warnings.
- `--family-shield` keeps Hearth + Family Room (MainActivity), DNS-only ShieldVpnService
  (BIND_VPN_SERVICE + SUPPORTS_ALWAYS_ON), BLE zero-account pairing, QR aither://family-join
  (LinkActivity), and local AI (LlmService) completely intact.
- `flavor_sources` flips Flavor.STORE / Flavor.FAMILY_SHIELD / Flavor.HAS_AWZEAL_ENGINE and
  ModelCatalog.HAS_AWZEAL_ENGINE accurately, while default sources stay honest (false).
"""

from __future__ import annotations

import importlib.util
import struct
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
APP = HERE.parent
BUILD_PY = APP / "build.py"
ANDROID_NS = "http://schemas.android.com/apk/res/android"
A_NAME = f"{{{ANDROID_NS}}}name"
A_PERM = f"{{{ANDROID_NS}}}permission"
A_FGS = f"{{{ANDROID_NS}}}foregroundServiceType"
A_SCHEME = f"{{{ANDROID_NS}}}scheme"
A_HOST = f"{{{ANDROID_NS}}}host"

PLAY_PROTECT_FORBIDDEN_PERMS = {
    "android.permission.REQUEST_INSTALL_PACKAGES",
    "android.permission.UPDATE_PACKAGES_WITHOUT_USER_ACTION",
    "android.permission.ENFORCE_UPDATE_OWNERSHIP",
    "android.permission.SYSTEM_ALERT_WINDOW",
    "android.permission.REQUEST_IGNORE_BATTERY_OPTIMIZATIONS",
    "android.permission.FOREGROUND_SERVICE_MEDIA_PROJECTION",
    "android.permission.QUERY_ALL_PACKAGES",
}

PLAY_PROTECT_FORBIDDEN_SERVICE_PERMS = {
    "android.permission.BIND_ACCESSIBILITY_SERVICE",
    "android.permission.BIND_NOTIFICATION_LISTENER_SERVICE",
}


def _build():
    spec = importlib.util.spec_from_file_location("aither_build_manifest_test", BUILD_PY)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _parse_manifest(path: Path) -> tuple[set[str], dict[str, ET.Element], ET.Element]:
    root = ET.fromstring(path.read_text(encoding="utf-8"))
    perms = {
        el.attrib[A_NAME]
        for el in root.findall("uses-permission")
        if A_NAME in el.attrib
    }
    app = root.find("application")
    assert app is not None
    comps: dict[str, ET.Element] = {}
    for tag in ("activity", "service", "receiver", "provider"):
        for el in app.findall(tag):
            name = el.attrib.get(A_NAME)
            if name:
                comps[name] = el
    return perms, comps, root


def test_base_manifest_is_valid_xml_and_has_family_join() -> None:
    perms, comps, _ = _parse_manifest(APP / "AndroidManifest.xml")
    assert "android.permission.INTERNET" in perms
    assert ".ShieldVpnService" in comps
    assert ".LinkActivity" in comps
    # aither://family-join intent-filter registered on LinkActivity
    link = comps[".LinkActivity"]
    hosts = {
        (d.attrib.get(A_SCHEME), d.attrib.get(A_HOST))
        for flt in link.findall("intent-filter")
        for d in flt.findall("data")
    }
    assert ("aither", "family-join") in hosts
    assert ("aither", "link") in hosts


def test_family_shield_manifest_has_zero_play_protect_triggers(tmp_path: Path) -> None:
    mod = _build()
    out_manifest = mod.family_shield_manifest(tmp_path)
    perms, comps, _ = _parse_manifest(out_manifest)

    # Zero dropper / overlay / battery-exemption / screen-capture permissions
    leaked_perms = perms & PLAY_PROTECT_FORBIDDEN_PERMS
    assert not leaked_perms, f"--family-shield leaked permissions: {leaked_perms}"

    # Zero spyware / dropper / PC-link components
    for forbidden in (
        ".DeskPairActivity",
        ".FairyOverlayService",
        ".PhoneLinkService",
        ".PhoneControlService",
        ".PhoneNoticeBridgeService",
        ".UpdateActivity",
        ".UpdateResult",
        ".UpdateJob",
        ".FamilyInstallResult",
    ):
        assert forbidden not in comps, f"--family-shield leaked component: {forbidden}"

    # Zero AccessibilityService, NotificationListenerService, or mediaProjection FGS anywhere
    for name, el in comps.items():
        svc_perm = el.attrib.get(A_PERM, "")
        assert svc_perm not in PLAY_PROTECT_FORBIDDEN_SERVICE_PERMS, f"{name} binds {svc_perm}"
        fgs = el.attrib.get(A_FGS, "")
        assert "mediaProjection" not in fgs, f"{name} declares mediaProjection"

    # Must KEEP Hearth + Family Room + DNS-only ShieldVpnService + BLE + QR family-join + Local AI
    for required in (
        ".MainActivity",
        ".SettingsActivity",
        ".LinkActivity",
        ".NearbyDevicesActivity",
        ".BleJoinActivity",
        ".ShieldVpnService",
        ".ShieldWatch",
        ".LlmService",
        ".DutyService",
        ".HeartbeatJob",
    ):
        assert required in comps, f"--family-shield dropped required component: {required}"

    # ShieldVpnService remains DNS-only BIND_VPN_SERVICE with specialUse (not mediaProjection)
    vpn = comps[".ShieldVpnService"]
    assert vpn.attrib.get(A_PERM) == "android.permission.BIND_VPN_SERVICE"
    assert vpn.attrib.get(A_FGS) == "specialUse"

    # BLE permissions remain intact for zero-account nearby pairing
    for ble_perm in (
        "android.permission.BLUETOOTH_SCAN",
        "android.permission.BLUETOOTH_ADVERTISE",
        "android.permission.BLUETOOTH_CONNECT",
    ):
        assert ble_perm in perms, f"--family-shield dropped BLE permission {ble_perm}"

    # aither://family-join intent-filter remains intact
    link = comps[".LinkActivity"]
    hosts = {
        (d.attrib.get(A_SCHEME), d.attrib.get(A_HOST))
        for flt in link.findall("intent-filter")
        for d in flt.findall("data")
    }
    assert ("aither", "family-join") in hosts


def test_store_manifest_has_zero_dropper_overlay_screen_capture_permissions(tmp_path: Path) -> None:
    mod = _build()
    out_manifest = mod.store_manifest(tmp_path)
    perms, comps, _ = _parse_manifest(out_manifest)

    leaked_perms = perms & PLAY_PROTECT_FORBIDDEN_PERMS
    assert not leaked_perms, f"--store leaked permissions: {leaked_perms}"

    for name, el in comps.items():
        svc_perm = el.attrib.get(A_PERM, "")
        assert svc_perm not in PLAY_PROTECT_FORBIDDEN_SERVICE_PERMS, f"--store {name} binds {svc_perm}"
        assert "mediaProjection" not in el.attrib.get(A_FGS, ""), f"--store {name} declares mediaProjection"

    assert ".ShieldVpnService" in comps
    assert ".LlmService" in comps
    assert ".LinkActivity" in comps


def test_flavor_sources_generation_for_all_flags(tmp_path: Path) -> None:
    mod = _build()
    src_dir = APP / "src" / "com" / "aitherium" / "aither"
    all_srcs = [str(p) for p in src_dir.glob("*.java")]

    # 1. --family-shield without awzeal
    fs_out = tmp_path / "fs"
    fs_srcs = mod.flavor_sources(fs_out, all_srcs, store=False, family_shield=True, with_awzeal=False)
    gen_flavor = (fs_out / "gen" / "Flavor.java").read_text(encoding="utf-8")
    assert "STORE = false;" in gen_flavor
    assert "FAMILY_SHIELD = true;" in gen_flavor
    assert "HAS_AWZEAL_ENGINE = false;" in gen_flavor
    assert not (fs_out / "gen" / "ModelCatalog.java").exists()
    assert str(fs_out / "gen" / "Flavor.java") in fs_srcs

    # 2. --family-shield --with-awzeal
    awz_out = tmp_path / "awz"
    awz_srcs = mod.flavor_sources(awz_out, all_srcs, store=False, family_shield=True, with_awzeal=True)
    gen_flavor2 = (awz_out / "gen" / "Flavor.java").read_text(encoding="utf-8")
    gen_cat = (awz_out / "gen" / "ModelCatalog.java").read_text(encoding="utf-8")
    assert "FAMILY_SHIELD = true;" in gen_flavor2
    assert "HAS_AWZEAL_ENGINE = true;" in gen_flavor2
    assert "HAS_AWZEAL_ENGINE = true;" in gen_cat
    assert str(awz_out / "gen" / "ModelCatalog.java") in awz_srcs

    # 3. --store
    st_out = tmp_path / "st"
    mod.store_sources(st_out, all_srcs)
    gen_flavor3 = (st_out / "gen" / "Flavor.java").read_text(encoding="utf-8")
    assert "STORE = true;" in gen_flavor3
    assert "FAMILY_SHIELD = false;" in gen_flavor3
    assert "HAS_AWZEAL_ENGINE = false;" in gen_flavor3


def test_with_awzeal_requires_16kb_aligned_libs(tmp_path: Path, monkeypatch) -> None:
    mod = _build()
    monkeypatch.setattr(mod, "HERE", tmp_path)
    # Missing libs -> fail closed
    with pytest.raises(SystemExit) as exc:
        mod.awzeal_libs()
    assert "build_awzeal_android.py" in str(exc.value)

    # Create minimal valid 64-bit ELF with 16 KB PT_LOAD alignment
    lib_dir = tmp_path / "jniLibs" / "arm64-v8a"
    lib_dir.mkdir(parents=True)
    elf = bytearray(128)
    elf[0:4] = b"\x7fELF"
    elf[4] = 2  # 64-bit
    elf[5] = 1  # little-endian
    struct.pack_into("<H", elf, 0x12, 183)  # EM_AARCH64
    struct.pack_into("<Q", elf, 0x20, 64)   # phoff
    struct.pack_into("<HH", elf, 0x36, 56, 1)  # phentsize, phnum
    struct.pack_into("<IIQQQQQQ", elf, 64, 1, 5, 0, 0, 0, 128, 128, 16384)
    for name in mod.AWZEAL_LIBS:
        (lib_dir / name).write_bytes(bytes(elf))
    libs = mod.awzeal_libs()
    assert [arc for _, arc in libs] == [
        "lib/arm64-v8a/libawzeal_bonsai.so",
        "lib/arm64-v8a/libawzealrunner.so",
    ]
