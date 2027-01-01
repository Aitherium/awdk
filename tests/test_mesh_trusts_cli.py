"""Comprehensive unit tests for ``adk mesh init``, ``adk mesh planes``, and ``adk mesh trusts``."""

from __future__ import annotations

import argparse
import io
import json
import socket
import sys
import types
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

import pytest

from adk import mesh_trusts
from adk.mesh_trusts import (
    AWTUNNEL_INSTALL_CMD,
    DEFAULT_OPENAW_BASE_URL,
    USER_AGENT,
    MeshAuthError,
    MeshValidationError,
    OpenAWMeshClient,
    RedirectBlockedError,
    _default_http_transport,
    add_mesh_init_arguments,
    add_mesh_planes_arguments,
    add_mesh_trusts_arguments,
    parse_allowed_ports,
    resolve_auth_token,
    run_mesh_init_cli,
    run_mesh_planes_cli,
    run_mesh_trusts_cli,
    validate_https_url,
    validate_init_server_url,
)

TEST_TOKEN = "opaque-test-bearer-token-example"


def _make_auth_file(
    tmp_path: Path,
    token: str = TEST_TOKEN,
    *,
    active: str = "idp.example.com",
) -> Path:
    auth_file = tmp_path / ".aither" / "auth.json"
    auth_file.parent.mkdir(parents=True, exist_ok=True)
    auth_file.write_text(
        json.dumps(
            {
                "version": 1,
                "active_profile": active,
                "profiles": {
                    active: {
                        "issuer": "https://idp.example.com",
                        "access_token": token,
                        "kind": "session",
                    },
                    "local": {
                        "access_token": "aither_root_local",
                        "kind": "local",
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    return auth_file


def _build_mesh_parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="adk")
    sub = root.add_subparsers(dest="command")
    mesh_p = sub.add_parser("mesh")
    mesh_sub = mesh_p.add_subparsers(dest="mesh_command")
    add_mesh_init_arguments(mesh_sub.add_parser("init"))
    add_mesh_planes_arguments(mesh_sub.add_parser("planes"))
    add_mesh_trusts_arguments(mesh_sub.add_parser("trusts"))
    return root


class _RecordingTransport:
    """In-memory deterministic transport recording every HTTP request."""

    def __init__(self, responses: Optional[List[Tuple[int, Any]]] = None) -> None:
        self.calls: List[Dict[str, Any]] = []
        self._responses = list(responses or [(200, {"ok": True})])

    def __call__(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: Optional[bytes],
        timeout: float,
    ) -> Tuple[int, bytes]:
        self.calls.append(
            {
                "method": method,
                "url": url,
                "headers": dict(headers),
                "body": json.loads(body.decode("utf-8")) if body else None,
                "raw_body": body,
                "timeout": timeout,
            }
        )
        status, payload = self._responses.pop(0) if self._responses else (200, {"ok": True})
        raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
        return status, raw


# ---------------------------------------------------------------------------
# 1. `adk mesh init` (awtunnel present & missing)
# ---------------------------------------------------------------------------


def test_mesh_init_delegates_all_flags_when_awtunnel_on_path():
    parser = _build_mesh_parser()
    args = parser.parse_args(
        [
            "mesh",
            "init",
            "--server-url",
            "https://mesh.example.com",
            "--listen",
            "0.0.0.0:8443",
            "--user",
            "ops",
            "--base-domain",
            "ops.mesh",
            "--no-derp",
            "--dry-run",
            "--json",
        ]
    )
    recorded: List[List[str]] = []

    def fake_runner(cmd):
        recorded.append(list(cmd))
        return types.SimpleNamespace(returncode=0)

    rc = run_mesh_init_cli(
        args,
        runner=fake_runner,
        which=lambda name: "/usr/local/bin/awtunnel" if name == "awtunnel" else None,
        find_spec=lambda name: None,
    )
    assert rc == 0
    assert recorded == [
        [
            "/usr/local/bin/awtunnel",
            "mesh",
            "init",
            "--server-url",
            "https://mesh.example.com",
            "--listen",
            "0.0.0.0:8443",
            "--user",
            "ops",
            "--base-domain",
            "ops.mesh",
            "--no-derp",
            "--dry-run",
            "--json",
        ]
    ]


def test_mesh_init_falls_back_to_python_m_awtunnel():
    parser = _build_mesh_parser()
    args = parser.parse_args(["mesh", "init", "--dry-run", "--json"])
    recorded: List[List[str]] = []

    def fake_runner(cmd):
        recorded.append(list(cmd))
        return types.SimpleNamespace(returncode=0)

    rc = run_mesh_init_cli(
        args,
        runner=fake_runner,
        which=lambda _name: None,
        find_spec=lambda name: object() if name == "awtunnel" else None,
    )
    assert rc == 0
    assert recorded == [[sys.executable, "-m", "awtunnel", "mesh", "init", "--dry-run", "--json"]]


def test_mesh_init_missing_awtunnel_prints_exact_guidance_and_exits_2(capsys):
    parser = _build_mesh_parser()
    args = parser.parse_args(["mesh", "init", "--dry-run"])

    rc = run_mesh_init_cli(
        args,
        which=lambda _name: None,
        find_spec=lambda _name: None,
    )
    captured = capsys.readouterr()
    assert rc == 2
    assert AWTUNNEL_INSTALL_CMD in captured.err
    assert "Traceback" not in captured.err


def test_mesh_init_missing_awtunnel_json_output(capsys):
    parser = _build_mesh_parser()
    args = parser.parse_args(["mesh", "init", "--json"])

    rc = run_mesh_init_cli(
        args,
        which=lambda _name: None,
        find_spec=lambda _name: None,
    )
    captured = capsys.readouterr()
    assert rc == 2
    payload = json.loads(captured.out)
    assert payload["ok"] is False
    assert payload["error"] == "awtunnel_not_installed"
    assert payload["install_command"] == AWTUNNEL_INSTALL_CMD


def test_mesh_init_file_not_found_exits_2_cleanly(capsys):
    parser = _build_mesh_parser()
    args = parser.parse_args(["mesh", "init"])

    def missing_runner(_cmd):
        raise FileNotFoundError("awtunnel")

    rc = run_mesh_init_cli(
        args,
        runner=missing_runner,
        which=lambda _name: "/nonexistent/awtunnel",
        find_spec=lambda _name: None,
    )
    captured = capsys.readouterr()
    assert rc == 2
    assert AWTUNNEL_INSTALL_CMD in captured.err


def test_mesh_init_allows_lan_http_and_blocks_metadata_urls(capsys):
    assert validate_init_server_url("https://mesh.example.com") == "https://mesh.example.com"
    assert validate_init_server_url("http://192.168.1.50:8080") == "http://192.168.1.50:8080"

    for bad in (
        "file:///etc/passwd",
        "javascript:alert(1)",
        "http://169.254.169.254/latest/meta-data",
        "http://metadata.google.internal",
        "http://mesh.example.com",
        "https://user:pass@mesh.example.com",
    ):
        with pytest.raises(MeshValidationError):
            validate_init_server_url(bad)

    parser = _build_mesh_parser()
    args = parser.parse_args(["mesh", "init", "--server-url", "http://169.254.169.254"])
    rc = run_mesh_init_cli(
        args,
        which=lambda _name: "/usr/local/bin/awtunnel",
        runner=lambda _cmd: pytest.fail("runner must not execute on invalid server URL"),
    )
    assert rc == 2
    assert "ERROR" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# 2. Auth token resolution (~/.aither/auth.json + precedence + fail-closed)
# ---------------------------------------------------------------------------


def test_resolve_auth_token_reads_active_profile_from_auth_json(tmp_path):
    auth_file = _make_auth_file(tmp_path, token="tok-from-auth-json")
    tok = resolve_auth_token("", auth_path=auth_file, env={})
    assert tok == "tok-from-auth-json"


def test_resolve_auth_token_precedence_flag_over_env_over_file(tmp_path):
    auth_file = _make_auth_file(tmp_path, token="tok-from-file")
    env = {"OPENAW_TOKEN": "tok-from-env", "AITHER_AUTH_TOKEN": "tok-from-aither-env"}

    assert resolve_auth_token("tok-from-flag", auth_path=auth_file, env=env) == "tok-from-flag"
    assert resolve_auth_token("", auth_path=auth_file, env=env) == "tok-from-env"
    assert (
        resolve_auth_token("", auth_path=auth_file, env={"AITHER_AUTH_TOKEN": "tok-aither"})
        == "tok-aither"
    )
    assert resolve_auth_token("", auth_path=auth_file, env={}) == "tok-from-file"


def test_resolve_auth_token_ignores_local_profile_and_placeholder(tmp_path):
    auth_file = _make_auth_file(tmp_path, token="aither_root_local", active="local")
    assert resolve_auth_token("", auth_path=auth_file, env={}) == ""
    assert resolve_auth_token("aither_root_local", auth_path=auth_file, env={}) == ""


def test_resolve_auth_token_session_bearer_fallback_and_aither_home(tmp_path):
    aither_home = tmp_path / "custom-aither"
    aither_home.mkdir()
    (aither_home / "session-bearer").write_text("tok-from-session-bearer\n", encoding="utf-8")
    tok = resolve_auth_token("", env={"AITHER_HOME": str(aither_home)})
    assert tok == "tok-from-session-bearer"


def test_unauthenticated_client_fails_closed_without_calling_transport(tmp_path):
    transport = _RecordingTransport()
    client = OpenAWMeshClient(
        base_url=DEFAULT_OPENAW_BASE_URL,
        auth_path=tmp_path / "missing-auth.json",
        transport=transport,
        env={},
    )
    with pytest.raises(MeshAuthError):
        client.list_planes()
    assert transport.calls == []
    assert TEST_TOKEN not in repr(client)


# ---------------------------------------------------------------------------
# 3. Fail-closed SSRF / HTTPS validation + no-redirect + headers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "http://www.openaw.org",
        "http://mesh.example.com",
        "file:///etc/passwd",
        "ftp://mesh.example.com",
        "javascript:alert(1)",
        "https://localhost",
        "https://localhost:8443",
        "https://sub.localhost",
        "https://127.0.0.1",
        "https://127.0.0.1:443",
        "https://[::1]",
        "https://[::ffff:127.0.0.1]",
        "https://169.254.169.254",
        "https://[::ffff:169.254.169.254]",
        "https://metadata.google.internal",
        "https://10.0.0.1",
        "https://172.16.0.5",
        "https://192.168.1.10",
        "https://100.64.0.1",
        "https://[fe80::1]",
        "https://[fc00::1]",
        "https://0.0.0.0",
        "https://2130706433",
        "https://0x7f000001",
        "https://user:secret@www.openaw.org",
        "https://www.openaw.org?foo=bar",
        "https://www.openaw.org#frag",
        "https://www.openaw.org/api/extra",
        "https://www.openaw.org\r\nX-Injected: 1",
    ],
)
def test_validate_https_url_blocks_ssrf_and_insecure_inputs(bad_url):
    with pytest.raises(MeshValidationError):
        validate_https_url(bad_url, field_name="--base-url", allow_path=False)


def test_validate_https_url_accepts_clean_public_https():
    assert validate_https_url("https://www.openaw.org/") == "https://www.openaw.org"
    assert validate_https_url("https://MESH.EXAMPLE.COM:8443/") == "https://mesh.example.com:8443"
    assert (
        validate_https_url("https://mesh.example.com/headscale/", allow_path=True)
        == "https://mesh.example.com/headscale"
    )


def test_default_http_transport_blocks_dns_rebinding_to_private_ip(monkeypatch):
    def fake_getaddrinfo(host, port, type=0):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", port))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    with pytest.raises(MeshValidationError, match="non-public IP"):
        _default_http_transport(
            "GET",
            "https://rebind.example.com/api/mesh/planes",
            {"User-Agent": USER_AGENT},
            None,
            5.0,
        )


def test_default_http_transport_refuses_http_redirects(monkeypatch):
    def fake_getaddrinfo(host, port, type=0):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

    class _FakeRedirectOpener:
        def open(self, req, timeout=None):
            raise urllib.error.HTTPError(
                req.full_url,
                302,
                "Found",
                {"Location": "https://attacker.example.com/steal"},
                io.BytesIO(b""),
            )

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    monkeypatch.setattr(urllib.request, "build_opener", lambda *handlers: _FakeRedirectOpener())

    with pytest.raises(RedirectBlockedError, match="302"):
        _default_http_transport(
            "GET",
            "https://www.openaw.org/api/mesh/planes",
            {"User-Agent": USER_AGENT, "Authorization": f"Bearer {TEST_TOKEN}"},
            None,
            5.0,
        )


def test_client_blocks_3xx_from_transport_and_sets_user_agent_and_origin(tmp_path):
    auth_file = _make_auth_file(tmp_path)
    transport = _RecordingTransport([(302, {})])
    client = OpenAWMeshClient(auth_path=auth_file, transport=transport, env={})

    with pytest.raises(RedirectBlockedError):
        client.list_planes()

    assert len(transport.calls) == 1
    hdrs = transport.calls[0]["headers"]
    assert hdrs["User-Agent"] == "awdk-cli/1.0"
    assert "Python-urllib" not in hdrs["User-Agent"]
    assert hdrs["Authorization"] == f"Bearer {TEST_TOKEN}"
    assert "Origin" not in hdrs  # GET does not require Origin


# ---------------------------------------------------------------------------
# 4. `adk mesh planes {list,create,delete}` CRUD
# ---------------------------------------------------------------------------


def test_mesh_planes_list_create_delete_crud(tmp_path, capsys):
    auth_file = _make_auth_file(tmp_path)
    parser = _build_mesh_parser()
    transport = _RecordingTransport(
        [
            (
                200,
                {
                    "ok": True,
                    "planes": [
                        {
                            "id": "pln_op0001",
                            "name": "operator-plane",
                            "server_url": "https://hs.example.com",
                            "cidr": "100.64.0.0/16",
                            "dns_domain": "ops.mesh",
                            "role": "operator",
                            "status": "active",
                        }
                    ],
                    "count": 1,
                    "next_suggested_cidr": "100.65.0.0/16",
                },
            ),
            (
                201,
                {
                    "ok": True,
                    "created": True,
                    "plane": {
                        "id": "pln_home02",
                        "name": "home-mesh",
                        "server_url": "https://home-hs.example.com",
                        "cidr": "100.65.0.0/16",
                        "dns_domain": "home.mesh",
                        "role": "sovereign",
                        "status": "active",
                    },
                },
            ),
            (200, {"ok": True, "archived": True, "id": "pln_home02"}),
        ]
    )

    # list (human output)
    args_list = parser.parse_args(["mesh", "planes", "list"])
    assert run_mesh_planes_cli(args_list, transport=transport, auth_path=auth_file) == 0
    out_list = capsys.readouterr().out
    assert "pln_op0001" in out_list
    assert "100.65.0.0/16" in out_list
    assert transport.calls[0]["method"] == "GET"
    assert transport.calls[0]["url"] == "https://www.openaw.org/api/mesh/planes"
    assert transport.calls[0]["headers"]["User-Agent"] == USER_AGENT

    # create (JSON output)
    args_create = parser.parse_args(
        [
            "mesh",
            "planes",
            "create",
            "--name",
            "home-mesh",
            "--server-url",
            "https://home-hs.example.com",
            "--dns-domain",
            "home.mesh",
            "--role",
            "sovereign",
            "--cidr",
            "auto",
            "--json",
        ]
    )
    assert run_mesh_planes_cli(args_create, transport=transport, auth_path=auth_file) == 0
    created_out = json.loads(capsys.readouterr().out)
    assert created_out["plane"]["id"] == "pln_home02"
    call_create = transport.calls[1]
    assert call_create["method"] == "POST"
    assert call_create["url"] == "https://www.openaw.org/api/mesh/planes"
    assert call_create["headers"]["Origin"] == "https://www.openaw.org"
    assert call_create["headers"]["User-Agent"] == USER_AGENT
    assert call_create["headers"]["Content-Type"] == "application/json"
    assert call_create["body"] == {
        "name": "home-mesh",
        "server_url": "https://home-hs.example.com",
        "dns_domain": "home.mesh",
        "role": "sovereign",
        "cidr": "auto",
        "status": "active",
    }

    # delete
    args_delete = parser.parse_args(["mesh", "planes", "delete", "pln_home02"])
    assert run_mesh_planes_cli(args_delete, transport=transport, auth_path=auth_file) == 0
    assert "pln_home02" in capsys.readouterr().out
    call_del = transport.calls[2]
    assert call_del["method"] == "DELETE"
    assert call_del["url"] == "https://www.openaw.org/api/mesh/planes/pln_home02"
    assert call_del["headers"]["Origin"] == "https://www.openaw.org"
    assert call_del["headers"]["User-Agent"] == USER_AGENT


def test_mesh_planes_fail_closed_validation(tmp_path, capsys):
    auth_file = _make_auth_file(tmp_path)
    parser = _build_mesh_parser()
    transport = _RecordingTransport()

    # Non-HTTPS server-url rejected before network call
    args_http = parser.parse_args(
        [
            "mesh",
            "planes",
            "create",
            "--name",
            "home-mesh",
            "--server-url",
            "http://home-hs.example.com",
            "--dns-domain",
            "home.mesh",
        ]
    )
    assert run_mesh_planes_cli(args_http, transport=transport, auth_path=auth_file) == 2
    assert "non-HTTPS" in capsys.readouterr().err

    # SSRF loopback server-url rejected
    args_ssrf = parser.parse_args(
        [
            "mesh",
            "planes",
            "create",
            "--name",
            "home-mesh",
            "--server-url",
            "https://127.0.0.1:8443",
            "--dns-domain",
            "home.mesh",
        ]
    )
    assert run_mesh_planes_cli(args_ssrf, transport=transport, auth_path=auth_file) == 2
    assert "SSRF" in capsys.readouterr().err

    # Path traversal in plane_id rejected
    args_bad_id = parser.parse_args(["mesh", "planes", "delete", "../trusts/trs_123"])
    assert run_mesh_planes_cli(args_bad_id, transport=transport, auth_path=auth_file) == 2
    assert "Invalid plane ID" in capsys.readouterr().err

    assert transport.calls == []


# ---------------------------------------------------------------------------
# 5. `adk mesh trusts {list,create,bundle,killswitch,delete}`
# ---------------------------------------------------------------------------


def test_mesh_trusts_full_lifecycle_crud_bundle_and_killswitch(tmp_path, capsys):
    auth_file = _make_auth_file(tmp_path)
    parser = _build_mesh_parser()
    transport = _RecordingTransport(
        [
            # list
            (
                200,
                {
                    "ok": True,
                    "trusts": [
                        {
                            "id": "trs_aa1122",
                            "label": "ops -> home",
                            "source_plane_id": "pln_op0001",
                            "target_plane_id": "pln_home02",
                            "source_plane": {"id": "pln_op0001", "name": "operator-plane"},
                            "target_plane": {"id": "pln_home02", "name": "home-mesh"},
                            "direction": "one_way",
                            "allowed_ports": ["22", "8199"],
                            "killswitch_active": False,
                            "status": "active",
                        }
                    ],
                    "count": 1,
                },
            ),
            # create
            (
                201,
                {
                    "ok": True,
                    "trust": {
                        "id": "trs_bb3344",
                        "label": "ops -> acme",
                        "source_plane_id": "pln_op0001",
                        "target_plane_id": "pln_acme03",
                        "direction": "one_way",
                        "allowed_ports": ["22", "8199", "47984-48010"],
                        "killswitch_active": False,
                        "status": "active",
                    },
                    "bundle": {"schema": "aither.mesh.one_way_trust/v1"},
                },
            ),
            # bundle
            (
                200,
                {
                    "ok": True,
                    "trust": {"id": "trs_bb3344", "killswitch_active": False},
                    "bundle": {
                        "schema": "aither.mesh.one_way_trust/v1",
                        "trust_id": "trs_bb3344",
                        "killswitch_active": False,
                        "source_plane": {"name": "operator-plane", "cidr": "100.64.0.0/16"},
                        "target_plane": {"name": "acme-mesh", "cidr": "100.65.0.0/16"},
                        "nftables": "table inet aither_one_way_trust {}",
                        "split_dns": {"snippet": "dns:\n  nameservers:\n    split: {}"},
                        "killswitch": {
                            "scoped_command_off": "awnix-mesh-trust off --trust-id trs_bb3344"
                        },
                    },
                },
            ),
            # killswitch --on
            (
                200,
                {
                    "ok": True,
                    "killswitch_active": True,
                    "trust": {"id": "trs_bb3344", "status": "killswitch_engaged"},
                },
            ),
            # killswitch --off
            (
                200,
                {
                    "ok": True,
                    "killswitch_active": False,
                    "trust": {"id": "trs_bb3344", "status": "active"},
                },
            ),
            # killswitch toggle
            (
                200,
                {
                    "ok": True,
                    "killswitch_active": True,
                    "trust": {"id": "trs_bb3344", "status": "killswitch_engaged"},
                },
            ),
            # delete
            (200, {"ok": True, "deleted": True, "id": "trs_bb3344"}),
        ]
    )

    # list
    assert (
        run_mesh_trusts_cli(
            parser.parse_args(["mesh", "trusts", "list"]),
            transport=transport,
            auth_path=auth_file,
        )
        == 0
    )
    out_list = capsys.readouterr().out
    assert "trs_aa1122" in out_list
    assert "operator-plane -> home-mesh" in out_list

    # create (verifies 1:1 allowed_ports + expires_in_hours payload matching workspace-mesh.js)
    args_create = parser.parse_args(
        [
            "mesh",
            "trusts",
            "create",
            "--source-plane",
            "pln_op0001",
            "--target-plane",
            "pln_acme03",
            "--label",
            "ops -> acme",
            "--ports",
            "22,8199,47984-48010",
            "--expires-in-hours",
            "24",
            "--json",
        ]
    )
    assert run_mesh_trusts_cli(args_create, transport=transport, auth_path=auth_file) == 0
    assert json.loads(capsys.readouterr().out)["trust"]["id"] == "trs_bb3344"
    create_call = transport.calls[1]
    assert create_call["method"] == "POST"
    assert create_call["url"] == "https://www.openaw.org/api/mesh/trusts"
    assert create_call["headers"]["Origin"] == "https://www.openaw.org"
    assert create_call["headers"]["User-Agent"] == USER_AGENT
    assert create_call["body"] == {
        "source_plane_id": "pln_op0001",
        "target_plane_id": "pln_acme03",
        "direction": "one_way",
        "label": "ops -> acme",
        "allowed_ports": ["22", "8199", "47984-48010"],
        "expires_in_hours": 24,
    }
    assert "allowed_scopes" not in create_call["body"]

    # bundle
    assert (
        run_mesh_trusts_cli(
            parser.parse_args(["mesh", "trusts", "bundle", "trs_bb3344"]),
            transport=transport,
            auth_path=auth_file,
        )
        == 0
    )
    bundle_out = capsys.readouterr().out
    assert "aither_one_way_trust" in bundle_out
    assert "awnix-mesh-trust off --trust-id trs_bb3344" in bundle_out
    assert transport.calls[2]["method"] == "GET"
    assert transport.calls[2]["url"] == "https://www.openaw.org/api/mesh/trusts/trs_bb3344/bundle"

    # killswitch --on
    assert (
        run_mesh_trusts_cli(
            parser.parse_args(["mesh", "trusts", "killswitch", "trs_bb3344", "--on"]),
            transport=transport,
            auth_path=auth_file,
        )
        == 0
    )
    assert "KILLED" in capsys.readouterr().out
    assert transport.calls[3]["method"] == "POST"
    assert (
        transport.calls[3]["url"]
        == "https://www.openaw.org/api/mesh/trusts/trs_bb3344/killswitch"
    )
    assert transport.calls[3]["headers"]["Origin"] == "https://www.openaw.org"
    assert transport.calls[3]["body"] == {"active": True}

    # killswitch --off
    assert (
        run_mesh_trusts_cli(
            parser.parse_args(["mesh", "trusts", "killswitch", "trs_bb3344", "--off"]),
            transport=transport,
            auth_path=auth_file,
        )
        == 0
    )
    assert "ACTIVE" in capsys.readouterr().out
    assert transport.calls[4]["body"] == {"active": False}

    # killswitch toggle (no --on / --off)
    assert (
        run_mesh_trusts_cli(
            parser.parse_args(["mesh", "trusts", "killswitch", "trs_bb3344"]),
            transport=transport,
            auth_path=auth_file,
        )
        == 0
    )
    assert "KILLED" in capsys.readouterr().out
    assert transport.calls[5]["body"] == {}

    # delete
    assert (
        run_mesh_trusts_cli(
            parser.parse_args(["mesh", "trusts", "delete", "trs_bb3344"]),
            transport=transport,
            auth_path=auth_file,
        )
        == 0
    )
    assert "trs_bb3344" in capsys.readouterr().out
    del_call = transport.calls[6]
    assert del_call["method"] == "DELETE"
    assert del_call["url"] == "https://www.openaw.org/api/mesh/trusts/trs_bb3344"
    assert del_call["headers"]["Origin"] == "https://www.openaw.org"
    assert del_call["headers"]["User-Agent"] == USER_AGENT


def test_mesh_trusts_validation_and_api_errors(tmp_path, capsys):
    auth_file = _make_auth_file(tmp_path)
    parser = _build_mesh_parser()
    transport = _RecordingTransport(
        [(400, {"ok": False, "error": {"code": "cidr_overlap", "message": "CIDRs overlap"}})]
    )

    # Distinct planes enforced client-side
    args_same = parser.parse_args(
        [
            "mesh",
            "trusts",
            "create",
            "--source-plane",
            "pln_same1",
            "--target-plane",
            "pln_same1",
        ]
    )
    assert run_mesh_trusts_cli(args_same, transport=transport, auth_path=auth_file) == 2
    assert "distinct" in capsys.readouterr().err

    # Invalid ports fail closed
    for bad_ports in ("0", "70000", "500-100", "ssh", ",".join(str(p) for p in range(1, 15))):
        with pytest.raises(MeshValidationError):
            parse_allowed_ports(bad_ports)

    # Path traversal in trust_id fails closed
    args_bad_tid = parser.parse_args(["mesh", "trusts", "delete", "trs_ok/../../planes/pln_1"])
    assert run_mesh_trusts_cli(args_bad_tid, transport=transport, auth_path=auth_file) == 2
    assert "Invalid trust ID" in capsys.readouterr().err

    # API 400 surfaces code & message cleanly and exits 1
    args_api_err = parser.parse_args(
        [
            "mesh",
            "trusts",
            "create",
            "--source-plane",
            "pln_a1",
            "--target-plane",
            "pln_b2",
            "--json",
        ]
    )
    assert run_mesh_trusts_cli(args_api_err, transport=transport, auth_path=auth_file) == 1
    err_json = json.loads(capsys.readouterr().out)
    assert err_json["ok"] is False
    assert err_json["error"] == "cidr_overlap"
    assert err_json["status"] == 400


# ---------------------------------------------------------------------------
# 6. Wiring verification in `adk.cli.cmd_mesh`
# ---------------------------------------------------------------------------


def test_adk_cli_cmd_mesh_dispatches_init_planes_trusts(monkeypatch):
    from adk.cli import cmd_mesh

    dispatched: List[str] = []

    monkeypatch.setattr(
        mesh_trusts,
        "run_mesh_init_cli",
        lambda args: (dispatched.append("init"), 0)[1],
    )
    monkeypatch.setattr(
        mesh_trusts,
        "run_mesh_planes_cli",
        lambda args: (dispatched.append("planes"), 0)[1],
    )
    monkeypatch.setattr(
        mesh_trusts,
        "run_mesh_trusts_cli",
        lambda args: (dispatched.append("trusts"), 0)[1],
    )

    assert cmd_mesh(argparse.Namespace(mesh_command="init")) == 0
    assert cmd_mesh(argparse.Namespace(mesh_command="planes")) == 0
    assert cmd_mesh(argparse.Namespace(mesh_command="trusts")) == 0
    assert dispatched == ["init", "planes", "trusts"]


def test_no_redirect_handler_refuses_redirect_directly():
    handler = mesh_trusts._NoRedirectHandler()
    req = urllib.request.Request("https://www.openaw.org/api/mesh/planes")
    with pytest.raises(RedirectBlockedError, match="302"):
        handler.redirect_request(
            req,
            io.BytesIO(b""),
            302,
            "Found",
            {"Location": "https://attacker.example.com"},
            "https://attacker.example.com",
        )


def test_default_http_transport_installs_no_redirect_handler(monkeypatch):
    def fake_getaddrinfo(host, port, type=0):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

    installed_handlers: List[Any] = []

    class _FakeResp:
        status = 200

        def read(self, _limit: int = -1) -> bytes:
            return b'{"ok": true}'

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    class _FakeOpener:
        def open(self, req, timeout=None):
            assert req.get_header("User-agent") == USER_AGENT
            return _FakeResp()

    def fake_build_opener(*handlers):
        installed_handlers.extend(handlers)
        return _FakeOpener()

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    monkeypatch.setattr(urllib.request, "build_opener", fake_build_opener)

    status, body = _default_http_transport(
        "GET",
        "https://www.openaw.org/api/mesh/planes",
        {"User-Agent": USER_AGENT},
        None,
        5.0,
    )
    assert status == 200
    assert body == b'{"ok": true}'
    assert any(isinstance(h, mesh_trusts._NoRedirectHandler) for h in installed_handlers)


def test_custom_base_url_origin_and_cli_error_paths(tmp_path, capsys):
    auth_file = _make_auth_file(tmp_path)
    parser = _build_mesh_parser()
    transport = _RecordingTransport(
        [
            (200, {"ok": True, "archived": True, "id": "pln_custom1"}),
            (302, {}),
        ]
    )

    # Custom HTTPS base URL sets matching Origin header on write calls
    args_del = parser.parse_args(
        [
            "mesh",
            "planes",
            "delete",
            "pln_custom1",
            "--base-url",
            "https://staging.openaw.org",
        ]
    )
    assert run_mesh_planes_cli(args_del, transport=transport, auth_path=auth_file) == 0
    assert "pln_custom1" in capsys.readouterr().out
    assert transport.calls[0]["url"] == "https://staging.openaw.org/api/mesh/planes/pln_custom1"
    assert transport.calls[0]["headers"]["Origin"] == "https://staging.openaw.org"

    # Redirect blocked in CLI exits 1 with redirect_blocked code (never leaks token)
    args_redir = parser.parse_args(["mesh", "trusts", "list", "--json"])
    assert run_mesh_trusts_cli(args_redir, transport=transport, auth_path=auth_file) == 1
    redir_out = capsys.readouterr().out
    assert TEST_TOKEN not in redir_out
    assert json.loads(redir_out)["error"] == "redirect_blocked"

    # SSRF --base-url rejected in both planes and trusts CLI before any HTTP call
    calls_before = len(transport.calls)
    assert (
        run_mesh_planes_cli(
            parser.parse_args(["mesh", "planes", "list", "--base-url", "http://127.0.0.1"]),
            transport=transport,
            auth_path=auth_file,
        )
        == 2
    )
    assert (
        run_mesh_trusts_cli(
            parser.parse_args(
                ["mesh", "trusts", "list", "--base-url", "https://169.254.169.254"]
            ),
            transport=transport,
            auth_path=auth_file,
        )
        == 2
    )
    capsys.readouterr()
    assert len(transport.calls) == calls_before

    # Unauthenticated CLI exits 1 cleanly with auth_required
    assert (
        run_mesh_planes_cli(
            parser.parse_args(["mesh", "planes", "list", "--json"]),
            transport=transport,
            auth_path=tmp_path / "no-such-auth.json",
        )
        == 1
    )
    assert json.loads(capsys.readouterr().out)["error"] == "auth_required"

    # Missing subcommands return 1 cleanly
    assert run_mesh_planes_cli(argparse.Namespace(planes_action=None)) == 1
    assert run_mesh_trusts_cli(argparse.Namespace(trusts_action=None)) == 1


def test_mesh_trusts_expires_at_and_mutual_exclusivity(tmp_path):
    auth_file = _make_auth_file(tmp_path)
    parser = _build_mesh_parser()
    transport = _RecordingTransport([(201, {"ok": True, "trust": {"id": "trs_exp01"}})])

    args_ok = parser.parse_args(
        [
            "mesh",
            "trusts",
            "create",
            "--source-plane",
            "pln_a1",
            "--target-plane",
            "pln_b2",
            "--expires-at",
            "2027-01-01T00:00:00Z",
        ]
    )
    assert run_mesh_trusts_cli(args_ok, transport=transport, auth_path=auth_file) == 0
    assert transport.calls[0]["body"]["expires_at"] == "2027-01-01T00:00:00Z"

    # Both --expires-in-hours and --expires-at rejected fail-closed
    args_both = parser.parse_args(
        [
            "mesh",
            "trusts",
            "create",
            "--source-plane",
            "pln_a1",
            "--target-plane",
            "pln_b2",
            "--expires-in-hours",
            "24",
            "--expires-at",
            "2027-01-01T00:00:00Z",
        ]
    )
    assert run_mesh_trusts_cli(args_both, transport=transport, auth_path=auth_file) == 2

    # Invalid ISO timestamp rejected fail-closed
    args_bad_ts = parser.parse_args(
        [
            "mesh",
            "trusts",
            "create",
            "--source-plane",
            "pln_a1",
            "--target-plane",
            "pln_b2",
            "--expires-at",
            "not-a-timestamp",
        ]
    )
    assert run_mesh_trusts_cli(args_bad_ts, transport=transport, auth_path=auth_file) == 2
    assert len(transport.calls) == 1


def test_adk_cli_main_parses_init_planes_trusts_end_to_end(monkeypatch):
    from adk import cli as adk_cli

    captured: List[Tuple[str, argparse.Namespace]] = []
    monkeypatch.setattr(
        mesh_trusts,
        "run_mesh_init_cli",
        lambda args: (captured.append(("init", args)), 0)[1],
    )
    monkeypatch.setattr(
        mesh_trusts,
        "run_mesh_planes_cli",
        lambda args: (captured.append(("planes", args)), 0)[1],
    )
    monkeypatch.setattr(
        mesh_trusts,
        "run_mesh_trusts_cli",
        lambda args: (captured.append(("trusts", args)), 0)[1],
    )

    for argv in (
        [
            "adk",
            "mesh",
            "init",
            "--server-url",
            "https://mesh.example.com",
            "--no-derp",
            "--dry-run",
            "--json",
        ],
        [
            "adk",
            "mesh",
            "planes",
            "create",
            "--name",
            "home-mesh",
            "--server-url",
            "https://mesh.example.com",
            "--dns-domain",
            "home.mesh",
        ],
        ["adk", "mesh", "trusts", "killswitch", "trs_abc123", "--on", "--json"],
    ):
        monkeypatch.setattr(sys, "argv", argv)
        with pytest.raises(SystemExit) as exc_info:
            adk_cli.main()
        assert exc_info.value.code == 0

    assert [tag for tag, _ in captured] == ["init", "planes", "trusts"]
    assert captured[0][1].no_derp is True
    assert captured[0][1].dry_run is True
    assert captured[1][1].planes_action == "create"
    assert captured[1][1].name == "home-mesh"
    assert captured[2][1].trusts_action == "killswitch"
    assert captured[2][1].trust_id == "trs_abc123"
    assert captured[2][1].on is True

