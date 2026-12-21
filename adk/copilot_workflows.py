"""Unified Aither + OpenCopilot + awsh + awdk Default Runtime & Workflow Plugin Loader.

Makes **Aither + OpenCopilot + awsh + awdk** (backed by ``aither-fusion`` and
``AitherCore-14B-Spine-v2.1``) the canonical default agent runtime, shipping
**Coding** (``coding``) as the always-unlocked ``$0`` Free Default workflow and
providing a typed, fail-closed **Copilot Multi-Agent Workflow Plugin** loader
for vertical task-engineering workflows (``deep-research``, ``business-ops``,
``creative-studio``, ``security-soc``, plus custom local plugin manifests).

Canonical schema aligns 1:1 with ``config/copilot_workflows/*.workflow.yaml``,
Genesis ``/v1/copilot/workflows``, and ``copilot_workflow_plugins_shop_spec.yaml``.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Literal, Mapping, Optional, Sequence, Tuple

WorkflowTier = Literal["free", "pro", "enterprise"]
FusionPreset = Literal["sovereign", "balanced", "max"]

DEFAULT_RUNTIME_STACK = "Aither + OpenCopilot + awsh + awdk"
DEFAULT_FUSION_ENGINE = "aither-fusion"
DEFAULT_MODEL = "AitherCore-14B-Spine-v2.1"
DEFAULT_WORKFLOW_ID = "coding"

SHOP_BASE_URL = "https://shop.aitherium.com/shop"
ALL_ACCESS_SKU = "copilot_all_access_pass"
ALL_ACCESS_URL = f"{SHOP_BASE_URL}/{ALL_ACCESS_SKU}"
UPRIZEOS_ENTERPRISE_SKU = "uprizeos_enterprise"
PAID_BUNDLE_SKUS: Tuple[str, ...] = (ALL_ACCESS_SKU,)

VALID_TIERS: Tuple[WorkflowTier, ...] = ("free", "pro", "enterprise")
VALID_FUSION_PRESETS: Tuple[FusionPreset, ...] = ("sovereign", "balanced", "max")

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_MANIFEST_SUFFIXES: Tuple[str, ...] = (".workflow.yaml", ".workflow.yml", ".workflow.json")


class WorkflowNotFoundError(KeyError):
    """Raised when a requested Copilot workflow plugin ID is unknown."""


@dataclass(frozen=True)
class CopilotWorkflowSpec:
    """Typed declarative specification for a Copilot Multi-Agent Workflow Plugin."""

    id: str
    name: str
    tagline: str
    description: str
    category: str
    task_domain: str
    tier: WorkflowTier
    shop_sku: str
    agents: Tuple[str, ...]
    fusion_preset: FusionPreset
    fusion_mode: str
    lora_cartridge: str
    required_packs: Tuple[str, ...]
    notebook_template: str
    anb_output_type: str
    version: str = "1.0.0"
    is_default: bool = False
    bundle_skus: Tuple[str, ...] = ()
    entitlement_key: str = ""
    price_label: str = ""
    upgrade_url: str = ""
    runtime_stack: str = DEFAULT_RUNTIME_STACK
    default_model: str = DEFAULT_MODEL
    highlights: Tuple[str, ...] = ()
    cli_use_cmd: str = ""
    awsh_cmd: str = ""

    def __post_init__(self) -> None:
        norm_id = (self.id or "").strip().lower()
        if not _SLUG_RE.match(norm_id):
            raise ValueError(
                f"Invalid workflow id {self.id!r}: must match {_SLUG_RE.pattern}"
            )
        object.__setattr__(self, "id", norm_id)

        if not (self.name or "").strip():
            raise ValueError(f"Workflow {norm_id!r} requires a non-empty name")
        if self.tier not in VALID_TIERS:
            raise ValueError(
                f"Workflow {norm_id!r} has invalid tier {self.tier!r}; expected one of {VALID_TIERS}"
            )
        if self.fusion_preset not in VALID_FUSION_PRESETS:
            raise ValueError(
                f"Workflow {norm_id!r} has invalid fusion_preset {self.fusion_preset!r}; "
                f"expected one of {VALID_FUSION_PRESETS}"
            )
        norm_agents = tuple(a.strip().lower() for a in self.agents if str(a).strip())
        if not norm_agents:
            raise ValueError(f"Workflow {norm_id!r} must declare at least one agent")
        object.__setattr__(self, "agents", norm_agents)

        if not (self.lora_cartridge or "").strip():
            raise ValueError(f"Workflow {norm_id!r} must declare a lora_cartridge")

        if not self.entitlement_key:
            object.__setattr__(self, "entitlement_key", f"copilot.workflow.{norm_id}")
        if not self.cli_use_cmd:
            object.__setattr__(self, "cli_use_cmd", f"adk copilot use {norm_id}")
        if not self.awsh_cmd:
            object.__setattr__(self, "awsh_cmd", f"awsh --workflow {norm_id}")
        if not self.price_label:
            object.__setattr__(self, "price_label", "$0 · Free Default" if self.tier == "free" else "")
        if not self.upgrade_url and self.tier != "free" and self.shop_sku:
            object.__setattr__(self, "upgrade_url", f"{SHOP_BASE_URL}/{self.shop_sku}")
        if not self.bundle_skus and self.tier != "free":
            object.__setattr__(self, "bundle_skus", PAID_BUNDLE_SKUS)
        if not self.runtime_stack:
            object.__setattr__(self, "runtime_stack", DEFAULT_RUNTIME_STACK)
        if not self.default_model:
            object.__setattr__(self, "default_model", DEFAULT_MODEL)

    @property
    def is_free(self) -> bool:
        return self.tier == "free" or self.is_default

    @property
    def cartridge_id(self) -> str:
        """Short cartridge id for ``adk.aithercore_local.CARTRIDGE_CATALOG``."""
        raw = (self.lora_cartridge or "").strip().lower()
        return raw.split("/", 1)[-1] if "/" in raw else raw

    def to_dict(self) -> Dict[str, Any]:
        """Serialize to the canonical 26-field JSON/YAML manifest contract."""
        return {
            "id": self.id,
            "version": self.version,
            "name": self.name,
            "tagline": self.tagline,
            "description": self.description,
            "category": self.category,
            "task_domain": self.task_domain,
            "tier": self.tier,
            "is_default": self.is_default,
            "shop_sku": self.shop_sku,
            "bundle_skus": list(self.bundle_skus),
            "entitlement_key": self.entitlement_key,
            "price_label": self.price_label,
            "upgrade_url": self.upgrade_url,
            "runtime_stack": self.runtime_stack,
            "default_model": self.default_model,
            "agents": list(self.agents),
            "fusion_preset": self.fusion_preset,
            "fusion_mode": self.fusion_mode,
            "lora_cartridge": self.lora_cartridge,
            "required_packs": list(self.required_packs),
            "notebook_template": self.notebook_template,
            "anb_output_type": self.anb_output_type,
            "highlights": list(self.highlights),
            "cli_use_cmd": self.cli_use_cmd,
            "awsh_cmd": self.awsh_cmd,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "CopilotWorkflowSpec":
        """Parse and validate a workflow manifest dict (canonical keys + defensive alias fallback)."""
        if not isinstance(raw, Mapping):
            raise ValueError("Workflow manifest must be a YAML/JSON mapping")

        def _tuple_str(val: Any) -> Tuple[str, ...]:
            if val is None:
                return ()
            if isinstance(val, str):
                return tuple(item.strip() for item in val.split(",") if item.strip())
            if isinstance(val, Iterable):
                return tuple(str(item).strip() for item in val if str(item).strip())
            return ()

        tier_raw = str(raw.get("tier") or "pro").strip().lower()
        preset_raw = str(raw.get("fusion_preset") or "balanced").strip().lower()
        wf_id = str(raw.get("id") or "").strip().lower()
        name = str(raw.get("name") or wf_id.replace("-", " ").title()).strip()
        task_domain = str(raw.get("task_domain") or raw.get("category") or name).strip()
        category = str(raw.get("category") or task_domain.lower().replace(" ", "_")).strip()

        default_model = str(
            raw.get("default_model") or raw.get("base_model") or DEFAULT_MODEL
        ).strip()
        cli_use_cmd = str(
            raw.get("cli_use_cmd")
            or raw.get("cli_command")
            or (f"adk copilot use {wf_id}" if wf_id else "")
        ).strip()
        awsh_cmd = str(
            raw.get("awsh_cmd") or (f"awsh --workflow {wf_id}" if wf_id else "")
        ).strip()
        highlights = _tuple_str(
            raw.get("highlights")
            if raw.get("highlights") is not None
            else raw.get("domain_shift_highlights")
        )
        bundle_skus = _tuple_str(raw.get("bundle_skus"))
        if not bundle_skus and tier_raw != "free":
            bundle_skus = PAID_BUNDLE_SKUS

        return cls(
            id=wf_id,
            version=str(raw.get("version") or "1.0.0").strip(),
            name=name,
            tagline=str(raw.get("tagline") or "").strip(),
            description=str(raw.get("description") or raw.get("tagline") or "").strip(),
            category=category,
            task_domain=task_domain,
            tier=tier_raw,  # type: ignore[arg-type]
            is_default=bool(raw.get("is_default", wf_id == DEFAULT_WORKFLOW_ID and tier_raw == "free")),
            shop_sku=str(raw.get("shop_sku") or (f"copilot_plugin_{wf_id.replace('-', '_')}" if wf_id else "")).strip(),
            bundle_skus=bundle_skus,
            entitlement_key=str(raw.get("entitlement_key") or "").strip(),
            price_label=str(raw.get("price_label") or "").strip(),
            upgrade_url=str(raw.get("upgrade_url") or "").strip(),
            runtime_stack=str(raw.get("runtime_stack") or DEFAULT_RUNTIME_STACK).strip(),
            default_model=default_model,
            agents=_tuple_str(raw.get("agents")),
            fusion_preset=preset_raw,  # type: ignore[arg-type]
            fusion_mode=str(raw.get("fusion_mode") or "code_edit").strip(),
            lora_cartridge=str(raw.get("lora_cartridge") or "").strip(),
            required_packs=_tuple_str(raw.get("required_packs")),
            notebook_template=str(raw.get("notebook_template") or "").strip(),
            anb_output_type=str(raw.get("anb_output_type") or "").strip(),
            highlights=highlights,
            cli_use_cmd=cli_use_cmd,
            awsh_cmd=awsh_cmd,
        )


#: Canonical built-in workflow shelf matching ``config/copilot_workflows/*.workflow.yaml`` 1:1.
#: ``coding`` is always installed & free ($0); the 4 task-engineering plugins ship in the catalog
#: for discovery, install, and fail-closed entitlement upsell.
BUILTIN_WORKFLOW_SPECS: Tuple[CopilotWorkflowSpec, ...] = (
    CopilotWorkflowSpec(
        id="coding",
        version="1.0.0",
        name="Coding",
        tagline="Free default software engineering copilot — Aither + Demiurge + Ignis",
        description=(
            "Out-of-the-box software engineering workflow powered by Aither + OpenCopilot + "
            "awsh + awdk over the balanced aither-fusion coding pipeline, CodeGraph, "
            "Prospector, Headroom, and concurrent-safe awgit."
        ),
        category="software_engineering",
        task_domain="Software Engineering",
        tier="free",
        is_default=True,
        shop_sku="opencopilot_coding_free",
        bundle_skus=(),
        entitlement_key="copilot.workflow.coding",
        price_label="$0 · Free Default",
        upgrade_url="",
        runtime_stack=DEFAULT_RUNTIME_STACK,
        default_model=DEFAULT_MODEL,
        agents=("aither", "demiurge", "ignis"),
        fusion_preset="balanced",
        fusion_mode="code_edit",
        lora_cartridge="aithercore/coding",
        required_packs=("codegraph", "prospector", "headroom", "awgit"),
        notebook_template="code_review.anb",
        anb_output_type="Verified Patch & PR Review (.anb)",
        highlights=(
            "Always unlocked free default ($0) across Aither, OpenCopilot, awsh, and awdk",
            "Multi-agent code engineering crew: Aither (orchestrator) + Demiurge (builder) + Ignis (adversarial verifier)",
            "AitherCore aithercore/coding LoRA cartridge over balanced aither-fusion code_edit pipeline",
            "Native CodeGraph, Prospector, Headroom, and concurrent-safe awgit tooling",
        ),
        cli_use_cmd="adk copilot use coding",
        awsh_cmd="awsh --workflow coding",
    ),
    CopilotWorkflowSpec(
        id="deep-research",
        version="1.0.0",
        name="Deep Research",
        tagline="Multi-source synthesis, LyraWiki ingestion, and cited .anb research dossiers",
        description=(
            "Transforms OpenCopilot from software engineering into autonomous deep research "
            "task engineering: Lyra + Vera + Aither orchestrate keyless multi-engine "
            "AitherSearch sweeps, deep-research knowledge graphs, LyraWiki ingestion, "
            "Fusion QA synthesis, and cited .anb report export."
        ),
        category="research",
        task_domain="Deep Research",
        tier="pro",
        is_default=False,
        shop_sku="copilot_plugin_deep_research",
        bundle_skus=PAID_BUNDLE_SKUS,
        entitlement_key="copilot.workflow.deep-research",
        price_label="$29/mo",
        upgrade_url=f"{SHOP_BASE_URL}/copilot_plugin_deep_research",
        runtime_stack=DEFAULT_RUNTIME_STACK,
        default_model=DEFAULT_MODEL,
        agents=("lyra", "vera", "aither"),
        fusion_preset="balanced",
        fusion_mode="qa",
        lora_cartridge="aithercore/aitheros",
        required_packs=("deep-research", "aither-search", "lyra-wiki"),
        notebook_template="deep_research_report.anb",
        anb_output_type="Cited Research Dossier (.anb)",
        highlights=(
            "Swaps coding crew for Lyra (research lead) + Vera (fact verification) + Aither",
            "Switches aither-fusion into balanced QA synthesis with AitherSearch and deep-research pack",
            "Ingests verified findings into LyraWiki knowledge graphs automatically",
            "Exports auditable, citation-backed .anb research dossiers (Markdown/PDF/DOCX)",
        ),
        cli_use_cmd="adk copilot use deep-research",
        awsh_cmd="awsh --workflow deep-research",
    ),
    CopilotWorkflowSpec(
        id="business-ops",
        version="1.0.0",
        name="Business Ops",
        tagline="Revenue ops, sovereign email, SalesCompel CRM, and executive Decision Cards",
        description=(
            "Turns OpenCopilot into a Business & Revenue Ops task-engineering desk: "
            "Prospero + Hera + Hermes + Aither coordinate aither-mail triage, SalesCompel "
            "CRM deal velocity, awrise scheduling, and structured Decision Cards."
        ),
        category="business_ops",
        task_domain="Business & Revenue Ops",
        tier="pro",
        is_default=False,
        shop_sku="copilot_plugin_business_ops",
        bundle_skus=PAID_BUNDLE_SKUS,
        entitlement_key="copilot.workflow.business-ops",
        price_label="$39/mo",
        upgrade_url=f"{SHOP_BASE_URL}/copilot_plugin_business_ops",
        runtime_stack=DEFAULT_RUNTIME_STACK,
        default_model=DEFAULT_MODEL,
        agents=("prospero", "hera", "hermes", "aither"),
        fusion_preset="balanced",
        fusion_mode="business_ops",
        lora_cartridge="aithercore/business-ops",
        required_packs=("aither-mail", "salescompel", "awrise", "awdecide"),
        notebook_template="business_ops_brief.anb",
        anb_output_type="Executive Ops Brief & Decision Cards (.anb)",
        highlights=(
            "Activates Prospero + Hera + Hermes + Aither for end-to-end revenue and ops workflows",
            "Loads aithercore/business-ops LoRA over balanced aither-fusion business_ops triage",
            "Connects sovereign aither-mail, SalesCompel CRM, awrise schedules, and Decision Cards",
            "Outputs approval-ready executive ops briefs and .anb decision trails",
        ),
        cli_use_cmd="adk copilot use business-ops",
        awsh_cmd="awsh --workflow business-ops",
    ),
    CopilotWorkflowSpec(
        id="creative-studio",
        version="1.0.0",
        name="Creative Studio",
        tagline="Multimodal media pipelines — Eusyra Studio, Media-Forge, Character Forge & Sticker Packs",
        description=(
            "Transforms OpenCopilot into a Creative Production task-engineering studio: "
            "Iris + Saga + Aither direct Eusyra Studio, Media-Forge rendering, Character "
            "Forge asset consistency, and Discord Sticker Packs on the aithercore/multimedia "
            "cartridge."
        ),
        category="creative_studio",
        task_domain="Creative Production",
        tier="pro",
        is_default=False,
        shop_sku="copilot_plugin_creative_studio",
        bundle_skus=PAID_BUNDLE_SKUS,
        entitlement_key="copilot.workflow.creative-studio",
        price_label="$29/mo",
        upgrade_url=f"{SHOP_BASE_URL}/copilot_plugin_creative_studio",
        runtime_stack=DEFAULT_RUNTIME_STACK,
        default_model=DEFAULT_MODEL,
        agents=("iris", "saga", "aither"),
        fusion_preset="balanced",
        fusion_mode="creative",
        lora_cartridge="aithercore/multimedia",
        required_packs=("eusyra-studio", "media-forge", "character-forge", "discord-sticker-packs"),
        notebook_template="auto_video_marketing.anb",
        anb_output_type="Storyboard & Media Production Pack (.anb)",
        highlights=(
            "Switches crew to Iris (art direction & media) + Saga (narrative) + Aither",
            "Loads aithercore/multimedia LoRA cartridge for visual, audio, and 3D pipelines",
            "Drives Eusyra Studio, Media-Forge, Character Forge, and Discord Sticker Packs",
            "Exports reproducible .anb storyboard and multi-asset production manifests",
        ),
        cli_use_cmd="adk copilot use creative-studio",
        awsh_cmd="awsh --workflow creative-studio",
    ),
    CopilotWorkflowSpec(
        id="security-soc",
        version="1.0.0",
        name="Security SOC",
        tagline="Zero-trust defense, AitherMicroSec playbooks, awpatch/awwall & signed awseal evidence",
        description=(
            "Elevates OpenCopilot into an Enterprise Security & Compliance SOC workflow: "
            "Athena + Ignis + Aither orchestrate AitherMicroSec incident response, awpatch "
            "vulnerability remediation, awwall firewall enforcement, ZeroAuthy attestation, "
            "and awseal compliance evidence packs."
        ),
        category="security_soc",
        task_domain="Security & Compliance",
        tier="enterprise",
        is_default=False,
        shop_sku="copilot_plugin_security_soc",
        bundle_skus=PAID_BUNDLE_SKUS,
        entitlement_key="copilot.workflow.security-soc",
        price_label="$199/mo",
        upgrade_url=f"{SHOP_BASE_URL}/copilot_plugin_security_soc",
        runtime_stack=DEFAULT_RUNTIME_STACK,
        default_model=DEFAULT_MODEL,
        agents=("athena", "ignis", "aither"),
        fusion_preset="max",
        fusion_mode="security_soc",
        lora_cartridge="aithercore/engineering",
        required_packs=("aither-microsec", "awpatch", "awwall", "zeroauthy", "awseal"),
        notebook_template="security_audit.anb",
        anb_output_type="Signed Compliance Evidence Pack (.anb)",
        highlights=(
            "Engages Athena (security lead) + Ignis (adversarial red-team verifier) + Aither",
            "Loads aithercore/engineering LoRA with Frontier Max Fusion security_soc pipeline",
            "Orchestrates AitherMicroSec, awpatch, awwall, ZeroAuthy, and cryptographic awseal",
            "Generates tamper-evident .anb compliance and incident-response evidence packs",
        ),
        cli_use_cmd="adk copilot use security-soc",
        awsh_cmd="awsh --workflow security-soc",
    ),
)

BUILTIN_WORKFLOW_MAP: Dict[str, CopilotWorkflowSpec] = {
    spec.id: spec for spec in BUILTIN_WORKFLOW_SPECS
}


@dataclass(frozen=True)
class WorkflowEntitlementDecision:
    """Result of fail-closed entitlement evaluation for one workflow."""

    workflow_id: str
    entitled: bool
    source: str
    reason: str
    upgrade_hint: str = ""
    shop_sku: str = ""
    upgrade_url: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "workflow_id": self.workflow_id,
            "entitled": self.entitled,
            "source": self.source,
            "reason": self.reason,
            "upgrade_hint": self.upgrade_hint,
            "shop_sku": self.shop_sku,
            "upgrade_url": self.upgrade_url,
        }


class WorkflowEntitlementError(PermissionError):
    """Fail-closed exception raised when activating an unentitled paid workflow."""

    def __init__(
        self,
        spec: CopilotWorkflowSpec,
        decision: WorkflowEntitlementDecision,
    ) -> None:
        self.spec = spec
        self.decision = decision
        self.payload: Dict[str, Any] = {
            "ok": False,
            "error": "workflow_entitlement_required",
            "message": decision.reason,
            "workflow_id": spec.id,
            "name": spec.name,
            "tier": spec.tier,
            "shop_sku": spec.shop_sku,
            "bundle_skus": list(spec.bundle_skus),
            "entitlement_key": spec.entitlement_key,
            "price_label": spec.price_label,
            "upgrade_url": spec.upgrade_url,
            "all_access_sku": ALL_ACCESS_SKU,
            "all_access_url": ALL_ACCESS_URL,
            "cli_use_cmd": spec.cli_use_cmd,
            "highlights": list(spec.highlights),
        }
        super().__init__(decision.upgrade_hint or decision.reason)


@dataclass(frozen=True)
class ResolvedWorkflowRuntime:
    """Resolved Aither + OpenCopilot + awsh + awdk runtime configuration."""

    workflow: CopilotWorkflowSpec
    entitlement: WorkflowEntitlementDecision
    installed: bool
    stack: str = DEFAULT_RUNTIME_STACK
    fusion_engine: str = DEFAULT_FUSION_ENGINE
    lora_cartridge_info: Tuple[Tuple[str, Any], ...] = ()
    pack_status: Tuple[Tuple[Tuple[str, Any], ...], ...] = ()
    fusion_route: str = "aither-fusion/balanced/code_edit"
    aitherflow_pipeline: str = "copilot.coding.default"

    def to_runtime_config(self) -> Dict[str, Any]:
        """Serialize ``runtime_config`` matching Genesis ``POST /activate`` 200 shape."""
        return {
            "stack": self.stack,
            "fusion_engine": self.fusion_engine,
            "fusion_preset": self.workflow.fusion_preset,
            "fusion_mode": self.workflow.fusion_mode,
            "default_model": self.workflow.default_model,
            "lora_cartridge": self.workflow.lora_cartridge,
            "lora_cartridge_info": dict(self.lora_cartridge_info),
            "agents": list(self.workflow.agents),
            "required_packs": list(self.workflow.required_packs),
            "pack_status": [dict(row) for row in self.pack_status],
            "notebook_template": self.workflow.notebook_template,
            "anb_output_type": self.workflow.anb_output_type,
            "aitherflow_pipeline": self.aitherflow_pipeline,
            "fusion_route": self.fusion_route,
        }

    def to_activation_payload(self) -> Dict[str, Any]:
        """Full activation response payload matching ``POST /v1/copilot/workflows/{id}/activate``."""
        wf_dict = self.workflow.to_dict()
        wf_dict["entitled"] = self.entitlement.entitled
        wf_dict["installed"] = self.installed
        wf_dict["active"] = True
        wf_dict["entitlement_source"] = self.entitlement.source
        wf_dict["upgrade_hint"] = self.entitlement.upgrade_hint or None
        return {
            "ok": True,
            "activated": True,
            "workflow_id": self.workflow.id,
            "workflow": wf_dict,
            "runtime_config": self.to_runtime_config(),
        }

    def to_env(self) -> Dict[str, str]:
        """Environment variables propagated to ``awsh`` / ``awdk`` / ``aither-fusion`` subprocesses."""
        return {
            "AITHER_COPILOT_RUNTIME_STACK": self.stack,
            "AITHER_COPILOT_WORKFLOW": self.workflow.id,
            "AITHER_FUSION_ENGINE": self.fusion_engine,
            "AITHER_FUSION_PRESET": self.workflow.fusion_preset,
            "AITHER_FUSION_MODE": self.workflow.fusion_mode,
            "AITHER_DEFAULT_MODEL": self.workflow.default_model,
            "AITHER_LORA_CARTRIDGE": self.workflow.lora_cartridge,
            "AITHER_COPILOT_AGENTS": ",".join(self.workflow.agents),
            "AITHER_COPILOT_PACKS": ",".join(self.workflow.required_packs),
            "AITHER_NOTEBOOK_TEMPLATE": self.workflow.notebook_template,
        }


# ── Path & manifest IO helpers ──────────────────────────────────────────────


def default_aither_home(aither_home: Optional[Path] = None) -> Path:
    """Resolve ``~/.aither`` (honoring explicit argument or ``AITHER_HOME``)."""
    if aither_home is not None:
        return Path(aither_home).expanduser()
    env_home = (os.environ.get("AITHER_HOME") or "").strip()
    if env_home:
        return Path(env_home).expanduser()
    return Path.home() / ".aither"


def user_workflows_dir(aither_home: Optional[Path] = None) -> Path:
    return default_aither_home(aither_home) / "copilot_workflows"


def state_file_path(aither_home: Optional[Path] = None) -> Path:
    return default_aither_home(aither_home) / "copilot_runtime.json"


def entitlements_file_path(aither_home: Optional[Path] = None) -> Path:
    override = (os.environ.get("AITHER_ENTITLEMENTS_PATH") or "").strip()
    if override and aither_home is None:
        return Path(override).expanduser()
    return default_aither_home(aither_home) / "entitlements.json"


def _load_structured_file(path: Path) -> Dict[str, Any]:
    """Read a YAML or JSON manifest file cleanly (stdlib JSON + optional PyYAML)."""
    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() == ".json":
        data = json.loads(text)
    else:
        try:
            import yaml  # type: ignore[import-untyped]

            data = yaml.safe_load(text)
        except ImportError:
            data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError(f"Expected mapping in workflow manifest {path}")
    return data


def _dump_manifest_file(dest: Path, data: Mapping[str, Any]) -> Path:
    """Persist a workflow manifest as YAML (if PyYAML installed) or JSON."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.suffix.lower() == ".json":
        dest.write_text(json.dumps(dict(data), indent=2) + "\n", encoding="utf-8")
        return dest
    try:
        import yaml  # type: ignore[import-untyped]

        dest.write_text(
            yaml.safe_dump(dict(data), sort_keys=False, allow_unicode=True),
            encoding="utf-8",
        )
        return dest
    except ImportError:
        json_dest = dest.with_suffix(".json")
        json_dest.write_text(json.dumps(dict(data), indent=2) + "\n", encoding="utf-8")
        return json_dest


