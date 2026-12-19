"""LAN discovery: neighbour parsing (ip neigh + Windows ARP.EXE), subnet choice on WSL2 NAT,
the TCP sweep, mDNS wire format + a live unicast responder, AitherMesh join, the identity
registry (a box keeps its name across a NEW IP and a NEW randomized MAC), and the beacon.

Everything that would touch the network is mocked or pointed at 127.0.0.1.
"""

from __future__ import annotations

import argparse
import json
import socket
import struct
import threading
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from adk import lan_discovery as L

# Captured from the real LAN (WSL2 host, `ARP.EXE -a`), trimmed.
ARP_EXE = """
Interface: 169.254.83.107 --- 0x6
  Internet Address      Physical Address      Type
  169.254.83.107                              dynamic
  224.0.0.251           01-00-5e-00-00-fb     static

Interface: 192.168.1.122 --- 0x10
  Internet Address      Physical Address      Type
  192.168.1.1           4c-19-5d-02-63-9f     dynamic
  192.168.1.19          de-9a-6a-77-39-65     dynamic
  192.168.1.112         ce-a0-ed-77-ea-87     dynamic
  192.168.1.123         66-1f-29-07-bc-dd     dynamic
  192.168.1.125         ce-a0-ed-77-ea-87     dynamic
  192.168.1.217         0e-b5-a2-84-ea-ba     dynamic
  192.168.1.255         ff-ff-ff-ff-ff-ff     static
  239.255.255.250       01-00-5e-7f-ff-fa     static

Interface: 172.20.176.1 --- 0x19
  Internet Address      Physical Address      Type
  172.20.176.68         00-15-5d-70-a1-59     dynamic
  172.20.191.255        ff-ff-ff-ff-ff-ff     static
""".replace("\n", "\r\r\n")

IP_ADDR_WSL = (
    "2: eth0    inet 172.20.176.68/20 brd 172.20.191.255 scope global eth0\n"
    "4: podman3    inet 10.89.2.1/24 brd 10.89.2.255 scope global podman3\n"
    "681: tailscale0    inet 100.64.0.2/32 scope global tailscale0\n"
)
IP_ADDR_NATIVE = (
    "2: enp3s0    inet 192.168.50.7/24 brd 192.168.50.255 scope global enp3s0\n"
    "3: docker0    inet 172.17.0.1/16 brd 172.17.255.255 scope global docker0\n"
    "4: tailscale0    inet 100.64.0.9/32 scope global tailscale0\n"
)

TS_STATUS = json.dumps({
    "Self": {"HostName": "desktop-wsl", "TailscaleIPs": ["100.64.0.2", "fd7a::2"],
             "UserID": 1, "Online": True},
    "User": {"1": {"LoginName": "tnt_aitherium"}, "2": {"LoginName": "tnt_garg"}},
    "Peer": {
        "k1": {"HostName": "rtx5070-awnix0", "TailscaleIPs": ["100.64.0.3"], "UserID": 1,
               "Online": True, "CurAddr": "192.168.1.19:41641"},
        "k2": {"HostName": "dgx-spark", "TailscaleIPs": ["100.64.0.1"], "UserID": 1,
               "Online": True, "CurAddr": "192.168.1.125:41641"},
        "k3": {"HostName": "mesh-core", "TailscaleIPs": ["100.64.0.5"], "UserID": 1,
               "Online": True, "CurAddr": "10.89.2.35:60008"},
        "k4": {"HostName": "jasons-framework", "TailscaleIPs": ["100.64.0.9"], "UserID": 2,
               "Online": False, "CurAddr": ""},
    },
})


# ---- MACs -------------------------------------------------------------------------------

def test_mac_normalize_and_randomized_flag():
    assert L.normalize_mac("9C-BF-0D-02-47-DE") == "9c:bf:0d:02:47:de"
    assert L.normalize_mac("nonsense") == ""
    # Jason's Framework at .217: locally-administered (U/L bit) => randomized Wi-Fi MAC
    assert L.is_locally_administered("0e:b5:a2:84:ea:ba")
    assert L.mac_flags("0e-b5-a2-84-ea-ba") == ["randomized-wifi"]
    # its real Framework NIC (OUI) is globally administered
    assert not L.is_locally_administered("9c:bf:0d:02:47:de")
    assert L.mac_flags("9c:bf:0d:02:47:de") == []
    assert L.oui_vendor("9c:bf:0d:02:47:de") == "Framework Computer"
    assert L.oui_vendor("0e:b5:a2:84:ea:ba") == ""  # never name a vendor from a random MAC
    assert L.mac_flags("01:00:5e:00:00:fb") == ["multicast"]


