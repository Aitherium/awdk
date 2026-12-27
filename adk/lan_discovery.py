"""LAN discovery & identification -- ``adk awconnect scan`` / ``adk fleet scan`` and the
``_aither._tcp`` beacon (``adk awconnect beacon``).

Why this exists: a laptop's DHCP lease moved ``.195`` -> ``.217`` and its Wi-Fi MAC was a
per-network *randomized* one, so neither the IP nor the MAC we had written down found it.
This module is the platform answer, two layers:

1. **Scanner / fingerprinter** (:func:`scan`). Finds every live host on the LAN with no
   root-only dependency (no nmap, no raw sockets) in a few seconds:

   * a non-blocking TCP sweep of the whole subnet (port 22) -- this both finds hosts and
     makes the OS ARP-resolve every live neighbour;
   * the neighbour table, read AFTER the sweep: ``ip neigh``; on WSL2 (NAT networking: the
     Linux ``ip neigh`` only ever sees the NAT gateway) the Windows host's ``ARP.EXE -a``
     is merged in as well, plus optional ``--via HOST`` (ssh ``ip neigh`` on e.g. the DGX
     Spark);
   * mDNS/DNS-SD ``_aither._tcp.local`` -- multicast AND a direct unicast query to every
     address on :5353 (RFC 6762 §6.7 legacy-unicast; works through WSL2 NAT, where
     multicast does not cross, and across routed subnets);
   * a fast concurrent TCP probe of the Aither/SSH ports, an SSH banner + host-key grab
     (the host KEY is the one identity that survives both a new IP and a new random MAC),
     and a live ``/health`` probe of every responding inference/node port;
   * a cross-reference with AitherMesh (``tailscale status --json``: a peer's direct LAN
     endpoint ``CurAddr`` ties a LAN IP to a mesh IP) and the local known-host registry
     (``~/.aither/lan-hosts.json``, learned from the above, keyed by SSH host key or
     beacon instance -- never by IP or MAC).

   Every row: ``ip, mac, mac_flags (randomized-wifi), vendor, hostname, tenant, mesh_ip,
   gpu, model, open_ports, status (enrolled | lan-only | unknown), evidence, hint``.

2. **Beacon** (:func:`render_beacon`, :func:`enable_beacon`). A box advertises itself as
   ``_aither._tcp`` with TXT ``hostname, tenant, gpu, ram_gb, model, mesh_ip, ssh_user,
   awzeal_port`` through Avahi, so the next DHCP change cannot lose it: a scan finds it by
   what it SAYS it is, not by where it is. :func:`enable_beacon` is idempotent so
   enrollment (``awconnect enroll``) can call it as its last step.

Stdlib only (the wheel boundary: awdk never imports AitherOS code). The beacon TXT never
carries a secret: it is checked against :data:`adk.lan_pair.FORBIDDEN_KEYS`.
"""

from __future__ import annotations

import base64
import concurrent.futures as cf
import errno
import getpass
import hashlib
import ipaddress
import json
import os
import platform
import re
import selectors
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

#: Ports probed on every live host: ssh + the Aither node/inference/mesh surfaces.
DEFAULT_PORTS: Tuple[int, ...] = (22, 8098, 8124, 8126, 8150, 10000, 47931)
#: Ports that are ever asked for ``/health`` (never ssh).
HEALTH_PORTS: Tuple[int, ...] = (8098, 8124, 8126, 8150, 10000, 47931)
#: A box listening on any of these is an Aither box, not "some host with ssh".
AITHER_PORTS = frozenset(HEALTH_PORTS)
SERVICE_TYPE = "_aither._tcp"
SERVICE_FQDN = SERVICE_TYPE + ".local"
MDNS_PORT = 5353
MDNS_GROUP = "224.0.0.251"
#: Never sweep more than this many addresses (a /22). A bigger net needs ``--cidr``.
MAX_HOSTS = 1024
SWEEP_BATCH = 400  # sockets in flight (ulimit -n is often 1024)
REGISTRY_REL = Path(".aither") / "lan-hosts.json"
STATUS_ORDER = {"enrolled": 0, "lan-only": 1, "unknown": 2}

#: Vendors we can name from the OUI (first 3 bytes). Deliberately tiny and fleet-relevant:
#: this is a hint for a human, never an identity. Add rows, do not trust absence.
OUI_VENDORS: Dict[str, str] = {
    "9c:bf:0d": "Framework Computer",
    "f0:2f:74": "ASUSTek",
    "20:6d:31": "Intel",
    "74:86:e2": "Dell",
    "4c:19:5d": "Ubiquiti/Sagemcom",
    "00:1b:21": "Intel",
    "b8:27:eb": "Raspberry Pi",
    "dc:a6:32": "Raspberry Pi",
    "d8:3a:dd": "Raspberry Pi",
    "00:04:4b": "NVIDIA",
    "48:b0:2d": "NVIDIA",
    "3c:6d:66": "NVIDIA",
    "5c:84:3c": "Intel",
}

# --------------------------------------------------------------------------------------
# MAC helpers
# --------------------------------------------------------------------------------------

_MAC_RE = re.compile(r"([0-9a-fA-F]{2})[:\-]([0-9a-fA-F]{2})[:\-]([0-9a-fA-F]{2})[:\-]"
                     r"([0-9a-fA-F]{2})[:\-]([0-9a-fA-F]{2})[:\-]([0-9a-fA-F]{2})")


def normalize_mac(mac: Any) -> str:
    """``9C-BF-0D-02-47-DE`` / ``9c:bf:0d:02:47:de`` -> ``9c:bf:0d:02:47:de``; else ``""``."""
    m = _MAC_RE.fullmatch(str(mac or "").strip())
    return ":".join(g.lower() for g in m.groups()) if m else ""


def is_locally_administered(mac: Any) -> bool:
    """The U/L bit (0x02 of the first octet). Set on every randomized/private Wi-Fi MAC
    (iOS/Android/Windows/Linux "private address") and on virtual NICs (VMs, containers)."""
    mac = normalize_mac(mac)
    return bool(mac) and bool(int(mac[:2], 16) & 0x02)


def oui_vendor(mac: Any) -> str:
    mac = normalize_mac(mac)
    return OUI_VENDORS.get(mac[:8], "") if mac and not is_locally_administered(mac) else ""


def mac_flags(mac: Any) -> List[str]:
    mac = normalize_mac(mac)
    if not mac:
        return []
    if int(mac[:2], 16) & 0x01:
        return ["multicast"]
    return ["randomized-wifi"] if is_locally_administered(mac) else []


# --------------------------------------------------------------------------------------
# Neighbour tables
# --------------------------------------------------------------------------------------

def _is_unicast_mac(mac: str) -> bool:
    return bool(mac) and not (int(mac[:2], 16) & 0x01)


def parse_ip_neigh(text: str) -> Dict[str, str]:
    """``ip -4 neigh`` -> ``{ip: mac}``. FAILED/INCOMPLETE entries (no ``lladdr``) are dropped."""
    out: Dict[str, str] = {}
    for line in (text or "").splitlines():
        parts = line.split()
        if not parts or "lladdr" not in parts:
            continue
        try:
            ip = str(ipaddress.ip_address(parts[0]))
        except ValueError:
            continue
        if ":" in ip:
            continue
        mac = normalize_mac(parts[parts.index("lladdr") + 1])
        if _is_unicast_mac(mac):
            out[ip] = mac
    return out


def parse_arp_exe(text: str) -> List[Tuple[str, str, str]]:
    """Windows ``arp -a`` -> ``[(interface_ip, ip, mac)]`` for dynamic unicast entries."""
    rows: List[Tuple[str, str, str]] = []
    iface = ""
    for line in (text or "").replace("\r", "").splitlines():
        m = re.match(r"\s*Interface:\s*(\d+\.\d+\.\d+\.\d+)", line)
        if m:
            iface = m.group(1)
            continue
        m = re.match(r"\s*(\d+\.\d+\.\d+\.\d+)\s+([0-9a-fA-F\-]{17})\s+(\w+)", line)
        if not m or not iface:
            continue
        ip, mac, kind = m.group(1), normalize_mac(m.group(2)), m.group(3).lower()
        if kind == "dynamic" and _is_unicast_mac(mac):
            rows.append((iface, ip, mac))
    return rows


def is_wsl() -> bool:
    if os.environ.get("WSL_DISTRO_NAME") or os.environ.get("WSL_INTEROP"):
        return True
    try:
        return "microsoft" in Path("/proc/version").read_text(errors="replace").lower()
    except OSError:
        return False


