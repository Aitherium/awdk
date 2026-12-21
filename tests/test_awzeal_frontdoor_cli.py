"""Unit and loopback-integration tests for the 3-command ``awzeal`` front-door CLI."""

from __future__ import annotations

import json
import stat
import sys
import threading
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest

from adk import awzeal_cli
from adk.models import probe as hw_probe


# ---------------------------------------------------------------------------
# 1. Packaging & CLI Entrypoint Registration
# ---------------------------------------------------------------------------


def test_pyproject_registers_awzeal_console_script() -> None:
    pyproject = (Path(__file__).resolve().parent.parent / "pyproject.toml").read_text(encoding="utf-8")
    assert 'awzeal = "adk.awzeal_cli:main"' in pyproject


def test_awzeal_canonical_release_repo_is_aitherium_awzeal() -> None:
    assert awzeal_cli.AWZEAL_RELEASE_REPO == "Aitherium/awzeal"
    assert awzeal_cli.AWZEAL_RELEASES_URL == "https://github.com/Aitherium/awzeal/releases"


def test_standalone_and_adk_subparser_wiring() -> None:
    parser = awzeal_cli.build_standalone_parser()
    args = parser.parse_args(["start", "--model-dir", "~/models", "--port", "8005", "--dry-run"])
    assert args.awzeal_command == "start"
    assert args.port == 8005
    assert args.dry_run is True

    import argparse

    top = argparse.ArgumentParser(prog="adk")
    sub = top.add_subparsers(dest="command")
    awzeal_cli.add_parser(sub)

    a1 = top.parse_args(["awzeal", "launch", "claude", "--model", "aitherzeal-35b", "--dry-run"])
    assert a1.command == "awzeal"
    assert a1.awzeal_command == "launch"
    assert a1.agent == "claude"

    a2 = top.parse_args(["zeals", "status", "--json"])
    assert a2.command == "zeals"
    assert a2.awzeal_command == "status"
    assert a2.json is True


# ---------------------------------------------------------------------------
# 2. Hardware Tier Detection
# ---------------------------------------------------------------------------


def test_hardware_tier_workstation_rtx_5090() -> None:
    hw = hw_probe.Hardware(
        kind="nvidia",
        budget_mb=32607,
        detail="NVIDIA GeForce RTX 5090",
        ram_mb=65536,
    )
    tier = awzeal_cli.detect_hardware_tier(hardware=hw)
    assert tier.tier == "workstation_gpu"
    assert tier.recommended_model_id == "aitherzeal-35b-v2-ptq1_0-mote"
    assert "AitherZeal-35B-v2-PTQ1_0-MoTE" in tier.recommended_display
    assert "mmproj-Q8_0" in tier.recommended_display
    assert "MTP" in tier.recommended_display
    assert tier.expect_vision is True
    assert tier.expect_mtp is True
    assert tier.default_max_context == 131072


def test_hardware_tier_laptop_8_to_16gb_gpu() -> None:
    for vram_mb, gpu_label in ((8192, "NVIDIA GeForce RTX 4060 Laptop"), (12288, "NVIDIA GeForce RTX 5070 Laptop"), (16384, "NVIDIA RTX 4080 Laptop")):
        hw = hw_probe.Hardware(kind="nvidia", budget_mb=vram_mb, detail=gpu_label, ram_mb=32768)
        tier = awzeal_cli.detect_hardware_tier(hardware=hw)
        assert tier.tier == "laptop_gpu"
        assert "AitherZeal-35B-v2-128E" in tier.recommended_display
        assert "Bonsai-2.5-27B + VL" in tier.recommended_display
        assert tier.pull_model_id == "aitherzeal-35b-v2-lb2-v2"
        assert tier.default_max_context == 32768


