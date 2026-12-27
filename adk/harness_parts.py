"""adk harness parts -- which parts of the composed harness this machine has.

The Aither World registry (ecosystem.yaml) names ONE umbrella for the kit, the shell
and the bricks an agent works with, and lists the bricks it composes. That block is
carried in the vendored ``adk/data/family.json`` (``harness``), so this command needs
no network and no checkout.

What it does, and all it does: for each composed brick it reports

* ``installed`` with the version -- a pip distribution found by importlib.metadata, or
  an npm-installed command found on PATH that answers ``--version``;
* ``missing`` with the brick's install line;
* ``unknown`` when the install line is neither ``pip install`` nor ``npm i -g`` (a git
  clone, a container build): that cannot be checked from Python, and it is NOT counted
  as installed.

It installs nothing and starts nothing. There is no single install for the umbrella
today; the registry's ``today`` and ``planned`` lines are printed with the table so the
output never reads as more than it is.

Exit 0 when nothing is missing, 1 when a part is missing, 2 when the family index does
not carry the harness block. Stdlib only.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from adk import brick_family

_PIP = re.compile(r"^\s*pip install\s+(\S+)")
_NPM = re.compile(r"^\s*npm (?:i|install)\s+(?:-g\s+)?(\S+)")
_VERSION = re.compile(r"\d+\.\d+(?:\.\d+)?[0-9A-Za-z.+\-]*")

#: Composed umbrella bricks installed by ``adk harness install``.
UMBRELLA_BRICKS: tuple[Dict[str, Any], ...] = (
    {"id": "awdk", "dist": "awdk", "spec": "awdk", "kind": "pip", "pypi_published": True},
    {"id": "awsh-tui", "dist": "awsh-tui", "spec": "awsh-tui", "kind": "uv_tool", "bin": "aither-tui", "pypi_published": True},
    {"id": "openaw-copilot", "dist": "openaw-copilot", "alt_dists": ("opencopilot",), "spec": "openaw-copilot", "kind": "pip", "bin": "opencopilot", "pypi_published": True},
    {"id": "awpredict", "dist": "awpredict", "spec": "awpredict", "kind": "pip", "pypi_published": True},
    {"id": "awm", "dist": "awm", "spec": "awm", "kind": "pip", "pypi_published": True},
    {"id": "awgraph", "dist": "awgraph", "spec": "awgraph", "kind": "pip", "pypi_published": True},
    {"id": "awrepl", "dist": "awrepl", "spec": "awrepl", "kind": "pip", "pypi_published": True},
    {"id": "awrecurse", "dist": "awrecurse", "spec": "awrecurse", "kind": "pip", "pypi_published": True},
    {"id": "awrun", "dist": "awrun", "spec": "awrun", "kind": "pip", "pypi_published": True},
    {"id": "awrise", "dist": "awrise", "spec": "awrise", "kind": "pip", "pypi_published": True},
    {"id": "awgit", "dist": "awgit", "spec": "awgit", "kind": "pip", "pypi_published": True},
    {"id": "awseal", "dist": "awseal", "spec": "awseal", "kind": "pip", "pypi_published": True},
    {"id": "awsettings", "dist": "awsettings", "spec": "awsettings", "kind": "pip", "pypi_published": True},
    {"id": "awpermit", "dist": "awpermit", "spec": "awpermit", "kind": "pip", "bin": "awpermit", "pypi_published": True},
    {"id": "awneuron", "dist": "awneuron", "spec": "awneuron", "kind": "pip", "bin": "awneuron", "pypi_published": True},
    {"id": "awrelay", "dist": "awrelay", "spec": "awrelay", "kind": "pip", "pypi_published": True},
    {"id": "awnode", "dist": "awnode", "spec": "awnode", "kind": "pip", "pypi_published": True},
    {"id": "awrouter", "dist": "awrouter", "spec": "awrouter", "kind": "pip", "pypi_published": True},
    {"id": "awgov", "dist": "awgov", "spec": "awgov", "kind": "pip", "pypi_published": True},
    {"id": "awwall", "dist": "awwall", "spec": "awwall", "kind": "pip", "pypi_published": True},
    {"id": "awflow", "dist": "aitherium-awflow", "alt_dists": ("awflow",), "spec": "aitherium-awflow", "kind": "pip", "pypi_published": True},
    {"id": "awtoll", "dist": "awtoll", "spec": "awtoll", "kind": "pip", "pypi_published": True},
)


class HarnessDataMissingError(RuntimeError):
    """family.json has no usable ``harness`` block."""


def harness(path=None) -> Dict[str, Any]:
    """The umbrella block. Raises rather than inventing a name."""
    doc = brick_family.load(path)
    block = doc.get("harness")
    if not isinstance(block, dict) or not block.get("name") \
            or not isinstance(block.get("composes"), list) or not block["composes"]:
        raise HarnessDataMissingError(
            "the family index carries no `harness` block (name + composes). It is "
            "written by `gen_ecosystem.py --emit` from ecosystem.yaml; this awdk is "
            "older than the umbrella, or the index was edited by hand.")
    return block


def _pip_probe(dist: str) -> Optional[Dict[str, Any]]:
    from importlib import metadata as md
    try:
        d = md.distribution(dist)
    except md.PackageNotFoundError:
        return None
    editable = False
    try:
        raw = d.read_text("direct_url.json")
        if raw:
            editable = bool(json.loads(raw).get("dir_info", {}).get("editable"))
    except (OSError, ValueError):
        editable = False       # no readable direct_url.json: a plain wheel install
    return {"version": d.version, "editable": editable}


def _command_probe(command: str, which=shutil.which, run=subprocess.run
                   ) -> Optional[Dict[str, Any]]:
    """An npm-installed CLI: on PATH, and what ``--version`` prints. A command that is
    on PATH but will not answer is reported installed with version None, never with a
    guessed one."""
    exe = which(command)
    if not exe:
        return None
    version = None
    try:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        res = run([exe, "--version"], capture_output=True, text=True, timeout=15,
                  stdin=subprocess.DEVNULL, creationflags=flags)
        m = _VERSION.search((res.stdout or "") + " " + (res.stderr or ""))
        version = m.group(0) if m else None
    except (OSError, subprocess.SubprocessError, ValueError):
        version = None
    return {"version": version, "editable": False, "path": exe}


def _home() -> Path:
    override = (os.environ.get("AITHER_HOME_OVERRIDE") or "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home()


def _local_bin_path(exe_name: str) -> Path:
    return _home() / ".local" / "bin" / exe_name


def _normalize_dist_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", str(name or "").strip().lower())


def _parse_dist_info(dist_info: Path, target_norm: str) -> Optional[Dict[str, Any]]:
    meta_path = dist_info / "METADATA"
    if not meta_path.is_file():
        return None
    name = ""
    version: Optional[str] = None
    try:
        for line in meta_path.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line.strip():
                break
            if line.startswith("Name:"):
                name = line.split(":", 1)[1].strip()
            elif line.startswith("Version:"):
                version = line.split(":", 1)[1].strip() or None
    except OSError:
        return None
    if _normalize_dist_name(name) != target_norm:
        return None
    editable = False
    try:
        du_path = dist_info / "direct_url.json"
        if du_path.is_file():
            editable = bool(json.loads(du_path.read_text(encoding="utf-8")).get("dir_info", {}).get("editable"))
    except (OSError, ValueError):
        editable = False
    return {"version": version, "editable": editable}


def _uv_tool_probe(dist: str) -> Optional[Dict[str, Any]]:
    """Read dist-info metadata from ``~/.local/share/uv/tools/<dist>`` (zero subprocesses)."""
    target_norm = _normalize_dist_name(dist)
    if not target_norm:
        return None
    tools_root = _home() / ".local" / "share" / "uv" / "tools"
    if not tools_root.is_dir():
        return None
    candidates: List[Path] = []
    for raw in (dist, dist.lower(), dist.replace("_", "-"), dist.replace("-", "_"), target_norm):
        cand = tools_root / raw
        if cand.is_dir() and cand not in candidates:
            candidates.append(cand)
    for tool_dir in candidates:
        for pattern in ("lib*/python*/site-packages/*.dist-info", "Lib/site-packages/*.dist-info"):
            for di in sorted(tool_dir.glob(pattern)):
                parsed = _parse_dist_info(di, target_norm)
                if parsed is not None:
                    bin_sub = "Scripts" if os.name == "nt" else "bin"
                    exe_name = f"{dist}.exe" if os.name == "nt" else dist
                    exe_path = tool_dir / bin_sub / exe_name
                    parsed["path"] = str(exe_path if exe_path.is_file() else tool_dir)
                    return parsed
    return None


def _default_skills_dirs() -> List[Path]:
    """Candidate locations where ``awskills`` or installed skills live on this machine."""
    dirs: List[Path] = []
    env_dir = (os.environ.get("AITHER_AWSKILLS_DIR") or "").strip()
    if env_dir:
        dirs.append(Path(env_dir).expanduser())
    home = _home()
    dirs.extend([
        home / ".aither" / "skills",
        home / ".claude" / "skills",
        home / ".gemini" / "config" / "plugins" / "aitheros" / "skills",
        home / "awskills",
        Path.cwd() / "awskills",
    ])
    try:
        repo_sib = Path(__file__).resolve().parents[2] / "awskills"
        if repo_sib not in dirs:
            dirs.append(repo_sib)
    except IndexError:
        pass
    return dirs


def _count_skills_in_dir(root: Path) -> tuple[int, Optional[str]]:
    """Return ``(skill_count, optional_version)`` for a skills folder or ``awskills`` clone."""
    if not root.is_dir():
        return 0, None
    version: Optional[str] = None
    plugin_json = root / "plugin.json"
    if plugin_json.is_file():
        try:
            meta = json.loads(plugin_json.read_text(encoding="utf-8"))
            if isinstance(meta, dict) and meta.get("version"):
                version = str(meta["version"]).strip()
        except (OSError, ValueError):
            pass
    scan = (root / "skills") if (root / "skills").is_dir() else root
    count = 0
    try:
        for entry in scan.iterdir():
            if entry.name.startswith("."):
                continue
            if entry.is_dir():
                if (entry / "SKILL.md").is_file() or any(entry.glob("*.md")):
                    count += 1
            elif entry.is_file() and entry.suffix.lower() in (".md", ".json"):
                if entry.name.lower() not in ("readme.md", "contributing.md", "license.md", "claude.md", "plugin.json"):
                    count += 1
    except OSError:
        return 0, version
    return count, version


def _skills_probe(search_dirs: Optional[Iterable[Path]] = None) -> Optional[Dict[str, Any]]:
    """Detect installed skills across ~/.aither/skills, ~/.claude/skills, plugin skills, or awskills clone."""
    candidates = list(search_dirs) if search_dirs is not None else _default_skills_dirs()
    for d in candidates:
        count, ver = _count_skills_in_dir(Path(d))
        if count > 0:
            return {
                "version": ver or f"{count} skills",
                "count": count,
                "path": str(d),
                "editable": (Path(d) / "plugin.json").is_file() or (Path(d) / ".git").exists(),
            }
    return None


def probe(brick: Dict[str, Any], pip_probe=_pip_probe,
          command_probe=_command_probe, skills_probe=_skills_probe) -> Dict[str, Any]:
    """One composed brick -> {id, state, version, via, install, note}."""
    bid = str(brick.get("id"))
    install = str(brick.get("install") or "").strip()
    row: Dict[str, Any] = {"id": bid, "state": "unknown", "version": None,
                           "via": None, "install": install or None, "note": None}
    m = _PIP.match(install)
    if m:
        target = m.group(1)
        # `pip install git+https://.../awpermit` has no dist name in the line; the
        # family's convention is that the distribution is named after the brick.
        dist = bid if target.startswith("git+") else re.split(r"[\[<>=!~]", target)[0]
        got = pip_probe(dist)
        row["via"] = "pip"
        if got is not None:
            row["state"] = "installed"
            row["version"] = got.get("version")
            if got.get("editable"):
                row["note"] = "editable (a source checkout)"
            return row

        uv_got = _uv_tool_probe(dist) if pip_probe is _pip_probe else None
        if uv_got is not None:
            row["via"] = "uv-tool"
            row["state"] = "installed"
            row["version"] = uv_got.get("version")
            if uv_got.get("editable"):
                row["note"] = "editable (a source checkout)"
            elif uv_got.get("path"):
                row["note"] = f"uv tool ({uv_got['path']})"
            return row

        # Fall back to CLI / uv-tool executables (matching _is_umbrella_brick_installed).
        cli_got = command_probe(bid)
        if cli_got is None and command_probe is _command_probe:
            exe_name = f"{bid}.exe" if os.name == "nt" else bid
            local_bin = _local_bin_path(exe_name)
            if local_bin.is_file():
                cli_got = {"version": None, "editable": False, "path": str(local_bin)}
        if cli_got is not None:
            row["via"] = "uv-tool"
            row["state"] = "installed"
            row["version"] = cli_got.get("version")
            if cli_got.get("path"):
                row["note"] = f"cli ({cli_got['path']})"
        else:
            row["state"] = "missing"
        return row
    if _NPM.match(install):
        got = command_probe(bid)
        row["via"] = "npm"
        if got is None:
            row["state"] = "missing"
            row["note"] = f"no `{bid}` command on PATH"
        else:
            row["state"] = "installed"
            row["version"] = got.get("version")
            if not got.get("version"):
                row["note"] = f"`{bid}` is on PATH but `--version` gave no version"
        return row
    if bid == "awskills":
        got = skills_probe()
        row["via"] = "skills-dir"
        if got is None:
            row["state"] = "missing"
            row["note"] = "no skills found in ~/.aither/skills, ~/.claude/skills, or awskills clone"
        else:
            row["state"] = "installed"
            row["version"] = got.get("version")
            row["note"] = f"{got.get('count', 0)} skill(s) in {got.get('path')}"
        return row
    is_unpublished_source = (
        bid == "awpatch"
        or "not on pypi" in install.lower()
        or str(brick.get("status") or "").strip().lower() == "unpublished"
    )
    if is_unpublished_source:
        got = pip_probe(bid)
        if got is not None:
            row["via"] = "pip"
            row["state"] = "installed"
            row["version"] = got.get("version")
            if got.get("editable"):
                row["note"] = "editable (a source checkout)"
            return row
        uv_got = _uv_tool_probe(bid) if pip_probe is _pip_probe else None
        if uv_got is not None:
            row["via"] = "uv-tool"
            row["state"] = "installed"
            row["version"] = uv_got.get("version")
            if uv_got.get("path"):
                row["note"] = f"uv tool ({uv_got['path']})"
            return row
        cmds = (bid, "awzeal-microsec", "awnix-microsec-verify") if bid == "awpatch" else (bid,)
        for cmd in cmds:
            cli_got = command_probe(cmd)
            if cli_got is None and command_probe is _command_probe:
                exe_name = f"{cmd}.exe" if os.name == "nt" else cmd
                local_bin = _local_bin_path(exe_name)
                if local_bin.is_file():
                    cli_got = {"version": None, "editable": False, "path": str(local_bin)}
            if cli_got is not None:
                row["via"] = "uv-tool"
                row["state"] = "installed"
                row["version"] = cli_got.get("version")
                if cli_got.get("path"):
                    row["note"] = f"cli ({cli_got['path']})"
                return row
        row["state"] = "unknown"
        row["install"] = None
        row["note"] = "not on PyPI yet (optional source brick; install from AitherOS monorepo)"
        return row
    row["note"] = "not a pip or npm install; cannot be checked from here"
    return row


def report(path=None, pip_probe=_pip_probe, command_probe=_command_probe,
           skills_probe=_skills_probe) -> Dict[str, Any]:
    block = harness(path)
    by_id = brick_family.by_id(path)
    parts: List[Dict[str, Any]] = []
    for bid in block["composes"]:
        brick = by_id.get(bid)
        if brick is None:
            parts.append({"id": bid, "state": "unknown", "version": None, "via": None,
                          "install": None,
                          "note": "named by the harness block but absent from the family"})
            continue
        parts.append(probe(brick, pip_probe, command_probe, skills_probe))
    counts = {s: sum(1 for p in parts if p["state"] == s)
              for s in ("installed", "missing", "unknown")}
    return {"name": block["name"], "tagline": block.get("tagline"),
            "status": block.get("status"), "today": block.get("today"),
            "planned": block.get("planned"), "parts": parts, "counts": counts}


def render(rep: Dict[str, Any]) -> str:
    out = [f"{rep['name']} -- {rep.get('tagline') or ''} (status: {rep.get('status')})",
           ""]
    wid = max([len("PART")] + [len(p["id"]) for p in rep["parts"]])
    out.append(f"{'PART'.ljust(wid)}  {'STATE'.ljust(9)}  {'VERSION'.ljust(12)}  DETAIL")
    for p in rep["parts"]:
        detail = ""
        if p["state"] != "installed" and p.get("install"):
            detail = p["install"]
        if p.get("note"):
            detail = f"{detail}  ({p['note']})" if detail else p["note"]
        out.append(f"{p['id'].ljust(wid)}  {p['state'].ljust(9)}  "
                   f"{str(p.get('version') or '-').ljust(12)}  {detail}".rstrip())
    c = rep["counts"]
    out += ["",
            f"{c['installed']} of {len(rep['parts'])} installed, {c['missing']} missing, "
            f"{c['unknown']} not checkable from here.",
            "",
            f"Today: {rep.get('today')}",
            f"Planned, not built: {rep.get('planned')}"]
    return "\n".join(out)


def _is_umbrella_brick_installed(
    spec: Dict[str, Any],
    *,
    pip_probe=_pip_probe,
    command_probe=_command_probe,
) -> Optional[Dict[str, Any]]:
    for dist_name in (spec["dist"], *spec.get("alt_dists", ())):
        got = pip_probe(dist_name)
        if got is not None:
            return got
        if pip_probe is _pip_probe:
            uv_got = _uv_tool_probe(dist_name)
            if uv_got is not None:
                return uv_got
    bin_name = spec.get("bin")
    if bin_name:
        got = command_probe(bin_name)
        if got is not None:
            return got
        if command_probe is _command_probe:
            exe_name = f"{bin_name}.exe" if os.name == "nt" else bin_name
            local_bin = _local_bin_path(exe_name)
            if local_bin.is_file():
                return {"version": None, "editable": False, "path": str(local_bin)}
    return None


def plan_install(
    *,
    only: Optional[Iterable[str]] = None,
    upgrade: bool = False,
    include_unpublished: bool = False,
    installer: str = "auto",
    pip_probe=_pip_probe,
    command_probe=_command_probe,
    which=shutil.which,
    python: Optional[str] = None,
) -> Dict[str, Any]:
    """Build the install plan for missing umbrella bricks (``uv tool`` / ``uv pip`` / ``pip``)."""
    py = python or sys.executable
    uv_bin = which("uv") if installer in ("auto", "uv") else None
    eff_installer = "uv" if uv_bin else "pip"
    wanted = {s.strip().lower() for s in (only or []) if str(s).strip()}
    items: List[Dict[str, Any]] = []
    to_install: List[Dict[str, Any]] = []
    already_installed: List[Dict[str, Any]] = []
    skipped_unpublished: List[Dict[str, Any]] = []

    for spec in UMBRELLA_BRICKS:
        bid = spec["id"]
        if wanted and bid.lower() not in wanted:
            continue
        if spec.get("pypi_published", True) is False and not include_unpublished:
            row = {
                "id": bid,
                "action": "skip_unpublished",
                "state": "unpublished",
                "version": None,
                "argv": None,
                "note": "not published on PyPI yet; install from AitherOS monorepo",
            }
            items.append(row)
            skipped_unpublished.append(row)
            continue
        existing = _is_umbrella_brick_installed(spec, pip_probe=pip_probe, command_probe=command_probe)
        if existing is not None and not upgrade:
            row = {
                "id": bid,
                "action": "skip",
                "state": "installed",
                "version": existing.get("version"),
                "argv": None,
            }
            items.append(row)
            already_installed.append(row)
            continue

        pkg_spec = spec["spec"]
        if spec.get("kind") == "uv_tool" and uv_bin:
            argv = [uv_bin, "tool", "install"]
            if upgrade:
                argv.append("--upgrade")
            argv.append(pkg_spec)
        elif uv_bin:
            argv = [uv_bin, "pip", "install", "--python", py]
            if upgrade:
                argv.append("--upgrade")
            argv.append(pkg_spec)
        else:
            argv = [py, "-m", "pip", "install"]
            if upgrade:
                argv.append("--upgrade")
            argv.append(pkg_spec)

        row = {
            "id": bid,
            "action": "upgrade" if existing is not None else "install",
            "state": "installed" if existing is not None else "missing",
            "version": existing.get("version") if existing is not None else None,
            "spec": pkg_spec,
            "argv": argv,
        }
        items.append(row)
        to_install.append(row)

    return {
        "installer": eff_installer,
        "uv_available": bool(uv_bin),
        "items": items,
        "to_install": to_install,
        "already_installed": already_installed,
        "skipped_unpublished": skipped_unpublished,
    }


def install_parts(
    *,
    only: Optional[Iterable[str]] = None,
    upgrade: bool = False,
    dry_run: bool = False,
    installer: str = "auto",
    pip_probe=_pip_probe,
    command_probe=_command_probe,
    which=shutil.which,
    run=subprocess.run,
    python: Optional[str] = None,
) -> Dict[str, Any]:
    """Install all missing composed umbrella bricks via ``uv tool`` / ``uv pip`` / ``pip``."""
    plan = plan_install(
        only=only,
        upgrade=upgrade,
        installer=installer,
        pip_probe=pip_probe,
        command_probe=command_probe,
        which=which,
        python=python,
    )
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "installer": plan["installer"],
            "installed": [],
            "skipped": [r["id"] for r in plan["already_installed"]],
            "failed": [],
            "plan": plan["to_install"],
        }

    py = python or sys.executable
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    installed: List[Dict[str, Any]] = []
    failed: List[Dict[str, Any]] = []

    for row in plan["to_install"]:
        argv = list(row["argv"])
        try:
            proc = run(
                argv,
                capture_output=True,
                text=True,
                timeout=300,
                stdin=subprocess.DEVNULL,
                creationflags=flags,
            )
            rc = int(getattr(proc, "returncode", 1))
            detail = ((getattr(proc, "stderr", "") or "") + "\n" + (getattr(proc, "stdout", "") or "")).strip()
        except (OSError, subprocess.SubprocessError) as exc:
            rc = 1
            detail = str(exc)

        # Fallback: if `uv pip install` failed, retry with `python -m pip install`.
        if rc != 0 and len(argv) >= 2 and Path(argv[0]).stem.lower() == "uv" and argv[1] == "pip":
            fb_argv = [py, "-m", "pip", "install", *(("--upgrade",) if upgrade else ()), row["spec"]]
            try:
                proc2 = run(
                    fb_argv,
                    capture_output=True,
                    text=True,
                    timeout=300,
                    stdin=subprocess.DEVNULL,
                    creationflags=flags,
                )
                rc = int(getattr(proc2, "returncode", 1))
                if rc == 0:
                    argv = fb_argv
                    detail = (getattr(proc2, "stdout", "") or "").strip()
            except (OSError, subprocess.SubprocessError):
                pass

        if rc == 0:
            installed.append({"id": row["id"], "argv": argv, "action": row["action"]})
        else:
            failed.append({
                "id": row["id"],
                "argv": argv,
                "returncode": rc,
                "error": detail[-400:] if detail else f"exit code {rc}",
            })

    return {
        "ok": len(failed) == 0,
        "dry_run": False,
        "installer": plan["installer"],
        "installed": installed,
        "skipped": [r["id"] for r in plan["already_installed"]],
        "failed": failed,
        "plan": plan["to_install"],
    }


def render_install(res: Dict[str, Any]) -> str:
    mode = "dry-run" if res.get("dry_run") else "install"
    lines = [f"adk harness install ({mode}, installer={res.get('installer')})"]
    if res.get("skipped"):
        lines.append(f"  already installed ({len(res['skipped'])}): {', '.join(res['skipped'])}")
    if res.get("dry_run"):
        plan = res.get("plan") or []
        if not plan:
            lines.append("  nothing missing — all composed bricks are installed.")
        else:
            lines.append(f"  would install ({len(plan)}):")
            for row in plan:
                lines.append(f"    {row['id']:12s}  {' '.join(row['argv'])}")
    else:
        for row in res.get("installed") or []:
            lines.append(f"  [OK]   {row['id']:12s} ({row['action']})")
        for row in res.get("failed") or []:
            lines.append(f"  [FAIL] {row['id']:12s} (rc={row.get('returncode')}): {row.get('error')}")
        if not res.get("installed") and not res.get("failed"):
            lines.append("  nothing missing — all composed bricks are installed.")
    return "\n".join(lines)


def install_main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        prog="adk harness install",
        description="Install missing composed harness bricks via uv tool / pip.",
    )
    ap.add_argument("--dry-run", action="store_true", help="Show install commands without running them")
    ap.add_argument("--upgrade", action="store_true", help="Upgrade bricks even if already installed")
    ap.add_argument("--only", default="", help="Comma-separated subset of brick ids to install")
    ap.add_argument("--installer", choices=["auto", "uv", "pip"], default="auto",
                    help="Package installer to use (default: auto)")
    ap.add_argument("-y", "--yes", action="store_true", help="Non-interactive confirmation")
    ap.add_argument("--json", action="store_true", help="Machine-readable JSON output")
    args = ap.parse_args(argv)
    only = [x.strip() for x in (args.only or "").split(",") if x.strip()] or None
    res = install_parts(
        only=only,
        upgrade=bool(args.upgrade),
        dry_run=bool(args.dry_run),
        installer=args.installer,
    )
    print(json.dumps(res, indent=2) if args.json else render_install(res))
    return 0 if res.get("ok") else 1


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        prog="adk harness parts",
        description="Which parts of the composed harness this machine has: installed "
                    "(with version), missing (with the install line), or not checkable.")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    args = ap.parse_args(argv)
    try:
        rep = report()
    except (HarnessDataMissingError, brick_family.FamilyDataMissingError) as exc:
        print(f"adk harness parts: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(rep, indent=2) if args.json else render(rep))
    return 1 if rep["counts"]["missing"] else 0


if __name__ == "__main__":
    sys.exit(main())
