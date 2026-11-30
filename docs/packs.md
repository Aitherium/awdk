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
  `sha256:e8805c870e96b421…`
- **analyst** `4.0.2` — agent config, skills  
  `sha256:b945165ae6e2974a…`
- **bead-space** `4.0.2` — brain pack only  
  `sha256:f1bbd6688b04bfb9…`
- **claude-code** `4.0.2` — agent config, skills  
  `sha256:bcc0eac74e44146b…`
- **dgg_research** `4.0.2` — agent config, skills  
  `sha256:5c9cdda13b9762c7…`
- **gobbonet** `4.0.2` — agent config, Python  
  `sha256:dd74e8f61e289f8e…`
- **hermes** `4.0.2` — agent config, skills  
  `sha256:4457c5b49ffdc015…`
- **iris** `4.0.2` — skills  
  `sha256:46c0b37312aec0f9…`
- **openclaw** `4.0.2` — agent config, skills  
  `sha256:2746f52bf478d12c…`
- **persona** `4.0.2` — brain pack only  
  `sha256:a9813bbc4445d5eb…`