def test_hardware_tier_cpu_or_low_vram_edge() -> None:
    cpu_hw = hw_probe.Hardware(kind="ram", budget_mb=16384, detail="system RAM", ram_mb=16384)
    tier = awzeal_cli.detect_hardware_tier(hardware=cpu_hw)
    assert tier.tier == "cpu_edge"
    assert tier.recommended_model_id == "aitherbits-4b-v3-omni"
    assert "AitherBits-4B-v3-Omni" in tier.recommended_display
    assert tier.expect_vision is True
    assert tier.expect_mtp is False
    assert tier.default_max_context == 8192


# ---------------------------------------------------------------------------
# 3. Zero-YAML --model-dir Auto-Discovery & One-Click Verified Pull
# ---------------------------------------------------------------------------


def test_discover_model_dir_pairs_mmproj_and_mtp_and_skips_non_chat(tmp_path: Path) -> None:
    (tmp_path / "AitherZeal-35B-v2-PTQ1_0-MoTE.gguf").write_bytes(b"GGUF" + b"\x00" * 4096)
    (tmp_path / "mmproj-Qwen4-35B-A3B-Q8_0.gguf").write_bytes(b"GGUF" + b"\x00" * 512)
    (tmp_path / "AitherZeal-35B-v2-MTP-v1-PTQ1_0.mtp.gguf").write_bytes(b"GGUF" + b"\x00" * 256)
    (tmp_path / "Ternary-Bonsai-2.5-27B-PTQ1_0.gguf").write_bytes(b"GGUF" + b"\x00" * 2048)
    (tmp_path / "Ternary-Bonsai-2.5-27B-mmproj-Q8_0.gguf").write_bytes(b"GGUF" + b"\x00" * 512)
    (tmp_path / "AitherBits-4B-v3-Hadamard-PTQ2_A32.gguf").write_bytes(b"GGUF" + b"\x00" * 1024)
    (tmp_path / "mmproj-Bonsai-2-4B-Q8_0.gguf").write_bytes(b"GGUF" + b"\x00" * 256)
    (tmp_path / "AitherBits-4B-v2-Qwen35-PTQ1_0.gguf").write_bytes(b"GGUF" + b"\x00" * 1024)
    # Non-chat / companion / partial files must never be selected as chat LLMs:
    (tmp_path / "aither-code-embed.q8_0.gguf").write_bytes(b"GGUF" + b"\x00" * 512)
    (tmp_path / "AitherBits-4B-v3-WhisperBase.audioproj.gguf").write_bytes(b"GGUF" + b"\x00" * 512)
    (tmp_path / "AitherBits-4B-v3-AudioVision-lora.gguf").write_bytes(b"GGUF" + b"\x00" * 512)
    (tmp_path / "incomplete.gguf.part").write_bytes(b"GGUF" + b"\x00" * 8192)

    discovered = awzeal_cli.discover_model_dir(tmp_path)
    by_id = {d.id: d for d in discovered}
    assert set(by_id) == {
        "aitherzeal-35b-v2-ptq1_0-mote",
        "bonsai-2.5-27b",
        "aitherbits-4b-v3-omni",
        "aitherbits-4b-v2",
    }

    m35 = by_id["aitherzeal-35b-v2-ptq1_0-mote"]
    assert m35.vision_ready is True
    assert m35.mmproj_path is not None and m35.mmproj_path.name == "mmproj-Qwen4-35B-A3B-Q8_0.gguf"
    assert m35.mtp_ready is True
    assert m35.mtp_path is not None and m35.mtp_path.name == "AitherZeal-35B-v2-MTP-v1-PTQ1_0.mtp.gguf"

    m27 = by_id["bonsai-2.5-27b"]
    assert m27.vision_ready is True
    assert m27.mmproj_path is not None and m27.mmproj_path.name == "Ternary-Bonsai-2.5-27B-mmproj-Q8_0.gguf"
    assert m27.mtp_ready is False

    m4_omni = by_id["aitherbits-4b-v3-omni"]
    assert m4_omni.vision_ready is True
    assert m4_omni.mmproj_path is not None and m4_omni.mmproj_path.name == "mmproj-Bonsai-2-4B-Q8_0.gguf"
    assert m4_omni.mtp_ready is False

    m4 = by_id["aitherbits-4b-v2"]
    assert m4.vision_ready is False
    assert m4.mtp_ready is False

    # Tier selection picks right size per hardware tier (4B v3 Omni preferred on cpu_edge):
    t_ws = awzeal_cli.detect_hardware_tier(vram_gb=32.0, accelerator="nvidia")
    t_lap = awzeal_cli.detect_hardware_tier(vram_gb=12.0, accelerator="nvidia")
    t_cpu = awzeal_cli.detect_hardware_tier(vram_gb=0.0, accelerator="cpu")
    assert awzeal_cli.select_model_for_tier(discovered, t_ws) == m35
    assert awzeal_cli.select_model_for_tier(discovered, t_lap) == m27
    assert awzeal_cli.select_model_for_tier(discovered, t_cpu) == m4_omni


