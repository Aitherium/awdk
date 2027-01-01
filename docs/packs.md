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
| **[BeadSpace](packs/bead-space.md)** | `4.2.24` | [bead-space-4.2.24.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.24/bead-space-4.2.24.tar.gz) | 1.6 KB | BeadSpace — an aither-adk agent pack for bead-space |
| **[Claude Code Studio](packs/claude-code.md)** | `4.2.24` | [claude-code-4.2.24.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.24/claude-code-4.2.24.tar.gz) | 5.0 KB | Claude Code — Software Development Agent Brain Pack |
| **[DGG Research](packs/dgg_research.md)** | `4.2.24` | [dgg_research-4.2.24.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.24/dgg_research-4.2.24.tar.gz) | 7.2 KB | DGG Research — brain pack |
| **[GobboPack](packs/gobbonet.md)** | `4.2.24` | [gobbonet-4.2.24.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.24/gobbonet-4.2.24.tar.gz) | 66.2 KB | GobboNet Companion — an agent harness for a local-first chat client |
| **[Hermes Architecture Studio](packs/hermes.md)** | `4.2.24` | [hermes-4.2.24.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.24/hermes-4.2.24.tar.gz) | 6.3 KB | Hermes — Architecture & Reasoning Agent Brain Pack |
| **[Iris Visual Artisan](packs/iris.md)** | `4.2.24` | [iris-4.2.24.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.24/iris-4.2.24.tar.gz) | 8.2 KB | Iris — Visual Artisan Brain Pack |
| **[OpenClaw Research Studio](packs/openclaw.md)** | `4.2.24` | [openclaw-4.2.24.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.24/openclaw-4.2.24.tar.gz) | 5.2 KB | OpenClaw — Web Research Agent Brain Pack |
| **[Persona](packs/persona.md)** | `4.2.24` | [persona-4.2.24.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.24/persona-4.2.24.tar.gz) | 1.5 KB | Persona — an aither-adk agent pack for persona |

## Contents

- **aither** `4.2.24` — skills  
  `sha256:b54d261033a15657…`
- **analyst** `4.2.24` — agent config, skills  
  `sha256:7aa16245b0f0be18…`
- **bead-space** `4.2.24` — brain pack only  
  `sha256:90cb9d76822fa287…`
- **claude-code** `4.2.24` — agent config, skills  
  `sha256:971b2622a1c5edda…`
- **dgg_research** `4.2.24` — agent config, skills  
  `sha256:91cd7c6ea8ed34a7…`
- **gobbonet** `4.2.24` — agent config, Python  
  `sha256:6b251905c3deff19…`
- **hermes** `4.2.24` — agent config, skills, Python  
  `sha256:dd238d66a7b50cb0…`
- **iris** `4.2.24` — skills  
  `sha256:5ef206970cf2f13b…`
- **openclaw** `4.2.24` — agent config, skills  
  `sha256:1d4d0a0f99c5c7a2…`
- **persona** `4.2.24` — brain pack only  
  `sha256:2c61b75816d7eaf5…`
