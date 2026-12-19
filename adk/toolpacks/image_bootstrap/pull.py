"""Pull ONE model / LoRA into YOUR ComfyUI (models/<folder>/), from Civitai or Hugging Face.

The "use it locally" / "use it on my rented GPU" half of the Aitherium model finder (media-forge
find_model / use_model): the finder hands you this command, you run it on your own box, so the
download and the GPU are yours. Refuses anything but https from civitai.com / huggingface.co and
anything but .safetensors (a pickle file can run code). A Civitai file that needs login reads
CIVITAI_TOKEN, a gated HF file HF_TOKEN -- from YOUR environment, never sent anywhere else.

    python -m adk.toolpacks.image_bootstrap pull --url <download url> --folder loras \
        --comfy-dir ~/ComfyUI
"""

from __future__ import annotations

import hashlib
import os
import re
import urllib.parse
from pathlib import Path
from typing import Optional

import httpx

ALLOWED_HOSTS = ("civitai.com", "huggingface.co")
FOLDERS = ("loras", "checkpoints", "diffusion_models", "controlnet", "upscale_models", "vae",
           "audio", "text_encoders", "clip_vision")
_SAFE_NAME = re.compile(r"[^A-Za-z0-9._ -]+")


def _host_ok(url: str) -> bool:
    p = urllib.parse.urlsplit(url)
    host = (p.hostname or "").lower()
    return p.scheme == "https" and any(host == h or host.endswith("." + h)
                                       for h in ALLOWED_HOSTS)


def _auth_headers(url: str) -> dict:
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    if host.endswith("civitai.com") and os.environ.get("CIVITAI_TOKEN"):
        return {"Authorization": f"Bearer {os.environ['CIVITAI_TOKEN']}"}
    if host.endswith("huggingface.co") and os.environ.get("HF_TOKEN"):
        return {"Authorization": f"Bearer {os.environ['HF_TOKEN']}"}
    return {}


def _file_name(resp: httpx.Response, url: str) -> str:
    cd = resp.headers.get("content-disposition", "")
    m = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";]+)"?', cd)
    name = urllib.parse.unquote(m.group(1)) if m else urllib.parse.urlsplit(url).path.rsplit(
        "/", 1)[-1]
    return _SAFE_NAME.sub("_", name).strip(" .") or "model.safetensors"


def pull_model(url: str, folder: str = "loras", comfy_dir: str = "", sha256: str = "",
               dry_run: bool = False, client: Optional[httpx.Client] = None) -> dict:
    if not _host_ok(url):
        return {"error": "only https downloads from civitai.com or huggingface.co are pulled"}
    if folder not in FOLDERS:
        return {"error": f"folder must be one of {', '.join(FOLDERS)}"}
    root = Path(comfy_dir or os.environ.get("COMFYUI_DIR", "")).expanduser()
    if not str(root) or not (root / "models").is_dir():
        return {"error": "point --comfy-dir at your ComfyUI folder (the one holding models/)"}
    dest_dir = root / "models" / folder
    if dry_run:
        return {"ok": True, "dry_run": True, "url": url, "dest_dir": str(dest_dir)}
    own = client is None
    client = client or httpx.Client(follow_redirects=True, timeout=httpx.Timeout(60, read=600))
    try:
        with client.stream("GET", url, headers=_auth_headers(url)) as resp:
            if resp.status_code in (401, 403):
                return {"error": f"HTTP {resp.status_code}: this file needs a login or "
                                 "accepted license (set CIVITAI_TOKEN / HF_TOKEN), or it is "
                                 "gated -- not pulled"}
            if resp.status_code != 200:
                host = urllib.parse.urlsplit(url).hostname
                return {"error": f"HTTP {resp.status_code} from {host}"}
            name = _file_name(resp, url)
            if not name.lower().endswith(".safetensors"):
                return {"error": f"{name} is not a .safetensors file; refusing to pull it"}
            dest_dir.mkdir(parents=True, exist_ok=True)
            dest = dest_dir / name
            part = dest.with_suffix(dest.suffix + ".part")
            h = hashlib.sha256()
            size = 0
            with part.open("wb") as f:
                for chunk in resp.iter_bytes(1 << 20):
                    f.write(chunk)
                    h.update(chunk)
                    size += len(chunk)
    finally:
        if own:
            client.close()
    digest = h.hexdigest()
    if sha256 and digest.lower() != sha256.lower():
        part.unlink()
        return {"error": f"sha256 mismatch ({digest[:12]} != {sha256[:12]}); file removed"}
    part.replace(dest)
    return {"ok": True, "path": str(dest), "bytes": size, "sha256": digest, "folder": folder}
