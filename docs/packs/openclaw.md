# OpenClaw Research Studio

`openclaw` · version `4.2.10` · 5.1 KB

**[Download openclaw-4.2.10.tar.gz](https://github.com/Aitherium/aither-adk/releases/download/v4.2.10/openclaw-4.2.10.tar.gz)** · [checksum](https://github.com/Aitherium/aither-adk/releases/download/v4.2.10/openclaw-4.2.10.sha256)

```bash
curl -LO https://github.com/Aitherium/aither-adk/releases/download/v4.2.10/openclaw-4.2.10.tar.gz
tar xzf openclaw-4.2.10.tar.gz
python openclaw/install.py
```

Installs to `~/.aither/packs/openclaw/`, which adk discovers with no
configuration. The installer verifies the pack is discoverable rather than
assuming it. adk itself:

```bash
pip install aither-adk
```

## About

A web research agent that searches the open web, reads primary sources,
cross-checks claims against its knowledge graph, and writes cited reports.
Sign-in-free; runs on the operator's own LLM key.

## Skills

- `source-verification`
- `web-research`

## Contents

```
agent.yaml
brain_pack.yaml
skills/source-verification.md
skills/web-research.md
```

---

sha256 `e1c6d1f05a20680d63e5d2458ef0e5b82a05e553badfa35b73c86e6838cbca87`  
Built from `v4.2.10` (adk 4.2.10). [All packs](../packs.md)
