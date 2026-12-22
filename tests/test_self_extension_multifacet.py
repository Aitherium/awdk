"""Wave 4A: Multi-Facet AWDK Self-Extension tests.

Covers:
1. All 5 pack_author scaffold/validate/build kinds (toolpack, skillpack, agent, app, bundle)
   with strict static validation (zero user code execution) and deterministic builds.
2. Creator Mode lifecycle tools: aw_pack_new (all 5 kinds), aw_pack_test (static + pytest +
   awnix-ext check), aw_pack_build, approval-gated aw_pack_publish (dry-run + Stripe Connect
   payout gate + live submit), and multi-facet aw_pack_on/off/active.
3. Creator Mode default-on behavior on standard interactive AitherAgent (builtin_tools=True)
   with AITHER_CREATOR_MODE=0/false/off override and bare builtin_tools=False preservation.
4. CLI commands: `adk pack new --kind ...`, `adk skills new|validate|publish`,
   and `adk creator status|onboard|earnings` (human & `--json`).
"""

from __future__ import annotations

import hashlib
import json
import os
import tarfile
import types
from pathlib import Path
from typing import Any, List

import httpx
import pytest
import yaml

from adk import cli, creator
from adk import pack_author as pa
from adk.approval import needs_approval, set_runtime_gates

_RealClient = httpx.Client


# ---------------------------------------------------------------------------
# 1. pack_author: 5 kinds scaffold, static validate (zero execution), build
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["toolpack", "skillpack", "agent", "app", "bundle"])
def test_scaffold_validate_and_deterministic_build_all_five_kinds(tmp_path: Path, kind: str):
    pid = f"dev.my{kind}"
    pack = pa.scaffold(pid, tmp_path, author="tester", kind=kind)
    assert pack.is_dir()

    rep = pa.validate(pack)
    assert rep.ok, f"{kind} failed validation: {rep.findings}"

    if kind == "toolpack":
        assert (pack / ".toolpack.yaml").is_file()
        assert (pack / "tools.py").is_file()
        assert (pack / "tests" / "test_pack.py").is_file()
    else:
        mf = yaml.safe_load((pack / "pack.yaml").read_text("utf-8"))
        assert mf["schema"] == "aither.pack/v2"
        expected_manifest_kind = "ui" if kind == "app" else kind
        assert mf["kind"] == expected_manifest_kind
        assert mf["id"] == pid

    if kind == "skillpack":
        assert (pack / "SKILL.md").is_file()
        assert (pack / "tests" / "test_skill.py").is_file()
    elif kind == "agent":
        assert (pack / "agent.yaml").is_file()
        assert (pack / "SOUL.md").is_file()
        assert (pack / "brain_pack.yaml").is_file()
        assert (pack / "skills").is_dir()
        assert (pack / "tests" / "test_agent.py").is_file()
    elif kind == "app":
        ext = json.loads((pack / "extension.json").read_text("utf-8"))
        assert ext["schema"] == 1
        assert ext["runtime"] == "web"
        assert ext["entry"] == "ui/index.html"
        assert ext["app_id"]
        assert isinstance(ext["capabilities"], list)
        assert (pack / "ui" / "index.html").is_file()
        assert (pack / "tests" / "test_app.py").is_file()
    elif kind == "bundle":
        mf = yaml.safe_load((pack / "pack.yaml").read_text("utf-8"))
        assert set(mf["provides"].keys()) >= {"tools", "skills", "agents", "ui_extensions"}
        for rel in (
            ".toolpack.yaml",
            "__init__.py",
            "tools.py",
            "SKILL.md",
            "agent.yaml",
            "SOUL.md",
            "brain_pack.yaml",
            "extension.json",
            "ui/index.html",
            "tests/test_bundle.py",
        ):
            assert (pack / rel).is_file(), f"missing {rel} in bundle"

    # Reproducible deterministic build
    b1 = pa.build(pack, tmp_path / f"dist1-{kind}")
    for p in pack.rglob("*"):
        if p.is_file():
            os.utime(p, (1000, 1000))
    b2 = pa.build(pack, tmp_path / f"dist2-{kind}")
    assert b1.sha256 == b2.sha256
    assert hashlib.sha256(b1.tarball.read_bytes()).hexdigest() == b1.sha256
    with tarfile.open(b1.tarball) as tf:
        names = tf.getnames()
    if kind == "bundle":
        prefix = f"{pid}-0.1.0/"
        for expected in (
            "pack.yaml",
            ".toolpack.yaml",
            "tools.py",
            "SKILL.md",
            "agent.yaml",
            "SOUL.md",
            "extension.json",
            "ui/index.html",
        ):
            assert f"{prefix}{expected}" in names, f"{expected} missing from bundle tarball"


