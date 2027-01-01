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

sha256 `68c3cade1b4327ea2b988a5871e203a954fbabf32caf986364b92c9f7640b31d`  
Built from `v4.2.24` (adk 4.2.24). [All packs](../packs.md)
