"""Creator mode: an agent authors a tool pack, switches it on, and uses it in one session.

A pack has always been the unit of capability for an awdk agent, and
``adk pack new|validate|dev|build`` has long been the authoring path, but only
for a human at a terminal. Creator mode gives the same verbs to the agent:

    aw_pack_new(pack_id)                   scaffold a pack (or hand back an existing one)
    aw_pack_read(pack_id, path)            read one file of that pack
    aw_pack_write(pack_id, path, content)  replace one file of that pack
    aw_pack_validate(pack_id)              static checks; nothing is imported
    aw_pack_on(pack_id)                    validate, then load onto THIS agent (approval-gated)
    aw_pack_off(pack_id)                   reverse everything aw_pack_on did
    aw_pack_active()                       what is mounted now, and what each pack added

The ordinary file tools are jailed to the allowed roots and the creator dir is
deliberately not one of them; ``aw_pack_read``/``aw_pack_write`` reach nothing
outside the pack they name. ``on`` after an edit reloads the pack from source.
``aw_pack_on`` runs pack code in-process with the host user's permissions, so it
is a runtime approval gate (``adk.approval.set_runtime_gates``): the loop pauses
for an Allow/Deny on every call, keyed per call. A pack that fails validation never reaches import.

Turn it on with ``AITHER_CREATOR_MODE=1`` (read at agent construction) or
:func:`enable_creator`. Packs live in ``AITHER_CREATOR_PACKS_DIR``, default
``~/.aither/packs/creator``.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

GATED = ("aw_pack_on", "aw_pack_publish")

CREATOR_SHARE_RATE = 0.80


def creator_dir() -> Path:
    env = os.environ.get("AITHER_CREATOR_PACKS_DIR", "").strip()
    d = Path(env).expanduser() if env else Path.home() / ".aither" / "packs" / "creator"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _facet_roots() -> dict[str, Path]:
    """Local registration roots for non-toolpack creator facets.

    When ``AITHER_CREATOR_PACKS_DIR`` is explicitly overridden (e.g. in tests),
    keeps local facet state inside ``<creator_dir>/.active/`` unless an explicit
    ``AITHER_CREATOR_*_DIR`` override is provided, so tests never pollute ``~``.
    """
    custom_creator = bool(os.environ.get("AITHER_CREATOR_PACKS_DIR", "").strip())
    base_active = creator_dir() / ".active"

    def _pick(env_key: str, default_prod: Path, default_isolated: Path) -> Path:
        raw = os.environ.get(env_key, "").strip()
        if raw:
            return Path(raw).expanduser()
        return default_isolated if custom_creator else default_prod

    return {
        "skills": _pick(
            "AITHER_CREATOR_SKILLS_DIR",
            Path.home() / ".aither" / "skills",
            base_active / "skills",
        ),
        "agents": _pick(
            "AITHER_CREATOR_AGENTS_DIR",
            Path.home() / ".aither" / "agents",
            base_active / "agents",
        ),
        "extensions": _pick(
            "AITHER_CREATOR_EXTENSIONS_DIR",
            Path.home() / ".local" / "share" / "awnix" / "extensions",
            base_active / "extensions",
        ),
    }


def _purge_modules(pack_id: str) -> None:
    """Drop a file-loaded pack's modules so the next load reads the edited source."""
    from adk.tool_pack_loader import _module_name

    root = _module_name(pack_id)
    for key in [k for k in sys.modules if k == root or k.startswith(root + ".")]:
        sys.modules.pop(key, None)


def _report(rep: Any) -> dict:
    return {"ok": bool(rep.ok), "judged": bool(rep.judged),
            "findings": [str(f) for f in rep.findings]}


def _resolve_pytest_cmd() -> list[str] | None:
    """Choose a Python/pytest command that can import pytest cleanly."""
    import importlib.util
    import shutil

    if importlib.util.find_spec("pytest") is not None:
        return [sys.executable, "-m", "pytest"]
    py3 = shutil.which("python3")
    if py3:
        return [py3, "-m", "pytest"]
    pt = shutil.which("pytest")
    if pt:
        return [pt]
    return None


