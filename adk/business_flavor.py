"""Business Desk flavor — non-technical profile, local model selector & twin planner.

Unifies five shipped Aitherium pillars into one self-hosted-first experience
for non-technical business owners moving off Claude / Anthropic:

1. **AitherOne** — Office Suite (Docs/Notes, Sheets, Slides, Tables, Proposals, Company Brain)
2. **awdk Agent Fleets + OpenCopilot Shield + Aither Fusion** — local-first (`$0`) default
   composing the SMB Field Kit (`smb-*`), `openaw`, `deep-research`, `aither-mail`,
   and `salescompel`
3. **Aither Local Model Family** — hardware-adaptive selection across `AitherCore-3B`,
   `AitherBits-4B-v3`, `AitherCore-8B`, `AitherCore-14B-Spine-v2.1` +
   `aithercore/business-ops` LoRA, `AitherZeal-35B`, and `aither-awzeal-pool`
   (`AitherZeal-35B-Engineer-Mixed` + `Bonsai 2.5 27B`)
4. **Aitherium `.WORKFORCE` Managed Agent Twins** — department-mapped agent twins
   deployable on the owner's platform of choice (Desktop PC/Mac/Linux, Office Box
   `awnix`, Own Cloud/VPS Docker/Podman, or Aitherium Managed Sovereign Twin on
   `aith.cloud` with AitherComet sync + 1-click export)
5. **Workspaces in `openaw.org` + `aitherium`** — seamless deep links and twin sync
   descriptors between `openaw.org/one`, `aitherium.com/business/`,
   `app.aitherium.com/workspace/one`, and `AitherDesk`

Zero external dependencies beyond stdlib (optional `yaml` if present). State persists
atomically with mode ``0600`` under ``~/.aither/business-flavor.json`` (configurable via
``AITHER_HOME``).
"""

from __future__ import annotations

import json
import logging
import os
import platform
import re
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

try:
    import yaml  # type: ignore
except ImportError:  # pragma: no cover - stdlib fallback
    yaml = None

logger = logging.getLogger(__name__)

FLAVOR_ID = "business-desk"
FLAVOR_NAME = "Aither Business Desk"
FLAVOR_VERSION = "1.0.0"

PRIVACY_MODES: Tuple[str, ...] = ("sovereign", "balanced", "managed")
HOSTING_PLATFORMS: Tuple[str, ...] = (
    "desktop_self_hosted",
    "office_box_awnix",
    "self_hosted_cloud",
    "aitherium_managed_cloud",
)
CLOUD_PROVIDERS: Tuple[str, ...] = ("hetzner", "aws", "digitalocean", "gcp", "azure", "custom_vps")

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,47}$")


@dataclass(frozen=True)
class LocalModelSpec:
    """One rung of the Aither local model family ladder."""

    id: str
    display_name: str
    min_ram_gb: int
    min_vram_gb: int
    size_gib: float
    runtime: str
    plain_summary: str
    lora_cartridge: str = ""
    tokens_per_sec_hint: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "display_name": self.display_name,
            "min_ram_gb": self.min_ram_gb,
            "min_vram_gb": self.min_vram_gb,
            "size_gib": self.size_gib,
            "runtime": self.runtime,
            "lora_cartridge": self.lora_cartridge,
            "tokens_per_sec_hint": self.tokens_per_sec_hint,
            "plain_summary": self.plain_summary,
        }


AITHER_LOCAL_MODEL_LADDER: Tuple[LocalModelSpec, ...] = (
    LocalModelSpec(
        id="aithercore-3b",
        display_name="AitherCore 3B (Everyday Laptop CPU)",
        min_ram_gb=8,
        min_vram_gb=0,
        size_gib=1.20,
        runtime="awzeal-core",
        tokens_per_sec_hint="18–35 tok/s CPU",
        plain_summary="Runs quietly on any modern Windows/Mac office laptop with no dedicated GPU.",
    ),
    LocalModelSpec(
        id="aitherbits-4b-v3",
        display_name="AitherBits 4B Omni (Vision + Voice + Docs)",
        min_ram_gb=8,
        min_vram_gb=4,
        size_gib=1.40,
        runtime="awzeal-core",
        tokens_per_sec_hint="45–80 tok/s",
        plain_summary=(
            "Reads PDFs, invoices, screenshots, and voice notes privately on your computer."
        ),
    ),
    LocalModelSpec(
        id="aithercore-8b",
        display_name="AitherCore 8B (Fast Office PC)",
        min_ram_gb=16,
        min_vram_gb=6,
        size_gib=2.99,
        runtime="awzeal-core",
        tokens_per_sec_hint="40–65 tok/s",
        plain_summary="Snappy daily inbox triage, proposals, and AitherOne document drafting.",
    ),
    LocalModelSpec(
        id="aithercore-14b-spine-v2.1",
        display_name="AitherCore 14B + Business Ops Expert",
        min_ram_gb=16,
        min_vram_gb=10,
        size_gib=6.04,
        runtime="awzeal-core",
        lora_cartridge="aithercore/business-ops",
        tokens_per_sec_hint="31.6 tok/s batch=1 (RTX 5070 12 GB)",
        plain_summary=(
            "Recommended sovereign business brain with hot-swappable 122 MB Business Ops cartridge."
        ),
    ),
    LocalModelSpec(
        id="aitherzeal-35b",
        display_name="AitherZeal 35B (Workstation / Office Box)",
        min_ram_gb=32,
        min_vram_gb=24,
        size_gib=18.50,
        runtime="awzeal-core",
        tokens_per_sec_hint="60–174 tok/s batch=1",
        plain_summary=(
            "Workstation & Office Box flagship for heavy contracts, proposals, and team "
            "concurrency."
        ),
    ),
    LocalModelSpec(
        id="aither-awzeal-pool",
        display_name="AitherZeal 35B Engineer-Mixed + Bonsai 2.5 27B (DGX Spark / Rack)",
        min_ram_gb=128,
        min_vram_gb=96,
        size_gib=24.0,
        runtime="awzeal-core",
        tokens_per_sec_hint="40–120 tok/s batch=1",
        plain_summary=(
            "Multi-node sovereign pool for DGX Spark, office rack, or aith.cloud."
        ),
    ),
)


