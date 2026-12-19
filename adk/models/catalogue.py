"""The model catalogue `adk models` reads, the licence gate, and the recommendation.

ONE FILE, GENERATED. ``adk/data/models_catalogue.json`` is written by the monorepo's
``gen_adk_model_catalogue.py`` from the awnix model catalogue (sizes, URLs, digests, the
ladder), ``model_licenses.yaml`` (licence records) and a small overlay (purpose, runtime).
Nothing here restates a size or a licence flag: this module only reads that file.

THE LICENCE GATE FAILS CLOSED. ``licence_verdict`` permits a model only when its record
exists AND says ``redistribution_ok: true``. No record, ``false``, and "the record does
not say" are all refusals, each with its own one-line reason. ``list`` shows every model;
``pull`` and ``use`` call the gate; ``recommend`` only ever considers permitted models.

BEYOND THE LADDER. ``beyond_ladder`` lists models for a machine with more memory than the
ladder's top rung needs. ``recommend`` never picks one; ``beyond_ladder_choices`` only
ADDS them, as "you could also run", once the budget is past the top rung's floor.

THE SIZING RULE is the appliance selector's (``awnix-model-select.py`` ``select()``): the
largest ladder model whose weights fit ``budget / headroom_divisor``, and nothing at all
below ``min_budget_mb``. Both numbers come from the catalogue.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

CATALOGUE_PATH = Path(__file__).resolve().parent.parent / "data" / "models_catalogue.json"


class CatalogueError(RuntimeError):
    """The catalogue is missing, unreadable, or does not define what was asked for."""


@dataclass(frozen=True)
class Verdict:
    """The licence gate's answer for one model."""

    allowed: bool
    reason: str  # one line; names the record and the flag when refused


def load(path: Optional[Path] = None) -> Dict[str, Any]:
    """The catalogue. Raises rather than returning an empty one.

    Args:
        path: An alternative catalogue file (tests). Default: the packaged one.

    Raises:
        CatalogueError: The file is absent, not JSON, or defines no models.
    """
    p = path or CATALOGUE_PATH
    try:
        doc = json.loads(p.read_text(encoding="utf-8"))
    except OSError as exc:
        raise CatalogueError(f"model catalogue not found at {p} ({exc})") from exc
    except ValueError as exc:
        raise CatalogueError(f"model catalogue at {p} is not JSON ({exc})") from exc
    if not isinstance(doc, dict) or not doc.get("models"):
        raise CatalogueError(f"model catalogue at {p} defines no models")
    return doc


def get(cat: Dict[str, Any], model_id: str) -> Dict[str, Any]:
    """One model's entry.

    Raises:
        CatalogueError: No such id; the message lists the ids that exist.
    """
    m = (cat.get("models") or {}).get(model_id)
    if not m:
        raise CatalogueError(f"no model '{model_id}' in the catalogue "
                             f"(have: {', '.join(sorted(cat.get('models') or {}))})")
    return m


def licence_verdict(model: Dict[str, Any]) -> Verdict:
    """May this model's weights be handed to a customer? Fails closed.

    Only a record that says ``redistribution_ok: true`` permits. A record that omits the
    flag is NOT a grant: nobody wrote down that redistribution is allowed.
    """
    lic = model.get("licence")
    lic_id = model.get("licence_id") or model.get("id")
    if not isinstance(lic, dict):
        return Verdict(False, f"no licence record for '{lic_id}' in model_licenses.yaml")
    name = lic.get("name") or "unknown licence"
    record = lic.get("record") or lic_id
    flag = lic.get("redistribution_ok")
    if flag is True:
        return Verdict(True, f"{name} (record '{record}', redistribution permitted)")
    if flag is False:
        return Verdict(False, f"licence record '{record}' ({name}) says redistribution_ok: false")
    return Verdict(False, f"licence record '{record}' ({name}) does not state "
                          "redistribution_ok, so redistribution is not granted")


def floor_mb(cat: Dict[str, Any], model: Dict[str, Any]) -> int:
    """The memory budget (VRAM, or RAM on CPU) this model needs under the sizing rule."""
    divisor = int(cat.get("headroom_divisor") or 0) or 2
    return max(int(model["size_mb"]) * divisor, int(cat.get("min_budget_mb") or 0))


