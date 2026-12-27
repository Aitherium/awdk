# Analyst Studio

`analyst` · version `4.2.13` · 5.3 KB

**[Download analyst-4.2.13.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.13/analyst-4.2.13.tar.gz)** · [checksum](https://github.com/Aitherium/awdk/releases/download/v4.2.13/analyst-4.2.13.sha256)

```bash
curl -LO https://github.com/Aitherium/awdk/releases/download/v4.2.13/analyst-4.2.13.tar.gz
tar xzf analyst-4.2.13.tar.gz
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

sha256 `f3614f15231a15091cfd1a46e91f8cc30e098e98423220b60a539455709b2eaa`  
Built from `v4.2.13` (adk 4.2.13). [All packs](../packs.md)