def _is_manifest_file(path: Path) -> bool:
    name = path.name.lower()
    return path.is_file() and any(name.endswith(sfx) for sfx in _MANIFEST_SUFFIXES)


def _discover_manifests_in_dir(directory: Path) -> List[CopilotWorkflowSpec]:
    if not directory.is_dir():
        return []
    found: List[CopilotWorkflowSpec] = []
    for entry in sorted(directory.iterdir()):
        if not _is_manifest_file(entry):
            continue
        try:
            raw = _load_structured_file(entry)
            found.append(CopilotWorkflowSpec.from_dict(raw))
        except Exception:
            continue
    return found


def _default_repo_workflows_dir() -> Optional[Path]:
    env_dir = (os.environ.get("AITHER_COPILOT_WORKFLOWS_DIR") or "").strip()
    if env_dir:
        cand = Path(env_dir).expanduser()
        return cand if cand.is_dir() else None
    here = Path(__file__).resolve()
    for parent in here.parents:
        cand = parent / "AitherOS" / "config" / "copilot_workflows"
        if cand.is_dir():
            return cand
    return None


# ── Entitlement resolution (strictly fail-closed for paid workflows) ────────


def _b64url_decode(segment: str) -> bytes:
    pad = "=" * (-len(segment) % 4)
    return base64.urlsafe_b64decode((segment + pad).encode("ascii"))


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def encode_aionyn_token(
    claims: Mapping[str, Any],
    *,
    secret: str,
    alg: str = "HS256",
) -> str:
    """Create a signed HS256 Aionyn JWT entitlement token (useful for local tooling & tests)."""
    header = {"alg": alg, "typ": "JWT", "iss": "aionyn"}
    h_b64 = _b64url_encode(json.dumps(header, separators=(",", ":")).encode("utf-8"))
    p_b64 = _b64url_encode(json.dumps(dict(claims), separators=(",", ":")).encode("utf-8"))
    signing_input = f"{h_b64}.{p_b64}".encode("ascii")
    sig = hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest()
    return f"{h_b64}.{p_b64}.{_b64url_encode(sig)}"


