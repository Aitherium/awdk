"""OpenCopilot mid-session Aither Model Forge tools (`opencopilot.dev`).

Allows OpenCopilot agents to discover specialist Hugging Face models mid-session,
forge/compress/post-train them via ``AitherModelForge`` (:8242), deploy live
``awzeal-d`` endpoints registered on ``AitherMicroScheduler`` (:8150), and switch
active routing to ``forge/<slug>`` without leaving the session.
"""

from __future__ import annotations

import json
import os
import re
import ssl
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

DEFAULT_MODELFORGE_URL = (
    os.environ.get("AITHER_MODELFORGE_URL") or "http://127.0.0.1:8242"
).rstrip("/")
DEFAULT_ROUTER_URL = (
    os.environ.get("AWROUTER_URL")
    or os.environ.get("AITHER_ROUTER_URL")
    or os.environ.get("AITHER_MICROSCHEDULER_URL")
    or "http://127.0.0.1:8150"
).rstrip("/")

_SAFE_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,95}$")
_VALID_LANES = ("sovereign_local", "hosted_maas")
_VALID_PROFILES = ("ptq1_0", "mixed_v3_hadamard", "both", "none")
_VALID_LORA_SOURCES = ("none", "jsonl", "cartridge_awm")
_VALID_COMPUTE_LANES = ("auto", "local", "aws_burst")

#: Optional test seam; defaults to ``urllib.request.urlopen`` when None.
HTTP_OPENER: Callable[..., Any] | None = None


def _forge_url() -> str:
    return (os.environ.get("AITHER_MODELFORGE_URL") or DEFAULT_MODELFORGE_URL).rstrip("/")


def _router_url() -> str:
    return (
        os.environ.get("AWROUTER_URL")
        or os.environ.get("AITHER_ROUTER_URL")
        or os.environ.get("AITHER_MICROSCHEDULER_URL")
        or DEFAULT_ROUTER_URL
    ).rstrip("/")


def _normalize_slug(slug: str) -> tuple[str, str] | tuple[None, None]:
    raw = str(slug or "").strip()
    if raw.startswith("forge/"):
        raw = raw[len("forge/"):]
    if not raw or ".." in raw or "/" in raw or not _SAFE_SLUG_RE.match(raw):
        return None, None
    return raw, f"forge/{raw}"


def _ssl_ctx(url: str) -> ssl.SSLContext | None:
    if not url.startswith("https://"):
        return None
    ca = (os.environ.get("AITHER_CA_BUNDLE") or os.environ.get("AWDISCORD_CA_BUNDLE") or "").strip()
    if ca:
        return ssl.create_default_context(cafile=ca)
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    if host in ("127.0.0.1", "localhost", "::1"):
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx
    return ssl.create_default_context()


def _http_json(
    method: str,
    url: str,
    body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 30.0,
    include_router_auth: bool = False,
) -> tuple[bool, int, Any, str]:
    """Perform a JSON HTTP call. Returns ``(ok, status, parsed_body, error_message)``."""
    hdr: dict[str, str] = {
        "Accept": "application/json",
        "User-Agent": "opencopilot-model-forge/0.1.0",
    }
    internal_key = (os.environ.get("AITHER_INTERNAL_SECRET") or "").strip()
    if internal_key:
        hdr["X-Internal-Key"] = internal_key
    if include_router_auth:
        router_key = (os.environ.get("AITHER_ROUTER_KEY") or "").strip()
        if router_key:
            hdr["Authorization"] = f"Bearer {router_key}"
    if headers:
        hdr.update(headers)
    data = None
    if body is not None:
        hdr["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")

    req = urllib.request.Request(url, data=data, method=method, headers=hdr)
    opener = HTTP_OPENER or urllib.request.urlopen
    try:
        with opener(req, context=_ssl_ctx(url), timeout=timeout) as resp:
            status = int(getattr(resp, "status", 200) or 200)
            raw = resp.read().decode("utf-8", errors="replace")
            parsed = json.loads(raw) if raw.strip() else {}
            return 200 <= status < 300, status, parsed, ""
    except urllib.error.HTTPError as exc:
        raw = ""
        try:
            raw = exc.read().decode("utf-8", errors="replace")
        except Exception:
            raw = ""
        try:
            parsed = json.loads(raw) if raw.strip() else {}
        except ValueError:
            parsed = {"detail": raw[:300]} if raw else {}
        detail = ""
        if isinstance(parsed, dict):
            detail = str(parsed.get("detail") or parsed.get("error") or parsed.get("message") or "")
        return False, int(exc.code), parsed, detail or f"HTTP {exc.code}"
    except Exception as exc:
        return False, 0, None, str(exc)[:240]


