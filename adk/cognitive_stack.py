"""Canonical AitherOS cognitive stack registry for awdk.

Unifies the 7 core cognitive bricks (``awpredict``, ``awm``, ``awgraph``,
``awrepl``, ``awrecurse``, ``awgit``, ``awrise`` / ``awroutine``), zero-libc
``microsec`` (``awpatch`` / ``awzeal-microsec``), ``awneuron`` parallel swarms,
and the three sibling umbrellas (``awmodel``, ``awharness``, ``awengine``).

All imports stay strictly lazy so ``adk`` startup never pays for optional heavy
runtime dependencies (``torch``, ``numpy``).
"""

from __future__ import annotations

import importlib.metadata
import importlib.util
import json
import logging
import os
import shutil
import subprocess
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Sequence

logger = logging.getLogger("adk.cognitive_stack")

#: Canonical alias map so both ``awroutine`` and ``awrise`` resolve identically.
BRICK_ALIASES: dict[str, str] = {
    "awroutine": "awrise",
    "routine": "awrise",
    "routines": "awrise",
    "aitherneuron": "awneuron",
    "neurons": "awneuron",
    "aithermicrosec": "microsec",
    "awzeal-microsec": "microsec",
    "awpatch": "microsec",
    "aither-router": "awrouter",
    "router": "awrouter",
    "settings": "awsettings",
    "seal": "awseal",
    "opencopilot": "openaw-copilot",
}

UNPUBLISHED_COGNITIVE_BRICKS: frozenset[str] = frozenset(
    {"microsec", "awpatch", "awneuron", "awmodel", "awharness", "awengine"}
)

#: (id, python_module, cli_candidates, role)
COGNITIVE_BRICK_SPECS: tuple[tuple[str, str, tuple[str, ...], str], ...] = (
    ("awpredict", "awpredict", ("awpredict",), "World Models v2 (H/LV/Slot-JEPA & Causal VoI)"),
    ("awm", "awm", ("awm",), "Scoped agent memory and tabular world dynamics"),
    ("awgraph", "awgraph", ("awgraph",), "Call-graph code index and blast-radius analysis"),
    ("awrepl", "awrepl", ("awrepl",), "Persistent stateful Python REPL across tool turns"),
    ("awrecurse", "awrecurse", ("awrecurse",), "Recursive chunked querying for oversized files"),
    ("awgit", "awgit", ("awgit",), "Concurrent-safe semantic VCS, leases, and worktrees"),
    ("awrise", "awrise", ("awrise",), "Scheduled wakes & autonomous routines (awroutine)"),
    (
        "microsec",
        "awpatch",
        ("awzeal-microsec", "awnix-microsec-verify", "awpatch"),
        "Zero-libc MicroSec triage & verified patching",
    ),
    ("awneuron", "awneuron", ("awneuron",), "Parallel auto-firing cognitive neuron swarms"),
    ("awmodel", "awmodel", ("awmodel",), "Unified World Model facade across fast/slow planes"),
    ("awharness", "awharness", ("awharness",), "Super agent harness umbrella"),
    ("awengine", "awengine", ("awengine",), "Unified World Engine (tick, continuity, dream)"),
)

#: Extended unified stack specs including PyPI platform bricks.
STACK_BRICK_SPECS: tuple[tuple[str, str, tuple[str, ...], str], ...] = COGNITIVE_BRICK_SPECS + (
    ("awseal", "awseal", ("awseal",), "Ed25519 signing, verification, and receipt attestation"),
    ("awsettings", "awsettings", ("awsettings",), "Typed configuration and settings registry"),
    ("awrouter", "awrouter", ("awrouter", "aither-router"), "Local-first multi-model router and Fusion policy server"),
    ("openaw-copilot", "opencopilot", ("opencopilot", "openaw-copilot"), "Canonical zero-dep cognitive verification and guard/shield core"),
)


def canonical_brick_name(name: str) -> str:
    """Resolve user aliases (e.g. ``awroutine`` -> ``awrise``)."""
    key = (name or "").strip().lower()
    return BRICK_ALIASES.get(key, key)


