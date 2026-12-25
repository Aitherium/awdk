# Conda recipe (retired for AitherShell v1.x)

The legacy AitherShell v1.x Conda recipe (`meta.yaml`) was retired when `awsh`
moved to its canonical open-source repository at
[Aitherium/awsh](https://github.com/Aitherium/awsh) (`v4.6.7+`, MIT).

`awsh-tui` (the Python CLI and 3-pane TUI on PyPI) depends on PyPI-only
packages such as `openaw-copilot` and `awdk` that are not published on
`conda-forge`, so a standalone `conda-build` `noarch: python` recipe with
`--no-deps` cannot produce a working runtime environment.

## Installing with Conda / Mamba

Create a Python 3.11–3.14 Conda/Mamba environment and install `awsh-tui` from
PyPI:

```bash
conda create -n awsh python=3.12
conda activate awsh
pip install awsh-tui
```

## Standalone Alternatives

```bash
# Recommended — Python CLI + 3-pane TUI (via uv)
uv tool install awsh-tui

# Zero-dependency Node.js CLI (Node 18+)
npm install -g @aitherium/awsh
```

For `awdk` itself (Python SDK & `adk`/`awdk` CLI):

```bash
pip install awdk
# or: uv tool install awdk
```
