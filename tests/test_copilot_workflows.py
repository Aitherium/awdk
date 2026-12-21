"""Comprehensive unit & CLI tests for ``adk.copilot_workflows`` and ``adk copilot``."""

from __future__ import annotations

import io
import json
import os
import sys
import time
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any

import pytest

from adk import (
    CopilotWorkflowRuntime,
    CopilotWorkflowSpec,
    WorkflowEntitlementError,
    WorkflowNotFoundError,
    cli as adk_cli,
    copilot_workflows as cw,
    default_stack as ds,
)


def _run_adk_cli(monkeypatch: pytest.MonkeyPatch, argv: list[str]) -> tuple[int, str, str]:
    monkeypatch.setattr(sys, "argv", ["adk", *argv])
    out = io.StringIO()
    err = io.StringIO()
    code = 0
    with redirect_stdout(out), redirect_stderr(err):
        try:
            adk_cli.main()
        except SystemExit as exc:
            code = int(exc.code) if isinstance(exc.code, int) else (1 if exc.code else 0)
    return code, out.getvalue(), err.getvalue()


# ── 1. Canonical Schema & Default Free Coding Mode ──────────────────────────


def test_canonical_five_workflow_specs_match_contract():
    ids = [s.id for s in cw.BUILTIN_WORKFLOW_SPECS]
    assert ids == [
        "coding",
        "deep-research",
        "business-ops",
        "creative-studio",
        "security-soc",
    ]

    expected_skus = {
        "coding": ("free", "opencopilot_coding_free", "balanced", "code_edit", "aithercore/coding", "code_review.anb"),
        "deep-research": ("pro", "copilot_plugin_deep_research", "balanced", "qa", "aithercore/aitheros", "deep_research_report.anb"),
        "business-ops": ("pro", "copilot_plugin_business_ops", "balanced", "business_ops", "aithercore/business-ops", "business_ops_brief.anb"),
        "creative-studio": ("pro", "copilot_plugin_creative_studio", "balanced", "creative", "aithercore/multimedia", "auto_video_marketing.anb"),
        "security-soc": ("enterprise", "copilot_plugin_security_soc", "max", "security_soc", "aithercore/engineering", "security_audit.anb"),
    }
    canonical_keys = {
        "id", "version", "name", "tagline", "description", "category", "task_domain",
        "tier", "is_default", "shop_sku", "bundle_skus", "entitlement_key", "price_label",
        "upgrade_url", "runtime_stack", "default_model", "agents", "fusion_preset",
        "fusion_mode", "lora_cartridge", "required_packs", "notebook_template",
        "anb_output_type", "highlights", "cli_use_cmd", "awsh_cmd",
    }

    for spec in cw.BUILTIN_WORKFLOW_SPECS:
        d = spec.to_dict()
        assert set(d.keys()) == canonical_keys
        tier, sku, preset, mode, lora, nb = expected_skus[spec.id]
        assert spec.tier == tier
        assert spec.shop_sku == sku
        assert spec.fusion_preset == preset
        assert spec.fusion_mode == mode
        assert spec.lora_cartridge == lora
        assert spec.notebook_template == nb
        assert spec.runtime_stack == "Aither + OpenCopilot + awsh + awdk"
        assert spec.default_model == "AitherCore-14B-Spine-v2.1"
        assert spec.entitlement_key == f"copilot.workflow.{spec.id}"
        assert spec.cli_use_cmd == f"adk copilot use {spec.id}"
        assert spec.awsh_cmd == f"awsh --workflow {spec.id}"
        assert all(a == a.lower() for a in spec.agents)
        if spec.id == "coding":
            assert spec.is_default is True
            assert spec.bundle_skus == ()
            assert spec.upgrade_url == ""
            assert spec.price_label == "$0 · Free Default"
            assert list(spec.agents) == ["aither", "demiurge", "ignis"]
            assert list(spec.required_packs) == ["codegraph", "prospector", "headroom", "awgit"]
        else:
            assert spec.is_default is False
            assert list(spec.bundle_skus) == ["copilot_all_access_pass"]
            assert spec.upgrade_url == f"https://shop.aitherium.com/shop/{sku}"


