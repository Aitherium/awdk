"""Integration layer for the aw* family of packages.

This module provides a capabilities API that reports which aw* packages are
installed and what capabilities they unlock for the agent. Each package is
optional, degradation is VISIBLE (never silent), and the agent works fine
without any of them.

Usage:
    from adk.integrations import capabilities

    caps = capabilities()
    for cap in caps['installed']:
        print(f"{cap['name']}: {cap['description']}")
"""

from __future__ import annotations

import importlib.util
import logging
import sys
from typing import Any


def _check_module(name: str) -> bool:
    """Check if a module is importable without eagerly importing it.

    Honours explicit ``sys.modules[name] = None`` sentinels (used in tests to
    simulate an absent package) and never executes top-level brick imports.
    """
    if name in sys.modules:
        return sys.modules[name] is not None
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


#: What each brick UNLOCKS in adk -- adk's own tool/capability names, which the
#: registry cannot know. Everything else about the brick (that it exists, its
#: import name, its description) is read from the vendored family.json
#: (adk.brick_family, generated from ecosystem.yaml). Every key here MUST exist
#: in family.json (enforced by tests/test_brick_family.py).
_UNLOCKS: dict[str, list[str]] = {
    # Core hard deps (always present with `pip install awdk`)
    "awgraph": ["code_search", "call_graph"],
    "awgit": ["lease", "stage_mine"],
    "awrelay": ["relay_send", "relay_history"],
    "awreport": ["bug_report", "redact_feedback"],
    "awsettings": ["settings_sync", "antigravity_mode"],
    "awpredict": ["predict_engines", "predict_conforms", "predict_rollout"],
    # Memory & knowledge
    "awm": ["remember", "recall"],
    "awbrain": ["brain_harvest", "brain_ask", "brain_verify"],
    "awkno": ["brick_manpage", "apropos"],
    # Storage, snapshots & artifacts
    "awstorage": ["storage_scan", "storage_sweep"],
    "awrecover": ["snapshot", "restore"],
    "awshare": ["publish", "fetch"],
    "awrtifact": ["artifact_split", "artifact_fetch"],
    # Security & trust plane
    "awseal": ["sign", "verify"],
    "awdit": ["audit_append", "audit_verify"],
    "awiam": ["identity_resolve", "session_verify"],
    "awbac": ["policy_check"],
    "awgov": ["hookd_pdp"],
    "awwall": ["egress_check", "egress_explain"],
    "awnest": ["attest", "declare_agent"],
    # Cognition & reasoning
    "awdecide": ["decision_card", "brier_ledger"],
    "awprism": ["diagnose_hypotheses"],
    "awdelphi": ["expert_panel"],
    "awreason": ["reasoning_session"],
    "awprove": ["verify_claim"],
    "awrecurse": ["recurse_file"],
    # Runtime, queue, workflows, mesh & ops
    "awrun": ["queue_submit", "queue_list", "queue_status"],
    "awflow": ["flow_run", "flow_list", "flow_resume"],
    "awrise": ["schedule_add", "schedule_run_due", "routine_list"],
    "awrepl": ["repl_run", "repl_reset"],
    "awrouter": ["model_route", "fusion_router"],
    "awpool": ["runner_pool"],
    "awedgerunner": ["edge_runner"],
    "awnode": ["local_gateway", "aw_hub"],
    "awtunnel": ["tunnel_validate", "tunnel_expose"],
    "awnet": ["mesh_network"],
    "awlert": ["host_alerts"],
    "awport": ["mesh_ports"],
    "awtoll": ["context_cost_audit"],
    # Agent UX & companions
    "awask": ["ask_card"],
    "awfocus": ["session_focus"],
    "awnboard": ["pool_invite", "access_gate"],
    "awspace": ["anon_space"],
    "awsprite": ["companion_sprite"],
    # Senses & perception
    "awvision": ["see_image", "describe_image", "compare_images"],
    "awvoice": ["transcribe_audio", "speak_text"],
    "awscreen": ["see_screen", "find_on_screen"],
    "awcams": ["camera_list", "camera_events"],
    "awavatar": ["avatar_render"],
    "awexpress": ["expression_pick"],
    # Web, search, research & document intelligence
    "awbrowse": ["browse_page", "browse_fill_form"],
    "awfind": ["find_search"],
    "awresearch": ["cited_research"],
    "awclassify": ["classify_document"],
    "awgather": ["gather_feeds"],
    "awmine": ["mine_transcripts"],
    "awtax": ["extract_tax_pdf"],
    # Devtools, benchmarking & replay
    "awbench": ["agent_benchmark"],
    "awscope": ["trace_inspect"],
    "awplay": ["session_replay"],
    "awrena": ["head_to_head_eval"],
    # ML, embeddings, evolution & eval
    "awembed": ["embed_corpus", "embed_compare", "embed_serve"],
    "awevolve": ["evolve_run", "evolve_check", "evolve_lineage"],
    "awswarm": ["swarm_assess", "swarm_needed", "swarm_verify"],
    "awgym": ["gym_play", "gym_score", "gym_solve"],
    "awneuron": ["neuron_swarm_fire", "adversarial_fuzz", "evolve_rules"],
    # Communications & workspace
    "awmail": ["mail_send", "mail_inbox"],
    "awdiscord": ["discord_bridge"],
    "awcrowd": ["crowd_query"],
    "awstream": ["event_stream"],
    "awsuite": ["google_workspace_tools"],
    "awdeck": ["slide_deck"],
}

