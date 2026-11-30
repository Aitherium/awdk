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


Built from `v4.0.2` (adk 4.0.2).

| Pack | Version | Download | Size | What it is |
|---|---|---|---|---|
| **[Aither System Orchestrator](packs/aither.md)** | `4.0.2` | [aither-4.0.2.tar.gz](https://github.com/Aitherium/aither-adk/releases/download/v4.0.2/aither-4.0.2.tar.gz) | 10.0 KB | Aither — System Overseer & Orchestrator Brain Pack |
| **[Analyst Studio](packs/analyst.md)** | `4.0.2` | [analyst-4.0.2.tar.gz](https://github.com/Aitherium/aither-adk/releases/download/v4.0.2/analyst-4.0.2.tar.gz) | 5.3 KB | Analyst — Data & Structured-ML Agent Brain Pack |
| **[BeadSpace](packs/bead-space.md)** | `4.0.2` | [bead-space-4.0.2.tar.gz](https://github.com/Aitherium/aither-adk/releases/download/v4.0.2/bead-space-4.0.2.tar.gz) | 1.5 KB | BeadSpace — an aither-adk agent pack for bead-space |
| **[Claude Code Studio](packs/claude-code.md)** | `4.0.2` | [claude-code-4.0.2.tar.gz](https://github.com/Aitherium/aither-adk/releases/download/v4.0.2/claude-code-4.0.2.tar.gz) | 5.0 KB | Claude Code — Software Development Agent Brain Pack |
| **[DGG Research](packs/dgg_research.md)** | `4.0.2` | [dgg_research-4.0.2.tar.gz](https://github.com/Aitherium/aither-adk/releases/download/v4.0.2/dgg_research-4.0.2.tar.gz) | 7.2 KB | DGG Research — brain pack |
| **[GobboPack](packs/gobbonet.md)** | `4.0.2` | [gobbonet-4.0.2.tar.gz](https://github.com/Aitherium/aither-adk/releases/download/v4.0.2/gobbonet-4.0.2.tar.gz) | 66.2 KB | GobboNet Companion — an agent harness for a local-first chat client |
| **[Hermes Architecture Studio](packs/hermes.md)** | `4.0.2` | [hermes-4.0.2.tar.gz](https://github.com/Aitherium/aither-adk/releases/download/v4.0.2/hermes-4.0.2.tar.gz) | 4.9 KB | Hermes — Architecture & Reasoning Agent Brain Pack |
| **[Iris Visual Artisan](packs/iris.md)** | `4.0.2` | [iris-4.0.2.tar.gz](https://github.com/Aitherium/aither-adk/releases/download/v4.0.2/iris-4.0.2.tar.gz) | 8.2 KB | Iris — Visual Artisan Brain Pack |
| **[OpenClaw Research Studio](packs/openclaw.md)** | `4.0.2` | [openclaw-4.0.2.tar.gz](https://github.com/Aitherium/aither-adk/releases/download/v4.0.2/openclaw-4.0.2.tar.gz) | 5.1 KB | OpenClaw — Web Research Agent Brain Pack |
| **[Persona](packs/persona.md)** | `4.0.2` | [persona-4.0.2.tar.gz](https://github.com/Aitherium/aither-adk/releases/download/v4.0.2/persona-4.0.2.tar.gz) | 1.5 KB | Persona — an aither-adk agent pack for persona |

## Contents

- **aither** `4.0.2` — skills  
  `sha256:d9b00ec16d75a131…`
- **analyst** `4.0.2` — agent config, skills  
  `sha256:7e130e4fafbd8b8f…`
- **bead-space** `4.0.2` — brain pack only  
  `sha256:0bc0b83ce4a95487…`
- **claude-code** `4.0.2` — agent config, skills  
  `sha256:90d2dcf297d67c03…`
- **dgg_research** `4.0.2` — agent config, skills  
  `sha256:55216b3de6471059…`
- **gobbonet** `4.0.2` — agent config, Python  
  `sha256:44aaa9f488a917cd…`
- **hermes** `4.0.2` — agent config, skills  
  `sha256:ab8a394a8430e29c…`
- **iris** `4.0.2` — skills  
  `sha256:bfe64403787a414f…`
- **openclaw** `4.0.2` — agent config, skills  
  `sha256:ebec1e3dabc4c141…`
- **persona** `4.0.2` — brain pack only  
  `sha256:39eaa2e01c4d631d…`
