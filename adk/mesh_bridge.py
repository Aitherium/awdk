"""adk.mesh_bridge — Zero-secret WSS-to-TCP client & off-LAN Headscale bridge for AitherMesh.

Authenticates automatically with the signed-in Aitherium identity (`~/.aither/config.json`
`api_key` / `AITHER_API_KEY`), with zero manual token copy-paste. Works over any mobile
hotspot, hotel Wi-Fi, or off-LAN network with no home router port-forwards.

CLI surface (`adk mesh bridge`):
  adk mesh bridge enable    # install/enable loopback Headscale bridge + pin /etc/hosts + bounce tailscaled
  adk mesh bridge disable   # remove bridge pin & stop service
  adk mesh bridge status    # live status (service, relay, headscale, tailscale)
  adk mesh bridge run --target <alias|ip:port> [--listen 127.0.0.1:443 | --stdio]
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import shutil
import ssl
import subprocess
import sys
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, Optional

import websockets

logger = logging.getLogger("adk.mesh_bridge")

DEFAULT_RELAY_URL = os.environ.get("AITHER_BRIDGE_URL", "wss://bridge.a30.services/tcp")
DEFAULT_HEADSCALE_HOST = os.environ.get("AITHER_HEADSCALE_HOST", "hs.aitherium.com")
ENV_MARKER_PATH = Path("/etc/aither/headscale-bridge.env")
SYSTEMD_UNIT_NAME = "aither-headscale-bridge.service"
SYSTEMD_BOOTC_UNIT = Path("/usr/lib/systemd/system") / SYSTEMD_UNIT_NAME
SYSTEMD_ETC_UNIT = Path("/etc/systemd/system") / SYSTEMD_UNIT_NAME
HOSTS_PATH = Path("/etc/hosts")
HOSTS_TAG = "# aither-headscale-bridge"
USER_AGENT = "aither-adk-mesh-bridge/1.0"


def discover_config_path(explicit: Optional[Path] = None) -> Optional[Path]:
    """Locate the signed-in user's `.aither/config.json` without hardcoding usernames."""
    candidates = []
    if explicit:
        candidates.append(explicit)
    env_cfg = (os.environ.get("AITHER_BRIDGE_CONFIG") or "").strip()
    if env_cfg:
        candidates.append(Path(env_cfg))
    candidates.append(Path.home() / ".aither" / "config.json")
    sudo_user = (os.environ.get("SUDO_USER") or "").strip()
    if sudo_user and sudo_user != "root":
        candidates.append(Path("/home") / sudo_user / ".aither" / "config.json")
    # Fallback for root-owned systemd unit on bootc/desktop hosts
    home_root = Path("/home")
    if home_root.is_dir():
        for child in sorted(home_root.iterdir()):
            cfg = child / ".aither" / "config.json"
            if cfg not in candidates:
                candidates.append(cfg)
    for p in candidates:
        if p.is_file():
            try:
                doc = json.loads(p.read_text(encoding="utf-8"))
                if str(doc.get("api_key") or doc.get("access_token") or "").strip():
                    return p
            except Exception:
                continue
    return None


def load_bearer_token(config_path: Optional[Path] = None) -> str:
    """Resolve the Aitherium bearer token from env or saved `adk login` config (never printed)."""
    for env_key in ("AITHER_BRIDGE_TOKEN", "AITHER_API_KEY", "POCKET_BRIDGE_TOKEN"):
        v = (os.environ.get(env_key) or "").strip()
        if v:
            return v
    found = discover_config_path(config_path)
    if found:
        doc = json.loads(found.read_text(encoding="utf-8"))
        tok = str(doc.get("api_key") or doc.get("access_token") or "").strip()
        if tok:
            return tok
    raise RuntimeError(
        "No Aitherium token found — run `adk login` first or pass --config /path/to/.aither/config.json"
    )


def _ws_url(relay_url: str, target: str) -> str:
    sep = "&" if "?" in relay_url else "?"
    return f"{relay_url}{sep}target={urllib.parse.quote(target, safe=':')}"


async def _pipe_tcp_and_ws(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    relay_url: str,
    target: str,
    token: str,
) -> None:
    url = _ws_url(relay_url, target)
    headers = {"Authorization": f"Bearer {token}", "User-Agent": USER_AGENT}
    try:
        async with websockets.connect(
            url,
            additional_headers=headers,
            open_timeout=10,
            ping_interval=20,
            ping_timeout=20,
            max_size=4 * 1024 * 1024,
        ) as ws:
            async def tcp_to_ws() -> None:
                try:
                    while True:
                        data = await reader.read(32768)
                        if not data:
                            break
                        await ws.send(data)
                except Exception:
                    pass
                finally:
                    try:
                        await ws.close()
                    except Exception:
                        pass

            async def ws_to_tcp() -> None:
                try:
                    async for msg in ws:
                        if isinstance(msg, bytes):
                            writer.write(msg)
                        else:
                            writer.write(msg.encode("utf-8"))
                        await writer.drain()
                except Exception:
                    pass
                finally:
                    try:
                        writer.close()
                    except Exception:
                        pass

            t1 = asyncio.create_task(tcp_to_ws())
            t2 = asyncio.create_task(ws_to_tcp())
            await asyncio.wait({t1, t2}, return_when=asyncio.FIRST_COMPLETED)
            for t in (t1, t2):
                if not t.done():
                    t.cancel()
    except Exception as exc:
        logger.warning("bridge tunnel %s failed: %s", target, exc)
    finally:
        try:
            writer.close()
            await writer.wait_closed()
        except Exception:
            pass


