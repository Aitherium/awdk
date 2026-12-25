"""Regression tests for cross-repo copilot alignment (XREPO-COP-01, XREPO-COP-05, XREPO-COP-06)."""

from __future__ import annotations

import http.server
import json
import os
import stat
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from adk import awconnect_setup as aw
from adk import cli as adk_cli
from adk import pack_author
from adk.fusion import FusionTeamConfig
from adk.toolpacks.opencopilot_dev import tools as ocp_tools


# ---------------------------------------------------------------------------
# XREPO-COP-01: awconnect_setup public releases, CWS URL, origins & cross-OS
# ---------------------------------------------------------------------------


def test_awconnect_public_releases_and_canonical_urls() -> None:
    assert "Aitherium/awcopilot" in aw.DEFAULT_RELEASES_API
    assert "Aitherium/AitherOS" not in aw.DEFAULT_RELEASES_API
    assert "Aitherium/awcopilot" in aw.RELEASES_PAGE
    assert "Aitherium/AitherOS" not in aw.RELEASES_PAGE
    assert aw.WEBSTORE_URL == (
        "https://chromewebstore.google.com/detail/awcopilot/peeojgjhjficedkncdejbfnacooodbak"
    )
    assert "/detail/awconnect/" not in aw.WEBSTORE_URL
    hint = aw.no_source_hint()
    assert aw.WEBSTORE_URL in hint
    assert aw.RELEASES_PAGE in hint
    assert "/detail/awconnect/" not in hint


def test_awconnect_latest_release_supports_v_and_legacy_connect_v_tags() -> None:
    requested_urls: list[str] = []

    def _fake_fetch(url: str) -> bytes:
        requested_urls.append(url)
        payload = [
            {
                "tag_name": "shell-v9.9.9",
                "draft": False,
                "prerelease": False,
                "assets": [
                    {
                        "name": "awcopilot-unpacked-v9.9.9.zip",
                        "browser_download_url": "https://example.test/999.zip",
                    },
                    {
                        "name": "awcopilot-unpacked-v9.9.9.zip.sha256",
                        "browser_download_url": "https://example.test/999.zip.sha256",
                    },
                ],
            },
            {
                "tag_name": "v-beta",
                "draft": False,
                "prerelease": False,
                "assets": [],
            },
            {
                "tag_name": "connect-v4.1.5",
                "draft": False,
                "prerelease": False,
                "assets": [
                    {
                        "name": "aither-connect-unpacked-v4.1.5.zip",
                        "browser_download_url": "https://example.test/415.zip",
                    },
                    {
                        "name": "aither-connect-unpacked-v4.1.5.zip.sha256",
                        "browser_download_url": "https://example.test/415.zip.sha256",
                    },
                ],
            },
            {
                "tag_name": "v5.2.2",
                "draft": False,
                "prerelease": False,
                "assets": [
                    {
                        "name": "awcopilot-unpacked-v5.2.2.zip",
                        "browser_download_url": "https://example.test/522.zip",
                    },
                    {
                        "name": "awcopilot-unpacked-v5.2.2.zip.sha256",
                        "browser_download_url": "https://example.test/522.zip.sha256",
                    },
                ],
            },
        ]
        return json.dumps(payload).encode("utf-8")

    cand = aw.latest_release(_fake_fetch)
    assert requested_urls == [aw.DEFAULT_RELEASES_API]
    assert cand is not None
    assert cand.version == "5.2.2"
    assert cand.meta["tag"] == "v5.2.2"

    # Legacy connect-v* tags remain supported when no newer v* release is present
    def _legacy_fetch(_url: str) -> bytes:
        return json.dumps(
            [
                {
                    "tag_name": "connect-v4.1.5",
                    "draft": False,
                    "prerelease": False,
                    "assets": [
                        {
                            "name": "aither-connect-unpacked-v4.1.5.zip",
                            "browser_download_url": "https://example.test/415.zip",
                        },
                        {
                            "name": "aither-connect-unpacked-v4.1.5.zip.sha256",
                            "browser_download_url": "https://example.test/415.zip.sha256",
                        },
                    ],
                }
            ]
        ).encode("utf-8")

    legacy = aw.latest_release(_legacy_fetch)
    assert legacy is not None
    assert legacy.version == "4.1.5"