def fits(cat: Dict[str, Any], model: Dict[str, Any], budget_mb: int) -> bool:
    """Do this model's weights fit ``budget_mb`` with the catalogue's headroom?"""
    return budget_mb > 0 and budget_mb >= floor_mb(cat, model)


#: On a CPU, memory is not the limit, speed is. A 27B model fits 24 GB+ of RAM and
#: was measured at 0.43 tokens/s on a CPU (2026-10-02, awdk 3.8.44); the installer
#: names the 4B there. So a CPU-only recommendation is capped at the 4B's size.
CPU_RECOMMEND_MAX_MB = 1100


def recommend(cat: Dict[str, Any], budget_mb: int, role: str = "chat",
              cpu_only: bool = False) -> Optional[str]:
    """The largest PERMITTED ladder model that fits ``budget_mb``, or None.

    The ladder is the catalogue's; a rung the licence gate refuses is skipped, never
    picked, so a recommendation can always be pulled. ``cpu_only`` caps the pick at
    ``CPU_RECOMMEND_MAX_MB`` so a CPU is never handed a model too slow to use.
    """
    ranked = candidates(cat, budget_mb, role=role, cpu_only=cpu_only)
    return ranked[0] if ranked else None


def bench_score(model: Dict[str, Any]) -> Optional[float]:
    """The model's MEASURED benchmark overall, or None when it was never measured."""
    b = model.get("bench")
    if isinstance(b, dict) and isinstance(b.get("overall"), (int, float)):
        return float(b["overall"])
    return None


def candidates(cat: Dict[str, Any], budget_mb: int, role: str = "chat",
               cpu_only: bool = False) -> List[str]:
    """Every PERMITTED ladder model that fits, best first.

    Ranked by measured benchmark score when every candidate shares one item set, so the
    scores are comparable; an unmeasured model ranks below every measured one. With no
    comparable scores, the largest model that fits wins, as before.
    """
    models = cat.get("models") or {}
    ok: List[str] = []
    for mid in cat.get("ladder") or []:
        m = models.get(mid)
        if not m or m.get("role", "chat") != role:
            continue
        if not licence_verdict(m).allowed or not fits(cat, m, budget_mb):
            continue
        if cpu_only and int(m["size_mb"]) > CPU_RECOMMEND_MAX_MB:
            continue
        ok.append(mid)
    sets = {(models[mid].get("bench") or {}).get("item_set") for mid in ok
            if bench_score(models[mid]) is not None}
    comparable = len(sets) == 1

    def key(mid: str):
        score = bench_score(models[mid]) if comparable else None
        return (score is not None, score or 0.0, int(models[mid]["size_mb"]))

    return sorted(ok, key=key, reverse=True)


def refused_rungs(cat: Dict[str, Any], budget_mb: int) -> List[str]:
    """Ladder models that FIT ``budget_mb`` but the licence gate refuses.

    Reported next to a recommendation so "nothing fits" and "something fits but may not
    be shipped" are never the same message.
    """
    out = []
    for mid in cat.get("ladder") or []:
        m = (cat.get("models") or {}).get(mid)
        if m and fits(cat, m, budget_mb) and not licence_verdict(m).allowed:
            out.append(mid)
    return out


def rows(cat: Dict[str, Any], budget_mb: int) -> List[Dict[str, Any]]:
    """Every model as a display row, ladder order first, then the rest by size."""
    ladder = list(cat.get("ladder") or [])
    models = cat.get("models") or {}
    order = ladder + sorted((k for k in models if k not in ladder),
                            key=lambda k: (models[k].get("role") != "chat",
                                           int(models[k]["size_mb"])))
    out = []
    for mid in order:
        m = models[mid]
        v = licence_verdict(m)
        lic = m.get("licence") or {}
        out.append({
            "id": mid, "role": m.get("role", "chat"), "size_mb": int(m["size_mb"]),
            "purpose": m.get("purpose", ""), "runtime": m.get("runtime", ""),
            "floor_mb": floor_mb(cat, m), "fits": fits(cat, m, budget_mb),
            "licence": lic.get("name") or "none recorded",
            "allowed": v.allowed, "reason": v.reason,
            "on_ladder": mid in ladder, "sha256": bool(m.get("sha256")),
        })
    return out