def test_default_free_coding_always_unlocked_zero_setup(tmp_path: Path):
    rt = CopilotWorkflowRuntime(aither_home=tmp_path, include_repo_manifests=False)
    assert rt.active_workflow_id() == "coding"

    resolved = rt.resolve()
    assert resolved.workflow.id == "coding"
    assert resolved.workflow.tier == "free"
    assert resolved.entitlement.entitled is True
    assert resolved.entitlement.source == "free_default"
    assert resolved.installed is True

    rc = resolved.to_runtime_config()
    assert rc["stack"] == "Aither + OpenCopilot + awsh + awdk"
    assert rc["fusion_engine"] == "aither-fusion"
    assert rc["fusion_preset"] == "balanced"
    assert rc["fusion_mode"] == "code_edit"
    assert rc["default_model"] == "AitherCore-14B-Spine-v2.1"
    assert rc["lora_cartridge"] == "aithercore/coding"
    assert rc["agents"] == ["aither", "demiurge", "ignis"]
    assert rc["required_packs"] == ["codegraph", "prospector", "headroom", "awgit"]
    assert rc["notebook_template"] == "code_review.anb"

    env = resolved.to_env()
    assert env["AITHER_COPILOT_RUNTIME_STACK"] == "Aither + OpenCopilot + awsh + awdk"
    assert env["AITHER_COPILOT_WORKFLOW"] == "coding"
    assert env["AITHER_FUSION_ENGINE"] == "aither-fusion"
    assert env["AITHER_FUSION_PRESET"] == "balanced"
    assert env["AITHER_FUSION_MODE"] == "code_edit"
    assert env["AITHER_DEFAULT_MODEL"] == "AitherCore-14B-Spine-v2.1"
    assert env["AITHER_LORA_CARTRIDGE"] == "aithercore/coding"


# ── 2. Plugin Discovery, Custom Manifests & Install ─────────────────────────


def test_plugin_install_from_catalog_and_custom_manifest(tmp_path: Path):
    rt = CopilotWorkflowRuntime(aither_home=tmp_path, include_repo_manifests=False)

    # Initially only free coding is installed; paid plugins are discoverable in catalog
    shelf_before = rt.list_workflows_payload()
    by_id_before = {w["id"]: w for w in shelf_before["workflows"]}
    assert by_id_before["coding"]["installed"] is True
    assert by_id_before["coding"]["entitled"] is True
    assert by_id_before["deep-research"]["installed"] is False
    assert by_id_before["deep-research"]["entitled"] is False

    # Install deep-research from catalog
    res = rt.install("deep-research")
    assert res["ok"] is True
    assert res["installed"] is True
    assert res["workflow_id"] == "deep-research"
    assert res["entitled"] is False
    assert "copilot_plugin_deep_research" in (res["upgrade_hint"] or "")
    assert Path(res["manifest_path"]).is_file()

    # Install custom local manifest (also testing defensive alias parsing)
    custom_manifest = tmp_path / "legal-desk.workflow.json"
    custom_manifest.write_text(
        json.dumps(
            {
                "id": "legal-desk",
                "name": "Legal Desk",
                "tagline": "Statutory analysis and citation audits",
                "category": "legal",
                "task_domain": "Legal Engineering",
                "tier": "pro",
                "shop_sku": "copilot_plugin_legal_desk",
                "agents": ["Vera", "Lyra", "Aither"],
                "base_model": "AitherCore-14B-Spine-v2.1",
                "lora_cartridge": "aithercore/aitheros",
                "fusion_preset": "balanced",
                "fusion_mode": "qa",
                "required_packs": ["deep-research"],
                "notebook_template": "legal_memo.anb",
                "anb_output_type": "Cited Legal Memo (.anb)",
                "cli_command": "adk copilot use legal-desk",
                "domain_shift_highlights": ["Audits statutory citations deterministically"],
            }
        ),
        encoding="utf-8",
    )
    res_custom = rt.install(str(custom_manifest))
    assert res_custom["ok"] is True
    assert res_custom["workflow_id"] == "legal-desk"

    shelf_installed = rt.list_workflows_payload(installed_only=True)
    installed_ids = [w["id"] for w in shelf_installed["workflows"]]
    assert set(installed_ids) == {"coding", "deep-research", "legal-desk"}
    legal = next(w for w in shelf_installed["workflows"] if w["id"] == "legal-desk")
    assert legal["agents"] == ["vera", "lyra", "aither"]
    assert legal["default_model"] == "AitherCore-14B-Spine-v2.1"
    assert legal["cli_use_cmd"] == "adk copilot use legal-desk"
    assert legal["highlights"] == ["Audits statutory citations deterministically"]


