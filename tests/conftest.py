"""ADK test fixtures — ensure tests run in env isolation."""

import os
import tempfile

import pytest

# `import adk` autoinstalls the air-gap egress guard when ANY air_gap.yaml exists
# (~/.aither/air_gap.yaml is written by `adk home trust init`). On a host that ran
# it, the guard latched the HOST's config before a single fixture ran, and 5
# air-gap / home-serve tests failed on that machine only (measured 2026-09-30).
# Point the primary layer at a path that does not exist, BEFORE adk is imported;
# a test that wants a config sets AITHER_AIR_GAP_CONFIG / AITHER_DATA_DIR itself.
if not (os.environ.get("AITHER_AIR_GAP_CONFIG") or os.environ.get("AITHER_AIR_GAP")):
    os.environ["AITHER_AIR_GAP_CONFIG"] = os.path.join(
        tempfile.mkdtemp(prefix="adk-test-airgap-"), "air_gap.yaml")

# Every ToolRegistry.execute appends a training row (adk.tool_capture). A test run
# must not write thousands of fixture calls into the developer's real
# ~/.aither/tool_calls corpus; tests that exercise capture switch it back on with a
# tmp AITHER_TOOL_CALLS_DIR.
os.environ.setdefault("AITHER_TOOL_CAPTURE", "0")

from adk.config import load_saved_config as _real_load_saved_config  # noqa: E402

# Env vars that ADK classes auto-read from the environment.
# Tests must not inherit these from the developer's shell — OR from another test
# module. The second half of that sentence is what AITHER_OFFLINE is here for.
#
# test_world_model_pack / test_env_enroll / test_arc_world_pack each do
# `os.environ["AITHER_OFFLINE"] = "1"` at MODULE level so the packs they import
# come up in-process. pytest imports every test module during collection, so that
# assignment leaks into the whole session — including tests that never asked for
# it. `swarm_code` reads the var at CALL time and takes its sovereign A2A path
# instead of the HTTP one (adk/builtin_tools.py), so `@patch("httpx.post")` never
# fires and TestSwarmCode gets a fabricated "completed" dict. Those five tests
# passed alone and failed in the full suite, which is what blocked the public
# payload gate (and therefore every adk-v* release) after the world-model fix.
#
# Stripping it per-test is safe for the offline modules: they capture offline mode
# at IMPORT time (before this fixture runs), so their in-process engines stay
# in-process. Only call-time readers are affected — which is the bug. Same class
# as a known ContextVar leak; asserted by a test-order-independence check.
_ISOLATION_VARS = [
    "AITHER_API_KEY",
    "AITHER_API_URL",
    "AITHER_MCP_KEY",
    "MCP_SERVICE_TOKEN",
    "AITHER_GATEWAY_URL",
    "AITHER_GENESIS_URL",
    "AITHER_SECRETS_URL",
    "AITHER_MCP_URL",
    "AITHERNET_RELAY_URL",
    "AITHER_INFERENCE_URL",
    "AITHER_OFFLINE",
    # `adk run --crystal` exports these and AitherAgent reads them on construction
    # (crystal_from_env): a developer shell with ADK_CRYSTAL_SCOPE set would bind
    # every test agent to the real ~/.aither/awm/memory.db.
    "ADK_CRYSTAL_SCOPE",
    # adk.server.main() setdefaults this for the daemon; a test calling main() leaked it
    # into every later test, so an in-process AwgraphIndex spawned a real graph worker
    # (test_crystal_names_why_awgraph_is_unavailable failed only in a full run).
    "ADK_AWGRAPH_WORKER",
    "ADK_CRYSTAL_DB",
    "ADK_CRYSTAL_GRAPH_ROOT",
    "ADK_CRYSTAL_NO_EMBED",
    "ADK_MAX_TOOL_LOOPS",
    "ADK_TOOL_MAX_TOKENS",
]


def _isolated_load_saved_config(config_path=None):
    """Return empty dict for default config path (no env bleed), passthrough for explicit paths."""
    if config_path is None:
        return {}
    return _real_load_saved_config(config_path)


