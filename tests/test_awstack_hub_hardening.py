"""Cross-stack awdk hub hardening & integration tests (swarm/awstack-pass)."""

from __future__ import annotations

import asyncio
import io
import json
import sys
import typing
from pathlib import Path
from types import SimpleNamespace

import pytest

AWDK_ROOT = Path(__file__).resolve().parent.parent


def test_device_identity_claim_lease_annotations_resolve() -> None:
    """Regression: adk/device_identity.py used Optional[Any] without importing Any."""
    from adk import device_identity

    hints = typing.get_type_hints(device_identity.claim_lease)
    assert "check_pid" in hints


def test_queue_submit_gates_all_awrun_spend_perimeter_kinds(monkeypatch) -> None:
    """Regression: queue_submit must enforce awiam/awbac/awdit on all 4 gated kinds."""
    from adk import builtin_tools as bt

    authz = pytest.importorskip("awrun.authz")
    gated = bt.awrun_gated_kinds()
    assert {"comet-deploy", "tunnel", "lab-run", "node-op"} <= set(gated)

    checked_perms: list[tuple[str, str]] = []
    audited: list[str] = []

    monkeypatch.delenv("AITHER_SESSION_BEARER", raising=False)
    monkeypatch.setattr(authz, "resolve_session", lambda tok: None)
    monkeypatch.setattr(authz, "audit", lambda ev, **kw: audited.append(ev) or {"event": ev})

    for kind in ("comet-deploy", "tunnel", "lab-run", "node-op"):
        out = json.loads(bt.queue_submit(kind))
        assert "error" in out
        assert f"{kind} requires a resolved awiam session" in out["error"]
        assert f"{kind}-denied" in audited

    # Now test with resolved session but denied permission -> must pass per-kind permission!
    Decision = pytest.importorskip("awbac").Decision
    monkeypatch.setenv("AITHER_SESSION_BEARER", "valid-tok")
    monkeypatch.setattr(authz, "resolve_session", lambda tok: "alice")

    def _deny(subject_id: str, permission: str = ""):
        checked_perms.append((subject_id, permission))
        return Decision(allowed=False, reason="not authorized", via="")

    monkeypatch.setattr(authz, "check_permission", _deny)

    for kind in ("tunnel", "lab-run", "node-op"):
        out = json.loads(bt.queue_submit(kind))
        assert "error" in out
        assert f"{kind} refused for 'alice'" in out["error"]

    assert ("alice", "awrun:submit:tunnel") in checked_perms
    assert ("alice", "awrun:submit:lab-run") in checked_perms
    assert ("alice", "awrun:submit:node-op") in checked_perms


def test_browse_fill_form_uses_valid_awbrowse_press_action_not_submit(monkeypatch) -> None:
    """Regression: awbrowse.client.ACTIONS has no 'submit'; browse_fill_form must use press Enter."""
    awbrowse = pytest.importorskip("awbrowse")
    from awbrowse import client as awbrowse_client
    from adk import builtin_tools as bt

    assert "submit" not in awbrowse_client.ACTIONS
    assert "press" in awbrowse_client.ACTIONS

    recorded: list[tuple] = []

    class _FakeSession:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def fill(self, selector: str, value: str):
            recorded.append(("fill", selector, value))

        def act(self, action: str, **kwargs):
            if action not in awbrowse_client.ACTIONS:
                raise ValueError(f"unknown action {action!r}")
            recorded.append(("act", action, kwargs))

        def observe(self):
            return SimpleNamespace(text="Submitted OK")

    class _FakeBrowseClient:
        def __init__(self, base: str, token=None):
            self.base = base

        def open_session(self, url: str):
            recorded.append(("open_session", url))
            return _FakeSession()

    monkeypatch.setenv("AWBROWSE_URL", "http://127.0.0.1:8119")
    monkeypatch.setattr(awbrowse, "BrowseClient", _FakeBrowseClient)

    out = json.loads(bt.browse_fill_form("https://example.test/form", {"#q": "hello"}))
    assert out["submitted"] is True
    assert out["result"] == "Submitted OK"
    assert ("fill", "#q", "hello") in recorded
    assert ("act", "press", {"value": "Enter"}) in recorded


