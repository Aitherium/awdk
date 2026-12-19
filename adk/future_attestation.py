"""Cryptographic PR and Git commit attestation helpers for verified futures dossiers.

Formats ``VerifiedFuturesDossier`` dictionaries into canonical Git commit trailers
and Markdown PR attestation blocks, and verifies ``X-Aither-Verified-Receipt``
headers against the local ``awmodel.receipts.ReceiptLedger`` (failing closed on
signature tampering or prefix mismatch, and reporting structural validity when a
receipt is not indexed on the verifying host).
"""

from __future__ import annotations

import logging
import re
from typing import Any, Mapping, Sequence

logger = logging.getLogger("adk.future_attestation")

_RECEIPT_TRAILER_RE = re.compile(
    r"^\s*(?:[>*`-]+\s*)?X-Aither-Verified-Receipt:\s*([^\s:`]+):([^\s`]+)\s*$",
    re.MULTILINE | re.IGNORECASE,
)
_WINNER_TRAILER_RE = re.compile(
    r"^\s*(?:[>*`-]+\s*)?X-Aither-Future-Winner:\s*(.+?)\s*$",
    re.MULTILINE | re.IGNORECASE,
)
_BLOCKED_TRAILER_RE = re.compile(
    r"^\s*(?:[>*`-]+\s*)?X-Aither-MicroSec-Blocked:\s*(\d+)\s*$",
    re.MULTILINE | re.IGNORECASE,
)
_HEX_TOKEN_RE = re.compile(r"^[0-9a-fA-F]{8,128}$")


def _extract_futures(dossier: Mapping[str, Any]) -> list[dict[str, Any]]:
    raw = dossier.get("futures")
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return []
    return [dict(item) for item in raw if isinstance(item, Mapping)]


def _select_primary_future(
    dossier: Mapping[str, Any],
    futures: Sequence[Mapping[str, Any]],
) -> Mapping[str, Any] | None:
    rec_id = dossier.get("recommended_id")
    if rec_id:
        for item in futures:
            if str(item.get("id", "")) == str(rec_id):
                return item
    for item in futures:
        if str(item.get("verdict", "")) == "VERIFIED_PASS":
            return item
    for item in futures:
        if str(item.get("receipt_key", "")).strip():
            return item
    return futures[0] if futures else None


def _resolve_receipt_pair(
    dossier: Mapping[str, Any],
    futures: Sequence[Mapping[str, Any]],
) -> tuple[str, str]:
    primary = _select_primary_future(dossier, futures)
    candidates: list[Mapping[str, Any]] = []
    if primary is not None:
        candidates.append(primary)
    candidates.extend(f for f in futures if f is not primary)

    for item in candidates:
        rkey = str(item.get("receipt_key") or "").strip()
        rsig = str(item.get("receipt_signature") or "").strip()
        if rkey:
            return rkey, (rsig[:16] if rsig else "unsigned")

    top_key = str(dossier.get("receipt_key") or "").strip()
    top_sig = str(dossier.get("receipt_signature") or "").strip()
    if top_key:
        return top_key, (top_sig[:16] if top_sig else "unsigned")
    return "none", "unsigned"


def _count_blocked(dossier: Mapping[str, Any], futures: Sequence[Mapping[str, Any]]) -> int:
    if "blocked_count" in dossier and dossier["blocked_count"] is not None:
        try:
            return max(0, int(dossier["blocked_count"]))
        except (TypeError, ValueError) as exc:
            logger.debug("Invalid blocked_count in dossier, recounting: %s", exc)
    return sum(1 for item in futures if str(item.get("verdict", "")) == "REJECTED_MICROSEC")


def _count_tested(dossier: Mapping[str, Any], futures: Sequence[Mapping[str, Any]]) -> int:
    if "tested_count" in dossier and dossier["tested_count"] is not None:
        try:
            return max(0, int(dossier["tested_count"]))
        except (TypeError, ValueError) as exc:
            logger.debug("Invalid tested_count in dossier, recounting: %s", exc)
    return sum(1 for item in futures if bool(item.get("tested")))


def _escape_md_cell(text: str, *, limit: int = 120) -> str:
    cleaned = " ".join((text or "").replace("|", "/").split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(8, limit - 3)].rstrip() + "..."


