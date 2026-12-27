"""adk doctor -- system health checks for ADK environments."""

from __future__ import annotations

import json
import logging
import os
import platform
import re
import shutil
import subprocess
import sys
from pathlib import Path

logger = logging.getLogger("adk.doctor")

# ANSI helpers (re-used from setup_cli pattern)
_COLOR = hasattr(sys.stdout, "isatty") and sys.stdout.isatty() and not os.getenv("NO_COLOR")


def _c(code: str, t: str) -> str:
    return f"\033[{code}m{t}\033[0m" if _COLOR else t


def _ok(msg: str) -> None:
    print(f"  [{'OK' if not _COLOR else _c('92', 'OK')}] {msg}")


def _warn(msg: str) -> None:
    print(f"  [{'!!' if not _COLOR else _c('93', '!!')}] {msg}")


def _fail(msg: str) -> None:
    print(f"  [{'--' if not _COLOR else _c('91', '--')}] {msg}")


def _run(cmd: list[str], timeout: int = 10) -> str | None:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.stdout.strip() if r.returncode == 0 else None
    except Exception:
        return None


def check_python() -> bool:
    v = sys.version_info
    ok = v >= (3, 10)
    label = f"Python {v.major}.{v.minor}.{v.micro}"
    if ok:
        _ok(label)
    else:
        _fail(f"{label} (requires >= 3.10)")
    return ok


def check_llamacpp() -> tuple[bool, list[str]]:
    """A local llama-server (AITHER_LLAMACPP_URL, default :8200 — never the agent's :8080)."""
    import urllib.error
    import urllib.request

    # Default :8200 (where `adk setup llamacpp` starts llama-server), NOT :8080,
    # which is the ADK agent server's own default port. Validate the OpenAI
    # /v1/models `data` list so a non-LLM service (e.g. media-forge) on :8200 is
    # not misclassified as llama.cpp.
    base = (os.environ.get("AITHER_LLAMACPP_URL") or "http://127.0.0.1:8200").rstrip("/")
    if base.endswith("/v1"):
        base = base[: -len("/v1")]
    try:
        req = urllib.request.Request(f"{base}/v1/models")
        with urllib.request.urlopen(req, timeout=2) as resp:
            data = json.loads(resp.read())
            raw_models = data.get("data") if isinstance(data, dict) else None
            if not isinstance(raw_models, list):
                _warn(
                    f"llama.cpp: {base} responded but is not an OpenAI /v1/models server "
                    "(set AITHER_LLAMACPP_URL if llama-server uses another port)"
                )
                return False, []
            models = [m.get("id", "") for m in raw_models if isinstance(m, dict) and m.get("id")]
            _ok(f"llama.cpp: {len(models)} model(s) served at {base}")
            for m in models[:8]:
                print(f"         - {m}")
            return True, models
    except (urllib.error.URLError, OSError, ValueError):
        _warn(f"llama.cpp: no llama-server answering at {base} (optional)")
        return False, []


def _embed_lane_port() -> int:
    """The active space's local embedder port (8229 code-embed, 8209 nomic)."""
    try:
        from adk.embeddings import embed_lane_port

        return embed_lane_port()
    except Exception:  # noqa: BLE001 -- an unknown space still gets the nomic probe
        return 8209


def check_vllm() -> tuple[bool, list[str]]:
    import urllib.request

    # :8200 is probed separately by check_llamacpp (and may host media-forge on AitherOS fleets).
    ports = [8000, 8201, 8202, 8203, 8209]
    # The embed lane this install actually uses (`adk models use aither-code-embed`
    # serves :8229); probing only :8209 left the code-embed lane invisible.
    if _embed_lane_port() not in ports:
        ports.append(_embed_lane_port())

    # Add user-configured ports
    extra = os.environ.get("AITHER_VLLM_PORTS", "")
    if extra:
        for p_str in extra.split(","):
            p_str = p_str.strip()
            if p_str.isdigit() and int(p_str) not in ports:
                ports.append(int(p_str))
    for env_key in ("ADK_VLLM_PORT_PRIMARY", "ADK_VLLM_PORT_REASONING"):
        p_str = os.environ.get(env_key, "").strip()
        if p_str.isdigit() and int(p_str) not in ports:
            ports.append(int(p_str))

    found = []
    for port in ports:
        try:
            req = urllib.request.Request(f"http://127.0.0.1:{port}/v1/models")
            with urllib.request.urlopen(req, timeout=2) as resp:
                data = json.loads(resp.read())
                models = [m["id"] for m in data.get("data", [])]
                found.extend(models)
                _ok(f"vLLM :{port}: {', '.join(models) or 'ready'}")
        except Exception:
            pass

    if not found:
        _fail("vLLM: no instances found on ports 8000, 8201-8203, "
              + ", ".join(str(p) for p in ports[4:]))
    return bool(found), found


