"""Idle-session TTL eviction and awrise capacity protection in awsh SessionManager."""

from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

from adk.harnesses import manager as mgr_mod
from adk.harnesses.session import SessionConfig, SessionState


class _FakeSession:
    def __init__(self, sid: str, *, state: str = SessionState.IDLE, owner: str = "", title: str = "", last_activity: float = 0.0):
        self.id = sid
        self.state = state
        self.config = SessionConfig(harness="awdk", owner=owner, title=title)
        self.created_at = last_activity or time.time()
        self.last_activity = self.created_at
        self.stopped = False

    def stop(self) -> None:
        self.stopped = True
        self.state = SessionState.EXITED

    def info(self) -> dict:
        return {"id": self.id, "state": self.state, "created_at": self.created_at, "owner": self.config.owner}


def test_evict_idle_stops_expired_awrise_and_general_sessions_but_keeps_busy(monkeypatch):
    monkeypatch.setattr(mgr_mod, "AWRISE_IDLE_TTL_SECONDS", 600.0)
    monkeypatch.setattr(mgr_mod, "IDLE_TTL_SECONDS", 1800.0)
    now = 10_000.0
    m = mgr_mod.SessionManager()
    s_old_awrise = _FakeSession("a1", state=SessionState.IDLE, owner="awrise", title="fix wake: x", last_activity=now - 700)
    s_fresh_awrise = _FakeSession("a2", state=SessionState.IDLE, owner="awrise", title="fix wake: y", last_activity=now - 100)
    s_busy_awrise = _FakeSession("a3", state=SessionState.BUSY, owner="awrise", title="fix wake: z", last_activity=now - 5000)
    s_old_user = _FakeSession("u1", state=SessionState.IDLE, owner="owner", title="chat", last_activity=now - 2000)
    s_fresh_user = _FakeSession("u2", state=SessionState.IDLE, owner="owner", title="chat", last_activity=now - 900)
    for s in (s_old_awrise, s_fresh_awrise, s_busy_awrise, s_old_user, s_fresh_user):
        m._sessions[s.id] = s

    evicted = m.evict_idle(now=now)
    assert evicted == 2
    assert s_old_awrise.stopped and s_old_awrise.state == SessionState.EXITED
    assert s_old_user.stopped and s_old_user.state == SessionState.EXITED
    assert not s_fresh_awrise.stopped and s_fresh_awrise.state == SessionState.IDLE
    assert not s_busy_awrise.stopped and s_busy_awrise.state == SessionState.BUSY
    assert not s_fresh_user.stopped and s_fresh_user.state == SessionState.IDLE


def test_check_capacity_evicts_oldest_idle_awrise_session_before_refusing(monkeypatch):
    monkeypatch.setattr(mgr_mod, "MAX_SESSIONS", 2)
    monkeypatch.setattr(mgr_mod, "AWRISE_IDLE_TTL_SECONDS", 3600.0)
    monkeypatch.setattr(mgr_mod, "IDLE_TTL_SECONDS", 3600.0)
    now = time.time()
    m = mgr_mod.SessionManager()
    s_old = _FakeSession("aw1", state=SessionState.IDLE, owner="awrise", title="[awrise:job1]", last_activity=now - 60)
    s_user = _FakeSession("u1", state=SessionState.IDLE, owner="owner", title="interactive", last_activity=now - 30)
    m._sessions = {"aw1": s_old, "u1": s_user}

    # Capacity is full (2/2), so _check_capacity must evict the oldest idle awrise session instead of raising.
    m._check_capacity()
    assert s_old.stopped and s_old.state == SessionState.EXITED
    assert not s_user.stopped

    # If remaining live sessions are non-awrise and full, it still enforces MAX_SESSIONS cleanly.
    s_user2 = _FakeSession("u2", state=SessionState.BUSY, owner="owner", title="busy", last_activity=now)
    m._sessions["u2"] = s_user2
    with pytest.raises(mgr_mod.ManagerError, match="session limit reached"):
        m._check_capacity()
