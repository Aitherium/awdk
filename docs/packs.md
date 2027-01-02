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


Built from `v4.2.25` (adk 4.2.25).

| Pack | Version | Download | Size | What it is |
|---|---|---|---|---|
| **[Aither System Orchestrator](packs/aither.md)** | `4.2.25` | [aither-4.2.25.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.25/aither-4.2.25.tar.gz) | 10.0 KB | Aither — System Overseer & Orchestrator Brain Pack |
| **[Analyst Studio](packs/analyst.md)** | `4.2.25` | [analyst-4.2.25.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.25/analyst-4.2.25.tar.gz) | 5.3 KB | Analyst — Data & Structured-ML Agent Brain Pack |
| **[BeadSpace](packs/bead-space.md)** | `4.2.25` | [bead-space-4.2.25.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.25/bead-space-4.2.25.tar.gz) | 1.6 KB | BeadSpace — an aither-adk agent pack for bead-space |
| **[Claude Code Studio](packs/claude-code.md)** | `4.2.25` | [claude-code-4.2.25.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.25/claude-code-4.2.25.tar.gz) | 5.0 KB | Claude Code — Software Development Agent Brain Pack |
| **[DGG Research](packs/dgg_research.md)** | `4.2.25` | [dgg_research-4.2.25.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.25/dgg_research-4.2.25.tar.gz) | 7.2 KB | DGG Research — brain pack |
| **[GobboPack](packs/gobbonet.md)** | `4.2.25` | [gobbonet-4.2.25.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.25/gobbonet-4.2.25.tar.gz) | 66.3 KB | GobboNet Companion — an agent harness for a local-first chat client |
| **[Hermes Architecture Studio](packs/hermes.md)** | `4.2.25` | [hermes-4.2.25.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.25/hermes-4.2.25.tar.gz) | 6.2 KB | Hermes — Architecture & Reasoning Agent Brain Pack |
| **[Iris Visual Artisan](packs/iris.md)** | `4.2.25` | [iris-4.2.25.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.25/iris-4.2.25.tar.gz) | 8.2 KB | Iris — Visual Artisan Brain Pack |
| **[OpenClaw Research Studio](packs/openclaw.md)** | `4.2.25` | [openclaw-4.2.25.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.25/openclaw-4.2.25.tar.gz) | 5.1 KB | OpenClaw — Web Research Agent Brain Pack |
| **[Persona](packs/persona.md)** | `4.2.25` | [persona-4.2.25.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.25/persona-4.2.25.tar.gz) | 1.5 KB | Persona — an aither-adk agent pack for persona |

## Contents

- **aither** `4.2.25` — skills  
  `sha256:c2dc112e9bde92c6…`
- **analyst** `4.2.25` — agent config, skills  
  `sha256:76403b2627063191…`
- **bead-space** `4.2.25` — brain pack only  
  `sha256:63db8d83b4852393…`
- **claude-code** `4.2.25` — agent config, skills  
  `sha256:f0135afe6cc0f116…`
- **dgg_research** `4.2.25` — agent config, skills  
  `sha256:0d58b0ee64d8c838…`
- **gobbonet** `4.2.25` — agent config, Python  
  `sha256:a285f5112cab3eba…`
- **hermes** `4.2.25` — agent config, skills, Python  
  `sha256:6aba839f6738bbd2…`
- **iris** `4.2.25` — skills  
  `sha256:3a21f8c5e72370db…`
- **openclaw** `4.2.25` — agent config, skills  
  `sha256:23c3be3c16fff869…`
- **persona** `4.2.25` — brain pack only  
  `sha256:16a64f0241720273…`
