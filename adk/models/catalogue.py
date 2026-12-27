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

import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

CATALOGUE_PATH = Path(__file__).resolve().parent.parent / "data" / "models_catalogue.json"
DEFAULT_KV_QUANT = "fp16"
DEFAULT_AITHER_CTX = 131072
SUPPORTED_KV_QUANTS = ("tq2", "tq3", "k16v3", "fp16")
_KV_RATIO = {"tq2": 0.125, "tq3": 0.2, "k16v3": 0.35, "fp16": 1.0}
_COMPANION_MARKERS = (
    "mmproj-",
    "-mmproj",
    ".mmproj",
    ".audioproj",
    ".mtp",
    "-lora",
    ".lora",
    "molora",
    "-router",
    "-delta",
    "imatrix",
    "whisper-",
)


def default_model_dirs() -> List[Path]:
    """Local model directories searched by auto-discovery (evaluated dynamically)."""
    env_dirs = os.environ.get("AITHER_MODEL_DIRS", "").strip()
    candidates: List[Path] = []
    if env_dirs:
        for raw in env_dirs.split(os.pathsep):
            if raw.strip():
                candidates.append(Path(raw.strip()).expanduser())
    home = Path.home()
    candidates.extend([
        home / ".local" / "share" / "awnix" / "models",
        home / ".aither" / "models",
        Path("/models"),
        home / ".aitherium" / "bonsai" / "models",
    ])
    out: List[Path] = []
    seen = set()
    for d in candidates:
        key = str(d)
        if key not in seen:
            seen.add(key)
            out.append(d)
    return out


def infer_family(model_id: str, model: Optional[Dict[str, Any]] = None) -> str:
    """Return canonical Aither model family name for a catalog ID or filename."""
    if model and model.get("family"):
        return str(model["family"])
    low = (model_id or "").lower()
    if low.startswith("aitherbits"):
        return "AitherBits"
    if low.startswith("aithercore"):
        return "AitherCore"
    if low.startswith("aitherzeal") or "orchestrator" in low:
        return "AitherZeal"
    if low.startswith("aithergale"):
        return "AitherGale"
    if low.startswith("aitherapex"):
        return "AitherApex"
    if low.startswith("bonsai"):
        return "Bonsai"
    return "Other"


def _is_companion_gguf(path: Path) -> bool:
    """Return True if *path* is an auxiliary LoRA/mmproj/MTP/audio companion, not a base model."""
    name = path.name.lower()
    if name == "current.gguf":
        return True
    return any(marker in name for marker in _COMPANION_MARKERS)