def check_dgx() -> tuple[bool, list[str]]:
    """Check explicitly configured DGX Spark / remote vLLM endpoints.

    Never scans unsolicited LAN IPs or mDNS hostnames unless ``AITHER_DGX_URL``
    or ``AITHER_DGX_HOSTS`` is explicitly configured.
    """
    import urllib.request

    dgx_url = os.environ.get("AITHER_DGX_URL", "").strip()
    found = []

    # Check explicit URL
    if dgx_url:
        base = dgx_url.rstrip("/")
        if not base.endswith("/v1"):
            base = f"{base}/v1"
        try:
            req = urllib.request.Request(f"{base}/models")
            with urllib.request.urlopen(req, timeout=3) as resp:
                data = json.loads(resp.read())
                models = [m["id"] for m in data.get("data", [])]
                found.extend(models)
                _ok(f"DGX/Remote: {dgx_url} — {', '.join(models) or 'ready'}")
                return True, found
        except Exception:
            _warn(f"DGX/Remote: {dgx_url} — unreachable")
            return False, []

    # Check opt-in host list (AITHER_DGX_HOSTS=host1,host2)
    raw_hosts = os.environ.get("AITHER_DGX_HOSTS", "").strip()
    if raw_hosts:
        for host in (h.strip() for h in raw_hosts.split(",") if h.strip()):
            for port in dict.fromkeys((8000, 8120, 8209, _embed_lane_port())):
                try:
                    req = urllib.request.Request(f"http://{host}:{port}/v1/models")
                    with urllib.request.urlopen(req, timeout=2) as resp:
                        data = json.loads(resp.read())
                        models = [m["id"] for m in data.get("data", [])]
                        if models:
                            found.extend(models)
                            _ok(f"DGX/Remote: {host}:{port} — {', '.join(models)}")
                            return True, found
                except Exception as exc:
                    logger.debug("DGX/Remote probe %s:%s failed: %s", host, port, exc)
        _warn(f"DGX/Remote: configured hosts ({raw_hosts}) unreachable")
        return False, []

    # Not configured and not found. This is a perfectly normal state, but it
    # must still SAY so: run_doctor counts checks, and a check that returns
    # falsy while printing nothing is invisible.
    _warn(
        "DGX/Remote: none configured "
        "(set AITHER_DGX_URL or AITHER_DGX_HOSTS if you have one)"
    )
    return False, []


