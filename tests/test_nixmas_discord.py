"""Tests for Plane-3 Ops: 25 Days of Nixmas daily Discord poster."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import pytest

from adk.harnesses import nixmas_discord as nd


def _sample_payload(*, day1_unlocked: bool = False, day2_unlocked: bool = False, launched: bool = False) -> dict:
    return {
        "source": "nixmas-2026",
        "server_now": "2026-12-07T16:05:00Z",
        "preview_mode": False,
        "total_days": 25,
        "unlocked_count": int(day1_unlocked) + int(day2_unlocked),
        "next_unlock_at": "2026-12-08T16:00:00Z",
        "launch": {
            "external_id": "launch-2027",
            "title": "Aitheros WS (Free) + Eusyra Studio (Paid) Official Launch",
            "description": "Official launch day.",
            "location_url": "https://www.openaw.org/nixmas",
            "launched": launched,
        },
        "days": [
            {
                "day": 1,
                "external_id": "day-01",
                "date_label": "Dec 7",
                "category": "Launch",
                "teaser": "AitherZeal 35B v2 open-weight drop",
                "title": "25 Days of Nixmas Begins — AitherZeal 35B v2" if day1_unlocked else "Day 1 · Sealed Drop",
                "description": "Open weights live now." if day1_unlocked else "",
                "deliverable": "60s Trailer + Weights" if day1_unlocked else "",
                "location_url": "https://huggingface.co/Aitherium/AitherZeal-35B-v2-PTQ1_0-MoTE" if day1_unlocked else "",
                "cta_label": "Get AitherZeal 35B v2" if day1_unlocked else "",
                "specs": ["8.81 GiB 256E", "5.21 GiB WebGPU"] if day1_unlocked else [],
                "links": [{"label": "HF Weights", "url": "https://huggingface.co/Aitherium/AitherZeal-35B-v2-PTQ1_0-MoTE"}] if day1_unlocked else [],
                "unlocked": day1_unlocked,
                "time_unlocked": day1_unlocked,
            },
            {
                "day": 2,
                "external_id": "day-02",
                "date_label": "Dec 8",
                "category": "OS",
                "teaser": "One command from Windows to awnix.",
                "title": "Goodbye Windows, Hello awnix" if day2_unlocked else "Day 2 · Sealed Drop",
                "description": "Drop into awnix." if day2_unlocked else "",
                "deliverable": "45s Short" if day2_unlocked else "",
                "location_url": "https://aitherium.com/" if day2_unlocked else "",
                "cta_label": "Meet awnix" if day2_unlocked else "",
                "specs": [],
                "links": [],
                "unlocked": day2_unlocked,
                "time_unlocked": day2_unlocked,
            },
        ],
    }


def test_sealed_schedule_is_strict_noop(tmp_path: Path) -> None:
    sent: list[tuple[str, str]] = []
    res = nd.run_nixmas_discord_tick(
        settings_path=tmp_path / "s.json",
        state_path=tmp_path / "st.json",
        receipt_path=tmp_path / "r.json",
        fetch_fn=lambda url, t: _sample_payload(day1_unlocked=False),
        post_fn=lambda cid, msg, s: (sent.append((cid, msg)) or {"id": "m1"}),
        now_fn=lambda: datetime(2026, 12, 7, 13, 0, tzinfo=timezone.utc),
    )
    assert res["ok"] is True
    assert res["http_status"] == 200
    assert res["action"] == "noop"
    assert sent == []


def test_posts_once_when_unlocked_and_stays_idempotent(tmp_path: Path) -> None:
    sent: list[tuple[str, str]] = []
    sp, stp, rp = tmp_path / "s.json", tmp_path / "st.json", tmp_path / "r.json"

    res1 = nd.run_nixmas_discord_tick(
        settings_path=sp,
        state_path=stp,
        receipt_path=rp,
        fetch_fn=lambda url, t: _sample_payload(day1_unlocked=True),
        post_fn=lambda cid, msg, s: (sent.append((cid, msg)), {"id": "12345"})[1],
        now_fn=lambda: datetime(2026, 12, 7, 16, 5, tzinfo=timezone.utc),
    )
    assert res1["ok"] is True
    assert res1["action"] == "posted"
    assert len(sent) == 1
    assert sent[0][0] == nd.DEFAULT_CHANNEL_ID
    assert "Day 01/25" in sent[0][1]
    assert "AitherZeal 35B v2" in sent[0][1]
    assert "https://www.openaw.org/nixmas/day/1" in sent[0][1]

    # Second tick must not double-post
    res2 = nd.run_nixmas_discord_tick(
        settings_path=sp,
        state_path=stp,
        receipt_path=rp,
        fetch_fn=lambda url, t: _sample_payload(day1_unlocked=True),
        post_fn=lambda cid, msg, s: (sent.append((cid, msg)), {"id": "99999"})[1],
        now_fn=lambda: datetime(2026, 12, 7, 16, 20, tzinfo=timezone.utc),
    )
    assert res2["ok"] is True
    assert res2["action"] == "noop"
    assert len(sent) == 1


def test_fails_closed_503_when_discord_post_errors(tmp_path: Path) -> None:
    def boom(cid: str, msg: str, s: dict) -> dict:
        raise RuntimeError("awdiscord unreachable")

    res = nd.run_nixmas_discord_tick(
        settings_path=tmp_path / "s.json",
        state_path=tmp_path / "st.json",
        receipt_path=tmp_path / "r.json",
        fetch_fn=lambda url, t: _sample_payload(day1_unlocked=True),
        post_fn=boom,
    )
    assert res["ok"] is False
    assert res["http_status"] == 503
    assert res["posted_total"] == 0
    assert any("awdiscord unreachable" in e for e in res["errors"])


def test_settings_validation_rejects_bad_channel() -> None:
    with pytest.raises(ValueError):
        nd.validate_settings({"channel_id": "not-a-snowflake"})


def test_format_nixmas_day_message_scannable_and_never_truncates_links() -> None:
    dense_day = {
        "day": 3,
        "date_label": "Dec 9",
        "category": "Inference",
        "title": "awzeal v1.0.0 + Zero-Python 3-Plane Rust Core",
        "description": "A" * 600,
        "quick_cmd": "curl -fsSL https://a30.sh/awzeal | sh",
        "highlights": [
            "--laptop-8gb mode — 7.76 GiB total RAM+VRAM",
            "Lossless spec-decode — 236 MiB MTP drafter",
            "Multi-arch native — x86_64 & ARM64 Quadlets",
        ],
        "bonus_drop": {
            "title": "Zero-Python 3-Plane Rust Core",
            "summary": "Evicted Python from the hot path with 98.6x less core RAM.",
            "highlights": [
                "Plane 1 awzeal-d — 174.37 tok/s RTX 5090 B=1",
                "Plane 2 aither-trustd — 11.07 MiB RSS",
            ],
        },
        "deliverable": "awzeal v1.0.0 + 3-Plane Rust Core",
        "specs": ["174.37 tok/s B=1", "98.6x Less RAM", "x86_64 + ARM64"],
        "links": [
            {"label": f"Link {i}", "url": f"https://example.com/item-{i}"}
            for i in range(1, 12)
        ],
    }
    msg = nd.format_nixmas_day_message(dense_day)
    assert len(msg) <= 1980
    assert "curl -fsSL https://a30.sh/awzeal | sh" in msg
    assert "• --laptop-8gb mode" in msg
    assert "**+ Zero-Python 3-Plane Rust Core**" in msg
    assert "**Links & Weights:**" in msg
    assert "https://example.com/item-5" in msg
    assert "https://example.com/item-6" not in msg
    assert msg.endswith("• Interactive Calendar Door: https://www.openaw.org/nixmas/day/3")


def test_default_post_discord_falls_back_to_rest_when_container_masked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    env_file = tmp_path / "awdiscord.env"
    env_file.write_text(
        "AWDISCORD_INBOX_TOKEN=inbox-tok\nDISCORD_BOT_TOKEN=bot-tok-test\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("AWDISCORD_INBOX_TOKEN", raising=False)
    monkeypatch.delenv("DISCORD_BOT_TOKEN", raising=False)
    monkeypatch.setattr(
        nd,
        "_resolve_awdiscord_base_url",
        lambda _s: (_ for _ in ()).throw(RuntimeError("could not resolve aitheros-awdiscord container IP (rc=125)")),
    )

    captured: list[tuple[str, dict, dict]] = []

    class _FakeResp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self) -> bytes:
            return json.dumps({"id": "9876543210"}).encode("utf-8")

    def _fake_urlopen(req, timeout=15):
        captured.append((req.full_url, dict(req.header_items()), json.loads(req.data.decode("utf-8"))))
        return _FakeResp()

    monkeypatch.setattr(nd.urllib.request, "urlopen", _fake_urlopen)

    settings = {**nd.DEFAULT_SETTINGS, "awdiscord_env_file": str(env_file)}
    res = nd._default_post_discord("1579478671020924990", "Day 06 test drop", settings)
    assert res["id"] == "9876543210"
    assert len(captured) == 1
    url, headers, body = captured[0]
    assert url == "https://discord.com/api/v10/channels/1579478671020924990/messages"
    assert headers.get("Authorization") == "Bot bot-tok-test"
    assert body == {"content": "Day 06 test drop", "allowed_mentions": {"parse": []}}


def test_default_post_discord_fails_closed_when_both_inbox_and_bot_token_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_file = tmp_path / "empty.env"
    env_file.write_text("# empty\n", encoding="utf-8")
    monkeypatch.delenv("AWDISCORD_INBOX_TOKEN", raising=False)
    monkeypatch.delenv("DISCORD_BOT_TOKEN", raising=False)

    settings = {**nd.DEFAULT_SETTINGS, "awdiscord_env_file": str(env_file)}
    with pytest.raises(RuntimeError, match="discord REST fallback failed"):
        nd._default_post_discord("1579478671020924990", "Day 06 test drop", settings)
