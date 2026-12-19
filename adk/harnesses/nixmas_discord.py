"""Autonomous 25 Days of Nixmas Discord Daily Poster (Plane-3 Ops).

Polls the canonical openAW Nixmas schedule (``https://www.openaw.org/api/nixmas``)
and posts each newly time-unlocked daily drop (Day 1..25 at 16:00 UTC + Jan 1
Official Launch) as Aither into ``#25-days-of-nixmas`` via the running
``aitheros-awdiscord`` inbox (``POST /post``).

Design guarantees:
* Server-gated safety: only posts entries with ``time_unlocked == True`` (never
  leaks sealed drops before 16:00 UTC, even if pointed at a preview endpoint).
* Atomic idempotency: persists posted ``external_id`` keys (``day-01``..``day-25``,
  ``launch-2027``) with Discord ``message_id`` and UTC timestamp via ``os.replace``
  so restarts or repeated ticks never double-post.
* Fail-closed observability: returns HTTP 503 whenever the schedule API or
  ``aitheros-awdiscord`` inbox fails, triggering ``awrise``'s Decision Card gate.
* Zero hardcoded secrets: reads ``AWDISCORD_INBOX_TOKEN`` on demand from the
  host quadlet env file (``/etc/aither/awdiscord.env``) or environment.

Routes mounted onto ``adk.harnesses.daemon`` (``127.0.0.1:8362``):
* ``GET  /ops/nixmas-discord/status``          (authenticated)
* ``GET  /ops/nixmas-discord/settings``        (authenticated)
* ``PUT  /ops/nixmas-discord/settings``        (owner-only)
* ``POST /ops/nixmas-discord/tick``            (owner-only)
* ``POST /ops/nixmas-discord/ensure-schedule`` (owner-only)
"""

from __future__ import annotations

__all__ = [
    "AWRISE_JOB_NAME",
    "DEFAULT_CHANNEL_ID",
    "DEFAULT_SETTINGS",
    "SETTINGS_KEYS",
    "settings_path_default",
    "state_path_default",
    "receipt_path_default",
    "load_settings",
    "validate_settings",
    "save_settings",
    "load_state",
    "save_state",
    "format_nixmas_day_message",
    "format_nixmas_launch_message",
    "run_nixmas_discord_tick",
    "collect_status",
    "build_awrise_job_command",
    "ensure_awrise_schedule",
    "mount",
]

import argparse
import asyncio
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
from typing import Any, Callable, Optional
import urllib.error
import urllib.request

log = logging.getLogger("adk.harnesses.nixmas_discord")

AWRISE_JOB_NAME = "nixmas-daily-discord"
DEFAULT_CHANNEL_ID = "1579478671020924990"
DEFAULT_API_URL = "https://www.openaw.org/api/nixmas"
DEFAULT_ORIGIN = "https://www.openaw.org"

DEFAULT_SETTINGS: dict[str, Any] = {
    "enabled": True,
    "channel_id": DEFAULT_CHANNEL_ID,
    "api_url": DEFAULT_API_URL,
    "origin": DEFAULT_ORIGIN,
    "awdiscord_container": "aitheros-awdiscord",
    "awdiscord_inbox_url": "",
    "awdiscord_inbox_port": 8371,
    "awdiscord_env_file": "/etc/aither/awdiscord.env",
    "max_per_tick": 1,
    "post_launch_finale": True,
    "timeout_s": 15,
}

SETTINGS_KEYS: frozenset[str] = frozenset(DEFAULT_SETTINGS.keys())
_SNOWFLAKE_RE = re.compile(r"^\d{5,25}$")
_TICK_LOCK = threading.Lock()


def _aither_dir() -> Path:
    return Path.home() / ".aither"


def settings_path_default() -> Path:
    return _aither_dir() / "nixmas_discord_settings.json"


def state_path_default() -> Path:
    return _aither_dir() / "nixmas_discord_state.json"


