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

sha256 `6b4e1848de26fcbc64a4834ee563f602a93719f42ab9e98765827809f20d2c76`  
Built from `v4.2.8` (adk 4.2.8). [All packs](../packs.md)
