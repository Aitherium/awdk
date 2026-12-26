"""Tests for Track B1 ``aitherd`` feed policy, ``awwall`` allowlists,
signed offline ``.feedpack`` import, CAPTCHA canary & freshness-SLA health,
and airgap scheduler / broker / host integration.

Exercises real Ed25519 signing and verification, real tar.gz archives,
real read-only filesystem permissions, real Linux ``AF_UNIX`` sockets with
``SO_PEERCRED``, real inotify directory watches, and real HTTP API calls.
"""

from __future__ import annotations

import http.client
import io
import json
import os
import stat
import tarfile
import threading
import time
from pathlib import Path
from typing import Dict, Tuple

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from adk.aitherd import broker as broker_mod
from adk.aitherd import cli as cli_mod
from adk.aitherd import feeds_policy as fp_mod
from adk.aitherd import host as host_mod
from adk.aitherd import scheduler as sched_mod


def _gen_ed25519_keypair() -> Tuple[str, str, str]:
    """Return ``(private_hex, public_hex, public_pem)`` for a fresh Ed25519 key."""
    priv = Ed25519PrivateKey.generate()
    priv_hex = priv.private_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PrivateFormat.Raw,
        encryption_algorithm=serialization.NoEncryption(),
    ).hex()
    pub_hex = priv.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    ).hex()
    pub_pem = priv.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("ascii")
    return priv_hex, pub_hex, pub_pem


def _make_stub_bin(directory: Path, name: str) -> Path:
    path = directory / name
    body = (
        "import json, os, sys\n"
        "print(json.dumps({'ok': True, 'bin': os.path.basename(sys.argv[0]), "
        "'argv': sys.argv[1:]}))\n"
    )
    path.write_text(f"#!{os.sys.executable}\n{body}", encoding="utf-8")
    path.chmod(0o755)
    return path


def _start_broker(
    cfg: broker_mod.BrokerConfig,
) -> Tuple[broker_mod.BrokerServer, threading.Thread]:
    srv = broker_mod.BrokerServer(cfg)
    srv.bind()
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    return srv, thread


# ----------------------------------------------------------- 1. awwall & visibility