async def serve_tcp(listen: str, target: str, relay_url: str, token: str) -> None:
    host, port_s = listen.rsplit(":", 1)
    port = int(port_s)

    async def on_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await _pipe_tcp_and_ws(reader, writer, relay_url, target, token)

    server = await asyncio.start_server(on_client, host, port)
    logger.info("adk.mesh_bridge listening on %s -> %s via %s", listen, target, relay_url)
    async with server:
        await server.serve_forever()


async def run_stdio(target: str, relay_url: str, token: str) -> None:
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader()
    protocol = asyncio.StreamReaderProtocol(reader)
    await loop.connect_read_pipe(lambda: protocol, sys.stdin.buffer)
    w_transport, w_protocol = await loop.connect_write_pipe(asyncio.streams.FlowControlMixin, sys.stdout.buffer)
    writer = asyncio.StreamWriter(w_transport, w_protocol, reader, loop)
    await _pipe_tcp_and_ws(reader, writer, relay_url, target, token)


def _run_priv(argv: list[str], *, input_text: Optional[str] = None) -> subprocess.CompletedProcess:
    cmd = argv if os.geteuid() == 0 else ["sudo", *argv]
    return subprocess.run(cmd, input=input_text, text=True, capture_output=True)


def _render_systemd_unit(python_exe: str, site_dir: str) -> str:
    return (
        "[Unit]\n"
        "Description=AitherMesh Zero-Secret Off-LAN Headscale Bridge (adk.mesh_bridge)\n"
        "After=network-online.target\n"
        "Wants=network-online.target\n"
        f"ConditionPathExists={ENV_MARKER_PATH}\n"
        "\n"
        "[Service]\n"
        "Type=simple\n"
        f"EnvironmentFile={ENV_MARKER_PATH}\n"
        "Environment=PYTHONDONTWRITEBYTECODE=1\n"
        f"Environment=PYTHONPATH={site_dir}\n"
        f"ExecStart={python_exe} -m adk.mesh_bridge --target headscale --listen 127.0.0.1:443\n"
        "Restart=always\n"
        "RestartSec=3\n"
        "\n"
        "[Install]\n"
        "WantedBy=multi-user.target\n"
    )


def enable_headscale_bridge(
    *,
    config_path: Optional[Path] = None,
    relay_url: str = DEFAULT_RELAY_URL,
    headscale_host: str = DEFAULT_HEADSCALE_HOST,
) -> Dict[str, Any]:
    """Enable the zero-secret off-LAN Headscale bridge cleanly via systemd + /etc/hosts."""
    cfg = discover_config_path(config_path)
    if not cfg:
        raise RuntimeError("No signed-in Aitherium config found — run `adk login` first.")

    # Verify the bearer token works against the relay before modifying host state
    tok = load_bearer_token(cfg)
    relay_http = relay_url.replace("wss://", "https://").replace("ws://", "http://")
    targets_url = relay_http.rsplit("/tcp", 1)[0] + "/targets"
    req = urllib.request.Request(
        targets_url,
        headers={"Authorization": f"Bearer {tok}", "User-Agent": USER_AGENT},
    )
    with urllib.request.urlopen(req, timeout=8) as resp:
        data = json.loads(resp.read().decode("utf-8"))
        if "headscale" not in (data.get("aliases") or {}):
            raise RuntimeError("Home relay does not advertise the 'headscale' alias yet.")

    # Write non-secret pointer env file (points to user's config.json, never copies tokens)
    env_body = (
        f"AITHER_BRIDGE_CONFIG={cfg}\n"
        f"AITHER_BRIDGE_URL={relay_url}\n"
        f"AITHER_HEADSCALE_HOST={headscale_host}\n"
    )
    _run_priv(["install", "-d", "-m", "755", str(ENV_MARKER_PATH.parent)])
    r = _run_priv(["tee", str(ENV_MARKER_PATH)], input_text=env_body)
    if r.returncode != 0:
        raise RuntimeError(f"Failed writing {ENV_MARKER_PATH}: {r.stderr.strip()}")

    # Use baked bootc unit when present; otherwise write managed unit to /etc/systemd/system
    if not SYSTEMD_BOOTC_UNIT.is_file():
        adk_pkg_parent = str(Path(__file__).resolve().parents[1])
        unit_body = _render_systemd_unit(sys.executable, adk_pkg_parent)
        r = _run_priv(["tee", str(SYSTEMD_ETC_UNIT)], input_text=unit_body)
        if r.returncode != 0:
            raise RuntimeError(f"Failed writing {SYSTEMD_ETC_UNIT}: {r.stderr.strip()}")

    _run_priv(["systemctl", "daemon-reload"])
    r = _run_priv(["systemctl", "enable", "--now", SYSTEMD_UNIT_NAME])
    if r.returncode != 0:
        raise RuntimeError(f"Failed starting {SYSTEMD_UNIT_NAME}: {r.stderr.strip()}")
    _run_priv(["systemctl", "restart", SYSTEMD_UNIT_NAME])

    # Pin headscale_host -> 127.0.0.1 cleanly (tagged so disable removes only our line)
    existing = HOSTS_PATH.read_text(encoding="utf-8").splitlines() if HOSTS_PATH.is_file() else []
    filtered = [ln for ln in existing if HOSTS_TAG not in ln and f" {headscale_host}" not in ln]
    filtered.append(f"127.0.0.1 {headscale_host} {HOSTS_TAG}")
    r = _run_priv(["tee", str(HOSTS_PATH)], input_text="\n".join(filtered) + "\n")
    if r.returncode != 0:
        raise RuntimeError(f"Failed updating {HOSTS_PATH}: {r.stderr.strip()}")

    if shutil.which("systemctl"):
        _run_priv(["systemctl", "restart", "tailscaled"])

    return bridge_status(relay_url=relay_url, headscale_host=headscale_host)


