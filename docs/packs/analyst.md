# Analyst Studio

`analyst` · version `4.2.24` · 5.3 KB

**[Download analyst-4.2.24.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.24/analyst-4.2.24.tar.gz)** · [checksum](https://github.com/Aitherium/awdk/releases/download/v4.2.24/analyst-4.2.24.sha256)

```bash
curl -LO https://github.com/Aitherium/awdk/releases/download/v4.2.24/analyst-4.2.24.tar.gz
tar xzf analyst-4.2.24.tar.gz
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

sha256 `a44ba74f91e80f0e2d5f28e60e2d2bd846374c1aab714017807f1ff0b0486769`  
Built from `v4.2.24` (adk 4.2.24). [All packs](../packs.md)
