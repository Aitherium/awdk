# awzeal & AitherZeal-35B v2 (1.75 bpw Ternary + 236 MiB 1207 MTP + SSD-LRU PLE)

Run **AitherZeal-35B v2** (`Qwen4-35B-A3B` quantized to Hadamard-512 `PTQ1_0` at `1.75 bpw`) locally on NVIDIA GPUs with zero PyTorch / `llama.cpp` runtime overhead, `1M`-token quantized KV cache (`tq2`/`tq3`/`k16v3`), native `581 MiB` CUDA vision, and `236 MiB` lossless `1207` MTP speculative decoding.

- **Runtime binaries (public):** [Aitherium/awzeal `v1.0.0`](https://github.com/Aitherium/awzeal/releases/tag/v1.0.0)
- **Weights (public):**
  - 256E Flagship (`8.81 GiB` GPU): [Aitherium/AitherZeal-35B-v2-PTQ1_0-MoTE](https://huggingface.co/Aitherium/AitherZeal-35B-v2-PTQ1_0-MoTE)
  - 128E Laptop Pruned (`5.49 GiB` GPU): [aitherkvcache `aitherzeal-35b-v2-128e-ptq1-mote`](https://github.com/Aitherium/aitherkvcache/releases/tag/aitherzeal-35b-v2-128e-ptq1-mote)
- **Default OpenAI-compatible endpoint:** `http://127.0.0.1:8126/v1` (no API key required)
- **Footprint:**
  - **256E Desktop / Workstation (`12–32 GB` GPU):** `8.81 GiB` GPU + `0.23 GiB` `1207` MTP (`9.04 GiB` total VRAM)
  - **128E Laptop (`8–12 GB` GPU, `16 GB` RAM):** `5.49 GiB` GPU + `0.23 GiB` `1207` MTP (`5.72 GiB` VRAM) + **`256 MiB` SSD-LRU PLE** (`< 0.4 GiB` host RAM instead of `13.11 GiB`)

---

## 1. Launch `awzeal` Locally

### Desktop / Workstation (`>= 24 GiB` RAM, `>= 12 GB` VRAM)

```bash
python3 /opt/awzeal/awzeal_qwen4_v2_serve.py \
  --gguf /path/to/AitherZeal-35B-v2-PTQ1_0-MoTE.gguf \
  --mtp-gguf /path/to/AitherZeal-35B-v2-MTP-v2-blk40-1207-PTQ1_0.mtp.gguf \
  --host 127.0.0.1 --port 8126 \
  --kv-quant tq2 --max-ctx 131072 --n-slots 4 \
  --ple-mode auto \
  --model-id aitherzeal-35b
```

### 8 GB VRAM / 16 GB RAM Laptop (`--laptop-8gb` + SSD-LRU PLE)

Uses the pure-C 4-way set-associative hot-row PLE cache (`libawzeal_ple_cache.so`) backed by zero-readahead `pread()` + `POSIX_FADV_RANDOM` / `POSIX_FADV_DONTNEED`, dropping the `13.11 GiB` host RAM n-gram table down to a bounded `256 MiB` cache with `0` bit diffs:

```bash
python3 /opt/awzeal/awzeal_qwen4_v2_serve.py \
  --gguf /path/to/AitherZeal-35B-v2-128E-PTQ1_0-MoTE.gguf \
  --mtp-gguf /path/to/AitherZeal-35B-v2-MTP-v2-blk40-1207-PTQ1_0.mtp.gguf \
  --host 127.0.0.1 --port 8126 \
  --laptop-8gb --ple-cache-mb 256 \
  --model-id aitherzeal-35b
```

Verify liveness, GPU/RAM footprint, and live PLE cache hit rate:

```bash
curl -sS http://127.0.0.1:8126/health | python3 -m json.tool
```

---

## 2. Connect OpenCode (`opencode.jsonc`)

Drop into your project or `~/.config/opencode/opencode.jsonc`:

```jsonc
{
  "$schema": "https://opencode.ai/config.json",
  "providers": {
    "awzeal": {
      "name": "awzeal (Aitherium)",
      "package": "@opencode/ai/providers/openai-compatible",
      "settings": {
        "baseURL": "http://127.0.0.1:8126/v1",
        "apiKey": "local-awzeal"
      },
      "headers": {
        "X-Priority": "interactive"
      },
      "models": {
        "aitherzeal-35b": {
          "name": "AitherZeal-35B v2 (1.75 bpw + 1207 MTP)"
        }
      }
    }
  },
  "model": "awzeal/aitherzeal-35b"
}
```

---

## 3. Connect Goose (`block/goose`)

Install the declarative custom provider into `~/.config/goose/custom_providers/awzeal.json`:

```json
{
  "name": "awzeal",
  "engine": "openai",
  "display_name": "awzeal (Aitherium)",
  "description": "Local AitherZeal-35B v2 (1.75 bpw ternary + 236 MiB 1207 MTP + 1M KV) via awzeal OpenAI-compatible server",
  "api_key_env": "",
  "base_url": "${AWZEAL_HOST}/v1/chat/completions",
  "env_vars": [
    {
      "name": "AWZEAL_HOST",
      "required": false,
      "secret": false,
      "primary": true,
      "default": "http://127.0.0.1:8126",
      "description": "Base URL of the local awzeal server (default: http://127.0.0.1:8126)"
    }
  ],
  "dynamic_models": true,
  "models": [],
  "supports_streaming": true,
  "requires_auth": false,
  "skip_canonical_filtering": true
}
```

Then run `goose configure` → **Configure Providers** → **awzeal (Aitherium)** → select `aitherzeal-35b`.

---

## 4. Connect `awdk` Agents & Claude Code

- **awdk CLI / daemon:**
  ```bash
  adk backend set openai --base-url http://127.0.0.1:8126/v1 --model aitherzeal-35b
  adk ask "List the files in this repo" --backend openai
  ```
- **Claude Code:** Claude Code speaks Anthropic `/v1/messages`, so route through `AitherClaudeBridge` (`:8151`) via `adk claude-model` (never point `ANTHROPIC_BASE_URL` directly at `/v1/chat/completions`).
- **Atomic Chat / Cline / Zed / Roo Code:** Point any OpenAI-compatible client at `http://127.0.0.1:8126/v1` with model `aitherzeal-35b` (or install `@aitherium/awzeal-extension` from `AitherOS/integrations/atomic-chat-awzeal-extension/`).
