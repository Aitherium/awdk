"""Portable AitherMesh PXE / iPXE / UEFI HTTP Boot server (``adk mesh pxe``).

Turns any ``awnix`` machine (e.g. a laptop tethered to a phone hotspot and joined to
AitherMesh via ``adk mesh bridge``) into a self-contained field PXE boot server over its
wired Ethernet NIC — zero external router required in ``direct`` mode, or router-safe
ProxyDHCP in ``proxy`` mode.

Zero third-party dependencies (Python stdlib only):
  * RFC 2131 DHCPv4 + PXE 2.1 ProxyDHCP bound strictly to ``--iface`` (``SO_BINDTODEVICE``
    so it NEVER leaks onto Wi-Fi or AitherMesh).
  * Read-only jailed RFC 1350 / RFC 2348 TFTP server (UDP 69) bound strictly to the
    Ethernet server IP, serving offline ``/usr/share/ipxe`` chainloaders.
  * Dynamic iPXE + ``awnix-seed.json`` + artifact streaming HTTP server (TCP 8141).
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import logging
import os
import re
import shutil
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger("adk.mesh_pxe")

DEFAULT_STATE_DIR = Path(os.environ.get("AWBOOT_STATE_DIR", "/var/lib/awboot"))
DEFAULT_SUBNET = "10.77.99.1/24"
DEFAULT_HTTP_PORT = 8141
DEFAULT_TFTP_PORT = 69
ENV_PATH = Path("/etc/aither/pxe-server.env")
SERVICE_NAME = "aither-pxe-server.service"
NFT_NAT_TABLE = "aither_pxe_nat"
_IFACE_NAME_RE = re.compile(r"^[a-zA-Z0-9_.:-]{1,15}$")
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_AITHERMESH_CGNAT_NET = ipaddress.IPv4Network("100.64.0.0/16")

DHCP_MAGIC_COOKIE = b"\x63\x82\x53\x63"
BOOTREQUEST = 1
BOOTREPLY = 2
DHCPDISCOVER = 1
DHCPOFFER = 2
DHCPREQUEST = 3
DHCPACK = 5

# RFC 4578 Client System Architecture Type (DHCP Option 93)
ARCH_BIOS = 0
ARCH_EFI_X64 = (7, 9)
ARCH_EFI_ARM64 = (11,)
ARCH_HTTP_X64 = (16,)
ARCH_HTTP_ARM64 = (19,)

SYSTEM_IPXE_DIRS = (
    Path("/usr/share/ipxe"),
    Path("/usr/lib/ipxe"),
    Path("/usr/share/ipxe-bootimgs"),
)

CHAINLOADER_CANDIDATES: Dict[str, Tuple[str, ...]] = {
    "ipxe-x86_64.efi": ("ipxe-snponly-x86_64.efi", "ipxe-x86_64.efi", "snponly.efi", "ipxe.efi"),
    "ipxe-arm64.efi": ("ipxe-snponly-arm64.efi", "ipxe-arm64.efi", "ipxe-aarch64.efi", "arm64-efi/snponly.efi"),
    "undionly.kpxe": ("undionly.kpxe", "ipxe.pxe"),
}

_EXCLUDED_IFACE_PREFIXES = (
    "lo", "tailscale", "wg", "docker", "podman", "cni", "veth",
    "virbr", "br-", "tun", "tap", "wl", "ww", "rmnet", "ap", "swlan",
)


def normalize_mac(raw: str) -> str:
    hex_only = "".join(ch for ch in raw.lower() if ch in "0123456789abcdef")
    if len(hex_only) != 12:
        raise ValueError(f"invalid MAC address: {raw!r}")
    return ":".join(hex_only[i : i + 2] for i in range(0, 12, 2))


def discover_ethernet_interfaces() -> List[Dict[str, Any]]:
    """Return physical wired Ethernet NICs on Linux (excluding Wi-Fi, VPN, containers)."""
    net_root = Path("/sys/class/net")
    if not net_root.is_dir():
        return []
    out: List[Dict[str, Any]] = []
    for entry in sorted(net_root.iterdir()):
        name = entry.name
        if any(name.startswith(p) for p in _EXCLUDED_IFACE_PREFIXES):
            continue
        if (entry / "wireless").exists() or (entry / "phy80211").exists():
            continue
        # Only Ethernet ARPHRD_ETHER (type == 1)
        try:
            if (entry / "type").read_text(encoding="utf-8").strip() != "1":
                continue
        except OSError:
            continue
        operstate = "unknown"
        carrier = False
        mac = ""
        try:
            operstate = (entry / "operstate").read_text(encoding="utf-8").strip()
        except OSError:
            pass
        try:
            carrier = (entry / "carrier").read_text(encoding="utf-8").strip() == "1"
        except OSError:
            pass
        try:
            mac = (entry / "address").read_text(encoding="utf-8").strip()
        except OSError:
            pass
        out.append({"name": name, "operstate": operstate, "carrier": carrier, "mac": mac})
    return out


def stage_chainloaders(
    tftp_dir: Path,
    search_dirs: Tuple[Path, ...] = SYSTEM_IPXE_DIRS,
) -> Dict[str, Optional[str]]:
    """Ensure offline iPXE chainloaders are staged inside ``tftp_dir``."""
    tftp_dir.mkdir(parents=True, exist_ok=True)
    result: Dict[str, Optional[str]] = {}
    for target_name, candidates in CHAINLOADER_CANDIDATES.items():
        dst = tftp_dir / target_name
        if dst.is_file() and dst.stat().st_size > 0:
            result[target_name] = str(dst)
            continue
        found: Optional[Path] = None
        for d in search_dirs:
            if not d.is_dir():
                continue
            for cand in candidates:
                p = d / cand
                if p.is_file() and p.stat().st_size > 0:
                    found = p
                    break
            if found:
                break
        if found:
            try:
                if dst.is_symlink() or dst.exists():
                    dst.unlink()
                shutil.copy2(found, dst)
                result[target_name] = str(dst)
            except OSError:
                result[target_name] = str(found)
        else:
            result[target_name] = None
    return result


def parse_dhcp_options(data: bytes) -> Dict[int, bytes]:
    opts: Dict[int, bytes] = {}
    i = 0
    n = len(data)
    while i < n:
        code = data[i]
        i += 1
        if code == 0:
            continue
        if code == 255:
            break
        if i >= n:
            break
        length = data[i]
        i += 1
        opts[code] = data[i : i + length]
        i += length
    return opts


def _pack_option(code: int, value: bytes) -> bytes:
    if len(value) > 255:
        raise ValueError(f"DHCP option {code} exceeds 255 bytes")
    return bytes([code, len(value)]) + value


def parse_dhcp_packet(pkt: bytes) -> Optional[Dict[str, Any]]:
    if len(pkt) < 240:
        return None
    op, htype, hlen, _hops = struct.unpack("!BBBB", pkt[0:4])
    if op != BOOTREQUEST or hlen != 6:
        return None
    if pkt[236:240] != DHCP_MAGIC_COOKIE:
        return None
    xid = pkt[4:8]
    flags = struct.unpack("!H", pkt[10:12])[0]
    chaddr = pkt[28:34]
    mac = normalize_mac(chaddr.hex())
    opts = parse_dhcp_options(pkt[240:])
    msg_type = opts.get(53, b"\x00")[0] if 53 in opts else 0
    if msg_type not in (DHCPDISCOVER, DHCPREQUEST):
        return None
    vendor = opts.get(60, b"").decode("ascii", errors="ignore")
    arch_code = struct.unpack("!H", opts[93][:2])[0] if 93 in opts and len(opts[93]) >= 2 else 0
    is_pxe = vendor.startswith("PXEClient") or vendor.startswith("HTTPClient") or (93 in opts)
    is_http_boot = vendor.startswith("HTTPClient") or arch_code in (ARCH_HTTP_X64 + ARCH_HTTP_ARM64)
    is_ipxe = (175 in opts) or (b"iPXE" in opts.get(77, b""))
    req_ip = socket.inet_ntoa(opts[50]) if 50 in opts and len(opts[50]) == 4 else ""
    return {
        "xid": xid,
        "flags": flags,
        "htype": htype,
        "chaddr": chaddr,
        "mac": mac,
        "msg_type": msg_type,
        "vendor": vendor,
        "arch_code": arch_code,
        "is_pxe": is_pxe,
        "is_http_boot": is_http_boot,
        "is_ipxe": is_ipxe,
        "requested_ip": req_ip,
    }


def select_bootfile(req: Dict[str, Any], http_base: str, artifacts_dir: Path) -> str:
    mac_slug = req["mac"].replace(":", "")
    if req.get("is_ipxe"):
        return f"{http_base}/boot/{mac_slug}.ipxe"
    if req.get("is_http_boot"):
        isos = sorted(artifacts_dir.glob("*.iso")) if artifacts_dir.is_dir() else []
        if isos:
            return f"{http_base}/artifacts/{isos[0].name}"
        return f"{http_base}/boot/{mac_slug}.ipxe"
    arch = int(req.get("arch_code", 0))
    if arch in ARCH_EFI_ARM64:
        return "ipxe-arm64.efi"
    if arch in ARCH_EFI_X64:
        return "ipxe-x86_64.efi"
    return "undionly.kpxe"


class LeasePool:
    """Thread-safe deterministic IPv4 lease pool for direct-cable Ethernet PXE."""

    def __init__(self, subnet_cidr: str) -> None:
        iface = ipaddress.IPv4Interface(subnet_cidr)
        self.server_ip = str(iface.ip)
        self.netmask = str(iface.network.netmask)
        hosts = [str(h) for h in iface.network.hosts() if str(h) != self.server_ip]
        if len(hosts) >= 120:
            self.pool = hosts[99:200]
        else:
            self.pool = hosts
        self._lock = threading.Lock()
        self._leases: Dict[str, str] = {}

    def allocate(self, mac: str, requested_ip: str = "") -> str:
        with self._lock:
            if mac in self._leases:
                return self._leases[mac]
            used = set(self._leases.values())
            if requested_ip and requested_ip in self.pool and requested_ip not in used:
                self._leases[mac] = requested_ip
                return requested_ip
            for cand in self.pool:
                if cand not in used:
                    self._leases[mac] = cand
                    return cand
            raise RuntimeError("DHCP lease pool exhausted")

    def snapshot(self) -> Dict[str, str]:
        with self._lock:
            return dict(self._leases)


def build_dhcp_reply(
    req: Dict[str, Any],
    *,
    server_ip: str,
    bootfile: str,
    mode: str = "direct",
    lease_ip: str = "0.0.0.0",
    netmask: str = "255.255.255.0",
    lease_seconds: int = 1800,
) -> bytes:
    """Build a valid RFC 2131 / PXE 2.1 DHCPOFFER or DHCPACK packet."""
    reply_type = DHCPOFFER if req["msg_type"] == DHCPDISCOVER else DHCPACK
    yiaddr = socket.inet_aton(lease_ip if mode == "direct" else "0.0.0.0")
    siaddr = socket.inet_aton(server_ip)
    chaddr_padded = req["chaddr"] + b"\x00" * (16 - len(req["chaddr"]))
    bootfile_bytes = bootfile.encode("ascii", errors="ignore")
    file_field = bootfile_bytes[:128].ljust(128, b"\x00")

    header = struct.pack(
        "!BBBBIHH4s4s4s4s16s64s128s",
        BOOTREPLY,
        req.get("htype", 1),
        6,
        0,
        struct.unpack("!I", req["xid"])[0],
        0,
        req.get("flags", 0),
        b"\x00\x00\x00\x00",
        yiaddr,
        siaddr,
        b"\x00\x00\x00\x00",
        chaddr_padded,
        b"\x00" * 64,
        file_field,
    )

    opts = bytearray(DHCP_MAGIC_COOKIE)
    opts += _pack_option(53, bytes([reply_type]))
    opts += _pack_option(54, siaddr)
    if mode == "direct":
        opts += _pack_option(1, socket.inet_aton(netmask))
        opts += _pack_option(3, siaddr)
        opts += _pack_option(6, siaddr + socket.inet_aton("1.1.1.1"))
        opts += _pack_option(51, struct.pack("!I", lease_seconds))
    if req.get("is_http_boot"):
        opts += _pack_option(60, b"HTTPClient")
    elif req.get("is_pxe"):
        opts += _pack_option(60, b"PXEClient")
    if bootfile_bytes:
        opts += _pack_option(66, server_ip.encode("ascii"))
        opts += _pack_option(67, bootfile_bytes)
    opts.append(255)
    return header + bytes(opts)


class PortableDHCPServer:
    """UDP 67 (+ UDP 4011 in proxy mode) DHCP/ProxyDHCP responder scoped to one Ethernet NIC."""

    def __init__(
        self,
        *,
        server_ip: str,
        iface: str,
        mode: str,
        lease_pool: LeasePool,
        bootfile_resolver: Callable[[Dict[str, Any]], str],
        port: int = 67,
        events: Optional["EventRing"] = None,
    ) -> None:
        self.server_ip = server_ip
        self.iface = iface
        self.mode = mode
        self.lease_pool = lease_pool
        self.bootfile_resolver = bootfile_resolver
        self.port = port
        self.events = events
        self._sock: Optional[socket.socket] = None
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> int:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        if self.iface and hasattr(socket, "SO_BINDTODEVICE"):
            try:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, self.iface.encode("utf-8") + b"\x00")
            except PermissionError:
                pass
        bind_ip = "0.0.0.0" if self.port == 67 else self.server_ip
        s.bind((bind_ip, self.port))
        s.settimeout(0.5)
        self._sock = s
        actual_port = s.getsockname()[1]
        self._thread = threading.Thread(target=self._loop, name=f"adk-pxe-dhcp-{actual_port}", daemon=True)
        self._thread.start()
        return actual_port

    def _loop(self) -> None:
        assert self._sock is not None
        while not self._stop.is_set():
            try:
                data, addr = self._sock.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            req = parse_dhcp_packet(data)
            if not req:
                continue
            if self.mode == "proxy" and not req["is_pxe"]:
                continue
            bootfile = self.bootfile_resolver(req)
            lease_ip = "0.0.0.0"
            if self.mode == "direct":
                lease_ip = self.lease_pool.allocate(req["mac"], req.get("requested_ip", ""))
            reply = build_dhcp_reply(
                req,
                server_ip=self.server_ip,
                bootfile=bootfile,
                mode=self.mode,
                lease_ip=lease_ip,
                netmask=self.lease_pool.netmask,
            )
            dst = ("255.255.255.255", 68) if addr[0] == "0.0.0.0" or (req["flags"] & 0x8000) else addr
            try:
                self._sock.sendto(reply, dst)
                if self.events is not None:
                    kind = "OFFER" if req["msg_type"] == DHCPDISCOVER else "ACK"
                    self.events.add(
                        "DHCP",
                        f"{kind} {req['mac']} -> {lease_ip} (bootfile={bootfile})",
                    )
            except OSError:
                pass

    def stop(self) -> None:
        self._stop.set()
        if self._sock:
            try:
                self._sock.close()
            except OSError:
                pass


class PortableTFTPServer:
    """Read-only jailed RFC 1350 + RFC 2348 (blksize/tsize) TFTP server."""

    def __init__(
        self,
        tftp_dir: Path,
        bind_host: str,
        port: int = DEFAULT_TFTP_PORT,
        events: Optional["EventRing"] = None,
    ) -> None:
        self.tftp_dir = tftp_dir.resolve()
        self.bind_host = bind_host
        self.port = port
        self.events = events
        self._sock: Optional[socket.socket] = None
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def _safe_path(self, filename: str) -> Optional[Path]:
        clean = filename.lstrip("/\\").replace("\\", "/")
        if not clean or ".." in clean.split("/"):
            return None
        cand = (self.tftp_dir / clean).resolve()
        try:
            cand.relative_to(self.tftp_dir)
        except ValueError:
            return None
        return cand if cand.is_file() else None

    def start(self) -> int:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind((self.bind_host, self.port))
        s.settimeout(0.5)
        self._sock = s
        actual_port = s.getsockname()[1]
        self._thread = threading.Thread(target=self._loop, name="adk-pxe-tftp", daemon=True)
        self._thread.start()
        return actual_port

    def _loop(self) -> None:
        assert self._sock is not None
        while not self._stop.is_set():
            try:
                pkt, client = self._sock.recvfrom(2048)
            except socket.timeout:
                continue
            except OSError:
                break
            if len(pkt) < 4:
                continue
            opcode = struct.unpack("!H", pkt[:2])[0]
            if opcode != 1:  # RRQ only
                continue
            parts = pkt[2:].split(b"\x00")
            if len(parts) < 2:
                continue
            filename = parts[0].decode("ascii", errors="ignore")
            opts: Dict[str, str] = {}
            idx = 2
            while idx + 1 < len(parts) and parts[idx]:
                opts[parts[idx].decode("ascii", errors="ignore").lower()] = parts[idx + 1].decode("ascii", errors="ignore")
                idx += 2
            threading.Thread(
                target=self._serve_file,
                args=(client, filename, opts),
                daemon=True,
            ).start()

    def _serve_file(self, client: Tuple[str, int], filename: str, opts: Dict[str, str]) -> None:
        tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        tx.settimeout(2.0)
        try:
            target = self._safe_path(filename)
            if not target:
                err = struct.pack("!HH", 5, 1) + b"File not found\x00"
                tx.sendto(err, client)
                return
            data = target.read_bytes()
            if self.events is not None:
                self.events.add("TFTP", f"Serving {target.name} ({len(data)} bytes) to {client[0]}")
            blksize = 512
            oack_parts: List[bytes] = []
            if "blksize" in opts:
                try:
                    blksize = max(512, min(1468, int(opts["blksize"])))
                    oack_parts.extend([b"blksize", str(blksize).encode("ascii")])
                except ValueError:
                    pass
            if "tsize" in opts:
                oack_parts.extend([b"tsize", str(len(data)).encode("ascii")])
            if oack_parts:
                oack = struct.pack("!H", 6) + b"\x00".join(oack_parts) + b"\x00"
                tx.sendto(oack, client)
                ack, _ = tx.recvfrom(512)
                if len(ack) < 4 or struct.unpack("!HH", ack[:4]) != (4, 0):
                    return
            block = 1
            offset = 0
            while True:
                chunk = data[offset : offset + blksize]
                pkt = struct.pack("!HH", 3, block & 0xFFFF) + chunk
                acked = False
                for _attempt in range(5):
                    tx.sendto(pkt, client)
                    try:
                        resp, _ = tx.recvfrom(512)
                        if len(resp) >= 4 and struct.unpack("!HH", resp[:4]) == (4, block & 0xFFFF):
                            acked = True
                            break
                    except socket.timeout:
                        continue
                if not acked:
                    return
                if len(chunk) < blksize:
                    break
                offset += blksize
                block += 1
        except OSError:
            pass
        finally:
            tx.close()

    def stop(self) -> None:
        self._stop.set()
        if self._sock:
            try:
                self._sock.close()
            except OSError:
                pass


def render_ipxe_script(base_url: str, mac: str, artifacts_dir: Path) -> str:
    """Render a deterministic #!ipxe script for direct kernel/initrd, staged ISO, or rescue menu."""
    lines = [
        "#!ipxe",
        f"echo AitherOS Portable PXE ({base_url}) -> MAC {mac}",
    ]
    kernel = artifacts_dir / "vmlinuz"
    initrd = artifacts_dir / "initramfs.img"
    seed_url = f"{base_url}/seed/{mac.replace(':', '')}.json"
    if kernel.is_file() and initrd.is_file():
        lines += [
            f"kernel {base_url}/artifacts/vmlinuz initrd=initramfs.img awnix.seed={seed_url} ip=dhcp",
            f"initrd {base_url}/artifacts/initramfs.img",
            "boot",
        ]
        return "\n".join(lines) + "\n"
    isos = sorted(artifacts_dir.glob("*.iso")) if artifacts_dir.is_dir() else []
    if isos:
        iso_name = isos[0].name
        lines += [
            f"echo Booting staged ISO {iso_name} ...",
            f"sanboot --no-describe --drive 0x80 {base_url}/artifacts/{iso_name}",
        ]
        return "\n".join(lines) + "\n"
    lines += [
        "echo No local vmlinuz/initramfs.img or .iso staged in artifacts/; chaining netboot.xyz or local boot.",
        "menu AitherOS Portable PXE Rescue",
        "item local   Boot from local disk",
        "item netboot Chain netboot.xyz (requires upstream internet)",
        "item shell   Drop to iPXE shell",
        "choose --default local --timeout 8000 target && goto ${target}",
        ":local",
        "exit 0",
        ":netboot",
        "chain --autofree https://boot.netboot.xyz/ipxe/netboot.xyz.efi || goto shell",
        ":shell",
        "shell",
    ]
    return "\n".join(lines) + "\n"


