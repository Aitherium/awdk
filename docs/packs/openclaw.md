# OpenClaw Research Studio

`openclaw` · version `4.2.13` · 5.1 KB

**[Download openclaw-4.2.13.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.13/openclaw-4.2.13.tar.gz)** · [checksum](https://github.com/Aitherium/awdk/releases/download/v4.2.13/openclaw-4.2.13.sha256)

```bash
curl -LO https://github.com/Aitherium/awdk/releases/download/v4.2.13/openclaw-4.2.13.tar.gz
tar xzf openclaw-4.2.13.tar.gz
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

sha256 `b3582fc8653ff8bea07f574753cb9fa3953ca40f37fa6d8718e6071019abd436`  
Built from `v4.2.13` (adk 4.2.13). [All packs](../packs.md)