def _arp_exe() -> str:
    for cand in ("/var/mnt/c/Windows/System32/ARP.EXE", "/mnt/c/Windows/System32/ARP.EXE"):
        if os.path.exists(cand):
            return cand
    return shutil.which("arp.exe") or ""


def _run(argv: Sequence[str], timeout: float) -> str:
    """stdout of a short command; ``""`` on any failure. stdin is /dev/null (Windows
    interop binaries hang waiting on a tty otherwise)."""
    try:
        r = subprocess.run(list(argv), stdin=subprocess.DEVNULL, capture_output=True,
                           text=True, timeout=timeout, check=False)
        return r.stdout or ""
    except (OSError, subprocess.SubprocessError):
        return ""


def read_neighbors(*, wsl: Optional[bool] = None, via: Sequence[str] = (),
                   timeout: float = 2.0) -> Dict[str, Any]:
    """Merge every neighbour table we can reach.

    Returns ``{"macs": {ip: mac}, "sources": {ip: [src,..]}, "windows_ifaces": {iface_ip:
    [ip,..]}}``. ``windows_ifaces`` lets the caller find the REAL LAN subnet on WSL2 NAT.
    """
    wsl = is_wsl() if wsl is None else wsl
    macs: Dict[str, str] = {}
    sources: Dict[str, List[str]] = {}
    ifaces: Dict[str, List[str]] = {}

    def add(ip: str, mac: str, src: str) -> None:
        macs.setdefault(ip, mac)
        sources.setdefault(ip, [])
        if src not in sources[ip]:
            sources[ip].append(src)

    jobs: Dict[str, Callable[[], str]] = {}
    if shutil.which("ip"):
        jobs["ip-neigh"] = lambda: _run(["ip", "-4", "neigh", "show"], timeout)
    arp = _arp_exe() if wsl else ""
    if arp:
        jobs["arp.exe"] = lambda: _run([arp, "-a"], timeout)
    for host in via:
        jobs[f"via:{host}"] = (lambda h=host: _run(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=2", "-o",
             "StrictHostKeyChecking=accept-new", h, "ip -4 neigh show"], timeout + 1))
    if not jobs:
        return {"macs": macs, "sources": sources, "windows_ifaces": ifaces}
    pool = _DaemonPool()
    futs = {name: pool.submit(fn) for name, fn in jobs.items()}
    for name, fut in futs.items():
        try:
            text = fut.result(timeout=timeout + 2)
        except Exception:  # noqa: BLE001 - a dead table is just absent
            continue
        if name == "arp.exe":
            for iface, ip, mac in parse_arp_exe(text):
                add(ip, mac, "arp.exe")
                ifaces.setdefault(iface, []).append(ip)
        else:
            for ip, mac in parse_ip_neigh(text).items():
                add(ip, mac, name)
    return {"macs": macs, "sources": sources, "windows_ifaces": ifaces}


# --------------------------------------------------------------------------------------
# Which subnet(s) to sweep
# --------------------------------------------------------------------------------------

_SKIP_IFACE = re.compile(r"^(lo|docker|podman|br-|veth|virbr|cni|flannel|cali|tailscale|"
                         r"ts\d|wg|tun|tap|zt|vboxnet|vmnet)")


def _is_lan_ip(ip: str) -> bool:
    a = ipaddress.ip_address(ip)
    return a.is_private and not a.is_link_local and not a.is_loopback and \
        a not in ipaddress.ip_network("100.64.0.0/10")


def parse_ip_addr(text: str) -> List[Tuple[str, str]]:
    """``ip -4 -o addr show scope global`` -> ``[(ifname, cidr)]``, container/VPN NICs dropped."""
    out: List[Tuple[str, str]] = []
    for line in (text or "").splitlines():
        m = re.match(r"\d+:\s+(\S+)\s+inet\s+(\d+\.\d+\.\d+\.\d+/\d+)", line)
        if m and not _SKIP_IFACE.match(m.group(1)):
            out.append((m.group(1), m.group(2)))
    return out


def _clamp_net(cidr: str) -> Optional[ipaddress.IPv4Network]:
    try:
        iface = ipaddress.ip_interface(cidr)
    except ValueError:
        return None
    if not _is_lan_ip(str(iface.ip)):
        return None
    net = iface.network
    if net.num_addresses > MAX_HOSTS or net.prefixlen > 30:
        net = ipaddress.ip_network(f"{iface.ip}/24" if net.prefixlen > 30 else
                                   f"{iface.ip}/22", strict=False)
    return net  # type: ignore[return-value]


def detect_networks(neigh: Optional[Mapping[str, Any]] = None, *,
                    wsl: Optional[bool] = None,
                    ip_addr_text: Optional[str] = None) -> Tuple[List[ipaddress.IPv4Network], List[str]]:
    """The subnet(s) to sweep and this machine's own LAN addresses.

    WSL2 in NAT mode: ``eth0`` is a private 172.x vNIC that only contains the Windows host,
    so the real LAN is the Windows interface that has dynamic neighbours (from ``ARP.EXE``).
    Native Linux / WSL2 mirrored mode: the global-scope addresses of real NICs.
    """
    wsl = is_wsl() if wsl is None else wsl
    nets: List[ipaddress.IPv4Network] = []
    own: List[str] = []
    wif = (neigh or {}).get("windows_ifaces") or {}
    text = ip_addr_text if ip_addr_text is not None else \
        (_run(["ip", "-4", "-o", "addr", "show", "scope", "global"], 2.0)
         if shutil.which("ip") else "")
    linux_nets = [(c, _clamp_net(c)) for _n, c in parse_ip_addr(text)]
    linux_ips = [ipaddress.ip_address(c.split("/")[0]) for c, _n in linux_nets]
    for iface_ip, hosts in wif.items():
        if not (hosts and _is_lan_ip(iface_ip)):
            continue
        net = _clamp_net(f"{iface_ip}/24")
        # the Windows side of WSL2's own NAT (vEthernet): this Linux's eth0 lives in it
        if net is None or any(ip in net for ip in linux_ips):
            continue
        if net not in nets:
            nets.append(net)
            own.append(iface_ip)
    nat = bool(wsl and nets)  # a real LAN came from Windows: Linux eth0 is the NAT vNIC
    for cidr, net in linux_nets:
        if net is None or nat:
            continue
        if net not in nets:
            nets.append(net)
        own.append(cidr.split("/")[0])
    return nets, own


def hosts_of(nets: Iterable[ipaddress.IPv4Network]) -> List[str]:
    out: List[str] = []
    for net in nets:
        out.extend(str(h) for h in net.hosts())
    return out[: MAX_HOSTS * 2]


# --------------------------------------------------------------------------------------
# TCP
# --------------------------------------------------------------------------------------

def sweep_with_retry(targets: Sequence[Tuple[str, int]], timeout: float = 0.7
                     ) -> Dict[Tuple[str, int], str]:
    """:func:`tcp_connect_many` in two passes (45% / 55% of ``timeout``): every target that
    stayed silent gets a FRESH SYN. A Wi-Fi laptop in power-save drops the first packet while
    the radio wakes and ARP resolves; the second one lands on a warm path. One pass misses
    such a box about one scan in three."""
    first = tcp_connect_many(targets, timeout * 0.45)
    silent = [t for t, st in first.items() if st == "filtered"]
    if silent:
        first.update(tcp_connect_many(silent, timeout * 0.55))
    return first


def tcp_connect_many(targets: Sequence[Tuple[str, int]], timeout: float = 0.7
                     ) -> Dict[Tuple[str, int], str]:
    """Non-blocking connect to every ``(ip, port)`` at once.

    Result per target: ``open`` (connected) | ``closed`` (RST: the host is up) |
    ``unreach`` (EHOSTUNREACH/ENETUNREACH: ARP failed, host is down) | ``filtered`` (no
    answer in time: down OR firewalled -- the ARP table decides which).
    """
    results: Dict[Tuple[str, int], str] = {}
    for i in range(0, len(targets), SWEEP_BATCH):
        batch = targets[i:i + SWEEP_BATCH]
        sel = selectors.DefaultSelector()
        socks: Dict[Tuple[str, int], socket.socket] = {}
        for t in batch:
            try:
                s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                s.setblocking(False)
                err = s.connect_ex(t)
            except OSError:
                results[t] = "unreach"
                continue
            if err == 0:
                results[t] = "open"
                s.close()
            elif err in (errno.EINPROGRESS, errno.EWOULDBLOCK, errno.EALREADY):
                socks[t] = s
                sel.register(s, selectors.EVENT_WRITE, t)
            else:
                results[t] = _errno_state(err)
                s.close()
        deadline = time.monotonic() + timeout
        while socks:
            left = deadline - time.monotonic()
            if left <= 0:
                break
            for key, _ev in sel.select(left):
                t, s = key.data, key.fileobj
                state = _errno_state(s.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR))  # type: ignore[union-attr]
                results[t] = state
                sel.unregister(s)
                s.close()  # type: ignore[union-attr]
                socks.pop(t, None)
        for t, s in socks.items():
            results[t] = "filtered"
            try:
                sel.unregister(s)
            except (KeyError, ValueError):
                pass
            s.close()
        sel.close()
    return results


