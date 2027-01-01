# Claude Code Studio

`claude-code` · version `4.2.24` · 5.0 KB

**[Download claude-code-4.2.24.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.24/claude-code-4.2.24.tar.gz)** · [checksum](https://github.com/Aitherium/awdk/releases/download/v4.2.24/claude-code-4.2.24.sha256)

```bash
curl -LO https://github.com/Aitherium/awdk/releases/download/v4.2.24/claude-code-4.2.24.tar.gz
tar xzf claude-code-4.2.24.tar.gz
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

sha256 `971b2622a1c5edda1c515c952b76e317b8c50df939f1ede19864de7bdc3352e4`  
Built from `v4.2.24` (adk 4.2.24). [All packs](../packs.md)
