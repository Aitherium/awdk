"""Tests for adk node provision (--role fleet|customer) and adk node verify --delivery."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Sequence, Tuple

import pytest

from adk.node_provision import (
    build_provision_plan,
    execute_provision_plan,
    load_tenant_manifest,
    verify_delivery,
)


def _seed_clean_host(tmp_path: Path, customer: str = "jmorse", support: str = "wzns"):
    etc = tmp_path / "etc"
    home = tmp_path / "home"
    share = tmp_path / "usr_share"

    (etc / "greetd").mkdir(parents=True)
    (etc / "greetd" / "config.toml").write_text(
        f'[terminal]\nvt = 1\n\n[initial_session]\ncommand = "awnix-session"\nuser = "{customer}"\n',
        encoding="utf-8",
    )
    (share / "icons" / "Papirus").mkdir(parents=True)
    (home / customer / ".config" / "gtk-3.0").mkdir(parents=True)
    (home / customer / ".config" / "gtk-3.0" / "settings.ini").write_text(
        "[Settings]\ngtk-icon-theme-name=Papirus\n", encoding="utf-8"
    )
    icons = home / customer / ".local" / "share" / "awnix" / "icons"
    icons.mkdir(parents=True)
    for name in ("aither", "browser", "files", "awsh", "discord"):
        (icons / f"{name}.svg").write_text("<svg/>", encoding="utf-8")

    (home / support / ".aither").mkdir(parents=True)
    (home / support / ".aither" / "auth.json").write_text(
        json.dumps({"active_profile": "default", "profiles": {"default": {"access_token": "tok"}}}),
        encoding="utf-8",
    )
    (home / customer / ".config" / "Desk" / "device").mkdir(parents=True)
    (home / customer / ".config" / "Desk" / "device" / "connect-shown").write_text("1796510000000\n", encoding="utf-8")
    return etc, home, share


def _clean_runner(argv: Sequence[str], _timeout: int = 15) -> Tuple[int, str]:
    cmd = " ".join(argv)
    if "loginctl show-user" in cmd:
        return 0, "Linger=yes"
    if "list-units" in cmd:
        return 0, ""
    if "is-active awnix-rc.service" in cmd:
        return 0, "active"
    return 0, "ok"


def test_verify_delivery_passes_on_clean_host(tmp_path: Path):
    etc, home, share = _seed_clean_host(tmp_path)
    rc, checks = verify_delivery(
        customer_user="jmorse",
        support_user="wzns",
        expected_hostname="garg0",
        home_root=home,
        etc_root=etc,
        usr_share_root=share,
        hostname_fn=lambda: "garg0",
        run_fn=_clean_runner,
    )
    assert rc == 0, [(c.id, c.ok, c.detail) for c in checks]
    assert {c.id for c in checks} == {
        "DELIV001", "DELIV002", "DELIV003", "DELIV004", "DELIV005", "DELIV006", "DELIV007", "DELIV008"
    }


def test_verify_delivery_catches_every_blocker(tmp_path: Path):
    etc, home, share = _seed_clean_host(tmp_path)

    # Break DELIV002 (greetd still on wzns), DELIV004 (Papirus-Dark missing), DELIV005 (no icons), DELIV007 (empty auth)
    (etc / "greetd" / "config.toml").write_text('[initial_session]\nuser = "wzns"\n', encoding="utf-8")
    (home / "jmorse" / ".config" / "gtk-3.0" / "settings.ini").write_text(
        "[Settings]\ngtk-icon-theme-name=Papirus-Dark\n", encoding="utf-8"
    )
    for f in (home / "jmorse" / ".local" / "share" / "awnix" / "icons").glob("*.svg"):
        f.unlink()
    (home / "wzns" / ".aither" / "auth.json").write_text(json.dumps({"profiles": {}}), encoding="utf-8")
    (home / "jmorse" / ".config" / "Desk" / "device" / "connect-shown").unlink()

    def failing_runner(argv: Sequence[str], _timeout: int = 15) -> Tuple[int, str]:
        cmd = " ".join(argv)
        if "loginctl show-user" in cmd:
            return 0, "Linger=no"
        if "list-units" in cmd:
            return 0, "awnix-stt.service loaded activating auto-restart"
        if "is-active awnix-rc.service" in cmd:
            return 3, "inactive"
        return 0, ""

    rc, checks = verify_delivery(
        customer_user="jmorse",
        support_user="wzns",
        home_root=home,
        etc_root=etc,
        usr_share_root=share,
        hostname_fn=lambda: "awnix-laptop",
        run_fn=failing_runner,
    )
    assert rc == 1
    failed_ids = {c.id for c in checks if not c.ok}
    assert failed_ids == {
        "DELIV001", "DELIV002", "DELIV003", "DELIV004", "DELIV005", "DELIV006", "DELIV007", "DELIV008"
    }


def test_provision_fleet_plan_joins_headscale():
    plan = build_provision_plan(role="fleet", hostname="awnix1")
    ids = [s.id for s in plan]
    assert ids == ["hostname", "mesh-join", "awnix-rc"]
    assert "join" in plan[1].command


def test_provision_customer_plan_excludes_headscale_and_syncs_desktop(tmp_path: Path):
    etc, home, share = _seed_clean_host(tmp_path)
    # Simulate fresh unpatched customer home + greetd still on wzns
    (etc / "greetd" / "config.toml").write_text('[initial_session]\nuser = "wzns"\n', encoding="utf-8")
    (home / "jmorse" / ".config" / "gtk-3.0" / "settings.ini").write_text(
        "[Settings]\ngtk-icon-theme-name=Papirus-Dark\n", encoding="utf-8"
    )
    # Seed icons on support user wzns instead of jmorse
    for f in (home / "jmorse" / ".local" / "share" / "awnix" / "icons").glob("*.svg"):
        f.unlink()
    (home / "jmorse" / ".local" / "share" / "awnix" / "icons").rmdir()
    src_icons = home / "wzns" / ".local" / "share" / "awnix" / "icons"
    src_icons.mkdir(parents=True)
    for name in ("aither", "browser", "files", "awsh", "discord"):
        (src_icons / f"{name}.svg").write_text("<svg/>", encoding="utf-8")

    plan = build_provision_plan(role="customer", hostname="garg0", customer_user="jmorse", support_user="wzns")
    assert "mesh-join" not in [s.id for s in plan]
    rc, res = execute_provision_plan(
        plan,
        dry_run=False,
        run_fn=lambda argv, _t: (0, "ok"),
        home_root=home,
        etc_root=etc,
        usr_share_root=share,
    )
    assert rc == 0, [(r.id, r.status, r.detail) for r in res]
    assert 'user = "jmorse"' in (etc / "greetd" / "config.toml").read_text(encoding="utf-8")
    assert "gtk-icon-theme-name=Papirus" in (
        home / "jmorse" / ".config" / "gtk-3.0" / "settings.ini"
    ).read_text(encoding="utf-8")
    assert (
        home / "jmorse" / ".config" / "systemd" / "user" / "graphical-session.target.wants" / "awnix-waybar-bottom.service"
    ).is_symlink()
    assert len(list((home / "jmorse" / ".local" / "share" / "awnix" / "icons").glob("*.svg"))) == 5
    assert (home / "jmorse" / ".config" / "Desk" / "device" / "connect-shown").is_file()


def test_load_tenant_manifests_garg_and_aitherium(tmp_path: Path):
    try:
        garg = load_tenant_manifest("garg")
        fleet = load_tenant_manifest("aitherium")
    except FileNotFoundError:
        # Standalone awdk checkouts do not bundle host tenant manifests; verify
        # manifest loading & typing against an explicit tenants_dir fixture.
        (tmp_path / "garg.yaml").write_text(
            "\n".join(
                [
                    "brand: GargBot",
                    "role: customer",
                    "customer_user: jmorse",
                    "theme: gargbot",
                    "default_model: bonsai2.5-27b-5070",
                    "gpu_model: Ternary-Bonsai-2.5-27B-PTQ1_0.gguf",
                    "gpu_mmproj: Ternary-Bonsai-2.5-27B-mmproj-Q8_0.gguf",
                    "join_headscale_mesh: false",
                    "skip_connect_wizard: true",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        (tmp_path / "aitherium.yaml").write_text(
            "\n".join(
                [
                    "role: fleet",
                    "join_headscale_mesh: true",
                    "default_model: aitherzeal-35b-v2",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        garg = load_tenant_manifest("garg", tenants_dir=tmp_path)
        fleet = load_tenant_manifest("aitherium", tenants_dir=tmp_path)

    assert garg["brand"] == "GargBot"
    assert garg["role"] == "customer"
    assert garg["customer_user"] == "jmorse"
    assert garg["theme"] == "gargbot"
    assert garg["default_model"] == "bonsai2.5-27b-5070"
    assert garg["gpu_model"] == "Ternary-Bonsai-2.5-27B-PTQ1_0.gguf"
    assert garg["gpu_mmproj"] == "Ternary-Bonsai-2.5-27B-mmproj-Q8_0.gguf"
    assert garg["join_headscale_mesh"] is False
    assert garg["skip_connect_wizard"] is True

    assert fleet["role"] == "fleet"
    assert fleet["join_headscale_mesh"] is True
    assert fleet["default_model"] == "aitherzeal-35b-v2"


def test_verify_delivery_accepts_paired_node_auth_without_user_auth_json(tmp_path: Path):
    etc, home, share = _seed_clean_host(tmp_path)
    (home / "wzns" / ".aither" / "auth.json").unlink()
    (home / "wzns" / ".aither" / "node_auth.json").write_text(
        json.dumps(
            {
                "node_id": "adk-paired-garg-01",
                "enrolled_via": "pairing-code",
                "bearer_token": "tok_device_scoped_only",
            }
        ),
        encoding="utf-8",
    )
    rc, checks = verify_delivery(
        customer_user="jmorse",
        support_user="wzns",
        expected_hostname="garg0",
        home_root=home,
        etc_root=etc,
        usr_share_root=share,
        hostname_fn=lambda: "garg0",
        run_fn=_clean_runner,
    )
    assert rc == 0, [(c.id, c.ok, c.detail) for c in checks]
    deliv7 = next(c for c in checks if c.id == "DELIV007")
    assert deliv7.ok and "paired node" in deliv7.detail