#: Mapping from optional brick id to the ``awdk[...]`` extra that installs it.
_EXTRAS_MAP: dict[str, str] = {
    "awm": "memory",
    "awbrain": "ops",
    "awkno": "ops",
    "awstorage": "storage",
    "awrecover": "snapshots",
    "awshare": "share",
    "awrtifact": "ops",
    "awseal": "seal",
    "awdit": "security",
    "awiam": "security",
    "awbac": "security",
    "awgov": "security",
    "awwall": "security",
    "awnest": "nest",
    "awdecide": "decide",
    "awprism": "reasoning",
    "awdelphi": "reasoning",
    "awreason": "reasoning",
    "awprove": "reasoning",
    "awrecurse": "cognition",
    "awrun": "queue",
    "awflow": "flow",
    "awrise": "senses",
    "awrepl": "cognition",
    "awrouter": "ops",
    "awpool": "ops",
    "awedgerunner": "ops",
    "awnode": "ops",
    "awtunnel": "tunnel",
    "awnet": "ops",
    "awlert": "ops",
    "awport": "ops",
    "awtoll": "ops",
    "awask": "ops",
    "awfocus": "ops",
    "awnboard": "pool",
    "awspace": "ops",
    "awsprite": "ops",
    "awvision": "senses",
    "awvoice": "senses",
    "awscreen": "senses",
    "awcams": "senses",
    "awavatar": "senses",
    "awexpress": "senses",
    "awbrowse": "senses",
    "awfind": "senses",
    "awresearch": "web",
    "awclassify": "web",
    "awgather": "web",
    "awmine": "web",
    "awtax": "web",
    "awbench": "devtools",
    "awscope": "devtools",
    "awplay": "devtools",
    "awrena": "devtools",
    "awembed": "ml",
    "awevolve": "ml",
    "awswarm": "ml",
    "awgym": "ml",
    "awneuron": "cognition",
    "awmail": "mail",
    "awdiscord": "comms",
    "awcrowd": "comms",
    "awstream": "comms",
    "awsuite": "comms",
    "awdeck": "comms",
}


def _family() -> list[tuple[str, str, str, list[str]]]:
    """(name, module, description, unlocks) for each brick adk integrates, in
    registry order. Raises when family.json is missing (FamilyDataMissingError) or no
    longer names a brick adk wires up -- either way the report would be wrong."""
    from adk import brick_family

    fam = brick_family.by_id()
    unknown = sorted(set(_UNLOCKS) - set(fam))
    if unknown:
        raise LookupError(
            f"adk.integrations wires {unknown}, which the family index "
            f"({brick_family.DATA_PATH}) does not register; regenerate family.json "
            f"or drop them here")
    return [
        (bid, fam[bid].get("module") or bid, fam[bid].get("tagline") or bid,
         list(_UNLOCKS[bid]))
        for bid in fam if bid in _UNLOCKS
    ]


def _install_hint_for(capability: str) -> str:
    """Return an accurate single-brick install command, never crashing when unmapped."""
    extra = _EXTRAS_MAP.get(capability)
    if extra:
        return f"pip install awdk[{extra}]"
    try:
        from adk import brick_family

        entry = brick_family.by_id().get(capability) or {}
        install_line = str(entry.get("install") or "").strip()
        if install_line:
            return install_line
    except Exception as exc:  # noqa: BLE001
        logging.getLogger(__name__).debug(
            "brick_family lookup failed for %s: %s", capability, exc
        )
    return f"pip install {capability}"


def capabilities() -> dict[str, Any]:
    """Report the aw* family capabilities installed in this session.

    Returns:
        A dict with:
        - installed: list of {name, module, description, unlocks}
        - missing: list of {name, module, description, unlocks}
        - extras_to_install: suggested pip extras to get missing features
        - suggest: one-line pip install command or None
    """
    installed = []
    missing = []

    for name, module, description, unlocks in _family():
        if _check_module(module):
            installed.append({
                "name": name,
                "module": module,
                "description": description,
                "unlocks": unlocks,
            })
        else:
            missing.append({
                "name": name,
                "module": module,
                "description": description,
                "unlocks": unlocks,
            })

    extras_needed = set()
    for pkg in missing:
        extra = _EXTRAS_MAP.get(pkg["name"])
        if extra:
            extras_needed.add(extra)

    return {
        "installed": installed,
        "missing": missing,
        "extras_to_install": sorted(extras_needed),
        "suggest": (f"pip install awdk[{','.join(sorted(extras_needed))}]"
                    if extras_needed else None),
    }


def require_capability(capability: str) -> None:
    """Raise an error if a capability is not available.

    Args:
        capability: The capability name (e.g. "awm", "awbrowse")

    Raises:
        ImportError: If the capability is not installed.
    """
    caps = capabilities()
    installed_names = {p["name"] for p in caps["installed"]}

    if capability not in installed_names:
        missing_pkg = None
        for pkg in caps["missing"]:
            if pkg["name"] == capability:
                missing_pkg = pkg
                break

        if missing_pkg:
            raise ImportError(
                f"{capability} not available: {missing_pkg['description']}\n"
                f"Install with: {_install_hint_for(capability)}"
            )
        else:
            raise ImportError(f"Unknown capability: {capability}")