def resolve_model(cat: Dict[str, Any], name: str) -> Optional[Dict[str, Any]]:
    """Resolve a catalog ID, alias, or GGUF filename to its catalog entry."""
    models = cat.get("models") or {}
    if name in models:
        return models[name]
    low = name.strip().lower()
    for mid, m in models.items():
        if mid.lower() == low:
            return m
        fname = str(m.get("file") or "").lower()
        if fname and (fname == low or Path(fname).stem.lower() == low):
            return m
        for alias in (m.get("aliases") or []):
            al = str(alias).strip().lower()
            if al == low or Path(al).stem.lower() == low:
                return m
    return None


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def discover_local_ggufs(
    cat: Optional[Dict[str, Any]] = None,
    dirs: Optional[Iterable[Path]] = None,
    *,
    verify_sha256: bool = False,
) -> List[Dict[str, Any]]:
    """Discover local ``.gguf`` weights on disk and match them to catalog entries."""
    models = (cat or {}).get("models") or {}
    by_filename: Dict[str, str] = {}
    by_sha: Dict[str, str] = {}
    for mid, m in models.items():
        fname = str(m.get("file") or "").strip().lower()
        if fname:
            by_filename[fname] = mid
        for alias in (m.get("aliases") or []):
            al = str(alias).strip().lower()
            if al.endswith(".gguf"):
                by_filename[al] = mid
        sha = str(m.get("sha256") or "").strip().lower()
        if sha:
            by_sha[sha] = mid

    search_dirs = [
        Path(d).expanduser()
        for d in (dirs if dirs is not None else default_model_dirs())
    ]
    found: List[Dict[str, Any]] = []
    seen_real: set[str] = set()
    for d in search_dirs:
        if not d.is_dir():
            continue
        try:
            entries = sorted(d.rglob("*.gguf"))
        except OSError:
            continue
        for p in entries:
            if _is_companion_gguf(p):
                continue
            try:
                if not p.is_file():
                    continue
                real = str(p.resolve())
                size_bytes = int(p.stat().st_size)
            except OSError:
                continue
            if real in seen_real:
                continue
            seen_real.add(real)
            mid = by_filename.get(p.name.lower())
            digest = ""
            if verify_sha256 or (mid is None and by_sha and size_bytes > 0 and verify_sha256):
                digest = _sha256_file(p)
                if mid is None:
                    mid = by_sha.get(digest.lower())
            m = models.get(mid) if mid else None
            found.append({
                "path": str(p),
                "file": p.name,
                "filename": p.name,
                "dir": str(d),
                "size_bytes": size_bytes,
                "size_mb": round(size_bytes / (1024 * 1024), 1),
                "catalog_id": mid,
                "model_id": mid,
                "family": infer_family(mid or p.stem, m),
                "recognized": mid is not None,
                "matched": mid is not None,
                "kv_quant": str((m or {}).get("kv_quant") or DEFAULT_KV_QUANT),
                "max_ctx": int((m or {}).get("max_ctx") or DEFAULT_AITHER_CTX),
                "sha256": digest or None,
            })
    found.sort(key=lambda r: (not r["matched"], r["family"], r["filename"].lower()))
    return found


def kv_cache_mb(
    ctx_tokens: int,
    *,
    kv_quant: str = DEFAULT_KV_QUANT,
    size_mb: int = 4000,
) -> int:
    """Estimate KV cache RAM/VRAM in MiB; ``tq2`` achieves ~8x reduction vs FP16."""
    ratio = _KV_RATIO.get((kv_quant or DEFAULT_KV_QUANT).lower(), 0.125)
    # Approximate FP16 KV per 1k tokens scaled gently by model size class (~64-160 MiB/1k FP16).
    fp16_per_1k = 64.0 if size_mb <= 5000 else (96.0 if size_mb <= 16000 else 128.0)
    return max(32, int(round((max(1, ctx_tokens) / 1024.0) * fp16_per_1k * ratio)))


def effective_max_ctx(
    model: Dict[str, Any],
    *,
    kv_quant: str = DEFAULT_KV_QUANT,
) -> int:
    """Default context window unlocked by *kv_quant* (131072+ under ``tq2``)."""
    rec = int(model.get("recommended_ctx") or model.get("max_ctx") or DEFAULT_AITHER_CTX)
    q = (kv_quant or DEFAULT_KV_QUANT).lower()
    if q == "tq2":
        return max(DEFAULT_AITHER_CTX, rec)
    if q == "fp16":
        return min(32768, rec)
    return min(65536, rec)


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


#: Runtimes listed in the catalogue whose engine is not shipped/bundled with awdk.
#: Models requiring one are excluded from ``fits()``, ``recommend()``, and default
#: ``adk models fit`` unless the runtime binary is actually installed on the machine.
UNSHIPPED_RUNTIMES = frozenset({"awzeal-superintelligence"})


def runtime_available(model: Dict[str, Any]) -> bool:
    """True when the runtime required by ``model`` is shipped or installed locally (G11)."""
    import shutil

    rt = str(model.get("runtime") or "").strip().lower()
    if not rt or rt not in UNSHIPPED_RUNTIMES:
        return True
    env_override = os.environ.get("AITHER_SUPERINTELLIGENCE_BIN", "").strip()
    if env_override and Path(env_override).expanduser().is_file():
        return True
    if shutil.which(rt):
        return True
    home = Path.home()
    for cand in (home / ".aither" / "bin" / rt, home / ".local" / "bin" / rt):
        if cand.is_file():
            return True
    return False