@dataclass(frozen=True)
class WorkforceDepartmentRole:
    """Maps a canonical .WORKFORCE department onto plain-English business staff."""

    id: str
    workforce_dept: str
    business_title: str
    agents: Tuple[str, ...]
    packs: Tuple[str, ...]
    aitherone_tab: str
    description: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "workforce_dept": self.workforce_dept,
            "business_title": self.business_title,
            "agents": list(self.agents),
            "packs": list(self.packs),
            "aitherone_tab": self.aitherone_tab,
            "description": self.description,
        }


WORKFORCE_BUSINESS_DEPARTMENTS: Tuple[WorkforceDepartmentRole, ...] = (
    WorkforceDepartmentRole(
        id="executive-ops",
        workforce_dept=".DAO-COMPANY-BRAIN",
        business_title="Executive Assistant & Morning Brief",
        agents=("aither", "viviane"),
        packs=("smb-ops-desk", "awdecide", "awrise"),
        aitherone_tab="overview",
        description="Daily 8 AM morning brief, Company Brain memory, and one-click Approval Cards.",
    ),
    WorkforceDepartmentRole(
        id="docs-proposals",
        workforce_dept=".PRODUCTS",
        business_title="AitherOne Docs, Sheets & Proposals",
        agents=("vera", "aither"),
        packs=("openaw",),
        aitherone_tab="proposals",
        description=(
            "Drafts client proposals, SOPs, spreadsheets, and slide decks directly inside "
            "AitherOne."
        ),
    ),
    WorkforceDepartmentRole(
        id="inbox-leads",
        workforce_dept=".INTEGRATIONS",
        business_title="Inbox, Leads & CRM Follow-Up",
        agents=("prospero", "hermes"),
        packs=("smb-lead-response", "smb-customer-followup", "aither-mail", "salescompel"),
        aitherone_tab="databases",
        description=(
            "Scores inbound leads, drafts follow-ups behind Approval Cards, and updates "
            "SalesCompel"
            "CRM."
        ),
    ),
    WorkforceDepartmentRole(
        id="invoices-orders",
        workforce_dept=".DEPLOYMENT",
        business_title="Invoices, Quotes & Order Intake",
        agents=("plutus", "atlas"),
        packs=("smb-invoicing", "smb-order-intake"),
        aitherone_tab="sheets",
        description=(
            "Extracts line items from PDFs/emails, catches duplicate charges, and exports "
            "accounting CSV/JSON."
        ),
    ),
    WorkforceDepartmentRole(
        id="research-strategy",
        workforce_dept=".RESEARCH",
        business_title="Market Research & Cited Briefs",
        agents=("lyra", "vera"),
        packs=("deep-research",),
        aitherone_tab="notebooks",
        description=(
            "Private keyless web research saved directly into your Company Brain and AitherOne "
            "Docs."
        ),
    ),
    WorkforceDepartmentRole(
        id="marketing-brand",
        workforce_dept=".ELEMENT",
        business_title="Marketing, Brand & Client Comms",
        agents=("hera", "iris"),
        packs=("openaw",),
        aitherone_tab="slides",
        description="Newsletters, Dual-Blog articles, pitch decks, and on-brand visuals.",
    ),
    WorkforceDepartmentRole(
        id="governance-shield",
        workforce_dept="CODEOWNERS",
        business_title="Privacy Shield & Audit Receipts",
        agents=("athena", "themis"),
        packs=("awdecide",),
        aitherone_tab="overview",
        description=(
            "Zero-cloud privacy lock, opencopilot shield PII redaction, and signed .anb audit "
            "receipts."
        ),
    ),
)

_DEPT_BY_ID: Dict[str, WorkforceDepartmentRole] = {d.id: d for d in WORKFORCE_BUSINESS_DEPARTMENTS}


PLATFORM_CATALOG: Dict[str, Dict[str, Any]] = {
    "desktop_self_hosted": {
        "id": "desktop_self_hosted",
        "label": "This Computer (Windows / Mac / Linux)",
        "hosting_kind": "self_hosted",
        "recommended": True,
        "monthly_platform_usd": 0,
        "per_seat_usd": 0,
        "cloud_egress_bytes": 0,
        "data_residency": "100% on your PC or Mac (0 bytes sent to cloud)",
        "installer": "AitherDesk Business Edition (.exe / .dmg / .AppImage)",
        "best_for": "Solo owners & small offices moving off Claude Pro / ChatGPT Plus",
    },
    "office_box_awnix": {
        "id": "office_box_awnix",
        "label": "Office Box Appliance (awnix Mini-PC / LAN Server)",
        "hosting_kind": "self_hosted",
        "recommended": False,
        "monthly_platform_usd": 149,
        "per_seat_usd": 0,
        "cloud_egress_bytes": 0,
        "data_residency": "On-premise office hardware behind your firewall (ZeroAuthy + "
        "AitherMesh)",
        "installer": "awnix Business ISO / USB + zero-SSH setup at https://setup.local",
        "best_for": "2–50 person teams sharing one private Company Brain, AitherOne & CRM",
    },
    "self_hosted_cloud": {
        "id": "self_hosted_cloud",
        "label": "Your Own Cloud / VPS (Docker / Podman — Hetzner, AWS, GCP, Azure, DO)",
        "hosting_kind": "self_hosted",
        "recommended": False,
        "monthly_platform_usd": 149,
        "per_seat_usd": 0,
        "cloud_egress_bytes": 0,
        "data_residency": "Inside your own cloud account locked with awwall egress rules",
        "installer": "Generated docker-compose.business.yml + Podman Quadlets + ZeroAuthy",
        "best_for": "Remote teams keeping 100% custody of servers and data",
    },
    "aitherium_managed_cloud": {
        "id": "aitherium_managed_cloud",
        "label": "Aitherium Managed Sovereign Twin (aith.cloud)",
        "hosting_kind": "managed_cloud",
        "recommended": False,
        "monthly_platform_usd": 199,
        "per_seat_usd": 0,
        "cloud_egress_bytes": None,
        "data_residency": "Isolated tenant on aith.cloud synced via AitherComet (1-click export "
        "back to local)",
        "installer": "Instant browser & desktop pairing via Aionyn SSO",
        "best_for": "Zero-hardware rollout or teams wanting managed uptime with zero lock-in",
    },
}

