---
name: aither-models
description: >-
  Pick, download, and serve the right model from the Aither Sovereign Model Family (AitherBits 4B Omni, AitherZeal 35B, AitherGale 95B/422B [2026 - Mistral], AitherApex 552B), Stage-1 Whisper-Small Audio Projectors, and the Bonsai 2.5/2 ladder for your hardware tier.
---
<!-- Generated from the awskills pack (skills/aither-models.md, github.com/Aitherium/awskills). Edit the pack, never this copy. -->

# aither-models — recommended Aither Sovereign Model Family

Choose by available VRAM / unified RAM:

| Hardware Tier | Recommended Model (`huggingface.co/Aitherium`) | Footprint | Role & Runtime |
|---|---|---|---|
| **Phone / Edge / 2–4 GB** | `AitherBits-4B-v3-Omni` (`Apache-2.0`) | `1.91 GiB` | Text + Vision + **Native Voice** (`awzeal-d`, `84.38 tok/s` B=1 on RTX 5070 Laptop) |
| **Browser / WASM / CPU** | `AitherBits-4B-v2-PTQ1_0` (`Apache-2.0`) | `2.39 GiB` | WebGPU (`51.02 tok/s`) / `31.2 KB` WASM (`222 MiB` RAM) |
| **12–32 GB Workstation** | `AitherZeal-35B-v2.1-PTQ1_0-MoTE` (`Apache-2.0`) | `8.81 GiB` GPU | Flagship coding, tools (`5/5`), vision, `1M` context, Whisper-Small AudioProj (`148–179 tok/s` RTX 5090) |
| **32 GB GPU (Single Card)** | `AitherGale-95B-PTQ1_0` / `MixedV3-Hadamard` (`2026 - Mistral`) | `25.60–30.98 GB` | Mistral 5 Nano 95B/7B + Vision + Stage-1 AudioProj |
| **128–192 GB Unified (DGX Spark / Mac Studio)** | `AitherGale-422B-PTQ1_0` / `MixedV3-Hadamard` (`2026 - Mistral`) | `108.56–133.10 GB` | Mistral 5 Flash 422B/24B + Vision |
| **2-Node Blackwell / Cluster** | `AitherApex-552B-1214-MixedV3-Hadamard` / `Full384` (`MIT`) | `249.43 GB` | Frontier reasoning (`0.0884` KLD; `18.37 tok/s` 2-node Spark + 5090) |
| **Hosted / Self-Host Ternary Ladder** | `Bonsai 2.5 27B` / `Bonsai 2` (2B/4B/9B/27B, `Apache-2.0`) | `409 MB–6.71 GiB` | Requires `prism-llama.cpp >= prism-b12128` (never stock `llama.cpp`) |

## Quickstart

```bash
adk models list
adk bonsai-local          # downloads verified weights + prism-llama.cpp -> http://127.0.0.1:8090/v1
awkno guide-models        # offline model cheat sheet
```

Full reference with SHA-256 receipts, hosted gateway IDs (`aither-small`, `aither-bonsai`, `aither-coding`, `aither-reasoning`), and AitherGale license notes: https://developer.aitherium.com/developers/models-and-inference

MIT-licensed, like everything in `awskills`.