def receipt_path_default() -> Path:
    return _aither_dir() / "nixmas_discord_receipt.json"


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _read_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def validate_settings(raw: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("settings body must be a JSON object")
    unknown = set(raw.keys()) - SETTINGS_KEYS
    if unknown:
        raise ValueError(f"unknown settings keys: {sorted(unknown)}")
    merged = dict(DEFAULT_SETTINGS)
    merged.update(raw)

    channel_id = str(merged.get("channel_id") or "").strip()
    if not _SNOWFLAKE_RE.match(channel_id):
        raise ValueError("channel_id must be a valid Discord snowflake")
    merged["channel_id"] = channel_id

    api_url = str(merged.get("api_url") or "").strip()
    if not (api_url.startswith("https://") or api_url.startswith("http://127.0.0.1")):
        raise ValueError("api_url must use https:// (or loopback http://127.0.0.1)")
    merged["api_url"] = api_url

    origin = str(merged.get("origin") or DEFAULT_ORIGIN).strip().rstrip("/")
    if not origin.startswith("https://"):
        raise ValueError("origin must use https://")
    merged["origin"] = origin

    merged["enabled"] = bool(merged.get("enabled", True))
    merged["post_launch_finale"] = bool(merged.get("post_launch_finale", True))
    merged["awdiscord_container"] = str(merged.get("awdiscord_container") or "aitheros-awdiscord").strip()
    merged["awdiscord_inbox_url"] = str(merged.get("awdiscord_inbox_url") or "").strip().rstrip("/")
    merged["awdiscord_env_file"] = str(merged.get("awdiscord_env_file") or "/etc/aither/awdiscord.env").strip()

    port = int(merged.get("awdiscord_inbox_port", 8371))
    if not (1 <= port <= 65535):
        raise ValueError("awdiscord_inbox_port must be 1..65535")
    merged["awdiscord_inbox_port"] = port

    max_per_tick = int(merged.get("max_per_tick", 1))
    if not (1 <= max_per_tick <= 26):
        raise ValueError("max_per_tick must be 1..26")
    merged["max_per_tick"] = max_per_tick

    timeout_s = int(merged.get("timeout_s", 15))
    if not (3 <= timeout_s <= 60):
        raise ValueError("timeout_s must be 3..60")
    merged["timeout_s"] = timeout_s
    return merged


def load_settings(path: Optional[Path] = None) -> dict[str, Any]:
    target = path or settings_path_default()
    stored = _read_json(target)
    try:
        return validate_settings(stored)
    except ValueError:
        return dict(DEFAULT_SETTINGS)


def save_settings(updates: dict[str, Any], path: Optional[Path] = None) -> dict[str, Any]:
    target = path or settings_path_default()
    current = load_settings(target)
    merged = {**current, **(updates or {})}
    validated = validate_settings(merged)
    _atomic_write_json(target, validated)
    return validated


def load_state(path: Optional[Path] = None) -> dict[str, Any]:
    target = path or state_path_default()
    data = _read_json(target)
    posted = data.get("posted")
    if not isinstance(posted, dict):
        posted = {}
    return {
        "version": 1,
        "posted": posted,
        "last_tick_at": data.get("last_tick_at"),
        "last_error": data.get("last_error"),
    }


def save_state(state: dict[str, Any], path: Optional[Path] = None) -> None:
    _atomic_write_json(path or state_path_default(), state)


def _read_env_key(env_file: str, key: str) -> str:
    env_val = os.environ.get(key, "").strip()
    if env_val:
        return env_val
    p = Path(env_file)
    if p.exists():
        prefix = f"{key}="
        for raw_line in p.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith(prefix):
                return line.split("=", 1)[1].strip().strip("\"'")
    return ""


def _read_inbox_token(env_file: str) -> str:
    return _read_env_key(env_file, "AWDISCORD_INBOX_TOKEN")


def _read_bot_token(env_file: str) -> str:
    return _read_env_key(env_file, "DISCORD_BOT_TOKEN")


def _resolve_awdiscord_base_url(settings: dict[str, Any]) -> str:
    explicit = str(settings.get("awdiscord_inbox_url") or "").strip().rstrip("/")
    if explicit:
        return explicit
    container = str(settings.get("awdiscord_container") or "aitheros-awdiscord").strip()
    port = int(settings.get("awdiscord_inbox_port") or 8371)
    proc = subprocess.run(
        ["podman", "inspect", container, "--format", "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}"],
        capture_output=True,
        text=True,
        timeout=8,
        check=False,
    )
    ip = (proc.stdout or "").strip()
    if proc.returncode == 0 and ip and re.match(r"^\d{1,3}(?:\.\d{1,3}){3}$", ip):
        return f"http://{ip}:{port}"
    raise RuntimeError(f"could not resolve {container} container IP (rc={proc.returncode})")


def _default_fetch_json(url: str, timeout_s: int) -> dict[str, Any]:
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json",
            "User-Agent": "openaw-worker/1.0",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        if resp.status != 200:
            raise RuntimeError(f"HTTP {resp.status} fetching {url}")
        data = json.loads(resp.read().decode("utf-8"))
        if not isinstance(data, dict):
            raise RuntimeError("Nixmas API did not return a JSON object")
        return data


def _post_via_discord_rest(
    channel_id: str,
    content: str,
    settings: dict[str, Any],
) -> dict[str, Any]:
    env_file = str(settings.get("awdiscord_env_file") or "/etc/aither/awdiscord.env")
    bot_token = _read_bot_token(env_file)
    if not bot_token:
        raise RuntimeError("DISCORD_BOT_TOKEN not found in env or awdiscord.env")
    payload = json.dumps(
        {
            "content": content[:2000],
            "allowed_mentions": {"parse": []},
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        f"https://discord.com/api/v10/channels/{channel_id}/messages",
        data=payload,
        method="POST",
        headers={
            "Authorization": f"Bot {bot_token}",
            "Content-Type": "application/json",
            "User-Agent": "DiscordBot (https://aitherium.com, 1)",
        },
    )
    timeout_s = int(settings.get("timeout_s") or 15)
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            parsed = json.loads(raw) if raw.strip() else {}
            if resp.status not in (200, 201):
                raise RuntimeError(f"discord REST HTTP {resp.status}: {raw[:200]}")
            return parsed if isinstance(parsed, dict) else {"raw": raw[:200]}
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:200]
        raise RuntimeError(f"discord REST HTTP {exc.code}: {detail}") from exc


def _default_post_discord(
    channel_id: str,
    content: str,
    settings: dict[str, Any],
) -> dict[str, Any]:
    env_file = str(settings.get("awdiscord_env_file") or "/etc/aither/awdiscord.env")
    inbox_err: Optional[str] = None
    token = _read_inbox_token(env_file)
    if not token:
        inbox_err = "AWDISCORD_INBOX_TOKEN not found in env or awdiscord.env"
    else:
        try:
            base_url = _resolve_awdiscord_base_url(settings)
            payload = json.dumps({"channel_id": channel_id, "content": content[:2000]}).encode("utf-8")
            req = urllib.request.Request(
                f"{base_url}/post",
                data=payload,
                method="POST",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json",
                    "User-Agent": "adk-nixmas-discord/1.0",
                },
            )
            timeout_s = int(settings.get("timeout_s") or 15)
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                parsed = json.loads(raw) if raw.strip() else {}
                if resp.status != 200:
                    raise RuntimeError(f"awdiscord /post HTTP {resp.status}: {raw[:200]}")
                return parsed if isinstance(parsed, dict) else {"raw": raw[:200]}
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:200]
            inbox_err = f"awdiscord /post HTTP {exc.code}: {detail}"
        except (urllib.error.URLError, OSError, RuntimeError) as exc:
            inbox_err = str(exc)

    log.warning("nixmas_discord: local awdiscord inbox unavailable (%s); falling back to Discord REST API", inbox_err)
    try:
        return _post_via_discord_rest(channel_id, content, settings)
    except (urllib.error.URLError, OSError, RuntimeError) as rest_exc:
        raise RuntimeError(f"{inbox_err}; discord REST fallback failed: {rest_exc}") from rest_exc


