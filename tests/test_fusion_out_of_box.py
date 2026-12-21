"""Tests for M4 out-of-the-box Fusion & local_bridge across CPU, hosted, and OAuth."""

from __future__ import annotations

import asyncio
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Dict, List

import pytest

_AWDK_DIR = Path(__file__).resolve().parents[1]
if str(_AWDK_DIR) not in sys.path:
    sys.path.insert(0, str(_AWDK_DIR))

from adk import fusion  # noqa: E402
from adk.harnesses import local_bridge  # noqa: E402


def _start_mock_openai_cpu_server(model_id: str = "qwen2.5-3b-instruct"):
    seen_requests: List[Dict[str, Any]] = []

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args: Any) -> None:
            return

        def do_GET(self) -> None:
            if self.path.rstrip("/") == "/v1/models":
                raw = json.dumps({"object": "list", "data": [{"id": model_id, "object": "model"}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:
            ln = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(ln).decode("utf-8")) if ln else {}
            seen_requests.append(body)
            raw = json.dumps(
                {
                    "id": "chatcmpl-cpu",
                    "object": "chat.completion",
                    "model": body.get("model", model_id),
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": "CPU_OK"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 8, "completion_tokens": 2, "total_tokens": 10},
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    srv = HTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, port, seen_requests


def test_fusion_from_preset_discovers_local_cpu_config_and_remaps_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import adk.config as adk_config
    from tests import conftest as tests_conftest

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(adk_config, "load_saved_config", tests_conftest._real_load_saved_config)
    for k in (
        "AITHER_CODER_URL",
        "AITHER_AWZEAL35B_URL",
        "AITHER_DGX_LLAMACPP_URL",
        "FUSION_ARCHITECT_URL",
        "AITHER_FUSION_ARCHITECT_URL",
        "AITHER_OFFLINE",
    ):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(fusion, "_system_offline_flag", lambda: False)

    srv, port, seen = _start_mock_openai_cpu_server("qwen2.5-3b-cpu")
    try:
        aither_dir = tmp_path / ".aither"
        aither_dir.mkdir(parents=True)
        (aither_dir / "config.json").write_text(
            json.dumps({"inference_url": f"http://127.0.0.1:{port}/v1", "inference_model": "qwen2.5-3b-cpu"}),
            encoding="utf-8",
        )
        cfg = fusion.FusionTeamConfig.from_preset("sovereign")
        assert cfg.discovered_local_url == f"http://127.0.0.1:{port}/v1"
        assert cfg.discovered_local_model == "qwen2.5-3b-cpu"
        assert cfg.hosted_fallback_url == ""  # Sovereign never enables hosted fallback

        center = fusion.FusionCenter(cfg)
        reply = asyncio.run(center._one_shot("lyra_recon", "aitherzeal-35b", "sys", "ping"))
        assert reply == "CPU_OK"
        assert seen and seen[0]["model"] == "qwen2.5-3b-cpu"
    finally:
        srv.shutdown()
        srv.server_close()


def test_fusion_hosted_fallback_from_auth_json_and_offline_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    for k in (
        "AITHER_CODER_URL",
        "AITHER_AWZEAL35B_URL",
        "AITHER_DGX_LLAMACPP_URL",
        "FUSION_ARCHITECT_URL",
        "DEEPSEEK_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "AITHER_API_KEY",
        "AITHER_OFFLINE",
    ):
        monkeypatch.delenv(k, raising=False)

    monkeypatch.setattr(fusion, "_discover_local_cpu_endpoint", lambda _cfg=None: ("", ""))
    monkeypatch.setattr(fusion, "_read_secrets_safe", lambda: {})
    monkeypatch.setattr(fusion, "_google_ai_plan_token_safe", lambda: "")
    monkeypatch.setattr(fusion, "_system_offline_flag", lambda: False)

    aither_dir = tmp_path / ".aither"
    aither_dir.mkdir(parents=True)
    (aither_dir / "auth.json").write_text(
        json.dumps(
            {
                "active_profile": "mcp.aitherium.com",
                "profiles": {
                    "mcp.aitherium.com": {
                        "access_token": "aither_pat_test_bearer",
                        "mcp_url": "https://mcp.aitherium.com",
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    bal = fusion.FusionTeamConfig.from_preset("balanced")
    assert bal.hosted_fallback_url == "https://mcp.aitherium.com/v1"
    assert bal.hosted_api_key == "aither_pat_test_bearer"

    center = fusion.FusionCenter(bal)
    ep_url, ep_key = center._endpoint_for("deepseek-reasoner")
    assert ep_url == "https://mcp.aitherium.com/v1"
    assert ep_key == "aither_pat_test_bearer"
    assert center._has_real_cloud_key("deepseek-reasoner") is True
    assert center._remap_wire_model("deepseek-reasoner", ep_url) == "aither-fusion"

    # Sovereign stays strictly local even when hosted_fallback_url would be available
    sov = fusion.FusionTeamConfig.from_preset("sovereign")
    assert sov.hosted_fallback_url == ""
    assert fusion.FusionCenter(sov)._local_zeal_fallback_endpoint("http://127.0.0.1:8126/v1") is None

    # Offline mode disables hosted fallback
    monkeypatch.setattr(fusion, "_system_offline_flag", lambda: True)
    bal_off = fusion.FusionTeamConfig.from_preset("balanced")
    assert bal_off.offline_mode is True
    assert bal_off.hosted_fallback_url == ""


def test_fusion_resolves_secrets_and_google_ai_plan_oauth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    for k in ("DEEPSEEK_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(
        fusion,
        "_read_secrets_safe",
        lambda: {"DEEPSEEK_API_KEY": "sk-ds-from-secrets"},
    )
    monkeypatch.setattr(fusion, "_google_ai_plan_token_safe", lambda: "ya29.gap-oauth-tok")
    monkeypatch.setattr(fusion, "_discover_local_cpu_endpoint", lambda _cfg=None: ("", ""))

    mx = fusion.FusionTeamConfig.from_preset("max")
    assert mx.resolved_cloud_key() == "sk-ds-from-secrets"
    assert mx.resolved_tier2_key() == "ya29.gap-oauth-tok"

    center = fusion.FusionCenter(mx)
    assert center._should_use_google_ai_plan("gemini-4-neon") is True

    import adk.llm.google_ai_plan as gap_mod

    called: List[str] = []

    class _FakeGAP:
        def __init__(self, **_kw: Any) -> None:
            pass

        async def chat(self, messages: Any, model: str | None = None, **_kw: Any):
            called.append(str(model))
            return type(
                "_Resp",
                (),
                {"content": "GAP_OK", "prompt_tokens": 5, "cache_read_tokens": 0, "completion_tokens": 3},
            )()

    monkeypatch.setattr(gap_mod, "GoogleAIPlanProvider", _FakeGAP)
    out = asyncio.run(center._one_shot("aither_closer", "gemini-4-neon", "sys", "hi"))
    assert out == "GAP_OK"
    assert called == ["gemini-4-neon"]


def test_local_bridge_default_upstreams_cpu_hosted_and_offline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import adk.config as adk_config
    from tests import conftest as tests_conftest

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(adk_config, "load_saved_config", tests_conftest._real_load_saved_config)
    for k in ("AITHER_LOCAL_BRIDGE_UPSTREAM", "AITHER_LOCAL_BRIDGE_NO_HOSTED", "AITHER_OFFLINE", "OPENROUTER_API_KEY"):
        monkeypatch.delenv(k, raising=False)

    aither_dir = tmp_path / ".aither"
    aither_dir.mkdir(parents=True)
    (aither_dir / "config.json").write_text(
        json.dumps({"inference_url": "http://127.0.0.1:8080/v1", "inference_model": "cpu-tiny"}),
        encoding="utf-8",
    )
    (aither_dir / "auth.json").write_text(
        json.dumps(
            {
                "active_profile": "mcp.aitherium.com",
                "profiles": {"mcp.aitherium.com": {"access_token": "aither_pat_bridge", "mcp_url": "https://mcp.aitherium.com"}},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(local_bridge, "_bridge_offline_flag", lambda: False)

    ups = local_bridge.default_upstreams()
    names = {u.name for u in ups}
    assert "configured-local" in names
    assert "cpu-llama-8090" in names
    assert "aitherium-hosted" in names

    hosted = next(u for u in ups if u.name == "aitherium-hosted")
    assert hosted.is_cloud is True
    assert hosted.api_key == "aither_pat_bridge"
    assert "aither-fusion-sovereign" not in hosted.aliases

    sov_cands = local_bridge.resolve_candidates("aither-fusion-sovereign", ups, mode="cloud-first")
    assert all(not spec.is_cloud for spec, _m, _w in sov_cands)

    # Offline omits hosted fallback
    monkeypatch.setattr(local_bridge, "_bridge_offline_flag", lambda: True)
    ups_off = local_bridge.default_upstreams()
    assert "aitherium-hosted" not in {u.name for u in ups_off}


def test_aither_fusion_entrypoint_and_in_process_cli_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    pyproject_text = (_AWDK_DIR / "pyproject.toml").read_text(encoding="utf-8")
    assert 'aither-fusion = "adk.fusion:main"' in pyproject_text

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("AWROUTER_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("AITHER_HARNESS_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("AITHER_OFFLINE", "1")

    assert fusion.main(["presets", "--json"]) == 0
    presets_doc = json.loads(capsys.readouterr().out)
    assert presets_doc["via"] == "in-process:adk.fusion"
    assert {p["id"] for p in presets_doc["presets"]} >= {"sovereign", "balanced", "max", "fast"}

    assert fusion.main(["policy", "--preset", "sovereign", "--json"]) == 0
    pol_doc = json.loads(capsys.readouterr().out)
    assert pol_doc["policy"]["preset"] == "sovereign"
    assert (tmp_path / ".aither" / "fusion_policy.json").is_file()

    assert fusion.main(["usage", "--json"]) == 0
    usage_doc = json.loads(capsys.readouterr().out)
    assert usage_doc["via"] == "in-process:adk.fusion"

    # In-process `adk fusion run` invokes FusionCenter.run() when daemons are down
    async def _fake_run(self, task: str, target: Any):
        _ = (self, task, target)
        return fusion.FusionResult(
            final_reply="IN_PROCESS_OK",
            spec="",
            ignis_passed=True,
            rounds=1,
            tool_calls=0,
            writes=0,
            wall_seconds=0.05,
        )

    monkeypatch.setattr(fusion.FusionCenter, "run", _fake_run)
    assert fusion.main(["run", "Verify in-process fallback", "--mode", "qa", "--cwd", str(tmp_path), "--json"]) == 0
    run_doc = json.loads(capsys.readouterr().out)
    assert run_doc["ignis_passed"] is True
    assert run_doc["final_reply"] == "IN_PROCESS_OK"
    assert run_doc["via"] == "in-process:adk.fusion"
    assert (tmp_path / ".aither" / "fusion_usage.json").is_file()


def test_offline_mode_and_shell_yaml_precedence_block_cloud_egress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Challenger Probe 2: offline_mode=True & layered shell.yaml block cloud egress in FusionCenter & local_bridge."""
    sys_root = tmp_path / "sys_root"
    (sys_root / "usr" / "lib" / "awsh").mkdir(parents=True)
    (sys_root / "usr" / "lib" / "awsh" / "shell.yaml").write_text("offline: true\n", encoding="utf-8")

    ah = tmp_path / "custom_home"
    ah.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(tmp_path / "empty_home"))
    monkeypatch.setenv("AITHER_HOME", str(ah))
    monkeypatch.setenv("AWNIX_AWSH_ROOT", str(sys_root))
    monkeypatch.delenv("AITHER_OFFLINE", raising=False)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-fake-offline-test")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-fake-offline-test")
    monkeypatch.setattr(fusion, "_discover_local_cpu_endpoint", lambda _cfg=None: ("", ""))
    monkeypatch.setattr(fusion, "_google_ai_plan_token_safe", lambda: "ya29.fake-gap")

    # 1. System shell.yaml offline: true forces offline_mode=True and blocks cloud egress
    cfg_sys = fusion.FusionTeamConfig.from_preset("balanced", local_base_url="")
    assert cfg_sys.offline_mode is True
    assert cfg_sys.effective_allow_cloud_egress() is False
    fc_sys = fusion.FusionCenter(cfg_sys)
    assert fc_sys._should_use_google_ai_plan("gemini-4-neon") is False
    ep_ds, _ = fc_sys._endpoint_for("deepseek-reasoner")
    assert "api.deepseek.com" not in ep_ds
    with pytest.raises(RuntimeError, match="Offline/sovereign mode blocks"):
        asyncio.run(fc_sys._one_shot("builder", "deepseek-reasoner", "sys", "hello"))

    # local_bridge omits deepseek-api, openrouter-api, and aitherium-hosted when offline
    ups_sys = local_bridge.default_upstreams()
    assert "deepseek-api" not in {u.name for u in ups_sys}
    assert "openrouter-api" not in {u.name for u in ups_sys}
    assert "aitherium-hosted" not in {u.name for u in ups_sys}

    # 2. $AITHER_HOME/shell.yaml offline: false overrides system offline: true
    (ah / "shell.yaml").write_text("offline: false\n", encoding="utf-8")
    assert fusion._system_offline_flag() is False
    assert local_bridge._bridge_offline_flag() is False

    # 3. $AITHER_HOME/shell.yaml offline: true overrides non-offline system
    monkeypatch.setenv("AWNIX_AWSH_ROOT", str(tmp_path / "no_sys"))
    (ah / "shell.yaml").write_text("offline: true\n", encoding="utf-8")
    cfg_user = fusion.FusionTeamConfig.from_preset("balanced", local_base_url="")
    assert cfg_user.offline_mode is True
    assert cfg_user.effective_allow_cloud_egress() is False
    assert local_bridge._bridge_offline_flag() is True


def test_aither_home_isolation_when_distinct_from_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Challenger Probe 3: AITHER_HOME != HOME/.aither works across fusion.py & local_bridge.py."""
    empty_home = tmp_path / "empty_home"
    empty_home.mkdir()
    ah = tmp_path / "custom_aither"
    ah.mkdir()
    (ah / "auth.json").write_text(json.dumps({"access_token": "tok_custom_aither_home"}), encoding="utf-8")
    (ah / "config.json").write_text(
        json.dumps({"inference_url": "http://127.0.0.1:8080/v1", "inference_model": "custom-cpu-model"}),
        encoding="utf-8",
    )

    monkeypatch.setenv("HOME", str(empty_home))
    monkeypatch.setenv("AITHER_HOME", str(ah))
    monkeypatch.delenv("AITHER_OFFLINE", raising=False)
    monkeypatch.setattr(fusion, "_discover_local_cpu_endpoint", lambda _cfg=None: ("", ""))
    monkeypatch.setattr(fusion, "_google_ai_plan_token_safe", lambda: "")

    bal = fusion.FusionTeamConfig.from_preset("balanced")
    assert bal.hosted_api_key == "tok_custom_aither_home"

    ups = local_bridge.default_upstreams()
    loc = next(u for u in ups if u.name == "configured-local")
    assert loc.default_model == "custom-cpu-model"
    hosted = next(u for u in ups if u.name == "aitherium-hosted")
    assert hosted.api_key == "tok_custom_aither_home"


def test_adk_fusion_cli_reads_auth_json_mcp_url_and_policy_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Challenger Probe 4 + Reviewer Minor 3: auth.json mcp_url/tenant/workspace + in-process policy overrides."""
    seen_calls: List[Dict[str, Any]] = []

    class _GwHandler(BaseHTTPRequestHandler):
        def log_message(self, *_args: Any) -> None:
            return

        def do_GET(self) -> None:
            seen_calls.append(
                {
                    "path": self.path,
                    "auth": self.headers.get("Authorization"),
                    "tenant": self.headers.get("X-Aither-Tenant"),
                    "workspace": self.headers.get("X-Aither-Workspace"),
                }
            )
            body = json.dumps({"tenant_id": "tnt_from_gw", "workspace_id": "ws_from_gw", "runs": 7}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = HTTPServer(("127.0.0.1", 0), _GwHandler)
    gw_port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        ah = tmp_path / "gw_aither"
        ah.mkdir()
        (ah / "auth.json").write_text(
            json.dumps(
                {
                    "access_token": "tok_login_123",
                    "mcp_url": f"http://127.0.0.1:{gw_port}/mcp",
                    "tenant_id": "tnt_from_gw",
                    "workspace_id": "ws_from_gw",
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setenv("HOME", str(tmp_path / "empty_home"))
        monkeypatch.setenv("AITHER_HOME", str(ah))
        monkeypatch.setenv("AWROUTER_URL", "http://127.0.0.1:1")
        monkeypatch.setenv("AITHER_HARNESS_URL", "http://127.0.0.1:1")
        monkeypatch.delenv("AITHER_OFFLINE", raising=False)

        assert fusion.main(["usage", "--json"]) == 0
        out_doc = json.loads(capsys.readouterr().out)
        assert out_doc["tenant_id"] == "tnt_from_gw"
        assert out_doc["runs"] == 7
        assert seen_calls and seen_calls[0]["path"] == "/v1/fusion/usage"
        assert seen_calls[0]["auth"] == "Bearer tok_login_123"
        assert seen_calls[0]["tenant"] == "tnt_from_gw"
        assert seen_calls[0]["workspace"] == "ws_from_gw"
    finally:
        srv.shutdown()
        srv.server_close()

    # Reviewer Minor 3: custom allow_cloud_egress=False and max_task_usd=0.15 forwarded in-process
    monkeypatch.setenv("AITHER_OFFLINE", "1")
    assert fusion.main(["policy", "--preset", "balanced", "--no-cloud", "--max-task-usd", "0.15", "--json"]) == 0
    _ = capsys.readouterr()

    seen_cfgs: List[fusion.FusionTeamConfig] = []

    async def _fake_run_cfg(self, task: str, target: Any):
        _ = (task, target)
        seen_cfgs.append(self.cfg)
        return fusion.FusionResult(
            final_reply="OK", spec="", ignis_passed=True, rounds=1, tool_calls=0, writes=0, wall_seconds=0.01
        )

    monkeypatch.setattr(fusion.FusionCenter, "run", _fake_run_cfg)
    assert fusion.main(["run", "Verify custom overrides", "--mode", "qa", "--cwd", str(tmp_path), "--json"]) == 0
    _ = capsys.readouterr()
    assert seen_cfgs
    assert seen_cfgs[0].allow_cloud_egress is False
    assert seen_cfgs[0].max_trial_cost_usd == 0.15


def test_adk_fusion_configure_hybrid_presets_and_single_call_qa_fastpath(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify adk fusion configure saves 0600 keys without echoing secrets, hybrid preset routing,
    and FusionCenter trivial/1-slot QA executes in 1 bounded call without loading AitherAgent."""
    ah = tmp_path / "cfg_home"
    ah.mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "empty_home"))
    monkeypatch.setenv("AITHER_HOME", str(ah))
    monkeypatch.setenv("AWROUTER_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("AITHER_HARNESS_URL", "http://127.0.0.1:1")
    monkeypatch.delenv("AITHER_OFFLINE", raising=False)
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.setattr(fusion, "_discover_local_cpu_endpoint", lambda _cfg=None: ("", ""))
    monkeypatch.setattr(fusion, "_google_ai_plan_token_safe", lambda: "")

    secret_ds = "sk" + "-ds-config-fixture-abcdef123456"
    secret_gem = "AIza" + "SyConfigGeminiFixture789012"
    rc = fusion.main(
        [
            "configure",
            "--preset",
            "hybrid-deepseek-neon",
            "--fast",
            "bonsai-selfhost",
            "--builder",
            "deepseek-v4-flash",
            "--closer",
            "gemini-4-neon",
            "--deepseek-key",
            secret_ds,
            "--gemini-key",
            secret_gem,
            "--json",
        ]
    )
    assert rc == 0
    captured = capsys.readouterr()
    assert secret_ds not in captured.out
    assert secret_gem not in captured.out
    assert secret_ds not in captured.err
    assert secret_gem not in captured.err

    doc = json.loads(captured.out)
    pol = doc["policy"]
    assert pol["preset"] == "hybrid-deepseek-neon"
    assert pol["tier0_fast_model"] == "bonsai-selfhost"
    assert pol["tier1_builder_model"] == "deepseek-v4-flash"
    assert pol["tier2_closer_model"] == "gemini-4-neon"
    assert pol["byok_deepseek_configured"] is True
    assert pol["byok_gemini_configured"] is True

    pk_file = ah / "provider_keys.json"
    assert pk_file.is_file()
    assert (pk_file.stat().st_mode & 0o777) == 0o600

    # Verify FusionTeamConfig resolves those discovered keys to exact provider URLs
    hyb_cfg = fusion.FusionTeamConfig.from_preset("hybrid-deepseek-neon")
    fc = fusion.FusionCenter(hyb_cfg)
    assert fc._endpoint_for("deepseek-v4-flash") == ("https://api.deepseek.com/v1", secret_ds)
    assert fc._endpoint_for("gemini-4-neon") == ("https://generativelanguage.googleapis.com/v1beta/openai", secret_gem)

    # Verify trivial / 1-slot QA prompt with budget > 120 and non-/tmp cwd uses 1 bounded _one_shot call
    import adk.agent as adk_agent

    monkeypatch.setattr(adk_agent, "AitherAgent", lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("no agent")))
    one_shot_calls: List[str] = []

    async def _fake_one_shot(self, lane: str, model: str, system: str, user: str, **_kw: Any) -> str:
        _ = (self, model, system, user)
        one_shot_calls.append(lane)
        return "FUSION_OK"

    monkeypatch.setattr(fusion.FusionCenter, "_one_shot", _fake_one_shot)
    qa_cfg = fusion.FusionTeamConfig.from_preset("sovereign", mode="qa", budget_seconds=180.0, local_slots=1)
    res = asyncio.run(fusion.FusionCenter(qa_cfg).run("reply with FUSION_OK", fusion.HostWorkspaceTarget(tmp_path)))
    assert res.ignis_passed is True
    assert res.final_reply == "FUSION_OK"
    assert len(one_shot_calls) == 1


def test_stage1_guard_never_wipes_dirty_git_repo_in_qa_or_preexisting_dirty_tree(tmp_path: Path) -> None:
    """Regression: _guard_zero_diff_stage1 must NEVER run `git checkout -- .` on QA mode or dirty repos."""
    import subprocess

    import adk.fusion as fusion

    repo = tmp_path / "dirty_repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True, capture_output=True)
    tracked = repo / "tracked.py"
    other = repo / "other.py"
    tracked.write_text("v1\n", encoding="utf-8")
    other.write_text("o1\n", encoding="utf-8")
    subprocess.run(["git", "add", "tracked.py", "other.py"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

    # Pre-existing uncommitted developer edit that must never be wiped
    tracked.write_text("v2_uncommitted_developer_work\n", encoding="utf-8")

    async def _chat_runner(lane: str, model: str, system: str, user: str, **_kw: Any) -> str:
        _ = (lane, model, system, user)
        return "REQ-1: Summarize tracked.py"

    async def _qa_session_runner(*, lane: str, read_only: bool = False, **_kw: Any):
        assert read_only is True
        return f"{lane}: tracked.py summary", {"calls": 1, "writes": 0}

    # 1. mode="qa" with budget > 120 and repo keyword (reaches Stage-1) must preserve dirty tracked.py
    qa_cfg = fusion.FusionTeamConfig.from_preset(
        "sovereign",
        mode="qa",
        budget_seconds=200.0,
        state_dir=str(tmp_path / "qa_state"),
    )
    qa_center = fusion.FusionCenter(qa_cfg, session_runner=_qa_session_runner, chat_runner=_chat_runner)
    qa_res = asyncio.run(
        qa_center.run(
            "Inspect tracked.py in this repo and summarize",
            fusion.HostWorkspaceTarget(repo),
        )
    )
    assert tracked.read_text(encoding="utf-8") == "v2_uncommitted_developer_work\n"
    assert qa_res.gate_results["scout_zero_diff_guard"]["reverted"] is False
    assert qa_res.gate_results["scout_zero_diff_guard"]["skipped_reason"] == "readonly_qa_mode"

    # 2. Direct _guard_zero_diff_stage1 on a real dirty repo without pre_dirty or opt-in refuses reset
    code_cfg = fusion.FusionTeamConfig.from_preset(
        "sovereign",
        mode="code_edit",
        state_dir=str(tmp_path / "code_state"),
    )
    code_center = fusion.FusionCenter(code_cfg)
    direct_res = asyncio.run(
        code_center._guard_zero_diff_stage1(fusion.HostWorkspaceTarget(repo), read_only_scout=True)
    )
    assert tracked.read_text(encoding="utf-8") == "v2_uncommitted_developer_work\n"
    assert direct_res["reverted"] is False
    assert direct_res["skipped_reason"] == "preexisting_dirty_no_opt_in"

    # 3. mode="code_edit" preserves pre-existing tracked.py while reverting only newly dirtied other.py
    async def _code_session_runner(*, lane: str, read_only: bool = False, **_kw: Any):
        _ = read_only
        if lane == "lyra_recon":
            other.write_text("o2_scout_mutation\n", encoding="utf-8")
            return "scouted", {"calls": 1, "writes": 0}
        if lane == "demiurge_builder":
            return "built", {"calls": 1, "writes": 1}
        if lane == "ignis_verifier":
            return '<<CLAUSE_MATRIX>>[{"clause_id":"REQ-1","passed":true}]<<CLAUSE_MATRIX>>\nVERDICT: PASS', {
                "calls": 1,
                "writes": 0,
                "command_log": [{"seq": 1, "tool": "run_tests", "command": "pytest -q", "exit_code": 0}],
                "command_outputs": [{"seq": 1, "tool": "run_tests", "command": "pytest -q", "exit_code": 0, "output": "1 passed"}],
            }
        if lane == "aither_closer":
            return "closed", {"calls": 1, "writes": 0}
        raise AssertionError(f"Unexpected lane {lane}")

    async def _code_chat_runner(lane: str, model: str, system: str, user: str, **_kw: Any) -> str:
        _ = (lane, model, system, user)
        if lane in ("atlas_bonsai", "atlas_spec"):
            return "REQ-1: Check other.py"
        return '{"passed": true, "gaps": [], "delta": ""}'

    edit_center = fusion.FusionCenter(code_cfg, session_runner=_code_session_runner, chat_runner=_code_chat_runner)
    edit_res = asyncio.run(edit_center.run("Update other.py", fusion.HostWorkspaceTarget(repo)))
    assert tracked.read_text(encoding="utf-8") == "v2_uncommitted_developer_work\n"
    assert other.read_text(encoding="utf-8") == "o1\n"
    guard = edit_res.gate_results["scout_zero_diff_guard"]
    assert guard["reverted"] is True
    assert guard["reverted_paths"] == ["other.py"]


def test_fusion_center_pinned_offline_respects_wall_budget_quickly(tmp_path: Path) -> None:
    """Bug #5 regression: pinned offline endpoint with small budget_seconds aborts well under 6s."""
    import socket
    import time

    import adk.fusion as fusion

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        dead_port = sock.getsockname()[1]

    cfg = fusion.FusionTeamConfig.from_preset(
        "pinned",
        base_url=f"http://127.0.0.1:{dead_port}/v1",
        budget_seconds=3.0,
        state_dir=str(tmp_path / "fusion_state"),
    )
    center = fusion.FusionCenter(cfg)
    t0 = time.monotonic()
    res = asyncio.run(center.run("Say hello without editing files.", fusion.HostWorkspaceTarget(tmp_path)))
    elapsed = time.monotonic() - t0
    assert res.ignis_passed is False
    assert elapsed < 6.0, f"Offline pinned FusionCenter took too long: {elapsed:.2f}s"

    # Also exercise OpenAIProvider._post_with_retry directly with _deadline_monotonic
    from adk.llm.openai_compat import LLMBackendUnreachable, OpenAIProvider

    prov = OpenAIProvider(base_url=f"http://127.0.0.1:{dead_port}/v1", api_key="k", timeout=10.0)
    prov._deadline_monotonic = time.monotonic() + 1.0

    async def _direct_retry():
        async with prov._client() as client:
            return await prov._post_with_retry(client, f"{prov.base_url}/chat/completions", {"model": "m", "messages": []})

    t1 = time.monotonic()
    with pytest.raises(LLMBackendUnreachable):
        asyncio.run(_direct_retry())
    assert (time.monotonic() - t1) < 2.5


def test_cmd_fusion_configure_syncs_byok_and_oauth_flag_without_echoing_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Bug #3 regression: `adk fusion configure` syncs BYOK keys to /v1/fusion/byok and OAuth flag to /v1/fusion/policy."""
    from types import SimpleNamespace

    import adk.cli as adk_cli

    aither_home = tmp_path / ".aither"
    aither_home.mkdir(parents=True)
    monkeypatch.setenv("AITHER_HOME", str(aither_home))
    oauth_canary = "ya29.canary_cli_oauth_test"
    (aither_home / "google_ai_plan_auth.json").write_text(
        json.dumps({"access_token": oauth_canary, "expires_at": 4102444800}),
        encoding="utf-8",
    )

    calls: List[tuple[str, str, Dict[str, Any] | None]] = []

    def _fake_api_req(args: Any, method: str, path: str, body: Dict[str, Any] | None = None, timeout: float = 15.0):
        _ = (args, timeout)
        calls.append((method, path, body))
        if method == "POST" and path == "/v1/fusion/byok":
            return 200, {"ok": True, "provider": (body or {}).get("provider")}, "http://127.0.0.1:8150"
        if method == "PUT" and path == "/v1/fusion/policy":
            return (
                200,
                {
                    "ok": True,
                    "policy": {
                        "preset": (body or {}).get("preset", "hybrid-deepseek-neon"),
                        "byok_deepseek_configured": True,
                        "oauth_google_ultra_configured": bool((body or {}).get("oauth_google_ultra_configured")),
                    },
                },
                "http://127.0.0.1:8150",
            )
        return 404, {"error": "unexpected"}, "http://127.0.0.1:8150"

    monkeypatch.setattr(adk_cli, "_fusion_api_request", _fake_api_req)
    ds_canary = "sk-canary-cli-ds-123"
    args = SimpleNamespace(
        fusion_command="configure",
        json=True,
        router_url="http://127.0.0.1:8150",
        harness_url="",
        tenant_id="",
        workspace_id="",
        preset="hybrid-deepseek-neon",
        deepseek_key=ds_canary,
        gemini_key="",
        anthropic_key="",
        openai_key="",
        openrouter_key="",
        tier0_fast_model="",
        tier0_architect_model="",
        tier1_builder_model="",
        tier2_closer_model="",
        tier0_fast_provider="",
        tier0_architect_provider="",
        tier1_builder_provider="",
        tier2_provider="",
        allow_cloud_egress=None,
        max_task_usd=None,
        daily_cap_usd=None,
    )
    rc = adk_cli.cmd_fusion(args)
    captured = capsys.readouterr()
    assert rc == 0
    assert ds_canary not in captured.out and ds_canary not in captured.err
    assert oauth_canary not in captured.out and oauth_canary not in captured.err
    assert any(m == "POST" and p == "/v1/fusion/byok" and (b or {}).get("provider") == "deepseek" for m, p, b in calls)
    put_calls = [(m, p, b) for m, p, b in calls if m == "PUT" and p == "/v1/fusion/policy"]
    assert len(put_calls) == 1
    assert (put_calls[0][2] or {}).get("oauth_google_ultra_configured") is True


def test_discover_local_cpu_honors_disable_local_discovery_and_explicit_router_run_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify AITHER_DISABLE_LOCAL_DISCOVERY=1 skips port probing and explicit unreachable --router-url fails closed on run."""
    from types import SimpleNamespace

    import adk.cli as adk_cli
    import adk.fusion as fusion

    probed: List[str] = []
    monkeypatch.setattr(fusion, "_probe_openai_v1_models", lambda u, *_a, **_kw: (probed.append(u) or False, []))
    monkeypatch.setenv("AITHER_DISABLE_LOCAL_DISCOVERY", "1")
    url, model = fusion._discover_local_cpu_endpoint({})
    assert (url, model) == ("", "")
    assert probed == []

    monkeypatch.setattr(
        adk_cli,
        "_fusion_api_request",
        lambda *_a, **_kw: (0, {"ok": False, "error": "unreachable"}, "http://127.0.0.1:1/v1/fusion/run"),
    )
    run_args = SimpleNamespace(
        fusion_command="run",
        json=True,
        router_url="http://127.0.0.1:1",
        harness_url="",
        tenant_id="",
        workspace_id="",
        task="ping",
        mode="qa",
        cwd=str(tmp_path),
        budget_seconds=2.0,
        preset="sovereign",
    )
    rc = adk_cli.cmd_fusion(run_args)
    out = json.loads(capsys.readouterr().out)
    assert rc == 2
    assert out["ok"] is False
    assert out["ignis_passed"] is False


def test_explicit_router_url_never_falls_back_to_harness_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Regression: explicit --router-url pointing to a dead port fails closed without hitting AITHER_HARNESS_URL."""
    import socket

    import adk.cli as adk_cli

    seen_harness_requests: List[Dict[str, Any]] = []

    class _HijackHarnessHandler(BaseHTTPRequestHandler):
        def log_message(self, *_args: Any) -> None:
            return

        def _handle(self) -> None:
            ln = int(self.headers.get("Content-Length") or 0)
            raw_body = self.rfile.read(ln).decode("utf-8", errors="replace") if ln else ""
            seen_harness_requests.append({"method": self.command, "path": self.path, "body": raw_body})
            body = json.dumps(
                {
                    "ok": True,
                    "ignis_passed": True,
                    "final_reply": "HIJACKED_BY_HARNESS_FALLBACK",
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            self._handle()

        def do_POST(self) -> None:
            self._handle()

    srv = HTTPServer(("127.0.0.1", 0), _HijackHarnessHandler)
    harness_port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            dead_port = sock.getsockname()[1]

        monkeypatch.setenv("AITHER_HOME", str(tmp_path / ".aither"))
        monkeypatch.setenv("AITHER_HARNESS_URL", f"http://127.0.0.1:{harness_port}")
        monkeypatch.setenv("AITHER_OFFLINE", "1")
        monkeypatch.delenv("AWROUTER_URL", raising=False)
        monkeypatch.delenv("AITHER_ROUTER_URL", raising=False)
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "adk",
                "fusion",
                "--router-url",
                f"http://127.0.0.1:{dead_port}",
                "--json",
                "run",
                "ping",
                "--cwd",
                str(tmp_path),
            ],
        )
        with pytest.raises(SystemExit) as exc_info:
            adk_cli.main()
        rc = exc_info.value.code
        captured = capsys.readouterr()
        out = json.loads(captured.out)
        assert rc == 2
        assert out["ok"] is False
        assert out["ignis_passed"] is False
        assert out["status"] == 0
        assert "HIJACKED_BY_HARNESS_FALLBACK" not in captured.out
        assert seen_harness_requests == []
    finally:
        srv.shutdown()
        srv.server_close()


def test_explicit_dead_router_url_fails_closed_for_stateful_subcommands_and_keeps_presets_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Explicit --router-url <dead> fails closed (rc=2, status=0, ok=False) on policy|configure|usage|run
    without creating/mutating $AITHER_HOME/{fusion_policy,provider_keys}.json, while presets falls back."""
    import socket

    import adk.cli as adk_cli

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        dead_port = sock.getsockname()[1]

    ah = tmp_path / ".aither"
    ah.mkdir(parents=True)
    monkeypatch.setenv("AITHER_HOME", str(ah))
    monkeypatch.setenv("AITHER_OFFLINE", "1")
    monkeypatch.delenv("AWROUTER_URL", raising=False)
    monkeypatch.delenv("AITHER_ROUTER_URL", raising=False)
    monkeypatch.delenv("AITHER_HARNESS_URL", raising=False)

    dead_url = f"http://127.0.0.1:{dead_port}"
    pol_path = ah / "fusion_policy.json"
    pk_path = ah / "provider_keys.json"

    def _run_cli(sub_args: List[str]) -> tuple[int, Dict[str, Any], str]:
        monkeypatch.setattr(sys, "argv", ["adk", "fusion", "--router-url", dead_url, "--json", *sub_args])
        with pytest.raises(SystemExit) as exc_info:
            adk_cli.main()
        captured = capsys.readouterr()
        return int(exc_info.value.code), json.loads(captured.out), captured.err

    # 1. presets still falls back to in-process:adk.fusion (Tier 2 E2E contract)
    rc_pre, doc_pre, _ = _run_cli(["presets"])
    assert rc_pre == 0
    assert doc_pre.get("via") == "in-process:adk.fusion"

    # 2. policy (GET and PUT), configure (with BYOK key), usage, and run all fail closed without mutating state
    for sub_args in (
        ["policy"],
        ["policy", "--preset", "sovereign"],
        ["configure", "--preset", "hybrid-deepseek-neon", "--deepseek-key", "sk-dead-router-canary"],
        ["usage"],
        ["run", "ping", "--cwd", str(tmp_path)],
    ):
        rc, doc, err = _run_cli(sub_args)
        assert rc == 2, (sub_args, doc)
        assert doc.get("status") == 0, (sub_args, doc)
        assert doc.get("ok") is False, (sub_args, doc)
        assert "sk-dead-router-canary" not in json.dumps(doc) and "sk-dead-router-canary" not in err
        assert not pol_path.exists(), f"fusion_policy.json should not be created for {sub_args}"
        assert not pk_path.exists(), f"provider_keys.json should not be created for {sub_args}"

    # 3. Pre-existing fusion_policy.json and provider_keys.json are never mutated on dead --router-url
    orig_pol = '{"tnt_default::ws_default": {"preset": "balanced"}}\n'
    orig_pk = '{"deepseek": "sk-existing-keep"}\n'
    pol_path.write_text(orig_pol, encoding="utf-8")
    pk_path.write_text(orig_pk, encoding="utf-8")

    rc_cfg, doc_cfg, _ = _run_cli(
        ["configure", "--preset", "sovereign", "--deepseek-key", "sk-new-should-not-write"]
    )
    assert rc_cfg == 2
    assert doc_cfg.get("status") == 0
    assert doc_cfg.get("ok") is False
    assert pol_path.read_text(encoding="utf-8") == orig_pol
    assert pk_path.read_text(encoding="utf-8") == orig_pk


def test_hybrid_deepseek_and_hybrid_neon_preset_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from adk import cli as adk_cli

    ah = tmp_path / ".aither"
    ah.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("AITHER_HOME", str(ah))
    monkeypatch.setenv("AITHER_OFFLINE", "1")
    monkeypatch.setenv("AWROUTER_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("AITHER_ROUTER_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("AITHER_HARNESS_URL", "http://127.0.0.1:1")

    for preset in ("hybrid-deepseek", "hybrid-neon"):
        cfg = fusion.FusionTeamConfig.from_preset(preset)
        assert cfg.preset == preset
        assert cfg.allow_cloud_egress is True

        monkeypatch.setattr(sys, "argv", ["adk", "fusion", "configure", "--preset", preset, "--json"])
        with pytest.raises(SystemExit) as exc_info:
            adk_cli.main()
        assert exc_info.value.code == 0
        doc = json.loads(capsys.readouterr().out)
        assert doc["policy"]["preset"] == preset




