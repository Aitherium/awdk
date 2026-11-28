"""Unit tests for ``adk stack up|sync|status`` (``adk.stack_setup``)."""

from __future__ import annotations

import io
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional

from adk import stack_setup as ss


def _cp(returncode: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


def _make_fake_repo(root: Path, *, with_midx: bool = True, esbuild_plat: str = "win32-x64") -> Path:
    """Create a realistic minimal AitherOS monorepo layout in a temp dir."""
    (root / "awdk" / "adk").mkdir(parents=True)
    (root / "awdk" / "adk" / "__init__.py").write_text("# awdk\n", encoding="utf-8")
    (root / "awnode" / "awnode").mkdir(parents=True)
    (root / "awnode" / "awnode" / "__init__.py").write_text("# awnode\n", encoding="utf-8")
    (root / "AitherOS" / "packages" / "awvoice" / "awvoice").mkdir(parents=True)
    (root / "AitherOS" / "packages" / "awvoice" / "awvoice" / "__init__.py").write_text(
        "# awvoice\n", encoding="utf-8"
    )

    # awsh CLI
    awsh_cli = root / ".PRODUCTS" / ".AITHERSHELL" / "cli"
    (awsh_cli / "src").mkdir(parents=True)
    (awsh_cli / "dist").mkdir(parents=True)
    (awsh_cli / "node_modules" / "native-sentinel").mkdir(parents=True)
    (awsh_cli / "node_modules" / "native-sentinel" / "bin.node").write_bytes(b"WIN_BINARY_REPO")
    (awsh_cli / "src" / "main.ts").write_text("export const v = 1;\n", encoding="utf-8")
    (awsh_cli / "dist" / "main.js").write_text("export const v = 1;\n", encoding="utf-8")
    (awsh_cli / "package.json").write_text(
        '{"name":"@aitherium/awsh","version":"2.0.0"}\n', encoding="utf-8"
    )
    (awsh_cli / "commands.json").write_text('{"commands":[]}\n', encoding="utf-8")

    # awconnect-next
    awc = root / "AitherOS" / "apps" / "awconnect-next"
    (awc / "src").mkdir(parents=True)
    (awc / "dist").mkdir(parents=True)
    (awc / "src" / "index.ts").write_text("export const ok = true;\n", encoding="utf-8")
    (awc / "dist" / "index.js").write_text("export const ok = true;\n", encoding="utf-8")
    if esbuild_plat:
        (awc / "node_modules" / "@esbuild" / esbuild_plat).mkdir(parents=True)

    # .claude/settings.json
    (root / ".claude").mkdir(parents=True)
    (root / ".claude" / "settings.json").write_text(
        json.dumps({"hooks": {"PreToolUse": []}}), encoding="utf-8"
    )

    # .git/objects/pack/multi-pack-index
    if with_midx:
        pack_dir = root / ".git" / "objects" / "pack"
        pack_dir.mkdir(parents=True)
        (pack_dir / "multi-pack-index").write_bytes(b"MIDX_PLACEHOLDER")
    else:
        (root / ".git").mkdir(parents=True)

    return root


def _make_global_awsh(global_root: Path) -> Path:
    g = global_root / "@aitherium" / "awsh"
    (g / "dist").mkdir(parents=True)
    (g / "node_modules" / "native-sentinel").mkdir(parents=True)
    (g / "node_modules" / "native-sentinel" / "bin.node").write_bytes(b"LINUX_NATIVE_BINARY")
    (g / "dist" / "main.js").write_text("export const v = 1;\n", encoding="utf-8")
    (g / "package.json").write_text(
        '{"name":"@aitherium/awsh","version":"2.0.0"}\n', encoding="utf-8"
    )
    (g / "commands.json").write_text('{"commands":[]}\n', encoding="utf-8")
    return g


def _install_valid_ag_plugin(home_dir: Path) -> Path:
    pdir = home_dir / ".gemini" / "config" / "plugins" / "aitheros"
    pdir.mkdir(parents=True)
    (pdir / "plugin.json").write_text('{"name":"aitheros"}', encoding="utf-8")
    (pdir / "mcp_config.json").write_text('{"mcpServers":{}}', encoding="utf-8")
    (pdir / "hooks.json").write_text(
        json.dumps(
            {
                "aitheros-bridge": {
                    "SessionStart": [
                        {
                            "type": "command",
                            "command": (
                                "python -S /repo/adk/harnesses/antigravity_hooks.py"
                                " SessionStart"
                            ),
                        }
                    ]
                }
            }
        ),
        encoding="utf-8",
    )
    return pdir


class TestRepoDiscovery(unittest.TestCase):
    def test_explicit_repo_wins_over_env_and_cwd(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo_a = _make_fake_repo(root / "repo_a")
            repo_b = _make_fake_repo(root / "repo_b")
            rt = ss.StackRuntime(
                cwd=lambda: repo_b / "awdk",
                env={"AITHEROS_REPO": str(repo_b)},
            )
            found = ss.discover_repo_root(str(repo_a), rt=rt)
            self.assertEqual(found, repo_a)

    def test_env_var_wins_over_cwd(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo_a = _make_fake_repo(root / "repo_a")
            repo_b = _make_fake_repo(root / "repo_b")
            rt = ss.StackRuntime(
                cwd=lambda: repo_b / "awdk",
                env={"AITHEROS_REPO": str(repo_a)},
            )
            found = ss.discover_repo_root(None, rt=rt)
            self.assertEqual(found, repo_a)

    def test_walks_upward_from_cwd(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _make_fake_repo(Path(td) / "workspace")
            nested = repo / "AitherOS" / "apps" / "awconnect-next" / "src"
            rt = ss.StackRuntime(cwd=lambda: nested, env={})
            found = ss.discover_repo_root(None, rt=rt)
            self.assertEqual(found, repo.resolve())


class TestStep1PythonEditable(unittest.TestCase):
    def test_idempotent_skips_pip_when_already_editable(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _make_fake_repo(Path(td) / "repo")
            pip_calls: list[list[str]] = []

            def fake_locate(mod: str) -> Optional[Path]:
                mapping = {
                    "adk": repo / "awdk" / "adk" / "__init__.py",
                    "awnode": repo / "awnode" / "awnode" / "__init__.py",
                    "awvoice": repo
                    / "AitherOS"
                    / "packages"
                    / "awvoice"
                    / "awvoice"
                    / "__init__.py",
                }
                return mapping.get(mod)

            def fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess:
                pip_calls.append(list(cmd))
                return _cp(0)

            rt = ss.StackRuntime(locate_module=fake_locate, run_cmd=fake_run)
            res = ss.step_python_editable(repo, mutate=True, rt=rt)
            self.assertEqual(res.status, ss.STATUS_OK)
            self.assertEqual(pip_calls, [])

    def test_repairs_stale_packages_and_skips_editable_ones(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _make_fake_repo(Path(td) / "repo")
            pip_calls: list[list[str]] = []

            def fake_locate(mod: str) -> Optional[Path]:
                if mod == "adk":
                    return repo / "awdk" / "adk" / "__init__.py"
                if mod == "awnode":
                    return Path("/usr/lib/python3.11/site-packages/awnode/__init__.py")
                return None  # awvoice missing

            def fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess:
                pip_calls.append(list(cmd))
                return _cp(0)

            rt = ss.StackRuntime(
                python_exe="/usr/bin/python3.11", locate_module=fake_locate, run_cmd=fake_run
            )
            res = ss.step_python_editable(repo, mutate=True, rt=rt)
            self.assertEqual(res.status, ss.STATUS_FIXED)
            self.assertEqual(len(pip_calls), 2)
            self.assertEqual(
                pip_calls[0],
                [
                    "/usr/bin/python3.11",
                    "-m",
                    "pip",
                    "install",
                    "--no-deps",
                    "-e",
                    str(repo / "awnode"),
                ],
            )
            self.assertEqual(
                pip_calls[1],
                [
                    "/usr/bin/python3.11",
                    "-m",
                    "pip",
                    "install",
                    "--no-deps",
                    "-e",
                    str(repo / "AitherOS" / "packages" / "awvoice"),
                ],
            )

    def test_dry_run_never_invokes_pip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _make_fake_repo(Path(td) / "repo")
            pip_calls: list[list[str]] = []
            rt = ss.StackRuntime(
                locate_module=lambda _m: None,
                run_cmd=lambda cmd, **_kw: pip_calls.append(list(cmd)) or _cp(0),
            )
            res = ss.step_python_editable(repo, mutate=False, rt=rt)
            self.assertEqual(res.status, ss.STATUS_WARN)
            self.assertEqual(pip_calls, [])
            self.assertIn("pip install --no-deps -e", res.action or "")


class TestStep2AwshSync(unittest.TestCase):
    def test_syncs_only_dist_and_metadata_preserving_global_node_modules(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = _make_fake_repo(root / "repo")
            global_root = root / "npm_global"
            global_awsh = _make_global_awsh(global_root)

            # Make repo src newer than dist AND update repo dist/package.json
            awsh_cli = repo / ".PRODUCTS" / ".AITHERSHELL" / "cli"
            src_file = awsh_cli / "src" / "main.ts"
            dist_file = awsh_cli / "dist" / "main.js"
            os.utime(dist_file, (1000, 1000))
            os.utime(src_file, (2000, 2000))
            (awsh_cli / "package.json").write_text(
                '{"name":"@aitherium/awsh","version":"2.0.1"}\n', encoding="utf-8"
            )

            cmds: list[list[str]] = []

            def fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess:
                cmds.append(list(cmd))
                if cmd[-2:] == ["root", "-g"]:
                    return _cp(0, stdout=str(global_root) + "\n")
                if cmd[-2:] == ["run", "build"]:
                    # Simulate tsc writing new dist/main.js
                    dist_file.write_text("export const v = 2;\n", encoding="utf-8")
                    os.utime(dist_file, (3000, 3000))
                    return _cp(0)
                return _cp(0)

            rt = ss.StackRuntime(
                which=lambda b: f"/usr/bin/{b}" if b in ("npm", "awsh") else None,
                run_cmd=fake_run,
            )
            res = ss.step_awsh_sync(repo, mutate=True, rt=rt)
            self.assertEqual(res.status, ss.STATUS_FIXED)
            self.assertTrue(any(c[-2:] == ["run", "build"] for c in cmds))
            # dist/ and package.json updated
            self.assertEqual(
                (global_awsh / "dist" / "main.js").read_text(encoding="utf-8"),
                "export const v = 2;\n",
            )
            self.assertIn("2.0.1", (global_awsh / "package.json").read_text(encoding="utf-8"))
            # Global native node_modules MUST NOT be clobbered by repo's Windows node_modules!
            self.assertEqual(
                (global_awsh / "node_modules" / "native-sentinel" / "bin.node").read_bytes(),
                b"LINUX_NATIVE_BINARY",
            )

    def test_in_sync_is_ok_and_dry_run_skips_writes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = _make_fake_repo(root / "repo")
            global_root = root / "npm_global"
            global_awsh = _make_global_awsh(global_root)
            awsh_cli = repo / ".PRODUCTS" / ".AITHERSHELL" / "cli"
            os.utime(awsh_cli / "src" / "main.ts", (1000, 1000))
            os.utime(awsh_cli / "dist" / "main.js", (2000, 2000))
            os.utime(global_awsh / "dist" / "main.js", (2000, 2000))

            rt = ss.StackRuntime(
                which=lambda b: f"/usr/bin/{b}" if b == "npm" else None,
                run_cmd=lambda cmd, **_kw: _cp(0, stdout=str(global_root) + "\n"),
            )
            res = ss.step_awsh_sync(repo, mutate=False, rt=rt)
            self.assertEqual(res.status, ss.STATUS_OK)


class TestStep3AwconnectBuild(unittest.TestCase):
    def test_cross_os_node_modules_skips_build_honestly(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _make_fake_repo(Path(td) / "repo", esbuild_plat="win32-x64")
            awc = repo / "AitherOS" / "apps" / "awconnect-next"
            os.utime(awc / "dist" / "index.js", (1000, 1000))
            os.utime(awc / "src" / "index.ts", (2000, 2000))

            npm_called: list[list[str]] = []
            rt = ss.StackRuntime(
                is_windows=False,
                sys_platform="linux",
                machine="x86_64",
                is_wsl=True,
                which=lambda b: "/usr/bin/npm" if b == "npm" else None,
                run_cmd=lambda cmd, **_kw: npm_called.append(list(cmd)) or _cp(0),
            )
            res = ss.step_awconnect_build(repo, mutate=True, rt=rt)
            self.assertEqual(res.status, ss.STATUS_WARN)
            self.assertIn("skipped (cross-OS node_modules", res.detail)
            self.assertEqual(npm_called, [])

    def test_native_esbuild_rebuilds_when_stale(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _make_fake_repo(Path(td) / "repo", esbuild_plat="linux-x64")
            awc = repo / "AitherOS" / "apps" / "awconnect-next"
            os.utime(awc / "dist" / "index.js", (1000, 1000))
            os.utime(awc / "src" / "index.ts", (2000, 2000))

            npm_called: list[list[str]] = []
            rt = ss.StackRuntime(
                is_windows=False,
                sys_platform="linux",
                machine="x86_64",
                is_wsl=False,
                which=lambda b: "/usr/bin/npm" if b == "npm" else None,
                run_cmd=lambda cmd, **_kw: npm_called.append(list(cmd)) or _cp(0),
            )
            res = ss.step_awconnect_build(repo, mutate=True, rt=rt)
            self.assertEqual(res.status, ss.STATUS_FIXED)
            self.assertEqual(npm_called, [["/usr/bin/npm", "run", "build"]])


class TestStep4HooksParity(unittest.TestCase):
    def test_ok_when_antigravity_and_claude_hooks_present(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = _make_fake_repo(root / "repo")
            home = root / "home"
            _install_valid_ag_plugin(home)
            called: list[tuple[Path, Path]] = []

            rt = ss.StackRuntime(
                home=lambda: home,
                env={},
                setup_antigravity_fn=lambda cfg, r: called.append((cfg, r)) or {"ok": True},
            )
            res = ss.step_hooks_parity(repo, mutate=True, rt=rt)
            self.assertEqual(res.status, ss.STATUS_OK)
            self.assertEqual(called, [])

    def test_invokes_antigravity_setup_when_missing_unless_dry_run(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = _make_fake_repo(root / "repo")
            home = root / "home"
            home.mkdir()
            called: list[tuple[Path, Path]] = []

            rt = ss.StackRuntime(
                home=lambda: home,
                env={},
                setup_antigravity_fn=lambda cfg, r: called.append((cfg, r)) or {"ok": True},
            )
            dry_res = ss.step_hooks_parity(repo, mutate=False, rt=rt)
            self.assertEqual(dry_res.status, ss.STATUS_WARN)
            self.assertEqual(called, [])

            fix_res = ss.step_hooks_parity(repo, mutate=True, rt=rt)
            self.assertEqual(fix_res.status, ss.STATUS_FIXED)
            self.assertEqual(len(called), 1)
            self.assertEqual(called[0][1], repo)


class TestStep5LocalServices(unittest.TestCase):
    def test_starts_awnode_and_reprobes_health_with_detached_log(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            (home / ".aither").mkdir(parents=True)
            spawned: list[tuple[list[str], Path]] = []
            awnode_probes = {"count": 0}
            https_contexts: list[Any] = []

            def fake_http(
                method: str,
                url: str,
                headers: Any = None,
                body: Any = None,
                timeout: float = 2.0,
                ssl_context: Any = None,
            ) -> tuple[int, str]:
                if url.startswith("https://"):
                    https_contexts.append(ssl_context)
                if ":8090/" in url:
                    awnode_probes["count"] += 1
                    if awnode_probes["count"] == 1:
                        raise ConnectionRefusedError("refused")
                    return 200, '{"status":"ok"}'
                return 200, '{"status":"ok"}'

            def fake_spawn(argv: list[str], log_path: Path) -> int:
                spawned.append((list(argv), log_path))
                return 4242

            rt = ss.StackRuntime(
                home=lambda: home,
                env={},
                python_exe="/usr/bin/python3.11",
                http_request=fake_http,
                spawn_detached=fake_spawn,
                sleep_fn=lambda _s: None,
                reprobe_attempts=3,
            )
            res, svc_map = ss.step_local_services(can_start=True, rt=rt)
            self.assertEqual(res.status, ss.STATUS_FIXED)
            self.assertTrue(svc_map["awnode"]["up"])
            self.assertEqual(len(spawned), 1)
            self.assertEqual(
                spawned[0][0],
                [
                    "/usr/bin/python3.11",
                    "-m",
                    "awnode",
                    "start",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    "8090",
                ],
            )
            self.assertEqual(spawned[0][1], home / ".aither" / "logs" / "awnode.log")
            # Both HTTPS services (8084, 8150) received an SSLContext
            self.assertEqual(len(https_contexts), 2)
            self.assertTrue(all(ctx is not None for ctx in https_contexts))

    def test_no_start_does_not_spawn_daemons(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            home.mkdir()
            spawned: list[Any] = []

            def fake_http(_m: str, url: str, **_kw: Any) -> tuple[int, str]:
                if ":8090/" in url or ":8362/" in url:
                    raise ConnectionRefusedError("down")
                return 200, "{}"

            rt = ss.StackRuntime(
                home=lambda: home,
                env={},
                http_request=fake_http,
                spawn_detached=lambda a, log: spawned.append((a, log)) or 1,
                sleep_fn=lambda _s: None,
            )
            res, _ = ss.step_local_services(can_start=False, rt=rt)
            self.assertEqual(res.status, ss.STATUS_WARN)
            self.assertEqual(spawned, [])


class TestStep6PersonaRebalance(unittest.TestCase):
    def test_up_triggers_post_auto_rebalance_with_bearer_token(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            (home / ".aither").mkdir(parents=True)
            (home / ".aither" / "harness_token").write_text("secret-tok-123\n", encoding="utf-8")
            calls: list[tuple[str, str, dict[str, str]]] = []

            def fake_http(
                method: str, url: str, headers: dict[str, str] = None, **_kw: Any
            ) -> tuple[int, str]:
                calls.append((method, url, dict(headers or {})))
                return 200, json.dumps(
                    {
                        "ok": True,
                        "plan": {"migrations": [{"persona": "lyra", "to": "desktop-1"}]},
                        "status": {
                            "assignments": {
                                "lyra": {"device_id": "desktop-1"},
                                "nyx": {"device_id": "dgx-spark"},
                            }
                        },
                    }
                )

            rt = ss.StackRuntime(home=lambda: home, env={}, http_request=fake_http)
            res = ss.step_persona_rebalance(daemon_up=True, trigger_rebalance=True, rt=rt)
            self.assertEqual(res.status, ss.STATUS_FIXED)
            self.assertIn("lyra->desktop-1", res.detail)
            self.assertIn("nyx->dgx-spark", res.detail)
            self.assertEqual(calls[0][0], "POST")
            self.assertEqual(calls[0][1], "http://127.0.0.1:8362/personas/auto-rebalance")
            self.assertEqual(calls[0][2]["Authorization"], "Bearer secret-tok-123")

    def test_dry_run_and_sync_use_readonly_get(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            (home / ".aither").mkdir(parents=True)
            (home / ".aither" / "harness_token").write_text("tok\n", encoding="utf-8")
            methods: list[str] = []

            def fake_http(method: str, _url: str, **_kw: Any) -> tuple[int, str]:
                methods.append(method)
                return 200, json.dumps({"summary": {"total_assigned": 2, "healthy_devices": 1}})

            rt = ss.StackRuntime(home=lambda: home, env={}, http_request=fake_http)
            res = ss.step_persona_rebalance(daemon_up=True, trigger_rebalance=False, rt=rt)
            self.assertEqual(res.status, ss.STATUS_OK)
            self.assertEqual(methods, ["GET"])


class TestStep7GitMidx(unittest.TestCase):
    def test_clean_verify_returns_ok(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _make_fake_repo(Path(td) / "repo", with_midx=True)
            rt = ss.StackRuntime(
                which=lambda b: "/usr/bin/git" if b == "git" else None,
                run_cmd=lambda _cmd, **_kw: _cp(0),
                is_cross_os_ntfs_fn=lambda _p: False,
            )
            res = ss.step_git_midx(repo, repair=False, mutate=True, rt=rt)
            self.assertEqual(res.status, ss.STATUS_OK)

    def test_corrupt_midx_warns_without_repair_flag(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _make_fake_repo(Path(td) / "repo", with_midx=True)
            git_cmds: list[list[str]] = []

            def fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess:
                git_cmds.append(list(cmd))
                return _cp(1, stderr="incorrect checksum\n")

            rt = ss.StackRuntime(
                which=lambda b: "/usr/bin/git" if b == "git" else None,
                run_cmd=fake_run,
                is_cross_os_ntfs_fn=lambda _p: True,
            )
            res = ss.step_git_midx(repo, repair=False, mutate=True, rt=rt)
            self.assertEqual(res.status, ss.STATUS_WARN)
            self.assertIn("incorrect checksum", res.detail)
            self.assertIn("multi-pack-index write", res.action or "")
            self.assertEqual(len(git_cmds), 1)  # verify only, never write!

    def test_refuses_cross_os_wsl_ntfs_repair_even_with_flag(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _make_fake_repo(Path(td) / "repo", with_midx=True)
            git_cmds: list[list[str]] = []

            def fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess:
                git_cmds.append(list(cmd))
                raise subprocess.TimeoutExpired(cmd=cmd, timeout=8, stderr=b"incorrect checksum\n")

            rt = ss.StackRuntime(
                which=lambda b: "/usr/bin/git" if b == "git" else None,
                run_cmd=fake_run,
                is_cross_os_ntfs_fn=lambda _p: True,
            )
            res = ss.step_git_midx(repo, repair=True, mutate=True, rt=rt)
            self.assertEqual(res.status, ss.STATUS_FAIL)
            self.assertIn("Refused cross-OS WSL->NTFS", res.detail)
            self.assertEqual(len(git_cmds), 1)  # NEVER ran `write`!

    def test_repairs_midx_on_native_os_when_explicitly_requested(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _make_fake_repo(Path(td) / "repo", with_midx=True)
            git_cmds: list[list[str]] = []

            def fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess:
                git_cmds.append(list(cmd))
                if "verify" in cmd:
                    return _cp(1, stderr="incorrect checksum\n")
                return _cp(0)

            rt = ss.StackRuntime(
                which=lambda b: "/usr/bin/git" if b == "git" else None,
                run_cmd=fake_run,
                is_cross_os_ntfs_fn=lambda _p: False,
            )
            res = ss.step_git_midx(repo, repair=True, mutate=True, rt=rt)
            self.assertEqual(res.status, ss.STATUS_FIXED)
            self.assertEqual(len(git_cmds), 2)
            self.assertIn("write", git_cmds[1])


class TestEndToEndAndCLI(unittest.TestCase):
    def test_run_stack_json_and_table_and_cli_cmd(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = _make_fake_repo(root / "repo", with_midx=True, esbuild_plat="win32-x64")
            global_root = root / "npm_global"
            _make_global_awsh(global_root)
            home = root / "home"
            (home / ".aither").mkdir(parents=True)
            (home / ".aither" / "harness_token").write_text("tok\n", encoding="utf-8")
            _install_valid_ag_plugin(home)

            awsh_cli = repo / ".PRODUCTS" / ".AITHERSHELL" / "cli"
            os.utime(awsh_cli / "src" / "main.ts", (1000, 1000))
            os.utime(awsh_cli / "dist" / "main.js", (2000, 2000))
            os.utime(global_root / "@aitherium" / "awsh" / "dist" / "main.js", (2000, 2000))

            awc = repo / "AitherOS" / "apps" / "awconnect-next"
            os.utime(awc / "src" / "index.ts", (1000, 1000))
            os.utime(awc / "dist" / "index.js", (2000, 2000))

            def fake_locate(mod: str) -> Optional[Path]:
                return {
                    "adk": repo / "awdk" / "adk" / "__init__.py",
                    "awnode": repo / "awnode" / "awnode" / "__init__.py",
                    "awvoice": repo
                    / "AitherOS"
                    / "packages"
                    / "awvoice"
                    / "awvoice"
                    / "__init__.py",
                }.get(mod)

            def fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess:
                if cmd[-2:] == ["root", "-g"]:
                    return _cp(0, stdout=str(global_root) + "\n")
                return _cp(0)

            rt = ss.StackRuntime(
                home=lambda: home,
                env={},
                is_windows=False,
                sys_platform="linux",
                machine="x86_64",
                is_wsl=True,
                locate_module=fake_locate,
                run_cmd=fake_run,
                http_request=lambda _m, _u, **_kw: (
                    200,
                    '{"ok":true,"summary":{"total_assigned":1,"healthy_devices":1}}',
                ),
                which=lambda b: f"/usr/bin/{b}" if b in ("npm", "git") else None,
                is_cross_os_ntfs_fn=lambda _p: True,
                sleep_fn=lambda _s: None,
            )

            # JSON output via CLI handler
            buf = io.StringIO()
            args = SimpleNamespace(
                stack_command="status",
                repo=str(repo),
                dry_run=False,
                json_output=True,
                no_start=False,
                repair_git_midx=False,
            )
            with redirect_stdout(buf):
                rc = ss.cmd_stack_setup(args, rt=rt)
            self.assertEqual(rc, 0)
            parsed = json.loads(buf.getvalue())
            self.assertTrue(parsed["ok"])
            self.assertEqual(parsed["repo"], str(repo))
            self.assertIn("platform", parsed)
            self.assertEqual(len(parsed["steps"]), 7)
            self.assertEqual(
                [s["name"] for s in parsed["steps"]],
                [
                    "python-editable",
                    "awsh-sync",
                    "awconnect-build",
                    "hooks-parity",
                    "local-services",
                    "persona-rebalance",
                    "git-midx",
                ],
            )
            self.assertTrue(all(s["status"] == "OK" for s in parsed["steps"]))

            # Traffic-light human table
            table = ss.format_report_table(parsed)
            self.assertIn("STATUS", table)
            self.assertIn("python-editable", table)
            self.assertIn("7 OK, 0 FIXED, 0 WARN, 0 FAIL", table)

    def test_cli_manifest_registers_stack_subcommands(self) -> None:
        from adk.cli import build_command_manifest

        manifest = build_command_manifest()
        stack_entry = next((c for c in manifest if c.get("name") == "stack"), None)
        self.assertIsNotNone(stack_entry)
        sub_names = {s["name"] for s in (stack_entry or {}).get("subcommands", [])}
        self.assertTrue({"up", "sync", "status", "qdrant"}.issubset(sub_names))


if __name__ == "__main__":
    unittest.main()
