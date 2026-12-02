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


Built from `v4.1.0` (adk 4.1.0).

| Pack | Version | Download | Size | What it is |
|---|---|---|---|---|
| **[Aither System Orchestrator](packs/aither.md)** | `4.1.0` | [aither-4.1.0.tar.gz](https://github.com/Aitherium/aither-adk/releases/download/v4.1.0/aither-4.1.0.tar.gz) | 10.0 KB | Aither — System Overseer & Orchestrator Brain Pack |
| **[Analyst Studio](packs/analyst.md)** | `4.1.0` | [analyst-4.1.0.tar.gz](https://github.com/Aitherium/aither-adk/releases/download/v4.1.0/analyst-4.1.0.tar.gz) | 5.3 KB | Analyst — Data & Structured-ML Agent Brain Pack |
| **[BeadSpace](packs/bead-space.md)** | `4.1.0` | [bead-space-4.1.0.tar.gz](https://github.com/Aitherium/aither-adk/releases/download/v4.1.0/bead-space-4.1.0.tar.gz) | 1.5 KB | BeadSpace — an aither-adk agent pack for bead-space |
| **[Claude Code Studio](packs/claude-code.md)** | `4.1.0` | [claude-code-4.1.0.tar.gz](https://github.com/Aitherium/aither-adk/releases/download/v4.1.0/claude-code-4.1.0.tar.gz) | 5.0 KB | Claude Code — Software Development Agent Brain Pack |
| **[DGG Research](packs/dgg_research.md)** | `4.1.0` | [dgg_research-4.1.0.tar.gz](https://github.com/Aitherium/aither-adk/releases/download/v4.1.0/dgg_research-4.1.0.tar.gz) | 7.2 KB | DGG Research — brain pack |
| **[GobboPack](packs/gobbonet.md)** | `4.1.0` | [gobbonet-4.1.0.tar.gz](https://github.com/Aitherium/aither-adk/releases/download/v4.1.0/gobbonet-4.1.0.tar.gz) | 66.2 KB | GobboNet Companion — an agent harness for a local-first chat client |
| **[Hermes Architecture Studio](packs/hermes.md)** | `4.1.0` | [hermes-4.1.0.tar.gz](https://github.com/Aitherium/aither-adk/releases/download/v4.1.0/hermes-4.1.0.tar.gz) | 4.9 KB | Hermes — Architecture & Reasoning Agent Brain Pack |
| **[Iris Visual Artisan](packs/iris.md)** | `4.1.0` | [iris-4.1.0.tar.gz](https://github.com/Aitherium/aither-adk/releases/download/v4.1.0/iris-4.1.0.tar.gz) | 8.2 KB | Iris — Visual Artisan Brain Pack |
| **[OpenClaw Research Studio](packs/openclaw.md)** | `4.1.0` | [openclaw-4.1.0.tar.gz](https://github.com/Aitherium/aither-adk/releases/download/v4.1.0/openclaw-4.1.0.tar.gz) | 5.1 KB | OpenClaw — Web Research Agent Brain Pack |
| **[Persona](packs/persona.md)** | `4.1.0` | [persona-4.1.0.tar.gz](https://github.com/Aitherium/aither-adk/releases/download/v4.1.0/persona-4.1.0.tar.gz) | 1.5 KB | Persona — an aither-adk agent pack for persona |

## Contents

- **aither** `4.1.0` — skills  
  `sha256:733199efb554bc29…`
- **analyst** `4.1.0` — agent config, skills  
  `sha256:2fc0cf81308c970e…`
- **bead-space** `4.1.0` — brain pack only  
  `sha256:eaf9f91f50305ef1…`
- **claude-code** `4.1.0` — agent config, skills  
  `sha256:d1192d7347e2c94d…`
- **dgg_research** `4.1.0` — agent config, skills  
  `sha256:0b28e27017c63fff…`
- **gobbonet** `4.1.0` — agent config, Python  
  `sha256:8174c6821d9d5a9b…`
- **hermes** `4.1.0` — agent config, skills  
  `sha256:f638fe6541ce0517…`
- **iris** `4.1.0` — skills  
  `sha256:9bab56f559096b8d…`
- **openclaw** `4.1.0` — agent config, skills  
  `sha256:67f28d8034cc19a3…`
- **persona** `4.1.0` — brain pack only  
  `sha256:7cdceacceaf93ae1…`
