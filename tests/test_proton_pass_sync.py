"""Unit tests for Proton Pass CLI mirror sync and break-glass pull integration."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from adk.sync.proton_pass import (
    DEFAULT_BREAKGLASS_VAULT,
    DEFAULT_MIRROR_VAULT,
    MAX_AGENT_REASON_LEN,
    ProtonPassAuthError,
    ProtonPassClient,
    ProtonPassCommandError,
    ProtonPassNotInstalledError,
    ProtonPassPolicyError,
    compute_secret_sha256,
    normalize_agent_reason,
    pull_secrets_from_proton_pass,
    sync_secret_to_proton_pass,
)
try:
    from adk.sync.targets import (
        format_sync_report,
        load_sync_config,
        parse_sync_config,
        sync_targets,
    )
    _HAS_SYNC_TARGETS = True
except ImportError:
    _HAS_SYNC_TARGETS = False
    format_sync_report = load_sync_config = parse_sync_config = sync_targets = None  # type: ignore[assignment]


def _cp(
    stdout: str = "",
    stderr: str = "",
    returncode: int = 0,
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


def _mock_http_resp(status_code: int, json_body: Any = None, text: str = ""):
    resp = MagicMock()
    resp.status_code = status_code
    resp.headers = {}
    if json_body is not None:
        resp.json.return_value = json_body
        resp.text = json.dumps(json_body)
        resp.content = resp.text.encode("utf-8")
    else:
        resp.text = text
        resp.content = text.encode("utf-8")
    resp.raise_for_status = MagicMock()
    return resp


class _RecordingRunner:
    """Mock subprocess runner recording every argv, stdin payload, and env."""

    def __init__(self, handler):
        self.handler = handler
        self.calls: list[dict[str, Any]] = []

    def __call__(
        self,
        cmd,
        *,
        input=None,
        text=True,
        capture_output=True,
        check=False,
        timeout=None,
        env=None,
    ):
        rec = {
            "argv": list(cmd),
            "input": input,
            "env": dict(env or {}),
            "timeout": timeout,
        }
        self.calls.append(rec)
        return self.handler(rec)

    def assert_zero_secrets_in_argv(self, *secrets: str) -> None:
        for rec in self.calls:
            argv_joined = " ".join(rec["argv"])
            assert "update" not in rec["argv"] or rec["argv"][1] != "item", (
                f"pass-cli item update must never be called: {rec['argv']}"
            )
            assert "--pat" not in rec["argv"], f"--pat must never appear on argv: {rec['argv']}"
            for secret in secrets:
                if secret:
                    assert secret not in argv_joined, (
                        f"Secret leaked into subprocess argv: {rec['argv']}"
                    )


class TestProtonPassAuthAndEnv:
    def test_auto_relogin_when_info_fails_and_env_isolation(self, tmp_path: Path):
        pat = "pst_testtoken_123456::SECRETKEY987"
        enc_key = "enc-key-sentinel-001"
        secret_val = "hf_super_secret_sentinel_value_999"
        session_dir = tmp_path / "pp-session"

        def _handle(rec):
            sub = rec["argv"][1:]
            if sub[:2] == ["info", "--output"]:
                return _cp(
                    stderr="Error: This operation requires an authenticated client",
                    returncode=1,
                )
            if sub == ["login"]:
                assert rec["env"].get("PROTON_PASS_PERSONAL_ACCESS_TOKEN") == pat
                return _cp(
                    stdout="Personal access token session created successfully",
                    returncode=0,
                )
            if sub[:2] == ["item", "list"]:
                return _cp(stdout=json.dumps({"items": [], "folders": []}))
            if sub[:3] == ["item", "create", "custom"]:
                return _cp(stdout="- Item ID: item_new_001\n")
            raise AssertionError(f"Unexpected command: {sub}")

        runner = _RecordingRunner(_handle)
        client = ProtonPassClient(
            cli_path="/fake/pass-cli",
            session_dir=session_dir,
            encryption_key=enc_key,
            pat_token=pat,
            runner=runner,
        )

        res = sync_secret_to_proton_pass(
            DEFAULT_MIRROR_VAULT,
            "HF_TOKEN",
            secret_val,
            metadata={"vault_key": "HF_TOKEN", "provider": "hf"},
            reason="Automated mirror test",
            client=client,
        )

        assert res.action == "created"
        assert res.item_id == "item_new_001"
        assert res.sha256_prefix == compute_secret_sha256(secret_val)[:12]
        assert session_dir.is_dir()

        # Verify zero secrets in any argv across info, login, list, create
        runner.assert_zero_secrets_in_argv(secret_val, pat, enc_key)

        # Verify command sequence: info -> login -> item list -> item create custom
        cmds = [c["argv"][1:4] for c in runner.calls]
        assert cmds[0] == ["info", "--output", "json"]
        assert cmds[1] == ["login"]
        assert cmds[2] == ["item", "list", "--vault-name"]
        assert cmds[3] == ["item", "create", "custom"]

        # Verify env invariants on every call
        for rec in runner.calls:
            env = rec["env"]
            assert env["PROTON_PASS_SESSION_DIR"] == str(session_dir)
            assert env["PROTON_PASS_KEY_PROVIDER"] == "env"
            assert env["PROTON_PASS_ENCRYPTION_KEY"] == enc_key
            assert env["PROTON_PASS_DISABLE_TELEMETRY"] == "1"
            assert env["PROTON_PASS_NO_UPDATE_CHECK"] == "1"

        # PAT must NOT leak into non-login calls
        assert "PROTON_PASS_PERSONAL_ACCESS_TOKEN" not in runner.calls[2]["env"]
        assert "PROTON_PASS_PERSONAL_ACCESS_TOKEN" not in runner.calls[3]["env"]

        # Verify create call used stdin template JSON and PROTON_PASS_AGENT_REASON
        create_call = runner.calls[3]
        assert create_call["argv"] == [
            "/fake/pass-cli",
            "item",
            "create",
            "custom",
            "--vault-name",
            DEFAULT_MIRROR_VAULT,
            "--from-template",
            "-",
        ]
        assert create_call["env"]["PROTON_PASS_AGENT_REASON"] == "Automated mirror test"
        tpl = json.loads(create_call["input"])
        assert tpl["title"] == "HF_TOKEN"
        assert tpl["sections"] == []
        assert secret_val not in tpl["note"]
        assert compute_secret_sha256(secret_val) in tpl["note"]
        fields_by_title = {f["title"]: f for f in tpl["extra_fields"]}
        assert fields_by_title["value"] == {"kind": "hidden", "title": "value", "value": secret_val}
        assert fields_by_title["sha256"] == {
            "kind": "text",
            "title": "sha256",
            "value": compute_secret_sha256(secret_val),
        }
        assert fields_by_title["provider"]["value"] == "hf"

    def test_relogin_mid_run_when_2h_session_expires(self, tmp_path: Path):
        pat = "pst_relogin_mid_run::KEY"
        list_calls = {"n": 0}

        def _handle(rec):
            sub = rec["argv"][1:]
            if sub[:2] == ["info", "--output"]:
                return _cp(stdout='{"username": "agent"}', returncode=0)
            if sub == ["login"]:
                return _cp(stdout="logged in", returncode=0)
            if sub[:2] == ["item", "list"]:
                list_calls["n"] += 1
                if list_calls["n"] == 1:
                    return _cp(stderr="Error: session expired (401 Unauthorized)", returncode=1)
                return _cp(stdout=json.dumps({"items": [], "folders": []}), returncode=0)
            raise AssertionError(f"Unexpected: {sub}")

        runner = _RecordingRunner(_handle)
        client = ProtonPassClient(
            cli_path="/fake/pass-cli",
            session_dir=tmp_path / "sess",
            pat_token=pat,
            runner=runner,
        )
        items = client.list_items(DEFAULT_MIRROR_VAULT)
        assert items == []
        cmds = [c["argv"][1:3] for c in runner.calls]
        assert cmds == [["info", "--output"], ["item", "list"], ["login"], ["item", "list"]]
        runner.assert_zero_secrets_in_argv(pat)

    def test_missing_pass_cli_and_unset_pat_clean_errors(self, tmp_path: Path, monkeypatch):
        monkeypatch.delenv("PROTON_PASS_CLI_BIN", raising=False)
        monkeypatch.delenv("PROTON_PASS_PERSONAL_ACCESS_TOKEN", raising=False)

        with patch("adk.sync.proton_pass.shutil.which", return_value=None), \
             patch("adk.sync.proton_pass.Path.is_file", return_value=False):
            client_missing = ProtonPassClient(session_dir=tmp_path / "s1")
            with pytest.raises(ProtonPassNotInstalledError, match="pass-cli"):
                client_missing.check_session()

        # Installed binary, inactive session, unset PAT -> clean ProtonPassAuthError
        runner = _RecordingRunner(lambda rec: _cp(stderr="no session", returncode=1))
        client_no_pat = ProtonPassClient(
            cli_path="/fake/pass-cli",
            session_dir=tmp_path / "s2",
            pat_token="",
            runner=runner,
        )
        with pytest.raises(ProtonPassAuthError, match="PROTON_PASS_PERSONAL_ACCESS_TOKEN"):
            client_no_pat.ensure_session()

    def test_agent_reason_normalized_and_clamped_to_300_chars(self):
        assert normalize_agent_reason("") != ""
        assert normalize_agent_reason("   \n\t  ") != ""
        long_reason = "sync " * 100
        norm = normalize_agent_reason(long_reason)
        assert 1 <= len(norm) <= MAX_AGENT_REASON_LEN
        assert "\n" not in norm

    def test_error_messages_redact_secret_and_pat(self, tmp_path: Path):
        pat = "pst_super_secret_pat::ZZZ"
        secret_val = "sk_live_never_appear_in_error_12345"

        def _handle(rec):
            sub = rec["argv"][1:]
            if sub[:2] == ["info", "--output"]:
                return _cp(stdout="{}", returncode=0)
            if sub[:2] == ["item", "list"]:
                return _cp(stdout='{"items": [], "folders": []}', returncode=0)
            if sub[:3] == ["item", "create", "custom"]:
                return _cp(stderr=f"failed to save {secret_val} with {pat}", returncode=1)
            raise AssertionError(sub)

        client = ProtonPassClient(
            cli_path="/fake/pass-cli",
            session_dir=tmp_path / "sess",
            pat_token=pat,
            runner=_RecordingRunner(_handle),
        )
        with pytest.raises(ProtonPassCommandError) as exc_info:
            sync_secret_to_proton_pass(
                DEFAULT_MIRROR_VAULT,
                "STRIPE_SECRET_KEY",
                secret_val,
                client=client,
            )
        msg = str(exc_info.value)
        assert secret_val not in msg
        assert pat not in msg
        assert "[REDACTED]" in msg


class TestSha256SkipAndAtomicRotation:
    def test_unchanged_secret_skips_writes_via_sha256(self, tmp_path: Path):
        secret_val = "cf_token_unchanged_sentinel_777"
        digest = compute_secret_sha256(secret_val)

        def _handle(rec):
            sub = rec["argv"][1:]
            if sub[:2] == ["info", "--output"]:
                return _cp(stdout="{}")
            if sub[:2] == ["item", "list"]:
                return _cp(stdout=json.dumps({
                    "items": [{"item_id": "id_existing_1", "title": "CLOUDFLARE_API_TOKEN"}],
                    "folders": [],
                }))
            if sub[:2] == ["item", "view"]:
                assert rec["env"].get("PROTON_PASS_AGENT_REASON")
                return _cp(stdout=json.dumps({
                    "item": {
                        "id": "id_existing_1",
                        "content": {
                            "title": "CLOUDFLARE_API_TOKEN",
                            "note": (
                                "Managed by AitherSecrets mirror | "
                                f"key=CLOUDFLARE_API_TOKEN | sha256={digest}"
                            ),
                            "extra_fields": [
                                {"name": "sha256", "content": {"Text": digest}},
                                {"name": "value", "content": {"Hidden": secret_val}},
                            ],
                        },
                    }
                }))
            raise AssertionError(f"Write command must not be called on unchanged secret: {sub}")

        runner = _RecordingRunner(_handle)
        client = ProtonPassClient(
            cli_path="/fake/pass-cli", session_dir=tmp_path / "s", runner=runner,
        )
        res = sync_secret_to_proton_pass(
            DEFAULT_MIRROR_VAULT, "CLOUDFLARE_API_TOKEN", secret_val, client=client,
        )
        assert res.action == "unchanged"
        assert res.item_id == "id_existing_1"
        assert res.trashed_item_ids == []
        runner.assert_zero_secrets_in_argv(secret_val)
        assert not any(
            c["argv"][1:3] in (["item", "create"], ["item", "trash"])
            for c in runner.calls
        )

    def test_rotation_creates_new_item_before_trashing_old_item(self, tmp_path: Path):
        old_val = "old-secret-value-111"
        new_val = "new-secret-value-222"
        old_sha = compute_secret_sha256(old_val)
        new_sha = compute_secret_sha256(new_val)
        events: list[str] = []

        def _handle(rec):
            sub = rec["argv"][1:]
            if sub[:2] == ["info", "--output"]:
                return _cp(stdout="{}")
            if sub[:2] == ["item", "list"]:
                return _cp(stdout=json.dumps({
                    "items": [{"item_id": "item_old_99", "title": "HF_TOKEN_WRITE"}],
                    "folders": [],
                }))
            if sub[:2] == ["item", "view"]:
                return _cp(stdout=json.dumps({
                    "item": {
                        "id": "item_old_99",
                        "content": {
                            "title": "HF_TOKEN_WRITE",
                            "extra_fields": [{"name": "sha256", "content": {"Text": old_sha}}],
                        },
                    }
                }))
            if sub[:3] == ["item", "create", "custom"]:
                events.append("create")
                tpl = json.loads(rec["input"])
                assert any(
                    f["title"] == "sha256" and f["value"] == new_sha
                    for f in tpl["extra_fields"]
                )
                assert rec["env"].get("PROTON_PASS_AGENT_REASON")
                return _cp(stdout="Custom item created\n- Item ID: item_new_100\n")
            if sub[:2] == ["item", "trash"]:
                events.append("trash")
                assert sub == [
                    "item",
                    "trash",
                    "--vault-name",
                    DEFAULT_MIRROR_VAULT,
                    "--item-id",
                    "item_old_99",
                ]
                assert rec["env"].get("PROTON_PASS_AGENT_REASON")
                return _cp(stdout="Item moved to trash")
            raise AssertionError(f"Unexpected: {sub}")

        runner = _RecordingRunner(_handle)
        client = ProtonPassClient(
            cli_path="/fake/pass-cli", session_dir=tmp_path / "s", runner=runner,
        )
        res = sync_secret_to_proton_pass(
            DEFAULT_MIRROR_VAULT,
            "HF_TOKEN_WRITE",
            new_val,
            reason="Rotate HF write token",
            client=client,
        )
        assert res.action == "rotated"
        assert res.item_id == "item_new_100"
        assert res.trashed_item_ids == ["item_old_99"]
        assert events == ["create", "trash"]
        runner.assert_zero_secrets_in_argv(old_val, new_val)

    def test_rotation_relists_to_confirm_new_id_when_create_stdout_has_no_id(self, tmp_path: Path):
        new_val = "rotated-secret-relist-333"
        old_sha = compute_secret_sha256("previous-value-000")
        list_count = {"n": 0}
        events: list[str] = []

        def _handle(rec):
            sub = rec["argv"][1:]
            if sub[:2] == ["info", "--output"]:
                return _cp(stdout="{}")
            if sub[:2] == ["item", "list"]:
                list_count["n"] += 1
                if list_count["n"] == 1:
                    return _cp(
                        stdout=json.dumps({"items": [{"item_id": "old_1", "title": "API_KEY"}]})
                    )
                return _cp(stdout=json.dumps({
                    "items": [
                        {"item_id": "old_1", "title": "API_KEY"},
                        {"item_id": "new_2", "title": "API_KEY"},
                    ]
                }))
            if sub[:2] == ["item", "view"]:
                return _cp(stdout=json.dumps({
                    "item": {"id": "old_1", "content": {"title": "API_KEY", "extra_fields": [
                        {"name": "sha256", "content": {"Text": old_sha}}
                    ]}}
                }))
            if sub[:3] == ["item", "create", "custom"]:
                events.append("create")
                return _cp(stdout="Item created successfully")  # no ID in stdout
            if sub[:2] == ["item", "trash"]:
                events.append(f"trash:{sub[-1]}")
                return _cp(stdout="Trashed")
            raise AssertionError(sub)

        runner = _RecordingRunner(_handle)
        client = ProtonPassClient(
            cli_path="/fake/pass-cli", session_dir=tmp_path / "s", runner=runner,
        )
        res = sync_secret_to_proton_pass(DEFAULT_MIRROR_VAULT, "API_KEY", new_val, client=client)
        assert res.action == "rotated"
        assert res.item_id == "new_2"
        assert res.trashed_item_ids == ["old_1"]
        assert events == ["create", "trash:old_1"]

    def test_rotation_never_trashes_old_item_if_create_fails_or_unconfirmed(self, tmp_path: Path):
        old_sha = compute_secret_sha256("old-safe-value")

        def _handle_create_fail(rec):
            sub = rec["argv"][1:]
            if sub[:2] == ["info", "--output"]:
                return _cp(stdout="{}")
            if sub[:2] == ["item", "list"]:
                return _cp(
                    stdout=json.dumps({
                        "items": [{"item_id": "old_safe_1", "title": "STRIPE_SECRET_KEY"}]
                    })
                )
            if sub[:2] == ["item", "view"]:
                return _cp(stdout=json.dumps({
                    "item": {
                        "id": "old_safe_1",
                        "content": {
                            "title": "STRIPE_SECRET_KEY",
                            "extra_fields": [
                                {"name": "sha256", "content": {"Text": old_sha}}
                            ],
                        },
                    }
                }))
            if sub[:3] == ["item", "create", "custom"]:
                return _cp(stderr="503 Service Unavailable", returncode=1)
            if sub[:2] == ["item", "trash"]:
                raise AssertionError("MUST NOT trash old item when create failed!")
            raise AssertionError(sub)

        runner = _RecordingRunner(_handle_create_fail)
        client = ProtonPassClient(
            cli_path="/fake/pass-cli", session_dir=tmp_path / "s", runner=runner,
        )
        with pytest.raises(ProtonPassCommandError):
            sync_secret_to_proton_pass(
                DEFAULT_MIRROR_VAULT, "STRIPE_SECRET_KEY", "new-val-444", client=client,
            )
        assert not any(c["argv"][1:3] == ["item", "trash"] for c in runner.calls)

    def test_separation_of_duties_refuses_breakglass_vault_and_root_passphrase(
        self, tmp_path: Path,
    ):
        def _deny_cli(rec):
            raise AssertionError("must not invoke CLI")

        runner = _RecordingRunner(_deny_cli)
        client = ProtonPassClient(
            cli_path="/fake/pass-cli", session_dir=tmp_path / "s", runner=runner,
        )

        with pytest.raises(ProtonPassPolicyError, match="break-glass"):
            sync_secret_to_proton_pass(
                DEFAULT_BREAKGLASS_VAULT, "HF_TOKEN", "secret-val", client=client,
            )

        with pytest.raises(ProtonPassPolicyError, match="ROOT_KEY_ESCROW_PASSPHRASE"):
            sync_secret_to_proton_pass(
                DEFAULT_MIRROR_VAULT,
                "ROOT_KEY_ESCROW_PASSPHRASE",
                "super-root-passphrase",
                client=client,
            )

        for self_key in (
            "PROTON_PASS_MIRROR_TOKEN",
            "PROTON_PASS_AGENT_TOKEN",
            "PROTON_PASS_PERSONAL_ACCESS_TOKEN",
            "PROTON_PASS_ENCRYPTION_KEY",
        ):
            with pytest.raises(ProtonPassPolicyError, match=self_key):
                sync_secret_to_proton_pass(
                    DEFAULT_MIRROR_VAULT,
                    self_key,
                    "pst_never_mirror_self::SECRET",
                    client=client,
                )


class TestBreakGlassPullAndCli:
    def test_pull_secrets_restores_into_local_encrypted_keyring(self, tmp_path: Path):
        hf_secret = "hf_restored_sentinel_abc"
        stripe_secret = "sk_restored_sentinel_xyz"

        def _handle(rec):
            sub = rec["argv"][1:]
            if sub[:2] == ["info", "--output"]:
                return _cp(stdout="{}")
            if sub[:2] == ["item", "list"]:
                return _cp(stdout=json.dumps({
                    "items": [
                        {"item_id": "id_hf", "title": "HF_TOKEN", "modify_time": 100},
                        {"item_id": "id_stripe", "title": "STRIPE_SECRET_KEY", "modify_time": 200},
                        {"item_id": "id_other", "title": "UNREQUESTED_KEY", "modify_time": 300},
                    ],
                    "folders": [],
                }))
            if sub[:2] == ["item", "view"]:
                assert rec["env"].get("PROTON_PASS_AGENT_REASON") == "Break-glass disaster restore"
                item_id = sub[sub.index("--item-id") + 1]
                if item_id == "id_hf":
                    return _cp(stdout=json.dumps({
                        "item": {
                            "id": "id_hf",
                            "content": {
                                "title": "HF_TOKEN",
                                "extra_fields": [
                                    {"name": "vault_key", "content": {"Text": "HF_TOKEN"}},
                                    {"name": "value", "content": {"Hidden": hf_secret}},
                                ],
                            },
                        }
                    }))
                if item_id == "id_stripe":
                    # Test sections.section_fields format too
                    return _cp(stdout=json.dumps({
                        "item": {
                            "id": "id_stripe",
                            "content": {
                                "title": "STRIPE_SECRET_KEY",
                                "content": {
                                    "Custom": {
                                        "sections": [
                                            {
                                                "section_name": "Secret",
                                                "section_fields": [
                                                    {
                                                        "name": "value",
                                                        "content": {"Hidden": stripe_secret},
                                                    }
                                                ],
                                            }
                                        ]
                                    }
                                },
                            },
                        }
                    }))
                raise AssertionError(f"Unrequested item viewed: {item_id}")
            raise AssertionError(sub)

        runner = _RecordingRunner(_handle)
        client = ProtonPassClient(
            cli_path="/fake/pass-cli", session_dir=tmp_path / "s", runner=runner,
        )

        saved_store: dict[str, str] = {"EXISTING_LOCAL": "keep-me"}

        def _fake_load():
            return dict(saved_store)

        def _fake_save(data):
            saved_store.clear()
            saved_store.update(data)

        with patch("adk.builtin_tools._load_secrets", side_effect=_fake_load), \
             patch("adk.builtin_tools._save_secrets", side_effect=_fake_save):
            restored = pull_secrets_from_proton_pass(
                DEFAULT_MIRROR_VAULT,
                keys=["HF_TOKEN", "STRIPE_SECRET_KEY"],
                reason="Break-glass disaster restore",
                client=client,
            )

        assert restored == {"HF_TOKEN": hf_secret, "STRIPE_SECRET_KEY": stripe_secret}
        assert saved_store == {
            "EXISTING_LOCAL": "keep-me",
            "HF_TOKEN": hf_secret,
            "STRIPE_SECRET_KEY": stripe_secret,
        }
        runner.assert_zero_secrets_in_argv(hf_secret, stripe_secret)

    def test_cli_secret_pull_from_proton_pass_never_prints_values(self, capsys):
        from adk.cli import cmd_secret

        secret_val = "hf_cli_never_print_99999"
        args = SimpleNamespace(
            secret_command="pull",
            from_proton_pass=True,
            vault="Aither-Breakglass",
            keys=["HF_TOKEN"],
            reason="Operator break-glass recovery",
        )
        with patch(
            "adk.sync.proton_pass.pull_secrets_from_proton_pass",
            return_value={"HF_TOKEN": secret_val},
        ) as mock_pull:
            rc = cmd_secret(args)

        assert rc == 0
        mock_pull.assert_called_once_with(
            "Aither-Breakglass",
            keys=["HF_TOKEN"],
            reason="Operator break-glass recovery",
        )
        out = capsys.readouterr().out
        assert "HF_TOKEN" in out
        assert "Aither-Breakglass" in out
        assert secret_val not in out


@pytest.mark.skipif(not _HAS_SYNC_TARGETS, reason="adk.sync.targets is not shipped in standalone awdk")
class TestSyncTargetsProtonPassIntegration:
    def test_parse_top_level_and_per_secret_proton_pass_config(self):
        doc = {
            "vault": {"mesh_url": "https://100.64.0.2:8111"},
            "proton_pass": {
                "vault": "AitherSecrets-Mirror",
                "mirror_all": True,
                "exclude": ["SKIP_ME"],
                "secrets": [
                    {"vault_key": "EXTRA_KEY", "item_title": "EXTRA_ITEM"},
                ],
            },
            "secrets": [
                {"vault_key": "HF_TOKEN", "provider": "huggingface", "required_scopes": ["read"]},
                {"vault_key": "SKIP_ME", "provider": "generic"},
                {"vault_key": "OPT_OUT_KEY", "provider": "generic", "proton_pass": False},
                {
                    "vault_key": "CUSTOM_KEY",
                    "provider": "generic",
                    "proton_pass": {"vault": "CustomVault", "item_title": "CustomTitle"},
                },
            ],
        }
        url_hint, specs = parse_sync_config(doc)
        assert url_hint == "https://100.64.0.2:8111"
        pp_specs = [s for s in specs if s.target_kind == "proton_pass"]
        by_key = {(s.vault_key, s.destination, s.target_name) for s in pp_specs}
        assert by_key == {
            ("HF_TOKEN", "AitherSecrets-Mirror", "HF_TOKEN"),
            ("CUSTOM_KEY", "CustomVault", "CustomTitle"),
            ("EXTRA_KEY", "AitherSecrets-Mirror", "EXTRA_ITEM"),
        }

    def test_real_secrets_sync_yaml_parses_proton_pass_cleanly(self):
        cfg_path = Path(__file__).resolve().parents[2] / "AitherOS" / "config" / "secrets-sync.yaml"
        assert cfg_path.is_file()
        url_hint, specs = load_sync_config(cfg_path)
        assert url_hint == "https://100.64.0.2:8111"

        pp_specs = [s for s in specs if s.target_kind == "proton_pass"]
        gh_specs = [s for s in specs if s.target_kind == "github_actions"]
        kr_specs = [s for s in specs if s.target_kind == "local_keyring"]

        assert len(pp_specs) >= 10
        assert all(s.destination == "AitherSecrets-Mirror" for s in pp_specs)
        excluded_keys = {
            "ROOT_KEY_ESCROW_PASSPHRASE",
            "PROTON_PASS_MIRROR_TOKEN",
            "PROTON_PASS_AGENT_TOKEN",
            "PROTON_PASS_PERSONAL_ACCESS_TOKEN",
            "PROTON_PASS_ENCRYPTION_KEY",
        }
        assert not any(s.vault_key in excluded_keys for s in pp_specs)
        import yaml
        raw_doc = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
        cfg_exclude = set(raw_doc["proton_pass"]["exclude"])
        assert excluded_keys.issubset(cfg_exclude)
        assert len(gh_specs) >= 8
        assert len(kr_specs) >= 6

    def test_sync_targets_proton_pass_dry_run_and_live(self, tmp_path: Path):
        cfg = tmp_path / "secrets-sync.yaml"
        cfg.write_text(
            "vault:\n"
            "  mesh_url: https://100.64.0.2:8111\n"
            "proton_pass:\n"
            "  vault: AitherSecrets-Mirror\n"
            "  mirror_all: true\n"
            "secrets:\n"
            "  - vault_key: STRIPE_SECRET_KEY\n"
            "    provider: generic\n",
            encoding="utf-8",
        )
        sentinel = "sk_live_sync_targets_sentinel_888"
        vault_client = MagicMock()
        vault_client.get.return_value = _mock_http_resp(
            200, {"name": "STRIPE_SECRET_KEY", "value": sentinel},
        )

        # Dry-run MUST NOT invoke pass-cli subprocesses
        runner_dry = _RecordingRunner(
            lambda rec: (_ for _ in ()).throw(AssertionError("dry-run must not invoke pass-cli"))
        )
        pp_dry = ProtonPassClient(
            cli_path="/fake/pass-cli", session_dir=tmp_path / "sd", runner=runner_dry,
        )
        outcomes_dry = sync_targets(
            config_path=str(cfg),
            dry_run=True,
            target_filter="proton_pass",
            vault_client=vault_client,
            proton_pass_client=pp_dry,
        )
        assert len(outcomes_dry) == 1
        assert outcomes_dry[0].status == "DRY_RUN_OK"
        assert outcomes_dry[0].spec.target_kind == "proton_pass"
        assert outcomes_dry[0].spec.destination == "AitherSecrets-Mirror"
        assert sentinel not in format_sync_report(outcomes_dry, dry_run=True)
        assert sentinel not in json.dumps([o.to_dict() for o in outcomes_dry])

        # Live sync creates custom item via stdin JSON
        def _handle_live(rec):
            sub = rec["argv"][1:]
            if sub[:2] == ["info", "--output"]:
                return _cp(stdout="{}")
            if sub[:2] == ["item", "list"]:
                return _cp(stdout='{"items": [], "folders": []}')
            if sub[:3] == ["item", "create", "custom"]:
                tpl = json.loads(rec["input"])
                assert tpl["title"] == "STRIPE_SECRET_KEY"
                return _cp(stdout="- Item ID: pp_item_777\n")
            raise AssertionError(sub)

        runner_live = _RecordingRunner(_handle_live)
        pp_live = ProtonPassClient(
            cli_path="/fake/pass-cli", session_dir=tmp_path / "sl", runner=runner_live,
        )
        outcomes_live = sync_targets(
            config_path=str(cfg),
            dry_run=False,
            target_filter="proton_pass",
            vault_client=vault_client,
            proton_pass_client=pp_live,
        )
        assert len(outcomes_live) == 1
        assert outcomes_live[0].status == "SYNCED"
        assert sentinel not in format_sync_report(outcomes_live)
        assert sentinel not in json.dumps([o.to_dict() for o in outcomes_live])
        runner_live.assert_zero_secrets_in_argv(sentinel)

    def test_sync_targets_dry_run_rejects_breakglass_vault_policy_violation(self, tmp_path: Path):
        cfg = tmp_path / "bad-sync.yaml"
        cfg.write_text(
            "proton_pass:\n"
            "  vault: Aither-Breakglass\n"
            "  secrets:\n"
            "    - STRIPE_SECRET_KEY\n",
            encoding="utf-8",
        )
        vault_client = MagicMock()
        vault_client.get.return_value = _mock_http_resp(
            200, {"name": "STRIPE_SECRET_KEY", "value": "sk_test_val"},
        )
        outcomes = sync_targets(
            config_path=str(cfg),
            dry_run=True,
            target_filter="proton_pass",
            vault_client=vault_client,
        )
        assert len(outcomes) == 1
        assert outcomes[0].status == "FAILED"
        assert "break-glass" in outcomes[0].message.lower()

    def test_sync_targets_dry_run_rejects_mirror_and_agent_tokens(self, tmp_path: Path):
        cfg = tmp_path / "self-token-sync.yaml"
        cfg.write_text(
            "proton_pass:\n"
            "  vault: AitherSecrets-Mirror\n"
            "  secrets:\n"
            "    - PROTON_PASS_MIRROR_TOKEN\n"
            "    - PROTON_PASS_AGENT_TOKEN\n",
            encoding="utf-8",
        )
        vault_client = MagicMock()
        vault_client.get.side_effect = lambda path: _mock_http_resp(
            200, {"name": path.split("/")[-1], "value": "pst_token_sentinel::KEY"},
        )
        outcomes = sync_targets(
            config_path=str(cfg),
            dry_run=True,
            target_filter="proton_pass",
            vault_client=vault_client,
        )
        assert len(outcomes) == 2
        assert all(o.status == "FAILED" for o in outcomes)
        assert all("never mirror" in o.message.lower() for o in outcomes)
