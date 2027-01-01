"""AitherOS DarkMatter Construction Film Platform Service (Plane-3 Ops).

Exposes DarkMatter Engine construction-film compilation, RTX 5090 rendering,
Chatterbox VO/HUD compositing, and Pass 4 Agentic Watch QA strictly as an
authenticated platform service on ``adk.harnesses.daemon`` (``:8362``) so
remote customer devices NEVER hold DarkMatter Engine source code.

Routes mounted onto ``adk.harnesses.daemon``:
* ``GET  /ops/film/health``  (authenticated)
* ``POST /ops/film/call``    (authenticated, strict closed tool allowlist)
"""
from __future__ import annotations

import importlib.util
import json
import os
import socket
from pathlib import Path
from typing import Any, Callable, Dict, List

from fastapi import Depends, HTTPException
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

__all__ = ["ALLOWED_FILM_TOOLS", "dispatch_film_tool", "mount"]

ALLOWED_FILM_TOOLS = frozenset({
    "film_intake_template",
    "film_compile_worldspec",
    "film_render_stills",
    "film_render_per_step",
    "film_register_desk",
    "film_voice_and_composite",
    "film_build_valley_glb",
    "film_build_vegetation_glbs",
    "film_inject_site_props",
    "film_write_labels",
    "film_write_camera_rigs",
    "film_copy_grade_and_pbr",
    "film_watch_and_critique",
    "film_save_critique_notes",
})

_TOOLS_MOD = None


def _load_film_tools():
    global _TOOLS_MOD
    if _TOOLS_MOD is not None:
        return _TOOLS_MOD
    candidates: List[Path] = []
    env_path = os.environ.get("AITHER_FILM_TOOLS_PY", "").strip()
    if env_path:
        candidates.append(Path(env_path))
    packs_dir = Path(__file__).resolve().parents[3] / "packs"
    if packs_dir.is_dir():
        candidates.extend(sorted(packs_dir.glob("*.construction-film/tools.py")))
    tools_py = next((p for p in candidates if p.is_file()), None)
    if tools_py is None:
        raise RuntimeError(
            "construction-film tools.py not found on fleet host (set AITHER_FILM_TOOLS_PY)"
        )
    spec = importlib.util.spec_from_file_location("aither_platform_film_tools", tools_py)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    _TOOLS_MOD = mod
    return mod


def dispatch_film_tool(tool_name: str, args: Dict[str, Any]) -> Dict[str, Any]:
    """Execute an allowlisted DarkMatter construction-film tool locally on the fleet GPU host."""
    name = (tool_name or "").strip()
    if name not in ALLOWED_FILM_TOOLS:
        raise ValueError(f"tool '{name}' is not in ALLOWED_FILM_TOOLS")
    mod = _load_film_tools()
    fn = getattr(mod, name, None)
    if not callable(fn):
        raise RuntimeError(f"tool '{name}' missing from platform film tools module")
    # Force local execution on the GPU host (never recurse back to remote service)
    prev = os.environ.pop("GARGBOT_FILM_SERVICE_URL", None)
    try:
        raw = fn(**(args or {}))
    finally:
        if prev is not None:
            os.environ["GARGBOT_FILM_SERVICE_URL"] = prev
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except Exception:
            return {"ok": True, "raw": raw}
    return raw if isinstance(raw, dict) else {"ok": True, "result": raw}


class FilmCallRequest(BaseModel):
    tool: str = Field(..., min_length=1, max_length=64)
    args: Dict[str, Any] = Field(default_factory=dict)


def mount(app: Any, auth: Callable[..., Any], require_owner: Callable[..., Any]) -> None:
    """Mount authenticated /ops/film/* platform service routes on awsh daemon."""

    @app.get("/ops/film/health", dependencies=[Depends(auth)])
    async def ops_film_health() -> Dict[str, Any]:
        return {
            "ok": True,
            "service": "aitheros-darkmatter-film-service",
            "host": socket.gethostname(),
            "tools": sorted(ALLOWED_FILM_TOOLS),
        }

    @app.post("/ops/film/call", dependencies=[Depends(auth)])
    async def ops_film_call(body: FilmCallRequest) -> Dict[str, Any]:
        if body.tool not in ALLOWED_FILM_TOOLS:
            raise HTTPException(status_code=403, detail=f"disallowed film tool: {body.tool}")
        try:
            return await run_in_threadpool(dispatch_film_tool, body.tool, body.args)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"film service error: {exc}") from exc
