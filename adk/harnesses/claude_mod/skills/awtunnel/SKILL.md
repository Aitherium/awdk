---
name: awtunnel
description: "Create and join Headscale/Tailscale home meshes, connect through mesh peers (probe/SSH/TCP forward), validate cloudflared ingress rules, and expose local ports."
---
# awtunnel — home meshes, peer connections, ingress rules, and port tunnels

## Home-network mesh (Headscale / Tailscale)

Zero external Python dependencies (stdlib only). Supports Linux, macOS, Windows, and WSL2 (`--dry-run` and `--json` on every subcommand).

```bash
# 1. Start a self-hosted Headscale control plane (auto-detects your LAN IP via detect_lan_ip())
awtunnel mesh init [--server-url URL] [--listen 0.0.0.0:8080] [--user home] [--base-domain mesh.local] [--no-derp] [--dry-run] [--json]

# 2. Mint a Headscale pre-auth key (saved mode-0600 with --out-file) & join command
awtunnel mesh invite [--user home] [--expiration 24h] [--one-shot] [--out-file ~/.awtunnel/join.key] [--ssh user@host] [--dry-run] [--json]

# 3. Join this machine to a Headscale/Tailscale mesh (pass --install to install Tailscale automatically if missing)
awtunnel mesh join --server http://<lan-ip>:8080 --authkey-file ~/.awtunnel/join.key [--install] [--hostname NAME] [--advertise-routes CIDR] [--dry-run] [--json]

# 4. Inspect live status, peers, LAN subnet routes, and connect/forward ports
awtunnel mesh status [--json]
awtunnel mesh peers [--online-only] [--json]
awtunnel mesh routes list|enable|advertise [ROUTE_ID|CIDR] [--dry-run] [--json]
awtunnel mesh connect <peer[:port]> [--probe | --local-port N | --ssh] [--local-host 127.0.0.1] [--dry-run] [--json]
```

## Ingress rule validation & one-port public URLs

```bash
awtunnel validate rules.yaml [--from-cloudflared] [--no-resolve] [--json]
awtunnel check rules.yaml api.example.com /v1/health   # which rule serves this path
awtunnel up --port 8080 [--protocol https] [--once]    # quick public URL (--once: smoke)
awtunnel status                                        # is the recorded tunnel alive
awtunnel down
awtunnel doctor
```

**Exit codes:** 0 ok · 1 validation/connection failed / nothing to act on · 2 could not judge
(bad file, missing binary / no cloudflared, tunnel never came up).

**Trap (scheme mismatch):** a rule set that validates can still fail at runtime: `http://` into a TLS
origin closes the socket and cloudflared reports "Unable to reach the origin" while
the origin is healthy. Match the origin's scheme, and never list the same host:port
under both schemes.

**Trap (public exposure):** an `up` URL is PUBLIC and has NO auth. Never point it at a fleet port (8150 MicroScheduler, 8182 MCP gateway, 8001 Genesis); use `--once` or run `down` when done, and prefer `awtunnel mesh` + `awtunnel mesh connect` for private home/fleet access.
