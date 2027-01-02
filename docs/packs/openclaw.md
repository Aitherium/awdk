# OpenClaw Research Studio

`openclaw` · version `4.2.25` · 5.2 KB

**[Download openclaw-4.2.25.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.25/openclaw-4.2.25.tar.gz)** · [checksum](https://github.com/Aitherium/awdk/releases/download/v4.2.25/openclaw-4.2.25.sha256)

```bash
curl -LO https://github.com/Aitherium/awdk/releases/download/v4.2.25/openclaw-4.2.25.tar.gz
tar xzf openclaw-4.2.25.tar.gz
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

sha256 `d12610b27b9669e4e27eace1d7fabdd4525815ba9aedbe00c61aa2619d7acbd3`  
Built from `v4.2.25` (adk 4.2.25). [All packs](../packs.md)
