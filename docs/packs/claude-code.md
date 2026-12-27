# Claude Code Studio

`claude-code` · version `4.2.17` · 5.0 KB

**[Download claude-code-4.2.17.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.17/claude-code-4.2.17.tar.gz)** · [checksum](https://github.com/Aitherium/awdk/releases/download/v4.2.17/claude-code-4.2.17.sha256)

```bash
curl -LO https://github.com/Aitherium/awdk/releases/download/v4.2.17/claude-code-4.2.17.tar.gz
tar xzf claude-code-4.2.17.tar.gz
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

sha256 `54b552ff0e345d2e554d33099699756930056a104c1bb8d1e2bb0ea7fd73d8e0`  
Built from `v4.2.17` (adk 4.2.17). [All packs](../packs.md)