def test_spec_validation_rejects_invalid_inputs():
    with pytest.raises(ValueError, match="Invalid workflow id"):
        CopilotWorkflowSpec.from_dict({"id": "Bad Space!", "agents": ["aither"], "lora_cartridge": "aithercore/coding"})
    with pytest.raises(ValueError, match="invalid tier"):
        CopilotWorkflowSpec.from_dict({"id": "custom", "tier": "platinum", "agents": ["aither"], "lora_cartridge": "aithercore/coding"})
    with pytest.raises(ValueError, match="invalid fusion_preset"):
        CopilotWorkflowSpec.from_dict({"id": "custom", "fusion_preset": "turbo", "agents": ["aither"], "lora_cartridge": "aithercore/coding"})
    with pytest.raises(ValueError, match="at least one agent"):
        CopilotWorkflowSpec.from_dict({"id": "custom", "agents": [], "lora_cartridge": "aithercore/coding"})


# ── 3. Fusion + LoRA Cartridge + Pack Resolution ────────────────────────────


def test_lora_cartridge_and_pack_resolution(tmp_path: Path):
    cart_dir = tmp_path / "cartridges"
    cart_dir.mkdir()
    coding_gguf = cart_dir / "AitherCore-14B-Coding-LoRA.gguf"
    coding_gguf.write_bytes(b"GGUF-CODING-TEST")

    user_pack = tmp_path / "packs" / "codegraph"
    user_pack.mkdir(parents=True)

    rt = CopilotWorkflowRuntime(
        aither_home=tmp_path,
        include_repo_manifests=False,
        cartridge_dir=cart_dir,
    )
    resolved = rt.resolve("coding")
    rc = resolved.to_runtime_config()

    assert rc["lora_cartridge"] == "aithercore/coding"
    assert rc["lora_cartridge_info"]["id"] == "coding"
    assert rc["lora_cartridge_info"]["alias"] == "aithercore/coding"
    assert rc["lora_cartridge_info"]["file"] == "AitherCore-14B-Coding-LoRA.gguf"
    assert rc["lora_cartridge_info"]["installed"] is True

    pack_map = {p["id"]: p for p in rc["pack_status"]}
    assert set(pack_map.keys()) == {"codegraph", "prospector", "headroom", "awgit"}
    assert pack_map["codegraph"]["installed"] is True
    assert pack_map["codegraph"]["source"] == "user_packs"


# ── 4. Fail-Closed Entitlement Gating & Unlocked Activation ─────────────────


def test_fail_closed_gating_on_unentitled_paid_workflows(tmp_path: Path):
    rt = CopilotWorkflowRuntime(aither_home=tmp_path, include_repo_manifests=False)

    for paid_id, expected_sku in (
        ("deep-research", "copilot_plugin_deep_research"),
        ("business-ops", "copilot_plugin_business_ops"),
        ("creative-studio", "copilot_plugin_creative_studio"),
        ("security-soc", "copilot_plugin_security_soc"),
    ):
        with pytest.raises(WorkflowEntitlementError) as exc_info:
            rt.use(paid_id)
        err = exc_info.value
        assert err.payload["ok"] is False
        assert err.payload["error"] == "workflow_entitlement_required"
        assert err.payload["workflow_id"] == paid_id
        assert err.payload["shop_sku"] == expected_sku
        assert err.payload["bundle_skus"] == ["copilot_all_access_pass"]
        assert err.payload["all_access_sku"] == "copilot_all_access_pass"
        assert err.payload["all_access_url"] == "https://shop.aitherium.com/shop/copilot_all_access_pass"
        assert err.payload["upgrade_url"] == f"https://shop.aitherium.com/shop/{expected_sku}"
        assert err.payload["cli_use_cmd"] == f"adk copilot use {paid_id}"
        assert len(err.payload["highlights"]) >= 1

    # Persisted active workflow must remain untouched (coding)
    assert not cw.state_file_path(tmp_path).exists()
    assert rt.active_workflow_id() == "coding"


