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


Built from `v4.2.15` (adk 4.2.15).

| Pack | Version | Download | Size | What it is |
|---|---|---|---|---|
| **[Aither System Orchestrator](packs/aither.md)** | `4.2.15` | [aither-4.2.15.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.15/aither-4.2.15.tar.gz) | 10.0 KB | Aither — System Overseer & Orchestrator Brain Pack |
| **[Analyst Studio](packs/analyst.md)** | `4.2.15` | [analyst-4.2.15.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.15/analyst-4.2.15.tar.gz) | 5.3 KB | Analyst — Data & Structured-ML Agent Brain Pack |
| **[BeadSpace](packs/bead-space.md)** | `4.2.15` | [bead-space-4.2.15.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.15/bead-space-4.2.15.tar.gz) | 1.5 KB | BeadSpace — an aither-adk agent pack for bead-space |
| **[Claude Code Studio](packs/claude-code.md)** | `4.2.15` | [claude-code-4.2.15.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.15/claude-code-4.2.15.tar.gz) | 5.0 KB | Claude Code — Software Development Agent Brain Pack |
| **[DGG Research](packs/dgg_research.md)** | `4.2.15` | [dgg_research-4.2.15.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.15/dgg_research-4.2.15.tar.gz) | 7.2 KB | DGG Research — brain pack |
| **[GobboPack](packs/gobbonet.md)** | `4.2.15` | [gobbonet-4.2.15.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.15/gobbonet-4.2.15.tar.gz) | 66.2 KB | GobboNet Companion — an agent harness for a local-first chat client |
| **[Hermes Architecture Studio](packs/hermes.md)** | `4.2.15` | [hermes-4.2.15.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.15/hermes-4.2.15.tar.gz) | 6.2 KB | Hermes — Architecture & Reasoning Agent Brain Pack |
| **[Iris Visual Artisan](packs/iris.md)** | `4.2.15` | [iris-4.2.15.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.15/iris-4.2.15.tar.gz) | 8.2 KB | Iris — Visual Artisan Brain Pack |
| **[OpenClaw Research Studio](packs/openclaw.md)** | `4.2.15` | [openclaw-4.2.15.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.15/openclaw-4.2.15.tar.gz) | 5.1 KB | OpenClaw — Web Research Agent Brain Pack |
| **[Persona](packs/persona.md)** | `4.2.15` | [persona-4.2.15.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.15/persona-4.2.15.tar.gz) | 1.5 KB | Persona — an aither-adk agent pack for persona |

## Contents

- **aither** `4.2.15` — skills  
  `sha256:c6b49e915268fd34…`
- **analyst** `4.2.15` — agent config, skills  
  `sha256:908379fa91d2b40f…`
- **bead-space** `4.2.15` — brain pack only  
  `sha256:2dce6f9262b7c05f…`
- **claude-code** `4.2.15` — agent config, skills  
  `sha256:de7ff7466989d780…`
- **dgg_research** `4.2.15` — agent config, skills  
  `sha256:bc56b7b7265fef37…`
- **gobbonet** `4.2.15` — agent config, Python  
  `sha256:ec4c09d73685365d…`
- **hermes** `4.2.15` — agent config, skills, Python  
  `sha256:4137b10ed8f4d1ae…`
- **iris** `4.2.15` — skills  
  `sha256:b313924d07a5f28f…`
- **openclaw** `4.2.15` — agent config, skills  
  `sha256:ea9e8f72290952b6…`
- **persona** `4.2.15` — brain pack only  
  `sha256:c477e92049309f18…`