# ---- neighbour tables --------------------------------------------------------------------

def test_parse_arp_exe_keeps_dynamic_unicast_only():
    rows = L.parse_arp_exe(ARP_EXE)
    ips = {ip for _i, ip, _m in rows}
    assert {"192.168.1.19", "192.168.1.112", "192.168.1.123", "192.168.1.217"} <= ips
    assert "192.168.1.255" not in ips and "239.255.255.250" not in ips
    assert "169.254.83.107" not in ips  # dynamic but no MAC
    assert ("192.168.1.122", "192.168.1.217", "0e:b5:a2:84:ea:ba") in rows


def test_parse_ip_neigh_drops_failed():
    text = ("10.0.0.5 dev eth0 lladdr aa:bb:cc:dd:ee:ff REACHABLE\n"
            "10.0.0.6 dev eth0  FAILED\n"
            "10.0.0.7 dev eth0 lladdr 01:00:5e:00:00:01 STALE\n"
            "fe80::1 dev eth0 lladdr aa:bb:cc:dd:ee:01 STALE\n")
    assert L.parse_ip_neigh(text) == {"10.0.0.5": "aa:bb:cc:dd:ee:ff"}


def test_read_neighbors_merges_arp_exe_and_via(monkeypatch):
    outs = {
        "ip": "192.168.1.19 dev eth0 lladdr de:9a:6a:77:39:65 STALE\n",
        "arp": ARP_EXE,
        "ssh": "192.168.1.200 dev eno1 lladdr 5c:84:3c:b8:fa:f4 REACHABLE\n",
    }

    def fake_run(argv, timeout):
        return outs["arp"] if str(argv[0]).endswith("ARP.EXE") else \
            outs["ssh"] if argv[0] == "ssh" else outs["ip"]

    monkeypatch.setattr(L, "_run", fake_run)
    monkeypatch.setattr(L, "_arp_exe", lambda: "/x/ARP.EXE")
    monkeypatch.setattr(L.shutil, "which", lambda n: "/usr/bin/" + n)
    got = L.read_neighbors(wsl=True, via=["dgx"])
    assert got["macs"]["192.168.1.217"] == "0e:b5:a2:84:ea:ba"
    assert got["macs"]["192.168.1.200"] == "5c:84:3c:b8:fa:f4"
    assert "arp.exe" in got["sources"]["192.168.1.19"] and "ip-neigh" in got["sources"]["192.168.1.19"]
    assert "192.168.1.122" in got["windows_ifaces"]


# ---- which subnet ------------------------------------------------------------------------

def test_detect_networks_wsl2_nat_uses_windows_lan_not_the_vnic():
    neigh = {"windows_ifaces": {"192.168.1.122": ["192.168.1.1", "192.168.1.19"],
                                "172.20.176.1": ["172.20.176.68"], "169.254.83.107": []}}
    nets, own = L.detect_networks(neigh, wsl=True, ip_addr_text=IP_ADDR_WSL)
    assert [str(n) for n in nets] == ["192.168.1.0/24"]  # not 172.20.176/24 (our own NAT), not podman
    assert own == ["192.168.1.122"]


def test_detect_networks_native_linux_skips_containers_and_vpn():
    nets, own = L.detect_networks({}, wsl=False, ip_addr_text=IP_ADDR_NATIVE)
    assert [str(n) for n in nets] == ["192.168.50.0/24"] and own == ["192.168.50.7"]


def test_detect_networks_clamps_huge_prefix():
    nets, _ = L.detect_networks({}, wsl=False,
                                ip_addr_text="2: eth0    inet 10.1.2.3/8 scope global eth0\n")
    assert nets[0].num_addresses <= L.MAX_HOSTS


# ---- TCP ---------------------------------------------------------------------------------