def _normalize_grant_tokens(values: Any) -> set[str]:
    out: set[str] = set()
    if isinstance(values, str):
        values = [v.strip() for v in re.split(r"[,\s]+", values) if v.strip()]
    if not isinstance(values, (list, tuple, set)):
        return out
    for item in values:
        if isinstance(item, str) and item.strip():
            out.add(item.strip().lower())
        elif isinstance(item, Mapping):
            status = str(item.get("status") or "active").strip().lower()
            if status not in ("active", "entitled", "granted", "valid"):
                continue
            exp = item.get("expires_at")
            if exp is not None:
                try:
                    if float(exp) > 0 and time.time() > float(exp):
                        continue
                except (TypeError, ValueError):
                    continue
            for key in ("sku", "shop_sku", "capability", "entitlement_key", "workflow", "workflow_id", "pack", "id"):
                val = item.get(key)
                if isinstance(val, str) and val.strip():
                    out.add(val.strip().lower())
    return out


def _tokens_match_spec(tokens: set[str], spec: CopilotWorkflowSpec) -> bool:
    if not tokens:
        return False
    accepted = {
        spec.id.lower(),
        spec.shop_sku.lower(),
        f"{spec.shop_sku.lower()}_onetime" if spec.shop_sku else "",
        spec.entitlement_key.lower(),
        "copilot.workflow.*",
        "copilot.*",
        ALL_ACCESS_SKU.lower(),
        UPRIZEOS_ENTERPRISE_SKU.lower(),
        *(s.lower() for s in spec.bundle_skus),
    }
    accepted.discard("")
    return bool(tokens & accepted)


