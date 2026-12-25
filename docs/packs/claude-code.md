# Claude Code Studio

`claude-code` · version `4.2.10` · 5.0 KB

**[Download claude-code-4.2.10.tar.gz](https://github.com/Aitherium/aither-adk/releases/download/v4.2.10/claude-code-4.2.10.tar.gz)** · [checksum](https://github.com/Aitherium/aither-adk/releases/download/v4.2.10/claude-code-4.2.10.sha256)

```bash
curl -LO https://github.com/Aitherium/aither-adk/releases/download/v4.2.10/claude-code-4.2.10.tar.gz
tar xzf claude-code-4.2.10.tar.gz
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

sha256 `c7ef972d7b69f78c72404e940dd38305c083f549cc5ab579ed74c65447d428e8`  
Built from `v4.2.10` (adk 4.2.10). [All packs](../packs.md)
