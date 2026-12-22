# Analyst Studio

`analyst` · version `4.2.9` · 5.3 KB

**[Download analyst-4.2.9.tar.gz](https://github.com/Aitherium/aither-adk/releases/download/v4.2.9/analyst-4.2.9.tar.gz)** · [checksum](https://github.com/Aitherium/aither-adk/releases/download/v4.2.9/analyst-4.2.9.sha256)

```bash
curl -LO https://github.com/Aitherium/aither-adk/releases/download/v4.2.9/analyst-4.2.9.tar.gz
tar xzf analyst-4.2.9.tar.gz
python analyst/install.py
```

Installs to `~/.aither/packs/analyst/`, which adk discovers with no
configuration. The installer verifies the pack is discoverable rather than
assuming it. adk itself:

```bash
pip install aither-adk
```

## About

A data-analysis agent that classifies, regresses, and forecasts over
structured data using zero-shot foundation models (TabFM + TimesFM), and
reasons about the results. Adapts to new labeled data in-context (support
set) instead of gradient training.

## Skills

- `anomaly-detection`
- `structured-inference`

## Contents

```
agent.yaml
brain_pack.yaml
skills/anomaly-detection.md
skills/structured-inference.md
```

---

sha256 `5d3d1940b25abca3a7f3ebf3b03f7e68c44545b09025a2432747ce2e40bbb2a4`  
Built from `v4.2.9` (adk 4.2.9). [All packs](../packs.md)
