# winget manifests (retired for AitherShell v1.16.0)

The legacy `Aitherium.AitherShell` (`v1.16.0`, `shell-v1.16.0/aither-shell-win64.exe`)
winget manifests were retired when `awsh` moved to its canonical open-source
repository at [Aitherium/awsh](https://github.com/Aitherium/awsh) (`v4.6.7+`, MIT).

`Aitherium/awsh` v4.x is distributed as a Python package (`awsh-tui` on PyPI) and
a zero-dependency Node CLI (`@aitherium/awsh` on npm) rather than a standalone
`.exe` installer, so winget manifests are no longer applicable.

## Installing on Windows

Choose any of the supported Windows installation methods:

```powershell
# Recommended — Python CLI + 3-pane TUI (via uv)
uv tool install awsh-tui

# Node.js CLI (Node 18+)
npm install -g @aitherium/awsh

# One-line PowerShell installer
irm https://a30.run/awsh | iex
```

For `awdk` itself (Python SDK & `adk`/`awdk` CLI):

```powershell
uv tool install awdk
# or: pip install awdk
```
