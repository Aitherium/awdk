# Aither System Orchestrator

`aither` · version `4.2.8` · 10.0 KB

**[Download aither-4.2.8.tar.gz](https://github.com/Aitherium/aither-adk/releases/download/v4.2.8/aither-4.2.8.tar.gz)** · [checksum](https://github.com/Aitherium/aither-adk/releases/download/v4.2.8/aither-4.2.8.sha256)

```bash
curl -LO https://github.com/Aitherium/aither-adk/releases/download/v4.2.8/aither-4.2.8.tar.gz
tar xzf aither-4.2.8.tar.gz
python aither/install.py
```

Installs to `~/.aither/packs/aither/`, which adk discovers with no
configuration. The installer verifies the pack is discoverable rather than
assuming it. adk itself:

```bash
pip install aither-adk
```

## About

The default brain pack for the Aither orchestrator agent. Provides core
capabilities for system coordination, synthesis, delegation, and memory-based
decision-making. Bundles GraphRAG memory for persistent knowledge retention.

## Skills

- `coordination`
- `memory-recall`

## Contents

```
brain_pack.yaml
patterns/README.md
patterns/critique_plan/system.md
patterns/explain_code/system.md
patterns/extract_wisdom/system.md
patterns/report_150w/system.md
patterns/summarize/system.md
patterns/write_commit_message/system.md
skills/coordination.md
skills/memory-recall.md
```

---

sha256 `ee1c8d28a5e1b406d2cac4158707f13a4b6af3a30703d579e4e48dad6a5a5d7e`  
Built from `v4.2.8` (adk 4.2.8). [All packs](../packs.md)
