# Claude Code Studio

`claude-code` · version `4.1.0` · 5.0 KB

**[Download claude-code-4.1.0.tar.gz](https://github.com/Aitherium/aither-adk/releases/download/v4.1.0/claude-code-4.1.0.tar.gz)** · [checksum](https://github.com/Aitherium/aither-adk/releases/download/v4.1.0/claude-code-4.1.0.sha256)

```bash
curl -LO https://github.com/Aitherium/aither-adk/releases/download/v4.1.0/claude-code-4.1.0.tar.gz
tar xzf claude-code-4.1.0.tar.gz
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

sha256 `4e0f843ea1f3075898be7ce78610a7d3673ef5dd288544388defc1ba36f52b40`  
Built from `v4.1.0` (adk 4.1.0). [All packs](../packs.md)