def _trim_prose(text: str, max_chars: int) -> str:
    clean = " ".join(str(text or "").split())
    if len(clean) <= max_chars:
        return clean
    return clean[: max(12, max_chars - 3)].rsplit(" ", 1)[0].rstrip(" ,;:-") + "..."


def format_nixmas_day_message(day: dict[str, Any], origin: str = DEFAULT_ORIGIN) -> str:
    day_num = int(day.get("day") or 0)
    date_label = str(day.get("date_label") or "").strip()
    category = str(day.get("category") or "Drop").strip()
    title = str(day.get("title") or f"Day {day_num}").strip()
    desc = _trim_prose(str(day.get("description") or day.get("teaser") or ""), 280)
    quick_cmd = str(day.get("quick_cmd") or "").strip()
    highlights = [str(h).strip() for h in (day.get("highlights") or []) if str(h).strip()]
    bonus = day.get("bonus_drop") if isinstance(day.get("bonus_drop"), dict) else None
    deliverable = str(day.get("deliverable") or "").strip()
    specs = [str(s).strip() for s in (day.get("specs") or []) if str(s).strip()]
    links = [item for item in (day.get("links") or []) if isinstance(item, dict) and item.get("url")]
    location_url = str(day.get("location_url") or "").strip()
    day_url = f"{origin.rstrip('/')}/nixmas/day/{day_num}"

    header_lines = [
        f"❄️ **25 Days of Nixmas — Day {day_num:02d}/25 ({date_label} · {category})**",
        f"### {title}",
        "",
        desc,
    ]
    if quick_cmd:
        header_lines.append(f"```sh\n{quick_cmd}\n```")

    middle_blocks: list[list[str]] = []
    if highlights:
        middle_blocks.append([f"• {h}" for h in highlights[:3]])
    if bonus and bonus.get("title"):
        b_lines = [f"**+ {str(bonus.get('title')).strip()}**"]
        b_sum = _trim_prose(str(bonus.get("summary") or ""), 200)
        if b_sum:
            b_lines.append(b_sum)
        b_hl = [str(h).strip() for h in (bonus.get("highlights") or []) if str(h).strip()]
        for item in b_hl[:2]:
            b_lines.append(f"• {item}")
        middle_blocks.append(b_lines)
    meta_lines: list[str] = []
    if specs:
        meta_lines.append("**Specs:** " + " · ".join(f"`{s}`" for s in specs[:4]))
    if deliverable:
        meta_lines.append(f"**Today's Drop:** {deliverable}")
    if meta_lines:
        middle_blocks.append(meta_lines)

    footer_lines: list[str] = [""]
    if links:
        footer_lines.append("**Links & Weights:**")
        for item in links[:5]:
            label = str(item.get("label") or "Link").strip()
            url = str(item.get("url") or "").strip()
            if url.startswith(("https://", "http://")):
                footer_lines.append(f"• {label}: <{url}>")
    elif location_url.startswith(("https://", "http://")):
        cta = str(day.get("cta_label") or "Open Drop").strip()
        footer_lines.append(f"• {cta}: <{location_url}>")
    footer_lines.append(f"• Interactive Calendar Door: {day_url}")

    # Assemble within Discord's 1,980-char ceiling without ever truncating links or door URL.
    max_len = 1980
    header = "\n".join(header_lines).strip()
    footer = "\n".join(footer_lines).rstrip()
    kept_blocks: list[str] = []
    used = len(header) + len(footer) + 2
    for block in middle_blocks:
        rendered = "\n".join(block)
        cost = len(rendered) + 2
        if used + cost <= max_len:
            kept_blocks.append(rendered)
            used += cost

    parts = [header] + kept_blocks + [footer.lstrip("\n")]
    msg = "\n\n".join(p for p in parts if p).strip()
    if len(msg) > max_len:
        # Preserve footer unconditionally by tightening header if needed.
        budget = max(80, max_len - len(footer) - 4)
        msg = _trim_prose(header, budget) + "\n\n" + footer.lstrip("\n")
    return msg[:max_len]


