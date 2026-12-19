"""Tests for ``adk teleport`` (bidirectional sovereign agent migration)."""

from __future__ import annotations

import json
import tarfile
import io

from adk.commands.teleport import (
    inspect_bundle,
    pack_agent,
    transfer_bundle,
    unpack_bundle,
)


def test_pack_inspect_unpack_strips_secrets_and_roundtrips(tmp_path):
    src = tmp_path / "src_aither"
    src.mkdir()
    (src / "SOUL.md").write_text("# Aither Soul\n", encoding="utf-8")
    (src / "wakes.json").write_text(json.dumps([{"name": "morning"}]), encoding="utf-8")
    (src / "skills" / "demo").mkdir(parents=True)
    (src / "skills" / "demo" / "SKILL.md").write_text("# Demo Skill\n", encoding="utf-8")
    (src / "config.json").write_text(
        json.dumps({"model": "aitherzeal-35b", "api_key": "sk-" + "secret-value-never-bundle"}),
        encoding="utf-8",
    )
    # Secret files that must NEVER enter the bundle
    (src / "auth.json").write_text('{"access_token": "top-secret"}', encoding="utf-8")
    (src / "private.key").write_text("-----BEGIN " + "PRIVATE KEY-----", encoding="utf-8")

    bundle = tmp_path / "aither.awtp.tar.gz"
    packed = pack_agent(source_dir=src, out_path=bundle, agent_name="aither")
    assert packed["ok"]
    m = packed["manifest"]
    assert m["file_count"] == 4
    assert "auth.json" in m["excluded_secret_files"]
    assert "private.key" in m["excluded_secret_files"]
    assert any("api_key" in k for k in m["redacted_keys"])

    verdict = inspect_bundle(bundle)
    assert verdict["ok"]
    assert verdict["file_count"] == 4

    dest = tmp_path / "dest_aither"
    unpacked = unpack_bundle(bundle, target_dir=dest)
    assert unpacked["ok"]
    assert unpacked["restored_count"] == 4
    assert (dest / "SOUL.md").read_text(encoding="utf-8") == "# Aither Soul\n"
    assert (dest / "skills" / "demo" / "SKILL.md").exists()
    assert not (dest / "auth.json").exists()
    assert not (dest / "private.key").exists()
    cfg = json.loads((dest / "config.json").read_text(encoding="utf-8"))
    assert cfg["model"] == "aitherzeal-35b"
    assert "api_key" not in cfg


def test_inspect_rejects_tampered_digest_and_traversal(tmp_path):
    bad = tmp_path / "evil.awtp.tar.gz"
    manifest = {
        "schema": "aither.teleport.v1",
        "agent": "x",
        "files": [{"path": "../escape.txt", "sha256": "deadbeef", "size": 3}],
    }
    with tarfile.open(bad, "w:gz") as tf:
        mb = json.dumps(manifest).encode("utf-8")
        mi = tarfile.TarInfo("manifest.json")
        mi.size = len(mb)
        tf.addfile(mi, io.BytesIO(mb))

        pi = tarfile.TarInfo("payload/../escape.txt")
        pi.size = 3
        tf.addfile(pi, io.BytesIO(b"bad"))

    verdict = inspect_bundle(bad)
    assert not verdict["ok"]
    assert any("unsafe" in e.lower() or "missing" in e.lower() for e in verdict["errors"])


def test_local_transfer_roundtrip(tmp_path):
    src = tmp_path / "a.awtp.tar.gz"
    src.write_bytes(b"bundle-bytes")
    out = tmp_path / "mirror" / "a.awtp.tar.gz"
    res = transfer_bundle(str(src), str(out))
    assert res["ok"]
    assert res["transport"] == "local"
    assert out.read_bytes() == b"bundle-bytes"