def _errno_state(err: int) -> str:
    if err == 0:
        return "open"
    if err == errno.ECONNREFUSED:
        return "closed"
    if err in (errno.EHOSTUNREACH, errno.ENETUNREACH, errno.EHOSTDOWN):
        return "unreach"
    return "filtered"


def ssh_banner(ip: str, port: int = 22, timeout: float = 0.8) -> str:
    try:
        with socket.create_connection((ip, port), timeout=timeout) as s:
            s.settimeout(timeout)
            data = s.recv(255)
    except OSError:
        return ""
    line = data.split(b"\n", 1)[0].decode("utf-8", "replace").strip()
    return line if line.startswith("SSH-") else ""


#: Preference when a box offers several host keys: the identity key is the first of these.
KEY_PREF = ("ssh-ed25519", "ecdsa-sha2-nistp256", "ssh-rsa")


def ssh_hostkey(ip: str, port: int = 22, timeout: float = 1.5) -> Dict[str, Any]:
    """The host's public keys via ``ssh-keyscan``: the identity that survives an IP change AND
    a randomized MAC. ``{"fp": preferred, "fps": [all], "type": ...}``; ``{}`` when
    ssh-keyscan is missing or the host won't say."""
    exe = shutil.which("ssh-keyscan")
    if not exe:
        return {}
    out = _run([exe, "-T", str(max(1, int(round(timeout)))), "-t", "ed25519,ecdsa,rsa",
                "-p", str(port), ip], timeout + 1.0)
    keys: Dict[str, str] = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 3 and not line.startswith("#"):
            fp = fingerprint(parts[2])
            if fp:
                keys.setdefault(parts[1], fp)
    if not keys:
        return {}
    first = next((t for t in KEY_PREF if t in keys), next(iter(keys)))
    return {"type": first, "fp": keys[first], "fps": [keys[first]] +
            [v for t, v in keys.items() if t != first]}


def fingerprint(blob_b64: str) -> str:
    """OpenSSH ``SHA256:...`` fingerprint of a base64 public key blob."""
    try:
        raw = base64.b64decode(blob_b64 + "=" * (-len(blob_b64) % 4))
    except (ValueError, TypeError):
        return ""
    return "SHA256:" + base64.b64encode(hashlib.sha256(raw).digest()).decode().rstrip("=")


def known_hosts_names(path: Optional[Path] = None) -> Dict[str, List[str]]:
    """``~/.ssh/known_hosts`` -> ``{fingerprint: [names]}`` (un-hashed entries only; a hashed
    entry still yields the fingerprint with ``["(hashed)"]`` so "we have ssh'd this box
    before" is still known)."""
    p = path or (Path.home() / ".ssh" / "known_hosts")
    out: Dict[str, List[str]] = {}
    try:
        lines = p.read_text(errors="replace").splitlines()
    except OSError:
        return out
    for line in lines:
        parts = line.split()
        if len(parts) < 3 or line.startswith("#"):
            continue
        if parts[0].startswith("@"):
            parts = parts[1:]
            if len(parts) < 3:
                continue
        fp = fingerprint(parts[2])
        if not fp:
            continue
        names = out.setdefault(fp, [])
        if parts[0].startswith("|1|"):
            if "(hashed)" not in names:
                names.append("(hashed)")
        else:
            for n in parts[0].split(","):
                n = n.strip("[]").split("]:")[0]
                if n and n not in names:
                    names.append(n)
    return out


# --------------------------------------------------------------------------------------
# /health
# --------------------------------------------------------------------------------------

