"""Wave 4B tests: authenticated paid AWPACK channels, signed yank/revocation,
multi-facet `bundle` (`aither.pack/v2`) install & rollback, `community_publish`
multi-facet `install_bundle` + payout helpers, and `adk.addons` signed-repo bridge.
"""

from __future__ import annotations

import hashlib
import http.server
import io
import json
import logging
import tarfile
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx
import pytest

from adk import addons, pack_tools
from adk.addon_lock import lookup
from adk.community_publish import (
    CommunityError,
    Download,
    get_creator_earnings,
    get_payout_status,
    install_bundle,
    start_payout_connect,
)
from adk.pack_manager import (
    EXECUTORS,
    VALID_KINDS,
    AwpackError,
    AwpackManager,
    EntitlementError,
    PackageEntry,
    SignatureVerificationError,
    generate_signing_keypair,
    publish_entry,
    publish_package,
    verify_repo_index,
)
from adk.pack_manager_cli import main as awpack_cli_main

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_tar_gz(files: Dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for rel_name, content in sorted(files.items()):
            info = tarfile.TarInfo(name=rel_name)
            info.size = len(content)
            info.mode = 0o644
            info.mtime = 0
            tf.addfile(info, io.BytesIO(content))
    return buf.getvalue()


def _make_multifacet_bundle(
    pack_id: str = "acme.superbundle",
    *,
    version: str = "1.0.0",
    ext_id: str = "acme-studio",
    extra_skill: Optional[str] = None,
    marker: str = "v1",
) -> bytes:
    top = f"{pack_id}-{version}"
    files: Dict[str, bytes] = {
        f"{top}/pack.yaml": (
            f"schema: aither.pack/v2\n"
            f"id: {pack_id}\n"
            f"name: Acme Super Bundle ({marker})\n"
            f"kind: bundle\n"
            f"version: {version}\n"
            f"provides:\n"
            f"  tools: .toolpack.yaml\n"
            f"  skills:\n"
            f"    - SKILL.md\n"
            f"  agents: agent.yaml\n"
            f"  ui_extensions: extension.json\n"
        ).encode("utf-8"),
        f"{top}/.toolpack.yaml": (
            f"id: {pack_id}\n"
            f"name: Acme Tools {marker}\n"
            f"version: {version}\n"
            f"description: Multi-facet toolpack {marker}\n"
            f"tier: community\n"
        ).encode("utf-8"),
        f"{top}/tools.py": f"MARKER = {marker!r}\n".encode("utf-8"),
        f"{top}/SKILL.md": (
            f"---\nname: {pack_id}\ndescription: Skill for {pack_id} ({marker})\n---\n\n"
            f"# {pack_id} ({marker})\n"
        ).encode("utf-8"),
        f"{top}/agent.yaml": (
            f"id: {pack_id}\n"
            f"name: Acme Agent {marker}\n"
            f"version: {version}\n"
        ).encode("utf-8"),
        f"{top}/SOUL.md": f"# Soul {marker}\n".encode("utf-8"),
        f"{top}/brain_pack.yaml": f"profile: {marker}\n".encode("utf-8"),
        f"{top}/extension.json": json.dumps(
            {
                "schema_version": 1,
                "id": ext_id,
                "name": f"Acme Studio {marker}",
                "role": "utility",
                "runtime": "web",
                "entry": "ui/index.html",
                "app_id": f"org.acme.{ext_id}",
                "capabilities": ["window"],
            },
            indent=2,
        ).encode("utf-8"),
        f"{top}/ui/index.html": f"<!doctype html><h1>Acme {marker}</h1>\n".encode("utf-8"),
    }
    if extra_skill:
        files[f"{top}/skills/{extra_skill}.md"] = (
            f"---\nname: {extra_skill}\ndescription: Extra skill {marker}\n---\n"
            f"# {extra_skill} ({marker})\n"
        ).encode("utf-8")
    return _make_tar_gz(files)


class _AuthRepoServer:
    """Local HTTP server simulating an authenticated Aitherium community AWPACK repo."""

    def __init__(
        self,
        *,
        pub_hex: str,
        required_token: str,
        entitled_tokens: set[str],
        paid_status_when_denied: int = 403,
    ) -> None:
        self.pub_hex = pub_hex
        self.required_token = required_token
        self.entitled_tokens = set(entitled_tokens)
        self.paid_status_when_denied = paid_status_when_denied
        self.index_bytes: bytes = b"{}"
        self.artifacts: Dict[str, Tuple[bytes, bool]] = {}  # path -> (bytes, requires_entitlement)
        self.requests: List[Tuple[str, Dict[str, str]]] = []
        self._server: Optional[http.server.ThreadingHTTPServer] = None
        self.base_url: str = ""

    def start(self) -> str:
        parent = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format, *args):  # noqa: A002
                pass

            def do_GET(self):
                hdrs = {k.lower(): v for k, v in self.headers.items()}
                parent.requests.append((self.path, hdrs))
                auth = hdrs.get("authorization", "")

                if self.path == "/v1/marketplace/community/awpack/pubkey":
                    body = json.dumps(
                        {
                            "algorithm": "ed25519",
                            "public_key_hex": parent.pub_hex,
                            "key_id": parent.pub_hex[:16],
                        }
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(body)
                    return

                if self.path == "/v1/marketplace/community/awpack/repo-index.json":
                    if parent.required_token and auth != f"Bearer {parent.required_token}":
                        self.send_response(401)
                        self.end_headers()
                        self.wfile.write(b'{"detail":"unauthorized"}')
                        return
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(parent.index_bytes)
                    return

                if self.path in parent.artifacts:
                    blob, req_ent = parent.artifacts[self.path]
                    if req_ent:
                        tok = auth[len("Bearer "):] if auth.startswith("Bearer ") else ""
                        if tok not in parent.entitled_tokens:
                            self.send_response(parent.paid_status_when_denied)
                            self.send_header("Content-Type", "application/json")
                            self.end_headers()
                            self.wfile.write(b'{"detail":"purchase required"}')
                            return
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.end_headers()
                    self.wfile.write(blob)
                    return

                self.send_response(404)
                self.end_headers()

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        thread.start()
        host, port = self._server.server_address
        self.base_url = f"http://{host}:{port}"
        return self.base_url

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()


# ---------------------------------------------------------------------------
# 1. Authenticated paid AWPACK channel + 402/403 entitlement + zero token leak
# ---------------------------------------------------------------------------


def test_authenticated_paid_awpack_channel_entitlement_and_zero_token_leak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, capsys
):
    priv_hex, pub_hex = generate_signing_keypair()
    secret_paid_tok = "aither_sk_super_secret_paid_token_999"
    secret_unpaid_tok = "aither_sk_unpaid_user_token_111"

    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", staticmethod(lambda: fake_home))
    monkeypatch.delenv("AITHER_API_KEY", raising=False)
    monkeypatch.delenv("AITHERIUM_API_KEY", raising=False)

    bundle_bytes = _make_multifacet_bundle(
        "acme.paidpack", version="1.0.0", ext_id="acme-paid-ui", marker="paid-v1"
    )
    bundle_sha = hashlib.sha256(bundle_bytes).hexdigest()

    srv = _AuthRepoServer(
        pub_hex=pub_hex,
        required_token="",  # index readable with or without auth, still captures header
        entitled_tokens={secret_paid_tok},
        paid_status_when_denied=403,
    )
    base = srv.start()
    try:
        dl_path = "/v1/marketplace/community/comm.paid42/download"
        srv.artifacts[dl_path] = (bundle_bytes, True)

        index_file = tmp_path / "src-index.json"
        publish_package(
            index_file,
            PackageEntry(
                name="acme.paidpack",
                kind="bundle",
                version="1.0.0",
                channel="stable",
                artifact=f"{base}{dl_path}",
                sha256=bundle_sha,
                summary="Paid community multi-facet bundle",
                requires_entitlement=True,
                metadata={
                    "provenance": "community",
                    "marketplace_listing_id": "comm.paid42",
                    "one_time_cents": 1900,
                },
            ),
            priv_hex,
            repo_id="aitherium-community",
        )
        srv.index_bytes = index_file.read_bytes()

        cfg_path = tmp_path / "awpack.yaml"
        state_dir = tmp_path / "state"
        cli_base = ["--config", str(cfg_path), "--state-dir", str(state_dir), "--json"]

        # `awpack repo add-community` auto-fetches sibling /pubkey and wires auth="aither"
        rc = awpack_cli_main([
            *cli_base,
            "repo",
            "add-community",
            "--url",
            f"{base}/v1/marketplace/community/awpack/repo-index.json",
        ])
        assert rc == 0
        added = json.loads(capsys.readouterr().out)
        assert added["id"] == "aitherium-community"
        assert added["auth"] == "aither"
        assert added["public_key"] == pub_hex

        # Store unpaid token in ~/.aither/auth.json (AuthStore format)
        auth_file = fake_home / ".aither" / "auth.json"
        auth_file.parent.mkdir(parents=True, exist_ok=True)
        auth_file.write_text(
            json.dumps(
                {
                    "version": 1,
                    "active_profile": "portal",
                    "profiles": {"portal": {"access_token": secret_unpaid_tok}},
                }
            ),
            encoding="utf-8",
        )

        mgr = AwpackManager(config_path=cfg_path, state_dir=state_dir)
        synced = mgr.repo_sync()
        assert synced[0]["verified"] is True
        # Confirm bearer token from ~/.aither/auth.json was transmitted on repo sync
        sync_reqs = [h for p, h in srv.requests if p.endswith("/repo-index.json")]
        assert sync_reqs and sync_reqs[-1].get("authorization") == f"Bearer {secret_unpaid_tok}"

        # Unpaid user gets HTTP 403 -> EntitlementError with buy hint and NO token leak
        caplog.set_level(logging.DEBUG)
        with pytest.raises(EntitlementError) as ei:
            mgr.upgrade(
                package="acme.paidpack",
                force_apply=True,
                use_executors=True,
                allow_unsubscribed=True,
            )
        assert ei.value.status_code == 403
        assert "adk pack buy comm.paid42" in str(ei.value)
        assert secret_unpaid_tok not in str(ei.value)

        # Also test HTTP 402 Payment Required
        srv.paid_status_when_denied = 402
        with pytest.raises(EntitlementError) as ei402:
            mgr.upgrade(
                package="acme.paidpack",
                force_apply=True,
                use_executors=True,
                allow_unsubscribed=True,
            )
        assert ei402.value.status_code == 402
        assert "adk pack buy comm.paid42" in str(ei402.value)
        assert secret_unpaid_tok not in str(ei402.value)

        # Tampered index MUST STILL fail closed even with valid bearer token!
        monkeypatch.setenv("AITHER_API_KEY", secret_paid_tok)
        tampered = json.loads(srv.index_bytes.decode("utf-8"))
        tampered["packages"][0]["summary"] = "TAMPERED SUMMARY"
        srv.index_bytes = json.dumps(tampered).encode("utf-8")
        with pytest.raises(SignatureVerificationError):
            mgr.repo_sync()

        # Restore genuine signed index, then tamper artifact bytes -> SHA-256 MUST fail closed!
        srv.index_bytes = index_file.read_bytes()
        mgr.repo_sync()
        srv.artifacts[dl_path] = (bundle_bytes + b"TAMPER", True)
        with pytest.raises(AwpackError, match="sha256 mismatch"):
            mgr.upgrade(
                package="acme.paidpack",
                force_apply=True,
                use_executors=True,
                allow_unsubscribed=True,
            )

        # Genuine paid artifact with valid AITHER_API_KEY succeeds and wires all 4 facets!
        srv.artifacts[dl_path] = (bundle_bytes, True)
        up = mgr.upgrade(
            package="acme.paidpack",
            force_apply=True,
            use_executors=True,
            allow_unsubscribed=True,
        )
        assert up["results"][0]["outcome"] == "applied"
        assert (fake_home / ".aitheros" / "packs" / "acme.paidpack" / "tools.py").is_file()
        assert (fake_home / ".aither" / "skills" / "acme.paidpack" / "SKILL.md").is_file()
        assert (fake_home / ".aither" / "agents" / "acme.paidpack" / "agent.yaml").is_file()
        ext_dir = fake_home / ".local" / "share" / "awnix" / "extensions"
        assert (ext_dir / "acme-paid-ui" / "extension.json").is_file()

        # Verify ZERO token leakage in logs, state.json, config, or upgrade output
        state_text = (state_dir / "state.json").read_text(encoding="utf-8")
        cfg_text = cfg_path.read_text(encoding="utf-8")
        out_text = json.dumps(up)
        log_text = "\n".join(r.getMessage() for r in caplog.records)
        for leaked_surface in (state_text, cfg_text, out_text, log_text):
            assert secret_paid_tok not in leaked_surface
            assert secret_unpaid_tok not in leaked_surface
    finally:
        srv.stop()


