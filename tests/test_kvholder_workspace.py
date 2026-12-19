"""The workspace relay: holders sign in as workspace devices; the public listener is narrow."""

from __future__ import annotations

import json
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from adk import kvholder as kv
from adk import kvholder_net as net
from adk import kvholder_workspace as kw
from adk.kvholder_page import HOLDER_JS

pytest.importorskip("numpy")  # the Python holder's math
ed = pytest.importorskip("cryptography.hazmat.primitives.asymmetric.ed25519")


def _free_port() -> int:
    import socket

    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def _pub_hex(priv) -> str:
    from cryptography.hazmat.primitives import serialization as ser

    return priv.public_key().public_bytes(ser.Encoding.Raw, ser.PublicFormat.Raw).hex()


class _Identity:
    """Stands in for GET /v1/nodes/seal-keys: status + the owner's device keys."""

    def __init__(self):
        self.status, self.keys = 200, {}

    def __call__(self):
        if self.status == 0:
            raise OSError("identity down")
        return self.status, dict(self.keys)


@pytest.fixture()
def ws_relay(tmp_path):
    ep, wp, pp = _free_port(), _free_port(), _free_port()
    master = "master-" + str(time.time_ns())
    r, servers = net.start_relay(
        master, ("127.0.0.1", ep), ("127.0.0.1", wp), public_addr=("127.0.0.1", pp)
    )
    ident = _Identity()
    keys = kw.SealKeys(fetch=ident)
    grants = kw.Grants(tmp_path / "grants.json")
    gate = kw.DeviceGate({"127.0.0.1"}, keys, grants)
    r.device_gate = gate
    fold = ed.Ed25519PrivateKey.generate()
    ident.keys["kvh-fold"] = _pub_hex(fold)
    keys.refresh()
    yield {
        "relay": r,
        "master": master,
        "ep": ep,
        "wp": wp,
        "pp": pp,
        "ident": ident,
        "keys": keys,
        "grants": grants,
        "gate": gate,
        "fold": fold,
    }
    net.stop_relay(r, servers)


def _dial(env, priv, device_id="kvh-fold", relay_id="127.0.0.1", once=True, hello=None):
    h = kv.KVHolder(8 << 20, device="pytest-" + device_id)
    sign = hello or (lambda: kw.sign_hello(priv, relay_id, device_id))
    url = f"ws://127.0.0.1:{env['pp']}/holder"
    if once:
        return net.dial_holder(url, "", h, once=True, sign=sign)
    t = threading.Thread(
        target=net.dial_holder, args=(url, "", h), kwargs={"sign": sign}, daemon=True
    )
    t.start()
    return t


def _wait(pred, timeout=10.0):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.05)
    return False


def test_allowed_device_attaches_over_the_public_listener(ws_relay):
    env = ws_relay
    env["grants"].set("kvh-fold", True, max_mb=64)
    _dial(env, env["fold"], once=False)
    assert _wait(lambda: env["relay"].holder is not None)
    assert env["relay"].holders[0].session == "dev:kvh-fold"
    assert env["relay"].holders[0].max_bytes == 8 << 20  # lends 8 MB, under the 64 MB cap
    snap = kw.snapshot(env["relay"], env["gate"], "wss://kv.test/holder")
    assert snap["swarm"]["holders"][0]["device_id"] == "kvh-fold"
    assert env["master"] not in json.dumps(snap)  # never a token in what awsh/awdesk read


def test_owner_cap_bounds_what_a_device_lends(ws_relay):
    env = ws_relay
    env["grants"].set("kvh-fold", True, max_mb=4)
    _dial(env, env["fold"], once=False)  # offers 8 MB
    assert _wait(lambda: env["relay"].holder is not None)
    assert env["relay"].holders[0].max_bytes == 4 << 20


def test_device_not_allowed_is_refused_and_listed_pending(ws_relay):
    env = ws_relay
    assert _dial(env, env["fold"]) == 1
    assert env["relay"].holder is None
    env["grants"].reload()
    assert env["grants"].devices["kvh-fold"]["lend"] is False  # the owner sees it asked


def test_unknown_key_wrong_relay_and_old_hello_are_refused(ws_relay):
    env = ws_relay
    env["grants"].set("kvh-fold", True)
    stranger = ed.Ed25519PrivateKey.generate()
    assert _dial(env, stranger) == 1  # same id, a key the workspace does not list
    assert _dial(env, env["fold"], device_id="kvh-other") == 1  # not enrolled
    assert _dial(env, env["fold"], relay_id="evil.example") == 1  # signed for another relay
    old = kw.sign_hello(env["fold"], "127.0.0.1", "kvh-fold")
    old["ts"] -= 10 * 60
    assert _dial(env, None, hello=lambda: old) == 1
    assert env["relay"].holder is None


