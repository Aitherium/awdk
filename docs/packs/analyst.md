# Analyst Studio

`analyst` · version `4.2.14` · 5.3 KB

**[Download analyst-4.2.14.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.14/analyst-4.2.14.tar.gz)** · [checksum](https://github.com/Aitherium/awdk/releases/download/v4.2.14/analyst-4.2.14.sha256)

```bash
curl -LO https://github.com/Aitherium/awdk/releases/download/v4.2.14/analyst-4.2.14.tar.gz
tar xzf analyst-4.2.14.tar.gz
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

sha256 `4806d6a0fc46b9dcab14ec042734a3f046f6bc4d73cba2c76a966268420bd73b`  
Built from `v4.2.14` (adk 4.2.14). [All packs](../packs.md)