def check_cloud_keys() -> bool:
    """Check for cloud API keys (Anthropic, OpenAI, DeepSeek)."""
    keys_found = []
    for name, env in [("Anthropic", "ANTHROPIC_API_KEY"), ("OpenAI", "OPENAI_API_KEY"),
                      ("DeepSeek", "DEEPSEEK_API_KEY")]:
        if (os.environ.get(env) or "").strip():
            keys_found.append(name)

    # Also check saved config & BYOK provider_keys.json
    cloud_mode = (os.environ.get("AITHER_CLOUD_MODE") or "").strip().lower()
    try:
        config_path = Path.home() / ".aither" / "config.json"
        if config_path.exists():
            saved = json.loads(config_path.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                if saved.get("reasoning_backend"):
                    keys_found.append(f"reasoning:{saved['reasoning_backend']}")
                if not cloud_mode and saved.get("cloud_mode"):
                    cloud_mode = str(saved["cloud_mode"]).strip().lower()
    except Exception as exc:
        logger.debug("Failed to read %s: %s", config_path, exc)
    try:
        pk_path = Path.home() / ".aither" / "provider_keys.json"
        if pk_path.is_file():
            pk_data = json.loads(pk_path.read_text(encoding="utf-8"))
            if isinstance(pk_data, dict):
                for prov, label in (
                    ("anthropic", "Anthropic"),
                    ("openai", "OpenAI"),
                    ("deepseek", "DeepSeek"),
                ):
                    val = pk_data.get(prov)
                    if isinstance(val, str) and val.strip() and label not in keys_found:
                        keys_found.append(label)
    except Exception:
        pass

    if keys_found:
        allow_paid = (os.environ.get("ADK_ALLOW_PAID_CLOUD") or "").strip().lower() in (
            "1", "true", "yes", "on",
        )
        if not allow_paid and cloud_mode not in ("cloud_first", "cloud_only"):
            msg = f"Cloud APIs: {', '.join(keys_found)} gated — set ADK_ALLOW_PAID_CLOUD=1"
            if len(msg) > 72:
                msg = f"Cloud APIs: gated — set ADK_ALLOW_PAID_CLOUD=1 ({', '.join(keys_found)})"
            _fail(msg)
            return False
        _ok(f"Cloud APIs: {', '.join(keys_found)}")
        return True
    # Same rule as check_dgx: a counted check must be visible. Silent absence
    # is what made the summary unreconcilable with the screen.
    _warn("Cloud APIs: no keys set (ANTHROPIC_API_KEY / OPENAI_API_KEY / DEEPSEEK_API_KEY)")
    return False


def check_docker() -> bool:
    docker = shutil.which("docker")
    podman = shutil.which("podman")
    if not docker and not podman:
        _fail("Docker/Podman: neither docker nor podman is installed")
        return False

    if docker:
        version = _run(["docker", "info", "--format", "{{.ServerVersion}}"])
        if version:
            gpu_runtime = _run(["docker", "info", "--format", "{{.Runtimes}}"])
            has_gpu = gpu_runtime and "nvidia" in gpu_runtime.lower() if gpu_runtime else False
            gpu_label = " + NVIDIA GPU runtime" if has_gpu else ""
            _ok(f"Docker: {version}{gpu_label}")
            return True

    if podman:
        podman_ver = _run(["podman", "info", "--format", "{{.Version.Version}}"]) or _run(
            ["podman", "--version"]
        )
        if podman_ver:
            _ok(f"Container runtime: Podman ({podman_ver})")
            return True
        _warn("Podman: installed but runtime not responding")
        return False

    _warn("Docker: installed but daemon not running")
    return False


def check_gpu() -> bool:
    from adk.setup_cli import detect_gpu

    gpu = detect_gpu()
    if gpu.vendor == "none":
        _warn("GPU: none detected (CPU inference mode — local Bonsai models supported)")
        return True

    vram = gpu.vram_mb / 1024 if gpu.vram_mb else 0
    extra = ""
    if gpu.cuda_version:
        extra = f", CUDA {gpu.cuda_version}"
    _ok(f"GPU: {gpu.name} ({vram:.0f}GB{extra})")
    return True


def check_api_key() -> bool:
    key = os.environ.get("AITHER_API_KEY", "")
    if not key:
        saved = {}
        config_path = Path.home() / ".aither" / "config.json"
        if config_path.exists():
            try:
                saved = json.loads(config_path.read_text())
            except Exception:
                pass
        key = saved.get("api_key", "")

    if not key:
        _warn("API Key: not set (local-only mode)")
        return False

    # Try to validate against gateway
    import urllib.request
    import urllib.error

    try:
        gw_base = (os.environ.get("AITHER_GATEWAY_URL") or "https://api.aitherium.com").rstrip("/")
        req = urllib.request.Request(
            f"{gw_base}/v1/auth/me",
            headers={"Authorization": f"Bearer {key}"},
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read())
            email = data.get("email", "authenticated")
            _ok(f"API Key: valid ({email})")
            return True
    except urllib.error.HTTPError as e:
        if e.code == 401:
            _fail("API Key: invalid or expired")
        else:
            _warn(f"API Key: set but gateway returned HTTP {e.code}")
        return False
    except Exception:
        _warn("API Key: set but gateway unreachable")
        return False


def check_disk() -> bool:
    aither_dir = Path.home() / ".aither"
    aither_size = 0
    if aither_dir.exists():
        try:
            count = 0
            for f in aither_dir.rglob("*"):
                if f.is_file():
                    try:
                        aither_size += f.stat().st_size
                    except OSError:
                        pass
                count += 1
                if count > 5000:
                    break  # Enough for an estimate
        except Exception:
            pass

    hf_cache = Path.home() / ".cache" / "huggingface"
    hf_size = 0
    if hf_cache.exists():
        try:
            # Just count top-level to avoid slow traversal
            hf_size = sum(
                f.stat().st_size
                for f in hf_cache.iterdir()
                if f.is_file()
            )
        except Exception:
            pass

    def _human(b: int) -> str:
        for u in ("B", "KB", "MB", "GB"):
            if b < 1024:
                return f"{b:.1f}{u}"
            b /= 1024
        return f"{b:.1f}TB"

    _ok(f"Disk: ~/.aither = {_human(aither_size)}, HF cache = {_human(hf_size)}")
    return True


def check_version() -> bool:
    from adk import __version__

    _ok(f"ADK version: {__version__}")

    # Check PyPI for latest
    import urllib.request

    try:
        req = urllib.request.Request("https://pypi.org/pypi/awdk/json")
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read())
            latest = data.get("info", {}).get("version", "")
            if latest and latest != __version__:
                _warn(f"Update available: {latest} (you have {__version__})")
                print(f"         pip install --upgrade awdk")
            elif latest:
                _ok("Up to date")
    except Exception:
        pass  # Offline is fine

    return True


