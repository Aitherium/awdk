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


def add_parser(sub: Any) -> None:
    """Register ``models`` on the top-level ``adk`` subparsers."""
    p = sub.add_parser(
        "models",
        help="Browse the model catalogue, check hardware fit, pull verified cartridges, "
             "serve and benchmark them (list | fit | recommend | pull | use | bench)")
    ms = p.add_subparsers(dest="models_command")
    for name, text in (("list", "Every catalogue model, its licence and whether it fits"),
                       ("recommend", "The largest permitted model this machine can run")):
        sp = ms.add_parser(name, help=text)
        sp.add_argument("--budget-mb", type=int, default=0,
                        help="Size against this much memory instead of probing")
        sp.add_argument("--json", action="store_true", help="Machine-readable output")
    fit_p = ms.add_parser("fit", help="3-tier hardware fit matrix (VRAM, RAM, disk) + Brain Presets")
    fit_p.add_argument("--preset", default="flagship",
                       help="Brain Preset to highlight (flagship | assistant | engineer | private)")
    fit_p.add_argument("--budget-mb", type=int, default=0,
                       help="Override detected GPU VRAM / memory budget in MiB")
    fit_p.add_argument("--ram-mb", type=int, default=0,
                       help="Override detected system RAM in MiB")
    fit_p.add_argument("--disk-gb", type=int, default=0,
                       help="Override detected free disk in GiB")
    fit_p.add_argument("--json", action="store_true", help="Machine-readable output")
    bench_p = ms.add_parser("bench", help="Measure live single-agent batch=1 decode tok/s + TTFT")
    bench_p.add_argument("--port", type=int, default=0,
                         help="Loopback server port (auto-probes 8199, 8080, 8126, 8129)")
    bench_p.add_argument("--model", default="", help="Model alias to request (default: auto)")
    bench_p.add_argument("--max-tokens", type=int, default=64, help="Tokens to generate (default: 64)")
    bench_p.add_argument("--json", action="store_true", help="Machine-readable output")
    pull = ms.add_parser("pull", help="Download a model (resumable, size + sha256 checked)")
    pull.add_argument("id", help="Catalogue id (see: adk models list)")
    pull.add_argument("--dir", default="", help="Download directory (default: the Bonsai "
                                                "installer's models directory)")
    pull.add_argument("--with-attachments", action="store_true",
                      help="Also fetch declared cartridge attachments (PLE, vision mmproj, MTP drafter)")
    pull.add_argument("--uncensored", action="store_true",
                      help="Pull from your account's uncensored catalog (needs adk login, "
                           "age verification and the opt-in on your account)")
    use = ms.add_parser("use", help="Serve a pulled model and point adk at it")
    use.add_argument("id", help="Catalogue id (see: adk models list)")
    use.add_argument("--port", type=int, default=0,
                     help="Port to serve on (default: 8080 chat, 8229 embedding)")
    use.add_argument("--dir", default="", help="Where the model was pulled to")
    use.add_argument("--no-start", action="store_true",
                     help="Only point adk at the endpoint; do not (re)start a server")


def _hardware(args: Any) -> probe.Hardware:
    from . import probe

    budget = int(getattr(args, "budget_mb", 0) or 0)
    if budget > 0:
        return probe.Hardware("given", budget, "--budget-mb", 0)
    return probe.detect()


def cmd_list(args: Any, cat: Dict[str, Any]) -> int:
    from . import catalogue

    hw = _hardware(args)
    rows = catalogue.rows(cat, hw.budget_mb)
    if getattr(args, "json", False):
        _say(json.dumps({"hardware": hw.to_dict(), "models": rows}, indent=2))
        return 0
    _say(f"This machine: {hw.describe()}")
    _say("")
    _say(f"{'ID':<19}{'SIZE':>9}  {'NEEDS':>8}  {'FITS':<5}{'ROLE':<10}{'RUNTIME':<17}LICENCE")
    for r in rows:
        status = "ok" if r["allowed"] else "REFUSED"
        _say(f"{r['id']:<19}{_gb(r['size_mb']):>9}  {_gb(r['floor_mb']):>8}  "
             f"{'yes' if r['fits'] else 'no':<5}{r['role']:<10}{r['runtime']:<17}"
             f"{r['licence']} [{status}]")
        _say(f"    {r['purpose'] or '-'}")
        if not r["allowed"]:
            _say(f"    refused: {r['reason']}")
    _say("")
    _say("NEEDS = memory (VRAM, or RAM on CPU) under the catalogue's headroom rule. "
         "REFUSED models cannot be pulled.")
    return 0