def is_deprecated(model: Dict[str, Any]) -> bool:
    """True when a model is deprecated/experimental and should be hidden unless ``--all``."""
    return bool(model.get("deprecated", False) or model.get("experimental", False))


def is_gpu_only(model: Dict[str, Any]) -> bool:
    """True when a model requires a CUDA/GPU runtime and cannot load on CPU-only hosts."""
    return bool(
        model.get("gpu_only", False)
        or model.get("requires_cuda", False)
        or str(model.get("runtime") or "") == "awzeal-qwen4-v2"
    )


def is_pullable(model: Dict[str, Any]) -> bool:
    """True when this model is permitted by licence AND has a public download URL."""
    return (
        licence_verdict(model).allowed
        and not bool(model.get("local_only", False))
        and bool(model.get("urls"))
    )


def floor_mb(
    cat: Dict[str, Any],
    model: Dict[str, Any],
    *,
    cpu_only: bool = False,
) -> int:
    """The memory budget (VRAM on GPU, or RAM on CPU) this model actually needs.

    Prefers measured runtime requirements (``min_vram_mb`` on GPU, ``min_ram_mb`` on CPU)
    which account for ``tq2`` KV budgets and split-body / RAM-PLE offloading, falling back
    to ``size_mb * headroom_divisor`` only for entries without measured bounds.
    """
    min_budget = int(cat.get("min_budget_mb") or 0)
    role = str(model.get("role") or "chat")
    if cpu_only:
        min_ram = int(model.get("min_ram_mb") or 0)
        if min_ram > 0:
            return max(min_ram, min_budget) if role == "chat" else min_ram
    else:
        min_vram = int(model.get("min_vram_mb") or 0)
        if min_vram > 0:
            return max(min_vram, min_budget) if role == "chat" else min_vram
    divisor = int(cat.get("headroom_divisor") or 0) or 2
    return max(int(model["size_mb"]) * divisor, min_budget)


def fits(
    cat: Dict[str, Any],
    model: Dict[str, Any],
    budget_mb: int,
    *,
    cpu_only: bool = False,
    ram_mb: int = 0,
) -> bool:
    """Do this model's weights and runtime footprint fit ``budget_mb``?"""
    if budget_mb <= 0:
        return False
    if not runtime_available(model):
        return False
    gpu_only = is_gpu_only(model)
    if cpu_only:
        if gpu_only:
            return False
        return budget_mb >= floor_mb(cat, model, cpu_only=True)
    vram_floor = floor_mb(cat, model, cpu_only=False)
    if budget_mb >= vram_floor:
        min_ram = int(model.get("min_ram_mb") or 0)
        if ram_mb > 0 and min_ram > 0 and ram_mb < min_ram:
            return False
        return True
    if ram_mb > 0 and not gpu_only:
        size_mb = int(model.get("size_mb") or 0)
        ram_floor = floor_mb(cat, model, cpu_only=True)
        if size_mb <= 6500 and ram_mb >= ram_floor:
            return True
    return False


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
        if is_deprecated(m):
            continue
        if not runtime_available(m):
            continue
        if not licence_verdict(m).allowed or not fits(cat, m, budget_mb, cpu_only=cpu_only):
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


_AITHER_FAMILY_ORDER = {
    "AitherBits": 0,
    "AitherCore": 1,
    "AitherZeal": 2,
    "AitherGale": 3,
    "AitherApex": 4,
}