def test_tcp_connect_many_open_closed():
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)
    open_port = srv.getsockname()[1]
    dead = socket.socket()
    dead.bind(("127.0.0.1", 0))
    closed_port = dead.getsockname()[1]
    dead.close()
    try:
        res = L.tcp_connect_many([("127.0.0.1", open_port), ("127.0.0.1", closed_port)], 1.0)
    finally:
        srv.close()
    assert res[("127.0.0.1", open_port)] == "open"
    assert res[("127.0.0.1", closed_port)] == "closed"


def test_ssh_banner_reads_ident_line():
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]

    def serve():
        c, _ = srv.accept()
        c.sendall(b"SSH-2.0-OpenSSH_9.9\r\n")
        c.close()

    threading.Thread(target=serve, daemon=True).start()
    try:
        assert L.ssh_banner("127.0.0.1", port) == "SSH-2.0-OpenSSH_9.9"
    finally:
        srv.close()


def test_fingerprint_matches_openssh_format():
    # ssh-ed25519 blob of the RFC-8032 test key; fingerprint computed independently
    blob = "AAAAC3NzaC1lZDI1NTE5AAAAIBVKxSUm1ZfRgw8NLzHpmGhcFLnFAWMHJEvVbGQnLaiH"
    assert L.fingerprint(blob).startswith("SHA256:") and len(L.fingerprint(blob)) == 50
    assert L.fingerprint("!!notbase64!!") == ""


def test_known_hosts_names_maps_key_to_names(tmp_path):
    blob = "AAAAC3NzaC1lZDI1NTE5AAAAIBVKxSUm1ZfRgw8NLzHpmGhcFLnFAWMHJEvVbGQnLaiH"
    kh = tmp_path / "known_hosts"
    kh.write_text(f"spark.local,192.168.1.112 ssh-ed25519 {blob}\n"
                  f"|1|c2FsdA==|aGFzaA== ssh-ed25519 {blob}\n# c\n")
    got = L.known_hosts_names(kh)
    assert got[L.fingerprint(blob)] == ["spark.local", "192.168.1.112", "(hashed)"]


# ---- /health -----------------------------------------------------------------------------

def test_summarize_health_picks_model_and_ignores_junk():
    h = L.summarize_health({"status": "ok", "model": "aitherzeal-35b-v2-128e-5070",
                            "engine": "awzeal-qwen4-v2", "gpu_weights_gib": 5.49,
                            "kv_pages": [1, 2], "api_key": "s3cret"}, 8098)
    assert h["model"] == "aitherzeal-35b-v2-128e-5070" and h["port"] == 8098
    assert "api_key" not in h and "kv_pages" not in h
    assert L.summarize_health("nope") == {}


# ---- mDNS --------------------------------------------------------------------------------

def _name(n):
    return L._encode_name(n)


def fake_mdns_response(instance="Aither box jasons-framework",
                       txt=("hostname=jasons-framework", "tenant=tnt_garg", "gpu=RTX 5070 12G",
                            "ram_gb=30", "mesh_ip=100.64.0.9", "ssh_user=jason",
                            "awzeal_port=8098"),
                       ip="192.168.1.230", port=22, qid=7, echo_question=True):
    svc = f"{instance}._aither._tcp.local"
    host = "jasons-framework.local"
    pkt = struct.pack(">HHHHHH", qid, 0x8400, 1 if echo_question else 0, 1, 0, 3)
    if echo_question:
        pkt += _name("_aither._tcp.local") + struct.pack(">HH", 12, 1)

    def rr(name, rtype, rdata, ttl=120):
        return _name(name) + struct.pack(">HHIH", rtype, 1, ttl, len(rdata)) + rdata

    pkt += rr("_aither._tcp.local", 12, _name(svc))
    pkt += rr(svc, 33, struct.pack(">HHH", 0, 0, port) + _name(host))
    pkt += rr(svc, 16, b"".join(bytes([len(t)]) + t.encode() for t in txt))
    pkt += rr(host, 1, socket.inet_aton(ip))
    return pkt