def _extract_entitlements_file_grants(
    path: Path,
    *,
    now: float,
) -> Tuple[set[str], str]:
    """Read ``~/.aither/entitlements.json`` fail-closed; returns ``(grants, embedded_aionyn_token)``."""
    if not path.is_file():
        return set(), ""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set(), ""
    if not isinstance(data, dict):
        return set(), ""

    embedded_token = str(data.get("aionyn_token") or data.get("token") or "").strip()

    exp = data.get("expires_at")
    if exp is not None:
        try:
            if float(exp) > 0 and now > float(exp):
                return set(), embedded_token
        except (TypeError, ValueError):
            return set(), embedded_token

    if data.get("revoked") is True:
        return set(), ""

    grants: set[str] = set()
    for field in ("skus", "packs", "capabilities", "workflows", "entitlements", "licenses"):
        grants |= _normalize_grant_tokens(data.get(field))
    return grants, embedded_token


def _verify_and_extract_aionyn_token(
    token: str,
    *,
    now: float,
    hmac_secret: Optional[str] = None,
    token_verifier: Optional[Callable[[str], Optional[Mapping[str, Any]]]] = None,
) -> Tuple[bool, set[str], str]:
    """Fail-closed Aionyn token parser & verifier."""
    raw = (token or "").strip()
    if not raw:
        return False, set(), "no aionyn token"

    if token_verifier is not None:
        try:
            claims = token_verifier(raw)
        except Exception:
            return False, set(), "aionyn token verification failed"
        if not isinstance(claims, Mapping):
            return False, set(), "aionyn token rejected"
        return _grants_from_claims(claims, now=now)

    parts = raw.split(".")
    if len(parts) == 3:
        h_b64, p_b64, sig_b64 = parts
        if not h_b64 or not p_b64 or not sig_b64:
            return False, set(), "malformed or unsigned aionyn token"
        try:
            header = json.loads(_b64url_decode(h_b64).decode("utf-8"))
            claims = json.loads(_b64url_decode(p_b64).decode("utf-8"))
        except Exception:
            return False, set(), "unparseable aionyn token"
        if not isinstance(header, dict) or not isinstance(claims, dict):
            return False, set(), "invalid aionyn token structure"

        alg = str(header.get("alg") or "").strip().upper()
        if not alg or alg == "NONE":
            return False, set(), "unsigned aionyn token rejected (alg=none)"

        secret = hmac_secret if hmac_secret is not None else (os.environ.get("AITHER_AIONYN_SECRET") or "").strip()
        if alg == "HS256":
            if not secret:
                return False, set(), "aionyn HS256 secret not configured (fail-closed)"
            expected = hmac.new(
                secret.encode("utf-8"),
                f"{h_b64}.{p_b64}".encode("ascii"),
                hashlib.sha256,
            ).digest()
            try:
                provided = _b64url_decode(sig_b64)
            except Exception:
                return False, set(), "invalid aionyn signature encoding"
            if not hmac.compare_digest(expected, provided):
                return False, set(), "invalid aionyn token signature"
            return _grants_from_claims(claims, now=now)

        return False, set(), f"unsupported aionyn token algorithm {alg!r} (fail-closed)"

    try:
        envelope = json.loads(base64.b64decode(raw).decode("utf-8"))
        if isinstance(envelope, dict) and "payload" in envelope and "signature" in envelope:
            from adk import licensing as _lic

            verified = _lic._license_from_envelope(envelope, source="aionyn")
            if verified is None or verified.is_expired:
                return False, set(), "unverified or expired aionyn license envelope"
            grants = {p.strip().lower() for p in verified.packs if str(p).strip()}
            if verified.tier in (_lic.Tier.SOVEREIGN, _lic.Tier.INTERNAL):
                grants.add(ALL_ACCESS_SKU)
            return True, grants, "verified aionyn envelope"
    except Exception:
        pass

    return False, set(), "unrecognized aionyn token format (fail-closed)"


