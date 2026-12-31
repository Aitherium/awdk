# Agent packs

Each pack is a standalone download. Take one, run its installer, and adk finds
it — you do not need the rest of the framework to try a single pack.

```bash
tar xzf <pack>-<version>.tar.gz
python <pack>/install.py
```

That copies the pack to `~/.aither/packs/<name>/`, a location adk discovers with
no configuration, then **verifies** the pack is discoverable rather than assuming
it. If adk is not installed yet the installer says so and still places the files,
so the order does not matter:

```bash
pip install aither-adk
```

Every artifact ships a `.sha256` next to it. Verify before you trust it:

```bash
sha256sum -c <pack>-<version>.sha256
```


Built from `v4.2.22` (adk 4.2.22).

| Pack | Version | Download | Size | What it is |
|---|---|---|---|---|
| **[Aither System Orchestrator](packs/aither.md)** | `4.2.22` | [aither-4.2.22.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.22/aither-4.2.22.tar.gz) | 10.0 KB | Aither — System Overseer & Orchestrator Brain Pack |
| **[Analyst Studio](packs/analyst.md)** | `4.2.22` | [analyst-4.2.22.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.22/analyst-4.2.22.tar.gz) | 5.3 KB | Analyst — Data & Structured-ML Agent Brain Pack |
| **[BeadSpace](packs/bead-space.md)** | `4.2.22` | [bead-space-4.2.22.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.22/bead-space-4.2.22.tar.gz) | 1.6 KB | BeadSpace — an aither-adk agent pack for bead-space |
| **[Claude Code Studio](packs/claude-code.md)** | `4.2.22` | [claude-code-4.2.22.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.22/claude-code-4.2.22.tar.gz) | 5.0 KB | Claude Code — Software Development Agent Brain Pack |
| **[DGG Research](packs/dgg_research.md)** | `4.2.22` | [dgg_research-4.2.22.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.22/dgg_research-4.2.22.tar.gz) | 7.2 KB | DGG Research — brain pack |
| **[GobboPack](packs/gobbonet.md)** | `4.2.22` | [gobbonet-4.2.22.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.22/gobbonet-4.2.22.tar.gz) | 66.2 KB | GobboNet Companion — an agent harness for a local-first chat client |
| **[Hermes Architecture Studio](packs/hermes.md)** | `4.2.22` | [hermes-4.2.22.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.22/hermes-4.2.22.tar.gz) | 6.2 KB | Hermes — Architecture & Reasoning Agent Brain Pack |
| **[Iris Visual Artisan](packs/iris.md)** | `4.2.22` | [iris-4.2.22.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.22/iris-4.2.22.tar.gz) | 8.2 KB | Iris — Visual Artisan Brain Pack |
| **[OpenClaw Research Studio](packs/openclaw.md)** | `4.2.22` | [openclaw-4.2.22.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.22/openclaw-4.2.22.tar.gz) | 5.1 KB | OpenClaw — Web Research Agent Brain Pack |
| **[Persona](packs/persona.md)** | `4.2.22` | [persona-4.2.22.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.22/persona-4.2.22.tar.gz) | 1.5 KB | Persona — an aither-adk agent pack for persona |

## Contents

- **aither** `4.2.22` — skills  
  `sha256:cfd7f0160951e2b6…`
- **analyst** `4.2.22` — agent config, skills  
  `sha256:606e2eeb67629cf5…`
- **bead-space** `4.2.22` — brain pack only  
  `sha256:1a13c60667224683…`
- **claude-code** `4.2.22` — agent config, skills  
  `sha256:809fb04c617a7fd3…`
- **dgg_research** `4.2.22` — agent config, skills  
  `sha256:1b76767a91105cd9…`
- **gobbonet** `4.2.22` — agent config, Python  
  `sha256:744f154c1a340b66…`
- **hermes** `4.2.22` — agent config, skills, Python  
  `sha256:224810c4678e0a0a…`
- **iris** `4.2.22` — skills  
  `sha256:0d36e5c0c0f0f21a…`
- **openclaw** `4.2.22` — agent config, skills  
  `sha256:7847f59760e3bb7b…`
- **persona** `4.2.22` — brain pack only  
  `sha256:1b5f213fb584fb13…`