def test_awconnect_name_markers_and_native_origins() -> None:
    assert "awcopilot" in aw.NAME_MARKERS
    matched, _reason = aw._entry_matches(
        {"manifest": {"name": "awcopilot — AI Sidepanel"}}, []
    )
    assert matched is True

    assert aw._valid_native_target_origin("https://opencopilot.dev") is True
    assert aw._valid_native_target_origin("https://www.opencopilot.dev") is True
    assert aw._valid_native_target_origin("https://evil.example") is False
    assert aw._valid_native_target_origin("https://opencopilot.dev.evil.example") is False


def test_awconnect_default_native_host_dirs_cross_os(monkeypatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    linux_dirs = aw._default_native_host_dirs()
    assert linux_dirs
    assert all(".config" in str(d) and d.name == "NativeMessagingHosts" for d in linux_dirs)

    monkeypatch.setattr(sys, "platform", "darwin")
    mac_dirs = aw._default_native_host_dirs()
    assert mac_dirs
    assert all("Library/Application Support" in d.as_posix() for d in mac_dirs)
    assert all("/.config/" not in d.as_posix() for d in mac_dirs)

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("LOCALAPPDATA", r"C:\Users\Tester\AppData\Local")
    win_dirs = aw._default_native_host_dirs()
    assert len(win_dirs) >= 1
    assert all("NativeMessagingHosts" in d.as_posix() for d in win_dirs)
    assert all("/.config/" not in d.as_posix() for d in win_dirs)


# ---------------------------------------------------------------------------
# XREPO-COP-05: Local pack directory install & opencopilot_dev bootstrap
# ---------------------------------------------------------------------------


def _make_demo_pack_dir(parent: Path, pack_id: str = "xrepo-demo-pack") -> Path:
    d = parent / pack_id
    d.mkdir(parents=True, exist_ok=True)
    (d / "pack.yaml").write_text(
        "schema: aither.pack/v2\n"
        f"id: {pack_id}\n"
        "version: 0.1.0\n"
        "kind: toolpack\n"
        "name: XRepo Demo Pack\n"
        "summary: Demo pack for local directory install verification.\n"
        "description: Demo pack for local directory install verification.\n"
        "author: tester\n"
        "license: MIT\n"
        "tools:\n"
        "  - name: demo_ping\n"
        "    description: Return ok\n",
        encoding="utf-8",
    )
    (d / "__init__.py").write_text(
        "def demo_ping():\n"
        "    return {'ok': True}\n\n"
        "def register(registry):\n"
        "    return 1\n",
        encoding="utf-8",
    )
    return d


def test_pack_author_local_directory_install_and_validation(tmp_path: Path) -> None:
    demo = _make_demo_pack_dir(tmp_path / "src")
    empty = tmp_path / "empty-dir"
    empty.mkdir()
    packs_dir = tmp_path / "installed-packs"

    assert pack_author.is_local_bundle(str(demo)) is True
    assert pack_author.is_local_bundle(str(empty)) is False

    manifest, err = adk_cli._read_manifest_from_local_ref(str(demo))
    assert err is None
    assert isinstance(manifest, dict) and manifest.get("id") == "xrepo-demo-pack"

    # Source directory must never be mutated (test with read-only permissions)
    demo.chmod(stat.S_IRUSR | stat.S_IXUSR)
    try:
        installed = pack_author.install_local(demo, packs_dir=packs_dir)
    finally:
        demo.chmod(stat.S_IRWXU)

    assert installed == packs_dir / "xrepo-demo-pack"
    assert (installed / "pack.yaml").is_file()
    assert (installed / pack_author.LOCAL_MARKER).is_file()
    assert not (demo / "dist").exists()

    with pytest.raises(ValueError):
        pack_author.install_local(empty, packs_dir=packs_dir)


def test_cli_pack_install_local_dir_and_reject_empty_dir(tmp_path: Path) -> None:
    demo = _make_demo_pack_dir(tmp_path / "src")
    empty = tmp_path / "empty-pack-dir"
    empty.mkdir()
    fake_home = tmp_path / "home"
    fake_home.mkdir()

    env = dict(os.environ)
    env["HOME"] = str(fake_home)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    awdk_root = str(Path(__file__).resolve().parents[1])
    env["PYTHONPATH"] = awdk_root

    ok_proc = subprocess.run(
        [sys.executable, "-m", "adk.cli", "pack", "install", str(demo)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert ok_proc.returncode == 0, ok_proc.stdout + ok_proc.stderr
    assert (fake_home / ".aitheros" / "packs" / "xrepo-demo-pack" / "pack.yaml").is_file()

    bad_proc = subprocess.run(
        [sys.executable, "-m", "adk.cli", "pack", "install", str(empty)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad_proc.returncode != 0


def test_opencopilot_dev_bootstrap_and_configure_commands() -> None:
    for preset in ("balanced", "byok-starter"):
        plan = json.loads(ocp_tools.opencopilot_dev_bootstrap_plan("linux", preset))
        joined = "\n".join(plan["steps"])
        assert "adk harness up" not in joined
        assert "opencopilot.dev" not in joined
        idx_install = joined.find("adk pack install opencopilot-dev")
        idx_enable = joined.find("adk pack enable opencopilot-dev")
        assert idx_install != -1 and idx_enable != -1 and idx_install < idx_enable
        if preset == "balanced":
            assert "adk harness ensure" in joined

    cfg_out = ocp_tools.opencopilot_dev_configure(client="awsh", preset="balanced")
    assert "adk harness up" not in cfg_out
    assert "adk harness ensure" in cfg_out

    awdk_cfg_out = ocp_tools.opencopilot_dev_configure(client="awdk", preset="byok-starter")
    assert "adk solve --fusion" not in awdk_cfg_out
    assert "adk fusion run --preset byok-starter" in awdk_cfg_out


# ---------------------------------------------------------------------------
# XREPO-COP-06: adk fusion byok-starter preset end-to-end
# ---------------------------------------------------------------------------


def test_fusion_byok_starter_config_and_cli_run(tmp_path: Path) -> None:
    cfg = FusionTeamConfig.from_preset("byok-starter")
    assert cfg.preset == "byok-starter"
    assert cfg.allow_cloud_egress is True

    awdk_root = str(Path(__file__).resolve().parents[1])
    env = dict(os.environ)
    env["HOME"] = str(tmp_path)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONPATH"] = awdk_root

    help_proc = subprocess.run(
        [sys.executable, "-m", "adk.cli", "fusion", "run", "--help"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert help_proc.returncode == 0
    assert "byok-starter" in help_proc.stdout

    received: list[dict] = []

    class _StubHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8") if length else "{}"
            received.append(json.loads(raw))
            body = json.dumps({"ok": True, "preset": "byok-starter", "status": "completed"}).encode(
                "utf-8"
            )
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args) -> None:  # noqa: A002
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _StubHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        stub_url = f"http://127.0.0.1:{port}"
        run_proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "adk.cli",
                "fusion",
                "--router-url",
                stub_url,
                "--harness-url",
                stub_url,
                "run",
                "--preset",
                "byok-starter",
                "Fix smoke test",
                "--json",
            ],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
    finally:
        server.shutdown()
        server.server_close()

    assert run_proc.returncode == 0, run_proc.stdout + run_proc.stderr
    assert received and received[0].get("preset") == "byok-starter"