def test_a_captured_hello_cannot_be_replayed(ws_relay):
    env = ws_relay
    env["grants"].set("kvh-fold", True)
    hello = kw.sign_hello(env["fold"], "127.0.0.1", "kvh-fold")
    ok, why = env["gate"].admit(dict(hello))
    assert ok == "kvh-fold", why
    assert env["gate"].admit(dict(hello)) == (None, "replayed hello")


def test_public_listener_serves_only_the_holder(ws_relay):
    env = ws_relay
    base = f"http://127.0.0.1:{env['pp']}"
    assert b"holder.js" in urllib.request.urlopen(base + "/", timeout=5).read()
    for asset in ("/holder.js", "/state.js"):  # everything the page loads
        assert urllib.request.urlopen(base + asset, timeout=5).status == 200
    for route in ("/status", "/swarm", "/join", "/swarm/join"):
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(base + route, timeout=5)
        assert e.value.code == 404, route
    # the loopback listener still answers /status for local tools
    local = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{env['wp']}/status").read())
    assert local["attached"] is False


def test_master_token_is_refused_on_the_public_listener(ws_relay):
    env = ws_relay
    h = kv.KVHolder(1 << 20)
    assert net.dial_holder(f"ws://127.0.0.1:{env['pp']}/holder", env["master"], h, once=True) == 1
    assert env["relay"].holder is None


def test_deny_and_workspace_removal_revoke_an_attached_device(ws_relay):
    env = ws_relay
    env["grants"].set("kvh-fold", True)
    _dial(env, env["fold"], once=False)
    assert _wait(lambda: env["relay"].holder is not None)
    env["ident"].status = 0  # identity outage: nothing is revoked on a blink
    env["keys"].refresh()
    assert kw.sweep(env["relay"], env["gate"]) == []
    env["grants"].set("kvh-fold", False)  # the owner denies it
    assert kw.sweep(env["relay"], env["gate"]) == ["kvh-fold"]
    assert env["relay"].holder is None


def test_removed_from_workspace_is_revoked(ws_relay):
    env = ws_relay
    env["grants"].set("kvh-fold", True)
    _dial(env, env["fold"], once=False)
    assert _wait(lambda: env["relay"].holder is not None)
    env["ident"].keys.clear()  # adk devices rm kvh-fold
    env["keys"].refresh()
    assert kw.sweep(env["relay"], env["gate"]) == ["kvh-fold"]
    assert env["relay"].holder is None


def test_stale_keys_stop_new_sign_ins(ws_relay, monkeypatch):
    env = ws_relay
    env["grants"].set("kvh-fold", True)
    monkeypatch.setattr(kw, "KEYS_STALE_S", -1.0)
    ok, why = env["gate"].admit(kw.sign_hello(env["fold"], "127.0.0.1", "kvh-fold"))
    assert ok is None and "not a device" in why


def test_pair_link_carries_no_relay_secret():
    link = kw.pair_link(
        "wss://kv.aitherium.com/holder", "https://idp.aitherium.com", "ABC234", "kvh-fold", 2048
    )
    assert link.startswith("aitherkv://pair?") and "c=ABC234" in link and "d=kvh-fold" in link