def probe_health(host: str, port: int, timeout: float = 1.0) -> Dict[str, Any]:
    """GET ``http://host:port/health`` -> a small summary dict, ``{}`` when it is not a JSON
    health endpoint. Read-only; never sends credentials."""
    try:
        req = urllib.request.Request(f"http://{host}:{port}/health",
                                     headers={"User-Agent": "adk-lan-scan/1"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - http LAN probe
            if resp.status != 200:
                return {}
            data = json.loads(resp.read(65536).decode("utf-8", "replace"))
    except (OSError, ValueError):
        return {}
    return summarize_health(data, port)


def summarize_health(data: Any, port: int = 0) -> Dict[str, Any]:
    if not isinstance(data, dict):
        return {}
    out: Dict[str, Any] = {"port": port}
    for src, dst in (("status", "status"), ("engine", "engine"), ("model", "model"),
                     ("gpu", "gpu"), ("gpu_name", "gpu"), ("hostname", "hostname"),
                     ("host", "hostname"), ("tenant", "tenant"), ("tenant_id", "tenant"),
                     ("gpu_weights_gib", "gpu_weights_gib"), ("version", "version")):
        v = data.get(src)
        if isinstance(v, (str, int, float)) and str(v) and dst not in out:
            out[dst] = v
    return out


# --------------------------------------------------------------------------------------
# mDNS / DNS-SD (stdlib only)
# --------------------------------------------------------------------------------------

def _encode_name(name: str) -> bytes:
    out = b""
    for label in name.rstrip(".").split("."):
        raw = label.encode("utf-8")
        out += bytes([len(raw)]) + raw
    return out + b"\x00"


def build_mdns_query(name: str = SERVICE_FQDN, qtype: int = 12, qid: int = 0) -> bytes:
    """A standard DNS query (QD=1) for ``name``: PTR (12) by default."""
    return struct.pack(">HHHHHH", qid, 0, 1, 0, 0, 0) + _encode_name(name) + \
        struct.pack(">HH", qtype, 1)


def _read_name(data: bytes, off: int, depth: int = 0) -> Tuple[str, int]:
    labels: List[str] = []
    end = -1
    while True:
        if off >= len(data) or depth > 20:
            raise ValueError("bad dns name")
        ln = data[off]
        if ln == 0:
            off += 1
            break
        if ln & 0xC0 == 0xC0:
            ptr = ((ln & 0x3F) << 8) | data[off + 1]
            if end < 0:
                end = off + 2
            off = ptr
            depth += 1
            continue
        off += 1
        labels.append(data[off:off + ln].decode("utf-8", "replace"))
        off += ln
    return ".".join(labels), (end if end >= 0 else off)


def parse_dns_records(data: bytes) -> List[Tuple[str, int, Any]]:
    """Every RR of a DNS message as ``(name, type, value)``: A -> ip, PTR -> name,
    SRV -> (port, target), TXT -> {k: v}. Malformed input -> whatever parsed so far."""
    recs: List[Tuple[str, int, Any]] = []
    try:
        _id, _flags, qd, an, ns, ar = struct.unpack(">HHHHHH", data[:12])
        off = 12
        for _ in range(qd):
            _n, off = _read_name(data, off)
            off += 4
        for _ in range(an + ns + ar):
            name, off = _read_name(data, off)
            rtype, _cls, _ttl, rdlen = struct.unpack(">HHIH", data[off:off + 10])
            off += 10
            rd = data[off:off + rdlen]
            val: Any = None
            if rtype == 1 and rdlen == 4:
                val = socket.inet_ntoa(rd)
            elif rtype == 12:
                val, _ = _read_name(data, off)
            elif rtype == 33 and rdlen >= 7:
                port = struct.unpack(">H", rd[4:6])[0]
                target, _ = _read_name(data, off + 6)
                val = (port, target)
            elif rtype == 16:
                val = _parse_txt(rd)
            off += rdlen
            if val is not None:
                recs.append((name, rtype, val))
    except (struct.error, ValueError, IndexError):
        pass
    return recs


def _parse_txt(rd: bytes) -> Dict[str, str]:
    out: Dict[str, str] = {}
    i = 0
    while i < len(rd):
        ln = rd[i]
        item = rd[i + 1:i + 1 + ln].decode("utf-8", "replace")
        i += 1 + ln
        if "=" in item:
            k, v = item.split("=", 1)
            out.setdefault(k.strip().lower(), v)
        elif item:
            out.setdefault(item.strip().lower(), "")
    return out


@dataclass
class BeaconService:
    """One ``_aither._tcp`` advertisement, resolved."""

    instance: str
    ip: str = ""
    host: str = ""
    port: int = 0
    txt: Dict[str, str] = field(default_factory=dict)


def collate_services(datagrams: Iterable[Tuple[str, bytes]]) -> List[BeaconService]:
    """``[(source_ip, packet)]`` -> resolved ``_aither._tcp`` services (PTR+SRV+TXT+A joined;
    unicast replies carry them as additionals). The source address is the fallback IP."""
    by_inst: Dict[str, BeaconService] = {}
    addr_of: Dict[str, str] = {}
    suffix = "." + SERVICE_FQDN
    for src, pkt in datagrams:
        recs = parse_dns_records(pkt)
        local: Dict[str, BeaconService] = {}
        for name, rtype, val in recs:
            lname = name.lower()
            if rtype == 12 and lname == SERVICE_FQDN:
                svc = by_inst.setdefault(val, BeaconService(instance=val))
                local[val] = svc
            elif rtype in (33, 16) and lname.endswith(suffix):
                inst = name
                svc = by_inst.setdefault(inst, BeaconService(instance=inst))
                local[inst] = svc
                if rtype == 33:
                    svc.port, svc.host = val
                else:
                    svc.txt.update(val)
            elif rtype == 1:
                addr_of[lname] = val
        for svc in local.values():
            svc.ip = svc.ip or src
    for svc in by_inst.values():
        if svc.host and svc.host.lower() in addr_of:
            svc.ip = addr_of[svc.host.lower()]
        svc.ip = svc.ip or ""
    return [s for s in by_inst.values() if s.ip]


def mdns_browse(targets: Sequence[str], window: float = 1.0, *, multicast: bool = True,
                port: int = MDNS_PORT) -> List[BeaconService]:
    """Browse ``_aither._tcp.local``: a direct unicast PTR query to every address on :5353
    (answered by Avahi as a legacy-unicast query; crosses WSL2 NAT) plus the multicast group.
    Collects for ``window`` seconds (``port`` is overridable for tests only)."""
    pkt = build_mdns_query(qid=int.from_bytes(os.urandom(2), "big") or 1)
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    got: List[Tuple[str, bytes]] = []
    try:
        sock.setblocking(False)
        sock.bind(("", 0))  # NOT 5353: a non-5353 source is what makes it a unicast query
        if multicast and port == MDNS_PORT:
            try:
                sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 255)
                sock.sendto(pkt, (MDNS_GROUP, MDNS_PORT))
            except OSError:
                pass
        for ip in targets:
            try:
                sock.sendto(pkt, (ip, port))
            except OSError:
                continue
        deadline = time.monotonic() + window
        sel = selectors.DefaultSelector()
        sel.register(sock, selectors.EVENT_READ)
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                break
            if not sel.select(left):
                break
            try:
                while True:
                    data, addr = sock.recvfrom(9000)
                    got.append((addr[0], data))
            except (BlockingIOError, InterruptedError):
                pass
            except OSError:
                break
        sel.close()
    finally:
        sock.close()
    return collate_services(got)


# --------------------------------------------------------------------------------------
# AitherMesh cross-reference
# --------------------------------------------------------------------------------------

def _tailscale_bin() -> str:
    for cand in (shutil.which("tailscale"), "/usr/bin/tailscale", "/usr/local/bin/tailscale",
                 "/var/mnt/c/Program Files/Tailscale/tailscale.exe",
                 "/mnt/c/Program Files/Tailscale/tailscale.exe"):
        if cand and os.path.exists(cand):
            return cand
    return ""


def parse_tailscale_status(text: str) -> Dict[str, Any]:
    """``tailscale status --json`` -> ``{"by_lan_ip": {ip: peer}, "by_name": {...}, "peers": [...]}``.

    A peer's ``CurAddr`` is the endpoint it is reached at DIRECTLY; when that is a private
    LAN address it is exactly the join key between "the box at 192.168.1.19" and "the mesh
    node rtx5070-awnix0 / 100.64.0.3".
    """
    out: Dict[str, Any] = {"by_lan_ip": {}, "by_name": {}, "by_mesh_ip": {}, "peers": []}
    try:
        data = json.loads(text or "{}")
    except ValueError:
        return out
    users = data.get("User") or {}
    peers = list((data.get("Peer") or {}).values())
    if isinstance(data.get("Self"), dict):
        peers.append(dict(data["Self"], _self=True))
    for p in peers:
        ips = [i for i in (p.get("TailscaleIPs") or []) if ":" not in i]
        user = users.get(str(p.get("UserID")), {}) if isinstance(users, dict) else {}
        login = str(user.get("LoginName") or user.get("DisplayName") or "")
        tags = [str(t) for t in (p.get("Tags") or [])]
        peer = {
            "name": str(p.get("HostName") or p.get("DNSName", "").split(".")[0] or ""),
            "mesh_ip": ips[0] if ips else "",
            "online": bool(p.get("Online")),
            "self": bool(p.get("_self")),
            "tenant": next((x for x in [login] + [t.split(":", 1)[-1] for t in tags]
                            if x.startswith("tnt_")), ""),
            "cur_addr": str(p.get("CurAddr") or ""),
        }
        out["peers"].append(peer)
        if peer["name"]:
            out["by_name"][peer["name"].lower()] = peer
        if peer["mesh_ip"]:
            out["by_mesh_ip"][peer["mesh_ip"]] = peer
        host = peer["cur_addr"].rsplit(":", 1)[0] if peer["cur_addr"] else ""
        if host and ":" not in host and _is_lan_ip(host):
            out["by_lan_ip"][host] = peer
    return out


def read_mesh(timeout: float = 2.0) -> Dict[str, Any]:
    exe = _tailscale_bin()
    if not exe:
        return {"by_lan_ip": {}, "by_name": {}, "by_mesh_ip": {}, "peers": []}
    return parse_tailscale_status(_run([exe, "status", "--json"], timeout))


# --------------------------------------------------------------------------------------
# Known-host registry (identity that survives a new IP / new random MAC)
# --------------------------------------------------------------------------------------

def registry_path() -> Path:
    return Path(os.environ.get("AITHER_LAN_HOSTS_FILE") or (Path.home() / REGISTRY_REL))


def load_registry(path: Optional[Path] = None) -> Dict[str, Dict[str, Any]]:
    try:
        data = json.loads((path or registry_path()).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    hosts = data.get("hosts") if isinstance(data, dict) else None
    return hosts if isinstance(hosts, dict) else {}


def save_registry(hosts: Mapping[str, Mapping[str, Any]], path: Optional[Path] = None) -> None:
    p = path or registry_path()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(p.parent), prefix=".lan-hosts.")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"version": 1, "hosts": hosts}, fh, indent=2, sort_keys=True)
        os.replace(tmp, p)
    except OSError:
        pass


def identity_key(row: Mapping[str, Any]) -> str:
    """Stable identity of a row: SSH host key first, then the beacon instance. Never IP/MAC."""
    if row.get("ssh_fp"):
        return str(row["ssh_fp"])
    if row.get("beacon"):
        return "beacon:" + str(row["beacon"])
    return ""


# --------------------------------------------------------------------------------------
# The scan
# --------------------------------------------------------------------------------------

class _DaemonPool:
    """``submit`` runs each job on its own DAEMON thread. A stdlib ThreadPoolExecutor joins its
    workers at interpreter exit, so one straggler (a hung resolver, ssh-keyscan on a sleeping
    laptop) would hold the whole CLI hostage long after the scan returned."""

    def submit(self, fn: Callable[..., Any], *a: Any, **kw: Any) -> "cf.Future[Any]":
        fut: "cf.Future[Any]" = cf.Future()

        def run() -> None:
            try:
                fut.set_result(fn(*a, **kw))
            except BaseException as exc:  # noqa: BLE001
                fut.set_exception(exc)

        threading.Thread(target=run, daemon=True).start()
        return fut

    def shutdown(self, *a: Any, **k: Any) -> None:
        return None


def _ip_key(ip: str) -> Tuple[int, ...]:
    try:
        return tuple(int(x) for x in ip.split("."))
    except ValueError:
        return (999,)


def _short(host: str) -> str:
    return host.rstrip(".").split(".")[0] if host and not re.fullmatch(r"[\d.]+", host) else host


def _reverse_dns(ips: Sequence[str], budget: float) -> Dict[str, str]:
    """Best-effort PTR names, bounded by ``budget`` seconds in total (a slow resolver must
    never stretch a scan: stragglers are abandoned)."""
    out: Dict[str, str] = {}
    if not ips:
        return out
    pool = _DaemonPool()
    futs = {pool.submit(socket.gethostbyaddr, ip): ip for ip in ips}
    try:
        for fut in cf.as_completed(futs, timeout=budget):
            try:
                out[futs[fut]] = _short(fut.result()[0])
            except OSError:
                pass
    except cf.TimeoutError:
        pass
    return out