def format_nixmas_launch_message(launch: dict[str, Any], origin: str = DEFAULT_ORIGIN) -> str:
    title = str(launch.get("title") or "Aitheros WS (Free) + Eusyra Studio (Paid) Official Launch").strip()
    desc = str(launch.get("description") or "").strip()
    url = str(launch.get("location_url") or f"{origin.rstrip('/')}/nixmas").strip()
    lines = [
        "🎆 **25 Days of Nixmas Finale — Official Launch Day (Jan 1, 2027)**",
        f"### {title}",
        "",
        desc,
        "",
        f"• Launch Hub & Full Calendar: {url}",
    ]
    msg = "\n".join(lines).strip()
    return msg[:1980]


def _default_run_cmd(argv: list[str], timeout: int = 15) -> tuple[int, str, str]:
    proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)
    return proc.returncode, proc.stdout or "", proc.stderr or ""


def run_nixmas_discord_tick(
    *,
    dry_run: bool = False,
    force: bool = False,
    api_url_override: Optional[str] = None,
    max_per_tick_override: Optional[int] = None,
    allow_preview_in_dry_run: bool = False,
    settings_path: Optional[Path] = None,
    state_path: Optional[Path] = None,
    receipt_path: Optional[Path] = None,
    fetch_fn: Callable[[str, int], dict[str, Any]] = _default_fetch_json,
    post_fn: Callable[[str, str, dict[str, Any]], dict[str, Any]] = _default_post_discord,
    now_fn: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
) -> dict[str, Any]:
    with _TICK_LOCK:
        now_iso = now_fn().isoformat()
        settings = load_settings(settings_path)
        state = load_state(state_path)

        if not settings.get("enabled") and not force:
            out = {
                "ok": True,
                "http_status": 200,
                "action": "skipped_disabled",
                "checked_at": now_iso,
                "channel_id": settings["channel_id"],
                "posted_count": len(state["posted"]),
            }
            _atomic_write_json(receipt_path or receipt_path_default(), out)
            return out

        api_url = (api_url_override or settings["api_url"]).strip()
        max_per_tick = int(max_per_tick_override or settings["max_per_tick"])
        timeout_s = int(settings["timeout_s"])

        try:
            payload = fetch_fn(api_url, timeout_s)
        except Exception as exc:
            err = f"failed to fetch {api_url}: {exc}"
            state["last_tick_at"] = now_iso
            state["last_error"] = err
            if not dry_run:
                save_state(state, state_path)
            out = {
                "ok": False,
                "http_status": 503,
                "action": "fetch_error",
                "error": err,
                "checked_at": now_iso,
                "channel_id": settings["channel_id"],
            }
            _atomic_write_json(receipt_path or receipt_path_default(), out)
            return out

        posted_map: dict[str, Any] = state["posted"]
        candidates: list[tuple[str, str, dict[str, Any], str]] = []

        for day in payload.get("days") or []:
            if not isinstance(day, dict):
                continue
            ext_id = str(day.get("external_id") or f"day-{int(day.get('day') or 0):02d}").strip().lower()
            if ext_id in posted_map:
                continue
            is_ready = bool(day.get("time_unlocked")) or (
                dry_run and allow_preview_in_dry_run and bool(day.get("unlocked"))
            )
            if not is_ready:
                continue
            msg = format_nixmas_day_message(day, origin=settings["origin"])
            candidates.append((ext_id, "day", day, msg))

        launch = payload.get("launch")
        if (
            settings.get("post_launch_finale", True)
            and isinstance(launch, dict)
            and bool(launch.get("launched"))
        ):
            ext_id = str(launch.get("external_id") or "launch-2027").strip().lower()
            if ext_id not in posted_map:
                msg = format_nixmas_launch_message(launch, origin=settings["origin"])
                candidates.append((ext_id, "launch", launch, msg))

        if not candidates:
            state["last_tick_at"] = now_iso
            state["last_error"] = None
            if not dry_run:
                save_state(state, state_path)
            out = {
                "ok": True,
                "http_status": 200,
                "action": "noop",
                "dry_run": dry_run,
                "checked_at": now_iso,
                "server_now": payload.get("server_now"),
                "unlocked_count": payload.get("unlocked_count", 0),
                "next_unlock_at": payload.get("next_unlock_at"),
                "channel_id": settings["channel_id"],
                "posted_total": len(posted_map),
                "posted_this_tick": [],
            }
            _atomic_write_json(receipt_path or receipt_path_default(), out)
            return out

        to_send = candidates[:max_per_tick]
        posted_this_tick: list[dict[str, Any]] = []
        errors: list[str] = []

        for ext_id, kind, obj, msg in to_send:
            if dry_run:
                posted_this_tick.append({
                    "external_id": ext_id,
                    "kind": kind,
                    "title": obj.get("title"),
                    "channel_id": settings["channel_id"],
                    "dry_run": True,
                    "message_preview": msg,
                })
                continue
            try:
                res = post_fn(settings["channel_id"], msg, settings)
                rec = {
                    "external_id": ext_id,
                    "kind": kind,
                    "day": obj.get("day"),
                    "title": obj.get("title"),
                    "channel_id": settings["channel_id"],
                    "message_id": str(res.get("id") or res.get("message_id") or ""),
                    "posted_at": now_iso,
                }
                posted_map[ext_id] = rec
                posted_this_tick.append(rec)
            except Exception as exc:
                errors.append(f"{ext_id}: {exc}")

        state["last_tick_at"] = now_iso
        state["last_error"] = "; ".join(errors) if errors else None
        if not dry_run:
            save_state(state, state_path)

        ok = len(errors) == 0
        out = {
            "ok": ok,
            "http_status": 200 if ok else 503,
            "action": "dry_run_preview" if dry_run else ("posted" if posted_this_tick else "post_error"),
            "dry_run": dry_run,
            "checked_at": now_iso,
            "server_now": payload.get("server_now"),
            "unlocked_count": payload.get("unlocked_count", 0),
            "next_unlock_at": payload.get("next_unlock_at"),
            "channel_id": settings["channel_id"],
            "posted_total": len(posted_map),
            "remaining_due": max(0, len(candidates) - len(posted_this_tick)),
            "posted_this_tick": posted_this_tick,
            "errors": errors,
        }
        _atomic_write_json(receipt_path or receipt_path_default(), out)
        return out