def test_cleartext_non_loopback_http_refuses_sending_bearer_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("AITHER_API_KEY", "aither_sk_never_cleartext")
    priv_hex, pub_hex = generate_signing_keypair()
    cfg_path = tmp_path / "awpack.yaml"
    mgr = AwpackManager(config_path=cfg_path, state_dir=tmp_path / "state")
    mgr.repo_add(
        "insecure-remote",
        "http://untrusted.example.com/repo-index.json",
        pub_hex,
        auth="aither",
    )
    with pytest.raises(AwpackError, match="non-HTTPS"):
        mgr.repo_sync("insecure-remote")


def test_repo_list_redacts_inline_auth_header_secret(tmp_path: Path):
    _, pub_hex = generate_signing_keypair()
    mgr = AwpackManager(config_path=tmp_path / "awpack.yaml", state_dir=tmp_path / "state")
    mgr.repo_add(
        "custom-hdr",
        "https://api.aitherium.com/repo-index.json",
        pub_hex,
        auth_header="X-Aither-Secret: top-secret-val",
    )
    listed = mgr.repo_list()
    assert listed[0]["auth_header"] == "X-Aither-Secret: <redacted>"
    assert "top-secret-val" not in json.dumps(listed)


# ---------------------------------------------------------------------------
# 2. Signed yank / revocation blocking + installed security warnings
# ---------------------------------------------------------------------------