def test_pull_awzeal_model_fetches_verified_hf_and_companions(tmp_path: Path) -> None:
    calls: List[Tuple[List[str], Path, Optional[int], str]] = []

    def fake_fetch(
        urls: List[str],
        dest: Path,
        *,
        size_bytes: Optional[int] = None,
        sha256: str = "",
        say: Any = print,
    ) -> Path:
        dest.write_bytes(b"GGUF")
        calls.append((urls, dest, size_bytes, sha256))
        return dest

    res = awzeal_cli.pull_awzeal_model(
        "aitherzeal-35b",
        tmp_path,
        include_vision=True,
        include_mtp=True,
        fetcher=fake_fetch,
    )
    assert res["ok"] is True
    assert res["hf_repo"] == "Aitherium/AitherZeal-35B-v2-PTQ1_0-MoTE"
    assert len(calls) == 3
    assert calls[0][1].name == "AitherZeal-35B-v2-PTQ1_0-MoTE.gguf"
    assert any("huggingface.co/Aitherium/AitherZeal-35B-v2-PTQ1_0-MoTE" in u for u in calls[0][0])
    assert len(calls[0][3]) == 64
    assert calls[1][1].name == "mmproj-Qwen4-35B-A3B-Q8_0.gguf"
    assert calls[2][1].name == "AitherZeal-35B-v2-MTP-v1-PTQ1_0.mtp.gguf"