CLAUDE_PLAN_MONTHLY_USD: Dict[str, int] = {
    "claude_pro": 20,
    "claude_team": 30,
    "claude_max_5x": 100,
    "claude_max_20x": 200,
}


def default_aither_home(aither_home: Optional[Path] = None) -> Path:
    """Resolve ~/.aither (honoring explicit argument or AITHER_HOME)."""
    if aither_home is not None:
        return Path(aither_home).expanduser()
    env_home = (os.environ.get("AITHER_HOME") or "").strip()
    if env_home:
        return Path(env_home).expanduser()
    return Path.home() / ".aither"


def business_config_path(aither_home: Optional[Path] = None) -> Path:
    return default_aither_home(aither_home) / "business-flavor.json"


def _normalize_workspace_slug(raw: str) -> str:
    slug = re.sub(r"[^a-z0-9-]+", "-", (raw or "").strip().lower()).strip("-")
    if not slug or not _SLUG_RE.match(slug):
        return "my-business"
    return slug[:48]


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".business-flavor-", suffix=".tmp", dir=str(path.parent))
    try:
        os.chmod(tmp_name, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.write("\n")
        os.replace(tmp_name, path)
        os.chmod(path, 0o600)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError as exc:
            logger.debug("could not unlink temp business-flavor file: %s", exc)
        raise
    return path


def detect_host_hardware() -> Dict[str, Any]:
    """Best-effort, fast local RAM + GPU probe (never blocks or shells out unsafely)."""
    ram_gb = 16.0
    try:
        if hasattr(os, "sysconf"):
            pages = os.sysconf("SC_PHYS_PAGES")
            page_size = os.sysconf("SC_PAGE_SIZE")
            if isinstance(pages, int) and isinstance(page_size, int) and pages > 0:
                ram_gb = round((pages * page_size) / (1024**3), 1)
    except (ValueError, OSError) as exc:
        logger.debug("ram probe failed, using default: %s", exc)

    vram_gb = 0.0
    gpu_name = ""
    # Check env overrides first (useful in containers, appliances, and tests)
    env_vram = (os.environ.get("AITHER_DETECTED_VRAM_GB") or "").strip()
    env_ram = (os.environ.get("AITHER_DETECTED_RAM_GB") or "").strip()
    env_gpu = (os.environ.get("AITHER_DETECTED_GPU_NAME") or "").strip()
    if env_ram:
        try:
            ram_gb = float(env_ram)
        except ValueError as exc:
            logger.debug("invalid AITHER_DETECTED_RAM_GB=%r: %s", env_ram, exc)
    if env_vram:
        try:
            vram_gb = float(env_vram)
        except ValueError as exc:
            logger.debug("invalid AITHER_DETECTED_VRAM_GB=%r: %s", env_vram, exc)
    if env_gpu:
        gpu_name = env_gpu

    # Apple Silicon unified memory: treat ~65% of unified RAM as usable model VRAM
    if not vram_gb and platform.system() == "Darwin" and platform.machine() == "arm64":
        vram_gb = round(ram_gb * 0.65, 1)
        gpu_name = gpu_name or "Apple Silicon Unified Memory"

    return {
        "os": platform.system().lower() or "linux",
        "arch": platform.machine().lower() or "x86_64",
        "ram_gb": ram_gb,
        "vram_gb": vram_gb,
        "gpu_name": gpu_name,
        "has_gpu": vram_gb >= 4.0,
    }


def select_local_model_posture(
    *,
    ram_gb: Optional[float] = None,
    vram_gb: Optional[float] = None,
    gpu_name: str = "",
) -> Dict[str, Any]:
    """Pick the best Aither local model family rung for the owner's hardware."""
    hw = detect_host_hardware()
    eff_ram = float(hw["ram_gb"] if ram_gb is None else ram_gb)
    eff_vram = float(hw["vram_gb"] if vram_gb is None else vram_gb)
    eff_gpu = (gpu_name or hw.get("gpu_name") or "").strip()

    chosen: Optional[LocalModelSpec] = None
    for spec in AITHER_LOCAL_MODEL_LADDER:
        if eff_ram >= spec.min_ram_gb and eff_vram >= spec.min_vram_gb:
            chosen = spec

    if chosen is None:
        return {
            "can_run_local": False,
            "recommended_hosting": "aitherium_managed_cloud",
            "model": AITHER_LOCAL_MODEL_LADDER[0].to_dict(),
            "lora_cartridge": "",
            "hardware": {
                "ram_gb": eff_ram,
                "vram_gb": eff_vram,
                "gpu_name": eff_gpu,
            },
            "plain_english": (
                f"This machine has {eff_ram:.0f} GB RAM, which is below the 8 GB needed for smooth "
                "local AI. You can pair instantly with an Office Box or Aitherium Managed Cloud "
                "Twin."
            ),
            "ladder": [m.to_dict() for m in AITHER_LOCAL_MODEL_LADDER],
        }

    return {
        "can_run_local": True,
        "recommended_hosting": "desktop_self_hosted",
        "model": chosen.to_dict(),
        "lora_cartridge": chosen.lora_cartridge or "aithercore/business-ops",
        "hardware": {
            "ram_gb": eff_ram,
            "vram_gb": eff_vram,
            "gpu_name": eff_gpu or ("Integrated / CPU" if eff_vram < 4 else "Local GPU"),
        },
        "plain_english": (
            f"Your computer can run {chosen.display_name} completely privately at $0/month "
            f"({chosen.size_gib:.1f} GB download, 0 bytes sent to cloud)."
        ),
        "ladder": [m.to_dict() for m in AITHER_LOCAL_MODEL_LADDER],
    }


def build_workspace_links(
    *,
    business_name: str = "My Business",
    workspace_slug: str = "",
    desk_port: int = 47931,
) -> Dict[str, Any]:
    """Return canonical openaw.org + app.aitherium.com + AitherDesk workspace URLs."""
    slug = _normalize_workspace_slug(workspace_slug or business_name)
    return {
        "workspace_slug": slug,
        "business_name": business_name or "My Business",
        "openaw_org": {
            "business_hub": "https://aitherium.com/business/",
            "aitherone_workspace": f"https://www.openaw.org/one?project={slug}",
            "start_track_smb": "https://www.openaw.org/start#smb",
            "search": "https://www.openaw.org/",
        },
        "aitherium": {
            "business_landing": "https://aitherium.com/business",
            "veil_business_copilot": (
                f"https://app.aitherium.com/?app=awcopilot&flavor=business&workspace={slug}"
            ),
            "veil_aitherone": f"https://app.aitherium.com/workspace/one?workspace={slug}",
            "workforce_twins": f"https://workforce.aitherium.com/?workspace={slug}",
            "business_pricing": "https://aitherium.com/business-suite/pricing",
        },
        "local_desk": {
            "business_home": "aither://business",
            "bridge_health": f"http://127.0.0.1:{desk_port}/health",
            "bridge_business_status": f"http://127.0.0.1:{desk_port}/business/status",
        },
    }


def estimate_claude_savings(
    *,
    seats: int = 5,
    current_plan: str = "claude_team",
    hosting_platform: str = "desktop_self_hosted",
) -> Dict[str, Any]:
    """Compute honest monthly & annual savings moving off Anthropic / Claude."""
    safe_seats = max(1, min(int(seats), 10000))
    plan_key = current_plan if current_plan in CLAUDE_PLAN_MONTHLY_USD else "claude_team"
    plat = PLATFORM_CATALOG.get(hosting_platform, PLATFORM_CATALOG["desktop_self_hosted"])

    claude_monthly = safe_seats * CLAUDE_PLAN_MONTHLY_USD[plan_key]
    aither_monthly = int(plat["monthly_platform_usd"])
    # For solo self-hosted, core desktop is $0; for multi-seat desktop still $0 flat!
    monthly_savings = max(0, claude_monthly - aither_monthly)
    annual_savings = monthly_savings * 12

    return {
        "seats": safe_seats,
        "current_plan": plan_key,
        "claude_monthly_usd": claude_monthly,
        "aither_platform": plat["id"],
        "aither_monthly_usd": aither_monthly,
        "monthly_savings_usd": monthly_savings,
        "annual_savings_usd": annual_savings,
        "per_seat_tax_eliminated": True,
    }


def build_twin_deployment_plan(
    *,
    platform_id: str = "desktop_self_hosted",
    business_name: str = "My Business",
    workspace_slug: str = "",
    departments: Optional[Sequence[str]] = None,
    privacy_mode: str = "sovereign",
    cloud_provider: str = "hetzner",
    ram_gb: Optional[float] = None,
    vram_gb: Optional[float] = None,
) -> Dict[str, Any]:
    """Generate a ready-to-provision .WORKFORCE Managed Agent Twin plan for platform of choice."""
    if platform_id not in PLATFORM_CATALOG:
        raise ValueError(
            f"Unknown hosting platform {platform_id!r}; expected one of {HOSTING_PLATFORMS}"
        )
    if privacy_mode not in PRIVACY_MODES:
        raise ValueError(f"Unknown privacy_mode {privacy_mode!r}; expected one of {PRIVACY_MODES}")

    slug = _normalize_workspace_slug(workspace_slug or business_name)
    chosen_dept_ids = (
        list(departments) if departments else [d.id for d in WORKFORCE_BUSINESS_DEPARTMENTS]
    )
    dept_objs = [_DEPT_BY_ID[d] for d in chosen_dept_ids if d in _DEPT_BY_ID]
    if not dept_objs:
        dept_objs = list(WORKFORCE_BUSINESS_DEPARTMENTS)

    all_agents: List[str] = []
    all_packs: List[str] = ["business-desk"]
    for d in dept_objs:
        for a in d.agents:
            if a not in all_agents:
                all_agents.append(a)
        for p in d.packs:
            if p not in all_packs:
                all_packs.append(p)

    model_posture = select_local_model_posture(ram_gb=ram_gb, vram_gb=vram_gb)
    plat = PLATFORM_CATALOG[platform_id]
    workspaces = build_workspace_links(business_name=business_name, workspace_slug=slug)
    provider = cloud_provider if cloud_provider in CLOUD_PROVIDERS else "hetzner"

    # Platform-specific concrete artifacts (zero hand-rolled bash scripts — declarative configs!)
    if platform_id == "desktop_self_hosted":
        provisioning = {
            "artifact_kind": "aitherdesk_business_installer",
            "zero_terminal": True,
            "steps": [
                "Download and open AitherDesk Business Edition (.exe / .dmg / .AppImage).",
                "Confirm 'Private on This PC ($0)' on Screen 1 — local AitherCore downloads "
                "automatically.",
                "Optionally drop your Claude Export ZIP on Screen 3 to populate Company Brain & "
                "AitherOne.",
                "Approve your first Morning Brief card on Screen 4.",
            ],
            "sync_mode": "local_only" if privacy_mode == "sovereign" else "aithercomet_optional",
            "egress_policy": "awwall_zero_cloud_egress"
            if privacy_mode == "sovereign"
            else "opencopilot_shield_redact",
        }
    elif platform_id == "office_box_awnix":
        provisioning = {
            "artifact_kind": "awnix_office_box_quadlets",
            "zero_terminal": True,
            "setup_url": "https://setup.local",
            "services": [
                "aither-zeroauthy.container",
                "aither-awrouter.container",
                "aither-aitherone.container",
                "aither-salescompel.container",
                "aither-nexus.service",
                "aither-awwall-egress.service",
            ],
            "steps": [
                "Plug Office Box into power and office Ethernet (or flash awnix Business USB).",
                "Open https://setup.local from any laptop browser to name your company and invite "
                "staff.",
                "Staff open AitherDesk on Windows/Mac and sign in with company email — auto-pairs "
                "over LAN.",
            ],
            "sync_mode": "lan_mesh_primary",
            "egress_policy": "awwall_zero_cloud_egress"
            if privacy_mode == "sovereign"
            else "opencopilot_shield_redact",
        }
    elif platform_id == "self_hosted_cloud":
        compose_yaml = _render_self_hosted_compose(
            slug=slug,
            model_id=model_posture["model"]["id"],
            privacy_mode=privacy_mode,
        )
        provisioning = {
            "artifact_kind": "docker_compose_sovereign_twin",
            "cloud_provider": provider,
            "zero_terminal": False,
            "compose_filename": f"docker-compose.{slug}.business.yml",
            "compose_yaml": compose_yaml,
            "steps": [
                f"Provision a single private VM on {provider} (16+ GB RAM or 12+ GB GPU).",
                f"Save docker-compose.{slug}.business.yml and start with Docker or Podman Compose.",
                "Finish company onboarding in browser at https://auth.<your-domain> via ZeroAuthy.",
                "Connect staff AitherDesk apps and openaw.org/one workspace via AitherComet.",
            ],
            "sync_mode": "aithercomet_bidirectional",
            "egress_policy": "awwall_strict_allowlist",
        }
    else:
        provisioning = {
            "artifact_kind": "aitherium_managed_sovereign_twin",
            "tenant_url": f"https://{slug}.aith.cloud",
            "zero_terminal": True,
            "exit_guarantee": "One-click full export of Company Brain, AitherOne Docs, CRM, and "
            "LoRA back to your PC anytime.",
            "steps": [
                "Sign in with Aionyn SSO at "
                "https://app.aitherium.com/?app=awcopilot&flavor=business.",
                "Select your .WORKFORCE roles and optionally drop your Claude export ZIP.",
                "Work immediately in AitherOne (openaw.org/one + Veil) and approve actions from "
                "Desktop or phone.",
            ],
            "sync_mode": "aithercomet_managed_cloud_twin",
            "egress_policy": "opencopilot_shield_redact",
        }

    return {
        "schema_version": "1.0.0",
        "flavor_id": FLAVOR_ID,
        "flavor_name": FLAVOR_NAME,
        "business_name": business_name or "My Business",
        "workspace_slug": slug,
        "privacy_mode": privacy_mode,
        "zero_anthropic": True,
        "opencopilot_shield_enabled": True,
        "platform": plat,
        "local_model_posture": model_posture,
        "workforce_twins": {
            "brand": "aitherium .WORKFORCE",
            "department_count": len(dept_objs),
            "departments": [d.to_dict() for d in dept_objs],
            "agent_roster": all_agents,
            "required_packs": all_packs,
        },
        "workspaces": workspaces,
        "provisioning": provisioning,
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }


def _render_self_hosted_compose(*, slug: str, model_id: str, privacy_mode: str) -> str:
    offline = "1" if privacy_mode == "sovereign" else "0"
    return (
        f"# Aither Business Desk — Self-Hosted .WORKFORCE Twin ({slug})\n"
        "services:\n"
        "  zeroauthy:\n"
        "    image: ghcr.io/occupysaas/zeroauthy:1.0.0-rc.3.2\n"
        "    restart: unless-stopped\n"
        "    ports:\n"
        '      - "127.0.0.1:8443:8443"\n'
        "    volumes:\n"
        "      - ./data/zeroauthy:/data\n"
        "  aither-router:\n"
        "    image: ghcr.io/aitherium/awrouter:latest\n"
        "    restart: unless-stopped\n"
        "    environment:\n"
        f"      AITHER_FLAVOR: {FLAVOR_ID}\n"
        f"      AITHER_BUSINESS_MODEL: {model_id}\n"
        f'      AITHER_OFFLINE: "{offline}"\n'
        '      OPENCOPILOT_SHIELD: "1"\n'
        "    ports:\n"
        '      - "127.0.0.1:8150:8150"\n'
        "  aither-business-desk:\n"
        "    image: ghcr.io/aitherium/awdk-business:latest\n"
        "    restart: unless-stopped\n"
        "    environment:\n"
        f"      AITHER_WORKSPACE_SLUG: {slug}\n"
        "      AITHER_ROUTER_URL: http://aither-router:8150\n"
        f"      AITHER_PRIVACY_MODE: {privacy_mode}\n"
        '      AITHER_OPENAW_SYNC: "1"\n'
        "    volumes:\n"
        "      - ./data/company-brain:/var/lib/aither/company-brain\n"
        "      - ./data/aitherone:/var/lib/aither/aitherone\n"
        "      - ./data/smb:/var/lib/aither/smb\n"
        "    depends_on:\n"
        "      - aither-router\n"
        "      - zeroauthy\n"
    )


@dataclass
class BusinessFlavorConfig:
    """Persisted user configuration for the Aither Business Desk flavor."""

    flavor_id: str = FLAVOR_ID
    enabled: bool = True
    business_name: str = "My Business"
    workspace_slug: str = "my-business"
    privacy_mode: str = "sovereign"
    hosting_platform: str = "desktop_self_hosted"
    cloud_provider: str = "hetzner"
    team_seats: int = 1
    current_claude_plan: str = "claude_team"
    hide_developer_surfaces: bool = True
    opencopilot_shield_enabled: bool = True
    enabled_departments: List[str] = field(
        default_factory=lambda: [d.id for d in WORKFORCE_BUSINESS_DEPARTMENTS]
    )
    watch_folders: List[str] = field(default_factory=list)
    claude_import_summary: Dict[str, Any] = field(default_factory=dict)
    updated_at: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "flavor_id": self.flavor_id,
            "enabled": self.enabled,
            "business_name": self.business_name,
            "workspace_slug": self.workspace_slug,
            "privacy_mode": self.privacy_mode,
            "hosting_platform": self.hosting_platform,
            "cloud_provider": self.cloud_provider,
            "team_seats": self.team_seats,
            "current_claude_plan": self.current_claude_plan,
            "hide_developer_surfaces": self.hide_developer_surfaces,
            "opencopilot_shield_enabled": self.opencopilot_shield_enabled,
            "enabled_departments": list(self.enabled_departments),
            "watch_folders": list(self.watch_folders),
            "claude_import_summary": dict(self.claude_import_summary),
            "updated_at": self.updated_at or datetime.now(timezone.utc).isoformat(),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "BusinessFlavorConfig":
        raw_privacy = str(data.get("privacy_mode") or "sovereign").strip().lower()
        privacy_mode = raw_privacy if raw_privacy in PRIVACY_MODES else "sovereign"
        raw_plat = str(data.get("hosting_platform") or "desktop_self_hosted").strip().lower()
        hosting_platform = raw_plat if raw_plat in HOSTING_PLATFORMS else "desktop_self_hosted"
        raw_prov = str(data.get("cloud_provider") or "hetzner").strip().lower()
        cloud_provider = raw_prov if raw_prov in CLOUD_PROVIDERS else "hetzner"
        business_name = str(data.get("business_name") or "My Business").strip() or "My Business"
        workspace_slug = _normalize_workspace_slug(str(data.get("workspace_slug") or business_name))
        raw_depts = data.get("enabled_departments")
        if isinstance(raw_depts, list):
            depts = [str(x).strip() for x in raw_depts if str(x).strip() in _DEPT_BY_ID]
        else:
            depts = [d.id for d in WORKFORCE_BUSINESS_DEPARTMENTS]
        if not depts:
            depts = [d.id for d in WORKFORCE_BUSINESS_DEPARTMENTS]

        raw_folders = data.get("watch_folders")
        folders = (
            [str(f).strip() for f in raw_folders if str(f).strip()]
            if isinstance(raw_folders, list)
            else []
        )

        return cls(
            flavor_id=FLAVOR_ID,
            enabled=bool(data.get("enabled", True)),
            business_name=business_name,
            workspace_slug=workspace_slug,
            privacy_mode=privacy_mode,
            hosting_platform=hosting_platform,
            cloud_provider=cloud_provider,
            team_seats=max(1, int(data.get("team_seats") or 1)),
            current_claude_plan=str(data.get("current_claude_plan") or "claude_team"),
            hide_developer_surfaces=bool(data.get("hide_developer_surfaces", True)),
            opencopilot_shield_enabled=bool(data.get("opencopilot_shield_enabled", True)),
            enabled_departments=depts,
            watch_folders=folders,
            claude_import_summary=dict(data.get("claude_import_summary") or {}),
            updated_at=str(data.get("updated_at") or ""),
        )


def load_business_config(aither_home: Optional[Path] = None) -> BusinessFlavorConfig:
    path = business_config_path(aither_home)
    if not path.is_file():
        return BusinessFlavorConfig()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, Mapping):
            return BusinessFlavorConfig.from_dict(raw)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        logger.debug("could not load business config from %s: %s", path, exc)
    return BusinessFlavorConfig()


