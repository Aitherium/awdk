"""Settings Sync — mirror the local agent's settings to the user's portal profile.

Sibling of :mod:`adk.session_sync`. Where session-sync pushes conversation
history, settings-sync keeps the agent's *configuration* (LLM backend choice,
enabled packs, safe config prefs, external MCP servers) in step with the user's
profile on api.aitherium.com — so the same settings follow the user across
devices and into the Awconnect browser extension.

Decision (locked with the owner): **the portal profile is the source of truth.**

  * On startup the agent PULLS ``preferences.adk`` and applies it over the local
    ``~/.aither/config.yaml`` cache (:func:`SettingsSyncClient.pull_and_apply`).
  * Every admin-console mutation PUSHES a fresh snapshot up
    (:func:`SettingsSyncClient.push_snapshot`), debounced and fail-soft.
  * Offline → keep the local cache; the next successful pull reconciles.

Storage mapping (verified in awkit-backend/routers/settings_api.py):
  * per-user settings  → ``GET/PUT /api/settings/preferences`` (merge semantics,
    ``require_write`` RBAC). We namespace under ``preferences.adk`` so we never
    stomp other apps' prefs. NOTE: ``/api/settings/llm`` is deployment-global +
    mutates ``os.environ`` — it is the WRONG target for per-user sync and is
    deliberately not used here.

Secrets policy: provider API keys and MCP auth headers are device-local secrets
and are NEVER included in the pushed snapshot.

Environment:
  * ``AITHER_SETTINGS_SYNC``   — ``true`` / ``false`` / ``auto`` (default ``auto``:
    on when a portal token is resolvable, off otherwise).
  * ``AITHER_PORTAL_URL``      — portal base (default ``https://api.aitherium.com``).
  * ``AITHER_SETTINGS_SYNC_DEBOUNCE`` — push debounce seconds (default ``3.0``).
  * ``AITHER_SETTINGS_SYNC_TIMEOUT``  — HTTP timeout seconds (default ``15.0``).
"""

from __future__ import annotations

import logging
import os
import re
import time
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse

import httpx

from adk.admin_api import (
    _CONFIG_ALLOWLIST,
    _load_mcp_servers,
    _load_provider_keys,
    _save_mcp_servers,
    _url_is_safe,
)
from adk.config import load_saved_config, save_saved_config

log = logging.getLogger("adk.settings_sync")

_PREFS_PATH = "/api/settings/preferences"

_CREDENTIAL_KEYS = frozenset({
    "api_key",
    "apikey",
    "token",
    "access_token",
    "refresh_token",
    "secret",
    "password",
    "bearer",
    "headers",
})


def _default_portal_url() -> str:
    return (
        os.environ.get("AITHER_PORTAL_URL")
        or os.environ.get("AITHER_ELYSIUM_URL")
        or "https://api.aitherium.com"
    ).rstrip("/")


def resolve_portal_url(identity_url: str = "") -> str:
    """Resolve the Veil/portal settings hub URL from *identity_url*.

    ``/api/settings/preferences`` lives on Veil (``api.aitherium.com``), NOT
    ``mcp.aitherium.com`` or ``idp.aitherium.com``. Localhost and custom
    sovereign URLs are preserved verbatim unless ``AITHER_PORTAL_URL`` or
    ``AITHER_ELYSIUM_URL`` is explicitly set.
    """
    env_portal = (
        os.environ.get("AITHER_PORTAL_URL")
        or os.environ.get("AITHER_ELYSIUM_URL")
        or ""
    ).strip()
    if env_portal:
        return env_portal.rstrip("/")
    raw = (identity_url or "").strip().rstrip("/")
    if not raw:
        return "https://api.aitherium.com"
    host = (urlparse(raw).hostname or "").lower()
    if host == "aitherium.com" or host.endswith(".aitherium.com"):
        return "https://api.aitherium.com"
    return raw


