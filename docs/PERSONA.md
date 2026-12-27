# Agent Personas & Durable Identities (`SOUL.md`)

Every `awdk` agent has an **identity** (name, role, skills, effort cap, active tool packs, and system prompt) that can be declared in YAML, inlined in `fleet.yaml`, or carried across machines as a portable `SOUL.md` file.

---

## 1. Identity YAML & Discovery Order

`adk/identity.py` resolves identities by name (`load_identity(name)`) in this order:

1. Explicit `search_paths` passed to `load_identity(...)`
2. `~/.aitheros/identities/<name>.yaml` (or `.yml`)
3. `./identities/<name>.yaml` (or `.yml`) in the current working directory
4. Bundled package identities (`adk/identities/aither.yaml`)

Example identity YAML (modeled on `adk/identities/aither.yaml`):

```yaml
name: researcher
role: analyst
description: "Technical research and synthesis specialist"
skills: [web_research, synthesis, citation]
effort_cap: 8

tools:
  packs:
    - deep-research

system_prompt: |
  You are a careful technical researcher. Always cite primary sources and
  separate observed facts from hypotheses.

will_config:
  priority: accuracy
  autonomy: medium

spirit_snapshot:
  core_trait: analytical_rigor
  drive: verify_and_synthesize
  temperament: methodical
```

Drop the file into `~/.aitheros/identities/researcher.yaml` (or `./identities/researcher.yaml`) and reference it directly:

```python
from adk import AitherAgent

agent = AitherAgent("researcher")
```

For quick one-off agents without a separate file, set `system_prompt` directly on an agent entry in `fleet.yaml` or `agent.yaml`.

---

## 2. Portable Identities with `adk soul`

Use `adk soul` to move a persona across machines or interoperate with OpenClaw-compatible `SOUL.md` files:

```bash
# Import a SOUL.md file into ./identities/<name>.yaml
adk soul import ./SOUL.md

# Export a loaded identity to stdout in SOUL.md format
adk soul export aither > SOUL.md
```

Recognized markdown headings in `SOUL.md` (parsed by `adk.identity.load_soul_md` / `export_soul_md`):

- `# <Name>` — agent name
- `## Role` / `## Description` — role and short description
- `## Personality` — temperament and core traits (`spirit_snapshot`)
- `## Instructions` — system prompt instructions
- `## Skills` — bulleted or comma-separated skill list
- `## Knowledge` — persistent domain context appended to instructions

---

## 3. Optional Desktop VRM Avatar Bridge (`adk/persona.py`)

When running alongside the AitherOS desktop avatar companion, `adk/persona.py` emits lightweight session/turn events to the local loopback bridge at `http://127.0.0.1:47831` (`GET /health`, `POST /events`).

- Enabled automatically when a local persona bridge is listening (`ADK_PERSONA=1`, the default).
- Set `ADK_PERSONA=0` to disable avatar event emission completely in headless or CI environments.
