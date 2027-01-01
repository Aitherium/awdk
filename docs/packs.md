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


Built from `v4.2.24` (adk 4.2.24).

| Pack | Version | Download | Size | What it is |
|---|---|---|---|---|
| **[Aither System Orchestrator](packs/aither.md)** | `4.2.24` | [aither-4.2.24.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.24/aither-4.2.24.tar.gz) | 10.0 KB | Aither — System Overseer & Orchestrator Brain Pack |
| **[Analyst Studio](packs/analyst.md)** | `4.2.24` | [analyst-4.2.24.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.24/analyst-4.2.24.tar.gz) | 5.3 KB | Analyst — Data & Structured-ML Agent Brain Pack |
| **[BeadSpace](packs/bead-space.md)** | `4.2.24` | [bead-space-4.2.24.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.24/bead-space-4.2.24.tar.gz) | 1.5 KB | BeadSpace — an aither-adk agent pack for bead-space |
| **[Claude Code Studio](packs/claude-code.md)** | `4.2.24` | [claude-code-4.2.24.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.24/claude-code-4.2.24.tar.gz) | 5.0 KB | Claude Code — Software Development Agent Brain Pack |
| **[DGG Research](packs/dgg_research.md)** | `4.2.24` | [dgg_research-4.2.24.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.24/dgg_research-4.2.24.tar.gz) | 7.2 KB | DGG Research — brain pack |
| **[GobboPack](packs/gobbonet.md)** | `4.2.24` | [gobbonet-4.2.24.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.24/gobbonet-4.2.24.tar.gz) | 66.2 KB | GobboNet Companion — an agent harness for a local-first chat client |
| **[Hermes Architecture Studio](packs/hermes.md)** | `4.2.24` | [hermes-4.2.24.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.24/hermes-4.2.24.tar.gz) | 6.2 KB | Hermes — Architecture & Reasoning Agent Brain Pack |
| **[Iris Visual Artisan](packs/iris.md)** | `4.2.24` | [iris-4.2.24.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.24/iris-4.2.24.tar.gz) | 8.2 KB | Iris — Visual Artisan Brain Pack |
| **[OpenClaw Research Studio](packs/openclaw.md)** | `4.2.24` | [openclaw-4.2.24.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.24/openclaw-4.2.24.tar.gz) | 5.2 KB | OpenClaw — Web Research Agent Brain Pack |
| **[Persona](packs/persona.md)** | `4.2.24` | [persona-4.2.24.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.24/persona-4.2.24.tar.gz) | 1.5 KB | Persona — an aither-adk agent pack for persona |

## Contents

- **aither** `4.2.24` — skills  
  `sha256:2fb178c009aa09da…`
- **analyst** `4.2.24` — agent config, skills  
  `sha256:a4a9cbbb31d645ee…`
- **bead-space** `4.2.24` — brain pack only  
  `sha256:10e5cba216e7e000…`
- **claude-code** `4.2.24` — agent config, skills  
  `sha256:37b4853b0d516e8f…`
- **dgg_research** `4.2.24` — agent config, skills  
  `sha256:3a08e044252b6c91…`
- **gobbonet** `4.2.24` — agent config, Python  
  `sha256:b07ef14511abd3ad…`
- **hermes** `4.2.24` — agent config, skills, Python  
  `sha256:a7a704c3759e7874…`
- **iris** `4.2.24` — skills  
  `sha256:bd789a17c5659baa…`
- **openclaw** `4.2.24` — agent config, skills  
  `sha256:6ebd5a3cb7ca914f…`
- **persona** `4.2.24` — brain pack only  
  `sha256:985201aac253efa7…`