def opencopilot_forge_discover(
    query: str,
    max_vram_gb: float | None = None,
    lane: str = "sovereign_local",
    limit: int = 5,
) -> str:
    """Discover specialist Hugging Face models via Aither Model Forge (:8242),
    returning exact PTQ1_0 / MixedV3-Hadamard GiB estimates, hardware fit,
    fail-closed license verdicts, and ETA/cost quotes as JSON."""
    q = str(query or "").strip()
    if not q:
        return json.dumps({"ok": False, "error": "query is required"}, indent=2)
    if lane not in _VALID_LANES:
        return json.dumps(
            {"ok": False, "error": f"Invalid lane {lane!r}; expected sovereign_local|hosted_maas"},
            indent=2,
        )

    payload: dict[str, Any] = {
        "query": q,
        "lane": lane,
        "limit": max(1, min(int(limit), 25)),
    }
    if max_vram_gb is not None:
        payload["max_vram_gb"] = float(max_vram_gb)

    base = _forge_url()
    ok, status, data, err = _http_json("POST", f"{base}/api/forge/discover", body=payload, timeout=30.0)
    if not ok:
        out: dict[str, Any] = {
            "ok": False,
            "status": status,
            "error": err or "AitherModelForge discover failed",
            "forge_url": base,
        }
        if isinstance(data, dict) and data:
            out["upstream"] = data
        if status == 0:
            out["hint"] = "Start aither-modelforge.service on :8242 (or set AITHER_MODELFORGE_URL)."
        return json.dumps(out, indent=2)

    if isinstance(data, dict):
        result = {"ok": True, **data}
    else:
        result = {"ok": True, "candidates": list(data or [])}
    return json.dumps(result, indent=2)


