# OpenClaw Research Studio

`openclaw` · version `4.2.9` · 5.1 KB

**[Download openclaw-4.2.9.tar.gz](https://github.com/Aitherium/aither-adk/releases/download/v4.2.9/openclaw-4.2.9.tar.gz)** · [checksum](https://github.com/Aitherium/aither-adk/releases/download/v4.2.9/openclaw-4.2.9.sha256)

```bash
curl -LO https://github.com/Aitherium/aither-adk/releases/download/v4.2.9/openclaw-4.2.9.tar.gz
tar xzf openclaw-4.2.9.tar.gz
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

sha256 `c72c9f7049dfcfee186f8a21d88436d51bfd3e0f06bf5c1c07a5d83edb9ad105`  
Built from `v4.2.9` (adk 4.2.9). [All packs](../packs.md)
