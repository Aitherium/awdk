"""`adk models list | recommend | pull <id> | use <id>`.

One command family from "what is there" to "it is serving":

    adk models list            every catalogue model: size, purpose, runtime, the memory
                               it needs, its licence, and whether it fits THIS machine
    adk models recommend       the largest permitted model this machine can run
    adk models pull <id>       download it, resumable and verified, into the Bonsai
                               installer's models directory
    adk models pull <id> --uncensored
                               the same, from your account's uncensored catalog: needs
                               adk login, age verification and the opt-in (models.uncensored)
    adk models use <id>        serve it and point adk at it

`pull` and `use` go through the licence gate (``catalogue.licence_verdict``) and refuse,
in one line, any model whose licence record is missing or does not permit
redistribution. `list` shows those models too, marked refused, so the catalogue is never
silently shorter than it is.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional

from . import catalogue

if TYPE_CHECKING:
    from . import probe


def _say(msg: str) -> None:
    print(msg, flush=True)


def _err(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def _gb(mb: int) -> str:
    return f"{mb / 1024:.1f} GB" if mb >= 1024 else f"{mb} MB"


def _ctx_label(ctx: int) -> str:
    if ctx >= 1048576 and ctx % 1048576 == 0:
        return f"{ctx // 1048576}M"
    if ctx >= 1024:
        return f"{ctx // 1024}k"
    return str(ctx)


def _capability_tag(model: Dict[str, Any], *, cpu_only: bool = False) -> str:
    """Short honest capability badge for CLI recommendation/fit tables."""
    if model.get("supports_tools"):
        if model.get("supports_vision"):
            return "tools+vision"
        return "tools"
    if model.get("cuda_vision") or model.get("cuda_audio"):
        return "CPU chat-only; CUDA omni" if cpu_only else "chat-only; CUDA omni"
    return "chat-only"


def _cpu_tool_guidance(
    cat: Dict[str, Any],
    *,
    ram_mb: int,
    recommended_id: Optional[str] = None,
    dirs: Optional[List[Path]] = None,
) -> Dict[str, Any]:
    """Structured no-GPU capability guidance steering agent tool calling honestly."""
    summary = catalogue.cpu_recommendation_summary(cat, ram_mb, dirs=dirs)
    tool_pick = summary["recommended"]
    models = cat.get("models") or {}
    rec_model = models.get(recommended_id or "") if recommended_id else None
    rec_supports_tools = bool(rec_model.get("supports_tools", False)) if rec_model else False
    if tool_pick and not (models.get(tool_pick) or {}).get("supports_tools", False):
        tool_pick = None
    return {
        "cpu_only": True,
        "recommended_supports_tools": rec_supports_tools,
        "local_tool_calling_model": tool_pick,
        "cpu_recommended": summary["recommended"],
        "cpu_runtime": summary["runtime"],
        "cpu_engine": summary["engine"],
        "cpu_min_ram_mb": summary["min_ram_mb"],
        "next_command": summary["next_command"],
        "llamacpp_alternative": summary["llamacpp_alternative"],
        "llamacpp_min_ram_mb": summary["llamacpp_min_ram_mb"],
        "llamacpp_command": summary["llamacpp_command"],
        "hosted_gateway": "https://mcp.aitherium.com/v1",
        "hosted_command": "adk backend set gateway",
        "byok_command": "adk keys set anthropic",
        "chat_only_omni_note": (
            "aitherbits-4b-v3-omni is fast CPU chat + CUDA omni "
            "(chat-only on CPU; native vision/audio sidecars require CUDA awzeal-d)."
        ),
    }


def add_parser(sub: Any) -> None:
    """Register ``models`` on the top-level ``adk`` subparsers."""
    p = sub.add_parser(
        "models",
        help="Browse the model catalogue, check hardware fit, inspect metadata, pull verified "
             "cartridges, setup aitherkvcache, serve and benchmark them "
             "(list | fit | recommend | info | setup | pull | use | bench)")
    ms = p.add_subparsers(dest="models_command")
    list_p = ms.add_parser("list", help="Catalogue models, their licence and whether they fit")
    list_p.add_argument("--budget-mb", type=int, default=0,
                        help="Size against this much memory instead of probing")
    list_p.add_argument("--dir", default="", help="Override local GGUF search directory")
    list_p.add_argument(
        "--all",
        action="store_true",
        help=(
            "Include licence-refused, deprecated/experimental, and un-pulled local-only models"
        ),
    )
    list_p.add_argument("--json", action="store_true", help="Machine-readable output")

    rec_p = ms.add_parser("recommend", help="Best pullable model this machine can run")
    rec_p.add_argument("--budget-mb", type=int, default=0,
                       help="Size against this much memory instead of probing")
    rec_p.add_argument(
        "--preset",
        default="flagship",
        help="Brain Preset to recommend from (flagship | assistant | engineer | private)",
    )
    rec_p.add_argument("--dir", default="", help="Override local GGUF search directory")
    rec_p.add_argument("--json", action="store_true", help="Machine-readable output")

    info_p = ms.add_parser(
        "info",
        help="Detailed metadata, URLs, licence and hardware fit for one model",
    )
    info_p.add_argument("id", help="Catalogue id, alias, or GGUF filename (see: adk models list)")
    info_p.add_argument("--budget-mb", type=int, default=0,
                        help="Size against this much memory instead of probing")
    info_p.add_argument("--ram-mb", type=int, default=0,
                        help="Override detected system RAM in MiB")
    info_p.add_argument("--dir", default="", help="Override local GGUF search directory")
    info_p.add_argument("--json", action="store_true", help="Machine-readable output")

    fit_p = ms.add_parser(
        "fit",
        help="3-tier hardware fit matrix (VRAM, RAM, disk) + Brain Presets",
    )
    fit_p.add_argument("--preset", default="flagship",
                       help="Brain Preset to highlight (flagship | assistant | engineer | private)")
    fit_p.add_argument("--budget-mb", type=int, default=0,
                       help="Override detected GPU VRAM / memory budget in MiB")
    fit_p.add_argument("--ram-mb", type=int, default=0,
                       help="Override detected system RAM in MiB")
    fit_p.add_argument("--disk-gb", type=int, default=0,
                       help="Override detected free disk in GiB")
    fit_p.add_argument("--dir", default="", help="Override local GGUF search directory")
    fit_p.add_argument("--kv-quant", default=catalogue.DEFAULT_KV_QUANT,
                       choices=list(catalogue.SUPPORTED_KV_QUANTS),
                       help="aitherkvcache KV-cache quantization mode (default: fp16)")
    fit_p.add_argument(
        "--all",
        action="store_true",
        help=(
            "Include licence-refused, deprecated/experimental, and un-pulled local-only models"
        ),
    )
    fit_p.add_argument("--json", action="store_true", help="Machine-readable output")
    setup_p = ms.add_parser(
        "setup",
        help=(
            "Auto-discover local GGUFs, select the best 5-family Aither model, "
            "and configure aitherkvcache (--kv-quant fp16)"
        ),
    )
    setup_p.add_argument(
        "--model",
        default="",
        help="Model id, alias, or GGUF path (auto-picks best 5-family fit when omitted)",
    )
    setup_p.add_argument(
        "--preset",
        default="flagship",
        help="Brain Preset when auto-selecting (flagship | assistant | engineer | private)",
    )
    setup_p.add_argument("--kv-quant", default=catalogue.DEFAULT_KV_QUANT,
                         choices=list(catalogue.SUPPORTED_KV_QUANTS),
                         help="aitherkvcache KV quantization mode (default: fp16)")
    setup_p.add_argument("--ctx", type=int, default=catalogue.DEFAULT_AITHER_CTX,
                         help="Target context window unlocked by aitherkvcache (default: 131072)")
    setup_p.add_argument("--budget-mb", type=int, default=0,
                         help="Override detected memory budget in MiB")
    setup_p.add_argument("--dir", default="",
                         help="Override local GGUF search directory")
    setup_p.add_argument("--dry-run", action="store_true",
                         help="Print planned setup & aitherkvcache command without writing config")
    setup_p.add_argument("--json", action="store_true", help="Machine-readable output")
    bench_p = ms.add_parser("bench", help="Measure live single-agent batch=1 decode tok/s + TTFT")
    bench_p.add_argument("--port", type=int, default=0,
                         help="Loopback server port (auto-probes 8199, 8080, 8126, 8129)")
    bench_p.add_argument("--model", default="", help="Model alias to request (default: auto)")
    bench_p.add_argument(
        "--max-tokens",
        type=int,
        default=64,
        help="Tokens to generate (default: 64)",
    )
    bench_p.add_argument("--json", action="store_true", help="Machine-readable output")
    pull = ms.add_parser("pull", help="Download a model (resumable, size + sha256 checked)")
    pull.add_argument("id", help="Catalogue id (see: adk models list)")
    pull.add_argument("--dir", default="", help="Download directory (default: the Bonsai "
                                                "installer's models directory)")
    pull.add_argument(
        "--with-attachments",
        action="store_true",
        help="Also fetch declared cartridge attachments (PLE, vision mmproj, MTP drafter)",
    )
    pull.add_argument("--uncensored", action="store_true",
                      help="Pull from your account's uncensored catalog (needs adk login, "
                           "age verification and the opt-in on your account)")
    use = ms.add_parser("use", help="Serve a pulled model and point adk at it")
    use.add_argument("id", help="Catalogue id (see: adk models list)")
    use.add_argument("--port", type=int, default=0,
                     help="Port to serve on (default: 8080 chat, 8229 embedding)")
    use.add_argument("--dir", default="", help="Where the model was pulled to")
    use.add_argument("--kv-quant", default=catalogue.DEFAULT_KV_QUANT,
                     choices=list(catalogue.SUPPORTED_KV_QUANTS),
                     help="aitherkvcache KV quantization mode (default: fp16)")
    use.add_argument("--ctx", type=int, default=0,
                     help="Context length override (default: model max/131072)")
    use.add_argument("--threads", type=int, default=0,
                     help="CPU worker threads for awzeal-core (default: 0 = auto CPU cores)")
    use.add_argument("--no-start", action="store_true",
                     help="Only point adk at the endpoint; do not (re)start a server")
    stop_p = ms.add_parser("stop", help="Stop any local model server started by `adk models use`")
    stop_p.add_argument("--dir", default="", help="Override server install root")


def _hardware(args: Any) -> probe.Hardware:
    from . import probe

    budget = int(getattr(args, "budget_mb", 0) or 0)
    if budget > 0:
        return probe.Hardware("given", budget, "--budget-mb", 0)
    return probe.detect()


def _dirs_arg(args: Any) -> Optional[List[Path]]:
    raw = str(getattr(args, "dir", "") or "").strip()
    return [Path(raw).expanduser()] if raw else None


def cmd_list(args: Any, cat: Dict[str, Any]) -> int:
    from . import catalogue

    hw = _hardware(args)
    dirs = _dirs_arg(args)
    cpu_only = hw.kind == "ram"
    show_all = bool(getattr(args, "all", False))
    rows = catalogue.rows(
        cat,
        hw.budget_mb,
        dirs=dirs,
        cpu_only=cpu_only,
        ram_mb=hw.ram_mb,
        include_refused=show_all,
        include_local_only=show_all,
        include_deprecated=show_all,
    )
    local_ggufs = catalogue.discover_local_ggufs(cat, dirs=dirs)
    if getattr(args, "json", False):
        _say(
            json.dumps(
                {"hardware": hw.to_dict(), "models": rows, "local_ggufs": local_ggufs},
                indent=2,
            )
        )
        return 0
    _say(f"This machine: {hw.describe()}")
    _say("")
    _say(f"{'ID':<34}{'SIZE':>9}  {'NEEDS':>8}  {'FITS':<5}{'ROLE':<10}{'RUNTIME':<17}LICENCE")
    for r in rows:
        status = "ok" if r["allowed"] else "REFUSED"
        disk_tag = " [ON DISK]" if r.get("on_disk") else ""
        local_tag = " [LOCAL-ONLY]" if r.get("local_only") else ""
        dep_tag = " [DEPRECATED]" if r.get("deprecated") else ""
        _say(f"{r['id']:<34}{_gb(r['size_mb']):>9}  {_gb(r['floor_mb']):>8}  "
             f"{'yes' if r['fits'] else 'no':<5}{r['role']:<10}{r['runtime']:<17}"
             f"{r['licence']} [{status}]{dep_tag}{local_tag}{disk_tag}")
        _say(f"    {r['purpose'] or '-'}")
        if not r["allowed"]:
            _say(f"    refused: {r['reason']}")
    extra_ggufs = [g for g in local_ggufs if not g.get("matched")]
    if extra_ggufs:
        _say("")
        _say("Unrecognized local GGUF files on disk:")
        for g in extra_ggufs:
            _say(f"  [LOCAL] {g['filename']} ({_gb(int(g['size_mb']))}) — {g['path']}")
    _say("")
    if show_all:
        _say(
            "NEEDS = runtime memory (VRAM on GPU, or RAM on CPU; includes fp16 KV & PLE). "
            "REFUSED models cannot be pulled; DEPRECATED / unshipped models are hidden by default."
        )
    else:
        _say(
            "NEEDS = runtime memory (VRAM on GPU, or RAM on CPU; includes fp16 KV & PLE). "
            "Pass --all to include licence-refused, deprecated/experimental, "
            "or un-pulled local-only models."
        )
    return 0


def cmd_recommend(args: Any, cat: Dict[str, Any]) -> int:
    from . import catalogue

    hw = _hardware(args)
    dirs = _dirs_arg(args)
    cpu_only = hw.kind == "ram"
    preset = str(getattr(args, "preset", "flagship") or "flagship")
    ladder_pick = catalogue.recommend(cat, hw.budget_mb, cpu_only=cpu_only)
    aither_pick = catalogue.recommend_aither(
        cat, hw.budget_mb, ram_mb=hw.ram_mb, cpu_only=cpu_only, preset=preset, dirs=dirs
    )
    pick = aither_pick or ladder_pick
    skipped = catalogue.refused_rungs(cat, hw.budget_mb)
    also = catalogue.beyond_ladder_choices(cat, hw.budget_mb, cpu_only=cpu_only)
    ranked = catalogue.aither_candidates(
        cat, hw.budget_mb, ram_mb=hw.ram_mb, cpu_only=cpu_only, preset=preset, dirs=dirs
    )
    if pick:
        ranked = [pick, *[mid for mid in ranked if mid != pick]]
    if getattr(args, "json", False):
        out_doc: Dict[str, Any] = {
            "hardware": hw.to_dict(),
            "recommended": pick,
            "aither_recommended": aither_pick,
            "kv_quant": catalogue.DEFAULT_KV_QUANT,
            "choices": [
                {
                    "id": mid,
                    "score": catalogue.bench_score(cat["models"][mid]),
                    "supports_tools": bool(cat["models"][mid].get("supports_tools", False)),
                    "supports_vision": bool(cat["models"][mid].get("supports_vision", False)),
                    "cuda_vision": bool(cat["models"][mid].get("cuda_vision", False)),
                    "cuda_audio": bool(cat["models"][mid].get("cuda_audio", False)),
                }
                for mid in ranked
            ],
            "fits_but_refused": skipped,
            "also_fits_beyond_ladder": also,
        }
        if cpu_only:
            out_doc["cpu_tool_guidance"] = _cpu_tool_guidance(
                cat,
                ram_mb=int(hw.ram_mb or hw.budget_mb),
                recommended_id=pick,
                dirs=dirs,
            )
        _say(json.dumps(out_doc, indent=2))
        return 0 if (pick or aither_pick) else 1
    _say(f"This machine: {hw.describe()}")
    if pick:
        m = cat["models"][pick]
        mem_kind = "RAM" if cpu_only else "VRAM"
        rt_raw = str(m.get("runtime") or "llama.cpp")
        rt_label = "awzeal-core CPU" if (cpu_only and rt_raw.startswith("awzeal")) else rt_raw
        _say(
            f"Recommended: {pick} ({_gb(int(m['size_mb']))}, needs "
            f"{_gb(catalogue.floor_mb(cat, m, cpu_only=cpu_only))} {mem_kind}, {rt_label}) - "
            f"{m.get('purpose') or ''}".rstrip(" -")
        )
        _say(f"  licence: {catalogue.licence_verdict(m).reason}")
        _say(f"  next: adk models pull {pick} && adk models use {pick}")
        if cpu_only:
            guidance = _cpu_tool_guidance(
                cat,
                ram_mb=int(hw.ram_mb or hw.budget_mb),
                recommended_id=pick,
                dirs=dirs,
            )
            if guidance.get("llamacpp_alternative") and pick != guidance["llamacpp_alternative"]:
                l_id = guidance["llamacpp_alternative"]
                l_ram = _gb(int(guidance["llamacpp_min_ram_mb"] or 11264))
                _say(
                    f"  alt (llama.cpp): {l_id} (needs {l_ram} RAM) via "
                    f"`{guidance['llamacpp_command']}` or "
                    f"`adk models pull {l_id} && adk models use {l_id}`."
                )
            if not guidance["recommended_supports_tools"]:
                local_hint = (
                    f"use {guidance['local_tool_calling_model']} for local CPU tools, or "
                    if guidance["local_tool_calling_model"]
                    else ""
                )
                _say(
                    f"  note (no-GPU): {pick} is chat-only on CPU; "
                    f"for agent tool calling {local_hint}"
                    "use hosted https://mcp.aitherium.com/v1 "
                    "(`adk backend set gateway`) or BYOK (`adk keys set <provider>`)."
                )
            else:
                _say(
                    f"  note (no-GPU): {pick} is verified for local CPU tool calling; "
                    "for faster cloud agent tool calling use https://mcp.aitherium.com/v1 "
                    "(`adk backend set gateway`) or BYOK (`adk keys set <provider>`)."
                )
        if len(ranked) > 1:
            _say("")
            _say("Your choices on this hardware (best first; any of them works):")
            for mid in ranked[:8]:
                mm = cat["models"][mid]
                score = catalogue.bench_score(mm)
                need_str = _gb(catalogue.floor_mb(cat, mm, cpu_only=cpu_only))
                tag = f"score {score:.2f}" if score is not None else f"needs {need_str}"
                cap = f" [{_capability_tag(mm, cpu_only=cpu_only)}]"
                star = "  <- recommended" if mid == pick else ""
                _say(f"  {mid:<32} {_gb(int(mm['size_mb'])):>7}  {tag}{cap}{star}")
            _say("  pick one: adk models pull <id> && adk models use <id>")
        _say_beyond_ladder(also)
        return 0
    if skipped:
        _say("No model this machine can run may be distributed yet. These fit, but the "
             "licence gate refuses them:")
        for mid in skipped:
            _say(f"  {mid}: {catalogue.licence_verdict(cat['models'][mid]).reason}")
    else:
        _say(f"No catalogue model fits {_gb(hw.budget_mb)} with headroom "
             f"(the floor is {_gb(int(cat.get('min_budget_mb') or 0))}).")
    return 1


def cmd_info(args: Any, cat: Dict[str, Any]) -> int:
    hw = _hardware(args)
    dirs = _dirs_arg(args)
    m = catalogue.resolve_model(cat, args.id) or catalogue.get(cat, args.id)
    mid = str(m["id"])
    cpu_only = hw.kind == "ram"
    vram_mb = 0 if cpu_only else hw.budget_mb
    ram_mb = int(getattr(args, "ram_mb", 0) or 0) or int(
        hw.ram_mb or (hw.budget_mb if cpu_only else 0)
    )
    local_ggufs = catalogue.discover_local_ggufs(cat, dirs=dirs)
    local_path = catalogue.local_paths_by_id(cat, local_ggufs).get(mid)
    fit_info = catalogue.classify_fit(
        cat, m, vram_mb=vram_mb, ram_mb=ram_mb, cpu_only=cpu_only,
        on_disk=local_path is not None, local_path=local_path,
    )
    verdict = catalogue.licence_verdict(m)
    lic = m.get("licence") or {}
    attachments_catalog = cat.get("attachments") or {}
    resolved_attachments: Dict[str, Any] = {}
    for key in ("ple_attachment", "vision_attachment", "drafter_attachment"):
        aid = m.get(key)
        if aid and aid in attachments_catalog:
            resolved_attachments[key] = attachments_catalog[aid]
    floor = catalogue.floor_mb(cat, m, cpu_only=cpu_only)
    does_fit = catalogue.fits(cat, m, hw.budget_mb, cpu_only=cpu_only, ram_mb=ram_mb)
    payload = {
        "id": mid,
        "family": catalogue.infer_family(mid, m),
        "role": str(m.get("role") or "chat"),
        "roles": list(m.get("roles") or []),
        "file": str(m.get("file") or ""),
        "quant": str(m.get("quant") or ""),
        "runtime": str(m.get("runtime") or "llama.cpp"),
        "purpose": str(m.get("purpose") or ""),
        "summary": str(m.get("summary") or ""),
        "deprecated": fit_info["deprecated"],
        "experimental": fit_info["experimental"],
        "gpu_only": fit_info["gpu_only"],
        "requires_cuda": fit_info["requires_cuda"],
        "size_mb": int(m["size_mb"]),
        "size_bytes": m.get("size_bytes"),
        "sha256": m.get("sha256"),
        "parts": int(m.get("parts") or 0),
        "join": bool(m.get("join", False)),
        "local_only": bool(m.get("local_only", False)),
        "pullable": catalogue.is_pullable(m),
        "urls": list(m.get("urls") or []),
        "companions": list(m.get("companions") or []),
        "attachments": resolved_attachments,
        "aliases": list(m.get("aliases") or []),
        "kv_quant": fit_info["kv_quant"],
        "max_ctx": fit_info["max_ctx"],
        "recommended_ctx": fit_info["recommended_ctx"],
        "kv_cache_mb_at_ctx": fit_info["kv_cache_mb_at_ctx"],
        "min_vram_mb": fit_info["min_vram_mb"],
        "min_ram_mb": fit_info["min_ram_mb"],
        "min_disk_mb": fit_info["min_disk_mb"],
        "floor_mb": floor,
        "fits": does_fit,
        "fit": fit_info["fit"],
        "mode": fit_info["mode"],
        "fit_reason": fit_info["reason"],
        "supports_tools": fit_info["supports_tools"],
        "supports_vision": fit_info["supports_vision"],
        "supports_thinking": fit_info["supports_thinking"],
        "cuda_vision": fit_info["cuda_vision"],
        "cuda_audio": fit_info["cuda_audio"],
        "on_disk": local_path is not None,
        "local_path": local_path,
        "allowed": verdict.allowed,
        "licence": {
            "id": str(m.get("licence_id") or mid),
            "name": lic.get("name") or "none recorded",
            "url": lic.get("url") or "",
            "redistribution_ok": lic.get("redistribution_ok"),
            "commercial_ok": lic.get("commercial_ok"),
            "attribution_required": lic.get("attribution_required"),
            "reason": verdict.reason,
        },
        "bench": m.get("bench"),
        "hardware": hw.to_dict(),
    }
    if getattr(args, "json", False):
        _say(json.dumps(payload, indent=2))
        return 0
    _say(f"Model:       {mid} ({payload['family']}, {payload['role']})")
    if payload["deprecated"]:
        _say("Status:      DEPRECATED / EXPERIMENTAL (hidden from default list; pass --all)")
    _say(f"Purpose:     {payload['purpose'] or '-'}")
    if payload["summary"] and payload["summary"] != payload["purpose"]:
        _say(f"Summary:     {payload['summary']}")
    _say(f"File:        {payload['file']} ({_gb(payload['size_mb'])}"
         + (f", {payload['size_bytes']:,} B" if payload["size_bytes"] else "")
         + (f", {payload['parts']} parts" if payload["join"] else "") + ")")
    if payload["sha256"]:
        _say(f"SHA-256:     {payload['sha256']}")
    _say(f"Runtime:     {payload['runtime']}  |  Quant: {payload['quant'] or '-'}")
    _say(f"Context:     {payload['kv_quant']} / {_ctx_label(payload['recommended_ctx'])} default "
         f"(max {_ctx_label(payload['max_ctx'])})")
    caps = [c for c, ok in (("tools", payload["supports_tools"]),
                            ("vision", payload["supports_vision"]),
                            ("thinking", payload["supports_thinking"])) if ok]
    cuda_omni = [c for c, ok in (("vision", payload["cuda_vision"]),
                                 ("audio", payload["cuda_audio"])) if ok]
    cap_parts: List[str] = []
    if caps:
        cap_parts.append(", ".join(caps))
    if not payload["supports_tools"] and payload["role"] == "chat":
        cap_parts.append("chat-only on CPU" if cuda_omni else "chat-only")
    if cuda_omni:
        cap_parts.append(f"CUDA omni: {', '.join(cuda_omni)} (requires CUDA awzeal-d)")
    if cap_parts:
        _say(f"Capabilities: {'; '.join(cap_parts)}")
    _say(f"Memory:      needs {_gb(floor)} {'RAM' if cpu_only else 'VRAM'} "
         f"(min VRAM {_gb(payload['min_vram_mb']) if payload['min_vram_mb'] else '-'}, "
         f"min RAM {_gb(payload['min_ram_mb'])}, min disk {_gb(payload['min_disk_mb'])})")
    _say(f"This machine: {hw.describe()} -> fits={'yes' if does_fit else 'no'} "
         f"({payload['fit']}, {payload['mode']}: {payload['fit_reason']})")
    _say(f"On disk:     {local_path or 'no'}")
    status = "ok" if verdict.allowed else "REFUSED"
    _say(f"Licence:     {payload['licence']['name']} [{status}] — {verdict.reason}")
    if payload["aliases"]:
        _say(f"Aliases:     {', '.join(payload['aliases'])}")
    if payload["local_only"]:
        _say("Source:      local-only checkpoint (no public download URL)")
    elif payload["urls"]:
        if payload["join"]:
            _say(
                f"Source:      {len(payload['urls'])} split parts starting at "
                f"{payload['urls'][0]}"
            )
        else:
            for i, u in enumerate(payload["urls"]):
                label = "Source:" if i == 0 else f"Source[{i}]:"
                _say(f"{label:<13}{u}")
    if resolved_attachments:
        _say("Attachments: " + ", ".join(f"{k}={v['id']} ({_gb(int(v['size_mb']))})"
                                          for k, v in resolved_attachments.items()))
    if not verdict.allowed:
        _say(f"Next:        cannot pull ({verdict.reason})")
    elif payload["local_only"] and not local_path:
        _say("Next:        place local weights in ~/.local/share/awnix/models/")
    elif payload["role"] == "tts":
        _say('Next:        adk home voice --say "hello"')
    elif local_path:
        _say(f"Next:        adk models use {mid}")
    else:
        _say(f"Next:        adk models pull {mid} && adk models use {mid}")
    return 0


def _say_beyond_ladder(also: List[Dict[str, Any]]) -> None:
    """The "you could also run" block: models above the ladder that fit, never the pick."""
    if not also:
        return
    _say("")
    _say("You could also run (above the default ladder; opt-in, not the recommendation):")
    for o in also:
        machines = "one machine" if o["machines"] == 1 else f"{o['machines']} machines"
        score = (f"score {o['score']:.2f} on item set {o['item_set']}"
                 if o["score"] is not None else "no score of ours")
        _say(f"  {o['id']:<14} {o['name']}, {_gb(o['size_mb'])} {o['quant']}, needs "
             f"{_gb(o['floor_mb'])}, {machines}, {score}")
        _say(f"    measured on: {o['served_on']}")
        for line in o["evidence"]:
            _say(f"    evidence: {line}")
    _say("  try one: adk models pull <id> && adk models use <id>")


def _gated(cat: Dict[str, Any], model_id: str, verb: str) -> Optional[Dict[str, Any]]:
    """The model when the licence gate permits it; else print the refusal -> None."""
    m = catalogue.resolve_model(cat, model_id) or catalogue.get(cat, model_id)
    verdict = catalogue.licence_verdict(m)
    if not verdict.allowed:
        _err(f"adk models {verb}: refused '{model_id}': {verdict.reason}")
        return None
    return m


def cmd_pull_uncensored(args: Any) -> int:
    """``adk models pull <id> --uncensored``: the account-gated catalog, never the local one."""
    from . import serve, uncensored

    dest_dir = Path(args.dir) if args.dir else serve.models_dir()
    return uncensored.pull(args.id, dest_dir, _say, _err)


def cmd_fit(args: Any, cat: Dict[str, Any]) -> int:
    hw = _hardware(args)
    dirs = _dirs_arg(args)
    cpu_only = hw.kind == "ram"
    vram_mb = 0 if cpu_only else hw.budget_mb
    ram_mb = int(getattr(args, "ram_mb", 0) or 0) or int(
        hw.ram_mb or (hw.budget_mb if cpu_only else 0)
    )
    disk_gb = int(getattr(args, "disk_gb", 0) or 0)
    free_disk_mb = disk_gb * 1024 if disk_gb > 0 else None
    preset = str(getattr(args, "preset", "flagship") or "flagship")
    kv_quant = str(
        getattr(args, "kv_quant", catalogue.DEFAULT_KV_QUANT) or catalogue.DEFAULT_KV_QUANT
    )
    report = catalogue.fit_matrix(
        cat,
        vram_mb=vram_mb,
        ram_mb=ram_mb,
        free_disk_mb=free_disk_mb,
        preset=preset,
        cpu_only=cpu_only,
        dirs=dirs,
        kv_quant=kv_quant,
    )
    show_all = bool(getattr(args, "all", False))
    visible_models = [
        r for r in report["models"]
        if show_all or (
            r["allowed"]
            and not r.get("deprecated")
            and r.get("runtime_available", True)
            and (not r.get("local_only") or r.get("on_disk"))
        )
    ]
    report_out = dict(report, models=visible_models)
    report_out["hardware"] = hw.to_dict()
    cpu_guidance = (
        _cpu_tool_guidance(
            cat,
            ram_mb=ram_mb,
            recommended_id=report.get("recommended"),
            dirs=dirs,
        )
        if cpu_only
        else None
    )
    if cpu_guidance is not None:
        report_out["cpu_tool_guidance"] = cpu_guidance
        report_out["cpu_recommended"] = cpu_guidance["cpu_recommended"]
        report_out["cpu_next_command"] = cpu_guidance["next_command"]
    if getattr(args, "json", False):
        _say(json.dumps(report_out, indent=2))
        return 0 if report.get("recommended") else 1
    _say(f"This machine: {hw.describe()} (aitherkvcache --kv-quant {kv_quant})")
    _say("")
    if report.get("presets"):
        _say("Brain Presets:")
        for pid in ("flagship", "assistant", "engineer", "private"):
            p = report["presets"].get(pid)
            if p:
                star = " *" if pid == preset else "  "
                rec_name = str(p.get("recommended") or "none")
                blurb = p.get("blurb", "")
                _say(f"{star}{pid:<12} -> {rec_name:<32} {blurb}")
        _say("")
    mem_col = "RAM" if cpu_only else "VRAM"
    _say(
        f"{'ID':<34}{'FIT':<10}{'MODE':<5}{'SIZE':>8}{mem_col:>8}  "
        f"{'KV/CTX':<13}{'RUNTIME':<16}LICENCE"
    )
    for r in visible_models:
        lic = "ok" if r["allowed"] else "REFUSED"
        disk_tag = " [ON DISK]" if r.get("on_disk") else ""
        local_tag = " [LOCAL-ONLY]" if r.get("local_only") else ""
        dep_tag = " [DEPRECATED]" if r.get("deprecated") else ""
        mem_mb = r["min_ram_mb"] if cpu_only else r["min_vram_mb"]
        v_str = _gb(mem_mb) if mem_mb else "-"
        kv_str = (
            f"{r.get('kv_quant', catalogue.DEFAULT_KV_QUANT)}/"
            f"{_ctx_label(int(r.get('recommended_ctx', 131072)))}"
        )
        _say(f"{r['id']:<34}{r['fit']:<10}{r['mode']:<5}{_gb(r['size_mb']):>8}{v_str:>8}  "
             f"{kv_str:<13}{r['runtime']:<16}[{lic}]{dep_tag}{local_tag}{disk_tag}")
    if report.get("recommended"):
        rec = report["recommended"]
        _say("")
        _say(f"Recommended ({preset}): {rec}")
        if cpu_guidance is not None and cpu_guidance.get("cpu_recommended"):
            cpu_pick = cpu_guidance["cpu_recommended"]
            cpu_ram = _gb(int(cpu_guidance.get("cpu_min_ram_mb") or 0))
            cpu_engine = str(cpu_guidance.get("cpu_engine") or "cpu")
            if cpu_pick == rec:
                _say(f"  next: adk models pull {rec} && adk models use {rec}")
            else:
                _say(f"  next: adk models setup --model {rec} --kv-quant {kv_quant}")
                _say(
                    f"  CPU-ready pick: {cpu_pick} ({cpu_ram} RAM, {cpu_engine}) -> "
                    f"adk models pull {cpu_pick} && adk models use {cpu_pick}"
                )
            if cpu_guidance.get("llamacpp_alternative"):
                l_id = cpu_guidance["llamacpp_alternative"]
                l_ram = _gb(int(cpu_guidance.get("llamacpp_min_ram_mb") or 11264))
                _say(
                    f"  alt (llama.cpp): {l_id} (needs {l_ram} RAM) via "
                    f"`{cpu_guidance['llamacpp_command']}`."
                )
        else:
            _say(f"  next: adk models setup --model {rec} --kv-quant {kv_quant}")
        if cpu_guidance is not None:
            if not cpu_guidance["recommended_supports_tools"]:
                local_pick = cpu_guidance["local_tool_calling_model"]
                rec_entry = (cat.get("models") or {}).get(rec, {})
                cuda_suffix = (
                    " (native vision/audio require CUDA awzeal-d)."
                    if (rec_entry.get("cuda_vision") or rec_entry.get("cuda_audio"))
                    else "."
                )
                _say(f"  note (CPU-only): {rec} is chat-only on CPU{cuda_suffix}")
                if local_pick:
                    _say(
                        "  for local CPU agent tool calling: run `adk models recommend` "
                        f"({local_pick}: `adk models pull {local_pick} && "
                        f"adk models use {local_pick}`)."
                    )
            _say(
                "  for hosted / cloud agent tool calling without a GPU: "
                "https://mcp.aitherium.com/v1 (`adk backend set gateway`) "
                "or BYOK (`adk keys set <provider>`)."
            )
        return 0
    return 1


def cmd_setup(args: Any, cat: Dict[str, Any]) -> int:
    """Auto-discover local GGUFs, select a 5-family model, and configure ``aitherkvcache``."""
    from . import serve

    raw_ctx = getattr(args, "ctx", None)
    if raw_ctx is not None:
        try:
            parsed_ctx = int(raw_ctx)
        except (TypeError, ValueError):
            _err(f"adk models setup: --ctx must be a non-negative integer (got {raw_ctx!r})")
            return 2
        if parsed_ctx < 0:
            _err(f"adk models setup: --ctx must be non-negative (got {parsed_ctx})")
            return 2

    hw = _hardware(args)
    dirs = _dirs_arg(args)
    kv_quant = str(
        getattr(args, "kv_quant", catalogue.DEFAULT_KV_QUANT) or catalogue.DEFAULT_KV_QUANT
    )
    preset = str(getattr(args, "preset", "flagship") or "flagship")
    cpu_only = hw.kind == "ram"
    vram_mb = 0 if cpu_only else hw.budget_mb
    ram_mb = int(hw.ram_mb or hw.budget_mb or 0)
    matrix = catalogue.fit_matrix(
        cat,
        vram_mb=vram_mb,
        ram_mb=ram_mb,
        preset=preset,
        cpu_only=cpu_only,
        dirs=dirs,
        kv_quant=kv_quant,
    )
    local_ggufs = matrix.get("local_ggufs") or []
    requested = str(getattr(args, "model", "") or "").strip()

    chosen_model: Optional[Dict[str, Any]] = None
    local_path: Optional[str] = None
    if requested:
        req_path = Path(requested).expanduser()
        if req_path.is_file():
            local_path = str(req_path)
            chosen_model = catalogue.resolve_model(cat, req_path.name)
            if chosen_model is None:
                chosen_id = req_path.stem.lower()
                chosen_model = {
                    "id": chosen_id,
                    "file": req_path.name,
                    "size_mb": max(1, int(req_path.stat().st_size // (1024 * 1024))),
                    "runtime": "awzeal-bonsai",
                    "family": catalogue.infer_family(req_path.stem),
                    "kv_quant": kv_quant,
                    "max_ctx": int(
                        getattr(args, "ctx", catalogue.DEFAULT_AITHER_CTX)
                        or catalogue.DEFAULT_AITHER_CTX
                    ),
                }
        else:
            chosen_model = catalogue.resolve_model(cat, requested)
            if chosen_model is None:
                chosen_model = catalogue.get(cat, requested)
    else:
        # Prefer the preset's hardware pick, preferring already-on-disk 5-family models.
        rec_id = matrix.get("recommended")
        order = (matrix.get("presets", {}).get(preset) or {}).get("order") or []
        by_id = {r["id"]: r for r in matrix["models"]}
        on_disk_fit = next(
            (
                mid
                for mid in order
                if by_id.get(mid, {}).get("on_disk")
                and by_id[mid].get("allowed")
                and by_id[mid]["fit"] in ("perfect", "tight", "cpu_only")
            ),
            None,
        )
        pick_id = on_disk_fit or rec_id or serve.DEFAULT_AITHER_MODEL
        chosen_model = (
            (cat.get("models") or {}).get(pick_id) or catalogue.resolve_model(cat, pick_id)
        )

    if chosen_model is None:
        raise catalogue.CatalogueError("unable to select a model during setup")

    verdict = catalogue.licence_verdict(chosen_model) if "licence" in chosen_model else None
    if verdict is not None and not verdict.allowed:
        _err(f"adk models setup: refused '{chosen_model.get('id')}': {verdict.reason}")
        return 1

    chosen_id = str(chosen_model.get("id") or serve.DEFAULT_AITHER_MODEL)
    fname = str(chosen_model.get("file") or f"{chosen_id}.gguf")
    if local_path is None:
        for g in local_ggufs:
            g_file = str(g.get("filename") or "").lower()
            if g.get("model_id") == chosen_id or g_file == fname.lower():
                local_path = str(g["path"])
                break
    if local_path is None:
        found = serve.find_model_file(fname, extra_dirs=dirs)
        if found is not None:
            local_path = str(found)

    req_ctx = int(getattr(args, "ctx", 0) or 0)
    ctx = req_ctx or catalogue.effective_max_ctx(chosen_model, kv_quant=kv_quant)
    model_ref = local_path or str(serve.models_dir() / fname)
    aitherkvcache_flags = ["--kv-quant", kv_quant, "--max-ctx", str(ctx)]
    launch_cmd = serve.omni_server_command(
        Path(model_ref),
        serve.CHAT_PORT,
        alias=chosen_id,
        ctx_size=ctx,
        kv_quant=kv_quant,
    )
    kv_est_mb = catalogue.kv_cache_mb(
        ctx, kv_quant=kv_quant, size_mb=int(chosen_model.get("size_mb") or 4000)
    )
    config_patch = {
        "default_backend": "vllm",
        "inference_url": f"http://127.0.0.1:{serve.CHAT_PORT}/v1",
        "default_model": chosen_id,
        "local_model_id": chosen_id,
        "kv_quant": kv_quant,
        "context_length": ctx,
    }
    dry_run = bool(getattr(args, "dry_run", False))
    config_written = False
    if not dry_run:
        from adk.config import save_saved_config

        save_saved_config(config_patch)
        serve.write_active_model_state(
            chosen_model,
            Path(model_ref),
            kv_quant=kv_quant,
            ctx_size=ctx,
        )
        config_written = True

    result = {
        "ok": True,
        "dry_run": dry_run,
        "config_written": config_written,
        "hardware": hw.to_dict(),
        "model": chosen_id,
        "family": catalogue.infer_family(chosen_id, chosen_model),
        "file": fname,
        "on_disk": local_path is not None,
        "local_path": local_path,
        "kv_quant": kv_quant,
        "ctx": ctx,
        "kv_cache_mb": kv_est_mb,
        "aitherkvcache": {
            "kv_quant": kv_quant,
            "max_ctx": ctx,
            "kv_cache_mb": kv_est_mb,
            "args": aitherkvcache_flags,
        },
        "aitherkvcache_flags": aitherkvcache_flags,
        "command": launch_cmd,
        "config": config_patch,
        "discovered_ggufs": local_ggufs,
    }
    if getattr(args, "json", False):
        _say(json.dumps(result, indent=2))
        return 0
    _say(f"Aither Model Setup ({'dry-run' if dry_run else 'saved'}):")
    _say(f"  Model:         {chosen_id} ({result['family']})")
    _say(f"  Local weights: {local_path or 'not on disk (run adk models pull ' + chosen_id + ')'}")
    _say(f"  aitherkvcache: --kv-quant {kv_quant} --max-ctx {ctx} (~{kv_est_mb} MiB KV)")
    _say(f"  Command:       {' '.join(launch_cmd)}")
    return 0


def cmd_bench(args: Any, cat: Dict[str, Any]) -> int:
    from . import serve

    port = int(getattr(args, "port", 0) or 0)
    if port <= 0:
        for cand in (8199, serve.CHAT_PORT, 8126, 8129):
            if serve._healthy(cand):
                port = cand
                break
    if port <= 0:
        _err("adk models bench: no healthy local model server found on ports 8199/8080/8126/8129; "
             "pass --port <N> or run `adk models use <id>` first")
        return 1
    model_id = str(getattr(args, "model", "") or serve.DEFAULT_AITHER_MODEL)
    max_tokens = int(getattr(args, "max_tokens", 64) or 64)
    try:
        res = serve.bench_live(port, model_id=model_id, max_tokens=max_tokens)
    except serve.ServeError as exc:
        _err(f"adk models bench: {exc}")
        return 1
    if getattr(args, "json", False):
        _say(json.dumps(res, indent=2))
        return 0
    _say(f"Single-agent batch=1 benchmark ({res['endpoint']}, model={res['model']}):")
    _say(f"  TTFT:       {res['ttft_ms']:.1f} ms")
    _say(
        f"  Decode TPS: {res['decode_tps']:.2f} tok/s "
        f"({res['tokens']} tokens in {res['total_s']:.2f}s)"
    )
    return 0


def cmd_pull(args: Any, cat: Dict[str, Any]) -> int:
    from . import download, serve

    m = _gated(cat, args.id, "pull")
    if m is None:
        return 1
    if m.get("local_only") or not m.get("urls"):
        _err(f"adk models pull: '{m['id']}' is a local-only checkpoint with no public download URL")
        return 1
    dest_dir = Path(args.dir) if args.dir else serve.models_dir()
    _say(f"Pulling {args.id} -> {dest_dir}")
    try:
        path, hashed = download.fetch_model(m, dest_dir, say=_say)
    except download.DownloadError as exc:
        _err(f"adk models pull: {exc}")
        return 1
    if hashed:
        _say(f"Ready: {path} (size and sha256 verified)")
    else:
        _say(f"Ready: {path} (size verified against the mirror; the catalogue records no "
             "sha256 for this model, so its content is NOT hash-verified)")
    if getattr(args, "with_attachments", False):
        attachments = cat.get("attachments") or {}
        for key in ("ple_attachment", "vision_attachment", "drafter_attachment"):
            aid = m.get(key)
            if not aid or aid not in attachments:
                continue
            att = attachments[aid]
            _say(f"Pulling attachment {aid} ({att['file']}) -> {dest_dir}")
            try:
                apath, ahash = download.fetch_model(att, dest_dir, say=_say)
                _say(
                    f"  attachment ready: {apath} "
                    f"({'sha256 verified' if ahash else 'size verified'})"
                )
            except download.DownloadError as exc:
                _err(f"  warning: failed to pull attachment {aid}: {exc}")
    _say(f"  next: adk models use {args.id}")
    return 0


def cmd_use(args: Any, cat: Dict[str, Any]) -> int:
    from . import serve

    raw_ctx = getattr(args, "ctx", None)
    if raw_ctx is not None:
        try:
            parsed_ctx = int(raw_ctx)
        except (TypeError, ValueError):
            _err(f"adk models use: --ctx must be a non-negative integer (got {raw_ctx!r})")
            return 2
        if parsed_ctx < 0:
            _err(f"adk models use: --ctx must be non-negative (got {parsed_ctx})")
            return 2

    m = _gated(cat, args.id, "use")
    if m is None:
        return 1
    role = str(m.get("role") or "chat")
    if role == "tts":
        # A voice is a file a local runtime reads, not an endpoint llama.cpp serves.
        _err(f"adk models use: '{args.id}' is a voice, not a served model; speak with: "
             'adk home voice --say "hello"')
        return 1
    port = int(args.port or (serve.EMBED_PORT if role == "embedding" else serve.CHAT_PORT))
    explicit_dir = Path(args.dir) if args.dir else None
    gguf = (
        (explicit_dir / m["file"])
        if explicit_dir is not None
        else (serve.find_model_file(m["file"]) or (serve.models_dir() / m["file"]))
    )
    size = m.get("size_bytes")
    if not gguf.is_file() or (size and gguf.stat().st_size != size):
        _err(f"adk models use: {gguf} is missing or incomplete; run: adk models pull {args.id}")
        return 1
    kv_quant = str(
        getattr(args, "kv_quant", "") or catalogue.DEFAULT_KV_QUANT
    )
    req_ctx = int(getattr(args, "ctx", 0) or 0)
    req_threads = int(getattr(args, "threads", 0) or 0) or None
    ctx_size = req_ctx or catalogue.effective_max_ctx(m, kv_quant=kv_quant)
    if not args.no_start:
        try:
            serve.start(
                m, gguf, port, say=_say,
                kv_quant=kv_quant, ctx_size=ctx_size, threads=req_threads,
            )
        except serve.ServeError as exc:
            _err(f"adk models use: {exc}")
            return 1
    from adk.config import save_saved_config

    cfg = serve.backend_config(m, port)
    save_saved_config(dict(cfg))
    if role == "chat":
        serve.sync_tui_config(
            str(cfg.get("default_model") or args.id),
            str(cfg.get("inference_url") or ""),
        )
    if role == "chat":
        attachments = cat.get("attachments") or {}
        mdir = gguf.parent
        def _att_path(key: str) -> Optional[Path]:
            aid = m.get(key)
            if not aid or aid not in attachments:
                return None
            cand = mdir / str(attachments[aid]["file"])
            return cand if cand.is_file() else None
        serve.write_active_model_state(
            m,
            gguf,
            ple_file=_att_path("ple_attachment"),
            mmproj=_att_path("vision_attachment"),
            drafter_file=_att_path("drafter_attachment"),
            kv_quant=kv_quant,
            ctx_size=ctx_size,
        )
    if role == "embedding":
        _say(f"Embedding endpoint: {cfg['embeddings_url']} ({args.id}). The chat backend "
             "was not changed.")
        _say(f"  adk now embeds in the {args.id} space (saved embed_space; "
             "AITHER_EMBED_SPACE still overrides it)")
    else:
        _say(f"Chat backend: {cfg['inference_url']} serving {args.id} as "
             f"{cfg['default_model']}. adk status / adk start now use it.")
        if not args.no_start:
            _say("  The login autostart entry still names the model the installer chose; "
                 "re-run `adk models use` after a reboot, or re-run the installer.")
    return 0


def cmd_stop(args: Any, _cat: Dict[str, Any]) -> int:
    """Stop any local chat/embedding server started by ``adk models use`` (R7)."""
    from . import serve

    root = Path(args.dir).expanduser() if getattr(args, "dir", "") else None
    stopped = serve.stop_all_ours(root=root, say=_say)
    if stopped == 0:
        _say("No running local model server recorded by `adk models use`.")
    return 0


def run(args: Any) -> int:
    """Dispatch ``adk models ...``. -> process exit code."""
    from . import catalogue

    sub = getattr(args, "models_command", None)
    handlers = {
        "list": cmd_list, "fit": cmd_fit, "recommend": cmd_recommend, "info": cmd_info,
        "setup": cmd_setup, "pull": cmd_pull, "use": cmd_use, "stop": cmd_stop,
        "bench": cmd_bench,
    }
    if sub not in handlers:
        _say(
            "usage: adk models {list | fit | recommend | info <id> | setup | "
            "pull <id> [--uncensored] | use <id> | stop | bench}"
        )
        return 1
    if sub == "pull" and getattr(args, "uncensored", False):
        return cmd_pull_uncensored(args)
    try:
        return handlers[sub](args, catalogue.load())
    except catalogue.CatalogueError as exc:
        _err(f"adk models: {exc}")
        return 2


def main(argv: Optional[list] = None) -> int:
    """``python -m adk.models.cli`` -- the same family without the full ``adk`` CLI."""
    ap = argparse.ArgumentParser(prog="adk")
    add_parser(ap.add_subparsers(dest="command"))
    args = ap.parse_args(["models"] + list(sys.argv[1:] if argv is None else argv))
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