def check_packs() -> bool:
    """Check installed tool packs and their health across ~/.aitheros/packs and ~/.aither/packs."""
    candidate_dirs: list[Path] = []
    env_dir = (os.environ.get("AITHER_PACKS_DIR") or "").strip()
    if env_dir:
        candidate_dirs.append(Path(env_dir).expanduser())
    candidate_dirs.append(Path.home() / ".aitheros" / "packs")
    candidate_dirs.append(Path.home() / ".aither" / "packs")

    seen_dirs: set[Path] = set()
    existing_dirs: list[Path] = []
    for d in candidate_dirs:
        try:
            resolved = d.resolve()
        except OSError:
            resolved = d
        if resolved not in seen_dirs and d.is_dir():
            seen_dirs.add(resolved)
            existing_dirs.append(d)

    if not existing_dirs:
        _ok("Packs: none installed (directory does not exist)")
        return True

    manifest_names = (
        ".toolpack.yaml",
        "pack.yaml",
        "pack.aither.yaml",
        "brain_pack.yaml",
        "agent.yaml",
    )
    installed: list[str] = []
    broken: list[str] = []
    seen_packs: set[str] = set()
    for packs_dir in existing_dirs:
        for child in sorted(packs_dir.iterdir()):
            if not child.is_dir() or child.name in seen_packs:
                continue
            seen_packs.add(child.name)
            manifest_path = next((child / m for m in manifest_names if (child / m).exists()), None)
            if manifest_path is None:
                broken.append(child.name)
                continue
            # Verify YAML parses
            try:
                import yaml
                with open(manifest_path, "r", encoding="utf-8") as f:
                    yaml.safe_load(f)
                installed.append(child.name)
            except ImportError:
                # yaml not available, file exists so count it
                installed.append(child.name)
            except Exception:
                broken.append(child.name)

    # Check entitlement cache for licensed status
    licensed_packs: set[str] = set()
    for ent_path in (
        Path.home() / ".aitheros" / "entitlement.json",
        Path.home() / ".aither" / "entitlement.json",
    ):
        try:
            if ent_path.exists():
                ent_data = json.loads(ent_path.read_text(encoding="utf-8"))
                licensed_packs.update(ent_data.get("licensed_packs", []))
        except Exception as exc:
            logger.debug("Failed to read %s: %s", ent_path, exc)
    licensed_count = len(licensed_packs & set(installed))
    unlicensed_count = len(installed) - licensed_count

    if broken:
        for b in broken:
            _fail(f"Packs: {b} — missing or invalid pack manifest")

    if installed:
        parts = [f"{len(installed)} installed"]
        if licensed_count:
            parts.append(f"{licensed_count} licensed")
        if unlicensed_count:
            parts.append(f"{unlicensed_count} unlicensed")
        _ok(f"Packs: {', '.join(parts)}")
        for name in installed[:10]:
            suffix = " (licensed)" if name in licensed_packs else ""
            print(f"         - {name}{suffix}")
        if len(installed) > 10:
            print(f"         ... and {len(installed) - 10} more")
    elif not broken:
        _ok("Packs: none installed")

    return not broken