def collect_operator_ssh_keys() -> List[str]:
    keys: List[str] = []
    for cand in (
        Path.home() / ".ssh" / "id_ed25519.pub",
        Path.home() / ".ssh" / "id_rsa.pub",
        Path("/root/.ssh/authorized_keys"),
    ):
        try:
            if not cand.is_file():
                continue
            lines = cand.read_text(encoding="utf-8", errors="ignore").splitlines()
        except OSError:
            continue
        if True:
            for ln in lines:
                s = ln.strip()
                if s and not s.startswith("#") and s not in keys:
                    keys.append(s)
    return keys



UI_HTML = '<!doctype html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n<meta name="viewport" content="width=device-width,initial-scale=1">\n<title>AitherOS Portable PXE</title>\n<style>\n:root{--bg:#07080b;--card:#0d1017;--card2:#121722;--border:#1e293b;--ink:#f1f5f9;--muted:#94a3b8;--accent:#00e5ff;--ok:#2ee59d;--warn:#f59e0b;--bad:#ef4444}\n*{box-sizing:border-box}\nbody{margin:0;background:var(--bg);color:var(--ink);font:14px/1.5 ui-sans-serif,system-ui,-apple-system,Segoe UI,Roboto,sans-serif}\n.wrap{max-width:1120px;margin:0 auto;padding:20px}\nheader{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:12px;padding-bottom:16px;border-bottom:1px solid var(--border);margin-bottom:18px}\n.brand{display:flex;align-items:center;gap:12px}\n.dot{width:12px;height:12px;border-radius:50%;background:var(--muted);box-shadow:0 0 12px currentColor}\n.dot.live{background:var(--ok);color:var(--ok)}\n.dot.standby{background:var(--warn);color:var(--warn)}\nh1{font-size:18px;margin:0;letter-spacing:.01em}\n.sub{color:var(--muted);font-size:12px;margin-top:2px}\n.pill{display:inline-flex;align-items:center;gap:6px;padding:4px 10px;border-radius:999px;font-size:12px;font-weight:600;border:1px solid var(--border);background:var(--card2)}\n.pill.ok{border-color:rgba(46,229,157,.35);color:var(--ok);background:rgba(46,229,157,.08)}\n.pill.warn{border-color:rgba(245,158,11,.35);color:var(--warn);background:rgba(245,158,11,.08)}\n.pill.accent{border-color:rgba(0,229,255,.35);color:var(--accent);background:rgba(0,229,255,.08)}\n.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(320px,1fr));gap:14px}\n.card{background:var(--card);border:1px solid var(--border);border-radius:12px;padding:16px}\n.card h2{font-size:13px;text-transform:uppercase;letter-spacing:.08em;color:var(--muted);margin:0 0 12px;display:flex;align-items:center;justify-content:space-between}\nlabel{display:block;font-size:12px;color:var(--muted);margin:8px 0 4px}\nselect,input{width:100%;padding:8px 10px;border-radius:8px;border:1px solid var(--border);background:var(--card2);color:var(--ink);font:inherit}\n.row{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-top:12px}\nbutton{cursor:pointer;border:1px solid var(--border);background:var(--card2);color:var(--ink);padding:8px 14px;border-radius:8px;font-weight:600;font-size:13px;transition:.15s}\nbutton:hover{border-color:var(--accent)}\nbutton.primary{background:var(--accent);color:#041016;border-color:var(--accent)}\nbutton.danger{background:rgba(239,68,68,.12);color:#fca5a5;border-color:rgba(239,68,68,.4)}\nbutton.sm{padding:4px 9px;font-size:12px}\n.drop{border:1.5px dashed var(--border);border-radius:10px;padding:18px;text-align:center;color:var(--muted);margin-top:10px;transition:.15s}\n.drop.over{border-color:var(--accent);color:var(--accent);background:rgba(0,229,255,.05)}\ntable{width:100%;border-collapse:collapse;font-size:13px}\nth,td{text-align:left;padding:7px 8px;border-bottom:1px solid rgba(30,41,59,.6)}\nth{color:var(--muted);font-weight:600;font-size:11px;text-transform:uppercase;letter-spacing:.06em}\ncode,pre{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}\npre{background:#05070b;border:1px solid var(--border);border-radius:8px;padding:12px;overflow:auto;max-height:240px;font-size:12px;color:#cbd5e1;margin:8px 0 0}\n.list-item{display:flex;align-items:center;justify-content:space-between;gap:8px;padding:7px 0;border-bottom:1px solid rgba(30,41,59,.5)}\n.list-item:last-child{border-bottom:none}\n.muted{color:var(--muted);font-size:12px}\n.toast{position:fixed;right:18px;bottom:18px;background:var(--card2);border:1px solid var(--accent);color:var(--ink);padding:10px 14px;border-radius:10px;font-size:13px;display:none;z-index:99}\n</style>\n</head>\n<body>\n<div class="wrap">\n  <header>\n    <div class="brand">\n      <div id="statusDot" class="dot standby"></div>\n      <div>\n        <h1>AitherOS Portable PXE</h1>\n        <div id="subtitle" class="sub">Zero-router bare-metal netboot &amp; awnix provisioning over wired Ethernet</div>\n      </div>\n    </div>\n    <div class="row" style="margin:0">\n      <span id="modePill" class="pill accent">STANDBY</span>\n      <span id="nicPill" class="pill">NIC: —</span>\n      <span id="ipPill" class="pill">IP: —</span>\n    </div>\n  </header>\n\n  <div class="grid">\n    <section class="card">\n      <h2>Interface &amp; Boot Mode</h2>\n      <label for="ifaceSel">Wired Ethernet Interface</label>\n      <select id="ifaceSel"></select>\n      <label for="modeSel">DHCP / PXE Mode</label>\n      <select id="modeSel">\n        <option value="direct">Direct Cable (Built-in DHCP + TFTP + HTTP — no router needed)</option>\n        <option value="proxy">Existing LAN (Router-safe ProxyDHCP + TFTP + HTTP)</option>\n      </select>\n      <label for="subnetIn">Direct-Cable Subnet (CIDR)</label>\n      <input id="subnetIn" value="10.77.99.1/24">\n      <div class="row">\n        <button id="armBtn" class="primary" onclick="armPxe()">Arm &amp; Start PXE</button>\n        <button id="disarmBtn" class="danger" onclick="disarmPxe()">Disarm &amp; Stop</button>\n      </div>\n      <div id="ctrlHint" class="muted" style="margin-top:8px"></div>\n    </section>\n\n    <section class="card">\n      <h2>Offline iPXE Chainloaders <span id="chainPill" class="pill">—</span></h2>\n      <div id="chainList" class="muted">Loading…</div>\n      <div class="muted" style="margin-top:10px">\n        Pre-baked in <code>awnix-base</code> via <code>ipxe-bootimgs-x86</code> &amp; <code>ipxe-bootimgs-aarch64</code>.\n        Supports UEFI x86_64, UEFI ARM64, UEFI HTTP Boot, and Legacy BIOS.\n      </div>\n    </section>\n\n    <section class="card">\n      <h2>Boot Artifacts (ISO / Kernel / Initrd)</h2>\n      <div id="artList" class="muted">No artifacts staged yet.</div>\n      <div id="dropZone" class="drop" onclick="document.getElementById(\'fileIn\').click()">\n        Drop <code>awnix.iso</code>, <code>vmlinuz</code>, or <code>initramfs.img</code> here — or click to upload\n        <input id="fileIn" type="file" style="display:none" onchange="uploadFiles(this.files)">\n      </div>\n      <div style="margin-top:12px;padding-top:10px;border-top:1px solid var(--border)">\n        <label for="pullUrlIn">Pull Image by URL (GitHub Release / Home Fleet)</label>\n        <input id="pullUrlIn" placeholder="https://github.com/.../awnix.iso or http://<mesh-host>:8141/artifacts/awnix.iso">\n        <div class="row" style="margin-top:8px">\n          <input id="pullNameIn" placeholder="Filename (optional)" style="flex:1;min-width:140px">\n          <input id="pullShaIn" placeholder="SHA-256 (optional)" style="flex:1;min-width:140px">\n          <button id="pullBtn" class="primary" onclick="pullArtifact()">Pull Image</button>\n        </div>\n      </div>\n    </section>\n  </div>\n\n  <div class="grid" style="margin-top:14px">\n    <section class="card">\n      <h2>Connected Targets &amp; Leases <span id="leaseCount" class="pill">0</span></h2>\n      <table>\n        <thead><tr><th>MAC</th><th>IP Lease</th><th>Inspect</th></tr></thead>\n        <tbody id="leaseRows"><tr><td colspan="3" class="muted">Plug Ethernet cable into target PC and boot via PXE / UEFI Network Boot.</td></tr></tbody>\n      </table>\n    </section>\n\n    <section class="card">\n      <h2>Live iPXE &amp; Seed Preview\n        <span>\n          <button class="sm" onclick="previewUrl(\'/boot/000000000000.ipxe\')">iPXE</button>\n          <button class="sm" onclick="previewUrl(\'/seed/000000000000.json\')">awnix-seed.json</button>\n        </span>\n      </h2>\n      <pre id="previewBox">Loading…</pre>\n    </section>\n  </div>\n\n  <section class="card" style="margin-top:14px">\n    <h2>Live PXE / TFTP / HTTP Event Feed</h2>\n    <pre id="eventBox">Waiting for PXE / DHCP / TFTP / HTTP activity…</pre>\n  </section>\n</div>\n<div id="toast" class="toast"></div>\n<script>\nconst $ = id => document.getElementById(id);\nfunction toast(msg){const t=$(\'toast\');t.textContent=msg;t.style.display=\'block\';clearTimeout(t._tm);t._tm=setTimeout(()=>t.style.display=\'none\',3500);}\nfunction fmtBytes(n){if(n<1024)return n+\' B\';if(n<1048576)return (n/1024).toFixed(1)+\' KB\';if(n<1073741824)return (n/1048576).toFixed(1)+\' MB\';return (n/1073741824).toFixed(2)+\' GB\';}\n\nasync function previewUrl(u){\n  try{const r=await fetch(u);$(\'previewBox\').textContent=await r.text();}catch(e){$(\'previewBox\').textContent=\'Error: \'+e;}\n}\n\nasync function refresh(){\n  try{\n    const st=await (await fetch(\'/api/state\')).json();\n    const live = st.pxe_active || (st.service_state === \'active\');\n    $(\'statusDot\').className = \'dot \' + (live ? \'live\' : \'standby\');\n    $(\'modePill\').textContent = live ? (\'LIVE · \' + (st.mode||\'direct\').toUpperCase()) : \'STANDBY (UI ONLY)\';\n    $(\'modePill\').className = \'pill \' + (live ? \'ok\' : \'warn\');\n    $(\'nicPill\').textContent = \'NIC: \' + (st.iface || st.selected_iface || \'none\');\n    $(\'ipPill\').textContent = \'IP: \' + (st.server_ip || \'127.0.0.1\') + \':\' + (st.http_port || 8141);\n\n    const sel=$(\'ifaceSel\');\n    const prev=sel.value;\n    const nics=st.ethernet_interfaces||[];\n    if(nics.length){\n      sel.innerHTML=nics.map(n=>`<option value="${n.name}">${n.name} (${n.carrier?\'CABLE PLUGGED\':\'no cable\'} · ${n.mac||\'—\'})</option>`).join(\'\');\n      if(prev && nics.some(n=>n.name===prev)) sel.value=prev;\n      else if(st.iface && nics.some(n=>n.name===st.iface)) sel.value=st.iface;\n    }else{\n      sel.innerHTML=\'<option value="">No wired Ethernet NIC detected</option>\';\n    }\n\n    const ch=st.chainloaders||{};\n    const readyCount=Object.values(ch).filter(Boolean).length;\n    $(\'chainPill\').textContent=readyCount+\'/\'+Object.keys(ch).length+\' ready\';\n    $(\'chainPill\').className=\'pill \'+(readyCount>0?\'ok\':\'warn\');\n    $(\'chainList\').innerHTML=Object.entries(ch).map(([k,v])=>`<div class="list-item"><code>${k}</code><span class="pill ${v?\'ok\':\'warn\'}">${v?\'READY\':\'MISSING\'}</span></div>`).join(\'\');\n\n    const arts=st.artifact_details||[];\n    $(\'artList\').innerHTML=arts.length ? arts.map(a=>`<div class="list-item"><div><code>${a.name}</code> <span class="muted">(${fmtBytes(a.size)})</span></div><button class="sm danger" onclick="delArt(\'${a.name}\')">Remove</button></div>`).join(\'\') : \'<div class="muted">No ISO/kernel staged yet — rescue iPXE menu + netboot.xyz fallback is active.</div>\';\n\n    const leases=Object.entries(st.leases||{});\n    $(\'leaseCount\').textContent=leases.length;\n    $(\'leaseRows\').innerHTML=leases.length ? leases.map(([mac,ip])=>`<tr><td><code>${mac}</code></td><td><code>${ip}</code></td><td><button class="sm" onclick="previewUrl(\'/boot/${mac.replace(/:/g,\'\')}.ipxe\')">iPXE</button> <button class="sm" onclick="previewUrl(\'/seed/${mac.replace(/:/g,\'\')}.json\')">Seed</button></td></tr>`).join(\'\') : \'<tr><td colspan="3" class="muted">No active DHCP leases yet — plug target PC into Ethernet and press F12 / Network Boot.</td></tr>\';\n\n    const ev=st.events||[];\n    $(\'eventBox\').textContent=ev.length ? ev.slice(-40).join(\'\\n\') : \'Listening — events appear here as soon as a target PC sends DHCP/PXE/TFTP/HTTP requests.\';\n    $(\'ctrlHint\').textContent = st.service_state === \'active\'\n      ? \'Systemd unit aither-pxe-server.service is active.\'\n      : \'Tip: click Arm & Start PXE (or run: sudo adk mesh pxe enable --iface \' + (st.selected_iface||\'eth0\') + \')\';\n  }catch(e){}\n}\n\nasync function armPxe(){\n  const body={iface:$(\'ifaceSel\').value, mode:$(\'modeSel\').value, subnet:$(\'subnetIn\').value};\n  const r=await fetch(\'/api/control/enable\',{method:\'POST\',headers:{\'Content-Type\':\'application/json\'},body:JSON.stringify(body)});\n  const j=await r.json();\n  toast(j.ok ? \'Portable PXE armed & live!\' : (\'Could not arm: \' + (j.error||\'needs root / pkexec\')));\n  refresh();\n}\nasync function disarmPxe(){\n  const r=await fetch(\'/api/control/disable\',{method:\'POST\'});\n  const j=await r.json();\n  toast(j.ok ? \'Portable PXE disarmed.\' : (\'Error: \' + (j.error||\'failed\')));\n  refresh();\n}\nasync function uploadFiles(files){\n  for(const f of files){\n    toast(\'Uploading \' + f.name + \'…\');\n    const r=await fetch(\'/api/artifacts/upload?name=\'+encodeURIComponent(f.name),{method:\'POST\',body:f});\n    const j=await r.json();\n    toast(j.ok ? (\'Staged \' + j.name + \' (\' + fmtBytes(j.size) + \')\') : (\'Upload failed: \' + j.error));\n  }\n  refresh();\n  previewUrl(\'/boot/000000000000.ipxe\');\n}\nasync function delArt(name){\n  const r=await fetch(\'/api/artifacts/\'+encodeURIComponent(name),{method:\'DELETE\'});\n  const j=await r.json();\n  toast(j.ok ? (\'Removed \' + name) : (\'Failed: \' + j.error));\n  refresh();\n}\nasync function pullArtifact(){\n  const url=$(\'pullUrlIn\').value.trim();\n  if(!url){toast(\'Enter an https:// or http://100.64.* URL\');return;}\n  const name=$(\'pullNameIn\').value.trim();\n  const sha256=$(\'pullShaIn\').value.trim();\n  const btn=$(\'pullBtn\');\n  btn.disabled=true; btn.textContent=\'Pulling…\';\n  toast(\'Pulling image from URL…\');\n  try{\n    const r=await fetch(\'/api/artifacts/pull\',{method:\'POST\',headers:{\'Content-Type\':\'application/json\'},body:JSON.stringify({url,name,sha256})});\n    const j=await r.json();\n    if(j.ok){\n      toast(\'Staged \' + j.name + \' (\' + fmtBytes(j.size) + \')\');\n      $(\'pullUrlIn\').value=\'\'; $(\'pullNameIn\').value=\'\'; $(\'pullShaIn\').value=\'\';\n      refresh();\n      previewUrl(\'/boot/000000000000.ipxe\');\n    }else{\n      toast(\'Pull failed: \' + (j.error||\'error\'));\n    }\n  }catch(e){\n    toast(\'Pull error: \' + e);\n  }finally{\n    btn.disabled=false; btn.textContent=\'Pull Image\';\n  }\n}\n\nconst dz=$(\'dropZone\');\ndz.addEventListener(\'dragover\',e=>{e.preventDefault();dz.classList.add(\'over\');});\ndz.addEventListener(\'dragleave\',()=>dz.classList.remove(\'over\'));\ndz.addEventListener(\'drop\',e=>{e.preventDefault();dz.classList.remove(\'over\');uploadFiles(e.dataTransfer.files);});\n\nrefresh();\npreviewUrl(\'/boot/000000000000.ipxe\');\nsetInterval(refresh, 3000);\n</script>\n</body>\n</html>\n'


