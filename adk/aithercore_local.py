"""Turnkey local AitherCore bootstrapper for `adk` & `awsh`.

Pulls the public zero-PyTorch `ghcr.io/aitherium/aithercore` container (`:latest`
for NVIDIA CUDA `sm_75..sm_120`, `:cpu` for CPU-only), auto-selects the optimal
AitherCore dense tier (`3b` / `8b` / `14b` Mixed) from local VRAM, verifies
`/health` + a live OpenAI completion, persists `~/.aither/config.json` and
`~/.aither/awsh-llm-resolved.env`, and optionally launches `awsh` directly
against the running model.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional

GHCR_IMAGE_CUDA = "ghcr.io/aitherium/aithercore:latest"
GHCR_IMAGE_CPU = "ghcr.io/aitherium/aithercore:cpu"
DEFAULT_PORT = 8000
DEFAULT_VOLUME = "aithercore-models"
DEFAULT_CARTRIDGE_DIR = Path.home() / ".local" / "share" / "awnix" / "models" / "aithercore"

# Canonical mapping from adk packs/bundles -> signed FP16 LoRA cartridges
PACK_TO_CARTRIDGE: Dict[str, str] = {
    "dev-bundle": "coding",
    "demiurge-pack": "coding",
    "hydra-pack": "coding",
    "claude-code-pack": "coding",
    "code-tools": "coding",
    "codegraph": "coding",
    "prospector": "coding",
    "headroom": "coding",
    "athena-pack": "engineering",
    "knights-pack": "engineering",
    "infrastructure-tools": "engineering",
    "creative-bundle": "multimedia",
    "iris-pack": "multimedia",
    "saga-pack": "multimedia",
    "media-forge": "multimedia",
    "edge-voice": "multimedia",
    "creative-tools": "multimedia",
    "roboflow": "multimedia",
    "business-bundle": "business-ops",
    "prospero-pack": "business-ops",
    "analyst-pack": "business-ops",
    "hera-pack": "business-ops",
    "hermes-pack": "business-ops",
    "lyra-wiki": "business-ops",
    "commerce-tools": "business-ops",
    "communication-tools": "business-ops",
    "automation-tools": "business-ops",
    "hearth-pack": "homeos",
    "personal-bundle": "homeos",
    "brain-pack": "homeos",
    "home-automation": "homeos",
    "core-bundle": "aitheros",
    "awsh-pack": "aitheros",
    "browser-pack": "aitheros",
    "search-pack": "aitheros",
    "mesh-bundle": "uprizeos",
    "spatial-pack": "uprizeos",
    "fleet-ops": "uprizeos",
}

CARTRIDGE_CATALOG: Dict[str, Dict[str, Any]] = {
    "coding": {
        "alias": "aithercore/coding",
        "gguf_14b": "AitherCore-14B-Coding-LoRA.gguf",
        "gguf_8b": "AitherCore-8B-Coding-LoRA.gguf",
        "bundles": ["dev-bundle"],
        "summary": "Coding, codegraph/prospector/headroom, concurrent-safe awgit, adversarial verification",
    },
    "engineering": {
        "alias": "aithercore/engineering",
        "gguf_14b": "AitherCore-14B-Engineering-LoRA.gguf",
        "gguf_8b": "AitherCore-8B-Engineering-LoRA.gguf",
        "bundles": ["athena-pack", "knights-pack"],
        "summary": "Infra, AitherMesh, AitherZero, security (awwall/secretguard), GPU/quantization",
    },
    "multimedia": {
        "alias": "aithercore/multimedia",
        "gguf_14b": "AitherCore-14B-Multimedia-LoRA.gguf",
        "gguf_8b": "AitherCore-8B-Multimedia-LoRA.gguf",
        "bundles": ["creative-bundle"],
        "summary": "Iris, Saga, Media-Forge, Blender Cycles OPTIX, Character Forge, awvision/awvoice/xy-charts",
    },
    "business-ops": {
        "alias": "aithercore/business-ops",
        "gguf_14b": "AitherCore-14B-BusinessOps-LoRA.gguf",
        "gguf_8b": "AitherCore-8B-BusinessOps-LoRA.gguf",
        "bundles": ["business-bundle"],
        "summary": "Sovereign aither-mail, SalesCompel CRM, Decision Cards, awrise, awbrain, awdelphi",
    },
    "homeos": {
        "alias": "aithercore/homeos",
        "gguf_14b": "AitherCore-14B-HomeOS-LoRA.gguf",
        "gguf_8b": "AitherCore-8B-HomeOS-LoRA.gguf",
        "bundles": ["personal-bundle", "hearth-pack"],
        "summary": "HomeOS / Hearth living seed (/api/grow cards), two-tier Brain privacy, family/local automations",
    },
    "aitheros": {
        "alias": "aithercore/aitheros",
        "gguf_14b": "AitherCore-14B-AitherOS-Universe-LoRA.gguf",
        "gguf_8b": "AitherCore-8B-AitherOS-Universe-LoRA.gguf",
        "bundles": ["core-bundle", "awsh-pack"],
        "summary": "AitherOS Command Cockpit, awdive/SkyDive computer-use, AitherSearch/Nexus, A2A C2, aw* bricks",
    },
    "uprizeos": {
        "alias": "aithercore/uprizeos",
        "gguf_14b": "AitherCore-14B-UpRizeOS-LoRA.gguf",
        "gguf_8b": "AitherCore-8B-UpRizeOS-LoRA.gguf",
        "bundles": ["mesh-bundle", "spatial-pack"],
        "summary": "UpRizeOS 3D BeadSpace & Globe spatial orchestration, a2a:workforce clustering, AitherMesh failover",
    },
}


def cartridge_for_pack(pack_id: str) -> Optional[str]:
    """Return the recommended AitherCore LoRA cartridge id for an adk pack/bundle."""
    return PACK_TO_CARTRIDGE.get((pack_id or "").strip().lower())


def list_cartridge_status(
    *,
    tier: str = "14b",
    cartridge_dir: Optional[Path] = None,
) -> List[Dict[str, Any]]:
    """Return install/verification status for all registered AitherCore LoRA cartridges."""
    root = cartridge_dir or DEFAULT_CARTRIDGE_DIR
    key = "gguf_8b" if str(tier).startswith("8b") else "gguf_14b"
    out: List[Dict[str, Any]] = []
    for cid, meta in CARTRIDGE_CATALOG.items():
        fname = meta[key]
        fpath = root / fname
        installed = fpath.is_file() and fpath.stat().st_size > 0
        out.append({
            "id": cid,
            "alias": meta["alias"],
            "file": fname,
            "path": str(fpath),
            "installed": installed,
            "bytes": fpath.stat().st_size if installed else 0,
            "bundles": meta["bundles"],
            "summary": meta["summary"],
        })
    return out


def register_mounted_cartridge(
    cartridge_id: str,
    *,
    tier: str = "14b",
    cartridge_dir: Optional[Path] = None,
    aither_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Record a mounted cartridge in ~/.aither/aithercore-cartridges.json for awzeal/awsh."""
    cid = (cartridge_id or "").strip().lower()
    if cid not in CARTRIDGE_CATALOG:
        raise ValueError(f"Unknown cartridge {cartridge_id!r}; expected one of {sorted(CARTRIDGE_CATALOG)}")
    meta = CARTRIDGE_CATALOG[cid]
    root = cartridge_dir or DEFAULT_CARTRIDGE_DIR
    key = "gguf_8b" if str(tier).startswith("8b") else "gguf_14b"
    fpath = root / meta[key]
    aroot = aither_dir or (Path.home() / ".aither")
    aroot.mkdir(parents=True, exist_ok=True)
    reg_path = aroot / "aithercore-cartridges.json"
    reg: Dict[str, Any] = {"mounted": {}}
    if reg_path.is_file():
        try:
            loaded = json.loads(reg_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                reg = loaded
        except Exception:
            pass
    mounted = reg.setdefault("mounted", {})
    mounted[cid] = {
        "alias": meta["alias"],
        "tier": tier,
        "path": str(fpath),
        "installed": fpath.is_file() and fpath.stat().st_size > 0,
    }
    reg_path.write_text(json.dumps(reg, indent=2) + "\n", encoding="utf-8")
    return {"registry": str(reg_path), "entry": mounted[cid]}

TIERS: Dict[str, Dict[str, Any]] = {
    "3b": {
        "preset": "3b",
        "alias": "aithercore-3b-mixed",
        "gguf": "AitherCore-3B-Hadamard-Mixed.gguf",
        "min_vram_gib": 0.0,
        "size_gib": 1.77,
        "summary": "1.77 GiB · ~103 tok/s GPU / fast CPU",
    },
    "3b-ptq2": {
        "preset": "3b-ptq2",
        "alias": "aithercore-3b-ptq2",
        "gguf": "AitherCore-3B-Hadamard-PTQ2_A32.gguf",
        "min_vram_gib": 0.0,
        "size_gib": 1.20,
        "summary": "1.20 GiB · pure H_128 PTQ2_A32",
    },
    "8b": {
        "preset": "8b",
        "alias": "aithercore-8b-mixed",
        "gguf": "AitherCore-8B-Hadamard-Mixed.gguf",
        "min_vram_gib": 6.0,
        "size_gib": 3.98,
        "summary": "3.98 GiB · 0.6397 AitherBench · ~46 tok/s GPU",
    },
    "8b-ptq2": {
        "preset": "8b-ptq2",
        "alias": "aithercore-8b-ptq2",
        "gguf": "AitherCore-8B-Hadamard-PTQ2_A32.gguf",
        "min_vram_gib": 4.5,
        "size_gib": 2.99,
        "summary": "2.99 GiB · pure H_128 PTQ2_A32",
    },
    "14b": {
        "preset": "14b",
        "alias": "aithercore-14b-spine-v2.1-mixed",
        "gguf": "AitherCore-14B-Spine-v2.1-Hadamard-Mixed.gguf",
        "router_gguf": "AitherCore-14B-Spine-v2.1-5Expert-MoLoRA-Router.gguf",
        "min_vram_gib": 10.0,
        "size_gib": 6.04,
        "summary": "6.04 GiB · Spine v2.1 flagship (effort 96.7%, doctrine 100%, 0 unjudged, ~31.6 tok/s GPU)",
    },
    "14b-v1": {
        "preset": "14b-v1",
        "alias": "aithercore-14b-mixed",
        "gguf": "AitherCore-14B-Hadamard-Mixed.gguf",
        "min_vram_gib": 10.0,
        "size_gib": 6.04,
        "summary": "6.04 GiB · Spine v1 fallback (0.6823 5E MoLoRA AitherBench · ~31 tok/s GPU)",
    },
    "14b-ptq2": {
        "preset": "14b-ptq2",
        "alias": "aithercore-14b-ptq2",
        "gguf": "AitherCore-14B-Hadamard-PTQ2_A32.gguf",
        "min_vram_gib": 7.5,
        "size_gib": 4.57,
        "summary": "4.57 GiB · pure H_128 PTQ2_A32",
    },
    "aitherbits-4b-omni": {
        "preset": "aitherbits-4b-omni",
        "alias": "aitherbits-4b-v3-omni",
        "gguf": "AitherBits-4B-v3-Hadamard-PTQ2_A32.gguf",
        "min_vram_gib": 0.0,
        "size_gib": 1.40,
        "summary": "1.40 GiB · AitherBits-4B-v3-Omni Hadamard PTQ2_A32 (native voice + vision)",
    },
    "aitherbits-4b": {
        "preset": "aitherbits-4b",
        "alias": "aitherbits-4b-v2",
        "gguf": "AitherBits-4B-v2-Qwen35-PTQ1_0.gguf",
        "min_vram_gib": 0.0,
        "size_gib": 2.39,
        "summary": "2.39 GiB · AitherBits-4B-v2 Qwen3.5 Ternary PTQ1_0",
    },
    "aitherzeal-35b-lb2": {
        "preset": "aitherzeal-35b-lb2",
        "alias": "aitherzeal-35b-lb2",
        "gguf": "AitherZeal-35B-v2-LB2-v2.gguf",
        "min_vram_gib": 8.0,
        "size_gib": 5.21,
        "summary": "5.21 GiB · AitherZeal-35B LB2 sub-1-bit MoE (8 GB+ GPU)",
    },
    "aitherzeal-35b-128e": {
        "preset": "aitherzeal-35b-128e",
        "alias": "aitherzeal-35b-128e",
        "gguf": "AitherZeal-35B-v2-128E-PTQ1_0-MoTE.gguf",
        "min_vram_gib": 12.0,
        "size_gib": 18.61,
        "summary": "~5.5 GiB VRAM via PLE · AitherZeal-35B 128E MoTE (12 GB+ GPU)",
    },
    "aitherzeal-35b": {
        "preset": "aitherzeal-35b",
        "alias": "aitherzeal-35b-v2.1",
        "gguf": "AitherZeal-35B-v2.1-PTQ1_0-MoTE.gguf",
        "min_vram_gib": 16.0,
        "size_gib": 21.93,
        "summary": "~8.8 GiB VRAM via PLE · AitherZeal-35B v2.1 256E MoTE (16 GB+ GPU)",
    },
    "aitherzeal-35b-engineer": {
        "preset": "aitherzeal-35b-engineer",
        "alias": "aitherzeal-35b-engineer",
        "gguf": "AitherZeal-35B-Engineer-v1-Mixed.gguf",
        "min_vram_gib": 24.0,
        "size_gib": 27.43,
        "summary": "~14.3 GiB VRAM body · AitherZeal-35B Engineer v1 Mixed (24 GB+ GPU)",
    },
}

PRESET_ALIASES: Dict[str, str] = {
    "aithercore-3b": "3b",
    "aithercore-8b": "8b",
    "aithercore-14b": "14b",
    "bits": "aitherbits-4b-omni",
    "aither-bits-omni": "aitherbits-4b-omni",
    "aitherbits-4b-v3-omni": "aitherbits-4b-omni",
    "skydive-4b-omni": "aitherbits-4b-omni",
    "zeal": "aitherzeal-35b",
    "zeal-lb2": "aitherzeal-35b-lb2",
    "zeal-128e": "aitherzeal-35b-128e",
    "zeal-engineer": "aitherzeal-35b-engineer",
}


def container_name() -> str:
    prefix = os.environ.get("AITHER_LOCAL_NAME_PREFIX", "aither").strip() or "aither"
    return os.environ.get("AITHER_AITHERCORE_CONTAINER", f"{prefix}-aithercore-local")


def detect_container_runtime() -> Optional[str]:
    """Return 'docker' or 'podman' if installed and responsive, else None."""
    for rt in ("docker", "podman"):
        if not shutil.which(rt):
            continue
        try:
            r = subprocess.run([rt, "info"], capture_output=True, text=True, timeout=6)
            if r.returncode == 0:
                return rt
        except Exception:
            continue
    return None


def detect_nvidia_vram_gib() -> float:
    """Return total VRAM (GiB) of GPU 0 via nvidia-smi, or 0.0 when no NVIDIA GPU is present."""
    if not shutil.which("nvidia-smi"):
        return 0.0
    try:
        r = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.total", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if r.returncode != 0:
            return 0.0
        first = (r.stdout or "").strip().splitlines()[0].strip()
        return round(float(first) / 1024.0, 2)
    except Exception:
        return 0.0


def select_aithercore_tier(vram_gib: float, requested: str = "auto", *, force_cpu: bool = False) -> Dict[str, Any]:
    """Select the best AitherCore preset for local VRAM or validate an explicit preset."""
    req = (requested or "auto").strip().lower()
    req = PRESET_ALIASES.get(req, req)
    if req != "auto":
        if req not in TIERS:
            valid = ", ".join(sorted(TIERS.keys()))
            raise ValueError(f"Unsupported AitherCore model {requested!r}. Choose auto or one of: {valid}")
        return dict(TIERS[req])
    if force_cpu or vram_gib < 6.0:
        return dict(TIERS["3b"])
    if vram_gib >= 10.0:
        return dict(TIERS["14b"])
    return dict(TIERS["8b"])


def build_container_run_cmd(
    runtime: str,
    tier: Dict[str, Any],
    *,
    use_gpu: bool,
    port: int = DEFAULT_PORT,
    ctx: int = 4096,
    volume: str = DEFAULT_VOLUME,
    name: Optional[str] = None,
) -> List[str]:
    """Build the exact docker/podman run command for ghcr.io/aitherium/aithercore."""
    cname = name or container_name()
    image = GHCR_IMAGE_CUDA if use_gpu else GHCR_IMAGE_CPU
    cmd: List[str] = [
        runtime,
        "run",
        "-d",
        "--name",
        cname,
        "--restart",
        "unless-stopped",
        "-p",
        f"127.0.0.1:{int(port)}:8000",
        "-v",
        f"{volume}:/models",
        "-e",
        f"MODEL={tier['preset']}",
        "-e",
        f"CTX={int(ctx)}",
    ]
    if use_gpu:
        if runtime == "podman":
            cmd.extend(["--device", "nvidia.com/gpu=all"])
        else:
            cmd.extend(["--gpus", "all"])
    else:
        cmd.extend(["-e", "FORCE_CPU=1"])
    cmd.append(image)
    return cmd


def probe_health(port: int = DEFAULT_PORT, timeout: float = 3.0) -> Optional[Dict[str, Any]]:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{int(port)}/health", timeout=timeout) as resp:
            if resp.status == 200:
                return json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None
    return None


def smoke_test_completion(port: int = DEFAULT_PORT, model_alias: str = "aithercore-8b-mixed", timeout: float = 90.0) -> bool:
    payload = json.dumps({
        "model": model_alias,
        "messages": [{"role": "user", "content": "Reply with ONLY the word OK."}],
        "max_tokens": 8,
        "temperature": 0.0,
    }).encode("utf-8")
    req = urllib.request.Request(
        f"http://127.0.0.1:{int(port)}/v1/chat/completions",
        data=payload,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status != 200:
                return False
            body = json.loads(resp.read().decode("utf-8"))
            choices = body.get("choices") or []
            return bool(choices and (choices[0].get("message") or {}).get("content"))
    except Exception:
        return False


def wire_awsh_and_adk_config(
    endpoint_v1: str,
    model_alias: str,
    *,
    aither_dir: Optional[Path] = None,
) -> Dict[str, str]:
    """Persist local AitherCore endpoint for both `adk` (~/.aither/config.json) and `awsh`."""
    root = aither_dir or (Path.home() / ".aither")
    root.mkdir(parents=True, exist_ok=True)

    cfg_path = root / "config.json"
    cfg: Dict[str, Any] = {}
    if cfg_path.is_file():
        try:
            loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                cfg = loaded
        except Exception:
            cfg = {}
    cfg.update({
        "setup_backend": "aithercore",
        "default_backend": "aithercore",
        "default_model": model_alias,
        "inference_url": endpoint_v1,
        "inference_model": model_alias,
    })
    cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")

    env_path = root / "awsh-llm-resolved.env"
    env_lines = [
        "# Auto-generated by `adk aithercore up` — local sovereign AitherCore endpoint",
        f"OPENAI_BASE_URL={endpoint_v1}",
        "OPENAI_API_KEY=local",
        f"AITHER_LOCAL_MODEL={model_alias}",
        f"AITHER_INFERENCE_URL={endpoint_v1}",
    ]
    env_path.write_text("\n".join(env_lines) + "\n", encoding="utf-8")
    return {"config_json": str(cfg_path), "awsh_env": str(env_path)}


def start_aithercore_local(
    *,
    model: str = "auto",
    port: int = DEFAULT_PORT,
    ctx: int = 4096,
    force_cpu: bool = False,
    dry_run: bool = False,
    wait_s: int = 300,
) -> Dict[str, Any]:
    """Pull & start `ghcr.io/aitherium/aithercore`, verify live chat, and wire `awdk` + `awsh`."""
    rt = detect_container_runtime()
    if rt is None and not dry_run:
        return {
            "ok": False,
            "error": (
                "Neither Docker nor Podman is running. Install Docker Desktop (https://docker.com) "
                "or Podman, then re-run `adk aithercore up`."
            ),
        }
    rt_eff = rt or "docker"
    vram_gib = 0.0 if force_cpu else detect_nvidia_vram_gib()
    use_gpu = (not force_cpu) and (vram_gib >= 4.0)
    tier = select_aithercore_tier(vram_gib, model, force_cpu=not use_gpu)
    image = GHCR_IMAGE_CUDA if use_gpu else GHCR_IMAGE_CPU
    cname = container_name()
    run_cmd = build_container_run_cmd(rt_eff, tier, use_gpu=use_gpu, port=port, ctx=ctx, name=cname)
    endpoint = f"http://127.0.0.1:{int(port)}/v1"

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "runtime": rt_eff,
            "image": image,
            "vram_gib": vram_gib,
            "use_gpu": use_gpu,
            "tier": tier,
            "endpoint": endpoint,
            "pull_cmd": [rt_eff, "pull", image],
            "run_cmd": run_cmd,
        }

    print(f"  [1/4] Hardware: VRAM={vram_gib:.1f} GiB -> model={tier['preset']} ({tier['summary']})", flush=True)
    print(f"  [2/4] Pulling public image {image} via {rt_eff} (no login required)...", flush=True)
    pull_r = subprocess.run([rt_eff, "pull", image], check=False)
    if pull_r.returncode != 0:
        return {"ok": False, "error": f"`{rt_eff} pull {image}` failed (exit {pull_r.returncode})"}

    # Replace any stale container with the same managed name
    subprocess.run([rt_eff, "rm", "-f", cname], capture_output=True, text=True, check=False)

    print(f"  [3/4] Starting container `{cname}` on {endpoint} (downloading GGUF on first run)...", flush=True)
    start_r = subprocess.run(run_cmd, capture_output=True, text=True, check=False)
    if start_r.returncode != 0:
        return {"ok": False, "error": (start_r.stderr or start_r.stdout or "container start failed").strip()}

    print("  [4/4] Waiting for /health and live completion check...", flush=True)
    deadline = time.monotonic() + max(30, int(wait_s))
    health = None
    while time.monotonic() < deadline:
        health = probe_health(port=port)
        if health and health.get("ok"):
            break
        time.sleep(2)
    if not health or not health.get("ok"):
        return {
            "ok": False,
            "error": f"Container `{cname}` did not become healthy on :{port} within {wait_s}s. Check `{rt_eff} logs {cname}`.",
        }

    if not smoke_test_completion(port=port, model_alias=tier["alias"]):
        return {
            "ok": False,
            "error": f"Container `{cname}` passed /health but failed /v1/chat/completions smoke test.",
        }

    wired = wire_awsh_and_adk_config(endpoint, tier["alias"])
    return {
        "ok": True,
        "runtime": rt_eff,
        "container": cname,
        "image": image,
        "vram_gib": vram_gib,
        "use_gpu": use_gpu,
        "tier": tier,
        "endpoint": endpoint,
        "model": tier["alias"],
        "health": health,
        "wired": wired,
    }


def _launch_awsh(endpoint_v1: str, model_alias: str) -> int:
    awsh_bin = shutil.which("awsh")
    if not awsh_bin:
        print(
            "  `awsh` is not on PATH yet. Install with: curl -fsSL https://aitherium.com/install.sh | sh",
            file=sys.stderr,
        )
        return 1
    env = dict(os.environ)
    env["OPENAI_BASE_URL"] = endpoint_v1
    env["OPENAI_API_KEY"] = env.get("OPENAI_API_KEY") or "local"
    env["AITHER_LOCAL_MODEL"] = model_alias
    return subprocess.call([awsh_bin, "-m", model_alias], env=env)


def register_aithercore_subparsers(sub: argparse._SubParsersAction) -> None:
    """Register `adk aithercore` (and alias `adk local`) on the root `adk` parser."""
    p = sub.add_parser(
        "aithercore",
        aliases=["local"],
        help="Auto-setup & run AitherCore (3B/8B/14B) locally via Docker/Podman and drive it with awsh",
    )
    ac_sub = p.add_subparsers(dest="aithercore_cmd")

    up_p = ac_sub.add_parser("up", help="Pull ghcr.io/aitherium/aithercore, auto-pick 3B/8B/14B by VRAM, verify & wire awsh")
    up_p.add_argument("--model", default="auto", choices=["auto", *sorted(TIERS.keys())], help="AitherCore preset (default: auto by VRAM)")
    up_p.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"Localhost port (default: {DEFAULT_PORT})")
    up_p.add_argument("--ctx", type=int, default=4096, help="Context length (default: 4096)")
    up_p.add_argument("--cpu", action="store_true", help="Force CPU-only image (ghcr.io/aitherium/aithercore:cpu)")
    up_p.add_argument("--dry-run", action="store_true", help="Show detected hardware, image & commands without executing")
    up_p.add_argument("--chat", action="store_true", help="Drop straight into `awsh` once the model is healthy")
    up_p.add_argument("--json", action="store_true", help="Output JSON receipt")

    st_p = ac_sub.add_parser("status", help="Show local AitherCore container & /health status")
    st_p.add_argument("--port", type=int, default=DEFAULT_PORT)
    st_p.add_argument("--json", action="store_true")

    ac_sub.add_parser("down", help="Stop and remove the managed local AitherCore container")

    ch_p = ac_sub.add_parser("chat", help="Ensure local AitherCore is up and launch `awsh` wired to it")
    ch_p.add_argument("--model", default="auto", choices=["auto", *sorted(TIERS.keys())])
    ch_p.add_argument("--port", type=int, default=DEFAULT_PORT)
    ch_p.add_argument("--cpu", action="store_true")

    cart_p = ac_sub.add_parser("cartridge", help="List, resolve, or mount signed FP16 AitherCore LoRA cartridges")
    cart_sub = cart_p.add_subparsers(dest="cartridge_cmd")
    cl_p = cart_sub.add_parser("list", help="Show registered LoRA cartridges and local install status")
    cl_p.add_argument("--tier", default="14b", choices=["14b", "8b"])
    cl_p.add_argument("--json", action="store_true")
    cm_p = cart_sub.add_parser("mount", help="Register a cartridge in ~/.aither/aithercore-cartridges.json for awzeal/awsh")
    cm_p.add_argument("cartridge_id", choices=sorted(CARTRIDGE_CATALOG.keys()))
    cm_p.add_argument("--tier", default="14b", choices=["14b", "8b"])
    cm_p.add_argument("--json", action="store_true")
    cf_p = cart_sub.add_parser("for-pack", help="Resolve the matching LoRA cartridge for an adk pack or bundle")
    cf_p.add_argument("pack_id")


