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


Built from `v4.2.8` (adk 4.2.8).

| Pack | Version | Download | Size | What it is |
|---|---|---|---|---|
| **[Aither System Orchestrator](packs/aither.md)** | `4.2.8` | [aither-4.2.8.tar.gz](https://github.com/Aitherium/aither-adk/releases/download/v4.2.8/aither-4.2.8.tar.gz) | 10.0 KB | Aither — System Overseer & Orchestrator Brain Pack |
| **[Analyst Studio](packs/analyst.md)** | `4.2.8` | [analyst-4.2.8.tar.gz](https://github.com/Aitherium/aither-adk/releases/download/v4.2.8/analyst-4.2.8.tar.gz) | 5.3 KB | Analyst — Data & Structured-ML Agent Brain Pack |
| **[BeadSpace](packs/bead-space.md)** | `4.2.8` | [bead-space-4.2.8.tar.gz](https://github.com/Aitherium/aither-adk/releases/download/v4.2.8/bead-space-4.2.8.tar.gz) | 1.5 KB | BeadSpace — an aither-adk agent pack for bead-space |
| **[Claude Code Studio](packs/claude-code.md)** | `4.2.8` | [claude-code-4.2.8.tar.gz](https://github.com/Aitherium/aither-adk/releases/download/v4.2.8/claude-code-4.2.8.tar.gz) | 5.0 KB | Claude Code — Software Development Agent Brain Pack |
| **[DGG Research](packs/dgg_research.md)** | `4.2.8` | [dgg_research-4.2.8.tar.gz](https://github.com/Aitherium/aither-adk/releases/download/v4.2.8/dgg_research-4.2.8.tar.gz) | 7.2 KB | DGG Research — brain pack |
| **[GobboPack](packs/gobbonet.md)** | `4.2.8` | [gobbonet-4.2.8.tar.gz](https://github.com/Aitherium/aither-adk/releases/download/v4.2.8/gobbonet-4.2.8.tar.gz) | 66.2 KB | GobboNet Companion — an agent harness for a local-first chat client |
| **[Hermes Architecture Studio](packs/hermes.md)** | `4.2.8` | [hermes-4.2.8.tar.gz](https://github.com/Aitherium/aither-adk/releases/download/v4.2.8/hermes-4.2.8.tar.gz) | 18.3 KB | Hermes — Architecture & Reasoning Agent Brain Pack |
| **[Iris Visual Artisan](packs/iris.md)** | `4.2.8` | [iris-4.2.8.tar.gz](https://github.com/Aitherium/aither-adk/releases/download/v4.2.8/iris-4.2.8.tar.gz) | 8.2 KB | Iris — Visual Artisan Brain Pack |
| **[OpenClaw Research Studio](packs/openclaw.md)** | `4.2.8` | [openclaw-4.2.8.tar.gz](https://github.com/Aitherium/aither-adk/releases/download/v4.2.8/openclaw-4.2.8.tar.gz) | 5.1 KB | OpenClaw — Web Research Agent Brain Pack |
| **[Persona](packs/persona.md)** | `4.2.8` | [persona-4.2.8.tar.gz](https://github.com/Aitherium/aither-adk/releases/download/v4.2.8/persona-4.2.8.tar.gz) | 1.5 KB | Persona — an aither-adk agent pack for persona |

## Contents

- **aither** `4.2.8` — skills  
  `sha256:8f2c421f469898c3…`
- **analyst** `4.2.8` — agent config, skills  
  `sha256:9f9d2639b089124b…`
- **bead-space** `4.2.8` — brain pack only  
  `sha256:4acdb55b39b9f34c…`
- **claude-code** `4.2.8` — agent config, skills  
  `sha256:6b4e1848de26fcbc…`
- **dgg_research** `4.2.8` — agent config, skills  
  `sha256:d81192efc5030767…`
- **gobbonet** `4.2.8` — agent config, Python  
  `sha256:7bd77e1892bac440…`
- **hermes** `4.2.8` — agent config, skills, Python  
  `sha256:bd9d58d9900cbcd5…`
- **iris** `4.2.8` — skills  
  `sha256:44af6a44d66d110d…`
- **openclaw** `4.2.8` — agent config, skills  
  `sha256:0f43bef0eaee11dd…`
- **persona** `4.2.8` — brain pack only  
  `sha256:e9a10c8691dfd79c…`