def scan(*, cidr: Sequence[str] = (), ports: Sequence[int] = DEFAULT_PORTS,
         timeout: float = 0.7, mdns: bool = True, health: bool = True, ssh_keys: bool = True,
         via: Sequence[str] = (), remember: bool = True, mesh_peers: bool = False,
         registry: Optional[Path] = None, known_hosts: Optional[Path] = None,
         wsl: Optional[bool] = None, labels: Optional[Mapping[str, Mapping[str, str]]] = None
         ) -> Dict[str, Any]:
    """Scan the LAN and identify every live host. See the module docstring.

    Returns ``{"rows": [...], "networks": [...], "elapsed_s": float, "wsl": bool,
    "mesh": bool, "notes": [...]}``. Never raises on a missing helper: a source that cannot
    run is listed in ``notes`` and the scan continues without it.
    """
    t0 = time.monotonic()
    notes: List[str] = []
    wsl = is_wsl() if wsl is None else wsl
    ports = tuple(dict.fromkeys(int(p) for p in ports)) or DEFAULT_PORTS

    # -- 0. cheap parallel starters: mesh + pre-sweep neighbour cache (needed to find the
    #       LAN subnet on WSL2) + known-hosts.
    pool = _DaemonPool()
    f_mesh = pool.submit(read_mesh)
    f_neigh0 = pool.submit(read_neighbors, wsl=wsl, via=via)
    neigh0 = f_neigh0.result()
    if cidr:
        nets = []
        for c in cidr:
            try:
                nets.append(ipaddress.ip_network(c, strict=False))
            except ValueError:
                notes.append(f"ignored bad --cidr {c!r}")
        own: List[str] = detect_networks(neigh0, wsl=wsl)[1]
    else:
        nets, own = detect_networks(neigh0, wsl=wsl)
    if not nets:
        notes.append("no LAN subnet found; pass --cidr 192.168.1.0/24")
        pool.shutdown(wait=False)
        return {"rows": [], "networks": [], "elapsed_s": round(time.monotonic() - t0, 2),
                "wsl": wsl, "mesh": False, "notes": notes}
    candidates = hosts_of(nets)

    # -- 1. sweep: TCP/22 to every address (ARP-resolves the live ones) || mDNS browse
    f_mdns = pool.submit(mdns_browse, candidates, max(timeout, 0.8)) if mdns else None
    sweep = sweep_with_retry([(ip, 22) for ip in candidates], timeout)
    alive: Dict[str, List[str]] = {}

    def ev(ip: str, tag: str) -> None:
        lst = alive.setdefault(ip, [])
        if tag not in lst:
            lst.append(tag)

    for (ip, _p), state in sweep.items():
        if state in ("open", "closed"):
            ev(ip, f"tcp:22:{state}")

    # -- 2. neighbour tables AFTER the sweep (fresh ARP entries) -- parallel with port probe
    f_neigh = pool.submit(read_neighbors, wsl=wsl, via=via)
    probe_ips = sorted(set(alive) | {ip for ip in neigh0["macs"] if _in_nets(ip, nets)},
                       key=_ip_key)
    probe_targets = [(ip, p) for ip in probe_ips for p in ports if not (p == 22 and ip in alive)]
    t_sweep = time.monotonic() - t0
    probe = tcp_connect_many(probe_targets, min(timeout, 0.4)) if probe_targets else {}
    t_probe = time.monotonic() - t0
    open_ports: Dict[str, List[int]] = {}
    for (ip, p), state in list(sweep.items()) + list(probe.items()):
        if state == "open":
            open_ports.setdefault(ip, [])
            if p not in open_ports[ip]:
                open_ports[ip].append(p)
        if state in ("open", "closed") and p != 22:
            ev(ip, f"tcp:{p}:{state}")
    neigh = f_neigh.result()
    macs: Dict[str, str] = dict(neigh0["macs"])
    macs.update(neigh["macs"])
    for ip, srcs in neigh["sources"].items():
        if _in_nets(ip, nets):
            for s in srcs:
                ev(ip, f"arp:{s}")
    for ip, srcs in neigh0["sources"].items():
        if _in_nets(ip, nets):
            for s in srcs:
                ev(ip, f"arp:{s}")
    mesh = f_mesh.result()
    services = f_mdns.result() if f_mdns else []
    beacon_by_ip: Dict[str, BeaconService] = {}
    for svc in services:
        if _in_nets(svc.ip, nets) or not cidr:
            beacon_by_ip[svc.ip] = svc
            ev(svc.ip, "mdns")
    for ip in own:
        ev(ip, "self")

    all_ips = sorted({ip for ip in alive if _in_nets(ip, nets)} | set(beacon_by_ip), key=_ip_key)

    # -- 3. fingerprint: ssh banner + host key, /health (LAN port, or the mesh IP when the
    #       LAN port is firewalled), reverse DNS -- all concurrent, bounded.
    banners: Dict[str, str] = {}
    hostkeys: Dict[str, Dict[str, str]] = {}
    healths: Dict[str, Dict[str, Any]] = {}
    jobs: List[Tuple[str, str, cf.Future]] = []
    for ip in all_ips:
        if 22 in open_ports.get(ip, []):
            jobs.append(("banner", ip, pool.submit(ssh_banner, ip)))
            if ssh_keys:
                jobs.append(("key", ip, pool.submit(ssh_hostkey, ip)))
        if health:
            peer = mesh["by_lan_ip"].get(ip)
            mesh_ip = (peer or {}).get("mesh_ip") or (beacon_by_ip.get(ip).txt.get("mesh_ip", "")
                                                     if ip in beacon_by_ip else "")
            for p in HEALTH_PORTS:
                if p in open_ports.get(ip, []):
                    jobs.append(("health", ip, pool.submit(probe_health, ip, p)))
                elif mesh_ip and p in (8098, 8124, 8126):
                    jobs.append(("health", ip, pool.submit(probe_health, mesh_ip, p)))
    rdns = pool.submit(_reverse_dns, all_ips, 0.8)
    for kind, ip, fut in jobs:
        try:
            res = fut.result(timeout=max(0.5, 2.5 - (time.monotonic() - t0)))
        except Exception:  # noqa: BLE001
            continue
        if kind == "banner" and res:
            banners[ip] = res
        elif kind == "key" and res:
            hostkeys[ip] = res
        elif kind == "health" and res and ip not in healths:
            healths[ip] = res
            ev(ip, f"health:{res.get('port')}")
    try:
        names = rdns.result(timeout=1.0)
    except Exception:  # noqa: BLE001
        names = {}
    pool.shutdown(wait=False, cancel_futures=True)

    t_fp = time.monotonic()
    kh = known_hosts_names(known_hosts) if hostkeys else {}
    reg = load_registry(registry) if remember or registry else {}

    # -- 4. rows
    rows: List[Dict[str, Any]] = []
    seen_peers = set()
    for ip in all_ips:
        row = _build_row(ip, macs.get(ip, ""), sorted(open_ports.get(ip, [])), alive.get(ip, []),
                         banners.get(ip, ""), hostkeys.get(ip, {}), healths.get(ip, {}),
                         beacon_by_ip.get(ip), mesh["by_lan_ip"].get(ip), mesh, names.get(ip, ""),
                         kh, reg)
        if row["mesh_ip"]:
            seen_peers.add(row["mesh_ip"])
        rows.append(row)
    if mesh_peers:
        for peer in mesh["peers"]:
            if peer["mesh_ip"] and peer["mesh_ip"] not in seen_peers and not peer["self"]:
                rows.append({"ip": "", "mac": "", "mac_flags": [], "vendor": "",
                             "hostname": peer["name"], "tenant": peer["tenant"],
                             "mesh_ip": peer["mesh_ip"], "gpu": "", "model": "",
                             "open_ports": [], "status": "enrolled", "evidence": ["mesh"],
                             "ssh_banner": "", "ssh_fp": "", "beacon": "", "known_as": [],
                             "hint": "mesh peer not on this LAN (online)" if peer["online"]
                             else "mesh peer offline"})
    _share_identity_by_mac(rows)
    _apply_labels(rows, labels or {}, reg, notes)
    me = socket.gethostname().split(".")[0]
    for r in rows:
        if r.get("self") and not r["hostname"]:
            r["hostname"] = me  # WSL2 inherits the Windows machine name
        if r.get("self") and r["status"] == "unknown":
            r["status"] = "lan-only"
            r["hint"] = "this machine"
    rows.sort(key=lambda r: (STATUS_ORDER.get(r["status"], 9), _ip_key(r["ip"])))
    missing = _missing_known(rows, reg)
    if remember or labels:
        _remember(rows, reg, registry)
    if not mesh["peers"]:
        notes.append("no AitherMesh peers read (tailscale missing or logged out): "
                     "enrolled/mesh_ip need it")
    if not f_mdns:
        notes.append("mDNS disabled")
    return {"rows": rows, "missing": missing, "networks": [str(n) for n in nets], "own_ips": own,
            "elapsed_s": round(time.monotonic() - t0, 2), "wsl": wsl,
            "timings_s": {"sweep": round(t_sweep, 2), "probe": round(t_probe, 2),
                          "fingerprint": round(t_fp - t0, 2)},
            "mesh": bool(mesh["peers"]), "notes": notes}


