# Hermes Architecture Studio

`hermes` · version `4.2.8` · 18.3 KB

**[Download hermes-4.2.8.tar.gz](https://github.com/Aitherium/aither-adk/releases/download/v4.2.8/hermes-4.2.8.tar.gz)** · [checksum](https://github.com/Aitherium/aither-adk/releases/download/v4.2.8/hermes-4.2.8.sha256)

```bash
curl -LO https://github.com/Aitherium/aither-adk/releases/download/v4.2.8/hermes-4.2.8.tar.gz
tar xzf hermes-4.2.8.tar.gz
python hermes/install.py
```

Installs to `~/.aither/packs/hermes/`, which adk discovers with no
configuration. The installer verifies the pack is discoverable rather than
assuming it. adk itself:

```bash
pip install aither-adk
```

## About

An architecture-focused agent for designing systems, refactoring code,
analyzing trade-offs, and making technology decisions. Specialized in
large-scale system design, architecture reviews, technology selection,
and strategic code modernization.

## Skills

- `architecture-review`
- `trade-off-analysis`

## Contents

```
agent.yaml
brain_pack.yaml
integrate.py
plugin/__init__.py
plugin/plugin.yaml
skills/architecture-review.md
skills/hermes-aither-orchestrator/SKILL.md
skills/trade-off-analysis.md
skins/aither.yaml
tui.py
```

---

sha256 `89acdf4719e72d103f5624ce9eef33254f0e9c93a57b2cdc310b5f0d300cbbe4`  
Built from `v4.2.8` (adk 4.2.8). [All packs](../packs.md)