def test_entitlements_file_unlocks_and_expired_or_revoked_fails_closed(tmp_path: Path):
    ent_path = tmp_path / "entitlements.json"
    now = 1_800_000_000.0

    # 1. Valid SKU unlock for deep-research
    ent_path.write_text(
        json.dumps(
            {
                "account_id": "acct_demo",
                "expires_at": now + 3600,
                "skus": ["copilot_plugin_deep_research"],
            }
        ),
        encoding="utf-8",
    )
    rt = CopilotWorkflowRuntime(aither_home=tmp_path, include_repo_manifests=False)
    resolved = rt.use("deep-research", now=now)
    assert resolved.workflow.id == "deep-research"
    assert resolved.entitlement.entitled is True
    assert resolved.entitlement.source == "entitlements_file"
    assert resolved.workflow.lora_cartridge == "aithercore/aitheros"
    assert resolved.workflow.fusion_mode == "qa"
    assert list(resolved.workflow.agents) == ["lyra", "vera", "aither"]
    assert rt.active_workflow_id(now=now) == "deep-research"

    # Still locked for security-soc (not in entitlements)
    with pytest.raises(WorkflowEntitlementError):
        rt.use("security-soc", now=now)

    # 2. Expired entitlements fail closed and active_workflow_id falls back to coding!
    assert rt.active_workflow_id(now=now + 7200) == "coding"
    with pytest.raises(WorkflowEntitlementError):
        rt.use("deep-research", now=now + 7200)

    # 3. Revoked entitlements fail closed
    ent_path.write_text(
        json.dumps({"revoked": True, "skus": ["copilot_all_access_pass"]}),
        encoding="utf-8",
    )
    with pytest.raises(WorkflowEntitlementError):
        rt.use("deep-research", now=now)

    # 4. All-access pass or uprizeos_enterprise unlocks all 4 paid plugins
    for bundle in ("copilot_all_access_pass", "uprizeos_enterprise"):
        ent_path.write_text(json.dumps({"skus": [bundle]}), encoding="utf-8")
        res_soc = rt.use("security-soc", now=now)
        assert res_soc.workflow.id == "security-soc"
        assert res_soc.workflow.fusion_preset == "max"
        assert res_soc.workflow.fusion_mode == "security_soc"
        assert res_soc.workflow.lora_cartridge == "aithercore/engineering"

    # 5. Capability wildcard copilot.workflow.* and *_onetime SKU unlock
    ent_path.write_text(json.dumps({"capabilities": ["copilot.workflow.*"]}), encoding="utf-8")
    res_biz = rt.use("business-ops", now=now)
    assert res_biz.workflow.id == "business-ops"

    ent_path.write_text(json.dumps({"skus": ["copilot_plugin_deep_research_onetime"]}), encoding="utf-8")
    res_dr_ot = rt.use("deep-research", now=now)
    assert res_dr_ot.workflow.id == "deep-research"


def test_aionyn_token_verification_signed_vs_forged_and_expired(tmp_path: Path):
    secret = "test-aionyn-signing-secret"
    now = 1_800_000_000.0

    # Valid signed token unlocks deep-research
    good_tok = cw.encode_aionyn_token(
        {"sub": "user_42", "exp": now + 600, "entitlements": ["copilot.workflow.deep-research"]},
        secret=secret,
    )
    rt = CopilotWorkflowRuntime(
        aither_home=tmp_path,
        include_repo_manifests=False,
        aionyn_token=good_tok,
        aionyn_secret=secret,
    )
    resolved = rt.use("deep-research", now=now)
    assert resolved.entitlement.entitled is True
    assert resolved.entitlement.source == "aionyn_token"

    # Wrong secret -> fail closed
    rt_bad_sig = CopilotWorkflowRuntime(
        aither_home=tmp_path,
        include_repo_manifests=False,
        aionyn_token=good_tok,
        aionyn_secret="wrong-secret",
    )
    with pytest.raises(WorkflowEntitlementError):
        rt_bad_sig.use("deep-research", now=now)

    # Expired token -> fail closed
    expired_tok = cw.encode_aionyn_token(
        {"sub": "user_42", "exp": now - 10, "skus": ["copilot_all_access_pass"]},
        secret=secret,
    )
    rt_expired = CopilotWorkflowRuntime(
        aither_home=tmp_path,
        include_repo_manifests=False,
        aionyn_token=expired_tok,
        aionyn_secret=secret,
    )
    with pytest.raises(WorkflowEntitlementError):
        rt_expired.use("deep-research", now=now)

    # Unsigned alg=none token -> fail closed
    header_none = cw._b64url_encode(b'{"alg":"none","typ":"JWT"}')
    payload_none = cw._b64url_encode(b'{"skus":["copilot_all_access_pass"]}')
    forged_none = f"{header_none}.{payload_none}.fakesig"
    rt_none = CopilotWorkflowRuntime(
        aither_home=tmp_path,
        include_repo_manifests=False,
        aionyn_token=forged_none,
        aionyn_secret=secret,
    )
    with pytest.raises(WorkflowEntitlementError):
        rt_none.use("deep-research", now=now)


