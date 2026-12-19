"""Tests for WSL2 <-> Windows peer harness_tokens.json awconnect mirroring in daemon.py."""
from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path

from adk.harnesses import daemon


def test_sync_peer_principals_merges_live_awconnect_entries_only(tmp_path: Path):
    now = time.time()
    wsl_p = tmp_path / "wsl_tokens.json"
    win_p = tmp_path / "win_tokens.json"

    wsl_p.write_text(json.dumps({
        "aaa111": {"principal": "awconnect:ext1", "label": "awconnect", "expires_at": now + 3600},
        "expired1": {"principal": "awconnect:old", "label": "awconnect", "expires_at": now - 10},
        "wsl_only_agent": {"principal": "agent:local", "label": "", "expires_at": now + 3600},
    }), encoding="utf-8")
    win_p.write_text(json.dumps({
        "bbb222": {"principal": "awconnect:ext2", "label": "awconnect", "expires_at": now + 3600},
        "win_only_node": {"principal": "node:this-device", "label": "", "expires_at": now + 3600},
    }), encoding="utf-8")

    res = daemon.sync_peer_principals(primary=wsl_p, peers=[win_p])
    assert res == {"added_primary": 1, "added_peers": 1}

    wsl_after = json.loads(wsl_p.read_text(encoding="utf-8"))
    win_after = json.loads(win_p.read_text(encoding="utf-8"))
    assert "bbb222" in wsl_after
    assert "aaa111" in win_after
    assert "expired1" not in win_after
    assert "wsl_only_agent" not in win_after
    assert "win_only_node" not in wsl_after


def test_load_principals_unions_peer_awconnect_entries_when_default_path(tmp_path: Path, monkeypatch):
    now = time.time()
    primary = tmp_path / "primary.json"
    peer = tmp_path / "peer.json"
    primary.write_text(json.dumps({
        "p1": {"principal": "awconnect:ext1", "label": "awconnect", "expires_at": now + 3600},
    }), encoding="utf-8")
    peer.write_text(json.dumps({
        "p2": {"principal": "awconnect:ext2", "label": "awconnect", "expires_at": now + 3600},
        "other": {"principal": "node:win", "label": "", "expires_at": now + 3600},
    }), encoding="utf-8")

    monkeypatch.setattr(daemon, "PRINCIPALS_PATH", primary)
    monkeypatch.setattr(daemon, "_peer_principals_paths", lambda _p: [peer])
    monkeypatch.delenv("AITHER_HARNESS_PRINCIPALS", raising=False)

    reg = daemon.load_principals()
    assert "p1" in reg
    assert "p2" in reg
    assert "other" not in reg

    # Explicit path argument remains strictly isolated (no peer merge)
    isolated = daemon.load_principals(primary)
    assert "p1" in isolated
    assert "p2" not in isolated


def test_mint_scoped_token_mirrors_awconnect_hash_to_peer(tmp_path: Path, monkeypatch):
    primary = tmp_path / "primary.json"
    peer = tmp_path / "peer.json"
    primary.write_text("{}", encoding="utf-8")
    peer.write_text("{}", encoding="utf-8")

    monkeypatch.setattr(daemon, "PRINCIPALS_PATH", primary)
    monkeypatch.setattr(daemon, "_peer_principals_paths", lambda _p: [peer])
    monkeypatch.delenv("AITHER_HARNESS_PRINCIPALS", raising=False)

    tok = daemon.mint_scoped_token(
        "awconnect:hlmfknhcfhjjngckfpacgleffckpmphe",
        label="awconnect",
        ttl_days=90,
    )
    digest = hashlib.sha256(tok.encode("utf-8")).hexdigest()
    assert digest in json.loads(primary.read_text(encoding="utf-8"))
    assert digest in json.loads(peer.read_text(encoding="utf-8"))
