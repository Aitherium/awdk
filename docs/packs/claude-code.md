# Claude Code Studio

`claude-code` · version `4.2.18` · 5.0 KB

**[Download claude-code-4.2.18.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.18/claude-code-4.2.18.tar.gz)** · [checksum](https://github.com/Aitherium/awdk/releases/download/v4.2.18/claude-code-4.2.18.sha256)

```bash
curl -LO https://github.com/Aitherium/awdk/releases/download/v4.2.18/claude-code-4.2.18.tar.gz
tar xzf claude-code-4.2.18.tar.gz
python claude-code/install.py
```

Installs to `~/.aither/packs/claude-code/`, which adk discovers with no
configuration. The installer verifies the pack is discoverable rather than
assuming it. adk itself:

```bash
pip install aither-adk
```

## About

A coding-focused agent for feature development, debugging, testing,
refactoring, and code review. Works with any programming language and
integrates with version control.

## Skills

- `debugging`
- `feature-development`

## Contents

```
agent.yaml
brain_pack.yaml
skills/debugging.md
skills/feature-development.md
```

---

sha256 `5e517b1128d33673c0393a04a8f6b0ce7cba9bea4bbccbf82bf6541e127bf36b`  
Built from `v4.2.18` (adk 4.2.18). [All packs](../packs.md)