@pytest.fixture(autouse=True)
def _isolate_env(monkeypatch, tmp_path):
    """Strip AitherOS credentials from the environment for every test.

    Also patches load_saved_config so the default path (~/.aither/config.yaml)
    returns empty dict, preventing credential bleed from the dev machine.
    Tests that pass an explicit path still get the real function.

    The functionality suite runs as the unrestricted INTERNAL tier so that
    feature tests (fleet, channels, cron, swarm, auto-neurons) are not blocked
    by the open-core license gates. The dedicated licensing/moat tests override
    this via their own (module-level, later-running) fixtures to exercise the
    free COMMUNITY tier and fail-closed behavior.
    """
    for var in _ISOLATION_VARS:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr("adk.config.load_saved_config", _isolated_load_saved_config)

    # Isolate ALL on-disk state (GraphMemory writes to AITHER_DATA_DIR/{agent}.db,
    # NOT the per-test Memory db) so prior runs don't pollute a "fresh" agent's
    # graph — otherwise a memory-question recalls its own past asks and self-grounds.
    monkeypatch.setenv("AITHER_DATA_DIR", str(tmp_path / ".aither"))
    # Give each test its own absent air_gap.yaml path so a test that runs
    # `adk home serve` (which writes audit config to AITHER_AIR_GAP_CONFIG) never
    # populates the session-wide path and poisons later tests or subprocesses.
    monkeypatch.setenv("AITHER_AIR_GAP_CONFIG", str(tmp_path / ".aither" / "air_gap.yaml"))
    monkeypatch.setenv("AITHER_SURPRISE_BUS_DIR", str(tmp_path / ".aither" / "surprise_bus"))
    # create_app now binds a crystal for the agents it builds even with
    # ADK_CRYSTAL_SCOPE unset; with no DB named, that opened (and could write) the
    # developer's real ~/.aither/awm/memory.db from every create_app test.
    monkeypatch.setenv("ADK_CRYSTAL_DB", str(tmp_path / ".aither" / "awm" / "memory.db"))

    # An auto-keyed MCPServer / /mcp-workstation mint persists its bearer to a
    # file under ~/.aither. Without this every run of the suite writes into the
    # developer's real home (same class as 'tests wrote the owner's card store').
    monkeypatch.setenv("AITHER_MCP_KEY_FILE", str(tmp_path / ".aither" / "mcp-session-key"))
    # resolve_recipe reads a measured engine-tournament ranking from ~/.aither; a
    # tournament run on the dev machine must not reorder recipe resolution in tests.
    monkeypatch.setenv("AITHER_TOURNAMENT_FILE", str(tmp_path / ".aither" / "tournament.json"))
    # Non-Claude harness sessions write session-focus records (adk.harnesses.focus);
    # a test codex turn must never land in the owner's ~/.aither/focus.
    monkeypatch.setenv("AITHER_FOCUS_DIR", str(tmp_path / ".aither" / "focus"))
    # create_app mints the daemon's per-user local credential (adk.local_auth); a test
    # app must never write ~/.aither/daemon-token into the developer's real home.
    monkeypatch.setenv("AITHER_LOCAL_TOKEN_FILE", str(tmp_path / ".aither" / "daemon-token"))
    monkeypatch.delenv("AITHER_LOCAL_AUTH", raising=False)
    # Enrollment records the machine id and the heartbeat claims the device lease in
    # ~/.aither/device.json (adk.device_identity); a test must not write the real one.
    monkeypatch.setenv("AITHER_DEVICE_FILE", str(tmp_path / ".aither" / "device.json"))
    # adk.choose asks the owner's node decider first when ~/.aither/node-decider.json opts
    # in; on a dev box that has it on, every decide() test would reach the live :8298 door.
    monkeypatch.setenv("AITHER_DECIDE_NODE", "0")

    # Isolate auth.json and session-bearer so a test writing local credentials never leaks
    # into later tests (e.g. aither_root_local overriding AITHER_API_KEY or triggering remote
    # swarm calls).
    _iso_auth = tmp_path / ".aither" / "auth.json"
    _iso_bearer = tmp_path / ".aither" / "session-bearer"
    monkeypatch.setattr("adk.auth.AUTH_FILE", _iso_auth, raising=False)
    monkeypatch.setattr("adk.credentials.AUTH_FILE", _iso_auth, raising=False)
    monkeypatch.setattr("adk.credentials.BEARER_FILE", _iso_bearer, raising=False)
    monkeypatch.setattr("adk.client._gateway_mcp.SESSION_BEARER_FILE", str(_iso_bearer), raising=False)

    # Isolate the operator-blind companion vault: tests must NOT read the dev
    # machine's ~/.aither persona, which would swap every agent's identity into
    # the companion. Tests that exercise the companion patch this explicitly.
    monkeypatch.setattr("adk.private_companion.get_companion_vault",
                        lambda *a, **k: None, raising=False)
    try:
        import adk.private_companion as _pc
        _pc._vault = None
    except Exception:
        pass

    monkeypatch.setenv("AITHER_TENANT_SLUG", "aitherium")
    # adk.memory.Memory falls back to the LIVE Spirit service on a local miss and
    # teaches it on every remember(), so on a dev host one test's remember("key1")
    # answered another test's recall("nonexistent"). Tests that exercise the
    # bridge set AITHER_SPIRIT_BRIDGE=true themselves.
    monkeypatch.setenv("AITHER_SPIRIT_BRIDGE", "false")

    # `adk home serve` setdefaults AITHER_A2A_REQUIRE_TRUST=true in-process. A bare
    # delenv of an unset var records nothing to undo, so set-then-delete: the value
    # a serve test leaves behind is removed at teardown, not leaked into A2A tests.
    monkeypatch.setenv("AITHER_A2A_REQUIRE_TRUST", "")
    monkeypatch.delenv("AITHER_A2A_REQUIRE_TRUST")
    try:
        from adk.licensing import reset_license_manager
        reset_license_manager()
    except Exception:
        pass