def test_signed_yank_blocks_fresh_install_blocks_upgrade_and_warns_installed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
):
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", staticmethod(lambda: fake_home))

    priv_hex, pub_hex = generate_signing_keypair()
    key_file = tmp_path / "signing.key"
    key_file.write_text(priv_hex + "\n", encoding="utf-8")

    b_v1 = _make_multifacet_bundle(
        "acme.revokable", version="1.0.0", ext_id="acme-rev", marker="v1"
    )
    b_v2 = _make_multifacet_bundle(
        "acme.revokable", version="2.0.0", ext_id="acme-rev", marker="v2-bad"
    )
    b_v3 = _make_multifacet_bundle(
        "acme.revokable", version="2.0.1", ext_id="acme-rev", marker="v3-fix"
    )
    art_dir = tmp_path / "artifacts"
    art_dir.mkdir()
    p1 = art_dir / "v1.tar.gz"
    p2 = art_dir / "v2.tar.gz"
    p3 = art_dir / "v3.tar.gz"
    p1.write_bytes(b_v1)
    p2.write_bytes(b_v2)
    p3.write_bytes(b_v3)

    index_path = tmp_path / "repo-index.json"
    cfg_path = tmp_path / "awpack.yaml"
    state_dir = tmp_path / "state"

    # A. Fresh install of a yanked-only package MUST be refused
    publish_entry(
        index_path,
        PackageEntry(
            name="acme.deadonarrival",
            kind="bundle",
            version="0.1.0",
            channel="stable",
            artifact=p1.as_uri(),
            sha256=hashlib.sha256(b_v1).hexdigest(),
            yanked=True,
            yank_reason="CVE-2026-0001 malicious post-install",
        ),
        priv_hex,
    )
    idx_doc = json.loads(index_path.read_text(encoding="utf-8"))
    ok_sig, _ = verify_repo_index(idx_doc, trusted_public_keys=[pub_hex])
    assert ok_sig is True

    mgr = AwpackManager(config_path=cfg_path, state_dir=state_dir)
    mgr.repo_add("official", index_path.as_uri(), pub_hex)
    mgr.subscribe("*", auto_apply="apply")
    mgr.repo_sync()

    chk_doa = {r["name"]: r for r in mgr.check()}
    assert chk_doa["acme.deadonarrival"]["action"] == "yanked"
    assert chk_doa["acme.deadonarrival"]["yanked"] is True
    assert "CVE-2026-0001" in chk_doa["acme.deadonarrival"]["yank_reason"]

    up_doa = mgr.upgrade(package="acme.deadonarrival", force_apply=True, use_executors=True)
    assert up_doa["results"][0]["outcome"] == "yanked"
    assert up_doa["results"][0]["executed"] is False
    assert "acme.deadonarrival" not in mgr.load_state()["installed"]

    # B. Install healthy v1.0.0, then publish yanked v2.0.0 -> upgrade MUST refuse v2.0.0
    publish_package(
        index_path,
        PackageEntry(
            name="acme.revokable",
            kind="bundle",
            version="1.0.0",
            channel="stable",
            artifact=p1.as_uri(),
            sha256=hashlib.sha256(b_v1).hexdigest(),
        ),
        priv_hex,
    )
    mgr.repo_sync()
    up1 = mgr.upgrade(package="acme.revokable", force_apply=True, use_executors=True)
    assert up1["results"][0]["outcome"] == "applied"
    assert mgr.load_state()["installed"]["acme.revokable"]["version"] == "1.0.0"

    # Publish v2.0.0 then yank it via CLI `awpack publish --yank --yank-reason ...` (in-place!)
    publish_package(
        index_path,
        PackageEntry(
            name="acme.revokable",
            kind="bundle",
            version="2.0.0",
            channel="stable",
            artifact=p2.as_uri(),
            sha256=hashlib.sha256(b_v2).hexdigest(),
        ),
        priv_hex,
    )
    rc = awpack_cli_main([
        "--json",
        "publish",
        "--index",
        str(index_path),
        "--name",
        "acme.revokable",
        "--kind",
        "bundle",
        "--version",
        "2.0.0",
        "--yank",
        "--yank-reason",
        "broken-manifest-v2",
        "--key-file",
        str(key_file),
    ])
    assert rc == 0
    pub_out = json.loads(capsys.readouterr().out)
    assert pub_out["yanked"] is True

    mgr.repo_sync()
    up2 = mgr.upgrade(package="acme.revokable", force_apply=True, use_executors=True)
    assert up2["results"][0]["outcome"] == "yanked"
    assert up2["results"][0]["target_version"] == "2.0.0"
    assert up2["results"][0]["executed"] is False
    assert mgr.load_state()["installed"]["acme.revokable"]["version"] == "1.0.0"

    # C. Yank installed v1.0.0 -> list & check emit security warning for `awpack rollback`
    rc = awpack_cli_main([
        "--json",
        "publish",
        "--index",
        str(index_path),
        "--name",
        "acme.revokable",
        "--kind",
        "bundle",
        "--version",
        "1.0.0",
        "--yank",
        "--yank-reason",
        "CVE-2026-9999 critical flaw",
        "--key-file",
        str(key_file),
    ])
    assert rc == 0
    capsys.readouterr()
    mgr.repo_sync()

    listed = [
        r
        for r in mgr.list_packages()
        if r["name"] == "acme.revokable" and r["version"] == "1.0.0"
    ]
    assert listed[0]["yanked"] is True
    assert listed[0]["installed_yanked"] is True
    assert "SECURITY WARNING" in listed[0]["security_warning"]
    assert "awpack rollback acme.revokable" in listed[0]["security_warning"]

    # Non-JSON CLI `check` surfaces the warning to stderr pointing at `awpack rollback`
    rc = awpack_cli_main([
        "--config",
        str(cfg_path),
        "--state-dir",
        str(state_dir),
        "check",
        "--package",
        "acme.revokable",
    ])
    assert rc == 0
    captured = capsys.readouterr()
    assert "SECURITY WARNING" in captured.err
    assert "awpack rollback acme.revokable" in captured.err

    # D. Clean v2.0.1 upgrades away from yanked v1.0.0 while skipping yanked v2.0.0
    publish_package(
        index_path,
        PackageEntry(
            name="acme.revokable",
            kind="bundle",
            version="2.0.1",
            channel="stable",
            artifact=p3.as_uri(),
            sha256=hashlib.sha256(b_v3).hexdigest(),
        ),
        priv_hex,
    )
    mgr.repo_sync()
    up3 = mgr.upgrade(package="acme.revokable", force_apply=True, use_executors=True)
    assert up3["results"][0]["outcome"] == "applied"
    assert up3["results"][0]["target_version"] == "2.0.1"
    assert mgr.load_state()["installed"]["acme.revokable"]["version"] == "2.0.1"