def local_paths_by_id(
    cat: Dict[str, Any],
    local_ggufs: Optional[List[Dict[str, Any]]] = None,
    *,
    dirs: Optional[Iterable[Path]] = None,
) -> Dict[str, str]:
    """Map catalog model_id -> on-disk path, preferring exact canonical filename over aliases."""
    ggufs = discover_local_ggufs(cat, dirs=dirs) if local_ggufs is None else local_ggufs
    models = cat.get("models") or {}
    out: Dict[str, str] = {}
    exact: set[str] = set()
    for g in ggufs:
        mid = g.get("model_id")
        if not mid:
            continue
        mid_s = str(mid)
        m = models.get(mid_s) or {}
        want_file = str(m.get("file") or "").lower()
        got_file = str(g.get("filename") or "").lower()
        is_exact = bool(want_file and got_file == want_file)
        if mid_s not in out or (is_exact and mid_s not in exact):
            out[mid_s] = str(g["path"])
            if is_exact:
                exact.add(mid_s)
    return out


def rows(
    cat: Dict[str, Any],
    budget_mb: int,
    *,
    dirs: Optional[Iterable[Path]] = None,
    cpu_only: bool = False,
    ram_mb: int = 0,
    include_refused: bool = True,
    include_local_only: bool = True,
    include_deprecated: bool = True,
) -> List[Dict[str, Any]]:
    """Every model as a display row (Aither 5-family first, then ladder/other, then non-chat)."""
    ladder = list(cat.get("ladder") or [])
    models = cat.get("models") or {}
    local_by_id = local_paths_by_id(cat, dirs=dirs)

    def _sort_key(mid: str) -> Tuple[int, int, int, int, str]:
        m = models[mid]
        role = str(m.get("role") or "chat")
        fam = infer_family(mid, m)
        is_non_chat = 1 if role != "chat" else 0
        if fam in _AITHER_FAMILY_ORDER:
            group = 0
            sub = _AITHER_FAMILY_ORDER[fam]
        elif mid in ladder:
            group = 1
            sub = ladder.index(mid)
        else:
            group = 2
            sub = 0
        return (is_non_chat, group, sub, int(m["size_mb"]), mid)

    order = sorted(models, key=_sort_key)
    out = []
    for mid in order:
        m = models[mid]
        v = licence_verdict(m)
        local_path = local_by_id.get(mid)
        on_disk = local_path is not None
        local_only = bool(m.get("local_only", False))
        deprecated = is_deprecated(m)
        if not include_refused and not v.allowed:
            continue
        if not include_local_only and local_only and not on_disk:
            continue
        if not include_deprecated and (deprecated or not runtime_available(m)):
            continue
        lic = m.get("licence") or {}
        kvq = str(m.get("kv_quant") or DEFAULT_KV_QUANT)
        fl = floor_mb(cat, m, cpu_only=cpu_only)
        does_fit = fits(cat, m, budget_mb, cpu_only=cpu_only, ram_mb=ram_mb)
        if not does_fit:
            fit_mode = "none"
        elif cpu_only or budget_mb < fl:
            fit_mode = "cpu"
        else:
            fit_mode = "gpu"
        out.append({
            "id": mid, "role": m.get("role", "chat"), "size_mb": int(m["size_mb"]),
            "family": infer_family(mid, m),
            "purpose": m.get("purpose", ""), "summary": m.get("summary", ""),
            "runtime": m.get("runtime", ""),
            "runtime_available": runtime_available(m),
            "floor_mb": fl, "fits": does_fit, "fit_mode": fit_mode,
            "min_vram_mb": int(m.get("min_vram_mb") or 0),
            "min_ram_mb": int(m.get("min_ram_mb") or 0),
            "licence": lic.get("name") or "none recorded",
            "allowed": v.allowed, "reason": v.reason,
            "local_only": local_only, "pullable": is_pullable(m),
            "deprecated": deprecated,
            "experimental": bool(m.get("experimental", False)),
            "gpu_only": is_gpu_only(m),
            "requires_cuda": bool(m.get("requires_cuda", False)),
            "supports_tools": bool(m.get("supports_tools", False)),
            "supports_vision": bool(m.get("supports_vision", False)),
            "cuda_vision": bool(m.get("cuda_vision", False)),
            "cuda_audio": bool(m.get("cuda_audio", False)),
            "on_ladder": mid in ladder, "sha256": bool(m.get("sha256")),
            "kv_quant": kvq,
            "max_ctx": int(m.get("max_ctx") or DEFAULT_AITHER_CTX),
            "recommended_ctx": effective_max_ctx(m, kv_quant=kvq),
            "on_disk": on_disk,
            "local_path": local_path,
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
    on_disk: bool = False,
    local_path: Optional[str] = None,
    kv_quant: str = DEFAULT_KV_QUANT,
) -> Dict[str, Any]:
    """3-tier cartridge fit check: VRAM, system RAM, and free disk."""
    size_mb = int(model.get("size_mb") or 0)
    min_vram = int(model.get("min_vram_mb") or 0)
    min_ram = int(model.get("min_ram_mb") or max(size_mb * 2, int(cat.get("min_budget_mb") or 0)))
    min_disk = int(model.get("min_disk_mb") or int(size_mb * 1.25))
    runtime = str(model.get("runtime") or "llama.cpp")
    rt_ok = runtime_available(model)
    gpu_only = is_gpu_only(model)
    verdict = licence_verdict(model)
    already_on_disk = bool(on_disk or local_path)

    if not rt_ok:
        fit, mode = "no_runtime", "none"
        reason = f"requires {runtime} runtime (not installed/shipped)"
    elif not already_on_disk and free_disk_mb > 0 and min_disk > 0 and free_disk_mb < min_disk:
        fit, mode = "disk_full", "none"
        reason = f"needs {min_disk} MB free disk (have {free_disk_mb} MB)"
    elif not cpu_only and vram_mb > 0 and min_vram > 0:
        if vram_mb >= int(min_vram * 1.15) and (ram_mb == 0 or ram_mb >= min_ram):
            fit, mode = "perfect", "gpu"
            reason = f"fits {vram_mb} MiB VRAM with headroom (needs {min_vram} MiB)"
        elif vram_mb >= min_vram and (ram_mb == 0 or ram_mb >= min_ram):
            fit, mode = "tight", "gpu"
            reason = f"fits {vram_mb} MiB VRAM tightly (needs {min_vram} MiB)"
        elif not gpu_only and ram_mb >= min_ram and size_mb <= 6500:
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
        elif not gpu_only and ram_mb >= fl and size_mb <= CPU_RECOMMEND_MAX_MB:
            fit, mode = "cpu_only", "cpu"
            reason = f"fits {ram_mb} MiB system RAM (CPU mode)"
        else:
            fit, mode = "too_large", "none"
            reason = f"needs {fl} MiB memory (have {vram_mb} MiB)"
    else:
        if gpu_only:
            fit, mode = "too_large", "none"
            reason = f"requires CUDA GPU ({min_vram} MiB VRAM; unsupported on CPU)"
        elif ram_mb >= min_ram and size_mb <= 6500:
            fit, mode = "cpu_only", "cpu"
            reason = f"runs on CPU with {ram_mb} MiB RAM (needs {min_ram} MiB)"
        else:
            fit, mode = "too_large", "none"
            reason = f"needs {min_ram} MiB RAM (have {ram_mb} MiB)"

    mid = str(model.get("id") or "")
    eff_kv = str(model.get("kv_quant") or kv_quant or DEFAULT_KV_QUANT)
    max_ctx = int(model.get("max_ctx") or DEFAULT_AITHER_CTX)
    rec_ctx = effective_max_ctx(model, kv_quant=eff_kv)
    return {
        "id": mid,
        "family": infer_family(mid, model),
        "role": str(model.get("role") or "chat"),
        "roles": list(model.get("roles") or []),
        "runtime": runtime,
        "runtime_available": rt_ok,
        "quant": str(model.get("quant") or ""),
        "size_mb": size_mb,
        "min_vram_mb": min_vram,
        "min_ram_mb": min_ram,
        "min_disk_mb": min_disk,
        "kv_quant": eff_kv,
        "max_ctx": max_ctx,
        "recommended_ctx": rec_ctx,
        "kv_cache_mb_at_ctx": kv_cache_mb(rec_ctx, kv_quant=eff_kv, size_mb=size_mb),
        "on_disk": bool(on_disk or local_path),
        "local_path": local_path,
        "supports_tools": bool(model.get("supports_tools", False)),
        "supports_vision": bool(model.get("supports_vision", False)),
        "supports_thinking": bool(model.get("supports_thinking", False)),
        "cuda_vision": bool(model.get("cuda_vision", False)),
        "cuda_audio": bool(model.get("cuda_audio", False)),
        "deprecated": is_deprecated(model),
        "experimental": bool(model.get("experimental", False)),
        "gpu_only": gpu_only,
        "requires_cuda": bool(model.get("requires_cuda", False)),
        "fit": fit,
        "mode": mode,
        "reason": reason,
        "allowed": verdict.allowed,
        "licence_reason": verdict.reason,
        "local_only": bool(model.get("local_only", False)),
        "pullable": is_pullable(model),
        "purpose": str(model.get("purpose") or ""),
        "summary": str(model.get("summary") or ""),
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
    dirs: Optional[Iterable[Path]] = None,
    kv_quant: str = DEFAULT_KV_QUANT,
) -> Dict[str, Any]:
    """Compute 3-tier fit classifications and preset recommendations for all models."""
    disk_mb = _free_disk_mb() if free_disk_mb is None else int(free_disk_mb)
    models = cat.get("models") or {}
    local_ggufs = discover_local_ggufs(cat, dirs=dirs)
    local_by_id = local_paths_by_id(cat, local_ggufs)
    classified: Dict[str, Dict[str, Any]] = {}
    for mid, m in sorted(models.items()):
        if m.get("role", "chat") != "chat":
            continue
        lpath = local_by_id.get(mid)
        classified[mid] = classify_fit(
            cat, m, vram_mb=vram_mb, ram_mb=ram_mb, free_disk_mb=disk_mb,
            cpu_only=cpu_only, on_disk=lpath is not None, local_path=lpath, kv_quant=kv_quant,
        )

    presets_out: Dict[str, Dict[str, Any]] = {}
    for pid, pcfg in (cat.get("presets") or {}).items():
        if not isinstance(pcfg, dict):
            continue
        order = [str(x) for x in (pcfg.get("order") or []) if str(x) in classified]
        pick = None
        for mid in order:
            row = classified[mid]
            if (
                row["allowed"]
                and not row.get("deprecated")
                and (row["pullable"] or row["on_disk"])
                and row["fit"] in ("perfect", "tight", "cpu_only")
            ):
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
        "kv_quant": kv_quant,
        "presets": presets_out,
        "models": list(classified.values()),
        "local_ggufs": local_ggufs,
    }