def test_mdns_query_roundtrips_through_parser():
    q = L.build_mdns_query()
    qid, flags, qd, an, ns, ar = struct.unpack(">HHHHHH", q[:12])
    assert (qd, an, flags) == (1, 0, 0)
    assert L._read_name(q, 12)[0] == "_aither._tcp.local"


def test_collate_services_joins_ptr_srv_txt_a():
    svcs = L.collate_services([("192.168.1.230", fake_mdns_response())])
    assert len(svcs) == 1
    s = svcs[0]
    assert s.ip == "192.168.1.230" and s.port == 22
    assert s.txt["hostname"] == "jasons-framework" and s.txt["tenant"] == "tnt_garg"
    assert s.txt["gpu"] == "RTX 5070 12G" and s.txt["mesh_ip"] == "100.64.0.9"


def test_collate_services_survives_garbage_and_truncation():
    good = fake_mdns_response()
    assert L.collate_services([("1.2.3.4", b"\x00\x01garbage"), ("1.2.3.5", good[:40])]) == []
    # a compression-pointer loop must terminate
    loop = struct.pack(">HHHHHH", 1, 0x8400, 0, 1, 0, 0) + b"\xc0\x0c" + b"\x00" * 10
    assert L.parse_dns_records(loop) == []


def test_mdns_browse_unicast_to_a_real_responder():
    """The WSL2 path: no multicast, a direct unicast query to <ip>:5353 answered legacy-style."""
    srv = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    srv.bind(("127.0.0.1", 0))
    port = srv.getsockname()[1]
    seen = []

    def respond():
        data, addr = srv.recvfrom(2048)
        seen.append(data)
        qid = struct.unpack(">H", data[:2])[0]
        srv.sendto(fake_mdns_response(ip="127.0.0.1", qid=qid), addr)

    threading.Thread(target=respond, daemon=True).start()
    try:
        got = L.mdns_browse(["127.0.0.1"], window=1.0, port=port)
    finally:
        srv.close()
    assert seen and L._read_name(seen[0], 12)[0] == "_aither._tcp.local"
    assert len(got) == 1 and got[0].txt["tenant"] == "tnt_garg"


# ---- AitherMesh join ---------------------------------------------------------------------

def test_parse_tailscale_status_joins_lan_ip_to_mesh_ip():
    m = L.parse_tailscale_status(TS_STATUS)
    assert m["by_lan_ip"]["192.168.1.19"]["name"] == "rtx5070-awnix0"
    assert m["by_lan_ip"]["192.168.1.19"]["mesh_ip"] == "100.64.0.3"
    assert "10.89.2.35" in m["by_lan_ip"]  # private => usable join key
    assert m["by_name"]["jasons-framework"]["tenant"] == "tnt_garg"
    assert m["by_name"]["jasons-framework"]["online"] is False
    assert L.parse_tailscale_status("not json")["peers"] == []


# ---- the whole scan, mocked --------------------------------------------------------------

class World:
    """A fake LAN. ``rows`` of the scan are built from this."""

    def __init__(self):
        self.hosts = {
            "192.168.1.19": {"mac": "de:9a:6a:77:39:65", "ports": [22], "fp": "SHA256:awnix0",
                             "health": {"port": 8098, "status": "ok",
                                        "model": "aitherzeal-35b-v2-128e-5070"}},
            "192.168.1.125": {"mac": "ce:a0:ed:77:ea:87", "ports": [22], "fp": "SHA256:spark",
                              "health": {}},
            "192.168.1.112": {"mac": "ce:a0:ed:77:ea:87", "ports": [22], "fp": "SHA256:spark",
                              "health": {}},
            "192.168.1.123": {"mac": "66:1f:29:07:bc:dd", "ports": [22], "fp": "SHA256:garg",
                              "health": {}},
            "192.168.1.217": {"mac": "0e:b5:a2:84:ea:ba", "ports": [22], "fp": "SHA256:framework",
                              "health": {}},
            "192.168.1.1": {"mac": "4c:19:5d:02:63:9f", "ports": [], "fp": "", "health": {}},
        }
        self.beacons = []