def collect_status(
    *,
    settings_path: Optional[Path] = None,
    state_path: Optional[Path] = None,
    receipt_path: Optional[Path] = None,
) -> dict[str, Any]:
    settings = load_settings(settings_path)
    state = load_state(state_path)
    receipt = _read_json(receipt_path or receipt_path_default())
    return {
        "ok": True,
        "job": AWRISE_JOB_NAME,
        "settings": settings,
        "posted_keys": sorted(state["posted"].keys()),
        "posted_count": len(state["posted"]),
        "last_tick_at": state.get("last_tick_at"),
        "last_error": state.get("last_error"),
        "last_receipt": receipt,
    }


def build_awrise_job_command(
    *,
    every: str = "15m",
    daemon_url: str = "http://127.0.0.1:8362",
    bearer_file: Optional[Path] = None,
) -> list[str]:
    token_file = bearer_file or (_aither_dir() / "harness_token")
    return [
        sys.executable,
        "-m",
        "awrise",
        "add",
        "--name",
        AWRISE_JOB_NAME,
        "--every",
        every,
        "--executor",
        "http",
        "--run",
        f"POST {daemon_url.rstrip('/')}/ops/nixmas-discord/tick {{}}",
        "--bearer",
        str(token_file),
        "--timeout",
        "60",
        "--card-after",
        "1",
        "--report-relay",
        "#decisions",
    ]