def test_browse_page_dom_strips_screenshot_base64_and_obscura_fallback(monkeypatch) -> None:
    """dom observation must not dump screenshot_base64; stateless read uses Obscura when reachable."""
    awbrowse = pytest.importorskip("awbrowse")
    import awbrowse.obscura as obscura
    from adk import builtin_tools as bt

    huge_b64 = "A" * 50000

    class _FakeSession:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def observe(self):
            return awbrowse.Observation({
                "url": "https://example.test",
                "title": "Example",
                "text": "Visible text",
                "elements": [{"role": "button", "name": "Go"}],
                "screenshot_base64": huge_b64,
            })

    class _FakeBrowseClient:
        def __init__(self, base: str, token=None):
            pass

        def open_session(self, url: str):
            return _FakeSession()

    monkeypatch.setenv("AWBROWSE_URL", "http://127.0.0.1:8119")
    monkeypatch.setattr(awbrowse, "BrowseClient", _FakeBrowseClient)

    dom_raw = bt.browse_page("https://example.test", action="dom")
    assert huge_b64 not in dom_raw
    dom_doc = json.loads(dom_raw)
    assert dom_doc["dom"]["title"] == "Example"
    assert dom_doc["dom"]["elements"] == [{"role": "button", "name": "Go"}]
    assert "screenshot_base64" not in dom_doc["dom"]

    # Obscura fallback when AWBROWSE_URL is unset
    monkeypatch.delenv("AWBROWSE_URL", raising=False)
    monkeypatch.setattr(obscura, "is_obscura_reachable", lambda: True)

    class _FakeObscura:
        def browse(self, url: str, **_kw):
            return SimpleNamespace(url=url, text="Obscura page text", screenshot=None)

    monkeypatch.setattr(obscura, "ObscuraBackend", _FakeObscura)

    read_doc = json.loads(bt.browse_page("https://example.test", action="read"))
    assert read_doc["content"] == "Obscura page text"

    # Interactive dom/form must cleanly explain Obscura lacks sessions
    dom_err = json.loads(bt.browse_page("https://example.test", action="dom"))
    assert "error" in dom_err and "AWBROWSE_URL" in dom_err["error"]


def test_find_search_forwards_optional_browser_url(monkeypatch) -> None:
    """find_search forwards awfind.config.resolve_browser_url() to FindClient."""
    awfind = pytest.importorskip("awfind")
    import awfind.config as awfind_cfg
    from adk import builtin_tools as bt

    seen: dict = {}

    class _FakeFindClient:
        def __init__(self, base_url, token=None, *, verify=True, browser_url=None):
            seen.update(url=base_url, token=token, verify=verify, browser_url=browser_url)

        def quick(self, query, **_kw):
            return [awfind.Result({"title": "Hit", "url": "https://x", "snippet": "s"})]

    monkeypatch.setattr(awfind, "FindClient", _FakeFindClient)
    monkeypatch.setattr(awfind_cfg, "resolve_browser_url", lambda: ("http://127.0.0.1:8119", "env"))
    monkeypatch.setenv("ADK_SEARCH_URL", "https://search.test")
    monkeypatch.setenv("ADK_SEARCH_TOKEN", "tok")

    out = json.loads(bt.find_search("query", limit=2))
    assert out["count"] == 1
    assert seen["browser_url"] == "http://127.0.0.1:8119"


def test_world_engine_dream_degrades_softly_when_awengine_missing(monkeypatch) -> None:
    from adk import builtin_tools as bt

    monkeypatch.setitem(sys.modules, "awengine", None)
    out = json.loads(asyncio.run(bt.world_engine_dream("test query", horizon=2)))
    assert out["ok"] is False
    assert "awengine" in out["error"]


