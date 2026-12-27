"""``adk teleport`` — sovereign bidirectional agent migration (Local <-> Mesh <-> Cloud).

Packs an agent's portable state (memory, skills, ``awrise`` wakes, soul/persona,
and secret-stripped config) into a SHA-256-verified ``.awtp.tar.gz`` bundle that
can be inspected, pushed to a remote mesh peer or cloud host, pulled back to
bare metal, and unpacked safely with zero vendor lock-in.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tarfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


SCHEMA_VERSION = "aither.teleport.v1"
MANIFEST_NAME = "manifest.json"

_SECRET_KEY_RE = re.compile(
    r"(api[_-]?key|secret|token|password|passwd|private[_-]?key|credential|auth[_-]?header|bearer)",
    re.IGNORECASE,
)

_EXCLUDED_FILENAMES = {
    "auth.json",
    "credentials.json",
    "secrets.json",
    "secrets.yaml",
    ".env",
    "lockbox.db",
    "vault.db",
}

_EXCLUDED_SUFFIXES = (".key", ".pem", ".p12", ".pfx", ".bak", ".pyc")

_PORTABLE_TOP_LEVEL = (
    "SOUL.md",
    "IDENTITY.md",
    "AGENTS.md",
    "USER.md",
    "STYLE.md",
    "agent.yaml",
    "config.yaml",
    "config.json",
    "lessons.json",
    "memory.db",
    "memory.sqlite",
    "memory",
    "awm",
    "personas",
)

_SKILLS_TOP_LEVEL = ("skills",)
_WAKES_TOP_LEVEL = ("wakes.json", "schedules.json", "wakes")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _is_secret_file(rel_path: str) -> bool:
    parts = Path(rel_path).parts
    name = Path(rel_path).name.lower()
    if name in _EXCLUDED_FILENAMES:
        return True
    if any(name.endswith(s) for s in _EXCLUDED_SUFFIXES):
        return True
    if name.startswith(".env") or "secret" in name or "lockbox" in name:
        return True
    if any(p.lower() in ("__pycache__", ".git", "secrets", "vault") for p in parts):
        return True
    return False


def _sanitize_obj(obj: Any, redacted: List[str], prefix: str = "") -> Any:
    if isinstance(obj, dict):
        out: Dict[str, Any] = {}
        for k, v in obj.items():
            key_path = f"{prefix}.{k}" if prefix else str(k)
            if _SECRET_KEY_RE.search(str(k)):
                if v not in (None, "", "local"):
                    redacted.append(key_path)
                    continue
            out[k] = _sanitize_obj(v, redacted, key_path)
        return out
    if isinstance(obj, list):
        return [_sanitize_obj(item, redacted, f"{prefix}[]") for item in obj]
    return obj


def _sanitize_config_bytes(rel_path: str, raw: bytes, redacted: List[str]) -> bytes:
    low = rel_path.lower()
    if low.endswith(".json"):
        try:
            data = json.loads(raw.decode("utf-8"))
            clean = _sanitize_obj(data, redacted, rel_path)
            return json.dumps(clean, indent=2, sort_keys=True).encode("utf-8")
        except Exception:
            return raw
    if low.endswith((".yaml", ".yml")):
        try:
            import yaml

            data = yaml.safe_load(raw.decode("utf-8"))
            if isinstance(data, dict):
                clean = _sanitize_obj(data, redacted, rel_path)
                return yaml.safe_dump(clean, sort_keys=False).encode("utf-8")
        except Exception:
            return raw
    return raw


def _is_safe_relpath(rel: str) -> bool:
    if not rel or rel.startswith("/") or rel.startswith("\\"):
        return False
    p = Path(rel)
    if p.is_absolute():
        return False
    if ".." in p.parts:
        return False
    return True


def pack_agent(
    *,
    source_dir: Optional[Path] = None,
    out_path: Optional[Path] = None,
    include_skills: bool = True,
    include_wakes: bool = True,
    agent_name: str = "aither",
) -> Dict[str, Any]:
    """Pack portable agent state into a SHA-256-verified ``.awtp.tar.gz`` bundle."""
    src = (source_dir or (Path.home() / ".aither")).expanduser().resolve()
    if not src.exists():
        raise FileNotFoundError(f"Source directory does not exist: {src}")

    ts = int(time.time())
    if out_path is None:
        out_path = Path.cwd() / f"{agent_name}-{ts}.awtp.tar.gz"
    else:
        out_path = out_path.expanduser().resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)

    wanted_roots: List[str] = list(_PORTABLE_TOP_LEVEL)
    if include_skills:
        wanted_roots.extend(_SKILLS_TOP_LEVEL)
    if include_wakes:
        wanted_roots.extend(_WAKES_TOP_LEVEL)

    manifest_files: List[Dict[str, Any]] = []
    excluded_secrets: List[str] = []
    redacted_keys: List[str] = []
    payload_blobs: List[Tuple[str, bytes]] = []

    seen: set[str] = set()
    for root_name in wanted_roots:
        candidate = src / root_name
        if not candidate.exists():
            continue
        items = [candidate] if candidate.is_file() else sorted(p for p in candidate.rglob("*") if p.is_file())
        for fpath in items:
            rel = fpath.relative_to(src).as_posix()
            if rel in seen:
                continue
            seen.add(rel)
            if _is_secret_file(rel):
                excluded_secrets.append(rel)
                continue
            raw = fpath.read_bytes()
            if rel in ("config.yaml", "config.yml", "config.json"):
                raw = _sanitize_config_bytes(rel, raw, redacted_keys)
            digest = _sha256_bytes(raw)
            manifest_files.append({"path": rel, "sha256": digest, "size": len(raw)})
            payload_blobs.append((rel, raw))

    # Also record any top-level secret files we intentionally skipped so the manifest proves hygiene.
    for entry in sorted(src.iterdir()):
        if entry.is_file():
            rel = entry.name
            if rel not in seen and _is_secret_file(rel):
                excluded_secrets.append(rel)

    manifest: Dict[str, Any] = {
        "schema": SCHEMA_VERSION,
        "agent": agent_name,
        "created_at": ts,
        "source_host": socket.gethostname(),
        "file_count": len(manifest_files),
        "total_bytes": sum(f["size"] for f in manifest_files),
        "files": manifest_files,
        "redacted_keys": sorted(set(redacted_keys)),
        "excluded_secret_files": sorted(set(excluded_secrets)),
    }
    manifest_bytes = json.dumps(manifest, indent=2, sort_keys=True).encode("utf-8")

    with tarfile.open(out_path, "w:gz") as tf:
        minfo = tarfile.TarInfo(name=MANIFEST_NAME)
        minfo.size = len(manifest_bytes)
        minfo.mtime = ts
        tf.addfile(minfo, io.BytesIO(manifest_bytes))

        for rel, blob in payload_blobs:
            tinfo = tarfile.TarInfo(name=f"payload/{rel}")
            tinfo.size = len(blob)
            tinfo.mtime = ts
            tf.addfile(tinfo, io.BytesIO(blob))

    return {
        "ok": True,
        "bundle": str(out_path),
        "bundle_sha256": _sha256_bytes(out_path.read_bytes()),
        "bundle_bytes": out_path.stat().st_size,
        "manifest": manifest,
    }


def inspect_bundle(bundle_path: Path) -> Dict[str, Any]:
    """Verify every file digest and path safety inside an ``.awtp.tar.gz`` bundle."""
    bpath = bundle_path.expanduser().resolve()
    if not bpath.is_file():
        return {"ok": False, "error": f"Bundle not found: {bpath}"}

    errors: List[str] = []
    manifest: Optional[Dict[str, Any]] = None
    actual_digests: Dict[str, Tuple[str, int]] = {}

    with tarfile.open(bpath, "r:gz") as tf:
        for member in tf.getmembers():
            if member.issym() or member.islnk():
                errors.append(f"Refused symlink/hardlink in bundle: {member.name}")
                continue
            if not _is_safe_relpath(member.name):
                errors.append(f"Refused unsafe path in bundle: {member.name}")
                continue
            if not member.isfile():
                continue
            fobj = tf.extractfile(member)
            if fobj is None:
                continue
            data = fobj.read()
            if member.name == MANIFEST_NAME:
                manifest = json.loads(data.decode("utf-8"))
            elif member.name.startswith("payload/"):
                rel = member.name[len("payload/"):]
                if not _is_safe_relpath(rel):
                    errors.append(f"Refused unsafe payload path: {rel}")
                    continue
                actual_digests[rel] = (_sha256_bytes(data), len(data))

    if manifest is None:
        return {"ok": False, "error": "Bundle missing manifest.json"}
    if manifest.get("schema") != SCHEMA_VERSION:
        errors.append(f"Unsupported schema: {manifest.get('schema')}")

    expected = {f["path"]: (f["sha256"], f["size"]) for f in manifest.get("files", [])}
    for rel, (exp_hash, exp_size) in expected.items():
        if rel not in actual_digests:
            errors.append(f"Missing payload file: {rel}")
        else:
            got_hash, got_size = actual_digests[rel]
            if got_hash != exp_hash or got_size != exp_size:
                errors.append(f"Digest mismatch for {rel}: expected {exp_hash[:12]}, got {got_hash[:12]}")

    extra = sorted(set(actual_digests) - set(expected))
    for rel in extra:
        errors.append(f"Unlisted payload file: {rel}")

    return {
        "ok": len(errors) == 0,
        "bundle": str(bpath),
        "schema": manifest.get("schema"),
        "agent": manifest.get("agent"),
        "source_host": manifest.get("source_host"),
        "file_count": len(expected),
        "total_bytes": manifest.get("total_bytes", 0),
        "redacted_keys": manifest.get("redacted_keys", []),
        "excluded_secret_files": manifest.get("excluded_secret_files", []),
        "errors": errors,
    }


def unpack_bundle(
    bundle_path: Path,
    *,
    target_dir: Optional[Path] = None,
    force: bool = False,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Verify and unpack a teleport bundle into ``target_dir`` (default ``~/.aither``)."""
    verdict = inspect_bundle(bundle_path)
    if not verdict.get("ok"):
        return {
            "ok": False,
            "error": "; ".join(verdict.get("errors") or [verdict.get("error", "verification failed")]),
            "verdict": verdict,
        }

    dest = (target_dir or (Path.home() / ".aither")).expanduser().resolve()
    restored: List[str] = []
    skipped: List[str] = []

    with tarfile.open(bundle_path.expanduser().resolve(), "r:gz") as tf:
        for member in tf.getmembers():
            if not member.isfile() or not member.name.startswith("payload/"):
                continue
            rel = member.name[len("payload/"):]
            out_file = (dest / rel).resolve()
            if not str(out_file).startswith(str(dest)):
                return {"ok": False, "error": f"Path escape blocked: {rel}"}
            if out_file.exists() and not force:
                skipped.append(rel)
                continue
            if not dry_run:
                out_file.parent.mkdir(parents=True, exist_ok=True)
                fobj = tf.extractfile(member)
                assert fobj is not None
                out_file.write_bytes(fobj.read())
            restored.append(rel)

    return {
        "ok": True,
        "target": str(dest),
        "dry_run": dry_run,
        "restored_count": len(restored),
        "skipped_count": len(skipped),
        "restored": restored,
        "skipped": skipped,
    }