def install_world(monkeypatch, world: World, mesh_json: str = TS_STATUS):
    nets_ok = [L.ipaddress.ip_network("192.168.1.0/24")]
    monkeypatch.setattr(L, "read_neighbors", lambda **k: {
        "macs": {ip: h["mac"] for ip, h in world.hosts.items()},
        "sources": {ip: ["arp.exe"] for ip in world.hosts},
        "windows_ifaces": {"192.168.1.122": list(world.hosts)}})
    monkeypatch.setattr(L, "detect_networks", lambda *a, **k: (nets_ok, ["192.168.1.122"]))

    def fake_connect(targets, timeout=0.7):
        out = {}
        for ip, p in targets:
            h = world.hosts.get(ip)
            out[(ip, p)] = "filtered" if not h else ("open" if p in h["ports"] else "closed")
        return out

    monkeypatch.setattr(L, "tcp_connect_many", fake_connect)
    monkeypatch.setattr(L, "mdns_browse", lambda targets, window=1.0, **k: list(world.beacons))
    monkeypatch.setattr(L, "read_mesh", lambda timeout=2.0: L.parse_tailscale_status(mesh_json))
    monkeypatch.setattr(L, "ssh_banner",
                        lambda ip, port=22, timeout=0.8: "SSH-2.0-OpenSSH_9.9")
    monkeypatch.setattr(L, "ssh_hostkey", lambda ip, port=22, timeout=1.5: (
        {"fp": world.hosts[ip]["fp"], "fps": [world.hosts[ip]["fp"]], "type": "ssh-ed25519"}
        if world.hosts.get(ip, {}).get("fp") else {}))
    monkeypatch.setattr(L, "probe_health", lambda host, port, timeout=1.0: next(
        (dict(h["health"]) for ip, h in world.hosts.items()
         if h["health"] and h["health"].get("port") == port
         and host in (ip, "100.64.0.3")), {}))
    monkeypatch.setattr(L, "_reverse_dns", lambda ips, budget: {})
    monkeypatch.setattr(L, "known_hosts_names", lambda path=None: {})


def by_ip(result):
    return {r["ip"]: r for r in result["rows"]}


def test_scan_finds_and_classifies_every_box(monkeypatch, tmp_path):
    install_world(monkeypatch, World())
    res = L.scan(registry=tmp_path / "reg.json", remember=False)
    rows = by_ip(res)
    # awnix0: enrolled via the mesh peer's direct LAN endpoint; model from /health
    awnix0 = rows["192.168.1.19"]
    assert awnix0["status"] == "enrolled" and awnix0["hostname"] == "rtx5070-awnix0"
    assert awnix0["mesh_ip"] == "100.64.0.3" and awnix0["model"].startswith("aitherzeal-35b-v2-128e")
    assert awnix0["tenant"] == "tnt_aitherium" and awnix0["mac_flags"] == ["randomized-wifi"]
    # spark: mesh knows .125; .112 is the SAME NIC (MAC) so it is the same box
    assert rows["192.168.1.125"]["status"] == "enrolled" and rows["192.168.1.125"]["hostname"] == "dgx-spark"
    assert rows["192.168.1.112"]["status"] == "enrolled" and rows["192.168.1.112"]["hostname"] == "dgx-spark"
    assert "same-mac:192.168.1.125" in rows["192.168.1.112"]["evidence"]
    # the laptop that moved: seen, flagged, NOT named from thin air
    fw = rows["192.168.1.217"]
    assert fw["open_ports"] == [22] and "randomized-wifi" in fw["mac_flags"]
    assert fw["status"] == "unknown" and fw["hostname"] == "" and "ssh host key" in fw["hint"]
    assert fw["ssh_banner"].startswith("SSH-2.0")
    assert res["networks"] == ["192.168.1.0/24"] and res["mesh"] is True
    # statuses sort enrolled -> lan-only -> unknown
    order = [r["status"] for r in res["rows"]]
    assert order == sorted(order, key=lambda s: L.STATUS_ORDER[s])


