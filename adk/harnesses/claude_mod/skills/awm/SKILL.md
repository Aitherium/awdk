---
name: awm
description: >-
  Portable, scoped agent memory (CLI + MCP) — remember and recall structured facts across sessions without leaking context between projects.
---
<!-- Generated from the awskills pack (skills/awm.md, github.com/Aitherium/awskills). Edit the pack, never this copy. -->

# awm

Scoped persistent memory for agents.

```bash
pip install awm
awm remember --scope acme:alice:orchestrator --key recipe --value "rank 16, lr 2e-5"
awm recall --scope acme:alice:orchestrator
awm mcp
```

Offline reference: `awkno awm` · MIT-licensed.