def save_business_config(
    config: BusinessFlavorConfig,
    aither_home: Optional[Path] = None,
) -> Path:
    config.updated_at = datetime.now(timezone.utc).isoformat()
    return _atomic_write_json(business_config_path(aither_home), config.to_dict())


def get_business_status(
    *,
    aither_home: Optional[Path] = None,
    ram_gb: Optional[float] = None,
    vram_gb: Optional[float] = None,
) -> Dict[str, Any]:
    """Return full status snapshot for CLI, Genesis API, AitherVeil, and AitherDesk."""
    cfg = load_business_config(aither_home)
    twin_plan = build_twin_deployment_plan(
        platform_id=cfg.hosting_platform,
        business_name=cfg.business_name,
        workspace_slug=cfg.workspace_slug,
        departments=cfg.enabled_departments,
        privacy_mode=cfg.privacy_mode,
        cloud_provider=cfg.cloud_provider,
        ram_gb=ram_gb,
        vram_gb=vram_gb,
    )
    savings = estimate_claude_savings(
        seats=cfg.team_seats,
        current_plan=cfg.current_claude_plan,
        hosting_platform=cfg.hosting_platform,
    )
    return {
        "ok": True,
        "flavor_id": FLAVOR_ID,
        "flavor_name": FLAVOR_NAME,
        "version": FLAVOR_VERSION,
        "config": cfg.to_dict(),
        "local_model_posture": twin_plan["local_model_posture"],
        "workforce_twins": twin_plan["workforce_twins"],
        "platform": twin_plan["platform"],
        "workspaces": twin_plan["workspaces"],
        "claude_savings": savings,
        "available_platforms": list(PLATFORM_CATALOG.values()),
        "cloud_egress_bytes": 0 if cfg.privacy_mode == "sovereign" else None,
    }