class EventRing:
    """Thread-safe ring buffer of live DHCP / TFTP / HTTP boot events for the UI."""

    def __init__(self, maxlen: int = 120) -> None:
        self._lock = threading.Lock()
        self._buf: deque[str] = deque(maxlen=maxlen)

    def add(self, kind: str, message: str) -> None:
        ts = time.strftime("%H:%M:%S")
        with self._lock:
            self._buf.append(f"[{ts}] [{kind}] {message}")

    def list(self) -> List[str]:
        with self._lock:
            return list(self._buf)


def resolve_state_dir(state_dir: Path = DEFAULT_STATE_DIR) -> Path:
    """Prefer ``state_dir`` (default ``/var/lib/awboot``) when writable/creatable, else ``~/.awboot``."""
    try:
        if state_dir.exists():
            if state_dir.is_dir() and os.access(state_dir, os.W_OK | os.X_OK):
                return state_dir
        elif state_dir.parent.exists() and os.access(state_dir.parent, os.W_OK | os.X_OK):
            return state_dir
    except OSError:
        pass
    return Path.home() / ".awboot"


def read_pxe_env(env_path: Optional[Path] = None) -> Dict[str, str]:
    """Parse ``KEY=VALUE`` pairs from ``/etc/aither/pxe-server.env``."""
    path = env_path or ENV_PATH
    env_vals: Dict[str, str] = {}
    try:
        if path.is_file():
            for ln in path.read_text(encoding="utf-8", errors="ignore").splitlines():
                s = ln.strip()
                if "=" in s and not s.startswith("#"):
                    k, v = s.split("=", 1)
                    env_vals[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return env_vals


def daemon_http_base_url(env_path: Optional[Path] = None) -> Optional[str]:
    """Return ``http://<subnet_ip>:<http_port>`` from ``pxe-server.env`` if configured."""
    env_vals = read_pxe_env(env_path)
    if not env_vals:
        return None
    subnet = env_vals.get("AITHER_PXE_SUBNET", DEFAULT_SUBNET)
    try:
        server_ip = str(ipaddress.IPv4Interface(subnet).ip)
    except ValueError:
        return None
    try:
        http_port = int(env_vals.get("AITHER_PXE_HTTP_PORT", str(DEFAULT_HTTP_PORT)))
    except ValueError:
        http_port = DEFAULT_HTTP_PORT
    return f"http://{server_ip}:{http_port}"


def _service_is_active(service_name: str = SERVICE_NAME) -> Tuple[bool, str]:
    try:
        r = subprocess.run(["systemctl", "is-active", service_name], capture_output=True, text=True, timeout=2)
        state = (r.stdout or r.stderr).strip() or "inactive"
        return state == "active", state
    except Exception:
        return False, "no-systemd"


def safe_artifact_name(raw: str) -> Optional[str]:
    """Validate an artifact filename (flat basename only, no path traversal or hidden temp files)."""
    unquoted = urllib.parse.unquote(raw or "").strip()
    if not unquoted or "/" in unquoted or "\\" in unquoted or ".." in unquoted:
        return None
    name = Path(unquoted).name
    if not name or name in (".", "..") or name.startswith(".") or name.endswith(".part"):
        return None
    return name


def validate_artifact_pull_url(raw_url: str) -> str:
    """Validate that an artifact pull URL is ``https://`` or private AitherMesh ``http://100.64.*``."""
    url = (raw_url or "").strip()
    if not url or any(ch in url for ch in ("\r", "\n", "\x00")):
        raise ValueError("invalid artifact URL")
    parsed = urllib.parse.urlsplit(url)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise ValueError("artifact URL is missing a hostname")
    if scheme == "https":
        return url
    if scheme == "http":
        try:
            ip = ipaddress.IPv4Address(host)
        except ValueError as exc:
            raise ValueError("http:// is only allowed for private AitherMesh 100.64.* peers") from exc
        if ip in _AITHERMESH_CGNAT_NET:
            return url
        raise ValueError("http:// is only allowed for private AitherMesh 100.64.* peers")
    raise ValueError(f"unsupported URL scheme {scheme!r}; use https:// or http://100.64.*")


class _SafeArtifactRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        validate_artifact_pull_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def pull_artifact_from_url(
    url: str,
    artifacts_dir: Path,
    *,
    name: str = "",
    sha256: str = "",
    timeout: float = 60.0,
    opener: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    """Stream an artifact from ``https://`` or ``http://100.64.*`` via a ``.part`` file, verify SHA-256, and install atomically."""
    safe_url = validate_artifact_pull_url(url)
    raw_name = (name or "").strip()
    if not raw_name:
        raw_name = Path(urllib.parse.urlsplit(safe_url).path).name
    safe = safe_artifact_name(raw_name)
    if not safe:
        raise ValueError("invalid or missing artifact filename")
    expected_sha = (sha256 or "").strip().lower()
    if expected_sha and not _SHA256_HEX_RE.match(expected_sha):
        raise ValueError("sha256 must be a 64-character hex digest")

    root = artifacts_dir.resolve()
    root.mkdir(parents=True, exist_ok=True)
    dst = (root / safe).resolve()
    try:
        dst.relative_to(root)
    except ValueError as exc:
        raise ValueError("forbidden artifact path") from exc

    part = (root / f".{safe}.{os.getpid()}.{time.time_ns()}.part").resolve()
    try:
        part.relative_to(root)
    except ValueError as exc:
        raise ValueError("forbidden temp artifact path") from exc

    req = urllib.request.Request(safe_url, headers={"User-Agent": "aither-portable-pxe/1"})
    open_fn = opener or urllib.request.build_opener(_SafeArtifactRedirectHandler).open
    hasher = hashlib.sha256()
    total = 0
    try:
        with open_fn(req, timeout=timeout) as resp, part.open("wb") as fh:
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                fh.write(chunk)
                hasher.update(chunk)
                total += len(chunk)
        if total <= 0:
            raise ValueError("downloaded artifact was empty")
        actual_sha = hasher.hexdigest()
        if expected_sha and actual_sha != expected_sha:
            raise ValueError(f"SHA-256 mismatch: expected {expected_sha}, got {actual_sha}")
        os.replace(part, dst)
    except Exception:
        try:
            if part.exists():
                part.unlink()
        except OSError:
            pass
        raise
    return {"ok": True, "name": safe, "size": total, "sha256": actual_sha, "url": safe_url}


def parse_default_egress_iface(route_output: str, exclude_iface: str = "") -> Optional[str]:
    """Extract the default egress interface from ``ip route show default`` output."""
    for raw_line in (route_output or "").splitlines():
        tokens = raw_line.strip().split()
        if not tokens or tokens[0] != "default":
            continue
        try:
            dev_idx = tokens.index("dev")
            cand = tokens[dev_idx + 1]
        except (ValueError, IndexError):
            continue
        if not _IFACE_NAME_RE.match(cand):
            continue
        if exclude_iface and cand == exclude_iface:
            continue
        return cand
    return None


def detect_default_egress_iface(exclude_iface: str = "") -> Optional[str]:
    """Query ``ip route show default`` and return the default egress interface name."""
    try:
        r = subprocess.run(
            ["ip", "route", "show", "default"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        if r.returncode != 0:
            return None
        return parse_default_egress_iface(r.stdout, exclude_iface=exclude_iface)
    except Exception:
        return None


def build_nat_ruleset(pxe_iface: str, egress_iface: str, subnet_cidr: str) -> str:
    """Build a scoped ``nftables`` ``table inet aither_pxe_nat`` ruleset for direct-mode PXE NAT."""
    if not _IFACE_NAME_RE.match(pxe_iface or ""):
        raise ValueError(f"invalid PXE interface name: {pxe_iface!r}")
    if not _IFACE_NAME_RE.match(egress_iface or ""):
        raise ValueError(f"invalid egress interface name: {egress_iface!r}")
    if pxe_iface == egress_iface:
        raise ValueError(f"PXE interface and egress interface cannot be the same ({pxe_iface!r})")
    network = str(ipaddress.IPv4Interface(subnet_cidr).network)
    return (
        f"table inet {NFT_NAT_TABLE} {{}}\n"
        f"delete table inet {NFT_NAT_TABLE}\n"
        f"table inet {NFT_NAT_TABLE} {{\n"
        f"    chain forward {{\n"
        f"        type filter hook forward priority 0; policy accept;\n"
        f"        iifname \"{pxe_iface}\" oifname \"{egress_iface}\" accept\n"
        f"        iifname \"{egress_iface}\" oifname \"{pxe_iface}\" ct state established,related accept\n"
        f"    }}\n"
        f"    chain postrouting {{\n"
        f"        type nat hook postrouting priority srcnat; policy accept;\n"
        f"        ip saddr {network} oifname \"{egress_iface}\" masquerade\n"
        f"    }}\n"
        f"}}\n"
    )


def build_nat_setup_commands(
    pxe_iface: str,
    egress_iface: str,
    subnet_cidr: str,
) -> List[Tuple[List[str], Optional[str]]]:
    """Return ordered ``(argv, stdin_text)`` commands to enable IPv4 forwarding and scoped nft NAT."""
    ruleset = build_nat_ruleset(pxe_iface, egress_iface, subnet_cidr)
    return [
        (["sysctl", "-w", "net.ipv4.ip_forward=1"], None),
        (["nft", "-f", "-"], ruleset),
    ]


def build_nat_teardown_commands() -> List[List[str]]:
    """Return ordered ``argv`` commands to cleanly delete ``table inet aither_pxe_nat``."""
    return [["nft", "delete", "table", "inet", NFT_NAT_TABLE]]


class DirectModeNAT:
    """Manages scoped ``table inet aither_pxe_nat`` masquerade rules for direct-mode PXE."""

    def __init__(
        self,
        *,
        pxe_iface: str,
        subnet_cidr: str,
        egress_iface: Optional[str] = None,
        runner: Callable[..., Any] = subprocess.run,
    ) -> None:
        self.pxe_iface = pxe_iface
        self.subnet_cidr = subnet_cidr
        self.egress_iface = egress_iface
        self._runner = runner
        self.active = False

    def setup(self) -> bool:
        egress = self.egress_iface or detect_default_egress_iface(exclude_iface=self.pxe_iface)
        if not egress:
            logger.warning("direct-mode NAT skipped: no default egress interface found")
            return False
        self.egress_iface = egress
        for argv, stdin_text in build_nat_setup_commands(self.pxe_iface, egress, self.subnet_cidr):
            if stdin_text is not None:
                self._runner(argv, input=stdin_text, text=True, capture_output=True, check=True)
            else:
                self._runner(argv, capture_output=True, text=True, check=True)
        self.active = True
        return True

    def teardown(self) -> None:
        for argv in build_nat_teardown_commands():
            try:
                self._runner(argv, capture_output=True, text=True, check=False)
            except Exception:
                pass
        self.active = False


def _merge_events(local_events: List[str], remote_events: List[str]) -> List[str]:
    merged: List[str] = []
    seen: set[str] = set()
    for item in (*local_events, *remote_events):
        if item not in seen:
            seen.add(item)
            merged.append(item)
    return merged[-120:]


def _probe_existing_ui(port: int, timeout: float = 1.0) -> bool:
    """Return True if ``http://127.0.0.1:<port>/health`` is already serving ``aither-portable-pxe``."""
    if port <= 0:
        return False
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=timeout) as resp:
            if getattr(resp, "status", 200) != 200:
                return False
            data = json.loads(resp.read().decode("utf-8", errors="ignore"))
            return isinstance(data, dict) and data.get("service") == "aither-portable-pxe"
    except Exception:
        return False


def _launch_ui_app(url: str) -> Optional[str]:
    opener = shutil.which("awnix-open-app") or shutil.which("xdg-open")
    if opener:
        subprocess.Popen([opener, url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return opener


class PortableBootHTTPServer:
    """HTTP server for Obsidian /ui console, /health, /api/*, /boot/<mac>.ipxe, /seed/<mac>.json, and jailed /artifacts/*."""

    def __init__(
        self,
        *,
        bind_host: str,
        port: int,
        iface: str,
        mode: str,
        tftp_dir: Path,
        artifacts_dir: Path,
        lease_pool: LeasePool,
        chainloaders: Dict[str, Optional[str]],
        events: Optional[EventRing] = None,
        pxe_active: bool = True,
        proxy_daemon: bool = False,
        daemon_url_resolver: Optional[Callable[[], Optional[str]]] = None,
        nat_active: bool = False,
        nat_egress_iface: Optional[str] = None,
    ) -> None:
        self.bind_host = bind_host
        self.port = port
        self.iface = iface
        self.mode = mode
        self.tftp_dir = tftp_dir.resolve()
        self.artifacts_dir = artifacts_dir.resolve()
        self.artifacts_dir.mkdir(parents=True, exist_ok=True)
        self.lease_pool = lease_pool
        self.chainloaders = chainloaders
        self.events = events or EventRing()
        self.pxe_active = pxe_active
        self.proxy_daemon = proxy_daemon
        self._daemon_url_resolver = daemon_url_resolver
        self.nat_active = nat_active
        self.nat_egress_iface = nat_egress_iface
        self._httpd: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    @property
    def base_url(self) -> str:
        return f"http://{self.bind_host}:{self.port}"

    def _safe_artifact_name(self, raw: str) -> Optional[str]:
        return safe_artifact_name(raw)

    def _active_daemon_base(self) -> Optional[str]:
        if not self.proxy_daemon:
            return None
        base: Optional[str] = None
        if self._daemon_url_resolver is not None:
            try:
                base = self._daemon_url_resolver()
            except Exception:
                base = None
        else:
            active, _ = _service_is_active(SERVICE_NAME)
            if active:
                base = daemon_http_base_url(ENV_PATH)
        if not base:
            return None
        clean = base.rstrip("/")
        if clean == self.base_url.rstrip("/"):
            return None
        return clean

    def _proxy_daemon_get(self, path: str, timeout: float = 1.5) -> Optional[Tuple[bytes, str]]:
        base = self._active_daemon_base()
        if not base:
            return None
        try:
            with urllib.request.urlopen(f"{base}{path}", timeout=timeout) as resp:
                if getattr(resp, "status", 200) != 200:
                    return None
                ctype = resp.headers.get("Content-Type", "application/octet-stream")
                return resp.read(), ctype
        except Exception:
            return None

    def _fetch_daemon_json(self, path: str, timeout: float = 1.5) -> Optional[Tuple[str, Dict[str, Any]]]:
        base = self._active_daemon_base()
        if not base:
            return None
        try:
            with urllib.request.urlopen(f"{base}{path}", timeout=timeout) as resp:
                if getattr(resp, "status", 200) != 200:
                    return None
                obj = json.loads(resp.read().decode("utf-8", errors="ignore"))
                if isinstance(obj, dict):
                    return base, obj
        except Exception:
            pass
        return None

    def _state_payload(self) -> Dict[str, Any]:
        nics = discover_ethernet_interfaces()
        arts = sorted(
            (
                {"name": p.name, "size": p.stat().st_size}
                for p in self.artifacts_dir.iterdir()
                if p.is_file() and not p.name.startswith(".") and not p.name.endswith(".part")
            ),
            key=lambda x: x["name"],
        )
        _, svc_state = _service_is_active(SERVICE_NAME)
        chain_map = {
            k: bool(v) or ((self.tftp_dir / k).is_file() and (self.tftp_dir / k).stat().st_size > 0)
            for k, v in self.chainloaders.items()
        }
        payload: Dict[str, Any] = {
            "ok": True,
            "service": "aither-portable-pxe",
            "pxe_active": self.pxe_active,
            "service_state": svc_state,
            "mode": self.mode,
            "iface": self.iface,
            "selected_iface": self.iface or (nics[0]["name"] if nics else ""),
            "ethernet_interfaces": nics,
            "server_ip": self.bind_host,
            "http_port": self.port,
            "ui_url": f"{self.base_url}/ui",
            "boot_url": f"{self.base_url}/boot/default.ipxe",
            "chainloaders": chain_map,
            "artifacts": [a["name"] for a in arts],
            "artifact_details": arts,
            "leases": self.lease_pool.snapshot(),
            "events": self.events.list(),
            "nat_active": self.nat_active,
            "nat_egress_iface": self.nat_egress_iface,
        }
        if self.proxy_daemon:
            proxied = self._fetch_daemon_json("/api/state")
            if proxied is not None:
                daemon_base, remote = proxied
                if remote.get("ok"):
                    payload["pxe_active"] = bool(remote.get("pxe_active", True))
                    payload["service_state"] = remote.get("service_state") or "active"
                    if remote.get("mode"):
                        payload["mode"] = remote["mode"]
                    if remote.get("iface"):
                        payload["iface"] = remote["iface"]
                        payload["selected_iface"] = remote["iface"]
                    elif remote.get("selected_iface"):
                        payload["selected_iface"] = remote["selected_iface"]
                    if remote.get("server_ip"):
                        payload["server_ip"] = remote["server_ip"]
                    if remote.get("http_port"):
                        payload["http_port"] = remote["http_port"]
                    if remote.get("boot_url"):
                        payload["boot_url"] = remote["boot_url"]
                    if isinstance(remote.get("leases"), dict):
                        payload["leases"] = remote["leases"]
                    if isinstance(remote.get("events"), list):
                        payload["events"] = _merge_events(payload["events"], remote["events"])
                    if isinstance(remote.get("artifacts"), list):
                        payload["artifacts"] = remote["artifacts"]
                    if isinstance(remote.get("artifact_details"), list):
                        payload["artifact_details"] = remote["artifact_details"]
                    if isinstance(remote.get("chainloaders"), dict):
                        payload["chainloaders"] = remote["chainloaders"]
                    if "nat_active" in remote:
                        payload["nat_active"] = bool(remote["nat_active"])
                    if "nat_egress_iface" in remote:
                        payload["nat_egress_iface"] = remote["nat_egress_iface"]
                    payload["daemon_proxied"] = True
                    payload["daemon_url"] = daemon_base
        return payload

    def start(self) -> int:
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:
                logger.info("http %s - " + fmt, self.address_string(), *args)

            def _send(self, code: int, body: bytes, ctype: str = "text/plain; charset=utf-8") -> None:
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)

            def _send_json(self, code: int, obj: Any) -> None:
                self._send(code, json.dumps(obj, indent=2).encode("utf-8"), "application/json")

            def do_GET(self) -> None:
                parsed = urllib.parse.urlsplit(self.path)
                path = parsed.path
                accept = self.headers.get("Accept", "")
                if path == "/ui" or (path == "/" and "text/html" in accept):
                    self._send(200, UI_HTML.encode("utf-8"), "text/html; charset=utf-8")
                    return
                if path in ("/health", "/", "/api/state"):
                    self._send_json(200, parent._state_payload())
                    return
                if path == "/api/events":
                    events = parent.events.list()
                    proxied_flag = False
                    if parent.proxy_daemon:
                        proxied = parent._fetch_daemon_json("/api/events")
                        if proxied is not None and isinstance(proxied[1].get("events"), list):
                            events = _merge_events(events, proxied[1]["events"])
                            proxied_flag = True
                    self._send_json(200, {"ok": True, "events": events, "proxied": proxied_flag})
                    return
                if path.startswith("/boot/") and path.endswith(".ipxe"):
                    if parent.proxy_daemon:
                        proxied_raw = parent._proxy_daemon_get(path)
                        if proxied_raw is not None:
                            self._send(200, proxied_raw[0], proxied_raw[1])
                            return
                    mac_raw = path[len("/boot/") : -len(".ipxe")]
                    try:
                        mac = normalize_mac(mac_raw)
                    except ValueError:
                        mac = "00:00:00:00:00:00"
                    parent.events.add("HTTP", f"Served iPXE script for {mac} to {self.address_string()}")
                    script = render_ipxe_script(parent.base_url, mac, parent.artifacts_dir)
                    self._send(200, script.encode("utf-8"))
                    return
                if path.startswith("/seed/") and path.endswith(".json"):
                    if parent.proxy_daemon:
                        proxied_raw = parent._proxy_daemon_get(path)
                        if proxied_raw is not None:
                            self._send(200, proxied_raw[0], proxied_raw[1])
                            return
                    mac_raw = path[len("/seed/") : -len(".json")]
                    try:
                        mac = normalize_mac(mac_raw)
                    except ValueError:
                        mac = "00:00:00:00:00:00"
                    seed = {
                        "schema": "awnix-seed-v1",
                        "mac": mac,
                        "ssh_authorized_keys": collect_operator_ssh_keys(),
                        "mesh_bridge": {
                            "relay_url": "wss://bridge.a30.services/tcp",
                            "headscale_host": "hs.aitherium.com",
                        },
                    }
                    raw = json.dumps(seed, indent=2, sort_keys=True).encode("utf-8")
                    seed["sha256"] = hashlib.sha256(raw).hexdigest()
                    parent.events.add("HTTP", f"Served awnix-seed.json for {mac} to {self.address_string()}")
                    self._send_json(200, seed)
                    return
                if path.startswith("/artifacts/"):
                    rel = path[len("/artifacts/") :]
                    safe = parent._safe_artifact_name(rel)
                    if not safe:
                        self._send(403, b"forbidden\n")
                        return
                    target = (parent.artifacts_dir / safe).resolve()
                    try:
                        target.relative_to(parent.artifacts_dir)
                    except ValueError:
                        self._send(403, b"forbidden\n")
                        return
                    if not target.is_file():
                        self._send(404, b"not found\n")
                        return
                    size = target.stat().st_size
                    parent.events.add("HTTP", f"Streaming artifact {safe} ({size} bytes) to {self.address_string()}")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", str(size))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    with target.open("rb") as fh:
                        while True:
                            chunk = fh.read(65536)
                            if not chunk:
                                break
                            self.wfile.write(chunk)
                    return
                self._send(404, b"not found\n")

            def do_POST(self) -> None:
                parsed = urllib.parse.urlsplit(self.path)
                path = parsed.path
                # Restrict mutations to loopback clients only (zero remote write surface!)
                if not self.client_address[0].startswith("127."):
                    self._send_json(403, {"ok": False, "error": "control mutations allowed from loopback only"})
                    return
                if path == "/api/artifacts/upload":
                    qs = urllib.parse.parse_qs(parsed.query)
                    raw_name = (qs.get("name") or [""])[0]
                    safe = parent._safe_artifact_name(raw_name)
                    if not safe:
                        self._send_json(400, {"ok": False, "error": "invalid artifact filename"})
                        return
                    length = int(self.headers.get("Content-Length", "0") or "0")
                    if length <= 0:
                        self._send_json(400, {"ok": False, "error": "empty upload"})
                        return
                    dst = (parent.artifacts_dir / safe).resolve()
                    try:
                        dst.relative_to(parent.artifacts_dir)
                    except ValueError:
                        self._send_json(403, {"ok": False, "error": "forbidden path"})
                        return
                    remaining = length
                    with dst.open("wb") as fh:
                        while remaining > 0:
                            chunk = self.rfile.read(min(65536, remaining))
                            if not chunk:
                                break
                            fh.write(chunk)
                            remaining -= len(chunk)
                    sz = dst.stat().st_size
                    parent.events.add("ARTIFACT", f"Staged {safe} ({sz} bytes)")
                    self._send_json(200, {"ok": True, "name": safe, "size": sz})
                    return
                if path == "/api/artifacts/pull":
                    length = int(self.headers.get("Content-Length", "0") or "0")
                    try:
                        raw_body = self.rfile.read(length).decode("utf-8") if length > 0 else "{}"
                        body = json.loads(raw_body or "{}")
                        if not isinstance(body, dict):
                            raise ValueError("JSON object required")
                    except Exception as exc:
                        self._send_json(400, {"ok": False, "error": f"invalid JSON body: {exc}"})
                        return
                    url = str(body.get("url") or "").strip()
                    name = str(body.get("name") or "").strip()
                    sha256 = str(body.get("sha256") or "").strip()
                    try:
                        res = pull_artifact_from_url(
                            url,
                            parent.artifacts_dir,
                            name=name,
                            sha256=sha256,
                        )
                        parent.events.add("ARTIFACT", f"Pulled {res['name']} ({res['size']} bytes) from {res['url']}")
                        self._send_json(200, res)
                    except ValueError as exc:
                        self._send_json(400, {"ok": False, "error": str(exc)})
                    except Exception as exc:
                        self._send_json(502, {"ok": False, "error": str(exc)})
                    return
                if path == "/api/control/enable":
                    length = int(self.headers.get("Content-Length", "0") or "0")
                    body = json.loads(self.rfile.read(length).decode("utf-8") or "{}") if length else {}
                    iface = str(body.get("iface") or "").strip()
                    mode = str(body.get("mode") or "direct").strip()
                    subnet = str(body.get("subnet") or DEFAULT_SUBNET).strip()
                    nat = bool(body.get("nat", True))
                    try:
                        if os.geteuid() == 0:
                            rep = enable_pxe_service(iface=iface, mode=mode, subnet=subnet, nat=nat)
                        else:
                            cmd = ["pkexec", "adk", "mesh", "pxe", "enable", "--mode", mode, "--subnet", subnet]
                            if iface:
                                cmd += ["--iface", iface]
                            cmd.append("--nat" if nat else "--no-nat")
                            r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
                            if r.returncode != 0:
                                raise RuntimeError((r.stderr or r.stdout or "pkexec failed").strip())
                            rep = pxe_status()
                        parent.events.add("CONTROL", f"Armed PXE ({mode}) on {iface or 'auto'}")
                        self._send_json(200, {"ok": True, "status": rep})
                    except Exception as exc:
                        self._send_json(500, {"ok": False, "error": str(exc)})
                    return
                if path == "/api/control/disable":
                    try:
                        if os.geteuid() == 0:
                            rep = disable_pxe_service()
                        else:
                            r = subprocess.run(["pkexec", "adk", "mesh", "pxe", "disable"], capture_output=True, text=True, timeout=30)
                            if r.returncode != 0:
                                raise RuntimeError((r.stderr or r.stdout or "pkexec failed").strip())
                            rep = pxe_status()
                        parent.events.add("CONTROL", "Disarmed PXE service")
                        self._send_json(200, {"ok": True, "status": rep})
                    except Exception as exc:
                        self._send_json(500, {"ok": False, "error": str(exc)})
                    return
                self._send_json(404, {"ok": False, "error": "not found"})

            def do_DELETE(self) -> None:
                if not self.client_address[0].startswith("127."):
                    self._send_json(403, {"ok": False, "error": "loopback only"})
                    return
                parsed = urllib.parse.urlsplit(self.path)
                path = parsed.path
                if path.startswith("/api/artifacts/"):
                    safe = parent._safe_artifact_name(path[len("/api/artifacts/") :])
                    if not safe:
                        self._send_json(400, {"ok": False, "error": "invalid name"})
                        return
                    target = (parent.artifacts_dir / safe).resolve()
                    try:
                        target.relative_to(parent.artifacts_dir)
                    except ValueError:
                        self._send_json(403, {"ok": False, "error": "forbidden"})
                        return
                    if target.is_file():
                        target.unlink()
                        parent.events.add("ARTIFACT", f"Removed {safe}")
                        self._send_json(200, {"ok": True, "removed": safe})
                        return
                    self._send_json(404, {"ok": False, "error": "not found"})
                    return
                self._send_json(404, {"ok": False, "error": "not found"})

        self._httpd = ThreadingHTTPServer((self.bind_host, self.port), Handler)
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, name="adk-pxe-http", daemon=True)
        self._thread.start()
        return self.port

    def stop(self) -> None:
        if self._httpd:
            self._httpd.shutdown()
            self._httpd.server_close()


def configure_direct_interface(iface: str, subnet_cidr: str) -> None:
    """Bring up wired Ethernet interface with static IPv4 CIDR for direct-cable PXE."""
    subprocess.run(["ip", "link", "set", "dev", iface, "up"], check=True)
    subprocess.run(["ip", "addr", "replace", subnet_cidr, "dev", iface], check=True)


def doctor(state_dir: Path = DEFAULT_STATE_DIR, iface: str = "") -> Dict[str, Any]:
    state_dir = resolve_state_dir(state_dir)
    tftp_dir = state_dir / "tftp"
    artifacts_dir = state_dir / "artifacts"
    nics = discover_ethernet_interfaces()
    selected = iface or (nics[0]["name"] if nics else "")
    if os.access(state_dir if state_dir.exists() else state_dir.parent, os.W_OK):
        chainloaders = stage_chainloaders(tftp_dir)
    else:
        chainloaders = {}
        for k, cands in CHAINLOADER_CANDIDATES.items():
            staged = tftp_dir / k
            if staged.is_file() and staged.stat().st_size > 0:
                chainloaders[k] = str(staged)
            else:
                chainloaders[k] = next((str(d / c) for d in SYSTEM_IPXE_DIRS for c in cands if (d / c).is_file()), None)
    artifacts = (
        sorted(
            p.name
            for p in artifacts_dir.iterdir()
            if p.is_file() and not p.name.startswith(".") and not p.name.endswith(".part")
        )
        if artifacts_dir.is_dir()
        else []
    )
    _, svc_active = _service_is_active(SERVICE_NAME)
    return {
        "ok": bool(selected),
        "ethernet_interfaces": nics,
        "selected_iface": selected,
        "state_dir": str(state_dir),
        "tftp_dir": str(tftp_dir),
        "artifacts_dir": str(artifacts_dir),
        "chainloaders": chainloaders,
        "artifacts": artifacts,
        "is_root": os.geteuid() == 0 if hasattr(os, "geteuid") else False,
        "service": SERVICE_NAME,
        "service_state": svc_active,
        "env_configured": ENV_PATH.is_file(),
    }


def enable_pxe_service(
    *,
    iface: str = "",
    mode: str = "direct",
    subnet: str = DEFAULT_SUBNET,
    http_port: int = DEFAULT_HTTP_PORT,
    state_dir: Path = DEFAULT_STATE_DIR,
    nat: bool = True,
) -> Dict[str, Any]:
    nics = discover_ethernet_interfaces()
    chosen = iface or (nics[0]["name"] if nics else "")
    if not chosen:
        raise RuntimeError("No wired Ethernet interface detected — plug in an Ethernet adapter or pass --iface")
    ENV_PATH.parent.mkdir(parents=True, exist_ok=True)
    ENV_PATH.write_text(
        "PYTHONDONTWRITEBYTECODE=1\n"
        f"AITHER_PXE_IFACE={chosen}\n"
        f"AITHER_PXE_MODE={mode}\n"
        f"AITHER_PXE_SUBNET={subnet}\n"
        f"AITHER_PXE_HTTP_PORT={http_port}\n"
        f"AITHER_PXE_STATE_DIR={state_dir}\n"
        f"AITHER_PXE_NAT={'1' if nat else '0'}\n",
        encoding="utf-8",
    )
    os.chmod(ENV_PATH, 0o644)
    subprocess.run(["systemctl", "daemon-reload"], check=False)
    subprocess.run(["systemctl", "enable", "--now", SERVICE_NAME], check=True)
    return pxe_status()


def disable_pxe_service() -> Dict[str, Any]:
    subprocess.run(["systemctl", "disable", "--now", SERVICE_NAME], check=False)
    if ENV_PATH.exists():
        ENV_PATH.unlink()
    return {"ok": True, "service": SERVICE_NAME, "service_state": "inactive", "env_configured": False}


def pxe_status() -> Dict[str, Any]:
    env_vals = read_pxe_env(ENV_PATH)
    subnet = env_vals.get("AITHER_PXE_SUBNET", DEFAULT_SUBNET)
    server_ip = str(ipaddress.IPv4Interface(subnet).ip)
    http_port = int(env_vals.get("AITHER_PXE_HTTP_PORT", str(DEFAULT_HTTP_PORT)))
    _, svc_state = _service_is_active(SERVICE_NAME)
    health: Optional[Dict[str, Any]] = None
    try:
        with urllib.request.urlopen(f"http://{server_ip}:{http_port}/health", timeout=2) as resp:
            health = json.loads(resp.read().decode("utf-8"))
    except Exception:
        pass
    return {
        "ok": svc_state == "active" and bool(health and health.get("ok")),
        "service": SERVICE_NAME,
        "service_state": svc_state,
        "env_configured": ENV_PATH.is_file(),
        "config": env_vals,
        "health": health,
    }


def serve_pxe(
    *,
    iface: str = "",
    mode: str = "direct",
    subnet: str = DEFAULT_SUBNET,
    http_port: int = DEFAULT_HTTP_PORT,
    tftp_port: int = DEFAULT_TFTP_PORT,
    dhcp_port: int = 67,
    state_dir: Path = DEFAULT_STATE_DIR,
    configure_iface: bool = True,
    nat: Optional[bool] = None,
) -> int:
    iface = iface or os.environ.get("AITHER_PXE_IFACE", "")
    mode = os.environ.get("AITHER_PXE_MODE", mode) or mode
    subnet = os.environ.get("AITHER_PXE_SUBNET", subnet) or subnet
    http_port = int(os.environ.get("AITHER_PXE_HTTP_PORT", str(http_port)))
    state_dir = Path(os.environ.get("AITHER_PXE_STATE_DIR", str(state_dir)))
    if nat is None:
        raw_nat = os.environ.get("AITHER_PXE_NAT", "1").strip().lower()
        nat_requested = raw_nat not in ("0", "false", "no", "off")
    else:
        nat_requested = bool(nat)
    # Direct-mode NAT masquerade: enabled by default in direct mode, ignored in proxy mode.
    nat_enabled = nat_requested and mode == "direct"

    if not iface:
        nics = discover_ethernet_interfaces()
        if not nics:
            print("adk mesh pxe: no wired Ethernet interface found (pass --iface)", file=sys.stderr)
            return 2
        iface = nics[0]["name"]

    pool = LeasePool(subnet)
    server_ip = pool.server_ip
    if mode == "direct" and configure_iface:
        configure_direct_interface(iface, subnet)

    tftp_dir = state_dir / "tftp"
    artifacts_dir = state_dir / "artifacts"
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    chainloaders = stage_chainloaders(tftp_dir)
    events = EventRing()

    nat_mgr: Optional[DirectModeNAT] = None
    http_srv: Optional[PortableBootHTTPServer] = None
    tftp_srv: Optional[PortableTFTPServer] = None
    dhcp_srv: Optional[PortableDHCPServer] = None

    try:
        if nat_enabled and configure_iface:
            nat_mgr = DirectModeNAT(pxe_iface=iface, subnet_cidr=subnet)
            try:
                if nat_mgr.setup():
                    events.add("NAT", f"Masquerading {iface} ({subnet}) -> {nat_mgr.egress_iface} via inet {NFT_NAT_TABLE}")
            except Exception as exc:
                logger.warning("direct-mode NAT setup failed (continuing offline PXE): %s", exc)
                events.add("NAT", f"NAT setup skipped: {exc}")

        http_srv = PortableBootHTTPServer(
            bind_host=server_ip,
            port=http_port,
            iface=iface,
            mode=mode,
            tftp_dir=tftp_dir,
            artifacts_dir=artifacts_dir,
            lease_pool=pool,
            chainloaders=chainloaders,
            events=events,
            nat_active=bool(nat_mgr and nat_mgr.active),
            nat_egress_iface=nat_mgr.egress_iface if (nat_mgr and nat_mgr.active) else None,
        )
        bound_http = http_srv.start()

        tftp_srv = PortableTFTPServer(tftp_dir, bind_host=server_ip, port=tftp_port, events=events)
        bound_tftp = tftp_srv.start()

        dhcp_srv = PortableDHCPServer(
            server_ip=server_ip,
            iface=iface,
            mode=mode,
            lease_pool=pool,
            bootfile_resolver=lambda req: select_bootfile(req, http_srv.base_url, artifacts_dir),
            port=dhcp_port,
            events=events,
        )
        bound_dhcp = dhcp_srv.start()

        events.add(
            "PXE",
            f"LIVE iface={iface} mode={mode} ip={server_ip} dhcp=:{bound_dhcp} tftp=:{bound_tftp} http=:{bound_http}",
        )
        print(
            f"aither-portable-pxe LIVE: iface={iface} mode={mode} ip={server_ip} "
            f"dhcp=:{bound_dhcp} tftp=:{bound_tftp} http={http_srv.base_url}"
            + (f" nat={nat_mgr.egress_iface}" if (nat_mgr and nat_mgr.active) else ""),
            flush=True,
        )

        stop_ev = threading.Event()

        def _sig(_signum: int, _frame: Any) -> None:
            stop_ev.set()

        signal.signal(signal.SIGTERM, _sig)
        signal.signal(signal.SIGINT, _sig)
        while not stop_ev.is_set():
            stop_ev.wait(1.0)
    finally:
        if dhcp_srv is not None:
            dhcp_srv.stop()
        if tftp_srv is not None:
            tftp_srv.stop()
        if http_srv is not None:
            http_srv.stop()
        if nat_mgr is not None:
            nat_mgr.teardown()
    return 0


def serve_ui(
    *,
    port: int = 8142,
    state_dir: Path = DEFAULT_STATE_DIR,
    open_app: bool = False,
) -> int:
    """Run the loopback-only Obsidian Portable PXE desktop/web UI (127.0.0.1:8142/ui)."""
    if _probe_existing_ui(port, timeout=1.0):
        url = f"http://127.0.0.1:{port}/ui"
        print(f"AitherOS Portable PXE UI already running: {url}", flush=True)
        if open_app:
            _launch_ui_app(url)
        return 0
    state_dir = resolve_state_dir(state_dir)
    tftp_dir = state_dir / "tftp"
    artifacts_dir = state_dir / "artifacts"
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    chainloaders = stage_chainloaders(tftp_dir)
    pool = LeasePool(DEFAULT_SUBNET)
    events = EventRing()
    events.add("UI", f"Portable PXE control console ready on http://127.0.0.1:{port}/ui")
    srv = PortableBootHTTPServer(
        bind_host="127.0.0.1",
        port=port,
        iface="",
        mode="direct",
        tftp_dir=tftp_dir,
        artifacts_dir=artifacts_dir,
        lease_pool=pool,
        chainloaders=chainloaders,
        events=events,
        pxe_active=False,
        proxy_daemon=True,
    )
    bound = srv.start()
    url = f"http://127.0.0.1:{bound}/ui"
    print(f"AitherOS Portable PXE UI: {url}", flush=True)
    if open_app:
        _launch_ui_app(url)
    stop_ev = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop_ev.set())
    signal.signal(signal.SIGINT, lambda *_: stop_ev.set())
    try:
        while not stop_ev.is_set():
            stop_ev.wait(1.0)
    finally:
        srv.stop()
    return 0