def cmd_recommend(args: Any, cat: Dict[str, Any]) -> int:
    from . import catalogue

    hw = _hardware(args)
    pick = catalogue.recommend(cat, hw.budget_mb, cpu_only=hw.kind == "ram")
    skipped = catalogue.refused_rungs(cat, hw.budget_mb)
    also = catalogue.beyond_ladder_choices(cat, hw.budget_mb, cpu_only=hw.kind == "ram")
    if getattr(args, "json", False):
        ranked = catalogue.candidates(cat, hw.budget_mb, cpu_only=hw.kind == "ram")
        _say(json.dumps({"hardware": hw.to_dict(), "recommended": pick,
                         "choices": [{"id": mid, "score": catalogue.bench_score(
                             cat["models"][mid])} for mid in ranked],
                         "fits_but_refused": skipped,
                         "also_fits_beyond_ladder": also}, indent=2))
        return 0 if pick else 1
    _say(f"This machine: {hw.describe()}")
    if pick:
        m = cat["models"][pick]
        _say(f"Recommended: {pick} ({_gb(int(m['size_mb']))}, needs "
             f"{_gb(catalogue.floor_mb(cat, m))}) - {m.get('purpose') or ''}".rstrip(" -"))
        _say(f"  licence: {catalogue.licence_verdict(m).reason}")
        _say(f"  next: adk models pull {pick} && adk models use {pick}")
        ranked = catalogue.candidates(cat, hw.budget_mb, cpu_only=hw.kind == "ram")
        if len(ranked) > 1:
            _say("")
            _say("Your choices on this hardware (best first; any of them works):")
            for mid in ranked:
                mm = cat["models"][mid]
                score = catalogue.bench_score(mm)
                tag = f"score {score:.2f}" if score is not None else "not benchmarked"
                star = "  <- recommended" if mid == pick else ""
                _say(f"  {mid:<14} {_gb(int(mm['size_mb'])):>7}  {tag}{star}")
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
    from . import catalogue

    m = catalogue.get(cat, model_id)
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
    from . import catalogue

    hw = _hardware(args)
    cpu_only = hw.kind == "ram"
    vram_mb = 0 if cpu_only else hw.budget_mb
    ram_mb = int(getattr(args, "ram_mb", 0) or 0) or int(hw.ram_mb or (hw.budget_mb if cpu_only else 0))
    disk_gb = int(getattr(args, "disk_gb", 0) or 0)
    free_disk_mb = disk_gb * 1024 if disk_gb > 0 else None
    preset = str(getattr(args, "preset", "flagship") or "flagship")
    report = catalogue.fit_matrix(
        cat,
        vram_mb=vram_mb,
        ram_mb=ram_mb,
        free_disk_mb=free_disk_mb,
        preset=preset,
        cpu_only=cpu_only,
    )
    report["hardware"] = hw.to_dict()
    if getattr(args, "json", False):
        _say(json.dumps(report, indent=2))
        return 0 if report.get("recommended") else 1
    _say(f"This machine: {hw.describe()}")
    _say("")
    if report.get("presets"):
        _say("Brain Presets:")
        for pid in ("flagship", "assistant", "engineer", "private"):
            p = report["presets"].get(pid)
            if p:
                star = " *" if pid == preset else "  "
                _say(f"{star}{pid:<12} -> {str(p.get('recommended') or 'none'):<30} {p.get('blurb','')}")
        _say("")
    _say(f"{'ID':<30}{'FIT':<10}{'MODE':<5}{'SIZE':>8}{'VRAM':>8}  {'RUNTIME':<16}LICENCE")
    for r in report["models"]:
        lic = "ok" if r["allowed"] else "REFUSED"
        v_str = _gb(r["min_vram_mb"]) if r["min_vram_mb"] else "-"
        _say(f"{r['id']:<30}{r['fit']:<10}{r['mode']:<5}{_gb(r['size_mb']):>8}{v_str:>8}  "
             f"{r['runtime']:<16}[{lic}]")
    if report.get("recommended"):
        rec = report["recommended"]
        _say("")
        _say(f"Recommended ({preset}): {rec}")
        _say(f"  next: adk models pull {rec} --with-attachments && adk models use {rec}")
        return 0
    return 1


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
    model_id = str(getattr(args, "model", "") or serve.CHAT_ALIAS)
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
    _say(f"  Decode TPS: {res['decode_tps']:.2f} tok/s ({res['tokens']} tokens in {res['total_s']:.2f}s)")
    return 0


def cmd_pull(args: Any, cat: Dict[str, Any]) -> int:
    from . import download, serve

    m = _gated(cat, args.id, "pull")
    if m is None:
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
                _say(f"  attachment ready: {apath} ({'sha256 verified' if ahash else 'size verified'})")
            except download.DownloadError as exc:
                _err(f"  warning: failed to pull attachment {aid}: {exc}")
    _say(f"  next: adk models use {args.id}")
    return 0


def cmd_use(args: Any, cat: Dict[str, Any]) -> int:
    from . import serve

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
    gguf = (Path(args.dir) if args.dir else serve.models_dir()) / m["file"]
    size = m.get("size_bytes")
    if not gguf.is_file() or (size and gguf.stat().st_size != size):
        _err(f"adk models use: {gguf} is missing or incomplete; run: adk models pull {args.id}")
        return 1
    if not args.no_start:
        try:
            serve.start(m, gguf, port, say=_say)
        except serve.ServeError as exc:
            _err(f"adk models use: {exc}")
            return 1
    from adk.config import save_saved_config

    cfg = serve.backend_config(m, port)
    save_saved_config(dict(cfg))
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


def run(args: Any) -> int:
    """Dispatch ``adk models ...``. -> process exit code."""
    from . import catalogue

    sub = getattr(args, "models_command", None)
    handlers = {"list": cmd_list, "fit": cmd_fit, "recommend": cmd_recommend,
                "pull": cmd_pull, "use": cmd_use, "bench": cmd_bench}
    if sub not in handlers:
        _say("usage: adk models {list | fit | recommend | pull <id> [--uncensored] | use <id> | bench}")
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
