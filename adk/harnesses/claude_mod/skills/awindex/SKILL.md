---
name: awindex
description: >-
  Query and validate the curated, git-backed AitherNet Index (index.aitherium.com) with evidence-computed trust tiers (submitted, reachable, owner-proven, vouched).
---
<!-- Generated from the awskills pack (skills/awindex.md, github.com/Aitherium/awskills). Edit the pack, never this copy. -->

# awindex

The AitherNet Index from the shell and MCP — every entry records who verified it and how.

```bash
pip install awindex
awindex resolve neocities        # route + computed trust tier
awindex search "digital garden"
awindex show neocities.org
awindex --root records check     # validate a local index checkout
awindex mcp                      # stdio MCP server
```

Docs: https://index.aitherium.com · MIT-licensed.