def transfer_bundle(src: str, dest: str) -> Dict[str, Any]:
    """Transfer a bundle between local paths, ``ssh://`` mesh peers, or ``https://`` endpoints."""
    if dest.startswith("ssh://"):
        # ssh://user@host/remote/path -> scp <src> user@host:/remote/path
        rest = dest[len("ssh://"):]
        host_part, _, remote_path = rest.partition("/")
        remote_spec = f"{host_part}:/{remote_path}" if remote_path else f"{host_part}:~/"
        proc = subprocess.run(["scp", "-q", src, remote_spec], capture_output=True, text=True)
        if proc.returncode != 0:
            return {"ok": False, "error": proc.stderr.strip() or f"scp exited {proc.returncode}"}
        return {"ok": True, "transport": "ssh", "src": src, "dest": remote_spec}

    if src.startswith("ssh://"):
        rest = src[len("ssh://"):]
        host_part, _, remote_path = rest.partition("/")
        remote_spec = f"{host_part}:/{remote_path}"
        proc = subprocess.run(["scp", "-q", remote_spec, dest], capture_output=True, text=True)
        if proc.returncode != 0:
            return {"ok": False, "error": proc.stderr.strip() or f"scp exited {proc.returncode}"}
        return {"ok": True, "transport": "ssh", "src": remote_spec, "dest": dest}

    if dest.startswith(("http://", "https://")):
        import httpx

        headers: Dict[str, str] = {"Content-Type": "application/gzip"}
        auth_file = Path.home() / ".aither" / "auth.json"
        if auth_file.exists():
            try:
                tok = json.loads(auth_file.read_text(encoding="utf-8")).get("access_token", "")
                if tok:
                    headers["Authorization"] = f"Bearer {tok}"
            except Exception:
                pass
        data = Path(src).expanduser().read_bytes()
        resp = httpx.put(dest, content=data, headers=headers, timeout=60.0)
        if resp.status_code >= 300:
            return {"ok": False, "error": f"HTTP {resp.status_code}: {resp.text[:200]}"}
        return {"ok": True, "transport": "http", "src": src, "dest": dest, "status": resp.status_code}

    if src.startswith(("http://", "https://")):
        import httpx

        headers = {}
        auth_file = Path.home() / ".aither" / "auth.json"
        if auth_file.exists():
            try:
                tok = json.loads(auth_file.read_text(encoding="utf-8")).get("access_token", "")
                if tok:
                    headers["Authorization"] = f"Bearer {tok}"
            except Exception:
                pass
        resp = httpx.get(src, headers=headers, timeout=60.0, follow_redirects=True)
        if resp.status_code >= 300:
            return {"ok": False, "error": f"HTTP {resp.status_code}: {resp.text[:200]}"}
        out = Path(dest).expanduser().resolve()
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(resp.content)
        return {"ok": True, "transport": "http", "src": src, "dest": str(out), "bytes": len(resp.content)}

    # Local filesystem / mounted share
    src_p = Path(src).expanduser().resolve()
    dest_p = Path(dest).expanduser().resolve()
    if dest_p.is_dir():
        dest_p = dest_p / src_p.name
    dest_p.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src_p, dest_p)
    return {"ok": True, "transport": "local", "src": str(src_p), "dest": str(dest_p)}