def test_a_labelled_box_is_recognised_after_new_ip_and_new_random_mac(monkeypatch, tmp_path):
    """THE regression: .195 -> .217 with a different MAC. The ssh host key is what survives."""
    reg = tmp_path / "reg.json"
    world = World()
    install_world(monkeypatch, world)
    first = L.scan(registry=reg, labels=L.parse_labels(["192.168.1.217=jasons-framework:tnt_garg"]))
    r = by_ip(first)["192.168.1.217"]
    assert r["hostname"] == "jasons-framework" and r["tenant"] == "tnt_garg"
    assert r["status"] == "lan-only"
    assert json.loads(reg.read_text())["hosts"]["SHA256:framework"]["hostname"] == "jasons-framework"
    # DHCP moves it and Wi-Fi rotates the private MAC
    h = world.hosts.pop("192.168.1.217")
    h["mac"] = "ea:11:22:33:44:55"
    world.hosts["192.168.1.244"] = h
    install_world(monkeypatch, world)
    again = L.scan(registry=reg)
    moved = by_ip(again)["192.168.1.244"]
    assert moved["hostname"] == "jasons-framework" and moved["tenant"] == "tnt_garg"
    assert moved["mac"] == "ea:11:22:33:44:55" and moved["status"] == "lan-only"
    assert "192.168.1.217" not in by_ip(again)


def test_known_box_that_vanished_is_reported_as_not_seen(monkeypatch, tmp_path):
    reg = tmp_path / "reg.json"
    world = World()
    install_world(monkeypatch, world)
    L.scan(registry=reg, labels=L.parse_labels(["192.168.1.123=awnix-garg:tnt_garg"]))
    world.hosts.pop("192.168.1.123")  # lid closed
    install_world(monkeypatch, world)
    res = L.scan(registry=reg)
    assert [m["hostname"] for m in res["missing"]] == ["awnix-garg"]
    assert res["missing"][0]["last_ip"] == "192.168.1.123" and res["missing"][0]["tenant"] == "tnt_garg"
    assert "not seen: awnix-garg [tnt_garg] (last 192.168.1.123" in L.format_table(res)
    # present again (new IP): no longer missing
    h = {"mac": "ea:00:00:00:00:99", "ports": [22], "fp": "SHA256:garg", "health": {}}
    world.hosts["192.168.1.150"] = h
    install_world(monkeypatch, world)
    assert L.scan(registry=reg)["missing"] == []


def test_label_without_a_stable_identity_is_not_persisted(monkeypatch, tmp_path):
    reg = tmp_path / "reg.json"
    install_world(monkeypatch, World())
    res = L.scan(registry=reg, labels=L.parse_labels(["192.168.1.1=router", "10.9.9.9=ghost"]))
    assert any("192.168.1.1" in n and "not persisted" in n for n in res["notes"])
    assert any("10.9.9.9" in n and "ignored" in n for n in res["notes"])
    assert not reg.exists() or "router" not in reg.read_text()


def test_beacon_row_is_named_by_what_it_says(monkeypatch, tmp_path):
    world = World()
    world.hosts["192.168.1.230"] = {"mac": "ea:aa:bb:cc:dd:ee", "ports": [22], "fp": "SHA256:newbox",
                                    "health": {}}
    world.beacons = L.collate_services([("192.168.1.230", fake_mdns_response())])
    install_world(monkeypatch, world)
    res = L.scan(registry=tmp_path / "r.json", remember=False)
    r = by_ip(res)["192.168.1.230"]
    assert r["hostname"] == "jasons-framework" and r["tenant"] == "tnt_garg"
    assert r["gpu"] == "RTX 5070 12G" and r["mesh_ip"] == "100.64.0.9"
    assert r["beacon"].startswith("Aither box") and "mdns" in r["evidence"]
    # the beacon claims mesh_ip 100.64.0.9, and the mesh really has that peer => enrolled
    assert r["status"] == "enrolled"


def test_beacon_claiming_a_mesh_ip_the_mesh_does_not_have_is_not_enrolled(monkeypatch, tmp_path):
    world = World()
    world.hosts["192.168.1.231"] = {"mac": "ea:aa:bb:cc:dd:01", "ports": [22], "fp": "", "health": {}}
    world.beacons = L.collate_services([("192.168.1.231", fake_mdns_response(
        txt=("hostname=liar", "tenant=tnt_aitherium", "mesh_ip=100.64.0.77"), ip="192.168.1.231"))])
    install_world(monkeypatch, world)
    r = by_ip(L.scan(registry=tmp_path / "r.json", remember=False))["192.168.1.231"]
    assert r["hostname"] == "liar" and r["status"] == "lan-only"  # unauthenticated claim