def test_unknown_workflow_raises_not_found(tmp_path: Path):
    rt = CopilotWorkflowRuntime(aither_home=tmp_path, include_repo_manifests=False)
    with pytest.raises(WorkflowNotFoundError):
        rt.use("does-not-exist")


# ── 5. End-to-End `adk copilot` CLI & `adk.default_stack.awsh_main` Tests ──


def test_adk_copilot_cli_status_workflows_install_and_use(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("AITHER_HOME", str(tmp_path))
    monkeypatch.delenv("AITHER_AIONYN_TOKEN", raising=False)
    monkeypatch.delenv("AITHER_ENTITLEMENTS_PATH", raising=False)

    # 1. adk copilot status --json -> free default coding
    code, out, err = _run_adk_cli(monkeypatch, ["copilot", "status", "--json"])
    assert code == 0, err
    status_data = json.loads(out)
    assert status_data["ok"] is True
    assert status_data["active_workflow_id"] == "coding"
    assert status_data["default_runtime"] == {
        "stack": "Aither + OpenCopilot + awsh + awdk",
        "fusion_engine": "aither-fusion",
        "default_model": "AitherCore-14B-Spine-v2.1",
        "default_workflow_id": "coding",
    }
    assert status_data["runtime_config"]["lora_cartridge"] == "aithercore/coding"

    # 2. adk copilot workflows --json -> full 5-workflow shelf matching GET /v1/copilot/workflows
    code, out, err = _run_adk_cli(monkeypatch, ["copilot", "workflows", "--json"])
    assert code == 0, err
    wf_data = json.loads(out)
    assert wf_data["ok"] is True
    assert wf_data["active_workflow_id"] == "coding"
    assert wf_data["all_access_sku"] == "copilot_all_access_pass"
    assert wf_data["all_access_url"] == "https://shop.aitherium.com/shop/copilot_all_access_pass"
    assert [w["id"] for w in wf_data["workflows"]] == [
        "coding", "deep-research", "business-ops", "creative-studio", "security-soc",
    ]

    # 3. adk copilot install deep-research --json
    code, out, err = _run_adk_cli(monkeypatch, ["copilot", "install", "deep-research", "--json"])
    assert code == 0, err
    ins_data = json.loads(out)
    assert ins_data["ok"] is True and ins_data["installed"] is True and ins_data["entitled"] is False

    # 4. adk copilot use deep-research --json -> FAIL CLOSED (exit 2 + flat 402 JSON)
    code, out, err = _run_adk_cli(monkeypatch, ["copilot", "use", "deep-research", "--json"])
    assert code == 2
    locked = json.loads(out)
    assert locked["ok"] is False
    assert locked["error"] == "workflow_entitlement_required"
    assert locked["shop_sku"] == "copilot_plugin_deep_research"
    assert locked["upgrade_url"] == "https://shop.aitherium.com/shop/copilot_plugin_deep_research"

    # 5. Grant entitlement -> adk copilot use deep-research --json -> UNLOCKED (exit 0)
    (tmp_path / "entitlements.json").write_text(
        json.dumps({"skus": ["copilot_plugin_deep_research"]}),
        encoding="utf-8",
    )
    code, out, err = _run_adk_cli(monkeypatch, ["copilot", "use", "deep-research", "--json"])
    assert code == 0, err
    activated = json.loads(out)
    assert activated["ok"] is True
    assert activated["activated"] is True
    assert activated["workflow_id"] == "deep-research"
    assert activated["runtime_config"]["fusion_mode"] == "qa"
    assert activated["runtime_config"]["lora_cartridge"] == "aithercore/aitheros"
    assert activated["runtime_config"]["agents"] == ["lyra", "vera", "aither"]

    # 6. Switch back to free coding
    code, out, err = _run_adk_cli(monkeypatch, ["copilot", "use", "coding", "--json"])
    assert code == 0, err
    assert json.loads(out)["workflow_id"] == "coding"


def test_adk_fusion_run_respects_workflow_gating_and_routing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("AITHER_HOME", str(tmp_path))
    monkeypatch.delenv("AITHER_AIONYN_TOKEN", raising=False)
    captured: list[tuple[str, str, Any]] = []

    def fake_api(args, method, path, body=None, timeout=15.0):
        captured.append((method, path, body))
        return 200, {"ok": True, "ignis_passed": True, "preset": body["preset"], "mode": body["mode"]}, "http://127.0.0.1:8150"

    monkeypatch.setattr(adk_cli, "_fusion_api_request", fake_api)

    # Unentitled paid workflow fails closed BEFORE hitting router API
    code, out, _err = _run_adk_cli(
        monkeypatch, ["fusion", "run", "Research quantum kernels", "--workflow", "deep-research", "--json"]
    )
    assert code == 2
    assert json.loads(out)["error"] == "workflow_entitlement_required"
    assert captured == []

    # Default coding workflow routes cleanly with balanced/code_edit + aithercore/coding
    code, _out, err = _run_adk_cli(monkeypatch, ["fusion", "run", "Fix parser bug", "--json"])
    assert code == 0, err
    assert len(captured) == 1
    body = captured[0][2]
    assert body["workflow_id"] == "coding"
    assert body["preset"] == "balanced"
    assert body["mode"] == "code_edit"
    assert body["default_model"] == "AitherCore-14B-Spine-v2.1"
    assert body["lora_cartridge"] == "aithercore/coding"
    assert body["agents"] == ["aither", "demiurge", "ignis"]


def test_default_stack_awsh_main_workflow_default_and_gating(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("AITHER_HOME", str(tmp_path))
    monkeypatch.delenv("AITHER_AIONYN_TOKEN", raising=False)
    for k in (
        "AITHER_COPILOT_WORKFLOW", "AITHER_FUSION_ENGINE", "AITHER_FUSION_PRESET",
        "AITHER_LORA_CARTRIDGE", "AITHER_COPILOT_RUNTIME_STACK", "AITHER_FUSION_MODE",
        "AITHER_DEFAULT_MODEL", "AITHER_COPILOT_AGENTS", "AITHER_COPILOT_PACKS",
        "AITHER_NOTEBOOK_TEMPLATE",
    ):
        monkeypatch.setitem(os.environ, k, "")
        monkeypatch.delenv(k, raising=False)

    launched: list[Any] = []
    rc = ds.awsh_main(
        ["--no-auto-start"],
        ensure_daemon_fn=lambda **_kw: {"up": True, "action": "already-up", "base_url": ds.AWSH_DAEMON_URL},
        probe_inference_fn=lambda: [],
        launch_tui_fn=lambda argv, active_inference=None: launched.append((argv, dict(os.environ))) or 0,
    )
    assert rc == 0
    assert len(launched) == 1
    assert launched[0][1]["AITHER_COPILOT_WORKFLOW"] == "coding"
    assert launched[0][1]["AITHER_FUSION_ENGINE"] == "aither-fusion"
    assert launched[0][1]["AITHER_LORA_CARTRIDGE"] == "aithercore/coding"

    # Locked paid workflow fails closed without launching TUI
    launched.clear()
    err = io.StringIO()
    with redirect_stderr(err):
        rc_locked = ds.awsh_main(
            ["--no-auto-start", "--workflow", "deep-research"],
            ensure_daemon_fn=lambda **_kw: {"up": True, "action": "already-up", "base_url": ds.AWSH_DAEMON_URL},
            probe_inference_fn=lambda: [],
            launch_tui_fn=lambda argv, active_inference=None: launched.append(argv) or 0,
        )
    assert rc_locked == 2
    assert launched == []
    assert "copilot_plugin_deep_research" in err.getvalue()

    # Entitled paid workflow unlocks and exports deep-research env
    (tmp_path / "entitlements.json").write_text(
        json.dumps({"skus": ["copilot_plugin_deep_research"]}),
        encoding="utf-8",
    )
    rc_ok = ds.awsh_main(
        ["--no-auto-start", "--workflow", "deep-research"],
        ensure_daemon_fn=lambda **_kw: {"up": True, "action": "already-up", "base_url": ds.AWSH_DAEMON_URL},
        probe_inference_fn=lambda: [],
        launch_tui_fn=lambda argv, active_inference=None: launched.append((argv, dict(os.environ))) or 0,
    )
    assert rc_ok == 0
    assert len(launched) == 1
    assert launched[0][1]["AITHER_COPILOT_WORKFLOW"] == "deep-research"
    assert launched[0][1]["AITHER_FUSION_MODE"] == "qa"
    assert launched[0][1]["AITHER_LORA_CARTRIDGE"] == "aithercore/aitheros"
