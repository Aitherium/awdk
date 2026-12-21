"""Tests verifying awzeal (AWZ) + aitherzeal-35b defaults in awdk & fusion-coding v1.1.0 pack."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from adk import local_inference, setup, setup_cli
from adk.llm import onboarding


def test_local_inference_defaults_to_awzeal_and_aitherzeal_35b() -> None:
    assert local_inference.DEFAULT_LOCAL_RUNTIME == "awzeal"
    assert local_inference.DEFAULT_AWZEAL_PORT == 8126
    assert local_inference.DEFAULT_AWZEAL_MODEL == "aitherzeal-35b"
    assert local_inference.DEFAULT_AWZEAL_GGUF == "AitherZeal-35B-v2-PTQ1_0-MoTE.gguf"
    assert local_inference.SELFHOST_PORTS[:4] == (8126, 8124, 8125, 8098)


def test_onboarding_and_setup_cli_prioritize_awzeal() -> None:
    assert "awzeal" in onboarding.PROVIDER_GUIDES
    assert "awz" in onboarding.PROVIDER_GUIDES["awzeal"]["aliases"]
    assert setup_cli.TIER_ALIASES["local"] == "awzeal"
    assert setup_cli.TIER_ALIASES["awz"] == "awzeal"
    assert setup_cli.TIER_ALIASES["awzeal"] == "awzeal"
    assert setup_cli.TIER_ALIASES["llamacpp"] == "llamacpp"
    info = setup.SystemInfo()
    assert hasattr(info, "awzeal_running")
    assert hasattr(setup.SetupReport(), "awzeal_ready")


def test_fusion_coding_v110_pack_exposes_all_seven_tools() -> None:
    pack_init = Path(__file__).resolve().parents[2] / "awpack" / "packs" / "fusion-coding" / "__init__.py"
    if not pack_init.is_file():
        pytest.skip("monorepo awpack/packs/fusion-coding absent in standalone awdk")
    spec = importlib.util.spec_from_file_location("fusion_coding_pack_test_mod", pack_init)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    names = [fn.__name__ for fn in mod.TOOLS]
    for expected in (
        "fusion_coding_run",
        "fusion_coding_policy",
        "fusion_coding_usage",
        "fusion_coding_deliver",
        "fusion_coding_awzeal_status",
        "fusion_coding_autoscale",
        "fusion_coding_subworld",
    ):
        assert expected in names
