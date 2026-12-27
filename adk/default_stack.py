"""Canonical Default ``aw*`` Brick Stack & Zero-Config Bootstrapper (``awdk up`` / ``awsh``).

Four-pillar Aitherium product identity:
  * ``awsh``     = ``bash + AI``   — pipes, commands, and AI intent with zero setup walls
  * ``awdk``     = ``Python + AI`` — composable standard library of ``aw*`` bricks
  * ``awnix``    = ``Linux + AI``  — immutable OS substrate for autonomous agents
  * ``AitherOS`` = ``Mac + RHEL``  — desktop polish on sovereign systemd/Podman/TLS reliability

``awdk up`` (and ``adk up``) brings a developer from a fresh install to a live
``awsh`` multi-harness daemon (``127.0.0.1:8362``), auto-detected local inference
(``:8126``, ``:8098``, ``:8124``, ``:8000``, ``:8090``, ``:8080``, Ollama ``:11434``),
and a verified ``aw*`` power-agent brick stack with zero hand-edited YAML.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import importlib.metadata
import importlib.util
import json
import os
import platform
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Literal, Mapping, Optional, Sequence
from urllib.parse import urlsplit

StackTier = Literal["core_runtime", "agent_power"]
StackProfile = Literal["minimal", "standard", "full"]
ReadinessBadge = Literal["LIVE", "INSTALLED", "OPTIONAL"]

VALID_PROFILES: tuple[StackProfile, ...] = ("minimal", "standard", "full")

FOUR_PILLARS: tuple[tuple[str, str, str], ...] = (
    ("awsh", "bash + AI", "Instant shell feel — pipes, commands, and AI intent"),
    ("awdk", "Python + AI", "Composable, batteries-included library of aw* bricks"),
    ("awnix", "Linux + AI", "Immutable bootc OS substrate for sovereign agents"),
    ("AitherOS", "Mac + RHEL", "Desktop polish on sovereign systemd/Podman/TLS reliability"),
)

TIER_ORDER: tuple[StackTier, ...] = ("core_runtime", "agent_power")
TIER_LABELS: dict[StackTier, str] = {
    "core_runtime": "Core Runtime",
    "agent_power": "Agent Power Bricks",
}

AWSH_DAEMON_HOST = "127.0.0.1"
AWSH_DAEMON_PORT = 8362
AWSH_DAEMON_URL = f"http://{AWSH_DAEMON_HOST}:{AWSH_DAEMON_PORT}"
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


@dataclass(frozen=True)
class BrickSpec:
    """Typed manifest entry for one brick in the default ``aw*`` stack."""

    id: str
    tier: StackTier
    profiles: tuple[StackProfile, ...]
    role: str
    pip_dist: str = ""
    import_names: tuple[str, ...] = ()
    cli_names: tuple[str, ...] = ()
    remediation: str = ""
    live_port: Optional[int] = None
    pypi_published: bool = True

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class InferenceEndpointSpec:
    """Known local inference endpoint probed during zero-config bootstrap."""

    id: str
    label: str
    base_url: str
    port: int
    kind: Literal["openai", "ollama"] = "openai"


DEFAULT_INFERENCE_ENDPOINTS: tuple[InferenceEndpointSpec, ...] = (
    InferenceEndpointSpec(
        id="awzeal-flagship",
        label="awzeal flagship GPU (:8126)",
        base_url="http://127.0.0.1:8126",
        port=8126,
        kind="openai",
    ),
    InferenceEndpointSpec(
        id="awzeal-fast",
        label="awzeal fast lane (:8098)",
        base_url="http://127.0.0.1:8098",
        port=8098,
        kind="openai",
    ),
    InferenceEndpointSpec(
        id="awzeal-spark",
        label="awzeal workstation/Spark (:8124)",
        base_url="http://127.0.0.1:8124",
        port=8124,
        kind="openai",
    ),
    InferenceEndpointSpec(
        id="local-openai",
        label="awzeal / vLLM OpenAI (:8000)",
        base_url="http://127.0.0.1:8000",
        port=8000,
        kind="openai",
    ),
    InferenceEndpointSpec(
        id="bonsai-local",
        label="adk bonsai-local (:8090)",
        base_url="http://127.0.0.1:8090",
        port=8090,
        kind="openai",
    ),
    InferenceEndpointSpec(
        id="llama-cpp",
        label="llama.cpp local (:8080)",
        base_url="http://127.0.0.1:8080",
        port=8080,
        kind="openai",
    ),
    InferenceEndpointSpec(
        id="ollama",
        label="Ollama local (:11434)",
        base_url="http://127.0.0.1:11434",
        port=11434,
        kind="ollama",
    ),
)

#: Canonical typed Default ``aw*`` Stack of Bricks, grouped by tier.
#: Note: ``awflow`` publishes on PyPI as ``aitherium-awflow`` (never ``awflow``).
DEFAULT_AW_STACK: tuple[BrickSpec, ...] = (
    # ── Tier 1: Core Runtime ─────────────────────────────────────────────────
    BrickSpec(
        id="awzeal",
        tier="core_runtime",
        profiles=("minimal", "standard", "full"),
        role="Local inference & vision runtime (OpenAI + Anthropic endpoints)",
        pip_dist="",
        import_names=("adk.awzeal_cli",),
        cli_names=("awzeal",),
        remediation="awzeal start  # or: adk bonsai-local",
        live_port=8126,
        pypi_published=False,
    ),
    BrickSpec(
        id="awsh",
        tier="core_runtime",
        profiles=("minimal", "standard", "full"),
        role="bash + AI persistent multi-harness daemon (:8362) + interactive TUI",
        pip_dist="awsh-tui",
        import_names=("adk.harnesses.daemon",),
        cli_names=("awsh",),
        remediation="uv tool install awsh-tui  # or: npm i -g @aitherium/awsh (built-in: awdk-shell)",
        live_port=AWSH_DAEMON_PORT,
    ),
    BrickSpec(
        id="awsettings",
        tier="core_runtime",
        profiles=("minimal", "standard", "full"),
        role="Typed permissions, secret redaction & cross-machine config sync",
        pip_dist="awsettings",
        import_names=("awsettings",),
        cli_names=("awsettings",),
        remediation="pip install awsettings",
    ),
    BrickSpec(
        id="awkno",
        tier="core_runtime",
        profiles=("minimal", "standard", "full"),
        role="Offline man-page lookup for every aw* brick, stack & law",
        pip_dist="awkno",
        import_names=("awkno",),
        cli_names=("awkno",),
        remediation="pip install awkno",
    ),
    # ── Tier 2: Agent Power Bricks ───────────────────────────────────────────
    BrickSpec(
        id="awgit",
        tier="agent_power",
        profiles=("minimal", "standard", "full"),
        role="Semantic VCS, edit-ops & conflict-free multi-agent worktrees",
        pip_dist="awgit",
        import_names=("awgit",),
        cli_names=("awgit",),
        remediation="pip install awgit",
    ),
    BrickSpec(
        id="awm",
        tier="agent_power",
        profiles=("standard", "full"),
        role="Grounded scoped agent memory & session recall (awbrain / awm)",
        pip_dist="awm",
        import_names=("awm",),
        cli_names=("awm",),
        remediation="pip install awm",
    ),
    BrickSpec(
        id="awbrain",
        tier="agent_power",
        profiles=("full",),
        role="Evidence-pinned markdown knowledge wiki paired with awm",
        pip_dist="awbrain",
        import_names=("awbrain",),
        cli_names=("awbrain",),
        remediation="pip install awbrain",
    ),
    BrickSpec(
        id="awflow",
        tier="agent_power",
        profiles=("standard", "full"),
        role="Deterministic journaled workflows with replay & budget caps",
        pip_dist="aitherium-awflow",
        import_names=("awflow",),
        cli_names=("awflow",),
        remediation="pip install aitherium-awflow",
    ),
    BrickSpec(
        id="awrise",
        tier="agent_power",
        profiles=("standard", "full"),
        role="Fail-closed scheduled agent wakes & bounded cron turns",
        pip_dist="awrise",
        import_names=("awrise",),
        cli_names=("awrise",),
        remediation="pip install awrise",
    ),
    BrickSpec(
        id="awbrowse",
        tier="agent_power",
        profiles=("standard", "full"),
        role="Portable browser client — navigate, console, DOM & screenshot",
        pip_dist="awbrowse",
        import_names=("awbrowse",),
        cli_names=("awbrowse",),
        remediation="pip install awbrowse",
    ),
    BrickSpec(
        id="awresearch",
        tier="agent_power",
        profiles=("full",),
        role="Cited multi-source research reports grounded in verifiable URLs",
        pip_dist="awresearch",
        import_names=("awresearch",),
        cli_names=("awresearch",),
        remediation="pip install awresearch",
    ),
    BrickSpec(
        id="awdecide",
        tier="agent_power",
        profiles=("standard", "full"),
        role="Structured Decision Cards & fail-closed Brier-scored choices",
        pip_dist="awdecide",
        import_names=("awdecide",),
        cli_names=("awdecide",),
        remediation="pip install awdecide",
    ),
    BrickSpec(
        id="awdesk",
        tier="agent_power",
        profiles=("full",),
        role="Desktop tray, avatars & Decision Card overlay companion",
        pip_dist="",
        import_names=(),
        cli_names=("awdesk",),
        remediation="adk deploy desk  # or open https://aitherium.com/os",
        pypi_published=False,
    ),
    BrickSpec(
        id="awpredict",
        tier="agent_power",
        profiles=("standard", "full"),
        role="World Models v2 (H/LV/Slot-JEPA & Causal VoI)",
        pip_dist="awpredict",
        import_names=("awpredict",),
        cli_names=("awpredict",),
        remediation="pip install awpredict",
        pypi_published=True,
    ),
    BrickSpec(
        id="awgraph",
        tier="agent_power",
        profiles=("standard", "full"),
        role="Call-graph code index and blast-radius analysis",
        pip_dist="awgraph",
        import_names=("awgraph",),
        cli_names=("awgraph",),
        remediation="pip install awgraph",
        pypi_published=True,
    ),
    BrickSpec(
        id="awrepl",
        tier="agent_power",
        profiles=("full",),
        role="Persistent stateful Python REPL across tool turns",
        pip_dist="awrepl",
        import_names=("awrepl",),
        cli_names=("awrepl",),
        remediation="pip install awrepl",
        pypi_published=True,
    ),
    BrickSpec(
        id="awrecurse",
        tier="agent_power",
        profiles=("full",),
        role="Recursive chunked querying for oversized files",
        pip_dist="awrecurse",
        import_names=("awrecurse",),
        cli_names=("awrecurse",),
        remediation="pip install awrecurse",
        pypi_published=True,
    ),
    BrickSpec(
        id="awseal",
        tier="agent_power",
        profiles=("standard", "full"),
        role="Ed25519 signing, verification, and receipt attestation",
        pip_dist="awseal",
        import_names=("awseal",),
        cli_names=("awseal",),
        remediation="pip install awseal",
        pypi_published=True,
    ),
    BrickSpec(
        id="awrouter",
        tier="core_runtime",
        profiles=("standard", "full"),
        role="Local-first multi-model router and Fusion policy server",
        pip_dist="awrouter",
        import_names=("awrouter",),
        cli_names=("awrouter", "aither-router"),
        remediation="pip install awrouter",
        pypi_published=True,
        live_port=8150,
    ),
    BrickSpec(
        id="openaw-copilot",
        tier="agent_power",
        profiles=("standard", "full"),
        role="Canonical zero-dep cognitive verification and guard/shield core",
        pip_dist="openaw-copilot",
        import_names=("opencopilot",),
        cli_names=("opencopilot", "openaw-copilot"),
        remediation="pip install openaw-copilot",
        pypi_published=True,
    ),
)


def stack_for_profile(profile: str = "standard") -> tuple[BrickSpec, ...]:
    """Return ordered ``BrickSpec`` entries enabled for *profile*."""
    norm = (profile or "standard").strip().lower()
    if norm not in VALID_PROFILES:
        raise ValueError(
            f"Unknown stack profile {profile!r}; expected one of {', '.join(VALID_PROFILES)}"
        )
    return tuple(spec for spec in DEFAULT_AW_STACK if norm in spec.profiles)


def _detect_ram_gb() -> float:
    """Best-effort system RAM detection in GiB (stdlib-only, never raises)."""
    try:
        meminfo = Path("/proc/meminfo")
        if meminfo.is_file():
            for line in meminfo.read_text(encoding="utf-8", errors="ignore").splitlines():
                if line.startswith("MemTotal:"):
                    kb = int(line.split()[1])
                    return round(kb / (1024 * 1024), 1)
    except (OSError, ValueError, IndexError):
        pass
    try:
        if hasattr(os, "sysconf") and "SC_PAGE_SIZE" in os.sysconf_names and "SC_PHYS_PAGES" in os.sysconf_names:
            total = int(os.sysconf("SC_PAGE_SIZE")) * int(os.sysconf("SC_PHYS_PAGES"))
            if total > 0:
                return round(total / (1024 ** 3), 1)
    except (OSError, ValueError):
        pass
    return 0.0


def detect_hardware_summary(
    *,
    arch: Optional[str] = None,
    cuda_arch: Optional[str] = None,
    vram_gb: Optional[float] = None,
    os_family: Optional[str] = None,
) -> dict[str, Any]:
    """Detect CPU/OS/GPU hardware via ``adk.pack_manager.detect_host_hardware``."""
    try:
        from adk.pack_manager import detect_host_hardware

        hw = detect_host_hardware(
            arch=arch,
            cuda_arch=cuda_arch,
            vram_gb=vram_gb,
            os_family=os_family,
        ).to_dict()
    except Exception:  # noqa: BLE001 — degrade gracefully on minimal stdlib bootstrap
        hw = {
            "arch": arch or platform.machine().lower(),
            "cuda_arch": cuda_arch or "",
            "vram_gb": round(float(vram_gb or 0.0), 2),
            "os_family": os_family or platform.system().lower(),
        }
    hw["cpu_cores"] = os.cpu_count() or 1
    hw["ram_gb"] = _detect_ram_gb()
    if hw["vram_gb"] >= 24.0:
        hw["recommended_tier"] = "flagship-gpu (AitherZeal-35B-v2)"
    elif hw["vram_gb"] >= 8.0:
        hw["recommended_tier"] = "workstation-gpu (Bonsai-2.5-27B / 128E)"
    else:
        hw["recommended_tier"] = "cpu-edge (Bonsai-2-4B / AitherCore-8B-Mixed tools; AitherBits-4B-v3-Omni CPU chat)"
    return hw


def _default_http_json_get(url: str, timeout: float = 0.75) -> tuple[int, Any]:
    """Perform a fast loopback HTTP GET and decode JSON if valid."""
    req = urllib.request.Request(url, method="GET", headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 — explicit endpoint URL
            raw = resp.read(65536)
            body = json.loads(raw.decode("utf-8", errors="replace")) if raw else {}
            return int(resp.status), body
    except urllib.error.HTTPError as exc:
        return int(exc.code), None
    except (OSError, urllib.error.URLError, ValueError):
        return 0, None


def _probe_single_inference(
    spec: InferenceEndpointSpec,
    *,
    http_get: Callable[[str, float], tuple[int, Any]] = _default_http_json_get,
    timeout: float = 0.75,
) -> dict[str, Any]:
    """Verify whether *spec* is actively serving LLM models (not a generic web server)."""
    base = spec.base_url.rstrip("/")
    models_url = f"{base}/models" if base.endswith("/v1") else f"{base}/v1/models"
    status, payload = http_get(models_url, timeout)
    models: list[str] = []
    if status == 200 and isinstance(payload, dict) and isinstance(payload.get("data"), list):
        for item in payload["data"]:
            if isinstance(item, dict) and item.get("id"):
                models.append(str(item["id"]))
        if models or payload.get("object") == "list":
            return {
                "id": spec.id,
                "label": spec.label,
                "url": base,
                "port": spec.port,
                "kind": spec.kind,
                "live": True,
                "model": models[0] if models else "ready",
                "models": models,
            }

    if spec.kind == "ollama":
        tags_status, tags_payload = http_get(f"{base}/api/tags", timeout)
        if tags_status == 200 and isinstance(tags_payload, dict) and isinstance(tags_payload.get("models"), list):
            for item in tags_payload["models"]:
                if isinstance(item, dict) and item.get("name"):
                    models.append(str(item["name"]))
            return {
                "id": spec.id,
                "label": spec.label,
                "url": base,
                "port": spec.port,
                "kind": spec.kind,
                "live": True,
                "model": models[0] if models else "ollama-ready",
                "models": models,
            }

    return {
        "id": spec.id,
        "label": spec.label,
        "url": base,
        "port": spec.port,
        "kind": spec.kind,
        "live": False,
        "model": "",
        "models": [],
    }


def probe_inference_endpoints(
    *,
    endpoints: Sequence[InferenceEndpointSpec] = DEFAULT_INFERENCE_ENDPOINTS,
    env: Optional[Mapping[str, str]] = None,
    http_get: Callable[[str, float], tuple[int, Any]] = _default_http_json_get,
    timeout: float = 0.75,
) -> list[dict[str, Any]]:
    """Concurrently probe configured & well-known local inference endpoints."""
    environ = env if env is not None else os.environ
    specs: list[InferenceEndpointSpec] = []
    custom_raw = (
        environ.get("AITHER_LOCAL_LLM_URL", "").strip()
        or environ.get("AITHER_LLM_BASE_URL", "").strip()
        or environ.get("AITHER_LLM_URL", "").strip()
    )
    if custom_raw:
        norm = custom_raw.rstrip("/")
        if norm.endswith("/v1"):
            norm = norm[:-3].rstrip("/")
        parsed = urlsplit(norm)
        specs.append(
            InferenceEndpointSpec(
                id="configured-env",
                label=f"Configured LLM ({norm})",
                base_url=norm,
                port=parsed.port or 0,
                kind="openai",
            )
        )

    seen_urls = {s.base_url.rstrip("/") for s in specs}
    for ep in endpoints:
        if ep.base_url.rstrip("/") not in seen_urls:
            specs.append(ep)
            seen_urls.add(ep.base_url.rstrip("/"))

    if not specs:
        return []

    max_workers = min(8, len(specs))
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = [
            pool.submit(_probe_single_inference, s, http_get=http_get, timeout=timeout)
            for s in specs
        ]
        return [f.result() for f in futures]


def _default_dist_version(dist_name: str) -> Optional[str]:
    if not dist_name:
        return None
    try:
        return importlib.metadata.version(dist_name)
    except importlib.metadata.PackageNotFoundError:
        return None


def _default_module_present(mod_name: str) -> bool:
    if not mod_name:
        return False
    try:
        return importlib.util.find_spec(mod_name) is not None
    except (ImportError, ValueError):
        return False


def probe_stack_bricks(
    *,
    profile: str = "standard",
    inference_rows: Sequence[Mapping[str, Any]] = (),
    daemon_rows: Sequence[Mapping[str, Any]] = (),
    dist_version: Callable[[str], Optional[str]] = _default_dist_version,
    module_present: Callable[[str], bool] = _default_module_present,
    which: Callable[[str], Optional[str]] = shutil.which,
) -> list[dict[str, Any]]:
    """Evaluate readiness of every brick in *profile* (`LIVE` | `INSTALLED` | `OPTIONAL`)."""
    specs = stack_for_profile(profile)
    live_inference = next((r for r in inference_rows if r.get("live")), None)
    daemon_by_id = {str(d.get("id")): d for d in daemon_rows}
    awsh_daemon = daemon_by_id.get("awsh")

    rows: list[dict[str, Any]] = []
    for spec in specs:
        ver = dist_version(spec.pip_dist) if spec.pip_dist else None
        cli_path = next((p for c in spec.cli_names if (p := which(c))), None)
        has_mod = any(module_present(m) for m in spec.import_names)

        badge: ReadinessBadge = "OPTIONAL"
        detail = ""
        remediation = ""

        extra_fields: dict[str, Any] = {}
        if spec.id == "awzeal":
            opt_awzeal = Path("/opt/awzeal").is_dir()
            direct_awzeal = next(
                (
                    r
                    for r in inference_rows
                    if r.get("live") and r.get("id") in ("awzeal-flagship", "awzeal-fast", "awzeal-spark", "local-openai")
                ),
                None,
            )
            chosen_inf = direct_awzeal or live_inference
            if chosen_inf is not None:
                badge = "LIVE"
                model_tag = f" · {chosen_inf['model']}" if chosen_inf.get("model") else ""
                detail = f"{chosen_inf['url']}{model_tag}"
            elif cli_path or has_mod or opt_awzeal:
                badge = "INSTALLED"
                detail = cli_path or ("/opt/awzeal" if opt_awzeal else "adk.awzeal_cli")
                remediation = spec.remediation
            else:
                badge = "OPTIONAL"
                remediation = spec.remediation
        elif spec.id == "awsh":
            awsh_cli_path = which("awsh")
            fallback_cli_path = which("awdk-shell") or which("adk-shell")
            daemon_up = bool(awsh_daemon and awsh_daemon.get("up"))
            has_daemon_mod = module_present("adk.harnesses.daemon")
            if daemon_up:
                badge = "LIVE"
                url = str((awsh_daemon or {}).get("url") or f"{AWSH_DAEMON_URL}/health")
                base_url = url[:-7] if url.endswith("/health") else url
                if awsh_cli_path:
                    detail = base_url
                else:
                    detail = f"{base_url} (daemon up; awsh CLI not on PATH — use awdk-shell)"
                    remediation = spec.remediation
            elif awsh_cli_path or ver:
                badge = "INSTALLED"
                action = str((awsh_daemon or {}).get("action") or "")
                if action == "would-start":
                    detail = f"would start {AWSH_DAEMON_URL}"
                else:
                    detail = f"v{ver}" if ver else (awsh_cli_path or "")
                    remediation = "awdk up --no-tui"
            else:
                badge = "OPTIONAL"
                if has_daemon_mod:
                    detail = "daemon bundled (adk.harnesses.daemon); awsh CLI not installed — use awdk-shell"
                remediation = spec.remediation
            extra_fields = {
                "cli_installed": bool(awsh_cli_path),
                "cli_path": awsh_cli_path or "",
                "daemon_up": daemon_up,
                "daemon_available": bool(daemon_up or has_daemon_mod),
                "fallback_cli": fallback_cli_path or "",
            }
        else:
            if ver or has_mod or cli_path:
                badge = "INSTALLED"
                detail = f"v{ver}" if ver else (cli_path or spec.import_names[0])
            else:
                badge = "OPTIONAL"
                remediation = spec.remediation

        row: dict[str, Any] = {
            "id": spec.id,
            "tier": spec.tier,
            "tier_label": TIER_LABELS[spec.tier],
            "badge": badge,
            "installed": badge in ("LIVE", "INSTALLED"),
            "live": badge == "LIVE",
            "version": ver or "",
            "detail": detail,
            "role": spec.role,
            "pip_dist": spec.pip_dist,
            "remediation": remediation,
        }
        if extra_fields:
            row.update(extra_fields)
        rows.append(row)
    return rows


def is_loopback_daemon_url(url: str) -> bool:
    parts = urlsplit(url)
    host = (parts.hostname or "").strip().lower()
    return parts.scheme in ("http", "https") and host in _LOOPBACK_HOSTS


def autostart_allowed(env: Optional[Mapping[str, str]] = None, *, explicit_disable: bool = False) -> bool:
    """Whether zero-config ``awsh`` daemon auto-bootstrap is permitted."""
    if explicit_disable:
        return False
    environ = env if env is not None else os.environ
    if "PYTEST_CURRENT_TEST" in environ and environ.get("AITHER_FORCE_AUTOSTART_IN_TEST") != "1":
        return False
    if (environ.get("AITHER_HARNESS_NO_AUTOSTART") or "").strip().lower() in ("1", "true", "yes", "on"):
        return False
    if (environ.get("AITHER_HARNESS_AUTOSTART") or "1").strip().lower() in ("0", "false", "no", "off"):
        return False
    return True


def ensure_awsh_daemon(
    *,
    url: Optional[str] = None,
    dry_run: bool = False,
    status_only: bool = False,
    timeout_s: float = 8.0,
    env: Optional[Mapping[str, str]] = None,
    probe: Optional[Callable[[str], tuple[bool, str]]] = None,
    spawn: Optional[Callable[[list[str], Optional[Path]], tuple[bool, str]]] = None,
    wait_health: Optional[Callable[[str, float], tuple[bool, str]]] = None,
) -> dict[str, Any]:
    """Check or zero-config bootstrap the ``awsh`` multi-harness daemon (`:8362`).

    Guarantees ZERO side effects when ``dry_run=True`` or ``status_only=True``.
    Delegates process management to ``adk.up`` so there is one daemon lifecycle lane.
    """
    from adk import up as adk_up

    environ = env if env is not None else os.environ
    base = (url or environ.get("AITHER_HARNESS_URL", "") or AWSH_DAEMON_URL).rstrip("/")
    health_url = f"{base}/health"
    probe_fn = probe or (lambda u: adk_up.probe_http(u, timeout=1.2))

    ok, detail = probe_fn(health_url)
    if ok:
        return {
            "id": "awsh",
            "url": health_url,
            "base_url": base,
            "up": True,
            "action": "already-up",
            "detail": detail,
        }

    if status_only:
        return {
            "id": "awsh",
            "url": health_url,
            "base_url": base,
            "up": False,
            "action": "down",
            "detail": detail,
        }

    if not is_loopback_daemon_url(base):
        return {
            "id": "awsh",
            "url": health_url,
            "base_url": base,
            "up": False,
            "action": "external",
            "detail": f"refusing to auto-start non-loopback URL {base}",
        }

    parts = urlsplit(base)
    host = parts.hostname or AWSH_DAEMON_HOST
    port = parts.port or AWSH_DAEMON_PORT
    argv = [sys.executable, "-m", "adk.harnesses.daemon", "--host", host, "--port", str(port)]

    if dry_run:
        return {
            "id": "awsh",
            "url": health_url,
            "base_url": base,
            "up": False,
            "action": "would-start",
            "detail": " ".join(argv),
        }

    pid_name = "awsh-daemon.pid" if port == AWSH_DAEMON_PORT else f"awsh-daemon-{port}.pid"
    pid_path = adk_up._run_dir() / pid_name
    spawn_fn = spawn or adk_up._spawn_detached
    wait_fn = wait_health or (lambda u, t: adk_up._wait_health(u, timeout_s=t))

    spawned, spawn_detail = spawn_fn(argv, pid_path)
    if not spawned:
        return {
            "id": "awsh",
            "url": health_url,
            "base_url": base,
            "up": False,
            "action": "failed",
            "detail": spawn_detail,
        }

    up_now, wait_detail = wait_fn(health_url, timeout_s)
    return {
        "id": "awsh",
        "url": health_url,
        "base_url": base,
        "up": up_now,
        "action": "started" if up_now else "failed",
        "detail": wait_detail if up_now else f"{spawn_detail}; {wait_detail}",
    }


def apply_zero_config_llm_env(
    active_inference: Optional[Mapping[str, Any]],
    *,
    target_env: Optional[dict[str, str]] = None,
) -> dict[str, str]:
    """Populate in-process LLM env vars from a live local endpoint when unset.

    Eliminates hand-editing ``~/.aither/config.yaml`` while respecting any explicit
    user environment variables already set. Never touches disk.
    """
    applied: dict[str, str] = {}
    if not active_inference or not active_inference.get("live"):
        return applied

    env = target_env if target_env is not None else os.environ  # type: ignore[assignment]
    url = str(active_inference.get("url") or "").strip()
    model = str(active_inference.get("model") or "").strip()
    if not url:
        return applied

    if not env.get("AITHER_LOCAL_LLM_URL"):
        env["AITHER_LOCAL_LLM_URL"] = url
        applied["AITHER_LOCAL_LLM_URL"] = url
    if not env.get("AITHER_LLM_URL"):
        env["AITHER_LLM_URL"] = url
        applied["AITHER_LLM_URL"] = url
    if not env.get("AITHER_LLM_BACKEND"):
        env["AITHER_LLM_BACKEND"] = "openai"
        applied["AITHER_LLM_BACKEND"] = "openai"
    if model and model not in ("ready", "ollama-ready") and not env.get("AITHER_MODEL"):
        env["AITHER_MODEL"] = model
        applied["AITHER_MODEL"] = model
    return applied


def bootstrap_default_stack(
    *,
    profile: str = "standard",
    dry_run: bool = False,
    status_only: bool = False,
    no_daemons: bool = False,
    no_agents: bool = False,
    repo_root: Optional[Path] = None,
    hardware_fn: Callable[[], dict[str, Any]] = detect_hardware_summary,
    inference_probe_fn: Callable[[], list[dict[str, Any]]] = probe_inference_endpoints,
    daemon_probe_fn: Optional[Callable[[str], tuple[bool, str]]] = None,
    dist_version: Callable[[str], Optional[str]] = _default_dist_version,
    module_present: Callable[[str], bool] = _default_module_present,
    which: Callable[[str], Optional[str]] = shutil.which,
) -> dict[str, Any]:
    """Run zero-config stack discovery + idempotent bootstrap and build a full report.

    Guaranteed zero side effects when ``dry_run=True`` or ``status_only=True``.
    """
    from adk import up as adk_up

    stack_for_profile(profile)  # fail-fast on invalid profile name
    norm_profile = profile.strip().lower()

    hardware = hardware_fn()
    inference_rows = inference_probe_fn()
    active_inference = next((r for r in inference_rows if r.get("live")), None)

    if no_daemons:
        daemons: list[dict[str, Any]] = []
    else:
        ensure_kwargs: dict[str, Any] = {"dry_run": dry_run, "status_only": status_only}
        if daemon_probe_fn is not None:
            ensure_kwargs["probe"] = daemon_probe_fn
        daemons = adk_up.ensure_daemons(**ensure_kwargs)

    agents = (
        []
        if no_agents
        else adk_up.detect_and_wire_agents(
            dry_run=dry_run,
            status_only=status_only,
            repo_root=repo_root,
        )
    )
    harnesses = adk_up.detect_harnesses()

    bricks = probe_stack_bricks(
        profile=norm_profile,
        inference_rows=inference_rows,
        daemon_rows=daemons,
        dist_version=dist_version,
        module_present=module_present,
        which=which,
    )

    counts = {
        "live": sum(1 for b in bricks if b["badge"] == "LIVE"),
        "installed": sum(1 for b in bricks if b["badge"] == "INSTALLED"),
        "optional": sum(1 for b in bricks if b["badge"] == "OPTIONAL"),
        "total": len(bricks),
    }

    failed_daemons = [d["id"] for d in daemons if not d.get("optional") and d.get("action") == "failed"]
    agent_violations = [
        f"{a['agent']}:{','.join(a.get('violations') or [])}"
        for a in agents
        if a.get("action") == "wired" and a.get("doctor_exit", 0) != 0
    ]
    ok = not failed_daemons and not agent_violations

    from adk.copilot_workflows import CopilotWorkflowRuntime

    copilot_rt = CopilotWorkflowRuntime()
    copilot_resolved = copilot_rt.resolve(persist=False)
    copilot_summary = {
        "stack": copilot_resolved.stack,
        "fusion_engine": copilot_resolved.fusion_engine,
        "default_model": copilot_resolved.workflow.default_model,
        "active_workflow_id": copilot_resolved.workflow.id,
        "workflow_name": copilot_resolved.workflow.name,
        "tier": copilot_resolved.workflow.tier,
        "is_default": copilot_resolved.workflow.is_default,
        "lora_cartridge": copilot_resolved.workflow.lora_cartridge,
        "fusion_preset": copilot_resolved.workflow.fusion_preset,
        "fusion_mode": copilot_resolved.workflow.fusion_mode,
        "agents": list(copilot_resolved.workflow.agents),
    }

    next_steps: list[str] = []
    if active_inference is None:
        next_steps.append("awzeal start                    # boot local GGUF inference (zero YAML)")
    if which("awsh"):
        next_steps.append(
            "awsh                            # open Aither + OpenCopilot (Coding free default)"
        )
    else:
        next_steps.append(
            "awdk-shell                      # open built-in shell "
            "(or install awsh: uv tool install awsh-tui)"
        )
    next_steps.append("adk copilot workflows           # browse task-engineering workflow plugins")
    next_steps.append("awzeal launch claude            # wire Claude Code / Codex to local awzeal")

    return {
        "ok": ok,
        "mode": "status" if status_only else ("dry-run" if dry_run else "up"),
        "profile": norm_profile,
        "pillars": {name: eq for name, eq, _desc in FOUR_PILLARS},
        "copilot_runtime": copilot_summary,
        "hardware": hardware,
        "inference": inference_rows,
        "active_inference": active_inference,
        "daemons": daemons,
        "bricks": bricks,
        "counts": counts,
        "agents": agents,
        "harnesses_installed": [h["id"] for h in harnesses if h.get("installed")],
        "failed_daemons": failed_daemons,
        "agent_violations": agent_violations,
        "next_steps": next_steps,
    }


def render_readiness_table(report: Mapping[str, Any]) -> str:
    """Format a crisp, aligned readiness table (`[LIVE]` / `[INSTALLED]` / `[OPTIONAL]`)."""
    if report.get("mode") == "down":
        lines = ["awdk up --down:"]
        for d in report.get("daemons") or []:
            lines.append(f"  {str(d.get('id', '')):10s} {d.get('action')} (pid={d.get('pid')})")
        return "\n".join(lines)

    mode = str(report.get("mode") or "up")
    profile = str(report.get("profile") or "standard")
    hw = report.get("hardware") or {}
    vram = float(hw.get("vram_gb") or 0.0)
    gpu_str = (
        f"{vram:.1f} GB VRAM" + (f" ({hw['cuda_arch']})" if hw.get("cuda_arch") else "")
        if vram > 0
        else "CPU / unified memory"
    )
    ram_str = f" · {hw['ram_gb']:.1f} GB RAM" if hw.get("ram_gb") else ""

    active_inf = report.get("active_inference")
    if active_inf:
        model_note = f" ({active_inf['model']})" if active_inf.get("model") else ""
        inf_line = f"[LIVE]      {active_inf['url']}{model_note} — {active_inf.get('label', '')}"
    else:
        inf_line = "[OPTIONAL]  none serving on :8126/:8098/:8124/:8000/:11434  ->  awzeal start"

    lines = [
        f"awdk + awsh stack [{mode} · profile={profile}]",
        "  Pillars   : awsh = bash + AI · awdk = Python + AI · awnix = Linux + AI · AitherOS = Mac + RHEL",
        f"  Hardware  : {hw.get('arch', '?')} · {hw.get('os_family', '?')} · {gpu_str}{ram_str}",
        f"  Inference : {inf_line}",
    ]

    daemons = report.get("daemons") or []
    if daemons:
        d_parts = []
        for d in daemons:
            if d.get("optional") and not d.get("up"):
                continue
            state = "LIVE" if d.get("up") else str(d.get("action") or "down").upper()
            d_parts.append(f"{d['id']}:{state}")
        if d_parts:
            lines.append(f"  Daemons   : {' · '.join(d_parts)}")

    harnesses = report.get("harnesses_installed") or []
    if harnesses:
        lines.append(f"  Harnesses : {', '.join(harnesses)}")

    bricks = list(report.get("bricks") or [])
    id_width = max([len(str(b.get("id", ""))) for b in bricks] + [10])

    for tier in TIER_ORDER:
        tier_rows = [b for b in bricks if b.get("tier") == tier]
        if not tier_rows:
            continue
        lines.append("")
        lines.append(f"{TIER_LABELS[tier]}")
        for b in tier_rows:
            badge_tag = f"[{b['badge']}]".ljust(11)
            bid = str(b["id"]).ljust(id_width)
            detail = f"({b['detail']}) " if b.get("detail") else ""
            rem = f"  ->  {b['remediation']}" if b.get("remediation") else ""
            lines.append(f"  {badge_tag} {bid}  {detail}{b['role']}{rem}")

    counts = report.get("counts") or {}
    verdict = "READY" if report.get("ok") else "DEGRADED"
    lines.append("")
    lines.append(
        f"Summary: {verdict} — {counts.get('live', 0)} live, "
        f"{counts.get('installed', 0)} installed, {counts.get('optional', 0)} optional "
        f"(profile: {profile})"
    )
    return "\n".join(lines)


def _run_stdlib_awsh_fallback(argv: Sequence[str], active_inference: Optional[Mapping[str, Any]]) -> int:
    """Minimal zero-dependency ``bash + AI`` fallback when ``click``/``rich`` extra isn't installed."""
    query_tokens = [a for a in argv if not a.startswith("-")]
    if query_tokens:
        prompt = " ".join(query_tokens)
        if not active_inference or not active_inference.get("live"):
            print(
                "awsh: no live local inference endpoint detected. Start one with `awzeal start` "
                "or install the full Rich TUI via `pip install 'awdk[shell]'`.",
                file=sys.stderr,
            )
            return 1
        base = str(active_inference["url"]).rstrip("/")
        url = f"{base}/chat/completions" if base.endswith("/v1") else f"{base}/v1/chat/completions"
        body = json.dumps(
            {
                "model": active_inference.get("model") or "default",
                "messages": [{"role": "user", "content": prompt}],
                "stream": False,
            }
        ).encode("utf-8")
        req = urllib.request.Request(url, data=body, method="POST", headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=60.0) as resp:  # noqa: S310
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
            choice = ((data.get("choices") or [{}])[0].get("message") or {}).get("content", "")
            print(choice)
            return 0
        except (OSError, urllib.error.URLError, ValueError) as exc:
            print(f"awsh: local inference request failed: {exc}", file=sys.stderr)
            return 1

    print(f"awsh (bash + AI) — daemon ready at {AWSH_DAEMON_URL}")
    print("Tip: install full Rich TUI with `pip install 'awdk[shell]'`, or run `!cmd` / questions below.")
    while True:
        try:
            line = input("awsh> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
        if not line:
            continue
        if line in ("exit", "quit", ":q"):
            return 0
        if line.startswith("!"):
            subprocess.run(line[1:], shell=True, check=False)  # noqa: S602 — explicit user shell escape
            continue
        _run_stdlib_awsh_fallback([line], active_inference)


def launch_awsh_tui(
    argv: Optional[Sequence[str]] = None,
    *,
    active_inference: Optional[Mapping[str, Any]] = None,
) -> int:
    """Drop into the interactive ``awsh`` TUI (or clean stdlib fallback)."""
    apply_zero_config_llm_env(active_inference)
    args_list = list(argv or [])
    try:
        from adk.shell.cli import cli as shell_click_cli
    except ImportError:
        return _run_stdlib_awsh_fallback(args_list, active_inference)

    try:
        rv = shell_click_cli.main(args=args_list, prog_name="awsh", standalone_mode=False)
        return int(rv) if isinstance(rv, int) else 0
    except KeyboardInterrupt:
        print("\nGoodbye!")
        return 0
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 0


def cmd_stack_up(
    args: Any,
    *,
    launch_tui_fn: Callable[..., int] = launch_awsh_tui,
    stdin_isatty: Optional[Callable[[], bool]] = None,
) -> int:
    """CLI handler for zero-config ``awdk up`` / ``adk up``."""
    from adk import up as adk_up

    dry_run = bool(getattr(args, "dry_run", False))
    status_only = bool(getattr(args, "status", False))
    down = bool(getattr(args, "down", False))
    as_json = bool(getattr(args, "json_output", False) or getattr(args, "json", False))
    no_tui = bool(getattr(args, "no_tui", False))
    force_tui = bool(getattr(args, "tui", False))
    profile = str(getattr(args, "profile", None) or "standard")
    no_daemons = bool(getattr(args, "no_daemons", False))
    no_agents = bool(getattr(args, "no_agents", False))
    repo_raw = str(getattr(args, "repo", "") or "").strip()
    repo_root = Path(repo_raw) if repo_raw else None

    if down:
        stopped = adk_up.stop_daemons(dry_run=dry_run)
        rep: dict[str, Any] = {"ok": True, "mode": "down", "dry_run": dry_run, "daemons": stopped}
        if as_json:
            print(json.dumps(rep, indent=2))
        else:
            print(render_readiness_table(rep))
        return 0

    rep = bootstrap_default_stack(
        profile=profile,
        dry_run=dry_run,
        status_only=status_only,
        no_daemons=no_daemons,
        no_agents=no_agents,
        repo_root=repo_root,
    )

    if as_json:
        print(json.dumps(rep, indent=2))
    else:
        print(render_readiness_table(rep))

    if not rep.get("ok"):
        return 1

    if dry_run or status_only or as_json or no_tui:
        return 0

    apply_zero_config_llm_env(rep.get("active_inference"))
    tty_fn = stdin_isatty or (lambda: sys.stdin.isatty() and sys.stdout.isatty())
    if force_tui or tty_fn():
        return launch_tui_fn([], active_inference=rep.get("active_inference"))
    return 0


_AWSH_FAST_READONLY_FLAGS = frozenset({"-h", "--help", "--version", "--completions"})


def awsh_main(
    argv: Optional[Sequence[str]] = None,
    *,
    ensure_daemon_fn: Callable[..., dict[str, Any]] = ensure_awsh_daemon,
    probe_inference_fn: Callable[..., list[dict[str, Any]]] = probe_inference_endpoints,
    launch_tui_fn: Callable[..., int] = launch_awsh_tui,
) -> int:
    """Entry point for the ``awsh`` console script (`bash + AI`, zero-config bootstrap)."""
    raw_args = list(sys.argv[1:] if argv is None else argv)

    # Dedicated zero-side-effect stack/status inspection flags on `awsh` itself:
    if any(a in ("--stack", "--dry-run") for a in raw_args):
        ap = argparse.ArgumentParser(
            prog="awsh",
            description="awsh (bash + AI) — interactive shell & multi-harness session front door",
        )
        ap.add_argument("--stack", action="store_true", help="Print awdk + awsh brick stack readiness")
        ap.add_argument("--dry-run", action="store_true", help="Check readiness without starting daemons")
        ap.add_argument("--status", action="store_true", help="Read-only health probe")
        ap.add_argument("--json", dest="json_output", action="store_true", help="Emit JSON readiness report")
        ap.add_argument("--profile", choices=list(VALID_PROFILES), default="standard")
        ns = ap.parse_args(raw_args)
        ns.no_tui = True
        return cmd_stack_up(ns, launch_tui_fn=launch_tui_fn)

    no_autostart = "--no-auto-start" in raw_args
    workflow_override: Optional[str] = None
    forward_args: list[str] = []
    idx = 0
    while idx < len(raw_args):
        tok = raw_args[idx]
        if tok == "--no-auto-start":
            idx += 1
            continue
        if tok == "--workflow" and idx + 1 < len(raw_args):
            workflow_override = raw_args[idx + 1]
            idx += 2
            continue
        if tok.startswith("--workflow="):
            workflow_override = tok.split("=", 1)[1]
            idx += 1
            continue
        forward_args.append(tok)
        idx += 1

    if any(a in _AWSH_FAST_READONLY_FLAGS for a in forward_args):
        if any(a in ("-h", "--help") for a in forward_args):
            print("awsh — Aither + OpenCopilot (Coding free default, --workflow <id>, aither-fusion)\n")
        return launch_tui_fn(forward_args, active_inference=None)

    from adk.copilot_workflows import (
        CopilotWorkflowRuntime,
        WorkflowEntitlementError,
        WorkflowNotFoundError,
    )

    try:
        wf_rt = CopilotWorkflowRuntime().resolve(workflow_override, persist=False)
    except (WorkflowNotFoundError, WorkflowEntitlementError) as exc:
        print(f"[awsh] {exc}", file=sys.stderr)
        return 2
    for env_k, env_v in wf_rt.to_env().items():
        os.environ[env_k] = env_v

    # Zero-config auto-bootstrap of :8362 if not running yet
    if autostart_allowed(explicit_disable=no_autostart):
        daemon_state = ensure_daemon_fn(dry_run=False, status_only=False)
        if daemon_state.get("action") == "started":
            print(f"[awsh] started session daemon on {daemon_state['base_url']}", file=sys.stderr)

    inf_rows = probe_inference_fn()
    active_inf = next((r for r in inf_rows if r.get("live")), None)
    return launch_tui_fn(forward_args, active_inference=active_inf)


if __name__ == "__main__":
    raise SystemExit(awsh_main())
