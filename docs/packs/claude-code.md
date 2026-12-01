# Claude Code Studio

`claude-code` · version `4.0.2` · 5.0 KB

**[Download claude-code-4.0.2.tar.gz](https://github.com/Aitherium/aither-adk/releases/download/v4.0.2/claude-code-4.0.2.tar.gz)** · [checksum](https://github.com/Aitherium/aither-adk/releases/download/v4.0.2/claude-code-4.0.2.sha256)

```bash
curl -LO https://github.com/Aitherium/aither-adk/releases/download/v4.0.2/claude-code-4.0.2.tar.gz
tar xzf claude-code-4.0.2.tar.gz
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

sha256 `dbd8efcafce4c5c318629bb3113a4ff03881f8cf84f3c22402f0e083c6f3f2de`  
Built from `v4.0.2` (adk 4.0.2). [All packs](../packs.md)
