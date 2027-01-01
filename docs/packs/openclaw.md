# OpenClaw Research Studio

`openclaw` · version `4.2.24` · 5.2 KB

**[Download openclaw-4.2.24.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.24/openclaw-4.2.24.tar.gz)** · [checksum](https://github.com/Aitherium/awdk/releases/download/v4.2.24/openclaw-4.2.24.sha256)

```bash
curl -LO https://github.com/Aitherium/awdk/releases/download/v4.2.24/openclaw-4.2.24.tar.gz
tar xzf openclaw-4.2.24.tar.gz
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

sha256 `1d4d0a0f99c5c7a2f5cca77631f90d1235219a8d2cc67eeeab08b4868f8560af`  
Built from `v4.2.24` (adk 4.2.24). [All packs](../packs.md)
