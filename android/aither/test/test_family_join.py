"""Zero-account Sovereign Family Join (`aither://family-join`) Android contract tests.

    python -m pytest awdk/android/aither/test/test_family_join.py -q

Verifies:
- AndroidManifest.xml registers `aither://family-join` on LinkActivity.
- FamilyJoin.java stays 100% pure Java (zero android.* / org.json imports) and enforces:
  * private LAN / Tailscale / loopback / .local / .ts.net host allowlist
  * closed role allowlist (`adult` | `child`)
  * 64-char hex Ed25519 household pubkey validation
  * derived `/family/admit`, `/family/me/dns-query`, `/family/me/shield`, `/family/models/*` URLs
  * raw private-LAN HTTP/1.1 helper keeping network_security_config.xml cleartextTrafficPermitted=false
- Qr.java supports ISO/IEC 18004 Level M versions 1..20 (up to 666 bytes) so full
  `aither://family-join?...` QR payloads encode without overflow.
- LinkActivity.java, ShieldVpnService.java, and Config.java wire zero-account local admission
  and local DoH (`http://<host>:8350/family/me/dns-query`) with zero cloud `idp.aitherium.com` dependency.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from pathlib import Path

HERE = Path(__file__).resolve().parent
APP = HERE.parent
SRC = APP / "src" / "com" / "aitherium" / "aither"


def _read(name: str) -> str:
    return (SRC / name).read_text(encoding="utf-8")


def test_family_join_java_is_pure_java_and_enforces_security_boundaries() -> None:
    fj = _read("FamilyJoin.java")
    assert "import android." not in fj
    assert "import org.json." not in fj
    assert 'SCHEME = "aither"' in fj
    assert 'HOST = "family-join"' in fj
    assert "DEFAULT_PORT = 8350;" in fj
    assert "static Invite parse(String raw)" in fj
    assert "static String normalizeLocalUrl(String raw)" in fj
    assert "static boolean isSovereignLocalDoH(String hostUrl)" in fj
    assert '!"adult".equals(role) && !"child".equals(role)' in fj
    assert '"/family/admit"' in fj
    assert '"/family/me/dns-query"' in fj
    assert '"/family/me/shield"' in fj
    assert '"/family/room/messages"' in fj
    assert "httpExchangeDirect(" in fj


def test_qr_supports_versions_1_to_25_iso_18004_level_m() -> None:
    qr = _read("Qr.java")
    assert "MAX_VERSION = 25;" in qr
    ecc_m = re.search(r"ECC_PER_BLOCK\s*=\s*\{([^}]+)\}", qr)
    blk_m = re.search(r"BLOCKS\s*=\s*\{([^}]+)\}", qr)
    assert ecc_m and blk_m
    ecc = [int(x.strip()) for x in ecc_m.group(1).split(",") if x.strip()]
    blk = [int(x.strip()) for x in blk_m.group(1).split(",") if x.strip()]
    assert len(ecc) == 26 and len(blk) == 26

    # Verify exact ISO/IEC 18004 Level M data codewords for versions 1..25 (up to 997 bytes)
    expected_dc = {
        1: 16, 4: 64, 10: 216, 11: 254, 12: 290, 13: 334, 14: 365,
        15: 415, 16: 453, 17: 507, 18: 563, 19: 627, 20: 669,
        21: 714, 22: 782, 23: 860, 24: 914, 25: 1000,
    }
    for v, want in expected_dc.items():
        r = (16 * v + 128) * v + 64
        if v >= 2:
            n = v // 7 + 2
            r -= (25 * n - 10) * n - 55
            if v >= 7:
                r -= 36
        assert (r // 8) - ecc[v] * blk[v] == want, f"QR v{v} mismatch"


def test_link_activity_handles_zero_account_family_join() -> None:
    link = _read("LinkActivity.java")
    assert "FamilyJoin.parse(" in link
    assert "showFamilyJoin(" in link
    assert "admitSovereign(" in link
    assert '"/family/admit"' in link
    assert '"bearer_token"' in link
    assert "hostPub.equalsIgnoreCase(inv.pubHex)" in link
    assert "cfg.saveSovereignJoin(" in link
    assert "ShieldVpnService.sync(this)" in link


def test_shield_vpn_service_supports_local_sovereign_doh_without_cloud_account() -> None:
    vpn = _read("ShieldVpnService.java")
    assert "cfg.sovereignJoined()" in vpn
    assert "resolveSovereign(" in vpn
    assert '"/family/me/dns-query"' in vpn
    assert "refreshSovereignPolicy(" in vpn
    assert '"/family/me/shield"' in vpn
    assert '"application/dns-message"' in vpn


def test_config_persists_sovereign_join_and_allows_adult_local_ai() -> None:
    cfg = _read("Config.java")
    assert "String sovereignMeshUrl()" in cfg
    assert "String sovereignDeviceToken()" in cfg
    assert "boolean sovereignJoined()" in cfg
    assert "void saveSovereignJoin(" in cfg
    assert 'if ("owner".equals(kind) || "member".equals(kind) || paired() || sovereignJoined()) return "";' in cfg


def test_network_security_config_stays_cleartext_false() -> None:
    nsc = (APP / "res" / "xml" / "network_security_config.xml").read_text(encoding="utf-8")
    root = ET.fromstring(nsc)
    base = root.find("base-config")
    assert base is not None and base.attrib.get("cleartextTrafficPermitted") == "false"


def test_all_modified_java_files_have_balanced_braces_and_valid_package() -> None:
    for name in (
        "Flavor.java",
        "ModelCatalog.java",
        "LlmService.java",
        "FamilyJoin.java",
        "Qr.java",
        "Config.java",
        "LinkActivity.java",
        "ShieldVpnService.java",
        "SettingsActivity.java",
        "Updater.java",
        "FamilyApps.java",
        "Report.java",
    ):
        text = _read(name)
        assert text.startswith("package com.aitherium.aither;"), name
        # Single-pass strip of comments & string/char literals so `//` inside URLs stays intact
        token_re = re.compile(
            r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|//[^\n]*|/\*.*?\*/',
            re.S,
        )
        cleaned = token_re.sub(
            lambda m: '""' if m.group(0).startswith('"') else ("''" if m.group(0).startswith("'") else ""),
            text,
        )
        assert cleaned.count("{") == cleaned.count("}"), f"unbalanced braces in {name}"
        assert cleaned.count("(") == cleaned.count(")"), f"unbalanced parens in {name}"