def test_senses_speak_text_writes_bytes_and_compare_images_works(monkeypatch, tmp_path) -> None:
    """Regression: speak_text previously passed out_path as voice arg and discarded returned bytes."""
    awvoice = pytest.importorskip("awvoice")
    awvision = pytest.importorskip("awvision")
    from adk.toolpacks import senses

    calls: list[tuple] = []

    class _FakeVoiceClient:
        def synthesize(self, text: str, voice=None, speed=None) -> bytes:
            calls.append((text, voice))
            return b"RIFFfakewavbytes"

    monkeypatch.setattr(awvoice, "VoiceClient", _FakeVoiceClient)

    out_file = tmp_path / "nested" / "reply.wav"
    res = senses.speak_text("hello world", str(out_file), voice="nova")
    assert res["ok"] is True
    assert out_file.read_bytes() == b"RIFFfakewavbytes"
    assert res["bytes"] == len(b"RIFFfakewavbytes")
    assert calls == [("hello world", "nova")]

    # Empty audio must refuse rather than write 0 bytes and report ok=True
    class _EmptyVoiceClient:
        def synthesize(self, text: str, voice=None, speed=None) -> bytes:
            return b""

    monkeypatch.setattr(awvoice, "VoiceClient", _EmptyVoiceClient)
    bad_file = tmp_path / "empty.wav"
    bad_res = senses.speak_text("hello", str(bad_file))
    assert bad_res["ok"] is False
    assert not bad_file.exists()

    # compare_images delegates cleanly to awvision.compare_images
    monkeypatch.setattr(awvision, "compare_images", lambda a, b: f"diff({a}, {b})")
    cmp_res = senses.compare_images("a.png", "b.png")
    assert cmp_res == {"ok": True, "comparison": "diff(a.png, b.png)"}


def test_brick_mcp_serve_empty_handles_non_dict_params() -> None:
    from adk.harnesses import brick_mcp

    bad_req = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": "not-a-dict"}
    out = io.StringIO()
    assert brick_mcp.serve_empty("awm", "disabled", io.StringIO(json.dumps(bad_req) + "\n"), out) == 0
    reply = json.loads(out.getvalue().strip())
    assert reply["id"] == 1
    assert reply["result"]["protocolVersion"] == "2025-06-18"


def test_bundled_antigravity_manifests_do_not_combine_dash_S_with_dash_m() -> None:
    """-S disables site-packages, breaking `-m adk...` outside the awdk source checkout."""
    mod_dir = AWDK_ROOT / "adk" / "harnesses" / "antigravity_mod"
    mcp_doc = json.loads((mod_dir / "mcp_config.json").read_text(encoding="utf-8"))
    for name, spec in mcp_doc["mcpServers"].items():
        args = spec.get("args") or []
        if "-m" in args:
            assert "-S" not in args, f"mcp server {name!r} combines -S with -m: {args}"

    hooks_text = (mod_dir / "hooks.json").read_text(encoding="utf-8")
    assert "-S -m adk." not in hooks_text


def test_claude_mod_mcp_wires_core_bricks_through_tolerant_wrapper() -> None:
    mcp_path = AWDK_ROOT / "adk" / "harnesses" / "claude_mod" / ".mcp.json"
    servers = json.loads(mcp_path.read_text(encoding="utf-8"))["mcpServers"]
    assert {"awm", "awgit", "awrelay", "awfind", "awgraph", "awdecide", "awprism", "awfocus"} <= set(servers)


def test_addons_brick_prefers_awpack_module_when_importable(monkeypatch) -> None:
    import importlib.util

    from adk import addons

    seen_cmd: list[str] = []

    def _fake_run(cmd, **_kw):
        seen_cmd.extend(cmd)
        return SimpleNamespace(returncode=0, stdout='{"ok": true, "packs": []}\n', stderr="")

    real_find_spec = importlib.util.find_spec
    monkeypatch.setattr(
        importlib.util,
        "find_spec",
        lambda name, *a, **kw: object() if name == "awpack.cli" else real_find_spec(name, *a, **kw),
    )
    monkeypatch.setattr(addons.subprocess, "run", _fake_run)
    monkeypatch.setattr(addons.shutil, "which", lambda _n: "/fake/clobbered/awpack")
    rc, _out, _err = addons._brick("awpack", ["list", "--json"])
    assert rc == 0
    assert seen_cmd[:3] == [sys.executable, "-m", "awpack.cli"]


def test_solve_resume_flow_guards_missing_awflow_helpers(monkeypatch) -> None:
    from adk.commands import solve

    fake_mod = SimpleNamespace()
    monkeypatch.setitem(sys.modules, "awflow.__main__", fake_mod)
    args = SimpleNamespace(resume_flow="run-999", flow_script=None, journal_dir=None)
    messages: list[str] = []
    handled, rc, _note = solve._handle_resume_flow(args, as_json=False, say=messages.append)
    assert handled is True
    assert rc == 2
    assert any("awflow" in m for m in messages)


