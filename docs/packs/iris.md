# Iris Visual Artisan

`iris` · version `4.2.12` · 8.2 KB

**[Download iris-4.2.12.tar.gz](https://github.com/Aitherium/awdk/releases/download/v4.2.12/iris-4.2.12.tar.gz)** · [checksum](https://github.com/Aitherium/awdk/releases/download/v4.2.12/iris-4.2.12.sha256)

```bash
curl -LO https://github.com/Aitherium/awdk/releases/download/v4.2.12/iris-4.2.12.tar.gz
tar xzf iris-4.2.12.tar.gz
python iris/install.py
```

Installs to `~/.aither/packs/iris/`, which adk discovers with no
configuration. The installer verifies the pack is discoverable rather than
assuming it. adk itself:

```bash
pip install aither-adk
```

## About

The image-generation counterpart to the aither orchestrator pack. Iris stands
up her OWN image-gen backend (via the imagegen_* bootstrap toolpack), then
generates through it — ComfyUI for control, SANA for speed. She knows the one
law that governs character work: txt2img + IPAdapter CANNOT pin a character.

## Skills

- `character-consistency`
- `deploy-image-gen`
- `image-generation`

## Contents

```
brain_pack.yaml
skills/character-consistency.md
skills/deploy-image-gen.md
skills/image-generation.md
```

---

sha256 `e14c6fe5fce1cf39cf50eb17de4be9f1df684ec0543cb90ac5218f94d0477b46`  
Built from `v4.2.12` (adk 4.2.12). [All packs](../packs.md)
