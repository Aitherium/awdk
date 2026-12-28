# Claude Code Studio

`claude-code` · version `4.2.19` · 5.0 KB

**[Download claude-code-4.2.19.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.19/claude-code-4.2.19.tar.gz)** · [checksum](https://github.com/Aitherium/awdk/releases/download/v4.2.19/claude-code-4.2.19.sha256)

```bash
curl -LO https://github.com/Aitherium/awdk/releases/download/v4.2.19/claude-code-4.2.19.tar.gz
tar xzf claude-code-4.2.19.tar.gz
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

sha256 `6254f7ed7a0ff89e71a0ac17572e0932c0d11cdc04c8b1852cb91c26ee293f50`  
Built from `v4.2.19` (adk 4.2.19). [All packs](../packs.md)