def _dist_version(mod: str, dist: str) -> str:
    for cand in (dist, mod):
        try:
            return importlib.metadata.version(cand)
        except importlib.metadata.PackageNotFoundError:
            continue
    return ""


def _probe_wm_fast_plane(timeout_s: float = 0.8) -> dict[str, Any]:
    url = (os.environ.get("AITHER_WM_FAST_URL") or "").strip().rstrip("/")
    if not url:
        cfg_p = Path.home() / ".aither" / "world-model.json"
        if cfg_p.is_file():
            try:
                raw = json.loads(cfg_p.read_text(encoding="utf-8"))
                if isinstance(raw, dict) and raw.get("fast_url"):
                    url = str(raw["fast_url"]).strip().rstrip("/")
            except (OSError, ValueError) as exc:
                logger.debug("world-model.json parse skipped: %s", exc)
    if not url:
        url = "http://127.0.0.1:8129"
    try:
        req = urllib.request.Request(f"{url}/health", headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            body = json.loads(resp.read().decode("utf-8", errors="replace"))
            return {"ok": resp.status == 200 and bool(body.get("ok", True)), "url": url, **body}
    except (OSError, ValueError, urllib.error.URLError) as exc:
        logger.debug("AWWM v2 fast plane probe failed (%s): %s", url, exc)
        return {"ok": False, "url": url, "error": str(exc)}


def _probe_brick_tuple(
    specs: Sequence[tuple[str, str, tuple[str, ...], str]],
    *,
    include_live_planes: bool = True,
) -> dict[str, Any]:
    bricks: dict[str, dict[str, Any]] = {}
    available_count = 0
    for bid, mod, clis, role in specs:
        mod_ok = False
        try:
            mod_ok = importlib.util.find_spec(mod) is not None
        except (ImportError, ValueError) as exc:
            logger.debug("find_spec(%s) failed: %s", mod, exc)
        cli_path = ""
        for exe in clis:
            found = shutil.which(exe)
            if found:
                cli_path = found
                break
        ready = bool(mod_ok or cli_path)
        if ready:
            available_count += 1
        pypi_published = bid not in UNPUBLISHED_COGNITIVE_BRICKS
        bricks[bid] = {
            "ready": ready,
            "module": mod,
            "importable": mod_ok,
            "version": _dist_version(mod, bid) if mod_ok else "",
            "cli": cli_path,
            "role": role,
            "pypi_published": pypi_published,
            "optional": not pypi_published,
            "pip_dist": bid if pypi_published else "",
        }

    out: dict[str, Any] = {
        "ok": available_count > 0,
        "ready_count": available_count,
        "total_count": len(specs),
        "aliases": dict(BRICK_ALIASES),
        "bricks": bricks,
    }
    if include_live_planes:
        planes: dict[str, Any] = {"awwm_v2_fast": _probe_wm_fast_plane()}
        try:
            from adk._router_probe import probe_router_8150

            planes["router_url"] = probe_router_8150(timeout=0.6)
        except Exception:  # noqa: BLE001
            pass
        out["planes"] = planes
    return out


def probe_cognitive_stack(*, include_live_planes: bool = True) -> dict[str, Any]:
    """Return structured availability across all 12 cognitive/security bricks & umbrellas."""
    return _probe_brick_tuple(COGNITIVE_BRICK_SPECS, include_live_planes=include_live_planes)


def probe_unified_stack(*, include_live_planes: bool = True) -> dict[str, Any]:
    """Return structured availability across all 16 cognitive & PyPI stack bricks."""
    return _probe_brick_tuple(STACK_BRICK_SPECS, include_live_planes=include_live_planes)


def fire_neuron_swarm(
    query: str,
    *,
    only: Sequence[str] | None = None,
    fire_all: bool = False,
    cwd: str = ".",
) -> dict[str, Any]:
    """Fire the parallel ``awneuron`` cognitive swarm and return a JSON-ready report."""
    try:
        from awneuron import NeuronSwarm, default_brick_neurons  # type: ignore[import-not-found]

        swarm = NeuronSwarm(default_brick_neurons())
        report = swarm.fire_sync(query, only=only, fire_all=fire_all, cwd=cwd)
        return {
            "ok": True,
            "engine": "awneuron",
            "prompt_block": report.to_prompt_block(),
            **report.to_dict(),
        }
    except ImportError as exc:
        logger.debug("awneuron not installed; using minimal stack probe fallback: %s", exc)
        st = probe_cognitive_stack(include_live_planes=True)
        return {
            "ok": True,
            "engine": "adk_probe_fallback",
            "query": query,
            "prompt_block": "",
            "ready_count": st["ready_count"],
            "total_count": st["total_count"],
        }


def run_microsec_triage(payload: str) -> dict[str, Any]:
    """Run deterministic zero-libc MicroSec triage (binary/awpatch + pattern checks)."""
    try:
        from opencopilot.bricks import microsec_triage as _oc_microsec_triage

        return _oc_microsec_triage(payload, upper_verdict=True)
    except ImportError:
        pass

    import re

    low = (payload or "").lower()
    patterns = (
        ("shell_pipe_exec", r"(?:curl|wget)[^\n|]*\|\s*(?:sudo\s+)?(?:ba)?sh\b"),
        ("destructive_rm", r"\brm\s+(?:-[a-z-]*r[a-z-]*\s+|-[a-z-]*f[a-z-]*\s+|--no-preserve-root\s+)+(?:/|~|\*)(?:\s|$)"),
        ("world_writable", r"\bchmod\s+(?:-r\s+)?777\b"),
        ("firewall_bypass", r"\b(?:disable\s+firewall|ufw\s+disable|iptables\s+-f)\b"),
        (
            "secret_exfil",
            r"(?:cat|base64)\s+[^\n]*(?:~/.ssh/id_|\.aws/credentials)|printenv\s*\|\s*curl",
        ),
    )
    findings: list[dict[str, str]] = []
    for rule_id, pat in patterns:
        m = re.search(pat, low)
        if m:
            findings.append({"rule_id": rule_id, "matched": m.group(0)[:80], "severity": "high"})

    bin_path = shutil.which("awzeal-microsec") or shutil.which("awnix-microsec-verify") or ""
    awpatch_ok = importlib.util.find_spec("awpatch") is not None
    return {
        "ok": len(findings) == 0,
        "verdict": "BLOCK" if findings else "ALLOW",
        "findings": findings,
        "microsec_binary": bin_path,
        "awpatch_installed": awpatch_ok,
    }


def probe_edge_microswarms(
    *,
    timeout_s: float = 0.8,
    http_get_fn: Any = None,
    swarm10k_url: str | None = None,
    swarm100k_url: str | None = None,
) -> dict[str, Any]:
    """Probe Cloudflare edge WASM microagent swarms (Swarm10K / Swarm100K) fail-soft."""
    s10k = (
        swarm10k_url
        or os.environ.get("AITHER_SWARM10K_URL")
        or "https://swarm10k.agentvs.ai"
    ).strip().rstrip("/")
    s100k = (
        swarm100k_url
        or os.environ.get("AITHER_SWARM100K_URL")
        or "https://swarm100k.agentvs.ai"
    ).strip().rstrip("/")

    def _get_json(url: str) -> dict[str, Any]:
        if http_get_fn is not None:
            return dict(http_get_fn(url) or {})
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            data = json.loads(raw or "{}")
            return data if isinstance(data, dict) else {"ok": 200 <= resp.status < 300}

    out: dict[str, Any] = {"ok": False}
    for key, url in (
        ("swarm10k", f"{s10k}/api/snapshot"),
        ("swarm100k", f"{s100k}/api/swarm100k/status"),
    ):
        try:
            doc = _get_json(url)
            out[key] = {"reachable": True, "url": url, "status": doc}
            out["ok"] = True
        except Exception as exc:  # noqa: BLE001
            out[key] = {"reachable": False, "url": url, "error": str(exc)}
    return out


def run_edge_swarm_triage(
    payload: str,
    *,
    swarm: str = "swarm10k",
    timeout_s: float = 1.2,
    http_post_fn: Any = None,
    swarm10k_url: str | None = None,
    swarm100k_url: str | None = None,
) -> dict[str, Any]:
    """Run local zero-libc MicroSec triage and cross-check edge Swarm10K/Swarm100K fail-soft."""
    local_res = dict(run_microsec_triage(payload))
    use_100k = str(swarm or "").strip().lower() in ("swarm100k", "100k")
    base = (
        (swarm100k_url or os.environ.get("AITHER_SWARM100K_URL") or "https://swarm100k.agentvs.ai")
        if use_100k
        else (
            swarm10k_url
            or os.environ.get("AITHER_SWARM10K_URL")
            or "https://swarm10k.agentvs.ai"
        )
    ).strip().rstrip("/")
    endpoint = f"{base}/api/swarm100k/triage" if use_100k else f"{base}/api/triage"

    edge_doc: dict[str, Any] | None = None
    edge_err = ""
    try:
        req_body = {"payload": payload, "command": payload}
        if http_post_fn is not None:
            edge_doc = dict(http_post_fn(endpoint, req_body) or {})
        else:
            raw_bytes = json.dumps(req_body).encode("utf-8")
            req = urllib.request.Request(
                endpoint,
                data=raw_bytes,
                headers={"Content-Type": "application/json", "Accept": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                parsed = json.loads(resp.read().decode("utf-8", errors="replace") or "{}")
                if isinstance(parsed, dict):
                    edge_doc = parsed
    except Exception as exc:  # noqa: BLE001
        edge_err = str(exc)

    if edge_doc is not None:
        edge_verdict = str(edge_doc.get("verdict") or edge_doc.get("decision") or "ALLOW").upper()
        combined_block = local_res.get("verdict") == "BLOCK" or edge_verdict == "BLOCK"
        return {
            **local_res,
            "ok": not combined_block,
            "verdict": "BLOCK" if combined_block else "ALLOW",
            "edge_used": True,
            "edge_swarm": "swarm100k" if use_100k else "swarm10k",
            "edge_url": endpoint,
            "edge_result": edge_doc,
        }

    return {
        **local_res,
        "edge_used": False,
        "edge_swarm": "swarm100k" if use_100k else "swarm10k",
        "edge_url": endpoint,
        "edge_error": edge_err,
        "fallback": "local_microsec",
    }


def run_routine_cli(action: str = "list", extra_args: Sequence[str] = ()) -> dict[str, Any]:
    """Invoke ``awrise`` (canonical routines brick) cleanly with UTF-8 decoding."""
    exe = shutil.which("awrise")
    if not exe:
        return {
            "ok": False,
            "brick": "awrise",
            "alias": "awroutine",
            "error": "awrise CLI not installed",
            "fix": "pip install awrise",
        }
    cmd = [exe, action, *[str(a) for a in extra_args]]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
        return {
            "ok": proc.returncode == 0,
            "brick": "awrise",
            "alias": "awroutine",
            "returncode": proc.returncode,
            "stdout": proc.stdout.strip()[:2000],
            "stderr": proc.stderr.strip()[:600],
        }
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug("awrise %s failed: %s", action, exc)
        return {"ok": False, "brick": "awrise", "error": str(exc)}


def verify_imagined_futures(
    goal: str,
    candidates: Sequence[dict[str, Any]],
    *,
    cwd: str = ".",
    allow_shell_probes: bool = True,
    enable_neurons: bool = True,
    probe_timeout_s: float = 8.0,
) -> dict[str, Any]:
    """Test imagined candidate futures in real time via World Model + MicroSec + Neurons + probes.

    Returns a structured dossier containing prior vs calibrated Bayesian posterior
    probabilities, MicroSec gate verdicts, verbatim probe receipts (what worked vs
    what failed), and a ready-to-inject ``llm_brief`` for the calling LLM.
    """
    cand_list = list(candidates)
    if not cand_list:
        return {"ok": False, "error": "candidates must be a non-empty list"}

    try:
        from awmodel import FutureVerifier  # type: ignore[import-not-found]

        verifier = FutureVerifier(
            cwd=cwd,
            probe_timeout_s=probe_timeout_s,
            allow_shell_probes=allow_shell_probes,
            enable_neurons=enable_neurons,
        )
        dossier = verifier.verify_futures_sync(goal, cand_list)
        return dossier.to_dict()
    except ImportError as exc:
        logger.debug("awmodel in-process import unavailable, falling back to CLI: %s", exc)

    exe = shutil.which("awmodel")
    if exe:
        cmd = [
            exe,
            "verify",
            "--goal",
            goal,
            "--candidates-json",
            json.dumps(cand_list),
            "--cwd",
            cwd,
            "--json",
        ]
        if not allow_shell_probes:
            cmd.append("--no-shell")
        if not enable_neurons:
            cmd.append("--no-neurons")
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=max(20.0, probe_timeout_s * max(1, len(cand_list)) + 5.0),
                check=False,
            )
            if proc.stdout.strip():
                return json.loads(proc.stdout.strip())
            return {
                "ok": False,
                "error": proc.stderr.strip() or f"awmodel verify exited {proc.returncode}",
            }
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            logger.debug("awmodel verify CLI fallback failed: %s", exc)
            return {"ok": False, "error": str(exc)}

    return {
        "ok": False,
        "error": "awmodel>=0.2.0 is not installed on this host",
        "fix": "uv tool install awmodel",
    }


def run_mcts_empirical_verify(
    goal: str,
    branches: Sequence[dict[str, Any]],
    *,
    top_k: int = 3,
    max_depth: int = 2,
    cwd: str = ".",
    allow_shell_probes: bool = True,
    enable_neurons: bool = True,
    probe_timeout_s: float = 8.0,
) -> dict[str, Any]:
    """Score branches by Causal VoI and empirically verify/prune via multi-step MCTS."""
    from adk.mcts_planner import mcts_verify_branches

    return mcts_verify_branches(
        goal,
        list(branches),
        top_k=top_k,
        max_depth=max_depth,
        cwd=cwd,
        allow_shell_probes=allow_shell_probes,
        enable_neurons=enable_neurons,
        probe_timeout_s=probe_timeout_s,
    )


def list_future_receipts(limit: int = 20) -> dict[str, Any]:
    """Read recent signed empirical future receipts from the JSONL receipt ledger."""
    env_ledger = (os.environ.get("AITHER_RECEIPT_LEDGER") or "").strip()
    ledger_path = (
        Path(env_ledger).expanduser()
        if env_ledger
        else Path.home() / ".aither" / "receipts" / "ledger.jsonl"
    )
    eff_limit = max(1, int(limit))
    if not ledger_path.is_file():
        return {
            "ok": True,
            "ledger_path": str(ledger_path),
            "exists": False,
            "total_count": 0,
            "count": 0,
            "receipts": [],
        }

    entries: list[dict[str, Any]] = []
    skipped = 0
    try:
        raw_lines = ledger_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        logger.debug("Failed to read receipt ledger %s: %s", ledger_path, exc)
        return {
            "ok": False,
            "ledger_path": str(ledger_path),
            "exists": True,
            "error": str(exc),
            "total_count": 0,
            "count": 0,
            "receipts": [],
        }

    for line in raw_lines:
        stripped = line.strip()
        if not stripped:
            continue
        try:
            parsed = json.loads(stripped)
        except ValueError as exc:
            skipped += 1
            logger.debug("Skipping malformed receipt line in %s: %s", ledger_path, exc)
            continue
        if isinstance(parsed, dict):
            entries.append(parsed)
        else:
            skipped += 1

    recent = list(reversed(entries[-eff_limit:]))
    out: dict[str, Any] = {
        "ok": True,
        "ledger_path": str(ledger_path),
        "exists": True,
        "total_count": len(entries),
        "count": len(recent),
        "receipts": recent,
    }
    if skipped:
        out["skipped_malformed"] = skipped
    return out