def _grants_from_claims(claims: Mapping[str, Any], *, now: float) -> Tuple[bool, set[str], str]:
    exp = claims.get("exp")
    if exp is not None:
        try:
            if float(exp) <= now:
                return False, set(), "aionyn token expired"
        except (TypeError, ValueError):
            return False, set(), "invalid aionyn exp claim"

    nbf = claims.get("nbf")
    if nbf is not None:
        try:
            if float(nbf) > now:
                return False, set(), "aionyn token not yet valid"
        except (TypeError, ValueError):
            return False, set(), "invalid aionyn nbf claim"

    grants: set[str] = set()
    for field in ("entitlements", "skus", "packs", "capabilities", "workflows", "scopes", "scope"):
        grants |= _normalize_grant_tokens(claims.get(field))
    return True, grants, "verified aionyn token"


def _read_aionyn_token_from_home(aither_home: Path) -> str:
    env_tok = (os.environ.get("AITHER_AIONYN_TOKEN") or "").strip()
    if env_tok:
        return env_tok
    for fname in ("aionyn.token", "auth.json", "config.json"):
        p = aither_home / fname
        if not p.is_file():
            continue
        try:
            if fname.endswith(".token"):
                tok = p.read_text(encoding="utf-8").strip()
                if tok:
                    return tok
            else:
                data = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    tok = str(data.get("aionyn_token") or "").strip()
                    if tok:
                        return tok
        except (OSError, ValueError):
            continue
    return ""


def _check_verified_license_file(spec: CopilotWorkflowSpec, aither_home: Path) -> bool:
    """Check signed Ed25519 ``license.json`` under *aither_home* only (never leaks host home)."""
    lic_path = aither_home / "license.json"
    candidates: List[Path] = []
    if lic_path.is_file():
        candidates.append(lic_path)
    lic_dir = aither_home / "licenses"
    if lic_dir.is_dir():
        candidates.extend(sorted(lic_dir.glob("*.json")))
    if not candidates:
        return False
    try:
        from adk import licensing as _lic
    except Exception:
        return False

    for path in candidates:
        try:
            envelope = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(envelope, dict):
                continue
            verified = _lic._license_from_envelope(envelope, source="file")
            if verified is None or verified.is_expired:
                continue
            grants = {p.strip().lower() for p in verified.packs if str(p).strip()}
            if verified.tier in (_lic.Tier.SOVEREIGN, _lic.Tier.INTERNAL):
                grants.add(ALL_ACCESS_SKU)
            if _tokens_match_spec(grants, spec):
                return True
        except Exception:
            continue
    return False


def check_workflow_entitlement(
    spec: CopilotWorkflowSpec,
    *,
    aither_home: Optional[Path] = None,
    entitlements_path: Optional[Path] = None,
    aionyn_token: Optional[str] = None,
    aionyn_secret: Optional[str] = None,
    token_verifier: Optional[Callable[[str], Optional[Mapping[str, Any]]]] = None,
    now: Optional[float] = None,
) -> WorkflowEntitlementDecision:
    """Evaluate entitlement for *spec*. Free default ``coding`` always unlocks; paid plugins fail closed."""
    if spec.is_free:
        return WorkflowEntitlementDecision(
            workflow_id=spec.id,
            entitled=True,
            source="free_default",
            reason=f"Workflow '{spec.id}' is included free ($0) in the default OpenCopilot runtime.",
            upgrade_hint="",
            shop_sku=spec.shop_sku,
            upgrade_url="",
        )

    ts = time.time() if now is None else float(now)
    home = default_aither_home(aither_home)
    ent_path = Path(entitlements_path) if entitlements_path is not None else entitlements_file_path(home)

    # 1. ~/.aither/entitlements.json
    file_grants, embedded_token = _extract_entitlements_file_grants(ent_path, now=ts)
    if _tokens_match_spec(file_grants, spec):
        return WorkflowEntitlementDecision(
            workflow_id=spec.id,
            entitled=True,
            source="entitlements_file",
            reason=f"Entitled via {ent_path} for SKU '{spec.shop_sku}'.",
            upgrade_hint="",
            shop_sku=spec.shop_sku,
            upgrade_url=spec.upgrade_url,
        )

    # 2. Aionyn token (explicit arg -> env -> embedded in entitlements.json -> home files)
    tok = (
        (aionyn_token or "").strip()
        or embedded_token
        or _read_aionyn_token_from_home(home)
    )
    if tok:
        ok, tok_grants, _tok_reason = _verify_and_extract_aionyn_token(
            tok,
            now=ts,
            hmac_secret=aionyn_secret,
            token_verifier=token_verifier,
        )
        if ok and _tokens_match_spec(tok_grants, spec):
            return WorkflowEntitlementDecision(
                workflow_id=spec.id,
                entitled=True,
                source="aionyn_token",
                reason=f"Entitled via verified Aionyn token for '{spec.id}'.",
                upgrade_hint="",
                shop_sku=spec.shop_sku,
                upgrade_url=spec.upgrade_url,
            )

    # 3. Signed Ed25519 license files inside aither_home
    if _check_verified_license_file(spec, home):
        return WorkflowEntitlementDecision(
            workflow_id=spec.id,
            entitled=True,
            source="license",
            reason=f"Entitled via verified Aitherium license for '{spec.id}'.",
            upgrade_hint="",
            shop_sku=spec.shop_sku,
            upgrade_url=spec.upgrade_url,
        )

    # Fail-closed with actionable upgrade hint
    tier_label = spec.tier.title()
    price_note = f" ({spec.price_label})" if spec.price_label else ""
    upgrade_hint = (
        f"Workflow '{spec.id}' ({spec.name}) requires a {tier_label} entitlement{price_note}: "
        f"SKU '{spec.shop_sku}' ({spec.upgrade_url}) or All-Access Pass '{ALL_ACCESS_SKU}' "
        f"({ALL_ACCESS_URL}). Free default 'coding' remains unlocked: `adk copilot use coding`."
    )
    return WorkflowEntitlementDecision(
        workflow_id=spec.id,
        entitled=False,
        source="locked",
        reason=(
            f"Workflow '{spec.id}' requires {tier_label} entitlement "
            f"({spec.shop_sku} or {ALL_ACCESS_SKU})."
        ),
        upgrade_hint=upgrade_hint,
        shop_sku=spec.shop_sku,
        upgrade_url=spec.upgrade_url,
    )