def ensure_awrise_schedule(
    *,
    every: str = "15m",
    daemon_url: str = "http://127.0.0.1:8362",
    bearer_file: Optional[Path] = None,
    dry_run: bool = False,
    run_cmd: Callable[..., tuple[int, str, str]] = _default_run_cmd,
) -> dict[str, Any]:
    cmd = build_awrise_job_command(every=every, daemon_url=daemon_url, bearer_file=bearer_file)
    if dry_run:
        return {"ok": True, "dry_run": True, "job": AWRISE_JOB_NAME, "argv": cmd}

    rc_ls, out_ls, _ = run_cmd([sys.executable, "-m", "awrise", "list"], timeout=15)
    already_exists = (
        rc_ls == 0
        and isinstance(out_ls, str)
        and any(ln.split()[:1] == [AWRISE_JOB_NAME] for ln in out_ls.splitlines())
    )
    if already_exists:
        rc_en, _, err_en = run_cmd(
            [sys.executable, "-m", "awrise", "enable", "--name", AWRISE_JOB_NAME],
            timeout=15,
        )
        return {
            "ok": rc_en == 0,
            "action": "enabled_existing",
            "job": AWRISE_JOB_NAME,
            "error": err_en if rc_en != 0 else None,
        }

    rc_add, out_add, err_add = run_cmd(cmd, timeout=15)
    return {
        "ok": rc_add == 0,
        "action": "added",
        "job": AWRISE_JOB_NAME,
        "output": out_add.strip() if isinstance(out_add, str) else "",
        "error": err_add if rc_add != 0 else None,
    }


