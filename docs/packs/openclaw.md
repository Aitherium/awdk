# OpenClaw Research Studio

`openclaw` · version `4.2.12` · 5.1 KB

**[Download openclaw-4.2.12.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.12/openclaw-4.2.12.tar.gz)** · [checksum](https://github.com/Aitherium/awdk/releases/download/v4.2.12/openclaw-4.2.12.sha256)

```bash
curl -LO https://github.com/Aitherium/awdk/releases/download/v4.2.12/openclaw-4.2.12.tar.gz
tar xzf openclaw-4.2.12.tar.gz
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

sha256 `9ed3b124a4655e184477c5031e4b98e80496a83fed826f249cbd45624686b4da`  
Built from `v4.2.12` (adk 4.2.12). [All packs](../packs.md)