def test_mesh_peers_flag_lists_enrolled_boxes_that_left_the_lan(monkeypatch, tmp_path):
    install_world(monkeypatch, World())
    res = L.scan(registry=tmp_path / "r.json", remember=False, mesh_peers=True)
    gone = [r for r in res["rows"] if r["ip"] == ""]
    assert {g["hostname"] for g in gone} == {"jasons-framework", "mesh-core"}
    fw = next(g for g in gone if g["hostname"] == "jasons-framework")
    assert fw["status"] == "enrolled" and fw["tenant"] == "tnt_garg" and "offline" in fw["hint"]


def test_scan_without_a_subnet_says_so(monkeypatch):
    monkeypatch.setattr(L, "read_neighbors", lambda **k: {"macs": {}, "sources": {}, "windows_ifaces": {}})
    monkeypatch.setattr(L, "detect_networks", lambda *a, **k: ([], []))
    monkeypatch.setattr(L, "read_mesh", lambda timeout=2.0: {"by_lan_ip": {}, "by_name": {}, "by_mesh_ip": {}, "peers": []})
    res = L.scan(remember=False)
    assert res["rows"] == [] and "--cidr" in res["notes"][0]


def test_format_table_and_json_shape(monkeypatch, tmp_path):
    install_world(monkeypatch, World())
    res = L.scan(registry=tmp_path / "r.json", remember=False)
    out = L.format_table(res)
    assert "192.168.1.19" in out and "rtx5070-awnix0" in out and "(rand)" in out
    assert "hosts on 192.168.1.0/24" in out and "enrolled" in out
    for key in ("ip", "mac", "mac_flags", "hostname", "tenant", "mesh_ip", "gpu", "model",
                "open_ports", "status"):
        assert key in res["rows"][0]


# ---- CLI wiring --------------------------------------------------------------------------

def test_cli_flags_and_exit_codes(monkeypatch, capsys):
    ap = argparse.ArgumentParser()
    asub = ap.add_subparsers(dest="awconnect_action")
    L.register_awconnect_actions(asub)
    args = ap.parse_args(["scan", "--json", "--cidr", "192.168.1.0/24", "--ports", "22,8098",
                          "--via", "dgx", "--label", "1.2.3.4=x", "--no-mdns"])
    assert args.ports == (22, 8098) and args.via == ["dgx"] and args.no_mdns
    seen = {}

    def fake_scan(**kw):
        seen.update(kw)
        return {"rows": [], "missing": [], "networks": [], "elapsed_s": 0.1, "notes": []}

    monkeypatch.setattr(L, "scan", fake_scan)
    monkeypatch.delenv("AITHER_LAN_SCAN_VIA", raising=False)
    assert L.cmd_scan(args) == 1  # nothing found => 1
    assert seen["mdns"] is False and seen["labels"] == {"1.2.3.4": {"hostname": "x", "tenant": ""}}
    assert json.loads(capsys.readouterr().out)["rows"] == []


def test_fleet_scan_registers_on_the_fleet_subparser():
    ap = argparse.ArgumentParser()
    fsub = ap.add_subparsers(dest="fleet_command")
    L.register_fleet_scan(fsub)
    assert ap.parse_args(["scan", "--json"]).json is True


def test_adk_cli_exposes_awconnect_scan_and_fleet_scan(monkeypatch):
    """The real parser: `adk awconnect scan|beacon` and `adk fleet scan` dispatch here."""
    from adk import cli

    called = {}
    monkeypatch.setattr(L, "cmd_scan", lambda a: called.setdefault("scan", a.command) and 0)
    monkeypatch.setattr(L, "cmd_beacon", lambda a: called.setdefault("beacon", a.beacon_action) and 0)
    for argv, key in ((["awconnect", "scan"], "scan"), (["fleet", "scan"], "scan"),
                      (["awconnect", "beacon", "render"], "beacon")):
        called.clear()
        monkeypatch.setattr("sys.argv", ["adk"] + argv)
        with pytest.raises(SystemExit) as ex:
            cli.main()
        assert ex.value.code == 0 and key in called, argv


# ---- beacon ------------------------------------------------------------------------------

