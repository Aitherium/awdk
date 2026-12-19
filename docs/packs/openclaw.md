# OpenClaw Research Studio

`openclaw` · version `4.2.8` · 5.1 KB

**[Download openclaw-4.2.8.tar.gz](https://github.com/Aitherium/aither-adk/releases/download/v4.2.8/openclaw-4.2.8.tar.gz)** · [checksum](https://github.com/Aitherium/aither-adk/releases/download/v4.2.8/openclaw-4.2.8.sha256)

```bash
curl -LO https://github.com/Aitherium/aither-adk/releases/download/v4.2.8/openclaw-4.2.8.tar.gz
tar xzf openclaw-4.2.8.tar.gz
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

sha256 `1a79b7551a90f46f3b1764cfe980ba6ea0111b43288a8ee6b717acc243fc9114`  
Built from `v4.2.8` (adk 4.2.8). [All packs](../packs.md)