def opencopilot_forge_build(
    repo_id: str,
    profile: str = "mixed_v3_hadamard",
    slug: str | None = None,
    audio_graft: bool = False,
    lora_dataset_path: str | None = None,
    lora_source: str = "none",
    compute_lane: str = "auto",
    target_lane: str = "sovereign_local",
    auto_deploy: bool = True,
    publish_hf: bool = False,
    decision_card_id: str | None = None,
) -> str:
    """Launch an Aither Model Forge compression / LoRA / Whisper audio-graft build
    job on :8242. Enforces fail-closed license gating and returns AWS burst
    approval prompts verbatim when `decision_card_id` is required."""
    rid = str(repo_id or "").strip()
    if not rid:
        return json.dumps({"ok": False, "error": "repo_id is required"}, indent=2)
    if profile not in _VALID_PROFILES:
        return json.dumps(
            {"ok": False, "error": f"Invalid profile {profile!r}; use ptq1_0|mixed_v3_hadamard|both|none"},
            indent=2,
        )
    if lora_source not in _VALID_LORA_SOURCES:
        return json.dumps(
            {"ok": False, "error": f"Invalid lora_source {lora_source!r}; use none|jsonl|cartridge_awm"},
            indent=2,
        )
    if compute_lane not in _VALID_COMPUTE_LANES:
        return json.dumps(
            {"ok": False, "error": f"Invalid compute_lane {compute_lane!r}; use auto|local|aws_burst"},
            indent=2,
        )
    if target_lane not in _VALID_LANES:
        return json.dumps(
            {"ok": False, "error": f"Invalid target_lane {target_lane!r}; use sovereign_local|hosted_maas"},
            indent=2,
        )

    payload: dict[str, Any] = {
        "repo_id": rid,
        "profile": profile,
        "audio_graft": bool(audio_graft),
        "lora_source": lora_source,
        "compute_lane": compute_lane,
        "target_lane": target_lane,
        "auto_deploy": bool(auto_deploy),
        "publish_hf": bool(publish_hf),
    }
    if slug:
        clean_slug, _ = _normalize_slug(slug)
        if not clean_slug:
            return json.dumps({"ok": False, "error": f"Invalid slug {slug!r}"}, indent=2)
        payload["slug"] = clean_slug
    if lora_dataset_path:
        payload["lora_dataset_path"] = str(lora_dataset_path).strip()
    if decision_card_id:
        payload["decision_card_id"] = str(decision_card_id).strip()

    base = _forge_url()
    ok, status, data, err = _http_json("POST", f"{base}/api/forge/build", body=payload, timeout=45.0)
    if not ok:
        out: dict[str, Any] = {
            "ok": False,
            "status": status,
            "error": err or "AitherModelForge build refused",
            "forge_url": base,
        }
        if isinstance(data, dict) and data:
            out["upstream"] = data
            if status == 402:
                out["hint"] = "Insufficient Hosted Credits; top up via /shop (credits_10, credits_25, credits_50)."
            elif status == 403:
                out["hint"] = "Blocked by fail-closed license gate (use target_lane='sovereign_local' for non-MaaS weights)."
        if status == 0:
            out["hint"] = "Start aither-modelforge.service on :8242 (or set AITHER_MODELFORGE_URL)."
        return json.dumps(out, indent=2)

    if isinstance(data, dict):
        result = {"ok": True, **data}
    else:
        result = {"ok": True, "result": data}
    return json.dumps(result, indent=2)


def opencopilot_forge_deploy(
    slug: str,
    gguf_path: str,
    mmproj_path: str | None = None,
    audio_proj_path: str | None = None,
    whisper_gguf_path: str | None = None,
    lora_path: str | None = None,
    port: int | None = None,
    lane: str = "sovereign_local",
    register_router: bool = True,
    dry_run: bool = False,
) -> str:
    """Deploy a forged GGUF artifact via Aither Model Forge (:8242) onto a managed
    `awzeal-d` loopback slot and register `forge/<slug>` on `AitherMicroScheduler` (:8150)."""
    clean_slug, model_id = _normalize_slug(slug)
    if not clean_slug or not model_id:
        return json.dumps({"ok": False, "error": f"Invalid slug {slug!r}"}, indent=2)
    gpath = str(gguf_path or "").strip()
    if not gpath:
        return json.dumps({"ok": False, "error": "gguf_path is required"}, indent=2)
    if lane not in _VALID_LANES:
        return json.dumps(
            {"ok": False, "error": f"Invalid lane {lane!r}; expected sovereign_local|hosted_maas"},
            indent=2,
        )

    payload: dict[str, Any] = {
        "slug": clean_slug,
        "gguf_path": gpath,
        "lane": lane,
        "register_router": bool(register_router),
    }
    if mmproj_path:
        payload["mmproj_path"] = str(mmproj_path).strip()
    if audio_proj_path:
        payload["audio_proj_path"] = str(audio_proj_path).strip()
    if whisper_gguf_path:
        payload["whisper_gguf_path"] = str(whisper_gguf_path).strip()
    if lora_path:
        payload["lora_path"] = str(lora_path).strip()
    if port is not None:
        payload["port"] = int(port)
    if dry_run:
        payload["dry_run"] = True

    forge_base = _forge_url()
    router_base = _router_url()
    ok, status, data, err = _http_json("POST", f"{forge_base}/api/forge/deploy", body=payload, timeout=60.0)
    if not ok:
        out: dict[str, Any] = {
            "ok": False,
            "status": status,
            "error": err or "AitherModelForge deploy failed",
            "forge_url": forge_base,
        }
        if isinstance(data, dict) and data:
            out["upstream"] = data
        if status == 0:
            out["hint"] = "Start aither-modelforge.service on :8242 (or set AITHER_MODELFORGE_URL)."
        return json.dumps(out, indent=2)

    result: dict[str, Any] = dict(data) if isinstance(data, dict) else {"result": data}
    result.setdefault("ok", True)
    result.setdefault("slug", clean_slug)
    result.setdefault("model_id", model_id)

    # Fallback registration if :8242 deployed locally but reported router_registered == False
    endpoint_url = str(result.get("endpoint_url") or result.get("url") or "").strip()
    if not endpoint_url and result.get("port"):
        endpoint_url = f"http://127.0.0.1:{int(result['port'])}"
    if register_router and result.get("router_registered") is False and endpoint_url:
        reg_ok, reg_status, reg_data, reg_err = _http_json(
            "POST",
            f"{router_base}/api/models/register",
            body={
                "model_id": model_id,
                "endpoint_url": endpoint_url.rstrip("/"),
                "provider": "awzeal-forge",
                "lane": lane,
                "health_check": not bool(dry_run),
            },
            timeout=15.0,
            include_router_auth=True,
        )
        result["router_registered"] = reg_ok
        if reg_ok:
            result["router_registration"] = reg_data
        else:
            result["router_registration_error"] = reg_err or f"HTTP {reg_status}"

    result.setdefault("openai_base_url", f"{router_base}/v1")
    return json.dumps(result, indent=2)