def beyond_ladder_choices(cat: Dict[str, Any], budget_mb: int,
                          cpu_only: bool = False) -> List[Dict[str, Any]]:
    """Models ABOVE the ladder's top rung that this machine could also run, best first.

    Additive by construction: ``recommend`` and ``candidates`` never read this list, so
    every budget the ladder covers keeps its pick. An entry is offered only when

    * the budget is at or past the top ladder rung's floor (it is ABOVE the ladder),
    * the machine is a GPU (a CPU is capped at ``CPU_RECOMMEND_MAX_MB``, see recommend),
    * its measured serving used ONE machine (the probe sizes one machine, so a
      multi-machine model never "fits" a budget it was not measured against),
    * the licence gate permits it, and its weights fit ``budget_mb`` with headroom.

    Args:
        cat: The loaded catalogue.
        budget_mb: One machine's memory budget (VRAM, or unified memory).
        cpu_only: The budget is plain RAM.

    Returns:
        One dict per offer: id, name, size_mb, quant, floor_mb, machines, score (None
        when we never measured it), item_set, served_on, evidence. Ranked by measured
        score when all scored offers share one item set; unscored ones last.
    """
    models = cat.get("models") or {}
    ladder = list(cat.get("ladder") or [])
    if cpu_only or not ladder or ladder[-1] not in models:
        return []
    if budget_mb < floor_mb(cat, models[ladder[-1]]):
        return []
    out: List[Dict[str, Any]] = []
    for e in cat.get("beyond_ladder") or []:
        mid = str(e.get("id") or "")
        m = models.get(mid)
        if not m or mid in ladder or m.get("role", "chat") != "chat":
            continue
        if int(e.get("machines") or 0) != 1:
            continue
        if not licence_verdict(m).allowed or not fits(cat, m, budget_mb):
            continue
        bench = m.get("bench") if isinstance(m.get("bench"), dict) else {}
        out.append({
            "id": mid, "name": str(e.get("name") or mid), "size_mb": int(m["size_mb"]),
            "quant": str(m.get("quant") or ""), "floor_mb": floor_mb(cat, m),
            "machines": 1, "score": bench_score(m),
            "item_set": bench.get("item_set") if bench_score(m) is not None else None,
            "served_on": str(e.get("served_on") or ""),
            "evidence": list(e.get("evidence") or []),
        })
    sets = {o["item_set"] for o in out if o["score"] is not None}
    if len(sets) <= 1:
        out.sort(key=lambda o: (o["score"] is not None, o["score"] or 0.0), reverse=True)
    return out


