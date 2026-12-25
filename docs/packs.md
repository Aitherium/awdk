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


Built from `v4.2.9` (adk 4.2.9).

| Pack | Version | Download | Size | What it is |
|---|---|---|---|---|
| **[Aither System Orchestrator](packs/aither.md)** | `4.2.9` | [aither-4.2.9.tar.gz](https://github.com/Aitherium/aither-adk/releases/download/v4.2.9/aither-4.2.9.tar.gz) | 10.0 KB | Aither — System Overseer & Orchestrator Brain Pack |
| **[Analyst Studio](packs/analyst.md)** | `4.2.9` | [analyst-4.2.9.tar.gz](https://github.com/Aitherium/aither-adk/releases/download/v4.2.9/analyst-4.2.9.tar.gz) | 5.3 KB | Analyst — Data & Structured-ML Agent Brain Pack |
| **[BeadSpace](packs/bead-space.md)** | `4.2.9` | [bead-space-4.2.9.tar.gz](https://github.com/Aitherium/aither-adk/releases/download/v4.2.9/bead-space-4.2.9.tar.gz) | 1.5 KB | BeadSpace — an aither-adk agent pack for bead-space |
| **[Claude Code Studio](packs/claude-code.md)** | `4.2.9` | [claude-code-4.2.9.tar.gz](https://github.com/Aitherium/aither-adk/releases/download/v4.2.9/claude-code-4.2.9.tar.gz) | 5.0 KB | Claude Code — Software Development Agent Brain Pack |
| **[DGG Research](packs/dgg_research.md)** | `4.2.9` | [dgg_research-4.2.9.tar.gz](https://github.com/Aitherium/aither-adk/releases/download/v4.2.9/dgg_research-4.2.9.tar.gz) | 7.2 KB | DGG Research — brain pack |
| **[GobboPack](packs/gobbonet.md)** | `4.2.9` | [gobbonet-4.2.9.tar.gz](https://github.com/Aitherium/aither-adk/releases/download/v4.2.9/gobbonet-4.2.9.tar.gz) | 66.2 KB | GobboNet Companion — an agent harness for a local-first chat client |
| **[Hermes Architecture Studio](packs/hermes.md)** | `4.2.9` | [hermes-4.2.9.tar.gz](https://github.com/Aitherium/aither-adk/releases/download/v4.2.9/hermes-4.2.9.tar.gz) | 6.2 KB | Hermes — Architecture & Reasoning Agent Brain Pack |
| **[Iris Visual Artisan](packs/iris.md)** | `4.2.9` | [iris-4.2.9.tar.gz](https://github.com/Aitherium/aither-adk/releases/download/v4.2.9/iris-4.2.9.tar.gz) | 8.2 KB | Iris — Visual Artisan Brain Pack |
| **[OpenClaw Research Studio](packs/openclaw.md)** | `4.2.9` | [openclaw-4.2.9.tar.gz](https://github.com/Aitherium/aither-adk/releases/download/v4.2.9/openclaw-4.2.9.tar.gz) | 5.1 KB | OpenClaw — Web Research Agent Brain Pack |
| **[Persona](packs/persona.md)** | `4.2.9` | [persona-4.2.9.tar.gz](https://github.com/Aitherium/aither-adk/releases/download/v4.2.9/persona-4.2.9.tar.gz) | 1.5 KB | Persona — an aither-adk agent pack for persona |

## Contents

- **aither** `4.2.9` — skills  
  `sha256:6ae1be9992060613…`
- **analyst** `4.2.9` — agent config, skills  
  `sha256:26932a2c89297318…`
- **bead-space** `4.2.9` — brain pack only  
  `sha256:3417e5d33382b5a5…`
- **claude-code** `4.2.9` — agent config, skills  
  `sha256:5836f41a852f411a…`
- **dgg_research** `4.2.9` — agent config, skills  
  `sha256:f205eed9c4a12865…`
- **gobbonet** `4.2.9` — agent config, Python  
  `sha256:408e1942855981b4…`
- **hermes** `4.2.9` — agent config, skills, Python  
  `sha256:2d15da9c57895808…`
- **iris** `4.2.9` — skills  
  `sha256:2e2955ac5be5b368…`
- **openclaw** `4.2.9` — agent config, skills  
  `sha256:2ca7518610039c2e…`
- **persona** `4.2.9` — brain pack only  
  `sha256:b2a140e6d649b004…`