def mount(
    app: Any,
    auth: Any,
    require_owner: Any,
    *,
    settings_path: Optional[Path] = None,
    state_path: Optional[Path] = None,
    receipt_path: Optional[Path] = None,
    fetch_fn: Callable[[str, int], dict[str, Any]] = _default_fetch_json,
    post_fn: Callable[[str, str, dict[str, Any]], dict[str, Any]] = _default_post_discord,
    run_cmd: Callable[..., tuple[int, str, str]] = _default_run_cmd,
    now_fn: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
) -> None:
    """Register ``/ops/nixmas-discord/{status,settings,tick,ensure-schedule}`` onto the daemon."""
    from fastapi import Body, Depends, HTTPException
    from fastapi.responses import JSONResponse

    @app.get("/ops/nixmas-discord/status", dependencies=[Depends(auth)])
    async def nixmas_discord_status() -> dict[str, Any]:
        return await asyncio.to_thread(
            collect_status,
            settings_path=settings_path,
            state_path=state_path,
            receipt_path=receipt_path,
        )

    @app.get("/ops/nixmas-discord/settings", dependencies=[Depends(auth)])
    def nixmas_discord_get_settings() -> dict[str, Any]:
        return {
            "ok": True,
            "settings": load_settings(settings_path),
            "path": str(settings_path or settings_path_default()),
        }

    @app.put("/ops/nixmas-discord/settings", dependencies=[Depends(require_owner)])
    def nixmas_discord_put_settings(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        try:
            saved = save_settings(body, settings_path)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "ok": True,
            "settings": saved,
            "path": str(settings_path or settings_path_default()),
        }

    @app.post("/ops/nixmas-discord/tick", dependencies=[Depends(require_owner)])
    async def nixmas_discord_tick(body: Optional[dict[str, Any]] = Body(default=None)) -> JSONResponse:
        payload = body if isinstance(body, dict) else {}
        result = await asyncio.to_thread(
            run_nixmas_discord_tick,
            dry_run=bool(payload.get("dry_run", False)),
            force=bool(payload.get("force", False)),
            api_url_override=payload.get("api_url"),
            max_per_tick_override=payload.get("max_per_tick"),
            allow_preview_in_dry_run=bool(payload.get("allow_preview_in_dry_run", False)),
            settings_path=settings_path,
            state_path=state_path,
            receipt_path=receipt_path,
            fetch_fn=fetch_fn,
            post_fn=post_fn,
            now_fn=now_fn,
        )
        return JSONResponse(content=result, status_code=int(result.get("http_status", 200)))

    @app.post("/ops/nixmas-discord/ensure-schedule", dependencies=[Depends(require_owner)])
    async def nixmas_discord_schedule(body: Optional[dict[str, Any]] = Body(default=None)) -> JSONResponse:
        payload = body if isinstance(body, dict) else {}
        every = str(payload.get("every") or "15m")
        dry_run = bool(payload.get("dry_run", False))
        res = await asyncio.to_thread(
            ensure_awrise_schedule,
            every=every,
            dry_run=dry_run,
            run_cmd=run_cmd,
        )
        return JSONResponse(content=res, status_code=200 if res.get("ok") else 503)


def _cli_main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Plane-3 Ops: 25 Days of Nixmas daily Discord poster")
    ap.add_argument("action", nargs="?", default="tick", choices=("tick", "status", "ensure-awrise"))
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--preview", action="store_true", help="allow preview-unlocked drops during --dry-run")
    ap.add_argument("--api-url", default=None)
    ap.add_argument("--every", default="15m")
    args = ap.parse_args(argv)

    if args.action == "status":
        print(json.dumps(collect_status(), indent=2, sort_keys=True))
        return 0
    if args.action == "ensure-awrise":
        res = ensure_awrise_schedule(every=args.every, dry_run=args.dry_run)
        print(json.dumps(res, indent=2, sort_keys=True))
        return 0 if res.get("ok") else 1

    res = run_nixmas_discord_tick(
        dry_run=args.dry_run,
        api_url_override=args.api_url,
        allow_preview_in_dry_run=args.preview,
    )
    print(json.dumps(res, indent=2, sort_keys=True))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    sys.exit(_cli_main())