def _share_identity_by_mac(rows: List[Dict[str, Any]]) -> None:
    """One NIC, several addresses (DHCP lease + a static alias, a re-lease): the row that is
    identified lends name/tenant/mesh_ip/model/status to the siblings with the same MAC."""
    by_mac: Dict[str, List[Dict[str, Any]]] = {}
    for r in rows:
        if r["mac"]:
            by_mac.setdefault(r["mac"], []).append(r)
    for group in by_mac.values():
        if len(group) < 2:
            continue
        best = min(group, key=lambda r: (STATUS_ORDER.get(r["status"], 9), not r["hostname"]))
        if best["status"] == "unknown" and not best["hostname"]:
            continue
        for r in group:
            if r is best:
                continue
            lend = best["status"] == "enrolled" and r["status"] != "enrolled"
            for k in ("hostname", "tenant", "mesh_ip", "gpu", "model"):
                r[k] = (best[k] if lend else r[k]) or best[k]
            if STATUS_ORDER.get(best["status"], 9) < STATUS_ORDER.get(r["status"], 9):
                r["status"] = best["status"]
            r["evidence"] = sorted(set(r["evidence"]) | {f"same-mac:{best['ip']}"})
            r["hint"] = f"same NIC (MAC) as {best['ip']}"


def parse_labels(items: Iterable[str]) -> Dict[str, Dict[str, str]]:
    """``["192.168.1.123=awnix-edge", "192.168.1.217=edge-box:tnt_customer"]`` ->
    ``{ip: {"hostname", "tenant"}}``."""
    out: Dict[str, Dict[str, str]] = {}
    for item in items:
        ip, _, rest = str(item).partition("=")
        name, _, tenant = rest.partition(":")
        try:
            ip = str(ipaddress.ip_address(ip.strip()))
        except ValueError:
            continue
        if name.strip():
            out[ip] = {"hostname": name.strip(), "tenant": tenant.strip()}
    return out


def _apply_labels(rows: List[Dict[str, Any]], labels: Mapping[str, Mapping[str, str]],
                  reg: Dict[str, Dict[str, Any]], notes: List[str]) -> None:
    """Bind an operator's name to a host's STABLE identity (ssh host key), once. Every later
    scan names that box wherever DHCP and its MAC put it."""
    for r in rows:
        lab = labels.get(r["ip"])
        if not lab:
            continue
        r["hostname"] = lab["hostname"]
        r["tenant"] = lab.get("tenant") or r["tenant"]
        r["evidence"] = sorted(set(r["evidence"]) | {"label"})
        if r["status"] == "unknown":
            r["status"] = "lan-only"
        r["hint"] = ""
        if not identity_key(r):
            notes.append(f"label for {r['ip']} not persisted: no ssh host key / beacon to bind it to")
    for ip in labels:
        if not any(r["ip"] == ip for r in rows):
            notes.append(f"label for {ip} ignored: host not seen this scan")


def _in_nets(ip: str, nets: Iterable[ipaddress.IPv4Network]) -> bool:
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return any(a in n for n in nets)


def _build_row(ip: str, mac: str, ports: List[int], evidence: List[str], banner: str,
               hostkey: Mapping[str, str], health: Mapping[str, Any],
               beacon: Optional[BeaconService], peer: Optional[Mapping[str, Any]],
               mesh: Mapping[str, Any], rdns: str, kh: Mapping[str, List[str]],
               reg: Mapping[str, Mapping[str, Any]]) -> Dict[str, Any]:
    txt = beacon.txt if beacon else {}
    fp = str(hostkey.get("fp", ""))
    fps = list(hostkey.get("fps") or ([fp] if fp else []))
    if peer is None and txt.get("mesh_ip") in mesh["by_mesh_ip"]:
        peer = mesh["by_mesh_ip"][txt["mesh_ip"]]
    if peer is None:
        # no direct-endpoint match: join by hostname (beacon / health / known-registry)
        for cand in (txt.get("hostname"), health.get("hostname"), rdns):
            if cand and str(cand).lower() in mesh["by_name"]:
                peer = mesh["by_name"][str(cand).lower()]
                break
    saved = next((reg[f] for f in fps if f in reg), None) or \
        (reg.get("beacon:" + beacon.instance) if beacon else None) or {}
    known_as: List[str] = []
    for f in fps:
        for n in kh.get(f, []):
            if n != "(hashed)" and n not in known_as:
                known_as.append(n)
    named = [n for n in known_as if not re.fullmatch(r"[\d.]+", n)]
    hostname = (txt.get("hostname") or health.get("hostname") or (peer or {}).get("name") or
                rdns or (named[0] if named else "") or saved.get("hostname") or "")
    tenant = (txt.get("tenant") or health.get("tenant") or (peer or {}).get("tenant") or "")
    mesh_ip = txt.get("mesh_ip") or (peer or {}).get("mesh_ip") or ""
    gpu = txt.get("gpu") or str(health.get("gpu") or "")
    model = txt.get("model") or str(health.get("model") or "")
    aither = bool(set(ports) & AITHER_PORTS) or bool(beacon) or bool(health)
    if peer:
        status = "enrolled"
    elif aither or saved:
        status = "lan-only"
    else:
        status = "unknown"
    flags = mac_flags(mac)
    hint = ""
    if status == "unknown" and 22 in ports and "randomized-wifi" in flags:
        hint = "ssh + randomized Wi-Fi MAC: likely a laptop/phone; identify by ssh host key"
    elif status == "unknown" and (saved or known_as):
        hint = "ssh host key seen before" + (f" as {', '.join(known_as[:3])}" if known_as else "")
    elif status == "lan-only" and not beacon:
        hint = "no _aither._tcp beacon: run `adk awconnect beacon enable` on it"
    return {
        "ip": ip, "mac": mac, "mac_flags": flags, "vendor": oui_vendor(mac),
        "hostname": hostname, "tenant": tenant or str(saved.get("tenant") or ""),
        "mesh_ip": mesh_ip,
        "gpu": gpu, "model": model, "open_ports": ports, "status": status,
        "evidence": sorted(set(evidence)), "ssh_banner": banner, "ssh_fp": fp, "ssh_fps": fps,
        "beacon": beacon.instance if beacon else "", "known_as": known_as, "hint": hint,
        **({"self": True} if "self" in evidence else {}),
    }


def _missing_known(rows: Sequence[Mapping[str, Any]], reg: Mapping[str, Mapping[str, Any]]
                   ) -> List[Dict[str, Any]]:
    """Boxes we have identified before (registry) that this scan did not see: asleep, off the
    Wi-Fi, or moved to another subnet. "Where is the laptop?" starts here."""
    here = {str(r["hostname"]).lower() for r in rows if r["hostname"]}
    out: Dict[str, Dict[str, Any]] = {}
    for entry in reg.values():
        name = str(entry.get("hostname") or "")
        if not name or name.lower() in here:
            continue
        cur = out.get(name.lower())
        if cur is None or int(entry.get("last_seen", 0)) > int(cur.get("last_seen", 0)):
            out[name.lower()] = {"hostname": name, "tenant": entry.get("tenant", ""),
                                 "mesh_ip": entry.get("mesh_ip", ""), "last_ip": entry.get("last_ip", ""),
                                 "last_mac": entry.get("last_mac", ""),
                                 "last_seen": int(entry.get("last_seen", 0))}
    return sorted(out.values(), key=lambda m: -m["last_seen"])


def _remember(rows: Sequence[Mapping[str, Any]], reg: Dict[str, Dict[str, Any]],
              path: Optional[Path]) -> None:
    """Learn name/tenant/mesh_ip per stable identity so a later scan names a box whose IP and
    MAC both changed. Only rows with something worth remembering are written."""
    changed = False
    now = int(time.time())
    for r in rows:
        key = identity_key(r)
        if not key or not r.get("hostname"):
            continue
        entry = {"hostname": r["hostname"], "tenant": r.get("tenant", ""),
                 "mesh_ip": r.get("mesh_ip", ""), "last_ip": r["ip"], "last_mac": r["mac"],
                 "last_seen": now}
        for k2 in dict.fromkeys([key] + list(r.get("ssh_fps") or [])):
            old = reg.get(k2, {})
            if {k: v for k, v in old.items() if k != "last_seen"} != \
                    {k: v for k, v in entry.items() if k != "last_seen"} or \
                    now - int(old.get("last_seen", 0)) > 3600:
                reg[k2] = entry
                changed = True
    if changed:
        save_registry(reg, path)