def _free_disk_mb(path: Optional[Path] = None) -> int:
    import shutil

    target = path or Path.home()
    try:
        while not target.exists() and target.parent != target:
            target = target.parent
        return int(shutil.disk_usage(target).free // (1024 * 1024))
    except OSError:
        return 0


def classify_fit(
    cat: Dict[str, Any],
    model: Dict[str, Any],
    *,
    vram_mb: int = 0,
    ram_mb: int = 0,
    free_disk_mb: int = 0,
    cpu_only: bool = False,
) -> Dict[str, Any]:
    """3-tier cartridge fit check: VRAM, system RAM, and free disk."""
    size_mb = int(model.get("size_mb") or 0)
    min_vram = int(model.get("min_vram_mb") or 0)
    min_ram = int(model.get("min_ram_mb") or max(size_mb * 2, int(cat.get("min_budget_mb") or 0)))
    min_disk = int(model.get("min_disk_mb") or int(size_mb * 1.25))
    runtime = str(model.get("runtime") or "llama.cpp")
    verdict = licence_verdict(model)

    if free_disk_mb > 0 and min_disk > 0 and free_disk_mb < min_disk:
        fit, mode = "disk_full", "none"
        reason = f"needs {min_disk} MB free disk (have {free_disk_mb} MB)"
    elif not cpu_only and vram_mb > 0 and min_vram > 0:
        if vram_mb >= int(min_vram * 1.15) and (ram_mb == 0 or ram_mb >= min_ram):
            fit, mode = "perfect", "gpu"
            reason = f"fits {vram_mb} MiB VRAM with headroom (needs {min_vram} MiB)"
        elif vram_mb >= min_vram and (ram_mb == 0 or ram_mb >= min_ram):
            fit, mode = "tight", "gpu"
            reason = f"fits {vram_mb} MiB VRAM tightly (needs {min_vram} MiB)"
        elif runtime != "awzeal-qwen4-v2" and ram_mb >= min_ram and size_mb <= 6500:
            fit, mode = "cpu_only", "cpu"
            reason = f"exceeds {vram_mb} MiB VRAM; runs on {ram_mb} MiB system RAM"
        else:
            fit, mode = "too_large", "none"
            reason = f"needs {min_vram} MiB VRAM (have {vram_mb} MiB)"
    elif not cpu_only and vram_mb > 0 and min_vram == 0:
        fl = floor_mb(cat, model)
        if vram_mb >= fl:
            fit, mode = "perfect", "gpu"
            reason = f"fits {vram_mb} MiB VRAM (floor {fl} MiB)"
        elif ram_mb >= fl and size_mb <= CPU_RECOMMEND_MAX_MB:
            fit, mode = "cpu_only", "cpu"
            reason = f"fits {ram_mb} MiB system RAM (CPU mode)"
        else:
            fit, mode = "too_large", "none"
            reason = f"needs {fl} MiB memory (have {vram_mb} MiB)"
    else:
        if runtime == "awzeal-qwen4-v2":
            fit, mode = "too_large", "none"
            reason = f"requires NVIDIA GPU ({min_vram} MiB VRAM)"
        elif ram_mb >= min_ram and size_mb <= 6500:
            fit, mode = "cpu_only", "cpu"
            reason = f"runs on CPU with {ram_mb} MiB RAM (needs {min_ram} MiB)"
        else:
            fit, mode = "too_large", "none"
            reason = f"needs {min_ram} MiB RAM (have {ram_mb} MiB)"

    return {
        "id": str(model.get("id") or ""),
        "role": str(model.get("role") or "chat"),
        "roles": list(model.get("roles") or []),
        "runtime": runtime,
        "quant": str(model.get("quant") or ""),
        "size_mb": size_mb,
        "min_vram_mb": min_vram,
        "min_ram_mb": min_ram,
        "min_disk_mb": min_disk,
        "supports_tools": bool(model.get("supports_tools", False)),
        "supports_vision": bool(model.get("supports_vision", False)),
        "supports_thinking": bool(model.get("supports_thinking", False)),
        "fit": fit,
        "mode": mode,
        "reason": reason,
        "allowed": verdict.allowed,
        "licence_reason": verdict.reason,
        "purpose": str(model.get("purpose") or ""),
        "ple_attachment": model.get("ple_attachment"),
        "vision_attachment": model.get("vision_attachment"),
        "drafter_attachment": model.get("drafter_attachment"),
    }


def fit_matrix(
    cat: Dict[str, Any],
    *,
    vram_mb: int = 0,
    ram_mb: int = 0,
    free_disk_mb: Optional[int] = None,
    preset: str = "flagship",
    cpu_only: bool = False,
) -> Dict[str, Any]:
    """Compute 3-tier fit classifications and preset recommendations for all models."""
    disk_mb = _free_disk_mb() if free_disk_mb is None else int(free_disk_mb)
    models = cat.get("models") or {}
    classified: Dict[str, Dict[str, Any]] = {}
    for mid, m in sorted(models.items()):
        if m.get("role", "chat") != "chat":
            continue
        classified[mid] = classify_fit(
            cat, m, vram_mb=vram_mb, ram_mb=ram_mb, free_disk_mb=disk_mb, cpu_only=cpu_only
        )

    presets_out: Dict[str, Dict[str, Any]] = {}
    for pid, pcfg in (cat.get("presets") or {}).items():
        if not isinstance(pcfg, dict):
            continue
        order = [str(x) for x in (pcfg.get("order") or []) if str(x) in classified]
        pick = None
        for mid in order:
            row = classified[mid]
            if row["allowed"] and row["fit"] in ("perfect", "tight", "cpu_only"):
                pick = mid
                break
        presets_out[str(pid)] = {
            "id": str(pid),
            "label": str(pcfg.get("label") or pid),
            "blurb": str(pcfg.get("blurb") or ""),
            "recommended": pick,
            "order": order,
            "default_companions": list(pcfg.get("default_companions") or []),
        }

    chosen = (presets_out.get(preset) or {}).get("recommended")
    if not chosen:
        budget = ram_mb if (cpu_only or vram_mb <= 0) else vram_mb
        chosen = recommend(cat, budget, cpu_only=cpu_only)

    return {
        "preset": preset,
        "recommended": chosen,
        "presets": presets_out,
        "models": list(classified.values()),
    }