def _validate_extension_with_awnix_ext(ext_path: Path) -> dict[str, Any]:
    """Validate *ext_path* via ``awnix-ext`` / ``awnix_extensions`` when installed on PATH.

    Runs read-only in an isolated temp HOME subprocess so host Hyprland/extension
    state is never mutated.
    """
    import shutil
    import subprocess
    import tempfile

    awnix_ext = shutil.which("awnix-ext")
    if not awnix_ext:
        return {"present": False, "skipped": True, "ok": True}

    ext_bin = Path(awnix_ext).resolve()
    ext_mod = ext_bin.parent / "awnix_extensions.py"
    if not ext_mod.is_file():
        return {"present": True, "binary": str(ext_bin), "checked": False, "ok": True,
                "note": "awnix_extensions helper not beside awnix-ext; relied on static validation"}

    script = (
        "import json, sys\n"
        "from pathlib import Path\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "import awnix_extensions as ax\n"
        "data = json.loads(Path(sys.argv[2]).read_text(encoding='utf-8'))\n"
        "check_data = dict(data)\n"
        "runtimes = getattr(ax, 'VALID_RUNTIMES', ())\n"
        "if check_data.get('runtime') == 'web' and 'web' not in runtimes:\n"
        "    check_data['runtime'] = 'web-host'\n"
        "ok, errs, norm = ax.validate_manifest(check_data)\n"
        "eid = (norm or {}).get('id', data.get('id', ''))\n"
        "print(json.dumps({'ok': bool(ok), 'errors': list(errs), 'id': eid}))\n"
    )
    with tempfile.TemporaryDirectory(prefix="awdk-ext-check-") as td:
        env = dict(os.environ)
        env["HOME"] = td
        try:
            proc = subprocess.run(
                [sys.executable, "-c", script, str(ext_bin.parent), str(ext_path)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
                env=env,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return {
                "present": True,
                "binary": str(ext_bin),
                "checked": False,
                "ok": False,
                "error": str(exc),
            }
    if proc.returncode != 0:
        return {
            "present": True,
            "binary": str(ext_bin),
            "checked": True,
            "ok": False,
            "error": (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()[:500],
        }
    try:
        parsed = json.loads((proc.stdout or "").strip())
    except ValueError:
        return {"present": True, "binary": str(ext_bin), "checked": True, "ok": False,
                "error": f"non-JSON validator output: {(proc.stdout or '')[:200]}"}
    return {
        "present": True,
        "binary": str(ext_bin),
        "checked": True,
        "ok": bool(parsed.get("ok")),
        "errors": list(parsed.get("errors") or []),
        "id": parsed.get("id", ""),
    }


def _genesis_url_and_headers() -> tuple[str, dict[str, str]]:
    """Resolve Genesis URL and bearer headers without logging secrets."""
    from adk.config import load_saved_config

    genesis_url = os.environ.get("AITHER_GENESIS_URL", "").strip().rstrip("/")
    if not genesis_url:
        try:
            from adk.cli import _get_genesis_url

            genesis_url = _get_genesis_url().rstrip("/")
        except Exception:  # noqa: BLE001
            genesis_url = "https://api.aitherium.com"

    cfg = load_saved_config()
    token = (
        os.environ.get("AITHER_API_KEY", "").strip()
        or str(cfg.get("api_key") or "").strip()
        or str(cfg.get("access_token") or "").strip()
    )
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return genesis_url, headers


def _check_stripe_connect_status(
    client: Any,
    genesis_url: str,
    headers: dict[str, str],
) -> tuple[dict[str, Any], str]:
    """Query Genesis ``/v1/marketplace/community/payout/connect/status`` and onboarding URL."""
    genesis_url = genesis_url.rstrip("/")
    status_resp = client.get(
        f"{genesis_url}/v1/marketplace/community/payout/connect/status",
        headers=dict(headers),
    )
    try:
        status_body = status_resp.json()
    except Exception:  # noqa: BLE001
        status_body = {"connected": False, "detail": (status_resp.text or "")[:300]}
    if not isinstance(status_body, dict):
        status_body = {"connected": False}
    status_body.setdefault("http_status", status_resp.status_code)

    connected = bool(status_body.get("connected"))
    payouts_enabled = bool(status_body.get("payouts_enabled"))
    onboarding_url = ""
    if not (connected and payouts_enabled):
        try:
            onb_resp = client.post(
                f"{genesis_url}/v1/marketplace/community/payout/connect",
                json={},
                headers={**dict(headers), "Content-Type": "application/json"},
            )
            if 200 <= onb_resp.status_code < 300:
                onb_body = onb_resp.json()
                if isinstance(onb_body, dict):
                    onboarding_url = str(
                        onb_body.get("url") or onb_body.get("onboarding_url") or ""
                    )
        except Exception:  # noqa: BLE001
            onboarding_url = ""
    return status_body, onboarding_url


def _safe_child_dir(parent: Path, child_name: str, *, regex: Any = None) -> Path | None:
    """Resolve a direct child directory strictly inside *parent*, or None on unsafe name/escape."""
    name = str(child_name or "").strip()
    if (
        not name
        or name in (".", "..")
        or name.startswith(".")
        or any(ch in name for ch in ("/", "\\", "\x00"))
    ):
        return None
    if regex is not None and not regex.match(name):
        return None
    parent_r = parent.resolve()
    dest = (parent_r / name).resolve()
    if dest.parent != parent_r or dest == parent_r:
        return None
    return dest


def _pack_root(pack_id: str) -> tuple[Path | None, str]:
    """Resolve *pack_id* strictly as a direct child of :func:`creator_dir`."""
    from adk import pack_author

    base = creator_dir().resolve()
    root = _safe_child_dir(base, pack_id, regex=pack_author.ID_RE)
    if root is None:
        return None, f"invalid pack_id {pack_id!r}; must match {pack_author.ID_RE.pattern}"
    return root, ""


def _creator_facets_map(agent: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(getattr(agent, "_creator_facet_activations", None), dict):
        agent._creator_facet_activations = {}
    return agent._creator_facet_activations


def _deactivate_creator_facets(agent: Any, pack_id: str) -> dict[str, Any] | None:
    """Undo any local skill/agent/extension registrations performed by ``aw_pack_on``."""
    import logging
    import shutil

    from adk.pack_activation import LOAD_SKILL_TOOL, _registry, _skills

    rec = _creator_facets_map(agent).pop(pack_id, None)
    if rec is None:
        return None
    skills = _skills(agent)
    for sk_name in reversed(rec.get("skills_in_agent") or []):
        if sk_name in skills and skills[sk_name].pack_id == pack_id:
            del skills[sk_name]
    reg = _registry(agent)
    if reg is not None and not skills and reg.get(LOAD_SKILL_TOOL) is not None:
        reg.unregister(LOAD_SKILL_TOOL)
    for p_str in rec.get("installed_paths") or []:
        p = Path(p_str)
        try:
            if p.is_dir():
                shutil.rmtree(p)
            elif p.is_file():
                p.unlink()
        except OSError as exc:
            logging.getLogger(__name__).debug("failed to remove creator facet %s: %s", p, exc)
    return rec


def enable_creator(agent: Any) -> list[str]:
    """Register the aw_pack_* tools on *agent* and gate code-execution & publishing."""
    import shutil
    import subprocess
    import time

    from adk import pack_author
    from adk.approval import runtime_gates, set_runtime_gates
    from adk.pack_activation import (
        LOAD_SKILL_TOOL,
        PackActivation,
        PackSkill,
        _activations,
        _describe,
        _make_load_tool,
        _skills,
        activate,
        deactivate,
    )
    from adk.tool_pack_loader import ToolPackLoader

    reg = agent._tools

    def aw_pack_new(pack_id: str, kind: str = "toolpack") -> str:
        """Scaffold a new pack (toolpack | skillpack | agent | app | bundle)."""
        exists = False
        try:
            path = pack_author.scaffold(pack_id, creator_dir(), kind=kind)
        except FileExistsError:
            # A turn resumed after an approval replays from the start; the second
            # new must hand back the pack, not an error that derails the replay.
            path, err = _pack_root(pack_id)
            if err or path is None:
                return json.dumps({"error": err or f"invalid pack_id {pack_id!r}"})
            exists = True
        except ValueError as exc:
            return json.dumps({"error": str(exc)})
        files = sorted(p.relative_to(path).as_posix() for p in path.rglob("*") if p.is_file())
        detected = pack_author.detect_pack_kind(path)
        tools_src = path / "tools.py"
        return json.dumps({
            "pack_id": pack_id,
            "kind": detected,
            "exists": exists,
            "files": files,
            "tools.py": (tools_src.read_text(encoding="utf-8") if tools_src.is_file() else ""),
            "next": (
                "aw_pack_write(pack_id, ...), aw_pack_test(pack_id), "
                "then aw_pack_on or aw_pack_publish"
            ),
        })

    def _in_pack(pack_id: str, path: str) -> tuple[Path | None, Path | None, str]:
        root, perr = _pack_root(pack_id)
        if perr or root is None:
            return None, None, perr
        if not root.is_dir():
            return None, None, f"no creator pack {pack_id!r}; aw_pack_new first"
        if not isinstance(path, str) or not path or "\x00" in path:
            return None, None, f"invalid path {path!r}"
        target = (root / path).resolve()
        if target == root or not target.is_relative_to(root):
            return None, None, f"{path!r} is outside pack {pack_id!r}"
        return root, target, ""

    def aw_pack_read(pack_id: str, path: str) -> str:
        """Read one file (e.g. tools.py, SKILL.md, agent.yaml, extension.json) of a creator pack."""
        root, target, err = _in_pack(pack_id, path)
        if err:
            return json.dumps({"error": err})
        if not target.is_file():
            return json.dumps({"error": f"{path!r} does not exist in {pack_id!r}"})
        return target.read_text(encoding="utf-8", errors="replace")

    def aw_pack_write(pack_id: str, path: str, content: str) -> str:
        """Write one file of a creator pack. Use this, not file_write."""
        root, target, err = _in_pack(pack_id, path)
        if err:
            return json.dumps({"error": err})
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return json.dumps({"written": target.relative_to(root).as_posix(),
                           "bytes": len(content.encode("utf-8"))})

    def aw_pack_validate(pack_id: str) -> str:
        """Statically validate a creator pack (any kind). Nothing is imported or executed."""
        d, err = _pack_root(pack_id)
        if err or d is None:
            return json.dumps({"ok": False, "error": err})
        if not d.is_dir():
            return json.dumps({"error": f"no creator pack {pack_id!r}"})
        rep = pack_author.validate(d)
        return json.dumps({**_report(rep), "kind": pack_author.detect_pack_kind(d)})

    def aw_pack_test(pack_id: str) -> str:
        """Validate a creator pack statically, check extension.json, and run isolated pytest."""
        d, err = _pack_root(pack_id)
        if err or d is None:
            return json.dumps({"ok": False, "error": err})
        if not d.is_dir():
            return json.dumps({"ok": False, "error": f"no creator pack {pack_id!r}"})
        rep = pack_author.validate(d)
        kind = pack_author.detect_pack_kind(d)
        val_info = _report(rep)

        ext_info: dict[str, Any] = {"present": False, "ok": True}
        ext_path = d / "extension.json"
        if kind in ("ui", "app", "bundle") and ext_path.is_file():
            ext_info = _validate_extension_with_awnix_ext(ext_path)

        pytest_info: dict[str, Any] = {
            "ran": False,
            "ok": True,
            "returncode": 0,
            "stdout": "",
            "stderr": "",
        }
        test_files = sorted(d.glob("tests/test_*.py")) + sorted(d.glob("test_*.py"))
        if rep.ok and test_files:
            cmd = _resolve_pytest_cmd()
            if cmd is None:
                pytest_info = {"ran": False, "ok": False, "returncode": 127,
                               "stdout": "", "stderr": "pytest executable not found"}
            else:
                timeout_s = max(5, int(os.environ.get("AITHER_PACK_TEST_TIMEOUT", "60")))
                adk_root = str(Path(pack_author.__file__).resolve().parent.parent)
                env = dict(os.environ)
                existing_pp = env.get("PYTHONPATH", "")
                env["PYTHONPATH"] = (
                    f"{adk_root}{os.pathsep}{existing_pp}" if existing_pp else adk_root
                )
                t0 = time.monotonic()
                try:
                    proc = subprocess.run(
                        [*cmd, "-q", *[str(p.relative_to(d)) for p in test_files]],
                        cwd=str(d),
                        env=env,
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=timeout_s,
                        check=False,
                    )
                    pytest_info = {
                        "ran": True,
                        "ok": proc.returncode == 0,
                        "returncode": proc.returncode,
                        "stdout": (proc.stdout or "")[-4000:],
                        "stderr": (proc.stderr or "")[-4000:],
                        "duration_s": round(time.monotonic() - t0, 3),
                    }
                except subprocess.TimeoutExpired as exc:
                    pytest_info = {
                        "ran": True,
                        "ok": False,
                        "timed_out": True,
                        "returncode": -1,
                        "stdout": (exc.stdout or "")[-2000:] if isinstance(exc.stdout, str) else "",
                        "stderr": f"pytest timed out after {timeout_s}s",
                        "duration_s": round(time.monotonic() - t0, 3),
                    }

        overall_ok = bool(rep.ok and ext_info.get("ok", True) and pytest_info.get("ok", True))
        return json.dumps({
            "ok": overall_ok,
            "pack_id": pack_id,
            "kind": kind,
            "validation": val_info,
            "pytest": pytest_info,
            "extension_check": ext_info,
        })

    def aw_pack_build(pack_id: str) -> str:
        """Validate and build a reproducible .tar.gz + .sha256 bundle in <pack>/dist/."""
        d, err = _pack_root(pack_id)
        if err or d is None:
            return json.dumps({"ok": False, "error": err})
        if not d.is_dir():
            return json.dumps({"ok": False, "error": f"no creator pack {pack_id!r}"})
        rep = pack_author.validate(d)
        if not rep.ok:
            return json.dumps({"ok": False, "error": "validation failed", **_report(rep)})
        try:
            built = pack_author.build(d)
        except ValueError as exc:
            return json.dumps({"ok": False, "error": str(exc)})
        sha_path = built.tarball.with_name(built.tarball.name + ".sha256")
        return json.dumps({
            "ok": True,
            "pack_id": pack_id,
            "kind": pack_author.detect_pack_kind(d),
            "version": str(rep.manifest.get("version") or "0.1.0"),
            "tarball": str(built.tarball),
            "sha256_path": str(sha_path),
            "sha256": built.sha256,
            "files": built.files,
            "size": built.size,
        })

    def aw_pack_publish(
        pack_id: str,
        summary: str = "",
        kind: str = "",
        one_time_cents: int = 0,
        subscription_cents: int = 0,
        tags: list[str] | None = None,
        dry_run: bool = False,
    ) -> str:
        """Validate, build, check Stripe Connect payouts if priced, and publish."""
        from adk.community_publish import CommunityError, publish_bundle

        d, err = _pack_root(pack_id)
        if err or d is None:
            return json.dumps({"ok": False, "error": err})
        if not d.is_dir():
            return json.dumps({"ok": False, "error": f"no creator pack {pack_id!r}"})
        rep = pack_author.validate(d)
        if not rep.ok:
            return json.dumps({"ok": False, "error": "validation failed", **_report(rep)})
        try:
            built = pack_author.build(d)
        except ValueError as exc:
            return json.dumps({"ok": False, "error": str(exc)})

        manifest = rep.manifest or {}
        pack_kind = pack_author.detect_pack_kind(d)
        listing_kind = (kind or "").strip() or pack_author.marketplace_kind_for(pack_kind)
        name = str(manifest.get("name") or pack_id)
        desc = str(manifest.get("description") or "")
        version = str(manifest.get("version") or "0.1.0")
        eff_summary = (summary or desc or f"{listing_kind} pack {pack_id}").strip()[:300]
        eff_tags = list(tags) if tags is not None else list(manifest.get("tags") or [])
        one_time = int(one_time_cents or 0)
        sub_cents = int(subscription_cents or 0)
        is_priced = one_time > 0 or sub_cents > 0

        if dry_run:
            return json.dumps({
                "ok": True,
                "dry_run": True,
                "pack_id": pack_id,
                "kind": listing_kind,
                "pack_kind": pack_kind,
                "name": name,
                "version": version,
                "summary": eff_summary,
                "tags": eff_tags,
                "manifest": manifest,
                "tarball": str(built.tarball),
                "sha256": built.sha256,
                "one_time_cents": one_time,
                "subscription_cents": sub_cents,
                "creator_revenue_share": CREATOR_SHARE_RATE,
                "creator_share_pct": int(round(CREATOR_SHARE_RATE * 100)),
                "creator_one_time_cents": int(round(one_time * CREATOR_SHARE_RATE)),
                "creator_subscription_cents": int(round(sub_cents * CREATOR_SHARE_RATE)),
            })

        genesis_url, headers = _genesis_url_and_headers()
        if not headers:
            return json.dumps({
                "ok": False,
                "error": "not_authenticated",
                "message": (
                    "Sign in first (`adk register` or set AITHER_API_KEY) before publishing."
                ),
                "tarball": str(built.tarball),
                "sha256": built.sha256,
            })

        try:
            import httpx

            with httpx.Client(timeout=120.0) as client:
                payout_status: dict[str, Any] | None = None
                if is_priced:
                    payout_status, onboarding_url = _check_stripe_connect_status(
                        client, genesis_url, headers,
                    )
                    payout_ready = bool(
                        payout_status.get("connected") and payout_status.get("payouts_enabled")
                    )
                    if not payout_ready:
                        return json.dumps({
                            "ok": False,
                            "error": "payout_not_connected",
                            "warning": (
                                "Stripe Connect payouts are not enabled for your creator account. "
                                "Complete onboarding before publishing a priced pack "
                                "(you earn 80% of every sale)."
                            ),
                            "payout_status": payout_status,
                            "onboarding_url": onboarding_url,
                            "next": "adk creator onboard",
                            "pack_id": pack_id,
                            "kind": listing_kind,
                            "sha256": built.sha256,
                            "tarball": str(built.tarball),
                            "one_time_cents": one_time,
                            "subscription_cents": sub_cents,
                            "creator_share_pct": int(round(CREATOR_SHARE_RATE * 100)),
                        })

                res = publish_bundle(
                    client,
                    genesis_url,
                    headers,
                    bundle=built.tarball,
                    kind=listing_kind,
                    name=name,
                    summary=eff_summary,
                    description=desc,
                    version=version,
                    one_time_cents=one_time,
                    subscription_cents=sub_cents,
                    tags=eff_tags,
                )
        except CommunityError as exc:
            return json.dumps({
                "ok": False,
                "error": exc.message,
                "status_code": exc.status,
                "sha256": built.sha256,
            })
        except Exception as exc:  # noqa: BLE001
            return json.dumps({"ok": False, "error": str(exc), "sha256": built.sha256})

        return json.dumps({
            "ok": True,
            "dry_run": False,
            "pack_id": pack_id,
            "kind": listing_kind,
            "listing_id": res.listing_id,
            "sha256": res.sha256,
            "signed": res.signed,
            "scan_decision": res.scan_decision,
            "status": res.status,
            "one_time_cents": one_time,
            "subscription_cents": sub_cents,
            "creator_share_pct": int(round(CREATOR_SHARE_RATE * 100)),
            "payout_status": payout_status,
            "install_command": f"adk pack install community:{res.listing_id}",
        })

    def aw_pack_on(pack_id: str) -> str:
        """Validate a creator pack, then activate it locally on this agent (approval-gated)."""
        d, err = _pack_root(pack_id)
        if err or d is None:
            return json.dumps({"error": err})
        if not d.is_dir():
            return json.dumps({"error": f"no creator pack {pack_id!r}"})
        rep = pack_author.validate(d)
        if not rep.ok:
            return json.dumps({"error": "validation failed", **_report(rep)})

        kind = pack_author.detect_pack_kind(d)
        deactivate(agent, pack_id)
        _deactivate_creator_facets(agent, pack_id)

        if kind == "toolpack":
            _purge_modules(pack_id)
            loader = ToolPackLoader(extra_dirs=[creator_dir()], enforce_entitlements=False)
            loader.discover()
            found = [m for m in loader.load_packs([pack_id]) if Path(m.path).resolve() == d]
            if not found:
                return json.dumps({"error": f"{pack_id!r} not discoverable (id shadowed?)"})
            return json.dumps(activate(agent, found[0], loader).summary())

        # Multi-facet activation for skillpack, agent, ui/app, and bundle
        summary: dict[str, Any] = {
            "pack": pack_id,
            "kind": kind,
            "tools": [],
            "persona_fragments": 0,
            "skills": [],
            "skills_missing": [],
            "agent_dir": None,
            "extension_dir": None,
        }
        installed_paths: list[str] = []
        skills_in_agent: list[str] = []
        roots = _facet_roots()

        # 1. Toolpack facet (only for bundles declaring/carrying .toolpack.yaml)
        if kind == "bundle" and (d / pack_author.MANIFEST).is_file():
            _purge_modules(pack_id)
            loader = ToolPackLoader(extra_dirs=[creator_dir()], enforce_entitlements=False)
            loader.discover()
            found = [m for m in loader.load_packs([pack_id]) if Path(m.path).resolve() == d]
            if found:
                tp_summary = activate(agent, found[0], loader).summary()
                summary["tools"] = tp_summary.get("tools", [])
                summary["persona_fragments"] = tp_summary.get("persona_fragments", 0)
                summary["skills"] = list(tp_summary.get("skills", []))
                summary["skills_missing"] = list(tp_summary.get("skills_missing", []))

        # 2. Skill facet (only for skillpack, agent, bundle)
        skill_candidates: list[Path] = []
        if kind in ("skillpack", "agent", "bundle"):
            if (d / "SKILL.md").is_file():
                skill_candidates.append(d / "SKILL.md")
            if (d / "skills").is_dir():
                skill_candidates.extend(sorted((d / "skills").rglob("SKILL.md")))
        if skill_candidates:
            agent_skills = _skills(agent)
            skills_root = roots["skills"]
            skills_root.mkdir(parents=True, exist_ok=True)
            dest_dir = _safe_child_dir(skills_root, pack_id, regex=pack_author.ID_RE)
            if dest_dir is None:
                return json.dumps({"error": f"unsafe skill destination for {pack_id!r}"})
            for sk_path in skill_candidates:
                sk_name, sk_desc = _describe(sk_path, pack_id)
                if sk_name not in agent_skills:
                    agent_skills[sk_name] = PackSkill(
                        name=sk_name, description=sk_desc, path=sk_path, pack_id=pack_id,
                    )
                    skills_in_agent.append(sk_name)
                if sk_name not in summary["skills"]:
                    summary["skills"].append(sk_name)
                dest_dir.mkdir(parents=True, exist_ok=True)
                shutil.copy2(sk_path, dest_dir / "SKILL.md")
                if str(dest_dir) not in installed_paths:
                    installed_paths.append(str(dest_dir))
            if skills_in_agent and reg.get(LOAD_SKILL_TOOL) is None:
                reg.register(_make_load_tool(agent), name=LOAD_SKILL_TOOL)

        # 3. Agent facet (only for agent and bundle)
        if kind in ("agent", "bundle") and (d / "agent.yaml").is_file():
            agents_root = roots["agents"]
            agents_root.mkdir(parents=True, exist_ok=True)
            dest_agent = _safe_child_dir(agents_root, pack_id, regex=pack_author.ID_RE)
            if dest_agent is None:
                return json.dumps({"error": f"unsafe agent destination for {pack_id!r}"})
            if dest_agent.exists():
                shutil.rmtree(dest_agent)
            dest_agent.mkdir(parents=True, exist_ok=True)
            for fname in ("agent.yaml", "SOUL.md", "brain_pack.yaml", "pack.yaml"):
                src = d / fname
                if src.is_file():
                    shutil.copy2(src, dest_agent / fname)
            if (d / "skills").is_dir():
                shutil.copytree(d / "skills", dest_agent / "skills", dirs_exist_ok=True)
            summary["agent_dir"] = str(dest_agent)
            installed_paths.append(str(dest_agent))

        # 4. UI extension facet (only for ui/app and bundle, strictly validated & contained)
        ext_src = d / "extension.json"
        if kind in ("ui", "app", "bundle") and ext_src.is_file():
            ext_rep = pack_author.Report(pack_dir=d)
            ext_data = pack_author.validate_extension_json(ext_src, ext_rep, pack_dir=d)
            if not ext_rep.ok:
                return json.dumps({"error": "invalid extension.json", **_report(ext_rep)})
            ext_id = str(ext_data.get("id") or "")
            exts_root = roots["extensions"]
            exts_root.mkdir(parents=True, exist_ok=True)
            dest_ext = _safe_child_dir(exts_root, ext_id, regex=pack_author.EXT_ID_RE)
            if dest_ext is None:
                return json.dumps({"error": f"unsafe extension id {ext_id!r}"})
            if dest_ext.exists():
                shutil.rmtree(dest_ext)
            dest_ext.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ext_src, dest_ext / "extension.json")
            if (d / "ui").is_dir():
                shutil.copytree(d / "ui", dest_ext / "ui", dirs_exist_ok=True)
            summary["extension_dir"] = str(dest_ext)
            installed_paths.append(str(dest_ext))

        # Ensure pack appears in _pack_activations even without .toolpack.yaml
        acts = _activations(agent)
        if pack_id not in acts:
            acts[pack_id] = PackActivation(pack_id=pack_id, skills_added=list(skills_in_agent))
        _creator_facets_map(agent)[pack_id] = {
            "kind": kind,
            "summary": summary,
            "skills_in_agent": skills_in_agent,
            "installed_paths": installed_paths,
        }
        return json.dumps(summary)

    def aw_pack_off(pack_id: str) -> str:
        """Unload a pack: every tool, directive, skill, agent, and extension it added is removed."""
        facet_rec = _deactivate_creator_facets(agent, pack_id)
        act = deactivate(agent, pack_id)
        if act is None and facet_rec is None:
            return json.dumps({"error": f"{pack_id!r} is not active"})
        if facet_rec is not None:
            return json.dumps(facet_rec["summary"])
        return json.dumps(act.summary())

    def aw_pack_active() -> str:
        """List the packs active on this agent and what each one added."""
        acts = getattr(agent, "_pack_activations", {}) or {}
        facets = _creator_facets_map(agent)
        out = []
        for pid, a in acts.items():
            if pid in facets:
                out.append(facets[pid]["summary"])
            else:
                out.append(a.summary())
        return json.dumps(out)

    fns = [
        aw_pack_new,
        aw_pack_read,
        aw_pack_write,
        aw_pack_validate,
        aw_pack_test,
        aw_pack_build,
        aw_pack_publish,
        aw_pack_on,
        aw_pack_off,
        aw_pack_active,
    ]
    for fn in fns:
        reg.register(fn)
    set_runtime_gates(agent.name, runtime_gates(agent.name) | set(GATED))
    return [fn.__name__ for fn in fns]