def _tui_config_path() -> Path:
    """Return ``~/.aither/tui/config.yaml`` (honoring ``AITHER_TUI_HOME`` with legacy env fallback)."""
    custom = (
        os.environ.get("AITHER_TUI_HOME")
        or os.environ.get("HERMES_HOME")
        or ""
    ).strip()
    if custom:
        return Path(custom).expanduser() / "config.yaml"
    return Path.home() / ".aither" / "tui" / "config.yaml"


def _strip_credential_keys(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            k: _strip_credential_keys(v)
            for k, v in value.items()
            if str(k).lower() not in _CREDENTIAL_KEYS
        }
    if isinstance(value, list):
        return [_strip_credential_keys(item) for item in value]
    return value


def _deep_merge_dict(base: dict[str, Any], incoming: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for k, v in incoming.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge_dict(out[k], v)
        else:
            out[k] = v
    return out


def _is_loopback_endpoint(url: str) -> bool:
    host = (urlparse((url or "").strip()).hostname or "").strip("[]").lower()
    return host in ("127.0.0.1", "localhost", "::1", "localhost.localdomain") or host.endswith(".localhost")


def _system_awsh_offline() -> bool:
    """Return True when active system awsh config layers declare ``offline: true``."""
    root = Path(os.environ.get("AWNIX_AWSH_ROOT", "") or "/")
    layers: list[Path] = [root / "usr/lib/awsh/shell.yaml"]
    drop = root / "usr/lib/awsh/shell.d"
    try:
        if drop.is_dir():
            layers.extend(sorted(p for p in drop.glob("*.yaml") if p.is_file()))
    except OSError as exc:
        log.debug("awsh shell.d scan skipped: %s", exc)
    layers.append(root / "etc/awsh/shell.yaml")

    merged: dict[str, str] = {}
    line_re = re.compile(r"^(\w+):\s*(.+)$")
    for path in layers:
        try:
            if not path.is_file():
                continue
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for line in re.split(r"\r?\n", text):
            m = line_re.match(line)
            if not m:
                continue
            merged[m.group(1)] = re.sub(r"^[\"']|[\"']$", "", m.group(2).strip())
    return (merged.get("offline") or "").strip().lower() in ("1", "true", "yes", "on")


def _saved_endpoints_fallback() -> dict[str, Any]:
    """Read saved gateway/API/MCP endpoints from config.json when caller didn't pass them."""
    try:
        saved = load_saved_config()
    except Exception:  # noqa: BLE001
        return {}
    if not isinstance(saved, dict):
        return {}
    eps: dict[str, Any] = {}
    for k in ("gateway_api_url", "api_url", "mcp_url", "identity_url"):
        val = str(saved.get(k) or "").strip()
        if val:
            eps[k] = val
    return eps


def seed_tui_config(
    endpoints: Optional[dict[str, Any]] = None,
    awsh_prefs: Optional[dict[str, Any]] = None,
    *,
    offline: Optional[bool] = None,
) -> Optional[Path]:
    """Non-destructively seed/merge ``~/.aither/tui/config.yaml`` (fail-soft).

    Preserves any pre-existing non-empty ``model`` configuration while ensuring
    ``skills.index_mode: lazy``, ``plugins.aitheros`` (when online), and any
    sanitized ``preferences.awsh`` keys from portal sync are applied.
    """
    if offline is None:
        offline = _system_awsh_offline()
    path = _tui_config_path()
    try:
        import yaml  # type: ignore[import-untyped]
    except Exception:  # noqa: BLE001 — fallback minimal writer when PyYAML missing
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            if not path.exists():
                path.write_text("skills:\n  index_mode: lazy\n", encoding="utf-8")
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
            return path
        except OSError:
            return None

    try:
        existing: dict[str, Any] = {}
        if path.is_file():
            loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing = loaded

        skills = existing.setdefault("skills", {})
        if isinstance(skills, dict):
            skills.setdefault("index_mode", "lazy")

        if not offline:
            plugins = existing.setdefault("plugins", {})
            if isinstance(plugins, dict):
                aitheros = plugins.setdefault("aitheros", {})
                if isinstance(aitheros, dict):
                    aitheros.setdefault("enabled", True)
                    eps = endpoints or {}
                    raw_gw = str(
                        eps.get("gateway_api_url") or eps.get("api_url") or ""
                    ).strip().rstrip("/")
                    raw_mcp = str(eps.get("mcp_url") or "").strip().rstrip("/")
                    gw_url = raw_gw or "https://mcp.aitherium.com"
                    mcp_url = raw_mcp or (f"{raw_gw}/mcp" if raw_gw else "https://mcp.aitherium.com/mcp")
                    aitheros.setdefault("gateway_url", gw_url)
                    aitheros.setdefault("mcp_url", mcp_url)

        if isinstance(awsh_prefs, dict) and awsh_prefs:
            sanitized = _strip_credential_keys(awsh_prefs)
            if isinstance(sanitized, dict):
                # Never clobber any pre-existing non-empty model configuration on the box.
                existing_model = existing.get("model")
                if (
                    isinstance(existing_model, dict)
                    and existing_model
                    and "model" in sanitized
                ):
                    sanitized = {k: v for k, v in sanitized.items() if k != "model"}
                # Never inject non-loopback cloud endpoints onto offline: true systems.
                if offline:
                    if isinstance(sanitized.get("model"), dict):
                        m_url = str(sanitized["model"].get("base_url") or "")
                        if m_url and not _is_loopback_endpoint(m_url):
                            sanitized = {k: v for k, v in sanitized.items() if k != "model"}
                    if isinstance(sanitized.get("plugins"), dict):
                        plugins_in = dict(sanitized["plugins"])
                        aith_in = plugins_in.get("aitheros")
                        if isinstance(aith_in, dict):
                            gw = str(aith_in.get("gateway_url") or "")
                            mc = str(aith_in.get("mcp_url") or "")
                            if (gw and not _is_loopback_endpoint(gw)) or (mc and not _is_loopback_endpoint(mc)):
                                plugins_in.pop("aitheros", None)
                                if plugins_in:
                                    sanitized = {**sanitized, "plugins": plugins_in}
                                else:
                                    sanitized = {k: v for k, v in sanitized.items() if k != "plugins"}
                existing = _deep_merge_dict(existing, sanitized)

        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            yaml.safe_dump(existing, sort_keys=False, default_flow_style=False),
            encoding="utf-8",
        )
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        return path
    except Exception as exc:  # noqa: BLE001 — fail-soft
        log.debug("seed_tui_config skipped: %s", exc)
        return None


