"""Unit tests for ``adk pool`` (phone-to-PC RAM pooling CLI)."""

from __future__ import annotations

import argparse
import json
import pytest

from adk.commands import pool


def test_parse_peers_default_and_explicit_ports():
    assert pool.parse_peers("100.64.0.10, 192.168.1.42:50055") == [
        ("100.64.0.10", 50052),
        ("192.168.1.42", 50055),
    ]
    assert pool.parse_peers("") == []


def test_parse_peers_rejects_bad_port():
    with pytest.raises(ValueError):
        pool.parse_peers("100.64.0.10:notaport")
    with pytest.raises(ValueError):
        pool.parse_peers("100.64.0.10:99999")


def test_recommend_model_tiers():
    assert pool.recommend_model(2.0, prefer_rpc=True).id == "bonsai-1.7b"
    assert pool.recommend_model(4.0, prefer_rpc=True).id == "aithercore-3b-mixed"
    assert pool.recommend_model(8.0, prefer_rpc=True).id == "aithercore-8b-mixed"
    assert pool.recommend_model(11.0, prefer_rpc=True).id == "aithercore-14b-mixed"
    assert pool.recommend_model(16.0, prefer_rpc=True).id == "aitherzeal-35b-v2"
    assert pool.recommend_model(4.0, prefer_rpc=False).id == "aitherbits-4b-v3-omni"


def test_build_join_url_roundtrips_peer():
    u = pool.build_join_url("100.64.0.12", 50052, 6.0)
    assert u.startswith("https://aitherium.com/pool?")
    assert "peer=100.64.0.12%3A50052" in u
    assert "ram=6.0" in u


def test_pool_plan_json_output(capsys):
    args = argparse.Namespace(phones="6,4,3", pc_ram=8.0, json=True)
    rc = pool.cmd_pool_plan(args)
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert out["usable_pooled_ram_gb"] > 14.0
    assert out["recommended_pooled_model"]["id"] == "aitherzeal-35b-v2"
    assert out["native_voice_vision_phone_model"]["id"] == "aitherbits-4b-v3-omni"
    assert "aitherium.com/pool.sh" in out["worker_command"]


def test_pool_worker_dry_run(capsys):
    args = argparse.Namespace(port=50052, bind="100.64.0.99", dry_run=True)
    rc = pool.cmd_pool_worker(args)
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["role"] == "worker"
    assert out["bind"] == "100.64.0.99:50052"
    assert "rpc-server" in out["command"][0]


def test_pool_hub_refuses_empty_peers_without_local_only(capsys):
    args = argparse.Namespace(
        peers="",
        model="auto",
        port=8080,
        ctx=4096,
        local_only=False,
        dry_run=True,
    )
    rc = pool.cmd_pool_hub(args)
    assert rc == 2


def test_pool_hub_dry_run_with_peers(capsys):
    args = argparse.Namespace(
        peers="100.64.0.10:50052,100.64.0.11:50052",
        model="bonsai-4b",
        port=8080,
        ctx=4096,
        local_only=False,
        dry_run=True,
    )
    rc = pool.cmd_pool_hub(args)
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["role"] == "hub"
    assert "--rpc" in out["command"]
    assert "100.64.0.10:50052,100.64.0.11:50052" in out["command"]
    assert out["endpoint"] == "http://127.0.0.1:8080/v1"
