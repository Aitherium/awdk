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


Built from `v4.2.13` (adk 4.2.13).

| Pack | Version | Download | Size | What it is |
|---|---|---|---|---|
| **[Aither System Orchestrator](packs/aither.md)** | `4.2.13` | [aither-4.2.13.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.13/aither-4.2.13.tar.gz) | 10.0 KB | Aither — System Overseer & Orchestrator Brain Pack |
| **[Analyst Studio](packs/analyst.md)** | `4.2.13` | [analyst-4.2.13.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.13/analyst-4.2.13.tar.gz) | 5.3 KB | Analyst — Data & Structured-ML Agent Brain Pack |
| **[BeadSpace](packs/bead-space.md)** | `4.2.13` | [bead-space-4.2.13.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.13/bead-space-4.2.13.tar.gz) | 1.5 KB | BeadSpace — an aither-adk agent pack for bead-space |
| **[Claude Code Studio](packs/claude-code.md)** | `4.2.13` | [claude-code-4.2.13.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.13/claude-code-4.2.13.tar.gz) | 5.0 KB | Claude Code — Software Development Agent Brain Pack |
| **[DGG Research](packs/dgg_research.md)** | `4.2.13` | [dgg_research-4.2.13.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.13/dgg_research-4.2.13.tar.gz) | 7.2 KB | DGG Research — brain pack |
| **[GobboPack](packs/gobbonet.md)** | `4.2.13` | [gobbonet-4.2.13.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.13/gobbonet-4.2.13.tar.gz) | 66.2 KB | GobboNet Companion — an agent harness for a local-first chat client |
| **[Hermes Architecture Studio](packs/hermes.md)** | `4.2.13` | [hermes-4.2.13.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.13/hermes-4.2.13.tar.gz) | 6.2 KB | Hermes — Architecture & Reasoning Agent Brain Pack |
| **[Iris Visual Artisan](packs/iris.md)** | `4.2.13` | [iris-4.2.13.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.13/iris-4.2.13.tar.gz) | 8.2 KB | Iris — Visual Artisan Brain Pack |
| **[OpenClaw Research Studio](packs/openclaw.md)** | `4.2.13` | [openclaw-4.2.13.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.13/openclaw-4.2.13.tar.gz) | 5.1 KB | OpenClaw — Web Research Agent Brain Pack |
| **[Persona](packs/persona.md)** | `4.2.13` | [persona-4.2.13.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.13/persona-4.2.13.tar.gz) | 1.5 KB | Persona — an aither-adk agent pack for persona |

## Contents

- **aither** `4.2.13` — skills  
  `sha256:75112a4a441a7c60…`
- **analyst** `4.2.13` — agent config, skills  
  `sha256:f3614f15231a1509…`
- **bead-space** `4.2.13` — brain pack only  
  `sha256:0fae011ca9db1960…`
- **claude-code** `4.2.13` — agent config, skills  
  `sha256:c4aab12e4ff8f2d5…`
- **dgg_research** `4.2.13` — agent config, skills  
  `sha256:e119124d59ba35f4…`
- **gobbonet** `4.2.13` — agent config, Python  
  `sha256:fe3160b0df6fe0d1…`
- **hermes** `4.2.13` — agent config, skills, Python  
  `sha256:d553d4415698637e…`
- **iris** `4.2.13` — skills  
  `sha256:cb659e58a0915c48…`
- **openclaw** `4.2.13` — agent config, skills  
  `sha256:2462c64dee415cdf…`
- **persona** `4.2.13` — brain pack only  
  `sha256:f627437c75e96daa…`
