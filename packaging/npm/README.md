# `aither-adk` (Unpublished Local Node Wrapper)

> **Status: Unpublished (`private: true`).** The `aither-adk` package is **not** published to the public npm registry (`registry.npmjs.org`). It is maintained as a local wrapper template only.

## Canonical Installation

Install **`awdk`** from PyPI (recommended):

```bash
uv tool install awdk
# or:
pip install awdk
```

For the standalone **`awsh`** terminal shell on npm:

```bash
npm install -g @aitherium/awsh
# or via uv:
uv tool install awsh-tui
```

## PEP 668 Safety

If you test this wrapper locally (`scripts/postinstall.js` / `bin/aither.js`), it installs `awdk` using a PEP 668-safe ladder (`uv tool install` → `pipx install` → isolated virtualenv `~/.aither/venvs/awdk`) rather than running bare `pip install` against an externally managed system Python.
