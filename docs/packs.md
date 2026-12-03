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
  `sha256:ed152e34b449092a…`
- **analyst** `4.1.0` — agent config, skills  
  `sha256:1f335d972a8e248c…`
- **bead-space** `4.1.0` — brain pack only  
  `sha256:ddb7c9fe6abd1df4…`
- **claude-code** `4.1.0` — agent config, skills  
  `sha256:0e20936eeb03bf57…`
- **dgg_research** `4.1.0` — agent config, skills  
  `sha256:ae579e7215f26cea…`
- **gobbonet** `4.1.0` — agent config, Python  
  `sha256:fd9f1d63190566d0…`
- **hermes** `4.1.0` — agent config, skills  
  `sha256:315e008b568989cd…`
- **iris** `4.1.0` — skills  
  `sha256:8993fe45b9c352c1…`
- **openclaw** `4.1.0` — agent config, skills  
  `sha256:01dd4fb1cedb8f63…`
- **persona** `4.1.0` — brain pack only  
  `sha256:7f73f0a53cacf185…`