def opencopilot_switch_forged_model(
    slug: str,
    workspace_id: str = "ws_default",
    update_env: bool = True,
    verify_registered: bool = True,
) -> str:
    """Switch active OpenCopilot / AitherMicroScheduler (:8150) routing for
    `workspace_id` to `forge/<slug>` so subsequent calls use the newly forged model."""
    clean_slug, model_id = _normalize_slug(slug)
    if not clean_slug or not model_id:
        return json.dumps({"ok": False, "error": f"Invalid slug {slug!r}"}, indent=2)

    ws = str(workspace_id or "ws_default").strip() or "ws_default"
    forge_base = _forge_url()
    router_base = _router_url()
    auto_registered = False

    if verify_registered:
        r_ok, r_status, r_data, r_err = _http_json(
            "GET",
            f"{router_base}/api/models/forged",
            timeout=10.0,
            include_router_auth=True,
        )
        if not r_ok and r_status == 404:
            r_ok, r_status, r_data, r_err = _http_json(
                "GET",
                f"{router_base}/v1/models",
                timeout=10.0,
                include_router_auth=True,
            )
        if not r_ok:
            return json.dumps(
                {
                    "ok": False,
                    "status": r_status,
                    "error": r_err or "AitherMicroScheduler unreachable",
                    "router_url": router_base,
                    "hint": "Verify AitherMicroScheduler is running on :8150.",
                },
                indent=2,
            )

        entries: list[dict[str, Any]] = []
        if isinstance(r_data, dict):
            entries = [m for m in (r_data.get("models") or r_data.get("data") or []) if isinstance(m, dict)]
        elif isinstance(r_data, list):
            entries = [m for m in r_data if isinstance(m, dict)]

        known_ids: set[str] = set()
        for entry in entries:
            for k in ("model_id", "id", "slug"):
                v = str(entry.get(k) or "").strip()
                if v:
                    known_ids.add(v)
            for alias in entry.get("aliases") or []:
                if str(alias).strip():
                    known_ids.add(str(alias).strip())

        if model_id not in known_ids and clean_slug not in known_ids:
            # Check :8242 deployments and register on :8150 if live there.
            f_ok, _f_status, f_data, _f_err = _http_json(
                "GET",
                f"{forge_base}/api/forge/deployments",
                timeout=10.0,
            )
            deps: list[dict[str, Any]] = []
            if f_ok and isinstance(f_data, dict):
                deps = [d for d in (f_data.get("deployments") or f_data.get("models") or []) if isinstance(d, dict)]
            elif f_ok and isinstance(f_data, list):
                deps = [d for d in f_data if isinstance(d, dict)]

            match = next(
                (
                    d for d in deps
                    if str(d.get("slug") or "").strip() == clean_slug
                    or str(d.get("model_id") or "").strip() == model_id
                ),
                None,
            )
            if match is None:
                return json.dumps(
                    {
                        "ok": False,
                        "status": 404,
                        "error": f"Forged model '{model_id}' is not deployed or registered on AitherMicroScheduler.",
                        "hint": "Deploy the artifact first with opencopilot_forge_deploy.",
                    },
                    indent=2,
                )

            endpoint_url = str(match.get("endpoint_url") or match.get("url") or "").strip()
            if not endpoint_url and match.get("port"):
                endpoint_url = f"http://127.0.0.1:{int(match['port'])}"
            if not endpoint_url:
                return json.dumps(
                    {"ok": False, "error": f"Deployment '{model_id}' has no endpoint_url to register."},
                    indent=2,
                )
            reg_ok, reg_status, _reg_data, reg_err = _http_json(
                "POST",
                f"{router_base}/api/models/register",
                body={
                    "model_id": model_id,
                    "endpoint_url": endpoint_url.rstrip("/"),
                    "provider": "awzeal-forge",
                    "lane": str(match.get("lane") or "sovereign_local"),
                    "health_check": False,
                },
                timeout=15.0,
                include_router_auth=True,
            )
            if not reg_ok:
                return json.dumps(
                    {
                        "ok": False,
                        "status": reg_status,
                        "error": f"Failed to register '{model_id}' on AitherMicroScheduler: {reg_err}",
                    },
                    indent=2,
                )
            auto_registered = True

    policy_payload = {
        "workspace_id": ws,
        "apply_preset_defaults": False,
        "tier0_fast_model": model_id,
        "tier1_builder_model": model_id,
    }
    p_ok, p_status, p_data, p_err = _http_json(
        "PUT",
        f"{router_base}/v1/fusion/policy?workspace_id={urllib.parse.quote(ws, safe='')}",
        body=policy_payload,
        headers={"X-Aither-Workspace": ws},
        timeout=10.0,
        include_router_auth=True,
    )
    if not p_ok:
        return json.dumps(
            {
                "ok": False,
                "status": p_status,
                "error": p_err or "Failed to update AitherMicroScheduler fusion policy",
                "router_url": router_base,
            },
            indent=2,
        )

    if update_env:
        os.environ["AITHER_DEFAULT_MODEL"] = model_id

    return json.dumps(
        {
            "ok": True,
            "slug": clean_slug,
            "model_id": model_id,
            "workspace_id": ws,
            "router_url": router_base,
            "openai_base_url": f"{router_base}/v1",
            "auto_registered": auto_registered,
            "env_updated": bool(update_env),
            "export_snippet": f'export AITHER_DEFAULT_MODEL="{model_id}"',
            "policy": p_data.get("policy") if isinstance(p_data, dict) else p_data,
        },
        indent=2,
    )


FORGE_TOOLS = (
    opencopilot_forge_discover,
    opencopilot_forge_build,
    opencopilot_forge_deploy,
    opencopilot_switch_forged_model,
)


def register_forge_tools(registry: Any) -> int:
    """Register all OpenCopilot Model Forge tools onto an awdk tool registry."""
    count = 0
    for fn in FORGE_TOOLS:
        try:
            if hasattr(registry, "register"):
                registry.register(fn)
            elif hasattr(registry, "add"):
                registry.add(fn)
            count += 1
        except Exception:
            continue
    return count


__all__ = [
    "DEFAULT_MODELFORGE_URL",
    "DEFAULT_ROUTER_URL",
    "FORGE_TOOLS",
    "register_forge_tools",
    "opencopilot_forge_discover",
    "opencopilot_forge_build",
    "opencopilot_forge_deploy",
    "opencopilot_switch_forged_model",
]