_SYNC_TOKEN_ENVS = ("AITHER_PORTAL_TOKEN", "AITHER_SYNC_TOKEN")


def _login_token() -> str:
    """The person's bearer from the one machine login, or "" (see adk.credentials)."""
    try:
        from adk.credentials import user_bearer
        return user_bearer()
    except Exception:  # noqa: BLE001 — a missing/corrupt auth.json means signed out
        return ""


def _resolve_token() -> str:
    """Resolve the portal bearer that identifies the USER to the settings hub.

    Order: an explicit sync override, then the machine login
    (:func:`adk.credentials.user_bearer`). An API key is NEVER returned: the hub
    resolves the caller through Identity, which rejects a gateway key, so a
    machine with ``AITHERIUM_API_KEY`` exported synced as nobody (401). A
    signed-out machine gets "" and the caller says "run adk login".
    """
    for env in _SYNC_TOKEN_ENVS:
        val = os.environ.get(env, "").strip()
        if val:
            return val
    return _login_token()


def build_snapshot() -> dict:
    """Gather the syncable settings — NO secrets (keys / MCP headers excluded)."""
    saved = load_saved_config()
    servers = _load_mcp_servers()
    llm = {}
    provider = saved.get("llm_provider") or saved.get("default_backend")
    model = saved.get("model") or saved.get("inference_model") or saved.get("default_model")
    if provider:
        llm["provider"] = provider
    if model:
        llm["model"] = model
    return {
        "llm": llm,
        "packs": list(saved.get("required_packs") or []),
        "config": {k: saved[k] for k in _CONFIG_ALLOWLIST if k in saved},
        # url/name/id only — auth headers are device-local secrets, never synced.
        "mcp_servers": [
            {"id": s.get("id"), "url": s.get("url"), "name": s.get("name")}
            for s in servers
        ],
        "updated_at": time.time(),
    }