# Empirically verified CPU-only priority (tool-capable models first):
# - ~7.5+ GB RAM WITH awzeal-core CPU runtime: bonsai2.5-27b (5.7 GB, Apache-2.0 — outclasses
#   legacy Nemotron Orchestrator at a smaller RAM footprint)
# - ~4.2+ GB RAM WITH awzeal-core CPU runtime: aithercore-8b-mixed (PTQ2_A32 type 145)
# - Without awzeal runtime (standard pip / CPU box): bonsai2-9b / bonsai2-4b (~3 GB RAM) /
#   bonsai2-2b (prism-llama.cpp, natively runnable without hitting `invalid ggml type 145`).
# - Fallbacks (awzeal-only): aitherbits-4b-v3-omni, aithercore-3b-mixed
_CPU_AITHER_PREFERENCE = (
    "bonsai2.5-27b",
    "aithercore-8b-mixed",
    "bonsai2-4b",
    "bonsai2-2b",
    "aitherbits-4b-v3-omni",
    "aithercore-3b-mixed",
)
_CPU_AITHER_MAX_MB = 6000


def awzeal_runtime_available() -> bool:
    """True when an awzeal engine capable of PTQ2_A32 / ggml type 145 is present on this host."""
    import shutil

    override = os.environ.get("AITHER_AWZEAL_AVAILABLE", "").strip().lower()
    if override in ("1", "true", "yes", "on"):
        return True
    if override in ("0", "false", "no", "off"):
        return False
    if Path("/opt/awzeal/awzeal_serve.py").is_file():
        return True
    core_candidates: List[Path] = []
    env_core = os.environ.get("AITHER_AWZEAL_CORE_DIR", "").strip()
    if env_core:
        core_candidates.append(Path(env_core).expanduser())
    home = Path.home()
    core_candidates.extend([home / ".aither" / "awzeal-core", home / "awzeal-core"])
    lib_names = (
        "libawzeal_bonsai.so",
        "libawzeal_bonsai.dylib",
        "libawzeal_bonsai.dll",
        "awzeal_bonsai.dll",
    )
    build_dirs = ("build-win", "build") if os.name == "nt" else ("build", "build-win")
    for base in core_candidates:
        has_serve = (
            (base / "python" / "awzeal_serve.py").is_file()
            or (base / "awzeal_serve.py").is_file()
        )
        has_lib = any(
            (base / bdir / name).is_file()
            for bdir in build_dirs
            for name in lib_names
        )
        if has_serve and has_lib:
            return True
    for binary in ("awzeal-d", "awzeal-server", "awzeal-llama-server"):
        if shutil.which(binary):
            return True
    return False