#: The checks `cmd_doctor` counts, as (label, callable).
#:
def check_graph_memory_sync() -> bool:
    """Graph-memory dataplane sync: off (local only), or the last outcome."""
    from adk.graph_memory import fleet_sync_config, fleet_sync_status_path

    cfg = fleet_sync_config()
    if not cfg["enabled"]:
        _ok(f"Graph sync: off, local only ({cfg['reason']})")
        return True
    target = cfg["qdrant_url"] or cfg["url"]
    try:
        st = json.loads(fleet_sync_status_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        _ok(f"Graph sync: -> {target} (no sync attempted yet)")
        return True
    if st.get("target") != target:
        _ok(f"Graph sync: -> {target} (no sync to this target yet)")
        return True
    failed = int(st.get("failed", 0) or 0)
    if failed:
        err = st.get("error") or "no detail"
        _fail(f"Graph sync: last push to {target}: {failed} failed, "
              f"{st.get('pending', '?')} pending ({err})")
        return False
    _ok(f"Graph sync: -> {target} (last push ok, {st.get('pushed', 0)} nodes)")
    return True


def check_autostart() -> bool:
    """`adk up` installed a logon entry: is it still there? Read from the OS."""
    from adk import agent_daemon as daemon

    st = daemon.read_status()
    if not st or not (st.get("autostart") or st.get("autostart_state")):
        _ok("Autostart: not used (no `adk up` agent with a logon entry)")
        return True
    real = daemon.autostart_state()
    if real["state"] == "present":
        _ok(f"Autostart: {real['entry']}")
        return True
    if real["state"] == "other-home":
        _fail(f"Autostart: MISSING -- the logon entry belongs to another agent home "
              f"({real.get('owner')}); this agent will not start at logon")
        return False
    _fail("Autostart: MISSING -- the agent will not start at logon; run `adk up` to "
          "reinstall it")
    return False


#: Module-level on purpose: the summary prints "<passed>/<len(DOCTOR_CHECKS)>",
#: so a check that returns falsy WITHOUT printing anything is arithmetic the
#: user cannot reconcile with the screen — measured 2026-08-07 as "8/11 checks
#: passed" above 10 visible lines, with two of the three failures invisible.
#: tests/test_doctor_summary_reconciles.py iterates THIS list and asserts each
#: entry says something; keeping it inline in cmd_doctor let the test drift.
def check_brain() -> bool:
    """Ask the router which backend it would use, then health-check that one.

    The per-backend checks below each probe one way of getting a brain; a
    newcomer with exactly one working brain used to see the other four or five
    as failures ("7 checks failing") and go fix things that did not need it.
    This check answers the question they actually have: does a brain answer?
    """
    import asyncio

    async def _probe():
        from adk.config import Config
        from adk.llm import LLMRouter
        router = LLMRouter(config=Config.from_env())
        provider = await router.get_provider()
        ok = await provider.health_check()
        name = router.provider_name or type(provider).__name__
        where = getattr(provider, "base_url", "") or ""
        label = f"{name} {where}".strip()
        auth_err = ""
        # P2-1: a remote/hosted endpoint (e.g. mcp.aitherium.com/v1) can answer 200 on
        # GET /v1/models while returning 401 on POST /v1/chat/completions when no bearer
        # token is configured. Verify chat auth on non-loopback endpoints before reporting [OK].
        if ok and where and not any(
            h in where.lower() for h in ("127.0.0.1", "localhost", "[::1]", "0.0.0.0")
        ):
            try:
                import httpx

                from adk._tls import ssl_context
                base = where.rstrip("/")
                chat_url = (
                    f"{base}/chat/completions"
                    if base.endswith("/v1")
                    else f"{base}/v1/chat/completions"
                )
                headers = {"Content-Type": "application/json"}
                api_key = getattr(provider, "api_key", "") or ""
                if api_key:
                    headers["Authorization"] = f"Bearer {api_key}"
                probe_model = getattr(provider, "default_model", "") or "default"
                async with httpx.AsyncClient(verify=ssl_context(True), timeout=5.0) as client:
                    resp = await client.post(
                        chat_url,
                        headers=headers,
                        json={
                            "model": probe_model,
                            "messages": [{"role": "user", "content": "hi"}],
                            "max_tokens": 1,
                        },
                    )
                    if resp.status_code in (401, 403):
                        ok = False
                        auth_err = (
                            f"HTTP {resp.status_code} (authentication required — "
                            "run `adk login` or start a local model with `adk bonsai-local`)"
                        )
            except Exception as _probe_exc:  # noqa: BLE001 -- health_check already succeeded
                logger.debug("doctor brain auth probe skipped: %s", _probe_exc)
        return ok, label, auth_err

    def _run():
        return asyncio.run(asyncio.wait_for(_probe(), 20))

    try:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            ok, label, auth_err = _run()  # normal CLI path: no loop running
        else:  # called from async code: asyncio.run would refuse here
            import concurrent.futures
            with concurrent.futures.ThreadPoolExecutor(1) as pool:
                ok, label, auth_err = pool.submit(_run).result()
    except Exception as e:  # noqa: BLE001 -- unreachable is the answer, not a crash
        if "ADK_ALLOW_PAID_CLOUD=1" in str(e):
            _fail(
                "Brain: no backend answers "
                "(cloud key gated — set ADK_ALLOW_PAID_CLOUD=1)"
            )
        else:
            _fail(f"Brain: no backend answers ({type(e).__name__}: {e})")
        return False
    if ok:
        _ok(f"Brain: {label} answers")
        return True
    if auth_err:
        _fail(f"Brain: {label} returned {auth_err}")
    else:
        _fail(f"Brain: {label} did not pass its health check")
    return False


#: Checks that are each one way of getting a brain. When the Brain check
#: passes they are alternatives, not failures, and are reported as such.
BRAIN_ALTERNATIVES = frozenset(
    {"Docker", "llama.cpp", "vLLM", "DGX/Remote", "API Key", "Cloud APIs"})


DOCTOR_CHECKS: list[tuple[str, object]] = [
    ("Brain", check_brain),
    ("Python", check_python),
    ("Version", check_version),
    ("GPU", check_gpu),
    ("Docker", check_docker),
    ("llama.cpp", lambda: check_llamacpp()[0]),
    ("vLLM", lambda: check_vllm()[0]),
    ("DGX/Remote", lambda: check_dgx()[0]),
    ("API Key", check_api_key),
    ("Cloud APIs", check_cloud_keys),
    ("Disk", check_disk),
    ("Packs", check_packs),
    ("Graph sync", check_graph_memory_sync),
    ("Autostart", check_autostart),
]


#: The command that starts fixing each check, keyed by DOCTOR_CHECKS label.
#: A count on screen is always paired with one of these (see adk._attention).
DOCTOR_REMEDIES: dict[str, str] = {
    "Python": "install Python >= 3.10, then reinstall awdk",
    "Brain": "run `adk setup`, then `adk backend test`",
    "Version": "run `pip install --upgrade awdk`",
    "GPU": "run `adk setup` (it picks a CPU or cloud backend)",
    "Docker": "install Docker or Podman and start its daemon",
    "llama.cpp": "run `adk setup`",
    "vLLM": "run `adk setup`",
    "DGX/Remote": "set AITHER_DGX_URL or AITHER_DGX_HOSTS (skip if you have no remote GPU)",
    "API Key": "run `adk login`",
    "Cloud APIs": (
        "set API key + ADK_ALLOW_PAID_CLOUD=1 or run `adk setup --mode cloud`"
    ),
    "Disk": "free space under ~/.aither",
    "Packs": "run `adk pack remove <name>`, then reinstall it",
    "Graph sync": "check the sync target is reachable, then run `adk doctor`",
    "Autostart": "run `adk up`",
}
_GENERIC_REMEDY = "run `adk setup`"
_ERROR_REMEDY = "run `adk-bug` to report it"

_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_TAG = re.compile(r"^\s*\[(OK|!!|--)\]\s*")


def _run_check(name: str, fn) -> dict:
    """Run one check with its output captured; return the result for ranking.

    Returns:
        ``{"name", "passed", "severity", "summary", "output", "remedy"}`` --
        severity 2 = a ``[--]`` line or an exception, 1 = ``[!!]``, 0 = neither.
    """
    import contextlib
    import io

    buf = io.StringIO()
    errored = False
    with contextlib.redirect_stdout(buf):
        try:
            passed = bool(fn())
        except Exception as e:  # noqa: BLE001 -- one broken check must not hide the rest
            _fail(f"{name}: error ({e})")
            passed, errored = False, True
    output = buf.getvalue()
    severity, summary = 0, ""
    for raw in output.splitlines():
        line = _ANSI.sub("", raw)
        m = _TAG.match(line)
        if not m:
            continue
        rank = {"--": 2, "!!": 1}.get(m.group(1), 0)
        if rank > severity or (not summary and rank == severity):
            severity, summary = rank, line[m.end():].strip()
    if not passed and not summary:
        summary = f"{name}: failed"
    if errored:
        remedy = _ERROR_REMEDY
    elif name == "Docker" and "daemon not running" in summary:
        remedy = "start the Docker daemon"
    elif name in ("Brain", "Cloud APIs") and "ADK_ALLOW_PAID_CLOUD=1" in summary:
        remedy = "export ADK_ALLOW_PAID_CLOUD=1 or run `adk setup --mode cloud`"
    else:
        remedy = DOCTOR_REMEDIES.get(name, _GENERIC_REMEDY)
    return {"name": name, "passed": passed, "warned": bool(passed and severity == 1),
            "severity": severity if not passed else (1 if severity == 1 else 0),
            "summary": summary, "output": output, "remedy": remedy}


def render_doctor(results: list[dict], version: str, show_all: bool = False) -> list[str]:
    """Human doctor screen: Next first, failing checks ranked and capped at five.

    Counts clean passes, warnings, and failures separately so checks that emit
    ``[!!]`` warnings are never folded into a deceptive ``N/N passed`` headline.
    """
    from adk import _attention as att

    total = len(results)
    failing = sorted((r for r in results if not r["passed"]),
                     key=lambda r: -r["severity"])  # stable: DOCTOR_CHECKS order
    warned = [r for r in results if r["passed"] and (r.get("warned") or r.get("severity") == 1)]
    clean_passed = [r["name"] for r in results if r["passed"] and r not in warned]
    passed = [r["name"] for r in results if r["passed"]]
    out: list[str] = []
    if failing:
        top = failing[0]
        out.append(att.next_line(top["remedy"], top["summary"]))
    elif warned:
        out.append(att.fit(f"{len(clean_passed)} passed, {len(warned)} warning(s), 0 failed."))
    else:
        out.append(att.fit(f"Nothing needs you — {total}/{total} checks passed."))
    if warned:
        out.append(att.fit(
            f"ADK Doctor v{version}: {len(clean_passed)}/{total} checks passed ({len(warned)} warned, {len(failing)} failed)"
        ))
    else:
        out.append(att.fit(f"ADK Doctor v{version}: {len(passed)}/{total} checks passed"))
    if failing:
        out.append("")
        steps = [(r["summary"], r["remedy"]) for r in failing]
        out.extend(att.numbered(steps, show_all=show_all, more_cmd="adk doctor --all"))
    if passed:
        out.append("")
        out.append(att.names_line("Passed", passed, show_all=show_all,
                                  more_cmd="adk doctor --all"))
    if show_all:
        out.append("")
        out.append("Full output:")
        for r in results:
            out.extend(_ANSI.sub("", ln).rstrip() for ln in r["output"].splitlines())
    if failing:
        out.append("")
        noun = "check failing" if len(failing) == 1 else "checks failing"
        out.append(att.count_line(len(failing), noun, f"start with: {failing[0]['remedy']}"))
    return out


def mark_brain_alternatives(results: list[dict]) -> list[dict]:
    """When a brain answers, the other ways of getting one stop counting as failing."""
    brain = next((r for r in results if r["name"] == "Brain"), None)
    if not brain or not brain["passed"]:
        return results
    for r in results:
        if r["name"] in BRAIN_ALTERNATIVES and not r["passed"]:
            r["passed"], r["severity"] = True, 0
            r["summary"] = f"{r['name']}: not needed (a brain already answers)"
    return results


def cmd_doctor(_args=None) -> int:
    """Run all health checks; print the next action first (``--all`` = everything)."""
    from adk import __version__

    show_all = bool(getattr(_args, "all", False))
    results = mark_brain_alternatives(
        [_run_check(name, fn) for name, fn in DOCTOR_CHECKS])
    for line in render_doctor(results, __version__, show_all=show_all):
        print(line)
    has_hard_failure = any(
        (not r["passed"]) and (r["severity"] >= 2 or r["name"] in ("Brain", "Python"))
        for r in results
    )
    return 1 if has_hard_failure else 0