# --------------------------------------------------------------------------------------
# Human output
# --------------------------------------------------------------------------------------

def format_table(result: Mapping[str, Any]) -> str:
    cols = ("IP", "MAC", "HOSTNAME", "TENANT", "MESH_IP", "GPU/MODEL", "PORTS", "STATUS")
    lines: List[List[str]] = []
    for r in result["rows"]:
        mac = r["mac"] + (" (rand)" if "randomized-wifi" in r["mac_flags"] else "")
        gm = " ".join(x for x in (r["gpu"], r["model"]) if x)
        name = r["hostname"] + (" *" if r.get("self") else "")
        lines.append([r["ip"] or "-", mac or "-", name or "-", r["tenant"] or "-",
                      r["mesh_ip"] or "-", gm[:34] or "-",
                      ",".join(str(p) for p in r["open_ports"]) or "-", r["status"]])
    widths = [max(len(c), *(len(l[i]) for l in lines)) if lines else len(c)
              for i, c in enumerate(cols)]
    fmt = "  ".join("{:<%d}" % w for w in widths)
    out = [fmt.format(*cols).rstrip()]
    out += [fmt.format(*l).rstrip() for l in lines]
    counts: Dict[str, int] = {}
    for r in result["rows"]:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    out.append("")
    out.append(f"{len(result['rows'])} hosts on {', '.join(result['networks']) or '?'} in "
               f"{result['elapsed_s']}s  (" +
               ", ".join(f"{n} {k}" for k, n in sorted(counts.items(), key=lambda kv: STATUS_ORDER.get(kv[0], 9))) + ")"
               + ("  [WSL2: Windows ARP merged]" if result.get("wsl") else ""))
    for r in result["rows"]:
        if r["hint"]:
            out.append(f"  {r['ip'] or r['hostname']}: {r['hint']}")
    now = int(time.time())
    for m in result.get("missing", []):
        ago = max(0, now - int(m["last_seen"]))
        when = f"{ago // 3600}h ago" if ago >= 3600 else f"{max(1, ago // 60)}m ago"
        out.append(f"  not seen: {m['hostname']}{' [' + m['tenant'] + ']' if m['tenant'] else ''} "
                   f"(last {m['last_ip'] or '?'}, {when}) -- asleep, off Wi-Fi, or on another subnet")
    for n in result.get("notes", []):
        out.append(f"  note: {n}")
    return "\n".join(out)


# --------------------------------------------------------------------------------------
# Beacon (layer 2)
# --------------------------------------------------------------------------------------

BEACON_FILE = "aither-beacon.service"
AVAHI_DIR = Path("/etc/avahi/services")
TEMPLATE_REL = Path("AitherOS") / "apps" / "AitherDesktop" / "atomic" / "config" / "avahi" / \
    "aitheros-beacon.service.in"
#: Same template, embedded so a wheel install (no AitherOS checkout) renders the same bytes.
BEACON_TEMPLATE = """<?xml version="1.0" standalone='no'?>
<!DOCTYPE service-group SYSTEM "avahi-service.dtd">
<!--
  AitherOS box beacon: rendered by `adk awconnect beacon enable` (and by enrollment).
  Advertises `_aither._tcp` so a DHCP change or a randomized Wi-Fi MAC never loses this
  box: `adk awconnect scan` finds it by what it SAYS it is. TXT carries identity facts only
  (hostname, tenant id, hardware, model, mesh IP, ssh user, awzeal port) -- never a secret.
-->
<service-group>
  <name replace-wildcards="yes">Aither box @HOSTNAME@</name>
  <service>
    <type>_aither._tcp</type>
    <port>@PORT@</port>
@TXT@  </service>
</service-group>
"""
#: TXT keys, in advertised order.
BEACON_KEYS = ("v", "role", "hostname", "tenant", "gpu", "ram_gb", "model", "mesh_ip",
               "ssh_user", "awzeal_port")
MAX_TXT_ITEM = 200  # RFC 6763: one TXT string is < 256 bytes including "key="


def _xml(s: str) -> str:
    return (s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;"))


def gather_facts(*, tenant: str = "", awzeal_port: int = 0, minimal: bool = False,
                 probe_model: bool = True) -> Dict[str, str]:
    """Facts this box advertises, read from the box itself (nvidia-smi, /proc/meminfo, the
    local awzeal ``/health``, ``tailscale ip -4``). Empty facts are omitted, never invented."""
    facts: Dict[str, str] = {"v": "1", "role": "node",
                             "hostname": socket.gethostname().split(".")[0]}
    tenant = tenant or os.environ.get("AITHER_TENANT_ID") or os.environ.get("AITHER_TENANT", "")
    if not tenant:
        try:
            from adk.config import load_saved_config
            cfg = load_saved_config()
            tenant = str(cfg.get("tenant_id") or cfg.get("tenant") or "")
        except Exception:  # noqa: BLE001
            tenant = ""
    if tenant and not minimal:
        facts["tenant"] = tenant
    smi = shutil.which("nvidia-smi")
    if smi:
        line = _run([smi, "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"],
                    3.0).strip().splitlines()
        if line:
            name, _, mib = line[0].partition(",")
            try:
                facts["gpu"] = f"{name.strip()} {round(int(mib.strip()) / 1024)}G"
            except ValueError:
                facts["gpu"] = name.strip()
    try:
        for ln in Path("/proc/meminfo").read_text().splitlines():
            if ln.startswith("MemTotal:"):
                facts["ram_gb"] = str(round(int(ln.split()[1]) / 1024 / 1024))
                break
    except (OSError, ValueError, IndexError):
        pass
    port = awzeal_port or int(os.environ.get("AWZEAL_PORT") or 8098)
    if probe_model and not minimal:
        h = probe_health("127.0.0.1", port, 1.0)
        if h.get("model"):
            facts["model"] = str(h["model"])
            facts["awzeal_port"] = str(port)
    ts = _tailscale_bin()
    if ts:
        ip4 = _run([ts, "ip", "-4"], 2.0).strip().splitlines()
        if ip4 and re.fullmatch(r"\d+\.\d+\.\d+\.\d+", ip4[0].strip()):
            facts["mesh_ip"] = ip4[0].strip()
    if not minimal:
        try:
            facts["ssh_user"] = getpass.getuser()
        except Exception:  # noqa: BLE001
            pass
    return facts


def build_beacon_txt(facts: Mapping[str, Any]) -> Dict[str, str]:
    """The TXT to advertise. Refuses a secret-shaped key (shared list with pairing mode) and
    anything that would not fit a TXT string."""
    from adk.lan_pair import FORBIDDEN_KEYS

    txt: Dict[str, str] = {}
    for k in BEACON_KEYS:
        v = str(facts.get(k, "") or "").strip()
        if not v:
            continue
        if k.lower() in FORBIDDEN_KEYS:
            raise ValueError(f"beacon must not carry {k!r}")
        txt[k] = v[: MAX_TXT_ITEM - len(k) - 1]
    for k in facts:
        if str(k).strip().lower() in FORBIDDEN_KEYS:
            raise ValueError(f"beacon must not carry {k!r}")
    return txt


def render_beacon(facts: Mapping[str, Any], *, port: int = 22, template: Optional[str] = None) -> str:
    """The Avahi service-group XML. ``port`` is the advertised service port: ssh (22) by
    default -- the one door every box has, so a client connects straight from the record."""
    txt = build_beacon_txt(facts)
    body = "".join(f"    <txt-record>{_xml(k)}={_xml(v)}</txt-record>\n" for k, v in txt.items())
    return (template or BEACON_TEMPLATE).replace("@HOSTNAME@", "%h").replace(
        "@PORT@", str(int(port))).replace("@TXT@", body)


def beacon_path(directory: Optional[Path] = None) -> Path:
    return (directory or AVAHI_DIR) / BEACON_FILE


def enable_beacon(*, directory: Optional[Path] = None, facts: Optional[Mapping[str, Any]] = None,
                  port: int = 22, tenant: str = "", minimal: bool = False,
                  reload: bool = True) -> Dict[str, Any]:
    """Write the Avahi service file (idempotent: unchanged content is not rewritten) and make
    sure avahi-daemon runs. This is the ONE entry point enrollment calls::

        from adk.lan_discovery import enable_beacon
        enable_beacon(tenant="tnt_example")

    Returns ``{"ok", "changed", "path", "txt", "advertising", "error"}``; never raises (a box
    without Avahi still enrolls -- the result says why it is not beaconing).
    """
    out: Dict[str, Any] = {"ok": False, "changed": False, "path": "", "txt": {},
                           "advertising": False, "error": ""}
    try:
        facts = dict(facts) if facts is not None else gather_facts(tenant=tenant, minimal=minimal)
        out["txt"] = build_beacon_txt(facts)
        xml = render_beacon(facts, port=port)
        dest = beacon_path(directory)
        out["path"] = str(dest)
        old = dest.read_text(encoding="utf-8") if dest.exists() else ""
        if old != xml:
            dest.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=str(dest.parent), prefix=".aither-beacon.")
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(xml)
            os.chmod(tmp, 0o644)
            os.replace(tmp, dest)
            out["changed"] = True
        out["ok"] = True
    except (OSError, ValueError) as exc:
        out["error"] = f"{type(exc).__name__}: {exc}"
        return out
    if reload and directory is None:
        out["advertising"], note = _ensure_avahi()
        if note:
            out["error"] = note
    return out


