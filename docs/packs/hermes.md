# Hermes Architecture Studio

`hermes` · version `4.2.24` · 6.3 KB

**[Download hermes-4.2.24.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.24/hermes-4.2.24.tar.gz)** · [checksum](https://github.com/Aitherium/awdk/releases/download/v4.2.24/hermes-4.2.24.sha256)

```bash
curl -LO https://github.com/Aitherium/awdk/releases/download/v4.2.24/hermes-4.2.24.tar.gz
tar xzf hermes-4.2.24.tar.gz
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
skills/trade-off-analysis.md
tui.py
```

---

sha256 `dd238d66a7b50cb08ed9d8973273b45b1a9f86c8ad8d8386072636a408059d3d`  
Built from `v4.2.24` (adk 4.2.24). [All packs](../packs.md)