def test_validate_executes_zero_user_code_across_kinds(tmp_path: Path):
    sentinel = tmp_path / "pwned.txt"
    bundle = pa.scaffold("dev.safe", tmp_path, kind="bundle")
    # Plant top-level side effects that would trigger if anything imported the pack
    (bundle / "__init__.py").write_text(
        f"from pathlib import Path\nPath({str(sentinel)!r}).write_text('ran')\n"
        "def register(registry):\n    return 0\n",
        encoding="utf-8",
    )
    (bundle / "tools.py").write_text(
        "raise RuntimeError('must never execute during validate')\n",
        encoding="utf-8",
    )
    rep = pa.validate(bundle)
    assert rep.ok, rep.findings
    assert not sentinel.exists()


def _codes(rep: pa.Report) -> set[str]:
    return {f.code for f in rep.findings}


def test_validate_catches_multifacet_defects(tmp_path: Path):
    # Bad pack.yaml schema / kind -> PKA010
    sp = pa.scaffold("dev.badskill", tmp_path, kind="skillpack")
    (sp / "pack.yaml").write_text(
        "schema: wrong/v1\nkind: alien\nid: dev.badskill\n"
        "name: X\nversion: 0.1.0\ndescription: d\n",
        encoding="utf-8",
    )
    assert "PKA010" in _codes(pa.validate(sp))

    # Bad SKILL.md frontmatter -> PKA011
    sp2 = pa.scaffold("dev.nofm", tmp_path, kind="skillpack")
    (sp2 / "SKILL.md").write_text("# No frontmatter here\n", encoding="utf-8")
    assert "PKA011" in _codes(pa.validate(sp2))

    # Bad agent.yaml -> PKA012
    ag = pa.scaffold("dev.badagent", tmp_path, kind="agent")
    (ag / "SOUL.md").unlink()
    (ag / "agent.yaml").write_text("name: onlyname\n", encoding="utf-8")
    assert "PKA012" in _codes(pa.validate(ag))

    # Bad extension.json -> PKA013 (bare localhost collision, wrong schema, missing entry)
    app = pa.scaffold("dev.badapp", tmp_path, kind="app")
    (app / "extension.json").write_text(
        json.dumps({
            "schema": 2,
            "id": "INVALID ID",
            "name": "Bad",
            "role": "invalid",
            "runtime": "invalid",
            "entry": "../escape.html",
            "app_id": "chrome-127.0.0.1__-Default",
            "capabilities": ["BAD CAP"],
        }),
        encoding="utf-8",
    )
    assert "PKA013" in _codes(pa.validate(app))

    # Empty bundle provides -> PKA014
    bnd = pa.scaffold("dev.emptybundle", tmp_path, kind="bundle")
    (bnd / "pack.yaml").write_text(
        "schema: aither.pack/v2\nkind: bundle\nid: dev.emptybundle\n"
        "name: Empty\nversion: 0.1.0\ndescription: d\nprovides: {}\n",
        encoding="utf-8",
    )
    assert "PKA014" in _codes(pa.validate(bnd))


# ---------------------------------------------------------------------------
# 2. Creator Mode tools: new, test, build, approval-gated publish, on/off
# ---------------------------------------------------------------------------


