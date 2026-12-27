# Claude Code Studio

`claude-code` · version `4.2.13` · 5.0 KB

**[Download claude-code-4.2.13.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.13/claude-code-4.2.13.tar.gz)** · [checksum](https://github.com/Aitherium/awdk/releases/download/v4.2.13/claude-code-4.2.13.sha256)

```bash
curl -LO https://github.com/Aitherium/awdk/releases/download/v4.2.13/claude-code-4.2.13.tar.gz
tar xzf claude-code-4.2.13.tar.gz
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

sha256 `c4aab12e4ff8f2d523303671e51f80e27109a39f0f4d141b6c2988cb92b627a8`  
Built from `v4.2.13` (adk 4.2.13). [All packs](../packs.md)
