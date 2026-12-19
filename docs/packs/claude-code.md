# Claude Code Studio

`claude-code` · version `4.2.8` · 5.0 KB

**[Download claude-code-4.2.8.tar.gz](https://github.com/Aitherium/aither-adk/releases/download/v4.2.8/claude-code-4.2.8.tar.gz)** · [checksum](https://github.com/Aitherium/aither-adk/releases/download/v4.2.8/claude-code-4.2.8.sha256)

```bash
curl -LO https://github.com/Aitherium/aither-adk/releases/download/v4.2.8/claude-code-4.2.8.tar.gz
tar xzf claude-code-4.2.8.tar.gz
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

sha256 `58dbecf5ea1dc14f26454f00a1a0b7442b2f3b57ad1ad18fd215c524d998c99d`  
Built from `v4.2.8` (adk 4.2.8). [All packs](../packs.md)