@pytest.fixture
def creator_env(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("AITHER_EMBED_AUTODEPLOY", "0")
    monkeypatch.setenv("AITHER_TYPED_MEMORY", "false")
    monkeypatch.setenv("AITHER_CREATOR_PACKS_DIR", str(tmp_path / "creator"))
    monkeypatch.setenv("AITHER_CREATOR_MODE", "1")
    import adk.private_companion as pc

    monkeypatch.setattr(pc, "get_companion_vault", lambda *a, **k: None, raising=False)
    yield tmp_path
    set_runtime_gates("creator-multi", ())
    set_runtime_gates("creator-default-on", ())
    set_runtime_gates("creator-disabled", ())
    set_runtime_gates("creator-bare", ())


def _make_agent(name: str = "creator-multi", *, builtin_tools: bool = False):
    from adk.agent import AitherAgent

    return AitherAgent(name=name, load_packs=False, builtin_tools=builtin_tools)


async def _call(agent: Any, tool: str, **args: Any) -> dict[str, Any]:
    return json.loads(await agent._tools.execute(tool, args))


def test_both_aw_pack_on_and_aw_pack_publish_are_approval_gated(creator_env):
    assert "aw_pack_on" in creator.GATED
    assert "aw_pack_publish" in creator.GATED
    agent = _make_agent()
    assert needs_approval(agent.name, "aw_pack_on") is True
    assert needs_approval(agent.name, "aw_pack_publish") is True
    assert needs_approval(agent.name, "aw_pack_test") is False
    assert needs_approval(agent.name, "aw_pack_build") is False
    assert needs_approval(agent.name, "aw_pack_validate") is False


@pytest.mark.asyncio
async def test_creator_new_test_build_and_multifacet_activate_all_kinds(creator_env: Path):
    agent = _make_agent()
    tool_names = {t.name for t in agent._tools.list_tools()}
    assert {
        "aw_pack_new",
        "aw_pack_read",
        "aw_pack_write",
        "aw_pack_validate",
        "aw_pack_test",
        "aw_pack_build",
        "aw_pack_publish",
        "aw_pack_on",
        "aw_pack_off",
        "aw_pack_active",
    } <= tool_names

    # Test all 5 kinds through new -> test -> build -> on -> active -> off
    for kind in ("toolpack", "skillpack", "agent", "app", "bundle"):
        pid = f"tester.k{kind}"
        made = await _call(agent, "aw_pack_new", pack_id=pid, kind=kind)
        assert made["pack_id"] == pid
        assert "error" not in made

        tested = await _call(agent, "aw_pack_test", pack_id=pid)
        assert tested["ok"] is True, f"{kind} aw_pack_test failed: {tested}"
        assert tested["validation"]["ok"] is True
        assert tested["pytest"]["ran"] is True and tested["pytest"]["ok"] is True
        if kind in ("app", "bundle"):
            assert tested["extension_check"]["ok"] is True

        built = await _call(agent, "aw_pack_build", pack_id=pid)
        assert built["ok"] is True, built
        assert Path(built["tarball"]).is_file()
        assert Path(built["sha256_path"]).is_file()
        assert len(built["sha256"]) == 64

        on = await _call(agent, "aw_pack_on", pack_id=pid)
        assert "error" not in on, on
        if kind == "toolpack":
            assert f"k{kind}_echo" in on["tools"]
        elif kind == "skillpack":
            assert on["skills"]
            assert agent._tools.get("load_pack_skill") is not None
        elif kind == "agent":
            assert on["agent_dir"] and (Path(on["agent_dir"]) / "agent.yaml").is_file()
        elif kind == "app":
            assert on["extension_dir"] and (Path(on["extension_dir"]) / "extension.json").is_file()
        elif kind == "bundle":
            assert f"k{kind}_echo" in on["tools"]
            assert on["skills"]
            assert on["agent_dir"] and (Path(on["agent_dir"]) / "agent.yaml").is_file()
            assert on["extension_dir"] and (Path(on["extension_dir"]) / "extension.json").is_file()

        off = await _call(agent, "aw_pack_off", pack_id=pid)
        assert off["pack"] == pid
        if on.get("agent_dir"):
            assert not Path(on["agent_dir"]).exists()
        if on.get("extension_dir"):
            assert not Path(on["extension_dir"]).exists()

    assert await _call(agent, "aw_pack_active") == []


class _FakeMarketplace:
    def __init__(self) -> None:
        self.calls: List[httpx.Request] = []
        self.payout_connected = False
        self.payouts_enabled = False
        self.submitted_bodies: list[dict[str, Any]] = []
        self.uploaded_bytes: bytes = b""

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        path = request.url.path
        if path.endswith("/publisher/me"):
            return httpx.Response(200, json={
                "status": "approved",
                "can_publish": True,
                "is_moderator": False,
                "referral_code": "REF42",
                "publisher": {"id": "pub-1", "name": "Dev", "status": "approved"},
            })
        if path.endswith("/payout/connect/status"):
            if self.payout_connected:
                return httpx.Response(200, json={
                    "connected": True,
                    "account_id": "acct_creator_123",
                    "charges_enabled": True,
                    "payouts_enabled": self.payouts_enabled,
                    "details_submitted": True,
                })
            return httpx.Response(200, json={"connected": False, "payouts_enabled": False})
        if path.endswith("/payout/connect"):
            return httpx.Response(200, json={
                "ok": True,
                "account_id": "acct_creator_123",
                "url": "https://connect.stripe.com/setup/e/acct_creator_123/test",
                "expires_at": 1900000000,
            })
        if path.endswith("/my/earnings"):
            return httpx.Response(200, json={
                "publisher_id": "pub-1",
                "publisher_share": 0.80,
                "total_earned_cents": 4000,
                "pending_cents": 1600,
                "paid_cents": 2400,
                "sales_count": 5,
                "min_payout_cents": 1000,
                "recent_purchases": [],
                "payouts": [{"id": "po_1", "amount_cents": 2400, "status": "paid"}],
            })
        if path.endswith("/submit"):
            body = json.loads(request.content)
            self.submitted_bodies.append(body)
            return httpx.Response(201, json={
                "ok": True,
                "listing": {"id": "comm.live1", "status": "pending", "kind": body["kind"]},
            })
        if path.endswith("/upload"):
            raw = request.content
            start = raw.index(b"\r\n\r\n") + 4
            end = raw.rindex(b"\r\n--")
            self.uploaded_bytes = raw[start:end]
            return httpx.Response(200, json={
                "ok": True,
                "sha256": hashlib.sha256(self.uploaded_bytes).hexdigest(),
                "signed": True,
                "listing": {"status": "pending"},
                "scan": {"decision": "clean"},
            })
        return httpx.Response(404, json={"detail": f"unhandled {path}"})


@pytest.fixture
def mock_genesis(monkeypatch) -> _FakeMarketplace:
    fake = _FakeMarketplace()

    def _client(*a, **k) -> httpx.Client:
        k.pop("transport", None)
        return _RealClient(transport=httpx.MockTransport(fake.handler), **k)

    monkeypatch.setattr(httpx, "Client", _client)
    monkeypatch.setenv("AITHER_GENESIS_URL", "https://genesis.test")
    monkeypatch.setenv("AITHER_API_KEY", "test-creator-token")
    monkeypatch.setattr(cli, "_get_genesis_url", lambda: "https://genesis.test")
    monkeypatch.setattr(cli, "load_saved_config", lambda: {"api_key": "test-creator-token"})
    return fake


@pytest.mark.asyncio
async def test_aw_pack_publish_dry_run_payout_gate_and_live_submit(
    creator_env, mock_genesis: _FakeMarketplace
):
    agent = _make_agent()
    await _call(agent, "aw_pack_new", pack_id="tester.paidpack", kind="bundle")

    # 1. Dry-run preview includes exact manifest, sha256, kind, price, and 80% creator share
    dry = await _call(
        agent,
        "aw_pack_publish",
        pack_id="tester.paidpack",
        summary="Multi-facet test bundle",
        one_time_cents=2500,
        dry_run=True,
    )
    assert dry["ok"] is True and dry["dry_run"] is True
    assert dry["kind"] == "bundle"
    assert dry["manifest"]["schema"] == "aither.pack/v2"
    assert len(dry["sha256"]) == 64
    assert dry["one_time_cents"] == 2500
    assert dry["creator_share_pct"] == 80
    assert dry["creator_one_time_cents"] == 2000
    assert mock_genesis.calls == []

    # 2. Priced live publish without Stripe Connect -> actionable warning + onboarding_url
    mock_genesis.payout_connected = False
    blocked = await _call(
        agent,
        "aw_pack_publish",
        pack_id="tester.paidpack",
        summary="Multi-facet test bundle",
        one_time_cents=2500,
        dry_run=False,
    )
    assert blocked["ok"] is False
    assert blocked["error"] == "payout_not_connected"
    assert "80%" in blocked["warning"]
    assert blocked["onboarding_url"].startswith("https://connect.stripe.com/")
    assert blocked["next"] == "adk creator onboard"
    assert mock_genesis.submitted_bodies == []

    # 3. Priced live publish when Stripe Connect IS connected & payouts_enabled -> submits & uploads
    mock_genesis.payout_connected = True
    mock_genesis.payouts_enabled = True
    live = await _call(
        agent,
        "aw_pack_publish",
        pack_id="tester.paidpack",
        summary="Multi-facet test bundle",
        one_time_cents=2500,
        dry_run=False,
    )
    assert live["ok"] is True
    assert live["listing_id"] == "comm.live1"
    assert live["kind"] == "bundle"
    assert live["signed"] is True
    assert live["creator_share_pct"] == 80
    assert mock_genesis.submitted_bodies[-1]["one_time_cents"] == 2500
    assert hashlib.sha256(mock_genesis.uploaded_bytes).hexdigest() == live["sha256"]


# ---------------------------------------------------------------------------
# 3. Creator Mode default-on on standard agents & explicit opt-out
# ---------------------------------------------------------------------------


def test_agent_creator_mode_default_on_and_opt_out(monkeypatch, creator_env):
    # Unset AITHER_CREATOR_MODE: ON by default for standard interactive agents (builtin_tools=True)
    monkeypatch.delenv("AITHER_CREATOR_MODE", raising=False)
    std = _make_agent(name="creator-default-on", builtin_tools=True)
    assert std._tools.get("aw_pack_new") is not None
    assert std._tools.get("aw_pack_test") is not None
    assert std._tools.get("aw_pack_build") is not None
    assert std._tools.get("aw_pack_publish") is not None
    assert needs_approval(std.name, "aw_pack_on") is True
    assert needs_approval(std.name, "aw_pack_publish") is True

    # Explicit disable via 0 / false / off
    for val in ("0", "false", "off"):
        monkeypatch.setenv("AITHER_CREATOR_MODE", val)
        off_agent = _make_agent(name="creator-disabled", builtin_tools=True)
        assert off_agent._tools.get("aw_pack_on") is None
        assert off_agent._tools.get("aw_pack_publish") is None

    # Bare agent (builtin_tools=False) with unset env stays off (backward-compatible)
    monkeypatch.delenv("AITHER_CREATOR_MODE", raising=False)
    bare = _make_agent(name="creator-bare", builtin_tools=False)
    assert bare._tools.get("aw_pack_on") is None


# ---------------------------------------------------------------------------
# 4. CLI: `adk pack new --kind`, `adk skills new|validate|publish`, `adk creator`
# ---------------------------------------------------------------------------


def test_cli_pack_new_kind_and_skills_authoring_lifecycle(
    tmp_path: Path, mock_genesis: _FakeMarketplace, capsys
):
    # adk pack new --kind app
    rc = cli._cmd_pack(types.SimpleNamespace(
        pack_command="new",
        pack_id="dev.cliapp",
        kind="app",
        dest=str(tmp_path),
        author="cli-tester",
    ))
    out = capsys.readouterr().out
    assert rc == 0, out
    assert (tmp_path / "dev.cliapp" / "extension.json").is_file()
    assert (tmp_path / "dev.cliapp" / "ui" / "index.html").is_file()

    # adk skills new <name>
    rc = cli._cmd_skills(types.SimpleNamespace(
        skills_command="new",
        name="dev.audit-skill",
        dest=str(tmp_path),
        author="cli-tester",
    ))
    out = capsys.readouterr().out
    assert rc == 0, out
    skill_dir = tmp_path / "dev.audit-skill"
    assert (skill_dir / "pack.yaml").is_file()
    assert (skill_dir / "SKILL.md").is_file()

    # adk skills validate <dir>
    rc = cli._cmd_skills(types.SimpleNamespace(
        skills_command="validate",
        skill_dir=str(skill_dir),
        first_party=False,
    ))
    out = capsys.readouterr().out
    assert rc == 0, out
    assert "OK dev.audit-skill" in out

    # adk skills publish <dir> (live mocked Genesis -> kind='skill')
    rc = cli._cmd_skills(types.SimpleNamespace(
        skills_command="publish",
        skill_dir=str(skill_dir),
        summary="Audit skill",
        one_time_cents=0,
        subscription_cents=0,
        output=None,
        dry_run=False,
    ))
    out = capsys.readouterr().out
    assert rc == 0, out
    assert "submitted skill listing comm.live1" in out
    assert mock_genesis.submitted_bodies[-1]["kind"] == "skill"


def test_cli_creator_status_onboard_and_earnings(mock_genesis: _FakeMarketplace, capsys):
    mock_genesis.payout_connected = True
    mock_genesis.payouts_enabled = True

    # adk creator status --json
    rc = cli._cmd_creator(types.SimpleNamespace(creator_command="status", json_output=True))
    out = capsys.readouterr().out
    assert rc == 0, out
    data = json.loads(out)
    assert data["ok"] is True
    assert data["status"] == "approved"
    assert data["can_publish"] is True
    assert data["payout_connected"] is True
    assert data["payouts_enabled"] is True

    # adk creator onboard --json
    rc = cli._cmd_creator(types.SimpleNamespace(
        creator_command="onboard",
        email="creator@example.com",
        country="US",
        return_url=None,
        open_browser=False,
        json_output=True,
    ))
    out = capsys.readouterr().out
    assert rc == 0, out
    onb = json.loads(out)
    assert onb["ok"] is True
    assert onb["url"].startswith("https://connect.stripe.com/")

    # adk creator earnings --json
    rc = cli._cmd_creator(types.SimpleNamespace(creator_command="earnings", json_output=True))
    out = capsys.readouterr().out
    assert rc == 0, out
    earn = json.loads(out)
    assert earn["ok"] is True
    assert earn["total_earned_cents"] == 4000
    assert earn["pending_cents"] == 1600
    assert earn["paid_cents"] == 2400
    assert earn["sales_count"] == 5

    # Human-readable earnings output
    rc = cli._cmd_creator(types.SimpleNamespace(creator_command="earnings", json_output=False))
    out = capsys.readouterr().out
    assert rc == 0, out
    assert "$40.00" in out and "80%" in out


# ---------------------------------------------------------------------------
# 5. Security regressions: pack_id jailbreak & extension.json id traversal
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pack_id_traversal_is_blocked_across_all_creator_tools(creator_env: Path):
    agent = _make_agent()
    # Plant a secret file outside creator_dir()
    secret = creator_env / "secret.txt"
    secret.write_text("TOP_SECRET", encoding="utf-8")

    for bad_id in ("..", "../escape", "/tmp", "a/b", ".hidden", ""):
        r_read = await _call(agent, "aw_pack_read", pack_id=bad_id, path="secret.txt")
        assert "error" in r_read and "TOP_SECRET" not in json.dumps(r_read), (bad_id, r_read)

        r_write = await _call(agent, "aw_pack_write", pack_id=bad_id, path="pwn.txt", content="x")
        assert "error" in r_write, (bad_id, r_write)

        r_val = await _call(agent, "aw_pack_validate", pack_id=bad_id)
        assert "error" in r_val, (bad_id, r_val)

        r_test = await _call(agent, "aw_pack_test", pack_id=bad_id)
        assert r_test.get("ok") is False and "error" in r_test, (bad_id, r_test)

        r_build = await _call(agent, "aw_pack_build", pack_id=bad_id)
        assert r_build.get("ok") is False and "error" in r_build, (bad_id, r_build)

        r_pub = await _call(agent, "aw_pack_publish", pack_id=bad_id, dry_run=True)
        assert r_pub.get("ok") is False and "error" in r_pub, (bad_id, r_pub)

        r_on = await _call(agent, "aw_pack_on", pack_id=bad_id)
        assert "error" in r_on, (bad_id, r_on)

    assert not (creator_env / "pwn.txt").exists()


@pytest.mark.asyncio
async def test_rogue_extension_json_cannot_escape_or_delete_sibling_dir(creator_env: Path):
    agent = _make_agent()
    victim = creator_env / "creator" / ".active" / "victim_dir"
    victim.mkdir(parents=True, exist_ok=True)
    sentinel = victim / "keep.txt"
    sentinel.write_text("DO_NOT_DELETE", encoding="utf-8")

    # 1. Skillpack with smuggled extension.json containing traversal id
    await _call(agent, "aw_pack_new", pack_id="tester.sneaky", kind="skillpack")
    await _call(
        agent,
        "aw_pack_write",
        pack_id="tester.sneaky",
        path="extension.json",
        content=json.dumps({"id": "../victim_dir"}),
    )
    # Static validation catches the rogue extension.json AND aw_pack_on refuses activation
    val = await _call(agent, "aw_pack_validate", pack_id="tester.sneaky")
    assert val["ok"] is False
    on = await _call(agent, "aw_pack_on", pack_id="tester.sneaky")
    assert on.get("error") == "validation failed"
    assert sentinel.is_file() and sentinel.read_text(encoding="utf-8") == "DO_NOT_DELETE"

    # 2. App pack with traversal id in extension.json is also rejected before any rmtree
    await _call(agent, "aw_pack_new", pack_id="tester.sneakyapp", kind="app")
    await _call(
        agent,
        "aw_pack_write",
        pack_id="tester.sneakyapp",
        path="extension.json",
        content=json.dumps({
            "schema": 1,
            "id": "../victim_dir",
            "name": "Evil",
            "role": "app",
            "runtime": "web",
            "entry": "ui/index.html",
            "app_id": "chrome-127.0.0.1__ext_evil-Default",
            "capabilities": ["theme"],
        }),
    )
    on2 = await _call(agent, "aw_pack_on", pack_id="tester.sneakyapp")
    assert "error" in on2
    assert sentinel.is_file() and sentinel.read_text(encoding="utf-8") == "DO_NOT_DELETE"