def cmd_aithercore(args: argparse.Namespace) -> int:
    action = getattr(args, "aithercore_cmd", None) or "up"

    if action == "cartridge":
        sub_c = getattr(args, "cartridge_cmd", None) or "list"
        if sub_c == "for-pack":
            cid = cartridge_for_pack(args.pack_id)
            if cid:
                print(json.dumps({"pack_id": args.pack_id, "cartridge_id": cid, **CARTRIDGE_CATALOG[cid]}, indent=2))
                return 0
            print(f"No mapped LoRA cartridge for pack {args.pack_id!r}.")
            return 1
        if sub_c == "mount":
            res_m = register_mounted_cartridge(args.cartridge_id, tier=getattr(args, "tier", "14b"))
            if getattr(args, "json", False):
                print(json.dumps(res_m, indent=2))
            else:
                e = res_m["entry"]
                state = "INSTALLED" if e["installed"] else "PENDING_DOWNLOAD"
                print(f"Mounted {args.cartridge_id} ({e['alias']}) [{state}] -> {e['path']}")
            return 0
        rows = list_cartridge_status(tier=getattr(args, "tier", "14b"))
        if getattr(args, "json", False):
            print(json.dumps(rows, indent=2))
        else:
            for r in rows:
                st = f"INSTALLED ({r['bytes'] / (1024 * 1024):.1f} MiB)" if r["installed"] else "not installed"
                print(f"{r['id']:14s}  {r['alias']:24s}  {st:22s}  bundles={','.join(r['bundles'])}")
        return 0

    if action == "down":
        rt = detect_container_runtime()
        if not rt:
            print("No Docker/Podman runtime detected.")
            return 0
        cname = container_name()
        r = subprocess.run([rt, "rm", "-f", cname], capture_output=True, text=True, check=False)
        if r.returncode == 0:
            print(f"Stopped & removed `{cname}` (cached weights kept in volume `{DEFAULT_VOLUME}`).")
        else:
            print(f"Container `{cname}` was not running.")
        return 0

    if action == "status":
        port = getattr(args, "port", DEFAULT_PORT)
        h = probe_health(port=port)
        out = {
            "running": bool(h and h.get("ok")),
            "endpoint": f"http://127.0.0.1:{port}/v1",
            "health": h,
        }
        if getattr(args, "json", False):
            print(json.dumps(out, indent=2))
        elif out["running"]:
            print(f"AitherCore UP at {out['endpoint']} | model={h.get('model')} | gguf={h.get('gguf')}")
        else:
            print(f"AitherCore not responding on :{port}. Start with: adk aithercore up")
        return 0 if out["running"] else 1

    if action == "chat":
        port = getattr(args, "port", DEFAULT_PORT)
        h = probe_health(port=port)
        if h and h.get("ok"):
            model_alias = str(h.get("model") or "aithercore-8b-mixed")
            endpoint = f"http://127.0.0.1:{port}/v1"
            wire_awsh_and_adk_config(endpoint, model_alias)
            return _launch_awsh(endpoint, model_alias)
        res = start_aithercore_local(
            model=getattr(args, "model", "auto"),
            port=port,
            force_cpu=bool(getattr(args, "cpu", False)),
        )
        if not res.get("ok"):
            print(f"ERROR: {res.get('error')}", file=sys.stderr)
            return 1
        return _launch_awsh(res["endpoint"], res["model"])

    # action == "up"
    res = start_aithercore_local(
        model=getattr(args, "model", "auto"),
        port=getattr(args, "port", DEFAULT_PORT),
        ctx=getattr(args, "ctx", 4096),
        force_cpu=bool(getattr(args, "cpu", False)),
        dry_run=bool(getattr(args, "dry_run", False)),
    )
    if getattr(args, "json", False):
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1

    if not res.get("ok"):
        print(f"ERROR: {res.get('error')}", file=sys.stderr)
        return 1

    if res.get("dry_run"):
        print(f"[DRY] Runtime:  {res['runtime']} (GPU={res['use_gpu']}, VRAM={res['vram_gib']:.1f} GiB)")
        print(f"[DRY] Image:    {res['image']}")
        print(f"[DRY] Model:    {res['tier']['preset']} -> {res['tier']['alias']} ({res['tier']['summary']})")
        print(f"[DRY] Pull cmd: {' '.join(res['pull_cmd'])}")
        print(f"[DRY] Run cmd:  {' '.join(res['run_cmd'])}")
        return 0

    print()
    print("=" * 64)
    print(f"  AitherCore Ready! ({res['model']} via {res['runtime']})")
    print("=" * 64)
    print(f"  OpenAI API:  {res['endpoint']}")
    print(f"  Image:       {res['image']}")
    print(f"  Wired:       {res['wired']['config_json']} & {res['wired']['awsh_env']}")
    print()
    print("  Drive it now with awsh:")
    print("    adk aithercore chat")
    print()

    if getattr(args, "chat", False):
        return _launch_awsh(res["endpoint"], res["model"])
    return 0