def format_git_trailers(dossier: dict[str, Any]) -> str:
    """Emit canonical Aither Git commit trailers for a verified futures dossier."""
    futures = _extract_futures(dossier)
    receipt_id, sig_prefix = _resolve_receipt_pair(dossier, futures)
    primary = _select_primary_future(dossier, futures)

    rec_id_raw = dossier.get("recommended_id")
    rec_id = str(rec_id_raw).strip() if rec_id_raw else "none"
    posterior_prob = 0.0
    if rec_id != "none" and primary is not None:
        try:
            posterior_prob = float(primary.get("posterior_prob", 0.0))
        except (TypeError, ValueError):
            posterior_prob = 0.0
    posterior_pct = f"{posterior_prob * 100.0:.1f}"
    wm_plane = str(dossier.get("wm_plane") or "unknown").strip() or "unknown"
    blocked_count = _count_blocked(dossier, futures)

    lines = [
        f"X-Aither-Verified-Receipt: {receipt_id}:{sig_prefix}",
        f"X-Aither-Future-Winner: {rec_id} (posterior={posterior_pct}%, plane={wm_plane})",
        f"X-Aither-MicroSec-Blocked: {blocked_count}",
    ]
    return "\n".join(lines)


def format_pr_attestation(dossier: dict[str, Any]) -> str:
    """Emit a clean Markdown PR attestation block with empirical evidence & signed receipt."""
    futures = _extract_futures(dossier)
    imagined_count = int(dossier.get("imagined_count") or len(futures))
    tested_count = _count_tested(dossier, futures)
    blocked_count = _count_blocked(dossier, futures)
    rec_id_raw = dossier.get("recommended_id")
    rec_id = str(rec_id_raw).strip() if rec_id_raw else "none"
    wm_plane = str(dossier.get("wm_plane") or "unknown").strip() or "unknown"
    goal = _escape_md_cell(str(dossier.get("goal") or ""), limit=180)
    latency_ms = float(dossier.get("total_latency_ms") or 0.0)
    receipt_id, sig_prefix = _resolve_receipt_pair(dossier, futures)
    trailers = format_git_trailers(dossier)

    lines: list[str] = [
        "### Aither Empirical Future Verification Attestation",
        "",
        (
            f"- **Goal:** {goal or 'n/a'}\n"
            f"- **Summary:** {imagined_count} imagined, {tested_count} tested, "
            f"{blocked_count} MicroSec-blocked | **Winner:** `{rec_id}` | "
            f"**Plane:** `{wm_plane}` | **Latency:** {latency_ms:.1f}ms\n"
            f"- **Signed Receipt:** `{receipt_id}` (sig prefix: `{sig_prefix}`)"
        ),
        "",
        "| Future | Verdict | Prior -> Posterior (Delta) | MicroSec | What Worked / Failed |",
        "| --- | --- | --- | --- | --- |",
    ]

    if not futures:
        lines.append("| _none_ | `EMPTY` | 0.0% -> 0.0% (+0.0pp) | n/a | No candidates tested |")
    else:
        for item in futures:
            fid = str(item.get("id") or "unknown")
            label = f"**`{fid}`** (winner)" if fid == rec_id else f"`{fid}`"
            verdict = str(item.get("verdict") or "UNKNOWN")
            prior = float(item.get("prior_prob") or 0.0) * 100.0
            post = float(item.get("posterior_prob") or 0.0) * 100.0
            delta = post - prior
            prob_str = f"{prior:.1f}% -> {post:.1f}% ({delta:+.1f}pp)"
            ms_verdict = str(item.get("microsec_verdict") or "ALLOW")

            worked = [str(x) for x in (item.get("what_worked") or []) if str(x).strip()]
            failed = [str(x) for x in (item.get("what_failed") or []) if str(x).strip()]
            notes: list[str] = []
            if worked:
                notes.append("Worked: " + "; ".join(worked[:3]))
            if failed:
                notes.append("Failed: " + "; ".join(failed[:3]))
            note_cell = _escape_md_cell(" | ".join(notes) or "n/a", limit=140)
            lines.append(f"| {label} | `{verdict}` | {prob_str} | `{ms_verdict}` | {note_cell} |")

    lines.extend(["", "```text", trailers, "```"])
    return "\n".join(lines)