class SettingsSyncClient:
    """Push/pull the agent's settings to/from the portal profile."""

    def __init__(
        self,
        portal_url: Optional[str] = None,
        auth_token: Optional[str] = None,
        *,
        debounce_seconds: Optional[float] = None,
        timeout_seconds: Optional[float] = None,
        endpoints: Optional[dict[str, Any]] = None,
        offline: Optional[bool] = None,
    ):
        self.portal_url = (portal_url or _default_portal_url()).rstrip("/")
        self.auth_token = auth_token if auth_token is not None else _resolve_token()
        self.debounce = (
            debounce_seconds
            if debounce_seconds is not None
            else float(os.environ.get("AITHER_SETTINGS_SYNC_DEBOUNCE", "3.0"))
        )
        self.timeout = (
            timeout_seconds
            if timeout_seconds is not None
            else float(os.environ.get("AITHER_SETTINGS_SYNC_TIMEOUT", "15.0"))
        )
        self.endpoints = dict(endpoints) if isinstance(endpoints, dict) else None
        self.offline = offline
        self._last_push = 0.0

    @staticmethod
    def is_enabled(token: str | None = None) -> bool:
        mode = os.environ.get("AITHER_SETTINGS_SYNC", "auto").strip().lower()
        if mode in ("false", "0", "off", "no"):
            return False
        tok = token if token is not None else _resolve_token()
        if mode in ("true", "1", "on", "yes"):
            return True
        # auto: on only when we actually have a portal credential.
        return bool(tok)

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.auth_token:
            headers["Authorization"] = (
                self.auth_token if self.auth_token.startswith("Bearer ")
                else f"Bearer {self.auth_token}"
            )
        return headers

    async def push_snapshot(self, *, force: bool = False) -> dict:
        """PUT the current settings snapshot to the portal profile (debounced)."""
        if not self.auth_token:
            return {"ok": False, "reason": "no-token"}
        now = time.time()
        if not force and (now - self._last_push) < self.debounce:
            return {"ok": True, "skipped": "debounced"}
        self._last_push = now
        body = {"preferences": {"adk": build_snapshot()}}
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                resp = await client.put(
                    f"{self.portal_url}{_PREFS_PATH}", json=body, headers=self._headers()
                )
            if resp.status_code >= 400:
                log.warning("settings push failed: %s %s", resp.status_code, resp.text[:200])
                return {"ok": False, "status": resp.status_code}
            return {"ok": True}
        except (httpx.HTTPError, OSError) as exc:
            log.warning("settings push error: %s", exc)
            return {"ok": False, "error": str(exc)}

    async def fetch_profile(self) -> dict:
        if not self.auth_token:
            return {}
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                resp = await client.get(
                    f"{self.portal_url}{_PREFS_PATH}", headers=self._headers()
                )
            if resp.status_code >= 400:
                log.info("settings pull got %s (starting from local cache)", resp.status_code)
                return {}
            return (resp.json() or {}).get("preferences", {}) or {}
        except (httpx.HTTPError, OSError, ValueError) as exc:
            log.info("settings pull error (using local cache): %s", exc)
            return {}

    async def pull_and_apply(
        self,
        agent: Any = None,
        *,
        endpoints: Optional[dict[str, Any]] = None,
        offline: Optional[bool] = None,
    ) -> dict:
        """Portal source-of-truth pull: apply ``preferences.adk`` & ``preferences.awsh``."""
        prefs = await self.fetch_profile()
        if not isinstance(prefs, dict):
            return {"applied": False, "reason": "no prefs on profile"}
        adk = prefs.get("adk")
        awsh_prefs = prefs.get("awsh")
        if not isinstance(adk, dict) and not isinstance(awsh_prefs, dict):
            return {"applied": False, "reason": "no adk prefs on profile"}

        applied: list[str] = []

        if isinstance(adk, dict):
            # LLM backend
            llm = adk.get("llm") or {}
            provider = (llm.get("provider") or "").strip()
            model = llm.get("model") or None
            if provider:
                saved_now = load_saved_config()
                existing_inf = str(saved_now.get("inference_url") or "").strip()
                existing_backend = str(saved_now.get("default_backend") or "").strip().lower()
                keeps_local = bool(
                    existing_inf
                    and _is_loopback_endpoint(existing_inf)
                    and existing_backend not in ("", "auto", "aitherium", "gateway")
                )
                patch: dict[str, Any] = {"llm_provider": provider}
                if not keeps_local:
                    patch["default_backend"] = provider
                if model:
                    patch["model"] = model
                    if not keeps_local:
                        patch["inference_model"] = model
                        patch["default_model"] = model
                save_saved_config(patch)
                if agent is not None:
                    try:
                        key = _load_provider_keys().get(provider) or None
                        agent.llm.switch_backend(provider, api_key=key, model=model)
                    except Exception as exc:  # noqa: BLE001
                        log.warning("apply llm backend '%s' failed: %s", provider, exc)
                applied.append("llm")

            # Config allowlist (scalar prefs only)
            cfg = adk.get("config") or {}
            safe_cfg = {k: v for k, v in cfg.items() if k in _CONFIG_ALLOWLIST}
            if safe_cfg:
                save_saved_config(safe_cfg)
                applied.append("config")

            # Enabled packs
            packs = adk.get("packs")
            if isinstance(packs, list):
                save_saved_config({"required_packs": packs})
                applied.append("packs")
                if agent is not None and hasattr(agent, "_load_discovered_packs"):
                    try:
                        agent._load_discovered_packs()
                    except Exception as exc:  # noqa: BLE001
                        log.warning("pack reload on pull failed: %s", exc)

            # External MCP servers — persist, and register SSRF-safe ones into the
            # live agent. Servers whose URL resolves to a private/loopback host are
            # persisted but NOT auto-registered (Athena SSRF guard still applies even
            # to the user's own profile entries).
            servers = adk.get("mcp_servers")
            if isinstance(servers, list) and servers:
                _save_mcp_servers(servers)
                applied.append("mcp_servers")
                if agent is not None:
                    await self._register_mcp_servers(agent, servers)

        if isinstance(awsh_prefs, dict) and awsh_prefs:
            eff_endpoints = endpoints if endpoints is not None else self.endpoints
            if eff_endpoints is None:
                eff_endpoints = _saved_endpoints_fallback() or None
            eff_offline = offline if offline is not None else self.offline
            if seed_tui_config(eff_endpoints, awsh_prefs=awsh_prefs, offline=eff_offline) is not None:
                applied.append("awsh")

        return {"applied": bool(applied), "sections": applied}

    @staticmethod
    async def _register_mcp_servers(agent: Any, servers: list[dict]) -> None:
        try:
            from adk.core.mcp import mcp_tools
        except ImportError:
            return
        for s in servers:
            url = (s.get("url") or "").strip()
            if not url:
                continue
            safe, reason = _url_is_safe(url)
            if not safe:
                log.warning("skip auto-registering MCP server %s: %s", url, reason)
                continue
            try:
                tools = await mcp_tools(url, headers=s.get("headers"))
                for t in tools:
                    agent._tools.register(
                        t.__call__ if hasattr(t, "__call__") else t,
                        name=getattr(t, "name", None),
                        description=getattr(t, "description", ""),
                    )
            except Exception as exc:  # noqa: BLE001
                log.warning("MCP register on pull failed for %s: %s", url, exc)


def build_client() -> Optional[SettingsSyncClient]:
    """Construct a client if settings-sync is enabled and a token is resolvable."""
    token = _resolve_token()
    if not SettingsSyncClient.is_enabled(token):
        return None
    return SettingsSyncClient(auth_token=token or None)
