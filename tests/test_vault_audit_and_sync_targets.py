"""Unit tests for ``adk vault audit`` and ``adk secret sync-targets``."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

try:
    from adk.sync.targets import (
        format_sync_report,
        parse_sync_config,
        sync_targets,
    )
    _HAS_SYNC_TARGETS = True
except ImportError:
    _HAS_SYNC_TARGETS = False
    format_sync_report = parse_sync_config = sync_targets = None  # type: ignore[assignment]
from adk.vault_audit import (
    AuditResult,
    audit_vault,
    classify_secret_provider,
    format_audit_table,
    verify_aws_credentials,
    verify_cf_token,
    verify_gh_token,
    verify_hf_token,
)


def _mock_response(status_code: int, json_body=None, text: str = "", headers: dict | None = None):
    resp = MagicMock()
    resp.status_code = status_code
    resp.headers = headers or {}
    if json_body is not None:
        resp.json.return_value = json_body
        resp.content = json.dumps(json_body).encode("utf-8")
        resp.text = json.dumps(json_body)
    else:
        resp.content = text.encode("utf-8")
        resp.text = text
    resp.raise_for_status = MagicMock()
    return resp


class TestProviderClassification:
    def test_explicit_metadata_wins(self):
        assert classify_secret_provider({"name": "CUSTOM_KEY", "provider": "huggingface"}) == "hf"
        assert classify_secret_provider({"name": "CUSTOM_GH", "metadata": {"provider": "github"}}) == "gh"
        assert classify_secret_provider({"name": "AWS_SECRET_ACCESS_KEY", "provider": "aws"}) is None

    def test_name_heuristics_and_non_token_exclusions(self):
        assert classify_secret_provider({"name": "HF_TOKEN"}) == "hf"
        assert classify_secret_provider({"name": "HF_TOKEN_WRITE"}) == "hf"
        assert classify_secret_provider({"name": "HF_HOME"}) is None
        assert classify_secret_provider({"name": "GITHUB_TOKEN"}) == "gh"
        assert classify_secret_provider({"name": "GH_PAT"}) == "gh"
        assert classify_secret_provider({"name": "GITHUB_CLIENT_ID"}) is None
        assert classify_secret_provider({"name": "GITHUB_WEBHOOK_SECRET"}) is None
        assert classify_secret_provider({"name": "AWS_ACCESS_KEY_ID"}) == "aws"
        assert classify_secret_provider({"name": "AWS_SECRET_ACCESS_KEY"}) is None
        assert classify_secret_provider({"name": "AWS_REGION"}) is None
        assert classify_secret_provider({"name": "CLOUDFLARE_API_TOKEN"}) == "cf"
        assert classify_secret_provider({"name": "CLOUDFLARE_ZONE_ID"}) is None


class TestProviderVerifiers:
    def test_hf_read_vs_write_and_scope_drift(self):
        secret_sentinel = "fake-hf-sentinel-value-999"

        read_http = MagicMock()
        read_http.get.return_value = _mock_response(
            200,
            {
                "name": "wizzense",
                "auth": {"accessToken": {"role": "read"}},
                "orgs": [{"name": "Aitherium", "roleInOrg": "admin"}],
            },
        )
        res_ok = verify_hf_token(
            secret_sentinel, expected_scopes=["read"], secret_name="HF_TOKEN", http_client=read_http,
        )
        assert res_ok.status == "OK"
        assert "read" in res_ok.scopes
        assert secret_sentinel not in res_ok.scopes

        # Same read token expected to have write scope -> SCOPE_DRIFT!
        res_drift = verify_hf_token(
            secret_sentinel,
            expected_scopes=["write", "org:Aitherium"],
            secret_name="HF_TOKEN_WRITE",
            http_client=read_http,
        )
        assert res_drift.status == "SCOPE_DRIFT"
        assert "write" in res_drift.detail
        assert secret_sentinel not in res_drift.scopes

        # Write token with Aitherium admin -> OK!
        write_http = MagicMock()
        write_http.get.return_value = _mock_response(
            200,
            {
                "name": "wizzense",
                "auth": {"accessToken": {"role": "write"}},
                "orgs": [{"name": "Aitherium", "roleInOrg": "admin"}],
            },
        )
        res_write = verify_hf_token(
            secret_sentinel,
            expected_scopes=["write", "org:Aitherium"],
            secret_name="HF_TOKEN_WRITE",
            http_client=write_http,
        )
        assert res_write.status == "OK"
        assert "write" in res_write.scopes
        assert "Aitherium admin" in res_write.scopes
        assert secret_sentinel not in res_write.scopes

    def test_hf_revoked_401(self):
        sentinel = "fake-hf-revoked-sentinel"
        client = MagicMock()
        client.get.return_value = _mock_response(401, {"error": "Invalid username or password."})
        res = verify_hf_token(sentinel, secret_name="HF_OLD", http_client=client)
        assert res.status == "REVOKED"
        assert sentinel not in res.scopes

    def test_gh_token_ok_drift_and_revoked(self):
        sentinel = "fake-gh-sentinel-token"
        client = MagicMock()
        client.get.return_value = _mock_response(
            200,
            {"login": "wizzense"},
            headers={"X-OAuth-Scopes": "repo, read:org"},
        )
        res_ok = verify_gh_token(sentinel, expected_scopes=["repo"], secret_name="GITHUB_TOKEN", http_client=client)
        assert res_ok.status == "OK"
        assert "repo" in res_ok.scopes
        assert sentinel not in res_ok.scopes

        res_drift = verify_gh_token(
            sentinel, expected_scopes=["repo", "workflow"], secret_name="GITHUB_TOKEN", http_client=client,
        )
        assert res_drift.status == "SCOPE_DRIFT"
        assert "workflow" in res_drift.detail

        client.get.return_value = _mock_response(401, {"message": "Bad credentials"})
        res_rev = verify_gh_token(sentinel, secret_name="GITHUB_TOKEN", http_client=client)
        assert res_rev.status == "REVOKED"

    def test_aws_sts_ok_and_revoked(self):
        xml_ok = (
            "<GetCallerIdentityResponse xmlns='https://sts.amazonaws.com/doc/2011-06-15/'>"
            "<GetCallerIdentityResult>"
            "<Account>123456789012</Account>"
            "<Arn>arn:aws:iam::123456789012:user/ci</Arn>"
            "</GetCallerIdentityResult>"
            "</GetCallerIdentityResponse>"
        )
        client = MagicMock()
        client.post.return_value = _mock_response(200, text=xml_ok)
        res = verify_aws_credentials(
            "TEST_ACCESS_KEY_ID_001", "test-secret-access-key-001",
            secret_name="AWS_ACCESS_KEY_ID", http_client=client,
        )
        assert res.status == "OK"
        assert "123456789012" in res.scopes
        assert "test-secret-access-key-001" not in res.scopes

        xml_err = "<ErrorResponse><Error><Code>InvalidClientTokenId</Code></Error></ErrorResponse>"
        client.post.return_value = _mock_response(403, text=xml_err)
        res_rev = verify_aws_credentials(
            "TEST_ACCESS_KEY_ID_001", "badsecret", secret_name="AWS_ACCESS_KEY_ID", http_client=client,
        )
        assert res_rev.status == "REVOKED"
        assert "InvalidClientTokenId" in res_rev.scopes

    def test_cf_verify(self):
        client = MagicMock()
        client.get.return_value = _mock_response(
            200, {"success": True, "result": {"status": "active"}},
        )
        res = verify_cf_token("cf_secret_tok", secret_name="CLOUDFLARE_API_TOKEN", http_client=client)
        assert res.status == "OK"
        assert "cf_secret_tok" not in res.scopes


class TestAuditOrchestration:
    def test_audit_vault_table_never_leaks_values(self):
        secret_read = "fake-read-sentinel-do-not-leak"
        secret_write = "fake-write-sentinel-do-not-leak"

        vault_client = MagicMock()
        def _vault_get(path):
            if path == "/secrets":
                return _mock_response(200, [
                    {"name": "HF_TOKEN", "provider": "huggingface", "scopes": ["read"]},
                    {"name": "HF_TOKEN_WRITE", "provider": "huggingface", "scopes": ["write", "org:Aitherium"]},
                    {"name": "RANDOM_UNRELATED", "provider": "generic"},
                ])
            if path == "/secrets/HF_TOKEN":
                return _mock_response(200, {"name": "HF_TOKEN", "value": secret_read})
            if path == "/secrets/HF_TOKEN_WRITE":
                return _mock_response(200, {"name": "HF_TOKEN_WRITE", "value": secret_write})
            return _mock_response(404)
        vault_client.get.side_effect = _vault_get

        http_client = MagicMock()
        def _http_get(url, headers=None):
            auth = (headers or {}).get("Authorization", "")
            if secret_write in auth:
                return _mock_response(200, {
                    "name": "wizzense",
                    "auth": {"accessToken": {"role": "write"}},
                    "orgs": [{"name": "Aitherium", "roleInOrg": "admin"}],
                })
            return _mock_response(200, {
                "name": "wizzense",
                "auth": {"accessToken": {"role": "read"}},
                "orgs": [{"name": "Aitherium", "roleInOrg": "admin"}],
            })
        http_client.get.side_effect = _http_get

        results = audit_vault(provider="hf", vault_client=vault_client, http_client=http_client)
        assert len(results) == 2
        assert all(r.status == "OK" for r in results)

        table = format_audit_table(results)
        assert "HF_TOKEN" in table
        assert "HF_TOKEN_WRITE" in table
        assert "Aitherium admin" in table
        assert secret_read not in table
        assert secret_write not in table


@pytest.mark.skipif(not _HAS_SYNC_TARGETS, reason="adk.sync.targets is not shipped in standalone awdk")
class TestSyncTargets:
    def test_parse_multiple_config_shapes(self):
        doc = {
            "vault": {"mesh_url": "https://100.64.0.2:8111"},
            "github_actions": [
                {
                    "repo": "Aitherium/AitherOS",
                    "secrets": [
                        {
                            "vault_key": "HF_TOKEN_WRITE",
                            "secret_name": "HF_TOKEN",
                            "provider": "huggingface",
                            "required_scopes": ["write", "org:Aitherium"],
                        }
                    ],
                }
            ],
            "mesh_peers": [
                {"peer": "awnix0", "secrets": ["HF_TOKEN_WRITE"]},
            ],
        }
        url_hint, specs = parse_sync_config(doc)
        assert url_hint == "https://100.64.0.2:8111"
        assert len(specs) == 2
        assert specs[0].target_kind == "github_actions"
        assert specs[0].destination == "Aitherium/AitherOS"
        assert specs[0].target_name == "HF_TOKEN"
        assert specs[0].required_scopes == ["write", "org:Aitherium"]
        assert specs[1].target_kind == "local_keyring"
        assert specs[1].vault_key == "HF_TOKEN_WRITE"

    def test_sync_targets_dry_run_and_live_stdin(self, tmp_path: Path):
        cfg = tmp_path / "secrets-sync.yaml"
        cfg.write_text(
            "vault:\n"
            "  mesh_url: https://100.64.0.2:8111\n"
            "github_actions:\n"
            "  - repo: Aitherium/AitherOS\n"
            "    vault_key: HF_TOKEN_WRITE\n"
            "    secret_name: HF_TOKEN\n"
            "    provider: huggingface\n"
            "    required_scopes: [write, 'org:Aitherium']\n",
            encoding="utf-8",
        )
        sentinel = "fake-live-sync-sentinel-never-print"

        vault_client = MagicMock()
        vault_client.get.return_value = _mock_response(200, {"name": "HF_TOKEN_WRITE", "value": sentinel})

        http_client = MagicMock()
        http_client.get.return_value = _mock_response(200, {
            "name": "wizzense",
            "auth": {"accessToken": {"role": "write"}},
            "orgs": [{"name": "Aitherium", "roleInOrg": "admin"}],
        })

        # Dry-run: must NOT invoke subprocess.run
        with patch("adk.sync.targets.subprocess.run") as mock_run:
            outcomes = sync_targets(
                config_path=str(cfg), dry_run=True,
                vault_client=vault_client, http_client=http_client,
            )
            mock_run.assert_not_called()
        assert len(outcomes) == 1
        assert outcomes[0].status == "DRY_RUN_OK"
        report = format_sync_report(outcomes, dry_run=True)
        assert sentinel not in report

        # Live sync: passes value via stdin ONLY (never in argv)
        with patch("adk.sync.targets.subprocess.run") as mock_run:
            mock_run.return_value = subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")
            outcomes_live = sync_targets(
                config_path=str(cfg), dry_run=False,
                vault_client=vault_client, http_client=http_client,
            )
            mock_run.assert_called_once()
            argv = mock_run.call_args.args[0]
            assert argv == ["gh", "secret", "set", "HF_TOKEN", "--repo", "Aitherium/AitherOS"]
            assert sentinel not in " ".join(argv)
            assert mock_run.call_args.kwargs["input"] == sentinel
        assert outcomes_live[0].status == "SYNCED"

    def test_sync_targets_refuses_empty_or_scope_drift(self, tmp_path: Path):
        cfg = tmp_path / "secrets-sync.yaml"
        cfg.write_text(
            "github_actions:\n"
            "  - repo: Aitherium/AitherOS\n"
            "    vault_key: HF_TOKEN\n"
            "    secret_name: HF_TOKEN\n"
            "    provider: huggingface\n"
            "    required_scopes: [write]\n",
            encoding="utf-8",
        )
        # Empty value refused
        vault_empty = MagicMock()
        vault_empty.get.return_value = _mock_response(200, {"name": "HF_TOKEN", "value": "   "})
        with patch("adk.sync.targets.subprocess.run") as mock_run:
            out_empty = sync_targets(config_path=str(cfg), dry_run=False, vault_client=vault_empty)
            mock_run.assert_not_called()
        assert out_empty[0].status == "FAILED"

        # Scope drift (read token when write required) refused
        vault_read = MagicMock()
        vault_read.get.return_value = _mock_response(200, {"name": "HF_TOKEN", "value": "fake-readonly-tok"})
        http_read = MagicMock()
        http_read.get.return_value = _mock_response(200, {
            "name": "wizzense",
            "auth": {"accessToken": {"role": "read"}},
            "orgs": [{"name": "Aitherium", "roleInOrg": "admin"}],
        })
        with patch("adk.sync.targets.subprocess.run") as mock_run:
            out_drift = sync_targets(
                config_path=str(cfg), dry_run=False,
                vault_client=vault_read, http_client=http_read,
            )
            mock_run.assert_not_called()
        assert out_drift[0].status == "FAILED"
        assert out_drift[0].scope_status == "SCOPE_DRIFT"

    def test_aws_secret_access_key_pairs_with_access_key_id(self, tmp_path: Path):
        cfg = tmp_path / "secrets-sync.yaml"
        cfg.write_text(
            "version: 1\n"
            "vault:\n"
            "  mesh_url: https://100.64.0.2:8111\n"
            "mesh_peers:\n"
            "  awnix0:\n"
            "    tailnet_ip: 100.64.0.3\n"
            "secrets:\n"
            "  - vault_key: AWS_SECRET_ACCESS_KEY\n"
            "    provider: aws\n"
            "    github_actions:\n"
            "      - repo: Aitherium/AitherOS\n"
            "        secret_name: AWS_SECRET_ACCESS_KEY\n"
            "    mesh_peers:\n"
            "      - awnix0\n",
            encoding="utf-8",
        )
        vault_client = MagicMock()
        def _vget(path):
            if path == "/secrets/AWS_ACCESS_KEY_ID":
                return _mock_response(200, {"name": "AWS_ACCESS_KEY_ID", "value": "TEST_ACCESS_KEY_ID_001"})
            if path == "/secrets/AWS_SECRET_ACCESS_KEY":
                return _mock_response(200, {"name": "AWS_SECRET_ACCESS_KEY", "value": "test-secret-access-key-001"})
            return _mock_response(404)
        vault_client.get.side_effect = _vget

        xml_ok = (
            "<GetCallerIdentityResponse xmlns='https://sts.amazonaws.com/doc/2011-06-15/'>"
            "<GetCallerIdentityResult><Account>286801154241</Account>"
            "<Arn>arn:aws:iam::286801154241:user/aitheros-platform</Arn>"
            "</GetCallerIdentityResult></GetCallerIdentityResponse>"
        )
        http_client = MagicMock()
        http_client.post.return_value = _mock_response(200, text=xml_ok)

        outcomes = sync_targets(
            config_path=str(cfg), dry_run=True,
            vault_client=vault_client, http_client=http_client,
        )
        assert len(outcomes) == 2
        assert all(o.status == "DRY_RUN_OK" for o in outcomes)
        assert all("286801154241" in o.scopes for o in outcomes)

