# Claude Code Studio

`claude-code` · version `4.2.15` · 5.0 KB

**[Download claude-code-4.2.15.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.15/claude-code-4.2.15.tar.gz)** · [checksum](https://github.com/Aitherium/awdk/releases/download/v4.2.15/claude-code-4.2.15.sha256)

```bash
curl -LO https://github.com/Aitherium/awdk/releases/download/v4.2.15/claude-code-4.2.15.tar.gz
tar xzf claude-code-4.2.15.tar.gz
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

sha256 `de7ff7466989d7805d7fae5ae565ae2c81f1b729e8e24de58d34f2e914a34031`  
Built from `v4.2.15` (adk 4.2.15). [All packs](../packs.md)