NODE = shutil.which("node")
APP = Path(__file__).resolve().parents[1] / "android" / "aither" / "assets"


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_app_device_key_signs_in_and_holder_js_attaches(ws_relay, tmp_path):
    """The Android app's engine: kvdevice.js (WebCrypto Ed25519) signs, holder.js dials in."""
    env = ws_relay
    env["grants"].set("kvh-node", True)
    (tmp_path / "holder.js").write_text(HOLDER_JS, encoding="utf-8")
    shutil.copy2(APP / "kvdevice.js", tmp_path / "kvdevice.js")
    script = tmp_path / "run.js"
    script.write_text(
        "const K = require('./holder.js'), D = require('./kvdevice.js');\n"
        "const m = new Map();\n"
        "const store = {get: async (k) => m.get(k), put: async (k, v) => m.set(k, v)};\n"
        "(async () => {\n"
        "  const dev = await D.open(store, globalThis.crypto.subtle);\n"
        "  console.log('PUB ' + dev.publicHex);\n"
        "  await new Promise((r) => process.stdin.once('data', r));\n"
        "  const h = new K.Holder(new K.CpuEngine(), 16 * 1048576, 'kvh-node');\n"
        f"  K.connect('ws://127.0.0.1:{env['pp']}/holder', '', h, {{\n"
        "    hello: () => dev.hello('127.0.0.1', 'kvh-node'),\n"
        "    attached: () => console.log('ATTACHED'),\n"
        "    error: (e) => { console.log('ERR ' + e); process.exit(3); }});\n"
        "  setTimeout(() => process.exit(0), 60000);\n"
        "})();\n",
        encoding="utf-8",
    )
    proc = subprocess.Popen(
        [NODE, str(script)],
        cwd=tmp_path,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        line = proc.stdout.readline().strip()
        assert line.startswith("PUB "), line
        env["ident"].keys["kvh-node"] = line[4:]  # the pairing put this key in the workspace
        env["keys"].refresh()
        proc.stdin.write("go\n")
        proc.stdin.flush()
        assert proc.stdout.readline().strip() == "ATTACHED"
        assert _wait(lambda: env["relay"].holder is not None)
        assert env["relay"].holders[0].session == "dev:kvh-node"
    finally:
        proc.kill()
        proc.communicate(timeout=10)


def test_seal_keys_fall_back_to_per_device_reads_when_the_search_fails(monkeypatch):
    from adk import devices

    pub = "ab" * 32
    calls = []

    def fake(method, path="", **kw):
        calls.append(path)
        if path == "/seal-keys":
            return 503, "directory search starved", None, ""
        if path == "/kvh-fold":
            return 200, "", {"node_id": "kvh-fold", "seal_pubkey": pub}, ""
        return 404, "", None, ""

    monkeypatch.setattr(devices, "request_nodes", fake)
    assert kw.fetch_seal_keys(lambda: ["kvh-fold", "kvh-gone"]) == (200, {"kvh-fold": pub})
    assert calls == ["/seal-keys", "/kvh-fold", "/kvh-gone"]
    # an outage on any read is an outage, never a shorter authoritative list
    monkeypatch.setattr(
        devices,
        "request_nodes",
        lambda m, p="", **k: (503, "", None, "") if p != "/kvh-fold" else (200, "", {}, ""),
    )
    assert kw.fetch_seal_keys(lambda: ["kvh-fold"])[0] != 200
    assert kw.fetch_seal_keys(None)[0] == 503  # nothing allowed: no per-device reads


def test_awsh_tools_read_the_swarm_and_can_only_revoke(tmp_path, monkeypatch):
    from adk.harnesses import kvholder_tools as kt

    monkeypatch.setenv("AITHER_KVHOLDER_GRANTS", str(tmp_path / "grants.json"))
    monkeypatch.setenv("AITHER_KVHOLDER_WORKSPACE_STATUS", str(tmp_path / "ws.json"))
    tools = {t["name"]: t["fn"] for t in kt.TOOLS}
    assert "error" in tools["awsh_kvholder_workspace"]({})  # relay not running: says so
    (tmp_path / "ws.json").write_text(json.dumps({"updated": time.time(), "swarm": {}}))
    assert tools["awsh_kvholder_workspace"]({})["stale"] is False
    kw.Grants().set("kvh-fold", True)
    assert tools["awsh_kvholder_workspace_deny"]({"device_id": "kvh-fold"})["lend"] is False
    assert kw.Grants().allowed("kvh-fold") is False
    assert not any("allow" in n for n in tools)  # lending is switched on by the owner only


def _household(env, rows, status=200):
    fake = {"status": status, "rows": rows}
    hh = kw.Household(fetch=lambda: (fake["status"], dict(fake["rows"])))
    hh.refresh()
    env["gate"].household = hh
    return fake, hh


def _child(env, kv_lend, revoked=False):
    child = ed.Ed25519PrivateKey.generate()
    env["ident"].keys["fdev_kid"] = _pub_hex(child)
    env["keys"].refresh()
    row = {"device_id": "fdev_kid", "profile_kind": "child", "kv_lend": kv_lend, "revoked": revoked}
    return child, row


def test_child_device_lends_only_when_the_owner_switched_kv_lend_on(ws_relay):
    env = ws_relay
    child, row = _child(env, kv_lend=False)
    env["grants"].set("fdev_kid", True)  # a local allow does NOT override the household switch
    fake, hh = _household(env, {"fdev_kid": row})
    hello = lambda: kw.sign_hello(child, "127.0.0.1", "fdev_kid")  # noqa: E731
    ok, why = env["gate"].admit(hello())
    assert ok is None and "child" in why
    fake["rows"]["fdev_kid"] = {**row, "kv_lend": True}
    hh.refresh()
    assert env["gate"].admit(hello())[0] == "fdev_kid"
    fake["rows"]["fdev_kid"] = {**row, "kv_lend": True, "revoked": True}
    hh.refresh()
    assert env["gate"].admit(hello())[0] is None


def test_household_switch_off_revokes_an_attached_child(ws_relay):
    env = ws_relay
    child, row = _child(env, kv_lend=True)
    fake, hh = _household(env, {"fdev_kid": row})
    _dial(env, child, device_id="fdev_kid", once=False)
    assert _wait(lambda: env["relay"].holder is not None)
    fake["status"] = 503  # registry outage: nothing is revoked
    hh.refresh()
    assert kw.sweep(env["relay"], env["gate"]) == []
    fake["status"], fake["rows"] = 200, {"fdev_kid": {**row, "kv_lend": False}}
    hh.refresh()
    assert kw.sweep(env["relay"], env["gate"]) == ["fdev_kid"]
    assert env["relay"].holder is None


def test_household_device_is_refused_while_the_registry_cannot_vouch(ws_relay, monkeypatch):
    env = ws_relay
    child, row = _child(env, kv_lend=True)
    _household(env, {"fdev_kid": row})
    monkeypatch.setattr(kw, "KEYS_STALE_S", -1.0)  # registry answer too old
    ok, why = env["gate"].may_lend("fdev_kid")
    assert not ok and "unreachable" in why


def test_mesh_admit_network_refuses_a_child_unless_the_owner_enabled_it(ws_relay):
    """The --mesh-admit path applies the same owner decision as the public listener."""
    from adk import kvholder_mesh as mesh

    env = ws_relay
    child, row = _child(env, kv_lend=False)
    fake, hh = _household(env, {"fdev_kid": row})
    door = mesh.Door(env["relay"], env["wp"], ["127.0.0.0/8"], name="t")
    try:
        signed = kw.sign_hello(child, "127.0.0.1", "fdev_kid")
        assert door.request("127.0.0.1", "kid", "a" * 64, signed)[1]["status"] == "pending"
        fake["rows"]["fdev_kid"] = {**row, "kv_lend": True}
        hh.refresh()
        signed = kw.sign_hello(child, "127.0.0.1", "fdev_kid")
        assert door.request("127.0.0.1", "kid", "b" * 64, signed)[1]["status"] == "approved"
    finally:
        door.close()


def test_registry_outage_refuses_every_new_admission_but_keeps_attached(ws_relay):
    """A child phone paired under any id cannot slip in while the household registry is down."""
    env = ws_relay
    env["grants"].set("kvh-fold", True)  # locally allowed, no household row
    fake, hh = _household(env, {})
    _dial(env, env["fold"], once=False)
    assert _wait(lambda: env["relay"].holder is not None)  # registry up: admitted
    fake["status"] = 503
    hh.at = 0.0  # the last good answer is too old: an outage
    hh.refresh()
    ok, why = env["gate"].admit(kw.sign_hello(env["fold"], "127.0.0.1", "kvh-fold"))
    assert ok is None and "unreachable" in why  # NEW sign-in refused
    assert kw.sweep(env["relay"], env["gate"]) == []  # the attached one stays


def test_serve_accepts_hellos_for_its_public_host_and_tailnet_address_only(ws_relay, monkeypatch):
    """The relay ids are built as `workspace serve` builds them at startup."""
    from adk import kvholder_mesh

    # this host's own addresses must not decide the test (it may itself be 100.64.0.31)
    monkeypatch.setattr(kvholder_mesh, "relay_ids", lambda: {"localhost", "127.0.0.1"})
    env = ws_relay
    env["grants"].set("kvh-fold", True)
    env["gate"].relay_ids = kw.serve_relay_ids("kv.aitherium.com", "100.64.0.31")
    for relay_id in ("100.64.0.31", "kv.aitherium.com", "KV.aitherium.com"):
        ok, why = env["gate"].admit(kw.sign_hello(env["fold"], relay_id, "kvh-fold"))
        assert ok == "kvh-fold", (relay_id, why)
    ok, why = env["gate"].admit(kw.sign_hello(env["fold"], "kv.evil.example", "kvh-fold"))
    assert ok is None and "another relay" in why


def test_a_device_paired_a_moment_ago_is_let_in_at_its_first_dial(ws_relay):
    env = ws_relay
    new = ed.Ed25519PrivateKey.generate()
    env["grants"].set("kvh-new", True)
    env["ident"].keys["kvh-new"] = _pub_hex(new)  # identity knows it; the relay's copy does not
    env["keys"].tried = 0.0
    assert env["gate"].admit(kw.sign_hello(new, "127.0.0.1", "kvh-new"))[0] == "kvh-new"
    # a stranger cannot make every dial a call to identity
    calls = []
    env["keys"]._fetch = lambda: calls.append(1) or (200, dict(env["ident"].keys))
    stranger = ed.Ed25519PrivateKey.generate()
    for _ in range(5):
        env["gate"].admit(kw.sign_hello(stranger, "127.0.0.1", "kvh-nobody"))
    assert len(calls) <= 1


class _FakeClock:
    def __init__(self) -> None:
        self.t = 0.0
        self.sleeps: list[float] = []

    def now(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.sleeps.append(s)
        self.t += s


def _probe(answers: list[str]):
    seen: list[dict] = []

    def probe(**kw_):
        seen.append(kw_)
        return answers.pop(0) if answers else ""

    return probe, seen


def test_serve_waits_for_the_mesh_address_instead_of_exiting():
    # logon before the mesh client logs in: the address appears on the third probe
    clock = _FakeClock()
    probe, seen = _probe(["", "", "100.64.0.31"])
    ip = kw.wait_for_overlay(-1.0, probe=probe, sleep=clock.sleep, clock=clock.now, poll_s=15)
    assert ip == "100.64.0.31"
    assert clock.sleeps == [15, 15]
    assert seen[0] == {} and all(s == {"quiet": True} for s in seen[1:])  # one route error


def test_wait_for_mesh_gives_up_at_its_bound():
    clock = _FakeClock()
    probe, _ = _probe([])
    ip = kw.wait_for_overlay(40.0, probe=probe, sleep=clock.sleep, clock=clock.now, poll_s=15)
    assert ip == "" and clock.t == 40.0 and clock.sleeps == [15, 15, 10]


def test_mesh_wait_zero_probes_once():
    clock = _FakeClock()
    probe, seen = _probe([])
    assert kw.wait_for_overlay(0.0, probe=probe, sleep=clock.sleep, clock=clock.now) == ""
    assert len(seen) == 1 and clock.sleeps == []


def test_serve_still_exits_2_when_the_bounded_wait_runs_out(monkeypatch, capsys):
    def no_direct_probe(*_a, **_k):
        raise AssertionError("run_serve probed overlay_ip directly instead of waiting")

    monkeypatch.setattr(kw, "overlay_ip", no_direct_probe)
    waits: list[float] = []
    monkeypatch.setattr(kw, "wait_for_overlay", lambda w: waits.append(w) or "")
    args = type("A", (), {"public_bind": "", "mesh_wait": 7.0})()
    assert kw.run_serve(args) == 2
    assert waits == [7.0]
    assert "--mesh-wait" in capsys.readouterr().err


def test_serve_publishes_on_the_address_the_wait_returns(monkeypatch):
    # the wiring itself: serve must go through wait_for_overlay with --mesh-wait, never
    # probe overlay_ip once and give up (that is what left kv.aitherium.com dead)
    def no_direct_probe(*_a, **_k):
        raise AssertionError("run_serve probed overlay_ip directly instead of waiting")

    monkeypatch.setattr(kw, "overlay_ip", no_direct_probe)
    waits: list[float] = []
    monkeypatch.setattr(kw, "wait_for_overlay", lambda w: waits.append(w) or "100.64.0.31")
    bound: list[tuple] = []

    def fake_start_relay(master, engine, web, public_addr=None):
        bound.append(public_addr)
        raise OSError("stop here")

    monkeypatch.setattr(net, "start_relay", fake_start_relay)
    args = type("A", (), {"public_bind": "", "mesh_wait": 123.0, "port": 1, "web_port": 2})()
    assert kw.run_serve(args) == 1  # the OSError path: it got as far as binding
    assert waits == [123.0]
    assert bound == [("100.64.0.31", 2)]


def test_serve_parser_waits_forever_by_default():
    import argparse

    p = argparse.ArgumentParser()
    kw.register(p.add_subparsers(dest="cmd"))
    assert p.parse_args(["workspace", "serve"]).mesh_wait < 0
    assert p.parse_args(["workspace", "serve", "--mesh-wait", "30"]).mesh_wait == 30.0
