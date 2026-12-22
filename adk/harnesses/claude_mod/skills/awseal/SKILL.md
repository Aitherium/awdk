---
name: awseal
description: >-
  Ed25519 signing and verification for packs, adapters, and artifacts so strangers and agents can verify provenance before running.
---
<!-- Generated from the awskills pack (skills/awseal.md, github.com/Aitherium/awskills). Edit the pack, never this copy. -->

# awseal

Sign an artifact so anyone (human or agent) can verify its integrity and provenance before running it.

```bash
pip install awseal
awseal keygen                                         # once
awseal sign ./my-adapter --subject my-adapter         # writes awseal.json
awseal pubkey                                         # publish this
awseal verify ./my-adapter --key <your-public-key>
```

Docs: https://aitherium.github.io/awseal · MIT-licensed.
