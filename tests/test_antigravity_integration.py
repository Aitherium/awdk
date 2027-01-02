"""Tests for Google Antigravity 2-way integration in awdk.

Covers:
  * adk.harnesses.antigravity_hooks (payload/response translation, steer mailbox drain,
    live session recording, trace append, Stop continuationActive anti-loop)
  * adk.antigravity_setup (setup_antigravity, doctor_antigravity AGD001-AGD004, self_test)
  * adk.harnesses.registry + adapters + discovery (antigravity harness + session discovery)
  * adk.agent_binding_client (Google managed agent BYOK key request)
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from adk import agent_binding_client as abc
from adk.antigravity_setup import (
    DEFAULT_PLUGIN_NAME,
    doctor_antigravity,
    self_test,
    setup_antigravity,
)
from adk.harnesses import adapters, discovery, registry
from adk.harnesses import antigravity_hooks as agh


def test_tool_and_event_translation():
    ag_payload = {
        "conversationId": "conv-123",
        "hookEventName": "PreToolUse",
        "cwd": "/tmp/work",
        "transcriptPath": "/tmp/transcript.jsonl",
        "toolCall": {
            "id": "tc-1",
            "name": "run_command",
            "args": {"CommandLine": "git status"},
        },
    }
    cl = agh.to_claude_payload(ag_payload, "PreToolUse")
    assert cl["hook_event_name"] == "PreToolUse"
    assert cl["session_id"] == "conv-123"
    assert cl["tool_name"] == "Bash"
    assert cl["tool_input"]["command"] == "git status"
    assert cl["source_harness"] == "antigravity"

    edit_name, edit_in = agh.translate_tool_input(
        "edit_file", {"Path": "/a/b.py", "Target": "x", "Replacement": "y"}
    )
    assert edit_name == "Edit"
    assert edit_in["file_path"] == "/a/b.py"
    assert edit_in["old_string"] == "x"
    assert edit_in["new_string"] == "y"


def test_response_translation_and_stop_antiloop():
    deny = agh.from_claude_response(
        "PreToolUse",
        {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": "awgov blocked",
            }
        },
    )
    assert deny == {"decision": "deny", "reason": "awgov blocked"}

    inject = agh.from_claude_response(
        "PreInvocation",
        {"hookSpecificOutput": {"additionalContext": "recalled fact"}},
        extra_context=["owner steer"],
    )
    assert "injectSteps" in inject
    msg = inject["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "recalled fact" in msg and "owner steer" in msg

    stop_cont = agh.from_claude_response(
        "Stop", {"decision": "block", "reason": "open gate"}, continuation_active=False
    )
    assert stop_cont == {"decision": "continue", "reason": "open gate"}

    stop_no_loop = agh.from_claude_response(
        "Stop", {"decision": "block", "reason": "open gate"}, continuation_active=True
    )
    assert stop_no_loop == {}


def test_steer_drain_and_discovery_roundtrip(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("AITHER_HOME", str(tmp_path))
    monkeypatch.setenv("AWSETTINGS_HOOKS_DISABLED", "1")
    monkeypatch.setenv("AWRELAY_HOOKS_DISABLED", "1")
    monkeypatch.setenv("AITHER_HOOKD_URL", "http://127.0.0.1:1")

    cid = "ag-conv-42"
    box = tmp_path / "steer" / cid
    box.mkdir(parents=True)
    (box / "001-owner.md").write_text("Focus on tests first.", encoding="utf-8")

    out = agh.handle_event(
        "PreInvocation",
        {
            "conversationId": cid,
            "hookEventName": "PreInvocation",
            "cwd": str(tmp_path),
            "lastUserInput": "Run checks",
            "modelName": "gemini-pro",
        },
    )
    assert "injectSteps" in out
    assert "Focus on tests first." in out["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert (box / "delivered" / "001-owner.md").is_file()

    # Discovery should immediately pick up the live Antigravity session with metadata.
    found = discovery.discover_antigravity_sessions(tmp_path / "antigravity_sessions")
    assert len(found) == 1
    assert found[0].id == cid
    assert found[0].harness == "antigravity"
    assert found[0].harness_label == "Antigravity"
    assert found[0].last_prompt == "Run checks"
    assert found[0].model == "gemini-pro"
    assert found[0].last_activity_at > 0

    # discover_live_sessions must still return Antigravity sessions when ~/.claude/sessions is absent.
    live_found = discovery.discover_live_sessions(sessions_dir=str(tmp_path / "no-claude-dir"))
    assert any(s.id == cid and s.harness == "antigravity" for s in live_found)

    # PostInvocation writes a trace row.
    agh.handle_event("PostInvocation", {"conversationId": cid, "cwd": str(tmp_path), "invocationNum": 1})
    traces = list((tmp_path / "agent-trace").glob("antigravity-*.jsonl"))
    assert len(traces) == 1
    row = json.loads(traces[0].read_text(encoding="utf-8").strip())
    assert row["harness"] == "antigravity"
    assert row["conversation_id"] == cid


def test_antigravity_harness_registry_and_adapter():
    spec = registry.get("antigravity")
    assert spec.adapter == "antigravity"
    assert spec.supports_resume is True

    argv_new = spec.argv(registry.LaunchSpec(prompt="hello", model="pro", title="T"))
    assert argv_new == ["agentapi", "new-conversation", "--model=pro", "--title=T", "hello"]

    argv_resume = spec.argv(registry.LaunchSpec(prompt="follow up", resume_session_id="conv-9"))
    assert argv_resume == ["agentapi", "send-message", "conv-9", "follow up"]

    evs = adapters.ADAPTERS["antigravity"]({"conversation": {"id": "conv-99"}})
    assert evs and evs[0].data["harness_session_id"] == "conv-99"


def test_setup_and_doctor_selftest(tmp_path: Path):
    assert self_test() == 0
    res = setup_antigravity(tmp_path / "cfg", repo_root=tmp_path / "repo", include_bundled_skills=False)
    assert res["ok"] is True
    assert (tmp_path / "cfg" / "plugins" / DEFAULT_PLUGIN_NAME / "hooks.json").is_file()
    assert (tmp_path / "repo" / ".agents" / "hooks.json").is_file()
    rep = doctor_antigravity(tmp_path / "cfg", run_live=False)
    assert rep.exit_code == 0


def test_google_managed_byok_request():
    args = argparse.Namespace(
        agent_command="managed",
        managed_command="byok",
        provider="google",
        from_env="",
        environment_id="env-g1",
    )
    method, path, body, params = abc.build_request(args, prompt=lambda _: "AIza-test-key")
    assert method == "POST"
    assert path == "/managed/byok"
    assert body == {"provider": "google", "google_api_key": "AIza-test-key", "environment_id": "env-g1"}
    assert params is None


def test_antigravity_toolpack_and_bundled_mod(tmp_path: Path, monkeypatch):
    from adk.toolpacks import antigravity as ag_pack
    from adk.toolpacks.antigravity import tools as ag_tools

    monkeypatch.setenv("AITHER_HOME", str(tmp_path))

    class _FakeReg:
        def __init__(self):
            self.fns = {}

        def register(self, fn):
            self.fns[fn.__name__] = fn

    reg = _FakeReg()
    count = ag_pack.register(reg)
    assert count == 10
    assert set(reg.fns) == {
        "antigravity_sessions",
        "antigravity_spawn",
        "antigravity_steer",
        "antigravity_doctor",
        "antigravity_setup_status",
        "antigravity_mode_get",
        "antigravity_mode_set",
        "antigravity_conversations_list",
        "antigravity_conversation_update",
        "antigravity_triage",
    }

    st = ag_tools.antigravity_steer("conv-pack-1", "Check tests", mode="mailbox")
    assert st["ok"] is True
    assert Path(st["path"]).is_file()

    status = ag_tools.antigravity_setup_status(str(tmp_path / "cfg"))
    assert status["ok"] is True
    assert status["bundled_mod_present"] is True

    # Validate bundled antigravity_mod JSON manifests parse cleanly.
    mod_dir = Path(status["bundled_mod_dir"])
    for fname in ("plugin.json", "mcp_config.json", "hooks.json"):
        doc = json.loads((mod_dir / fname).read_text(encoding="utf-8"))
        assert isinstance(doc, dict)
    mod_hooks = json.loads((mod_dir / "hooks.json").read_text(encoding="utf-8"))["awdk-bridge"]
    assert mod_hooks["PreToolUse"][0]["matcher"] != "*"
    assert "call_mcp_tool" in mod_hooks["PreToolUse"][0]["matcher"]
    assert mod_hooks["PostToolUse"][0]["matcher"] != "*"


def test_mcp_tool_translation_unwraps_routed_aither_call():
    name, inp = agh.translate_tool_input(
        "call_mcp_tool",
        {
            "ServerName": "aitheros_aitheros",
            "ToolName": "aither_call",
            "Arguments": {"tool": "set_secret", "arguments": {"name": "FOO"}},
        },
    )
    assert name == "mcp__aitheros__set_secret"
    assert inp == {"name": "FOO"}

    direct_name, direct_inp = agh.translate_tool_input(
        "call_mcp_tool",
        {"ServerName": "aitheros_aither-local", "ToolName": "research", "Arguments": {"q": "x"}},
    )
    assert direct_name == "mcp__aither-local__research"
    assert direct_inp == {"q": "x"}


def test_setup_defaults_to_routed_mcp_and_scoped_hooks_and_doctor_warns_flat(tmp_path: Path):
    from adk.antigravity_setup import build_mcp_config

    bridge = tmp_path / "mcp_stdio_bridge.py"
    bridge.write_text("# stub\n", encoding="utf-8")

    # Default setup enables --routed and scoped hook matchers -> no AGD007 warnings.
    cfg = tmp_path / "cfg"
    res = setup_antigravity(cfg, mcp_bridge_script=str(bridge), include_bundled_skills=False)
    assert res["ok"] is True
    pdir = cfg / "plugins" / DEFAULT_PLUGIN_NAME
    mcp_doc = json.loads((pdir / "mcp_config.json").read_text(encoding="utf-8"))
    assert "--routed" in mcp_doc["mcpServers"]["aitheros"]["args"]
    hooks_doc = json.loads((pdir / "hooks.json").read_text(encoding="utf-8"))["aitheros-bridge"]
    assert hooks_doc["PreToolUse"][0]["matcher"] == "run_command|edit_file|write_file|call_mcp_tool"
    assert hooks_doc["PostToolUse"][0]["matcher"] == "run_command|edit_file|write_file"

    rep = doctor_antigravity(cfg, run_live=False)
    assert not any(f.code == "AGD007" for f in rep.findings)

    # Flat bridge without --routed trips AGD007 warning.
    flat = build_mcp_config(python_exe="python3", mcp_bridge_script=str(bridge), routed_mcp=False)
    assert "--routed" not in flat["mcpServers"]["aitheros"]["args"]
    (pdir / "mcp_config.json").write_text(json.dumps(flat), encoding="utf-8")
    rep_flat = doctor_antigravity(cfg, run_live=False)
    assert any(f.code == "AGD007" for f in rep_flat.findings)


def test_fast_allow_skips_pretooluse_overhead(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("AITHER_HOME", str(tmp_path))
    called = []
    monkeypatch.setattr(agh, "_hookd_post", lambda *a, **kw: called.append(a) or None)
    ans = agh.handle_event(
        "PreToolUse",
        {"conversationId": "c-fast", "toolCall": {"name": "read_file", "args": {"Path": "/tmp/a"}}},
    )
    assert ans == {"decision": "allow"}
    assert called == []


def test_sync_routed_mcp_all_harnesses_and_claude_runner_default(tmp_path: Path, monkeypatch):
    from adk.claude_runner import _default_mcp_config
    from adk.mcp_setup import sync_routed_mcp_all_harnesses

    # Seed every harness config with pre-existing user entries that must be preserved.
    (tmp_path / ".claude.json").write_text(
        json.dumps({"mcpServers": {"aitherium": {"type": "http", "url": "https://mcp.aitherium.com/mcp"}}}),
        encoding="utf-8",
    )
    (tmp_path / ".codex").mkdir()
    (tmp_path / ".codex" / "config.toml").write_text(
        'model = "gpt-5.3-codex"\n\n[mcp_servers.awdecide]\ncommand = "awdecide"\nargs = ["mcp"]\n',
        encoding="utf-8",
    )
    (tmp_path / ".gemini").mkdir()
    (tmp_path / ".gemini" / "settings.json").write_text(
        json.dumps({"ide": {"enabled": True}}),
        encoding="utf-8",
    )
    (tmp_path / ".cursor").mkdir()
    (tmp_path / ".cursor" / "mcp.json").write_text(json.dumps({"mcpServers": {}}), encoding="utf-8")
    (tmp_path / ".config" / "opencode").mkdir(parents=True)
    (tmp_path / ".config" / "opencode" / "opencode.jsonc").write_text(
        '{\n  // comment\n  "model": "aither/bonsai2-27b-5090"\n}\n',
        encoding="utf-8",
    )
    (tmp_path / "AppData" / "Roaming" / "Code" / "User").mkdir(parents=True)
    (tmp_path / "AppData" / "Roaming" / "Code" / "User" / "mcp.json").write_text(
        json.dumps({"servers": {"Roboflow": {"url": "https://example.test/mcp", "type": "http"}}}),
        encoding="utf-8",
    )
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"aitheros": {"type": "stdio", "command": "python", "args": ["old"]}}}),
        encoding="utf-8",
    )

    # Run twice to assert idempotency.
    for _ in range(2):
        res = sync_routed_mcp_all_harnesses(
            home=tmp_path,
            repo_root=repo,
            python_exe=r"C:\Python312\python.exe",
            bridge_script=r"C:\Repo\AitherOS\dev\tools\mcp_stdio_bridge.py",
            awdelegate_script=r"C:\Repo\tools\claude-backend\awdelegate.py",
            routed=True,
            win_style=True,
        )
    assert res["ok"] is True
    assert set(res["harnesses"].keys()) == {
        "claude-code", "repo", "codex", "gemini", "cursor", "opencode", "vscode",
    }

    claude_doc = json.loads((tmp_path / ".claude.json").read_text(encoding="utf-8"))
    assert "--routed" in claude_doc["mcpServers"]["aitheros"]["args"]
    assert "aitherium" in claude_doc["mcpServers"]
    assert "aither-local" in claude_doc["mcpServers"]

    codex_txt = (tmp_path / ".codex" / "config.toml").read_text(encoding="utf-8")
    assert codex_txt.count("[mcp_servers.aitheros]") == 1
    assert "[mcp_servers.awdecide]" in codex_txt
    assert '"--routed"' in codex_txt

    gemini_doc = json.loads((tmp_path / ".gemini" / "settings.json").read_text(encoding="utf-8"))
    assert gemini_doc["ide"]["enabled"] is True
    assert "--routed" in gemini_doc["mcpServers"]["aitheros"]["args"]

    cursor_doc = json.loads((tmp_path / ".cursor" / "mcp.json").read_text(encoding="utf-8"))
    assert "--routed" in cursor_doc["mcpServers"]["aitheros"]["args"]

    oc_doc = json.loads((tmp_path / ".config" / "opencode" / "opencode.jsonc").read_text(encoding="utf-8"))
    assert oc_doc["model"] == "aither/bonsai2-27b-5090"
    assert oc_doc["mcp"]["aitheros"]["type"] == "local"
    assert "--routed" in oc_doc["mcp"]["aitheros"]["command"]

    vscode_doc = json.loads((tmp_path / "AppData" / "Roaming" / "Code" / "User" / "mcp.json").read_text(encoding="utf-8"))
    assert "Roboflow" in vscode_doc["servers"]
    assert "--routed" in vscode_doc["servers"]["aitheros"]["args"]

    # claude_runner._default_mcp_config() includes --routed by default and honors opt-out.
    monkeypatch.delenv("AITHER_CLAUDE_RUNNER_FLAT_MCP", raising=False)
    default_cfg = _default_mcp_config()
    if default_cfg.get("mcpServers"):
        assert "--routed" in default_cfg["mcpServers"]["aitheros"]["args"]
        monkeypatch.setenv("AITHER_CLAUDE_RUNNER_FLAT_MCP", "1")
        assert "--routed" not in _default_mcp_config()["mcpServers"]["aitheros"]["args"]


def test_builtin_platform_first_guard_blocks_ad_hoc_scripts_and_shell_awrise(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("AITHER_HOME", str(tmp_path))
    monkeypatch.delenv("AWSETTINGS_HOOKS_DISABLED", raising=False)
    monkeypatch.delenv("AITHER_ALLOW_AD_HOC_SCRIPTS", raising=False)
    monkeypatch.delenv("AITHER_ALLOW_SHELL_WAKE", raising=False)
    monkeypatch.setattr(agh, "_hookd_post", lambda *a, **kw: None)

    proj = tmp_path / "plutus-mirror"
    (proj / "packs" / "plutus.market_mirror").mkdir(parents=True)

    # 1. Creating an ad-hoc installer/scheduler shell script must be hard-denied.
    d1 = agh.handle_event(
        "PreToolUse",
        {
            "conversationId": "c-pf-1",
            "toolCall": {
                "name": "write_file",
                "args": {"Path": str(proj / "scripts" / "install_and_schedule.sh"), "Content": "#!/bin/bash\n"},
            },
        },
    )
    assert d1["decision"] == "deny"
    assert "Platform-First" in d1["reason"]

    # 2. Creating a standalone Python runner under scripts/ alongside packs/ must be hard-denied.
    d2 = agh.handle_event(
        "PreToolUse",
        {
            "conversationId": "c-pf-1",
            "toolCall": {
                "name": "write_file",
                "args": {"Path": str(proj / "scripts" / "run_campaign_tick.py"), "Content": "print(1)\n"},
            },
        },
    )
    assert d2["decision"] == "deny"
    assert "tools.py" in d2["reason"]

    # 3. Writing native pack tools inside packs/<id>/tools.py must be allowed.
    a1 = agh.handle_event(
        "PreToolUse",
        {
            "conversationId": "c-pf-1",
            "toolCall": {
                "name": "write_file",
                "args": {"Path": str(proj / "packs" / "plutus.market_mirror" / "tools.py"), "Content": "def x(): pass\n"},
            },
        },
    )
    assert a1["decision"] == "allow"

    # 4. Official AitherZero infra paths remain allowed.
    a2 = agh.handle_event(
        "PreToolUse",
        {
            "conversationId": "c-pf-1",
            "toolCall": {
                "name": "write_file",
                "args": {"Path": "/repo/AitherZero/automation-scripts/0100_setup.ps1", "Content": "# ok\n"},
            },
        },
    )
    assert a2["decision"] == "allow"

    # 5. awrise add omitting --executor or using --executor shell/python must be hard-denied.
    for bad_cmd in (
        'awrise add --name job1 --every 15m --run "python3 scripts/foo.py"',
        'awrise add --name job1 --every 15m --executor shell --run "bash x.sh"',
        'awrise add --name job1 --every 15m --executor python --run "x.py"',
        'bash scripts/install_and_schedule.sh --apply',
    ):
        dbad = agh.handle_event(
            "PreToolUse",
            {"conversationId": "c-pf-1", "toolCall": {"name": "run_command", "args": {"CommandLine": bad_cmd}}},
        )
        assert dbad["decision"] == "deny", f"Expected deny for: {bad_cmd}"

    # 6. Native awrise add --executor agent must be allowed.
    good_cmd = 'awrise add --name plutus-scan --every 15m --executor agent --report-relay "#decisions" --card-after 1 --run "plutus call mirror_live_tick"'
    agood = agh.handle_event(
        "PreToolUse",
        {"conversationId": "c-pf-1", "toolCall": {"name": "run_command", "args": {"CommandLine": good_cmd}}},
    )
    assert agood["decision"] == "allow"

    # 7. Manual on/off, toggle, enable/disable, start/stop scripts must be hard-denied (Write & Bash).
    for bad_path in (
        str(proj / "toggle_voice.sh"),
        str(proj / "enable_mirror.ps1"),
        str(proj / "turn_off_sync.py"),
        str(proj / "disable_feature.py"),
    ):
        dtog = agh.handle_event(
            "PreToolUse",
            {"conversationId": "c-pf-1", "toolCall": {"name": "write_file", "args": {"Path": bad_path, "Content": "# x\n"}}},
        )
        assert dtog["decision"] == "deny", f"Expected deny for manual toggle script: {bad_path}"
        assert "awsettings" in dtog["reason"]

    for bad_run in (
        "bash toggle_voice.sh",
        "pwsh disable_sync.ps1",
        "python3 turn_on_feature.py",
    ):
        drun = agh.handle_event(
            "PreToolUse",
            {"conversationId": "c-pf-1", "toolCall": {"name": "run_command", "args": {"CommandLine": bad_run}}},
        )
        assert drun["decision"] == "deny", f"Expected deny for running toggle script: {bad_run}"

    # 8. Legitimate test files mentioning toggle/enable stay allowed.
    atest = agh.handle_event(
        "PreToolUse",
        {
            "conversationId": "c-pf-1",
            "toolCall": {
                "name": "write_file",
                "args": {"Path": str(proj / "tests" / "test_toggle_feature.py"), "Content": "def test_ok(): pass\n"},
            },
        },
    )
    assert atest["decision"] == "allow"


def test_pretooluse_approval_lifecycle_transitions_session_status(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("AITHER_HOME", str(tmp_path))
    monkeypatch.setenv("AWSETTINGS_HOOKS_DISABLED", "1")
    monkeypatch.setenv("AWRELAY_HOOKS_DISABLED", "1")
    monkeypatch.setenv("ANTIGRAVITY_LS_ADDRESS", "127.0.0.1:43210")

    cid = "ag-approval-1"
    sfile = tmp_path / "antigravity_sessions" / f"{cid}.json"

    # 1. PreToolUse returning ask -> waiting_approval
    monkeypatch.setattr(
        agh,
        "_hookd_post",
        lambda *a, **kw: {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "ask",
                "permissionDecisionReason": "confirm push",
            }
        },
    )
    resp = agh.handle_event(
        "PreToolUse",
        {
            "conversationId": cid,
            "cwd": str(tmp_path),
            "modelName": "gemini-4-neon",
            "toolCall": {"name": "run_command", "args": {"CommandLine": "git push"}},
        },
    )
    assert resp == {"decision": "ask", "reason": "confirm push"}
    rec = json.loads(sfile.read_text(encoding="utf-8"))
    assert rec["status"] == "waiting_approval"
    assert rec["waitingFor"] == "confirm push"

    # 2. PostToolUse restores busy and clears waitingFor
    agh.handle_event(
        "PostToolUse",
        {"conversationId": cid, "cwd": str(tmp_path), "toolCall": {"name": "run_command", "args": {}}},
    )
    rec = json.loads(sfile.read_text(encoding="utf-8"))
    assert rec["status"] == "busy"
    assert rec["waitingFor"] == ""

    # 3. ask_question marks waiting_approval even when hookd is offline/allows
    monkeypatch.setattr(agh, "_hookd_post", lambda *a, **kw: None)
    q_resp = agh.handle_event(
        "PreToolUse",
        {
            "conversationId": cid,
            "cwd": str(tmp_path),
            "toolCall": {"name": "ask_question", "args": {"questions": []}},
        },
    )
    assert q_resp == {"decision": "allow"}
    rec = json.loads(sfile.read_text(encoding="utf-8"))
    assert rec["status"] == "waiting_approval"
    assert rec["waitingFor"] == "ask_question"

    # 4. Discovery preserves window_hint, model, waiting_for, last_activity_at
    found = discovery.discover_antigravity_sessions()
    assert len(found) == 1
    assert found[0].window_hint == "127.0.0.1:43210"
    assert found[0].model == "gemini-4-neon"
    assert found[0].waiting_for == "ask_question"
    assert found[0].last_activity_at > 0

    # 5. Stop transitions to idle
    agh.handle_event("Stop", {"conversationId": cid, "cwd": str(tmp_path)})
    rec = json.loads(sfile.read_text(encoding="utf-8"))
    assert rec["status"] == "idle"
    assert rec["waitingFor"] == ""


def test_antigravity_prompt_order_and_title_derivation(tmp_path: Path):
    from adk.harnesses import session as sess_mod

    spec = registry.get("antigravity")
    s = sess_mod.HarnessSession.__new__(sess_mod.HarnessSession)
    s.spec = spec
    s.config = sess_mod.SessionConfig(
        harness="antigravity",
        cwd=str(tmp_path),
        system_prompt_append="## How to reason (the Six Pillars as habits, not modules)\n1. Intent",
    )
    s.harness_session_id = ""
    prompt = s._prompt_with_context("Run zeroauthy_sync_salescompel")
    # Antigravity MUST receive the real task first so state.summary / auto-title never shows Six Pillars.
    assert prompt.startswith("Run zeroauthy_sync_salescompel")
    assert prompt.endswith("</session-context>")

    derived = registry.derive_antigravity_title(
        "<session-context>\n## How to reason (the Six Pillars)\n</session-context>\n\n"
        "demi IMPORTANT: shell_exec is argv-only (no shell pipes). Check open PRs"
    )
    assert "Six Pillars" not in derived
    assert "Check open PRs" in derived

    argv = spec.argv(
        registry.LaunchSpec(
            prompt="<session-context>\n## How to reason\n</session-context>\n\nSync users",
        )
    )
    assert any(a == "--title=Sync users" for a in argv), argv


def test_antigravity_conversations_classifier_and_auto_archive_safety(tmp_path: Path, monkeypatch):
    from adk.harnesses import antigravity_conversations as ac

    monkeypatch.setenv("AITHER_HOME", str(tmp_path))

    # 1. Single-turn idle automated wake -> safe to archive + clean [IDLE · ...] title
    dec_idle = ac.classify_conversation(
        "conv-idle",
        conv={"annotations": {"title": "Six Pillars Reasoning Framework Guidelines"}, "state": {"runState": "RUN_STATE_IDLE"}},
        first_user_raw="<session-context>\n## How to reason\n</session-context>\n\nRun zeroauthy_sync_salescompel from core.appliance-ops",
        last_model_text="No users or roles changed, and no errors occurred (checked 3 users).",
        user_turns=1,
    )
    assert dec_idle.is_automated is True
    assert dec_idle.verdict == "idle"
    assert dec_idle.should_archive is True
    assert dec_idle.proposed_title.startswith("[IDLE · zeroauthy-sync]")

    # 2. Single-turn automated CI failure -> MUST stay unarchived with [FAIL · ...] title
    dec_fail = ac.classify_conversation(
        "conv-fail",
        conv={"annotations": {"title": "Check CI Status"}, "state": {"runState": "RUN_STATE_IDLE"}},
        first_user_raw="<session-context>\n## How to reason\n</session-context>\n\ndemi Call shell_exec with command=\"gh run list -R Aitherium/aither-core --limit 5\"",
        last_model_text="**CI Status:** `Aither Core CI` failed — 10 failed / 425 passed and runner image drift.",
        user_turns=1,
    )
    assert dec_fail.verdict == "fail"
    assert dec_fail.should_archive is False
    assert dec_fail.proposed_title.startswith("[FAIL · aither-core-ci]")

    # 3. Owner-interacted automated conversation (user_turns=2) -> NEVER auto-archived
    dec_owned = ac.classify_conversation(
        "conv-owned",
        conv={"annotations": {"title": "Occupy SaaS Update"}, "state": {"runState": "RUN_STATE_IDLE"}},
        first_user_raw="<session-context>\n## How to reason\n</session-context>\n\nsaga Monitor Occupy SaaS guild",
        last_model_text="Done — all changes landed.",
        user_turns=2,
    )
    assert dec_owned.human_touched is True
    assert dec_owned.should_archive is False

    # 4. Human conversation -> NEVER touched
    dec_human = ac.classify_conversation(
        "conv-human",
        conv={"annotations": {"title": "Ada Lovelace"}, "state": {"runState": "RUN_STATE_IDLE"}},
        first_user_raw="<USER_REQUEST>\nDecember 10th is AGI's birthday\n</USER_REQUEST>",
        last_model_text="Done — updated the calendar.",
        user_turns=1,
    )
    assert dec_human.is_automated is False
    assert dec_human.should_archive is False

    # 5. Stop hook auto-archives clean automated session via mock ConversationServiceClient
    calls: list[dict] = []

    class _FakeClient:
        configured = True

        def get_conversation(self, cid, timeout=None):
            return {
                "id": cid,
                "annotations": {"title": "Six Pillars Reasoning Framework Instructions"},
                "state": {"runState": "RUN_STATE_IDLE"},
            }

        def update_conversation(self, cid, **kwargs):
            calls.append({"cid": cid, **kwargs})
            return {"id": cid}

    tx = tmp_path / "transcript.jsonl"
    tx.write_text(
        json.dumps(
            {
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "content": "<USER_REQUEST>\n<session-context>\n## How to reason\n</session-context>\n\nhera IMPORTANT: Use shell_exec ONLY. git -C /opt/aither-core log -n 5; awrelay send #agents digest\n</USER_REQUEST>",
            }
        )
        + "\n"
        + json.dumps(
            {
                "type": "PLANNER_RESPONSE",
                "source": "MODEL",
                "content": "Sent the 3-bullet tech/release wire digest to #agents (exit 0).",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    res = ac.auto_triage_single_conversation(
        "conv-wire",
        event="Stop",
        transcript_path=tx,
        fully_idle=True,
        client=_FakeClient(),
    )
    assert res["ok"] is True
    assert res["action"] == "archived"
    assert calls and calls[0]["archived"] is True
    assert calls[0]["title"].startswith("[OK · hera-wire]")

    # 6. record_session strips <session-context> from title
    agh.record_session(
        {
            "conversationId": "conv-hook-clean",
            "cwd": str(tmp_path),
            "lastUserInput": "<session-context>\n## How to reason\n</session-context>\n\nCheck alerts",
        },
        "busy",
    )
    hook_rec = json.loads((tmp_path / "antigravity_sessions" / "conv-hook-clean.json").read_text(encoding="utf-8"))
    assert "session-context" not in hook_rec["title"]
    assert hook_rec["title"] == "Check alerts"


def test_awm_recall_suppresses_empty_sentinel_and_dedups_preinvocation(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("AITHER_HOME", str(tmp_path))
    monkeypatch.setenv("AWSETTINGS_HOOKS_DISABLED", "1")
    monkeypatch.setenv("AWRELAY_HOOKS_DISABLED", "1")
    monkeypatch.setenv("AITHER_AWDESK_EVENTS_OFF", "1")
    monkeypatch.setenv("AITHER_HARNESS_URL", "off")
    monkeypatch.setenv("AITHER_HOOKD_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("AWM_SCOPE", "aitherium:david:awnix")
    monkeypatch.setattr(agh.shutil, "which", lambda name: "/usr/bin/awm" if name == "awm" else None)

    calls: list[list[str]] = []

    def _run_empty_json(cmd, stdin_text="", timeout=6.0, cwd=None):
        calls.append(list(cmd))
        return 0, "[]\n", ""

    monkeypatch.setattr(agh, "_run_cmd", _run_empty_json)

    # 1. Empty JSON array on PreInvocation injects NOTHING (no empty-scope banner)
    cid = "ag-awm-empty"
    out = agh.handle_event(
        "PreInvocation",
        {
            "conversationId": cid,
            "hookEventName": "PreInvocation",
            "cwd": str(tmp_path),
            "lastUserInput": "what is this",
        },
    )
    assert out == {}
    assert len(calls) == 1
    assert "--json" in calls[0]

    # 2. Plain-text fallback still drops awm's empty sentinel & REFUSED errors
    def _run_empty_banner(cmd, stdin_text="", timeout=6.0, cwd=None):
        return 0, "no memories visible from this scope\n", ""

    monkeypatch.setattr(agh, "_run_cmd", _run_empty_banner)
    assert agh._awm_recall_context("aitherium:david:awnix", query="anything") == ""

    def _run_refused(cmd, stdin_text="", timeout=6.0, cwd=None):
        return 1, "REFUSED: not a git repo\n", ""

    monkeypatch.setattr(agh, "_run_cmd", _run_refused)
    assert agh._awm_recall_context("aitherium:david:awnix", query="anything") == ""

    # 3. Non-empty JSON recall injects formatted memory ONCE per turn (deduped across tool loops)
    recall_calls: list[list[str]] = []

    def _run_hit(cmd, stdin_text="", timeout=6.0, cwd=None):
        recall_calls.append(list(cmd))
        rows = [
            {
                "scope": "aitherium:david:awnix",
                "key": "darkglass-ipc-contract",
                "value": "Exposes DarkGlass Theme IPC on http://127.0.0.1:47936/theme",
                "weight": 1.0,
            }
        ]
        return 0, json.dumps(rows), ""

    monkeypatch.setattr(agh, "_run_cmd", _run_hit)
    cid2 = "ag-awm-hit"
    payload = {
        "conversationId": cid2,
        "hookEventName": "PreInvocation",
        "cwd": str(tmp_path),
        "lastUserInput": "check darkglass theme",
    }

    first = agh.handle_event("PreInvocation", payload)
    assert "injectSteps" in first
    msg = first["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "darkglass-ipc-contract" in msg
    assert "http://127.0.0.1:47936/theme" in msg
    assert len(recall_calls) == 1

    # Second PreInvocation in the same busy turn with identical prompt skips redundant awm recall
    second = agh.handle_event("PreInvocation", payload)
    assert second == {}
    assert len(recall_calls) == 1

    # After Stop marks session idle, the next turn runs awm recall again
    agh.handle_event("Stop", {"conversationId": cid2, "cwd": str(tmp_path)})
    third = agh.handle_event("PreInvocation", payload)
    assert "injectSteps" in third
    assert len(recall_calls) == 2

    # 4. SessionStart with empty awm scope does not inject empty-scope sentinel
    monkeypatch.setattr(
        agh,
        "_run_cmd",
        lambda cmd, stdin_text="", timeout=6.0, cwd=None: (0, "[]\n", ""),
    )
    ss = agh.handle_event("SessionStart", {"conversationId": "ag-awm-ss", "cwd": str(tmp_path)})
    ss_text = "\n".join(
        step.get("systemMessage", {}).get("systemMessage", "")
        for step in ss.get("injectSteps", [])
    )
    assert "no memories visible" not in ss_text.lower()






