"""Comprehensive unit tests for `awpack` (`adk.pack_manager` + `adk.pack_manager_cli`).

Covers:
1. Ed25519 repo-index signing & fail-closed verification (valid, tampered, wrong key,
   missing signature, unknown schema_version).
2. Multi-kind (`os-image`, `service`, `ui`, `toolpack`) publishing, syncing, and upgrade planning.
3. Per-endpoint subscription & policy filtering:
   - GARG tenant profile (`auto_apply: notify`, selective opt-in, `exclude: kind:os-image`)
   - Aitherium fleet profile (`auto_apply: stage`/`apply`, per-package channel/policy overrides)
   - Explicit opt-in pull (`force_apply=True` / `awpack upgrade --apply`)
4. `hold` / `unhold` pinning behavior.
5. Deterministic `rollback` across version history.
6. End-to-end CLI commands (`keygen`, `publish`, `repo add|list|sync`, `subscribe|unsubscribe`,
   `list`, `check`, `upgrade --dry-run`, `hold|unhold`, `rollback`).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from adk.pack_manager import (
    VALID_KINDS,
    AwpackConfig,
    AwpackError,
    AwpackManager,
    DependencyError,
    HostHardware,
    PackageEntry,
    RepoEntry,
    SignatureVerificationError,
    generate_signing_keypair,
    load_config,
    publish_package,
    resolve_dependencies,
    save_config,
    sign_repo_index,
    verify_repo_index,
)
from adk.pack_manager_cli import main as awpack_cli_main


def _build_signed_fleet_repo(tmp_path: Path, priv_hex: str, repo_id: str = "aitherium-official") -> Path:
    index_path = tmp_path / "repo-index.json"
    entries = [
        PackageEntry(
            name="awnix-hypr-gpu",
            kind="os-image",
            version="2026.12.06.2",
            channel="stable",
            artifact="ghcr.io/aitherium/awnix-hypr-gpu:2026.12.06.2",
            sha256="a" * 64,
            summary="Awnix Hyprland NVIDIA GPU OS image",
        ),
        PackageEntry(
            name="awnix-hypr-gpu",
            kind="os-image",
            version="2026.12.07.0-beta1",
            channel="beta",
            artifact="ghcr.io/aitherium/awnix-hypr-gpu:beta",
            sha256="b" * 64,
            summary="Beta OS image",
        ),
        PackageEntry(
            name="aitheros-voice-cloner",
            kind="service",
            version="2026.12.06.1",
            channel="stable",
            artifact="ghcr.io/aitherium/aitheros-voice-cloner:2026.12.06.1",
            sha256="c" * 64,
            summary="VoiceCloner CUDA service",
            metadata={"unit": "aitheros-addon-voice-cloner.service"},
        ),
        PackageEntry(
            name="aitheros-ui",
            kind="ui",
            version="2026.12.06.3",
            channel="stable",
            artifact="https://packages.aitherium.com/ui/aitheros-ui-2026.12.06.3.tar.gz",
            sha256="d" * 64,
            summary="Awnix desktop UI bundle",
            metadata={"target_path": "~/.local/bin", "dev_override_marker": ".dev-override"},
        ),
        PackageEntry(
            name="patentforge",
            kind="toolpack",
            version="0.3.0",
            channel="stable",
            artifact="https://packages.aitherium.com/toolpacks/patentforge-0.3.0.tar.gz",
            sha256="e" * 64,
            summary="PatentForge toolpack",
        ),
    ]
    for pkg in entries:
        publish_package(index_path, pkg, priv_hex, repo_id=repo_id)
    return index_path


def test_ed25519_sign_verify_and_tamper_rejection():
    priv_hex, pub_hex = generate_signing_keypair()
    _, other_pub = generate_signing_keypair()

    raw = {
        "schema_version": 1,
        "repo_id": "aitherium-official",
        "generated_at": "2026-12-06T12:00:00Z",
        "channels": ["stable", "beta", "canary", "pinned"],
        "packages": [
            {
                "name": "aitheros-ui",
                "kind": "ui",
                "version": "1.0.0",
                "channel": "stable",
                "artifact": "https://example.com/ui.tar.gz",
                "sha256": "1" * 64,
            }
        ],
    }
    signed = sign_repo_index(raw, priv_hex)
    assert signed["public_key"] == pub_hex
    assert len(signed["signature"]) == 128

    ok, reason = verify_repo_index(signed, trusted_public_keys=[pub_hex])
    assert ok is True, reason

    # Tampering with any package field MUST fail closed
    tampered = json.loads(json.dumps(signed))
    tampered["packages"][0]["sha256"] = "9" * 64
    ok_t, reason_t = verify_repo_index(tampered, trusted_public_keys=[pub_hex])
    assert ok_t is False and "invalid" in reason_t.lower()

    # Untrusted key MUST fail closed
    ok_k, reason_k = verify_repo_index(signed, trusted_public_keys=[other_pub])
    assert ok_k is False and "trusted" in reason_k.lower()

    # Stripping signature MUST fail closed
    unsigned = dict(signed)
    unsigned.pop("signature")
    ok_u, reason_u = verify_repo_index(unsigned, trusted_public_keys=[pub_hex])
    assert ok_u is False and "missing" in reason_u.lower()

    # Unknown schema version MUST fail closed
    bad_ver = dict(signed)
    bad_ver["schema_version"] = 99
    ok_v, _ = verify_repo_index(bad_ver, trusted_public_keys=[pub_hex])
    assert ok_v is False


def test_repo_sync_rejects_tampered_index_fail_closed(tmp_path: Path):
    priv_hex, pub_hex = generate_signing_keypair()
    index_path = _build_signed_fleet_repo(tmp_path, priv_hex)

    # Tamper with index on disk after signing
    doc = json.loads(index_path.read_text(encoding="utf-8"))
    doc["packages"][0]["version"] = "9999.0.0"
    index_path.write_text(json.dumps(doc), encoding="utf-8")

    mgr = AwpackManager(
        config_path=tmp_path / "awpack.yaml",
        state_dir=tmp_path / "state",
    )
    mgr.repo_add("aitherium-official", index_path.as_uri(), pub_hex)
    with pytest.raises(SignatureVerificationError):
        mgr.repo_sync()
    # Cache MUST remain empty (never cache unverified index)
    assert not (tmp_path / "state" / "cache" / "aitherium-official.json").exists()


def test_garg_tenant_opt_in_opt_out_and_notify_policy(tmp_path: Path):
    priv_hex, pub_hex = generate_signing_keypair()
    index_path = _build_signed_fleet_repo(tmp_path, priv_hex)

    cfg_path = tmp_path / "awpack.yaml"
    garg_cfg = AwpackConfig(
        profile="garg",
        default_channel="stable",
        auto_apply="notify",
        repos=[RepoEntry(id="aitherium-official", url=index_path.as_uri(), public_key=pub_hex)],
        include=["aitheros-ui", "kind:toolpack"],
        exclude=["kind:os-image", "aitheros-voice-cloner"],
    )
    save_config(garg_cfg, cfg_path)

    mgr = AwpackManager(config_path=cfg_path, state_dir=tmp_path / "state")
    sync_res = mgr.repo_sync()
    assert sync_res[0]["verified"] is True

    plan = mgr.check()
    names = {row["name"] for row in plan}
    # Only opted-in packages appear; excluded os-image and service are filtered out
    assert names == {"aitheros-ui", "patentforge"}
    assert all(row["action"] == "notify" for row in plan)

    # Scheduled upgrade under notify policy records notifications without mutating installed
    res = mgr.upgrade()
    assert all(r["outcome"] == "notify" and r["executed"] is False for r in res["results"])
    state = mgr.load_state()
    assert state["installed"] == {}
    assert set(state["pending_notifications"].keys()) == {"aitheros-ui", "patentforge"}

    # Explicit operator pull (--apply / force_apply=True) installs just the chosen package
    pull = mgr.upgrade(package="aitheros-ui", force_apply=True)
    assert pull["results"][0]["outcome"] == "applied"
    state2 = mgr.load_state()
    assert state2["installed"]["aitheros-ui"]["version"] == "2026.12.06.3"
    assert "patentforge" not in state2["installed"]


def test_fleet_multi_kind_upgrade_hold_and_rollback(tmp_path: Path):
    priv_hex, pub_hex = generate_signing_keypair()
    index_path = _build_signed_fleet_repo(tmp_path, priv_hex)

    cfg_path = tmp_path / "awpack.yaml"
    fleet_cfg = AwpackConfig(
        profile="aitherium-fleet",
        default_channel="stable",
        auto_apply="apply",
        repos=[RepoEntry(id="aitherium-official", url=index_path.as_uri(), public_key=pub_hex)],
        include=["*"],
        exclude=[],
        overrides={
            "kind:os-image": {"auto_apply": "stage"},
        },
    )
    save_config(fleet_cfg, cfg_path)
    mgr = AwpackManager(config_path=cfg_path, state_dir=tmp_path / "state")
    mgr.repo_sync()

    # Hold voice-cloner before upgrading
    mgr.hold("aitheros-voice-cloner", "pinned-for-qa")

    dry = mgr.upgrade(dry_run=True)
    by_name = {r["name"]: r for r in dry["results"]}
    assert by_name["awnix-hypr-gpu"]["outcome"] == "dry-run:stage"
    assert by_name["aitheros-voice-cloner"]["outcome"] == "held"
    assert by_name["aitheros-ui"]["outcome"] == "dry-run:apply"
    assert by_name["patentforge"]["outcome"] == "dry-run:apply"

    # Execute upgrade
    applied_calls = []
    res = mgr.upgrade(executor=lambda item, mode: applied_calls.append((item["name"], item["kind"], mode)) or {"ok": True})
    res_map = {r["name"]: r for r in res["results"]}
    assert res_map["awnix-hypr-gpu"]["outcome"] == "staged"
    assert res_map["aitheros-voice-cloner"]["outcome"] == "held"
    assert res_map["aitheros-ui"]["outcome"] == "applied"
    assert res_map["patentforge"]["outcome"] == "applied"
    assert ("awnix-hypr-gpu", "os-image", "stage") in applied_calls
    assert ("aitheros-ui", "ui", "apply") in applied_calls

    # Publish v2 of aitheros-ui, sync, upgrade, then roll back to v1
    publish_package(
        index_path,
        PackageEntry(
            name="aitheros-ui",
            kind="ui",
            version="2026.12.07.0",
            channel="stable",
            artifact="https://packages.aitherium.com/ui/aitheros-ui-2026.12.07.0.tar.gz",
            sha256="f" * 64,
        ),
        priv_hex,
    )
    mgr.repo_sync()
    up2 = mgr.upgrade(package="aitheros-ui")
    assert up2["results"][0]["outcome"] == "applied"
    assert mgr.load_state()["installed"]["aitheros-ui"]["version"] == "2026.12.07.0"

    rb = mgr.rollback("aitheros-ui")
    assert rb["from_version"] == "2026.12.07.0"
    assert rb["to_version"] == "2026.12.06.3"
    assert mgr.load_state()["installed"]["aitheros-ui"]["version"] == "2026.12.06.3"

    # Unhold voice-cloner and verify it upgrades cleanly
    mgr.unhold("aitheros-voice-cloner")
    up_vc = mgr.upgrade(package="aitheros-voice-cloner")
    assert up_vc["results"][0]["outcome"] == "applied"
    assert mgr.load_state()["installed"]["aitheros-voice-cloner"]["version"] == "2026.12.06.1"


def test_system_and_user_config_overlay_merge(tmp_path: Path):
    sys_cfg = tmp_path / "etc-awpack.yaml"
    usr_cfg = tmp_path / "user-awpack.yaml"
    save_config(
        AwpackConfig(
            profile="aitherium-fleet",
            auto_apply="stage",
            include=["*"],
            exclude=[],
            holds={"aitheros-voice-cloner": "*"},
        ),
        sys_cfg,
    )
    usr_cfg.write_text(
        "auto_apply: notify\nsubscriptions:\n  exclude:\n    - kind:os-image\n",
        encoding="utf-8",
    )
    merged = load_config(system_path=sys_cfg, user_path=usr_cfg)
    assert merged.auto_apply == "notify"
    assert "kind:os-image" in merged.exclude
    assert merged.holds == {"aitheros-voice-cloner": "*"}


def test_cli_end_to_end_lifecycle(tmp_path: Path, capsys):
    key_file = tmp_path / "signing.key"
    index_path = tmp_path / "repo" / "repo-index.json"
    cfg_path = tmp_path / "awpack.yaml"
    state_dir = tmp_path / "state"

    assert awpack_cli_main(["--json", "keygen", "--out", str(key_file)]) == 0
    kg = json.loads(capsys.readouterr().out)
    pub_hex = kg["public_key"]

    assert awpack_cli_main([
        "--json", "publish",
        "--index", str(index_path),
        "--name", "aitheros-ui",
        "--kind", "ui",
        "--version", "2026.12.06.1",
        "--artifact", "https://packages.aitherium.com/ui.tar.gz",
        "--sha256", "a" * 64,
        "--key-file", str(key_file),
    ]) == 0
    capsys.readouterr()

    base = ["--config", str(cfg_path), "--state-dir", str(state_dir), "--json"]
    assert awpack_cli_main([*base, "repo", "add", "aitherium-official", index_path.as_uri(), "--public-key", pub_hex]) == 0
    capsys.readouterr()
    assert awpack_cli_main([*base, "repo", "sync"]) == 0
    sync_out = json.loads(capsys.readouterr().out)
    assert sync_out[0]["verified"] is True

    assert awpack_cli_main([*base, "subscribe", "aitheros-ui", "--auto-apply", "apply"]) == 0
    capsys.readouterr()
    assert awpack_cli_main([*base, "upgrade", "--dry-run"]) == 0
    dry_out = json.loads(capsys.readouterr().out)
    assert dry_out["results"][0]["outcome"] == "dry-run:apply"

    assert awpack_cli_main([*base, "upgrade"]) == 0
    up_out = json.loads(capsys.readouterr().out)
    assert up_out["results"][0]["outcome"] == "applied"


def _build_9_kind_repo(tmp_path: Path, priv_hex: str) -> Path:
    index_path = tmp_path / "repo-9kind.json"
    entries = [
        PackageEntry(
            name="awnix-hypr-gpu",
            kind="os-image",
            version="2026.12.06.1",
            channel="stable",
            artifact="ghcr.io/aitherium/awnix-hypr-gpu:stable",
            sha256="1" * 64,
            constraints={"arch": ["x86_64"], "os_family": ["linux"]},
        ),
        PackageEntry(
            name="awnix-spark",
            kind="os-image",
            version="2026.12.06.1",
            channel="stable",
            artifact="ghcr.io/aitherium/awnix-spark:stable",
            sha256="2" * 64,
            constraints={"arch": ["aarch64"], "os_family": ["linux"]},
        ),
        PackageEntry(
            name="awnix-kernel-6.14",
            kind="kernel",
            version="6.14.8",
            channel="stable",
            artifact="https://packages.aitherium.com/kernel/6.14.8.rpm",
            sha256="3" * 64,
            constraints={"os_family": ["linux"]},
        ),
        PackageEntry(
            name="awzeal-cuda-sm120",
            kind="engine",
            version="2.5.0",
            channel="stable",
            artifact="https://weights.aitherium.com/engines/awzeal-sm120.tar.gz",
            mirrors=["https://kv.aitherium.com/aitherkvcache/awzeal-sm120.tar.gz"],
            sha256="4" * 64,
            constraints={"arch": ["x86_64"], "cuda_arch": ["sm_120"], "min_vram_gb": 8},
        ),
        PackageEntry(
            name="awzeal-cuda-gb10",
            kind="engine",
            version="2.5.0",
            channel="stable",
            artifact="https://weights.aitherium.com/engines/awzeal-gb10.tar.gz",
            mirrors=["https://kv.aitherium.com/aitherkvcache/awzeal-gb10.tar.gz"],
            sha256="5" * 64,
            constraints={"arch": ["aarch64"], "cuda_arch": ["sm_121"], "min_vram_gb": 64},
        ),
        PackageEntry(
            name="aitherzeal-35b",
            kind="model",
            version="2026.12.06.1",
            channel="stable",
            artifact="https://weights.aitherium.com/models/aitherzeal-35b.gguf",
            mirrors=["https://kv.aitherium.com/aitherkvcache/aitherzeal-35b.gguf"],
            sha256="6" * 64,
            constraints={"min_vram_gb": 16},
        ),
        PackageEntry(
            name="chatterbox-turbo",
            kind="model",
            version="2026.12.06.1",
            channel="stable",
            artifact="https://weights.aitherium.com/models/chatterbox-turbo.tar.gz",
            sha256="7" * 64,
            constraints={"min_vram_gb": 4},
        ),
        PackageEntry(
            name="faster-whisper-small.en",
            kind="model",
            version="2026.12.06.1",
            channel="stable",
            artifact="https://weights.aitherium.com/models/faster-whisper-small.en.tar.gz",
            sha256="8" * 64,
            constraints={"min_vram_gb": 0},
        ),
        PackageEntry(
            name="deepseek-v4-flash-284b",
            kind="model",
            version="2026.12.06.1",
            channel="stable",
            artifact="https://weights.aitherium.com/models/deepseek-v4-flash-284b.gguf",
            sha256="9" * 64,
            constraints={"arch": ["aarch64"], "min_vram_gb": 96},
        ),
        PackageEntry(
            name="aitheros-voice-cloner",
            kind="service",
            version="2026.12.06.1",
            channel="stable",
            artifact="ghcr.io/aitherium/aitheros-voice-cloner:stable",
            sha256="a" * 64,
        ),
        PackageEntry(
            name="aitheros-ui",
            kind="ui",
            version="2026.12.06.1",
            channel="stable",
            artifact="https://packages.aitherium.com/ui/aitheros-ui.tar.gz",
            sha256="b" * 64,
        ),
        PackageEntry(
            name="openaw",
            kind="toolpack",
            version="1.4.0",
            channel="stable",
            artifact="https://packages.aitherium.com/toolpacks/openaw.tar.gz",
            sha256="c" * 64,
        ),
        PackageEntry(
            name="aitheros-skills",
            kind="skillpack",
            version="2026.12.06.1",
            channel="stable",
            artifact="https://packages.aitherium.com/skills/aitheros-skills.tar.gz",
            sha256="d" * 64,
        ),
        PackageEntry(
            name="garg-ops",
            kind="agent",
            version="2026.12.06.1",
            channel="stable",
            artifact="https://packages.aitherium.com/agents/garg-ops.tar.gz",
            sha256="e" * 64,
            requires=["skillpack:aitheros-skills", "toolpack:openaw", "model:faster-whisper-small.en"],
        ),
    ]
    for pkg in entries:
        publish_package(index_path, pkg, priv_hex)
    return index_path


def test_9_kinds_hardware_gating_5070_5090_spark(tmp_path: Path):
    assert len(VALID_KINDS) == 12
    assert "bundle" in VALID_KINDS
    priv_hex, pub_hex = generate_signing_keypair()
    index_path = _build_9_kind_repo(tmp_path, priv_hex)

    cfg_path = tmp_path / "awpack.yaml"
    save_config(
        AwpackConfig(
            profile="aitherium-fleet",
            auto_apply="apply",
            repos=[RepoEntry(id="aitherium-official", url=index_path.as_uri(), public_key=pub_hex)],
            include=["*"],
        ),
        cfg_path,
    )
    mgr = AwpackManager(config_path=cfg_path, state_dir=tmp_path / "state")
    mgr.repo_sync()

    # RTX 5070 (x86_64, sm_120, 12GB)
    hw_5070 = HostHardware(arch="x86_64", cuda_arch="sm_120", vram_gb=12.0, os_family="bootc")
    p5070 = {r["name"]: r for r in mgr.check(hardware=hw_5070)}
    assert p5070["awzeal-cuda-sm120"]["action"] == "install"
    assert p5070["awzeal-cuda-sm120"]["preferred_urls"][0].startswith("https://kv.aitherium.com/")
    assert p5070["chatterbox-turbo"]["action"] == "install"
    assert p5070["aitherzeal-35b"]["action"] == "incompatible_hardware"
    assert p5070["deepseek-v4-flash-284b"]["action"] == "incompatible_hardware"
    assert p5070["awzeal-cuda-gb10"]["action"] == "incompatible_hardware"
    assert p5070["awnix-spark"]["action"] == "incompatible_hardware"

    # RTX 5090 (x86_64, sm_120, 32GB) unlocks aitherzeal-35b (16GB)
    hw_5090 = HostHardware(arch="x86_64", cuda_arch="sm_120", vram_gb=32.0, os_family="wsl2")
    p5090 = {r["name"]: r for r in mgr.check(hardware=hw_5090)}
    assert p5090["aitherzeal-35b"]["action"] == "install"
    assert p5090["deepseek-v4-flash-284b"]["action"] == "incompatible_hardware"
    assert p5090["awzeal-cuda-gb10"]["action"] == "incompatible_hardware"

    # DGX Spark (aarch64, sm_121, 121GB)
    hw_spark = HostHardware(arch="aarch64", cuda_arch="sm_121", vram_gb=121.0, os_family="linux")
    pspark = {r["name"]: r for r in mgr.check(hardware=hw_spark)}
    assert pspark["awnix-spark"]["action"] == "install"
    assert pspark["awzeal-cuda-gb10"]["action"] == "install"
    assert pspark["deepseek-v4-flash-284b"]["action"] == "install"
    assert pspark["awzeal-cuda-sm120"]["action"] == "incompatible_hardware"
    assert pspark["awnix-hypr-gpu"]["action"] == "incompatible_hardware"


def test_agent_dependency_topological_order_and_cycle_rejection(tmp_path: Path):
    priv_hex, pub_hex = generate_signing_keypair()
    index_path = _build_9_kind_repo(tmp_path, priv_hex)

    # GARG subscribes ONLY to agent:garg-ops; dependencies must be pulled in dependency-first order
    cfg_path = tmp_path / "garg.yaml"
    save_config(
        AwpackConfig(
            profile="garg",
            auto_apply="notify",
            repos=[RepoEntry(id="aitherium-official", url=index_path.as_uri(), public_key=pub_hex)],
            include=["garg-ops"],
            exclude=["kind:os-image", "kind:kernel"],
        ),
        cfg_path,
    )
    mgr = AwpackManager(config_path=cfg_path, state_dir=tmp_path / "state")
    mgr.repo_sync()

    hw = HostHardware(arch="x86_64", cuda_arch="", vram_gb=0.0, os_family="linux")
    plan = mgr.check(hardware=hw)
    names = [r["name"] for r in plan]
    assert set(names) == {"aitheros-skills", "openaw", "faster-whisper-small.en", "garg-ops"}
    # Every dependency appears BEFORE garg-ops
    for dep in ("aitheros-skills", "openaw", "faster-whisper-small.en"):
        assert names.index(dep) < names.index("garg-ops")
    assert all(r["action"] == "notify" for r in plan)

    # Circular dependency MUST fail closed
    a = PackageEntry(name="pkg-a", kind="agent", version="1.0", channel="stable", artifact="a", requires=["pkg-b"])
    b = PackageEntry(name="pkg-b", kind="skillpack", version="1.0", channel="stable", artifact="b", requires=["pkg-a"])
    with pytest.raises(DependencyError, match="circular"):
        resolve_dependencies([a], {"pkg-a": a, "pkg-b": b})

    # Missing dependency MUST fail closed
    c = PackageEntry(name="pkg-c", kind="agent", version="1.0", channel="stable", artifact="c", requires=["model:nonexistent"])
    with pytest.raises(DependencyError, match="missing"):
        resolve_dependencies([c], {"pkg-c": c})


def test_atomic_symlink_swap_and_rollback_for_model_bundle(tmp_path: Path):
    priv_hex, pub_hex = generate_signing_keypair()
    index_path = tmp_path / "repo.json"
    link_path = tmp_path / "models" / "current"
    v1_dir = tmp_path / "models" / "v1"
    v2_dir = tmp_path / "models" / "v2"
    v1_dir.mkdir(parents=True)
    v2_dir.mkdir(parents=True)

    publish_package(
        index_path,
        PackageEntry(
            name="chatterbox-turbo",
            kind="model",
            version="1.0.0",
            channel="stable",
            artifact="https://weights.aitherium.com/cb-1.tar.gz",
            sha256="1" * 64,
            metadata={"symlink_path": str(link_path), "bundle_path": str(v1_dir)},
        ),
        priv_hex,
    )
    cfg_path = tmp_path / "awpack.yaml"
    save_config(
        AwpackConfig(
            profile="aitherium-fleet",
            auto_apply="apply",
            repos=[RepoEntry(id="aitherium-official", url=index_path.as_uri(), public_key=pub_hex)],
            include=["*"],
        ),
        cfg_path,
    )
    mgr = AwpackManager(config_path=cfg_path, state_dir=tmp_path / "state")
    mgr.repo_sync()
    hw = HostHardware(arch="x86_64", cuda_arch="sm_120", vram_gb=12.0, os_family="linux")

    mgr.upgrade(hardware=hw)
    assert link_path.is_symlink() and link_path.resolve() == v1_dir.resolve()

    # Upgrade to v2 -> symlink swaps atomically to v2
    publish_package(
        index_path,
        PackageEntry(
            name="chatterbox-turbo",
            kind="model",
            version="2.0.0",
            channel="stable",
            artifact="https://weights.aitherium.com/cb-2.tar.gz",
            sha256="2" * 64,
            metadata={"symlink_path": str(link_path), "bundle_path": str(v2_dir)},
        ),
        priv_hex,
    )
    mgr.repo_sync()
    mgr.upgrade(hardware=hw)
    assert link_path.resolve() == v2_dir.resolve()

    # Rollback -> symlink atomically swaps back to v1
    rb = mgr.rollback("chatterbox-turbo")
    assert rb["to_version"] == "1.0.0"
    assert link_path.resolve() == v1_dir.resolve()


def test_brick_and_nested_stack_resolution_garg_and_hw_propagation(tmp_path: Path):
    priv_hex, pub_hex = generate_signing_keypair()
    index_path = _build_9_kind_repo(tmp_path, priv_hex)

    # Add core aw* bricks + nested stacks
    core_bricks = ["awdk", "awsh", "awgit", "awseal", "awrise", "awrun", "awsettings"]
    for b in core_bricks:
        publish_package(
            index_path,
            PackageEntry(
                name=b,
                kind="brick",
                version="1.0.0",
                channel="stable",
                artifact=f"https://packages.aitherium.com/bricks/{b}-1.0.0.tar.gz",
                sha256="b" * 64,
            ),
            priv_hex,
        )
    publish_package(
        index_path,
        PackageEntry(
            name="aither-core",
            kind="stack",
            version="2026.12.06.1",
            channel="stable",
            artifact="meta://stack/aither-core",
            requires=[f"brick:{b}" for b in core_bricks],
        ),
        priv_hex,
    )
    publish_package(
        index_path,
        PackageEntry(
            name="garg-workstation",
            kind="stack",
            version="2026.12.06.1",
            channel="stable",
            artifact="meta://stack/garg-workstation",
            requires=["stack:aither-core", "ui:aitheros-ui", "agent:garg-ops"],
        ),
        priv_hex,
    )
    publish_package(
        index_path,
        PackageEntry(
            name="opencopilot-dev",
            kind="stack",
            version="2026.12.06.1",
            channel="stable",
            artifact="meta://stack/opencopilot-dev",
            requires=["stack:aither-core", "engine:awzeal-cuda-sm120", "model:aitherzeal-35b", "toolpack:openaw", "skillpack:aitheros-skills"],
        ),
        priv_hex,
    )

    # 1) GARG subscribes to ONE stack (`stack:garg-workstation`) -> full transitive expansion
    garg_cfg = tmp_path / "garg-stack.yaml"
    save_config(
        AwpackConfig(
            profile="garg",
            auto_apply="notify",
            repos=[RepoEntry(id="aitherium-official", url=index_path.as_uri(), public_key=pub_hex)],
            include=["stack:garg-workstation"],
            exclude=["kind:os-image", "kind:kernel"],
        ),
        garg_cfg,
    )
    mgr_garg = AwpackManager(config_path=garg_cfg, state_dir=tmp_path / "state-garg")
    mgr_garg.repo_sync()
    hw_cpu = HostHardware(arch="x86_64", cuda_arch="", vram_gb=0.0, os_family="linux")
    plan = mgr_garg.check(hardware=hw_cpu)
    names = [r["name"] for r in plan]
    expected = set(core_bricks) | {
        "aither-core", "aitheros-ui", "aitheros-skills", "openaw",
        "faster-whisper-small.en", "garg-ops", "garg-workstation",
    }
    assert set(names) == expected
    assert all(r["action"] == "notify" for r in plan)
    # Strict topological order: bricks < aither-core < garg-workstation, agent deps < garg-ops < garg-workstation
    for b in core_bricks:
        assert names.index(b) < names.index("aither-core")
    assert names.index("aither-core") < names.index("garg-workstation")
    assert names.index("aitheros-ui") < names.index("garg-workstation")
    for d in ("aitheros-skills", "openaw", "faster-whisper-small.en"):
        assert names.index(d) < names.index("garg-ops")
    assert names.index("garg-ops") < names.index("garg-workstation")

    # 2) Hardware-gated stack propagation: opencopilot-dev (needs 16GB aitherzeal-35b)
    dev_cfg = tmp_path / "dev-stack.yaml"
    save_config(
        AwpackConfig(
            profile="aitherium-fleet",
            auto_apply="apply",
            repos=[RepoEntry(id="aitherium-official", url=index_path.as_uri(), public_key=pub_hex)],
            include=["stack:opencopilot-dev"],
        ),
        dev_cfg,
    )
    mgr_dev = AwpackManager(config_path=dev_cfg, state_dir=tmp_path / "state-dev")
    mgr_dev.repo_sync()
    hw_5070 = HostHardware(arch="x86_64", cuda_arch="sm_120", vram_gb=12.0, os_family="bootc")
    p5070 = {r["name"]: r for r in mgr_dev.check(hardware=hw_5070)}
    assert p5070["aitherzeal-35b"]["action"] == "incompatible_hardware"
    assert p5070["opencopilot-dev"]["action"] == "incompatible_hardware"

    hw_5090 = HostHardware(arch="x86_64", cuda_arch="sm_120", vram_gb=32.0, os_family="wsl2")
    up5090 = mgr_dev.upgrade(hardware=hw_5090)
    up_map = {r["name"]: r for r in up5090["results"]}
    assert up_map["opencopilot-dev"]["outcome"] == "applied"
    assert up_map["opencopilot-dev"]["artifact"] == "meta://stack/opencopilot-dev"

    # Publish v2 of stack:opencopilot-dev, upgrade, and roll back cleanly
    publish_package(
        index_path,
        PackageEntry(
            name="opencopilot-dev",
            kind="stack",
            version="2026.12.07.0",
            channel="stable",
            artifact="meta://stack/opencopilot-dev",
            requires=["stack:aither-core", "engine:awzeal-cuda-sm120", "model:aitherzeal-35b", "toolpack:openaw", "skillpack:aitheros-skills"],
        ),
        priv_hex,
    )
    mgr_dev.repo_sync()
    mgr_dev.upgrade(package="opencopilot-dev", hardware=hw_5090)
    assert mgr_dev.load_state()["installed"]["opencopilot-dev"]["version"] == "2026.12.07.0"
    rb = mgr_dev.rollback("opencopilot-dev")
    assert rb["to_version"] == "2026.12.06.1"


def test_real_kind_executors_cmd_runner_and_bundle_auto_rollback(tmp_path: Path):
    """P2: pluggable per-kind EXECUTORS for bootc/podman/pip/adk-pack, local file:// SHA-256
    verification, tamper rejection, post-verify auto-rollback, and .dev-override skip."""
    import hashlib
    import yaml
    from adk.pack_manager import EXECUTORS, VALID_KINDS

    assert set(VALID_KINDS).issubset(set(EXECUTORS.keys()))

    priv_hex, pub_hex = generate_signing_keypair()
    index_path = tmp_path / "repo-index.json"

    # Real local file:// artifacts for model (v1, v2, tampered) and ui
    mirror_dir = tmp_path / "mirror"
    mirror_dir.mkdir()
    m_v1 = mirror_dir / "chatterbox-v1.bin"
    m_v1.write_bytes(b"chatterbox-weights-v1")
    sha_v1 = hashlib.sha256(m_v1.read_bytes()).hexdigest()

    m_v2 = mirror_dir / "chatterbox-v2.bin"
    m_v2.write_bytes(b"chatterbox-weights-v2")
    sha_v2 = hashlib.sha256(m_v2.read_bytes()).hexdigest()

    ui_art = mirror_dir / "aitheros-ui.bin"
    ui_art.write_bytes(b"ui-bundle-v1")
    sha_ui = hashlib.sha256(ui_art.read_bytes()).hexdigest()

    model_link = tmp_path / "live" / "chatterbox-turbo"
    ui_dir = tmp_path / "live" / "ui-bin"
    ui_dir.mkdir(parents=True)
    (ui_dir / ".dev-override").write_text("local developer override\n", encoding="utf-8")

    pkgs = [
        PackageEntry(
            name="awnix-hypr-gpu",
            kind="os-image",
            version="2026.12.06",
            channel="stable",
            artifact="ghcr.io/aitherium/awnix-hypr-gpu:stable",
        ),
        PackageEntry(
            name="aitheros-voice-cloner",
            kind="service",
            version="2026.12.06",
            channel="stable",
            artifact="ghcr.io/aitherium/aitheros-voice-cloner:latest",
            metadata={"restart_units": ["aither-voicecloner.service"]},
        ),
        PackageEntry(
            name="awgit",
            kind="brick",
            version="2026.12.06",
            channel="stable",
            artifact="awgit==2026.12.06",
        ),
        PackageEntry(
            name="openaw",
            kind="toolpack",
            version="1.2.0",
            channel="stable",
            artifact="openaw",
        ),
        PackageEntry(
            name="chatterbox-turbo",
            kind="model",
            version="1.0.0",
            channel="stable",
            artifact="https://weights.aitherium.com/chatterbox-v1.bin",
            mirrors=[m_v1.as_uri()],
            sha256=sha_v1,
            metadata={"symlink_path": str(model_link), "atomic_symlink": True},
        ),
        PackageEntry(
            name="aitheros-ui",
            kind="ui",
            version="1.0.0",
            channel="stable",
            artifact=ui_art.as_uri(),
            sha256=sha_ui,
            metadata={"target_path": str(ui_dir), "dev_override_marker": ".dev-override"},
        ),
    ]
    for p in pkgs:
        publish_package(index_path, p, priv_hex)

    cfg_path = tmp_path / "awpack.yaml"
    cfg_path.write_text(
        yaml.safe_dump({
            "schema_version": 1,
            "profile": "aitherium-fleet",
            "default_channel": "stable",
            "auto_apply": "apply",
            "repos": [{"id": "local", "url": index_path.as_uri(), "public_key": pub_hex, "enabled": True}],
            "subscriptions": {"include": ["*"], "exclude": []},
            "holds": {},
        }),
        encoding="utf-8",
    )

    mgr = AwpackManager(config_path=cfg_path, state_dir=tmp_path / "state")
    mgr.repo_sync()

    invoked: list[list[str]] = []

    def fake_runner(argv: list[str]) -> tuple[int, str]:
        invoked.append(list(argv))
        return 0, "ok"

    hw = HostHardware(arch="x86_64", cuda_arch="sm_120", vram_gb=32.0, os_family="linux")
    res = mgr.upgrade(force_apply=True, hardware=hw, use_executors=True, cmd_runner=fake_runner)
    by_name = {r["name"]: r for r in res["results"]}

    # 1. Subprocess executors dispatched cleanly
    assert ["bootc", "switch", "ghcr.io/aitherium/awnix-hypr-gpu:stable"] in invoked
    assert ["podman", "pull", "ghcr.io/aitherium/aitheros-voice-cloner:latest"] in invoked
    assert ["systemctl", "restart", "aither-voicecloner.service"] in invoked
    assert any("pip" in cmd and "awgit==2026.12.06" in cmd for cmd in invoked)
    assert ["adk", "pack", "install", "openaw"] in invoked

    # 2. UI respected .dev-override and skipped without overwriting
    assert by_name["aitheros-ui"]["outcome"] == "skipped"
    assert by_name["aitheros-ui"]["executed"] is False
    assert "aitheros-ui" not in mgr.load_state()["installed"]

    # 3. Model downloaded from file:// mirror, verified SHA-256, and atomically symlinked
    assert by_name["chatterbox-turbo"]["outcome"] == "applied"
    assert model_link.is_symlink()
    v1_target = model_link.resolve()
    assert (v1_target / "chatterbox-v1.bin").read_bytes() == b"chatterbox-weights-v1"

    # 4. Tampered artifact fails SHA-256 fail-closed and preserves existing v1 symlink
    m_bad = mirror_dir / "chatterbox-bad.bin"
    m_bad.write_bytes(b"TAMPERED-BYTES")
    publish_package(
        index_path,
        PackageEntry(
            name="chatterbox-turbo",
            kind="model",
            version="1.5.0",
            channel="stable",
            artifact=m_bad.as_uri(),
            sha256=sha_v2,  # does not match m_bad
            metadata={"symlink_path": str(model_link), "atomic_symlink": True},
        ),
        priv_hex,
    )
    mgr.repo_sync()
    with pytest.raises(AwpackError, match="sha256 mismatch"):
        mgr.upgrade(package="chatterbox-turbo", force_apply=True, hardware=hw, use_executors=True, cmd_runner=fake_runner)
    assert model_link.resolve() == v1_target

    # 5. Post-install verification failure on v2 automatically rolls back symlink to v1
    publish_package(
        index_path,
        PackageEntry(
            name="chatterbox-turbo",
            kind="model",
            version="2.0.0",
            channel="stable",
            artifact=m_v2.as_uri(),
            sha256=sha_v2,
            metadata={"symlink_path": str(model_link), "atomic_symlink": True},
        ),
        priv_hex,
    )
    mgr.repo_sync()
    with pytest.raises(AwpackError, match="rolled back"):
        mgr.upgrade(
            package="chatterbox-turbo",
            force_apply=True,
            hardware=hw,
            use_executors=True,
            cmd_runner=fake_runner,
            post_verify=lambda item, path: False,
        )
    assert model_link.resolve() == v1_target
    assert mgr.load_state()["installed"]["chatterbox-turbo"]["version"] == "1.0.0"

    # 6. Passing post_verify succeeds and swaps symlink to v2
    ok_res = mgr.upgrade(
        package="chatterbox-turbo",
        force_apply=True,
        hardware=hw,
        use_executors=True,
        cmd_runner=fake_runner,
        post_verify=lambda item, path: (path / "chatterbox-v2.bin").is_file(),
    )
    assert ok_res["results"][0]["outcome"] == "applied"
    assert (model_link.resolve() / "chatterbox-v2.bin").read_bytes() == b"chatterbox-weights-v2"
    assert mgr.load_state()["installed"]["chatterbox-turbo"]["version"] == "2.0.0"


def test_build_ui_bundle_apply_reload_rollback_and_only_apply(tmp_path: Path):
    """End-to-end kind:ui tarball build, LF normalization, Ed25519 sign, atomic install,
    selective systemd/hyprctl reload, rollback snapshot restore, and only_apply + continue_on_error."""
    import hashlib
    from adk.pack_manager import build_ui_bundle

    priv_hex, pub_hex = generate_signing_keypair()

    # Build a synthetic aitheros-ui/desktop/linux source tree (including CRLF to verify LF normalization)
    def _make_src(ver_tag: str) -> Path:
        root = tmp_path / f"src-{ver_tag}"
        d = root / "desktop" / "linux"
        (d / "hypr-conf.d").mkdir(parents=True, exist_ok=True)
        (d / "environment.d").mkdir(parents=True, exist_ok=True)
        (d / "tokens").mkdir(parents=True, exist_ok=True)
        (d / "aitherone-ui").mkdir(parents=True, exist_ok=True)
        (d / "voice_room").mkdir(parents=True, exist_ok=True)
        (d / "aither-desktop").write_bytes(f"#!/usr/bin/env python3\r\nVER = '{ver_tag}'\r\n".encode())
        (d / "aither-desktop.service").write_bytes(f"[Unit]\r\nDescription=Aither {ver_tag}\r\n".encode())
        (d / "waybar-unified.jsonc").write_bytes(f'{{"ver": "{ver_tag}"}}\r\n'.encode())
        (d / "awnix-user.conf").write_bytes(f"# hypr {ver_tag}\r\n".encode())
        (d / "hypr-conf.d" / "60-awnix-wave12.conf").write_bytes(b"# wave12\r\n")
        (d / "environment.d" / "60-awnix.conf").write_bytes(b"CHROMIUM_USER_FLAGS=--test\r\n")
        (d / "tokens" / "themes_12.json").write_bytes(b'{"aitherium":{}}\r\n')
        (d / "aitherone-ui" / "one.html").write_bytes(b"<html></html>\r\n")
        (d / "voice_room" / "a2a_mesh.py").write_bytes(b"# mesh\r\n")
        (d / "aitherone.desktop").write_bytes(b"[Desktop Entry]\r\nName=AitherOne\r\n")
        # System-only files must NOT be packaged into user-home groups
        (d / "50-awnix-wol.link").write_bytes(b"[Match]\n")
        return root

    out_v1 = tmp_path / "dist-v1"
    b1a = build_ui_bundle(_make_src("v1"), out_v1, version="2026.12.09.1", git_rev="aaa111", signing_key_hex=priv_hex)
    b1b = build_ui_bundle(_make_src("v1"), tmp_path / "dist-v1-repro", version="2026.12.09.1", git_rev="aaa111", signing_key_hex=priv_hex)
    assert b1a["sha256"] == b1b["sha256"], "UI tarball build must be byte-reproducible"
    assert b1a["bundle_signed"] is True and b1a["public_key"] == pub_hex
    assert Path(b1a["sig_path"]).is_file()

    # Fake desktop home with legacy awconnect.conf to verify cleanup
    fake_home = tmp_path / "home-user"
    (fake_home / ".config" / "environment.d").mkdir(parents=True)
    (fake_home / ".config" / "environment.d" / "awconnect.conf").write_text("LEGACY=1\n", encoding="utf-8")

    index_path = tmp_path / "repo-index.json"
    # Publish aitheros-ui v1 + a failing stub package to prove continue_on_error + only_apply
    publish_package(
        index_path,
        PackageEntry(
            name="broken-stub",
            kind="model",
            version="1.0.0",
            channel="stable",
            artifact="file:///nonexistent/stub.bin",
            sha256="0" * 64,
        ),
        priv_hex,
    )
    publish_package(
        index_path,
        PackageEntry(
            name="aitheros-ui",
            kind="ui",
            version="2026.12.09.1",
            channel="stable",
            artifact=Path(b1a["tarball_path"]).as_uri(),
            sha256=b1a["sha256"],
            size_bytes=b1a["size_bytes"],
            metadata={
                "target_homes": [str(fake_home)],
                "restart_units": list(b1a["restart_units"]),
            },
        ),
        priv_hex,
    )

    cfg_path = tmp_path / "awpack.yaml"
    save_config(
        AwpackConfig(
            profile="aitherium-fleet",
            auto_apply="stage",
            repos=[RepoEntry(id="aitherium-official", url=index_path.as_uri(), public_key=pub_hex)],
            include=["*"],
            overrides={"ui:aitheros-ui": {"auto_apply": "apply"}},
        ),
        cfg_path,
    )
    mgr = AwpackManager(config_path=cfg_path, state_dir=tmp_path / "state")
    mgr.repo_sync()

    invoked: list[list[str]] = []

    def fake_runner(argv: list[str]) -> tuple[int, str]:
        invoked.append(list(argv))
        if "is-active" in argv:
            return 0, "active"
        return 0, "ok"

    hw = HostHardware(arch="x86_64", cuda_arch="", vram_gb=0.0, os_family="linux")
    res1 = mgr.upgrade(
        hardware=hw,
        use_executors=True,
        cmd_runner=fake_runner,
        continue_on_error=True,
        only_apply=True,
    )
    by_name = {r["name"]: r for r in res1["results"]}
    assert by_name["broken-stub"]["outcome"] == "skipped:stage"
    assert by_name["aitheros-ui"]["outcome"] == "applied"

    bin_dst = fake_home / ".local" / "bin" / "aither-desktop"
    assert bin_dst.is_file()
    raw_bin = bin_dst.read_bytes()
    assert b"\r\n" not in raw_bin and b"VER = 'v1'" in raw_bin
    assert (bin_dst.stat().st_mode & 0o111) != 0
    assert (fake_home / ".local" / "bin" / "voice_room" / "a2a_mesh.py").is_file()
    assert (fake_home / ".config" / "waybar" / "waybar-unified.jsonc").is_file()
    assert (fake_home / ".config" / "hypr" / "awnix-user.conf").is_file()
    assert not (fake_home / ".config" / "environment.d" / "awconnect.conf").exists()
    assert any("daemon-reload" in cmd for cmd in invoked)
    assert any("aither-desktop.service" in cmd and "restart" in cmd for cmd in invoked)
    assert any("awnix-waybar-top.service" in cmd and "restart" in cmd for cmd in invoked)
    assert any("hyprctl" in cmd and "reload" in cmd for cmd in invoked)

    # Upgrade to v2 and verify rollback --execute restores exact v1 bytes on disk
    out_v2 = tmp_path / "dist-v2"
    b2 = build_ui_bundle(_make_src("v2"), out_v2, version="2026.12.09.2", git_rev="bbb222", signing_key_hex=priv_hex)
    publish_package(
        index_path,
        PackageEntry(
            name="aitheros-ui",
            kind="ui",
            version="2026.12.09.2",
            channel="stable",
            artifact=Path(b2["tarball_path"]).as_uri(),
            sha256=b2["sha256"],
            size_bytes=b2["size_bytes"],
            metadata={"target_homes": [str(fake_home)], "restart_units": list(b2["restart_units"])},
        ),
        priv_hex,
    )
    mgr.repo_sync()
    res2 = mgr.upgrade(package="aitheros-ui", hardware=hw, use_executors=True, cmd_runner=fake_runner)
    assert res2["results"][0]["outcome"] == "applied"
    assert b"VER = 'v2'" in bin_dst.read_bytes()

    rb = mgr.rollback("aitheros-ui", use_executors=True, cmd_runner=fake_runner)
    assert rb["from_version"] == "2026.12.09.2"
    assert rb["to_version"] == "2026.12.09.1"
    assert b"VER = 'v1'" in bin_dst.read_bytes()

    # Toolpack awpatch URL download + verify/apply dispatch
    ap_file = tmp_path / "awpatch.live-rules-0.1.0.awpack"
    ap_file.write_bytes(b"signed-awpatch-archive")
    ap_sha = hashlib.sha256(ap_file.read_bytes()).hexdigest()
    publish_package(
        index_path,
        PackageEntry(
            name="awpatch.live-rules",
            kind="toolpack",
            version="0.1.0",
            channel="stable",
            artifact=ap_file.as_uri(),
            sha256=ap_sha,
            metadata={"awpatch_bundle_id": "mpb-test", "inner_awseal_public_key": "a" * 64},
        ),
        priv_hex,
    )
    mgr.repo_sync()
    invoked.clear()
    res_ap = mgr.upgrade(
        package="awpatch.live-rules",
        force_apply=True,
        hardware=hw,
        use_executors=True,
        cmd_runner=fake_runner,
    )
    assert res_ap["results"][0]["outcome"] == "applied"
    assert any(cmd[:2] == ["awpatch", "verify"] for cmd in invoked)
    assert any(cmd[:2] == ["awpatch", "apply"] and "--local-only" in cmd for cmd in invoked)


def test_awpatch_preserves_legacy_dot_mode_json_enforce(tmp_path: Path, monkeypatch):
    """P1 #7: legacy /etc/aither/microsec-rules.mode.json (dot) with {"mode": "enforce"}
    must stay 'enforce' across awpatch apply — both when awpatch_mode is omitted and
    when metadata specifies 'audit'."""
    import hashlib
    import adk.pack_manager as pack_manager

    # Default candidate list covers canonical state, legacy dash, and legacy dot files.
    default_candidates = pack_manager._awpatch_mode_candidates()
    assert default_candidates == (
        Path("/etc/aither/.microsec-rules.awpatch-state.json"),
        Path("/etc/aither/microsec-rules-mode.json"),
        Path("/etc/aither/microsec-rules.mode.json"),
    )

    etc_dir = tmp_path / "etc" / "aither"
    etc_dir.mkdir(parents=True)
    legacy_dot_mode = etc_dir / "microsec-rules.mode.json"
    legacy_dot_mode.write_text(json.dumps({"mode": "enforce"}), encoding="utf-8")
    monkeypatch.setattr(pack_manager, "_AWPATCH_POLICY_DIR", etc_dir / "microsec-rules")

    priv_hex, pub_hex = generate_signing_keypair()
    index_path = tmp_path / "repo-index.json"
    ap_v1 = tmp_path / "awpatch.live-rules-0.2.0.awpack"
    ap_v1.write_bytes(b"signed-awpatch-archive-v1")
    ap_v1_sha = hashlib.sha256(ap_v1.read_bytes()).hexdigest()

    publish_package(
        index_path,
        PackageEntry(
            name="awpatch.live-rules",
            kind="toolpack",
            version="0.2.0",
            channel="stable",
            artifact=ap_v1.as_uri(),
            sha256=ap_v1_sha,
            metadata={"awpatch_bundle_id": "mpb-v1"},
        ),
        priv_hex,
    )

    cfg_path = tmp_path / "awpack.yaml"
    save_config(
        AwpackConfig(
            profile="aitherium-fleet",
            auto_apply="apply",
            repos=[RepoEntry(id="aitherium-official", url=index_path.as_uri(), public_key=pub_hex)],
            include=["toolpack:awpatch.live-rules"],
        ),
        cfg_path,
    )
    mgr = AwpackManager(config_path=cfg_path, state_dir=tmp_path / "state")
    mgr.repo_sync()

    invoked: list[list[str]] = []

    def fake_runner(argv: list[str]) -> tuple[int, str]:
        invoked.append(list(argv))
        return 0, "ok"

    hw = HostHardware(arch="x86_64", cuda_arch="", vram_gb=0.0, os_family="linux")

    # 1. No explicit awpatch_mode -> preserves 'enforce' from legacy microsec-rules.mode.json
    res1 = mgr.upgrade(package="awpatch.live-rules", force_apply=True, hardware=hw, use_executors=True, cmd_runner=fake_runner)
    assert res1["results"][0]["outcome"] == "applied"
    apply_cmds_1 = [cmd for cmd in invoked if cmd[:2] == ["awpatch", "apply"]]
    assert len(apply_cmds_1) == 1
    assert apply_cmds_1[0][apply_cmds_1[0].index("--mode") + 1] == "enforce"

    # 2. Metadata says awpatch_mode='audit' -> still refuses to downgrade active 'enforce'
    ap_v2 = tmp_path / "awpatch.live-rules-0.2.1.awpack"
    ap_v2.write_bytes(b"signed-awpatch-archive-v2")
    ap_v2_sha = hashlib.sha256(ap_v2.read_bytes()).hexdigest()
    publish_package(
        index_path,
        PackageEntry(
            name="awpatch.live-rules",
            kind="toolpack",
            version="0.2.1",
            channel="stable",
            artifact=ap_v2.as_uri(),
            sha256=ap_v2_sha,
            metadata={"awpatch_bundle_id": "mpb-v2", "awpatch_mode": "audit"},
        ),
        priv_hex,
    )
    mgr.repo_sync()
    invoked.clear()
    res2 = mgr.upgrade(package="awpatch.live-rules", force_apply=True, hardware=hw, use_executors=True, cmd_runner=fake_runner)
    assert res2["results"][0]["outcome"] == "applied"
    apply_cmds_2 = [cmd for cmd in invoked if cmd[:2] == ["awpatch", "apply"]]
    assert len(apply_cmds_2) == 1
    assert apply_cmds_2[0][apply_cmds_2[0].index("--mode") + 1] == "enforce"

    # 3. Canonical .microsec-rules.awpatch-state.json takes precedence when present
    (etc_dir / ".microsec-rules.awpatch-state.json").write_text(json.dumps({"mode": "audit"}), encoding="utf-8")
    ap_v3 = tmp_path / "awpatch.live-rules-0.2.2.awpack"
    ap_v3.write_bytes(b"signed-awpatch-archive-v3")
    ap_v3_sha = hashlib.sha256(ap_v3.read_bytes()).hexdigest()
    publish_package(
        index_path,
        PackageEntry(
            name="awpatch.live-rules",
            kind="toolpack",
            version="0.2.2",
            channel="stable",
            artifact=ap_v3.as_uri(),
            sha256=ap_v3_sha,
            metadata={"awpatch_bundle_id": "mpb-v3"},
        ),
        priv_hex,
    )
    mgr.repo_sync()
    invoked.clear()
    res3 = mgr.upgrade(package="awpatch.live-rules", force_apply=True, hardware=hw, use_executors=True, cmd_runner=fake_runner)
    assert res3["results"][0]["outcome"] == "applied"
    apply_cmds_3 = [cmd for cmd in invoked if cmd[:2] == ["awpatch", "apply"]]
    assert len(apply_cmds_3) == 1
    assert apply_cmds_3[0][apply_cmds_3[0].index("--mode") + 1] == "audit"