# ---------------------------------------------------------------------------
# 4. Context-Window Headroom & 1-Command Agent Launcher (claude|codex|copilot|opencode|cursor)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("srv_ctx", [4096, 8192, 16384, 32768, 65536, 131072, 1048576])
def test_context_headroom_strictly_below_server_max_context(srv_ctx: int) -> None:
    budget = awzeal_cli.compute_agent_context_headroom(srv_ctx)
    assert budget.server_max_context == srv_ctx
    assert 0 < budget.auto_compact_window < budget.agent_context_window < budget.server_max_context
    assert budget.reserved_headroom_tokens == srv_ctx - budget.agent_context_window
    assert budget.reserved_headroom_tokens >= budget.max_output_tokens


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX 0600 mode bit check")
def test_launch_claude_codex_copilot_opencode_cursor_preserves_auth_and_writes_0600(
    tmp_path: Path,
) -> None:
    # Seed pre-existing user credentials/configs to prove zero clobbering:
    claude_creds = tmp_path / ".claude" / ".credentials.json"
    claude_creds.parent.mkdir(parents=True)
    claude_creds.write_text('{"claudeAiOauth": {"accessToken": "user-max-oauth"}}', encoding="utf-8")

    codex_dir = tmp_path / ".codex"
    codex_dir.mkdir(parents=True)
    (codex_dir / "auth.json").write_text('{"OPENAI_API_KEY": "sk-user-real"}', encoding="utf-8")
    (codex_dir / "config.toml").write_text(
        'model_provider = "openai"\n\n[mcp_servers.git]\ncommand = "awgit"\n',
        encoding="utf-8",
    )

    oc_dir = tmp_path / ".config" / "opencode"
    oc_dir.mkdir(parents=True)
    (oc_dir / "opencode.json").write_text(
        json.dumps({"provider": {"anthropic": {"options": {"apiKey": "user-anth"}}}, "mcp": {"demo": {}}}),
        encoding="utf-8",
    )

    # 1. Claude Code: session-scoped env, strips ambient ANTHROPIC_API_KEY, leaves .credentials.json untouched
    p_claude = awzeal_cli.prepare_agent_launch(
        "claude",
        endpoint_url="http://127.0.0.1:8000",
        model="aitherzeal-35b-v2-256e",
        server_max_context=32768,
        home=tmp_path,
        base_env={"ANTHROPIC_API_KEY": "sk-ant-" + "should-not-leak-to-child", "PATH": "/usr/bin"},
    )
    assert "ANTHROPIC_API_KEY" not in p_claude["child_env"]
    assert p_claude["child_env"]["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:8000"
    assert p_claude["child_env"]["ANTHROPIC_MODEL"] == "aitherzeal-35b-v2-256e"
    assert int(p_claude["child_env"]["CLAUDE_CODE_MAX_CONTEXT_TOKENS"]) < 32768
    assert int(p_claude["child_env"]["CLAUDE_CODE_AUTO_COMPACT_WINDOW"]) < int(
        p_claude["child_env"]["CLAUDE_CODE_MAX_CONTEXT_TOKENS"]
    )
    assert json.loads(claude_creds.read_text(encoding="utf-8"))["claudeAiOauth"]["accessToken"] == "user-max-oauth"
    key_mode = stat.S_IMODE(Path(p_claude["key_file"]).stat().st_mode)
    assert key_mode == 0o600

    # 2. Codex: preserves auth.json + existing MCP + stock model_provider, writes 0600 config.toml
    p_codex = awzeal_cli.prepare_agent_launch(
        "codex",
        endpoint_url="http://127.0.0.1:8000",
        model="aitherzeal-35b",
        server_max_context=65536,
        home=tmp_path,
    )
    codex_toml = (codex_dir / "config.toml").read_text(encoding="utf-8")
    assert 'model_provider = "openai"' in codex_toml
    assert "[mcp_servers.git]" in codex_toml
    assert "[model_providers.awzeal]" in codex_toml
    assert 'base_url = "http://127.0.0.1:8000/v1"' in codex_toml
    assert json.loads((codex_dir / "auth.json").read_text(encoding="utf-8"))["OPENAI_API_KEY"] == "sk-user-real"
    assert stat.S_IMODE((codex_dir / "config.toml").stat().st_mode) == 0o600
    assert any("model_context_window=" in a for a in p_codex["argv"])

    # 3. Copilot: writes 0600 provider file + env headroom
    p_copilot = awzeal_cli.prepare_agent_launch(
        "copilot",
        endpoint_url="http://127.0.0.1:8000",
        model="aitherzeal-35b",
        server_max_context=32768,
        home=tmp_path,
    )
    cp_file = tmp_path / ".config" / "copilot" / "awzeal-provider.json"
    assert cp_file.is_file()
    assert stat.S_IMODE(cp_file.stat().st_mode) == 0o600
    assert int(p_copilot["env_updates"]["COPILOT_MAX_PROMPT_TOKENS"]) < 32768

    # 4. OpenCode: preserves existing anthropic provider + mcp, merges awzeal with context limit, 0600
    p_oc = awzeal_cli.prepare_agent_launch(
        "opencode",
        endpoint_url="http://127.0.0.1:8000",
        model="aitherzeal-35b",
        server_max_context=32768,
        home=tmp_path,
    )
    oc_doc = json.loads((oc_dir / "opencode.json").read_text(encoding="utf-8"))
    assert oc_doc["provider"]["anthropic"]["options"]["apiKey"] == "user-anth"
    assert oc_doc["mcp"] == {"demo": {}}
    assert oc_doc["provider"]["awzeal"]["models"]["aitherzeal-35b"]["limit"]["context"] < 32768
    assert stat.S_IMODE((oc_dir / "opencode.json").stat().st_mode) == 0o600
    assert p_oc["argv"][-1] == "awzeal/aitherzeal-35b"

    # 5. Cursor: writes 0600 provider config
    awzeal_cli.prepare_agent_launch(
        "cursor",
        endpoint_url="http://127.0.0.1:8000",
        model="aitherzeal-35b",
        server_max_context=32768,
        home=tmp_path,
    )
    cur_file = tmp_path / ".cursor" / "awzeal-provider.json"
    assert cur_file.is_file()
    assert stat.S_IMODE(cur_file.stat().st_mode) == 0o600


def test_launch_dry_run_has_zero_side_effects_and_redacts_token(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    plan = awzeal_cli.prepare_agent_launch(
        "codex",
        endpoint_url="http://127.0.0.1:8000",
        model="aitherzeal-35b",
        server_max_context=32768,
        home=tmp_path,
        dry_run=True,
    )
    assert not (tmp_path / ".aither").exists()
    assert not (tmp_path / ".codex").exists()
    assert plan["written_files"] == []

    rc = awzeal_cli.main(["launch", "claude", "--url", "http://127.0.0.1:8000", "--max-context", "32768", "--dry-run", "--json"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["agent"] == "claude"
    assert out["env_updates"]["ANTHROPIC_AUTH_TOKEN"] == "<redacted-0600-token>"
    assert out["context_budget"]["agent_context_window"] < 32768


# ---------------------------------------------------------------------------
# 5. Dual-Protocol Loopback HTTP Front Door (/v1/chat/completions + /v1/messages + /health)
# ---------------------------------------------------------------------------


def test_frontdoor_serves_openai_anthropic_vision_and_health() -> None:
    seen_upstream_payloads: List[Dict[str, Any]] = []

    def fake_transport(
        method: str,
        path: str,
        payload: Optional[Dict[str, Any]],
        stream: bool,
    ) -> Tuple[int, Dict[str, str], Any]:
        if path == "/health":
            return 200, {}, json.dumps({
                "status": "ok",
                "vision": True,
                "mmproj": "mmproj-Qwen4-35B-A3B-Q8_0.gguf",
                "mmproj_vram_mib": 580.7,
                "last_single_tps": 147.3,
            }).encode("utf-8")
        assert method == "POST" and path == "/v1/chat/completions"
        assert payload is not None
        seen_upstream_payloads.append(payload)
        if stream:
            chunks = [
                b'data: {"choices":[{"delta":{"content":"Hello "}}]}\n\n',
                b'data: {"choices":[{"delta":{"content":"world"},"finish_reason":"stop"}],"usage":{"completion_tokens":2}}\n\n',
                b"data: [DONE]\n\n",
            ]
            return 200, {}, iter(chunks)
        return 200, {}, json.dumps({
            "id": "chatcmpl_123",
            "model": payload["model"],
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "Girder W36x194"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 24, "completion_tokens": 12, "total_tokens": 36},
        }).encode("utf-8")

    tier = awzeal_cli.detect_hardware_tier(vram_gb=32.0, gpu_name="NVIDIA GeForce RTX 5090", accelerator="nvidia")
    rt = awzeal_cli.FrontdoorRuntime(
        upstream_url="http://127.0.0.1:8126",
        model="aitherzeal-35b",
        tier=tier,
        max_context=131072,
        active_gguf="AitherZeal-35B-v2-PTQ1_0-MoTE.gguf",
        active_mmproj="mmproj-Qwen4-35B-A3B-Q8_0.gguf",
        active_mtp="AitherZeal-35B-v2-MTP-v1-PTQ1_0.mtp.gguf",
        transport=fake_transport,
    )
    srv = awzeal_cli.create_frontdoor_server("127.0.0.1", 0, rt)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{port}"
    try:
        # 1. /health + CORS for AitherOS Desktop
        req_h = urllib.request.Request(f"{base}/health", headers={"Origin": "https://aitherium.com"})
        with urllib.request.urlopen(req_h, timeout=5) as resp_h:
            assert resp_h.status == 200
            assert resp_h.headers.get("Access-Control-Allow-Origin") == "https://aitherium.com"
            assert resp_h.headers.get("Access-Control-Allow-Private-Network") == "true"
            h_doc = json.loads(resp_h.read().decode("utf-8"))
            assert h_doc["vision"] is True
            assert h_doc["mtp"] is True
            assert h_doc["tok_per_sec"] == 147.3
            assert "/v1/messages" in h_doc["endpoints"]
            assert "/v1/chat/completions" in h_doc["endpoints"]

        # 2. OpenAI /v1/chat/completions
        req_oai = urllib.request.Request(
            f"{base}/v1/chat/completions",
            data=json.dumps({"model": "aitherzeal-35b", "messages": [{"role": "user", "content": "hi"}]}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req_oai, timeout=5) as resp_oai:
            oai_out = json.loads(resp_oai.read().decode("utf-8"))
            assert oai_out["choices"][0]["message"]["content"] == "Girder W36x194"

        # 3. Anthropic /v1/messages with multimodal base64 image block
        req_anth = urllib.request.Request(
            f"{base}/v1/messages",
            data=json.dumps({
                "model": "claude-sonnet-4-5",
                "max_tokens": 256,
                "messages": [{
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "Read blueprint"},
                        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "iVBORw0KGgo="}},
                    ],
                }],
            }).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req_anth, timeout=5) as resp_anth:
            anth_out = json.loads(resp_anth.read().decode("utf-8"))
            assert anth_out["type"] == "message"
            assert anth_out["content"][0] == {"type": "text", "text": "Girder W36x194"}
            # Confirm image block was translated into OpenAI image_url for awzeal mmproj:
            u_content = seen_upstream_payloads[-1]["messages"][0]["content"]
            assert isinstance(u_content, list)
            assert u_content[1] == {
                "type": "image_url",
                "image_url": {"url": "data:image/png;base64,iVBORw0KGgo="},
            }

        # 4. Anthropic /v1/messages streaming SSE
        req_stream = urllib.request.Request(
            f"{base}/v1/messages",
            data=json.dumps({
                "model": "aitherzeal-35b",
                "stream": True,
                "messages": [{"role": "user", "content": "stream"}],
            }).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req_stream, timeout=5) as resp_st:
            sse_body = resp_st.read().decode("utf-8")
            assert "event: message_start" in sse_body
            assert '"text": "Hello "' in sse_body
            assert "event: message_stop" in sse_body
    finally:
        srv.shutdown()
        srv.server_close()


def test_cli_start_dry_run_and_models_json(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "AitherBits-4B-v2-Qwen35-PTQ1_0.gguf").write_bytes(b"GGUF" + b"\x00" * 1024)
    rc = awzeal_cli.main(["start", "--model-dir", str(tmp_path), "--port", "8011", "--dry-run", "--json"])
    assert rc == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["ok"] is True
    assert doc["port"] == 8011
    assert doc["selected_model"]["id"] == "aitherbits-4b-v2"
    assert doc["endpoints"]["anthropic_messages"] == "http://127.0.0.1:8011/v1/messages"

    rc_m = awzeal_cli.main(["models", "--model-dir", str(tmp_path), "--json"])
    assert rc_m == 0
    mdoc = json.loads(capsys.readouterr().out)
    assert len(mdoc["local"]) == 1
    assert len(mdoc["catalog"]) == len(awzeal_cli.AWZEAL_CATALOG)
    assert any(c["id"] == "aitherbits-4b-v3-omni" for c in mdoc["catalog"])