class TestAwwallEgressAllowlistAndVisibility:
    def test_awwall_policy_covers_all_six_domains_and_blocks_private_or_operator_hosts(
        self,
    ) -> None:
        assert fp_mod.FEED_DOMAINS == (
            "osint",
            "research",
            "tax",
            "law",
            "civics",
            "threat",
        )
        policy = fp_mod.build_awwall_policy()
        assert policy["schema"] == "awwall-egress/v1"
        assert policy["default_action"] == "deny"
        assert policy["visibility_scope"] == fp_mod.FEED_VISIBILITY_PUBLIC
        assert set(policy["domains"].keys()) == set(fp_mod.FEED_DOMAINS)
        for dom_rule in policy["domains"].values():
            assert dom_rule["scheme"] == "https"
            assert dom_rule["ports"] == [443]

        all_hosts = policy["hosts"]
        assert all_hosts and all_hosts == sorted(set(all_hosts))
        for host in all_hosts:
            assert "*" not in host
            assert not fp_mod.is_forbidden_appliance_host(host), f"forbidden host leaked: {host}"

        hosts_txt = fp_mod.format_awwall_hosts()
        assert hosts_txt.splitlines() == all_hosts

        for forbidden in (
            "127.0.0.1",
            "10.0.0.5",
            "172.16.1.1",
            "192.168.1.25",
            "100.64.0.1",
            "169.254.169.254",
            "::1",
            "localhost",
            "*.cisa.gov",
            "hidden.onion",
            "mesh.i2p",
            "printer.local",
            "api.internal",
            "tor-exit.example.org",
            "reticulum-relay.example.org",
            "private-relay.example.org",
        ):
            assert fp_mod.is_forbidden_appliance_host(forbidden), (
                f"expected forbidden host rejection for {forbidden!r}"
            )

    def test_validate_feed_url_strict_https_and_visibility(self) -> None:
        valid_urls = {
            "osint": "https://api.gdeltproject.org/api/v2/doc/doc?query=test",
            "research": "https://export.arxiv.org/api/query?search_query=all:llm",
            "tax": "https://www.irs.gov/rss",
            "law": "https://www.courtlistener.com/api/rest/v4/dockets/",
            "civics": "https://api.congress.gov/v3/bill",
            "threat": "https://www.cisa.gov/sites/default/files/feeds/kev.json",
        }
        for domain, url in valid_urls.items():
            assert fp_mod.validate_feed_url(domain, url)

        bad_cases = [
            ("threat", "http://www.cisa.gov/kev.json"),
            ("threat", "https://www.cisa.gov:8443/kev.json"),
            ("threat", "https://user:pass@www.cisa.gov/kev.json"),
            ("threat", "https://evil-www.cisa.gov/kev.json"),
            ("threat", "https://www.cisa.gov.evil.example/kev.json"),
            ("threat", "https://export.arxiv.org/api/query"),
            ("unknown", "https://www.cisa.gov/kev.json"),
        ]
        for domain, bad_url in bad_cases:
            with pytest.raises(fp_mod.FeedPolicyError):
                fp_mod.validate_feed_url(domain, bad_url)

        # Operator-only feed is excluded on customer appliances by default.
        custom_reg = dict(fp_mod.FEED_REGISTRY)
        custom_reg["op_intel"] = fp_mod.FeedPolicy(
            domain="op_intel",
            visibility=fp_mod.FEED_VISIBILITY_OPERATOR,
            allowed_hosts=("feeds.example.org",),
            sync_interval_seconds=3600,
            max_age_seconds=7200,
            expected_formats=("json",),
        )
        pub_policy = fp_mod.build_awwall_policy(registry=custom_reg)
        assert "op_intel" not in pub_policy["domains"]
        assert "feeds.example.org" not in pub_policy["hosts"]
        with pytest.raises(fp_mod.FeedPolicyError, match="operator_only"):
            fp_mod.validate_feed_url(
                "op_intel",
                "https://feeds.example.org/data.json",
                registry=custom_reg,
                allow_operator_only=False,
            )

        op_policy = fp_mod.build_awwall_policy(registry=custom_reg, include_operator_only=True)
        assert "op_intel" in op_policy["domains"]
        assert "feeds.example.org" in op_policy["hosts"]
        assert fp_mod.validate_feed_url(
            "op_intel",
            "https://feeds.example.org/data.json",
            registry=custom_reg,
            allow_operator_only=True,
        ) == "https://feeds.example.org/data.json"

    def test_cli_feeds_awwall_and_list_subcommands(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        rc = cli_mod.main(["feeds", "awwall", "--format", "json"], load_entry_points=False)
        assert rc == 0
        parsed = json.loads(capsys.readouterr().out)
        assert parsed["schema"] == "awwall-egress/v1"
        assert set(parsed["domains"].keys()) == set(fp_mod.FEED_DOMAINS)

        rc_h = cli_mod.main(
            ["feeds", "awwall", "--format", "hosts", "--domain", "threat"],
            load_entry_points=False,
        )
        assert rc_h == 0
        threat_hosts = capsys.readouterr().out.splitlines()
        assert "www.cisa.gov" in threat_hosts
        assert "export.arxiv.org" not in threat_hosts

        rc_ls = cli_mod.main(["feeds", "list", "--json"], load_entry_points=False)
        assert rc_ls == 0
        listed = json.loads(capsys.readouterr().out)
        assert {d["domain"] for d in listed["domains"]} == set(fp_mod.FEED_DOMAINS)


# ----------------------------------------------------------- 2. CAPTCHA canary & SLA


class TestCaptchaCanaryAndFreshnessSLA:
    @pytest.mark.parametrize(
        ("headers", "body"),
        [
            (
                {"Content-Type": "text/html"},
                b"<html><head><title>Just a moment...</title></head>"
                b"<body>Enable JavaScript and cookies to continue</body></html>",
            ),
            (
                {"Content-Type": "text/html"},
                b"<html><title>Attention Required! | Cloudflare</title>"
                b"<body>Sorry, you have been blocked</body></html>",
            ),
            (
                {"cf-mitigated": "challenge", "Content-Type": "application/json"},
                b'{"vulnerabilities":[{"cveID":"CVE-2026-0001"}]}',
            ),
            (
                {"Content-Type": "text/html"},
                b'<html><body><div class="g-recaptcha" data-sitekey="abc"></div></body></html>',
            ),
            (
                {"Content-Type": "text/html"},
                b'<html><body><div class="h-captcha"></div></body></html>',
            ),
            (
                {"Content-Type": "text/html"},
                b'<html><script src="https://challenges.cloudflare.com/turnstile/v0/api.js">'
                b"</script></html>",
            ),
            (
                {"Content-Type": "text/html"},
                b"<!DOCTYPE html><html><body>Temporary maintenance interstitial page"
                b"</body></html>",
            ),
        ],
    )
    def test_captcha_or_html_on_http_200_never_reports_healthy(
        self, headers: Dict[str, str], body: bytes
    ) -> None:
        verdict = fp_mod.inspect_feed_payload(
            "threat",
            body,
            http_status=200,
            headers=headers,
        )
        assert verdict.ok is False
        assert verdict.status == "poisoned"
        assert verdict.matched_signals

    def test_http_errors_and_truncation_mark_degraded(self) -> None:
        v_503 = fp_mod.inspect_feed_payload("threat", b'{"items":[1]}', http_status=503)
        assert v_503.ok is False and v_503.status == "degraded"

        v_empty = fp_mod.inspect_feed_payload("threat", b"   ", http_status=200)
        assert v_empty.ok is False and v_empty.status == "degraded"

        v_trunc = fp_mod.inspect_feed_payload(
            "threat",
            b'{"vulnerabilities":[{"cveID":"CVE-2026-1111"',
            http_status=200,
            headers={"Content-Type": "application/json"},
        )
        assert v_trunc.ok is False and v_trunc.status == "degraded"

        v_empty_json = fp_mod.inspect_feed_payload(
            "threat",
            b"{}" + b" " * 40,
            http_status=200,
            headers={"Content-Type": "application/json"},
        )
        assert v_empty_json.ok is False and v_empty_json.status == "degraded"

        good_payload = json.dumps(
            {"vulnerabilities": [{"cveID": "CVE-2026-9999", "vendor": "example"}]}
        ).encode("utf-8")
        v_ok = fp_mod.inspect_feed_payload(
            "threat",
            good_payload,
            http_status=200,
            headers={"Content-Type": "application/json"},
        )
        assert v_ok.ok is True
        assert v_ok.status == "healthy"
        assert len(v_ok.sha256) == 64

    def test_health_store_freshness_sla_and_poisoned_degradation(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        now = [time.time()]
        state_path = tmp_path / "feeds-health.json"
        store = fp_mod.FeedHealthStore(state_path=str(state_path), clock=lambda: now[0])

        # Initially all domains are never_fetched -> stale.
        init_rep = store.evaluate_health()
        assert init_rep["overall_status"] == "stale"
        assert set(init_rep["stale_domains"]) == set(fp_mod.FEED_DOMAINS)

        good_blob = json.dumps({"items": [{"id": "rec-1", "title": "verified"}]}).encode("utf-8")
        for dom in fp_mod.FEED_DOMAINS:
            verdict = fp_mod.inspect_feed_payload(
                dom, good_blob, http_status=200, headers={"Content-Type": "application/json"}
            )
            assert verdict.ok is True
            store.record_fetch(dom, verdict, source_mode="online")

        healthy_rep = store.evaluate_health()
        assert healthy_rep["overall_status"] == "healthy"
        assert healthy_rep["ok"] is True
        assert set(healthy_rep["healthy_domains"]) == set(fp_mod.FEED_DOMAINS)
        assert stat.S_IMODE(os.stat(state_path).st_mode) == 0o644

        # CLI health returns 0 when all domains are healthy within SLA.
        rc_ok = cli_mod.main(
            ["feeds", "health", "--state-file", str(state_path), "--json"],
            load_entry_points=False,
        )
        assert rc_ok == 0
        cli_rep = json.loads(capsys.readouterr().out)
        assert cli_rep["overall_status"] == "healthy"

        # Advance past threat SLA (43200s) -> threat becomes stale.
        now[0] += 50000.0
        stale_rep = store.evaluate_health()
        assert stale_rep["overall_status"] == "stale"
        assert "threat" in stale_rep["stale_domains"]
        assert stale_rep["domains"]["threat"]["stale"] is True
        assert stale_rep["domains"]["threat"]["sla_ok"] is False

        # HTTP 200 Cloudflare CAPTCHA on research flips status to degraded/poisoned,
        # while preserving last_ok_sha256.
        good_sha = healthy_rep["domains"]["research"]["last_ok_sha256"]
        poison_verdict = fp_mod.inspect_feed_payload(
            "research",
            b"<html><title>Just a moment...</title><body>cf-browser-verification</body></html>",
            http_status=200,
            headers={"Content-Type": "text/html"},
        )
        store.record_fetch("research", poison_verdict, source_mode="online")

        deg_rep = store.evaluate_health()
        assert deg_rep["overall_status"] == "degraded"
        assert deg_rep["ok"] is False
        assert "research" in deg_rep["degraded_domains"]
        r_info = deg_rep["domains"]["research"]
        assert r_info["status"] == "degraded"
        assert r_info["poisoned"] is True
        assert r_info["last_ok_sha256"] == good_sha
        assert r_info["last_sha256"] == poison_verdict.sha256

        # CLI health returns 1 when degraded.
        rc_deg = cli_mod.main(
            ["feeds", "health", "--state-file", str(state_path), "--json"],
            load_entry_points=False,
        )
        assert rc_deg == 1
        assert json.loads(capsys.readouterr().out)["overall_status"] == "degraded"


# ----------------------------------------------------------- 3. Signed .feedpack


class TestSignedFeedpackVerificationAndImport:
    def test_signed_feedpack_verifies_and_imports_into_readonly_staging(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        priv_hex, pub_hex, pub_pem = _gen_ed25519_keypair()
        pub_hex_file = tmp_path / "feeds-signing.pub"
        pub_hex_file.write_text(pub_hex + "\n", encoding="utf-8")
        pub_pem_file = tmp_path / "feeds-signing.pem"
        pub_pem_file.write_text(pub_pem, encoding="utf-8")

        bundle = tmp_path / "threat-2026.feedpack"
        payload = json.dumps(
            {"vulnerabilities": [{"cveID": "CVE-2026-4242", "severity": "critical"}]}
        ).encode("utf-8")
        meta = fp_mod.create_signed_feedpack(
            bundle,
            domain="threat",
            files={"kev.json": payload},
            private_key_hex=priv_hex,
            bundle_id="threat-2026-001",
        )
        assert meta["domain"] == "threat"
        assert meta["public_key"] == pub_hex

        # Verify against both hex and PEM trusted keys.
        v_hex = fp_mod.verify_feedpack(bundle, pubkey_path=str(pub_hex_file))
        v_pem = fp_mod.verify_feedpack(bundle, pubkey_path=str(pub_pem_file))
        assert v_hex.ok and v_pem.ok
        assert v_hex.bundle_id == "threat-2026-001"
        assert v_hex.tree_digest == meta["tree_digest"]

        # Import into staging and verify strictly read-only permissions + health update.
        staging = tmp_path / "verified"
        state_file = tmp_path / "feeds-health.json"
        imp = fp_mod.verify_and_import_feedpack(
            bundle,
            pubkey_path=str(pub_hex_file),
            staging_dir=str(staging),
            state_path=str(state_file),
        )
        assert imp.ok is True
        staged_root = Path(imp.staging_path)
        assert staged_root.is_dir()
        assert fp_mod.is_readonly_tree(staged_root)
        assert stat.S_IMODE(os.stat(staged_root).st_mode) == 0o555
        kev_file = staged_root / "data" / "kev.json"
        assert kev_file.read_bytes() == payload
        assert stat.S_IMODE(os.stat(kev_file).st_mode) == 0o444

        health = fp_mod.FeedHealthStore(state_path=str(state_file)).evaluate_health()
        t_info = health["domains"]["threat"]
        assert t_info["status"] == "healthy"
        assert t_info["source_mode"] == "offline_feedpack"
        assert t_info["bundle_id"] == "threat-2026-001"
        assert t_info["last_sha256"] == imp.tree_digest

        # CLI verify + import subcommands.
        rc_v = cli_mod.main(
            [
                "feeds",
                "verify",
                "--bundle",
                str(bundle),
                "--pubkey",
                str(pub_pem_file),
                "--json",
            ],
            load_entry_points=False,
        )
        assert rc_v == 0
        assert json.loads(capsys.readouterr().out)["ok"] is True

        cli_staging = tmp_path / "cli-verified"
        rc_i = cli_mod.main(
            [
                "feeds",
                "import",
                "--bundle",
                str(bundle),
                "--pubkey",
                str(pub_hex_file),
                "--staging-dir",
                str(cli_staging),
                "--state-file",
                str(state_file),
                "--json",
            ],
            load_entry_points=False,
        )
        assert rc_i == 0
        cli_out = json.loads(capsys.readouterr().out)
        assert cli_out["ok"] is True
        assert fp_mod.is_readonly_tree(cli_out["staging_path"])

    def test_feedpack_fail_closed_rejections_write_zero_bytes_to_staging(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        priv_hex, pub_hex, _ = _gen_ed25519_keypair()
        _, other_pub_hex, _ = _gen_ed25519_keypair()
        pub_file = tmp_path / "trusted.pub"
        pub_file.write_text(pub_hex + "\n", encoding="utf-8")
        other_pub_file = tmp_path / "other.pub"
        other_pub_file.write_text(other_pub_hex + "\n", encoding="utf-8")

        staging = tmp_path / "verified-clean"
        state_file = tmp_path / "feeds-health.json"
        good_payload = json.dumps({"records": [{"id": 1, "note": "clean"}]}).encode("utf-8")

        # 1) Unsigned archive (missing awseal.json).
        unsigned = tmp_path / "unsigned.feedpack"
        with tarfile.open(unsigned, "w:gz") as tf:
            blob = b'{"schema":"aither-feedpack/v1"}\n'
            info = tarfile.TarInfo("feedpack.manifest.json")
            info.size = len(blob)
            tf.addfile(info, io.BytesIO(blob))
        with pytest.raises(fp_mod.FeedpackVerificationError, match="unsigned"):
            fp_mod.verify_and_import_feedpack(
                unsigned,
                pubkey_path=str(pub_file),
                staging_dir=str(staging),
                state_path=str(state_file),
            )
        assert not staging.exists()

        # 2) Wrong trusted public key.
        valid_bundle = tmp_path / "valid.feedpack"
        fp_mod.create_signed_feedpack(
            valid_bundle,
            domain="law",
            files={"opinions.json": good_payload},
            private_key_hex=priv_hex,
            bundle_id="law-001",
        )
        with pytest.raises(fp_mod.FeedpackVerificationError, match="trusted key"):
            fp_mod.verify_and_import_feedpack(
                valid_bundle,
                pubkey_path=str(other_pub_file),
                staging_dir=str(staging),
                state_path=str(state_file),
            )
        assert not staging.exists()

        # 3) Tampered payload bytes after signing.
        tampered = tmp_path / "tampered.feedpack"
        with tarfile.open(valid_bundle, "r:gz") as src, tarfile.open(tampered, "w:gz") as dst:
            for member in src.getmembers():
                raw = src.extractfile(member).read()  # type: ignore[union-attr]
                if member.name == "data/opinions.json":
                    raw = raw.replace(b"clean", b"EVIL!")
                ni = tarfile.TarInfo(member.name)
                ni.size = len(raw)
                dst.addfile(ni, io.BytesIO(raw))
        with pytest.raises(fp_mod.FeedpackVerificationError, match="SHA-256 mismatch"):
            fp_mod.verify_and_import_feedpack(
                tampered,
                pubkey_path=str(pub_file),
                staging_dir=str(staging),
                state_path=str(state_file),
            )
        assert not staging.exists()

        # CLI import also fails closed (rc=1) on tampered bundle.
        rc_bad = cli_mod.main(
            [
                "feeds",
                "import",
                "--bundle",
                str(tampered),
                "--pubkey",
                str(pub_file),
                "--staging-dir",
                str(staging),
                "--state-file",
                str(state_file),
                "--json",
            ],
            load_entry_points=False,
        )
        assert rc_bad == 1
        assert json.loads(capsys.readouterr().out)["ok"] is False
        assert not staging.exists()

        # 4) Path traversal member in archive.
        traversal = tmp_path / "traversal.feedpack"
        with tarfile.open(traversal, "w:gz") as tf:
            blob = b"pwned"
            info = tarfile.TarInfo("data/../../escape.txt")
            info.size = len(blob)
            tf.addfile(info, io.BytesIO(blob))
        with pytest.raises(fp_mod.FeedpackVerificationError, match="traversal"):
            fp_mod.verify_and_import_feedpack(
                traversal,
                pubkey_path=str(pub_file),
                staging_dir=str(staging),
                state_path=str(state_file),
            )
        assert not staging.exists()

        # 5) Symlink member inside archive.
        sym_archive = tmp_path / "symlink-member.feedpack"
        with tarfile.open(sym_archive, "w:gz") as tf:
            sinfo = tarfile.TarInfo("data/link")
            sinfo.type = tarfile.SYMTYPE
            sinfo.linkname = "/etc/passwd"
            tf.addfile(sinfo)
        with pytest.raises(fp_mod.FeedpackVerificationError, match="non-regular"):
            fp_mod.verify_and_import_feedpack(
                sym_archive,
                pubkey_path=str(pub_file),
                staging_dir=str(staging),
                state_path=str(state_file),
            )
        assert not staging.exists()

        # 6) Symlink bundle file on disk refused.
        link_bundle = tmp_path / "symlink.feedpack"
        link_bundle.symlink_to(valid_bundle)
        with pytest.raises(fp_mod.FeedpackVerificationError, match="symlink"):
            fp_mod.verify_and_import_feedpack(
                link_bundle,
                pubkey_path=str(pub_file),
                staging_dir=str(staging),
                state_path=str(state_file),
            )
        assert not staging.exists()

        # 7) operator_only bundle refused on customer/public appliance, allowed when opted in.
        op_bundle = tmp_path / "op-only.feedpack"
        fp_mod.create_signed_feedpack(
            op_bundle,
            domain="osint",
            files={"feed.json": good_payload},
            private_key_hex=priv_hex,
            visibility=fp_mod.FEED_VISIBILITY_OPERATOR,
            bundle_id="osint-op-001",
        )
        with pytest.raises(fp_mod.FeedpackVerificationError, match="operator_only"):
            fp_mod.verify_and_import_feedpack(
                op_bundle,
                pubkey_path=str(pub_file),
                staging_dir=str(staging),
                allow_operator_only=False,
                state_path=str(state_file),
            )
        assert not staging.exists()

        op_ok = fp_mod.verify_and_import_feedpack(
            op_bundle,
            pubkey_path=str(pub_file),
            staging_dir=str(tmp_path / "op-staging"),
            allow_operator_only=True,
            state_path=str(tmp_path / "op-health.json"),
        )
        assert op_ok.ok is True and op_ok.visibility == fp_mod.FEED_VISIBILITY_OPERATOR

        # 8) Signed bundle containing Cloudflare CAPTCHA page is rejected AND flips health.
        poison_bundle = tmp_path / "poisoned.feedpack"
        fp_mod.create_signed_feedpack(
            poison_bundle,
            domain="civics",
            files={
                "bills.json": (
                    b"<html><head><title>Just a moment...</title></head>"
                    b"<body>Attention Required! | Cloudflare</body></html>"
                )
            },
            private_key_hex=priv_hex,
            bundle_id="civics-cf-001",
        )
        with pytest.raises(fp_mod.FeedpackVerificationError, match="canary"):
            fp_mod.verify_and_import_feedpack(
                poison_bundle,
                pubkey_path=str(pub_file),
                staging_dir=str(staging),
                state_path=str(state_file),
            )
        assert not staging.exists()
        health_after = fp_mod.FeedHealthStore(state_path=str(state_file)).evaluate_health()
        assert health_after["domains"]["civics"]["status"] == "degraded"
        assert health_after["domains"]["civics"]["poisoned"] is True

    def test_health_store_default_path_and_umask_0077_permissions(self, tmp_path: Path) -> None:
        assert fp_mod.DEFAULT_FEEDS_STATE_FILE == "/var/lib/aither/feeds/health.json"
        assert fp_mod.DEFAULT_FEEDS_STATE_FILE.startswith("/var/lib/aither/feeds/")

        verdict = fp_mod.inspect_feed_payload(
            "threat",
            b'{"vulnerabilities":[{"cveID":"CVE-2026-5555"}]}',
            http_status=200,
            headers={"Content-Type": "application/json"},
        )
        old_umask = os.umask(0o077)
        try:
            # 1) Newly created parent dir under UMask=0077 gets explicit 0755 + file 0644.
            new_state = tmp_path / "fresh_feeds" / "health.json"
            fp_mod.FeedHealthStore(state_path=str(new_state)).record_fetch("threat", verdict)
            assert stat.S_IMODE(os.stat(new_state.parent).st_mode) == 0o755
            assert stat.S_IMODE(os.stat(new_state).st_mode) == 0o644

            # 2) Pre-existing 0750 parent (tmpfiles.d root:aitherd) is preserved intact.
            existing_parent = tmp_path / "tmpfiles_feeds"
            existing_parent.mkdir(mode=0o750)
            os.chmod(existing_parent, 0o750)
            ex_state = existing_parent / "health.json"
            fp_mod.FeedHealthStore(state_path=str(ex_state)).record_fetch("threat", verdict)
            assert stat.S_IMODE(os.stat(existing_parent).st_mode) == 0o750
            assert stat.S_IMODE(os.stat(ex_state).st_mode) == 0o644
        finally:
            os.umask(old_umask)

    def test_bounded_decompression_and_rejected_quarantine_prevents_retry_storm(
        self, tmp_path: Path
    ) -> None:
        priv_hex, pub_hex, _ = _gen_ed25519_keypair()
        pub_file = tmp_path / "trusted.pub"
        pub_file.write_text(pub_hex + "\n", encoding="utf-8")
        staging = tmp_path / "verified"
        state_file = tmp_path / "health.json"

        # 1) Archive exceeding max_uncompressed_bytes fails closed without staging writes.
        big_bundle = tmp_path / "large.feedpack"
        fp_mod.create_signed_feedpack(
            big_bundle,
            domain="research",
            files={"papers.json": json.dumps({"pad": "A" * 4096}).encode("utf-8")},
            private_key_hex=priv_hex,
            bundle_id="research-big-001",
        )
        with pytest.raises(fp_mod.FeedpackVerificationError, match="uncompressed size limit"):
            fp_mod.verify_and_import_feedpack(
                big_bundle,
                pubkey_path=str(pub_file),
                staging_dir=str(staging),
                state_path=str(state_file),
                max_uncompressed_bytes=512,
            )
        assert not staging.exists()

        # 2) Rejected drops (tampered file + symlink) move to .rejected/ (0750) so a
        # subsequent scan does not retry-storm.
        incoming = tmp_path / "incoming"
        incoming.mkdir(mode=0o750)
        bad_drop = incoming / "corrupt.feedpack"
        bad_drop.write_bytes(b"corrupted-not-a-tarball")
        target_outside = tmp_path / "outside.feedpack"
        target_outside.write_bytes(b"outside")
        sym_drop = incoming / "escape.feedpack"
        sym_drop.symlink_to(target_outside)

        old_umask = os.umask(0o077)
        try:
            first = fp_mod.import_incoming_feedpacks(
                str(incoming),
                pubkey_path=str(pub_file),
                staging_dir=str(staging),
                state_path=str(state_file),
            )
        finally:
            os.umask(old_umask)

        assert first["ok"] is False
        assert first["imported"] == []
        assert len(first["rejected"]) == 2
        assert not bad_drop.exists()
        assert not sym_drop.exists() and not os.path.islink(sym_drop)
        rej_dir = incoming / ".rejected"
        assert rej_dir.is_dir()
        assert stat.S_IMODE(os.stat(rej_dir).st_mode) == 0o750
        assert (rej_dir / "corrupt.feedpack").is_file()
        assert os.path.islink(rej_dir / "escape.feedpack")
        assert not staging.exists()

        # Second pass sees zero pending drops -> no infinite retry storm.
        second = fp_mod.import_incoming_feedpacks(
            str(incoming),
            pubkey_path=str(pub_file),
            staging_dir=str(staging),
            state_path=str(state_file),
        )
        assert second == {"ok": True, "imported": [], "rejected": []}


# ----------------------------------------------------------- 4. Airgap + Broker + Host


class TestAirgapSchedulerBrokerAndHostFeedsIntegration:
    def test_airgap_blocks_all_outbound_feed_syncs_while_inotify_imports_signed_feedpack(
        self, tmp_path: Path
    ) -> None:
        priv_hex, pub_hex, _ = _gen_ed25519_keypair()
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        _make_stub_bin(bin_dir, "awnix-feeds")
        _make_stub_bin(bin_dir, "awnix-renewal")

        incoming_dir = tmp_path / "feeds-incoming"
        incoming_dir.mkdir(mode=0o750)
        staging_dir = tmp_path / "feeds-verified"
        pubkey_file = tmp_path / "feeds-signing.pub"
        pubkey_file.write_text(pub_hex + "\n", encoding="utf-8")
        state_file = tmp_path / "feeds-health.json"
        audit_file = tmp_path / "broker-audit.jsonl"
        sock_path = str(tmp_path / "broker.sock")

        cfg = broker_mod.BrokerConfig(
            socket_path=sock_path,
            audit_log_path=str(audit_file),
            feeds_incoming_dir=str(incoming_dir),
            feeds_staging_dir=str(staging_dir),
            feeds_pubkey_path=str(pubkey_file),
            feeds_state_path=str(state_file),
            tool_dirs=(str(bin_dir),),
            allowed_uids=frozenset({os.getuid()}),
        )
        srv, thread = _start_broker(cfg)
        try:
            client = broker_mod.BrokerClient(sock_path, timeout=5.0)
            now = [200000.0]
            jobs = sched_mod.default_jobs(
                incoming_lic_path=str(tmp_path / "incoming.lic"),
                mesh_pending_path=str(tmp_path / "pending.json"),
                tz_auto_done_path=str(tmp_path / "tz.done"),
                feeds_incoming_dir=str(incoming_dir),
            )
            feed_sync_jobs = [j for j in jobs if j.verb == "feeds.sync"]
            assert len(feed_sync_jobs) == len(fp_mod.FEED_DOMAINS)
            assert all(j.outbound is True for j in feed_sync_jobs)

            scheduler = sched_mod.HostScheduler(
                client,
                jobs=jobs,
                profile_file=str(tmp_path / "no-profile"),
                active_file=str(tmp_path / "scheduler.active"),
                environ={"AWNIX_PROFILE": "airgap"},
                clock=lambda: now[0],
                tick_seconds=0.1,
                enable_dbus=False,
                enable_inotify=True,
            )
            assert scheduler.airgap is True
            scheduler.start()
            try:
                # 1) Advance clock past all feed intervals -> ZERO feeds.sync calls allowed!
                now[0] += 200000.0
                due = scheduler.run_due_jobs()
                assert all(r.verb != "feeds.sync" for r in due)
                for dom in fp_mod.FEED_DOMAINS:
                    res = scheduler.trigger_job(f"feeds-sync-{dom}", force=True)
                    assert res.dispatched is False
                    assert res.skipped is True
                    assert "airgap" in res.reason

                # 2) Drop a validly signed .feedpack into incoming_dir -> inotify triggers
                # offline-safe `feeds.import` via live broker -> read-only staging + healthy SLA!
                tmp_pack = tmp_path / "staged-threat.tmp"
                fp_mod.create_signed_feedpack(
                    tmp_pack,
                    domain="threat",
                    files={
                        "kev.json": json.dumps(
                            {"vulnerabilities": [{"cveID": "CVE-2026-7777"}]}
                        ).encode("utf-8")
                    },
                    private_key_hex=priv_hex,
                    bundle_id="threat-airgap-001",
                )
                drop_path = incoming_dir / "threat-airgap-001.feedpack"
                os.replace(tmp_pack, drop_path)

                expected_dir = staging_dir / "threat" / "threat-airgap-001"
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline and not expected_dir.is_dir():
                    time.sleep(0.05)

                assert expected_dir.is_dir(), "inotify did not trigger offline feedpack import"
                assert fp_mod.is_readonly_tree(expected_dir)
                assert (incoming_dir / ".processed" / "threat-airgap-001.feedpack").is_file()

                health = fp_mod.FeedHealthStore(state_path=str(state_file)).evaluate_health()
                assert health["domains"]["threat"]["status"] == "healthy"
                assert health["domains"]["threat"]["source_mode"] == "offline_feedpack"

                audit_verbs = [
                    json.loads(ln)["verb"]
                    for ln in audit_file.read_text(encoding="utf-8").splitlines()
                    if ln.strip()
                ]
                assert "feeds.import" in audit_verbs
                assert "feeds.sync" not in audit_verbs
            finally:
                scheduler.stop()
        finally:
            srv.shutdown()
            thread.join(timeout=2.0)

    def test_broker_feeds_verbs_validation_and_confinement(self, tmp_path: Path) -> None:
        priv_hex, pub_hex, _ = _gen_ed25519_keypair()
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        _make_stub_bin(bin_dir, "awnix-feeds")

        incoming = tmp_path / "incoming"
        incoming.mkdir()
        staging = tmp_path / "staging"
        pubkey = tmp_path / "feeds.pub"
        pubkey.write_text(pub_hex + "\n", encoding="utf-8")
        state = tmp_path / "health.json"

        cfg = broker_mod.BrokerConfig(
            audit_log_path=str(tmp_path / "audit.jsonl"),
            feeds_incoming_dir=str(incoming),
            feeds_staging_dir=str(staging),
            feeds_pubkey_path=str(pubkey),
            feeds_state_path=str(state),
            tool_dirs=(str(bin_dir),),
        )
        peer = broker_mod.PeerCred(pid=os.getpid(), uid=0, gid=0)

        # Valid feeds.sync calls literal `awnix-feeds sync <domain> --json`.
        r_sync = broker_mod.dispatch_request(
            {"verb": "feeds.sync", "params": {"domain": "osint"}}, peer, cfg
        )
        assert r_sync["ok"] is True and r_sync["status"] == 200
        assert r_sync["result"]["bin"] == "awnix-feeds"
        assert r_sync["result"]["argv"] == ["sync", "osint", "--json"]

        # Invalid domain or shell injection rejected.
        for bad_dom in ("internal", "osint;id", ""):
            r_bad = broker_mod.dispatch_request(
                {"verb": "feeds.sync", "params": {"domain": bad_dom}}, peer, cfg
            )
            assert r_bad["ok"] is False and r_bad["status"] == 422

        # feeds.import path confinement & symlink refusal.
        outside = tmp_path / "outside.feedpack"
        fp_mod.create_signed_feedpack(
            outside,
            domain="tax",
            files={"irs.json": b'{"updates":[{"id":"rev-1"}]}'},
            private_key_hex=priv_hex,
            bundle_id="tax-001",
        )
        esc_link = incoming / "escape.feedpack"
        esc_link.symlink_to(outside)

        bad_bundles = [
            str(outside),
            str(incoming / "../outside.feedpack"),
            "/home/alice/evil.feedpack",
            "/var/home/alice/evil.feedpack",
            str(incoming / "not-a-feedpack.tar.gz"),
            str(esc_link),
        ]
        for bpath in bad_bundles:
            resp = broker_mod.dispatch_request(
                {"verb": "feeds.import", "params": {"bundle": bpath}}, peer, cfg
            )
            assert resp["ok"] is False, f"expected refusal for {bpath!r}, got {resp}"
            assert resp["status"] in (403, 422)

        # Valid confined .feedpack inside incoming succeeds via broker.
        confined = incoming / "tax-001.feedpack"
        confined.write_bytes(outside.read_bytes())
        r_imp = broker_mod.dispatch_request(
            {"verb": "feeds.import", "params": {"bundle": str(confined)}}, peer, cfg
        )
        assert r_imp["ok"] is True and r_imp["status"] == 200
        assert fp_mod.is_readonly_tree(r_imp["result"]["staging_path"])

        # Tampered .feedpack inside incoming is refused (403).
        bad_pack = incoming / "corrupt.feedpack"
        bad_pack.write_bytes(b"not-a-valid-tar-archive")
        r_corrupt = broker_mod.dispatch_request(
            {"verb": "feeds.import", "params": {"bundle": str(bad_pack)}}, peer, cfg
        )
        assert r_corrupt["ok"] is False and r_corrupt["status"] == 403

    def test_host_api_feeds_health_and_awwall_endpoints(self, tmp_path: Path) -> None:
        state_file = tmp_path / "feeds-health.json"
        store = fp_mod.FeedHealthStore(state_path=str(state_file))
        good_verdict = fp_mod.inspect_feed_payload(
            "threat",
            b'{"vulnerabilities":[{"cveID":"CVE-2026-1000"}]}',
            http_status=200,
            headers={"Content-Type": "application/json"},
        )
        store.record_fetch("threat", good_verdict, source_mode="offline_feedpack", bundle_id="b1")

        settings = host_mod.HostSettings(
            bind="127.0.0.1",
            port=0,
            tls=False,
            broker_socket=str(tmp_path / "unused-broker.sock"),
            profile_file=str(tmp_path / "profile"),
            setup_marker=str(tmp_path / "no-setup.json"),
            setup_code=str(tmp_path / "run" / "setup-code"),
            scheduler_active_file=str(tmp_path / "run" / "scheduler.active"),
            feeds_state_file=str(state_file),
            enable_scheduler=False,
            enable_fleet=False,
            enable_endpoint=False,
        )
        server = host_mod.HostServer(
            ("127.0.0.1", 0), settings, environ={"AWNIX_PROFILE": "airgap"}
        )
        port = int(server.server_address[1])
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            # 1) Unauthenticated calls must be rejected (401).
            for path in ("/api/feeds/health", "/api/feeds/awwall"):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
                try:
                    conn.request("GET", path)
                    resp = conn.getresponse()
                    assert resp.status == 401
                finally:
                    conn.close()

            # 2) Mint a valid session token and verify authenticated responses.
            sid = server.sessions.create(settings.mode())
            headers = {"Cookie": f"{host_mod.COOKIE_NAME}={sid}"}

            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
            try:
                conn.request("GET", "/api/feeds/health", headers=headers)
                resp = conn.getresponse()
                body = json.loads(resp.read().decode("utf-8"))
                assert resp.status == 200
                assert body["airgap"] is True
                assert body["outbound_sync_enabled"] is False
                assert body["domains"]["threat"]["status"] == "healthy"
                assert body["domains"]["threat"]["last_sha256"] == good_verdict.sha256
                assert body["domains"]["osint"]["status"] == "stale"
                assert body["awwall"]["schema"] == "awwall-egress/v1"
            finally:
                conn.close()

            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
            try:
                conn.request("GET", "/api/feeds/awwall", headers=headers)
                resp = conn.getresponse()
                body = json.loads(resp.read().decode("utf-8"))
                assert resp.status == 200
                assert body["schema"] == "awwall-egress/v1"
                assert set(body["domains"].keys()) == set(fp_mod.FEED_DOMAINS)
                assert all(
                    not fp_mod.is_forbidden_appliance_host(h) for h in body["hosts"]
                )
            finally:
                conn.close()
        finally:
            server.shutdown()
            server.server_close()
            t.join(timeout=2.0)