def cmd_teleport(args: Any) -> int:
    """CLI entrypoint for ``adk teleport pack|inspect|unpack|push|pull``."""
    verb = getattr(args, "teleport_command", None)
    as_json = bool(getattr(args, "json_output", False))

    if verb == "pack":
        try:
            res = pack_agent(
                source_dir=Path(args.source) if getattr(args, "source", None) else None,
                out_path=Path(args.out) if getattr(args, "out", None) else None,
                include_skills=not bool(getattr(args, "no_skills", False)),
                include_wakes=not bool(getattr(args, "no_wakes", False)),
                agent_name=getattr(args, "agent", "aither") or "aither",
            )
        except Exception as exc:
            if as_json:
                print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
            else:
                print(f"  [ERR] {exc}", file=sys.stderr)
            return 1
        if as_json:
            print(json.dumps(res, indent=2))
        else:
            m = res["manifest"]
            print(f"  [OK] Packed {m['file_count']} files ({m['total_bytes']} bytes) -> {res['bundle']}")
            print(f"  [OK] Bundle SHA-256: {res['bundle_sha256'][:16]}...")
            if m["excluded_secret_files"]:
                print(f"  [OK] Secret hygiene: excluded {len(m['excluded_secret_files'])} secret file(s)")
            if m["redacted_keys"]:
                print(f"  [OK] Redacted {len(m['redacted_keys'])} secret key(s) from config")
        return 0

    if verb == "inspect":
        res = inspect_bundle(Path(args.bundle))
        if as_json:
            print(json.dumps(res, indent=2))
        elif res["ok"]:
            print(f"  [OK] Verified {res['bundle']} ({res['schema']})")
            print(f"       Agent: {res['agent']} | From: {res['source_host']} | Files: {res['file_count']} ({res['total_bytes']} bytes)")
            print(f"       Secret files excluded: {len(res['excluded_secret_files'])} | Config keys redacted: {len(res['redacted_keys'])}")
        else:
            print(f"  [ERR] Bundle verification failed: {res.get('errors') or res.get('error')}", file=sys.stderr)
        return 0 if res["ok"] else 1

    if verb == "unpack":
        res = unpack_bundle(
            Path(args.bundle),
            target_dir=Path(args.target) if getattr(args, "target", None) else None,
            force=bool(getattr(args, "force", False)),
            dry_run=bool(getattr(args, "dry_run", False)),
        )
        if as_json:
            print(json.dumps(res, indent=2))
        elif res["ok"]:
            prefix = "[DRY-RUN] " if res["dry_run"] else ""
            print(f"  [OK] {prefix}Unpacked {res['restored_count']} file(s) -> {res['target']} ({res['skipped_count']} skipped)")
        else:
            print(f"  [ERR] {res['error']}", file=sys.stderr)
        return 0 if res["ok"] else 1

    if verb == "push":
        res = transfer_bundle(args.bundle, args.dest)
        if as_json:
            print(json.dumps(res, indent=2))
        elif res["ok"]:
            print(f"  [OK] Pushed ({res['transport']}) {res['src']} -> {res['dest']}")
        else:
            print(f"  [ERR] {res['error']}", file=sys.stderr)
        return 0 if res["ok"] else 1

    if verb == "pull":
        out_bundle = getattr(args, "out", None) or str(Path.cwd() / Path(args.src.rstrip("/")).name)
        xfer = transfer_bundle(args.src, out_bundle)
        if not xfer["ok"]:
            if as_json:
                print(json.dumps(xfer, indent=2))
            else:
                print(f"  [ERR] {xfer['error']}", file=sys.stderr)
            return 1
        if getattr(args, "unpack", False):
            unp = unpack_bundle(
                Path(xfer["dest"]),
                target_dir=Path(args.target) if getattr(args, "target", None) else None,
                force=bool(getattr(args, "force", False)),
            )
            combined = {"ok": unp["ok"], "transfer": xfer, "unpack": unp}
            if as_json:
                print(json.dumps(combined, indent=2))
            elif unp["ok"]:
                print(f"  [OK] Pulled & unpacked {unp['restored_count']} file(s) -> {unp['target']}")
            else:
                print(f"  [ERR] {unp['error']}", file=sys.stderr)
            return 0 if unp["ok"] else 1
        if as_json:
            print(json.dumps(xfer, indent=2))
        else:
            print(f"  [OK] Pulled ({xfer['transport']}) {xfer['src']} -> {xfer['dest']}")
        return 0

    print("  Usage: adk teleport <pack|inspect|unpack|push|pull> [options]")
    return 0