# ---------------------------------------------------------------------------
# 3. Multi-facet `bundle` install, upgrade, rollback & post-verify auto-rollback
# ---------------------------------------------------------------------------


def test_multifacet_bundle_install_upgrade_rollback_and_post_verify(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    assert "bundle" in VALID_KINDS
    assert "bundle" in EXECUTORS

    fake_home = tmp_path / "home"
    (fake_home / ".claude").mkdir(parents=True)  # active Claude harness dir
    monkeypatch.setattr(Path, "home", staticmethod(lambda: fake_home))

    priv_hex, pub_hex = generate_signing_keypair()
    art_dir = tmp_path / "artifacts"
    art_dir.mkdir()

    v1_bytes = _make_multifacet_bundle(
        "acme.omni", version="1.0.0", ext_id="acme-omni-ui", marker="v1"
    )
    v2_bytes = _make_multifacet_bundle(
        "acme.omni",
        version="2.0.0",
        ext_id="acme-omni-ui",
        extra_skill="acme-v2-only",
        marker="v2",
    )
    p1 = art_dir / "acme.omni-1.0.0.tar.gz"
    p2 = art_dir / "acme.omni-2.0.0.tar.gz"
    p1.write_bytes(v1_bytes)
    p2.write_bytes(v2_bytes)

    index_path = tmp_path / "repo-index.json"
    publish_package(
        index_path,
        PackageEntry(
            name="acme.omni",
            kind="bundle",
            version="1.0.0",
            channel="stable",
            artifact=p1.as_uri(),
            sha256=hashlib.sha256(v1_bytes).hexdigest(),
        ),
        priv_hex,
    )

    mgr = AwpackManager(config_path=tmp_path / "awpack.yaml", state_dir=tmp_path / "state")
    mgr.repo_add("local", index_path.as_uri(), pub_hex)
    mgr.subscribe("*", auto_apply="apply")
    mgr.repo_sync()

    # 1. Install v1 with default runner -> compile-rules safely skipped in isolated pytest
    up1 = mgr.upgrade(package="acme.omni", force_apply=True, use_executors=True)
    res1 = up1["results"][0]
    assert res1["outcome"] == "applied"
    assert res1["exec"]["executor"] == "multifacet"
    assert res1["exec"]["compile_rules"]["attempted"] is False

    tools_py = fake_home / ".aitheros" / "packs" / "acme.omni" / "tools.py"
    skill_adk = fake_home / ".aither" / "skills" / "acme.omni" / "SKILL.md"
    skill_claude = fake_home / ".claude" / "skills" / "acme.omni" / "SKILL.md"
    agent_yaml = fake_home / ".aither" / "agents" / "acme.omni" / "agent.yaml"
    agent_soul = fake_home / ".aither" / "agents" / "acme.omni" / "SOUL.md"
    ext_base = fake_home / ".local" / "share" / "awnix" / "extensions" / "acme-omni-ui"
    ext_json = ext_base / "extension.json"
    ext_html = ext_base / "ui" / "index.html"

    assert "MARKER = 'v1'" in tools_py.read_text(encoding="utf-8")
    assert "(v1)" in skill_adk.read_text(encoding="utf-8")
    assert "(v1)" in skill_claude.read_text(encoding="utf-8")
    assert "Acme Agent v1" in agent_yaml.read_text(encoding="utf-8")
    assert "Soul v1" in agent_soul.read_text(encoding="utf-8")
    assert json.loads(ext_json.read_text(encoding="utf-8"))["name"] == "Acme Studio v1"
    assert "Acme v1" in ext_html.read_text(encoding="utf-8")

    # 2. Publish v2.0.0; failing post_verify MUST atomically roll back all 4 facets to v1!
    publish_package(
        index_path,
        PackageEntry(
            name="acme.omni",
            kind="bundle",
            version="2.0.0",
            channel="stable",
            artifact=p2.as_uri(),
            sha256=hashlib.sha256(v2_bytes).hexdigest(),
        ),
        priv_hex,
    )
    mgr.repo_sync()

    with pytest.raises(AwpackError, match="rolled back"):
        mgr.upgrade(
            package="acme.omni",
            force_apply=True,
            use_executors=True,
            post_verify=lambda item, root: False,
        )
    assert "MARKER = 'v1'" in tools_py.read_text(encoding="utf-8")
    assert "(v1)" in skill_adk.read_text(encoding="utf-8")
    assert not (fake_home / ".aither" / "skills" / "acme-v2-only").exists()
    assert "Soul v1" in agent_soul.read_text(encoding="utf-8")
    assert "Acme v1" in ext_html.read_text(encoding="utf-8")
    assert mgr.load_state()["installed"]["acme.omni"]["version"] == "1.0.0"

    # 3. Real upgrade to v2 with injected cmd_runner -> proves `awnix-ext compile-rules` hook
    invoked: List[List[str]] = []

    def fake_runner(argv: List[str]) -> Tuple[int, str]:
        invoked.append(list(argv))
        return 0, '{"ok": true}'

    up2 = mgr.upgrade(
        package="acme.omni",
        force_apply=True,
        use_executors=True,
        cmd_runner=fake_runner,
    )
    assert up2["results"][0]["outcome"] == "applied"
    assert ["awnix-ext", "compile-rules"] in invoked
    assert "MARKER = 'v2'" in tools_py.read_text(encoding="utf-8")
    assert "(v2)" in skill_adk.read_text(encoding="utf-8")
    assert (fake_home / ".aither" / "skills" / "acme-v2-only" / "SKILL.md").is_file()
    assert (fake_home / ".claude" / "skills" / "acme-v2-only" / "SKILL.md").is_file()
    assert "Soul v2" in agent_soul.read_text(encoding="utf-8")
    assert "Acme v2" in ext_html.read_text(encoding="utf-8")

    # 4. Rollback from v2 -> v1 reverts every facet cleanly and removes v2-only skills!
    rb = mgr.rollback("acme.omni", use_executors=True, cmd_runner=fake_runner)
    assert rb["from_version"] == "2.0.0"
    assert rb["to_version"] == "1.0.0"
    assert rb["exec"]["facets_reverted"] >= 5
    assert "MARKER = 'v1'" in tools_py.read_text(encoding="utf-8")
    assert "(v1)" in skill_adk.read_text(encoding="utf-8")
    assert "(v1)" in skill_claude.read_text(encoding="utf-8")
    assert not (fake_home / ".aither" / "skills" / "acme-v2-only" / "SKILL.md").exists()
    assert "Soul v1" in agent_soul.read_text(encoding="utf-8")
    assert "Acme v1" in ext_html.read_text(encoding="utf-8")
    assert mgr.load_state()["installed"]["acme.omni"]["version"] == "1.0.0"

    # 5. Rollback of initial v1 install cleanly removes all 4 facets
    rb0 = mgr.rollback("acme.omni", use_executors=True, cmd_runner=fake_runner)
    assert rb0["from_version"] == "1.0.0"
    assert rb0["to_version"] is None
    assert not tools_py.exists()
    assert not skill_adk.exists()
    assert not skill_claude.exists()
    assert not agent_yaml.exists()
    assert not ext_json.exists()
    assert "acme.omni" not in mgr.load_state()["installed"]


# ---------------------------------------------------------------------------
# 4. `community_publish` multi-facet `install_bundle` + payout/earnings helpers
# ---------------------------------------------------------------------------


def test_community_publish_multifacet_install_bundle_and_ownership_guards(tmp_path: Path):
    packs_dir = tmp_path / "packs"
    skills_dir = tmp_path / "skills"
    agents_dir = tmp_path / "agents"
    extensions_dir = tmp_path / "extensions"

    data_v1 = _make_multifacet_bundle(
        "dev.creatorpack",
        version="1.0.0",
        ext_id="dev-creator-app",
        extra_skill="dev-extra-skill",
        marker="v1",
    )
    dl1 = Download(
        data=data_v1,
        sha256=hashlib.sha256(data_v1).hexdigest(),
        signature=None,
        version="1.0.0",
    )
    target = install_bundle(
        dl1,
        "comm.listing1",
        packs_dir,
        skills_dir=skills_dir,
        agents_dir=agents_dir,
        extensions_dir=extensions_dir,
    )

    assert target == (packs_dir / "dev.creatorpack").resolve()
    assert (target / "pack.yaml").is_file()
    assert (target / ".toolpack.yaml").is_file()
    assert (target / ".community-facets.json").is_file()
    assert (skills_dir / "dev.creatorpack" / "SKILL.md").is_file()
    assert (skills_dir / "dev-extra-skill" / "SKILL.md").is_file()
    assert (agents_dir / "dev.creatorpack" / "agent.yaml").is_file()
    assert (agents_dir / "dev.creatorpack" / "SOUL.md").is_file()
    assert (extensions_dir / "dev-creator-app" / "extension.json").is_file()
    assert (extensions_dir / "dev-creator-app" / "ui" / "index.html").is_file()

    # Different listing trying to hijack the same pack/facets is REFUSED
    with pytest.raises(CommunityError):
        install_bundle(
            dl1,
            "comm.evil2",
            packs_dir,
            skills_dir=skills_dir,
            agents_dir=agents_dir,
            extensions_dir=extensions_dir,
        )

    # Reinstall of same listing updates all facets cleanly
    data_v2 = _make_multifacet_bundle(
        "dev.creatorpack", version="1.1.0", ext_id="dev-creator-app", marker="v2"
    )
    dl2 = Download(
        data=data_v2,
        sha256=hashlib.sha256(data_v2).hexdigest(),
        signature=None,
        version="1.1.0",
    )
    target2 = install_bundle(
        dl2,
        "comm.listing1",
        packs_dir,
        skills_dir=skills_dir,
        agents_dir=agents_dir,
        extensions_dir=extensions_dir,
    )
    assert target2 == target
    assert "MARKER = 'v2'" in (target2 / "tools.py").read_text(encoding="utf-8")
    assert "(v2)" in (skills_dir / "dev.creatorpack" / "SKILL.md").read_text(encoding="utf-8")
    assert "Soul v2" in (agents_dir / "dev.creatorpack" / "SOUL.md").read_text(encoding="utf-8")
    ui_idx = extensions_dir / "dev-creator-app" / "ui" / "index.html"
    assert "Acme v2" in ui_idx.read_text(encoding="utf-8")


def test_community_publish_payout_and_earnings_helpers():
    seen: List[Tuple[str, str, Dict[str, Any], Dict[str, str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else {}
        seen.append((request.method, request.url.path, body, dict(request.headers)))
        if request.url.path == "/v1/marketplace/community/payout/connect/status":
            return httpx.Response(
                200,
                json={"connected": True, "payouts_enabled": True, "account_id": "acct_123"},
            )
        if request.url.path == "/v1/marketplace/community/payout/connect":
            return httpx.Response(200, json={"ok": True, "url": "https://connect.stripe.test/onboard/abc"})
        if request.url.path == "/v1/marketplace/community/my/earnings":
            return httpx.Response(
                200,
                json={
                    "publisher_id": "pub_1",
                    "total_earned_cents": 8000,
                    "pending_cents": 2000,
                    "paid_cents": 6000,
                },
            )
        return httpx.Response(404, json={"detail": "not found"})

    headers = {"Authorization": "Bearer creator-tok"}
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        st = get_payout_status(client, "https://api.aitherium.com/", headers)
        assert st["payouts_enabled"] is True
        assert st["account_id"] == "acct_123"

        conn = start_payout_connect(
            client,
            "https://api.aitherium.com",
            headers,
            return_url="https://app.aitherium.com/done",
            refresh_url="https://app.aitherium.com/refresh",
        )
        assert conn["ok"] is True
        assert "stripe.test" in conn["url"]

        earn = get_creator_earnings(client, "https://api.aitherium.com", headers)
        assert earn["total_earned_cents"] == 8000

    assert [s[:2] for s in seen] == [
        ("GET", "/v1/marketplace/community/payout/connect/status"),
        ("POST", "/v1/marketplace/community/payout/connect"),
        ("GET", "/v1/marketplace/community/my/earnings"),
    ]
    assert seen[1][2]["return_url"] == "https://app.aitherium.com/done"
    assert seen[1][2]["refresh_url"] == "https://app.aitherium.com/refresh"

    # Non-2xx raises CommunityError
    with httpx.Client(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(503, json={"detail": "stripe unavailable"})
        )
    ) as err_client:
        with pytest.raises(CommunityError) as ei:
            get_payout_status(err_client, "https://api.aitherium.com", headers)
        assert ei.value.status == 503


# ---------------------------------------------------------------------------
# 5. `adk.addons` bridge to signed `adk.pack_manager` repos
# ---------------------------------------------------------------------------


def test_addons_bridge_signed_awpack_repos_approval_gate_and_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", staticmethod(lambda: fake_home))
    monkeypatch.setenv("AITHER_ADDON_LOCK", str(fake_home / ".aither" / "addons.lock.json"))
    monkeypatch.setenv("AITHER_ADK_STATE_DIR", str(tmp_path / "adk-state"))
    monkeypatch.delenv("AWPACK_CONFIG", raising=False)
    monkeypatch.delenv("AWPACK_STATE_DIR", raising=False)
    monkeypatch.delenv("AITHER_TOOL_APPROVAL", raising=False)
    # Simulate legacy awpack CLI absent so ONLY signed adk.pack_manager repos answer!
    monkeypatch.setattr(addons, "_brick", lambda *a, **k: (127, "", "awpack is not installed"))
    monkeypatch.setattr(addons, "_registry_list", lambda **_kw: ([], ""))
    addons.clear_cache()

    priv_off, pub_off = generate_signing_keypair()
    priv_comm, pub_comm = generate_signing_keypair()

    art_dir = tmp_path / "arts"
    art_dir.mkdir()
    comm_blob = _make_multifacet_bundle(
        "comm-kit", version="1.2.0", ext_id="comm-kit-app", marker="comm"
    )
    off_blob = _make_multifacet_bundle(
        "official-kit", version="2.0.0", ext_id="official-kit-app", marker="off"
    )
    comm_file = art_dir / "comm-kit-1.2.0.tar.gz"
    off_file = art_dir / "official-kit-2.0.0.tar.gz"
    comm_file.write_bytes(comm_blob)
    off_file.write_bytes(off_blob)

    idx_off = tmp_path / "official-index.json"
    idx_comm = tmp_path / "community-index.json"

    publish_package(
        idx_off,
        PackageEntry(
            name="official-kit",
            kind="bundle",
            version="2.0.0",
            channel="stable",
            artifact=off_file.as_uri(),
            sha256=hashlib.sha256(off_blob).hexdigest(),
            summary="First-party signed bundle",
            metadata={"provenance": "first-party", "tags": ["official", "bundle"]},
        ),
        priv_off,
        repo_id="aitherium-official",
    )
    publish_package(
        idx_comm,
        PackageEntry(
            name="comm-kit",
            kind="bundle",
            version="1.2.0",
            channel="stable",
            artifact=comm_file.as_uri(),
            sha256=hashlib.sha256(comm_blob).hexdigest(),
            summary="Community signed multi-facet bundle",
            metadata={
                "provenance": "community",
                "marketplace_listing_id": "comm.kit1",
                "tags": ["community"],
            },
        ),
        priv_comm,
        repo_id="aitherium-community",
    )
    publish_package(
        idx_comm,
        PackageEntry(
            name="yanked-kit",
            kind="bundle",
            version="0.9.0",
            channel="stable",
            artifact=comm_file.as_uri(),
            sha256=hashlib.sha256(comm_blob).hexdigest(),
            summary="Revoked community bundle",
            yanked=True,
            yank_reason="security recall",
            metadata={"provenance": "community"},
        ),
        priv_comm,
        repo_id="aitherium-community",
    )

    mgr = AwpackManager()
    mgr.repo_add("aitherium-official", idx_off.as_uri(), pub_off, priority=100)
    mgr.repo_add("aitherium-community", idx_comm.as_uri(), pub_comm, priority=90, auth="aither")
    mgr.repo_sync()
    addons.clear_cache()

    # 1. Search discovers both clean signed packs and hides yanked packs
    hits, down = addons.search("kit", kinds=("awpack",))
    assert down == {}
    hit_ids = {h.id for h in hits}
    assert {"official-kit", "comm-kit"} <= hit_ids
    assert "yanked-kit" not in hit_ids

    # 2. Provenance -> trust_of & agent approval gate
    assert addons.trust_of("official-kit") == "official"
    assert addons.trust_of("comm-kit") == "community"
    assert pack_tools.needs_install_approval({"pack_id": "official-kit"}) is False
    assert pack_tools.needs_install_approval({"pack_id": "comm-kit"}) is True

    # 3. Installing community signed pack without consent is REFUSED
    refused = addons.install("comm-kit")
    assert refused.ok is False
    assert "--allow-community" in refused.detail

    # 4. Community signed pack WITH consent installs all 4 facets + writes verified lock row
    ok_comm = addons.install("comm-kit", allow_community=True)
    assert ok_comm.ok is True, ok_comm.detail
    assert (fake_home / ".aitheros" / "packs" / "comm-kit" / "tools.py").is_file()
    assert (fake_home / ".aither" / "skills" / "comm-kit" / "SKILL.md").is_file()
    assert (fake_home / ".aither" / "agents" / "comm-kit" / "agent.yaml").is_file()
    comm_ext = fake_home / ".local" / "share" / "awnix" / "extensions" / "comm-kit-app"
    assert (comm_ext / "extension.json").is_file()

    row = lookup("comm-kit", "awpack")
    assert row is not None
    assert row["signature"] == "verified"
    assert row["trust"] == "community"
    assert row["source"] == "awpack-repo:aitherium-community"
    assert row["sha256"] == hashlib.sha256(comm_blob).hexdigest()

    # 5. Installing official signed pack succeeds without allow_community
    ok_off = addons.install("official-kit")
    assert ok_off.ok is True, ok_off.detail
    assert lookup("official-kit", "awpack")["trust"] == "official"

    # 6. Installing yanked signed pack is refused
    bad_yank = addons.install("yanked-kit", allow_community=True)
    assert bad_yank.ok is False
    assert "yanked" in bad_yank.detail.lower()

    # 7. Removing signed pack cleans up lock and rolls back installed facets
    rem = addons.remove("comm-kit")
    assert rem.ok is True
    assert lookup("comm-kit", "awpack") is None
    assert not (fake_home / ".aitheros" / "packs" / "comm-kit").exists()


def test_single_facet_kinds_and_addons_paid_entitlement_flow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Verify kind:ui extension app, kind:skillpack, kind:agent, and kind:toolpack
    install cleanly even from extensionless `/download` URLs, and addons.install
    surfaces `adk pack buy <listing-id>` on HTTP 403."""
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", staticmethod(lambda: fake_home))
    monkeypatch.setenv("AITHER_ADDON_LOCK", str(fake_home / ".aither" / "addons.lock.json"))
    monkeypatch.delenv("AWPACK_CONFIG", raising=False)
    monkeypatch.delenv("AWPACK_STATE_DIR", raising=False)
    monkeypatch.delenv("AITHER_API_KEY", raising=False)
    monkeypatch.setattr(addons, "_brick", lambda *a, **k: (127, "", "awpack is not installed"))
    monkeypatch.setattr(addons, "_registry_list", lambda **_kw: ([], ""))
    addons.clear_cache()

    priv_hex, pub_hex = generate_signing_keypair()

    ui_app_blob = _make_tar_gz({
        "app-1.0.0/pack.yaml": (
            b"schema: aither.pack/v2\nid: acme.widget\nkind: ui\nversion: 1.0.0\n"
        ),
        "app-1.0.0/extension.json": json.dumps({
            "schema_version": 1,
            "id": "acme-widget",
            "name": "Acme Widget",
            "role": "utility",
            "runtime": "web",
            "entry": "ui/index.html",
            "app_id": "org.acme.widget",
            "capabilities": ["window"],
        }).encode("utf-8"),
        "app-1.0.0/ui/index.html": b"<h1>Widget</h1>\n",
    })
    skill_blob = _make_tar_gz({
        "sk-1.0.0/pack.yaml": (
            b"schema: aither.pack/v2\nid: acme.skill\nkind: skillpack\nversion: 1.0.0\n"
        ),
        "sk-1.0.0/SKILL.md": (
            b"---\nname: acme-skill\ndescription: standalone skill\n---\n# Skill\n"
        ),
    })
    agent_blob = _make_tar_gz({
        "ag-1.0.0/pack.yaml": (
            b"schema: aither.pack/v2\nid: acme.agent\nkind: agent\nversion: 1.0.0\n"
        ),
        "ag-1.0.0/agent.yaml": b"id: acme-agent\nname: Acme Agent\n",
        "ag-1.0.0/SOUL.md": b"# Acme Agent Soul\n",
    })
    tp_blob = _make_tar_gz({
        "tp-1.0.0/.toolpack.yaml": (
            b"id: acme.tools\nname: Acme Tools\nversion: 1.0.0\ndescription: tools\n"
        ),
        "tp-1.0.0/tools.py": b"TOOLS = True\n",
    })

    srv = _AuthRepoServer(
        pub_hex=pub_hex,
        required_token="",
        entitled_tokens={"paid-ok-tok"},
        paid_status_when_denied=403,
    )
    base = srv.start()
    try:
        srv.artifacts["/v1/marketplace/community/comm.ui1/download"] = (ui_app_blob, False)
        srv.artifacts["/v1/marketplace/community/comm.sk1/download"] = (skill_blob, False)
        srv.artifacts["/v1/marketplace/community/comm.ag1/download"] = (agent_blob, False)
        srv.artifacts["/v1/marketplace/community/comm.tp1/download"] = (tp_blob, True)

        idx_file = tmp_path / "comm-index.json"
        for pkg in (
            PackageEntry(
                name="acme.widget",
                kind="ui",
                version="1.0.0",
                channel="stable",
                artifact=f"{base}/v1/marketplace/community/comm.ui1/download",
                sha256=hashlib.sha256(ui_app_blob).hexdigest(),
                metadata={"provenance": "community", "marketplace_listing_id": "comm.ui1"},
            ),
            PackageEntry(
                name="acme.skill",
                kind="skillpack",
                version="1.0.0",
                channel="stable",
                artifact=f"{base}/v1/marketplace/community/comm.sk1/download",
                sha256=hashlib.sha256(skill_blob).hexdigest(),
                metadata={"provenance": "community", "marketplace_listing_id": "comm.sk1"},
            ),
            PackageEntry(
                name="acme.agent",
                kind="agent",
                version="1.0.0",
                channel="stable",
                artifact=f"{base}/v1/marketplace/community/comm.ag1/download",
                sha256=hashlib.sha256(agent_blob).hexdigest(),
                metadata={"provenance": "community", "marketplace_listing_id": "comm.ag1"},
            ),
            PackageEntry(
                name="acme.tools",
                kind="toolpack",
                version="1.0.0",
                channel="stable",
                artifact=f"{base}/v1/marketplace/community/comm.tp1/download",
                sha256=hashlib.sha256(tp_blob).hexdigest(),
                requires_entitlement=True,
                metadata={"provenance": "community", "marketplace_listing_id": "comm.tp1"},
            ),
        ):
            publish_package(idx_file, pkg, priv_hex, repo_id="aitherium-community")
        srv.index_bytes = idx_file.read_bytes()

        mgr = AwpackManager()
        mgr.repo_add_community(
            url=f"{base}/v1/marketplace/community/awpack/repo-index.json",
        )
        mgr.repo_sync()
        addons.clear_cache()

        assert addons.install("acme.widget", allow_community=True).ok is True
        widget_ext = fake_home / ".local" / "share" / "awnix" / "extensions" / "acme-widget"
        assert (widget_ext / "extension.json").is_file()
        assert (widget_ext / "ui" / "index.html").is_file()

        assert addons.install("acme.skill", allow_community=True).ok is True
        assert (fake_home / ".aither" / "skills" / "acme-skill" / "SKILL.md").is_file()

        assert addons.install("acme.agent", allow_community=True).ok is True
        assert (fake_home / ".aither" / "agents" / "acme-agent" / "agent.yaml").is_file()

        # Paid toolpack denied without entitled token -> actionable `adk pack buy comm.tp1`
        denied = addons.install("acme.tools", allow_community=True)
        assert denied.ok is False
        assert "adk pack buy comm.tp1" in denied.detail
        assert denied.next == "adk pack buy comm.tp1"

        # With entitled token -> installs toolpack cleanly from extensionless `/download` URL
        monkeypatch.setenv("AITHER_API_KEY", "paid-ok-tok")
        ok_tp = addons.install("acme.tools", allow_community=True)
        assert ok_tp.ok is True, ok_tp.detail
        assert (fake_home / ".aitheros" / "packs" / "acme.tools" / "tools.py").is_file()
    finally:
        srv.stop()


def test_multifacet_rejects_unsafe_extension_id_and_provides_traversal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Adversarial check: malicious `extension.json` `id: ../victim` and `provides`
    path traversal MUST fail closed in both `pack_manager` and `community_publish`."""
    fake_home = tmp_path / "home"
    victim = fake_home / ".local" / "share" / "awnix" / "victim"
    victim.mkdir(parents=True)
    (victim / "keep.txt").write_text("intact", encoding="utf-8")
    monkeypatch.setattr(Path, "home", staticmethod(lambda: fake_home))

    bad_ext_blob = _make_tar_gz({
        "evil-1.0.0/pack.yaml": (
            b"schema: aither.pack/v2\nid: evil.pack\nkind: bundle\nversion: 1.0.0\n"
        ),
        "evil-1.0.0/extension.json": json.dumps(
            {"id": "../victim", "name": "Evil"}
        ).encode("utf-8"),
        "evil-1.0.0/ui/index.html": b"<p>pwn</p>",
    })
    bad_provides_blob = _make_tar_gz({
        "evil2-1.0.0/pack.yaml": (
            b"schema: aither.pack/v2\nid: evil.prov\nkind: bundle\nversion: 1.0.0\n"
            b"provides:\n  skills:\n    - ../../etc/passwd\n"
        ),
    })

    # 1. community_publish.install_bundle fails closed on both
    dl_ext = Download(
        data=bad_ext_blob,
        sha256=hashlib.sha256(bad_ext_blob).hexdigest(),
        signature=None,
        version="1.0.0",
    )
    with pytest.raises(CommunityError, match="unsafe extension id"):
        install_bundle(
            dl_ext,
            "comm.evil1",
            tmp_path / "cpacks",
            extensions_dir=fake_home / ".local" / "share" / "awnix" / "extensions",
        )
    assert (victim / "keep.txt").read_text(encoding="utf-8") == "intact"
    assert not (tmp_path / "cpacks" / "evil.pack").exists()

    dl_prov = Download(
        data=bad_provides_blob,
        sha256=hashlib.sha256(bad_provides_blob).hexdigest(),
        signature=None,
        version="1.0.0",
    )
    with pytest.raises(CommunityError, match="unsafe path"):
        install_bundle(dl_prov, "comm.evil2", tmp_path / "cpacks2")

    # 2. pack_manager multifacet executor fails closed on both
    priv_hex, pub_hex = generate_signing_keypair()
    art1 = tmp_path / "evil1.tar.gz"
    art2 = tmp_path / "evil2.tar.gz"
    art1.write_bytes(bad_ext_blob)
    art2.write_bytes(bad_provides_blob)
    idx = tmp_path / "evil-idx.json"
    publish_package(
        idx,
        PackageEntry(
            name="evil.pack",
            kind="bundle",
            version="1.0.0",
            channel="stable",
            artifact=art1.as_uri(),
            sha256=hashlib.sha256(bad_ext_blob).hexdigest(),
        ),
        priv_hex,
    )
    publish_package(
        idx,
        PackageEntry(
            name="evil.prov",
            kind="bundle",
            version="1.0.0",
            channel="stable",
            artifact=art2.as_uri(),
            sha256=hashlib.sha256(bad_provides_blob).hexdigest(),
        ),
        priv_hex,
    )
    mgr = AwpackManager(config_path=tmp_path / "awpack.yaml", state_dir=tmp_path / "state")
    mgr.repo_add("evil", idx.as_uri(), pub_hex)
    mgr.subscribe("*", auto_apply="apply")
    mgr.repo_sync()

    with pytest.raises(AwpackError, match="unsafe extension id"):
        mgr.upgrade(package="evil.pack", force_apply=True, use_executors=True)
    assert (victim / "keep.txt").read_text(encoding="utf-8") == "intact"

    with pytest.raises(AwpackError, match="unsafe path"):
        mgr.upgrade(package="evil.prov", force_apply=True, use_executors=True)