def cpu_recommendation_summary(
    cat: Dict[str, Any],
    ram_mb: int,
    *,
    dirs: Optional[Iterable[Path]] = None,
    awzeal_available: Optional[bool] = None,
) -> Dict[str, Any]:
    """Single coherent CPU-only recommendation shared by ``recommend`` and ``fit``."""
    pick = (
        recommend_aither(
            cat, ram_mb, cpu_only=True, dirs=dirs, awzeal_available=awzeal_available
        )
        if ram_mb > 0
        else None
    )
    models = cat.get("models") or {}
    m = models.get(pick or "") if pick else None
    runtime_raw = str((m or {}).get("runtime") or "llama.cpp")
    engine = "awzeal-core (CPU)" if runtime_raw.startswith("awzeal") else runtime_raw
    min_ram = floor_mb(cat, m, cpu_only=True) if m else 0
    orch_v18 = models.get("orchestrator-v18-q4")
    orch_floor = (
        floor_mb(cat, orch_v18, cpu_only=True)
        if orch_v18 and is_pullable(orch_v18)
        else 11264
    )
    llamacpp_ok = bool(orch_v18 and is_pullable(orch_v18) and ram_mb >= orch_floor)
    return {
        "recommended": pick,
        "runtime": runtime_raw if pick else None,
        "engine": engine if pick else None,
        "min_ram_mb": min_ram,
        "supports_tools": bool((m or {}).get("supports_tools", False)),
        "next_command": (f"adk models pull {pick} && adk models use {pick}" if pick else None),
        "llamacpp_alternative": "orchestrator-v18-q4" if llamacpp_ok else None,
        "llamacpp_min_ram_mb": orch_floor if llamacpp_ok else None,
        "llamacpp_command": (
            "adk quickstart-local --backend llamacpp" if llamacpp_ok else None
        ),
    }


