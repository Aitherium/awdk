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
| **[BeadSpace](packs/bead-space.md)** | `4.2.22` | [bead-space-4.2.22.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.22/bead-space-4.2.22.tar.gz) | 1.5 KB | BeadSpace — an aither-adk agent pack for bead-space |
| **[Claude Code Studio](packs/claude-code.md)** | `4.2.22` | [claude-code-4.2.22.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.22/claude-code-4.2.22.tar.gz) | 5.0 KB | Claude Code — Software Development Agent Brain Pack |
| **[DGG Research](packs/dgg_research.md)** | `4.2.22` | [dgg_research-4.2.22.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.22/dgg_research-4.2.22.tar.gz) | 7.2 KB | DGG Research — brain pack |
| **[GobboPack](packs/gobbonet.md)** | `4.2.22` | [gobbonet-4.2.22.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.22/gobbonet-4.2.22.tar.gz) | 66.2 KB | GobboNet Companion — an agent harness for a local-first chat client |
| **[Hermes Architecture Studio](packs/hermes.md)** | `4.2.22` | [hermes-4.2.22.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.22/hermes-4.2.22.tar.gz) | 6.2 KB | Hermes — Architecture & Reasoning Agent Brain Pack |
| **[Iris Visual Artisan](packs/iris.md)** | `4.2.22` | [iris-4.2.22.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.22/iris-4.2.22.tar.gz) | 8.2 KB | Iris — Visual Artisan Brain Pack |
| **[OpenClaw Research Studio](packs/openclaw.md)** | `4.2.22` | [openclaw-4.2.22.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.22/openclaw-4.2.22.tar.gz) | 5.1 KB | OpenClaw — Web Research Agent Brain Pack |
| **[Persona](packs/persona.md)** | `4.2.22` | [persona-4.2.22.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.22/persona-4.2.22.tar.gz) | 1.5 KB | Persona — an aither-adk agent pack for persona |

## Contents

- **aither** `4.2.22` — skills  
  `sha256:cd5e0666caa17366…`
- **analyst** `4.2.22` — agent config, skills  
  `sha256:d71beec04412b805…`
- **bead-space** `4.2.22` — brain pack only  
  `sha256:bf8aaacb3105bb13…`
- **claude-code** `4.2.22` — agent config, skills  
  `sha256:17e20e443fe8592e…`
- **dgg_research** `4.2.22` — agent config, skills  
  `sha256:26123f6d0e0b9e80…`
- **gobbonet** `4.2.22` — agent config, Python  
  `sha256:91772b2a079f7bea…`
- **hermes** `4.2.22` — agent config, skills, Python  
  `sha256:26ea0fd9bcf57aaa…`
- **iris** `4.2.22` — skills  
  `sha256:1a14d2f2bbd26062…`
- **openclaw** `4.2.22` — agent config, skills  
  `sha256:0c55b089c584dfb1…`
- **persona** `4.2.22` — brain pack only  
  `sha256:0ca9e3d907cc4493…`