def _lookup_ledger_receipt(
    receipt_id: str,
    *,
    ledger_path: str | None = None,
) -> tuple[dict[str, Any] | None, bool, bool]:
    """Return ``(entry, signature_valid, ledger_available)`` for ``receipt_id``.

    Fails closed when a matching key exists in the ledger with an invalid or tampered
    signature instead of pretending it was unindexed.
    """
    try:
        from awmodel.receipts import ReceiptLedger  # type: ignore[import-not-found]
    except ImportError as exc:
        logger.debug("awmodel.receipts unavailable during attestation verify: %s", exc)
        return None, False, False

    ledger = ReceiptLedger(ledger_path=ledger_path)
    exact = ledger.lookup(receipt_id)
    if exact is not None:
        return exact, True, True

    # Scan ledger entries to distinguish tampered receipts from unindexed ones
    # and to support shortened receipt_id prefixes.
    try:
        entries = ledger.list_receipts(limit=10000)
    except OSError as exc:
        logger.debug("receipt ledger scan failed: %s", exc)
        return None, False, True

    for entry in entries:
        key = str(entry.get("key") or "")
        if key == receipt_id or (len(receipt_id) >= 8 and key.startswith(receipt_id)):
            return entry, bool(entry.get("signature_valid")), True
    return None, False, True


def verify_pr_attestation(
    text: str,
    *,
    ledger_path: str | None = None,
) -> dict[str, Any]:
    """Extract and verify ``X-Aither-Verified-Receipt`` from a PR body or commit message."""
    body = text or ""
    match = _RECEIPT_TRAILER_RE.search(body)
    winner_match = _WINNER_TRAILER_RE.search(body)
    blocked_match = _BLOCKED_TRAILER_RE.search(body)
    winner_raw = winner_match.group(1).strip() if winner_match else ""
    blocked_count = int(blocked_match.group(1)) if blocked_match else None

    if not match:
        return {
            "ok": False,
            "status": "missing_trailer",
            "structurally_valid": False,
            "ledger_verified": False,
            "receipt_id": "",
            "sig_prefix": "",
            "future_winner": winner_raw,
            "microsec_blocked": blocked_count,
            "error": "No X-Aither-Verified-Receipt trailer found",
        }

    receipt_id = match.group(1).strip()
    sig_prefix = match.group(2).strip()
    structurally_valid = bool(_HEX_TOKEN_RE.match(receipt_id) and _HEX_TOKEN_RE.match(sig_prefix))
    if not structurally_valid:
        return {
            "ok": False,
            "status": "invalid_format",
            "structurally_valid": False,
            "ledger_verified": False,
            "receipt_id": receipt_id,
            "sig_prefix": sig_prefix,
            "future_winner": winner_raw,
            "microsec_blocked": blocked_count,
            "error": "Receipt ID or signature prefix is missing or non-hex",
        }

    entry, sig_valid, ledger_available = _lookup_ledger_receipt(receipt_id, ledger_path=ledger_path)
    if entry is None:
        return {
            "ok": True,
            "status": (
                "structurally_valid_unindexed"
                if ledger_available
                else "structurally_valid_no_ledger"
            ),
            "structurally_valid": True,
            "ledger_verified": False,
            "receipt_id": receipt_id,
            "sig_prefix": sig_prefix,
            "future_winner": winner_raw,
            "microsec_blocked": blocked_count,
        }

    if not sig_valid:
        return {
            "ok": False,
            "status": "tampered_receipt",
            "structurally_valid": True,
            "ledger_verified": False,
            "receipt_id": receipt_id,
            "sig_prefix": sig_prefix,
            "future_winner": winner_raw,
            "microsec_blocked": blocked_count,
            "error": "Local ledger receipt failed cryptographic signature verification",
        }

    actual_sig = str(entry.get("signature") or "").strip().lower()
    if not actual_sig.startswith(sig_prefix.lower()):
        return {
            "ok": False,
            "status": "signature_mismatch",
            "structurally_valid": True,
            "ledger_verified": False,
            "receipt_id": receipt_id,
            "sig_prefix": sig_prefix,
            "future_winner": winner_raw,
            "microsec_blocked": blocked_count,
            "error": "Signature prefix does not match verified ledger receipt",
        }

    return {
        "ok": True,
        "status": "verified_ledger",
        "structurally_valid": True,
        "ledger_verified": True,
        "receipt_id": str(entry.get("key") or receipt_id),
        "sig_prefix": sig_prefix,
        "future_winner": winner_raw,
        "microsec_blocked": blocked_count,
        "future_id": str(entry.get("future_id") or ""),
        "verdict": str(entry.get("verdict") or ""),
        "posterior_prob": float(entry.get("posterior_prob") or 0.0),
        "signer": str(entry.get("signer") or ""),
        "created_at": str(entry.get("created_at") or ""),
    }
