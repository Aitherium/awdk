"""Tests for M2: virtual `aither-fusion*` routing, sovereign isolation, no 4B auto-downgrade, and usage order."""

from __future__ import annotations

import asyncio
import json
import sys
import urllib.request
from pathlib import Path
from typing import Any

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_AWDK = _ROOT / "awdk"
_AITHEROS = _ROOT / "AitherOS"
for _p in (_AWDK, _AITHEROS):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from adk.harnesses.local_bridge import (  # noqa: E402
    BridgeRuntime,
    UpstreamSpec,
    create_server,
    default_upstreams,
    resolve_candidates,
    resolve_target,
)


def _bridge_upstreams() -> list[UpstreamSpec]:
    return [
        UpstreamSpec(
            name="aitherzeal-35b-5090",
            base_url="http://127.0.0.1:8126",
            default_model="aitherzeal-35b",
            aliases=("aitherzeal-35b", "aither-fusion", "aither-fusion-balanced", "aither-fusion-standard", "aither-fusion-sovereign"),
            context_window=131072,
            priority=1,
        ),
        UpstreamSpec(
            name="aitherbits4b",
            base_url="http://127.0.0.1:8097",
            default_model="aitherbits-4b-v2",
            aliases=("aitherbits-4b-v2", "aither-fusion-fast", "bonsai-4b"),
            context_window=32768,
            priority=5,
        ),
        UpstreamSpec(
            name="deepseek-api",
            base_url="https://api.deepseek.com",
            default_model="deepseek-flash",
            aliases=("deepseek-flash", "aither-fusion-max", "cloud"),
            context_window=1048576,
            priority=50,
            api_key="sk-test",
            is_cloud=True,
        ),
    ]


def test_local_bridge_virtual_fusion_routing_and_sovereign_local_only() -> None:
    ups = _bridge_upstreams()

    # sovereign NEVER resolves to cloud even in cloud-first mode
    cands_sov = resolve_candidates("aither-fusion-sovereign", ups, mode="cloud-first")
    assert cands_sov
    assert all(not spec.is_cloud for spec, _mdl, _why in cands_sov)
    assert all(spec.name != "aitherbits4b" for spec, _mdl, _why in cands_sov)

    spec_sov, mdl_sov = resolve_target("aither-fusion-sovereign", ups, {"aitherzeal-35b-5090": False, "aitherbits4b": True, "deepseek-api": True})
    assert not spec_sov.is_cloud
    assert spec_sov.name != "aitherbits4b"
    assert mdl_sov == "aitherzeal-35b"

    # balanced / standard / default map onto full-size 35B first, NOT 4B
    for virt in ("aither-fusion", "aither-fusion-balanced", "aither-fusion-standard"):
        cands = resolve_candidates(virt, ups, mode="fusion")
        assert cands[0][0].name == "aitherzeal-35b-5090"
        assert all(spec.name != "aitherbits4b" for spec, _m, _w in cands)

    # 27B/35B traffic NEVER auto-downgrades to 4B when 35B is unhealthy
    cands_35b = resolve_candidates(
        "aitherzeal-35b",
        ups,
        health_cache={"aitherzeal-35b-5090": False, "aitherbits4b": True, "deepseek-api": True},
        mode="fusion",
    )
    assert all(spec.name != "aitherbits4b" for spec, _m, _w in cands_35b)

    # explicit aither-fusion-fast selects compact 4B
    spec_fast, mdl_fast = resolve_target("aither-fusion-fast", ups, {"aitherzeal-35b-5090": True, "aitherbits4b": True, "deepseek-api": True})
    assert spec_fast.name == "aitherbits4b"
    assert mdl_fast == "aitherbits-4b-v2"


