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


Built from `v4.2.12` (adk 4.2.12).

| Pack | Version | Download | Size | What it is |
|---|---|---|---|---|
| **[Aither System Orchestrator](packs/aither.md)** | `4.2.12` | [aither-4.2.12.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.12/aither-4.2.12.tar.gz) | 10.0 KB | Aither — System Overseer & Orchestrator Brain Pack |
| **[Analyst Studio](packs/analyst.md)** | `4.2.12` | [analyst-4.2.12.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.12/analyst-4.2.12.tar.gz) | 5.3 KB | Analyst — Data & Structured-ML Agent Brain Pack |
| **[BeadSpace](packs/bead-space.md)** | `4.2.12` | [bead-space-4.2.12.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.12/bead-space-4.2.12.tar.gz) | 1.5 KB | BeadSpace — an aither-adk agent pack for bead-space |
| **[Claude Code Studio](packs/claude-code.md)** | `4.2.12` | [claude-code-4.2.12.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.12/claude-code-4.2.12.tar.gz) | 5.0 KB | Claude Code — Software Development Agent Brain Pack |
| **[DGG Research](packs/dgg_research.md)** | `4.2.12` | [dgg_research-4.2.12.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.12/dgg_research-4.2.12.tar.gz) | 7.2 KB | DGG Research — brain pack |
| **[GobboPack](packs/gobbonet.md)** | `4.2.12` | [gobbonet-4.2.12.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.12/gobbonet-4.2.12.tar.gz) | 66.2 KB | GobboNet Companion — an agent harness for a local-first chat client |
| **[Hermes Architecture Studio](packs/hermes.md)** | `4.2.12` | [hermes-4.2.12.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.12/hermes-4.2.12.tar.gz) | 6.2 KB | Hermes — Architecture & Reasoning Agent Brain Pack |
| **[Iris Visual Artisan](packs/iris.md)** | `4.2.12` | [iris-4.2.12.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.12/iris-4.2.12.tar.gz) | 8.2 KB | Iris — Visual Artisan Brain Pack |
| **[OpenClaw Research Studio](packs/openclaw.md)** | `4.2.12` | [openclaw-4.2.12.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.12/openclaw-4.2.12.tar.gz) | 5.1 KB | OpenClaw — Web Research Agent Brain Pack |
| **[Persona](packs/persona.md)** | `4.2.12` | [persona-4.2.12.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.12/persona-4.2.12.tar.gz) | 1.5 KB | Persona — an aither-adk agent pack for persona |

## Contents

- **aither** `4.2.12` — skills  
  `sha256:b8a641637de97768…`
- **analyst** `4.2.12` — agent config, skills  
  `sha256:c8d3c9f330ac75dd…`
- **bead-space** `4.2.12` — brain pack only  
  `sha256:7d4e547674330a5b…`
- **claude-code** `4.2.12` — agent config, skills  
  `sha256:df2a839b31ee49de…`
- **dgg_research** `4.2.12` — agent config, skills  
  `sha256:09b80686a50f9c37…`
- **gobbonet** `4.2.12` — agent config, Python  
  `sha256:cc717cf28e98d572…`
- **hermes** `4.2.12` — agent config, skills, Python  
  `sha256:6a0033bacdcdd5c8…`
- **iris** `4.2.12` — skills  
  `sha256:e14c6fe5fce1cf39…`
- **openclaw** `4.2.12` — agent config, skills  
  `sha256:9ed3b124a4655e18…`
- **persona** `4.2.12` — brain pack only  
  `sha256:b6e77de23727379b…`
