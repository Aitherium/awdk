"""Tests for `_persist_workspace_endpoints` dynamic daemon port discovery (F9/F10)."""

from __future__ import annotations

import json
import socket

from adk import cli


def test_persist_workspace_endpoints_prefers_listening_awnix_agent_port(tmp_path, monkeypatch):
    from adk import daemon_endpoint

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("AITHER_HOME", str(home / ".aither"))
    monkeypatch.setattr(daemon_endpoint, "ENDPOINT_FILE", home / ".aither" / "daemon.json")
    monkeypatch.delenv("ADK_DAEMON_URL", raising=False)
    monkeypatch.delenv("AITHER_ADK_URL", raising=False)

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(1)
    port = sock.getsockname()[1]
    try:
        monkeypatch.setenv("AWNIX_AGENT_PORT", str(port))
        monkeypatch.setattr(cli, "_derive_cloud_endpoints", lambda _u: {
            "inference_url": "https://mcp.aitherium.com/v1",
            "api_url": "https://api.aitherium.com",
            "mcp_url": "https://mcp.aitherium.com",
            "identity_url": "https://idp.aitherium.com/identity",
        })
        saved_holder = {}
        monkeypatch.setattr(cli, "load_saved_config", lambda: {})
        monkeypatch.setattr(cli, "save_saved_config", lambda d: saved_holder.update(d))

        res = cli._persist_workspace_endpoints("https://idp.aitherium.com/identity")
        assert res is not None
        assert saved_holder["api_url"] == f"http://127.0.0.1:{port}"
        assert saved_holder["gateway_api_url"] == "https://api.aitherium.com"
    finally:
        sock.close()


def test_persist_workspace_endpoints_keeps_gateway_when_nothing_listening(tmp_path, monkeypatch):
    from adk import daemon_endpoint

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("AITHER_HOME", str(home / ".aither"))
    monkeypatch.setattr(daemon_endpoint, "ENDPOINT_FILE", home / ".aither" / "daemon.json")
    monkeypatch.delenv("ADK_DAEMON_URL", raising=False)
    monkeypatch.delenv("AITHER_ADK_URL", raising=False)
    monkeypatch.delenv("AWNIX_AGENT_PORT", raising=False)

    monkeypatch.setattr("adk.daemon_endpoint._is_listening", lambda _h, _p: False)
    monkeypatch.setattr(cli, "_derive_cloud_endpoints", lambda _u: {
        "inference_url": "https://mcp.aitherium.com/v1",
        "api_url": "https://api.aitherium.com",
        "mcp_url": "https://mcp.aitherium.com",
        "identity_url": "https://idp.aitherium.com/identity",
    })
    saved_holder = {}
    monkeypatch.setattr(cli, "load_saved_config", lambda: {})
    monkeypatch.setattr(cli, "save_saved_config", lambda d: saved_holder.update(d))

    cli._persist_workspace_endpoints("https://idp.aitherium.com/identity")
    assert saved_holder["api_url"] == "https://api.aitherium.com"
    assert "gateway_api_url" not in saved_holder
    shell_yaml = (home / ".aither" / "shell.yaml").read_text(encoding="utf-8")
    assert "api_url:" in shell_yaml


def test_resolve_daemon_url_uses_awnix_agent_port_without_daemon_json(tmp_path, monkeypatch):
    from adk import daemon_endpoint

    missing = tmp_path / "missing-daemon.json"
    monkeypatch.setattr(daemon_endpoint, "ENDPOINT_FILE", missing)
    monkeypatch.delenv("ADK_DAEMON_URL", raising=False)
    monkeypatch.setenv("AWNIX_AGENT_PORT", "10001")

    assert daemon_endpoint.resolve_daemon_url() == "http://127.0.0.1:10001"

    # Also when daemon.json exists without a valid "port"
    partial = tmp_path / "partial-daemon.json"
    partial.write_text(json.dumps({"url": "http://127.0.0.1:9999"}), encoding="utf-8")
    monkeypatch.setattr(daemon_endpoint, "ENDPOINT_FILE", partial)
    assert daemon_endpoint.resolve_daemon_url() == "http://127.0.0.1:10001"

    # Invalid port values fall back cleanly to :9001
    for bad in ("0", "70000", "not-a-port", ""):
        monkeypatch.setenv("AWNIX_AGENT_PORT", bad)
        assert daemon_endpoint.resolve_daemon_url() == "http://127.0.0.1:9001"


def test_persist_workspace_endpoints_offline_system_layer_keeps_shell_yaml_loopback(
    tmp_path, monkeypatch
):
    from adk import daemon_endpoint

    awsh_root = tmp_path / "awsh_root"
    vendor_yaml = awsh_root / "usr" / "lib" / "awsh" / "shell.yaml"
    vendor_yaml.parent.mkdir(parents=True)
    vendor_yaml.write_text(
        "offline: true\nllm_url: http://127.0.0.1:8199/v1\n",
        encoding="utf-8",
    )

    home = tmp_path / "home"
    aither_dir = home / ".aither"
    aither_dir.mkdir(parents=True)
    shell_path = aither_dir / "shell.yaml"
    shell_path.write_text(
        "default_agent: aither\n"
        "activeProject: garg-demo\n"
        "api_url: http://127.0.0.1:10001\n"
        "mcp_url: https://mcp.aitherium.com/mcp\n"
        "identity_url: https://idp.aitherium.com\n",
        encoding="utf-8",
    )

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("AITHER_HOME", str(aither_dir))
    monkeypatch.setenv("AWNIX_AWSH_ROOT", str(awsh_root))
    monkeypatch.setenv("AWNIX_AGENT_PORT", "10001")
    monkeypatch.setattr(daemon_endpoint, "ENDPOINT_FILE", aither_dir / "daemon.json")
    monkeypatch.delenv("ADK_DAEMON_URL", raising=False)
    monkeypatch.delenv("AITHER_ADK_URL", raising=False)
    monkeypatch.setattr("adk.daemon_endpoint._is_listening", lambda _h, _p: False)
    monkeypatch.setattr(
        cli,
        "_derive_cloud_endpoints",
        lambda _u: {
            "inference_url": "https://mcp.aitherium.com/v1",
            "api_url": "https://mcp.aitherium.com",
            "mcp_url": "https://mcp.aitherium.com/mcp",
            "identity_url": "https://idp.aitherium.com",
        },
    )
    saved_holder: dict = {}
    monkeypatch.setattr(cli, "load_saved_config", lambda: {})
    monkeypatch.setattr(cli, "save_saved_config", lambda d: saved_holder.update(d))

    res = cli._persist_workspace_endpoints("https://idp.aitherium.com")
    assert res is not None
    assert saved_holder["mcp_url"] == "https://mcp.aitherium.com/mcp"
    assert saved_holder["identity_url"] == "https://idp.aitherium.com"

    lines = shell_path.read_text(encoding="utf-8").splitlines()
    assert "api_url: http://127.0.0.1:10001" in lines
    assert "default_agent: aither" in lines
    assert "activeProject: garg-demo" in lines
    assert not any(line.startswith(("mcp_url:", "identity_url:")) for line in lines)
    assert "https://" not in shell_path.read_text(encoding="utf-8")

    # Fresh shell.yaml with offline: true also stays strictly loopback.
    shell_path.unlink()
    cli._persist_workspace_endpoints("https://idp.aitherium.com")
    fresh_text = shell_path.read_text(encoding="utf-8")
    assert "api_url: http://127.0.0.1:10001" in fresh_text.splitlines()
    assert "mcp_url" not in fresh_text
    assert "identity_url" not in fresh_text
