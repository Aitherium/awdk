# Hermes Architecture Studio

`hermes` · version `4.2.25` · 6.2 KB

**[Download hermes-4.2.25.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.25/hermes-4.2.25.tar.gz)** · [checksum](https://github.com/Aitherium/awdk/releases/download/v4.2.25/hermes-4.2.25.sha256)

```bash
curl -LO https://github.com/Aitherium/awdk/releases/download/v4.2.25/hermes-4.2.25.tar.gz
tar xzf hermes-4.2.25.tar.gz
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

sha256 `b3ad34bba32a826ac8b7cf2780e6fbf623e9b542cb56fc7802e621ae00a7b8fc`  
Built from `v4.2.25` (adk 4.2.25). [All packs](../packs.md)
