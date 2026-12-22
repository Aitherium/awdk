---
name: awharness
description: >-
  Umbrella CLI composing awdk, awsh, all 7 cognitive bricks, awneuron, awmodel, awengine, and MicroSec behind one bootstrap command.
---
<!-- Generated from the awskills pack (skills/awharness.md, github.com/Aitherium/awskills). Edit the pack, never this copy. -->

# awharness

One package and CLI composing the Aither World agent harness stack.

```bash
pip install 'awharness[all]'
awharness parts          # installed bricks & versions
awharness status         # read-only daemon & brick probe
awharness up --dry-run   # preview bootstrap plan
awharness up             # bring up local harness stack
```

Docs: https://developer.aitherium.com/developers/aw-stack-integration · MIT-licensed.