def disable_headscale_bridge(*, headscale_host: str = DEFAULT_HEADSCALE_HOST) -> Dict[str, Any]:
    """Disable the off-LAN Headscale bridge and remove its /etc/hosts pin."""
    _run_priv(["systemctl", "disable", "--now", SYSTEMD_UNIT_NAME])
    _run_priv(["rm", "-f", str(ENV_MARKER_PATH)])
    if HOSTS_PATH.is_file():
        lines = HOSTS_PATH.read_text(encoding="utf-8").splitlines()
        cleaned = [ln for ln in lines if HOSTS_TAG not in ln]
        if len(cleaned) != len(lines):
            _run_priv(["tee", str(HOSTS_PATH)], input_text="\n".join(cleaned) + "\n")
    if shutil.which("systemctl"):
        _run_priv(["systemctl", "restart", "tailscaled"])
    return bridge_status(headscale_host=headscale_host)


def bridge_status(
    *,
    relay_url: str = DEFAULT_RELAY_URL,
    headscale_host: str = DEFAULT_HEADSCALE_HOST,
) -> Dict[str, Any]:
    """Return live status of the zero-secret Headscale bridge + tailscale overlay."""
    svc = subprocess.run(
        ["systemctl", "is-active", SYSTEMD_UNIT_NAME], text=True, capture_output=True
    ).stdout.strip() or "inactive"
    pinned = False
    if HOSTS_PATH.is_file():
        pinned = any(HOSTS_TAG in ln for ln in HOSTS_PATH.read_text(encoding="utf-8").splitlines())

    hs_ok = False
    try:
        from adk.mesh_ssh import _mesh_core_ssl_context
        health_url = f"https://{headscale_host}/health"
        ctx = _mesh_core_ssl_context(health_url)
        with urllib.request.urlopen(health_url, timeout=4, context=ctx) as r:
            hs_ok = r.status == 200
    except Exception:
        hs_ok = False

    ts_ip = ""
    if shutil.which("tailscale"):
        ts_ip = subprocess.run(["tailscale", "ip", "-4"], text=True, capture_output=True).stdout.strip()

    return {
        "ok": svc == "active" and hs_ok,
        "service": svc,
        "unit_source": "bootc" if SYSTEMD_BOOTC_UNIT.is_file() else ("etc" if SYSTEMD_ETC_UNIT.is_file() else "none"),
        "env_file": str(ENV_MARKER_PATH),
        "env_present": ENV_MARKER_PATH.is_file(),
        "hosts_pinned": pinned,
        "headscale_host": headscale_host,
        "headscale_healthy": hs_ok,
        "relay_url": relay_url,
        "tailscale_ip": ts_ip,
    }


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Zero-secret Aither Pocket Mesh Bridge client")
    parser.add_argument("--target", required=True, help="Fleet alias (headscale, spark, desktop, ...) or ip:port")
    parser.add_argument("--listen", default="", help="Local TCP bind host:port (e.g. 127.0.0.1:443)")
    parser.add_argument("--stdio", action="store_true", help="Bridge stdin/stdout (for SSH ProxyCommand)")
    parser.add_argument("--relay-url", default=DEFAULT_RELAY_URL)
    parser.add_argument("--config", default="", help="Path to .aither/config.json")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    token = load_bearer_token(Path(args.config) if args.config else None)
    if args.stdio:
        asyncio.run(run_stdio(args.target, args.relay_url, token))
    elif args.listen:
        asyncio.run(serve_tcp(args.listen, args.target, args.relay_url, token))
    else:
        parser.error("Specify either --listen host:port or --stdio")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
