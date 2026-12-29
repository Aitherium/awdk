# Claude Code Studio

`claude-code` · version `4.2.22` · 5.0 KB

**[Download claude-code-4.2.22.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.22/claude-code-4.2.22.tar.gz)** · [checksum](https://github.com/Aitherium/awdk/releases/download/v4.2.22/claude-code-4.2.22.sha256)

```bash
curl -LO https://github.com/Aitherium/awdk/releases/download/v4.2.22/claude-code-4.2.22.tar.gz
tar xzf claude-code-4.2.22.tar.gz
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

sha256 `d2d2caaccf8c1848a77aa1716740e319cb1e6bf3bb6c0253eb9259b1ef0f3e5e`  
Built from `v4.2.22` (adk 4.2.22). [All packs](../packs.md)