def _runtime_available_on_cpu(model: Dict[str, Any], *, awzeal_ok: Optional[bool] = None) -> bool:
    """Whether ``model``'s required runtime can actually execute on a CPU-only machine."""
    rt = str(model.get("runtime") or "llama.cpp").strip().lower()
    if rt.startswith("awzeal"):
        return awzeal_runtime_available() if awzeal_ok is None else bool(awzeal_ok)
    return True


def recommend_aither(
    cat: Dict[str, Any],
    budget_mb: int,
    *,
    ram_mb: int = 0,
    cpu_only: bool = False,
    preset: str = "flagship",
    dirs: Optional[Iterable[Path]] = None,
    awzeal_available: Optional[bool] = None,
) -> Optional[str]:
    """Recommend the best pullable, empirically verified model for *budget_mb*."""
    if budget_mb <= 0:
        return None
    if cpu_only:
        models = cat.get("models") or {}
        awzeal_ok = (
            awzeal_runtime_available()
            if awzeal_available is None
            else bool(awzeal_available)
        )
        eligible: List[str] = []
        for mid in _CPU_AITHER_PREFERENCE:
            m = models.get(mid)
            if not m or m.get("role", "chat") != "chat":
                continue
            if is_deprecated(m) or is_gpu_only(m) or not is_pullable(m):
                continue
            if not _runtime_available_on_cpu(m, awzeal_ok=awzeal_ok):
                continue
            size_mb = int(m.get("size_mb") or 0)
            min_ram = int(m.get("min_ram_mb") or floor_mb(cat, m, cpu_only=True))
            if size_mb <= _CPU_AITHER_MAX_MB and budget_mb >= min_ram:
                eligible.append(mid)
        if eligible:
            local_ids = {
                str(g["model_id"])
                for g in discover_local_ggufs(cat, dirs=dirs)
                if g.get("model_id")
            }
            for mid in eligible:
                if mid in local_ids:
                    return mid
            return eligible[0]

    mat = fit_matrix(
        cat,
        vram_mb=0 if cpu_only else budget_mb,
        ram_mb=(ram_mb or budget_mb) if cpu_only else ram_mb,
        preset=preset,
        cpu_only=cpu_only,
        dirs=dirs,
    )
    return mat.get("recommended")


