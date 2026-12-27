# OpenClaw Research Studio

`openclaw` · version `4.2.16` · 5.1 KB

**[Download openclaw-4.2.16.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.16/openclaw-4.2.16.tar.gz)** · [checksum](https://github.com/Aitherium/awdk/releases/download/v4.2.16/openclaw-4.2.16.sha256)

```bash
curl -LO https://github.com/Aitherium/awdk/releases/download/v4.2.16/openclaw-4.2.16.tar.gz
tar xzf openclaw-4.2.16.tar.gz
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

sha256 `3fe53f8392ae60dd6df87b9b067c77de1e1b3bb2508779a563121728d8b8cd0e`  
Built from `v4.2.16` (adk 4.2.16). [All packs](../packs.md)