def test_local_bridge_models_and_aither_route_marker() -> None:
    ups = _bridge_upstreams()

    def _transport(spec: UpstreamSpec, path: str, payload: dict[str, Any] | None, stream: bool):
        return 200, {}, json.dumps({
            "id": "cmpl-1",
            "object": "chat.completion",
            "model": spec.default_model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
        }).encode("utf-8")

    rt = BridgeRuntime(upstreams=ups, transport=_transport, fairy_gate_enabled=False)
    srv = create_server("127.0.0.1", 0, runtime=rt)
    import threading
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        with urllib.request.urlopen(f"{base}/v1/models", timeout=5) as r:
            models_doc = json.loads(r.read().decode("utf-8"))
        ids = {row["id"] for row in models_doc["data"]}
        for expected in (
            "aither-fusion",
            "aither-fusion-balanced",
            "aither-fusion-standard",
            "aither-fusion-sovereign",
            "aither-fusion-max",
            "aither-fusion-fast",
        ):
            assert expected in ids

        req = urllib.request.Request(
            f"{base}/v1/chat/completions",
            data=json.dumps({"model": "aither-fusion-sovereign", "messages": [{"role": "user", "content": "hi"}]}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as r:
            chat_doc = json.loads(r.read().decode("utf-8"))
        assert chat_doc["aither_route"]["requested"] == "aither-fusion-sovereign"
        assert chat_doc["aither_route"]["served_by"] == "aitherzeal-35b"
        assert chat_doc["aither_route"]["preset"] == "sovereign"
        assert chat_doc["aither_route"]["is_local"] is True
    finally:
        srv.shutdown()
        srv.server_close()


def test_fusion_service_virtual_resolution_and_usage_arg_order(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import adk.fusion as fusion_mod
    fusion_service = pytest.importorskip("lib.fusion_service", reason="lib.fusion_service lives in the monorepo")

    sov = fusion_service.resolve_virtual_fusion_model("aither-fusion-sovereign")
    assert sov["is_virtual"] is True
    assert sov["preset"] == "sovereign"
    assert sov["local_only"] is True
    assert sov["allow_cloud_egress"] is False

    fast = fusion_service.resolve_virtual_fusion_model("aither-fusion-fast")
    assert fast["explicit_fast"] is True
    assert fast["target_model"] == "bonsai-4b"

    # Verify _on_usage(lane, model, in_t, cache_t, out_t) arg order!
    # Cache hits (800) must NOT be counted as out_t! tier0_tokens must equal in_t + out_t (1000 + 50 = 1050).
    class _FakeCenter:
        def __init__(self, cfg: Any, *, on_usage=None, on_event=None, **kw: Any) -> None:
            self.on_usage = on_usage
            self.on_event = on_event

        async def run(self, task: str, target: Any) -> Any:
            if self.on_usage:
                self.on_usage("fast_worker", "aitherzeal-35b", 1000, 800, 50)
            return fusion_mod.FusionResult(
                final_reply="ok",
                spec="spec",
                ignis_passed=True,
                rounds=1,
                tool_calls=1,
                writes=0,
                wall_seconds=0.1,
            )

    monkeypatch.setattr(fusion_mod, "FusionCenter", _FakeCenter)
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    store = fusion_service.FusionPolicyStore(tmp_path / "fusion.db")
    store.save_policy(
        fusion_service.TenantFusionPolicy.from_preset(
            "sovereign", tenant_id="tnt_default", workspace_id="ws_default"
        )
    )
    app = FastAPI()
    app.include_router(fusion_service.build_fusion_router(store))
    client = TestClient(app)

    resp = client.post(
        "/v1/fusion/run",
        json={
            "task": "test usage order",
            "workspace_dir": str(tmp_path),
            "enable_neurons": False,
        },
    )
    assert resp.status_code == 200, resp.text
    res = resp.json()
    assert res["tier_tokens"]["tier0"] == 1050
    assert res["tier_tokens"]["cache_read"] == 800
    assert res["aither_route"]["preset"] == "sovereign"
    assert res["aither_route"]["is_local"] is True


def test_microscheduler_virtual_fusion_helpers() -> None:
    ms = pytest.importorskip("services.orchestration.AitherMicroScheduler")

    sov = ms._resolve_virtual_fusion_request("aither-fusion-sovereign", {})
    assert sov["is_virtual"] is True
    assert sov["preset"] == "sovereign"
    assert sov["local_only"] is True
    assert sov["no_4b_downgrade"] is True

    marker = ms._route_marker("aither-fusion-sovereign", "aitherzeal-35b", {"_fusion_preset": "sovereign"})
    assert marker["requested"] == "aither-fusion-sovereign"
    assert marker["served_by"] == "aitherzeal-35b"
    assert marker["preset"] == "sovereign"
    assert marker["is_local"] is True

    for vid in (
        "aither-fusion",
        "aither-fusion-balanced",
        "aither-fusion-standard",
        "aither-fusion-sovereign",
        "aither-fusion-max",
        "aither-fusion-fast",
    ):
        assert vid in ms._VIRTUAL_FUSION_MODEL_IDS