def aither_candidates(
    cat: Dict[str, Any],
    budget_mb: int,
    *,
    ram_mb: int = 0,
    cpu_only: bool = False,
    preset: str = "flagship",
    dirs: Optional[Iterable[Path]] = None,
    awzeal_available: Optional[bool] = None,
) -> List[str]:
    """Return fitting pullable Aither choices best-first (or ladder when no presets)."""
    if budget_mb <= 0:
        return []
    if not cat.get("presets"):
        return candidates(cat, budget_mb, cpu_only=cpu_only)
    models = cat.get("models") or {}
    if cpu_only:
        awzeal_ok = (
            awzeal_runtime_available()
            if awzeal_available is None
            else bool(awzeal_available)
        )
        out: List[str] = []
        for mid in _CPU_AITHER_PREFERENCE:
            m = models.get(mid)
            if (
                m
                and not is_deprecated(m)
                and is_pullable(m)
                and _runtime_available_on_cpu(m, awzeal_ok=awzeal_ok)
                and fits(cat, m, budget_mb, cpu_only=True)
            ):
                out.append(mid)
        for mid in candidates(cat, budget_mb, cpu_only=True):
            if mid not in out and _runtime_available_on_cpu(
                models.get(mid) or {}, awzeal_ok=awzeal_ok
            ):
                out.append(mid)
        return out

    mat = fit_matrix(
        cat,
        vram_mb=budget_mb,
        ram_mb=ram_mb,
        preset=preset,
        cpu_only=False,
        dirs=dirs,
    )
    by_id = {r["id"]: r for r in mat["models"]}
    seen: set[str] = set()
    ordered: List[str] = []
    preset_keys = [preset, "flagship", "engineer", "assistant"]
    for pk in preset_keys:
        pcfg = (cat.get("presets") or {}).get(pk) or {}
        for mid in pcfg.get("order") or []:
            if mid in seen or mid not in by_id:
                continue
            r = by_id[mid]
            if (
                r["allowed"]
                and not r.get("deprecated")
                and r["pullable"]
                and r["fit"] in ("perfect", "tight")
            ):
                seen.add(mid)
                ordered.append(mid)
    for mid in candidates(cat, budget_mb, cpu_only=False):
        if mid not in seen:
            seen.add(mid)
            ordered.append(mid)
    return ordered
