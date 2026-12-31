"""Bidirectional cross-mesh Decision Card sync (spoke <-> owner hub).

Ensures cards raised on any spoke machine (laptop, secondary workstation, cluster
node) appear on the hub (phone app, ``/decide``, ``#decisions`` relay, hub desktop)
and that answers made on ANY surface (phone, hub desktop, Discord, relay, or spoke
desktop) converge everywhere and deliver into the raising session's steer mailbox.

Stdlib only; never raises from ``sync_once``.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import threading
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Optional

from adk.decisions import relay_post
from adk.decisions.store import (
    STATUS_OPEN,
    DecisionCard,
    DecisionOption,
    DecisionSource,
    DecisionStore,
)

logger = logging.getLogger(__name__)

Opener = Callable[[urllib.request.Request, float], "tuple[int, str]"]
SYNC_TIMEOUT_SECONDS = float(os.getenv("AITHER_DECISIONS_SYNC_TIMEOUT", "10"))
MESH_SYNC_INTERVAL_SECONDS = float(os.getenv("AITHER_DECISIONS_MESH_SYNC_INTERVAL", "20"))
HUB_MIRROR_PREFIX = "hub-mirror:"
_OFF = ("0", "false", "no", "off")


def _http_json(
    method: str,
    url: str,
    *,
    token: str,
    body: Optional[dict[str, Any]] = None,
    opener: Optional[Opener] = None,
    timeout: float = SYNC_TIMEOUT_SECONDS,
) -> tuple[int, Any]:
    raw = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=raw, method=method)
    req.add_header("Accept", "application/json")
    req.add_header("User-Agent", relay_post.RELAY_USER_AGENT)
    if body is not None:
        req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    fn = opener or relay_post._default_opener
    status, text = fn(req, timeout)
    try:
        parsed = json.loads(text) if text else {}
    except ValueError:
        parsed = {"raw": text[:200]}
    return status, parsed


def _card_from_hub_dict(raw: dict[str, Any]) -> Optional[DecisionCard]:
    hid = str(raw.get("id") or "").strip()
    title = str(raw.get("title") or "").strip()
    if not hid or not title:
        return None
    opts: list[DecisionOption] = []
    for o in raw.get("options") or []:
        if not isinstance(o, dict) or not o.get("key"):
            continue
        opts.append(
            DecisionOption(
                key=str(o.get("key") or ""),
                label=str(o.get("label") or o.get("key") or ""),
                consequence=str(o.get("consequence") or ""),
                recommended=bool(o.get("recommended")),
            )
        )
    src_raw = raw.get("source") if isinstance(raw.get("source"), dict) else {}
    src = DecisionSource(
        session_id=str(src_raw.get("session_id") or ""),
        agent=str(src_raw.get("agent") or raw.get("raised_by") or "mesh-hub"),
        cwd=str(src_raw.get("cwd") or ""),
        pid=0,
        session_pid=0,
    )
    return DecisionCard(
        id=hid,
        title=title,
        summary=str(raw.get("summary") or ""),
        detail=str(raw.get("detail") or ""),
        kind=str(raw.get("kind") or "decision"),
        urgency=str(raw.get("urgency") or "normal"),
        options=opts,
        default_key=str(raw.get("default_key") or raw.get("default") or ""),
        facts=[str(f) for f in (raw.get("facts") or []) if str(f).strip()][:20],
        source=src,
        dedupe_key=f"{HUB_MIRROR_PREFIX}{hid}",
        created_at=float(raw.get("created_at") or 0.0) or 0.0,
        deadline=float(raw["deadline"]) if raw.get("deadline") else None,
    )


def _upsert_local_hub_mirror(store: DecisionStore, raw: dict[str, Any]) -> bool:
    """Write or update a hub-originated open card locally without re-notifying the hub."""
    card = _card_from_hub_dict(raw)
    if card is None:
        return False
    existing = store.get(card.id)
    if existing is not None:
        return False
    # Write directly into the store directory with the hub's exact card id.
    store_path = Path(store.path)
    store_path.mkdir(parents=True, exist_ok=True)
    target = store_path / f"{card.id}.json"
    if target.exists():
        return False
    tmp = store_path / f".{card.id}.json.tmp"
    tmp.write_text(json.dumps(card.to_dict(), indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, target)
    return True


def sync_once(
    *,
    store: Optional[DecisionStore] = None,
    url: Optional[str] = None,
    token: Optional[str] = None,
    opener: Optional[Opener] = None,
    pull_hub_cards: bool = True,
    max_hub_mirrors: int = 25,
) -> dict[str, Any]:
    """Run one idempotent bidirectional sync pass between this host and the mesh hub."""
    base = (relay_post.hub_url() if url is None else url).rstrip("/")
    if not base:
        return {"ok": True, "status": "skipped_hub_disabled"}
    bearer = relay_post.hub_token() if token is None else token
    if not bearer:
        return {"ok": False, "status": "skipped_no_bearer"}

    st = store or DecisionStore()
    store_dir = Path(st.path)
    links = relay_post.load_mesh_links(store_dir)
    origin = relay_post.card_origin()

    pushed_new: list[str] = []
    pushed_answers: list[str] = []
    pulled_answers: list[str] = []
    pulled_mirrors: list[str] = []
    closed_mirrors: list[str] = []
    errors: list[str] = []

    # 1. Fetch hub open cards + recent history FIRST so hub hosts never self-mirror
    try:
        local_open = st.list(status=STATUS_OPEN)
    except OSError as exc:
        return {"ok": False, "status": "error", "error": str(exc)}

    try:
        st_open, data_open = _http_json(
            "GET", f"{base}?status=open&order=queue&limit=100",
            token=bearer, opener=opener,
        )
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "status": "offline",
            "pushed_new": pushed_new,
            "error": f"hub unreachable: {exc}",
        }
    if st_open >= 400 or not isinstance(data_open, dict):
        return {
            "ok": False,
            "status": "error",
            "pushed_new": pushed_new,
            "error": f"hub GET open HTTP {st_open}",
        }
    hub_open_list = [c for c in (data_open.get("decisions") or []) if isinstance(c, dict)]
    hub_by_id: dict[str, dict[str, Any]] = {
        str(c["id"]): c for c in hub_open_list if c.get("id")
    }

    # 2. Push any unmirrored local open spoke cards UP to the hub (skip cards already on hub)
    for card in local_open:
        dedupe = str(getattr(card, "dedupe_key", "") or "").strip()
        if dedupe.startswith((HUB_MIRROR_PREFIX, "mesh:")):
            continue
        if card.id in hub_by_id:
            continue
        if card.id in links and links[card.id].get("hub_id"):
            continue
        err = relay_post.mirror_to_hub(
            card, opener=opener, url=base, token=bearer, store_dir=store_dir, check_self_hub=False
        )
        if err is None:
            pushed_new.append(card.id)
        elif not err.startswith("off:"):
            errors.append(f"push:{card.id}:{err}")

    # Reload links after pushes
    links = relay_post.load_mesh_links(store_dir)

    # Also fetch recent closed/all cards so answers made on phone/hub settle local cards
    try:
        st_all, data_all = _http_json(
            "GET", f"{base}?status=all&limit=100",
            token=bearer, opener=opener,
        )
        if st_all < 400 and isinstance(data_all, dict):
            for c in data_all.get("decisions") or []:
                if isinstance(c, dict) and c.get("id"):
                    hub_by_id.setdefault(str(c["id"]), c)
    except Exception as exc:  # noqa: BLE001
        errors.append(f"fetch_history:{exc}")

    # Index hub cards by dedupe_key too (repairs missing .mesh-links.json)
    hub_by_dedupe: dict[str, dict[str, Any]] = {
        str(c.get("dedupe_key")): c
        for c in hub_by_id.values()
        if isinstance(c.get("dedupe_key"), str) and c.get("dedupe_key")
    }
    links_dirty = False
    for card in local_open:
        if card.id not in links:
            expected_key = f"mesh:{origin}:{card.id}"
            matched = hub_by_dedupe.get(expected_key)
            if matched and matched.get("id"):
                links[card.id] = {
                    "hub_id": str(matched["id"]),
                    "origin": origin,
                    "direction": "spoke",
                }
                links_dirty = True

    # 3. Reconcile linked cards BOTH ways (hub answers -> local; local answers -> hub)
    for local_id, meta in list(links.items()):
        hub_id = str(meta.get("hub_id") or "").strip()
        if not hub_id:
            continue
        local_card = st.get(local_id)
        if local_card is None:
            continue
        hub_card = hub_by_id.get(hub_id)
        if hub_card is None and local_card.is_open:
            # Fetch individual hub card if it aged past the recent-100 window
            try:
                st_one, one = _http_json(
                    "GET", f"{base}/{urllib.parse.quote(hub_id, safe='')}",
                    token=bearer, opener=opener,
                )
                if st_one < 400 and isinstance(one, dict):
                    hub_card = one.get("decision") if isinstance(one.get("decision"), dict) else one
            except Exception as exc:  # noqa: BLE001
                errors.append(f"get_hub:{hub_id}:{exc}")
                continue
        if not isinstance(hub_card, dict):
            continue

        hub_status = str(hub_card.get("status") or "").strip().lower()
        if local_card.is_open and hub_status != "open":
            # Owner answered or cancelled on phone / hub desktop / relay!
            try:
                if hub_status == "answered" and hub_card.get("answer"):
                    raw_via = hub_card.get("answered_surface") or hub_card.get("answered_via")
                    via = str(raw_via or "hub")
                    st.answer(
                        local_id,
                        str(hub_card["answer"]),
                        note=str(hub_card.get("answer_note") or ""),
                        via=f"mesh:{via}",
                        deliver=True,
                    )
                    pulled_answers.append(f"{local_id}<-{hub_id}:{hub_card['answer']}")
                else:
                    st.cancel(
                        local_id,
                        note=str(hub_card.get("answer_note") or f"closed on hub ({hub_status})"),
                    )
                    closed_mirrors.append(f"{local_id}<-{hub_id}:{hub_status}")
            except Exception as exc:  # noqa: BLE001
                errors.append(f"apply_hub_state:{local_id}:{exc}")
        elif not local_card.is_open and hub_status == "open":
            # Owner answered or cancelled locally on this spoke -> propagate UP to hub!
            try:
                if local_card.status == "answered" and local_card.answer:
                    st_ans, _ = _http_json(
                        "POST",
                        f"{base}/{urllib.parse.quote(hub_id, safe='')}/answer",
                        token=bearer,
                        body={
                            "choice": local_card.answer,
                            "note": local_card.answer_note or "",
                            "via": f"mesh:{origin}",
                        },
                        opener=opener,
                    )
                    if st_ans < 400:
                        pushed_answers.append(f"{local_id}->{hub_id}:{local_card.answer}")
                    else:
                        errors.append(f"push_answer:{hub_id}:HTTP {st_ans}")
                elif local_card.status == "cancelled":
                    note_txt = str(local_card.answer_note or "")
                    # Never cancel the surviving hub mirror when local RC006 withdrew the duplicate
                    if "reconciled [RC006]" in note_txt and hub_id in note_txt:
                        continue
                    st_can, _ = _http_json(
                        "POST",
                        f"{base}/{urllib.parse.quote(hub_id, safe='')}/cancel",
                        token=bearer,
                        body={"note": note_txt or f"cancelled on {origin}"},
                        opener=opener,
                    )
                    if st_can < 400:
                        pushed_answers.append(f"{local_id}->{hub_id}:cancelled")
            except Exception as exc:  # noqa: BLE001
                errors.append(f"push_state:{hub_id}:{exc}")

    # 4. Pull hub-originated open cards DOWN so local awdesk shows hub/other-node cards too
    if pull_hub_cards:
        known_hub_ids = {str(m.get("hub_id") or "") for m in links.values()}
        mirrored_count = 0
        for raw in hub_open_list:
            if mirrored_count >= max_hub_mirrors:
                break
            hid = str(raw.get("id") or "").strip()
            if not hid or hid in known_hub_ids:
                continue
            dkey = str(raw.get("dedupe_key") or "")
            if dkey.startswith(f"mesh:{origin}:"):
                continue
            # Only mirror actionable cards (with options or credential/blocked)
            opts = raw.get("options") or []
            kind = str(raw.get("kind") or "decision").lower()
            if not opts and kind not in ("credential", "blocked"):
                continue
            if _upsert_local_hub_mirror(st, raw):
                links[hid] = {"hub_id": hid, "origin": "hub", "direction": "hub"}
                links_dirty = True
                pulled_mirrors.append(hid)
                mirrored_count += 1

    if links_dirty:
        try:
            relay_post.save_mesh_links(links, store_dir)
        except OSError as exc:
            logger.debug("failed to persist mesh links: %s", exc)

    return {
        "ok": True,
        "status": "synced",
        "hub_url": base,
        "hub_open_count": len(hub_open_list),
        "pushed_new": pushed_new,
        "pushed_answers": pushed_answers,
        "pulled_answers": pulled_answers,
        "pulled_mirrors": pulled_mirrors,
        "closed_mirrors": closed_mirrors,
        "errors": errors,
    }


def start_mesh_sync_sweep(
    interval_s: Optional[float] = None,
    *,
    pull_hub_cards: bool = False,
) -> Any:
    """Continuously run :func:`sync_once` on a daemon thread so spoke cards reach
    the Hub (Fairies, phone, other desktops) and answers return within seconds.

    Off when ``AITHER_DECISIONS_MESH_SYNC=0`` or under pytest. Never raises.
    """
    if os.environ.get("AITHER_DECISIONS_MESH_SYNC", "1").strip().lower() in _OFF:
        return None
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return None
    every = max(5.0, float(interval_s or MESH_SYNC_INTERVAL_SECONDS))
    stop = threading.Event()

    def _loop() -> None:
        while not stop.is_set():
            try:
                sync_once(pull_hub_cards=pull_hub_cards)
            except Exception as exc:  # noqa: BLE001 - one bad pass must not end the sweep
                logger.warning("decision mesh sync sweep pass failed: %s", type(exc).__name__)
            stop.wait(every)

    thread = threading.Thread(target=_loop, name="decision-mesh-sync-sweep", daemon=True)
    thread.stop = stop  # type: ignore[attr-defined]
    thread.start()
    return thread


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Bidirectional cross-mesh Decision Card sync")
    parser.add_argument(
        "--no-pull-mirrors",
        action="store_true",
        help="Only mirror local cards and reconcile answers",
    )
    parser.add_argument("--hub-url", default="", help="Override hub decisions API URL")
    args = parser.parse_args(argv)
    res = sync_once(
        url=(args.hub_url.strip() or None),
        pull_hub_cards=not args.no_pull_mirrors,
    )
    print(json.dumps(res, indent=2))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