def configure_business_flavor(
    *,
    aither_home: Optional[Path] = None,
    business_name: Optional[str] = None,
    workspace_slug: Optional[str] = None,
    privacy_mode: Optional[str] = None,
    hosting_platform: Optional[str] = None,
    cloud_provider: Optional[str] = None,
    team_seats: Optional[int] = None,
    current_claude_plan: Optional[str] = None,
    enabled_departments: Optional[Sequence[str]] = None,
    hide_developer_surfaces: Optional[bool] = None,
    watch_folders: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Update and atomically persist the Business Desk flavor configuration."""
    cfg = load_business_config(aither_home)
    if business_name is not None and business_name.strip():
        cfg.business_name = business_name.strip()
        if workspace_slug is None:
            cfg.workspace_slug = _normalize_workspace_slug(cfg.business_name)
    if workspace_slug is not None and workspace_slug.strip():
        cfg.workspace_slug = _normalize_workspace_slug(workspace_slug)
    if privacy_mode is not None:
        pm = privacy_mode.strip().lower()
        if pm not in PRIVACY_MODES:
            raise ValueError(
                f"Invalid privacy_mode {privacy_mode!r}; expected one of {PRIVACY_MODES}"
            )
        cfg.privacy_mode = pm
    if hosting_platform is not None:
        hp = hosting_platform.strip().lower()
        if hp not in HOSTING_PLATFORMS:
            raise ValueError(
                f"Invalid hosting_platform {hosting_platform!r}; "
                f"expected one of {HOSTING_PLATFORMS}"
            )
        cfg.hosting_platform = hp
    if cloud_provider is not None:
        cp = cloud_provider.strip().lower()
        if cp not in CLOUD_PROVIDERS:
            raise ValueError(
                f"Invalid cloud_provider {cloud_provider!r}; expected one of {CLOUD_PROVIDERS}"
            )
        cfg.cloud_provider = cp
    if team_seats is not None:
        cfg.team_seats = max(1, int(team_seats))
    if current_claude_plan is not None and current_claude_plan in CLAUDE_PLAN_MONTHLY_USD:
        cfg.current_claude_plan = current_claude_plan
    if enabled_departments is not None:
        valid = [d.strip() for d in enabled_departments if d.strip() in _DEPT_BY_ID]
        if not valid:
            raise ValueError("enabled_departments must contain at least one valid department id")
        cfg.enabled_departments = valid
    if hide_developer_surfaces is not None:
        cfg.hide_developer_surfaces = bool(hide_developer_surfaces)
    if watch_folders is not None:
        cfg.watch_folders = [str(p).strip() for p in watch_folders if str(p).strip()]

    cfg.enabled = True
    saved_path = save_business_config(cfg, aither_home=aither_home)
    status = get_business_status(aither_home=aither_home)
    status["config_path"] = str(saved_path)
    return status


# ── CLI Surface (`adk business ...`) ──────────────────────────────────────────


def add_business_parser(subparsers: Any) -> Any:
    """Register `adk business` subcommands on the main adk CLI."""
    bp = subparsers.add_parser(
        "business",
        help=(
            "Aither Business Desk — non-technical business flavor, AitherOne, AitherCore local "
            "models, .WORKFORCE twins & Claude migration"
        ),
    )
    bsub = bp.add_subparsers(dest="business_command")

    p_status = bsub.add_parser(
        "status",
        help=(
            "Show active Business Desk posture, AitherCore model, .WORKFORCE twins, and workspace "
            "links"
        ),
    )
    p_status.add_argument("--json", action="store_true", help="Machine-readable JSON output")

    p_init = bsub.add_parser(
        "init", help="Configure Aither Business Desk flavor (self-hosted first)"
    )
    p_init.add_argument("--name", dest="business_name", default="", help="Company or business name")
    p_init.add_argument(
        "--workspace",
        dest="workspace_slug",
        default="",
        help="Workspace slug for openaw.org/one & aitherium",
    )
    p_init.add_argument(
        "--privacy",
        dest="privacy_mode",
        choices=list(PRIVACY_MODES),
        default="sovereign",
        help=(
            "Privacy mode: sovereign ($0 local, default) | balanced (shield-protected hybrid) | "
            "managed"
        ),
    )
    p_init.add_argument(
        "--platform",
        dest="hosting_platform",
        choices=list(HOSTING_PLATFORMS),
        default="desktop_self_hosted",
        help="Hosting platform of choice for .WORKFORCE agent twins",
    )
    p_init.add_argument(
        "--cloud-provider",
        dest="cloud_provider",
        choices=list(CLOUD_PROVIDERS),
        default="hetzner",
        help="Target provider when --platform=self_hosted_cloud",
    )
    p_init.add_argument(
        "--seats", type=int, default=1, help="Team seat count for savings calculation"
    )
    p_init.add_argument("--json", action="store_true", help="Machine-readable JSON output")

    p_models = bsub.add_parser(
        "models",
        help=(
            "Detect hardware and recommend the right AitherCore / AitherZeal / Bonsai 2.5 local "
            "model"
        ),
    )
    p_models.add_argument("--ram-gb", type=float, default=None, help="Override detected RAM (GB)")
    p_models.add_argument(
        "--vram-gb", type=float, default=None, help="Override detected GPU VRAM (GB)"
    )
    p_models.add_argument("--json", action="store_true", help="Machine-readable JSON output")

    p_twins = bsub.add_parser(
        "twins",
        help="Generate a .WORKFORCE Managed Agent Twin deployment plan for your platform of choice",
    )
    p_twins.add_argument(
        "--platform",
        dest="hosting_platform",
        choices=list(HOSTING_PLATFORMS),
        default="desktop_self_hosted",
    )
    p_twins.add_argument(
        "--cloud-provider", dest="cloud_provider", choices=list(CLOUD_PROVIDERS), default="hetzner"
    )
    p_twins.add_argument(
        "--privacy", dest="privacy_mode", choices=list(PRIVACY_MODES), default="sovereign"
    )
    p_twins.add_argument(
        "--departments", default="", help="Comma-separated department ids (default: all)"
    )
    p_twins.add_argument(
        "--write-compose",
        default="",
        help="Optional path to write docker-compose.business.yml (for self_hosted_cloud)",
    )
    p_twins.add_argument("--json", action="store_true", help="Machine-readable JSON output")

    p_mig = bsub.add_parser(
        "migrate-claude",
        help=(
            "Import Claude / Anthropic exports, projects, CLAUDE.md, and MCP configs locally (0 "
            "bytes uploaded)"
        ),
    )
    p_mig.add_argument(
        "--export-zip", default="", help="Path to claude.ai Export Data ZIP or extracted directory"
    )
    p_mig.add_argument("--desktop-config", default="", help="Path to claude_desktop_config.json")
    p_mig.add_argument(
        "--claude-md", default="", help="Path to CLAUDE.md or project instructions file"
    )
    p_mig.add_argument(
        "--business-name", default="", help="Business name for imported AitherOne workspace"
    )
    p_mig.add_argument("--json", action="store_true", help="Machine-readable JSON output")

    p_ws = bsub.add_parser(
        "workspaces", help="Show openaw.org, AitherOne, Veil, and AitherDesk workspace links"
    )
    p_ws.add_argument("--json", action="store_true", help="Machine-readable JSON output")

    return bp


def cmd_business(args: Any) -> int:
    """Execute `adk business <subcommand>`."""
    subcmd = getattr(args, "business_command", None) or "status"
    as_json = bool(getattr(args, "json", False))

    if subcmd == "status":
        data = get_business_status()
        if as_json:
            print(json.dumps(data, indent=2))
        else:
            cfg = data["config"]
            model = data["local_model_posture"]["model"]
            print(f"{FLAVOR_NAME} ({cfg['business_name']} · workspace: {cfg['workspace_slug']})")
            print(
                f"  Privacy Mode : {cfg['privacy_mode']} "
                f"(cloud egress: {data['cloud_egress_bytes']} bytes)"
            )
            print(f"  Twin Platform: {data['platform']['label']}")
            print(
                f"  Local Brain  : {model['display_name']} "
                f"({model['size_gib']} GB · {model['runtime']})"
            )
            print(
                f"  .WORKFORCE   : {data['workforce_twins']['department_count']} departments "
                f"({', '.join(data['workforce_twins']['agent_roster'])})"
            )
            print(f"  AitherOne    : {data['workspaces']['openaw_org']['aitherone_workspace']}")
            print(f"  Aitherium OS : {data['workspaces']['aitherium']['veil_business_copilot']}")
        return 0

    if subcmd == "init":
        data = configure_business_flavor(
            business_name=getattr(args, "business_name", "") or None,
            workspace_slug=getattr(args, "workspace_slug", "") or None,
            privacy_mode=getattr(args, "privacy_mode", "sovereign"),
            hosting_platform=getattr(args, "hosting_platform", "desktop_self_hosted"),
            cloud_provider=getattr(args, "cloud_provider", "hetzner"),
            team_seats=getattr(args, "seats", 1),
        )
        if as_json:
            print(json.dumps(data, indent=2))
        else:
            print(f"Configured {FLAVOR_NAME} for {data['config']['business_name']}.")
            print(f"  Saved to    : {data['config_path']}")
            print(f"  Local Brain : {data['local_model_posture']['plain_english']}")
            print(f"  AitherOne   : {data['workspaces']['openaw_org']['aitherone_workspace']}")
        return 0

    if subcmd == "models":
        posture = select_local_model_posture(
            ram_gb=getattr(args, "ram_gb", None),
            vram_gb=getattr(args, "vram_gb", None),
        )
        if as_json:
            print(json.dumps(posture, indent=2))
        else:
            print(posture["plain_english"])
            print(f"  Recommended : {posture['model']['display_name']} ({posture['model']['id']})")
            print(f"  LoRA Expert : {posture['lora_cartridge']}")
        return 0

    if subcmd == "twins":
        cfg = load_business_config()
        raw_depts = (getattr(args, "departments", "") or "").strip()
        dept_list = [d.strip() for d in raw_depts.split(",") if d.strip()] if raw_depts else None
        plan = build_twin_deployment_plan(
            platform_id=getattr(args, "hosting_platform", cfg.hosting_platform),
            business_name=cfg.business_name,
            workspace_slug=cfg.workspace_slug,
            departments=dept_list,
            privacy_mode=getattr(args, "privacy_mode", cfg.privacy_mode),
            cloud_provider=getattr(args, "cloud_provider", cfg.cloud_provider),
        )
        write_compose = (getattr(args, "write_compose", "") or "").strip()
        if write_compose and plan["provisioning"].get("compose_yaml"):
            out = Path(write_compose).expanduser()
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(plan["provisioning"]["compose_yaml"], encoding="utf-8")
            plan["compose_written_to"] = str(out)
        if as_json:
            print(json.dumps(plan, indent=2))
        else:
            print(f".WORKFORCE Managed Twin Plan — {plan['platform']['label']}")
            roster = ", ".join(plan["workforce_twins"]["agent_roster"])
            print(
                f"  Departments : {plan['workforce_twins']['department_count']} "
                f"| Agents: {roster}"
            )
            for i, step in enumerate(plan["provisioning"]["steps"], 1):
                print(f"  {i}. {step}")
        return 0

    if subcmd == "migrate-claude":
        from adk.shell.claude_export_ingest import migrate_claude_workspace

        cfg = load_business_config()
        res = migrate_claude_workspace(
            export_zip=getattr(args, "export_zip", "") or None,
            desktop_config=getattr(args, "desktop_config", "") or None,
            claude_md=getattr(args, "claude_md", "") or None,
            business_name=getattr(args, "business_name", "") or cfg.business_name,
        )
        if as_json:
            print(json.dumps(res, indent=2))
        else:
            print("Claude -> Aither Business Desk migration complete (0 bytes sent to cloud):")
            print(f"  Projects imported      : {res['projects_imported']}")
            print(f"  Conversations imported : {res['conversations_imported']}")
            print(f"  Instructions imported  : {res['instructions_imported']}")
            print(f"  MCP connectors mapped  : {res['mcp_connectors_imported']}")
            print(f"  Secrets redacted       : {res['secrets_redacted']}")
            print(f"  Company Brain folder   : {res['brain_output_dir']}")
            print(f"  AitherOne import index : {res['aitherone_index_path']}")
        return 0

    if subcmd == "workspaces":
        cfg = load_business_config()
        ws = build_workspace_links(
            business_name=cfg.business_name, workspace_slug=cfg.workspace_slug
        )
        if as_json:
            print(json.dumps(ws, indent=2))
        else:
            print(f"Workspaces for {ws['business_name']} ({ws['workspace_slug']}):")
            print(f"  openaw.org AitherOne : {ws['openaw_org']['aitherone_workspace']}")
            print(f"  openaw.org Business  : {ws['openaw_org']['business_hub']}")
            print(f"  Aitherium Veil Desk  : {ws['aitherium']['veil_business_copilot']}")
            print(f"  Aitherium AitherOne  : {ws['aitherium']['veil_aitherone']}")
            print(f"  .WORKFORCE Twins     : {ws['aitherium']['workforce_twins']}")
            print(f"  Local AitherDesk     : {ws['local_desk']['business_home']}")
        return 0

    return 1