# ── LoRA Cartridge & Pack Resolution ────────────────────────────────────────


def resolve_lora_cartridge_info(
    spec: CopilotWorkflowSpec,
    *,
    tier: str = "14b",
    cartridge_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Resolve AitherCore LoRA cartridge metadata & local installation state."""
    cid = spec.cartridge_id
    try:
        from adk.aithercore_local import CARTRIDGE_CATALOG, DEFAULT_CARTRIDGE_DIR

        meta = CARTRIDGE_CATALOG.get(cid)
        root = cartridge_dir or DEFAULT_CARTRIDGE_DIR
        if meta:
            key = "gguf_8b" if str(tier).startswith("8b") else "gguf_14b"
            fname = str(meta.get(key) or "")
            fpath = root / fname if fname else root
            installed = bool(fname and fpath.is_file() and fpath.stat().st_size > 0)
            return {
                "id": cid,
                "alias": meta.get("alias", spec.lora_cartridge),
                "file": fname,
                "path": str(fpath),
                "installed": installed,
                "summary": meta.get("summary", ""),
            }
    except Exception:
        pass
    return {
        "id": cid,
        "alias": spec.lora_cartridge,
        "file": "",
        "path": "",
        "installed": False,
        "summary": "",
    }


def resolve_required_packs(
    spec: CopilotWorkflowSpec,
    *,
    aither_home: Optional[Path] = None,
) -> List[Dict[str, Any]]:
    """Inspect local availability of every pack declared in ``spec.required_packs``."""
    home = default_aither_home(aither_home)
    user_packs_dir = home / "packs"
    adk_root = Path(__file__).resolve().parent
    toolpacks_dir = adk_root / "toolpacks"
    packs_dir = adk_root / "packs"
    repo_awpack = adk_root.parents[1] / "awpack" / "packs"

    rows: List[Dict[str, Any]] = []
    for pack_id in spec.required_packs:
        norm = pack_id.strip().lower()
        alt = norm.replace("-", "_")
        installed = False
        source = "catalog"
        for candidate, src_name in (
            (user_packs_dir / norm, "user_packs"),
            (user_packs_dir / alt, "user_packs"),
            (toolpacks_dir / norm, "builtin_toolpack"),
            (toolpacks_dir / alt, "builtin_toolpack"),
            (packs_dir / norm, "builtin_pack"),
            (packs_dir / alt, "builtin_pack"),
            (repo_awpack / norm, "awpack"),
        ):
            if candidate.exists():
                installed = True
                source = src_name
                break
        if not installed:
            try:
                import importlib.util
                import shutil

                if importlib.util.find_spec(alt) is not None or shutil.which(norm) is not None:
                    installed = True
                    source = "brick"
            except Exception:
                pass
        rows.append(
            {
                "id": pack_id,
                "installed": installed,
                "source": source,
            }
        )
    return rows


# ── Workflow Registry & Runtime Manager ─────────────────────────────────────


class CopilotWorkflowRuntime:
    """Manages discovery, install, entitlement gating, and switching of Copilot workflows."""

    def __init__(
        self,
        *,
        aither_home: Optional[Path] = None,
        extra_plugin_dirs: Sequence[Path] = (),
        include_repo_manifests: bool = True,
        entitlements_path: Optional[Path] = None,
        aionyn_token: Optional[str] = None,
        aionyn_secret: Optional[str] = None,
        token_verifier: Optional[Callable[[str], Optional[Mapping[str, Any]]]] = None,
        cartridge_dir: Optional[Path] = None,
    ) -> None:
        self.aither_home = default_aither_home(aither_home)
        self.extra_plugin_dirs = tuple(Path(p) for p in extra_plugin_dirs)
        self.include_repo_manifests = include_repo_manifests
        self.entitlements_path = Path(entitlements_path) if entitlements_path is not None else None
        self.aionyn_token = aionyn_token
        self.aionyn_secret = aionyn_secret
        self.token_verifier = token_verifier
        self.cartridge_dir = cartridge_dir

    def discover(self) -> Tuple[Dict[str, CopilotWorkflowSpec], set[str]]:
        """Discover built-in, repo-shipped, user-installed, and extra-dir workflow specs.

        Returns ``(specs_by_id, installed_ids)``. Built-in ``coding`` is always installed;
        other plugins are marked installed when present in user or extra plugin directories.
        """
        specs: Dict[str, CopilotWorkflowSpec] = {s.id: s for s in BUILTIN_WORKFLOW_SPECS}
        installed_ids: set[str] = {DEFAULT_WORKFLOW_ID}

        if self.include_repo_manifests:
            repo_dir = _default_repo_workflows_dir()
            if repo_dir is not None:
                for spec in _discover_manifests_in_dir(repo_dir):
                    specs[spec.id] = spec

        for extra_dir in self.extra_plugin_dirs:
            for spec in _discover_manifests_in_dir(extra_dir):
                specs[spec.id] = spec
                installed_ids.add(spec.id)

        udir = user_workflows_dir(self.aither_home)
        for spec in _discover_manifests_in_dir(udir):
            specs[spec.id] = spec
            installed_ids.add(spec.id)

        return specs, installed_ids

    def get_spec(self, workflow_id: str) -> Tuple[CopilotWorkflowSpec, bool]:
        norm = (workflow_id or "").strip().lower()
        specs, installed_ids = self.discover()
        if norm not in specs:
            available = ", ".join(sorted(specs))
            raise WorkflowNotFoundError(
                f"Unknown Copilot workflow '{workflow_id}'. Available workflows: {available}"
            )
        return specs[norm], (norm in installed_ids)

    def check_entitlement(
        self,
        spec: CopilotWorkflowSpec,
        *,
        now: Optional[float] = None,
    ) -> WorkflowEntitlementDecision:
        return check_workflow_entitlement(
            spec,
            aither_home=self.aither_home,
            entitlements_path=self.entitlements_path,
            aionyn_token=self.aionyn_token,
            aionyn_secret=self.aionyn_secret,
            token_verifier=self.token_verifier,
            now=now,
        )

    def _read_persisted_active_id(self) -> str:
        spath = state_file_path(self.aither_home)
        if not spath.is_file():
            return DEFAULT_WORKFLOW_ID
        try:
            data = json.loads(spath.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                wid = str(data.get("active_workflow_id") or "").strip().lower()
                if wid:
                    return wid
        except (OSError, ValueError):
            pass
        return DEFAULT_WORKFLOW_ID

    def _write_persisted_active(self, resolved: ResolvedWorkflowRuntime) -> Path:
        spath = state_file_path(self.aither_home)
        spath.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "active_workflow_id": resolved.workflow.id,
            "updated_at": time.time(),
            "runtime_config": resolved.to_runtime_config(),
        }
        tmp = spath.with_name(spath.name + ".tmp")
        tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, spath)
        return spath

    def active_workflow_id(self, *, now: Optional[float] = None) -> str:
        """Return currently active workflow ID (falls back safely to free ``coding`` if revoked)."""
        persisted = self._read_persisted_active_id()
        specs, _ = self.discover()
        if persisted not in specs:
            return DEFAULT_WORKFLOW_ID
        spec = specs[persisted]
        decision = self.check_entitlement(spec, now=now)
        if not decision.entitled:
            return DEFAULT_WORKFLOW_ID
        return spec.id

    def resolve(
        self,
        workflow_id: Optional[str] = None,
        *,
        persist: bool = False,
        now: Optional[float] = None,
    ) -> ResolvedWorkflowRuntime:
        """Resolve (and optionally activate/persist) a workflow, enforcing fail-closed entitlements."""
        target_id = (workflow_id or "").strip().lower() or self.active_workflow_id(now=now)
        spec, is_installed = self.get_spec(target_id)
        decision = self.check_entitlement(spec, now=now)
        if not decision.entitled:
            raise WorkflowEntitlementError(spec, decision)

        cartridge_info = resolve_lora_cartridge_info(spec, cartridge_dir=self.cartridge_dir)
        packs = resolve_required_packs(spec, aither_home=self.aither_home)
        resolved = ResolvedWorkflowRuntime(
            workflow=spec,
            entitlement=decision,
            installed=is_installed,
            stack=DEFAULT_RUNTIME_STACK,
            fusion_engine=DEFAULT_FUSION_ENGINE,
            lora_cartridge_info=tuple(cartridge_info.items()),
            pack_status=tuple(tuple(row.items()) for row in packs),
            fusion_route=f"{DEFAULT_FUSION_ENGINE}/{spec.fusion_preset}/{spec.fusion_mode}",
            aitherflow_pipeline=f"copilot.{spec.id.replace('-', '_')}.default",
        )
        if persist:
            self._write_persisted_active(resolved)
        return resolved

    def use(self, workflow_id: str, *, now: Optional[float] = None) -> ResolvedWorkflowRuntime:
        """Activate and persist *workflow_id* (fails closed with ``WorkflowEntitlementError`` if locked)."""
        return self.resolve(workflow_id, persist=True, now=now)

    def install(
        self,
        id_or_path: str,
        *,
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Install a workflow plugin manifest by catalog ID or local ``.yaml``/``.json`` file path.

        Installing registers the plugin manifest under ``~/.aither/copilot_workflows/``
        so it is discoverable locally; paid workflows remain fail-closed until entitled.
        """
        raw_arg = (id_or_path or "").strip()
        if not raw_arg:
            raise ValueError("Provide a workflow plugin ID (e.g. 'deep-research') or manifest file path.")

        candidate_path = Path(raw_arg).expanduser()
        source_kind = "catalog"
        if candidate_path.is_file():
            manifest_data = _load_structured_file(candidate_path)
            spec = CopilotWorkflowSpec.from_dict(manifest_data)
            source_kind = str(candidate_path.resolve())
        else:
            specs, _ = self.discover()
            norm = raw_arg.lower()
            if norm not in specs:
                available = ", ".join(sorted(specs))
                raise WorkflowNotFoundError(
                    f"Workflow plugin '{raw_arg}' not found as file or catalog ID. Available: {available}"
                )
            spec = specs[norm]

        dest_dir = user_workflows_dir(self.aither_home)
        dest_file = _dump_manifest_file(dest_dir / f"{spec.id}.workflow.yaml", spec.to_dict())
        decision = self.check_entitlement(spec, now=now)
        wf_dict = spec.to_dict()
        wf_dict["entitled"] = decision.entitled
        wf_dict["installed"] = True
        wf_dict["entitlement_source"] = decision.source
        wf_dict["upgrade_hint"] = decision.upgrade_hint or None
        return {
            "ok": True,
            "installed": True,
            "workflow_id": spec.id,
            "manifest_path": str(dest_file),
            "source": source_kind,
            "entitled": decision.entitled,
            "upgrade_hint": decision.upgrade_hint or None,
            "workflow": wf_dict,
        }

    def list_workflows_payload(
        self,
        *,
        installed_only: bool = False,
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Build the canonical ``GET /v1/copilot/workflows`` payload."""
        specs, installed_ids = self.discover()
        active_id = self.active_workflow_id(now=now)

        canonical_order = [s.id for s in BUILTIN_WORKFLOW_SPECS]
        extra_ids = sorted(wid for wid in specs if wid not in canonical_order)
        ordered_ids = [wid for wid in canonical_order if wid in specs] + extra_ids

        workflows_out: List[Dict[str, Any]] = []
        for wid in ordered_ids:
            is_inst = wid in installed_ids
            if installed_only and not is_inst:
                continue
            spec = specs[wid]
            decision = self.check_entitlement(spec, now=now)
            entry = spec.to_dict()
            entry["entitled"] = decision.entitled
            entry["active"] = wid == active_id
            entry["installed"] = is_inst
            entry["entitlement_source"] = decision.source
            entry["upgrade_hint"] = decision.upgrade_hint or None
            workflows_out.append(entry)

        return {
            "ok": True,
            "default_runtime": {
                "stack": DEFAULT_RUNTIME_STACK,
                "fusion_engine": DEFAULT_FUSION_ENGINE,
                "default_model": DEFAULT_MODEL,
                "default_workflow_id": DEFAULT_WORKFLOW_ID,
            },
            "active_workflow_id": active_id,
            "all_access_sku": ALL_ACCESS_SKU,
            "all_access_url": ALL_ACCESS_URL,
            "workflows": workflows_out,
        }

    def status_payload(self, *, now: Optional[float] = None) -> Dict[str, Any]:
        """Build full runtime status report for ``adk copilot status``."""
        resolved = self.resolve(now=now)
        shelf = self.list_workflows_payload(now=now)
        return {
            "ok": True,
            "default_runtime": shelf["default_runtime"],
            "active_workflow_id": resolved.workflow.id,
            "workflow": {
                **resolved.workflow.to_dict(),
                "entitled": resolved.entitlement.entitled,
                "installed": resolved.installed,
                "active": True,
                "entitlement_source": resolved.entitlement.source,
                "upgrade_hint": resolved.entitlement.upgrade_hint or None,
            },
            "runtime_config": resolved.to_runtime_config(),
            "env": resolved.to_env(),
            "available_workflow_count": len(shelf["workflows"]),
            "all_access_sku": ALL_ACCESS_SKU,
            "all_access_url": ALL_ACCESS_URL,
        }


# ── CLI formatting & parser wiring (`adk copilot status|workflows|use|install`) ──


def _render_status_text(data: Mapping[str, Any]) -> str:
    rt = data.get("default_runtime") or {}
    wf = data.get("workflow") or {}
    rc = data.get("runtime_config") or {}
    tier_badge = "FREE DEFAULT" if wf.get("is_default") else str(wf.get("tier", "")).upper()
    lines = [
        f"OpenCopilot Default Runtime — {rt.get('stack', DEFAULT_RUNTIME_STACK)}",
        f"  Fusion Engine   : {rt.get('fusion_engine', DEFAULT_FUSION_ENGINE)} "
        f"({rc.get('fusion_preset')}/{rc.get('fusion_mode')})",
        f"  Default Model   : {rt.get('default_model', DEFAULT_MODEL)}",
        f"  Active Workflow : {wf.get('name')} ({wf.get('id')}) [{tier_badge}]",
        f"  LoRA Cartridge  : {rc.get('lora_cartridge')}",
        f"  Agent Crew      : {', '.join(rc.get('agents') or ())}",
        f"  Required Packs  : {', '.join(rc.get('required_packs') or ())}",
        f"  Notebook (.anb) : {rc.get('notebook_template')} ({rc.get('anb_output_type')})",
        f"  Entitlement     : {wf.get('entitlement_source')}",
        f"  Switch Workflow : adk copilot workflows  |  adk copilot use <id>  |  awsh --workflow <id>",
    ]
    return "\n".join(lines)


def _render_workflows_text(data: Mapping[str, Any]) -> str:
    rt = data.get("default_runtime") or {}
    active_id = data.get("active_workflow_id")
    lines = [
        f"Copilot Multi-Agent Workflow Plugins — {rt.get('stack', DEFAULT_RUNTIME_STACK)}",
        f"  Engine: {rt.get('fusion_engine', DEFAULT_FUSION_ENGINE)} · "
        f"Model: {rt.get('default_model', DEFAULT_MODEL)} · Active: {active_id}",
        "",
    ]
    for wf in data.get("workflows") or []:
        marker = "*" if wf.get("active") else " "
        tier = "FREE DEFAULT" if wf.get("is_default") else str(wf.get("tier") or "").upper()
        lock = "UNLOCKED" if wf.get("entitled") else f"LOCKED ({wf.get('price_label')})"
        inst = "installed" if wf.get("installed") else "catalog"
        agents = ", ".join(wf.get("agents") or ())
        lines.append(
            f" {marker} {wf['id']:16s} [{tier:12s}] [{lock:18s}] ({inst})  "
            f"{wf['name']} — {wf.get('task_domain')}"
        )
        lines.append(
            f"     Crew: {agents} · LoRA: {wf.get('lora_cartridge')} · "
            f"Fusion: {wf.get('fusion_preset')}/{wf.get('fusion_mode')} · "
            f"SKU: {wf.get('shop_sku')}"
        )
        if not wf.get("entitled") and wf.get("upgrade_url"):
            lines.append(f"     Upgrade: {wf['upgrade_url']}")
    lines.append("")
    lines.append(f"All-Access Bundle ({data.get('all_access_sku')}): {data.get('all_access_url')}")
    return "\n".join(lines)


def add_copilot_parser(subparsers: Any) -> Any:
    """Attach ``adk copilot <status|workflows|use|install>`` to the ``adk`` CLI."""
    import argparse

    copilot_p = subparsers.add_parser(
        "copilot",
        help="OpenCopilot default runtime & multi-agent task-engineering workflow plugins",
        description=(
            "Manage the unified Aither + OpenCopilot + awsh + awdk default runtime "
            "(free Coding default + pluggable multi-agent task-engineering workflows)."
        ),
    )
    copilot_p.add_argument("--json", dest="json", action="store_true", default=False, help="Machine-readable JSON output")
    copilot_p.add_argument("--aither-home", dest="aither_home", default="", help="Override ~/.aither home directory")
    c_sub = copilot_p.add_subparsers(dest="copilot_command")

    st_p = c_sub.add_parser("status", help="Show active OpenCopilot runtime, model, Fusion route, and workflow")
    st_p.add_argument("--json", dest="json", action="store_true", default=argparse.SUPPRESS, help="Emit JSON")

    wf_p = c_sub.add_parser("workflows", aliases=["list", "ls"], help="List available & installed workflow plugins")
    wf_p.add_argument("--installed-only", action="store_true", default=False, help="Show only locally installed plugins")
    wf_p.add_argument("--json", dest="json", action="store_true", default=argparse.SUPPRESS, help="Emit JSON")

    use_p = c_sub.add_parser("use", help="Activate a Copilot workflow plugin (e.g. coding, deep-research)")
    use_p.add_argument("workflow_id", help="Workflow ID to activate (free default: coding)")
    use_p.add_argument("--json", dest="json", action="store_true", default=argparse.SUPPRESS, help="Emit JSON")

    ins_p = c_sub.add_parser("install", help="Install a workflow plugin from catalog ID or manifest file")
    ins_p.add_argument("target", help="Catalog workflow ID (e.g. deep-research) or path to .workflow.yaml/.json")
    ins_p.add_argument("--json", dest="json", action="store_true", default=argparse.SUPPRESS, help="Emit JSON")

    return copilot_p


def cmd_copilot(args: Any) -> int:
    """CLI handler for ``adk copilot status|workflows|use|install``."""
    import sys

    subcmd = getattr(args, "copilot_command", None) or "status"
    as_json = bool(getattr(args, "json", False))
    home_raw = str(getattr(args, "aither_home", "") or "").strip()
    runtime = CopilotWorkflowRuntime(aither_home=Path(home_raw) if home_raw else None)

    if subcmd == "status":
        data = runtime.status_payload()
        if as_json:
            print(json.dumps(data, indent=2))
        else:
            print(_render_status_text(data))
        return 0

    if subcmd in ("workflows", "list", "ls"):
        data = runtime.list_workflows_payload(
            installed_only=bool(getattr(args, "installed_only", False))
        )
        if as_json:
            print(json.dumps(data, indent=2))
        else:
            print(_render_workflows_text(data))
        return 0

    if subcmd == "use":
        wid = str(getattr(args, "workflow_id", "") or "").strip()
        try:
            resolved = runtime.use(wid)
        except WorkflowNotFoundError as exc:
            if as_json:
                print(json.dumps({"ok": False, "error": "workflow_not_found", "message": str(exc)}, indent=2))
            else:
                print(f"Error: {exc}", file=sys.stderr)
            return 2
        except WorkflowEntitlementError as exc:
            if as_json:
                print(json.dumps(exc.payload, indent=2))
            else:
                print(f"Entitlement required: {exc.decision.upgrade_hint}", file=sys.stderr)
            return 2

        payload = resolved.to_activation_payload()
        if as_json:
            print(json.dumps(payload, indent=2))
        else:
            rc = payload["runtime_config"]
            print(
                f"Activated Copilot workflow '{resolved.workflow.name}' ({resolved.workflow.id})\n"
                f"  Stack    : {rc['stack']}\n"
                f"  Fusion   : {rc['fusion_engine']} ({rc['fusion_preset']}/{rc['fusion_mode']})\n"
                f"  Model    : {rc['default_model']} + {rc['lora_cartridge']}\n"
                f"  Crew     : {', '.join(rc['agents'])}\n"
                f"  Packs    : {', '.join(rc['required_packs'])}\n"
                f"  Notebook : {rc['notebook_template']} ({rc['anb_output_type']})"
            )
        return 0

    if subcmd == "install":
        target = str(getattr(args, "target", "") or "").strip()
        try:
            res = runtime.install(target)
        except (WorkflowNotFoundError, ValueError, OSError) as exc:
            if as_json:
                print(json.dumps({"ok": False, "error": "workflow_install_failed", "message": str(exc)}, indent=2))
            else:
                print(f"Error: {exc}", file=sys.stderr)
            return 2

        if as_json:
            print(json.dumps(res, indent=2))
        else:
            print(f"Installed workflow plugin '{res['workflow_id']}' -> {res['manifest_path']}")
            if not res["entitled"] and res.get("upgrade_hint"):
                print(f"  Note: {res['upgrade_hint']}")
            else:
                print(f"  Activate with: adk copilot use {res['workflow_id']}")
        return 0

    print("Usage: adk copilot [status|workflows|use <id>|install <id|path>]", file=sys.stderr)
    return 1
