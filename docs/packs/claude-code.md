# Claude Code Studio

`claude-code` · version `4.2.12` · 5.0 KB

**[Download claude-code-4.2.12.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.12/claude-code-4.2.12.tar.gz)** · [checksum](https://github.com/Aitherium/awdk/releases/download/v4.2.12/claude-code-4.2.12.sha256)

```bash
curl -LO https://github.com/Aitherium/awdk/releases/download/v4.2.12/claude-code-4.2.12.tar.gz
tar xzf claude-code-4.2.12.tar.gz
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

sha256 `df2a839b31ee49def3eb171a77e77a9a4dfa516e6806acfd1f0f4328415e0584`  
Built from `v4.2.12` (adk 4.2.12). [All packs](../packs.md)
