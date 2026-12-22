---
name: aithermesh
description: >-
  Stand up a private AitherMesh (Headscale + WireGuard 100.64.0.0/10 + outbound NodeLink) and onboard machines, agents, and cross-device awsh Remote Control. Covers both hosted and 100% self-hosted control planes using public `adk mesh` and `adk rc` commands — zero private-only scripts required.
---
<!-- Generated from the awskills pack (skills/aithermesh.md, github.com/Aitherium/awskills). Edit the pack, never this copy. -->

# aithermesh — stand up a private mesh and connect devices + agents

AitherMesh connects every machine you own — laptops, desktops, GPU servers, and phones — into one private fabric:

1. **WireGuard overlay (`100.64.0.0/10` via Headscale):** encrypted machine-to-machine networking behind any NAT or firewall (`adk mesh`).
2. **Outbound `NodeLink` (`adk rc` / `AITHER_AUTOLINK=1`):** reverse WebSocket from each machine's `awsh` harness daemon (`127.0.0.1:8362`) to `AitherTunnel` (`:8310`), so phones (`Aither Mobile`) and browsers (`app.aitherium.com/code/<node_id>`) can list, stream, steer, and spawn remote sessions without WireGuard on the phone.

## Quickstart (public `adk` CLI — works anywhere)

```bash
# 1. Install awdk and sign in (RFC 8628 device flow)
pip install awdk
adk login

# 2. Create your isolated mesh (once, on your first machine)
adk mesh create --name my-mesh

# 3. Join this machine (and each additional laptop / desktop / server)
adk mesh join --node-class laptop     # laptop | desktop | spark | sovereign

# 4. Sync ~/.ssh/config for all mesh peers
adk mesh ssh-sync

# 5. Inspect live peers and A2A agent roster
adk mesh status
adk mesh ls
adk mesh roster
```

### Self-hosted Headscale control plane

Point `adk mesh join` at your own Headscale instance (`v0.29.8+`):

```bash
adk mesh join --headscale-url https://hs.yourdomain.com --node-class desktop
```

## Enable cross-device `awsh` Remote Control (mobile + web + desktop)

```bash
# Foreground remote-control link (prints app.aitherium.com/code/<node_id>)
adk rc

# Or one-shot enroll + background link
adk rc --once
adk rc status --json
```

For unattended Linux nodes, enable persistent `AITHER_AUTOLINK=1` on the user harness unit:

```ini
# ~/.config/systemd/user/awsh-harness.service.d/70-autolink.conf
[Service]
UnsetEnvironment=AITHER_OFFLINE
Environment=AITHER_AUTOLINK=1
Environment=AITHER_TUNNEL_URL=https://tunnel.aitherium.com
```

```bash
systemctl --user daemon-reload && systemctl --user restart awsh-harness.service
```

## Pool compute across your mesh

```bash
# Serve a small tailnet-only worker model
adk mesh worker on --model bonsai-4b --parallel 2
adk mesh worker status --json

# Lend spare RAM to pooled RPC inference
adk mesh lend --gb 32
adk mesh lend --status
```

## Verify live (every check must pass)

```bash
# 1. Overlay up
adk mesh status && tailscale status

# 2. Harness daemon healthy + NodeLink attached (connected == true)
curl -sf http://127.0.0.1:8362/health | python3 -c \
  'import json,sys; d=json.load(sys.stdin); print("ok:", d["ok"], "node_link:", d.get("node_link"))'

# 3. Sessions & peer roster live
adk harness list
adk mesh ls && adk mesh roster --json
```

## Optional: Full-distribution AitherZero fleet playbooks

Operators running the full AitherOS distribution with [AitherZero](aitherzero.md) can also provision multi-node fleets declaratively from `config/nodes.yaml`:

```powershell
Invoke-AitherPlaybook deploy-mesh-agent -Variables @{ DryRun = $true }
Invoke-AitherPlaybook deploy-mesh-agent
```

MIT-licensed, like everything in `awskills`.