def test_voice_agent_duplex_client_reports_actionable_import_error(monkeypatch) -> None:
    from adk.voice_agent import VoiceAgent

    va = VoiceAgent(agent=SimpleNamespace(name="t"), voice_backend="mock")
    # Live construction succeeds when awvoice.duplex is installed
    try:
        import awvoice.duplex  # noqa: F401
    except ImportError:
        pass
    else:
        cli = va.duplex_client(connect=False)
        assert cli is not None

    monkeypatch.setitem(sys.modules, "awvoice.duplex", None)
    with pytest.raises(ImportError, match="awvoice.duplex.AwzealDuplexClient"):
        va.duplex_client()


def _load_optional_deps_toml(path: Path) -> dict[str, list[str]]:
    """Parse [project.optional-dependencies] across Python 3.10+ (tomllib, tomli, or stdlib fallback)."""
    raw = path.read_text(encoding="utf-8")
    try:
        import tomllib  # type: ignore[import-not-found]
        return dict(tomllib.loads(raw)["project"]["optional-dependencies"])
    except ModuleNotFoundError:
        try:
            import tomli  # type: ignore[import-not-found]
            return dict(tomli.loads(raw)["project"]["optional-dependencies"])
        except ModuleNotFoundError:
            import ast
            import re

            section = re.search(
                r"(?ms)^\[project\.optional-dependencies\]\s*\n(.*?)(?:^\[|\Z)",
                raw,
            )
            assert section is not None, "missing [project.optional-dependencies] in pyproject.toml"
            out: dict[str, list[str]] = {}
            cur_key: str | None = None
            buf: list[str] = []
            for line in section.group(1).splitlines():
                stripped = line.split("#", 1)[0].strip()
                if not stripped:
                    continue
                if cur_key is None:
                    m = re.match(r'^([A-Za-z0-9_-]+)\s*=\s*(.+)$', stripped)
                    if not m:
                        continue
                    cur_key, rhs = m.group(1), m.group(2).strip()
                    buf = [rhs]
                    if rhs.endswith("]"):
                        out[cur_key] = list(ast.literal_eval(" ".join(buf)))
                        cur_key, buf = None, []
                else:
                    buf.append(stripped)
                    if stripped.endswith("]"):
                        out[cur_key] = list(ast.literal_eval(" ".join(buf)))
                        cur_key, buf = None, []
            return out


def test_pyproject_new_extras_match_family_pypi_only() -> None:
    """Every brick in the grouped awdk extras must be PyPI-published in family.json."""
    from adk import brick_family

    fam = brick_family.by_id()
    extras = _load_optional_deps_toml(AWDK_ROOT / "pyproject.toml")
    for group in ("security", "reasoning", "ops", "comms", "web", "devtools", "ml", "senses"):
        assert group in extras, f"missing extra [{group}]"
        for dep in extras[group]:
            pkg = dep.split(">=")[0].split("==")[0].split("<")[0].strip().lower()
            entry = fam.get(pkg)
            assert entry is not None, f"{pkg!r} in [{group}] absent from family.json"
            inst = str(entry.get("install") or "").strip()
            assert inst.startswith("pip install ") and "git+" not in inst, (
                f"{pkg!r} in [{group}] is not PyPI-published: {inst!r}"
            )


def test_awneuron_swarm_bridge_respects_matches_and_preserves_surprise_and_brick() -> None:
    """Regression: AwNeuronSwarmBridge must honour inner.matches(query) and preserve surprise/brick."""
    from adk.neurons import AwNeuronSwarmBridge

    fired: list[str] = []

    class _FakeInner:
        name = "graph"
        brick = "awgraph"
        description = "code graph"
        budget_s = 2.0

        def matches(self, query: str) -> bool:
            return "graph" in query.lower()

        async def fire(self, query: str, **_kw):
            fired.append(query)
            return SimpleNamespace(
                content="graph hit",
                relevance=0.9,
                latency_ms=12.5,
                source="awgraph",
                surprise=0.42,
                brick="awgraph",
                metadata={"k": "v"},
            )

    bridge = AwNeuronSwarmBridge(_FakeInner())

    skipped = asyncio.run(bridge.fire("unrelated weather prompt"))
    assert fired == []
    assert skipped.content == ""
    assert skipped.metadata.get("skipped") == "no_match"

    hit = asyncio.run(bridge.fire("inspect call graph"))
    assert fired == ["inspect call graph"]
    assert hit.content == "graph hit"
    assert hit.metadata["surprise"] == 0.42
    assert hit.metadata["brick"] == "awgraph"
    assert hit.metadata["k"] == "v"