def _ensure_avahi() -> Tuple[bool, str]:
    """Is avahi-daemon active (start it if systemd can)? ``(active, note)``."""
    ctl = shutil.which("systemctl")
    if not ctl:
        return False, "systemctl missing: start avahi-daemon yourself"
    if _run([ctl, "is-active", "avahi-daemon"], 3.0).strip() == "active":
        return True, ""
    _run([ctl, "enable", "--now", "avahi-daemon"], 10.0)
    if _run([ctl, "is-active", "avahi-daemon"], 3.0).strip() == "active":
        return True, ""
    return False, "avahi-daemon is not running (install avahi: dnf/apt install avahi)"


def disable_beacon(*, directory: Optional[Path] = None) -> bool:
    p = beacon_path(directory)
    try:
        p.unlink()
        return True
    except FileNotFoundError:
        return False


# --------------------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------------------

def _csv_ports(s: str) -> Tuple[int, ...]:
    return tuple(int(x) for x in re.split(r"[,\s]+", s.strip()) if x)


def add_scan_arguments(p: Any) -> None:
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.add_argument("--cidr", action="append", default=[],
                   help="subnet to sweep (default: auto-detect the LAN; repeatable)")
    p.add_argument("--ports", type=_csv_ports, default=DEFAULT_PORTS,
                   help="ports to probe (default %s)" % ",".join(map(str, DEFAULT_PORTS)))
    p.add_argument("--timeout", type=float, default=0.7, help="per-connect timeout seconds")
    p.add_argument("--via", action="append", default=[],
                   help="also merge `ip neigh` from this ssh host (e.g. the DGX Spark); "
                        "env AITHER_LAN_SCAN_VIA is a comma list")
    p.add_argument("--no-mdns", action="store_true", help="skip the _aither._tcp browse")
    p.add_argument("--no-health", action="store_true", help="skip /health probes")
    p.add_argument("--no-ssh-keys", action="store_true", help="skip ssh host-key grab")
    p.add_argument("--no-remember", action="store_true",
                   help="do not update ~/.aither/lan-hosts.json")
    p.add_argument("--label", action="append", default=[], metavar="IP=NAME[:TENANT]",
                   help="name a host once; it is bound to its ssh host key, so every later "
                        "scan recognizes it after a new IP or a new randomized MAC")
    p.add_argument("--mesh-peers", action="store_true",
                   help="also list AitherMesh peers that are not on this LAN")


def cmd_scan(args: Any) -> int:
    via = list(getattr(args, "via", []) or [])
    via += [v for v in os.environ.get("AITHER_LAN_SCAN_VIA", "").split(",") if v.strip()]
    result = scan(cidr=getattr(args, "cidr", []) or [], ports=getattr(args, "ports", DEFAULT_PORTS),
                  timeout=getattr(args, "timeout", 0.7), mdns=not getattr(args, "no_mdns", False),
                  health=not getattr(args, "no_health", False),
                  ssh_keys=not getattr(args, "no_ssh_keys", False), via=via,
                  remember=not getattr(args, "no_remember", False),
                  mesh_peers=getattr(args, "mesh_peers", False),
                  labels=parse_labels(getattr(args, "label", []) or []))
    if getattr(args, "json", False):
        print(json.dumps(result, indent=2))
    else:
        print(format_table(result))
    return 0 if result["rows"] else 1


def add_beacon_parser(asub: Any) -> None:
    b = asub.add_parser("beacon", help="advertise this box as _aither._tcp (Avahi) so a DHCP "
                                       "change never loses it: status|render|enable|disable")
    b.add_argument("beacon_action", nargs="?", default="status",
                   choices=["status", "render", "enable", "disable"])
    b.add_argument("--tenant", default="", help="tenant id to advertise (default: saved login)")
    b.add_argument("--port", type=int, default=22, help="advertised service port (default 22)")
    b.add_argument("--minimal", action="store_true",
                   help="hostname/hardware/mesh_ip only: no tenant, model or ssh_user")
    b.add_argument("--dir", default="", help="Avahi services dir (default /etc/avahi/services)")
    b.add_argument("--json", action="store_true")


def cmd_beacon(args: Any) -> int:
    action = getattr(args, "beacon_action", "status") or "status"
    directory = Path(args.dir) if getattr(args, "dir", "") else None
    as_json = bool(getattr(args, "json", False))
    if action == "disable":
        gone = disable_beacon(directory=directory)
        print(json.dumps({"removed": gone}) if as_json else
              ("beacon removed" if gone else "no beacon file"))
        return 0
    facts = gather_facts(tenant=args.tenant, minimal=args.minimal)
    if action == "render":
        print(render_beacon(facts, port=args.port), end="")
        return 0
    if action == "enable":
        res = enable_beacon(directory=directory, facts=facts, port=args.port)
        if as_json:
            print(json.dumps(res, indent=2))
        else:
            print(("beacon %s: %s" % ("updated" if res["changed"] else "unchanged", res["path"]))
                  if res["ok"] else f"beacon NOT enabled: {res['error']}")
            if res["ok"]:
                print("advertising:", "yes (avahi-daemon active)" if res["advertising"] else
                      f"no -- {res['error'] or 'file written; avahi not confirmed'}")
                print("txt:", ", ".join(f"{k}={v}" for k, v in res["txt"].items()))
        return 0 if res["ok"] else 1
    dest = beacon_path(directory)
    st = {"installed": dest.exists(), "path": str(dest), "txt": build_beacon_txt(facts),
          "avahi_active": _run(["systemctl", "is-active", "avahi-daemon"], 3.0).strip() == "active"
          if shutil.which("systemctl") else False}
    if as_json:
        print(json.dumps(st, indent=2))
    else:
        print(f"beacon file: {'present' if st['installed'] else 'absent'} ({st['path']}); "
              f"avahi-daemon: {'active' if st['avahi_active'] else 'not active'}")
        print("would advertise:", ", ".join(f"{k}={v}" for k, v in st["txt"].items()))
    return 0 if st["installed"] and st["avahi_active"] else 1


def register_awconnect_actions(asub: Any) -> None:
    """``adk awconnect scan`` and ``adk awconnect beacon`` on the existing awconnect parser."""
    s = asub.add_parser("scan", help="find and identify every box on the LAN "
                                     "(mDNS + ARP + port/health probe + AitherMesh join)")
    add_scan_arguments(s)
    add_beacon_parser(asub)


def register_fleet_scan(fleet_sub: Any) -> None:
    """``adk fleet scan`` -- the same scanner, beside the machine-fleet verbs."""
    s = fleet_sub.add_parser("scan", help="find and identify every box on the LAN (same as "
                                          "`adk awconnect scan`)")
    add_scan_arguments(s)


def main(argv: Optional[List[str]] = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(prog="lan-discovery")
    sub = ap.add_subparsers(dest="cmd")
    add_scan_arguments(sub.add_parser("scan"))
    bp = sub.add_parser("beacon")
    bp.add_argument("beacon_action", nargs="?", default="status",
                    choices=["status", "render", "enable", "disable"])
    bp.add_argument("--tenant", default="")
    bp.add_argument("--port", type=int, default=22)
    bp.add_argument("--minimal", action="store_true")
    bp.add_argument("--dir", default="")
    bp.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    if args.cmd == "beacon":
        return cmd_beacon(args)
    if args.cmd == "scan":
        return cmd_scan(args)
    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