FACTS = {"v": "1", "role": "node", "hostname": "awnix-garg", "tenant": "tnt_garg",
         "gpu": "RTX 5070 12G", "ram_gb": "30", "model": "aitherzeal-35b-v2-128e-5070",
         "mesh_ip": "100.64.0.9", "ssh_user": "jason", "awzeal_port": "8098"}


def test_render_beacon_is_valid_avahi_xml_with_every_field():
    xml = L.render_beacon(FACTS)
    root = ET.fromstring(xml.split("-->", 1)[1])  # skip the DOCTYPE/comment prolog
    assert root.tag == "service-group"
    svc = root.find("service")
    assert svc.find("type").text == "_aither._tcp" and svc.find("port").text == "22"
    txt = dict(t.text.split("=", 1) for t in svc.findall("txt-record"))
    assert txt == {k: v for k, v in FACTS.items()}
    assert root.find("name").text == "Aither box %h"


def test_render_beacon_escapes_xml():
    xml = L.render_beacon({**FACTS, "hostname": "a&b<c>"})
    assert "a&amp;b&lt;c&gt;" in xml
    ET.fromstring(xml.split("-->", 1)[1])


def test_beacon_never_carries_a_secret():
    for bad in ("token", "password", "key", "secret", "auth", "code"):
        with pytest.raises(ValueError):
            L.build_beacon_txt({**FACTS, bad: "x"})


def test_beacon_txt_items_fit_dns_limits():
    txt = L.build_beacon_txt({**FACTS, "model": "m" * 900})
    assert all(len(f"{k}={v}") < 256 for k, v in txt.items())


def test_enable_beacon_is_idempotent_and_never_raises(tmp_path):
    first = L.enable_beacon(directory=tmp_path, facts=FACTS)
    assert first["ok"] and first["changed"] and Path(first["path"]).exists()
    assert (Path(first["path"]).stat().st_mode & 0o777) == 0o644
    second = L.enable_beacon(directory=tmp_path, facts=FACTS)
    assert second["ok"] and not second["changed"]
    changed = L.enable_beacon(directory=tmp_path, facts={**FACTS, "model": "other"})
    assert changed["changed"]
    bad = L.enable_beacon(directory=tmp_path, facts={**FACTS, "token": "x"})
    assert not bad["ok"] and "token" in bad["error"]  # a result, not an exception
    assert L.disable_beacon(directory=tmp_path) and not L.disable_beacon(directory=tmp_path)


def test_gather_facts_reads_the_box_not_the_imagination(monkeypatch):
    monkeypatch.setenv("AITHER_TENANT_ID", "tnt_garg")
    monkeypatch.setattr(L, "probe_health", lambda h, p, t=1.0: {"model": "m-128e", "port": p})
    monkeypatch.setattr(L, "_tailscale_bin", lambda: "/usr/bin/tailscale")
    monkeypatch.setattr(L.shutil, "which", lambda n: "/usr/bin/" + n if n == "nvidia-smi" else None)

    def fake_run(argv, timeout):
        if argv[0].endswith("nvidia-smi"):
            return "NVIDIA GeForce RTX 5070 Laptop GPU, 12227\n"
        if argv[-1] == "-4":
            return "100.64.0.9\n"
        return ""

    monkeypatch.setattr(L, "_run", fake_run)
    f = L.gather_facts()
    assert f["tenant"] == "tnt_garg" and f["gpu"] == "NVIDIA GeForce RTX 5070 Laptop GPU 12G"
    assert f["model"] == "m-128e" and f["mesh_ip"] == "100.64.0.9" and f["awzeal_port"] == "8098"
    mini = L.gather_facts(minimal=True)
    assert "tenant" not in mini and "ssh_user" not in mini and "model" not in mini


def test_template_file_in_repo_matches_embedded_template():
    """The Avahi template shipped for the awnix image and the wheel's embedded copy must not drift."""
    here = Path(__file__).resolve()
    for parent in here.parents:
        tpl = parent / L.TEMPLATE_REL
        if tpl.exists():
            assert tpl.read_text() == L.BEACON_TEMPLATE
            return
    pytest.skip("AitherOS tree not present (awdk-only checkout)")