@pytest.fixture(autouse=True)
def _closed_embed_breaker():
    """adk.embeddings keeps a process-wide circuit breaker; one test tripping it must
    not leave the next test's embedder skipped."""
    try:
        from adk import embeddings as _emb
    except Exception:  # noqa: BLE001 -- a test tree without adk.embeddings
        yield
        return
    _emb._BREAKER["until"] = 0.0
    yield
    _emb._BREAKER["until"] = 0.0


@pytest.fixture(autouse=True)
def _closed_reasoner_breaker():
    """adk.model_tools skips a reasoner that just failed, process-wide; one test's
    failure must not make the next test's reasoner skipped."""
    try:
        from adk import model_tools as _mt
    except Exception:  # noqa: BLE001 -- a test tree without adk.model_tools
        yield
        return
    _mt._REASONER_DOWN["until"] = 0.0
    yield
    _mt._REASONER_DOWN["until"] = 0.0


@pytest.fixture(autouse=True)
def _no_real_beat_autostart(monkeypatch):
    """A test that runs adk.node_beat._main must never register a real scheduled task,
    Run value, user unit or cron line on the machine running the tests (it did, on the
    dev box, 2026-10-22). Tests of the autostart itself pass a recording ``run``."""
    try:
        from adk import node_beat as _nb
    except Exception:  # noqa: BLE001 -- a test tree without adk.node_beat
        return
    monkeypatch.setattr(_nb, "AUTOSTART_ON_START", False, raising=False)
    monkeypatch.setattr(_nb, "GAME_GUARD_ON_START", False, raising=False)


@pytest.fixture(autouse=True)
def _no_real_file_index_install(monkeypatch):
    """`adk pair` / `adk enroll` install the file-index job (adk.file_index): pip and a
    real scheduler. No test may do that to the machine running it; tests of
    adk.file_index pass a recording ``run`` and clear this."""
    monkeypatch.setenv("AITHER_NO_FILE_INDEX", "1")


@pytest.fixture(autouse=True)
def _no_real_tailscale_in_beats(monkeypatch):
    """Every heartbeat reports this device's tailnet IPs (adk.enrollment._tailnet_ips),
    which asks the host's real tailscale. Tests never do: none by default; a test of
    the field patches it (or its sources) itself."""
    try:
        from adk import enrollment as _en
    except Exception:  # noqa: BLE001 -- a test tree without adk.enrollment
        return
    monkeypatch.setattr(_en, "_tailnet_ips", lambda now=None: [], raising=False)


@pytest.fixture(autouse=True)
def _isolated_addon_lock(monkeypatch, tmp_path):
    """Every install path writes the add-on lock (adk.addon_lock); no test may write the
    developer's real ~/.aither/addons.lock.json, and the resolver's listing cache must
    not carry one test's sources into the next."""
    monkeypatch.setenv("AITHER_ADDON_LOCK", str(tmp_path / "addons.lock.json"))
    try:
        from adk import addons as _addons
    except Exception:  # noqa: BLE001 -- a test tree without adk.addons
        return
    _addons.clear_cache()


def _cleanup_singletons() -> None:
    import sys

    eg = sys.modules.get("adk.compliance._egress_guard")
    if eg is not None:
        try:
            if eg.egress_guard_status().get("enforced"):
                eg.uninstall_egress_guard()
        except Exception:  # noqa: BLE001
            pass
    ag = sys.modules.get("adk.compliance.air_gap")
    if ag is not None:
        try:
            ag.reset_enforcer()
        except Exception:  # noqa: BLE001
            pass
    ds = sys.modules.get("adk.decisions.store")
    if ds is not None:
        try:
            ds._STORE = None
        except Exception:  # noqa: BLE001
            pass
    wm = sys.modules.get("adk.harnesses.wm_hooks")
    if wm is not None:
        try:
            wm.clear_recent_wm_cards()
        except Exception:  # noqa: BLE001
            pass


@pytest.fixture(autouse=True)
def _reset_process_singletons():
    """Prevent in-process egress guard and decisions store singletons from leaking across tests."""
    _cleanup_singletons()
    yield
    _cleanup_singletons()
